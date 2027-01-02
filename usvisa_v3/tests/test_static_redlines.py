"""§19.3 静态红线检查（扫描生产源码，排除 tests/）。"""
from __future__ import annotations

import ast
import re
import unittest
from pathlib import Path

from usvisa_v3.filter import Rule

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "usvisa_v3"


def _source_files():
    for path in sorted(SRC.rglob("*")):
        if not path.is_file():
            continue
        if "tests" in path.relative_to(SRC).parts or "__pycache__" in path.parts:
            continue
        if path.suffix in {".py", ".js", ".json", ".md", ".txt"}:
            yield path


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8", errors="replace")


class StaticRedlineTests(unittest.TestCase):
    def test_static_forbidden_identifiers(self):
        forbidden = [
            "_captcha_solver", "solve_image", "_fill_login_captcha", "ensure_passed",
            "_challenge_guard", "CAPTCHA_SOLVER", "NET_HEAL", "turnstilePatch", "set_upstream",
        ]
        hits = []
        for path in _source_files():
            text = _read(path)
            for token in forbidden:
                if token in text:
                    hits.append(f"{path.name}:{token}")
            if re.search(r"(?:^|\n)\s*(?:import|from)\s+meiqian\b", text):
                hits.append(f"{path.name}:meiqian-import")
        self.assertEqual(hits, [])

    def test_static_production_payload_has_no_test_origin(self):
        rule = Rule(post="上海", names=("TEST USER",), route="interview", route_verified=True)
        payload = rule.calendar_payload()
        self.assertNotIn("test_origin", payload)
        self.assertFalse(any("test_origin" in str(k) for k in payload))
        for path in SRC.glob("*.py"):
            self.assertNotIn("test_origin", _read(path), path.name)
        calendar_js = _read(SRC / "calendar.js")
        login_js = _read(SRC / "login.js")
        self.assertIn('rule.test_origin && rule.test_origin === location.origin && location.hostname === "127.0.0.1"', calendar_js)
        self.assertIn('data.test_origin === location.origin && location.hostname === "127.0.0.1"', login_js)
        harness = SRC / "tests" / "js_harness.py"
        self.assertTrue(harness.exists(), "tests/js_harness.py 必须存在且为唯一注入点")
        self.assertIn("test_origin", _read(harness))

    def test_static_login_js_terms_no_long_wait(self):
        login_js = _read(SRC / "login.js")
        self.assertNotIn("submit_terms", login_js)
        self.assertNotIn("setTimeout", login_js)
        self.assertNotIn("setInterval", login_js)
        self.assertNotRegex(login_js, r"for\s*\([^)]*(?:45|60)")
        self.assertIn("inspect_terms", login_js)

    def test_static_no_sntp_or_udp_time_source(self):
        tokens = ["sntp", "time.apple.com", "/usr/bin/sntp", "/usr/sbin/sntp"]
        for path in _source_files():
            text = _read(path)
            for token in tokens:
                self.assertNotIn(token, text, f"{path.name}:{token}")
            self.assertNotRegex(text, r"(?:UDP|udp)[^\n]{0,12}\b123\b")
            self.assertNotRegex(text, r"port\s*=\s*123\b")

    def test_static_calendar_js_no_network_and_page_no_arg_error(self):
        calendar_js = _read(SRC / "calendar.js")
        self.assertNotIn("fetch(", calendar_js)
        self.assertNotIn("XMLHttpRequest", calendar_js)
        self.assertNotIn("sendBeacon", calendar_js)
        browser_py = _read(SRC / "browser.py")
        match = re.search(r"def run_js_raw\(.*?(?=\n    def |\nclass )", browser_py, re.S)
        self.assertIsNotNone(match)
        body = match.group(0)
        self.assertNotIn("args", body.split("except", 1)[1] if "except" in body else "")

    def test_static_status_board_readonly(self):
        text = _read(SRC / "status_board.py")
        write_tokens = [
            "write_text", "write_bytes", "os.replace", "os.remove", "os.unlink",
            "shutil", "chmod", "rename", "mkdir", "run.lock", "active.lock",
            "AlertWorker", "notify(", "osascript", "launcher", "main_loop",
            ".relay", "import relay", "from .relay", "browser",
        ]
        for token in write_tokens:
            self.assertNotIn(token, text, token)
        self.assertNotRegex(text, r"open\([^)]*['\"][wax]")
        self.assertNotRegex(text, r"\bopen\(")
        self.assertNotIn("relay", text.replace("relay_alive", "").lower())

    def test_static_status_board_http_readonly(self):
        text = _read(SRC / "status_board.py")
        self.assertIn("def do_GET", text)
        self.assertIn("def do_HEAD", text)
        for token in ["do_POST", "do_PUT", "do_DELETE", "do_PATCH", "0.0.0.0", "--host", 'HTTPServer(("",']:
            self.assertNotIn(token, text, token)
        self.assertNotIn("http://", text)
        self.assertNotIn("https://", text)
        self.assertIn("127.0.0.1", text)
        self.assertIn("Cache-Control", text)
        self.assertIn("no-store", text)
        self.assertIn("X-Content-Type-Options", text)
        self.assertIn("nosniff", text)
        self.assertIn("Allow", text)
        self.assertNotIn("members", text)
        self.assertNotIn("password", text.lower())
        self.assertNotIn("config.json", text)
        self.assertNotIn("secrets.env", text)
        self.assertNotRegex(text, r"<form|<button|onclick=")

    def test_static_status_board_no_network_client(self):
        text = _read(SRC / "status_board.py")
        for token in ["requests", "httpx", "urllib.request", "socket.create_connection",
                      "subprocess", "Popen", "os.kill"]:
            self.assertNotIn(token, text, token)
        imports = set()
        tree = ast.parse(text)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imports.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imports.add(node.module.split(".")[0])
        allowed = {"__future__", "json", "os", "sys", "threading", "time", "datetime", "http", "pathlib", "typing", "psutil"}
        self.assertTrue(imports <= allowed, imports - allowed)

    def test_static_status_board_whitelist_fields(self):
        text = _read(SRC / "status_board.py")
        self.assertIn("member_count", text)
        self.assertIn("VIEW_FIELDS", text)
        # 白名单字段应覆盖 §3.3 核心视图
        required = [
            "instance_id", "state", "state_display", "step", "detail", "start_mode",
            "scheduled_start_at", "scheduled_release_at", "next_release_at", "next_release_post",
            "countdown_seconds", "worker_alive", "pid", "process_create_time",
            "heartbeat_age_seconds", "chrome_running", "chrome_pid", "relay_alive",
            "egress_state", "egress_ip", "budget_state", "budget_expires_at",
            "budget_remaining_seconds", "manual_required", "manual_reason", "manual_since",
            "intent_pending", "last_error", "exit_code", "exit_reason", "failed_stage",
            "release_retry_used", "release_retry_ok", "release_retry_failed", "evidence_dir",
        ]
        for key in required:
            self.assertIn(f'"{key}"', text, key)

    def test_static_scheduled_wait_no_resource_init(self):
        main_loop = _read(SRC / "main_loop.py")
        tree = ast.parse(main_loop)
        wanted = {"wait_for_planned_start", "_step_scheduled_wait", "_scheduled_detail"}
        chunks = []
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in wanted:
                chunks.append(ast.get_source_segment(main_loop, node) or "")
            if isinstance(node, ast.ClassDef):
                for child in node.body:
                    if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) and child.name in wanted:
                        chunks.append(ast.get_source_segment(main_loop, child) or "")
        self.assertTrue(chunks)
        banned = ["Relay(", "launch_chrome", "ChromeLauncher", "Caffeinate", "caffeinate",
                  "registry.register", "probe_egress", "EgressMonitor", "set_lease"]
        for chunk in chunks:
            for token in banned:
                self.assertNotIn(token, chunk)

    def test_static_release_retry_single_nav_path(self):
        scheduler = _read(SRC / "scheduler.py")
        self.assertIn("win.extra_used", scheduler)
        self.assertIn("release_retry_used", scheduler)
        self.assertIn("late_recovered_used", scheduler)
        state = _read(SRC / "state.py")
        match = re.search(r"def mark_failed\(.*?(?=\n    def |\nclass )", state, re.S)
        self.assertIsNotNone(match)
        body = match.group(0)
        self.assertNotRegex(body, r'release_ok"\s*:\s*False')
        self.assertNotIn("release_retry_ok", body)
        self.assertNotIn("late_recovered_ok", body)

    def test_static_alert_title_v4(self):
        alerts = _read(SRC / "alerts.py")
        self.assertIn('TITLE_PREFIX = "美签守候 V4"', alerts)
        self.assertIn('f"{TITLE_PREFIX} [{instance_id}]"', alerts)
        for path in _source_files():
            if path.name == "alerts.py":
                continue
            text = _read(path)
            self.assertNotIn("美签守候 V6", text, path.name)

    def test_static_launcher_and_registry_boundaries(self):
        launcher = _read(SRC / "launcher.py")
        instances = _read(SRC / "instances.py")
        for text, name in ((launcher, "launcher"), (instances, "instances")):
            for mod in ["usvisa_v3.browser", "usvisa_v3.relay", "usvisa_v3.main_loop",
                        "from .browser", "from .relay", "from .main_loop"]:
                self.assertNotIn(mod, text, f"{name}:{mod}")
        self.assertEqual(launcher.count("subprocess.Popen"), 1)
        self.assertNotIn("chmod", launcher.lower())
        registry = _read(SRC / "registry.py")
        for key in ["instance_id", "pid", "process_create_time", "account_fp", "member_fps",
                    "proxy_session_fp", "egress_ip", "workdir_real", "registered_at", "updated_at"]:
            self.assertIn(f'"{key}"', registry)
        for token in ["password", "security_answers", "USVISA_PASSWORD", "IPROYAL_PASS", "PROXY_PASS"]:
            self.assertNotIn(token, registry)
        self.assertNotIn("os.environ", _read(SRC / "paths.py").split("DEFAULT_ACTIVE_DIR")[0] + "DEFAULT_ACTIVE_DIR")

    def test_static_per_instance_state_machine(self):
        for name in ["main_loop.py", "scheduler.py", "booker.py"]:
            text = _read(SRC / name)
            self.assertNotRegex(text, r"instances\s*\[\s*['\"]", name)
            self.assertNotIn("for instance in instances", text)
            self.assertNotIn("all_instances", text)

    def test_static_auto_click_module_gated(self):
        """自动过验证插拔式门控：只允许 main_loop._build_auto_clicker 惰性导入与引用。"""
        main_loop = _read(SRC / "main_loop.py")
        tree = ast.parse(main_loop)
        builder = None
        for node in ast.walk(tree):
            if isinstance(node, ast.ClassDef):
                for child in node.body:
                    if isinstance(child, ast.FunctionDef) and child.name == "_build_auto_clicker":
                        builder = ast.get_source_segment(main_loop, child)
        self.assertIsNotNone(builder, "main_loop 必须保留 _build_auto_clicker 门控入口")
        self.assertIn("ChallengeAutoClicker", builder)
        self.assertIn("auto_challenge_click", builder)
        # 模块级不允许 import challenge_click（必须函数内惰性导入，开关关闭零加载）
        for node in tree.body:
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                seg = ast.get_source_segment(main_loop, node) or ""
                self.assertNotIn("challenge_click", seg)
        # 生产代码中除 main_loop 外任何模块不得导入/引用自动点击模块
        for path in SRC.glob("*.py"):
            if path.name in {"main_loop.py", "challenge_click.py"}:
                continue
            text = _read(path)
            for token in ["from .challenge_click", "import challenge_click",
                          "ChallengeAutoClicker"]:
                self.assertNotIn(token, text, f"{path.name}:{token}")

    def test_static_challenge_click_no_js_injection(self):
        """challenge_click 只允许 CDP 协议域（DOM/Input），禁止任何 JS 注入。"""
        text = _read(SRC / "challenge_click.py")
        for token in ["run_js", "Runtime.evaluate", "Page.evaluate", "callFunctionOn",
                      "Runtime.callFunctionOn", ".click()", "elements("]:
            self.assertNotIn(token, text, token)
        self.assertIn("DOM.getDocument", text)
        self.assertIn("Input.dispatchMouseEvent", text)


if __name__ == "__main__":
    unittest.main()
