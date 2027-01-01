"""status.json 心跳发布器与运行证据目录权限测试。"""
from __future__ import annotations

import json
import os
import shutil
import stat
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from usvisa_v3 import status as status_mod
from usvisa_v3.evidence import RunEvidence
from usvisa_v3.paths import Layout
from usvisa_v3.redact import Redactor
from usvisa_v3.status import STATUS_DEFAULTS, StatusPublisher

SECRET_PASSWORD = "P@ssw0rd!VerySecret"
SECRET_ANSWER = "Answer-To-Security-Question"
SECRET_OTP = "839201"
SECRET_PROXY_PASS = "proxy-pass-998877"
SECRET_MEMBER = "ZHANG SAN"


def _read_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _mode(path: Path) -> int:
    return stat.S_IMODE(os.stat(path).st_mode)


class StatusTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="usvisa-v3-status-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.layout = Layout(self.tmp / "work", "inst")
        self.layout.prepare()
        self.redactor = Redactor([
            SECRET_PASSWORD, SECRET_ANSWER, SECRET_OTP,
            SECRET_PROXY_PASS, SECRET_MEMBER,
        ])
        self.ev = RunEvidence(self.layout, "run-1", "inst", self.redactor)
        self.status_path = self.ev.status_path
        self.logs: list[tuple[str, str]] = []

    def _publisher(self, **kwargs) -> StatusPublisher:
        params = dict(
            run_id="run-1", instance_id="inst", start_mode="immediate",
            redactor=self.redactor,
            heartbeat_seconds=60.0,
            log_fn=lambda level, msg: self.logs.append((level, msg)),
        )
        params.update(kwargs)
        pub = StatusPublisher(self.status_path, **params)
        self.addCleanup(pub._stop.set)
        return pub


