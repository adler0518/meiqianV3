"""出口采样、启动双采样、EgressMonitor 与 PageGuard 离线测试。"""
from __future__ import annotations

import datetime as _dt
import email.utils
import threading
import unittest
from dataclasses import dataclass
from unittest import mock

from usvisa_v3 import egress as egress_mod
from usvisa_v3.egress import (
    PROBE_INTERVAL, PROBE_MAX_AGE, BreakerError, EgressMonitor, EgressSample,
    PageGuard, StartupEgressError, parse_trace, probe_egress, startup_check,
)

TRACE = "fl=123\nh=www.cloudflare.com\nip=203.0.113.77\nloc=US\nts=1\n"


def _http_date(epoch: float) -> str:
    return email.utils.formatdate(epoch, usegmt=True)


class FakeResponse:
    def __init__(self, status=200, text=TRACE, date_epoch=1_800_000_000.0, headers=None):
        self.status_code = status
        self.text = text
        hdrs = {}
        if date_epoch is not None:
            hdrs["Date"] = _http_date(date_epoch)
        if headers:
            hdrs.update(headers)
        self.headers = hdrs


class FakeSession:
    instances: list["FakeSession"] = []

    def __init__(self, response=None, exc=None):
        self.response = response or FakeResponse()
        self.exc = exc
        self.trust_env = True
        self.calls: list[dict] = []
        self.closed = False
        FakeSession.instances.append(self)

    def get(self, url, **kwargs):
        self.calls.append({"url": url, **kwargs})
        if self.exc is not None:
            raise self.exc
        return self.response

    def close(self):
        self.closed = True


class Monotonic:
    def __init__(self, start=100.0):
        self.value = float(start)

    def __call__(self):
        return self.value

    def advance(self, s):
        self.value += float(s)
        return self.value


class FakeLeaseRelay:
    def __init__(self, port=23456):
        self.port = port
        self.alive_flag = True
        self.lease_expired = False
        self.stopped = 0
        self.lease_calls: list[float] = []

    def alive(self):
        return self.alive_flag and not self.lease_expired and not self.stopped

    def stop(self):
        self.stopped += 1
        self.alive_flag = False

    def set_lease(self, deadline):
        self.lease_calls.append(float(deadline))


class FakeClockSink:
    def __init__(self):
        self.applied = []

    def apply_egress_sample(self, sample):
        self.applied.append(sample)
        return True


