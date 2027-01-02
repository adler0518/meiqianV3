"""CF 挑战自动点击（插拔式）。

开关 cfg.runtime.auto_challenge_click 关闭时，本模块不得被实例化：
主流程必须保持与未引入本功能前完全一致的执行路径（零新增 CDP 调用）。

开启时的原则（§挑战点 1-5）：
- 全走 CDP 协议域（DOM 域定位、Input 域拟人事件），零 Runtime 域注入、零 JS 注入；
- 每次进入人工门最多点击 1 次，点击前随机延迟，点击后不重复点、不刷新；
- 点击后按页面反馈判定结果：复选框/挑战 iframe 消失后又重现 → 失败；
  页面恢复（登录页/日历页）→ 由主流程 mark_passed；观察上限仅作慢网络兜底；
- 未找到托管复选框（交互式挑战、非标准尺寸 iframe）或任何异常 → 回退人工，绝不强试。
"""
from __future__ import annotations

import random
import time

# 托管模式复选框所在 iframe 特征（challenges.cloudflare.com 为 Turnstile 标准域）
CHALLENGE_FRAME_SELECTOR = 'iframe[src*="challenges.cloudflare.com"],iframe[src*="captcha"]'
# 复选框候选：直接匹配优先，标签/容器兜底
CHECKBOX_SELECTORS = (
    'input[type="checkbox"]',
    ".ctp-checkbox-label",
    "#challenge-stage input[type=\"checkbox\"]",
)
# 托管模式 iframe 尺寸 300x65，复选框中心约为 iframe 原点 + (24, 32)
FRAME_CHECKBOX_OFFSET = (24.0, 32.0)
# 固定偏移只对标准 300x65 托管 widget 成立：尺寸不符（compact/非托管）不盲点
FRAME_WIDTH_RANGE = (260.0, 340.0)
FRAME_HEIGHT_RANGE = (55.0, 80.0)

OBSERVE_MAX_SECONDS = 60.0  # 点击后观察兜底上限：页面反馈驱动为主，超时仍无反馈才判失败
MAX_FAIL_STREAK = 2        # 连续失败达此次数（即失败后仅重试一次）后降级纯人工
PLAN_DELAY_MIN = 2.0        # 挑战页出现后随机延迟下限（真人不秒点）
PLAN_DELAY_MAX = 5.0
PRESS_HOLD_MIN = 0.08       # 按下-松开间隔（真人点击时长）
PRESS_HOLD_MAX = 0.20


