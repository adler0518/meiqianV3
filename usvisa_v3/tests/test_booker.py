"""booker：命中提交、只读核对、成功收尾、改签与恢复判定离线测试。"""
from __future__ import annotations

import copy
import tempfile
import unittest
from datetime import datetime
from types import SimpleNamespace
from unittest import mock

from usvisa_v3 import gates
from usvisa_v3.booker import (
    BookResult, Booker, PRE_CLICK_SAFE_KINDS, RecoveryOutcome, _fields_match,
    _route_verdict, progress_key, recover_decide,
)
from usvisa_v3.browser import PageActionError, PageNetworkError
from usvisa_v3.egress import BreakerError
from usvisa_v3.filter import Hit, make_rule
from usvisa_v3.releases import CHINA
from usvisa_v3.reschedule import RescheduleOutcome, VerifyResult
from usvisa_v3.tests.fakes import (
    FakeActionHandle, FakeAlertSink, FakeMonotonic, FakePage, FakeRescheduleAdapter,
    FakeServerClock, make_config,
)

DATE = "2027-01-12"
TIME = "08:45"
REF = "ABCDE-12345"
POST = "上海"


def make_conf(**overrides):
    base = {
        "kind": "confirmation", "post": POST, "date": DATE, "time_slot": TIME,
        "reference": REF, "members": ["TEST USER"], "route": "interview",
    }
    base.update(overrides)
    return base


def make_cal(**overrides):
    base = {
        "kind": "calendar", "post": POST, "selected_day": DATE,
        "selected_times": [TIME], "submit": True, "date_only": False,
    }
    base.update(overrides)
    return base


def make_intent(**overrides):
    base = {
        "id": "intent1", "action": "book", "post": POST, "members": ["TEST USER"],
        "date": DATE, "time_slot": TIME, "created_at": "2027-01-01T08:00:00+08:00",
        "criteria_fingerprint": "fp", "run_id": "run-1",
    }
    base.update(overrides)
    return base


class ScriptPage(FakePage):
    def __init__(self, *, events=None, **kwargs):
        super().__init__(**kwargs)
        self.events = events if events is not None else []
        self.inspect_handler = None

    def _pop_callable(self, queue):
        if not queue:
            return None
        item = queue.pop(0)
        if isinstance(item, BaseException):
            raise item
        if callable(item):
            return item()
        return item

    def inspect_calendar(self, action, rule=None, pick=None, timeout=5.0):
        self._record("inspect_calendar", action, rule, pick, timeout=timeout)
        self.actions.append({"name": "inspect_calendar", "action": action, "pick": pick})
        if self.calendar_results:
            return self._pop_callable(self.calendar_results)
        if self.inspect_handler is not None:
            return self.inspect_handler(action, rule, pick)
        return None

    def begin_action(self, action, rule=None, pick=None, reloading=False, timeout=5.0):
        self.events.append(f"begin_action:{action}")
        return super().begin_action(action, rule, pick, reloading=reloading, timeout=timeout)


class MemState:
    def __init__(self, data=None, *, events=None, fail=None, clear_result=True):
        self.data = copy.deepcopy(data or {})
        self.data.setdefault("pending_intent", None)
        self.data.setdefault("official_booking", None)
        self.data.setdefault("reschedule", None)
        self.data.setdefault("history", [])
        self.events = events if events is not None else []
        self.calls = []
        self.fail = set(fail or ())
        self.clear_result = clear_result

    def copy(self):
        return copy.deepcopy(self.data)

    def set_pending_intent(self, intent):
        self.calls.append(("set_pending_intent", intent))
        self.events.append("set_pending_intent")
        if "set_pending_intent" in self.fail:
            raise OSError("disk full")
        self.data["pending_intent"] = copy.deepcopy(intent)
        self.data["history"].append({"kind": "intent_created"})

    def clear_pending_intent(self, intent_id=None):
        self.calls.append(("clear_pending_intent", intent_id))
        self.events.append("clear_pending_intent")
        if "clear_pending_intent" in self.fail:
            raise OSError("disk")
        if not self.clear_result:
            return False
        cur = self.data.get("pending_intent")
        if cur is not None and intent_id is not None and cur.get("id") != intent_id:
            return False
        self.data["pending_intent"] = None
        self.data["history"].append({"kind": "intent_cleared"})
        return True

    def mark_done(self, official_booking, *, reschedule_new=None):
        self.calls.append(("mark_done", official_booking, reschedule_new))
        self.events.append("mark_done")
        if "mark_done" in self.fail:
            raise OSError("state write failed")
        self.data["phase"] = "done"
        self.data["official_booking"] = copy.deepcopy(official_booking)
        self.data["pending_intent"] = None
        self.data["done_at"] = "2027-01-01T08:10:00+08:00"
        if reschedule_new is not None:
            res = self.data.get("reschedule") or {}
            res["current_appointment"] = copy.deepcopy(reschedule_new)
            res["reschedules_remaining"] = max(0, int(res.get("reschedules_remaining", 1)) - 1)
            self.data["reschedule"] = res
        self.data["history"].append({"kind": "reschedule_success" if reschedule_new else "done"})


class FakeEvidence:
    def __init__(self, *, events=None, fail=None):
        self.events = events if events is not None else []
        self.fail = set(fail or ())
        self.writes = []
        self.dir = SimpleNamespace(name="20270101-080000")

    def _record(self, name, payload=None):
        self.events.append(name)
        self.writes.append((name, payload))

    def write_screenshot(self, name, data):
        if "screenshot" in self.fail:
            raise OSError("shot")
        self._record("write_screenshot", name)

    def write_confirmation_json(self, data):
        if "json" in self.fail:
            raise OSError("json")
        self._record("write_confirmation_json", data)

    def write_confirmation_text(self, text):
        self._record("write_confirmation_text", text)

    def copy_state(self, data):
        if "copy_state" in self.fail:
            raise OSError("copy")
        self._record("copy_state", data)


class FakeStatus:
    def __init__(self):
        self.states = []
        self.updates = []

    def set_state(self, state, **fields):
        self.states.append((state, fields))

    def update(self, **fields):
        self.updates.append(fields)


class FakeGuard:
    def __init__(self, exc=None):
        self.exc = exc
        self.calls = []

    def require_safe(self, mono):
        self.calls.append(mono)
        if self.exc is not None:
            raise self.exc


class LoggingAdapter(FakeRescheduleAdapter):
    def __init__(self, events, **kwargs):
        super().__init__(**kwargs)
        self.events = events

    def open_entry(self, page):
        self.events.append("open_entry")
        return super().open_entry(page)

    def verify_current(self, *args, **kwargs):
        self.events.append("verify_current")
        return super().verify_current(*args, **kwargs)

    def submit_intent(self, page, intent, hit):
        self.events.append("submit_intent")
        return super().submit_intent(page, intent, hit)

    def read_old_reference_state(self, page, old_ref):
        self.events.append("read_old_reference_state")
        return super().read_old_reference_state(page, old_ref)


def make_ready_obs():
    return gates.Result("ready", "", False, "applicant_details")


class BookerTestBase(unittest.TestCase):
    probes = None

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cfg, _, _ = make_config(self.tmp.name, probes=self.probes)
        self.route_state = {"route": "interview", "verified": True}
        self.rule = make_rule(self.cfg, self.route_state)

    def build(self, *, page=None, state=None, events=None, adapter=None, guard=None,
              evidence=None, status=None, alerts=None, mono=None, sleep=None,
              tick_cb=None, observe_fn=None, reschedule_enabled=None, cfg=None):
        events = events if events is not None else []
        page = page if page is not None else ScriptPage(events=events)
        state = state if state is not None else MemState(
            {"route_state": dict(self.route_state)}, events=events)
        self.mono = mono if mono is not None else FakeMonotonic(1000.0)
        self.mono_inst = self.mono
        self.sleeps = []

        def _sleep(seconds):
            self.sleeps.append(float(seconds))
            self.mono.advance(max(0.05, float(seconds)))

        self.evidence = evidence if evidence is not None else FakeEvidence(events=events)
        self.status = status if status is not None else FakeStatus()
        self.alerts = alerts if alerts is not None else FakeAlertSink()
        self.clock = FakeServerClock(datetime(2027, 1, 1, 8, 0, tzinfo=CHINA))
        self.page = page
        self.state = state
        self.events = events
        return Booker(
            cfg or self.cfg, state, self.clock, page, run_id="run-1",
            evidence=self.evidence, alerts=self.alerts, status=self.status,
            adapter=adapter, guard=guard, mono=self.mono,
            sleep=sleep or _sleep, event_fn=lambda k, d: events.append(f"event:{k}"),
            observe_fn=observe_fn, now_iso_fn=lambda: "2027-01-01T08:00:00+08:00",
            reschedule_enabled=reschedule_enabled, tick_cb=tick_cb,
        )

    def hit(self, date=DATE, time_slot=TIME, post=POST):
        return Hit(post, date, time_slot)


class CompareConfirmationTests(BookerTestBase):
    def test_confirmation_rules(self):
        page = ScriptPage()
        b = self.build(page=page)
        intent = make_intent()
        self.assertEqual(b.compare_confirmation(None, intent, self.rule),
                         ("unverified", "not_confirmation"))
        self.assertEqual(b.compare_confirmation({"kind": "calendar"}, intent, self.rule),
                         ("unverified", "not_confirmation"))
        conf = make_conf()
        self.assertEqual(b.compare_confirmation(conf, intent, self.rule), ("confirmed", ""))
        # 缺 post
        self.assertEqual(b.compare_confirmation({**conf, "post": ""}, intent, self.rule),
                         ("unverified", "post_missing"))
        # 字段不匹配
        for field, value in (("post", "北京"), ("date", "2027-01-13"), ("time_slot", "09:30")):
            self.assertEqual(b.compare_confirmation({**conf, field: value}, intent, self.rule),
                             ("mismatch", field))
        # date_only 空时段一致，非空则 mismatch
        d_intent = make_intent(time_slot="")
        self.assertEqual(b.compare_confirmation({**conf, "time_slot": ""}, d_intent, self.rule),
                         ("confirmed", ""))
        self.assertEqual(b.compare_confirmation(conf, d_intent, self.rule),
                         ("mismatch", "time_slot"))
        # 成员
        self.assertEqual(b.compare_confirmation({**conf, "members": []}, intent, self.rule),
                         ("unverified", "members_missing"))
        self.assertEqual(b.compare_confirmation({**conf, "members": ["OTHER"]}, intent, self.rule),
                         ("mismatch", "members"))
        self.assertEqual(b.compare_confirmation({**conf, "members": ["  test   user "]}, intent, self.rule),
                         ("confirmed", ""))
        # 参考号
        self.assertEqual(b.compare_confirmation({**conf, "reference": ""}, intent, self.rule),
                         ("unverified", "reference_missing"))
        self.assertEqual(b.compare_confirmation({**conf, "reference": "bad ref"}, intent, self.rule),
                         ("mismatch", "reference"))
        # 路线：未核实
        self.state.data["route_state"] = {"route": "auto", "verified": False}
        self.assertEqual(b.compare_confirmation(conf, intent, self.rule),
                         ("unverified", "route_unverified"))
        self.state.data["route_state"] = {"route": "waiver", "verified": True}
        self.assertEqual(b.compare_confirmation(conf, intent, self.rule),
                         ("mismatch", "route"))
        # 空/auto/missing 路线不能成功
        self.state.data["route_state"] = {"route": "interview", "verified": True}
        for value in ("", "auto", "weird"):
            self.assertEqual(b.compare_confirmation({**conf, "route": value}, intent, self.rule),
                             ("unverified", "route_missing" if value in {"", "auto"} else "route_invalid"))
        self.assertEqual(b.compare_confirmation({**conf, "route": None}, intent, self.rule),
                         ("unverified", "route_missing"))
        # generic 确认回退只在 allow_generic_route 且 None + 规则校准一致
        generic_rule = make_rule(self.cfg, self.route_state)
        generic_rule.generic_confirmation_route = "interview"
        self.assertEqual(b.compare_confirmation({**conf, "route": None}, intent, generic_rule,
                                                allow_generic_route=True),
                         ("confirmed", "generic_route_calibrated"))
        self.assertEqual(b.compare_confirmation({**conf, "route": ""}, intent, generic_rule,
                                                allow_generic_route=True),
                         ("unverified", "route_missing"))
        generic_rule.generic_confirmation_route = "waiver"
        self.assertEqual(b.compare_confirmation({**conf, "route": None}, intent, generic_rule,
                                                allow_generic_route=True),
                         ("unverified", "route_missing"))


