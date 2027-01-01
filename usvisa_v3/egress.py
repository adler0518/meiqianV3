"""经本机 Relay 的出口采样、启动双采样与周期监控。"""
from __future__ import annotations

import email.utils
import threading
import time
from dataclasses import dataclass

import requests

TRACE_URL = "https://www.cloudflare.com/cdn-cgi/trace"
PROBE_INTERVAL = 60.0
PROBE_MAX_AGE = 85.0
STARTUP_TIMEOUT = (5, 10)
STARTUP_MAX_ELAPSED = 10.0
_OK_LOG_EVERY = 10


class BreakerError(RuntimeError):
    def __init__(self, reason: str = "breaker"):
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class EgressSample:
    ok: bool
    ip: str | None
    country: str | None
    date_header: float | None
    started_mono: float
    received_mono: float
    elapsed_s: float
    error: str | None = None
    wall_now: float | None = None


def parse_trace(text: str) -> tuple[str | None, str | None]:
    ip, country = None, None
    for line in text.splitlines():
        if line.startswith("ip="):
            ip = line[3:].strip() or None
        elif line.startswith("loc="):
            country = line[4:].strip() or None
    return ip, country


def _parse_date(value: str | None) -> float | None:
    if not value:
        return None
    try:
        parsed = email.utils.parsedate_to_datetime(value)
        return parsed.timestamp()
    except (TypeError, ValueError, OverflowError):
        return None


def probe_egress(port: int, *, mono=time.monotonic, session_factory=None, timeout=STARTUP_TIMEOUT,
                 session=None) -> EgressSample:
    started = mono()
    wall_now = time.time()
    close_session = session is None
    try:
        if session is None:
            if session_factory is not None:
                session = session_factory()
            else:
                session = requests.Session()
                session.trust_env = False
        proxy = f"http://127.0.0.1:{int(port)}"
        response = session.get(TRACE_URL, proxies={"https": proxy}, timeout=timeout, allow_redirects=False)
        received = mono()
        elapsed = received - started
        if response.status_code != 200:
            return EgressSample(False, None, None, None, started, received, elapsed, f"http_{response.status_code}", wall_now)
        ip, country = parse_trace(response.text or "")
        date_header = _parse_date(response.headers.get("Date"))
        if elapsed > STARTUP_MAX_ELAPSED:
            return EgressSample(False, ip, country, date_header, started, received, elapsed, "slow", wall_now)
        if not ip:
            return EgressSample(False, None, country, date_header, started, received, elapsed, "no_ip", wall_now)
        return EgressSample(True, ip, country, date_header, started, received, elapsed, None, wall_now)
    except requests.RequestException as exc:
        received = mono()
        return EgressSample(False, None, None, None, started, received, received - started, type(exc).__name__, wall_now)
    except Exception as exc:
        received = mono()
        return EgressSample(False, None, None, None, started, received, received - started, type(exc).__name__, wall_now)
    finally:
        if session is not None and close_session:
            try:
                session.close()
            except Exception:
                pass


@dataclass(frozen=True)
class EgressSnapshot:
    ip: str | None
    country: str | None
    expected_ip: str
    checked_mono: float | None
    valid_until_mono: float | None
    state: str
    breaker: str | None
    error: str | None = None
    rtt_ms: float | None = None

    @property
    def fresh(self) -> bool:
        return self.breaker is None


@dataclass(frozen=True)
class StartupEgress:
    initial_ip: str
    expected_ip: str
    country: str | None
    samples: tuple[EgressSample, EgressSample]
    session_start_mono: float


class StartupEgressError(RuntimeError):
    pass


