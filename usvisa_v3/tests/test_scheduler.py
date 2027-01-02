"""放号调度、窗口刷新、条件补刷、共享额外额度与恢复判定离线测试（§10 / #35 / #36）。"""
from __future__ import annotations

import shutil
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

from usvisa_v3.browser import CALENDAR_URL, PageActionError, PageNetworkError
from usvisa_v3.egress import BreakerError
from usvisa_v3.releases import CHINA, Release
from usvisa_v3.scheduler import (
    RELEASE_RETRY_MAX_DEADLINE_SECONDS, RELEASE_RETRY_MIN_REMAINING_SECONDS, Scheduler,
)
from usvisa_v3.state import ReleaseStateIOError, ReleaseStateStore
from usvisa_v3.tests.fakes import (
    FakePage, FakeServerClock, make_config,
)

RELEASE_AT = datetime(2026, 6, 1, 15, 0, 0, tzinfo=CHINA)  # 周一 上海放号
ISO = RELEASE_AT.isoformat(timespec="seconds")


def at(delta_seconds: float = 0.0) -> datetime:
    return RELEASE_AT + timedelta(seconds=delta_seconds)


def usable_sample(post="上海", times=("09:00",)):
    return {
        "kind": "calendar", "post": post,
        "dates": ["2026-06-02"], "times": list(times),
        "selected_day": None, "selected_times": [],
    }


def zero_sample(post="上海"):
    return {"kind": "calendar", "post": post, "dates": [], "times": []}


def nav(kind="calendar", sample=None, detail=""):
    return {"kind": kind, "sample": sample, "detail": detail}


class DenyGuard:
    def __init__(self, reason="stale"):
        self.reason = reason
        self.calls = 0

    def require_safe(self, now_mono=None):
        self.calls += 1
        raise BreakerError(self.reason)


class SchedulerTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="usvisa-v3-sched-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        state_dir = self.tmp / "state"
        state_dir.mkdir(mode=0o700)
        self.state_dir = state_dir

    def make(self, *, now=None, posts=None, guard=None, pacing=None, store=None,
             page=None, events=None, jitter_fn=None, next_release_fn=None,
             releases_between_fn=None):
        now = now or RELEASE_AT
        posts = posts or ["上海"]
        probes = None
        if len(posts) > 1:
            probes = {3: {"observations": {
                "modifies_application": False, "group_preserved": True,
                "recoverable": True, "post_switch_mechanism": "full_reload",
            }}}
        cfg, _, _ = make_config(
            self.tmp / "cfg", name="inst",
            posts=posts,
            pacing_updates=pacing or {},
            probes=probes,
        )
        clock = FakeServerClock(now, mono=1000.0)
        if store is None:
            store = ReleaseStateStore(self.state_dir / "release_state.json")
        if page is None:
            page = FakePage(guard=guard, clock=clock)
        self.events = events if events is not None else []
        self.logs = []
        scheduler = Scheduler(
            cfg, clock, store, page, guard=guard,
            event_fn=lambda kind, data: self.events.append((kind, data)),
            log_fn=lambda level, msg: self.logs.append((level, msg)),
            mono=lambda: 1000.0, jitter_fn=jitter_fn or (lambda: 0.0),
            next_release_fn=next_release_fn, releases_between_fn=releases_between_fn,
        )
        self.cfg, self.clock, self.store, self.page = cfg, clock, store, page
        return scheduler

    def win(self, scheduler, post="上海", iso=ISO):
        return self.store.get_or_create(post, iso)

    def mark(self, scheduler, **flags):
        win = self.win(scheduler)
        self.store.mutate(win, **flags)
        return win

    def nav_count(self):
        return sum(1 for name, _a, _kw in self.page.calls if name in {"get", "begin_action"})