class HandleHitBookTests(BookerTestBase):
    def test_route_unverified_blocks_without_intent_or_click(self):
        events = []
        page = ScriptPage(events=events)
        state = MemState({"route_state": {"route": "auto", "verified": False}}, events=events)
        b = self.build(page=page, state=state, events=events)
        res = b.handle_hit(self.hit())
        self.assertEqual((res.action, res.reason), ("pause", "route_unverified"))
        self.assertEqual(self.alerts.events[-1][0], "route_unverified")
        self.assertIsNone(state.data["pending_intent"])
        self.assertFalse([c for c in page.calls if c[0] == "begin_action"])
        self.assertFalse(any(e.startswith("event:intent_created") for e in events))

    def test_happy_path_order_and_finalize(self):
        events = []
        page = ScriptPage(events=events)
        state = MemState({"route_state": dict(self.route_state)}, events=events)
        page.calendar_results = [
            make_cal(selected_day=None, selected_times=[], submit=False),
            make_cal(selected_day=DATE, selected_times=[], submit=False),
            make_cal(), make_cal(),
            make_conf(), make_conf(), make_conf(),
        ]
        page.begin_results = [
            {"kind": "clicked"},  # choose_day
            {"kind": "clicked"},  # choose_time
            {"kind": "clicked"},  # submit
        ]
        page.wait_results = []
        b = self.build(page=page, state=state, events=events)
        res = b.handle_hit(self.hit())
        self.assertEqual((res.action, res.reason), ("success", "success"))
        self.assertEqual(state.data["phase"], "done")
        self.assertIsNone(state.data["pending_intent"])
        official = state.data["official_booking"]
        self.assertEqual(official["action"], "book")
        self.assertEqual(official["reference"], REF)
        self.assertEqual(official["members"], ["TEST USER"])
        self.assertEqual(official["evidence_dir"], "runs/20270101-080000/")
        # 意图字段
        set_calls = [c for c in state.calls if c[0] == "set_pending_intent"]
        self.assertEqual(len(set_calls), 1)
        intent = set_calls[0][1]
        self.assertEqual(intent["action"], "book")
        self.assertEqual(intent["post"], POST)
        self.assertEqual(intent["members"], ["TEST USER"])
        self.assertEqual(intent["date"], DATE)
        self.assertEqual(intent["time_slot"], TIME)
        self.assertEqual(intent["run_id"], "run-1")
        self.assertEqual(len(intent["id"]), 32)
        self.assertIn("criteria_fingerprint", intent)
        # 动作恰一次且顺序：choose_day -> choose_time -> submit
        actions = [c[1][0] for c in page.calls if c[0] == "begin_action"]
        self.assertEqual(actions, ["choose_day", "choose_time", "submit"])
        self.assertLess(events.index("set_pending_intent"),
                        events.index("begin_action:submit"))
        # 证据与状态顺序
        self.assertLess(events.index("write_screenshot"), events.index("mark_done"))
        self.assertLess(events.index("write_confirmation_json"), events.index("mark_done"))
        self.assertLess(events.index("write_confirmation_text"), events.index("mark_done"))
        self.assertLess(events.index("mark_done"), events.index("copy_state"))
        # 状态更新 DONE 与提醒
        done = [s for s in self.status.states if s[0] == "DONE"]
        self.assertEqual(len(done), 1)
        self.assertEqual(done[0][1]["highlight"]["kind"], "success")
        self.assertEqual(self.alerts.events[0][0], "hit")
        self.assertEqual(self.alerts.events[-1][0], "success")
        self.assertEqual(self.alerts.events[-1][1], "critical")
        self.assertIn(REF, self.alerts.events[-1][2])
        inspect_rule = [c[1][1] for c in page.calls if c[0] == "inspect_calendar"
                        and c[1][0] == "inspect"][-1]
        self.assertEqual(inspect_rule.highlight["kind"], "success")

    def test_already_selected_skips_choose_actions(self):
        events = []
        page = ScriptPage(events=events)
        page.calendar_results = [make_cal(), make_cal(), make_conf(), make_conf(), make_conf()]
        page.begin_results = [{"kind": "clicked"}]
        b = self.build(page=page, events=events)
        res = b.handle_hit(self.hit())
        self.assertEqual(res.action, "success")
        actions = [c[1][0] for c in page.calls if c[0] == "begin_action"]
        self.assertEqual(actions, ["submit"])

    def test_finish_budget_before_intent_abandons(self):
        events = []
        page = ScriptPage(events=events)
        # 一直未选中：每次 inspect 返回未选日期，sleep 推进 mono 直至预算耗尽
        page.calendar_results = [
            make_cal(selected_day=None, selected_times=[], submit=False),
            lambda: (make_cal(selected_day=None, selected_times=[], submit=False)),
        ]
        # 持续返回未选中样本
        page.calendar_results = []
        def cal():
            return make_cal(selected_day=None, selected_times=[], submit=False)
        page.inspect_handler = lambda action, rule, pick: cal()
        page.begin_results = [{"kind": "clicked"}] * 10
        b = self.build(page=page, events=events)
        res = b.handle_hit(self.hit())
        self.assertEqual((res.action, res.reason), ("watch", "hit_abandoned"))
        self.assertEqual(res.detail, "select_timeout")
        self.assertIsNone(self.state.data["pending_intent"])
        self.assertIn(None, [u.get("highlight") for u in self.status.updates])
        self.assertGreaterEqual(self.mono.value, 1001.9)
        self.assertFalse([c for c in page.calls if c[0] == "begin_action" and c[1][0] == "submit"])
        # 仅 choose_day 一次，不会重复选择日期
        choose = [c for c in page.calls if c[0] == "begin_action"]
        self.assertEqual(len(choose), 1)

    def test_intent_write_failure_blocks_click(self):
        events = []
        page = ScriptPage(events=events)
        page.calendar_results = [make_cal(), make_cal()]
        state = MemState({"route_state": dict(self.route_state)}, events=events,
                         fail={"set_pending_intent"})
        b = self.build(page=page, state=state, events=events)
        res = b.handle_hit(self.hit())
        self.assertEqual((res.action, res.reason), ("pause", "state_write_failed"))
        self.assertFalse([c for c in page.calls if c[0] == "begin_action"])
        self.assertIn(None, [u.get("highlight") for u in self.status.updates])
        self.assertTrue(self.status.updates)

    def test_clicked_enters_verify_and_finalizes(self):
        events = []
        page = ScriptPage(events=events)
        page.calendar_results = [make_cal(), make_cal(), make_conf(), make_conf(), make_conf()]
        page.begin_results = [{"kind": "clicked"}]
        b = self.build(page=page, events=events)
        res = b.handle_hit(self.hit())
        self.assertEqual(res.action, "success")
        verify = [s for s in self.status.states if s[0] == "VERIFYING"]
        self.assertEqual(len(verify), 1)
        self.assertTrue(verify[0][1]["intent_pending"])
        self.assertTrue([c for c in page.calls if c[0] == "inspect_calendar"
                         and c[1][0] == "inspect"])

    def test_submit_exception_or_unknown_enters_verify_and_never_resubmits(self):
        for begin_error in (PageActionError("submit", "boom"), PageNetworkError("timeout", "x"),
                            RuntimeError("weird"), None):
            for result in (None, {"kind": "totally_new_kind"}):
                if begin_error is None and result is None:
                    pass
                events = []
                page = ScriptPage(events=events)
                page.calendar_results = [make_cal(), make_cal(), make_conf(), make_conf(), make_conf()]
                page.begin_results = [begin_error] if begin_error is not None else [result]
                b = self.build(page=page, events=events)
                res = b.handle_hit(self.hit())
                self.assertEqual(res.action, "success", (begin_error, result))
                submit_calls = [c for c in page.calls if c[0] == "begin_action"
                                and c[1][0] == "submit"]
                self.assertEqual(len(submit_calls), 1, (begin_error, result))
                self.assertFalse([c for c in page.calls if c[0] == "begin_action"
                                  and c[1][0] in {"choose_day", "choose_time"}])

    def test_preclick_safe_clears_intent_and_dispatches(self):
        for kind in ("changed", "empty", "choose_post", "loading"):
            events = []
            page = ScriptPage(events=events)
            page.calendar_results = [make_cal(), make_cal()]
            page.begin_results = [{"kind": kind}]
            b = self.build(page=page, events=events)
            res = b.handle_hit(self.hit())
            self.assertEqual((res.action, res.reason), ("watch", f"preclick_{kind}"), kind)
            self.assertIsNone(self.state.data["pending_intent"])
            self.assertIn(None, [u.get("highlight") for u in self.status.updates])
            self.assertFalse([s for s in self.status.states if s[0] == "VERIFYING"])
        for kind in ("wrong_group", "post_missing", "route_mismatch", "route_unverified",
                     "payment_gate", "site_blocked", "site_rate_limited",
                     "site_network_error", "site_unavailable"):
            events = []
            page = ScriptPage(events=events)
            page.calendar_results = [make_cal(), make_cal()]
            page.begin_results = [{"kind": kind}]
            b = self.build(page=page, events=events)
            res = b.handle_hit(self.hit())
            self.assertEqual((res.action, res.reason), ("pause", kind), kind)
            self.assertIsNone(self.state.data["pending_intent"])
        events = []
        page = ScriptPage(events=events)
        page.calendar_results = [make_cal(), make_cal()]
        page.begin_results = [{"kind": "site_challenge"}]
        b = self.build(page=page, events=events)
        res = b.handle_hit(self.hit())
        self.assertEqual((res.action, res.reason), ("manual", "site_challenge"))

    def test_preclick_clear_failures_pause(self):
        for clear_result, fail in ((False, set()), (True, {"clear_pending_intent"})):
            events = []
            page = ScriptPage(events=events)
            page.calendar_results = [make_cal(), make_cal()]
            page.begin_results = [{"kind": "changed"}]
            state = MemState({"route_state": dict(self.route_state)}, events=events,
                             fail=fail, clear_result=clear_result)
            b = self.build(page=page, state=state, events=events)
            res = b.handle_hit(self.hit())
            self.assertEqual((res.action, res.reason), ("pause", "state_write_failed"))
            self.assertIsNotNone(state.data["pending_intent"])

    def test_preclick_access_dispatches_via_gate(self):
        cases = [
            (gates.Result("challenge", ""), ("manual", "challenge")),
            (gates.Result("blocked", "blocked"), ("pause", "blocked")),
            (gates.Result("network_error", "net"), ("pause", "network_error")),
            (gates.Result("site_error", "site"), ("pause", "site_error")),
            (gates.Result("ready", "", False, "sign_in"), ("login", "access_login")),
            (gates.Result("ready", "", False, "signed_out"), ("login", "access_login")),
            (gates.Result("ready", "", False, "login_landing"), ("login", "access_login")),
            (gates.Result("ready", "", False, "applicant_details"),
             ("pause", "page_changed_before_submit")),
        ]
        for obs, expected in cases:
            events = []
            page = ScriptPage(events=events)
            page.calendar_results = [make_cal(), make_cal()]
            page.begin_results = [{"kind": "access"}]
            b = self.build(page=page, events=events)
            with mock.patch("usvisa_v3.booker.gates.classify_current", return_value=obs):
                res = b.handle_hit(self.hit())
            self.assertEqual((res.action, res.reason), expected, obs)
            self.assertIsNone(self.state.data["pending_intent"])
        # 分类异常
        events = []
        page = ScriptPage(events=events)
        page.calendar_results = [make_cal(), make_cal()]
        page.begin_results = [{"kind": "access"}]
        b = self.build(page=page, events=events)
        with mock.patch("usvisa_v3.booker.gates.classify_current", side_effect=RuntimeError("x")):
            res = b.handle_hit(self.hit())
        self.assertEqual((res.action, res.reason), ("pause", "page_changed_before_submit"))
        # BreakerError -> egress pause
        events = []
        page = ScriptPage(events=events)
        page.calendar_results = [make_cal(), make_cal()]
        page.begin_results = [{"kind": "access"}]
        b = self.build(page=page, events=events)
        with mock.patch("usvisa_v3.booker.gates.classify_current",
                        side_effect=BreakerError("relay_down")):
            res = b.handle_hit(self.hit())
        self.assertEqual((res.action, res.reason), ("pause", "egress_relay_down"))


