#!/usr/bin/env python3
# fan_server.py — 本地风扇控制服务器 + 网页仪表盘
# 用法: sudo python3 fan_server.py [--port 8737] [--no-open]
# 职责: ①温度曲线控制循环 ②powermetrics 性能采样 ③http://127.0.0.1:8737 仪表盘/API
# 任何方式退出都会恢复系统自动控制。

import atexit
import csv
import io
import json
import os
import pwd
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

VERSION = "1.1.0"

DIR = os.path.dirname(os.path.abspath(__file__))
SMC = os.path.join(DIR, "smc_fan")
CONFIG_PATH = os.path.join(DIR, "config.json")
DAEMON_LABEL = "com.fanctl.daemon"
DAEMON_PLIST = f"/Library/LaunchDaemons/{DAEMON_LABEL}.plist"
LEGACY_PLIST = "/Library/LaunchDaemons/com.andywang.fanserver.plist"
PM_SAMPLE_LOG = "/tmp/fanctl_powermetrics_sample.txt"


def log(msg):
    print(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}", flush=True)

PORT = 8737
LOOP_INTERVAL = 4        # 控制循环间隔（秒）
METRICS_INTERVAL = 10    # powermetrics 采样间隔（秒）
TEMP_HYST = 3            # 回落滞后（°C）
RPM_DEADBAND = 120       # 转速死区（rpm）
HISTORY_LEN = 2700       # 约 3 小时（4 秒/点）
CHART_POINTS = 300       # 图表只取最近 300 点
NOTIFY_COOLDOWN = 300    # 通知最短间隔（秒）
STRESS_MAX_SEC = 300
TEMP_FAILURE_LIMIT = 3
MAX_REQUEST_BYTES = 64 * 1024

# 曲线点为 [温度°C, 转速rpm]；转速 0 表示该温度以下不强制（交还系统或用常驻底速）
FAN_MAX_RPM = 4900
PRESETS = {
    "performance": [[45, 1800], [55, 2800], [65, 3800], [75, 4900]],
    "aggressive":  [[52, 0], [62, 2800], [75, 4300], [85, 4900]],
    "balanced":    [[58, 0], [70, 2400], [82, 3700], [92, 4900]],
    "quiet":       [[65, 0], [75, 2200], [88, 3700], [95, 4900]],
}
DEFAULT_CUSTOM = [[50, 1500], [60, 2500], [72, 3600], [82, 4900]]

state_lock = threading.Lock()
state = {
    "mode": "balanced",       # auto | performance | quiet | balanced | aggressive | custom | manual
    "manual_rpm": 2000,
    "custom_curve": DEFAULT_CUSTOM,
    "base_rpm": 0,            # 常驻底速：低于曲线起点时也保持的最低转速，0=交还系统
    "notify_temp": 95,
    "notify_enabled": True,
    "forced": False,
    "temp": None,
    "fan": {},
    "target_rpm": 0,
    "metrics": {},            # watts / p_freq / e_freq / pressure / sampled_at
    "stress_until": 0,
    "is_root": os.geteuid() == 0,
    "error": None,
}
history = deque(maxlen=HISTORY_LEN)   # (ts, temp, actual_rpm, watts, pressure)
shutdown_event = threading.Event()
stress_procs = []
last_notify = [0.0]
config_write_lock = threading.Lock()

HISTORY_PATH = os.path.join(DIR, "history.csv")
HISTORY_ROTATE_BYTES = 8 * 1024 * 1024   # 超过 8MB 轮转，保留一份 .1 备份


def load_history():
    """启动时恢复最近的历史采样（只取尾部 HISTORY_LEN 条）。"""
    try:
        with open(HISTORY_PATH) as f:
            lines = f.readlines()[-HISTORY_LEN:]
        for line in lines:
            parts = line.rstrip("\n").split(",")
            if len(parts) != 5:
                continue
            try:
                ts = int(parts[0])
                temp = float(parts[1]) if parts[1] else None
                rpm = float(parts[2]) if parts[2] else None
                watts = float(parts[3]) if parts[3] else None
                pres = parts[4] or None
                history.append((ts, temp, rpm, watts, pres))
            except ValueError:
                continue
        if history:
            log(f"已恢复 {len(history)} 条历史采样")
    except FileNotFoundError:
        pass
    except Exception as e:
        log(f"历史恢复失败（忽略）: {e}")


