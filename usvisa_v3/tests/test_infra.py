"""活动登记、锁、输入端口、防休眠、探针、脱敏与证据（离线）测试。"""
from __future__ import annotations

import json
import os
import stat
import tempfile
import threading
import time
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import psutil

from usvisa_v3 import locks, power, probes
from usvisa_v3.alerts import AlertWorker, TITLE_PREFIX, notification_script, osascript_quote
from usvisa_v3.evidence import (
    RunEvidence, atomic_write_json, iso_local, read_json,
)
from usvisa_v3.input_port import InputPort
from usvisa_v3.locks import (
    LockError, ProfileOccupied, SingleInstanceLock, check_profile_lock,
    cleanup_owned_chrome, cleanup_stale_fresh_profiles,
)
from usvisa_v3.paths import (
    DEFAULT_ACTIVE_DIR, Layout, ensure_dir, ensure_private_file, validate_private_mode,
)
from usvisa_v3.probes import (
    ProbeError, account_fingerprint, load_probe, member_fingerprint,
    probe_passed, session_fingerprint,
)
from usvisa_v3.redact import Redactor
from usvisa_v3.registry import (
    CLAIM_FIELDS, ActiveRegistry, Claim, RegistryConflict, RegistryError,
)


def _tmpdir(case: unittest.TestCase) -> Path:
    base = Path(tempfile.mkdtemp(prefix="usvisa-infra-"))
    case.addCleanup(lambda: __import__("shutil").rmtree(base, ignore_errors=True))
    return base


def _live_claim(instance_id="acct-a", **over):
    pid = os.getpid()
    ct = psutil.Process(pid).create_time()
    raw = dict(instance_id=instance_id, pid=pid, process_create_time=ct,
               account_fp="sha256:" + "a" * 16, member_fps=("sha256:" + "1" * 16,),
               proxy_session_fp="sha256:" + "b" * 16, egress_ip="203.0.113.7",
               workdir_real="/tmp/usvisa-work-a")
    raw.update(over)
    return Claim(**raw)


