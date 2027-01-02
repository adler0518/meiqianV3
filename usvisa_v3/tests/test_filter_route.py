"""日历筛选规则、筛选状态机与 RouteTracker 单元测试（离线，无 JS/网络）。"""
from __future__ import annotations

import copy
import tempfile
import unittest
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from usvisa_v3.filter import (
    CONTINUE, POSTS_EN, WAIT, Action, Hit, ReadyHit, Rule, ScreeningState,
    fingerprint, has_usable_slots, make_rule, screening_step, valid_date, valid_time,
)
from usvisa_v3.releases import CHINA
from usvisa_v3.route import RouteState, RouteTracker
from usvisa_v3.state import PersistentState, StateError
from usvisa_v3.tests.fakes import make_config, make_rule as fake_rule

NOW = datetime(2027, 1, 10, 9, 30, 0, tzinfo=CHINA)


class RulePayloadTests(unittest.TestCase):
    def test_rule_calendar_payload_exact_keys_and_no_test_origin(self):
        rule = Rule(post="上海", names=("ZHANG SAN",), posts=("上海", "北京"),
                    route="interview", route_verified=True,
                    highlight={"date": "2027-01-12", "text": "命中"},
                    parts=("morning",), start="2027-01-01", end="2027-02-01")
        payload = rule.calendar_payload()
        self.assertEqual(set(payload.keys()), {
            "post", "post_en", "posts", "names", "route", "route_verified",
            "highlight", "post_aliases",
        })
        self.assertNotIn("test_origin", payload)
        self.assertNotIn("origin", "".join(payload.keys()))
        self.assertEqual(payload["post"], "上海")
        self.assertEqual(payload["post_en"], "SHANGHAI")
        self.assertEqual(payload["posts"], ["上海", "北京"])
        self.assertEqual(payload["names"], ["ZHANG SAN"])
        self.assertEqual(payload["route"], "interview")
        self.assertTrue(payload["route_verified"])
        self.assertEqual(payload["highlight"], {"date": "2027-01-12", "text": "命中"})
        self.assertEqual(len(payload["post_aliases"]), 5)
        payload["post_aliases"][0]["post"] = "X"
        self.assertEqual(rule.post_aliases[0]["post"], "上海")
        self.assertIsInstance(rule.post_aliases, tuple)

    def test_rule_post_en_fallback_and_alias_coercion(self):
        rule = Rule(post="广州", posts=["广州", "上海"], names=["A B"], blacklist=["2027-01-01"])
        self.assertEqual(rule.post_en, "GUANGZHOU")
        self.assertEqual(rule.posts, ("广州", "上海"))
        self.assertEqual(rule.names, ("A B",))
        self.assertIsInstance(rule.blacklist, frozenset)
        custom = Rule(post="上海", post_en="CUSTOM", parts=["morning"], ranges=[["09:00", "10:00"]])
        self.assertEqual(custom.post_en, "CUSTOM")
        self.assertEqual(custom.parts, ("morning",))
        self.assertEqual(custom.ranges, (("09:00", "10:00"),))

    def test_fingerprint_stable_and_sensitive(self):
        r1 = fake_rule(post="上海", names=("A B",), start="2027-01-01", parts=("morning",))
        r2 = fake_rule(post="上海", names=("A B",), start="2027-01-01", parts=("morning",))
        self.assertEqual(fingerprint(r1), fingerprint(r2))
        r3 = fake_rule(post="上海", names=("A B",), start="2027-01-02", parts=("morning",))
        self.assertNotEqual(fingerprint(r1), fingerprint(r3))
        r4 = fake_rule(post="上海", names=("A B",), start="2027-01-01", parts=("morning",),
                       route="interview", route_verified=True)
        self.assertNotEqual(fingerprint(r1), fingerprint(r4))

    def test_make_rule_from_config_and_route_gate(self):
        tmp = Path(tempfile.mkdtemp(prefix="usvisa-filter-"))
        self.addCleanup(lambda: __import__("shutil").rmtree(tmp, ignore_errors=True))
        cfg, _, _ = make_config(tmp, name="inst", posts=["上海", "北京"],
                                probes={3: {"observations": {
                                    "modifies_application": False, "group_preserved": True,
                                    "recoverable": True, "post_switch_mechanism": "full_reload"}}})
        # 无 route_state => auto 未核实
        rule = make_rule(cfg)
        self.assertEqual(rule.post, "上海")
        self.assertEqual(rule.route, "auto")
        self.assertFalse(rule.route_verified)
        self.assertEqual(rule.posts, ("上海", "北京"))
        self.assertEqual(rule.names, tuple(cfg.names))
        self.assertEqual(rule.post_aliases, tuple(
            {"post": zh, "post_en": en} for zh, en in POSTS_EN.items()))
        # auto 即使 verified=True 也不得视为已核实
        rule_auto = make_rule(cfg, {"route": "auto", "verified": True})
        self.assertEqual((rule_auto.route, rule_auto.route_verified), ("auto", False))
        # interview verified=False 仍视为未核实
        rule_unver = make_rule(cfg, {"route": "interview", "verified": False})
        self.assertEqual((rule_unver.route, rule_unver.route_verified), ("auto", False))
        # 已核实 interview + target_post + highlight
        rule_ok = make_rule(cfg, {"route": "interview", "verified": True},
                            target_post="北京", highlight={"text": "x"})
        self.assertEqual((rule_ok.post, rule_ok.post_en), ("北京", "BEIJING"))
        self.assertEqual((rule_ok.route, rule_ok.route_verified), ("interview", True))
        self.assertEqual(rule_ok.highlight, {"text": "x"})
        # 改签未启用 => reschedule_max_date None
        self.assertIsNone(rule_ok.reschedule_max_date)
        # 非法 route 状态降级 auto
        rule_bad = make_rule(cfg, {"route": "bogus", "verified": True})
        self.assertEqual((rule_bad.route, rule_bad.route_verified), ("auto", False))

    def test_rule_with_highlight_mutates_and_returns_self(self):
        rule = fake_rule()
        same = rule.with_highlight({"text": "高亮"})
        self.assertIs(same, rule)
        self.assertEqual(rule.highlight, {"text": "高亮"})
        rule.with_highlight(None)
        self.assertIsNone(rule.highlight)


