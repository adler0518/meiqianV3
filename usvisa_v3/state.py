"""持久状态 state.json 与窗口调度状态 release_state.json。"""
from __future__ import annotations

import copy
import json
import threading
from dataclasses import asdict, dataclass, fields
from datetime import datetime, timedelta
from pathlib import Path

from .evidence import atomic_write_json
from .releases import CHINA

WINDOW_BOOL_FIELDS = (
    "ready_checked", "warmup_attempted", "release_attempted", "release_ok",
    "release_no_data", "release_failed", "release_retry_used", "release_retry_ok",
    "release_retry_failed", "late_recovered_used", "late_recovered_ok",
    "late_recovered_failed", "missed_reported",
)


class StateError(RuntimeError):
    pass


class ReleaseStateCorrupt(StateError):
    pass


class ReleaseStateIOError(StateError):
    pass


def default_state(instance_id: str) -> dict:
    return {
        "version": 1,
        "instance_id": instance_id,
        "phase": "idle",
        "account_fingerprint": None,
        "official_booking": None,
        "pending_intent": None,
        "reschedule": None,
        "route_state": {
            "route": "auto", "verified": False, "observed_title_route": "",
            "source": None, "recorded_at": None,
        },
        "done_at": None,
        "last_run_id": None,
        "history": [],
        # CF 挑战自动点击：连续失败计数（≥3 次降级纯人工，人工通过一次后重置）
        "auto_click_fail_streak": 0,
    }


class PersistentState:
    def __init__(self, path: Path, instance_id: str, data: dict, *, valid: bool = True):
        self.path = Path(path)
        self.instance_id = instance_id
        self.data = data
        self.valid = valid
        self._lock = threading.RLock()

    @classmethod
    def load(cls, path: Path, instance_id: str) -> "PersistentState":
        path = Path(path)
        if not path.exists():
            return cls(path, instance_id, default_state(instance_id))
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise StateError("state.json 不可读或 JSON 非法") from exc
        if not isinstance(data, dict) or type(data.get("version")) is not int or data.get("version") != 1:
            raise StateError("state.json version 非法")
        if data.get("instance_id") != instance_id:
            raise StateError("state.json 的 instance_id 与当前实例不符")
        base = default_state(instance_id)
        base.update(data)
        if not isinstance(base.get("history"), list):
            base["history"] = []
        if not isinstance(base.get("route_state"), dict):
            base["route_state"] = default_state(instance_id)["route_state"]
        return cls(path, instance_id, base)

    def save(self, *, fsync: bool = True) -> None:
        with self._lock:
            try:
                atomic_write_json(self.path, self.data, fsync=fsync)
            except OSError as exc:
                raise StateError("state.json 写入失败") from exc

    def copy(self) -> dict:
        with self._lock:
            return copy.deepcopy(self.data)

    @property
    def phase(self) -> str:
        return self.data.get("phase", "idle")

    def set_phase(self, phase: str, *, save: bool = True) -> None:
        with self._lock:
            self.data["phase"] = phase
            if save:
                self.save()

    def set_account_fingerprint(self, fp: str) -> None:
        with self._lock:
            self.data["account_fingerprint"] = fp

    def set_last_run(self, run_id: str) -> None:
        with self._lock:
            self.data["last_run_id"] = run_id
            self.save()

    def set_route_state(self, route_state: dict) -> None:
        with self._lock:
            old = self.data.get("route_state")
            self.data["route_state"] = dict(route_state)
            try:
                self.save()
            except Exception:
                if old is None:
                    self.data.pop("route_state", None)
                else:
                    self.data["route_state"] = old
                raise

    def set_pending_intent(self, intent: dict) -> None:
        with self._lock:
            self.data["pending_intent"] = dict(intent)
            self._append_history("intent_created", f"{intent.get('action')} {intent.get('date')} {intent.get('time_slot')}")
            self.save()

    def clear_pending_intent(self, intent_id: str | None = None) -> bool:
        with self._lock:
            current = self.data.get("pending_intent")
            if current is None:
                return True
            if intent_id is not None and current.get("id") != intent_id:
                return False
            self.data["pending_intent"] = None
            self._append_history("intent_cleared", f"intent {intent_id or ''}".strip())
            self.save()
            return True

    def set_reschedule(self, value: dict | None) -> None:
        with self._lock:
            self.data["reschedule"] = copy.deepcopy(value)
            self.save()

    def _append_history(self, event: str, summary: str) -> None:
        history = self.data.setdefault("history", [])
        history.append({"at": datetime.now().astimezone().isoformat(timespec="seconds"), "event": event, "summary": summary})
        if len(history) > 100:
            del history[:-100]

    def mark_done(self, official_booking: dict, *, reschedule_new: dict | None = None) -> None:
        with self._lock:
            now = datetime.now().astimezone().isoformat(timespec="seconds")
            self.data["phase"] = "done"
            self.data["done_at"] = now
            self.data["official_booking"] = dict(official_booking)
            self.data["pending_intent"] = None
            if reschedule_new is not None:
                res = self.data.get("reschedule") or {}
                res["current_appointment"] = dict(reschedule_new)
                res["reschedules_remaining"] = max(0, int(res.get("reschedules_remaining", 1)) - 1)
                self.data["reschedule"] = res
            self._append_history("reschedule_success" if reschedule_new else "done",
                                 f"{official_booking.get('post')} {official_booking.get('date')} {official_booking.get('reference')}")
            self.save()


