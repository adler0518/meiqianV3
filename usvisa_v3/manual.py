"""MANUAL_WAIT 人工处理态、倒计时文案与自动恢复检测（§9.4/§12/§13）。"""
from __future__ import annotations

import time
from dataclasses import dataclass
from datetime import datetime

from .evidence import iso_local
from .releases import CHINA, next_release_for_start

MANUAL_KINDS = {"cf_challenge", "atlas_captcha", "email_otp", "challenge", "site_challenge"}
LOGIN_RECOVERED_KINDS = {"login_form", "kba", "terms", "home", "schedule", "login_landing"}
REASON_TEXT = {
    "cf_challenge": "Cloudflare 安全验证",
    "atlas_captcha": "图形验证码",
    "email_otp": "邮箱验证码",
    "challenge": "安全验证",
    "site_challenge": "站点安全验证",
    "first_screen_challenge": "首屏安全验证",
    "site_challenge_verify": "核对阶段安全验证",
}

MANUAL_ACTION_GUIDES = {
    "first_screen_challenge": "请在浏览器窗口中勾选 Cloudflare「请验证您是真人」验证框，等待自动跳转到登录页",
    "cf_challenge": "请在浏览器窗口中勾选 Cloudflare「请验证您是真人」安全验证框",
    "challenge": "请在浏览器窗口中完成安全验证（如 Cloudflare 真人验证）",
    "site_challenge": "请在浏览器窗口中完成站点安全验证",
    "site_challenge_verify": "核对预约结果时遇到安全验证，请在浏览器窗口中完成验证",
    "atlas_captcha": "请在浏览器登录页输入图形验证码并点击登录",
    "email_otp": "请查收账号邮箱的一次性验证码，在浏览器填入并提交",
    "access": "页面访问受限或登录会话失效，请在浏览器中刷新页面或重新完成验证",
}

PAUSE_ACTION_GUIDES = {
    "empty_state_uncalibrated": "首页未配置有效的“无预约”识别标识，无法判断当前是否已有预约；请核对 config.json 的 portal_templates.no_appointment_positive 后点击停止并重新启动",
    "empty_marker_not_found": "登录后首页未找到“安排预约”等无预约标识；请查看浏览器当前页面（是否已有预约、尚未缴费或页面未加载完），处理后点击停止并重新启动",
    "no_context": "未识别到已登录的预约页面上下文；请检查浏览器是否掉线、被拦截或停在异常页，处理后点击停止并重新启动",
    "payment_gate": "账号停留在缴费页（尚未完成签证费缴纳或收据未生效）；请先在浏览器完成缴费后再启动抢号",
    "wrong_group": "预约页显示的同行成员与配置不一致；请在浏览器核对「团体成员」名单或修改配置成员后重新启动",
    "route_unverified": "无法确认当前预约通道类型（面签/免面谈）；请在浏览器核对预约类型并检查 portal_templates.route_calibration 后重新启动",
    "route_mismatch": "当前预约通道类型与预期不符；请在浏览器人工核对预约路线后再决定是否重启",
    "submission_unclear": "已发起预约提交但未能读取到确认页；请立刻在浏览器人工核对是否已预约成功，切勿盲目重复抢号",
    "existing_status_unclear": "恢复核对时无法确定当前账号是否已有预约；请在浏览器确认首页/预约状态后点击停止并重新启动",
    "post_missing": "日历页下拉框未加载出目标领馆选项（可能是代理超时/风控或页面接口报错）；请查看浏览器是否弹出错误提示，必要时切换代理后停止重启",
    "multiple_confirmation_links": "页面出现多个预约确认入口，无法自动判断；请在浏览器人工核对当前预约状态",
    "appointment_marker_without_link": "页面出现预约状态标识但未找到确认页入口；请在浏览器人工核对是否已有预约",
    "kba_missing": "登录安全问题缺少对应答案；请在管理台详情页补全安全问题答案后重新启动",
    "kba_mismatch": "登录安全问题答案不匹配；请在管理台详情页核对并修正安全问题答案后重新启动",
    "credentials_invalid": "账号或密码被官网拒绝；请在管理台详情页核对账号密码后重新启动",
    "login_failed": "登录失败；请查看浏览器登录页错误提示并核对账号密码/安全问题后重新启动",
    "login_stalled": "登录长时间无响应（可能是代理超时或页面卡住）；请查看浏览器页面，必要时切换代理后停止重启",
    "egress_stale": "代理出口探活超时或断连；请检查或切换代理后点击停止并重新启动",
    "egress_ip_mismatch": "运行期间代理出口 IP 发生变化（触发安全保护）；请核对官网状态并切换稳定代理后重新启动",
    "egress_relay_stopped": "本地代理 Relay 已停止；请检查代理配置后点击停止并重新启动",
    "egress_unavailable": "代理出口不可用；请检查代理账号流量或切换其他代理后重新启动",
    "blocked": "触发网站访问拦截；请等待一段时间或切换住宅代理后重新启动",
    "site_blocked": "触发预约站访问拦截；请等待一段时间或切换住宅代理后重新启动",
    "site_rate_limited": "预约站触发限流；请稍后再试或切换代理后重新启动",
    "site_error": "预约站返回错误页；请查看浏览器提示，必要时切换代理后停止重启",
    "site_network_error": "预约站网络连接异常；请检查代理链路后停止重启",
    "site_unavailable": "预约站暂时不可用；请稍后重试",
    "network_error": "网络连接异常；请检查代理链路后停止重启",
    "page_not_ready": "页面已打开但未在限时内进入就绪状态（可能是站点加载较慢或页面结构变化，不一定是代理断连）；请查看浏览器当前画面后点击停止并重新启动",
    "new_document_not_observed": "页面跳转超时（未能确认新页面开始加载）；请查看浏览器页面及代理延迟后点击停止并重新启动",
    "page_timeout": "页面加载或状态核对超时（不一定是代理断连）；请查看浏览器当前画面后点击停止并重新启动",
    "busy": "页面一直处于加载中状态；请在浏览器确认页面是否卡死，必要时刷新后点击停止并重新启动",
    "iframe": "页面出现未识别的内嵌框架（可能是验证或弹窗）；请查看浏览器当前画面并处理",
    "unknown_container": "页面出现未识别的提示区域或弹窗；请查看浏览器当前画面并人工确认",
    "read_inconsistent": "连续两次读取页面状态不一致（页面仍在变化或跳转）；请在浏览器确认页面稳定后再试",
}


