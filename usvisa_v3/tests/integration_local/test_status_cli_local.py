"""本机无网络集成：只读状态台真实子进程的终端输出、回环 HTTP 与退出码。"""
from __future__ import annotations

import http.client
import json
import os
import re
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

from usvisa_v3 import status_board
from usvisa_v3.releases import CHINA
from usvisa_v3.tests.integration_local.support import (
    cleanup_process,
    finish_process,
    read_line,
    run_cli,
    snapshot_tree,
    spawn,
    write_private,
    write_private_json,
)

MARKERS = (
    "LEAK-MEMBER-A", "LEAK-PASSWORD-A", "LEAK-ANSWER-A",
    "LEAK-MEMBER-B", "LEAK-PASSWORD-B",
    "LEAK-C-MEMBER", "LEAK-C-PASSWORD",
)


class _TempCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="usvisa-v3-int-status-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)


class StatusFixture:
    def __init__(self, root: Path, dummy_b: subprocess.Popen):
        self.root = root
        self.work_a = root / "wd-a"
        self.work_b = root / "wd-b"
        self.work_c = root / "wd-c"
        self.active = root / "active"
        self.master = root / "instances.json"
        now = datetime.now(CHINA)
        self.now = now
        owner_ct = psutil.Process(os.getpid()).create_time()
        dummy_ct = psutil.Process(dummy_b.pid).create_time()
        start_at = (now + timedelta(hours=3)).isoformat(timespec="seconds")
        release_at = (now + timedelta(hours=3, minutes=15)).isoformat(timespec="seconds")
        budget_exp = (now + timedelta(hours=2)).isoformat(timespec="seconds")
        next_release = (now + timedelta(hours=4)).isoformat(timespec="seconds")
        self.scheduled_start_at = start_at
        self.scheduled_release_at = release_at
        self.raw_a = {
            "instance_id": "inst-a",
            "state": "SCHEDULED_WAIT",
            "step": "SCHEDULED_WAIT",
            "detail": "等待启动 LEAK-PASSWORD-A LEAK-MEMBER-A LEAK-ANSWER-A",
            "start_mode": "before_release",
            "scheduled_start_at": start_at,
            "scheduled_release_at": release_at,
            "target_post": "上海",
            "posts": ["上海"],
            "member_count": 2,
            "pid": os.getpid(),
            "process_create_time": owner_ct,
            "run_elapsed_seconds": 321,
            "lifetime_hard_cap_at": (now + timedelta(hours=5)).isoformat(timespec="seconds"),
            "caffeinate_pid": 777,
            "chrome_pid": 888,
            "chrome_running": True,
            "relay_alive": True,
            "egress_ip": "198.51.100.9",
            "egress_state": "正常",
            "budget_state": "正常",
            "budget_expires_at": (now + timedelta(hours=2)).isoformat(timespec="seconds"),
            "members": ["LEAK-MEMBER-A"],
            "password": "LEAK-PASSWORD-A",
            "security_answers": {"q1": "LEAK-ANSWER-A"},
        }
        self.raw_b = {
            "instance_id": "inst-b",
            "state": "WATCH",
            "step": "WATCH",
            "detail": "正常守候中 LEAK-PASSWORD-B",
            "start_mode": "immediate",
            "member_count": 1,
            "pid": dummy_b.pid,
            "process_create_time": dummy_ct,
            "relay_alive": True,
            "chrome_running": True,
            "chrome_pid": 12345,
            "egress_ip": "203.0.113.5",
            "egress_state": "正常",
            "egress_country": "US",
            "budget_state": "正常",
            "budget_expires_at": budget_exp,
            "caffeinate_ok": True,
            "caffeinate_pid": 456,
            "route": "interview",
            "route_verified": True,
            "target_post": "北京",
            "posts": ["北京"],
            "next_release_post": "北京",
            "next_release_at": next_release,
            "release_at": next_release,
            "members": ["LEAK-MEMBER-B"],
            "password": "LEAK-PASSWORD-B",
        }
        self.raw_c = {
            "instance_id": "inst-c",
            "state": "DONE",
            "step": "DONE",
            "detail": "不应显示 LEAK-C-MEMBER LEAK-C-PASSWORD",
            "member_count": 9,
            "members": ["LEAK-C-MEMBER"],
            "password": "LEAK-C-PASSWORD",
        }
        self.status_a = self.work_a / "runs" / "20261230-120000" / "status.json"
        self.status_b = self.work_b / "runs" / "20261230-120000" / "status.json"
        self.status_c = self.work_c / "runs" / "20261230-120000" / "status.json"
        self.write_all()

    def refresh(self) -> None:
        self.now = datetime.now(CHINA)
        self.write_all()

    def write_all(self) -> None:
        stamp = self.now.isoformat(timespec="seconds")
        for raw in (self.raw_a, self.raw_b, self.raw_c):
            raw["updated_at"] = stamp
        write_private_json(self.status_a, self.raw_a)
        write_private_json(self.status_b, self.raw_b)
        write_private_json(self.status_c, self.raw_c)
        write_private_json(
            self.master,
            {
                "version": 1,
                "instances": [
                    {"id": "inst-a", "enabled": True, "workdir": str(self.work_a)},
                    {"id": "inst-b", "enabled": True, "workdir": str(self.work_b)},
                    {"id": "inst-c", "enabled": False, "workdir": str(self.work_c)},
                ],
            },
        )


