"""本机无网络集成：真实 caffeinate/pmset、Chrome 参数快照、flock、profile 锁与活动登记。"""
from __future__ import annotations

import json
import os
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

import psutil

from usvisa_v3.browser import CHROME_ARGS, ChromeLauncher
from usvisa_v3.locks import (
    ProfileOccupied,
    SingleInstanceLock,
    check_profile_lock,
)
from usvisa_v3.power import Caffeinate, assertion_contains_pid
from usvisa_v3.registry import (
    CLAIM_FIELDS,
    ActiveRegistry,
    Claim,
    RegistryConflict,
    RegistryError,
)
from usvisa_v3.tests.integration_local.support import (
    cleanup_process,
    finish_process,
    read_line,
    spawn,
    write_private_json,
)

_LOCK_CHILD = r"""
import sys
from usvisa_v3.locks import LockError, SingleInstanceLock

lock = SingleInstanceLock(sys.argv[1])
try:
    lock.acquire()
except LockError:
    print("LOCKED", flush=True)
    sys.exit(3)
print("ACQUIRED", flush=True)
if len(sys.argv) > 2 and sys.argv[2] == "hold":
    sys.stdin.readline()
lock.release()
print("RELEASED", flush=True)
"""

_REGISTRY_CHILD = r"""
import json
import os
import sys
import time

import psutil

from usvisa_v3.registry import ActiveRegistry, Claim, RegistryConflict

active_dir, payload_json, go_path = sys.argv[1], sys.argv[2], sys.argv[3]
data = json.loads(payload_json)
claim = Claim(
    instance_id=data["instance_id"],
    pid=os.getpid(),
    process_create_time=psutil.Process().create_time(),
    account_fp=data["account_fp"],
    member_fps=tuple(data["member_fps"]),
    proxy_session_fp=data["proxy_session_fp"],
    egress_ip=data["egress_ip"],
    workdir_real=data["workdir_real"],
)
while not os.path.exists(go_path):
    time.sleep(0.02)
registry = ActiveRegistry(active_dir)
ok = False
try:
    registry.register(claim)
except RegistryConflict as exc:
    print(json.dumps({"ok": False, "kind": exc.kind, "instance_id": exc.instance_id}), flush=True)
else:
    ok = True
    print(json.dumps({"ok": True, "instance_id": data["instance_id"]}), flush=True)
sys.stdin.readline()
if ok:
    registry.release(claim.key())
"""


class _TempCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="usvisa-v3-int-desk-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)


class RealCaffeinateTests(_TempCase):
    def test_real_caffeinate_process_and_pmset_assertion(self):
        if shutil.which("caffeinate") is None:
            self.skipTest("caffeinate 不可用")
        pmset = shutil.which("pmset")
        if pmset is None:
            self.skipTest("pmset 不可用，无法校验真实断言（已记录）")
        caff = Caffeinate(owner_pid=os.getpid())
        pid = None
        try:
            result = caff.start()
            pid = caff.pid
            self.assertIsNotNone(pid)
            self.assertTrue(psutil.pid_exists(pid), "caffeinate 进程应存活")
            proc = psutil.Process(pid)
            self.assertIn("caffeinate", " ".join(proc.cmdline()))
            output = None
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                cp = subprocess.run(
                    [pmset, "-g", "assertions"],
                    capture_output=True, text=True, timeout=5,
                )
                if cp.returncode == 0 and cp.stdout:
                    output = cp.stdout
                    if assertion_contains_pid(output, pid):
                        break
                time.sleep(0.1)
            self.assertIsNotNone(output, "pmset 输出为空")
            self.assertIn("caffeinate", output.lower())
            self.assertTrue(assertion_contains_pid(output, pid),
                            "pmset -g assertions 未包含 caffeinate 断言")
            self.assertTrue(result.ok, f"PowerCheck 应通过: {result}")
        finally:
            caff.stop()
        if pid is not None:
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline and psutil.pid_exists(pid):
                try:
                    if psutil.Process(pid).status() != psutil.STATUS_ZOMBIE:
                        break
                except psutil.NoSuchProcess:
                    break
                time.sleep(0.05)
            self.assertFalse(psutil.pid_exists(pid), "stop() 后 caffeinate 应退出")


