"""本机无网络集成：release_state 原子写/损坏自检、每实例工作目录隔离与证据清理范围。"""
from __future__ import annotations

import io
import json
import os
import shutil
import stat
import tempfile
import time
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import psutil

from usvisa_v3.evidence import RunEvidence
from usvisa_v3.locks import cleanup_stale_fresh_profiles
from usvisa_v3.main_loop import InstanceRunner, RuntimeDeps
from usvisa_v3.paths import Layout
from usvisa_v3.redact import Redactor
from usvisa_v3.registry import Claim
from usvisa_v3.releases import CHINA
from usvisa_v3.state import (
    ReleaseStateCorrupt,
    ReleaseStateStore,
)
from usvisa_v3.tests.fakes import (
    FakeAlertSink,
    FakeCaffeinate,
    FakeInput,
    FakeMonotonic,
    FakeRegistry,
    FakeRelay,
    FakeSample,
    FakeServerClock,
    FakeState,
    make_config,
    redactor_for,
)
from usvisa_v3.tests.integration_local.support import latest_status, write_private


class _TempCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="usvisa-v3-int-work-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)


class ReleaseStateFileRealTests(_TempCase):
    def test_atomic_write_roundtrip_permissions_and_no_temp_leftovers(self):
        workdir = self.tmp / "work-a"
        layout = Layout(workdir, "inst-a")
        layout.prepare()
        for directory in (workdir, layout.state_dir, layout.runs_dir,
                          layout.probes_dir, layout.profiles_dir):
            self.assertEqual(stat.S_IMODE(directory.stat().st_mode), 0o700)
        path = layout.release_state_file
        store = ReleaseStateStore(path)
        self.assertEqual(store.windows, {})
        win = store.get_or_create("上海", "2026-12-30T15:00:00+08:00")
        store.mark_attempt(win, "ready_checked")
        self.assertTrue(path.exists())
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        leftover = [p.name for p in layout.state_dir.iterdir() if p.name != "release_state.json"]
        self.assertEqual(leftover, [], "原子写不应遗留临时文件")
        raw = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(raw["version"], 1)
        self.assertEqual(list(raw["windows"].keys()), ["上海|2026-12-30T15:00:00+08:00"])
        self.assertTrue(raw["windows"]["上海|2026-12-30T15:00:00+08:00"]["ready_checked"])
        reopened = ReleaseStateStore(path)
        self.assertEqual(reopened.windows, store.windows)
        self.assertNotIn("password", path.read_text(encoding="utf-8"))

    def test_corrupt_release_state_variants_raise(self):
        base = self.tmp / "corrupt"
        base.mkdir(mode=0o700)
        valid_window = {
            "post": "上海", "release_at": "2026-12-30T15:00:00+08:00",
            "ready_checked": True, "warmup_attempted": False,
            "warmup_result": None, "release_attempted": False,
            "release_ok": False, "release_no_data": False, "release_failed": False,
            "release_retry_used": False, "release_retry_ok": False,
            "release_retry_failed": False, "late_recovered_used": False,
            "late_recovered_ok": False, "late_recovered_failed": False,
            "missed_reported": False, "updated_at": None,
        }
        variants = {
            "not-json": "{broken-json",
            "bad-version": json.dumps({"version": 2, "windows": {}}),
            "key-mismatch": json.dumps({"version": 1, "windows": {
                "北京|2026-12-30T15:00:00+08:00": valid_window,
            }}),
            "bad-bool-type": json.dumps({"version": 1, "windows": {
                "上海|2026-12-30T15:00:00+08:00": dict(valid_window, ready_checked="yes"),
            }}),
        }
        for label, text in variants.items():
            with self.subTest(case=label):
                path = base / f"{label}.json"
                write_private(path, text)
                with self.assertRaises(ReleaseStateCorrupt):
                    ReleaseStateStore(path)