def _http(port: int, method: str, path: str) -> tuple[int, dict[str, str], bytes]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
    try:
        conn.request(method, path)
        resp = conn.getresponse()
        body = resp.read()
        headers = {key.lower(): value for key, value in resp.getheaders()}
        return resp.status, headers, body
    finally:
        conn.close()


class StatusCliLocalTests(_TempCase):
    def _make_fixture(self, name: str) -> tuple[StatusFixture, subprocess.Popen]:
        root = self.tmp / name
        root.mkdir(mode=0o700)
        dummy_b = spawn(
            [sys.executable, "-c", "import time; time.sleep(120)"],
            self.tmp,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        self.addCleanup(cleanup_process, dummy_b)
        return StatusFixture(root, dummy_b), dummy_b

    def _spawn_status(self, args: list[str], fixture: StatusFixture) -> subprocess.Popen:
        proc = spawn(
            [sys.executable, "-m", "usvisa_v3", "status", *args],
            self.tmp,
        )
        self.addCleanup(cleanup_process, proc)
        return proc

    def test_status_http_readonly_and_exit_0(self):
        fixture, _dummy_b = self._make_fixture("http")
        before_tree = snapshot_tree(self.tmp)
        status_before = {
            path: (path.read_bytes(), stat.S_IMODE(path.stat().st_mode))
            for path in (fixture.master, fixture.status_a, fixture.status_b, fixture.status_c)
        }
        proc = self._spawn_status(
            ["--instances", str(fixture.master), "--port", "0",
             "--active-dir", str(fixture.active)],
            fixture,
        )
        line = read_line(proc.stdout, timeout=10).strip()
        match = re.match(r"^127\.0\.0\.1:(\d+)$", line)
        self.assertIsNotNone(match, f"首行应输出 127.0.0.1:<port>，实际为 {line!r}")
        port = int(match.group(1))
        self.assertGreater(port, 0)

        code, headers, body = _http(port, "GET", "/")
        self.assertEqual(code, 200)
        self.assertIn("text/html", headers.get("content-type", ""))
        self.assertEqual(headers.get("cache-control"), "no-store")
        self.assertEqual(headers.get("x-content-type-options"), "nosniff")
        html = body.decode("utf-8")
        self.assertIn("<!DOCTYPE html>", html)
        self.assertIn("美签守候 V4 状态台", html)
        self.assertIn("/api/status", html)
        self.assertNotIn("inst-c", html)
        for marker in MARKERS:
            self.assertNotIn(marker, html)
        self.assertNotIn("LEAK-", html)

        for path in ("/api/status", "/api/status?x=1"):
            code, headers, body = _http(port, "GET", path)
            self.assertEqual(code, 200, path)
            self.assertIn("application/json", headers.get("content-type", ""))
            self.assertEqual(headers.get("cache-control"), "no-store")
            self.assertEqual(headers.get("x-content-type-options"), "nosniff")
            api_text = body.decode("utf-8")
            payload = json.loads(api_text)
            self.assertEqual(set(payload.keys()), {"instances"})
            views = payload["instances"]
            self.assertEqual([view["instance_id"] for view in views], ["inst-a", "inst-b"])
            for view in views:
                self.assertEqual(set(view.keys()), set(status_board.VIEW_FIELDS))
            by_id = {view["instance_id"]: view for view in views}
            view_a = by_id["inst-a"]
            self.assertEqual(view_a["state"], "SCHEDULED_WAIT")
            self.assertEqual(view_a["state_display"], "计划等待启动")
            self.assertTrue(view_a["worker_alive"])
            self.assertEqual(view_a["member_count"], 2)
            self.assertIs(view_a["relay_alive"], False)
            self.assertIs(view_a["chrome_running"], False)
            self.assertEqual(view_a["scheduled_start_at"], fixture.scheduled_start_at)
            self.assertEqual(view_a["scheduled_release_at"], fixture.scheduled_release_at)
            self.assertEqual(view_a["target_post"], "上海")
            self.assertIsNone(view_a["budget_expires_at"])
            self.assertEqual(view_a["budget_state"], "未开始")
            self.assertIsNone(view_a["lifetime_hard_cap_at"])
            self.assertEqual(view_a["run_elapsed_seconds"], 0)
            self.assertEqual(view_a["egress_ip"], None)
            self.assertIs(view_a["active_registered"], False)
            self.assertIn("等待启动", view_a["detail"])
            self.assertIn("[REDACTED]", view_a["detail"])
            view_b = by_id["inst-b"]
            self.assertEqual(view_b["state"], "WATCH")
            self.assertEqual(view_b["state_display"], "正常守候")
            self.assertTrue(view_b["worker_alive"])
            self.assertEqual(view_b["member_count"], 1)
            self.assertIs(view_b["relay_alive"], True)
            self.assertIs(view_b["chrome_running"], True)
            self.assertEqual(view_b["chrome_pid"], 12345)
            self.assertEqual(view_b["egress_ip"], "203.0.113.5")
            self.assertEqual(view_b["target_post"], "北京")
            self.assertEqual(view_b["route"], "interview")
            self.assertIn("正常守候中", view_b["detail"])
            self.assertIn("[REDACTED]", view_b["detail"])
            self.assertNotIn("inst-c", api_text)
            for marker in MARKERS:
                self.assertNotIn(marker, api_text)
            self.assertNotIn("LEAK-", api_text)
            for forbidden in ("members", "password", "security_answers"):
                self.assertNotIn(forbidden, api_text)
            self.assertIn("relay_alive", api_text)

        code, headers, body = _http(port, "HEAD", "/")
        self.assertEqual(code, 200)
        self.assertEqual(body, b"")
        self.assertEqual(headers.get("cache-control"), "no-store")
        self.assertEqual(headers.get("x-content-type-options"), "nosniff")
        self.assertGreater(int(headers.get("content-length", "0")), 0)

        code, headers, body = _http(port, "HEAD", "/api/status")
        self.assertEqual(code, 405)
        self.assertEqual(body, b"")
        self.assertEqual(headers.get("allow"), "GET, HEAD")
        self.assertEqual(headers.get("cache-control"), "no-store")
        self.assertEqual(headers.get("x-content-type-options"), "nosniff")

        for path in ("/nope", "/index.html"):
            code, headers, body = _http(port, "GET", path)
            self.assertEqual(code, 404, path)
            self.assertEqual(headers.get("cache-control"), "no-store")
            self.assertEqual(headers.get("x-content-type-options"), "nosniff")
            code, headers, body = _http(port, "HEAD", path)
            self.assertEqual(code, 404, path)
            self.assertEqual(body, b"")

        for method, path in (
            ("POST", "/"), ("PUT", "/api/status"), ("DELETE", "/api/status"),
            ("PATCH", "/"), ("OPTIONS", "/"),
        ):
            with self.subTest(method=method, path=path):
                code, headers, body = _http(port, method, path)
                self.assertEqual(code, 405)
                self.assertEqual(headers.get("allow"), "GET, HEAD")
                self.assertEqual(headers.get("cache-control"), "no-store")
                self.assertEqual(headers.get("x-content-type-options"), "nosniff")

        time.sleep(0.1)
        proc.send_signal(signal.SIGINT)
        rc, out, err = finish_process(proc, timeout=10)
        self.assertEqual(rc, 0, f"status SIGINT 应退出 0: stdout={out} stderr={err}")
        self.assertNotIn("Traceback", out + err)

        self.assertFalse(fixture.active.exists(), "状态台不得创建 active 目录")
        self.assertEqual(snapshot_tree(self.tmp), before_tree, "状态台不得产生任何文件副作用")
        for path, (data, mode) in status_before.items():
            self.assertEqual(path.read_bytes(), data, f"{path} 不应被改写")
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), mode)

    def test_status_terminal_outputs_and_workdir_mode(self):
        fixture, _dummy_b = self._make_fixture("terminal")
        fixture.refresh()
        cp = run_cli(
            ["status", "--instances", str(fixture.master), "--active-dir", str(fixture.active)],
            self.tmp,
        )
        self.assertEqual(cp.returncode, 0, f"stdout={cp.stdout} stderr={cp.stderr}")
        combined = cp.stdout + cp.stderr
        self.assertIn("[inst-a] 计划等待启动", cp.stdout)
        self.assertIn("[inst-b] 正常守候", cp.stdout)
        self.assertIn("成员数: 2", cp.stdout)
        self.assertIn("出口: 203.0.113.5", cp.stdout)
        self.assertNotIn("inst-c", combined)
        for marker in MARKERS:
            self.assertNotIn(marker, combined)
        self.assertFalse(fixture.active.exists())

        cp_wd = run_cli(
            ["status", "--workdir", str(fixture.work_a), "--active-dir", str(fixture.active)],
            self.tmp,
        )
        self.assertEqual(cp_wd.returncode, 0, f"stdout={cp_wd.stdout} stderr={cp_wd.stderr}")
        self.assertIn("[default] 计划等待启动", cp_wd.stdout)
        self.assertIn("成员数: 2", cp_wd.stdout)
        self.assertNotIn("LEAK-", cp_wd.stdout + cp_wd.stderr)
        self.assertFalse(fixture.active.exists())

    def test_status_watch_outputs_and_sigint_exit_0(self):
        fixture, _dummy_b = self._make_fixture("watch")
        fixture.refresh()
        proc = self._spawn_status(
            ["--instances", str(fixture.master), "--watch", "--active-dir", str(fixture.active)],
            fixture,
        )
        first_line = read_line(proc.stdout, timeout=10)
        self.assertIn("inst-a", first_line)
        self.assertIn("计划等待启动", first_line)
        time.sleep(0.15)
        self.assertIsNone(proc.poll(), "watch 应持续运行直到收到信号")
        proc.send_signal(signal.SIGINT)
        rc, out, err = finish_process(proc, timeout=10)
        self.assertEqual(rc, 0, f"watch SIGINT 应退出 0: stdout={out} stderr={err}")
        combined = first_line + "\n" + out + err
        self.assertIn("inst-b", combined)
        self.assertIn("正常守候", combined)
        self.assertNotIn("inst-c", combined)
        for marker in MARKERS:
            self.assertNotIn(marker, combined)
        self.assertNotIn("LEAK-", combined)
        self.assertNotIn("Traceback", combined)
        self.assertFalse(fixture.active.exists())

    def test_status_argument_errors_exit_1(self):
        fixture, _dummy_b = self._make_fixture("errors")
        cases = [
            ["status"],
            ["status", "--instances", str(fixture.master), "--workdir", str(fixture.work_a)],
            ["status", "--instances", str(fixture.master), "--port", "70000"],
            ["status", "--instances", str(fixture.master), "--port", "-1"],
            ["status", "--instances", str(fixture.master), "--port", "abc"],
            ["status", "--instances", str(fixture.root / "missing.json")],
        ]
        for args in cases:
            with self.subTest(args=args):
                cp = run_cli(args, self.tmp)
                self.assertEqual(cp.returncode, 1, f"stdout={cp.stdout} stderr={cp.stderr}")
                self.assertTrue(cp.stderr.strip(), "错误应输出到 stderr")
                self.assertFalse(fixture.active.exists())
                self.assertNotIn("Traceback", cp.stdout + cp.stderr)


if __name__ == "__main__":
    unittest.main()
