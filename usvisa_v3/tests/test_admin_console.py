"""美签守候 V4 管理台（真实实例读取/资料维护）页面、接口与持久化自测。"""
from __future__ import annotations

import http.client
import json
import os
import signal
import socket
import tempfile
import threading
import unittest
from contextlib import contextmanager, redirect_stderr
from io import StringIO
from pathlib import Path
from unittest import mock

from usvisa_v3 import admin_console as ac

PASSWORD = "TEST-SECRET-PASS-123"
SECURITY_ANSWERS = {
    "您母亲的姓氏是什么?": "A",
    "您成长的道路/街道叫称是什么?": "B",
    "您在哪里遇见您的配偶?": "C",
}


@contextmanager
def _instance(tmp: Path, *, with_password: bool = True):
    workdir = tmp / "instances" / "gj_shanghai"
    workdir.mkdir(parents=True, exist_ok=True)
    os.chmod(workdir, 0o700)
    config = {
        "account": {
            "username": "GJ197105258914",
            "security_answers": dict(SECURITY_ANSWERS),
        },
        "visa_type": "B1/B2",
        "profile_mode": "persistent",
        "proxy": {
            "pass_mode": "base",
            "session": "per_run",
            "country": "us",
            "lifetime_minutes": 180,
            "max_session_minutes": 150,
        },
        "posts": ["上海"],
        "date_range": {"start": "", "end": ""},
        "blacklist": [],
        "members": [{"surname_en": "", "given_name_en": ""}],
        "time_prefs": {"parts": [], "ranges": []},
        "release_overrides": {},
        "reschedule": {"enabled": False},
    }
    config_path = workdir / "config.json"
    config_path.write_text(json.dumps(config, ensure_ascii=False, indent=2), encoding="utf-8")
    os.chmod(config_path, 0o600)
    secrets_lines = [
        f"USVISA_PASSWORD={PASSWORD if with_password else ''}",
        "PROXY_USER=test-proxy-user",
        "IPROYAL_PASS=test-proxy-pass",
        "PROXY_SERVER=geo.iproyal.com:12321",
    ]
    secrets_path = workdir / "secrets.env"
    secrets_path.write_text("\n".join(secrets_lines) + "\n", encoding="utf-8")
    os.chmod(secrets_path, 0o600)
    master = tmp / "instances.json"
    master.write_text(json.dumps({
        "version": 1,
        "instances": [{
            "id": "gj_shanghai",
            "enabled": True,
            "config": "instances/gj_shanghai/config.json",
            "secrets": "instances/gj_shanghai/secrets.env",
            "workdir": "instances/gj_shanghai",
        }],
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    os.chmod(master, 0o600)
    try:
        yield master, config_path, secrets_path
    finally:
        pass


def _request(port: int, method: str, path: str, payload: dict | None = None):
    body = None
    headers = None
    if payload is not None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers = {"Content-Type": "application/json; charset=utf-8"}
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
    try:
        if payload is None:
            conn.request(method, path)
        else:
            conn.request(method, path, body=body, headers=headers)
        resp = conn.getresponse()
        raw = resp.read()
        response_headers = {key.lower(): value for key, value in resp.getheaders()}
        parsed = None
        if "application/json" in response_headers.get("content-type", "") and raw:
            parsed = json.loads(raw.decode("utf-8"))
        return resp.status, response_headers, raw, parsed
    finally:
        conn.close()


def _orders_by_id(payload: dict) -> dict[str, dict]:
    return {order["order_id"]: order for order in payload["orders"]}


@contextmanager
def _running_server(instances_path: Path):
    server = ac.create_server(0, instances_path=instances_path)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()


class RealStoreTests(unittest.TestCase):
    def test_loads_real_instance_and_never_returns_mock_or_secrets(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            with _instance(tmp_path) as (master, _config, _secrets):
                store = ac.RealAdminStore(master)
                snapshot = store.snapshot()
                self.assertEqual(len(snapshot), 1)
                order = snapshot[0]
                self.assertEqual(order["order_id"], "gj_shanghai")
                self.assertEqual(order["username"], "GJ197105258914")
                self.assertEqual(order["target_post"], "上海")
                self.assertEqual(order["region"], "华东 / 上海领区")
                self.assertEqual(order["visa_type"], "B1/B2")
                self.assertEqual(order["password"], PASSWORD)
                self.assertTrue(order["has_password"])
                self.assertTrue(order["proxy_configured"])
                self.assertEqual(order["member_count"], 0)
                self.assertTrue(order["member_ready"])
                self.assertNotIn("成员英文姓名", order["required_missing"])
                self.assertEqual(order["required_missing"], [])
                self.assertEqual(order["status"], "idle")
                self.assertEqual(order["status_label"], "未开始")
                self.assertEqual(order["answer_set_count"], 3)
                self.assertTrue(all(set(qa) == {"question", "answer", "answer_set"} for qa in order["security_questions"]))
                self.assertEqual({qa["question"]: qa["answer"] for qa in order["security_questions"]}, SECURITY_ANSWERS)
                self.assertEqual(order["proxy_user"], "test-proxy-user")
                self.assertEqual(order["proxy_pass"], "test-proxy-pass")
                self.assertEqual(order["proxy_text"], "test-proxy-user / test-proxy-pass")
                dumped = json.dumps(snapshot, ensure_ascii=False)
                self.assertNotIn("陈先生", dumped)
                self.assertNotIn("林女士", dumped)

    def test_missing_required_fields_are_reported_with_star_contract(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            with _instance(tmp_path, with_password=False) as (master, config_path, secrets_path):
                config_path.write_text(json.dumps({
                    "account": {"username": "", "security_answers": {"问题": ""}},
                    "posts": [],
                    "members": [],
                }, ensure_ascii=False), encoding="utf-8")
                os.chmod(config_path, 0o600)
                secrets_path.write_text("USVISA_PASSWORD=\n", encoding="utf-8")
                os.chmod(secrets_path, 0o600)
                store = ac.RealAdminStore(master)
                order = store.snapshot()[0]
                missing = set(order["required_missing"])
                for label in ("账号用户名", "登录密码", "安全问题答案", "目标领馆", "profile_mode", "代理凭据"):
                    self.assertIn(label, missing)
                self.assertNotIn("成员英文姓名", missing)
                html = ac.ADMIN_HTML
                for token in ("待填写（必填）", "带 * 号", "star.className = 'req'", "保存资料"):
                    self.assertIn(token, html, token)

    def test_update_profile_persists_to_config_and_secrets_with_private_mode(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            with _instance(tmp_path) as (master, config_path, secrets_path):
                store = ac.RealAdminStore(master)
                ok, error, code = store.update_profile("gj_shanghai", {
                    "username": "GJ197105258914",
                    "visa_type": "B1/B2",
                    "target_post": "上海",
                    "date_start": "2027-01-05",
                    "date_end": "2027-01-20",
                    "profile_mode": "persistent",
                    "members": [{"surname_en": "ZHANG", "given_name_en": "SAN"}],
                    "password": "NEW-SECRET-PASS",
                    "security_answers": {"您母亲的姓氏是什么?": "A2"},
                    "ignored": "x",
                })
                self.assertTrue(ok, error)
                self.assertEqual(code, 200)
                saved_config = json.loads(config_path.read_text(encoding="utf-8"))
                self.assertEqual(saved_config["members"], [{"surname_en": "ZHANG", "given_name_en": "SAN"}])
                self.assertEqual(saved_config["date_range"], {"start": "2027-01-05", "end": "2027-01-20"})
                self.assertEqual(saved_config["account"]["security_answers"]["您母亲的姓氏是什么?"], "A2")
                self.assertEqual(saved_config["account"]["security_answers"]["您在哪里遇见您的配偶?"], "C")
                self.assertNotIn("ignored", saved_config)
                secrets_text = secrets_path.read_text(encoding="utf-8")
                self.assertIn("USVISA_PASSWORD=NEW-SECRET-PASS", secrets_text)
                self.assertIn("PROXY_USER=test-proxy-user", secrets_text)
                self.assertEqual(config_path.stat().st_mode & 0o777, 0o600)
                self.assertEqual(secrets_path.stat().st_mode & 0o777, 0o600)

                reloaded = ac.RealAdminStore(master).snapshot()[0]
                self.assertEqual(reloaded["members"], [{"surname_en": "ZHANG", "given_name_en": "SAN"}])
                self.assertTrue(reloaded["member_ready"])
                self.assertNotIn("成员英文姓名", reloaded["required_missing"])
                self.assertEqual(reloaded["password"], "NEW-SECRET-PASS")

    def test_update_profile_validation_errors(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            with _instance(tmp_path) as (master, _config, _secrets):
                store = ac.RealAdminStore(master)
                self.assertEqual(store.update_profile("missing", {})[0:3:2], (False, 404))
                ok, error, code = store.update_profile("gj_shanghai", {"target_post": "纽约"})
                self.assertFalse(ok)
                self.assertEqual(code, 400)
                self.assertIn("目标领馆", error)
                ok, error, code = store.update_profile("gj_shanghai", {"date_start": "2027/01/05"})
                self.assertFalse(ok)
                self.assertEqual(code, 400)
                ok, error, code = store.update_profile("gj_shanghai", {
                    "date_start": "2027-02-01", "date_end": "2027-01-01"})
                self.assertFalse(ok)
                self.assertEqual(code, 400)
                ok, error, code = store.update_profile("gj_shanghai", {"members": "bad"})
                self.assertFalse(ok)
                self.assertEqual(code, 400)
                ok, error, code = store.update_profile("gj_shanghai", {"profile_mode": "other"})
                self.assertFalse(ok)
                self.assertEqual(code, 400)

    def test_start_and_stop_worker_runs_real_cli_after_required_fields_complete(self):
        class _FakeStdin:
            def __init__(self):
                self.written = []
                self.closed = False

            def write(self, data):
                self.written.append(data)

            def flush(self):
                pass

            def close(self):
                self.closed = True

        class _FakeProc:
            def __init__(self, cmd):
                self.cmd = cmd
                self.pid = 43210
                self.stdin = _FakeStdin()
                self._code = None

            def poll(self):
                return self._code

            def send_signal(self, _sig):
                self._code = 0

            def terminate(self):
                self._code = 0

        spawned = []

        def _fake_popen(cmd, **kwargs):
            proc = _FakeProc(cmd)
            spawned.append(proc)
            return proc

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            with _instance(tmp_path) as (master, config_path, _secrets):
                store = ac.RealAdminStore(master, popen_factory=_fake_popen)
                # Empty members is optional and should allow starting directly
                ok, error, code = store.start_worker("gj_shanghai", immediate=True)
                self.assertTrue(ok, error)
                self.assertEqual(code, 200)
                self.assertEqual(len(spawned), 1)
                ok, error, code = store.stop_worker("gj_shanghai")
                self.assertTrue(ok, error)
                spawned.clear()

                ok, error, code = store.update_profile("gj_shanghai", {
                    "members": [{"surname_en": "ZHANG", "given_name_en": "SAN"}],
                    "date_start": "2027-01-05",
                    "date_end": "2027-01-20",
                    "time_parts": ["morning"],
                    "time_ranges": "08:00-10:00, 14:00-16:00",
                    "blacklist": "2027-01-10",
                })
                self.assertTrue(ok, error)
                saved_cfg = json.loads(config_path.read_text(encoding="utf-8"))
                self.assertEqual(saved_cfg["time_prefs"], {"parts": ["morning"], "ranges": ["08:00-10:00", "14:00-16:00"]})
                self.assertEqual(saved_cfg["blacklist"], ["2027-01-10"])
                from usvisa_v3.config import load_config
                from usvisa_v3.filter import make_rule
                loaded_cfg = load_config(config_path, _secrets, workdir=config_path.parent)
                rule = make_rule(loaded_cfg)
                self.assertEqual(rule.parts, ("morning",))
                self.assertEqual(rule.ranges, (("08:00", "10:00"), ("14:00", "16:00")))
                self.assertEqual(rule.blacklist, frozenset({"2027-01-10"}))

                ok, error, code = store.start_worker("gj_shanghai", immediate=True)
                self.assertTrue(ok, error)
                self.assertEqual(code, 200)
                self.assertEqual(len(spawned), 1)
                self.assertIn("--worker", spawned[0].cmd)
                self.assertIn("--instance", spawned[0].cmd)
                self.assertIn("gj_shanghai", spawned[0].cmd)
                saved = json.loads(config_path.read_text(encoding="utf-8"))
                self.assertEqual(saved["pacing"]["start_mode"], "immediate")
                self.assertNotIn("start_before_release_minutes", saved["pacing"])

                snap = store.snapshot()[0]
                self.assertTrue(snap["worker_running"])
                self.assertEqual(snap["worker_pid"], 43210)

                ok, error, code = store.stop_worker("gj_shanghai")
                self.assertTrue(ok, error)
                self.assertEqual(code, 200)
                self.assertEqual(spawned[0].stdin.written, ["exit\n"])

                ok, error, code = store.start_worker("gj_shanghai", immediate=False)
                self.assertTrue(ok, error)
                saved = json.loads(config_path.read_text(encoding="utf-8"))
                self.assertEqual(saved["pacing"]["start_mode"], "before_release")
                self.assertEqual(saved["pacing"]["start_before_release_minutes"], 15)

    def test_public_reflects_live_status_json_chrome_egress_manual(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            with _instance(tmp_path) as (master, _config, _secrets):
                run_dir = tmp_path / "instances" / "gj_shanghai" / "runs" / "20260101-000000"
                run_dir.mkdir(parents=True)
                (run_dir / "status.json").write_text(json.dumps({
                    "version": 1, "run_id": "20260101-000000", "instance_id": "gj_shanghai",
                    "pid": 43210, "state": "MANUAL_WAIT",
                    "detail": "Cloudflare 安全验证（距下次放号还有 5265 分 56 秒）",
                    "chrome_running": True, "chrome_pid": 43211, "relay_alive": True,
                    "egress_ip": "67.165.3.123", "egress_country": "US", "egress_state": "verified",
                    "manual_reason": "cf_challenge", "manual_since": "2026-12-31T23:09:37+08:00",
                    "clock_offset_ms": 540.2, "clock_uncertainty_ms": 755.6,
                    "night_rest_active": True, "last_error": "人工验证：Cloudflare 安全验证",
                }, ensure_ascii=False), encoding="utf-8")
                log_dir = tmp_path / "instances" / "gj_shanghai" / "logs"
                log_dir.mkdir(parents=True, exist_ok=True)
                (log_dir / "console_worker.log").write_text(
                    "=== [2026-12-31T22:48:58+08:00] 控制台启动 worker（立即开始）===\n"
                    "2026-12-31T22:48:58+08:00 [gj_shanghai] STRONG 启动自检失败：Chrome 不可用\n"
                    "=== [2026-12-31T23:09:22+08:00] 控制台启动 worker（立即开始）===\n"
                    "2026-12-31T23:09:26+08:00 [gj_shanghai] INFO stage 启动自检：出口 IP 67.165.3.123（US）已确认\n"
                    "2026-12-31T23:09:56+08:00 [gj_shanghai] STRONG 重复提醒：人工验证：Cloudflare 安全验证\n",
                    encoding="utf-8")
                store = ac.RealAdminStore(master)
                order = store.snapshot()[0]
                self.assertEqual(order["status"], "MANUAL_WAIT")
                self.assertEqual(order["status_label"], "需要人工")
                self.assertIn("Cloudflare 安全验证", order["detail"])
                self.assertIn("Cloudflare 安全验证", order["current_step"])
                self.assertTrue(order["chrome_running"])
                self.assertEqual(order["chrome_pid"], 43211)
                self.assertTrue(order["relay_alive"])
                self.assertEqual(order["egress_ip"], "67.165.3.123")
                self.assertEqual(order["egress_country"], "US")
                self.assertEqual(order["manual_reason"], "cf_challenge")
                self.assertEqual(order["clock_uncertainty_ms"], 755.6)
                # 日志只保留最后一次启动之后的内容（不混入旧失败运行、不展示重复提醒刷屏、精简为 HH:MM:SS）
                self.assertEqual(order["worker_log_tail"][0],
                                 "=== [2026-12-31T23:09:22+08:00] 控制台启动 worker（立即开始）===")
                self.assertIn("23:09:26  启动自检：出口 IP 67.165.3.123（US）已确认", order["worker_log_tail"])
                self.assertFalse(any("重复提醒" in line for line in order["worker_log_tail"]))
                self.assertFalse(any("Chrome 不可用" in line for line in order["worker_log_tail"]))

    def test_public_stopped_detail_uses_exit_reason_not_stale_detail(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            with _instance(tmp_path) as (master, _config, _secrets):
                run_dir = tmp_path / "instances" / "gj_shanghai" / "runs" / "20260101-000000"
                run_dir.mkdir(parents=True)
                # 停止后 status.json 的 detail 仍是停止前的残留倒计时，不应直接展示
                (run_dir / "status.json").write_text(json.dumps({
                    "version": 1, "run_id": "20260101-000000", "instance_id": "gj_shanghai",
                    "pid": 43210, "state": "STOPPED", "exit_code": 2, "exit_reason": "sigint",
                    "detail": "Cloudflare 安全验证（距下次放号还有 4673 分 48 秒）",
                    "chrome_running": False, "relay_alive": False,
                    "egress_ip": "67.165.3.123", "egress_country": "US", "egress_state": "verified",
                }, ensure_ascii=False), encoding="utf-8")
                store = ac.RealAdminStore(master)
                order = store.snapshot()[0]
                self.assertEqual(order["status"], "STOPPED")
                self.assertFalse(order["worker_running"])
                self.assertEqual(order["detail"], "已停止（原因：手动停止）")
                self.assertNotIn("4673", order["detail"])
                # 未知原因原样展示
                (run_dir / "status.json").write_text(json.dumps({
                    "version": 1, "run_id": "20260101-000000", "instance_id": "gj_shanghai",
                    "pid": 43210, "state": "STOPPED", "exit_code": 1, "exit_reason": "weird_reason",
                    "detail": "旧倒计时残留",
                }, ensure_ascii=False), encoding="utf-8")
                order2 = ac.RealAdminStore(master).snapshot()[0]
                self.assertEqual(order2["detail"], "已停止（原因：weird_reason）")

    def test_status_process_alive_checks_pid_and_create_time(self):
        import psutil
        me = psutil.Process()
        self.assertTrue(ac._status_process_alive({"pid": os.getpid(),
                                                 "process_create_time": me.create_time()}))
        self.assertFalse(ac._status_process_alive({"pid": os.getpid(),
                                                  "process_create_time": me.create_time() + 999.0}))
        self.assertFalse(ac._status_process_alive({"pid": 99999999}))
        self.assertFalse(ac._status_process_alive(None))

    def test_worker_running_detected_from_status_json_after_console_restart(self):
        import psutil
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            with _instance(tmp_path) as (master, _config, _secrets):
                run_dir = tmp_path / "instances" / "gj_shanghai" / "runs" / "20260101-000000"
                run_dir.mkdir(parents=True)
                (run_dir / "status.json").write_text(json.dumps({
                    "version": 1, "run_id": "20260101-000000", "state": "MANUAL_WAIT",
                    "detail": "Cloudflare 安全验证", "pid": os.getpid(),
                    "process_create_time": psutil.Process().create_time(),
                }, ensure_ascii=False), encoding="utf-8")
                store = ac.RealAdminStore(master)
                order = store.snapshot()[0]
                self.assertTrue(order["worker_running"])
                self.assertEqual(order["worker_pid"], os.getpid())
                ok, error, code = store.start_worker("gj_shanghai", immediate=True)
                self.assertFalse(ok)
                self.assertEqual(code, 400)
                self.assertIn("已在运行中", error)

    def test_stop_worker_falls_back_to_status_pid_sigint(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            with _instance(tmp_path) as (master, _config, _secrets):
                run_dir = tmp_path / "instances" / "gj_shanghai" / "runs" / "20260101-000000"
                run_dir.mkdir(parents=True)
                (run_dir / "status.json").write_text(json.dumps({
                    "version": 1, "state": "MANUAL_WAIT", "pid": 43210,
                }, ensure_ascii=False), encoding="utf-8")
                store = ac.RealAdminStore(master)
                killed = []
                with mock.patch.object(ac, "_status_process_alive", side_effect=[True, False]), \
                        mock.patch.object(ac.os, "kill", side_effect=lambda pid, sig: killed.append((pid, sig))):
                    ok, error, code = store.stop_worker("gj_shanghai")
                self.assertTrue(ok, error)
                self.assertEqual(code, 200)
                self.assertEqual(killed, [(43210, signal.SIGINT)])


class AdminHtmlTests(unittest.TestCase):
    def test_html_contains_real_management_contract_and_no_mock_controls(self):
        html = ac.ADMIN_HTML
        required = [
            "美签守候 V4 管理台",
            "一个用户/订单 = 一条记录",
            "/api/orders",
            "/api/action",
            "update_profile",
            "reload",
            "开始抢号",
            "是否立即",
            "停止",
            "field-missing",
            "input-missing",
            "账号用户名",
            "登录密码",
            "签证类型",
            "区域/领馆",
            "目标领馆",
            "放号时间",
            "日期范围开始",
            "时段偏好",
            "自定义时段范围",
            "排除日期",
            "代理用户名",
            "代理密码",
            "成员英文姓名",
            "安全问题",
            "必填",
            "待填写（必填）",
            "保存资料",
            "添加成员",
            "带 * 号",
            "setInterval(refresh, 1000)",
        ]
        for token in required:
            self.assertIn(token, html, token)
        for removed in ("陈先生", "林女士", "ORD-20261230", "恢复 Mock 数据", "模拟需要人工", "MOCK-", "detail-grid"):
            self.assertNotIn(removed, html, removed)
        self.assertNotIn("http://", html)
        self.assertNotIn("https://", html)
        self.assertIn("127.0.0.1", html)

    def test_status_css_classes_are_present(self):
        for token in ("idle", "wait", "run", "ok", "off", "manual", "miss"):
            self.assertIn(f".{token} {{", ac.ADMIN_HTML, token)


class AdminHttpTests(unittest.TestCase):
    def test_get_page_and_orders_are_local_only_and_json_safe(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            with _instance(tmp_path) as (master, _config, _secrets):
                with _running_server(master) as server:
                    port = server.server_address[1]
                    code, headers, raw, _ = _request(port, "GET", "/")
                    self.assertEqual(code, 200)
                    self.assertIn("text/html", headers.get("content-type", ""))
                    self.assertEqual(headers.get("cache-control"), "no-store")
                    self.assertEqual(headers.get("x-content-type-options"), "nosniff")
                    html = raw.decode("utf-8")
                    self.assertIn("美签守候 V4 管理台", html)
                    self.assertIn("保存资料", html)

                    code, headers, raw, payload = _request(port, "GET", "/api/orders")
                    self.assertEqual(code, 200)
                    self.assertIn("application/json", headers.get("content-type", ""))
                    self.assertEqual(headers.get("cache-control"), "no-store")
                    self.assertEqual(headers.get("x-content-type-options"), "nosniff")
                    self.assertIn("server_time", payload)
                    orders = _orders_by_id(payload)
                    self.assertEqual(set(orders), {"gj_shanghai"})
                    self.assertEqual(orders["gj_shanghai"]["username"], "GJ197105258914")
                    self.assertEqual(orders["gj_shanghai"]["password"], PASSWORD)
                    self.assertEqual(orders["gj_shanghai"]["proxy_pass"], "test-proxy-pass")
                    self.assertEqual(
                        {qa["question"]: qa["answer"] for qa in orders["gj_shanghai"]["security_questions"]},
                        SECURITY_ANSWERS,
                    )

                    code, headers, raw, _ = _request(port, "HEAD", "/api/orders")
                    self.assertEqual(code, 200)
                    self.assertEqual(raw, b"")
                    self.assertGreater(int(headers.get("content-length", "0")), 0)

                    code, _headers, raw, payload = _request(port, "GET", "/api/missing")
                    self.assertEqual(code, 404)
                    self.assertEqual(payload, {"ok": False, "error": "not found"})
                    self.assertEqual(raw.decode("utf-8"), json.dumps(payload, ensure_ascii=False))

    def test_post_actions_update_profile_and_validate(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            with _instance(tmp_path) as (master, config_path, secrets_path):
                with _running_server(master) as server:
                    port = server.server_address[1]
                    code, _headers, _raw, payload = _request(port, "POST", "/api/action", {"action": "reload"})
                    self.assertEqual(code, 200)
                    self.assertTrue(payload["ok"])
                    self.assertEqual(set(_orders_by_id(payload)), {"gj_shanghai"})

                    code, _headers, _raw, payload = _request(port, "POST", "/api/action", {"action": "update_profile"})
                    self.assertEqual(code, 400)
                    self.assertEqual(payload, {"ok": False, "error": "缺少 order_id"})

                    code, _headers, _raw, payload = _request(port, "POST", "/api/action", {
                        "order_id": "gj_shanghai", "action": "unknown"})
                    self.assertEqual(code, 400)
                    self.assertEqual(payload, {"ok": False, "error": "未知 action"})

                    code, _headers, _raw, payload = _request(port, "POST", "/api/action", {
                        "order_id": "missing", "action": "update_profile", "profile": {}})
                    self.assertEqual(code, 404)
                    self.assertEqual(payload["ok"], False)

                    code, _headers, _raw, payload = _request(port, "POST", "/api/action", {
                        "order_id": "gj_shanghai", "action": "update_profile",
                        "profile": {"members": [{"surname_en": "ZHANG", "given_name_en": "SAN"}]}})
                    self.assertEqual(code, 200)
                    self.assertTrue(payload["ok"])
                    order = _orders_by_id(payload)["gj_shanghai"]
                    self.assertTrue(order["member_ready"])
                    self.assertNotIn("成员英文姓名", order["required_missing"])
                    saved = json.loads(config_path.read_text(encoding="utf-8"))
                    self.assertEqual(saved["members"][0]["surname_en"], "ZHANG")
                    self.assertEqual(config_path.stat().st_mode & 0o777, 0o600)
                    self.assertEqual(secrets_path.stat().st_mode & 0o777, 0o600)

                    code, _headers, _raw, payload = _request(port, "POST", "/api/missing", {"action": "reload"})
                    self.assertEqual(code, 404)
                    self.assertEqual(payload, {"ok": False, "error": "not found"})

    def test_main_reports_port_in_use_without_traceback(self):
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.bind(("127.0.0.1", 0))
        sock.listen(1)
        try:
            port = sock.getsockname()[1]
            err = StringIO()
            with redirect_stderr(err):
                code = ac.main(["--port", str(port)])
            self.assertEqual(code, 1)
            self.assertIn("已被占用", err.getvalue())
            self.assertIn("--port", err.getvalue())
        finally:
            sock.close()

    def test_unsupported_methods_get_405(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            with _instance(tmp_path) as (master, _config, _secrets):
                with _running_server(master) as server:
                    port = server.server_address[1]
                    for method, path in (
                        ("PUT", "/"),
                        ("DELETE", "/api/action"),
                        ("PATCH", "/api/orders"),
                        ("OPTIONS", "/"),
                    ):
                        with self.subTest(method=method, path=path):
                            code, headers, raw, _payload = _request(port, method, path)
                            self.assertEqual(code, 405)
                            self.assertEqual(headers.get("allow"), "GET, HEAD, POST")
                            self.assertEqual(headers.get("cache-control"), "no-store")
                            self.assertEqual(headers.get("x-content-type-options"), "nosniff")
                            self.assertEqual(raw, b"")


if __name__ == "__main__":
    unittest.main()