def append_history(row):
    try:
        if os.path.exists(HISTORY_PATH) and os.path.getsize(HISTORY_PATH) > HISTORY_ROTATE_BYTES:
            os.replace(HISTORY_PATH, HISTORY_PATH + ".1")
        with open(HISTORY_PATH, "a") as f:
            f.write(",".join("" if v is None else str(v) for v in row) + "\n")
    except Exception:
        pass

CONFIG_KEYS = ("mode", "manual_rpm", "custom_curve", "base_rpm", "notify_temp", "notify_enabled")


# ---------- 配置持久化 ----------

def migrate_curve(curve):
    """旧版曲线是 [温度, 百分比]，全部数值 ≤100 时按百分比迁移为 rpm。"""
    if curve and all(p <= 100 for _, p in curve):
        return [[t, 0 if p <= 0 else round(1000 + 3900 * p / 100)] for t, p in curve]
    return curve


def validate_config(cfg):
    """只接受控制循环能安全消费的配置类型和范围。"""
    if not isinstance(cfg, dict):
        raise ValueError("配置根节点应为对象")
    clean = {}
    if "mode" in cfg:
        if cfg["mode"] not in ("auto", "manual", "custom", *PRESETS):
            raise ValueError(f"未知模式: {cfg['mode']}")
        clean["mode"] = cfg["mode"]
    for key in ("manual_rpm", "base_rpm"):
        if key in cfg:
            value = cfg[key]
            if type(value) is not int or not 0 <= value <= FAN_MAX_RPM:
                raise ValueError(f"{key} 需为 0~{FAN_MAX_RPM} 的整数")
            clean[key] = value
    if "custom_curve" in cfg:
        curve = migrate_curve(cfg["custom_curve"])
        err = validate_curve(curve)
        if err:
            raise ValueError(f"custom_curve: {err}")
        clean["custom_curve"] = [[float(t), float(p)] for t, p in curve]
    if "notify_temp" in cfg:
        value = cfg["notify_temp"]
        if type(value) is not int or not 60 <= value <= 110:
            raise ValueError("notify_temp 需为 60~110 的整数")
        clean["notify_temp"] = value
    if "notify_enabled" in cfg:
        if type(cfg["notify_enabled"]) is not bool:
            raise ValueError("notify_enabled 应为布尔值")
        clean["notify_enabled"] = cfg["notify_enabled"]
    return clean


def load_config():
    try:
        with open(CONFIG_PATH) as f:
            cfg = validate_config(json.load(f))
        with state_lock:
            for k in CONFIG_KEYS:
                if k in cfg:
                    state[k] = cfg[k]
        log(f"已加载配置: mode={state['mode']}")
    except FileNotFoundError:
        pass
    except Exception as e:
        log(f"配置读取失败（忽略）: {e}")


def save_config():
    tmp_path = None
    try:
        with state_lock:
            cfg = {k: state[k] for k in CONFIG_KEYS}
        with config_write_lock:
            with tempfile.NamedTemporaryFile(
                "w", encoding="utf-8", dir=os.path.dirname(CONFIG_PATH),
                prefix=".fanctl-config-", delete=False
            ) as f:
                tmp_path = f.name
                json.dump(cfg, f, ensure_ascii=False, indent=2)
                f.write("\n")
                f.flush()
                os.fsync(f.fileno())
            os.chmod(tmp_path, 0o644)
            os.replace(tmp_path, CONFIG_PATH)
            tmp_path = None
    except Exception as e:
        log(f"配置保存失败: {e}")
    finally:
        if tmp_path:
            try:
                os.unlink(tmp_path)
            except FileNotFoundError:
                pass


# ---------- SMC 底层 ----------

def smc(*args):
    try:
        r = subprocess.run([SMC, *args], capture_output=True, text=True, timeout=10)
        return r.returncode == 0, r.stdout.strip()
    except Exception as e:
        return False, str(e)


def read_temp():
    ok, out = smc("temp")
    try:
        return float(out) if ok else None
    except ValueError:
        return None


def read_fan():
    ok, out = smc("fans")
    if not ok or not out:
        return {}
    kv = {}
    for tok in out.splitlines()[0].split()[1:]:
        k, _, v = tok.partition("=")
        kv[k] = float(v)
    return kv


