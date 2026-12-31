# 美签放号守候与自动预约小工具（V3）· 技术方案设计

> 版本：V1（待对抗评审）
> 对应需求：`docs/requirements.md`（定稿，2026-12-29）
> 设计输入事实：`/Users/liuli/github/meiqian` 现有代码（只读核实，见 §18）
> 约束：单机单人 macOS；全部预约站访问只走固定代理，绝不直连/家宽；人机验证与 OTP 一律人工；本文不执行任何真实官网/代理操作

---

## 1. 设计目标与原则

1. **严格对齐定稿需求**：逐条实现 `docs/requirements.md` §3~§14，任何需求未写明的行为只在本文"设计决策"中补充并标注理由。
2. **移植而非跨项目依赖**：V3 是独立工程（`/Users/liuli/github/meiqianv3`），运行时不 `import meiqian`。需要复用的 meiqian 模块**复制进 V3 后改造**，保持文件名/函数名可对照，便于审计。
3. **默认安全，异常即停**：所有等待/重试有上限；页面网络错误单次即暂停；出口异常立即 `relay.stop()`；提交前先落盘意图；结果不明只读核对、绝不重复提交。
4. **主循环单线程 + 独立守护线程**：业务状态机跑在一个主循环里（每 tick 处理墙钟/预算/夜间/出口/暂停），出口采样、Relay、提醒重复、stdin 输入各自独立线程，避免任何阻塞调用卡死安全守护。
5. **可离线测试**：所有浏览器/时钟/输入/提醒/代理探测通过接口注入，核心逻辑 100% 可在无网络、无真实 Chrome 的临时目录里回归。

---

## 2. 技术栈、运行形态与目录结构

### 2.1 运行形态

- 入口：`python -m usvisa_v3 --config <config.json> --secrets <secrets.env>`
- 解释器：Python 3.10+；依赖：`DrissionPage`（Chrome 驱动）、`requests`、`psutil`（沿用 meiqian 现成依赖，无新增第三方库）。
- 平台：macOS（系统通知用 `osascript`，防休眠用 `caffeinate`）。
- 单进程；退出码：`0` 成功/正常停止；`1` 自检失败或熔断退出；`2` 暂停后人工退出（状态已保存）。

### 2.2 目录结构（仓库布局）

```
meiqianv3/
├── docs/                         # 需求、评审、技术方案（已有）
├── usvisa_v3/
│   ├── __main__.py               # 入口
│   ├── cli.py                    # 参数解析、退出码、顶层异常处理
│   ├── config.py                 # 配置/凭据解析与校验
│   ├── probes.py                 # 探针归档门槛 P-1..P-4
│   ├── paths.py                  # 工作根目录、runs/state/profiles 布局与权限
│   ├── locks.py                  # 单实例 flock、profile 锁、残留自有 Chrome 清理
│   ├── clock.py                  # 单调时钟 + 服务器时间锚点
│   ├── power.py                  # caffeinate 启动与生效断言
│   ├── redact.py                 # 脱敏器
│   ├── evidence.py               # 运行目录、日志、截图/文本、原子写（fsync）
│   ├── state.py                  # 持久状态 state.json（done/意图/改签双源）
│   ├── status.py                 # status.json 发布（心跳）
│   ├── proxy.py                  # 代理配置解析、IPRoyal 密码内存拼接
│   ├── relay.py                  # 移植 meiqian Relay（不修改协议实现）
│   ├── egress.py                 # 出口两次采样、60s 监控线程、新鲜度判定
│   ├── browser.py                # 可见 Chrome 启动/清理/页面封装
│   ├── gates.py                  # 渲染页分类（移植 site_check.classify_page）
│   ├── login.js                  # 登录/验证/条款/KBA/OTP 页面检查与受限动作
│   ├── login.py                  # 登录状态机 + KBA 匹配
│   ├── calendar.js               # 移植 meiqian calendar.js + 多领馆/高亮/既有预约扩展
│   ├── filter.py                 # 日期/黑名单/成员/时段/改签门槛筛选
│   ├── releases.py               # 移植 release.py + 夜间校验 + 多领馆调度
│   ├── scheduler.py              # 守候节奏（就位/预热/放号/快速读页/低频/夜间/复用恢复）
│   ├── budget.py                 # 会话预算与 lifetime 硬上限
│   ├── booker.py                 # 命中→选中→意图→提交→只读核对→成功收尾
│   ├── reschedule.py             # 改签适配器（P-2 门槛）与状态双源
│   ├── alerts.py                 # 系统通知/声音/终端/重复提醒/夜间静默
│   ├── manual.py                 # 人工验证门（置前 + 检测恢复）
│   ├── input_port.py             # stdin 回车确认/恢复（可注入）
│   ├── main_loop.py              # 全局主循环与状态分派
│   └── tests/                    # 离线回归（见 §19）
├── config.example.json
├── secrets.env.example
├── probes/                       # P-1..P-4 归档（用户执行探针后写入）
└── runs/                         # 运行证据（700/600，30 天清理）
```

### 2.3 工作根目录与权限（`paths.py`）

默认工作根 = `--workdir`（缺省为仓库根 `meiqianv3/`）：

```
<workdir>/
  state/state.json               0600  持久状态（跨运行）
  state/run.lock                 0600  单实例 flock
  profiles/persistent/           0700  profile_mode=persistent
  runs/<YYYYMMDD-HHMMSS>/        0700  本次运行
    status.json                  0600  实时状态
    run.log                      0600  脱敏日志
    events.jsonl                 0600  结构化事件
    screenshots/*.png            0600
    page/*.txt                   0600
    profile/                     0700  profile_mode=fresh（运行结束删除）
  probes/P-<n>.json              0600  探针归档
```

- 创建目录后显式 `os.chmod(dir, 0o700)`、文件 `0o600`（不受 umask 影响）；启动校验若发现 `config.json`/`secrets.env` 同组或其他用户可读（`mode & 0o077 != 0`）→ 自检失败并提示 `chmod 600`。
- 启动时清理 `runs/*` 中修改时间超过 `evidence_retention_days`（默认 30）的目录，仅限自己 `runs/` 下。

---

## 3. 总体架构与线程模型

```
┌────────────────────────────── 主进程 ──────────────────────────────┐
│ MainLoop（主线程，tick ≤1s；快速读页期 0.2~0.5s）                    │
│  global_guards(): 停止信号 / 预算+硬上限 / 出口结论 / 夜间标志        │
│  state dispatch: FIRST_SCREEN → LOGIN → RECOVERY → WATCH → SUBMIT   │
│                  → VERIFY → DONE / PAUSED / MANUAL_WAIT / STOP      │
└───────┬───────────────┬────────────────┬───────────────┬────────────┘
        │               │                │               │
   EgressMonitor    AlertWorker     InputReader     Relay 内部线程
   (线程,60s采样,    (线程,30s重复,    (线程,stdin      (移植自 meiqian:
    独立判新鲜度/    上限20次,夜间    回车→ack/恢复)    accept/转发/lease
    IP 变化→relay    静默)                             到期自停)
    .stop())            │
        │               ▼
        │          osascript 通知+声音 / 终端日志
        ▼
   Chrome 子进程（可见，专用 profile，--proxy-server=127.0.0.1:<relay.port>）
   caffeinate 子进程（-dimsu -w <主进程pid>，随主进程退出）
```

- **主循环不做阻塞等待**：所有等待（人工验证、暂停、预热/放号时刻）都以"状态 + 每 tick 检查条件"实现，因此预算到期、夜间切换、出口异常（由独立线程置位）最迟 1 个 tick 内生效。
- **EgressMonitor 独立线程**：每 60 秒经 Relay 采样一次出口；收到 IP 变化或新鲜度超过 85 秒未更新时**直接** `relay.stop()` 并置 `EgressBreaker` 标志，主循环下一 tick 进入暂停。夜间/暂停期间该线程照常运行。
- **所有页面 JS 调用**统一走 `Page.inspect/act` 包装：`timeout=5`，捕获 `ContextLostError/WaitTimeoutError/RuntimeError/TimeoutError` 返回 `None`（不把参数写入异常信息），由状态机按"本次回复丢失"处理。

---

## 4. 运行状态与数据模型

### 4.1 `state/state.json`（持久状态，跨运行）

原子写（临时文件 + `fsync` + `os.replace` + 目录 `fsync`，`state.py`）：

```json
{
  "version": 1,
  "phase": "idle | watching | paused | done",
  "account_fingerprint": "sha256:<16 hex>",
  "official_booking": null,
  "pending_intent": null,
  "reschedule": null,
  "done_at": null,
  "last_run_id": "<uuid>",
  "history": [{"at": "...", "event": "done|reschedule_success|intent_created|intent_cleared", "summary": "..."}]
}
```

- `official_booking`（成功记录，仅非敏感字段）：
  `{action:"book"|"reschedule", post, members:[...], date, time_slot, reference, route, confirmed_at, evidence_dir}`
- `pending_intent`（提交意图，写于点击提交之前、成功/明确未点击前不清除）：
  ```json
  {"id":"<uuid>","action":"book|reschedule","previous_reference":"仅改签有","post":"上海",
   "members":["LI TEST"],"date":"2027-01-12","time_slot":"08:45","created_at":"<iso>",
   "criteria_fingerprint":"<sha256>","run_id":"<uuid>"}
  ```
- `reschedule`（仅改签，bootstrap 后状态为准）：
  ```json
  {"current_appointment":{"post":"上海","date":"2027-03-10","time_slot":"09:00","reference":"ABC123","members":["LI TEST"]},
   "reschedules_remaining":2,
   "bootstrap_from_config_at":"<iso>"}
  ```
- `phase=done` 为终态：再次启动第一优先级检查到它 → 打印已完成并退出（不比对配置、不打开浏览器）。

### 4.2 `runs/<ts>/status.json`（可观测，每次运行一个）

每次原子写（tick 变更或至少每 1 秒一次心跳），字段满足需求 §12.5：

```json
{
  "version": 1, "run_id": "...", "pid": 123, "started_at": "...", "updated_at": "...",
  "state": "SELF_CHECK|FIRST_SCREEN|LOGIN|RECOVERY|READY_CHECK|WATCH|FAST_READ|HIT|SUBMITTING|VERIFYING|MANUAL_WAIT|PAUSED|WAITING_START|STOPPING|DONE|STOPPED",
  "step": "当前步骤说明", "detail": "可读详情",
  "posts": ["上海"], "target_post": "上海", "members": ["LI TEST"],
  "route": "interview|waiver|null",
  "egress_ip": "1.2.3.4", "initial_egress_ip": "1.2.3.4", "expected_egress_ip": "1.2.3.4",
  "egress_country": "US", "egress_checked_at": "...", "egress_valid_until": "...", "egress_state": "verified|stale|mismatch|unavailable",
  "budget_expires_at": "...", "lifetime_hard_cap_at": "...", "run_elapsed_seconds": 123,
  "night_rest_active": false, "next_release_at": "...", "next_release_post": "上海",
  "release_at": "...|null", "last_release_at": null, "missed_release_at": null,
  "late_recovered": false, "late_recovered_at": null,
  "intent_pending": false, "manual_since": null, "manual_reason": null,
  "last_error": null, "last_screenshot": null,
  "caffeinate_pid": 456, "caffeinate_ok": true, "clock_offset_ms": 12, "clock_uncertainty_ms": 600,
  "reschedule": null, "highlight": null
}
```

- 脱敏后写入；不含密码/答案/OTP/代理密码/表单输入值。
- `missed_release_at` 保存最近一次错过的放号时刻；`late_recovered` 是本次运行布尔累计（另有 `releases` 明细可写日志，不强制进 status）。

---

## 5. 配置、凭据与探针门槛

### 5.1 `config.json`（600）

