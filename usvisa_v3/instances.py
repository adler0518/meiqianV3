"""总配置 instances.json 解析与跨实例静态预检（不导入浏览器/Relay/主循环）。"""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path

from .config import Config, ConfigError, load_config
from .paths import safe_realpath, validate_private_mode
from .probes import member_fingerprint, session_fingerprint
from .proxy import ProxyError, load_proxy_pool

ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")


class MasterConfigError(ValueError):
    pass


@dataclass(frozen=True)
class InstanceSpec:
    id: str
    enabled: bool
    config: Path
    secrets: Path
    workdir: Path
    config_real: Path
    secrets_real: Path
    workdir_real: Path


@dataclass(frozen=True)
class LoadedInstance:
    spec: InstanceSpec
    config: Config


@dataclass
class PreflightResult:
    master_path: Path
    master_dir: Path
    specs: list[InstanceSpec] = field(default_factory=list)
    enabled: list[LoadedInstance] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.errors


def _resolve(master_dir: Path, value: str) -> Path:
    path = Path(os.path.expanduser(value))
    if not path.is_absolute():
        path = master_dir / path
    return path


def load_master(master_path: str | Path) -> tuple[Path, Path, list[InstanceSpec], list[str], Path | None]:
    master = Path(master_path)
    errors: list[str] = []
    try:
        validate_private_mode(master, "instances.json")
        master_real = safe_realpath(master)
        master_dir = master_real.parent
        raw = json.loads(master_real.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise MasterConfigError(f"instances.json 不可读、权限不合规或 JSON 非法: {master}") from exc
    if (not isinstance(raw, dict) or type(raw.get("version")) is not int
            or raw.get("version") != 1):
        raise MasterConfigError("instances.json version 必须为 1")
    # 顶层可选 proxy_pool 字段：指向代理池文件（相对 master 目录）
    proxy_pool_path: Path | None = None
    pool_raw = raw.get("proxy_pool")
    if pool_raw is not None:
        if not isinstance(pool_raw, str) or not pool_raw.strip():
            errors.append("instances.json 的 proxy_pool 必须为非空字符串路径")
        else:
            proxy_pool_path = _resolve(master_dir, pool_raw.strip())
    items = raw.get("instances")
    if not isinstance(items, list) or not items:
        raise MasterConfigError("instances.json 的 instances 必须为非空列表")
    seen_ids: set[str] = set()
    specs: list[InstanceSpec] = []
    for index, item in enumerate(items):
        if not isinstance(item, dict):
            errors.append(f"instances[{index}] 必须为对象")
            continue
        ident = item.get("id")
        if not isinstance(ident, str) or not ID_RE.fullmatch(ident):
            errors.append(f"instances[{index}].id 格式非法")
            continue
        if ident in seen_ids:
            errors.append(f"实例 ID 重复: {ident}")
            continue
        seen_ids.add(ident)
        enabled = item.get("enabled")
        if not isinstance(enabled, bool):
            errors.append(f"[{ident}] enabled 必须为布尔")
            continue
        config_raw = item.get("config")
        secrets_raw = item.get("secrets")
        workdir_raw = item.get("workdir")
        if enabled:
            if not isinstance(config_raw, str) or not config_raw.strip():
                errors.append(f"[{ident}] config 必须为非空字符串")
                continue
            if not isinstance(secrets_raw, str) or not secrets_raw.strip():
                errors.append(f"[{ident}] secrets 必须为非空字符串")
                continue
            if workdir_raw is None or workdir_raw == "":
                workdir_raw = f"instances/{ident}"
            elif not isinstance(workdir_raw, str) or not workdir_raw.strip():
                errors.append(f"[{ident}] workdir 必须为非空字符串")
                continue
        else:
            # 停用条目可能已过期或不完整：不校验其配置/凭据/工作目录业务字段
            if not isinstance(config_raw, str) or not config_raw.strip():
                config_raw = f".disabled/{ident}/config.json"
            if not isinstance(secrets_raw, str) or not secrets_raw.strip():
                secrets_raw = f".disabled/{ident}/secrets.env"
            if workdir_raw is None or workdir_raw == "":
                workdir_raw = f"instances/{ident}"
            elif not isinstance(workdir_raw, str) or not workdir_raw.strip():
                workdir_raw = f"instances/{ident}"
        config_path = _resolve(master_dir, config_raw.strip())
        secrets_path = _resolve(master_dir, secrets_raw.strip())
        workdir = _resolve(master_dir, workdir_raw.strip())
        specs.append(InstanceSpec(
            id=ident, enabled=enabled, config=config_path, secrets=secrets_path,
            workdir=workdir, config_real=safe_realpath(config_path),
            secrets_real=safe_realpath(secrets_path), workdir_real=safe_realpath(workdir),
        ))
    if specs and not any(spec.enabled for spec in specs):
        errors.append("至少需要 1 个 enabled=true 的实例")
    if not specs and not errors:
        errors.append("没有合法实例条目")
    return master_real, master_dir, specs, errors, proxy_pool_path


def load_master_pool(master_path: str | Path) -> dict[str, dict]:
    """从 instances.json 顶层 proxy_pool 字段加载代理池；未配置时返回空池。"""
    _, _, _, errors, pool_path = load_master(master_path)
    if errors:
        raise MasterConfigError("；".join(errors))
    if pool_path is None:
        return {}
    try:
        return load_proxy_pool(pool_path)
    except ProxyError as exc:
        raise MasterConfigError(str(exc)) from exc


def _is_inside(child: Path, parent: Path) -> bool:
    try:
        child.relative_to(parent)
        return True
    except ValueError:
        return False


def preflight(master_path: str | Path) -> PreflightResult:
    master, master_dir, specs, errors, proxy_pool_path = load_master(master_path)
    result = PreflightResult(master_path=master, master_dir=master_dir, specs=specs, errors=list(errors))
    proxy_pool: dict[str, dict] = {}
    if proxy_pool_path is not None and not errors:
        try:
            proxy_pool = load_proxy_pool(proxy_pool_path)
        except ProxyError as exc:
            result.errors.append(f"代理池加载失败: {exc}")
            proxy_pool = {}
    enabled_specs = [spec for spec in specs if spec.enabled]
    # 静态路径与权限检查（不读业务配置）
    for spec in enabled_specs:
        for path, label in ((spec.config, "config"), (spec.secrets, "secrets")):
            try:
                validate_private_mode(spec.config_real if label == "config" else spec.secrets_real, label)
            except (OSError, ValueError) as exc:
                result.errors.append(f"[{spec.id}] {label} 文件不合规: {path}")
    for i, a in enumerate(enabled_specs):
        for b in enabled_specs[i + 1:]:
            if a.config_real == b.config_real:
                result.errors.append(f"config 文件共用: [{a.id}] 与 [{b.id}]")
            if a.secrets_real == b.secrets_real:
                result.errors.append(f"secrets 文件共用: [{a.id}] 与 [{b.id}]")
            if a.config_real == b.secrets_real or a.secrets_real == b.config_real:
                result.errors.append(f"config/secrets 文件共用: [{a.id}] 与 [{b.id}]")
            if a.workdir_real == b.workdir_real:
                result.errors.append(f"工作目录重复: [{a.id}] 与 [{b.id}]")
    for spec in enabled_specs:
        for other in enabled_specs:
            if other.id == spec.id:
                continue
            for path, label in ((spec.config_real, "config"), (spec.secrets_real, "secrets")):
                if _is_inside(path, other.workdir_real):
                    result.errors.append(f"[{spec.id}] {label} 位于其他实例 [{other.id}] 工作目录内")
    if result.errors:
        # 路径错误仍尝试逐实例加载以一次性列出全部问题？只在路径无致命错误时继续。
        pass

    loaded: list[LoadedInstance] = []
    for spec in enabled_specs:
        if any(err.startswith(f"[{spec.id}]") and "文件不合规" in err for err in result.errors):
            continue
        try:
            cfg = load_config(spec.config_real, spec.secrets_real, spec.workdir_real,
                              instance_id=spec.id, proxy_pool=proxy_pool)
            loaded.append(LoadedInstance(spec=spec, config=cfg))
        except (ConfigError, ValueError, OSError) as exc:
            result.errors.append(f"[{spec.id}] 配置/探针校验失败: {exc}")

    # 跨实例静态指纹冲突
    by_account: dict[str, list[str]] = {}
    by_member: dict[str, list[str]] = {}
    by_fixed_session: dict[str, list[str]] = {}
    by_expected_ip: dict[str, list[str]] = {}
    for item in loaded:
        cfg = item.config
        by_account.setdefault(cfg.account_fp, []).append(item.spec.id)
        for name in cfg.names:
            by_member.setdefault(member_fingerprint(name), []).append(item.spec.id)
        if cfg.proxy.session == "fixed":
            fp = session_fingerprint(cfg.proxy.server, cfg.proxy.user, cfg.proxy.fixed_session or "")
            by_fixed_session.setdefault(fp, []).append(item.spec.id)
        if cfg.proxy.expected_ip:
            by_expected_ip.setdefault(cfg.proxy.expected_ip.strip(), []).append(item.spec.id)
    for fp, ids in sorted(by_account.items()):
        if len(set(ids)) > 1:
            result.errors.append("账号冲突: " + " / ".join(sorted(set(ids))))
    for fp, ids in sorted(by_member.items()):
        if len(set(ids)) > 1:
            result.errors.append("申请成员冲突: " + " / ".join(sorted(set(ids))))
    for fp, ids in sorted(by_fixed_session.items()):
        if len(set(ids)) > 1:
            result.errors.append("固定代理 session 冲突: " + " / ".join(sorted(set(ids))))
    for ip, ids in sorted(by_expected_ip.items()):
        if len(set(ids)) > 1:
            result.errors.append(f"期望出口 IP 冲突: {ip} (" + " / ".join(sorted(set(ids))) + ")")
    result.enabled = loaded
    result.errors = sorted(dict.fromkeys(result.errors))
    return result


def find_instance(master_path: str | Path, instance_id: str) -> InstanceSpec:
    master, master_dir, specs, errors, _pool_path = load_master(master_path)
    for spec in specs:
        if spec.id == instance_id:
            if not spec.enabled:
                raise MasterConfigError(f"实例 [{instance_id}] 未启用")
            return spec
    raise MasterConfigError(f"未找到实例 [{instance_id}]")
