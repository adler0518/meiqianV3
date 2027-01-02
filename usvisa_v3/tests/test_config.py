"""配置/凭据/探针门槛与启动调度校验测试（§5.4 #38、#13、#25）。"""
from __future__ import annotations

import io
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path

from usvisa_v3.config import ConfigError, load_config
from usvisa_v3.launcher import run_launcher
from usvisa_v3.paths import Layout
from usvisa_v3.probes import account_fingerprint
from usvisa_v3.proxy import ProxyError, build_proxy
from usvisa_v3.redact import Redactor

PASSWORD = "TEST-PASSWORD-very-secret"
PROXY_BASE = "TEST-PROXY-PASS-very-secret"
PROXY_ASSEMBLED = "ASSEMBLED-PROXY-SECRET"
ANSWER = "TESTANSWER-very-secret"


class ConfigTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="usvisa-v3-cfg-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.counter = 0

    def _base_raw(self, name: str, username: str | None = None) -> dict:
        return {
            "account": {
                "username": username or f"user-{name}@example.test",
                "security_answers": {"出生城市": ANSWER},
            },
            "profile_mode": "persistent",
            "proxy": {
                "pass_mode": "base", "session": "per_run", "country": "us",
                "lifetime_minutes": 180, "max_session_minutes": 150,
            },
            "posts": ["上海"],
            "date_range": {"start": "", "end": ""},
            "blacklist": [],
            "members": [{"surname_en": f"TEST{name.upper()}", "given_name_en": "USER"}],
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
            "runtime": {
                "evidence_retention_days": 30, "alert_repeat_seconds": 300,
                "alert_max_repeats": 20, "window_on_exit": "close",
            },
        }

    def _write_probe(self, workdir: Path, number: int, username: str, *,
                     result: str = "verified", observations: dict | None = None,
                     account_fp: str | None = None) -> Path:
        layout = Layout(workdir, "x")
        layout.prepare()
        path = layout.probe_file(number)
        raw = {
            "probe": f"P-{number}",
            "completed_at": "2026-01-01T00:00:00+08:00",
            "account_fingerprint": account_fp if account_fp is not None else account_fingerprint(username),
            "result": result,
            "observations": observations if observations is not None else {},
        }
        path.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")
        os.chmod(path, 0o600)
        return path

    def _load(self, *, name: str | None = None, pacing: dict | None = None,
              proxy: dict | None = None, reschedule: dict | None = None,
              extra: dict | None = None, posts: list | None = None,
              probes: dict | None = None, username: str | None = None,
              mutate=None, secrets_text: str | None = None,
              secrets_mode: int = 0o600, config_mode: int = 0o600,
              redactor: Redactor | None = None, proxy_pool=None,
              endpoint_selector=None):
        self.counter += 1
        name = name or f"cfg{self.counter}"
        root = self.tmp / name
        root.mkdir(parents=True, exist_ok=True)
        raw = self._base_raw(name, username=username)
        if proxy:
            raw["proxy"].update(proxy)
        if pacing:
            raw["pacing"].update(pacing)
        if reschedule is not None:
            raw["reschedule"] = reschedule
        if posts is not None:
            raw["posts"] = posts
        if extra:
            for key, value in extra.items():
                if isinstance(value, dict) and isinstance(raw.get(key), dict):
                    raw[key].update(value)
                else:
                    raw[key] = value
        if mutate:
            mutate(raw)
        workdir = root / "workdir"
        if probes:
            for number, spec in probes.items():
                self._write_probe(
                    workdir, int(number), raw["account"]["username"],
                    result=spec.get("result", "verified"),
                    observations=spec.get("observations"),
                    account_fp=spec.get("account_fingerprint"),
                )
        cfg_path = root / "config.json"
        sec_path = root / "secrets.env"
        cfg_path.write_text(json.dumps(raw, ensure_ascii=False, indent=2), encoding="utf-8")
        secrets_text = secrets_text or (
            f"USVISA_PASSWORD={PASSWORD}\n"
            f"PROXY_USER=testuser-{name}\n"
            f"IPROYAL_PASS={PROXY_BASE}\n"
            f"PROXY_SERVER=geo.iproyal.com:12321\n"
        )
        sec_path.write_text(secrets_text, encoding="utf-8")
        os.chmod(cfg_path, config_mode)
        os.chmod(sec_path, secrets_mode)
        return load_config(cfg_path, sec_path, workdir, instance_id=name,
                           redactor=redactor, proxy_pool=proxy_pool,
                           endpoint_selector=endpoint_selector), cfg_path, sec_path

    def _assert_reject(self, keyword: str, **kwargs):
        with self.assertRaises(ConfigError) as ctx:
            self._load(**kwargs)
        self.assertIn(keyword, str(ctx.exception))
        return ctx.exception