class ProbeEgressTests(unittest.TestCase):
    def test_parse_trace(self):
        self.assertEqual(parse_trace(TRACE), ("203.0.113.77", "US"))
        self.assertEqual(parse_trace("ip=\nloc=\n"), (None, None))
        self.assertEqual(parse_trace(""), (None, None))
        self.assertEqual(parse_trace("ip=1.2.3.4 \nloc=SG "), ("1.2.3.4", "SG"))

    def test_probe_egress_request_contract_and_session_trust_env_false(self):
        mono = Monotonic(50.0)
        resp = FakeResponse(text=TRACE, date_epoch=1_800_000_000.0)
        sessions = []

        class SessionFactory:
            def __new__(cls):
                s = FakeSession(resp)
                sessions.append(s)
                return s

        with mock.patch.object(egress_mod.requests, "Session", SessionFactory):
            sample = probe_egress(2345, mono=mono)
        self.assertEqual(len(sessions), 1)
        session = sessions[0]
        self.assertFalse(session.trust_env)
        self.assertTrue(session.closed)
        call = session.calls[0]
        self.assertEqual(call["url"], "https://www.cloudflare.com/cdn-cgi/trace")
        self.assertEqual(call["proxies"], {"https": "http://127.0.0.1:2345"})
        self.assertEqual(call["timeout"], (5, 10))
        self.assertIs(call["allow_redirects"], False)
        self.assertTrue(sample.ok)
        self.assertEqual(sample.ip, "203.0.113.77")
        self.assertEqual(sample.country, "US")
        self.assertEqual(sample.date_header, 1_800_000_000.0)
        self.assertEqual(sample.error, None)

    def test_probe_egress_success_and_elapsed(self):
        mono = Monotonic(10.0)
        resp = FakeResponse()

        def fake_get(url, **kwargs):
            mono.advance(0.4)
            return resp

        session = FakeSession()
        session.get = fake_get  # type: ignore[method-assign]
        sample = probe_egress(9999, mono=mono, session_factory=lambda: session)
        self.assertTrue(sample.ok)
        self.assertAlmostEqual(sample.elapsed_s, 0.4)
        self.assertEqual(sample.started_mono, 10.0)
        self.assertEqual(sample.received_mono, 10.4)
        self.assertTrue(session.closed)

    def test_probe_egress_non_200_fails_without_ip(self):
        mono = Monotonic(10.0)
        session = FakeSession(FakeResponse(status=403, text=TRACE))
        sample = probe_egress(1234, mono=mono, session_factory=lambda: session)
        self.assertFalse(sample.ok)
        self.assertEqual(sample.error, "http_403")
        self.assertIsNone(sample.ip)
        self.assertTrue(session.closed)

    def test_probe_egress_slow_over_10s_fails(self):
        mono = Monotonic(10.0)
        resp = FakeResponse()

        def fake_get(url, **kwargs):
            mono.advance(10.1)
            return resp

        session = FakeSession()
        session.get = fake_get  # type: ignore[method-assign]
        sample = probe_egress(1234, mono=mono, session_factory=lambda: session)
        self.assertFalse(sample.ok)
        self.assertEqual(sample.error, "slow")
        # 恰好 10.0 秒仍接受
        mono2 = Monotonic(10.0)

        def fake_get_ok(url, **kwargs):
            mono2.advance(10.0)
            return resp

        session2 = FakeSession()
        session2.get = fake_get_ok  # type: ignore[method-assign]
        sample2 = probe_egress(1234, mono=mono2, session_factory=lambda: session2)
        self.assertTrue(sample2.ok)

    def test_probe_egress_no_ip_and_bad_date(self):
        mono = Monotonic(10.0)
        session = FakeSession(FakeResponse(text="loc=US\n", date_epoch=None,
                                           headers={"Date": "not-a-date"}))
        sample = probe_egress(1234, mono=mono, session_factory=lambda: session)
        self.assertFalse(sample.ok)
        self.assertEqual(sample.error, "no_ip")
        self.assertIsNone(sample.date_header)
        # loc 仍在但无 ip 判失败；错误文本不含敏感值
        self.assertNotIn("203.0.113", repr(sample))

    def test_probe_egress_request_exception_sanitized(self):
        mono = Monotonic(10.0)
        session = FakeSession(exc=egress_mod.requests.Timeout("proxy secret-password"))
        sample = probe_egress(1234, mono=mono, session_factory=lambda: session)
        self.assertFalse(sample.ok)
        self.assertEqual(sample.error, "Timeout")
        self.assertIsNone(sample.ip)
        self.assertNotIn("secret-password", repr(sample))
        self.assertTrue(session.closed)

    def test_probe_egress_date_header_parsing_utc(self):
        epoch = 1_800_020_000.0
        mono = Monotonic(10.0)
        session = FakeSession(FakeResponse(date_epoch=epoch))
        sample = probe_egress(1234, mono=mono, session_factory=lambda: session)
        self.assertTrue(sample.ok)
        self.assertAlmostEqual(sample.date_header, epoch, places=0)


