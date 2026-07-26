#!/usr/bin/env python3
"""fan_server 纯逻辑单元测试（不触碰 SMC 硬件）。运行: python3 -m unittest discover tests"""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import fan_server as fs


class TestInterpolate(unittest.TestCase):
    CURVE = [[50, 1500], [60, 2500], [72, 3600], [82, 4900]]

    def test_below_first_point_returns_zero(self):
        self.assertEqual(fs.interpolate(self.CURVE, 40), 0.0)
        self.assertEqual(fs.interpolate(self.CURVE, 50), 0.0)

    def test_above_last_point_clamps(self):
        self.assertEqual(fs.interpolate(self.CURVE, 82), 4900)
        self.assertEqual(fs.interpolate(self.CURVE, 100), 4900)

    def test_midpoint_linear(self):
        self.assertAlmostEqual(fs.interpolate(self.CURVE, 55), 2000, delta=1)
        self.assertAlmostEqual(fs.interpolate(self.CURVE, 66), 3050, delta=1)

    def test_monotonic(self):
        prev = -1
        for temp10 in range(500, 900, 5):
            v = fs.interpolate(self.CURVE, temp10 / 10)
            self.assertGreaterEqual(v, prev)
            prev = v


class TestValidateCurve(unittest.TestCase):
    def test_valid(self):
        self.assertIsNone(fs.validate_curve([[45, 1800], [75, 4900]]))
        self.assertIsNone(fs.validate_curve([[50, 0], [60, 2000], [80, 4900]]))

    def test_too_few_points(self):
        self.assertIsNotNone(fs.validate_curve([[50, 1000]]))

    def test_temp_not_increasing(self):
        self.assertIsNotNone(fs.validate_curve([[60, 1000], [50, 2000]]))
        self.assertIsNotNone(fs.validate_curve([[60, 1000], [60, 2000]]))

    def test_rpm_decreasing(self):
        self.assertIsNotNone(fs.validate_curve([[50, 3000], [60, 1000]]))

    def test_out_of_range(self):
        self.assertIsNotNone(fs.validate_curve([[10, 1000], [60, 2000]]))
        self.assertIsNotNone(fs.validate_curve([[50, 1000], [60, 99999]]))

    def test_bad_shape(self):
        self.assertIsNotNone(fs.validate_curve("not a list"))
        self.assertIsNotNone(fs.validate_curve([["a", "b"], [1, 2]]))


class TestMigrateCurve(unittest.TestCase):
    def test_percent_curve_migrates_to_rpm(self):
        out = fs.migrate_curve([[55, 0], [65, 40], [88, 100]])
        self.assertEqual(out[0][1], 0)                # 0% 保持 0（自动区）
        self.assertEqual(out[1][1], 2560)             # 1000 + 3900*0.40
        self.assertEqual(out[2][1], 4900)             # 100% = 满速

    def test_rpm_curve_untouched(self):
        curve = [[50, 1500], [80, 4900]]
        self.assertEqual(fs.migrate_curve(curve), curve)

    def test_empty_passthrough(self):
        self.assertEqual(fs.migrate_curve([]), [])


if __name__ == "__main__":
    unittest.main()