class DueActionAndCadenceTests(SchedulerTestBase):
    def test_scheduler_exact_refreshes(self):
        scheduler = self.make(now=at(-1200), pacing={"only_in_release_window": True})
        # T-20：未到 T-15
        a = scheduler.due_action(now_lb=at(-1200), now_mono=1000.0)
        self.assertEqual((a.name, a.reason), ("wait", "only_in_release_window"))
        # T-15：就位检查
        a = scheduler.due_action(now_lb=at(-900), now_mono=1000.0)
        self.assertEqual((a.name, a.post), ("ready_check", "上海"))
        self.page.calendar_results.append(usable_sample())
        r = scheduler.run_ready_check("上海", Release(RELEASE_AT, "上海"), now_lb=at(-900), now_mono=1000.0)
        self.assertEqual((r.status, r.result), ("ok", "ready"))
        self.assertTrue(self.win(scheduler).ready_checked)
        # 就位已完成：下一 tick 不应重复 ready_check
        a = scheduler.due_action(now_lb=at(-899), now_mono=1001.0)
        self.assertEqual(a.name, "wait")
        # T-10：预热未到，等待
        a = scheduler.due_action(now_lb=at(-600), now_mono=1000.0)
        self.assertEqual(a.name, "wait")
        # T-5：预热
        a = scheduler.due_action(now_lb=at(-300), now_mono=1000.0)
        self.assertEqual((a.name, a.post), ("warmup_refresh", "上海"))
        self.page.get_results.append(nav("calendar", usable_sample()))
        r = scheduler.run_warmup_refresh("上海", Release(RELEASE_AT, "上海"), now_lb=at(-300), now_mono=1000.0)
        self.assertEqual((r.status, r.result), ("ok", "ok"))
        win = self.win(scheduler)
        self.assertTrue(win.warmup_attempted)
        self.assertEqual(win.warmup_result, "ok")
        # 预热后不得再预热，且 T 前不得 release_refresh
        a = scheduler.due_action(now_lb=at(-299), now_mono=1001.0)
        self.assertEqual((a.name, a.reason), ("wait", "await_release"))
        # T：T 刷新
        a = scheduler.due_action(now_lb=RELEASE_AT, now_mono=1000.0)
        self.assertEqual((a.name, a.post), ("release_refresh", "上海"))
        self.page.get_results.append(nav("calendar", usable_sample()))
        self.page.calendar_results.append(usable_sample())
        r = scheduler.run_release_refresh("上海", Release(RELEASE_AT, "上海"), now_lb=RELEASE_AT, now_mono=1000.0)
        self.assertEqual((r.status, r.action), ("fast_read", "release_refresh"))
        win = self.win(scheduler)
        self.assertTrue(win.release_attempted)
        self.assertTrue(win.release_ok)
        self.assertEqual(self.nav_count(), 2)  # warmup get + release get；ready 只 inspect

    def test_warmup_attempted_persisted_before_nav(self):
        scheduler = self.make(now=at(-300), pacing={"only_in_release_window": True})
        page = self.page
        original = page.get
        seen = {}

        def wrapped(url, expect="", rule=None, deadline=20.0):
            win = self.store.get("上海", ISO)
            seen["attempted"] = win.warmup_attempted if win else None
            return original(url, expect=expect, rule=rule, deadline=deadline)

        page.get = wrapped
        page.get_results.append(nav("calendar", usable_sample()))
        r = scheduler.run_warmup_refresh("上海", Release(RELEASE_AT, "上海"),
                                         now_lb=at(-300), now_mono=1000.0)
        self.assertEqual(r.status, "ok")
        self.assertTrue(seen.get("attempted"))

    def test_warmup_io_error_no_nav(self):
        scheduler = self.make(now=at(-300), pacing={"only_in_release_window": True})
        with mock.patch.object(self.store, "mark_attempt", side_effect=ReleaseStateIOError("disk")):
            r = scheduler.run_warmup_refresh("上海", Release(RELEASE_AT, "上海"),
                                             now_lb=at(-300), now_mono=1000.0)
        self.assertEqual((r.status, r.reason), ("pause", "release_state_io_error"))
        self.assertEqual(len(self.page.calls), 0)

    def test_warmup_single_failure_pauses_and_persists_failed(self):
        scheduler = self.make(now=at(-300), pacing={"only_in_release_window": True})
        self.page.get_results.append(PageNetworkError("network_error", "boom"))
        r = scheduler.run_warmup_refresh("上海", Release(RELEASE_AT, "上海"),
                                         now_lb=at(-300), now_mono=1000.0)
        self.assertEqual((r.status, r.reason), ("pause", "network_error"))
        win = self.win(scheduler)
        self.assertTrue(win.warmup_attempted)
        self.assertEqual(win.warmup_result, "failed")
        # 已尝试后不再重试 warmup
        r2 = scheduler.run_warmup_refresh("上海", Release(RELEASE_AT, "上海"),
                                          now_lb=at(-299), now_mono=1001.0)
        self.assertEqual((r2.status, r2.reason), ("wait", "warmup_attempted"))
        self.assertEqual(self.nav_count(), 1)

    def test_warmup_challenge_manual_not_failed(self):
        scheduler = self.make(now=at(-300), pacing={"only_in_release_window": True})
        self.page.get_results.append(nav("challenge"))
        r = scheduler.run_warmup_refresh("上海", Release(RELEASE_AT, "上海"),
                                         now_lb=at(-300), now_mono=1000.0)
        self.assertEqual((r.status, r.reason), ("manual", "challenge"))
        win = self.win(scheduler)
        self.assertTrue(win.warmup_attempted)
        self.assertIsNone(win.warmup_result)

    def test_ready_check_no_post_switch_or_open_calendar_in_window(self):
        scheduler = self.make(now=at(5), posts=["上海", "北京"])
        self.page.calendar_results.append(usable_sample())
        r = scheduler.run_ready_check("上海", Release(RELEASE_AT, "上海"),
                                      now_lb=at(5), now_mono=1000.0)
        self.assertEqual((r.status, r.result), ("ok", "ready"))
        names = [name for name, _a, _kw in self.page.calls]
        self.assertNotIn("get", names)
        self.assertNotIn("begin_action", names)
        self.assertTrue(self.win(scheduler).ready_checked)

    def test_ready_check_marks_ready_checked_without_nav_on_unreadable(self):
        scheduler = self.make(now=at(-900), pacing={"only_in_release_window": True})
        # FakePage.run_js_raw 返回 None，gates 判 loading → phase_ready 下走 home/open_calendar 一次
        self.page.get_results.append(nav("calendar", usable_sample()))
        r = scheduler.run_ready_check("上海", Release(RELEASE_AT, "上海"),
                                      now_lb=at(-900), now_mono=1000.0)
        self.assertEqual((r.status, r.result), ("ok", "ready"))
        self.assertTrue(self.win(scheduler).ready_checked)
        self.assertEqual(self.nav_count(), 1)

    def test_ready_check_io_error_no_nav(self):
        scheduler = self.make(now=at(-900), pacing={"only_in_release_window": True})
        with mock.patch.object(self.store, "mark_attempt", side_effect=ReleaseStateIOError("x")):
            r = scheduler.run_ready_check("上海", Release(RELEASE_AT, "上海"),
                                          now_lb=at(-900), now_mono=1000.0)
        self.assertEqual((r.status, r.reason), ("pause", "release_state_io_error"))
        self.assertEqual(self.nav_count(), 0)

    def test_ready_check_triggers_manual_at_t15_and_countdown(self):
        scheduler = self.make(now=at(-900), pacing={"only_in_release_window": True})
        self.page.calendar_results.append({"kind": "challenge"})
        a = scheduler.due_action(now_lb=at(-900), now_mono=1000.0)
        self.assertEqual(a.name, "ready_check")
        r = scheduler.run_ready_check("上海", Release(RELEASE_AT, "上海"),
                                      now_lb=at(-900), now_mono=1000.0)
        self.assertEqual((r.status, r.reason), ("manual", "challenge"))
        self.assertIn("15", r.detail)
        self.assertIn("上海", r.detail)
        self.assertNotIn("get", [name for name, _a, _kw in self.page.calls])

    def test_regular_anchor_window_end(self):
        scheduler = self.make(now=at(45))
        r = Release(RELEASE_AT, "上海")
        scheduler.reanchor_after_window(r, now_mono=2045.0, now_lb=at(45))
        # 以 r.end (T+30s) 为锚：T+30 + 300 + 0 = T+330 => now + 285
        self.assertAlmostEqual(scheduler.next_regular_due_mono, 2045.0 + 285.0, places=3)

    def test_warmup_defer_margin(self):
        scheduler = self.make(now=at(-600))
        now_lb = at(-600)
        warm_delta = 300.0  # T-5
        now_mono = 1000.0
        warm_mono = now_mono + warm_delta
        # 落入 [warm_mono-60, warm_mono)
        due = scheduler._avoid_warmup(warm_mono - 30.0, now_mono, now_lb)
        self.assertAlmostEqual(due, warm_mono, places=3)
        # 区间外不推迟
        self.assertAlmostEqual(scheduler._avoid_warmup(warm_mono - 61.0, now_mono, now_lb),
                               warm_mono - 61.0, places=3)
        self.assertAlmostEqual(scheduler._avoid_warmup(warm_mono + 1.0, now_mono, now_lb),
                               warm_mono + 1.0, places=3)

    def test_only_in_release_window(self):
        scheduler = self.make(now=at(-1200), pacing={"only_in_release_window": True})
        scheduler.next_regular_due_mono = 0.0
        a = scheduler.due_action(now_lb=at(-1200), now_mono=1000.0)
        self.assertEqual((a.name, a.reason), ("wait", "only_in_release_window"))

    def test_night_wait_blocks_regular_refresh(self):
        night = {"enabled": True, "start": "23:00", "end": "07:00"}
        scheduler = self.make(now=RELEASE_AT.replace(hour=23, minute=30), pacing={"night_rest": night})
        scheduler.next_regular_due_mono = 0.0
        a = scheduler.due_action(now_lb=RELEASE_AT.replace(hour=23, minute=30),
                                 now_mono=1000.0, night=night)
        self.assertEqual((a.name, a.reason), ("wait", "night"))
        self.assertTrue(scheduler.is_night(now_lb=RELEASE_AT.replace(hour=23, minute=30), night=night))

    def test_pending_intent_wait(self):
        scheduler = self.make(now=RELEASE_AT)
        a = scheduler.due_action(now_lb=RELEASE_AT, now_mono=1000.0, pending_intent=True)
        self.assertEqual((a.name, a.reason), ("wait", "pending_intent"))

    def test_regular_refresh_rotation_and_schedule(self):
        scheduler = self.make(now=at(-1200), posts=["上海", "北京"], pacing={"only_in_release_window": True})
        scheduler.next_regular_due_mono = 0.0
        self.page.get_results.append(nav("calendar", usable_sample("北京")))
        r = scheduler.run_regular_refresh("上海", now_lb=at(-1200), now_mono=1000.0)
        self.assertEqual((r.status, r.result), ("ok", "ok"))
        self.assertEqual(scheduler.rotation_index, 0)  # 北京下一轮回上海
        self.assertIsNotNone(scheduler.next_regular_due_mono)
        self.assertEqual(self.nav_count(), 1)

    def test_regular_refresh_challenge_manual_and_blocked_pause(self):
        scheduler = self.make(now=at(-1200), pacing={"only_in_release_window": True})
        self.page.get_results.append(nav("challenge"))
        r = scheduler.run_regular_refresh("上海", now_lb=at(-1200), now_mono=1000.0)
        self.assertEqual((r.status, r.reason), ("manual", "challenge"))
        self.page.get_results.append(nav("blocked"))
        r = scheduler.run_regular_refresh("上海", now_lb=at(-1200), now_mono=1001.0)
        self.assertEqual((r.status, r.reason), ("pause", "blocked"))