class StatusPublisherTests(StatusTestBase):
    def test_status_publisher_status_schema_whitelist(self):
        pub = self._publisher(
            initial_state="SCHEDULED_WAIT",
            start_mode="before_release",
            scheduled_start_at="2026-06-01T08:00:00+08:00",
            scheduled_release_at="2026-06-01T09:00:00+08:00",
            step="scheduled_wait",
            detail="等待计划启动",
            posts=["上海", "北京"],
            target_post="上海",
            member_count=2,
            probe_warnings=["P-2 stale"],
            pid=4321,
            process_create_time=1234.5,
        )
        data = _read_json(self.status_path)
        self.assertEqual(set(data.keys()), set(STATUS_DEFAULTS.keys()))
        self.assertEqual(data["version"], 1)
        self.assertEqual(data["run_id"], "run-1")
        self.assertEqual(data["instance_id"], "inst")
        self.assertEqual(data["pid"], 4321)
        self.assertEqual(data["process_create_time"], 1234.5)
        self.assertEqual(data["state"], "SCHEDULED_WAIT")
        self.assertEqual(data["start_mode"], "before_release")
        self.assertEqual(data["scheduled_start_at"], "2026-06-01T08:00:00+08:00")
        self.assertEqual(data["scheduled_release_at"], "2026-06-01T09:00:00+08:00")
        self.assertEqual(data["member_count"], 2)
        self.assertEqual(data["target_post"], "上海")
        self.assertEqual(data["relay_alive"], False)
        self.assertEqual(data["chrome_running"], False)
        self.assertIsNone(data["budget_expires_at"])
        self.assertIsNone(data["lifetime_hard_cap_at"])
        self.assertEqual(data["run_elapsed_seconds"], 0)
        for forbidden in ("members", "password", "security_answers", "otp", "proxy_password",
                          "proxy_user", "USVISA_PASSWORD", "IPROYAL_PASS", "PROXY_PASS",
                          "KDL_PASS", "DECODO_PASS", "secret"):
            self.assertNotIn(forbidden, data)
        self.assertTrue(SECRET_MEMBER not in json.dumps(data, ensure_ascii=False))
        self.assertEqual(data["started_at"], data["updated_at"])

    def test_status_publisher_ignores_unknown_fields_and_never_leaks_members(self):
        pub = self._publisher()
        pub.update(
            detail="hello",
            members=[{"name": SECRET_MEMBER, "password": SECRET_PASSWORD}],
            password=SECRET_PASSWORD,
            security_answers=[SECRET_ANSWER],
            otp=SECRET_OTP,
            proxy_password=SECRET_PROXY_PASS,
            unknown_field="x",
        )
        pub.set_state("FIRST_SCREEN", step="first_screen", detail="首屏",
                      members=[SECRET_MEMBER], otp=SECRET_OTP, unexpected=1)
        data = _read_json(self.status_path)
        self.assertEqual(set(data.keys()), set(STATUS_DEFAULTS.keys()))
        self.assertEqual(data["detail"], "首屏")
        self.assertEqual(data["state"], "FIRST_SCREEN")
        for forbidden in ("members", "password", "security_answers", "otp",
                          "proxy_password", "unknown_field", "unexpected"):
            self.assertNotIn(forbidden, data)
        raw = self.status_path.read_text(encoding="utf-8")
        for secret in (SECRET_PASSWORD, SECRET_ANSWER, SECRET_OTP, SECRET_PROXY_PASS, SECRET_MEMBER):
            self.assertNotIn(secret, raw)

    def test_status_publisher_redacts_strings_lists_and_nested_fields(self):
        pub = self._publisher(initial_state="SELF_CHECK", detail=f"登录 {SECRET_PASSWORD} 失败")
        pub.update(
            last_error=f"answer={SECRET_ANSWER} otp={SECRET_OTP}",
            probe_warnings=[f"warn {SECRET_PROXY_PASS}"],
            missed_releases=[{"at": "2026-06-01T08:00:00+08:00", "post": SECRET_MEMBER,
                              "note": f"pw {SECRET_PASSWORD}"}],
            highlight={"date": "2027-01-12", "text": f"member {SECRET_MEMBER}"},
            exit_reason=f"bad {SECRET_OTP}",
            state="WATCH",
        )
        raw = self.status_path.read_text(encoding="utf-8")
        for secret in (SECRET_PASSWORD, SECRET_ANSWER, SECRET_OTP, SECRET_PROXY_PASS, SECRET_MEMBER):
            self.assertNotIn(secret, raw)
        data = _read_json(self.status_path)
        self.assertIn("[REDACTED]", data["detail"])
        self.assertIn("[REDACTED]", data["last_error"])
        self.assertIn("[REDACTED]", data["probe_warnings"][0])
        self.assertIn("[REDACTED]", data["missed_releases"][0]["post"])
        self.assertIn("[REDACTED]", data["highlight"]["text"])
        self.assertIn("[REDACTED]", data["exit_reason"])

    def test_status_publisher_immediate_write_on_state_change(self):
        pub = self._publisher(initial_state="SELF_CHECK", step="self_check", detail="启动自检")
        first = _read_json(self.status_path)
        self.assertEqual((first["state"], first["step"], first["detail"]),
                         ("SELF_CHECK", "self_check", "启动自检"))
        pub.set_state("FIRST_SCREEN", step="first_screen", detail="首屏检查")
        immediate = _read_json(self.status_path)
        self.assertEqual((immediate["state"], immediate["step"], immediate["detail"]),
                         ("FIRST_SCREEN", "first_screen", "首屏检查"))
        self.assertIsNone(immediate["exit_code"])
        pub.update(detail="二次更新", chrome_running=True, chrome_pid=5555)
        again = _read_json(self.status_path)
        self.assertEqual(again["detail"], "二次更新")
        self.assertTrue(again["chrome_running"])
        self.assertEqual(again["chrome_pid"], 5555)
        pub.finalize(exit_code=0, exit_reason="done", failed_stage=None, state="DONE")
        final = _read_json(self.status_path)
        self.assertEqual(final["exit_code"], 0)
        self.assertEqual(final["exit_reason"], "done")
        self.assertEqual(final["state"], "DONE")

    def test_status_publisher_heartbeat_during_blocking_wait(self):
        counter = {"n": 0}
        lock = threading.Lock()
        original = status_mod.atomic_write_json
        payloads: list[dict] = []

        def wrapped(path, payload, **kwargs):
            with lock:
                counter["n"] += 1
                payloads.append(dict(payload))
            return original(path, payload, **kwargs)

        with mock.patch.object(status_mod, "atomic_write_json", side_effect=wrapped):
            pub = self._publisher(initial_state="SCHEDULED_WAIT", step="scheduled_wait",
                                  detail="等待计划启动", heartbeat_seconds=0.03)
            with lock:
                counter["n"] = 0
                payloads.clear()
            blocker = threading.Event()
            blocker.wait(0.35)
            with lock:
                beats = counter["n"]
                seen_states = {item.get("state") for item in payloads}
            self.assertGreaterEqual(beats, 3)
            self.assertEqual(seen_states, {"SCHEDULED_WAIT"})
            self.assertTrue(pub._thread.is_alive())
            pub.finalize(exit_code=2, exit_reason="stdin_exit", failed_stage=None, state="STOPPED")
            pub._thread.join(timeout=1.0)
            self.assertFalse(pub._thread.is_alive())
            with lock:
                after_final = counter["n"]
            blocker.wait(0.12)
            with lock:
                self.assertEqual(counter["n"], after_final)
        data = _read_json(self.status_path)
        self.assertEqual(data["exit_code"], 2)
        self.assertEqual(data["exit_reason"], "stdin_exit")
        self.assertEqual(data["state"], "STOPPED")

    def test_status_publisher_scheduled_wait_elapsed_zero_until_self_check(self):
        clock = {"now": 5000.0}

        def fake_mono():
            return clock["now"]

        with mock.patch.object(status_mod.time, "monotonic", side_effect=fake_mono):
            pub = self._publisher(
                initial_state="SCHEDULED_WAIT",
                start_mode="before_release",
                scheduled_start_at="2026-06-01T08:00:00+08:00",
                scheduled_release_at="2026-06-01T09:00:00+08:00",
                step="scheduled_wait",
                detail="等待计划启动",
            )
            self.assertEqual(pub.snapshot()["run_elapsed_seconds"], 0)
            self.assertEqual(_read_json(self.status_path)["run_elapsed_seconds"], 0)
            clock["now"] = 5120.0
            pub.update(detail="等待中")
            self.assertEqual(pub.snapshot()["run_elapsed_seconds"], 0)
            self.assertEqual(_read_json(self.status_path)["run_elapsed_seconds"], 0)
            clock["now"] = 5130.0
            pub.set_state("SELF_CHECK", step="self_check", detail="启动自检")
            self.assertEqual(pub.snapshot()["run_elapsed_seconds"], 0)
            self.assertEqual(_read_json(self.status_path)["run_elapsed_seconds"], 0)
            clock["now"] = 5172.9
            pub.update(detail="自检中")
            self.assertEqual(_read_json(self.status_path)["run_elapsed_seconds"], 42)
            clock["now"] = 5200.0
            pub.finalize(exit_code=1, exit_reason="self_check_failed", failed_stage="SELF_CHECK",
                         state="STOPPED", last_error="probe failed")
            final = _read_json(self.status_path)
            self.assertEqual(final["run_elapsed_seconds"], 70)

    def test_status_publisher_direct_transition_from_scheduled_wait_counts_from_transition(self):
        clock = {"now": 100.0}
        with mock.patch.object(status_mod.time, "monotonic", side_effect=lambda: clock["now"]):
            pub = self._publisher(initial_state="SCHEDULED_WAIT", step="scheduled_wait")
            clock["now"] = 400.0
            pub.update(state="SELF_CHECK")
            self.assertEqual(pub.snapshot()["run_elapsed_seconds"], 0)
            clock["now"] = 405.0
            pub.update(detail="x")
            self.assertEqual(pub.snapshot()["run_elapsed_seconds"], 5)

    def test_status_publisher_finalize_idempotent_and_redacts_last_error(self):
        pub = self._publisher()
        pub.finalize(exit_code=1, exit_reason="login_failed", failed_stage="LOGIN",
                     state="STOPPED", last_error=f"bad {SECRET_PASSWORD}")
        first = pub.snapshot()
        pub.finalize(exit_code=0, exit_reason="done", failed_stage=None, state="DONE")
        self.assertEqual(pub.snapshot(), first)
        data = _read_json(self.status_path)
        self.assertEqual(data["exit_code"], 1)
        self.assertEqual(data["failed_stage"], "LOGIN")
        self.assertIn("[REDACTED]", data["last_error"])
        self.assertNotIn(SECRET_PASSWORD, self.status_path.read_text(encoding="utf-8"))
        self.assertTrue(pub.finalized)
        # finalized 后 update 被忽略
        pub.update(detail="ignored", state="WATCH")
        self.assertEqual(pub.snapshot()["state"], "STOPPED")
        self.assertEqual(_read_json(self.status_path)["detail"], first["detail"])

    def test_status_publisher_finalize_failure_logs_and_raises(self):
        original = status_mod.atomic_write_json

        def flaky(path, payload, **kwargs):
            if payload.get("exit_code") is not None:
                raise OSError("disk full")
            return original(path, payload, **kwargs)

        pub = self._publisher()
        with mock.patch.object(status_mod, "atomic_write_json", side_effect=flaky):
            with self.assertRaises(OSError):
                pub.finalize(exit_code=2, exit_reason="stdin_exit", failed_stage=None,
                             state="STOPPED", last_error="stop")
        self.assertTrue(pub.finalized)
        self.assertTrue(any("status_finalize_failed: OSError" in msg for _lvl, msg in self.logs), self.logs)
        # 写失败后再次 finalize 保持幂等不重复抛错
        pub.finalize(exit_code=0, exit_reason="done")
        snap = pub.snapshot()
        self.assertEqual(snap["exit_code"], 2)
        self.assertEqual(snap["state"], "STOPPED")
        # 失败前文件仍是上一版非终态
        data = _read_json(self.status_path)
        self.assertIsNone(data["exit_code"])

    def test_status_publisher_heartbeat_failure_only_logs(self):
        original = status_mod.atomic_write_json
        fail = {"on": False}

        def flaky(path, payload, **kwargs):
            if fail["on"]:
                raise PermissionError("denied")
            return original(path, payload, **kwargs)

        pub = self._publisher()
        with mock.patch.object(status_mod, "atomic_write_json", side_effect=flaky):
            fail["on"] = True
            pub.update(detail="write fail")
            self.assertEqual(pub.snapshot()["detail"], "write fail")
            self.assertTrue(any("status_heartbeat_write_failed: PermissionError" in msg
                                for _lvl, msg in self.logs), self.logs)
            with self.assertRaises(PermissionError):
                pub.finalize(exit_code=1, exit_reason="unexpected_error", failed_stage="RUNNING",
                             state="STOPPED")
        self.assertTrue(any("status_finalize_failed: PermissionError" in msg
                            for _lvl, msg in self.logs), self.logs)


