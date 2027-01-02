"""登录状态机（主循环驱动、非阻塞）、KBA 匹配与条款人工/Cookie 点击状态。"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .browser import SIGNIN_URL, NavResult, PageNetworkError


def normalize_question(q: str) -> str:
    return str(q or "").strip().rstrip("?？").strip().casefold()


def match_kba_answer(qa_map: dict[str, str], q_text: str) -> str | None:
    norm_map: dict[str, set[str]] = {}
    for q, a in qa_map.items():
        if not a:
            continue
        norm_map.setdefault(normalize_question(q), set()).add(a)
    key = normalize_question(q_text)
    if key in norm_map:
        answers = norm_map[key]
        return next(iter(answers)) if len(answers) == 1 else None
    hits = [(nq, a) for nq, answers in norm_map.items() if answers
            for a in answers if nq and (nq in key or key in nq)]
    if len(hits) != 1:
        return None
    return hits[0][1]


def otp_hints_from_config(cfg) -> list[str]:
    try:
        p4 = cfg.probes.get(4) or {}
        hints = ((p4.get("observations") or {}).get("login_gate_hints") or {}).get("otp") or []
        if isinstance(hints, list):
            return [h for h in hints if isinstance(h, str) and h.strip()]
        if isinstance(hints, str) and hints.strip():
            return [hints.strip()]
    except Exception:
        pass
    return []


@dataclass
class TermsState:
    phase: str = "check"  # check | wait_submit | wait_leave
    entered_mono: float = 0.0
    submit_started_mono: float | None = None
    click_attempts: dict = field(default_factory=dict)


@dataclass
class LoginOutcome:
    kind: str  # continue | wait | authenticated | manual | pause | fatal
    reason: str = ""
    detail: str = ""
    policy: str = "EXIT_ONLY"
    level: str = "strong"


@dataclass
class LoginDecision:
    outcome: LoginOutcome
    sample: dict | None = None


LOGIN_WAIT_SECONDS = 60.0
LOGIN_PROGRESS_LOG_INTERVAL = 8.0
TERMS_SUBMIT_WAIT_SECONDS = 45.0
TERMS_LEAVE_WAIT_SECONDS = 60.0
DISCONNECT_CHECK_KINDS = {"login_form"}


def _short_url(url: str) -> str:
    url = str(url or "").strip()
    if len(url) <= 100:
        return url
    return url[:97] + "..."


class LoginMachine:
    def __init__(self, page, cfg, *, event_fn=None, log_fn=None, mono=None, sleep=None):
        self.page = page
        self.cfg = cfg
        self._event = event_fn
        self._log = log_fn
        self._mono = mono
        self._hints = otp_hints_from_config(cfg)
        self.phase = "dispatch"
        self.wait_started_mono: float | None = None
        self.terms = TermsState()
        self.login_retry_used = False
        self._kba_redraw_used = False
        self._loading_since: float | None = None
        self._last_sample: dict | None = None
        self._wait_source: str = ""
        self._wait_entered_mono: float | None = None
        self._wait_last_url: str = ""
        self._wait_last_progress_log: float | None = None

    def _raw_url_title(self) -> tuple[str, str]:
        raw = getattr(self.page, "raw_page", None)
        if raw is None:
            return "", ""
        url = ""
        title = ""
        try:
            val = getattr(raw, "url", "")
            if isinstance(val, str):
                url = val.strip()
        except Exception:
            url = ""
        try:
            t = getattr(raw, "title", None)
            val = t() if callable(t) else t
            if isinstance(val, str):
                title = " ".join(val.split()).strip()
        except Exception:
            title = ""
        return url, title

    def _enter_wait_login(self, source: str, now: float) -> None:
        self.phase = "wait_login"
        self._wait_source = source
        self.wait_started_mono = now
        self._wait_entered_mono = now
        url, _ = self._raw_url_title()
        self._wait_last_url = url
        self._wait_last_progress_log = now

    def _track_wait_progress(self, now: float) -> None:
        url, title = self._raw_url_title()
        if url and self._wait_last_url and url != self._wait_last_url:
            self._wait_last_url = url
            # URL 发生变化说明浏览器正在跳转（有实质进展），重置无响应超时计时
            self.wait_started_mono = now
            self._wait_last_progress_log = now
            title_part = f" | {title[:40]}" if title else ""
            self._log_info(f"[页面] 登录进展：页面已跳转至 {_short_url(url)}{title_part}，等待页面就绪")
            return
        if url and not self._wait_last_url:
            self._wait_last_url = url
        if self._wait_entered_mono is None:
            self._wait_entered_mono = self.wait_started_mono if self.wait_started_mono is not None else now
        if self._wait_last_progress_log is None:
            self._wait_last_progress_log = now
            return
        if now - self._wait_last_progress_log >= LOGIN_PROGRESS_LOG_INTERVAL:
            elapsed = max(1, int(now - self._wait_entered_mono))
            self._wait_last_progress_log = now
            if url:
                self._log_info(f"登录进展：等待页面响应（已 {elapsed} 秒，当前页面：{_short_url(url)}）")
            else:
                self._log_info(f"登录进展：等待页面响应（已 {elapsed} 秒）")

    def _now(self) -> float:
        import time
        return self._mono() if self._mono is not None else time.monotonic()

    def _emit(self, kind: str, data: dict) -> None:
        if self._event:
            try:
                self._event(kind, data)
            except Exception:
                pass

    def _log_info(self, message: str) -> None:
        if self._log:
            try:
                self._log("INFO", message)
            except Exception:
                pass

    def reset_retry(self) -> None:
        self.login_retry_used = False
        self.phase = "dispatch"
        self._kba_redraw_used = False
        self._loading_since = None
        self.terms = TermsState()

    def reset_terms(self) -> None:
        self.terms = TermsState()

    def inspect(self) -> dict | None:
        data = {"otp_hints": list(self._hints)} if self._hints else {}
        result = self.page.login_action("inspect", data)
        return result if isinstance(result, dict) else None

    def inspect_terms(self) -> dict | None:
        data = {"otp_hints": list(self._hints)} if self._hints else {}
        result = self.page.login_action("inspect_terms", data)
        return result if isinstance(result, dict) else None

    def resume(self, sample: dict | None, now: float | None = None) -> LoginOutcome:
        now = self._now() if now is None else now
        self.phase = "dispatch"
        self._loading_since = None
        self.reset_terms()
        if not isinstance(sample, dict):
            sample = self.inspect()
        if isinstance(sample, dict):
            return self._dispatch(sample, now)
        return LoginOutcome("wait", detail="等待登录页")

    def step(self, now: float | None = None) -> LoginDecision:
        now = self._now() if now is None else now
        if self.phase == "dispatch":
            sample = self.inspect()
            self._last_sample = sample
            if sample is None:
                if self._loading_since is None:
                    self._loading_since = now
                if now - self._loading_since > 60.0:
                    return LoginDecision(self._pause("login_stalled", "登录页状态无法读取"), None)
                return LoginDecision(LoginOutcome("wait", detail="等待登录页就绪"), None)
            if sample.get("kind") in {"loading", "unknown"}:
                if self._loading_since is None:
                    self._loading_since = now
                if now - self._loading_since > 60.0:
                    return LoginDecision(self._pause("login_stalled", "登录页加载超时"), sample)
                return LoginDecision(LoginOutcome("wait", detail="等待登录页加载"), sample)
            self._loading_since = None
            outcome = self._dispatch(sample, now)
            return LoginDecision(outcome, sample)
        if self.phase == "wait_login":
            self._track_wait_progress(now)
            sample = self.inspect()
            if sample is None:
                if self.wait_started_mono is not None and now - self.wait_started_mono > LOGIN_WAIT_SECONDS:
                    return LoginDecision(self._pause("login_stalled", "登录提交后无响应"), None)
                return LoginDecision(LoginOutcome("wait", detail="等待登录响应"), None)
            kind = sample.get("kind")
            if kind in {"loading", "unknown"}:
                if self.wait_started_mono is not None and now - self.wait_started_mono > LOGIN_WAIT_SECONDS:
                    return LoginDecision(self._pause("login_stalled", f"登录提交后 {int(LOGIN_WAIT_SECONDS)} 秒无进展"), sample)
                return LoginDecision(LoginOutcome("wait", detail="等待登录响应"), sample)
            if kind == "login_form":
                error_kind = sample.get("error_kind") or ""
                if error_kind:
                    reason = f"login_rejected_{error_kind}"
                    return LoginDecision(self._pause(reason, f"登录被拒绝（{error_kind}）"), sample)
                if self.wait_started_mono is not None and now - self.wait_started_mono > LOGIN_WAIT_SECONDS:
                    return LoginDecision(self._pause("login_stalled", "登录后仍停留在登录表单"), sample)
                return LoginDecision(LoginOutcome("wait", detail="等待登录结果"), sample)
            if kind == "kba" and self._wait_source == "kba":
                if sample.get("kba_error"):
                    return LoginDecision(self._pause("kba_rejected", "安全答案被拒绝"), sample)
                if self.wait_started_mono is not None and now - self.wait_started_mono > LOGIN_WAIT_SECONDS:
                    return LoginDecision(self._pause("login_stalled", f"安全答案提交后 {int(LOGIN_WAIT_SECONDS)} 秒无进展"), sample)
                return LoginDecision(LoginOutcome("wait", detail="等待安全答案结果"), sample)
            # 已进入 KBA/条款/验证码/首页/日历/落地页等：重新分派
            self.phase = "dispatch"
            self._wait_source = ""
            self._wait_entered_mono = None
            self._wait_last_url = ""
            self._wait_last_progress_log = None
            outcome = self._dispatch(sample, now)
            return LoginDecision(outcome, sample)
        if self.phase.startswith("terms"):
            return self._step_terms(now)
        self.phase = "dispatch"
        return LoginDecision(LoginOutcome("wait"), None)

    def _pause(self, reason: str, detail: str, policy: str = "EXIT_ONLY", level: str = "strong") -> LoginOutcome:
        if self._log:
            try:
                self._log("WARNING", f"登录暂停：{detail}（{reason}）")
            except Exception:
                pass
        return LoginOutcome("pause", reason=reason, detail=detail, policy=policy, level=level)

    def _manual(self, reason: str, detail: str) -> LoginOutcome:
        return LoginOutcome("manual", reason=reason, detail=detail, level="strong")

    def _dispatch(self, sample: dict, now: float) -> LoginOutcome:
        kind = sample.get("kind")
        if kind == "blocked":
            return self._pause("blocked", "登录页被站点拒绝访问")
        if kind == "password_change":
            return self._pause("password_change", "需要修改密码（非本工具流程）")
        if kind in {"home", "schedule"}:
            return LoginOutcome("authenticated", detail="已登录")
        if kind == "login_landing":
            return self._goto_signin(now)
        if kind == "cf_challenge":
            return self._manual("cf_challenge", "官网正在进行安全验证，需要人工完成")
        if kind == "atlas_captcha":
            return self._manual("atlas_captcha", "官网要求输入图形验证码，需要人工完成")
        if kind == "email_otp":
            return self._manual("email_otp", "官网要求邮箱验证码，需要人工完成")
        if kind == "login_form":
            self._kba_redraw_used = False
            return self._fill_credentials(now)
        if kind == "kba":
            return self._submit_kba(sample, now)
        if kind == "terms":
            self.phase = "terms_check"
            self.terms = TermsState(phase="check", entered_mono=now)
            self._emit("terms_entered", {"at": now})
            self._log_info("[程序] 登录操作：检测到条款页，开始自动逐项勾选并提交")
            return LoginOutcome("wait", detail="条款页：逐项勾选")
        if kind in {"loading", "unknown"}:
            return LoginOutcome("wait", detail="等待登录页加载")
        return LoginOutcome("wait", detail="等待登录页状态")

    def _goto_signin(self, now: float) -> LoginOutcome:
        self._log_info("[程序] 登录操作：从落地页跳转到登录页")
        try:
            nav = self.page.get(SIGNIN_URL, expect="signin", deadline=20.0)
        except PageNetworkError as exc:
            if exc.kind in {"blocked", "network_error", "site_error"}:
                return LoginOutcome("fatal", reason=f"first_screen_{exc.kind}", detail="登录页导航失败", level="strong")
            return LoginOutcome("fatal", reason="first_screen_network_error", detail="登录页导航超时", level="strong")
        except Exception as exc:
            return LoginOutcome("fatal", reason="first_screen_network_error", detail=type(exc).__name__, level="strong")
        if getattr(nav, "kind", None) == "challenge":
            return self._manual("cf_challenge", "官网正在进行安全验证，需要人工完成")
        self.phase = "dispatch"
        self._loading_since = now
        return LoginOutcome("wait", detail="等待登录页")

    def _fill_credentials(self, now: float) -> LoginOutcome:
        self._log_info("[程序] 登录操作：正在自动填入账号与密码并点击登录")
        result = self.page.login_action("fill_credentials", {
            "username": self.cfg.username, "password": self.cfg.password,
        })
        if not isinstance(result, dict):
            self._log_info("登录操作结果：登录表单填写失败")
            return self._pause("login_stalled", "登录表单填写失败")
        kind = result.get("kind")
        if kind == "mismatch":
            self._log_info("登录操作结果：页面预填账号与配置不一致，未覆盖")
            return self._pause("credential_mismatch", "页面预填账号与配置不一致，未覆盖")
        if kind == "manual_needed":
            reason = result.get("reason")
            self._log_info(f"登录操作结果：遇到需要人工处理的验证（{reason or 'challenge'}）")
            if reason == "captcha":
                return self._manual("atlas_captcha", "官网要求输入图形验证码，需要人工完成")
            if reason == "otp":
                return self._manual("email_otp", "官网要求邮箱验证码，需要人工完成")
            return self._manual("cf_challenge", "官网正在进行安全验证，需要人工完成")
        if kind == "clicked":
            self._enter_wait_login("login_form", now)
            self._log_info("登录操作结果：已提交账号密码，等待站点响应")
            return LoginOutcome("wait", detail="已提交账号，等待登录")
        if kind == "changed":
            self._log_info("登录操作结果：登录页发生变化，重新检查")
            return LoginOutcome("wait", detail="登录页发生变化")
        return LoginOutcome("wait", detail="等待登录页")

    def _submit_kba(self, sample: dict, now: float) -> LoginOutcome:
        if sample.get("kba_error"):
            return self._pause("kba_rejected", "安全答案被拒绝")
        prompts = sample.get("kba") or []
        if not prompts:
            return LoginOutcome("wait", detail="等待安全问题")
        answers = []
        for item in prompts:
            n = str(item.get("n", "") or "")
            q_text = str(item.get("q", "") or "")
            answer = match_kba_answer(self.cfg.security_answers, q_text)
            if answer is None:
                self._log_info(f"KBA 未匹配：{q_text[:40]}")
                return self._pause("kba_unmatched", "安全问题未能唯一匹配答案")
            answers.append({"n": n, "answer": answer})
        self._log_info(f"[程序] 登录操作：检测到安全问题（{len(answers)} 题），正在自动填入答案并提交")
        result = self.page.login_action("submit_kba", {"answers": answers})
        if not isinstance(result, dict):
            self._log_info("登录操作结果：安全答案提交失败")
            return self._pause("kba_rejected", "安全答案提交失败")
        kind = result.get("kind")
        if kind == "mismatch":
            self._log_info("登录操作结果：页面已有答案与配置不一致，未覆盖")
            return self._pause("kba_prefilled_conflict", "页面已有答案与配置不一致，未覆盖")
        if kind == "changed":
            if self._kba_redraw_used:
                return self._pause("kba_rejected", "安全问题页面反复变化")
            self._kba_redraw_used = True
            self.phase = "dispatch"
            self._log_info("登录操作结果：安全问题页已重绘，重新检查一次")
            return LoginOutcome("wait", detail="安全问题页已重绘，重新检查一次")
        if kind == "clicked":
            self._kba_redraw_used = False
            self._enter_wait_login("kba", now)
            self._log_info("登录操作结果：已提交安全答案，等待站点响应")
            return LoginOutcome("wait", detail="已提交安全答案，等待登录")
        return LoginOutcome("wait", detail="等待安全答案提交")

    def _step_terms(self, now: float) -> LoginDecision:
        sample = (self.inspect_terms() if self.terms.phase in {"check", "wait_submit"}
                  else self.inspect())
        if sample is None:
            if self.terms.phase == "wait_leave" and self.terms.submit_started_mono is not None \
                    and now - self.terms.submit_started_mono > TERMS_LEAVE_WAIT_SECONDS:
                return LoginDecision(self._pause("terms_failed", "条款提交后 60 秒未离开"), None)
            if self.terms.phase in {"check", "wait_submit"} and now - self.terms.entered_mono > TERMS_SUBMIT_WAIT_SECONDS \
                    and self.terms.phase == "wait_submit":
                return LoginDecision(self._pause("terms_failed", "等待条款提交按钮可用超时"), None)
            return LoginDecision(LoginOutcome("wait", detail="等待条款页状态"), None)
        kind = sample.get("kind")
        if kind == "cf_challenge":
            return LoginDecision(self._manual("cf_challenge", "官网正在进行安全验证，需要人工完成"), sample)
        if kind == "atlas_captcha":
            return LoginDecision(self._manual("atlas_captcha", "官网要求输入图形验证码，需要人工完成"), sample)
        if kind == "email_otp":
            return LoginDecision(self._manual("email_otp", "官网要求邮箱验证码，需要人工完成"), sample)
        if kind == "blocked":
            return LoginDecision(self._pause("blocked", "条款页被站点拒绝访问"), sample)

        if self.terms.phase == "check":
            if kind != "terms":
                self.terms = TermsState()
                self.phase = "dispatch"
                return LoginDecision(self._dispatch(sample, now), sample)
            terms = sample.get("terms") or {}
            boxes = terms.get("checkboxes") or []
            unchecked = [b for b in boxes if isinstance(b, dict) and b.get("selector") and not b.get("checked")]
            if not unchecked:
                self.terms.phase = "wait_submit"
                return LoginDecision(LoginOutcome("wait", detail="条款已勾选，等待提交按钮可用"), sample)
            selector = unchecked[0]["selector"]
            attempts = self.terms.click_attempts.get(selector, 0)
            if attempts >= 3:
                return LoginDecision(self._pause("terms_failed", "条款勾选 3 次仍失败"), sample)
            clicked = self.page.real_click(selector)
            self.terms.click_attempts[selector] = attempts + 1
            self._emit("terms_click", {"selector": selector, "attempt": attempts + 1, "ok": bool(clicked)})
            self._log_info(f"[程序] 登录操作：勾选条款复选框（第 {attempts + 1} 次，结果={'成功' if clicked else '失败'}）")
            return LoginDecision(LoginOutcome("wait", detail="勾选条款后回读"), sample)
        if self.terms.phase == "wait_submit":
            if kind != "terms":
                self.terms = TermsState()
                self.phase = "dispatch"
                return LoginDecision(self._dispatch(sample, now), sample)
            terms = sample.get("terms") or {}
            if now - self.terms.entered_mono > TERMS_SUBMIT_WAIT_SECONDS:
                return LoginDecision(self._pause("terms_failed", "条款页 45 秒内提交按钮未可用"), sample)
            if not terms.get("submit_enabled"):
                return LoginDecision(LoginOutcome("wait", detail="等待条款提交按钮可用"), sample)
            self.terms.submit_started_mono = now
            clicked = self.page.real_click("#submit-agreement")
            self._emit("terms_submit_click", {"ok": bool(clicked)})
            self._log_info(f"[程序] 登录操作：点击条款同意提交按钮（结果={'成功' if clicked else '失败'}）")
            if not clicked:
                return LoginDecision(self._pause("terms_failed", "条款提交按钮点击失败"), sample)
            self.terms.phase = "wait_leave"
            return LoginDecision(LoginOutcome("wait", detail="已提交条款，等待页面跳转"), sample)
        if self.terms.phase == "wait_leave":
            deadline = (self.terms.submit_started_mono or now) + TERMS_LEAVE_WAIT_SECONDS
            if kind != "terms":
                self.terms = TermsState()
                self.phase = "dispatch"
                return LoginDecision(self._dispatch(sample, now), sample)
            if now > deadline:
                return LoginDecision(self._pause("terms_failed", "条款提交后 60 秒未离开"), sample)
            return LoginDecision(LoginOutcome("wait", detail="等待离开条款页"), sample)
        self.terms = TermsState()
        self.phase = "dispatch"
        return LoginDecision(LoginOutcome("wait"), sample)

    def disconnect_retry(self, sample: dict, now: float | None = None) -> LoginDecision | None:
        """WATCH/VERIFYING 前发现登录表单时的掉线自动重试（每次成功读日历后重置）。"""
        if not isinstance(sample, dict) or sample.get("kind") not in DISCONNECT_CHECK_KINDS:
            return None
        captcha = sample.get("captcha") or {}
        otp = sample.get("otp") or {}
        if sample.get("error_kind"):
            return LoginDecision(self._pause(f"login_rejected_{sample.get('error_kind')}", "登录页显示错误，不自动重试"), sample)
        if captcha.get("present") or otp.get("present") or sample.get("kind") == "cf_challenge":
            reason = "atlas_captcha" if captcha.get("present") else ("email_otp" if otp.get("present") else "cf_challenge")
            return LoginDecision(self._manual(reason, "登录页需要人工验证"), sample)
        if self.login_retry_used:
            return LoginDecision(self._pause("login_stalled", "登录已掉线且自动重试次数已用尽"), sample)
        now = self._now() if now is None else now
        self.login_retry_used = True
        self.phase = "dispatch"
        outcome = self._fill_credentials(now)
        return LoginDecision(outcome, sample)