class StartupCheckTests(unittest.TestCase):
    def _sample(self, *, ok=True, ip="203.0.113.5", started=0.0, received=0.2, error=None,
                country="US"):
        return EgressSample(ok, ip if ok else None, country if ok else None,
                            1_800_000_000.0 if ok else None,
                            started, received, received - started, error)

    def test_egress_startup_success_sets_lease_and_interval(self):
        relay = FakeLeaseRelay(port=24680)
        mono = Monotonic(100.0)
        samples = [
            self._sample(ip="198.51.100.9", started=100.0, received=100.2),
            self._sample(ip="198.51.100.9", started=101.0, received=101.2),
        ]
        calls = []

        def probe(port):
            calls.append((port, mono()))
            return samples.pop(0)

        def sleep(sec):
            mono.advance(sec)

        result = startup_check(relay, None, lifetime_minutes=30, probe=probe, sleep=sleep, mono=mono)
        self.assertEqual([c[0] for c in calls], [24680, 24680])
        self.assertGreaterEqual(calls[1][1] - calls[0][1], 1.0 - 1e-9)
        self.assertEqual(relay.lease_calls, [100.0 + 30 * 60.0])
        self.assertEqual(result.initial_ip, "198.51.100.9")
        self.assertEqual(result.expected_ip, "198.51.100.9")
        self.assertEqual(result.country, "US")
        self.assertEqual(result.session_start_mono, 100.0)
        self.assertEqual(len(result.samples), 2)

    def test_egress_startup_first_failure_no_lease(self):
        relay = FakeLeaseRelay()
        with self.assertRaises(StartupEgressError):
            startup_check(relay, "203.0.113.1", probe=lambda p: self._sample(ok=False, error="Timeout"),
                          sleep=lambda s: None, mono=Monotonic(0.0))
        self.assertEqual(relay.lease_calls, [])
        self.assertEqual(relay.stopped, 0)

    def test_egress_startup_second_failure_raises(self):
        relay = FakeLeaseRelay()
        mono = Monotonic(0.0)
        seq = [self._sample(started=0.0, received=0.1),
               self._sample(ok=False, started=1.0, received=1.1, error="http_502")]
        with self.assertRaises(StartupEgressError):
            startup_check(relay, None, probe=lambda p: seq.pop(0),
                          sleep=lambda s: mono.advance(s), mono=mono)
        self.assertEqual(len(relay.lease_calls), 1)

    def test_egress_startup_ip_inconsistent_fails(self):
        relay = FakeLeaseRelay()
        mono = Monotonic(0.0)
        seq = [self._sample(ip="203.0.113.1", started=0.0, received=0.1),
               self._sample(ip="203.0.113.2", started=1.0, received=1.1)]
        with self.assertRaises(StartupEgressError) as ctx:
            startup_check(relay, None, probe=lambda p: seq.pop(0),
                          sleep=lambda s: mono.advance(s), mono=mono)
        self.assertIn("IP 不一致", str(ctx.exception))

    def test_egress_startup_expected_ip_mismatch_fails(self):
        relay = FakeLeaseRelay()
        mono = Monotonic(0.0)
        seq = [self._sample(ip="203.0.113.1", started=0.0, received=0.1),
               self._sample(ip="203.0.113.1", started=1.0, received=1.1)]
        with self.assertRaises(StartupEgressError):
            startup_check(relay, "203.0.113.99", probe=lambda p: seq.pop(0),
                          sleep=lambda s: mono.advance(s), mono=mono)

    def test_egress_startup_expected_match_and_sleep_not_infinite_on_stuck_mono(self):
        relay = FakeLeaseRelay()
        seq = [self._sample(ip="203.0.113.8", started=5.0, received=5.1),
               self._sample(ip="203.0.113.8", started=6.0, received=6.1)]
        sleeps = []
        result = startup_check(relay, "203.0.113.8", probe=lambda p: seq.pop(0),
                               sleep=lambda s: sleeps.append(s), mono=lambda: 5.0)
        self.assertEqual(result.initial_ip, "203.0.113.8")
        self.assertEqual(result.expected_ip, "203.0.113.8")
        # 注入时钟不前进时不会死循环，且显式 sleep 被调用
        self.assertTrue(sleeps)
        self.assertLessEqual(len(sleeps), 20)

    def test_egress_startup_default_probe_reuses_one_keepalive_session(self):
        relay = FakeLeaseRelay(port=24680)
        mono = Monotonic(100.0)
        created = []
        calls = []

        def make_session():
            s = FakeSession(FakeResponse())

            def fake_get(url, **kwargs):
                calls.append(kwargs)
                mono.advance(0.4)
                return s.response

            s.get = fake_get  # type: ignore[method-assign]
            created.append(s)
            return s

        with mock.patch.object(egress_mod.requests, "Session", make_session):
            result = startup_check(relay, None, lifetime_minutes=30,
                                   sleep=lambda sec: mono.advance(sec), mono=mono)
        # 两次采样共用同一个 keep-alive session（复用连接降低 RTT），结束后统一关闭
        self.assertEqual(len(created), 1)
        self.assertEqual(len(calls), 2)
        self.assertTrue(created[0].closed)
        self.assertFalse(created[0].trust_env)
        self.assertEqual(len(result.samples), 2)
        self.assertGreaterEqual(result.samples[1].started_mono - result.samples[0].started_mono, 1.0 - 1e-9)
        # 复用后样本 RTT 小，可完成时钟锚定（uncertainty ≤1.5s）
        from usvisa_v3.clock import Clock
        clock, accepted = Clock.from_samples(result.samples, mono_fn=lambda: 100.0)
        self.assertTrue(clock.anchored)
        self.assertEqual(len(accepted), 1)


