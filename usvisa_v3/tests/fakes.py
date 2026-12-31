"""离线测试替身：不访问真实预约站、代理、家宽、通知或外部网络。"""
from __future__ import annotations

import io
import json
import os
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

from usvisa_v3.config import load_config
from usvisa_v3.filter import Rule, make_rule
from usvisa_v3.power import PowerCheck
from usvisa_v3.probes import account_fingerprint
from usvisa_v3.redact import Redactor


class FakeMonotonic:
    def __init__(self, start: float = 1000.0):
        self.value = float(start)

    def __call__(self) -> float:
        return self.value

    def advance(self, seconds: float) -> float:
        self.value += float(seconds)
        return self.value

    def mono(self) -> float:
        return self.value


class FakeServerClock:
    """模拟经 Relay 校时的时钟（now_lb / now_ub / snapshot）。"""

    def __init__(self, now_lb: datetime, *, mono: float = 1000.0, offset: float = 0.0,
                 uncertainty: float = 0.2, anchored: bool = True):
        self._lb = now_lb
        self._mono = float(mono)
        self.offset = float(offset)
        self.uncertainty = float(uncertainty)
        self.anchored = anchored
        self._uck = uncertainty

    @classmethod
    def from_samples(cls, samples, *, mono_fn=None, wall_fn=None):
        if not samples:
            raise ValueError("no clock samples")
        sample = samples[0]
        server = float(getattr(sample, "server_time", None) or getattr(sample, "server", None) or time.time())
        mono_now = float(mono_fn()) if mono_fn else float(getattr(sample, "mono", 1000.0))
        wall_now = float(wall_fn()) if wall_fn else server
        clock = cls(datetime.fromtimestamp(server), mono=mono_now, offset=server - wall_now)
        return clock, list(samples)

    def now_lb(self) -> datetime:
        return self._lb

    def now_ub(self) -> datetime:
        return self._lb + timedelta(seconds=self._uck)

    def set_now(self, value: datetime) -> None:
        self._lb = value

    def advance(self, seconds: float) -> None:
        self._lb = self._lb + timedelta(seconds=float(seconds))
        self._mono += float(seconds)

    def snapshot(self):
        server = self._lb.timestamp() + self._uck / 2.0
        return SimpleNamespace(server=server, mono=self._mono, wall_offset=self.offset,
                               uncertainty=self.uncertainty)


class FakeLocalClock:
    """可推进的本机墙钟（用于 SCHEDULED_WAIT / before_release 测试）。"""

    def __init__(self, start: datetime | None = None, *, mono: float = 1000.0):
        self._now = start or datetime(2026, 6, 1, 8, 0, 0)
        self._mono = float(mono)
        self.sleeps: list[float] = []

    def now_local(self) -> datetime:
        return self._now

    def now_iso(self) -> str:
        return self._now.isoformat(timespec="seconds")

    def mono(self) -> float:
        return self._mono

    def wall(self) -> float:
        return self._now.timestamp()

    def advance(self, seconds: float) -> None:
        self._now = self._now + timedelta(seconds=float(seconds))
        self._mono += float(seconds)

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(float(seconds))
        self.advance(max(0.0, float(seconds)))


class FakeRelay:
    instances: list["FakeRelay"] = []

    def __init__(self, host="proxy.test", port=12321, user="user", password="secret", via_socks=None):
        self.host = host
        self.port = port
        self.user = user
        self._password = password
        self.via_socks = via_socks
        self.started = False
        self.stopped = False
        self._alive = False
        self.lease_calls: list[float] = []
        self.calls: list[str] = []
        FakeRelay.instances.append(self)

    def start(self, port: int = 0) -> int:
        self.calls.append("start")
        self.started = True
        self.stopped = False
        self._alive = True
        return 19080 if not port else int(port)

    def stop(self) -> None:
        self.calls.append("stop")
        self.stopped = True
        self._alive = False

    def alive(self) -> bool:
        return bool(self._alive)

    def set_lease(self, expires_mono: float) -> None:
        self.calls.append("set_lease")
        self.lease_calls.append(float(expires_mono))


@dataclass
class FakeSample:
    server_time: float = 0.0
    mono: float = 0.0
    rtt: float = 0.05
    ip: str = "203.0.113.10"
    country: str = "US"
    error: str = ""
    date_header: str | None = None

    @property
    def ok(self) -> bool:
        return not self.error


class FakeEgressProbe:
    def __init__(self, samples=None):
        self.samples = list(samples or [])
        self.calls = 0

    def __call__(self, *args, **kwargs):
        self.calls += 1
        if self.samples:
            item = self.samples.pop(0)
            if isinstance(item, Exception):
                raise item
            return item
        return FakeSample(server_time=time.time(), mono=args[0] if args else 0.0)