def startup_check(relay, expected_ip: str | None, lifetime_minutes: int = 30, *,
                  probe=probe_egress, sleep=time.sleep, mono=time.monotonic) -> StartupEgress:
    shared = None
    if probe is probe_egress:
        # 两次采样复用同一条 keep-alive 连接：冷连接的代理 CONNECT/TLS 握手往往
        # 使 RTT 超过 uncertainty<=1.5s 门槛；复用后单次请求 RTT 明显更低，
        # 且仍保证两次采样都经同一代理、间隔 >=1s。
        shared = requests.Session()
        shared.trust_env = False

        def probe_once():
            return probe_egress(relay.port, mono=mono, session=shared)
    else:
        def probe_once():
            return probe(relay.port)
    try:
        first = probe_once()
        if not first.ok:
            raise StartupEgressError(f"出口第一次采样失败: {first.error}")
        session_start = first.started_mono
        relay.set_lease(session_start + float(lifetime_minutes) * 60.0)
        # 第二采样至少间隔 1 秒（按采样开始时刻）；有界等待避免注入时钟不前进时死循环
        deadline = first.started_mono + 1.0
        for _ in range(20):
            remaining = deadline - mono()
            if remaining <= 0:
                break
            sleep(min(0.1, remaining))
        second = probe_once()
        if not second.ok:
            raise StartupEgressError(f"出口第二次采样失败: {second.error}")
        if first.ip != second.ip:
            raise StartupEgressError("两次出口采样 IP 不一致")
        if expected_ip and first.ip != expected_ip:
            raise StartupEgressError("出口 IP 与 expected_ip 不符")
        return StartupEgress(first.ip or "", expected_ip or first.ip or "", first.country, (first, second), session_start)
    finally:
        if shared is not None:
            try:
                shared.close()
            except Exception:
                pass


