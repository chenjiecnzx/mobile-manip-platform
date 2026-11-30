"""rosorin_driver.chassis 的单元测试：麦轮逆解和速度指令超时。"""
import math
import random
import unittest

from rosorin_driver.chassis import ROSORIN_PRO, CmdTimeout, Geometry, twist_to_motor_rps

GEO = ROSORIN_PRO
K = (GEO.wheelbase_m + GEO.track_m) / 2            # lx + ly，米
RPS_PER_MPS = 1 / (math.pi * GEO.wheel_diameter_m)  # 1 米每秒滚动线速度对应的转速，转每秒


def rolling_speeds(rps):
    """把电机指令还原成四轮的滚动线速度（米每秒）：右侧两个电机取反回来。"""
    m1, m2, m3, m4 = (r / RPS_PER_MPS for r in rps)
    return m1, m2, -m3, -m4  # 左前、左后、右前、右后


def forward_kinematics(fl, rl, fr, rr):
    """正解，与逆解独立推导：四个方程取最小二乘，k = lx + ly。"""
    vx = (fl + rl + fr + rr) / 4
    vy = (-fl + rl + fr - rr) / 4
    wz = (-fl - rl + fr + rr) / (4 * K)
    return vx, vy, wz


class InverseKinematicsTest(unittest.TestCase):
    def test_forward_only(self):
        # 0.1 米每秒前进：四轮同速前滚，0.1/(π*0.08) ≈ 0.3979 转每秒；右侧指令取反
        n = 0.1 / (math.pi * 0.08)
        expected = (n, n, -n, -n)
        for got, want in zip(twist_to_motor_rps(0.1, 0.0, 0.0), expected):
            self.assertAlmostEqual(got, want, places=12)
        self.assertAlmostEqual(n, 0.39789, places=5)

    def test_rotation_only(self):
        # 逆时针 1 弧度每秒：左侧后滚、右侧前滚，滚动线速度大小都是 k*wz
        fl, rl, fr, rr = rolling_speeds(twist_to_motor_rps(0.0, 0.0, 1.0))
        for v in (fl, rl):
            self.assertAlmostEqual(v, -K, places=12)
        for v in (fr, rr):
            self.assertAlmostEqual(v, K, places=12)

    def test_lateral_only(self):
        # 向左横移：左前、右后后滚，左后、右前前滚
        fl, rl, fr, rr = rolling_speeds(twist_to_motor_rps(0.0, 0.1, 0.0))
        self.assertAlmostEqual(fl, -0.1, places=12)
        self.assertAlmostEqual(rl, 0.1, places=12)
        self.assertAlmostEqual(fr, 0.1, places=12)
        self.assertAlmostEqual(rr, -0.1, places=12)

    def test_round_trip_with_forward_kinematics(self):
        rng = random.Random(0)
        for _ in range(1000):
            twist = (rng.uniform(-1, 1), rng.uniform(-1, 1), rng.uniform(-3, 3))
            wheels = rolling_speeds(twist_to_motor_rps(*twist))
            # 麦轮的相容条件：前两轮之和等于后两轮之和
            self.assertAlmostEqual(wheels[0] + wheels[2], wheels[1] + wheels[3], places=9)
            for got, want in zip(forward_kinematics(*wheels), twist):
                self.assertAlmostEqual(got, want, places=9)

    def test_zero_has_no_negative_zero(self):
        # -0.0 打成报文与 0.0 差一个符号位，零速必须全是 +0.0
        for twist in ((0.0, 0.0, 0.0), (-0.0, -0.0, -0.0)):
            for v in twist_to_motor_rps(*twist):
                self.assertEqual(math.copysign(1.0, v), 1.0)

    def test_not_finite_rejected(self):
        for bad in (float("nan"), float("inf"), float("-inf")):
            for twist in ((bad, 0.0, 0.0), (0.0, bad, 0.0), (0.0, 0.0, bad)):
                with self.assertRaises(ValueError):
                    twist_to_motor_rps(*twist)

    def test_other_geometry(self):
        # 轮径加倍，转速减半
        big = Geometry(GEO.wheelbase_m, GEO.track_m, 2 * GEO.wheel_diameter_m)
        for a, b in zip(twist_to_motor_rps(0.2, 0.1, 0.5, big), twist_to_motor_rps(0.2, 0.1, 0.5)):
            self.assertAlmostEqual(a, b / 2, places=12)


class CmdTimeoutTest(unittest.TestCase):
    def test_expired_before_any_command(self):
        self.assertTrue(CmdTimeout(0.5).expired(0.0))

    def test_boundary(self):
        t = CmdTimeout(0.5)
        t.feed(10.0)
        self.assertFalse(t.expired(10.4))
        self.assertFalse(t.expired(10.5))  # 正好 0.5 秒还不算超时
        self.assertTrue(t.expired(10.5001))

    def test_stays_expired_until_next_command(self):
        t = CmdTimeout(0.5)
        t.feed(0.0)
        for now in (0.6, 0.7, 5.0, 100.0):
            self.assertTrue(t.expired(now))
        t.feed(100.0)
        self.assertFalse(t.expired(100.1))

    def test_bad_timeout_rejected(self):
        for bad in (0.0, -0.5, float("nan"), float("inf")):
            with self.assertRaises(ValueError):
                CmdTimeout(bad)


if __name__ == "__main__":
    unittest.main()
