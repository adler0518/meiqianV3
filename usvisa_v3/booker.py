"""命中提交、只读核对、成功收尾与启动恢复（§12）。"""
from __future__ import annotations

import re
import time
import uuid
from dataclasses import dataclass
from datetime import datetime

from . import gates
from .browser import CALENDAR_URL, PageActionError, PageNetworkError
from .egress import BreakerError
from .evidence import iso_local
from .filter import Hit, fingerprint, make_rule
from .releases import CHINA
from .reschedule import evaluate_reschedule_outcome

PRE_CLICK_SAFE_KINDS = {
    "changed", "empty", "choose_post", "wrong_group", "post_missing", "loading",
    "route_unverified", "route_mismatch", "access", "payment_gate",
    "site_challenge", "site_blocked", "site_rate_limited", "site_network_error",
    "site_unavailable",
}
STRUCTURAL_KINDS = {"wrong_group", "post_missing", "route_mismatch", "route_unverified"}
WATCH_KINDS = {"changed", "empty", "choose_post", "loading"}
REFERENCE_RE = re.compile(r"^[A-Z0-9-]{5,64}$", re.IGNORECASE)
EVIDENCE_FIELDS = ("kind", "date", "time_slot", "post", "reference", "members", "route")


@dataclass(frozen=True)
class BookResult:
    action: str  # watch | success | pause | manual | login | stop
    reason: str = ""
    detail: str = ""
    level: str = "strong"
    policy: str = "EXIT_ONLY"
    sample: dict | None = None
    post: str = ""
    intent: dict | None = None


@dataclass(frozen=True)
class RecoveryOutcome:
    action: str  # proceed | success | pause | manual | window_handoff | need_login
    reason: str = ""
    detail: str = ""
    level: str = "strong"
    policy: str = "EXIT_ONLY"
    confirmation: dict | None = None
    appointment_status: dict | None = None
    mode: str = ""  # book | existing | reschedule
    sample: dict | None = None


def _norm_members(values) -> list[str]:
    out = []
    for item in values or []:
        text = " ".join(str(item or "").split()).upper()
        if text:
            out.append(text)
    return out


