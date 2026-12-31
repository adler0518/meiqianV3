"""本机无网络集成：真实子进程预检失败零副作用、SCHEDULED_WAIT 安全退出与退出码。"""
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
from datetime import datetime, timedelta
from pathlib import Path

import psutil

from usvisa_v3.releases import CHINA, POSTS, next_release
from usvisa_v3.tests.fakes import make_config
from usvisa_v3.tests.integration_local.support import (
    cleanup_process,
    finish_process,
    latest_status,
    run_cli,
    snapshot_tree,
    spawn,
    wait_for_state,
    write_private,
    write_private_json,
)

SECRET_MARKERS = ("TEST-PASSWORD", "TEST-PROXY-PASS", "TESTANSWER")


def _master_entry(ident: str, cfg_path: Path, secrets_path: Path, workdir: Path) -> dict:
    return {
        "id": ident,
        "enabled": True,
        "config": str(cfg_path),
        "secrets": str(secrets_path),
        "workdir": str(workdir),
    }


class _TempCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="usvisa-v3-int-proc-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)


class LauncherPreflightSubprocessTests(_TempCase):
    def _assert_no_workers(self, master: Path) -> None:
        for proc in psutil.process_iter(["pid", "cmdline"]):
            try:
                cmdline = proc.info.get("cmdline") or []
            except (psutil.Error, OSError):
                continue
            if "--worker" in cmdline and any(str(master) == str(arg) for arg in cmdline):
                self.fail(f"预检失败后不应存在 worker 子进程: pid={proc.info.get('pid')}")

    def _run_fail(self, label: str, master: Path, *, workdirs: tuple[Path, ...] = (),
                  expected: str | None = None) -> None:
        case = master.parent
        active = case / "active"
        before = snapshot_tree(case)
        cp = run_cli(
            ["--instances", str(master), "--active-dir", str(active)],
            self.tmp,
        )
        self.assertEqual(cp.returncode, 1, f"[{label}] stdout={cp.stdout} stderr={cp.stderr}")
        combined = cp.stdout + cp.stderr
        self.assertIn("预检失败", combined, f"[{label}] 应输出预检失败")
        if expected is not None:
            self.assertIn(expected, combined, f"[{label}] 应包含错误提示")
        for marker in SECRET_MARKERS:
            self.assertNotIn(marker, combined, f"[{label}] 不得泄露凭据")
        self.assertFalse(active.exists(), f"[{label}] 不得创建 active 目录")
        for workdir in workdirs:
            self.assertFalse(workdir.exists(), f"[{label}] 不得创建实例工作目录")
        self.assertEqual(snapshot_tree(case), before, f"[{label}] 不应产生任何文件副作用")
        self._assert_no_workers(master)

    def _valid(self, case: Path, ident: str = "inst-a", *, username: str | None = None,
               members=None):
        cfg, cfg_path, secrets_path = make_config(
            case / f"cfg-{ident}", name=ident, instance_id=ident,
            username=username, members=members,
        )
        workdir = case / f"work-{ident}"
        return cfg, cfg_path, secrets_path, workdir

    def test_master_and_static_preflight_failures(self):
        cases = []
        for label in (
            "invalid-json", "bad-version", "empty-list", "zero-enabled", "bad-id",
            "missing-files", "broad-config-mode", "shared-config", "shared-workdir",
            "account-conflict", "invalid-config",
        ):
            cases.append(label)

        for label in cases:
            with self.subTest(case=label):
                case = self.tmp / label
                case.mkdir(mode=0o700)
                master = case / "instances.json"
                workdirs: tuple[Path, ...] = ()
                expected = None
                if label == "invalid-json":
                    write_private(master, "{broken-json")
                elif label == "bad-version":
                    write_private_json(master, {"version": 2, "instances": []})
                elif label == "empty-list":
                    write_private_json(master, {"version": 1, "instances": []})
                elif label == "zero-enabled":
                    write_private_json(master, {
                        "version": 1,
                        "instances": [{"id": "inst-a", "enabled": False}],
                    })
                    expected = "至少需要 1 个 enabled=true"
                elif label == "bad-id":
                    write_private_json(master, {
                        "version": 1,
                        "instances": [{
                            "id": "Bad Id", "enabled": True,
                            "config": str(case / "c.json"), "secrets": str(case / "s.env"),
                        }],
                    })
                    expected = "id 格式非法"
                elif label == "missing-files":
                    workdirs = (case / "work-inst-a",)
                    write_private_json(master, {
                        "version": 1,
                        "instances": [_master_entry(
                            "inst-a", case / "nope.config.json",
                            case / "nope.secrets.env", workdirs[0],
                        )],
                    })
                    expected = "文件不合规"
                elif label == "broad-config-mode":
                    cfg, cfg_path, secrets_path, workdir = self._valid(case)
                    os.chmod(cfg_path, 0o644)
                    workdirs = (workdir,)
                    write_private_json(master, {
                        "version": 1,
                        "instances": [_master_entry("inst-a", cfg_path, secrets_path, workdir)],
                    })
                    expected = "文件不合规"
                elif label == "shared-config":
                    cfg, cfg_path, secrets_path, workdir_a = self._valid(case, "inst-a")
                    workdir_b = case / "work-inst-b"
                    workdirs = (workdir_a, workdir_b)
                    write_private_json(master, {
                        "version": 1,
                        "instances": [
                            _master_entry("inst-a", cfg_path, secrets_path, workdir_a),
                            _master_entry("inst-b", cfg_path, secrets_path, workdir_b),
                        ],
                    })
                    expected = "共用"
                elif label == "shared-workdir":
                    _, cfg_a, sec_a, workdir = self._valid(
                        case, "inst-a", username="user-a@example.test",
                        members=[{"surname_en": "ALPHA", "given_name_en": "ONE"}],
                    )
                    _, cfg_b, sec_b, _ = self._valid(
                        case, "inst-b", username="user-b@example.test",
                        members=[{"surname_en": "BRAVO", "given_name_en": "TWO"}],
                    )
                    workdirs = (workdir,)
                    write_private_json(master, {
                        "version": 1,
                        "instances": [
                            _master_entry("inst-a", cfg_a, sec_a, workdir),
                            _master_entry("inst-b", cfg_b, sec_b, workdir),
                        ],
                    })
                    expected = "工作目录重复"
                elif label == "account-conflict":
                    _, cfg_a, sec_a, workdir_a = self._valid(
                        case, "inst-a", username="same@example.test",
                        members=[{"surname_en": "ALPHA", "given_name_en": "ONE"}],
                    )
                    _, cfg_b, sec_b, workdir_b = self._valid(
                        case, "inst-b", username="same@example.test",
                        members=[{"surname_en": "BRAVO", "given_name_en": "TWO"}],
                    )
                    workdirs = (workdir_a, workdir_b)
                    write_private_json(master, {
                        "version": 1,
                        "instances": [
                            _master_entry("inst-a", cfg_a, sec_a, workdir_a),
                            _master_entry("inst-b", cfg_b, sec_b, workdir_b),
                        ],
                    })
                    expected = "账号冲突"
                elif label == "invalid-config":
                    cfg, cfg_path, secrets_path, workdir = self._valid(case)
                    raw = json.loads(cfg_path.read_text(encoding="utf-8"))
                    raw["pacing"]["start_mode"] = "bogus"
                    write_private_json(cfg_path, raw)
                    workdirs = (workdir,)
                    write_private_json(master, {
                        "version": 1,
                        "instances": [_master_entry("inst-a", cfg_path, secrets_path, workdir)],
                    })
                    expected = "配置/探针校验失败"
                self._run_fail(label, master, workdirs=workdirs, expected=expected)


