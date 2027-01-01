"""代理配置解析与 IPRoyal 内存拼接。"""
from __future__ import annotations

import json
import re
import secrets
from dataclasses import dataclass, field
from pathlib import Path

from .paths import validate_private_mode

DEFAULT_SERVER = "geo.iproyal.com:12321"
DECODO_DEFAULT_SERVER = "gate.decodo.com:7000"
PROVIDERS = ("iproyal", "kdl", "decodo")
SESSION_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
DYNAMIC_HOST = "kdlfps.com"
PERIOD_RE = re.compile(r"-period-\d+", re.IGNORECASE)


class ProxyError(ValueError):
    pass


def load_env(path) -> dict[str, str]:
    validate_private_mode(path, "secrets.env")
    values: dict[str, str] = {}
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        raise ProxyError("凭据文件不可读") from exc
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            raise ProxyError("凭据文件格式错误")
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        values[key] = value
    return values


def parse_host_port(value: str) -> tuple[str, int]:
    if not isinstance(value, str) or not value.strip():
        raise ProxyError("代理地址不能为空")
    host, sep, port_text = value.strip().rpartition(":")
    if not sep or not host or not port_text.isdigit():
        raise ProxyError("代理地址需为 host:port")
    port = int(port_text)
    if not (1 <= port <= 65535):
        raise ProxyError("代理端口超出范围")
    if "://" in host or any(ch.isspace() for ch in host):
        raise ProxyError("代理地址格式不正确")
    return host, port


def is_dynamic_gateway(server: str, user: str) -> bool:
    host, _ = parse_host_port(server)
    return host.lower().endswith(DYNAMIC_HOST) or bool(PERIOD_RE.search(user or ""))


@dataclass(repr=False)
class ProxyConfig:
    provider: str = "iproyal"
    server: str = DEFAULT_SERVER
    host: str = "geo.iproyal.com"
    port: int = 12321
    user: str = ""
    pass_mode: str = "base"
    session: str = "per_run"
    fixed_session: str | None = None
    country: str = "us"
    lifetime_minutes: int = 180
    max_session_minutes: int = 150
    expected_ip: str | None = None
    via_socks: tuple[str, int] | None = None
    sid: str = ""
    _password: str = field(default="", repr=False)
    dynamic_gateway: bool = False
    pool_id: str = ""
    endpoint_index: int | None = None

    @property
    def password(self) -> str:
        return self._password

    def __repr__(self) -> str:
        return (f"ProxyConfig(provider={self.provider!r}, server={self.server!r}, user={self.user!r}, "
                f"mode={self.pass_mode!r}, session={self.session!r}, pool={self.pool_id!r}"
                f"#{self.endpoint_index})" if self.pool_id else "")

    __str__ = __repr__

    def session_fingerprint(self) -> str:
        from .probes import session_fingerprint
        return session_fingerprint(self.server, self.user, self.sid)

    def session_seconds(self) -> int:
        return self.lifetime_minutes * 60

    def hard_cap_seconds(self) -> int:
        return (self.lifetime_minutes - 5) * 60

    def max_session_seconds(self) -> int:
        return self.max_session_minutes * 60


def new_session_id() -> str:
    return "v3" + secrets.token_hex(5)


POOL_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")


