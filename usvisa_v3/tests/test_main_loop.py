"""单实例主循环离线测试：计划等待、资源隔离、状态最终化与退出码。"""
from __future__ import annotations

import io
import json
import os
import shutil
import signal
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

from usvisa_v3.main_loop import InstanceRunner, RuntimeDeps, wait_for_planned_start
from usvisa_v3.releases import CHINA
from usvisa_v3.tests.fakes import (
    FakeAlertSink, FakeCaffeinate, FakeChromeLauncher, FakeEgressProbe, FakeInput,
    FakeLocalClock, FakeMonotonic, FakeRegistry, FakeRelay, FakeResourceFactory,
    FakeServerClock, FakeState, make_config, redactor_for,
)

RELEASE_AT = datetime(2026, 6, 1, 15, 0, 0, tzinfo=CHINA)  # 周一 上海放号


def _read_latest_status(workdir: Path) -> dict:
    runs = sorted((workdir / "runs").iterdir(), key=lambda p: p.name)
    for run in reversed(runs):
        path = run / "status.json"
        if path.exists():
            return json.loads(path.read_text(encoding="utf-8"))
    raise AssertionError("no status.json")


def _read_events(workdir: Path) -> list[dict]:
    runs = sorted((workdir / "runs").iterdir(), key=lambda p: p.name)
    events = []
    for line in (runs[-1] / "events.jsonl").read_text(encoding="utf-8").splitlines():
        if line.strip():
            events.append(json.loads(line))
    return events


class _FakeClockFactory:
    def __init__(self, rf: FakeResourceFactory):
        self.rf = rf

    def from_samples(self, samples, **kwargs):
        self.rf.hit("clock")
        return FakeServerClock.from_samples(samples, **kwargs)


class ScheduledWaitTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="usvisa-v3-loop-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def _build(
        self,
        *,
        mode="worker",
        now,
        start_mode="before_release",
        start_minutes=15,
        manual_start=False,
        heartbeat_seconds=1.0,
        scheduled_wait_interval=0.5,
    ):
        case = Path(tempfile.mkdtemp(prefix="case-", dir=self.tmp))
        pacing = {
            "start_mode": start_mode,
            "manual_start": manual_start,
        }
        if start_mode == "before_release":
            pacing["start_before_release_minutes"] = start_minutes
        cfg, _, _ = make_config(
            case / "cfg", name="inst",
            members=[{"surname_en": "TEST", "given_name_en": "USER"}],
            pacing_updates=pacing,
        )
        workdir = case / "work"
        clock = FakeLocalClock(now)
        rf = FakeResourceFactory()
        deps = RuntimeDeps(
            mono=clock.mono, wall=clock.wall, now_local=clock.now_local,
            now_iso=clock.now_iso, pid=4321, process_create_time=111.0,
            install_signals=False, heartbeat_seconds=heartbeat_seconds,
            scheduled_wait_interval=scheduled_wait_interval,
            state_factory=lambda path, iid: FakeState(),
        )
        resources = {}
        deps.cleanup_owned_chrome_fn = lambda *a, **k: rf.hit("cleanup_chrome") or 0
        deps.cleanup_stale_profiles_fn = lambda *a, **k: rf.hit("cleanup_profiles") or 0
        deps.check_profile_lock_fn = lambda *a, **k: rf.hit("profile_lock") or None
        deps.profile_path_fn = lambda *a, **k: (rf.hit("profile_path"), case / "profile")[1]
        deps.caffeinate_factory = rf.factory("caffeinate", lambda *a, **k: FakeCaffeinate(*a, **k))
        deps.relay_factory = rf.factory("relay", lambda *a, **k: FakeRelay(*a, **k))
        deps.chrome_launcher_factory = rf.factory("chrome", lambda *a, **k: FakeChromeLauncher(*a, **k))
        deps.startup_check_fn = rf.factory("startup_check", None)
        deps.probe_fn = rf.factory("egress_probe", FakeEgressProbe())
        deps.clock_factory = _FakeClockFactory(rf)
        deps.registry_factory = rf.factory("registry", lambda *a, **k: FakeRegistry(*a, **k))
        deps.claim_factory = rf.factory("claim", None)
        deps.release_store_factory = rf.factory("release_store", None)
        deps.monitor_factory = rf.factory("monitor", None)
        deps.guard_factory = rf.factory("guard", None)
        deps.budget_factory = rf.factory("budget", None)
        deps.scheduler_factory = rf.factory("scheduler", None)
        deps.booker_factory = rf.factory("booker", None)
        deps.login_factory = rf.factory("login", None)
        deps.manual_factory = rf.factory("manual", None)
        holder = {"rf": rf, "clock": clock, "case": case, "workdir": workdir,
                  "resources": resources, "triggers": 0}
        alerts = []
        inputs = []
        deps.alerts_factory = lambda iid, **kw: (alerts.append(FakeAlertSink(iid, **kw)),
                                                  alerts[-1])[1]
        def input_factory(mode_, on_command, *, stream=None, log_fn=None):
            inp = FakeInput(mode_, on_command, stream=stream, log_fn=log_fn)
            inputs.append(inp)
            return inp
        deps.input_factory = input_factory
        holder["alerts"] = alerts
        holder["inputs"] = inputs
        logs = []
        def status_factory(path, **kwargs):
            from usvisa_v3.status import StatusPublisher
            pub = StatusPublisher(path, **kwargs)
            holder["status_pub"] = pub
            holder["status_init"] = dict(kwargs)
            holder["initial_status"] = json.loads(Path(path).read_text(encoding="utf-8"))
            return pub
        deps.status_factory = status_factory
        return cfg, deps, clock, holder, case, workdir, rf

    def _run(self, cfg, deps, clock, holder, workdir, mode="worker", on_sleep=None):
        def sleep(seconds):
            clock.sleep(seconds)
            holder["triggers"] += 1
            if holder["triggers"] == 1 and on_sleep is not None:
                on_sleep(holder, clock)
        deps.sleep = sleep
        runner = InstanceRunner(
            cfg, redactor=redactor_for(cfg), instance_id="inst",
            workdir=workdir, active_dir=holder["case"] / "active", mode=mode,
            deps=deps, out=io.StringIO(), err=io.StringIO(),
        )
        holder["runner"] = runner
        rc = runner.run()
        return rc, runner