class ValidDateTests(unittest.TestCase):
    def test_valid_date_bounds_and_format(self):
        rule = Rule(post="上海", start="2027-01-10", end="2027-01-20",
                    blacklist=frozenset({"2027-01-12"}))
        self.assertTrue(valid_date("2027-01-10", rule, NOW))
        self.assertTrue(valid_date("2027-01-20", rule, NOW))
        self.assertFalse(valid_date("2027-01-09", rule, NOW))  # before start and today
        self.assertFalse(valid_date("2027-01-21", rule, NOW))
        self.assertFalse(valid_date("2027-01-12", rule, NOW))
        for bad in ("2027-1-11", "20270111", "2027-02-30", "", None, 20270111):
            self.assertFalse(valid_date(bad, rule, NOW), bad)

    def test_valid_date_today_and_reschedule_max_and_timezone(self):
        rule = Rule(post="上海")
        self.assertTrue(valid_date("2027-01-10", rule, NOW))
        self.assertFalse(valid_date("2027-01-09", rule, NOW))
        # now_lb 为 UTC 前一日 16:00 => 中国时间已是次日 00:00 => today=2027-01-11
        utc_now = datetime(2027, 1, 10, 16, 0, 0, tzinfo=timezone.utc)
        self.assertFalse(valid_date("2027-01-10", rule, utc_now))
        self.assertTrue(valid_date("2027-01-11", rule, utc_now))
        # 改签上限
        resched = Rule(post="上海", reschedule_max_date="2027-01-15")
        self.assertTrue(valid_date("2027-01-15", resched, NOW))
        self.assertFalse(valid_date("2027-01-16", resched, NOW))
        # 空 start/end 不限制
        open_rule = Rule(post="上海")
        self.assertTrue(valid_date("2099-12-31", open_rule, NOW))

    def test_valid_date_weekdays_filter_and_fingerprint(self):
        # 2027-01-11 is Monday (1), 12 Tue (2), 13 Wed (3), 14 Thu (4), 15 Fri (5), 16 Sat (6), 17 Sun (7)
        rule = Rule(post="武汉", weekdays=(3, 4, 5))
        self.assertFalse(valid_date("2027-01-11", rule, NOW))
        self.assertFalse(valid_date("2027-01-12", rule, NOW))
        self.assertTrue(valid_date("2027-01-13", rule, NOW))
        self.assertTrue(valid_date("2027-01-14", rule, NOW))
        self.assertTrue(valid_date("2027-01-15", rule, NOW))
        self.assertFalse(valid_date("2027-01-16", rule, NOW))
        self.assertFalse(valid_date("2027-01-17", rule, NOW))
        r_plain = Rule(post="武汉")
        self.assertNotEqual(fingerprint(rule), fingerprint(r_plain))