```json
{
  "account": {
    "username": "登录名",
    "security_answers": {"官网问题原文": "答案"}
  },
  "proxy": {
    "pass_mode": "base",
    "session": "per_run",
    "fixed_session": null,
    "country": "us",
    "lifetime_minutes": 180,
    "max_session_minutes": 150,
    "expected_ip": null
  },
  "profile_mode": null,
  "posts": ["上海"],
  "date_range": {"start": null, "end": null},
  "blacklist": [],
  "members": [{"surname_en": "LI", "given_name_en": "TEST"}],
  "time_prefs": {"parts": [], "ranges": []},
  "release_overrides": {},
  "reschedule": {
    "enabled": false,
    "current_appointment": null,
    "min_advance_days": null,
    "reschedules_remaining": null
  },
  "pacing": {
    "ready_lead_minutes": 15,
    "warmup_minutes": 5,
    "release_window_seconds": 30,
    "poll_interval_seconds": 300,
    "poll_jitter_seconds": 30,
    "only_in_release_window": false,
    "night_rest": {"enabled": true, "start": "23:00", "end": "07:00"},
    "jitter": true,
    "manual_start": false
  },
  "runtime": {
    "evidence_retention_days": 30,
    "alert_repeat_seconds": 30,
    "alert_max_repeats": 20,
    "window_on_exit": "close"
  }
}
```

### 5.2 `secrets.env`（600，KEY=VALUE，沿用 meiqian `load_env` 风格）

| Key | 说明 |
| --- | --- |
| `USVISA_PASSWORD` | 预约站登录密码 |
| `PROXY_SERVER` | 默认 `geo.iproyal.com:12321`（缺省即用默认值） |
| `PROXY_USER` / `IPROYAL_USER` | `pass_mode=base` 取 `PROXY_USER` 或 `IPROYAL_USER`（至少一个）；`assembled` 必须 `PROXY_USER` |
| `IPROYAL_PASS` | `pass_mode=base` 的基础密码 |
| `PROXY_PASS_MODE` | 可被 config `proxy.pass_mode` 覆盖；缺省 `base` |
| `PROXY_PASS` | `pass_mode=assembled` 的已拼接密码 |
| `PROXY_VIA_SOCKS` | 可选 `host:port` |
| `PROXY_EXPECTED_IP` | 可选；config `proxy.expected_ip` 优先 |

校验（`proxy.py`）：
- `server` 必须是 HTTP 代理 `host:port`（沿用 `read_proxy_config` 规则）；`PROXY_VIA_SOCKS` 格式校验。
- `pass_mode=base`：必须存在基础密码；`session=per_run` 时生成 `sid = "v3" + secrets.token_hex(5)`（小写字母数字），`fixed_session` 给定时用之。
- 拼接在内存中完成（不落盘、不写日志、不进异常信息）：
  `assembled = f"{base}_session-{sid}_country-{country}_lifetime-{lifetime_minutes}m"`（与 `check_iproyal.py:48-50` 格式一致；`country` 默认 `us`）。
- `lifetime_minutes` 整数 `1..180`；`max_session_minutes` 整数 `1..lifetime_minutes-5`。
- `expected_ip` 格式合法且静态网关（动态网关拒绝，沿用 meiqian `read_proxy_config` 的动态判定：`kdlfps.com`/`-period-` 用户）。
- 运行时计时的会话起点：**Relay 启动并完成第一次成功出口采样的时刻**记为 `session_started_wall/mono`（此时 IPRoyal 粘性会话开始计费/计时）。

### 5.3 探针归档门槛（`probes.py`）

用户人工执行探针后归档 `probes/P-<n>.json`（0600）：

```json
{
  "probe": "P-2",
  "completed_at": "2026-12-30T10:00:00+08:00",
  "account_fingerprint": "sha256:<16 hex>",
  "result": "verified | failed",
  "observations": { "...探针特定内容..." },
  "evidence": ["runs/.../screenshot.png"]
}
```

- `account_fingerprint = "sha256:" + sha256(username.strip().casefold().encode()).hexdigest()[:16]`。
- `load_probe(n)`：文件不存在/JSON 非法/`probe` 字段不等于 `P-{n}`/`completed_at` 无时区/指纹不匹配 → 视为未通过；`result != "verified"` → 未通过。
- 门槛（**不接受任何配置布尔绕过**）：
  - `posts` 长度 2 → 必须 `P-3` 通过。
  - `reschedule.enabled=true` → 必须 `P-2` 通过。
  - `profile_mode` 缺省 → 取 `P-1`（通过）的 `observations.recommended_profile_mode`（须为 `persistent|fresh`）；两者都无 → 自检失败提示"P-1 未完成，请显式配置 profile_mode"。
  - `P-4` 仅用于提示/记录（`login_gate_hints`，用于校准 OTP/验证码识别特征），不作为硬门槛；缺失时启动日志提示"P-4 未完成，登录门槛按内置特征识别"。

### 5.4 配置校验清单（`config.py:validate`，任一项失败→不打开浏览器退出）

1. 文件权限 600；JSON 可解析；必填项类型/格式。
2. `posts` 1~2 个，均在 `上海/北京/广州/沈阳/武汉`；2 个 → P-3。
3. `members` 至少 1 人，每人 `surname_en`、`given_name_en` 非空；生成 `names = ["SURNAME GIVEN", ...]`（同 `rules.py:30`，大写去首尾空白）。
4. 日期 `YYYY-MM-DD` 且 start ≤ end；黑名单日期合法；`time_prefs.parts ∈ {morning, afternoon}`；ranges `HH:MM-HH:MM` 且 lo ≤ hi。
5. `release_overrides` 每个城市用 `windows()` 正则解析；城市必须已配置或合法五城之一。
6. 夜间校验：`night_rest.enabled=true` 时，对配置的每个城市未来 8 天所有候选放号时刻 `r.at`，若闭区间 `[r.at - warmup, r.at + release_window]` 与夜间区间相交 → 拒绝（提示关闭夜间休息或调整放号时间/覆盖）。
7. 改签：`enabled=true` → P-2 通过；`current_appointment` 含 `post/date/time_slot/reference/members` 且与配置 `members`/`posts` 一致；`min_advance_days` 非负整数；`reschedules_remaining ≥ 1`（=0 直接拒绝"剩余改签次数为 0"）。
8. 代理与 `max_session_minutes` 边界；`profile_mode` 解析；`pacing` 数值范围（`ready_lead > warmup > 0`、`release_window ≥ 1`、`poll_interval ≥ 30`）。
9. 密码/安全答案/代理密码可解析（仅校验存在，不打印值）。

---

## 6. 启动自检与资源编排（`cli.py` + `main_loop.py:SELF_CHECK`）

顺序严格按需求 §6.2，**任何一步失败都不打开浏览器**，终端 + 通知（夜间静默规则见 §15.4），退出码 1：

1. 解析 CLI/配置/凭据 + 全部校验（§5.4）。
2. 若 `state.phase == "done"`：在任何资源启动前先提示"已确认预约，无需再次运行"并退出 0（需求 §11.3）。
3. 单实例：`single_writer(state/, "run.lock")` 非阻塞 flock；冲突 → 失败提示。
4. Chrome 可用性：定位 `/Applications/Google Chrome.app/Contents/MacOS/Google Chrome`（或 `shutil.which("Google Chrome")`）存在可执行。
5. 清理残留自有 Chrome（`locks.py`，逻辑移植 `browser_session.close_previous_chrome`）：
   - 只匹配命令行同时含 `--usvisa-v3` 标记与 `--user-data-dir=<workdir>/profiles/...` 或 `<workdir>/runs/.../profile` 的 Chrome 主进程；
   - 通过 `--remote-debugging-port` 连接并 `quit`，失败则 terminate；不触碰其他 Chrome；
   - **设计决策**：启动一律关闭残留自有 Chrome，不提供"附着复用"——旧进程的 Relay 端口已失效、旧粘性会话已过期，附着无法满足"同一固定出口"；持久登录态由 `profile_mode=persistent` 的磁盘 profile 承载。
6. profile 锁：`profile/SingletonLock`（symlink `hostname-pid`）存在且目标 pid 仍存活且命令行含本 profile → 失败"profile 已被占用"；pid 已死 → 删除陈旧 symlink 后继续。`fresh` 模式先清理遗留 `runs/*/profile` 中带本工具标记的残留进程/目录。
7. 启动防休眠 `caffeinate -dimsu -w <os.getpid()>`（`power.py`）：
   - 0.3 秒后 `proc.poll() is None` 且 `psutil.pid_exists` → `caffeinate_ok=true`，尽力执行 `pmset -g assertions` 记录结果（不作为硬条件，进程存活即断言存在）；否则自检失败。
   - 主进程退出 `finally` 中 terminate 子进程；`-w` 保证主进程崩溃时子进程自行退出。
8. 启动 Relay（`relay.py`，`lease_until = None` 先不设租约，或用 `session_start + lifetime_minutes` 在首次采样后覆盖；实现为首次采样成功后重建/设置租约，见 §7.3）→ 绑定 `127.0.0.1:0`。
9. 代理出口自检（`egress.startup_check`）：
   - 经 Relay 采样 `https://www.cloudflare.com/cdn-cgi/trace` 两次，间隔 ≥1.0 秒（monotonic），**单次**墙钟耗时必须 ≤10 秒且请求 `timeout=(5,10)`、`allow_redirects=False`；
   - 任意一次失败/超时 → 自检失败，`relay.stop()`，退出；
   - 两次 IP 不一致 → 失败；
   - `expected_ip` 存在且不等于采样 IP → 失败；
   - 否则 `initial_egress_ip = first, expected_egress_ip = expected_ip or first`，记录 `egress_country`；`egress_country` 与配置 `country` 不一致只警告并记录（IPRoyal 国家参数尽力而为，打印供核对）；
   - 采样响应同时返回 `Date` 头，交给 `clock.estimate_from_sample()`（见 §6.10）。
10. 时钟偏移估算（`clock.py`）：
    - 主路径：用第 9 步两次采样响应中的 HTTP `Date` 头。对每次采样记录 `(t0, t1)`（本地 `time.time()`）与 `Date`（UTC 秒级）：`server_epoch = Date + 0.5 + (t1 - t0)/2`（补偿秒级截断中点与半 RTT），`offset = server_epoch - t1`，`uncertainty = 0.5 + (t1 - t0)/2`；取 uncertainty 较小的一次。
    - 兜底：两次响应均无可用 `Date` → 执行 `/usr/sbin/sntp -t 2 time.apple.com` 解析偏移（仅校时用途，不访问预约站）。
    - 两条路径都失败 → 自检失败"无法完成时钟偏移估算"，退出；
    - `|offset| > 2.0s` → 提示并记录 `clock_offset_ms/clock_uncertainty_ms`（不阻断）；锚定 `(mono_recv, server_epoch)` 供 `Clock.now()` 全程使用（见 §6.10）。
    - 启动不发起任何 SignIn/官网请求（需求 §5.2）。

### 6.10 时钟实现（`clock.py`）

```python
class Clock:
    def now(self) -> datetime:   # 带时区 Asia/Shanghai，基于单调时钟 + 最近服务器锚点
        return datetime.fromtimestamp(self._anchor_server + (monotonic() - self._anchor_mono), tz=timezone.utc).astimezone(CHINA)
    def mono(self) -> float: ...
    def apply_egress_sample(self, sample): ...  # 有 Date 头则刷新锚点；每 ≥15 分钟记录一次 offset 复测
```

- 等待/放号/夜间/窗口判定全部用 `clock.now()`；持续时间（60s 采样、85s 新鲜度、30s 消息重复、60s 核对/改版看门狗、页面超时）一律用 `time.monotonic()`。
- 运行中：EgressMonitor 每次成功采样若带 `Date` 头就刷新锚点（无额外请求，同时满足"每 15 分钟复测"——日志每 15 分钟打印一次 offset）；若连续 15 分钟没有任何带 `Date` 的样本，则下一次 tick 由主循环记录 `clock_uncertain` 警告（不失败，继续用最近锚点+单调时钟）。
- 本地墙钟跳变不影响 `now()`（不直接读 `time.time()` 做调度），不修改系统时钟。

---

## 7. 代理 Relay 与出口监控

### 7.1 Relay（移植 `V2/verify_browser_wall/relay.py`，原样保留协议行为）

