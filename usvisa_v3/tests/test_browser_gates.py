"""浏览器封装、动作两段式、白名单与渲染页分类离线测试。"""
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from usvisa_v3 import gates
from usvisa_v3.browser import (
    CALENDAR_URL, CHROME_ARGS, OWNER_FLAG, PORTAL_HOME, SIGNIN_URL, ActionHandle,
    ChromeLauncher, NavNotAllowed, Page, PageActionError, PageNetworkError,
    assert_nav_allowed, find_chrome,
)
from usvisa_v3.tests.fakes import FakeMonotonic, make_rule


class ScriptedRaw:
    """可脚本化 raw_page：模拟 DrissionPage 的 run_js/get/run_cdp。"""

    def __init__(self):
        self.calls = []
        self.doc = {"nonce": "n1", "time_origin": 1.0,
                    "url": "https://www.usvisascheduling.com/zh-CN/SignIn"}
        self.snapshot = ["https://www.usvisascheduling.com/zh-CN/SignIn", "Sign In", "Apply for a U.S. Visa",
                         True, False, 200, False, "Sign In", 1, True]
        self.calendar_queue = []
        self.login_queue = []
        self.js_errors = {}
        self.nav_action = None
        self.cdp_calls = []
        self.screenshot_bytes = b"PNG"
        self.clock = FakeMonotonic()

    def _maybe_mark(self, script, args):
        if "__usvisaV3DocNonce = arguments[0]" in script:
            self.doc = dict(self.doc, nonce=args[0])
            return dict(self.doc)
        if "__usvisaV3DocNonce || null" in script:
            return dict(self.doc)
        return "MISS"

    def run_js(self, script, *args, timeout=5.0):
        self.calls.append(("run_js", script, args, timeout))
        if script in self.js_errors:
            raise self.js_errors[script]
        if "arguments[0]" in script and "__usvisaV3DocNonce" in script:
            val = self._maybe_mark(script, args)
            if val != "MISS":
                return val
        if "performance.timeOrigin" in script:
            return dict(self.doc)
        if "const url = location.protocol === 'https:'" in script:
            return list(self.snapshot)
        if "const [action, rule, pick] = arguments" in script:
            if not self.calendar_queue:
                return {"kind": "loading"}
            item = self.calendar_queue.pop(0)
            if isinstance(item, BaseException):
                raise item
            return item
        if "const [action, data] = arguments" in script:
            if not self.login_queue:
                return {"kind": "unknown"}
            item = self.login_queue.pop(0)
            if isinstance(item, BaseException):
                raise item
            return item
        if "getBoundingClientRect" in script:
            return {"x": 12.5, "y": 34.5}
        return None

    def get(self, url, retry=0, timeout=20.0):
        self.calls.append(("get", url, retry, timeout))
        if callable(self.nav_action):
            self.nav_action(self, url)

    def run_cdp(self, method, **kwargs):
        self.calls.append(("run_cdp", method, kwargs))
        self.cdp_calls.append((method, kwargs))

    @property
    def url(self):
        return self.doc.get("url", "")

    @property
    def title(self):
        return "Sign In"

    def get_screenshot(self, as_bytes="png", full_page=False):
        self.calls.append(("screenshot", as_bytes, full_page))
        return self.screenshot_bytes


class GateGuard:
    def __init__(self, fail=None):
        self.calls = []
        self.fail = fail

    def require_safe(self, mono):
        self.calls.append(mono)
        if self.fail is not None:
            raise self.fail


class NavWhitelistTests(unittest.TestCase):
    def test_assert_nav_allowed_hosts_and_scheme(self):
        for url in (SIGNIN_URL, PORTAL_HOME, CALENDAR_URL,
                    "https://atlasauth.b2clogin.com/atlasauth/oauth2/v2.0/authorize"):
            assert_nav_allowed(url)
        for bad in ("http://www.usvisascheduling.com/zh-CN/", "https://evil.example/",
                    "https://ceac.state.gov/", "javascript:alert(1)", "", "https://www.usvisascheduling.com.evil.test/"):
            with self.assertRaises(NavNotAllowed) as ctx:
                assert_nav_allowed(bad)
            self.assertEqual(ctx.exception.kind, "nav_not_allowed")

    def test_constants(self):
        self.assertIn(OWNER_FLAG, CHROME_ARGS)
        self.assertNotIn("--headless", CHROME_ARGS)
        # --disable-blink-features=AutomationControlled 已被新版 Chrome 移除，继续携带会显示
        # “不受支持的命令行标记”黄条（暴露自动化痕迹），因此不再加入启动参数
        self.assertNotIn("--disable-blink-features=AutomationControlled", CHROME_ARGS)
        self.assertNotIn("--disable-quic", CHROME_ARGS)
        self.assertIn("--disable-features=Translate", CHROME_ARGS)
        self.assertTrue(find_chrome() is None or isinstance(find_chrome(), str))


