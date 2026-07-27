#!/usr/bin/env python3
"""安全边界回归测试；所有 SMC 调用和配置写入均使用隔离替身。"""

import copy
import http.client
import json
import os
import sys
import tempfile
import threading
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import fan_server as fs


class LoopEvent:
    def __init__(self, iterations):
        self.iterations = iterations
        self.waits = 0

    def is_set(self):
        return self.waits >= self.iterations

    def wait(self, _timeout):
        self.waits += 1


class StateTestCase(unittest.TestCase):
    def setUp(self):
        self.original_state = copy.deepcopy(fs.state)
        self.original_shutdown_event = fs.shutdown_event

    def tearDown(self):
        with fs.state_lock:
            fs.state.clear()
            fs.state.update(self.original_state)
        fs.shutdown_event = self.original_shutdown_event


class TestConfigSafety(StateTestCase):
    def test_invalid_type_is_rejected_before_control_loop(self):
        with self.assertRaisesRegex(ValueError, "base_rpm"):
            fs.validate_config({"mode": "balanced", "base_rpm": "bad"})

    def test_legacy_curve_is_migrated_and_validated(self):
        cfg = fs.validate_config({
            "mode": "custom",
            "custom_curve": [[55, 0], [65, 40], [88, 100]],
        })
        self.assertEqual(cfg["custom_curve"][1][1], 2560.0)

    def test_save_config_replaces_complete_json(self):
        original_path = fs.CONFIG_PATH
        try:
            with tempfile.TemporaryDirectory() as directory:
                fs.CONFIG_PATH = os.path.join(directory, "config.json")
                fs.save_config()
                with open(fs.CONFIG_PATH) as f:
                    saved = json.load(f)
                self.assertEqual(set(saved), set(fs.CONFIG_KEYS))
                self.assertEqual(
                    [name for name in os.listdir(directory) if name.startswith(".fanctl-config-")],
                    [],
                )
        finally:
            fs.CONFIG_PATH = original_path


class TestControlFailSafe(StateTestCase):
    @staticmethod
    def fan(mode):
        return {"actual": 1000, "target": 1000, "min": 1000, "max": 4900, "mode": mode}

    def run_loop(self, *, iterations, temp, mode, fan_mode):
        auto_calls = []

        def fake_auto():
            auto_calls.append(True)
            with fs.state_lock:
                fs.state["forced"] = False
            return True

        with fs.state_lock:
            fs.state.update(
                mode=mode,
                base_rpm=0,
                forced=False,
                metrics={},
                stress_until=0,
                error=None,
            )
        fs.shutdown_event = LoopEvent(iterations)
        with mock.patch.multiple(
            fs,
            read_fan=mock.Mock(return_value=self.fan(fan_mode)),
            read_temp=mock.Mock(return_value=temp),
            append_history=mock.Mock(),
            maybe_notify=mock.Mock(),
            set_auto=fake_auto,
            set_rpm=mock.Mock(return_value=True),
        ):
            fs.control_loop()
        return auto_calls

    def test_hardware_forced_mode_is_reconciled_on_restart(self):
        calls = self.run_loop(iterations=1, temp=50.0, mode="auto", fan_mode=1)
        self.assertEqual(len(calls), 1)

    def test_three_temperature_failures_restore_auto(self):
        calls = self.run_loop(
            iterations=fs.TEMP_FAILURE_LIMIT,
            temp=None,
            mode="balanced",
            fan_mode=1,
        )
        self.assertEqual(len(calls), 1)
        self.assertEqual(fs.state["error"], fs.SENSOR_FAILURE_ERROR)


class TestLocalApiBoundary(StateTestCase):
    def setUp(self):
        super().setUp()
        self.save_patcher = mock.patch.object(fs, "save_config")
        self.save_patcher.start()
        self.server = fs.ThreadingHTTPServer(("127.0.0.1", 0), fs.Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()
        self.save_patcher.stop()
        super().tearDown()

    def request(self, path, body, *, origin, content_type="application/json"):
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port)
        headers = {
            "Host": f"127.0.0.1:{self.server.server_port}",
            "Origin": origin,
            "Content-Type": content_type,
        }
        connection.request("POST", path, body=json.dumps(body), headers=headers)
        response = connection.getresponse()
        payload = response.read()
        connection.close()
        return response.status, payload

    def test_cross_origin_post_is_rejected_without_mutation(self):
        with fs.state_lock:
            original = fs.state["base_rpm"]
        status, _ = self.request(
            "/api/base",
            {"rpm": 1800},
            origin="https://attacker.example",
            content_type="text/plain",
        )
        self.assertEqual(status, 403)
        self.assertEqual(fs.state["base_rpm"], original)

    def test_same_origin_json_post_is_accepted(self):
        origin = f"http://127.0.0.1:{self.server.server_port}"
        status, _ = self.request("/api/base", {"rpm": 1800}, origin=origin)
        self.assertEqual(status, 200)
        self.assertEqual(fs.state["base_rpm"], 1800)

    def test_invalid_manual_rpm_does_not_change_mode(self):
        with fs.state_lock:
            fs.state["mode"] = "balanced"
        origin = f"http://127.0.0.1:{self.server.server_port}"
        status, _ = self.request(
            "/api/mode",
            {"mode": "manual", "rpm": "bad"},
            origin=origin,
        )
        self.assertEqual(status, 400)
        self.assertEqual(fs.state["mode"], "balanced")


if __name__ == "__main__":
    unittest.main()