- `Relay(host, port, user, password, via_socks=None, lease_until=None)`；`start(port=0)` 绑定 127.0.0.1 返回端口；`stop()` 关闭监听与所有活动连接；`lease_until` 到点自动 `stop()`。
- V3 不使用 `set_upstream`（**单次运行内不换 session/IP**）。
- `relay.stop()` 是唯一的出口切断手段；进程内任何路径都不会在 Relay 停止后直连（Chrome 只配置 `--proxy-server=http://127.0.0.1:<port>`，无直连回退；`requests` 诊断请求只走该本地端口）。

### 7.2 出口采样函数（`egress.py`）

```python
@dataclass(frozen=True)
class EgressSample:
    ok: bool; ip: str|None; country: str|None; date_header: float|None
    started_mono: float; received_mono: float; elapsed_s: float; error: str|None

def probe_egress(port: int) -> EgressSample
```

- 用独立 `requests.Session`（`trust_env=False`），`GET https://www.cloudflare.com/cdn-cgi/trace`，`proxies={"https": f"http://127.0.0.1:{port}"}`，`timeout=(5,10)`，`allow_redirects=False`；解析 `ip=`/`loc=`（同 `browser_session.lookup_egress`）；记录 `Date` 头（`email.utils.parsedate_to_datetime`）。
- 若 `elapsed_s > 10.0` 视为失败（满足"单次耗时 ≤10 秒"）。

### 7.3 EgressMonitor 线程（`egress.py` + `state.py`）

```
启动后：first sample → sleep 到间隔≥1.0s → second sample → 判定（§6.9）
运行中循环：
  every PROBE_INTERVAL=60s (monotonic): sample = probe_egress(port)
  - 成功: 更新 ip/country/checked_at、valid_until_mono = received_mono + 85
          if ip != expected_egress_ip: 置 breaker(mismatch) 并 relay.stop()
          clock.apply_egress_sample(sample)
  - 失败: 不延长 valid_until；记录 error（若之后 valid_until 到期仍未成功 → stale）
  独立看守（每 ≤0.5s）：now_mono > valid_until_mono 或 relay 已停止/lease 到期
          → 置 breaker(stale) 并 relay.stop()
```

- 常量沿用 `egress_health.py:10-11`：`PROBE_INTERVAL=60`、`PROBE_MAX_AGE=85`（= 60 + 25 秒宽限）。
- 启动自检成功后把 Relay 的 `lease_until` 设为 `session_start + lifetime_minutes`（在 Relay 上通过 `set_upstream` 同参更新或构造时传入绝对时间；保留 meiqian `_expire` 的到点自停能力作为兜底），`session_start` 为第一次成功采样时刻。
- 夜间休息/暂停期间监控线程照常工作；一旦 stale/mismatch，无论主循环在什么状态都立即 `relay.stop()`，并在下一 tick 进入 `PAUSED(egress)`（见 §14）。
- 新鲜度口径：**只有最近一次成功且 IP 一致的采样时间 + 85 秒内才允许任何页面操作**；每次页面动作前主循环检查 `egress_fresh()`，不新鲜立即暂停（即使看守线程尚未置位）。
- 启动两次采样任一失败按需求直接退出，不做 `lookup_egress_retry` 式重试。

---

## 8. 可见 Chrome、首屏分类与页面访问守卫

### 8.1 启动（`browser.py`，改造自 `browser_session.open_chrome` + `portal_browser.owned_browser`）

```python
ALLOWED_NAV_HOSTS = {"www.usvisascheduling.com", "usvisascheduling.com", "atlasauth.b2clogin.com"}
SIGNIN_URL = "https://www.usvisascheduling.com/zh-CN/SignIn"
PORTAL_HOME = "https://www.usvisascheduling.com/zh-CN/"
CALENDAR_URL = "https://www.usvisascheduling.com/zh-CN/schedule/"
OWNER_FLAG = "--usvisa-v3"
```

- `ChromiumOptions(read_file=False)`：
  - `set_local_port(<随机空闲端口>)`、`set_user_data_path(profile)`；
  - `set_proxy(f"http://127.0.0.1:{relay.port}")`（**关键新接线**：meiqian `V2/booking/worker.py` 当前未传代理，V3 必须显式注入）；
  - 参数：`--usvisa-v3`、`--window-size=1440,900`、`--lang=zh-CN`、`--no-first-run`、`--disable-background-networking`、`--disable-component-update`、`--disable-sync`、`--disable-breakpad`；
  - 不传 headless；`set_load_mode("none")`；`set_timeouts(page_load=20, script=5)`；禁用密码保存 pref。
- `profile_mode=persistent` → `<workdir>/profiles/persistent`（0700，保留登录态）；`fresh` → `runs/<ts>/profile`（0700，退出后删除，崩溃遗留下次启动清理）。
- 启动后记录 `chrome_pid`；退出时按 `runtime.window_on_exit`：`close`（默认，`page.quit(timeout=3)`）/ `keep`（保留窗口，下次启动按 §6.5 清理）。

### 8.2 页面封装（`browser.py: Page`）

- `get(url, timeout=20)`：先经 `assert_nav_allowed(url)`；`page.get(url, retry=0, timeout=timeout)`；任何异常/超时向上抛 `PageNetworkError`。
- `run_js(script, action, params, timeout=5)`：捕获上下文丢失/超时返回 `None`，不记录 `params`（可能含安全答案）。
- `screenshot(full=False)`、`page_text()`、`url()`、`title()`、`bring_to_front()`（CDP `Page.bringToFront`，移植 `manual_verification.bring_to_front`）。
- **白名单守卫**：工具主动导航只允许 `ALLOWED_NAV_HOSTS`（及 egress 诊断经 Relay 访问 `www.cloudflare.com/cdn-cgi/trace`）。每次页面观测取当前顶层 URL：若 `scheme != https` 或 host 不在 `ALLOWED_NAV_HOSTS`（`chrome-error://` 除外，由分类器判 network_error）→ 暂停"页面离开白名单域名"。官网页面自身加载的第一方/CDN/CF 挑战子资源经同一代理自然加载，不属于工具导航；工具绝不导航到 CEAC/DS-160 等其他站点。

### 8.3 渲染页分类（`gates.py`，移植 `site_check.PAGE_SNAPSHOT` + `classify_page`）

- 复用 `V2/verify_browser_wall/site_check.py` 的 `PAGE_SNAPSHOT`、`classify_page`、状态集合：
  `network_error / loading / unobserved / blocked / challenge / site_error / ready`（以及 `page_kind`：`sign_in / signed_in / payment_options / ...`）。
- `observe_page(page) -> Result`：`run_js(PAGE_SNAPSHOT, timeout=5)` → `classify_page(...)`；`nav_count` 用于判断页面是否刚导航。
- `wait_page(page, predicate, timeout=20)`：每 0.25 秒观察一次（不刷新），返回分类结果或 `timeout`。

### 8.4 首屏过墙分类（状态 `FIRST_SCREEN`）

1. 用同一 Relay 拉起可见 Chrome → `page.get(SIGNIN_URL, timeout=20)`（渲染页分类器等待就绪，上限 20 秒；期间不重复刷新）。
2. 分类结果处理表：

| classify 状态 | 动作 |
| --- | --- |
| `ready`（sign_in / signed_in） | 进入 `LOGIN`（已登录态则直接走首页核对） |
| `challenge` | 进入 `MANUAL_WAIT(reason=first_screen_challenge)`：置前 + 强提醒，循环观察直到离开 challenge；离开后若 `ready` → `LOGIN`；若 `blocked`/`network_error` → 按下行处理 |
| `blocked` | 关闭窗口、`relay.stop()`、通知"首屏被拒，可能 IP 信誉/会话问题，请换 session 或供应商重试"、退出码 1 |
| `network_error` | 关闭窗口、`relay.stop()`、通知、退出码 1 |
| `site_error` / `unobserved` / 超时 `timeout` | 按下行"失败"处理：关闭窗口、`relay.stop()`、通知、退出码 1（不做重试刷新） |

---

## 9. 登录状态机与人工验证

### 9.1 `login.js`（新写，字段级参考 `b2c.py` 与 `portal.js`，**不含任何自动打码/自动过 CF/自动换 IP**）

单一脚本，`run_js(login.js, action, data, timeout=5)`，`action ∈ {inspect, fill_credentials, submit_kba, submit_terms}`。`inspect` 返回：

```json
{"kind": "cf_challenge|blocked|atlas_captcha|email_otp|login_form|kba|terms|password_change|home|schedule|loading|unknown",
 "url": "...", "title": "...",
 "login_form_ready": true, "prefilled": {"username": "非空?是否与配置一致在 Python 侧判断"},
 "captcha": {"input": "#...", "img": "#..."},
 "otp": {"present": true, "evidence": "..."},
 "kba": [{"n": "1", "q": "问题原文", "value": ""}],
 "terms": {"checkboxes": ["#terms-conditions-confirmation", "#confidentiality-agreement"], "submit": "#submit-agreement", "enabled": false},
 "kba_error": "检测到 Answers did not match / 答案不匹配 文案",
 "error_text": "页面可见错误提示（用于登录被拒判定）",
 "missing": 0}
```

识别规则（按优先级）：
1. `blocked`：复用 `site_check` 的 `BLOCK_MESSAGES`/HTTP 403/429/1020/1015 分类结论（由 `gates` 先行判定，`login.js` 再兜底标题/正文）。
2. `cf_challenge`：标题/正文命中 `CHALLENGE_MESSAGES`，或可见 `iframe[src*="challenges.cloudflare.com"]`、`#challenge-running/#cf-challenge-running/#challenge-stage`。
3. `atlas_captcha`：页面可见验证码输入框（移植 `b2c.py:_CAPTCHA_JS` 的定位逻辑：`input` 的 id/name/placeholder 含 `captcha|验证码`）或验证码图片（`img` 的 id/src/alt/class 含 `captcha` 或 `data:image`）。
4. `email_otp`：atlas 登录域/官网域上出现验证码输入（id/name 匹配 `email_ver_input|otc|otp|verificationcode`，或页面文案含 `输入验证码|verification code|We've sent a code|已发送验证码` 且不存在 `#password` 与 `#kba*_response`）。P-4 的 `login_gate_hints.otp` 可在实现后追加选择器。
5. `kba`：可见 `p[id^=kbq]`（同 `_login_kba_present`）。
6. `terms`：路径/URL 含 `TermsAndConditions` 且可见 `#submit-agreement`（同 `b2c._terms_page`）。
7. `login_form`：`#signInName` + `#password` + `#continue` 可见可用且无验证码/OTP/挑战（`form_ready` 口径同 `site_check.PAGE_SNAPSHOT`）。
8. `password_change`：URL/页面出现 `#newPassword`（非本工具流程）→ 暂停。
9. `home`：官网首页（有 `开始申请/继续申请/continue application` 或有 signout）；`schedule`：`/schedule` 页；`loading`/`unknown`：等待。

### 9.2 账号/安全答案匹配（`login.py`）

```python
def normalize_question(q: str) -> str:
    return q.strip().rstrip("?？").strip().casefold()

def match_kba_answer(qa_map: dict[str,str], q_text: str) -> str | None:
    norm_map: dict[str, set[str]] = {}
    for q, a in qa_map.items():
        if not a: continue
        norm_map.setdefault(normalize_question(q), set()).add(a)
    key = normalize_question(q_text)
    if key in norm_map:
        answers = norm_map[key]
        return next(iter(answers)) if len(answers) == 1 else None      # 精确相等优先
    hits = [(nq, a) for nq, answers in norm_map.items() if answers
            for a in answers if nq and (nq in key or key in nq)]
    if len(hits) != 1:                                                # 0 或多命中 → 暂停
        return None
    return hits[0][1]
```

- **禁止** `_match_kba_answer` 的单答案兜底：即使答案表所有值相同，也只走上述规范化精确/唯一包含匹配；未命中返回 `None`。
- 页面已有非空输入值且与配置/匹配答案不一致 → 返回 `mismatch` → 暂停，**绝不覆盖**（凭据字段 `#signInName/#password` 同规则，参考 `portal.js:147-149`）。

### 9.3 登录流程（状态 `LOGIN`，主循环驱动，非阻塞）

入口：处于 SignIn/B2C 域或官网首页。

