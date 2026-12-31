"""时钟估算、锚定门槛与保守边界测试（无任何网络/真实时间源）。"""
from __future__ import annotations

import unittest
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from usvisa_v3.clock import Clock, ClockAnchor, ClockError, anchor_from_two
from usvisa_v3.releases import CHINA


@dataclass
class Sample:
    ok: bool = True
    date_header: float | None = 1_800_000_000.0
    started_mono: float = 100.0
    received_mono: float = 100.2
    wall_now: float | None = 1_800_000_000.0


class ClockEstimateTests(unittest.TestCase):
    def test_clock_estimate_formula(self):
        sample = Sample(date_header=1_800_000_000.0, started_mono=10.0, received_mono=11.2)
        server, uncertainty = Clock.estimate(sample)
        self.assertAlmostEqual(uncertainty, 0.5 + 1.2 / 2.0, places=6)
        self.assertAlmostEqual(server, 1_800_000_000.0 + 0.5 + 1.2 / 2.0, places=6)

    def test_clock_estimate_rejects_missing_date_or_bad_sample(self):
        self.assertIsNone(Clock.estimate(Sample(date_header=None)))
        self.assertIsNone(Clock.estimate(Sample(ok=False)))
        self.assertIsNone(Clock.estimate(Sample(date_header="bad")))
        self.assertIsNone(Clock.estimate(None))

    def test_clock_missing_date_fails_startup(self):
        with self.assertRaises(ClockError):
            Clock.from_samples([Sample(date_header=None), Sample(date_header=None)])
        with self.assertRaises(ClockError):
            Clock.from_samples([])
        # 可用 Date 但 RTT 过大(uncertainty>1.5)同样不可用
        slow = Sample(date_header=1_800_000_000.0, started_mono=0.0, received_mono=2.2)
        with self.assertRaises(ClockError):
            Clock.from_samples([slow])

    def test_clock_from_samples_picks_smallest_uncertainty(self):
        fast = Sample(date_header=1_800_000_002.0, started_mono=10.0, received_mono=10.2)
        slower = Sample(date_header=1_800_000_001.0, started_mono=10.0, received_mono=10.8)
        clock, accepted = Clock.from_samples([slower, fast], mono_fn=lambda: 20.0, wall_fn=lambda: 1_800_000_010.2)
        anchor = clock.snapshot()
        self.assertAlmostEqual(anchor.uncertainty, 0.6)
        self.assertAlmostEqual(anchor.server, 1_800_000_002.0 + 0.5 + 0.1, places=6)
        self.assertEqual(anchor.mono, 10.2)
        self.assertEqual(len(accepted), 1)
        self.assertAlmostEqual(accepted[0][0], anchor.server)
        self.assertAlmostEqual(accepted[0][1], anchor.uncertainty)

    def test_clock_offset_uses_receive_wall_and_does_not_block(self):
        # wall=server 精确对齐：接收时 wall = 1_800_000_000 + 0.2；Date 秒级截断 +0.5 中值 => 偏移约 +0.4s
        sample = Sample(date_header=1_800_000_000.0, started_mono=10.0, received_mono=10.2,
                        wall_now=1_800_000_000.0)
        clock, _ = Clock.from_samples([sample])
        self.assertAlmostEqual(clock.snapshot().wall_offset, 0.5 + 0.1 - 0.2, places=6)
        # 大偏移只赋值，不抛异常（>2s 提示由 main_loop 决定）
        far = Sample(date_header=1_800_000_100.0, started_mono=10.0, received_mono=10.2,
                     wall_now=1_800_000_000.0)
        clock2, accepted = Clock.from_samples([far])
        self.assertTrue(accepted)
        self.assertGreater(abs(clock2.snapshot().wall_offset), 2.0)

    def test_anchor_from_two(self):
        clock = Clock()
        a = Sample(date_header=1_800_000_010.0, started_mono=1.0, received_mono=1.6)
        b = Sample(date_header=1_800_000_010.0, started_mono=1.0, received_mono=1.2)
        result = anchor_from_two(clock, [a, b])
        self.assertIs(result, clock)
        self.assertAlmostEqual(clock.snapshot().uncertainty, 0.6)
        self.assertEqual(clock.snapshot().mono, 1.2)
        with self.assertRaises(ClockError):
            anchor_from_two(Clock(), [Sample(date_header=None)])


