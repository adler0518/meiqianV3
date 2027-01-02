"""CF 挑战自动点击单测：状态机、零 JS 注入、事件链、异常兜底。"""
from __future__ import annotations

import random
import unittest

from usvisa_v3.challenge_click import (
    MAX_FAIL_STREAK,
    OBSERVE_MAX_SECONDS,
    ChallengeAutoClicker,
    PLAN_DELAY_MAX,
)
from usvisa_v3.main_loop import InstanceRunner


def _quad(cx, cy, half=12.0):
    return [cx - half, cy - half, cx + half, cy - half, cx + half, cy + half, cx - half, cy + half]


class FakeRawPage:
    """记录 CDP 调用并返回可配置响应的假 raw page。"""

    def __init__(self, checkbox_quad=None, frame_quad=None):
        self.calls = []  # (method, params)
        self.checkbox_quad = checkbox_quad
        self.frame_quad = frame_quad

    def run_cdp(self, method, **params):
        self.calls.append((method, dict(params)))
        if method == "DOM.getDocument":
            return {"root": {"nodeId": 1}}
        if method == "DOM.querySelector":
            sel = str(params.get("selector", ""))
            if "checkbox" in sel or "ctp-checkbox" in sel or "#challenge-stage" in sel:
                return {"nodeId": 2} if self.checkbox_quad else {"nodeId": 0}
            if "challenges.cloudflare.com" in sel or "captcha" in sel:
                return {"nodeId": 3} if self.frame_quad else {"nodeId": 0}
            return {"nodeId": 0}
        if method == "DOM.getBoxModel":
            nid = params.get("nodeId")
            quad = self.checkbox_quad if nid == 2 else self.frame_quad
            return {"model": {"content": quad}} if quad else {}
        return {}


class FakePage:
    def __init__(self, raw):
        self.raw_page = raw