1. `inspect`：
   - `home/schedule`（已登录，signout 可见）→ 登录完成，转 `RECOVERY`。
   - `blocked` → 熔断暂停（§14）。
   - `cf_challenge` → `MANUAL_WAIT(reason=cf_challenge)`；恢复条件：`inspect.kind` 不再是 `cf_challenge`（变 `login_form/kba/terms/otp/home/schedule/...`），恢复后**不重放任何点击**，直接按新 kind 继续。
   - `atlas_captcha` → `MANUAL_WAIT(reason=atlas_captcha)`：若登录表单可填且为空/匹配，可先填账号密码（不点提交）；提示人工在窗口输入验证码并点登录；恢复条件：页面离开 captcha 状态（进入 kba/otp/terms/home/login_form 报错）。人工在窗口内点击不需要程序补点；离开后按新 kind 继续。
   - `email_otp` → `MANUAL_WAIT(reason=email_otp)`：不点击"发送验证码"、不输入，提示人工在窗口完成整个邮箱验证步骤；恢复条件：kind 离开 `email_otp`。
   - `login_form`：
     - 若 `#signInName/#password` 预填内容与配置不一致 → 暂停（`MISMATCH`）。
     - 否则 `fill_credentials`（只填不提交时？）→ 实际上 `fill_credentials` 一次完成：填 `#signInName`、`#password` → 若此时检测到 captcha（延迟渲染）→ 不点提交，转 `MANUAL_WAIT(atlas_captcha)`；否则点击 `#continue` 一次，记录 `login_submitted_at`，进入 `LOGIN_WAIT`（轮询 `inspect` ≤30 秒）。
     - 若 login page 出现 `error_text`（验证码错/账密错）→ 暂停（不自动重试账密，避免试错烧 IP）。
   - `kba`：
     - 逐题 `match_kba_answer`；任一题返回 `None` 或页面已有不同值 → 暂停（显示题目前 40 字，不显示答案）。
     - 全部匹配 → `submit_kba` 一次填全部 `#kba{n}_response` 并点击 `#continue` 一次 → `LOGIN_WAIT`。
     - 之后 `inspect` 若出现 `kba_error`（Answers did not match / 重抽题）→ 暂停（按需求 §9 不空转重试，不移植 b2c 的 3 轮重试）。
   - `terms`（首次登录条款页）：`submit_terms` 使用**真实 CDP 点击**（沿用 `b2c.handle_terms` 的坑：Power Pages 只认真实鼠标事件，JS `click()` 被忽略）：逐个点击 `#terms-conditions-confirmation`、`#confidentiality-agreement` 并用 CDP/JS 回读 `checked`（最多 3 次，失败可 JS 设值补发事件兜底）→ 等 `#submit-agreement` 可用（≤15 秒）→ 点击提交；若始终不可用或未离开条款页（≤20 秒）→ 暂停。**删除 b2c 条款里的 `ensure_passed`/`NET_HEAL` 分支**：条款提交后出现挑战页 → 转 `MANUAL_WAIT(cf_challenge)`。
   - `loading/unknown` → 继续等待（`LOGIN_WAIT` 有总时限 45 秒，超时 → 暂停并保存证据；不会死循环）。
2. 登录成功（`home/schedule`）→ 记录 `route` 待日历页确认（`RECOVERY` 阶段通过日历页拿到实际 route）。
3. **登录掉线重试**（运行期 `WATCH` 中刷新后发现登录页）：
   - `login_retry_used` 初始 False，每次成功读到日历/空日历后重置 False。
   - 掉线页面 `inspect.kind == login_form` 且无 captcha/OTP/挑战、登录表单字段为空或与配置一致、且 `login_retry_used == False` → 置 `login_retry_used=True`，走一次正常登录流程；
   - 否则（有 captcha/OTP/挑战、字段冲突、或已重试过）→ 暂停/人工处理（有 captcha/OTP/挑战走 `MANUAL_WAIT`，字段冲突直接暂停）。

静态红线（由测试强制，见 §19）：V3 源码中不得出现 `_captcha_solver`、`solve_image`、`ensure_passed`、`_challenge_guard`、`NET_HEAL`、`turnstilePatch`；登录脚本不对验证码/挑战 iframe 做任何点击/输入。

### 9.4 人工验证门（`manual.py`，状态 `MANUAL_WAIT`）

- 进入：`bring_to_front()` + `alerts.raise_event(event_id, level="strong", message, repeat=True)`；记 `manual_since/manual_reason`。
- 每 tick（0.5s）重新 `inspect`/分类，按进入时的 `resume_when(kind)` 判定恢复（如 cf_challenge 离开、captcha 离开、otp 离开、first_screen challenge 变 ready）。
- 恢复：`alerts.resolve_event(event_id)`，清 `manual_since`，转回对应状态；**不重放已提交动作**。
- 人工暂停期间：预算/硬上限/夜间/出口看守继续生效；软件不推进轮询节奏（§10.7 恢复规则）。
- 任何人工验证都不会自动勾选、点击、打码或输入 OTP。

---

## 10. 守候调度器（`scheduler.py` / `releases.py` / `budget.py`）

### 10.1 常量与覆盖（移植 `V2/booking/release.py`）

- `WEEKLY`（`release.py:9-10`）：上海 `(0,15,0)`；北京 `(3,11,0)`；广州 `(1,10,0),(2,9,30)`；沈阳 `(3,12,0)`；武汉 `(3,16,0)`。
- 默认 `warmup=5m`、`window=30s`、`ready_lead=15m`、`regular=300s±30s`（配置可改，夜间校验用配置值）。
- `next_release(post, now, override)`：直接移植 `release.py:42-56` 语义（`override` 非空则替换内置）。
- 时区：`CHINA = ZoneInfo("Asia/Shanghai")`。

### 10.2 双领馆调度（`posts` 长度 2 且 P-3 通过才可达）

状态：`rotation_index=0`（按配置顺序）。每个 tick 计算：

```
approaching = [p for p in posts if exists release r of p: r.at - ready_lead <= now < r.end]
if approaching:
    target = min(approaching, key=(r.at, posts.index(p)))   # 固定到下一个即将放号领馆
    fixed_until = target_release.end
else:
    target = posts[rotation_index % len(posts)]              # 无临近放号：A/B 轮转
```

- 轮转推进：每完成一次"普通低频刷新周期"（非临近放号的 regular refresh）后 `rotation_index += 1`；临近放号固定期间不轮转；窗口结束后第一个周期恢复轮转（此时可能恰好轮到另一个领馆）。
- 快速读页期 `[r.at, r.end)` 内只查当前已加载领馆、**绝不切换**；切换只发生在某个刷新周期开始时（normal/warmup/release 刷新）：若页面当前选中的 post 不是 `target` 且下拉可选到 `target` → 执行 `calendar.js select_post`（点击/变更触发官网重载，作为本次刷新请求，不叠加 `page.get`）；否则 `page.get(CALENDAR_URL)`；刷新后等待并重新核对团体/领馆。两次切换间隔 ≥ 一个完整刷新间隔（5 分钟）由"每周期最多一次刷新"天然保证。
- 改选 post 若探针 P-3 观察到会改动申请资料 → 需求规定必须放弃双领馆；`reschedule` 场景只允许单领馆（配置校验拒绝组合）。
- 单领馆时 `target` 恒为该领馆，无切换动作。

### 10.3 刷新计划（核心算法）

每 tick 维护（内存 + 写日志）：

- `last_refresh_mono`、`next_regular_due_mono`（= 上次刷新 + 300 ± jitter，jitter ∈ [-30,+30] 秒；`jitter=false` 时 0）；
- 对每个 `(post, release.at)`：`ready_done`、`warmup_done`、`release_refresh_done`、`late_recovered`、`missed`；
- `late_recovered_used_at`（最近一次 `late_recovered` 刷新对应的 release.at）。

`due_action(now_mono, now_wall)` 返回下一个要做的动作（按优先级）：

1. 若 `target` 对应的 `r` 满足 `r.at <= now < r.end`：
   - `release_refresh_done(r.at)==False` → `release_refresh`（放号时刻刷新，**仅 `now >= r.at` 才触发，提前抢跑禁止**）；
   - 否则 → `fast_read`（本地读页，不刷新）直到 `r.end`。
2. 若 `target` 有 `r` 且 `now < r.at`：
   - `now >= r.at - ready_lead` 且 `ready_done(r.at)==False` → 先执行一次就位检查（**纯本地**，不刷新，见 §10.4），随后继续本表；
   - `now >= r.at - warmup 且 warmup_done(r.at)==False` → `warmup_refresh`（一次）；
   - 否则若 `r.at - warmup <= now < r.at`（预热已做）→ 下一刷新时间 = `r.at`（**抑制普通轮询**，保证预热与放号之间不出现额外刷新）；
   - 否则若 `now < r.at - warmup` → 普通轮询 `next_regular_due` 可正常执行（若加抖动后落到 `>= r.at - warmup` 则顺延到预热时刻，不提前/不重复）；
3. 否则（无临近放号）：
   - 夜间休息或 `only_in_release_window=true` → 不安排普通刷新；
   - 否则 `next_regular_due` 到点 → `regular_refresh`。

补充规则：
- **启动后先读一次当前页**（不先刷新）：进入 `WATCH` 时立即 `inspect`，按结果筛选/处理；视作 `last_refresh_mono=now`，之后按普通节奏排下一次。
- **放号时刻精度**：主循环等待时用 `min(remaining_to_due, tick_cap)` 驱动 `Event.wait`；临近 `r.at` 时 tick_cap 自动降为 0.1 秒（`|r.at-now| ≤ 2s`），保证 `now >= r.at` 后 ≤0.2 秒内完成刷新。
- **快速读页期**：`[r.at, r.end)` 内只调用 `calendar.js inspect`（本地 DOM 读），间隔 `random.uniform(0.2, 0.5)` 秒（落在需求 0.2~1s 内；`jitter=false` 时 0.2s）。不做 `page.get`，不做 `open_calendar`，不切换 post；唯二允许的站点请求是选日期/选时段/提交点击本身，以及 §10.7 的 1 次 `late_recovered` 刷新。
- 预热/放号刷新均是一次 `page.get(CALENDAR_URL, retry=0, timeout=20)`（双领馆且页面不在 target 时改为 `select_post`，见 §10.2）；失败（超时/异常/分类 network_error）→ **单次即暂停**（需求 §9），不重试。
- 厂方页面错误以 `gates` 分类为准：刷新后 `observe_page` 若为 `network_error/blocked/site_error/timeout` → 直接熔断暂停，不进入本地读页。
- 刷新动作统一写结构化日志 `events.jsonl`：`{action:"warmup_refresh|release_refresh|regular_refresh|select_post|late_recovered", at, post, release_at}`，用于验收 #12/#14 证明"无额外刷新"。

### 10.4 就位检查（`READY_CHECK`）

- 触发：启动进入 `WATCH` 时一次；每个临近放号 `r.at - ready_lead` 首次到达时一次（每 `r.at` 一次）；夜间休息结束（07:00 首次 tick）一次。
- 动作（**不发新刷新请求**）：`inspect`/`observe` 当前页 + 检查 `egress_fresh()` + 检查登录态：
  - 出口不新鲜/断连 → 已由出口熔断接管；
  - 页面为 challenge → 转 `MANUAL_WAIT`（提前触发人工，不等 T-5）；
  - 页面为登录页/登录掉线 → 按 §9.3 登录（或掉线重试规则）；
  - 页面为 home/非日历 → 走 `open_calendar` 导航回日历（导航属恢复而非"刷新"；仅当当前页不在日历页时发生一次）；
  - 页面为 calendar/empty/confirmation/choose_post 等 → 就绪（`ready_check` 记日志与状态）。
- 验收 #11：构造 T-15 时页面为 challenge/登录页 → 立即进入 `MANUAL_WAIT`/登录，不等到 T-5。

### 10.5 夜间休息