class FakeAlertSink:
    def __init__(self, instance_id="default", **kwargs):
        self.instance_id = instance_id
        self.kwargs = kwargs
        self.events: list[tuple] = []
        self.resolved: list[str] = []
        self.fatal: list[tuple] = []
        self.acked = 0
        self.stopped = False
        self.deferred_alerts: list[dict] = []

    def raise_event(self, event_id, level, message, **kwargs):
        self.events.append((event_id, level, message, kwargs))

    def fatal_event(self, event_id, level, message, **kwargs):
        self.fatal.append((event_id, level, message, kwargs))

    def resolve_event(self, event_id):
        self.resolved.append(event_id)

    def ack_all(self):
        self.acked += 1

    def stop(self):
        self.stopped = True

    def deferred_count(self):
        return len(self.deferred_alerts)


class FakeInput:
    def __init__(self, mode="worker", on_command=None, *, stream=None, log_fn=None, start=True, **kwargs):
        self.mode = mode
        self.on_command = on_command
        self.stream = stream
        self.log_fn = log_fn
        self.stopped = False
        self.commands: list[tuple[str, bool]] = []

    def inject(self, command: str, eof: bool = False):
        self.commands.append((command, eof))
        if self.on_command is not None:
            self.on_command(command, eof=eof)

    def feed(self, lines):
        for line in lines:
            self.inject(line)

    def stop(self):
        self.stopped = True


class FakeActionHandle:
    def __init__(self, action="", result=None, old_identity=None):
        self.action = action
        self.result = result
        self.old_identity = old_identity


class FakePage:
    """脚本化页面：记录所有调用，可按队列返回预置结果或抛异常。"""

    def __init__(self, *, guard=None, clock=None):
        self.guard = guard
        self.clock = clock
        self.calls: list[tuple] = []
        self.actions: list[dict] = []
        self.get_results = []
        self.login_results = []
        self.calendar_results = []
        self.begin_results = []
        self.wait_results = []
        self.real_click_results = []
        self.doc = {"nonce": "doc-1", "time_origin": 1.0, "url": "https://www.usvisascheduling.com/zh-CN/"}
        self.doc_sequence = []
        self.now_fn = None

    def _record(self, name: str, *args, **kwargs):
        entry = {"name": name, "args": args, "kwargs": kwargs}
        if callable(self.now_fn):
            entry["t"] = self.now_fn()
        self.calls.append((name, args, kwargs))
        return entry

    def _next(self, queue, default=None):
        if not queue:
            return default
        item = queue.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item

    def get(self, url, expect="", rule=None, deadline=20.0):
        entry = self._record("get", url, expect, rule=rule, deadline=deadline)
        self.actions.append({"name": "get", "url": url, "expect": expect, "deadline": deadline})
        result = self._next(self.get_results, None)
        if isinstance(result, dict):
            return SimpleNamespace(**result)
        return result

    def login_action(self, action, data=None):
        entry = self._record("login_action", action, data)
        self.actions.append({"name": "login", "action": action})
        item = None
        if self.login_results:
            item = self.login_results.pop(0)
            if isinstance(item, BaseException):
                raise item
            if callable(item):
                item = item(action, data)
        if isinstance(item, dict) and action in item and isinstance(item[action], dict):
            return item[action]
        return item

    def inspect_calendar(self, action, rule=None, pick=None, timeout=5.0):
        self._record("inspect_calendar", action, rule, pick, timeout=timeout)
        self.actions.append({"name": "inspect_calendar", "action": action, "pick": pick})
        return self._next(self.calendar_results, None)

    def begin_action(self, action, rule=None, pick=None, reloading=False, timeout=5.0):
        self._record("begin_action", action, rule, pick, reloading=reloading, timeout=timeout)
        self.actions.append({"name": "begin_action", "action": action, "pick": pick})
        marked = self._mark_document()
        result = self._next(self.begin_results, None)
        return FakeActionHandle(action, result, marked)

    def wait_after_action(self, handle, rule=None, deadline=20.0):
        self._record("wait_after_action", handle, rule, deadline=deadline)
        result = self._next(self.wait_results, None)
        if isinstance(result, dict):
            return SimpleNamespace(**result)
        return result

    def real_click(self, selector, timeout=5.0):
        self._record("real_click", selector, timeout=timeout)
        self.actions.append({"name": "real_click", "selector": selector})
        return bool(self._next(self.real_click_results, True))

    def run_js_raw(self, script, *args, timeout=5.0):
        self._record("run_js_raw", script[:40], *args, timeout=timeout)
        return None

    def _mark_document(self):
        if self.doc_sequence:
            self.doc = self.doc_sequence.pop(0)
        return dict(self.doc)

    def doc_identity(self):
        return dict(self.doc)

    def url(self):
        return self.doc.get("url", "")

    def title(self):
        return ""

    def page_text(self):
        return ""

    def screenshot(self, full=False):
        return b"\x89PNG\r\n\x1a\n"

    def bring_to_front(self):
        self._record("bring_to_front")