class Booker:
    def __init__(self, cfg, state, clock, page, *, run_id: str = "", evidence=None,
                 alerts=None, status=None, scheduler=None, adapter=None, guard=None,
                 mono=None, sleep=None, event_fn=None, log_fn=None, observe_fn=None,
                 now_iso_fn=None, reschedule_enabled: bool | None = None, tick_cb=None):
        self.cfg = cfg
        self.state = state
        self.clock = clock
        self.page = page
        self.run_id = run_id
        self.evidence = evidence
        self.alerts = alerts
        self.status = status
        self.scheduler = scheduler
        self.adapter = adapter
        self.guard = guard
        self._mono = mono or time.monotonic
        self._sleep = sleep or time.sleep
        self._event = event_fn
        self._log = log_fn
        self._observe_fn = observe_fn
        self._now_iso_fn = now_iso_fn
        self.reschedule_enabled = bool(cfg.reschedule_enabled if reschedule_enabled is None else reschedule_enabled)
        self._last_confirmation_sample: dict | None = None
        self._tick_cb = tick_cb

    # ---- 基础 ----
    def _now_iso(self) -> str:
        if self._now_iso_fn is not None:
            return self._now_iso_fn()
        try:
            return self.clock.now_lb().isoformat(timespec="seconds")
        except Exception:
            return datetime.now(CHINA).isoformat(timespec="seconds")

    def _emit(self, kind: str, data: dict | None = None) -> None:
        if self._event is not None:
            try:
                self._event(kind, data or {})
            except Exception:
                pass

    def _log_msg(self, level: str, message: str) -> None:
        if self._log is not None:
            try:
                self._log(level, message)
            except Exception:
                pass

    def _rule(self, post: str, highlight: dict | None = None):
        if self.scheduler is not None:
            return self.scheduler.rule_for(post, highlight=highlight)
        return make_rule(self.cfg, self.state.data.get("route_state"), post, highlight)

    def _route_state(self) -> tuple[bool, str]:
        rs = self.state.data.get("route_state") or {}
        route = rs.get("route")
        ok = bool(rs.get("verified")) and route in {"interview", "waiver"}
        return ok, str(route or "")

    def _pause(self, reason: str, *, detail: str = "", level: str = "strong",
               policy: str = "EXIT_ONLY", sample: dict | None = None,
               post: str = "", intent: dict | None = None) -> BookResult:
        return BookResult(action="pause", reason=reason, detail=detail, level=level,
                          policy=policy, sample=sample, post=post, intent=intent)

    def _manual(self, reason: str, *, detail: str = "", sample: dict | None = None,
                post: str = "", intent: dict | None = None) -> BookResult:
        return BookResult(action="manual", reason=reason, detail=detail, level="strong",
                          policy="MANUAL_WAIT", sample=sample, post=post, intent=intent)

    def _breaker_result(self, exc: BreakerError, *, intent: dict | None = None,
                        post: str = "", sample: dict | None = None) -> BookResult:
        raw = str(getattr(exc, "reason", "") or "breaker")
        if raw == "system_sleep":
            return self._pause("system_sleep", detail=raw, level="critical",
                               sample=sample, post=post, intent=intent)
        reason = raw if raw.startswith("egress_") else f"egress_{raw}"
        return self._pause(reason, detail=raw, sample=sample, post=post, intent=intent)

    def _guard_check(self, *, intent: dict | None = None, post: str = "",
                     sample: dict | None = None) -> BookResult | None:
        if self.guard is None:
            return None
        try:
            self.guard.require_safe(self._mono())
        except BreakerError as exc:
            return self._breaker_result(exc, intent=intent, post=post, sample=sample)
        except Exception as exc:
            return self._pause("egress_unavailable", detail=type(exc).__name__,
                               sample=sample, post=post, intent=intent)
        return None

    def _inspect(self, rule, timeout: float = 5.0) -> dict | None:
        try:
            return self.page.inspect_calendar("inspect", rule, timeout=max(0.1, timeout))
        except BreakerError:
            raise
        except Exception:
            return None

    def _status_update(self, **fields) -> None:
        if self.status is None:
            return
        try:
            self.status.update(**fields)
        except Exception:
            pass

    def _status_state(self, state: str, *, step: str = "", detail: str = "", **fields) -> None:
        if self.status is None:
            return
        try:
            self.status.set_state(state, step=step, detail=detail, **fields)
        except Exception:
            pass

    def _alert(self, event_id: str, level: str, message: str, **kwargs) -> None:
        if self.alerts is None:
            return
        try:
            self.alerts.raise_event(event_id, level, message, **kwargs)
        except Exception:
            pass

    # ---- 确认字段比对 ----
    def compare_confirmation(self, sample: dict | None, intent: dict, rule,
                             *, allow_generic_route: bool = False) -> tuple[str, str]:
        if not isinstance(sample, dict) or sample.get("kind") != "confirmation":
            return "unverified", "not_confirmation"
        intent_post = str(intent.get("post") or "")
        sample_post = sample.get("post")
        if not sample_post:
            return "unverified", "post_missing"
        if str(sample_post) != intent_post:
            return "mismatch", "post"
        if str(sample.get("date") or "") != str(intent.get("date") or ""):
            return "mismatch", "date"
        intent_time = str(intent.get("time_slot") or "")
        sample_time = str(sample.get("time_slot") or "")
        if intent_time == "":
            if sample_time != "":
                return "mismatch", "time_slot"
        elif sample_time != intent_time:
            return "mismatch", "time_slot"
        sample_members = _norm_members(sample.get("members"))
        rule_members = _norm_members(rule.names)
        if rule_members:
            if not sample_members:
                return "unverified", "members_missing"
            if sorted(sample_members) != sorted(rule_members):
                return "mismatch", "members"
        ref = str(sample.get("reference") or "")
        if not ref:
            return "unverified", "reference_missing"
        if not REFERENCE_RE.match(ref):
            return "mismatch", "reference"
        verified, recorded_route = self._route_state()
        if not verified:
            return "unverified", "route_unverified"
        sample_route = sample.get("route")
        if sample_route in {"interview", "waiver"}:
            if sample_route != recorded_route:
                return "mismatch", "route"
            return "confirmed", ""
        if sample_route is None or sample_route in {"", "auto"}:
            generic = getattr(rule, "generic_confirmation_route", None)
            if allow_generic_route and sample_route is None and generic and generic == recorded_route:
                return "confirmed", "generic_route_calibrated"
            return "unverified", "route_missing"
        return "unverified", "route_invalid"

    # ---- 命中处理（§12.1） ----
    def handle_hit(self, hit: Hit, *, now_lb=None) -> BookResult:
        verified, recorded = self._route_state()
        if not verified:
            msg = "首次日历路径未核实，请完成 P-4 路线校准后重试"
            self._alert("route_unverified", "strong", msg)
            return self._pause("route_unverified", detail=msg, sample=None, post=hit.post)
        hit_text = f"命中：{hit.post} {hit.date} {hit.time_slot or ''}，正在提交".strip()
        self._alert("hit", "strong", hit_text)
        hit_highlight = {"date": hit.date, "time_slot": hit.time_slot, "kind": "hit", "text": hit_text}
        rule = self._rule(hit.post, highlight=hit_highlight)
        self._status_update(highlight=hit_highlight, target_post=hit.post,
                            detail=f"命中 {hit.post} {hit.date} {hit.time_slot or ''}".strip())
        reschedule_mode = bool(self.reschedule_enabled and self.adapter is not None
                               and isinstance(self.state.data.get("reschedule"), dict))
        expected_current = None
        if reschedule_mode:
            expected_current = (self.state.data.get("reschedule") or {}).get("current_appointment")
            if not isinstance(expected_current, dict):
                return self._pause("reschedule_current_unclear", detail="current_appointment_missing",
                                   post=hit.post)
            try:
                self.adapter.open_entry(self.page)
            except BreakerError as exc:
                return self._breaker_result(exc, post=hit.post)
            except Exception as exc:
                return self._pause("reschedule_adapter_error", detail=type(exc).__name__, post=hit.post)
        finish_deadline = self._mono() + 10.0
        # 选日期/时段（10 秒总预算，不写意图）
        try:
            ok, detail, sample = self._select_flow(hit, rule, finish_deadline)
        except BreakerError as exc:
            return self._breaker_result(exc, post=hit.post)
        if not ok:
            rule.highlight = None
            self._status_update(highlight=None)
            self._emit("hit_abandoned", {"post": hit.post, "date": hit.date,
                                         "time_slot": hit.time_slot, "reason": detail})
            return BookResult(action="watch", reason="hit_abandoned", detail=detail,
                              sample=sample, post=hit.post)
        if reschedule_mode:
            if self._mono() >= finish_deadline:
                rule.highlight = None
                self._status_update(highlight=None)
                return BookResult(action="watch", reason="hit_abandoned", detail="finish_budget",
                                  sample=sample, post=hit.post)
            try:
                verify = self.adapter.verify_current(self.page, rule, expected_current)
            except BreakerError as exc:
                return self._breaker_result(exc, post=hit.post)
            except Exception as exc:
                return self._pause("reschedule_current_changed", detail=type(exc).__name__, post=hit.post)
            if getattr(verify, "ok", None) is not True:
                return self._pause("reschedule_current_changed",
                                   detail="current_appointment_unverified", post=hit.post)
            reselect_needed = bool(getattr(verify, "navigated", False))
            if not reselect_needed:
                now_sample = self._inspect(rule, timeout=min(5.0, max(0.2, finish_deadline - self._mono())))
                if not self._selection_ready(now_sample, hit):
                    reselect_needed = True
            if reselect_needed:
                try:
                    self.adapter.open_entry(self.page)
                except BreakerError as exc:
                    return self._breaker_result(exc, post=hit.post)
                except Exception as exc:
                    return self._pause("reschedule_adapter_error", detail=type(exc).__name__, post=hit.post)
                new_deadline = self._mono() + 10.0
                try:
                    ok, detail, sample = self._select_flow(hit, rule, new_deadline)
                except BreakerError as exc:
                    return self._breaker_result(exc, post=hit.post)
                if not ok:
                    rule.highlight = None
                    self._status_update(highlight=None)
                    return BookResult(action="watch", reason="hit_abandoned", detail=detail,
                                      sample=sample, post=hit.post)
                confirm1 = self._inspect(rule, timeout=min(5.0, max(0.2, new_deadline - self._mono())))
                confirm2 = self._inspect(rule, timeout=min(5.0, max(0.2, new_deadline - self._mono())))
                if not self._selection_ready(confirm1, hit) or not self._selection_ready(confirm2, hit):
                    rule.highlight = None
                    self._status_update(highlight=None)
                    return BookResult(action="watch", reason="hit_abandoned",
                                      detail="reselect_unconfirmed", sample=confirm2, post=hit.post)
                sample = confirm2
        # 写意图（原子 + fsync 成功后才允许点击）
        action = "reschedule" if reschedule_mode else "book"
        intent = {
            "id": uuid.uuid4().hex, "action": action, "post": hit.post,
            "members": list(rule.names), "date": hit.date, "time_slot": hit.time_slot,
            "created_at": self._now_iso(), "criteria_fingerprint": fingerprint(rule),
            "run_id": self.run_id,
        }
        if reschedule_mode:
            intent["previous_reference"] = str((expected_current or {}).get("reference") or "")
        submitting_text = f"命中：{hit.post} {hit.date} {hit.time_slot or ''}，已提交，正在核对…".strip()
        submitting_highlight = {"date": hit.date, "time_slot": hit.time_slot,
                                "kind": "submitting", "text": submitting_text}
        try:
            self.state.set_pending_intent(intent)
        except Exception:
            rule.highlight = None
            self._status_update(highlight=None, intent_pending=False)
            return self._pause("state_write_failed", detail="pending_intent_write_failed",
                               sample=sample, post=hit.post)
        rule.highlight = submitting_highlight
        self._status_state("SUBMITTING", step="submit", detail=submitting_text,
                           intent_pending=True, highlight=submitting_highlight,
                           target_post=hit.post)
        self._emit("intent_created", {"intent_id": intent["id"], "action": action,
                                      "post": hit.post, "date": hit.date,
                                      "time_slot": hit.time_slot})
        self._log_msg("INFO", f"[程序] 预约操作：正在点击提交预约（{hit.post} {hit.date} {hit.time_slot or ''}）".strip())
        # 点击提交恰一次（改签经适配器提交入口）
        submit_mono = self._mono()
        remaining = finish_deadline - submit_mono
        if reschedule_mode:
            try:
                submitted = self.adapter.submit_intent(self.page, intent, hit)
            except BreakerError as exc:
                return self._breaker_result(exc, intent=intent, post=hit.post)
            except Exception:
                return self._verify_flow(intent, rule, hit, submit_mono, action=action)
            result = submitted if isinstance(submitted, dict) else None
        else:
            try:
                handle = self.page.begin_action("submit", rule,
                                                {"date": hit.date, "time_slot": hit.time_slot},
                                                timeout=min(5.0, max(0.2, remaining)))
            except BreakerError as exc:
                return self._breaker_result(exc, intent=intent, post=hit.post)
            except PageActionError:
                return self._verify_flow(intent, rule, hit, submit_mono, action=action)
            except PageNetworkError:
                return self._verify_flow(intent, rule, hit, submit_mono, action=action)
            except Exception:
                return self._verify_flow(intent, rule, hit, submit_mono, action=action)
            result = handle.result if isinstance(handle.result, dict) else None
        if result is not None and result.get("kind") == "clicked":
            self._log_msg("INFO", "[程序] 预约操作结果：已点击提交按钮，正在等待并核对预约确认页…")
            return self._verify_flow(intent, rule, hit, submit_mono, action=action)
        if result is not None and result.get("kind") in PRE_CLICK_SAFE_KINDS:
            try:
                cleared = self.state.clear_pending_intent(intent["id"])
            except Exception:
                return self._pause("state_write_failed", detail="pending_intent_clear_failed",
                                   sample=result, post=hit.post, intent=intent)
            if not cleared:
                return self._pause("state_write_failed", detail="pending_intent_mismatch",
                                   sample=result, post=hit.post, intent=intent)
            rule.highlight = None
            self._status_update(intent_pending=False, highlight=None)
            self._emit("intent_cleared_preclick", {"intent_id": intent["id"],
                                                   "kind": result.get("kind")})
            return self._dispatch_pre_click(result.get("kind"), rule, hit, sample=result)
        # 其余一切视为可能已点击：保留意图只读核对
        return self._verify_flow(intent, rule, hit, submit_mono, action=action)

    def _selection_ready(self, sample, hit: Hit) -> bool:
        if not isinstance(sample, dict) or sample.get("kind") != "calendar":
            return False
        if sample.get("selected_day") != hit.date:
            return False
        if hit.time_slot == "":
            if sample.get("date_only") is not True:
                return False
            return bool(sample.get("submit"))
        return (sample.get("selected_times") == [hit.time_slot] and bool(sample.get("submit")))

    def _day_ready(self, sample, hit: Hit) -> bool:
        return (isinstance(sample, dict) and sample.get("kind") == "calendar"
                and sample.get("selected_day") == hit.date)

    def _wait_selected(self, rule, hit: Hit, deadline: float, date_only: bool = False,
                       day_only: bool = False):
        last = None
        while True:
            remaining = deadline - self._mono()
            if remaining <= 0:
                return False, "select_timeout", last
            sample = self._inspect(rule, timeout=min(5.0, max(0.2, remaining)))
            last = sample
            if day_only:
                if self._day_ready(sample, hit):
                    return True, "", sample
            elif self._selection_ready(sample, hit):
                if date_only:
                    # date_only 需再连续读一次同日确认
                    sample2 = self._inspect(rule, timeout=min(5.0, max(0.2, deadline - self._mono())))
                    if self._selection_ready(sample2, hit) and sample2.get("selected_day") == sample.get("selected_day"):
                        return True, "", sample2
                    last = sample2
                    return False, "date_only_unconfirmed", last
                return True, "", sample
            kind = sample.get("kind") if isinstance(sample, dict) else None
            if kind not in {"calendar", "empty"}:
                return False, "page_changed", sample
            self._sleep(min(0.2, max(0.05, deadline - self._mono())))

    def _select_flow(self, hit: Hit, rule, finish_deadline: float):
        try:
            sample = self._inspect(rule, timeout=min(5.0, max(0.2, finish_deadline - self._mono())))
        except BreakerError:
            raise
        if not isinstance(sample, dict) or sample.get("kind") not in {"calendar", "empty"}:
            return False, "not_calendar", sample
        date_only = (hit.time_slot == "")
        if sample.get("selected_day") != hit.date:
            remaining = finish_deadline - self._mono()
            if remaining <= 0:
                return False, "finish_budget", sample
            self._log_msg("INFO", f"[程序] 预约操作：正在日历中选择日期 {hit.date}")
            try:
                h = self.page.begin_action("choose_day", rule, {"date": hit.date},
                                           timeout=min(5.0, max(0.2, remaining)))
            except BreakerError:
                raise
            except (PageActionError, PageNetworkError):
                return False, "choose_day_failed", sample
            except Exception:
                return False, "choose_day_failed", sample
            res = h.result if isinstance(h.result, dict) else {}
            if res.get("kind") in WATCH_KINDS:
                return False, f"choose_day_{res.get('kind')}", res
            wait_deadline = min(finish_deadline, self._mono() + 2.0)
            ok, detail, sample = self._wait_selected(rule, hit, wait_deadline, day_only=True)
            if not ok:
                return False, detail, sample
        if hit.time_slot != "" and (not isinstance(sample, dict) or sample.get("selected_times") != [hit.time_slot]):
            remaining = finish_deadline - self._mono()
            if remaining <= 0:
                return False, "finish_budget", sample
            self._log_msg("INFO", f"[程序] 预约操作：正在选择时段 {hit.time_slot}")
            try:
                h = self.page.begin_action("choose_time", rule,
                                           {"date": hit.date, "time_slot": hit.time_slot},
                                           timeout=min(5.0, max(0.2, remaining)))
            except BreakerError:
                raise
            except (PageActionError, PageNetworkError):
                return False, "choose_time_failed", sample
            except Exception:
                return False, "choose_time_failed", sample
            res = h.result if isinstance(h.result, dict) else {}
            if res.get("kind") in WATCH_KINDS:
                return False, f"choose_time_{res.get('kind')}", res
            wait_deadline = min(finish_deadline, self._mono() + 2.0)
            ok, detail, sample = self._wait_selected(rule, hit, wait_deadline, date_only=False)
            if not ok:
                return False, detail, sample
        if self._mono() >= finish_deadline:
            return False, "finish_budget", sample
        final = self._inspect(rule, timeout=min(5.0, max(0.2, finish_deadline - self._mono())))
        if not self._selection_ready(final, hit):
            return False, "selection_unconfirmed", final
        if date_only:
            sample2 = self._inspect(rule, timeout=min(5.0, max(0.2, finish_deadline - self._mono())))
            if not self._selection_ready(sample2, hit) or sample2.get("selected_day") != final.get("selected_day"):
                return False, "date_only_unconfirmed", sample2
            return True, "", sample2
        return True, "", final

    def _dispatch_pre_click(self, kind: str, rule, hit: Hit, *, sample: dict | None) -> BookResult:
        post = hit.post
        if kind in WATCH_KINDS:
            return BookResult(action="watch", reason=f"preclick_{kind}", detail=str(kind),
                              sample=sample, post=post)
        if kind in STRUCTURAL_KINDS:
            return self._pause(kind, detail="preclick_structural", sample=sample, post=post)
        if kind == "payment_gate":
            return self._pause("payment_gate", detail="preclick_payment_gate", sample=sample, post=post)
        if kind == "site_challenge":
            return self._manual("site_challenge", detail="提交前站点要求人工验证", sample=sample, post=post)
        if kind in {"site_blocked", "site_rate_limited", "site_network_error", "site_unavailable"}:
            return self._pause(kind, detail="preclick_site_error", sample=sample, post=post)
        if kind == "access":
            try:
                obs = gates.classify_current(self.page)
            except BreakerError as exc:
                return self._breaker_result(exc, post=post, sample=sample)
            except Exception as exc:
                return self._pause("page_changed_before_submit", detail=type(exc).__name__,
                                   sample=sample, post=post)
            state = getattr(obs, "state", "")
            page_kind = getattr(obs, "page_kind", None)
            if state == "challenge":
                return self._manual("challenge", detail="提交前检测到安全验证", sample=sample, post=post)
            if state in {"blocked", "network_error", "site_error"}:
                return self._pause(state, detail=getattr(obs, "detail", ""), sample=sample, post=post)
            if state == "ready" and page_kind in {"sign_in", "signed_out", "login_landing"}:
                return BookResult(action="login", reason="access_login",
                                  detail="提交前发现登录已失效，进入登录流程（不重放提交）",
                                  sample=sample, post=post)
            return self._pause("page_changed_before_submit", detail=getattr(obs, "detail", "") or state,
                               sample=sample, post=post)
        return self._pause("page_changed_before_submit", detail=str(kind), sample=sample, post=post)

    # ---- 只读核对（§12.2） ----
    def _confirmation_decision(self, sample, intent: dict, rule,
                               *, allow_generic_route: bool = False) -> BookResult | None:
        kind = sample.get("kind") if isinstance(sample, dict) else None
        if kind == "confirmation":
            verdict, detail = self.compare_confirmation(sample, intent, rule,
                                                        allow_generic_route=allow_generic_route)
            if verdict == "mismatch":
                return self._pause("confirmation_mismatch", detail=detail, sample=sample,
                                   post=str(intent.get("post") or ""), intent=intent)
            if verdict == "unverified":
                return self._pause("unverified_confirmation", detail=detail, sample=sample,
                                   post=str(intent.get("post") or ""), intent=intent)
            return None
        if kind in {"unverified_confirmation", "route_unverified"}:
            detail = str((sample or {}).get("detail") or kind)
            return self._pause("unverified_confirmation", detail=detail, sample=sample,
                               post=str(intent.get("post") or ""), intent=intent)
        if kind in {"route_mismatch", "wrong_group", "post_missing"}:
            return self._pause(kind, detail=str((sample or {}).get("detail") or kind),
                               sample=sample, post=str(intent.get("post") or ""), intent=intent)
        return None

    def _open_confirmation(self, rule, *, intent: dict | None = None):
        """返回 (clicked, nav_kind, nav_sample, direct_result)。clicked 一旦 True 永不重复点击。"""
        try:
            handle = self.page.begin_action("open_confirmation", rule, timeout=5.0)
        except BreakerError as exc:
            return False, None, None, self._breaker_result(exc, intent=intent)
        except PageNetworkError as exc:
            return False, None, None, self._pause_from_page_error(exc, intent=intent)
        except PageActionError:
            # 脚本异常可能已完成点击：保守视为已点击，禁止重复
            return True, None, None, None
        except Exception:
            return True, None, None, None
        res = handle.result if isinstance(handle.result, dict) else {}
        rk = res.get("kind")
        if rk == "clicked":
            try:
                nav = self.page.wait_after_action(handle, rule, deadline=20.0)
            except BreakerError as exc:
                return True, None, None, self._breaker_result(exc, intent=intent)
            except PageNetworkError as exc:
                return True, None, None, self._pause_from_page_error(exc, intent=intent)
            except Exception:
                return True, None, None, None
            kind = str(getattr(nav, "kind", "") or "")
            sample = getattr(nav, "sample", None)
            if kind in {"confirmation", "unverified_confirmation", "route_mismatch",
                        "route_unverified", "wrong_group", "post_missing"}:
                if isinstance(sample, dict):
                    if not sample.get("kind"):
                        sample = {**sample, "kind": kind}
                else:
                    sample = {"kind": kind}
                return True, kind, sample, None
            return True, kind, sample if isinstance(sample, dict) else None, None
        if rk == "already_confirmation":
            return False, "already_confirmation", res, None
        if rk == "payment_gate":
            return False, "payment_gate", res, None
        if rk == "access":
            return False, "access", res, None
        if rk == "not_found":
            return False, "not_found", res, None
        return True, str(rk or "unknown"), res if isinstance(res, dict) else None, None

    def _pause_from_page_error(self, exc: PageNetworkError, *, intent: dict | None = None,
                               post: str = "", sample: dict | None = None) -> BookResult:
        kind = str(getattr(exc, "kind", "") or "network_error")
        detail = str(getattr(exc, "detail", "") or kind)
        if kind in {"blocked", "site_error"}:
            return self._pause(kind, detail=detail, sample=sample, post=post, intent=intent)
        if kind in {"site_blocked", "site_rate_limited", "site_network_error", "site_unavailable"}:
            return self._pause(kind, detail=detail, sample=sample, post=post, intent=intent)
        if kind == "timeout" and detail == "page_not_ready":
            return self._pause("page_timeout", detail=detail, sample=sample, post=post, intent=intent)
        return self._pause("network_error", detail=detail, sample=sample, post=post, intent=intent)

    def _verify_flow(self, intent: dict, rule, hit: Hit, submit_mono: float, *,
                     action: str = "book", tick_cb=None) -> BookResult:
        verify_deadline = submit_mono + 60.0
        if tick_cb is None:
            tick_cb = self._tick_cb
        self._status_state("VERIFYING", step="verify", detail="只读核对提交结果",
                           intent_pending=True, target_post=hit.post)
        confirmation_clicked = False
        confirmation_attempted = False
        access_open_tried = False
        while True:
            guard_res = self._guard_check(intent=intent, post=hit.post)
            if guard_res is not None:
                return guard_res
            if tick_cb is not None:
                try:
                    tick_res = tick_cb()
                except Exception:
                    tick_res = None
                if isinstance(tick_res, BookResult):
                    return tick_res
            now = self._mono()
            if now > verify_deadline:
                msg = "提交结果不明，请人工核对官网；程序不会重复提交"
                self._alert("submission_unclear", "strong", msg)
                return self._pause("submission_unclear", detail=msg, policy="ENTER_RECHECK",
                                   sample=None, post=hit.post, intent=intent)
            remaining = verify_deadline - now
            try:
                sample = self.page.inspect_calendar("inspect", rule,
                                                    timeout=min(5.0, max(0.2, remaining)))
            except BreakerError as exc:
                return self._breaker_result(exc, intent=intent, post=hit.post)
            except Exception:
                sample = None
            if isinstance(sample, dict):
                self._observe_sample(sample, "verify")
            kind = sample.get("kind") if isinstance(sample, dict) else None
            # 改签统一结果评估（§13.4）
            if action == "reschedule":
                decision = self._confirmation_decision(sample, intent, rule, allow_generic_route=True)
                if decision is not None:
                    return decision
                if kind == "confirmation":
                    verdict, _detail = self.compare_confirmation(sample, intent, rule,
                                                                 allow_generic_route=True)
                    if verdict == "confirmed":
                        outcome = evaluate_reschedule_outcome(self.page, intent, self.adapter,
                                                              rule, self.state)
                        res = self._handle_reschedule_outcome(outcome, intent, rule, hit)
                        if res is not None:
                            return res
                elif kind in {"calendar", "empty", "choose_post"} and not confirmation_attempted:
                    confirmation_attempted = True
                    clicked, nav_kind, nav_sample, direct = self._open_confirmation(rule, intent=intent)
                    if direct is not None:
                        return direct
                    if clicked:
                        confirmation_clicked = True
                    if nav_kind in {"challenge", "site_challenge"}:
                        return self._manual("challenge", detail="核对阶段检测到安全验证",
                                            sample=nav_sample, post=hit.post, intent=intent)
                    if nav_kind in {"blocked", "network_error", "site_error", "site_blocked",
                                    "site_rate_limited", "site_network_error", "site_unavailable"}:
                        return self._pause(nav_kind, detail="confirmation_open", sample=nav_sample,
                                           post=hit.post, intent=intent)
                    if nav_kind == "payment_gate":
                        return self._pause("payment_gate", detail="confirmation_open",
                                           sample=nav_sample, post=hit.post, intent=intent)
                    if nav_kind in {"confirmation", "unverified_confirmation", "route_mismatch",
                                    "route_unverified", "wrong_group", "post_missing"}:
                        decision = self._confirmation_decision(nav_sample, intent, rule,
                                                               allow_generic_route=True)
                        if decision is not None:
                            return decision
                        if nav_kind == "confirmation":
                            outcome = evaluate_reschedule_outcome(self.page, intent, self.adapter,
                                                                  rule, self.state)
                            res = self._handle_reschedule_outcome(outcome, intent, rule, hit)
                            if res is not None:
                                return res
                elif kind == "access":
                    gate = self._gate_kind()
                    if gate is not None:
                        return gate
                    if not confirmation_clicked and not access_open_tried:
                        access_open_tried = True
                        clicked, nav_kind, nav_sample, direct = self._open_confirmation(rule, intent=intent)
                        if direct is not None:
                            return direct
                        if clicked:
                            confirmation_clicked = True
                        if nav_kind in {"confirmation", "unverified_confirmation", "route_mismatch",
                                        "route_unverified", "wrong_group", "post_missing"}:
                            decision = self._confirmation_decision(nav_sample, intent, rule,
                                                                   allow_generic_route=True)
                            if decision is not None:
                                return decision
                elif kind in {"challenge", "site_challenge"}:
                    return self._manual("challenge", detail="核对阶段检测到安全验证",
                                        sample=sample, post=hit.post, intent=intent)
                elif kind in {"blocked", "site_blocked", "site_rate_limited",
                              "site_network_error", "site_unavailable"} or kind is None:
                    if kind is not None:
                        return self._pause(kind, detail="verify_page_error", sample=sample,
                                           post=hit.post, intent=intent)
                # 其余 loading/unknown/None/indeterminate 继续等待
                outcome = evaluate_reschedule_outcome(self.page, intent, self.adapter,
                                                      rule, self.state)
                res = self._handle_reschedule_outcome(outcome, intent, rule, hit, time_up=False)
                if res is not None:
                    return res
            else:
                decision = self._confirmation_decision(sample, intent, rule)
                if decision is not None:
                    return decision
                if kind == "confirmation":
                    finished = self._finalize_success(intent, sample, rule, action="book")
                    if finished is not None:
                        return finished
                elif kind in {"calendar", "empty", "choose_post"}:
                    if not confirmation_attempted:
                        confirmation_attempted = True
                        clicked, nav_kind, nav_sample, direct = self._open_confirmation(rule, intent=intent)
                        if direct is not None:
                            return direct
                        if clicked:
                            confirmation_clicked = True
                        if nav_kind == "payment_gate":
                            return self._pause("payment_gate", detail="confirmation_open",
                                               sample=nav_sample, post=hit.post, intent=intent)
                        if nav_kind in {"challenge", "site_challenge"}:
                            return self._manual("challenge", detail="核对阶段检测到安全验证",
                                                sample=nav_sample, post=hit.post, intent=intent)
                        if nav_kind in {"blocked", "network_error", "site_error", "site_blocked",
                                        "site_rate_limited", "site_network_error", "site_unavailable"}:
                            return self._pause(nav_kind, detail="confirmation_open",
                                               sample=nav_sample, post=hit.post, intent=intent)
                        if nav_kind in {"confirmation", "unverified_confirmation", "route_mismatch",
                                        "route_unverified", "wrong_group", "post_missing"}:
                            decision = self._confirmation_decision(nav_sample, intent, rule)
                            if decision is not None:
                                return decision
                            if nav_kind == "confirmation":
                                finished = self._finalize_success(intent, nav_sample, rule, action="book")
                                if finished is not None:
                                    return finished
                elif kind == "access":
                    gate = self._gate_kind(intent=intent, post=hit.post, sample=sample)
                    if gate is not None:
                        return gate
                    if not confirmation_clicked and not access_open_tried:
                        access_open_tried = True
                        clicked, nav_kind, nav_sample, direct = self._open_confirmation(rule, intent=intent)
                        if direct is not None:
                            return direct
                        if clicked:
                            confirmation_clicked = True
                        if nav_kind == "payment_gate":
                            return self._pause("payment_gate", detail="confirmation_open",
                                               sample=nav_sample, post=hit.post, intent=intent)
                        if nav_kind in {"confirmation", "unverified_confirmation", "route_mismatch",
                                        "route_unverified", "wrong_group", "post_missing"}:
                            decision = self._confirmation_decision(nav_sample, intent, rule)
                            if decision is not None:
                                return decision
                            if nav_kind == "confirmation":
                                finished = self._finalize_success(intent, nav_sample, rule, action="book")
                                if finished is not None:
                                    return finished
                elif kind in {"challenge", "site_challenge"}:
                    return self._manual("challenge", detail="核对阶段检测到安全验证",
                                        sample=sample, post=hit.post, intent=intent)
                elif kind in {"blocked", "site_blocked", "site_rate_limited",
                              "site_network_error", "site_unavailable", "network_error"}:
                    return self._pause(kind, detail="verify_page_error", sample=sample,
                                       post=hit.post, intent=intent)
            self._sleep(min(1.0, max(0.05, verify_deadline - self._mono())))

    def _gate_kind(self, *, intent: dict | None = None, post: str = "",
                   sample: dict | None = None) -> BookResult | None:
        try:
            obs = gates.classify_current(self.page)
        except BreakerError as exc:
            return self._breaker_result(exc, intent=intent, post=post, sample=sample)
        except Exception:
            return None
        state = getattr(obs, "state", "")
        page_kind = getattr(obs, "page_kind", None)
        if state == "challenge":
            return self._manual("challenge", detail="核对阶段检测到安全验证", sample=sample,
                                post=post, intent=intent)
        if state in {"blocked", "network_error", "site_error"}:
            return self._pause(state, detail=getattr(obs, "detail", ""), sample=sample,
                               post=post, intent=intent)
        if state == "ready" and page_kind in {"sign_in", "signed_out", "login_landing"}:
            return self._pause("login_required", detail="核对阶段检测到登录页，不自动登录",
                               sample=sample, post=post, intent=intent)
        return None

    def _observe_sample(self, sample, context: str) -> None:
        if not isinstance(sample, dict):
            return
        fn = self._observe_fn
        if fn is None and self.scheduler is not None:
            fn = getattr(self.scheduler, "_observe", None)
        if fn is not None:
            try:
                fn(sample, context)
            except Exception:
                pass

    def _handle_reschedule_outcome(self, outcome, intent: dict, rule, hit: Hit,
                                   *, time_up: bool = True) -> BookResult | None:
        name = getattr(outcome, "outcome", "")
        detail = str(getattr(outcome, "detail", "") or "")
        level = str(getattr(outcome, "level", "strong") or "strong")
        policy = str(getattr(outcome, "resume_policy", "EXIT_ONLY") or "EXIT_ONLY")
        post = hit.post
        if name == "success":
            conf = getattr(outcome, "confirmation", None) or {}
            new_state = getattr(outcome, "new_state", "")
            if new_state == "confirmed" and isinstance(conf, dict) and conf.get("kind") != "confirmation":
                sample = None
                self._last_confirmation_sample = conf
                new_appointment = {
                    "post": intent.get("post"), "date": intent.get("date"),
                    "time_slot": intent.get("time_slot"),
                    "reference": conf.get("reference"),
                    "members": list(_norm_members(conf.get("members") or intent.get("members"))),
                }
                return self._finalize_reschedule_from_status(intent, rule, conf, new_appointment)
            sample = conf if isinstance(conf, dict) and conf.get("kind") == "confirmation" else {
                "kind": "confirmation", **conf}
            return self._finalize_success(intent, sample, rule, action="reschedule")
        if name in {"reschedule_old_still_present", "reschedule_old_state_unknown",
                    "confirmation_mismatch", "unverified_confirmation",
                    "submission_unclear", "reschedule_old_gone_new_unconfirmed"}:
            if name == "submission_unclear" and not time_up:
                return None
            if name == "reschedule_old_gone_new_unconfirmed":
                msg = "改签最高告警：旧预约已消失但新预约未确认，请立即人工核对官网"
                self._alert("reschedule_old_gone_new_unconfirmed", "critical", msg)
                return self._pause(name, detail=detail or msg, level="critical",
                                   policy="EXIT_ONLY", post=post, intent=intent)
            return self._pause(name, detail=detail, level=level, policy=policy,
                               post=post, intent=intent)
        return None

    # ---- 成功收尾（§12.3） ----
    def _same_fields(self, a: dict, b: dict) -> bool:
        for field in ("kind", "date", "time_slot", "post", "reference", "route"):
            if (a.get(field) or "") != (b.get(field) or ""):
                return False
        return sorted(_norm_members(a.get("members"))) == sorted(_norm_members(b.get("members")))

    def _write_confirmation_evidence(self, sample: dict) -> str | None:
        if self.evidence is None:
            return None
        try:
            if hasattr(self.page, "page_text"):
                self.evidence.write_confirmation_text(self.page.page_text())
        except Exception:
            pass
        try:
            url = self.page.url() if hasattr(self.page, "url") else ""
        except Exception:
            url = ""
        data = {
            "kind": "confirmation", "post": sample.get("post"),
            "members": list(sample.get("members") or []), "date": sample.get("date"),
            "time_slot": sample.get("time_slot"), "reference": sample.get("reference"),
            "route": sample.get("route"), "url": url, "checked_at": self._now_iso(),
        }
        try:
            self.evidence.write_confirmation_json(data)
        except Exception:
            pass
        return getattr(getattr(self.evidence, "dir", None), "name", None)

    def _official_booking(self, intent: dict | None, sample: dict, action: str,
                          evidence_name: str | None, *, post: str = "") -> dict:
        post = post or (intent or {}).get("post") or sample.get("post")
        booking = {
            "action": "reschedule" if action == "reschedule" else ("existing" if action == "existing" else "book"),
            "post": post, "date": sample.get("date"), "time_slot": sample.get("time_slot"),
            "reference": sample.get("reference"), "members": list(sample.get("members") or []),
            "route": sample.get("route"), "confirmed_at": self._now_iso(),
            "evidence_dir": f"runs/{evidence_name}/" if evidence_name else None,
            "run_id": self.run_id,
        }
        if intent is not None:
            booking["intent_id"] = intent.get("id")
        return booking

    def _finalize_success(self, intent: dict | None, sample: dict, rule, *,
                          action: str = "book", new_appointment: dict | None = None,
                          post: str = "") -> BookResult | None:
        # 1. 证据先落盘
        try:
            shot = self.page.screenshot(full=True) if hasattr(self.page, "screenshot") else b""
            if shot and self.evidence is not None:
                self.evidence.write_screenshot("confirmation.png", shot)
        except Exception:
            pass
        # 字段级二次确认为准；页面跳变则回核对循环
        if action != "existing" or intent is not None:
            recheck = self._inspect(rule, timeout=5.0)
            rkind = recheck.get("kind") if isinstance(recheck, dict) else None
            if rkind != "confirmation":
                return None
            if intent is not None:
                verdict, detail = self.compare_confirmation(
                    recheck, intent, rule, allow_generic_route=(action == "reschedule"))
                if verdict == "mismatch":
                    return self._pause("confirmation_mismatch", detail=detail, sample=recheck,
                                       post=str(intent.get("post") or ""), intent=intent)
                if verdict == "unverified":
                    return self._pause("unverified_confirmation", detail=detail, sample=recheck,
                                       post=str(intent.get("post") or ""), intent=intent)
            elif not self._same_fields(sample, recheck):
                return None
            sample = recheck
        evidence_name = self._write_confirmation_evidence(sample)
        if action == "existing":
            official = self._official_booking(None, sample, "existing", evidence_name)
            prev = self.state.copy()
            try:
                self.state.mark_done(official)
            except Exception:
                self._restore_state(prev)
                return self._pause("state_write_failed", detail="mark_done_failed",
                                   sample=sample, post=post or str(sample.get("post") or ""))
        else:
            official = self._official_booking(intent, sample, action, evidence_name, post=post)
            reschedule_new = None
            if action == "reschedule":
                reschedule_new = new_appointment or {
                    "post": sample.get("post") or (intent or {}).get("post"),
                    "date": sample.get("date"), "time_slot": sample.get("time_slot"),
                    "reference": sample.get("reference"),
                    "members": list(sample.get("members") or (intent or {}).get("members") or []),
                }
            prev = self.state.copy()
            try:
                self.state.mark_done(official, reschedule_new=reschedule_new)
            except Exception:
                self._restore_state(prev)
                return self._pause("state_write_failed", detail="mark_done_failed",
                                   sample=sample, post=post or str(sample.get("post") or ""),
                                   intent=intent)
        if self.evidence is not None:
            try:
                self.evidence.copy_state(self.state.copy())
            except Exception:
                pass
        post_name = official.get("post") or ""
        date = official.get("date") or ""
        time_slot = official.get("time_slot") or ""
        reference = official.get("reference") or ""
        success_text = f"已确认预约 {post_name} {date} {time_slot}".strip()
        if reference:
            success_text += f" 确认号 {reference}"
        rule.highlight = {"kind": "success", "text": success_text}
        try:
            self._inspect(rule, timeout=2.0)
        except Exception:
            pass
        self._emit("confirmation_verified", {
            "intent_id": (intent or {}).get("id"), "action": official.get("action"),
            "post": post_name, "date": date, "time_slot": time_slot,
            "reference": reference, "evidence_dir": evidence_name,
            "route": official.get("route"),
        })
        msg = (f"预约成功：{post_name} {date} {time_slot}，确认号 {reference}，"
               f"请保存确认单（证据目录 runs/{evidence_name or ''}/）")
        self._log_msg("INFO", f"【抢号成功】{msg}")
        self._alert("success", "critical", msg)
        self._status_state("DONE", step="done", detail=msg, intent_pending=False,
                           highlight=rule.highlight, last_error=None,
                           post=post_name, target_post=post_name)
        return BookResult(action="success", reason="success", detail=msg, sample=sample,
                          post=post_name, intent=intent)

    def _finalize_reschedule_from_status(self, intent: dict, rule, conf: dict,
                                         new_appointment: dict) -> BookResult | None:
        # appointment_status 已确认且旧预约 gone：以确认字段做证据与收尾
        fake_rule = rule
        try:
            shot = self.page.screenshot(full=True) if hasattr(self.page, "screenshot") else b""
            if shot and self.evidence is not None:
                self.evidence.write_screenshot("confirmation.png", shot)
        except Exception:
            pass
        sample = {"kind": "confirmation", "post": conf.get("post") or intent.get("post"),
                  "members": list(conf.get("members") or intent.get("members") or []),
                  "date": conf.get("date") or intent.get("date"),
                  "time_slot": conf.get("time_slot") or intent.get("time_slot"),
                  "reference": conf.get("reference"), "route": conf.get("route")}
        evidence_name = self._write_confirmation_evidence(sample)
        official = self._official_booking(intent, sample, "reschedule", evidence_name)
        prev = self.state.copy()
        try:
            self.state.mark_done(official, reschedule_new=new_appointment)
        except Exception:
            self._restore_state(prev)
            return self._pause("state_write_failed", detail="mark_done_failed",
                               sample=sample, post=str(sample.get("post") or ""), intent=intent)
        if self.evidence is not None:
            try:
                self.evidence.copy_state(self.state.copy())
            except Exception:
                pass
        post_name = official.get("post") or ""
        date = official.get("date") or ""
        time_slot = official.get("time_slot") or ""
        reference = official.get("reference") or ""
        success_text = f"已确认预约 {post_name} {date} {time_slot}".strip()
        if reference:
            success_text += f" 确认号 {reference}"
        fake_rule.highlight = {"kind": "success", "text": success_text}
        try:
            self._inspect(fake_rule, timeout=2.0)
        except Exception:
            pass
        self._emit("confirmation_verified", {
            "intent_id": intent.get("id"), "action": "reschedule", "post": post_name,
            "date": date, "time_slot": time_slot, "reference": reference,
            "evidence_dir": evidence_name, "route": official.get("route"),
        })
        msg = (f"预约成功：{post_name} {date} {time_slot}，确认号 {reference}，"
               f"请保存确认单（证据目录 runs/{evidence_name or ''}/）")
        self._log_msg("INFO", f"【抢号成功】{msg}")
        self._alert("success", "critical", msg)
        self._status_state("DONE", step="done", detail=msg, intent_pending=False,
                           highlight=fake_rule.highlight, last_error=None,
                           post=post_name, target_post=post_name)
        return BookResult(action="success", reason="success", detail=msg, sample=sample,
                          post=post_name, intent=intent)

    def _restore_state(self, prev: dict) -> None:
        try:
            self.state.data.clear()
            self.state.data.update(prev)
        except Exception:
            pass

    # ---- 启动恢复（§12.5） ----
    def _appointment_status(self, rule) -> dict | None:
        try:
            res = self.page.inspect_calendar("appointment_status", rule)
        except BreakerError:
            raise
        except Exception:
            return None
        if not isinstance(res, dict) or res.get("kind") != "appointment_status":
            return None
        return res

    def _status_from_confirmation_sample(self, sample: dict) -> dict:
        if not isinstance(sample, dict):
            return {"kind": "appointment_status", "status": "indeterminate",
                    "confirmation": None, "link_selector": None, "positive_marker": None,
                    "detail": "confirmation_unavailable"}
        kind = sample.get("kind")
        if kind == "confirmation":
            return {"kind": "appointment_status", "status": "confirmed", "confirmation": {
                "post": sample.get("post"), "members": list(sample.get("members") or []),
                "date": sample.get("date"), "time_slot": sample.get("time_slot"),
                "reference": sample.get("reference"), "route": sample.get("route"),
            }, "link_selector": None, "positive_marker": None, "detail": ""}
        if kind in {"route_mismatch"}:
            return {"kind": "appointment_status", "status": "indeterminate", "confirmation": None,
                    "link_selector": None, "positive_marker": None, "detail": kind,
                    "confirmation_issue": kind, "confirmation_sample": sample}
        if kind in {"unverified_confirmation", "route_unverified"}:
            return {"kind": "appointment_status", "status": "indeterminate", "confirmation": None,
                    "link_selector": None, "positive_marker": None,
                    "detail": str(sample.get("detail") or kind),
                    "confirmation_issue": kind, "confirmation_sample": sample}
        return {"kind": "appointment_status", "status": "indeterminate", "confirmation": None,
                "link_selector": None, "positive_marker": None, "detail": str(kind or "unknown")}

    def recover(self, *, active_window_fn=None, adapter=None, rule=None) -> RecoveryOutcome:
        post = self.cfg.posts[0]
        rule = rule or self._rule(post)
        adapter = adapter if adapter is not None else self.adapter
        intent = self.state.data.get("pending_intent")
        guard_res = self._guard_check(post=post)
        if guard_res is not None:
            return RecoveryOutcome(action="pause", reason=guard_res.reason, detail=guard_res.detail,
                                   level=guard_res.level, policy=guard_res.policy)
        active_now = active_window_fn() if callable(active_window_fn) else active_window_fn

        # 页面状态先做门控分类
        try:
            gr = gates.classify_current(self.page)
        except BreakerError as exc:
            br = self._breaker_result(exc, post=post)
            return RecoveryOutcome(action="pause", reason=br.reason, detail=br.detail,
                                   level=br.level, policy=br.policy)
        except Exception:
            gr = None
        if gr is not None:
            if gr.state == "challenge":
                return RecoveryOutcome(action="manual", reason="challenge",
                                       detail="恢复检查发现安全验证，需要人工完成")
            if gr.state in {"blocked", "network_error", "site_error"}:
                return RecoveryOutcome(action="pause", reason=gr.state, detail=gr.detail)
            if gr.state == "ready" and gr.page_kind in {"sign_in", "signed_out"}:
                return RecoveryOutcome(action="need_login", reason="need_login",
                                       detail="恢复检查发现未登录")

        status = self._appointment_status(rule)
        if status is None:
            status = {"kind": "appointment_status", "status": "indeterminate",
                      "confirmation": None, "link_selector": None, "positive_marker": None,
                      "detail": "appointment_status_unavailable"}
        detail = str(status.get("detail") or "")
        # 页面不在预约/日历上下文且不在活跃窗口：允许一次 open_calendar 恢复导航
        need_nav = False
        if status.get("status") == "indeterminate":
            if detail in {"no_context", "empty_marker_not_found", "appointment_status_unavailable",
                          "unknown"}:
                need_nav = True
        if need_nav:
            active_now = active_window_fn() if callable(active_window_fn) else active_window_fn
            if active_now is not None:
                # 活跃窗口保护：不做任何导航，交主循环 §10.7 分支处理
                return RecoveryOutcome(action="window_handoff", reason="active_window",
                                       detail=detail, appointment_status=status)
            try:
                self._log_msg("INFO", f"[程序] 恢复核对：当前页无法直接判定（{detail or 'unknown'}），正在自动导航至日历页")
                nav = self.page.get(CALENDAR_URL, "calendar", rule=rule, deadline=20.0)
            except BreakerError as exc:
                br = self._breaker_result(exc, post=post)
                return RecoveryOutcome(action="pause", reason=br.reason, detail=br.detail,
                                       level=br.level, policy=br.policy)
            except PageNetworkError as exc:
                if getattr(exc, "kind", "") == "challenge":
                    return RecoveryOutcome(action="manual", reason="challenge",
                                           detail="恢复导航遇到安全验证，需要人工完成")
                br = self._pause_from_page_error(exc, post=post)
                return RecoveryOutcome(action="pause", reason=br.reason, detail=br.detail,
                                       level=br.level, policy=br.policy)
            except Exception as exc:
                return RecoveryOutcome(action="pause", reason="network_error",
                                       detail=type(exc).__name__)
            nav_kind = getattr(nav, "kind", "")
            nav_sample = getattr(nav, "sample", None)
            if nav_kind in {"challenge", "site_challenge"}:
                return RecoveryOutcome(action="manual", reason="challenge",
                                       detail="恢复导航遇到安全验证，需要人工完成",
                                       sample=nav_sample)
            if nav_kind in {"blocked", "site_blocked", "site_rate_limited", "site_network_error",
                            "site_unavailable", "network_error", "site_error"}:
                return RecoveryOutcome(action="pause", reason=nav_kind,
                                       detail=f"恢复导航失败: {nav_kind}", sample=nav_sample)
            if nav_kind in {"confirmation", "unverified_confirmation", "route_mismatch",
                            "route_unverified"}:
                status = self._status_from_confirmation_sample(nav_sample)
            elif nav_kind in {"wrong_group", "post_missing", "route_unverified", "route_mismatch",
                              "payment_gate"}:
                return RecoveryOutcome(action="pause", reason=nav_kind,
                                       detail="恢复导航日历校验失败", sample=nav_sample)
            else:
                if nav_kind in {"calendar", "empty"} and isinstance(nav_sample, dict):
                    self._observe_sample(nav_sample, "recovery_open_calendar")
                status2 = self._appointment_status(rule)
                if status2 is not None:
                    status = status2
        # 再次按当前页做只读核对（若导航后页面变为登录/挑战也需处理）
        try:
            gr2 = gates.classify_current(self.page)
        except Exception:
            gr2 = None
        if gr2 is not None:
            if gr2.state == "challenge":
                return RecoveryOutcome(action="manual", reason="challenge",
                                       detail="恢复检查发现安全验证，需要人工完成")
            if gr2.state in {"blocked", "network_error", "site_error"}:
                return RecoveryOutcome(action="pause", reason=gr2.state, detail=gr2.detail)

        st_name = str(status.get("status") or "indeterminate")
        # has_confirmation_link：仅窗口外且恰打开一次
        if st_name == "has_confirmation_link":
            active_now = active_window_fn() if callable(active_window_fn) else active_window_fn
            if active_now is not None:
                return RecoveryOutcome(action="pause", reason=self._active_unclear_reason(intent),
                                       detail="window_protected_confirmation_link",
                                       policy="ENTER_RECHECK" if self._pending_is_book(intent) else "EXIT_ONLY",
                                       appointment_status=status)
            selector = status.get("link_selector")
            pick = {"selector": selector, "src": "appointment_status"} if selector else {"src": "appointment_status"}
            try:
                self._log_msg("INFO", "[程序] 恢复核对：检测到预约确认入口，正在自动打开确认页")
                handle = self.page.begin_action("open_confirmation", rule, pick)
            except BreakerError as exc:
                br = self._breaker_result(exc, post=post)
                return RecoveryOutcome(action="pause", reason=br.reason, detail=br.detail,
                                       level=br.level, policy=br.policy)
            except PageNetworkError as exc:
                br = self._pause_from_page_error(exc, post=post)
                return RecoveryOutcome(action="pause", reason=br.reason, detail=br.detail)
            except Exception:
                handle = None
            res = handle.result if handle is not None and isinstance(handle.result, dict) else {}
            rk = res.get("kind")
            if rk == "clicked":
                try:
                    nav = self.page.wait_after_action(handle, rule, deadline=20.0)
                    if nav.kind in {"confirmation", "unverified_confirmation", "route_mismatch",
                                    "route_unverified"}:
                        status = self._status_from_confirmation_sample(getattr(nav, "sample", None))
                    elif nav.kind in {"challenge", "site_challenge"}:
                        return RecoveryOutcome(action="manual", reason="challenge",
                                               detail="打开确认页遇到安全验证，需要人工完成")
                    elif nav.kind in {"blocked", "network_error", "site_error", "site_blocked",
                                      "site_rate_limited", "site_network_error", "site_unavailable"}:
                        return RecoveryOutcome(action="pause", reason=nav.kind,
                                               detail="打开确认页失败",
                                               sample=getattr(nav, "sample", None))
                    else:
                        status = {"kind": "appointment_status", "status": "indeterminate",
                                  "confirmation": None, "link_selector": None,
                                  "positive_marker": None,
                                  "detail": getattr(nav, "detail", "") or "confirmation_open_timeout"}
                except BreakerError as exc:
                    br = self._breaker_result(exc, post=post)
                    return RecoveryOutcome(action="pause", reason=br.reason, detail=br.detail,
                                           level=br.level, policy=br.policy)
                except Exception:
                    status = {"kind": "appointment_status", "status": "indeterminate",
                              "confirmation": None, "link_selector": None,
                              "positive_marker": None, "detail": "confirmation_open_error"}
            elif rk == "payment_gate":
                return RecoveryOutcome(action="pause", reason="payment_gate",
                                       detail="打开确认页遇到缴费页")
            else:
                status = {"kind": "appointment_status", "status": "indeterminate",
                          "confirmation": None, "link_selector": None, "positive_marker": None,
                          "detail": f"confirmation_open_{rk or 'failed'}"}
        # no_appointment 必须两次间隔 1 秒一致，且 P-4 校准
        if status.get("status") == "no_appointment":
            if not (self.cfg.no_appointment_positive or []):
                status = {**status, "status": "indeterminate", "detail": "empty_state_uncalibrated"}
            else:
                self._sleep(1.0)
                status2 = self._appointment_status(rule)
                same = (isinstance(status2, dict)
                        and status2.get("status") == "no_appointment"
                        and status2.get("positive_marker") == status.get("positive_marker")
                        and (status2.get("confirmation") or None) == (status.get("confirmation") or None))
                if not same:
                    status = {**status, "status": "indeterminate", "detail": "read_inconsistent"}
        # 确认状态过 RouteTracker.observe
        if status.get("status") == "confirmed":
            conf = status.get("confirmation") or {}
            sample = {"kind": "confirmation", **conf}
            self._last_confirmation_sample = sample
            self._observe_sample(sample, "recovery_appointment_status")

        # 改签 pending intent：统一评估
        if isinstance(intent, dict) and intent.get("action") == "reschedule" and adapter is not None:
            active_now = active_window_fn() if callable(active_window_fn) else active_window_fn
            if active_now is not None and status.get("status") == "has_confirmation_link":
                return RecoveryOutcome(action="pause", reason="submission_unclear",
                                       detail="window_protected_confirmation_link",
                                       policy="ENTER_RECHECK", appointment_status=status)
            outcome = evaluate_reschedule_outcome(self.page, intent, adapter, rule, self.state)
            res = self._handle_reschedule_outcome(outcome, intent, rule,
                                                  Hit(str(intent.get("post") or post),
                                                      str(intent.get("date") or ""),
                                                      str(intent.get("time_slot") or "")))
            if res is None:
                return RecoveryOutcome(action="pause", reason="submission_unclear",
                                       detail="改签结果不明", policy="ENTER_RECHECK",
                                       appointment_status=status)
            if res.action == "success":
                return RecoveryOutcome(action="success", reason="success", detail=res.detail,
                                       confirmation={"kind": "confirmation",
                                                     **(res.sample or {})},
                                       mode="reschedule", appointment_status=status,
                                       sample=res.sample)
            return RecoveryOutcome(action=res.action, reason=res.reason, detail=res.detail,
                                   level=res.level, policy=res.policy,
                                   appointment_status=status)

        outcome = recover_decide(self.state, status, rule, adapter, cfg=self.cfg,
                                 reschedule_enabled=self.reschedule_enabled)
        if outcome.action == "success":
            conf = outcome.confirmation or {}
            sample = self._last_confirmation_sample
            if outcome.mode == "book":
                fake_sample = sample or {"kind": "confirmation", **conf}
                if fake_sample.get("kind") != "confirmation":
                    fake_sample = {"kind": "confirmation", **conf}
                intent_obj = intent if isinstance(intent, dict) else None
                finished = self._finalize_success(intent_obj, fake_sample, rule, action="book")
            elif outcome.mode == "existing":
                fake_sample = sample or {"kind": "confirmation", **conf}
                finished = self._finalize_success(None, fake_sample, rule, action="existing")
            else:
                finished = None
            if finished is None:
                return RecoveryOutcome(action="pause", reason="submission_unclear",
                                       detail="finalize_recheck_drift", policy="ENTER_RECHECK",
                                       appointment_status=status)
            if finished.action == "success":
                return RecoveryOutcome(action="success", reason="success", detail=finished.detail,
                                       confirmation=fake_sample, mode=outcome.mode,
                                       appointment_status=status, sample=fake_sample)
            return RecoveryOutcome(action=finished.action, reason=finished.reason,
                                   detail=finished.detail, level=finished.level,
                                   policy=finished.policy, appointment_status=status)
        return outcome

    def _pending_is_book(self, intent) -> bool:
        return isinstance(intent, dict) and intent.get("action") == "book"

    def _active_unclear_reason(self, intent) -> str:
        if isinstance(intent, dict):
            if intent.get("action") == "book":
                return "submission_unclear"
            if intent.get("action") == "reschedule":
                return "submission_unclear"
            return "submission_unclear"
        if self.reschedule_enabled:
            return "reschedule_current_unclear"
        return "existing_status_unclear"