class AutoClickStateMachineTests(unittest.TestCase):
    def _clicker(self, raw, **kw):
        logs = []
        kw.setdefault("rng", random.Random(42))
        kw.setdefault("sleep", lambda s: None)
        kw.setdefault("log_fn", lambda lvl, msg: logs.append((lvl, msg)))
        clicker = ChallengeAutoClicker(FakePage(raw), **kw)
        return clicker, logs

    def test_first_tick_plans_delay_without_any_cdp_call(self):
        raw = FakeRawPage(checkbox_quad=_quad(100, 200))
        clicker, _ = self._clicker(raw)
        clicker.on_challenge_active(0.0)
        self.assertFalse(clicker.attempted)
        self.assertEqual(clicker.result, "not_attempted")
        # 计划期零 CDP 调用：挑战页上不产生任何额外痕迹
        self.assertEqual(raw.calls, [])

    def test_click_once_at_plan_time_with_dom_and_input_only(self):
        raw = FakeRawPage(checkbox_quad=_quad(100, 200))
        clicker, logs = self._clicker(raw)
        clicker.on_challenge_active(0.0)
        clicker.on_challenge_active(PLAN_DELAY_MAX + 1.0)
        self.assertTrue(clicker.attempted)
        self.assertEqual(clicker.result, "pending")
        # 只允许 DOM 与 Input 协议域；禁止 Runtime 注入
        methods = [c[0] for c in raw.calls]
        for m in methods:
            self.assertTrue(m.startswith("DOM.") or m.startswith("Input."), m)
        self.assertNotIn("Runtime.evaluate", methods)
        # 拟人事件链：移动 → 按下 → 松开
        input_calls = [c for c in raw.calls if c[0] == "Input.dispatchMouseEvent"]
        types = [c[1].get("type") for c in input_calls]
        self.assertIn("mouseMoved", types)
        self.assertIn("mousePressed", types)
        self.assertIn("mouseReleased", types)
        pressed = [c[1] for c in input_calls if c[1].get("type") == "mousePressed"]
        self.assertEqual(len(pressed), 1)
        self.assertAlmostEqual(pressed[0]["x"], 100.0, delta=0.5)
        self.assertAlmostEqual(pressed[0]["y"], 200.0, delta=0.5)

    def _frame_quad(self):
        return [0.0, 0.0, 300.0, 0.0, 300.0, 65.0, 0.0, 65.0]

    def test_no_second_click_within_same_run(self):
        raw = FakeRawPage(checkbox_quad=_quad(100, 200))
        clicker, _ = self._clicker(raw)
        clicker.on_challenge_active(0.0)
        clicker.on_challenge_active(10.0)
        n_input = sum(1 for c in raw.calls if c[0].startswith("Input."))
        clicker.on_challenge_active(30.0)
        # 观察期只允许 DOM 域读状态，绝不再产生鼠标事件
        self.assertEqual(sum(1 for c in raw.calls if c[0].startswith("Input.")), n_input)
        self.assertEqual(clicker.result, "pending")

    # ---- 点击后按页面反馈判定 ----

    def test_observe_still_visible_stays_pending(self):
        # 复选框一直可见（可能是验证中）不误判失败，继续等待页面反馈
        raw = FakeRawPage(checkbox_quad=_quad(100, 200))
        clicker, _ = self._clicker(raw)
        clicker.on_challenge_active(0.0)
        clicker.on_challenge_active(10.0)
        clicker.on_challenge_active(20.0)
        clicker.on_challenge_active(40.0)
        self.assertEqual(clicker.result, "pending")

    def test_observe_reappearing_checkbox_marks_failed(self):
        raw = FakeRawPage(checkbox_quad=_quad(100, 200))
        clicker, logs = self._clicker(raw)
        clicker.on_challenge_active(0.0)
        clicker.on_challenge_active(10.0)
        n_calls = len(raw.calls)
        raw.checkbox_quad = None       # 复选框消失（验证进行中）
        clicker.on_challenge_active(12.0)
        self.assertEqual(clicker.result, "pending")
        raw.checkbox_quad = _quad(100, 200)  # 复选框重现 → 本次点击无效
        clicker.on_challenge_active(14.0)
        self.assertEqual(clicker.result, "failed")
        self.assertEqual(clicker.fail_reason, "reappeared")
        self.assertFalse(any(c[0].startswith("Input.") for c in raw.calls[n_calls:]))
        self.assertTrue(any("再次出现" in m for _, m in logs))

    def test_observe_reappearing_frame_marks_failed(self):
        raw = FakeRawPage(frame_quad=self._frame_quad())
        clicker, _ = self._clicker(raw)
        clicker.on_challenge_active(0.0)
        clicker.on_challenge_active(10.0)
        raw.frame_quad = None
        clicker.on_challenge_active(12.0)
        self.assertEqual(clicker.result, "pending")
        raw.frame_quad = self._frame_quad()
        clicker.on_challenge_active(14.0)
        self.assertEqual(clicker.result, "failed")
        self.assertEqual(clicker.fail_reason, "reappeared")

    def test_observe_timeout_is_fallback_only(self):
        # 慢网络/过程页：观察上限内不判失败；超上限仍无页面反馈才回退人工
        raw = FakeRawPage(checkbox_quad=_quad(100, 200))
        clicker, _ = self._clicker(raw)
        clicker.on_challenge_active(0.0)
        clicker.on_challenge_active(10.0)
        clicker.on_challenge_active(10.0 + OBSERVE_MAX_SECONDS - 1.0)
        self.assertEqual(clicker.result, "pending")
        clicker.on_challenge_active(10.0 + OBSERVE_MAX_SECONDS + 1.0)
        self.assertEqual(clicker.result, "failed")
        self.assertEqual(clicker.fail_reason, "timeout")

    def test_recovered_after_long_wait_still_marks_passed(self):
        # 页面恢复由主流程 mark_passed，不受观察上限约束
        raw = FakeRawPage(checkbox_quad=_quad(100, 200))
        clicker, _ = self._clicker(raw)
        clicker.on_challenge_active(0.0)
        clicker.on_challenge_active(10.0)
        clicker.on_challenge_active(10.0 + OBSERVE_MAX_SECONDS / 2)
        clicker.mark_passed()
        self.assertEqual(clicker.result, "passed")

    def test_frame_size_mismatch_skips_without_click(self):
        # 非标准尺寸 iframe（compact/非托管）：固定偏移不成立，不盲点
        raw = FakeRawPage(frame_quad=[0.0, 0.0, 150.0, 0.0, 150.0, 140.0, 0.0, 140.0])
        clicker, logs = self._clicker(raw)
        clicker.on_challenge_active(0.0)
        clicker.on_challenge_active(10.0)
        self.assertEqual(clicker.result, "skipped")
        self.assertFalse(any(c[0].startswith("Input.") for c in raw.calls))
        self.assertTrue(any("尺寸非标准" in m for _, m in logs))

    def test_mouse_path_never_negative_coordinates(self):
        # iframe 贴视口左上角时，轨迹起点不得为负坐标（负坐标事件不会派发到页面）
        raw = FakeRawPage(frame_quad=self._frame_quad())
        clicker, _ = self._clicker(raw)
        clicker.on_challenge_active(0.0)
        clicker.on_challenge_active(10.0)
        for method, params in raw.calls:
            if method == "Input.dispatchMouseEvent":
                self.assertGreaterEqual(params["x"], 0.0, params)
                self.assertGreaterEqual(params["y"], 0.0, params)

    def test_missing_checkbox_skips_without_input_events(self):
        raw = FakeRawPage()  # 无 checkbox、无 frame：交互式挑战
        clicker, logs = self._clicker(raw)
        clicker.on_challenge_active(0.0)
        clicker.on_challenge_active(10.0)
        self.assertTrue(clicker.attempted)
        self.assertEqual(clicker.result, "skipped")
        self.assertFalse(any(c[0].startswith("Input.") for c in raw.calls))

    def test_frame_fallback_uses_standard_offset(self):
        raw = FakeRawPage(frame_quad=[0.0, 0.0, 300.0, 0.0, 300.0, 65.0, 0.0, 65.0])
        clicker, _ = self._clicker(raw)
        clicker.on_challenge_active(0.0)
        clicker.on_challenge_active(10.0)
        input_calls = [c for c in raw.calls if c[0] == "Input.dispatchMouseEvent"]
        pressed = [c[1] for c in input_calls if c[1].get("type") == "mousePressed"]
        self.assertEqual(len(pressed), 1)
        self.assertAlmostEqual(pressed[0]["x"], 24.0, delta=0.5)
        self.assertAlmostEqual(pressed[0]["y"], 32.0, delta=0.5)

    def test_no_raw_page_is_skipped_not_raised(self):
        class NoRawPage:
            pass
        clicker = ChallengeAutoClicker(NoRawPage(), rng=random.Random(1), sleep=lambda s: None)
        clicker.on_challenge_active(0.0)
        clicker.on_challenge_active(10.0)
        self.assertEqual(clicker.result, "skipped")

    def test_dom_exception_swallowed_as_skipped(self):
        class BadDom:
            def run_cdp(self, method, **params):
                if method == "DOM.getDocument":
                    raise RuntimeError("dom boom")
                return {}
        clicker = ChallengeAutoClicker(FakePage(BadDom()), rng=random.Random(1),
                                       sleep=lambda s: None)
        clicker.on_challenge_active(0.0)
        clicker.on_challenge_active(10.0)
        self.assertTrue(clicker.attempted)
        self.assertEqual(clicker.result, "skipped")

    def test_input_exception_swallowed_as_failed(self):
        class BadInput:
            def run_cdp(self, method, **params):
                if method == "DOM.getDocument":
                    return {"root": {"nodeId": 1}}
                if method == "DOM.querySelector":
                    sel = str(params.get("selector", ""))
                    return {"nodeId": 2} if "checkbox" in sel else {"nodeId": 0}
                if method == "DOM.getBoxModel":
                    return {"model": {"content": _quad(100, 200)}}
                if method == "Input.dispatchMouseEvent":
                    raise RuntimeError("input boom")
                return {}
        clicker = ChallengeAutoClicker(FakePage(BadInput()), rng=random.Random(1),
                                       sleep=lambda s: None)
        clicker.on_challenge_active(0.0)
        clicker.on_challenge_active(10.0)
        self.assertTrue(clicker.attempted)
        self.assertEqual(clicker.result, "failed")

    def test_mark_passed_only_from_pending(self):
        raw = FakeRawPage(checkbox_quad=_quad(100, 200))
        clicker, _ = self._clicker(raw)
        clicker.mark_passed()
        self.assertEqual(clicker.result, "not_attempted")
        clicker.on_challenge_active(0.0)
        clicker.on_challenge_active(10.0)
        self.assertEqual(clicker.result, "pending")
        clicker.mark_passed()
        self.assertEqual(clicker.result, "passed")
        clicker.mark_failed()
        self.assertEqual(clicker.result, "passed")  # 已通过不再翻转为失败

    def test_mark_failed_from_pending(self):
        raw = FakeRawPage(checkbox_quad=_quad(100, 200))
        clicker, _ = self._clicker(raw)
        clicker.on_challenge_active(0.0)
        clicker.on_challenge_active(10.0)
        clicker.mark_failed()
        self.assertEqual(clicker.result, "failed")
        clicker.mark_passed()
        self.assertEqual(clicker.result, "failed")  # 已失败不再翻转为通过