class ChromeOptionsTests(unittest.TestCase):
    def test_build_options_proxy_args_prefs_timeouts(self):
        with tempfile.TemporaryDirectory() as tmp:
            opts = ChromeLauncher("/bin/echo").build_options(tmp, 19081)
            args = list(opts.arguments)
            self.assertIn("--usvisa-v3", args)
            self.assertIn("--window-size=1440,900", args)
            self.assertIn("--lang=zh-CN", args)
            self.assertIn("--no-first-run", args)
            self.assertIn("--disable-background-networking", args)
            self.assertNotIn("--disable-quic", args)
            self.assertIn("--disable-features=Translate", args)
            self.assertNotIn("--headless", args)
            self.assertFalse(bool(opts.is_headless))
            self.assertIn(f"--user-data-dir={tmp}", args)
            self.assertIn("--proxy-server=http://127.0.0.1:19081", args)
            self.assertEqual(opts.proxy, "http://127.0.0.1:19081")
            self.assertEqual(opts.load_mode, "none")
            self.assertEqual(opts.timeouts["page_load"], 20)
            self.assertEqual(opts.timeouts["script"], 5)
            self.assertIs(opts.preferences.get("credentials_enable_service"), False)
            self.assertIs(opts.preferences.get("profile.password_manager_enabled"), False)
            self.assertIs(opts.preferences.get("profile.password_manager_leak_detection"), False)
            host, port = opts.address.split(":")
            self.assertEqual(host, "127.0.0.1")
            self.assertTrue(1 <= int(port) <= 65535)

    def test_launch_creates_private_profile_and_closes(self):
        with tempfile.TemporaryDirectory() as tmp:
            profile = Path(tmp) / "runs" / "r1" / "profile"
            fake_browser = mock.MagicMock()
            fake_browser.process_id = 5555
            fake_browser.latest_tab = ScriptedRaw()
            fake_browser.quit.return_value = None
            with mock.patch("DrissionPage.Chromium", return_value=fake_browser) as chromium:
                launcher = ChromeLauncher("/bin/echo")
                session = launcher.launch(profile, 19082)
            chromium.assert_called_once()
            self.assertTrue(profile.is_dir())
            self.assertEqual(os.stat(profile).st_mode & 0o777, 0o700)
            self.assertEqual(session.pid, 5555)
            self.assertIsInstance(session.page, Page)
            session.close()
            fake_browser.quit.assert_called_once_with(timeout=3.0)

    def test_launch_without_chrome_errors(self):
        with tempfile.TemporaryDirectory() as tmp:
            launcher = ChromeLauncher()
            with mock.patch("usvisa_v3.browser.find_chrome", return_value=None):
                with self.assertRaises(PageNetworkError) as ctx:
                    launcher.launch(Path(tmp) / "p", 19083)
            self.assertEqual(ctx.exception.kind, "chrome_unavailable")