class ReleaseRefreshTests(SchedulerTestBase):
    def test_release_refresh_success_sets_ok_and_enters_fast_read(self):
        scheduler = self.make(now=at(2))
        sample = usable_sample()
        self.page.get_results.append(nav("calendar", sample))
        self.page.calendar_results.append(sample)
        r = scheduler.run_release_refresh("上海", Release(RELEASE_AT, "上海"),
                                          now_lb=at(2), now_mono=1000.0)
        self.assertEqual((r.status, r.action), ("fast_read", "release_refresh"))
        win = self.win(scheduler)
        self.assertTrue(win.release_attempted)
        self.assertTrue(win.release_ok)
        self.assertFalse(win.release_no_data)
        self.assertFalse(win.failed)
        self.assertTrue(scheduler.fast_read)
        kinds = [name for name, _a, _kw in self.page.calls]
        self.assertEqual(kinds.count("get"), 1)
        self.assertNotIn("begin_action", kinds)
        # 窗口内后续 due_action 返回 fast_read（0 导航）
        a = scheduler.due_action(now_lb=at(3), now_mono=1001.0)
        self.assertEqual(a.name, "fast_read")
        self.page.calendar_results.append(sample)
        r2 = scheduler.confirm_fast_read("上海", Release(RELEASE_AT, "上海"),
                                         now_lb=at(3), now_mono=1001.0)
        self.assertEqual(r2.status, "fast_read")
        self.assertEqual(self.nav_count(), 1)

    def test_release_refresh_readable_zero_slots_sets_no_data_not_ok(self):
        scheduler = self.make(now=at(5))
        self.page.get_results.append(nav("calendar", zero_sample()))
        r = scheduler.run_release_refresh("上海", Release(RELEASE_AT, "上海"),
                                          now_lb=at(5), now_mono=1000.0)
        self.assertEqual((r.status, r.result), ("retry_pending", "no_data"))
        win = self.win(scheduler)
        self.assertTrue(win.release_no_data)
        self.assertFalse(win.release_ok)
        self.assertFalse(win.failed)
        a = scheduler.due_action(now_lb=at(6), now_mono=1001.0)
        self.assertEqual(a.name, "release_retry")

    def test_release_refresh_retryable_failure_sets_no_data(self):
        cases = [
            PageNetworkError("timeout"),
            PageNetworkError("network_error"),
            PageNetworkError("site_error"),
            nav("unrecognized_calendar"),
            nav("blank"),
            nav("loading"),
        ]
        for index, failure in enumerate(cases):
            with self.subTest(index=index, failure=failure):
                store = ReleaseStateStore(self.state_dir / f"rs-{index}.json")
                scheduler = self.make(now=at(5), store=store)
                self.page = scheduler.page
                self.page.get_results.append(failure)
                r = scheduler.run_release_refresh("上海", Release(RELEASE_AT, "上海"),
                                                  now_lb=at(5), now_mono=1000.0)
                self.assertEqual((r.status, r.result), ("retry_pending", "no_data"))
                win = store.get("上海", ISO)
                self.assertTrue(win.release_no_data)
                self.assertFalse(win.failed)

    def test_release_refresh_failure_no_retry(self):
        cases = [
            (nav("blocked"), "release_refresh_failed"),
            (nav("access"), "release_refresh_failed"),
            (nav("site_blocked"), "release_refresh_failed"),
            (nav("site_rate_limited"), "release_refresh_failed"),
            (nav("site_access"), "release_refresh_failed"),
            (PageNetworkError("blocked"), "release_refresh_failed"),
            (PageNetworkError("access"), "release_refresh_failed"),
        ]
        for index, (failure, reason) in enumerate(cases):
            with self.subTest(index=index, failure=failure):
                store = ReleaseStateStore(self.state_dir / f"rf-{index}.json")
                scheduler = self.make(now=at(5), store=store)
                self.page = scheduler.page
                self.page.get_results.append(failure)
                r = scheduler.run_release_refresh("上海", Release(RELEASE_AT, "上海"),
                                                  now_lb=at(5), now_mono=1000.0)
                self.assertEqual((r.status, r.reason), ("pause", reason))
                win = store.get("上海", ISO)
                self.assertTrue(win.release_failed)
                self.assertFalse(win.release_no_data)
                self.assertFalse(win.release_ok)
                a = scheduler.due_action(now_lb=at(6), now_mono=1001.0)
                self.assertEqual((a.name, a.reason), ("pause", "release_refresh_failed"))
                self.assertEqual(self.nav_count(), 1)

    def test_release_refresh_post_mismatch_and_structural(self):
        scheduler = self.make(now=at(5), posts=["上海", "北京"])
        self.page.get_results.append(nav("calendar", usable_sample("北京")))
        r = scheduler.run_release_refresh("上海", Release(RELEASE_AT, "上海"),
                                          now_lb=at(5), now_mono=1000.0)
        self.assertEqual((r.status, r.reason), ("pause", "post_mismatch"))
        win = self.win(scheduler)
        self.assertTrue(win.release_failed)
        self.assertFalse(win.release_ok)

        store2 = ReleaseStateStore(self.state_dir / "rs-struct.json")
        s2 = self.make(now=at(5), store=store2)
        self.page = s2.page
        self.page.get_results.append(nav("wrong_group"))
        r2 = s2.run_release_refresh("上海", Release(RELEASE_AT, "上海"),
                                    now_lb=at(5), now_mono=1000.0)
        self.assertEqual((r2.status, r2.reason), ("pause", "wrong_group"))
        self.assertTrue(store2.get("上海", ISO).release_failed)

    def test_release_refresh_zero_slots_no_time_fails(self):
        scheduler = self.make(now=at(26))
        self.page.get_results.append(nav("calendar", zero_sample()))
        r = scheduler.run_release_refresh("上海", Release(RELEASE_AT, "上海"),
                                          now_lb=at(26), now_mono=1000.0)
        self.assertEqual((r.status, r.reason), ("pause", "release_refresh_failed"))
        win = self.win(scheduler)
        self.assertTrue(win.release_no_data)
        self.assertTrue(win.release_failed)
        self.assertEqual(self.nav_count(), 1)

    def test_release_refresh_ok_after_window_end_reanchors(self):
        scheduler = self.make(now=at(31))
        # 仍传入窗口 release 对象模拟返回时已过窗口
        self.clock.set_now(at(31))
        self.page.get_results.append(nav("calendar", usable_sample()))
        # active_release 已过窗口：显式传入 release，但 _window_nav_guard 要求窗口内
        r = scheduler.run_release_refresh("上海", Release(RELEASE_AT, "上海"),
                                          now_lb=at(31), now_mono=1000.0)
        self.assertEqual((r.status, r.reason), ("pause", "window_nav_budget_violation"))
        self.assertEqual(self.nav_count(), 0)

    def test_release_refresh_remaining_lt_5_no_data_marks_failed(self):
        scheduler = self.make(now=at(5))
        self.mark(scheduler, release_attempted=True, release_no_data=True)
        a = scheduler.due_action(now_lb=at(26), now_mono=1000.0)
        self.assertEqual((a.name, a.reason), ("pause", "release_refresh_failed"))
        win = self.win(scheduler)
        self.assertTrue(win.release_failed)
        self.assertFalse(win.release_retry_used)
        self.assertEqual(self.nav_count(), 0)

    def test_release_failure_preserves_prior_ok(self):
        scheduler = self.make(now=at(5))
        win = self.mark(scheduler, release_ok=True, release_attempted=True)
        self.assertTrue(scheduler._fsync_failed(win, "release_refresh", "上海", ISO))
        self.assertTrue(win.release_ok)
        self.assertTrue(win.release_failed)
        # 其他成功标志同样永久保留
        win2 = self.store.get_or_create("北京", ISO)
        self.store.mutate(win2, release_retry_ok=True, late_recovered_ok=True)
        self.store.mark_failed(win2, "release_refresh")
        self.store.mark_failed(win2, "release_retry")
        self.store.mark_failed(win2, "late_recovered")
        self.assertTrue(win2.release_retry_ok)
        self.assertTrue(win2.late_recovered_ok)

    def test_release_refresh_challenge_manual_no_flags(self):
        scheduler = self.make(now=at(5))
        self.page.get_results.append(nav("challenge"))
        r = scheduler.run_release_refresh("上海", Release(RELEASE_AT, "上海"),
                                          now_lb=at(5), now_mono=1000.0)
        self.assertEqual((r.status, r.reason), ("manual", "challenge"))
        win = self.win(scheduler)
        self.assertTrue(win.release_attempted)
        self.assertFalse(win.release_ok)
        self.assertFalse(win.release_no_data)
        self.assertFalse(win.failed)
        self.assertFalse(win.extra_used)

    def test_release_refresh_pending_intent_no_nav(self):
        scheduler = self.make(now=at(5))
        r = scheduler.run_release_refresh("上海", Release(RELEASE_AT, "上海"),
                                          now_lb=at(5), now_mono=1000.0, pending_intent=True)
        self.assertEqual((r.status, r.reason), ("wait", "pending_intent"))
        self.assertEqual(self.nav_count(), 0)
        self.assertFalse(self.win(scheduler).release_attempted)

    def test_release_refresh_guard_blocks_no_nav(self):
        guard = DenyGuard("stale")
        scheduler = self.make(now=at(5), guard=guard)
        r = scheduler.run_release_refresh("上海", Release(RELEASE_AT, "上海"),
                                          now_lb=at(5), now_mono=1000.0)
        self.assertEqual((r.status, r.reason), ("pause", "egress_stale"))
        self.assertEqual(self.nav_count(), 0)

    def test_release_refresh_observe_state_write_failed_pauses(self):
        scheduler = self.make(now=at(5))
        scheduler._observe_fn = lambda sample, context: "state_write_failed"
        self.page.get_results.append(nav("calendar", usable_sample()))
        r = scheduler.run_release_refresh("上海", Release(RELEASE_AT, "上海"),
                                          now_lb=at(5), now_mono=1000.0)
        self.assertEqual((r.status, r.reason), ("pause", "state_write_failed"))
        win = self.win(scheduler)
        self.assertTrue(win.release_attempted)
        self.assertFalse(win.release_ok)
        self.assertFalse(win.release_no_data)
        self.assertFalse(win.failed)


class FastReadTests(SchedulerTestBase):
    def test_fast_read_no_navigation(self):
        scheduler = self.make(now=at(2))
        self.mark(scheduler, release_attempted=True, release_ok=True)
        sample = usable_sample()
        self.page.calendar_results.append(sample)
        r = scheduler.confirm_fast_read("上海", Release(RELEASE_AT, "上海"),
                                        now_lb=at(2), now_mono=1000.0)
        self.assertEqual(r.status, "fast_read")
        self.assertTrue(scheduler.fast_read)
        self.assertEqual(self.nav_count(), 0)
        self.assertEqual([name for name, _a, _kw in self.page.calls], ["inspect_calendar"])
        a = scheduler.due_action(now_lb=at(3), now_mono=1001.0)
        self.assertEqual(a.name, "fast_read")

    def test_fast_read_precondition_unreadable_uncertain(self):
        scheduler = self.make(now=at(2))
        self.mark(scheduler, release_attempted=True, release_ok=True)
        # inspect 返回 None
        r = scheduler.confirm_fast_read("上海", Release(RELEASE_AT, "上海"),
                                        now_lb=at(2), now_mono=1000.0)
        self.assertEqual((r.status, r.reason), ("pause", "window_action_outcome_uncertain"))
        self.assertEqual(self.nav_count(), 0)
        # inspect 返回非日历
        self.page.calendar_results.append({"kind": "choose_post", "post": "上海"})
        r2 = scheduler.confirm_fast_read("上海", Release(RELEASE_AT, "上海"),
                                         now_lb=at(3), now_mono=1001.0)
        self.assertEqual((r2.status, r2.reason), ("pause", "window_action_outcome_uncertain"))

    def test_mark_watch_start_choose_post_still_schedules_regular_poll(self):
        scheduler = self.make(now=at(-120))
        self.assertIsNone(scheduler.next_regular_due_mono)
        scheduler.mark_watch_start({"kind": "choose_post", "post": ""},
                                   now_lb=at(-120), now_mono=1000.0)
        self.assertIsNotNone(scheduler.next_regular_due_mono)

    def test_fast_read_precondition_post_mismatch(self):
        scheduler = self.make(now=at(2), posts=["上海", "北京"])
        self.mark(scheduler, release_attempted=True, release_ok=True)
        self.page.calendar_results.append(usable_sample("北京"))
        r = scheduler.confirm_fast_read("上海", Release(RELEASE_AT, "上海"),
                                        now_lb=at(2), now_mono=1000.0)
        self.assertEqual((r.status, r.reason), ("pause", "post_mismatch"))
        self.assertEqual(self.nav_count(), 0)