class ValidTimeTests(unittest.TestCase):
    def test_valid_time_format_and_past(self):
        rule = Rule(post="上海")
        today = "2027-01-10"
        self.assertFalse(valid_time(today, "09:30", rule, NOW))  # 等于 now_lb 视为已过
        self.assertTrue(valid_time(today, "09:31", rule, NOW))
        self.assertTrue(valid_time("2027-01-11", "08:00", rule, NOW))
        self.assertFalse(valid_time("2027-01-09", "23:00", rule, NOW))
        for bad in ("9:30", "09:30:00", "0930", "", None, "25:00", "09:60"):
            self.assertFalse(valid_time(today, bad, rule, NOW), bad)

    def test_valid_time_preferences_parts_and_ranges(self):
        day = "2027-01-11"
        self.assertTrue(valid_time(day, "07:00", Rule(post="上海"), NOW))
        self.assertTrue(valid_time(day, "23:59", Rule(post="上海"), NOW))
        parts = Rule(post="上海", parts=("morning",))
        self.assertTrue(valid_time(day, "11:59", parts, NOW))
        self.assertFalse(valid_time(day, "12:00", parts, NOW))
        self.assertTrue(valid_time(day, "00:00", parts, NOW))  # part 按 hour<12 归 morning
        afternoon = Rule(post="上海", parts=("afternoon",))
        self.assertTrue(valid_time(day, "12:00", afternoon, NOW))
        self.assertFalse(valid_time(day, "11:59", afternoon, NOW))
        ranges = Rule(post="上海", ranges=(("09:00", "10:00"), ("14:30", "15:00")))
        self.assertTrue(valid_time(day, "09:00", ranges, NOW))
        self.assertTrue(valid_time(day, "10:00", ranges, NOW))
        self.assertFalse(valid_time(day, "10:01", ranges, NOW))
        self.assertTrue(valid_time(day, "14:30", ranges, NOW))
        self.assertTrue(valid_time(day, "15:00", ranges, NOW))
        self.assertFalse(valid_time(day, "15:01", ranges, NOW))
        # parts 与 ranges 为 OR
        both = Rule(post="上海", parts=("morning",), ranges=(("15:00", "16:00"),))
        self.assertTrue(valid_time(day, "08:00", both, NOW))
        self.assertTrue(valid_time(day, "15:30", both, NOW))
        self.assertFalse(valid_time(day, "12:00", both, NOW))


class HasUsableSlotsTests(unittest.TestCase):
    def test_has_usable_slots(self):
        self.assertFalse(has_usable_slots(None))
        self.assertFalse(has_usable_slots([]))
        self.assertFalse(has_usable_slots({"kind": "loading"}))
        self.assertFalse(has_usable_slots({"kind": "calendar", "dates": [], "times": []}))
        self.assertFalse(has_usable_slots({"kind": "empty", "dates": []}))
        self.assertTrue(has_usable_slots({"kind": "calendar", "dates": ["2027-01-12"], "times": ["09:00"]}))
        self.assertTrue(has_usable_slots({"kind": "calendar", "dates": ["2027-01-12"], "date_only": True}))
        self.assertFalse(has_usable_slots({"kind": "calendar", "dates": ["2027-01-12"], "date_only": False}))
        self.assertTrue(has_usable_slots({"kind": "calendar", "has_slots": True}))
        self.assertFalse(has_usable_slots({"kind": "calendar", "has_slots": False,
                                           "dates": ["2027-01-12"], "times": ["09:00"]}))
        # 无 dates 即使有 times 也不算可用
        self.assertFalse(has_usable_slots({"kind": "calendar", "dates": [], "times": ["09:00"]}))