class SelectFlowTests(BookerTestBase):
    def test_date_only_requires_two_consecutive_confirmations(self):
        events = []
        page = ScriptPage(events=events)
        ready = make_cal(selected_times=[], submit=True, date_only=True)
        page.calendar_results = [
            make_cal(selected_day=None, selected_times=[], submit=False, date_only=True),
            ready, ready, ready,
        ]
        page.begin_results = [{"kind": "clicked"}]
        b = self.build(page=page, events=events)
        ok, detail, sample = b._select_flow(self.hit(time_slot=""), self.rule,
                                            self.mono.value + 10.0)
        self.assertTrue(ok, detail)
        self.assertEqual((sample["selected_day"], sample["date_only"]), (DATE, True))
        self.assertEqual([c[1][0] for c in page.calls if c[0] == "begin_action"], ["choose_day"])

    def test_date_only_unconfirmed_and_non_submit(self):
        events = []
        page = ScriptPage(events=events)
        ready = make_cal(selected_times=[], submit=True, date_only=True)
        page.calendar_results = [
            make_cal(selected_day=None, selected_times=[], submit=False, date_only=True),
            ready, ready, {**ready, "selected_day": "2027-01-13"},
        ]
        page.begin_results = [{"kind": "clicked"}]
        b = self.build(page=page, events=events)
        ok, detail, _ = b._select_flow(self.hit(time_slot=""), self.rule, self.mono.value + 10.0)
        self.assertFalse(ok)
        self.assertEqual(detail, "date_only_unconfirmed")
        # date_only 但 submit False -> selection_unconfirmed
        events = []
        page = ScriptPage(events=events)
        page.calendar_results = [ready, {**ready, "submit": False}]
        b = self.build(page=page, events=events)
        ok, detail, _ = b._select_flow(self.hit(time_slot=""), self.rule, self.mono.value + 10.0)
        self.assertEqual((ok, detail), (False, "selection_unconfirmed"))

    def test_choose_day_time_errors_and_watch_kinds(self):
        for begin_result, expect in (
                ({"kind": "changed"}, "choose_day_changed"),
                (PageActionError("choose_day", "x"), "choose_day_failed"),
                (PageNetworkError("x", "y"), "choose_day_failed"),
                (RuntimeError("x"), "choose_day_failed")):
            events = []
            page = ScriptPage(events=events)
            page.calendar_results = [make_cal(selected_day=None, selected_times=[], submit=False)]
            page.begin_results = [begin_result]
            b = self.build(page=page, events=events)
            ok, detail, _ = b._select_flow(self.hit(), self.rule, self.mono.value + 10.0)
            self.assertEqual((ok, detail), (False, expect), begin_result)
        for begin_result, expect in (
                ({"kind": "changed"}, "choose_time_changed"),
                (PageActionError("choose_time", "x"), "choose_time_failed"),
                (RuntimeError("x"), "choose_time_failed")):
            events = []
            page = ScriptPage(events=events)
            page.calendar_results = [make_cal(selected_times=[])]
            page.begin_results = [begin_result]
            b = self.build(page=page, events=events)
            ok, detail, _ = b._select_flow(self.hit(), self.rule, self.mono.value + 10.0)
            self.assertEqual((ok, detail), (False, expect), begin_result)

    def test_not_calendar_and_choose_time_wait_timeout(self):
        events = []
        page = ScriptPage(events=events)
        page.calendar_results = [{"kind": "blocked"}]
        b = self.build(page=page, events=events)
        ok, detail, _ = b._select_flow(self.hit(), self.rule, self.mono.value + 10.0)
        self.assertEqual((ok, detail), (False, "not_calendar"))
        # 选时段后一直未就绪 -> select_timeout（sleep 推进至预算）
        events = []
        page = ScriptPage(events=events)
        page.calendar_results = [make_cal(selected_times=[])]
        page.inspect_handler = lambda a, r, p: make_cal(selected_times=[])
        page.begin_results = [{"kind": "clicked"}]
        b = self.build(page=page, events=events)
        ok, detail, _ = b._select_flow(self.hit(), self.rule, self.mono.value + 1.0)
        self.assertEqual((ok, detail), (False, "select_timeout"))
        self.assertTrue(any(c[0] == "begin_action" and c[1][0] == "choose_time"
                            for c in page.calls))

    def test_page_changed_during_wait(self):
        events = []
        page = ScriptPage(events=events)
        page.calendar_results = [make_cal(selected_times=[]), {"kind": "access"}]
        page.begin_results = [{"kind": "clicked"}]
        b = self.build(page=page, events=events)
        ok, detail, _ = b._select_flow(self.hit(), self.rule, self.mono.value + 10.0)
        self.assertEqual((ok, detail), (False, "page_changed"))

    def test_choose_flow_handles_breaker(self):
        events = []
        page = ScriptPage(events=events)
        page.calendar_results = [make_cal(selected_day=None, selected_times=[], submit=False)]
        page.begin_results = [BreakerError("relay")]
        b = self.build(page=page, events=events)
        with self.assertRaises(BreakerError):
            b._select_flow(self.hit(), self.rule, self.mono.value + 10.0)


class RescheduleHandleHitTests(BookerTestBase):
    def _state_resched(self, events, **extra):
        appt = {"post": POST, "date": "2027-02-01", "time_slot": "09:30",
                "reference": "OLD-REF-001", "members": ["TEST USER"]}
        data = {
            "route_state": dict(self.route_state),
            "reschedule": {"current_appointment": appt, "reschedules_remaining": 2,
                           "bootstrap_from_config_at": "2026-01-01T00:00:00+08:00"},
        }
        data.update(extra)
        return MemState(data, events=events)

    def _booker(self, page, state, adapter, events):
        return self.build(page=page, state=state, adapter=adapter, events=events,
                          reschedule_enabled=True)

    def test_reschedule_happy_path(self):
        events = []
        page = ScriptPage(events=events)
        state = self._state_resched(events)
        adapter = LoggingAdapter(events, verify_result=VerifyResult(True, False),
                                 submit_result={"kind": "clicked"}, old_state="gone")
        def cal():
            if any(c[0] == "submit_intent" for c in adapter.calls):
                return make_conf()
            return make_cal()
        page.inspect_handler = lambda action, rule, pick: cal()
        b = self._booker(page, state, adapter, events)
        res = b.handle_hit(self.hit())
        self.assertEqual(res.action, "success")
        self.assertEqual(state.data["phase"], "done")
        official = state.data["official_booking"]
        self.assertEqual(official["action"], "reschedule")
        self.assertEqual(state.data["reschedule"]["reschedules_remaining"], 1)
        self.assertEqual(state.data["reschedule"]["current_appointment"]["reference"], REF)
        self.assertEqual(state.data["reschedule"]["current_appointment"]["date"], DATE)
        set_calls = [c for c in state.calls if c[0] == "set_pending_intent"]
        self.assertEqual(len(set_calls), 1)
        intent = set_calls[0][1]
        self.assertEqual(intent["action"], "reschedule")
        self.assertEqual(intent["previous_reference"], "OLD-REF-001")
        self.assertEqual(intent["members"], ["TEST USER"])
        # 改签提交只走适配器，不走 page.begin_action("submit")
        self.assertFalse([c for c in page.calls if c[0] == "begin_action" and c[1][0] == "submit"])
        submits = [c for c in adapter.calls if c[0] == "submit_intent"]
        self.assertEqual(len(submits), 1)
        self.assertEqual(submits[0][2]["action"], "reschedule")
        self.assertIsInstance(submits[0][3], Hit)
        self.assertEqual([c[0] for c in adapter.calls].count("open_entry"), 1)
        self.assertEqual([c[0] for c in adapter.calls].count("verify_current"), 1)
        self.assertLess(events.index("open_entry"), events.index("set_pending_intent"))
        self.assertLess(events.index("verify_current"), events.index("set_pending_intent"))
        self.assertLess(events.index("set_pending_intent"), events.index("submit_intent"))
        self.assertLess(events.index("submit_intent"), events.index("read_old_reference_state"))

    def test_reschedule_current_missing_or_open_entry_errors(self):
        # current_appointment 缺失
        events = []
        page = ScriptPage(events=events)
        state = MemState({"route_state": dict(self.route_state),
                          "reschedule": {"current_appointment": None, "reschedules_remaining": 1}},
                         events=events)
        adapter = LoggingAdapter(events)
        b = self._booker(page, state, adapter, events)
        res = b.handle_hit(self.hit())
        self.assertEqual((res.action, res.reason), ("pause", "reschedule_current_unclear"))
        self.assertFalse(adapter.calls)
        # open_entry 异常
        for exc, expect in ((RuntimeError("boom"), "reschedule_adapter_error"),
                            (BreakerError("relay_down"), "egress_relay_down"),
                            (BreakerError("system_sleep"), "system_sleep")):
            events = []
            page = ScriptPage(events=events)
            state = self._state_resched(events)
            adapter = LoggingAdapter(events, open_error=exc)
            b = self._booker(page, state, adapter, events)
            res = b.handle_hit(self.hit())
            self.assertEqual((res.action, res.reason), ("pause", expect), exc)
            self.assertIsNone(state.data["pending_intent"])
            self.assertFalse([c for c in page.calls if c[0] == "begin_action"])

    def test_reschedule_verify_current_failures(self):
        for verify_result in (VerifyResult(False, False), VerifyResult(None, False)):
            events = []
            page = ScriptPage(events=events)
            state = self._state_resched(events)
            adapter = LoggingAdapter(events, verify_result=verify_result)
            page.inspect_handler = lambda a, r, p: make_cal()
            b = self._booker(page, state, adapter, events)
            res = b.handle_hit(self.hit())
            self.assertEqual((res.action, res.reason), ("pause", "reschedule_current_changed"))
            self.assertIsNone(state.data["pending_intent"])
            self.assertFalse([c for c in page.calls if c[0] == "begin_action"])
        for exc, expect in ((RuntimeError("x"), "reschedule_current_changed"),
                            (BreakerError("relay_x"), "egress_relay_x")):
            events = []
            page = ScriptPage(events=events)
            state = self._state_resched(events)
            adapter = LoggingAdapter(events, error=exc)
            page.inspect_handler = lambda a, r, p: make_cal()
            b = self._booker(page, state, adapter, events)
            res = b.handle_hit(self.hit())
            self.assertEqual((res.action, res.reason), ("pause", expect))
            self.assertIsNone(state.data["pending_intent"])

    def test_reschedule_navigated_reselects_and_reopens(self):
        events = []
        page = ScriptPage(events=events)
        state = self._state_resched(events)
        adapter = LoggingAdapter(events, verify_result=VerifyResult(True, True),
                                 submit_result={"kind": "clicked"}, old_state="gone")
        def cal():
            if any(c[0] == "submit_intent" for c in adapter.calls):
                return make_conf()
            return make_cal()
        page.inspect_handler = lambda a, r, p: cal()
        b = self._booker(page, state, adapter, events)
        res = b.handle_hit(self.hit())
        self.assertEqual(res.action, "success")
        self.assertEqual([c[0] for c in adapter.calls].count("open_entry"), 2)
        # 重选后连续两次确认（除 select_flow 的 2 次外多 2 次 inspect）
        ready_inspects = [c for c in page.calls if c[0] == "inspect_calendar"
                          and c[1][0] == "inspect"]
        self.assertGreaterEqual(len(ready_inspects), 6)

    def test_reschedule_selection_lost_triggers_reselect_then_unconfirmed(self):
        # 选中态丢失 -> 重新 open_entry + 重选；第二次确认不一致 -> watch
        events = []
        page = ScriptPage(events=events)
        state = self._state_resched(events)
        adapter = LoggingAdapter(events, verify_result=VerifyResult(True, False))
        opens = {"n": 0}

        def cal():
            if opens["n"] < 2:
                return make_cal()
            return make_cal(selected_day=None, selected_times=[], submit=False)
        # 用 adapter.calls 统计 open_entry 次数，前 2 次给 ready；但 verify 前现在态需先 ready：
        # 第 1 次 open 后选日期(2 次 inspect) -> now_sample(第3次) 需要未选中才触发重选
        seq = []

        def cal_seq():
            seq.append(1)
            if len(seq) <= 2:
                return make_cal()  # select_flow 初始+final
            if len(seq) == 3:
                return make_cal(selected_times=[])  # 选中态丢失
            if len(seq) <= 5:
                return make_cal()  # 第二次 select_flow 初始+final
            return make_cal(selected_times=[])  # confirm1/2 不满足
        page.inspect_handler = lambda a, r, p: cal_seq()
        b = self._booker(page, state, adapter, events)
        res = b.handle_hit(self.hit())
        self.assertEqual((res.action, res.reason), ("watch", "hit_abandoned"))
        self.assertEqual(res.detail, "reselect_unconfirmed")
        self.assertEqual([c[0] for c in adapter.calls].count("open_entry"), 2)
        self.assertIsNone(state.data["pending_intent"])
        self.assertIn(None, [u.get("highlight") for u in self.status.updates])

    def test_reschedule_selection_lost_reselect_success(self):
        events = []
        page = ScriptPage(events=events)
        state = self._state_resched(events)
        adapter = LoggingAdapter(events, verify_result=VerifyResult(True, False),
                                 submit_result={"kind": "clicked"}, old_state="gone")
        seq = []

        def cal_seq():
            seq.append(1)
            if any(c[0] == "submit_intent" for c in adapter.calls):
                return make_conf()
            if len(seq) == 3:
                return make_cal(selected_times=[])  # now_sample 选中态丢失
            return make_cal()
        page.inspect_handler = lambda a, r, p: cal_seq()
        b = self._booker(page, state, adapter, events)
        res = b.handle_hit(self.hit())
        self.assertEqual(res.action, "success")
        self.assertEqual([c[0] for c in adapter.calls].count("open_entry"), 2)

    def test_reschedule_second_open_fails_or_budget_expires(self):
        events = []
        page = ScriptPage(events=events)
        state = self._state_resched(events)
        adapter = LoggingAdapter(events, verify_result=VerifyResult(True, True))
        # 第二次 open_entry 抛错：用自定义 adapter
        class Adapter2(LoggingAdapter):
            def open_entry(self, page):
                self.events.append("open_entry")
                self.calls.append(("open_entry", page))
                if [c[0] for c in self.calls].count("open_entry") == 2:
                    raise RuntimeError("second")
        adapter2 = Adapter2(events, verify_result=VerifyResult(True, True))
        page.inspect_handler = lambda a, r, p: make_cal()
        b = self._booker(page, state, adapter2, events)
        res = b.handle_hit(self.hit())
        self.assertEqual((res.action, res.reason), ("pause", "reschedule_adapter_error"))
        # 提交前达到 10 秒预算
        events = []
        page = ScriptPage(events=events)
        state = self._state_resched(events)
        adapter = LoggingAdapter(events, verify_result=VerifyResult(True, False))
        calls = {"n": 0}
        def cal():
            calls["n"] += 1
            if calls["n"] == 2:
                self.mono.advance(11.0)  # 第二次 inspect 后越过 finish_deadline
            return make_cal()
        page.inspect_handler = lambda a, r, p: cal()
        b = self._booker(page, state, adapter, events)
        res = b.handle_hit(self.hit())
        self.assertEqual((res.action, res.reason), ("watch", "hit_abandoned"))
        self.assertEqual(res.detail, "finish_budget")
        self.assertIsNone(state.data["pending_intent"])

    def test_reschedule_submit_preclick_clears_and_watch(self):
        events = []
        page = ScriptPage(events=events)
        state = self._state_resched(events)
        adapter = LoggingAdapter(events, submit_result={"kind": "changed"})
        page.inspect_handler = lambda a, r, p: make_cal()
        b = self._booker(page, state, adapter, events)
        res = b.handle_hit(self.hit())
        self.assertEqual((res.action, res.reason), ("watch", "preclick_changed"))
        self.assertIsNone(state.data["pending_intent"])
        self.assertIn(None, [u.get("highlight") for u in self.status.updates])
        self.assertEqual(len([c for c in adapter.calls if c[0] == "submit_intent"]), 1)
        self.assertFalse([c for c in page.calls if c[0] == "begin_action" and c[1][0] == "submit"])

    def test_reschedule_submit_none_or_exception_enters_verify(self):
        for raise_submit in (False, True):
            events = []
            page = ScriptPage(events=events)
            state = self._state_resched(events)
            if raise_submit:
                class A(LoggingAdapter):
                    def submit_intent(self, page, intent, hit):
                        self.events.append("submit_intent")
                        self.calls.append(("submit_intent", page, intent, hit))
                        raise RuntimeError("x")
                adapter = A(events, old_state="present")
            else:
                adapter = LoggingAdapter(events, submit_result=None, old_state="present")
            page.inspect_handler = lambda a, r, p: (
                make_conf() if any(c[0] == "submit_intent" for c in adapter.calls)
                else make_cal())
            b = self._booker(page, state, adapter, events)
            res = b.handle_hit(self.hit())
            self.assertEqual((res.action, res.reason), ("pause", "reschedule_old_still_present"),
                             raise_submit)
            self.assertIsNotNone(state.data["pending_intent"])
            self.assertFalse([s for s in self.status.states if s[0] == "DONE"])
            self.assertEqual(len([c for c in adapter.calls if c[0] == "submit_intent"]), 1)

    def test_reschedule_submit_breaker(self):
        events = []
        page = ScriptPage(events=events)
        state = self._state_resched(events)
        adapter = LoggingAdapter(events, error=BreakerError("system_sleep"))
        # error 会让 verify_current 抛错；需要仅 submit 抛
        class A(LoggingAdapter):
            def verify_current(self, *a, **k):
                self.events.append("verify_current")
                return VerifyResult(True, False)
            def submit_intent(self, page, intent, hit):
                self.events.append("submit_intent")
                raise BreakerError("relay_down")
        adapter = A(events)
        page.inspect_handler = lambda a, r, p: make_cal()
        b = self._booker(page, state, adapter, events)
        res = b.handle_hit(self.hit())
        self.assertEqual((res.action, res.reason), ("pause", "egress_relay_down"))
        self.assertIsNotNone(state.data["pending_intent"])