class ReleaseRetryTests(SchedulerTestBase):
    def test_release_retry_trigger_zero_slots(self):
        scheduler = self.make(now=at(1))
        self.mark(scheduler, release_attempted=True, release_no_data=True)
        a = scheduler.due_action(now_lb=at(2), now_mono=1000.0)
        self.assertEqual(a.name, "release_retry")

    def test_release_retry_success_sets_ok_enters_fast_read(self):
        now = at(10)
        scheduler = self.make(now=now)
        self.mark(scheduler, release_attempted=True, release_no_data=True)
        sample = usable_sample()
        self.page.get_results.append(nav("calendar", sample))
        self.page.calendar_results.append(sample)
        r = scheduler.run_release_retry("上海", Release(RELEASE_AT, "上海"),
                                        now_lb=now, now_mono=1000.0)
        self.assertEqual((r.status, r.action), ("fast_read", "release_retry"))
        win = self.win(scheduler)
        self.assertTrue(win.release_retry_used)
        self.assertTrue(win.release_retry_ok)
        self.assertFalse(win.release_retry_failed)
        self.assertEqual(win.window_ok, True)
        self.assertEqual(self.nav_count(), 1)
        deadline = self.page.actions[0]["deadline"]
        self.assertEqual(deadline, min(20.0, max(1.0, 20.0 - 1.0)))
        kinds = [name for name, _a, _kw in self.page.calls]
        self.assertEqual(kinds.count("get"), 1)
        self.assertNotIn("begin_action", kinds)

    def test_release_retry_trigger_retryable_errors(self):
        cases = [
            PageNetworkError("timeout"),
            PageNetworkError("network_error"),
            PageNetworkError("site_error"),
            nav("unrecognized_calendar"),
            nav("blank"),
            nav("loading"),
        ]
        for index, failure in enumerate(cases):
            with self.subTest(index=index):
                store = ReleaseStateStore(self.state_dir / f"rr-{index}.json")
                scheduler = self.make(now=at(10), store=store)
                self.page = scheduler.page
                self.mark(scheduler, release_attempted=True, release_no_data=True)
                self.page.get_results.append(failure)
                r = scheduler.run_release_retry("上海", Release(RELEASE_AT, "上海"),
                                                now_lb=at(10), now_mono=1000.0)
                self.assertEqual((r.status, r.reason), ("pause", "release_retry_failed"))
                win = store.get("上海", ISO)
                self.assertTrue(win.release_retry_used)
                self.assertTrue(win.release_retry_failed)
                self.assertFalse(win.release_retry_ok)

    def test_release_retry_blocked_denied_not_retried_in_refresh(self):
        # 已被 T 刷新拦截的 blocked/access 不进入 release_retry
        store = ReleaseStateStore(self.state_dir / "rr-blocked.json")
        scheduler = self.make(now=at(5), store=store)
        self.page.get_results.append(nav("blocked"))
        r = scheduler.run_release_refresh("上海", Release(RELEASE_AT, "上海"),
                                          now_lb=at(5), now_mono=1000.0)
        self.assertEqual(r.reason, "release_refresh_failed")
        a = scheduler.due_action(now_lb=at(6), now_mono=1001.0)
        self.assertEqual(a.name, "pause")

    def test_release_retry_zero_data_or_failure_pauses(self):
        scheduler = self.make(now=at(10))
        self.mark(scheduler, release_attempted=True, release_no_data=True)
        self.page.get_results.append(nav("calendar", zero_sample()))
        r = scheduler.run_release_retry("上海", Release(RELEASE_AT, "上海"),
                                        now_lb=at(10), now_mono=1000.0)
        self.assertEqual((r.status, r.reason), ("pause", "release_retry_failed"))
        win = self.win(scheduler)
        self.assertTrue(win.release_retry_used)
        self.assertTrue(win.release_retry_failed)
        self.assertFalse(win.release_retry_ok)

    def test_release_retry_remaining_lt_5s_no_nav_release_refresh_failed(self):
        scheduler = self.make(now=at(26))
        win = self.mark(scheduler, release_attempted=True, release_no_data=True)
        r = scheduler.run_release_retry("上海", Release(RELEASE_AT, "上海"),
                                        now_lb=at(26), now_mono=1000.0)
        self.assertEqual((r.status, r.reason), ("pause", "release_refresh_failed"))
        self.assertEqual(r.detail, "no_time_for_retry")
        self.assertTrue(win.release_failed)
        self.assertFalse(win.release_retry_used)
        self.assertEqual(self.nav_count(), 0)

    def test_release_retry_window_deadline_bounded(self):
        for remaining, expected in ((20.0, 19.0), (10.0, 9.0), (25.0, 20.0)):
            with self.subTest(remaining=remaining):
                store = ReleaseStateStore(self.state_dir / f"dl-{int(remaining)}.json")
                scheduler = self.make(now=at(30.0 - remaining), store=store)
                self.page = scheduler.page
                self.mark(scheduler, release_attempted=True, release_no_data=True)
                self.page.get_results.append(nav("calendar", zero_sample()))
                scheduler.run_release_retry("上海", Release(RELEASE_AT, "上海"),
                                            now_lb=at(30.0 - remaining), now_mono=1000.0)
                self.assertEqual(self.page.actions[0]["deadline"], expected)

    def test_release_retry_used_fsync_before_nav(self):
        scheduler = self.make(now=at(10))
        self.mark(scheduler, release_attempted=True, release_no_data=True)
        original = self.page.get
        seen = {}

        def wrapped(url, expect="", rule=None, deadline=20.0):
            win = self.store.get("上海", ISO)
            seen["used"] = win.release_retry_used
            return original(url, expect=expect, rule=rule, deadline=deadline)

        self.page.get = wrapped
        self.page.get_results.append(nav("calendar", zero_sample()))
        scheduler.run_release_retry("上海", Release(RELEASE_AT, "上海"),
                                    now_lb=at(10), now_mono=1000.0)
        self.assertTrue(seen.get("used"))

    def test_release_retry_io_error_no_nav(self):
        scheduler = self.make(now=at(10))
        self.mark(scheduler, release_attempted=True, release_no_data=True)
        with mock.patch.object(self.store, "mark_attempt", side_effect=ReleaseStateIOError("disk")):
            r = scheduler.run_release_retry("上海", Release(RELEASE_AT, "上海"),
                                            now_lb=at(10), now_mono=1000.0)
        self.assertEqual((r.status, r.reason), ("pause", "release_state_io_error"))
        self.assertEqual(self.nav_count(), 0)
        self.assertFalse(self.win(scheduler).release_retry_used)

    def test_release_retry_no_nav_with_pending_intent(self):
        scheduler = self.make(now=at(10))
        self.mark(scheduler, release_attempted=True, release_no_data=True)
        r = scheduler.run_release_retry("上海", Release(RELEASE_AT, "上海"),
                                        now_lb=at(10), now_mono=1000.0, pending_intent=True)
        self.assertEqual((r.status, r.reason), ("wait", "pending_intent"))
        self.assertEqual(self.nav_count(), 0)
        self.assertFalse(self.win(scheduler).release_retry_used)

    def test_release_retry_requires_safe_guard(self):
        guard = DenyGuard("stale")
        scheduler = self.make(now=at(10), guard=guard)
        self.mark(scheduler, release_attempted=True, release_no_data=True)
        r = scheduler.run_release_retry("上海", Release(RELEASE_AT, "上海"),
                                        now_lb=at(10), now_mono=1000.0)
        self.assertEqual((r.status, r.reason), ("pause", "egress_stale"))
        self.assertEqual(self.nav_count(), 0)
        self.assertFalse(self.win(scheduler).release_retry_used)

    def test_release_retry_single_flight(self):
        scheduler = self.make(now=at(10))
        self.mark(scheduler, release_attempted=True, release_no_data=True)
        scheduler.window_nav_inflight = True
        r = scheduler.run_release_retry("上海", Release(RELEASE_AT, "上海"),
                                        now_lb=at(10), now_mono=1000.0)
        self.assertEqual((r.status, r.reason), ("pause", "window_nav_budget_violation"))
        self.assertEqual(r.detail, "inflight")
        self.assertEqual(self.nav_count(), 0)

    def test_release_retry_post_mismatch_pauses(self):
        scheduler = self.make(now=at(10), posts=["上海", "北京"])
        self.mark(scheduler, release_attempted=True, release_no_data=True)
        self.page.get_results.append(nav("calendar", usable_sample("北京")))
        r = scheduler.run_release_retry("上海", Release(RELEASE_AT, "上海"),
                                        now_lb=at(10), now_mono=1000.0)
        self.assertEqual((r.status, r.reason), ("pause", "post_mismatch"))
        win = self.win(scheduler)
        self.assertTrue(win.release_retry_failed)
        self.assertFalse(win.release_retry_ok)

    def test_release_retry_window_returned_past_end_fails(self):
        scheduler = self.make(now=at(10))
        self.mark(scheduler, release_attempted=True, release_no_data=True)
        self.page.get_results.append(nav("calendar", usable_sample()))
        # 导航返回时时钟已越过窗口结束
        def get_and_advance(url, expect="", rule=None, deadline=20.0):
            self.clock.set_now(at(31))
            return nav_result()
        nav_result = lambda: type("N", (), {"kind": "calendar", "sample": usable_sample(), "detail": ""})()
        self.page.get = get_and_advance
        r = scheduler.run_release_retry("上海", Release(RELEASE_AT, "上海"),
                                        now_lb=at(10), now_mono=1000.0)
        self.assertEqual((r.status, r.reason), ("pause", "release_retry_failed"))
        win = self.win(scheduler)
        self.assertTrue(win.release_retry_failed)
        self.assertFalse(win.release_retry_ok)

    def test_release_retry_challenge_manual_keeps_used(self):
        scheduler = self.make(now=at(10))
        self.mark(scheduler, release_attempted=True, release_no_data=True)
        self.page.get_results.append(nav("challenge"))
        r = scheduler.run_release_retry("上海", Release(RELEASE_AT, "上海"),
                                        now_lb=at(10), now_mono=1000.0)
        self.assertEqual((r.status, r.reason), ("manual", "challenge"))
        win = self.win(scheduler)
        self.assertTrue(win.release_retry_used)
        self.assertFalse(win.release_retry_ok)
        self.assertFalse(win.release_retry_failed)
        self.assertFalse(win.failed)

    def test_release_retry_never_open_calendar_or_select_post(self):
        store = ReleaseStateStore(self.state_dir / "rr-clean.json")
        scheduler = self.make(now=at(10), posts=["上海", "北京"], store=store)
        self.mark(scheduler, release_attempted=True, release_no_data=True)
        self.page.get_results.append(nav("calendar", usable_sample()))
        self.page.calendar_results.append(usable_sample())
        scheduler.run_release_retry("上海", Release(RELEASE_AT, "上海"),
                                    now_lb=at(10), now_mono=1000.0)
        kinds = [name for name, _a, _kw in self.page.calls]
        self.assertEqual(kinds.count("get"), 1)
        self.assertNotIn("begin_action", kinds)
        self.assertEqual(self.page.actions[0]["url"], CALENDAR_URL)

    def test_release_retry_not_triggered_when_slots_filtered_out(self):
        # 有日期+时段但都被筛选排除：仍属于可用放号数据 → release_ok=True，0 补刷
        scheduler = self.make(now=at(2))
        sample = {"kind": "calendar", "post": "上海", "dates": ["2026-06-02"],
                  "times": ["23:00"], "selected_day": None, "selected_times": []}
        self.page.get_results.append(nav("calendar", sample))
        self.page.calendar_results.append(sample)
        r = scheduler.run_release_refresh("上海", Release(RELEASE_AT, "上海"),
                                          now_lb=at(2), now_mono=1000.0)
        self.assertEqual(r.status, "fast_read")
        win = self.win(scheduler)
        self.assertTrue(win.release_ok)
        self.assertFalse(win.release_no_data)
        a = scheduler.due_action(now_lb=at(3), now_mono=1001.0)
        self.assertEqual(a.name, "fast_read")