class EgressMonitor(threading.Thread):
    def __init__(self, relay, clock, expected_ip: str, initial_ip: str, lock: threading.Lock,
                 *, probe=probe_egress, mono=time.monotonic, sleep=time.sleep,
                 interval: float = PROBE_INTERVAL, max_age: float = PROBE_MAX_AGE,
                 on_change=None, evidence=None):
        super().__init__(name="egress-monitor", daemon=True)
        self.relay = relay
        self.clock = clock
        self.expected_ip = expected_ip
        self._lock = lock
        self._probe = probe
        self._mono = mono
        self._sleep = sleep
        self._interval = interval
        self._max_age = max_age
        self._on_change = on_change
        self._evidence = evidence
        self._stop_event = threading.Event()
        now = mono()
        self._snapshot = EgressSnapshot(initial_ip, None, expected_ip, now, now + max_age, "verified", None, None)
        self._next_poll = now + interval
        # 成功探针 RTT 汇总（每 _OK_LOG_EVERY 次输出一条），用于事后发现代理变慢等性能问题
        self._ok_count = 0
        self._rtt_total = 0.0

    def stop(self) -> None:
        self._stop_event.set()

    def _write_ok_log(self, message: str) -> None:
        if self._evidence is None:
            return
        try:
            self._evidence.log("INFO", message)
        except Exception:
            pass

    def snapshot(self) -> EgressSnapshot:
        with self._lock:
            return self._snapshot

    def _set(self, snapshot: EgressSnapshot) -> None:
        with self._lock:
            self._snapshot = snapshot
        if self._on_change:
            try:
                self._on_change(snapshot)
            except Exception:
                pass

    def egress_fresh(self, now_mono) -> bool:
        snap = self.snapshot()
        return snap.breaker is None and snap.valid_until_mono is not None and now_mono <= snap.valid_until_mono

    def poll_once(self, now_mono: float | None = None) -> EgressSnapshot:
        now = self._mono() if now_mono is None else now_mono
        snap = self.snapshot()
        if not self.relay.alive():
            if snap.breaker:
                return snap
            reason = "lease_expired" if getattr(self.relay, "lease_expired", False) else "relay_stopped"
            new = EgressSnapshot(snap.ip, snap.country, self.expected_ip, snap.checked_mono,
                                 snap.valid_until_mono, "unavailable", reason, snap.error)
            self._set(new)
            return new
        if snap.breaker is None and now > (snap.valid_until_mono or 0):
            try:
                self.relay.stop()
            except Exception:
                pass
            new = EgressSnapshot(snap.ip, snap.country, self.expected_ip, snap.checked_mono,
                                 snap.valid_until_mono, "stale", "stale", "probe_overdue")
            self._set(new)
            return new
        sample = self._probe(self.relay.port)
        if sample.ok:
            if sample.ip != self.expected_ip:
                try:
                    self.relay.stop()
                except Exception:
                    pass
                new = EgressSnapshot(sample.ip, sample.country, self.expected_ip, sample.received_mono,
                                     sample.received_mono + self._max_age, "mismatch", "mismatch", "ip_mismatch")
                self._set(new)
                return new
            if self.clock is not None:
                self.clock.apply_egress_sample(sample)
            rtt_ms = round(float(getattr(sample, "elapsed_s", 0.0) or 0.0) * 1000.0, 1)
            new = EgressSnapshot(sample.ip, sample.country, self.expected_ip, sample.received_mono,
                                 sample.received_mono + self._max_age, "verified", None, None, rtt_ms)
            self._set(new)
            self._ok_count += 1
            self._rtt_total += float(getattr(sample, "elapsed_s", 0.0) or 0.0)
            if self._ok_count >= _OK_LOG_EVERY:
                avg_ms = self._rtt_total / max(1, self._ok_count) * 1000.0
                self._write_ok_log(f"egress_heartbeat probes={self._ok_count} avg_rtt_ms={avg_ms:.0f}")
                self._ok_count = 0
                self._rtt_total = 0.0
            return new
        after = max(now, self._mono()) if now_mono is None else now
        if after > (snap.valid_until_mono or 0):
            try:
                self.relay.stop()
            except Exception:
                pass
            new = EgressSnapshot(snap.ip, snap.country, self.expected_ip, snap.checked_mono,
                                 snap.valid_until_mono, "stale", "stale", sample.error)
            self._set(new)
            return new
        # 失败不延长 valid_until，仅记录 error，保留仍新鲜的状态
        new = EgressSnapshot(snap.ip, snap.country, self.expected_ip, snap.checked_mono,
                             snap.valid_until_mono, snap.state, snap.breaker, sample.error)
        self._set(new)
        return new

    def run(self) -> None:
        while not self._stop_event.is_set():
            now = self._mono()
            snap = self.snapshot()
            # 看守循环 ≤0.5 秒粒度
            try:
                if not self.relay.alive():
                    if snap.breaker is None:
                        self.poll_once(now)
                    return
                if now > (snap.valid_until_mono or 0) and snap.breaker is None:
                    self.poll_once(now)
                    continue
                if now >= self._next_poll:
                    res = self.poll_once(now)
                    if res.error and res.breaker is None:
                        self._next_poll = self._mono() + min(3.0, self._interval)
                    else:
                        self._next_poll = self._mono() + self._interval
            except Exception:
                pass
            self._stop_event.wait(0.5)


class PageGuard:
    def __init__(self, relay, monitor, *, sleep_detected=None):
        self.relay = relay
        self.monitor = monitor
        self.sleep_detected = sleep_detected
        self._sleep_lock = threading.Lock()
        self._sleeping = False

    def mark_sleeping(self) -> None:
        with self._sleep_lock:
            self._sleeping = True

    @property
    def sleeping(self) -> bool:
        with self._sleep_lock:
            return self._sleeping

    def require_safe(self, now_mono: float | None = None) -> None:
        now = time.monotonic() if now_mono is None else now_mono
        snap = self.monitor.snapshot()
        if self.sleeping:
            raise BreakerError("system_sleep")
        if snap.breaker:
            raise BreakerError(snap.breaker)
        if not self.relay.alive():
            reason = "lease_expired" if getattr(self.relay, "lease_expired", False) else "relay_stopped"
            raise BreakerError(reason)
        if snap.valid_until_mono is None or now > snap.valid_until_mono:
            raise BreakerError("stale")
