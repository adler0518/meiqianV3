"""会话预算与代理 lifetime 硬上限判定（纯单调时钟）。"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta

from .releases import CHINA, releases_of


@dataclass(frozen=True)
class BudgetDecision:
    action: str  # ok | extended | stop
    reason: str = ""
    level: str = ""
    extend_until_mono: float | None = None


class Budget:
    def __init__(self, session_start_mono: float, max_session_minutes: float,
                 lifetime_minutes: float, *, posts=(), releases=None, overrides=None,
                 window_seconds: float = 30.0, ready_lead_minutes: float = 15.0):
        self.session_start_mono = float(session_start_mono)
        self.max_session_minutes = float(max_session_minutes)
        self.lifetime_minutes = float(lifetime_minutes)
        self.posts = tuple(posts)
        self.overrides = dict(overrides or {})
        self.window_seconds = float(window_seconds)
        self.ready_lead_minutes = float(ready_lead_minutes)
        self.budget_expires_mono = self.session_start_mono + self.max_session_minutes * 60.0
        self.hard_cap_mono = self.session_start_mono + (self.lifetime_minutes - 5.0) * 60.0
        self.allowed_extended = False
        self.extend_until_mono: float | None = None
        self._releases = releases

    def _releases_for(self, clock):
        if self._releases is not None:
            return list(self._releases())
        now_wall = clock.now()
        found = []
        for post in self.posts:
            found.extend(releases_of(post, now_wall, count=6, overrides=self.overrides,
                                     window_seconds=self.window_seconds))
        return found

    def check(self, now_mono: float, clock) -> BudgetDecision:
        if now_mono >= self.hard_cap_mono:
            return BudgetDecision("stop", "session_hard_cap", "critical")
        if now_mono >= self.budget_expires_mono and not self.allowed_extended:
            now_wall = clock.now()
            expiry_wall = now_wall + timedelta(seconds=self.budget_expires_mono - now_mono)
            lead = timedelta(minutes=self.ready_lead_minutes)
            candidates = [r for r in self._releases_for(clock)
                          if r.at - lead <= expiry_wall <= r.end]
            if candidates:
                ends = []
                for rel in candidates:
                    end_mono = self.budget_expires_mono + (rel.end - expiry_wall).total_seconds()
                    ends.append(end_mono)
                extend_until = min(min(ends), self.hard_cap_mono)
                if now_mono < extend_until:
                    self.allowed_extended = True
                    self.extend_until_mono = extend_until
                    return BudgetDecision("extended", "session_budget_extended", "strong", extend_until)
            return BudgetDecision("stop", "session_budget", "strong")
        if self.allowed_extended and self.extend_until_mono is not None and now_mono >= self.extend_until_mono:
            return BudgetDecision("stop", "session_budget", "strong")
        if self.allowed_extended and self.extend_until_mono is not None:
            return BudgetDecision("extended", "session_budget_extended", "strong", self.extend_until_mono)
        return BudgetDecision("ok")

    def expires_at(self, clock):
        remaining = max(0.0, self.budget_expires_mono - clock.snapshot().mono) if clock is not None and clock.anchored else None
        if remaining is None:
            return None
        return clock.now() + timedelta(seconds=self.budget_expires_mono - clock.snapshot().mono)

    def remaining_seconds(self, now_mono: float) -> float:
        return max(0.0, self.budget_expires_mono - now_mono)

    def state_name(self) -> str:
        if self.allowed_extended:
            return "extended"
        return "normal"
