"""持久状态 state.json 与 release_state.json 测试（§4.3、#36）。"""
from __future__ import annotations

import json
import os
import shutil
import stat
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

from usvisa_v3 import state as state_mod
from usvisa_v3.paths import Layout
from usvisa_v3.releases import CHINA
from usvisa_v3.state import (
    PersistentState, ReleaseStateCorrupt, ReleaseStateIOError, ReleaseStateStore,
    StateError, WindowState,
)


def _mode(path: Path) -> int:
    return stat.S_IMODE(os.stat(path).st_mode)


class PersistentStateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="usvisa-v3-state-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.path = self.tmp / "state.json"

    def test_missing_state_defaults_and_save_permissions(self):
        st = PersistentState.load(self.path, "inst-a")
        self.assertEqual(st.phase, "idle")
        self.assertEqual(st.data["instance_id"], "inst-a")
        self.assertEqual(st.data["route_state"]["route"], "auto")
        st.set_phase("watching")
        self.assertTrue(self.path.is_file())
        self.assertEqual(_mode(self.path), 0o600)
        again = PersistentState.load(self.path, "inst-a")
        self.assertEqual(again.phase, "watching")

    def test_version_and_instance_errors(self):
        for bad in ({"version": True, "instance_id": "a"}, {"version": 2, "instance_id": "a"},
                    {"version": "1", "instance_id": "a"}, [], "x"):
            with self.subTest(bad=bad):
                self.path.write_text(json.dumps(bad), encoding="utf-8")
                with self.assertRaises(StateError):
                    PersistentState.load(self.path, "a")
        self.path.write_text(json.dumps({"version": 1, "instance_id": "b"}), encoding="utf-8")
        with self.assertRaises(StateError):
            PersistentState.load(self.path, "a")
        self.path.write_text("{broken", encoding="utf-8")
        with self.assertRaises(StateError):
            PersistentState.load(self.path, "a")

    def test_pending_intent_and_history_and_done(self):
        st = PersistentState(self.path, "a", state_mod.default_state("a"))
        st.set_pending_intent({"id": "i1", "action": "book", "date": "2027-01-12",
                               "time_slot": "08:45", "instance_id": "a"})
        data = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(data["pending_intent"]["id"], "i1")
        self.assertFalse(st.clear_pending_intent("other"))
        self.assertIsNotNone(st.data["pending_intent"])
        self.assertTrue(st.clear_pending_intent("i1"))
        self.assertIsNone(st.data["pending_intent"])
        for i in range(120):
            st.set_pending_intent({"id": f"x{i}", "action": "book", "date": "d", "time_slot": "t"})
        self.assertLessEqual(len(st.data["history"]), 100)
        st.set_reschedule({"current_appointment": {"reference": "old"}, "reschedules_remaining": 2})
        st.mark_done({"post": "上海", "date": "2027-01-12", "time_slot": "08:45", "reference": "NEW"},
                     reschedule_new={"post": "上海", "date": "2027-01-12",
                                     "time_slot": "08:45", "reference": "NEW"})
        self.assertEqual(st.phase, "done")
        self.assertIsNotNone(st.data["done_at"])
        self.assertIsNone(st.data["pending_intent"])
        self.assertEqual(st.data["reschedule"]["reschedules_remaining"], 1)
        self.assertEqual(st.data["official_booking"]["reference"], "NEW")

    def test_save_failure_wrapped(self):
        st = PersistentState(self.path, "a", state_mod.default_state("a"))
        with mock.patch.object(state_mod, "atomic_write_json", side_effect=OSError("disk")):
            with self.assertRaises(StateError):
                st.save()


class ReleaseStateStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="usvisa-v3-rstate-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.layout = Layout(self.tmp / "work", "inst")
        self.layout.prepare()
        self.path = self.layout.release_state_file

    def _store(self) -> ReleaseStateStore:
        return ReleaseStateStore(self.path)

    def test_v6_missing_new_fields_default_false_and_read(self):
        raw = {
            "version": 1,
            "windows": {
                "上海|2027-01-04T15:00:00+08:00": {
                    "post": "上海", "release_at": "2027-01-04T15:00:00+08:00",
                    "ready_checked": True, "warmup_attempted": True,
                    "warmup_result": "ok", "release_attempted": True,
                    "release_ok": True, "missed_reported": False,
                },
            },
            "last_switch_at": None, "last_switch_wall": None,
        }
        self.path.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")
        os.chmod(self.path, 0o600)
        store = self._store()
        win = store.get("上海", "2027-01-04T15:00:00+08:00")
        self.assertIsNotNone(win)
        self.assertTrue(win.release_ok)
        for field in ("release_no_data", "release_retry_used", "release_retry_ok",
                      "release_retry_failed", "late_recovered_used", "late_recovered_ok",
                      "late_recovered_failed"):
            self.assertIs(getattr(win, field), False, field)
        self.assertTrue(win.window_ok)
        self.assertFalse(win.extra_used)

    def test_release_state_wrong_type_or_version_corrupt(self):
        base = {"version": 1, "windows": {}, "last_switch_at": None, "last_switch_wall": None}
        bads = [
            {**base, "version": True}, {**base, "version": 2}, {**base, "version": "1"},
            {**base, "windows": []}, {**base, "windows": "x"},
            {**base, "last_switch_at": "x"}, {**base, "last_switch_at": True},
            {**base, "last_switch_wall": 123},
        ]
        for bad in bads:
            with self.subTest(bad=bad):
                self.path.write_text(json.dumps(bad), encoding="utf-8")
                with self.assertRaises(ReleaseStateCorrupt):
                    self._store()
        window_cases = [
            {"post": "上海", "release_at": "2027-01-04T15:00:00+08:00", "release_ok": "yes"},
            {"post": "上海", "release_at": "2027-01-04T15:00:00+08:00", "release_retry_used": 1},
            {"post": "上海", "release_at": "2027-01-04T15:00:00+08:00", "warmup_result": "weird"},
            {"post": "北京", "release_at": "2027-01-04T15:00:00+08:00"},
            {"post": "上海", "release_at": 123},
            {"post": "上海", "release_at": "2027-01-04T15:00:00+08:00", "updated_at": 9},
        ]
        for window in window_cases:
            with self.subTest(window=window):
                key = "上海|2027-01-04T15:00:00+08:00"
                self.path.write_text(json.dumps({**base, "windows": {key: window}}, ensure_ascii=False),
                                     encoding="utf-8")
                with self.assertRaises(ReleaseStateCorrupt):
                    self._store()
        self.path.write_text("{bad json", encoding="utf-8")
        with self.assertRaises(ReleaseStateCorrupt):
            self._store()

    def test_mark_attempt_fsync_order_and_permissions(self):
        store = self._store()
        win = store.get_or_create("上海", "2027-01-04T15:00:00+08:00")
        calls = []
        real = state_mod.atomic_write_json

        def spy(path, payload, **kwargs):
            calls.append((Path(path), json.loads(json.dumps(payload)), kwargs))
            return real(path, payload, **kwargs)

        with mock.patch.object(state_mod, "atomic_write_json", side_effect=spy):
            store.mark_attempt(win, "release_attempted")
            store.mark_attempt(win, "release_retry_used")
        self.assertEqual(len(calls), 2)
        self.assertTrue(calls[0][2].get("fsync"))
        self.assertTrue(calls[0][1]["windows"]["上海|2027-01-04T15:00:00+08:00"]["release_attempted"])
        self.assertFalse(calls[0][1]["windows"]["上海|2027-01-04T15:00:00+08:00"]["release_retry_used"])
        self.assertTrue(calls[1][1]["windows"]["上海|2027-01-04T15:00:00+08:00"]["release_retry_used"])
        self.assertEqual(_mode(self.path), 0o600)
        reloaded = self._store()
        self.assertTrue(reloaded.get("上海", "2027-01-04T15:00:00+08:00").extra_used)

    def test_extra_budget_mutual_exclusion_retry_and_late(self):
        store = self._store()
        win = store.get_or_create("上海", "2027-01-04T15:00:00+08:00")
        store.mark_attempt(win, "release_retry_used")
        with self.assertRaises(ReleaseStateIOError):
            store.mark_attempt(win, "late_recovered_used")
        self.assertFalse(win.late_recovered_used)
        self.assertTrue(win.extra_used)
        # 反向
        win2 = store.get_or_create("北京", "2027-01-05T11:00:00+08:00")
        store.mark_attempt(win2, "late_recovered_used")
        with self.assertRaises(ReleaseStateIOError):
            store.mark_attempt(win2, "release_retry_used")
        self.assertFalse(win2.release_retry_used)
        # 同字段重复尝试拒绝
        with self.assertRaises(ReleaseStateIOError):
            store.mark_attempt(win2, "late_recovered_used")
        # 非法尝试字段
        with self.assertRaises(ValueError):
            store.mark_attempt(win2, "release_ok")

    def test_success_flags_permanent_mark_failed_never_clears(self):
        store = self._store()
        win = store.get_or_create("上海", "2027-01-04T15:00:00+08:00")
        store.mutate(win, release_ok=True)
        store.mark_window_failed(win, "release_refresh")
        self.assertTrue(win.release_ok)
        self.assertTrue(win.release_failed)
        self.assertTrue(win.window_ok)
        win2 = store.get_or_create("北京", "2027-01-05T11:00:00+08:00")
        store.mutate(win2, release_retry_ok=True)
        store.mark_failed(win2, "release_retry")
        self.assertTrue(win2.release_retry_ok)
        self.assertTrue(win2.release_retry_failed)
        self.assertFalse(win2.release_failed)
        win3 = store.get_or_create("广州", "2027-01-06T10:00:00+08:00")
        store.mutate(win3, late_recovered_ok=True)
        store.mark_failed(win3, "late_recovered")
        self.assertTrue(win3.late_recovered_ok)
        self.assertTrue(win3.late_recovered_failed)
        win4 = store.get_or_create("沈阳", "2027-01-07T12:00:00+08:00")
        store.mark_failed(win4, "warmup")
        self.assertEqual(win4.warmup_result, "failed")
        self.assertFalse(win4.window_ok)

    def test_write_failure_raises_release_state_io_error(self):
        store = self._store()
        win = store.get_or_create("上海", "2027-01-04T15:00:00+08:00")
        with mock.patch.object(state_mod, "atomic_write_json", side_effect=OSError("disk full")):
            with self.assertRaises(ReleaseStateIOError):
                store.mark_attempt(win, "release_attempted")
            with self.assertRaises(ReleaseStateIOError):
                store.mark_failed(win, "release_refresh")
            with self.assertRaises(ReleaseStateIOError):
                store.record_switch(10.0, "x")

    def test_cleanup_retains_recent_and_max_40(self):
        store = self._store()
        now = datetime(2027, 2, 1, 12, 0, tzinfo=CHINA)
        old_at = (now - timedelta(hours=25)).isoformat(timespec="seconds")
        old = store.get_or_create("上海", old_at)
        recent = []
        for i in range(45):
            at = (now - timedelta(minutes=i)).isoformat(timespec="seconds")
            w = store.get_or_create("北京", at)
            store.touch(w)
            recent.append(("北京", at))
        store.cleanup(now=now, keep=40)
        self.assertIsNone(store.get("上海", old_at))
        self.assertEqual(len(store.windows), 40)
        reloaded = self._store()
        self.assertEqual(len(reloaded.windows), 40)
        self.assertEqual(_mode(self.path), 0o600)
        # 最近 40 个（i=0..39）保留，最旧 5 个（i=40..44）清理
        self.assertIsNotNone(reloaded.get("北京", recent[0][1]))
        self.assertIsNotNone(reloaded.get("北京", recent[39][1]))
        self.assertIsNone(reloaded.get("北京", recent[40][1]))
        self.assertIsNone(reloaded.get("北京", recent[44][1]))

    def test_record_switch_and_get_roundtrip(self):
        store = self._store()
        store.record_switch(1234.5, "2027-01-04T15:00:00+08:00")
        again = self._store()
        self.assertEqual(again.last_switch_at, 1234.5)
        self.assertEqual(again.last_switch_wall, "2027-01-04T15:00:00+08:00")
        with self.assertRaises(ValueError):
            again.mark_attempt(again.get_or_create("上海", "x"), "bad")
        with self.assertRaises(ValueError):
            again.mark_failed(again.get_or_create("上海", "y"), "bad")
        with self.assertRaises(ReleaseStateCorrupt):
            again.mutate(again.get_or_create("上海", "z"), unknown=True)
        with self.assertRaises(ReleaseStateCorrupt):
            again.mutate(again.get_or_create("上海", "w"), release_ok="yes")


if __name__ == "__main__":
    unittest.main()
