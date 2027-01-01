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
                self._log("WARNING", f"【等待人工操作】{self.detail}（请在打开的浏览器窗口中完成操作，程序会自动检测并恢复；{countdown}）")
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