class PageJsContractTests(unittest.TestCase):
    def setUp(self):
        self.raw = ScriptedRaw()
        self.clock = FakeMonotonic(1000.0)
        self.sleeps = []

        def sleep(sec):
            self.sleeps.append(sec)
            self.clock.advance(sec)
        self.page = Page(self.raw, mono=self.clock, sleep=sleep)

    def test_run_js_raw_exception_type_only_no_args(self):
        self.raw.js_errors = {"boom": RuntimeError("secret arg value")}
        self.assertIsNone(self.page.run_js_raw("boom", "TOPSECRET", timeout=1.0))
        self.assertEqual(self.page._last_error, "RuntimeError")
        # 下一次正常调用清除旧错误
        self.raw.js_errors = {}
        self.assertIsNone(self.page.run_js_raw("other"))
        self.assertIsNone(self.page._last_error)

    def test_login_action_two_args_timeout_five(self):
        self.raw.login_queue = [{"kind": "login_form"}, "not-dict"]
        res = self.page.login_action("inspect")
        self.assertEqual(res, {"kind": "login_form"})
        self.assertIsNone(self.page.login_action("inspect", {}))
        calls = [c for c in self.raw.calls if c[0] == "run_js" and "const [action, data]" in c[1]]
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0][2], ("inspect", {}))
        self.assertEqual(calls[0][3], 5.0)

    def test_inspect_calendar_payload_and_appointment_status_templates(self):
        rule = make_rule(post="上海", route="interview", route_verified=True,
                         portal_templates={"appointment_markers": []})
        self.raw.calendar_queue = [{"kind": "calendar"}]
        self.assertEqual(self.page.inspect_calendar("inspect", rule), {"kind": "calendar"})
        self.raw.calendar_queue = [{"kind": "appointment_status"}]
        self.page.inspect_calendar("appointment_status", rule)
        calls = [c for c in self.raw.calls if c[0] == "run_js" and "const [action, rule, pick]" in c[1]]
        payload = calls[0][2][1]
        self.assertNotIn("test_origin", payload)
        self.assertNotIn("portal_templates", payload)
        payload2 = calls[1][2][1]
        self.assertEqual(payload2["portal_templates"], {"appointment_markers": []})
        self.assertEqual(calls[0][2][0], "inspect")
        self.assertEqual(calls[0][2][2], {})

    def test_real_click_cdp_sequence(self):
        guard = GateGuard()
        self.page.guard = guard
        self.assertTrue(self.page.real_click("#submit-agreement", timeout=5.0))
        self.assertEqual(guard.calls, [1000.0])
        methods = [m for m in self.raw.cdp_calls]
        self.assertEqual([m[0] for m in methods],
                         ["Input.dispatchMouseEvent", "Input.dispatchMouseEvent", "Input.dispatchMouseEvent"])
        self.assertEqual([m[1]["type"] for m in methods], ["mouseMoved", "mousePressed", "mouseReleased"])
        self.assertEqual(methods[1][1]["x"], 12.5)
        self.assertEqual(methods[1][1]["button"], "left")

    def test_real_click_not_visible_or_guard_fail(self):
        self.raw2 = ScriptedRaw()
        orig = self.raw2.run_js

        def run_js(script, *args, timeout=5.0):
            if "getBoundingClientRect" in script:
                return None
            return orig(script, *args, timeout=timeout)
        self.raw2.run_js = run_js
        page = Page(self.raw2, mono=self.clock, sleep=self.sleeps.append)
        self.assertFalse(page.real_click("#missing"))
        self.assertFalse(any(m[0] == "run_cdp" for m in self.raw2.calls))
        guard = GateGuard(fail=RuntimeError("breaker"))
        self.page.guard = guard
        with self.assertRaises(RuntimeError):
            self.page.real_click("#x")

    def test_doc_identity_mark_and_change(self):
        ident = self.page._mark_document()
        self.assertEqual(ident["nonce"], self.raw.doc["nonce"])
        self.assertFalse(Page._identity_changed(ident, dict(ident)))
        changed = dict(ident, nonce="other")
        self.assertTrue(Page._identity_changed(ident, changed))
        same = dict(ident)
        self.assertFalse(Page._identity_changed(ident, same))
        no_nonce = {"nonce": None, "time_origin": 1.0, "url": "https://a"}
        self.assertFalse(Page._identity_changed(no_nonce, {"nonce": None, "time_origin": 1.0, "url": "https://a"}))
        old_no_nonce = {"nonce": None, "time_origin": 1.0, "url": "https://a"}
        self.assertTrue(Page._identity_changed(old_no_nonce, {"nonce": None, "time_origin": 2.0, "url": "https://a"}))
        self.assertTrue(Page._identity_changed(old_no_nonce, {"nonce": None, "time_origin": 1.0, "url": "https://b"}))
        self.assertFalse(Page._identity_changed(old_no_nonce, None))

    def test_new_document_url_fallback_without_js(self):
        self.raw.js_errors = {k: RuntimeError("ctx") for k in []}
        old = {"nonce": None, "time_origin": None, "url": "https://a"}
        # doc_identity returns None by making run_js return non-dict
        self.raw.run_js = lambda script, *a, timeout=5.0: None
        self.raw.doc = {"nonce": None, "time_origin": None, "url": "https://b"}
        seen, cur = self.page._new_document(old)
        self.assertTrue(seen)
        self.assertIsNone(cur)
        self.raw.doc = {"nonce": None, "time_origin": None, "url": "https://a"}
        seen2, _ = self.page._new_document(old)
        self.assertFalse(seen2)