class FakeChromeSession:
    def __init__(self, page=None, pid=4321):
        self.page = page if page is not None else FakePage()
        self.pid = pid
        self.closed = False
        self.close_timeouts = []

    def close(self, timeout=3.0):
        self.closed = True
        self.close_timeouts.append(timeout)


class FakeChromeLauncher:
    instances: list["FakeChromeLauncher"] = []

    def __init__(self, *, session=None, error=None, **kwargs):
        self.kwargs = kwargs
        self.session = session
        self.error = error
        self.calls: list[tuple] = []
        FakeChromeLauncher.instances.append(self)

    def launch(self, profile, port, guard=None, clock=None, chrome_bin=None):
        self.calls.append({"profile": profile, "port": port, "guard": guard, "clock": clock})
        if self.error is not None:
            raise self.error
        if self.session is not None:
            return self.session
        return FakeChromeSession(pid=4321)


class FakeCaffeinate:
    instances: list["FakeCaffeinate"] = []

    def __init__(self, owner_pid=None, *, ok=True, degraded=False, raise_on_start=None):
        self.owner_pid = owner_pid
        self.ok = ok
        self.degraded = degraded
        self.pid = 777
        self.raise_on_start = raise_on_start
        self.started = False
        self.stopped = False
        self.checks = 0
        FakeCaffeinate.instances.append(self)

    def start(self):
        self.started = True
        if self.raise_on_start is not None:
            raise self.raise_on_start
        return PowerCheck(ok=self.ok, detail="" if self.ok else "not_listed", degraded=self.degraded)

    def stop(self):
        self.stopped = True

    def check_assertion(self):
        self.checks += 1
        return PowerCheck(ok=self.ok, detail="" if self.ok else "lost", degraded=self.degraded)


class FakeProcess:
    def __init__(self, info: dict):
        self.info = info

    def is_running(self):
        return bool(self.info.get("running", True)) and not self.info.get("zombie")

    def status(self):
        return "zombie" if self.info.get("zombie") else "running"

    def create_time(self):
        if "create_time_error" in self.info:
            raise self.info["create_time_error"]
        return self.info.get("create_time", 0.0)


class FakeProcesses:
    def __init__(self, table=None):
        self.table = dict(table or {})

    def __call__(self, pid):
        info = self.table.get(pid)
        if info is None:
            import psutil

            raise psutil.NoSuchProcess(pid)
        if isinstance(info, BaseException):
            raise info
        return FakeProcess(info)


class FakeResourceFactory:
    """记录 SCHEDULED_WAIT 等阶段是否提前初始化任何重资源。"""

    def __init__(self):
        self.counts: dict[str, int] = {}

    def hit(self, name: str):
        self.counts[name] = self.counts.get(name, 0) + 1

    def factory(self, name: str, value=None):
        def build(*args, **kwargs):
            self.hit(name)
            if callable(value):
                return value(*args, **kwargs)
            return value
        return build

    def total(self) -> int:
        return sum(self.counts.values())


@dataclass
class FakePublishedCall:
    kind: str
    data: dict = field(default_factory=dict)


class FakePublisherSink:
    def __init__(self, path=None, *, fail_on_finalize=False, **kwargs):
        self.path = Path(path) if path is not None else None
        self.kwargs = kwargs
        self.calls: list[FakePublishedCall] = []
        self.finalized = False
        self.fail_on_finalize = fail_on_finalize
        self.snapshot_data = {"version": 1, "state": "SELF_CHECK", "exit_code": None, "exit_reason": None}

    def update(self, **fields):
        self.calls.append(FakePublishedCall("update", dict(fields)))
        self.snapshot_data.update(fields)

    def set_state(self, state, **fields):
        self.calls.append(FakePublishedCall("set_state", {"state": state, **fields}))
        self.snapshot_data.update({"state": state, **fields})

    def snapshot(self):
        return dict(self.snapshot_data)

    def finalize(self, *, exit_code, exit_reason, failed_stage=None, state=None, last_error=None):
        if self.fail_on_finalize:
            raise OSError("finalize failed")
        self.finalized = True
        data = {"exit_code": exit_code, "exit_reason": exit_reason,
                "failed_stage": failed_stage, "state": state, "last_error": last_error}
        self.calls.append(FakePublishedCall("finalize", data))
        self.snapshot_data.update(data)