class ActiveRegistryTests(unittest.TestCase):
    def test_register_creates_private_files_and_whitelist_fields(self):
        tmp = _tmpdir(self)
        active = tmp / "active"
        reg = ActiveRegistry(active)
        self.assertEqual(stat.S_IMODE(active.stat().st_mode), 0o700)
        claim = _live_claim()
        reg.register(claim)
        self.assertEqual(stat.S_IMODE(reg.path.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(reg.lock_path.stat().st_mode), 0o600)
        data = json.loads(reg.path.read_text(encoding="utf-8"))
        self.assertEqual(data["version"], 1)
        self.assertEqual(len(data["claims"]), 1)
        entry = data["claims"][0]
        self.assertEqual(set(entry.keys()), set(CLAIM_FIELDS))
        self.assertEqual(entry["instance_id"], "acct-a")
        self.assertEqual(entry["member_fps"], ["sha256:" + "1" * 16])
        self.assertEqual(set(claim.to_dict().keys()), set(CLAIM_FIELDS))
        for banned in ("password", "secret", "answers", "proxy_pass"):
            self.assertNotIn(banned, json.dumps(data).lower())
        self.assertEqual(reg.read_claims()[0]["instance_id"], "acct-a")

    def test_register_conflicts_each_field(self):
        tmp = _tmpdir(self)
        reg = ActiveRegistry(tmp / "active")
        reg.register(_live_claim("acct-a"))
        cases = [
            ("instance_id", dict(instance_id="acct-a", account_fp="sha256:" + "c" * 16,
                                 member_fps=("sha256:" + "2" * 16,), proxy_session_fp="sha256:" + "d" * 16,
                                 egress_ip="203.0.113.8", workdir_real="/tmp/other-a")),
            ("account_fp", dict(instance_id="acct-b", account_fp="sha256:" + "a" * 16,
                                member_fps=("sha256:" + "2" * 16,), proxy_session_fp="sha256:" + "d" * 16,
                                egress_ip="203.0.113.8", workdir_real="/tmp/other-b")),
            ("member_fps", dict(instance_id="acct-b", account_fp="sha256:" + "c" * 16,
                                member_fps=("sha256:" + "1" * 16,), proxy_session_fp="sha256:" + "d" * 16,
                                egress_ip="203.0.113.8", workdir_real="/tmp/other-b")),
            ("proxy_session_fp", dict(instance_id="acct-b", account_fp="sha256:" + "c" * 16,
                                      member_fps=("sha256:" + "2" * 16,), proxy_session_fp="sha256:" + "b" * 16,
                                      egress_ip="203.0.113.8", workdir_real="/tmp/other-b")),
            ("egress_ip", dict(instance_id="acct-b", account_fp="sha256:" + "c" * 16,
                               member_fps=("sha256:" + "2" * 16,), proxy_session_fp="sha256:" + "d" * 16,
                               egress_ip="203.0.113.7", workdir_real="/tmp/other-b")),
            ("workdir_real", dict(instance_id="acct-b", account_fp="sha256:" + "c" * 16,
                                  member_fps=("sha256:" + "2" * 16,), proxy_session_fp="sha256:" + "d" * 16,
                                  egress_ip="203.0.113.8", workdir_real="/tmp/usvisa-work-a")),
        ]
        for kind, over in cases:
            with self.subTest(kind=kind):
                with self.assertRaises(RegistryConflict) as cm:
                    reg.register(_live_claim(**over))
                self.assertEqual(cm.exception.kind, kind)
                self.assertEqual(cm.exception.instance_id, "acct-a")
        self.assertEqual(len(reg.read_claims()), 1)

    def test_register_second_distinct_claim_allowed(self):
        tmp = _tmpdir(self)
        reg = ActiveRegistry(tmp / "active")
        reg.register(_live_claim("acct-a"))
        reg.register(_live_claim("acct-b", account_fp="sha256:" + "c" * 16,
                                 member_fps=("sha256:" + "2" * 16,),
                                 proxy_session_fp="sha256:" + "d" * 16,
                                 egress_ip="203.0.113.8", workdir_real="/tmp/usvisa-work-b"))
        self.assertEqual({c["instance_id"] for c in reg.read_claims()}, {"acct-a", "acct-b"})

    def test_stale_claim_cleaned_including_pid_reuse(self):
        tmp = _tmpdir(self)
        reg = ActiveRegistry(tmp / "active")
        pid = os.getpid()
        ct = psutil.Process(pid).create_time()
        stale_ct = _live_claim("stale-ct", process_create_time=ct + 5.0,
                               account_fp="sha256:" + "c" * 16,
                               member_fps=("sha256:" + "2" * 16,),
                               proxy_session_fp="sha256:" + "d" * 16,
                               egress_ip="203.0.113.8", workdir_real="/tmp/other")
        reg.register(stale_ct)
        self.assertEqual(len(reg.read_claims()), 1)
        # 注册新 claim 会把创建时间不匹配的旧记录清理（不与之冲突）
        reg.register(_live_claim("fresh", workdir_real="/tmp/usvisa-work-b"))
        ids = [c["instance_id"] for c in reg.read_claims()]
        self.assertEqual(ids, ["fresh"])

    def test_dead_pid_claim_cleaned(self):
        tmp = _tmpdir(self)
        reg = ActiveRegistry(tmp / "active")
        dead = _live_claim("dead", pid=999999, process_create_time=1.0,
                           member_fps=("sha256:" + "1" * 16,))
        reg.register(dead)
        # 同 account_fp 新 claim 注册成功 => 死 PID 记录已清理
        reg.register(_live_claim("new", account_fp=dead.account_fp,
                                 member_fps=dead.member_fps, proxy_session_fp="sha256:" + "e" * 16,
                                 egress_ip="203.0.113.9", workdir_real="/tmp/usvisa-work-c"))
        self.assertEqual([c["instance_id"] for c in reg.read_claims()], ["new"])

    def test_release_exact_match_only_and_idempotent(self):
        tmp = _tmpdir(self)
        reg = ActiveRegistry(tmp / "active")
        a = _live_claim("acct-a")
        b = _live_claim("acct-b", account_fp="sha256:" + "c" * 16,
                        member_fps=("sha256:" + "2" * 16,),
                        proxy_session_fp="sha256:" + "d" * 16,
                        egress_ip="203.0.113.8", workdir_real="/tmp/usvisa-work-b")
        reg.register(a)
        reg.register(b)
        # key 不完全匹配不删除
        reg.release(("acct-a", a.pid, a.process_create_time + 1.0))
        self.assertEqual(len(reg.read_claims()), 2)
        reg.release(a.key())
        self.assertEqual([c["instance_id"] for c in reg.read_claims()], ["acct-b"])
        reg.release(a.key())
        self.assertEqual([c["instance_id"] for c in reg.read_claims()], ["acct-b"])
        reg.release(b.key())
        self.assertEqual(reg.read_claims(), [])

    def test_permissions_too_wide_or_corrupt_fail_closed_unchanged(self):
        tmp = _tmpdir(self)
        active = tmp / "active"
        reg = ActiveRegistry(active)
        os.chmod(active, 0o755)
        with self.assertRaises(RegistryError):
            ActiveRegistry(active)
        os.chmod(active, 0o700)
        reg.register(_live_claim())
        original = reg.path.read_text(encoding="utf-8")
        os.chmod(reg.path, 0o644)
        with self.assertRaises(RegistryError):
            reg.read_claims()
        os.chmod(reg.path, 0o600)
        # JSON 损坏不覆盖
        reg.path.write_text("{bad", encoding="utf-8")
        with self.assertRaises(RegistryError):
            reg.register(_live_claim("new", account_fp="sha256:" + "c" * 16,
                                     member_fps=("sha256:" + "2" * 16,),
                                     proxy_session_fp="sha256:" + "d" * 16,
                                     egress_ip="203.0.113.8", workdir_real="/tmp/usvisa-work-b"))
        self.assertEqual(reg.path.read_text(encoding="utf-8"), "{bad")
        # 版本/未知字段/缺失字段均 fail-closed
        for payload in (
            {"version": 2, "claims": []},
            {"version": 1, "claims": "x"},
            {"version": 1, "claims": [dict(_live_claim().to_dict(), password="x")]},
            {"version": 1, "claims": [{k: v for k, v in _live_claim().to_dict().items() if k != "pid"}]},
            {"version": 1, "claims": [dict(_live_claim().to_dict(), pid=True)]},
            {"version": 1, "claims": [dict(_live_claim().to_dict(), account_fp="plain")]},
            {"version": 1, "claims": [dict(_live_claim().to_dict(), member_fps="x")]},
            {"version": 1, "claims": [dict(_live_claim().to_dict(), egress_ip=7)]},
        ):
            reg.path.write_text(json.dumps(payload), encoding="utf-8")
            with self.assertRaises(RegistryError):
                reg.read_claims()

    def test_active_dir_is_file_or_symlink_rejected(self):
        tmp = _tmpdir(self)
        f = tmp / "file"
        f.write_text("x", encoding="utf-8")
        with self.assertRaises(RegistryError):
            ActiveRegistry(f)
        real = tmp / "real"
        real.mkdir(mode=0o700)
        link = tmp / "link"
        link.symlink_to(real)
        with self.assertRaises(RegistryError):
            ActiveRegistry(link)

    def test_default_active_dir_is_fixed_path(self):
        self.assertEqual(DEFAULT_ACTIVE_DIR, Path.home() / ".usvisa_v3" / "active")


class LocksTests(unittest.TestCase):
    def test_single_instance_lock_exclusive_reentrant_release(self):
        tmp = _tmpdir(self)
        path = tmp / "state" / "run.lock"
        first = SingleInstanceLock(path)
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        first.acquire()
        first.acquire()
        second = SingleInstanceLock(path)
        with self.assertRaises(LockError):
            second.acquire()
        first.release()
        # 仍持有一层，其他锁仍失败
        with self.assertRaises(LockError):
            second.acquire()
        first.release()
        second.acquire()
        second.release()
        with SingleInstanceLock(path) as lock:
            self.assertIsInstance(lock, SingleInstanceLock)
        self.assertEqual(stat.S_IMODE(tmp.stat().st_mode), 0o700)

    def _fake_proc(self, pid=4242, alive=True, cmdline=None, status="running"):
        info = {"pid": pid, "name": "Google Chrome", "cmdline": cmdline or [],
                "running": alive, "zombie": status == "zombie"}
        return info

    def _run_with_fakes(self, monkeypatch, info):
        proc = SimpleNamespace(info=info, terminate_calls=0, kill_calls=0, alive=True)
        proc.is_running = lambda: proc.alive
        proc.status = lambda: "running" if proc.alive else "zombie"

        def terminate():
            proc.terminate_calls += 1
            proc.alive = False

        def kill():
            proc.kill_calls += 1
            proc.alive = False

        proc.terminate = terminate
        proc.kill = kill
        return proc

    def test_check_profile_lock_occupied_and_stale_removed(self):
        tmp = _tmpdir(self)
        profile = tmp / "profiles" / "persistent"
        profile.mkdir(parents=True)
        lock = profile / "SingletonLock"
        lock.symlink_to("host-12345")
        proc = SimpleNamespace(is_running=lambda: True, status=lambda: "running",
                               cmdline=lambda: ["Google Chrome", f"--user-data-dir={profile}", "--usvisa-v3"])
        with mock.patch.object(psutil, "Process", return_value=proc):
            with self.assertRaises(ProfileOccupied):
                check_profile_lock(profile)
        # 进程不再引用本 profile => 陈旧锁删除
        proc2 = SimpleNamespace(is_running=lambda: True, status=lambda: "running",
                                cmdline=lambda: ["Google Chrome", "--user-data-dir=/other"])
        with mock.patch.object(psutil, "Process", return_value=proc2):
            check_profile_lock(profile)
        self.assertFalse(lock.exists() or lock.is_symlink())
        # 无锁直接通过
        check_profile_lock(profile)

    def test_check_profile_lock_dead_or_zombie_removed(self):
        tmp = _tmpdir(self)
        profile = tmp / "profiles" / "persistent"
        profile.mkdir(parents=True)
        lock = profile / "SingletonLock"
        lock.symlink_to("host-555")
        dead = SimpleNamespace(is_running=lambda: False, status=lambda: "zombie", cmdline=lambda: [])
        with mock.patch.object(psutil, "Process", return_value=dead):
            check_profile_lock(profile)
        self.assertFalse(lock.is_symlink())

    def test_check_profile_lock_non_symlink_removed_when_no_owner(self):
        tmp = _tmpdir(self)
        profile = tmp / "profiles" / "persistent"
        profile.mkdir(parents=True)
        lock = profile / "SingletonLock"
        lock.write_text("garbage", encoding="utf-8")
        check_profile_lock(profile)
        self.assertFalse(lock.exists())

    def test_cleanup_stale_fresh_profiles_keeps_current_and_occupied(self):
        tmp = _tmpdir(self)
        layout = Layout(tmp / "work")
        layout.runs_dir.mkdir(parents=True)
        old = layout.runs_dir / "20260101-000000"
        (old / "profile").mkdir(parents=True)
        keep = layout.runs_dir / "keep"
        (keep / "profile").mkdir(parents=True)
        occupied = layout.runs_dir / "occupied"
        (occupied / "profile").mkdir(parents=True)
        (occupied / "profile" / "SingletonLock").symlink_to("host-999")
        proc = SimpleNamespace(is_running=lambda: True, status=lambda: "running",
                               cmdline=lambda: ["Chrome", f"--user-data-dir={occupied / 'profile'}", "--usvisa-v3"])
        with mock.patch.object(psutil, "Process", return_value=proc):
            removed = cleanup_stale_fresh_profiles(layout, keep_run_dir=keep)
        self.assertEqual(removed, 1)
        self.assertFalse((old / "profile").exists())
        self.assertTrue((keep / "profile").exists())
        self.assertTrue(occupied.exists())

    def test_cleanup_owned_chrome_only_matches_workdir_and_flag(self):
        tmp = _tmpdir(self)
        work = (tmp / "inst-a").resolve()
        other = (tmp / "inst-b").resolve()

        class P:
            def __init__(self, info, alive=True):
                self.info = info
                self.alive = alive
                self.terminated = 0
                self.killed = 0

            def is_running(self):
                return self.alive

            def status(self):
                return "running" if self.alive else "zombie"

            def terminate(self):
                self.terminated += 1
                self.alive = False

            def kill(self):
                self.killed += 1

        owned = P({"pid": 1, "name": "Google Chrome", "cmdline": [
            "--usvisa-v3", f"--user-data-dir={work / 'profiles' / 'persistent'}", "--foo"]})
        child = P({"pid": 2, "name": "Google Chrome", "cmdline": [
            "--usvisa-v3", f"--user-data-dir={work / 'profiles' / 'persistent'}", "--type=renderer"]})
        no_flag = P({"pid": 3, "name": "Google Chrome", "cmdline": [
            f"--user-data-dir={work / 'profiles' / 'persistent'}"]})
        other_inst = P({"pid": 4, "name": "Google Chrome", "cmdline": [
            "--usvisa-v3", f"--user-data-dir={other / 'profiles' / 'persistent'}"]})
        safari = P({"pid": 5, "name": "Safari", "cmdline": ["--usvisa-v3", f"--user-data-dir={work}"]})
        allp = [owned, child, no_flag, other_inst, safari]
        n = cleanup_owned_chrome(work, proc_iter=lambda attrs: allp, wait_seconds=0.0)
        self.assertEqual(n, 1)
        self.assertEqual(owned.terminated, 1)
        self.assertEqual(owned.killed, 0)
        self.assertEqual((child.terminated, no_flag.terminated, other_inst.terminated, safari.terminated),
                         (0, 0, 0, 0))


class InputPortTests(unittest.TestCase):
    def test_single_mode_enter_on_lines_and_no_exit_on_eof(self):
        import io
        calls = []
        port = InputPort("single", lambda cmd, eof=False: calls.append((cmd, eof)),
                         stream=io.StringIO("\nhello\n"), start=False)
        port._run()
        self.assertEqual(calls, [("enter", False), ("enter", False)])

    def test_worker_mode_commands_unknown_and_eof_exit(self):
        import io
        calls, logs = [], []
        port = InputPort("worker", lambda cmd, eof=False: calls.append((cmd, eof)),
                         stream=io.StringIO(" ACK \nrecheck\nunknown\n\nstart\nexit\n"),
                         log_fn=lambda lvl, msg: logs.append((lvl, msg)), start=False)
        port._run()
        self.assertEqual(calls, [("ack", False), ("recheck", False), ("start", False),
                                 ("exit", False), ("exit", True)])
        self.assertEqual(len(logs), 1)
        self.assertIn("unknown", logs[0][1])

    def test_worker_eof_and_callback_exception_swallowed(self):
        import io
        calls = []
        def cb(cmd, eof=False):
            calls.append((cmd, eof))
            raise RuntimeError("boom")
        port = InputPort("worker", cb, stream=io.StringIO(""), start=False)
        port._run()
        self.assertEqual(calls, [("exit", True)])

    def test_worker_ignore_eof_does_not_dispatch_exit(self):
        import io
        calls = []
        port = InputPort("worker", lambda cmd, eof=False: calls.append((cmd, eof)),
                         stream=io.StringIO("ack\n"), start=False, ignore_eof=True)
        port._run()
        self.assertEqual(calls, [("ack", False)])

    def test_invalid_mode_and_stop(self):
        with self.assertRaises(ValueError):
            InputPort("bad", lambda c, eof=False: None, start=False)
        import io
        import threading
        entered = threading.Event()
        stream = mock.MagicMock()
        stream.readline.side_effect = lambda: (entered.set(), time.sleep(0.05), "")[2]
        port = InputPort("worker", lambda c, eof=False: None, stream=stream, start=True)
        entered.wait(1.0)
        port.stop()
        self.assertFalse(port._thread.is_alive())


class PowerTests(unittest.TestCase):
    def test_assertion_contains_pid(self):
        self.assertTrue(power.assertion_contains_pid(
            "   pid 777(caffeinate): [0x1] 00:00:01 PreventUserIdleSystemSleep named: \"x\"", 777))
        self.assertFalse(power.assertion_contains_pid(
            "   pid 778(caffeinate): [0x1] 00:00:01 PreventUserIdleSystemSleep", 777))
        # 邻近块匹配
        text = "PreventUserIdleSystemSleep\n  owner: caffeinate pid 888\n"
        self.assertTrue(power.assertion_contains_pid(text, 888))
        self.assertFalse(power.assertion_contains_pid("nothing", 888))

    def _proc(self, poll=None, terminate=False):
        class FP:
            pid = 777
            def __init__(self):
                self._poll = poll
                self.terminated = 0
                self.killed = 0
                self.waited = 0
            def poll(self):
                return self._poll
            def terminate(self):
                self.terminated += 1
                self.waited += 1
                self._poll = 0
            def wait(self, timeout=None):
                if self._poll is None:
                    raise TimeoutError()
                return 0
            def kill(self):
                self.killed += 1
                self._poll = 0
        return FP()

    def test_start_ok_with_matching_assertion(self):
        proc = self._proc()
        popen = mock.MagicMock(return_value=proc)
        text = "PreventUserIdleSystemSleep\n pid 777(caffeinate)\n"
        caf = power.Caffeinate(123, popen=popen, sleep=lambda s: None,
                               pid_alive=lambda pid: True, pmset_runner=lambda: text)
        res = caf.start()
        self.assertEqual(res, power.PowerCheck(True, detail="assertion_ok"))
        args = popen.call_args[0][0]
        self.assertEqual(args, ["caffeinate", "-dimsu", "-w", "123"])
        self.assertEqual(caf.pid, 777)
        caf.stop()
        self.assertEqual(proc.terminated, 1)
        self.assertIsNone(caf.proc)

    def test_start_failures(self):
        def bad_popen(*a, **k):
            raise OSError("missing")
        caf = power.Caffeinate(popen=bad_popen, sleep=lambda s: None)
        self.assertEqual(caf.start(), power.PowerCheck(False, detail="caffeinate_start_failed"))
        proc = self._proc(poll=1)
        caf2 = power.Caffeinate(popen=lambda *a, **k: proc, sleep=lambda s: None)
        self.assertEqual(caf2.start().detail, "caffeinate_exited")
        proc = self._proc()
        caf3 = power.Caffeinate(popen=lambda *a, **k: proc, sleep=lambda s: None, pid_alive=lambda pid: False)
        self.assertEqual(caf3.start().detail, "caffeinate_not_alive")

    def test_start_degraded_and_missing_assertion(self):
        proc = self._proc()
        caf = power.Caffeinate(popen=lambda *a, **k: proc, sleep=lambda s: None,
                               pid_alive=lambda pid: True, pmset_runner=lambda: None)
        res = caf.start()
        self.assertTrue(res.ok and res.degraded)
        self.assertEqual(res.detail, "caffeinate_assertion=degraded")
        self.assertTrue(caf.degraded)
        # 断言列表无 PreventUserIdle => degraded
        proc2 = self._proc()
        caf2 = power.Caffeinate(popen=lambda *a, **k: proc2, sleep=lambda s: None,
                                pid_alive=lambda pid: True, pmset_runner=lambda: "other assertion")
        self.assertTrue(caf2.start().degraded)
        # 有其他 PreventUserIdle 但不是本 pid => assertion_missing
        proc3 = self._proc()
        caf3 = power.Caffeinate(popen=lambda *a, **k: proc3, sleep=lambda s: None,
                                pid_alive=lambda pid: True,
                                pmset_runner=lambda: " pid 999(caffeinate) PreventUserIdleSystemSleep")
        self.assertEqual(caf3.start(), power.PowerCheck(False, detail="assertion_missing"))

    def test_check_assertion_lost_and_after_start(self):
        proc = self._proc()
        caf = power.Caffeinate(popen=lambda *a, **k: proc, sleep=lambda s: None,
                               pid_alive=lambda pid: True,
                               pmset_runner=lambda: " pid 777(caffeinate) PreventUserIdleSystemSleep")
        caf.start()
        self.assertTrue(caf.check_assertion().ok)
        proc._poll = 0
        self.assertEqual(caf.check_assertion().detail, "caffeinate_lost")
        # 未启动
        self.assertEqual(power.Caffeinate().check_assertion().detail, "caffeinate_lost")

    def test_stop_kill_fallback_and_idempotent(self):
        proc = self._proc()
        proc._poll = None
        # wait 抛错 -> kill
        proc.wait = lambda timeout=None: (_ for _ in ()).throw(Exception("timeout"))
        caf = power.Caffeinate(popen=lambda *a, **k: proc, sleep=lambda s: None,
                               pid_alive=lambda pid: True, pmset_runner=lambda: "x")
        # 手动设置 proc 模拟已运行
        caf.proc = proc
        caf.stop()
        self.assertEqual(proc.terminated, 1)
        self.assertEqual(proc.killed, 1)
        caf.stop()


class ProbeRedactEvidenceTests(unittest.TestCase):
    def test_fingerprints(self):
        fp = account_fingerprint("  User@Example.com ")
        self.assertEqual(fp, account_fingerprint("user@example.com"))
        self.assertRegex(fp, r"^sha256:[0-9a-f]{16}$")
        m1 = member_fingerprint("  zhang   san ")
        m2 = member_fingerprint("ZHANG SAN")
        self.assertEqual(m1, m2)
        self.assertRegex(m1, r"^sha256:[0-9a-f]{16}$")
        s = session_fingerprint("Server.Example", "u", "sid")
        self.assertRegex(s, r"^sha256:[0-9a-f]{16}$")
        self.assertEqual(s, session_fingerprint("server.example", "u", "sid"))
        self.assertNotEqual(s, session_fingerprint("server.example", "u", "sid2"))

    def _probe_payload(self, fp, **over):
        raw = {"probe": "P-2", "completed_at": "2026-12-30T10:00:00+08:00",
               "account_fingerprint": fp, "result": "verified", "observations": {"adapter": {}}}
        raw.update(over)
        return raw

    def test_load_probe_rules(self):
        tmp = _tmpdir(self)
        layout = Layout(tmp / "work")
        layout.prepare()
        fp = account_fingerprint("user")
        self.assertIsNone(load_probe(layout, 2, fp))
        path = layout.probe_file(2)
        path.write_text(json.dumps(self._probe_payload(fp)), encoding="utf-8")
        os.chmod(path, 0o600)
        loaded = load_probe(layout, 2, fp)
        self.assertTrue(probe_passed(loaded))
        # 账号指纹不匹配 => None
        self.assertIsNone(load_probe(layout, 2, account_fingerprint("other")))
        # result 非 verified => None
        path.write_text(json.dumps(self._probe_payload(fp, result="failed")), encoding="utf-8")
        os.chmod(path, 0o600)
        self.assertIsNone(load_probe(layout, 2, fp))
        # 权限过宽 / 编号不符 / 缺时区 / JSON 损坏 / observations 非法 => ProbeError
        for payload_text, mode in (
            (None, 0o644),
            (json.dumps(self._probe_payload(fp, probe="P-3")), 0o600),
            (json.dumps(self._probe_payload(fp, completed_at="2026-12-30T10:00:00")), 0o600),
            (json.dumps(self._probe_payload(fp, completed_at="not-a-date")), 0o600),
            ("{bad", 0o600),
            (json.dumps(self._probe_payload(fp, observations=[])), 0o600),
            (json.dumps({"probe": "P-2"}), 0o600),
        ):
            if payload_text is not None:
                path.write_text(payload_text, encoding="utf-8")
            os.chmod(path, mode)
            with self.assertRaises(ProbeError):
                load_probe(layout, 2, fp)

    def test_redactor_longest_first_and_obj(self):
        r = Redactor(["abc", "abcdef", None, "x"])
        self.assertEqual(r.text("xx abcdef abc"), "xx [REDACTED] [REDACTED]")
        # 单字符不注册
        self.assertEqual(r.text("x"), "x")
        r.add("secret")
        self.assertEqual(r.obj({"k": "has secret", "n": 1, "l": ["secret", {"a": "secret"}]}),
                         {"k": "has [REDACTED]", "n": 1, "l": ["[REDACTED]", {"a": "[REDACTED]"}]})
        self.assertEqual(r.text(None), "")
        r.add_all(["tok1", "tok2"])
        self.assertIn("[REDACTED]", r.text("tok1/tok2"))

    def test_atomic_write_and_evidence(self):
        tmp = _tmpdir(self)
        path = tmp / "sub" / "x.json"
        atomic_write_json(path, {"b": 1, "a": "值"})
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(path.parent.stat().st_mode), 0o700)
        self.assertEqual(read_json(path), {"a": "值", "b": 1})
        self.assertRegex(iso_local(0.0), r"^\d{4}-\d{2}-\d{2}T")

        layout = Layout(tmp / "work", "inst-a")
        layout.prepare()
        red = Redactor(["topsecret", "16123"])
        ev = RunEvidence(layout, "run-1", "inst-a", red)
        self.assertEqual(stat.S_IMODE(ev.dir.stat().st_mode), 0o700)
        for sub in ("screenshots", "page", "state-snapshots"):
            self.assertTrue((ev.dir / sub).is_dir())
            self.assertEqual(stat.S_IMODE((ev.dir / sub).stat().st_mode), 0o700)
        ev.log("INFO", "login topsecret ok")
        ev.event("hit", {"password": "topsecret", "phone": "16123", "ok": "yes"})
        p = ev.write_page("x.txt", "body topsecret")
        s = ev.write_snapshot("s.json", {"password": "topsecret", "n": 2})
        cj = ev.write_confirmation_json({"code": "topsecret"})
        ct = ev.write_confirmation_text("conf topsecret")
        cs = ev.copy_state({"secret": "topsecret"})
        shot = ev.write_screenshot("a.png", b"\x89PNG")
        for f in (p, s, cj, ct, cs, shot):
            self.assertEqual(stat.S_IMODE(f.stat().st_mode), 0o600)
            if f.suffix != ".png":
                self.assertNotIn("topsecret", f.read_text(encoding="utf-8"))
        log_text = (ev.dir / "run.log").read_text(encoding="utf-8")
        self.assertIn("[inst-a]", log_text)
        self.assertNotIn("topsecret", log_text)
        ev_lines = [json.loads(x) for x in (ev.dir / "events.jsonl").read_text(encoding="utf-8").splitlines()]
        self.assertEqual(ev_lines[0]["instance_id"], "inst-a")
        self.assertNotIn("topsecret", json.dumps(ev_lines))
        self.assertNotIn("16123", json.dumps(ev_lines))
        # 清理旧目录，保留当前
        old = layout.runs_dir / "20000101-000000"
        old.mkdir()
        (old / "f.txt").write_text("x", encoding="utf-8")
        os.utime(old, (0, 0))
        removed = ev.cleanup_old(0)
        self.assertEqual(removed, 1)
        self.assertFalse(old.exists())
        self.assertTrue(ev.dir.exists())
        self.assertEqual(ev.cleanup_old(-1), 0)

    def test_validate_private_mode_and_layout(self):
        tmp = _tmpdir(self)
        f = tmp / "f"
        f.write_text("x", encoding="utf-8")
        os.chmod(f, 0o600)
        validate_private_mode(f, "f")
        os.chmod(f, 0o644)
        with self.assertRaises(ValueError):
            validate_private_mode(f, "f")
        link = tmp / "l"
        link.symlink_to(f)
        os.chmod(f, 0o600)
        with self.assertRaises(ValueError):
            validate_private_mode(link, "f")
        with self.assertRaises(ValueError):
            validate_private_mode(tmp, "dir")
        lay = Layout(tmp / "work", "inst")
        lay.prepare()
        for d in (tmp / "work", lay.state_dir, lay.runs_dir, lay.probes_dir, lay.profiles_dir):
            self.assertEqual(stat.S_IMODE(d.stat().st_mode), 0o700)
        self.assertEqual(lay.run_lock, lay.state_dir / "run.lock")
        self.assertEqual(lay.probe_file(4), lay.probes_dir / "P-4.json")
        ensure_dir(tmp / "other", 0o700)
        g = tmp / "other" / "g"
        g.write_text("x", encoding="utf-8")
        os.chmod(g, 0o644)
        ensure_private_file(g)
        self.assertEqual(stat.S_IMODE(g.stat().st_mode), 0o600)