class VerifyFlowBookTests(BookerTestBase):
    def _setup_and_verify(self, calendar_items=None, handler=None, *, submit_mono=None,
                          state_data=None, guard=None, tick_cb=None, action="book",
                          intent=None, reschedule_enabled=None, adapter=None,
                          evidence=None, observe_fn=None):
        events = []
        page = ScriptPage(events=events)
        if handler is not None:
            page.inspect_handler = handler
        if calendar_items is not None:
            page.calendar_results = list(calendar_items)
        data = {"route_state": dict(self.route_state), "pending_intent": intent or make_intent()}
        if state_data:
            data.update(state_data)
        state = MemState(data, events=events)
        b = self.build(page=page, state=state, events=events, guard=guard, tick_cb=tick_cb,
                       evidence=evidence, observe_fn=observe_fn, adapter=adapter,
                       reschedule_enabled=reschedule_enabled)
        start = self.mono.value if submit_mono is None else submit_mono
        res = b._verify_flow(intent or make_intent(), self.rule, self.hit(), start, action=action)
        return b, page, state, res

    def test_timeout_submission_unclear_enter_recheck(self):
        b, page, state, res = self._setup_and_verify(handler=lambda a, r, p: None)
        self.assertEqual((res.action, res.reason, res.policy),
                         ("pause", "submission_unclear", "ENTER_RECHECK"))
        self.assertIsNotNone(state.data["pending_intent"])
        self.assertEqual(self.alerts.events[-1][0], "submission_unclear")
        # 只读：仅 inspect，无任何动作
        self.assertFalse([c for c in page.calls if c[0] == "begin_action"])
        self.assertTrue(self.mono.value > 1060.0)

    def test_confirmation_mismatch_unverified_structural(self):
        cases = [
            (make_conf(date="2027-01-13"), "confirmation_mismatch", "date"),
            (make_conf(post="北京"), "confirmation_mismatch", "post"),
            (make_conf(route="auto"), "unverified_confirmation", "route_missing"),
            ({"kind": "unverified_confirmation", "detail": "x"}, "unverified_confirmation", "x"),
            ({"kind": "route_unverified", "detail": "y"}, "unverified_confirmation", "y"),
            ({"kind": "route_mismatch", "detail": "rm"}, "route_mismatch", "rm"),
            ({"kind": "wrong_group", "detail": "wg"}, "wrong_group", "wg"),
            ({"kind": "post_missing", "detail": "pm"}, "post_missing", "pm"),
        ]
        for sample, expect_reason, expect_detail in cases:
            b, page, state, res = self._setup_and_verify(calendar_items=[sample])
            self.assertEqual((res.action, res.reason), ("pause", expect_reason), sample)
            self.assertEqual(res.detail, expect_detail)
            self.assertIsNotNone(state.data["pending_intent"])
            self.assertEqual(res.intent["id"], "intent1")

    def test_confirmation_match_finalizes(self):
        b, page, state, res = self._setup_and_verify(
            calendar_items=[make_conf(), make_conf(), make_conf()])
        self.assertEqual(res.action, "success")
        self.assertEqual(state.data["phase"], "done")

    def test_calendar_opens_confirmation_once_then_finalize(self):
        events = []
        page = ScriptPage(events=events)
        page.calendar_results = [make_cal(), make_conf()]
        page.begin_results = [{"kind": "clicked"}]
        page.wait_results = [{"kind": "confirmation", "sample": make_conf()}]
        state = MemState({"route_state": dict(self.route_state), "pending_intent": make_intent()},
                         events=events)
        # finalize recheck + highlight inspect
        page.inspect_handler = lambda a, r, p: make_conf()
        b = self.build(page=page, state=state, events=events)
        res = b._verify_flow(make_intent(), self.rule, self.hit(), self.mono.value)
        self.assertEqual(res.action, "success")
        opens = [c for c in page.calls if c[0] == "begin_action" and c[1][0] == "open_confirmation"]
        self.assertEqual(len(opens), 1)
        waits = [c for c in page.calls if c[0] == "wait_after_action"]
        self.assertEqual(len(waits), 1)
        self.assertEqual(waits[0][2]["deadline"], 20.0)

    def test_calendar_confirmation_single_click_then_timeout(self):
        events = []
        page = ScriptPage(events=events)
        calls = {"n": 0}
        page.inspect_handler = lambda a, r, p: make_cal()
        page.begin_results = [{"kind": "clicked"}]
        page.wait_results = [{"kind": "calendar"}]
        state = MemState({"route_state": dict(self.route_state), "pending_intent": make_intent()},
                         events=events)
        b = self.build(page=page, state=state, events=events)
        res = b._verify_flow(make_intent(), self.rule, self.hit(), self.mono.value)
        self.assertEqual((res.action, res.reason), ("pause", "submission_unclear"))
        opens = [c for c in page.calls if c[0] == "begin_action" and c[1][0] == "open_confirmation"]
        self.assertEqual(len(opens), 1)

    def test_open_confirmation_result_and_error_branches(self):
        # payment_gate
        events = []
        page = ScriptPage(events=events)
        page.calendar_results = [make_cal()]
        page.begin_results = [{"kind": "payment_gate"}]
        state = MemState({"route_state": dict(self.route_state), "pending_intent": make_intent()},
                         events=events)
        b = self.build(page=page, state=state, events=events)
        res = b._verify_flow(make_intent(), self.rule, self.hit(), self.mono.value)
        self.assertEqual((res.action, res.reason), ("pause", "payment_gate"))
        # begin_action PageActionError -> 保守视为已点击，不允许重复点击，直到超时
        events = []
        page = ScriptPage(events=events)
        page.inspect_handler = lambda a, r, p: make_cal()
        page.begin_results = [PageActionError("open_confirmation", "x")]
        state = MemState({"route_state": dict(self.route_state), "pending_intent": make_intent()},
                         events=events)
        b = self.build(page=page, state=state, events=events)
        res = b._verify_flow(make_intent(), self.rule, self.hit(), self.mono.value)
        self.assertEqual((res.action, res.reason), ("pause", "submission_unclear"))
        opens = [c for c in page.calls if c[0] == "begin_action" and c[1][0] == "open_confirmation"]
        self.assertEqual(len(opens), 1)
        # wait_after_action 安全验证
        events = []
        page = ScriptPage(events=events)
        page.calendar_results = [make_cal()]
        page.begin_results = [{"kind": "clicked"}]
        page.wait_results = [{"kind": "challenge"}]
        state = MemState({"route_state": dict(self.route_state), "pending_intent": make_intent()},
                         events=events)
        b = self.build(page=page, state=state, events=events)
        res = b._verify_flow(make_intent(), self.rule, self.hit(), self.mono.value)
        self.assertEqual((res.action, res.reason), ("manual", "challenge"))
        # wait 返回 blocked
        events = []
        page = ScriptPage(events=events)
        page.calendar_results = [make_cal()]
        page.begin_results = [{"kind": "clicked"}]
        page.wait_results = [{"kind": "blocked", "detail": "x"}]
        state = MemState({"route_state": dict(self.route_state), "pending_intent": make_intent()},
                         events=events)
        b = self.build(page=page, state=state, events=events)
        res = b._verify_flow(make_intent(), self.rule, self.hit(), self.mono.value)
        self.assertEqual((res.action, res.reason), ("pause", "blocked"))
        # begin_action PageNetworkError blocked
        events = []
        page = ScriptPage(events=events)
        page.calendar_results = [make_cal()]
        page.begin_results = [PageNetworkError("blocked", "blocked")]
        state = MemState({"route_state": dict(self.route_state), "pending_intent": make_intent()},
                         events=events)
        b = self.build(page=page, state=state, events=events)
        res = b._verify_flow(make_intent(), self.rule, self.hit(), self.mono.value)
        self.assertEqual((res.action, res.reason), ("pause", "blocked"))

    def test_verify_access_and_other_kinds(self):
        cases = [
            ({"kind": "challenge"}, ("manual", "challenge")),
            ({"kind": "site_challenge"}, ("manual", "challenge")),
            ({"kind": "blocked"}, ("pause", "blocked")),
            ({"kind": "site_blocked"}, ("pause", "site_blocked")),
            ({"kind": "site_rate_limited"}, ("pause", "site_rate_limited")),
            ({"kind": "site_network_error"}, ("pause", "site_network_error")),
            ({"kind": "site_unavailable"}, ("pause", "site_unavailable")),
            ({"kind": "network_error"}, ("pause", "network_error")),
        ]
        for sample, expected in cases:
            b, page, state, res = self._setup_and_verify(calendar_items=[sample])
            self.assertEqual((res.action, res.reason), expected, sample)
            self.assertIsNotNone(state.data["pending_intent"])
        # access -> gates 分类
        gate_cases = [
            (gates.Result("challenge", ""), ("manual", "challenge")),
            (gates.Result("blocked", "b"), ("pause", "blocked")),
            (gates.Result("network_error", "n"), ("pause", "network_error")),
            (gates.Result("site_error", "s"), ("pause", "site_error")),
            (gates.Result("ready", "", False, "sign_in"), ("pause", "login_required")),
            (gates.Result("ready", "", False, "signed_out"), ("pause", "login_required")),
        ]
        for obs, expected in gate_cases:
            events = []
            page = ScriptPage(events=events)
            page.calendar_results = [{"kind": "access"}]
            state = MemState({"route_state": dict(self.route_state), "pending_intent": make_intent()},
                             events=events)
            b = self.build(page=page, state=state, events=events)
            with mock.patch("usvisa_v3.booker.gates.classify_current", return_value=obs):
                res = b._verify_flow(make_intent(), self.rule, self.hit(), self.mono.value)
            self.assertEqual((res.action, res.reason), expected, obs)
        # access 分类通过后 > 打开确认入口
        events = []
        page = ScriptPage(events=events)
        page.calendar_results = [{"kind": "access"}]
        page.begin_results = [{"kind": "clicked"}]
        page.wait_results = [{"kind": "confirmation", "sample": make_conf()}]
        state = MemState({"route_state": dict(self.route_state), "pending_intent": make_intent()},
                         events=events)
        b = self.build(page=page, state=state, events=events)
        with mock.patch("usvisa_v3.booker.gates.classify_current",
                        return_value=gates.Result("ready", "", False, "applicant_details")):
            # 后续 recheck 需要 confirmation
            calls = {"n": 0}
            def handler(a, r, p):
                calls["n"] += 1
                if calls["n"] == 1:
                    return {"kind": "access"}
                return make_conf()
            page.inspect_handler = handler
            page.calendar_results = []
            res = b._verify_flow(make_intent(), self.rule, self.hit(), self.mono.value)
        self.assertEqual(res.action, "success")
        self.assertEqual(len([c for c in page.calls if c[0] == "begin_action"]), 1)

    def test_open_confirmation_kind_not_found_is_not_retried(self):
        events = []
        page = ScriptPage(events=events)
        page.inspect_handler = lambda a, r, p: make_cal()
        page.begin_results = [{"kind": "not_found"}]
        state = MemState({"route_state": dict(self.route_state), "pending_intent": make_intent()},
                         events=events)
        b = self.build(page=page, state=state, events=events)
        res = b._verify_flow(make_intent(), self.rule, self.hit(), self.mono.value)
        self.assertEqual((res.action, res.reason, res.policy),
                         ("pause", "submission_unclear", "ENTER_RECHECK"))
        opens = [c for c in page.calls if c[0] == "begin_action"
                 and c[1][0] == "open_confirmation"]
        self.assertEqual(len(opens), 1)
        self.assertIsNotNone(state.data["pending_intent"])

    def test_reschedule_verify_old_gone_unverified_is_critical(self):
        events = []
        page = ScriptPage(events=events)
        page.inspect_handler = lambda a, r, p: None
        adapter = LoggingAdapter(events, old_state="gone")
        state = MemState({"route_state": dict(self.route_state), "pending_intent": make_intent(
            action="reschedule", previous_reference="OLD-REF-001"),
            "reschedule": {"current_appointment": {"post": POST, "date": "2027-02-01",
                                                    "time_slot": "09:30",
                                                    "reference": "OLD-REF-001",
                                                    "members": ["TEST USER"]},
                           "reschedules_remaining": 2}}, events=events)
        b = self.build(page=page, state=state, events=events, adapter=adapter,
                       reschedule_enabled=True)
        res = b._verify_flow(make_intent(action="reschedule", previous_reference="OLD-REF-001"),
                             self.rule, self.hit(), self.mono.value, action="reschedule")
        self.assertEqual((res.action, res.reason, res.level, res.policy),
                         ("pause", "reschedule_old_gone_new_unconfirmed", "critical", "EXIT_ONLY"))
        self.assertEqual(self.alerts.events[-1][0], "reschedule_old_gone_new_unconfirmed")
        self.assertEqual(self.alerts.events[-1][1], "critical")
        self.assertIsNotNone(state.data["pending_intent"])

    def test_reschedule_verify_access_branch(self):
        events = []
        page = ScriptPage(events=events)
        page.inspect_handler = lambda a, r, p: {"kind": "access"}
        adapter = LoggingAdapter(events, old_state="present")
        state = MemState({"route_state": dict(self.route_state), "pending_intent": make_intent(
            action="reschedule", previous_reference="OLD-REF-001"),
            "reschedule": {"current_appointment": {"post": POST, "date": "2027-02-01",
                                                    "time_slot": "09:30",
                                                    "reference": "OLD-REF-001",
                                                    "members": ["TEST USER"]},
                           "reschedules_remaining": 2}}, events=events)
        b = self.build(page=page, state=state, events=events, adapter=adapter,
                       reschedule_enabled=True)
        with mock.patch("usvisa_v3.booker.gates.classify_current",
                        return_value=gates.Result("challenge", "c")):
            res = b._verify_flow(make_intent(action="reschedule",
                                             previous_reference="OLD-REF-001"),
                                 self.rule, self.hit(), self.mono.value, action="reschedule")
        self.assertEqual((res.action, res.reason), ("manual", "challenge"))

    def test_guard_and_tick_cb(self):
        guard = FakeGuard(BreakerError("system_sleep"))
        b, page, state, res = self._setup_and_verify(calendar_items=[], guard=guard)
        self.assertEqual((res.action, res.reason, res.level),
                         ("pause", "system_sleep", "critical"))
        self.assertEqual(res.policy, "EXIT_ONLY")
        self.assertEqual(guard.calls, [1000.0])
        guard2 = FakeGuard(BreakerError("relay_dead"))
        b, page, state, res = self._setup_and_verify(calendar_items=[], guard=guard2)
        self.assertEqual((res.action, res.reason), ("pause", "egress_relay_dead"))
        guard3 = FakeGuard(RuntimeError("x"))
        b, page, state, res = self._setup_and_verify(calendar_items=[], guard=guard3)
        self.assertEqual((res.action, res.reason), ("pause", "egress_unavailable"))
        # tick_cb 返回 BookResult 立即生效
        custom = BookResult(action="stop", reason="budget")
        b, page, state, res = self._setup_and_verify(
            calendar_items=[], tick_cb=lambda: custom)
        self.assertIs(res, custom)
        # tick_cb 异常被吞
        b, page, state, res = self._setup_and_verify(
            calendar_items=[make_conf(), make_conf(), make_conf()],
            tick_cb=lambda: (_ for _ in ()).throw(RuntimeError("cb")))
        self.assertEqual(res.action, "success")

    def test_inspect_exception_waits_until_timeout(self):
        events = []
        page = ScriptPage(events=events)
        page.inspect_handler = lambda a, r, p: (_ for _ in ()).throw(RuntimeError("js"))
        state = MemState({"route_state": dict(self.route_state), "pending_intent": make_intent()},
                         events=events)
        b = self.build(page=page, state=state, events=events)
        res = b._verify_flow(make_intent(), self.rule, self.hit(), self.mono.value)
        self.assertEqual((res.action, res.reason), ("pause", "submission_unclear"))

    def test_observe_sample_called_in_verify(self):
        observed = []
        b, page, state, res = self._setup_and_verify(
            calendar_items=[make_conf(), make_conf(), make_conf()],
            observe_fn=lambda s, c: observed.append((s.get("kind"), c)))
        self.assertEqual(res.action, "success")
        self.assertIn(("confirmation", "verify"), observed)

    def test_sleep_and_deadline_boundary(self):
        # 恰好在 60 秒边界仍可继续，超过才暂停
        events = []
        page = ScriptPage(events=events)
        page.inspect_handler = lambda a, r, p: make_conf()
        state = MemState({"route_state": dict(self.route_state), "pending_intent": make_intent()},
                         events=events)
        b = self.build(page=page, state=state, events=events)
        res = b._verify_flow(make_intent(), self.rule, self.hit(), 1000.0 - 60.0)
        self.assertEqual(res.action, "success")


