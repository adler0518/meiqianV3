"""可见 Chrome、持久/fresh profile、白名单页面封装与动作两段式契约。"""
from __future__ import annotations

import json
import os
import shutil
import socket
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from . import gates

ALLOWED_NAV_HOSTS = {"www.usvisascheduling.com", "usvisascheduling.com", "atlasauth.b2clogin.com"}
SIGNIN_URL = gates.SIGNIN_URL
PORTAL_HOME = "https://www.usvisascheduling.com/zh-CN/"
CALENDAR_URL = "https://www.usvisascheduling.com/zh-CN/schedule/"
OWNER_FLAG = "--usvisa-v3"
CHROME_ARGS = (
    OWNER_FLAG,
    "--window-size=1440,900",
    "--lang=zh-CN",
    "--no-first-run",
    "--no-default-browser-check",
    "--disable-background-networking",
    "--disable-component-update",
    "--disable-sync",
    "--disable-breakpad",
    "--disable-features=Translate",
)
COUNTRY_TIMEZONE = {
    "US": "America/New_York",
    "CA": "America/Toronto",
    "GB": "Europe/London",
    "UK": "Europe/London",
    "DE": "Europe/Berlin",
    "FR": "Europe/Paris",
    "NL": "Europe/Amsterdam",
    "HK": "Asia/Hong_Kong",
    "SG": "Asia/Singapore",
    "JP": "Asia/Tokyo",
    "KR": "Asia/Seoul",
    "TW": "Asia/Taipei",
    "AU": "Australia/Sydney",
    "CN": "Asia/Shanghai",
}


def timezone_for_country(country: str | None) -> str | None:
    code = str(country or "").strip().upper()
    return COUNTRY_TIMEZONE.get(code)
DEFAULT_CHROME_BIN = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
CALENDAR_TERMINAL_KINDS = {
    "calendar", "empty", "confirmation", "unverified_confirmation", "wrong_group",
    "post_missing", "route_unverified", "route_mismatch", "post_mismatch", "choose_post",
    "access", "unrecognized_calendar", "payment_gate", "challenge", "blocked",
}
CONFIRMATION_TERMINAL_KINDS = {
    "confirmation", "unverified_confirmation", "route_mismatch", "route_unverified",
    "wrong_group", "post_missing", "challenge", "blocked", "site_challenge",
}


class PageNetworkError(RuntimeError):
    def __init__(self, kind: str, detail: str = ""):
        super().__init__(kind)
        self.kind = kind
        self.detail = detail or kind


class PageActionError(RuntimeError):
    def __init__(self, action: str, type_name: str):
        super().__init__(action)
        self.action = action
        self.type_name = type_name


class NavNotAllowed(PageNetworkError):
    def __init__(self, detail: str = "页面离开白名单域名"):
        super().__init__("nav_not_allowed", detail)


@dataclass(frozen=True)
class NavResult:
    kind: str
    page_kind: str | None
    sample: dict | None
    detail: str = ""
    new_document: bool = True
    doc_time_origin: float | None = None


@dataclass(frozen=True)
class ActionHandle:
    action: str
    old_identity: dict
    result: dict | None
    reloading: bool = False


def _read_js(name: str) -> str:
    return (Path(__file__).with_name(name)).read_text(encoding="utf-8")


def assert_nav_allowed(url: str) -> None:
    parsed = urlsplit(url or "")
    if parsed.scheme != "https" or parsed.hostname not in ALLOWED_NAV_HOSTS:
        raise NavNotAllowed("页面离开白名单域名")


def find_chrome() -> str | None:
    if os.path.isfile(DEFAULT_CHROME_BIN) and os.access(DEFAULT_CHROME_BIN, os.X_OK):
        return DEFAULT_CHROME_BIN
    for name in ("google-chrome", "chromium", "Chromium"):
        found = shutil.which(name)
        if found:
            return found
    return None


def chrome_available() -> bool:
    return find_chrome() is not None


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


