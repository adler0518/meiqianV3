"""放号调度、窗口条件补刷、人工恢复判定与就绪检查（方案 §10）。"""
from __future__ import annotations

import random
import threading
import time as _time
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from . import gates
from . import releases as releases_mod
from .browser import CALENDAR_URL, PageActionError, PageNetworkError
from .egress import BreakerError
from .filter import ScreeningState, has_usable_slots, make_rule
from .manual import format_countdown
from .releases import CHINA, Release, in_night
from .route import RouteTracker
from .state import ReleaseStateIOError, ReleaseStateStore, StateError, WindowState

RELEASE_RETRY_MIN_REMAINING_SECONDS = 5.0
RELEASE_RETRY_MAX_DEADLINE_SECONDS = 20.0
WINDOW_NAV_MAX = 2

STRUCTURAL_REASONS = {
    "wrong_group", "post_missing", "route_unverified", "route_mismatch",
    "payment_gate", "choose_post", "confirmation", "unverified_confirmation",
}
CAPTURE_KINDS = {"calendar", "empty"}


class _ClockAbsent:
    pass


def _to_china(dt):
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=CHINA)
    return dt.astimezone(CHINA)


def _parse_wall(value):
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return _to_china(value)
    if isinstance(value, str):
        try:
            return _to_china(datetime.fromisoformat(value))
        except ValueError:
            return None
    return None


@dataclass
class SchedulerAction:
    name: str = "wait"
    post: str = ""
    release_at: str = ""
    reason: str = ""
    detail: str = ""
    level: str = "strong"
    policy: str = "EXIT_ONLY"
    release: Release | None = None


@dataclass
class ExecResult:
    status: str = "ok"  # ok | fast_read | retry_pending | pause | manual | wait | deferred | login
    action: str = ""
    result: str = ""
    reason: str = ""
    detail: str = ""
    level: str = "strong"
    policy: str = "EXIT_ONLY"
    sample: dict | None = None
    post: str = ""
    release_at: str = ""


@dataclass
class RecoveryDecision:
    action: str = "outside_window"  # outside_window|fresh|pause|manual|fast_read|release_retry|late_recovered|missed
    handled: bool = False
    active: bool = False
    reason: str = ""
    detail: str = ""
    level: str = "strong"
    policy: str = "EXIT_ONLY"
    sample: dict | None = None
    post: str = ""
    release_at: str = ""
    missed: list = field(default_factory=list)
    missed_release_at: str | None = None
    anchor_release_end: datetime | None = None
    page_kind: str = ""
    post_match: bool = True
    usable_slots: bool = False
    resume_event: bool = False


