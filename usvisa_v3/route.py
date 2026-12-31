"""预约路径（面签/免面）固化、P-4 校准与一致性冲突检测。"""
from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime

from .releases import CHINA


@dataclass(frozen=True)
class RouteState:
    route: str = "auto"
    verified: bool = False
    observed_title_route: str = ""
    source: str | None = None
    recorded_at: str | None = None

    def as_dict(self) -> dict:
        return asdict(self)


class RouteTracker:
    def __init__(self, state, config, *, event_fn=None, clock=None, now_fn=None):
        self.state = state
        self.config = config
        self._event = event_fn
        self._clock = clock
        self._now_fn = now_fn

    def _now_iso(self) -> str:
        if self._now_fn is not None:
            return self._now_fn()
        if self._clock is not None:
            try:
                return self._clock.now().isoformat(timespec="seconds")
            except Exception:
                pass
        return datetime.now(CHINA).isoformat(timespec="seconds")

    def current(self) -> RouteState:
        raw = self.state.data.get("route_state") or {}
        route = raw.get("route", "auto")
        verified = bool(raw.get("verified")) and route in {"interview", "waiver"}
        return RouteState(
            route=route if verified else (route if route in {"auto", "interview", "waiver"} else "auto"),
            verified=verified,
            observed_title_route=raw.get("observed_title_route", "") or "",
            source=raw.get("source"),
            recorded_at=raw.get("recorded_at"),
        )

    def snapshot(self) -> dict:
        return self.current().as_dict()

    def _emit(self, kind: str, data: dict) -> None:
        if self._event:
            try:
                self._event(kind, data)
            except Exception:
                pass

    def _save(self, new: RouteState, event_kind: str, sample: dict, context: str) -> None:
        try:
            self.state.set_route_state(new.as_dict())
        except Exception:
            # 状态无法落盘时不得继续视为已核实；交由调用方按未核实处理
            raise
        self._emit(event_kind, {
            "route": new.route, "verified": new.verified, "source": new.source,
            "observed_title_route": new.observed_title_route, "context": context,
            "sample_route": sample.get("route", ""),
        })

    def observe(self, sample, *, context: str = "") -> str:
        if not isinstance(sample, dict):
            return ""
        kind = sample.get("kind")
        sample_route = sample.get("route") or ""
        if sample_route == "auto":
            sample_route = ""
        current = self.current()
        p4_route = self.config.generic_calendar_route

        if kind in {"calendar", "empty"} and sample_route in {"interview", "waiver"}:
            if not current.verified:
                new = RouteState(
                    route=sample_route, verified=True,
                    observed_title_route=sample_route, source="calendar_first",
                    recorded_at=current.recorded_at or self._now_iso(),
                )
                self._save(new, "route_recorded", sample, context)
                return ""
            if sample_route != current.route:
                self._emit("route_conflict", {"context": context, "recorded": current.route,
                                              "observed": sample_route})
                return "route_mismatch"
            return ""

        if kind in {"calendar", "empty"} and sample_route == "":
            if not current.verified:
                recorded = current.recorded_at or self._now_iso()
                if p4_route in {"interview", "waiver"} and current.observed_title_route == "":
                    new = RouteState(route=p4_route, verified=True, observed_title_route="",
                                     source="p4_calibration", recorded_at=recorded)
                    self._save(new, "route_calibrated", sample, context)
                    return ""
                # 未校准：保持 auto / 未核实；仅首次写审计时间，不清空已有 recorded_at
                new = RouteState(route="auto", verified=False, observed_title_route="",
                                 source=None, recorded_at=recorded)
                if new.as_dict() != current.as_dict():
                    self._save(new, "route_unverified", sample, context)
                else:
                    self._emit("route_unverified", {"route": "auto", "verified": False,
                                                    "context": context, "sample_route": ""})
                return ""
            # 已核实
            if current.source == "p4_calibration" and p4_route in {"interview", "waiver"} and p4_route != current.route:
                self._emit("route_conflict", {"context": context, "recorded": current.route,
                                              "calibration": p4_route})
                return "route_mismatch"
            if current.source == "calendar_first" and p4_route in {"interview", "waiver"} and p4_route != current.route:
                self._emit("route_conflict", {"context": context, "recorded": current.route,
                                              "calibration": p4_route})
                return "route_mismatch"
            return ""

        if kind == "confirmation":
            if not current.verified or current.route not in {"interview", "waiver"}:
                return ""
            if sample_route in {"interview", "waiver"} and sample_route != current.route:
                self._emit("route_conflict", {"context": context, "recorded": current.route,
                                              "observed": sample_route})
                return "route_mismatch"
            return ""
        return ""
