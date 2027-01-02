"""终端输入端口：单实例回车语义 / worker 行命令与 EOF 停止。"""
from __future__ import annotations

import sys
import threading

WORKER_COMMANDS = {"ack", "recheck", "start", "exit", "check_now"}


class InputPort:
    def __init__(self, mode: str, on_command, *, stream=None, log_fn=None, start: bool = True,
                 ignore_eof: bool = False):
        if mode not in {"single", "worker"}:
            raise ValueError("mode 仅支持 single 或 worker")
        self.mode = mode
        self.on_command = on_command
        self.stream = stream if stream is not None else sys.stdin
        self.log = log_fn or (lambda level, message: None)
        self.ignore_eof = bool(ignore_eof)
        self._stop = threading.Event()
        self._thread = None
        if start:
            self._thread = threading.Thread(target=self._run, name="input-port", daemon=True)
            self._thread.start()

    def _run(self) -> None:
        try:
            while not self._stop.is_set():
                line = self.stream.readline()
                if line == "":
                    if self.mode == "worker" and not self.ignore_eof:
                        self._dispatch("exit", eof=True)
                    return
                text = line.strip()
                if self.mode == "worker":
                    cmd = text.casefold()
                    if cmd in WORKER_COMMANDS:
                        self._dispatch(cmd)
                    elif text:
                        self.log("INFO", f"忽略未知 worker 命令: {text[:40]}")
                else:
                    # 单实例终端：空行/回车（或非交互输入的一行）触发 Enter 语义
                    self._dispatch("enter")
        except Exception as exc:
            self.log("WARNING", f"stdin 读取结束: {type(exc).__name__}")
            if self.mode == "worker" and not self.ignore_eof:
                self._dispatch("exit", eof=True)

    def _dispatch(self, command: str, *, eof: bool = False) -> None:
        try:
            self.on_command(command, eof=eof)
        except Exception:
            pass

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=0.5)
