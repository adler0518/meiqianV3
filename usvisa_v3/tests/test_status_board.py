"""只读状态台与状态视图测试（对应 §19.2 #39~#42 中状态台部分）。"""
from __future__ import annotations

import contextlib
import http.client
import io
import json
import os
import re
import shutil
import socket
import stat
import tempfile
import threading
import time
import unittest
from datetime import datetime
from pathlib import Path

from usvisa_v3 import cli, status_board
from usvisa_v3.tests.fakes import FakeAlertSink, FakeProcesses

NOW = 1_800_000_000.0
PCT = 1_700_000_000.0
PID = 4242
PROC = FakeProcesses({PID: {"create_time": PCT}})


def iso_at(ts: float) -> str:
    return datetime.fromtimestamp(ts).astimezone().isoformat(timespec="seconds")


def base_raw(state: str = "WATCH", **overrides) -> dict:
    raw = {
        "version": 1,
        "run_id": "20261230-120000",
        "instance_id": "default",
        "pid": PID,
        "process_create_time": PCT,
        "started_at": iso_at(NOW - 30),
        "updated_at": iso_at(NOW),
        "state": state,
        "step": "watch",
        "detail": "守候中",
        "start_mode": "immediate",
        "posts": ["上海"],
        "target_post": "上海",
        "member_count": 2,
    }
    raw.update(overrides)
    return raw


def write_status(workdir: Path, raw, run: str = "20261230-120000") -> Path:
    run_dir = Path(workdir) / "runs" / run
    run_dir.mkdir(parents=True, exist_ok=True)
    path = run_dir / "status.json"
    if isinstance(raw, str):
        path.write_text(raw, encoding="utf-8")
    else:
        path.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")
    os.chmod(path, 0o600)
    return path


def write_master(base: Path, entries: list[dict], name: str = "instances.json") -> Path:
    path = base / name
    path.write_text(json.dumps({"version": 1, "instances": entries}, ensure_ascii=False),
                    encoding="utf-8")
    os.chmod(path, 0o600)
    return path


def snapshot_tree(root: Path) -> dict:
    result = {}
    if not root.exists():
        return result
    for path in sorted(root.rglob("*")):
        st = path.lstat()
        data = path.read_bytes() if path.is_file() and not path.is_symlink() else None
        result[str(path.relative_to(root))] = (
            stat.S_IFMT(st.st_mode), stat.S_IMODE(st.st_mode), data, st.st_mtime_ns,
        )
    return result


class CaptureStream:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._chunks: list[str] = []
        self.event = threading.Event()

    def write(self, text: str) -> int:
        with self._lock:
            self._chunks.append(text)
            if "127.0.0.1:" in "".join(self._chunks):
                self.event.set()
        return len(text)

    def flush(self) -> None:
        return None

    def text(self) -> str:
        with self._lock:
            return "".join(self._chunks)


