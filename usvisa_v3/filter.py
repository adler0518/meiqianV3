"""日历筛选规则、筛选状态机与可用时段判定。"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import date, datetime, time

from .releases import CHINA

POSTS_EN = {"上海": "SHANGHAI", "北京": "BEIJING", "广州": "GUANGZHOU", "沈阳": "SHENYANG", "武汉": "WUHAN"}
POST_ALIASES = tuple({"post": zh, "post_en": en} for zh, en in POSTS_EN.items())
RELEASE_INVALID_KINDS = {
    "access", "loading", "route_unverified", "route_mismatch", "wrong_group",
    "post_missing", "payment_gate",
}


@dataclass
class Rule:
    post: str
    post_en: str = ""
    posts: tuple[str, ...] = ()
    names: tuple[str, ...] = ()
    start: str = ""
    end: str = ""
    weekdays: tuple[int, ...] = ()
    blacklist: frozenset[str] = frozenset()
    parts: tuple[str, ...] = ()
    ranges: tuple[tuple[str, str], ...] = ()
    route: str = "auto"
    route_verified: bool = False
    generic_confirmation_route: str | None = None
    reschedule_max_date: str | None = None
    highlight: dict | None = None
    post_aliases: tuple[dict, ...] = POST_ALIASES
    portal_templates: dict = field(default_factory=dict)

    def __post_init__(self):
        if not self.post_en:
            self.post_en = POSTS_EN.get(self.post, self.post.upper())
        if isinstance(self.parts, list):
            self.parts = tuple(self.parts)
        if isinstance(self.ranges, list):
            self.ranges = tuple(tuple(item) for item in self.ranges)
        if isinstance(self.blacklist, (list, set)):
            self.blacklist = frozenset(self.blacklist)
        if isinstance(self.weekdays, (list, set)):
            self.weekdays = tuple(sorted(int(wd) for wd in self.weekdays))
        if isinstance(self.posts, list):
            self.posts = tuple(self.posts)
        if isinstance(self.names, list):
            self.names = tuple(self.names)
        if isinstance(self.post_aliases, list):
            self.post_aliases = tuple(self.post_aliases)
        if not isinstance(self.portal_templates, dict):
            self.portal_templates = {}

    def calendar_payload(self) -> dict:
        # 生产 payload 不携带任何测试来源字段
        return {
            "post": self.post, "post_en": self.post_en, "posts": list(self.posts),
            "names": list(self.names), "route": self.route,
            "route_verified": bool(self.route_verified), "highlight": self.highlight,
            "post_aliases": [dict(item) for item in self.post_aliases],
        }

    def with_highlight(self, highlight: dict | None) -> "Rule":
        self.highlight = highlight
        return self


def fingerprint(rule: "Rule") -> str:
    payload = {
        "post": rule.post, "post_en": rule.post_en, "posts": list(rule.posts),
        "names": list(rule.names), "start": rule.start, "end": rule.end,
        "weekdays": list(rule.weekdays),
        "blacklist": sorted(rule.blacklist), "parts": list(rule.parts),
        "ranges": [list(item) for item in rule.ranges], "route": rule.route,
        "route_verified": bool(rule.route_verified),
        "generic_confirmation_route": rule.generic_confirmation_route,
        "reschedule_max_date": rule.reschedule_max_date,
    }
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def make_rule(cfg, route_state: dict | None = None, target_post: str | None = None,
              highlight: dict | None = None) -> Rule:
    state = route_state or {}
    route = state.get("route", "auto")
    verified = bool(state.get("verified")) and route in {"interview", "waiver"}
    post = target_post or cfg.posts[0]
    return Rule(
        post=post, post_en=POSTS_EN[post], posts=tuple(cfg.posts), names=tuple(cfg.names),
        start=cfg.date_start, end=cfg.date_end,
        weekdays=tuple(getattr(cfg, "weekdays", ())),
        blacklist=frozenset(cfg.blacklist),
        parts=tuple(cfg.parts), ranges=tuple(tuple(item) for item in cfg.ranges),
        route=route if verified else "auto", route_verified=verified,
        generic_confirmation_route=cfg.route_calibration.get("generic_confirmation_route"),
        reschedule_max_date=cfg.reschedule_max_date if cfg.reschedule_enabled else None,
        highlight=highlight, post_aliases=POST_ALIASES,
        portal_templates=dict(getattr(cfg, "p4_templates", {}) or {}),
    )


@dataclass
class ScreeningState:
    skipped_days: set[str] = field(default_factory=set)
    observed_months: set[str] = field(default_factory=set)
    opened_days: bool = False
    date_only_seen: str | None = None

    def reset(self) -> None:
        self.skipped_days.clear()
        self.observed_months.clear()
        self.opened_days = False
        self.date_only_seen = None


@dataclass(frozen=True)
class Wait:
    pass


@dataclass(frozen=True)
class Continue:
    pass


@dataclass(frozen=True)
class Action:
    name: str
    pick: dict = field(default_factory=dict)


@dataclass(frozen=True)
class Hit:
    post: str
    date: str
    time_slot: str


@dataclass(frozen=True)
class ReadyHit:
    hit: Hit


WAIT = Wait()
CONTINUE = Continue()


def valid_date(day: str, rule: Rule, now_lb: datetime) -> bool:
    if not isinstance(day, str):
        return False
    try:
        parsed = date.fromisoformat(day)
    except ValueError:
        return False
    if parsed.isoformat() != day:
        return False
    today = now_lb.astimezone(CHINA).date().isoformat()
    if day < today:
        return False
    if rule.start and day < rule.start:
        return False
    if rule.end and day > rule.end:
        return False
    if rule.weekdays and parsed.isoweekday() not in rule.weekdays:
        return False
    if day in rule.blacklist:
        return False
    if rule.reschedule_max_date and day > rule.reschedule_max_date:
        return False
    return True


def valid_time(day: str, value: str, rule: Rule, now_lb: datetime) -> bool:
    if not isinstance(value, str):
        return False
    try:
        slot = time.fromisoformat(value)
        parsed_day = date.fromisoformat(day)
    except ValueError:
        return False
    if slot.second or len(value) != 5:
        # time.fromisoformat("09:30") 长度 5
        return False
    if datetime.combine(parsed_day, slot, CHINA) <= now_lb.astimezone(CHINA):
        return False
    if not rule.parts and not rule.ranges:
        return True
    part = "morning" if slot.hour < 12 else "afternoon"
    if part in rule.parts:
        return True
    return any(lo <= value <= hi for lo, hi in rule.ranges)


def has_usable_slots(sample: dict | None) -> bool:
    if not isinstance(sample, dict):
        return False
    kind = sample.get("kind")
    if kind not in {"calendar", "empty"}:
        return False
    if "has_slots" in sample:
        return bool(sample.get("has_slots"))
    dates = sample.get("dates") or []
    if not dates:
        return False
    if sample.get("date_only") is True:
        return True
    return bool(sample.get("times"))


def screening_step(sample: dict | None, rule: Rule, state: ScreeningState, now_lb: datetime):
    if not isinstance(sample, dict):
        return WAIT
    kind = sample.get("kind")
    if kind == "empty":
        return WAIT
    if kind != "calendar":
        return WAIT
    if sample.get("date_only") is not True:
        state.date_only_seen = None
    dates = sample.get("dates") or []
    days = sorted({d for d in dates if valid_date(d, rule, now_lb) and d not in state.skipped_days})
    if not days:
        if sample.get("next") and sample.get("month") and sample["month"] not in state.observed_months:
            state.observed_months.add(sample["month"])
            return Action("next_month")
        if sample.get("open_days") and not state.opened_days:
            state.opened_days = True
            return Action("open_days")
        return WAIT
    day = days[0]
    if sample.get("selected_day") != day:
        return Action("choose_day", {"date": day})
    times = sorted({t for t in (sample.get("times") or [])
                    if isinstance(t, str) and valid_time(day, t, rule, now_lb)})
    if times:
        t = times[0]
        if sample.get("selected_times") != [t]:
            return Action("choose_time", {"date": day, "time_slot": t})
        if sample.get("submit"):
            return ReadyHit(Hit(post=rule.post, date=day, time_slot=t))
        return WAIT
    if sample.get("times") or sample.get("full"):
        state.skipped_days.add(day)
        return CONTINUE
    if sample.get("date_only") and not (rule.parts or rule.ranges):
        if state.date_only_seen == day:
            return ReadyHit(Hit(post=rule.post, date=day, time_slot=""))
        state.date_only_seen = day
        return WAIT
    if sample.get("next") and sample.get("month") and sample["month"] not in state.observed_months:
        state.observed_months.add(sample["month"])
        return Action("next_month")
    if sample.get("open_days") and not state.opened_days:
        state.opened_days = True
        return Action("open_days")
    return WAIT
