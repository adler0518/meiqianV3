"""探针归档读取与账号指纹。"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime
from pathlib import Path

from .paths import Layout, validate_private_mode

PROBE_NUMBERS = (1, 2, 3, 4)


class ProbeError(ValueError):
    pass


def account_fingerprint(username: str) -> str:
    raw = username.strip().casefold().encode("utf-8")
    return "sha256:" + hashlib.sha256(raw).hexdigest()[:16]


def member_fingerprint(name: str) -> str:
    normalized = " ".join(str(name).split()).upper()
    return "sha256:" + hashlib.sha256(("member|" + normalized).encode("utf-8")).hexdigest()[:16]


def session_fingerprint(server: str, user: str, sid: str) -> str:
    raw = f"session|{server.lower()}|{user}|{sid}".encode("utf-8")
    return "sha256:" + hashlib.sha256(raw).hexdigest()[:16]


def load_probe(layout: Layout, number: int, account_fp: str) -> dict | None:
    path = layout.probe_file(number)
    if not path.exists():
        return None
    try:
        validate_private_mode(path, f"P-{number}")
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ProbeError(f"P-{number} 归档不可读: {path}") from exc
    if not isinstance(raw, dict):
        raise ProbeError(f"P-{number} 归档格式非法")
    if raw.get("probe") != f"P-{number}":
        raise ProbeError(f"P-{number} 归档编号不匹配")
    completed = raw.get("completed_at")
    if not isinstance(completed, str):
        raise ProbeError(f"P-{number} 缺少 completed_at")
    try:
        parsed = datetime.fromisoformat(completed)
    except ValueError as exc:
        raise ProbeError(f"P-{number} completed_at 非法") from exc
    if parsed.tzinfo is None:
        raise ProbeError(f"P-{number} completed_at 必须带时区")
    if raw.get("account_fingerprint") != account_fp:
        return None
    if not isinstance(raw.get("observations", {}), dict):
        raise ProbeError(f"P-{number} observations 非法")
    if raw.get("result") != "verified":
        return None
    return raw


def probe_passed(probe: dict | None) -> bool:
    return bool(probe and probe.get("result") == "verified")
