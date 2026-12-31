"""真实 JS 执行层的离线 mock 站点 harness（仅测试使用，不访问外网/真实代理）。

在 127.0.0.1 临时静态 HTTP 服务上加载 fixtures/pages 下的页面，用本机 Chrome
（独立临时 user-data-dir、host-resolver-rules 映射到 127.0.0.1、无代理）执行
生产 calendar.js（3 参）与 login.js（2 参）源码。仅本模块在测试 payload 中注入
test_origin；生产 payload 不携带该字段。
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

PAGES_DIR = Path(__file__).resolve().parent / "fixtures" / "pages"
SRC_DIR = Path(__file__).resolve().parents[1]
CALENDAR_JS = SRC_DIR / "calendar.js"
LOGIN_JS = SRC_DIR / "login.js"

DEFAULT_ROUTES = {
    "/zh-CN/SignIn": "login.html",
    "/zh-CN/": "home_public.html",
    "/zh-CN/schedule/": "calendar_zh.html",
    "/en-US/schedule/": "calendar_en.html",
    "/zh-CN/TermsAndConditions": "terms.html",
    "/zh-CN/confirmation": "confirmation_generic.html",
}

CHROME_CANDIDATES = (
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/Applications/Chromium.app/Contents/MacOS/Chromium",
    "/Applications/Google Chrome Canary.app/Contents/MacOS/Google Chrome Canary",
)


def find_chrome() -> str | None:
    env_path = os.environ.get("USVISA_V3_CHROME")
    if env_path and Path(env_path).exists():
        return env_path
    for path in CHROME_CANDIDATES:
        if Path(path).exists():
            return path
    for name in ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser"):
        found = shutil.which(name)
        if found:
            return found
    return None


def browser_available() -> bool:
    if find_chrome() is None:
        return False
    try:
        import DrissionPage  # noqa: F401
    except Exception:
        return False
    return True


class _FixtureHandler(BaseHTTPRequestHandler):
    server_version = "UsvisaV3Mock/1.0"

    def log_message(self, format, *args):  # noqa: A002
        return

    def _send(self, status: int, body: bytes, content_type: str = "text/html; charset=utf-8"):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def do_GET(self):  # noqa: N802
        parts = urlsplit(self.path)
        query = parse_qs(parts.query)
        fixture = (query.get("page") or [""])[0]
        path = PAGES_DIR / fixture if fixture and fixture.endswith(".html") and "/" not in fixture and "\\" not in fixture and ".." not in fixture else None
        if path is None or not path.is_file():
            fixture = DEFAULT_ROUTES.get(parts.path, "")
            path = PAGES_DIR / fixture if fixture else None
        if path is None or not path.is_file():
            self._send(404, b"not found", "text/plain; charset=utf-8")
            return
        self._send(200, path.read_bytes())

    def do_HEAD(self):  # noqa: N802
        self.do_GET()


class MockSite:
    """仅 loopback 的静态 fixture 服务。"""

    def __init__(self):
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _FixtureHandler)
        self._server.daemon_threads = True
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    @property
    def port(self) -> int:
        return int(self._server.server_address[1])

    @property
    def origin(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def url(self, path: str, fixture: str | None = None) -> str:
        if fixture:
            return f"{self.origin}{path}?page={fixture}"
        return f"{self.origin}{path}"

    def close(self):
        try:
            self._server.shutdown()
        except Exception:
            pass
        try:
            self._server.server_close()
        except Exception:
            pass


class ChromeSiteHarness:
    """启动隔离 Chrome 并在 fixture 上执行生产 JS。"""

    def __init__(self, *, headless: bool = True, chrome_bin: str | None = None):
        self.chrome_bin = chrome_bin or find_chrome()
        if not self.chrome_bin:
            raise RuntimeError("chrome_not_found")
        self.headless = headless
        self.site = MockSite()
        self.profile_dir = tempfile.mkdtemp(prefix="usvisa-v3-js-")
        self.browser = None
        self.tab = None
        self._calendar_js = CALENDAR_JS.read_text(encoding="utf-8")
        self._login_js = LOGIN_JS.read_text(encoding="utf-8")
        self._start_browser()

    def _start_browser(self):
        from DrissionPage import Chromium, ChromiumOptions

        co = ChromiumOptions()
        co.set_paths(browser_path=self.chrome_bin, user_data_path=self.profile_dir)
        co.auto_port()
        co.headless(self.headless)
        co.set_argument("--no-first-run")
        co.set_argument("--no-default-browser-check")
        co.set_argument("--disable-background-networking")
        co.set_argument("--disable-component-update")
        co.set_argument("--disable-default-apps")
        co.set_argument("--disable-sync")
        co.set_argument("--metrics-recording-only")
        co.set_argument("--window-size=1280,1024")
        co.set_argument("--host-resolver-rules=MAP * 127.0.0.1, EXCLUDE localhost")
        self.browser = Chromium(co)
        self.tab = self.browser.latest_tab
        self.tab.get(self.site.origin + "/zh-CN/")

    def close(self):
        try:
            if self.browser is not None:
                self.browser.quit()
        except Exception:
            pass
        try:
            self.site.close()
        except Exception:
            pass
        shutil.rmtree(self.profile_dir, ignore_errors=True)
        self.browser = None
        self.tab = None

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False

    @property
    def origin(self) -> str:
        return self.site.origin

    def _ready(self, timeout: float = 3.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                state = self.tab.run_js("return document.readyState")
            except Exception:
                state = ""
            if state == "complete":
                return
            time.sleep(0.02)

    def open(self, fixture: str, path: str = "/zh-CN/schedule/"):
        url = self.site.url(path, fixture)
        try:
            self.tab.get(url)
        except Exception:
            pass
        self._ready()

    def _eval(self, source: str, args: list[Any]):
        wrapper = (
            "const src = arguments[0]; const args = JSON.parse(arguments[1]); "
            "return (new Function(src)).apply(null, args);"
        )
        return self.tab.run_js(wrapper, source, json.dumps(args, ensure_ascii=False))

    def eval_on_page(self, script: str, *args):
        return self.tab.run_js(script, *args)

    def calendar(
        self,
        fixture: str,
        *,
        action: str = "inspect",
        rule: Any = None,
        pick: dict | None = None,
        path: str = "/zh-CN/schedule/",
        inject_origin: bool = True,
        extra: dict | None = None,
        reload: bool = True,
    ):
        if reload:
            self.open(fixture, path)
        if rule is None:
            payload = {
                "post": "上海",
                "post_en": "SHANGHAI",
                "posts": ["北京", "上海", "广州", "沈阳", "武汉"],
                "names": ["TEST USER"],
                "route": "interview",
                "route_verified": True,
                "highlight": None,
                "post_aliases": [
                    {"post": "北京", "post_en": "BEIJING"},
                    {"post": "上海", "post_en": "SHANGHAI"},
                    {"post": "广州", "post_en": "GUANGZHOU"},
                    {"post": "沈阳", "post_en": "SHENYANG"},
                    {"post": "武汉", "post_en": "WUHAN"},
                ],
            }
        elif isinstance(rule, dict):
            payload = dict(rule)
        elif hasattr(rule, "calendar_payload"):
            payload = dict(rule.calendar_payload())
        else:
            raise TypeError("unsupported rule")
        if inject_origin:
            payload["test_origin"] = self.origin
        if extra:
            payload.update(extra)
        pick_data = {"date": "2027-01-12", "time_slot": "08:45"}
        if pick:
            pick_data.update(pick)
        return self._eval(self._calendar_js, [action, payload, pick_data])

    def login(
        self,
        fixture: str,
        *,
        action: str = "inspect",
        data: dict | None = None,
        path: str = "/zh-CN/SignIn",
        inject_origin: bool = True,
        reload: bool = True,
    ):
        if reload:
            self.open(fixture, path)
        payload = dict(data or {})
        if inject_origin:
            payload["test_origin"] = self.origin
        return self._eval(self._login_js, [action, payload])

    def real_click(self, selector: str):
        """用真实 Chrome CDP Input.dispatchMouseEvent 点击可见元素中心。"""
        rect = self.tab.run_js(
            "const el = document.querySelector(arguments[0]); if (!el) return null;"
            "const r = el.getBoundingClientRect();"
            "return {x: r.left + r.width / 2, y: r.top + r.height / 2, w: r.width, h: r.height};",
            selector,
        )
        if not rect:
            return False
        x = float(rect["x"])
        y = float(rect["y"])
        self.tab.run_cdp(
            "Input.dispatchMouseEvent",
            type="mouseMoved",
            x=x,
            y=y,
            button="none",
        )
        self.tab.run_cdp(
            "Input.dispatchMouseEvent",
            type="mousePressed",
            x=x,
            y=y,
            button="left",
            clickCount=1,
        )
        self.tab.run_cdp(
            "Input.dispatchMouseEvent",
            type="mouseReleased",
            x=x,
            y=y,
            button="left",
            clickCount=1,
        )
        return True

    def run_calendar_selftest(self) -> dict:
        checks = {}
        checks["origin_guard"] = self.calendar("calendar_zh.html", action="inspect")
        checks["en_choose_post"] = self.calendar("calendar_en.html", action="inspect", path="/en-US/schedule/")
        self.open("calendar_en.html", path="/en-US/schedule/")
        checks["en_select_post"] = self.calendar("calendar_en.html", action="select_post", path="/en-US/schedule/")
        checks["capacity_partial"] = self.calendar("calendar_capacity_partial.html", action="inspect")
        checks["capacity_full"] = self.calendar("calendar_capacity_full.html", action="inspect")
        checks["date_only"] = self.calendar("calendar_date_only.html", action="inspect")
        checks["empty"] = self.calendar("calendar_empty.html", action="inspect")
        checks["wrong_group"] = self.calendar("calendar_wrong_group.html", action="inspect")
        checks["confirmation_generic"] = self.calendar(
            "confirmation_generic.html", action="inspect", path="/zh-CN/confirmation/",
            rule={
                "post": "上海", "post_en": "SHANGHAI", "posts": ["上海"],
                "names": ["TEST USER"], "route": "interview", "route_verified": True,
                "highlight": None, "post_aliases": [{"post": "上海", "post_en": "SHANGHAI"}],
            },
        )
        checks["confirmation_en"] = self.calendar(
            "confirmation_en.html", action="inspect", path="/zh-CN/confirmation/",
            rule={
                "post": "上海", "post_en": "SHANGHAI", "posts": ["上海"],
                "names": ["TEST USER"], "route": "auto", "route_verified": False,
                "highlight": None, "post_aliases": [{"post": "上海", "post_en": "SHANGHAI"}],
            },
        )
        checks["login_inspect"] = self.login("login.html", action="inspect")
        checks["home_auth"] = self.login("home_auth.html", action="inspect", path="/zh-CN/")
        checks["home_public"] = self.login("home_public.html", action="inspect", path="/zh-CN/")
        checks["kba_inspect"] = self.login("kba.html", action="inspect")
        checks["terms_inspect"] = self.login(
            "terms.html", action="inspect_terms", path="/zh-CN/TermsAndConditions"
        )
        return checks


def _selftest(require_browser: bool) -> int:
    if not browser_available():
        msg = "js_harness: Chrome/DrissionPage 不可用，跳过真实 JS 自检"
        print(msg, file=sys.stderr if require_browser else sys.stdout)
        return 2 if require_browser else 0
    try:
        with ChromeSiteHarness() as h:
            results = h.run_calendar_selftest()
        ok = (
            results["origin_guard"].get("kind") == "calendar"
            and results["en_choose_post"].get("kind") == "choose_post"
            and results["en_select_post"].get("kind") == "clicked"
            and results["capacity_partial"].get("full") is False
            and results["capacity_partial"].get("times") == ["08:45"]
            and results["capacity_full"].get("full") is True
            and results["date_only"].get("date_only") is True
            and results["empty"].get("kind") == "empty"
            and results["wrong_group"].get("kind") == "wrong_group"
            and results["confirmation_generic"].get("kind") == "confirmation"
            and results["login_inspect"].get("kind") == "login_form"
            and results["home_auth"].get("kind") == "home"
            and results["home_public"].get("kind") == "login_landing"
            and results["kba_inspect"].get("kind") == "kba"
            and results["terms_inspect"].get("kind") == "terms"
        )
        print(json.dumps({"ok": ok, "results": results}, ensure_ascii=False, indent=2))
        return 0 if ok else 1
    except Exception as exc:
        print(f"js_harness: 执行失败: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="美签 V3/V4 离线真实 JS harness")
    parser.add_argument("--require-browser", action="store_true", help="无 Chrome 时视为失败")
    args = parser.parse_args(argv)
    return _selftest(args.require_browser)


if __name__ == "__main__":
    raise SystemExit(main())
