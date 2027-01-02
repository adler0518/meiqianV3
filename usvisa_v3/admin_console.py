"""美签守候 V4 管理台：读取真实 instances/config，展示并维护用户资料（仅监听 127.0.0.1）。"""
from __future__ import annotations

import copy
import errno
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
from datetime import date, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from usvisa_v3 import releases
from usvisa_v3.instances import MasterConfigError, preflight
from usvisa_v3.paths import REPO_ROOT

DEFAULT_PORT = 8765
CST_LABEL = "Asia/Shanghai"

POST_REGION = {
    "上海": "华东 / 上海领区",
    "北京": "华北 / 北京领区",
    "广州": "华南 / 广州领区",
    "沈阳": "东北 / 沈阳领区",
    "武汉": "华中 / 武汉领区",
}

STATE_LABELS = {
    "idle": "未开始",
    "SCHEDULED_WAIT": "计划等待",
    "SELF_CHECK": "启动自检",
    "FIRST_SCREEN": "首屏检查",
    "LOGIN": "登录中",
    "RECOVERY": "恢复核对",
    "WATCH": "正常守候",
    "READY_CHECK": "正常守候",
    "FAST_READ": "放号找号",
    "HIT": "提交预约",
    "SUBMITTING": "提交预约",
    "VERIFYING": "核对确认",
    "WAITING_START": "等待启动",
    "MANUAL_WAIT": "需要人工",
    "PAUSED": "已暂停",
    "STOPPING": "正在停止",
    "DONE": "已抢到",
    "STOPPED": "已停止",
}

EXIT_REASON_LABELS = {
    "sigint": "手动停止",
    "stop_requested": "手动停止",
    "stdin_eof": "控制台已退出",
    "budget_expired": "预算到期",
    "egress_stale": "代理出口异常",
    "egress_relay_stopped": "代理 Relay 已停止",
    "egress_ip_mismatch": "代理出口 IP 变化",
    "egress_unavailable": "代理不可用",
    "system_sleep": "系统睡眠",
    "login_stalled": "登录停滞",
    "blocked": "被站点拦截",
    "self_check_failed": "启动自检失败",
    "launcher_fail_all": "预检失败",
}

PART_LABELS = {"morning": "上午", "afternoon": "下午"}
WEEKDAY_LABELS = {1: "周一", 2: "周二", 3: "周三", 4: "周四", 5: "周五", 6: "周六", 7: "周日"}
TIME_RANGE_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d-([01]\d|2[0-3]):[0-5]\d$")
PROVIDER_LABELS = {"iproyal": "IPRoyal", "kdl": "快代理", "decodo": "Decodo"}


def _format_weekdays(weekdays: list[int]) -> str:
    ordered = sorted({wd for wd in weekdays if not isinstance(wd, bool) and isinstance(wd, int) and 1 <= wd <= 7})
    if not ordered:
        return ""
    runs: list[tuple[int, int]] = []
    start = prev = ordered[0]
    for wd in ordered[1:]:
        if wd == prev + 1:
            prev = wd
        else:
            runs.append((start, prev))
            start = prev = wd
    runs.append((start, prev))
    parts: list[str] = []
    for lo, hi in runs:
        if hi - lo >= 2:
            parts.append(f"{WEEKDAY_LABELS[lo]}~{WEEKDAY_LABELS[hi]}")
        elif hi == lo + 1:
            parts.append(WEEKDAY_LABELS[lo])
            parts.append(WEEKDAY_LABELS[hi])
        else:
            parts.append(WEEKDAY_LABELS[lo])
    return "、".join(parts)


def _day_before(iso_date: str) -> str:
    if not iso_date or not _valid_date(iso_date):
        return ""
    return (date.fromisoformat(iso_date) - timedelta(days=1)).isoformat()


def _now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _mtime_iso(path: Path) -> str:
    try:
        return datetime.fromtimestamp(path.stat().st_mtime).astimezone().isoformat(timespec="seconds")
    except OSError:
        return ""


def _release_rule_text(post: str) -> str:
    if not post:
        return ""
    try:
        entries = releases.release_entries(post)
    except Exception:
        return ""
    if not entries:
        return ""
    weekdays = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")
    return "、".join(f"每{weekdays[wd]} {h:02d}:{m:02d}" for wd, h, m in entries)


def _next_release_times(post: str, lead_minutes: int = 10) -> tuple[str | None, str | None]:
    if not post:
        return None, None
    try:
        rel = releases.next_release(post, datetime.now().astimezone())
    except Exception:
        return None, None
    if rel is None:
        return None, None
    release_dt = rel.at.astimezone()
    start_dt = release_dt - timedelta(minutes=max(1, int(lead_minutes or 10)))
    return release_dt.isoformat(timespec="seconds"), start_dt.isoformat(timespec="seconds")


def _upsert_env_lines(lines: list[str], updates: dict[str, str]) -> list[str]:
    result = list(lines)
    pending = dict(updates)
    for index, line in enumerate(result):
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key = stripped.split("=", 1)[0].strip()
        if key in pending:
            result[index] = f"{key}={pending.pop(key)}"
    for key, value in pending.items():
        result.append(f"{key}={value}")
    return result


def _format_console_log_line(line: str) -> str:
    """将单行 worker 日志精简为控制台易读格式（保留 HH:MM:SS，去掉重复的实例 ID 与内部 stage 前缀）。"""
    if line.startswith("=== ["):
        return line
    m = re.match(r"^\d{4}-\d{2}-\d{2}T(\d{2}:\d{2}:\d{2})[^\s]*\s+\[[^\]]+\]\s+([A-Z]+)\s+(.*)$", line)
    if not m:
        return line
    hms, level, body = m.groups()
    if body.startswith("stage "):
        body = body[6:]
    if level == "INFO":
        return f"{hms}  {body}"
    return f"{hms} [{level}] {body}"


def _read_log_tail(path: Path, max_lines: int = 200) -> list[str]:
    try:
        if not path.exists():
            return []
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    lines = [line for line in text.splitlines() if line.strip()]
    for index in range(len(lines) - 1, -1, -1):
        if lines[index].startswith("=== ["):
            lines = lines[index:]
            break
    filtered: list[str] = []
    for line in lines:
        if "重复提醒：" in line:
            continue
        if " STRONG 人工验证：" in line:
            continue
        formatted = _format_console_log_line(line)
        if filtered and filtered[-1] == formatted:
            continue
        filtered.append(formatted)
    return filtered[-max_lines:]