class PageGetTests(unittest.TestCase):
    def setUp(self):
        self.raw = ScriptedRaw()
        self.clock = FakeMonotonic(1000.0)
        self.sleeps = []

        def sleep(sec):
            self.sleeps.append(sec)
            self.clock.advance(sec)
        self.page = Page(self.raw, mono=self.clock, sleep=sleep)

    def _navigate_to(self, url, snapshot):
        def action(raw, target):
            raw.doc = {"nonce": "new-nonce", "time_origin": 2.0, "url": target}
            raw.snapshot = snapshot
        self.raw.nav_action = action

    def test_get_asserts_whitelist_and_guard(self):
        guard = GateGuard()
        self.page.guard = guard
        with self.assertRaises(NavNotAllowed):
            self.page.get("https://evil.test/", "signin")
        self.assertEqual(guard.calls, [1000.0])
        self.assertFalse(any(c[0] == "get" for c in self.raw.calls))

    def test_get_signin_ready(self):
        self._navigate_to(SIGNIN_URL, [SIGNIN_URL, "Sign In", "Apply for a U.S. Visa", True, False,
                                       200, False, "Sign In", 1, True])
        res = self.page.get(SIGNIN_URL, "signin", deadline=5.0)
        self.assertEqual(res.kind, "ready")
        self.assertEqual(res.page_kind, "sign_in")
        self.assertTrue(res.new_document)
        self.assertAlmostEqual(res.doc_time_origin, 2.0)

    def test_get_signin_ready_other(self):
        applicant_url = "https://www.usvisascheduling.com/zh-CN/applicant_details/"
        self._navigate_to(applicant_url, [applicant_url, "申请人信息", "内容", False, True,
                                          200, False, "申请人信息", 1, False])
        res = self.page.get(applicant_url, "signin", deadline=5.0)
        self.assertEqual(res.kind, "ready_other")
        self.assertEqual(res.page_kind, "applicant")

    def test_get_calendar_terminal(self):
        self._navigate_to(CALENDAR_URL, [CALENDAR_URL, "Schedule", "Applicant", False, True,
                                         200, False, "Schedule", 1, False])
        self.raw.calendar_queue = [{"kind": "calendar", "post": "上海"}]
        res = self.page.get(CALENDAR_URL, "calendar", rule=make_rule(), deadline=5.0)
        self.assertEqual(res.kind, "calendar")
        self.assertEqual(res.sample["post"], "上海")

    def test_get_challenge_returns_and_blocked_raises(self):
        self._navigate_to(SIGNIN_URL, [SIGNIN_URL, "Just a moment", "安全验证", False, False,
                                       200, True, "", 1, False])
        res = self.page.get(SIGNIN_URL, "signin", deadline=5.0)
        self.assertEqual(res.kind, "challenge")
        self.assertTrue(res.new_document)

        self._navigate_to(SIGNIN_URL, [SIGNIN_URL, "Error 1020", "Access denied", False, False,
                                       403, False, "", 1, False])
        with self.assertRaises(PageNetworkError) as ctx:
            self.page.get(SIGNIN_URL, "signin", deadline=5.0)
        self.assertEqual(ctx.exception.kind, "blocked")

    def test_get_timeout_never_new_document(self):
        self.raw.nav_action = lambda raw, url: None
        with self.assertRaises(PageNetworkError) as ctx:
            self.page.get(SIGNIN_URL, "signin", deadline=1.0)
        self.assertEqual(ctx.exception.kind, "timeout")
        self.assertEqual(ctx.exception.detail, "new_document_not_observed")
        # 未观察到新文档时不读旧 DOM snapshot
        self.assertFalse(any("const password =" in str(c[1]) for c in self.raw.calls if c[0] == "run_js"))

    def test_get_timeout_new_document_but_not_ready(self):
        self._navigate_to(SIGNIN_URL, ["about:blank", "", "", False, False, 0, False, "", 1, False])
        with self.assertRaises(PageNetworkError) as ctx:
            self.page.get(SIGNIN_URL, "signin", deadline=0.8)
        self.assertEqual(ctx.exception.kind, "timeout")
        self.assertEqual(ctx.exception.detail, "page_not_ready")