class ProbeExternalSessionTests(unittest.TestCase):
    def test_external_session_not_closed(self):
        mono = Monotonic(10.0)
        session = FakeSession()
        sample = probe_egress(1234, mono=mono, session=session)
        self.assertTrue(sample.ok)
        self.assertFalse(session.closed)


class EgressMonitorTests(unittest.TestCase):
    def _monitor(self, *, relay=None, probe=None, clock=None, now=100.0, lock=None,
                 interval=PROBE_INTERVAL, max_age=PROBE_MAX_AGE, initial_ip="203.0.113.5"):
        relay = relay or FakeLeaseRelay()
        mon = EgressMonitor(relay, clock, "203.0.113.5", initial_ip, lock or threading.Lock(),
                            probe=probe or (lambda port: self._ok()),
                            mono=lambda: now, sleep=lambda s: None,
                            interval=interval, max_age=max_age)
        return mon, relay

    def _ok(self, ip="203.0.113.5", received=100.0, country="US"):
        return EgressSample(True, ip, country, 1_800_000_000.0, received - 0.2, received, 0.2, None)

    def _fail(self, error="Timeout", received=100.0):
        return EgressSample(False, None, None, None, received - 0.2, received, 0.2, error)

    def test_egress_monitor_60_85_constants_and_initial_snapshot(self):
        self.assertEqual(PROBE_INTERVAL, 60.0)
        self.assertEqual(PROBE_MAX_AGE, 85.0)
        mon, relay = self._monitor(now=100.0)
        self.assertEqual(mon.interval if hasattr(mon, "interval") else mon._interval, 60.0)
        snap = mon.snapshot()
        self.assertEqual(snap.state, "verified")
        self.assertIsNone(snap.breaker)
        self.assertEqual(snap.ip, "203.0.113.5")
        self.assertEqual(snap.expected_ip, "203.0.113.5")
        self.assertEqual(snap.checked_mono, 100.0)
        self.assertEqual(snap.valid_until_mono, 185.0)
        self.assertTrue(mon.egress_fresh(185.0))
        self.assertFalse(mon.egress_fresh(185.01))
        self.assertTrue(snap.fresh)

    def test_egress_monitor_success_updates_snapshot_and_clock(self):
        clock = FakeClockSink()
        sample = self._ok(ip="203.0.113.5", received=160.0, country="SG")
        mon, relay = self._monitor(clock=clock, probe=lambda p: sample)
        snap = mon.poll_once(160.0)
        self.assertEqual(snap.state, "verified")
        self.assertIsNone(snap.breaker)
        self.assertIsNone(snap.error)
        self.assertEqual(snap.country, "SG")
        self.assertEqual(snap.checked_mono, 160.0)
        self.assertEqual(snap.valid_until_mono, 245.0)
        self.assertEqual(relay.stopped, 0)
        self.assertEqual(clock.applied, [sample])

    def test_egress_mismatch_stops_relay(self):
        sample = self._ok(ip="203.0.113.99", received=160.0)
        mon, relay = self._monitor(probe=lambda p: sample)
        snap = mon.poll_once(160.0)
        self.assertEqual(relay.stopped, 1)
        self.assertFalse(relay.alive())
        self.assertEqual(snap.state, "mismatch")
        self.assertEqual(snap.breaker, "mismatch")
        self.assertEqual(snap.error, "ip_mismatch")
        self.assertEqual(snap.ip, "203.0.113.99")
        # 后续轮询不得用 relay_stopped 覆盖 mismatch
        snap2 = mon.poll_once(160.5)
        self.assertEqual(snap2.breaker, "mismatch")
        self.assertEqual(snap2.state, "mismatch")
        self.assertEqual(relay.stopped, 1)

    def test_egress_monitor_ok_heartbeat_log_every_10_probes(self):
        logs = []

        class FakeEvidence:
            def log(self, level, message):
                logs.append((level, message))

        evidence = FakeEvidence()
        mon = EgressMonitor(FakeLeaseRelay(), None, "203.0.113.5", "203.0.113.5",
                            threading.Lock(), probe=lambda port: self._ok(received=100.0),
                            mono=lambda: 100.0, sleep=lambda s: None,
                            interval=PROBE_INTERVAL, max_age=PROBE_MAX_AGE,
                            evidence=evidence)
        for _ in range(9):
            mon.poll_once(100.0)
        self.assertEqual(logs, [])
        mon.poll_once(100.0)
        self.assertEqual(len(logs), 1)
        self.assertEqual(logs[0][0], "INFO")
        self.assertIn("egress_heartbeat", logs[0][1])
        self.assertIn("avg_rtt_ms=200", logs[0][1])  # 每次 0.2s → 200ms
        # 第 11 次成功不应立刻再写（重新计数）
        mon.poll_once(100.0)
        self.assertEqual(len(logs), 1)

    def test_egress_monitor_relay_dead_reasons(self):
        relay = FakeLeaseRelay()
        relay.alive_flag = False
        mon, _ = self._monitor(relay=relay)
        snap = mon.poll_once(100.0)
        self.assertEqual((snap.state, snap.breaker), ("unavailable", "relay_stopped"))
        self.assertFalse(mon.egress_fresh(100.0))

        relay2 = FakeLeaseRelay()
        relay2.lease_expired = True
        mon2, _ = self._monitor(relay=relay2)
        snap2 = mon2.poll_once(100.0)
        self.assertEqual(snap2.breaker, "lease_expired")
        self.assertEqual(snap2.state, "unavailable")

    def test_egress_monitor_overdue_stops_relay_without_probe(self):
        calls = []
        mon, relay = self._monitor(probe=lambda p: calls.append(p) or self._ok())
        snap = mon.poll_once(185.01)
        self.assertEqual(relay.stopped, 1)
        self.assertEqual(calls, [])
        self.assertEqual(snap.state, "stale")
        self.assertEqual(snap.breaker, "stale")
        self.assertEqual(snap.error, "probe_overdue")
        # 后续轮询保留 stale
        self.assertEqual(mon.poll_once(186.0).breaker, "stale")

    def test_egress_monitor_probe_failure_still_fresh_records_error(self):
        mon, relay = self._monitor(probe=lambda p: self._fail("Timeout", 140.0))
        snap = mon.poll_once(140.0)
        self.assertEqual(relay.stopped, 0)
        self.assertEqual(snap.state, "verified")
        self.assertIsNone(snap.breaker)
        self.assertEqual(snap.error, "Timeout")
        self.assertEqual(snap.checked_mono, 100.0)
        self.assertEqual(snap.valid_until_mono, 185.0)
        self.assertTrue(mon.egress_fresh(140.0))

    def test_egress_monitor_probe_failure_after_expiry_by_late_mono_marks_stale(self):
        now = [100.0]

        def probe(port):
            now[0] = 190.0  # 探测耗时越过 valid_until
            return self._fail("Timeout", 190.0)

        relay = FakeLeaseRelay()
        mon = EgressMonitor(relay, None, "203.0.113.5", "203.0.113.5", threading.Lock(),
                            probe=probe, mono=lambda: now[0], interval=60.0, max_age=85.0)
        # poll_once 无显式 now 时使用注入 mono（探头内已推进到 190）
        snap = mon.poll_once()
        self.assertEqual(snap.state, "stale")
        self.assertEqual(snap.breaker, "stale")
        self.assertEqual(snap.error, "Timeout")
        self.assertEqual(relay.stopped, 1)

    def test_egress_monitor_clock_sample_applied_and_no_clock_safe(self):
        clock = FakeClockSink()
        sample = self._ok(received=120.0)
        mon, relay = self._monitor(clock=clock, probe=lambda p: sample)
        mon.poll_once(120.0)
        self.assertEqual(clock.applied, [sample])
        mon2, _ = self._monitor(clock=None, probe=lambda p: sample)
        self.assertEqual(mon2.poll_once(120.0).state, "verified")

    def test_egress_monitor_on_change_callback_errors_swallowed(self):
        seen = []

        def on_change(snapshot):
            seen.append(snapshot.state)
            raise RuntimeError("boom")

        relay = FakeLeaseRelay()
        mon = EgressMonitor(relay, None, "203.0.113.5", "203.0.113.5", threading.Lock(),
                            probe=lambda p: self._ok(received=120.0), mono=lambda: 120.0,
                            on_change=on_change)
        snap = mon.poll_once(120.0)
        self.assertEqual(snap.state, "verified")
        self.assertEqual(seen, ["verified"])