def page_context_hint(page) -> str:
    """只读提取当前浏览器页面的简短 URL 与标题提示（无副作用，异常静默）。"""
    if page is None:
        return ""
    raw = getattr(page, "raw_page", None)
    if raw is None:
        return ""
    url = ""
    title = ""
    try:
        val = getattr(raw, "url", "")
        if isinstance(val, str):
            url = val.strip()
    except Exception:
        url = ""
    try:
        title_attr = getattr(raw, "title", None)
        val = title_attr() if callable(title_attr) else title_attr
        if isinstance(val, str):
            title = " ".join(val.split()).strip()
    except Exception:
        title = ""
    if len(url) > 120:
        url = url[:117] + "..."
    if len(title) > 50:
        title = title[:47] + "..."
    parts = [p for p in (url, title) if p]
    return f"当前页面：{' | '.join(parts)}" if parts else ""


def describe_manual_action(reason: str, detail: str = "") -> str:
    """将 MANUAL_WAIT 原因转为明确的人工操作指引。"""
    key = str(reason or "").strip()
    guide = MANUAL_ACTION_GUIDES.get(key)
    if guide:
        return guide
    clean_detail = str(detail or "").strip()
    if clean_detail:
        return f"{clean_detail}（请在打开的浏览器窗口中完成操作）"
    return "请在打开的浏览器窗口中完成所需的人工操作"


def describe_pause_action(reason: str, detail: str = "", policy: str = "EXIT_ONLY") -> str:
    """将 PAUSED 内部原因码/详情转为清晰的中文说明与操作指引。"""
    detail_key = str(detail or "").strip()
    reason_key = str(reason or "").strip()
    guide = PAUSE_ACTION_GUIDES.get(detail_key) or PAUSE_ACTION_GUIDES.get(reason_key)
    if guide:
        code = detail_key if detail_key in PAUSE_ACTION_GUIDES else reason_key
        if policy == "ENTER_RECHECK" and "recheck" not in guide:
            return f"{guide}；处理后可发送 recheck 重新核对，或点击停止（{code}）"
        return f"{guide}（{code}）"
    msg = detail_key or reason_key or "未知原因"
    if policy == "ENTER_RECHECK":
        return f"{msg}；请在浏览器查看并处理后发送 recheck 重新核对，或点击停止"
    return f"{msg}；请查看浏览器当前画面或配置，处理后点击停止并重新启动"