class PageActionTests(unittest.TestCase):
    def setUp(self):
        self.raw = ScriptedRaw()
        self.clock = FakeMonotonic(1000.0)
        self.sleeps = []

        def sleep(sec):
            self.sleeps.append(sec)
            self.clock.advance(sec)
        self.page = Page(self.raw, mono=self.clock, sleep=sleep)
        self.rule = make_rule()

    def test_begin_action_marks_then_runs_exactly_once(self):
        self.raw.calendar_queue = [{"kind": "clicked"}]
        guard = GateGuard()
        self.page.guard = guard
        handle = self.page.begin_action("submit", self.rule, {"date": "2027-01-12"})
        self.assertEqual(handle.action, "submit")
        self.assertEqual(handle.result, {"kind": "clicked"})
        self.assertEqual(guard.calls, [1000.0])
        js_calls = [c for c in self.raw.calls if c[0] == "run_js"]
        mark_idx = next(i for i, c in enumerate(self.raw.calls)
                        if c[0] == "run_js" and "__usvisaV3DocNonce = arguments[0]" in c[1])
        action_idx = next(i for i, c in enumerate(self.raw.calls)
                          if c[0] == "run_js" and "const [action, rule, pick]" in c[1])
        self.assertLess(mark_idx, action_idx)
        self.assertEqual(sum(1 for c in js_calls if "const [action, rule, pick]" in c[1]), 1)
        self.assertEqual(handle.old_identity["nonce"], self.raw.doc["nonce"])

    def test_begin_action_js_exception_becomes_page_action_error_without_args(self):
        self.raw.js_errors = {}
        orig = self.raw.run_js

        def run_js(script, *args, timeout=5.0):
            if "const [action, rule, pick]" in script:
                raise RuntimeError("bad " + repr(args))
            return orig(script, *args, timeout=timeout)
        self.raw.run_js = run_js
        with self.assertRaises(PageActionError) as ctx:
            self.page.begin_action("choose_day", self.rule, {"date": "SECRET-DATE"})
        self.assertEqual(ctx.exception.action, "choose_day")
        self.assertEqual(ctx.exception.type_name, "RuntimeError")
        self.assertNotIn("SECRET-DATE", str(ctx.exception))

    def test_wait_select_post_reloading_requires_new_document_and_post(self):
        self.raw.doc = {"nonce": "old", "time_origin": 1.0, "url": CALENDAR_URL}
        handle = ActionHandle("select_post", {"nonce": "old", "time_origin": 1.0, "url": CALENDAR_URL},
                              {"kind": "clicked"}, reloading=True)
        self.raw.calendar_queue = [{"kind": "calendar", "post": "北京"}]
        # 旧文档不变：只在超时后抛错
        with self.assertRaises(PageNetworkError) as ctx:
            self.page.wait_after_action(handle, make_rule(post="上海"), deadline=0.6)
        self.assertEqual(ctx.exception.kind, "post_switch_timeout")
        self.assertFalse(any("const [action, rule, pick]" in str(c[1]) for c in self.raw.calls
                             if c[0] == "run_js"))

    def test_wait_select_post_post_mismatch_and_ok(self):
        self.raw.doc = {"nonce": "old", "time_origin": 1.0, "url": CALENDAR_URL}
        old = {"nonce": "old", "time_origin": 1.0, "url": CALENDAR_URL}
        handle = ActionHandle("select_post", old, {"kind": "clicked"}, reloading=True)

        self.raw.doc = {"nonce": "new", "time_origin": 2.0, "url": CALENDAR_URL}
        self.raw.calendar_queue = [{"kind": "calendar", "post": "北京"}]
        res = self.page.wait_after_action(handle, make_rule(post="上海"), deadline=2.0)
        self.assertEqual(res.kind, "post_mismatch")
        self.assertTrue(res.new_document)

        self.raw.doc = {"nonce": "new2", "time_origin": 3.0, "url": CALENDAR_URL}
        handle2 = ActionHandle("select_post", old, {"kind": "clicked"}, reloading=True)
        self.raw.calendar_queue = [{"kind": "calendar", "post": "上海"}]
        res2 = self.page.wait_after_action(handle2, make_rule(post="上海"), deadline=2.0)
        self.assertEqual(res2.kind, "calendar")
        self.assertTrue(res2.new_document)

    def test_wait_open_confirmation_only_accepts_terminal_and_times_out(self):
        handle = ActionHandle("open_confirmation", {"nonce": "n1"}, {"kind": "clicked"}, reloading=False)
        self.raw.calendar_queue = [{"kind": "calendar"}, {"kind": "loading"}, {"kind": "confirmation",
                                                                                  "reference": "ABCDE-123"}]
        res = self.page.wait_after_action(handle, self.rule, deadline=3.0)
        self.assertEqual(res.kind, "confirmation")
        self.assertEqual(res.sample["reference"], "ABCDE-123")

        self.raw.calendar_queue = [{"kind": "calendar"}, {"kind": "empty"}, {"kind": "access"}]
        res2 = self.page.wait_after_action(handle, self.rule, deadline=1.0)
        self.assertEqual(res2.kind, "indeterminate")
        self.assertEqual(res2.detail, "confirmation_open_timeout")

    def test_wait_local_redraw_ignores_stable_loading(self):
        handle = ActionHandle("open_days", {"nonce": "n1"}, {"kind": "calendar"}, reloading=False)
        self.raw.calendar_queue = [
            {"kind": "loading"}, {"kind": "loading"}, {"kind": "calendar", "month": "2027-01"},
            {"kind": "calendar", "month": "2027-01"},
        ]
        res = self.page.wait_after_action(handle, self.rule, deadline=5.0)
        self.assertEqual(res.kind, "calendar")
        self.assertEqual(res.sample["month"], "2027-01")

    def test_wait_local_redraw_timeout(self):
        handle = ActionHandle("open_days", {"nonce": "n1"}, {"kind": "calendar"}, reloading=False)
        self.raw.calendar_queue = [{"kind": "loading"}] * 10
        res = self.page.wait_after_action(handle, self.rule, deadline=1.0)
        self.assertEqual(res.kind, "loading")
        self.assertEqual(res.detail, "action_wait_timeout")