class ExtraBudgetAndCrashTests(SchedulerTestBase):
    def test_extra_budget_mutual_exclusion_retry_and_late(self):
        scheduler = self.make(now=at(10))
        self.mark(scheduler, release_attempted=True, release_no_data=True)
        self.page.get_results.append(nav("calendar", zero_sample()))
        r = scheduler.run_release_retry("上海", Release(RELEASE_AT, "上海"),
                                        now_lb=at(10), now_mono=1000.0)
        self.assertEqual(r.reason, "release_retry_failed")
        # 已用 retry：late_recovered 不得再导航
        before = self.nav_count()
        r2 = scheduler.run_late_recovered("上海", Release(RELEASE_AT, "上海"),
                                         now_lb=at(11), now_mono=1001.0)
        self.assertEqual(r2.status, "pause")
        self.assertIn(r2.reason, {"release_retry_failed", "window_nav_budget_violation"})
        self.assertEqual(self.nav_count(), before)
        self.assertFalse(self.win(scheduler).late_recovered_used)

        # 反向：已用 late，retry 不得再导航
        store2 = ReleaseStateStore(self.state_dir / "rs-late-first.json")
        s2 = self.make(now=at(10), store=store2)
        self.page = s2.page
        self.mark(s2, release_attempted=True, release_no_data=True)
        self.page.get_results.append(nav("calendar", usable_sample()))
        self.page.calendar_results.append(usable_sample())
        r3 = s2.run_late_recovered("上海", Release(RELEASE_AT, "上海"),
                                   now_lb=at(10), now_mono=1000.0)
        self.assertEqual(r3.status, "fast_read")
        win2 = store2.get("上海", ISO)
        self.assertTrue(win2.late_recovered_used)
        self.assertTrue(win2.late_recovered_ok)
        self.assertFalse(win2.release_retry_used)
        before2 = self.nav_count()
        r4 = s2.run_release_retry("上海", Release(RELEASE_AT, "上海"),
                                  now_lb=at(11), now_mono=1001.0)
        self.assertEqual((r4.status, r4.reason), ("pause", "window_nav_budget_violation"))
        self.assertEqual(self.nav_count(), before2)

    def test_window_nav_budget_at_most_two(self):
        scheduler = self.make(now=at(5))
        self.page.get_results.append(nav("calendar", zero_sample()))
        r1 = scheduler.run_release_refresh("上海", Release(RELEASE_AT, "上海"),
                                           now_lb=at(5), now_mono=1000.0)
        self.assertEqual(r1.status, "retry_pending")
        self.assertEqual(self.nav_count(), 1)
        self.page.get_results.append(nav("calendar", zero_sample()))
        r2 = scheduler.run_release_retry("上海", Release(RELEASE_AT, "上海"),
                                         now_lb=at(6), now_mono=1001.0)
        self.assertEqual(r2.reason, "release_retry_failed")
        self.assertEqual(self.nav_count(), 2)
        # 第三次任何窗口导航入口均拒绝
        self.page.get_results.append(nav("calendar", usable_sample()))
        r3 = scheduler.run_release_retry("上海", Release(RELEASE_AT, "上海"),
                                         now_lb=at(7), now_mono=1002.0)
        self.assertEqual(r3.status, "pause")
        r4 = scheduler.run_late_recovered("上海", Release(RELEASE_AT, "上海"),
                                          now_lb=at(7), now_mono=1002.0)
        self.assertEqual(r4.status, "pause")
        r5 = scheduler.run_release_refresh("上海", Release(RELEASE_AT, "上海"),
                                           now_lb=at(7), now_mono=1002.0)
        self.assertEqual(r5.status, "pause")
        self.assertEqual(self.nav_count(), 2)

    def test_window_nav_budget_t_plus_late_path(self):
        scheduler = self.make(now=at(5))
        self.page.get_results.append(nav("calendar", zero_sample()))
        scheduler.run_release_refresh("上海", Release(RELEASE_AT, "上海"),
                                      now_lb=at(5), now_mono=1000.0)
        self.assertEqual(self.nav_count(), 1)
        self.page.get_results.append(nav("calendar", usable_sample()))
        self.page.calendar_results.append(usable_sample())
        r = scheduler.run_late_recovered("上海", Release(RELEASE_AT, "上海"),
                                         now_lb=at(6), now_mono=1001.0)
        self.assertEqual(r.status, "fast_read")
        self.assertEqual(self.nav_count(), 2)
        r2 = scheduler.run_late_recovered("上海", Release(RELEASE_AT, "上海"),
                                          now_lb=at(7), now_mono=1002.0)
        self.assertEqual(r2.status, "pause")
        self.assertEqual(self.nav_count(), 2)

    def test_release_state_io_error_no_nav(self):
        scheduler = self.make(now=at(5))
        with mock.patch.object(self.store, "mark_attempt", side_effect=ReleaseStateIOError("disk")):
            r = scheduler.run_release_refresh("上海", Release(RELEASE_AT, "上海"),
                                              now_lb=at(5), now_mono=1000.0)
        self.assertEqual((r.status, r.reason), ("pause", "release_state_io_error"))
        self.assertEqual(self.nav_count(), 0)

    def test_crash_after_retry_used_restart_uncertain_no_nav(self):
        store = ReleaseStateStore(self.state_dir / "rs-crash-retry.json")
        s1 = self.make(now=at(10), store=store)
        self.mark(s1, release_attempted=True, release_no_data=True, release_retry_used=True)
        # 重启：新 Scheduler 读取同一 store
        s2 = self.make(now=at(12), store=ReleaseStateStore(self.state_dir / "rs-crash-retry.json"))
        a = s2.due_action(now_lb=at(12), now_mono=1000.0)
        self.assertEqual((a.name, a.reason), ("pause", "window_action_outcome_uncertain"))
        d = s2.recover_window_state("restart_from_pause", at(-60).isoformat(), at(12).isoformat(),
                                    now_lb=at(12), now_mono=1000.0)
        self.assertEqual((d.action, d.reason), ("pause", "window_action_outcome_uncertain"))
        self.assertEqual(self.nav_count(), 0)

    def test_crash_after_late_used_restart_uncertain_no_nav(self):
        store = ReleaseStateStore(self.state_dir / "rs-crash-late.json")
        s1 = self.make(now=at(10), store=store)
        self.mark(s1, release_attempted=True, release_no_data=True, late_recovered_used=True)
        s2 = self.make(now=at(12), store=ReleaseStateStore(self.state_dir / "rs-crash-late.json"))
        a = s2.due_action(now_lb=at(12), now_mono=1000.0)
        self.assertEqual((a.name, a.reason), ("pause", "window_action_outcome_uncertain"))
        d = s2.recover_window_state("restart_from_pause", at(-60).isoformat(), at(12).isoformat(),
                                    now_lb=at(12), now_mono=1000.0)
        self.assertEqual((d.action, d.reason), ("pause", "window_action_outcome_uncertain"))
        self.assertEqual(self.nav_count(), 0)

    def test_restart_retry_failed_stays_paused_no_nav(self):
        store = ReleaseStateStore(self.state_dir / "rs-retry-failed.json")
        s1 = self.make(now=at(10), store=store)
        self.mark(s1, release_attempted=True, release_no_data=True,
                  release_retry_used=True, release_retry_failed=True)
        s2 = self.make(now=at(12), store=ReleaseStateStore(self.state_dir / "rs-retry-failed.json"))
        a = s2.due_action(now_lb=at(12), now_mono=1000.0)
        self.assertEqual((a.name, a.reason), ("pause", "release_retry_failed"))
        d = s2.recover_window_state("restart_from_pause", at(-60).isoformat(), at(12).isoformat(),
                                    now_lb=at(12), now_mono=1000.0)
        self.assertEqual((d.action, d.reason), ("pause", "release_retry_failed"))
        r = s2.run_release_retry("上海", Release(RELEASE_AT, "上海"), now_lb=at(12), now_mono=1000.0)
        self.assertEqual((r.status, r.reason), ("pause", "release_retry_failed"))
        self.assertEqual(self.nav_count(), 0)

    def test_restart_late_failed_stays_paused_no_nav(self):
        store = ReleaseStateStore(self.state_dir / "rs-late-failed.json")
        s1 = self.make(now=at(10), store=store)
        self.mark(s1, late_recovered_used=True, late_recovered_failed=True)
        s2 = self.make(now=at(12), store=ReleaseStateStore(self.state_dir / "rs-late-failed.json"))
        a = s2.due_action(now_lb=at(12), now_mono=1000.0)
        self.assertEqual((a.name, a.reason), ("pause", "late_recovered_failed"))
        r = s2.run_late_recovered("上海", Release(RELEASE_AT, "上海"), now_lb=at(12), now_mono=1000.0)
        self.assertEqual((r.status, r.reason), ("pause", "late_recovered_failed"))
        self.assertEqual(self.nav_count(), 0)

    def test_retry_used_then_manual_recovery_never_late(self):
        store = ReleaseStateStore(self.state_dir / "rs-retry-manual.json")
        s1 = self.make(now=at(10), store=store)
        self.mark(s1, release_attempted=True, release_no_data=True,
                  release_retry_used=True, release_retry_ok=True)
        s2 = self.make(now=at(12), store=ReleaseStateStore(self.state_dir / "rs-retry-manual.json"))
        s2.set_resume("in_process_manual", pause_started_wall=at(5).isoformat(),
                      resume_at_wall=at(12).isoformat())
        a = s2.due_action(now_lb=at(12), now_mono=1000.0)
        self.assertEqual(a.name, "fast_read")
        r = s2.run_late_recovered("上海", Release(RELEASE_AT, "上海"), now_lb=at(12), now_mono=1000.0)
        self.assertEqual((r.status, r.reason), ("pause", "window_nav_budget_violation"))
        self.assertEqual(self.nav_count(), 0)

    def test_restart_release_retry_ok_fast_read_no_nav(self):
        store = ReleaseStateStore(self.state_dir / "rs-retry-ok-restart.json")
        s1 = self.make(now=at(10), store=store)
        self.mark(s1, release_attempted=True, release_no_data=True,
                  release_retry_used=True, release_retry_ok=True)
        s2 = self.make(now=at(12), store=ReleaseStateStore(self.state_dir / "rs-retry-ok-restart.json"))
        sample = usable_sample()
        self.page = s2.page
        self.page.calendar_results.append(sample)
        d = s2.recover_window_state("restart_from_pause", at(-60).isoformat(), at(12).isoformat(),
                                    now_lb=at(12), now_mono=1000.0)
        self.assertEqual(d.action, "fast_read")
        self.assertEqual(self.nav_count(), 0)
        self.assertTrue(s2.fast_read)

    def test_release_ok_restart_fast_read_no_nav(self):
        store = ReleaseStateStore(self.state_dir / "rs-ok-restart.json")
        s1 = self.make(now=at(10), store=store)
        self.mark(s1, release_attempted=True, release_ok=True)
        s2 = self.make(now=at(12), store=ReleaseStateStore(self.state_dir / "rs-ok-restart.json"))
        self.page = s2.page
        self.page.calendar_results.append(usable_sample())
        d = s2.recover_window_state("restart_from_pause", at(-60).isoformat(), at(12).isoformat(),
                                    now_lb=at(12), now_mono=1000.0)
        self.assertEqual(d.action, "fast_read")
        self.assertEqual(self.nav_count(), 0)
        self.assertTrue(s2.fast_read)

    def test_release_ok_restart_unreadable_uncertain(self):
        store = ReleaseStateStore(self.state_dir / "rs-ok-unreadable.json")
        s1 = self.make(now=at(10), store=store)
        self.mark(s1, release_attempted=True, release_ok=True)
        s2 = self.make(now=at(12), store=ReleaseStateStore(self.state_dir / "rs-ok-unreadable.json"))
        self.page = s2.page
        # inspect None + classify loading → page_kind loading_or_blocked
        d = s2.recover_window_state("restart_from_pause", at(-60).isoformat(), at(12).isoformat(),
                                    now_lb=at(12), now_mono=1000.0)
        self.assertEqual((d.action, d.reason), ("pause", "window_action_outcome_uncertain"))
        self.assertEqual(self.nav_count(), 0)

    def test_no_third_window_navigation_invariant(self):
        # T 刷新 + 补刷 + late 调用均不产生第 3 次 get
        scheduler = self.make(now=at(5))
        self.page.get_results.append(nav("calendar", zero_sample()))
        scheduler.run_release_refresh("上海", Release(RELEASE_AT, "上海"),
                                      now_lb=at(5), now_mono=1000.0)
        self.page.get_results.append(nav("calendar", zero_sample()))
        scheduler.run_release_retry("上海", Release(RELEASE_AT, "上海"),
                                    now_lb=at(6), now_mono=1001.0)
        for delay in (7, 8, 9):
            scheduler.run_release_refresh("上海", Release(RELEASE_AT, "上海"),
                                          now_lb=at(delay), now_mono=1000.0)
            scheduler.run_release_retry("上海", Release(RELEASE_AT, "上海"),
                                        now_lb=at(delay), now_mono=1000.0)
            scheduler.run_late_recovered("上海", Release(RELEASE_AT, "上海"),
                                         now_lb=at(delay), now_mono=1000.0)
        self.assertEqual(self.nav_count(), 2)


