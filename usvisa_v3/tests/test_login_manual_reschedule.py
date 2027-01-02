"""登录状态机、人工验证门与改签适配器/统一结果评估离线测试。"""
from __future__ import annotations

import tempfile
import unittest
from datetime import datetime, timedelta
from types import SimpleNamespace

from usvisa_v3 import login
from usvisa_v3.browser import PageNetworkError
from usvisa_v3.filter import Rule
from usvisa_v3.login import (
    LOGIN_WAIT_SECONDS, TERMS_LEAVE_WAIT_SECONDS, TERMS_SUBMIT_WAIT_SECONDS,
    LoginMachine, LoginOutcome, TermsState, match_kba_answer, normalize_question,
    otp_hints_from_config,
)
from usvisa_v3.manual import (
    ManualController, ManualPoll, format_countdown, manual_kind_from_login_sample,
)
from usvisa_v3.releases import CHINA, Release
from usvisa_v3.reschedule import (
    ProbeConfiguredAdapter, RescheduleOutcome, VerifyResult, appointment_matches,
    bootstrap_or_compare, evaluate_reschedule_outcome, read_new_confirmation,
    validate_appointment, _compare_confirmation,
)
from usvisa_v3.tests.fakes import (
    FakeAlertSink, FakeMonotonic, FakePage, FakeRescheduleAdapter, FakeServerClock,
    FakeState, make_config, make_rule,
)


def _cfg(tmp, **kwargs):
    cfg, _, _ = make_config(tmp, **kwargs)
    return cfg


class KbaMatcherTests(unittest.TestCase):
    def test_normalize_and_exact_unique(self):
        self.assertEqual(normalize_question("  Your Birth City?？ "), "your birth city")
        qa = {"Your Birth City?": "BEIJING"}
        self.assertEqual(match_kba_answer(qa, "your birth city"), "BEIJING")
        self.assertEqual(match_kba_answer(qa, "  YOUR BIRTH CITY？"), "BEIJING")

    def test_duplicate_question_conflicting_answers_none(self):
        qa = {"你的出生城市": "A", "你的出生城市？": "B"}
        self.assertIsNone(match_kba_answer(qa, "你的出生城市"))

    def test_unique_substring_and_no_single_fallback(self):
        qa = {"你的出生城市": "BEIJING"}
        self.assertEqual(match_kba_answer(qa, "请问你的出生城市是什么"), "BEIJING")
        self.assertEqual(match_kba_answer(qa, "出生城市"), "BEIJING")
        self.assertIsNone(match_kba_answer(qa, "请输入母亲姓名"))
        # 即使答案表只有一条，未命中也不兜底
        self.assertIsNone(match_kba_answer({"问题A": "X"}, "完全不同的问题"))

    def test_multiple_substring_hits_none_and_empty_answer(self):
        qa = {"父亲姓名": "A", "母亲姓名": "B"}
        self.assertIsNone(match_kba_answer(qa, "父亲姓名和母亲姓名"))
        self.assertIsNone(match_kba_answer({"你的出生城市": ""}, "你的出生城市"))
        self.assertIsNone(match_kba_answer({}, "任意"))

    def test_otp_hints_from_config(self):
        cfg = SimpleNamespace(probes={4: {"observations": {"login_gate_hints": {"otp": ["#otp", " ", 3]}}}})
        self.assertEqual(otp_hints_from_config(cfg), ["#otp"])
        cfg2 = SimpleNamespace(probes={4: {"observations": {"login_gate_hints": {"otp": "#otp2"}}}})
        self.assertEqual(otp_hints_from_config(cfg2), ["#otp2"])
        cfg3 = SimpleNamespace(probes={4: {"observations": {"login_gate_hints": {"otp": 5}}}})
        self.assertEqual(otp_hints_from_config(cfg3), [])
        self.assertEqual(otp_hints_from_config(SimpleNamespace(probes={})), [])


class LoginMachineTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = _cfg(self.tmp.name)
        self.page = FakePage()
        self.now = 100.0
        self.events = []
        self.logs = []
        self.machine = LoginMachine(
            self.page, self.cfg, event_fn=lambda k, d: self.events.append((k, d)),
            log_fn=lambda lv, m: self.logs.append((lv, m)),
            mono=lambda: self.now,
        )
        self.raw_cfg = self.cfg
        # 配置安全答案用于 KBA 匹配
        self.cfg.security_answers.clear()
        self.cfg.security_answers.update({"你的出生城市": "BEIJING", "母亲姓名": "ZHANG"})

    def tearDown(self):
        self.tmp.cleanup()

    def _decision(self, kind, **fields):
        sample = {"kind": kind, **fields}
        return sample

    def test_inspect_payload_includes_otp_hints_only_when_configured(self):
        self.page.login_results = [{"kind": "login_form"}]
        self.assertEqual(self.machine.inspect(), {"kind": "login_form"})
        call = [c for c in self.page.calls if c[0] == "login_action"][-1]
        self.assertEqual(call[1][0], "inspect")
        self.assertEqual(call[1][1], {})
        self.cfg.probes[4] = {"observations": {"login_gate_hints": {"otp": ["#otp"]}}}
        m2 = LoginMachine(self.page, self.cfg)
        self.page.login_results = [{"kind": "login_form"}]
        m2.inspect()
        call2 = [c for c in self.page.calls if c[0] == "login_action"][-1]
        self.assertEqual(call2[1][1], {"otp_hints": ["#otp"]})
        self.page.login_results = [{"kind": "terms"}]
        self.page.login_action("inspect_terms", {"otp_hints": ["#otp"]})
        call3 = [c for c in self.page.calls if c[0] == "login_action"][-1]
        self.assertEqual(call3[1][0], "inspect_terms")

    def test_dispatch_simple_kinds(self):
        self.page.login_results = [{"kind": "blocked"}]
        self.assertEqual(self.machine.step().outcome.reason, "blocked")
        self.machine.phase = "dispatch"
        self.page.login_results = [{"kind": "password_change"}]
        self.assertEqual(self.machine.step().outcome.reason, "password_change")
        for kind in ("home", "schedule"):
            self.machine.phase = "dispatch"
            self.page.login_results = [{"kind": kind, "authenticated": True}]
            self.assertEqual(self.machine.step().outcome.kind, "authenticated")
        for kind in ("cf_challenge", "atlas_captcha", "email_otp"):
            self.machine.phase = "dispatch"
            self.page.login_results = [{"kind": kind}]
            dec = self.machine.step()
            self.assertEqual((dec.outcome.kind, dec.outcome.reason), ("manual", kind))

    def test_dispatch_login_landing_navigates_and_challenge_fatal(self):
        self.machine.phase = "dispatch"
        self.page.login_results = [{"kind": "login_landing"}]
        self.page.get_results = [{"kind": "ready", "page_kind": "sign_in"}]
        dec = self.machine.step()
        self.assertEqual(dec.outcome.kind, "wait")
        get_calls = [c for c in self.page.calls if c[0] == "get"]
        self.assertEqual(get_calls[-1][1][0], login.SIGNIN_URL)
        self.assertEqual(get_calls[-1][1][1], "signin")
        self.assertEqual(get_calls[-1][2]["deadline"], 20.0)

        self.machine.phase = "dispatch"
        self.page.login_results = [{"kind": "login_landing"}]
        self.page.get_results = [{"kind": "challenge"}]
        dec = self.machine.step()
        self.assertEqual((dec.outcome.kind, dec.outcome.reason), ("manual", "cf_challenge"))

        self.machine.phase = "dispatch"
        self.page.login_results = [{"kind": "login_landing"}]
        self.page.get_results = [PageNetworkError("blocked", "x")]
        dec = self.machine.step()
        self.assertEqual((dec.outcome.kind, dec.outcome.reason), ("fatal", "first_screen_blocked"))

        self.machine.phase = "dispatch"
        self.page.login_results = [{"kind": "login_landing"}]
        self.page.get_results = [PageNetworkError("timeout", "new_document_not_observed")]
        dec = self.machine.step()
        self.assertEqual((dec.outcome.kind, dec.outcome.reason), ("fatal", "first_screen_network_error"))

    def test_fill_credentials_branches(self):
        self.machine.phase = "dispatch"
        self.page.login_results = [
            {"kind": "login_form"},
            {"kind": "clicked"},
        ]
        dec = self.machine.step()
        self.assertEqual(dec.outcome.kind, "wait")
        self.assertEqual(self.machine.phase, "wait_login")
        self.assertEqual(self.machine.wait_started_mono, 100.0)
        fill_call = [c for c in self.page.calls if c[0] == "login_action"][-1]
        self.assertEqual(fill_call[1][0], "fill_credentials")
        self.assertEqual(fill_call[1][1]["username"], self.cfg.username)
        self.assertEqual(fill_call[1][1]["password"], self.cfg.password)

        self.machine.phase = "dispatch"
        self.page.login_results = [{"kind": "login_form"}, {"kind": "mismatch"}]
        self.assertEqual(self.machine.step().outcome.reason, "credential_mismatch")

        for reason, expect in (("captcha", "atlas_captcha"), ("otp", "email_otp"),
                               ("challenge", "cf_challenge"), ("other", "cf_challenge")):
            self.machine.phase = "dispatch"
            self.page.login_results = [{"kind": "login_form"},
                                       {"kind": "manual_needed", "reason": reason}]
            dec = self.machine.step()
            self.assertEqual((dec.outcome.kind, dec.outcome.reason), ("manual", expect))

        self.machine.phase = "dispatch"
        self.page.login_results = [{"kind": "login_form"}, None]
        self.assertEqual(self.machine.step().outcome.reason, "login_stalled")
        self.machine.phase = "dispatch"
        self.page.login_results = [{"kind": "login_form"}, {"kind": "changed"}]
        self.assertEqual(self.machine.step().outcome.kind, "wait")

    def test_wait_login_errors_timeout_and_redispatch(self):
        self.machine.phase = "wait_login"
        self.machine.wait_started_mono = 100.0
        self.now = 110.0
        self.page.login_results = [{"kind": "login_form", "error_kind": "credentials"}]
        dec = self.machine.step()
        self.assertEqual(dec.outcome.reason, "login_rejected_credentials")
        self.assertEqual(dec.outcome.policy, "EXIT_ONLY")

        self.machine.phase = "wait_login"
        self.machine.wait_started_mono = 100.0
        self.now = 100.0 + LOGIN_WAIT_SECONDS + 1
        self.page.login_results = [{"kind": "login_form"}]
        self.assertEqual(self.machine.step().outcome.reason, "login_stalled")
        self.page.login_results = [None]
        self.assertEqual(self.machine.step().outcome.reason, "login_stalled")
        self.page.login_results = [{"kind": "loading"}]
        self.assertEqual(self.machine.step().outcome.reason, "login_stalled")

        # 新 kind 重新分派
        self.machine.phase = "wait_login"
        self.machine.wait_started_mono = 100.0
        self.now = 105.0
        self.page.login_results = [{"kind": "home", "authenticated": True}]
        dec = self.machine.step()
        self.assertEqual(dec.outcome.kind, "authenticated")

    def test_step_loading_stalled_after_60s(self):
        self.machine.phase = "dispatch"
        self.now = 100.0
        self.page.login_results = [None]
        self.assertEqual(self.machine.step().outcome.kind, "wait")
        self.now = 100.0 + 61.0
        self.page.login_results = [None]
        self.assertEqual(self.machine.step().outcome.reason, "login_stalled")
        self.machine.phase = "dispatch"
        self.machine._loading_since = None
        self.now = 200.0
        self.page.login_results = [{"kind": "unknown"}]
        self.assertEqual(self.machine.step().outcome.kind, "wait")
        self.now = 200.0 + 61.0
        self.page.login_results = [{"kind": "loading"}]
        self.assertEqual(self.machine.step().outcome.reason, "login_stalled")

    def test_kba_success_mismatch_changed_and_errors(self):
        kba_sample = {"kind": "kba", "kba": [
            {"n": "1", "q": "你的出生城市？", "has_value": False},
            {"n": "2", "q": "母亲姓名", "has_value": False},
        ]}
        self.machine.phase = "dispatch"
        self.page.login_results = [kba_sample, {"kind": "clicked"}]
        dec = self.machine.step()
        self.assertEqual(dec.outcome.kind, "wait")
        self.assertEqual(self.machine.phase, "wait_login")
        submit_call = [c for c in self.page.calls if c[0] == "login_action"][-1]
        self.assertEqual(submit_call[1][0], "submit_kba")
        self.assertEqual(submit_call[1][1]["answers"],
                         [{"n": "1", "answer": "BEIJING"}, {"n": "2", "answer": "ZHANG"}])
        # 日志/事件不含答案
        self.assertNotIn("BEIJING", repr(self.logs) + repr(self.events))
        self.assertNotIn("ZHANG", repr(self.logs) + repr(self.events))

        self.machine.reset_retry()
        self.page.login_results = [kba_sample, {"kind": "mismatch"}]
        self.assertEqual(self.machine.step().outcome.reason, "kba_prefilled_conflict")

        self.machine.reset_retry()
        self.page.login_results = [kba_sample, {"kind": "changed"}]
        dec = self.machine.step()
        self.assertEqual(dec.outcome.kind, "wait")
        self.assertEqual(self.machine.phase, "dispatch")
        self.assertTrue(self.machine._kba_redraw_used)
        self.page.login_results = [kba_sample, {"kind": "changed"}]
        self.assertEqual(self.machine.step().outcome.reason, "kba_rejected")

        self.machine.reset_retry()
        self.page.login_results = [{"kind": "kba", "kba_error": True, "kba": kba_sample["kba"]}]
        self.assertEqual(self.machine.step().outcome.reason, "kba_rejected")

        self.machine.reset_retry()
        self.page.login_results = [{"kind": "kba", "kba": [{"n": "1", "q": "陌生问题" * 30}]}]
        dec = self.machine.step()
        self.assertEqual(dec.outcome.reason, "kba_unmatched")
        logs_text = repr(self.logs)
        self.assertNotIn("BEIJING", logs_text)
        # 只打印题目前 40 字
        self.assertTrue(any("KBA 未匹配" in m and len(m) < 70 for _, m in self.logs))

        self.machine.reset_retry()
        self.page.login_results = [{"kind": "kba", "kba": []}]
        self.assertEqual(self.machine.step().outcome.kind, "wait")
        self.machine.reset_retry()
        self.page.login_results = [kba_sample, None]
        self.assertEqual(self.machine.step().outcome.reason, "kba_rejected")

    def _enter_terms(self, now=100.0):
        self.machine.phase = "dispatch"
        self.now = now
        self.page.login_results = [{"kind": "terms"}]
        dec = self.machine.step()
        self.assertEqual(dec.outcome.kind, "wait")
        self.assertEqual(self.machine.phase, "terms_check")

    def test_terms_check_clicks_each_box_max_three_times(self):
        self._enter_terms()
        terms_sample = {"kind": "terms", "terms": {"checkboxes": [
            {"selector": "#terms-conditions-confirmation", "checked": False},
            {"selector": "#confidentiality-agreement", "checked": False},
        ], "submit_enabled": False}}
        self.page.login_results = [terms_sample] * 4
        self.page.real_click_results = []
        for i in range(3):
            dec = self.machine.step()
            self.assertEqual(dec.outcome.kind, "wait")
        self.assertEqual(self.machine.terms.click_attempts["#terms-conditions-confirmation"], 3)
        clicks = [c for c in self.page.calls if c[0] == "real_click"]
        self.assertEqual(len(clicks), 3)
        self.assertTrue(all(c[1][0] == "#terms-conditions-confirmation" for c in clicks))
        dec = self.machine.step()
        self.assertEqual(dec.outcome.reason, "terms_failed")

    def test_terms_check_challenge_manual_and_dispatch_other(self):
        self._enter_terms()
        self.page.login_results = [{"kind": "cf_challenge"}]
        self.assertEqual(self.machine.step().outcome.reason, "cf_challenge")
        self._enter_terms()
        self.page.login_results = [{"kind": "home", "authenticated": True}]
        self.assertEqual(self.machine.step().outcome.kind, "authenticated")
        self._enter_terms()
        self.page.login_results = [{"kind": "blocked"}]
        self.assertEqual(self.machine.step().outcome.reason, "blocked")
        for kind in ("atlas_captcha", "email_otp"):
            self._enter_terms()
            self.page.login_results = [{"kind": kind}]
            self.assertEqual(self.machine.step().outcome.reason, kind)

    def test_terms_wait_submit_uses_inspect_terms_and_timeouts(self):
        self._enter_terms(now=100.0)
        checked = {"kind": "terms", "terms": {"checkboxes": [
            {"selector": "#terms-conditions-confirmation", "checked": True},
            {"selector": "#confidentiality-agreement", "checked": True},
        ], "submit_enabled": False}}
        self.page.login_results = [checked]
        self.machine.step()
        self.assertEqual(self.machine.terms.phase, "wait_submit")
        self.assertEqual(self.machine.phase, "terms_check")
        self.terms = self.machine.terms
        # 等待按钮可用：由 inspect_terms 读取
        self.now = 110.0
        self.page.login_results = [checked]
        dec = self.machine.step()
        self.assertEqual(dec.outcome.kind, "wait")
        last_login_call = [c for c in self.page.calls if c[0] == "login_action"][-1]
        self.assertEqual(last_login_call[1][0], "inspect_terms")
        # 45 秒超时
        self.now = 100.0 + TERMS_SUBMIT_WAIT_SECONDS + 1
        self.page.login_results = [checked]
        self.assertEqual(self.machine.step().outcome.reason, "terms_failed")
        # 按钮可用 -> real_click #submit-agreement -> wait_leave
        self.machine.terms = TermsState(phase="wait_submit", entered_mono=100.0)
        self.machine.phase = "terms_check"
        self.now = 105.0
        enabled = {"kind": "terms", "terms": {**checked["terms"], "submit_enabled": True}}
        self.page.login_results = [enabled]
        self.page.real_click_results = [True]
        dec = self.machine.step()
        self.assertEqual(dec.outcome.kind, "wait")
        self.assertEqual(self.machine.terms.phase, "wait_leave")
        self.assertEqual(self.machine.terms.submit_started_mono, 105.0)
        click = [c for c in self.page.calls if c[0] == "real_click"][-1]
        self.assertEqual(click[1][0], "#submit-agreement")
        # 点击失败
        self.machine.terms = TermsState(phase="wait_submit", entered_mono=100.0, submit_started_mono=None)
        self.machine.phase = "terms_check"
        self.page.login_results = [enabled]
        self.page.real_click_results = [False]
        self.assertEqual(self.machine.step().outcome.reason, "terms_failed")

    def test_terms_wait_leave_timeout_manual_and_leave(self):
        self._enter_terms(now=100.0)
        self.machine.terms.phase = "wait_leave"
        self.machine.terms.submit_started_mono = 100.0
        self.machine.phase = "terms_wait"
        self.now = 100.0 + TERMS_LEAVE_WAIT_SECONDS + 1
        self.page.login_results = [{"kind": "terms"}]
        self.assertEqual(self.machine.step().outcome.reason, "terms_failed")

        self.machine.terms = TermsState(phase="wait_leave", submit_started_mono=100.0)
        self.machine.phase = "terms_wait"
        self.now = 110.0
        self.page.login_results = [{"kind": "terms"}]
        self.assertEqual(self.machine.step().outcome.kind, "wait")
        self.page.login_results = [{"kind": "atlas_captcha"}]
        self.assertEqual(self.machine.step().outcome.reason, "atlas_captcha")
        self.machine.phase = "terms_wait"
        self.machine.terms = TermsState(phase="wait_leave", submit_started_mono=100.0)
        self.page.login_results = [{"kind": "home", "authenticated": True}]
        dec = self.machine.step()
        self.assertEqual(dec.outcome.kind, "authenticated")
        # None 超时
        self.machine.phase = "terms_wait"
        self.machine.terms = TermsState(phase="wait_leave", submit_started_mono=100.0)
        self.now = 100.0 + 61.0
        self.page.login_results = [None]
        self.assertEqual(self.machine.step().outcome.reason, "terms_failed")

    def test_terms_check_no_boxes_go_wait_submit(self):
        self._enter_terms()
        self.page.login_results = [{"kind": "terms", "terms": {"checkboxes": [], "submit_enabled": False}}]
        self.machine.step()
        self.assertEqual(self.machine.phase, "terms_check")
        self.assertEqual(self.machine.terms.phase, "wait_submit")
        self.page.login_results = [{"kind": "terms", "terms": {"checkboxes": [], "submit_enabled": True}}]
        self.page.real_click_results = [True]
        self.machine.step()
        self.assertEqual(self.machine.terms.phase, "wait_leave")

    def test_disconnect_retry(self):
        self.assertIsNone(self.machine.disconnect_retry({"kind": "calendar"}))
        self.assertIsNone(self.machine.disconnect_retry(None))
        self.assertEqual(self.machine.disconnect_retry({"kind": "login_form", "error_kind": "credentials"}).outcome.reason,
                         "login_rejected_credentials")
        self.assertEqual(self.machine.disconnect_retry({"kind": "login_form", "captcha": {"present": True}}).outcome.reason,
                         "atlas_captcha")
        self.assertEqual(self.machine.disconnect_retry({"kind": "login_form", "otp": {"present": True}}).outcome.reason,
                         "email_otp")
        # 首次干净登录页 -> 自动重试一次
        self.page.login_results = [{"kind": "clicked"}]
        dec = self.machine.disconnect_retry({"kind": "login_form"}, now=50.0)
        self.assertEqual(dec.outcome.kind, "wait")
        self.assertTrue(self.machine.login_retry_used)
        self.assertEqual(self.machine.phase, "wait_login")
        self.assertEqual(self.machine.wait_started_mono, 50.0)
        # 第二次（未重置）暂停
        dec2 = self.machine.disconnect_retry({"kind": "login_form"}, now=51.0)
        self.assertEqual(dec2.outcome.reason, "login_stalled")
        # 冲突 -> credential_mismatch
        self.machine.reset_retry()
        self.page.login_results = [{"kind": "mismatch"}]
        self.assertEqual(self.machine.disconnect_retry({"kind": "login_form"}, now=52.0).outcome.reason,
                         "credential_mismatch")
        self.machine.reset_retry()
        self.assertFalse(self.machine.login_retry_used)
        self.assertIsInstance(self.machine.terms, TermsState)

    def test_wait_login_url_change_resets_timeout_and_logs_progress(self):
        logs = []

        class _Raw:
            url = "https://atlasauth.b2clogin.com/sign_in"

            def title(self):
                return "Sign In"

        self.page.raw_page = _Raw()
        self.machine = LoginMachine(
            self.page, self.cfg,
            log_fn=lambda lv, msg: logs.append((lv, msg)),
            mono=lambda: self.now,
        )
        self.now = 100.0
        self.machine._enter_wait_login("kba", self.now)
        self.page.login_results = [None, None, None, {"kind": "home", "authenticated": True}]

        # 10s 后打印周期性等待进度
        self.now = 110.0
        self.assertEqual(self.machine.step().outcome.kind, "wait")
        self.assertTrue(any("等待页面响应" in msg for _, msg in logs))

        # 50s 时页面已跳到主页：重置超时计时并立刻打跳转日志
        self.now = 150.0
        self.page.raw_page.url = "https://www.usvisascheduling.com/zh-CN/"
        self.page.raw_page.title = lambda: "签证申请首页"
        self.assertEqual(self.machine.step().outcome.kind, "wait")
        self.assertEqual(self.machine.wait_started_mono, 150.0)
        self.assertTrue(any("页面已跳转至 https://www.usvisascheduling.com/zh-CN/" in msg for _, msg in logs))

        # 185s（距初始提交已 85s，但距跳转仅 35s < 60s）不应误判 login_stalled
        self.now = 185.0
        self.assertEqual(self.machine.step().outcome.kind, "wait")

        # 首页就绪 -> authenticated
        self.now = 186.0
        self.assertEqual(self.machine.step().outcome.kind, "authenticated")

    def test_resume_and_reset(self):
        self.machine.login_retry_used = True
        self.page.login_results = [{"kind": "home", "authenticated": True}]
        out = self.machine.resume(None, now=10.0)
        self.assertEqual(out.kind, "authenticated")
        self.machine.terms = TermsState(phase="wait_leave", submit_started_mono=1.0)
        self.machine.reset_terms()
        self.assertEqual(self.machine.terms.phase, "check")


class ManualTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = _cfg(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_format_countdown_templates(self):
        now = datetime(2027, 1, 1, 8, 0, tzinfo=CHINA)
        rel = Release(at=datetime(2027, 1, 1, 8, 15, 30, tzinfo=CHINA), post="上海")
        self.assertEqual(format_countdown(now, rel, posts=["上海"]),
                         "距放号（上海 08:15）还有 15 分 30 秒")
        # UTC 时间应转为北京时间
        utc_at = datetime(2027, 1, 1, 0, 5, 0, tzinfo=CHINA).astimezone(
            now.tzinfo) if False else datetime(2026, 12, 31, 23, 5, tzinfo=CHINA)
        self.assertEqual(format_countdown(datetime(2026, 12, 31, 23, 0, tzinfo=CHINA),
                                          Release(at=utc_at, post="北京"), posts=["北京"]),
                         "距放号（北京 23:05）还有 5 分 0 秒")
        self.assertEqual(format_countdown(now, None, posts=[]), "距下次放号还有 --")
        # 已过 release 回退到下次放号
        past = Release(at=now - timedelta(seconds=5), post="上海")
        overrides = {"上海": ((0, 8, 30),)}  # 周一 08:30
        text = format_countdown(datetime(2027, 1, 4, 8, 0, tzinfo=CHINA), past,
                                posts=["上海"], overrides=overrides)
        self.assertEqual(text, "距下次放号还有 30 分 0 秒")

    def _make_controller(self, login_sample=None, calendar_sample=None):
        self.page = FakePage()
        if self.page.login_action is not None:
            pass
        class Status:
            def __init__(self):
                self.states = []
                self.updates = []
            def set_state(self, state, **fields):
                self.states.append((state, fields))
            def update(self, **fields):
                self.updates.append(fields)
        class Evidence:
            def __init__(self):
                self.writes = []
            def write_page(self, name, text):
                self.writes.append((name, text))
        self.status = Status()
        self.alerts = FakeAlertSink()
        self.evidence = Evidence()
        self.clock = FakeServerClock(datetime(2027, 1, 1, 8, 0, tzinfo=CHINA))
        self.events = []
        self.mono = FakeMonotonic(100.0)
        self.page.login_results = [login_sample] if login_sample is not None else [None]
        self.page.calendar_results = [calendar_sample] if calendar_sample is not None else [None]
        self.ctrl = ManualController(
            self.cfg, self.page, status=self.status, alerts=self.alerts,
            evidence=self.evidence, clock=self.clock, mono=self.mono, sleep=lambda s: None,
            event_fn=lambda k, d: self.events.append((k, d)),
        )
        return self.ctrl

    def test_enter_refresh_leave(self):
        ctrl = self._make_controller()
        rel = Release(at=datetime(2027, 1, 1, 8, 15, tzinfo=CHINA), post="上海")
        msg = ctrl.enter("cf_challenge", release=rel)
        self.assertIn("人工验证", msg)
        # 告警/通知消息不再携带倒计时（重复提醒引用同一消息，倒计时不刷新会误导）；
        # 实时倒计时由 status.detail 携带
        self.assertNotIn("距放号", msg)
        state0, fields0 = self.status.states[-1]
        self.assertEqual(fields0["detail"], f"Cloudflare 安全验证（距放号（上海 08:15）还有 15 分 0 秒）")
        self.assertTrue(ctrl.active)
        self.assertEqual(self.events[-1][0], "manual_entered")
        self.assertTrue(any(c[0] == "bring_to_front" for c in self.page.calls))
        state, fields = self.status.states[-1]
        self.assertEqual(state, "MANUAL_WAIT")
        self.assertEqual(fields["manual_reason"], "cf_challenge")
        self.assertIn("manual_since", fields)
        self.assertIn("last_error", fields)
        ev = self.alerts.events[-1]
        self.assertEqual(ev[0], "manual:cf_challenge")
        self.assertEqual(ev[1], "strong")
        self.assertTrue(ev[3].get("repeat"))
        self.assertTrue(ev[3].get("defer"))
        self.assertEqual(self.evidence.writes[-1][0], "manual-wait.txt")
        self.assertNotIn("TEST USER", self.evidence.writes[-1][1])
        # 再次进入视为新的门，重新置前
        ctrl.enter("cf_challenge", release=rel)
        self.assertEqual(sum(1 for c in self.page.calls if c[0] == "bring_to_front"), 2)
        text = ctrl.refresh_message(release=rel)
        self.assertIn("距放号", text)
        self.assertEqual(self.status.updates[-1]["detail"], text)
        ctrl.leave()
        self.assertFalse(ctrl.active)
        self.assertEqual(self.alerts.resolved, ["manual:cf_challenge"])
        self.assertEqual(self.events[-1][0], "manual_resumed")
        ctrl.leave()  # 幂等
        self.assertEqual(self.alerts.resolved, ["manual:cf_challenge"])
        self.assertEqual(ctrl.refresh_message(), "")

    def test_action_guides_and_page_context_hint(self):
        from usvisa_v3.manual import describe_manual_action, describe_pause_action, page_context_hint

        self.assertIn("Cloudflare", describe_manual_action("first_screen_challenge"))
        self.assertIn("图形验证码", describe_manual_action("atlas_captcha"))
        self.assertIn("邮箱", describe_manual_action("email_otp"))

        paused = describe_pause_action("existing_status_unclear", "empty_state_uncalibrated")
        self.assertIn("portal_templates", paused)
        self.assertIn("empty_state_uncalibrated", paused)

        unclear_exit = describe_pause_action("existing_status_unclear", "", policy="EXIT_ONLY")
        self.assertNotIn("recheck", unclear_exit)

        sub_recheck = describe_pause_action("submission_unclear", "", policy="ENTER_RECHECK")
        self.assertIn("recheck", sub_recheck)

        payment = describe_pause_action("payment_gate", "")
        self.assertIn("缴费", payment)

        fallback = describe_pause_action("custom_pause", "自定义报错", policy="ENTER_RECHECK")
        self.assertIn("自定义报错", fallback)
        self.assertIn("recheck", fallback)

        class _Raw:
            url = "https://www.usvisascheduling.com/zh-CN/schedule/"
            def title(self):
                return "申请人安排预约"

        class _Page:
            raw_page = _Raw()

        hint = page_context_hint(_Page())
        self.assertIn("https://www.usvisascheduling.com/zh-CN/schedule/", hint)
        self.assertIn("申请人安排预约", hint)
        self.assertEqual(page_context_hint(None), "")

    def test_poll_branches(self):
        rule = make_rule()

        def poll_with(login_kind, cal_kind=None, cal_exc=None):
            ctrl = self._make_controller(login_sample={"kind": login_kind})
            class LM:
                def inspect(self_inner):
                    return {"kind": login_kind}
            def inspect_cal(rule_arg):
                if cal_exc is not None:
                    raise cal_exc
                return {"kind": cal_kind}
            return ctrl.poll(login_machine=LM(), inspect_calendar=inspect_cal, rule=rule)

        for kind in ("cf_challenge", "atlas_captcha", "email_otp", "challenge"):
            p = poll_with(kind)
            self.assertEqual((p.kind, p.reason), ("manual", kind))
        p = poll_with("blocked")
        self.assertEqual(p.kind, "paused")
        for kind in ("login_form", "kba", "terms", "home", "schedule", "login_landing"):
            self.assertEqual(poll_with(kind).kind, "recovered_login", kind)

        p = poll_with("loading", "challenge")
        self.assertEqual(p.kind, "manual")
        p = poll_with("loading", "site_challenge")
        self.assertEqual((p.kind, p.reason), ("manual", "site_challenge"))
        for kind in ("calendar", "empty", "confirmation", "unverified_confirmation",
                     "route_mismatch", "route_unverified", "wrong_group", "post_missing"):
            p = poll_with("loading", kind)
            self.assertEqual((p.kind, p.reason), ("recovered_calendar", kind), kind)
        self.assertEqual(poll_with("loading", "access").kind, "access")
        for lkind in ("cf_challenge", "atlas_captcha", "email_otp"):
            p = poll_with(lkind, "access")
            self.assertEqual((p.kind, p.reason), ("manual", lkind))
        self.assertEqual(poll_with("loading", "blocked").kind, "paused")
        for kind in ("site_blocked", "site_rate_limited", "site_network_error",
                     "site_unavailable", "payment_gate"):
            self.assertEqual(poll_with("loading", kind).kind, "paused", kind)
        self.assertEqual(poll_with("loading", "unknown").kind, "waiting")
        # 日历 inspect 异常吞掉 -> waiting
        self.assertEqual(poll_with("loading", cal_exc=RuntimeError("boom")).kind, "waiting")
        # 无 login 样本且日历正常 -> 按日历分支
        ctrl = self._make_controller(login_sample={"kind": "loading"})
        p = ctrl.poll(inspect_calendar=lambda r: {"kind": "calendar"}, rule=rule)
        self.assertEqual(p.kind, "recovered_calendar")
        # login_machine.inspect 优先
        class LM:
            def inspect(self):
                return {"kind": "cf_challenge"}
        ctrl = self._make_controller(login_sample={"kind": "loading"})
        self.page.calendar_results = []
        p = ctrl.poll(login_machine=LM(), inspect_calendar=lambda rule: {"kind": "calendar"}, rule=make_rule())
        self.assertEqual(p.kind, "manual")
        self.assertEqual(self.page.calendar_results, [])

    def test_challenge_url_reload_logged_without_js(self):
        class _RawTab:
            def __init__(self, url, title):
                self.url = url
                self.title = title

        class _FailIfCalledLM:
            def inspect(self):
                raise AssertionError("should not inject JS during active CF challenge")

        logs = []
        events = []
        ctrl = self._make_controller()
        ctrl._log = lambda level, msg: logs.append((level, msg))
        ctrl._event = lambda kind, data: events.append((kind, data))
        self.page.raw = _RawTab("https://www.usvisascheduling.com/zh-CN/SignIn", "Just a moment...")
        ctrl.enter("cf_challenge", "Cloudflare 安全验证")
        logs.clear()
        events.clear()

        # Same URL -> stays manual, no reload logged, no JS injected
        p = ctrl.poll(login_machine=_FailIfCalledLM())
        self.assertEqual(p.kind, "manual")
        self.assertEqual(ctrl.challenge_reloads, 0)
        self.assertEqual(logs, [])

        # First Cloudflare redirect with __cf_chl_rt_tk -> INFO log
        self.page.raw.url = "https://www.usvisascheduling.com/zh-CN/SignIn?__cf_chl_rt_tk=tok1"
        p = ctrl.poll(login_machine=_FailIfCalledLM())
        self.assertEqual(p.kind, "manual")
        self.assertEqual(ctrl.challenge_reloads, 1)
        self.assertEqual(logs[-1][0], "INFO")
        self.assertIn("第 1 次", logs[-1][1])
        self.assertEqual(events[-1][0], "manual_challenge_reload")

        # Second reload -> INFO log (below threshold 3)
        self.page.raw.url = "https://www.usvisascheduling.com/zh-CN/SignIn?__cf_chl_rt_tk=tok2"
        p = ctrl.poll(login_machine=_FailIfCalledLM())
        self.assertEqual(p.kind, "manual")
        self.assertEqual(ctrl.challenge_reloads, 2)
        self.assertEqual(logs[-1][0], "INFO")
        self.assertIn("第 2 次", logs[-1][1])

        # Third reload -> WARNING suggesting IP / environment check
        self.page.raw.url = "https://www.usvisascheduling.com/zh-CN/SignIn?__cf_chl_rt_tk=tok3"
        p = ctrl.poll(login_machine=_FailIfCalledLM())
        self.assertEqual(p.kind, "manual")
        self.assertEqual(ctrl.challenge_reloads, 3)
        self.assertEqual(logs[-1][0], "WARNING")
        self.assertIn("第 3 次", logs[-1][1])
        self.assertIn("换新 IP", logs[-1][1])

    def test_manual_kind_from_login_sample(self):
        self.assertIsNone(manual_kind_from_login_sample(None))
        self.assertEqual(manual_kind_from_login_sample({"kind": "cf_challenge"}), "cf_challenge")
        self.assertEqual(manual_kind_from_login_sample({"kind": "atlas_captcha"}), "atlas_captcha")
        self.assertEqual(manual_kind_from_login_sample({"kind": "email_otp"}), "email_otp")
        self.assertEqual(manual_kind_from_login_sample({"kind": "challenge"}), "challenge")
        self.assertEqual(manual_kind_from_login_sample({"kind": "login_form", "captcha": {"present": True}}),
                         "atlas_captcha")
        self.assertEqual(manual_kind_from_login_sample({"kind": "login_form", "otp": {"present": True}}),
                         "email_otp")
        self.assertIsNone(manual_kind_from_login_sample({"kind": "login_form"}))


class RescheduleHelpersTests(unittest.TestCase):
    def test_appointment_matches_and_validate(self):
        a = {"post": "上海", "date": "2027-02-01", "time_slot": "08:45",
             "reference": "ABC123", "members": ["Test  User"]}
        b = {**a, "members": ["TEST USER"]}
        self.assertTrue(appointment_matches(a, b))
        self.assertFalse(appointment_matches(a, {**b, "post": "北京"}))
        self.assertFalse(appointment_matches(a, None))
        self.assertEqual(validate_appointment(a)["members"], ["Test  User"])
        self.assertIsNone(validate_appointment(None))
        self.assertIsNone(validate_appointment({**a, "members": []}))
        self.assertIsNone(validate_appointment({**a, "members": "TEST"}))
        self.assertIsNone(validate_appointment({**a, "post": "火星"}))
        self.assertIsNone(validate_appointment({**a, "reference": "bad"}))
        missing = dict(a)
        missing.pop("time_slot")
        self.assertIsNone(validate_appointment(missing))

    def test_bootstrap_or_compare(self):
        cfg_stub = SimpleNamespace(reschedule_enabled=False, reschedule=None, reschedule_remaining=None)
        st = FakeState()
        self.assertEqual(bootstrap_or_compare(st, cfg_stub, "now"), "")
        self.assertNotIn("reschedule", st.data)

        appt = {"post": "上海", "date": "2027-02-01", "time_slot": "08:45",
                "reference": "ABC123", "members": ["TEST USER"]}
        cfg = SimpleNamespace(reschedule_enabled=True, reschedule=appt, reschedule_remaining=2)
        self.assertEqual(bootstrap_or_compare(st, cfg, "2026-01-01T00:00:00+08:00"), "")
        self.assertEqual(st.saved, 1)
        self.assertEqual(st.data["reschedule"]["reschedules_remaining"], 2)
        self.assertEqual(st.data["reschedule"]["bootstrap_from_config_at"], "2026-01-01T00:00:00+08:00")
        # members 顺序/空白不同仍一致
        cfg2 = SimpleNamespace(reschedule_enabled=True,
                               reschedule={**appt, "members": ["  test   user "]},
                               reschedule_remaining=2)
        self.assertEqual(bootstrap_or_compare(st, cfg2, "x"), "")
        # 字段不一致或剩余次数不一致
        self.assertEqual(bootstrap_or_compare(st, SimpleNamespace(
            reschedule_enabled=True, reschedule={**appt, "date": "2027-02-02"},
            reschedule_remaining=2), "x"), "config_state_mismatch")
        self.assertEqual(bootstrap_or_compare(st, SimpleNamespace(
            reschedule_enabled=True, reschedule=appt, reschedule_remaining=1), "x"),
            "config_state_mismatch")
        st.data["reschedule"] = "bad"
        self.assertEqual(bootstrap_or_compare(st, cfg, "x"), "config_state_mismatch")
        st2 = FakeState()

        class FailState(FakeState):
            def save(self):
                raise OSError("disk")
        self.assertEqual(bootstrap_or_compare(FailState(), cfg, "x"), "state_write_failed")

    def test_compare_confirmation_fields_and_routes(self):
        rule = make_rule(names=("TEST USER",))
        intent = {"post": "上海", "date": "2027-01-12", "time_slot": "08:45"}
        sample = {"kind": "confirmation", "post": "上海", "date": "2027-01-12",
                  "time_slot": "08:45", "members": ["test  user"], "reference": "ABC123-XYZ",
                  "route": "interview"}
        st = SimpleNamespace(data={"route_state": {"route": "interview", "verified": True}})
        self.assertEqual(_compare_confirmation(sample, intent, rule, st), ("confirmed", ""))
        for field, value, expect_detail in (
                ("post", "北京", "post"), ("date", "2027-01-13", "date"),
                ("time_slot", "09:30", "time_slot"), ("reference", "bad", "reference")):
            bad = {**sample, field: value}
            self.assertEqual(_compare_confirmation(bad, intent, rule, st), ("mismatch", expect_detail))
        self.assertEqual(_compare_confirmation({**sample, "members": ["OTHER"]}, intent, rule, st),
                         ("mismatch", "members"))
        self.assertEqual(_compare_confirmation({**sample, "members": []}, intent, rule, st),
                         ("mismatch", "members"))
        self.assertEqual(_compare_confirmation({"kind": "calendar"}, intent, rule, st),
                         ("unverified", "not_confirmation"))
        unverified = SimpleNamespace(data={"route_state": {"route": "auto", "verified": False}})
        self.assertEqual(_compare_confirmation(sample, intent, rule, unverified),
                         ("unverified", "route_unverified"))
        mismatch = SimpleNamespace(data={"route_state": {"route": "waiver", "verified": True}})
        self.assertEqual(_compare_confirmation(sample, intent, rule, mismatch),
                         ("mismatch", "route"))
        self.assertEqual(_compare_confirmation({**sample, "route": "auto"}, intent, rule, st),
                         ("unverified", "route_missing"))
        self.assertEqual(_compare_confirmation({**sample, "route": None}, intent, rule, st),
                         ("unverified", "route_missing"))
        generic_rule = Rule(post="上海", names=("TEST USER",), generic_confirmation_route="interview")
        self.assertEqual(_compare_confirmation({**sample, "route": None}, intent, generic_rule, st),
                         ("confirmed", "generic_route_calibrated"))
        self.assertEqual(_compare_confirmation({**sample, "route": "other"}, intent, rule, st),
                         ("unverified", "route_missing"))
        # date_only 空时段一致
        d_intent = {"post": "上海", "date": "2027-01-12", "time_slot": ""}
        d_sample = {**sample, "time_slot": ""}
        self.assertEqual(_compare_confirmation(d_sample, d_intent, rule, st), ("confirmed", ""))

    def test_read_new_confirmation_branches(self):
        rule = make_rule(names=("TEST USER",))
        intent = {"post": "上海", "date": "2027-01-12", "time_slot": "08:45"}
        st = SimpleNamespace(data={"route_state": {"route": "interview", "verified": True}})
        conf = {"kind": "confirmation", "post": "上海", "date": "2027-01-12",
                "time_slot": "08:45", "members": ["TEST USER"], "reference": "ABCDE-123",
                "route": "interview"}
        page = FakePage()
        page.calendar_results = [conf]
        self.assertEqual(read_new_confirmation(page, rule, intent, st)[0], "confirmed")
        page.calendar_results = [{**conf, "date": "2027-01-13"}]
        self.assertEqual(read_new_confirmation(page, rule, intent, st)[0], "mismatch")
        for kind in ("unverified_confirmation", "route_unverified", "route_mismatch"):
            page.calendar_results = [{"kind": kind}]
            self.assertEqual(read_new_confirmation(page, rule, intent, st)[0], "unverified")
        # inspect 异常 -> unverified
        page.calendar_results = [RuntimeError("x")]
        self.assertEqual(read_new_confirmation(page, rule, intent, st)[0], "unverified")
        # appointment_status confirmed 匹配/不匹配
        status_conf = {"kind": "appointment_status", "status": "confirmed", "confirmation": {
            k: v for k, v in conf.items() if k != "kind"}}
        page.calendar_results = [{"kind": "calendar"}, status_conf]
        self.assertEqual(read_new_confirmation(page, rule, intent, st)[0], "confirmed")
        bad_status_conf = {"kind": "appointment_status", "status": "confirmed",
                           "confirmation": {**status_conf["confirmation"], "post": "北京"}}
        page.calendar_results = [{"kind": "calendar"}, bad_status_conf]
        self.assertEqual(read_new_confirmation(page, rule, intent, st)[0], "mismatch")
        page.calendar_results = [{"kind": "calendar"},
                                 {"kind": "appointment_status", "status": "no_appointment",
                                  "confirmation": None, "detail": ""}]
        self.assertEqual(read_new_confirmation(page, rule, intent, st)[0], "absent")
        page.calendar_results = [{"kind": "calendar"},
                                 {"kind": "appointment_status", "status": "indeterminate",
                                  "confirmation": None, "detail": "busy"}]
        state, _, detail = read_new_confirmation(page, rule, intent, st)
        self.assertEqual((state, detail), ("unverified", "busy"))
        page.calendar_results = [{"kind": "calendar"}, None]
        self.assertEqual(read_new_confirmation(page, rule, intent, st)[0], "unverified")

    def test_evaluate_reschedule_outcome_table(self):
        rule = make_rule(names=("TEST USER",))
        intent = {"action": "reschedule", "post": "上海", "date": "2027-01-12",
                  "time_slot": "08:45", "members": ["TEST USER"], "previous_reference": "OLD-ref-1"}
        st = SimpleNamespace(data={"route_state": {"route": "interview", "verified": True}})
        conf = {"kind": "confirmation", "post": "上海", "date": "2027-01-12",
                "time_slot": "08:45", "members": ["TEST USER"], "reference": "ABCDE-123",
                "route": "interview"}
        page = FakePage()

        def run(calendar_items, old_state="unknown"):
            page.calendar_results = list(calendar_items)
            adapter = FakeRescheduleAdapter(old_state=old_state)
            return evaluate_reschedule_outcome(page, intent, adapter, rule, st)

        o = run([conf], "gone")
        self.assertEqual(o.outcome, "success")
        self.assertEqual(o.old_state, "gone")
        self.assertEqual(run([conf], "present").outcome, "reschedule_old_still_present")
        self.assertEqual(run([conf], "unknown").outcome, "reschedule_old_state_unknown")
        mismatch_conf = {**conf, "date": "2027-01-13"}
        o2 = run([mismatch_conf], "gone")
        self.assertEqual(o2.outcome, "confirmation_mismatch")
        # unverified + gone -> critical highest alert
        o3 = run([{"kind": "unverified_confirmation"}], "gone")
        self.assertEqual((o3.outcome, o3.level, o3.resume_policy),
                         ("reschedule_old_gone_new_unconfirmed", "critical", "EXIT_ONLY"))
        o4 = run([{"kind": "unverified_confirmation"}], "present")
        self.assertEqual((o4.outcome, o4.resume_policy), ("unverified_confirmation", "EXIT_ONLY"))
        # absent = no_appointment
        no_appt = {"kind": "appointment_status", "status": "no_appointment", "confirmation": None, "detail": ""}
        o5 = run([{"kind": "calendar"}, no_appt], "gone")
        self.assertEqual((o5.outcome, o5.level), ("reschedule_old_gone_new_unconfirmed", "critical"))
        o6 = run([{"kind": "calendar"}, no_appt], "present")
        self.assertEqual((o6.outcome, o6.resume_policy), ("submission_unclear", "ENTER_RECHECK"))
        o7 = run([{"kind": "calendar"}, no_appt], "unknown")
        self.assertEqual((o7.outcome, o7.resume_policy), ("submission_unclear", "ENTER_RECHECK"))
        # adapter 异常或非法 old 状态 -> unknown
        page.calendar_results = [conf]
        adapter = FakeRescheduleAdapter(old_state="gone", error=RuntimeError("x"))
        o8 = evaluate_reschedule_outcome(page, intent, adapter, rule, st)
        self.assertEqual(o8.outcome, "reschedule_old_state_unknown")
        page.calendar_results = [conf]
        adapter = FakeRescheduleAdapter(old_state="weird")
        o9 = evaluate_reschedule_outcome(page, intent, adapter, rule, st)
        self.assertEqual(o9.outcome, "reschedule_old_state_unknown")

    def test_probe_configured_adapter(self):
        for bad in (None, "x", {}, {"entry": 1, "confirmation_detection": 2, "old_reference_check": 3}):
            with self.assertRaises(ValueError):
                ProbeConfiguredAdapter(bad)
        obs = {"entry": "menu", "confirmation_detection": "title", "old_reference_check": "text",
               "supports_post_switch": True}
        adapter = ProbeConfiguredAdapter(obs)
        self.assertTrue(adapter.supports_post_switch)
        page = FakePage()
        expected = {"post": "上海", "date": "2027-01-12", "time_slot": "08:45",
                    "reference": "ABCDE-123", "members": ["TEST USER"]}
        conf = {"kind": "confirmation", **expected}
        page.calendar_results = [conf]
        self.assertEqual(adapter.verify_current(page, make_rule(), expected), VerifyResult(True, False))
        page.calendar_results = [{**conf, "members": ["OTHER"]}]
        self.assertEqual(adapter.verify_current(page, make_rule(), expected).ok, False)
        page.calendar_results = [{"kind": "calendar"}]
        self.assertEqual(adapter.verify_current(page, make_rule(), expected).ok, None)
        page.calendar_results = [RuntimeError("x")]
        self.assertEqual(adapter.verify_current(page, make_rule(), expected).ok, None)
        self.assertIsNone(adapter.open_entry(page))
        self.assertEqual(adapter.submit_intent(page, {}, None), {"kind": "changed"})
        self.assertEqual(adapter.read_old_reference_state(page, "OLD-ref-1"), "unknown")
        self.assertEqual(adapter.read_old_reference_state(page, ""), "unknown")
        page.page_text = lambda: "预约记录 OLD-ref-1 已出现"
        self.assertEqual(adapter.read_old_reference_state(page, "OLD-ref-1"), "present")


if __name__ == "__main__":
    unittest.main()
