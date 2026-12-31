"""用户级活动登记：flock、哈希指纹声明、过期清理与 fail-closed。"""
from __future__ import annotations

import fcntl
import json
import os
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path

import psutil

from .evidence import atomic_write_json, iso_local

PROC_CREATE_TOLERANCE = 1.0
LOCK_RETRY_SECONDS = 5.0
CLAIM_FIELDS = (
    "instance_id", "pid", "process_create_time", "account_fp", "member_fps",
    "proxy_session_fp", "egress_ip", "workdir_real", "registered_at", "updated_at",
)


class RegistryError(RuntimeError):
    pass


class RegistryConflict(RegistryError):
    def __init__(self, kind: str, instance_id: str):
        super().__init__(f"{kind}:{instance_id}")
        self.kind = kind
        self.instance_id = instance_id


@dataclass(frozen=True)
class Claim:
    instance_id: str
    pid: int
    process_create_time: float
    account_fp: str
    member_fps: tuple[str, ...]
    proxy_session_fp: str
    egress_ip: str
    workdir_real: str
    registered_at: str = field(default_factory=iso_local)
    updated_at: str = field(default_factory=iso_local)

    def key(self) -> tuple[str, int, float]:
        return (self.instance_id, int(self.pid), float(self.process_create_time))

    def to_dict(self) -> dict:
        raw = asdict(self)
        raw["member_fps"] = list(self.member_fps)
        return {key: raw[key] for key in CLAIM_FIELDS}


def _pid_alive_matching(pid: int, create_time: float) -> bool:
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return False
    try:
        proc = psutil.Process(pid)
        if not proc.is_running() or proc.status() == "zombie":
            return False
        return abs(proc.create_time() - float(create_time)) <= PROC_CREATE_TOLERANCE
    except (psutil.NoSuchProcess, psutil.ZombieProcess):
        return False
    except psutil.AccessDenied:
        # 无法确认创建时间时保守视为存活，避免误删
        return True
    except (psutil.Error, ValueError):
        return False


def _validate_claim_dict(raw: dict) -> dict:
    if not isinstance(raw, dict):
        raise RegistryError("active.json claim 非法")
    if set(raw.keys()) - set(CLAIM_FIELDS):
        raise RegistryError("active.json 含未知字段")
    for key in CLAIM_FIELDS:
        if key not in raw:
            raise RegistryError(f"active.json 缺少字段 {key}")
    if not isinstance(raw["instance_id"], str) or not raw["instance_id"]:
        raise RegistryError("active.json instance_id 非法")
    if isinstance(raw["pid"], bool) or not isinstance(raw["pid"], int) or raw["pid"] <= 0:
        raise RegistryError("active.json pid 非法")
    if isinstance(raw["process_create_time"], bool) or not isinstance(raw["process_create_time"], (int, float)):
        raise RegistryError("active.json process_create_time 非法")
    if not isinstance(raw["account_fp"], str) or not raw["account_fp"].startswith("sha256:"):
        raise RegistryError("active.json account_fp 非法")
    if not isinstance(raw["member_fps"], list) or not all(isinstance(x, str) for x in raw["member_fps"]):
        raise RegistryError("active.json member_fps 非法")
    for key in ("proxy_session_fp", "egress_ip", "workdir_real", "registered_at", "updated_at"):
        if not isinstance(raw[key], str):
            raise RegistryError(f"active.json {key} 非法")
    return {key: raw[key] for key in CLAIM_FIELDS}


