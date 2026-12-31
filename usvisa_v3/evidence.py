"""运行证据目录、原子写、日志与事件。"""
from __future__ import annotations

import json
import os
import tempfile
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from .paths import ensure_dir, ensure_private_file


def _fsync_dir(path: Path) -> None:
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def atomic_write_bytes(path: Path, data: bytes, *, fsync: bool = True) -> None:
    path = Path(path)
    ensure_dir(path.parent)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            if fsync:
                os.fsync(handle.fileno())
        os.replace(tmp, path)
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
        if fsync:
            _fsync_dir(path.parent)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def atomic_write_text(path: Path, text: str, *, fsync: bool = True) -> None:
    atomic_write_bytes(path, text.encode("utf-8"), fsync=fsync)


def atomic_write_json(path: Path, payload: Any, *, fsync: bool = True) -> None:
    atomic_write_text(path, json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n", fsync=fsync)


def read_json(path: Path) -> Any:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def iso_local(ts: float | None = None) -> str:
    return datetime.fromtimestamp(ts if ts is not None else time.time()).astimezone().isoformat(timespec="seconds")


class RunEvidence:
    """单次运行目录；所有文本经 Redactor 处理。"""

    def __init__(self, layout, run_id: str, instance_id: str, redactor):
        ensure_dir(layout.runs_dir)
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        base = layout.runs_dir / stamp
        suffix = 1
        while base.exists():
            suffix += 1
            base = layout.runs_dir / f"{stamp}-{suffix}"
        self.dir = ensure_dir(base)
        self.instance_id = instance_id
        self.run_id = run_id
        self.redactor = redactor
        self.status_path = self.dir / "status.json"
        self._log_path = ensure_private_file_or_create(self.dir / "run.log")
        self._events_path = ensure_private_file_or_create(self.dir / "events.jsonl")
        self._lock = threading.Lock()
        for sub in ("screenshots", "page", "state-snapshots"):
            ensure_dir(self.dir / sub)

    def log(self, level: str, message: str) -> None:
        line = f"{iso_local()} [{self.instance_id}] {level.upper()} {self.redactor.text(message)}\n"
        with self._lock:
            with self._log_path.open("a", encoding="utf-8") as handle:
                handle.write(line)
                handle.flush()

    def event(self, kind: str, data: dict | None = None, *, mono: float | None = None) -> dict:
        record = {
            "at": iso_local(),
            "mono": round(mono if mono is not None else time.monotonic(), 3),
            "run_id": self.run_id,
            "instance_id": self.instance_id,
            "type": kind,
            "data": self.redactor.obj(data or {}),
        }
        line = json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n"
        with self._lock:
            with self._events_path.open("a", encoding="utf-8") as handle:
                handle.write(line)
                handle.flush()
        return record

    def write_screenshot(self, name: str, data: bytes) -> Path:
        path = self.dir / "screenshots" / name
        atomic_write_bytes(path, data, fsync=True)
        return path

    def write_page(self, name: str, text: str) -> Path:
        path = self.dir / "page" / name
        atomic_write_text(path, self.redactor.text(text), fsync=True)
        return path

    def write_snapshot(self, name: str, state_dict: dict) -> Path:
        path = self.dir / "state-snapshots" / name
        atomic_write_json(path, self.redactor.obj(state_dict), fsync=True)
        return path

    def write_confirmation_json(self, data: dict) -> Path:
        path = self.dir / "confirmation.json"
        atomic_write_json(path, self.redactor.obj(data), fsync=True)
        return path

    def write_confirmation_text(self, text: str) -> Path:
        path = self.dir / "confirmation.txt"
        atomic_write_text(path, self.redactor.text(text), fsync=True)
        return path

    def copy_state(self, state_dict: dict) -> Path:
        path = self.dir / "state.json"
        atomic_write_json(path, self.redactor.obj(state_dict), fsync=True)
        return path

    def cleanup_old(self, retention_days: int, keep_current: bool = True) -> int:
        if retention_days < 0:
            return 0
        cutoff = time.time() - retention_days * 86400
        removed = 0
        for entry in self.dir.parent.iterdir():
            if not entry.is_dir() or entry.name.startswith("."):
                continue
            if keep_current and entry.resolve() == self.dir.resolve():
                continue
            try:
                if entry.stat().st_mtime < cutoff:
                    for child in sorted(entry.rglob("*"), reverse=True):
                        try:
                            if child.is_dir() and not child.is_symlink():
                                child.rmdir()
                            else:
                                child.unlink()
                        except OSError:
                            pass
                    entry.rmdir()
                    removed += 1
            except OSError:
                continue
        return removed


def ensure_private_file_or_create(path: Path) -> Path:
    path = Path(path)
    if not path.exists():
        fd = os.open(path, os.O_CREAT | os.O_WRONLY | os.O_APPEND, 0o600)
        os.close(fd)
    return ensure_private_file(path)