class GatesClassifyTests(unittest.TestCase):
    def test_network_error_and_unobserved(self):
        r = gates.classify_page("chrome-error://chromewebdata/", "", "", False, False, 0)
        self.assertEqual(r.state, "network_error")
        r2 = gates.classify_page(SIGNIN_URL, "Error", "ERR_PROXY_CONNECTION_FAILED", False, False, 0)
        self.assertEqual(r2.state, "network_error")
        self.assertEqual(gates.classify_page("about:blank", "", "", False, False, 0).state, "loading")
        r3 = gates.classify_page("https://evil.example/", "", "", False, False, 200)
        self.assertEqual(r3.state, "unobserved")
        r4 = gates.classify_page("http://www.usvisascheduling.com/", "", "", False, False, 200)
        self.assertEqual(r4.state, "unobserved")

    def test_blocked_prediction_and_http_status(self):
        for title, body in (("Error 1015", ""), ("", "Access Denied"), ("", "访问被拒绝"),
                            ("", "rate limit"), ("", "请求过于频繁"), ("Error 1020", ""),
                            ("", "Too Many Requests")):
            r = gates.classify_page(SIGNIN_URL, title, body, False, False, 200)
            self.assertEqual(r.state, "blocked", (title, body))
        r429 = gates.classify_page(SIGNIN_URL, "x", "body", False, False, 429)
        self.assertEqual(r429.state, "blocked")
        r503 = gates.classify_page(SIGNIN_URL, "x", "body", False, False, 503)
        self.assertEqual(r503.state, "site_error")
        self.assertTrue(r503.awaiting_page)
        r500 = gates.classify_page(SIGNIN_URL, "x", "body", False, False, 500)
        self.assertEqual(r500.state, "site_error")
        self.assertFalse(r500.awaiting_page)

    def test_challenge_human_semantics_and_precedence(self):
        r = gates.classify_page(SIGNIN_URL, "Just a moment...", "", False, False, 200)
        self.assertEqual(r.state, "challenge")
        self.assertIn("人工", r.detail)
        self.assertNotIn("自动处理", r.detail)
        r2 = gates.classify_page(SIGNIN_URL, "x", "", False, False, 200, challenge_markup=True)
        self.assertEqual(r2.state, "challenge")
        # 阻断文案优先于挑战
        r3 = gates.classify_page(SIGNIN_URL, "Just a moment", "Error 1020", False, False, 200,
                                 challenge_markup=True)
        self.assertEqual(r3.state, "blocked")

    def test_expired_loading(self):
        r = gates.classify_page(SIGNIN_URL, "x", "Your session has expired", False, False, 200)
        self.assertEqual(r.state, "loading")

    def test_page_snapshot_detects_dropdown_and_collapsed_signout(self):
        self.assertIn("a.dropdown-toggle[title]", gates.PAGE_SNAPSHOT)
        self.assertIn("signout|logout", gates.PAGE_SNAPSHOT)
        self.assertIn(r"\/applicant_details\/application_details", gates.PAGE_SNAPSHOT)

    def test_pause_guidance_distinguishes_page_not_ready_from_network_error(self):
        from usvisa_v3.manual import describe_pause_action
        msg = describe_pause_action("page_timeout", "page_not_ready")
        self.assertIn("page_not_ready", msg)
        self.assertIn("不一定是代理断连", msg)
        self.assertNotIn("网络连接异常", msg)

    def test_signin_signed_in_and_portal_kinds(self):
        r = gates.classify_page(SIGNIN_URL, "Sign In", "Apply for a U.S. Visa", True, False, 200,
                                form_ready=True)
        self.assertEqual((r.state, r.page_kind), ("ready", "sign_in"))
        not_ready = gates.classify_page(SIGNIN_URL, "Sign In", "Apply for a U.S. Visa", True, False,
                                        200, form_ready=False)
        self.assertEqual(not_ready.state, "loading")
        self.assertIsNone(not_ready.page_kind)
        signed = gates.classify_page(PORTAL_HOME, "Home", "账户首页", False, True, 200)
        self.assertEqual((signed.state, signed.page_kind), ("ready", "signed_in"))
        applicant = gates.classify_page("https://www.usvisascheduling.com/zh-CN/applicant_details/",
                                        "申请人信息", "内容", False, True, 200)
        self.assertEqual((applicant.state, applicant.page_kind), ("ready", "applicant"))
        schedule = gates.classify_page(CALENDAR_URL, "Schedule", "内容", False, True, 200)
        self.assertEqual((schedule.state, schedule.page_kind), ("ready", "appointment"))
        pay = gates.classify_page("https://www.usvisascheduling.com/zh-CN/pay",
                                  "支付签证费", "内容", False, True, 200)
        self.assertEqual(pay.page_kind, "payment_options")
        receipt = gates.classify_page(CALENDAR_URL, "收据", "确认收据 内容", False, True, 200)
        self.assertEqual(receipt.page_kind, "receipt_confirmation")
        home = gates.classify_page("https://www.usvisascheduling.com/zh-CN/", "Home", "注意事项和说明", False, True, 200)
        self.assertEqual(home.page_kind, "application_home")
        loading = gates.classify_page(CALENDAR_URL, "", "", False, False, 200)
        self.assertEqual(loading.state, "loading")

    def test_atlas_login_and_signup(self):
        atlas = "https://atlasauth.b2clogin.com/atlasauth.onmicrosoft.com/b2c_1a_signup_signin/oauth2/v2.0/authorize"
        r = gates.classify_page(atlas, "Sign In", "Apply for a U.S. Visa", True, False, 200, form_ready=True)
        self.assertEqual((r.state, r.page_kind), ("ready", "sign_in"))
        signup = gates.classify_page(atlas, "Sign Up",
                                     "Security question 安全问题 Send verification code 发送验证码",
                                     True, False, 200, form_ready=True)
        self.assertEqual((signup.state, signup.page_kind), ("loading", "sign_up"))
        partial = gates.classify_page(atlas, "Sign In", "Sign in", True, False, 200, form_ready=True)
        self.assertEqual(partial.state, "loading")