class CorruptReleaseStateSelfCheckTests(_TempCase):
    def _build_runner(self, case: Path):
        cfg, _cfg_path, _secrets_path = make_config(
            case / "cfg", name="inst", instance_id="inst",
        )
        workdir = cfg.workdir
        layout = Layout(workdir, "inst")
        layout.state_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(layout.state_dir, 0o700)
        write_private(layout.release_state_file, "{corrupted-release-state")
        mono = FakeMonotonic(1000.0)
        relay = FakeRelay("proxy.test", 12321, "user", "secret")
        caffeinate = FakeCaffeinate(owner_pid=os.getpid())
        registry = FakeRegistry()
        alerts = FakeAlertSink("inst")
        inputs = []
        launched = []
        clock_factory = SimpleNamespace(from_samples=FakeServerClock.from_samples)

        def startup_check(relay_obj, expected_ip, lifetime_minutes, **kwargs):
            return SimpleNamespace(
                initial_ip="203.0.113.10",
                expected_ip=expected_ip or "203.0.113.10",
                country="US",
                samples=[FakeSample(
                    server_time=time.time(), mono=mono(), rtt=0.05,
                    ip="203.0.113.10", country="US",
                )],
                session_start_mono=mono(),
            )

        def input_factory(mode, on_command, *, stream=None, log_fn=None):
            item = FakeInput(mode, on_command, stream=stream, log_fn=log_fn)
            inputs.append(item)
            return item

        def launcher_factory(*args, **kwargs):
            launched.append((args, kwargs))
            raise AssertionError("损坏自检不应实例化 Chrome 启动器")

        now_local = lambda: datetime.now(CHINA)
        now_iso = lambda: datetime.now(CHINA).isoformat(timespec="seconds")
        deps = RuntimeDeps(
            mono=mono,
            wall=time.time,
            sleep=lambda seconds: None,
            now_local=now_local,
            now_iso=now_iso,
            pid=os.getpid(),
            process_create_time=psutil.Process().create_time(),
            install_signals=False,
            state_factory=lambda path, iid: FakeState(),
            chrome_available_fn=lambda: True,
            cleanup_owned_chrome_fn=lambda *a, **k: 0,
            cleanup_stale_profiles_fn=lambda *a, **k: 0,
            check_profile_lock_fn=lambda *a, **k: None,
            profile_path_fn=lambda layout_, mode, fresh_profile_dir=None: case / "profile",
            caffeinate_factory=lambda owner_pid=None, **kw: caffeinate,
            relay_factory=lambda *a, **kw: relay,
            startup_check_fn=startup_check,
            clock_factory=clock_factory,
            registry_factory=lambda *a, **kw: registry,
            claim_factory=Claim,
            release_store_factory=ReleaseStateStore,
            alerts_factory=lambda iid, **kw: alerts,
            input_factory=input_factory,
            chrome_launcher_factory=launcher_factory,
        )
        out = io.StringIO()
        err = io.StringIO()
        runner = InstanceRunner(
            cfg, redactor=redactor_for(cfg), instance_id="inst",
            workdir=workdir, active_dir=case / "active", mode="worker",
            deps=deps, out=out, err=err,
        )
        return runner, {
            "case": case, "workdir": workdir, "layout": layout, "relay": relay,
            "caffeinate": caffeinate, "registry": registry, "alerts": alerts,
            "launched": launched, "out": out, "err": err,
        }

    def test_corrupt_release_state_exits_1_before_browser_and_cleans_resources(self):
        case = self.tmp / "corrupt-run"
        case.mkdir(mode=0o700)
        runner, state = self._build_runner(case)
        rc = runner.run()
        self.assertEqual(rc, 1)
        self.assertEqual(state["launched"], [], "不得启动或实例化 Chrome 启动器")
        self.assertTrue(state["relay"].stopped, "已启动的 Relay 必须停止")
        self.assertIn("start", state["relay"].calls)
        self.assertIn("stop", state["relay"].calls)
        self.assertTrue(state["caffeinate"].stopped)
        self.assertTrue(state["registry"].released, "自检失败应释放活动登记")
        self.assertTrue(any(item[0] == "release_state_corrupt" for item in state["alerts"].fatal))
        self.assertFalse((case / "active").exists())

        status, status_path = latest_status(state["workdir"])
        self.assertIsNotNone(status)
        self.assertEqual(status.get("state"), "STOPPED")
        self.assertEqual(status.get("exit_code"), 1)
        self.assertEqual(status.get("exit_reason"), "release_state_corrupt")
        self.assertEqual(status.get("failed_stage"), "SELF_CHECK")
        self.assertEqual(status.get("relay_alive"), False)
        self.assertFalse(status.get("chrome_running"))
        self.assertNotIn("members", status)
        for marker in ("TEST-PASSWORD", "TEST-PROXY-PASS", "TESTANSWER"):
            self.assertNotIn(marker, status_path.read_text(encoding="utf-8"))
        events_path = status_path.parent / "events.jsonl"
        events = [json.loads(line) for line in events_path.read_text(encoding="utf-8").splitlines()
                  if line.strip()]
        stop_events = [item for item in events if item.get("type") == "stop"]
        self.assertTrue(any(item.get("data", {}).get("reason") == "release_state_corrupt"
                            for item in stop_events))
        corrupt_file = state["layout"].release_state_file
        self.assertEqual(corrupt_file.read_text(encoding="utf-8"), "{corrupted-release-state")
        self.assertEqual(stat.S_IMODE(corrupt_file.stat().st_mode), 0o600)


