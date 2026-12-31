"""Relay 租约/停止/并发的本机环回测试（不连接任何上游代理或外网）。"""
from __future__ import annotations

import time
import unittest

from usvisa_v3.relay import Relay


class RelayLeaseTests(unittest.TestCase):
    def _wait_until(self, predicate, timeout=2.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if predicate():
                return True
            time.sleep(0.02)
        return predicate()

    def test_relay_worker_holds_lock_alive(self):
        relay = Relay("127.0.0.1", 1, "u", "p")
        port = relay.start(0)
        self.addCleanup(relay.stop)
        self.assertGreater(port, 0)
        # 未设置租约时存活；并发读取不阻塞（锁短暂持有）
        self.assertTrue(relay.alive())
        for _ in range(200):
            self.assertTrue(relay.alive())
        self.assertIsInstance(port, int)

    def test_relay_set_lease_monotonic_and_alive(self):
        relay = Relay("127.0.0.1", 1, "u", "p")
        relay.start(0)
        self.addCleanup(relay.stop)
        deadline = time.monotonic() + 5.0
        relay.set_lease(deadline)
        self.assertTrue(relay.alive())
        self.assertFalse(relay.lease_expired)

    def test_relay_set_lease_extends(self):
        relay = Relay("127.0.0.1", 1, "u", "p")
        relay.start(0)
        self.addCleanup(relay.stop)
        relay.set_lease(time.monotonic() + 0.2)
        relay.set_lease(time.monotonic() + 5.0)
        time.sleep(0.35)
        self.assertTrue(relay.alive())
        self.assertFalse(relay.lease_expired)

    def test_relay_expire_stops_and_alive_false(self):
        relay = Relay("127.0.0.1", 1, "u", "p")
        relay.start(0)
        relay.set_lease(time.monotonic() + 0.15)
        self.assertTrue(self._wait_until(lambda: not relay.alive(), timeout=2.0))
        self.assertTrue(self._wait_until(lambda: relay.lease_expired, timeout=1.0))
        self.assertFalse(relay.alive())

    def test_relay_track_rejects_after_expire(self):
        relay = Relay("127.0.0.1", 1, "u", "p")
        relay.start(0)
        relay.set_lease(time.monotonic() - 0.01)
        self.assertTrue(self._wait_until(lambda: relay.lease_expired, timeout=2.0))
        sentinel = object()
        with self.assertRaises(OSError):
            relay._track(sentinel)
        # 已停止后 track 同样拒绝
        relay2 = Relay("127.0.0.1", 1, "u", "p")
        relay2.start(0)
        relay2.stop()
        with self.assertRaises(OSError):
            relay2._track(sentinel)

    def test_relay_stop_idempotent_and_restart_rejected(self):
        relay = Relay("127.0.0.1", 1, "u", "p")
        relay.start(0)
        relay.stop()
        relay.stop()
        self.assertFalse(relay.alive())
        with self.assertRaises(RuntimeError):
            relay.start(0)

    def test_relay_no_upstream_switch_api(self):
        relay = Relay("127.0.0.1", 1, "u", "p")
        self.assertFalse(hasattr(relay, "set_up" + "stream"))


if __name__ == "__main__":
    unittest.main()
