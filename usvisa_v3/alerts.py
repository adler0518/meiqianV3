"""每实例告警：终端/日志/系统通知、重复提醒、夜间静默与延迟汇总。"""
from __future__ import annotations

import subprocess
import threading
import time
from dataclasses import dataclass

from .config import RuntimeSettings
from .evidence import iso_local

TITLE_PREFIX = "美签守候 V4"
SOUNDS = {"strong": "Glass", "critical": "Basso"}


def osascript_quote(text: str) -> str:
    cleaned = " ".join(str(text).split())
    return cleaned.replace("\\", "\\\\").replace('"', '\\"')


def notification_script(instance_id: str, message: str, sound: str) -> str:
    title = osascript_quote(f"{TITLE_PREFIX} [{instance_id}]")
    body = osascript_quote(message)
    return f'display notification "{body}" with title "{title}" sound name "{osascript_quote(sound)}"'


def default_notify(title: str, message: str, sound: str, instance_id: str) -> None:
    # title 由调用方传入完整标题；osascript 通过 -e 参数传递，避免 shell 注入
    script = (f'display notification "{osascript_quote(message)}" with title '
              f'"{osascript_quote(title)}" sound name "{osascript_quote(sound)}"')
    subprocess.run(["osascript", "-e", script], check=False,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)


@dataclass
class AlertEvent:
    event_id: str
    level: str
    message: str
    created_mono: float
    repeats: int
    deferred: bool
    resolved: bool = False
    repeatable: bool = True


