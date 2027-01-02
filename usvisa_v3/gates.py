"""渲染页分类（移植 V2 site_check 并加入 V3 阻断预判与人工语义）。"""
from __future__ import annotations

import re
import time
from dataclasses import dataclass, replace
from urllib.parse import urlsplit

SIGNIN_URL = "https://www.usvisascheduling.com/zh-CN/SignIn"
SITE_HOSTS = {"www.usvisascheduling.com", "usvisascheduling.com"}
LOGIN_HOST = "atlasauth.b2clogin.com"
OBSERVED_HOSTS = SITE_HOSTS | {LOGIN_HOST}
NETWORK_MESSAGES = (
    "err_proxy_connection_failed", "err_tunnel_connection_failed", "err_connection_refused",
    "err_connection_closed", "err_connection_timed_out", "代理服务器出现问题", "未连接到互联网",
)
BLOCK_MESSAGES = (
    "attention required", "sorry, you have been blocked", "访问被拒绝", "错误代码 1020",
    "error 1020", "access denied", "error 1015", "too many requests", "请求过于频繁", "rate limit",
)
BLOCK_RE = re.compile(
    r"error\s*1015|access denied|访问被拒绝|rate limit|请求过于频繁|too many requests|error\s*1020|\b1020\b",
    re.IGNORECASE,
)
CHALLENGE_MESSAGES = (
    "请稍候", "just a moment", "安全验证", "verify you are human", "verifying you are human",
    "checking your browser", "确认您是真人", "验证您是真人",
)
EXPIRED_MESSAGES = (
    "session has expired", "session expired", "session has timed out",
    "会话已过期", "会话已超时", "登录已失效", "登录已过期",
)
PAGE_SNAPSHOT = r"""return (() => {
const url = location.protocol === 'https:' ? location.origin + location.pathname : location.protocol;
if (!['www.usvisascheduling.com', 'usvisascheduling.com', 'atlasauth.b2clogin.com'].includes(location.hostname)) {
    return [url, '', '', false, false, 0, false];
}
const visible = el => Boolean(el && el.getClientRects().length &&
    !el.closest('[hidden],[inert],[aria-hidden=true]') &&
    getComputedStyle(el).visibility === 'visible' && getComputedStyle(el).opacity !== '0');
const usable = el => visible(el) && !el.matches(':disabled,[readonly],[aria-disabled=true]') &&
    getComputedStyle(el).pointerEvents !== 'none';
const password = document.querySelector('input#password[type=password]');
const user = document.querySelector('input#signInName');
const submit = document.querySelector('button#continue,input#continue[type=submit],input#continue[type=button]');
const formReady = document.readyState !== 'loading' && usable(user) && usable(password) &&
    usable(submit) && !visible(document.getElementById('newPassword')) &&
    ![...document.querySelectorAll('[aria-busy=true]')].some(visible) &&
    user.form === password.form && (!submit.form || submit.form === user.form);
const hasSignout = [...document.querySelectorAll('a[href]')].some(
    a => a.origin === location.origin && (
        /\/(?:signout|logout)(?:[/?#]|$)/i.test(a.pathname || '') ||
        (visible(a) && /\/applicant_details\/application_details/i.test(a.pathname || ''))
    )) || [...document.querySelectorAll('a.dropdown-toggle[title]')].some(
    a => visible(a) && Boolean((a.innerText || '').trim()));
return [url, document.title, (document.body?.innerText || '').slice(0, 15000),
        [...document.querySelectorAll('input[type=password]')].some(visible),
        hasSignout,
        performance.getEntriesByType('navigation')[0]?.responseStatus || 0,
        Boolean(document.querySelector('#challenge-running, #cf-challenge-running, #challenge-stage')),
        document.querySelector('main h1, h1')?.innerText || '',
        performance.getEntriesByType('navigation').length, formReady];
})()"""

PAGE_PATHS = (
    ("dependents", ("manage_dependents", "daddcontact")),
    ("applicant", ("applicant_details",)),
    ("visa_options", ("application_details",)),
    ("waiver_questionnaire", ("drop-box-confirmation",)),
    ("additional_options", ("additional_visa_options",)),
    ("profile", ("profile",)),
    ("appointment", ("schedule",)),
)
PAGE_HEADINGS = (
    ("applicant", ("申请人信息", "applicant details")),
    ("visa_options", ("签证选项", "visa options")),
    ("additional_options", ("附加/其他选项", "additional visa options")),
    ("waiver_questionnaire", ("移民面谈", "interview waiver")),
    ("dependents", ("添加同行人", "add dependents")),
    ("delivery", ("文件递送选项", "document delivery")),
    ("payment_options", ("支付签证费", "pay visa fee")),
    ("payment_order", ("付款单", "签证费付款单", "payment slip", "visa fee payment slip")),
    ("appointment", ("申请人安排预约", "schedule appointment")),
    ("profile", ("档案", "profile")),
)


@dataclass(frozen=True)
class Result:
    state: str
    detail: str
    awaiting_page: bool = False
    page_kind: str | None = None
    nav_count: int = 0


