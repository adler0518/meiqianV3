"""多实例启动器：预检、派发 worker、stdin 命令路由、SIGINT 广播与退出码聚合。"""
from __future__ import annotations

import os
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from .instances import MasterConfigError, PreflightResult, preflight
from .paths import DEFAULT_ACTIVE_DIR

COMMANDS = {"ack", "recheck", "start", "exit"}
GRACE_SIGINT_SECONDS = 30.0
GRACE_SIGTERM_SECONDS = 5.0


@dataclass
class WorkerHandle:
    instance_id: str
    proc: object

    @property
    def alive(self) -> bool:
        return self.proc.poll() is None


def aggregate_exit_code(codes) -> int:
    values = [c for c in codes if c is not None]
    if any(c == 1 for c in values):
        return 1
    if any(c == 2 for c in values):
        return 2
    if any(c not in (0, None) for c in values):
        return 1
    return 0


def _write_worker(handle: WorkerHandle, command: str, out) -> bool:
    if not handle.alive:
        print(f"[启动器] 实例 [{handle.instance_id}] 已退出，忽略命令", file=out)
        return False
    try:
        stdin = handle.proc.stdin
        if stdin is None:
            return False
        stdin.write(command + "\n")
        stdin.flush()
        return True
    except (BrokenPipeError, OSError, ValueError):
        print(f"[启动器] 实例 [{handle.instance_id}] 管道不可写，忽略命令", file=out)
        return False


def _close_stdin(handle: WorkerHandle) -> None:
    try:
        if handle.proc.stdin is not None:
            handle.proc.stdin.close()
    except Exception:
        pass


def _mono_fn(mono, sleep):
    if mono is not None:
        return mono if callable(mono) else (lambda: float(mono.now()))
    clock = getattr(sleep, "clock", None)
    if clock is not None:
        for name in ("mono", "monotonic"):
            attr = getattr(clock, name, None)
            if callable(attr):
                return attr
    for name in ("mono", "monotonic"):
        attr = getattr(sleep, name, None)
        if callable(attr):
            return attr
    return time.monotonic


def _wait_exit(handles, timeout: float, sleep=time.sleep, *, mono=None) -> None:
    mono_fn = _mono_fn(mono, sleep)
    deadline = mono_fn() + timeout
    iterations = 0
    max_iterations = max(1, int(timeout / 0.05) + 100)
    while mono_fn() < deadline and iterations < max_iterations:
        iterations += 1
        if all(not h.alive or h.proc.poll() is not None for h in handles):
            return
        sleep(0.05)


def _terminate_all(handles, *, sig: int, grace: float, sleep=time.sleep, mono=None) -> None:
    for handle in handles:
        if handle.proc.poll() is None:
            try:
                handle.proc.send_signal(sig)
            except (OSError, ValueError):
                pass
    _wait_exit(handles, grace, sleep, mono=mono)


def _kill_all(handles) -> None:
    for handle in handles:
        if handle.proc.poll() is None:
            try:
                handle.proc.kill()
            except (OSError, ValueError):
                pass
    for handle in handles:
        try:
            handle.proc.wait(timeout=1.0)
        except Exception:
            pass


