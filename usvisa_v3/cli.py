"""命令行入口：多实例启动器 / 单实例 / worker / 只读状态台。"""
from __future__ import annotations

import sys
from pathlib import Path

from .paths import DEFAULT_ACTIVE_DIR, REPO_ROOT


def _usage() -> str:
    return (
        "用法:\n"
        "  python -m usvisa_v3 --instances <instances.json> [--active-dir <dir>]\n"
        "  python -m usvisa_v3 --config <config.json> --secrets <secrets.env> [--workdir <dir>] [--proxy-pool <proxies.json>] [--active-dir <dir>]\n"
        "  python -m usvisa_v3 --worker --instances <instances.json> --instance <id> [--active-dir <dir>]\n"
        "  python -m usvisa_v3 status --instances <instances.json> [--watch] [--port <port>] [--active-dir <dir>]\n"
        "  python -m usvisa_v3 status --workdir <dir> [--watch] [--port <port>] [--active-dir <dir>]"
    )


def _parse(argv: list[str]):
    if not argv:
        return None, "缺少参数"
    if argv[0] == "status":
        return _parse_status(argv[1:])
    opts: dict[str, str | bool] = {}
    bools = {"worker"}
    values = {"instances", "config", "secrets", "workdir", "active-dir", "instance", "proxy-pool"}
    i = 0
    while i < len(argv):
        token = argv[i]
        if token in {"-h", "--help"}:
            return None, "help"
        if not token.startswith("--"):
            return None, f"未知参数: {token}"
        key = token[2:]
        if key in bools:
            if key in opts:
                return None, f"重复参数 --{key}"
            opts[key] = True
            i += 1
            continue
        if key not in values:
            return None, f"未知参数 --{key}"
        if i + 1 >= len(argv):
            return None, f"--{key} 缺少取值"
        if key in opts:
            return None, f"重复参数 --{key}"
        opts[key] = argv[i + 1]
        i += 2
    return opts, None


def _parse_status(argv: list[str]):
    opts: dict[str, str | bool] = {}
    values = {"instances", "workdir", "port", "active-dir"}
    i = 0
    while i < len(argv):
        token = argv[i]
        if token in {"-h", "--help"}:
            return None, "help"
        if token == "--watch":
            if "watch" in opts:
                return None, "重复参数 --watch"
            opts["watch"] = True
            i += 1
            continue
        if not token.startswith("--"):
            return None, f"未知参数: {token}"
        key = token[2:]
        if key not in values:
            return None, f"未知参数 --{key}"
        if i + 1 >= len(argv):
            return None, f"--{key} 缺少取值"
        if key in opts:
            return None, f"重复参数 --{key}"
        opts[key] = argv[i + 1]
        i += 2
    return ("status", opts), None


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    parsed, error = _parse(argv)
    if error == "help":
        print(_usage())
        return 0
    if error or parsed is None:
        print(f"参数错误: {error}\n{_usage()}", file=sys.stderr)
        return 1
    if isinstance(parsed, tuple) and parsed[0] == "status":
        opts = parsed[1]
        has_instances = "instances" in opts
        has_workdir = "workdir" in opts
        if has_instances == has_workdir:
            print("参数错误: status 需且仅需 --instances 或 --workdir 之一", file=sys.stderr)
            return 1
        port = None
        if "port" in opts:
            try:
                port = int(str(opts["port"]))
            except ValueError:
                print("参数错误: --port 必须为整数", file=sys.stderr)
                return 1
            if port < 0 or port > 65535:
                print("参数错误: --port 超出 0..65535", file=sys.stderr)
                return 1
        try:
            from . import status_board
            return status_board.run_status(
                instances=opts.get("instances") if has_instances else None,
                workdir=opts.get("workdir") if has_workdir else None,
                watch=bool(opts.get("watch")), port=port,
                active_dir=opts.get("active-dir"),
            )
        except Exception as exc:
            print(f"状态台错误: {type(exc).__name__}", file=sys.stderr)
            return 1

    opts = parsed
    active_dir = str(opts.get("active-dir") or DEFAULT_ACTIVE_DIR)
    if opts.get("worker"):
        if "instances" not in opts or "instance" not in opts:
            print("参数错误: --worker 需要 --instances 与 --instance\n" + _usage(), file=sys.stderr)
            return 1
        if "config" in opts or "secrets" in opts or "workdir" in opts:
            print("参数错误: --worker 不能与单实例参数混用", file=sys.stderr)
            return 1
        try:
            from .main_loop import run_worker
            return run_worker(str(opts["instances"]), str(opts["instance"]), active_dir)
        except Exception as exc:
            print(f"[{opts.get('instance')}] worker 启动失败: {type(exc).__name__}", file=sys.stderr)
            return 1
    if "instance" in opts:
        print("参数错误: --instance 仅用于 --worker", file=sys.stderr)
        return 1
    if "proxy-pool" in opts:
        print("参数错误: --proxy-pool 仅用于单实例模式", file=sys.stderr)
        return 1
    if "instances" in opts:
        if "config" in opts or "secrets" in opts or "workdir" in opts:
            print("参数错误: --instances 不能与 --config/--secrets/--workdir 混用", file=sys.stderr)
            return 1
        try:
            from .launcher import run_launcher
            return run_launcher(str(opts["instances"]), active_dir)
        except Exception as exc:
            print(f"启动器错误: {type(exc).__name__}: {exc}", file=sys.stderr)
            return 1
    if "config" in opts and "secrets" in opts:
        workdir = str(opts.get("workdir") or REPO_ROOT)
        try:
            from .main_loop import run_single
            return run_single(str(opts["config"]), str(opts["secrets"]), workdir, active_dir,
                              proxy_pool_path=opts.get("proxy-pool"))
        except Exception as exc:
            print(f"单实例启动失败: {type(exc).__name__}", file=sys.stderr)
            return 1
    print("参数错误: 请选择运行模式\n" + _usage(), file=sys.stderr)
    return 1
