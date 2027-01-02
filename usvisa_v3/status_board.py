"""只读状态台：聚合实例视图、终端展示与可选回环只读页面。"""
from __future__ import annotations

import json
import os
import sys
import threading
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import psutil

STATUS_STALE_SECONDS = 5.0
PROC_CREATE_TOLERANCE_SECONDS = 1.0
STATUS_HEARTBEAT_SECONDS = 1.0
STATUS_PROC_CREATE_TOLERANCE_SECONDS = PROC_CREATE_TOLERANCE_SECONDS
DEFAULT_LOCAL_HOST = "127.0.0.1"

VIEW_FIELDS = (
    "instance_id", "state", "state_display", "step", "detail",
    "start_mode", "scheduled_start_at", "scheduled_release_at",
    "next_release_at", "next_release_post", "countdown_seconds",
    "worker_alive", "pid", "process_create_time", "heartbeat_age_seconds",
    "chrome_running", "chrome_pid", "relay_alive",
    "egress_state", "egress_ip", "budget_state", "budget_expires_at",
    "budget_remaining_seconds", "manual_required", "manual_reason", "manual_since",
    "manual_wait_seconds", "intent_pending", "last_error",
    "exit_code", "exit_reason", "failed_stage",
    "release_retry_used", "release_retry_ok", "release_retry_failed",
    "evidence_dir", "member_count", "missed_release_at", "missed_releases",
    "late_recovered", "route", "route_verified", "updated_at", "started_at",
    "run_id", "night_rest_active", "egress_checked_at", "egress_valid_until",
    "initial_egress_ip", "expected_egress_ip", "egress_country",
    "reschedule", "probe_warnings", "caffeinate_ok", "clock_offset_ms",
    "clock_uncertainty_ms", "active_registered", "target_post", "posts",
    "release_at", "last_release_at", "highlight",
    "run_elapsed_seconds", "lifetime_hard_cap_at", "caffeinate_pid", "last_screenshot",
    "late_recovered_at",
    "scavenge_enabled", "watch_mode", "next_poll_at",
    "last_check_at", "last_check_post", "last_check_result",
    "ready_lead_minutes", "post_release_grace_minutes",
)

_STATE_DISPLAY = {
    "SCHEDULED_WAIT": "计划等待启动",
    "SELF_CHECK": "启动自检",
    "FIRST_SCREEN": "首屏",
    "LOGIN": "登录",
    "RECOVERY": "恢复核对",
    "READY_CHECK": "正常守候",
    "WATCH": "正常守候",
    "FAST_READ": "放号窗口找号",
    "HIT": "放号窗口提交",
    "SUBMITTING": "放号窗口提交",
    "VERIFYING": "放号窗口核对",
    "WAITING_START": "等待手动 `start`",
    "MANUAL_WAIT": "需要你处理",
    "PAUSED": "已暂停",
    "STOPPING": "正在停止",
    "DONE": "已成功",
}

_TERMINAL_STATES = {"DONE", "STOPPED"}
_STARTUP_FAIL_STAGES = {"SELF_CHECK", "REGISTRY", "FIRST_SCREEN", "LOGIN"}