def _route_verdict(conf: dict, state, cfg) -> tuple[str, str]:
    rs = state.data.get("route_state") or {}
    route = rs.get("route")
    if not (bool(rs.get("verified")) and route in {"interview", "waiver"}):
        return "unverified", "route_unverified"
    sample_route = conf.get("route")
    if sample_route in {"interview", "waiver"}:
        if sample_route != route:
            return "mismatch", "route"
        return "confirmed", ""
    if sample_route is None or sample_route in {"", "auto"}:
        generic = getattr(cfg, "generic_confirmation_route", None) if cfg is not None else None
        if sample_route is None and generic and generic == route:
            return "confirmed", "generic_route_calibrated"
        return "unverified", "route_missing"
    return "unverified", "route_invalid"


def _fields_match(conf: dict, expected: dict, rule, *, require_reference: bool = True) -> tuple[bool, str]:
    if str(conf.get("post") or "") != str(expected.get("post") or ""):
        return False, "post"
    if str(conf.get("date") or "") != str(expected.get("date") or ""):
        return False, "date"
    if str(conf.get("time_slot") or "") != str(expected.get("time_slot") or ""):
        return False, "time_slot"
    if require_reference and str(conf.get("reference") or "") != str(expected.get("reference") or ""):
        return False, "reference"
    if not REFERENCE_RE.match(str(conf.get("reference") or "")):
        return False, "reference"
    sample_members = _norm_members(conf.get("members"))
    expected_members = _norm_members(expected.get("members") if expected.get("members") is not None else rule.names)
    if expected_members and (not sample_members or sorted(sample_members) != sorted(expected_members)):
        return False, "members"
    return True, ""