- 判定：`in_night(now_wall)`，支持跨午夜（默认 `[23:00, 07:00)`）；`enabled=false` 时恒 False。
- 行为：不执行 `regular_refresh`、不刷新页面、所有提醒静默（§15.4）；主循环仍以 ≤1s tick（`Event.wait` 可等待到下一个边界，但任何出口/停止事件立即唤醒）；Relay + EgressMonitor 60s 采样照常运行；遇到出口异常立即 `relay.stop()` 并记录（静默），07:00 汇总告警。
- 优先级与边界：配置校验已拒绝 `[r.at-warmup, r.at+window]` 落入夜间，因此夜间内不会出现放号/预热刷新；就位检查若落在夜间（如放号 07:05，T-15=06:50）仍按 §10.3 执行（纯本地不刷新），发现需人工则保持 `MANUAL_WAIT`/记录，**声音延后到 07:00 首次 tick 触发**。07:00 后首个 tick：结束夜间状态、执行一次就位检查、发送夜间汇总提醒（静默期间记录的异常/manual 待处理）。
- 夜间不发声对所有事件生效（含夜间启动后进入人工验证/自检失败：仅系统通知静默 + 终端日志 + 窗口置前，07:00 补声）。`runtime.night_silent` 不单设开关，按需求"可由配置调整夜间时段本身"。

### 10.6 会话预算与 lifetime 硬上限（`budget.py`）

- 起点：`session_start_mono` = 首次成功出口采样时刻；`budget_expires_mono = session_start_mono + max_session_minutes*60`；`hard_cap_mono = session_start_mono + (lifetime_minutes - 5)*60`。
- 每 tick 判定（墙钟/单调等价，不受暂停/夜间冻结）：

```
if now_mono >= hard_cap_mono:
    stop_now(reason="session_hard_cap", alert="critical")      # 硬上限先到立即停机
if now_mono >= budget_expires_mono:
    expiry_wall = session_start_wall + max_session_minutes*60
    r = release of target post such that r.at - ready_lead <= expiry_wall <= r.end
    if r is not None:
        extend_until = min(release_end_mono(r), hard_cap_mono)
        if now_mono < extend_until:
            allowed = True     # 允许完成本次窗口
        else:
            stop_now(reason="session_budget", alert="strong")
    else:
        stop_now(reason="session_budget", alert="strong")
```

- 扩展期内：只做本次窗口的预热/放号/快速读页/就位与必要的提交核对；不安排新的普通轮询；窗口结束 `r.end`（或硬上限）立即停机，即使正在 `MANUAL_WAIT`/`PAUSED` 也执行（人工恢复后若已过 `r.end` → 直接停机）。
- 停机动作（`stop_now`）：停止一切页面操作 → 保存状态/证据 → `alerts(critical/strong, "会话预算到期/硬上限，需要换新会话重启")` → 关闭 Chrome（`window_on_exit`）→ `relay.stop()` → `caffeinate` 退出 → 写 `state.phase="paused"`（非 done）→ 退出码 1。
- 预算触发不自动换 session（需求 §3.2）。

### 10.7 人工验证/暂停跨放号（恢复判定）

暂停/人工等待期间不推进轮询计划；`r.at`、预算、硬上限、夜间判定按绝对时钟继续。恢复（离开 `MANUAL_WAIT`/`PAUSED` 且恢复检查通过）时用 `now = clock.now()` 计算：

```
for target post 的最近一个 release r（满足 r.at - ready_lead <= now 或 已过去）:
    if r.at <= now < r.end and not release_refresh_done(r.at):
        if late_recovered_used_at != r.at:          # 恰好 1 次
            late_recovered_used_at = r.at
            late_recovered_at = r.at; late_recovered = True
            refresh_once(CALENDAR_URL, kind="late_recovered")   # 唯一允许的窗口内额外刷新
            release_refresh_done(r.at) = True
            if 刷新失败/超时: 单次暂停（不二次刷新；late_recovered_used_at 已置位）
            elif 仍在 [r.at, r.end): 进入 fast_read 本地读页
    elif r.at + window <= now and not release_refresh_done(r.at) and not missed(r.at):
        missed_release_at = r.at; 强提醒"将错过 r.at 放号窗口（当前 HH:MM:SS）"
        missed(r.at) = True; 不补刷；按普通节奏重新计算下一次放号
```

- 若暂停发生在放号前并跨过整个窗口：上表 `r.at + window <= now` 分支记 `missed_release_at`，不刷新。
- 若暂停发生在放号后刷新已做、快速读页期内被验证打断（`release_refresh_done=True`）：恢复时若仍在窗口内直接回本地读页，不触发 `late_recovered`；若已过窗口按普通节奏继续（不记 missed，因为刷新已发生）。
- 恢复后若存在未决 `pending_intent` → **优先进入只读核对**（§12.5），不回到筛选。

---

## 11. 筛选与命中（`filter.py`）

### 11.1 规则对象（`rules.py` 移植 + 扩展）

```python
@dataclass(frozen=True)
class Rule:
    posts: tuple[str, ...]        # 中文名，配置顺序
    post: str                     # 当前 target（传给 calendar.js）
    names: tuple[str, ...]        # ["SURNAME GIVEN", ...] 大写去空白
    start: str; end: str          # YYYY-MM-DD 或 ""
    blacklist: frozenset[str]
    parts: tuple[str, ...]        # morning / afternoon
    ranges: tuple[tuple[str,str], ...]   # ("09:00","12:00")
    route: str                    # "auto" → 首次观测后固定为 interview|waiver
    route_verified: bool
    reschedule_max_date: str|None # current_date - min_advance_days（仅改签）
    highlight: dict|None          # 传给 calendar.js 重新贴高亮（§15.3）
```

### 11.2 选取算法

```python
def pick(sample, rule, now) -> Hit | None:
    # sample: calendar.js 的 calendar 结果（dates 已含所选日期；times 已剔除名额不足的时段）
    days = sorted(set(sample["dates"]))
    days = [d for d in days if valid_date(d, rule, now)]     # 见下
    if not days: return None
    day = days[0]                                            # 最早日期优先
    times = sorted(set(sample["times"]))
    times = [t for t in times if valid_time(day, t, rule, now)]
    if not times:
        if sample.get("date_only") and not rule.parts and not rule.ranges:
            return Hit(post=rule.post, date=day, time_slot="")   # 纯日期模式（同 worker.py:356-359）
        return None
    return Hit(post=rule.post, date=day, time_slot=times[0])     # 同一天最早时段优先
```

- `valid_date`：`date.fromisoformat(d)` 合法；`d >= now.date().isoformat()`；`start <= d <= end`（空则不限）；`d not in blacklist`；改签时 `d <= reschedule_max_date`。
- `valid_time`：`datetime.combine(day, time, CHINA) > now`（当天已过时段不算）；时段偏好过滤逻辑与 `rules.py:43-53` 一致：无偏好全通过；否则 `part in parts` 或存在 `lo <= "HH:MM" <= hi`；**只过滤，不按距离排序**。
- 成员核对：`calendar.js` 已把团体成员与 `rule.names` 做集合相等比较，不等返回 `wrong_group` → 暂停（不进入筛选）。
- 名额：`calendar.js` 仅在表头匹配 `剩余名额|可用名额|Available|Slots Available` 时比较 `Number(remaining) >= people.length`，不足的时段行被排除出 `times`；无该列时不做名额判断（不会因无列判满）。V3 对 `full` 的修正：仅当 `times` 为空且（有容量不足行或时段控件全部禁用）才 `full=true`；仍有可选时段时 `full=false`。
- 选领馆：一次只面对 `rule.post`（当前页面已切到 target），先命中先约；多领馆的轮转/固定由 `scheduler` 负责。

---

## 12. 自动提交、核对、成功收尾与崩溃恢复（`booker.py`）

### 12.1 命中处理时序（状态 `HIT → SUBMITTING → VERIFYING`）

1. `pick()` 命中 `hit`：
   - `alerts.raise_event("hit", "strong", f"命中：{hit.post} {hit.date} {hit.time_slot}，正在提交")`（需求 §10.1 触发事件"命中（即将提交）"）；
   - 设置 `rule.highlight = {"date": hit.date, "time_slot": hit.time_slot, "text": f"命中：{hit.post} {hit.date} {hit.time_slot or ''}，正在提交"}`，随后每次 `inspect` 自动贴高亮/提示条（§15.3）。
2. 选中（性能预算总计 ≤5 秒，逐步骤 `run_js timeout=5`）：
   - 若 `sample.selected_day != hit.date` → `inspect("choose_day", {"date": hit.date})`；在下一次 `inspect` 等 `selected_day == hit.date`（≤2 秒；页面变化/超时 → 回到 `WATCH` 重新筛选，未写意图）。
   - 若 `hit.time_slot` 非空且 `sample.selected_times != [hit.time_slot]` → `inspect("choose_time", {"date":hit.date,"time_slot":hit.time_slot})`；等 `selected_times == [hit.time_slot]` 且 `submit==True`（≤2 秒；失败/变化 → 回到 `WATCH`，未写意图）。
   - `date_only`：等同一日期二次确认（同 worker.py:356-359）。
3. **写意图**（必须先于点击，持久且 fsync）：
   ```python
   intent = {"id": uuid4().hex, "action": "book", "post": hit.post,
             "members": list(rule.names), "date": hit.date, "time_slot": hit.time_slot,
             "created_at": now_iso(), "criteria_fingerprint": fingerprint(rule), "run_id": run_id}
   state.set_pending_intent(intent)     # 原子+fsync；同时 status.state=SUBMITTING, intent_pending=true
   ```
   写意图失败（磁盘异常）→ 不点击，暂停报警。
4. **点击提交**：`result = inspect("submit", {"date": hit.date, "time_slot": hit.time_slot})`。
   - `result == {"kind":"clicked"}`：脚本确认点击前条件全部满足并已调用 `buttons[0].click()` → 进入 `VERIFYING`；
   - `result` 为 `changed`（或任何结构化"未点击"返回：`PRE_CLICK_STATES`，含 `calendar/empty/choose_post/wrong_group/post_missing/loading/access` 等）：脚本在点击前已返回 → 原子清除意图（`state.clear_pending_intent(intent.id)`），回 `WATCH` 继续筛选；**绝不在未清除意图的情况下回筛选**；
   - `result is None`（run_js 超时/上下文丢失/异常）或 `{"kind":"clicked"}` 之后任何异常：**可能已点击**，保留意图，立即进入只读 `VERIFYING`（不再点击）。
5. 提交后时间边界：点击时刻记 `submit_clicked_at_mono/wall`；校验预算/硬上限仍按 wall clock 生效（若恰在扩展窗口内允许完成核对到 min(r.end,hard_cap)；核对本身最多 60 秒）。

### 12.2 只读核对（状态 `VERIFYING`，上限 60 秒）

- 不变量：`pending_intent is not None` 期间**唯一允许的动作**是 `inspect` 与 `open_confirmation`（点击确认链接导航，只读）；任何代码路径不得调用 `submit`/`choose_day`/`choose_time`。
- 每 tick（1 秒）：
  1. `inspect`（带 route 规则）：
     - `kind == "confirmation"`：
       - 核对成功条件（全部满足）：`date == intent.date`、`time_slot == intent.time_slot`（date_only 允许空）、`post == intent.post`、`members` 集合等于 `rule.names`（脚本已校验）、`reference` 合法、`route` 与记录的 `rule.route` 一致（脚本 `route_mismatch` 会先返回）；
       - 满足 → `finalize_success(intent, sample)`；
       - 不满足（字段不一致）→ 暂停 `confirmation_mismatch`（保留意图，高优先提醒，不判成功）；
     - `kind == "unverified_confirmation"` → 暂停 `unverified_confirmation`（保留意图，不判成功，不重试提交）；
     - `kind in {"calendar","empty","access"}`：若 `kind=="access"` 且分类器显示登录页/挑战/blocked → 暂停（核对阶段不自动登录/不处理验证，人工接管）；否则调用 `inspect("open_confirmation")`（每秒最多 1 次）寻找确认页；
     - `blocked/network_error/challenge` → 按 §14 熔断（保留意图）；
     - 其他（loading/unknown/unrecognized）→ 继续等，直到 60 秒。
  2. `monotonic() - verify_started > 60` 且仍未确认 → 暂停 `submission_unclear`（保留意图；提示"提交结果不明，请人工核对官网；程序不会重复提交"）。
- 改签场景的核对扩展见 §13。

### 12.3 成功收尾（`finalize_success`）

