"""单调时钟 + 经 Relay HTTPS Date 的服务器时间锚定。"""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta

from .releases import CHINA


class ClockError(RuntimeError):
    pass


@dataclass(frozen=True)
class ClockAnchor:
    mono: float
    server: float
    uncertainty: float
    wall_offset: float = 0.0


class Clock:
    def __init__(self, anchor: ClockAnchor | None = None, *, mono_fn=time.monotonic, wall_fn=time.time):
        self._lock = threading.RLock()
        self._anchor = anchor
        self._mono = mono_fn
        self._wall = wall_fn

    @property
    def anchored(self) -> bool:
        with self._lock:
            return self._anchor is not None

    def snapshot(self) -> ClockAnchor:
        with self._lock:
            anchor = self._anchor
        if anchor is None:
            raise ClockError("时钟尚未锚定")
        return anchor

    def now_for(self, anchor: ClockAnchor) -> datetime:
        return datetime.fromtimestamp(anchor.server + (self._mono() - anchor.mono), CHINA)

    def now(self) -> datetime:
        return self.now_for(self.snapshot())

    def now_lower(self) -> datetime:
        anchor = self.snapshot()
        return self.now_for(anchor) - timedelta(seconds=anchor.uncertainty)

    def now_upper(self) -> datetime:
        anchor = self.snapshot()
        return self.now_for(anchor) + timedelta(seconds=anchor.uncertainty)

    # 语义别名：下界/上界（与设计文档 now_lb/now_ub 对应）
    def now_lb(self) -> datetime:
        return self.now_lower()

    def now_ub(self) -> datetime:
        return self.now_upper()

    @staticmethod
    def estimate(sample) -> tuple[float, float] | None:
        if not getattr(sample, "ok", False) or getattr(sample, "date_header", None) is None:
            return None
        try:
            date_epoch = float(sample.date_header)
            rtt = max(0.0, float(sample.received_mono) - float(sample.started_mono))
        except (TypeError, ValueError):
            return None
        uncertainty = 0.5 + rtt / 2.0
        server_epoch = date_epoch + 0.5 + rtt / 2.0
        return server_epoch, uncertainty

    @staticmethod
    def _offset_for(sample, server: float) -> float:
        wall_start = getattr(sample, "wall_now", None)
        if wall_start is None:
            return 0.0
        try:
            elapsed = max(0.0, float(sample.received_mono) - float(sample.started_mono))
            return server - (float(wall_start) + elapsed)
        except (TypeError, ValueError):
            return 0.0

    @classmethod
    def from_samples(cls, samples, **kwargs) -> tuple["Clock", list[tuple[float, float]]]:
        estimates = []
        for sample in samples:
            est = cls.estimate(sample)
            if est is not None and est[1] <= 1.5:
                estimates.append((est[0], est[1], sample))
        if not estimates:
            raise ClockError("无法完成时钟偏移估算")
        server, uncertainty, chosen = min(estimates, key=lambda item: (item[1], item[2].received_mono))
        received_mono = float(chosen.received_mono)
        offset = cls._offset_for(chosen, server)
        clock = cls(ClockAnchor(received_mono, server, uncertainty, offset), **kwargs)
        accepted = [(server, uncertainty)]
        return clock, accepted

    def _set_initial_offset(self, offset: float) -> None:
        with self._lock:
            if self._anchor is not None:
                self._anchor = ClockAnchor(self._anchor.mono, self._anchor.server, self._anchor.uncertainty, offset)

    def apply_egress_sample(self, sample) -> bool:
        est = self.estimate(sample)
        if est is None:
            return False
        server, uncertainty = est
        if uncertainty > 1.5:
            return False
        with self._lock:
            current = self._anchor
            mono_now = self._mono()
            anchor_mono = float(getattr(sample, "received_mono", mono_now))
            offset = self._offset_for(sample, server)
            if current is not None:
                if not (uncertainty <= current.uncertainty + 0.2 or anchor_mono - current.mono >= 900.0):
                    return False
            self._anchor = ClockAnchor(anchor_mono, server, uncertainty, offset)
            return True


def anchor_from_two(clock: Clock, samples) -> Clock:
    """使用启动两次采样初始化；任一有效 Date 即可，选 uncertainty 最小者。"""
    estimates = []
    for sample in samples:
        est = Clock.estimate(sample)
        if est is not None and est[1] <= 1.5:
            estimates.append((est[0], est[1], sample))
    if not estimates:
        raise ClockError("无法完成时钟偏移估算")
    server, uncertainty, chosen = min(estimates, key=lambda item: (item[1], item[2].received_mono))
    anchor = ClockAnchor(float(chosen.received_mono), server, uncertainty,
                         Clock._offset_for(chosen, server))
    with clock._lock:
        clock._anchor = anchor
    return clock