def recover_decide(state, appointment_status: dict, rule, adapter=None, *, cfg=None,
                   reschedule_enabled: bool | None = None) -> RecoveryOutcome:
    """按 §12.5 第 3 步对 appointment_status 与 pending/official/reschedule 做统一判定。"""
    st = appointment_status if isinstance(appointment_status, dict) else {}
    status = str(st.get("status") or "indeterminate")
    conf = st.get("confirmation") if isinstance(st.get("confirmation"), dict) else None
    issue = st.get("confirmation_issue")
    detail = str(st.get("detail") or "")
    intent = state.data.get("pending_intent")
    official = state.data.get("official_booking")
    resched = state.data.get("reschedule") if isinstance(state.data.get("reschedule"), dict) else None
    resched_on = bool(cfg.reschedule_enabled if reschedule_enabled is None and cfg is not None
                      else (reschedule_enabled if reschedule_enabled is not None
                            else bool(state.data.get("reschedule"))))
    if not isinstance(intent, dict):
        intent = None

    if intent is not None:
        action = intent.get("action")
        if action == "book":
            if status == "confirmed" and conf is not None:
                ok, field = _fields_match(conf, intent, rule, require_reference=False)
                if not ok:
                    return RecoveryOutcome(action="pause", reason="confirmation_mismatch",
                                           detail=field, appointment_status=st, mode="book")
                rv, rdetail = _route_verdict(conf, state, cfg)
                if rv == "mismatch":
                    return RecoveryOutcome(action="pause", reason="confirmation_mismatch",
                                           detail=rdetail, appointment_status=st, mode="book")
                if rv == "unverified":
                    return RecoveryOutcome(action="pause", reason="unverified_confirmation",
                                           detail=rdetail, appointment_status=st, mode="book")
                return RecoveryOutcome(action="success", reason="success", confirmation=conf,
                                       appointment_status=st, mode="book",
                                       detail="恢复核对确认预约成功")
            if status == "indeterminate" and issue == "route_mismatch":
                return RecoveryOutcome(action="pause", reason="confirmation_mismatch",
                                       detail="route", appointment_status=st, mode="book")
            if status == "indeterminate" and issue in {"unverified_confirmation", "route_unverified"}:
                return RecoveryOutcome(action="pause", reason="unverified_confirmation",
                                       detail=detail or str(issue), appointment_status=st, mode="book")
            return RecoveryOutcome(action="pause", reason="submission_unclear",
                                   detail=detail or f"status_{status}", policy="ENTER_RECHECK",
                                   appointment_status=st, mode="book")
        # 改签 pending 分支由 Booker 使用 evaluate_reschedule_outcome 处理
        return RecoveryOutcome(action="pause", reason="submission_unclear",
                               detail="reschedule_pending_eval", policy="ENTER_RECHECK",
                               appointment_status=st, mode="reschedule")

    if not resched_on:
        if status == "confirmed" and conf is not None:
            if not isinstance(official, dict):
                return RecoveryOutcome(action="pause", reason="existing_appointment_unknown",
                                       detail="official_booking_missing", appointment_status=st,
                                       mode="existing")
            ok, field = _fields_match(conf, official, rule, require_reference=True)
            if not ok:
                return RecoveryOutcome(action="pause", reason="existing_appointment_unknown",
                                       detail=field, appointment_status=st, mode="existing")
            rv, rdetail = _route_verdict(conf, state, cfg)
            if rv == "mismatch":
                return RecoveryOutcome(action="pause", reason="confirmation_mismatch",
                                       detail=rdetail, appointment_status=st, mode="existing")
            if rv == "unverified":
                return RecoveryOutcome(action="pause", reason="unverified_confirmation",
                                       detail=rdetail, appointment_status=st, mode="existing")
            return RecoveryOutcome(action="success", reason="success", confirmation=conf,
                                   appointment_status=st, mode="existing",
                                   detail="已有预约与存档一致")
        if status == "indeterminate" and issue == "route_mismatch":
            return RecoveryOutcome(action="pause", reason="existing_appointment_unknown",
                                   detail="route", appointment_status=st, mode="existing")
        if status == "no_appointment":
            return RecoveryOutcome(action="proceed", reason="no_appointment",
                                   detail="正向证据确认无预约", appointment_status=st)
        return RecoveryOutcome(action="pause", reason="existing_status_unclear",
                               detail=detail or f"status_{status}", appointment_status=st,
                               mode="existing")

    # 无意图、改签模式
    if status == "confirmed" and conf is not None:
        current = (resched or {}).get("current_appointment") if resched else None
        if not isinstance(current, dict):
            return RecoveryOutcome(action="pause", reason="reschedule_current_unclear",
                                   detail="current_appointment_missing", appointment_status=st)
        ok, field = _fields_match(conf, current, rule, require_reference=True)
        if not ok:
            return RecoveryOutcome(action="pause", reason="reschedule_current_mismatch",
                                   detail=field, appointment_status=st)
        rv, rdetail = _route_verdict(conf, state, cfg)
        if rv != "confirmed":
            return RecoveryOutcome(action="pause", reason="reschedule_current_mismatch",
                                   detail=rdetail, appointment_status=st)
        return RecoveryOutcome(action="proceed", reason="reschedule_current_confirmed",
                               detail="当前改签基准预约已确认", appointment_status=st)
    if status == "no_appointment" or status == "indeterminate" or status == "has_confirmation_link":
        return RecoveryOutcome(action="pause", reason="reschedule_current_unclear",
                               detail=detail or f"status_{status}", appointment_status=st)
    return RecoveryOutcome(action="pause", reason="reschedule_current_unclear",
                           detail=f"status_{status}", appointment_status=st)


def progress_key(kind, sample, skipped_days, observed_months, pick) -> tuple:
    """§14.3 看门狗进度键。"""
    return (kind, repr(sample), len(skipped_days or ()), len(observed_months or ()), bool(pick))