class StartScheduleConfigTests(ConfigTestBase):
    def test_runtime_alert_repeat_defaults(self):
        # 重复提醒默认降频为 5 分钟（30s 一次太打扰）；不写 runtime 段时取默认值
        cfg, _, _ = self._load(mutate=lambda raw: raw.pop("runtime", None))
        self.assertEqual(cfg.runtime.alert_repeat_seconds, 300)
        self.assertEqual(cfg.runtime.alert_max_repeats, 20)
    def test_start_mode_default_immediate(self):
        cfg, _, _ = self._load()
        self.assertEqual(cfg.pacing.start_mode, "immediate")
        self.assertIsNone(cfg.pacing.start_before_release_minutes)

    def test_start_mode_invalid_value_rejected(self):
        for bad in ("", "later", "before", "BEFORE_RELEASE", 123, True, None, ["before_release"], {}):
            with self.subTest(bad=bad):
                self._assert_reject("start_mode", pacing={"start_mode": bad})

    def test_before_release_requires_integer_n(self):
        for bad in ("MISSING", None, "15", 15.0, -1, [], 15.5):
            with self.subTest(bad=bad):
                pacing = {"start_mode": "before_release"}
                if bad != "MISSING":
                    pacing["start_before_release_minutes"] = bad
                self._assert_reject("start_before_release_minutes", pacing=pacing)

    def test_before_release_n_bool_or_float_rejected(self):
        for bad in (True, False, 15.0, 15.5):
            with self.subTest(bad=bad):
                self._assert_reject(
                    "start_before_release_minutes",
                    proxy={"lifetime_minutes": 30, "max_session_minutes": 25},
                    pacing={"start_mode": "before_release", "start_before_release_minutes": bad},
                )

    def test_before_release_n_min_warmup_plus_one(self):
        self._assert_reject(
            "warmup+1",
            proxy={"lifetime_minutes": 30, "max_session_minutes": 25},
            pacing={"start_mode": "before_release", "start_before_release_minutes": 5},
        )
        cfg, _, _ = self._load(
            proxy={"lifetime_minutes": 30, "max_session_minutes": 25},
            pacing={"start_mode": "before_release", "start_before_release_minutes": 6},
        )
        self.assertEqual(cfg.pacing.start_before_release_minutes, 6)
        self._assert_reject(
            "warmup+1",
            pacing={"warmup_minutes": 8, "start_mode": "before_release",
                    "start_before_release_minutes": 8},
        )
        cfg, _, _ = self._load(
            pacing={"warmup_minutes": 8, "start_mode": "before_release",
                    "start_before_release_minutes": 9},
        )
        self.assertEqual(cfg.pacing.start_before_release_minutes, 9)

    def test_before_release_budget_formula_boundary(self):
        # 30/25 分钟、窗口 420 秒：15*60 + 420 + 60 + 120 = 1500 == min(1500, 1500)
        cfg, _, _ = self._load(
            proxy={"lifetime_minutes": 30, "max_session_minutes": 25},
            pacing={"start_mode": "before_release", "start_before_release_minutes": 15,
                    "release_window_seconds": 420},
        )
        self.assertEqual(cfg.pacing.start_before_release_minutes, 15)
        exc = self._assert_reject(
            "启动调度预算不足",
            proxy={"lifetime_minutes": 30, "max_session_minutes": 25},
            pacing={"start_mode": "before_release", "start_before_release_minutes": 15,
                    "release_window_seconds": 421},
        )
        self.assertIn("减小 start_before_release_minutes", str(exc))
        self.assertIn("max_session_minutes/lifetime_minutes", str(exc))
        # max_session 限制更小的一侧：60 分钟寿命/10 分钟预算 → have=600
        # N=6: 360 + 60 + 60 + 120 = 600 通过；窗口 61 拒绝
        self._load(
            proxy={"lifetime_minutes": 60, "max_session_minutes": 10},
            pacing={"start_mode": "before_release", "start_before_release_minutes": 6,
                    "release_window_seconds": 60},
        )
        self._assert_reject(
            "启动调度预算不足",
            proxy={"lifetime_minutes": 60, "max_session_minutes": 10},
            pacing={"start_mode": "before_release", "start_before_release_minutes": 6,
                    "release_window_seconds": 61},
        )
        # 硬上限一侧更小：60 分钟寿命未显式 max_session 默认 30，但改 max_session=40 非法；
        # 使用 lifetime=40/max_session=35 => have=min(2100,2100)=2100 对 N=30 为 2010 通过
        self._load(
            proxy={"lifetime_minutes": 40, "max_session_minutes": 35},
            pacing={"start_mode": "before_release", "start_before_release_minutes": 30,
                    "release_window_seconds": 30},
        )

    def test_immediate_with_n_rejected(self):
        for n in (15, 0, True, -1, "15"):
            with self.subTest(n=n):
                self._assert_reject(
                    "不得设置",
                    pacing={"start_mode": "immediate", "start_before_release_minutes": n},
                )
        self._assert_reject(
            "不得设置", pacing={"start_before_release_minutes": 15},
        )
        cfg, _, _ = self._load(
            pacing={"start_mode": "immediate", "start_before_release_minutes": None},
        )
        self.assertIsNone(cfg.pacing.start_before_release_minutes)

    def test_start_schedule_example_30min_pass_fail_matrix(self):
        base = {"lifetime_minutes": 30, "max_session_minutes": 25}
        for n, ok in ((15, True), (21, True), (22, False), (5, False)):
            with self.subTest(n=n):
                pacing = {"start_mode": "before_release", "start_before_release_minutes": n}
                if ok:
                    cfg, _, _ = self._load(proxy=base, pacing=pacing)
                    self.assertEqual(cfg.proxy.lifetime_minutes, 30)
                    self.assertEqual(cfg.proxy.max_session_minutes, 25)
                else:
                    with self.assertRaises(ConfigError):
                        self._load(proxy=base, pacing=pacing)

    def test_preflight_start_schedule_fail_all_no_spawn(self):
        # 实例 a 合法，实例 b N=22 预算不足 → 预检失败，0 子进程
        self._load(name="a")
        with self.assertRaises(ConfigError):
            self._load(
                name="b",
                proxy={"lifetime_minutes": 30, "max_session_minutes": 25},
                pacing={"start_mode": "before_release", "start_before_release_minutes": 22},
            )
        master = self.tmp / "instances.json"
        root = self.tmp
        entries = []
        for ident in ("a", "b"):
            entries.append({
                "id": ident, "enabled": True,
                "config": f"{ident}/config.json",
                "secrets": f"{ident}/secrets.env",
                "workdir": f"{ident}/workdir",
            })
        master.write_text(json.dumps({"version": 1, "instances": entries}), encoding="utf-8")
        os.chmod(master, 0o600)
        calls = {"spawn": 0}

        def popen(*args, **kwargs):
            calls["spawn"] += 1
            raise AssertionError("不得 spawn")

        out = io.StringIO()
        rc = run_launcher(str(master), str(self.tmp / "active"), stdin=io.StringIO(), out=out,
                          popen_factory=popen, install_signal=False)
        self.assertEqual(rc, 1)
        self.assertEqual(calls["spawn"], 0)
        self.assertIn("预检失败", out.getvalue())


