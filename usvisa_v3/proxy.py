"""代理配置解析与 IPRoyal 内存拼接。"""
from __future__ import annotations

import re
import secrets
from dataclasses import dataclass, field

from .paths import validate_private_mode

DEFAULT_SERVER = "geo.iproyal.com:12321"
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

    @property
    def password(self) -> str:
        return self._password

    def __repr__(self) -> str:
        return f"ProxyConfig(server={self.server!r}, user={self.user!r}, mode={self.pass_mode!r}, session={self.session!r})"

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


def build_proxy(raw_proxy: dict, env: dict[str, str], redactor=None) -> ProxyConfig:
    if not isinstance(raw_proxy, dict):
        raise ProxyError("proxy 配置必须为对象")
    server = (env.get("PROXY_SERVER") or DEFAULT_SERVER).strip()
    host, port = parse_host_port(server)
    pass_mode = str(raw_proxy.get("pass_mode") or env.get("PROXY_PASS_MODE") or "base").strip().lower()
    if pass_mode not in {"base", "assembled"}:
        raise ProxyError("proxy.pass_mode 仅支持 base 或 assembled")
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
    country = raw_proxy.get("country") or "us"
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
    user = ""
    base_pass = env.get("IPROYAL_PASS", "")
    assembled_pass = env.get("PROXY_PASS", "")
    if pass_mode == "base":
        user = (env.get("PROXY_USER") or env.get("IPROYAL_USER") or "").strip()
        if not user or not base_pass:
            raise ProxyError("base 模式需要 PROXY_USER(或 IPROYAL_USER) 与 IPROYAL_PASS")
        password = f"{base_pass}_session-{sid}_country-{country}_lifetime-{lifetime}m"
    else:
        user = (env.get("PROXY_USER") or "").strip()
        if not user or not assembled_pass:
            raise ProxyError("assembled 模式需要 PROXY_USER 与 PROXY_PASS")
        password = assembled_pass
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
        redactor.add(base_pass)
        redactor.add(assembled_pass)
        redactor.add(password)
    return ProxyConfig(
        server=server, host=host, port=port, user=user, pass_mode=pass_mode,
        session=session, fixed_session=fixed, country=country,
        lifetime_minutes=lifetime, max_session_minutes=max_session,
        expected_ip=expected, via_socks=via, sid=sid, _password=password,
        dynamic_gateway=is_dynamic_gateway(server, user),
    )