def load_proxy_pool(path) -> dict[str, dict]:
    """读取代理池文件（0600）。每个条目是一个平台，含一组可用出口 endpoints：
    {"version":1, "proxies":[{id,label,provider,country,note,endpoints:[{server,user,pass,pass_mode}]}]}
    返回 {id: entry}；凭据集中管理，调用方不得把 user/pass 输出到页面或日志；
    具体用哪个出口由程序在每次 run 启动时选择，管理台只选平台。"""
    pool_path = Path(path)
    try:
        validate_private_mode(pool_path, "proxies.json")
        raw = json.loads(pool_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ProxyError(f"代理池文件不可读、权限不合规或 JSON 非法: {pool_path}") from exc
    if not isinstance(raw, dict) or type(raw.get("version")) is not int or raw.get("version") != 1:
        raise ProxyError("代理池文件 version 必须为 1")
    items = raw.get("proxies")
    if not isinstance(items, list) or not items:
        raise ProxyError("代理池 proxies 必须为非空列表")
    pool: dict[str, dict] = {}
    for index, item in enumerate(items):
        if not isinstance(item, dict):
            raise ProxyError(f"代理池 proxies[{index}] 必须为对象")
        ident = item.get("id")
        if not isinstance(ident, str) or not POOL_ID_RE.fullmatch(ident):
            raise ProxyError(f"代理池 proxies[{index}].id 需匹配 ^[A-Za-z0-9][A-Za-z0-9_-]*$")
        if ident in pool:
            raise ProxyError(f"代理池条目 ID 重复: {ident}")
        entry = dict(item)
        entry.setdefault("label", ident)
        entry["id"] = ident
        for key in ("provider", "country", "note", "label",
                     "account", "account_pass", "dashboard_url"):
            if key not in entry:
                entry[key] = ""
        if not isinstance(entry["label"], str):
            raise ProxyError(f"代理池条目 {ident} 的 label 必须为字符串")
        endpoints = entry.get("endpoints")
        if not isinstance(endpoints, list) or not endpoints:
            raise ProxyError(f"代理池条目 {ident} 的 endpoints 必须为非空列表")
        clean_endpoints: list[dict] = []
        for ep_index, ep in enumerate(endpoints):
            if not isinstance(ep, dict):
                raise ProxyError(f"代理池条目 {ident} 的 endpoints[{ep_index}] 必须为对象")
            clean_ep = dict(ep)
            for key in ("server", "user", "pass", "pass_mode"):
                if key not in clean_ep:
                    clean_ep[key] = ""
            clean_endpoints.append(clean_ep)
        entry["endpoints"] = clean_endpoints
        pool[ident] = entry
    return pool


def build_proxy(raw_proxy: dict, env: dict[str, str], redactor=None,
                pool: dict[str, dict] | None = None,
                endpoint_selector=None) -> ProxyConfig:
    if not isinstance(raw_proxy, dict):
        raise ProxyError("proxy 配置必须为对象")
    # 代理池（pool_id 选平台）是凭据的权威来源；具体出口每次 run 启动时从平台
    # endpoints 中选择（默认随机轮换）；未指定 pool_id 时退回 env 字段（旧方式）
    entry: dict | None = None
    endpoint: dict | None = None
    endpoint_index: int | None = None
    pool_id = raw_proxy.get("pool_id")
    if pool_id is not None:
        if not isinstance(pool_id, str) or not pool_id.strip():
            raise ProxyError("proxy.pool_id 不能为空")
        pool_id = pool_id.strip()
        if not pool:
            raise ProxyError(f"配置使用代理池条目 {pool_id} 但代理池未加载")
        entry = pool.get(pool_id)
        if entry is None:
            raise ProxyError(f"代理池缺少条目: {pool_id}")
        endpoints = entry.get("endpoints")
        if not isinstance(endpoints, list) or not endpoints:
            raise ProxyError(f"代理池条目 {pool_id} 的 endpoints 必须为非空列表")
        endpoint_index = endpoint_selector(len(endpoints)) if endpoint_selector is not None \
            else secrets.randbelow(len(endpoints))
        if isinstance(endpoint_index, bool) or not isinstance(endpoint_index, int) \
                or not (0 <= endpoint_index < len(endpoints)):
            raise ProxyError("endpoint 选择器返回了非法下标")
        endpoint = endpoints[endpoint_index]
        if not isinstance(endpoint, dict):
            raise ProxyError(f"代理池条目 {pool_id} 的 endpoints[{endpoint_index}] 必须为对象")
    if entry is not None:
        provider = str(entry.get("provider") or "").strip().lower()
        if provider not in PROVIDERS:
            raise ProxyError(f"代理池条目 {pool_id} 的 provider 仅支持 {'/'.join(PROVIDERS)}")
        pass_mode = str(endpoint.get("pass_mode") or "base").strip().lower()
        if pass_mode not in {"base", "assembled"}:
            raise ProxyError(f"代理池条目 {pool_id} 出口 #{endpoint_index} 的 pass_mode 仅支持 base 或 assembled")
        server = str(endpoint.get("server") or "").strip()
        if provider == "iproyal":
            server = server or DEFAULT_SERVER
        elif provider == "decodo":
            server = server or DECODO_DEFAULT_SERVER
        elif not server:
            raise ProxyError(f"代理池条目 {pool_id}（快代理 KDL）的出口需要 server 网关 host:port")
    else:
        provider = str(raw_proxy.get("provider") or env.get("PROXY_PROVIDER") or "iproyal").strip().lower()
        if provider not in PROVIDERS:
            raise ProxyError(f"proxy.provider 仅支持 {'/'.join(PROVIDERS)}")
        if provider == "iproyal":
            server = (env.get("IPROYAL_SERVER") or env.get("PROXY_SERVER") or DEFAULT_SERVER).strip()
        elif provider == "decodo":
            server = (env.get("DECODO_SERVER") or env.get("PROXY_SERVER") or DECODO_DEFAULT_SERVER).strip()
        else:
            # 快代理 FPS 动态网关无固定默认端口，必须显式给出 host:port
            server = (env.get("KDL_SERVER") or env.get("PROXY_SERVER") or "").strip()
            if not server:
                raise ProxyError("快代理 KDL 需要 KDL_SERVER（或 PROXY_SERVER）")
        pass_mode = str(raw_proxy.get("pass_mode") or env.get("PROXY_PASS_MODE") or "base").strip().lower()
        if pass_mode not in {"base", "assembled"}:
            raise ProxyError("proxy.pass_mode 仅支持 base 或 assembled")
    host, port = parse_host_port(server)
    session = raw_proxy.get("session") or "per_run"
    if session not in {"per_run", "fixed"}:
        raise ProxyError("proxy.session 仅支持 per_run 或 fixed")
    fixed = raw_proxy.get("fixed_session")
    if session == "fixed":
        if not isinstance(fixed, str) or not SESSION_RE.fullmatch(fixed):
            raise ProxyError("fixed_session 需匹配 ^[A-Za-z0-9_-]{1,64}$")
        sid = fixed
    else:
        sid = new_session_id()
    country = str((entry.get("country") or "").strip() if entry is not None else "") \
        or raw_proxy.get("country") or "us"
    if not isinstance(country, str) or not re.fullmatch(r"[a-z]{2}", country):
        raise ProxyError("country 需为两位小写字母")
    if "lifetime" in raw_proxy:
        raise ProxyError("旧字段 lifetime 不再有效，请使用 lifetime_minutes")
    lifetime = raw_proxy.get("lifetime_minutes", 180)
    if isinstance(lifetime, bool) or not isinstance(lifetime, int) or not (6 <= lifetime <= 180):
        raise ProxyError("lifetime_minutes 需为 6..180 的整数")
    max_session = raw_proxy.get("max_session_minutes")
    if max_session is None:
        max_session = lifetime - 30
        if max_session < 1:
            raise ProxyError("按 lifetime_minutes 推导的 max_session_minutes < 1，请显式指定 max_session_minutes")
    if isinstance(max_session, bool) or not isinstance(max_session, int):
        raise ProxyError("max_session_minutes 需为整数")
    if not (1 <= max_session <= lifetime - 5):
        raise ProxyError("max_session_minutes 需在 1..lifetime_minutes-5 范围内")
    base_pass = ""
    assembled_pass = ""
    pool_user = str(endpoint.get("user") or "").strip() if endpoint is not None else ""
    pool_pass = str(endpoint.get("pass") or "").strip() if endpoint is not None else ""
    if provider == "iproyal":
        if endpoint is not None:
            base_pass = pool_pass
            assembled_pass = pool_pass
        else:
            base_pass = env.get("IPROYAL_PASS", "")
            assembled_pass = env.get("PROXY_PASS", "")
        if pass_mode == "base":
            user = pool_user or (env.get("PROXY_USER") or env.get("IPROYAL_USER") or "").strip()
            if not user or not base_pass:
                raise ProxyError("base 模式需要 PROXY_USER(或 IPROYAL_USER) 与 IPROYAL_PASS")
            password = f"{base_pass}_session-{sid}_country-{country}_lifetime-{lifetime}m"
        else:
            user = pool_user or (env.get("PROXY_USER") or "").strip()
            if not user or not assembled_pass:
                raise ProxyError("assembled 模式需要 PROXY_USER 与 PROXY_PASS")
            password = assembled_pass
    elif provider == "decodo":
        if endpoint is not None:
            base_pass = pool_pass
            assembled_pass = pool_pass
        else:
            base_pass = env.get("DECODO_PASS", "")
            assembled_pass = env.get("DECODO_PASS") or env.get("PROXY_PASS")
        if pass_mode == "base":
            # Decodo 住宅粘性语法与 IPRoyal 同为 _session-xxx_country-xx_lifetime-Nm
            user = pool_user or (env.get("DECODO_USER") or env.get("PROXY_USER") or "").strip()
            if not user or not base_pass:
                raise ProxyError("decodo base 模式需要 DECODO_USER(或 PROXY_USER) 与 DECODO_PASS")
            password = f"{base_pass}_session-{sid}_country-{country}_lifetime-{lifetime}m"
        else:
            user = pool_user or (env.get("DECODO_USER") or env.get("PROXY_USER") or "").strip()
            if not user or not assembled_pass:
                raise ProxyError("decodo assembled 模式需要 DECODO_USER(或 PROXY_USER) 与 DECODO_PASS")
            password = assembled_pass
    else:  # kdl：快代理 FPS 凭据原样透传，粘性由后台/套餐决定
        if endpoint is not None:
            assembled_pass = pool_pass
        else:
            assembled_pass = env.get("KDL_PASS") or env.get("PROXY_PASS")
        user = pool_user or (env.get("KDL_USER") or env.get("PROXY_USER") or "").strip()
        password = (pool_pass if endpoint is not None
                    else (env.get("KDL_PASS") or env.get("PROXY_PASS") or "")).strip()
        if not user or not password:
            raise ProxyError("快代理 KDL 需要 KDL_USER 与 KDL_PASS")
    via = None
    via_raw = (env.get("PROXY_VIA_SOCKS") or "").strip()
    if via_raw:
        via = parse_host_port(via_raw)
    expected = raw_proxy.get("expected_ip")
    if expected is None:
        expected = env.get("PROXY_EXPECTED_IP") or None
    if expected is not None:
        if not isinstance(expected, str) or not expected.strip():
            raise ProxyError("expected_ip 非法")
        expected = expected.strip()
        if is_dynamic_gateway(server, user):
            raise ProxyError("动态网关不支持 expected_ip 固定校验")
    if redactor is not None:
        for secret in (env.get("IPROYAL_PASS", ""), env.get("PROXY_PASS", ""),
                       env.get("KDL_PASS", ""), env.get("DECODO_PASS", ""),
                       pool_pass, base_pass, assembled_pass, password):
            redactor.add(secret)
    return ProxyConfig(
        provider=provider, server=server, host=host, port=port, user=user, pass_mode=pass_mode,
        session=session, fixed_session=fixed, country=country,
        lifetime_minutes=lifetime, max_session_minutes=max_session,
        expected_ip=expected, via_socks=via, sid=sid, _password=password,
        dynamic_gateway=is_dynamic_gateway(server, user),
        pool_id=pool_id or "", endpoint_index=endpoint_index,
    )