class ClockReanchorTests(unittest.TestCase):
    def setUp(self):
        self.mono = [1000.0]
        self.wall = [1_800_000_000.0]
        base = Sample(date_header=1_800_000_000.0, started_mono=999.9, received_mono=1000.0,
                      wall_now=1_799_999_999.9)
        self.clock, _ = Clock.from_samples([base], mono_fn=lambda: self.mono[0], wall_fn=lambda: self.wall[0])
        self.assertAlmostEqual(self.clock.snapshot().uncertainty, 0.55)
        self.assertEqual(self.clock.snapshot().mono, 1000.0)

    def _sample(self, *, rtt=0.2, date=1_800_000_060.0, wall_start=1_800_000_059.9, received=1060.0):
        return Sample(date_header=date, started_mono=received - rtt, received_mono=received,
                      wall_now=wall_start)

    def test_clock_reanchor_accepts_better_or_equal_within_0_2(self):
        self.mono[0] = 1060.0
        # uncertainty 0.75 <= 0.55+0.2 接受
        ok = self.clock.apply_egress_sample(self._sample(rtt=0.5, date=1_800_000_060.0, received=1060.0))
        self.assertTrue(ok)
        self.assertAlmostEqual(self.clock.snapshot().uncertainty, 0.75)
        # 再接受需 <= 0.95
        self.mono[0] = 1120.0
        self.assertFalse(self.clock.apply_egress_sample(
            self._sample(rtt=1.0, date=1_800_000_120.0, received=1120.0)))
        self.assertAlmostEqual(self.clock.snapshot().uncertainty, 0.75)

    def test_clock_slow_sample_not_reanchor(self):
        self.mono[0] = 1060.0
        # rtt 3.2 => uncertainty 2.1 > 1.5 直接丢弃，即使满足时间门槛/精度更差
        self.assertFalse(self.clock.apply_egress_sample(
            self._sample(rtt=3.2, date=1_800_000_060.0, received=1060.0)))
        self.assertAlmostEqual(self.clock.snapshot().uncertainty, 0.55)
        self.assertEqual(self.clock.snapshot().mono, 1000.0)
        # 无 Date 也丢弃
        self.assertFalse(self.clock.apply_egress_sample(
            Sample(ok=True, date_header=None, started_mono=1059.8, received_mono=1060.0)))
        self.assertFalse(self.clock.apply_egress_sample(Sample(ok=False)))

    def test_clock_reanchor_after_900s_accepts_worse_within_1_5(self):
        # 未满 900s 时更差的样本被拒绝
        self.mono[0] = 1899.0
        self.assertFalse(self.clock.apply_egress_sample(
            self._sample(rtt=2.0, date=1_800_000_899.0, received=1899.0)))
        # 满 900s 后允许 <=1.5 的样本重锚
        self.mono[0] = 1900.0
        self.assertTrue(self.clock.apply_egress_sample(
            self._sample(rtt=2.0, date=1_800_000_900.0, received=1900.0)))
        anchor = self.clock.snapshot()
        self.assertEqual(anchor.mono, 1900.0)
        self.assertAlmostEqual(anchor.uncertainty, 1.5)
        self.assertAlmostEqual(anchor.server, 1_800_000_900.0 + 0.5 + 1.0, places=6)

    def test_clock_apply_sample_uses_sample_received_mono_not_now(self):
        self.mono[0] = 1100.0
        sample = self._sample(rtt=0.2, date=1_800_000_050.0, wall_start=1_800_000_049.9,
                              received=1050.0)
        self.assertTrue(self.clock.apply_egress_sample(sample))
        self.assertEqual(self.clock.snapshot().mono, 1050.0)