def _fmt_remain(remain: int) -> str:
    remain = max(0, int(remain))
    if remain < 3600:
        return f"{remain // 60} 分 {remain % 60} 秒"
    days, rem = divmod(remain, 86400)
    hours, rem = divmod(rem, 3600)
    minutes = rem // 60
    parts = []
    if days:
        parts.append(f"{days} 天")
    if days or hours:
        parts.append(f"{hours} 小时")
    parts.append(f"{minutes} 分")
    return " ".join(parts)


def format_countdown(now_lb: datetime, release=None, *, posts=(), overrides=None,
                     window_seconds: float = 30.0) -> str:
    """按模板输出倒计时：距放号（<post> HH:MM）还有 X 分 Y 秒；超过 1 小时显示天/小时/分。"""
    if release is not None and release.at > now_lb:
        remain = int(max(0, (release.at - now_lb).total_seconds()))
        hhmm = release.at.astimezone(CHINA).strftime("%H:%M")
        return f"距放号（{release.post} {hhmm}）还有 {_fmt_remain(remain)}"
    found = next_release_for_start(now_lb, posts, overrides, window_seconds) if posts else None
    if found is not None:
        _, rel = found
        remain = int(max(0, (rel.at - now_lb).total_seconds()))
        return f"距下次放号还有 {_fmt_remain(remain)}"
    return "距下次放号还有 --"


@dataclass(frozen=True)
class ManualPoll:
    kind: str  # manual | recovered_login | recovered_calendar | paused | access | waiting
    reason: str = ""
    detail: str = ""
    sample: dict | None = None
    login_sample: dict | None = None