class _FakeState:
    def __init__(self, streak=0):
        self.data = {"auto_click_fail_streak": streak}
        self.saved = 0

    def save(self):
        self.saved += 1


class MainLoopAutoClickGateTests(unittest.TestCase):
    """main_loop 接入层：插拔式门控、降级阈值、人工通过清零（防永久降级）。"""

    _GROUP = {"cf_challenge", "first_screen_challenge", "challenge", "site_challenge"}

    def _runner(self, *, enabled=True, streak=0):
        from types import SimpleNamespace
        runner = object.__new__(InstanceRunner)
        runner.cfg = SimpleNamespace(runtime=SimpleNamespace(auto_challenge_click=enabled))
        runner._state = _FakeState(streak)
        runner._page = FakePage(FakeRawPage())
        logs = []
        runner._emit = lambda lvl, msg: logs.append((lvl, msg))
        runner._logs = logs
        return runner

    def test_switch_off_returns_none_without_loading_module(self):
        self.assertIsNone(self._runner(enabled=False)._build_auto_clicker())

    def test_streak_below_threshold_builds_clicker(self):
        self.assertIsNotNone(self._runner(streak=MAX_FAIL_STREAK - 1)._build_auto_clicker())

    def test_streak_at_threshold_degrades_to_manual(self):
        runner = self._runner(streak=MAX_FAIL_STREAK)
        self.assertIsNone(runner._build_auto_clicker())
        self.assertTrue(any("降级" in m for _, m in runner._logs))

    def test_streak_increments_and_warns_at_threshold(self):
        runner = self._runner()
        runner._auto_click_streak_incr()
        self.assertEqual(runner._state.data["auto_click_fail_streak"], 1)
        runner._auto_click_streak_incr()
        self.assertEqual(runner._state.data["auto_click_fail_streak"], MAX_FAIL_STREAK)
        self.assertTrue(any("降级" in m for _, m in runner._logs))

    def test_auto_pass_marks_passed_and_resets(self):
        runner = self._runner(streak=1)
        clicker = runner._build_auto_clicker()
        clicker._result = "pending"
        runner._auto_click_on_recovered(clicker, "cf_challenge", self._GROUP)
        self.assertEqual(clicker.result, "passed")
        self.assertEqual(runner._state.data["auto_click_fail_streak"], 0)
        self.assertTrue(any("验证通过" in m for _, m in runner._logs))

    def test_manual_pass_after_auto_failure_resets_streak(self):
        # 自动失败后由人工点通过：必须清零，否则计数只增不减
        runner = self._runner(streak=1)
        clicker = runner._build_auto_clicker()
        clicker._result = "failed"
        runner._auto_click_on_recovered(clicker, "cf_challenge", self._GROUP)
        self.assertEqual(runner._state.data["auto_click_fail_streak"], 0)

    def test_manual_pass_when_degraded_resets_streak(self):
        # 已降级（aclicker 为 None）时人工通过也必须清零，否则永久降级无法恢复
        runner = self._runner(streak=MAX_FAIL_STREAK)
        runner._auto_click_on_recovered(None, "first_screen_challenge", self._GROUP)
        self.assertEqual(runner._state.data["auto_click_fail_streak"], 0)

    def test_non_challenge_recovery_keeps_streak(self):
        runner = self._runner(streak=1)
        runner._auto_click_on_recovered(None, "access", self._GROUP)
        self.assertEqual(runner._state.data["auto_click_fail_streak"], 1)


if __name__ == "__main__":
    unittest.main()