class ClockBoundsTests(unittest.TestCase):
    def _clock(self, server=1_800_000_000.0, mono=100.0, uncertainty=0.8):
        c = Clock(ClockAnchor(mono, server, uncertainty), mono_fn=lambda: mono)
        return c

    def test_clock_now_lb_ub_bounds(self):
        mono = [100.0]
        c = Clock(ClockAnchor(100.0, 1_800_000_000.0, 0.8), mono_fn=lambda: mono[0])
        now = c.now()
        self.assertEqual(now.tzinfo, CHINA)
        self.assertAlmostEqual(now.timestamp(), 1_800_000_000.0)
        self.assertAlmostEqual(c.now_lb().timestamp(), 1_800_000_000.0 - 0.8)
        self.assertAlmostEqual(c.now_ub().timestamp(), 1_800_000_000.0 + 0.8)
        mono[0] = 105.5
        self.assertAlmostEqual(c.now().timestamp(), 1_800_000_005.5)
        self.assertAlmostEqual(c.now_lb().timestamp(), 1_800_000_004.7)
        self.assertAlmostEqual(c.now_ub().timestamp(), 1_800_000_006.3)

    def test_clock_unanchored_raises(self):
        c = Clock()
        self.assertFalse(c.anchored)
        for fn in (c.snapshot, c.now, c.now_lb, c.now_ub):
            with self.assertRaises(ClockError):
                fn()
        self.assertFalse(c.apply_egress_sample(Sample(ok=False)))

    def test_clock_wall_clock_jump_does_not_affect_monotonic_wait(self):
        mono = [500.0]
        wall = [1_800_000_000.0]
        sample = Sample(date_header=1_800_000_000.0, started_mono=499.8, received_mono=500.0,
                        wall_now=1_799_999_999.8)
        c, _ = Clock.from_samples([sample], mono_fn=lambda: mono[0], wall_fn=lambda: wall[0])
        before = c.now_lb()
        wall[0] += 3600.0  # 本机墙钟前跳 1 小时
        mono[0] += 10.0
        after = c.now_lb()
        self.assertAlmostEqual((after - before).total_seconds(), 10.0, places=6)
        wall[0] -= 7200.0  # 墙钟后跳
        mono[0] += 10.0
        self.assertAlmostEqual((c.now_lb() - after).total_seconds(), 10.0, places=6)

    def test_release_no_early_fire_under_uncertainty(self):
        uncertainty = 0.8
        mono = [100.0]
        target_wall = 1_800_000_010.0
        c = Clock(ClockAnchor(100.0, 1_800_000_000.0, uncertainty), mono_fn=lambda: mono[0])
        target = datetime.fromtimestamp(target_wall, CHINA)
        # 服务器真实时间在锚点误差内可能已到，但 now_lb 未到 => 绝不触发
        mono[0] = 109.0
        self.assertLess(c.now_lb(), target)
        mono[0] = 109.7
        self.assertLess(c.now_lb(), target)
        mono[0] = 110.81
        self.assertGreaterEqual(c.now_lb(), target)

    def test_release_worst_late_le_2x_uncertainty(self):
        uncertainty = 0.8
        target_wall = 1_800_000_010.0
        # 真实服务器时间取估计的最早可能值(估计 - uncertainty)，观察触发时刻相对真实时间的最大延迟
        true_at_anchor = 1_800_000_000.0 - uncertainty
        mono = [100.0]
        c = Clock(ClockAnchor(100.0, 1_800_000_000.0, uncertainty), mono_fn=lambda: mono[0])
        target = datetime.fromtimestamp(target_wall, CHINA)
        fired_at = None
        for step in range(1, 2000):
            mono[0] = 100.0 + step * 0.01
            if c.now_lb() >= target:
                fired_at = 100.0 + step * 0.01
                break
        self.assertIsNotNone(fired_at)
        true_fire = 100.0 + (target_wall - true_at_anchor)
        late = fired_at - true_fire
        self.assertGreaterEqual(late, 0.0)
        self.assertLessEqual(late, 2.0 * uncertainty + 1e-6)
        self.assertLessEqual(2.0 * uncertainty, 3.0)

    def test_clock_uncertainty_never_allows_early_fire(self):
        # 任取锚点估计偏晚(误差 -u)：now_lb 仍不早于真实时间
        uncertainty = 1.5
        mono = [0.0]
        c = Clock(ClockAnchor(0.0, 1_800_000_000.0, uncertainty), mono_fn=lambda: mono[0])
        for sec in range(0, 20):
            mono[0] = float(sec)
            # 真实时间下界 = 估计 - uncertainty
            true_lower = 1_800_000_000.0 - uncertainty + sec
            self.assertLessEqual(c.now_lb().timestamp(), true_lower + 1e-9)


if __name__ == "__main__":
    unittest.main()