1. 证据（先落盘再改状态）：
   - `confirmation.png`：`page.get_screenshot(as_bytes="png", full_page=True)`；
   - 再 `inspect()` 重新读取，与确认样本一致才继续（页面跳变则回核对循环/暂停）；
   - `confirmation.json`（确认样本字段：members/post/date/time/reference/route/url/checked_at）、`confirmation.txt`（确认页可见文本关键段）；
   - `status.json` 快照、`run.log` 已实时落盘。
2. 原子更新 `state.json`：
   - `phase="done"`, `done_at=now`, `official_booking={action,intent..., route, confirmed_at, evidence_dir}`, `pending_intent=None`；
   - 若 `action=="reschedule"`：**同一事务**里 `reschedule.current_appointment = 新预约`、`reschedule.reschedules_remaining -= 1`、追加 `history`。
3. 页面高亮条更新为"已确认预约"（`rule.highlight = {"text":"已确认预约 ...", kind:"success"}`，一次 `inspect` 贴条）。
4. 提醒：`alerts.raise_event("success", "critical", "预约成功：<post> <date> <time>，确认号 <ref>，请保存确认单（证据目录 runs/<ts>/）")`；重复直到回车/停机（停机即 resolve）。
5. 彻底停机：`status.state=DONE` → 关 Chrome（`window_on_exit`）→ `relay.stop()` → caffeinate 退出 → 退出码 0。**不再守候**。

### 12.4 崩溃/强杀恢复矩阵

| 崩溃时点 | 重启后行为 |
| --- | --- |
| 选日期/选时段后、写意图前 | 状态无意图 → 正常启动，进入守候重新筛选（重新选择，不直接点提交） |
| 写完意图、点击前 | 状态有 `pending_intent` → 进入只读核对：官网无确认/无预约 → 60 秒后暂停 `submission_unclear`（不重复点）；官网确认匹配意图 → 成功收尾 |
| 点击后响应丢失/进程被杀 | 同上：只读核对，匹配意图 → done；不匹配/不明 → 暂停 |
| 已确认成功但状态未写完 | 若意图仍在 → 只读核对确认页带意图匹配 → 成功收尾；若 `done` 已写入 → 直接提示已完成退出 |
| 启动核对时官网已有预约（非改签） | 匹配 `official_booking` 或 `pending_intent` → 成功收尾/done；来源不明 → 暂停，绝不提交/取消（需求 §6.4、§14.5 #24） |

### 12.5 恢复检查（`RECOVERY`，所有暂停恢复/重启都经过）

1. 若 `state.phase=="done"` → 提示并退出 0（启动最早期）。
2. 从登录完成后的官网首页/日历页执行只读现状核对（`calendar.js` 新增动作 `appointment_status`）：
   - 返回 `{kind:"confirmation", ...}`（当前页即确认页）或 `{kind:"has_confirmation_link"}`（点 `open_confirmation` 后解析）→ 得到现行预约 `existing`；
   - 返回 `{kind:"no_appointment"}`（页面为可识别 home/calendar 且页面无确认链接、无确认标题）→ 无现行预约；
   - 返回 `{kind:"indeterminate"}` 或读不到 → 暂停"无法确认官网现状"（绝不继续提交）。
3. 按模式判定：
   - 有 `pending_intent`：
     - `existing` 字段匹配意图（members/post/date/time；改签还需旧 reference 消失）→ 成功收尾（§12.3）；
     - `existing` 存在但不匹配意图 → 暂停 `confirmation_mismatch`（保留意图）；
     - 无 `existing` → 暂停 `submission_unclear`（保留意图，不重复点）；
   - 无 `pending_intent`，非改签：
     - `existing` 且匹配 `official_booking` → 标记 done，提示退出；
     - `existing` 但不匹配（来源不明）→ 暂停，绝不提交/取消；
     - 无 `existing` → 继续；
   - 无 `pending_intent`，改签：
     - 状态 bootstrap/双源校验通过后（§13.2），`existing` 必须等于 `reschedule.current_appointment`（post/date/time_slot/members/reference）→ 否则暂停；
   - 之后记录/确认实际 route（首次日历样本的 `route`），清除 `pending_intent` 相关临时状态，进入 `WATCH`（或 `WAITING_START`）。
4. 恢复检查只做 `inspect`/`open_confirmation`/`open_calendar` 导航，绝不提交或修改官网数据。

---

## 13. 改签（`reschedule.py`，仅 `reschedule.enabled=true` 且 `probes/P-2.json` 通过时可达）

### 13.1 适配器边界（等 P-2 校准真实官网）

真实官网改签入口/DOM/旧预约是否原子替换均未验证（需求 §2.2-4），设计为**接口 + 探针驱动适配**：

```python
class RescheduleAdapter(Protocol):
    def verify_current(self, page, rule, expected) -> bool | None      # 读取并核对当前预约；None=不确定
    def open_entry(self, page) -> None                                  # 从预约记录页进入"更改预约"（P-2 记录的入口）
    def submit_intent(self, page, intent, hit) -> dict                  # 走官网改签流程提交，返回 clicked/changed/changed_pre
    def read_old_reference_state(self, page, old_ref) -> "present|gone|unknown"
```

- `reschedule.py` 提供 `ProbeConfiguredAdapter`：行为参数（入口按钮文案/selector、确认页路径、旧 reference 检查页面）来自 `probes/P-2.json` 的 `observations.adapter` 字段；P-2 未完成时该适配器不实例化（配置校验已拒绝）。
- 离线测试用 `FakeRescheduleAdapter` 覆盖全部状态分支；真实适配器在 P-2 完成后补齐并人工低频验证。

### 13.2 状态双源（`state.reschedule`）

- 首次启用：若 `state.reschedule is None` → 写入配置的 `current_appointment`、`reschedules_remaining` 与 `bootstrap_from_config_at=now`；
- 之后每次启动（`state.phase != done`）：读状态与配置比对 `current_appointment`（post/date/time/reference）与 `reschedules_remaining`；不一致 → 暂停"配置与上次状态不一致，请人工确认采用哪个（不会静默回滚次数）"，不自动覆盖；
- 计数只在成功收尾的同一原子写中 `-1`；崩溃重启不会重复扣减。

### 13.3 改签筛选与提交

- 筛选追加约束：`new_date <= current_appointment.date - min_advance_days`（按日历日，只比日期忽略时段）；仍受日期范围/黑名单/时段偏好/名额/成员约束。
- `reschedules_remaining == 0` 由启动校验拒绝。
- 命中后（复用 §12.1 选中流程，入口换为适配器 `open_entry`）：
  1. 写意图（`action="reschedule"`, `previous_reference=state.reschedule.current_appointment.reference`），fsync；
  2. 提交前再次只读核对当前预约 reference 未变化（`verify_current`）→ 变化/不确定 → 暂停，清不确定态？**意图在核对前不得写入**：顺序调整为 ① 核对当前预约未变化 → ② 选中新日期/时段 → ③ 写意图 → ④ 提交；
  3. `submit_intent` 返回 clicked/None → `VERIFYING`（只读核对，≤60 秒）。
- 核对结果判定：
  - `new confirmation` 匹配意图（members/post/date/time/reference）且 `read_old_reference_state == "gone"` → 成功收尾（同事务更新 current_appointment、remaining−1、done）；
  - `old_reference_state == "gone"` 且新预约未确认（超时/`unverified_confirmation`/无确认）→ **最高级熔断** `reschedule_old_gone_new_unconfirmed`（critical，告警文案提示立即人工核对官网/必要时联系领馆；不自动重试、不判成功）；
  - 新确认匹配但旧 reference 仍存在（`present`）→ 暂停 `reschedule_old_still_present`（按探针真实语义再定，绝不自动取消）；
  - 其余不明确（旧仍在、新未确认；或无法读取）→ 暂停 `submission_unclear`，保留意图，人工核对。

---

## 14. 熔断、人工恢复与异常处理矩阵

### 14.1 状态与统一机制

- `PAUSED` 状态字段：`reason`、`level`（strong/critical）、`resume_policy`：
  - `MANUAL_WAIT`：页面自动恢复（challenge/captcha/OTP）→ 自动继续；
  - `ENTER_RECHECK`：暂停并提醒；人工在终端按回车 → 重新做只读恢复检查（§12.5）/状态相关只读核对，通过才继续；
  - `EXIT_ONLY`：暂停并提醒；人工按回车或 Ctrl+C → 保存状态、关闭资源、退出（需重启）。
- 触发熔断的统一动作：记录事件与证据（截图/页面文本/状态快照，尽力而为）→ `status.last_error` → `alerts` → 停止页面自动操作（保留窗口与现场）。出口类先 `relay.stop()`。
- **不自动重试**：没有任何异常路径会循环重试同一网络请求；`ENTER_RECHECK` 只有人工回车才重新只读核对。
- Ctrl+C / SIGTERM：主循环捕获 → 保存状态（不丢已写意图）→ 关闭资源（按 `window_on_exit`）→ 退出码 130/0。

### 14.2 异常→动作对照（对齐需求 §9 全表）

| 场景 | 判定来源 | resume_policy | 动作要点 |
| --- | --- | --- | --- |
| 配置/环境/代理自检失败、时钟无法估算、防休眠失败、profile 锁、单实例 | §6 | — | 不打开浏览器，退出 1 |
| 首屏 blocked / network_error / site_error / timeout | §8.4 | — | 关窗口 + relay.stop() + 提示换 session/供应商 + 退出 1 |
| 首屏 challenge | gates | MANUAL_WAIT | 置前+强提醒，人工完成后继续登录 |
| 运行期页面加载/刷新网络错误、超时（单次） | `PageNetworkError` / classify `network_error` | EXIT_ONLY | 立即暂停，不重试刷新；提示确认代理后重启并先核对官网状态 |
| 出口采样过期(>85s)/失败/IP 变化 | EgressMonitor | EXIT_ONLY | 立即 `relay.stop()` + 暂停；通知含新旧 IP/过期时长；重启换 session |
| 会话预算到期/硬上限 | budget | — | §10.6 立即停机（扩展窗口除外）+ 强提醒"换新会话重启" |
| Cloudflare/Turnstile 挑战 | gates/login.js | MANUAL_WAIT | 置前+强提醒；不自动点击；人工完成后继续，不重放提交 |
| atlasCaptcha | login.js | MANUAL_WAIT | 不自动打码；提示人工输入；恢复后继续 |
| KBA 未匹配/多命中/被拒/字段冲突 | login.py | EXIT_ONLY | 暂停不空转（不移植 3 轮重试）；提示补答案/人工处理后重启 |
| 邮箱 OTP | login.js | MANUAL_WAIT | 置前+强提醒；人工在窗口完成整个 OTP 步骤；检测离开后继续 |
| 登录掉线 | login.js | 见 §9.3 | 无验证/无 OTP/无冲突且未用过重试 → 自动重试 1 次；否则暂停/人工 |
| 账号/预填内容不符 | login.js | EXIT_ONLY | 暂停，绝不覆盖 |
| Access Denied / HTTP 401/403/429 / 限流 | gates/login.js/calendar | EXIT_ONLY | 立即暂停，不刷新重试；提示人工确认稍后重启 |
| 团体成员不符 `wrong_group` / 领馆缺失 `post_missing` / `route_mismatch` | calendar.js | EXIT_ONLY | 暂停，不自动继续 |
| 页面改版/无法识别日历 | 看门狗（连续 60 秒无进展） | ENTER_RECHECK | 暂停 + 截图/页面文本；人工检查页面后回车再核对 |
| 提交点击超时/结果不明 | booker | ENTER_RECHECK（只读） | 停点；只读核对 ≤60 秒；`unverified_confirmation`→暂停不判成功；`submission_unclear`→暂停保留意图；回车只重跑只读核对，永不重复提交 |
| 改签旧预约消失但新未确认 | booker/reschedule | EXIT_ONLY | **critical 最高级告警** + 停止一切自动操作 |
| 预约成功 | booker | — | 证据 → done → 强提醒 → 彻底停机（退出 0） |
| 人工暂停/主动停止（Ctrl+C） | 信号 | — | 保存状态（含意图）→ 按 `window_on_exit` → 退出 |