class ActiveRegistry:
    def __init__(self, active_dir: str | Path):
        self.active_dir = Path(active_dir)
        self.path = self.active_dir / "active.json"
        self.lock_path = self.active_dir / "active.lock"
        self._ensure_dir()

    def _ensure_dir(self) -> None:
        if not self.active_dir.exists() and not self.active_dir.is_symlink():
            try:
                self.active_dir.mkdir(parents=True, mode=0o700)
                os.chmod(self.active_dir, 0o700)
            except FileExistsError:
                # 另一进程并发创建了目录，继续按既存目录校验
                pass
            except OSError as exc:
                raise RegistryError("无法创建活动登记目录") from exc
        if (self.active_dir.is_symlink()
                or not self.active_dir.exists()
                or not self.active_dir.is_dir()):
            raise RegistryError("活动登记目录非法")
        if self.active_dir.stat().st_mode & 0o077:
            raise RegistryError("活动登记目录权限过宽")

    def _check_file_private(self) -> None:
        if self.path.exists():
            st = os.lstat(self.path)
            if not os.path.isfile(self.path) or os.path.islink(self.path):
                raise RegistryError("active.json 必须为普通文件")
            if st.st_mode & 0o077:
                raise RegistryError("active.json 权限过宽")

    def _lock(self):
        fd = os.open(self.lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            os.chmod(self.lock_path, 0o600)
        except OSError:
            pass
        deadline = time.monotonic() + LOCK_RETRY_SECONDS
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return fd
            except OSError:
                if time.monotonic() >= deadline:
                    os.close(fd)
                    raise RegistryError("无法获取 active.lock")
                time.sleep(0.05)

    @staticmethod
    def _unlock(fd) -> None:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
        try:
            os.close(fd)
        except OSError:
            pass

    def _read(self) -> list[dict]:
        self._check_file_private()
        if not self.path.exists():
            return []
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise RegistryError("active.json 不可读或 JSON 非法") from exc
        if not isinstance(raw, dict) or raw.get("version") != 1 or not isinstance(raw.get("claims"), list):
            raise RegistryError("active.json 结构非法")
        return [_validate_claim_dict(item) for item in raw["claims"]]

    def _write(self, claims: list[dict]) -> None:
        # 字段白名单在写入前再次过滤
        clean = [{key: item[key] for key in CLAIM_FIELDS} for item in claims]
        try:
            atomic_write_json(self.path, {"version": 1, "claims": clean}, fsync=True)
        except OSError as exc:
            raise RegistryError("active.json 写入失败") from exc
        try:
            os.chmod(self.path, 0o600)
        except OSError:
            pass

    @staticmethod
    def _conflicts(claim: Claim, live: list[dict]) -> None:
        for other in live:
            if claim.instance_id == other["instance_id"]:
                raise RegistryConflict("instance_id", other["instance_id"])
            if claim.account_fp == other["account_fp"]:
                raise RegistryConflict("account_fp", other["instance_id"])
            if set(claim.member_fps) & set(other["member_fps"]):
                raise RegistryConflict("member_fps", other["instance_id"])
            if claim.proxy_session_fp == other["proxy_session_fp"]:
                raise RegistryConflict("proxy_session_fp", other["instance_id"])
            if claim.egress_ip and claim.egress_ip == other["egress_ip"]:
                raise RegistryConflict("egress_ip", other["instance_id"])
            if claim.workdir_real == other["workdir_real"]:
                raise RegistryConflict("workdir_real", other["instance_id"])

    def register(self, claim: Claim) -> None:
        fd = self._lock()
        try:
            claims = self._read()
            live = [item for item in claims if _pid_alive_matching(item["pid"], item["process_create_time"])]
            self._conflicts(claim, live)
            now = iso_local()
            entry = claim.to_dict()
            entry["registered_at"] = entry.get("registered_at") or now
            entry["updated_at"] = now
            live.append(entry)
            self._write(live)
        except RegistryError:
            raise
        except Exception as exc:
            raise RegistryError("活动登记失败") from exc
        finally:
            self._unlock(fd)

    def release(self, claim_key) -> None:
        fd = None
        try:
            fd = self._lock()
            claims = self._read()
            filtered = [item for item in claims
                        if (item["instance_id"], item["pid"], float(item["process_create_time"])) !=
                        (claim_key[0], int(claim_key[1]), float(claim_key[2]))]
            if len(filtered) != len(claims):
                self._write(filtered)
        except Exception:
            # 释放失败不阻断退出；残留由下次启动清理
            return
        finally:
            if fd is not None:
                self._unlock(fd)

    def read_claims(self) -> list[dict]:
        return self._read()