def read_sensors():
    ok, out = smc("sensors")
    if not ok:
        return []
    rows = []
    for line in out.splitlines():
        m = re.match(r"^(\S+)\s*=\s*([\d.]+)$", line.strip())
        if m:
            rows.append([m.group(1), float(m.group(2))])
    rows.sort(key=lambda r: -r[1])
    return rows


def set_rpm(rpm):
    ok, out = smc("set", str(int(rpm)))
    with state_lock:
        state["forced"] = ok or state["forced"]
        state["error"] = None if ok else f"设置转速失败（是否用 sudo 运行？）: {out}"
    return ok


def set_auto():
    ok, out = smc("auto")
    with state_lock:
        if ok:
            state["forced"] = False
        state["error"] = None if ok else f"恢复自动失败: {out}"
    return ok


# ---------- 曲线 ----------

def active_curve(mode):
    if mode in PRESETS:
        return PRESETS[mode]
    if mode == "custom":
        with state_lock:
            return list(state["custom_curve"])
    return None


def interpolate(curve, t):
    if t <= curve[0][0]:
        return 0.0
    if t >= curve[-1][0]:
        return curve[-1][1]
    for (t1, p1), (t2, p2) in zip(curve, curve[1:]):
        if t1 <= t < t2:
            return p1 + (p2 - p1) * (t - t1) / (t2 - t1)
    return curve[-1][1]


def validate_curve(pts):
    if not isinstance(pts, list) or not 2 <= len(pts) <= 8:
        return "曲线需要 2~8 个点"
    try:
        pts = [[float(t), float(p)] for t, p in pts]
    except Exception:
        return "点格式应为 [温度, 转速rpm]"
    for t, p in pts:
        if not (25 <= t <= 110):
            return "温度需在 25~110°C 之间"
        if not (0 <= p <= FAN_MAX_RPM):
            return f"转速需在 0~{FAN_MAX_RPM} rpm 之间"
    for (t1, p1), (t2, p2) in zip(pts, pts[1:]):
        if t2 <= t1:
            return "温度必须严格递增"
        if p2 < p1:
            return "转速不能递减"
    return None


# ---------- 通知 ----------

def console_user():
    try:
        st = os.stat("/dev/console")
        return pwd.getpwuid(st.st_uid).pw_name, st.st_uid
    except Exception:
        return None, None


def notify(title, text):
    script = f'display notification "{text}" with title "{title}" sound name "Basso"'
    try:
        if os.geteuid() == 0:
            user, uid = console_user()
            if not user:
                return
            subprocess.run(["launchctl", "asuser", str(uid), "sudo", "-u", user,
                            "osascript", "-e", script], timeout=10, capture_output=True)
        else:
            subprocess.run(["osascript", "-e", script], timeout=10, capture_output=True)
    except Exception:
        pass


def maybe_notify(temp):
    with state_lock:
        enabled, threshold = state["notify_enabled"], state["notify_temp"]
    if not enabled or temp is None or temp < threshold:
        return
    now = time.time()
    if now - last_notify[0] >= NOTIFY_COOLDOWN:
        last_notify[0] = now
        notify("风扇控制", f"温度已达 {temp:.0f}°C（阈值 {threshold}°C）")


# ---------- powermetrics 性能采样（需 root）----------

def metrics_loop():
    if not state["is_root"]:
        return
    first = True
    while not shutdown_event.is_set():
        try:
            r = subprocess.run(
                ["powermetrics", "-i", "300", "-n", "1", "--samplers", "cpu_power,thermal"],
                capture_output=True, text=True, timeout=20)
            out = r.stdout
            if first:  # 留档原始输出，方便适配不同芯片的格式
                first = False
                try:
                    with open(PM_SAMPLE_LOG, "w") as f:
                        f.write(out)
                except Exception:
                    pass
            m = {}
            mw = re.search(r"^CPU Power:\s*(\d+)\s*mW", out, re.M)
            if mw:
                m["watts"] = round(int(mw.group(1)) / 1000, 2)
            pres = re.search(r"pressure level:\s*(\w+)", out)
            if pres:
                m["pressure"] = pres.group(1)
            p_freqs, e_freqs = [], []
            for cl, freq in re.findall(r"^([EP]\d*)-Cluster HW active frequency:\s*([\d.]+)\s*MHz", out, re.M):
                (p_freqs if cl.startswith("P") else e_freqs).append(float(freq))
            if p_freqs:
                m["p_freq"] = int(max(p_freqs))
            if e_freqs:
                m["e_freq"] = int(max(e_freqs))
            if m:
                m["sampled_at"] = int(time.time())
                with state_lock:
                    state["metrics"] = m
        except Exception:
            pass
        shutdown_event.wait(METRICS_INTERVAL)