class LateRecoveredTests(SchedulerTestBase):
    def test_late_recovered_single_page_get_when_post_matches(self):
        scheduler = self.make(now=at(10))
        sample = usable_sample()
        self.page.get_results.append(nav("calendar", sample))
        self.page.calendar_results.append(sample)
        r = scheduler.run_late_recovered("上海", Release(RELEASE_AT, "上海"),
                                         now_lb=at(10), now_mono=1000.0)
        self.assertEqual(r.status, "fast_read")
        win = self.win(scheduler)
        self.assertTrue(win.late_recovered_used)
        self.assertTrue(win.late_recovered_ok)
        self.assertTrue(scheduler.late_recovered)
        self.assertEqual(self.nav_count(), 1)
        self.assertEqual(self.page.actions[0]["deadline"], 19.0)
        self.assertNotIn("begin_action", [name for name, _a, _kw in self.page.calls])

    def test_late_recovered_zero_data_fails(self):
        scheduler = self.make(now=at(10))
        self.page.get_results.append(nav("calendar", zero_sample()))
        r = scheduler.run_late_recovered("上海", Release(RELEASE_AT, "上海"),
                                         now_lb=at(10), now_mono=1000.0)
        self.assertEqual((r.status, r.reason), ("pause", "late_recovered_failed"))
        win = self.win(scheduler)
        self.assertTrue(win.late_recovered_used)
        self.assertTrue(win.late_recovered_failed)
        self.assertFalse(win.late_recovered_ok)

    def test_late_recovered_failure_single_pause_no_second(self):
        scheduler = self.make(now=at(10))
        self.page.get_results.append(nav("calendar", zero_sample()))
        scheduler.run_late_recovered("上海", Release(RELEASE_AT, "上海"),
                                     now_lb=at(10), now_mono=1000.0)
        before = self.nav_count()
        r = scheduler.run_late_recovered("上海", Release(RELEASE_AT, "上海"),
                                         now_lb=at(11), now_mono=1001.0)
        self.assertEqual((r.status, r.reason), ("pause", "late_recovered_failed"))
        self.assertEqual(self.nav_count(), before)

    def test_late_recovered_no_select_post_in_window_pauses_on_post_mismatch(self):
        scheduler = self.make(now=at(10), posts=["上海", "北京"])
        self.page.get_results.append(nav("calendar", usable_sample("北京")))
        r = scheduler.run_late_recovered("上海", Release(RELEASE_AT, "上海"),
                                         now_lb=at(10), now_mono=1000.0)
        self.assertEqual((r.status, r.reason), ("pause", "post_mismatch"))
        win = self.win(scheduler)
        self.assertTrue(win.late_recovered_used)
        self.assertTrue(win.late_recovered_failed)
        kinds = [name for name, _a, _kw in self.page.calls]
        self.assertNotIn("begin_action", kinds)

    def test_late_recovered_after_release_refresh_inprocess_manual(self):
        scheduler = self.make(now=at(10))
        self.mark(scheduler, release_attempted=True, release_ok=True)
        scheduler.set_resume("in_process_manual", pause_started_wall=at(5).isoformat(),
                             resume_at_wall=at(10).isoformat())
        sample = usable_sample()
        self.page.get_results.append(nav("calendar", sample))
        self.page.calendar_results.append(sample)
        r = scheduler.run_late_recovered("上海", Release(RELEASE_AT, "上海"),
                                         now_lb=at(10), now_mono=1000.0)
        self.assertEqual(r.status, "fast_read")
        win = self.win(scheduler)
        self.assertTrue(win.late_recovered_used)
        self.assertTrue(win.late_recovered_ok)
        self.assertTrue(win.release_ok)
        # 重启（非进程内人工）已有 release_ok → 不得 late
        store = ReleaseStateStore(self.state_dir / "rs-restart-ok.json")
        s2 = self.make(now=at(10), store=store)
        self.mark(s2, release_attempted=True, release_ok=True)
        r2 = s2.run_late_recovered("上海", Release(RELEASE_AT, "上海"),
                                   now_lb=at(10), now_mono=1000.0)
        self.assertEqual((r2.status, r2.reason), ("pause", "window_nav_budget_violation"))
        self.assertEqual(self.nav_count(), 0)

    def test_late_recovered_io_error_no_nav(self):
        scheduler = self.make(now=at(10))
        with mock.patch.object(self.store, "mark_attempt", side_effect=ReleaseStateIOError("disk")):
            r = scheduler.run_late_recovered("上海", Release(RELEASE_AT, "上海"),
                                             now_lb=at(10), now_mono=1000.0)
        self.assertEqual((r.status, r.reason), ("pause", "release_state_io_error"))
        self.assertEqual(self.nav_count(), 0)