class WorkdirIsolationTests(_TempCase):
    def test_per_instance_workdir_and_evidence_cleanup_scope(self):
        work_a = self.tmp / "work-a"
        work_b = self.tmp / "work-b"
        layout_a = Layout(work_a, "inst-a")
        layout_b = Layout(work_b, "inst-b")
        layout_a.prepare()
        layout_b.prepare()

        store_a = ReleaseStateStore(layout_a.release_state_file)
        win = store_a.get_or_create("上海", "2026-12-30T15:00:00+08:00")
        store_a.mark_attempt(win, "ready_checked")
        store_b = ReleaseStateStore(layout_b.release_state_file)
        self.assertEqual(store_b.windows, {})
        self.assertFalse(layout_b.release_state_file.exists())

        old_ts = time.time() - 40 * 86400
        old_a = layout_a.runs_dir / "20200101-000000"
        old_b = layout_b.runs_dir / "20200101-000000"
        for directory in (old_a, old_b):
            (directory / "screenshots").mkdir(parents=True)
            (directory / "run.log").write_text("old", encoding="utf-8")
            os.utime(directory / "run.log", (old_ts, old_ts))
            os.utime(directory, (old_ts, old_ts))

        stale_a = layout_a.runs_dir / "20200102-000000"
        stale_b = layout_b.runs_dir / "20200102-000000"
        for directory in (stale_a, stale_b):
            profile = directory / "profile"
            profile.mkdir(parents=True)
            (profile / "SingletonLock").symlink_to("deadhost-999999")

        evidence_a = RunEvidence(layout_a, "run-a", "inst-a", Redactor())
        current_profile = evidence_a.dir / "profile"
        current_profile.mkdir()
        removed = evidence_a.cleanup_old(30, keep_current=True)
        self.assertEqual(removed, 1)
        self.assertFalse(old_a.exists(), "本实例旧证据应被清理")
        self.assertTrue(old_b.exists(), "其他实例旧证据不得被清理")
        self.assertTrue(evidence_a.dir.exists(), "当前运行证据必须保留")
        self.assertTrue(layout_a.release_state_file.exists())
        self.assertFalse(layout_b.release_state_file.exists())

        cleaned = cleanup_stale_fresh_profiles(layout_a, keep_run_dir=evidence_a.dir)
        self.assertEqual(cleaned, 1)
        self.assertFalse((stale_a / "profile").exists())
        self.assertTrue(stale_a.exists())
        self.assertTrue((stale_b / "profile").exists(), "其他实例 fresh profile 不得被清理")
        self.assertTrue(current_profile.exists(), "当前运行 profile 必须保留")


if __name__ == "__main__":
    unittest.main()
