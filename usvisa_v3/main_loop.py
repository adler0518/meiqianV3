"""单实例主循环：自检 → 计划等待 → 首屏 → 登录 → 恢复 → 守候/放号 → 清理。"""
from __future__ import annotations

import inspect
import json
import os
import re
import signal
import sys
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from . import browser as browser_mod
from . import egress as egress_mod
from . import filter as filter_mod
from . import relay as relay_mod
from . import state as state_mod
from .alerts import AlertWorker
from .booker import Booker, BookResult, progress_key
from .browser import ChromeLauncher, PageActionError, PageNetworkError, chrome_available
from .budget import Budget
from .clock import Clock
from .config import load_config
from .egress import EgressMonitor, PageGuard, startup_check
from .evidence import RunEvidence, atomic_write_json, iso_local
from .input_port import InputPort
from .instances import MasterConfigError, find_instance
from .locks import (
    SingleInstanceLock,
    check_profile_lock,
    cleanup_owned_chrome,
    cleanup_stale_fresh_profiles,
    profile_path,
)
from .login import LoginDecision, LoginMachine, LoginOutcome
from .manual import (
    ManualController, describe_pause_action, format_countdown,
    manual_kind_from_login_sample, page_context_hint,
)
from .paths import DEFAULT_ACTIVE_DIR, REPO_ROOT, Layout, safe_realpath
from .power import Caffeinate
from .probes import member_fingerprint
from .redact import Redactor
from .registry import ActiveRegistry, Claim, RegistryConflict
from .relay import Relay
from .releases import CHINA, Release, in_night, next_release_for_start, releases_of
from .reschedule import ProbeConfiguredAdapter, bootstrap_or_compare
from .scheduler import RecoveryDecision, Scheduler
from .state import (
    PersistentState,
    ReleaseStateCorrupt,
    ReleaseStateIOError,
    ReleaseStateStore,
    StateError,
)
from .status import StatusPublisher

TITLE = "美签守候 V4"
BLOCKED_MESSAGE = "首屏被拒（可能 IP 信誉/会话问题），请换 session 或供应商重试"
NETWORK_MESSAGE = "首屏网络错误/站点不可用，未重试，请重试启动"
SLEEP_MESSAGE = "检测到系统睡眠/唤醒，代理会话可能已失效，请重启并先核对官网现状"
BUDGET_MESSAGE = "预算到期，请换新会话重启"
EGRESS_PAUSE_DETAIL = "代理出口异常（{raw}），已暂停，确认代理后重启并先核对官网状态"

BLOCKED_KINDS = {"blocked", "site_blocked", "site_rate_limited"}

_ORIGINALS = {
    "Relay": (relay_mod, "Relay", Relay),
    "ChromeLauncher": (browser_mod, "ChromeLauncher", ChromeLauncher),
    "Caffeinate": (__import__("usvisa_v3.power", fromlist=["Caffeinate"]), "Caffeinate", Caffeinate),
    "EgressMonitor": (egress_mod, "EgressMonitor", EgressMonitor),
    "PageGuard": (egress_mod, "PageGuard", PageGuard),
    "startup_check": (egress_mod, "startup_check", startup_check),
    "probe_egress": (egress_mod, "probe_egress", egress_mod.probe_egress),
    "Clock": (__import__("usvisa_v3.clock", fromlist=["Clock"]), "Clock", Clock),
    "ActiveRegistry": (__import__("usvisa_v3.registry", fromlist=["ActiveRegistry"]), "ActiveRegistry", ActiveRegistry),
    "Claim": (__import__("usvisa_v3.registry", fromlist=["Claim"]), "Claim", Claim),
    "RegistryConflict": (__import__("usvisa_v3.registry", fromlist=["RegistryConflict"]), "RegistryConflict", RegistryConflict),
    "ReleaseStateStore": (state_mod, "ReleaseStateStore", ReleaseStateStore),
    "Scheduler": (__import__("usvisa_v3.scheduler", fromlist=["Scheduler"]), "Scheduler", Scheduler),
    "Booker": (__import__("usvisa_v3.booker", fromlist=["Booker"]), "Booker", Booker),
    "LoginMachine": (__import__("usvisa_v3.login", fromlist=["LoginMachine"]), "LoginMachine", LoginMachine),
    "ManualController": (__import__("usvisa_v3.manual", fromlist=["ManualController"]), "ManualController", ManualController),
    "Budget": (__import__("usvisa_v3.budget", fromlist=["Budget"]), "Budget", Budget),
    "AlertWorker": (__import__("usvisa_v3.alerts", fromlist=["AlertWorker"]), "AlertWorker", AlertWorker),
    "InputPort": (__import__("usvisa_v3.input_port", fromlist=["InputPort"]), "InputPort", InputPort),
    "SingleInstanceLock": (__import__("usvisa_v3.locks", fromlist=["SingleInstanceLock"]), "SingleInstanceLock", SingleInstanceLock),
    "StatusPublisher": (__import__("usvisa_v3.status", fromlist=["StatusPublisher"]), "StatusPublisher", StatusPublisher),
    "RunEvidence": (__import__("usvisa_v3.evidence", fromlist=["RunEvidence"]), "RunEvidence", RunEvidence),
    "PersistentState": (state_mod, "PersistentState", PersistentState),
    "load_config": (__import__("usvisa_v3.config", fromlist=["load_config"]), "load_config", load_config),
    "chrome_available": (browser_mod, "chrome_available", browser_mod.chrome_available),
    "cleanup_owned_chrome": (__import__("usvisa_v3.locks", fromlist=["cleanup_owned_chrome"]), "cleanup_owned_chrome", cleanup_owned_chrome),
    "cleanup_stale_fresh_profiles": (__import__("usvisa_v3.locks", fromlist=["cleanup_stale_fresh_profiles"]), "cleanup_stale_fresh_profiles", cleanup_stale_fresh_profiles),
    "check_profile_lock": (__import__("usvisa_v3.locks", fromlist=["check_profile_lock"]), "check_profile_lock", check_profile_lock),
    "profile_path": (__import__("usvisa_v3.locks", fromlist=["profile_path"]), "profile_path", profile_path),
    "bootstrap_or_compare": (__import__("usvisa_v3.reschedule", fromlist=["bootstrap_or_compare"]), "bootstrap_or_compare", bootstrap_or_compare),
    "ProbeConfiguredAdapter": (__import__("usvisa_v3.reschedule", fromlist=["ProbeConfiguredAdapter"]), "ProbeConfiguredAdapter", ProbeConfiguredAdapter),
    "progress_key": (__import__("usvisa_v3.booker", fromlist=["progress_key"]), "progress_key", progress_key),
    "format_countdown": (__import__("usvisa_v3.manual", fromlist=["format_countdown"]), "format_countdown", format_countdown),
    "manual_kind_from_login_sample": (__import__("usvisa_v3.manual", fromlist=["manual_kind_from_login_sample"]), "manual_kind_from_login_sample", manual_kind_from_login_sample),
    "next_release_for_start": (__import__("usvisa_v3.releases", fromlist=["next_release_for_start"]), "next_release_for_start", next_release_for_start),
    "in_night": (__import__("usvisa_v3.releases", fromlist=["in_night"]), "in_night", in_night),
    "iso_local": (__import__("usvisa_v3.evidence", fromlist=["iso_local"]), "iso_local", iso_local),
    "atomic_write_json": (__import__("usvisa_v3.evidence", fromlist=["atomic_write_json"]), "atomic_write_json", atomic_write_json),
    "member_fingerprint": (__import__("usvisa_v3.probes", fromlist=["member_fingerprint"]), "member_fingerprint", member_fingerprint),
    "safe_realpath": (__import__("usvisa_v3.paths", fromlist=["safe_realpath"]), "safe_realpath", safe_realpath),
}


def _resolve(name: str):
    mod, attr, original = _ORIGINALS[name]
    current = globals().get(name)
    if current is not None and current is not original:
        return current
    return getattr(mod, attr, original)


def _call_compat(fn, *args, **kwargs):
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return fn(*args, **kwargs)
    for param in sig.parameters.values():
        if param.kind == param.VAR_KEYWORD:
            return fn(*args, **kwargs)
    allowed = {key: value for key, value in kwargs.items() if key in sig.parameters}
    return fn(*args, **allowed)