# ---------- 烤机测试 ----------

def start_stress(seconds):
    stop_stress()
    n = os.cpu_count() or 4
    for _ in range(n):
        stress_procs.append(subprocess.Popen(
            [sys.executable, "-c", "while True:\n    pass"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
    with state_lock:
        state["stress_until"] = time.time() + seconds
    log(f"烤机开始: {n} 进程 × {seconds}s")


def stop_stress():
    for p in stress_procs:
        try:
            p.kill()
        except Exception:
            pass
    stress_procs.clear()
    with state_lock:
        state["stress_until"] = 0


# ---------- 开机自启 ----------

def daemon_plist_xml():
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key><string>{DAEMON_LABEL}</string>
    <key>ProgramArguments</key>
    <array>
        <string>/usr/bin/python3</string>
        <string>{os.path.join(DIR, 'fan_server.py')}</string>
        <string>--no-open</string>
    </array>
    <key>RunAtLoad</key><true/>
    <key>KeepAlive</key><dict><key>SuccessfulExit</key><false/></dict>
    <key>StandardOutPath</key><string>/tmp/fanserver.log</string>
    <key>StandardErrorPath</key><string>/tmp/fanserver.log</string>
</dict>
</plist>
"""


def autostart_enabled():
    return os.path.exists(DAEMON_PLIST)


def set_autostart(enable):
    if not state["is_root"]:
        return "需要 root 权限"
    try:
        if enable:
            with open(DAEMON_PLIST, "w") as f:
                f.write(daemon_plist_xml())
            os.chmod(DAEMON_PLIST, 0o644)
        else:
            subprocess.run(["launchctl", "bootout", f"system/{DAEMON_LABEL}"],
                           capture_output=True, timeout=10)
            if os.path.exists(DAEMON_PLIST):
                os.remove(DAEMON_PLIST)
        return None
    except Exception as e:
        return str(e)


# ---------- 控制循环 ----------

EMA_ALPHA = 0.5   # 温度平滑系数：控制决策用平滑值防止尖峰抖动，显示/历史仍用原始值
SENSOR_FAILURE_ERROR = "温度传感器连续读取失败，已恢复系统自动控制"


def control_loop():
    fan = read_fan()
    fan_min = int(fan.get("min", 1000))
    fan_max = int(fan.get("max", 4900))
    last_rpm = 0
    ema = None
    temp_failures = 0
    fail_safe_active = False
    while not shutdown_event.is_set():
        temp = read_temp()
        fan = read_fan()
        if temp is not None:
            temp_failures = 0
            fail_safe_active = False
            ema = temp if ema is None else EMA_ALPHA * temp + (1 - EMA_ALPHA) * ema
        else:
            temp_failures += 1
        with state_lock:
            if fan.get("mode") is not None:
                state["forced"] = bool(fan["mode"])
            mode = state["mode"]
            manual_rpm = state["manual_rpm"]
            base_rpm = state["base_rpm"]
            forced = state["forced"]
            metrics = state["metrics"]
            stress_until = state["stress_until"]
            state["temp"] = temp
            state["fan"] = fan
            if temp is not None and state["error"] == SENSOR_FAILURE_ERROR:
                state["error"] = None
        if temp is not None:
            row = (int(time.time()), temp, fan.get("actual"),
                   metrics.get("watts"), metrics.get("pressure"))
            history.append(row)
            append_history(row)
        maybe_notify(temp)
        if stress_until and time.time() >= stress_until:
            stop_stress()
            log("烤机结束")

        target = 0
        curve = active_curve(mode)
        if temp_failures >= TEMP_FAILURE_LIMIT:
            if not fail_safe_active or forced:
                if set_auto():
                    fail_safe_active = True
                    with state_lock:
                        state["error"] = SENSOR_FAILURE_ERROR
                    log(SENSOR_FAILURE_ERROR)
            last_rpm = 0
        elif mode == "manual":
            target = max(fan_min, min(fan_max, manual_rpm))
            if not forced or abs(target - last_rpm) >= 1:
                if set_rpm(target):
                    last_rpm = target
        elif mode == "auto":
            if forced:
                set_auto()
                last_rpm = 0
        elif curve and temp is not None and ema is not None:
            curve_rpm = interpolate(curve, ema)
            effective = max(curve_rpm, base_rpm)   # 常驻底速兜底
            if effective <= 0:
                if forced and ema < curve[0][0] - TEMP_HYST:
                    set_auto()
                    last_rpm = 0
            else:
                target = int(max(fan_min, min(fan_max, effective)))
                if not forced or abs(target - last_rpm) >= RPM_DEADBAND:
                    if set_rpm(target):
                        last_rpm = target
        with state_lock:
            state["target_rpm"] = target if state["forced"] else 0
        shutdown_event.wait(LOOP_INTERVAL)


# ---------- HTTP ----------

class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _host_ok(self):
        # 防 DNS rebinding：恶意网页把自己的域名解析到 127.0.0.1 后脚本调本地 API，
        # 但浏览器发出的 Host 头会是攻击者域名，据此拒绝
        host = (self.headers.get("Host") or "").split(":")[0].lower()
        return host in ("127.0.0.1", "localhost", "[::1]", "::1")

    def _origin_ok(self):
        origin = self.headers.get("Origin")
        if not origin:
            return True
        try:
            parsed = urlsplit(origin)
            return (parsed.scheme == "http"
                    and parsed.hostname in ("127.0.0.1", "localhost", "::1")
                    and parsed.port == self.server.server_port)
        except ValueError:
            return False

    def parse_request(self):
        ok = super().parse_request()
        if ok and not self._host_ok():
            self.send_error(403, "Forbidden: bad Host header")
            return False
        return ok

    def _send(self, code, body, ctype="application/json", headers=None):
        data = body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", f"{ctype}; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def _read_json_body(self):
        if not self._origin_ok():
            self._send(403, {"error": "forbidden origin"})
            return None
        ctype = self.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
        if ctype != "application/json":
            self._send(415, {"error": "content-type must be application/json"})
            return None
        try:
            length = int(self.headers.get("Content-Length", 0))
        except (TypeError, ValueError):
            self._send(400, {"error": "bad content-length"})
            return None
        if not 0 <= length <= MAX_REQUEST_BYTES:
            self._send(413, {"error": "request body too large"})
            return None
        try:
            body = json.loads(self.rfile.read(length) or b"{}")
        except (json.JSONDecodeError, UnicodeDecodeError):
            self._send(400, {"error": "bad json"})
            return None
        if not isinstance(body, dict):
            self._send(400, {"error": "json body must be an object"})
            return None
        return body

    def do_GET(self):
        if self.path in ("/", "/index.html"):
            try:
                with open(os.path.join(DIR, "index.html"), "rb") as f:
                    self._send(200, f.read(), "text/html")
            except FileNotFoundError:
                self._send(404, {"error": "index.html not found"})
        elif self.path == "/api/status":
            with state_lock:
                snap = {k: v for k, v in state.items()}
            snap["history"] = list(history)[-CHART_POINTS:]
            snap["presets"] = PRESETS
            snap["autostart"] = autostart_enabled()
            snap["now"] = time.time()
            self._send(200, snap)
        elif self.path == "/api/sensors":
            self._send(200, {"sensors": read_sensors()})
        elif self.path == "/api/export":
            buf = io.StringIO()
            w = csv.writer(buf)
            w.writerow(["timestamp", "time", "temp_c", "fan_rpm", "cpu_watts", "pressure"])
            for ts, t, rpm, watts, pres in list(history):
                w.writerow([ts, time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts)),
                            t, rpm, watts, pres])
            self._send(200, buf.getvalue().encode("utf-8-sig"), "text/csv",
                       {"Content-Disposition": "attachment; filename=fanctl_history.csv"})
        else:
            self._send(404, {"error": "not found"})

    def do_POST(self):
        body = self._read_json_body()
        if body is None:
            return

        if self.path == "/api/mode":
            mode = body.get("mode")
            if mode not in ("auto", "manual", "custom", *PRESETS):
                return self._send(400, {"error": f"unknown mode: {mode}"})
            manual_rpm = None
            if mode == "manual" and "rpm" in body:
                try:
                    manual_rpm = int(body["rpm"])
                except (TypeError, ValueError):
                    return self._send(400, {"error": "rpm 应为整数"})
                if not 0 <= manual_rpm <= FAN_MAX_RPM:
                    return self._send(400, {"error": f"转速需在 0~{FAN_MAX_RPM} 之间"})
            with state_lock:
                state["mode"] = mode
                if manual_rpm is not None:
                    state["manual_rpm"] = manual_rpm
            if mode == "auto":
                set_auto()
            save_config()
            self._send(200, {"ok": True, "mode": mode})

        elif self.path == "/api/curve":
            pts = body.get("curve")
            err = validate_curve(pts)
            if err:
                return self._send(400, {"error": err})
            with state_lock:
                state["custom_curve"] = [[float(t), float(p)] for t, p in pts]
            save_config()
            self._send(200, {"ok": True})

        elif self.path == "/api/base":
            try:
                rpm = int(body.get("rpm", 0))
            except (TypeError, ValueError):
                return self._send(400, {"error": "rpm 应为整数"})
            if not 0 <= rpm <= FAN_MAX_RPM:
                return self._send(400, {"error": f"底速需在 0~{FAN_MAX_RPM} 之间"})
            with state_lock:
                state["base_rpm"] = rpm
            save_config()
            self._send(200, {"ok": True, "base_rpm": rpm})

        elif self.path == "/api/notify":
            try:
                notify_temp = int(body["temp"]) if "temp" in body else None
            except (TypeError, ValueError):
                return self._send(400, {"error": "temp 应为整数"})
            if "enabled" in body and type(body["enabled"]) is not bool:
                return self._send(400, {"error": "enabled 应为布尔值"})
            with state_lock:
                if notify_temp is not None:
                    state["notify_temp"] = max(60, min(110, notify_temp))
                if "enabled" in body:
                    state["notify_enabled"] = body["enabled"]
            save_config()
            self._send(200, {"ok": True})

        elif self.path == "/api/stress":
            action = body.get("action")
            if action == "start":
                try:
                    sec = max(10, min(STRESS_MAX_SEC, int(body.get("seconds", 60))))
                except (TypeError, ValueError):
                    return self._send(400, {"error": "seconds 应为整数"})
                start_stress(sec)
                self._send(200, {"ok": True, "seconds": sec})
            elif action == "stop":
                stop_stress()
                self._send(200, {"ok": True})
            else:
                self._send(400, {"error": "action: start|stop"})

        elif self.path == "/api/autostart":
            if type(body.get("enable")) is not bool:
                return self._send(400, {"error": "enable 应为布尔值"})
            err = set_autostart(body["enable"])
            if err:
                return self._send(400, {"error": err})
            self._send(200, {"ok": True, "autostart": autostart_enabled()})

        elif self.path == "/api/quit":
            self._send(200, {"ok": True})
            threading.Thread(target=shutdown, daemon=True).start()
        else:
            self._send(404, {"error": "not found"})


httpd = None


def shutdown(*_):
    if shutdown_event.is_set():
        return
    shutdown_event.set()
    stop_stress()
    set_auto()
    log("已恢复系统自动控制，退出。")
    if httpd:
        threading.Thread(target=httpd.shutdown, daemon=True).start()


def main():
    global httpd
    if not os.access(SMC, os.X_OK):
        sys.exit(f"找不到 {SMC}，先编译: clang -O2 -framework IOKit -o smc_fan smc_fan.c")
    if not state["is_root"]:
        log("警告: 未以 root 运行，只能查看、无法控制风扇/采样功耗（用 sudo 重启获得完整功能）")

    # 转速上限以硬件上报为准（不同机型风扇范围不同）
    global FAN_MAX_RPM
    hw = read_fan()
    if hw.get("max"):
        FAN_MAX_RPM = int(hw["max"])

    load_config()
    load_history()
    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, shutdown)
    atexit.register(set_auto)
    atexit.register(stop_stress)

    threading.Thread(target=control_loop, daemon=True).start()
    threading.Thread(target=metrics_loop, daemon=True).start()

    port = PORT
    if "--port" in sys.argv:
        port = int(sys.argv[sys.argv.index("--port") + 1])
    httpd = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    url = f"http://127.0.0.1:{port}"
    log(f"fanctl v{VERSION} 仪表盘: {url}  (Ctrl+C 退出并恢复自动控制)")
    if "--no-open" not in sys.argv:
        subprocess.Popen(["open", url])
    try:
        httpd.serve_forever()
    finally:
        shutdown()


if __name__ == "__main__":
    main()