### 14.3 页面无法识别看门狗（60 秒）

- 仅在 `WATCH`/`VERIFYING` 中计算：以 `(state_kind, 关键结构摘要, len(skipped), len(observed_months), has_intent)` 作为 `progress_key`；每次 `inspect` 若 `progress_key` 变化则重置 `progress_since_mono`（移植 `worker.py:393-397` 思路）。
- 当 `kind` 为 `unrecognized_calendar` / `loading` / 连续 `None` 且 `monotonic()-progress_since_mono > 60` → 暂停 `ENTER_RECHECK` + 证据（`page-unrecognized.txt`、截图）。
- 人工等待、系统正常导航加载（≤20 秒）不计入看门狗；`access/confirmation/payment_gate` 不计入（由各自分支处理）。

### 14.4 冻结与墙钟

- 主循环每 tick 无条件执行 `global_guards()`：停止信号 → 硬上限/预算 → 出口熔断标志 → `egress_fresh()`（页面操作前）→ 夜间标志 → 提醒 worker 心跳。任何状态（含 `MANUAL_WAIT`/`PAUSED`/`WAITING_START`）下这些守护都运行。

---

## 15. 提醒、页面高亮、脱敏与证据

### 15.1 提醒器（`alerts.py`）

- 级别：`info`（仅日志）、`strong`（系统通知 + 声音 "Glass" + 终端醒目行，重复）、`critical`（通知 + 声音 "Basso" + 终端，重复；用于成功、改签最高告警、硬上限）。
- 触发事件：命中（即将提交）、人工验证请求、预约成功、熔断暂停、改签最高告警、会话预算/硬上限、错过放号窗口、页面无法识别。
- 实现：
  - `osascript -e 'display notification "<redacted message>" with title "美签守候 V3" sound name "Glass"'`（字符串转义沿用 `manual_verification._quote`）；终端 `print` 带本地时间前缀。
  - 重复：`AlertWorker` 线程持有 `{event_id, level, message, created_mono, repeats}`；每 `alert_repeat_seconds`（30）重复一次，直到 `resolve_event(event_id)`（任务恢复/确认）或 `ack_all()`（终端回车）或达到 `alert_max_repeats`（20）/次；同一事件不叠加多个 worker。
  - `resolve_event`：人工验证恢复、状态继续、成功停机等调用；`ack_all` 由 `InputPort` 回车触发（停止当前声音重复，不改变业务状态）。
- 夜间静默：`clock.now()` 落在夜间且 `night.enabled` 时，`AlertWorker` 不调用 osascript（不发通知/声音），仅写 `run.log`/`events.jsonl` 与 `status`；记录 `deferred_alerts`；07:00 首个 tick 汇总发送一条（`strong`，列出待处理项），后续照常。

### 15.2 脱敏（`redact.py`）

- `Redactor` 注册秘密值：`USVISA_PASSWORD`、所有安全答案值、`IPROYAL_PASS`、拼接后的代理密码、`PROXY_PASS`；长值优先替换为 `[REDACTED]`。
- 应用于：所有 `run.log`/`events.jsonl` 文本、通知/终端消息、`status.json` 文本字段、异常字符串与 traceback（`traceback.format_exception` 后再 redact）、状态快照文件（`state-snapshots/*.json` 中已排除）。
- 禁止记录的内容：`run_js` 参数（KBA 答案、账密只经参数传递，日志只记 action 名与耗时）、`config`/`secrets` 原值、JS 错误原文中的参数回显（`Page.run_js` 捕获异常改抛 `PageActionError(action)`，只保留类型名）。
- 状态/日志只写结构化安全字段；页面文本只在异常/证据文件中保存（目录 700/文件 600，仅本机），不直接写入 `status.json` 或通知。

### 15.3 页面高亮与顶部提示条（`calendar.js` 内置，按 `rule.highlight` 每次 inspect/act 幂等执行）

- 注入内容（均为本工具自有节点/类名，前缀 `usvisa-v3-`，不改动官网节点层级、不改表单结构、不改官网数据）：
  - `<style id="usvisa-v3-style">`：`.usvisa-v3-hit { outline: 3px solid #e53935 !important; box-shadow: 0 0 0 3px rgba(229,57,53,.35) !important; }`、`.usvisa-v3-banner { position:fixed; top:8px; left:50%; transform:translateX(-50%); z-index:2147483647; pointer-events:none; background:#b71c1c; color:#fff; padding:10px 18px; font:600 15px/1.4 -apple-system,'PingFang SC',sans-serif; border-radius:6px; box-shadow:0 2px 10px rgba(0,0,0,.35); white-space:nowrap; }`、成功态 `.usvisa-v3-banner.success { background:#1b5e20; }`。
  - `<div id="usvisa-v3-banner" class="usvisa-v3-banner [success]" role="status">文本</div>` 追加到 `document.body`（固定定位，`pointer-events:none`，不拦截点击）。
- 贴合逻辑（每次脚本入口调用 `applyHighlight()`）：
  - `rule.highlight == null` → 移除自有 class/banner（保留 style 或一并移除）；
  - 否则：查找匹配的日期单元格（同 calendar.js 的 `iso/clock` 解析规则，含已选/可选日期元素）与时段控件（`select option`/radio 行/按钮），加 `.usvisa-v3-hit`；重新渲染后旧节点丢失，下次 `inspect` 再自动贴回；banner 若不存在则重建，文本更新；
  - 只在自有元素上操作；不改 `document.body` 既有子树结构（仅 append 自有 banner）。
- 高亮不影响识别/点击/提交：所有查找控件的选择器排除 `#usvisa-v3-banner`；banner `pointer-events:none`；验收 #18 验证重渲染后 class 与 banner 自动恢复且提交成功。

### 15.4 证据目录（`evidence.py`）

- 每次运行 `runs/<YYYYMMDD-HHMMSS>/`（0700），文件统一 0600；
- 写入：`status.json`、`run.log`、`events.jsonl`、`screenshots/first-screen.png`、`screenshots/after-login.png`、`screenshots/hit-<HHMMSS>.png`、`screenshots/after-submit.png`、`screenshots/confirmation.png`、`screenshots/anomaly-<reason>.png`、`page/anomaly-<reason>.txt`、`confirmation.json`、`confirmation.txt`、`state-snapshots/<reason>.json`（脱敏）。
- 原子写函数 `atomic_write_text/bytes/json(path, data, fsync=True)`：`NamedTemporaryFile`（同目录）→ `os.chmod(0o600)` → flush + `fsync` → `os.replace` → `fsync(dir)`。
- `state.json` 与 `status.json` 全部走该函数；意图写入必须 `fsync=True` 成功后才允许点击提交。

---

## 16. 关键时序

### 16.1 启动到守候

```
parse config/env → done 检查 → flock → Chrome 检查 → 清残留自有 Chrome → profile 锁检查
→ caffeinate + 断言 → Relay.start → 出口采样1 → ≥1s → 出口采样2 → 校验一致/预期IP/耗时
→ 时钟估算（Date 头或 sntp）→ 设置 Relay lease_until=session_start+lifetime
→ 拉起可见 Chrome（经 Relay）→ 首屏 SignIn 分类
→ [challenge 人工 / blocked·network_error 停机]
→ LOGIN（账密→KBA/OTP/Captcha/CF 人工门→条款→home）
→ RECOVERY（appointment_status：既有预约/意图核对/改签核对）→ 记录 route
→ manual_start? 等待回车
→ READY_CHECK（启动就位检查）→ WATCH（先本地 inspect 一次）
```

### 16.2 放号窗口（单领馆，无异常）

```
T-15m  就位检查（本地 inspect + 出口新鲜度；异常提前人工）
T-5m   预热刷新 page.get(CALENDAR) 恰好 1 次（失败→单次暂停）
T      放号刷新 page.get(CALENDAR) 恰好 1 次（不提前）
T..T+30s  本地 inspect 循环 0.2~0.5s（无 page.get/无切换 post）
          命中 → 高亮+提示条 → choose_day → choose_time → 写意图(fsync) → submit
          点击成功/结果不明 → VERIFYING 只读核对 ≤60s → 成功收尾或暂停
T+30s  普通节奏下一个刷新 = T+30s + 5m ± 30s 抖动
```

### 16.3 人工验证跨放号

```
T-2m（假设）页面出现 CF 挑战 → MANUAL_WAIT，置前+强提醒
T+10s 人工点完，挑战清除 → 恢复判定：now ∈ [T, T+30s) 且 release_refresh 未做
      → 恰好 1 次 late_recovered 刷新（记 late_recovered=true, late_recovered_used_at=T）
      → 若仍在窗口内则本地读页筛选，否则继续普通节奏
若 T+45s 才恢复 → 记 missed_release_at=T，强提醒"错过窗口"，不补刷
```

---

## 17. 可观测性与日志事件

- `events.jsonl` 事件类型（每条含 `at`, `mono`, `run_id`, `type`, `data`）：
  `self_check`, `first_screen`, `login_step`, `manual_wait_start/end`, `ready_check`,
  `refresh`（`kind=regular|warmup|release|late_recovered`, `post`, `release_at`）, `select_post`,
  `inspect_kind`, `hit`, `intent_written/cleared`, `submit_clicked`, `verify_result`,
  `egress_sample/verdict`, `budget_state`, `night_enter/exit`, `pause/resume`, `stop`, `done`。
- 日志级别：INFO 正常状态变化；WARNING 降级（国家不符、时钟偏移 >2s、静默提醒）；ERROR 熔断。
- 所有事件文本经 `Redactor`。

---

## 18. 模块移植/改造对照（与需求 §13 逐项对应）

| V3 模块 | meiqian 对应 | 方式 | 改造点/证据 |
| --- | --- | --- | --- |
| `relay.py` | `V2/verify_browser_wall/relay.py` | 复制 | 原样保留 `Relay`/`open_socks_tunnel`/`stop`/`lease_until`；V3 不使用 `set_upstream` 热切换（单次运行固定出口） |
| `proxy.py` | `browser_session.py:read_proxy_config`、`scripts/local/check_iproyal.py:48-50` | 改造 | 新增 `PROXY_PASS_MODE=base|assembled`、IPRoyal 内存拼接、`session=per_run|fixed`、lifetime/max_session 校验、静态/动态网关校验沿用 |
| `egress.py` | `egress_health.py`、`browser_session.py:lookup_egress` | 改造 | 保留 60s/85s 常量与 `watch_egress` 结构；新增 `probe_egress` 返回 IP/国家/Date/耗时、启动两次采样 ≥1s/≤10s、mismatch/stale 直接 `relay.stop()`、Date 供时钟锚定 |
| `browser.py` | `browser_session.open_chrome`、`step2/browser_session.owned_browser` | 改造 | **新增接线 Relay 代理**（booking 主链原未接）、可见 Chrome、`--usvisa-v3` 标记、profile_mode、SingletonLock、白名单守卫、页面封装 |
| `gates.py` | `V2/verify_browser_wall/site_check.py` | 复制+扩展 | 原样用 `PAGE_SNAPSHOT/classify_page`；V3 状态机消费其 Result；挑战页只转人工不自动点击 |
| `login.js`/`login.py` | `scripts/executor/step2_register/b2c.py`（`login/handle_login_kba/_match_kba_answer/handle_terms/_login_kba_present/_CAPTCHA_JS`）、`V2/step2/portal.js` | 重写（字段级参考） | **剥离** `_captcha_solver`/`_fill_login_captcha`/`solve_image`/`_challenge_guard`/`ensure_passed`/`NET_HEAL`；**删除**单答案兜底与 KBA 3 轮重试；新增 OTP 识别、人工验证门、登录掉线单次重试、mismatch 不覆盖；条款真实 CDP 点击 |
| `calendar.js` | `V2/booking/calendar.js` | 复制+扩展 | 保留确认页解析/团体/容量/时段/提交；扩展：多领馆 `posts`+`select_post` 参数、`extract post`、`appointment_status` 既有预约动作、名额 `full` 修正、高亮/提示条注入与重贴 |
| `filter.py`/`releases.py` | `V2/booking/rules.py`、`release.py` | 复制+扩展 | 增加多领馆/黑名单/改签上限/配置化窗口/夜间校验；保留 `eligible_days/eligible_times` 排序与过滤语义 |
| `scheduler.py`/`budget.py` | `V2/booking/worker.py` 等待/刷新逻辑（`worker.py:370-391`） | 重写（结构参考） | 新增就位检查、多领馆固定/轮转、夜间、暂停跨放号 `late_recovered`/`missed_release_at`、预算+硬上限、刷新抑制保证"恰好一次" |
| `booker.py` | `V2/booking/worker.py:submit/update/process` | 改造 | 意图结构加 `previous_reference`/`criteria_fingerprint`；fsync 原子写；验证路径只读；`unverified_confirmation` 暂停；恢复检查/既有预约核对；改签分支 |
| `reschedule.py` | 无（`V2/Step-OFC` 为 Playwright 本地 mock，**不可复用**） | 新增 | P-2 门槛、双源状态、适配器接口、旧 reference 消失核对、最高告警 |
| `alerts.py` | `manual_verification.py:notify` | 改造 | 复用 osascript 通知+声音；新增重复提醒/回车确认/上限20/夜间静默/级别/critical |
| `manual.py` | `manual_verification.py:bring_to_front/request` | 改造 | 置前复用；新增恢复检测、主循环非阻塞状态 |
| `status.py`/`state.py` | `verify_browser_wall/status_file.py` | 改造 | 复用 `write_json_atomic` 思路并增加 `fsync`；`single_writer` flock 移植为 `locks.py`；新增持久 `state.json` |
| `clock.py` / `power.py` / `redact.py` / `highlight` | 无 | 新增 | 需求 §13 标明 V3 新增 |
| 防休眠断言 | 无 | 新增 | `caffeinate -dimsu -w pid` + 存活/`pmset` 断言 |
| 凭据读取 | `scripts/executor/common/proxy_health.py:load_env` | 复制 | 简单 KEY=VALUE 解析 + 权限校验 |