class ProxyConfigValidationTests(ConfigTestBase):
    def test_lifetime_minutes_range_and_legacy_name_rejected(self):
        for bad in (5, 181, 0, -1, True, False, 30.0, "30"):
            with self.subTest(lifetime=bad):
                with self.assertRaises(ConfigError):
                    self._load(proxy={"lifetime_minutes": bad, "max_session_minutes": 10})
        # 旧名 lifetime 不再有效：单独或同时出现均拒绝
        for proxy in (
            {"lifetime": 30, "max_session_minutes": 25},
            {"lifetime": 30, "lifetime_minutes": 30, "max_session_minutes": 25},
        ):
            with self.subTest(proxy=proxy):
                with self.assertRaises(ConfigError) as ctx:
                    self._load(proxy=proxy)
                self.assertIn("lifetime", str(ctx.exception))
        cfg, _, _ = self._load(proxy={"lifetime_minutes": 6, "max_session_minutes": 1})
        self.assertEqual((cfg.proxy.lifetime_minutes, cfg.proxy.max_session_minutes), (6, 1))
        cfg, _, _ = self._load(proxy={"lifetime_minutes": 180, "max_session_minutes": 175})
        self.assertEqual(cfg.proxy.max_session_minutes, 175)

    def test_max_session_minutes_default_and_explicit_required_when_below_one(self):
        cfg, _, _ = self._load(proxy={"lifetime_minutes": 60, "max_session_minutes": None})
        self.assertEqual(cfg.proxy.max_session_minutes, 30)
        raw = self._base_raw("direct")
        env = {"USVISA_PASSWORD": PASSWORD, "PROXY_USER": "u", "IPROYAL_PASS": PROXY_BASE}
        for lifetime in (6, 20, 29, 30, 31):
            with self.subTest(lifetime=lifetime):
                raw["proxy"] = {"lifetime_minutes": lifetime}
                if lifetime <= 30:
                    with self.assertRaises(ProxyError) as ctx:
                        build_proxy(raw["proxy"], env)
                    self.assertIn("显式指定 max_session_minutes", str(ctx.exception))
                else:
                    p = build_proxy(raw["proxy"], env)
                    self.assertEqual(p.max_session_minutes, lifetime - 30)
        # 显式 25 对 lifetime=30 通过；范围 1..lifetime-5
        for bad in (0, 26, True, 1.5, "25"):
            with self.subTest(bad=bad):
                with self.assertRaises(ConfigError):
                    self._load(proxy={"lifetime_minutes": 30, "max_session_minutes": bad})
        cfg, _, _ = self._load(proxy={"lifetime_minutes": 30, "max_session_minutes": 25})
        self.assertEqual(cfg.proxy.max_session_minutes, 25)

    def test_proxy_modes_fields_and_secret_redaction(self):
        assembled_secrets = (
            f"USVISA_PASSWORD={PASSWORD}\nPROXY_USER=assembled-user\n"
            f"PROXY_PASS={PROXY_ASSEMBLED}\nPROXY_SERVER=geo.iproyal.com:12321\n"
        )
        red = Redactor()
        cfg, _, _ = self._load(
            proxy={"pass_mode": "assembled"}, secrets_text=assembled_secrets, redactor=red,
        )
        self.assertEqual(cfg.proxy.pass_mode, "assembled")
        self.assertEqual(cfg.proxy.password, PROXY_ASSEMBLED)
        self.assertNotIn(PROXY_ASSEMBLED, repr(cfg.proxy))
        self.assertNotIn(PROXY_ASSEMBLED, str(cfg))
        self.assertNotIn(PASSWORD, repr(cfg))
        self.assertNotIn(ANSWER, repr(cfg))
        self.assertIn("[REDACTED]", red.text(f"pw={PASSWORD} ans={ANSWER} pp={PROXY_ASSEMBLED}"))
        # 缺少凭据
        with self.assertRaises(ConfigError):
            self._load(proxy={"pass_mode": "assembled"},
                       secrets_text=f"USVISA_PASSWORD={PASSWORD}\nPROXY_USER=u\n")
        # fixed session 校验
        self._assert_reject("fixed_session", proxy={"session": "fixed", "fixed_session": "bad session"})
        cfg, _, _ = self._load(proxy={"session": "fixed", "fixed_session": "Sess_01-a"})
        self.assertEqual(cfg.proxy.fixed_session, "Sess_01-a")
        # country
        self._assert_reject("country", proxy={"country": "USA"})
        # expected_ip 动态网关拒绝；普通网关允许
        self._load(proxy={"expected_ip": "1.2.3.4"})
        with self.assertRaises(ConfigError) as ctx:
            self._load(
                proxy={"expected_ip": "1.2.3.4"},
                secrets_text=(
                    f"USVISA_PASSWORD={PASSWORD}\nPROXY_USER=testuser\n"
                    f"IPROYAL_PASS={PROXY_BASE}\nPROXY_SERVER=abc.kdlfps.com:12321\n"
                ),
            )
        self.assertIn("动态网关", str(ctx.exception))
        # 代理地址格式非法
        with self.assertRaises(ConfigError):
            self._load(secrets_text=(
                f"USVISA_PASSWORD={PASSWORD}\nPROXY_USER=u\nIPROYAL_PASS=x\n"
                "PROXY_SERVER=geo.iproyal.com\n"
            ))

    def test_file_permissions_and_credentials_errors(self):
        self._assert_reject("权限", config_mode=0o644)
        self._assert_reject("权限", secrets_mode=0o640)
        self._assert_reject("USVISA_PASSWORD", secrets_text="PROXY_USER=u\nIPROYAL_PASS=x\n")
        # 错误信息不回显秘密
        with self.assertRaises(ConfigError) as ctx:
            self._load(secrets_text=f"USVISA_PASSWORD={PASSWORD}\nPROXY_USER=u\nIPROYAL_PASS={PROXY_BASE}\nBROKEN")
        self.assertNotIn(PASSWORD, str(ctx.exception))
        self.assertNotIn(PROXY_BASE, str(ctx.exception))

    def test_travel_date_fallback_and_weekdays_validation(self):
        # 未填 date_range.end 时，按 travel_date 前一日自动推算
        cfg, _, _ = self._load(extra={
            "travel_date": "2027-04-27",
            "date_range": {"start": "", "end": ""},
            "weekdays": [5, 3, 4, 3],
            "applicant_name": "胡峻铭",
            "notes": "约周三--周五就行",
        })
        self.assertEqual(cfg.applicant_name, "胡峻铭")
        self.assertEqual(cfg.travel_date, "2027-04-27")
        self.assertEqual(cfg.date_end, "2027-04-26")
        self.assertEqual(cfg.weekdays, (3, 4, 5))
        self.assertEqual(cfg.notes, "约周三--周五就行")

        # 显式填写了 date_range.end 时不被 travel_date 覆盖
        cfg2, _, _ = self._load(extra={
            "travel_date": "2027-05-14",
            "date_range": {"start": "2027-02-01", "end": "2027-02-28"},
        })
        self.assertEqual(cfg2.date_end, "2027-02-28")

        # 非法 weekdays / travel_date 拒绝
        for bad_wd in ([0], [8], [True], ["3"], "3"):
            with self.subTest(weekdays=bad_wd):
                with self.assertRaises(ConfigError):
                    self._load(extra={"weekdays": bad_wd})
        with self.assertRaises(ConfigError):
            self._load(extra={"travel_date": "2027/04/27"})
        with self.assertRaises(ConfigError):
            self._load(extra={"travel_date": "2027-04-27", "date_range": {"start": "2027-04-27", "end": ""}})


