"""北京时间的放号窗口计算、覆盖规则与夜间判定。"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

CHINA = ZoneInfo("Asia/Shanghai")
POSTS = ("上海", "北京", "广州", "沈阳", "武汉")
WEEKLY = {
    "上海": ((0, 15, 0),),
    "北京": ((3, 11, 0),),
    "广州": ((1, 10, 0), (2, 9, 30)),
    "沈阳": ((3, 12, 0),),
    "武汉": ((3, 16, 0),),
}
WINDOW_RE = re.compile(r"[周星期]+([一二三四五六日天])\s+([01]\d|2[0-3]):([0-5]\d)")


@dataclass(frozen=True)
class Release:
    at: datetime
    post: str = ""
    window_seconds: float = 30.0

    @property
    def end(self) -> datetime:
        return self.at + timedelta(seconds=self.window_seconds)

    def end_after(self, seconds: float) -> datetime:
        return self.at + timedelta(seconds=seconds)


def windows(value: str) -> tuple[tuple[int, int, int], ...]:
    result: list[tuple[int, int, int]] = []
    for item in re.split(r"[,，]", value or ""):
        item = item.strip()
        if not item:
            continue
        match = WINDOW_RE.fullmatch(item)
        if not match:
            raise ValueError("放号窗口示例为「周一 15:00, 周三 09:30」")
        day, hour, minute = match.groups()
        result.append(("一二三四五六日天".index(day) % 7, int(hour), int(minute)))
    if not result:
        raise ValueError("放号窗口不能为空")
    return tuple(result)


def release_entries(post: str, overrides: dict | None = None):
    if overrides and post in overrides:
        value = overrides[post]
        if isinstance(value, str):
            return windows(value)
        if isinstance(value, (list, tuple)):
            parsed = []
            for row in value:
                if not (isinstance(row, (list, tuple)) and len(row) == 3 and all(isinstance(x, int) for x in row)):
                    raise ValueError("放号窗口覆盖格式不正确")
                parsed.append(tuple(row))
            return tuple(parsed)
        raise ValueError("放号窗口覆盖格式不正确")
    return WEEKLY.get(post, ())


def _to_china(now: datetime) -> datetime:
    if now.tzinfo is None:
        return now.replace(tzinfo=CHINA)
    return now.astimezone(CHINA)


def next_release(post: str, now: datetime, overrides: dict | None = None,
                 window_seconds: float = 30.0) -> Release | None:
    entries = release_entries(post, overrides)
    if not entries:
        return None
    now = _to_china(now)
    candidates = []
    for weekday, hour, minute in entries:
        at = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        at += timedelta(days=(weekday - now.weekday()) % 7)
        rel = Release(at, post, window_seconds)
        if rel.end <= now:
            at += timedelta(days=7)
        candidates.append(at)
    return Release(min(candidates), post, window_seconds)


def releases_of(post: str, start: datetime, count: int = 40,
                overrides: dict | None = None, window_seconds: float = 30.0) -> list[Release]:
    result: list[Release] = []
    cursor = start
    for _ in range(count):
        rel = next_release(post, cursor, overrides, window_seconds)
        if rel is None:
            break
        result.append(rel)
        cursor = rel.end
    return result


def releases_between(posts, now_lo: datetime, now_hi: datetime,
                     overrides: dict | None = None, window_seconds: float = 30.0) -> list[Release]:
    lo, hi = _to_china(now_lo), _to_china(now_hi)
    found: list[Release] = []
    for post in posts:
        cursor = lo - timedelta(days=9)
        while cursor <= hi:
            rel = next_release(post, cursor, overrides, window_seconds)
            if rel is None:
                break
            if rel.at > hi:
                break
            if rel.end >= lo:
                found.append(rel)
            cursor = rel.end
    found.sort(key=lambda r: (r.at, posts.index(r.post) if r.post in posts else 99))
    return found


def next_release_for_start(now_local: datetime, posts, overrides: dict | None,
                           window_seconds: float = 30.0):
    if now_local.tzinfo is None:
        now_local = now_local.replace(tzinfo=CHINA)
    else:
        now_local = now_local.astimezone(CHINA)
    candidates = []
    for index, post in enumerate(posts):
        rel = next_release(post, now_local, overrides, window_seconds)
        if rel is not None:
            candidates.append((rel.at, index, post, rel))
    if not candidates:
        return None
    _, _, post, rel = min(candidates, key=lambda item: (item[0], item[1]))
    return post, rel


def parse_hhmm(value: str) -> time:
    match = re.fullmatch(r"([01]\d|2[0-3]):([0-5]\d)", value or "")
    if not match:
        raise ValueError("时间需为 HH:MM")
    return time(int(match.group(1)), int(match.group(2)))


def in_night(now: datetime, night: dict | None, *, upper: bool = False) -> bool:
    """夜间为半开区间；进入用 now_ub，退出用 now_lb。"""
    if not night or not night.get("enabled", True):
        return False
    start = parse_hhmm(night.get("start", "23:00"))
    end = parse_hhmm(night.get("end", "07:00"))
    if start == end:
        return False
    now = _to_china(now)
    moment = now.timetz().replace(tzinfo=None) if upper else now.time()
    if start < end:
        return start <= moment < end
    return moment >= start or moment < end


def candidate_hits_night(rel: Release, warmup_minutes: int, night: dict) -> bool:
    """闭区间 [r.at - warmup, r.at] 与夜间 [start,end) 有交集即命中。"""
    if not night or not night.get("enabled", True):
        return False
    start = parse_hhmm(night.get("start", "23:00"))
    end = parse_hhmm(night.get("end", "07:00"))
    if start == end:
        return False
    rel = _to_china(rel.at)
    at = rel.replace(tzinfo=None)
    begin = at - timedelta(minutes=warmup_minutes)
    cursor = begin.replace(second=0, microsecond=0)
    while cursor <= at:
        moment = cursor.time()
        night_now = (start <= moment < end) if start < end else (moment >= start or moment < end)
        if night_now:
            return True
        cursor += timedelta(minutes=1)
    if at.second or at.microsecond:
        moment = at.time()
        if (start <= moment < end) if start < end else (moment >= start or moment < end):
            return True
    return False