class WaitForPlannedStartTests(unittest.TestCase):
    def test_wait_for_planned_start_stop_reached_ticks_and_local_wall(self):
        clock = FakeLocalClock(datetime(2026, 6, 1, 14, 44, 50, tzinfo=CHINA))
        planned = datetime(2026, 6, 1, 14, 45, 0, tzinfo=CHINA)
        ticks = []
        sleeps = []
        def sleep(seconds):
            sleeps.append(seconds)
            clock.sleep(seconds)
        reason = wait_for_planned_start(
            planned, now_local=clock.now_local, sleep=sleep,
            on_tick=lambda now: ticks.append(now), interval=0.5)
        self.assertEqual(reason, "reached")
        self.assertGreaterEqual(len(sleeps), 5)
        self.assertTrue(all(0.05 <= s <= 1.0 for s in sleeps))
        self.assertTrue(ticks)
        # 到点立即返回，不再多睡
        self.assertGreaterEqual(clock.now_local(), planned)
        self.assertLess(clock.now_local() - planned, timedelta(seconds=2))
        # should_stop 优先于 reached
        stop_calls = []
        clock2 = FakeLocalClock(planned)
        reason2 = wait_for_planned_start(
            planned, now_local=clock2.now_local,
            sleep=lambda s: self.fail("should not sleep"),
            should_stop=lambda: "stdin_exit",
            on_tick=lambda now: stop_calls.append(now))
        self.assertEqual(reason2, "stdin_exit")
        self.assertEqual(stop_calls, [])
        # on_tick 异常不影响等待
        clock3 = FakeLocalClock(planned - timedelta(seconds=1))
        reason3 = wait_for_planned_start(
            planned, now_local=clock3.now_local, sleep=clock3.sleep,
            on_tick=lambda now: (_ for _ in ()).throw(RuntimeError("tick")), interval=0.05)
        self.assertEqual(reason3, "reached")