class ScheduledWaitSubprocessBase(_TempCase):
    def _before_release_case(self, name: str):
        now = datetime.now(CHINA)
        candidates = []
        for post in POSTS:
            rel = next_release(post, now)
            if rel is not None:
                candidates.append((rel.at, post))
        if not candidates:
            self.skipTest("当前没有可用放号窗口")
        rel_at, post = max(candidates, key=lambda item: (item[0], item[1]))
        if rel_at - now <= timedelta(minutes=17):
            self.skipTest("距最远放号不足 17 分钟，跳过真实 SCHEDULED_WAIT 子进程测试")
        case = self.tmp / name
        case.mkdir(mode=0o700)
        cfg, cfg_path, secrets_path = make_config(
            case / "cfg", name="inst", instance_id="inst", posts=[post],
            pacing_updates={
                "start_mode": "before_release",
                "start_before_release_minutes": 15,
            },
        )
        workdir = cfg.workdir
        master = write_private_json(
            case / "instances.json",
            {"version": 1, "instances": [
                _master_entry("inst", cfg_path, secrets_path, workdir),
            ]},
        )
        return case, cfg, cfg_path, secrets_path, master, workdir, case / "active", post, rel_at

    def _assert_scheduled_wait_clean(self, workdir: Path, active: Path,
                                     proc: subprocess.Popen, status: dict,
                                     status_path: Path) -> None:
        self.assertEqual(status.get("state"), "SCHEDULED_WAIT")
        self.assertEqual(status.get("start_mode"), "before_release")
        self.assertTrue(status.get("scheduled_start_at"))
        self.assertTrue(status.get("scheduled_release_at"))
        self.assertIsNone(status.get("exit_code"))
        self.assertIsNone(status.get("exit_reason"))
        self.assertIsNone(status.get("failed_stage"))
        self.assertIs(status.get("relay_alive"), False)
        self.assertIs(status.get("chrome_running"), False)
        self.assertIs(status.get("caffeinate_ok"), False)
        self.assertIsNone(status.get("egress_ip"))
        self.assertIsNone(status.get("budget_expires_at"))
        self.assertIsNone(status.get("lifetime_hard_cap_at"))
        self.assertEqual(status.get("run_elapsed_seconds"), 0)
        self.assertEqual(status.get("member_count"), 1)
        self.assertEqual(status.get("pid"), proc.pid)
        self.assertNotIn("members", status)
        state_dir = workdir / "state"
        self.assertTrue(state_dir.is_dir())
        self.assertEqual(sorted(p.name for p in state_dir.iterdir()), ["run.lock"])
        self.assertEqual(stat.S_IMODE((state_dir / "run.lock").stat().st_mode), 0o600)
        self.assertFalse((state_dir / "state.json").exists())
        self.assertFalse((state_dir / "release_state.json").exists())
        self.assertFalse((workdir / "profiles").exists())
        self.assertFalse((workdir / "probes").exists())
        self.assertFalse(active.exists(), "SCHEDULED_WAIT 不应写活动登记")
        self.assertEqual(stat.S_IMODE(status_path.stat().st_mode), 0o600)
        raw_text = status_path.read_text(encoding="utf-8")
        for marker in SECRET_MARKERS:
            self.assertNotIn(marker, raw_text)
        children = psutil.Process(proc.pid).children(recursive=True)
        self.assertEqual(children, [], f"SCHEDULED_WAIT 不应启动子进程: {children}")

    def _assert_final(self, status_path: Path, *, exit_code: int, exit_reason: str) -> dict:
        final = json.loads(status_path.read_text(encoding="utf-8"))
        self.assertEqual(final.get("state"), "STOPPED")
        self.assertEqual(final.get("exit_code"), exit_code)
        self.assertEqual(final.get("exit_reason"), exit_reason)
        self.assertIsNone(final.get("failed_stage"))
        return final