class RunningServer:
    def __init__(self, provider):
        self.server = status_board.create_http_server(provider, port=0)
        self.port = int(self.server.server_address[1])
        self.host = str(self.server.server_address[0])
        self.thread = threading.Thread(
            target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self.thread.start()

    def request(self, method: str, path: str, body: bytes | None = None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            conn.request(method, path, body=body)
            resp = conn.getresponse()
            data = resp.read()
            headers = {key.lower(): value for key, value in resp.getheaders()}
            return resp.status, headers, data
        finally:
            conn.close()

    def close(self) -> None:
        try:
            self.server.shutdown()
        except Exception:
            pass
        try:
            self.server.server_close()
        except Exception:
            pass
        self.thread.join(timeout=5)

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False


class StatusBoardTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="usvisa-status-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.active = self.tmp / "active"
        self.active.mkdir(mode=0o700)

    def view(self, raw, *, instance_id="default", now=NOW, proc=None, claims=None,
             evidence_dir=None, unreadable=False):
        return status_board.derive_view(
            raw, instance_id=instance_id, workdir=self.tmp, now=now,
            proc_factory=PROC if proc is None else proc, active_claims=claims,
            evidence_dir=evidence_dir, unreadable=unreadable)


class StatusViewMappingTests(StatusBoardTestBase):
    def test_status_board_maps_all_states(self):
        cases = [
            ("SCHEDULED_WAIT", "计划等待启动", {}),
            ("SELF_CHECK", "启动自检", {}),
            ("FIRST_SCREEN", "首屏", {}),
            ("LOGIN", "登录", {}),
            ("RECOVERY", "恢复核对", {}),
            ("READY_CHECK", "正常守候", {}),
            ("WATCH", "正常守候", {}),
            ("FAST_READ", "放号窗口找号", {}),
            ("HIT", "放号窗口提交", {}),
            ("SUBMITTING", "放号窗口提交", {}),
            ("VERIFYING", "放号窗口核对", {}),
            ("WAITING_START", "等待手动 `start`", {}),
            ("MANUAL_WAIT", "需要你处理", {"manual_reason": "需要完成人机验证"}),
            ("PAUSED", "已暂停", {}),
            ("DONE", "已成功", {"exit_code": 0, "exit_reason": "done"}),
            ("STOPPED", "已安全退出", {"exit_code": 2, "exit_reason": "paused_exit"}),
            ("STOPPED", "已安全退出", {"exit_code": 130, "exit_reason": "sigint"}),
            ("STOPPED", "启动失败", {"exit_code": 1, "failed_stage": "SELF_CHECK"}),
            ("STOPPED", "启动失败", {"exit_code": 1, "failed_stage": "REGISTRY"}),
            ("STOPPED", "启动失败", {"exit_code": 1, "failed_stage": "FIRST_SCREEN"}),
            ("STOPPED", "启动失败", {"exit_code": 1, "failed_stage": "LOGIN"}),
            ("STOPPED", "异常退出", {"exit_code": 1, "failed_stage": "RUNNING"}),
            ("STOPPED", "异常退出", {"exit_code": 1, "failed_stage": "BUDGET"}),
            ("STOPPED", "异常退出", {"exit_code": 1, "failed_stage": None}),
        ]
        for state, expected, extra in cases:
            with self.subTest(state=state, expected=expected, extra=extra):
                view = self.view(base_raw(state, **extra))
                self.assertEqual(view["state_display"], expected)
                self.assertEqual(set(view), set(status_board.VIEW_FIELDS))

    def test_status_board_exit_codes_zero_and_one(self):
        done = self.view(base_raw("DONE", exit_code=0, exit_reason="done", failed_stage=None))
        self.assertEqual(done["state_display"], "已成功")
        self.assertEqual(done["exit_code"], 0)
        self.assertEqual(done["exit_reason"], "done")
        stop_zero = self.view(base_raw("STOPPED", exit_code=0, exit_reason="sigterm"))
        self.assertEqual(stop_zero["state_display"], "已安全退出")
        for code in (2, 130):
            view = self.view(base_raw("STOPPED", exit_code=code, exit_reason="paused_exit"))
            self.assertEqual(view["state_display"], "已安全退出")
        for stage in ("SELF_CHECK", "REGISTRY", "FIRST_SCREEN", "LOGIN"):
            view = self.view(base_raw("STOPPED", exit_code=1, failed_stage=stage))
            self.assertEqual(view["state_display"], "启动失败")
            self.assertEqual(view["failed_stage"], stage)
        for stage in ("RUNNING", "BUDGET", None, "OTHER"):
            view = self.view(base_raw("STOPPED", exit_code=1, failed_stage=stage))
            self.assertEqual(view["state_display"], "异常退出")
        paused_fail = self.view(base_raw("PAUSED", exit_code=1, failed_stage=None))
        self.assertEqual(paused_fail["state_display"], "异常退出")
        invalid_code = self.view(base_raw("WATCH", exit_code="2", updated_at=None))
        self.assertIsNone(invalid_code["exit_code"])
        self.assertEqual(invalid_code["state_display"], "失联/异常退出")
        self.assertEqual(self.view(base_raw("DONE")).get("exit_code"), None)

    def test_status_board_unstarted_unreadable_and_unknown(self):
        unstarted = self.view(None)
        self.assertEqual(unstarted["state_display"], "未启动")
        self.assertFalse(unstarted["worker_alive"])
        self.assertIsNone(unstarted["heartbeat_age_seconds"])
        self.assertIsNone(unstarted["budget_state"])
        self.assertEqual(unstarted["member_count"], 0)
        unreadable = self.view(None, unreadable=True)
        self.assertEqual(unreadable["state_display"], "状态不可读")
        self.assertIsNone(unreadable["evidence_dir"])
        unknown = self.view(base_raw("CUSTOM_STAGE"))
        self.assertEqual(unknown["state_display"], "CUSTOM_STAGE")
        self.assertEqual(self.view(base_raw("")).get("state_display"), "未知")

    def test_status_board_countdown_budget_wait_not_started(self):
        raw = base_raw(
            "SCHEDULED_WAIT",
            scheduled_start_at=iso_at(NOW + 125),
            scheduled_release_at=iso_at(NOW + 600),
            next_release_at=iso_at(NOW + 50),
            release_at=iso_at(NOW + 30),
            budget_state="normal",
            budget_expires_at=iso_at(NOW + 1000),
            relay_alive=True,
            chrome_running=True,
            chrome_pid=555,
            egress_ip="203.0.113.9",
            egress_state="fresh",
            egress_checked_at=iso_at(NOW),
            egress_valid_until=iso_at(NOW + 500),
            initial_egress_ip="203.0.113.9",
            expected_egress_ip="203.0.113.9",
            egress_country="us",
            run_elapsed_seconds=99,
            lifetime_hard_cap_at=iso_at(NOW + 900),
            caffeinate_pid=777,
            caffeinate_ok=True,
        )
        claims = [{"instance_id": "default", "pid": PID, "process_create_time": PCT}]
        view = self.view(raw, claims=claims)
        self.assertEqual(view["countdown_seconds"], 125)
        self.assertEqual(view["budget_state"], "未开始")
        self.assertIsNone(view["budget_expires_at"])
        self.assertIsNone(view["budget_remaining_seconds"])
        self.assertFalse(view["relay_alive"])
        self.assertFalse(view["chrome_running"])
        self.assertIsNone(view["chrome_pid"])
        self.assertIsNone(view["egress_ip"])
        self.assertIsNone(view["egress_state"])
        self.assertIsNone(view["egress_checked_at"])
        self.assertIsNone(view["egress_valid_until"])
        self.assertIsNone(view["initial_egress_ip"])
        self.assertIsNone(view["expected_egress_ip"])
        self.assertIsNone(view["egress_country"])
        self.assertFalse(view["active_registered"])
        self.assertEqual(view["run_elapsed_seconds"], 0)
        self.assertIsNone(view["lifetime_hard_cap_at"])
        self.assertIsNone(view["caffeinate_pid"])
        self.assertEqual(view["scheduled_start_at"], iso_at(NOW + 125))
        self.assertEqual(view["scheduled_release_at"], iso_at(NOW + 600))

    def test_status_board_countdown_budget_normal_extended_expired(self):
        normal = self.view(base_raw(
            "WATCH", next_release_at=iso_at(NOW + 300), release_at=iso_at(NOW + 200),
            budget_expires_at=iso_at(NOW + 1800), budget_state="normal",
        ))
        self.assertEqual(normal["countdown_seconds"], 300)
        self.assertEqual(normal["budget_state"], "正常")
        self.assertEqual(normal["budget_remaining_seconds"], 1800)
        self.assertEqual(normal["budget_expires_at"], iso_at(NOW + 1800))

        extended = self.view(base_raw(
            "WATCH", next_release_at=None, release_at=iso_at(NOW + 200),
            budget_expires_at=iso_at(NOW + 100), budget_state="extended",
        ))
        self.assertEqual(extended["countdown_seconds"], 200)
        self.assertEqual(extended["budget_state"], "已延期")
        self.assertEqual(extended["budget_remaining_seconds"], 100)

        fallback = self.view(base_raw(
            "WATCH", next_release_at=None, release_at=None,
            scheduled_start_at=iso_at(NOW + 40),
            budget_expires_at=iso_at(NOW - 1), budget_state="normal",
        ))
        self.assertEqual(fallback["countdown_seconds"], 40)
        self.assertEqual(fallback["budget_state"], "已到期")
        self.assertEqual(fallback["budget_remaining_seconds"], 0)

        past = self.view(base_raw("WATCH", next_release_at=iso_at(NOW - 30)))
        self.assertEqual(past["countdown_seconds"], 0)
        no_budget = self.view(base_raw("WATCH", budget_state=None, budget_expires_at=None))
        self.assertIsNone(no_budget["budget_state"])
        raw_budget = self.view(base_raw("WATCH", budget_state="extended", budget_expires_at=None))
        self.assertEqual(raw_budget["budget_state"], "extended")

    def test_status_board_manual_and_flags(self):
        raw = base_raw(
            "MANUAL_WAIT", manual_reason="人机验证未通过", manual_since=iso_at(NOW - 75),
            intent_pending=True, last_error="network error",
            release_retry_used=True, release_retry_ok=True, release_retry_failed=False,
            late_recovered=True, missed_release_at=iso_at(NOW - 20),
            missed_releases=[{"post": "上海", "release_at": iso_at(NOW - 20),
                              "missed_at": iso_at(NOW - 10), "extra": "drop"}],
            evidence_dir="/tmp/ev", release_at=iso_at(NOW - 20),
        )
        view = self.view(raw, evidence_dir="/tmp/ev-run")
        self.assertTrue(view["manual_required"])
        self.assertEqual(view["manual_reason"], "人机验证未通过")
        self.assertEqual(view["manual_wait_seconds"], 75)
        self.assertTrue(view["intent_pending"])
        self.assertTrue(view["release_retry_used"])
        self.assertTrue(view["release_retry_ok"])
        self.assertFalse(view["release_retry_failed"])
        self.assertTrue(view["late_recovered"])
        self.assertEqual(view["evidence_dir"], "/tmp/ev-run")
        self.assertEqual(view["missed_releases"],
                         [{"post": "上海", "release_at": iso_at(NOW - 20),
                           "missed_at": iso_at(NOW - 10)}])
        self.assertTrue(self.view(base_raw("MANUAL_WAIT", manual_reason=None))["manual_required"])
        self.assertFalse(self.view(base_raw("MANUAL_WAIT", manual_reason=None))["manual_reason"])
        self.assertTrue(self.view(base_raw("WATCH", manual_reason="x"))["manual_required"])
        self.assertFalse(self.view(base_raw("WATCH"))["manual_required"])

    def test_status_board_active_registration(self):
        matching = [{"instance_id": "default", "pid": PID, "process_create_time": PCT}]
        view = self.view(base_raw("WATCH"), claims=matching)
        self.assertTrue(view["active_registered"])
        mismatched_name = [{"instance_id": "other", "pid": PID, "process_create_time": PCT}]
        self.assertFalse(self.view(base_raw("WATCH"), claims=mismatched_name)["active_registered"])
        mismatched_ct = [{"instance_id": "default", "pid": PID,
                          "process_create_time": PCT + 2.0}]
        self.assertFalse(self.view(base_raw("WATCH"), claims=mismatched_ct)["active_registered"])
        within = [{"instance_id": "default", "pid": PID,
                   "process_create_time": PCT + 0.8}]
        self.assertTrue(self.view(base_raw("WATCH"), claims=within)["active_registered"])
        self.assertFalse(self.view(base_raw("WATCH"), claims=[]).get("active_registered"))
        self.assertFalse(self.view(base_raw("SCHEDULED_WAIT"), claims=matching)["active_registered"])
        no_pid = self.view(base_raw("WATCH", pid=None), claims=matching)
        self.assertFalse(no_pid["active_registered"])

    def test_status_board_route_reschedule_probe_clock_fields(self):
        raw = base_raw(
            "WATCH", route="interview", route_verified=True,
            reschedule={"enabled": True, "reschedules_remaining": 2, "min_advance_days": 7,
                        "max_date": "2027-03-01", "secret": "LEAK"},
            probe_warnings=["P-4 模板缺失", 123],
            clock_offset_ms=12.5, clock_uncertainty_ms=30.0,
            caffeinate_ok=True, night_rest_active=True,
            highlight={"date": "2027-01-12", "time_slot": "08:45", "kind": "hit",
                       "text": "命中", "secret": "LEAK"},
        )
        view = self.view(raw)
        self.assertEqual(view["route"], "interview")
        self.assertTrue(view["route_verified"])
        self.assertEqual(view["reschedule"], {
            "enabled": True, "reschedules_remaining": 2, "min_advance_days": 7,
            "max_date": "2027-03-01",
        })
        self.assertEqual(view["probe_warnings"], ["P-4 模板缺失"])
        self.assertEqual(view["clock_offset_ms"], 12.5)
        self.assertEqual(view["clock_uncertainty_ms"], 30.0)
        self.assertTrue(view["caffeinate_ok"])
        self.assertTrue(view["night_rest_active"])
        self.assertEqual(view["highlight"], {"date": "2027-01-12", "time_slot": "08:45",
                                             "kind": "hit", "text": "命中"})
        bad_route = self.view(base_raw("WATCH", route="unknown", route_verified="yes"))
        self.assertIsNone(bad_route["route"])
        self.assertFalse(bad_route["route_verified"])


class StatusLivenessTests(StatusBoardTestBase):
    def test_status_board_liveness_pid_alive_zombie_dead(self):
        alive = self.view(base_raw("WATCH"))
        self.assertTrue(alive["worker_alive"])
        self.assertEqual(alive["state_display"], "正常守候")

        zombie = self.view(base_raw("WATCH"),
                           proc=FakeProcesses({PID: {"create_time": PCT, "zombie": True}}))
        self.assertFalse(zombie["worker_alive"])
        self.assertEqual(zombie["state_display"], "失联/异常退出")

        not_running = self.view(base_raw("WATCH"),
                                proc=FakeProcesses({PID: {"create_time": PCT, "running": False}}))
        self.assertFalse(not_running["worker_alive"])

        dead = self.view(base_raw("WATCH"), proc=FakeProcesses({}))
        self.assertFalse(dead["worker_alive"])
        self.assertEqual(dead["state_display"], "失联/异常退出")

        raising = self.view(base_raw("WATCH"), proc=FakeProcesses({PID: RuntimeError("boom")}))
        self.assertFalse(raising["worker_alive"])
        ct_error = self.view(base_raw("WATCH"),
                             proc=FakeProcesses({PID: {"create_time": PCT,
                                                       "create_time_error": OSError("gone")}}))
        self.assertFalse(ct_error["worker_alive"])

        for bad_pid in (None, 0, -1):
            with self.subTest(pid=bad_pid):
                raw = base_raw("WATCH", pid=bad_pid)
                self.assertFalse(self.view(raw)["worker_alive"])
        for bad_ct in (None, "x", True):
            with self.subTest(ct=bad_ct):
                raw = base_raw("WATCH", process_create_time=bad_ct)
                self.assertFalse(self.view(raw)["worker_alive"])

    def test_status_board_pid_reuse_create_time_mismatch_dead(self):
        for delta, expected in ((0.0, True), (1.0, True), (-1.0, True),
                                (1.001, False), (-1.001, False), (5.0, False)):
            with self.subTest(delta=delta):
                raw = base_raw("WATCH", process_create_time=PCT + delta)
                view = self.view(raw)
                self.assertEqual(view["worker_alive"], expected)
                self.assertEqual(view["state_display"],
                                 "正常守候" if expected else "失联/异常退出")

    def test_status_board_heartbeat_stale_after_5s(self):
        fresh5 = self.view(base_raw("WATCH", updated_at=iso_at(NOW - 5)))
        self.assertEqual(fresh5["heartbeat_age_seconds"], 5.0)
        self.assertEqual(fresh5["state_display"], "正常守候")

        stale6 = self.view(base_raw("WATCH", updated_at=iso_at(NOW - 6)))
        self.assertEqual(stale6["heartbeat_age_seconds"], 6.0)
        self.assertEqual(stale6["state_display"], "失联/异常退出")
        self.assertEqual(stale6["state"], "WATCH")

        future = self.view(base_raw("WATCH", updated_at=iso_at(NOW + 10)))
        self.assertEqual(future["heartbeat_age_seconds"], 0.0)
        self.assertEqual(future["state_display"], "正常守候")

        missing = self.view(base_raw("WATCH", updated_at=None))
        self.assertIsNone(missing["heartbeat_age_seconds"])
        self.assertEqual(missing["state_display"], "失联/异常退出")
        invalid = self.view(base_raw("WATCH", updated_at="not-a-time"))
        self.assertIsNone(invalid["heartbeat_age_seconds"])
        self.assertEqual(invalid["state_display"], "失联/异常退出")

        stale_done = self.view(base_raw("DONE", exit_code=0, updated_at=None))
        self.assertEqual(stale_done["state_display"], "已成功")
        stale_paused = self.view(base_raw("PAUSED", updated_at=iso_at(NOW - 10)))
        self.assertEqual(stale_paused["state_display"], "失联/异常退出")
        dead_paused = self.view(base_raw("PAUSED"), proc=FakeProcesses({}))
        self.assertEqual(dead_paused["state_display"], "失联/异常退出")
        alive_paused = self.view(base_raw("PAUSED"))
        self.assertEqual(alive_paused["state_display"], "已暂停")
        stale_wait = self.view(base_raw("SCHEDULED_WAIT", updated_at=iso_at(NOW - 7)))
        self.assertEqual(stale_wait["state_display"], "失联/异常退出")

    def test_status_board_heartbeat_age_rounding_and_now(self):
        view = self.view(base_raw("WATCH", updated_at=iso_at(NOW - 2)), now=NOW + 0.5)
        self.assertEqual(view["heartbeat_age_seconds"], 2.5)
        view0 = self.view(base_raw("WATCH", updated_at=iso_at(NOW)), now=None)
        self.assertIsInstance(view0["heartbeat_age_seconds"], float)


class StatusFilesAndViewsTests(StatusBoardTestBase):
    def test_status_board_missing_corrupt_permission_degrade_keeps_others(self):
        for name in ("a", "b", "c", "d"):
            (self.tmp / "instances" / name).mkdir(parents=True, exist_ok=True)
        write_status(self.tmp / "instances" / "a", base_raw("WATCH", detail="A-OK"))
        write_status(self.tmp / "instances" / "b", "{not-json", run="20261230-120001")
        perm_path = write_status(self.tmp / "instances" / "c",
                                 base_raw("WATCH", detail="C-HIDDEN"),
                                 run="20261230-120002")
        # d has no runs directory at all
        specs = [
            ("a", self.tmp / "instances" / "a"),
            ("b", self.tmp / "instances" / "b"),
            ("c", self.tmp / "instances" / "c"),
            ("d", self.tmp / "instances" / "d"),
        ]
        os.chmod(perm_path, 0o000)
        try:
            views = status_board.collect_views(
                specs, active_dir=self.active, now=NOW, proc_factory=PROC)
        finally:
            os.chmod(perm_path, 0o600)
        self.assertEqual([v["instance_id"] for v in views], ["a", "b", "c", "d"])
        self.assertEqual(views[0]["state_display"], "正常守候")
        self.assertEqual(views[0]["detail"], "A-OK")
        self.assertIn("120000", views[0]["evidence_dir"])
        self.assertEqual(views[1]["state_display"], "状态不可读")
        if os.geteuid() != 0:
            self.assertEqual(views[2]["state_display"], "状态不可读")
        self.assertEqual(views[3]["state_display"], "未启动")
        self.assertIsNone(views[3]["evidence_dir"])
        text = status_board.format_text(views)
        self.assertIn("[a] 正常守候", text)
        self.assertIn("[b] 状态不可读", text)
        self.assertNotIn("C-HIDDEN", text)

    def test_status_board_latest_run_selection_and_dot_dirs(self):
        workdir = self.tmp / "instances" / "a"
        write_status(workdir, base_raw("WATCH", detail="old"), run="20261230-100000")
        write_status(workdir, base_raw("WATCH", detail="new"), run="20261230-120000")
        write_status(workdir, base_raw("WATCH", detail="dot"), run=".hidden")
        views = status_board.collect_views(
            [("a", workdir)], active_dir=self.active, now=NOW, proc_factory=PROC)
        self.assertEqual(views[0]["detail"], "new")
        self.assertIn("20261230-120000", views[0]["evidence_dir"])
        # 最新目录损坏时优先回退上一可读 run，不崩溃
        write_status(workdir, "{bad", run="20261230-130000")
        views = status_board.collect_views(
            [("a", workdir)], active_dir=self.active, now=NOW, proc_factory=PROC)
        self.assertEqual(views[0]["detail"], "new")
        # 合法 JSON 但缺少 state 也跳过，继续回退
        write_status(workdir, {"version": 1}, run="20261230-140000")
        views = status_board.collect_views(
            [("a", workdir)], active_dir=self.active, now=NOW, proc_factory=PROC)
        self.assertEqual(views[0]["detail"], "new")
        # 全部 run 均损坏/缺字段时降级为状态不可读
        only_bad = self.tmp / "instances" / "only_bad"
        write_status(only_bad, "{bad", run="20261230-120000")
        views = status_board.collect_views(
            [("only_bad", only_bad)], active_dir=self.active, now=NOW, proc_factory=PROC)
        self.assertEqual(views[0]["state_display"], "状态不可读")

    def test_status_board_multi_instance_independent_states_and_errors(self):
        for name in ("a", "b"):
            (self.tmp / "instances" / name).mkdir(parents=True, exist_ok=True)
        write_status(self.tmp / "instances" / "a", base_raw("WATCH", detail="A"))
        write_status(self.tmp / "instances" / "b",
                     base_raw("STOPPED", exit_code=1, failed_stage="FIRST_SCREEN",
                              exit_reason="first_screen_blocked", detail="B"),
                     run="20261230-120005")
        master = write_master(self.tmp, [
            {"id": "a", "enabled": True, "config": "a.config", "secrets": "a.secrets"},
            {"id": "b", "enabled": True, "config": "b.config", "secrets": "b.secrets"},
        ])
        specs = status_board.load_master_sources(master)
        self.assertEqual([ident for ident, _ in specs], ["a", "b"])
        specs = [
            ("a", self.tmp / "instances" / "a"),
            ("b", self.tmp / "instances" / "b"),
        ]
        views = status_board.collect_views(
            specs, active_dir=self.active, now=NOW, proc_factory=PROC)
        self.assertEqual(views[0]["state_display"], "正常守候")
        self.assertEqual(views[1]["state_display"], "启动失败")
        # 一实例失联/损坏不影响另一个
        dead_proc = FakeProcesses({})
        views_dead = status_board.collect_views(
            specs, active_dir=self.active, now=NOW, proc_factory=dead_proc)
        self.assertEqual(views_dead[0]["state_display"], "失联/异常退出")
        self.assertEqual(views_dead[1]["state_display"], "启动失败")
        write_status(self.tmp / "instances" / "b", "broken", run="20261230-120005")
        views_corrupt = status_board.collect_views(
            specs, active_dir=self.active, now=NOW, proc_factory=PROC)
        self.assertEqual(views_corrupt[0]["state_display"], "正常守候")
        self.assertEqual(views_corrupt[1]["state_display"], "状态不可读")

    def test_status_board_disabled_entries_not_listed(self):
        for name in ("a", "off", "bad"):
            (self.tmp / "instances" / name).mkdir(parents=True, exist_ok=True)
        write_status(self.tmp / "instances" / "a", base_raw("WATCH", detail="A"))
        write_status(self.tmp / "instances" / "off", base_raw("WATCH", detail="OFF"))
        write_status(self.tmp / "instances" / "bad", base_raw("WATCH", detail="BAD"))
        master = write_master(self.tmp, [
            {"id": "a", "enabled": True, "config": "a.config", "secrets": "a.secrets",
             "workdir": "instances/a"},
            {"id": "off", "enabled": False, "config": "missing.config",
             "secrets": "missing.secrets", "workdir": "instances/off"},
            {"id": "bad", "enabled": "true", "config": "", "secrets": "",
             "workdir": "instances/bad"},
            {"id": "malformed", "enabled": False},
            {"not_id": 1, "enabled": True},
        ])
        specs = status_board.load_master_sources(master)
        self.assertEqual([ident for ident, _ in specs], ["a"])
        views = status_board.collect_views(
            specs, active_dir=self.active, now=NOW, proc_factory=PROC)
        self.assertEqual([v["instance_id"] for v in views], ["a"])
        text = status_board.format_text(views)
        self.assertIn("[a] 正常守候", text)
        self.assertNotIn("[off]", text)
        self.assertNotIn("[bad]", text)
        self.assertNotIn("OFF", text)

    def test_status_board_single_instance_workdir_default(self):
        workdir = self.tmp / "single"
        write_status(workdir, base_raw("STOPPED", exit_code=2, exit_reason="paused_exit"))
        out = io.StringIO()
        err = io.StringIO()
        code = status_board.run_status(
            workdir=str(workdir), active_dir=str(self.active),
            out=out, err=err, now_fn=lambda: NOW, proc_factory=PROC)
        self.assertEqual(code, 0)
        self.assertEqual(err.getvalue(), "")
        self.assertIn("[default] 已安全退出", out.getvalue())
        self.assertIn("退出: code=2 reason=paused_exit", out.getvalue())

    def test_status_board_master_sources_resolution_and_errors(self):
        master_dir = self.tmp / "master"
        master_dir.mkdir()
        abs_wd = self.tmp / "absolute_wd"
        master = write_master(master_dir, [
            {"id": "a", "enabled": True, "config": "ca", "secrets": "sa"},
            {"id": "b", "enabled": True, "workdir": "rel/wd"},
            {"id": "c", "enabled": True, "workdir": str(abs_wd)},
            {"id": "d", "enabled": False, "workdir": "off"},
            {"id": "e", "enabled": 1},
            {"id": "f", "enabled": True, "workdir": "   "},
        ])
        specs = status_board.load_master_sources(master)
        self.assertEqual([ident for ident, _ in specs], ["a", "b", "c", "f"])
        paths = dict(specs)
        base = master.resolve().parent
        self.assertEqual(paths["a"], base / "instances" / "a")
        self.assertEqual(paths["b"], base / "rel" / "wd")
        self.assertEqual(paths["c"], abs_wd)
        self.assertEqual(paths["f"], base / "instances" / "f")

        for bad in ("missing.json",):
            with self.assertRaises(status_board.StatusBoardError):
                status_board.load_master_sources(self.tmp / bad)
        bad_json = self.tmp / "bad.json"
        bad_json.write_text("{oops", encoding="utf-8")
        with self.assertRaises(status_board.StatusBoardError):
            status_board.load_master_sources(bad_json)
        wrong_version = self.tmp / "v2.json"
        wrong_version.write_text(json.dumps({"version": 2, "instances": []}), encoding="utf-8")
        with self.assertRaises(status_board.StatusBoardError):
            status_board.load_master_sources(wrong_version)
        bool_version = self.tmp / "bool.json"
        bool_version.write_text(json.dumps({"version": True, "instances": []}), encoding="utf-8")
        with self.assertRaises(status_board.StatusBoardError):
            status_board.load_master_sources(bool_version)
        missing_list = self.tmp / "nolist.json"
        missing_list.write_text(json.dumps({"version": 1}), encoding="utf-8")
        with self.assertRaises(status_board.StatusBoardError):
            status_board.load_master_sources(missing_list)
        empty_list = self.tmp / "empty.json"
        empty_list.write_text(json.dumps({"version": 1, "instances": []}), encoding="utf-8")
        self.assertEqual(status_board.load_master_sources(empty_list), [])

    def test_status_board_active_json_readonly_no_lock_acquire(self):
        workdir = self.tmp / "instances" / "a"
        write_status(workdir, base_raw("WATCH", detail="A"))
        active_file = self.active / "active.json"
        claim = {"instance_id": "a", "pid": PID, "process_create_time": PCT,
                 "account_fp": "abc", "member_fps": ["m1"], "proxy_session_fp": "p1",
                 "egress_ip": "203.0.113.5", "workdir_real": str(workdir)}
        active_file.write_text(json.dumps({"version": 1, "claims": [claim]}), encoding="utf-8")
        os.chmod(active_file, 0o600)
        before = snapshot_tree(self.tmp)
        views = status_board.collect_views(
            [("a", workdir)], active_dir=self.active, now=NOW, proc_factory=PROC)
        self.assertTrue(views[0]["active_registered"])
        self.assertEqual(snapshot_tree(self.tmp), before)
        self.assertFalse((self.active / "active.lock").exists())
        # list 形式与损坏 active.json 都稳妥处理
        active_file.write_text(json.dumps([claim]), encoding="utf-8")
        views = status_board.collect_views(
            [("a", workdir)], active_dir=self.active, now=NOW, proc_factory=PROC)
        self.assertTrue(views[0]["active_registered"])
        active_file.write_text("{broken", encoding="utf-8")
        before_bad = snapshot_tree(self.tmp)
        views = status_board.collect_views(
            [("a", workdir)], active_dir=self.active, now=NOW, proc_factory=PROC)
        self.assertFalse(views[0]["active_registered"])
        self.assertEqual(views[0]["state_display"], "正常守候")
        self.assertEqual(snapshot_tree(self.tmp), before_bad)
        missing_active = self.tmp / "no_such_active"
        views = status_board.collect_views(
            [("a", workdir)], active_dir=missing_active, now=NOW, proc_factory=PROC)
        self.assertFalse(views[0]["active_registered"])
        self.assertFalse(missing_active.exists())

    def test_status_board_spec_input_variants(self):
        workdir = self.tmp / "instances" / "a"
        write_status(workdir, base_raw("WATCH"))
        from types import SimpleNamespace
        specs = [
            ("a", workdir),
            ["b", self.tmp / "instances" / "b"],
            {"id": "c", "workdir": str(self.tmp / "instances" / "c")},
            {"instance_id": "d", "workdir": str(self.tmp / "instances" / "d")},
            SimpleNamespace(id="e", workdir=self.tmp / "instances" / "e"),
            ("ignored",),
            {"id": "no_workdir"},
        ]
        views = status_board.collect_views(
            specs, active_dir=self.active, now=NOW, proc_factory=PROC)
        self.assertEqual([v["instance_id"] for v in views], ["a", "b", "c", "d", "e"])
        self.assertEqual(views[0]["state_display"], "正常守候")
        self.assertEqual(views[1]["state_display"], "未启动")

    def test_status_board_provider_exceptions_degrade(self):
        specs = [("a", self.tmp / "broken_dir")]
        (self.tmp / "broken_dir" / "runs").mkdir(parents=True)
        views = status_board.collect_views(
            specs, active_dir=self.active, now=NOW, proc_factory=PROC)
        self.assertEqual(views[0]["state_display"], "未启动")
        # 非法 workdir 规格被安全跳过而不是整体崩溃
        views_bad = status_board.collect_views(
            [("bad", None), ("ok", self.tmp / "broken_dir")],
            active_dir=self.active, now=NOW, proc_factory=PROC)
        self.assertEqual([v["instance_id"] for v in views_bad], ["ok"])


class StatusFormatTests(StatusBoardTestBase):
    def test_status_board_terminal_render_fields(self):
        claim = [{"instance_id": "inst-a", "pid": PID, "process_create_time": PCT}]
        raw = base_raw(
            "WATCH", step="watch_loop", detail="守候中", start_mode="before_release",
            scheduled_start_at=iso_at(NOW - 100), scheduled_release_at=iso_at(NOW - 10),
            target_post="上海", next_release_at=iso_at(NOW + 125),
            next_release_post="广州", manual_reason="需要验证码", manual_since=iso_at(NOW - 15),
            intent_pending=True, release_retry_used=True, release_retry_failed=True,
            missed_release_at=iso_at(NOW - 30), last_error="页面网络错误",
            evidence_dir="/tmp/ev",
            chrome_running=True, chrome_pid=222, relay_alive=True,
            egress_ip="203.0.113.7", egress_state="fresh",
            budget_expires_at=iso_at(NOW + 600), budget_state="normal",
            egress_checked_at=iso_at(NOW), egress_valid_until=iso_at(NOW + 300),
            initial_egress_ip="203.0.113.7", expected_egress_ip="203.0.113.7",
            egress_country="us", run_elapsed_seconds=321,
            lifetime_hard_cap_at=iso_at(NOW + 900), caffeinate_pid=333,
            caffeinate_ok=True,
        )
        view = self.view(raw, instance_id="inst-a", claims=claim)
        text = status_board.format_text([view])
        expected = [
            "[inst-a] 正常守候 | 守候中",
            "步骤: watch_loop",
            "计划启动: " + iso_at(NOW - 100),
            "目标放号: " + iso_at(NOW - 10),
            "目标领馆: 上海",
            "下次放号: 广州 " + iso_at(NOW + 125),
            "倒计时: 2 分 5 秒",
            "存活: 是 | PID: 4242 | 心跳年龄: 0.0 秒",
            "浏览器: 运行中 | 代理: 存活 | 出口: 203.0.113.7 (fresh)",
            "预算: 正常（剩余 10 分 0 秒） | 到期 " + iso_at(NOW + 600),
            "需要人工: 需要验证码 | 已等待: 0 分 15 秒",
            "待核对意图: 是",
            "窗口标记: 补刷已用/补刷失败",
            "最近错过窗口: " + iso_at(NOW - 30),
            "最近错误: 页面网络错误",
            "证据目录: /tmp/ev",
            "成员数: 2 | 活动登记: 是",
        ]
        for fragment in expected:
            with self.subTest(fragment=fragment):
                self.assertIn(fragment, text)
        self.assertEqual(status_board.format_text([]), "没有启用的实例")
        self.assertEqual(status_board._fmt_duration(None), "--")
        self.assertEqual(status_board._fmt_duration(125), "2 分 5 秒")
        self.assertEqual(status_board._fmt_duration(-5), "0 分 0 秒")

    def test_status_board_terminal_render_terminal_exit_and_flags(self):
        raw = base_raw(
            "STOPPED", exit_code=1, exit_reason="first_screen_blocked",
            failed_stage="FIRST_SCREEN", last_error="Access Denied",
            release_retry_ok=True, late_recovered=True, evidence_dir="/ev/x",
            manual_reason=None, intent_pending=False,
        )
        view = self.view(raw, instance_id="b", unreadable=False)
        text = status_board.format_text([view])
        self.assertIn("[b] 启动失败", text)
        self.assertIn("退出: code=1 reason=first_screen_blocked stage=FIRST_SCREEN", text)
        self.assertIn("窗口标记: 补刷成功/恢复补读", text)
        self.assertIn("成员数: 2 | 活动登记: 否", text)
        self.assertNotIn("需要人工", text)
        self.assertNotIn("待核对意图", text)

    def test_status_board_terminal_render_manual_missing_and_egress(self):
        raw = base_raw(
            "MANUAL_WAIT", manual_reason=None, manual_since=None,
            chrome_running=False, relay_alive=False, egress_ip=None, egress_state=None,
            budget_state=None, budget_expires_at=None,
        )
        view = self.view(raw, instance_id="c")
        text = status_board.format_text([view])
        self.assertIn("需要人工: -- | 已等待: --", text)
        self.assertIn("浏览器: 未运行 | 代理: 未存活 | 出口: -- (--)", text)
        self.assertIn("预算: --", text)


class StatusHttpTests(StatusBoardTestBase):
    def setUp(self) -> None:
        super().setUp()
        self.views = [
            self.view(base_raw("WATCH", detail="只读"), instance_id="a"),
            self.view(base_raw("MANUAL_WAIT", manual_reason="captcha", manual_since=iso_at(NOW - 5)),
                      instance_id="b"),
        ]

    def test_status_board_http_loopback_only_rejects_non_loopback(self):
        for host in ("0.0.0.0", "::", "localhost", "192.168.1.5", "10.0.0.1"):
            with self.subTest(host=host):
                with self.assertRaises(ValueError):
                    status_board.create_http_server(lambda: [], port=0, host=host)
        for port in (-1, 65536, 1.5, True, "0"):
            with self.subTest(port=port):
                with self.assertRaises(ValueError):
                    status_board.create_http_server(lambda: [], port=port)
        with RunningServer(lambda: self.views) as server:
            self.assertEqual(server.host, "127.0.0.1")
            self.assertGreater(server.port, 0)
            status, headers, body = server.request("GET", "/api/status")
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(body.decode("utf-8")),
                             {"instances": self.views})

    def test_status_board_http_get_head_ok_other_methods_405(self):
        with RunningServer(lambda: self.views) as server:
            status, headers, body = server.request("GET", "/")
            self.assertEqual(status, 200)
            self.assertEqual(headers["content-type"], "text/html; charset=utf-8")
            html = body.decode("utf-8")
            self.assertIn("美签守候 V4 状态台", html)
            self.assertIn('fetch("/api/status"', html)

            status, headers, head_body = server.request("HEAD", "/")
            self.assertEqual(status, 200)
            self.assertEqual(head_body, b"")
            self.assertEqual(int(headers["content-length"]), len(body))
            self.assertEqual(headers["content-type"], "text/html; charset=utf-8")

            status, headers, api_body = server.request("GET", "/api/status?x=1")
            self.assertEqual(status, 200)
            self.assertEqual(headers["content-type"], "application/json; charset=utf-8")
            self.assertEqual(json.loads(api_body.decode("utf-8")),
                             {"instances": self.views})

            status, headers, api_head = server.request("HEAD", "/api/status")
            self.assertEqual(status, 405)
            self.assertEqual(api_head, b"")
            self.assertEqual(headers["allow"], "GET, HEAD")

            for method in ("POST", "PUT", "DELETE", "PATCH", "OPTIONS"):
                for path in ("/", "/api/status", "/other"):
                    with self.subTest(method=method, path=path):
                        status, headers, resp_body = server.request(
                            method, path, body=b"{}" if method in ("POST", "PUT", "PATCH") else None)
                        self.assertEqual(status, 405)
                        self.assertEqual(headers["allow"], "GET, HEAD")
                        if method != "HEAD":
                            self.assertEqual(resp_body, b"Method Not Allowed")

            for path in ("/unknown", "/api/status/extra", "/api/control", "/index.html"):
                for method in ("GET", "HEAD"):
                    with self.subTest(method=method, path=path):
                        status, headers, resp_body = server.request(method, path)
                        self.assertEqual(status, 404)
                        if method == "HEAD":
                            self.assertEqual(resp_body, b"")
                        else:
                            self.assertEqual(resp_body, b"Not Found")

    def test_status_board_http_cache_control_no_store(self):
        with RunningServer(lambda: self.views) as server:
            for method, path, expected in (
                ("GET", "/", 200), ("HEAD", "/", 200), ("GET", "/api/status", 200),
                ("GET", "/missing", 404), ("HEAD", "/missing", 404),
                ("POST", "/api/status", 405), ("HEAD", "/api/status", 405),
                ("DELETE", "/", 405),
            ):
                with self.subTest(method=method, path=path):
                    status, headers, _ = server.request(method, path)
                    self.assertEqual(status, expected)
                    self.assertEqual(headers.get("cache-control"), "no-store")
                    self.assertEqual(headers.get("x-content-type-options"), "nosniff")

    def test_status_board_http_api_status_json(self):
        with RunningServer(lambda: self.views) as server:
            status, headers, body = server.request("GET", "/api/status")
            self.assertEqual(status, 200)
            payload = json.loads(body.decode("utf-8"))
            self.assertEqual(set(payload), {"instances"})
            self.assertEqual(len(payload["instances"]), 2)
            for item in payload["instances"]:
                self.assertEqual(set(item), set(status_board.VIEW_FIELDS))
                self.assertIn("member_count", item)
                self.assertNotIn("members", item)
        with RunningServer(lambda: (_ for _ in ()).throw(RuntimeError("boom"))) as server:
            status, headers, body = server.request("GET", "/api/status")
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(body.decode("utf-8")), {"instances": []})
        with RunningServer(lambda: {"instances": [{"instance_id": "x"}], "extra": "SECRET"}) as server:
            status, _, body = server.request("GET", "/api/status")
            self.assertEqual(json.loads(body.decode("utf-8")), {"instances": [{"instance_id": "x"}]})
            self.assertNotIn(b"SECRET", body)
        with RunningServer(lambda: "garbage") as server:
            status, _, body = server.request("GET", "/api/status")
            self.assertEqual(json.loads(body.decode("utf-8")), {"instances": []})

    def test_status_board_http_no_control_routes_or_buttons(self):
        with RunningServer(lambda: self.views) as server:
            status, headers, body = server.request("GET", "/")
            html = body.decode("utf-8")
            lower = html.lower()
            for token in ("<form", "<button", "<input", "<select", "<textarea",
                          "onclick=", "onchange=", "onsubmit=", "ack", "recheck",
                          "start", "exit", "method=", "action="):
                with self.subTest(token=token):
                    self.assertNotIn(token, lower)
            self.assertNotIn("control", lower)
            paths = [p for p in ("/ack", "/recheck", "/start", "/exit", "/api/ack",
                                 "/api/recheck", "/api/start", "/api/exit") if p in html]
            self.assertEqual(paths, [])
            for method in ("POST", "PUT", "DELETE", "PATCH"):
                status, headers, _ = server.request(method, "/api/status", body=b"ack")
                self.assertEqual(status, 405)
                self.assertEqual(headers["allow"], "GET, HEAD")
            for path in ("/ack", "/recheck", "/start", "/exit", "/api/ack",
                         "/api/recheck", "/api/start", "/api/exit"):
                status, _, _ = server.request("POST", path, body=b"x")
                self.assertEqual(status, 405)
                status, _, _ = server.request("GET", path)
                self.assertEqual(status, 404)

    def test_status_board_http_no_external_urls_or_assets(self):
        with RunningServer(lambda: self.views) as server:
            status, headers, body = server.request("GET", "/")
            html = body.decode("utf-8")
            lower = html.lower()
            self.assertNotRegex(html, r"https?://")
            self.assertNotIn("//", html.replace("/*", "").replace("*/", ""))
            for token in ("<link", "<img", "<iframe", "<object", "<embed",
                          "<video", "<audio", "<source", "@import", "url(",
                          "http:", "https:", "//cdn", "src=", "href=",
                          "xmlhttprequest", "websocket", "eventsource",
                          "sendbeacon", "import("):
                with self.subTest(token=token):
                    self.assertNotIn(token, lower)
            self.assertEqual(html.count("fetch("), 1)
            self.assertIn('fetch("/api/status"', html)
            self.assertNotRegex(lower, r"<script[^>]*src")
            # API 也不返回 URL 外链
            status, _, api_body = server.request("GET", "/api/status")
            self.assertNotRegex(api_body.decode("utf-8"), r"https?://")

    def test_status_board_http_inline_no_external_assets(self):
        with RunningServer(lambda: self.views) as server:
            _, _, body = server.request("GET", "/")
            html = body.decode("utf-8")
            self.assertIn("<style>", html)
            self.assertIn("<script>", html)
            self.assertNotRegex(html, r"(?:src|href)\s*=")
            self.assertNotRegex(html, r"@import|url\(")
            self.assertNotRegex(html, r"https?://")
            self.assertEqual(len(re.findall(r"<script\b", html)), 1)
            self.assertEqual(len(re.findall(r"<style\b", html)), 1)
            self.assertNotIn("setTimeout", html)
            self.assertTrue(html.strip().startswith("<!DOCTYPE html>"))

    def test_status_board_http_provider_no_writes_snapshot(self):
        workdir = self.tmp / "instances" / "a"
        write_status(workdir, base_raw("WATCH", detail="A"))
        master = write_master(self.tmp, [
            {"id": "a", "enabled": True, "config": "a.c", "secrets": "a.s"},
        ])
        specs = status_board.load_master_sources(master)
        provider = lambda: status_board.collect_views(
            specs, active_dir=self.active, now=NOW, proc_factory=PROC)
        before = snapshot_tree(self.tmp)
        with RunningServer(provider) as server:
            for method, path in (("GET", "/"), ("GET", "/api/status"),
                                 ("HEAD", "/"), ("POST", "/api/status")):
                server.request(method, path)
        self.assertEqual(snapshot_tree(self.tmp), before)