class AlertWorkerTests(unittest.TestCase):
    def setUp(self):
        self.calls = []

    def _worker(self, **kw):
        kw.setdefault("start", False)
        kw.setdefault("notify_fn", lambda *a: self.calls.append(("notify",) + a))
        return AlertWorker("acct-a", **kw)

    def test_title_and_sound_and_strong_critical(self):
        self.assertEqual(TITLE_PREFIX, "美签守候 V4")
        self.assertEqual(osascript_quote('a "b" \\ c\n d'), 'a \\"b\\" \\\\ c d')
        script = notification_script("acct-a", 'msg "x"', "Glass")
        self.assertIn('with title "美签守候 V4 [acct-a]"', script)
        self.assertIn('sound name "Glass"', script)
        worker = self._worker()
        worker.raise_event("ev1", "strong", "人工验证：请处理")
        self.assertEqual(len(self.calls), 1)
        _, title, msg, sound = self.calls[0]
        self.assertEqual(title, "美签守候 V4 [acct-a]")
        self.assertEqual(msg, "人工验证：请处理")
        self.assertEqual(sound, "Glass")
        worker.raise_event("ev2", "critical", "预约成功")
        self.assertEqual(self.calls[-1][3], "Basso")
        # info 仅日志/事件
        logs, events = [], []
        w2 = self._worker(log_fn=lambda l, m: logs.append((l, m)),
                          event_fn=lambda k, d: events.append((k, d)))
        w2.raise_event("info1", "info", "普通信息")
        self.assertEqual(self.calls[-1][2], "预约成功")
        self.assertEqual(logs, [("INFO", "普通信息")])
        self.assertEqual(events[0][0], "alert_info")
        self.assertEqual(len(self.calls), 2)

    def test_dedupe_same_event_not_duplicated(self):
        worker = self._worker()
        worker.raise_event("ev", "strong", "第一次")
        worker.raise_event("ev", "strong", "第二次")
        self.assertEqual(len(worker._events), 1)
        self.assertTrue(worker._events["ev"].repeatable)
        self.assertEqual(worker._events["ev"].message, "第二次")

    def test_night_deferred_then_flush_summary(self):
        night = [True]
        logs, events = [], []
        worker = self._worker(is_night=lambda: night[0],
                              log_fn=lambda l, m: logs.append((l, m)),
                              event_fn=lambda k, d: events.append((k, d)))
        worker.raise_event("ev1", "strong", "需要人工验证")
        worker.raise_event("ev2", "critical", "预算将尽")
        self.assertEqual(self.calls, [])
        self.assertEqual({d["event_id"] for d in worker.deferred_alerts}, {"ev1", "ev2"})
        self.assertEqual({l for l, _ in logs}, {"WARNING", "ERROR"})
        night[0] = False
        worker.flush_deferred()
        self.assertEqual(len(self.calls), 1)
        _, title, msg, sound = self.calls[0]
        self.assertEqual(title, "美签守候 V4 [acct-a]")
        self.assertIn("夜间汇总", msg)
        self.assertIn("ev1", msg)
        self.assertIn("ev2", msg)
        self.assertEqual(sound, "Glass")
        self.assertEqual(worker.deferred_alerts, [])
        # 无延迟事件时不发送
        worker.flush_deferred()
        self.assertEqual(len(self.calls), 1)

    def test_fatal_event_night_no_sound_not_deferred(self):
        logs = []
        worker = self._worker(is_night=lambda: True, log_fn=lambda l, m: logs.append((l, m)))
        worker.fatal_event("exit1", "strong", "自检失败")
        self.assertEqual(self.calls, [])
        self.assertEqual(worker.deferred_alerts, [])
        self.assertTrue(any("自检失败" in m for _, m in logs))

    def test_ack_and_resolve_stop_repeats(self):
        worker = self._worker()
        worker.raise_event("ev", "strong", "x")
        worker.ack_all()
        self.assertTrue(worker._events["ev"].resolved)
        worker.raise_event("ev2", "strong", "y")
        worker.resolve_event("ev2")
        self.assertTrue(worker._events["ev2"].resolved)
        # resolve 不存在事件不报错
        worker.resolve_event("missing")

    def test_repeat_thread_and_max_repeats(self):
        runtime = SimpleNamespace(alert_repeat_seconds=0.05, alert_max_repeats=3)
        worker = AlertWorker("acct-a", runtime=runtime, start=True,
                             notify_fn=lambda *a: self.calls.append(a))
        self.addCleanup(worker.stop)
        worker.raise_event("ev", "strong", "重复提醒")
        deadline = time.monotonic() + 1.5
        while time.monotonic() < deadline and not worker._events["ev"].resolved:
            time.sleep(0.01)
        self.assertTrue(worker._events["ev"].resolved)
        # 首次立即 + 2 次重复 = 3 次
        self.assertEqual(len(self.calls), 3)
        self.assertEqual(worker._events["ev"].repeats, 3)

    def test_send_notify_failure_does_not_fall_back_to_real_osascript(self):
        def boom(*a):
            raise RuntimeError("notify fail")
        worker = AlertWorker("acct-a", start=False, notify_fn=boom)
        with mock.patch("usvisa_v3.alerts.default_notify") as default:
            worker.raise_event("ev", "strong", "msg")
        default.assert_not_called()


if __name__ == "__main__":
    unittest.main()