class EvidenceAndPermissionsTests(StatusTestBase):
    def test_status_and_evidence_permissions_700_600_v7(self):
        # 即使目录事先宽权限，prepare 后恢复 0700
        os.chmod(self.layout.workdir, 0o755)
        self.layout.prepare()
        pub = self._publisher(
            initial_state="SELF_CHECK", step="self_check", detail="启动自检",
            posts=["上海"], target_post="上海", member_count=1,
        )
        pub.update(state="WATCH", detail=f"token {SECRET_PASSWORD}")
        pub.finalize(exit_code=1, exit_reason="first_screen_blocked",
                     failed_stage="FIRST_SCREEN", state="STOPPED", last_error=SECRET_ANSWER)

        shot = self.ev.write_screenshot("a.png", b"\x89PNG\r\n\x1a\n")
        page = self.ev.write_page("p.html", f"<html>{SECRET_PASSWORD}</html>")
        snap = self.ev.write_snapshot("s.json", {"member": SECRET_MEMBER})
        cj = self.ev.write_confirmation_json({"name": SECRET_MEMBER, "otp": SECRET_OTP})
        ct = self.ev.write_confirmation_text(f"confirm {SECRET_ANSWER}")
        st = self.ev.copy_state({"state": "WATCH", "password": SECRET_PASSWORD})
        self.ev.log("INFO", f"login {SECRET_PASSWORD} answer {SECRET_ANSWER} otp {SECRET_OTP}")
        self.ev.event("state", {"password": SECRET_PASSWORD, "member": SECRET_MEMBER,
                                "proxy_pass": SECRET_PROXY_PASS})

        for directory in [self.layout.workdir, self.layout.state_dir, self.layout.runs_dir,
                          self.layout.probes_dir, self.layout.profiles_dir, self.ev.dir,
                          self.ev.dir / "screenshots", self.ev.dir / "page",
                          self.ev.dir / "state-snapshots"]:
            self.assertTrue(directory.is_dir(), directory)
            self.assertEqual(_mode(directory), 0o700, directory)
        for file_path in [self.status_path, self.ev.dir / "run.log", self.ev.dir / "events.jsonl",
                          shot, page, snap, cj, ct, st]:
            self.assertTrue(file_path.is_file(), file_path)
            self.assertEqual(_mode(file_path), 0o600, file_path)

        texts = [
            self.status_path.read_text(encoding="utf-8"),
            (self.ev.dir / "run.log").read_text(encoding="utf-8"),
            (self.ev.dir / "events.jsonl").read_text(encoding="utf-8"),
            page.read_text(encoding="utf-8"),
            snap.read_text(encoding="utf-8"),
            cj.read_text(encoding="utf-8"),
            ct.read_text(encoding="utf-8"),
            st.read_text(encoding="utf-8"),
        ]
        for text in texts:
            for secret in (SECRET_PASSWORD, SECRET_ANSWER, SECRET_OTP,
                           SECRET_PROXY_PASS, SECRET_MEMBER):
                self.assertNotIn(secret, text)

    def test_layout_prepare_keeps_runs_evidence_without_creating_extra_files(self):
        before = sorted(p.relative_to(self.layout.workdir) for p in self.layout.workdir.rglob("*"))
        self.layout.prepare()
        after = sorted(p.relative_to(self.layout.workdir) for p in self.layout.workdir.rglob("*"))
        self.assertEqual(before, after)

    def test_evidence_cleanup_old_respects_retention_and_current(self):
        old_dir = self.layout.runs_dir / "20250101-000000"
        old_dir.mkdir(mode=0o700)
        (old_dir / "status.json").write_text("{}", encoding="utf-8")
        past = time.time() - 10 * 86400
        os.utime(old_dir, (past, past))
        removed = self.ev.cleanup_old(7, keep_current=True)
        self.assertEqual(removed, 1)
        self.assertFalse(old_dir.exists())
        self.assertTrue(self.ev.dir.exists())
        self.assertEqual(self.ev.cleanup_old(-1), 0)


if __name__ == "__main__":
    unittest.main()