class ChromeLauncher:
    def __init__(self, chrome_bin: str | None = None):
        self.chrome_bin = chrome_bin

    def build_options(self, profile_dir, relay_port: int, chrome_bin: str | None = None):
        from DrissionPage import ChromiumOptions

        options = ChromiumOptions(read_file=False)
        binary = chrome_bin or self.chrome_bin or find_chrome()
        if binary:
            options.set_browser_path(binary)
        options.set_local_port(free_port())
        options.set_user_data_path(str(profile_dir))
        options.set_proxy(f"http://127.0.0.1:{int(relay_port)}")
        for arg in CHROME_ARGS:
            options.set_argument(arg)
        options.set_load_mode("none")
        options.set_timeouts(base=5, page_load=20, script=5)
        options.set_pref("credentials_enable_service", False)
        options.set_pref("profile.password_manager_enabled", False)
        options.set_pref("profile.password_manager_leak_detection", False)
        options.set_pref("translate.enabled", False)
        return options

    def launch(self, profile_dir, relay_port: int, *, guard=None, clock=None,
               chrome_bin: str | None = None) -> "ChromeSession":
        from DrissionPage import Chromium

        if chrome_bin is None and self.chrome_bin is None and find_chrome() is None:
            raise PageNetworkError("chrome_unavailable", "未找到可执行的 Google Chrome")
        profile_dir = Path(profile_dir)
        profile_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(profile_dir, 0o700)
        except OSError:
            pass
        options = self.build_options(profile_dir, relay_port, chrome_bin)
        browser = Chromium(options)
        pid = None
        try:
            pid = int(browser.process_id)
        except Exception:
            pid = None
        raw_page = browser.latest_tab
        page = Page(raw_page, guard=guard, clock=clock, raw_browser=browser)
        return ChromeSession(browser=browser, page=page, pid=pid, profile_dir=str(profile_dir))

    @staticmethod
    def close(browser, timeout: float = 3.0) -> None:
        if browser is None:
            return
        try:
            browser.quit(timeout=timeout)
        except TypeError:
            try:
                browser.quit()
            except Exception:
                pass
        except Exception:
            pass


@dataclass
class ChromeSession:
    browser: object
    page: "Page"
    pid: int | None
    profile_dir: str

    def close(self, timeout: float = 3.0) -> None:
        ChromeLauncher.close(self.browser, timeout=timeout)