class StatusPrivacyTests(StatusBoardTestBase):
    def test_status_board_does_not_read_config_or_secrets(self):
        inst = self.tmp / "instances" / "a"
        inst.mkdir(parents=True)
        trap_cfg = inst / "config.json"
        trap_sec = inst / "secrets.env"
        trap_cfg.write_text('{"marker": "CONFIG-TRAP-VALUE-111"}', encoding="utf-8")
        trap_sec.write_text("USVISA_PASSWORD=SECRETS-TRAP-VALUE-222\n", encoding="utf-8")
        os.chmod(trap_cfg, 0o600)
        os.chmod(trap_sec, 0o600)
        write_status(inst, base_raw("WATCH", detail="A"))
        off = self.tmp / "instances" / "off"
        off.mkdir(parents=True)
        (off / "secrets.env").write_text("OFF-SECRET-TRAP-333\n", encoding="utf-8")
        write_status(off, base_raw("WATCH", detail="OFF"))
        master = write_master(self.tmp, [
            {"id": "a", "enabled": True, "config": "instances/a/config.json",
             "secrets": "instances/a/secrets.env", "workdir": "instances/a"},
            {"id": "off", "enabled": False, "config": "instances/off/config.json",
             "secrets": "instances/off/secrets.env", "workdir": "instances/off"},
        ])
        active_file = self.active / "active.json"
        active_file.write_text(json.dumps({"version": 1, "claims": []}), encoding="utf-8")
        read_paths: list[str] = []
        original = Path.read_text

        def spy(path_self, *args, **kwargs):
            read_paths.append(os.path.realpath(str(path_self)))
            return original(path_self, *args, **kwargs)

        Path.read_text = spy
        try:
            specs = status_board.load_master_sources(master)
            views = status_board.collect_views(
                specs, active_dir=self.active, now=NOW, proc_factory=PROC)
            text = status_board.format_text(views)
            api_json = json.dumps({"instances": views}, ensure_ascii=False)
        finally:
            Path.read_text = original
        self.assertEqual({v["instance_id"] for v in views}, {"a"})
        self.assertNotIn(os.path.realpath(str(trap_cfg)), read_paths)
        self.assertNotIn(os.path.realpath(str(trap_sec)), read_paths)
        self.assertNotIn(os.path.realpath(str(off / "config.json")), read_paths)
        self.assertNotIn(os.path.realpath(str(off / "secrets.env")), read_paths)
        self.assertIn(os.path.realpath(str(master)), read_paths)
        self.assertIn(os.path.realpath(str(self.active / "active.json")), read_paths)
        for marker in ("CONFIG-TRAP-VALUE-111", "SECRETS-TRAP-VALUE-222",
                       "OFF-SECRET-TRAP-333"):
            self.assertNotIn(marker, text)
            self.assertNotIn(marker, api_json)
            self.assertNotIn(marker, status_board.HTML_PAGE)

    def test_status_board_whitelist_no_members_plaintext_only_member_count(self):
        raw = base_raw("WATCH", members=["ZHANG SAN", "LI SI"], member_count=2,
                       applicant_names=["ZHANG SAN"], detail="成员 ZHANG SAN 守候中")
        path = write_status(self.tmp / "instances" / "a", raw)
        views = status_board.collect_views(
            [("a", self.tmp / "instances" / "a")], active_dir=self.active,
            now=NOW, proc_factory=PROC)
        view = views[0]
        self.assertEqual(set(view), set(status_board.VIEW_FIELDS))
        self.assertNotIn("members", view)
        self.assertEqual(view["member_count"], 2)
        self.assertNotIn("ZHANG SAN", json.dumps(view, ensure_ascii=False))
        self.assertNotIn("LI SI", json.dumps(view, ensure_ascii=False))
        text = status_board.format_text(views)
        self.assertNotIn("ZHANG SAN", text)
        self.assertNotIn("LI SI", text)
        self.assertIn("成员数: 2", text)
        self.assertTrue(path.exists())

    def test_status_board_no_sensitive_values_in_terminal_api_html(self):
        workdir = self.tmp / "instances" / "secret-inst"
        secrets = [
            "P@SSWORD-LEAK",
            "ANSWER-LEAK",
            "654321",
            "PROXY-PASS-LEAK",
            "ZHANG SAN",
            "E12345678",
            "COOKIE-LEAK",
            "FORMVALUE-LEAK",
        ]
        raw = base_raw(
            "MANUAL_WAIT",
            manual_reason="ZHANG SAN 需要验证码",
            manual_since=iso_at(NOW - 20),
            detail=" / ".join(secrets),
            last_error="login failed " + " / ".join(secrets),
            evidence_dir="/tmp/evidence/ZHANG SAN",
            probe_warnings=["warning ANSWER-LEAK", "warning PROXY-PASS-LEAK"],
            highlight={"date": "2027-01-12", "time_slot": "08:45", "kind": "hit",
                       "text": "命中 ZHANG SAN", "secret_field": "COOKIE-LEAK"},
            members=["ZHANG SAN"],
            member_count=2,
            password="P@SSWORD-LEAK",
            security_answers={"your city": "ANSWER-LEAK"},
            otp="654321",
            proxy_password="PROXY-PASS-LEAK",
            passport_number="E12345678",
            cookies={"session": "COOKIE-LEAK"},
            form_values={"ds160": "FORMVALUE-LEAK"},
            unknown_nested={"inner": {"token": "COOKIE-LEAK"}},
        )
        write_status(workdir, raw)
        master = write_master(self.tmp, [
            {"id": "secret-inst", "enabled": True, "config": "c", "secrets": "s",
             "workdir": "instances/secret-inst"},
        ])
        specs = status_board.load_master_sources(master)
        views = status_board.collect_views(
            specs, active_dir=self.active, now=NOW, proc_factory=PROC)
        self.assertEqual(len(views), 1)
        view = views[0]
        self.assertEqual(set(view), set(status_board.VIEW_FIELDS))
        self.assertEqual(view["member_count"], 2)
        self.assertNotIn("members", view)
        self.assertEqual(view["highlight"].get("date"), "2027-01-12")
        self.assertNotIn("secret_field", view["highlight"])
        text = status_board.format_text(views)
        api_json = json.dumps({"instances": views}, ensure_ascii=False)
        with RunningServer(lambda: views) as server:
            status, _, api_body = server.request("GET", "/api/status")
            self.assertEqual(status, 200)
            api_text = api_body.decode("utf-8")
            status, _, html_body = server.request("GET", "/")
            html_text = html_body.decode("utf-8")
        for secret in secrets:
            with self.subTest(secret=secret):
                self.assertNotIn(secret, text)
                self.assertNotIn(secret, api_json)
                self.assertNotIn(secret, api_text)
                self.assertNotIn(secret, html_text)
        for key in ("password", "security_answers", "otp", "proxy_password",
                    "members", "passport_number", "cookies", "form_values",
                    "unknown_nested"):
            self.assertNotIn(key, view)
            self.assertNotIn(f'"{key}"', api_json)
        # 直接 derive_view 时 evidence_dir 也需脱敏
        direct = status_board.derive_view(
            raw, instance_id="x", workdir=workdir, now=NOW,
            proc_factory=PROC, evidence_dir="/ev/ZHANG SAN",
            active_claims=None, unreadable=False)
        self.assertNotIn("ZHANG SAN", direct["evidence_dir"])
        self.assertIn("[REDACTED]", direct["detail"])

    def test_status_board_ignores_unknown_sensitive_fields(self):
        raw = base_raw(
            "WATCH",
            detail="token UNKNOWN-TOKEN-1 otp 987654 passport P1234567 cookie SESS-XYZ",
            last_error="proxy PROXY-SECRET-9",
            secret_blob={"k": "UNKNOWN-TOKEN-1"},
            otp_code="987654",
            passport_number="P1234567",
            browser_cookies=[{"value": "SESS-XYZ"}],
            proxy_credentials={"password": "PROXY-SECRET-9"},
            form_values={"field": "form-secret"},
            random_sensitive="SESS-XYZ",
            unknown_number=12345,
            unknown_bool=True,
            unknown_list=["x", {"nested": "PROXY-SECRET-9"}],
        )
        view = self.view(raw)
        self.assertEqual(set(view), set(status_board.VIEW_FIELDS))
        serialized = json.dumps(view, ensure_ascii=False)
        for secret in ("UNKNOWN-TOKEN-1", "987654", "P1234567", "SESS-XYZ",
                       "PROXY-SECRET-9", "form-secret"):
            with self.subTest(secret=secret):
                self.assertNotIn(secret, serialized)
        for key in ("secret_blob", "otp_code", "passport_number", "browser_cookies",
                    "proxy_credentials", "form_values", "random_sensitive",
                    "unknown_number", "unknown_bool", "unknown_list"):
            self.assertNotIn(key, view)
        self.assertEqual(view["state_display"], "正常守候")

    def test_status_board_injected_values_in_allowed_fields_scrubbed(self):
        raw = base_raw(
            "WATCH",
            detail="mixed SECRET-VAL-1 and SECRET-VAL-2",
            last_error="SECRET-VAL-2",
            manual_reason="SECRET-VAL-1",
            probe_warnings=["SECRET-VAL-2 warn"],
            missed_releases=[{"post": "上海", "release_at": "SECRET-VAL-1"}],
            reschedule={"enabled": True, "max_date": "SECRET-VAL-2"},
            posts=["SECRET-VAL-1"],
            target_post="SECRET-VAL-2",
            highlight={"kind": "hit", "text": "SECRET-VAL-1"},
            members=["SECRET-VAL-1"],
            proxy_password="SECRET-VAL-2",
        )
        view = self.view(raw)
        text = status_board.format_text([view])
        api_json = json.dumps(view, ensure_ascii=False)
        for val in ("SECRET-VAL-1", "SECRET-VAL-2"):
            self.assertNotIn(val, text)
            self.assertNotIn(val, api_json)
            self.assertNotIn(val, view["detail"])
            self.assertNotIn(val, view["target_post"])
            self.assertNotIn(val, view["missed_releases"][0]["release_at"])
            self.assertNotIn(val, view["reschedule"]["max_date"])
            self.assertNotIn(val, view["highlight"]["text"])
            self.assertNotIn(val, view["posts"][0])

    def test_status_board_missing_corrupt_keeps_snapshot_and_permissions(self):
        workdir = self.tmp / "instances" / "a"
        path = write_status(workdir, base_raw("WATCH", detail="A"))
        os.chmod(path.parent, 0o700)
        before = snapshot_tree(self.tmp)
        views = status_board.collect_views(
            [("a", workdir)], active_dir=self.active, now=NOW, proc_factory=PROC)
        status_board.format_text(views)
        self.assertEqual(snapshot_tree(self.tmp), before)
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(path.parent).st_mode), 0o700)