class ManualController:
    """只负责人工门：置前、告警、倒计时与检测页面自行恢复；绝不自动点击/输入。"""

    def __init__(self, cfg, page, *, status=None, alerts=None, evidence=None, clock=None,
                 mono=time.monotonic, sleep=time.sleep, event_fn=None, log_fn=None):
        self.cfg = cfg
        self.page = page
        self.status = status
        self.alerts = alerts
        self.evidence = evidence
        self.clock = clock
        self._mono = mono
        self._sleep = sleep
        self._event = event_fn
        self._log = log_fn
        self.active = False
        self.reason = ""
        self.detail = ""
        self.event_id = ""
        self.since_mono: float | None = None
        self.since_iso: str | None = None
        self._front_done = False
        self._last_challenge_url: str = ""
        self.challenge_reloads: int = 0

    def _emit(self, kind: str, data: dict | None = None) -> None:
        if self._event is not None:
            try:
                self._event(kind, data or {})
            except Exception:
                pass

    def _now_lb(self):
        if self.clock is not None:
            try:
                return self.clock.now_lb()
            except Exception:
                pass
        return datetime.now(CHINA)

    def countdown_text(self, release=None) -> str:
        try:
            return format_countdown(self._now_lb(), release, posts=self.cfg.posts,
                                    overrides=self.cfg.release_overrides,
                                    window_seconds=self.cfg.pacing.release_window_seconds)
        except Exception:
            return "距下次放号还有 --"

    def reason_text(self, reason: str) -> str:
        return REASON_TEXT.get(reason, reason or "人工验证")

    def enter(self, reason: str, detail: str = "", *, release=None) -> str:
        """进入人工门；返回用于状态/告警的文案（不含任何成员或凭据信息）。"""
        self.active = True
        self.reason = reason
        self.detail = detail or self.reason_text(reason)
        self.event_id = f"manual:{reason}"
        self.since_mono = self._mono()
        self.since_iso = iso_local()
        self._front_done = False
        self._last_challenge_url = ""
        self.challenge_reloads = 0
        stop_watch = getattr(self.page, "stop_cf_network_watch", None)
        if callable(stop_watch):
            try:
                stop_watch()
            except Exception:
                pass
        raw = getattr(self.page, "raw_page", None) or getattr(self.page, "raw", None)
        if raw is not None:
            try:
                self._last_challenge_url = str(getattr(raw, "url", "") or "").strip()
            except Exception:
                self._last_challenge_url = ""
        if reason in {"cf_challenge", "first_screen_challenge", "challenge", "site_challenge"}:
            watch_fn = getattr(self.page, "start_cf_network_watch", None)
            if callable(watch_fn):
                try:
                    watch_fn(self._log)
                except Exception:
                    pass
        countdown = self.countdown_text(release)
        # 告警/通知消息不含倒计时：重复提醒引用同一份消息，倒计时若不刷新会误导；
        # 实时倒计时由 status.detail 每秒刷新，管理台可见。
        message = f"人工验证：{self.detail}"
        self._bring_front()
        if self.status is not None:
            try:
                self.status.set_state("MANUAL_WAIT", step="manual",
                                      detail=f"{self.detail}（{countdown}）",
                                      manual_since=self.since_iso, manual_reason=reason,
                                      last_error=message)
            except Exception:
                pass
        if self.alerts is not None:
            try:
                self.alerts.raise_event(self.event_id, "strong", message, repeat=True,
                                        defer=True)
            except Exception:
                pass
        if self._log is not None:
            try:
                action_guide = describe_manual_action(reason, self.detail)
                ctx_hint = page_context_hint(self.page)
                suffix = f"；{ctx_hint}" if ctx_hint else ""
                self._log("WARNING", f"【等待人工操作】{action_guide}（完成后程序会自动检测并继续；{countdown}{suffix}）")
            except Exception:
                pass
        self._emit("manual_entered", {"reason": reason, "detail": self.detail})
        if self.evidence is not None:
            try:
                self.evidence.write_page("manual-wait.txt",
                                         f"reason={reason}\n{self.detail}\n{message}\n")
            except Exception:
                pass
        return message

    def _bring_front(self) -> None:
        if self._front_done:
            return
        self._front_done = True
        try:
            if hasattr(self.page, "bring_to_front"):
                self.page.bring_to_front()
        except Exception:
            pass

    def refresh_message(self, *, release=None) -> str:
        if not self.active:
            return ""
        countdown = self.countdown_text(release)
        text = f"{self.detail}（{countdown}）"
        if self.status is not None:
            try:
                self.status.update(detail=text, manual_since=self.since_iso,
                                   manual_reason=self.reason)
            except Exception:
                pass
        return text

    def leave(self) -> None:
        if not self.active:
            return
        event_id = self.event_id
        self.active = False
        self.reason = ""
        self.detail = ""
        self.event_id = ""
        self.since_mono = None
        self.since_iso = None
        self._front_done = False
        self._last_challenge_url = ""
        self.challenge_reloads = 0
        stop_watch = getattr(self.page, "stop_cf_network_watch", None)
        if callable(stop_watch):
            try:
                stop_watch()
            except Exception:
                pass
        if self.alerts is not None and event_id:
            try:
                self.alerts.resolve_event(event_id)
            except Exception:
                pass
        self._emit("manual_resumed", {"event_id": event_id})

    @staticmethod
    def _short_url(url: str) -> str:
        text = str(url or "").strip()
        if len(text) <= 88:
            return text
        return text[:76] + "…" + text[-8:]

    def _observe_challenge_url(self, raw) -> None:
        """只读 CDP URL 元数据，区分 Cloudflare 通过跳转与验证失败重刷。"""
        try:
            url = str(getattr(raw, "url", "") or "").strip()
        except Exception:
            return
        if not url:
            return
        if not self._last_challenge_url:
            self._last_challenge_url = url
            return
        if url == self._last_challenge_url:
            return
        self._last_challenge_url = url
        short = self._short_url(url)
        if "atlasauth.b2clogin.com" in url:
            if self._log is not None:
                try:
                    self._log("INFO", "Cloudflare 验证已通过，已跳转至登录认证页（atlasauth.b2clogin.com）")
                except Exception:
                    pass
            return
        if "__cf_chl_tk=" in url and "__cf_chl_rt_tk=" not in url:
            if self._log is not None:
                try:
                    self._log("INFO", "Cloudflare 验证已通过，正在跳转登录页…")
                except Exception:
                    pass
            return
        if "__cf_chl_rt_tk=" not in url:
            return
        self.challenge_reloads += 1
        self._emit("manual_challenge_reload", {"count": self.challenge_reloads, "url": short})
        if self._log is not None:
            try:
                if self.challenge_reloads >= 3:
                    self._log(
                        "WARNING",
                        f"检测到 Cloudflare 验证未通过并自动重刷（第 {self.challenge_reloads} 次）：{short}；"
                        "当前出口 IP 或浏览器环境可能被风控拦截，建议停止后重新开始换新 IP",
                    )
                else:
                    self._log("INFO", f"检测到 Cloudflare 验证页自动重刷（第 {self.challenge_reloads} 次）：{short}")
            except Exception:
                pass

    def _challenge_still_active_lightweight(self) -> bool:
        """在 Cloudflare/安全验证页等待人工通过期间，仅读取页面标题与 URL 元数据，不向页面注入 JS 以免触发 Turnstile 循环。"""
        if not self.active or self.reason not in {"cf_challenge", "first_screen_challenge", "challenge", "site_challenge"}:
            return False
        raw = getattr(self.page, "raw_page", None) or getattr(self.page, "raw", None)
        if raw is None:
            return False
        self._observe_challenge_url(raw)
        try:
            title = str(getattr(raw, "title", "") or "").strip().lower()
        except Exception:
            return False
        if not title:
            return False
        markers = ("just a moment", "请稍候", "attention required", "checking your browser", "安全验证")
        return any(m in title for m in markers)

    def poll(self, login_machine=None, inspect_calendar=None, rule=None) -> ManualPoll:
        """只读观察当前页面是否已经人工恢复；不做任何点击/填写。"""
        if self._challenge_still_active_lightweight():
            return ManualPoll("manual", self.reason, self.detail)
        login_sample = None
        if login_machine is not None:
            try:
                login_sample = login_machine.inspect()
            except Exception:
                login_sample = None
        if isinstance(login_sample, dict):
            lkind = login_sample.get("kind")
            if lkind in {"cf_challenge", "atlas_captcha", "email_otp", "challenge"}:
                return ManualPoll("manual", lkind or "", "", login_sample=login_sample)
            if lkind == "blocked":
                return ManualPoll("paused", "blocked", "页面被站点拒绝访问", login_sample=login_sample)
            if lkind in LOGIN_RECOVERED_KINDS:
                return ManualPoll("recovered_login", lkind or "", "", login_sample=login_sample)
        if inspect_calendar is not None and rule is not None:
            sample = None
            try:
                sample = inspect_calendar(rule)
            except Exception:
                sample = None
            if isinstance(sample, dict):
                kind = sample.get("kind")
                if kind in {"challenge", "site_challenge"}:
                    return ManualPoll("manual", str(kind), "", sample=sample, login_sample=login_sample)
                if kind in {"calendar", "empty", "confirmation", "unverified_confirmation",
                            "route_mismatch", "route_unverified", "wrong_group", "post_missing"}:
                    return ManualPoll("recovered_calendar", str(kind), "", sample=sample,
                                      login_sample=login_sample)
                if kind == "access":
                    if isinstance(login_sample, dict):
                        lkind = login_sample.get("kind")
                        if lkind in {"cf_challenge", "atlas_captcha", "email_otp"}:
                            return ManualPoll("manual", lkind, "", sample=sample,
                                              login_sample=login_sample)
                    return ManualPoll("access", "access", "", sample=sample,
                                      login_sample=login_sample)
                if kind in {"blocked", "site_blocked", "site_rate_limited", "site_network_error",
                            "site_unavailable", "payment_gate"}:
                    return ManualPoll("paused", str(kind), "", sample=sample,
                                      login_sample=login_sample)
        if isinstance(login_sample, dict) and login_sample.get("kind") in {
                "login_form", "kba", "terms", "home", "schedule", "login_landing"}:
            return ManualPoll("recovered_login", str(login_sample.get("kind")), "",
                              login_sample=login_sample)
        return ManualPoll("waiting", "", "", login_sample=login_sample)


def manual_kind_from_login_sample(sample: dict | None) -> str | None:
    if not isinstance(sample, dict):
        return None
    kind = sample.get("kind")
    if kind == "cf_challenge":
        return "cf_challenge"
    if kind == "atlas_captcha":
        return "atlas_captcha"
    if kind == "email_otp":
        return "email_otp"
    if kind in {"challenge", "site_challenge"}:
        return "challenge"
    if kind == "login_form":
        captcha = sample.get("captcha") or {}
        otp = sample.get("otp") or {}
        if captcha.get("present"):
            return "atlas_captcha"
        if otp.get("present"):
            return "email_otp"
    return None