class ScheduledWaitTests(ScheduledWaitTestBase):
    def test_start_mode_immediate_no_wait(self):
        now = RELEASE_AT - timedelta(minutes=30)
        cfg, deps, clock, holder, case, workdir, rf = self._build(now=now, start_mode="immediate")
        deps.chrome_available_fn = lambda: (rf.hit("chrome_available"), False)[1]
        rc, _ = self._run(cfg, deps, clock, holder, workdir)
        self.assertEqual(rc, 1)
        self.assertEqual(clock.sleeps, [])
        events = _read_events(workdir)
        kinds = [e["type"] for e in events]
        self.assertNotIn("scheduled_wait_start", kinds)
        self.assertIn("self_check", kinds)
        self.assertEqual(holder["status_init"]["initial_state"], "SELF_CHECK")
        self.assertEqual(holder["status_init"]["step"], "self_check")
        self.assertEqual(holder["status_init"]["start_mode"], "immediate")
        status = _read_latest_status(workdir)
        self.assertEqual(status["exit_code"], 1)
        self.assertEqual(status["exit_reason"], "self_check_failed")
        self.assertEqual(status["failed_stage"], "SELF_CHECK")
        self.assertEqual(status["state"], "STOPPED")
        self.assertEqual(status["relay_alive"], False)
        self.assertEqual(status["chrome_running"], False)

    def test_scheduled_wait_no_resources_started(self):
        now = datetime(2026, 6, 1, 14, 44, 40, tzinfo=CHINA)
        cfg, deps, clock, holder, case, workdir, rf = self._build(now=now)
        deps.chrome_available_fn = lambda: (rf.hit("chrome_available"), False)[1]

        def stop(holder, clock):
            holder["waiting_status"] = json.loads(
                (Path(holder["workdir"]) / "runs").glob("*/status.json").__next__().read_text(encoding="utf-8"))
            holder["inputs"][0].inject("exit")

        rc, _ = self._run(cfg, deps, clock, holder, workdir, on_sleep=stop)
        self.assertEqual(rc, 2)
        self.assertEqual(rf.total(), 0, rf.counts)
        self.assertEqual(rf.counts, {})
        # 等待开始/结束事件
        events = _read_events(workdir)
        kinds = [e["type"] for e in events]
        self.assertEqual(kinds.count("scheduled_wait_start"), 1)
        self.assertEqual(kinds.count("scheduled_wait_end"), 1)
        end = [e for e in events if e["type"] == "scheduled_wait_end"][0]
        self.assertEqual(end["data"]["stopped_reason"], "stdin_exit")
        self.assertEqual(end["data"]["scheduled_release_at"],
                         RELEASE_AT.isoformat(timespec="seconds"))
        self.assertEqual(end["data"]["target_post"], "上海")
        # 未启动任何重资源、未登记、无自检
        for absent in ("self_check", "instance_registered", "registry_error", "done"):
            self.assertNotIn(absent, kinds)
        # 初始状态字段
        init = holder["waiting_status"]
        self.assertEqual(init["state"], "SCHEDULED_WAIT")
        self.assertEqual(init["start_mode"], "before_release")
        self.assertEqual(init["step"], "scheduled_wait")
        self.assertEqual(init["target_post"], "上海")
        self.assertEqual(init["scheduled_start_at"], "2026-06-01T14:45:00+08:00")
        self.assertEqual(init["scheduled_release_at"], "2026-06-01T15:00:00+08:00")
        self.assertEqual(init["next_release_at"], "2026-06-01T15:00:00+08:00")
        self.assertEqual(init["next_release_post"], "上海")
        self.assertIn("计划启动 2026-06-01 14:45:00", init["detail"])
        self.assertIn("距启动", init["detail"])
        self.assertFalse(init["relay_alive"])
        self.assertFalse(init["chrome_running"])
        self.assertFalse(init["caffeinate_ok"])
        self.assertIsNone(init["budget_expires_at"])
        self.assertIsNone(init["lifetime_hard_cap_at"])
        self.assertEqual(init["run_elapsed_seconds"], 0)
        self.assertEqual(init["member_count"], 1)
        self.assertNotIn("members", init)
        # 最终状态
        status = _read_latest_status(workdir)
        self.assertEqual(status["state"], "STOPPED")
        self.assertEqual(status["exit_code"], 2)
        self.assertEqual(status["exit_reason"], "stdin_exit")
        self.assertIsNone(status["failed_stage"])
        self.assertFalse(status["relay_alive"])
        self.assertFalse(status["chrome_running"])
        self.assertIsNone(status["budget_expires_at"])
        self.assertEqual(status["run_elapsed_seconds"], 0)
        # 未创建 profile 目录；锁已释放
        self.assertFalse((case / "profile").exists())
        self.assertEqual(holder["status_pub"]._thread.is_alive(), False)

    def test_scheduled_wait_status_initial_heartbeat(self):
        now = datetime(2026, 6, 1, 14, 44, 59, tzinfo=CHINA)
        cfg, deps, clock, holder, case, workdir, rf = self._build(
            now=now, heartbeat_seconds=0.02)
        deps.chrome_available_fn = lambda: (rf.hit("chrome_available"), False)[1]
        observed = {}

        def probe(holder, clock):
            pub = holder["status_pub"]
            observed["thread_alive"] = pub._thread.is_alive()
            observed["snapshot_state"] = pub.snapshot()["state"]
            self.assertTrue(pub._thread.is_alive())
            pub._thread.join(timeout=0)  # 不等待，仅确认存活
            holder["inputs"][0].inject("exit")

        rc, _ = self._run(cfg, deps, clock, holder, workdir, on_sleep=probe)
        self.assertEqual(rc, 2)
        self.assertTrue(observed.get("thread_alive"))
        self.assertEqual(observed.get("snapshot_state"), "SCHEDULED_WAIT")
        self.assertFalse(holder["status_pub"]._thread.is_alive())

    def test_scheduled_wait_wake_at_planned_start_then_self_check(self):
        now = datetime(2026, 6, 1, 14, 44, 57, tzinfo=CHINA)
        cfg, deps, clock, holder, case, workdir, rf = self._build(now=now)
        seen = {}

        def chrome_avail():
            snap = holder["status_pub"].snapshot()
            seen["state"] = snap["state"]
            seen["step"] = snap["step"]
            seen["now"] = clock.now_local()
            seen["state_detail"] = snap["detail"]
            return False

        deps.chrome_available_fn = chrome_avail
        rc, _ = self._run(cfg, deps, clock, holder, workdir)
        self.assertEqual(rc, 1)
        self.assertGreaterEqual(clock.now_local(), datetime(2026, 6, 1, 14, 45, 0, tzinfo=CHINA))
        self.assertEqual(seen["state"], "SELF_CHECK")
        self.assertEqual(seen["step"], "self_check")
        self.assertTrue(seen["state_detail"].startswith("启动自检"))
        events = _read_events(workdir)
        ends = [e for e in events if e["type"] == "scheduled_wait_end"]
        self.assertEqual(len(ends), 1)
        self.assertGreaterEqual(ends[0]["data"]["late_by_seconds"], 0)
        self.assertEqual(ends[0]["data"]["actual_at"], "2026-06-01T14:45:00+08:00")
        kinds = [e["type"] for e in events]
        self.assertIn("self_check", kinds)
        status = _read_latest_status(workdir)
        self.assertEqual(status["state"], "STOPPED")
        self.assertEqual(status["exit_code"], 1)
        self.assertEqual(status["exit_reason"], "self_check_failed")
        self.assertEqual(status["failed_stage"], "SELF_CHECK")
        self.assertFalse(status["relay_alive"])

    def test_before_release_already_late_skips_wait(self):
        now = datetime(2026, 6, 1, 14, 45, 5, tzinfo=CHINA)
        cfg, deps, clock, holder, case, workdir, rf = self._build(now=now)
        deps.chrome_available_fn = lambda: (rf.hit("chrome_available"), False)[1]
        rc, _ = self._run(cfg, deps, clock, holder, workdir)
        self.assertEqual(rc, 1)
        self.assertEqual(clock.sleeps, [])
        events = _read_events(workdir)
        kinds = [e["type"] for e in events]
        self.assertNotIn("scheduled_wait_start", kinds)
        ends = [e for e in events if e["type"] == "scheduled_wait_end"]
        self.assertEqual(len(ends), 1)
        self.assertGreaterEqual(ends[0]["data"]["late_by_seconds"], 5.0)
        self.assertEqual(holder["status_init"]["initial_state"], "SELF_CHECK")
        self.assertEqual(holder["status_init"]["start_mode"], "before_release")
        self.assertEqual(holder["status_init"]["scheduled_start_at"], "2026-06-01T14:45:00+08:00")

    def test_scheduled_wait_wake_inside_window_fresh_start_retry_budget(self):
        now = datetime(2026, 6, 1, 14, 44, 40, tzinfo=CHINA)
        cfg, deps, clock, holder, case, workdir, rf = self._build(now=now)
        deps.chrome_available_fn = lambda: (rf.hit("chrome_available"), False)[1]
        # 模拟睡过头：从 14:44:40 直接跳到放号窗口内 15:00:10
        jumped = {"done": False}
        orig_sleep = clock.sleep

        def jump_sleep(seconds):
            if not jumped["done"]:
                jumped["done"] = True
                clock.advance((datetime(2026, 6, 1, 15, 0, 10, tzinfo=CHINA) - clock.now_local()).total_seconds())
            else:
                orig_sleep(seconds)

        deps.sleep = jump_sleep
        runner = InstanceRunner(
            cfg, redactor=redactor_for(cfg), instance_id="inst",
            workdir=workdir, active_dir=case / "active", mode="worker",
            deps=deps, out=io.StringIO(), err=io.StringIO(),
        )
        holder["runner"] = runner
        rc = runner.run()
        self.assertEqual(rc, 1)
        events = _read_events(workdir)
        ends = [e for e in events if e["type"] == "scheduled_wait_end"]
        self.assertEqual(len(ends), 1)
        self.assertEqual(ends[0]["data"]["late_by_seconds"], 910.0)
        self.assertEqual(ends[0]["data"]["actual_at"], "2026-06-01T15:00:10+08:00")
        self.assertEqual(holder["status_init"]["initial_state"], "SCHEDULED_WAIT")
        status = _read_latest_status(workdir)
        self.assertEqual(status["exit_reason"], "self_check_failed")
        self.assertEqual(status["failed_stage"], "SELF_CHECK")

    def test_scheduled_wait_wake_after_window_missed_no_catchup(self):
        now = datetime(2026, 6, 1, 14, 44, 40, tzinfo=CHINA)
        cfg, deps, clock, holder, case, workdir, rf = self._build(now=now)
        deps.chrome_available_fn = lambda: (rf.hit("chrome_available"), False)[1]
        jumped = {"done": False}
        orig_sleep = clock.sleep

        def jump_sleep(seconds):
            if not jumped["done"]:
                jumped["done"] = True
                clock.advance((datetime(2026, 6, 1, 15, 5, 0, tzinfo=CHINA) - clock.now_local()).total_seconds())
            else:
                orig_sleep(seconds)

        deps.sleep = jump_sleep
        runner = InstanceRunner(
            cfg, redactor=redactor_for(cfg), instance_id="inst",
            workdir=workdir, active_dir=case / "active", mode="worker",
            deps=deps, out=io.StringIO(), err=io.StringIO(),
        )
        rc = runner.run()
        self.assertEqual(rc, 1)
        events = _read_events(workdir)
        ends = [e for e in events if e["type"] == "scheduled_wait_end"]
        self.assertEqual(len(ends), 1)
        self.assertEqual(ends[0]["data"]["late_by_seconds"], 1200.0)
        self.assertEqual(ends[0]["data"]["actual_at"], "2026-06-01T15:05:00+08:00")
        self.assertEqual(holder["initial_status"]["scheduled_release_at"],
                         "2026-06-01T15:00:00+08:00")

    def test_scheduled_wait_exit_eof_sigint_sigterm_final_status_exit_codes(self):
        cases = [
            ("worker", "exit", 2, "stdin_exit"),
            ("worker", "eof", 2, "stdin_eof"),
            ("worker", signal.SIGINT, 2, "sigint"),
            ("worker", signal.SIGTERM, 2, "sigterm"),
            ("single", signal.SIGINT, 130, "sigint"),
            ("single", signal.SIGTERM, 0, "sigterm"),
        ]
        for index, (mode, action, expected_code, expected_reason) in enumerate(cases):
            with self.subTest(mode=mode, action=action):
                now = datetime(2026, 6, 1, 14, 44, 40, tzinfo=CHINA) + timedelta(seconds=index)
                cfg, deps, clock, holder, case, workdir, rf = self._build(now=now)
                deps.chrome_available_fn = lambda: (rf.hit("chrome_available"), False)[1]

                def trigger(holder, clock, action=action):
                    if action == "exit":
                        holder["inputs"][0].inject("exit")
                    elif action == "eof":
                        holder["inputs"][0].inject("", eof=True)
                    else:
                        holder["runner"]._on_signal(action, None)

                rc, _ = self._run(cfg, deps, clock, holder, workdir, mode=mode,
                                  on_sleep=trigger)
                self.assertEqual(rc, expected_code)
                self.assertEqual(rf.total(), 0, rf.counts)
                status = _read_latest_status(workdir)
                self.assertEqual(status["state"], "STOPPED")
                self.assertEqual(status["exit_code"], expected_code)
                self.assertEqual(status["exit_reason"], expected_reason)
                self.assertIsNone(status["failed_stage"])
                self.assertEqual(status["run_elapsed_seconds"], 0)
                events = _read_events(workdir)
                ends = [e for e in events if e["type"] == "scheduled_wait_end"]
                self.assertEqual(len(ends), 1)
                self.assertEqual(ends[0]["data"]["stopped_reason"], expected_reason)

    def test_scheduled_wait_ignores_other_commands(self):
        now = datetime(2026, 6, 1, 14, 44, 57, tzinfo=CHINA)
        cfg, deps, clock, holder, case, workdir, rf = self._build(now=now)
        deps.chrome_available_fn = lambda: (rf.hit("chrome_available"), False)[1]

        def send_cmds(holder, clock):
            for cmd in ("ack", "recheck", "start", "bogus"):
                holder["inputs"][0].inject(cmd)

        rc, _ = self._run(cfg, deps, clock, holder, workdir, on_sleep=send_cmds)
        # 未被命令打断，等到计划启动后进入自检并因 Chrome 不可用失败
        self.assertEqual(rc, 1)
        self.assertGreaterEqual(clock.now_local(), datetime(2026, 6, 1, 14, 45, 0, tzinfo=CHINA))
        self.assertEqual(holder["alerts"][0].acked, 0)
        events = _read_events(workdir)
        ends = [e for e in events if e["type"] == "scheduled_wait_end"]
        self.assertEqual(len(ends), 1)
        self.assertNotIn("stopped_reason", ends[0]["data"])
        status = _read_latest_status(workdir)
        self.assertEqual(status["exit_reason"], "self_check_failed")

    def test_scheduled_wait_single_enter_ignored(self):
        now = datetime(2026, 6, 1, 14, 44, 58, tzinfo=CHINA)
        cfg, deps, clock, holder, case, workdir, rf = self._build(now=now)
        deps.chrome_available_fn = lambda: (rf.hit("chrome_available"), False)[1]

        def send_enter(holder, clock):
            holder["inputs"][0].inject("enter")

        rc, runner = self._run(cfg, deps, clock, holder, workdir, mode="single",
                               on_sleep=send_enter)
        self.assertEqual(rc, 1)
        self.assertGreaterEqual(clock.now_local(), datetime(2026, 6, 1, 14, 45, 0, tzinfo=CHINA))
        self.assertEqual(holder["alerts"][0].acked, 0)
        self.assertFalse(runner._enter_requested.is_set())
        ends = [e for e in _read_events(workdir) if e["type"] == "scheduled_wait_end"]
        self.assertEqual(len(ends), 1)
        self.assertNotIn("stopped_reason", ends[0]["data"])
        self.assertEqual(_read_latest_status(workdir)["exit_reason"], "self_check_failed")

    def test_scheduled_wait_manual_start_coexist(self):
        now = datetime(2026, 6, 1, 14, 44, 58, tzinfo=CHINA)
        cfg, deps, clock, holder, case, workdir, rf = self._build(now=now, manual_start=True)
        self.assertTrue(cfg.manual_start)
        deps.chrome_available_fn = lambda: (rf.hit("chrome_available"), False)[1]

        def send_start(holder, clock):
            holder["inputs"][0].inject("start")
            holder["inputs"][0].inject("recheck")

        rc, _ = self._run(cfg, deps, clock, holder, workdir, on_sleep=send_start)
        self.assertEqual(rc, 1)
        self.assertGreaterEqual(clock.now_local(), datetime(2026, 6, 1, 14, 45, 0, tzinfo=CHINA))
        self.assertEqual(holder["status_init"]["start_mode"], "before_release")

    def test_scheduled_wait_after_wait_t_uses_relay_clock_not_local(self):
        # 计划等待阶段只依赖本地墙钟 now_local，不构造 Relay/Clock；
        # 到点后的阶段才初始化资源（此处用 chrome_available_fn 截断验证顺序）
        now = datetime(2026, 6, 1, 14, 44, 58, tzinfo=CHINA)
        cfg, deps, clock, holder, case, workdir, rf = self._build(now=now)
        order = []

        def chrome_avail():
            order.append((holder["runner"]._clock, holder["runner"]._relay))
            return False

        deps.chrome_available_fn = chrome_avail
        rc, _ = self._run(cfg, deps, clock, holder, workdir)
        self.assertEqual(rc, 1)
        self.assertEqual(order, [(None, None)])
        self.assertEqual(rf.counts, {})

    def test_scheduled_wait_sleep_local_wall_clock(self):
        now = datetime(2026, 6, 1, 14, 44, 58, tzinfo=CHINA)
        cfg, deps, clock, holder, case, workdir, rf = self._build(now=now)
        deps.chrome_available_fn = lambda: (rf.hit("chrome_available"), False)[1]
        rc, _ = self._run(cfg, deps, clock, holder, workdir)
        self.assertEqual(rc, 1)
        self.assertGreaterEqual(len(clock.sleeps), 2)
        self.assertTrue(all(s <= 1.0 for s in clock.sleeps))
        self.assertEqual(sum(clock.sleeps), 2.0)
        # 状态 detail 倒计时随等待更新
        events = [e for e in _read_events(workdir) if e["type"] == "scheduled_wait_end"]
        self.assertEqual(events[0]["data"]["actual_at"], "2026-06-01T14:45:00+08:00")