class ProxyProviderTests(ConfigTestBase):
    """多代理提供商选择：iproyal（默认）/ kdl（快代理 FPS）/ decodo。"""

    def test_default_provider_iproyal_backward_compatible(self):
        cfg, _, _ = self._load()
        self.assertEqual(cfg.proxy.provider, "iproyal")
        self.assertEqual(cfg.proxy.server, "geo.iproyal.com:12321")
        self.assertTrue(cfg.proxy.password.startswith(PROXY_BASE + "_session-"))
        self.assertIn("_country-us", cfg.proxy.password)
        self.assertIn("_lifetime-180m", cfg.proxy.password)

    def test_decodo_base_passes_session_suffix_and_default_gateway(self):
        cfg, _, _ = self._load(
            proxy={"provider": "decodo", "pass_mode": "base"},
            secrets_text=(
                f"USVISA_PASSWORD={PASSWORD}\nDECODO_USER=decodo-user\n"
                f"DECODO_PASS=DECODO-BASE\n"
            ),
        )
        self.assertEqual(cfg.proxy.provider, "decodo")
        self.assertEqual(cfg.proxy.host, "gate.decodo.com")
        self.assertEqual(cfg.proxy.port, 7000)
        self.assertEqual(cfg.proxy.user, "decodo-user")
        self.assertTrue(cfg.proxy.password.startswith("DECODO-BASE_session-"))
        self.assertIn("_country-us", cfg.proxy.password)
        self.assertIn("_lifetime-180m", cfg.proxy.password)

    def test_decodo_assembled_free_gateway_with_expected_ip(self):
        cfg, _, _ = self._load(
            proxy={"provider": "decodo", "pass_mode": "assembled", "expected_ip": "192.177.124.194"},
            secrets_text=(
                f"USVISA_PASSWORD={PASSWORD}\nDECODO_USER=spqxec644g\n"
                f"DECODO_PASS=jb3Yl~llR79SjnG9zg\nDECODO_SERVER=dc.decodo.com:10001\n"
            ),
        )
        self.assertEqual(cfg.proxy.server, "dc.decodo.com:10001")
        self.assertEqual(cfg.proxy.password, "jb3Yl~llR79SjnG9zg")
        self.assertEqual(cfg.proxy.expected_ip, "192.177.124.194")
        self.assertFalse(cfg.proxy.dynamic_gateway)

    def test_kdl_dynamic_gateway_requires_explicit_server(self):
        cfg, _, _ = self._load(
            proxy={"provider": "kdl"},
            secrets_text=(
                f"USVISA_PASSWORD={PASSWORD}\nKDL_USER=kdl-user\n"
                f"KDL_PASS=KDL-SECRET\nKDL_SERVER=abc.kdlfps.com:12321\n"
            ),
        )
        self.assertEqual(cfg.proxy.provider, "kdl")
        self.assertEqual(cfg.proxy.server, "abc.kdlfps.com:12321")
        self.assertEqual(cfg.proxy.user, "kdl-user")
        self.assertEqual(cfg.proxy.password, "KDL-SECRET")
        self.assertTrue(cfg.proxy.dynamic_gateway)
        # 缺少网关地址必须拒绝（快代理动态网关无默认端口）
        self._assert_reject("KDL_SERVER", proxy={"provider": "kdl"}, secrets_text=(
            f"USVISA_PASSWORD={PASSWORD}\nKDL_USER=u\nKDL_PASS=p\n"
        ))
        # 缺少凭据必须拒绝
        self._assert_reject("KDL_USER", proxy={"provider": "kdl"}, secrets_text=(
            f"USVISA_PASSWORD={PASSWORD}\nKDL_SERVER=abc.kdlfps.com:12321\n"
        ))

    def test_provider_via_env_and_invalid_value_rejected(self):
        cfg, _, _ = self._load(
            secrets_text=(
                f"USVISA_PASSWORD={PASSWORD}\nPROXY_PROVIDER=decodo\n"
                f"DECODO_USER=du\nDECODO_PASS=dp\n"
            ),
        )
        self.assertEqual(cfg.proxy.provider, "decodo")
        # 空/缺省回退默认 iproyal（宽松兼容），大小写归一化；仅非空非法值拒绝
        for bad in ("moon", "123", 123):
            with self.subTest(bad=bad):
                with self.assertRaises(ConfigError) as ctx:
                    self._load(proxy={"provider": bad})
                self.assertIn("provider", str(ctx.exception))

    def test_decodo_missing_credentials_rejected(self):
        self._assert_reject("DECODO_USER", proxy={"provider": "decodo", "pass_mode": "base"},
                            secrets_text=f"USVISA_PASSWORD={PASSWORD}\nDECODO_PASS=x\n")
        self._assert_reject("DECODO_PASS", proxy={"provider": "decodo", "pass_mode": "assembled"},
                            secrets_text=f"USVISA_PASSWORD={PASSWORD}\nDECODO_USER=u\n")

    def test_provider_secrets_redacted(self):
        red = Redactor()
        cfg, _, _ = self._load(
            proxy={"provider": "kdl"},
            secrets_text=(
                f"USVISA_PASSWORD={PASSWORD}\nKDL_USER=kdl-user\n"
                f"KDL_PASS=KDL-SECRET-very-secret\nKDL_SERVER=abc.kdlfps.com:12321\n"
            ),
            redactor=red,
        )
        self.assertNotIn("KDL-SECRET-very-secret", repr(cfg.proxy))
        self.assertNotIn("KDL-SECRET-very-secret", str(cfg))
        self.assertIn("[REDACTED]", red.text(f"pw=KDL-SECRET-very-secret"))