def _iso_dt(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    return dt.astimezone(CHINA).isoformat(timespec="seconds")


def _fmt_hms(dt: datetime) -> str:
    return dt.astimezone(CHINA).strftime("%Y-%m-%d %H:%M:%S")


def _write_line(stream, text: str) -> None:
    try:
        stream.write(text + "\n")
        stream.flush()
    except Exception:
        pass


@dataclass
class RuntimeDeps:
    mono: object = None
    wall: object = None
    sleep: object = None
    now_local: object = None
    now_iso: object = None
    pid: object = None
    process_create_time: object = None
    stdin: object = None
    out: object = None
    err: object = None
    notify_fn: object = None
    terminal_fn: object = None
    lock_factory: object = None
    evidence_factory: object = None
    status_factory: object = None
    alerts_factory: object = None
    input_factory: object = None
    chrome_available_fn: object = None
    chrome_bin: object = None
    cleanup_owned_chrome_fn: object = None
    cleanup_stale_profiles_fn: object = None
    check_profile_lock_fn: object = None
    profile_path_fn: object = None
    caffeinate_factory: object = None
    relay_factory: object = None
    startup_check_fn: object = None
    probe_fn: object = None
    clock_factory: object = None
    registry_factory: object = None
    claim_factory: object = None
    release_store_factory: object = None
    monitor_factory: object = None
    guard_factory: object = None
    budget_factory: object = None
    scheduler_factory: object = None
    booker_factory: object = None
    login_factory: object = None
    manual_factory: object = None
    chrome_launcher_factory: object = None
    adapter_factory: object = None
    state_factory: object = None
    load_config_fn: object = None
    install_signals: bool = True
    probe_interval: float | None = None
    probe_max_age: float | None = None
    heartbeat_seconds: float = 1.0
    scheduled_wait_interval: float = 0.5
    first_screen_deadline: float = 30.0
    caffeinate_check_seconds: float = 60.0
    poll_sleep: float = 0.1
    fast_read_sleep: float = 0.1
    pause_sleep: float = 0.1
    watch_sleep: float = 0.1
    max_unwrap: int = 6


class _StopReq(Exception):
    def __init__(self, exit_code, reason, failed_stage, state="STOPPED", last_error=None):
        super().__init__(reason)
        self.exit_code = exit_code
        self.reason = reason
        self.failed_stage = failed_stage
        self.state = state
        self.last_error = last_error


class _PauseReq(Exception):
    def __init__(self, reason, detail="", *, level="strong", policy="EXIT_ONLY",
                 failed_stage="RUNNING", post="", release_at="", release=None,
                 alert_message=None):
        super().__init__(reason)
        self.reason = reason
        self.detail = detail
        self.level = level
        self.policy = policy
        self.failed_stage = failed_stage
        self.post = post
        self.release_at = release_at
        self.release = release
        self.alert_message = alert_message


class _Abort(Exception):
    def __init__(self, exit_code, reason, failed_stage, detail="", *, last_error=None,
                 alert=True, event_id=None, message=None):
        super().__init__(reason)
        self.exit_code = exit_code
        self.reason = reason
        self.failed_stage = failed_stage
        self.detail = detail
        self.last_error = last_error
        self.alert = alert
        self.event_id = event_id
        self.message = message


@dataclass
class _Result:
    exit_code: int
    exit_reason: str
    failed_stage: str | None
    exit_state: str
    last_error: str | None = None


def _scheduled_detail(now_local: datetime, planned_start_at: datetime | None,
                      release: Release | None, post: str | None) -> str:
    parts = []
    if planned_start_at is not None:
        remain = int(max(0, (planned_start_at - now_local).total_seconds()))
        parts.append(f"计划启动 {_fmt_hms(planned_start_at)}，距启动 {remain // 60} 分 {remain % 60} 秒")
    if release is not None:
        parts.append(f"目标放号 {post or ''} {_fmt_hms(release.at)}")
    return "，".join(parts) if parts else "计划等待启动"


def wait_for_planned_start(planned_start_at, *, now_local, sleep, should_stop=None,
                           on_tick=None, interval=0.5) -> str:
    delay = min(1.0, max(0.05, float(interval)))
    while True:
        if should_stop is not None:
            reason = should_stop()
            if reason:
                return reason
        now = now_local()
        if on_tick is not None:
            try:
                on_tick(now)
            except Exception:
                pass
        if now >= planned_start_at:
            return "reached"
        sleep(delay)


class InstanceRunner:
    def __init__(self, cfg, *, redactor, instance_id, workdir, active_dir, mode, deps=None,
                 out=None, err=None):
        self.cfg = cfg
        self.redactor = redactor
        self.instance_id = instance_id
        self.workdir = Path(workdir)
        self.active_dir = Path(active_dir)
        self.mode = mode
        self.deps = deps or RuntimeDeps()
        self.out = out if out is not None else (self.deps.out if self.deps.out is not None else sys.stdout)
        self.err = err if err is not None else (self.deps.err if self.deps.err is not None else sys.stderr)
        self.layout = Layout(self.workdir, instance_id)

        self._state = None
        self._evidence = None
        self._status = None
        self._alerts = None
        self._input = None
        self._monitor = None
        self._relay = None
        self._power = None
        self._chrome = None
        self._guard = None
        self._clock = None
        self._registry = None
        self._claim = None
        self._registered = False
        self._scheduler = None
        self._booker = None
        self._login = None
        self._manual = None
        self._adapter = None
        self._tracker = None
        self._budget = None
        self._store = None
        self._lock = None
        self._page = None
        self._profile = None
        self._egress_lock = None
        self._egress_country = None

        self._flag_lock = threading.RLock()
        self._stop_flag = threading.Event()
        self._stop_kind = ""
        self._signal_num = None
        self._enter_requested = threading.Event()
        self._recheck_requested = threading.Event()
        self._start_requested = threading.Event()
        self._check_now_requested = threading.Event()
        self._stdin_event_sent = False

        self._prev_run_id = None
        self._prev_phase = None
        self._prev_status = None
        self._planned_release = None
        self._planned_start_at = None
        self._before_release = False
        self._scheduled_start_iso = None
        self._scheduled_release_iso = None
        self._target_post = None
        self._scheduled_end_emitted = False
        self._last_scheduled_detail_mono = -1e9
        self._resume_source = "fresh_start"
        self._pause_started_wall = None
        self._resume_at_wall = None
        self._login_resume_sample = None
        self._watch_started = False
        self._progress_key = None
        self._progress_since_mono = None
        self._watch_start_mono = None
        self._watch_heartbeat_last = None
        self._cf_loop_since_mono = None
        self._cf_loop_last_warn = None
        self._missed_releases: list[dict] = []
        self._missed_keys: set[str] = set()
        self._missed_release_at = None
        self._late_recovered_used = False
        self._late_recovered_at = None
        self._sleep_flag = False
        self._last_wall = None
        self._last_mono = None
        self._last_caffeinate_check_mono = 0.0
        self._caffeinate_ok = False
        self._caffeinate_degraded_logged = False
        self._budget_state = "normal"
        self._budget_alerted = False
        self._night = False
        self._paused_since_iso = None
        self._pause_req = None
        self._pause_policy = None
        self._paused_message = ""
        self._old_handlers: dict = {}
        self._done_emitted = False
        self._last_step_key: str | None = None
        self._egress_was_error = False

    # ---- 基础时间/IO ----
    def _mono(self) -> float:
        if self.deps.mono is not None:
            return float(self.deps.mono())
        return time.monotonic()

    def _wall(self) -> float:
        if self.deps.wall is not None:
            return float(self.deps.wall())
        return time.time()

    def _sleep(self, seconds: float) -> None:
        value = max(0.0, float(seconds))
        if self.deps.sleep is not None:
            self.deps.sleep(value)
        else:
            time.sleep(value)

    def _now_local(self) -> datetime:
        if self.deps.now_local is not None:
            return self.deps.now_local()
        return datetime.now(CHINA)

    def _now_iso(self) -> str:
        if self.deps.now_iso is not None:
            return self.deps.now_iso()
        return _resolve("iso_local")()

    def _pid(self) -> int:
        if self.deps.pid is not None:
            return int(self.deps.pid)
        return int(os.getpid())

    def _process_create_time(self):
        if self.deps.process_create_time is not None:
            return self.deps.process_create_time
        cached = getattr(self, "_pct_cache", "__unset__")
        if cached != "__unset__":
            return cached
        value = None
        try:
            import psutil
            value = float(psutil.Process(self._pid()).create_time())
        except Exception:
            value = None
        self._pct_cache = value
        return value

    def _emit(self, level: str, message: str) -> None:
        text = message
        try:
            text = self.redactor.text(message)
        except Exception:
            pass
        if self._evidence is not None:
            try:
                self._evidence.log(level, message)
            except Exception:
                pass
        try:
            _write_line(self.out, f"{iso_local()} [{self.instance_id}] {level.upper()} {text}")
        except Exception:
            pass

    def _stage(self, detail: str) -> None:
        """阶段实时进展：同步 status.detail（管理台实时显示）并写入运行日志。"""
        if self._status is not None:
            try:
                self._status.update(detail=detail)
            except Exception:
                pass
        self._emit("INFO", f"stage {detail}")

    def _step_once(self, key: str, message: str, level: str = "INFO") -> None:
        """去重步骤日志：相同等待态不重复刷屏，状态变化或新动作立即输出。"""
        if key == self._last_step_key:
            return
        self._last_step_key = key
        self._emit(level, message)

    def _event(self, kind: str, data: dict | None = None, *, mono: float | None = None) -> None:
        if self._evidence is not None:
            try:
                self._evidence.event(kind, data or {}, mono=mono)
            except Exception:
                pass

    def _terminal_line(self, line: str) -> None:
        if self.deps.terminal_fn is not None:
            self.deps.terminal_fn(line)
        else:
            _write_line(self.out, line)

    def _iso_from_mono(self, value) -> str | None:
        if value is None or self._clock is None:
            return None
        try:
            anchor = self._clock.snapshot()
            return datetime.fromtimestamp(
                float(anchor.server) + (float(value) - float(anchor.mono)), CHINA
            ).isoformat(timespec="seconds")
        except Exception:
            return None

    # ---- 信号与输入 ----
    def _on_signal(self, signum, frame) -> None:
        with self._flag_lock:
            if self._signal_num is None:
                self._signal_num = signum
            elif signum == signal.SIGINT and self._signal_num != signal.SIGINT:
                self._signal_num = signum
        self._stop_flag.set()

    def _install_signals(self) -> None:
        if not self.deps.install_signals:
            return
        if threading.current_thread() is not threading.main_thread():
            return
        try:
            self._old_handlers[signal.SIGINT] = signal.getsignal(signal.SIGINT)
            self._old_handlers[signal.SIGTERM] = signal.getsignal(signal.SIGTERM)
            signal.signal(signal.SIGINT, self._on_signal)
            signal.signal(signal.SIGTERM, self._on_signal)
        except Exception:
            self._old_handlers = {}

    def _restore_signals(self) -> None:
        if not self._old_handlers:
            return
        try:
            if threading.current_thread() is threading.main_thread():
                for sig, handler in list(self._old_handlers.items()):
                    signal.signal(sig, handler)
        except Exception:
            pass
        self._old_handlers = {}

    def _in_scheduled_wait(self) -> bool:
        if self._status is None:
            return False
        try:
            return self._status.snapshot().get("state") == "SCHEDULED_WAIT"
        except Exception:
            return False

    def _on_command(self, command: str, eof: bool = False) -> None:
        cmd = (command or "").strip().lower()
        waiting = self._in_scheduled_wait()
        if self.mode == "single":
            if eof or waiting:
                return
            self._enter_requested.set()
            return
        if eof or cmd == "exit":
            reason = "stdin_eof" if eof else "stdin_exit"
            with self._flag_lock:
                if not self._stop_kind:
                    self._stop_kind = reason
            if not self._stop_flag.is_set():
                self._event("stdin_eof" if eof else "exit_requested", {"reason": reason})
            self._stop_flag.set()
            return
        if waiting:
            self._emit("INFO", f"scheduled_wait_ignored_command={cmd or 'unknown'}")
            return
        if cmd == "ack":
            if self._alerts is not None:
                try:
                    self._alerts.ack_all()
                except Exception:
                    pass
            self._emit("INFO", "ack_requested")
            return
        if cmd == "recheck":
            self._recheck_requested.set()
            self._emit("INFO", "recheck_requested")
            return
        if cmd == "start":
            self._start_requested.set()
            self._emit("INFO", "start_requested")
            return
        if cmd == "check_now":
            self._check_now_requested.set()
            self._emit("INFO", "check_now_requested")
            return

    def _poll_stop(self) -> str:
        with self._flag_lock:
            sig = self._signal_num
            kind = self._stop_kind
        if sig == signal.SIGINT:
            return "sigint"
        if sig == signal.SIGTERM:
            return "sigterm"
        if kind:
            return kind
        if self._stop_flag.is_set():
            return "exit_requested"
        return ""

    def _stop_code(self, reason: str) -> int:
        if self.mode == "worker":
            return 2
        if reason == "sigint":
            return 130
        if reason == "sigterm":
            return 0
        return 2

    def _check_stop(self) -> None:
        reason = self._poll_stop()
        if reason:
            self._emit("INFO", f"收到停止指令（{reason}），准备退出")
            raise _StopReq(self._stop_code(reason), reason, None, "STOPPED", None)

    def _consume_enter_ack(self) -> bool:
        if self.mode == "single" and self._enter_requested.is_set():
            self._enter_requested.clear()
            if self._alerts is not None:
                try:
                    self._alerts.ack_all()
                except Exception:
                    pass
            return True
        return False

    # ---- 入口 ----
    def run(self) -> int:
        try:
            state_factory = self.deps.state_factory
            if state_factory is not None:
                self._state = state_factory(self.layout.state_file, self.instance_id)
            else:
                self._state = _resolve("PersistentState").load(self.layout.state_file, self.instance_id)
        except Exception as exc:
            _write_line(self.err, f"[{self.instance_id}] 状态文件读取失败: {type(exc).__name__}")
            return 1
        try:
            if self._state.phase == "done":
                _write_line(self.out, f"[{self.instance_id}] 已完成（约上即停），无需重复启动")
                return 0
        except Exception:
            pass
        lock_factory = self.deps.lock_factory or _resolve("SingleInstanceLock")
        lock = None
        try:
            lock = lock_factory(self.layout.run_lock)
            self._lock = lock
            lock.acquire()
        except Exception as exc:
            _write_line(self.err, f"[{self.instance_id}] 本实例正在运行: {type(exc).__name__}")
            try:
                if lock is not None:
                    lock.release()
            except Exception:
                pass
            return 1
        try:
            result = self._run_session_with_cleanup()
        finally:
            try:
                lock.release()
            except Exception:
                pass
            self._restore_signals()
        return result.exit_code

    def _run_session_with_cleanup(self) -> _Result:
        try:
            result = self._run_session()
        except _StopReq as req:
            result = self._stop_result(req)
        except _PauseReq as preq:
            self._enter_pause(preq)
            result = self._stop_result(_StopReq(
                self._stop_code("paused_exit"), "paused_exit", None, "STOPPED",
                preq.alert_message or preq.detail or preq.reason))
        except _Abort as ab:
            result = self._abort_result(ab)
        except KeyboardInterrupt:
            reason = "sigint"
            result = _Result(self._stop_code(reason), reason, None, "STOPPED", None)
        except Exception as exc:
            result = self._unexpected_result(exc, self._current_stage())
        try:
            self._cleanup(result)
        except Exception:
            pass
        return result

    def _current_stage(self) -> str:
        try:
            if self._status is not None:
                return str(self._status.snapshot().get("state") or "RUNNING")
        except Exception:
            pass
        return "RUNNING"

    def _stop_result(self, req: _StopReq) -> _Result:
        extra = f"（{req.last_error}）" if req.last_error else ""
        self._emit("INFO", f"流程结束：原因={req.reason}，退出码={req.exit_code}{extra}")
        self._event("stop", {"reason": req.reason, "exit_code": req.exit_code})
        return _Result(int(req.exit_code), req.reason, req.failed_stage,
                       req.state or "STOPPED", req.last_error)

    def _abort_result(self, ab: _Abort) -> _Result:
        message = ab.message or ab.last_error or ab.detail or ab.reason
        self._emit("ERROR", f"流程中止：阶段={ab.failed_stage}，原因={ab.reason}，说明={message}")
        if ab.alert and self._alerts is not None:
            try:
                self._alerts.fatal_event(ab.event_id or ab.reason, "strong", message)
            except Exception:
                pass
        self._event("stop", {"reason": ab.reason, "exit_code": ab.exit_code,
                             "failed_stage": ab.failed_stage})
        return _Result(int(ab.exit_code), ab.reason, ab.failed_stage, "STOPPED",
                       ab.last_error or ab.message or ab.detail or ab.reason)

    def _unexpected_result(self, exc: BaseException, stage: str) -> _Result:
        self._emit("ERROR", f"unexpected_error: {type(exc).__name__}")
        if stage in {"SELF_CHECK", "FIRST_SCREEN", "LOGIN", "REGISTRY"}:
            failed_stage = "SELF_CHECK" if stage == "REGISTRY" else stage
        else:
            failed_stage = "RUNNING"
        if self._alerts is not None:
            try:
                self._alerts.fatal_event("unexpected_error", "strong", "运行异常，请检查日志")
            except Exception:
                pass
        self._event("stop", {"reason": "unexpected_error", "exit_code": 1,
                             "failed_stage": failed_stage})
        return _Result(1, "unexpected_error", failed_stage, "STOPPED", type(exc).__name__)

    def _read_prev_status(self, prev_run_id) -> dict | None:
        if not isinstance(prev_run_id, str) or not re.fullmatch(r"[A-Za-z0-9_.-]+", prev_run_id):
            return None
        if prev_run_id in {".", ".."}:
            return None
        path = self.layout.runs_dir / prev_run_id / "status.json"
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return None
        return raw if isinstance(raw, dict) else None

    # ---- 会话装配（§6.1 步骤 3a 的目录/状态发布在资源之前）----
    def _run_session(self) -> _Result:
        now_local = self._now_local()
        planned = _call_compat(
            _resolve("next_release_for_start"), now_local, self.cfg.posts,
            self.cfg.release_overrides, float(self.cfg.pacing.release_window_seconds))
        planned_release = planned[1] if planned else None
        target_post = planned[0] if planned else None
        before_release = self.cfg.pacing.start_mode == "before_release"
        minutes = self.cfg.pacing.start_before_release_minutes or 0
        planned_start_at = None
        if before_release and planned_release is not None:
            planned_start_at = planned_release.at - timedelta(minutes=minutes)
        need_wait = (before_release and planned_start_at is not None
                     and now_local < planned_start_at)

        self._before_release = before_release
        self._planned_release = planned_release if before_release else None
        self._planned_start_at = planned_start_at
        self._target_post = target_post if before_release else None
        self._scheduled_start_iso = _iso_dt(planned_start_at) if before_release else None
        self._scheduled_release_iso = _iso_dt(planned_release.at) if (before_release and planned_release) else None
        self._scheduled_end_emitted = False
        self._prev_phase = self._state.phase
        self._prev_run_id = self._state.data.get("last_run_id")
        self._prev_status = self._read_prev_status(self._prev_run_id)

        initial_state = "SCHEDULED_WAIT" if need_wait else "SELF_CHECK"
        initial_step = "scheduled_wait" if need_wait else "self_check"
        if need_wait:
            initial_detail = _scheduled_detail(now_local, planned_start_at, planned_release, target_post)
        else:
            initial_detail = "启动自检"

        redactor = self.redactor
        evidence_factory = self.deps.evidence_factory or _resolve("RunEvidence")
        evidence = evidence_factory(self.layout, uuid.uuid4().hex, self.instance_id, redactor)
        try:
            evidence.run_id = evidence.dir.name
        except Exception:
            pass
        self._evidence = evidence

        status_factory = self.deps.status_factory or _resolve("StatusPublisher")
        pid = self._pid() or None
        status = status_factory(
            evidence.status_path,
            run_id=evidence.run_id,
            instance_id=self.instance_id,
            start_mode=self.cfg.pacing.start_mode,
            scheduled_start_at=self._scheduled_start_iso,
            scheduled_release_at=self._scheduled_release_iso,
            initial_state=initial_state,
            step=initial_step,
            detail=initial_detail,
            posts=self.cfg.posts,
            target_post=self._target_post,
            member_count=len(self.cfg.members),
            probe_warnings=list(self.cfg.probe_warnings),
            pid=pid,
            process_create_time=self._process_create_time(),
            redactor=redactor,
            heartbeat_seconds=self.deps.heartbeat_seconds,
            log_fn=evidence.log if hasattr(evidence, "log") else None,
        )
        self._status = status
        if before_release and self._scheduled_release_iso:
            try:
                status.update(next_release_at=self._scheduled_release_iso,
                              next_release_post=self._target_post)
            except Exception:
                pass
        if need_wait:
            try:
                status.update(detail=initial_detail)
            except Exception:
                pass
            self._event("scheduled_wait_start", {
                "scheduled_start_at": self._scheduled_start_iso,
                "scheduled_release_at": self._scheduled_release_iso,
                "target_post": self._target_post,
            })
            self._emit("INFO", f"计划等待：目标领馆={self._target_post}，目标放号={self._scheduled_release_iso}，计划自动启动={self._scheduled_start_iso}")
        self._start_io()
        if need_wait:
            return self._run_stages("SCHEDULED_WAIT", {})
        return self._run_stages("SELF_CHECK", {})

    def _start_io(self) -> None:
        try:
            self._night = bool(_resolve("in_night")(self._now_local(), self.cfg.pacing.night_rest))
        except Exception:
            self._night = False
        alerts_factory = self.deps.alerts_factory or _resolve("AlertWorker")
        self._alerts = alerts_factory(
            self.instance_id,
            runtime=self.cfg.runtime,
            notify_fn=self.deps.notify_fn,
            log_fn=self._evidence.log if self._evidence is not None else None,
            event_fn=self._event,
            terminal_fn=self.deps.terminal_fn or self._terminal_line,
            is_night=self._night_now,
            mono=self._mono,
            sleep=self._sleep,
        )
        input_factory = self.deps.input_factory or _resolve("InputPort")
        stream = self.deps.stdin if self.deps.stdin is not None else sys.stdin
        # 管理台启动的 worker 忽略 stdin EOF（管理台重启不应中断运行中的守候/人机验证）
        ignore_eof = os.environ.get("USVISA_WORKER_IGNORE_STDIN_EOF") == "1"
        self._input = _call_compat(input_factory, self.mode, self._on_command, stream=stream,
                                   log_fn=self._emit, ignore_eof=ignore_eof)
        self._install_signals()
        if self._status is not None:
            try:
                self._status.update(night_rest_active=self._night)
            except Exception:
                pass

    def _night_now(self) -> bool:
        return bool(self._night)

    # ---- 阶段调度 ----
    def _run_stages(self, stage: str, ctx: dict | None) -> _Result:
        ctx = dict(ctx or {})
        handlers = {
            "SCHEDULED_WAIT": self._step_scheduled_wait,
            "SELF_CHECK": self._step_self_check,
            "FIRST_SCREEN": self._step_first_screen,
            "LOGIN": self._step_login,
            "RECOVERY": self._step_recovery,
            "WAITING_START": self._step_waiting_start,
            "WATCH": self._step_watch,
            "FAST_READ": self._step_fast_read,
            "MANUAL": self._step_manual,
            "PAUSED": lambda c: self._step_paused(c.get("_req"), c),
        }
        stage_label = stage
        while True:
            if stage == "DONE":
                if not self._done_emitted:
                    self._done_emitted = True
                    self._event("done", {})
                    self._emit("INFO", "done")
                return _Result(0, "done", None, "DONE", None)
            handler = handlers.get(stage)
            if handler is None:
                return _Result(1, "unexpected_error", "RUNNING", "STOPPED", "unknown_stage")
            stage_label = stage
            try:
                nxt_stage, nxt_ctx = handler(ctx)
                if not isinstance(nxt_stage, str):
                    raise RuntimeError("stage_handler_invalid")
                stage = nxt_stage
                ctx = dict(nxt_ctx or {})
            except _StopReq as req:
                return self._stop_result(req)
            except _PauseReq as preq:
                stage = "PAUSED"
                ctx = {"_req": preq}
            except _Abort as ab:
                return self._abort_result(ab)
            except Exception as exc:
                return self._unexpected_result(exc, stage_label)

    # ---- §6.1 步骤 3b：计划等待（仅本地墙钟 + 心跳 + 锁）----
    def _step_scheduled_wait(self, ctx):
        planned = self._planned_start_at
        if planned is None:
            return ("SELF_CHECK", {})
        interval = float(self.deps.scheduled_wait_interval)
        throttle = min(0.5, max(0.05, interval))

        def on_tick(now):
            now_mono = self._mono()
            if now_mono - self._last_scheduled_detail_mono >= throttle:
                self._last_scheduled_detail_mono = now_mono
                if self._status is not None:
                    self._status.update(detail=_scheduled_detail(
                        now, planned, self._planned_release, self._target_post))

        reason = wait_for_planned_start(
            planned,
            now_local=self._now_local,
            sleep=self._sleep,
            should_stop=self._poll_stop,
            on_tick=on_tick,
            interval=interval,
        )
        end_data = {
            "scheduled_start_at": self._scheduled_start_iso,
            "scheduled_release_at": self._scheduled_release_iso,
            "target_post": self._target_post,
        }
        if reason != "reached":
            end_data["stopped_reason"] = reason
            self._event("scheduled_wait_end", end_data)
            self._emit("INFO", f"scheduled_wait_stopped reason={reason}")
            self._scheduled_end_emitted = True
            raise _StopReq(self._stop_code(reason), reason, None, "STOPPED", None)
        now_local = self._now_local()
        late = max(0.0, (now_local - planned).total_seconds())
        end_data["late_by_seconds"] = round(late, 3)
        end_data["actual_at"] = _iso_dt(now_local)
        self._event("scheduled_wait_end", end_data)
        self._emit("INFO", f"计划等待结束：已到达计划启动时间（{self._scheduled_start_iso}），进入启动自检")
        self._scheduled_end_emitted = True
        if self._status is not None:
            self._status.set_state("SELF_CHECK", step="self_check", detail="启动自检")
        return ("SELF_CHECK", {})

    # ---- §6.1 自检 ----
    def _step_self_check(self, ctx):
        if (self._before_release and not self._scheduled_end_emitted
                and self._planned_start_at is not None):
            now_local = self._now_local()
            late = max(0.0, (now_local - self._planned_start_at).total_seconds())
            self._event("scheduled_wait_end", {
                "scheduled_start_at": self._scheduled_start_iso,
                "scheduled_release_at": self._scheduled_release_iso,
                "target_post": self._target_post,
                "late_by_seconds": round(late, 3),
                "actual_at": _iso_dt(now_local),
            })
            self._scheduled_end_emitted = True

        try:
            self.layout.prepare()
        except Exception as exc:
            raise _Abort(1, "state_write_failed", "SELF_CHECK", type(exc).__name__,
                         last_error="状态目录准备失败", message="状态目录准备失败",
                         event_id="state_write_failed")
        if self._status is not None:
            self._status.set_state("SELF_CHECK", step="self_check", detail="启动自检")
        self._event("self_check", {})

        # 持久化状态（失败按 state_write_failed / config_state_mismatch）
        try:
            self._state.set_last_run(self._evidence.run_id)
            mismatch = _call_compat(
                _resolve("bootstrap_or_compare"), self._state, self.cfg, self._now_iso())
            if mismatch:
                if mismatch == "config_state_mismatch":
                    msg = "配置与状态不一致，请人工核对后重启"
                else:
                    msg = "状态写入失败"
                raise _Abort(1, mismatch, "SELF_CHECK", mismatch,
                             last_error=msg, message=msg, event_id=mismatch)
            set_fp = getattr(self._state, "set_account_fingerprint", None)
            if callable(set_fp):
                set_fp(self.cfg.account_fp)
            save = getattr(self._state, "save", None)
            if callable(save):
                save()
        except _Abort:
            raise
        except Exception as exc:
            raise _Abort(1, "state_write_failed", "SELF_CHECK", type(exc).__name__,
                         last_error="状态写入失败", message="状态写入失败",
                         event_id="state_write_failed")

        try:
            return self._self_check_resources()
        except (_Abort, _StopReq, _PauseReq):
            raise
        except Exception as exc:
            self._emit("ERROR", f"self_check_failed: {type(exc).__name__}")
            raise _Abort(1, "self_check_failed", "SELF_CHECK", type(exc).__name__,
                         last_error="启动自检失败",
                         message="启动自检失败，未打开浏览器，请检查日志",
                         event_id="self_check_failed")

    def _safe_stop_relay(self) -> None:
        if self._relay is not None:
            try:
                self._relay.stop()
            except Exception:
                pass
            if self._status is not None:
                try:
                    self._status.update(relay_alive=False)
                except Exception:
                    pass

    def _self_check_resources(self):
        cfg = self.cfg
        deps = self.deps
        self._check_stop()
        self._stage("启动自检：检查 Chrome 是否可用")

        # 4 Chrome 可用性
        avail_fn = deps.chrome_available_fn or _resolve("chrome_available")
        avail = False
        try:
            avail = bool(avail_fn())
        except Exception:
            avail = False
        if not avail:
            raise _Abort(1, "self_check_failed", "SELF_CHECK", "chrome_unavailable",
                         last_error="启动自检失败：Chrome 不可用",
                         message="启动自检失败：Chrome 不可用",
                         event_id="self_check_failed")
        self._stage("启动自检：Chrome 可用，清理残留浏览器并检查 profile 锁")

        # 5 清理残留自有 Chrome
        cleanup_fn = deps.cleanup_owned_chrome_fn or _resolve("cleanup_owned_chrome")
        try:
            removed = cleanup_fn(self.workdir)
            if removed:
                self._emit("INFO", f"owned_chrome_cleaned count={removed}")
        except Exception as exc:
            self._emit("WARNING", f"cleanup_owned_chrome_failed: {type(exc).__name__}")

        # 6 profile 锁
        profile_path_fn = deps.profile_path_fn or _resolve("profile_path")
        cleanup_profiles_fn = deps.cleanup_stale_profiles_fn or _resolve("cleanup_stale_fresh_profiles")
        if cfg.profile_mode == "fresh":
            try:
                cleanup_profiles_fn(self.layout, keep_run_dir=self._evidence.dir)
            except Exception as exc:
                self._emit("WARNING", f"cleanup_stale_profiles_failed: {type(exc).__name__}")
            profile = profile_path_fn(self.layout, "fresh", fresh_profile_dir=self._evidence.dir / "profile")
        else:
            profile = profile_path_fn(self.layout, cfg.profile_mode)
        self._profile = profile
        check_fn = deps.check_profile_lock_fn or _resolve("check_profile_lock")
        try:
            _call_compat(check_fn, profile, workdir=self.workdir)
        except Exception as exc:
            raise _Abort(1, "self_check_failed", "SELF_CHECK", "profile_occupied",
                         last_error="启动自检失败：profile 已被占用",
                         message="启动自检失败：profile 已被占用",
                         event_id="self_check_failed")

        # 7 防休眠
        self._check_stop()
        caff_factory = deps.caffeinate_factory or _resolve("Caffeinate")
        try:
            power = caff_factory(owner_pid=self._pid())
        except Exception as exc:
            raise _Abort(1, "self_check_failed", "SELF_CHECK", f"caffeinate_start_failed:{type(exc).__name__}",
                         last_error="启动自检失败：防休眠启动失败",
                         message="启动自检失败：防休眠启动失败",
                         event_id="self_check_failed")
        self._power = power
        try:
            check = power.start()
        except Exception as exc:
            raise _Abort(1, "self_check_failed", "SELF_CHECK", f"caffeinate_start_failed:{type(exc).__name__}",
                         last_error="启动自检失败：防休眠启动失败",
                         message="启动自检失败：防休眠启动失败",
                         event_id="self_check_failed")
        if check is None or not getattr(check, "ok", False):
            detail = getattr(check, "detail", "") or "caffeinate_start_failed"
            raise _Abort(1, "self_check_failed", "SELF_CHECK", detail,
                         last_error="启动自检失败：防休眠启动失败",
                         message="启动自检失败：防休眠启动失败",
                         event_id="self_check_failed")
        self._caffeinate_ok = True
        if self._status is not None:
            try:
                self._status.update(caffeinate_pid=getattr(power, "pid", None), caffeinate_ok=True)
            except Exception:
                pass
        if getattr(check, "degraded", False):
            self._caffeinate_degraded_logged = True
            self._emit("WARNING", "caffeinate_assertion=degraded")
        self._stage("启动自检：防休眠已启动，准备启动本地代理")

        # 8 Relay
        relay_factory = deps.relay_factory or _resolve("Relay")
        relay = relay_factory(cfg.proxy.host, cfg.proxy.port, cfg.proxy.user,
                              cfg.proxy.password, cfg.proxy.via_socks)
        self._relay = relay
        port = relay.start(port=0)
        if self._status is not None:
            try:
                self._status.update(relay_alive=True)
            except Exception:
                pass
        mode_label = "每次启动新会话" if cfg.proxy.session == "per_run" else f"固定会话({cfg.proxy.fixed_session})"
        self._stage(
            f"代理已启动：本地转发 127.0.0.1:{port} -> 上游 {cfg.proxy.server}"
            f"（策略：{mode_label}，会话 ID：{cfg.proxy.sid}，单次最长 {cfg.proxy.max_session_minutes} 分钟），正在采样出口 IP…"
        )

        # 9 出口启动自检
        self._check_stop()
        startup_fn = deps.startup_check_fn or _resolve("startup_check")
        sc_kwargs = {"sleep": self._sleep, "mono": self._mono}
        if deps.probe_fn is not None:
            sc_kwargs["probe"] = deps.probe_fn
        try:
            se = _call_compat(startup_fn, relay, cfg.proxy.expected_ip,
                              cfg.proxy.lifetime_minutes, **sc_kwargs)
            if se is None:
                raise RuntimeError("startup_check_none")
        except Exception as exc:
            self._safe_stop_relay()
            self._emit("ERROR", f"egress_startup_failed: {type(exc).__name__}")
            raise _Abort(1, "self_check_failed", "SELF_CHECK", "egress_startup_failed",
                         last_error="启动自检失败：代理出口自检失败，未打开浏览器",
                         message="启动自检失败：代理出口自检失败，未打开浏览器",
                         event_id="self_check_failed")
        initial_ip = getattr(se, "initial_ip", None)
        expected_ip = getattr(se, "expected_ip", cfg.proxy.expected_ip)
        country = getattr(se, "country", None)
        samples = list(getattr(se, "samples", []) or [])
        session_start_mono = getattr(se, "session_start_mono", None)
        if session_start_mono is None:
            session_start_mono = self._mono()
        self._egress_country = country
        if self._status is not None:
            try:
                valid_until = None
                if session_start_mono is not None:
                    valid_until = self._iso_from_mono(
                        float(session_start_mono) + float(cfg.proxy.lifetime_minutes) * 60.0)
                self._status.update(
                    initial_egress_ip=initial_ip, expected_egress_ip=expected_ip,
                    egress_ip=initial_ip, egress_country=country,
                    egress_state="verified",
                    egress_checked_at=self._iso_from_mono(session_start_mono),
                    egress_valid_until=valid_until,
                )
            except Exception:
                pass
        want_country = str(getattr(cfg.proxy, "country", "") or "").lower()
        if country and want_country and str(country).lower() != want_country:
            self._emit("WARNING", f"egress_country_mismatch expected={want_country} got={country}")
        self._stage(
            f"代理出口 IP 已确认：{initial_ip}（地区：{country or '未知'}，两次采样一致，本次运行全程锁定该 IP）"
        )

        # 10 时钟估算（仅经本实例同一代理的 Date 头）
        clock_factory = deps.clock_factory or _resolve("Clock")
        clock = None
        accepted = None
        try:
            clock, accepted = _call_compat(
                clock_factory.from_samples, samples,
                mono_fn=self._mono, wall_fn=self._wall)
        except Exception as exc:
            clock = None
            self._emit("ERROR", f"clock_estimate_failed: {type(exc).__name__}")
        if clock is None or (accepted is not None and len(accepted) == 0):
            self._safe_stop_relay()
            raise _Abort(1, "self_check_failed", "SELF_CHECK", "clock_estimate_failed",
                         last_error="无法完成时钟偏移估算",
                         message="启动自检失败：无法完成时钟偏移估算",
                         event_id="self_check_failed")
        self._clock = clock
        try:
            anchor = clock.snapshot()
            offset_ms = round(float(getattr(anchor, "wall_offset", 0.0)) * 1000.0, 1)
            uncertainty_ms = round(float(getattr(anchor, "uncertainty", 0.0)) * 1000.0, 1)
        except Exception:
            offset_ms = 0.0
            uncertainty_ms = 0.0
        if abs(offset_ms) > 2000.0:
            self._emit("WARNING", f"clock_offset_large offset_ms={offset_ms}")
        if self._status is not None:
            try:
                self._status.update(clock_offset_ms=offset_ms, clock_uncertainty_ms=uncertainty_ms)
            except Exception:
                pass
        try:
            anchor = clock.snapshot()
            self._event("clock_anchor", {
                "offset_ms": offset_ms, "uncertainty_ms": uncertainty_ms,
                "server_time": _iso_dt(datetime.fromtimestamp(float(anchor.server), CHINA)),
            })
        except Exception:
            self._event("clock_anchor", {"offset_ms": offset_ms, "uncertainty_ms": uncertainty_ms})
        self._stage(f"启动自检：时钟锚定完成（偏移 {offset_ms:+.1f} ms，不确定度 ±{uncertainty_ms:.1f} ms）")

        # 11 跨实例活动登记
        self._check_stop()
        registry_factory = deps.registry_factory or _resolve("ActiveRegistry")
        claim_factory = deps.claim_factory or _resolve("Claim")
        try:
            registry = registry_factory(self.active_dir)
            member_fps = tuple(_resolve("member_fingerprint")(name) for name in cfg.names)
            claim = claim_factory(
                instance_id=self.instance_id,
                pid=self._pid(),
                process_create_time=self._process_create_time(),
                account_fp=cfg.account_fp,
                member_fps=member_fps,
                proxy_session_fp=cfg.proxy.session_fingerprint(),
                egress_ip=initial_ip,
                workdir_real=str(_resolve("safe_realpath")(self.workdir)),
            )
            registry.register(claim)
        except Exception as exc:
            self._safe_stop_relay()
            conflict_cls = _resolve("RegistryConflict")
            is_conflict = False
            try:
                if isinstance(conflict_cls, type) and isinstance(exc, conflict_cls):
                    is_conflict = True
            except Exception:
                is_conflict = False
            if not is_conflict and hasattr(exc, "kind") and hasattr(exc, "instance_id"):
                is_conflict = True
            if is_conflict:
                kind = getattr(exc, "kind", "unknown")
                other = getattr(exc, "instance_id", "unknown")
                msg = f"活动登记冲突（{kind}: {other}）"
                self._event("registry_conflict", {"kind": kind, "instance_id": other})
                raise _Abort(1, "registry_conflict", "REGISTRY", str(kind),
                             last_error=msg, message=msg, event_id="registry_conflict")
            self._emit("ERROR", f"registry_error: {type(exc).__name__}")
            self._event("registry_error", {"error": type(exc).__name__})
            raise _Abort(1, "registry_error", "REGISTRY", type(exc).__name__,
                         last_error="活动登记失败", message="活动登记失败",
                         event_id="registry_error")
        self._registry = registry
        self._claim = claim
        self._registered = True
        try:
            workdir_real = getattr(claim, "workdir_real", str(self.workdir))
        except Exception:
            workdir_real = str(self.workdir)
        self._event("instance_registered", {"egress_ip": initial_ip, "workdir_real": workdir_real})
        self._stage("启动自检：跨实例活动登记完成")

        # 12 读取调度状态 + 恢复来源判定
        store_factory = deps.release_store_factory or _resolve("ReleaseStateStore")
        try:
            store = store_factory(self.layout.release_state_file)
        except ReleaseStateCorrupt:
            raise _Abort(1, "release_state_corrupt", "SELF_CHECK", "release_state_corrupt",
                         last_error="调度状态损坏",
                         message="启动自检失败：调度状态损坏",
                         event_id="release_state_corrupt")
        except (StateError, ReleaseStateIOError) as exc:
            raise _Abort(1, "release_state_io_error", "SELF_CHECK", "release_state_io_error",
                         last_error="调度状态读取失败",
                         message="启动自检失败：调度状态读取失败",
                         event_id="release_state_io_error")
        self._store = store
        try:
            windows_count = len(getattr(store, "windows", {}) or {})
        except Exception:
            windows_count = 0
        self._event("release_state_loaded", {"windows": windows_count})

        prev_state = self._prev_status.get("state") if isinstance(self._prev_status, dict) else None
        prev_manual_since = self._prev_status.get("manual_since") if isinstance(self._prev_status, dict) else None
        resume_event = (
            self._prev_phase == "paused"
            or prev_state in {"PAUSED", "MANUAL_WAIT"}
            or bool(prev_manual_since)
        )
        resume_source = "restart_from_pause" if resume_event else "fresh_start"
        pause_started_wall = None
        if isinstance(self._prev_status, dict):
            pause_started_wall = self._prev_status.get("manual_since") or self._prev_status.get("updated_at")
        resume_at_wall = self._now_iso()
        self._resume_source = resume_source
        self._pause_started_wall = pause_started_wall
        self._resume_at_wall = resume_at_wall
        self._event("resume_detected", {"resume_event": bool(resume_event), "resume_source": resume_source})

        # 13 出口监控 / 预算 / Chrome / 组件
        self._egress_lock = threading.Lock()
        monitor_factory = deps.monitor_factory or _resolve("EgressMonitor")
        mon_kwargs = {
            "interval": float(deps.probe_interval if deps.probe_interval is not None else 15.0),
            "max_age": float(deps.probe_max_age if deps.probe_max_age is not None else 85.0),
            "on_change": self._on_egress_change,
            "evidence": self._evidence,
        }
        if deps.probe_fn is not None:
            mon_kwargs["probe"] = deps.probe_fn
        try:
            monitor = monitor_factory(relay, clock, expected_ip, initial_ip,
                                      self._egress_lock, **mon_kwargs)
            self._monitor = monitor
            monitor.start()
        except Exception as exc:
            self._emit("ERROR", f"egress_monitor_start_failed: {type(exc).__name__}")
            raise _Abort(1, "self_check_failed", "SELF_CHECK", "egress_monitor_start_failed",
                         last_error="启动自检失败：出口监控启动失败",
                         message="启动自检失败：出口监控启动失败",
                         event_id="self_check_failed")
        guard_factory = deps.guard_factory or _resolve("PageGuard")
        self._guard = guard_factory(relay, monitor, sleep_detected=self._on_sleep_detected)

        try:
            self._evidence.cleanup_old(cfg.runtime.evidence_retention_days, keep_current=True)
        except Exception:
            pass

        budget_factory = deps.budget_factory or _resolve("Budget")
        self._budget = budget_factory(
            session_start_mono, cfg.proxy.max_session_minutes, cfg.proxy.lifetime_minutes,
            posts=cfg.posts, overrides=cfg.release_overrides,
            window_seconds=float(cfg.pacing.release_window_seconds),
            ready_lead_minutes=cfg.pacing.ready_lead_minutes,
        )

        launcher_factory = deps.chrome_launcher_factory or _resolve("ChromeLauncher")
        if deps.chrome_bin is not None:
            launcher = _call_compat(launcher_factory, chrome_bin=deps.chrome_bin)
        else:
            launcher = launcher_factory()
        launch_kwargs = {"guard": self._guard, "clock": self._clock}
        if deps.chrome_bin is not None:
            launch_kwargs["chrome_bin"] = deps.chrome_bin
        try:
            session = _call_compat(launcher.launch, self._profile, port, **launch_kwargs)
            if session is None:
                raise RuntimeError("chrome_session_none")
        except _Abort:
            raise
        except Exception as exc:
            self._emit("ERROR", f"chrome_launch_failed: {type(exc).__name__}")
            raise _Abort(1, "self_check_failed", "SELF_CHECK",
                         f"chrome_launch_failed:{type(exc).__name__}",
                         last_error="启动自检失败：浏览器启动失败",
                         message="启动自检失败：浏览器启动失败",
                         event_id="self_check_failed")
        self._chrome = session
        self._page = getattr(session, "page", None)
        if self._status is not None:
            try:
                self._status.update(chrome_pid=getattr(session, "pid", None), chrome_running=True)
            except Exception:
                pass
        self._stage(f"启动自检：Chrome 浏览器已启动（PID {getattr(session, 'pid', None)}）")
        applied_tz = None
        apply_tz = getattr(self._page, "apply_timezone", None)
        if callable(apply_tz):
            try:
                applied_tz = apply_tz(country or cfg.proxy.country)
            except Exception:
                applied_tz = None
        install_dlg = getattr(self._page, "install_dialog_handler", None)
        if callable(install_dlg):
            dlg_ok = False
            try:
                dlg_ok = bool(install_dlg(self._emit))
            except Exception:
                dlg_ok = False
            self._emit("INFO", f"启动自检：浏览器原生弹窗自动处理{'已启用' if dlg_ok else '未启用'}")
        fp_fn = getattr(self._page, "env_fingerprint", None)
        fp = {}
        if callable(fp_fn):
            try:
                fp = fp_fn() or {}
            except Exception:
                fp = {}
        product = fp.get("product") or "Chrome"
        tz_text = applied_tz or fp.get("timezone") or "系统默认"
        self._emit(
            "INFO",
            f"环境指纹：{product}，时区={tz_text}，语言=zh-CN，出口 IP={initial_ip}（{country or '未知'}），时钟不确定度=±{uncertainty_ms:.0f}ms",
        )

        scheduler_factory = deps.scheduler_factory or _resolve("Scheduler")
        scheduler = scheduler_factory(
            cfg, self._clock, store, self._page, guard=self._guard, state=self._state,
            event_fn=self._event, log_fn=self._emit, mono=self._mono,
        )
        self._scheduler = scheduler
        self._tracker = getattr(scheduler, "tracker", None)
        set_resume = getattr(scheduler, "set_resume", None)
        if callable(set_resume):
            _call_compat(set_resume, resume_source,
                         pause_started_wall=pause_started_wall, resume_at_wall=resume_at_wall)

        if cfg.reschedule_enabled:
            adapter_factory = deps.adapter_factory or _resolve("ProbeConfiguredAdapter")
            obs_adapter = ((cfg.probes.get(2) or {}).get("observations") or {}).get("adapter")
            try:
                self._adapter = adapter_factory(obs_adapter)
            except Exception as exc:
                raise _Abort(1, "self_check_failed", "SELF_CHECK", "reschedule_adapter_invalid",
                             last_error="启动自检失败：改签适配器无效",
                             message="启动自检失败：改签适配器无效",
                             event_id="self_check_failed")
        else:
            self._adapter = None

        login_factory = deps.login_factory or _resolve("LoginMachine")
        self._login = login_factory(
            self._page, cfg, event_fn=self._event, log_fn=self._emit,
            mono=self._mono, sleep=self._sleep,
        )
        manual_factory = deps.manual_factory or _resolve("ManualController")
        self._manual = manual_factory(
            cfg, self._page, status=self._status, alerts=self._alerts, evidence=self._evidence,
            clock=self._clock, mono=self._mono, sleep=self._sleep,
            event_fn=self._event, log_fn=self._emit,
        )
        booker_factory = deps.booker_factory or _resolve("Booker")
        self._booker = booker_factory(
            cfg, self._state, self._clock, self._page, run_id=self._evidence.run_id,
            evidence=self._evidence, alerts=self._alerts, status=self._status,
            scheduler=scheduler, adapter=self._adapter, guard=self._guard,
            mono=self._mono, sleep=self._sleep, event_fn=self._event, log_fn=self._emit,
            now_iso_fn=self._now_iso, tick_cb=self._verify_tick,
        )

        self._last_wall = self._wall()
        self._last_mono = self._mono()
        self._last_caffeinate_check_mono = self._last_mono
        self._update_route_status()
        self._refresh_status()
        self._stage("启动自检全部通过，准备打开预约站首屏")
        return ("FIRST_SCREEN", {})

    # ---- §8.4 首屏 ----
    def _step_first_screen(self, ctx):
        self._check_stop()
        now = self._mono()
        greq = self._guards_tick(now)
        if greq is not None:
            raise greq
        self._refresh_status()
        if self._status is not None:
            self._status.set_state("FIRST_SCREEN", step="first_screen",
                                   detail="加载预约站页面中（首屏检查）…",
                                   manual_since=None, manual_reason=None)
        self._stage("[程序] 首屏检查：正在通过代理打开预约站登录页…")
        rule = self._scheduler.rule_for(self.cfg.posts[0])
        nav = None
        try:
            nav = _call_compat(self._page.get, browser_mod.SIGNIN_URL, "signin", rule=rule,
                               deadline=self.deps.first_screen_deadline)
        except PageNetworkError as exc:
            kind = str(getattr(exc, "kind", "") or "")
            if kind in BLOCKED_KINDS:
                raise _Abort(1, "first_screen_blocked", "FIRST_SCREEN", kind,
                             last_error=BLOCKED_MESSAGE, message=BLOCKED_MESSAGE,
                             event_id="first_screen_blocked")
            raise _Abort(1, "first_screen_network_error", "FIRST_SCREEN", kind,
                         last_error=NETWORK_MESSAGE, message=NETWORK_MESSAGE,
                         event_id="first_screen_network_error")
        except egress_mod.BreakerError as exc:
            raise self._pause_from_breaker(exc)
        except Exception as exc:
            raise _Abort(1, "first_screen_network_error", "FIRST_SCREEN", type(exc).__name__,
                         last_error=NETWORK_MESSAGE, message=NETWORK_MESSAGE,
                         event_id="first_screen_network_error")
        if nav is None:
            raise _Abort(1, "first_screen_network_error", "FIRST_SCREEN", "no_nav",
                         last_error=NETWORK_MESSAGE, message=NETWORK_MESSAGE,
                         event_id="first_screen_network_error")
        kind = str(getattr(nav, "kind", "") or "")
        page_kind = getattr(nav, "page_kind", None)
        new_doc = bool(getattr(nav, "new_document", False))
        self._event("first_screen", {"kind": kind, "page_kind": page_kind, "new_document": new_doc})
        self._stage(f"首屏检查完成：导航结果={kind}，页面类型={page_kind or '未知'}")
        if kind == "ready" and new_doc and page_kind in {"sign_in", "signed_in"}:
            return ("LOGIN", {})
        if kind == "ready_other" and new_doc:
            return ("LOGIN", {})
        if kind in {"challenge", "site_challenge"}:
            self._manual.enter("first_screen_challenge", "首屏安全验证，需要人工完成")
            return ("MANUAL", {"stage": "first_screen"})
        if kind in BLOCKED_KINDS:
            raise _Abort(1, "first_screen_blocked", "FIRST_SCREEN", kind,
                         last_error=BLOCKED_MESSAGE, message=BLOCKED_MESSAGE,
                         event_id="first_screen_blocked")
        raise _Abort(1, "first_screen_network_error", "FIRST_SCREEN", kind or "unobserved",
                     last_error=NETWORK_MESSAGE, message=NETWORK_MESSAGE,
                     event_id="first_screen_network_error")

    # ---- §16.1 登录 ----
    def _login_fatal(self, reason: str, detail: str = "") -> None:
        reason = reason or "first_screen_network_error"
        if reason == "first_screen_blocked":
            raise _Abort(1, reason, "FIRST_SCREEN", detail,
                         last_error=BLOCKED_MESSAGE, message=BLOCKED_MESSAGE,
                         event_id="first_screen_blocked")
        if reason.startswith("first_screen"):
            raise _Abort(1, "first_screen_network_error", "FIRST_SCREEN", detail,
                         last_error=NETWORK_MESSAGE, message=NETWORK_MESSAGE,
                         event_id="first_screen_network_error")
        raise _Abort(1, reason, "LOGIN", detail,
                     last_error="登录失败，请重试启动", message="登录失败，请重试启动",
                     event_id=reason)

    def _unwrap_login(self, raw):
        sample = None
        node = raw
        outcome = None
        for _ in range(max(1, int(self.deps.max_unwrap))):
            if node is None:
                break
            if hasattr(node, "outcome"):
                if getattr(node, "sample", None) is not None:
                    sample = node.sample
                node = getattr(node, "outcome", None)
                continue
            if hasattr(node, "kind"):
                outcome = node
                break
            break
        if sample is None and raw is not None:
            cand = getattr(raw, "sample", None)
            if isinstance(cand, dict):
                sample = cand
        return outcome, sample

    def _step_login(self, ctx):
        if self._status is not None:
            self._status.set_state("LOGIN", step="login", detail="登录中",
                                   manual_since=None, manual_reason=None)
        self._stage("登录阶段：正在检查登录页状态…")
        while True:
            self._check_stop()
            now = self._mono()
            greq = self._guards_tick(now)
            if greq is not None:
                raise greq
            self._refresh_status()
            self._consume_enter_ack()
            try:
                if self._login_resume_sample is not None:
                    sample = self._login_resume_sample
                    self._login_resume_sample = None
                    raw = _call_compat(self._login.resume, sample, now=now)
                else:
                    raw = _call_compat(self._login.step, now=now)
            except egress_mod.BreakerError as exc:
                raise self._pause_from_breaker(exc)
            outcome, _sample = self._unwrap_login(raw)
            if outcome is None:
                self._sleep(self.deps.poll_sleep)
                continue
            kind = str(getattr(outcome, "kind", "") or "")
            reason = str(getattr(outcome, "reason", "") or "")
            detail = str(getattr(outcome, "detail", "") or "")
            self._event("login_step", {"outcome": kind, "reason": reason})
            if kind in {"wait", "continue", ""}:
                if self._status is not None:
                    self._status.update(step="login", detail=detail or "登录中")
                if detail:
                    self._step_once(f"login_wait:{detail}", f"登录进展：{detail}")
                self._sleep(self.deps.poll_sleep)
                continue
            if kind == "authenticated":
                self._last_step_key = None
                self._stage("登录成功：已进入预约系统，准备进行状态恢复核对")
                return ("RECOVERY", {})
            if kind == "manual":
                self._manual.enter(reason or "challenge", detail, release=self._active_release_obj())
                return ("MANUAL", {"stage": "login"})
            if kind == "pause":
                raise _PauseReq(reason or "login_paused", detail,
                                level=str(getattr(outcome, "level", "") or "strong"),
                                policy=str(getattr(outcome, "policy", "") or "EXIT_ONLY"),
                                failed_stage="LOGIN")
            if kind == "fatal":
                self._login_fatal(reason or "first_screen_network_error", detail)
            self._sleep(self.deps.poll_sleep)

    # ---- 恢复 ----
    def _active_release_obj(self) -> Release | None:
        try:
            active = self._scheduler.active_release(self._clock.now_lb())
            return active[1] if active else None
        except Exception:
            return None

    def _release_obj(self, post, iso) -> Release | None:
        if not post or not iso:
            return None
        dt = None
        try:
            dt = datetime.fromisoformat(str(iso))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=CHINA)
            dt = dt.astimezone(CHINA)
        except Exception:
            return None
        try:
            active = self._scheduler.active_release(self._clock.now_lb())
            if active and active[0] == post and _iso_dt(active[1].at) == iso:
                return active[1]
        except Exception:
            pass
        try:
            rel = self._scheduler._release_for(post, dt)
            if rel is not None and _iso_dt(rel.at) == iso:
                return rel
        except Exception:
            pass
        return Release(at=dt, post=post, window_seconds=float(self.cfg.pacing.release_window_seconds))

    def _step_recovery(self, ctx):
        if self._status is not None:
            self._status.set_state("RECOVERY", step="recovery", detail="恢复核对",
                                   manual_since=None, manual_reason=None)
        self._stage("恢复核对：正在检查当前账号是否已有预约或未完成提交…")
        self._check_stop()
        now = self._mono()
        greq = self._guards_tick(now)
        if greq is not None:
            raise greq
        self._refresh_status()
        self._consume_enter_ack()
        rule = self._scheduler.rule_for(self.cfg.posts[0])

        def active_fn():
            return self._scheduler.active_release(self._clock.now_lb())

        try:
            outcome = _call_compat(
                self._booker.recover, active_window_fn=active_fn,
                adapter=self._adapter, rule=rule)
        except egress_mod.BreakerError as exc:
            raise self._pause_from_breaker(exc)
        nxt = self._handle_recovery_outcome(outcome, "recovery")
        if nxt is not None:
            return nxt
        try:
            self._scheduler.rotation_index = 0
        except Exception:
            pass
        resume_event = bool(getattr(self._scheduler, "resume_event", False))
        if resume_event:
            dec = self._call_recover_window()
            nxt = self._apply_recovery_decision(dec, "recovery")
            if nxt is not None:
                return nxt
        self._mark_watching()
        self._update_route_status()
        self._stage("恢复核对完成：当前无冲突预约，准备进入守候阶段")
        if self.cfg.manual_start:
            return ("WAITING_START", {})
        return ("WATCH", {})

    def _call_recover_window(self) -> RecoveryDecision:
        resume_at = self._resume_at_wall or self._now_iso()
        pending = bool(self._state.data.get("pending_intent"))
        dec = _call_compat(
            self._scheduler.recover_window_state, self._resume_source,
            self._pause_started_wall, resume_at, self._clock.now_lb(), self._mono(),
            pending_intent=pending)
        self._resume_at_wall = resume_at
        return dec

    def _apply_missed(self, dec) -> None:
        entries = list(getattr(dec, "missed", []) or [])
        new_items = []
        for item in entries:
            if not isinstance(item, dict):
                continue
            post = str(item.get("post") or "")
            rel = str(item.get("release_at") or "")
            key = f"{post}|{rel}"
            if key in self._missed_keys:
                continue
            self._missed_keys.add(key)
            clean = {"post": post, "release_at": rel}
            self._missed_releases.append(clean)
            new_items.append(clean)
        missed_at = getattr(dec, "missed_release_at", None)
        if missed_at and (self._missed_release_at is None or str(missed_at) > self._missed_release_at):
            self._missed_release_at = str(missed_at)
        if new_items and self._missed_release_at is None:
            self._missed_release_at = new_items[-1]["release_at"]
        if self._status is not None:
            try:
                self._status.update(missed_release_at=self._missed_release_at,
                                    missed_releases=list(self._missed_releases))
            except Exception:
                pass
        if new_items:
            msg = "；".join(
                f"错过放号窗口（{item['post']} {item['release_at']}），不补刷，仅按计划继续等待"
                for item in new_items)
            self._emit("WARNING", msg)
            if self._alerts is not None:
                try:
                    self._alerts.raise_event("release_missed", "strong", msg,
                                             repeat=False, defer=True)
                except Exception:
                    pass

    def _clear_runner_resume(self) -> None:
        clear = getattr(self._scheduler, "clear_resume", None)
        if callable(clear):
            try:
                clear()
            except Exception:
                pass
        self._resume_source = "fresh_start"
        self._pause_started_wall = None
        self._resume_at_wall = None

    def _apply_recovery_decision(self, dec, label: str):
        if dec is None:
            return None
        missed = getattr(dec, "missed", None)
        if missed:
            self._apply_missed(dec)
        action = str(getattr(dec, "action", "") or "")
        reason = str(getattr(dec, "reason", "") or "")
        detail = str(getattr(dec, "detail", "") or "")
        post = str(getattr(dec, "post", "") or "")
        release_at = str(getattr(dec, "release_at", "") or "")
        if action == "wait" and reason == "pending_intent" and bool(getattr(dec, "active", False)):
            return None
        if action in {"outside_window", "fresh", "missed", "wait"}:
            self._clear_runner_resume()
            return None
        if action == "pause":
            raise _PauseReq(
                reason or "paused", detail,
                level=str(getattr(dec, "level", "") or "strong"),
                policy=str(getattr(dec, "policy", "") or "EXIT_ONLY"),
                failed_stage="RUNNING", post=post, release_at=release_at,
                release=self._release_obj(post, release_at))
        if action == "manual":
            rel = self._release_obj(post, release_at)
            self._manual.enter(reason or "challenge", detail, release=rel)
            return ("MANUAL", {"stage": label, "post": post or self.cfg.posts[0],
                               "release": rel, "release_at": release_at})
        if action == "fast_read":
            rel = self._release_obj(post, release_at)
            sample = getattr(dec, "sample", None)
            return ("FAST_READ", {
                "post": post or self.cfg.posts[0], "release": rel, "release_at": release_at,
                "sample": sample if isinstance(sample, dict) else None,
                "detail": detail or "放号窗口找时间", "source": label,
            })
        if action in {"release_retry", "late_recovered"}:
            rel = self._release_obj(post, release_at)
            if rel is None:
                raise _PauseReq("window_nav_budget_violation", "outside_window",
                                failed_stage="RUNNING", post=post, release_at=release_at)
            pending = bool(self._state.data.get("pending_intent"))
            fn = (self._scheduler.run_release_retry if action == "release_retry"
                  else self._scheduler.run_late_recovered)
            res = _call_compat(fn, post or None, rel, now_lb=self._clock.now_lb(),
                               now_mono=self._mono(), pending_intent=pending)
            return self._handle_exec_result(res, action_name=action, post=post,
                                            release=rel, release_at=release_at)
        return None

    def _handle_recovery_outcome(self, outcome, stage_label: str):
        if outcome is None:
            return None
        action = str(getattr(outcome, "action", "") or "")
        if action == "success":
            return ("DONE", {})
        if action == "pause":
            raise _PauseReq(
                str(getattr(outcome, "reason", "") or "paused"),
                str(getattr(outcome, "detail", "") or ""),
                level=str(getattr(outcome, "level", "") or "strong"),
                policy=str(getattr(outcome, "policy", "") or "EXIT_ONLY"),
                failed_stage="RUNNING")
        if action == "manual":
            active = None
            try:
                active = self._scheduler.active_release(self._clock.now_lb())
            except Exception:
                active = None
            self._manual.enter(str(getattr(outcome, "reason", "") or "challenge"),
                               str(getattr(outcome, "detail", "") or ""),
                               release=active[1] if active else None)
            return ("MANUAL", {"stage": stage_label})
        if action == "need_login":
            self._login_resume_sample = None
            return ("LOGIN", {})
        if action == "window_handoff":
            dec = self._call_recover_window()
            return self._apply_recovery_decision(dec, stage_label)
        return None

    # ---- 等待手动 start ----
    def _step_waiting_start(self, ctx):
        if self._status is not None:
            self._status.set_state("WAITING_START", step="wait_start",
                                   detail="等待手动 `start`",
                                   manual_since=None, manual_reason=None)
        self._emit("WARNING", "【等待人工操作】账号已登录就绪，等待手动发送 start 指令后开始守候")
        while True:
            self._check_stop()
            now = self._mono()
            greq = self._guards_tick(now)
            if greq is not None:
                raise greq
            self._refresh_status()
            if self._start_requested.is_set() or (
                    self.mode == "single" and self._enter_requested.is_set()):
                self._start_requested.clear()
                if self.mode == "single":
                    self._enter_requested.clear()
                self._emit("INFO", "start_requested")
                self._event("start_requested", {})
                self._mark_watching()
                return ("WATCH", {})
            if self.mode == "single" and self._enter_requested.is_set():
                self._enter_requested.clear()
            self._sleep(self.deps.poll_sleep)

    # ---- 守候 ----
    UNRECOGNIZED_KINDS = {None, "unrecognized_calendar", "loading"}

    def _watch_progress_update(self, sample, now_mono: float) -> None:
        kind = sample.get("kind") if isinstance(sample, dict) else None
        if kind not in self.UNRECOGNIZED_KINDS:
            self._progress_key = None
            self._progress_since_mono = None
            return
        try:
            screening = self._scheduler.screening
            skipped = len(getattr(screening, "skipped_days", ()) or ())
            observed = len(getattr(screening, "observed_months", ()) or ())
        except Exception:
            skipped = 0
            observed = 0
        try:
            key = _resolve("progress_key")(kind, sample, skipped, observed, False)
        except Exception:
            key = (kind,)
        if key != self._progress_key:
            self._progress_key = key
            self._progress_since_mono = now_mono

    def _watch_progress_pause(self, now_mono: float):
        if self._progress_since_mono is None:
            return None
        if (now_mono - self._progress_since_mono) <= 60.0:
            return None
        try:
            self._evidence.write_page("page-unrecognized.txt", self._page.page_text())
        except Exception:
            pass
        try:
            shot = self._page.screenshot(full=False)
            if isinstance(shot, (bytes, bytearray)) and shot:
                self._evidence.write_screenshot("page-unrecognized.png", bytes(shot))
        except Exception:
            pass
        return _PauseReq("page_unrecognized", "页面无法识别，请人工检查后回车核对",
                         policy="ENTER_RECHECK", failed_stage="RUNNING")

    def _wait_detail(self, action, now_lb) -> str:
        reason = str(getattr(action, "reason", "") or "")
        if reason == "night":
            return "夜间休息中，等待夜间结束"
        if reason == "only_in_release_window":
            return "仅放号窗口内刷新，等待放号窗口"
        if reason in {"not_due", "await_release"} and getattr(action, "release", None) is not None:
            try:
                return _resolve("format_countdown")(
                    now_lb, action.release, posts=self.cfg.posts,
                    overrides=self.cfg.release_overrides,
                    window_seconds=float(self.cfg.pacing.release_window_seconds))
            except Exception:
                pass
        return str(getattr(action, "detail", "") or "") or "守候中"

    def _in_release_guard_window(self, now_lb) -> tuple[bool, str]:
        """统一时间窗判断：当前是否处于 [放号前 ready_lead, 放号后 post_release_grace] 内。"""
        approaching_fn = getattr(self._scheduler, "approaching", None)
        if callable(approaching_fn):
            try:
                if approaching_fn(now_lb) is not None:
                    return True, "in_window"
            except Exception:
                pass
        lead = timedelta(minutes=int(getattr(self.cfg.pacing, "ready_lead_minutes", 15) or 15))
        grace = timedelta(minutes=int(getattr(self.cfg.pacing, "post_release_grace_minutes", 5) or 5))
        win_s = float(getattr(self.cfg.pacing, "release_window_seconds", 30) or 30)
        just_ended = False
        lookback = now_lb - timedelta(minutes=max(grace.total_seconds() / 60.0 + 30.0, 35.0))
        for post in (self.cfg.posts or ()):
            try:
                rels = releases_of(post, lookback, 3, self.cfg.release_overrides, win_s)
            except Exception:
                continue
            for rel in rels:
                start_at = rel.at - lead
                end_at = max(rel.end, rel.at + grace)
                if start_at <= now_lb <= end_at:
                    return True, "in_window"
                if end_at < now_lb <= end_at + timedelta(minutes=30):
                    just_ended = True
        return False, ("post_release_ended" if just_ended else "too_early")

    def _format_check_result(self, sample) -> str:
        """将最近一次日历检查样本/原生弹窗摘要为易读中文结果。"""
        last_dialog = getattr(self._page, "last_dialog", None) if self._page is not None else None
        dialog_msg = str(last_dialog.get("message") or "").strip() if isinstance(last_dialog, dict) else ""
        if isinstance(sample, dict):
            kind = str(sample.get("kind") or "")
            dates = sample.get("dates") if isinstance(sample.get("dates"), list) else []
            if kind == "empty":
                return "无可用时段"
            if kind == "calendar" and dates:
                return f"发现 {len(dates)} 个可约日期（最早 {dates[0]}）"
            if dialog_msg:
                m = re.search(r"PSE\d+", dialog_msg, re.IGNORECASE)
                if m:
                    return f"官网接口异常（{m.group(0).upper()}）"
                short = dialog_msg if len(dialog_msg) <= 36 else dialog_msg[:33] + "..."
                return f"官网提示：{short}"
            if kind == "calendar":
                return "暂无可约日期"
            if kind == "choose_post":
                return "未选择领馆"
            if kind == "loading":
                return "页面加载中"
            if kind == "access":
                return "不在日历页"
            return kind or "未知状态"
        if dialog_msg:
            m = re.search(r"PSE\d+", dialog_msg, re.IGNORECASE)
            if m:
                return f"官网接口异常（{m.group(0).upper()}）"
        return "未读取到日历结果"

    def _compute_watch_mode(self, now_lb) -> str:
        active_fn = getattr(self._scheduler, "active_release", None)
        if callable(active_fn):
            try:
                if active_fn(now_lb) is not None:
                    return "放号冲刺中"
            except Exception:
                pass
        in_win, _ = self._in_release_guard_window(now_lb)
        if in_win:
            return "放号前守候中"
        if not self.cfg.pacing.only_in_release_window:
            is_night_fn = getattr(self._scheduler, "is_night", None)
            if callable(is_night_fn):
                try:
                    if is_night_fn(now_lb, self._clock.now_ub(), self.cfg.pacing.night_rest):
                        return "夜间休眠中"
                except Exception:
                    pass
            return "捡漏守候中"
        return "放号窗口外"

    def _record_check_status(self, sample, post: str, now_lb, now_mono: float) -> None:
        if self._status is None:
            return
        scavenge = not bool(self.cfg.pacing.only_in_release_window)
        next_poll_iso = None
        due_mono = getattr(self._scheduler, "next_regular_due_mono", None)
        if scavenge and due_mono is not None:
            delta = max(0.0, float(due_mono) - float(now_mono))
            next_poll_iso = (now_lb + timedelta(seconds=delta)).isoformat(timespec="seconds")
        try:
            self._status.update(
                scavenge_enabled=scavenge,
                watch_mode=self._compute_watch_mode(now_lb),
                next_poll_at=next_poll_iso,
                last_check_at=now_lb.isoformat(timespec="seconds"),
                last_check_post=post or (self.cfg.posts[0] if self.cfg.posts else ""),
                last_check_result=self._format_check_result(sample),
                ready_lead_minutes=int(self.cfg.pacing.ready_lead_minutes),
                post_release_grace_minutes=int(getattr(self.cfg.pacing, "post_release_grace_minutes", 5)),
            )
        except Exception:
            pass

    def _ensure_watch_calendar_ready(self, rule, sample):
        """进入守候时：若仍在首页则自动跳转日历页；若日历页未选领馆则自动选择目标领馆。"""
        kind = sample.get("kind") if isinstance(sample, dict) else None
        active_fn = getattr(self._scheduler, "active_release", None)
        in_window = bool(callable(active_fn) and active_fn(self._clock.now_lb()) is not None)
        if kind == "access" and not in_window and callable(getattr(self._page, "get", None)):
            self._stage("[程序] 守候启动：当前停留在首页，正在自动进入日历页（安排预约）…")
            try:
                nav = self._page.get(browser_mod.CALENDAR_URL, "calendar", rule=rule, deadline=20.0)
            except egress_mod.BreakerError as exc:
                raise self._pause_from_breaker(exc)
            except PageNetworkError as exc:
                self._emit("WARNING", f"[程序] 守候启动：自动进入日历页未完成（{exc.detail or exc.kind}），将在后续轮询重试")
                return sample
            except Exception as exc:
                self._emit("WARNING", f"[程序] 守候启动：自动进入日历页异常（{type(exc).__name__}），将在后续轮询重试")
                return sample
            nav_sample = getattr(nav, "sample", None) if nav is not None else None
            if isinstance(nav_sample, dict):
                sample = nav_sample
            else:
                try:
                    refreshed = self._page.inspect_calendar("inspect", rule)
                    if isinstance(refreshed, dict):
                        sample = refreshed
                except egress_mod.BreakerError as exc:
                    raise self._pause_from_breaker(exc)
                except Exception:
                    pass
            kind = sample.get("kind") if isinstance(sample, dict) else None

        if kind == "choose_post" and callable(getattr(self._page, "begin_action", None)):
            post_name = str(getattr(rule, "post", "") or (self.cfg.posts[0] if self.cfg.posts else ""))
            self._stage(f"[程序] 守候启动：日历页尚未选择领馆，正在自动选择 {post_name}…")
            try:
                handle = self._page.begin_action("select_post", rule, reloading=False)
            except egress_mod.BreakerError as exc:
                raise self._pause_from_breaker(exc)
            except Exception as exc:
                self._emit("WARNING", f"[程序] 守候启动：自动选择领馆失败（{type(exc).__name__}）")
                return sample
            hres = getattr(handle, "result", None)
            hkind = hres.get("kind") if isinstance(hres, dict) else None
            if hkind in {"clicked", "already_selected"}:
                deadline = self._mono() + 15.0
                latest = sample
                while True:
                    self._check_stop()
                    greq = self._guards_tick(self._mono())
                    if greq is not None:
                        raise greq
                    try:
                        cur = self._page.inspect_calendar("inspect", rule)
                    except egress_mod.BreakerError as exc:
                        raise self._pause_from_breaker(exc)
                    except Exception:
                        cur = None
                    if isinstance(cur, dict):
                        latest = cur
                        ck = cur.get("kind")
                        if ck not in {"loading", "choose_post", None}:
                            break
                    if self._mono() >= deadline:
                        break
                    self._sleep(0.5)
                sample = latest
                final_kind = sample.get("kind") if isinstance(sample, dict) else "unknown"
                self._stage(f"[程序] 守候启动：已自动选择领馆 {post_name}（日历状态={final_kind}）")
        return sample

    def _step_watch(self, ctx):
        self._progress_key = None
        self._progress_since_mono = None
        self._watch_start_mono = self._mono()
        self._watch_heartbeat_last = None
        if self._status is not None:
            self._status.set_state("WATCH", step="watch", detail="守候中",
                                   manual_since=None, manual_reason=None)
        self._stage(f"进入守候阶段：目标领馆={'、'.join(self.cfg.posts)}，正在检查日历页状态")
        rule = self._scheduler.rule_for(self.cfg.posts[0])
        if not self._watch_started:
            sample = None
            try:
                sample = self._page.inspect_calendar("inspect", rule)
            except egress_mod.BreakerError as exc:
                raise self._pause_from_breaker(exc)
            except Exception:
                sample = None
            sample = self._ensure_watch_calendar_ready(rule, sample)
            self._watch_progress_update(sample, self._mono())
            try:
                obs = _call_compat(self._scheduler.mark_watch_start, sample,
                                   now_lb=self._clock.now_lb(), now_mono=self._mono())
            except egress_mod.BreakerError as exc:
                raise self._pause_from_breaker(exc)
            if obs in {"state_write_failed", "route_mismatch"}:
                detail = "状态写入失败" if obs == "state_write_failed" else "预约路径不一致"
                raise _PauseReq(obs, detail, failed_stage="RUNNING")
            self._update_route_status()
            kind = sample.get("kind") if isinstance(sample, dict) else None
            if kind in {"calendar", "empty"} and self._login is not None:
                try:
                    self._login.reset_retry()
                except Exception:
                    pass
            if (isinstance(sample, dict) and len(self.cfg.posts) > 1
                    and sample.get("post") in self.cfg.posts):
                try:
                    self._scheduler.rotation_index = list(self.cfg.posts).index(sample.get("post"))
                except Exception:
                    pass
            self._watch_started = True
            now_watch = self._mono()
            now_lb_watch = self._clock.now_lb()
            self._record_check_status(sample, self.cfg.posts[0], now_lb_watch, now_watch)
            # 若刚进入守候就已经命中可约时段，立即尝试抢号（不区分定时/立即/捡漏）
            if isinstance(sample, dict) and sample.get("kind") == "calendar":
                try:
                    dec0 = filter_mod.screening_step(sample, rule, self._scheduler.screening, now_lb_watch)
                except Exception:
                    dec0 = None
                if isinstance(dec0, filter_mod.ReadyHit):
                    self._stage(f"[程序] 守候启动命中可约时段：{dec0.hit.post} {dec0.hit.date} {dec0.hit.time_slot or ''}，正在尝试提交预约…")
                    bres0 = _call_compat(self._booker.handle_hit, dec0.hit, now_lb=now_lb_watch)
                    if str(getattr(bres0, "action", "") or "") == "success":
                        return ("DONE", {})
            # 统一时间窗判定：未开启捡漏且不在 [放号前 ready_lead, 放号后 grace] 内 -> 查完无号直接自动停止
            if self.cfg.pacing.only_in_release_window and not bool(self._state.data.get("pending_intent")):
                in_win, phase = self._in_release_guard_window(now_lb_watch)
                if not in_win:
                    res_text = self._format_check_result(sample)
                    if phase == "post_release_ended":
                        stop_msg = f"本轮放号窗口已结束（未开启捡漏，结果：{res_text}），已自动停止"
                    else:
                        stop_msg = f"当前不在放号窗口内（未开启捡漏，结果：{res_text}），已自动停止"
                    self._stage(stop_msg)
                    raise _StopReq(0, "outside_release_window", None, "STOPPED", stop_msg)
        while True:
            self._check_stop()
            now = self._mono()
            greq = self._guards_tick(now)
            if greq is not None:
                raise greq
            self._refresh_status()
            self._consume_enter_ack()
            preq = self._watch_progress_pause(now)
            if preq is not None:
                raise preq
            now_lb = self._clock.now_lb()
            if self._check_now_requested.is_set():
                self._check_now_requested.clear()
                post_now = self.cfg.posts[self._scheduler.rotation_index % len(self.cfg.posts)]
                self._stage(f"[人工] 收到「立即查一次」指令，正在刷新 {post_now} 日历…")
                res_now = _call_compat(self._scheduler.run_regular_refresh, post_now,
                                       now_lb=now_lb, now_mono=now)
                s_now = getattr(res_now, "sample", None) if res_now is not None else None
                self._record_check_status(s_now, post_now, self._clock.now_lb(), self._mono())
                nxt_now = self._handle_exec_result(res_now, action_name="regular_refresh",
                                                   post=post_now, release=None, release_at="")
                if nxt_now is not None:
                    return nxt_now
                if isinstance(s_now, dict):
                    self._watch_progress_update(s_now, self._mono())
                continue
            planned = self._planned_release
            dec = _call_compat(self._scheduler.check_planned_release, planned, now_lb, now)
            if dec is not None:
                self._planned_release = None
                action0 = str(getattr(dec, "action", "") or "")
                if action0 == "missed":
                    self._apply_missed(dec)
                elif action0 == "pause":
                    post0 = str(getattr(dec, "post", "") or "")
                    rel0 = str(getattr(dec, "release_at", "") or "")
                    raise _PauseReq("release_state_io_error", "调度状态写入失败",
                                    policy="EXIT_ONLY", failed_stage="RUNNING",
                                    post=post0, release_at=rel0,
                                    release=self._release_obj(post0, rel0))
            pending = bool(self._state.data.get("pending_intent"))
            try:
                action = _call_compat(
                    self._scheduler.due_action, now_lb, now,
                    pending_intent=pending, night=self.cfg.pacing.night_rest)
            except egress_mod.BreakerError as exc:
                raise self._pause_from_breaker(exc)
            name = str(getattr(action, "name", "wait") or "wait")
            reason = str(getattr(action, "reason", "") or "")
            if name == "wait":
                if reason == "pending_intent" and pending:
                    rule0 = self._scheduler.rule_for(self.cfg.posts[0])
                    try:
                        outcome = _call_compat(
                            self._booker.recover,
                            active_window_fn=lambda: self._scheduler.active_release(self._clock.now_lb()),
                            adapter=self._adapter, rule=rule0)
                    except egress_mod.BreakerError as exc:
                        raise self._pause_from_breaker(exc)
                    nxt = self._handle_recovery_outcome(outcome, "pending_intent")
                    if nxt is not None:
                        return nxt
                    continue
                if reason == "only_in_release_window" and not pending:
                    in_win, phase = self._in_release_guard_window(now_lb)
                    if not in_win:
                        stop_msg = ("本轮放号窗口已结束（未开启捡漏），已自动停止"
                                    if phase == "post_release_ended"
                                    else "当前不在放号窗口内（未开启捡漏），已自动停止")
                        self._stage(stop_msg)
                        raise _StopReq(0, "outside_release_window", None, "STOPPED", stop_msg)
                wait_text = self._wait_detail(action, now_lb)
                if self._status is not None:
                    scavenge = not bool(self.cfg.pacing.only_in_release_window)
                    due_mono = getattr(self._scheduler, "next_regular_due_mono", None)
                    next_poll_iso = (
                        (now_lb + timedelta(seconds=max(0.0, float(due_mono) - float(now)))).isoformat(timespec="seconds")
                        if scavenge and due_mono is not None else None
                    )
                    self._status.update(
                        step="watch", detail=wait_text,
                        scavenge_enabled=scavenge,
                        watch_mode=self._compute_watch_mode(now_lb),
                        next_poll_at=next_poll_iso,
                    )
                self._step_once(f"watch_wait:{reason}", f"守候等待：{wait_text}")
                # 低频心跳：无论状态是否变化，每 5 分钟输出一条，便于事后核对
                # 守候期间的状态与耗时（发现流程停滞或检查性能问题）
                if self._watch_heartbeat_last is None or now - self._watch_heartbeat_last >= 300.0:
                    self._watch_heartbeat_last = now
                    minutes = int((now - (self._watch_start_mono or now)) // 60)
                    self._emit("INFO", f"守候心跳（已运行 {minutes} 分钟）：{wait_text}")
                self._sleep(self.deps.watch_sleep)
                continue
            if name == "pause":
                post = str(getattr(action, "post", "") or "")
                release_at = str(getattr(action, "release_at", "") or "")
                raise _PauseReq(
                    reason or "paused", str(getattr(action, "detail", "") or ""),
                    level=str(getattr(action, "level", "") or "strong"),
                    policy=str(getattr(action, "policy", "") or "EXIT_ONLY"),
                    failed_stage="RUNNING", post=post, release_at=release_at,
                    release=getattr(action, "release", None) or self._release_obj(post, release_at))
            if name == "manual":
                post = str(getattr(action, "post", "") or "")
                release_at = str(getattr(action, "release_at", "") or "")
                rel = getattr(action, "release", None) or self._release_obj(post, release_at)
                self._manual.enter(reason or "challenge",
                                   str(getattr(action, "detail", "") or ""), release=rel)
                return ("MANUAL", {"stage": "watch", "post": post or self.cfg.posts[0],
                                   "release": rel, "release_at": release_at})
            post = str(getattr(action, "post", "") or "")
            release_at = str(getattr(action, "release_at", "") or "")
            rel = getattr(action, "release", None)
            res = None
            nxt = None
            action_cn = {
                "select_post": "切换领馆",
                "ready_check": "放号前就绪检查",
                "warmup_refresh": "放号前预热刷新",
                "release_refresh": "放号窗口刷新",
                "release_retry": "放号窗口补刷",
                "late_recovered": "恢复后放号刷新",
                "regular_refresh": "常规巡检刷新",
                "fast_read": "放号快速读页",
            }.get(name, name)
            self._last_step_key = None
            self._emit("INFO", f"执行动作：{action_cn}（领馆：{post or self.cfg.posts[0]}）")
            if name == "select_post":
                if rel is None:
                    rel = self._release_obj(post, release_at)
                if rel is None:
                    raise _PauseReq("window_nav_budget_violation", "active_window_lost",
                                    failed_stage="RUNNING", post=post, release_at=release_at)
                res = _call_compat(self._scheduler.run_select_post, post, rel,
                                   now_lb=now_lb, now_mono=now)
                nxt = self._handle_exec_result(res, action_name="select_post", post=post,
                                               release=rel, release_at=release_at)
            elif name in {"ready_check", "warmup_refresh", "release_refresh",
                          "release_retry", "late_recovered"}:
                fn = {
                    "ready_check": self._scheduler.run_ready_check,
                    "warmup_refresh": self._scheduler.run_warmup_refresh,
                    "release_refresh": self._scheduler.run_release_refresh,
                    "release_retry": self._scheduler.run_release_retry,
                    "late_recovered": self._scheduler.run_late_recovered,
                }[name]
                res = _call_compat(fn, post or None, rel, now_lb=now_lb, now_mono=now,
                                   pending_intent=pending)
                nxt = self._handle_exec_result(res, action_name=name, post=post,
                                               release=rel, release_at=release_at)
            elif name == "regular_refresh":
                res = _call_compat(self._scheduler.run_regular_refresh, post or None,
                                   now_lb=now_lb, now_mono=now)
                self._record_check_status(getattr(res, "sample", None) if res is not None else None,
                                          post or self.cfg.posts[0], self._clock.now_lb(), self._mono())
                nxt = self._handle_exec_result(res, action_name="regular_refresh", post=post,
                                               release=rel, release_at=release_at)
            elif name == "fast_read":
                res = _call_compat(self._scheduler.confirm_fast_read, post or None, rel,
                                   now_lb=now_lb, now_mono=now)
                nxt = self._handle_exec_result(res, action_name="fast_read", post=post,
                                               release=rel, release_at=release_at)
            if nxt is not None:
                return nxt
            if res is not None:
                sres = getattr(res, "sample", None)
                if isinstance(sres, dict):
                    self._watch_progress_update(sres, now)
            self._sleep(self.deps.poll_sleep)

    def _mirror_window_status(self, post: str, iso: str) -> None:
        pending = bool(self._state.data.get("pending_intent")) if self._state is not None else False
        fields = {
            "target_post": post or None,
            "release_at": iso or None,
            "intent_pending": pending,
            "missed_release_at": self._missed_release_at,
            "missed_releases": list(self._missed_releases),
        }
        win = None
        if post and iso and self._store is not None:
            try:
                win = self._store.get(post, iso)
            except Exception:
                win = None
        if win is not None:
            try:
                if getattr(win, "late_recovered_used", False) and not self._late_recovered_used:
                    self._late_recovered_used = True
                if getattr(win, "late_recovered_ok", False) and not self._late_recovered_at:
                    self._late_recovered_at = self._now_iso()
            except Exception:
                pass
            fields.update({
                "release_retry_used": bool(getattr(win, "release_retry_used", False)),
                "release_retry_ok": bool(getattr(win, "release_retry_ok", False)),
                "release_retry_failed": bool(getattr(win, "release_retry_failed", False)),
            })
        fields.update({
            "late_recovered": bool(self._late_recovered_used),
            "late_recovered_at": self._late_recovered_at,
        })
        if self._status is not None:
            try:
                self._status.update(**fields)
            except Exception:
                pass

    def _handle_exec_result(self, res, *, action_name: str, post: str = "",
                            release: Release | None = None, release_at: str = ""):
        if res is None or not hasattr(res, "status"):
            return None
        rel_iso = (str(getattr(res, "release_at", "") or "") or release_at
                   or (_iso_dt(release.at) if release is not None else ""))
        rel_post = (str(getattr(res, "post", "") or "") or post
                    or (release.post if release is not None else ""))
        self._mirror_window_status(rel_post, rel_iso)
        st = str(getattr(res, "status", "") or "")
        res_detail = (str(getattr(res, "detail", "") or "")
                      or str(getattr(res, "reason", "") or "")
                      or str(getattr(res, "result", "") or ""))
        if action_name:
            self._emit("INFO", f"动作结果：{action_name}（{rel_post or self.cfg.posts[0]}）-> 状态={st}"
                       + (f"，详情={res_detail}" if res_detail else ""))
        if st == "fast_read":
            rel = release or self._release_obj(rel_post, rel_iso)
            if rel is None:
                active = self._active_release_obj()
                if active is not None and (not rel_post or active.post == rel_post):
                    rel = active
            if rel is None:
                raise _PauseReq("window_nav_budget_violation", "active_window_lost",
                                failed_stage="RUNNING", post=rel_post or "")
            try:
                self._scheduler.fast_read = True
            except Exception:
                pass
            sample = getattr(res, "sample", None)
            return ("FAST_READ", {
                "post": rel_post or self.cfg.posts[0], "release": rel,
                "release_at": rel_iso, "sample": sample if isinstance(sample, dict) else None,
                "detail": str(getattr(res, "detail", "") or "") or "放号窗口找时间",
                "source": action_name,
            })
        if st == "pause":
            rpost = str(getattr(res, "post", "") or "") or rel_post
            riso = str(getattr(res, "release_at", "") or "") or rel_iso
            raise _PauseReq(
                str(getattr(res, "reason", "") or "paused"),
                str(getattr(res, "detail", "") or ""),
                level=str(getattr(res, "level", "") or "strong"),
                policy=str(getattr(res, "policy", "") or "EXIT_ONLY"),
                failed_stage="RUNNING", post=rpost, release_at=riso,
                release=release or self._release_obj(rpost, riso))
        if st == "manual":
            rpost = str(getattr(res, "post", "") or "") or rel_post
            riso = str(getattr(res, "release_at", "") or "") or rel_iso
            rel = release or self._release_obj(rpost, riso)
            self._manual.enter(str(getattr(res, "reason", "") or "challenge"),
                               str(getattr(res, "detail", "") or ""), release=rel)
            return ("MANUAL", {"stage": action_name or "watch",
                               "post": rpost or self.cfg.posts[0],
                               "release": rel, "release_at": riso})
        if st == "login":
            return self._handle_login_required(res, action_name)
        if st == "deferred":
            detail = str(getattr(res, "detail", "") or "") or "切换间隔未到，已延迟"
            self._emit("INFO", f"deferred action={action_name}")
            self._event("action_deferred", {"action": action_name, "reason": str(getattr(res, "reason", "") or "")})
            if self._status is not None:
                try:
                    self._status.update(step=action_name or "watch", detail=detail)
                except Exception:
                    pass
            return None
        if st == "retry_pending":
            if self._status is not None:
                try:
                    self._status.update(step=action_name or "watch",
                                        detail="T 刷新无可用数据，准备条件补刷",
                                        release_at=rel_iso or None,
                                        target_post=rel_post or None, last_error=None)
                except Exception:
                    pass
            return None
        if st == "wait":
            if self._status is not None:
                try:
                    self._status.update(step=action_name or "watch",
                                        detail=str(getattr(res, "detail", "") or "")
                                        or str(getattr(res, "reason", "") or "") or "等待中")
                except Exception:
                    pass
            return None
        if st == "ok":
            detail = (str(getattr(res, "detail", "") or "")
                      or str(getattr(res, "result", "") or "") or "守候中")
            if self._status is not None:
                try:
                    fields = {"step": action_name or "watch", "detail": detail, "last_error": None}
                    if action_name in {"warmup_refresh", "release_refresh"}:
                        fields["last_release_at"] = rel_iso or None
                        fields["release_at"] = rel_iso or None
                    self._status.update(**fields)
                except Exception:
                    pass
            return None
        if self._status is not None:
            try:
                self._status.update(
                    step=action_name or "watch",
                    detail=(str(getattr(res, "detail", "") or "")
                            or str(getattr(res, "reason", "") or "")
                            or str(getattr(res, "result", "") or "") or "守候中"))
            except Exception:
                pass
        return None

    def _handle_login_required(self, res, action_name: str = ""):
        sample = getattr(res, "sample", None)
        sample = sample if isinstance(sample, dict) else None
        decision = None
        if sample is not None:
            try:
                decision = _call_compat(self._login.disconnect_retry, sample, now=self._mono())
            except Exception as exc:
                self._emit("WARNING", f"login_disconnect_retry_failed: {type(exc).__name__}")
                decision = None
        if decision is None:
            self._login_resume_sample = None
            return ("LOGIN", {})
        outcome, _sample = self._unwrap_login(decision)
        if outcome is None:
            self._login_resume_sample = sample
            return ("LOGIN", {})
        kind = str(getattr(outcome, "kind", "") or "")
        reason = str(getattr(outcome, "reason", "") or "")
        detail = str(getattr(outcome, "detail", "") or "")
        if kind == "manual":
            self._manual.enter(reason or "challenge", detail)
            return ("MANUAL", {"stage": action_name or "watch"})
        if kind == "pause":
            raise _PauseReq(reason or "paused", detail,
                            level=str(getattr(outcome, "level", "") or "strong"),
                            policy=str(getattr(outcome, "policy", "") or "EXIT_ONLY"),
                            failed_stage="LOGIN")
        if kind == "fatal":
            self._login_fatal(reason or "first_screen_network_error", detail)
        if kind == "authenticated":
            return None
        self._login_resume_sample = sample
        return ("LOGIN", {})

    # ---- 放号窗口快速找号 ----
    def _step_fast_read(self, ctx):
        scheduler = self._scheduler
        try:
            scheduler.fast_read = True
        except Exception:
            pass
        try:
            scheduler.screening.reset()
        except Exception:
            pass
        self._progress_key = None
        self._progress_since_mono = None
        post = str(ctx.get("post") or self.cfg.posts[0])
        r = ctx.get("release")
        if r is None:
            r = self._release_obj(post, str(ctx.get("release_at") or ""))
        if r is None:
            active = self._active_release_obj()
            if active is not None and (not post or active.post == post or len(self.cfg.posts) == 1):
                r = active
        if r is None:
            raise _PauseReq("window_nav_budget_violation", "active_window_lost",
                            failed_stage="RUNNING", post=post)
        iso = _iso_dt(r.at)
        if iso is None:
            try:
                iso = r.at.astimezone(CHINA).isoformat(timespec="seconds")
            except Exception:
                iso = str(getattr(r, "release_at", "") or "")
        if self._status is not None:
            self._status.set_state("FAST_READ", step="fast_read",
                                   detail=str(ctx.get("detail") or "") or "放号窗口找时间",
                                   target_post=post, release_at=iso,
                                   highlight=None, manual_since=None, manual_reason=None)
        self._stage(f"放号找号：进入 [{post}] 放号窗口快速读页（放号时刻 {iso}）")
        rule = scheduler.rule_for(post)
        sample = ctx.get("sample") if isinstance(ctx.get("sample"), dict) else None
        while True:
            self._check_stop()
            now = self._mono()
            greq = self._guards_tick(now)
            if greq is not None:
                raise greq
            self._refresh_status()
            self._consume_enter_ack()
            now_lb = self._clock.now_lb()
            if now_lb >= r.end:
                try:
                    _call_compat(scheduler.reanchor_after_window, r, now, now_lb)
                except Exception:
                    pass
                dec = None
                try:
                    dec = _call_compat(scheduler.record_missed, post, r, now_lb, now)
                except Exception as exc:
                    self._emit("WARNING", f"record_missed_failed: {type(exc).__name__}")
                if dec is not None:
                    action0 = str(getattr(dec, "action", "") or "")
                    if action0 == "missed":
                        self._apply_missed(dec)
                    elif action0 == "pause":
                        raise _PauseReq("release_state_io_error", "调度状态写入失败",
                                        policy="EXIT_ONLY", failed_stage="RUNNING",
                                        post=post, release_at=iso, release=r)
                try:
                    scheduler.screening.reset()
                except Exception:
                    pass
                try:
                    scheduler.fast_read = False
                except Exception:
                    pass
                self._clear_runner_resume()
                if self._status is not None:
                    self._status.set_state("WATCH", step="watch", detail="守候中",
                                           highlight=None, manual_since=None, manual_reason=None)
                return ("WATCH", {})
            if sample is None:
                try:
                    sample = self._page.inspect_calendar("inspect", rule)
                except egress_mod.BreakerError as exc:
                    raise self._pause_from_breaker(exc, post=post, release=r, release_at=iso)
                except Exception:
                    sample = None
            if not isinstance(sample, dict):
                sample = None
            obs = ""
            try:
                obs = scheduler._observe(sample, "fast_read")
            except egress_mod.BreakerError as exc:
                raise self._pause_from_breaker(exc, post=post, release=r, release_at=iso)
            if obs in {"state_write_failed", "route_mismatch"}:
                detail = "状态写入失败" if obs == "state_write_failed" else "预约路径不一致"
                raise _PauseReq(obs, detail, failed_stage="RUNNING", post=post,
                                release_at=iso, release=r)
            try:
                scheduler._note_post(sample)
            except Exception:
                pass
            self._update_route_status()
            self._mirror_window_status(post, iso)
            kind = sample.get("kind") if isinstance(sample, dict) else None
            if kind in {"calendar", "empty"}:
                if self._login is not None:
                    try:
                        self._login.reset_retry()
                    except Exception:
                        pass
                try:
                    scheduler.fast_read = True
                except Exception:
                    pass
                countdown = ""
                try:
                    countdown = _resolve("format_countdown")(
                        now_lb, r, posts=self.cfg.posts, overrides=self.cfg.release_overrides,
                        window_seconds=float(self.cfg.pacing.release_window_seconds))
                except Exception:
                    countdown = ""
                detail = f"放号窗口 {post}" + (f"（{countdown}）" if countdown else "")
                if self._status is not None:
                    try:
                        self._status.update(step="fast_read", detail=detail,
                                            target_post=post, release_at=iso,
                                            highlight=None, manual_since=None, manual_reason=None)
                    except Exception:
                        pass
            if kind in {None, "unrecognized_calendar", "loading"}:
                try:
                    key = _resolve("progress_key")(
                        kind, sample, len(scheduler.screening.skipped_days),
                        len(scheduler.screening.observed_months), False)
                except Exception:
                    key = (kind,)
                if key != self._progress_key:
                    self._progress_key = key
                    self._progress_since_mono = now
                elif self._progress_since_mono is not None and (now - self._progress_since_mono) > 60.0:
                    try:
                        self._evidence.write_page("page-unrecognized.txt", self._page.page_text())
                    except Exception:
                        pass
                    try:
                        shot = self._page.screenshot(full=False)
                        if isinstance(shot, (bytes, bytearray)) and shot:
                            self._evidence.write_screenshot("page-unrecognized.png", bytes(shot))
                    except Exception:
                        pass
                    raise _PauseReq("page_unrecognized", "页面无法识别，请人工检查后回车核对",
                                    policy="ENTER_RECHECK", failed_stage="RUNNING",
                                    post=post, release_at=iso, release=r)
                self._sleep(self.deps.fast_read_sleep)
                sample = None
                continue
            self._progress_key = None
            self._progress_since_mono = None

            if kind in {"challenge", "site_challenge"}:
                reason = "challenge"
                lkind = None
                try:
                    ls = self._login.inspect()
                    lkind = _resolve("manual_kind_from_login_sample")(ls)
                except Exception:
                    lkind = None
                if lkind:
                    reason = lkind
                self._manual.enter(reason, "放号窗口遇到安全验证，需要人工完成", release=r)
                return ("MANUAL", {"stage": "fast_read", "post": post,
                                   "release": r, "release_at": iso})
            if kind in BLOCKED_KINDS or kind in {"site_network_error", "site_unavailable",
                                                 "network_error", "site_error"}:
                raise _PauseReq(str(kind), "放号窗口页面被拦截或网络异常，已暂停",
                                level="strong", policy="EXIT_ONLY", failed_stage="RUNNING",
                                post=post, release_at=iso, release=r)
            if kind == "payment_gate":
                raise _PauseReq("payment_gate", "遇到缴费页面（本工具不处理缴费）",
                                level="strong", policy="EXIT_ONLY", failed_stage="RUNNING",
                                post=post, release_at=iso, release=r)
            if kind in {"wrong_group", "post_missing", "route_unverified", "route_mismatch"}:
                raise _PauseReq(str(kind), "放号窗口页面校验失败",
                                level="strong", policy="EXIT_ONLY", failed_stage="RUNNING",
                                post=post, release_at=iso, release=r)
            if kind in {"confirmation", "unverified_confirmation"}:
                raise _PauseReq(str(kind), "放号窗口出现确认页，请人工核对",
                                policy="ENTER_RECHECK", failed_stage="RUNNING",
                                post=post, release_at=iso, release=r)
            if kind == "access":
                lkind = None
                ls = None
                try:
                    ls = self._login.inspect()
                    lkind = ls.get("kind") if isinstance(ls, dict) else None
                except Exception:
                    lkind = None
                if lkind in {"cf_challenge", "atlas_captcha", "email_otp", "challenge"}:
                    self._manual.enter(str(lkind), "页面需要人工验证", release=r)
                    return ("MANUAL", {"stage": "fast_read", "post": post,
                                       "release": r, "release_at": iso})
                if lkind == "login_form":
                    self._login_resume_sample = None
                    return ("LOGIN", {})
                if lkind == "blocked":
                    raise _PauseReq("blocked", "页面被站点拒绝访问", level="strong",
                                    policy="EXIT_ONLY", failed_stage="RUNNING",
                                    post=post, release_at=iso, release=r)
                raise _PauseReq("access", "页面访问受限，请人工确认后重启", level="strong",
                                policy="EXIT_ONLY", failed_stage="RUNNING",
                                post=post, release_at=iso, release=r)
            if kind == "choose_post":
                sel_post = sample.get("post") if isinstance(sample, dict) else None
                if len(self.cfg.posts) > 1 and sel_post != post:
                    raise _PauseReq("post_mismatch", "放号窗口领馆不匹配",
                                    level="strong", policy="EXIT_ONLY", failed_stage="RUNNING",
                                    post=post, release_at=iso, release=r)
                self._sleep(self.deps.fast_read_sleep)
                sample = None
                continue

            decision = filter_mod.screening_step(sample, rule, scheduler.screening, now_lb)
            if isinstance(decision, filter_mod.ReadyHit):
                self._stage(f"命中可约时段：{decision.hit.post} {decision.hit.date} {decision.hit.time_slot or ''}，正在尝试提交预约…")
                try:
                    bres = _call_compat(self._booker.handle_hit, decision.hit, now_lb=now_lb)
                except egress_mod.BreakerError as exc:
                    raise self._pause_from_breaker(exc, post=post, release=r, release_at=iso)
                except Exception as exc:
                    raise _PauseReq("hit_failed", type(exc).__name__, level="strong",
                                    policy="EXIT_ONLY", failed_stage="RUNNING",
                                    post=post, release_at=iso, release=r)
                baction = str(getattr(bres, "action", "") or "") if bres is not None else ""
                if baction == "success":
                    self._stage("【抢号成功】预约已提交并核对确认页通过！")
                    return ("DONE", {})
                if baction == "watch":
                    self._emit("INFO", f"命中时段未能完成预约（{str(getattr(bres, 'detail', '') or '') or '已失效'}），继续寻找下一可用时段")
                    if self._status is not None:
                        try:
                            self._status.update(detail=str(getattr(bres, "detail", "") or "") or "继续找号",
                                                highlight=None)
                        except Exception:
                            pass
                    sample = None
                    self._sleep(self.deps.fast_read_sleep)
                    continue
                if baction == "pause":
                    raise _PauseReq(str(getattr(bres, "reason", "") or "paused"),
                                    str(getattr(bres, "detail", "") or ""),
                                    level=str(getattr(bres, "level", "") or "strong"),
                                    policy=str(getattr(bres, "policy", "") or "EXIT_ONLY"),
                                    failed_stage="RUNNING",
                                    post=str(getattr(bres, "post", "") or "") or post,
                                    release_at=iso, release=r)
                if baction == "manual":
                    self._manual.enter(str(getattr(bres, "reason", "") or "challenge"),
                                       str(getattr(bres, "detail", "") or ""), release=r)
                    return ("MANUAL", {"stage": "fast_read", "post": post,
                                       "release": r, "release_at": iso})
                if baction == "login":
                    nxt = self._handle_login_required(bres, "fast_read")
                    if nxt is not None:
                        return nxt
                    sample = None
                    self._sleep(self.deps.fast_read_sleep)
                    continue
                if baction == "stop":
                    stop_reason = str(getattr(bres, "reason", "") or "stop")
                    if stop_reason == "budget_expired":
                        if self._alerts is not None:
                            try:
                                self._alerts.raise_event("budget_expired",
                                                         str(getattr(bres, "level", "") or "strong"),
                                                         BUDGET_MESSAGE, repeat=False, defer=False)
                            except Exception:
                                pass
                        raise _Abort(1, "budget_expired", "BUDGET", BUDGET_MESSAGE,
                                     last_error=BUDGET_MESSAGE, alert=False,
                                     event_id="budget_expired", message=BUDGET_MESSAGE)
                    raise _StopReq(self._stop_code(stop_reason), stop_reason, None,
                                   "STOPPED", None)
                sample = None
                self._sleep(self.deps.fast_read_sleep)
                continue
            if isinstance(decision, filter_mod.Action):
                action_name = decision.name
                pick = decision.pick if isinstance(decision.pick, dict) else None
                self._emit("INFO", f"页面交互：{action_name}" + (f"（参数={pick}）" if pick else ""))
                try:
                    handle = _call_compat(self._page.begin_action, action_name, rule,
                                          pick=pick, timeout=5.0)
                    nav = _call_compat(self._page.wait_after_action, handle, rule, deadline=5.0)
                except egress_mod.BreakerError as exc:
                    raise self._pause_from_breaker(exc, post=post, release=r, release_at=iso)
                except PageNetworkError as exc:
                    nkind = str(getattr(exc, "kind", "") or "")
                    if nkind in {"challenge", "site_challenge"}:
                        self._manual.enter(nkind, "放号窗口遇到安全验证，需要人工完成", release=r)
                        return ("MANUAL", {"stage": "fast_read", "post": post,
                                           "release": r, "release_at": iso})
                    raise _PauseReq(nkind or "network_error", "放号窗口页面被拦截或网络异常，已暂停",
                                    level="strong", policy="EXIT_ONLY", failed_stage="RUNNING",
                                    post=post, release_at=iso, release=r)
                except PageActionError as exc:
                    self._emit("WARNING", f"action_failed action={action_name} error={exc.type_name}")
                    sample = None
                    self._sleep(self.deps.fast_read_sleep)
                    continue
                except Exception as exc:
                    self._emit("WARNING", f"action_failed action={action_name} error={type(exc).__name__}")
                    sample = None
                    self._sleep(self.deps.fast_read_sleep)
                    continue
                nkind = str(getattr(nav, "kind", "") or "") if nav is not None else ""
                if nkind in {"challenge", "site_challenge"}:
                    self._manual.enter(nkind, "放号窗口遇到安全验证，需要人工完成", release=r)
                    return ("MANUAL", {"stage": "fast_read", "post": post,
                                       "release": r, "release_at": iso})
                if nkind in BLOCKED_KINDS:
                    raise _PauseReq(nkind, "放号窗口页面被拦截或网络异常，已暂停",
                                    level="strong", policy="EXIT_ONLY", failed_stage="RUNNING",
                                    post=post, release_at=iso, release=r)
                if nkind in {"confirmation", "unverified_confirmation"}:
                    raise _PauseReq("unexpected_confirmation", "放号窗口出现确认页，请人工核对",
                                    policy="ENTER_RECHECK", failed_stage="RUNNING",
                                    post=post, release_at=iso, release=r)
                nsample = getattr(nav, "sample", None) if nav is not None else None
                if isinstance(nsample, dict):
                    sample = nsample
                else:
                    sample = None
                self._sleep(self.deps.fast_read_sleep)
                continue
            self._sleep(self.deps.fast_read_sleep)
            sample = None
            continue

    # ---- 人工门 ----
    def _step_manual(self, ctx):
        paused_streak = 0
        aclicker = self._build_auto_clicker()
        aclick_failed_reported = False
        challenge_group = {"first_screen_challenge", "cf_challenge", "challenge", "site_challenge"}
        while True:
            self._check_stop()
            now = self._mono()
            greq = self._guards_tick(now)
            if greq is not None:
                try:
                    self._manual.leave()
                except Exception:
                    pass
                raise greq
            self._refresh_status()
            self._consume_enter_ack()
            try:
                self._manual.refresh_message(release=ctx.get("release"))
            except Exception:
                pass
            rule = self._scheduler.rule_for(ctx.get("post") or self.cfg.posts[0])
            try:
                poll = _call_compat(
                    self._manual.poll,
                    login_machine=self._login,
                    inspect_calendar=lambda rule_arg: self._page.inspect_calendar("inspect", rule_arg),
                    rule=rule)
            except egress_mod.BreakerError as exc:
                raise self._pause_from_breaker(exc, post=str(ctx.get("post") or ""),
                                               release=ctx.get("release"),
                                               release_at=str(ctx.get("release_at") or ""))
            except Exception as exc:
                self._emit("WARNING", f"manual_poll_failed: {type(exc).__name__}")
                self._sleep(self.deps.pause_sleep)
                continue
            pk = str(getattr(poll, "kind", "") or "waiting")
            if pk != "paused":
                paused_streak = 0
            if pk == "manual":
                reason = str(getattr(poll, "reason", "") or "") or self._manual.reason or "challenge"
                detail = str(getattr(poll, "detail", "") or "")
                # 自动过验证（插拔式）：仅开关开启且未降级时执行，每次进入人工门最多点击 1 次；
                # 点击后由 clicker 按页面反馈观察（复选框重现/超时 → failed），页面恢复由 recovered 分支结算
                if aclicker is not None and reason in challenge_group:
                    was_pending = aclicker.result == "pending"
                    aclicker.on_challenge_active(now)
                    if was_pending and aclicker.result == "failed" and not aclick_failed_reported:
                        aclick_failed_reported = True
                        self._emit("WARNING",
                                   f"自动过验证：点击后未能通过（{aclicker.fail_reason}），回退人工")
                        self._auto_click_streak_incr()
                same_challenge = (self._manual.active
                                  and self._manual.reason in challenge_group
                                  and reason in challenge_group)
                if self._manual.active and self._manual.reason != reason:
                    if same_challenge:
                        # 同组挑战细化（如 first_screen_challenge -> cf_challenge）：
                        # 只更新原因文案，不重新触发告警/通知
                        self._manual.reason = reason
                        self._manual.detail = detail or self._manual.reason_text(reason)
                    else:
                        try:
                            self._manual.leave()
                        except Exception:
                            pass
                if not self._manual.active:
                    self._manual.enter(reason, detail, release=ctx.get("release"))
                else:
                    try:
                        self._manual.refresh_message(release=ctx.get("release"))
                    except Exception:
                        pass
                has_real_browser = (getattr(self._page, "raw_page", None) is not None
                                    or getattr(self._page, "raw", None) is not None)
                sleep_sec = max(2.0, float(self.deps.pause_sleep)) if (has_real_browser and reason in challenge_group) else self.deps.pause_sleep
                # CF 挑战长时间不通过提示：循环过久说明该出口 IP 可能被 CF 针对，
                # 提示用户停止后重新开始换 IP（仅提示，不自动操作）
                if reason in challenge_group:
                    if self._cf_loop_since_mono is None:
                        self._cf_loop_since_mono = now
                    elif now - self._cf_loop_since_mono >= 300.0 and (
                            self._cf_loop_last_warn is None or now - self._cf_loop_last_warn >= 300.0):
                        self._cf_loop_last_warn = now
                        minutes = int((now - self._cf_loop_since_mono) // 60)
                        self._emit("WARNING",
                                   f"CF 挑战已持续 {minutes} 分钟仍未通过：该出口 IP 可能被 Cloudflare 针对，"
                                   "建议停止后重新开始以更换出口 IP")
                else:
                    self._cf_loop_since_mono = None
                    self._cf_loop_last_warn = None
                self._sleep(sleep_sec)
                continue
            if pk in {"waiting", "access"}:
                if not self._manual.active:
                    reason = "access" if pk == "access" else (self._manual.reason or "challenge")
                    detail = "页面访问受限，请人工确认" if pk == "access" else "等待人工完成验证"
                    self._manual.enter(reason, detail, release=ctx.get("release"))
                else:
                    try:
                        self._manual.refresh_message(release=ctx.get("release"))
                    except Exception:
                        pass
                self._sleep(self.deps.pause_sleep)
                continue
            if pk == "paused":
                reason = str(getattr(poll, "reason", "") or "") or "paused"
                detail = str(getattr(poll, "detail", "") or "")
                # 防抖：人机验证切换/页面瞬时抖动可能短暂得到 blocked，连续 3 次确认才暂停退出（避免误关 Chrome）
                paused_streak += 1
                if paused_streak < 3:
                    self._emit("WARNING", f"manual_pause_pending {paused_streak}/3 reason={reason}")
                    self._sleep(0.5)
                    continue
                try:
                    self._manual.leave()
                except Exception:
                    pass
                raise _PauseReq(reason, detail, level="strong", policy="EXIT_ONLY",
                                failed_stage="RUNNING", post=str(ctx.get("post") or ""),
                                release_at=str(ctx.get("release_at") or ""),
                                release=ctx.get("release"))
            if pk in {"recovered_login", "recovered_calendar"}:
                old_reason = self._manual.reason or pk
                self._auto_click_on_recovered(aclicker, old_reason, challenge_group)
                pause_started = self._manual.since_iso or self._now_iso()
                resume_at = self._now_iso()
                try:
                    self._manual.leave()
                except Exception:
                    pass
                set_resume = getattr(self._scheduler, "set_resume", None)
                if callable(set_resume):
                    _call_compat(set_resume, "in_process_manual",
                                 pause_started_wall=pause_started, resume_at_wall=resume_at)
                self._resume_source = "in_process_manual"
                self._pause_started_wall = pause_started
                self._resume_at_wall = resume_at
                self._emit("INFO", f"【人工操作已完成】验证已通过/页面已恢复（{old_reason} -> {pk}），继续自动执行")
                self._event("resume", {"source": "in_process_manual", "reason": old_reason})
                stage = str(ctx.get("stage") or "")
                if pk == "recovered_login":
                    lsample = getattr(poll, "login_sample", None)
                    self._login_resume_sample = lsample if isinstance(lsample, dict) else None
                    return ("LOGIN", {})
                self._login_resume_sample = None
                if stage in {"first_screen", "login"}:
                    return ("LOGIN", {})
                dec = self._call_recover_window()
                nxt = self._apply_recovery_decision(dec, "manual")
                if nxt is not None:
                    return nxt
                self._mark_watching()
                return ("WATCH", {})
            self._sleep(self.deps.pause_sleep)

    # ---- 自动过验证：构建与降级计数 -------

    def _build_auto_clicker(self):
        """插拔式：开关关闭或已降级时返回 None，新增代码零执行。"""
        if not bool(getattr(self.cfg.runtime, "auto_challenge_click", False)):
            return None
        try:
            from .challenge_click import MAX_FAIL_STREAK, ChallengeAutoClicker
        except Exception as exc:
            self._emit("WARNING", f"自动过验证：模块加载失败 {type(exc).__name__}，本次回退人工")
            return None
        streak = 0
        try:
            data = self._state.data if self._state is not None else None
            if isinstance(data, dict):
                streak = int(data.get("auto_click_fail_streak") or 0)
        except Exception:
            pass
        if streak >= MAX_FAIL_STREAK:
            self._emit("INFO", f"自动过验证：连续失败 {streak} 次（已达降级阈值 {MAX_FAIL_STREAK}），"
                               "本实例已降级为纯人工（人工通过一次后自动重置）")
            return None
        return ChallengeAutoClicker(self._page, log_fn=self._emit)

    def _auto_click_on_recovered(self, aclicker, old_reason: str, challenge_group: set) -> None:
        """验证恢复后的自动点击结算。

        自动通过 → 清零失败计数；人工通过（自动失败/跳过/已降级）→ 同样清零，
        否则降级后 aclicker 为 None、永无清零机会，会形成永久降级。
        """
        if aclicker is not None and aclicker.result == "pending":
            aclicker.mark_passed()
            self._emit("INFO", "自动过验证：点击后验证通过，已自动继续（省去人工勾选）")
            self._auto_click_streak_reset()
            return
        if old_reason in challenge_group:
            self._auto_click_streak_reset()

    def _auto_click_streak_incr(self) -> None:
        try:
            data = self._state.data if self._state is not None else None
            if not isinstance(data, dict):
                return
            streak = int(data.get("auto_click_fail_streak") or 0) + 1
            data["auto_click_fail_streak"] = streak
            self._state.save()
            try:
                from .challenge_click import MAX_FAIL_STREAK
            except Exception:
                MAX_FAIL_STREAK = 2
            if streak >= MAX_FAIL_STREAK:
                self._emit("WARNING", f"自动过验证：连续失败 {streak} 次，下次启动将降级为纯人工（人工通过一次后重置）")
        except Exception:
            pass

    def _auto_click_streak_reset(self) -> None:
        try:
            data = self._state.data if self._state is not None else None
            if not isinstance(data, dict):
                return
            if data.get("auto_click_fail_streak"):
                data["auto_click_fail_streak"] = 0
                self._state.save()
        except Exception:
            pass

    # ---- 暂停 ----
    def _enter_pause(self, req: _PauseReq) -> None:
        self._pause_req = req
        self._pause_policy = req.policy
        self._paused_message = req.alert_message or req.detail or req.reason
        if self._paused_since_iso is None:
            self._paused_since_iso = self._now_iso()
        if self._scheduler is not None:
            mark = getattr(self._scheduler, "mark_pause_enter", None)
            if callable(mark):
                try:
                    _call_compat(mark, self._mono())
                except Exception:
                    pass
        human_pause = describe_pause_action(req.reason, self._paused_message, req.policy)
        ctx_hint = page_context_hint(self._page)
        self._paused_last_ctx = ctx_hint
        self._paused_last_ctx_check = self._mono()
        if self._status is not None:
            try:
                self._status.set_state("PAUSED", step="paused",
                                       detail=human_pause,
                                       last_error=self._paused_message,
                                       manual_since=None, manual_reason=None)
            except Exception:
                pass
        self._event("pause", {"reason": req.reason, "detail": req.detail,
                              "level": req.level, "policy": req.policy,
                              "post": req.post, "release_at": req.release_at})
        ctx_suffix = f"（{ctx_hint}）" if ctx_hint else ""
        self._emit("WARNING", f"【等待人工操作】程序已暂停：{human_pause}{ctx_suffix}")
        if self._alerts is not None and req.reason:
            try:
                self._alerts.raise_event(f"pause:{req.reason}", req.level or "strong",
                                         self._paused_message, repeat=True, defer=True)
            except Exception:
                pass

    def _step_paused(self, req, ctx=None):
        if req is None:
            req = _PauseReq("paused")
        if not isinstance(req, _PauseReq):
            req = _PauseReq(str(getattr(req, "reason", "paused") or "paused"),
                            str(getattr(req, "detail", "") or ""),
                            level=str(getattr(req, "level", "") or "strong"),
                            policy=str(getattr(req, "policy", "") or "EXIT_ONLY"))
        if self._pause_req is not req:
            self._enter_pause(req)
        while True:
            self._check_stop()
            recheck = self._recheck_requested.is_set()
            do_enter = self.mode == "single" and self._enter_requested.is_set()
            if self._start_requested.is_set():
                self._start_requested.clear()
            self._recheck_requested.clear()
            if self.mode == "single":
                self._enter_requested.clear()
            policy = req.policy or "EXIT_ONLY"
            do_recheck = False
            if policy == "EXIT_ONLY":
                if do_enter:
                    msg = self._paused_message or req.detail or req.reason
                    raise _StopReq(self._stop_code("paused_exit"), "paused_exit", None,
                                   "STOPPED", msg)
            elif policy == "ENTER_RECHECK":
                do_recheck = bool(recheck or do_enter)

            now = self._mono()
            greq = self._guards_tick(now)
            if greq is not None:
                if greq.reason != req.reason or greq.detail != req.detail or greq.policy != req.policy:
                    req = greq
                    self._enter_pause(req)
            if now - getattr(self, "_paused_last_ctx_check", 0.0) >= 2.0:
                self._paused_last_ctx_check = now
                new_ctx = page_context_hint(self._page)
                if new_ctx and new_ctx != getattr(self, "_paused_last_ctx", ""):
                    self._paused_last_ctx = new_ctx
                    self._emit("INFO", f"[外部/人工] 暂停期间检测到页面变化（{new_ctx}）")
            self._refresh_status()

            if do_recheck:
                resume_at = self._now_iso()
                pause_started = self._paused_since_iso or resume_at
                set_resume = getattr(self._scheduler, "set_resume", None)
                if callable(set_resume):
                    _call_compat(set_resume, "in_process_paused",
                                 pause_started_wall=pause_started, resume_at_wall=resume_at)
                self._resume_source = "in_process_paused"
                self._pause_started_wall = pause_started
                self._resume_at_wall = resume_at
                self._event("resume", {"source": "in_process_paused", "reason": req.reason})
                self._emit("INFO", f"recheck_requested reason={req.reason}")
                if self._alerts is not None:
                    try:
                        self._alerts.resolve_event(f"pause:{req.reason}")
                    except Exception:
                        pass
                rule = self._scheduler.rule_for(self.cfg.posts[0])
                try:
                    outcome = _call_compat(
                        self._booker.recover,
                        active_window_fn=lambda: self._scheduler.active_release(self._clock.now_lb()),
                        adapter=self._adapter, rule=rule)
                except egress_mod.BreakerError as exc:
                    req = self._pause_from_breaker(exc)
                    self._enter_pause(req)
                    continue
                except _StopReq:
                    raise
                except Exception as exc:
                    self._emit("WARNING", f"recovery_error: {type(exc).__name__}")
                    req = _PauseReq("recovery_error", type(exc).__name__, failed_stage="RUNNING")
                    self._enter_pause(req)
                    continue
                oaction = str(getattr(outcome, "action", "") or "") if outcome is not None else ""
                if oaction == "success":
                    return ("DONE", {})
                if oaction == "need_login":
                    self._login_resume_sample = None
                    return ("LOGIN", {})
                if oaction == "manual":
                    active = None
                    try:
                        active = self._scheduler.active_release(self._clock.now_lb())
                    except Exception:
                        active = None
                    self._manual.enter(str(getattr(outcome, "reason", "") or "challenge"),
                                       str(getattr(outcome, "detail", "") or ""),
                                       release=active[1] if active else None)
                    return ("MANUAL", {"stage": "recovery"})
                if oaction == "pause":
                    nr = _PauseReq(
                        str(getattr(outcome, "reason", "") or "paused"),
                        str(getattr(outcome, "detail", "") or ""),
                        level=str(getattr(outcome, "level", "") or "strong"),
                        policy=str(getattr(outcome, "policy", "") or "EXIT_ONLY"),
                        failed_stage="RUNNING")
                    if nr.reason != req.reason or nr.detail != req.detail or nr.policy != req.policy:
                        req = nr
                        self._enter_pause(req)
                    continue
                if oaction == "window_handoff":
                    dec = self._call_recover_window()
                    nxt = self._apply_recovery_decision(dec, "paused")
                    if nxt is not None:
                        return nxt
                    continue
                # proceed
                resume_event = bool(getattr(self._scheduler, "resume_event", False))
                if resume_event:
                    dec = self._call_recover_window()
                    nxt = self._apply_recovery_decision(dec, "paused")
                    if nxt is not None:
                        return nxt
                    resume_event = bool(getattr(self._scheduler, "resume_event", False))
                if resume_event:
                    freeze = getattr(self._scheduler, "resume_freeze", None)
                    if callable(freeze):
                        try:
                            _call_compat(freeze, self._mono(), self._clock.now_lb(),
                                         handled_window=False)
                        except Exception:
                            pass
                self._paused_since_iso = None
                self._pause_req = None
                self._pause_policy = None
                self._paused_message = ""
                self._mark_watching()
                if self._status is not None:
                    self._status.set_state("WATCH", step="watch", detail="守候中",
                                           manual_since=None, manual_reason=None,
                                           last_error=None)
                return ("WATCH", {})
            self._sleep(self.deps.pause_sleep)

    def _sleep_pause_req(self, *, post="", release=None, release_at="") -> _PauseReq:
        return _PauseReq("system_sleep", SLEEP_MESSAGE, level="critical", policy="EXIT_ONLY",
                         failed_stage="RUNNING", post=post, release_at=release_at,
                         release=release, alert_message=SLEEP_MESSAGE)

    def _pause_from_breaker(self, exc, *, post="", release=None, release_at="") -> _PauseReq:
        raw = str(getattr(exc, "reason", "") or "") or str(exc) or "breaker"
        if raw == "system_sleep":
            return self._sleep_pause_req(post=post, release=release, release_at=release_at)
        mapped = raw if raw.startswith("egress_") else f"egress_{raw}"
        return _PauseReq(mapped, EGRESS_PAUSE_DETAIL.format(raw=raw), level="strong",
                         policy="EXIT_ONLY", failed_stage="RUNNING", post=post,
                         release_at=release_at, release=release)

    # ---- 全局守护（§14.2/§14.4）----
    def _guards_tick(self, now_mono: float, *, now_lb=None, now_ub=None):
        now_wall = self._wall()
        if self._last_wall is not None and self._last_mono is not None:
            wall_delta = now_wall - self._last_wall
            mono_delta = now_mono - self._last_mono
            if not self._sleep_flag and (wall_delta - mono_delta) > 5.0:
                self._sleep_flag = True
                if self._guard is not None:
                    try:
                        self._guard.mark_sleeping()
                    except Exception:
                        pass
                if self._relay is not None:
                    try:
                        self._relay.stop()
                    except Exception:
                        pass
                if self._status is not None:
                    try:
                        self._status.update(relay_alive=False)
                    except Exception:
                        pass
                self._event("sleep_detected", {
                    "wall_delta": round(wall_delta, 3),
                    "mono_delta": round(mono_delta, 3),
                })
                self._emit("WARNING", "sleep_detected")
        self._last_wall = now_wall
        self._last_mono = now_mono
        if self._sleep_flag:
            return self._sleep_pause_req()

        if self._budget is not None and self._clock is not None:
            dec = None
            try:
                dec = _call_compat(self._budget.check, now_mono, self._clock)
            except Exception:
                dec = None
            if dec is not None:
                baction = str(getattr(dec, "action", "") or "")
                if baction == "stop":
                    if not self._budget_alerted:
                        self._budget_alerted = True
                        if self._alerts is not None:
                            try:
                                self._alerts.raise_event(
                                    "budget_expired", str(getattr(dec, "level", "") or "strong"),
                                    BUDGET_MESSAGE, repeat=False, defer=False)
                            except Exception:
                                pass
                    self._event("budget_state", {"state": "stop",
                                                 "reason": str(getattr(dec, "reason", "") or "")})
                    raise _StopReq(1, "budget_expired", "BUDGET", "STOPPED", BUDGET_MESSAGE)
                if baction == "extended" and self._budget_state != "extended":
                    self._budget_state = "extended"
                    if self._status is not None:
                        try:
                            self._status.update(budget_state="extended")
                        except Exception:
                            pass
                    self._event("budget_state", {"state": "extended",
                                                 "reason": str(getattr(dec, "reason", "") or "")})

        raw_breaker = ""
        if self._monitor is not None:
            try:
                snap = self._monitor.snapshot()
                raw_breaker = str(getattr(snap, "breaker", "") or "")
                if not raw_breaker and self._relay is not None:
                    alive = bool(self._relay.alive())
                    if not alive:
                        raw_breaker = "relay_stopped"
                    else:
                        fresh_fn = getattr(self._monitor, "egress_fresh", None)
                        if callable(fresh_fn):
                            fresh = bool(fresh_fn(now_mono))
                        else:
                            fresh = bool(getattr(snap, "fresh", True))
                        if not fresh:
                            raw_breaker = "stale"
            except Exception:
                raw_breaker = ""
        elif self._relay is not None:
            try:
                if not self._relay.alive():
                    raw_breaker = "relay_stopped"
            except Exception:
                raw_breaker = ""
        if raw_breaker:
            if raw_breaker == "system_sleep":
                if self._guard is not None:
                    try:
                        self._guard.mark_sleeping()
                    except Exception:
                        pass
                self._sleep_flag = True
                return self._sleep_pause_req()
            if self._relay is not None:
                try:
                    self._relay.stop()
                except Exception:
                    pass
                if self._status is not None:
                    try:
                        self._status.update(relay_alive=False)
                    except Exception:
                        pass
            mapped = raw_breaker if raw_breaker.startswith("egress_") else f"egress_{raw_breaker}"
            return _PauseReq(mapped, EGRESS_PAUSE_DETAIL.format(raw=raw_breaker),
                             level="strong", policy="EXIT_ONLY", failed_stage="RUNNING")

        if self._power is not None and (now_mono - self._last_caffeinate_check_mono) >= self.deps.caffeinate_check_seconds:
            self._last_caffeinate_check_mono = now_mono
            check = None
            try:
                fn = getattr(self._power, "check_assertion", None)
                if callable(fn):
                    check = fn()
            except Exception:
                check = None
            if check is not None:
                ok = bool(getattr(check, "ok", True))
                if not ok:
                    if self._status is not None:
                        try:
                            self._status.update(caffeinate_ok=False)
                        except Exception:
                            pass
                    return _PauseReq("caffeinate_lost", "防休眠失效，已暂停，请重启",
                                     level="critical", policy="EXIT_ONLY",
                                     failed_stage="RUNNING", alert_message="防休眠失效")
                if getattr(check, "degraded", False):
                    if not self._caffeinate_degraded_logged:
                        self._caffeinate_degraded_logged = True
                        self._emit("WARNING", "caffeinate_assertion=degraded")
                else:
                    self._caffeinate_ok = True

        if self._scheduler is not None and self._clock is not None:
            try:
                nlb = now_lb if now_lb is not None else self._clock.now_lb()
                nub = now_ub if now_ub is not None else self._clock.now_ub()
                night_now = bool(_call_compat(
                    self._scheduler.is_night, nlb, nub, self.cfg.pacing.night_rest))
            except Exception:
                night_now = self._night
            if night_now != self._night:
                self._night = night_now
                if self._status is not None:
                    try:
                        self._status.update(night_rest_active=night_now)
                    except Exception:
                        pass
                self._event("night_enter" if night_now else "night_exit",
                            {"at": self._now_iso()})
        return None

    def _refresh_status(self) -> None:
        if self._status is None:
            return
        fields: dict = {}
        try:
            if self._monitor is not None:
                snap = self._monitor.snapshot()
                state_val = getattr(snap, "state", None) or "verified"
                breaker = getattr(snap, "breaker", None)
                if breaker:
                    state_val = str(breaker)
                fields.update({
                    "egress_ip": getattr(snap, "ip", None) or None,
                    "egress_state": state_val,
                    "egress_country": getattr(snap, "country", None) or self._egress_country,
                    "egress_checked_at": self._iso_from_mono(getattr(snap, "checked_mono", None)),
                    "egress_valid_until": self._iso_from_mono(getattr(snap, "valid_until_mono", None)),
                    "egress_rtt_ms": getattr(snap, "rtt_ms", None),
                    "egress_error": getattr(snap, "error", None),
                })
            if self._relay is not None:
                try:
                    fields["relay_alive"] = bool(self._relay.alive())
                except Exception:
                    pass
            if self._budget is not None and self._clock is not None:
                try:
                    anchored = bool(getattr(self._clock, "anchored", True))
                except Exception:
                    anchored = True
                if anchored:
                    exp_iso = self._iso_from_mono(getattr(self._budget, "budget_expires_mono", None))
                    if exp_iso is None:
                        try:
                            val = self._budget.expires_at(self._clock)
                            if isinstance(val, datetime):
                                exp_iso = _iso_dt(val)
                            elif isinstance(val, str):
                                exp_iso = val
                        except Exception:
                            exp_iso = None
                    fields["budget_expires_at"] = exp_iso
                    hard_iso = self._iso_from_mono(getattr(self._budget, "hard_cap_mono", None))
                    fields["lifetime_hard_cap_at"] = hard_iso
                    fields["budget_state"] = self._budget_state
            if self._scheduler is not None and self._clock is not None:
                try:
                    summary = self._scheduler.next_release_summary(self._clock.now_lb())
                    if isinstance(summary, tuple) and len(summary) == 2:
                        npost, nrel = summary
                        fields["next_release_post"] = npost or None
                        fields["next_release_at"] = _iso_dt(getattr(nrel, "at", None)) if nrel is not None else None
                except Exception:
                    pass
            if self._state is not None:
                try:
                    fields["intent_pending"] = bool(self._state.data.get("pending_intent"))
                except Exception:
                    pass
            fields["caffeinate_ok"] = bool(self._caffeinate_ok)
            fields["night_rest_active"] = bool(self._night)
            fields["missed_release_at"] = self._missed_release_at
            fields["missed_releases"] = list(self._missed_releases)
            fields["late_recovered"] = bool(self._late_recovered_used)
            fields["late_recovered_at"] = self._late_recovered_at
            if self.cfg.reschedule_enabled:
                fields["reschedule"] = {
                    "enabled": True,
                    "reschedules_remaining": self.cfg.reschedule_remaining,
                    "min_advance_days": self.cfg.reschedule_min_advance_days,
                    "max_date": self.cfg.reschedule_max_date,
                }
            else:
                fields["reschedule"] = None
            fields["probe_warnings"] = list(self.cfg.probe_warnings)
            self._status.update(**fields)
        except Exception:
            pass

    def _on_egress_change(self, snapshot=None, *args) -> None:
        try:
            self._refresh_status()
            err = getattr(snapshot, "error", None)
            if err:
                self._egress_was_error = True
                self._emit("WARNING", f"代理探活失败（3 秒后重试）：{err}")
            elif self._egress_was_error and getattr(snapshot, "breaker", None) is None:
                self._egress_was_error = False
                ip = getattr(snapshot, "ip", None) or "--"
                rtt = getattr(snapshot, "rtt_ms", None)
                rtt_part = f"，延迟 {rtt:.0f}ms" if rtt is not None else ""
                self._emit("INFO", f"代理探活已恢复：出口 IP {ip}{rtt_part}")
        except Exception:
            pass

    def _on_sleep_detected(self, *args) -> None:
        self._sleep_flag = True

    def _update_route_status(self) -> None:
        if self._status is None or self._state is None:
            return
        try:
            rs = self._state.data.get("route_state") or {}
            route = rs.get("route") if rs.get("route") in {"interview", "waiver"} else None
            verified = bool(rs.get("verified")) and route is not None
            self._status.update(route=route, route_verified=verified)
        except Exception:
            pass

    def _verify_tick(self):
        try:
            reason = self._poll_stop()
            if reason:
                return BookResult(action="stop", reason=reason, detail="停止请求")
            now = self._mono()
            now_lb = self._clock.now_lb()
            now_ub = self._clock.now_ub()
            try:
                greq = self._guards_tick(now, now_lb=now_lb, now_ub=now_ub)
            except _StopReq as req:
                return BookResult(action="stop", reason=req.reason,
                                  detail=req.last_error or req.reason)
            if greq is not None:
                return BookResult(action="pause", reason=greq.reason, detail=greq.detail,
                                  level=greq.level, policy=greq.policy)
            self._refresh_status()
            return None
        except Exception as exc:
            self._emit("WARNING", f"verify_tick_failed: {type(exc).__name__}")
            return None

    def _mark_watching(self) -> None:
        if self._state is not None:
            try:
                self._state.set_phase("watching", save=True)
            except Exception as exc:
                self._emit("WARNING", f"set_phase_failed: {type(exc).__name__}")
        self._paused_since_iso = None
        self._pause_req = None
        self._pause_policy = None
        self._paused_message = ""

    # ---- 清理（所有退出路径）----
    def _cleanup(self, result: _Result) -> None:
        self._emit("INFO", f"正在清理运行资源（退出码={result.exit_code}，原因={result.exit_reason}）")
        try:
            if self._input is not None:
                self._input.stop()
        except Exception as exc:
            self._emit("WARNING", f"input_stop_failed: {type(exc).__name__}")
        try:
            if self._alerts is not None:
                self._alerts.stop()
        except Exception as exc:
            self._emit("WARNING", f"alerts_stop_failed: {type(exc).__name__}")
        try:
            if self._monitor is not None:
                self._monitor.stop()
        except Exception as exc:
            self._emit("WARNING", f"monitor_stop_failed: {type(exc).__name__}")
        if self._chrome is not None:
            should_close = (self.cfg.runtime.window_on_exit == "close") or (result.exit_code == 1)
            if should_close:
                try:
                    close_fn = getattr(self._chrome, "close", None)
                    if callable(close_fn):
                        _call_compat(close_fn, timeout=3.0)
                except Exception as exc:
                    self._emit("WARNING", f"chrome_close_failed: {type(exc).__name__}")
                if self._status is not None:
                    try:
                        self._status.update(chrome_running=False)
                    except Exception:
                        pass
                self._emit("INFO", f"Chrome 浏览器已关闭（PID {getattr(self._chrome, 'pid', None)}）")
            else:
                if self._status is not None:
                    try:
                        self._status.update(chrome_running=True)
                    except Exception:
                        pass
                self._emit("INFO", "chrome_kept window_on_exit=keep")
        try:
            self._safe_stop_relay()
        except Exception:
            pass
        try:
            if self._power is not None:
                stop_fn = getattr(self._power, "stop", None)
                if callable(stop_fn):
                    stop_fn()
        except Exception as exc:
            self._emit("WARNING", f"power_stop_failed: {type(exc).__name__}")
        if self._registered and self._registry is not None and self._claim is not None:
            try:
                key = self._claim.key() if hasattr(self._claim, "key") else None
                self._registry.release(key)
                self._event("registry_released", {
                    "instance_id": self.instance_id,
                    "egress_ip": getattr(self._claim, "egress_ip", None),
                })
            except Exception as exc:
                self._emit("WARNING", f"registry_release_failed: {type(exc).__name__}")
            self._registered = False
        if self._state is not None:
            try:
                save = getattr(self._state, "save", None)
                if callable(save):
                    save()
            except Exception as exc:
                self._emit("WARNING", f"state_save_failed: {type(exc).__name__}")
        try:
            if self._evidence is not None and self._state is not None:
                snap = self._state.copy() if hasattr(self._state, "copy") else self._state.data
                self._evidence.copy_state(snap)
        except Exception as exc:
            self._emit("WARNING", f"copy_state_failed: {type(exc).__name__}")
        if self._status is not None:
            try:
                self._status.finalize(
                    exit_code=int(result.exit_code),
                    exit_reason=str(result.exit_reason),
                    failed_stage=result.failed_stage,
                    state=result.exit_state,
                    last_error=result.last_error,
                )
            except Exception as exc:
                try:
                    self._evidence.log("WARNING", f"status_finalize_failed: {type(exc).__name__}")
                except Exception:
                    pass
                try:
                    try:
                        snap = self._status.snapshot()
                    except Exception:
                        snap = {}
                    if not isinstance(snap, dict):
                        snap = {}
                    evidence_run_id = getattr(self._evidence, "run_id", None) if self._evidence is not None else None
                    base = {
                        "version": 1,
                        "run_id": getattr(self._status, "run_id", None) or evidence_run_id,
                        "instance_id": self.instance_id,
                        "pid": self._pid(),
                        "process_create_time": self._process_create_time(),
                        "started_at": self._now_iso(),
                    }
                    merged = dict(base)
                    for key, value in snap.items():
                        if value is not None or key not in merged:
                            merged[key] = value
                    for key, value in base.items():
                        if not merged.get(key):
                            merged[key] = value
                    snap = merged
                    snap["exit_code"] = int(result.exit_code)
                    snap["exit_reason"] = str(result.exit_reason)
                    snap["failed_stage"] = result.failed_stage
                    snap["state"] = result.exit_state
                    snap["updated_at"] = self._now_iso()
                    if result.last_error is not None:
                        snap["last_error"] = result.last_error
                    payload = self.redactor.obj(snap)
                    path = self._evidence.status_path if self._evidence is not None else getattr(self._status, "path", None)
                    if path is not None:
                        _resolve("atomic_write_json")(path, payload, fsync=True)
                except Exception:
                    pass
            try:
                stop_evt = getattr(self._status, "_stop", None)
                if isinstance(stop_evt, threading.Event):
                    stop_evt.set()
            except Exception:
                pass
        self._emit("INFO", f"守候进程已退出（退出码={result.exit_code}，原因={result.exit_reason}）")


def _make_out(out, err):
    return (out if out is not None else sys.stdout,
            err if err is not None else sys.stderr)


def run_single(config_path, secrets_path, workdir=None, active_dir=None, *, deps=None,
               out=None, err=None, proxy_pool_path=None) -> int:
    deps = deps or RuntimeDeps()
    out_stream, err_stream = _make_out(out if out is not None else deps.out,
                                       err if err is not None else deps.err)
    redactor = Redactor()
    workdir_path = Path(workdir) if workdir is not None else REPO_ROOT
    pool: dict[str, dict] | None = None
    if proxy_pool_path:
        try:
            from .proxy import load_proxy_pool
            pool = load_proxy_pool(proxy_pool_path)
        except Exception as exc:
            _write_line(err_stream, f"[default] 代理池加载失败: {type(exc).__name__}: {exc}")
            return 1
    load_fn = deps.load_config_fn or _resolve("load_config")
    try:
        cfg = _call_compat(load_fn, str(config_path), str(secrets_path),
                           str(workdir_path), instance_id="default", redactor=redactor,
                           proxy_pool=pool)
    except Exception as exc:
        _write_line(err_stream, f"[default] 配置/凭据校验失败: {type(exc).__name__}")
        return 1
    active = Path(active_dir) if active_dir is not None else DEFAULT_ACTIVE_DIR
    runner = InstanceRunner(cfg, redactor=redactor, instance_id="default",
                            workdir=workdir_path, active_dir=active, mode="single",
                            deps=deps, out=out_stream, err=err_stream)
    try:
        return runner.run()
    except Exception as exc:
        _write_line(err_stream, f"[default] 单实例运行失败: {type(exc).__name__}")
        return 1


def run_worker(instances_path, instance_id, active_dir=None, *, deps=None,
               out=None, err=None) -> int:
    deps = deps or RuntimeDeps()
    out_stream, err_stream = _make_out(out if out is not None else deps.out,
                                       err if err is not None else deps.err)
    redactor = Redactor()
    try:
        spec = find_instance(str(instances_path), str(instance_id))
    except Exception as exc:
        _write_line(err_stream, f"[{instance_id}] 实例配置错误: {type(exc).__name__}")
        return 1
    pool: dict[str, dict] = {}
    try:
        from .instances import load_master_pool
        pool = load_master_pool(str(instances_path))
    except Exception as exc:
        _write_line(err_stream, f"[{instance_id}] 代理池加载失败: {type(exc).__name__}: {exc}")
        return 1
    load_fn = deps.load_config_fn or _resolve("load_config")
    try:
        cfg = _call_compat(load_fn, str(spec.config_real), str(spec.secrets_real),
                           str(spec.workdir_real), instance_id=spec.id, redactor=redactor,
                           proxy_pool=pool)
    except Exception as exc:
        _write_line(err_stream, f"[{instance_id}] 配置/凭据校验失败: {type(exc).__name__}")
        return 1
    active = Path(active_dir) if active_dir is not None else DEFAULT_ACTIVE_DIR
    runner = InstanceRunner(cfg, redactor=redactor, instance_id=spec.id,
                            workdir=spec.workdir_real, active_dir=active, mode="worker",
                            deps=deps, out=out_stream, err=err_stream)
    try:
        return runner.run()
    except Exception as exc:
        _write_line(err_stream, f"[{instance_id}] worker 运行失败: {type(exc).__name__}")
        return 1