class FakeRegistry:
    def __init__(self, *args, **kwargs):
        self.args = args
        self.kwargs = kwargs
        self.claims = []
        self.released = []
        self.error = None

    def register(self, claim):
        if self.error is not None:
            raise self.error
        self.claims.append(claim)

    def release(self, key=None):
        self.released.append(key)


class FakeWorkerHandle:
    def __init__(self, instance_id, proc):
        self.instance_id = instance_id
        self.proc = proc


class FakeProc:
    """启动器测试用假子进程：记录 stdin 写入、信号、忽略/退出行为。"""

    def __init__(self, *, exit_code=None, ignore_signals=False, stdin_fail=False, on_signal=None):
        self.returncode = exit_code
        self.ignore_signals = ignore_signals
        self.stdin = FakeStdin(stdin_fail=stdin_fail)
        self.signals: list[int] = []
        self.killed = False
        self.waits = 0
        self.on_signal = on_signal

    def poll(self):
        return self.returncode

    def send_signal(self, sig):
        self.signals.append(sig)
        if self.on_signal is not None:
            self.on_signal(self, sig)
        if not self.ignore_signals and self.returncode is None:
            self.returncode = 0

    def kill(self):
        self.killed = True
        self.returncode = -9

    def wait(self, timeout=None):
        self.waits += 1
        if self.returncode is None:
            if self.ignore_signals:
                raise TimeoutError("still running")
            self.returncode = 0
        return self.returncode


class FakeStdin:
    def __init__(self, stdin_fail=False):
        self.lines: list[str] = []
        self.closed = False
        self.stdin_fail = stdin_fail

    def write(self, text):
        if self.stdin_fail:
            raise BrokenPipeError("closed")
        self.lines.append(text)

    def flush(self):
        pass

    def close(self):
        self.closed = True


class FakeRescheduleAdapter:
    def __init__(self, *, verify_result=None, submit_result=None, old_state=None, error=None,
                 open_error=None, open_calls=0):
        from usvisa_v3.reschedule import VerifyResult
        self.verify_result = verify_result if verify_result is not None else VerifyResult(True, False)
        self.submit_result = submit_result
        self.old_state = old_state if old_state is not None else "unknown"
        self.error = error
        self.open_error = open_error
        self.open_calls = open_calls
        self.calls: list[tuple] = []

    def open_entry(self, page):
        self.calls.append(("open_entry", page))
        if self.open_error is not None:
            raise self.open_error
        if self.open_calls is not None:
            self.open_calls += 1
            if self.open_calls < 0:
                # 负值计数仅用于“前 N 次抛错”的测试场景
                raise RuntimeError("open_entry_failed")

    def verify_current(self, *args, **kwargs):
        self.calls.append(("verify_current", args, kwargs))
        if self.error is not None:
            raise self.error
        return self.verify_result

    def submit_intent(self, page, intent, hit):
        self.calls.append(("submit_intent", page, intent, hit))
        if self.error is not None:
            raise self.error
        return self.submit_result

    def submit(self, *args, **kwargs):
        self.calls.append(("submit", args, kwargs))
        if self.error is not None:
            raise self.error
        return self.submit_result

    def read_old_reference_state(self, page, old_ref):
        self.calls.append(("read_old_reference_state", page, old_ref))
        if self.error is not None:
            raise self.error
        return self.old_state


class FakeP4Templates:
    CALIBRATED = {
        "no_appointment_positive": [{"selector": "#no-appointment", "text": "目前没有预约"}],
        "appointment_markers": [{"selector": "a[href*='/confirmation']", "text": ""}],
        "unknown_containers": [{"selector": ".unknown-widget", "text": ""}],
        "route_calibration": {"generic_calendar_route": "interview",
                              "generic_confirmation_route": "interview"},
    }
    EMPTY: dict = {}

    @classmethod
    def calibrated(cls):
        return json.loads(json.dumps(cls.CALIBRATED))

    @classmethod
    def uncalibrated(cls):
        return {}