POOL_FIXTURE = {
    "decodo-test": {"id": "decodo-test", "label": "Decodo 池", "provider": "decodo",
                    "country": "us", "note": "固定端口平台", "endpoints": [
        {"server": "dc.decodo.com:10001", "user": "pool-u", "pass": "POOL-SECRET", "pass_mode": "assembled"},
        {"server": "dc.decodo.com:10002", "user": "pool-u2", "pass": "POOL-SECRET2", "pass_mode": "assembled"},
    ]},
    "iproyal-test": {"id": "iproyal-test", "label": "IPRoyal 池", "provider": "iproyal",
                     "country": "us", "note": "", "endpoints": [
        {"server": "", "user": "ipool", "pass": "IPO-PASS", "pass_mode": "base"},
    ]},
}


class ProxyPoolTests(ConfigTestBase):
    """代理池（pool_id 选平台）：具体出口在每次 run 启动时从 endpoints 中选择。"""

    def test_pool_endpoint_selected_at_runtime(self):
        cfg, _, _ = self._load(proxy={"pool_id": "decodo-test"}, proxy_pool=POOL_FIXTURE,
                               endpoint_selector=lambda n: 0)
        self.assertEqual(cfg.proxy.provider, "decodo")
        self.assertEqual(cfg.proxy.server, "dc.decodo.com:10001")
        self.assertEqual(cfg.proxy.user, "pool-u")
        self.assertEqual(cfg.proxy.password, "POOL-SECRET")
        self.assertEqual(cfg.proxy.pool_id, "decodo-test")
        self.assertEqual(cfg.proxy.endpoint_index, 0)
        self.assertFalse(cfg.proxy.dynamic_gateway)
        # 同一平台第二次 run 可选另一条出口
        cfg2, _, _ = self._load(proxy={"pool_id": "decodo-test"}, proxy_pool=POOL_FIXTURE,
                                endpoint_selector=lambda n: 1)
        self.assertEqual(cfg2.proxy.server, "dc.decodo.com:10002")
        self.assertEqual(cfg2.proxy.endpoint_index, 1)

    def test_pool_iproyal_base_builds_sticky_suffix_with_default_gateway(self):
        cfg, _, _ = self._load(proxy={"pool_id": "iproyal-test"}, proxy_pool=POOL_FIXTURE,
                               endpoint_selector=lambda n: 0)
        # 池出口 server 为空 → 使用 IPRoyal 默认网关
        self.assertEqual(cfg.proxy.server, "geo.iproyal.com:12321")
        self.assertEqual(cfg.proxy.user, "ipool")
        self.assertTrue(cfg.proxy.password.startswith("IPO-PASS_session-"))
        self.assertIn("_country-us", cfg.proxy.password)

    def test_pool_missing_entry_or_unloaded_pool_rejected(self):
        self._assert_reject("缺少条目", proxy={"pool_id": "nope"}, proxy_pool=POOL_FIXTURE)
        self._assert_reject("未加载", proxy={"pool_id": "decodo-test"})

    def test_pool_entry_country_override_and_validation(self):
        pool = dict(POOL_FIXTURE)
        pool["iproyal-test"] = dict(pool["iproyal-test"], country="ca")
        cfg, _, _ = self._load(proxy={"pool_id": "iproyal-test"}, proxy_pool=pool,
                               endpoint_selector=lambda n: 0)
        self.assertIn("_country-ca", cfg.proxy.password)
        bad_pool = dict(POOL_FIXTURE)
        bad_pool["decodo-test"] = dict(bad_pool["decodo-test"], provider="moon")
        self._assert_reject("provider", proxy={"pool_id": "decodo-test"}, proxy_pool=bad_pool)
        # 选择器返回越界下标拒绝
        self._assert_reject("非法下标", proxy={"pool_id": "decodo-test"},
                            proxy_pool=POOL_FIXTURE, endpoint_selector=lambda n: 9)

    def test_pool_secret_redacted(self):
        red = Redactor()
        cfg, _, _ = self._load(proxy={"pool_id": "decodo-test"}, proxy_pool=POOL_FIXTURE,
                               endpoint_selector=lambda n: 0, redactor=red)
        self.assertNotIn("POOL-SECRET", repr(cfg.proxy))
        self.assertNotIn("POOL-SECRET", str(cfg))
        self.assertIn("[REDACTED]", red.text("POOL-SECRET"))

    def test_load_proxy_pool_file_validation(self):
        from usvisa_v3.proxy import load_proxy_pool
        pool_path = self.tmp / "proxies.json"
        pool_path.write_text(json.dumps({"version": 1, "proxies": [
            {"id": "a", "label": "A", "provider": "iproyal", "endpoints": [
                {"server": "", "user": "u", "pass": "p"}]},
            {"id": "b", "label": "B", "provider": "decodo", "endpoints": [
                {"server": "dc.decodo.com:10001", "user": "u2", "pass": "p2", "pass_mode": "assembled"}]},
        ]}, ensure_ascii=False), encoding="utf-8")
        os.chmod(pool_path, 0o600)
        pool = load_proxy_pool(pool_path)
        self.assertEqual(set(pool), {"a", "b"})
        self.assertEqual(pool["a"]["endpoints"][0]["server"], "")
        # 权限不合规拒绝
        os.chmod(pool_path, 0o644)
        with self.assertRaises(ProxyError):
            load_proxy_pool(pool_path)
        os.chmod(pool_path, 0o600)
        # 重复 ID 拒绝
        pool_path.write_text(json.dumps({"version": 1, "proxies": [
            {"id": "a", "label": "A", "endpoints": [{}]},
            {"id": "a", "label": "A2", "endpoints": [{}]},
        ]}, ensure_ascii=False), encoding="utf-8")
        with self.assertRaises(ProxyError) as ctx:
            load_proxy_pool(pool_path)
        self.assertIn("重复", str(ctx.exception))
        # 版本/结构/空 endpoints 非法拒绝
        for bad in ({"version": 2, "proxies": []}, {"version": 1, "proxies": []},
                    {"proxies": [{"id": "a"}]},
                    {"version": 1, "proxies": [{"id": "a", "endpoints": []}]}):
            pool_path.write_text(json.dumps(bad, ensure_ascii=False), encoding="utf-8")
            with self.assertRaises(ProxyError):
                load_proxy_pool(pool_path)