class _WatchScheduler:
    def __init__(self):
        self.screening = SimpleNamespace(skipped_days=set(), observed_months=set())
        self.started = []
        self.wait_action = SimpleNamespace(name="wait", reason="not_due", detail="守候中",
                                           post="", release_at="", release=None)

    def rule_for(self, post):
        return SimpleNamespace(post=post)

    def mark_watch_start(self, sample, *, now_lb, now_mono):
        self.started.append((sample, now_mono))
        return None

    def check_planned_release(self, planned, now_lb, now):
        return None

    def due_action(self, now_lb, now, *, pending_intent=False, night=False):
        return self.wait_action


class _WatchPage:
    def __init__(self, sample):
        self.sample = sample
        self.inspect_calls = 0
        self.text = "无法识别的日历页面"
        self.shot = b"\x89PNG-fake"

    def inspect_calendar(self, action, rule, **kwargs):
        self.inspect_calls += 1
        return self.sample

    def page_text(self):
        return self.text

    def screenshot(self, full=False):
        return self.shot


class _WatchEvidence:
    def __init__(self):
        self.pages = {}
        self.shots = {}
        self.logs = []
        self.events = []

    def log(self, level, message):
        self.logs.append((level, message))

    def event(self, kind, data=None, mono=None):
        self.events.append((kind, data))

    def write_page(self, name, text):
        self.pages[name] = text

    def write_screenshot(self, name, data):
        self.shots[name] = data