class FakeState:
    def __init__(self, phase="idle", data=None):
        self.phase = phase
        self.data = dict(data or {})
        self.saved = 0
        self.last_run = None

    def set_last_run(self, run_id):
        self.last_run = run_id
        self.data["last_run_id"] = run_id

    def set_phase(self, phase, save=False):
        self.phase = phase
        if save:
            self.save()

    def save(self):
        self.saved += 1

    def set_route_state(self, route_state):
        self.data["route_state"] = dict(route_state)
        self.save()

    def copy(self):
        return json.loads(json.dumps(self.data))


def make_config(tmpdir, name="instance", *, instance_id="default", username=None, members=None,
                proxy_updates=None, pacing_updates=None, runtime_updates=None,
                posts=None, extra=None, probes=None):
    """在临时目录写 0600 config/secrets 并返回 (Config, config_path, secrets_path)。"""
    root = Path(tmpdir)
    root.mkdir(parents=True, exist_ok=True)
    config_path = root / f"{name}.config.json"
    secrets_path = root / f"{name}.secrets.env"
    raw = {
        "account": {
            "username": username or ("user-" + name + "@example.test"),
            "security_answers": {"你的出生城市": "TESTANSWER-" + name},
        },
        "profile_mode": "persistent",
        "proxy": {
            "pass_mode": "base", "session": "per_run", "country": "us",
            "lifetime_minutes": 180, "max_session_minutes": 150,
        },
        "posts": list(posts or ["上海"]),
        "date_range": {"start": "", "end": ""},
        "blacklist": [],
        "members": list(members or [{"surname_en": "TEST", "given_name_en": "USER"}]),
        "time_prefs": {"parts": [], "ranges": []},
        "release_overrides": {},
        "reschedule": {"enabled": False},
        "pacing": {
            "ready_lead_minutes": 15, "warmup_minutes": 5,
            "release_window_seconds": 30, "poll_interval_seconds": 300,
            "poll_jitter_seconds": 30, "jitter": True, "manual_start": False,
            "start_mode": "immediate",
            "night_rest": {"enabled": False, "start": "23:00", "end": "07:00"},
        },
        "runtime": {"evidence_retention_days": 30, "alert_repeat_seconds": 30,
                    "alert_max_repeats": 20, "window_on_exit": "close"},
    }
    raw["proxy"].update(proxy_updates or {})
    raw["pacing"].update(pacing_updates or {})
    raw["runtime"].update(runtime_updates or {})
    if extra:
        for key, value in extra.items():
            if isinstance(value, dict) and isinstance(raw.get(key), dict):
                raw[key].update(value)
            else:
                raw[key] = value
    config_path.write_text(json.dumps(raw, ensure_ascii=False, indent=2), encoding="utf-8")
    os.chmod(config_path, 0o600)
    secrets_path.write_text(
        "USVISA_PASSWORD=TEST-PASSWORD-" + name + "\n"
        "PROXY_USER=testuser-" + name + "\n"
        "IPROYAL_PASS=TEST-PROXY-PASS-" + name + "\n"
        "PROXY_SERVER=geo.iproyal.com:12321\n",
        encoding="utf-8",
    )
    os.chmod(secrets_path, 0o600)
    workdir = root / "workdir"
    if probes:
        pdir = workdir / "probes"
        pdir.mkdir(parents=True, exist_ok=True)
        os.chmod(pdir, 0o700)
        fp = account_fingerprint(raw["account"]["username"])
        for number, spec in probes.items():
            payload = {
                "probe": f"P-{int(number)}",
                "completed_at": "2026-01-01T00:00:00+08:00",
                "account_fingerprint": spec.get("account_fingerprint", fp),
                "result": spec.get("result", "verified"),
                "observations": spec.get("observations", {}),
            }
            path = pdir / f"P-{int(number)}.json"
            path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            os.chmod(path, 0o600)
    cfg = load_config(config_path, secrets_path, workdir, instance_id=instance_id)
    return cfg, config_path, secrets_path


def make_rule(*, post="上海", names=("TEST USER",), route="auto", route_verified=False,
              portal_templates=None, highlight=None, start="", end="", parts=(), ranges=()):
    return Rule(
        post=post, names=tuple(names), start=start, end=end, parts=tuple(parts),
        ranges=tuple(tuple(x) for x in ranges), route=route,
        route_verified=route_verified, highlight=highlight,
        portal_templates=dict(portal_templates or {}),
    )


def make_rule_from_config(cfg, **kwargs):
    return make_rule(post=cfg.posts[0], names=cfg.names, **kwargs)


def redactor_for(cfg):
    red = Redactor()
    red.add(cfg.password)
    red.add(cfg.proxy.password)
    for answer in cfg.security_answers.values():
        red.add(answer)
    return red


class FakeStatusPublisherForTest:
    pass


class StringWriter(io.StringIO):
    pass