class ScreeningStepTests(unittest.TestCase):
    def _rule(self, **kw):
        return Rule(post="上海", **kw)

    def test_invalid_or_non_calendar_samples_wait_singleton(self):
        rule = self._rule()
        state = ScreeningState()
        for sample in (None, [], "x", {"kind": "empty"}, {"kind": "loading"},
                       {"kind": "access"}, {"kind": "route_unverified"},
                       {"kind": "route_mismatch"}, {"kind": "wrong_group"},
                       {"kind": "post_missing"}, {"kind": "site_error"},
                       {"kind": "site_blocked"}, {"kind": "payment_gate"},
                       {"kind": "confirmation"}):
            self.assertIs(screening_step(sample, rule, state, NOW), WAIT)

    def test_choose_day_then_time_then_submit(self):
        rule = self._rule()
        state = ScreeningState()
        sample = {"kind": "calendar", "dates": ["2027-01-12", "2027-01-11"],
                  "selected_day": None, "times": ["10:00"], "selected_times": [], "submit": False}
        a = screening_step(sample, rule, state, NOW)
        self.assertIsInstance(a, Action)
        self.assertEqual((a.name, a.pick), ("choose_day", {"date": "2027-01-11"}))
        # selected_day 已匹配但时段来自旧日期：先选时段（times 仅在 selected_day==day 时读取）
        sample2 = dict(sample, selected_day="2027-01-11")
        a2 = screening_step(sample2, rule, state, NOW)
        self.assertEqual((a2.name, a2.pick), ("choose_time", {"date": "2027-01-11", "time_slot": "10:00"}))
        sample3 = dict(sample2, selected_times=["10:00"])
        self.assertIs(screening_step(sample3, rule, state, NOW), WAIT)
        sample4 = dict(sample3, submit=True)
        hit = screening_step(sample4, rule, state, NOW)
        self.assertIsInstance(hit, ReadyHit)
        self.assertEqual(hit.hit, Hit(post="上海", date="2027-01-11", time_slot="10:00"))

    def test_earliest_sorted_time_and_selected_times_narrowing(self):
        rule = self._rule()
        state = ScreeningState()
        sample = {"kind": "calendar", "dates": ["2027-01-11"], "selected_day": "2027-01-11",
                  "times": ["15:00", "09:00", "09:00", "12:00"],
                  "selected_times": ["09:00", "12:00", "15:00"], "submit": True}
        a = screening_step(sample, rule, state, NOW)
        self.assertEqual((a.name, a.pick["time_slot"]), ("choose_time", "09:00"))
        sample["selected_times"] = ["09:00"]
        self.assertIsInstance(screening_step(sample, rule, state, NOW), ReadyHit)

    def test_times_not_mixed_across_days(self):
        # 2027-01-10 被黑名单排除，页面 selected_day 仍停在旧日 10，times 属于旧日；不得用于 11
        rule = self._rule(blacklist=frozenset({"2027-01-10"}))
        state = ScreeningState()
        sample = {"kind": "calendar", "dates": ["2027-01-10", "2027-01-11"],
                  "selected_day": "2027-01-10", "times": ["10:00"],
                  "selected_times": ["10:00"], "submit": True}
        a = screening_step(sample, rule, state, NOW)
        self.assertEqual((a.name, a.pick), ("choose_day", {"date": "2027-01-11"}))
        # 选中 11 后页面尚未刷新 times（仍为空）=> WAIT，不直接用旧 times 提交
        pending = dict(sample, selected_day="2027-01-11", times=[], submit=False)
        self.assertIs(screening_step(pending, rule, state, NOW), WAIT)

    def test_skip_day_pref_only_times_then_next_date_hit(self):
        rule = self._rule(parts=("morning",))
        state = ScreeningState()
        first = {"kind": "calendar", "dates": ["2027-01-11", "2027-01-12"],
                 "selected_day": "2027-01-11", "times": ["13:00", "14:00"],
                 "selected_times": [], "submit": False}
        d = screening_step(first, rule, state, NOW)
        self.assertIs(d, CONTINUE)
        self.assertIn("2027-01-11", state.skipped_days)
        # 下一轮自动取次早日期
        second = dict(first, dates=["2027-01-11", "2027-01-12"], selected_day="2027-01-11")
        a = screening_step(second, rule, state, NOW)
        self.assertEqual((a.name, a.pick), ("choose_day", {"date": "2027-01-12"}))
        third = dict(second, selected_day="2027-01-12", times=["09:00"])
        a2 = screening_step(third, rule, state, NOW)
        self.assertEqual((a2.name, a2.pick["time_slot"]), ("choose_time", "09:00"))

    def test_skip_day_capacity_insufficient_full_true(self):
        rule = self._rule()
        state = ScreeningState()
        sample = {"kind": "calendar", "dates": ["2027-01-12"], "selected_day": "2027-01-12",
                  "times": [], "full": True, "submit": False}
        self.assertIs(screening_step(sample, rule, state, NOW), CONTINUE)
        self.assertIn("2027-01-12", state.skipped_days)
        # 无可用日期后返回 WAIT
        self.assertIs(screening_step(sample, rule, state, NOW), WAIT)

    def test_full_true_with_some_valid_times_still_chooses_time(self):
        rule = self._rule()
        state = ScreeningState()
        sample = {"kind": "calendar", "dates": ["2027-01-12"], "selected_day": "2027-01-12",
                  "times": ["08:00", "09:00"], "full": True, "selected_times": []}
        a = screening_step(sample, rule, state, NOW)
        self.assertEqual((a.name, a.pick), ("choose_time", {"date": "2027-01-12", "time_slot": "08:00"}))
        self.assertNotIn("2027-01-12", state.skipped_days)

    def test_today_past_times_skipped(self):
        rule = self._rule()
        # NOW = 09:30：当天 09:00/09:30 已过，只剩 10:00
        sample = {"kind": "calendar", "dates": ["2027-01-10"], "selected_day": "2027-01-10",
                  "times": ["09:00", "09:30", "10:00"], "selected_times": []}
        a = screening_step(sample, rule, ScreeningState(), NOW)
        self.assertEqual((a.name, a.pick["time_slot"]), ("choose_time", "10:00"))
        # 当天全部已过 => 跳过该日
        state = ScreeningState()
        past = dict(sample, times=["08:00", "09:00", "09:30"])
        self.assertIs(screening_step(past, rule, state, NOW), CONTINUE)
        self.assertIn("2027-01-10", state.skipped_days)

    def test_scopes_blacklist_and_out_of_range_days_filtered(self):
        rule = self._rule(start="2027-01-12", end="2027-01-15",
                          blacklist=frozenset({"2027-01-12"}))
        state = ScreeningState()
        sample = {"kind": "calendar", "dates": ["2027-01-10", "2027-01-12", "2027-01-16", "2027-01-13"],
                  "selected_day": None, "times": ["09:00"]}
        a = screening_step(sample, rule, state, NOW)
        self.assertEqual((a.name, a.pick), ("choose_day", {"date": "2027-01-13"}))

    def test_next_month_and_open_days_once_then_wait(self):
        rule = self._rule()
        state = ScreeningState()
        sample = {"kind": "calendar", "dates": [], "next": True, "month": "2027-02",
                  "open_days": True}
        a = screening_step(sample, rule, state, NOW)
        self.assertEqual(a.name, "next_month")
        # 已观察过该月且 open_days 未点 => open_days
        a2 = screening_step(sample, rule, state, NOW)
        self.assertEqual(a2.name, "open_days")
        self.assertIs(screening_step(sample, rule, state, NOW), WAIT)
        # reset 后可重新触发
        state.reset()
        self.assertEqual(screening_step(sample, rule, state, NOW).name, "next_month")

    def test_next_month_not_repeated_when_no_next(self):
        rule = self._rule()
        state = ScreeningState()
        sample = {"kind": "calendar", "dates": [], "open_days": True}
        self.assertEqual(screening_step(sample, rule, state, NOW).name, "open_days")
        self.assertIs(screening_step(sample, rule, state, NOW), WAIT)

    def test_date_only_two_step_ready_hit_and_prefs_no_ready(self):
        rule = self._rule()
        state = ScreeningState()
        sample = {"kind": "calendar", "dates": ["2027-01-12"], "date_only": True,
                  "selected_day": "2027-01-12", "times": []}
        self.assertIs(screening_step(sample, rule, state, NOW), WAIT)
        self.assertEqual(state.date_only_seen, "2027-01-12")
        hit = screening_step(sample, rule, state, NOW)
        self.assertIsInstance(hit, ReadyHit)
        self.assertEqual(hit.hit, Hit(post="上海", date="2027-01-12", time_slot=""))
        # 有偏好时 date_only 不直接 ReadyHit，也未 full/times => WAIT（不 skip）
        state2 = ScreeningState()
        pref_rule = self._rule(parts=("morning",))
        self.assertIs(screening_step(sample, pref_rule, state2, NOW), WAIT)
        self.assertNotIn("2027-01-12", state2.skipped_days)
        # date_only 标记清除后 date_only_seen 重置
        screening_step(sample, rule, state, NOW)
        normal = dict(sample, date_only=False, times=[])
        screening_step(normal, rule, state, NOW)
        self.assertIsNone(state.date_only_seen)

    def test_date_only_selected_day_change_resets_ready_again(self):
        rule = self._rule()
        state = ScreeningState()
        s1 = {"kind": "calendar", "dates": ["2027-01-12", "2027-01-13"], "date_only": True,
              "selected_day": "2027-01-12", "times": []}
        self.assertIs(screening_step(s1, rule, state, NOW), WAIT)
        self.assertIsInstance(screening_step(s1, rule, state, NOW), ReadyHit)
        self.assertEqual(state.date_only_seen, "2027-01-12")

    def test_times_empty_no_full_no_date_only_waits_triggers_controls(self):
        rule = self._rule()
        state = ScreeningState()
        sample = {"kind": "calendar", "dates": ["2027-01-12"], "selected_day": "2027-01-12",
                  "times": [], "full": False, "next": True, "month": "2027-02"}
        a = screening_step(sample, rule, state, NOW)
        self.assertEqual(a.name, "next_month")
        self.assertNotIn("2027-01-12", state.skipped_days)

    def test_refresh_state_reset_clears_skipped_days(self):
        state = ScreeningState(skipped_days={"2027-01-12"}, observed_months={"2027-02"},
                               opened_days=True, date_only_seen="2027-01-12")
        state.reset()
        self.assertEqual(state.skipped_days, set())
        self.assertEqual(state.observed_months, set())
        self.assertFalse(state.opened_days)
        self.assertIsNone(state.date_only_seen)
        rule = self._rule()
        sample = {"kind": "calendar", "dates": ["2027-01-12"], "selected_day": None, "times": []}
        self.assertEqual(screening_step(sample, rule, state, NOW).pick, {"date": "2027-01-12"})


