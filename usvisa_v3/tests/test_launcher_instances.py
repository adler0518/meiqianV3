"""总配置预检（instances.py）与多实例启动器（launcher.py）离线测试。"""
from __future__ import annotations

import json
import os
import queue
import shutil
import signal
import stat
import tempfile
import threading
import time
import unittest
from pathlib import Path

from usvisa_v3 import launcher as launcher_mod
from usvisa_v3.instances import (
    MasterConfigError, find_instance, load_master, preflight,
)
from usvisa_v3.launcher import aggregate_exit_code, run_launcher
from usvisa_v3.tests.fakes import FakeProc, make_config


def _write_master(root: Path, entries: list, *, version=1) -> Path:
    path = root / "instances.json"
    path.write_text(json.dumps({"version": version, "instances": entries}, ensure_ascii=False),
                    encoding="utf-8")
    os.chmod(path, 0o600)
    return path


def _entry(ident, name=None, *, enabled=True, workdir=None, config=None, secrets=None):
    name = name or ident
    item = {
        "id": ident,
        "enabled": enabled,
        "config": config if config is not None else f"{name}.config.json",
        "secrets": secrets if secrets is not None else f"{name}.secrets.env",
        "workdir": workdir if workdir is not None else f"work/{ident}",
    }
    return item


class _ScriptedStdin:
    def __init__(self):
        self.q: queue.Queue = queue.Queue()
        self.closed = False

    def feed(self, line):
        self.q.put(line)

    def eof(self):
        self.q.put(None)

    def __iter__(self):
        while True:
            item = self.q.get()
            if item is None:
                return
            yield item


class _WrappedStdin:
    def __init__(self, inner, on_close):
        self.inner = inner
        self.on_close = on_close

    def write(self, text):
        return self.inner.write(text)

    def flush(self):
        return self.inner.flush()

    def close(self):
        self.inner.close()
        if self.on_close is not None:
            self.on_close()


class MasterPreflightTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="usvisa-v3-inst-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def _inst(self, name, **kwargs):
        if "members" not in kwargs:
            kwargs["members"] = [{"surname_en": f"LAST{name.upper()}", "given_name_en": "ONE"}]
        return make_config(self.tmp, name=name, **kwargs)

    def test_master_enabled_count_spawns_n(self):
        for name in ("a", "b", "c"):
            self._inst(name)
        master = _write_master(self.tmp, [
            _entry("a", enabled=True), _entry("b", enabled=True), _entry("c", enabled=True),
        ])
        result = preflight(master)
        self.assertTrue(result.ok, result.errors)
        self.assertEqual([x.spec.id for x in result.enabled], ["a", "b", "c"])
        spawned = []

        def factory(cmd, **kwargs):
            spawned.append((list(cmd), kwargs))
            return FakeProc(exit_code=0)

        out = []
        from io import StringIO
        rc = run_launcher(str(master), self.tmp / "active", stdin=StringIO(""),
                          out=StringIO(), popen_factory=factory, install_signal=False)
        self.assertEqual(rc, 0)
        self.assertEqual(len(spawned), 3)
        for index, ident in enumerate(("a", "b", "c")):
            cmd, kwargs = spawned[index]
            self.assertEqual(cmd[1:4], ["-m", "usvisa_v3", "--worker"])
            self.assertIn("--instances", cmd)
            self.assertEqual(cmd[cmd.index("--instances") + 1], str(master.resolve()))
            self.assertEqual(cmd[cmd.index("--instance") + 1], ident)
            self.assertEqual(cmd[cmd.index("--active-dir") + 1], str(self.tmp / "active"))
            self.assertTrue(kwargs["text"])
            self.assertEqual(kwargs["stdin"], -1)

    def test_master_disabled_instance_not_validated_or_spawned(self):
        self._inst("a")
        # 禁用条目的配置/凭据可以是损坏文件、缺失文件或完全省略
        (self.tmp / "bad.config.json").write_text("{not-json", encoding="utf-8")
        os.chmod(self.tmp / "bad.config.json", 0o644)
        (self.tmp / "bad.secrets.env").write_text("garbage", encoding="utf-8")
        os.chmod(self.tmp / "bad.secrets.env", 0o644)
        master = _write_master(self.tmp, [
            _entry("a", enabled=True),
            _entry("b", enabled=False, config="bad.config.json", secrets="bad.secrets.env",
                   workdir="work/b"),
            {"id": "c", "enabled": False},
        ])
        result = preflight(master)
        self.assertTrue(result.ok, result.errors)
        self.assertEqual([x.spec.id for x in result.enabled], ["a"])
        self.assertNotIn("b", [x.spec.id for x in result.enabled])
        self.assertNotIn("c", [x.spec.id for x in result.enabled])
        spawned = []

        def factory(cmd, **kwargs):
            spawned.append(cmd)
            return FakeProc(exit_code=0)

        from io import StringIO
        rc = run_launcher(str(master), self.tmp / "active", stdin=StringIO(""),
                          out=StringIO(), popen_factory=factory, install_signal=False)
        self.assertEqual(rc, 0)
        self.assertEqual(len(spawned), 1)
        self.assertIn("a", spawned[0])

    def test_disabled_entry_invalid_config_ignored(self):
        self._inst("a")
        # 禁用条目账号完全相同也不参与跨实例静态互斥
        self._inst("b", username="user-a@example.test",
                   members=[{"surname_en": "TEST", "given_name_en": "USER"}])
        master = _write_master(self.tmp, [
            _entry("a", enabled=True), _entry("b", enabled=False),
        ])
        result = preflight(master)
        self.assertTrue(result.ok, result.errors)
        self.assertEqual([x.spec.id for x in result.enabled], ["a"])

    def test_master_zero_enabled_fails_no_spawn(self):
        self._inst("a", username="a@example.test")
        master = _write_master(self.tmp, [_entry("a", enabled=False)])
        result = preflight(master)
        self.assertFalse(result.ok)
        self.assertTrue(any("至少需要 1 个 enabled=true" in e for e in result.errors), result.errors)
        calls = []
        from io import StringIO
        rc = run_launcher(str(master), self.tmp / "active", stdin=StringIO(""), out=StringIO(),
                          spawn_fn=lambda *a, **k: calls.append(a), install_signal=False)
        self.assertEqual(rc, 1)
        self.assertEqual(calls, [])

    def test_preflight_any_invalid_fails_all_no_spawn(self):
        self._inst("a")
        # b 配置缺失 → 预检失败，a 也不能启动
        master = _write_master(self.tmp, [_entry("a"), _entry("b")])
        calls = []
        from io import StringIO
        out = StringIO()
        rc = run_launcher(str(master), self.tmp / "active", stdin=StringIO(""), out=out,
                          spawn_fn=lambda *a, **k: calls.append(a), install_signal=False)
        self.assertEqual(rc, 1)
        self.assertEqual(calls, [])
        self.assertIn("预检失败", out.getvalue())
        self.assertFalse((self.tmp / "active").exists())

    def test_preflight_duplicate_id_rejected(self):
        self._inst("a")
        # 停用条目占用 ID 仍参与唯一性校验
        master = _write_master(self.tmp, [_entry("a", enabled=True), _entry("a", enabled=False)])
        result = preflight(master)
        self.assertFalse(result.ok)
        self.assertTrue(any("实例 ID 重复: a" in e for e in result.errors), result.errors)
        # ID 格式非法
        master2 = _write_master(self.tmp, [
            {"id": "Bad ID!", "enabled": False},
            _entry("a", enabled=True),
        ])
        result2 = preflight(master2)
        self.assertFalse(result2.ok)
        self.assertTrue(any("id 格式非法" in e for e in result2.errors), result2.errors)
        # enabled 非布尔
        master3 = _write_master(self.tmp, [
            _entry("a", enabled=True),
            {"id": "b", "enabled": "false"},
        ])
        result3 = preflight(master3)
        self.assertFalse(result3.ok)
        self.assertTrue(any("enabled 必须为布尔" in e for e in result3.errors), result3.errors)

    def test_preflight_duplicate_account_fp_rejected(self):
        self._inst("a", username="same@example.test")
        self._inst("b", username="SAME@example.test")
        master = _write_master(self.tmp, [_entry("a"), _entry("b")])
        result = preflight(master)
        self.assertFalse(result.ok)
        self.assertTrue(any("账号冲突" in e for e in result.errors), result.errors)

    def test_preflight_member_intersection_rejected(self):
        self._inst("a", members=[
            {"surname_en": "ALPHA", "given_name_en": "ONE"},
            {"surname_en": "SHARED", "given_name_en": "MEMBER"},
        ])
        self._inst("b", members=[
            {"surname_en": "BETA", "given_name_en": "TWO"},
            {"surname_en": "shared", "given_name_en": "member"},
        ])
        master = _write_master(self.tmp, [_entry("a"), _entry("b")])
        result = preflight(master)
        self.assertFalse(result.ok)
        self.assertTrue(any("申请成员冲突" in e for e in result.errors), result.errors)

    def test_preflight_fixed_session_duplicate_rejected(self):
        self._inst("a", proxy_updates={"session": "fixed", "fixed_session": "sess-1"})
        self._inst("b", proxy_updates={"session": "fixed", "fixed_session": "sess-1"})
        for name in ("a", "b"):
            path = self.tmp / f"{name}.secrets.env"
            text = path.read_text(encoding="utf-8")
            text = "\n".join(
                line if not line.startswith("PROXY_USER=") else "PROXY_USER=shared-user"
                for line in text.splitlines()
            ) + "\n"
            path.write_text(text, encoding="utf-8")
            os.chmod(path, 0o600)
        master = _write_master(self.tmp, [_entry("a"), _entry("b")])
        result = preflight(master)
        self.assertFalse(result.ok)
        self.assertTrue(any("固定代理 session 冲突" in e for e in result.errors), result.errors)
        # 不同 session 则通过
        raw = json.loads((self.tmp / "b.config.json").read_text(encoding="utf-8"))
        raw["proxy"]["fixed_session"] = "sess-2"
        (self.tmp / "b.config.json").write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")
        os.chmod(self.tmp / "b.config.json", 0o600)
        result2 = preflight(master)
        self.assertTrue(result2.ok, result2.errors)

    def test_preflight_expected_ip_duplicate_rejected(self):
        self._inst("a", proxy_updates={"expected_ip": "203.0.113.5"})
        self._inst("b", proxy_updates={"expected_ip": "203.0.113.5"})
        master = _write_master(self.tmp, [_entry("a"), _entry("b")])
        result = preflight(master)
        self.assertFalse(result.ok)
        self.assertTrue(any("期望出口 IP 冲突: 203.0.113.5" in e for e in result.errors), result.errors)
        raw = json.loads((self.tmp / "b.config.json").read_text(encoding="utf-8"))
        raw["proxy"]["expected_ip"] = "203.0.113.6"
        (self.tmp / "b.config.json").write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")
        os.chmod(self.tmp / "b.config.json", 0o600)
        self.assertTrue(preflight(master).ok)

    def test_preflight_workdir_duplicate_or_shared_files_rejected(self):
        self._inst("a")
        self._inst("b")
        master = _write_master(self.tmp, [_entry("a"), _entry("b", workdir="work/a")])
        result = preflight(master)
        self.assertFalse(result.ok)
        self.assertTrue(any("工作目录重复" in e for e in result.errors), result.errors)
        # 共用 config
        master2 = _write_master(self.tmp, [
            _entry("a"),
            _entry("b", config="a.config.json"),
        ])
        result2 = preflight(master2)
        self.assertFalse(result2.ok)
        self.assertTrue(any("config 文件共用" in e for e in result2.errors), result2.errors)
        # 共用 secrets
        master3 = _write_master(self.tmp, [
            _entry("a"),
            _entry("b", secrets="a.secrets.env"),
        ])
        result3 = preflight(master3)
        self.assertFalse(result3.ok)
        self.assertTrue(any("secrets 文件共用" in e for e in result3.errors), result3.errors)
        # config 位于其他实例 workdir 内
        inside = self.tmp / "work" / "b" / "cfg.json"
        inside.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(self.tmp / "a.config.json", inside)
        os.chmod(inside, 0o600)
        master4 = _write_master(self.tmp, [
            _entry("a", config="work/b/cfg.json"),
            _entry("b"),
        ])
        result4 = preflight(master4)
        self.assertFalse(result4.ok)
        self.assertTrue(any("位于其他实例 [b] 工作目录内" in e for e in result4.errors), result4.errors)

    def test_preflight_failure_no_subprocess_no_side_effects(self):
        self._inst("a")
        master = _write_master(self.tmp, [_entry("a"), _entry("missing")])
        before = sorted((str(p.relative_to(self.tmp)), p.is_dir()) for p in self.tmp.rglob("*"))
        calls = []
        from io import StringIO
        rc = run_launcher(str(master), self.tmp / "active_dir_should_not_exist",
                          stdin=StringIO(""), out=StringIO(),
                          spawn_fn=lambda *a, **k: calls.append("spawn"), install_signal=False)
        after = sorted((str(p.relative_to(self.tmp)), p.is_dir()) for p in self.tmp.rglob("*"))
        self.assertEqual(rc, 1)
        self.assertEqual(calls, [])
        self.assertEqual(before, after)

    def test_master_version_and_permissions_errors(self):
        self._inst("a")
        master = _write_master(self.tmp, [_entry("a")], version=True)
        with self.assertRaises(MasterConfigError):
            load_master(master)
        master2 = _write_master(self.tmp, [_entry("a")], version=2)
        with self.assertRaises(MasterConfigError):
            load_master(master2)
        os.chmod(master, 0o644)
        with self.assertRaises(MasterConfigError):
            load_master(master)
        master3 = self.tmp / "bad.json"
        master3.write_text("{bad", encoding="utf-8")
        os.chmod(master3, 0o600)
        with self.assertRaises(MasterConfigError):
            load_master(master3)

    def test_find_instance_enabled_disabled_and_unknown(self):
        self._inst("a")
        master = _write_master(self.tmp, [_entry("a", enabled=True), {"id": "b", "enabled": False}])
        spec = find_instance(master, "a")
        self.assertEqual(spec.id, "a")
        self.assertTrue(spec.enabled)
        with self.assertRaises(MasterConfigError):
            find_instance(master, "b")
        with self.assertRaises(MasterConfigError):
            find_instance(master, "zzz")
        rc = launcher_mod.run_launcher  # 保持 launcher 模块导入
        self.assertTrue(callable(rc))


class LauncherRuntimeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="usvisa-v3-launch-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def _two_master(self):
        for name in ("a", "b"):
            make_config(self.tmp, name=name, members=[
                {"surname_en": f"LAST{name.upper()}", "given_name_en": "ONE"},
            ])
        return _write_master(self.tmp, [_entry("a"), _entry("b")])

    def _start_launcher(self, master, factory, stdin, **kwargs):
        out = []
        from io import StringIO
        out_stream = StringIO()
        result = {}

        def target():
            try:
                result["rc"] = run_launcher(
                    str(master), self.tmp / "active", stdin=stdin, out=out_stream,
                    popen_factory=factory, install_signal=False, **kwargs)
            except BaseException as exc:  # pragma: no cover - 测试诊断
                result["error"] = exc
        thread = threading.Thread(target=target, daemon=True)
        thread.start()
        return thread, result, out_stream

    def test_launcher_route_command_only_target(self):
        master = self._two_master()
        procs = {}
        created = []

        def factory(cmd, **kwargs):
            ident = cmd[cmd.index("--instance") + 1]
            proc = FakeProc(exit_code=None)
            procs[ident] = proc
            created.append(ident)
            return proc

        stdin = _ScriptedStdin()
        thread, result, out = self._start_launcher(master, factory, stdin)
        deadline = time.time() + 3
        while len(procs) < 2 and time.time() < deadline:
            time.sleep(0.01)
        self.assertEqual(set(procs), {"a", "b"})
        stdin.feed("a ack\n")
        stdin.feed("b recheck\n")
        stdin.feed("a start\n")
        stdin.feed("b exit\n")
        # 等待写命令
        deadline = time.time() + 2
        while time.time() < deadline:
            if (procs["a"].stdin.lines == ["ack\n", "start\n"]
                    and procs["b"].stdin.lines == ["recheck\n", "exit\n"]):
                break
            time.sleep(0.01)
        self.assertEqual(procs["a"].stdin.lines, ["ack\n", "start\n"])
        self.assertEqual(procs["b"].stdin.lines, ["recheck\n", "exit\n"])
        for proc in procs.values():
            proc.returncode = 0
        thread.join(timeout=3)
        self.assertFalse(thread.is_alive())
        self.assertEqual(result.get("rc"), 0)

    def test_launcher_ack_all_broadcasts_ack(self):
        master = self._two_master()
        procs = []

        def factory(cmd, **kwargs):
            proc = FakeProc(exit_code=None)
            procs.append(proc)
            return proc

        stdin = _ScriptedStdin()
        thread, result, out = self._start_launcher(master, factory, stdin)
        deadline = time.time() + 3
        while len(procs) < 2 and time.time() < deadline:
            time.sleep(0.01)
        stdin.feed("ack all\n")
        deadline = time.time() + 2
        while time.time() < deadline:
            if all(p.stdin.lines == ["ack\n"] for p in procs):
                break
            time.sleep(0.01)
        self.assertEqual([p.stdin.lines for p in procs], [["ack\n"], ["ack\n"]])
        for proc in procs:
            proc.returncode = 0
        thread.join(timeout=3)
        self.assertEqual(result.get("rc"), 0)

    def test_launcher_unknown_id_or_command_noop(self):
        master = self._two_master()
        procs = []

        def factory(cmd, **kwargs):
            proc = FakeProc(exit_code=None)
            procs.append(proc)
            return proc

        stdin = _ScriptedStdin()
        thread, result, out = self._start_launcher(master, factory, stdin)
        deadline = time.time() + 3
        while len(procs) < 2 and time.time() < deadline:
            time.sleep(0.01)
        stdin.feed("zzz ack\n")
        stdin.feed("a bogus\n")
        stdin.feed("garbage line words\n")
        stdin.feed("\n")
        time.sleep(0.2)
        self.assertEqual([p.stdin.lines for p in procs], [[], []])
        for proc in procs:
            proc.returncode = 0
        thread.join(timeout=3)
        self.assertEqual(result.get("rc"), 0)
        text = out.getvalue()
        self.assertIn("未知/未启用/已退出实例或命令", text)
        self.assertIn("用法", text)

    def test_launcher_instances_independent_exit(self):
        master = self._two_master()
        procs = []

        def factory(cmd, **kwargs):
            proc = FakeProc(exit_code=None)
            procs.append(proc)
            return proc

        stdin = _ScriptedStdin()
        thread, result, out = self._start_launcher(master, factory, stdin)
        deadline = time.time() + 3
        while len(procs) < 2 and time.time() < deadline:
            time.sleep(0.01)
        # A 退出 0，启动器继续运行并仍可向 B 发命令
        procs[0].returncode = 0
        time.sleep(0.1)
        self.assertTrue(thread.is_alive())
        stdin.feed("b ack\n")
        deadline = time.time() + 2
        while time.time() < deadline and procs[1].stdin.lines != ["ack\n"]:
            time.sleep(0.01)
        self.assertEqual(procs[1].stdin.lines, ["ack\n"])
        a_ident = sorted(["a", "b"])
        # 给已退出的实例发命令被忽略
        stdin.feed(f"{a_ident[0]} exit\n")
        time.sleep(0.1)
        self.assertEqual(len(procs[0].stdin.lines), 0)
        procs[1].returncode = 0
        thread.join(timeout=3)
        self.assertEqual(result.get("rc"), 0)

    def test_launcher_exit_aggregation_1_gt_2_gt_0(self):
        cases = [
            ([0, 0], 0), ([0, 2], 2), ([2, 2], 2), ([2, 1], 1), ([1, 0], 1),
            ([0, 2, 1], 1), ([None, 0], 0), ([None, 2], 2), ([0], 0),
        ]
        for codes, expected in cases:
            self.assertEqual(aggregate_exit_code(codes), expected, codes)

    def test_launcher_exit_aggregation_with_scheduled_wait_stop(self):
        master = self._two_master()
        codes = iter([0, 2])

        def factory(cmd, **kwargs):
            return FakeProc(exit_code=next(codes))

        from io import StringIO
        stdin = StringIO("")
        rc = run_launcher(str(master), self.tmp / "active", stdin=stdin, out=StringIO(),
                          popen_factory=factory, install_signal=False)
        self.assertEqual(rc, 2)

    def test_launcher_stdin_eof_broadcast_close(self):
        master = self._two_master()
        procs = []

        def factory(cmd, **kwargs):
            proc = FakeProc(exit_code=None)
            procs.append(proc)
            return proc

        class Clock:
            def __init__(self):
                self.value = 0.0

            def mono(self):
                return self.value

            def sleep(self, seconds):
                self.value += max(0.0, float(seconds))

        clock = Clock()
        stdin = _ScriptedStdin()
        thread, result, out = self._start_launcher(
            master, factory, stdin, sleep=clock.sleep, mono=lambda: clock.value)
        deadline = time.time() + 3
        while len(procs) < 2 and time.time() < deadline:
            time.sleep(0.01)
        stdin.eof()
        deadline = time.time() + 3
        while time.time() < deadline and not all(p.stdin.closed for p in procs):
            time.sleep(0.01)
        self.assertTrue(all(p.stdin.closed for p in procs))
        # 不响应 EOF 时经过 30s 宽限发 SIGTERM，再由 worker 退出（2）
        thread.join(timeout=5)
        self.assertFalse(thread.is_alive())
        self.assertEqual(result.get("rc"), 0)
        self.assertTrue(all(signal.SIGTERM in p.signals for p in procs))

    def test_launcher_sigint_broadcast_grace_then_kill_exit130(self):
        master = self._two_master()
        procs = []
        handlers = {}
        old_getsignal = launcher_mod.signal.getsignal
        old_signal = launcher_mod.signal.signal

        def fake_getsignal(sig):
            return None

        def fake_signal(sig, handler):
            handlers[sig] = handler
            return None

        def factory(cmd, **kwargs):
            proc = FakeProc(exit_code=None, ignore_signals=True)
            procs.append(proc)
            return proc

        class Clock:
            def __init__(self):
                self.value = 0.0

            def sleep(self, seconds):
                self.value += max(0.0, float(seconds))

        clock = Clock()
        stdin = _ScriptedStdin()
        launcher_mod.signal.getsignal = fake_getsignal
        launcher_mod.signal.signal = fake_signal
        try:
            result = {}
            from io import StringIO
            out = StringIO()

            def target():
                result["rc"] = run_launcher(
                    str(master), self.tmp / "active", stdin=stdin, out=out,
                    popen_factory=factory, install_signal=True,
                    sleep=clock.sleep, mono=lambda: clock.value)
            thread = threading.Thread(target=target, daemon=True)
            thread.start()
            deadline = time.time() + 3
            while (len(procs) < 2 or signal.SIGINT not in handlers) and time.time() < deadline:
                time.sleep(0.01)
            self.assertEqual(len(procs), 2)
            self.assertIn(signal.SIGINT, handlers)
            handlers[signal.SIGINT](signal.SIGINT, None)
            # 让出主循环，模拟时间由 clock.sleep 推进
            thread.join(timeout=5)
            self.assertFalse(thread.is_alive())
        finally:
            launcher_mod.signal.getsignal = old_getsignal
            launcher_mod.signal.signal = old_signal
        self.assertEqual(result.get("rc"), 130)
        for proc in procs:
            self.assertIn(signal.SIGINT, proc.signals)
            self.assertIn(signal.SIGTERM, proc.signals)
            self.assertTrue(proc.killed)
        self.assertEqual(procs[0].signals[0], signal.SIGINT)

    def test_spawn_failure_stops_started_workers_and_exits_1(self):
        master = self._two_master()
        procs = []

        def factory(cmd, **kwargs):
            if len(procs) == 1:
                raise OSError("spawn failed")
            proc = FakeProc(exit_code=None)
            procs.append(proc)
            return proc

        class Clock:
            def __init__(self):
                self.value = 0.0

            def sleep(self, seconds):
                self.value += max(0.0, float(seconds))

        clock = Clock()
        from io import StringIO
        out = StringIO()
        rc = run_launcher(str(master), self.tmp / "active", stdin=_ScriptedStdin(), out=out,
                          popen_factory=factory, install_signal=False,
                          sleep=clock.sleep, mono=lambda: clock.value)
        self.assertEqual(rc, 1)
        self.assertEqual(len(procs), 1)
        # 已启动实例收到 exit 指令并关闭 stdin
        self.assertIn("exit\n", procs[0].stdin.lines)
        self.assertTrue(procs[0].stdin.closed)
        self.assertIn("启动实例 [b] 失败", out.getvalue())


if __name__ == "__main__":
    unittest.main()