class ChromeOptionsSnapshotTests(_TempCase):
    def test_build_options_proxy_and_v3_args_without_launching_chrome(self):
        profile = self.tmp / "profiles" / "persistent"
        launcher = ChromeLauncher("/bin/echo")
        port = 19080
        opts = launcher.build_options(profile, port)
        args = [str(arg) for arg in opts.arguments]
        proxy = f"http://127.0.0.1:{port}"
        self.assertEqual(opts.proxy, proxy)
        self.assertEqual(args.count(f"--proxy-server={proxy}"), 1)
        self.assertIn(f"--user-data-dir={profile}", args)
        for expected in CHROME_ARGS:
            self.assertIn(expected, args)
        for expected in (
            "--usvisa-v3", "--window-size=1440,900", "--lang=zh-CN", "--no-first-run",
            "--no-default-browser-check", "--disable-background-networking",
            "--disable-component-update", "--disable-sync", "--disable-breakpad",
            "--disable-features=Translate",
        ):
            self.assertIn(expected, args)
        self.assertNotIn("--disable-blink-features=AutomationControlled", args)
        self.assertNotIn("--disable-quic", args)
        self.assertFalse(any("--headless" in arg for arg in args))
        self.assertEqual(opts.load_mode, "none")
        self.assertEqual(opts.timeouts, {"base": 5, "page_load": 20, "script": 5})
        self.assertFalse(opts.is_headless)
        prefs = opts.preferences
        self.assertIs(prefs.get("credentials_enable_service"), False)
        self.assertIs(prefs.get("profile.password_manager_enabled"), False)
        self.assertFalse(profile.exists(), "build_options 不应创建 profile")
        for proc in psutil.process_iter(["cmdline"]):
            try:
                cmdline = proc.info.get("cmdline") or []
            except (psutil.Error, OSError):
                continue
            self.assertFalse(
                any(str(profile) in arg for arg in cmdline),
                "不应启动真实 Chrome",
            )


