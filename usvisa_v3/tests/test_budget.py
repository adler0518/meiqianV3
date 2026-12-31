"""会话预算到期、窗口相交延期（多领馆并集取最小 end）与 lifetime 硬上限测试。"""
from __future__ import annotations

import unittest
from datetime import datetime, timedelta
from types import SimpleNamespace

from usvisa_v3.budget import Budget
from usvisa_v3.clock import Clock, ClockAnchor
from usvisa_v3.releases import CHINA, Release


class StubClock:
    def __init__(self, mono: float, wall_epoch: float):
        self.mono = float(mono)
        self.wall_epoch = float(wall_epoch)
        self.anchored = True

    def now(self) -> datetime:
        return datetime.fromtimestamp(self.wall_epoch + (self.mono - self.start_mono), CHINA)

    start_mono = 0.0


class WallLinkedClock:
    """clock.now() 与 mono 同步推进：wall = base_wall + (mono - base_mono)。"""

    def __init__(self, base_mono: float, base_wall: datetime):
        self.base_mono = float(base_mono)
        self.base_wall = base_wall
        self.mono = float(base_mono)
        self.anchored = True

    def set_mono(self, mono: float):
        self.mono = float(mono)

    def now(self) -> datetime:
        return self.base_wall + timedelta(seconds=self.mono - self.base_mono)

    def snapshot(self):
        return SimpleNamespace(mono=self.mono, server=self.now().timestamp(),
                               wall_offset=0.0, uncertainty=0.5)