class ChallengeAutoClicker:
    """受控单次拟人自动点击。任何异常吞掉并回退人工，不抛给主流程。"""

    def __init__(self, page, *, log_fn=None, rng: random.Random | None = None,
                 mono=time.monotonic, sleep=time.sleep):
        self._page = page
        self._log_fn = log_fn
        self._rng = rng if rng is not None else random.Random()
        self._mono = mono
        self._sleep = sleep
        self._attempted = False          # 本次 run 是否已尝试（含跳过）
        self._plan_mono = None           # 计划点击时间
        self._click_mono = None          # 实际点击时间
        self._result = "not_attempted"   # not_attempted/pending/passed/failed/skipped
        self._fail_reason = ""            # failed 的原因：exception/timeout/reappeared
        self._observe_selector = None     # 点击所依据的定位选择器，点击后据此观察目标是否重现
        self._seen_hidden = False         # 点击后目标是否曾消失（挑战进行中/页面已跳转）

    @property
    def attempted(self) -> bool:
        return self._attempted

    @property
    def click_mono(self) -> float | None:
        return self._click_mono

    @property
    def result(self) -> str:
        return self._result

    @property
    def fail_reason(self) -> str:
        return self._fail_reason

    def on_challenge_active(self, now_mono: float | None = None) -> None:
        """挑战页仍活跃时每轮调用；内部状态机负责随机延迟、单次点击与点击后观察。"""
        now = self._mono() if now_mono is None else now_mono
        if self._result == "pending":
            self._observe_pending(now)
            return
        if self._attempted:
            return
        if self._plan_mono is None:
            self._plan_mono = now + self._rng.uniform(PLAN_DELAY_MIN, PLAN_DELAY_MAX)
            return
        if now < self._plan_mono:
            return
        self._attempted = True
        self._click_mono = now
        self._result = "failed"  # 默认失败；点击发出后置 pending，验证通过由主流程 mark_passed
        self._fail_reason = "exception"
        try:
            center = self._find_checkbox_center()
            if center is None:
                self._result = "skipped"
                self._log("INFO", "自动过验证：未找到托管复选框（可能是交互式挑战），回退人工")
                return
            self._human_like_click(*center)
            self._result = "pending"
            self._log("INFO", f"自动过验证：已拟人点击复选框（{center[0]:.0f},{center[1]:.0f}），"
                               f"按页面反馈观察结果（最多 {OBSERVE_MAX_SECONDS:.0f} 秒，人工可随时接管）")
        except Exception as exc:  # 绝不外抛：任何异常回退人工
            self._result = "failed"
            self._log("WARNING", f"自动过验证：点击异常 {type(exc).__name__}，回退人工")

    def mark_passed(self) -> None:
        if self._result == "pending":
            self._result = "passed"

    def mark_failed(self) -> None:
        if self._result == "pending":
            self._result = "failed"

    # ---- CDP DOM 域定位（零 JS 注入） ----

    def _find_checkbox_center(self) -> tuple[float, float] | None:
        raw = self._raw()
        if raw is None or not callable(getattr(raw, "run_cdp", None)):
            return None
        run_cdp = raw.run_cdp
        try:
            doc = run_cdp("DOM.getDocument", depth=0)  # querySelector 只需根 nodeId，不拉整棵树
        except Exception:
            return None
        root_id = ((doc or {}).get("root") or {}).get("nodeId")
        if root_id is None:
            return None
        for sel in CHECKBOX_SELECTORS:
            try:
                found = run_cdp("DOM.querySelector", nodeId=root_id, selector=sel)
            except Exception:
                continue
            nid = (found or {}).get("nodeId")
            if not nid:
                continue
            center = self._box_center(run_cdp, nid)
            if center:
                self._observe_selector = sel
                return center
        # 兜底：按挑战 iframe 坐标 + 标准布局偏移估算复选框位置（跨域 iframe 内无法直接定位）
        try:
            frame = run_cdp("DOM.querySelector", nodeId=root_id, selector=CHALLENGE_FRAME_SELECTOR)
        except Exception:
            frame = None
        fid = (frame or {}).get("nodeId")
        if fid:
            quad = self._box_quad(run_cdp, fid)
            if quad and self._frame_size_ok(quad):
                self._observe_selector = CHALLENGE_FRAME_SELECTOR
                return (quad[0] + FRAME_CHECKBOX_OFFSET[0], quad[1] + FRAME_CHECKBOX_OFFSET[1])
            if quad:
                self._log("INFO", "自动过验证：挑战 iframe 尺寸非标准托管复选框布局，不盲点，回退人工")
        return None

    @staticmethod
    def _frame_size_ok(quad) -> bool:
        width = abs(quad[2] - quad[0])
        height = abs(quad[5] - quad[1])
        return (FRAME_WIDTH_RANGE[0] <= width <= FRAME_WIDTH_RANGE[1]
                and FRAME_HEIGHT_RANGE[0] <= height <= FRAME_HEIGHT_RANGE[1])

    # ---- 点击后观察：按页面反馈判定，不以固定短超时为准 ----

    def _observe_pending(self, now: float) -> None:
        """点击后每轮调用：复选框重现 → 失败；观察超上限仍无反馈 → 失败；否则继续等待。

        页面恢复（登录页/日历页）由主流程在轮询到 recovered 时 mark_passed，
        不受观察上限约束；观察期间人工可随时接管勾选。
        """
        if self._click_mono is not None and now - self._click_mono > OBSERVE_MAX_SECONDS:
            self._result = "failed"
            self._fail_reason = "timeout"
            self._log("WARNING", f"自动过验证：点击后 {OBSERVE_MAX_SECONDS:.0f} 秒内页面无反馈，回退人工")
            return
        visible = self._observe_target_visible()
        if visible is None:
            return  # 无法判断时保持观察
        if not visible:
            self._seen_hidden = True
            return
        if self._seen_hidden:
            # 消失后又重现：本次点击未被接受、复选框重新出现
            self._result = "failed"
            self._fail_reason = "reappeared"
            self._log("WARNING", "自动过验证：点击后复选框再次出现，本次点击无效，回退人工")

    def _observe_target_visible(self) -> bool | None:
        if not self._observe_selector:
            return None
        raw = self._raw()
        if raw is None or not callable(getattr(raw, "run_cdp", None)):
            return None
        run_cdp = raw.run_cdp
        try:
            doc = run_cdp("DOM.getDocument", depth=0)
            root_id = ((doc or {}).get("root") or {}).get("nodeId")
            if root_id is None:
                return None
            found = run_cdp("DOM.querySelector", nodeId=root_id, selector=self._observe_selector)
        except Exception:
            return None
        nid = (found or {}).get("nodeId")
        if not nid:
            return False
        return bool(self._box_quad(run_cdp, nid))

    def _box_center(self, run_cdp, node_id) -> tuple[float, float] | None:
        quad = self._box_quad(run_cdp, node_id)
        if not quad or len(quad) < 8:
            return None
        xs = [quad[0], quad[2], quad[4], quad[6]]
        ys = [quad[1], quad[3], quad[5], quad[7]]
        cx = sum(xs) / 4.0
        cy = sum(ys) / 4.0
        if cx <= 0 and cy <= 0:
            return None
        return (cx, cy)

    @staticmethod
    def _box_quad(run_cdp, node_id):
        try:
            model = run_cdp("DOM.getBoxModel", nodeId=node_id)
        except Exception:
            return None
        box = (model or {}).get("model")
        return (box or {}).get("content") if isinstance(box, dict) else None

    # ---- CDP Input 域拟人事件链 ----

    def _human_like_click(self, x: float, y: float) -> None:
        raw = self._raw()
        if raw is None or not callable(getattr(raw, "run_cdp", None)):
            raise RuntimeError("raw page unavailable")
        run_cdp = raw.run_cdp
        # 起点可能落在视口外（负坐标事件不会派发到页面），钳制到视口内
        start_x = max(0.0, x + self._rng.uniform(-180.0, 180.0))
        start_y = max(0.0, y + self._rng.uniform(-120.0, 120.0))
        steps = 3
        for i in range(1, steps + 1):
            mx = start_x + (x - start_x) * i / steps
            my = start_y + (y - start_y) * i / steps
            run_cdp("Input.dispatchMouseEvent", type="mouseMoved", x=mx, y=my,
                    button="none", pointerType="mouse")
            self._sleep(self._rng.uniform(0.03, 0.09))
        run_cdp("Input.dispatchMouseEvent", type="mouseMoved", x=x, y=y,
                button="none", pointerType="mouse")
        self._sleep(self._rng.uniform(0.05, 0.15))
        run_cdp("Input.dispatchMouseEvent", type="mousePressed", x=x, y=y,
                button="left", buttons=1, clickCount=1, pointerType="mouse")
        self._sleep(self._rng.uniform(PRESS_HOLD_MIN, PRESS_HOLD_MAX))
        run_cdp("Input.dispatchMouseEvent", type="mouseReleased", x=x, y=y,
                button="left", buttons=0, clickCount=1, pointerType="mouse")

    def _raw(self):
        return getattr(self._page, "raw_page", None) or getattr(self._page, "raw", None)

    def _log(self, level: str, message: str) -> None:
        if self._log_fn is not None:
            try:
                self._log_fn(level, message)
            except Exception:
                pass