class PageGuardTests(unittest.TestCase):
    def _guard(self, *, relay=None, snap=None):
        relay = relay or FakeLeaseRelay()
        relay.alive_flag = True
        if snap is None:
            snap = egress_mod.EgressSnapshot("203.0.113.5", "US", "203.0.113.5", 100.0, 200.0,
                                             "verified", None, None)
        monitor = mock.Mock()
        monitor.snapshot.return_value = snap
        return PageGuard(relay, monitor), relay

    def test_guard_require_safe_ok(self):
        guard, relay = self._guard()
        guard.require_safe(150.0)
        self.assertFalse(guard.sleeping)

    def test_guard_require_safe_system_sleep(self):
        guard, _ = self._guard()
        guard.mark_sleeping()
        self.assertTrue(guard.sleeping)
        with self.assertRaises(BreakerError) as ctx:
            guard.require_safe(150.0)
        self.assertEqual(ctx.exception.reason, "system_sleep")
        # system_sleep 优先于其他状态
        with self.assertRaises(BreakerError) as ctx2:
            guard.require_safe(999.0)
        self.assertEqual(ctx2.exception.reason, "system_sleep")

    def test_guard_require_safe_breaker_preserved_over_relay(self):
        guard, relay = self._guard(snap=egress_mod.EgressSnapshot(
            "203.0.113.9", "US", "203.0.113.5", 100.0, 200.0, "mismatch", "mismatch", "ip_mismatch"))
        relay.alive_flag = False
        with self.assertRaises(BreakerError) as ctx:
            guard.require_safe(150.0)
        self.assertEqual(ctx.exception.reason, "mismatch")

    def test_guard_require_safe_relay_dead_and_lease_expired(self):
        guard, relay = self._guard()
        relay.alive_flag = False
        with self.assertRaises(BreakerError) as ctx:
            guard.require_safe(150.0)
        self.assertEqual(ctx.exception.reason, "relay_stopped")
        relay.lease_expired = True
        with self.assertRaises(BreakerError) as ctx2:
            guard.require_safe(150.0)
        self.assertEqual(ctx2.exception.reason, "lease_expired")

    def test_guard_require_safe_stale(self):
        guard, _ = self._guard(snap=egress_mod.EgressSnapshot(
            "203.0.113.5", "US", "203.0.113.5", 100.0, 150.0, "verified", None, None))
        guard.require_safe(150.0)
        with self.assertRaises(BreakerError) as ctx:
            guard.require_safe(150.01)
        self.assertEqual(ctx.exception.reason, "stale")
        guard2, _ = self._guard(snap=egress_mod.EgressSnapshot(
            "203.0.113.5", "US", "203.0.113.5", None, None, "verified", None, None))
        with self.assertRaises(BreakerError) as ctx2:
            guard2.require_safe(100.0)
        self.assertEqual(ctx2.exception.reason, "stale")

    def test_guard_sleeping_property_thread_safe(self):
        guard, _ = self._guard()
        guard.mark_sleeping()
        self.assertTrue(guard.sleeping)


if __name__ == "__main__":
    unittest.main()
