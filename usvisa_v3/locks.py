"""单实例 flock、profile 锁检查与残留自有 Chrome 清理。"""
from __future__ import annotations

import errno
import fcntl
import os
import shutil
import time
from pathlib import Path

from .paths import Layout, ensure_dir, ensure_private_file

OWNER_FLAG = "--usvisa-v3"


class LockError(RuntimeError):
    pass


class ProfileOccupied(LockError):
    pass


class SingleInstanceLock:
    def __init__(self, path: Path):
        self.path = Path(path)
        ensure_dir(self.path.parent)
        if not self.path.exists():
            fd = os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600)
            os.close(fd)
        ensure_private_file(self.path)
        self._fd: int | None = None
        self._depth = 0

    def acquire(self) -> None:
        if self._depth:
            self._depth += 1
            return
        fd = os.open(self.path, os.O_RDWR)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            os.close(fd)
            if exc.errno in (errno.EACCES, errno.EAGAIN):
                raise LockError("本实例已在运行（run.lock 被占用）") from exc
            raise
        self._fd = fd
        self._depth = 1

    def release(self) -> None:
        if not self._depth:
            return
        self._depth -= 1
        if self._depth:
            return
        fd, self._fd = self._fd, None
        if fd is not None:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, exc_type, exc, tb):
        self.release()
        return False


def profile_path(layout: Layout, mode: str, *, fresh_profile_dir: Path | None = None) -> Path:
    if mode == "fresh":
        if fresh_profile_dir is None:
            raise ValueError("fresh 模式需要本次运行 profile 目录")
        return Path(fresh_profile_dir)
    return layout.persistent_profile


def check_profile_lock(profile: Path, *, workdir: Path | None = None) -> None:
    """检查 SingletonLock；仅当目标 PID 存活且命令行引用本 profile 时判定占用。"""
    import psutil

    lock = Path(profile) / "SingletonLock"
    if not lock.exists() and not lock.is_symlink():
        return
    try:
        target = os.readlink(lock) if lock.is_symlink() else ""
    except OSError:
        target = ""
    pid = None
    for part in target.split("-"):
        if part.isdigit():
            pid = int(part)
    if pid is not None:
        try:
            proc = psutil.Process(pid)
            alive = proc.is_running() and proc.status() != psutil.STATUS_ZOMBIE
            cmdline = proc.cmdline()
            owns = any(str(profile) in arg for arg in cmdline) and any(OWNER_FLAG in arg for arg in cmdline)
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
            alive, owns = False, False
        if alive and owns:
            raise ProfileOccupied("profile 已被占用")
    try:
        if lock.is_symlink() or lock.exists():
            lock.unlink()
    except OSError:
        pass


def cleanup_stale_fresh_profiles(layout: Layout, keep_run_dir: Path | None = None) -> int:
    count = 0
    if not layout.runs_dir.exists():
        return 0
    for entry in layout.runs_dir.iterdir():
        if not entry.is_dir():
            continue
        profile = entry / "profile"
        if not profile.exists():
            continue
        if keep_run_dir is not None and entry.resolve() == Path(keep_run_dir).resolve():
            continue
        try:
            check_profile_lock(profile)
            shutil.rmtree(profile)
            count += 1
        except ProfileOccupied:
            continue
        except OSError:
            continue
    return count


def cleanup_owned_chrome(workdir: Path, *, proc_iter=None, wait_seconds: float = 2.0) -> int:
    """仅终止同时带 --usvisa-v3 与本实例 profile 路径的 Chrome 主进程。"""
    import psutil

    workdir_text = str(Path(workdir).resolve())
    proc_iter = proc_iter or psutil.process_iter
    targets = []
    for proc in proc_iter(attrs=["pid", "name", "cmdline"]):
        try:
            info = proc.info if hasattr(proc, "info") else {}
            name = (info.get("name") or "").lower()
            cmdline = info.get("cmdline") or []
            if "chrome" not in name:
                continue
            args = [str(a) for a in cmdline]
            if any(a.startswith("--type=") for a in args):
                continue
            if OWNER_FLAG not in args:
                continue
            user_dirs = [a.split("=", 1)[1] for a in args if a.startswith("--user-data-dir=")]
            if not any((workdir_text in os.path.realpath(d)) or (d.startswith(workdir_text)) for d in user_dirs):
                continue
            targets.append(proc)
        except (psutil.Error, OSError):
            continue
    total = len(targets)
    for proc in targets:
        try:
            proc.terminate()
        except psutil.Error:
            pass
    deadline = time.monotonic() + wait_seconds
    while targets and time.monotonic() < deadline:
        targets = [p for p in targets if _alive(p)]
        if targets:
            time.sleep(0.1)
    for proc in targets:
        if not _alive(proc):
            continue
        try:
            proc.kill()
        except psutil.Error:
            pass
    return total


def _alive(proc) -> bool:
    try:
        return proc.is_running() and proc.status() != "zombie"
    except Exception:
        return False