class FinalizeSuccessTests(BookerTestBase):
    def test_evidence_order_recheck_and_state(self):
        events = []
        page = ScriptPage(events=events)
        page.calendar_results = [make_conf()]
        state = MemState({"route_state": dict(self.route_state), "pending_intent": make_intent()},
                         events=events)
        b = self.build(page=page, state=state, events=events)
        res = b._finalize_success(make_intent(), make_conf(), self.rule, action="book")
        self.assertIsNotNone(res)
        self.assertEqual(res.action, "success")
        # 事件顺序：证据截图 -> 二次核对 -> 证据 json/txt -> mark_done -> copy_state
        self.assertEqual(events[:4], ["write_screenshot", "write_confirmation_text",
                                      "write_confirmation_json", "mark_done"])
        self.assertEqual(events[4], "copy_state")
        official = state.data["official_booking"]
        self.assertEqual(official["intent_id"], "intent1")
        self.assertEqual(official["run_id"], "run-1")
        self.assertEqual(official["action"], "book")
        json_write = [w for w in self.evidence.writes if w[0] == "write_confirmation_json"][0]
        self.assertEqual(json_write[1]["url"], page.url())
        self.assertEqual(json_write[1]["reference"], REF)
        self.assertEqual(json_write[1]["checked_at"], "2027-01-01T08:00:00+08:00")

    def test_recheck_drift_returns_none_without_state_change(self):
        events = []
        page = ScriptPage(events=events)
        page.calendar_results = [{"kind": "calendar"}]
        state = MemState({"route_state": dict(self.route_state), "pending_intent": make_intent()},
                         events=events)
        b = self.build(page=page, state=state, events=events)
        res = b._finalize_success(make_intent(), make_conf(), self.rule, action="book")
        self.assertIsNone(res)
        self.assertNotIn("mark_done", events)
        self.assertIsNotNone(state.data["pending_intent"])

    def test_recheck_inspect_exception_returns_none(self):
        events = []
        page = ScriptPage(events=events)
        page.calendar_results = [RuntimeError("x")]
        state = MemState({"route_state": dict(self.route_state), "pending_intent": make_intent()},
                         events=events)
        b = self.build(page=page, state=state, events=events)
        self.assertIsNone(b._finalize_success(make_intent(), make_conf(), self.rule, action="book"))

    def test_recheck_mismatch_and_unverified(self):
        events = []
        page = ScriptPage(events=events)
        page.calendar_results = [make_conf(date="2027-01-13")]
        state = MemState({"route_state": dict(self.route_state), "pending_intent": make_intent()},
                         events=events)
        b = self.build(page=page, state=state, events=events)
        res = b._finalize_success(make_intent(), make_conf(), self.rule, action="book")
        self.assertEqual((res.action, res.reason, res.detail),
                         ("pause", "confirmation_mismatch", "date"))
        self.assertNotIn("mark_done", events)
        events = []
        page = ScriptPage(events=events)
        page.calendar_results = [make_conf(route="auto")]
        state = MemState({"route_state": dict(self.route_state), "pending_intent": make_intent()},
                         events=events)
        b = self.build(page=page, state=state, events=events)
        res = b._finalize_success(make_intent(), make_conf(), self.rule, action="book")
        self.assertEqual((res.action, res.reason), ("pause", "unverified_confirmation"))

    def test_mark_done_failure_restores_state_and_pauses(self):
        events = []
        page = ScriptPage(events=events)
        page.calendar_results = [make_conf()]
        state = MemState({"route_state": dict(self.route_state), "pending_intent": make_intent(),
                          "phase": "watch"}, events=events, fail={"mark_done"})
        b = self.build(page=page, state=state, events=events)
        before = copy.deepcopy(state.data)
        res = b._finalize_success(make_intent(), make_conf(), self.rule, action="book")
        self.assertEqual((res.action, res.reason), ("pause", "state_write_failed"))
        self.assertEqual(state.data, before)
        self.assertIsNotNone(state.data["pending_intent"])
        self.assertNotIn("copy_state", events)

    def test_existing_action_skips_recheck_and_marks_done(self):
        events = []
        page = ScriptPage(events=events)
        page.calendar_results = [make_conf()]  # 仅成功高亮贴条一次 inspect
        state = MemState({"route_state": dict(self.route_state)}, events=events)
        b = self.build(page=page, state=state, events=events)
        res = b._finalize_success(None, {"kind": "confirmation", **make_conf()},
                                  self.rule, action="existing")
        self.assertEqual(res.action, "success")
        official = state.data["official_booking"]
        self.assertEqual(official["action"], "existing")
        self.assertNotIn("intent_id", official)
        inspects = [c for c in page.calls if c[0] == "inspect_calendar"]
        self.assertEqual(len(inspects), 1)

    def test_reschedule_finalize_decrements_and_sets_new_appointment(self):
        events = []
        page = ScriptPage(events=events)
        page.calendar_results = [make_conf()]
        resched = {"current_appointment": {"post": POST, "date": "2027-02-01",
                                            "time_slot": "09:30", "reference": "OLD-REF",
                                            "members": ["TEST USER"]},
                   "reschedules_remaining": 2}
        state = MemState({"route_state": dict(self.route_state), "pending_intent": make_intent(
            action="reschedule", previous_reference="OLD-REF"), "reschedule": resched},
            events=events)
        b = self.build(page=page, state=state, events=events, reschedule_enabled=True)
        res = b._finalize_success(make_intent(action="reschedule"), make_conf(), self.rule,
                                  action="reschedule")
        self.assertEqual(res.action, "success")
        self.assertEqual(state.data["official_booking"]["action"], "reschedule")
        self.assertEqual(state.data["reschedule"]["reschedules_remaining"], 1)
        self.assertEqual(state.data["reschedule"]["current_appointment"]["reference"], REF)
        self.assertEqual(state.data["history"][-1]["kind"], "reschedule_success")
        # 显式提供 new_appointment 时以其为准
        events = []
        page = ScriptPage(events=events)
        page.calendar_results = [make_conf()]
        resched = {"current_appointment": {"post": POST, "date": "2027-02-01",
                                            "time_slot": "09:30", "reference": "OLD-REF",
                                            "members": ["TEST USER"]},
                   "reschedules_remaining": 1}
        state = MemState({"route_state": dict(self.route_state), "pending_intent": make_intent(
            action="reschedule"), "reschedule": resched}, events=events)
        b = self.build(page=page, state=state, events=events, reschedule_enabled=True)
        custom_new = {"post": POST, "date": DATE, "time_slot": TIME, "reference": "NEW-REF-9",
                      "members": ["TEST USER"]}
        res = b._finalize_success(make_intent(action="reschedule"), make_conf(), self.rule,
                                  action="reschedule", new_appointment=custom_new)
        self.assertEqual(res.action, "success")
        self.assertEqual(state.data["reschedule"]["reschedules_remaining"], 0)
        self.assertEqual(state.data["reschedule"]["current_appointment"]["reference"], "NEW-REF-9")

    def test_finalize_reschedule_from_status(self):
        events = []
        page = ScriptPage(events=events)
        page.calendar_results = [make_conf()]
        resched = {"current_appointment": {"post": POST, "date": "2027-02-01",
                                            "time_slot": "09:30", "reference": "OLD-REF",
                                            "members": ["TEST USER"]},
                   "reschedules_remaining": 2}
        intent = make_intent(action="reschedule", previous_reference="OLD-REF")
        state = MemState({"route_state": dict(self.route_state), "pending_intent": intent,
                          "reschedule": resched}, events=events)
        b = self.build(page=page, state=state, events=events, reschedule_enabled=True)
        conf = {"post": POST, "members": ["TEST USER"], "date": DATE,
                "time_slot": TIME, "reference": REF, "route": "interview"}
        new_appt = {"post": POST, "date": DATE, "time_slot": TIME,
                    "reference": REF, "members": ["TEST USER"]}
        res = b._finalize_reschedule_from_status(intent, self.rule, conf, new_appt)
        self.assertEqual(res.action, "success")
        self.assertEqual(state.data["reschedule"]["reschedules_remaining"], 1)
        self.assertEqual(state.data["reschedule"]["current_appointment"]["reference"], REF)
        self.assertEqual(state.data["official_booking"]["reference"], REF)
        self.assertEqual(self.alerts.events[-1][0], "success")

    def test_finalize_with_evidence_failures_still_completes(self):
        events = []
        page = ScriptPage(events=events)
        page.calendar_results = [make_conf()]
        page.screenshot = lambda full=False: (_ for _ in ()).throw(RuntimeError("shot"))
        state = MemState({"route_state": dict(self.route_state),
                          "pending_intent": make_intent()}, events=events)
        ev = FakeEvidence(events=events, fail={"screenshot", "json", "copy_state"})
        b = self.build(page=page, state=state, events=events, evidence=ev)
        res = b._finalize_success(make_intent(), make_conf(), self.rule, action="book")
        self.assertEqual(res.action, "success")
        self.assertIn("mark_done", events)
        # 无 evidence
        events = []
        page = ScriptPage(events=events)
        page.calendar_results = [make_conf()]
        state = MemState({"route_state": dict(self.route_state),
                          "pending_intent": make_intent()}, events=events)
        b = self.build(page=page, state=state, events=events, evidence=None)
        b.evidence = None
        res = b._finalize_success(make_intent(), make_conf(), self.rule, action="book")
        self.assertEqual(res.action, "success")
        self.assertIn("runs/", res.detail)