def _latest_run_status(workdir: Path) -> dict[str, Any] | None:
    runs_dir = workdir / "runs"
    try:
        run_dirs = sorted((p for p in runs_dir.iterdir() if p.is_dir()),
                          key=lambda p: p.name, reverse=True)[:3]
    except OSError:
        return None
    for run_dir in run_dirs:
        try:
            data = json.loads((run_dir / "status.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict):
            return data
    return None


def _status_process_alive(status: dict[str, Any] | None) -> bool:
    if not isinstance(status, dict):
        return False
    pid = status.get("pid")
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        import psutil
        proc = psutil.Process(pid)
        if not proc.is_running() or proc.status() == psutil.STATUS_ZOMBIE:
            return False
        created = status.get("process_create_time")
        if created is not None and abs(proc.create_time() - float(created)) > 1.0:
            return False
        return True
    except Exception:
        return False


def _resolve_path(master_dir: Path, value: str, default: str | None = None) -> Path:
    text = str(value or default or "").strip()
    path = Path(os.path.expanduser(text))
    if not path.is_absolute():
        path = master_dir / path
    return path


def _parse_env_lines(text: str) -> tuple[dict[str, str], list[str]]:
    env: dict[str, str] = {}
    lines = text.splitlines()
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, value = stripped.split("=", 1)
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        if key:
            env[key] = value
    return env, lines


def _atomic_write_private(path: Path, text: str) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
        os.chmod(path, 0o600)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def _valid_date(value: str) -> bool:
    if not value:
        return True
    try:
        parsed = date.fromisoformat(value)
    except ValueError:
        return False
    return parsed.isoformat() == value


class RealAdminStore:
    """从 instances.json 读取真实实例配置，支持在管理台内修改资料并启停真实 worker。"""

    def __init__(self, instances_path: str | Path | None = None, *, popen_factory=None) -> None:
        self._lock = threading.RLock()
        self.master_path = Path(instances_path) if instances_path else REPO_ROOT / "instances.json"
        self.orders: dict[str, dict[str, Any]] = {}
        self.load_error: str | None = None
        self.proxy_pool: dict[str, dict] = {}
        self.proxy_pool_error: str | None = None
        self._workers: dict[str, Any] = {}
        self._popen_factory = popen_factory or subprocess.Popen
        self.reload()

    # ---------- 读取 ----------
    def reload(self) -> None:
        with self._lock:
            entries: dict[str, dict[str, Any]] = {}
            load_error: str | None = None
            self.proxy_pool = {}
            self.proxy_pool_error = None
            if not self.master_path.exists():
                self.orders = {}
                self.load_error = None
                return
            try:
                raw = json.loads(self.master_path.read_text(encoding="utf-8"))
                if not isinstance(raw, dict) or not isinstance(raw.get("instances"), list):
                    raise ValueError("instances.json 结构非法")
            except (OSError, ValueError) as exc:
                self.orders = {}
                self.load_error = f"instances.json 不可读或 JSON 非法: {exc}"
                return
            master_dir = self.master_path.resolve().parent
            # 代理池（可选）：instances.json 顶层 proxy_pool 字段指向池文件（0600）
            pool_raw = raw.get("proxy_pool")
            if pool_raw:
                if not isinstance(pool_raw, str) or not pool_raw.strip():
                    self.proxy_pool_error = "instances.json 的 proxy_pool 必须为非空字符串路径"
                else:
                    pool_path = _resolve_path(master_dir, pool_raw)
                    try:
                        from usvisa_v3.proxy import load_proxy_pool
                        self.proxy_pool = load_proxy_pool(pool_path)
                    except Exception as exc:
                        self.proxy_pool_error = f"代理池加载失败: {exc}"
            for item in raw.get("instances") or []:
                if not isinstance(item, dict):
                    continue
                ident = item.get("id")
                if not isinstance(ident, str) or not ident.strip():
                    continue
                if item.get("enabled") is False:
                    continue
                config_path = _resolve_path(master_dir, item.get("config"))
                secrets_path = _resolve_path(master_dir, item.get("secrets"))
                workdir = _resolve_path(master_dir, item.get("workdir"), f"instances/{ident}")
                error: str | None = None
                cfg: dict[str, Any] = {}
                try:
                    loaded = json.loads(config_path.read_text(encoding="utf-8"))
                    if isinstance(loaded, dict):
                        cfg = loaded
                    else:
                        error = "config.json 顶层必须为对象"
                except FileNotFoundError:
                    error = f"缺少 config.json: {config_path}"
                except (OSError, ValueError) as exc:
                    error = f"config.json 不可读或 JSON 非法: {exc}"
                env: dict[str, str] = {}
                env_lines: list[str] = []
                try:
                    env, env_lines = _parse_env_lines(secrets_path.read_text(encoding="utf-8"))
                except FileNotFoundError:
                    if error is None:
                        error = f"缺少 secrets.env: {secrets_path}"
                except OSError as exc:
                    if error is None:
                        error = f"secrets.env 不可读: {exc}"
                entries[ident] = {
                    "id": ident,
                    "config_path": config_path,
                    "secrets_path": secrets_path,
                    "workdir": workdir,
                    "config": cfg,
                    "env": env,
                    "env_lines": env_lines,
                    "load_error": error,
                }
            self.orders = entries
            self.load_error = load_error

    def _public(self, entry: dict[str, Any]) -> dict[str, Any]:
        cfg = entry.get("config") if isinstance(entry.get("config"), dict) else {}
        env = entry.get("env") if isinstance(entry.get("env"), dict) else {}
        account = cfg.get("account") if isinstance(cfg.get("account"), dict) else {}
        username = str(account.get("username") or "").strip()
        answers = account.get("security_answers") if isinstance(account.get("security_answers"), dict) else {}
        security_questions = []
        answer_set_count = 0
        for question, answer in answers.items():
            if not isinstance(question, str) or not question.strip():
                continue
            answer_text = str(answer).strip() if isinstance(answer, (str, int, float)) else ""
            set_flag = bool(answer_text)
            if set_flag:
                answer_set_count += 1
            security_questions.append({"question": question, "answer": answer_text, "answer_set": set_flag})
        raw_posts = cfg.get("posts") if isinstance(cfg.get("posts"), list) else []
        posts = [p for p in raw_posts if isinstance(p, str) and p.strip()]
        target_post = posts[0] if posts else ""
        raw_members = cfg.get("members") if isinstance(cfg.get("members"), list) else []
        members: list[dict[str, str]] = []
        for member in raw_members:
            if not isinstance(member, dict):
                continue
            surname = str(member.get("surname_en") or "").strip()
            given = str(member.get("given_name_en") or "").strip()
            if not surname and not given:
                continue
            members.append({
                "surname_en": surname,
                "given_name_en": given,
            })
        applicant_name = str(cfg.get("applicant_name") or "").strip()
        travel_date = str(cfg.get("travel_date") or "").strip()
        notes = str(cfg.get("notes") or "").strip()
        date_range = cfg.get("date_range") if isinstance(cfg.get("date_range"), dict) else {}
        date_start = str(date_range.get("start") or "").strip()
        date_end = str(date_range.get("end") or "").strip()
        auto_date_end = _day_before(travel_date) if (not date_end and travel_date) else ""
        effective_date_end = date_end or auto_date_end
        date_end_auto = bool(auto_date_end)
        raw_weekdays = cfg.get("weekdays") if isinstance(cfg.get("weekdays"), list) else []
        weekdays = sorted({
            wd for wd in raw_weekdays
            if not isinstance(wd, bool) and isinstance(wd, int) and 1 <= wd <= 7
        })
        weekdays_text = _format_weekdays(weekdays)
        time_prefs = cfg.get("time_prefs") if isinstance(cfg.get("time_prefs"), dict) else {}
        time_parts: list[str] = []
        time_ranges: list[str] = []
        slots: list[str] = []
        for part in time_prefs.get("parts") or []:
            if isinstance(part, str) and part in PART_LABELS:
                time_parts.append(part)
                slots.append(PART_LABELS[part])
        for item in time_prefs.get("ranges") or []:
            if isinstance(item, str) and item.strip():
                time_ranges.append(item.strip())
                slots.append(item.strip())
        preferred_slot_text = "、".join(slots)
        raw_blacklist = cfg.get("blacklist") if isinstance(cfg.get("blacklist"), list) else []
        blacklist = [d.strip() for d in raw_blacklist if isinstance(d, str) and d.strip()]
        if date_start and effective_date_end:
            booking_date_text = f"{date_start} ~ {effective_date_end}"
        elif date_start:
            booking_date_text = f"{date_start} 起"
        elif effective_date_end:
            booking_date_text = f"即日起 ~ {effective_date_end}"
        else:
            booking_date_text = "不限日期"
        booking_tags: list[str] = []
        if date_end_auto:
            booking_tags.append("按出行前推算")
        if weekdays_text:
            booking_tags.append(weekdays_text)
        if preferred_slot_text:
            booking_tags.append(preferred_slot_text)
        if blacklist:
            if len(blacklist) <= 2:
                booking_tags.append(f"排除 {'、'.join(blacklist)}")
            else:
                booking_tags.append(f"排除 {len(blacklist)} 天")
        booking_prefs_text = " · ".join(booking_tags)
        profile_mode = str(cfg.get("profile_mode") or "").strip()

        password = env.get("USVISA_PASSWORD", "").strip()
        has_password = bool(password)
        proxy_raw = cfg.get("proxy") if isinstance(cfg.get("proxy"), dict) else {}
        proxy_provider = str(proxy_raw.get("provider") or "iproyal").strip().lower()
        if proxy_provider not in ("iproyal", "kdl", "decodo"):
            proxy_provider = "iproyal"
        proxy_pass_mode = str(proxy_raw.get("pass_mode") or "base").strip().lower()
        if proxy_pass_mode not in ("base", "assembled"):
            proxy_pass_mode = "base"

        def _provider_creds(name: str) -> dict[str, str]:
            if name == "iproyal":
                user = env.get("PROXY_USER") or env.get("IPROYAL_USER") or ""
                pass_val = env.get("IPROYAL_PASS") or env.get("PROXY_PASS") or ""
                server = env.get("IPROYAL_SERVER") or env.get("PROXY_SERVER") or ""
            elif name == "kdl":
                user = env.get("KDL_USER") or env.get("PROXY_USER") or ""
                pass_val = env.get("KDL_PASS") or env.get("PROXY_PASS") or ""
                server = env.get("KDL_SERVER") or env.get("PROXY_SERVER") or ""
            else:
                user = env.get("DECODO_USER") or env.get("PROXY_USER") or ""
                pass_val = env.get("DECODO_PASS") or env.get("PROXY_PASS") or ""
                server = env.get("DECODO_SERVER") or env.get("PROXY_SERVER") or ""
            configured = bool(user and pass_val and (server or name != "kdl"))
            return {"user": user, "pass": pass_val, "server": server, "configured": configured}

        proxy_providers = {name: _provider_creds(name) for name in ("iproyal", "kdl", "decodo")}
        current_creds = proxy_providers[proxy_provider]
        # 存在代理池时：凭据由池集中管理，API/页面不再输出旧式 env 凭据与网关地址
        hide_env_creds = bool(self.proxy_pool)
        proxy_user = "" if hide_env_creds else current_creds["user"]
        proxy_pass = "" if hide_env_creds else current_creds["pass"]
        proxy_server = "" if hide_env_creds else current_creds["server"]
        proxy_providers_out: dict[str, dict[str, str]] = {} if hide_env_creds else proxy_providers
        # 代理池（凭据集中管理，不展示 user/pass；选择层面只展示平台，
        # 具体出口 IP 由程序每次 run 启动时从 endpoints 中自动选择）
        pool_options: list[dict[str, Any]] = []
        for pid, pool_entry in self.proxy_pool.items():
            provider_name = str(pool_entry.get("provider") or "").strip().lower()
            endpoints = pool_entry.get("endpoints")
            endpoints = endpoints if isinstance(endpoints, list) else []
            configured_count = 0
            for ep in endpoints:
                if not isinstance(ep, dict):
                    continue
                ep_server = str(ep.get("server") or "").strip()
                ep_user = str(ep.get("user") or "").strip()
                ep_pass = str(ep.get("pass") or "").strip()
                if ep_user and ep_pass and (ep_server or provider_name != "kdl"):
                    configured_count += 1
            pool_options.append({
                "id": pid,
                "label": str(pool_entry.get("label") or pid),
                "provider": provider_name,
                "country": str(pool_entry.get("country") or "us").strip().lower(),
                "note": str(pool_entry.get("note") or ""),
                "endpoint_count": len(endpoints),
                "configured_count": configured_count,
                "configured": configured_count > 0,
            })
        pool_id = str(proxy_raw.get("pool_id") or "").strip()
        pool_selected = bool(pool_id and pool_id in self.proxy_pool)
        # 有代理池时只认平台选择（不再回退 env 凭据）；无池部署保持旧 env 凭据判定
        proxy_configured = pool_selected if self.proxy_pool else current_creds["configured"]
        proxy_text = (f"{proxy_user} / {proxy_pass}" if proxy_configured else "") \
            if not hide_env_creds else ""
        member_ready = (not members) or all(m["surname_en"] and m["given_name_en"] for m in members)
        required_missing: list[str] = []
        if not username:
            required_missing.append("账号用户名")
        if not has_password:
            required_missing.append("登录密码")
        if answer_set_count == 0:
            required_missing.append("安全问题答案")
        if not target_post:
            required_missing.append("目标领馆")
        if not member_ready:
            required_missing.append("成员英文姓名")
        if profile_mode not in {"persistent", "fresh"}:
            required_missing.append("profile_mode")
        if not proxy_configured:
            required_missing.append("代理平台" if self.proxy_pool else "代理凭据")

        state_file = entry["workdir"] / "state" / "state.json"
        phase = "idle"
        if state_file.exists():
            try:
                state_raw = json.loads(state_file.read_text(encoding="utf-8"))
                if isinstance(state_raw, dict) and isinstance(state_raw.get("phase"), str):
                    phase = state_raw["phase"] or "idle"
            except (OSError, ValueError):
                phase = "idle"
        status = phase
        proc = self._workers.get(entry["id"])
        mem_running = proc is not None and proc.poll() is None
        status_doc = _latest_run_status(entry["workdir"])
        sd = status_doc if isinstance(status_doc, dict) else {}
        status_alive = bool(sd) and _status_process_alive(sd)
        worker_running = mem_running or status_alive
        worker_pid = (getattr(proc, "pid", None) if mem_running else None) or (
            sd.get("pid") if status_alive else None)
        worker_exit_code = proc.poll() if (proc is not None and not mem_running) else None
        log_path = entry["workdir"] / "logs" / "console_worker.log"
        worker_log_tail = _read_log_tail(log_path)
        run_state = str(sd.get("state") or "")
        if run_state:
            status = run_state
        elif worker_running and status == "idle":
            status = "SELF_CHECK"
        status_label = STATE_LABELS.get(status, status)
        run_detail = str(sd.get("detail") or "").strip()
        if entry.get("load_error"):
            detail = f"配置读取异常：{entry['load_error']}"
        elif run_state in {"STOPPED", "PAUSED", "DONE"} and not worker_running:
            # 停止/暂停后 status.json 的 detail 仍是停止前的残留（如旧倒计时），
            # 改用退出原因展示，避免误导
            exit_reason = str(sd.get("exit_reason") or sd.get("pause_reason") or "").strip()
            label = EXIT_REASON_LABELS.get(exit_reason, exit_reason or "未知")
            detail = f"已停止（原因：{label}）" if run_state == "STOPPED" else f"已暂停（原因：{label}）"
        elif run_detail:
            detail = run_detail
        elif worker_running:
            detail = f"守候进程运行中（PID {worker_pid}）：{status_label}"
        elif worker_exit_code is not None and worker_exit_code != 0:
            detail = f"守候进程已退出（退出码 {worker_exit_code}），请查看下方运行日志"
        elif status == "idle":
            detail = "尚未开始"
        else:
            detail = f"当前阶段：{status_label}"
        updated_at = _mtime_iso(state_file) or _mtime_iso(entry["config_path"])
        created_at = _mtime_iso(self.master_path) or updated_at
        pacing = cfg.get("pacing") if isinstance(cfg.get("pacing"), dict) else {}
        start_mode = str(pacing.get("start_mode") or "before_release")
        ready_lead_minutes = int(pacing.get("ready_lead_minutes") or 10)
        post_release_grace_minutes = int(pacing.get("post_release_grace_minutes") or 5)
        poll_interval_seconds = int(pacing.get("poll_interval_seconds") or 300)
        scavenge_enabled = (
            bool(sd["scavenge_enabled"])
            if "scavenge_enabled" in sd and sd["scavenge_enabled"] is not None
            else (not bool(pacing.get("only_in_release_window", True)))
        )
        runtime = cfg.get("runtime") if isinstance(cfg.get("runtime"), dict) else {}
        auto_challenge_click = bool(runtime.get("auto_challenge_click", False))
        next_release_at, non_immediate_start_at = _next_release_times(target_post, ready_lead_minutes)
        return {
            "order_id": entry["id"],
            "applicant_name": applicant_name,
            "travel_date": travel_date,
            "notes": notes,
            "user_name": username or "（待填写账号）",
            "username": username,
            "visa_type": str(cfg.get("visa_type") or "").strip(),
            "region": POST_REGION.get(target_post, ""),
            "target_post": target_post,
            "posts": posts,
            "date_range_start": date_start,
            "date_range_end": date_end,
            "effective_date_end": effective_date_end,
            "date_end_auto": date_end_auto,
            "date_range": f"{date_start or '待填写'} 至 {effective_date_end or '待填写'}",
            "weekdays": weekdays,
            "weekdays_text": weekdays_text,
            "booking_date_text": booking_date_text,
            "booking_prefs_text": booking_prefs_text,
            "time_parts": time_parts,
            "time_ranges": time_ranges,
            "preferred_slot_text": preferred_slot_text,
            "blacklist": blacklist,
            "member_count": len(members),
            "members": members,
            "member_ready": member_ready,
            "security_questions": security_questions,
            "answer_set_count": answer_set_count,
            "password": password,
            "has_password": has_password,
            "proxy_provider": proxy_provider,
            "proxy_providers": proxy_providers_out,
            "proxy_pass_mode": proxy_pass_mode,
            "proxy_pool_options": pool_options,
            "proxy_pool_id": pool_id,
            "proxy_pool_configured": pool_selected,
            "proxy_pool_error": self.proxy_pool_error,
            "proxy_user": proxy_user,
            "proxy_pass": proxy_pass,
            "proxy_server": proxy_server,
            "proxy_text": proxy_text,
            "proxy_configured": proxy_configured,
            "profile_mode": profile_mode,
            "required_missing": required_missing,
            "status": status,
            "status_label": status_label,
            "current_step": run_detail or status_label,
            "detail": detail,
            "release_rule": _release_rule_text(target_post),
            "next_release_at": next_release_at,
            "non_immediate_start_at": non_immediate_start_at,
            "start_mode": start_mode,
            "scavenge_enabled": scavenge_enabled,
            "auto_challenge_click": auto_challenge_click,
            "ready_lead_minutes": ready_lead_minutes,
            "post_release_grace_minutes": post_release_grace_minutes,
            "poll_interval_seconds": poll_interval_seconds,
            "watch_mode": sd.get("watch_mode"),
            "next_poll_at": sd.get("next_poll_at"),
            "last_check_at": sd.get("last_check_at"),
            "last_check_post": sd.get("last_check_post"),
            "last_check_result": sd.get("last_check_result"),
            "budget_expires_at": sd.get("budget_expires_at"),
            "worker_running": worker_running,
            "worker_pid": worker_pid,
            "worker_exit_code": worker_exit_code,
            "worker_log_tail": worker_log_tail,
            "run_id": sd.get("run_id"),
            "run_updated_at": sd.get("updated_at"),
            "chrome_running": bool(sd.get("chrome_running")),
            "chrome_pid": sd.get("chrome_pid"),
            "relay_alive": bool(sd.get("relay_alive")),
            "egress_ip": sd.get("egress_ip"),
            "egress_country": sd.get("egress_country"),
            "egress_state": sd.get("egress_state"),
            "egress_rtt_ms": sd.get("egress_rtt_ms"),
            "egress_checked_at": sd.get("egress_checked_at"),
            "egress_error": sd.get("egress_error"),
            "manual_reason": sd.get("manual_reason"),
            "manual_since": sd.get("manual_since"),
            "clock_offset_ms": sd.get("clock_offset_ms"),
            "clock_uncertainty_ms": sd.get("clock_uncertainty_ms"),
            "night_rest_active": bool(sd.get("night_rest_active")),
            "run_last_error": sd.get("last_error"),
            "created_at": created_at,
            "updated_at": updated_at,
            "load_error": entry.get("load_error"),
        }

    def snapshot(self) -> list[dict[str, Any]]:
        with self._lock:
            return [self._public(entry) for entry in self.orders.values()]

    # ---------- 修改 ----------
    def update_profile(self, order_id: str, profile: Any) -> tuple[bool, str, int]:
        with self._lock:
            entry = self.orders.get(order_id)
            if entry is None:
                return False, "order not found", 404
            if not isinstance(profile, dict):
                return False, "profile 需为对象", 400
            try:
                disk_cfg = json.loads(entry["config_path"].read_text(encoding="utf-8"))
                cfg = disk_cfg if isinstance(disk_cfg, dict) else copy.deepcopy(entry["config"])
            except (OSError, ValueError):
                cfg = copy.deepcopy(entry["config"]) if isinstance(entry.get("config"), dict) else {}
            account = cfg.get("account") if isinstance(cfg.get("account"), dict) else {}
            cfg["account"] = account
            answers = account.get("security_answers") if isinstance(account.get("security_answers"), dict) else {}
            account["security_answers"] = answers
            env_updates: dict[str, str] = {}
            existing_env = entry.get("env") if isinstance(entry.get("env"), dict) else {}
            try:
                if "applicant_name" in profile:
                    value = profile["applicant_name"]
                    if not isinstance(value, str):
                        raise ValueError("申请人名称必须为字符串")
                    cfg["applicant_name"] = value.strip()
                if "travel_date" in profile:
                    value = profile["travel_date"]
                    if not isinstance(value, str):
                        raise ValueError("计划出行时间必须为字符串")
                    clean = value.strip()
                    if not _valid_date(clean):
                        raise ValueError("travel_date 需为 YYYY-MM-DD")
                    cfg["travel_date"] = clean
                if "notes" in profile:
                    value = profile["notes"]
                    if not isinstance(value, str):
                        raise ValueError("备注必须为字符串")
                    cfg["notes"] = value.strip()
                if "username" in profile:
                    value = profile["username"]
                    if not isinstance(value, str):
                        raise ValueError("账号用户名必须为字符串")
                    account["username"] = value.strip()
                if "visa_type" in profile:
                    value = profile["visa_type"]
                    if not isinstance(value, str):
                        raise ValueError("签证类型必须为字符串")
                    cfg["visa_type"] = value.strip()
                if "target_post" in profile:
                    value = profile["target_post"]
                    if not isinstance(value, str):
                        raise ValueError("目标领馆必须为字符串")
                    post = value.strip()
                    if post and post not in releases.POSTS:
                        raise ValueError("目标领馆仅支持 上海/北京/广州/沈阳/武汉")
                    cfg["posts"] = [post] if post else []
                date_range = cfg.get("date_range") if isinstance(cfg.get("date_range"), dict) else {}
                cfg["date_range"] = date_range
                if "date_start" in profile:
                    value = profile["date_start"]
                    if not isinstance(value, str):
                        raise ValueError("日期范围开始必须为字符串")
                    clean = value.strip()
                    if not _valid_date(clean):
                        raise ValueError("date_range.start 需为 YYYY-MM-DD")
                    date_range["start"] = clean
                if "date_end" in profile:
                    value = profile["date_end"]
                    if not isinstance(value, str):
                        raise ValueError("日期范围结束必须为字符串")
                    clean = value.strip()
                    if not _valid_date(clean):
                        raise ValueError("date_range.end 需为 YYYY-MM-DD")
                    date_range["end"] = clean
                start = str(date_range.get("start") or "")
                end = str(date_range.get("end") or "")
                if start and end and start > end:
                    raise ValueError("date_range.start 不能晚于 date_range.end")
                effective_travel = str(cfg.get("travel_date") or "").strip()
                if start and not end and effective_travel and _valid_date(effective_travel):
                    auto_end = _day_before(effective_travel)
                    if auto_end and start > auto_end:
                        raise ValueError(f"date_range.start 不能晚于计划出行前一日（{auto_end}）")
                if "weekdays" in profile:
                    value = profile["weekdays"]
                    if not isinstance(value, list):
                        raise ValueError("weekdays 需为列表")
                    clean_weekdays: list[int] = []
                    for wd in value:
                        if isinstance(wd, str) and wd.strip().isdigit():
                            wd = int(wd.strip())
                        if isinstance(wd, bool) or not isinstance(wd, int) or not (1 <= wd <= 7):
                            raise ValueError("weekdays 仅允许 1~7 的整数（1=周一 ... 7=周日）")
                        if wd not in clean_weekdays:
                            clean_weekdays.append(wd)
                    clean_weekdays.sort()
                    cfg["weekdays"] = clean_weekdays
                time_prefs = cfg.get("time_prefs") if isinstance(cfg.get("time_prefs"), dict) else {}
                cfg["time_prefs"] = time_prefs
                if "time_parts" in profile:
                    value = profile["time_parts"]
                    if not isinstance(value, list):
                        raise ValueError("time_prefs.parts 需为列表")
                    clean_parts: list[str] = []
                    for part in value:
                        if not isinstance(part, str) or part not in {"morning", "afternoon"}:
                            raise ValueError("time_prefs.parts 仅允许 morning/afternoon")
                        if part not in clean_parts:
                            clean_parts.append(part)
                    time_prefs["parts"] = clean_parts
                if "time_ranges" in profile:
                    value = profile["time_ranges"]
                    if isinstance(value, str):
                        raw_items = [x.strip() for x in re.split(r"[,，\s]+", value) if x.strip()]
                    elif isinstance(value, list):
                        raw_items = [x.strip() for x in value if isinstance(x, str) and x.strip()]
                    else:
                        raise ValueError("time_prefs.ranges 格式非法")
                    clean_ranges: list[str] = []
                    for item in raw_items:
                        if not TIME_RANGE_RE.fullmatch(item):
                            raise ValueError("时段范围需为 HH:MM-HH:MM，如 08:00-10:00")
                        lo, hi = item.split("-")
                        if lo > hi:
                            raise ValueError("时段范围起点不能晚于终点")
                        clean_ranges.append(item)
                    time_prefs["ranges"] = clean_ranges
                if "blacklist" in profile:
                    value = profile["blacklist"]
                    if isinstance(value, str):
                        raw_dates = [x.strip() for x in re.split(r"[,，\s]+", value) if x.strip()]
                    elif isinstance(value, list):
                        raw_dates = [x.strip() for x in value if isinstance(x, str) and x.strip()]
                    else:
                        raise ValueError("排除日期格式非法")
                    clean_dates: list[str] = []
                    for d in raw_dates:
                        if not _valid_date(d):
                            raise ValueError("排除日期需为 YYYY-MM-DD")
                        if d not in clean_dates:
                            clean_dates.append(d)
                    cfg["blacklist"] = clean_dates
                if "members" in profile:
                    value = profile["members"]
                    if not isinstance(value, list):
                        raise ValueError("members 需为列表")
                    if len(value) > 50:
                        raise ValueError("members 数量过多")
                    clean_members: list[dict[str, str]] = []
                    for member in value:
                        if not isinstance(member, dict):
                            raise ValueError("members 条目格式非法")
                        surname = member.get("surname_en", "")
                        given = member.get("given_name_en", "")
                        if not isinstance(surname, str) or not isinstance(given, str):
                            raise ValueError("成员英文姓/名必须为字符串")
                        clean_members.append({
                            "surname_en": surname.strip(),
                            "given_name_en": given.strip(),
                        })
                    cfg["members"] = clean_members
                if "profile_mode" in profile:
                    value = profile["profile_mode"]
                    if not isinstance(value, str):
                        raise ValueError("profile_mode 必须为字符串")
                    clean = value.strip()
                    if clean and clean not in {"persistent", "fresh"}:
                        raise ValueError("profile_mode 仅支持 persistent 或 fresh")
                    cfg["profile_mode"] = clean
                if "security_answers" in profile:
                    value = profile["security_answers"]
                    if not isinstance(value, dict):
                        raise ValueError("security_answers 需为对象")
                    for question, answer in value.items():
                        if not isinstance(question, str) or not question.strip():
                            raise ValueError("安全问题不能为空")
                        if not isinstance(answer, str):
                            raise ValueError("安全答案必须为字符串")
                        clean_answer = answer.strip()
                        if clean_answer:
                            answers[question.strip()] = clean_answer
                if "password" in profile:
                    value = profile["password"]
                    if not isinstance(value, str):
                        raise ValueError("登录密码必须为字符串")
                    clean = value.strip()
                    if clean:
                        if "\n" in clean or "\r" in clean:
                            raise ValueError("登录密码不能包含换行")
                        env_updates["USVISA_PASSWORD"] = clean
                proxy_cfg = cfg.get("proxy") if isinstance(cfg.get("proxy"), dict) else {}
                cfg["proxy"] = proxy_cfg
                provider_target = str(proxy_cfg.get("provider") or "iproyal").strip().lower()
                if provider_target not in ("iproyal", "kdl", "decodo"):
                    provider_target = "iproyal"
                if "proxy_pool_id" in profile:
                    value = profile["proxy_pool_id"]
                    if not isinstance(value, str):
                        raise ValueError("代理池条目 ID 必须为字符串")
                    clean = value.strip()
                    if clean:
                        if clean not in self.proxy_pool:
                            raise ValueError(f"代理池不存在条目: {clean}")
                        proxy_cfg["pool_id"] = clean
                    else:
                        proxy_cfg.pop("pool_id", None)
                if "proxy_provider" in profile:
                    value = profile["proxy_provider"]
                    if not isinstance(value, str) or value not in ("iproyal", "kdl", "decodo"):
                        raise ValueError("代理提供商仅支持 iproyal/kdl/decodo")
                    provider_target = value
                    proxy_cfg["provider"] = value
                if "proxy_pass_mode" in profile:
                    value = profile["proxy_pass_mode"]
                    if not isinstance(value, str) or value not in ("base", "assembled"):
                        raise ValueError("密码模式仅支持 base 或 assembled")
                    proxy_cfg["pass_mode"] = value
                if "proxy_user" in profile:
                    value = profile["proxy_user"]
                    if not isinstance(value, str):
                        raise ValueError("代理用户名必须为字符串")
                    clean = value.strip()
                    if "\n" in clean or "\r" in clean:
                        raise ValueError("代理用户名不能包含换行")
                    if clean:
                        if provider_target == "kdl":
                            user_key = "KDL_USER"
                        elif provider_target == "decodo":
                            user_key = "DECODO_USER"
                        else:
                            user_key = "IPROYAL_USER" if ("IPROYAL_USER" in existing_env and "PROXY_USER" not in existing_env) else "PROXY_USER"
                        env_updates[user_key] = clean
                if "proxy_pass" in profile:
                    value = profile["proxy_pass"]
                    if not isinstance(value, str):
                        raise ValueError("代理密码必须为字符串")
                    clean = value.strip()
                    if "\n" in clean or "\r" in clean:
                        raise ValueError("代理密码不能包含换行")
                    if clean:
                        if provider_target == "kdl":
                            pass_key = "KDL_PASS"
                        elif provider_target == "decodo":
                            pass_key = "DECODO_PASS"
                        else:
                            pass_key = "IPROYAL_PASS" if ("IPROYAL_PASS" in existing_env and "PROXY_PASS" not in existing_env) else "PROXY_PASS"
                        env_updates[pass_key] = clean
                if "proxy_server" in profile:
                    value = profile["proxy_server"]
                    if not isinstance(value, str):
                        raise ValueError("代理网关地址必须为字符串")
                    clean = value.strip()
                    if "\n" in clean or "\r" in clean:
                        raise ValueError("代理网关地址不能包含换行")
                    if clean:
                        if provider_target == "kdl":
                            server_key = "KDL_SERVER"
                        elif provider_target == "decodo":
                            server_key = "DECODO_SERVER"
                        else:
                            server_key = "PROXY_SERVER"
                        env_updates[server_key] = clean
            except ValueError as exc:
                return False, str(exc), 400

            try:
                _atomic_write_private(
                    entry["config_path"],
                    json.dumps(cfg, ensure_ascii=False, indent=2) + "\n",
                )
                if env_updates:
                    lines = _upsert_env_lines(list(entry.get("env_lines") or []), env_updates)
                    _atomic_write_private(entry["secrets_path"], "\n".join(lines) + "\n")
                    entry["env_lines"] = lines
                    for k, v in env_updates.items():
                        entry["env"][k] = v
                entry["config"] = cfg
                entry["load_error"] = None
            except OSError as exc:
                return False, f"资料写入失败: {exc}", 500
            return True, "", 200

    def start_worker(self, order_id: str, *, immediate: bool = False,
                     scavenge: bool | None = None, auto_click: bool | None = None) -> tuple[bool, str, int]:
        with self._lock:
            entry = self.orders.get(order_id)
            if entry is None:
                return False, "order not found", 404
            proc = self._workers.get(order_id)
            if proc is not None and proc.poll() is None:
                return False, "该实例已在运行中", 400
            status_doc = _latest_run_status(entry["workdir"])
            if _status_process_alive(status_doc):
                return False, f"该实例已在运行中（PID {status_doc.get('pid')}）", 400
            public = self._public(entry)
            missing = public.get("required_missing") or []
            if missing:
                return False, f"以下必填项尚未填写，请先补齐并保存：{'、'.join(missing)}", 400

            cfg = copy.deepcopy(entry["config"]) if isinstance(entry.get("config"), dict) else {}
            pacing = cfg.get("pacing") if isinstance(cfg.get("pacing"), dict) else {}
            cfg["pacing"] = pacing
            runtime = cfg.get("runtime") if isinstance(cfg.get("runtime"), dict) else {}
            cfg["runtime"] = runtime
            lead_m = 10
            pacing["ready_lead_minutes"] = lead_m
            pacing["post_release_grace_minutes"] = int(pacing.get("post_release_grace_minutes") or 5)
            use_scavenge = bool(scavenge) if scavenge is not None else False
            pacing["only_in_release_window"] = not use_scavenge
            use_auto_click = bool(auto_click) if auto_click is not None else False
            runtime["auto_challenge_click"] = use_auto_click
            if immediate:
                pacing["start_mode"] = "immediate"
                pacing.pop("start_before_release_minutes", None)
            else:
                pacing["start_mode"] = "before_release"
                pacing["start_before_release_minutes"] = lead_m
            try:
                _atomic_write_private(
                    entry["config_path"],
                    json.dumps(cfg, ensure_ascii=False, indent=2) + "\n",
                )
                entry["config"] = cfg
            except OSError as exc:
                return False, f"写入启动配置失败: {exc}", 500

            try:
                pf = preflight(self.master_path)
            except MasterConfigError as exc:
                return False, f"预检失败：{exc}", 400
            except Exception as exc:
                return False, f"预检失败：{type(exc).__name__}: {exc}", 400
            if not pf.ok:
                return False, "预检失败：" + "；".join(pf.errors), 400

            log_dir = entry["workdir"] / "logs"
            log_dir.mkdir(parents=True, exist_ok=True)
            log_path = log_dir / "console_worker.log"
            cmd = [
                sys.executable, "-m", "usvisa_v3",
                "--worker",
                "--instances", str(self.master_path),
                "--instance", order_id,
            ]
            try:
                log_fp = open(log_path, "a", encoding="utf-8")
                os.chmod(log_path, 0o600)
                mode_desc = ("立即开始" if immediate else f"定时（放号前 {lead_m} 分钟）") + (
                    " + 开启捡漏" if use_scavenge else " + 仅放号窗口"
                ) + (" + 自动过验证" if use_auto_click else " + 人工验证")
                log_fp.write(f"\n=== [{_now_iso()}] 控制台启动 worker（{mode_desc}）===\n")
                log_fp.flush()
                proc = self._popen_factory(
                    cmd,
                    stdin=subprocess.PIPE,
                    stdout=log_fp,
                    stderr=subprocess.STDOUT,
                    close_fds=True,
                    text=True,
                    bufsize=1,
                    env={**os.environ, "USVISA_WORKER_IGNORE_STDIN_EOF": "1"},
                )
                log_fp.close()
            except OSError as exc:
                return False, f"启动守候脚本失败: {exc}", 500
            self._workers[order_id] = proc
            return True, "", 200

    def check_now_worker(self, order_id: str) -> tuple[bool, str, int]:
        with self._lock:
            entry = self.orders.get(order_id)
            if entry is None:
                return False, "order not found", 404
            proc = self._workers.get(order_id)
            if proc is None or proc.poll() is not None or proc.stdin is None:
                return False, "当前没有运行中的守候进程", 400
            try:
                proc.stdin.write("check_now\n")
                proc.stdin.flush()
            except OSError as exc:
                return False, f"发送查号指令失败: {exc}", 500
            return True, "", 200

    def stop_worker(self, order_id: str) -> tuple[bool, str, int]:
        with self._lock:
            if order_id not in self.orders:
                return False, "order not found", 404
            proc = self._workers.get(order_id)
            if proc is None or proc.poll() is not None:
                # 管理台重启后内存句柄丢失：依据 runs 最新 status.json 的 pid 停止仍在运行的 worker
                entry = self.orders[order_id]
                status_doc = _latest_run_status(entry["workdir"])
                if not _status_process_alive(status_doc):
                    return True, "", 200
                pid = int(status_doc.get("pid"))
                try:
                    os.kill(pid, signal.SIGINT)
                except (OSError, ValueError):
                    return True, "", 200
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline:
                    if not _status_process_alive(status_doc):
                        return True, "", 200
                    time.sleep(0.05)
                try:
                    os.kill(pid, signal.SIGTERM)
                except (OSError, ValueError):
                    pass
                return True, "", 200
            try:
                if proc.stdin is not None:
                    proc.stdin.write("exit\n")
                    proc.stdin.flush()
                    proc.stdin.close()
            except (BrokenPipeError, OSError, ValueError):
                pass
            try:
                proc.send_signal(signal.SIGINT)
            except (OSError, ValueError):
                pass
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                if proc.poll() is not None:
                    return True, "", 200
                time.sleep(0.05)
            try:
                proc.terminate()
            except (OSError, ValueError):
                pass
            return True, "", 200


ADMIN_HTML = r"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>美签守候 V4 管理台</title>
<style>
* { box-sizing: border-box; }
body { margin: 0; font-family: -apple-system, BlinkMacSystemFont, "PingFang SC", "Microsoft YaHei", sans-serif; background: #f5f7fb; color: #18202a; }
header { padding: 18px 24px; background: #102a43; color: #fff; display: flex; align-items: center; justify-content: space-between; gap: 16px; flex-wrap: wrap; }
h1 { margin: 0; font-size: 20px; }
h2 { margin: 0; font-size: 16px; }
.sub { opacity: .82; font-size: 13px; margin-top: 4px; }
.tools { display: flex; gap: 8px; align-items: center; flex-wrap: wrap; }
main { padding: 20px; max-width: 1600px; margin: 0 auto; }
.summary { display: grid; grid-template-columns: repeat(auto-fit, minmax(170px, 1fr)); gap: 10px; margin-bottom: 14px; }
.stat { background: #fff; border: 1px solid #d9e2ec; border-radius: 10px; padding: 12px 14px; box-shadow: 0 1px 2px rgba(16,42,67,.06); }
.stat .label { color: #627d98; font-size: 12px; }
.stat .value { font-size: 22px; font-weight: 700; margin-top: 4px; }
.panel { background: #fff; border: 1px solid #d9e2ec; border-radius: 12px; box-shadow: 0 2px 8px rgba(16,42,67,.06); overflow: hidden; }
.panel-head { padding: 14px 16px; border-bottom: 1px solid #e4ebf3; display: flex; justify-content: space-between; gap: 12px; align-items: center; }
.hint { color: #627d98; font-size: 12px; }
.table-wrap { overflow: auto; }
.order-table { width: 100%; border-collapse: collapse; min-width: 1220px; }
.order-table th, .order-table td { padding: 10px 10px; border-bottom: 1px solid #e4ebf3; vertical-align: top; text-align: left; }
.order-table th { color: #627d98; font-size: 12px; font-weight: 700; background: #f8fbff; position: sticky; top: 0; z-index: 1; white-space: nowrap; }
.row { cursor: pointer; }
.row:hover { background: #f6fbff; }
.row.selected { outline: 2px solid #2680c2; outline-offset: -2px; background: #f6fbff; }
.primary { font-weight: 700; }
.sub-text { color: #627d98; font-size: 12px; margin-top: 4px; line-height: 1.35; }
.col-status { width: 108px; max-width: 116px; }
.status-stack { min-width: 80px; max-width: 108px; }
.status-stack .sub-text { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.col-name { min-width: 84px; max-width: 140px; }
.col-travel { white-space: nowrap; min-width: 104px; }
.col-booking { min-width: 185px; max-width: 240px; }
.tag-list { display: flex; flex-wrap: wrap; gap: 4px; margin-top: 4px; }
.mini-tag { display: inline-block; padding: 2px 6px; border-radius: 5px; font-size: 11px; font-weight: 600; background: #e8f1fa; color: #1e4e79; white-space: nowrap; }
.mini-tag.auto { background: #eef2f7; color: #486581; }
.mini-tag.warn { background: #fef3c7; color: #92400e; }
.badge { display: inline-block; border-radius: 999px; padding: 5px 10px; font-size: 12px; font-weight: 700; white-space: nowrap; }
.idle { background: #e4ebf3; color: #334e68; }
.wait { background: #dbeafe; color: #0b3d91; }
.run { background: #ffedd5; color: #9a3412; }
.ok { background: #d1fae5; color: #065f46; }
.off { background: #e5e7eb; color: #374151; }
.manual { background: #fee2e2; color: #991b1b; }
.miss { background: #fef3c7; color: #92400e; }
button { border: 0; border-radius: 8px; padding: 8px 11px; font-weight: 700; cursor: pointer; }
button:disabled { opacity: .45; cursor: not-allowed; }
.detail-primary { background: #1d765c; color: #fff; }
.danger { background: #b42318; color: #fff; }
.ghost { background: #e4ebf3; color: #334e68; }
.small { font-size: 12px; padding: 6px 9px; }
.req { color: #b42318; font-weight: 700; margin-left: 2px; }
.missing { color: #b42318; font-weight: 600; }
.missing-tag { color: #b42318; font-size: 11px; font-weight: 700; margin-left: 6px; }
.banner { margin-bottom: 12px; padding: 10px 12px; border-radius: 8px; background: #fef2f2; border: 1px solid #fca5a5; color: #991b1b; font-size: 13px; line-height: 1.6; }
.footer { margin-top: 16px; color: #627d98; font-size: 12px; }
code { background: #eef2f7; padding: 2px 5px; border-radius: 5px; }
.modal[hidden] { display: none; }
.modal { position: fixed; inset: 0; z-index: 10; }
.modal-backdrop { position: absolute; inset: 0; background: rgba(16,42,67,.34); }
.modal-panel { position: absolute; right: 0; top: 0; height: 100%; width: min(760px, 96vw); background: #fff; box-shadow: -8px 0 24px rgba(16,42,67,.18); overflow: auto; }
.modal-top { padding: 16px; border-bottom: 1px solid #e4ebf3; display: flex; justify-content: space-between; gap: 12px; align-items: flex-start; position: sticky; top: 0; background: #fff; z-index: 1; }
.detail-body { padding: 14px 16px 24px; }
.section { margin-top: 14px; padding: 12px 14px; border: 1px solid #e4ebf3; border-radius: 10px; background: #fbfdff; }
.section:first-child { margin-top: 0; }
.section h3 { margin: 0 0 10px; font-size: 14px; display: flex; align-items: center; justify-content: space-between; gap: 8px; }
.controls { display: flex; gap: 8px; align-items: center; flex-wrap: wrap; }
.check-option { display: inline-flex; align-items: center; gap: 6px; padding: 7px 11px; border: 1px solid #cbd5e1; border-radius: 8px; background: #fff; font-size: 13px; font-weight: 600; color: #334e68; cursor: pointer; user-select: none; }
.check-option input[type="checkbox"] { width: 15px; height: 15px; margin: 0; accent-color: #1d765c; cursor: pointer; }
.control-note { margin-top: 10px; padding: 9px 11px; border-radius: 8px; background: #f1f5f9; border: 1px solid #e2e8f0; font-size: 12px; line-height: 1.6; color: #486581; }
.control-note strong { color: #18202a; }
.control-note .active-mode { color: #1d765c; font-weight: 700; }
.log-box { margin-top: 10px; padding: 10px 12px; border-radius: 8px; background: #0f172a; color: #e2e8f0; font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 12px; line-height: 1.55; max-height: 300px; overflow: auto; }
.log-line { padding: 2px 4px; border-radius: 4px; white-space: pre-wrap; word-break: break-all; }
.log-sep { color: #38bdf8; font-weight: 700; margin-top: 4px; }
.log-manual { background: rgba(245, 158, 11, 0.22); color: #fde68a; font-weight: 700; border-left: 3px solid #f59e0b; padding-left: 7px; margin: 2px 0; }
.log-error { color: #fca5a5; }
.log-ok { color: #6ee7b7; font-weight: 600; }
.manual-alert { margin-top: 10px; padding: 10px 12px; border-radius: 8px; background: #fffbeb; border: 1.5px solid #f59e0b; color: #92400e; font-size: 13px; font-weight: 700; line-height: 1.55; }
.live-status { margin-top: 10px; padding: 9px 11px; border-radius: 8px; background: #f0f9ff; border: 1px solid #bae6fd; font-size: 12px; line-height: 1.7; color: #0c4a6e; }
.live-row { display: flex; gap: 8px; }
.live-label { flex: 0 0 76px; color: #486581; font-weight: 700; }
.live-value { flex: 1; word-break: break-all; }
.form-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(220px, 1fr)); gap: 10px 14px; }
.form-field { display: flex; flex-direction: column; gap: 4px; }
.form-field label { color: #486581; font-size: 12px; font-weight: 600; }
.form-field input, .form-field select { width: 100%; padding: 7px 9px; border: 1px solid #cbd5e1; border-radius: 7px; font-size: 13px; background: #fff; }
.form-field.field-missing label { color: #b42318; }
.input-missing { border-color: #d92d20 !important; background: #fff5f5 !important; }
.member-row { display: grid; grid-template-columns: 1fr 1fr auto; gap: 8px; margin-bottom: 8px; align-items: center; }
.save-row { display: flex; gap: 10px; align-items: center; margin-top: 14px; flex-wrap: wrap; }
.note { color: #627d98; font-size: 12px; }
.save-ok { color: #065f46; font-size: 12px; font-weight: 600; }
.save-err { color: #b42318; font-size: 12px; font-weight: 600; }
.proxy-popover { position: fixed; inset: 0; z-index: 30; }
.proxy-popover-backdrop { position: absolute; inset: 0; background: rgba(16,42,67,.28); }
.proxy-popover-panel { position: absolute; right: 0; top: 0; height: 100%; width: min(430px, 94vw); background: #fff; box-shadow: -10px 0 28px rgba(16,42,67,.22); overflow: auto; padding: 18px 20px 26px; }
.proxy-popover-panel h3 { margin: 0 0 4px; font-size: 16px; display: flex; align-items: center; justify-content: space-between; gap: 10px; }
.proxy-popover-panel .sub { color: #627d98; font-size: 12px; margin-bottom: 12px; }
.proxy-popover-panel dl { display: grid; grid-template-columns: 92px 1fr; gap: 8px 12px; margin: 0; font-size: 13px; }
.proxy-popover-panel dt { color: #627d98; font-weight: 700; }
.proxy-popover-panel dd { margin: 0; word-break: break-all; line-height: 1.55; }
.proxy-popover-panel a { color: #2680c2; word-break: break-all; }
</style>
</head>
<body>
<header>
  <div>
    <h1>美签守候 V4 管理台</h1>
    <div class="sub">真实实例资料维护：一个用户/订单 = 一条记录；点击行查看详情、必填项（带 * 号）与资料补填。</div>
  </div>
  <div class="tools">
    <button class="ghost" onclick="refresh()">刷新</button>
  </div>
</header>
<main>
  <section class="summary" id="summary"></section>
  <section class="panel">
    <div class="panel-head">
      <h2>订单列表</h2>
      <div class="hint">点击一行查看用户/订单详情，带 * 号字段为必填，可在详情中修改补充</div>
    </div>
    <div class="table-wrap">
      <table class="order-table">
        <thead>
          <tr>
            <th class="col-status">状态</th>
            <th class="col-name">名称</th>
            <th>用户/订单</th>
            <th>区域/领馆</th>
            <th class="col-travel">计划出行时间</th>
            <th class="col-booking">预约时间建议</th>
            <th>放号时间</th>
            <th>成员</th>
            <th>资料完整度</th>
            <th>更新时间</th>
            <th>操作</th>
          </tr>
        </thead>
        <tbody id="rows"></tbody>
      </table>
    </div>
  </section>
  <div class="footer">接口：<code>GET /api/orders</code>，<code>POST /api/action</code>（<code>reload</code> / <code>update_profile</code> / <code>start</code> / <code>stop</code>）；仅监听 <code>127.0.0.1</code>。管理台读取并维护本地真实 instances.json / config.json / secrets.env，点击“开始抢号”将直接启动真实 worker 脚本。</div>
</main>
<div class="modal" id="modal" hidden>
  <div class="modal-backdrop" onclick="closeDetail()"></div>
  <aside class="modal-panel" aria-label="订单详情">
    <div class="modal-top">
      <div>
        <h2 id="modal-title">订单详情</h2>
        <div class="sub-text" id="modal-meta"></div>
      </div>
      <button class="ghost" onclick="closeDetail()">关闭</button>
    </div>
    <div class="detail-body" id="detail"></div>
  </aside>
</div>
<script>
let orders = [];
let selectedOrderId = null;
const immediateSelection = new Map();
const scavengeSelection = new Map();
const autoClickSelection = new Map();
let POSTS = ['上海', '北京', '广州', '沈阳', '武汉'];
const POST_RULES = {
  '上海': '每周一 15:00',
  '北京': '每周四 11:00',
  '广州': '每周二 10:00、每周三 09:30',
  '沈阳': '每周四 12:00',
  '武汉': '每周四 16:00',
};
function isImmediateSelected(order) {
  if (immediateSelection.has(order.order_id)) {
    return immediateSelection.get(order.order_id);
  }
  return order.start_mode === 'immediate';
}
function isScavengeSelected(order) {
  if (scavengeSelection.has(order.order_id)) {
    return scavengeSelection.get(order.order_id);
  }
  return Boolean(order.scavenge_enabled);
}
function isAutoClickSelected(order) {
  if (autoClickSelection.has(order.order_id)) {
    return autoClickSelection.get(order.order_id);
  }
  return Boolean(order.auto_challenge_click);
}
function fmtCountdown(iso) {
  if (!iso) return '--';
  const dt = new Date(iso);
  if (Number.isNaN(dt.getTime())) return '--';
  const sec = Math.max(0, Math.floor((dt.getTime() - Date.now()) / 1000));
  if (sec <= 0) return '即将触发';
  const d = Math.floor(sec / 86400);
  const h = Math.floor((sec % 86400) / 3600);
  const m = Math.floor((sec % 3600) / 60);
  const s = sec % 60;
  if (d > 0) return `${d}天 ${h}小时 ${m}分`;
  if (h > 0) return `${h}小时 ${m}分 ${s}秒`;
  return `${String(m).padStart(2, '0')}:${String(s).padStart(2, '0')}`;
}

function esc(v) {
  return (v === null || v === undefined) ? '' : String(v);
}
function fmtTime(v) {
  if (!v) return '--';
  const d = new Date(v);
  if (Number.isNaN(d.getTime())) return v;
  const p = (n) => String(n).padStart(2, '0');
  return `${d.getFullYear()}-${p(d.getMonth()+1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`;
}
function statusClass(status) {
  const s = String(status || '');
  if (s === 'DONE' || s === 'success') return 'ok';
  if (s === 'SCHEDULED_WAIT' || s === 'scheduled_wait') return 'wait';
  if (s === 'MANUAL_WAIT' || s === 'manual_required') return 'manual';
  if (s === 'STOPPED' || s === 'stopped') return 'off';
  if (s === 'idle' || !s) return 'idle';
  return 'run';
}
function div(className, text) {
  const d = document.createElement('div');
  if (className) d.className = className;
  if (text !== undefined) d.textContent = text;
  return d;
}
function cell(child, className) {
  const td = document.createElement('td');
  if (className) td.className = className;
  td.appendChild(child);
  return td;
}
function findOrder() {
  return orders.find(o => o.order_id === selectedOrderId) || null;
}
function renderSummary() {
  const root = document.getElementById('summary');
  root.replaceChildren();
  const total = orders.length;
  const done = orders.filter(o => o.status === 'DONE' || o.status === 'success').length;
  const active = orders.filter(o => !['idle', 'DONE', 'success', 'STOPPED', 'stopped', 'PAUSED', 'MANUAL_WAIT', 'manual_required'].includes(o.status)).length;
  const manual = orders.filter(o => o.status === 'MANUAL_WAIT' || o.status === 'manual_required').length;
  const incomplete = orders.filter(o => (o.required_missing || []).length > 0).length;
  const stats = [['订单记录', total], ['已抢到', done], ['守候/等待中', active], ['需要人工', manual], ['资料待补', incomplete]];
  for (const [label, value] of stats) {
    const box = div('stat');
    box.appendChild(div('label', label));
    box.appendChild(div('value', String(value)));
    root.appendChild(box);
  }
}
function renderRows() {
  const root = document.getElementById('rows');
  root.replaceChildren();
  for (const order of orders) {
    const tr = document.createElement('tr');
    tr.className = `row ${selectedOrderId === order.order_id ? 'selected' : ''}`;
    tr.onclick = () => openDetail(order.order_id);

    const status = div('status-stack');
    status.appendChild(div(`badge ${statusClass(order.status)}`, order.status_label || order.status));
    const stepText = div('sub-text', order.current_step || '--');
    stepText.title = order.current_step || '';
    status.appendChild(stepText);
    tr.appendChild(cell(status, 'col-status'));

    const nameBox = div();
    nameBox.appendChild(div('primary', order.applicant_name || '--'));
    tr.appendChild(cell(nameBox, 'col-name'));

    const user = div();
    user.appendChild(div('primary', order.user_name));
    user.appendChild(div('sub-text', order.order_id));
    if (order.visa_type) user.appendChild(div('sub-text', order.visa_type));
    tr.appendChild(cell(user));

    const region = div();
    region.appendChild(div('primary', order.target_post || '待填写'));
    region.appendChild(div('sub-text', order.region || '--'));
    tr.appendChild(cell(region));

    const travel = div();
    travel.appendChild(div('primary', order.travel_date || '未指定'));
    if (order.travel_date) {
      const hint = div('sub-text', '仅展示');
      if (order.notes) hint.title = order.notes;
      travel.appendChild(hint);
    }
    tr.appendChild(cell(travel, 'col-travel'));

    const booking = div();
    booking.appendChild(div('primary', order.booking_date_text || '不限日期'));
    const tags = div('tag-list');
    if (order.date_end_auto) tags.appendChild(div('mini-tag auto', '按出行前推算'));
    if (order.weekdays_text) tags.appendChild(div('mini-tag', order.weekdays_text));
    if (order.preferred_slot_text) tags.appendChild(div('mini-tag', order.preferred_slot_text));
    const bl = order.blacklist || [];
    if (bl.length) {
      const blTag = div('mini-tag warn', bl.length <= 2 ? `排除 ${bl.join('、')}` : `排除 ${bl.length} 天`);
      blTag.title = `排除日期：${bl.join(', ')}`;
      tags.appendChild(blTag);
    }
    if (tags.childNodes.length) booking.appendChild(tags);
    if (order.notes) booking.title = order.notes;
    tr.appendChild(cell(booking, 'col-booking'));

    const release = div();
    release.appendChild(div('primary', order.release_rule || '--'));
    tr.appendChild(cell(release));

    const members = div();
    if (order.member_count > 0) {
      members.appendChild(div('primary', `成员 ${order.member_count} 人`));
      members.appendChild(div(order.member_ready ? 'sub-text' : 'sub-text missing', order.member_ready ? '已填写' : '姓名不完整'));
    } else {
      members.appendChild(div('primary', '默认（选填）'));
      members.appendChild(div('sub-text', '不校验姓名'));
    }
    tr.appendChild(cell(members));

    const complete = div();
    const missing = order.required_missing || [];
    if (missing.length) {
      complete.appendChild(div('badge miss', `待补 ${missing.length} 项`));
      complete.appendChild(div('sub-text', missing.join('、')));
    } else {
      complete.appendChild(div('badge ok', '已完整'));
      complete.appendChild(div('sub-text', '必填项齐全'));
    }
    tr.appendChild(cell(complete));

    const updated = div();
    updated.appendChild(div('sub-text', fmtTime(order.updated_at)));
    tr.appendChild(cell(updated));

    const action = document.createElement('button');
    action.className = 'ghost small';
    action.textContent = '详情';
    action.onclick = (event) => { event.stopPropagation(); openDetail(order.order_id); };
    tr.appendChild(cell(action));
    root.appendChild(tr);
  }
}
function item(label, value, required, missingText) {
  const dl = document.createElement('dl');
  dl.className = 'item';
  const dt = document.createElement('dt');
  dt.textContent = label;
  if (required) {
    const star = document.createElement('span');
    star.className = 'req';
    star.textContent = '*';
    dt.appendChild(star);
  }
  const dd = document.createElement('dd');
  const isEmpty = value === null || value === undefined || value === '';
  if (isEmpty && required) {
    dd.className = 'missing';
    dd.textContent = missingText || '待填写（必填）';
  } else {
    dd.textContent = isEmpty ? '--' : String(value);
  }
  dl.appendChild(dt);
  dl.appendChild(dd);
  return dl;
}
function formField(labelText, required, control, isMissing) {
  const wrap = div(isMissing ? 'form-field field-missing' : 'form-field');
  const label = document.createElement('label');
  label.textContent = labelText;
  if (required) {
    const star = document.createElement('span');
    star.className = 'req';
    star.textContent = '*';
    label.appendChild(star);
  }
  const tag = document.createElement('span');
  tag.className = 'missing-tag';
  tag.textContent = isMissing ? '待填写（必填）' : '';
  label.appendChild(tag);
  if (isMissing) control.classList.add('input-missing');
  const syncMissing = () => {
    if (!required) return;
    const empty = !String(control.value || '').trim();
    wrap.classList.toggle('field-missing', empty);
    control.classList.toggle('input-missing', empty);
    tag.textContent = empty ? '待填写（必填）' : '';
  };
  control.addEventListener('input', syncMissing);
  control.addEventListener('change', syncMissing);
  wrap.appendChild(label);
  wrap.appendChild(control);
  return wrap;
}
function makeInput(type, value, placeholder) {
  const input = document.createElement('input');
  input.type = type;
  input.value = value === null || value === undefined ? '' : String(value);
  if (placeholder) input.placeholder = placeholder;
  return input;
}
function makeSelect(options, value) {
  const select = document.createElement('select');
  for (const opt of options) {
    const option = document.createElement('option');
    option.value = opt.value;
    option.textContent = opt.label;
    select.appendChild(option);
  }
  select.value = value || '';
  return select;
}
function addMemberRow(target, member) {
  const container = target || document.getElementById('edit-members');
  if (!container) return;
  const row = div('member-row');
  const surnameVal = member ? member.surname_en : '';
  const givenVal = member ? member.given_name_en : '';
  const surname = makeInput('text', surnameVal, '护照英文姓，如 ZHANG（选填）');
  surname.className = 'member-surname';
  const given = makeInput('text', givenVal, '护照英文名，如 SAN（选填）');
  given.className = 'member-given';
  const remove = document.createElement('button');
  remove.className = 'ghost small';
  remove.textContent = '删除';
  remove.onclick = () => row.remove();
  row.appendChild(surname);
  row.appendChild(given);
  row.appendChild(remove);
  container.appendChild(row);
}
function manualReasonText(reason) {
  const map = {
    cf_challenge: '请在浏览器窗口中勾选 Cloudflare「请验证您是真人」安全验证框',
    first_screen_challenge: '请在浏览器窗口中勾选 Cloudflare「请验证您是真人」验证框，等待自动跳转到登录页',
    atlas_captcha: '请在浏览器登录页输入图形验证码并点击登录',
    email_otp: '请查收账号邮箱的一次性验证码，在浏览器填入并提交',
    challenge: '请在浏览器窗口中完成安全验证',
    site_challenge: '请在浏览器窗口中完成站点安全验证',
    site_challenge_verify: '核对预约结果时遇到安全验证，请在浏览器窗口中完成验证',
    access: '页面访问受限或登录会话失效，请在浏览器中刷新页面或重新完成验证'
  };
  return map[reason] || reason;
}
function renderControlSection(order) {
  const box = div('section');
  box.id = 'modal-control-section';
  const title = document.createElement('h3');
  const left = document.createElement('span');
  left.textContent = '抢号操作';
  const statusBadge = div(`badge ${statusClass(order.status)}`, order.worker_running ? `${order.status_label}（PID ${order.worker_pid}）` : (order.status_label || order.status));
  title.appendChild(left);
  title.appendChild(statusBadge);
  box.appendChild(title);

  const missing = order.required_missing || [];
  const immediateChecked = isImmediateSelected(order);
  const scavengeChecked = isScavengeSelected(order);
  const autoClickChecked = isAutoClickSelected(order);
  const row = div('controls');

  const startBtn = document.createElement('button');
  startBtn.className = 'detail-primary';
  startBtn.textContent = order.worker_running ? '运行中' : '开始抢号';
  startBtn.disabled = !!order.worker_running;
  if (missing.length > 0) startBtn.title = `点击前请确保已填写标红必填项：${missing.join('、')}`;
  startBtn.onclick = () => startOrder(order.order_id);
  row.appendChild(startBtn);

  const checkLabel = document.createElement('label');
  checkLabel.className = 'check-option';
  const checkbox = document.createElement('input');
  checkbox.type = 'checkbox';
  checkbox.id = 'immediate-toggle';
  checkbox.checked = immediateChecked;
  checkbox.disabled = !!order.worker_running;
  checkbox.onchange = () => {
    immediateSelection.set(order.order_id, checkbox.checked);
    updateModalControls(order);
  };
  checkLabel.appendChild(checkbox);
  checkLabel.appendChild(document.createTextNode('是否立即'));
  row.appendChild(checkLabel);

  const scavLabel = document.createElement('label');
  scavLabel.className = 'check-option';
  const scavBox = document.createElement('input');
  scavBox.type = 'checkbox';
  scavBox.id = 'scavenge-toggle';
  scavBox.checked = scavengeChecked;
  scavBox.disabled = !!order.worker_running;
  scavBox.onchange = () => {
    scavengeSelection.set(order.order_id, scavBox.checked);
    updateModalControls(order);
  };
  scavLabel.appendChild(scavBox);
  scavLabel.appendChild(document.createTextNode('开启平时捡漏'));
  row.appendChild(scavLabel);

  const autoClickLabel = document.createElement('label');
  autoClickLabel.className = 'check-option';
  const autoClickBox = document.createElement('input');
  autoClickBox.type = 'checkbox';
  autoClickBox.id = 'auto-click-toggle';
  autoClickBox.checked = autoClickChecked;
  autoClickBox.disabled = !!order.worker_running;
  autoClickBox.onchange = () => {
    autoClickSelection.set(order.order_id, autoClickBox.checked);
    updateModalControls(order);
  };
  autoClickLabel.appendChild(autoClickBox);
  autoClickLabel.appendChild(document.createTextNode('自动过验证'));
  row.appendChild(autoClickLabel);

  const checkNowBtn = document.createElement('button');
  checkNowBtn.className = 'ghost';
  checkNowBtn.textContent = '立即查一次';
  checkNowBtn.disabled = !(order.worker_running && order.status === 'WATCH');
  checkNowBtn.onclick = () => checkNowOrder(order.order_id);
  row.appendChild(checkNowBtn);

  const stopBtn = document.createElement('button');
  stopBtn.className = 'danger';
  stopBtn.textContent = '停止';
  stopBtn.disabled = !order.worker_running;
  stopBtn.onclick = () => stopOrder(order.order_id);
  row.appendChild(stopBtn);
  box.appendChild(row);

  const note = div('control-note');
  const leadM = order.ready_lead_minutes || 10;
  const graceM = order.post_release_grace_minutes || 5;
  const pollM = Math.max(1, Math.round((order.poll_interval_seconds || 300) / 60));
  const startText = order.non_immediate_start_at ? fmtTime(order.non_immediate_start_at) : '待选择目标领馆后确定';
  const releaseText = order.next_release_at ? fmtTime(order.next_release_at) : '--';
  const ruleText = order.release_rule ? ` / ${order.release_rule}` : '';

  const line1 = div();
  const tag1 = document.createElement('strong');
  tag1.textContent = immediateChecked ? '启动方式：立即启动' : `启动方式：定时（放号前 ${leadM} 分钟）`;
  line1.appendChild(tag1);
  line1.appendChild(document.createTextNode(
    immediateChecked
      ? ' — 立刻启动浏览器登录并进入日历查号（下一次放号：' + releaseText + ruleText + '）。'
      : ` — 将在 ${startText} 自动启动（下一次放号：${releaseText}${ruleText}）。`
  ));
  note.appendChild(line1);

  const line2 = div();
  const tag2 = document.createElement('strong');
  tag2.textContent = scavengeChecked ? `捡漏退号：已开启（每 ${pollM} 分钟刷一次）` : `捡漏退号：已关闭（仅放号前 ${leadM} 分 ~ 后 ${graceM} 分）`;
  line2.appendChild(tag2);
  line2.appendChild(document.createTextNode(
    scavengeChecked
      ? ' — 平时低频扫退号有号即抢，临近放号自动切高频冲刺。'
      : ' — 不在放号窗口或放号结束无号时自动停止，不空转、不无意义重试。'
  ));
  note.appendChild(line2);

  const line3 = div();
  const tag3 = document.createElement('strong');
  tag3.textContent = autoClickChecked ? '自动过验证：已开启（单次拟人点击，失败回退人工）' : '自动过验证：已关闭（首屏 CF 挑战等待人工勾选）';
  line3.appendChild(tag3);
  line3.appendChild(document.createTextNode(
    autoClickChecked
      ? ' — 启动后遇到托管复选框自动点击一次，结果按页面反馈判定（复选框重现即失败）；连续 2 次失败自动降级纯人工，人工通过一次即恢复。'
      : ' — 保持原有行为：挑战页仅提示，由人工在浏览器中完成验证。'
  ));
  note.appendChild(line3);
  box.appendChild(note);

  const live = div('live-status');
  live.id = 'live-status';
  const addLive = (label, value) => {
    if (value === undefined || value === null || value === '') return;
    const line = div('live-row');
    line.appendChild(div('live-label', label));
    line.appendChild(div('live-value', value));
    live.appendChild(line);
  };
  const showManual = Boolean(order.worker_running && (order.manual_reason || order.status === 'MANUAL_WAIT' || order.status === 'PAUSED' || order.status === 'WAITING_START'));
  let modeLabel = order.watch_mode || '';
  if (!modeLabel) {
    if (order.status === 'SCHEDULED_WAIT') modeLabel = `定时待机中（放号前 ${leadM} 分钟启动）`;
    else if (order.status === 'WATCH') modeLabel = scavengeChecked ? `捡漏守候中（每 ${pollM} 分钟刷一次，有号即抢）` : '放号前守候中';
    else if (order.status === 'FAST_READ' || order.status === 'HIT' || order.status === 'SUBMITTING') modeLabel = '放号冲刺中';
  } else if (modeLabel === '捡漏守候中') {
    modeLabel = `捡漏守候中（每 ${pollM} 分钟刷一次，有号即抢）`;
  }
  if (modeLabel) addLive('当前模式', modeLabel);
  addLive('实时状态', order.detail || '');
  if (order.last_check_at || order.last_check_result) {
    const chkParts = [];
    if (order.last_check_at) chkParts.push(fmtTime(order.last_check_at));
    if (order.last_check_post) chkParts.push(order.last_check_post);
    if (order.last_check_result) chkParts.push(order.last_check_result);
    addLive('最近查号', chkParts.join(' ｜ '));
  }
  if (order.worker_running && order.next_poll_at && scavengeChecked) {
    addLive('下次查号', `${fmtCountdown(order.next_poll_at)} 后（${fmtTime(order.next_poll_at)}）`);
  }
  if (order.worker_running && order.budget_expires_at) {
    const remMin = Math.max(0, Math.round((new Date(order.budget_expires_at).getTime() - Date.now()) / 60000));
    addLive('会话剩余', `剩余 ${remMin} 分钟（${fmtTime(order.budget_expires_at)} 到期）`);
  }
  if (order.next_release_at) {
    addLive('下次放号', `${fmtTime(order.next_release_at)}（${fmtCountdown(order.next_release_at)}后${ruleText}）`);
  }
  addLive('浏览器', order.chrome_running ? `运行中（PID ${order.chrome_pid}）` : '未运行');
  let egressText = '—';
  if (order.worker_running) {
    if (order.egress_ip) {
      let ageText = '';
      if (order.egress_checked_at) {
        const dt = new Date(order.egress_checked_at);
        if (!Number.isNaN(dt.getTime())) {
          const sec = Math.max(0, Math.floor((Date.now() - dt.getTime()) / 1000));
          ageText = `（${sec} 秒前检测）`;
        }
      }
      if (order.egress_error) {
        egressText = `${order.egress_ip}（${order.egress_country || '未知'}）· 探测重试中（${order.egress_error}）${ageText}`;
      } else {
        const rttText = (order.egress_rtt_ms !== null && order.egress_rtt_ms !== undefined) ? ` · 延迟 ${Math.round(order.egress_rtt_ms)}ms` : '';
        egressText = `${order.egress_ip}（${order.egress_country || '未知'}）· 正常${rttText}${ageText}`;
      }
    } else {
      egressText = '未申请';
    }
  }
  addLive('代理出口', egressText);
  addLive('本地 Relay', order.relay_alive ? '运行中' : '未运行');
  if (showManual && order.manual_reason) addLive('人工验证', manualReasonText(order.manual_reason));
  if (order.clock_uncertainty_ms !== null && order.clock_uncertainty_ms !== undefined) {
    addLive('时钟锚定', `偏移 ${order.clock_offset_ms} ms · 不确定度 ±${order.clock_uncertainty_ms} ms`);
  }
  if (order.night_rest_active) addLive('夜间静音', '生效中（23:00-07:00）');
  box.appendChild(live);

  if (showManual) {
    let alertText = '';
    if (order.manual_reason) {
      alertText = `⚠️ 等待人工操作：${manualReasonText(order.manual_reason)}；完成后程序会自动继续`;
    } else if (order.status === 'PAUSED') {
      const fullDetail = String(order.detail || '').trim();
      const shortSummary = fullDetail ? fullDetail.split('；')[0] : '请查看下方运行日志';
      alertText = `⚠️ 程序已暂停：${shortSummary}（请查看下方日志，处理后点击停止并重启）`;
    } else if (order.status === 'WAITING_START') {
      alertText = '⚠️ 等待人工操作：账号已登录就绪，等待手动发送 start 指令开始守候';
    } else {
      alertText = `⚠️ 等待人工操作：${order.detail || '请在浏览器窗口完成验证'}`;
    }
    const alertBox = div('manual-alert', alertText);
    alertBox.id = 'manual-alert-banner';
    box.appendChild(alertBox);
  }

  if (order.worker_running || (order.worker_log_tail && order.worker_log_tail.length)) {
    const logBox = div('log-box');
    logBox.id = 'worker-log';
    const lines = order.worker_log_tail || [];
    if (!lines.length) {
      logBox.appendChild(div('log-line', '脚本已启动，正在等待实时步骤日志...'));
    } else {
      for (const line of lines) {
        let cls = 'log-line';
        if (line.startsWith('=== [')) cls += ' log-sep';
        else if (line.includes('【等待人工操作】') || line.includes('人工验证') || line.includes('MANUAL')) cls += ' log-manual';
        else if (line.includes('【抢号成功】') || line.includes('【人工操作已完成】') || line.includes('登录成功') || line.includes('自检全部通过')) cls += ' log-ok';
        else if (line.includes(' ERROR ') || line.includes(' CRITICAL ') || line.includes(' STRONG ') || line.includes('失败') || line.includes('中止')) cls += ' log-error';
        logBox.appendChild(div(cls, line));
      }
    }
    box.appendChild(logBox);
  }
  return box;
}
function renderProxyPicker(order) {
  const box = div('section');
  box.id = 'modal-proxy-section';
  const title = document.createElement('h3');
  const left = document.createElement('span');
  left.textContent = '代理';
  const badge = div(order.proxy_pool_id ? (order.proxy_pool_configured ? 'badge ok' : 'badge miss')
    : 'badge miss', order.proxy_pool_id ? (order.proxy_pool_configured ? '代理平台已选择' : '所选平台已失效')
    : '未选择代理平台');
  title.appendChild(left);
  title.appendChild(badge);
  box.appendChild(title);

  const poolOptions = order.proxy_pool_options || [];
  if (!poolOptions.length) {
    box.appendChild(div('note', '未配置代理池：使用实例 secrets.env 中的旧式代理凭据。'));
    return box;
  }

  const row = div('controls');
  const sel = document.createElement('select');
  sel.id = 'proxy-pool-select';
  const options = [{value: '', label: '请选择代理平台'}];
  for (const o of poolOptions) {
    options.push({value: o.id, label: o.configured ? o.label : o.label + '（凭据未配置）', disabled: !o.configured});
  }
  for (const opt of options) {
    const option = document.createElement('option');
    option.value = opt.value;
    option.textContent = opt.label;
    option.disabled = !!opt.disabled;
    sel.appendChild(option);
  }
  sel.value = order.proxy_pool_id || '';
  sel.onchange = () => savePoolChoice(order.order_id, sel.value);
  row.appendChild(sel);

  const detailBtn = document.createElement('button');
  detailBtn.className = 'ghost small';
  detailBtn.textContent = '\u24D8 详情';
  detailBtn.title = '查看该平台的接入信息';
  detailBtn.onclick = () => {
    if (!sel.value) { alert('请先选择一个代理平台'); return; }
    renderProxyPopover(sel.value);
  };
  row.appendChild(detailBtn);
  box.appendChild(row);

  const note = div('note', '只选择平台：具体出口 IP 由程序每次 run 启动时自动选择（随机轮换）。凭据由代理池集中管理，不在此展示。');
  box.appendChild(note);
  if (order.proxy_pool_error) box.appendChild(div('missing', '代理池读取异常：' + order.proxy_pool_error));
  return box;
}
function proxyPopoverItem(grid, label, value, opts) {
  const dt = document.createElement('dt');
  dt.textContent = label;
  const dd = document.createElement('dd');
  if (opts && opts.link && value) {
    const a = document.createElement('a');
    a.href = value;
    a.target = '_blank';
    a.rel = 'noopener';
    a.textContent = value;
    dd.appendChild(a);
  } else {
    dd.textContent = value || '（未配置）';
  }
  grid.appendChild(dt);
  grid.appendChild(dd);
}
function renderProxyPopover(poolId) {
  const old = document.getElementById('proxy-popover');
  if (old) old.remove();
  const wrap = div('proxy-popover');
  wrap.id = 'proxy-popover';
  const backdrop = div('proxy-popover-backdrop');
  backdrop.onclick = () => wrap.remove();
  const panel = div('proxy-popover-panel');
  const title = document.createElement('h3');
  const left = document.createElement('span');
  left.textContent = '代理详情';
  const close = document.createElement('button');
  close.className = 'ghost small';
  close.textContent = '关闭';
  close.onclick = () => wrap.remove();
  title.appendChild(left);
  title.appendChild(close);
  panel.appendChild(title);
  const sub = div('sub', '页面含接入凭据，仅供本机查看（管理台仅监听 127.0.0.1）');
  panel.appendChild(sub);
  const loading = div('note', '加载中...');
  panel.appendChild(loading);
  wrap.appendChild(backdrop);
  wrap.appendChild(panel);
  document.body.appendChild(wrap);
  fetch('/api/proxy?pool_id=' + encodeURIComponent(poolId), {cache: 'no-store'})
    .then(resp => resp.json())
    .then(data => {
      if (!data.ok) { loading.textContent = data.error || '加载失败'; return; }
      const info = data.proxy;
      const grid = document.createElement('dl');
      grid.id = 'proxy-popover-grid';
      proxyPopoverItem(grid, '名称', info.label);
      proxyPopoverItem(grid, '提供商', info.provider);
      proxyPopoverItem(grid, '平台账号', info.account);
      proxyPopoverItem(grid, '后台链接', info.dashboard_url, {link: true});
      proxyPopoverItem(grid, '接入用户名', (info.users || []).join('、'));
      proxyPopoverItem(grid, '接入密码', (info.passes || []).join('、'));
      proxyPopoverItem(grid, '密码模式', info.pass_mode + '（' + info.pass_mode_note + '）');
      proxyPopoverItem(grid, '网关', info.gateway);
      proxyPopoverItem(grid, '可用出口', info.configured_count + ' / ' + info.endpoint_count + ' 条');
      proxyPopoverItem(grid, '状态', info.configured ? '凭据已配置，可选用' : '凭据未配置，不可选用');
      proxyPopoverItem(grid, '说明', info.note);
      loading.replaceWith(grid);
    })
    .catch(() => { loading.textContent = '加载失败，请重试'; });
}
function updateModalControls(order) {
  const existing = document.getElementById('modal-control-section');
  if (!existing || !order) return;
  const oldLog = document.getElementById('worker-log');
  const shouldPinBottom = !oldLog || (oldLog.scrollHeight - oldLog.scrollTop - oldLog.clientHeight < 36);
  const oldScrollTop = oldLog ? oldLog.scrollTop : 0;
  existing.replaceWith(renderControlSection(order));
  const newLog = document.getElementById('worker-log');
  if (newLog) {
    newLog.scrollTop = shouldPinBottom ? newLog.scrollHeight : oldScrollTop;
  }
}
function renderModal() {
  const modal = document.getElementById('modal');
  const order = findOrder();
  if (!order) {
    modal.hidden = true;
    selectedOrderId = null;
    return;
  }
  modal.hidden = false;
  document.getElementById('modal-title').textContent = order.applicant_name
    ? `${order.applicant_name}（${order.user_name}）· ${order.region || '领区待填写'}`
    : `${order.user_name} · ${order.region || '领区待填写'}`;
  document.getElementById('modal-meta').textContent = `${order.order_id} · 目标领馆 ${order.target_post || '待填写'} · 放号时间 ${order.release_rule || '--'} · 成员 ${order.member_count} 人`;
  const root = document.getElementById('detail');
  root.replaceChildren();

  const missing = order.required_missing || [];
  if (missing.length) {
    root.appendChild(div('banner', `以下必填项待补充（已在下方标红）：${missing.join('、')}。填写并点击“保存资料”后即可点击“开始抢号”。`));
  }

  root.appendChild(renderProxyPicker(order));
  root.appendChild(renderControlSection(order));

  const editBox = div('section');
  const editTitle = document.createElement('h3');
  editTitle.textContent = '订单与账号资料（带 * 号为必填，未填已标红）';
  editBox.appendChild(editTitle);
  const formGrid = div('form-grid');

  const applicantNameInput = makeInput('text', order.applicant_name, '如 徐伟萌（可选）');
  applicantNameInput.id = 'edit-applicant-name';
  formGrid.appendChild(formField('申请人名称', false, applicantNameInput, false));

  const usernameInput = makeInput('text', order.username, '账号用户名（必填）');
  usernameInput.id = 'edit-username';
  formGrid.appendChild(formField('账号用户名', true, usernameInput, !order.username));

  const passwordInput = makeInput('text', order.password, '未设置（必填）');
  passwordInput.id = 'edit-password';
  formGrid.appendChild(formField('登录密码', true, passwordInput, !order.password));

  const visaInput = makeInput('text', order.visa_type, '如 B1/B2');
  visaInput.id = 'edit-visa-type';
  formGrid.appendChild(formField('签证类型', false, visaInput, false));

  const postSelect = makeSelect([{value: '', label: '待填写（必填）'}].concat(POSTS.map(p => ({value: p, label: p}))), order.target_post);
  postSelect.id = 'edit-post';
  formGrid.appendChild(formField('目标领馆', true, postSelect, !order.target_post));

  const releaseInput = makeInput('text', order.release_rule || '--', '');
  releaseInput.readOnly = true;
  releaseInput.id = 'edit-release-rule';
  releaseInput.style.background = '#f1f5f9';
  postSelect.addEventListener('change', () => {
    releaseInput.value = POST_RULES[postSelect.value] || '--';
  });
  formGrid.appendChild(formField('放号时间', false, releaseInput, false));

  const profileSelect = makeSelect([
    {value: '', label: '待填写（必填）'},
    {value: 'persistent', label: 'persistent'},
    {value: 'fresh', label: 'fresh'}
  ], order.profile_mode);
  profileSelect.id = 'edit-profile-mode';
  formGrid.appendChild(formField('profile_mode', true, profileSelect, !['persistent', 'fresh'].includes(order.profile_mode)));

  const travelDateInput = makeInput('text', order.travel_date, 'YYYY-MM-DD（仅展示，未填结束日期时按前一日推算）');
  travelDateInput.id = 'edit-travel-date';
  formGrid.appendChild(formField('计划出行时间（仅展示）', false, travelDateInput, false));

  const dateStartInput = makeInput('text', order.date_range_start, 'YYYY-MM-DD（可选）');
  dateStartInput.id = 'edit-date-start';
  formGrid.appendChild(formField('日期范围开始', false, dateStartInput, false));

  const dateEndInput = makeInput('text', order.date_range_end, order.travel_date ? `留空则自动推算为 ${order.effective_date_end}` : 'YYYY-MM-DD（可选）');
  dateEndInput.id = 'edit-date-end';
  formGrid.appendChild(formField('日期范围结束', false, dateEndInput, false));

  const weekdaysWrap = div('form-field');
  weekdaysWrap.style.gridColumn = '1 / -1';
  const weekdaysLabel = document.createElement('label');
  weekdaysLabel.textContent = '星期偏好（可选，不选表示不限）';
  weekdaysWrap.appendChild(weekdaysLabel);
  const weekdaysRow = div('controls');
  const curWeekdays = new Set(order.weekdays || []);
  for (const [val, txt] of [[1, '周一'], [2, '周二'], [3, '周三'], [4, '周四'], [5, '周五'], [6, '周六'], [7, '周日']]) {
    const lbl = document.createElement('label');
    lbl.className = 'check-option';
    const cb = document.createElement('input');
    cb.type = 'checkbox';
    cb.className = 'edit-weekday';
    cb.value = String(val);
    cb.checked = curWeekdays.has(val);
    lbl.appendChild(cb);
    lbl.appendChild(document.createTextNode(txt));
    weekdaysRow.appendChild(lbl);
  }
  weekdaysWrap.appendChild(weekdaysRow);
  formGrid.appendChild(weekdaysWrap);

  const timePartsWrap = div('form-field');
  const timePartsLabel = document.createElement('label');
  timePartsLabel.textContent = '时段偏好（可选，不选表示全天）';
  timePartsWrap.appendChild(timePartsLabel);
  const timePartsRow = div('controls');
  const curParts = new Set(order.time_parts || []);
  for (const [val, txt] of [['morning', '上午'], ['afternoon', '下午']]) {
    const lbl = document.createElement('label');
    lbl.className = 'check-option';
    const cb = document.createElement('input');
    cb.type = 'checkbox';
    cb.className = 'edit-time-part';
    cb.value = val;
    cb.checked = curParts.has(val);
    lbl.appendChild(cb);
    lbl.appendChild(document.createTextNode(txt));
    timePartsRow.appendChild(lbl);
  }
  timePartsWrap.appendChild(timePartsRow);
  formGrid.appendChild(timePartsWrap);

  const timeRangesInput = makeInput('text', (order.time_ranges || []).join(', '), '如 08:00-10:00, 14:00-16:00（可选）');
  timeRangesInput.id = 'edit-time-ranges';
  formGrid.appendChild(formField('自定义时段范围', false, timeRangesInput, false));

  const blacklistInput = makeInput('text', (order.blacklist || []).join(', '), '如 2027-01-10, 2027-01-15（可选）');
  blacklistInput.id = 'edit-blacklist';
  formGrid.appendChild(formField('排除日期（黑名单）', false, blacklistInput, false));

  const notesInput = makeInput('text', order.notes, '如 出行时间 2027.04.27，约周三--周五就行（可选）');
  notesInput.id = 'edit-notes';
  const notesField = formField('客户备注（原始需求）', false, notesInput, false);
  notesField.style.gridColumn = '1 / -1';
  formGrid.appendChild(notesField);

  editBox.appendChild(formGrid);

  const memberWrap = div('form-field');
  memberWrap.style.marginTop = '12px';
  const memberLabel = document.createElement('label');
  memberLabel.textContent = '成员英文姓名（选填，不填则跳过姓名核对）';
  memberWrap.appendChild(memberLabel);
  memberWrap.appendChild(div('note', '官网账号已绑定申请人信息，一般无需填写；仅在多人同组需要额外核对确认页姓名时填写。'));
  const memberContainer = div();
  memberContainer.id = 'edit-members';
  memberWrap.appendChild(memberContainer);
  const addMemberBtn = document.createElement('button');
  addMemberBtn.className = 'ghost small';
  addMemberBtn.textContent = '添加成员';
  addMemberBtn.onclick = () => addMemberRow(memberContainer, null);
  memberWrap.appendChild(addMemberBtn);
  editBox.appendChild(memberWrap);

  memberContainer.replaceChildren();
  for (const m of (order.members || [])) addMemberRow(memberContainer, m);

  const qaWrap = div('form-field');
  qaWrap.style.marginTop = '12px';
  const qaLabel = document.createElement('label');
  qaLabel.textContent = '安全问题答案';
  const qaStar = document.createElement('span');
  qaStar.className = 'req';
  qaStar.textContent = '*';
  qaLabel.appendChild(qaStar);
  qaWrap.appendChild(qaLabel);
  const qaContainer = div();
  qaContainer.id = 'edit-qa';
  qaWrap.appendChild(qaContainer);
  editBox.appendChild(qaWrap);
  for (const qa of order.security_questions || []) {
    const input = makeInput('text', qa.answer, '未填写（必填）');
    input.className = 'sec-answer';
    input.dataset.question = qa.question;
    qaContainer.appendChild(formField(qa.question, true, input, !qa.answer));
  }

  const saveRow = div('save-row');
  const saveBtn = document.createElement('button');
  saveBtn.className = 'detail-primary';
  saveBtn.textContent = '保存资料';
  saveBtn.onclick = () => saveProfile(order.order_id);
  saveRow.appendChild(saveBtn);
  const feedback = div('note', '保存后写回 config.json / secrets.env（0600）。');
  feedback.id = 'save-feedback';
  saveRow.appendChild(feedback);
  editBox.appendChild(saveRow);
  root.appendChild(editBox);
}
function openDetail(orderId) {
  selectedOrderId = orderId;
  renderRows();
  renderModal();
}
function closeDetail() {
  selectedOrderId = null;
  document.getElementById('modal').hidden = true;
  renderRows();
}
async function savePoolChoice(orderId, poolId) {
  const resp = await fetch('/api/action', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    cache: 'no-store',
    body: JSON.stringify({order_id: orderId, action: 'update_profile', profile: {proxy_pool_id: poolId}}),
  });
  const data = await resp.json();
  if (!data.ok) {
    alert(data.error || '切换代理失败');
    refresh();
    return;
  }
  orders = data.orders || [];
  renderSummary();
  renderRows();
  renderModal();
}
async function startOrder(orderId) {
  const saved = await saveProfile(orderId, {silent: true});
  if (!saved) return;
  const order = findOrder();
  const immediate = order ? isImmediateSelected(order) : false;
  const scavenge = order ? isScavengeSelected(order) : false;
  const autoClick = order ? isAutoClickSelected(order) : false;
  const resp = await fetch('/api/action', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    cache: 'no-store',
    body: JSON.stringify({order_id: orderId, action: 'start', immediate, scavenge, auto_click: autoClick}),
  });
  const data = await resp.json();
  if (!data.ok) {
    alert(data.error || '启动失败');
    return;
  }
  orders = data.orders || [];
  renderSummary();
  renderRows();
  updateModalControls(findOrder());
}
async function checkNowOrder(orderId) {
  const resp = await fetch('/api/action', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    cache: 'no-store',
    body: JSON.stringify({order_id: orderId, action: 'check_now'}),
  });
  const data = await resp.json();
  if (!data.ok) {
    alert(data.error || '发送查号指令失败');
    return;
  }
  orders = data.orders || [];
  renderSummary();
  renderRows();
  updateModalControls(findOrder());
}
async function stopOrder(orderId) {
  const resp = await fetch('/api/action', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    cache: 'no-store',
    body: JSON.stringify({order_id: orderId, action: 'stop'}),
  });
  const data = await resp.json();
  if (!data.ok) {
    alert(data.error || '停止失败');
    return;
  }
  orders = data.orders || [];
  renderSummary();
  renderRows();
  updateModalControls(findOrder());
}
async function saveProfile(orderId, opts) {
  const profile = {};
  profile.applicant_name = document.getElementById('edit-applicant-name').value.trim();
  profile.travel_date = document.getElementById('edit-travel-date').value.trim();
  profile.notes = document.getElementById('edit-notes').value.trim();
  profile.username = document.getElementById('edit-username').value.trim();
  profile.visa_type = document.getElementById('edit-visa-type').value.trim();
  profile.target_post = document.getElementById('edit-post').value;
  profile.profile_mode = document.getElementById('edit-profile-mode').value;
  profile.date_start = document.getElementById('edit-date-start').value.trim();
  profile.date_end = document.getElementById('edit-date-end').value.trim();
  profile.weekdays = Array.from(document.querySelectorAll('.edit-weekday:checked')).map(cb => Number(cb.value));
  profile.time_parts = Array.from(document.querySelectorAll('.edit-time-part:checked')).map(cb => cb.value);
  profile.time_ranges = document.getElementById('edit-time-ranges').value.trim();
  profile.blacklist = document.getElementById('edit-blacklist').value.trim();
  profile.members = Array.from(document.querySelectorAll('#edit-members .member-row')).map(row => ({
    surname_en: row.querySelector('.member-surname').value.trim(),
    given_name_en: row.querySelector('.member-given').value.trim(),
  }));
  const passwordInput = document.getElementById('edit-password');
  if (passwordInput.value.trim()) profile.password = passwordInput.value.trim();
  const answers = {};
  for (const input of document.querySelectorAll('#edit-qa .sec-answer')) {
    const val = input.value.trim();
    if (val) answers[input.dataset.question] = val;
  }
  if (Object.keys(answers).length) profile.security_answers = answers;
  const resp = await fetch('/api/action', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    cache: 'no-store',
    body: JSON.stringify({order_id: orderId, action: 'update_profile', profile}),
  });
  const data = await resp.json();
  if (!data.ok) {
    const fb = document.getElementById('save-feedback');
    if (fb) { fb.className = 'save-err'; fb.textContent = data.error || '保存失败'; }
    if (opts && opts.silent) alert(data.error || '保存失败');
    return false;
  }
  orders = data.orders || [];
  renderSummary();
  renderRows();
  renderModal();
  const fb = document.getElementById('save-feedback');
  if (fb && !(opts && opts.silent)) { fb.className = 'save-ok'; fb.textContent = '已保存'; }
  return true;
}
async function refresh() {
  const resp = await fetch('/api/orders', {cache: 'no-store'});
  const data = await resp.json();
  orders = data.orders || [];
  renderSummary();
  renderRows();
  if (selectedOrderId) updateModalControls(findOrder());
}
refresh();
setInterval(refresh, 1000);
</script>
</body>
</html>

"""


class AdminHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    store: RealAdminStore

    def log_message(self, format, *args):
        return

    def _send_bytes(self, code: int, body: bytes, content_type: str, *, head: bool = False) -> None:
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        if not head and body:
            self.wfile.write(body)

    def _send_json(self, code: int, payload: dict[str, Any], *, head: bool = False) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._send_bytes(code, body, "application/json; charset=utf-8", head=head)

    def _proxy_detail_payload(self, pool_id: str) -> dict[str, Any]:
        pool_entry = self.store.proxy_pool.get(pool_id)
        if pool_entry is None:
            return {"ok": False, "error": f"代理池不存在条目: {pool_id}"}
        provider = str(pool_entry.get("provider") or "").strip().lower()
        endpoints = pool_entry.get("endpoints")
        endpoints = endpoints if isinstance(endpoints, list) else []
        configured_count = 0
        for ep in endpoints:
            if not isinstance(ep, dict):
                continue
            ep_server = str(ep.get("server") or "").strip()
            ep_user = str(ep.get("user") or "").strip()
            ep_pass = str(ep.get("pass") or "").strip()
            if ep_user and ep_pass and (ep_server or provider != "kdl"):
                configured_count += 1
        configured = configured_count > 0
        # 聚合接入信息：用户名/密码/模式去重；同域名网关显示端口范围
        users = sorted({str(ep.get("user") or "").strip() for ep in endpoints
                        if isinstance(ep, dict) and str(ep.get("user") or "").strip()})
        passes = sorted({str(ep.get("pass") or "").strip() for ep in endpoints
                         if isinstance(ep, dict) and str(ep.get("pass") or "").strip()})
        modes = sorted({str(ep.get("pass_mode") or "base").strip().lower() for ep in endpoints
                        if isinstance(ep, dict)})
        servers = [str(ep.get("server") or "").strip() for ep in endpoints
                   if isinstance(ep, dict) and str(ep.get("server") or "").strip()]
        gateway_text = ""
        if servers:
            by_host: dict[str, list[int]] = {}
            for server in servers:
                host, _, port_text = server.rpartition(":")
                if host and port_text.isdigit():
                    by_host.setdefault(host, []).append(int(port_text))
                else:
                    by_host.setdefault(server, [])
            parts = []
            for host, ports in by_host.items():
                if ports:
                    ports.sort()
                    if len(ports) == 1:
                        parts.append(f"{host}:{ports[0]}")
                    else:
                        parts.append(f"{host}:{ports[0]}~{ports[-1]}")
                else:
                    parts.append(host)
            gateway_text = "、".join(parts)
        mode_text = "、".join(modes) if modes else "base"
        if "base" in modes and "assembled" in modes:
            mode_note = "base 出口自动拼粘性后缀，assembled 出口原样透传"
        elif "base" in modes:
            mode_note = "程序自动拼粘性会话后缀"
        else:
            mode_note = "原样透传，不拼后缀"
        account = str(pool_entry.get("account") or "").strip()
        account_pass = str(pool_entry.get("account_pass") or "").strip()
        return {
            "ok": True,
            "proxy": {
                "id": pool_id,
                "label": str(pool_entry.get("label") or pool_id),
                "provider": PROVIDER_LABELS.get(provider, provider or "未知"),
                "country": str(pool_entry.get("country") or "us"),
                "account": (account + (" / " + account_pass if account_pass else "")) if account else "",
                "dashboard_url": str(pool_entry.get("dashboard_url") or "").strip(),
                "users": users,
                "passes": passes,
                "pass_mode": mode_text,
                "pass_mode_note": mode_note,
                "gateway": gateway_text,
                "endpoint_count": len(endpoints),
                "configured_count": configured_count,
                "configured": configured,
                "note": str(pool_entry.get("note") or ""),
            },
        }

    def _read_json(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length") or "0")
        if length <= 0:
            return {}
        raw = self.rfile.read(length)
        try:
            data = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return {}
        return data if isinstance(data, dict) else {}

    def _orders_payload(self) -> dict[str, Any]:
        return {
            "orders": self.store.snapshot(),
            "server_time": _now_iso(),
            "load_error": self.store.load_error,
        }

    def do_GET(self) -> None:
        path = (self.path or "/").split("?", 1)[0]
        if path == "/":
            self._send_bytes(200, ADMIN_HTML.encode("utf-8"), "text/html; charset=utf-8")
            return
        if path == "/api/proxy":
            query = (self.path or "").split("?", 1)
            pool_id = ""
            if len(query) > 1:
                for part in query[1].split("&"):
                    key, _, value = part.partition("=")
                    if key == "pool_id":
                        pool_id = value
                        break
            payload = self._proxy_detail_payload(pool_id)
            self._send_json(200 if payload.get("ok") else 404, payload)
            return
        if path == "/api/orders":
            self._send_json(200, self._orders_payload())
            return
        self._send_json(404, {"ok": False, "error": "not found"})

    def do_HEAD(self) -> None:
        path = (self.path or "/").split("?", 1)[0]
        if path == "/":
            self._send_bytes(200, ADMIN_HTML.encode("utf-8"), "text/html; charset=utf-8", head=True)
            return
        if path == "/api/orders":
            self._send_json(200, self._orders_payload(), head=True)
            return
        self._send_json(404, {"ok": False, "error": "not found"}, head=True)

    def do_POST(self) -> None:
        path = (self.path or "").split("?", 1)[0]
        if path != "/api/action":
            self._send_json(404, {"ok": False, "error": "not found"})
            return
        payload = self._read_json()
        action = str(payload.get("action") or "")
        if action == "reload":
            self.store.reload()
            self._send_json(200, {"ok": True, "orders": self.store.snapshot()})
            return
        order_id = str(payload.get("order_id") or "")
        if not order_id:
            self._send_json(400, {"ok": False, "error": "缺少 order_id"})
            return
        if action in {"update_profile", "update"}:
            ok, error, code = self.store.update_profile(order_id, payload.get("profile"))
            if not ok:
                self._send_json(code, {"ok": False, "error": error})
                return
            self._send_json(200, {"ok": True, "orders": self.store.snapshot()})
            return
        if action == "start":
            ok, error, code = self.store.start_worker(
                order_id,
                immediate=bool(payload.get("immediate")),
                scavenge=payload.get("scavenge"),
                auto_click=payload.get("auto_click"),
            )
            if not ok:
                self._send_json(code, {"ok": False, "error": error})
                return
            self._send_json(200, {"ok": True, "orders": self.store.snapshot()})
            return
        if action == "check_now":
            ok, error, code = self.store.check_now_worker(order_id)
            if not ok:
                self._send_json(code, {"ok": False, "error": error})
                return
            self._send_json(200, {"ok": True, "orders": self.store.snapshot()})
            return
        if action == "stop":
            ok, error, code = self.store.stop_worker(order_id)
            if not ok:
                self._send_json(code, {"ok": False, "error": error})
                return
            self._send_json(200, {"ok": True, "orders": self.store.snapshot()})
            return
        self._send_json(400, {"ok": False, "error": "未知 action"})

    def __getattr__(self, name: str):
        if name.startswith("do_"):
            def _method_not_allowed(*args, **kwargs):
                self.send_response(405)
                self.send_header("Allow", "GET, HEAD, POST")
                self.send_header("Content-Length", "0")
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.end_headers()
            return _method_not_allowed
        raise AttributeError(name)


def create_server(port: int = DEFAULT_PORT, host: str = "127.0.0.1",
                  instances_path: str | Path | None = None):
    if host != "127.0.0.1":
        raise ValueError("管理台仅允许绑定 127.0.0.1")
    store = RealAdminStore(instances_path)
    handler_cls = type("_AdminHandler", (AdminHandler,), {"store": store})
    server = ThreadingHTTPServer((host, port), handler_cls)
    server.usvisa_store = store
    return server


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    port = DEFAULT_PORT
    instances_path: str | None = None
    if "--port" in argv:
        try:
            port = int(argv[argv.index("--port") + 1])
        except (IndexError, ValueError):
            print("参数错误: --port 必须为整数", file=sys.stderr)
            return 1
    if "--instances" in argv:
        try:
            instances_path = argv[argv.index("--instances") + 1]
        except IndexError:
            print("参数错误: --instances 缺少路径", file=sys.stderr)
            return 1
    if port < 0 or port > 65535:
        print("参数错误: --port 超出范围", file=sys.stderr)
        return 1
    try:
        server = create_server(port=port, instances_path=instances_path)
    except OSError as exc:
        if getattr(exc, "errno", None) == errno.EADDRINUSE:
            print(f"端口 {port} 已被占用，请关闭占用进程或换端口：--port {port + 1}", file=sys.stderr)
            return 1
        print(f"管理台启动失败: {exc}", file=sys.stderr)
        return 1
    actual_port = server.server_address[1]
    server_thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
    server_thread.start()
    print(f"美签守候 V4 管理台: 127.0.0.1:{actual_port}", flush=True)
    try:
        while True:
            server_thread.join(1.0)
            if not server_thread.is_alive():
                break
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


if __name__ == "__main__":
    raise SystemExit(main())