class RecoveryTests(SchedulerTestBase):
    def test_fresh_start_in_window_not_late_recovered(self):
        scheduler = self.make(now=at(5))
        self.page.calendar_results.append(usable_sample())
        d = scheduler.recover_window_state("fresh_start", None, at(5).isoformat(),
                                           now_lb=at(5), now_mono=1000.0)
        self.assertEqual((d.action, d.handled, d.active, d.resume_event), ("fresh", False, True, False))
        self.assertEqual(self.nav_count(), 0)
        a = scheduler.due_action(now_lb=at(5), now_mono=1000.0)
        self.assertEqual(a.name, "release_refresh")

    def test_restart_from_pause_uses_recovery(self):
        scheduler = self.make(now=at(5))
        self.page.calendar_results.append(usable_sample())
        d = scheduler.recover_window_state("restart_from_pause", at(4).isoformat(), at(5).isoformat(),
                                           now_lb=at(5), now_mono=1000.0)
        self.assertEqual((d.action, d.handled, d.resume_event), ("late_recovered", True, True))
        self.assertFalse(self.win(scheduler).late_recovered_used)
        self.assertEqual(self.nav_count(), 0)

    def test_crash_after_attempted_restart_no_second_nav(self):
        scheduler = self.make(now=at(5))
        self.mark(scheduler, release_attempted=True)
        self.page.calendar_results.append(usable_sample())
        d = scheduler.recover_window_state("restart_from_pause", at(4).isoformat(), at(5).isoformat(),
                                           now_lb=at(5), now_mono=1000.0)
        self.assertEqual((d.action, d.reason), ("pause", "window_action_outcome_uncertain"))
        self.assertEqual(self.nav_count(), 0)

    def test_crash_after_attempted_inprocess_manual_late_recovered(self):
        scheduler = self.make(now=at(5))
        self.mark(scheduler, release_attempted=True)
        self.page.calendar_results.append(usable_sample())
        d = scheduler.recover_window_state("in_process_manual", at(1).isoformat(), at(5).isoformat(),
                                           now_lb=at(5), now_mono=1000.0)
        self.assertEqual(d.action, "late_recovered")
        self.assertEqual(self.nav_count(), 0)

    def test_release_refresh_failure_restart_stays_paused(self):
        scheduler = self.make(now=at(5))
        self.mark(scheduler, release_attempted=True, release_failed=True)
        self.page.calendar_results.append(usable_sample())
        d = scheduler.recover_window_state("restart_from_pause", at(4).isoformat(), at(5).isoformat(),
                                           now_lb=at(5), now_mono=1000.0)
        self.assertEqual((d.action, d.reason), ("pause", "release_refresh_failed"))
        self.assertEqual(self.nav_count(), 0)

    def test_late_recovered_failure_restart_no_second_nav(self):
        scheduler = self.make(now=at(5))
        self.mark(scheduler, late_recovered_used=True, late_recovered_failed=True)
        self.page.calendar_results.append(usable_sample())
        d = scheduler.recover_window_state("restart_from_pause", at(4).isoformat(), at(5).isoformat(),
                                           now_lb=at(5), now_mono=1000.0)
        self.assertEqual((d.action, d.reason), ("pause", "late_recovered_failed"))
        self.assertEqual(self.nav_count(), 0)

    def test_restart_from_pause_release_ok_fast_read_no_nav(self):
        scheduler = self.make(now=at(5))
        self.mark(scheduler, release_attempted=True, release_ok=True)
        self.page.calendar_results.append(usable_sample())
        d = scheduler.recover_window_state("restart_from_pause", at(4).isoformat(), at(5).isoformat(),
                                           now_lb=at(5), now_mono=1000.0)
        self.assertEqual(d.action, "fast_read")
        self.assertEqual(self.nav_count(), 0)
        self.assertTrue(scheduler.fast_read)

    def test_recovery_shared_extra_budget_no_third_nav(self):
        # in_process_manual + 额外已用无结果 → 仅只读判定，不导航
        scheduler = self.make(now=at(5))
        self.mark(scheduler, release_attempted=True, release_no_data=True, release_retry_used=True)
        self.page.calendar_results.append(usable_sample())
        d = scheduler.recover_window_state("in_process_manual", at(1).isoformat(), at(5).isoformat(),
                                           now_lb=at(5), now_mono=1000.0)
        self.assertEqual(d.action, "fast_read")
        win = self.win(scheduler)
        self.assertTrue(win.release_retry_ok)
        self.assertFalse(win.late_recovered_used)
        self.assertEqual(self.nav_count(), 0)
        self.assertTrue(scheduler.fast_read)

    def test_recovery_extra_used_zero_data_fails(self):
        scheduler = self.make(now=at(5))
        self.mark(scheduler, release_attempted=True, release_no_data=True, release_retry_used=True)
        self.page.calendar_results.append(zero_sample())
        d = scheduler.recover_window_state("in_process_manual", at(1).isoformat(), at(5).isoformat(),
                                           now_lb=at(5), now_mono=1000.0)
        self.assertEqual((d.action, d.reason), ("pause", "release_retry_failed"))
        self.assertTrue(self.win(scheduler).release_retry_failed)
        self.assertEqual(self.nav_count(), 0)

    def test_recovery_extra_used_post_mismatch_fails(self):
        scheduler = self.make(now=at(5), posts=["上海", "北京"])
        self.mark(scheduler, release_attempted=True, release_no_data=True,
                  late_recovered_used=True)
        self.page.calendar_results.append(usable_sample("北京"))
        d = scheduler.recover_window_state("in_process_manual", at(1).isoformat(), at(5).isoformat(),
                                           now_lb=at(5), now_mono=1000.0)
        self.assertEqual((d.action, d.reason), ("pause", "post_mismatch"))
        self.assertTrue(self.win(scheduler).late_recovered_failed)
        self.assertEqual(self.nav_count(), 0)

    def test_recovery_extra_used_unreadable_uncertain(self):
        scheduler = self.make(now=at(5))
        self.mark(scheduler, release_attempted=True, release_no_data=True, release_retry_used=True)
        d = scheduler.recover_window_state("in_process_manual", at(1).isoformat(), at(5).isoformat(),
                                           now_lb=at(5), now_mono=1000.0)
        self.assertEqual((d.action, d.reason), ("pause", "window_action_outcome_uncertain"))
        self.assertEqual(self.nav_count(), 0)

    def test_recovery_branch_d_release_retry_and_remaining_lt_5(self):
        scheduler = self.make(now=at(5))
        self.mark(scheduler, release_attempted=True, release_no_data=True)
        self.page.calendar_results.append(usable_sample())
        d = scheduler.recover_window_state("restart_from_pause", at(4).isoformat(), at(5).isoformat(),
                                           now_lb=at(5), now_mono=1000.0)
        self.assertEqual(d.action, "release_retry")
        self.assertEqual(self.win(scheduler).release_retry_used, False)
        # 剩余 <5s
        store2 = ReleaseStateStore(self.state_dir / "rs-d-near-end.json")
        s2 = self.make(now=at(26), store=store2)
        self.mark(s2, release_attempted=True, release_no_data=True)
        self.page = s2.page
        self.page.calendar_results.append(usable_sample())
        d2 = s2.recover_window_state("restart_from_pause", at(25).isoformat(), at(26).isoformat(),
                                     now_lb=at(26), now_mono=1000.0)
        self.assertEqual((d2.action, d2.reason), ("pause", "release_refresh_failed"))
        self.assertTrue(store2.get("上海", ISO).release_failed)
        self.assertEqual(self.nav_count(), 0)

    def test_recovery_pending_intent_wait(self):
        scheduler = self.make(now=at(5))
        d = scheduler.recover_window_state("restart_from_pause", at(4).isoformat(), at(5).isoformat(),
                                           now_lb=at(5), now_mono=1000.0, pending_intent=True)
        self.assertEqual((d.action, d.reason, d.handled, d.active), ("wait", "pending_intent", True, True))
        self.assertEqual(self.nav_count(), 0)

    def test_recovery_guard_pause_and_challenge_manual(self):
        guard = DenyGuard("stale")
        scheduler = self.make(now=at(5), guard=guard)
        self.page.calendar_results.append(usable_sample())
        d = scheduler.recover_window_state("restart_from_pause", at(4).isoformat(), at(5).isoformat(),
                                           now_lb=at(5), now_mono=1000.0)
        self.assertEqual((d.action, d.reason), ("pause", "egress_stale"))
        self.assertEqual(self.nav_count(), 0)

        guard2 = DenyGuard("system_sleep")
        store = ReleaseStateStore(self.state_dir / "rs-guard-sleep.json")
        s2 = self.make(now=at(5), guard=guard2, store=store)
        self.page = s2.page
        self.page.calendar_results.append(usable_sample())
        d2 = s2.recover_window_state("restart_from_pause", at(4).isoformat(), at(5).isoformat(),
                                     now_lb=at(5), now_mono=1000.0)
        self.assertEqual((d2.action, d2.reason, d2.level), ("pause", "system_sleep", "critical"))

        store3 = ReleaseStateStore(self.state_dir / "rs-challenge.json")
        s3 = self.make(now=at(5), store=store3)
        self.page = s3.page
        self.page.calendar_results.append({"kind": "challenge"})
        d3 = s3.recover_window_state("restart_from_pause", at(4).isoformat(), at(5).isoformat(),
                                     now_lb=at(5), now_mono=1000.0)
        self.assertEqual((d3.action, d3.reason, d3.page_kind), ("manual", "challenge", "challenge"))

    def test_recovery_post_mismatch_pauses(self):
        scheduler = self.make(now=at(5), posts=["上海", "北京"])
        self.page.calendar_results.append(usable_sample("北京"))
        d = scheduler.recover_window_state("restart_from_pause", at(4).isoformat(), at(5).isoformat(),
                                           now_lb=at(5), now_mono=1000.0)
        self.assertEqual((d.action, d.reason), ("pause", "post_mismatch"))

    def test_recovery_restart_extra_used_without_result_uncertain(self):
        scheduler = self.make(now=at(5))
        self.mark(scheduler, release_attempted=True, release_no_data=True, late_recovered_used=True)
        self.page.calendar_results.append(usable_sample())
        d = scheduler.recover_window_state("restart_from_pause", at(4).isoformat(), at(5).isoformat(),
                                           now_lb=at(5), now_mono=1000.0)
        self.assertEqual((d.action, d.reason), ("pause", "window_action_outcome_uncertain"))
        self.assertFalse(self.win(scheduler).late_recovered_ok)

    def test_recovery_io_error_on_missed_no_nav(self):
        # 暂停跨过周一放号，现周二：missed 记录写失败 → pause release_state_io_error
        tuesday = datetime(2026, 6, 2, 10, 0, 0, tzinfo=CHINA)
        scheduler = self.make(now=tuesday)
        with mock.patch.object(self.store, "mutate", side_effect=ReleaseStateIOError("disk")):
            d = scheduler.recover_window_state(
                "restart_from_pause",
                datetime(2026, 6, 1, 14, 0, 0, tzinfo=CHINA).isoformat(),
                tuesday.isoformat(), now_lb=tuesday, now_mono=1000.0)
        self.assertEqual((d.action, d.reason), ("pause", "release_state_io_error"))
        self.assertEqual(self.nav_count(), 0)

    def test_missed_release_no_catchup(self):
        tuesday = datetime(2026, 6, 2, 10, 0, 0, tzinfo=CHINA)
        scheduler = self.make(now=tuesday)
        pause_at = datetime(2026, 6, 1, 14, 0, 0, tzinfo=CHINA)
        d = scheduler.recover_window_state(
            "restart_from_pause", pause_at.isoformat(), tuesday.isoformat(),
            now_lb=tuesday, now_mono=1000.0)
        self.assertEqual((d.action, d.active, d.handled), ("outside_window", False, False))
        self.assertEqual(len(d.missed), 1)
        self.assertEqual(d.missed[0]["post"], "上海")
        self.assertEqual(d.missed_release_at, ISO)
        win = self.win(scheduler)
        self.assertTrue(win.missed_reported)
        self.assertFalse(win.release_attempted)
        self.assertFalse(win.release_ok)
        self.assertEqual(self.nav_count(), 0)
        # 再次恢复不重复报告
        d2 = scheduler.recover_window_state(
            "restart_from_pause", pause_at.isoformat(), tuesday.isoformat(),
            now_lb=tuesday, now_mono=1001.0)
        self.assertEqual(d2.missed, [])

    def test_pause_spans_multiple_releases_missed_events(self):
        # 暂停从周一 14:00 到次周周二 13:00：上海周一 6/1、北京周四 6/4、上海周一 6/8
        resume_at = datetime(2026, 6, 9, 13, 0, 0, tzinfo=CHINA)
        scheduler = self.make(now=resume_at, posts=["上海", "北京"])
        pause_at = datetime(2026, 6, 1, 14, 0, 0, tzinfo=CHINA)
        d = scheduler.recover_window_state(
            "restart_from_pause", pause_at.isoformat(), resume_at.isoformat(),
            now_lb=resume_at, now_mono=1000.0)
        self.assertEqual(len(d.missed), 3)
        self.assertEqual({item["post"] for item in d.missed}, {"上海", "北京"})
        self.assertEqual(d.missed_release_at, "2026-06-08T15:00:00+08:00")
        missed_events = [data for kind, data in self.events if kind == "release_missed"]
        self.assertEqual(len(missed_events), 3)
        # 全部 missed_reported
        for item in d.missed:
            self.assertTrue(self.store.get(item["post"], item["release_at"]).missed_reported)
        self.assertEqual(self.nav_count(), 0)

    def test_check_planned_release_after_window_end_records_missed(self):
        scheduler = self.make(now=at(31))
        planned = Release(RELEASE_AT, "上海")
        d = scheduler.check_planned_release(planned, now_lb=at(31), now_mono=1000.0)
        self.assertEqual((d.action, d.handled, d.level), ("missed", True, "strong"))
        self.assertTrue(self.win(scheduler).missed_reported)
        self.assertEqual(d.missed_release_at, ISO)
        # 重复不再报告
        self.assertIsNone(scheduler.check_planned_release(planned, now_lb=at(32), now_mono=1001.0))
        # 窗口内有 ok 不记 missed
        win = self.store.get_or_create("北京", "2026-06-04T11:00:00+08:00")
        self.store.mutate(win, release_ok=True)
        r_bj = Release(datetime(2026, 6, 4, 11, 0, 0, tzinfo=CHINA), "北京")
        self.assertIsNone(scheduler.check_planned_release(r_bj, now_lb=datetime(2026, 6, 4, 12, 0, 0, tzinfo=CHINA),
                                                         now_mono=1002.0))
        self.assertFalse(win.missed_reported)

    def test_check_planned_release_io_error_pauses(self):
        scheduler = self.make(now=at(31))
        planned = Release(RELEASE_AT, "上海")
        with mock.patch.object(self.store, "mutate", side_effect=ReleaseStateIOError("disk")):
            d = scheduler.check_planned_release(planned, now_lb=at(31), now_mono=1000.0)
        self.assertEqual((d.action, d.reason), ("pause", "release_state_io_error"))

    def test_pause_freezes_regular_cadence(self):
        scheduler = self.make(now=at(-600))
        scheduler.mark_pause_enter(now_mono=1000.0, wall=at(-600))
        scheduler.next_regular_due_mono = 1100.0
        scheduler.resume_freeze(now_mono=1250.0, now_lb=at(-350))
        self.assertAlmostEqual(scheduler.next_regular_due_mono, 1350.0, places=3)
        self.assertIsNone(scheduler.pause_started_mono)

    def test_window_inflight_single_flight(self):
        scheduler = self.make(now=at(10))
        scheduler.window_nav_inflight = True
        r = scheduler.run_release_refresh("上海", Release(RELEASE_AT, "上海"),
                                          now_lb=at(10), now_mono=1000.0)
        self.assertEqual((r.status, r.reason), ("pause", "window_nav_budget_violation"))
        self.assertEqual(r.detail, "inflight")


if __name__ == "__main__":
    unittest.main()