HTML_PAGE = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>美签守候 V4 状态台</title>
<style>
* { box-sizing: border-box; }
body { margin: 0; padding: 20px; font-family: -apple-system, BlinkMacSystemFont, "PingFang SC", "Helvetica Neue", sans-serif; color: #1f2328; }
h1 { font-size: 20px; margin: 0 0 16px 0; }
section.card { border: 1px solid #d0d7de; border-radius: 8px; padding: 14px 16px; margin: 0 0 14px 0; }
h2 { font-size: 16px; margin: 0 0 10px 0; }
dl { margin: 0; }
dl div { padding: 4px 0; border-top: 1px solid #eaeef2; }
dt { color: #57606a; font-size: 12px; }
dd { margin: 2px 0 0 0; font-size: 13px; word-break: break-all; }
p.empty { color: #57606a; font-size: 14px; }
</style>
</head>
<body>
<h1>美签守候 V4 状态台</h1>
<main id="app"><p class="empty">加载中...</p></main>
<script>
async function load() {
  const root = document.getElementById("app");
  try {
    const resp = await fetch("/api/status", {cache: "no-store"});
    if (!resp.ok) { return; }
    const data = await resp.json();
    const items = Array.isArray(data) ? data : (data.instances || []);
    const nodes = [];
    if (!items.length) {
      const p = document.createElement("p");
      p.className = "empty";
      p.textContent = "没有启用的实例";
      nodes.push(p);
    }
    for (const item of items) {
      const card = document.createElement("section");
      card.className = "card";
      const head = document.createElement("h2");
      head.textContent = String(item.instance_id || "") + " · " + String(item.state_display || "");
      card.appendChild(head);
      const dl = document.createElement("dl");
      for (const key of Object.keys(item)) {
        const val = item[key];
        if (val === null || val === undefined || val === "") { continue; }
        const row = document.createElement("div");
        const dt = document.createElement("dt");
        dt.textContent = key;
        const dd = document.createElement("dd");
        dd.textContent = (typeof val === "object") ? JSON.stringify(val) : String(val);
        row.appendChild(dt);
        row.appendChild(dd);
        dl.appendChild(row);
      }
      card.appendChild(dl);
      nodes.push(card);
    }
    root.replaceChildren.apply(root, nodes);
  } catch (err) {
    return;
  }
}
load();
setInterval(load, 1000);
</script>
</body>
</html>
"""


class StatusBoardError(ValueError):
    pass


def _to_epoch(value) -> float:
    if value is None:
        return time.time()
    if isinstance(value, datetime):
        return float(value.timestamp())
    try:
        return float(value)
    except (TypeError, ValueError):
        return time.time()


def _parse_iso(value) -> float | None:
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    try:
        return float(dt.timestamp())
    except (OverflowError, OSError, ValueError):
        return None


def _is_num(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _as_str(value) -> str | None:
    return value if isinstance(value, str) else None


def _as_bool(value) -> bool:
    return bool(value) if isinstance(value, bool) else False


def _as_int(value) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def _as_num(value) -> float | int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return value


def _collect_secret_values(raw: dict | None) -> list[str]:
    if not isinstance(raw, dict):
        return []
    whitelist = set(VIEW_FIELDS)
    secrets: list[str] = []

    def walk(value, *, depth: int = 0) -> None:
        if depth > 4:
            return
        if isinstance(value, str):
            text = value.strip()
            if len(text) >= 3:
                secrets.append(text)
        elif isinstance(value, dict):
            for k, v in value.items():
                if isinstance(k, str) and len(k) >= 3:
                    secrets.append(k)
                walk(v, depth=depth + 1)
        elif isinstance(value, (list, tuple)):
            for item in value:
                walk(item, depth=depth + 1)

    for key, value in raw.items():
        if key in whitelist:
            continue
        if key in {"version", "instance_id"}:
            continue
        walk(value)
    seen: set[str] = set()
    ordered: list[str] = []
    for item in sorted(secrets, key=len, reverse=True):
        if item not in seen:
            seen.add(item)
            ordered.append(item)
    return ordered


def _scrub(value, secret_values: list[str]):
    if isinstance(value, str):
        text = value
        for secret in secret_values:
            if secret and secret in text:
                text = text.replace(secret, "[REDACTED]")
        return text
    if isinstance(value, list):
        return [_scrub(item, secret_values) for item in value]
    if isinstance(value, dict):
        return {key: _scrub(val, secret_values) for key, val in value.items()}
    return value


def _clean_missed(value) -> list[dict]:
    out: list[dict] = []
    if not isinstance(value, list):
        return out
    for item in value:
        if not isinstance(item, dict):
            continue
        post = _as_str(item.get("post")) or ""
        release_at = _as_str(item.get("release_at")) or ""
        missed_at = _as_str(item.get("missed_at"))
        entry = {"post": post, "release_at": release_at}
        if missed_at:
            entry["missed_at"] = missed_at
        out.append(entry)
    return out


def _clean_reschedule(value) -> dict | None:
    if not isinstance(value, dict):
        return None
    out = {}
    if "enabled" in value:
        out["enabled"] = _as_bool(value.get("enabled"))
    for key in ("reschedules_remaining", "min_advance_days"):
        val = _as_int(value.get(key))
        if val is not None:
            out[key] = val
    max_date = _as_str(value.get("max_date"))
    if max_date is not None:
        out["max_date"] = max_date
    return out


def _clean_probe_warnings(value) -> list[str]:
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, str)]


def _clean_posts(value) -> list[str]:
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, str)]


def _clean_highlight(value) -> dict | None:
    if not isinstance(value, dict):
        return None
    out = {}
    for key in ("date", "time_slot", "kind", "text"):
        if key not in value:
            continue
        val = value.get(key)
        if isinstance(val, (str, int, float, bool)) or val is None:
            out[key] = val
    return out or None


def _active_registered(claims, instance_id: str, pid, process_create_time) -> bool:
    if not claims or not pid or not _is_num(process_create_time):
        return False
    for claim in claims:
        if not isinstance(claim, dict):
            continue
        if claim.get("instance_id") != instance_id:
            continue
        if claim.get("pid") != pid:
            continue
        ct = claim.get("process_create_time")
        if not _is_num(ct):
            continue
        if abs(float(ct) - float(process_create_time)) <= PROC_CREATE_TOLERANCE_SECONDS:
            return True
    return False


def _proc_liveness(pid, process_create_time, proc_factory=None) -> bool:
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return False
    if not _is_num(process_create_time):
        return False
    factory = proc_factory or psutil.Process
    try:
        proc = factory(pid)
        if hasattr(proc, "is_running"):
            try:
                if not proc.is_running():
                    return False
            except Exception:
                return False
        if hasattr(proc, "status"):
            try:
                if str(proc.status() or "") == "zombie":
                    return False
            except Exception:
                return False
        ct = float(proc.create_time())
        return abs(ct - float(process_create_time)) <= PROC_CREATE_TOLERANCE_SECONDS
    except Exception:
        return False


def _derive_display(raw: dict | None, *, unreadable: bool, state: str | None,
                    terminal: bool, exit_code, failed_stage, worker_alive: bool,
                    stale: bool) -> str:
    if unreadable:
        return "状态不可读"
    if raw is None:
        return "未启动"
    if state == "DONE":
        return "已成功"
    if state == "STOPPED":
        if exit_code == 0:
            return "已安全退出"
        if exit_code == 1:
            if failed_stage in _STARTUP_FAIL_STAGES:
                return "启动失败"
            return "异常退出"
        if exit_code in {2, 130}:
            return "已安全退出"
        return "异常退出"
    if terminal:
        if exit_code == 0:
            return "已成功"
        if exit_code == 1:
            if failed_stage in _STARTUP_FAIL_STAGES:
                return "启动失败"
            return "异常退出"
        if exit_code in {2, 130}:
            return "已安全退出"
        return "异常退出"
    if (not worker_alive) or stale:
        return "失联/异常退出"
    if state == "PAUSED":
        return "已暂停"
    if state in _STATE_DISPLAY:
        return _STATE_DISPLAY[state]
    return state or "未知"


def derive_view(raw_status: dict | None, *, instance_id: str, workdir=None,
                now=None, proc_factory=None, active_claims=None,
                evidence_dir=None, unreadable: bool = False) -> dict:
    now_ts = _to_epoch(now)
    raw = raw_status if isinstance(raw_status, dict) else None
    secret_values = _collect_secret_values(raw)

    state = _as_str(raw.get("state")) if raw is not None else None
    exit_code = _as_int(raw.get("exit_code")) if raw is not None else None
    failed_stage = _as_str(raw.get("failed_stage")) if raw is not None else None
    pid = _as_int(raw.get("pid")) if raw is not None else None
    process_create_time = _as_num(raw.get("process_create_time")) if raw is not None else None

    worker_alive = False
    if raw is not None:
        worker_alive = _proc_liveness(pid, process_create_time, proc_factory)
    heartbeat_age = None
    if raw is not None:
        updated = _parse_iso(raw.get("updated_at"))
        if updated is not None:
            heartbeat_age = max(0.0, round(now_ts - updated, 3))
    stale = heartbeat_age is None or heartbeat_age > STATUS_STALE_SECONDS

    terminal = raw is not None and (exit_code is not None or state in _TERMINAL_STATES)
    state_display = _derive_display(
        raw, unreadable=bool(unreadable and raw is None), state=state,
        terminal=bool(terminal), exit_code=exit_code, failed_stage=failed_stage,
        worker_alive=worker_alive, stale=stale)

    manual_reason = _as_str(raw.get("manual_reason")) if raw is not None else None
    manual_since = _as_str(raw.get("manual_since")) if raw is not None else None
    manual_required = bool(raw is not None and (state == "MANUAL_WAIT" or bool(manual_reason)))
    manual_wait_seconds = None
    if manual_since:
        since_ts = _parse_iso(manual_since)
        if since_ts is not None:
            manual_wait_seconds = max(0, int(now_ts - since_ts))

    budget_state = None
    budget_expires_at = None
    budget_remaining_seconds = None
    if raw is not None:
        if state == "SCHEDULED_WAIT":
            budget_state = "未开始"
            budget_expires_at = None
            budget_remaining_seconds = None
        else:
            exp_raw = _as_str(raw.get("budget_expires_at"))
            budget_expires_at = exp_raw
            exp_ts = _parse_iso(exp_raw)
            raw_budget = _as_str(raw.get("budget_state"))
            if exp_ts is None:
                budget_state = raw_budget
            elif exp_ts <= now_ts:
                budget_state = "已到期"
                budget_remaining_seconds = 0
            else:
                budget_remaining_seconds = int(exp_ts - now_ts)
                if raw_budget == "extended":
                    budget_state = "已延期"
                else:
                    budget_state = "正常"

    countdown_seconds = None
    if raw is not None:
        if state == "SCHEDULED_WAIT":
            target_raw = (_as_str(raw.get("scheduled_start_at"))
                          or _as_str(raw.get("scheduled_release_at")))
        else:
            target_raw = (_as_str(raw.get("next_release_at"))
                          or _as_str(raw.get("release_at"))
                          or _as_str(raw.get("scheduled_start_at")))
        target_ts = _parse_iso(target_raw)
        if target_ts is not None:
            countdown_seconds = max(0, int(target_ts - now_ts))

    member_count = 0
    if raw is not None:
        mc = _as_int(raw.get("member_count"))
        member_count = mc if (mc is not None and mc >= 0) else 0

    route = None
    if raw is not None:
        rv = _as_str(raw.get("route"))
        if rv in {"interview", "waiver"}:
            route = rv

    chrome_pid = _as_int(raw.get("chrome_pid")) if raw is not None else None
    chrome_running = False
    if raw is not None:
        if state == "SCHEDULED_WAIT":
            chrome_running = False
            chrome_pid = None
        else:
            chrome_running = _as_bool(raw.get("chrome_running"))

    proxy_alive = False
    if raw is not None and state != "SCHEDULED_WAIT":
        proxy_alive = _as_bool(raw.get("relay_alive"))

    egress_ip = None
    egress_state = None
    egress_checked_at = None
    egress_valid_until = None
    initial_egress_ip = None
    expected_egress_ip = None
    egress_country = None
    if raw is not None and state != "SCHEDULED_WAIT":
        egress_ip = _as_str(raw.get("egress_ip"))
        egress_state = _as_str(raw.get("egress_state"))
        egress_checked_at = _as_str(raw.get("egress_checked_at"))
        egress_valid_until = _as_str(raw.get("egress_valid_until"))
        initial_egress_ip = _as_str(raw.get("initial_egress_ip"))
        expected_egress_ip = _as_str(raw.get("expected_egress_ip"))
        egress_country = _as_str(raw.get("egress_country"))

    active_ok = _active_registered(active_claims, instance_id, pid, process_create_time)
    if raw is not None and state == "SCHEDULED_WAIT":
        active_ok = False

    evidence_value = evidence_dir
    if evidence_value is None and raw is not None:
        evidence_value = _as_str(raw.get("evidence_dir"))
    if isinstance(evidence_value, Path):
        evidence_value = str(evidence_value)

    view: dict[str, Any] = {
        "instance_id": instance_id,
        "state": state,
        "state_display": state_display,
        "step": _as_str(raw.get("step")) if raw is not None else None,
        "detail": _as_str(raw.get("detail")) if raw is not None else None,
        "start_mode": _as_str(raw.get("start_mode")) if raw is not None else None,
        "scheduled_start_at": _as_str(raw.get("scheduled_start_at")) if raw is not None else None,
        "scheduled_release_at": _as_str(raw.get("scheduled_release_at")) if raw is not None else None,
        "next_release_at": _as_str(raw.get("next_release_at")) if raw is not None else None,
        "next_release_post": _as_str(raw.get("next_release_post")) if raw is not None else None,
        "countdown_seconds": countdown_seconds,
        "worker_alive": bool(worker_alive),
        "pid": pid,
        "process_create_time": process_create_time,
        "heartbeat_age_seconds": heartbeat_age,
        "chrome_running": bool(chrome_running),
        "chrome_pid": chrome_pid,
        "relay_alive": bool(proxy_alive),
        "egress_state": egress_state,
        "egress_ip": egress_ip,
        "budget_state": budget_state,
        "budget_expires_at": budget_expires_at,
        "budget_remaining_seconds": budget_remaining_seconds,
        "manual_required": bool(manual_required),
        "manual_reason": manual_reason,
        "manual_since": manual_since,
        "manual_wait_seconds": manual_wait_seconds,
        "intent_pending": bool(raw is not None and _as_bool(raw.get("intent_pending"))),
        "last_error": _as_str(raw.get("last_error")) if raw is not None else None,
        "exit_code": exit_code,
        "exit_reason": _as_str(raw.get("exit_reason")) if raw is not None else None,
        "failed_stage": failed_stage,
        "release_retry_used": bool(raw is not None and _as_bool(raw.get("release_retry_used"))),
        "release_retry_ok": bool(raw is not None and _as_bool(raw.get("release_retry_ok"))),
        "release_retry_failed": bool(raw is not None and _as_bool(raw.get("release_retry_failed"))),
        "evidence_dir": evidence_value,
        "member_count": member_count,
        "missed_release_at": _as_str(raw.get("missed_release_at")) if raw is not None else None,
        "missed_releases": _clean_missed(raw.get("missed_releases")) if raw is not None else [],
        "late_recovered": bool(raw is not None and _as_bool(raw.get("late_recovered"))),
        "late_recovered_at": _as_str(raw.get("late_recovered_at")) if raw is not None else None,
        "route": route,
        "route_verified": bool(raw is not None and _as_bool(raw.get("route_verified"))),
        "updated_at": _as_str(raw.get("updated_at")) if raw is not None else None,
        "started_at": _as_str(raw.get("started_at")) if raw is not None else None,
        "run_id": _as_str(raw.get("run_id")) if raw is not None else None,
        "night_rest_active": bool(raw is not None and _as_bool(raw.get("night_rest_active"))),
        "egress_checked_at": egress_checked_at,
        "egress_valid_until": egress_valid_until,
        "initial_egress_ip": initial_egress_ip,
        "expected_egress_ip": expected_egress_ip,
        "egress_country": egress_country,
        "reschedule": _clean_reschedule(raw.get("reschedule")) if raw is not None else None,
        "probe_warnings": _clean_probe_warnings(raw.get("probe_warnings")) if raw is not None else [],
        "caffeinate_ok": bool(raw is not None and _as_bool(raw.get("caffeinate_ok"))),
        "clock_offset_ms": _as_num(raw.get("clock_offset_ms")) if raw is not None else None,
        "clock_uncertainty_ms": _as_num(raw.get("clock_uncertainty_ms")) if raw is not None else None,
        "active_registered": bool(active_ok),
        "target_post": _as_str(raw.get("target_post")) if raw is not None else None,
        "posts": _clean_posts(raw.get("posts")) if raw is not None else [],
        "release_at": _as_str(raw.get("release_at")) if raw is not None else None,
        "last_release_at": _as_str(raw.get("last_release_at")) if raw is not None else None,
        "highlight": _clean_highlight(raw.get("highlight")) if raw is not None else None,
        "run_elapsed_seconds": _as_num(raw.get("run_elapsed_seconds")) if raw is not None else None,
        "lifetime_hard_cap_at": _as_str(raw.get("lifetime_hard_cap_at")) if raw is not None else None,
        "caffeinate_pid": _as_int(raw.get("caffeinate_pid")) if raw is not None else None,
        "last_screenshot": _as_str(raw.get("last_screenshot")) if raw is not None else None,
    }
    if raw is not None and state == "SCHEDULED_WAIT":
        view["run_elapsed_seconds"] = 0
        view["lifetime_hard_cap_at"] = None
        view["caffeinate_pid"] = None
    if unreadable and raw is None:
        view["state"] = None
        view["state_display"] = "状态不可读"
        view["worker_alive"] = False
        view["heartbeat_age_seconds"] = None
        view["budget_state"] = None
        view["evidence_dir"] = None
    if secret_values:
        view = _scrub(view, secret_values)
    return {key: view.get(key) for key in VIEW_FIELDS}


def load_master_sources(instances_path) -> list[tuple[str, Path]]:
    path = Path(instances_path)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise StatusBoardError("总配置不可读或 JSON 非法") from exc
    if (not isinstance(raw, dict) or type(raw.get("version")) is not int
            or raw.get("version") != 1):
        raise StatusBoardError("总配置格式非法")
    items = raw.get("instances")
    if not isinstance(items, list):
        raise StatusBoardError("总配置缺少实例列表")
    base = path.resolve().parent
    result: list[tuple[str, Path]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        if item.get("enabled") is not True:
            continue
        ident = item.get("id")
        if not isinstance(ident, str) or not ident.strip():
            continue
        wd = item.get("workdir")
        if isinstance(wd, str) and wd.strip():
            wd_path = Path(os.path.expanduser(wd))
            if not wd_path.is_absolute():
                wd_path = base / wd_path
        else:
            wd_path = base / "instances" / ident
        result.append((ident, wd_path))
    return result


def _read_active_claims(active_dir) -> list:
    base = Path(active_dir) if active_dir is not None else (Path.home() / ".usvisa_v3" / "active")
    path = base / "active.json"
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return []
    if isinstance(raw, dict):
        claims = raw.get("claims")
    elif isinstance(raw, list):
        claims = raw
    else:
        claims = []
    if not isinstance(claims, list):
        return []
    return [item for item in claims if isinstance(item, dict)]


def _read_latest_status(runs_dir: Path):
    try:
        entries = list(os.scandir(runs_dir))
    except FileNotFoundError:
        return None, None, False
    except OSError:
        return None, None, True
    dirs = []
    for entry in entries:
        try:
            if entry.name.startswith("."):
                continue
            if entry.is_dir():
                dirs.append(entry)
        except OSError:
            continue
    if not dirs:
        return None, None, False
    dirs.sort(key=lambda item: item.name, reverse=True)
    for entry in dirs:
        status_path = Path(entry.path) / "status.json"
        try:
            raw = json.loads(status_path.read_text(encoding="utf-8"))
        except Exception:
            continue
        if isinstance(raw, dict) and isinstance(raw.get("state"), str) and raw.get("state"):
            return raw, str(entry.path), False
    return None, None, True


def _iter_sources(specs):
    def _as_path(value):
        if not isinstance(value, (str, os.PathLike)):
            return None
        try:
            return Path(value)
        except (TypeError, ValueError):
            return None

    for item in specs or ():
        if isinstance(item, (tuple, list)) and len(item) >= 2:
            path = _as_path(item[1])
            if path is not None:
                yield str(item[0]), path
            continue
        ident = getattr(item, "id", None)
        workdir = getattr(item, "workdir", None)
        if ident is not None and workdir is not None:
            path = _as_path(workdir)
            if path is not None:
                yield str(ident), path
            continue
        if isinstance(item, dict):
            ident = item.get("id") or item.get("instance_id")
            workdir = item.get("workdir")
            if ident is not None and workdir is not None:
                path = _as_path(workdir)
                if path is not None:
                    yield str(ident), path


def collect_views(specs, *, active_dir=None, now=None, proc_factory=None) -> list[dict]:
    claims = _read_active_claims(active_dir)
    views: list[dict] = []
    for ident, workdir in _iter_sources(specs):
        try:
            runs_dir = Path(workdir) / "runs"
            raw, evidence_dir, unreadable = _read_latest_status(runs_dir)
            view = derive_view(
                raw, instance_id=ident, workdir=workdir, now=now,
                proc_factory=proc_factory, active_claims=claims,
                evidence_dir=evidence_dir, unreadable=unreadable)
        except Exception:
            view = derive_view(
                None, instance_id=ident, workdir=workdir, now=now,
                proc_factory=proc_factory, active_claims=claims,
                evidence_dir=None, unreadable=True)
        views.append(view)
    return views


def _fmt_duration(seconds) -> str:
    if seconds is None:
        return "--"
    total = int(max(0, seconds))
    return f"{total // 60} 分 {total % 60} 秒"


def format_text(views: list[dict]) -> str:
    lines: list[str] = []
    if not views:
        return "没有启用的实例"
    for view in views:
        head = f"[{view.get('instance_id')}] {view.get('state_display')}"
        detail = view.get("detail")
        if detail:
            head += f" | {detail}"
        lines.append(head)
        if view.get("step"):
            lines.append(f"  步骤: {view.get('step')}")
        if view.get("start_mode") == "before_release" or view.get("scheduled_start_at"):
            lines.append(
                f"  计划启动: {view.get('scheduled_start_at') or '--'}"
                f" | 目标放号: {view.get('scheduled_release_at') or '--'}"
                f" | 目标领馆: {view.get('target_post') or '--'}")
        if view.get("next_release_at"):
            lines.append(
                f"  下次放号: {view.get('next_release_post') or '--'}"
                f" {view.get('next_release_at')}")
        if view.get("countdown_seconds") is not None:
            lines.append(f"  倒计时: {_fmt_duration(view.get('countdown_seconds'))}")
        alive = "是" if view.get("worker_alive") else "否"
        heartbeat = view.get("heartbeat_age_seconds")
        hb_text = f"{heartbeat} 秒" if heartbeat is not None else "未知"
        lines.append(
            f"  存活: {alive} | PID: {view.get('pid') if view.get('pid') is not None else '--'}"
            f" | 心跳年龄: {hb_text}")
        chrome = "运行中" if view.get("chrome_running") else "未运行"
        proxy_text = "存活" if view.get("relay_alive") else "未存活"
        lines.append(
            f"  浏览器: {chrome} | 代理: {proxy_text}"
            f" | 出口: {view.get('egress_ip') or '--'}"
            f" ({view.get('egress_state') or '--'})")
        budget = view.get("budget_state") or "--"
        if view.get("budget_remaining_seconds") is not None:
            budget += f"（剩余 {_fmt_duration(view.get('budget_remaining_seconds'))}）"
        if view.get("budget_expires_at"):
            budget += f" | 到期 {view.get('budget_expires_at')}"
        lines.append(f"  预算: {budget}")
        if view.get("manual_required"):
            lines.append(
                f"  需要人工: {view.get('manual_reason') or '--'}"
                f" | 已等待: {_fmt_duration(view.get('manual_wait_seconds'))}")
        if view.get("intent_pending"):
            lines.append("  待核对意图: 是")
        flags = []
        if view.get("release_retry_used"):
            flags.append("补刷已用")
        if view.get("release_retry_ok"):
            flags.append("补刷成功")
        if view.get("release_retry_failed"):
            flags.append("补刷失败")
        if view.get("late_recovered"):
            flags.append("恢复补读")
        if flags:
            lines.append("  窗口标记: " + "/".join(flags))
        if view.get("missed_release_at"):
            lines.append(f"  最近错过窗口: {view.get('missed_release_at')}")
        if view.get("exit_code") is not None:
            lines.append(
                f"  退出: code={view.get('exit_code')} reason={view.get('exit_reason') or '--'}"
                f" stage={view.get('failed_stage') or '--'}")
        if view.get("last_error"):
            lines.append(f"  最近错误: {view.get('last_error')}")
        if view.get("evidence_dir"):
            lines.append(f"  证据目录: {view.get('evidence_dir')}")
        lines.append(
            f"  成员数: {view.get('member_count', 0)} | 活动登记: "
            f"{'是' if view.get('active_registered') else '否'}")
    return "\n".join(lines)


class _StatusHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    provider = None

    def log_message(self, format, *args):
        return

    def _send(self, code: int, body: str, content_type: str, *, head: bool = False,
              extra: dict | None = None) -> None:
        data = body.encode("utf-8") if isinstance(body, str) else (body or b"")
        try:
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            if extra:
                for key, value in extra.items():
                    self.send_header(key, value)
            self.end_headers()
            if not head and data:
                self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError, OSError):
            return

    def _not_found(self, *, head: bool = False) -> None:
        self._send(404, "Not Found", "text/plain; charset=utf-8", head=head)

    def _send_405(self, *, head: bool = False) -> None:
        self.close_connection = True
        self._send(405, "Method Not Allowed", "text/plain; charset=utf-8", head=head,
                   extra={"Allow": "GET, HEAD", "Connection": "close"})

    def _method_not_allowed(self) -> None:
        self._send_405(head=False)

    def _views_payload(self) -> dict:
        provider = self.provider
        try:
            result = provider() if callable(provider) else []
        except Exception:
            result = []
        if isinstance(result, dict):
            if isinstance(result.get("instances"), list):
                return {"instances": result.get("instances")}
            return {"instances": []}
        views = result if isinstance(result, list) else []
        return {"instances": views}

    def do_GET(self) -> None:
        path = (self.path or "/").split("?", 1)[0]
        if path == "/":
            self._send(200, HTML_PAGE, "text/html; charset=utf-8")
            return
        if path == "/api/status":
            try:
                payload = self._views_payload()
                body = json.dumps(payload, ensure_ascii=False)
            except Exception:
                body = json.dumps({"instances": []}, ensure_ascii=False)
            self._send(200, body, "application/json; charset=utf-8")
            return
        self._not_found()

    def do_HEAD(self) -> None:
        path = (self.path or "/").split("?", 1)[0]
        if path == "/":
            self._send(200, HTML_PAGE, "text/html; charset=utf-8", head=True)
            return
        if path == "/api/status":
            self._send_405(head=True)
            return
        self._not_found(head=True)

    def __getattr__(self, name: str):
        if name[:3] == "do_":
            return self._method_not_allowed
        raise AttributeError(name)


class _LoopbackServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def server_bind(self) -> None:
        host = self.server_address[0] if self.server_address else ""
        if host != DEFAULT_LOCAL_HOST:
            raise ValueError("只允许绑定回环地址")
        super().server_bind()


def create_http_server(provider, port: int = 0, host: str = DEFAULT_LOCAL_HOST):
    if host != DEFAULT_LOCAL_HOST:
        raise ValueError("只允许绑定回环地址")
    if isinstance(port, bool) or not isinstance(port, int) or port < 0 or port > 65535:
        raise ValueError("端口非法")
    handler_cls = type("_ReadOnlyHandler", (_StatusHandler,), {"provider": staticmethod(provider)})
    return _LoopbackServer((DEFAULT_LOCAL_HOST, port), handler_cls)


def run_status(instances=None, workdir=None, watch: bool = False, port=None, active_dir=None,
               *, out=None, err=None, sleep=time.sleep, now_fn=None, proc_factory=None,
               stop_event=None) -> int:
    out_stream = out if out is not None else sys.stdout
    err_stream = err if err is not None else sys.stderr

    def emit_err(text: str) -> None:
        try:
            err_stream.write(text + "\n")
            err_stream.flush()
        except Exception:
            pass

    def emit_out(text: str) -> None:
        try:
            out_stream.write(text + "\n")
            out_stream.flush()
        except Exception:
            pass

    has_instances = instances is not None
    has_workdir = workdir is not None
    if has_instances == has_workdir:
        emit_err("参数错误: status 需且仅需 --instances 或 --workdir 之一")
        return 1
    if port is not None:
        if isinstance(port, bool) or not isinstance(port, int) or port < 0 or port > 65535:
            emit_err("参数错误: --port 必须为 0..65535 的整数")
            return 1
    if has_instances:
        try:
            specs = load_master_sources(instances)
        except StatusBoardError as exc:
            emit_err(f"状态台错误: {exc}")
            return 1
        except Exception:
            emit_err("状态台错误: 总配置不可读")
            return 1
    else:
        specs = [("default", Path(workdir))]

    def provider():
        current = now_fn() if callable(now_fn) else None
        return collect_views(specs, active_dir=active_dir, now=current,
                             proc_factory=proc_factory)

    if port is not None:
        try:
            server = create_http_server(provider, port=port)
        except Exception:
            emit_err("状态台错误: 无法绑定回环端口")
            return 1
        actual_port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.1},
                                  daemon=True)
        thread.start()
        emit_out(f"{DEFAULT_LOCAL_HOST}:{actual_port}")
        event = stop_event if stop_event is not None else threading.Event()
        try:
            while not event.is_set():
                event.wait(0.2)
        except KeyboardInterrupt:
            pass
        finally:
            try:
                server.shutdown()
            except Exception:
                pass
            try:
                server.server_close()
            except Exception:
                pass
        return 0

    if watch:
        event = stop_event if stop_event is not None else threading.Event()
        try:
            while not event.is_set():
                views = provider()
                emit_out("\x1b[2J\x1b[H" + format_text(views))
                sleep(1.0)
        except KeyboardInterrupt:
            pass
        return 0
    views = provider()
    emit_out(format_text(views))
    return 0


_render_text = format_text
