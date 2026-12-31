"""caffeinate 防休眠子进程与断言复检。"""
from __future__ import annotations

import os
import subprocess
import time
from dataclasses import dataclass


@dataclass(frozen=True)
class PowerCheck:
    ok: bool
    degraded: bool = False
    detail: str = ""


def assertion_contains_pid(text: str, pid: int) -> bool:
    needle = str(pid)
    lines = text.splitlines()
    for idx, line in enumerate(lines):
        if needle in line and ("caffeinate" in line.lower() or "PreventUserIdle" in line):
            return True
        if "PreventUserIdle" in line:
            block = "\n".join(lines[max(0, idx - 6): idx + 6])
            if needle in block and "caffeinate" in block.lower():
                return True
    return False


class Caffeinate:
    def __init__(self, owner_pid: int | None = None, *, popen=subprocess.Popen, sleep=time.sleep,
                 pid_alive=None, pmset_runner=None):
        self.owner_pid = owner_pid if owner_pid is not None else os.getpid()
        self._popen = popen
        self._sleep = sleep
        self._pid_alive = pid_alive
        self._pmset_runner = pmset_runner
        self.proc = None
        self.degraded = False
        self.pid: int | None = None

    def start(self) -> PowerCheck:
        try:
            self.proc = self._popen(["caffeinate", "-dimsu", "-w", str(self.owner_pid)],
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError as exc:
            return PowerCheck(False, detail="caffeinate_start_failed")
        self.pid = getattr(self.proc, "pid", None)
        self._sleep(0.3)
        if self.proc.poll() is not None:
            return PowerCheck(False, detail="caffeinate_exited")
        if not self._is_alive():
            return PowerCheck(False, detail="caffeinate_not_alive")
        return self.check_assertion()

    def _is_alive(self) -> bool:
        if self._pid_alive is not None:
            return bool(self._pid_alive(self.pid))
        try:
            import psutil
            return psutil.pid_exists(self.pid or -1)
        except Exception:
            return False

    def _pmset_text(self) -> str | None:
        if self._pmset_runner is not None:
            try:
                return self._pmset_runner()
            except Exception:
                return None
        try:
            result = subprocess.run(["pmset", "-g", "assertions"], capture_output=True, text=True, timeout=5)
            if result.returncode != 0:
                return None
            return result.stdout
        except (OSError, subprocess.SubprocessError):
            return None

    def check_assertion(self) -> PowerCheck:
        if self.proc is None or self.proc.poll() is not None or not self._is_alive():
            return PowerCheck(False, detail="caffeinate_lost")
        text = self._pmset_text()
        if text is None:
            self.degraded = True
            return PowerCheck(True, degraded=True, detail="caffeinate_assertion=degraded")
        if self.pid is not None and assertion_contains_pid(text, self.pid):
            return PowerCheck(True, detail="assertion_ok")
        if "PreventUserIdle" not in text:
            self.degraded = True
            return PowerCheck(True, degraded=True, detail="caffeinate_assertion=degraded")
        return PowerCheck(False, detail="assertion_missing")

    def stop(self) -> None:
        if self.proc is None:
            return
        try:
            if self.proc.poll() is None:
                self.proc.terminate()
                try:
                    self.proc.wait(timeout=2)
                except Exception:
                    self.proc.kill()
        except OSError:
            pass
        self.proc = None