class StatusReadOnlyTests(StatusBoardTestBase):
    def test_status_board_no_writes_no_locks_no_alerts_no_network(self):
        inst = self.tmp / "instances" / "a"
        inst.mkdir(parents=True)
        write_status(inst, base_raw("WATCH", detail="A"))
        active_file = self.active / "active.json"
        active_file.write_text(json.dumps({"version": 1, "claims": []}), encoding="utf-8")
        master = write_master(self.tmp, [
            {"id": "a", "enabled": True, "config": "a.c", "secrets": "a.s"},
        ])
        before = snapshot_tree(self.tmp)
        sink = FakeAlertSink("a")
        orig_cc = socket.create_connection
        orig_connect = socket.socket.connect
        orig_alert = getattr(status_board, "AlertWorker", None)

        def blocked(*args, **kwargs):
            raise AssertionError("状态台不得发起网络连接")

        socket.create_connection = blocked
        socket.socket.connect = blocked
        try:
            specs = status_board.load_master_sources(master)
            views = status_board.collect_views(
                specs, active_dir=self.active, now=NOW, proc_factory=PROC)
            status_board.format_text(views)
            out = io.StringIO()
            err = io.StringIO()
            code = status_board.run_status(
                instances=str(master), active_dir=str(self.active),
                out=out, err=err, now_fn=lambda: NOW, proc_factory=PROC)
            self.assertEqual(code, 0)
            self.assertIn("[a] 正常守候", out.getvalue())
            self.assertEqual(err.getvalue(), "")
            event = threading.Event()
            calls = []

            def stop_sleep(seconds):
                calls.append(seconds)
                event.set()

            watch_out = io.StringIO()
            code = status_board.run_status(
                instances=str(master), active_dir=str(self.active), watch=True,
                out=watch_out, err=err, sleep=stop_sleep, now_fn=lambda: NOW,
                proc_factory=PROC, stop_event=event)
            self.assertEqual(code, 0)
            self.assertEqual(calls, [1.0])
            self.assertIn("[a] 正常守候", watch_out.getvalue())
            self.assertIn("\x1b[2J\x1b[H", watch_out.getvalue())
        finally:
            socket.create_connection = orig_cc
            socket.socket.connect = orig_connect
        self.assertEqual(sink.events, [])
        self.assertEqual(sink.fatal, [])
        self.assertIsNone(orig_alert)
        self.assertEqual(snapshot_tree(self.tmp), before)
        self.assertNotIn("run.lock", "".join(before))
        self.assertNotIn("active.lock", "".join(before))

    def test_status_board_run_status_parameter_errors(self):
        out = io.StringIO()
        err = io.StringIO()
        self.assertEqual(status_board.run_status(
            out=out, err=err, active_dir=str(self.active)), 1)
        self.assertIn("参数错误", err.getvalue())
        out = io.StringIO()
        err = io.StringIO()
        self.assertEqual(status_board.run_status(
            instances="x", workdir="y", out=out, err=err, active_dir=str(self.active)), 1)
        self.assertIn("参数错误", err.getvalue())
        for port in (-1, 65536, True, "80"):
            out = io.StringIO()
            err = io.StringIO()
            self.assertEqual(status_board.run_status(
                workdir=str(self.tmp), port=port, out=out, err=err,
                active_dir=str(self.active)), 1)
            self.assertIn("--port", err.getvalue())
        out = io.StringIO()
        err = io.StringIO()
        self.assertEqual(status_board.run_status(
            instances=str(self.tmp / "missing.json"), out=out, err=err,
            active_dir=str(self.active)), 1)
        self.assertIn("状态台错误", err.getvalue())

    def test_status_board_run_status_port_and_watch(self):
        workdir = self.tmp / "single"
        write_status(workdir, base_raw("WATCH", detail="单实例"))
        capture = CaptureStream()
        err = io.StringIO()
        stop = threading.Event()
        result: dict = {}

        def run():
            result["code"] = status_board.run_status(
                workdir=str(workdir), port=0, active_dir=str(self.active),
                out=capture, err=err, now_fn=lambda: NOW, proc_factory=PROC,
                stop_event=stop)

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        try:
            deadline = time.time() + 5
            while time.time() < deadline and not capture.event.is_set() and thread.is_alive():
                time.sleep(0.01)
            self.assertTrue(capture.event.is_set(), "状态台未输出监听地址")
            text = capture.text().strip()
            self.assertRegex(text, r"^127\.0\.0\.1:\d+$")
            port = int(text.rsplit(":", 1)[1])
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            try:
                conn.request("GET", "/api/status")
                resp = conn.getresponse()
                body = resp.read()
                self.assertEqual(resp.status, 200)
                payload = json.loads(body.decode("utf-8"))
                self.assertEqual(payload["instances"][0]["instance_id"], "default")
                self.assertEqual(payload["instances"][0]["state_display"], "正常守候")
                self.assertEqual(payload["instances"][0]["detail"], "单实例")
            finally:
                conn.close()
        finally:
            stop.set()
            thread.join(timeout=5)
        self.assertFalse(thread.is_alive())
        self.assertEqual(result.get("code"), 0)
        self.assertEqual(err.getvalue(), "")

    def test_status_board_watch_with_preset_stop_event(self):
        workdir = self.tmp / "single"
        write_status(workdir, base_raw("STOPPED", exit_code=2))
        event = threading.Event()
        event.set()
        out = io.StringIO()
        err = io.StringIO()
        code = status_board.run_status(
            workdir=str(workdir), watch=True, out=out, err=err,
            active_dir=str(self.active), now_fn=lambda: NOW, proc_factory=PROC,
            stop_event=event, sleep=lambda s: self.fail("不应 sleep"))
        self.assertEqual(code, 0)
        self.assertEqual(out.getvalue(), "")
        self.assertEqual(err.getvalue(), "")

    def test_status_board_cli_status_and_errors(self):
        workdir = self.tmp / "single"
        write_status(workdir, base_raw("STOPPED", exit_code=2, exit_reason="paused_exit"))

        def run_cli(args):
            out = io.StringIO()
            err = io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = cli.main(args)
            return code, out.getvalue(), err.getvalue()

        code, out, err = run_cli([
            "status", "--workdir", str(workdir), "--active-dir", str(self.active),
        ])
        self.assertEqual(code, 0)
        self.assertIn("[default] 已安全退出", out)
        self.assertEqual(err, "")

        code, out, err = run_cli([
            "status", "--instances", str(self.tmp / "missing.json"),
            "--active-dir", str(self.active),
        ])
        self.assertEqual(code, 1)
        self.assertIn("状态台错误", err)

        code, out, err = run_cli(["status", "--active-dir", str(self.active)])
        self.assertEqual(code, 1)
        self.assertIn("参数错误", err)

        code, out, err = run_cli([
            "status", "--workdir", str(workdir), "--instances", str(self.tmp / "x"),
            "--active-dir", str(self.active),
        ])
        self.assertEqual(code, 1)
        self.assertIn("参数错误", err)

        code, out, err = run_cli([
            "status", "--workdir", str(workdir), "--port", "not-int",
            "--active-dir", str(self.active),
        ])
        self.assertEqual(code, 1)
        self.assertIn("--port", err)

        code, out, err = run_cli([
            "status", "--workdir", str(workdir), "--port", "70000",
            "--active-dir", str(self.active),
        ])
        self.assertEqual(code, 1)
        self.assertIn("0..65535", err)

        code, out, err = run_cli([
            "status", "--workdir", str(workdir), "--host", "127.0.0.1",
            "--active-dir", str(self.active),
        ])
        self.assertEqual(code, 1)
        self.assertIn("未知参数 --host", err)

        original = status_board.run_status

        def boom(**_kwargs):
            raise RuntimeError("boom")

        status_board.run_status = boom
        try:
            code, out, err = run_cli([
                "status", "--workdir", str(workdir), "--active-dir", str(self.active),
            ])
        finally:
            status_board.run_status = original
        self.assertEqual(code, 1)
        self.assertIn("状态台错误: RuntimeError", err)


if __name__ == "__main__":
    unittest.main()
