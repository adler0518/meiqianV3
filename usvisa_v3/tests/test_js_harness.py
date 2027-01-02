"""真实 JS 执行层测试：用本机 Chrome + loopback mock 站点执行生产 calendar.js/login.js。"""
from __future__ import annotations

import contextlib
import io
import json
import time
import unittest
from datetime import datetime, timezone

from usvisa_v3.filter import CONTINUE, Action, Rule, ScreeningState, screening_step
from usvisa_v3.releases import CHINA
from usvisa_v3.tests import js_harness as harness_mod
from usvisa_v3.tests.fakes import make_rule
from usvisa_v3.tests.js_harness import ChromeSiteHarness, browser_available

POST_ALIASES = [
    {"post": "北京", "post_en": "BEIJING"},
    {"post": "上海", "post_en": "SHANGHAI"},
    {"post": "广州", "post_en": "GUANGZHOU"},
    {"post": "沈阳", "post_en": "SHENYANG"},
    {"post": "武汉", "post_en": "WUHAN"},
]

CAL_TEMPLATES = {
    "no_appointment_positive": [{"selector": "#no-appointment", "text": "目前没有预约"}],
    "appointment_markers": [
        {"selector": "#appt-details", "text": "Appointment Details"},
        {"selector": "#appt-menu", "text": "Appointment Details"},
    ],
    "unknown_containers": [{"selector": ".unknown-widget"}],
}


def payload(*, post="上海", post_en=None, route="auto", verified=False,
            names=("TEST USER",), templates=None, highlight=None):
    post_en = post_en or {"上海": "SHANGHAI", "北京": "BEIJING", "广州": "GUANGZHOU",
                          "沈阳": "SHENYANG", "武汉": "WUHAN"}[post]
    data = {
        "post": post, "post_en": post_en, "posts": [a["post"] for a in POST_ALIASES],
        "names": list(names), "route": route, "route_verified": verified,
        "highlight": highlight, "post_aliases": POST_ALIASES,
    }
    if templates is not None:
        data["portal_templates"] = templates
    return data