class Page:
    def __init__(self, raw_page, *, guard=None, clock=None, raw_browser=None, mono=time.monotonic,
                 sleep=time.sleep):
        self.raw_page = raw_page
        self.raw_browser = raw_browser
        self.guard = guard
        self.clock = clock
        self._mono = mono
        self._sleep = sleep
        self._last_error: str | None = None
        self._applied_timezone: str | None = None
        self._cf_net_requests: dict[str, str] = {}
        self._cf_net_watching = False
        self._dialog_watching = False
        self.last_dialog: dict | None = None
        self.dialog_history: list[dict] = []

    def install_dialog_handler(self, log_fn=None) -> bool:
        """通过 CDP Page.javascriptDialogOpening 自动关闭原生 alert/dialog 防止阻塞 JS，并记录弹窗内容。"""
        if self._dialog_watching or self.raw_page is None:
            return False
        driver = getattr(self.raw_page, "_driver", None)
        run_cdp = getattr(self.raw_page, "run_cdp", None)
        if driver is None or not callable(getattr(driver, "set_callback", None)) or not callable(run_cdp):
            return False
        try:
            run_cdp("Page.enable")
        except Exception:
            return False

        def _on_dialog(**kwargs):
            dtype = str(kwargs.get("type") or "alert").strip()
            msg = " ".join(str(kwargs.get("message") or "").split()).strip()
            url = str(kwargs.get("url") or "").strip()
            record = {"type": dtype, "message": msg, "url": url}
            self.last_dialog = record
            self.dialog_history.append(record)
            if len(self.dialog_history) > 20:
                del self.dialog_history[:-20]
            accept = dtype in {"alert", "beforeunload"}
            try:
                run_cdp("Page.handleJavaScriptDialog", accept=accept)
            except Exception:
                pass
            try:
                if hasattr(self.raw_page, "_has_alert"):
                    self.raw_page._has_alert = False
                alert_obj = getattr(self.raw_page, "_alert", None)
                if alert_obj is not None and hasattr(alert_obj, "activated"):
                    alert_obj.activated = False
            except Exception:
                pass
            if callable(log_fn):
                display_msg = msg if len(msg) <= 120 else (msg[:117] + "...")
                action_word = "已自动确认关闭" if accept else "已自动取消关闭"
                try:
                    log_fn("WARNING", f"检测到浏览器原生弹窗（{dtype}）：{display_msg or '无文案'}，{action_word}以防阻塞")
                except Exception:
                    pass

        try:
            try:
                driver.set_callback("Page.javascriptDialogOpening", _on_dialog, immediate=True)
            except TypeError:
                driver.set_callback("Page.javascriptDialogOpening", _on_dialog)
            self._dialog_watching = True
            return True
        except Exception:
            return False

    def apply_timezone(self, country: str | None) -> str | None:
        """页面加载前通过 CDP Emulation.setTimezoneOverride 对齐出口地区时区（零 JS 注入）。"""
        tz = timezone_for_country(country)
        if not tz or self.raw_page is None:
            return None
        run_cdp = getattr(self.raw_page, "run_cdp", None)
        if not callable(run_cdp):
            return None
        try:
            run_cdp("Emulation.setTimezoneOverride", timezoneId=tz)
            self._applied_timezone = tz
            return tz
        except Exception:
            return None

    def env_fingerprint(self) -> dict:
        """通过 CDP Browser.getVersion 读取浏览器版本与 UA（零 JS 注入）。"""
        info = {"product": "", "user_agent": "", "timezone": self._applied_timezone or ""}
        if self.raw_page is None:
            return info
        run_cdp = getattr(self.raw_page, "run_cdp", None)
        if callable(run_cdp):
            try:
                ver = run_cdp("Browser.getVersion") or {}
                if isinstance(ver, dict):
                    info["product"] = str(ver.get("product") or "")
                    info["user_agent"] = str(ver.get("userAgent") or "")
            except Exception:
                pass
        return info

    def start_cf_network_watch(self, log_fn=None) -> bool:
        """通过 CDP Network 事件只读监听 challenges.cloudflare.com 加载失败（零 JS 注入）。"""
        if self._cf_net_watching or self.raw_page is None or log_fn is None:
            return False
        driver = getattr(self.raw_page, "_driver", None)
        run_cdp = getattr(self.raw_page, "run_cdp", None)
        if driver is None or not callable(getattr(driver, "set_callback", None)) or not callable(run_cdp):
            return False
        try:
            run_cdp("Network.enable")
        except Exception:
            return False
        self._cf_net_requests.clear()

        def _on_req(**kwargs):
            rid = str(kwargs.get("requestId") or "")
            url = str((kwargs.get("request") or {}).get("url") or "")
            if rid and ("challenges.cloudflare.com" in url or "usvisascheduling.com" in url):
                self._cf_net_requests[rid] = url

        def _on_failed(**kwargs):
            rid = str(kwargs.get("requestId") or "")
            url = self._cf_net_requests.pop(rid, "")
            if not url:
                return
            err = str(kwargs.get("errorText") or "unknown")
            canceled = bool(kwargs.get("canceled"))
            if canceled:
                return
            short = url if len(url) <= 80 else (url[:70] + "…" + url[-6:])
            try:
                log_fn("WARNING", f"CF/站点网络请求失败：{err}（{short}）")
            except Exception:
                pass

        try:
            driver.set_callback("Network.requestWillBeSent", _on_req)
            driver.set_callback("Network.loadingFailed", _on_failed)
            self._cf_net_watching = True
            return True
        except Exception:
            return False

    def stop_cf_network_watch(self) -> None:
        if not self._cf_net_watching or self.raw_page is None:
            return
        self._cf_net_watching = False
        self._cf_net_requests.clear()
        driver = getattr(self.raw_page, "_driver", None)
        if driver is not None and callable(getattr(driver, "set_callback", None)):
            try:
                driver.set_callback("Network.requestWillBeSent", None)
                driver.set_callback("Network.loadingFailed", None)
            except Exception:
                pass

    # ---- 基础 JS 接口 ----
    def run_js_raw(self, script: str, *args, timeout: float = 5.0):
        self._last_error = None
        try:
            return self.raw_page.run_js(script, *args, timeout=timeout)
        except Exception as exc:
            self._last_error = type(exc).__name__
            return None

    def _run_js_checked(self, action: str, script: str, *args, timeout: float = 5.0):
        self._last_error = None
        try:
            return self.raw_page.run_js(script, *args, timeout=timeout), True
        except Exception as exc:
            self._last_error = type(exc).__name__
            return None, False

    def login_action(self, action: str, data: dict | None = None) -> dict | None:
        script = _read_js("login.js")
        result, ok = self._run_js_checked(f"login:{action}", script, action, data or {}, timeout=5.0)
        if not ok or not isinstance(result, dict):
            return None
        return result

    def inspect_calendar(self, action: str, rule, pick: dict | None = None,
                         timeout: float = 5.0) -> dict | None:
        script = _read_js("calendar.js")
        payload = rule.calendar_payload() if rule is not None else {}
        if action == "appointment_status" and rule is not None:
            payload = dict(payload)
            payload["portal_templates"] = dict(getattr(rule, "portal_templates", {}) or {})
        result, ok = self._run_js_checked(f"calendar:{action}", script, action, payload,
                                          pick or {}, timeout=timeout)
        if not ok or not isinstance(result, dict):
            return None
        return result

    def _check_guard(self) -> None:
        if self.guard is not None:
            self.guard.require_safe(self._mono())

    def real_click(self, selector: str, timeout: float = 5.0) -> bool:
        self._check_guard()
        deadline = self._mono() + min(5.0, max(0.2, timeout))
        rect_script = r"""return (() => {
const el = document.querySelector(arguments[0]);
if (!el) return null;
const visible = el.getClientRects().length && !el.closest('[hidden],[inert],[aria-hidden=true]') &&
    getComputedStyle(el).visibility === 'visible' && getComputedStyle(el).opacity !== '0' &&
    getComputedStyle(el).pointerEvents !== 'none' && !el.matches(':disabled,[readonly],[aria-disabled=true]');
if (!visible) return null;
el.scrollIntoView({block:'center', inline:'center'});
const r = el.getBoundingClientRect();
if (!r.width || !r.height) return null;
return {x: r.left + r.width / 2, y: r.top + r.height / 2};
})()"""
        info = self.run_js_raw(rect_script, selector, timeout=2.0)
        if not isinstance(info, dict) or "x" not in info or "y" not in info:
            return False
        x, y = float(info["x"]), float(info["y"])
        try:
            self.raw_page.run_cdp("Input.dispatchMouseEvent", type="mouseMoved", x=x, y=y)
            if self._mono() > deadline:
                return False
            self.raw_page.run_cdp("Input.dispatchMouseEvent", type="mousePressed", x=x, y=y,
                                  button="left", buttons=1, clickCount=1)
            self.raw_page.run_cdp("Input.dispatchMouseEvent", type="mouseReleased", x=x, y=y,
                                  button="left", buttons=0, clickCount=1)
            return True
        except Exception as exc:
            self._last_error = type(exc).__name__
            return False

    # ---- 文档身份 ----
    def url(self) -> str:
        try:
            return str(self.raw_page.url or "")
        except Exception:
            return ""

    def title(self) -> str:
        try:
            return str(self.raw_page.title or "")
        except Exception:
            return ""

    def page_text(self) -> str:
        value = self.run_js_raw("return document.body ? document.body.innerText : ''", timeout=3.0)
        return value if isinstance(value, str) else ""

    def screenshot(self, full: bool = False) -> bytes:
        try:
            data = self.raw_page.get_screenshot(as_bytes="png", full_page=full)
            if isinstance(data, (bytes, bytearray)):
                return bytes(data)
        except Exception as exc:
            self._last_error = type(exc).__name__
        return b""

    def bring_to_front(self) -> None:
        try:
            self.raw_page.run_cdp("Page.bringToFront")
        except Exception:
            pass

    def doc_identity(self) -> dict | None:
        script = r"""return (() => ({nonce: window.__usvisaV3DocNonce || null,
                          time_origin: performance.timeOrigin,
                          url: location.href}))()"""
        value = self.run_js_raw(script, timeout=2.0)
        if isinstance(value, dict):
            return {"nonce": value.get("nonce"), "time_origin": value.get("time_origin"),
                    "url": value.get("url")}
        return None

    def _mark_document(self) -> dict:
        nonce = uuid.uuid4().hex
        script = r"""return (() => {
window.__usvisaV3DocNonce = arguments[0];
return {nonce: window.__usvisaV3DocNonce, time_origin: performance.timeOrigin, url: location.href};
})()"""
        value = self.run_js_raw(script, nonce, timeout=2.0)
        if isinstance(value, dict):
            return {"nonce": value.get("nonce"), "time_origin": value.get("time_origin"),
                    "url": value.get("url")}
        return {"nonce": None, "time_origin": None, "url": self.url()}

    @staticmethod
    def _identity_changed(old: dict, new: dict | None) -> bool:
        if new is None:
            return False
        old_nonce = old.get("nonce")
        if old_nonce:
            if new.get("nonce") != old_nonce:
                return True
            ot, nt = old.get("time_origin"), new.get("time_origin")
            if ot is not None and nt is not None and abs(float(nt) - float(ot)) > 0.5:
                return True
            return False
        ot, nt = old.get("time_origin"), new.get("time_origin")
        if nt is not None and (ot is None or abs(float(nt) - float(ot)) > 0.5):
            return True
        if new.get("url") and old.get("url") and new.get("url") != old.get("url"):
            return True
        return False

    def _new_document(self, old: dict) -> tuple[bool, dict | None]:
        cur = self.doc_identity()
        if cur is not None:
            return self._identity_changed(old, cur), cur
        # JS 不可用（ContextLost 等）：仅当顶层 URL 变为非空且不同于旧 URL 才视为已提交
        url = self.url()
        if old.get("url") and url and url != old.get("url"):
            return True, None
        return False, None

    # ---- 导航 ----
    def get(self, url: str, expect: str, rule=None, deadline: float = 20.0) -> NavResult:
        self._check_guard()
        assert_nav_allowed(url)
        old = self._mark_document()
        t0 = self._mono()
        end = t0 + float(deadline)
        try:
            remaining = max(0.5, end - self._mono())
            self.raw_page.get(url, retry=0, timeout=min(deadline, remaining))
        except Exception as exc:
            self._last_error = type(exc).__name__
        new_seen = False
        while True:
            cur = self.doc_identity()
            submitted = self._identity_changed(old, cur)
            if submitted:
                new_seen = True
            if submitted:
                before = cur
                result = gates.observe_page(self)
                after = self.doc_identity()
                changed_again = (before is not None and after is not None
                                 and self._identity_changed(before, after))
                if not changed_again:
                    if result.state in {"network_error", "blocked", "site_error"}:
                        raise PageNetworkError(result.state, result.detail)
                    doc_time = None
                    if after is not None:
                        try:
                            doc_time = float(after.get("time_origin"))
                        except (TypeError, ValueError):
                            doc_time = None
                    if result.state == "challenge":
                        return NavResult("challenge", "challenge", None, result.detail, True, doc_time)
                    if result.state == "ready":
                        if expect == "signin":
                            if result.page_kind in {"sign_in", "signed_in"}:
                                return NavResult("ready", result.page_kind, None, result.detail, True, doc_time)
                            if result.page_kind in {
                                "login_landing", "home", "schedule", "payment_options",
                                "application_home", "applicant", "visa_options",
                            } or result.page_kind is not None:
                                return NavResult("ready_other", result.page_kind, None, result.detail, True, doc_time)
                        elif expect == "calendar":
                            pass
                        else:
                            return NavResult("ready", result.page_kind, None, result.detail, True, doc_time)
                    if expect == "calendar" and result.state == "ready":
                        sample = self.inspect_calendar("inspect", rule, timeout=min(5.0, max(0.5, end - self._mono())))
                        kind = sample.get("kind") if isinstance(sample, dict) else None
                        if kind in CALENDAR_TERMINAL_KINDS:
                            return NavResult(kind, kind, sample, "", True, doc_time)
                        if isinstance(kind, str) and kind.startswith("site_"):
                            return NavResult(kind, kind, sample, "", True, doc_time)
            if self._mono() >= end:
                if not new_seen:
                    raise PageNetworkError("timeout", "new_document_not_observed")
                raise PageNetworkError("timeout", "page_not_ready")
            self._sleep(0.25)

    # ---- 动作与等待 ----
    def begin_action(self, action: str, rule, pick: dict | None = None,
                     reloading: bool = False, timeout: float = 5.0) -> ActionHandle:
        self._check_guard()
        old = self._mark_document()
        try:
            result = self.inspect_calendar(action, rule, pick, timeout=timeout)
        except PageActionError:
            raise
        if result is None and self._last_error:
            raise PageActionError(action, self._last_error)
        return ActionHandle(action=action, old_identity=old, result=result, reloading=reloading)

    def _nav_from_sample(self, kind: str, sample: dict | None, new_document: bool,
                         doc_time=None, detail: str = "") -> NavResult:
        return NavResult(kind=kind, page_kind=kind, sample=sample, detail=detail,
                         new_document=new_document, doc_time_origin=doc_time)

    def wait_after_action(self, handle: ActionHandle, rule, deadline: float = 20.0) -> NavResult:
        end = self._mono() + float(deadline)
        action = handle.action
        if action == "select_post" and handle.reloading:
            while True:
                submitted, cur = self._new_document(handle.old_identity)
                if submitted:
                    sample = self.inspect_calendar("inspect", rule, timeout=min(5.0, max(0.5, end - self._mono())))
                    kind = sample.get("kind") if isinstance(sample, dict) else None
                    doc_time = None
                    if isinstance(cur, dict):
                        try:
                            doc_time = float(cur.get("time_origin"))
                        except (TypeError, ValueError):
                            doc_time = None
                    if kind in {"wrong_group", "post_missing", "route_unverified", "route_mismatch",
                                "challenge", "blocked", "payment_gate", "access"}:
                        return self._nav_from_sample(kind, sample, True, doc_time)
                    if kind in {"calendar", "empty"}:
                        if rule is not None:
                            post = sample.get("post") if isinstance(sample, dict) else None
                            if post and post != rule.post:
                                return self._nav_from_sample("post_mismatch", sample, True, doc_time)
                        return self._nav_from_sample(kind, sample, True, doc_time)
                if self._mono() >= end:
                    raise PageNetworkError("post_switch_timeout", "post_switch_timeout")
                self._sleep(0.25)
        if action == "open_confirmation" and not handle.reloading:
            while True:
                sample = self.inspect_calendar("inspect", rule, timeout=min(5.0, max(0.5, end - self._mono())))
                kind = sample.get("kind") if isinstance(sample, dict) else None
                if kind in CONFIRMATION_TERMINAL_KINDS:
                    return self._nav_from_sample(kind, sample, False)
                if isinstance(kind, str) and kind.startswith("site_"):
                    return self._nav_from_sample(kind, sample, False)
                if self._mono() >= end:
                    return NavResult("indeterminate", None, sample, "confirmation_open_timeout", False, None)
                self._sleep(0.5)
        # 局部重绘/只读等待：连续两次结构摘要一致即认为稳定
        last_digest = None
        last_sample = None
        last_kind = "loading"
        local_end = min(end, self._mono() + 5.0) if not handle.reloading else end
        while True:
            sample = self.inspect_calendar("inspect", rule, timeout=min(5.0, max(0.5, local_end - self._mono())))
            kind = sample.get("kind") if isinstance(sample, dict) else "loading"
            if kind is None:
                kind = "loading"
            digest = json.dumps(sample, sort_keys=True, ensure_ascii=False) if isinstance(sample, dict) else repr(sample)
            if kind != "loading" and last_sample is not None and digest == last_digest:
                return self._nav_from_sample(kind, sample, False)
            last_digest, last_sample, last_kind = digest, sample, kind
            if self._mono() >= local_end:
                return NavResult(last_kind, last_kind, last_sample, "action_wait_timeout", False)
            self._sleep(0.25)