@dataclass
class WindowState:
    post: str
    release_at: str
    ready_checked: bool = False
    warmup_attempted: bool = False
    warmup_result: str | None = None
    release_attempted: bool = False
    release_ok: bool = False
    release_no_data: bool = False
    release_failed: bool = False
    release_retry_used: bool = False
    release_retry_ok: bool = False
    release_retry_failed: bool = False
    late_recovered_used: bool = False
    late_recovered_ok: bool = False
    late_recovered_failed: bool = False
    missed_reported: bool = False
    updated_at: str | None = None

    @property
    def key(self) -> str:
        return f"{self.post}|{self.release_at}"

    @property
    def window_ok(self) -> bool:
        return bool(self.release_ok or self.release_retry_ok or self.late_recovered_ok)

    @property
    def extra_used(self) -> bool:
        return bool(self.release_retry_used or self.late_recovered_used)

    @property
    def failed(self) -> bool:
        return bool(self.release_failed or self.release_retry_failed or self.late_recovered_failed)

    def as_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, key: str, raw: dict) -> "WindowState":
        if not isinstance(raw, dict):
            raise ReleaseStateCorrupt("窗口记录必须为对象")
        for name, kind in (("post", str), ("release_at", str)):
            if not isinstance(raw.get(name), kind):
                raise ReleaseStateCorrupt(f"窗口字段 {name} 类型非法")
        if f"{raw['post']}|{raw['release_at']}" != key:
            raise ReleaseStateCorrupt("窗口键与字段不一致")
        for name in WINDOW_BOOL_FIELDS:
            if name in raw and not isinstance(raw[name], bool):
                raise ReleaseStateCorrupt(f"窗口字段 {name} 类型非法")
        if "warmup_result" in raw and raw["warmup_result"] not in (None, "ok", "failed"):
            raise ReleaseStateCorrupt("warmup_result 非法")
        if "updated_at" in raw and raw["updated_at"] is not None and not isinstance(raw["updated_at"], str):
            raise ReleaseStateCorrupt("updated_at 非法")
        kwargs = {"post": raw["post"], "release_at": raw["release_at"],
                  "warmup_result": raw.get("warmup_result"), "updated_at": raw.get("updated_at")}
        for name in WINDOW_BOOL_FIELDS:
            kwargs[name] = raw.get(name, False)
        return cls(**kwargs)