class AlertWorker:
    def __init__(self, instance_id: str, *, runtime: RuntimeSettings | None = None,
                 notify_fn=None, log_fn=None, event_fn=None, terminal_fn=None,
                 is_night=None, mono=time.monotonic, sleep=time.sleep,
                 start: bool = True):
        self.instance_id = instance_id
        self.runtime = runtime or RuntimeSettings()
        self._notify = notify_fn
        self._log = log_fn
        self._event = event_fn
        self._terminal = terminal_fn or (lambda line: print(line, flush=True))
        self._is_night = is_night or (lambda: False)
        self._mono = mono
        self._sleep = sleep
        self._lock = threading.RLock()
        self._events: dict[str, AlertEvent] = {}
        self._deferred_alerts: list[dict] = []
        self._stop = threading.Event()
        self._was_night = False
        self._thread = None
        if start:
            self._thread = threading.Thread(target=self._run, name=f"alerts-{instance_id}", daemon=True)
            self._thread.start()

    @property
    def deferred_alerts(self) -> list[dict]:
        with self._lock:
            return list(self._deferred_alerts)

    def _write_log(self, level: str, message: str) -> None:
        if self._log:
            try:
                self._log(level, message)
            except Exception:
                pass

    def _write_event(self, kind: str, data: dict) -> None:
        if self._event:
            try:
                self._event(kind, data)
            except Exception:
                pass

    def _terminal_line(self, level: str, message: str) -> None:
        self._terminal(f"{iso_local()} [{self.instance_id}] {level.upper()} {message}")

    def _send(self, level: str, message: str) -> None:
        sound = SOUNDS.get(level, "Glass")
        title = f"{TITLE_PREFIX} [{self.instance_id}]"
        if self._notify:
            try:
                self._notify(title, message, sound)
                return
            except Exception:
                pass
        if self._notify is None:
            try:
                default_notify(title, message, sound, self.instance_id)
            except Exception:
                pass

    def _emit_now(self, level: str, message: str, *, terminal: bool = True) -> None:
        self._terminal_line(level, message)
        self._write_log("WARNING" if level != "critical" else "ERROR", message)
        if level in {"strong", "critical"}:
            self._send(level, message)

    def raise_event(self, event_id: str, level: str, message: str, *, repeat: bool = True,
                    defer: bool = True, status_only: bool = False) -> None:
        if level == "info":
            self._write_log("INFO", message)
            self._write_event("alert_info", {"event_id": event_id, "message": message})
            return
        night = bool(self._is_night())
        now = self._mono()
        send_now = False
        log_only = False
        with self._lock:
            existing = self._events.get(event_id)
            if existing is not None and not existing.resolved:
                existing.message = message
                existing.level = level
                existing.repeatable = bool(repeat)
                if night and defer:
                    existing.deferred = True
                elif existing.deferred and not night:
                    existing.deferred = False
                    existing.repeats = max(1, existing.repeats)
                    send_now = True
                elif not night:
                    existing.deferred = False
                    send_now = True
                else:
                    log_only = True
            else:
                event = AlertEvent(event_id=event_id, level=level, message=message,
                                   created_mono=now, repeats=1 if not night else 0,
                                   deferred=night and defer, resolved=False,
                                   repeatable=bool(repeat))
                self._events[event_id] = event
                if night and defer:
                    log_only = True
                elif night:
                    log_only = True
                else:
                    send_now = True
            if night and defer:
                entry = {"event_id": event_id, "level": level, "message": message,
                         "at": iso_local()}
                if not any(d.get("event_id") == event_id for d in self._deferred_alerts):
                    self._deferred_alerts.append(entry)
        self._write_event("alert", {"event_id": event_id, "level": level, "message": message,
                                    "night": night, "deferred": night and defer})
        if status_only:
            return
        if send_now:
            self._terminal_line(level, message)
            self._write_log("WARNING" if level != "critical" else "ERROR", message)
            self._send(level, message)
        elif log_only:
            self._write_log("WARNING" if level != "critical" else "ERROR", message)
            if night and not defer:
                # 夜间致命退出事件：仅日志/状态/终端，不出声、不发通知
                self._terminal_line(level, message)

    def fatal_event(self, event_id: str, level: str, message: str) -> None:
        """致命退出事件：夜间仅日志/状态/终端，白天正常通知；不参与重复提醒。"""
        self.raise_event(event_id, level, message, repeat=False, defer=False)

    def resolve_event(self, event_id: str) -> None:
        with self._lock:
            event = self._events.get(event_id)
            if event is not None:
                event.resolved = True
                event.deferred = False
            self._deferred_alerts = [d for d in self._deferred_alerts if d.get("event_id") != event_id]
        self._write_event("alert_resolved", {"event_id": event_id})

    def ack_all(self) -> None:
        with self._lock:
            for event in self._events.values():
                event.resolved = True
                event.deferred = False
            self._deferred_alerts.clear()
        self._write_event("alert_ack_all", {"instance_id": self.instance_id})

    def flush_deferred(self) -> None:
        with self._lock:
            items = list(self._deferred_alerts)
            self._deferred_alerts.clear()
            for event in self._events.values():
                if event.deferred:
                    event.deferred = False
                    event.repeats = max(1, event.repeats)
            self._was_night = False
        if not items:
            return
        summary = "夜间汇总：" + "；".join(f"[{item['event_id']}] {item['message']}" for item in items)
        title = f"{TITLE_PREFIX} [{self.instance_id}]"
        self._terminal_line("strong", summary)
        self._write_log("WARNING", summary)
        self._write_event("alert_deferred_summary", {"instance_id": self.instance_id, "items": items})
        self._send("strong", summary)

    def _run(self) -> None:
        while not self._stop.wait(0.2):
            try:
                night = bool(self._is_night())
                if self._was_night and not night:
                    self.flush_deferred()
                self._was_night = night
                now = self._mono()
                due = []
                with self._lock:
                    for event in list(self._events.values()):
                        if event.resolved or event.deferred or not event.repeatable:
                            continue
                        if event.level not in {"strong", "critical"}:
                            continue
                        if event.repeats >= self.runtime.alert_max_repeats:
                            event.resolved = True
                            continue
                        if now - event.created_mono >= self.runtime.alert_repeat_seconds * event.repeats:
                            event.repeats += 1
                            due.append((event.event_id, event.level, event.message))
                for event_id, level, message in due:
                    self._terminal_line(level, f"重复提醒：{message}")
                    self._send(level, message)
                    self._write_event("alert_repeat", {"event_id": event_id, "level": level,
                                                       "message": message})
            except Exception:
                pass

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=1.0)