class PreClickDispatchUnitTests(BookerTestBase):
    def test_dispatch_all_kinds(self):
        b = self.build(page=ScriptPage())
        rule = self.rule
        hit = self.hit()
        for kind in ("changed", "empty", "choose_post", "loading"):
            res = b._dispatch_pre_click(kind, rule, hit, sample={"kind": kind})
            self.assertEqual((res.action, res.reason), ("watch", f"preclick_{kind}"))
        for kind in ("wrong_group", "post_missing", "route_mismatch", "route_unverified"):
            res = b._dispatch_pre_click(kind, rule, hit, sample={})
            self.assertEqual((res.action, res.reason, res.detail),
                             ("pause", kind, "preclick_structural"))
        self.assertEqual(b._dispatch_pre_click("payment_gate", rule, hit, sample={}).reason,
                         "payment_gate")
        res = b._dispatch_pre_click("site_challenge", rule, hit, sample={})
        self.assertEqual((res.action, res.reason, res.policy), ("manual", "site_challenge", "MANUAL_WAIT"))
        for kind in ("site_blocked", "site_rate_limited", "site_network_error", "site_unavailable"):
            self.assertEqual(b._dispatch_pre_click(kind, rule, hit, sample={}).reason, kind)
        for kind in ("weird", None, "unknown"):
            res = b._dispatch_pre_click(kind, rule, hit, sample={})
            self.assertEqual((res.action, res.reason), ("pause", "page_changed_before_submit"))
        # access BreakerError
        with mock.patch("usvisa_v3.booker.gates.classify_current",
                        side_effect=BreakerError("system_sleep")):
            res = b._dispatch_pre_click("access", rule, hit, sample={})
        self.assertEqual((res.reason, res.level), ("system_sleep", "critical"))

    def test_pause_from_page_error_mapping(self):
        b = self.build(page=ScriptPage())
        for kind, expect in (("blocked", "blocked"), ("site_error", "site_error"),
                             ("site_blocked", "site_blocked"),
                             ("site_rate_limited", "site_rate_limited"),
                             ("site_network_error", "site_network_error"),
                             ("site_unavailable", "site_unavailable"),
                             ("timeout", "network_error"), ("network_error", "network_error")):
            res = b._pause_from_page_error(PageNetworkError(kind, "detail"))
            self.assertEqual((res.action, res.reason), ("pause", expect), kind)
        res_not_ready = b._pause_from_page_error(PageNetworkError("timeout", "page_not_ready"))
        self.assertEqual((res_not_ready.action, res_not_ready.reason, res_not_ready.detail),
                         ("pause", "page_timeout", "page_not_ready"))


class RecoverDecideTests(BookerTestBase):
    def setUp(self):
        super().setUp()
        self.rule = make_rule(self.cfg, self.route_state)
        self.official = {"post": POST, "date": DATE, "time_slot": TIME, "reference": REF,
                         "members": ["TEST USER"]}
        self.current = {"post": POST, "date": "2027-02-01", "time_slot": "09:30",
                        "reference": "OLD-REF-001", "members": ["TEST USER"]}
        self.state = MemState({"route_state": dict(self.route_state)})
        self.cfg_obj = SimpleNamespace(reschedule_enabled=False, generic_confirmation_route=None)

    def _status(self, status, conf=None, **extra):
        base = {"kind": "appointment_status", "status": status,
                "confirmation": conf, "link_selector": None,
                "positive_marker": None, "detail": ""}
        base.update(extra)
        return base

    def test_route_verdict(self):
        st = MemState({"route_state": {"route": "interview", "verified": True}})
        cfg = SimpleNamespace(generic_confirmation_route="interview")
        self.assertEqual(_route_verdict({"route": "interview"}, st, cfg), ("confirmed", ""))
        self.assertEqual(_route_verdict({"route": "waiver"}, st, cfg), ("mismatch", "route"))
        self.assertEqual(_route_verdict({"route": None}, st, cfg),
                         ("confirmed", "generic_route_calibrated"))
        self.assertEqual(_route_verdict({"route": ""}, st, cfg), ("unverified", "route_missing"))
        self.assertEqual(_route_verdict({"route": "auto"}, st, cfg), ("unverified", "route_missing"))
        self.assertEqual(_route_verdict({"route": "x"}, st, cfg), ("unverified", "route_invalid"))
        cfg2 = SimpleNamespace(generic_confirmation_route="waiver")
        self.assertEqual(_route_verdict({"route": None}, st, cfg2), ("unverified", "route_missing"))
        st_bad = MemState({"route_state": {"route": "auto", "verified": False}})
        self.assertEqual(_route_verdict({"route": "auto"}, st_bad, cfg), ("unverified", "route_unverified"))
        self.assertEqual(_route_verdict({"route": None}, st_bad, cfg), ("unverified", "route_unverified"))

    def test_fields_match(self):
        conf = {"post": POST, "date": DATE, "time_slot": TIME, "reference": REF,
                "members": ["TEST USER"]}
        self.assertEqual(_fields_match(conf, self.official, self.rule), (True, ""))
        self.assertEqual(_fields_match({**conf, "post": "北京"}, self.official, self.rule),
                         (False, "post"))
        self.assertEqual(_fields_match({**conf, "date": "x"}, self.official, self.rule),
                         (False, "date"))
        self.assertEqual(_fields_match({**conf, "time_slot": ""}, self.official, self.rule),
                         (False, "time_slot"))
        self.assertEqual(_fields_match({**conf, "reference": "OTHER-123"}, self.official, self.rule),
                         (False, "reference"))
        self.assertEqual(_fields_match({**conf, "reference": "OTHER-123"}, self.official, self.rule,
                                       require_reference=False), (True, ""))
        self.assertEqual(_fields_match({**conf, "reference": "bad"}, self.official, self.rule,
                                       require_reference=False), (False, "reference"))
        self.assertEqual(_fields_match({**conf, "members": []}, self.official, self.rule),
                         (False, "members"))
        self.assertEqual(_fields_match({**conf, "members": ["other"]}, self.official, self.rule),
                         (False, "members"))
        self.assertEqual(_fields_match(conf, {"post": POST, "date": DATE, "time_slot": TIME,
                                              "reference": REF, "members": ["x"]},
                                       self.rule), (False, "members"))

    def test_pending_book(self):
        intent = make_intent()
        state = MemState({"route_state": dict(self.route_state), "pending_intent": intent})
        conf = make_conf()
        # 匹配（reference 不要求等于意图，仅格式合法）
        out = recover_decide(state, self._status("confirmed", conf), self.rule, cfg=self.cfg_obj)
        self.assertEqual((out.action, out.mode, out.confirmation), ("success", "book", conf))
        out = recover_decide(state, self._status("confirmed", {**conf, "reference": "ZZZZZ-999"}),
                             self.rule, cfg=self.cfg_obj)
        self.assertEqual(out.action, "success")
        for field, val in (("post", "北京"), ("date", "2027-01-13"), ("time_slot", "09:30"),
                           ("members", ["OTHER"])):
            out = recover_decide(state, self._status("confirmed", {**conf, field: val}),
                                 self.rule, cfg=self.cfg_obj)
            self.assertEqual((out.action, out.reason, out.detail),
                             ("pause", "confirmation_mismatch", field), field)
        out = recover_decide(state, self._status("confirmed", {**conf, "route": "waiver"}),
                             self.rule, cfg=self.cfg_obj)
        self.assertEqual((out.action, out.reason, out.detail),
                         ("pause", "confirmation_mismatch", "route"))
        state.data["route_state"] = {"route": "auto", "verified": False}
        out = recover_decide(state, self._status("confirmed", conf), self.rule, cfg=self.cfg_obj)
        self.assertEqual((out.action, out.reason), ("pause", "unverified_confirmation"))
        state.data["route_state"] = dict(self.route_state)
        out = recover_decide(state, self._status("confirmed", {**conf, "route": "auto"}),
                             self.rule, cfg=self.cfg_obj)
        self.assertEqual((out.action, out.reason, out.detail),
                         ("pause", "unverified_confirmation", "route_missing"))
        out = recover_decide(state, self._status("indeterminate", None, confirmation_issue="route_mismatch"),
                             self.rule, cfg=self.cfg_obj)
        self.assertEqual((out.action, out.reason, out.detail),
                         ("pause", "confirmation_mismatch", "route"))
        for issue in ("unverified_confirmation", "route_unverified"):
            out = recover_decide(state, self._status("indeterminate", None, confirmation_issue=issue),
                                 self.rule, cfg=self.cfg_obj)
            self.assertEqual((out.action, out.reason), ("pause", "unverified_confirmation"))
        for status in ("indeterminate", "no_appointment", "has_confirmation_link"):
            out = recover_decide(state, self._status(status, None, detail="d"),
                                 self.rule, cfg=self.cfg_obj)
            self.assertEqual((out.action, out.reason, out.policy),
                             ("pause", "submission_unclear", "ENTER_RECHECK"), status)
        # 非 book 的 pending 在 recover_decide 返回 submission_unclear mode reschedule
        state.data["pending_intent"] = make_intent(action="reschedule")
        out = recover_decide(state, self._status("confirmed", conf), self.rule, cfg=self.cfg_obj)
        self.assertEqual((out.action, out.reason, out.policy, out.mode),
                         ("pause", "submission_unclear", "ENTER_RECHECK", "reschedule"))

    def test_existing_mode(self):
        state = MemState({"route_state": dict(self.route_state),
                          "official_booking": self.official})
        conf = make_conf()
        out = recover_decide(state, self._status("confirmed", conf), self.rule, cfg=self.cfg_obj)
        self.assertEqual((out.action, out.mode, out.detail), ("success", "existing", "已有预约与存档一致"))
        # 无 official
        out = recover_decide(MemState({"route_state": dict(self.route_state)}),
                             self._status("confirmed", conf), self.rule, cfg=self.cfg_obj)
        self.assertEqual((out.action, out.reason, out.detail),
                         ("pause", "existing_appointment_unknown", "official_booking_missing"))
        for field, val in (("post", "北京"), ("date", "2027-01-13"), ("time_slot", "09:30"),
                           ("reference", "OTHER-1"), ("members", ["OTHER"])):
            out = recover_decide(state, self._status("confirmed", {**conf, field: val}),
                                 self.rule, cfg=self.cfg_obj)
            self.assertEqual((out.action, out.reason, out.detail),
                             ("pause", "existing_appointment_unknown", field), field)
        out = recover_decide(state, self._status("confirmed", {**conf, "route": "waiver"}),
                             self.rule, cfg=self.cfg_obj)
        self.assertEqual((out.action, out.reason, out.detail),
                         ("pause", "confirmation_mismatch", "route"))
        generic_cfg = SimpleNamespace(reschedule_enabled=False,
                                      generic_confirmation_route="interview")
        out = recover_decide(state, self._status("confirmed", {**conf, "route": None}),
                             self.rule, cfg=generic_cfg)
        self.assertEqual(out.action, "success")
        state.data["route_state"] = {"route": "auto", "verified": False}
        out = recover_decide(state, self._status("confirmed", conf), self.rule, cfg=self.cfg_obj)
        self.assertEqual((out.action, out.reason), ("pause", "unverified_confirmation"))
        state.data["route_state"] = dict(self.route_state)
        out = recover_decide(state, self._status("indeterminate", None, confirmation_issue="route_mismatch"),
                             self.rule, cfg=self.cfg_obj)
        self.assertEqual((out.action, out.reason, out.detail),
                         ("pause", "existing_appointment_unknown", "route"))
        out = recover_decide(state, self._status("no_appointment"), self.rule, cfg=self.cfg_obj)
        self.assertEqual((out.action, out.reason), ("proceed", "no_appointment"))
        for status in ("indeterminate", "has_confirmation_link", "weird"):
            out = recover_decide(state, self._status(status, detail="d"), self.rule, cfg=self.cfg_obj)
            self.assertEqual((out.action, out.reason), ("pause", "existing_status_unclear"), status)

    def test_reschedule_mode_no_intent(self):
        state = MemState({"route_state": dict(self.route_state),
                          "reschedule": {"current_appointment": self.current,
                                         "reschedules_remaining": 1}})
        conf = make_conf(**self.current)
        cfg_on = SimpleNamespace(reschedule_enabled=True, generic_confirmation_route=None)
        out = recover_decide(state, self._status("confirmed", conf), self.rule, cfg=cfg_on)
        self.assertEqual((out.action, out.reason), ("proceed", "reschedule_current_confirmed"))
        # 无 reschedule state
        out = recover_decide(MemState({"route_state": dict(self.route_state)}),
                             self._status("confirmed", conf), self.rule, cfg=cfg_on)
        self.assertEqual((out.action, out.reason, out.detail),
                         ("pause", "reschedule_current_unclear", "current_appointment_missing"))
        # 字段不匹配
        for field in ("post", "date", "time_slot", "reference", "members"):
            bad = {**conf, field: "北京" if field == "post" else "x-12345"}
            out = recover_decide(state, self._status("confirmed", bad), self.rule, cfg=cfg_on)
            self.assertEqual((out.action, out.reason), ("pause", "reschedule_current_mismatch"), field)
        # 路线问题
        out = recover_decide(state, self._status("confirmed", {**conf, "route": "waiver"}),
                             self.rule, cfg=cfg_on)
        self.assertEqual((out.action, out.reason), ("pause", "reschedule_current_mismatch"))
        state.data["route_state"] = {"route": "auto", "verified": False}
        out = recover_decide(state, self._status("confirmed", conf), self.rule, cfg=cfg_on)
        self.assertEqual((out.action, out.reason), ("pause", "reschedule_current_mismatch"))
        state.data["route_state"] = dict(self.route_state)
        for status in ("no_appointment", "indeterminate", "has_confirmation_link", "weird"):
            out = recover_decide(state, self._status(status, detail="d"), self.rule, cfg=cfg_on)
            self.assertEqual((out.action, out.reason), ("pause", "reschedule_current_unclear"),
                             status)
        # 未显式开启但 state 有 reschedule 且 cfg=None -> 默认开启路径
        out = recover_decide(state, self._status("confirmed", conf), self.rule, cfg=None)
        self.assertEqual((out.action, out.reason), ("proceed", "reschedule_current_confirmed"))

    def test_progress_key(self):
        self.assertEqual(progress_key("calendar", {"a": 1}, [1, 2], ["m"], None),
                         ("calendar", "{'a': 1}", 2, 1, False))
        self.assertEqual(progress_key("calendar", {"a": 1}, None, None, "x"),
                         ("calendar", "{'a': 1}", 0, 0, True))