class ReleaseStateStore:
    def __init__(self, path: Path, *, lock: threading.RLock | None = None):
        self.path = Path(path)
        self._lock = lock or threading.RLock()
        self.windows: dict[str, WindowState] = {}
        self.last_switch_at: float | None = None
        self.last_switch_wall: str | None = None
        self._load()

    def _load(self) -> None:
        if not self.path.exists():
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ReleaseStateCorrupt("release_state.json 不可读或 JSON 非法") from exc
        if not isinstance(raw, dict) or type(raw.get("version")) is not int or raw.get("version") != 1:
            raise ReleaseStateCorrupt("release_state.json version 非法")
        windows = raw.get("windows", {})
        if not isinstance(windows, dict):
            raise ReleaseStateCorrupt("release_state.windows 非法")
        for key, value in windows.items():
            if not isinstance(key, str):
                raise ReleaseStateCorrupt("release_state 窗口键非法")
            self.windows[key] = WindowState.from_dict(key, value)
        last = raw.get("last_switch_at")
        if last is not None and (isinstance(last, bool) or not isinstance(last, (int, float))):
            raise ReleaseStateCorrupt("last_switch_at 非法")
        self.last_switch_at = float(last) if last is not None else None
        last_wall = raw.get("last_switch_wall")
        if last_wall is not None and not isinstance(last_wall, str):
            raise ReleaseStateCorrupt("last_switch_wall 非法")
        self.last_switch_wall = last_wall

    def _payload(self) -> dict:
        return {
            "version": 1,
            "windows": {key: win.as_dict() for key, win in sorted(self.windows.items())},
            "last_switch_at": self.last_switch_at,
            "last_switch_wall": self.last_switch_wall,
        }

    def save(self) -> None:
        with self._lock:
            try:
                atomic_write_json(self.path, self._payload(), fsync=True)
            except OSError as exc:
                raise ReleaseStateIOError("release_state 写入失败") from exc

    def get(self, post: str, release_at_iso: str) -> WindowState | None:
        with self._lock:
            return self.windows.get(f"{post}|{release_at_iso}")

    def get_or_create(self, post: str, release_at_iso: str) -> WindowState:
        key = f"{post}|{release_at_iso}"
        with self._lock:
            win = self.windows.get(key)
            if win is None:
                win = WindowState(post=post, release_at=release_at_iso)
                self.windows[key] = win
            return win

    def touch(self, win: WindowState) -> None:
        win.updated_at = datetime.now(CHINA).isoformat(timespec="seconds")

    def mutate(self, win: WindowState, **changes) -> WindowState:
        with self._lock:
            for key, value in changes.items():
                if key in WINDOW_BOOL_FIELDS and isinstance(value, bool):
                    setattr(win, key, value)
                elif key in {"warmup_result", "updated_at"}:
                    setattr(win, key, value)
                else:
                    raise ReleaseStateCorrupt(f"非法窗口字段 {key}")
            self.touch(win)
            self.save()
            return win

    def mark_attempt(self, win: WindowState, field_name: str) -> WindowState:
        allowed = {"ready_checked", "warmup_attempted", "release_attempted", "release_retry_used", "late_recovered_used"}
        if field_name not in allowed:
            raise ValueError("非法尝试字段")
        with self._lock:
            if field_name in {"release_retry_used", "late_recovered_used"} and win.extra_used:
                raise ReleaseStateIOError("额外窗口额度已使用")
            setattr(win, field_name, True)
            self.touch(win)
            self.save()
            return win

    def mark_failed(self, win: WindowState, kind: str) -> WindowState:
        with self._lock:
            mapping = {
                "warmup": ("warmup_result", "failed"),
                "release_refresh": ("release_failed", True),
                "release_retry": ("release_retry_failed", True),
                "late_recovered": ("late_recovered_failed", True),
            }
            if kind not in mapping:
                raise ValueError("未知窗口失败类型")
            name, value = mapping[kind]
            setattr(win, name, value)
            self.touch(win)
            self.save()
            return win

    def mark_window_failed(self, win: WindowState, kind: str) -> WindowState:
        return self.mark_failed(win, kind)

    def record_switch(self, mono: float, wall: str) -> None:
        with self._lock:
            self.last_switch_at = float(mono)
            self.last_switch_wall = wall
            self.save()

    def cleanup(self, now: datetime | None = None, keep: int = 40) -> None:
        now = now or datetime.now(CHINA)
        cutoff = now - timedelta(hours=24)
        with self._lock:
            parsed = []
            for key, win in self.windows.items():
                try:
                    at = datetime.fromisoformat(win.release_at)
                except ValueError:
                    at = None
                if at is not None and at.tzinfo is None:
                    at = at.replace(tzinfo=CHINA)
                parsed.append((at, key))
            expired = {key for at, key in parsed if at is not None and at < cutoff}
            remaining = [(at, key) for at, key in parsed if key not in expired]
            if len(remaining) > keep:
                remaining.sort(key=lambda item: (item[0] or datetime.min.replace(tzinfo=CHINA)))
                extra = {key for _, key in remaining[: len(remaining) - keep]}
                expired |= extra
            if expired:
                for key in expired:
                    self.windows.pop(key, None)
                self.save()