class FakeState:
    def __init__(self, route_state=None, fail=False):
        self.data = {}
        if route_state is not None:
            self.data["route_state"] = dict(route_state)
        self.fail = fail
        self.saved = 0

    def set_route_state(self, route_state):
        if self.fail:
            raise StateError("disk")
        self.data["route_state"] = dict(route_state)
        self.saved += 1


class RouteTrackerTests(unittest.TestCase):
    def _config(self, generic=None):
        return SimpleNamespace(generic_calendar_route=generic)

    def _tracker(self, state, generic=None, events=None):
        return RouteTracker(state, self._config(generic),
                            event_fn=(lambda kind, data: events.append((kind, data))) if events is not None else None,
                            now_fn=lambda: "2027-01-10T09:30:00+08:00")

    def test_route_record_first_calendar_sample_persists(self):
        state = FakeState()
        events = []
        tracker = self._tracker(state, events=events)
        self.assertEqual(tracker.observe({"kind": "calendar", "route": "interview"}, context="watch"), "")
        rs = state.data["route_state"]
        self.assertEqual(rs["route"], "interview")
        self.assertTrue(rs["verified"])
        self.assertEqual(rs["observed_title_route"], "interview")
        self.assertEqual(rs["source"], "calendar_first")
        self.assertEqual(rs["recorded_at"], "2027-01-10T09:30:00+08:00")
        self.assertEqual(state.saved, 1)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0][0], "route_recorded")
        self.assertEqual(events[0][1]["context"], "watch")
        # 再次相同样本：通过且不再写盘/发事件
        self.assertEqual(tracker.observe({"kind": "calendar", "route": "interview"}), "")
        self.assertEqual(state.saved, 1)
        self.assertEqual(len(events), 1)

    def test_route_mismatch_on_explicit_titled_sample(self):
        state = FakeState()
        events = []
        tracker = self._tracker(state, events=events)
        tracker.observe({"kind": "empty", "route": "waiver"})
        self.assertEqual(tracker.observe({"kind": "calendar", "route": "interview"}), "route_mismatch")
        self.assertEqual(state.data["route_state"]["route"], "waiver")
        self.assertEqual(state.data["route_state"]["source"], "calendar_first")
        self.assertEqual(events[-1][0], "route_conflict")

    def test_route_generic_uncalibrated_then_p4_restart_calibrates(self):
        state = FakeState()
        events = []
        tracker = self._tracker(state, generic=None, events=events)
        self.assertEqual(tracker.observe({"kind": "calendar", "route": ""}), "")
        rs = state.data["route_state"]
        self.assertEqual((rs["route"], rs["verified"], rs["source"]), ("auto", False, None))
        self.assertEqual(rs["observed_title_route"], "")
        self.assertIsNotNone(rs["recorded_at"])
        self.assertEqual(events[0][0], "route_unverified")
        saved_after_first = state.saved
        # 第二次 generic 未核实：不重复写状态但可发事件
        tracker.observe({"kind": "calendar", "route": ""})
        self.assertEqual(state.saved, saved_after_first)
        # 补做 P-4 重启（新 tracker/config）
        tracker2 = self._tracker(state, generic="waiver", events=events)
        self.assertEqual(tracker2.observe({"kind": "calendar", "route": ""}), "")
        rs2 = state.data["route_state"]
        self.assertEqual(rs2["route"], "waiver")
        self.assertTrue(rs2["verified"])
        self.assertEqual(rs2["source"], "p4_calibration")
        self.assertEqual(rs2["observed_title_route"], "")
        self.assertEqual(rs2["recorded_at"], rs["recorded_at"])
        self.assertEqual(events[-1][0], "route_calibrated")
        # 之后 generic 通过不再写
        saved = state.saved
        self.assertEqual(tracker2.observe({"kind": "calendar", "route": ""}), "")
        self.assertEqual(state.saved, saved)

    def test_route_generic_p4_first_sample_calibrates(self):
        state = FakeState()
        events = []
        tracker = self._tracker(state, generic="interview", events=events)
        self.assertEqual(tracker.observe({"kind": "empty", "route": "auto"}), "")
        rs = state.data["route_state"]
        self.assertEqual((rs["route"], rs["verified"], rs["source"]), ("interview", True, "p4_calibration"))
        self.assertEqual(events[-1][0], "route_calibrated")

    def test_route_explicit_route_not_overridden_by_p4(self):
        state = FakeState()
        events = []
        # 先固化显式 interview
        self._tracker(state, generic=None, events=events).observe({"kind": "calendar", "route": "interview"})
        saved = state.saved
        # 相同 P-4 generic 完成：不覆盖 source/route，不写盘
        events2 = []
        t_same = self._tracker(state, generic="interview", events=events2)
        self.assertEqual(t_same.observe({"kind": "calendar", "route": ""}), "")
        rs = state.data["route_state"]
        self.assertEqual((rs["route"], rs["source"]), ("interview", "calendar_first"))
        self.assertEqual(state.saved, saved)
        # 不同 P-4 generic：冲突暂停，不静默覆盖
        t_conflict = self._tracker(state, generic="waiver", events=events2)
        self.assertEqual(t_conflict.observe({"kind": "calendar", "route": ""}), "route_mismatch")
        rs2 = state.data["route_state"]
        self.assertEqual((rs2["route"], rs2["source"]), ("interview", "calendar_first"))
        self.assertEqual(events2[-1][0], "route_conflict")
        # P-4 缺失/非法不降级不覆盖
        self.assertEqual(self._tracker(state, generic=None).observe({"kind": "calendar", "route": ""}), "")
        self.assertEqual(state.data["route_state"]["route"], "interview")

    def test_route_p4_conflict_pauses(self):
        state = FakeState()
        events = []
        self._tracker(state, generic="interview", events=events).observe({"kind": "calendar", "route": ""})
        self.assertEqual(state.data["route_state"]["source"], "p4_calibration")
        conflict_events = []
        t = self._tracker(state, generic="waiver", events=conflict_events)
        self.assertEqual(t.observe({"kind": "calendar", "route": ""}), "route_mismatch")
        self.assertEqual(state.data["route_state"]["route"], "interview")
        self.assertEqual(conflict_events[-1][0], "route_conflict")
        self.assertEqual(conflict_events[-1][1]["calibration"], "waiver")

    def test_route_unverified_never_calibrated_by_invalid_p4(self):
        state = FakeState()
        state.data["route_state"] = {"route": "auto", "verified": False, "observed_title_route": "",
                                     "source": None, "recorded_at": None}
        tracker = self._tracker(state, generic=None)
        tracker.observe({"kind": "calendar", "route": ""})
        rs = state.data["route_state"]
        self.assertEqual((rs["route"], rs["verified"], rs["source"]), ("auto", False, None))

    def test_route_confirmation_rules(self):
        # 未核实 => 不写状态不报 mismatch
        state = FakeState()
        events = []
        t = self._tracker(state, events=events)
        self.assertEqual(t.observe({"kind": "confirmation", "route": "waiver"}), "")
        self.assertEqual(state.data.get("route_state"), None)
        self.assertEqual(events, [])
        # 已核实 interview，config 也有 P4 auto 不应干扰 confirmation
        fixed = FakeState({"route": "interview", "verified": True, "observed_title_route": "interview",
                           "source": "calendar_first", "recorded_at": "x"})
        t2 = self._tracker(fixed, events=events)
        self.assertEqual(t2.observe({"kind": "confirmation", "route": ""}), "")
        self.assertEqual(t2.observe({"kind": "confirmation", "route": "interview"}), "")
        self.assertEqual(t2.observe({"kind": "confirmation", "route": "auto"}), "")
        self.assertEqual(t2.observe({"kind": "confirmation", "route": "waiver"}), "route_mismatch")
        self.assertEqual(events[-1][0], "route_conflict")
        # auto 即使 verified=True 也不匹配
        auto = FakeState({"route": "auto", "verified": True})
        self.assertEqual(self._tracker(auto).observe({"kind": "confirmation", "route": "interview"}), "")
        self.assertFalse(self._tracker(auto).current().verified)

    def test_route_other_sample_kinds_ignored_and_non_dict(self):
        state = FakeState()
        events = []
        t = self._tracker(state, generic="interview", events=events)
        for sample in (None, "x", 123, {"kind": "choose_post", "route": "waiver"},
                       {"kind": "wrong_group", "route": "waiver"},
                       {"kind": "calendar", "route": "bogus"}):
            self.assertEqual(t.observe(sample), "")
        self.assertEqual(state.saved, 0)
        self.assertEqual(events, [])

    def test_route_save_failure_propagates_and_no_event_no_overwrite(self):
        state = FakeState(fail=True)
        events = []
        t = self._tracker(state, events=events)
        with self.assertRaises(StateError):
            t.observe({"kind": "calendar", "route": "interview"})
        self.assertNotIn("route_state", state.data)
        self.assertEqual(events, [])
        # current 仍未核实
        self.assertFalse(t.current().verified)
        self.assertEqual(t.current().route, "auto")

    def test_persistent_state_route_save_failure_rolls_back_memory(self):
        tmp = Path(tempfile.mkdtemp(prefix="usvisa-route-"))
        self.addCleanup(lambda: __import__("shutil").rmtree(tmp, ignore_errors=True))
        st = PersistentState.load(tmp / "state.json", "inst")
        # 先成功写入一次
        st.set_route_state({"route": "interview", "verified": True, "observed_title_route": "interview",
                            "source": "calendar_first", "recorded_at": "t0"})
        with mock.patch.object(st, "save", side_effect=StateError("disk")):
            with self.assertRaises(StateError):
                st.set_route_state({"route": "waiver", "verified": True})
        self.assertEqual(st.data["route_state"]["route"], "interview")
        self.assertEqual(st.data["route_state"]["source"], "calendar_first")

    def test_route_current_sanitizes_invalid_persisted_values(self):
        state = FakeState({"route": "weird", "verified": True})
        t = self._tracker(state)
        cur = t.current()
        self.assertEqual(cur.route, "auto")
        self.assertFalse(cur.verified)
        snap = t.snapshot()
        self.assertEqual(set(snap.keys()), {"route", "verified", "observed_title_route", "source", "recorded_at"})
        # 非法 route 的未核实记录生成 generic 时被写回 auto
        self.assertEqual(t.observe({"kind": "calendar", "route": ""}), "")
        self.assertEqual(state.data["route_state"]["route"], "auto")


if __name__ == "__main__":
    unittest.main()