class WatchdogTests(ScheduledWaitTestBase):
    def _watch_runner(self, *, sample, mono, sleep_step=5.0):
        cfg, _, _ = make_config(self.tmp / "watch-cfg", name="inst")
        deps = RuntimeDeps(
            mono=mono, sleep=lambda s: mono.advance(s), install_signals=False,
            watch_sleep=sleep_step, poll_sleep=0.0,
        )
        runner = InstanceRunner(
            cfg, redactor=redactor_for(cfg), instance_id="inst",
            workdir=self.tmp / "watch-work", active_dir=self.tmp / "watch-active",
            mode="worker", deps=deps, out=io.StringIO(), err=io.StringIO(),
        )
        runner._scheduler = _WatchScheduler()
        runner._page = _WatchPage(sample)
        runner._evidence = _WatchEvidence()
        runner._state = SimpleNamespace(data={"route_state": {}, "pending_intent": None})
        runner._clock = SimpleNamespace(now_lb=lambda: datetime(2026, 6, 1, 14, 0, 0, tzinfo=CHINA))
        runner._status = None
        runner._guards_tick = lambda now: None
        runner._refresh_status = lambda: None
        return runner

    def test_unrecognized_watchdog_60s(self):
        from usvisa_v3.main_loop import _PauseReq
        mono = FakeMonotonic(1000.0)
        runner = self._watch_runner(sample={"kind": "unrecognized_calendar"}, mono=mono)
        with self.assertRaises(_PauseReq) as cm:
            runner._step_watch({})
        req = cm.exception
        self.assertEqual(req.reason, "page_unrecognized")
        self.assertEqual(req.policy, "ENTER_RECHECK")
        self.assertEqual(req.failed_stage, "RUNNING")
        self.assertEqual(req.level, "strong")
        self.assertGreater(mono.value, 1060.0)
        self.assertEqual(runner._page.inspect_calls, 1)
        self.assertEqual(runner._evidence.pages.get("page-unrecognized.txt"),
                         "无法识别的日历页面")
        self.assertEqual(runner._evidence.shots.get("page-unrecognized.png"),
                         b"\x89PNG-fake")

    def test_unrecognized_watchdog_progress_reset_and_none_chain(self):
        from usvisa_v3.main_loop import _PauseReq
        mono = FakeMonotonic(1000.0)
        runner = self._watch_runner(sample=None, mono=mono)
        update = runner._watch_progress_update
        pause = runner._watch_progress_pause
        update({"kind": "loading"}, 1000.0)
        self.assertIsNone(pause(1060.0))
        # 筛选进度变化视为进展，重置 60 秒计时
        runner._scheduler.screening.skipped_days.add("2027-01-01")
        update({"kind": "loading"}, 1020.0)
        self.assertIsNone(pause(1080.0))
        self.assertIsInstance(pause(1080.5), _PauseReq)
        # 识别到正常样本立即清零
        update({"kind": "calendar"}, 1100.0)
        self.assertIsNone(pause(2000.0))
        # 连续 None 同样计入看门狗
        update(None, 2000.0)
        self.assertIsNone(pause(2060.0))
        self.assertIsInstance(pause(2060.5), _PauseReq)

    def test_watch_recognized_sample_does_not_trigger_watchdog(self):
        mono = FakeMonotonic(1000.0)
        runner = self._watch_runner(sample={"kind": "calendar"}, mono=mono, sleep_step=70.0)
        calls = []

        def stop_sleep(seconds):
            calls.append(seconds)
            mono.advance(seconds)
            if len(calls) >= 2:
                raise RuntimeError("stop-test")

        runner.deps.sleep = stop_sleep
        with self.assertRaises(RuntimeError) as cm:
            runner._step_watch({})
        self.assertEqual(str(cm.exception), "stop-test")
        self.assertEqual(runner._progress_key, None)
        self.assertEqual(runner._progress_since_mono, None)
        self.assertEqual(runner._evidence.pages, {})
        self.assertEqual(len(calls), 2)


