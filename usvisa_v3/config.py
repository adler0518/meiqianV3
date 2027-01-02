"""配置与凭据解析、探针门槛与 14 项校验。"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path

from .paths import Layout, validate_private_mode
from .probes import ProbeError, account_fingerprint, load_probe, probe_passed
from .proxy import ProxyConfig, ProxyError, build_proxy, load_env
from .redact import Redactor
from .releases import CHINA, POSTS, WINDOW_RE, candidate_hits_night, next_release, releases_of

DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
HHMM_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
RANGE_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d-([01]\d|2[0-3]):[0-5]\d$")
START_SUBMIT_VERIFY_SECONDS = 60
START_SAFETY_MARGIN_SECONDS = 120


class ConfigError(ValueError):
    pass


@dataclass(frozen=True)
class Pacing:
    ready_lead_minutes: int = 15
    warmup_minutes: int = 5
    release_window_seconds: int = 30
    poll_interval_seconds: int = 300
    poll_jitter_seconds: int = 30
    only_in_release_window: bool = False
    night_rest: dict = field(default_factory=lambda: {"enabled": True, "start": "23:00", "end": "07:00"})
    jitter: bool = True
    manual_start: bool = False
    start_mode: str = "immediate"
    start_before_release_minutes: int | None = None
    post_release_grace_minutes: int = 5


@dataclass(frozen=True)
class RuntimeSettings:
    evidence_retention_days: int = 30
    # 重复提醒间隔：30s 一次过于打扰（每轮还带系统通知），默认降频为 5 分钟
    alert_repeat_seconds: int = 300
    alert_max_repeats: int = 20
    window_on_exit: str = "close"
    # CF 挑战自动点击（插拔式）：默认关闭；关闭时自动点击模块不得被实例化
    auto_challenge_click: bool = False


@dataclass(repr=False)
class Config:
    instance_id: str
    workdir: Path
    username: str
    account_fp: str
    security_answers: dict[str, str] = field(repr=False)
    password: str = field(repr=False)
    proxy: ProxyConfig = field(repr=False)
    profile_mode: str = "persistent"
    posts: tuple[str, ...] = ("上海",)
    date_start: str = ""
    date_end: str = ""
    weekdays: tuple[int, ...] = ()
    blacklist: frozenset[str] = frozenset()
    applicant_name: str = ""
    travel_date: str = ""
    notes: str = ""
    members: tuple[dict, ...] = ()
    names: tuple[str, ...] = ()
    parts: tuple[str, ...] = ()
    ranges: tuple[tuple[str, str], ...] = ()
    release_overrides: dict = field(default_factory=dict)
    reschedule: dict = field(default_factory=dict)
    reschedule_enabled: bool = False
    reschedule_remaining: int | None = None
    reschedule_min_advance_days: int | None = None
    reschedule_max_date: str | None = None
    pacing: Pacing = field(default_factory=Pacing)
    runtime: RuntimeSettings = field(default_factory=RuntimeSettings)
    probes: dict = field(default_factory=dict)
    p4_templates: dict = field(default_factory=dict)
    probe_warnings: tuple[str, ...] = ()
    day_only_allowed: bool = True
    raw: dict = field(default_factory=dict, repr=False)

    def __repr__(self) -> str:
        return f"Config(instance_id={self.instance_id!r}, posts={self.posts!r}, members={len(self.members)})"

    __str__ = __repr__

    @property
    def route_calibration(self) -> dict:
        value = self.p4_templates.get("route_calibration") if isinstance(self.p4_templates, dict) else None
        return value if isinstance(value, dict) else {}

    @property
    def no_appointment_positive(self) -> list:
        value = self.p4_templates.get("no_appointment_positive") if isinstance(self.p4_templates, dict) else None
        return value if isinstance(value, list) else []

    @property
    def appointment_markers(self) -> list:
        value = self.p4_templates.get("appointment_markers") if isinstance(self.p4_templates, dict) else None
        return value if isinstance(value, list) else []

    @property
    def unknown_containers(self) -> list:
        value = self.p4_templates.get("unknown_containers") if isinstance(self.p4_templates, dict) else None
        return value if isinstance(value, list) else []

    @property
    def generic_calendar_route(self) -> str | None:
        value = self.route_calibration.get("generic_calendar_route")
        return value if value in {"interview", "waiver"} else None

    @property
    def generic_confirmation_route(self) -> str | None:
        value = self.route_calibration.get("generic_confirmation_route")
        return value if value in {"interview", "waiver"} else None

    @property
    def manual_start(self) -> bool:
        return self.pacing.manual_start


def _require_int(value, label, minimum=None, maximum=None) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ConfigError(f"{label} 必须为整数")
    if minimum is not None and value < minimum:
        raise ConfigError(f"{label} 不能小于 {minimum}")
    if maximum is not None and value > maximum:
        raise ConfigError(f"{label} 不能大于 {maximum}")
    return value


def _check_date(value, label, allow_empty=True) -> str:
    if value in (None, ""):
        if allow_empty:
            return ""
        raise ConfigError(f"{label} 不能为空")
    if not isinstance(value, str) or not DATE_RE.fullmatch(value):
        raise ConfigError(f"{label} 需为 YYYY-MM-DD")
    try:
        parsed = date.fromisoformat(value)
    except ValueError as exc:
        raise ConfigError(f"{label} 不是合法日期") from exc
    if parsed.isoformat() != value:
        raise ConfigError(f"{label} 不是合法日期")
    return value


def normalize_member_name(member: dict) -> str:
    surname = " ".join(str(member.get("surname_en", "")).split()).upper()
    given = " ".join(str(member.get("given_name_en", "")).split()).upper()
    return f"{surname} {given}".strip()


def _validate_night(posts, overrides, pacing: Pacing) -> None:
    night = pacing.night_rest
    if not night.get("enabled", True):
        return
    now = datetime.now(CHINA)
    horizon = now + timedelta(days=8)
    for post in posts:
        for rel in releases_of(post, now, 40, overrides, pacing.release_window_seconds):
            if rel.at > horizon:
                break
            if rel.at < now:
                continue
            if candidate_hits_night(rel, pacing.warmup_minutes, night):
                raise ConfigError(
                    f"夜间休息与放号预热区间冲突: {post} {rel.at.isoformat()}；"
                    "请关闭夜间休息或调整放号时间/覆盖")


def load_config(config_path, secrets_path, workdir, instance_id: str = "default",
                redactor: Redactor | None = None,
                proxy_pool: dict[str, dict] | None = None,
                endpoint_selector=None) -> Config:
    layout = Layout(Path(workdir), instance_id)
    redactor = redactor or Redactor()
    try:
        validate_private_mode(Path(config_path), "config.json")
    except (OSError, ValueError) as exc:
        raise ConfigError(str(exc)) from exc
    try:
        raw = json.loads(Path(config_path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ConfigError("config.json 不可读或 JSON 非法") from exc
    if not isinstance(raw, dict):
        raise ConfigError("config.json 顶层必须为对象")
    try:
        env = load_env(Path(secrets_path))
    except (ProxyError, OSError, ValueError) as exc:
        raise ConfigError(str(exc)) from exc

    account = raw.get("account")
    if not isinstance(account, dict):
        raise ConfigError("account 配置非法")
    username = account.get("username")
    if not isinstance(username, str) or not username.strip():
        raise ConfigError("account.username 不能为空")
    answers = account.get("security_answers")
    if not isinstance(answers, dict) or not answers:
        raise ConfigError("account.security_answers 需为非空对象")
    clean_answers = {}
    for q, a in answers.items():
        if not isinstance(q, str) or not q.strip() or not isinstance(a, str) or not a.strip():
            raise ConfigError("安全答案键值必须为非空字符串")
        clean_answers[q] = a
    password = env.get("USVISA_PASSWORD", "")
    if not password:
        raise ConfigError("USVISA_PASSWORD 不能为空")
    redactor.add(password)
    for answer in clean_answers.values():
        redactor.add(answer)

    try:
        proxy = build_proxy(raw.get("proxy") or {}, env, redactor, proxy_pool,
                            endpoint_selector)
    except ProxyError as exc:
        raise ConfigError(str(exc)) from exc

    account_fp = account_fingerprint(username)
    probes: dict[int, dict] = {}
    try:
        for number in (1, 2, 3, 4):
            probes[number] = load_probe(layout, number, account_fp)
    except ProbeError as exc:
        raise ConfigError(str(exc)) from exc

    profile_mode = raw.get("profile_mode")
    if profile_mode is None:
        p1 = probes.get(1)
        recommended = (p1 or {}).get("observations", {}).get("recommended_profile_mode") if probe_passed(p1) else None
        if recommended not in {"persistent", "fresh"}:
            raise ConfigError("P-1 未完成，请显式配置 profile_mode")
        profile_mode = recommended
    if profile_mode not in {"persistent", "fresh"}:
        raise ConfigError("profile_mode 仅支持 persistent 或 fresh")

    posts = raw.get("posts")
    if not isinstance(posts, list) or not (1 <= len(posts) <= 2) or len(set(posts)) != len(posts):
        raise ConfigError("posts 需为 1~2 个互不重复的领馆")
    if any(not isinstance(p, str) or p not in POSTS for p in posts):
        raise ConfigError("posts 仅允许上海/北京/广州/沈阳/武汉")
    posts = tuple(posts)
    if len(posts) == 2:
        p3 = probes.get(3)
        if not probe_passed(p3):
            raise ConfigError("双领馆需要 P-3 探针通过")
        obs = p3.get("observations") or {}
        if (obs.get("modifies_application") is not False or obs.get("group_preserved") is not True
                or obs.get("recoverable") is not True or obs.get("post_switch_mechanism") != "full_reload"):
            raise ConfigError("P-3 未证明双领馆安全切换为整页新文档重载，必须放弃双领馆或补做探针")

    members_raw = raw.get("members")
    if members_raw is None:
        members_raw = []
    if not isinstance(members_raw, list):
        raise ConfigError("members 需为列表")
    members = []
    names = []
    for member in members_raw:
        if not isinstance(member, dict):
            raise ConfigError("members 条目格式非法")
        surname = member.get("surname_en")
        given = member.get("given_name_en")
        if surname is None:
            surname = ""
        if given is None:
            given = ""
        if not isinstance(surname, str) or not isinstance(given, str):
            raise ConfigError("members 的 surname_en/given_name_en 必须为字符串")
        s_clean, g_clean = surname.strip(), given.strip()
        if not s_clean and not g_clean:
            continue
        if not s_clean or not g_clean:
            raise ConfigError("members 的 surname_en/given_name_en 需同时填写")
        clean = {"surname_en": s_clean, "given_name_en": g_clean}
        members.append(clean)
        names.append(normalize_member_name(clean))
    if len(set(names)) != len(names):
        raise ConfigError("members 姓名重复")

    applicant_name_raw = raw.get("applicant_name")
    if applicant_name_raw is None:
        applicant_name = ""
    elif isinstance(applicant_name_raw, str):
        applicant_name = applicant_name_raw.strip()
    else:
        raise ConfigError("applicant_name 必须为字符串")
    travel_date = _check_date(raw.get("travel_date"), "travel_date")
    notes_raw = raw.get("notes")
    if notes_raw is None:
        notes = ""
    elif isinstance(notes_raw, str):
        notes = notes_raw.strip()
    else:
        raise ConfigError("notes 必须为字符串")

    date_range = raw.get("date_range") or {}
    if not isinstance(date_range, dict):
        raise ConfigError("date_range 格式非法")
    date_start = _check_date(date_range.get("start"), "date_range.start")
    date_end = _check_date(date_range.get("end"), "date_range.end")
    if not date_end and travel_date:
        date_end = (date.fromisoformat(travel_date) - timedelta(days=1)).isoformat()
    if date_start and date_end and date_start > date_end:
        raise ConfigError("date_range.start 不能晚于 date_range.end")
    weekdays_raw = raw.get("weekdays") or []
    if not isinstance(weekdays_raw, list):
        raise ConfigError("weekdays 需为列表")
    weekdays_set: set[int] = set()
    for wd in weekdays_raw:
        if isinstance(wd, bool) or not isinstance(wd, int) or not (1 <= wd <= 7):
            raise ConfigError("weekdays 仅允许 1~7 的整数（1=周一 ... 7=周日）")
        weekdays_set.add(wd)
    weekdays = tuple(sorted(weekdays_set))
    blacklist_raw = raw.get("blacklist") or []
    if not isinstance(blacklist_raw, list):
        raise ConfigError("blacklist 需为列表")
    blacklist = frozenset(_check_date(v, "blacklist", allow_empty=False) for v in blacklist_raw)

    time_prefs = raw.get("time_prefs") or {}
    if not isinstance(time_prefs, dict):
        raise ConfigError("time_prefs 格式非法")
    parts = time_prefs.get("parts") or []
    if not isinstance(parts, list) or any(p not in {"morning", "afternoon"} for p in parts):
        raise ConfigError("time_prefs.parts 仅允许 morning/afternoon")
    ranges_raw = time_prefs.get("ranges") or []
    if not isinstance(ranges_raw, list):
        raise ConfigError("time_prefs.ranges 需为列表")
    ranges = []
    for item in ranges_raw:
        if not isinstance(item, str) or not RANGE_RE.fullmatch(item):
            raise ConfigError("time_prefs.ranges 需为 HH:MM-HH:MM")
        lo, hi = item.split("-")
        if lo > hi:
            raise ConfigError("time_prefs.ranges 起点不能晚于终点")
        ranges.append((lo, hi))

    overrides_raw = raw.get("release_overrides") or {}
    if not isinstance(overrides_raw, dict):
        raise ConfigError("release_overrides 格式非法")
    overrides = {}
    for post, value in overrides_raw.items():
        if post not in POSTS:
            raise ConfigError("release_overrides 城市不合法")
        if isinstance(value, str):
            from .releases import windows
            try:
                overrides[post] = windows(value)
            except ValueError as exc:
                raise ConfigError(f"release_overrides.{post} 格式错误") from exc
        elif isinstance(value, list):
            from .releases import windows
            if not value or not all(isinstance(x, str) and x.strip() for x in value):
                raise ConfigError(f"release_overrides.{post} 格式错误")
            try:
                overrides[post] = windows(",".join(value))
            except ValueError as exc:
                raise ConfigError(f"release_overrides.{post} 格式错误") from exc
        else:
            raise ConfigError(f"release_overrides.{post} 格式错误")

    pacing_raw = raw.get("pacing") or {}
    if not isinstance(pacing_raw, dict):
        raise ConfigError("pacing 格式非法")
    ready_lead = _require_int(pacing_raw.get("ready_lead_minutes", 15), "ready_lead_minutes", 1)
    warmup = _require_int(pacing_raw.get("warmup_minutes", 5), "warmup_minutes", 1)
    if not (ready_lead > warmup > 0):
        raise ConfigError("pacing 需满足 ready_lead_minutes > warmup_minutes > 0")
    window_s = _require_int(pacing_raw.get("release_window_seconds", 30), "release_window_seconds", 1)
    grace_m = _require_int(pacing_raw.get("post_release_grace_minutes", 5), "post_release_grace_minutes", 1)
    poll_s = _require_int(pacing_raw.get("poll_interval_seconds", 300), "poll_interval_seconds", 30)
    if poll_s > (ready_lead - warmup) * 60:
        raise ConfigError("poll_interval_seconds 不能超过 (ready_lead_minutes - warmup_minutes) * 60")
    jitter_s = _require_int(pacing_raw.get("poll_jitter_seconds", 30), "poll_jitter_seconds", 0)
    night_raw = pacing_raw.get("night_rest") or {}
    if not isinstance(night_raw, dict):
        raise ConfigError("night_rest 格式非法")
    night = {
        "enabled": night_raw.get("enabled", True),
        "start": night_raw.get("start", "23:00"),
        "end": night_raw.get("end", "07:00"),
    }
    if not isinstance(night["enabled"], bool):
        raise ConfigError("night_rest.enabled 需为布尔")
    if not isinstance(night["start"], str) or not HHMM_RE.fullmatch(night["start"]) or not isinstance(night["end"], str) or not HHMM_RE.fullmatch(night["end"]):
        raise ConfigError("night_rest 时间需为 HH:MM")
    if night["start"] == night["end"]:
        raise ConfigError("night_rest.start 与 end 不能相同")
    start_mode = pacing_raw.get("start_mode", "immediate")
    if not isinstance(start_mode, str) or start_mode not in {"immediate", "before_release"}:
        raise ConfigError("pacing.start_mode 仅支持 immediate 或 before_release")
    start_before = pacing_raw.get("start_before_release_minutes")
    if start_mode == "immediate":
        if start_before is not None:
            raise ConfigError("start_mode=immediate 时不得设置 start_before_release_minutes")
    else:
        if isinstance(start_before, bool) or not isinstance(start_before, int) or start_before < 0:
            raise ConfigError("before_release 需要整数 start_before_release_minutes")
        if start_before < warmup + 1:
            raise ConfigError(f"start_before_release_minutes 至少为 warmup+1（建议 {ready_lead}）")
        budget_need = (start_before * 60 + window_s + START_SUBMIT_VERIFY_SECONDS + START_SAFETY_MARGIN_SECONDS)
        budget_have = min(proxy.max_session_seconds(), proxy.hard_cap_seconds())
        if budget_need > budget_have:
            raise ConfigError("启动调度预算不足：请减小 start_before_release_minutes 或增大 max_session_minutes/lifetime_minutes")
    pacing = Pacing(
        ready_lead_minutes=ready_lead, warmup_minutes=warmup, release_window_seconds=window_s,
        poll_interval_seconds=poll_s, poll_jitter_seconds=jitter_s,
        only_in_release_window=bool(pacing_raw.get("only_in_release_window", False)),
        night_rest=night, jitter=bool(pacing_raw.get("jitter", True)),
        manual_start=bool(pacing_raw.get("manual_start", False)),
        start_mode=start_mode, start_before_release_minutes=start_before,
        post_release_grace_minutes=grace_m,
    )
    _validate_night(posts, overrides, pacing)

    resched_raw = raw.get("reschedule") or {}
    if not isinstance(resched_raw, dict):
        raise ConfigError("reschedule 格式非法")
    reschedule_enabled = bool(resched_raw.get("enabled", False))
    resched = {"enabled": reschedule_enabled}
    reschedule_remaining = None
    min_advance = None
    max_date = None
    if reschedule_enabled:
        p2 = probes.get(2)
        adapter = ((p2 or {}).get("observations") or {}).get("adapter") if probe_passed(p2) else None
        required = ("entry", "confirmation_detection", "old_reference_check", "supports_post_switch")
        if (not probe_passed(p2) or not isinstance(adapter, dict)
                or any(key not in adapter for key in required)
                or not isinstance(adapter.get("supports_post_switch"), bool)):
            raise ConfigError("P-2 归档缺少适配器观察字段，禁止启用改签")
        if len(posts) == 2 and adapter.get("supports_post_switch") is not True:
            raise ConfigError("P-2 探针显示改签流程不支持跨领馆切换")
        current = resched_raw.get("current_appointment")
        if not isinstance(current, dict):
            raise ConfigError("改签启用时 current_appointment 必填")
        cpost = current.get("post")
        if cpost not in POSTS:
            raise ConfigError("current_appointment.post 不合法")
        cdate = _check_date(current.get("date"), "current_appointment.date", allow_empty=False)
        ctime = current.get("time_slot")
        if not isinstance(ctime, str) or not HHMM_RE.fullmatch(ctime):
            raise ConfigError("current_appointment.time_slot 非法")
        cref = current.get("reference")
        if not isinstance(cref, str) or not cref.strip():
            raise ConfigError("current_appointment.reference 不能为空")
        cmembers = current.get("members")
        if cmembers is None:
            cmembers = members
        else:
            if not isinstance(cmembers, list) or len(cmembers) != len(members):
                raise ConfigError("current_appointment.members 与全局 members 不一致")
            cm_names = []
            for m in cmembers:
                if not isinstance(m, dict):
                    raise ConfigError("current_appointment.members 格式非法")
                if not str(m.get("surname_en", "")).strip() or not str(m.get("given_name_en", "")).strip():
                    raise ConfigError("current_appointment.members 姓名为空")
                cm_names.append(normalize_member_name(m))
            if sorted(cm_names) != sorted(names):
                raise ConfigError("current_appointment.members 与全局 members 不一致")
            cmembers = [{"surname_en": m["surname_en"].strip(), "given_name_en": m["given_name_en"].strip()} for m in cmembers]
        min_advance = resched_raw.get("min_advance_days")
        if isinstance(min_advance, bool) or not isinstance(min_advance, int) or min_advance < 0:
            raise ConfigError("改签启用时必须确认 min_advance_days 为非负整数")
        remaining = resched_raw.get("reschedules_remaining")
        if isinstance(remaining, bool) or not isinstance(remaining, int):
            raise ConfigError("reschedules_remaining 需为整数")
        if remaining < 1:
            raise ConfigError("剩余改签次数为 0")
        reschedule_remaining = remaining
        max_date = (date.fromisoformat(cdate) - timedelta(days=min_advance)).isoformat()
        resched.update({
            "current_appointment": {
                "post": cpost, "date": cdate, "time_slot": ctime, "reference": cref.strip(),
                "members": [{"surname_en": m["surname_en"], "given_name_en": m["given_name_en"]} for m in cmembers],
            },
            "min_advance_days": min_advance,
            "reschedules_remaining": remaining,
        })

    runtime_raw = raw.get("runtime") or {}
    if not isinstance(runtime_raw, dict):
        raise ConfigError("runtime 格式非法")
    auto_click_raw = runtime_raw.get("auto_challenge_click", False)
    if not isinstance(auto_click_raw, bool):
        raise ConfigError("runtime.auto_challenge_click 仅支持 true 或 false")
    runtime = RuntimeSettings(
        evidence_retention_days=_require_int(runtime_raw.get("evidence_retention_days", 30), "evidence_retention_days", 0),
        alert_repeat_seconds=_require_int(runtime_raw.get("alert_repeat_seconds", 300), "alert_repeat_seconds", 5),
        alert_max_repeats=_require_int(runtime_raw.get("alert_max_repeats", 20), "alert_max_repeats", 1),
        window_on_exit=runtime_raw.get("window_on_exit", "close"),
        auto_challenge_click=auto_click_raw,
    )
    if runtime.window_on_exit not in {"close", "keep"}:
        raise ConfigError("window_on_exit 仅支持 close 或 keep")

    p4 = probes.get(4)
    templates = {}
    if probe_passed(p4):
        obs = p4.get("observations") or {}
        if isinstance(obs.get("portal_templates"), dict):
            templates = dict(obs["portal_templates"])
    raw_templates = raw.get("portal_templates")
    if isinstance(raw_templates, dict):
        for k, v in raw_templates.items():
            if k not in templates:
                templates[k] = v
    warnings = build_probe_warnings(probes, templates)

    return Config(
        instance_id=instance_id, workdir=Path(workdir), username=username,
        account_fp=account_fp, security_answers=clean_answers, password=password,
        proxy=proxy, profile_mode=profile_mode, posts=posts,
        date_start=date_start, date_end=date_end, weekdays=weekdays,
        blacklist=blacklist, applicant_name=applicant_name,
        travel_date=travel_date, notes=notes,
        members=tuple(members), names=tuple(names), parts=tuple(parts),
        ranges=tuple(ranges), release_overrides=overrides, reschedule=resched,
        reschedule_enabled=reschedule_enabled, reschedule_remaining=reschedule_remaining,
        reschedule_min_advance_days=min_advance, reschedule_max_date=max_date,
        pacing=pacing, runtime=runtime, probes=probes, p4_templates=templates,
        probe_warnings=tuple(warnings), raw=raw,
    )


def _is_valid_marker_item(item) -> bool:
    if isinstance(item, str):
        return bool(item.strip())
    if isinstance(item, dict):
        sel = item.get("selector")
        txt = item.get("text")
        return bool((isinstance(sel, str) and sel.strip()) or (isinstance(txt, str) and txt.strip()))
    return False


def build_probe_warnings(probes: dict, templates: dict) -> list[str]:
    warnings: list[str] = []
    p4 = probes.get(4)
    if not probe_passed(p4):
        warnings.append("P-4 未完成：登录门槛按内置特征识别")
    templates = templates if isinstance(templates, dict) else {}
    positive = templates.get("no_appointment_positive")
    valid_positive = [item for item in positive if _is_valid_marker_item(item)] if isinstance(positive, list) else []
    if not valid_positive:
        warnings.append("缺 portal_templates.no_appointment_positive：恢复核对将暂停 existing_status_unclear")
    elif len(valid_positive) < len(positive):
        warnings.append("portal_templates.no_appointment_positive 含空条目（缺少 selector 或 text），将被忽略")
    rc = templates.get("route_calibration")
    generic = rc.get("generic_calendar_route") if isinstance(rc, dict) else None
    if generic not in {"interview", "waiver"}:
        warnings.append("缺 route_calibration.generic_calendar_route：generic 日历路线将暂停 route_unverified")
    if not isinstance(templates.get("appointment_markers"), list) or not isinstance(templates.get("unknown_containers"), list):
        warnings.append("portal_templates 未完整校准：未知模板按 indeterminate 处理")
    return warnings