class Scheduler:
    def __init__(self, cfg, clock, store: ReleaseStateStore, page, guard=None, state=None, *,
                 observe_fn=None, event_fn=None, log_fn=None, mono=None,
                 jitter_fn=None, next_release_fn=None, releases_between_fn=None, random_fn=None):
        self.cfg = cfg
        self.clock = clock
        self.store = store
        self.page = page
        self.guard = guard
        self.state = state
        self._event_fn = event_fn
        self._log_fn = log_fn
        self._mono = mono or _time.monotonic
        self._jitter_fn = jitter_fn
        self._next_release_fn = next_release_fn
        self._releases_between_fn = releases_between_fn
        self._random = random_fn or random.Random()

        self.posts = tuple(cfg.posts)
        self.window_seconds = float(cfg.pacing.release_window_seconds)
        self.poll_interval = float(cfg.pacing.poll_interval_seconds)
        self.poll_jitter = float(cfg.pacing.poll_jitter_seconds)
        self.ready_lead = timedelta(minutes=cfg.pacing.ready_lead_minutes)
        self.warmup = timedelta(minutes=cfg.pacing.warmup_minutes)
        self.night = dict(cfg.pacing.night_rest or {})

        self.tracker = None
        if observe_fn is not None:
            self._observe_fn = observe_fn
        elif state is not None:
            self.tracker = RouteTracker(state, cfg, event_fn=event_fn, clock=clock)
            self._observe_fn = None
        else:
            self._observe_fn = None

        self.screening = ScreeningState()
        self.rotation_index = 0
        self.last_switch_mono = store.last_switch_at
        self.next_regular_due_mono = None
        self.last_refresh_mono = None
        self.pause_started_mono = None
        self.pause_started_wall = None
        self.resume_event = False
        self.resume_source = "fresh_start"
        self.in_process_manual = False
        self.in_process_paused = False
        self.fast_read = False
        self.window_nav_inflight = False
        self.late_recovered = False
        self.page_post = None
        self._nav_lock = threading.Lock()
        self._planned_release = None

    # ---- 基础工具 ----
    def _emit(self, kind: str, data: dict | None = None, mono: float | None = None) -> None:
        if self._event_fn is None:
            return
        try:
            self._event_fn(kind, data or {})
        except Exception:
            pass

    def _log(self, level: str, message: str) -> None:
        if self._log_fn is None:
            return
        try:
            self._log_fn(level, message)
        except Exception:
            pass

    def _clock_lb(self) -> datetime:
        fn = getattr(self.clock, "now_lb", None) or getattr(self.clock, "now_lower", None)
        if fn is None:
            return _to_china(datetime.now(CHINA))
        return _to_china(fn())

    def _clock_ub(self) -> datetime:
        fn = getattr(self.clock, "now_ub", None) or getattr(self.clock, "now_upper", None)
        if fn is None:
            return self._clock_lb()
        return _to_china(fn())

    def _now_iso(self, now_lb: datetime | None = None) -> str:
        dt = now_lb or self._clock_lb()
        return dt.astimezone(CHINA).isoformat(timespec="seconds")

    @staticmethod
    def _iso(r: Release) -> str:
        return r.at.astimezone(CHINA).isoformat(timespec="seconds")

    def _jitter(self) -> float:
        if not bool(getattr(self.cfg.pacing, "jitter", True)):
            return 0.0
        if self._jitter_fn is not None:
            try:
                return float(self._jitter_fn())
            except Exception:
                return 0.0
        limit = max(0.0, self.poll_jitter)
        if limit <= 0:
            return 0.0
        return self._random.uniform(-limit, limit)

    def _remaining(self, r: Release, now_lb: datetime) -> float:
        return (r.end - now_lb).total_seconds()

    def _release_for(self, post: str, now_lb: datetime) -> Release | None:
        if self._next_release_fn is not None:
            return self._next_release_fn(post, now_lb)
        return releases_mod.next_release(post, now_lb, self.cfg.release_overrides, self.window_seconds)

    def _releases_between(self, lo: datetime, hi: datetime) -> list:
        if self._releases_between_fn is not None:
            return list(self._releases_between_fn(self.posts, lo, hi))
        return releases_mod.releases_between(
            self.posts, lo, hi, self.cfg.release_overrides, self.window_seconds)

    # ---- 放号目标 ----
    def approaching(self, now_lb: datetime):
        best = None
        for index, post in enumerate(self.posts):
            r = self._release_for(post, now_lb)
            if r is None:
                continue
            if r.at - self.ready_lead <= now_lb < r.end:
                key = (r.at, index)
                if best is None or key < best[0]:
                    best = (key, post, r)
        return (best[1], best[2]) if best is not None else None

    def active_release(self, now_lb: datetime):
        for index, post in enumerate(self.posts):
            r = self._release_for(post, now_lb)
            if r is None:
                continue
            if r.at <= now_lb < r.end:
                return post, r
        return None

    def next_release_summary(self, now_lb: datetime | None = None):
        now_lb = now_lb or self._clock_lb()
        found = releases_mod.next_release_for_start(
            now_lb, self.posts, self.cfg.release_overrides, self.window_seconds)
        if found is None:
            return None, None
        return found[0], found[1]

    def is_night(self, now_lb: datetime | None = None, now_ub: datetime | None = None,
                 night: dict | None = None) -> bool:
        now_lb = now_lb or self._clock_lb()
        now_ub = now_ub or self._clock_ub()
        night = self.night if night is None else night
        if not night or not night.get("enabled", True):
            return False
        return in_night(now_lb, night) or in_night(now_ub, night)

    def countdown_text(self, post: str = "", release: Release | None = None,
                       now_lb: datetime | None = None) -> str:
        now_lb = now_lb or self._clock_lb()
        return format_countdown(now_lb, release, posts=self.posts,
                                overrides=self.cfg.release_overrides,
                                window_seconds=self.window_seconds)

    def rule_for(self, post: str, highlight: dict | None = None):
        route_state = self.state.data.get("route_state") if self.state is not None else None
        return make_rule(self.cfg, route_state, target_post=post, highlight=highlight)

    # ---- 事件与观察 ----
    def _observe(self, sample, context: str = "") -> str:
        if not isinstance(sample, dict):
            return ""
        if self._observe_fn is not None:
            try:
                return self._observe_fn(sample, context) or ""
            except StateError:
                return "state_write_failed"
            except Exception:
                return "state_write_failed"
        if self.tracker is None:
            return ""
        try:
            return self.tracker.observe(sample, context=context) or ""
        except StateError:
            return "state_write_failed"
        except Exception:
            return "state_write_failed"

    def _note_post(self, sample) -> None:
        if not isinstance(sample, dict):
            return
        kind = sample.get("kind")
        if kind in {"calendar", "empty", "choose_post", "confirmation", "already_confirmation"}:
            post = sample.get("post")
            if isinstance(post, str) and post in self.posts:
                self.page_post = post
            elif len(self.posts) == 1:
                self.page_post = self.posts[0]

    def _emit_window(self, action: str, result: str, post: str, release_iso: str,
                     win: WindowState | None, *, extra: dict | None = None,
                     now_lb: datetime | None = None) -> None:
        data = {
            "action": action,
            "at": self._now_iso(now_lb),
            "post": post,
            "release_at": release_iso,
            "result": result,
            "persisted_state": win.as_dict() if win is not None else None,
        }
        if extra:
            data.update(extra)
        self._emit(action, data)

    def _emit_simple(self, action: str, result: str, post: str = "", release_iso: str = "",
                     *, extra: dict | None = None, now_lb: datetime | None = None) -> None:
        data = {
            "action": action,
            "at": self._now_iso(now_lb),
            "post": post,
            "release_at": release_iso,
            "result": result,
            "persisted_state": None,
        }
        if extra:
            data.update(extra)
        self._emit(action, data)

    # ---- 结果构造 ----
    def _pause(self, reason: str, *, action: str = "", post: str = "", release_at: str = "",
               detail: str = "", level: str = "strong", policy: str = "EXIT_ONLY") -> ExecResult:
        return ExecResult(status="pause", action=action, result="pause", reason=reason,
                          detail=detail, level=level, policy=policy, post=post, release_at=release_at)

    def _manual(self, reason: str, *, action: str = "", post: str = "", release_at: str = "",
                detail: str = "", level: str = "strong") -> ExecResult:
        return ExecResult(status="manual", action=action, result="manual", reason=reason,
                          detail=detail, level=level, policy="MANUAL_WAIT", post=post,
                          release_at=release_at)

    def _guard_pause_from_reason(self, raw_reason, *, action: str = "", post: str = "",
                                 release_at: str = "", detail: str = "") -> ExecResult:
        raw = str(raw_reason or "breaker")
        if raw == "system_sleep":
            return self._pause("system_sleep", action=action, post=post, release_at=release_at,
                               detail=detail or raw, level="critical")
        reason = raw if raw.startswith("egress_") else f"egress_{raw}"
        return self._pause(reason, action=action, post=post, release_at=release_at,
                           detail=detail or raw, level="strong")

    def _guard_check(self, action: str = "", post: str = "", release_at: str = "") -> ExecResult | None:
        if self.guard is None:
            return None
        try:
            self.guard.require_safe(self._mono())
        except BreakerError as exc:
            return self._guard_pause_from_reason(getattr(exc, "reason", "breaker"),
                                                 action=action, post=post, release_at=release_at)
        except Exception as exc:
            return self._pause("egress_unavailable", action=action, post=post,
                               release_at=release_at, detail=type(exc).__name__)
        return None

    def _classify_current(self):
        try:
            return gates.classify_current(self.page)
        except Exception:
            return gates.Result("loading", "无法读取当前页")

    # ---- 状态落盘辅助 ----
    def _fsync_attempt(self, win: WindowState, field_name: str, post: str, iso: str) -> bool:
        try:
            self.store.mark_attempt(win, field_name)
            return True
        except StateError as exc:
            self._emit_window("release_state_io_error", "state_write_failed", post, iso, win,
                              extra={"detail": type(exc).__name__})
            self._log("ERROR", f"release_state_io_error: mark_attempt {field_name} 失败")
            return False

    def _fsync_mutate(self, win: WindowState, post: str, iso: str, **changes) -> bool:
        try:
            self.store.mutate(win, **changes)
            return True
        except StateError as exc:
            self._emit_window("release_state_io_error", "state_write_failed", post, iso, win,
                              extra={"detail": type(exc).__name__})
            self._log("ERROR", f"release_state_io_error: mutate {sorted(changes)} 失败")
            return False

    def _fsync_failed(self, win: WindowState, kind: str, post: str, iso: str) -> bool:
        try:
            marker = getattr(self.store, "mark_window_failed", None)
            if callable(marker):
                marker(win, kind)
            else:
                self.store.mark_failed(win, kind)
            return True
        except StateError as exc:
            self._emit_window("release_state_io_error", "state_write_failed", post, iso, win,
                              extra={"detail": type(exc).__name__})
            self._log("ERROR", f"release_state_io_error: mark_window_failed {kind} 失败")
            return False

    @staticmethod
    def _failed_reason(win: WindowState) -> str:
        if win.release_failed:
            return "release_refresh_failed"
        if win.release_retry_failed:
            return "release_retry_failed"
        if win.late_recovered_failed:
            return "late_recovered_failed"
        return "window_action_outcome_uncertain"

    # ---- 导航单飞与分类 ----
    def _begin_nav(self) -> bool:
        with self._nav_lock:
            if self.window_nav_inflight:
                return False
            self.window_nav_inflight = True
            return True

    def _end_nav(self) -> None:
        with self._nav_lock:
            self.window_nav_inflight = False

    def _get_calendar(self, post: str, deadline: float):
        rule = self.rule_for(post)
        try:
            nav = self.page.get(CALENDAR_URL, expect="calendar", rule=rule, deadline=deadline)
        except BreakerError as exc:
            return "guard", None, str(getattr(exc, "reason", "breaker"))
        except PageNetworkError as exc:
            return (exc.kind or "network_error"), getattr(exc, "detail", "") or "", ""
        except PageActionError as exc:
            return "action_error", None, f"{exc.action}:{exc.type_name}"
        except Exception as exc:
            return "error", None, type(exc).__name__
        if nav is None:
            return "unrecognized_calendar", None, ""
        sample = nav.sample if isinstance(nav.sample, dict) else None
        kind = nav.kind or (sample.get("kind") if isinstance(sample, dict) else None) or "unrecognized_calendar"
        return kind, sample, nav.detail or ""

    @staticmethod
    def _normalize_kind(kind: str) -> str:
        k = kind or "unrecognized_calendar"
        if k in {"challenge", "site_challenge", "site_captcha", "site_otp"} or k.startswith("site_challenge") or k.startswith("site_captcha"):
            return "challenge"
        if k in {"blocked", "site_blocked", "site_rate_limited", "site_access"} or k.startswith("site_block") or k.startswith("site_rate") or k.startswith("site_access"):
            return "blocked"
        if k in CAPTURE_KINDS:
            return k
        if k in {"wrong_group", "post_missing", "route_unverified", "route_mismatch",
                 "payment_gate", "choose_post", "confirmation", "unverified_confirmation", "access"}:
            return k
        if k in {"network_error", "site_network_error", "site_unavailable", "site_error",
                 "timeout", "post_switch_timeout", "unrecognized_calendar", "loading", "blank",
                 "action_error", "error"} or k.startswith("site_"):
            return "load_error"
        return "load_error"

    @staticmethod
    def _load_error_reason(kind: str) -> str:
        k = kind or "unrecognized_calendar"
        if k in {"network_error", "site_network_error", "timeout", "action_error", "error"}:
            return "network_error"
        if k in {"site_error", "site_unavailable"}:
            return "site_error"
        return "unrecognized_calendar"

    # ---- 常规节奏与暂停冻结 ----
    def _regular_due_from(self, now_mono: float, now_lb: datetime, base_mono: float | None = None) -> float:
        base = now_mono if base_mono is None else base_mono
        due = base + self.poll_interval + self._jitter()
        return self._avoid_warmup(due, now_mono, now_lb)

    def _avoid_warmup(self, due_mono: float, now_mono: float, now_lb: datetime) -> float:
        margin = max(self.poll_jitter, 60.0)
        chosen = due_mono
        for post in self.posts:
            r = self._release_for(post, now_lb)
            if r is None:
                continue
            warm_at = r.at - self.warmup
            delta = (warm_at - now_lb).total_seconds()
            if delta <= 0:
                continue
            warm_mono = now_mono + delta
            if warm_mono - margin <= chosen < warm_mono:
                chosen = warm_mono
        return chosen

    def schedule_regular_after_refresh(self, now_mono: float | None = None,
                                       now_lb: datetime | None = None) -> float:
        now_mono = self._mono() if now_mono is None else now_mono
        now_lb = now_lb or self._clock_lb()
        self.next_regular_due_mono = self._regular_due_from(now_mono, now_lb)
        return self.next_regular_due_mono

    def _regular_due(self, now_mono: float) -> bool:
        return self.next_regular_due_mono is not None and now_mono >= self.next_regular_due_mono

    def mark_watch_start(self, sample, *, now_lb: datetime | None = None,
                         now_mono: float | None = None) -> str:
        now_lb = now_lb or self._clock_lb()
        now_mono = self._mono() if now_mono is None else now_mono
        obs = self._observe(sample, "watch_start")
        self._note_post(sample)
        if obs in {"state_write_failed", "route_mismatch"}:
            return obs
        kind = sample.get("kind") if isinstance(sample, dict) else None
        if kind in CAPTURE_KINDS or self.next_regular_due_mono is None:
            self.schedule_regular_after_refresh(now_mono, now_lb)
        return obs

    def reanchor_after_window(self, r: Release, now_mono: float | None = None,
                              now_lb: datetime | None = None) -> None:
        now_mono = self._mono() if now_mono is None else now_mono
        now_lb = now_lb or self._clock_lb()
        delta = max(0.0, (now_lb - r.end).total_seconds())
        end_mono = now_mono - delta
        self.next_regular_due_mono = self._regular_due_from(now_mono, now_lb, base_mono=end_mono)
        self.fast_read = False

    def _reanchor_after_wall_end(self, end_dt: datetime, now_lb: datetime, now_mono: float) -> None:
        delta = max(0.0, (now_lb - end_dt).total_seconds())
        end_mono = now_mono - delta
        self.next_regular_due_mono = self._regular_due_from(now_mono, now_lb, base_mono=end_mono)

    def mark_pause_enter(self, now_mono: float | None = None, wall=None) -> None:
        self.pause_started_mono = self._mono() if now_mono is None else now_mono
        self.pause_started_wall = _parse_wall(wall) if wall is not None else self._clock_lb()
        self.fast_read = False

    def resume_freeze(self, now_mono: float | None = None, now_lb: datetime | None = None, *,
                      handled_window: bool = False, release: Release | None = None) -> None:
        now_mono = self._mono() if now_mono is None else now_mono
        now_lb = now_lb or self._clock_lb()
        if handled_window:
            if release is not None and now_lb >= release.end:
                self.reanchor_after_window(release, now_mono, now_lb)
            else:
                self.next_regular_due_mono = None
        else:
            if self.pause_started_mono is not None:
                paused = max(0.0, now_mono - self.pause_started_mono)
                if self.next_regular_due_mono is not None:
                    self.next_regular_due_mono += paused
                else:
                    self.next_regular_due_mono = self._regular_due_from(now_mono, now_lb)
        self.pause_started_mono = None
        self.pause_started_wall = None

    def set_resume(self, source: str, *, pause_started_wall=None, resume_at_wall=None) -> None:
        self.resume_source = source or "fresh_start"
        self.resume_event = self.resume_source != "fresh_start"
        self.in_process_manual = self.resume_source == "in_process_manual"
        self.in_process_paused = self.resume_source == "in_process_paused"
        self._resume_pause_started_wall = _parse_wall(pause_started_wall)
        self._resume_at_wall = _parse_wall(resume_at_wall)

    def clear_resume(self) -> None:
        self.resume_source = "fresh_start"
        self.resume_event = False
        self.in_process_manual = False
        self.in_process_paused = False
        self._resume_pause_started_wall = None
        self._resume_at_wall = None

    # ---- 领馆切换计划 ----
    def run_select_post(self, post: str, release: Release, *, now_lb: datetime | None = None,
                        now_mono: float | None = None) -> ExecResult:
        now_lb = now_lb or self._clock_lb()
        now_mono = self._mono() if now_mono is None else now_mono
        if self.active_release(now_lb) is not None:
            return self._pause("window_nav_budget_violation", action="select_post",
                               post=post, detail="active_window")
        return self._select_post_now(post, release, now_mono, now_lb)

    def _switch_plan(self, r: Release, now_lb: datetime, now_mono: float):
        earliest = (self.last_switch_mono + self.poll_interval) if self.last_switch_mono is not None else None
        if earliest is None or now_mono >= earliest:
            return "now", earliest
        warm_at = r.at - self.warmup
        earliest_wall = now_lb + timedelta(seconds=(earliest - now_mono))
        if earliest_wall > warm_at + timedelta(milliseconds=1):
            return "blocked", earliest
        return "deferred", earliest

    def _select_post_now(self, post: str, r: Release, now_mono: float, now_lb: datetime) -> ExecResult:
        iso = self._iso(r)
        if not self._fsync_mutate_switch(now_mono, now_lb, post, iso):
            return self._pause("release_state_io_error", action="select_post", post=post, release_at=iso)
        self.last_switch_mono = now_mono
        rule = self.rule_for(post)
        try:
            handle = self.page.begin_action("select_post", rule, reloading=True)
        except BreakerError as exc:
            res = self._guard_pause_from_reason(getattr(exc, "reason", "breaker"),
                                                action="select_post", post=post, release_at=iso)
            self._emit_window("select_post", res.reason or "guard", post, iso, None, now_lb=now_lb)
            return res
        except PageActionError as exc:
            res = self._pause("post_switch_failed", action="select_post", post=post, release_at=iso,
                              detail=f"{exc.action}:{exc.type_name}")
            self._emit_window("select_post", "failed", post, iso, None, extra={"reason": res.reason}, now_lb=now_lb)
            return res
        except PageNetworkError as exc:
            res = self._pause_from_network(exc, "select_post", post, iso)
            self._emit_window("select_post", "failed", post, iso, None, extra={"reason": res.reason}, now_lb=now_lb)
            return res
        except Exception as exc:
            res = self._pause("post_switch_failed", action="select_post", post=post, release_at=iso,
                              detail=type(exc).__name__)
            self._emit_window("select_post", "failed", post, iso, None, extra={"reason": res.reason}, now_lb=now_lb)
            return res
        res_sample = handle.result if isinstance(handle.result, dict) else None
        kind = res_sample.get("kind") if isinstance(res_sample, dict) else None
        if kind == "already_selected":
            self._note_post({"kind": "calendar", "post": post})
            self.screening.reset()
            self._emit_window("select_post", "already_selected", post, iso, None, now_lb=now_lb)
            return ExecResult(status="ok", action="select_post", result="already_selected", post=post,
                              release_at=iso, sample=None)
        if kind != "clicked":
            out = self._classify_select_result(kind, res_sample, post, r, now_lb)
            self._emit_window("select_post", out.result or out.reason, post, iso, None,
                              extra={"reason": out.reason}, now_lb=now_lb)
            return out
        try:
            nav = self.page.wait_after_action(handle, rule, deadline=20.0)
        except BreakerError as exc:
            res = self._guard_pause_from_reason(getattr(exc, "reason", "breaker"),
                                                action="select_post", post=post, release_at=iso)
            self._emit_window("select_post", res.reason or "guard", post, iso, None, now_lb=now_lb)
            return res
        except PageNetworkError as exc:
            if exc.kind == "post_switch_timeout":
                res = self._pause("post_switch_failed", action="select_post", post=post, release_at=iso,
                                  detail=exc.detail or "post_switch_timeout")
            else:
                res = self._pause_from_network(exc, "select_post", post, iso)
            self._emit_window("select_post", "failed", post, iso, None,
                              extra={"reason": res.reason}, now_lb=now_lb)
            return res
        except PageActionError as exc:
            res = self._pause("post_switch_failed", action="select_post", post=post, release_at=iso,
                              detail=f"{exc.action}:{exc.type_name}")
            self._emit_window("select_post", "failed", post, iso, None, extra={"reason": res.reason}, now_lb=now_lb)
            return res
        except Exception as exc:
            res = self._pause("post_switch_failed", action="select_post", post=post, release_at=iso,
                              detail=type(exc).__name__)
            self._emit_window("select_post", "failed", post, iso, None, extra={"reason": res.reason}, now_lb=now_lb)
            return res
        nav_kind = nav.kind or ""
        sample = nav.sample if isinstance(nav.sample, dict) else None
        out = self._classify_select_result(nav_kind, sample, post, r, now_lb)
        if out.status == "ok":
            self._note_post(sample)
            obs = self._observe(sample, "select_post")
            if obs == "state_write_failed":
                out = self._pause("state_write_failed", action="select_post", post=post, release_at=iso)
            elif obs == "route_mismatch":
                out = self._pause("route_mismatch", action="select_post", post=post, release_at=iso)
            elif len(self.posts) > 1 and isinstance(sample, dict) and sample.get("post") != post:
                out = self._pause("post_mismatch", action="select_post", post=post, release_at=iso)
            else:
                self.screening.reset()
                out = ExecResult(status="ok", action="select_post", result="switched", post=post,
                                 release_at=iso, sample=sample)
        self._emit_window("select_post", out.result if out.status == "ok" else (out.reason or out.result),
                          post, iso, None, extra={"reason": out.reason} if out.reason else None, now_lb=now_lb)
        return out

    def _fsync_mutate_switch(self, now_mono: float, now_lb: datetime, post: str, iso: str) -> bool:
        try:
            self.store.record_switch(now_mono, self._now_iso(now_lb))
            return True
        except StateError as exc:
            self._emit_window("release_state_io_error", "state_write_failed", post, iso, None,
                              extra={"detail": type(exc).__name__}, now_lb=now_lb)
            self._log("ERROR", "release_state_io_error: record_switch 失败")
            return False

    def _classify_select_result(self, kind, sample, post: str, r: Release, now_lb: datetime) -> ExecResult:
        iso = self._iso(r)
        nk = self._normalize_kind(kind) if kind not in {"already_selected", None} else None
        if kind in CAPTURE_KINDS:
            nk = kind
        if kind == "post_mismatch":
            return self._pause("post_mismatch", action="select_post", post=post, release_at=iso)
        if kind in {"challenge"} or nk == "challenge":
            return self._manual("challenge", action="select_post", post=post, release_at=iso)
        if kind in {"wrong_group", "post_missing", "route_unverified", "route_mismatch", "payment_gate"}:
            return self._pause(kind, action="select_post", post=post, release_at=iso)
        if kind in {"blocked", "access", "site_blocked", "site_rate_limited", "site_access"} or nk == "blocked":
            reason = "blocked" if nk == "blocked" else "access"
            return self._pause(reason, action="select_post", post=post, release_at=iso)
        if kind == "choose_post":
            return self._pause("post_mismatch", action="select_post", post=post, release_at=iso)
        if kind in {"confirmation", "unverified_confirmation"}:
            return self._pause("unexpected_confirmation", action="select_post", post=post, release_at=iso)
        if nk in CAPTURE_KINDS:
            return ExecResult(status="ok", action="select_post", result="switched", post=post,
                              release_at=iso, sample=sample)
        if kind is None:
            return self._pause("post_switch_failed", action="select_post", post=post, release_at=iso,
                               detail="empty_action_result")
        return self._pause(self._load_error_reason(kind), action="select_post", post=post,
                           release_at=iso, detail=str(kind))

    def _pause_from_network(self, exc: PageNetworkError, action: str, post: str, release_at: str) -> ExecResult:
        kind = exc.kind or "network_error"
        if kind in {"blocked", "site_blocked", "site_rate_limited", "access"}:
            return self._pause("blocked" if kind != "access" else "access",
                               action=action, post=post, release_at=release_at, detail=exc.detail)
        return self._pause(self._load_error_reason(kind), action=action, post=post,
                           release_at=release_at, detail=exc.detail or kind)

    def _switch_with_interval(self, post: str, r: Release, now_lb: datetime, now_mono: float,
                              *, action_name: str = "ready_check") -> ExecResult:
        if len(self.posts) <= 1:
            return ExecResult(status="ok", action=action_name, result="no_switch", post=post,
                              release_at=self._iso(r))
        plan, earliest = self._switch_plan(r, now_lb, now_mono)
        iso = self._iso(r)
        if plan == "blocked":
            self._emit_window("select_post", "post_switch_interval_blocked", post, iso, None,
                              now_lb=now_lb)
            return self._pause("post_switch_interval_blocked", action=action_name, post=post, release_at=iso)
        if plan == "deferred":
            self._log("INFO", "switch_deferred_for_interval")
            self._emit_window("select_post", "switch_deferred_for_interval", post, iso, None,
                              extra={"earliest_switch_mono": earliest}, now_lb=now_lb)
            return ExecResult(status="deferred", action=action_name, result="switch_deferred_for_interval",
                              post=post, release_at=iso, detail=str(earliest))
        if not self._begin_nav():
            return ExecResult(status="wait", action=action_name, result="inflight", post=post, release_at=iso)
        try:
            return self._select_post_now(post, r, now_mono, now_lb)
        finally:
            self._end_nav()

    # ---- 窗口导航前置保护 ----
    def _window_nav_guard(self, kind: str, win: WindowState, post: str, r: Release,
                          now_lb: datetime, *, allow_with_release_ok: bool = False) -> ExecResult | None:
        iso = self._iso(r)
        if not (r.at <= now_lb < r.end):
            return self._pause("window_nav_budget_violation", action=kind, post=post, release_at=iso,
                               detail="outside_window")
        active = self.active_release(now_lb)
        if active is None or active[0] != post or active[1].at != r.at:
            return self._pause("window_nav_budget_violation", action=kind, post=post, release_at=iso,
                               detail="not_target")
        if win.failed:
            return self._pause(self._failed_reason(win), action=kind, post=post, release_at=iso)
        if kind == "release_refresh":
            if win.release_attempted or win.extra_used or win.window_ok:
                return self._pause("window_nav_budget_violation", action=kind, post=post,
                                   release_at=iso, detail="refresh_already_used")
        elif kind == "release_retry":
            if win.extra_used or win.window_ok or not (win.release_attempted and win.release_no_data):
                return self._pause("window_nav_budget_violation", action=kind, post=post,
                                   release_at=iso, detail="retry_not_allowed")
        elif kind == "late_recovered":
            if win.extra_used:
                return self._pause("window_nav_budget_violation", action=kind, post=post,
                                   release_at=iso, detail="extra_used")
            if win.window_ok and not (allow_with_release_ok and win.release_ok and self.in_process_manual):
                return self._pause("window_nav_budget_violation", action=kind, post=post,
                                   release_at=iso, detail="window_already_ok")
        return None

    def _resolve_window_args(self, post, release, now_lb: datetime, now_mono: float | None):
        now_lb = now_lb or self._clock_lb()
        now_mono = self._mono() if now_mono is None else now_mono
        if release is None:
            active = self.active_release(now_lb)
            if active is None:
                return post or "", None, now_lb, now_mono
            if post is None:
                post = active[0]
            if post == active[0]:
                return post, active[1], now_lb, now_mono
            return post, None, now_lb, now_mono
        if not post:
            post = release.post
        return post, release, now_lb, now_mono

    # ---- due_action ----
    def due_action(self, now_lb: datetime | None = None, now_mono: float | None = None, *,
                   pending_intent: bool = False, night: dict | None = None) -> SchedulerAction:
        now_lb = now_lb or self._clock_lb()
        now_mono = self._mono() if now_mono is None else now_mono
        if pending_intent:
            return SchedulerAction("wait", reason="pending_intent")
        target = self.approaching(now_lb)
        if target is not None:
            post, r = target
            iso = self._iso(r)
            win = self.store.get_or_create(post, iso)
            if r.at <= now_lb < r.end:
                return self._window_action(win, post, r, now_lb, now_mono)
            if win.failed:
                return SchedulerAction("pause", post=post, release_at=iso,
                                       reason=self._failed_reason(win), release=r)
            ready_at = r.at - self.ready_lead
            if now_lb >= ready_at and not win.ready_checked:
                return SchedulerAction("ready_check", post=post, release_at=iso, release=r)
            warm_at = r.at - self.warmup
            if now_lb < warm_at and win.ready_checked and len(self.posts) > 1:
                if self.page_post is not None and self.page_post != post:
                    plan, earliest = self._switch_plan(r, now_lb, now_mono)
                    if plan == "now":
                        return SchedulerAction("select_post", post=post, release_at=iso,
                                               reason="switch_due", release=r)
                    if plan == "blocked":
                        return SchedulerAction("pause", post=post, release_at=iso,
                                               reason="post_switch_interval_blocked", release=r)
            if now_lb >= warm_at:
                if win.warmup_attempted:
                    return SchedulerAction("wait", post=post, release_at=iso,
                                           reason="await_release", release=r)
                return SchedulerAction("warmup_refresh", post=post, release_at=iso, release=r)
            if self.is_night(now_lb, self._clock_ub(), night):
                return SchedulerAction("wait", post=post, release_at=iso, reason="night", release=r)
            if self.cfg.pacing.only_in_release_window:
                return SchedulerAction("wait", post=post, release_at=iso,
                                       reason="only_in_release_window", release=r)
            if self._regular_due(now_mono):
                return SchedulerAction("regular_refresh", post=post, release_at=iso,
                                       reason="regular_due", release=r)
            return SchedulerAction("wait", post=post, release_at=iso, reason="not_due", release=r)
        if self.is_night(now_lb, self._clock_ub(), night):
            return SchedulerAction("wait", reason="night")
        if self.cfg.pacing.only_in_release_window:
            return SchedulerAction("wait", reason="only_in_release_window")
        if self._regular_due(now_mono):
            post = self.posts[self.rotation_index % len(self.posts)]
            r = self._release_for(post, now_lb)
            return SchedulerAction("regular_refresh", post=post,
                                   release_at=self._iso(r) if r is not None else "",
                                   reason="regular_due", release=r)
        return SchedulerAction("wait", reason="not_due")

    def _window_action(self, win: WindowState, post: str, r: Release,
                       now_lb: datetime, now_mono: float) -> SchedulerAction:
        iso = self._iso(r)
        if win.failed:
            return SchedulerAction("pause", post=post, release_at=iso,
                                   reason=self._failed_reason(win), release=r)
        if win.extra_used and not (win.release_retry_ok or win.late_recovered_ok):
            return SchedulerAction("pause", post=post, release_at=iso,
                                   reason="window_action_outcome_uncertain", release=r)
        if win.window_ok:
            if win.release_ok and not win.extra_used and self.resume_source == "in_process_manual":
                return SchedulerAction("late_recovered", post=post, release_at=iso,
                                       reason="in_process_manual", release=r)
            return SchedulerAction("fast_read", post=post, release_at=iso, release=r)
        if win.release_attempted and win.release_no_data and not win.extra_used:
            if self._remaining(r, now_lb) < RELEASE_RETRY_MIN_REMAINING_SECONDS:
                if not self._fsync_failed(win, "release_refresh", post, iso):
                    return SchedulerAction("pause", post=post, release_at=iso,
                                           reason="release_state_io_error", release=r)
                self._emit_window("release_refresh", "failed", post, iso, win,
                                  extra={"reason": "release_refresh_failed", "detail": "no_time_for_retry"},
                                  now_lb=now_lb)
                return SchedulerAction("pause", post=post, release_at=iso,
                                       reason="release_refresh_failed", release=r)
            return SchedulerAction("release_retry", post=post, release_at=iso, release=r)
        if win.release_attempted:
            return SchedulerAction("pause", post=post, release_at=iso,
                                   reason="window_action_outcome_uncertain", release=r)
        if self.resume_event and self.resume_source != "fresh_start":
            return SchedulerAction("late_recovered", post=post, release_at=iso,
                                   reason=self.resume_source, release=r)
        return SchedulerAction("release_refresh", post=post, release_at=iso, release=r)

    # ---- 常规刷新 ----
    def run_regular_refresh(self, post: str | None = None, *, now_lb: datetime | None = None,
                            now_mono: float | None = None) -> ExecResult:
        now_lb = now_lb or self._clock_lb()
        now_mono = self._mono() if now_mono is None else now_mono
        active = self.active_release(now_lb)
        if active is not None:
            return self._pause("window_nav_budget_violation", action="regular_refresh",
                               post=post or active[0], release_at=self._iso(active[1]),
                               detail="active_window")
        if not post:
            post = self.posts[self.rotation_index % len(self.posts)]
        guard_res = self._guard_check("regular_refresh", post)
        if guard_res is not None:
            return guard_res
        if not self._begin_nav():
            return ExecResult(status="wait", action="regular_refresh", reason="inflight", post=post)
        try:
            self.next_regular_due_mono = None
            self._emit_simple("regular_refresh", "started", post=post, now_lb=now_lb)
            kind, sample, detail = self._get_calendar(post, 20.0)
            if kind == "guard":
                res = self._guard_pause_from_reason(detail, action="regular_refresh", post=post)
                self._emit_simple("regular_refresh", res.reason, post=post, now_lb=now_lb)
                return res
            obs = self._observe(sample, "regular_refresh")
            self._note_post(sample)
            if obs == "state_write_failed":
                res = self._pause("state_write_failed", action="regular_refresh", post=post)
                self._emit_simple("regular_refresh", "state_write_failed", post=post, now_lb=now_lb)
                return res
            if obs == "route_mismatch":
                res = self._pause("route_mismatch", action="regular_refresh", post=post)
                self._emit_simple("regular_refresh", "route_mismatch", post=post, now_lb=now_lb)
                return res
            nk = self._normalize_kind(kind)
            if nk in CAPTURE_KINDS:
                observed = sample.get("post") if isinstance(sample, dict) else None
                if isinstance(observed, str) and observed in self.posts:
                    self.rotation_index = (self.posts.index(observed) + 1) % len(self.posts)
                elif post in self.posts:
                    self.rotation_index = (self.posts.index(post) + 1) % len(self.posts)
                self.screening.reset()
                self.schedule_regular_after_refresh(now_mono, now_lb)
                res = ExecResult(status="ok", action="regular_refresh", result="ok",
                                 sample=sample, post=post)
                self._emit_simple("regular_refresh", "ok", post=post, now_lb=now_lb)
                return res
            if nk == "choose_post":
                if callable(getattr(self.page, "begin_action", None)):
                    try:
                        rule = self.rule_for(post)
                        handle = self.page.begin_action("select_post", rule, reloading=False)
                        hres = getattr(handle, "result", None)
                        hkind = hres.get("kind") if isinstance(hres, dict) else None
                        if hkind in {"clicked", "already_selected"}:
                            sel_deadline = self._mono() + 15.0
                            while True:
                                cur = self.page.inspect_calendar("inspect", rule)
                                if isinstance(cur, dict):
                                    ck = cur.get("kind")
                                    if ck not in {"loading", "choose_post", None}:
                                        sample = cur
                                        nk = self._normalize_kind(str(ck))
                                        break
                                if self._mono() >= sel_deadline:
                                    break
                                self._sleep(0.5)
                    except BreakerError as exc:
                        res = self._pause_from_breaker(exc, action="regular_refresh", post=post)
                        self._emit_simple("regular_refresh", res.reason or "guard", post=post, now_lb=now_lb)
                        return res
                    except Exception:
                        pass
                if nk in CAPTURE_KINDS:
                    obs = self._observe(sample, "regular_refresh")
                    self._note_post(sample)
                    if obs in {"state_write_failed", "route_mismatch"}:
                        res = self._pause(obs, action="regular_refresh", post=post)
                        self._emit_simple("regular_refresh", obs, post=post, now_lb=now_lb)
                        return res
                    observed = sample.get("post") if isinstance(sample, dict) else None
                    if isinstance(observed, str) and observed in self.posts:
                        self.rotation_index = (self.posts.index(observed) + 1) % len(self.posts)
                    elif post in self.posts:
                        self.rotation_index = (self.posts.index(post) + 1) % len(self.posts)
                    self.screening.reset()
                    self.schedule_regular_after_refresh(now_mono, now_lb)
                    res = ExecResult(status="ok", action="regular_refresh", result="ok",
                                     sample=sample, post=post)
                    self._emit_simple("regular_refresh", "ok", post=post, now_lb=now_lb)
                    return res
                selected = sample.get("post") if isinstance(sample, dict) else None
                if isinstance(selected, str) and selected in self.posts:
                    self.rotation_index = (self.posts.index(selected) + 1) % len(self.posts)
                elif post in self.posts:
                    self.rotation_index = (self.posts.index(post) + 1) % len(self.posts)
                self.screening.reset()
                self.schedule_regular_after_refresh(now_mono, now_lb)
                res = ExecResult(status="ok", action="regular_refresh", result="choose_post",
                                 sample=sample, post=post)
                self._emit_simple("regular_refresh", "choose_post", post=post, now_lb=now_lb)
                return res
            if nk == "challenge":
                res = self._manual("challenge", action="regular_refresh", post=post, detail=detail)
            elif nk == "access":
                gr = self._classify_current()
                if gr.state == "challenge":
                    res = self._manual("challenge", action="regular_refresh", post=post, detail=gr.detail)
                elif gr.state in {"blocked", "network_error", "site_error"}:
                    res = self._pause(gr.state, action="regular_refresh", post=post, detail=gr.detail)
                elif gr.state == "ready" and gr.page_kind in {"sign_in", "signed_out"}:
                    res = ExecResult(status="login", action="regular_refresh", result="login_required",
                                     detail=gr.detail, post=post)
                else:
                    res = self._pause("access", action="regular_refresh", post=post, detail=detail)
            elif nk == "blocked":
                res = self._pause("blocked", action="regular_refresh", post=post, detail=detail)
            elif nk in {"wrong_group", "post_missing", "route_unverified", "route_mismatch", "payment_gate"}:
                res = self._pause(nk, action="regular_refresh", post=post, detail=detail)
            elif nk == "choose_post":
                res = self._pause("post_mismatch", action="regular_refresh", post=post, detail=detail)
            elif nk in {"confirmation", "unverified_confirmation"}:
                res = self._pause("unexpected_confirmation", action="regular_refresh", post=post, detail=detail)
            else:
                reason = self._load_error_reason(kind)
                res = self._pause(reason, action="regular_refresh", post=post, detail=detail or kind)
            self._emit_simple("regular_refresh", res.reason or res.result, post=post,
                              extra={"reason": res.reason}, now_lb=now_lb)
            return res
        finally:
            self._end_nav()

    # ---- 就绪检查 ----
    def run_ready_check(self, post: str | None = None, release: Release | None = None, *,
                        now_lb: datetime | None = None, now_mono: float | None = None,
                        pending_intent: bool = False) -> ExecResult:
        now_lb = now_lb or self._clock_lb()
        now_mono = self._mono() if now_mono is None else now_mono
        if post is None or release is None:
            target = self.approaching(now_lb)
            if target is None:
                if post is None:
                    return ExecResult(status="wait", action="ready_check", reason="not_approaching")
            else:
                post, release = target
        if release is None:
            r = self._release_for(post, now_lb)
            if r is None:
                return ExecResult(status="wait", action="ready_check", reason="no_release", post=post)
            release = r
        r = release
        iso = self._iso(r)
        if pending_intent:
            return ExecResult(status="wait", action="ready_check", reason="pending_intent",
                              post=post, release_at=iso)
        phase_ready = (r.at - self.ready_lead) <= now_lb < r.at
        phase_active = r.at <= now_lb < r.end
        if not (phase_ready or phase_active):
            return ExecResult(status="wait", action="ready_check", reason="not_ready_phase",
                              post=post, release_at=iso)
        win = self.store.get_or_create(post, iso)
        if win.failed:
            return self._pause(self._failed_reason(win), action="ready_check", post=post, release_at=iso)
        if win.ready_checked and not phase_active:
            return ExecResult(status="ok", action="ready_check", result="already_checked",
                              post=post, release_at=iso)
        if not win.ready_checked:
            if not self._fsync_attempt(win, "ready_checked", post, iso):
                return self._pause("release_state_io_error", action="ready_check", post=post, release_at=iso)
        guard_res = self._guard_check("ready_check", post, iso)
        if guard_res is not None:
            return guard_res
        rule = self.rule_for(post)
        try:
            sample = self.page.inspect_calendar("inspect", rule)
        except Exception:
            sample = None
        obs = self._observe(sample, "ready_check")
        self._note_post(sample)
        if obs == "state_write_failed":
            return self._pause("state_write_failed", action="ready_check", post=post, release_at=iso)
        if obs == "route_mismatch":
            return self._pause("route_mismatch", action="ready_check", post=post, release_at=iso)
        kind = sample.get("kind") if isinstance(sample, dict) else None
        multid = len(self.posts) > 1
        if kind in {"route_mismatch"}:
            return self._pause("route_mismatch", action="ready_check", post=post, release_at=iso)
        if kind in {"wrong_group", "post_missing", "route_unverified", "payment_gate"}:
            return self._pause(kind, action="ready_check", post=post, release_at=iso)
        if kind in {"challenge"}:
            return self._manual("challenge", action="ready_check", post=post, release_at=iso,
                                detail=self.countdown_text(post, r, now_lb))
        if kind == "access" or kind is None:
            gr = self._classify_current()
            if gr.state == "challenge":
                return self._manual("challenge", action="ready_check", post=post, release_at=iso,
                                    detail=self.countdown_text(post, r, now_lb))
            if gr.state in {"blocked", "network_error", "site_error"}:
                return self._pause(gr.state, action="ready_check", post=post, release_at=iso,
                                   detail=gr.detail)
            if gr.state == "ready" and gr.page_kind in {"sign_in", "signed_out"}:
                if phase_active:
                    return ExecResult(status="ok", action="ready_check", result="ready_not_ready",
                                      detail="login_in_window", post=post, release_at=iso)
                return ExecResult(status="login", action="ready_check", result="login_required",
                                  detail=gr.detail, post=post, release_at=iso)
            sample = None
            kind = "other"
        # 窗口内：只读，不切换/不导航
        if phase_active:
            if kind in CAPTURE_KINDS:
                if multid and sample.get("post") != post:
                    return self._pause("post_mismatch", action="ready_check", post=post, release_at=iso)
                return ExecResult(status="ok", action="ready_check", result="ready",
                                  sample=sample, post=post, release_at=iso)
            if kind == "choose_post":
                if multid and sample.get("post") != post:
                    return self._pause("post_mismatch", action="ready_check", post=post, release_at=iso)
                return ExecResult(status="ok", action="ready_check", result="ready_not_ready",
                                  sample=sample, post=post, release_at=iso)
            if kind == "confirmation":
                return ExecResult(status="ok", action="ready_check", result="ready",
                                  sample=sample, post=post, release_at=iso)
            return ExecResult(status="ok", action="ready_check", result="ready_not_ready",
                              post=post, release_at=iso)
        # 窗口外：必要时切领馆或回日历
        needs_switch = False
        if kind in CAPTURE_KINDS:
            if multid and sample.get("post") != post:
                needs_switch = True
        elif kind == "choose_post":
            if multid:
                needs_switch = True
        elif kind == "confirmation":
            return ExecResult(status="ok", action="ready_check", result="ready",
                              sample=sample, post=post, release_at=iso)
        else:
            opened = self._open_calendar_once(post, r, now_lb, now_mono, action_name="ready_check")
            if opened is None:
                return ExecResult(status="wait", action="ready_check", reason="inflight",
                                  post=post, release_at=iso)
            if opened.status != "ok":
                return opened
            if opened.result == "needs_switch":
                needs_switch = True
                sample = opened.sample
            elif opened.result == "ready":
                return ExecResult(status="ok", action="ready_check", result="ready",
                                  sample=opened.sample, post=post, release_at=iso)
            else:
                return ExecResult(status="ok", action="ready_check", result=opened.result,
                                  sample=opened.sample, post=post, release_at=iso)
        if needs_switch:
            sw = self._switch_with_interval(post, r, now_lb, now_mono, action_name="ready_check")
            if sw.status == "deferred":
                return ExecResult(status="ok", action="ready_check", result="switch_deferred_for_interval",
                                  detail=sw.detail, post=post, release_at=iso)
            if sw.status == "wait":
                return sw
            if sw.status == "pause" or sw.status == "manual":
                return sw
            return ExecResult(status="ok", action="ready_check", result="ready",
                              sample=sw.sample, post=post, release_at=iso, detail="switched")
        return ExecResult(status="ok", action="ready_check", result="ready",
                          sample=sample, post=post, release_at=iso)

    def _open_calendar_once(self, post: str, r: Release, now_lb: datetime, now_mono: float, *,
                            action_name: str = "ready_check") -> ExecResult | None:
        if self.active_release(now_lb) is not None:
            return None
        if not self._begin_nav():
            return None
        iso = self._iso(r)
        try:
            kind, sample, detail = self._get_calendar(post, 20.0)
        finally:
            self._end_nav()
        if kind == "guard":
            return self._guard_pause_from_reason(detail, action=action_name, post=post, release_at=iso)
        obs = self._observe(sample, action_name)
        self._note_post(sample)
        if obs == "state_write_failed":
            return self._pause("state_write_failed", action=action_name, post=post, release_at=iso)
        if obs == "route_mismatch":
            return self._pause("route_mismatch", action=action_name, post=post, release_at=iso)
        nk = self._normalize_kind(kind)
        multid = len(self.posts) > 1
        if nk in CAPTURE_KINDS:
            if multid and isinstance(sample, dict) and sample.get("post") != post:
                return ExecResult(status="ok", action=action_name, result="needs_switch",
                                  sample=sample, post=post, release_at=iso)
            return ExecResult(status="ok", action=action_name, result="ready",
                              sample=sample, post=post, release_at=iso)
        if nk == "choose_post":
            return ExecResult(status="ok", action=action_name, result="needs_switch",
                              sample=sample, post=post, release_at=iso)
        if nk == "challenge":
            return self._manual("challenge", action=action_name, post=post, release_at=iso,
                                detail=self.countdown_text(post, r, now_lb))
        if nk == "access":
            gr = self._classify_current()
            if gr.state == "challenge":
                return self._manual("challenge", action=action_name, post=post, release_at=iso,
                                    detail=self.countdown_text(post, r, now_lb))
            if gr.state in {"blocked", "network_error", "site_error"}:
                return self._pause(gr.state, action=action_name, post=post, release_at=iso, detail=gr.detail)
            if gr.state == "ready" and gr.page_kind in {"sign_in", "signed_out"}:
                return ExecResult(status="login", action=action_name, result="login_required",
                                  detail=gr.detail, post=post, release_at=iso)
            return self._pause("access", action=action_name, post=post, release_at=iso, detail=detail)
        if nk == "blocked":
            return self._pause("blocked", action=action_name, post=post, release_at=iso, detail=detail)
        if nk in {"wrong_group", "post_missing", "route_unverified", "route_mismatch", "payment_gate"}:
            return self._pause(nk, action=action_name, post=post, release_at=iso, detail=detail)
        if nk == "confirmation":
            return ExecResult(status="ok", action=action_name, result="confirmation",
                              sample=sample, post=post, release_at=iso)
        if nk == "unverified_confirmation":
            return self._pause("unexpected_confirmation", action=action_name, post=post, release_at=iso)
        return self._pause(self._load_error_reason(kind), action=action_name, post=post,
                           release_at=iso, detail=detail or kind)

    # ---- 预热刷新 ----
    def run_warmup_refresh(self, post: str | None = None, release: Release | None = None, *,
                           now_lb: datetime | None = None, now_mono: float | None = None,
                           pending_intent: bool = False) -> ExecResult:
        now_lb = now_lb or self._clock_lb()
        now_mono = self._mono() if now_mono is None else now_mono
        if pending_intent:
            return ExecResult(status="wait", action="warmup_refresh", reason="pending_intent",
                              post=post or "", release_at=self._iso(release) if release else "")
        if post is None or release is None:
            target = self.approaching(now_lb)
            if target is None:
                return ExecResult(status="wait", action="warmup_refresh", reason="not_approaching")
            if post is None:
                post, release = target
            else:
                release = target[1] if target[0] == post else None
                if release is None:
                    return ExecResult(status="wait", action="warmup_refresh", reason="not_approaching", post=post)
        r = release
        iso = self._iso(r)
        warm_at = r.at - self.warmup
        if not (warm_at <= now_lb < r.at):
            if now_lb >= r.at:
                return self._pause("window_nav_budget_violation", action="warmup_refresh",
                                   post=post, release_at=iso, detail="window_active_or_past")
            return ExecResult(status="wait", action="warmup_refresh", reason="not_warmup_time",
                              post=post, release_at=iso)
        win = self.store.get_or_create(post, iso)
        if win.warmup_attempted:
            return ExecResult(status="wait", action="warmup_refresh", reason="warmup_attempted",
                              post=post, release_at=iso)
        if win.failed:
            return self._pause(self._failed_reason(win), action="warmup_refresh", post=post, release_at=iso)
        guard_res = self._guard_check("warmup_refresh", post, iso)
        if guard_res is not None:
            return guard_res
        if not self._begin_nav():
            return ExecResult(status="wait", action="warmup_refresh", reason="inflight",
                              post=post, release_at=iso)
        try:
            if not self._fsync_attempt(win, "warmup_attempted", post, iso):
                return self._pause("release_state_io_error", action="warmup_refresh",
                                   post=post, release_at=iso)
            self._emit_window("warmup_refresh", "started", post, iso, win, now_lb=now_lb)
            multid = len(self.posts) > 1
            use_select = multid and self.page_post != post
            if use_select:
                plan, earliest = self._switch_plan(r, now_lb, now_mono)
                if plan == "blocked":
                    if not self._fsync_failed(win, "warmup", post, iso):
                        return self._pause("release_state_io_error", action="warmup_refresh",
                                           post=post, release_at=iso)
                    self._emit_window("warmup_refresh", "failed", post, iso, win,
                                      extra={"reason": "post_switch_interval_blocked"}, now_lb=now_lb)
                    return self._pause("post_switch_interval_blocked", action="warmup_refresh",
                                       post=post, release_at=iso)
                sw = self._select_post_now(post, r, now_mono, now_lb)
                if sw.status == "ok" and sw.result in {"switched", "already_selected"}:
                    if not self._fsync_mutate(win, post, iso, warmup_result="ok"):
                        return self._pause("release_state_io_error", action="warmup_refresh",
                                           post=post, release_at=iso)
                    self.screening.reset()
                    self._emit_window("warmup_refresh", "ok", post, iso, win, now_lb=now_lb)
                    return ExecResult(status="ok", action="warmup_refresh", result="ok",
                                      sample=sw.sample, post=post, release_at=iso)
                return self._warmup_handle_failed(sw, win, post, iso, now_lb)
            kind, sample, detail = self._get_calendar(post, 20.0)
            if kind == "guard":
                res = self._guard_pause_from_reason(detail, action="warmup_refresh", post=post, release_at=iso)
                self._fsync_failed(win, "warmup", post, iso)
                self._emit_window("warmup_refresh", "failed", post, iso, win,
                                  extra={"reason": res.reason}, now_lb=now_lb)
                return res
            obs = self._observe(sample, "warmup_refresh")
            self._note_post(sample)
            nk = self._normalize_kind(kind)
            if nk == "challenge":
                res = self._manual("challenge", action="warmup_refresh", post=post, release_at=iso,
                                   detail=detail)
                self._emit_window("warmup_refresh", "manual", post, iso, win,
                                  extra={"reason": "challenge"}, now_lb=now_lb)
                return res
            if nk in CAPTURE_KINDS:
                if obs == "state_write_failed":
                    self._fsync_failed(win, "warmup", post, iso)
                    self._emit_window("warmup_refresh", "failed", post, iso, win,
                                      extra={"reason": "state_write_failed"}, now_lb=now_lb)
                    return self._pause("state_write_failed", action="warmup_refresh", post=post, release_at=iso)
                if obs == "route_mismatch":
                    self._fsync_failed(win, "warmup", post, iso)
                    self._emit_window("warmup_refresh", "failed", post, iso, win,
                                      extra={"reason": "route_mismatch"}, now_lb=now_lb)
                    return self._pause("route_mismatch", action="warmup_refresh", post=post, release_at=iso)
                if multid and isinstance(sample, dict) and sample.get("post") != post:
                    self._fsync_failed(win, "warmup", post, iso)
                    self._emit_window("warmup_refresh", "failed", post, iso, win,
                                      extra={"reason": "post_mismatch"}, now_lb=now_lb)
                    return self._pause("post_mismatch", action="warmup_refresh", post=post, release_at=iso)
                if not self._fsync_mutate(win, post, iso, warmup_result="ok"):
                    return self._pause("release_state_io_error", action="warmup_refresh",
                                       post=post, release_at=iso)
                self.screening.reset()
                self._emit_window("warmup_refresh", "ok", post, iso, win, now_lb=now_lb)
                return ExecResult(status="ok", action="warmup_refresh", result="ok",
                                  sample=sample, post=post, release_at=iso)
            self._fsync_failed(win, "warmup", post, iso)
            if nk in {"wrong_group", "post_missing", "route_unverified", "route_mismatch", "payment_gate"}:
                reason = nk
            elif nk == "choose_post":
                reason = "post_mismatch"
            elif nk in {"confirmation", "unverified_confirmation"}:
                reason = "unexpected_confirmation"
            elif nk == "blocked":
                reason = "blocked"
            elif nk == "access":
                reason = "access"
            else:
                reason = self._load_error_reason(kind)
            self._emit_window("warmup_refresh", "failed", post, iso, win,
                              extra={"reason": reason, "detail": detail}, now_lb=now_lb)
            return self._pause(reason, action="warmup_refresh", post=post, release_at=iso, detail=detail)
        finally:
            self._end_nav()

    def _warmup_handle_failed(self, res: ExecResult, win: WindowState, post: str, iso: str,
                              now_lb: datetime) -> ExecResult:
        if res.status == "manual":
            self._emit_window("warmup_refresh", "manual", post, iso, win,
                              extra={"reason": res.reason}, now_lb=now_lb)
            return res
        self._fsync_failed(win, "warmup", post, iso)
        if res.status == "pause":
            reason = res.reason
            detail = res.detail
            level = res.level
            policy = res.policy
        else:
            reason = "warmup_refresh_failed"
            detail = res.result or res.reason
            level = "strong"
            policy = "EXIT_ONLY"
        self._emit_window("warmup_refresh", "failed", post, iso, win,
                          extra={"reason": reason, "detail": detail}, now_lb=now_lb)
        return ExecResult(status="pause", action="warmup_refresh", result="pause",
                          reason=reason, detail=detail, level=level, policy=policy,
                          post=post, release_at=iso)

    # ---- 窗口刷新 / 条件补刷 / 人工恢复 ----
    def run_release_refresh(self, post: str | None = None, release: Release | None = None, *,
                            now_lb: datetime | None = None, now_mono: float | None = None,
                            pending_intent: bool = False) -> ExecResult:
        post, r, now_lb, now_mono = self._resolve_window_args(post, release, now_lb, now_mono)
        if r is None:
            return self._pause("window_nav_budget_violation", action="release_refresh",
                               post=post or "", detail="outside_window")
        iso = self._iso(r)
        if pending_intent:
            return ExecResult(status="wait", action="release_refresh", reason="pending_intent",
                              post=post, release_at=iso)
        win = self.store.get_or_create(post, iso)
        bad = self._window_nav_guard("release_refresh", win, post, r, now_lb)
        if bad is not None:
            self._emit_window("release_refresh", bad.reason, post, iso, win, now_lb=now_lb)
            return bad
        guard_res = self._guard_check("release_refresh", post, iso)
        if guard_res is not None:
            return guard_res
        if not self._begin_nav():
            return self._pause("window_nav_budget_violation", action="release_refresh",
                               post=post, release_at=iso, detail="inflight")
        try:
            if not self._fsync_attempt(win, "release_attempted", post, iso):
                return self._pause("release_state_io_error", action="release_refresh",
                                   post=post, release_at=iso)
            self._emit_window("release_refresh", "started", post, iso, win, now_lb=now_lb)
            kind, sample, detail = self._get_calendar(post, RELEASE_RETRY_MAX_DEADLINE_SECONDS)
            if kind == "guard":
                res = self._guard_pause_from_reason(detail, action="release_refresh",
                                                    post=post, release_at=iso)
                self._fsync_failed(win, "release_refresh", post, iso)
                self._emit_window("release_refresh", "failed", post, iso, win,
                                  extra={"reason": res.reason}, now_lb=now_lb)
                return res
            obs = self._observe(sample, "release_refresh")
            self._note_post(sample)
            now_after = self._clock_lb()
            nk = self._normalize_kind(kind)
            if nk == "challenge":
                res = self._manual("challenge", action="release_refresh", post=post,
                                   release_at=iso, detail=detail)
                self._emit_window("release_refresh", "manual", post, iso, win,
                                  extra={"reason": "challenge"}, now_lb=now_lb)
                return res
            if nk in CAPTURE_KINDS:
                if obs == "state_write_failed":
                    self._emit_window("release_refresh", "state_write_failed", post, iso, win, now_lb=now_lb)
                    return self._pause("state_write_failed", action="release_refresh", post=post, release_at=iso)
                if obs == "route_mismatch":
                    if not self._fsync_failed(win, "release_refresh", post, iso):
                        return self._pause("release_state_io_error", action="release_refresh", post=post, release_at=iso)
                    res = self._pause("route_mismatch", action="release_refresh", post=post, release_at=iso)
                    self._emit_window("release_refresh", "failed", post, iso, win,
                                      extra={"reason": "route_mismatch"}, now_lb=now_lb)
                    return res
                if len(self.posts) > 1 and isinstance(sample, dict) and sample.get("post") != post:
                    if not self._fsync_failed(win, "release_refresh", post, iso):
                        return self._pause("release_state_io_error", action="release_refresh", post=post, release_at=iso)
                    res = self._pause("post_mismatch", action="release_refresh", post=post, release_at=iso)
                    self._emit_window("release_refresh", "failed", post, iso, win,
                                      extra={"reason": "post_mismatch"}, now_lb=now_lb)
                    return res
                if has_usable_slots(sample):
                    if not self._fsync_mutate(win, post, iso, release_ok=True):
                        return self._pause("release_state_io_error", action="release_refresh", post=post, release_at=iso)
                    self.screening.reset()
                    if now_after < r.end:
                        res = self._enter_fast_read(post, r, action_name="release_refresh")
                        if res.status == "fast_read":
                            self._emit_window("release_refresh", "ok", post, iso, win, now_lb=now_after)
                        else:
                            self._emit_window("release_refresh", res.reason or "fast_read_blocked",
                                              post, iso, win, extra={"reason": res.reason}, now_lb=now_after)
                        return res
                    self.reanchor_after_window(r, now_mono, now_after)
                    res = ExecResult(status="ok", action="release_refresh", result="ok_expired",
                                     sample=sample, post=post, release_at=iso)
                    self._emit_window("release_refresh", "ok_expired", post, iso, win, now_lb=now_after)
                    return res
                # 无可用数据
                if not self._fsync_mutate(win, post, iso, release_no_data=True):
                    return self._pause("release_state_io_error", action="release_refresh", post=post, release_at=iso)
                if (r.end - now_after).total_seconds() < RELEASE_RETRY_MIN_REMAINING_SECONDS:
                    if not self._fsync_failed(win, "release_refresh", post, iso):
                        return self._pause("release_state_io_error", action="release_refresh", post=post, release_at=iso)
                    self._emit_window("release_refresh", "failed", post, iso, win,
                                      extra={"reason": "release_refresh_failed", "detail": "no_data_no_time"},
                                      now_lb=now_after)
                    return self._pause("release_refresh_failed", action="release_refresh",
                                       post=post, release_at=iso, detail="no_data_no_time")
                res = ExecResult(status="retry_pending", action="release_refresh", result="no_data",
                                 sample=sample, post=post, release_at=iso)
                self._emit_window("release_refresh", "no_data", post, iso, win, now_lb=now_after)
                return res
            if nk in {"blocked", "access"}:
                if not self._fsync_failed(win, "release_refresh", post, iso):
                    return self._pause("release_state_io_error", action="release_refresh", post=post, release_at=iso)
                res = self._pause("release_refresh_failed", action="release_refresh",
                                  post=post, release_at=iso, detail=str(kind))
                self._emit_window("release_refresh", "failed", post, iso, win,
                                  extra={"reason": "release_refresh_failed", "detail": kind}, now_lb=now_lb)
                return res
            if nk == "choose_post":
                if not self._fsync_failed(win, "release_refresh", post, iso):
                    return self._pause("release_state_io_error", action="release_refresh", post=post, release_at=iso)
                res = self._pause("post_mismatch", action="release_refresh", post=post, release_at=iso)
                self._emit_window("release_refresh", "failed", post, iso, win,
                                  extra={"reason": "post_mismatch"}, now_lb=now_lb)
                return res
            if nk in {"wrong_group", "post_missing", "route_unverified", "route_mismatch", "payment_gate"}:
                if not self._fsync_failed(win, "release_refresh", post, iso):
                    return self._pause("release_state_io_error", action="release_refresh", post=post, release_at=iso)
                res = self._pause(nk, action="release_refresh", post=post, release_at=iso, detail=detail)
                self._emit_window("release_refresh", "failed", post, iso, win,
                                  extra={"reason": nk, "detail": detail}, now_lb=now_lb)
                return res
            if nk in {"confirmation", "unverified_confirmation"}:
                if not self._fsync_failed(win, "release_refresh", post, iso):
                    return self._pause("release_state_io_error", action="release_refresh", post=post, release_at=iso)
                res = self._pause("unexpected_confirmation", action="release_refresh", post=post, release_at=iso)
                self._emit_window("release_refresh", "failed", post, iso, win,
                                  extra={"reason": "unexpected_confirmation"}, now_lb=now_lb)
                return res
            # 可重试加载失败等归入无可用数据
            if not self._fsync_mutate(win, post, iso, release_no_data=True):
                return self._pause("release_state_io_error", action="release_refresh", post=post, release_at=iso)
            if (r.end - now_after).total_seconds() < RELEASE_RETRY_MIN_REMAINING_SECONDS:
                if not self._fsync_failed(win, "release_refresh", post, iso):
                    return self._pause("release_state_io_error", action="release_refresh", post=post, release_at=iso)
                self._emit_window("release_refresh", "failed", post, iso, win,
                                  extra={"reason": "release_refresh_failed", "detail": kind or "load_error"},
                                  now_lb=now_after)
                return self._pause("release_refresh_failed", action="release_refresh",
                                   post=post, release_at=iso, detail=detail or str(kind))
            res = ExecResult(status="retry_pending", action="release_refresh", result="no_data",
                             detail=detail or str(kind), post=post, release_at=iso)
            self._emit_window("release_refresh", "no_data", post, iso, win,
                              extra={"detail": detail or str(kind)}, now_lb=now_after)
            return res
        finally:
            self._end_nav()

    def run_release_retry(self, post: str | None = None, release: Release | None = None, *,
                          now_lb: datetime | None = None, now_mono: float | None = None,
                          pending_intent: bool = False) -> ExecResult:
        post, r, now_lb, now_mono = self._resolve_window_args(post, release, now_lb, now_mono)
        if r is None:
            return self._pause("window_nav_budget_violation", action="release_retry",
                               post=post or "", detail="outside_window")
        iso = self._iso(r)
        if pending_intent:
            return ExecResult(status="wait", action="release_retry", reason="pending_intent",
                              post=post, release_at=iso)
        win = self.store.get_or_create(post, iso)
        if win.failed:
            return self._pause(self._failed_reason(win), action="release_retry", post=post, release_at=iso)
        bad = self._window_nav_guard("release_retry", win, post, r, now_lb)
        if bad is not None:
            self._emit_window("release_retry", bad.reason, post, iso, win, now_lb=now_lb)
            return bad
        guard_res = self._guard_check("release_retry", post, iso)
        if guard_res is not None:
            return guard_res
        remaining = self._remaining(r, now_lb)
        if remaining < RELEASE_RETRY_MIN_REMAINING_SECONDS:
            if not self._fsync_failed(win, "release_refresh", post, iso):
                return self._pause("release_state_io_error", action="release_retry", post=post, release_at=iso)
            self._emit_window("release_retry", "failed", post, iso, win,
                              extra={"reason": "release_refresh_failed", "detail": "no_time_for_retry"},
                              now_lb=now_lb)
            return self._pause("release_refresh_failed", action="release_retry",
                               post=post, release_at=iso, detail="no_time_for_retry")
        if not self._begin_nav():
            return self._pause("window_nav_budget_violation", action="release_retry",
                               post=post, release_at=iso, detail="inflight")
        try:
            if not self._fsync_attempt(win, "release_retry_used", post, iso):
                return self._pause("release_state_io_error", action="release_retry",
                                   post=post, release_at=iso)
            self._emit_window("release_retry", "started", post, iso, win, now_lb=now_lb)
            deadline = min(RELEASE_RETRY_MAX_DEADLINE_SECONDS,
                           max(1.0, remaining - 1.0))
            kind, sample, detail = self._get_calendar(post, deadline)
            if kind == "guard":
                res = self._guard_pause_from_reason(detail, action="release_retry",
                                                    post=post, release_at=iso)
                self._fsync_failed(win, "release_retry", post, iso)
                self._emit_window("release_retry", "failed", post, iso, win,
                                  extra={"reason": res.reason}, now_lb=now_lb)
                return res
            obs = self._observe(sample, "release_retry")
            self._note_post(sample)
            now_after = self._clock_lb()
            nk = self._normalize_kind(kind)
            if nk == "challenge":
                res = self._manual("challenge", action="release_retry", post=post,
                                   release_at=iso, detail=detail)
                self._emit_window("release_retry", "manual", post, iso, win,
                                  extra={"reason": "challenge"}, now_lb=now_lb)
                return res
            if nk in CAPTURE_KINDS:
                if obs == "state_write_failed":
                    self._emit_window("release_retry", "state_write_failed", post, iso, win, now_lb=now_lb)
                    return self._pause("state_write_failed", action="release_retry", post=post, release_at=iso)
                if obs == "route_mismatch":
                    if not self._fsync_failed(win, "release_retry", post, iso):
                        return self._pause("release_state_io_error", action="release_retry", post=post, release_at=iso)
                    self._emit_window("release_retry", "failed", post, iso, win,
                                      extra={"reason": "route_mismatch"}, now_lb=now_lb)
                    return self._pause("route_mismatch", action="release_retry", post=post, release_at=iso)
                if len(self.posts) > 1 and isinstance(sample, dict) and sample.get("post") != post:
                    if not self._fsync_failed(win, "release_retry", post, iso):
                        return self._pause("release_state_io_error", action="release_retry", post=post, release_at=iso)
                    self._emit_window("release_retry", "failed", post, iso, win,
                                      extra={"reason": "post_mismatch"}, now_lb=now_lb)
                    return self._pause("post_mismatch", action="release_retry", post=post, release_at=iso)
                if has_usable_slots(sample) and now_after < r.end:
                    if not self._fsync_mutate(win, post, iso, release_retry_ok=True):
                        return self._pause("release_state_io_error", action="release_retry", post=post, release_at=iso)
                    self.screening.reset()
                    res = self._enter_fast_read(post, r, action_name="release_retry")
                    if res.status == "fast_read":
                        self._emit_window("release_retry", "ok", post, iso, win, now_lb=now_after)
                    else:
                        self._emit_window("release_retry", res.reason or "fast_read_blocked",
                                          post, iso, win, extra={"reason": res.reason}, now_lb=now_after)
                    return res
                if not self._fsync_failed(win, "release_retry", post, iso):
                    return self._pause("release_state_io_error", action="release_retry", post=post, release_at=iso)
                self._emit_window("release_retry", "failed", post, iso, win,
                                  extra={"reason": "release_retry_failed"}, now_lb=now_after)
                return self._pause("release_retry_failed", action="release_retry",
                                   post=post, release_at=iso)
            if nk == "choose_post":
                if not self._fsync_failed(win, "release_retry", post, iso):
                    return self._pause("release_state_io_error", action="release_retry", post=post, release_at=iso)
                self._emit_window("release_retry", "failed", post, iso, win,
                                  extra={"reason": "post_mismatch"}, now_lb=now_lb)
                return self._pause("post_mismatch", action="release_retry", post=post, release_at=iso)
            if nk in {"wrong_group", "post_missing", "route_unverified", "route_mismatch", "payment_gate"}:
                if not self._fsync_failed(win, "release_retry", post, iso):
                    return self._pause("release_state_io_error", action="release_retry", post=post, release_at=iso)
                self._emit_window("release_retry", "failed", post, iso, win,
                                  extra={"reason": nk, "detail": detail}, now_lb=now_lb)
                return self._pause(nk, action="release_retry", post=post, release_at=iso, detail=detail)
            if nk in {"confirmation", "unverified_confirmation"}:
                if not self._fsync_failed(win, "release_retry", post, iso):
                    return self._pause("release_state_io_error", action="release_retry", post=post, release_at=iso)
                self._emit_window("release_retry", "failed", post, iso, win,
                                  extra={"reason": "unexpected_confirmation"}, now_lb=now_lb)
                return self._pause("unexpected_confirmation", action="release_retry", post=post, release_at=iso)
            if not self._fsync_failed(win, "release_retry", post, iso):
                return self._pause("release_state_io_error", action="release_retry", post=post, release_at=iso)
            self._emit_window("release_retry", "failed", post, iso, win,
                              extra={"reason": "release_retry_failed", "detail": detail or kind},
                              now_lb=now_after)
            return self._pause("release_retry_failed", action="release_retry",
                               post=post, release_at=iso, detail=detail or str(kind))
        finally:
            self._end_nav()

    def run_late_recovered(self, post: str | None = None, release: Release | None = None, *,
                           now_lb: datetime | None = None, now_mono: float | None = None,
                           pending_intent: bool = False) -> ExecResult:
        post, r, now_lb, now_mono = self._resolve_window_args(post, release, now_lb, now_mono)
        if r is None:
            return self._pause("window_nav_budget_violation", action="late_recovered",
                               post=post or "", detail="outside_window")
        iso = self._iso(r)
        if pending_intent:
            return ExecResult(status="wait", action="late_recovered", reason="pending_intent",
                              post=post, release_at=iso)
        win = self.store.get_or_create(post, iso)
        if win.failed:
            return self._pause(self._failed_reason(win), action="late_recovered", post=post, release_at=iso)
        allow_release_ok = self.in_process_manual and self.resume_source == "in_process_manual"
        bad = self._window_nav_guard("late_recovered", win, post, r, now_lb,
                                     allow_with_release_ok=allow_release_ok)
        if bad is not None:
            self._emit_window("late_recovered", bad.reason, post, iso, win, now_lb=now_lb)
            return bad
        guard_res = self._guard_check("late_recovered", post, iso)
        if guard_res is not None:
            return guard_res
        remaining = self._remaining(r, now_lb)
        if not self._begin_nav():
            return self._pause("window_nav_budget_violation", action="late_recovered",
                               post=post, release_at=iso, detail="inflight")
        try:
            if not self._fsync_attempt(win, "late_recovered_used", post, iso):
                return self._pause("release_state_io_error", action="late_recovered",
                                   post=post, release_at=iso)
            self.late_recovered = True
            self._emit_window("late_recovered", "started", post, iso, win, now_lb=now_lb)
            deadline = min(RELEASE_RETRY_MAX_DEADLINE_SECONDS, max(1.0, remaining - 1.0))
            kind, sample, detail = self._get_calendar(post, deadline)
            if kind == "guard":
                res = self._guard_pause_from_reason(detail, action="late_recovered",
                                                    post=post, release_at=iso)
                self._fsync_failed(win, "late_recovered", post, iso)
                self._emit_window("late_recovered", "failed", post, iso, win,
                                  extra={"reason": res.reason}, now_lb=now_lb)
                return res
            obs = self._observe(sample, "late_recovered")
            self._note_post(sample)
            now_after = self._clock_lb()
            nk = self._normalize_kind(kind)
            if nk == "challenge":
                res = self._manual("challenge", action="late_recovered", post=post,
                                   release_at=iso, detail=detail)
                self._emit_window("late_recovered", "manual", post, iso, win,
                                  extra={"reason": "challenge"}, now_lb=now_lb)
                return res
            if nk in CAPTURE_KINDS:
                if obs == "state_write_failed":
                    self._emit_window("late_recovered", "state_write_failed", post, iso, win, now_lb=now_lb)
                    return self._pause("state_write_failed", action="late_recovered", post=post, release_at=iso)
                if obs == "route_mismatch":
                    if not self._fsync_failed(win, "late_recovered", post, iso):
                        return self._pause("release_state_io_error", action="late_recovered", post=post, release_at=iso)
                    self._emit_window("late_recovered", "failed", post, iso, win,
                                      extra={"reason": "route_mismatch"}, now_lb=now_lb)
                    return self._pause("route_mismatch", action="late_recovered", post=post, release_at=iso)
                if len(self.posts) > 1 and isinstance(sample, dict) and sample.get("post") != post:
                    if not self._fsync_failed(win, "late_recovered", post, iso):
                        return self._pause("release_state_io_error", action="late_recovered", post=post, release_at=iso)
                    self._emit_window("late_recovered", "failed", post, iso, win,
                                      extra={"reason": "post_mismatch"}, now_lb=now_lb)
                    return self._pause("post_mismatch", action="late_recovered", post=post, release_at=iso)
                if has_usable_slots(sample) and now_after < r.end:
                    if not self._fsync_mutate(win, post, iso, late_recovered_ok=True):
                        return self._pause("release_state_io_error", action="late_recovered", post=post, release_at=iso)
                    self.screening.reset()
                    res = self._enter_fast_read(post, r, action_name="late_recovered")
                    if res.status == "fast_read":
                        self._emit_window("late_recovered", "ok", post, iso, win, now_lb=now_after)
                    else:
                        self._emit_window("late_recovered", res.reason or "fast_read_blocked",
                                          post, iso, win, extra={"reason": res.reason}, now_lb=now_after)
                    return res
                if not self._fsync_failed(win, "late_recovered", post, iso):
                    return self._pause("release_state_io_error", action="late_recovered", post=post, release_at=iso)
                self._emit_window("late_recovered", "failed", post, iso, win,
                                  extra={"reason": "late_recovered_failed"}, now_lb=now_after)
                return self._pause("late_recovered_failed", action="late_recovered",
                                   post=post, release_at=iso)
            if nk == "choose_post":
                if not self._fsync_failed(win, "late_recovered", post, iso):
                    return self._pause("release_state_io_error", action="late_recovered", post=post, release_at=iso)
                self._emit_window("late_recovered", "failed", post, iso, win,
                                  extra={"reason": "post_mismatch"}, now_lb=now_lb)
                return self._pause("post_mismatch", action="late_recovered", post=post, release_at=iso)
            if nk in {"wrong_group", "post_missing", "route_unverified", "route_mismatch", "payment_gate"}:
                if not self._fsync_failed(win, "late_recovered", post, iso):
                    return self._pause("release_state_io_error", action="late_recovered", post=post, release_at=iso)
                self._emit_window("late_recovered", "failed", post, iso, win,
                                  extra={"reason": nk, "detail": detail}, now_lb=now_lb)
                return self._pause(nk, action="late_recovered", post=post, release_at=iso, detail=detail)
            if nk in {"confirmation", "unverified_confirmation"}:
                if not self._fsync_failed(win, "late_recovered", post, iso):
                    return self._pause("release_state_io_error", action="late_recovered", post=post, release_at=iso)
                self._emit_window("late_recovered", "failed", post, iso, win,
                                  extra={"reason": "unexpected_confirmation"}, now_lb=now_lb)
                return self._pause("unexpected_confirmation", action="late_recovered", post=post, release_at=iso)
            if not self._fsync_failed(win, "late_recovered", post, iso):
                return self._pause("release_state_io_error", action="late_recovered", post=post, release_at=iso)
            self._emit_window("late_recovered", "failed", post, iso, win,
                              extra={"reason": "late_recovered_failed", "detail": detail or kind},
                              now_lb=now_after)
            return self._pause("late_recovered_failed", action="late_recovered",
                               post=post, release_at=iso, detail=detail or str(kind))
        finally:
            self._end_nav()

    def _enter_fast_read(self, post: str, r: Release, *, action_name: str = "fast_read") -> ExecResult:
        iso = self._iso(r)
        rule = self.rule_for(post)
        try:
            sample = self.page.inspect_calendar("inspect", rule)
        except Exception:
            sample = None
        obs = self._observe(sample, "fast_read_precheck")
        self._note_post(sample)
        if obs == "state_write_failed":
            return self._pause("state_write_failed", action=action_name, post=post, release_at=iso)
        if obs == "route_mismatch":
            return self._pause("route_mismatch", action=action_name, post=post, release_at=iso)
        kind = sample.get("kind") if isinstance(sample, dict) else None
        if kind not in CAPTURE_KINDS:
            return self._pause("window_action_outcome_uncertain", action=action_name,
                               post=post, release_at=iso,
                               detail=f"fast_read_precheck_{kind or 'none'}")
        if len(self.posts) > 1 and sample.get("post") != post:
            return self._pause("post_mismatch", action=action_name, post=post, release_at=iso)
        self.fast_read = True
        return ExecResult(status="fast_read", action=action_name, result="fast_read",
                          sample=sample, post=post, release_at=iso)

    def confirm_fast_read(self, post: str | None = None, release: Release | None = None, *,
                          now_lb: datetime | None = None, now_mono: float | None = None) -> ExecResult:
        post, r, now_lb, now_mono = self._resolve_window_args(post, release, now_lb, now_mono)
        if r is None:
            return self._pause("window_nav_budget_violation", action="fast_read",
                               post=post or "", detail="outside_window")
        iso = self._iso(r)
        guard_res = self._guard_check("fast_read", post, iso)
        if guard_res is not None:
            return guard_res
        res = self._enter_fast_read(post, r, action_name="fast_read")
        if res.status == "fast_read":
            self._emit_window("fast_read", "ok", post, iso, self.store.get_or_create(post, iso), now_lb=now_lb)
        else:
            self._emit_window("fast_read", res.reason or "blocked", post, iso,
                              self.store.get_or_create(post, iso), now_lb=now_lb)
        return res

    def enter_fast_read_with_sample(self, sample, post: str, r: Release, *,
                                    action_name: str = "fast_read") -> ExecResult:
        iso = self._iso(r)
        kind = sample.get("kind") if isinstance(sample, dict) else None
        if kind not in CAPTURE_KINDS:
            return self._pause("window_action_outcome_uncertain", action=action_name,
                               post=post, release_at=iso, detail="fast_read_precheck_no_calendar")
        if len(self.posts) > 1 and sample.get("post") != post:
            return self._pause("post_mismatch", action=action_name, post=post, release_at=iso)
        self.fast_read = True
        self._note_post(sample)
        return ExecResult(status="fast_read", action=action_name, result="fast_read",
                          sample=sample, post=post, release_at=iso)

    # ---- 恢复判定（§10.7） ----
    def recover_window_state(self, resume_source: str, pause_started_wall=None,
                             resume_at_wall=None, now_lb: datetime | None = None,
                             now_mono: float | None = None, *,
                             pending_intent: bool = False) -> RecoveryDecision:
        now_lb = now_lb or self._clock_lb()
        now_mono = self._mono() if now_mono is None else now_mono
        source = resume_source or "fresh_start"
        self.set_resume(source, pause_started_wall=pause_started_wall,
                        resume_at_wall=resume_at_wall)
        resume_event = source != "fresh_start"
        missed_list: list[dict] = []
        missed_release_at = None
        anchor_end = None
        if resume_event:
            pause_at = _parse_wall(pause_started_wall) or _parse_wall(resume_at_wall) or now_lb
            resume_at = _parse_wall(resume_at_wall) or now_lb
            rels = self._releases_between(pause_at - timedelta(seconds=self.window_seconds), now_lb)
            missed_rels = []
            for rel in rels:
                if rel.end <= now_lb and rel.end >= pause_at and rel.at <= resume_at:
                    missed_rels.append(rel)
            missed_rels.sort(key=lambda rel: (rel.at, self.posts.index(rel.post) if rel.post in self.posts else 99))
            for rel in missed_rels:
                iso = self._iso(rel)
                win = self.store.get_or_create(rel.post, iso)
                if win.window_ok:
                    continue
                if win.missed_reported:
                    continue
                if not self._fsync_mutate(win, rel.post, iso, missed_reported=True):
                    return RecoveryDecision(action="pause", handled=True, active=False,
                                            reason="release_state_io_error", level="strong",
                                            post=rel.post, release_at=iso,
                                            missed=missed_list, resume_event=resume_event)
                self._emit_window("release_missed", "missed", rel.post, iso, win,
                                  extra={"missed_at": self._now_iso(now_lb)}, now_lb=now_lb)
                missed_list.append({"post": rel.post, "release_at": iso,
                                    "missed_at": self._now_iso(now_lb)})
                anchor_end = rel.end if anchor_end is None else max(anchor_end, rel.end)
                at_iso = rel.at.astimezone(CHINA).isoformat(timespec="seconds")
                missed_release_at = at_iso if missed_release_at is None else max(missed_release_at, at_iso)
            if anchor_end is not None:
                self._reanchor_after_wall_end(anchor_end, now_lb, now_mono)
        active = self.active_release(now_lb)
        if active is None:
            return RecoveryDecision(action="outside_window", handled=False, active=False,
                                    missed=missed_list, missed_release_at=missed_release_at,
                                    anchor_release_end=anchor_end, resume_event=resume_event,
                                    level="strong" if missed_list else "info")
        post, r = active
        iso = self._iso(r)
        win = self.store.get_or_create(post, iso)
        if pending_intent:
            return RecoveryDecision(action="wait", handled=True, active=True,
                                    reason="pending_intent", post=post, release_at=iso,
                                    missed=missed_list, missed_release_at=missed_release_at,
                                    anchor_release_end=anchor_end, resume_event=resume_event)
        # 只读领馆校验：恢复判定阶段绝不执行 open_calendar/select_post/page.get
        guard_res = self._guard_check("recovery", post, iso)
        if guard_res is not None:
            return RecoveryDecision(action="pause", handled=True, active=True,
                                    reason=guard_res.reason, detail=guard_res.detail,
                                    level=guard_res.level, policy=guard_res.policy,
                                    post=post, release_at=iso, missed=missed_list,
                                    missed_release_at=missed_release_at,
                                    anchor_release_end=anchor_end, resume_event=resume_event)
        rule = self.rule_for(post)
        try:
            sample = self.page.inspect_calendar("inspect", rule)
        except Exception:
            sample = None
        obs = self._observe(sample, "recovery")
        self._note_post(sample)
        if obs == "state_write_failed":
            return RecoveryDecision(action="pause", handled=True, active=True,
                                    reason="state_write_failed", post=post, release_at=iso,
                                    missed=missed_list, missed_release_at=missed_release_at,
                                    anchor_release_end=anchor_end, resume_event=resume_event)
        if obs == "route_mismatch":
            return RecoveryDecision(action="pause", handled=True, active=True,
                                    reason="route_mismatch", post=post, release_at=iso,
                                    missed=missed_list, missed_release_at=missed_release_at,
                                    anchor_release_end=anchor_end, resume_event=resume_event)
        kind = sample.get("kind") if isinstance(sample, dict) else None
        multid = len(self.posts) > 1
        if kind in {"wrong_group", "post_missing", "route_unverified", "route_mismatch", "payment_gate"}:
            return RecoveryDecision(action="pause", handled=True, active=True, reason=kind,
                                    post=post, release_at=iso, missed=missed_list,
                                    missed_release_at=missed_release_at,
                                    anchor_release_end=anchor_end, resume_event=resume_event)
        page_kind = "home_or_unreadable"
        post_match = True
        usable = False
        if kind in CAPTURE_KINDS:
            page_kind = "calendar_readable"
            post_match = True if not multid else (sample.get("post") == post)
            usable = has_usable_slots(sample)
        elif kind == "choose_post":
            if multid:
                sel = sample.get("post") if isinstance(sample, dict) else None
                if sel != post:
                    return RecoveryDecision(action="pause", handled=True, active=True,
                                            reason="post_mismatch", post=post, release_at=iso,
                                            missed=missed_list, missed_release_at=missed_release_at,
                                            anchor_release_end=anchor_end, resume_event=resume_event)
            page_kind = "home_or_unreadable"
        elif kind == "challenge":
            page_kind = "challenge"
        elif kind == "access" or kind is None:
            gr = self._classify_current()
            if gr.state == "challenge":
                page_kind = "challenge"
            elif gr.state in {"blocked", "network_error", "site_error"}:
                return RecoveryDecision(action="pause", handled=True, active=True,
                                        reason=gr.state, detail=gr.detail, post=post,
                                        release_at=iso, missed=missed_list,
                                        missed_release_at=missed_release_at,
                                        anchor_release_end=anchor_end, resume_event=resume_event)
            elif gr.state in {"loading", "unobserved", "timeout"}:
                page_kind = "loading_or_blocked"
            else:
                page_kind = "home_or_unreadable"
        elif kind == "confirmation" or kind == "unverified_confirmation":
            page_kind = "home_or_unreadable"
        elif kind == "loading":
            page_kind = "loading_or_blocked"
        else:
            page_kind = "home_or_unreadable"
        if page_kind == "challenge":
            return RecoveryDecision(action="manual", handled=True, active=True, reason="challenge",
                                    detail=self.countdown_text(post, r, now_lb), post=post,
                                    release_at=iso, sample=sample, page_kind=page_kind,
                                    post_match=post_match, usable_slots=usable,
                                    missed=missed_list, missed_release_at=missed_release_at,
                                    anchor_release_end=anchor_end, resume_event=True)
        if source == "fresh_start":
            return RecoveryDecision(action="fresh", handled=False, active=True, post=post,
                                    release_at=iso, sample=sample, page_kind=page_kind,
                                    post_match=post_match, usable_slots=usable,
                                    missed=missed_list, missed_release_at=missed_release_at,
                                    anchor_release_end=anchor_end, resume_event=False)
        # 可读但 post 不符
        if page_kind == "calendar_readable" and not post_match:
            if (win.extra_used and not (win.release_retry_ok or win.late_recovered_ok)
                    and source == "in_process_manual"):
                kind_used = "release_retry" if win.release_retry_used else "late_recovered"
                self._fsync_failed(win, kind_used, post, iso)
            return RecoveryDecision(action="pause", handled=True, active=True,
                                    reason="post_mismatch", post=post, release_at=iso,
                                    missed=missed_list, missed_release_at=missed_release_at,
                                    anchor_release_end=anchor_end, resume_event=resume_event)
        # A 任一 failed
        if win.failed:
            return RecoveryDecision(action="pause", handled=True, active=True,
                                    reason=self._failed_reason(win), post=post, release_at=iso,
                                    missed=missed_list, missed_release_at=missed_release_at,
                                    anchor_release_end=anchor_end, resume_event=resume_event)
        # B 额外额度已用但无结果
        if win.extra_used and not (win.release_retry_ok or win.late_recovered_ok):
            kind_used = "release_retry" if win.release_retry_used else "late_recovered"
            if source == "in_process_manual":
                if page_kind == "calendar_readable" and post_match and usable:
                    field_name = f"{kind_used}_ok"
                    if not self._fsync_mutate(win, post, iso, **{field_name: True}):
                        return RecoveryDecision(action="pause", handled=True, active=True,
                                                reason="release_state_io_error", post=post,
                                                release_at=iso, missed=missed_list,
                                                missed_release_at=missed_release_at,
                                                anchor_release_end=anchor_end, resume_event=True)
                    self.screening.reset()
                    self._emit_window(kind_used, "ok_readonly", post, iso, win, now_lb=now_lb)
                    res = self.enter_fast_read_with_sample(sample, post, r, action_name="fast_read")
                    return RecoveryDecision(action="fast_read", handled=True, active=True,
                                            post=post, release_at=iso, sample=sample,
                                            page_kind=page_kind, post_match=True,
                                            usable_slots=True, missed=missed_list,
                                            missed_release_at=missed_release_at,
                                            anchor_release_end=anchor_end, resume_event=True)
                if page_kind == "calendar_readable" and post_match and not usable:
                    if not self._fsync_failed(win, kind_used, post, iso):
                        return RecoveryDecision(action="pause", handled=True, active=True,
                                                reason="release_state_io_error", post=post,
                                                release_at=iso, missed=missed_list,
                                                missed_release_at=missed_release_at,
                                                anchor_release_end=anchor_end, resume_event=True)
                    reason = "release_retry_failed" if kind_used == "release_retry" else "late_recovered_failed"
                    return RecoveryDecision(action="pause", handled=True, active=True,
                                            reason=reason, post=post, release_at=iso,
                                            missed=missed_list, missed_release_at=missed_release_at,
                                            anchor_release_end=anchor_end, resume_event=True)
            return RecoveryDecision(action="pause", handled=True, active=True,
                                    reason="window_action_outcome_uncertain", post=post,
                                    release_at=iso, page_kind=page_kind,
                                    missed=missed_list, missed_release_at=missed_release_at,
                                    anchor_release_end=anchor_end, resume_event=True)
        # C 已成功
        if win.window_ok:
            if win.release_ok and source == "in_process_manual" and not win.extra_used:
                return RecoveryDecision(action="late_recovered", handled=True, active=True,
                                        post=post, release_at=iso, page_kind=page_kind,
                                        missed=missed_list, missed_release_at=missed_release_at,
                                        anchor_release_end=anchor_end, resume_event=True)
            if page_kind == "calendar_readable" and post_match:
                self.enter_fast_read_with_sample(sample, post, r, action_name="fast_read")
                return RecoveryDecision(action="fast_read", handled=True, active=True,
                                        post=post, release_at=iso, sample=sample,
                                        page_kind=page_kind, post_match=True,
                                        usable_slots=usable, missed=missed_list,
                                        missed_release_at=missed_release_at,
                                        anchor_release_end=anchor_end, resume_event=True)
            return RecoveryDecision(action="pause", handled=True, active=True,
                                    reason="window_action_outcome_uncertain", post=post,
                                    release_at=iso, page_kind=page_kind,
                                    missed=missed_list, missed_release_at=missed_release_at,
                                    anchor_release_end=anchor_end, resume_event=True)
        # D 无成功无失败且额外未用
        if win.release_attempted and win.release_no_data:
            if self._remaining(r, now_lb) < RELEASE_RETRY_MIN_REMAINING_SECONDS:
                if not self._fsync_failed(win, "release_refresh", post, iso):
                    return RecoveryDecision(action="pause", handled=True, active=True,
                                            reason="release_state_io_error", post=post,
                                            release_at=iso, missed=missed_list,
                                            missed_release_at=missed_release_at,
                                            anchor_release_end=anchor_end, resume_event=True)
                return RecoveryDecision(action="pause", handled=True, active=True,
                                        reason="release_refresh_failed", post=post,
                                        release_at=iso, missed=missed_list,
                                        missed_release_at=missed_release_at,
                                        anchor_release_end=anchor_end, resume_event=True)
            return RecoveryDecision(action="release_retry", handled=True, active=True,
                                    post=post, release_at=iso, page_kind=page_kind,
                                    missed=missed_list, missed_release_at=missed_release_at,
                                    anchor_release_end=anchor_end, resume_event=True)
        if win.release_attempted:
            if source == "in_process_manual":
                return RecoveryDecision(action="late_recovered", handled=True, active=True,
                                        post=post, release_at=iso, page_kind=page_kind,
                                        missed=missed_list, missed_release_at=missed_release_at,
                                        anchor_release_end=anchor_end, resume_event=True)
            return RecoveryDecision(action="pause", handled=True, active=True,
                                    reason="window_action_outcome_uncertain", post=post,
                                    release_at=iso, page_kind=page_kind,
                                    missed=missed_list, missed_release_at=missed_release_at,
                                    anchor_release_end=anchor_end, resume_event=True)
        return RecoveryDecision(action="late_recovered", handled=True, active=True,
                                post=post, release_at=iso, page_kind=page_kind,
                                missed=missed_list, missed_release_at=missed_release_at,
                                anchor_release_end=anchor_end, resume_event=True)

    # ---- 计划等待晚到检查 ----
    def check_planned_release(self, planned: Release | None, now_lb: datetime | None = None,
                              now_mono: float | None = None) -> RecoveryDecision | None:
        if planned is None:
            return None
        now_lb = now_lb or self._clock_lb()
        now_mono = self._mono() if now_mono is None else now_mono
        if now_lb < planned.end:
            return None
        iso = self._iso(planned)
        win = self.store.get_or_create(planned.post, iso)
        if win.window_ok or win.missed_reported:
            return None
        if not self._fsync_mutate(win, planned.post, iso, missed_reported=True):
            return RecoveryDecision(action="pause", handled=True, active=False,
                                    reason="release_state_io_error", level="strong",
                                    post=planned.post, release_at=iso)
        self._emit_window("release_missed", "missed", planned.post, iso, win,
                          extra={"missed_at": self._now_iso(now_lb)}, now_lb=now_lb)
        self._reanchor_after_wall_end(planned.end, now_lb, now_mono)
        entry = {"post": planned.post, "release_at": iso, "missed_at": self._now_iso(now_lb)}
        return RecoveryDecision(action="missed", handled=True, active=False,
                                post=planned.post, release_at=iso, missed=[entry],
                                missed_release_at=planned.at.astimezone(CHINA).isoformat(timespec="seconds"),
                                anchor_release_end=planned.end, level="strong")

    def record_missed(self, post: str, r: Release, now_lb: datetime | None = None,
                      now_mono: float | None = None) -> RecoveryDecision | None:
        now_lb = now_lb or self._clock_lb()
        now_mono = self._mono() if now_mono is None else now_mono
        if now_lb < r.end:
            return None
        iso = self._iso(r)
        win = self.store.get_or_create(post, iso)
        if win.window_ok or win.missed_reported:
            return None
        if not self._fsync_mutate(win, post, iso, missed_reported=True):
            return RecoveryDecision(action="pause", handled=True, active=False,
                                    reason="release_state_io_error", level="strong",
                                    post=post, release_at=iso)
        self._emit_window("release_missed", "missed", post, iso, win,
                          extra={"missed_at": self._now_iso(now_lb)}, now_lb=now_lb)
        self._reanchor_after_wall_end(r.end, now_lb, now_mono)
        entry = {"post": post, "release_at": iso, "missed_at": self._now_iso(now_lb)}
        return RecoveryDecision(action="missed", handled=True, active=False,
                                post=post, release_at=iso, missed=[entry],
                                missed_release_at=r.at.isoformat(timespec="seconds"),
                                anchor_release_end=r.end, level="strong")