def run_launcher(master_path: str, active_dir: str | Path | None = None, *,
                 stdin=None, out=None, popen_factory=None, spawn_fn=None,
                 sleep=time.sleep, install_signal: bool = True, mono=None) -> int:
    out = out if out is not None else sys.stdout
    stdin = stdin if stdin is not None else sys.stdin
    active = str(Path(active_dir) if active_dir else DEFAULT_ACTIVE_DIR)

    try:
        result: PreflightResult = preflight(master_path)
    except MasterConfigError as exc:
        print(f"[启动器] 预检失败，不启动任何实例: {exc}", file=out)
        return 1
    except Exception as exc:
        print(f"[启动器] 预检失败，不启动任何实例: {type(exc).__name__}", file=out)
        return 1
    if not result.ok:
        print("[启动器] 预检失败，不启动任何实例：", file=out)
        for error in result.errors:
            print(f"  - {error}", file=out)
        return 1
    ids = [item.spec.id for item in result.enabled]
    print(f"[启动器] 预检通过：启用 {len(ids)} 个实例：{', '.join(ids)}", file=out)

    factory = popen_factory or spawn_fn or subprocess.Popen
    handles: list[WorkerHandle] = []
    for item in result.enabled:
        cmd = [sys.executable, "-m", "usvisa_v3", "--worker", "--instances",
               str(result.master_path), "--instance", item.spec.id, "--active-dir", active]
        try:
            proc = factory(cmd, stdin=subprocess.PIPE, stdout=None, stderr=None,
                           close_fds=True, text=True, bufsize=1)
        except OSError as exc:
            print(f"[启动器] 启动实例 [{item.spec.id}] 失败: {type(exc).__name__}", file=out)
            # fail-all：已启动的 worker 安全停止
            for handle in handles:
                _write_worker(handle, "exit", out)
            _close_stdin_all(handles)
            _wait_exit(handles, GRACE_SIGINT_SECONDS, sleep, mono=mono)
            _terminate_all(handles, sig=signal.SIGTERM, grace=GRACE_SIGTERM_SECONDS, sleep=sleep, mono=mono)
            _kill_all(handles)
            return 1
        handles.append(WorkerHandle(instance_id=item.spec.id, proc=proc))

    interrupted = threading.Event()
    eof = threading.Event()
    previous = None

    def on_sigint(signum, frame):
        interrupted.set()

    if install_signal:
        try:
            previous = signal.getsignal(signal.SIGINT)
            signal.signal(signal.SIGINT, on_sigint)
        except (ValueError, OSError):
            previous = None

    def read_stdin():
        try:
            for raw in stdin:
                line = raw.strip()
                if not line:
                    continue
                parts = line.split()
                if len(parts) == 2 and parts[0].casefold() == "ack" and parts[1].casefold() == "all":
                    for handle in handles:
                        if handle.alive:
                            _write_worker(handle, "ack", out)
                    continue
                if len(parts) == 2:
                    ident, cmd = parts[0], parts[1].casefold()
                    if cmd in COMMANDS:
                        target = next((h for h in handles if h.instance_id == ident), None)
                        if target is not None and target.alive:
                            _write_worker(target, cmd, out)
                        else:
                            print(f"[启动器] 未知/未启用/已退出实例或命令: {line}", file=out)
                        continue
                print(f"[启动器] 用法: <id> ack|recheck|start|exit 或 ack all", file=out)
        except Exception:
            pass
        finally:
            eof.set()

    reader = threading.Thread(target=read_stdin, name="launcher-stdin", daemon=True)
    reader.start()
    try:
        while True:
            if interrupted.is_set():
                for handle in handles:
                    if handle.alive:
                        try:
                            handle.proc.send_signal(signal.SIGINT)
                        except (OSError, ValueError):
                            pass
                _wait_exit(handles, GRACE_SIGINT_SECONDS, sleep, mono=mono)
                _terminate_all(handles, sig=signal.SIGTERM, grace=GRACE_SIGTERM_SECONDS, sleep=sleep, mono=mono)
                _kill_all(handles)
                print("[启动器] 已中断全部实例", file=out)
                return 130
            if eof.is_set():
                _close_stdin_all(handles)
                _wait_exit(handles, GRACE_SIGINT_SECONDS, sleep, mono=mono)
                _terminate_all(handles, sig=signal.SIGTERM, grace=GRACE_SIGTERM_SECONDS, sleep=sleep, mono=mono)
                _kill_all(handles)
                return aggregate_exit_code([h.proc.poll() for h in handles])
            if all(h.proc.poll() is not None for h in handles):
                return aggregate_exit_code([h.proc.poll() for h in handles])
            sleep(0.05)
    finally:
        if install_signal and previous is not None:
            try:
                signal.signal(signal.SIGINT, previous)
            except (ValueError, OSError):
                pass
        _close_stdin_all(handles)


def _close_stdin_all(handles) -> None:
    for handle in handles:
        _close_stdin(handle)