class NightAndProbeGateTests(ConfigTestBase):
    def test_night_release_validation_boundaries(self):
        # 按 §5.4 #10 形式化区间定义 C=[r.at-warmup, r.at] 与半开夜间区间相交判定
        cases = [("周一 07:05", True), ("周一 07:00", False), ("周一 06:55", False),
                 ("周一 23:00", False), ("周一 22:30", True), ("周一 22:55", True)]
        night = {"enabled": True, "start": "23:00", "end": "07:00"}
        for window, ok in cases:
            with self.subTest(window=window):
                kwargs = dict(
                    pacing={"night_rest": night},
                    extra={"release_overrides": {"上海": window}},
                )
                if ok:
                    self._load(**kwargs)
                else:
                    self._assert_reject("夜间休息", **kwargs)
        # 关闭夜间时跳过冲突校验
        self._load(pacing={"night_rest": {"enabled": False, "start": "23:00", "end": "07:00"}},
                   extra={"release_overrides": {"上海": "周一 23:00"}})
        # 夜间时间格式/端点非法
        for bad in ({"enabled": True, "start": "7:00", "end": "23:00"},
                    {"enabled": True, "start": "23:00", "end": "23:00"},
                    {"enabled": "yes", "start": "23:00", "end": "07:00"}):
            with self.subTest(night=bad):
                with self.assertRaises(ConfigError):
                    self._load(pacing={"night_rest": bad})

    def test_probe_gate_p1_profile_mode_required(self):
        # 无 P-1 且未显式 profile_mode → 拒绝
        def drop_profile(raw):
            raw.pop("profile_mode", None)
        self._assert_reject("P-1", mutate=drop_profile)
        self._load(mutate=drop_profile, probes={1: {"observations": {"recommended_profile_mode": "fresh"}}})

    def test_probe_gate_reschedule_blocked_and_manual_bool_ignored(self):
        current = {"post": "上海", "date": "2027-06-01", "time_slot": "09:00", "reference": "REF-1"}
        resched = {"enabled": True, "current_appointment": current,
                   "min_advance_days": 1, "reschedules_remaining": 2}
        # 无 P-2 → 拒绝，即使配置里塞入各种布尔也不可绕过
        self._assert_reject(
            "P-2 归档缺少适配器观察字段",
            reschedule=resched,
            extra={"reschedule": {**resched, "manual_ok": True, "p2_passed": True},
                   "probe_passed": True, "probe_p2": True},
        )
        # P-2 未 verified / 账号不匹配同样不可绕过
        self._assert_reject(
            "P-2", reschedule=resched,
            probes={2: {"result": "pending", "observations": {"adapter": {}}}},
        )
        self._assert_reject(
            "P-2", reschedule=resched,
            probes={2: {"account_fingerprint": "sha256:deadbeef",
                        "observations": {"adapter": {}}}},
        )

    def test_probe_p2_adapter_fields_required(self):
        current = {"post": "上海", "date": "2027-06-01", "time_slot": "09:00", "reference": "REF-1"}
        resched = {"enabled": True, "current_appointment": current,
                   "min_advance_days": 1, "reschedules_remaining": 2}
        full = {"entry": "#reschedule", "confirmation_detection": "h1",
                "old_reference_check": "table", "supports_post_switch": True}
        for missing in full:
            adapter = {k: v for k, v in full.items() if k != missing}
            with self.subTest(missing=missing):
                self._assert_reject(
                    "P-2 归档缺少适配器观察字段",
                    reschedule=resched,
                    probes={2: {"observations": {"adapter": adapter}}},
                )
        self._assert_reject(
            "P-2 归档缺少适配器观察字段",
            reschedule=resched,
            probes={2: {"observations": {"adapter": {**full, "supports_post_switch": "true"}}}},
        )
        cfg, _, _ = self._load(
            reschedule=resched,
            probes={2: {"observations": {"adapter": full}}},
        )
        self.assertTrue(cfg.reschedule_enabled)
        self.assertEqual(cfg.reschedule_remaining, 2)
        self.assertEqual(cfg.reschedule_max_date, "2027-05-31")
        # 剩余次数 0 / min_advance 负数 / 当前预约字段缺失
        for bad in ({"reschedules_remaining": 0}, {"min_advance_days": -1},
                    {"min_advance_days": True}, {"current_appointment": None}):
            with self.subTest(bad=bad):
                merged = dict(resched)
                merged.update(bad)
                with self.assertRaises(ConfigError):
                    self._load(reschedule=merged,
                               probes={2: {"observations": {"adapter": full}}})

    def test_probe_gate_p3_dual_post(self):
        p3_ok = {"modifies_application": False, "group_preserved": True,
                 "recoverable": True, "post_switch_mechanism": "full_reload"}
        # 双领馆无 P-3 → 拒绝
        self._assert_reject("P-3", posts=["上海", "北京"])
        for obs in (
            {**p3_ok, "modifies_application": True},
            {**p3_ok, "group_preserved": False},
            {**p3_ok, "recoverable": False},
            {**p3_ok, "post_switch_mechanism": "partial"},
        ):
            with self.subTest(obs=obs):
                with self.assertRaises(ConfigError):
                    self._load(posts=["上海", "北京"], probes={3: {"observations": obs}})
        cfg, _, _ = self._load(
            posts=["上海", "北京"],
            probes={3: {"observations": p3_ok}},
            extra={"release_overrides": {"上海": "周一 10:00", "北京": "周四 10:00"}},
        )
        self.assertEqual(cfg.posts, ("上海", "北京"))
        # 单领馆不要求 P-3
        cfg, _, _ = self._load(posts=["北京"])
        self.assertEqual(cfg.posts, ("北京",))
        # 双领馆 + 改签：adapter supports_post_switch 必须为 True
        current = {"post": "上海", "date": "2027-06-01", "time_slot": "09:00", "reference": "REF-1"}
        resched = {"enabled": True, "current_appointment": current,
                   "min_advance_days": 1, "reschedules_remaining": 2}
        adapter = {"entry": "e", "confirmation_detection": "c",
                   "old_reference_check": "o", "supports_post_switch": False}
        self._assert_reject(
            "不支持跨领馆切换", reschedule=resched, posts=["上海", "北京"],
            extra={"release_overrides": {"上海": "周一 10:00", "北京": "周四 10:00"}},
            probes={3: {"observations": p3_ok},
                    2: {"observations": {"adapter": adapter}}},
        )

    def test_p4_templates_warnings_and_other_validation(self):
        cfg, _, _ = self._load()
        self.assertTrue(any("P-4" in w for w in cfg.probe_warnings))
        cfg, _, _ = self._load(probes={
            4: {"observations": {"portal_templates": {
                "no_appointment_positive": ["无预约"],
                "route_calibration": {"generic_calendar_route": "interview"},
                "appointment_markers": ["已预约"],
                "unknown_containers": [".x"],
            }}},
        })
        self.assertEqual(cfg.probe_warnings, ())
        self.assertEqual(cfg.generic_calendar_route, "interview")
        self.assertEqual(cfg.no_appointment_positive, ["无预约"])
        # 基础字段校验
        bad_cases = [
            (dict(posts=[]), "posts"),
            (dict(posts=["上海", "上海"]), "posts"),
            (dict(posts=["上海", "北京", "广州"]), "posts"),
            (dict(posts=["东京"]), "posts"),
            (dict(extra={"date_range": {"start": "2027-02-01", "end": "2027-01-01"}}), "date_range"),
            (dict(extra={"blacklist": ["2027-13-01"]}), "blacklist"),
            (dict(extra={"time_prefs": {"parts": ["night"], "ranges": []}}), "time_prefs"),
            (dict(extra={"time_prefs": {"parts": [], "ranges": ["09:00-08:00"]}}), "time_prefs"),
            (dict(pacing={"poll_interval_seconds": 601}), "poll_interval_seconds"),
            (dict(pacing={"release_window_seconds": 0}), "release_window_seconds"),
            (dict(extra={"runtime": {"window_on_exit": "hide"}}), "window_on_exit"),
            (dict(extra={"release_overrides": {"上海": "每月 1 号"}}), "release_overrides"),
        ]
        for kwargs, keyword in bad_cases:
            with self.subTest(keyword=keyword, kwargs=kwargs):
                with self.assertRaises(ConfigError) as ctx:
                    self._load(**kwargs)
                self.assertIn(keyword, str(ctx.exception))

    def test_probe_warnings_for_empty_marker_items(self):
        from usvisa_v3.config import build_probe_warnings

        w_empty_only = build_probe_warnings({}, {
            "no_appointment_positive": [{}],
            "route_calibration": {"generic_calendar_route": "interview"},
            "appointment_markers": [],
            "unknown_containers": [],
        })
        self.assertTrue(any("缺 portal_templates.no_appointment_positive" in w for w in w_empty_only))

        w_mixed = build_probe_warnings({}, {
            "no_appointment_positive": [{"text": "安排预约"}, {}],
            "route_calibration": {"generic_calendar_route": "interview"},
            "appointment_markers": [],
            "unknown_containers": [],
        })
        self.assertTrue(any("含空条目" in w for w in w_mixed))

        w_valid = build_probe_warnings({}, {
            "no_appointment_positive": [{"text": "安排预约"}],
            "route_calibration": {"generic_calendar_route": "interview"},
            "appointment_markers": [],
            "unknown_containers": [],
        })
        self.assertFalse(any("no_appointment_positive" in w for w in w_valid))


if __name__ == "__main__":
    unittest.main()