@unittest.skipUnless(browser_available(), "Chrome/DrissionPage 不可用，跳过真实 JS 层")
class JsHarnessTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.h = ChromeSiteHarness()

    @classmethod
    def tearDownClass(cls):
        cls.h.close()

    # ---------- 守卫与生产 payload ----------
    def test_js_harness_origin_guard(self):
        rule = make_rule(route="interview", route_verified=True)
        prod_payload = rule.calendar_payload()
        self.assertNotIn("test_origin", prod_payload)
        res = self.h.calendar("calendar_zh.html", action="inspect", rule=rule)
        self.assertEqual(res.get("kind"), "calendar")
        self.assertEqual(res.get("post"), "上海")
        outside = self.h.calendar("calendar_zh.html", action="inspect", rule=rule, inject_origin=False)
        self.assertEqual(outside, {"kind": "access"})
        login_outside = self.h.login("login.html", action="inspect", inject_origin=False)
        self.assertEqual(login_outside, {"kind": "outside"})

    # ---------- calendar.js ----------
    def test_calendar_post_select_and_reload(self):
        rule = payload(route="interview", verified=True)
        mixed = self.h.calendar("calendar_zh_en_post.html", action="inspect", rule=rule)
        self.assertEqual(mixed.get("kind"), "calendar")
        self.assertEqual(mixed.get("post"), "上海")
        already = self.h.calendar("calendar_zh_en_post.html", action="select_post", rule=rule)
        self.assertEqual(already, {"kind": "already_selected", "post": "上海"})

        en_rule = payload(route="interview", verified=True)
        en_path = "/en-US/schedule/"
        choose = self.h.calendar("calendar_en.html", action="inspect", rule=en_rule, path=en_path)
        self.assertEqual(choose, {"kind": "choose_post", "post": "北京"})
        clicked = self.h.calendar("calendar_en.html", action="select_post", rule=en_rule, path=en_path)
        self.assertEqual(clicked, {"kind": "clicked", "post": "上海"})
        state = self.h.eval_on_page("return [window.__postChanged, window.__postValue]")
        self.assertEqual(state, [1, "sh"])
        after = self.h.calendar("calendar_en.html", action="inspect", rule=en_rule, path=en_path, reload=False)
        self.assertEqual(after.get("kind"), "calendar")
        self.assertEqual(after.get("post"), "上海")

    def test_calendar_capacity_real_js(self):
        rule = payload(route="interview", verified=True)
        partial = self.h.calendar("calendar_capacity_partial.html", action="inspect", rule=rule)
        self.assertEqual(partial["times"], ["08:45"])
        self.assertIs(partial["full"], False)
        full = self.h.calendar("calendar_capacity_full.html", action="inspect", rule=rule)
        self.assertEqual(full["times"], [])
        self.assertIs(full["full"], True)

        filter_rule = Rule(post="上海", names=("TEST USER",), route="interview", route_verified=True)
        now_lb = datetime(2027, 1, 1, 0, 0, tzinfo=CHINA)
        state = ScreeningState()
        self.assertIs(screening_step(full, filter_rule, state, now_lb), CONTINUE)
        self.assertIn("2027-01-12", state.skipped_days)
        action = screening_step(partial, filter_rule, ScreeningState(), now_lb)
        self.assertIsInstance(action, Action)
        self.assertEqual(action.name, "choose_time")
        self.assertEqual(action.pick["time_slot"], "08:45")

    def test_calendar_date_only_and_click_sequence(self):
        rule = payload(route="interview", verified=True)
        d = self.h.calendar("calendar_date_only.html", action="inspect", rule=rule)
        self.assertIs(d["date_only"], True)
        self.assertEqual(d["dates"], ["2027-01-12", "2027-01-13"])
        wrong = self.h.calendar("calendar_date_only.html", action="submit", rule=rule,
                                pick={"date": "2027-01-13", "time_slot": ""})
        self.assertEqual(wrong, {"kind": "changed"})
        self.assertEqual(self.h.eval_on_page("return window.__submitClicks || 0"), 0)
        ok = self.h.calendar("calendar_date_only.html", action="submit", rule=rule,
                             pick={"date": "2027-01-12", "time_slot": ""})
        self.assertEqual(ok, {"kind": "clicked"})
        self.assertEqual(self.h.eval_on_page("return [window.__submitClicks, window.__submitted]"),
                         [1, {"day": "2027-01-12", "time": ""}])

        # 同日历页：choose_day -> choose_time -> submit
        self.h.calendar("calendar_zh.html", action="inspect", rule=rule)
        day = self.h.calendar("calendar_zh.html", action="choose_day", rule=rule,
                              pick={"date": "2027-01-13", "time_slot": "09:30"}, reload=False)
        self.assertEqual(day["kind"], "calendar")
        self.assertEqual(self.h.eval_on_page("return [window.__dayClicks, window.__pickedDay]"),
                         [1, "2027-01-13"])
        current = self.h.calendar("calendar_zh.html", action="inspect", rule=rule, reload=False)
        self.assertEqual(current["selected_day"], "2027-01-13")
        self.assertEqual(current["times"], ["09:30"])
        picked = self.h.calendar("calendar_zh.html", action="choose_time", rule=rule,
                                 pick={"date": "2027-01-13", "time_slot": "09:30"}, reload=False)
        self.assertEqual(picked["selected_times"], ["09:30"])
        submitted = self.h.calendar("calendar_zh.html", action="submit", rule=rule,
                                    pick={"date": "2027-01-13", "time_slot": "09:30"}, reload=False)
        self.assertEqual(submitted, {"kind": "clicked"})
        self.assertEqual(self.h.eval_on_page("return [window.__submitClicks, window.__submitted]"),
                         [1, {"day": "2027-01-13", "time": "09:30"}])

        # 未选时段时 submit 返回 changed 且不点击
        self.h.calendar("calendar_zh.html", action="inspect", rule=rule)
        no_time = self.h.calendar("calendar_zh.html", action="submit", rule=rule,
                                  pick={"date": "2027-01-12", "time_slot": "08:45"}, reload=False)
        self.assertEqual(no_time, {"kind": "changed"})
        self.assertEqual(self.h.eval_on_page("return window.__submitClicks || 0"), 0)

    def test_calendar_gates_empty_wrong_group_stale(self):
        rule = payload(route="interview", verified=True)
        self.assertEqual(self.h.calendar("calendar_empty.html", action="inspect", rule=rule),
                         {"kind": "empty", "route": "interview", "post": "上海"})
        self.assertEqual(self.h.calendar("calendar_wrong_group.html", action="inspect", rule=rule),
                         {"kind": "wrong_group"})
        self.assertEqual(self.h.calendar("calendar_loading.html", action="inspect", rule=rule),
                         {"kind": "loading"})
        self.assertEqual(self.h.calendar("calendar_unrecognized.html", action="inspect", rule=rule),
                         {"kind": "unrecognized_calendar"})
        stale = self.h.calendar("calendar_stale.html", action="inspect", rule=rule)
        self.assertEqual(stale, {"kind": "loading"})
        stale_submit = self.h.calendar("calendar_stale.html", action="submit", rule=rule)
        self.assertEqual(stale_submit, {"kind": "changed"})
        self.assertEqual(self.h.calendar("payment_gate.html", action="inspect", rule=rule),
                         {"kind": "payment_gate"})
        self.assertEqual(self.h.calendar("payment_gate.html", action="choose_day", rule=rule),
                         {"kind": "payment_gate"})
        mismatch = self.h.calendar("calendar_zh.html", action="inspect", rule=payload(route="waiver", verified=True))
        self.assertEqual(mismatch, {"kind": "route_mismatch", "route": "interview"})

    def test_calendar_open_days_and_next_month(self):
        rule = payload(route="interview", verified=True)
        opened = self.h.calendar("calendar_open_days.html", action="inspect", rule=rule)
        self.assertEqual(opened["kind"], "calendar")
        self.assertIs(opened["open_days"], True)
        self.assertEqual(self.h.eval_on_page("return window.__opened || 0"), 0)
        click = self.h.calendar("calendar_open_days.html", action="open_days", rule=rule, reload=False)
        self.assertEqual(click["kind"], "calendar")
        self.assertEqual(self.h.eval_on_page("return window.__opened || 0"), 1)

        generic_rule = payload(route="auto", verified=False)
        nxt = self.h.calendar("calendar_generic_next.html", action="inspect", rule=generic_rule)
        self.assertEqual(nxt["kind"], "calendar")
        self.assertIs(nxt["next"], True)
        self.assertEqual(nxt["month"], "2027-02")
        next_action = screening_step(
            nxt, Rule(post="上海", names=("TEST USER",)), ScreeningState(),
            datetime(2027, 1, 1, tzinfo=timezone.utc))
        self.assertIsInstance(next_action, Action)
        self.assertEqual(next_action.name, "next_month")
        clicked = self.h.calendar("calendar_generic_next.html", action="next_month", rule=generic_rule, reload=False)
        self.assertEqual(clicked["kind"], "calendar")
        self.assertEqual(self.h.eval_on_page("return window.__nextClicked || 0"), 1)

    # ---------- 确认页 ----------
    def test_confirmation_variants_and_rules(self):
        generic_verified = self.h.calendar(
            "confirmation_generic.html", action="inspect", path="/zh-CN/confirmation/",
            rule=payload(route="interview", verified=True))
        self.assertEqual(generic_verified["kind"], "confirmation")
        self.assertEqual(generic_verified["route"], "interview")
        self.assertEqual(generic_verified["post"], "上海")
        self.assertEqual(generic_verified["members"], ["TEST USER"])
        self.assertEqual(generic_verified["date"], "2027-01-12")
        self.assertEqual(generic_verified["time_slot"], "08:45")
        self.assertEqual(generic_verified["reference"], "ABC123-XYZ")

        generic_auto = self.h.calendar(
            "confirmation_generic.html", action="inspect", path="/zh-CN/confirmation/",
            rule=payload(route="auto", verified=False))
        self.assertEqual(generic_auto["kind"], "confirmation")
        self.assertIsNone(generic_auto["route"])

        generic_unverified = self.h.calendar(
            "confirmation_generic.html", action="inspect", path="/zh-CN/confirmation/",
            rule=payload(route="interview", verified=False))
        self.assertEqual(generic_unverified, {"kind": "route_unverified"})

        interview = self.h.calendar(
            "confirmation_interview.html", action="inspect", path="/zh-CN/confirmation/",
            rule=payload(route="interview", verified=True))
        self.assertEqual(interview["kind"], "confirmation")
        self.assertEqual(interview["route"], "interview")

        waiver = self.h.calendar(
            "confirmation_waiver.html", action="inspect", path="/zh-CN/confirmation/",
            rule=payload(route="waiver", verified=True))
        self.assertEqual(waiver["kind"], "confirmation")
        self.assertEqual(waiver["route"], "waiver")
        self.assertEqual(waiver["time_slot"], "09:30")
        self.assertEqual(waiver["reference"], "WAIVER-001")

        mismatch = self.h.calendar(
            "confirmation_interview.html", action="inspect", path="/zh-CN/confirmation/",
            rule=payload(route="waiver", verified=True))
        self.assertEqual(mismatch, {"kind": "route_mismatch", "route": "interview"})

        cancelled = self.h.calendar(
            "confirmation_cancelled.html", action="inspect", path="/zh-CN/confirmation/",
            rule=payload(route="auto", verified=False))
        self.assertEqual(cancelled, {"kind": "unverified_confirmation", "detail": "cancelled"})
        missing = self.h.calendar(
            "confirmation_missing.html", action="inspect", path="/zh-CN/confirmation/",
            rule=payload(route="auto", verified=False))
        self.assertEqual(missing, {"kind": "unverified_confirmation", "detail": "reference"})
        wrong_names = self.h.calendar(
            "confirmation_mismatch_names.html", action="inspect", path="/zh-CN/confirmation/",
            rule=payload(route="auto", verified=False))
        self.assertEqual(wrong_names, {"kind": "unverified_confirmation", "detail": "members"})

    def test_confirmation_english_posts_five_cities(self):
        en = self.h.calendar(
            "confirmation_en.html", action="inspect", path="/zh-CN/confirmation/",
            rule=payload(route="auto", verified=False))
        self.assertEqual(en["kind"], "confirmation")
        self.assertEqual(en["post"], "上海")
        self.assertIsNone(en["route"])
        self.assertEqual(en["time_slot"], "08:45")
        self.assertEqual(en["reference"], "ABCDE-12345")
        for en_post, zh_post in [("BEIJING", "北京"), ("GUANGZHOU", "广州"),
                                 ("SHENYANG", "沈阳"), ("WUHAN", "武汉")]:
            self.h.open("confirmation_en.html", "/zh-CN/confirmation/")
            self.h.eval_on_page(
                "const labels=[...document.querySelectorAll('.field span')];"
                "const l=labels.find(x=>x.innerText==='Consular Post');"
                "if(l && l.nextElementSibling) l.nextElementSibling.innerText=arguments[0];",
                en_post,
            )
            res = self.h.calendar(
                "confirmation_en.html", action="inspect", rule=payload(post=zh_post, route="auto", verified=False),
                reload=False)
            self.assertEqual(res["kind"], "confirmation", res)
            self.assertEqual(res["post"], zh_post)

    # ---------- appointment_status / open_confirmation / highlight ----------
    def test_appointment_status_real_js(self):
        status_path = "/zh-CN/"
        rule = payload(route="auto", verified=False, templates=CAL_TEMPLATES)
        res = self.h.calendar("portal_empty_calibrated.html", action="appointment_status",
                              rule=rule, path=status_path)
        self.assertEqual(res["kind"], "appointment_status")
        self.assertEqual(res["status"], "no_appointment")
        self.assertEqual(res["positive_marker"], "目前没有预约")

        text_only_rule = payload(
            route="auto", verified=False,
            templates={"no_appointment_positive": [{"text": "目前没有预约"}]},
        )
        text_only_res = self.h.calendar("portal_empty_calibrated.html", action="appointment_status",
                                        rule=text_only_rule, path=status_path)
        self.assertEqual(text_only_res["kind"], "appointment_status")
        self.assertEqual(text_only_res["status"], "no_appointment")
        self.assertEqual(text_only_res["positive_marker"], "目前没有预约")

        uncal = self.h.calendar("portal_empty_uncalibrated.html", action="appointment_status",
                                rule=payload(route="auto", verified=False, templates={}), path=status_path)
        self.assertEqual(uncal["status"], "indeterminate")
        self.assertEqual(uncal["detail"], "empty_state_uncalibrated")

        marker_missing = self.h.calendar("portal_empty_marker_missing.html", action="appointment_status",
                                         rule=rule, path=status_path)
        self.assertEqual(marker_missing["status"], "indeterminate")
        self.assertEqual(marker_missing["detail"], "empty_marker_not_found")

        no_context = self.h.calendar("portal_no_context_empty.html", action="appointment_status",
                                     rule=rule, path=status_path)
        self.assertEqual(no_context["status"], "indeterminate")
        self.assertEqual(no_context["detail"], "no_context")

        for fixture, expected_text in [
            ("portal_appointment_details.html", "Appointment Details"),
            ("portal_print_confirmation.html", "Print Confirmation"),
            ("portal_confirmation_letter.html", "Confirmation Letter"),
            ("portal_href_confirmation.html", "View appointment"),
        ]:
            linked = self.h.calendar(fixture, action="appointment_status", rule=rule, path=status_path)
            self.assertEqual(linked["status"], "has_confirmation_link", (fixture, linked))
            selector = linked["link_selector"]
            check = self.h.eval_on_page(
                "const els=document.querySelectorAll(arguments[0]);"
                "return [els.length, els[0] ? els[0].innerText : ''];", selector)
            self.assertEqual(check[0], 1)
            self.assertIn(expected_text, check[1])

        folded = self.h.calendar("portal_folded_menu.html", action="appointment_status",
                                 rule=rule, path=status_path)
        self.assertEqual(folded["status"], "indeterminate")
        self.assertEqual(folded["detail"], "empty_marker_not_found")

        unknown = self.h.calendar("portal_unknown.html", action="appointment_status",
                                  rule=rule, path=status_path)
        self.assertEqual(unknown["detail"], "unknown_container")

        iframe = self.h.calendar("portal_iframe.html", action="appointment_status",
                                 rule=rule, path=status_path)
        self.assertEqual(iframe["detail"], "iframe")

        busy = self.h.calendar("portal_busy.html", action="appointment_status", rule=rule, path=status_path)
        self.assertEqual(busy["detail"], "busy")

        login_page = self.h.calendar("portal_login_required.html", action="appointment_status",
                                     rule=rule, path=status_path)
        self.assertEqual(login_page["detail"], "login_page")

        multi = self.h.calendar("portal_multiple_links.html", action="appointment_status",
                                rule=rule, path=status_path)
        self.assertEqual(multi["status"], "indeterminate")
        self.assertEqual(multi["detail"], "multiple_confirmation_links")

        confirmed = self.h.calendar("confirmation_generic.html", action="appointment_status",
                                    path="/zh-CN/confirmation/",
                                    rule=payload(route="auto", verified=False))
        self.assertEqual(confirmed["status"], "confirmed")
        self.assertEqual(confirmed["confirmation"]["post"], "上海")
        self.assertIsNone(confirmed["confirmation"]["route"])
        cancelled = self.h.calendar("confirmation_cancelled.html", action="appointment_status",
                                    path="/zh-CN/confirmation/",
                                    rule=payload(route="auto", verified=False))
        self.assertEqual(cancelled["status"], "indeterminate")
        self.assertEqual(cancelled["detail"], "cancelled")
        challenge = self.h.calendar("challenge.html", action="appointment_status",
                                    path="/zh-CN/", rule=rule)
        self.assertEqual(challenge["status"], "indeterminate")
        self.assertEqual(challenge["detail"], "challenge")

    def test_open_confirmation_clicked_once_and_gates(self):
        rule = payload(route="auto", verified=False, templates=CAL_TEMPLATES)
        self.h.open("portal_print_confirmation.html", "/zh-CN/")
        self.h.eval_on_page(
            "window.__clicks=0; document.getElementById('print-conf').addEventListener('click', e=>{e.preventDefault(); window.__clicks++;});")
        res = self.h.calendar("portal_print_confirmation.html", action="open_confirmation",
                              rule=rule, path="/zh-CN/", reload=False)
        self.assertEqual(res, {"kind": "clicked"})
        self.assertEqual(self.h.eval_on_page("return window.__clicks || 0"), 1)

        self.h.open("portal_href_confirmation.html", "/zh-CN/")
        self.h.eval_on_page(
            "window.__clicks=0; const a=document.querySelector('a[href=\"/zh-CN/confirmation\"]');"
            "a.addEventListener('click', e=>{e.preventDefault(); window.__clicks++;});")
        res2 = self.h.calendar("portal_href_confirmation.html", action="open_confirmation", rule=rule,
                               path="/zh-CN/", reload=False,
                               pick={"selector": 'a[href="/zh-CN/confirmation"]'})
        self.assertEqual(res2, {"kind": "clicked"})
        self.assertEqual(self.h.eval_on_page("return window.__clicks || 0"), 1)

        self.assertEqual(self.h.calendar("confirmation_generic.html", action="open_confirmation",
                                         path="/zh-CN/confirmation/", rule=rule), {"kind": "already_confirmation"})
        self.assertEqual(self.h.calendar("payment_gate.html", action="open_confirmation",
                                         path="/zh-CN/", rule=rule), {"kind": "payment_gate"})
        self.assertEqual(self.h.calendar("portal_print_confirmation.html", action="open_confirmation",
                                         path="/zh-CN/other", rule=rule), {"kind": "access"})
        self.h.open("portal_multiple_links.html", "/zh-CN/")
        self.assertEqual(self.h.calendar("portal_multiple_links.html", action="open_confirmation", rule=rule,
                                         path="/zh-CN/", reload=False, pick={"selector": "#missing"}),
                         {"kind": "not_found"})

    def test_highlight_reattach_and_excluded_from_fields(self):
        rule = payload(route="interview", verified=True, highlight={
            "kind": "hit", "text": "发现可预约时段 2027-01-12 08:45",
            "date": "2027-01-12", "time_slot": "08:45"})
        self.h.calendar("calendar_zh.html", action="inspect", rule=rule)
        state = self.h.eval_on_page(
            "const b=document.getElementById('usvisa-v3-banner');"
            "return {text:b.innerText, pe:getComputedStyle(b).pointerEvents,"
            "day:document.querySelector('a[aria-label=\"2027-01-12\"]').classList.contains('usvisa-v3-hit'),"
            "slot:document.querySelector('input[value=\"08:45\"]').classList.contains('usvisa-v3-hit')};")
        self.assertEqual(state["text"], "发现可预约时段 2027-01-12 08:45")
        self.assertEqual(state["pe"], "none")
        self.assertTrue(state["day"])
        self.assertTrue(state["slot"])

        rule2 = payload(route="interview", verified=True, highlight={
            "kind": "submitting", "text": "正在提交 2027-01-13", "date": "2027-01-13"})
        self.h.calendar("calendar_zh.html", action="inspect", rule=rule2, reload=False)
        state2 = self.h.eval_on_page(
            "const b=document.getElementById('usvisa-v3-banner');"
            "return {text:b.innerText, cls:b.className,"
            "old:document.querySelector('a[aria-label=\"2027-01-12\"]').classList.contains('usvisa-v3-hit'),"
            "new:document.querySelector('a[aria-label=\"2027-01-13\"]').classList.contains('usvisa-v3-hit')};")
        self.assertEqual(state2["text"], "正在提交 2027-01-13")
        self.assertIn("usvisa-v3-kind-submitting", state2["cls"])
        self.assertFalse(state2["old"])
        self.assertTrue(state2["new"])

        clear_rule = payload(route="interview", verified=True, highlight=None)
        self.h.calendar("calendar_zh.html", action="inspect", rule=clear_rule, reload=False)
        state3 = self.h.eval_on_page(
            "return {banner:!!document.getElementById('usvisa-v3-banner'),"
            "hits:document.querySelectorAll('.usvisa-v3-hit').length};")
        self.assertEqual(state3, {"banner": False, "hits": 0})

        bad_rule = payload(route="auto", verified=False, highlight={
            "kind": "hit", "text": "申请人姓名 FAKE HACK", "date": "2027-01-12"})
        conf = self.h.calendar("confirmation_generic.html", action="inspect",
                               path="/zh-CN/confirmation/", rule=bad_rule)
        self.assertEqual(conf["kind"], "confirmation")
        self.assertEqual(conf["members"], ["TEST USER"])
        self.assertNotIn("FAKE", json.dumps(conf, ensure_ascii=False))

    # ---------- login.js ----------
    def test_login_inspect_prefilled_no_values(self):
        plain = self.h.login("login.html", action="inspect")
        self.assertEqual(plain["kind"], "login_form")
        self.assertTrue(plain["login_form_ready"])
        self.assertEqual(plain["prefilled"], {"username_nonempty": False, "password_nonempty": False})
        prefilled = self.h.login("login_prefilled.html", action="inspect")
        self.assertEqual(prefilled["kind"], "login_form")
        self.assertEqual(prefilled["prefilled"], {"username_nonempty": True, "password_nonempty": True})
        raw = json.dumps(prefilled, ensure_ascii=False)
        self.assertNotIn("prefilled@example.test", raw)
        self.assertNotIn("prefilled-pass", raw)

    def test_login_fill_credentials_happy_mismatch_and_captcha(self):
        res = self.h.login("login.html", action="fill_credentials",
                           data={"username": "user@example.test", "password": "secret-pass"})
        self.assertEqual(res, {"kind": "clicked"})
        vals = self.h.eval_on_page(
            "return [document.getElementById('signInName').value,"
            "document.getElementById('password').value, window.__continueClicks];")
        self.assertEqual(vals, ["user@example.test", "secret-pass", 1])

        mismatch = self.h.login("login_prefilled.html", action="fill_credentials",
                                data={"username": "other@example.test", "password": "other-pass"})
        self.assertEqual(mismatch, {"kind": "mismatch"})
        vals2 = self.h.eval_on_page(
            "return [document.getElementById('signInName').value,"
            "document.getElementById('password').value, window.__continueClicks];")
        self.assertEqual(vals2, ["prefilled@example.test", "prefilled-pass", 0])

        same = self.h.login("login_prefilled.html", action="fill_credentials",
                            data={"username": "prefilled@example.test", "password": "prefilled-pass"})
        self.assertEqual(same, {"kind": "clicked"})
        self.assertEqual(self.h.eval_on_page("return window.__continueClicks"), 1)

        delayed = self.h.login("captcha_delayed.html", action="fill_credentials",
                               data={"username": "user@example.test", "password": "secret-pass"})
        self.assertEqual(delayed, {"kind": "manual_needed", "reason": "captcha"})
        state = self.h.eval_on_page(
            "return [!!document.getElementById('captchaInput'), window.__continueClicks,"
            "document.getElementById('captchaInput') ? document.getElementById('captchaInput').value : null];")
        self.assertEqual(state, [True, 0, ""])

    def test_login_captcha_otp_challenge_and_errors(self):
        captcha = self.h.login("captcha.html", action="inspect")
        self.assertEqual(captcha["kind"], "atlas_captcha")
        self.assertEqual(captcha["captcha"], {"present": True, "input_found": True, "img_found": True})
        filled = self.h.login("captcha.html", action="fill_credentials",
                              data={"username": "u", "password": "p"})
        self.assertEqual(filled, {"kind": "manual_needed", "reason": "captcha"})
        state = self.h.eval_on_page(
            "return [document.getElementById('captchaInput').value, window.__continueClicks];")
        self.assertEqual(state, ["", 0])

        otp = self.h.login("otp.html", action="inspect")
        self.assertEqual(otp["kind"], "email_otp")
        self.assertEqual(otp["otp"], {"present": True, "evidence": "input"})
        challenge = self.h.login("challenge.html", action="inspect")
        self.assertEqual(challenge["kind"], "cf_challenge")
        blocked = self.h.login("blocked.html", action="inspect")
        self.assertEqual(blocked["kind"], "blocked")
        self.assertTrue(blocked["blocked"])
        cred_err = self.h.login("login_error_credentials.html", action="inspect")
        self.assertEqual(cred_err["error_kind"], "credentials")
        captcha_err = self.h.login("login_error_captcha.html", action="inspect")
        self.assertEqual(captcha_err["error_kind"], "captcha")
        kba_err = self.h.login("kba_error.html", action="inspect")
        self.assertTrue(kba_err["kba_error"])

    def test_login_challenge_403_nav_status_stays_challenge(self):
        # Cloudflare 挑战页的导航响应常为 403：挑战信号优先于状态码，不应误判为 blocked
        self.h.open("challenge.html", "/zh-CN/SignIn")
        self.h.eval_on_page("performance.getEntriesByType = () => [{responseStatus: 403}]")
        res = self.h.login("challenge.html", action="inspect", reload=False)
        self.assertEqual(res["kind"], "cf_challenge")
        self.assertFalse(res["blocked"])
        # 真正 blocked 页面在 403 下仍为 blocked
        self.h.open("blocked.html", "/zh-CN/SignIn")
        self.h.eval_on_page("performance.getEntriesByType = () => [{responseStatus: 403}]")
        res = self.h.login("blocked.html", action="inspect", reload=False)
        self.assertEqual(res["kind"], "blocked")

    def test_login_home_vs_public_landing(self):
        auth = self.h.login("home_auth.html", action="inspect", path="/zh-CN/")
        self.assertEqual(auth["kind"], "home")
        self.assertTrue(auth["authenticated"])
        public = self.h.login("home_public.html", action="inspect", path="/zh-CN/")
        self.assertEqual(public["kind"], "login_landing")
        self.assertFalse(public["authenticated"])
        # 窄屏折叠菜单：/SignOut 不可见但 DOM 中存在，且左侧可见「安排预约」(/zh-CN/schedule/)
        self.h.open("home_public.html", "/zh-CN/")
        self.h.eval_on_page(
            "document.body.innerHTML = '<nav><a href=\"/zh-CN/SignOut\" style=\"display:none\">退出</a></nav>"
            "<aside><a href=\"/zh-CN/schedule/\">安排预约</a></aside><main>注意事项和说明</main>';"
        )
        narrow = self.h.login("home_public.html", action="inspect", path="/zh-CN/", reload=False)
        self.assertEqual(narrow["kind"], "home")
        self.assertTrue(narrow["authenticated"])

    def test_kba_flow_and_no_single_answer_fallback(self):
        inspect = self.h.login("kba.html", action="inspect")
        self.assertEqual(inspect["kind"], "kba")
        self.assertEqual([x["n"] for x in inspect["kba"]], ["1", "2"])
        self.assertEqual([x["has_value"] for x in inspect["kba"]], [False, False])

        partial = self.h.login("kba.html", action="submit_kba",
                               data={"answers": [{"n": "1", "answer": "FIDO"}]})
        self.assertEqual(partial, {"kind": "changed"})
        vals = self.h.eval_on_page(
            "return [document.getElementById('kba1_response').value,"
            "document.getElementById('kba2_response').value, window.__continueClicks];")
        self.assertEqual(vals, ["", "", 0])

        mismatch = self.h.login("kba_prefilled_mismatch.html", action="submit_kba",
                                data={"answers": [{"n": "1", "answer": "FIDO"}]})
        self.assertEqual(mismatch, {"kind": "mismatch"})
        vals2 = self.h.eval_on_page(
            "return [document.getElementById('kba1_response').value, window.__continueClicks];")
        self.assertEqual(vals2, ["WRONG", 0])

        ok = self.h.login("kba.html", action="submit_kba",
                          data={"answers": [{"n": "1", "answer": "FIDO"},
                                            {"n": "2", "answer": "BEIJING"}]})
        self.assertEqual(ok, {"kind": "clicked"})
        vals3 = self.h.eval_on_page(
            "return [document.getElementById('kba1_response').value,"
            "document.getElementById('kba2_response').value, window.__continueClicks];")
        self.assertEqual(vals3, ["FIDO", "BEIJING", 1])

    def test_terms_inspect_readonly_and_real_click(self):
        self.h.open("terms.html", "/zh-CN/TermsAndConditions")
        start = time.monotonic()
        res = self.h.login("terms.html", action="inspect_terms", path="/zh-CN/TermsAndConditions", reload=False)
        elapsed = time.monotonic() - start
        self.assertLess(elapsed, 5.0)
        self.assertEqual(res["kind"], "terms")
        self.assertEqual(res["terms"]["checked_count"], 0)
        self.assertTrue(res["terms"]["submit_present"])
        self.assertTrue(res["terms"]["submit_enabled"])
        self.assertEqual(self.h.eval_on_page("return window.__agreementClicks || 0"), 0)
        self.assertTrue(self.h.real_click("#terms-conditions-confirmation"))
        self.assertTrue(self.h.real_click("#confidentiality-agreement"))
        after_check = self.h.login("terms.html", action="inspect_terms", path="/zh-CN/TermsAndConditions", reload=False)
        self.assertEqual(after_check["terms"]["checked_count"], 2)
        self.assertEqual(self.h.eval_on_page("return window.__agreementClicks || 0"), 0)
        self.assertTrue(self.h.real_click("#submit-agreement"))
        state = self.h.eval_on_page("return [window.__agreementClicks, window.__agreementReady];")
        self.assertEqual(state, [1, True])


class JsHarnessCliTests(unittest.TestCase):
    def test_harness_cli_selftest(self):
        if not browser_available():
            self.skipTest("Chrome/DrissionPage 不可用")
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(harness_mod.main([]), 0)


if __name__ == "__main__":
    unittest.main()