---

## 19. 测试方案与验收映射（可离线）

### 19.1 测试替身（`usvisa_v3/tests/fakes.py`）

- `FakePage`：脚本化 `run_js`（按 action 返回预设 JSON/抛异常/None）、`get`、截图、`bring_to_front` 记录；可模拟页面重渲染、挑战、确认页、超时。
- `FakeClock`：可推进 `now()`/`mono()`，驱动放号/夜间/预算/提醒/看门狗测试。
- `FakeRelay`：记录 `stop()` 调用与时间；`FakeEgressProbe`：按序返回样本（成功/超时/IP 变化/Date）。
- `FakeInput`：注入回车确认/恢复；`FakeAlertSink`：记录事件与重复次数。
- `FakeChromeLauncher`：返回 `FakePage`；`FakeProcesses`：模拟残留 Chrome/SingletonLock（真实 psutil 逻辑用临时目录/真实子进程另测）。
- 离线 mock 日历页面：`tests/fixtures/` 提供与 `calendar.js` 契约一致的样本 JSON，覆盖 28 条验收里的场景。

### 19.2 验收标准 → 测试映射（对应需求 §14 的 28 条）

| # | 验收点 | 覆盖测试（离线） |
| --- | --- | --- |
| 1 | 代理不通/两次采样不一致/>10s/预期IP不符 → 不开浏览器退出 | `test_egress_startup_*`（FakeEgressProbe + FakeChromeLauncher 断言未启动） |
| 2 | 首屏 challenge/blocked/network_error 分支 | `test_first_screen_matrix`（gates 分类 × 页面动作/stub relay.stop/quit） |
| 3 | 可见 Chrome 经 Relay、initial_egress_ip、60s 采样、85s 过期/IP 变化→relay.stop | `test_browser_proxy_wiring`（FakeChrome 断言 proxy 参数）、`test_egress_monitor_60_85`、`test_egress_mismatch_stops_relay` |
| 4 | 预算到期立即停/窗口相交延期/硬上限/不换 session | `test_budget_matrix`（FakeClock 推进） |
| 5 | 时钟偏移 >2s 提示不阻断/无法估算退出/等待不受墙钟跳变/防休眠断言 | `test_clock_*`（FakeClock 锚点）、`test_power_caffeinate_fake` |
| 6 | 无验证无 OTP 自动登录到日历；条款页自动完成 | `test_login_happy_path`、`test_terms_cdp_submit` |
| 7 | CF/atlasCaptcha/OTP → 人工门置前+通知，完成后继续不重放 | `test_manual_gate_cf/captcha/otp` |
| 8 | KBA 规范化/精确优先/双向包含/多命中未命中暂停/同值不兜底/不覆盖已有 | `test_match_kba_answer_*`、`test_kba_flow_*` |
| 9 | 静态红线：无自动打码/过 CF/换 IP 调用 | `test_static_forbidden_identifiers`（扫描 `usvisa_v3/**` 源码，排除 tests） |
| 10 | 登录掉线单次自动重试；验证/冲突不重试 | `test_login_lost_retry_once`、`test_login_lost_with_otp_pauses` |
| 11 | 就位检查 T-15 或启动发现未就绪提前人工 | `test_ready_check_triggers_manual_at_t15` |
| 12 | 预热 1 次/放号 1 次/30s 内无额外刷新（例外名单）/低频 5min±抖动/only_window | `test_scheduler_exact_refreshes`、`test_fast_read_no_navigation`、`test_regular_poll_jitter`、`test_only_in_release_window` |
| 13 | 夜间无刷新无提示音、Relay+60s 采样运行、夜间放号校验拒绝、夜后就位检查 | `test_night_rest_behavior`、`test_night_release_validation`、`test_night_summary_at_0700` |
| 14 | 人工验证跨放号：`late_recovered` 恰好 1 次/失败不二次/错过不补刷 | `test_pause_across_release_late_recovered_once`、`test_late_recovered_failure_single_pause`、`test_missed_release_no_catchup` |
| 15 | 最早日期+最早时段选中提交/意图先落盘/确认成功停机 | `test_booking_happy_path`、`test_intent_written_before_submit`（断言调用顺序 fsync→submit） |
| 16 | 范围外/黑名单/时段过滤/容量不足跳过/无列不判满 | `test_filter_*`、`test_calendar_capacity_absent_not_full`（JS 契约样本） |
| 17 | 成员不符暂停；双领馆门槛/轮转/固定/窗口内不切换 | `test_wrong_group_pause`、`test_dual_post_gate`、`test_dual_post_schedule` |
| 18 | 高亮/提示条存在/pointer-events:none/重渲染重贴/不干扰提交 | `test_highlight_reattach`（JS 契约 + 提交路径回归） |
| 19 | `unverified_confirmation` → 暂停不判成功 | `test_unverified_confirmation_pauses` |
| 20 | 网络错误单次暂停/Access Denied 不刷新/60s 无法识别暂停+证据 | `test_network_error_single_pause`、`test_blocked_no_refresh`、`test_unrecognized_watchdog_60s` |
| 21 | 提交超时停点只读 ≤60s/不明暂停/无重复提交 | `test_submit_timeout_verify_only`、`test_no_double_submit_invariant` |
| 22 | 强杀重启：选后未写意图重选不点提交；有意图只读核对/仍不明暂停；Ctrl+C 不丢意图 | `test_crash_before_intent`、`test_crash_with_intent_verify`、`test_sigint_keeps_intent` |
| 23 | 单实例锁/done 退出/残留自有 Chrome 清理/profile 锁 | `test_single_instance_flock`（真实 flock 双进程）、`test_done_exits`、`test_lingering_owned_chrome`、`test_profile_singleton_lock` |
| 24 | 非改签已有预约：匹配记录 done 退出；来源不明暂停不提交不取消 | `test_existing_appointment_matches_done`、`test_existing_appointment_unknown_pauses` |
| 25 | P-2 门槛拒绝 + 配置布尔无法绕过 | `test_probe_gate_reschedule_blocked`、`test_probe_gate_manual_bool_ignored` |
| 26 | 改签筛选/当前预约核对/失败不明不重复/成功原子扣减/旧消失新未确认最高告警 | `test_reschedule_*`（FakeRescheduleAdapter 全分支） |
| 27 | 脱敏/权限 700·600/清理策略 | `test_redaction_*`、`test_file_permissions`、`test_evidence_cleanup` |
| 28 | 离线回归 + 真实官网人工记录归档 | 上述全部离线测试；人工验证记录模板 `docs/manual-verification-log.md`（登录门槛/出口变化/已有预约/人工验证跨窗口/夜间/残留 Chrome 各一条） |

### 19.3 静态检查

- `test_static_forbidden_identifiers`：断言 V3 源码（不含 `tests/`）不出现 `_captcha_solver`、`solve_image`、`ensure_passed`、`_challenge_guard`、`NET_HEAL`、`turnstilePatch`；`net_heal`/`challenge_click` 等变体同样禁止。
- 断言 `usvisa_v3` 不 `import` `/Users/liuli/github/meiqian` 路径（无跨项目依赖）。
- 依赖方向检查：`calendar.js` 不包含任何网络 `fetch/XHR`。

---

## 20. 风险、未决前提与探针接口

1. **P-1（IPRoyal 过墙/profile）**：决定 `profile_mode` 默认；未完成前配置必须显式选择或从 P-1 `recommended_profile_mode` 读取。IPRoyal 过墙率约 1/3 的事实不保证成功率。
2. **P-2（真实改签）**：`reschedule.py` 的 `ProbeConfiguredAdapter` 需要 P-2 `observations.adapter`（入口、字段、旧 reference 检查方式、确认页形态）；未完成功能不可启用（硬门槛）。
3. **P-3（双领馆）**：`calendar.js` 已实现多领馆选择与调度，但改选 post 是否改动申请资料需 P-3 验证；若 P-3 结论为"会改动资料" → 需求规定放弃双领馆（配置校验拒绝 2 个）。
4. **P-4（登录门槛复测）**：`login.js` 的 OTP/atlasCaptcha/CF 特征按 meiqian 现有经验（`b2c.py`、`portal.js`、`site_check.py`）实现；P-4 完成后可按 `login_gate_hints` 校准选择器，不影响架构。
5. **"至少提前 N 天"口径**：默认按需求 §5.3/§15.2 的"新日期 ≤ 当前日期 − N 日历日"实现，配置项单一公式入口（`filter.py`），待用户确认后如需改口径只改一处。
6. **放号时间**：经验值，全部可覆盖；广州两版保留；夜间校验基于所选配置。
7. **夜间 8 小时空闲**：sticky session/CF clearance 可能失效，次日就位检查预期可能人工验证一次；Relay/出口监控全程在线。
8. **页面改版**：JS 识别失败有 60 秒看门狗 + 暂停留证；不自动猜测新控件。
9. **时钟**：HTTP `Date` 秒级精度 + RTT 补偿，阈值 2 秒；若本机无外网/代理全挂，sntp 兜底可能也失败 → 自检失败退出，符合需求。
10. **预算扩展边界**：扩展只允许到 `min(r.end, hard_cap)`，扩展期间若人工验证跨过窗口结束 → 到点直接停机，不继续守候。

---

## 21. 实现顺序（建议里程碑）

1. **基础骨架**：`paths/config/probes/redact/evidence/state/status/clock/locks/power` + 单测（自检全链路离线可跑）。
2. **代理链路**：`proxy/relay/egress/browser/gates` + 首屏分类 + 出口监控测试。
3. **登录**：`login.js/login.py/manual/alerts/input_port` + 人工门与静态红线测试。
4. **日历与守候**：`calendar.js` 移植与扩展、`filter/releases/scheduler/budget` + FakeClock 全时序测试。
5. **提交与恢复**：`booker`、意图/核对/成功收尾/崩溃恢复、`RECOVERY` 既有预约核对测试。
6. **改签**：`reschedule.py` + 适配器接口 + FakeAdapter 测试（真实适配器等 P-2）。
7. **收尾与人工验证**：`main_loop` 全状态串联、证据/脱敏/权限/清理、真实官网低频人工验收清单。

---

*本文为技术方案 V1；所有对真实官网/代理的行为仅由用户按 §15 探针/人工验收执行，程序与测试均不得自动访问真实站点。*