class RecoverIntegrationTests(BookerTestBase):
    probes = {4: {"result": "verified", "observations": {"portal_templates": {
        "no_appointment_positive": [{"selector": "#none", "text": "目前没有预约"}],
        "appointment_markers": [], "unknown_containers": [],
        "route_calibration": {"generic_calendar_route": "interview",
                              "generic_confirmation_route": "interview"},
    }}}}

    def setUp(self):
        super().setUp()
        self.official = {"post": POST, "date": DATE, "time_slot": TIME, "reference": REF,
                         "members": ["TEST USER"]}
        self.conf = make_conf()
        self.ready = gates.Result("ready", "", False, "applicant_details")

    def _recover(self, status_handler, *, gates_side_effect=None, state=None,
                 get_results=None, begin_results=None, wait_results=None,
                 active_window_fn=None, adapter=None, guard=None, observe_fn=None,
                 cfg=None, reschedule_enabled=None):
        events = []
        page = ScriptPage(events=events)
        page.inspect_handler = status_handler
        page.get_results = list(get_results or [])
        page.begin_results = list(begin_results or [])
        page.wait_results = list(wait_results or [])
        state = state if state is not None else MemState(
            {"route_state": dict(self.route_state)}, events=events)
        b = self.build(page=page, state=state, events=events, adapter=adapter,
                       guard=guard, observe_fn=observe_fn, cfg=cfg,
                       reschedule_enabled=reschedule_enabled)
        calls = {"n": 0}
        def gate(*_args, **_kwargs):
            if gates_side_effect is None:
                return self.ready
            if isinstance(gates_side_effect, list):
                item = gates_side_effect[min(calls["n"], len(gates_side_effect) - 1)]
                calls["n"] += 1
                if isinstance(item, BaseException):
                    raise item
                return item
            if isinstance(gates_side_effect, BaseException):
                raise gates_side_effect
            return gates_side_effect
        with mock.patch("usvisa_v3.booker.gates.classify_current", side_effect=gate):
            out = b.recover(active_window_fn=active_window_fn, adapter=adapter)
        return b, page, state, out

    def _appt(self, status="confirmed", conf=None, **extra):
        base = {"kind": "appointment_status", "status": status,
                "confirmation": conf, "link_selector": None,
                "positive_marker": None, "detail": ""}
        base.update(extra)
        return base

    def test_guard_and_gate_early_returns(self):
        b, page, state, out = self._recover(
            lambda a, r, p: None, guard=FakeGuard(BreakerError("system_sleep")))
        self.assertEqual((out.action, out.reason, out.level),
                         ("pause", "system_sleep", "critical"))
        self.assertFalse(page.calls)
        for obs, expect in (
                (gates.Result("challenge", "c"), ("manual", "challenge")),
                (gates.Result("blocked", "b"), ("pause", "blocked")),
                (gates.Result("network_error", "n"), ("pause", "network_error")),
                (gates.Result("site_error", "s"), ("pause", "site_error")),
                (gates.Result("ready", "", False, "sign_in"), ("need_login", "need_login")),
                (gates.Result("ready", "", False, "signed_out"), ("need_login", "need_login"))):
            b, page, state, out = self._recover(lambda a, r, p: None, gates_side_effect=obs)
            self.assertEqual((out.action, out.reason), expect, obs)
        # gates 分类 BreakerError
        b, page, state, out = self._recover(lambda a, r, p: None,
                                            gates_side_effect=BreakerError("relay_down"))
        self.assertEqual((out.action, out.reason), ("pause", "egress_relay_down"))
        # gates 分类异常被忽略（仍继续 appointment_status）
        b, page, state, out = self._recover(
            lambda a, r, p: self._appt("no_appointment", positive_marker="m"),
            gates_side_effect=RuntimeError("classify"),
            state=MemState({"route_state": dict(self.route_state)}))
        self.assertEqual(out.action, "proceed")

    def test_existing_confirmed_success_and_observe(self):
        observed = []
        state = MemState({"route_state": dict(self.route_state),
                          "official_booking": dict(self.official)})
        # appointment_status confirmed + inspect recheck? existing finalize skips recheck
        b, page, state, out = self._recover(
            lambda a, r, p: (self._appt("confirmed", self.conf) if a == "appointment_status"
                             else self.conf),
            state=state, observe_fn=lambda s, c: observed.append((s, c)))
        self.assertEqual((out.action, out.mode), ("success", "existing"))
        self.assertEqual(state.data["phase"], "done")
        self.assertEqual(state.data["official_booking"]["action"], "existing")
        self.assertEqual(observed[-1][1], "recovery_appointment_status")
        self.assertEqual(observed[-1][0]["kind"], "confirmation")

    def test_pending_book_confirmed_success_and_finalize_drift(self):
        intent = make_intent()
        state = MemState({"route_state": dict(self.route_state), "pending_intent": intent})
        b, page, state, out = self._recover(
            lambda a, r, p: (self._appt("confirmed", self.conf) if a == "appointment_status"
                             else self.conf), state=state)
        self.assertEqual((out.action, out.mode), ("success", "book"))
        self.assertEqual(state.data["phase"], "done")
        self.assertEqual(state.data["official_booking"]["intent_id"], "intent1")
        # finalize recheck drift -> submission_unclear ENTER_RECHECK
        state = MemState({"route_state": dict(self.route_state), "pending_intent": make_intent()})
        b, page, state, out = self._recover(
            lambda a, r, p: (self._appt("confirmed", self.conf) if a == "appointment_status"
                             else {"kind": "calendar"}), state=state)
        self.assertEqual((out.action, out.reason, out.policy),
                         ("pause", "submission_unclear", "ENTER_RECHECK"))
        self.assertEqual(out.detail, "finalize_recheck_drift")
        self.assertIsNotNone(state.data["pending_intent"])

    def test_need_nav_open_calendar_and_no_appointment(self):
        # 初始 indeterminate busy 不触发导航
        state = MemState({"route_state": dict(self.route_state)})
        b, page, state, out = self._recover(
            lambda a, r, p: self._appt("indeterminate", detail="busy"), state=state)
        self.assertEqual(out.action, "pause")
        self.assertEqual(page.get, page.get)  # no-op sanity
        self.assertFalse([c for c in page.calls if c[0] == "get"])
        # 初始 unavailable -> 导航一次 -> no_appointment 两次一致 -> proceed
        events = []
        page = ScriptPage(events=events)
        calls = {"status": 0}
        def handler(a, r, p):
            if a == "appointment_status":
                calls["status"] += 1
                if calls["status"] == 1:
                    return None  # 不可用 -> need_nav
                return self._appt("no_appointment", positive_marker="m")
            return None
        page.inspect_handler = handler
        page.get_results = [{"kind": "calendar", "sample": make_cal()}]
        state = MemState({"route_state": dict(self.route_state)}, events=events)
        b = self.build(page=page, state=state, events=events)
        with mock.patch("usvisa_v3.booker.gates.classify_current", return_value=self.ready):
            out = b.recover()
        self.assertEqual((out.action, out.reason), ("proceed", "no_appointment"))
        gets = [c for c in page.calls if c[0] == "get"]
        self.assertEqual(len(gets), 1)
        self.assertTrue(str(gets[0][1][0]).endswith("/schedule/"), gets[0][1][0])
        self.assertEqual(gets[0][2]["rule"], b._rule(POST))
        self.assertIn(1.0, [round(x, 2) for x in self.sleeps])
        # no_appointment 未校准 -> 转 indeterminate -> existing_status_unclear
        # 使用无 P-4 模板的 cfg
        cfg0, _, _ = make_config(self.tmp.name + "/plain")
        b2 = self.build(page=ScriptPage(), cfg=cfg0)
        page2 = ScriptPage()
        page2.inspect_handler = lambda a, r, p: self._appt(
            "no_appointment", positive_marker="m") if a == "appointment_status" else None
        b2 = self.build(page=page2, cfg=cfg0)
        with mock.patch("usvisa_v3.booker.gates.classify_current", return_value=self.ready):
            out = b2.recover()
        self.assertEqual((out.action, out.reason), ("pause", "existing_status_unclear"))
        self.assertEqual(out.appointment_status["detail"], "empty_state_uncalibrated")
        # 两次读取不一致 -> indeterminate read_inconsistent
        events = []
        page = ScriptPage(events=events)
        seq = {"n": 0}
        def handler2(a, r, p):
            if a == "appointment_status":
                seq["n"] += 1
                marker = "m1" if seq["n"] == 1 else "m2"
                return self._appt("no_appointment", positive_marker=marker)
            return None
        page.inspect_handler = handler2
        state = MemState({"route_state": dict(self.route_state)}, events=events)
        b = self.build(page=page, state=state, events=events)
        with mock.patch("usvisa_v3.booker.gates.classify_current", return_value=self.ready):
            out = b.recover()
        self.assertEqual((out.action, out.reason), ("pause", "existing_status_unclear"))
        self.assertEqual(out.appointment_status["detail"], "read_inconsistent")

    def test_need_nav_active_window_handoff(self):
        b, page, state, out = self._recover(
            lambda a, r, p: self._appt("indeterminate", detail="no_context"),
            active_window_fn=lambda: object())
        self.assertEqual((out.action, out.reason), ("window_handoff", "active_window"))
        self.assertFalse([c for c in page.calls if c[0] == "get"])

    def test_need_nav_page_get_errors_and_nav_kinds(self):
        # PageNetworkError challenge -> manual
        state = MemState({"route_state": dict(self.route_state)})
        b, page, state, out = self._recover(
            lambda a, r, p: self._appt("indeterminate", detail="no_context"),
            state=state, get_results=[PageNetworkError("challenge", "c")])
        self.assertEqual((out.action, out.reason), ("manual", "challenge"))
        # PageNetworkError blocked -> pause
        state = MemState({"route_state": dict(self.route_state)})
        b, page, state, out = self._recover(
            lambda a, r, p: self._appt("indeterminate", detail="no_context"),
            state=state, get_results=[PageNetworkError("blocked", "b")])
        self.assertEqual((out.action, out.reason), ("pause", "blocked"))
        # RuntimeError -> network_error
        state = MemState({"route_state": dict(self.route_state)})
        b, page, state, out = self._recover(
            lambda a, r, p: self._appt("indeterminate", detail="no_context"),
            state=state, get_results=[RuntimeError("x")])
        self.assertEqual((out.action, out.reason, out.detail),
                         ("pause", "network_error", "RuntimeError"))
        # BreakerError
        state = MemState({"route_state": dict(self.route_state)})
        b, page, state, out = self._recover(
            lambda a, r, p: self._appt("indeterminate", detail="no_context"),
            state=state, get_results=[BreakerError("relay_down")])
        self.assertEqual((out.action, out.reason), ("pause", "egress_relay_down"))
        # nav kinds
        for kind, expect in (
                ("challenge", ("manual", "challenge")),
                ("site_challenge", ("manual", "challenge")),
                ("blocked", ("pause", "blocked")),
                ("site_blocked", ("pause", "site_blocked")),
                ("site_rate_limited", ("pause", "site_rate_limited")),
                ("site_network_error", ("pause", "site_network_error")),
                ("site_unavailable", ("pause", "site_unavailable")),
                ("network_error", ("pause", "network_error")),
                ("site_error", ("pause", "site_error")),
                ("wrong_group", ("pause", "wrong_group")),
                ("post_missing", ("pause", "post_missing")),
                ("payment_gate", ("pause", "payment_gate"))):
            state = MemState({"route_state": dict(self.route_state)})
            b, page, state, out = self._recover(
                lambda a, r, p: self._appt("indeterminate", detail="no_context"),
                state=state, get_results=[{"kind": kind, "sample": {"kind": kind}}])
            self.assertEqual((out.action, out.reason), expect, kind)

    def test_nav_confirmation_samples_flow_into_decision(self):
        # nav returns confirmation matching pending intent -> status confirmed -> success
        intent = make_intent()
        state = MemState({"route_state": dict(self.route_state), "pending_intent": intent})
        def handler(a, r, p):
            if a == "appointment_status":
                return self._appt("indeterminate", detail="no_context")
            return self.conf
        events = []
        page = ScriptPage(events=events)
        page.inspect_handler = handler
        page.get_results = [{"kind": "confirmation", "sample": self.conf}]
        state.events = events
        b = self.build(page=page, state=state, events=events)
        with mock.patch("usvisa_v3.booker.gates.classify_current", return_value=self.ready):
            out = b.recover()
        self.assertEqual((out.action, out.mode), ("success", "book"))
        # nav route_mismatch -> status indeterminate confirmation_issue route_mismatch
        state = MemState({"route_state": dict(self.route_state), "pending_intent": make_intent()})
        b, page, state, out = self._recover(
            lambda a, r, p: (self._appt("indeterminate", detail="no_context")
                             if a == "appointment_status" else self.conf),
            state=state,
            get_results=[{"kind": "route_mismatch", "sample": {"kind": "route_mismatch"}}])
        # get_result nav_kind route_mismatch falls into confirmation branch? source order:
        # first branch catches route_mismatch -> _status_from_confirmation_sample(nav_sample)
        # nav_sample is {"kind": "route_mismatch"}; then confirmation_issue route_mismatch
        self.assertEqual((out.action, out.reason, out.detail),
                         ("pause", "confirmation_mismatch", "route"))
        self.assertIsNotNone(state.data["pending_intent"])

    def test_gates_second_check_after_nav(self):
        for obs, expect in (
                (gates.Result("challenge", "c"), ("manual", "challenge")),
                (gates.Result("blocked", "b"), ("pause", "blocked"))):
            state = MemState({"route_state": dict(self.route_state)})
            b, page, state, out = self._recover(
                lambda a, r, p: (self._appt("indeterminate", detail="no_context")
                                 if a == "appointment_status" else None),
                state=state, gates_side_effect=[self.ready, obs],
                get_results=[{"kind": "calendar", "sample": make_cal()}])
            self.assertEqual((out.action, out.reason), expect, obs)

    def test_has_confirmation_link_active_window_pauses_per_intent(self):
        # 无 intent 非改签 -> existing_status_unclear
        state = MemState({"route_state": dict(self.route_state)})
        b, page, state, out = self._recover(
            lambda a, r, p: self._appt("has_confirmation_link", link_selector="#x"),
            active_window_fn=lambda: object(), state=state)
        self.assertEqual((out.action, out.reason, out.policy),
                         ("pause", "existing_status_unclear", "EXIT_ONLY"))
        self.assertFalse([c for c in page.calls if c[0] == "begin_action"])
        # pending book -> submission_unclear ENTER_RECHECK
        state = MemState({"route_state": dict(self.route_state),
                          "pending_intent": make_intent()})
        b, page, state, out = self._recover(
            lambda a, r, p: self._appt("has_confirmation_link", link_selector="#x"),
            active_window_fn=lambda: object(), state=state)
        self.assertEqual((out.action, out.reason, out.policy),
                         ("pause", "submission_unclear", "ENTER_RECHECK"))
        # 改签无 intent -> reschedule_current_unclear
        state = MemState({"route_state": dict(self.route_state),
                          "reschedule": {"current_appointment": self.official,
                                         "reschedules_remaining": 1}})
        b, page, state, out = self._recover(
            lambda a, r, p: self._appt("has_confirmation_link", link_selector="#x"),
            active_window_fn=lambda: object(), state=state, reschedule_enabled=True)
        self.assertEqual((out.action, out.reason, out.policy),
                         ("pause", "reschedule_current_unclear", "EXIT_ONLY"))

    def test_has_confirmation_link_open_once_and_recheck(self):
        state = MemState({"route_state": dict(self.route_state),
                          "official_booking": dict(self.official)})
        b, page, state, out = self._recover(
            lambda a, r, p: (self._appt("has_confirmation_link", link_selector="#link")
                             if a == "appointment_status" else self.conf),
            state=state,
            begin_results=[{"kind": "clicked"}],
            wait_results=[{"kind": "confirmation", "sample": self.conf}])
        self.assertEqual((out.action, out.mode), ("success", "existing"))
        begins = [c for c in page.calls if c[0] == "begin_action"]
        self.assertEqual(len(begins), 1)
        self.assertEqual(begins[0][1][0], "open_confirmation")
        self.assertEqual(begins[0][1][2], {"selector": "#link", "src": "appointment_status"})
        # link_selector None -> pick 仅 src
        state = MemState({"route_state": dict(self.route_state),
                          "official_booking": dict(self.official)})
        b, page, state, out = self._recover(
            lambda a, r, p: (self._appt("has_confirmation_link")
                             if a == "appointment_status" else self.conf),
            state=state,
            begin_results=[{"kind": "clicked"}],
            wait_results=[{"kind": "confirmation", "sample": self.conf}])
        self.assertEqual(out.action, "success")
        begins = [c for c in page.calls if c[0] == "begin_action"]
        self.assertEqual(begins[0][1][2], {"src": "appointment_status"})

    def test_has_confirmation_link_error_branches(self):
        cases = [
            ({"kind": "payment_gate"}, [], ("pause", "payment_gate")),
            ({"kind": "clicked"}, [{"kind": "challenge"}], ("manual", "challenge")),
            ({"kind": "clicked"}, [{"kind": "site_challenge"}], ("manual", "challenge")),
            ({"kind": "clicked"}, [{"kind": "blocked"}], ("pause", "blocked")),
            ({"kind": "clicked"}, [{"kind": "site_blocked"}], ("pause", "site_blocked")),
            (None, [], ("pause", "existing_status_unclear")),
        ]
        for begin_res, wait_res, expect in cases:
            state = MemState({"route_state": dict(self.route_state),
                              "official_booking": dict(self.official)})
            b, page, state, out = self._recover(
                lambda a, r, p: self._appt("has_confirmation_link", link_selector="#x"),
                state=state,
                begin_results=[begin_res] if begin_res is not None else [],
                wait_results=wait_res)
            self.assertEqual((out.action, out.reason), expect, (begin_res, wait_res))
        # begin BreakerError
        state = MemState({"route_state": dict(self.route_state)})
        b, page, state, out = self._recover(
            lambda a, r, p: self._appt("has_confirmation_link", link_selector="#x"),
            state=state, begin_results=[BreakerError("relay_down")])
        self.assertEqual((out.action, out.reason), ("pause", "egress_relay_down"))
        # begin PageNetworkError
        state = MemState({"route_state": dict(self.route_state)})
        b, page, state, out = self._recover(
            lambda a, r, p: self._appt("has_confirmation_link", link_selector="#x"),
            state=state, begin_results=[PageNetworkError("blocked", "b")])
        self.assertEqual((out.action, out.reason), ("pause", "blocked"))
        # wait raises BreakerError
        state = MemState({"route_state": dict(self.route_state)})
        b, page, state, out = self._recover(
            lambda a, r, p: self._appt("has_confirmation_link", link_selector="#x"),
            state=state, begin_results=[{"kind": "clicked"}],
            wait_results=[BreakerError("system_sleep")])
        self.assertEqual((out.action, out.reason, out.level),
                         ("pause", "system_sleep", "critical"))
        # wait raises RuntimeError -> indeterminate confirmation_open_error
        state = MemState({"route_state": dict(self.route_state)})
        b, page, state, out = self._recover(
            lambda a, r, p: self._appt("has_confirmation_link", link_selector="#x"),
            state=state, begin_results=[{"kind": "clicked"}],
            wait_results=[RuntimeError("x")])
        self.assertEqual(out.action, "pause")
        self.assertEqual(out.appointment_status["detail"], "confirmation_open_error")
        # wait returns calendar -> indeterminate confirmation_open_timeout
        state = MemState({"route_state": dict(self.route_state)})
        b, page, state, out = self._recover(
            lambda a, r, p: self._appt("has_confirmation_link", link_selector="#x"),
            state=state, begin_results=[{"kind": "clicked"}],
            wait_results=[{"kind": "calendar"}])
        self.assertEqual(out.appointment_status["detail"], "confirmation_open_timeout")

    def test_pending_reschedule_recover_success_and_pause(self):
        appt = {"post": POST, "date": "2027-02-01", "time_slot": "09:30",
                "reference": "OLD-REF-001", "members": ["TEST USER"]}
        intent = make_intent(action="reschedule", previous_reference="OLD-REF-001")
        conf_new = make_conf()
        events = []
        page = ScriptPage(events=events)
        def handler(a, r, p):
            if a == "appointment_status":
                return self._appt("indeterminate", detail="busy")
            return conf_new
        page.inspect_handler = handler
        adapter = LoggingAdapter(events, old_state="gone")
        state = MemState({"route_state": dict(self.route_state), "pending_intent": intent,
                          "reschedule": {"current_appointment": appt,
                                         "reschedules_remaining": 2}}, events=events)
        b = self.build(page=page, state=state, events=events, adapter=adapter,
                       reschedule_enabled=True)
        with mock.patch("usvisa_v3.booker.gates.classify_current", return_value=self.ready):
            out = b.recover(adapter=adapter)
        self.assertEqual((out.action, out.mode), ("success", "reschedule"))
        self.assertEqual(state.data["phase"], "done")
        self.assertEqual(state.data["reschedule"]["reschedules_remaining"], 1)
        self.assertEqual(state.data["reschedule"]["current_appointment"]["reference"], REF)
        self.assertEqual(out.confirmation["kind"], "confirmation")
        # old present -> pause reschedule_old_still_present，保留意图
        events = []
        page = ScriptPage(events=events)
        page.inspect_handler = handler
        adapter = LoggingAdapter(events, old_state="present")
        state = MemState({"route_state": dict(self.route_state), "pending_intent": intent,
                          "reschedule": {"current_appointment": appt,
                                         "reschedules_remaining": 2}}, events=events)
        b = self.build(page=page, state=state, events=events, adapter=adapter,
                       reschedule_enabled=True)
        with mock.patch("usvisa_v3.booker.gates.classify_current", return_value=self.ready):
            out = b.recover(adapter=adapter)
        self.assertEqual((out.action, out.reason), ("pause", "reschedule_old_still_present"))
        self.assertIsNotNone(state.data["pending_intent"])
        # old gone + new unverified -> critical old_gone_new_unconfirmed
        events = []
        page = ScriptPage(events=events)
        page.inspect_handler = lambda a, r, p: (self._appt("indeterminate", detail="busy")
                                                  if a == "appointment_status"
                                                  else {"kind": "unverified_confirmation"})
        adapter = LoggingAdapter(events, old_state="gone")
        state = MemState({"route_state": dict(self.route_state), "pending_intent": intent,
                          "reschedule": {"current_appointment": appt,
                                         "reschedules_remaining": 2}}, events=events)
        b = self.build(page=page, state=state, events=events, adapter=adapter,
                       reschedule_enabled=True)
        with mock.patch("usvisa_v3.booker.gates.classify_current", return_value=self.ready):
            out = b.recover(adapter=adapter)
        self.assertEqual((out.action, out.reason, out.level),
                         ("pause", "reschedule_old_gone_new_unconfirmed", "critical"))
        self.assertEqual(self.alerts.events[-1][0], "reschedule_old_gone_new_unconfirmed")

    def test_pending_reschedule_window_protected_link(self):
        intent = make_intent(action="reschedule", previous_reference="OLD-REF-001")
        state = MemState({"route_state": dict(self.route_state), "pending_intent": intent,
                          "reschedule": {"current_appointment": self.official,
                                         "reschedules_remaining": 1}})
        # 第一次 has_confirmation_link + 活跃窗口 在通用分支即返回 submission_unclear EXIT_ONLY
        b, page, state, out = self._recover(
            lambda a, r, p: self._appt("has_confirmation_link", link_selector="#x"),
            active_window_fn=lambda: object(), state=state, reschedule_enabled=True)
        self.assertEqual((out.action, out.reason, out.policy),
                         ("pause", "submission_unclear", "EXIT_ONLY"))
        self.assertFalse([c for c in page.calls if c[0] == "begin_action"])

    def test_recover_status_from_confirmation_sample_variants(self):
        b = self.build(page=ScriptPage())
        s = b._status_from_confirmation_sample(self.conf)
        self.assertEqual((s["status"], s["confirmation"]["reference"]), ("confirmed", REF))
        s = b._status_from_confirmation_sample({"kind": "route_mismatch"})
        self.assertEqual((s["status"], s["confirmation_issue"]), ("indeterminate", "route_mismatch"))
        s = b._status_from_confirmation_sample({"kind": "route_unverified", "detail": "d"})
        self.assertEqual((s["status"], s["confirmation_issue"], s["detail"]),
                         ("indeterminate", "route_unverified", "d"))
        s = b._status_from_confirmation_sample(None)
        self.assertEqual((s["status"], s["detail"]), ("indeterminate", "confirmation_unavailable"))
        s = b._status_from_confirmation_sample({"kind": "calendar"})
        self.assertEqual((s["status"], s["detail"]), ("indeterminate", "calendar"))


if __name__ == "__main__":
    unittest.main()