class FinalizeAndEntryTests(ScheduledWaitTestBase):
    def test_status_finalize_failure_finally_fallback(self):
        now = datetime(2026, 6, 1, 14, 44, 40, tzinfo=CHINA)
        cfg, deps, clock, holder, case, workdir, rf = self._build(now=now)
        from usvisa_v3.tests.fakes import FakePublisherSink

        def status_factory(path, **kwargs):
            return FakePublisherSink(path, fail_on_finalize=True, **kwargs)

        deps.status_factory = status_factory
        deps.chrome_available_fn = lambda: False

        def stop(holder, clock):
            holder["inputs"][0].inject("exit")

        rc, _ = self._run(cfg, deps, clock, holder, workdir, on_sleep=stop)
        self.assertEqual(rc, 2)
        status_path = sorted((workdir / "runs").glob("*/status.json"))[-1]
        status = json.loads(status_path.read_text(encoding="utf-8"))
        self.assertEqual(status["exit_code"], 2)
        self.assertEqual(status["exit_reason"], "stdin_exit")
        self.assertEqual(status["state"], "STOPPED")
        self.assertIsNone(status["failed_stage"])
        self.assertTrue(status.get("updated_at"))
        self.assertTrue(status.get("instance_id"))
        log_path = status_path.parent / "run.log"
        self.assertIn("status_finalize_failed: OSError", log_path.read_text(encoding="utf-8"))
        # 兜底文件权限 600
        import stat
        self.assertEqual(stat.S_IMODE(os.stat(status_path).st_mode), 0o600)

    def test_worker_finalize_status_all_exit_paths(self):
        from unittest import mock
        from usvisa_v3.evidence import RunEvidence
        from usvisa_v3.main_loop import _Result
        from usvisa_v3.tests.fakes import FakePublisherSink

        results = [
            _Result(0, "done", None, "DONE", None),
            _Result(1, "self_check_failed", "SELF_CHECK", "STOPPED", "启动自检失败"),
            _Result(1, "first_screen_blocked", "FIRST_SCREEN", "STOPPED", "首屏被拒"),
            _Result(1, "registry_conflict", "REGISTRY", "STOPPED", "冲突"),
            _Result(2, "stdin_exit", None, "STOPPED", None),
            _Result(2, "stdin_eof", None, "STOPPED", None),
            _Result(2, "paused_exit", None, "STOPPED", "等待人工"),
            _Result(130, "sigint", None, "STOPPED", None),
            _Result(1, "budget_expired", "BUDGET", "STOPPED", "预算到期"),
            _Result(1, "unexpected_error", "RUNNING", "STOPPED", "RuntimeError"),
        ]
        for index, result in enumerate(results):
            with self.subTest(exit_code=result.exit_code, reason=result.exit_reason):
                cfg, _, _ = make_config(
                    self.tmp / f"final-{index}" / "cfg", name="inst",
                    pacing_updates={"start_mode": "immediate"},
                )
                workdir = self.tmp / f"final-{index}" / "work"
                sinks = {}

                def fake_run_session(self, result=result, sinks=sinks):
                    self._state = FakeState()
                    self._evidence = RunEvidence(self.layout, f"run-{index}", "inst", self.redactor)
                    sink = FakePublisherSink(self._evidence.status_path,
                                             run_id=f"run-{index}", instance_id="inst")
                    sinks["sink"] = sink
                    self._status = sink
                    self._alerts = FakeAlertSink("inst")
                    return result

                runner = InstanceRunner(
                    cfg, redactor=redactor_for(cfg), instance_id="inst",
                    workdir=workdir, active_dir=self.tmp / f"final-{index}" / "active",
                    mode="worker", deps=RuntimeDeps(install_signals=False, state_factory=lambda p, i: FakeState()),
                    out=io.StringIO(), err=io.StringIO(),
                )
                with mock.patch.object(InstanceRunner, "_run_session", fake_run_session):
                    rc = runner.run()
                self.assertEqual(rc, result.exit_code)
                sink = sinks["sink"]
                self.assertTrue(sink.finalized)
                finals = [c.data for c in sink.calls if c.kind == "finalize"]
                self.assertEqual(len(finals), 1)
                self.assertEqual(finals[0]["exit_code"], result.exit_code)
                self.assertEqual(finals[0]["exit_reason"], result.exit_reason)
                self.assertEqual(finals[0]["failed_stage"], result.failed_stage)
                self.assertEqual(finals[0]["state"], result.exit_state)
                self.assertEqual(finals[0]["last_error"], result.last_error)
                self.assertTrue(sink.snapshot()["exit_code"] == result.exit_code)

    def test_run_worker_and_run_single_entry_errors(self):
        from usvisa_v3.main_loop import run_single, run_worker
        from usvisa_v3.instances import find_instance
        out, err = io.StringIO(), io.StringIO()
        rc = run_worker(self.tmp / "missing.json", "a", self.tmp / "active",
                        deps=RuntimeDeps(install_signals=False), out=out, err=err)
        self.assertEqual(rc, 1)
        self.assertIn("[a] 实例配置错误: MasterConfigError", err.getvalue())
        self.assertEqual(out.getvalue(), "")
        # 有效主配置 + 启用实例但配置损坏
        make_config(self.tmp, name="bad", members=[{"surname_en": "BAD", "given_name_en": "ONE"}])
        (self.tmp / "bad.config.json").write_text("{broken", encoding="utf-8")
        os.chmod(self.tmp / "bad.config.json", 0o600)
        master = self.tmp / "instances.json"
        master.write_text(json.dumps({"version": 1, "instances": [
            {"id": "bad", "enabled": True, "config": "bad.config.json",
             "secrets": "bad.secrets.env", "workdir": "work/bad"},
        ]}), encoding="utf-8")
        os.chmod(master, 0o600)
        err2 = io.StringIO()
        rc2 = run_worker(master, "bad", self.tmp / "active",
                         deps=RuntimeDeps(install_signals=False), err=err2,
                         out=io.StringIO())
        self.assertEqual(rc2, 1)
        self.assertIn("[bad] 配置/凭据校验失败: ConfigError", err2.getvalue())
        err3 = io.StringIO()
        rc3 = run_single(self.tmp / "none.config.json", self.tmp / "none.secrets.env",
                         self.tmp / "work", self.tmp / "active",
                         deps=RuntimeDeps(install_signals=False), out=io.StringIO(), err=err3)
        self.assertEqual(rc3, 1)
        self.assertIn("[default] 配置/凭据校验失败: ConfigError", err3.getvalue())

    def test_run_single_done_state_exits_zero_no_resources(self):
        from usvisa_v3.main_loop import run_single
        from usvisa_v3.state import PersistentState
        cfg, config_path, secrets_path = make_config(
            self.tmp / "done", name="done-cfg", instance_id="default",
            pacing_updates={"start_mode": "immediate"},
        )
        workdir = self.tmp / "done" / "work"
        state = PersistentState.load(workdir / "state" / "state.json", "default")
        state.data["phase"] = "done"
        state.save()
        rf = FakeResourceFactory()
        deps = RuntimeDeps(
            load_config_fn=lambda *a, **k: cfg,
            lock_factory=rf.factory("lock", lambda path: _DummyLock()),
            install_signals=False,
        )
        out, err = io.StringIO(), io.StringIO()
        rc = run_single(config_path, secrets_path, workdir, self.tmp / "done" / "active",
                        deps=deps, out=out, err=err)
        self.assertEqual(rc, 0)
        self.assertEqual(rf.total(), 0)
        self.assertIn("已完成（约上即停）", out.getvalue())

    def test_run_single_lock_conflict_returns_one(self):
        from usvisa_v3.main_loop import run_single
        cfg, config_path, secrets_path = make_config(
            self.tmp / "locked", name="cfg", instance_id="default",
        )
        workdir = self.tmp / "locked" / "work"

        class BusyLock:
            def __init__(self, path):
                pass

            def acquire(self):
                raise RuntimeError("busy")

            def release(self):
                pass

        deps = RuntimeDeps(load_config_fn=lambda *a, **k: cfg,
                           lock_factory=BusyLock, install_signals=False)
        err = io.StringIO()
        rc = run_single(config_path, secrets_path, workdir, self.tmp / "locked" / "active",
                        deps=deps, out=io.StringIO(), err=err)
        self.assertEqual(rc, 1)
        self.assertIn("本实例正在运行", err.getvalue())


