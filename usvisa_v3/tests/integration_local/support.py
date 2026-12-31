"""本机无网络集成测试辅助：隔离环境、私密文件、子进程与状态轮询。"""
from __future__ import annotations

import json
import os
import queue
import subprocess
import sys
import threading
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]


def isolated_env(tmp: Path) -> dict[str, str]:
    env = dict(os.environ)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["HOME"] = str(Path(tmp) / "home")
    return env


def write_private(path: Path, data: str) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    path.write_text(data, encoding="utf-8")
    os.chmod(path, 0o600)
    return path


def write_private_json(path: Path, payload) -> Path:
    return write_private(path, json.dumps(payload, ensure_ascii=False, indent=2))


def spawn(args: list[str], tmp: Path, **kwargs) -> subprocess.Popen:
    options = {
        "cwd": str(REPO_ROOT),
        "env": isolated_env(tmp),
        "stdin": subprocess.PIPE,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "text": True,
        "bufsize": 1,
    }
    options.update(kwargs)
    return subprocess.Popen(args, **options)


def run_cli(args: list[str], tmp: Path, *, timeout: float = 20.0):
    return subprocess.run(
        [sys.executable, "-m", "usvisa_v3", *args],
        cwd=str(REPO_ROOT),
        env=isolated_env(tmp),
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def cleanup_process(proc: subprocess.Popen | None) -> None:
    if proc is None:
        return
    try:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)
    except Exception:
        pass
    for name in ("stdin", "stdout", "stderr"):
        stream = getattr(proc, name, None)
        if stream is not None:
            try:
                stream.close()
            except Exception:
                pass


def read_line(stream, timeout: float = 10.0) -> str:
    box: queue.Queue = queue.Queue()

    def _read() -> None:
        try:
            box.put(stream.readline())
        except Exception:
            box.put("")

    threading.Thread(target=_read, daemon=True).start()
    try:
        line = box.get(timeout=timeout)
    except queue.Empty as exc:
        raise AssertionError("等待子进程输出超时") from exc
    if not line:
        raise AssertionError("子进程提前结束且无输出")
    return line.rstrip("\n")


def finish_process(proc: subprocess.Popen, timeout: float = 10.0) -> tuple[int, str, str]:
    try:
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            proc.kill()
            proc.wait(timeout=5)
        except Exception:
            pass
        raise AssertionError("子进程未在超时内退出")
    out = proc.stdout.read() if proc.stdout is not None else ""
    err = proc.stderr.read() if proc.stderr is not None else ""
    return int(proc.returncode), out or "", err or ""


def latest_status(workdir: Path) -> tuple[dict | None, Path | None]:
    runs = Path(workdir) / "runs"
    try:
        entries = sorted(
            (p for p in runs.iterdir() if p.is_dir()),
            key=lambda p: p.name,
            reverse=True,
        )
    except OSError:
        return None, None
    for entry in entries:
        path = entry / "status.json"
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            continue
        if isinstance(raw, dict) and isinstance(raw.get("state"), str) and raw["state"]:
            return raw, path
    return None, None


def wait_for_state(workdir: Path, state: str, proc: subprocess.Popen,
                   timeout: float = 15.0) -> tuple[dict, Path]:
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        raw, path = latest_status(workdir)
        if raw is not None:
            last = raw
            if raw.get("state") == state:
                return raw, path
        rc = proc.poll()
        if rc is not None:
            try:
                out, err = proc.communicate(timeout=2)
            except Exception:
                out, err = "", ""
            raise AssertionError(
                f"子进程提前退出 rc={rc} 最后状态={last and last.get('state')} "
                f"out={str(out)[-500:]} err={str(err)[-500:]}"
            )
        time.sleep(0.05)
    raise AssertionError(f"等待状态 {state} 超时，最后状态={last and last.get('state')}")


def snapshot_tree(root: Path) -> list[str]:
    root = Path(root)
    if not root.exists():
        return []
    items = []
    for path in sorted(root.rglob("*")):
        items.append(str(path.relative_to(root)))
    return items