class BudgetTests(unittest.TestCase):
    def _budget(self, releases, *, session_start=1000.0, max_session=25.0, lifetime=60.0,
                ready_lead=15.0):
        return Budget(session_start, max_session, lifetime,
                      releases=lambda: list(releases), ready_lead_minutes=ready_lead)

    def _clock(self, mono=1000.0):
        clock = WallLinkedClock(1000.0, datetime(2026, 6, 1, 14, 0, 0, tzinfo=CHINA))
        clock.set_mono(mono)
        return clock

    def _check(self, budget, now):
        return budget.check(now, self._clock(now))

    def _rel(self, at_seconds: float, window_seconds: float = 30.0, post="上海"):
        # at_seconds 为相对 session_start_mono(=1000) 的绝对 mono 值
        base = datetime(2026, 6, 1, 14, 0, 0, tzinfo=CHINA)
        return Release(base + timedelta(seconds=at_seconds - 1000.0), post, window_seconds)

    def test_budget_before_expiry_ok(self):
        budget = self._budget([])
        clock = self._clock(2499.0)
        self.assertEqual(budget.budget_expires_mono, 1000.0 + 25 * 60.0)
        self.assertEqual(budget.hard_cap_mono, 1000.0 + 55 * 60.0)
        dec = budget.check(2499.0, clock)
        self.assertEqual((dec.action, dec.reason), ("ok", ""))
        self.assertEqual(budget.state_name(), "normal")

    def test_budget_expiry_no_candidate_stops(self):
        # 放号在 expiry 前 15 分钟窗口之外（at=3200 => at-900=2300 > 2500? 否 => 2300<=2500<=3230 是候选！）
        # 用 at=3500 => at-900=2600 > 2500 => 非候选
        budget = self._budget([self._rel(3500.0)])
        dec = self._check(budget, 2500.0)
        self.assertEqual((dec.action, dec.reason, dec.level), ("stop", "session_budget", "strong"))

    def test_budget_expiry_after_window_end_stops(self):
        # 窗口在预算到期前已结束：at=2400 end=2430 < 2500
        budget = self._budget([self._rel(2400.0)])
        dec = self._check(budget, 2500.0)
        self.assertEqual((dec.action, dec.reason), ("stop", "session_budget"))

    def test_budget_extended_to_window_end(self):
        budget = self._budget([self._rel(2570.0)])  # end 2600
        dec = self._check(budget, 2500.0)
        self.assertEqual(dec.action, "extended")
        self.assertEqual(dec.reason, "session_budget_extended")
        self.assertEqual(dec.level, "strong")
        self.assertEqual(dec.extend_until_mono, 2600.0)
        self.assertTrue(budget.allowed_extended)
        self.assertEqual(budget.state_name(), "extended")
        # 扩展期内继续返回 extended
        dec2 = self._check(budget, 2599.0)
        self.assertEqual(dec2.action, "extended")
        self.assertEqual(dec2.extend_until_mono, 2600.0)
        # 扩展到期即停
        dec3 = self._check(budget, 2600.0)
        self.assertEqual((dec3.action, dec3.reason, dec3.level), ("stop", "session_budget", "strong"))

    def test_budget_extension_any_post_union_min_end(self):
        # 上海窗口 end=2700，北京窗口 end=2600；两者都与 expiry 相交 => 取最小 end 2600
        rels = [self._rel(2670.0, post="上海"), self._rel(2570.0, post="北京")]
        budget = self._budget(rels)
        dec = self._check(budget, 2500.0)
        self.assertEqual(dec.action, "extended")
        self.assertEqual(dec.extend_until_mono, 2600.0)
        # 反序同样取最小
        budget2 = self._budget(list(reversed(rels)))
        self.assertEqual(self._check(budget2, 2500.0).extend_until_mono, 2600.0)

    def test_budget_extension_boundary_start_and_end(self):
        # expiry 恰好等于 r.at - ready_lead (start) 与 r.end 均应视为相交
        start = self._rel(3400.0, window_seconds=30.0)  # at-900=2500
        budget = self._budget([start], ready_lead=15.0)
        self.assertEqual(self._check(budget, 2500.0).action, "extended")
        # 偏移 1 秒超出 lead 窗口 => 不相交
        budget2 = self._budget([self._rel(3401.0, window_seconds=30.0)], ready_lead=15.0)
        self.assertEqual(self._check(budget2, 2500.0).action, "stop")
        # expiry 恰在 r.end：虽属候选但 extend_until==now，无剩余延长期 => stop
        budget3 = self._budget([self._rel(2470.0, window_seconds=30.0)])
        self.assertEqual(self._check(budget3, 2500.0).action, "stop")
        # 窗口 end 比 expiry 晚 1 秒 => 延长 1 秒
        budget3b = self._budget([self._rel(2471.0, window_seconds=30.0)])
        dec3b = self._check(budget3b, 2500.0)
        self.assertEqual(dec3b.action, "extended")
        self.assertEqual(dec3b.extend_until_mono, 2501.0)
        # 超过 r.end => 不相交
        budget4 = self._budget([self._rel(2469.0, window_seconds=30.0)])
        self.assertEqual(self._check(budget4, 2500.0).action, "stop")

    def test_budget_extension_capped_by_hard_cap(self):
        # lifetime 20 => hard_cap = 1000 + (20-5)*60 = 1900s
        # max_session 10 => budget_expires = 1000 + 600 = 1600s
        # 放号 14:15（mono 1900）end=14:15:30（mono 1930）；预算 14:10 到期可延至窗口 end，但被硬上限 1900 截断
        budget = Budget(1000.0, 10.0, 20.0,
                        releases=lambda: [self._rel(1900.0, window_seconds=30.0)])
        dec = self._check(budget, 1600.0)
        self.assertEqual(dec.action, "extended")
        self.assertEqual(dec.extend_until_mono, 1900.0)
        dec2 = self._check(budget, 1899.0)
        self.assertEqual(dec2.action, "extended")
        dec3 = self._check(budget, 1900.0)
        self.assertEqual((dec3.action, dec3.reason, dec3.level), ("stop", "session_hard_cap", "critical"))

    def test_budget_hard_cap_critical_priority(self):
        # 即使处于扩展期，到硬上限必须 critical 停止
        budget = self._budget([self._rel(2000.0, window_seconds=30.0)], max_session=25.0, lifetime=30.0)
        # hard_cap = 1000 + 25*60 = 2500 == budget_expires
        dec = self._check(budget, 2500.0)
        self.assertEqual((dec.action, dec.reason, dec.level), ("stop", "session_hard_cap", "critical"))

    def test_budget_overdue_after_window_end_stops(self):
        # now 已过预算到期且超过窗口 end：即使窗口曾相交也不能延期
        budget = self._budget([self._rel(2570.0)])  # end 2600
        dec = self._check(budget, 2700.0)
        self.assertEqual((dec.action, dec.reason), ("stop", "session_budget"))

    def test_budget_ready_lead_configurable(self):
        # 放号 at=2800 end=2830；expiry=2500 => expiry 距离 at 300s
        rel = self._rel(2800.0)
        lead15 = self._budget([rel], ready_lead=15.0)
        self.assertEqual(self._check(lead15, 2500.0).action, "extended")
        lead4 = self._budget([rel], ready_lead=4.0)  # 240s lead < 300s 间隔
        self.assertEqual(self._check(lead4, 2500.0).action, "stop")

    def test_budget_uses_real_releases_for_all_posts_with_overrides(self):
        # 2026-06-01 是周一。上海 15:00；北京 15:10。起点 14:00，max_session 60 => expiry 15:00
        base_wall = datetime(2026, 6, 1, 14, 0, 0, tzinfo=CHINA)
        clock = WallLinkedClock(0.0, base_wall)
        clock.set_mono(3600.0)
        budget = Budget(0.0, 60.0, 90.0, posts=["上海", "北京"],
                        overrides={"上海": "周一 15:00", "北京": "周一 15:10"},
                        window_seconds=30.0)
        dec = budget.check(3600.0, clock)
        # 上海 end = 15:00:30（3600+30），北京 end = 15:10:30（4200+30）=> 取最小 3630
        self.assertEqual(dec.action, "extended")
        self.assertEqual(dec.extend_until_mono, 3630.0)
        # 只有北京配置时，可取到北京窗口 end 4230
        budget2 = Budget(0.0, 60.0, 90.0, posts=["北京"],
                         overrides={"北京": "周一 15:10"}, window_seconds=30.0)
        dec2 = budget2.check(3600.0, clock)
        self.assertEqual(dec2.action, "extended")
        self.assertEqual(dec2.extend_until_mono, 4230.0)

    def test_budget_does_not_switch_session_or_reset_start(self):
        budget = self._budget([])
        starts = (budget.session_start_mono, budget.budget_expires_mono, budget.hard_cap_mono)
        self._check(budget, 1000.0)
        self._check(budget, 2500.0)
        self.assertEqual((budget.session_start_mono, budget.budget_expires_mono, budget.hard_cap_mono), starts)

    def test_budget_expires_at_remaining_and_state_name(self):
        budget = self._budget([])
        # 未锚定时无 expires_at
        unanchored = Clock()
        self.assertIsNone(budget.expires_at(None))
        self.assertIsNone(budget.expires_at(unanchored))
        # 锚定：Anchor.mono 对应服务器时间 1_800_000_000；现在 mono=1100 => 已过 100s
        clock = Clock(ClockAnchor(1000.0, 1_800_000_000.0, 0.5), mono_fn=lambda: 1100.0)
        exp = budget.expires_at(clock)
        # budget expires = session_start + 1500 = 2500；now=1100 => 剩余 1400s
        self.assertEqual(exp.tzinfo, CHINA)
        self.assertAlmostEqual(exp.timestamp(), 1_800_000_000.0 + 1600.0, places=3)
        self.assertAlmostEqual(budget.remaining_seconds(1100.0), 1400.0)
        self.assertAlmostEqual(budget.remaining_seconds(9999.0), 0.0)
        # 已扩展后 state_name
        budget2 = self._budget([self._rel(2570.0)])
        self._check(budget2, 2500.0)
        self.assertEqual(budget2.state_name(), "extended")

    def test_budget_expires_at_exact_uses_clock_anchor_mono(self):
        budget = self._budget([])
        clock = Clock(ClockAnchor(500.0, 1_800_000_000.0, 0.5), mono_fn=lambda: 600.0)
        exp = budget.expires_at(clock)
        # 当前服务器时间=1_800_000_100；剩余 = 2500 - anchor.mono(500) = 2000? 注意 budget 起点 1000 与 anchor 独立
        # expires_at 公式：clock.now + (budget_expires_mono - anchor.mono) = 1_800_000_100 + 2000
        self.assertAlmostEqual(exp.timestamp(), 1_800_000_100.0 + 2000.0, places=3)


if __name__ == "__main__":
    unittest.main()