class ObserveAndWaitTests(unittest.TestCase):
    def test_observe_page_identity_change_returns_loading_awaiting(self):
        raw = ScriptedRaw()
        page = Page(raw)
        seq = [{"nonce": "a", "time_origin": 1.0}, {"nonce": "b", "time_origin": 2.0}]
        page.doc_identity = lambda: seq.pop(0)
        r = gates.observe_page(page)
        self.assertEqual(r.state, "loading")
        self.assertTrue(r.awaiting_page)

    def test_observe_page_invalid_snapshot_and_valid(self):
        raw = ScriptedRaw()

        def run_js(script, *args, timeout=5.0):
            if "performance.timeOrigin" in script:
                return {"nonce": "a", "time_origin": 1.0}
            if "const url = location.protocol === 'https:'" in script:
                return ["x"]
            return None
        raw.run_js = run_js
        page = Page(raw)
        r = gates.observe_page(page)
        self.assertEqual(r.state, "loading")
        self.assertTrue(r.awaiting_page)

        raw.snapshot = ["https://www.usvisascheduling.com/zh-CN/SignIn", "Sign In", "Apply for a U.S. Visa",
                        True, False, 200, False, "Sign In", 7, True]
        orig = raw.run_js

        def run_js2(script, *args, timeout=5.0):
            if "const url = location.protocol === 'https:'" in script:
                return list(raw.snapshot)
            return orig(script, *args, timeout=timeout)
        raw.run_js = run_js2
        r2 = gates.observe_page(page)
        self.assertEqual(r2.state, "ready")
        self.assertEqual(r2.page_kind, "sign_in")
        self.assertEqual(r2.nav_count, 7)

    def test_dialog_handler_accepts_alert_dismisses_confirm_and_logs(self):
        callbacks = {}
        immediate_flags = {}
        cdp_calls = []

        class _Driver:
            def set_callback(self, event, fn, immediate=False):
                callbacks[event] = fn
                immediate_flags[event] = immediate

        class _Raw:
            _driver = _Driver()

            def run_cdp(self, method, **kwargs):
                cdp_calls.append((method, kwargs))
                return {}

        logs = []
        page = Page(_Raw())
        self.assertTrue(page.install_dialog_handler(lambda level, msg: logs.append((level, msg))))
        self.assertFalse(page.install_dialog_handler(lambda level, msg: logs.append((level, msg))))
        self.assertIn("Page.javascriptDialogOpening", callbacks)
        self.assertTrue(immediate_flags["Page.javascriptDialogOpening"])

        callbacks["Page.javascriptDialogOpening"](
            type="alert",
            message="An error has occurred!",
            url="https://www.usvisascheduling.com/zh-CN/schedule/",
        )
        self.assertEqual(page.last_dialog["message"], "An error has occurred!")
        self.assertEqual(cdp_calls[-1], ("Page.handleJavaScriptDialog", {"accept": True}))
        self.assertIn("An error has occurred!", logs[-1][1])
        self.assertIn("已自动确认关闭", logs[-1][1])

        callbacks["Page.javascriptDialogOpening"](
            type="confirm",
            message="Are you sure?",
            url="https://www.usvisascheduling.com/zh-CN/schedule/",
        )
        self.assertEqual(cdp_calls[-1], ("Page.handleJavaScriptDialog", {"accept": False}))
        self.assertIn("已自动取消关闭", logs[-1][1])

    def test_wait_page_success_and_timeout(self):
        clock = FakeMonotonic(100.0)
        sleeps = []

        def sleep(s):
            sleeps.append(s)
            clock.advance(s)
        calls = []

        def obs(page):
            calls.append(1)
            return gates.Result("loading" if len(calls) < 3 else "ready", "d", page_kind="sign_in")
        with mock.patch("usvisa_v3.gates.observe_page", side_effect=obs):
            r = gates.wait_page(None, lambda o: o.state == "ready", timeout=2.0,
                                mono=clock, sleep=sleep)
        self.assertEqual(r.state, "ready")
        self.assertEqual(len(calls), 3)
        self.assertTrue(all(s <= 0.25 for s in sleeps))

        clock2 = FakeMonotonic(100.0)
        sleeps2 = []
        with mock.patch("usvisa_v3.gates.observe_page",
                        return_value=gates.Result("loading", "等待")):
            r2 = gates.wait_page(None, lambda o: o.state == "ready", timeout=0.5,
                                 mono=clock2, sleep=lambda s: (sleeps2.append(s), clock2.advance(s)))
        self.assertEqual(r2.state, "timeout")


if __name__ == "__main__":
    unittest.main()