class ResolveFallbackTests(unittest.TestCase):
    def test_resolve_returns_original_for_unimported_names(self):
        from usvisa_v3 import browser, main_loop
        # 回归：未在模块顶部 import 的 _ORIGINALS 键曾使 _resolve 返回 None，
        # 导致 SELF_CHECK 第 4 步误报 Chrome 不可用
        self.assertIs(main_loop._resolve("chrome_available"), browser.chrome_available)
        self.assertTrue(callable(main_loop._resolve("probe_egress")))


class UnifiedWindowAndCheckNowTests(unittest.TestCase):
    def test_format_check_result_and_check_now_command(self):
        import threading
        from types import SimpleNamespace
        from usvisa_v3.main_loop import InstanceRunner
        runner = InstanceRunner.__new__(InstanceRunner)
        runner.mode = "worker"
        runner._stop_flag = threading.Event()
        runner._stop_kind = ""
        runner._recheck_requested = threading.Event()
        runner._start_requested = threading.Event()
        runner._check_now_requested = threading.Event()
        runner._alerts = None
        runner._in_scheduled_wait = lambda: False
        runner._emit = lambda *a, **k: None
        runner._page = SimpleNamespace(last_dialog={"type": "alert", "message": "目前无法加载可预约日期。错误代码 PSE0501。"})
        self.assertEqual(runner._format_check_result({"kind": "empty"}), "无可用时段")
        self.assertEqual(runner._format_check_result({"kind": "calendar", "dates": ["2027-02-10"]}),
                         "发现 1 个可约日期（最早 2027-02-10）")
        self.assertEqual(runner._format_check_result({"kind": "calendar", "dates": []}),
                         "官网接口异常（PSE0501）")
        runner._on_command("check_now")
        self.assertTrue(runner._check_now_requested.is_set())

    def test_in_release_guard_window_phases(self):
        from datetime import timezone
        from types import SimpleNamespace
        from usvisa_v3.main_loop import InstanceRunner
        runner = InstanceRunner.__new__(InstanceRunner)
        runner._scheduler = SimpleNamespace(approaching=lambda now: None)
        runner.cfg = SimpleNamespace(
            posts=("上海",),
            release_overrides={},
            pacing=SimpleNamespace(ready_lead_minutes=10, post_release_grace_minutes=5,
                                   release_window_seconds=30),
        )
        # 上海每周一 15:00（2027-01-04 是周一）
        tz = timezone(timedelta(hours=8))
        # 放号前 20 分钟 -> too_early
        self.assertEqual(runner._in_release_guard_window(datetime(2027, 1, 4, 14, 40, tzinfo=tz)),
                         (False, "too_early"))
        # 放号前 8 分钟 -> in_window
        self.assertEqual(runner._in_release_guard_window(datetime(2027, 1, 4, 14, 52, tzinfo=tz)),
                         (True, "in_window"))
        # 放号后 3 分钟 -> in_window
        self.assertEqual(runner._in_release_guard_window(datetime(2027, 1, 4, 15, 3, tzinfo=tz)),
                         (True, "in_window"))
        # 放号后 10 分钟 -> post_release_ended
        self.assertEqual(runner._in_release_guard_window(datetime(2027, 1, 4, 15, 10, tzinfo=tz)),
                         (False, "post_release_ended"))


class _DummyLock:
    def __init__(self):
        self.acquired = False
        self.released = False

    def acquire(self):
        self.acquired = True

    def release(self):
        self.released = True


if __name__ == "__main__":
    unittest.main()