class SingleInstanceLockRealTests(_TempCase):
    def test_two_process_flock_mutual_exclusion_and_release(self):
        lock_path = self.tmp / "state" / "run.lock"
        holder = SingleInstanceLock(lock_path)
        holder.acquire()
        try:
            self.assertEqual(stat.S_IMODE(lock_path.stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(lock_path.parent.stat().st_mode), 0o700)
            other = spawn(
                [sys.executable, "-c", _LOCK_CHILD, str(lock_path)],
                self.tmp,
                stdin=subprocess.DEVNULL,
            )
            self.addCleanup(cleanup_process, other)
            out, _ = other.communicate(timeout=15)
            self.assertEqual(other.returncode, 3, f"第二进程应被 flock 拒绝: {out}")
            self.assertIn("LOCKED", out)
        finally:
            holder.release()

        child = spawn([sys.executable, "-c", _LOCK_CHILD, str(lock_path), "hold"], self.tmp)
        self.addCleanup(cleanup_process, child)
        first = read_line(child.stdout, timeout=15)
        self.assertEqual(first.strip(), "ACQUIRED")
        contender = SingleInstanceLock(lock_path)
        with self.assertRaises(Exception) as ctx:
            contender.acquire()
        self.assertEqual(type(ctx.exception).__name__, "LockError")
        child.stdin.write("go\n")
        child.stdin.flush()
        rc, out, err = finish_process(child, timeout=15)
        self.assertEqual(rc, 0, f"stdout={out} stderr={err}")
        self.assertIn("RELEASED", out)
        holder2 = SingleInstanceLock(lock_path)
        holder2.acquire()
        holder2.release()


class ProfileLockRealTests(_TempCase):
    def test_singleton_lock_cleanup_and_live_owner_occupied(self):
        profile = self.tmp / "profiles" / "persistent"
        profile.mkdir(parents=True)
        lock = profile / "SingletonLock"
        lock.symlink_to("deadhost-999999")
        check_profile_lock(profile, workdir=self.tmp)
        self.assertFalse(lock.exists() or lock.is_symlink())

        lock.symlink_to(f"livehost-{os.getpid()}")
        check_profile_lock(profile, workdir=self.tmp)
        self.assertFalse(lock.exists() or lock.is_symlink(),
                         "存活但非本工具 Chrome 的 pid 不应判定占用")

        child = spawn(
            [sys.executable, "-c", "import time; time.sleep(30)",
             str(profile), "--usvisa-v3"],
            self.tmp,
            stdin=subprocess.DEVNULL,
        )
        self.addCleanup(cleanup_process, child)
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            try:
                cmdline = psutil.Process(child.pid).cmdline()
            except psutil.Error:
                cmdline = []
            if any(str(profile) in arg for arg in cmdline) and "--usvisa-v3" in cmdline:
                break
            time.sleep(0.05)
        else:
            self.fail("子进程命令行未包含 profile 与 --usvisa-v3")
        lock.symlink_to(f"livehost-{child.pid}")
        with self.assertRaises(ProfileOccupied):
            check_profile_lock(profile, workdir=self.tmp)
        self.assertTrue(lock.is_symlink())
        child.terminate()
        try:
            child.wait(timeout=5)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait(timeout=5)
        check_profile_lock(profile, workdir=self.tmp)
        self.assertFalse(lock.is_symlink(), "所有者退出后应清理 SingletonLock")


class RegistryRealTests(_TempCase):
    def _claim_payload(self, ident: str, account_fp: str, *, member: str, session: str,
                       ip: str, workdir: Path) -> dict:
        return {
            "instance_id": ident,
            "account_fp": account_fp,
            "member_fps": [member],
            "proxy_session_fp": session,
            "egress_ip": ip,
            "workdir_real": str(workdir),
        }

    def test_two_process_registry_mutex_permissions_and_whitelist(self):
        active = self.tmp / "active"
        go = self.tmp / "go"
        shared_account = "sha256:" + "1" * 64
        payloads = [
            self._claim_payload(
                "inst-a", shared_account,
                member="sha256:" + "2" * 64,
                session="sess-a", ip="203.0.113.10",
                workdir=self.tmp / "work-a",
            ),
            self._claim_payload(
                "inst-b", shared_account,
                member="sha256:" + "3" * 64,
                session="sess-b", ip="203.0.113.11",
                workdir=self.tmp / "work-b",
            ),
        ]
        children = []
        try:
            for payload in payloads:
                child = spawn(
                    [sys.executable, "-c", _REGISTRY_CHILD, str(active),
                     json.dumps(payload, ensure_ascii=False), str(go)],
                    self.tmp,
                )
                self.addCleanup(cleanup_process, child)
                children.append(child)
            go.write_text("go", encoding="utf-8")
            results = []
            for child in children:
                try:
                    results.append(json.loads(read_line(child.stdout, timeout=15)))
                except Exception:
                    rc = child.poll()
                    err = child.stderr.read() if rc is not None else ""
                    self.fail(f"登记子进程异常退出: rc={rc} stderr={err[-1000:]}")
            oks = [item for item in results if item.get("ok")]
            conflicts = [item for item in results if not item.get("ok")]
            self.assertEqual(len(oks), 1, f"应恰有一个进程登记成功: {results}")
            self.assertEqual(len(conflicts), 1, f"应恰有一个进程冲突: {results}")
            self.assertEqual(conflicts[0].get("kind"), "account_fp")
            self.assertEqual(conflicts[0].get("instance_id"), oks[0]["instance_id"])

            self.assertEqual(stat.S_IMODE(active.stat().st_mode), 0o700)
            active_json = active / "active.json"
            active_lock = active / "active.lock"
            self.assertEqual(stat.S_IMODE(active_json.stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(active_lock.stat().st_mode), 0o600)
            raw = json.loads(active_json.read_text(encoding="utf-8"))
            self.assertEqual(set(raw.keys()), {"version", "claims"})
            self.assertEqual(raw["version"], 1)
            self.assertEqual(len(raw["claims"]), 1)
            claim = raw["claims"][0]
            self.assertEqual(set(claim.keys()), set(CLAIM_FIELDS))
            self.assertEqual(claim["instance_id"], oks[0]["instance_id"])
            self.assertNotIn("password", claim)
            self.assertNotIn("security_answers", claim)

            for child in children:
                child.stdin.write("release\n")
                child.stdin.flush()
            for child in children:
                rc, out, err = finish_process(child, timeout=15)
                self.assertEqual(rc, 0, f"out={out} err={err}")
            after = json.loads(active_json.read_text(encoding="utf-8"))
            self.assertEqual(after["claims"], [])
        finally:
            for child in children:
                cleanup_process(child)

    def test_stale_claims_cleaned_and_permissions_fail_closed(self):
        def stale_claim(ident: str, pid: int, create_time: float, account_fp: str) -> dict:
            return {
                "instance_id": ident, "pid": pid, "process_create_time": create_time,
                "account_fp": account_fp, "member_fps": ["sha256:" + "2" * 64],
                "proxy_session_fp": "sess-old", "egress_ip": "203.0.113.10",
                "workdir_real": str(self.tmp / "old-work"),
                "registered_at": "2026-01-01T00:00:00+08:00",
                "updated_at": "2026-01-01T00:00:00+08:00",
            }

        account = "sha256:" + "1" * 64
        now = psutil.Process().create_time()
        for label, pid, create_time in (
            ("dead-pid", 999999, 1.0),
            ("pid-reuse", os.getpid(), 1.0),
        ):
            with self.subTest(label=label):
                active = self.tmp / f"active-{label}"
                active.mkdir(mode=0o700)
                os.chmod(active, 0o700)
                write_private_json(
                    active / "active.json",
                    {"version": 1, "claims": [stale_claim("old", pid, create_time, account)]},
                )
                registry = ActiveRegistry(active)
                claim = Claim(
                    instance_id="inst-new",
                    pid=os.getpid(),
                    process_create_time=now,
                    account_fp=account,
                    member_fps=("sha256:" + "4" * 64,),
                    proxy_session_fp="sess-new",
                    egress_ip="203.0.113.12",
                    workdir_real=str(self.tmp / "new-work"),
                )
                registry.register(claim)
                claims = registry.read_claims()
                self.assertEqual([item["instance_id"] for item in claims], ["inst-new"])
                self.assertEqual(stat.S_IMODE((active / "active.json").stat().st_mode), 0o600)

        broad = self.tmp / "active-broad"
        broad.mkdir(mode=0o755)
        os.chmod(broad, 0o755)
        with self.assertRaises(RegistryError):
            ActiveRegistry(broad)

        loose = self.tmp / "active-loose"
        loose.mkdir(mode=0o700)
        os.chmod(loose, 0o700)
        write_private_json(
            loose / "active.json",
            {"version": 1, "claims": [stale_claim("old", 999999, 1.0, account)]},
        )
        os.chmod(loose / "active.json", 0o644)
        registry = ActiveRegistry(loose)
        claim = Claim(
            instance_id="inst-new", pid=os.getpid(), process_create_time=now,
            account_fp=account, member_fps=("sha256:" + "5" * 64,),
            proxy_session_fp="sess-new", egress_ip="203.0.113.13",
            workdir_real=str(self.tmp / "new-work-2"),
        )
        with self.assertRaises(RegistryError):
            registry.register(claim)


if __name__ == "__main__":
    unittest.main()
