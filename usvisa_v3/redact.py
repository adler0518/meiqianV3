"""秘密值脱敏，长值优先替换。"""
from __future__ import annotations

import threading


class Redactor:
    def __init__(self, secrets=()):
        self._lock = threading.Lock()
        self._values: list[str] = []
        for value in secrets:
            self.add(value)

    def add(self, value: str | None) -> None:
        if not value or len(value) < 2:
            return
        with self._lock:
            if value not in self._values:
                self._values.append(value)
                self._values.sort(key=len, reverse=True)

    def add_all(self, values) -> None:
        for value in values:
            self.add(value)

    def text(self, value) -> str:
        if value is None:
            return ""
        out = str(value)
        with self._lock:
            values = list(self._values)
        for secret in values:
            out = out.replace(secret, "[REDACTED]")
        return out

    def obj(self, value):
        if isinstance(value, str):
            return self.text(value)
        if isinstance(value, dict):
            return {self.text(k): self.obj(v) for k, v in value.items()}
        if isinstance(value, (list, tuple)):
            return [self.obj(v) for v in value]
        return value
