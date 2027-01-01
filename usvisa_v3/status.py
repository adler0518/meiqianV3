"""runs/<ts>/status.json 的 1 秒心跳发布器。"""
from __future__ import annotations

import copy
import threading
import time
from datetime import datetime

from .evidence import atomic_write_json, iso_local

STATUS_HEARTBEAT_SECONDS = 1.0
STATUS_STALE_SECONDS = 5.0
STATUS_PROC_CREATE_TOLERANCE_SECONDS = 1.0

STATUS_DEFAULTS = {
    "version": 1, "run_id": None, "instance_id": "default", "pid": None, "process_create_time": None,
    "started_at": None, "updated_at": None, "state": "SELF_CHECK", "start_mode": "immediate",
    "scheduled_start_at": None, "scheduled_release_at": None,
    "exit_code": None, "exit_reason": None, "failed_stage": None,
    "step": "", "detail": "", "posts": [], "target_post": None, "member_count": 0,
    "route": None, "route_verified": False,
    "egress_ip": None, "initial_egress_ip": None, "expected_egress_ip": None,
    "egress_country": None, "egress_checked_at": None, "egress_valid_until": None, "egress_state": None,
    "egress_rtt_ms": None, "egress_error": None,
    "budget_expires_at": None, "lifetime_hard_cap_at": None, "run_elapsed_seconds": 0,
    "night_rest_active": False, "next_release_at": None, "next_release_post": None,
    "release_at": None, "last_release_at": None, "missed_release_at": None,
    "missed_releases": [], "late_recovered": False, "late_recovered_at": None,
    "release_retry_used": False, "release_retry_ok": False, "release_retry_failed": False,
    "intent_pending": False, "manual_since": None, "manual_reason": None,
    "last_error": None, "last_screenshot": None,
    "caffeinate_pid": None, "caffeinate_ok": False, "clock_offset_ms": None, "clock_uncertainty_ms": None,
    "chrome_pid": None, "chrome_running": False, "relay_alive": False,
    "reschedule": None, "highlight": None, "probe_warnings": [],
}


class StatusPublisher:
    def __init__(self, path, *, run_id: str, instance_id: str, start_mode: str,
                 scheduled_start_at: str | None = None, scheduled_release_at: str | None = None,
                 initial_state: str = "SELF_CHECK", step: str = "", detail: str = "",
                 posts=(), target_post: str | None = None, member_count: int = 0,
                 probe_warnings=(), pid: int | None = None, process_create_time: float | None = None,
                 redactor=None, heartbeat_seconds: float = STATUS_HEARTBEAT_SECONDS,
                 log_fn=None):
        self.path = path
        self.redactor = redactor
        self.log_fn = log_fn
        self.heartbeat_seconds = heartbeat_seconds
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._finalized = False
        self._waiting_for_start = initial_state == "SCHEDULED_WAIT"
        self._elapsed_base = None if self._waiting_for_start else time.monotonic()
        self._final_override = False
        now = iso_local()
        import os
        self._data = copy.deepcopy(STATUS_DEFAULTS)
        self._data.update({
            "run_id": run_id, "instance_id": instance_id,
            "pid": pid if pid is not None else os.getpid(),
            "process_create_time": process_create_time,
            "started_at": now, "updated_at": now, "state": initial_state,
            "start_mode": start_mode, "scheduled_start_at": scheduled_start_at,
            "scheduled_release_at": scheduled_release_at, "step": step, "detail": detail,
            "posts": list(posts), "target_post": target_post, "member_count": member_count,
            "probe_warnings": list(probe_warnings),
        })
        self._write()
        self._thread = threading.Thread(target=self._heartbeat, name=f"status-{instance_id}", daemon=True)
        self._thread.start()

    def _sanitize(self, data: dict) -> dict:
        if self.redactor is None:
            return data
        out = {}
        for key, value in data.items():
            if key in {"exit_code", "exit_reason", "failed_stage", "state", "start_mode"} and not isinstance(value, (str, int, type(None))):
                continue
            out[key] = self.redactor.obj(value) if isinstance(value, (str, list, dict)) else value
        return out

    def _elapsed_seconds(self) -> int:
        if self._waiting_for_start or self._elapsed_base is None:
            return 0
        return max(0, int(time.monotonic() - self._elapsed_base))

    def _write(self, *, finalizing: bool = False) -> None:
        with self._lock:
            payload = self._sanitize(copy.deepcopy(self._data))
            try:
                atomic_write_json(self.path, payload, fsync=False)
            except Exception as exc:
                if self.log_fn:
                    label = "status_finalize_failed" if finalizing else "status_heartbeat_write_failed"
                    self.log_fn("WARNING", f"{label}: {type(exc).__name__}")
                if finalizing:
                    raise

    def update(self, **fields) -> None:
        with self._lock:
            if self._finalized:
                return
            clean = {key: value for key, value in fields.items() if key in STATUS_DEFAULTS}
            self._data.update(clean)
            if self._waiting_for_start and self._data.get("state") != "SCHEDULED_WAIT":
                self._waiting_for_start = False
                self._elapsed_base = time.monotonic()
            self._data["updated_at"] = iso_local()
            self._data["run_elapsed_seconds"] = self._elapsed_seconds()
            self._write()

    def set_state(self, state: str, *, step: str | None = None, detail: str | None = None, **fields) -> None:
        payload = {"state": state, **fields}
        if step is not None:
            payload["step"] = step
        if detail is not None:
            payload["detail"] = detail
        self.update(**payload)

    def snapshot(self) -> dict:
        with self._lock:
            return copy.deepcopy(self._data)

    def _heartbeat(self) -> None:
        while not self._stop.wait(self.heartbeat_seconds):
            with self._lock:
                if self._finalized:
                    return
                self._data["updated_at"] = iso_local()
                self._data["run_elapsed_seconds"] = self._elapsed_seconds()
                self._write()

    def finalize(self, *, exit_code: int, exit_reason: str, failed_stage: str | None = None,
                 state: str | None = None, last_error: str | None = None) -> None:
        with self._lock:
            if self._finalized:
                return
            self._finalized = True
            self._stop.set()
            self._data["exit_code"] = exit_code
            self._data["exit_reason"] = exit_reason
            self._data["failed_stage"] = failed_stage
            if last_error is not None:
                self._data["last_error"] = last_error
            if state is not None:
                self._data["state"] = state
            self._data["updated_at"] = iso_local()
            self._data["run_elapsed_seconds"] = self._elapsed_seconds()
            self._write(finalizing=True)

    @property
    def finalized(self) -> bool:
        with self._lock:
            return self._finalized