class WorkerScheduledWaitSubprocessTests(ScheduledWaitSubprocessBase):
    def _spawn_worker(self, case: Path, master: Path, active: Path) -> subprocess.Popen:
        proc = spawn(
            [sys.executable, "-m", "usvisa_v3", "--worker", "--instances", str(master),
             "--instance", "inst", "--active-dir", str(active)],
            case,
        )
        self.addCleanup(cleanup_process, proc)
        return proc

    def test_worker_scheduled_wait_ignores_commands_heartbeat_and_exits_2(self):
        case, _cfg, _cfg_path, _sec, master, workdir, active, _post, _rel = (
            self._before_release_case("worker-exit")
        )
        proc = self._spawn_worker(case, master, active)
        status, status_path = wait_for_state(workdir, "SCHEDULED_WAIT", proc, timeout=20)
        self._assert_scheduled_wait_clean(workdir, active, proc, status, status_path)

        first_updated = status.get("updated_at")
        time.sleep(1.2)
        refreshed, refreshed_path = latest_status(workdir)
        self.assertIsNotNone(refreshed)
        self.assertEqual(refreshed.get("state"), "SCHEDULED_WAIT")
        self.assertNotEqual(refreshed.get("updated_at"), first_updated, "心跳应持续更新")
        self.assertEqual(refreshed_path, status_path)
        self.assertFalse(active.exists())
        self.assertFalse((workdir / "profiles").exists())

        proc.stdin.write("ack\nrecheck\nstart\nbogus\n")
        proc.stdin.flush()
        time.sleep(0.4)
        self.assertIsNone(proc.poll(), "其他命令不应中断 SCHEDULED_WAIT")
        still, _ = latest_status(workdir)
        self.assertEqual(still.get("state"), "SCHEDULED_WAIT")
        self.assertEqual(psutil.Process(proc.pid).children(recursive=True), [])

        proc.stdin.write("exit\n")
        proc.stdin.flush()
        rc, out, err = finish_process(proc, timeout=15)
        self.assertEqual(rc, 2, f"stdout={out} stderr={err}")
        for marker in SECRET_MARKERS:
            self.assertNotIn(marker, out + err)
        final = self._assert_final(status_path, exit_code=2, exit_reason="stdin_exit")
        self.assertEqual(final.get("instance_id"), "inst")
        self.assertFalse(active.exists())
        self.assertFalse((workdir / "state" / "release_state.json").exists())
        self.assertFalse((workdir / "profiles").exists())

    def test_worker_scheduled_wait_eof_sigint_sigterm_exit_2(self):
        for label, action, expected_reason in (
            ("eof", "eof", "stdin_eof"),
            ("sigint", "sigint", "sigint"),
            ("sigterm", "sigterm", "sigterm"),
        ):
            with self.subTest(case=label):
                case, _cfg, _cfg_path, _sec, master, workdir, active, _post, _rel = (
                    self._before_release_case(f"worker-{label}")
                )
                proc = self._spawn_worker(case, master, active)
                status, status_path = wait_for_state(workdir, "SCHEDULED_WAIT", proc, timeout=20)
                self._assert_scheduled_wait_clean(workdir, active, proc, status, status_path)
                if action == "eof":
                    proc.stdin.close()
                elif action == "sigint":
                    proc.send_signal(signal.SIGINT)
                else:
                    proc.send_signal(signal.SIGTERM)
                rc, out, err = finish_process(proc, timeout=15)
                self.assertEqual(rc, 2, f"[{label}] stdout={out} stderr={err}")
                self._assert_final(status_path, exit_code=2, exit_reason=expected_reason)
                self.assertFalse(active.exists())
                self.assertFalse((workdir / "state" / "release_state.json").exists())

    def test_single_scheduled_wait_enter_ignored_and_sigint_returns_130(self):
        case, _cfg, cfg_path, secrets_path, master, workdir, active, _post, _rel = (
            self._before_release_case("single-sigint")
        )
        proc = spawn(
            [sys.executable, "-m", "usvisa_v3", "--config", str(cfg_path),
             "--secrets", str(secrets_path), "--workdir", str(workdir),
             "--active-dir", str(active)],
            case,
        )
        self.addCleanup(cleanup_process, proc)
        status, status_path = wait_for_state(workdir, "SCHEDULED_WAIT", proc, timeout=20)
        self.assertEqual(status.get("instance_id"), "default")
        self._assert_scheduled_wait_clean(workdir, active, proc, status, status_path)

        proc.stdin.write("\n")
        proc.stdin.flush()
        time.sleep(0.3)
        proc.stdin.write("exit\n")
        proc.stdin.flush()
        time.sleep(0.4)
        self.assertIsNone(proc.poll(), "单实例计划等待中回车/行输入应被忽略")
        still, _ = latest_status(workdir)
        self.assertEqual(still.get("state"), "SCHEDULED_WAIT")

        proc.send_signal(signal.SIGINT)
        rc, out, err = finish_process(proc, timeout=15)
        self.assertEqual(rc, 130, f"stdout={out} stderr={err}")
        self._assert_final(status_path, exit_code=130, exit_reason="sigint")
        self.assertFalse(active.exists())
        self.assertFalse((workdir / "state" / "release_state.json").exists())


if __name__ == "__main__":
    unittest.main()