def portal_page_kind(path, heading, text):
    if "确认收据" in text or "confirm receipt" in text:
        return "receipt_confirmation"
    normalized_heading = (heading or "").strip().rstrip(":：").casefold()
    for kind, labels in PAGE_HEADINGS:
        if normalized_heading in labels:
            return kind
    path_segments = set((path or "").lower().split("/"))
    for kind, segments in PAGE_PATHS:
        if path_segments.intersection(segments):
            return kind
    if "注意事项和说明" in text or "继续申请" in text or "开始申请" in text:
        return "application_home"
    return None


def _blocked_text(page_text: str) -> bool:
    return bool(BLOCK_RE.search(page_text)) or any(text in page_text for text in BLOCK_MESSAGES)


def classify_page(url, title, body, has_password, has_signout, http_status, challenge_markup=False,
                  heading="", nav_count=0, form_ready=False) -> Result:
    page_text = f"{title or ''}\n{body or ''}".casefold()
    if (url or "").startswith("chrome-error:") or any(text in page_text for text in NETWORK_MESSAGES):
        return Result("network_error", "Chrome 报告网络或代理连接失败")
    parsed = urlsplit(url or "")
    if (url or "").startswith("about:"):
        return Result("loading", "等待预约站页面加载")
    if parsed.scheme != "https" or parsed.hostname not in OBSERVED_HOSTS:
        return Result("unobserved", "当前标签页未显示预约站")
    if _blocked_text(page_text):
        return Result("blocked", "站点显示访问拒绝")
    if challenge_markup or any(text in page_text for text in CHALLENGE_MESSAGES):
        return Result("challenge", "官网正在进行安全验证，需要人工完成")
    if http_status in (401, 403, 429):
        return Result("blocked", f"站点拒绝访问 (HTTP {http_status})", awaiting_page=http_status == 403)
    if http_status >= 400:
        return Result("site_error", f"站点返回 HTTP {http_status}", awaiting_page=http_status == 503)
    if any(text in page_text for text in EXPIRED_MESSAGES):
        return Result("loading", "页面提示会话已过期，等待重新确认")
    login_form = has_password and form_ready and bool((body or "").strip())
    if parsed.hostname == LOGIN_HOST:
        if has_password and ("security question" in page_text or "安全问题" in page_text) \
                and ("send verification code" in page_text or "发送验证码" in page_text):
            return Result("loading", "已加载预约站注册表单", page_kind="sign_up")
        signin = login_form and any(text in page_text for text in (
            "self asserted", "申请美国签证", "用户名称",
            "apply for a u.s. visa", "user details", "captcha text"))
        kind = "sign_in" if signin else None
    else:
        login_page = "signin" in parsed.path.lower()
        signed_in = has_signout and not login_page and (body or "").strip().casefold() not in {
            "", "sign out", "signout", "退出", "注销", "退出登录"}
        signin = signed_in or (login_form and login_page)
        kind = portal_page_kind(parsed.path, heading or title, page_text) if (body or "").strip() else None
        if signin and kind is None:
            kind = "signed_in" if signed_in else "sign_in"
    if signin:
        return Result("ready", "已加载预约站登录表单或已登录页面", page_kind=kind)
    return Result("loading", "尚未确认预约站登录页面", page_kind=kind)


def observe_page(page) -> Result:
    before = None
    try:
        before = page.doc_identity()
    except Exception:
        before = None
    try:
        snapshot = page.run_js_raw(PAGE_SNAPSHOT, timeout=2.0)
    except Exception:
        snapshot = None
    after = None
    try:
        after = page.doc_identity()
    except Exception:
        after = None
    if before is not None and after is not None and _identity_changed(before, after):
        return Result("loading", "页面仍在变化", awaiting_page=True)
    if not isinstance(snapshot, (list, tuple)) or len(snapshot) < 8:
        return Result("loading", "等待预约站页面加载", awaiting_page=True)
    form_ready = bool(snapshot[9]) if len(snapshot) > 9 else False
    nav_count = int(snapshot[8] or 0) if len(snapshot) > 8 else 0
    return replace(
        classify_page(snapshot[0], snapshot[1], snapshot[2], snapshot[3], snapshot[4], snapshot[5],
                      challenge_markup=snapshot[6], heading=snapshot[7], nav_count=nav_count,
                      form_ready=form_ready),
        nav_count=nav_count,
    )


def _identity_changed(old: dict, new: dict) -> bool:
    if old.get("nonce") and new.get("nonce") != old.get("nonce"):
        return True
    ot, nt = old.get("time_origin"), new.get("time_origin")
    if ot is not None and nt is not None and abs(float(nt) - float(ot)) > 0.5:
        return True
    if ot is not None and nt is None:
        return True
    return False


def classify_current(page) -> Result:
    return observe_page(page)


def wait_page(page, predicate, timeout: float = 20.0, *, mono=time.monotonic, sleep=time.sleep) -> Result:
    deadline = mono() + timeout
    last = Result("loading", "尚未收到预约站页面")
    while True:
        observation = observe_page(page)
        if observation is not None:
            if observation.state != "loading" or last.state == "loading":
                last = observation
            if predicate(observation):
                return observation
            if (observation.state in {"ready", "blocked", "network_error", "site_error", "unobserved"}
                    and not observation.awaiting_page and predicate(observation)):
                return observation
        if mono() >= deadline:
            break
        sleep(min(0.25, max(0.0, deadline - mono())))
    if last.state == "loading":
        return Result("timeout", last.detail, page_kind=last.page_kind, nav_count=last.nav_count)
    return last
