# 美签放号守候与自动预约小工具（V3）· 技术方案设计

> 版本：V2（按 Round 1 对抗评审修订，待复审）
> 对应需求：`docs/requirements.md`（定稿，2026-12-29）
> 设计输入事实：`/Users/liuli/github/meiqian` 现有代码（只读核实，见 §18）
> 约束：单机单人 macOS；全部预约站访问只走固定代理，绝不直连/家宽；人机验证与 OTP 一律人工；本文不执行任何真实官网/代理操作

**V2 相对 V1 的关键修订**：筛选改为与 `worker.py` 一致的"选中日期→取该日时段→无合适时段 `skipped` 跳下一日期"状态机；`calendar.js`/`login.js` 调用契约与 `Rule.post_en` 明确化；确认页返回规范化 `post`/`route`；Relay 增加单调时钟 `set_lease`；`Page.get` 等待页面就绪；双领馆 T-15 切换落地与 `late_recovered` 切 post；P-3 探针增加 `modifies_application` 等校验字段；时钟改为低 uncertainty 锚点 + 可靠下界触发；登录 `home` 判据改为认证正信号；`late_recovered` 触发条件按需求 §8.7 重写并防二次刷新；离线测试增加真实 JS 执行层；改签提交前核对时序/双源字段修正；睡眠唤醒检测；跨线程状态快照；其余 P2 全部落地（见 `docs/reviews/technical-design-round-1-response.md`）。

---

## 1. 设计目标与原则

1. **严格对齐定稿需求**：逐条实现 `docs/requirements.md` §3~§14；需求未写明的行为只在本文"设计决策"中补充并标注理由。
2. **移植而非跨项目依赖**：V3 是独立工程（`/Users/liuli/github/meiqianv3`），运行时不 `import meiqian`。需要复用的 meiqian 模块**复制进 V3 后改造**，保持文件名/函数名可对照，便于审计。
3. **默认安全，异常即停**：所有等待/重试有上限；页面网络错误单次即暂停；出口异常立即 `relay.stop()`；提交前先落盘意图；结果不明只读核对、绝不重复提交。
4. **主循环单线程 + 独立守护线程**：业务状态机跑在一个主循环里（每 tick 处理墙钟/预算/夜间/出口/睡眠检测/暂停），出口采样、Relay、提醒重复、stdin 输入各自独立线程；跨线程共享数据用锁保护不可变快照。
5. **可离线测试**：浏览器/时钟/输入/提醒/代理探测通过接口注入；核心逻辑可在无网络、无真实 Chrome 的临时目录回归；另有本地 mock 站点用真实 Chrome 执行被改造的 `calendar.js`/`login.js`。

---

## 2. 技术栈、运行形态与目录结构

### 2.1 运行形态

- 入口：`python -m usvisa_v3 --config <config.json> --secrets <secrets.env>`
- 解释器：Python 3.10+；依赖：`DrissionPage`、`requests`、`psutil`（沿用 meiqian 依赖，无新增第三方库）。
- 平台：macOS（系统通知用 `osascript`，防休眠用 `caffeinate`，断言确认用 `pmset -g assertions`）。
- 单进程；退出码：`0` 成功/正常停止；`1` 自检失败或熔断退出；`2` 暂停后人工退出（状态已保存）。

### 2.2 目录结构

```
meiqianv3/
├── docs/                         # 需求、评审、技术方案（已有）
├── usvisa_v3/
│   ├── __main__.py               # 入口
│   ├── cli.py                    # 参数解析、退出码、顶层异常处理
│   ├── config.py                 # 配置/凭据解析与校验（Secrets repr=False）
│   ├── probes.py                 # 探针归档门槛 P-1..P-4
│   ├── paths.py                  # 工作根目录、runs/state/profiles 布局与权限
│   ├── locks.py                  # 单实例 flock、profile 锁、残留自有 Chrome 清理
│   ├── clock.py                  # 单调时钟 + 服务器时间锚点（低 uncertainty）
│   ├── power.py                  # caffeinate 启动、存活与 pmset 断言检查
│   ├── redact.py                 # 脱敏器
│   ├── evidence.py               # 运行目录、日志、截图/文本、原子写（fsync 边界）
│   ├── state.py                  # 持久状态 state.json（done/意图/改签双源）
│   ├── status.py                 # status.json 发布（1s 心跳，无 fsync）
│   ├── proxy.py                  # 代理配置解析、IPRoyal 密码内存拼接
│   ├── relay.py                  # 移植 meiqian Relay + set_lease（monotonic）
│   ├── egress.py                 # 出口两次采样、60s 监控线程、不可变快照
│   ├── browser.py                # 可见 Chrome 启动/清理/Page 封装/多参 run_js
│   ├── gates.py                  # 渲染页分类（移植 site_check.classify_page + 1015 兜底）
│   ├── login.js                  # 登录/验证/条款/KBA/OTP 页面检查与受限动作
│   ├── login.py                  # 登录状态机 + KBA 匹配
│   ├── calendar.js               # 移植 meiqian calendar.js + 多领馆/高亮/既有预约扩展
│   ├── filter.py                 # Rule + 多日期/时段筛选状态机（skipped_days）
│   ├── releases.py               # 移植 release.py + 夜间校验 + 多领馆目标计算
│   ├── scheduler.py              # 守候节奏（就位/预热/放号/快速读页/低频/夜间/恢复）
│   ├── budget.py                 # 会话预算与 lifetime 硬上限
│   ├── booker.py                 # 命中→选中→意图→提交→只读核对→成功收尾
│   ├── reschedule.py             # 改签适配器（P-2 门槛）、双源状态、统一结果评估
│   ├── alerts.py                 # 系统通知/声音/终端/重复提醒/夜间静默/延迟汇总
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
    state.json                   0600  最终状态副本（成功/暂停/停止时写）
    confirmation.json/.txt       0600
    profile/                     0700  profile_mode=fresh（运行结束删除）
  probes/P-<n>.json              0600  探针归档
```

- 创建目录后显式 `os.chmod(dir, 0o700)`、文件 `0o600`（不受 umask 影响）；启动校验 `config.json`/`secrets.env` 若 `mode & 0o077 != 0` → 自检失败并提示 `chmod 600`。
- 启动时清理 `runs/*` 中修改时间超过 `evidence_retention_days`（默认 30）的目录，仅限自己 `runs/` 下。

---

## 3. 总体架构与线程模型

```
┌────────────────────────────── 主进程 ──────────────────────────────┐
│ MainLoop（主线程，tick ≤1s；快速读页期 0.2~0.5s）                    │
│  global_guards(): 停止信号 / 预算+硬上限 / 睡眠唤醒检测 /            │
│                   EgressSnapshot.breaker / 夜间标志 / caffeinate     │
│  state dispatch: FIRST_SCREEN → LOGIN → RECOVERY → WATCH → HIT →    │
│                  SUBMITTING → VERIFYING → DONE / PAUSED / MANUAL    │
└───────┬───────────────┬────────────────┬───────────────┬────────────┘
        │               │                │               │
   EgressMonitor    AlertWorker     InputReader     Relay 线程
   (线程,60s采样,    (线程,30s重复,    (线程,stdin      (accept/转发 +
    锁内更新不可变    上限20次,夜间    回车→ack/恢复)   set_lease 租约
    EgressSnapshot,   静默+延迟队列)                     看守线程)
    IP变化/stale/
    lease到期→stop)      │
        │               ▼
        │          osascript 通知+声音 / 终端日志
        ▼
   Chrome 子进程（可见，专用 profile，--proxy-server=127.0.0.1:<relay.port>）
   caffeinate 子进程（-dimsu -w <主进程pid>）
```

- **主循环不做阻塞等待**：人工验证、暂停、预热/放号时刻都以"状态 + 每 tick 检查条件"实现，预算、夜间、出口、睡眠检测最迟 1 个 tick 内生效。
- **跨线程数据**：
  - `EgressMonitor` 与主循环通过 `threading.Lock` 保护**不可变** `EgressSnapshot`（整个对象原子替换），时钟锚点同样用不可变 `ClockAnchor` 原子替换（§6.2、§7.3）。
  - 主循环动作前统一调用 `PageGuard.require_safe()`：检查 `relay.alive()`、无 breaker、`egress.fresh(monotonic())`、未检测到睡眠；任一不满足抛 `BreakerError`。
- **所有页面 JS 调用**统一走 `Page.run_js_raw(script, *args, timeout=5)`：捕获 `ContextLostError/WaitTimeoutError/RuntimeError/TimeoutError` 返回 `None`（不把参数/异常原文写入日志），由状态机按"本次回复丢失"处理。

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

- `official_booking`：`{action:"book"|"reschedule", post, members:[...], date, time_slot, reference, route, confirmed_at, evidence_dir}`
- `pending_intent`（点击提交前写入、成功/明确未点击前不清除）：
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
- `phase=done` 为终态：再次启动最先检查到它 → 打印已完成并退出（不比对配置、不打开浏览器）。

### 4.2 `runs/<ts>/status.json`（每次运行一个）

原子写（心跳 1 秒，`fsync=False`；字段变化立即写），字段满足需求 §12.5：

```json
{
  "version": 1, "run_id": "...", "pid": 123, "started_at": "...", "updated_at": "...",
  "state": "SELF_CHECK|FIRST_SCREEN|LOGIN|RECOVERY|READY_CHECK|WATCH|FAST_READ|HIT|SUBMITTING|VERIFYING|MANUAL_WAIT|PAUSED|WAITING_START|STOPPING|DONE|STOPPED",
  "step": "当前步骤说明", "detail": "可读详情（就位/人工等待时含距放号剩余时间）",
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
- `missed_release_at` 保存最近一次错过的放号时刻；`late_recovered` 是本次运行布尔累计。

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

- `reschedule.current_appointment` 结构：`{"post","date","time_slot","reference","members":[{"surname_en","given_name_en"}]}`；`members` 可省略，省略时取全局 `members` 并在写入状态时固化。

### 5.2 `secrets.env`（600，KEY=VALUE，沿用 meiqian `load_env` 风格）

| Key | 说明 |
| --- | --- |
| `USVISA_PASSWORD` | 预约站登录密码 |
| `PROXY_SERVER` | 默认 `geo.iproyal.com:12321`（缺省即用默认值） |
| `PROXY_USER` / `IPROYAL_USER` | `pass_mode=base` 取 `PROXY_USER` 或 `IPROYAL_USER`；`assembled` 必须 `PROXY_USER` |
| `IPROYAL_PASS` | `pass_mode=base` 的基础密码 |
| `PROXY_PASS_MODE` | 可被 config `proxy.pass_mode` 覆盖；缺省 `base` |
| `PROXY_PASS` | `pass_mode=assembled` 的已拼接密码 |
| `PROXY_VIA_SOCKS` | 可选 `host:port` |
| `PROXY_EXPECTED_IP` | 可选；config `proxy.expected_ip` 优先 |

校验与实现（`proxy.py`）：
- `server` 必须是 HTTP 代理 `host:port`；`PROXY_VIA_SOCKS` 格式校验；动态网关判定沿用 meiqian `read_proxy_config`（`kdlfps.com` 或 user 含 `-period-N`）；`expected_ip` 在动态网关上拒绝。
- `pass_mode=base`：必须存在基础密码；`session=per_run` 生成 `sid = "v3" + secrets.token_hex(5)`（小写字母数字），`session=fixed` 时 `fixed_session` 必填且匹配 `^[A-Za-z0-9_-]{1,64}$`。
- 拼接在内存中完成（不落盘、不写日志、不进异常信息）：
  `assembled = f"{base}_session-{sid}_country-{country}_lifetime-{lifetime_minutes}m"`（与 `check_iproyal.py:48-50` 一致）；`country` 两位小写字母，默认 `us`。
- `lifetime_minutes` 整数 `6..180`（**设计决策**：IPRoyal 支持 1m~180m，但本工具硬上限 = `lifetime - 5m` 且 `max_session_minutes ≥ 1`，故配置校验要求 `lifetime ≥ 6`，否则提示"lifetime_minutes 至少 6 分钟"）；`max_session_minutes` 整数，**缺省推导为 `lifetime_minutes - 30`**，合法范围 `1..lifetime_minutes-5`（若推导值 <1 则校验拒绝，提示显式指定）。
- **秘密类型**（`ProxyConfig`/`Secrets`/`Credentials`）全部 `@dataclass(repr=False)` 或自定义 `__repr__`，不暴露密码/答案/拼接密码；日志/异常/状态只用白名单字段。
- 会话起点：Relay 启动并**第一次成功出口采样**时刻记 `session_start_mono`；随后 `relay.set_lease(session_start_mono + lifetime_minutes*60)`。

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
- `load_probe(n)`：文件不存在 / JSON 非法 / `probe != "P-{n}"` / `completed_at` 无时区或无法解析 / 指纹不匹配 → 未通过；`result != "verified"` → 未通过。
- 门槛（**不接受任何配置布尔绕过**）：
  - **P-1**：`profile_mode` 缺省时取 `P-1.observations.recommended_profile_mode`，须为 `persistent|fresh`；两者都无 → 自检失败"P-1 未完成，请显式配置 profile_mode"。
  - **P-2**：`reschedule.enabled=true` 必须 `P-2` 通过（`result=="verified"`）；且启动校验要求 `observations.adapter` 含必填键：`entry`（进入改签入口的 selector/文案）、`confirmation_detection`（确认页判定线索）、`old_reference_check`（旧确认号检查方式）、`supports_post_switch`（布尔）。缺任一键 → 自检失败"P-2 归档缺少适配器观察字段，禁止启用改签"。
  - **P-3**：`posts` 长度 2 必须 `P-3` 通过（`result=="verified"`）**且** `observations.modifies_application is False`、`observations.group_preserved is True`、`observations.recoverable is True`；字段缺失/类型不符/`modifies_application` 非 False → 自检失败"P-3 未证明改选领馆不修改申请资料，必须放弃双领馆或补做探针"。
  - **P-4**：仅用于校准 `login_gate_hints`（OTP/验证码识别线索），非硬门槛；缺失时日志提示"P-4 未完成，登录门槛按内置特征识别"。

### 5.4 配置校验清单（`config.py:validate`，任一项失败 → 不打开浏览器，退出码 1）

1. `config.json`/`secrets.env` 权限 600；JSON/env 可解析；必填项类型/格式。
2. `account.username` 非空；`account.security_answers` 为非空字典（键值均非空字符串）；`USVISA_PASSWORD` 非空。
3. `proxy`：`pass_mode ∈ {base, assembled}`；`session ∈ {per_run, fixed}`，`fixed` 时 `fixed_session` 匹配 `^[A-Za-z0-9_-]{1,64}$`；`country` 两位字母；`lifetime_minutes` 整数 6..180；`max_session_minutes` 留空按 `lifetime-30` 推导，且最终 `1 <= max_session_minutes <= lifetime-5`；`base` 时 `IPROYAL_PASS` 非空，`assembled` 时 `PROXY_PASS` 与 `PROXY_USER` 非空；代理地址/动态网关/`expected_ip` 合法。
4. `profile_mode` 为 `persistent|fresh` 或 null（按 P-1 解析，§5.3）。
5. `posts` 为 1~2 个且均在 `上海/北京/广州/沈阳/武汉`；2 个 → P-3 门槛（含 observations 字段）。
6. `members` 至少 1 人，`surname_en`/`given_name_en` 非空；生成 `names = [f"{surname} {given}".upper()...]`（同 `rules.py:30`，去首尾空白、内部空白折叠为单空格）。
7. `date_range.start/end` 为空或合法 `YYYY-MM-DD` 且 start ≤ end；`blacklist` 日期合法；`time_prefs.parts ⊆ {morning, afternoon}`；`ranges` 为 `HH:MM-HH:MM` 且 lo ≤ hi。
8. `release_overrides` 每个城市用 `windows()` 正则解析（`re.fullmatch` 失败即报错）；城市必须为五城之一。
9. `pacing`：`ready_lead_minutes > warmup_minutes > 0`；`release_window_seconds ≥ 1`；`poll_interval_seconds ≥ 30`；`poll_jitter_seconds ≥ 0`；`night_rest.start/end` 匹配 `^([01]\d|2[0-3]):[0-5]\d$` 且 `start != end`。
10. **夜间校验**：`night_rest.enabled=true` 时，对配置的每个城市（`release_overrides` 非空用覆盖值，否则内置）未来 8 天所有候选 `r.at`，若闭区间 `[r.at - warmup_minutes, r.at + release_window_seconds]` 与夜间区间（支持跨午夜）相交 → 拒绝（提示关闭夜间休息或调整放号时间/覆盖）。
11. **改签**：`enabled=true` → P-2 归档通过且 `observations.adapter` 必填键齐全；`current_appointment` 必填 `post`（五城之一）/`date`/`time_slot`/`reference`/`members`（省略取全局 `members`，提供则须与全局 `members` 一致）；`min_advance_days` 非负整数；`reschedules_remaining ≥ 1`（=0 拒绝"剩余改签次数为 0"）；若同时配置 2 个 `posts`，还要求 `P-2.observations.adapter.supports_post_switch is True`，否则拒绝"P-2 探针显示改签流程不支持跨领馆切换"。
12. `posts` 2 个 + `reschedule.enabled=true`：允许，受第 11 条探针字段约束（不设无依据的固定禁令）。
13. `runtime` 数值合法（`alert_repeat_seconds ≥ 5`、`alert_max_repeats ≥ 1`、`evidence_retention_days ≥ 0`、`window_on_exit ∈ {close, keep}`）。

---

## 6. 启动自检与资源编排（`cli.py` + `main_loop.py:SELF_CHECK`）

### 6.1 启动自检顺序

顺序严格按需求 §6.2，**任何一步失败都不打开浏览器**；失败通知级别 `strong`，夜间静默规则见 §10.5；退出码 1：

1. 解析 CLI/配置/凭据 + 全部校验（§5.4）。
2. 若 `state.phase == "done"`：先于任何资源启动提示"已确认预约，无需再次运行"并退出 0（需求 §11.3）。
3. 单实例：`single_writer(state/, "run.lock")` 非阻塞 flock；冲突 → 失败提示。
4. Chrome 可用性：定位 `/Applications/Google Chrome.app/Contents/MacOS/Google Chrome`（或 `which`）存在可执行。
5. 清理残留自有 Chrome（`locks.py`，移植 `browser_session.close_previous_chrome`）：只匹配命令行同时含 `--usvisa-v3` 标记与 `--user-data-dir=<workdir>/profiles/...` 或 `<workdir>/runs/.../profile` 的 Chrome 主进程（排除 `--type=` 子进程）；通过调试端口 quit，失败 terminate；不触碰其他 Chrome。**设计决策**：启动一律关闭残留自有 Chrome，不附着复用（旧 Relay 端口/旧粘性会话已失效，附着不满足"固定出口"；登录态由 persistent profile 磁盘承载）。
6. profile 锁：`profile/SingletonLock`（symlink `hostname-pid`）存在且目标 pid 存活且命令行含本 profile → 失败"profile 已被占用"；pid 已死 → 删除陈旧 symlink。`fresh` 模式先清理遗留 `runs/*/profile`。
7. 启动防休眠 `caffeinate -dimsu -w <os.getpid()>`（`power.py`）：
   - 0.3 秒后 `proc.poll() is None` 且 `psutil.pid_exists`；并执行 `pmset -g assertions` 尝试解析属于该 caffeinate pid 的 `PreventUserIdleSystemSleep`/`PreventUserIdleDisplaySleep` 断言（可解析且缺失 → 失败；命令不可用/格式不符 → 降级为进程存活并记录 `caffeinate_assertion=degraded`）；否则自检失败。
   - 运行中每 60 秒复检（`power.check_assertion`）：caffeinate 进程退出或断言消失 → `PAUSED(EXIT_ONLY, reason="caffeinate_lost", critical)`。
   - 主进程退出 `finally` 中 terminate 子进程；`-w` 保证主进程崩溃时子进程自行退出。
8. 启动 Relay（`relay.py`）：`Relay(host, port, user, password, via_socks)`，`start(port=0)` 绑定 `127.0.0.1:0`；**V3 改造**：`start()` 总是启动租约看守线程（租约初值为 None，线程等待 `set_lease`），等待 accept 线程就绪。**永不调用 `set_upstream`**（静态检查禁止）。
9. 代理出口自检（`egress.startup_check`）：
   - 经 Relay 采样 `https://www.cloudflare.com/cdn-cgi/trace` 两次，间隔 ≥1.0 秒（monotonic）；每次 `probe_egress` 使用 `timeout=(5,10)`、`allow_redirects=False`、`trust_env=False`，且 wall 耗时 ≤10 秒；
   - 第一次成功采样时刻记 `session_start_mono` → `relay.set_lease(session_start_mono + lifetime_minutes*60)`；`session_start_wall` 之后由时钟锚点换算；
   - 任意一次失败/超时 → `relay.stop()`，自检失败退出；
   - 两次 IP 不一致 → 失败；`expected_ip` 存在且不等于采样 IP → 失败；
   - 否则 `initial_egress_ip = first`、`expected_egress_ip = expected_ip or first`，记录 `egress_country`（与配置 `country` 不一致只警告记录，不阻断）；
   - 两次采样保留响应 `Date` 头供第 10 步使用。
10. 时钟偏移估算与锚定（`clock.py`，见 §6.2）：
    - 用第 9 步两次采样的 HTTP `Date` 头计算 `server_epoch` / `uncertainty`，选 `uncertainty` 较小的一次锚定；`|offset vs local time.time()| > 2.0s` → 提示并记录 `clock_offset_ms/clock_uncertainty_ms`（不阻断）；
    - 两次响应均无可用 `Date` → 兜底 `/usr/sbin/sntp -t 2 time.apple.com` 解析偏移（仅校时用途）；仍失败 → 自检失败"无法完成时钟偏移估算"，退出；
    - 启动阶段**不发起任何 SignIn/官网请求**（需求 §5.2）。
11. 初始化 `EgressMonitor` 周期采样线程（60s，基于第 9 步状态启动），清理过期 `runs/*`，进入 `FIRST_SCREEN`。

### 6.2 时钟实现（`clock.py`）

```python
@dataclass(frozen=True)
class ClockAnchor:
    mono: float          # time.monotonic()
    server: float        # UTC epoch 秒（服务器时间估计）
    uncertainty: float   # 秒（半 RTT + Date 秒级截断 0.5s）

class Clock:
    def snapshot(self) -> ClockAnchor  # 锁内读取不可变元组
    def now(self) -> datetime          # server + (monotonic() - mono)，Asia/Shanghai
    def now_lower(self) -> datetime    # now - uncertainty（服务端可靠下界：不会早于真实服务器时间）
    def now_upper(self) -> datetime    # now + uncertainty
    def apply_egress_sample(self, sample) -> None  # 锁内校验后原子替换 anchor
```

- **样本计算**：`rtt = received_mono - started_mono`；`server_epoch = Date_epoch + 0.5 + rtt/2`；`uncertainty = 0.5 + rtt/2`。`sntp` 偏移折算 `uncertainty = 0.75s`。
- **重锚定门槛**（修 TD1-08）：只接受 `uncertainty <= 1.5s` 的 HTTPS 样本，且满足以下之一才替换锚点：`sample.uncertainty <= current.uncertainty + 0.2`（不劣于现有精度）或 `mono - anchor.mono >= 900s`（满足每 15 分钟复测，新样本仍 ≤1.5s）。慢 RTT 样本（如 rtt 6s → uncertainty 3.5s）直接丢弃、不改变 `now()`。每次接受锚点都计算 `offset = server_epoch - time.time()`；`|offset| > 2s` 记日志警告；每 15 分钟日志复测一次 offset。
- **线程安全**：`apply_egress_sample` 与 `snapshot/now*` 均在同一把锁内读取/替换不可变 `ClockAnchor`；主循环每 tick 只取一次 `snap = clock.snapshot()` 并用其计算 `now_lb/now_ub`。
- **保守边界**（修 TD1-08 提前抢跑）：
  - 触发类（就位检查、预热刷新、放号刷新、窗口内本地读页开始）必须 `now_lb >= 目标时刻` 才动作（最多晚 `uncertainty ≤1.5s`，绝不提前）；
  - 读页/窗口停止类（快速读页期结束、missed 判定、夜间结束）用 `now_lb >= 边界`（不提前截断窗口）；
  - 静音/进入类（进入夜间静音）用 `now_ub >= 夜间开始`（可提前 ≤1.5s 静音）；
  - `valid_time` 用 `now_lb` 判断"时段已过去"（只剔除肯定已过去的时段）。
- 若连续 15 分钟没有任何被接受的带 `Date` 样本（且无 sntp 更新），主循环记录 `clock_uncertain` 警告（继续沿用当前锚点 + monotonic，不失败）。
- 调度不直接读 `time.time()` 做判断；不修改系统时钟。

### 6.3 睡眠/唤醒检测

- 主循环每 tick 记录 `last_wall = time.time()` 与 `last_mono = time.monotonic()`；若 `(wall_delta - mono_delta) > 5.0s`（macOS `monotonic()` 睡眠期间通常不前进/前进不同步）→ 判定系统睡眠/唤醒：
  - 立即置 `sleep_detected`、强制出口 stale 并 `relay.stop()`；
  - `PAUSED(EXIT_ONLY, reason="system_sleep", level="critical")`，通知"检测到系统睡眠/唤醒，代理会话可能已失效，请重启并先核对官网现状"；不再执行任何页面操作。
- 该检测在 `global_guards()` 中执行，含暂停/夜间/人工等待期间。
- `caffeinate` 的 60 秒断言复检同样在 `global_guards()` 调度（§6 步骤 7）。

---

## 7. 代理 Relay 与出口监控

### 7.1 Relay（移植 `V2/verify_browser_wall/relay.py` 并改造租约）

- 保留：`Relay(host, port, user, password, via_socks=None)`、`start(port=0)`、`stop()`、转发/认证/连接跟踪/`lease_until` 语义；**V3 不使用 `set_upstream`，也不提供热切换**（单次运行固定出口），源码中保留该方法的移植版本但静态测试禁止 V3 调用。
- **租约改造（修 TD1-04）**：
  ```python
  # V3 relay.py
  def start(self, port=0):
      ...
      self._lease_mono = None
      threading.Thread(target=self._expire, daemon=True).start()   # 总是启动
      ...
  def set_lease(self, deadline_mono: float):
      with self._cond:
          self._lease_mono = deadline_mono
          self._cond.notify_all()
  def _expire(self):
      while not self._closed.is_set():
          with self._cond:
              deadline = self._lease_mono
          if deadline is None:
              self._cond.wait(0.5); continue
          remaining = deadline - monotonic()
          if remaining <= 0:
              self._lease_expired = True
              self.stop(); return
          self._cond.wait(min(30, remaining))
  def _track(self, connection):
      with self._lock:
          if self._closed.is_set() or (self._lease_mono is not None and monotonic() >= self._lease_mono):
              raise OSError("本地代理已停止")
          ...
  def alive(self) -> bool: return self._listener is not None and not self._closed.is_set()
  ```
- 租约使用 `time.monotonic()`（进程内），与预算/硬上限一致；租约到期内部 `stop()` 并置 `lease_expired`，`EgressMonitor`/主循环将其作为出口熔断处理。
- `relay.stop()` 是唯一切断出口手段；Chrome 只配置 `--proxy-server=http://127.0.0.1:<port>`，无直连回退；`requests` 诊断只走该本地端口（`trust_env=False`）。

### 7.2 出口采样函数（`egress.py`）

```python
@dataclass(frozen=True)
class EgressSample:
    ok: bool; ip: str|None; country: str|None; date_header: float|None
    started_mono: float; received_mono: float; elapsed_s: float; error: str|None

def probe_egress(port: int) -> EgressSample
```

- 独立 `requests.Session`（`trust_env=False`），`GET https://www.cloudflare.com/cdn-cgi/trace`，`proxies={"https": f"http://127.0.0.1:{port}"}`，`timeout=(5,10)`，`allow_redirects=False`；解析 `ip=`/`loc=`（同 `browser_session.lookup_egress`）；`Date` 用 `email.utils.parsedate_to_datetime` 解析（失败为 None）；`elapsed_s > 10.0` 视为失败。

### 7.3 EgressMonitor 线程与不可变快照（修 TD1-22）

```python
@dataclass(frozen=True)
class EgressSnapshot:
    ip: str|None; country: str|None; expected_ip: str
    checked_mono: float|None; valid_until_mono: float|None
    state: str            # verified | stale | mismatch | unavailable
    breaker: str|None     # None | mismatch | stale | lease_expired | relay_stopped
    error: str|None

class EgressMonitor(threading.Thread):
    def __init__(self, relay, clock, expected_ip, initial_ip, lock): ...
    def snapshot(self) -> EgressSnapshot: ...   # 锁内拷贝
    def egress_fresh(self, now_mono) -> bool: ...

```

- 常量沿用 `egress_health.py:10-11`：`PROBE_INTERVAL=60`、`PROBE_MAX_AGE=85`（=60+25 秒宽限）。
- 启动自检通过后启动；循环每 60 秒（monotonic）采样一次 `probe_egress(relay.port)`：
  - 成功：`valid_until_mono = received_mono + 85`；若 `ip != expected_egress_ip` → 锁内写 `breaker="mismatch"` 并调用 `relay.stop()`；否则 `state="verified"`；`clock.apply_egress_sample(sample)`；日志/status 写 IP、国家、时间；不打印 payload。
  - 失败：不延长 `valid_until_mono`，记录 error；若 `monotonic() > valid_until_mono` → `state="stale"`、`breaker="stale"`、`relay.stop()`。
- 看守循环（≤0.5s 粒度）：若 `relay.alive()` 为 False（租约到期/外部停止）且不是主循环主动 stop → `breaker="lease_expired|relay_stopped"`、`state="unavailable"`；若 `monotonic() > valid_until_mono` → stale 并按上处理。**即使主循环正在夜间/暂停/人工等待，也立即 `relay.stop()`。**
- 主循环 `global_guards()` 每 tick 读取 `snapshot = monitor.snapshot()`；`PageGuard.require_safe()` 在任何网络/页面动作（`page.get`、`run_js`、截图等）前检查：`relay.alive() and snapshot.breaker is None and snapshot.valid_until_mono is not None and monotonic() <= snapshot.valid_until_mono`；不满足抛 `BreakerError`（主循环进入 PAUSED）。人工门仅允许的本地 `bring_to_front()` 与本地日志不受此限。
- 新鲜度口径：只有最近一次成功且 IP 一致的采样时间 + 85 秒内才允许页面操作；启动两次采样任一失败按 §6 退出，不做自动重试。

---

## 8. 可见 Chrome、页面封装、首屏分类与访问守卫

### 8.1 启动（`browser.py`，改造自 `browser_session.open_chrome` + `portal_browser.owned_browser`）

```python
ALLOWED_NAV_HOSTS = {"www.usvisascheduling.com", "usvisascheduling.com", "atlasauth.b2clogin.com"}
SIGNIN_URL = "https://www.usvisascheduling.com/zh-CN/SignIn"
PORTAL_HOME = "https://www.usvisascheduling.com/zh-CN/"
CALENDAR_URL = "https://www.usvisascheduling.com/zh-CN/schedule/"
OWNER_FLAG = "--usvisa-v3"
```

- `ChromiumOptions(read_file=False)`：
  - `set_local_port(<随机空闲端口>)`、`set_user_data_path(profile)`、`set_proxy(f"http://127.0.0.1:{relay.port}")`（**关键接线**：meiqian booking 主链当前未传代理，V3 必须显式注入）；
  - 参数：`--usvisa-v3`、`--window-size=1440,900`、`--lang=zh-CN`、`--no-first-run`、`--no-default-browser-check`、`--disable-background-networking`、`--disable-component-update`、`--disable-sync`、`--disable-breakpad`、`--disable-blink-features=AutomationControlled`、`--disable-quic`；
  - 不传 headless；`set_load_mode("none")`；`set_timeouts(page_load=20, script=5)`；禁用密码保存。
- `profile_mode=persistent` → `<workdir>/profiles/persistent`（0700，保留登录态）；`fresh` → `runs/<ts>/profile`（0700，退出后删除，崩溃遗留下次清理）。
- 记录 `chrome_pid`；退出按 `runtime.window_on_exit`：`close`（默认，`page.quit(timeout=3)`）/`keep`（保留，下次启动按 §6.5 清理）。

### 8.2 Page 封装与 JS 调用契约（修 TD1-02/TD1-05）

```python
class Page:
    def run_js_raw(self, script: str, *args, timeout: float = 5.0) -> Any | None
    def login_action(self, action: str, data: dict|None = None) -> dict|None
        # page.run_js(LOGIN_JS, action, data or {}, timeout=5)   —— login.js 固定 2 参
    def inspect_calendar(self, action: str, rule: Rule, pick: dict|None = None) -> dict|None
        # page.run_js(CALENDAR_JS, action, rule.calendar_payload(), pick or {}, timeout=5)
        # calendar.js 固定 3 参：const [action, rule, pick] = arguments;
    def get(self, url: str, expect: str, rule: Rule|None = None, deadline: float = 20.0) -> "NavResult"
    def screenshot(self, full: bool = False) -> bytes
    def page_text(self) -> str
    def url(self) -> str; def title(self) -> str
    def bring_to_front(self) -> None      # CDP Page.bringToFront
```

- **原生多参**：DrissionPage `page.run_js(script, *args, timeout=...)` 逐参传递，禁止字符串拼接 JS（避免注入/转义问题）；异常统一转换为 `PageActionError(action, type_name)`，不携带参数/原异常文本。
- **白名单守卫**：工具主动导航只允许 `ALLOWED_NAV_HOSTS`（及诊断请求经 Relay 访问 `www.cloudflare.com/cdn-cgi/trace`）。每次观测取当前顶层 URL：若 `scheme != https` 或 host 不在 `ALLOWED_NAV_HOSTS`（`chrome-error://` 除外，由分类器判 `network_error`）→ 暂停"页面离开白名单域名"（EXIT_ONLY）。工具绝不导航到 CEAC/DS-160 等其他站点。
- **`Page.get` 语义（修 TD1-05）**：因为 `set_load_mode("none")` 下原生 `page.get` 不等待加载，V3 定义为：
  1. `PageGuard.require_safe()`；`assert_nav_allowed(url)`；
  2. 调用 `raw_page.get(url, retry=0, timeout=min(20, remaining))` 发起导航，记录 `t0 = monotonic()`；
  3. 进入等待循环（每 0.25s，直到 `monotonic() - t0 >= deadline`）：
     - `gates.observe_page(page)`（`PAGE_SNAPSHOT` + `classify_page`）：
       - `network_error` / `blocked` / `site_error` → 抛 `PageNetworkError(kind, detail)`；
       - `challenge` → 返回 `NavResult(kind="challenge")`（调用方转人工门）；
       - `ready` 且 `expect == "signin"` → 返回 `ready`；
       - `ready` 且 `expect == "calendar"` → 调用 `inspect_calendar("inspect", rule)`：
         - `kind` 为 `loading` 或 `None` → 继续等待；
         - `kind` 为 `calendar/empty/confirmation/wrong_group/post_missing/route_unverified/route_mismatch/choose_post/access/unrecognized_calendar/payment_gate` → 返回该结果（`access` 时调用方再看 `gates` 分类区分登录/挑战/blocked）；
       - `loading`/`unobserved` → 继续等待；
  4. 超时仍未到终态 → 抛 `PageNetworkError("timeout")`。
  - 首屏、登录导航、`open_calendar`、预热刷新、放号刷新、`late_recovered` 全部走 `Page.get`；**刷新命令发出到终态返回前，主循环不执行 `inspect_calendar` 筛选/选择/提交**（不会读旧 DOM）。`select_post`/`open_days`/`next_month` 等由官网触发重载的动作走 `wait_after_action`（同等待逻辑，deadline 20s，`expect="calendar"`，并核对目标领馆/团体）。
  - `open_confirmation` 属页面内点击：调用后每 0.5s `inspect_calendar("inspect", rule)` 等待终态（≤20s/核对总时限内），不额外 `page.get`。

### 8.3 渲染页分类（`gates.py`，移植 `site_check.PAGE_SNAPSHOT` + `classify_page`）

- 复用 `V2/verify_browser_wall/site_check.py` 的 `PAGE_SNAPSHOT`、`classify_page`、状态集合：`network_error / loading / unobserved / blocked / challenge / site_error / ready`（以及 `page_kind`：`sign_in / signed_in / payment_options / ...`）。
- **V3 修改**：
  1. 挑战页 detail 文案改为人工语义（如"官网正在进行安全验证，需要人工完成"），删除原"（程序自动处理）"字样；
  2. 在 `classify_page` 前增加 V3 阻断文案预判（修 TD1-27）：标题/正文命中 `Error 1015|Access denied|访问被拒绝|rate limit|请求过于频繁|too many requests|Error 1020|1020` → `blocked`；
  3. 返回 `Result(state, detail, awaiting_page, page_kind, nav_count)` 不变。
- `wait_page(page, predicate, timeout=20)`：每 0.25s 观察（不刷新），供 `Page.get`/`wait_after_action` 使用。

### 8.4 首屏过墙分类（状态 `FIRST_SCREEN`）

1. 用同一 Relay 拉起可见 Chrome → `nav = page.get(SIGNIN_URL, expect="signin", deadline=20)`（内部按 §8.2 等待终态，期间不重复刷新）。
2. 分类结果处理表（与需求 §5.2 四分支对齐；`site_error/unobserved/timeout` 归入失败分支）：

| 结果 | 动作 | 提醒级别 |
| --- | --- | --- |
| `ready`（sign_in / signed_in） | 进入 `LOGIN`（已登录则走认证后核对） | info |
| `challenge` | 进入 `MANUAL_WAIT(reason=first_screen_challenge)`：置前 + 强提醒，循环观察直到离开 challenge；离开后 `ready` → `LOGIN`；`blocked`/`network_error`/`site_error` → 按下两行 | strong |
| `blocked` | 关闭窗口、`relay.stop()`、通知"首屏被拒（可能 IP 信誉/会话问题），请换 session 或供应商重试"、退出码 1 | strong |
| `network_error` / `site_error` / `unobserved` / 超时 | 关闭窗口、`relay.stop()`、通知"首屏网络错误/站点不可用，未重试，请重试启动"、退出码 1（等价需求失败分支，不重试刷新） | strong |

---

## 9. 登录状态机与人工验证

### 9.1 `login.js`（新写，字段级参考 `b2c.py` 与 `portal.js`，**不含任何自动打码/自动过 CF/自动换 IP**）

单一脚本，`Page.login_action(action, data)` 固定 **2 个 JS 参数** `const [action, data] = arguments;`，`action ∈ {inspect, fill_credentials, submit_kba, submit_terms}`。`inspect` 返回（**只返回布尔/分类，不返回任何页面已有输入值或答案**）：

```json
{"kind": "cf_challenge|blocked|atlas_captcha|email_otp|login_form|kba|terms|password_change|home|login_landing|schedule|loading|unknown",
 "url": "...", "title": "...",
 "login_form_ready": true,
 "prefilled": {"username_nonempty": true, "password_nonempty": true},
 "captcha": {"present": true, "input_found": true, "img_found": true},
 "otp": {"present": false, "evidence": ""},
 "kba": [{"n": "1", "q": "问题原文", "has_value": false}],
 "terms": {"checkboxes": ["#terms-conditions-confirmation", "#confidentiality-agreement"], "submit": "#submit-agreement", "enabled": false},
 "kba_error": false,
 "error_kind": "", 
 "blocked": false,
 "authenticated": false}
```

`error_kind ∈ {"", "captcha", "credentials", "other"}`（只分类，不回显页面文本中的值；页面错误文案读到后映射分类，原始文本仅存证据文件）。

识别规则（优先级从高到低）：
1. `blocked`：`gates` 已判 `blocked`，或标题/正文命中 V3 阻断文案（含 Error 1015/1020）→ `blocked`。
2. `cf_challenge`：标题/正文命中 `CHALLENGE_MESSAGES`，或可见 `iframe[src*="challenges.cloudflare.com"]`、`#challenge-running/#cf-challenge-running/#challenge-stage`。
3. `password_change`：URL 含 `ChangePassword/ResetPassword` 或可见 `#newPassword`（非本工具流程）。
4. `atlas_captcha`：可见验证码输入框（移植 `b2c._CAPTCHA_JS` 定位：`input` 的 id/name/placeholder 含 `captcha|验证码`）或验证码图片（`img` 的 id/src/alt/class 含 `captcha` 或 `data:image`）。
5. `email_otp`：官网/atlas 域出现验证码输入（id/name 匹配 `email_ver_input|otc|otp|verificationcode`）或页面文案含 `输入验证码|verification code|We've sent a code|已发送验证码`，且无可见 `#password`、无 `#kba*_response`；P-4 的 `login_gate_hints.otp` 可追加选择器。
6. `kba`：可见 `p[id^=kbq]`（同 `_login_kba_present`）。
7. `terms`：URL 含 `TermsAndConditions` 且可见 `#submit-agreement`。
8. `login_form`：`#signInName` + `#password` + `#continue` 可见可用且无验证码/OTP/挑战（`form_ready` 口径同 `site_check.PAGE_SNAPSHOT`）。
9. **`home`（已登录，强判据，修 TD1-09）**：复用 `b2c.authenticated_app_page()` 正信号之一：`a[href*="/applicant_details/application_details"]`，或 `a[href*="/signout"], a[href*="/logout"]`（可见），或 `a.dropdown-toggle[title]` 且其文本非空；**且**不存在可见 `#signInName`/`#password`，且 URL 不是 `/SignIn`、host 不是 `atlasauth.b2clogin.com`。→ `authenticated: true`。
10. `login_landing`：官网 `/zh-CN/` 公开首页（有"开始申请/继续申请/continue application"等引导）但**无**第 9 条正信号 → **不是已登录**，登录流程导航到 `SIGNIN_URL`。
11. `schedule`：日历页且有认证正信号（用于已登录后直接落日历）。
12. `loading`/`unknown`：等待。

动作契约（`data` 内的秘密只用于本次 JS 参数，不记日志）：
- `fill_credentials(data={username, password})`：
  - 读取 `#signInName`/`#password` 既有值；若任一非空且与传入值不一致 → 返回 `{kind:"mismatch"}`，**不覆盖**；
  - 否则填入空字段（已有相同值不动）；随后检测是否出现 captcha/OTP/challenge（延迟渲染）→ 若是返回 `{kind:"manual_needed", reason:"captcha|otp|challenge"}`，**不点击提交**；
  - 否则点击 `#continue` 一次 → 返回 `{kind:"clicked"}`。
- `submit_kba(data={answers:[{n, answer}]})`：
  - 对页面每个可见 `#kba{n}_response`：若已有非空值且 `trim(现有) != trim(期望)` → 返回 `{kind:"mismatch"}`，**不覆盖**；否则填入/保留期望值；
  - 页面题号/数量与答案表不一致 → `{kind:"changed"}`；
  - 全部匹配后点击 `#continue` 一次 → `{kind:"clicked"}`。
- `submit_terms()`：**真实 CDP 点击**（沿用 `b2c.handle_terms` 的坑：Power Pages 只认真实鼠标事件）：逐个点击 `#terms-conditions-confirmation`、`#confidentiality-agreement` 并回读 `checked`（CDP 点击失败最多 3 次回读重试；仍失败可 JS 设值+派发事件兜底）；随后轮询 `#submit-agreement` 可用（≤45 秒，与实测一致），可用后点击提交；轮询页面离开条款页（≤60 秒）；期间若出现 CF 挑战/验证码 → 返回 `{kind:"manual_needed", reason:"challenge|captcha"}`；若始终不可用/未离开 → `{kind:"timeout"}`；成功 → `{kind:"clicked"}`。**无 `ensure_passed`/`NET_HEAL` 分支**。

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
        return next(iter(answers)) if len(answers) == 1 else None      # 规范化后精确相等优先
    hits = [(nq, a) for nq, answers in norm_map.items() if answers
            for a in answers if nq and (nq in key or key in nq)]
    if len(hits) != 1:                                                # 0 或多命中 → 暂停
        return None
    return hits[0][1]
```

- **禁止**单答案兜底：即使答案表所有值相同，也只走规范化精确/唯一包含匹配；未命中返回 `None`。
- 已有值冲突由 `submit_kba` 的 `mismatch` 返回处理（不覆盖），不在 Python 侧接收已有答案值。

### 9.3 登录流程（状态 `LOGIN`，主循环驱动，非阻塞）

入口：处于 SignIn/B2C 域或官网首页。`inspect` 返回 `kind` 分派：

- `blocked` → 熔断暂停（EXIT_ONLY，§14）。
- `password_change` → 暂停（EXIT_ONLY，非本工具流程）。
- `home/schedule`（`authenticated:true` 且非 SignIn 域/页面）→ 登录完成，转 `RECOVERY`。
- `login_landing` → `Page.get(SIGNIN_URL, expect="signin")` 导航一次（白名单页面）；返回 `challenge` → 人工门；`ready` → 继续 `inspect`；失败按 §8.4 失败分支。
- `cf_challenge` → `MANUAL_WAIT(reason=cf_challenge)`；恢复条件：`inspect.kind` 不再是 `cf_challenge`（变 `login_form/kba/terms/otp/atlas_captcha/home/schedule/login_landing/...`），恢复后**不重放任何点击**，按新 kind 继续。
- `atlas_captcha` → `MANUAL_WAIT(reason=atlas_captcha)`：**不做任何自动填充/打码/点击**，提示人工在窗口完成验证码并点击登录；恢复条件：kind 离开 `atlas_captcha`（进入 kba/otp/terms/home/schedule/login_form 报错）。
- `email_otp` → `MANUAL_WAIT(reason=email_otp)`：不点击"发送验证码"、不输入，提示人工在窗口完成整个邮箱验证步骤；恢复条件：kind 离开 `email_otp`。
- `login_form`：
  - 调用 `login_action("fill_credentials", {username, password})`：
    - `{kind:"mismatch"}` → 暂停 `credential_mismatch`（EXIT_ONLY，绝不覆盖）；
    - `{kind:"manual_needed", reason}` → 转 `MANUAL_WAIT(reason)`（此时未点击提交）；
    - `{kind:"clicked"}` → 进入 `LOGIN_WAIT`（轮询 `inspect`，0.5s 间隔，总时限 30 秒）。
- `kba`：
  - 逐题 `match_kba_answer`；任一题返回 `None` → 暂停 `kba_unmatched`（EXIT_ONLY）；日志只打印题目前 40 字，不打印答案；
  - 全部匹配 → `login_action("submit_kba", {answers:[{n,answer}...]})`：
    - `mismatch` → 暂停 `kba_prefilled_conflict`（EXIT_ONLY）；
    - `changed` → 重新 `inspect` 一次（页面重绘），不循环；
    - `clicked` → `LOGIN_WAIT`（30 秒）。
  - `inspect` 出现 `kba_error:true`（Answers did not match / 答案不匹配 / 页面错误提示）→ 暂停 `kba_rejected`（EXIT_ONLY，不移植 b2c 3 轮重试）。
- `terms`：`login_action("submit_terms")`：
  - `clicked` → `LOGIN_WAIT`（30 秒到下一状态）；
  - `manual_needed` → `MANUAL_WAIT`（不自动过挑战/验证码）；
  - `timeout` → 暂停 `terms_failed`（EXIT_ONLY，保留截图）。
- `LOGIN_WAIT` 中 `inspect`：
  - 新 kind 为 `kba/terms/otp/challenge/captcha/home/schedule/login_landing` → 按对应分支继续；
  - `login_form` 且 `error_kind` 非空（`captcha`/`credentials`/`other`）→ 暂停 `login_rejected_<error_kind>`（EXIT_ONLY，不自动重试账密，避免烧 IP）；
  - `login_form` 且无错误、30 秒内无进展 → 暂停 `login_stalled`；总等待上限 30 秒/步（terms 内部等待 45s/60s 已含在其动作内）。
- `loading/unknown` → 继续轮询；`LOGIN_WAIT` 总时限 30 秒，超时 → 暂停 `login_stalled`（截图/页面文本）。

**登录掉线重试**（运行期 `WATCH`/`VERIFYING` 前检查到登录页）：
- `login_retry_used` 初始 False，每次成功读到日历/空日历后重置 False。
- 页面 `inspect.kind == login_form` 且 `prefilled.username_nonempty == false && prefilled.password_nonempty == false` 且无 captcha/OTP/challenge/error_kind，且 `login_retry_used == False` → 置 `login_retry_used=True`，走一次正常登录流程；
- 否则（有验证、有 OTP、有挑战、已有冲突内容、有错误提示、或已重试过）→ 有验证/OTP/挑战走 `MANUAL_WAIT`，冲突/错误/已重试走暂停（EXIT_ONLY）。

**条款 + 验证人工门**：任何时刻 `inspect` 返回 `cf_challenge`/`atlas_captcha`/`email_otp` → `MANUAL_WAIT`，绝不自动点击/输入/打码。

静态红线（测试强制，§19）：V3 源码不得出现 `_captcha_solver`、`solve_image`、`_fill_login_captcha`、`ensure_passed`、`_challenge_guard`、`CAPTCHA_SOLVER`、`NET_HEAL`、`turnstilePatch`。

### 9.4 人工验证门（`manual.py`，状态 `MANUAL_WAIT`）

- 进入：`bring_to_front()` + `alerts.raise_event(event_id, level="strong", message, repeat=True)`；消息含原因与**距放号剩余时间**（若存在即将到来的 `r`：`距放号（<post> HH:MM）还有 X 分 Y 秒`；否则显示"距下次放号还有 ..."）；记 `manual_since/manual_reason`，`status.detail` 同步。
- 每 tick（0.5s）重新 `inspect`/分类，按 `resume_when(kind)` 判定恢复（如 cf_challenge 离开、captcha 离开、otp 离开、first_screen challenge 变 ready）。
- 恢复：`alerts.resolve_event(event_id)`，清 `manual_since`，记录 `pause_started_at/resume_at`，执行 §10.7 恢复判定；**不重放已提交动作**。
- 人工验证期间：预算/硬上限/夜间/睡眠/出口看守继续生效；软件不推进轮询节奏；夜间只看窗口置前、终端日志，不出声（§15.1）。

---

## 10. 守候调度器（`scheduler.py` / `releases.py` / `budget.py`）

### 10.1 常量与覆盖（移植 `V2/booking/release.py`）

- `WEEKLY`（`release.py:9-10`）：上海 `(0,15,0)`；北京 `(3,11,0)`；广州 `(1,10,0),(2,9,30)`；沈阳 `(3,12,0)`；武汉 `(3,16,0)`。
- 默认 `warmup=5m`、`window=30s`、`ready_lead=15m`、`regular=300s ± 30s`（配置可改，夜间校验用配置值）。
- `next_release(post, now, override)` 移植 `release.py:42-56` 语义；V3 另增 `releases_between(posts, now_lo, now_hi)` 返回区间内所有 `(post, Release)`，供预算与恢复判定。
- 时区：`CHINA = ZoneInfo("Asia/Shanghai")`。

### 10.2 双领馆调度（`posts` 长度 2 且 P-3 门槛通过）

状态：`rotation_index`（初始化：进入 `WATCH` 时读取当前页面领馆，若在 `posts` 中取该索引，否则 0；页面领馆由 `inspect_calendar` 返回的 `post` 确认，缺失时 0）；`last_switch_mono`；无 `fixed_until` 冗余变量。

每个 tick（用 `now_lb`）：

```
approaching = [(p, r) for p in posts for r in next_releases(p) if r.at - ready_lead <= now_lb < r.end]
if approaching:
    (target, r_target) = min(approaching, key=(r.at, posts.index(p)))
else:
    target = posts[rotation_index % len(posts)]; r_target = None
```

- **无临近放号**：A/B 轮转，每个"普通低频刷新周期"最多检查一个领馆；完成一次 `regular_refresh` 后 `rotation_index += 1`；窗口结束后的第一个普通周期恢复轮转。
- **临近放号固定（修 TD1-06）**：
  - `READY_CHECK` 到达 `r.at - ready_lead`（`now_lb`）时，若双领馆且当前页面领馆 != `target`：
    - 若距上次切换（`last_switch_mono`）≥ `poll_interval_seconds`（或从未切换）→ 立即执行一次 `select_post` 切换到 `target`，记 `last_switch_mono=now_mono`；随后 `wait_after_action(expect="calendar", rule)` 等待官网重载（≤20 秒）并重新核对领馆/团体/route；
    - 若不足一个轮询间隔 → 记录 `switch_deferred_for_interval` 异常日志，安排在 `last_switch_mono + poll_interval` 若早于 `r.at - warmup` 则到点切换；否则把切换合并进 T-5 预热动作（预热刷新用 `select_post` 代替 `page.get`）。**无论哪种路径，最迟 T-5 预热时必须已切到 `target`。**
  - 从 T-15 就位检查起直到 `r.end`，`target` 固定为下一放号领馆，不轮转；窗口内（`[r.at, r.end)`）**绝不切换**；
  - 进入快速读页前校验 `inspect_calendar` 返回的 `post == target`；若不符 → `PAUSED(EXIT_ONLY, reason="post_mismatch")`（不读错领馆）。
- **切换动作契约**：`inspect_calendar("select_post", rule)` 设置领馆下拉并派发 change；随后 `wait_after_action`；若返回 `wrong_group`/`post_missing` → 暂停 EXIT_ONLY；若 20 秒未出现目标领馆日历 → 暂停 EXIT_ONLY `post_switch_failed`；切换本身计为本次周期的刷新（不再叠加 `page.get`）。
- **`late_recovered` 切 post（修 TD1-06）**：若恢复时页面领馆 != `target` → `late_recovered` 导航使用 `select_post` 切换到 `target` + `wait_after_action`（作为唯一 1 次导航）；若已在 `target` → 用 `page.get(CALENDAR_URL, expect="calendar", rule)`（同样唯一 1 次导航）。
- **改签 + 双领馆**：允许配置，但要求 `P-2.observations.adapter.supports_post_switch is True`（§5.4 #11）；若探针不支持，校验拒绝并引用探针字段，而不是设计单方面禁止。

### 10.3 刷新计划（核心算法，修 TD1-13/TD1-14）

调度状态（内存 + 日志）：

- `last_refresh_mono`、`next_regular_due_mono`（下次普通刷新时刻）；
- 对每个 `(post, release.at)`：
  - `ready_checked_at∈bool`（T-15 就位检查已执行）
  - `warmup_attempted_at`（发起预热前先置 True）
  - `release_attempted_at`（发起放号刷新前先置 True）
  - `release_ok_at`（释放刷新导航成功返回终态后置；用于状态）
  - `late_recovered_used_at`（本 release 已用过 late_recovered；**发起前先置**）
  - `late_recovered_ok_at` / `late_recovered_failed_at`
  - `missed_reported_at`（同 release 只告警一次）
- 暂停/恢复 `pause_started_mono` / `pause_started_wall`（进入 MANUAL_WAIT/PAUSED 时记录；恢复时用）。

**普通刷新时间锚点**（修 TD1-13）：
- 每次成功 `regular_refresh` 后：`next_regular_due_mono = now_mono + poll_interval + jitter()`（`jitter() ∈ [-poll_jitter_seconds, +poll_jitter_seconds]`，`jitter=false` 为 0）。
- 放号窗口结束后（`now_lb >= r.end`）：`next_regular_due_mono = r_end_mono + poll_interval + jitter()`（**以窗口结束 T+window 为锚点**，与 §16.2 一致；不再以 T 为锚点）。
- 预热后至放号前抑制普通刷新。
- **预热避让**：若计算出的 `next_regular_due_mono` 落在 `[r.at_mono - warmup_mono - margin, r.at_mono - warmup_mono)`（`margin = max(poll_jitter_seconds, 60)` 秒）→ 直接顺延为 `r.at_mono - warmup_mono`（与预热合并为一次，不出现 1 秒内两次请求）。
- **暂停冻结节奏（修 TD1-14）**：进入 MANUAL_WAIT/PAUSED 时记录 `pause_started_mono`；恢复时：
  - 若恢复判定走 `late_recovered`/`missed`（窗口相关）→ 由 §10.7 接管，窗口结束后按 r.end 重锚；
  - 否则（窗口外恢复）`paused_dur = resume_mono - pause_started_mono`；若 `next_regular_due_mono` 非空则 `next_regular_due_mono += paused_dur`（保留暂停前剩余间隔，不会一恢复就刷新）；若为空则设 `resume_mono + poll_interval + jitter()`。恢复后至少先做只读恢复检查（§12.5），普通刷新仍按顺延后的时刻到来。

**每 tick 的 `due_action(now_lb, snap)`**（按优先级返回下一个动作）：

1. 若 `now_lb >= hard_cap` / 预算到期 → 由 `budget` 接管（§10.6），不返回刷新动作。
2. 取 `target` 及对应最近 `r`（§10.2）：
   - 若 `r` 处于窗口 `[r.at, r.end)`（`now_lb >= r.at` 且 `now_lb < r.end`）：
     - 若 `release_attempted_at(r.at)==False`：若 `now_lb >= r.at` → 返回 `release_refresh`（**发起前置位 `release_attempted_at`**；不提前抢跑）；
     - 否则若 `release_ok_at(r.at)` 且非暂停且 `late_recovered` 已处理 → 返回 `fast_read`（本地读页，间隔 `random.uniform(0.2,0.5)`；`jitter=false` 时 0.2）；
     - 否则等待/由 §10.7 恢复逻辑接管。
   - 若 `r` 在未来（`now_lb < r.at`）：
     - 若 `now_lb >= r.at - ready_lead` 且 `ready_checked_at == False` → 返回 `ready_check`（纯本地；必要时双领馆切换见 §10.2）；
     - 若 `now_lb >= r.at - warmup` 且 `warmup_attempted_at == False` → 返回 `warmup_refresh`（**发起前置位 `warmup_attempted_at`**；双领馆且页面不在 target 时用 `select_post` 代替 `page.get`）；
     - 若 `now_lb >= r.at - warmup`（预热已做）→ 抑制普通刷新，等待 `r.at`；
     - 否则按 `next_regular_due_mono` 判断普通刷新（若落在避让区间已顺延）。
3. 否则（无临近放号）：
   - 夜间休息或 `only_in_release_window=true` → 不安排普通刷新；
   - 否则 `now_lb >= next_regular_due_mono` → 返回 `regular_refresh`（发起后设 `next_regular_due_mono = None`，成功后再按上述锚点计算）。
- **启动先读**：进入 `WATCH` 时立即 `inspect_calendar("inspect", rule)` 一次（不刷新）；按结果筛选/处理；若成功读到日历/空，视为 `last_refresh_mono=now_mono`，`next_regular_due_mono = now_mono + poll_interval + jitter()`。
- **刷新动作执行**：`page.get(CALENDAR_URL, expect="calendar", rule)`（双领馆不匹配时 `select_post` + wait）；`PageNetworkError`/超时/分类 `network_error/blocked/site_error` → **单次即暂停**（§14），不重试。成功返回后清空 `skipped_days/observed_months/opened_days/date_only_seen`（§11.2），再进入读页。
- **放号刷新精度**：主循环等待用 `wait(next_due_mono - monotonic())`；当 `r.at_mono - monotonic() <= 2s` 时 tick 上限降为 0.1s；放号刷新在 `now_lb >= r.at` 后 ≤0.2s 内发起（最多晚 uncertainty ≤1.5s）。
- **快速读页期**：`[r.at, r.end)` 内只调用 `inspect_calendar("inspect", rule)`，间隔 `random.uniform(0.2,0.5)` 秒（落在 0.2~1s 内；`jitter=false` 0.2s）；不做 `page.get`/`open_calendar`/切换 post；唯一允许的站点请求是选日期/选时段/提交点击本身及 §10.7 的 1 次 `late_recovered`。窗口结束判定用 `now_lb >= r.end`（最多可多读 ≤1.5s，不提前截断）。
- 每次刷新写 `events.jsonl`：`{action:"regular_refresh|warmup_refresh|release_refresh|late_recovered|select_post", at, post, release_at, result}`。

### 10.4 就位检查（`READY_CHECK`）

- 触发：进入 `WATCH` 时一次；每个临近放号 `r.at - ready_lead` 首次到达（`now_lb`）时一次（每个 `release.at` 一次）；夜间结束（07:00 后首个 tick）一次。
- 动作（本地检查，**不发起 `page.get` 刷新**）：
  1. `inspect_calendar("inspect", rule)` / `gates` 当前页；
  2. 检查 `egress_fresh`、`relay.alive()`、登录态；
  3. 双领馆且 `target` 不同 → 按 §10.2 执行/安排 `select_post`（这是就位切换，不是刷新；若合并到预热则不在此重复切换）；
  4. 页面为 challenge/captcha/OTP → 转 `MANUAL_WAIT`，消息与 `status.detail` 包含 `距放号（<post> HH:MM）还有 X 分 Y 秒`（用 `now_lb` 计算；若已过/无则写"距下次放号还有…"）；
  5. 页面为登录页/掉线 → §9.3 登录或掉线重试；
  6. 页面为 home/非日历 → `open_calendar` 导航回日历（`page.get(CALENDAR_URL, expect="calendar", rule)`，属恢复导航，仅当前不在日历页时一次）；
  7. 页面为 calendar/empty/confirmation/choose_post 等 → 就绪；就位检查不刷新页面，因此 `skipped_days` 等筛选临时状态保留（仅成功刷新后清空）；记录 `ready_checked_at=True`（发起/完成后标记避免重复）。
- 验收 #11：T-15 页面为 challenge/登录页 → 立即进入 `MANUAL_WAIT`/登录，不等到 T-5；提醒 `strong`。

### 10.5 夜间休息

- 判定：`in_night(now)` 支持跨午夜（默认 `[23:00, 07:00)`）：进入用 `now_ub >= start`（提前 ≤1.5s 静音），退出用 `now_lb >= end`（不提前结束）；`enabled=false` 恒 False。
- 行为：不执行普通刷新/不放声；主循环 tick ≤1s；Relay + EgressMonitor 60s 采样照常运行；就位检查若落在夜间（如放号 07:05，T-15=06:50）仍做本地检查，若需人工仅窗口置前 + 日志/状态，声音延后。
- 夜间静默规则（修 TD1-20）：
  - **进程内事件**（`MANUAL_WAIT`、`PAUSED`、`missed_release_at`、出口熔断等保持进程存活的事件）：`AlertWorker` 不调用 osascript，只写 `run.log`/`events.jsonl`/`status`，加入 `deferred_alerts`；07:00 首个 tick 汇总发送一条 `strong` 摘要（列出待处理项），之后照常。
  - **致命退出事件**（自检失败、首屏 blocked/network_error、预算/硬上限停机）：进程需退出，无法延迟到 07:00；夜间仅写日志/状态/终端可见（不出声/不发通知），退出码 1。
  - **夜间出口熔断/睡眠检测**：立即 `relay.stop()`，进入 `PAUSED(EXIT_ONLY, reason=egress_*|system_sleep)`；**进程保持存活**（无任何页面/网络操作）到 07:00，记录 `deferred_alerts` 并在 07:00 发送 `critical` 告警摘要，随后等待人工回车退出（不会自动联网或继续操作）。
- 07:00 后首个 tick：结束夜间状态、执行一次就位检查、发送夜间汇总；若存在已恢复但夜间静默的 manual/暂停，按状态机继续并触发正常提醒。
- 夜间配置校验：拒绝 `[r.at-warmup, r.at+window]` 落入夜间的候选放号（§5.4 #10）。

### 10.6 会话预算与 lifetime 硬上限（`budget.py`，修 TD1-23）

- 起点：`session_start_mono` = 首次成功出口采样时刻；`budget_expires_mono = session_start_mono + max_session_minutes*60`；`hard_cap_mono = session_start_mono + (lifetime_minutes - 5)*60`；展示用 `budget_expires_at = clock.now + remaining`。
- 每 tick 判定（纯墙钟，不因暂停/夜间冻结）：
  ```
  if now_mono >= hard_cap_mono:
      stop_now("session_hard_cap", "critical")
  if now_mono >= budget_expires_mono and not allowed_extended:
      expiry_mono = budget_expires_mono
      candidates = [r for post in posts for r in releases_of(post)
                    if r.at - ready_lead <= expiry_wall <= r.end]
      if candidates:
          extend_until = min(min(r.end_mono for r in candidates), hard_cap_mono)
          if now_mono < extend_until:
              allowed_extended = True
              # 仅允许该窗口相关动作（预热/放号/快速读页/就位/核对），不安排新普通轮询
          else: stop_now("session_budget", "strong")
      else:
          stop_now("session_budget", "strong")
  elif allowed_extended and now_mono >= extend_until:
      stop_now("session_budget", "strong")
  ```
  - 窗口集合遍历**所有已配置领馆**（含 override），不是只按 target；多窗口重叠取最小 `r.end`。
- **`stop_now` 语义**：停止一切页面操作 → 尽力写证据落盘（含 `state.json` 副本，保留 `pending_intent` 不清除）→ `state.phase="paused"`（**非 done**），`status` 记录 `STOPPED/budget` → 提醒（夜间仅日志/状态）→ 按 `window_on_exit` 关/留 Chrome → `relay.stop()` → 终止 caffeinate → 退出码 1。下次启动因有 `pending_intent` 先做只读核对（§12.5）；若扩展期内正处于 `VERIFYING`，同样保留意图与证据。

### 10.7 人工验证/暂停跨放号（恢复判定，修 TD1-10）

恢复事件 = 离开 `MANUAL_WAIT`/`PAUSED`（或启动完成进入核对前）发生时。暂停/人工等待期间轮询节奏被冻结（§10.3），但 `r.at`、预算、硬上限、夜间按绝对时间继续。设恢复区间 `[pause_started_at, resume_at]`（重启场景 `pause_started_at` 取上次运行 `status.json.updated_at`，不可读则取 `resume_at`），用 `resume_now_lb = clock.now_lower()` 判定所有已配置领馆的 release `r`，取满足 `r.at - ready_lead <= resume_at` 且 `r.end >= pause_started_at` 的最近一个 `r`（同刻多领馆取 `r.at` 最晚/配置顺序）：

```
if resume_now_lb < r.end and r.at <= resume_at:          # 恢复时仍在 [r.at, r.end)
    if late_recovered_used_at(r.at) is None:
        late_recovered_used_at(r.at) = r.at              # 先置位（防二次）
        late_recovered_failed_at(r.at) = None
        late_recovered_at = r.at; late_recovered = True
        release_attempted_at(r.at) = True                # 占位，阻止 due_action 再发 release_refresh
        # 恰好 1 次导航：先只读 inspect 当前页
        #  日历页且 post != target → select_post(target) + wait_after_action(expect="calendar", rule)
        #  其余（日历且 post == target / 非日历页 / 未知）→ page.get(CALENDAR_URL, expect="calendar", rule)
        if 导航失败/超时/分类错误:
            late_recovered_failed_at(r.at) = now_mono
            release_ok_at(r.at) = False
            → PAUSED(EXIT_ONLY, reason="late_recovered_failed", level="strong")   # 不二次刷新
        else:
            release_ok_at(r.at) = True
            late_recovered_ok_at(r.at) = now_mono
            release_attempted_at(r.at) = True
            # 导航成功清空 skipped 等；若现在仍 now_lb < r.end → fast_read 本地读页；否则按普通节奏
    elif late_recovered_ok_at(r.at) is not None and resume_now_lb < r.end:
        # 本 release 已成功 late_recovered 过，再次暂停恢复：不得再刷新，直接本地 fast_read（若已过窗口见下）
        → fast_read（0 导航）
    elif late_recovered_failed_at(r.at) is not None:
        → PAUSED(EXIT_ONLY, reason="late_recovered_failed")   # 已失败过：绝不刷新
elif resume_now_lb >= r.end:
    if missed_reported_at(r.at) is None and late_recovered_used_at(r.at) is None and not release_ok_at(r.at):
        # 需求 §8.7：恢复时已过 release_at+30s → 记录 missed_release_at，强提醒，禁止事后补刷
        missed_release_at = r.at; missed_reported_at(r.at) = resume_mono
        alerts(strong, "已错过 <post> <r.at> 放号窗口（当前 <HH:MM:SS>），不补刷，按普通节奏继续")
    # 若本窗口已成功 release_refresh / late_recovered：不记 missed、不补刷；
    # 不刷新；暂停节奏按 §10.3 重锚（以 r.end 为锚点重算 next_regular_due）
```

- 判定范围与边界（简化实现约定）：`missed_release_at` 仅在恢复时最近一个 release 的窗口已过时记录（需求 §8.7 恢复语义；正常运行窗口自然结束不告警"missed"）；同一 `r.at` 只记一次。
- **`due_action` 排除已置位**：`release_attempted_at(r.at)` 在发起放号刷新/`late_recovered` 前先置位；`late_recovered_used_at` 在发起 `late_recovered` 前先置位。因此即使刷新失败暂停、再次恢复或继续循环，窗口内也不会出现第 2 次 `late_recovered`/`release_refresh` 导航。
- 若暂停发生在放号前并跨过整个窗口：恢复时 `resume_now_lb >= r.end` 分支 → 记 `missed_release_at`，0 次补刷，按普通节奏继续。
- 若暂停期间发生了放号刷新前的人工等待（未进入窗口即恢复）：正常流程执行；若进入窗口且 `release_attempted_at` 未置 → 恢复判定会走 `late_recovered` 或（若未暂停跨入窗口，正常 `due_action` 的 `release_refresh` 按 `now_lb>=r.at` 执行）。**关键不变量：每个 `r.at` 在窗口内至多 1 次 `release_refresh`/`late_recovered` 导航（成功或失败合计；`late_recovered` 只在恢复事件触发且每个 r.at 至多一次）。**

---

## 11. 筛选与命中（`filter.py`，修 TD1-01/TD1-02）

### 11.1 规则对象与 calendar payload

```python
POSTS_EN = {"上海":"SHANGHAI","北京":"BEIJING","广州":"GUANGZHOU","沈阳":"SHENYANG","武汉":"WUHAN"}
POST_ALIASES = [{"post": zh, "post_en": en} for zh, en in POSTS_EN.items()]

@dataclass(frozen=True)
class Rule:
    post: str                 # 当前 target 中文名
    post_en: str              # POSTS_EN[post]
    posts: tuple[str, ...]    # 配置顺序
    names: tuple[str, ...]    # ["SURNAME GIVEN", ...] 大写折叠空白
    start: str; end: str      # YYYY-MM-DD 或 ""
    blacklist: frozenset[str]
    parts: tuple[str, ...]    # morning / afternoon
    ranges: tuple[tuple[str,str], ...]
    route: str                # "auto" | "interview" | "waiver"
    route_verified: bool
    reschedule_max_date: str|None
    highlight: dict|None
    post_aliases: tuple[dict, ...]   # 五城中文/英文映射（appointment_status 用）
    def calendar_payload(self) -> dict:
        return {"post": self.post, "post_en": self.post_en, "posts": list(self.posts),
                "names": list(self.names), "route": self.route,
                "route_verified": self.route_verified, "highlight": self.highlight,
                "post_aliases": list(self.post_aliases)}
```

- `inspect_calendar(action, rule, pick)` 把 `rule.calendar_payload()` 作为第 2 参传给 `calendar.js`（3 参固定），`pick` 为第 3 参（`choose_day` 的 `{date}`、`choose_time`/`submit` 的 `{date, time_slot}`，其余 `{}`）。
- `post_en` 由 `POSTS_EN` 生成，供 `calendar.js:25 isPost` 接受英文/中英混合领馆选项（`SHANGHAI`、`SHANGHAI (上海)`、`上海`）。

### 11.2 筛选状态机（与 meiqian `worker.py:341-365` 语义一致，修 TD1-01）

状态 `ScreeningState`（在 `filter.py`，由 `booker`/`main_loop` 持有）：

```python
@dataclass
class ScreeningState:
    skipped_days: set[str] = field(default_factory=set)
    observed_months: set[str] = field(default_factory=set)
    opened_days: bool = False
    date_only_seen: str | None = None
```

- **重置**：每次成功刷新（regular/warmup/release/late_recovered）或 `select_post` 重载后：`skipped_days.clear(); observed_months.clear(); opened_days=False; date_only_seen=None`。`choose_day`/`choose_time` 触发的局部重绘**不清空** `skipped_days`（同 worker：只有 `page.get` 刷新才清）。

每 tick 读取 `sample = inspect_calendar("inspect", rule)`，`kind = sample.kind`；`days` **只使用 `sample.dates` 与 `rule` 计算**（不把 `sample.times` 跨日期使用）：

```python
def screening_step(sample, rule, state, now_lb) -> Decision:
    if sample is None or sample.kind in ("access","loading","route_unverified","route_mismatch","wrong_group","post_missing","site_*","payment_gate"):
        return handle_kind(sample)      # 各分支由 booker/state machine 处理
    if sample.kind == "empty":
        return Wait
    if sample.kind != "calendar":
        return handle_kind(sample)
    if sample.get("date_only") is not True:
        state.date_only_seen = None
    days = sorted(d for d in sample["dates"]
                  if valid_date(d, rule, now_lb) and d not in state.skipped_days)
    if not days:
        # 同 worker：翻月/打开日期控件/等待
        if sample.get("next") and sample.get("month") and sample["month"] not in state.observed_months:
            state.observed_months.add(sample["month"]); return Action("next_month")
        if sample.get("open_days") and not state.opened_days:
            state.opened_days = True; return Action("open_days")
        return Wait
    day = days[0]
    if sample["selected_day"] != day:
        # 先选日期；本轮不读 times（times 属于旧 selected_day）
        return Action("choose_day", {"date": day})
    # 仅当 selected_day == day 时，sample.times 才是该日期的时段
    times = [t for t in sorted(set(sample["times"])) if valid_time(day, t, rule, now_lb)]
    if times:
        t = times[0]
        if sample["selected_times"] != [t]:
            return Action("choose_time", {"date": day, "time_slot": t})
        if sample.get("submit"):
            return ReadyHit(Hit(post=rule.post, date=day, time_slot=t))
        return Wait
    # 该日期没有合格时段
    if sample["times"] or sample.get("full"):
        # 页面有可选但被偏好/名额过滤掉，或明确已满 → 跳过该日期，下一轮取下一日期
        state.skipped_days.add(day)
        return Continue
    if sample.get("date_only") and not (rule.parts or rule.ranges):
        if state.date_only_seen == day:
            return ReadyHit(Hit(post=rule.post, date=day, time_slot=""))
        state.date_only_seen = day
        return Wait
    if sample.get("next") and sample.get("month") and sample["month"] not in state.observed_months:
        state.observed_months.add(sample["month"]); return Action("next_month")
    if sample.get("open_days") and not state.opened_days:
        state.opened_days = True; return Action("open_days")
    return Wait
```

- 说明：`sample.times` 仅在 `sample.selected_day == day` 时参与 `valid_time`；最早日期无合格时段时加入 `skipped_days` 后下一轮自动取 `days[1]`（因 `days` 重新过滤掉 skipped），不会永远 `None`。若 `sample.times` 为空且 `full=false` 且非 `date_only`，沿用 worker 的翻月/打开日期控件/等待逻辑。
- `valid_date(d, rule, now_lb)`：合法 `YYYY-MM-DD`；`d >= now_lb.date().isoformat()`；`start <= d <= end`（空不限）；`d not in blacklist`；改签时 `d <= reschedule_max_date`。
- `valid_time(day, t, rule, now_lb)`：`datetime.combine(day, time, CHINA) > now_lb`（当天已过时段不算，保守下界避免误杀）；时段偏好：无偏好全通过；否则 `part in parts` 或存在 `lo <= "HH:MM" <= hi`（字符串比较同 `rules.py:43-53`）；只过滤不排序（`times` 已升序，取 `times[0]` 即最早）。
- 成员/领馆/名额仍由 `calendar.js` 前置校验：`wrong_group`/`post_missing` → 暂停；名额仅在表头匹配 `剩余名额|可用名额|Available|Slots Available` 时按 `remaining >= people.length` 排除不足行（`times` 不包含不足行）；无列不判满。`full` **保持 meiqian 原语义** `!busy && (insufficient || (disabledTime && !times.length))`：因名额不足导致 `times` 为空时 `insufficient=true` → `full=true` → 跳过该日期；若仍有部分合格时段则优先按 `times` 选择，不受 `insufficient` 影响。
- 选领馆：一次只面对 `rule.post`；多领馆轮转/固定由 `scheduler` 负责（§10.2）。

---

## 12. 自动提交、核对、成功收尾与崩溃恢复（`booker.py`）

### 12.1 命中处理时序（`HIT → SUBMITTING → VERIFYING`，修 TD1-19/TD1-25）

1. `screening_step` 返回 `ReadyHit(hit)`：
   - `alerts.raise_event("hit", "strong", f"命中：{hit.post} {hit.date} {hit.time_slot or ''}，正在提交")`；
   - 设置 `rule.highlight = {"date": hit.date, "time_slot": hit.time_slot, "kind":"hit", "text": f"命中：{hit.post} {hit.date} {hit.time_slot or ''}，正在提交"}`，之后每次 `inspect_calendar` 自动贴高亮/提示条（§15.3）。
2. **5 秒总预算**：`finish_deadline = monotonic() + 5.0`；本阶段每次 `run_js` 的超时取 `min(5.0, max(0.2, finish_deadline - monotonic()))`；任何等待循环也以 `finish_deadline` 为上限。若在写意图前超时/页面变化 → 清空 `rule.highlight=None`（下次 inspect 清理高亮/横幅），回 `WATCH` 继续筛选（未点击，无意图）。
3. 选中：
   - 若 `sample.selected_day != hit.date` → `inspect_calendar("choose_day", rule, {"date": hit.date})`；在下一次 `inspect` 循环等待 `selected_day == hit.date`（≤min(2s, 剩余预算)）；`changed`/页面变化/超时 → 回 `WATCH`（未写意图）。
   - 若 `hit.time_slot != ""` 且 `sample.selected_times != [hit.time_slot]` → `inspect_calendar("choose_time", rule, {"date":hit.date,"time_slot":hit.time_slot})`；等待 `selected_times == [hit.time_slot]` 且 `submit==true`（≤min(2s, 剩余预算)）；失败/变化 → 回 `WATCH`（未写意图）。
   - `date_only`：同 worker 两次连续读到同一 `date_only` 日期确认后才算选中（`date_only_seen` 已在 §11.2 实现；此处确认 `sample.submit` 与日期）。
   - 预算耗尽（`monotonic() >= finish_deadline`）且尚未写意图 → 回 `WATCH`（`highlight=None`）。
4. **写意图（必须 fsync 成功后才允许点击）**：
   ```python
   intent = {"id": uuid4().hex, "action": "book", "post": hit.post,
             "members": list(rule.names), "date": hit.date, "time_slot": hit.time_slot,
             "created_at": now_iso(), "criteria_fingerprint": fingerprint(rule), "run_id": run_id}
   state.set_pending_intent(intent)     # 原子 + fsync；status.state=SUBMITTING, intent_pending=true
   rule.highlight = {..., "kind":"submitting", "text": f"命中：{hit.post} {hit.date} {hit.time_slot or ''}，已提交，正在核对…"}
   ```
   写意图失败（磁盘异常）→ 不点击，暂停 `state_write_failed`（EXIT_ONLY）。
5. **点击提交**：`submit_call_started_mono = monotonic()`（**核对 60 秒起点**）；`result = inspect_calendar("submit", rule, {"date": hit.date, "time_slot": hit.time_slot})`（timeout 5 秒）。
   - `result == {"kind":"clicked"}`：脚本确认点击前条件满足并已调用 `buttons[0].click()` → 进入 `VERIFYING`；
   - `result` 是**明确结构化且属于预点击安全集合** `PRE_CLICK_SAFE_KINDS = {"changed","empty","choose_post","wrong_group","post_missing","loading","route_unverified","route_mismatch"} | {"site_challenge","site_blocked","site_rate_limited","site_network_error","site_unavailable"}`：证明脚本在点击前返回（meiqian `calendar.js:198` 返回 `changed` 早于 `click`）→ 原子清除意图 `state.clear_pending_intent(intent.id)`，`rule.highlight=None`，回 `WATCH`；若 kind 是 `site_blocked/site_rate_limited` 等则按 §14 熔断而非回 WATCH；
   - **其余一切**（`result is None`、超时、异常、或不在白名单的任何结构化返回，包括未知新 kind）→ 视为**可能已点击**：保留意图，进入只读 `VERIFYING`，绝不回 WATCH、绝不重点击。
6. 提交阶段预算/硬上限仍按 wall clock 生效：若恰在预算扩展窗口内允许完成核对到 `min(r.end, hard_cap)`；否则按 §10.6 `stop_now`（保留意图）。

### 12.2 只读核对（`VERIFYING`，上限 60 秒，修 TD1-03/TD1-18）

- 不变量：`pending_intent is not None` 期间**唯一允许的动作**是 `inspect_calendar("inspect"/"open_confirmation")` 与（改签）适配器只读检查；任何路径不得调用 `submit/choose_day/choose_time`。
- 起始：`verify_deadline = submit_call_started_mono + 60.0`。
- 每 tick（1 秒）：
  1. `inspect_calendar("inspect", rule)`：
     - `kind == "confirmation"`：核对成功条件（全部满足）：
       - `date == intent.date`；
       - `time_slot == intent.time_slot`（`date_only` 允许双方空串）；
       - `post == intent.post`（V3 `calendar.js` 确认页返回规范化 `post: rule.post`；若缺 `post` 字段 → 视为 `unverified_confirmation`，不判成功）；
       - `members` 集合等于 `rule.names`（脚本已按 `same(names, rule.names.map(norm))` 校验并返回 `members` 规范化数组）；
       - `reference` 合法（`^[A-Z0-9-]{5,64}$`）；
       - `route`：`sample.route || rule.route` 等于 `rule.route`（`route_mismatch` 由脚本先返回；generic 标题在 `route_verified=true` 时由 V3 脚本回填 `rule.route`，缺省再 fallback `rule.route`）；
       - 全部满足 → `finalize_success(intent, sample)`；字段不一致 → 暂停 `confirmation_mismatch`（保留意图，EXIT_ONLY，不判成功）。
     - `kind == "unverified_confirmation"` → 暂停 `unverified_confirmation`（保留意图，EXIT_ONLY，不判成功，不重试提交）。
     - `kind == "route_mismatch"` / `wrong_group` / `post_missing` → 暂停（保留意图，EXIT_ONLY）。
     - `kind in {"calendar","empty","choose_post"}` → 调用 `inspect_calendar("open_confirmation", rule)`（每秒最多 1 次；页面内点击，不 `page.get`），等待确认页（同 worker `pick` 分支只读）；
     - `kind == "access"` → 用 `gates` 分类：登录页/挑战/blocked/network_error → 暂停（核对阶段不自动登录/不处理验证，保留意图，人工接管）；否则继续尝试 `open_confirmation`；
     - `blocked/network_error/challenge/site_*` → 按 §14 熔断（保留意图）；
     - 其余（loading/unknown/None）→ 继续等。
  2. `monotonic() > verify_deadline` 且仍未确认 → 暂停 `submission_unclear`（保留意图，ENTER_RECHECK；提示"提交结果不明，请人工核对官网；程序不会重复提交"）。
- 改签场景的核对与旧 reference 判定见 §13.4 统一评估器。

### 12.3 成功收尾（`finalize_success`）

1. 证据（先落盘再改状态）：
   - `confirmation.png`：`page.get_screenshot(as_bytes="png", full_page=True)`；
   - 再次 `inspect_calendar("inspect", rule)`，与确认样本一致（允许仅时间戳/动态元素差异的字段级一致：kind/date/time_slot/post/reference/members/route 相同）才继续；页面跳变则回核对循环/暂停；
   - `confirmation.json`（`kind,post,members,date,time_slot,reference,route,url,checked_at`）、`confirmation.txt`（确认页可见文本关键段）。
2. 原子更新 `state.json`（fsync）：
   - `phase="done"`, `done_at=now`, `official_booking={action,intent..., route, confirmed_at, evidence_dir}`, `pending_intent=None`；
   - 若 `action=="reschedule"`：**同一事务**里 `reschedule.current_appointment = 新预约`、`reschedule.reschedules_remaining -= 1`、追加 history。
   - 拷贝最终 `state.json` 到 `runs/<ts>/state.json`（0600）。
3. 页面提示条更新为成功态（`rule.highlight = {"kind":"success","text":"已确认预约 ..."}`，一次 `inspect` 贴条）。
4. 提醒：`alerts.raise_event("success", "critical", "预约成功：<post> <date> <time>，确认号 <ref>，请保存确认单（证据目录 runs/<ts>/）")`。
5. 彻底停机：`status.state=DONE` → 关 Chrome（`window_on_exit`）→ `relay.stop()` → caffeinate 退出 → 退出码 0。**不再守候。**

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
2. **`appointment_status`（V3 `calendar.js` 新动作，修 TD1-18）**：从登录后的首页或 schedule 页执行只读检查，`inspect_calendar("appointment_status", rule)`，返回：
   ```json
   {"kind":"appointment_status", "status":"confirmed|has_confirmation_link|no_appointment|indeterminate",
    "confirmation": {"post":"上海","members":["LI TEST"],"date":"...","time_slot":"...","reference":"...","route":null},
    "link_selector": "...|null", "detail": "..."}
   ```
   DOM/文案判据：
   - **confirmed**：当前页标题/内容命中确认页标题正则（generic/interview/waiver）；用确认解析逻辑（**不要求 `rule.post`**，改用 `post_aliases` 把页面领馆文本映射为中文五城；无法映射 → `indeterminate`）解析 `members/date/time_slot/reference`；任一必需字段缺失/不一致/有取消文案 → `indeterminate`；
   - **has_confirmation_link**：页面存在认证正信号（同 §9.1 第 9 条）或日历页已渲染，且存在可见确认入口（`a/button` 文本匹配 `确认单|确认预约|确认信|Appointment Confirmation|Print Confirmation|Confirmation Letter` 或 href 含 `/confirmation`）；返回 selector，Python 随后调用既有 `open_confirmation`（页面内点击，只读）后重新解析为 confirmed/indeterminate；
   - **no_appointment**：满足全部：认证正信号存在、页面无任何确认入口/确认标题、页面无 busy/spinner（`[aria-busy=true],[role=progressbar]` 不可见或不存在）、连续 2 次间隔 1 秒的 `appointment_status` 读取结果一致且均为无确认 → `no_appointment`；否则 `indeterminate`；
   - **indeterminate**：loading/未渲染完成/在登录页/挑战页/blocked/网络错误/超时（观察上限 20 秒）或上述任何不明确情形。
   - `confirmation.members` 返回规范化姓名数组；`post` 为映射后的中文 canonical；`route` 仅标题明确时返回（访谈/免面），generic 返回 null（Python 匹配时若为 null 可用 `rule.route`/记录值回退，但仅当其他字段全匹配）。
3. 按模式判定（统一入口 `recover_decide(state, appointment_status, rule, adapter)`）：
   - 有 `pending_intent`：
     - `action=="book"`：`confirmed` 且字段匹配意图（post/members/date/time_slot；route 若返回则需等于 `rule.route` 或意图记录 route）→ 成功收尾（§12.3）；`confirmed` 但不匹配 → 暂停 `confirmation_mismatch`；`unverified/indeterminate/has_confirmation_link 打不开/no_appointment` → 暂停 `submission_unclear`（保留意图，不重复点）；
     - `action=="reschedule"`：调用 §13.4 `evaluate_reschedule_outcome(page, intent, adapter)`（读取新确认 + `adapter.read_old_reference_state`），按结果表执行（可能成功收尾/暂停/最高告警）；
   - 无 `pending_intent`，非改签：
     - `confirmed` 且匹配 `official_booking`（post/members/date/time_slot/reference；route 若返回需一致）→ 标记 done，提示退出；
     - `confirmed` 但不匹配（来源不明）→ 暂停 `existing_appointment_unknown`（EXIT_ONLY，绝不提交/取消）；
     - `has_confirmation_link` 打不开/`indeterminate` → 暂停 `existing_status_unclear`（EXIT_ONLY）；
     - `no_appointment` → 继续；
   - 无 `pending_intent`，改签：
     - 先做双源校验（§13.2）；`confirmed` 必须等于 `reschedule.current_appointment` 全字段（post/date/time_slot/reference/members）→ 否则暂停 `reschedule_current_mismatch`；`no_appointment`/`has_confirmation_link` 打不开/`indeterminate` → 暂停 `reschedule_current_unclear`；
4. 恢复检查只做 `inspect`/`appointment_status`/`open_confirmation`/`open_calendar` 导航，绝不提交或修改官网数据。
5. 通过后记录实际 `route`（首次日历样本的 `route` 写入 `rule.route` 与 `route_verified=True`）、初始化 `rotation_index`（§10.2）、清空筛选状态、进入 `WATCH`（或 `WAITING_START`）。**不得清除 `pending_intent`**（只能由成功收尾或明确预点击返回清除）。

---

## 13. 改签（`reschedule.py`，仅 `reschedule.enabled=true` 且 `probes/P-2.json` 通过时可达，修 TD1-12/TD1-24/TD1-29）

### 13.1 适配器边界（等 P-2 校准真实官网）

```python
class RescheduleAdapter(Protocol):
    def verify_current(self, page, rule, expected) -> bool | None      # 只读核对当前预约全字段；None=不确定
    def open_entry(self, page) -> None                                  # 进入"更改预约"（P-2 记录入口）
    def submit_intent(self, page, intent, hit) -> dict                  # 走官网改签提交，返回 clicked/changed/mismatch/timeout...
    def read_old_reference_state(self, page, old_ref) -> "present|gone|unknown"  # 只读；必要时只读导航到预约记录
```

- `ProbeConfiguredAdapter`：参数全部来自 `probes/P-2.json` 的 `observations.adapter`（必填键见 §5.3）：`entry`、`confirmation_detection`、`old_reference_check`、`supports_post_switch`；P-2 未通过时配置校验拒绝，适配器不实例化。
- 离线测试用 `FakeRescheduleAdapter` 覆盖全分支；真实适配器在 P-2 完成后补齐并人工低频验证。

### 13.2 状态双源（`state.reschedule`，全字段比较）

- 首次启用：`state.reschedule is None` → 写入配置的 `current_appointment`（`members` 固化自全局/配置）、`reschedules_remaining`、`bootstrap_from_config_at=now`。
- 之后每次启动（`phase != done`）：读状态与配置比对**全部字段** `current_appointment.post/date/time_slot/reference/members`（顺序无关集合比较）与 `reschedules_remaining`；任一不一致 → 暂停 `config_state_mismatch`（EXIT_ONLY，提示"配置与状态不一致，请人工决定采用哪个；程序不会静默回滚次数或覆盖状态"）；不自动覆盖任何一方。
- 计数只在成功收尾的同一原子写中 `-1`；崩溃重启不会重复扣减。

### 13.3 改签筛选与提交（修 TD1-12）

- 筛选追加约束：`new_date <= current_appointment.date - min_advance_days`（按日历日，只比日期忽略时段）；仍受日期范围/黑名单/时段偏好/名额/成员约束。
- 命中后顺序（**严格顺序**）：
  1. 通过 `adapter.open_entry` 进入改签流程（如页面需要），选中新日期/时段（复用 §12.1 选中步骤与 5 秒预算；命中高亮同 §15.3）；
  2. **写意图前再次 `adapter.verify_current(page, rule, state.reschedule.current_appointment)` 只读核对当前预约全字段（post/date/time_slot/reference/members）**；返回变化/`False`/`None` → **不写意图**，暂停 `reschedule_current_changed`（EXIT_ONLY）；
  3. 核对通过才 `state.set_pending_intent({action:"reschedule", previous_reference: old_ref, ...})`（fsync）；
  4. 立即 `adapter.submit_intent(...)`；`clicked`/`None`/未知 → `VERIFYING`（只读，≤60s，起点同 §12.1 的 `submit_call_started_mono`）；明确未点击且无副作用的结构化返回 → 清意图回 WATCH（仅白名单；不确定一律保留意图核对）。
- 若当前预约领馆与目标领馆不同（如现约广州想改上海）：`current_appointment.post` 只要求为五城之一，**不要求属于目标 `posts`**；双领馆+改签组合允许但受 P-2 `supports_post_switch` 约束（§5.4 #11）。

### 13.4 统一结果评估（VERIFYING 与 RECOVERY 共用，修 TD1-29）

```python
def evaluate_reschedule_outcome(page, intent, adapter, rule, st) -> Outcome:
    new = read_new_confirmation(page, rule)       # confirmed(match/mismatch) | unverified | absent
    old = adapter.read_old_reference_state(page, intent["previous_reference"])  # present/gone/unknown
    ...
```

| 新预约状态 | 旧 reference | Outcome | 动作 |
| --- | --- | --- | --- |
| confirmed 且全字段匹配意图 | gone | success | §12.3 成功收尾（同事务扣减次数） |
| confirmed 且全字段匹配意图 | present | `reschedule_old_still_present` | 暂停 EXIT_ONLY（绝不自动取消） |
| confirmed 且全字段匹配意图 | unknown | `reschedule_old_state_unknown` | 暂停 EXIT_ONLY |
| confirmed 但字段不匹配 | 任意 | `confirmation_mismatch` | 暂停 EXIT_ONLY（保留意图） |
| unverified_confirmation / indeterminate | gone | **`reschedule_old_gone_new_unconfirmed`** | **critical 最高级熔断告警**（提示立即人工核对官网/必要时联系领馆；不重试、不判成功） |
| unverified_confirmation / indeterminate | present/unknown | `unverified_confirmation` | 暂停 EXIT_ONLY（保留意图） |
| absent（no_appointment/无确认链接） | gone | **`reschedule_old_gone_new_unconfirmed`** | **critical 最高级熔断告警** |
| absent（no_appointment/无确认链接） | present/unknown | `submission_unclear` | 暂停 ENTER_RECHECK（保留意图，人工回车只重跑只读评估） |

- 评估在 60 秒核对期内周期执行；旧 reference 检查若需要只读导航，走适配器定义的只读页面/按钮，不做提交类操作；超时仍未确认新预约但旧已 gone → 最高告警；60 秒到期仍不明 → 按上表最接近状态处理（至少 `submission_unclear`，不得判成功）。

---

## 14. 熔断、人工恢复与异常处理矩阵

### 14.1 状态与统一机制

- `PAUSED` 字段：`reason`、`level`（strong/critical）、`resume_policy`：
  - `MANUAL_WAIT`：页面自动恢复（challenge/captcha/OTP）→ 自动继续；
  - `ENTER_RECHECK`：人工在终端按回车 → 重新做只读恢复检查（§12.5）/状态相关只读核对，通过才继续；
  - `EXIT_ONLY`：人工按回车或 Ctrl+C → 保存状态、关闭资源、退出（需重启）。
- 统一动作：记录事件与证据（截图/页面文本/状态快照，尽力而为）→ `status.last_error` → `alerts` → 停止页面自动操作（保留窗口与现场）。出口/睡眠类先 `relay.stop()`。
- **不自动重试**：任何异常路径不循环重试同一网络请求；`ENTER_RECHECK` 只有人工回车才重新只读核对。
- Ctrl+C / SIGTERM：主循环捕获 → 保存状态（不丢已写意图）→ 拷贝 `state.json` 到运行目录 → 关闭资源（按 `window_on_exit`）→ 退出码 130/0。

### 14.2 异常→动作对照（对齐需求 §9 全表）

| 场景 | 判定来源 | 级别/恢复策略 | 动作要点 |
| --- | --- | --- | --- |
| 配置/环境校验失败、时钟无法估算、防休眠失败、profile 锁、单实例 | §6 | strong / — | 不打开浏览器，退出 1（夜间仅日志/终端） |
| 首屏 blocked | §8.4 | strong / — | 关窗口 + relay.stop() + 提示换 session/供应商 + 退出 1 |
| 首屏 network_error（含超时/site_error/unobserved） | §8.4 | strong / — | 关窗口 + relay.stop() + 通知 + 退出 1 |
| 首屏 challenge | gates | strong / MANUAL_WAIT | 置前+强提醒，人工完成后继续登录 |
| 运行期页面加载/刷新网络错误、超时（单次） | `PageNetworkError` / classify `network_error` | strong / EXIT_ONLY | 立即暂停，不重试刷新；提示确认代理后重启并先核对官网状态 |
| 出口采样过期(>85s)/失败/IP 变化/Relay 租约到期 | EgressMonitor | strong / EXIT_ONLY | 立即 `relay.stop()` + 暂停；通知含新旧 IP/过期时长；重启换 session；夜间保持进程到 07:00 汇总 |
| 系统睡眠/唤醒检测 | §6.3 | critical / EXIT_ONLY | 立即 `relay.stop()` + 暂停 + 通知 |
| caffeinate 进程退出/断言消失 | power | critical / EXIT_ONLY | 暂停 + 通知"防休眠失效" |
| 会话预算到期/硬上限 | budget | strong(critical hard cap) / — | §10.6 立即停机（扩展窗口除外）+ 提醒"换新会话重启"；保留意图 |
| Cloudflare/Turnstile 挑战 | gates/login.js | strong / MANUAL_WAIT | 置前+强提醒；不自动点击；人工完成后继续，不重放提交 |
| atlasCaptcha | login.js | strong / MANUAL_WAIT | 不自动打码/不自动填充；提示人工；恢复后继续 |
| KBA 未匹配/多命中/被拒/预填冲突 | login.py/login.js | strong / EXIT_ONLY | 暂停不空转（不移植 3 轮重试）；提示补答案/人工处理后重启 |
| 邮箱 OTP | login.js | strong / MANUAL_WAIT | 置前+强提醒；人工在窗口完成整个 OTP 步骤；检测离开后继续 |
| 登录掉线 | login.js | strong / 见 §9.3 | 无验证/无 OTP/无冲突/未重试过 → 自动重试 1 次；否则暂停/人工 |
| 登录账密/验证码错误、预填冲突 | login.js | strong / EXIT_ONLY | 暂停，绝不覆盖、不自动重试账密 |
| Access Denied / HTTP 401/403/429 / 限流 / 1015 / 1020 | gates/login.js/calendar | strong / EXIT_ONLY | 立即暂停，不刷新重试；提示人工确认稍后重启 |
| 团体成员不符 `wrong_group` / 领馆缺失 `post_missing` / `route_mismatch` / 切领馆失败 | calendar.js/login | strong / EXIT_ONLY | 暂停，不自动继续 |
| 页面改版/无法识别日历 | 看门狗（连续 60 秒无进展） | strong / ENTER_RECHECK | 暂停 + 截图/页面文本；人工检查页面后回车再核对 |
| 提交点击超时/结果不明 | booker | strong / ENTER_RECHECK（只读） | 停点；只读核对 ≤60 秒；`unverified_confirmation`→暂停不判成功；`submission_unclear`→暂停保留意图；回车只重跑只读核对，永不重复提交 |
| 改签当前预约变化/旧预约残余/旧消失新未确认 | reschedule | strong/critical / EXIT_ONLY | 见 §13.4；旧消失新未确认 = **critical 最高级告警** + 停止一切自动操作 |
| 配置与状态双源不一致 | state | strong / EXIT_ONLY | 暂停人工决定，不静默覆盖/回滚 |
| 预约成功 | booker | critical / — | 证据 → done → 强提醒 → 彻底停机（退出 0） |
| 人工暂停/主动停止（Ctrl+C） | 信号 | — | 保存状态（含意图）→ 拷贝 state.json → 按 `window_on_exit` → 退出 |

### 14.3 页面无法识别看门狗（60 秒）

- 仅在 `WATCH`/`VERIFYING` 中计算：`progress_key = (kind, repr(sample), len(skipped_days), len(observed_months), bool(pick))`（沿用 `worker.py:393-397`）；若 `progress_key` 变化则重置 `progress_since_mono`；当 `kind` 为 `unrecognized_calendar`/`loading`/连续 `None` 且 `monotonic()-progress_since_mono > 60` → 暂停 `ENTER_RECHECK` + 证据（`page-unrecognized.txt`、截图）。
- 人工等待、系统正常导航加载（≤20 秒）不计入看门狗；`access/confirmation/payment_gate` 不计入（各自分支处理）；`payment_gate` 直接转 `PAUSED(EXIT_ONLY, reason="payment_gate")`（V3 不负责缴费，需求 §2.2）。

### 14.4 全局守护与墙钟

- 主循环每 tick 无条件执行 `global_guards()`：停止信号 → 睡眠/唤醒检测（§6.3）→ 预算/硬上限（§10.6）→ `EgressSnapshot.breaker` → `relay.alive()`/`egress_fresh()`（页面动作前 `PageGuard.require_safe()`）→ caffeinate 周期断言（每 60s）→ 夜间标志 → 提醒心跳。任何状态（含 `MANUAL_WAIT`/`PAUSED`/`WAITING_START`）下都运行。
- 页面前安全检查：统一 `PageGuard.require_safe()`（§7.3），不只看 egress 时间戳，也看 Relay 存活与 breaker。
- 夜间致命/非致命事件处理见 §10.5 与 §15.1。

---

## 15. 提醒、页面高亮、脱敏与证据

### 15.1 提醒器（`alerts.py`，修 TD1-16/TD1-20）

- 级别：`info`（仅日志）、`strong`（系统通知 + 声音 "Glass" + 终端醒目行，重复）、`critical`（通知 + 声音 "Basso" + 终端，重复；用于预约成功、改签最高告警、硬上限、睡眠/防休眠失效）。
- 事件与级别：命中（即将提交）`strong`；人工验证请求 `strong`；首屏 blocked/network_error `strong`；自检失败 `strong`；页面网络错误/无法识别 `strong`；出口 stale/mismatch `strong`；改签旧消失新未确认 `critical`；改签旧仍在 `strong`；预约成功 `critical`；会话预算到期 `strong`、硬上限 `critical`；错过放号窗口 `strong`。
- 实现：
  - `osascript -e 'display notification "<redacted message>" with title "美签守候 V3" sound name "Glass|Basso"'`（转义沿用 `manual_verification._quote` 并补全单引号/换行处理）；终端打带时间前缀醒目前缀。
  - 重复：`AlertWorker` 线程维护 `{event_id, level, message, created_mono, repeats, deferred}`；每 `alert_repeat_seconds`（30）重复，直到 `resolve_event(event_id)`（任务恢复/确认）、`ack_all()`（终端回车）或达到 `alert_max_repeats`（20）/次；同一事件不叠加多个重复器。
  - 夜间静默：夜间 `AlertWorker` 不调用 osascript（不发通知/声音），仅写 `run.log`/`events.jsonl`/`status`，加入 `deferred_alerts`；07:00 首个 tick 发一条 `strong` 汇总（列出待处理项/延迟事件）；致命退出事件按 §10.5 直接退出不 deferred。

### 15.2 脱敏（`redact.py`，修 TD1-26）

- `Redactor` 注册秘密值：`USVISA_PASSWORD`、所有安全答案值、`IPROYAL_PASS`、拼接后的代理密码、`PROXY_PASS`；长值优先替换为 `[REDACTED]`。
- 应用于：`run.log`/`events.jsonl` 文本、通知/终端消息、`status.json` 文本字段、异常字符串与 traceback（`traceback.format_exception` 后再 redact）、状态快照文件（已排除秘密字段）。
- 禁止记录：`run_js` 参数（KBA 答案/账密仅经参数传递，日志只记 action 与耗时）；`login.js inspect` 只返回布尔/分类（不返回预填值/KBA 已有值）；`config`/`secrets` 原值；JS 异常原文（`Page.run_js_raw` 转 `PageActionError(action, type_name)`）。
- 秘密对象 dataclass `repr=False`/自定义 `__repr__` 只输出占位符。
- 页面文本只在异常/证据文件保存（目录 700/文件 600），不写入 `status.json`/通知。

### 15.3 页面高亮与顶部提示条（`calendar.js`，修 TD1-18）

- 注入自有节点/类名（前缀 `usvisa-v3-`），不改官网节点层级、不改表单结构/数据：
  - `<style id="usvisa-v3-style">`：`.usvisa-v3-hit { outline: 3px solid #e53935 !important; box-shadow: 0 0 0 3px rgba(229,57,53,.35) !important; }`、`.usvisa-v3-banner { position:fixed; top:8px; left:50%; transform:translateX(-50%); z-index:2147483647; pointer-events:none; background:#b71c1c; color:#fff; padding:10px 18px; font:600 15px/1.4 -apple-system,'PingFang SC',sans-serif; border-radius:6px; box-shadow:0 2px 10px rgba(0,0,0,.35); white-space:nowrap; }`、`.usvisa-v3-banner.success { background:#1b5e20; }`。
  - `<div id="usvisa-v3-banner" class="usvisa-v3-banner [success]" role="status">文本</div>` append 到 `document.body`（固定定位、`pointer-events:none`）。
- 每次脚本入口调用 `applyHighlight()`：`rule.highlight == null` → 移除自有 class/banner；否则匹配日期/时段控件加 `.usvisa-v3-hit`，banner 不存在则重建/更新文本；重渲染后旧节点丢失，下次 `inspect` 自动重贴。
- **清理/状态时机**：
  - `hit`：`kind:"hit"` 文案"命中：… 正在提交"；
  - 选中失败/超时回 `WATCH`（未写意图）：`rule.highlight = None`，下次 inspect 清除；
  - 写意图/提交后：`kind:"submitting"` 文案"已提交，正在核对…"；
  - 成功：`kind:"success"` 文案"已确认预约 …"；
  - 暂停/熔断：`kind:"paused"` 文案"已暂停：<原因简述>（命中项保留高亮）"，保留命中日期/时段高亮（辅助人工），不再显示"正在提交"；恢复进入新 WATCH 时清空 `highlight=None`。
- 高亮不影响识别/点击：所有控件查找排除 `#usvisa-v3-banner`/`.usvisa-v3-*`；banner `pointer-events:none`；验收 #18 验证重渲染后 class 与 banner 自动恢复且提交成功。

### 15.4 证据与原子写（`evidence.py`，修 TD1-18/TD1-22）

- 每次运行 `runs/<YYYYMMDD-HHMMSS>/`（0700），文件 0600；
- 写入：`status.json`、`run.log`、`events.jsonl`、`screenshots/first-screen.png`、`after-login.png`、`hit-<HHMMSS>.png`、`after-submit.png`、`confirmation.png`、`anomaly-<reason>.png`、`page/anomaly-<reason>.txt`、`confirmation.json`、`confirmation.txt`、`state-snapshots/<reason>.json`、**`state.json`（最终状态副本：成功收尾、暂停/停止、Ctrl+C、自检失败后如有状态时写入）**；
- **原子写与 fsync 边界**：
  - `atomic_write_text/bytes/json(path, data, fsync=True)`：同目录 `NamedTemporaryFile` → `os.chmod(0o600)` → write+flush → `fsync(fd)` → `os.replace` → `fsync(dir)`；
  - `state.json`、`pending_intent`、`confirmation.json/.png/.txt`、`state.json` 副本、`state-snapshots/*` 必须 `fsync=True`；
  - `status.json` 心跳（1 秒/字段变化）用 `fsync=False` 原子写（避免 3600 次/小时 fsync 和目录 fsync），仅崩溃后状态可能落后 ≤1 秒，可接受；
  - `run.log`/`events.jsonl` 行缓冲 flush（不逐行 fsync）。

---

## 16. 关键时序

### 16.1 启动到守候

```
parse config/env → §5.4 全量校验 → done 检查 → flock → Chrome 检查 → 清残留自有 Chrome
→ profile SingletonLock 检查 → caffeinate + 存活/pmset 断言
→ Relay.start（租约看守线程已启动，lease=None）
→ 出口采样1（成功→session_start_mono, relay.set_lease(+lifetime)）→ ≥1s → 出口采样2
→ 校验一致/预期IP/耗时≤10s → 时钟估算（Date 头或 sntp）→ EgressMonitor 启动
→ 拉起可见 Chrome（经 Relay）→ page.get(SignIn) 首屏分类
→ [challenge 人工 / blocked·network_error·超时 停机]
→ LOGIN（账密→KBA/OTP/Captcha/CF 人工门→条款→home；公开首页→SignIn）
→ RECOVERY（appointment_status + 双源/意图核对）→ 记录 route、初始化 rotation
→ manual_start? 等待回车
→ READY_CHECK（启动就位检查）→ WATCH（先本地 inspect 一次，不刷新）
```

### 16.2 放号窗口（单领馆，无异常）

```
T-15m  就位检查（本地 inspect + 出口新鲜度；必要时人工，消息含剩余时间；双领馆按 §10.2 切换）
T-5m   预热刷新 page.get(CALENDAR) 恰好 1 次（双领馆 select_post 则替代 page.get；失败→单次暂停并置 attempted）
T      放号刷新恰好 1 次（仅 now_lb >= T 才发起；置 attempted 后执行；失败→单次暂停）
T..T+30s  本地 inspect 循环 0.2~0.5s（无 page.get/无切换 post；直到 now_lb >= r.end）
          命中 → 高亮+提示条 → choose_day → choose_time（≤5s）→ 写意图(fsync) → submit（run_js 5s）
          点击成功/结果不明 → VERIFYING 只读核对 ≤60s（从 submit 调用前起算）→ 成功收尾或暂停
T+30s  下一次普通刷新 = T+30s + 5m ± 30s 抖动（预热避让/暂停冻结规则见 §10.3）
```

### 16.3 人工验证跨放号（含放号刷新已完成的情况）

```
T-2m（假设）页面出现 CF 挑战 → MANUAL_WAIT（记录 pause_started_at），置前+强提醒
T+10s 人工点完，挑战清除 → 恢复判定：resume_now_lb ∈ [T, T+30s) 且 late_recovered_used_at(T) 为空
      → 先置 late_recovered_used_at=T、release_attempted_at=T，late_recovered=true
      → 恰好 1 次导航：若页面不在 target 则 select_post+wait 否则 page.get(CALENDAR)
      → 成功：若仍 now_lb < T+30s 进入本地 fast_read；否则普通节奏
      → 失败/超时：PAUSED(late_recovered_failed)，本 release 不再刷新
若 T+45s 才恢复 → resume_now_lb >= T+30s → missed_release_at=T，强提醒"错过窗口"，0 次补刷
```

---

## 17. 可观测性与日志事件

- `events.jsonl` 事件类型（每条含 `at`, `mono`, `run_id`, `type`, `data`，经 Redactor）：
  `self_check`, `first_screen`, `login_step`, `manual_wait_start/end`, `ready_check`, `refresh`
  （`kind=regular|warmup|release|late_recovered|select_post`, `post`, `release_at`, `result`）,
  `inspect_kind`, `screening_skip`（`skipped_days`）, `hit`, `intent_written/cleared`, `submit_clicked`,
  `verify_result`, `egress_sample/verdict`, `sleep_detected`, `budget_state`, `night_enter/exit`,
  `clock_anchor/clock_uncertain`, `pause/resume`, `alerts_deferred/flush`, `stop`, `done`。
- 日志级别：INFO 正常状态变化；WARNING 降级（国家不符、时钟偏移 >2s、`clock_uncertain`、断言降级、`switch_deferred_for_interval`）；ERROR 熔断。

---

## 18. 模块移植/改造对照（与需求 §13 对应）

| V3 模块 | meiqian 对应 | 方式 | 改造点/证据 |
| --- | --- | --- | --- |
| `relay.py` | `V2/verify_browser_wall/relay.py` | 复制+改造 | 保留转发/认证/stop/lease；新增单调时钟 `set_lease` 与总是启动的 `_expire`、`alive()`；**V3 永不调用 `set_upstream`**（静态测试） |
| `proxy.py` | `browser_session.py:read_proxy_config`、`scripts/local/check_iproyal.py:48-50` | 改造 | 新增 `PROXY_PASS_MODE=base|assembled`、IPRoyal 内存拼接、`session=per_run|fixed`、lifetime/max_session 推导校验、静态/动态网关校验沿用；秘密对象 repr 隐藏 |
| `egress.py` | `egress_health.py`、`browser_session.py:lookup_egress` | 改造 | 保留 60s/85s；新增 `probe_egress` 返回 IP/国家/Date/耗时、启动两次采样 ≥1s/≤10s、不可变 `EgressSnapshot`、mismatch/stale/lease 到期直接 `relay.stop()`、Date 供时钟锚定 |
| `clock.py` | 无 | 新增 | 单调时钟 + 不可变锚点；低 uncertainty 过滤；`now_lower/now_upper` 保守边界；15 分钟复测；sntp 兜底 |
| `browser.py` | `browser_session.open_chrome`、`step2/browser_session.owned_browser` | 改造 | 新增 Relay 代理接线（booking 主链原未接）、可见 Chrome、`--usvisa-v3`、profile_mode、SingletonLock、白名单守卫、`Page.get` 等待就绪、多参 `run_js`、`PageGuard` |
| `gates.py` | `V2/verify_browser_wall/site_check.py` | 复制+扩展 | 复用 `PAGE_SNAPSHOT/classify_page`；挑战文案改人工语义；增加 1015/1020 等阻断预判；不自动点击 |
| `login.js`/`login.py` | `b2c.py`（`login/handle_login_kba/_match_kba_answer/handle_terms/_login_kba_present/_CAPTCHA_JS`）、`V2/step2/portal.js`、`b2c.authenticated_app_page` | 重写（字段级参考） | **剥离** `_captcha_solver`/`_fill_login_captcha`/`solve_image`/`_challenge_guard`/`ensure_passed`/`NET_HEAL`；删除单答案兜底与 KBA 3 轮重试；`home` 用认证正信号；`login_landing` 导回 SignIn；`prefilled` 仅布尔、冲突不覆盖；OTP 识别；人工门；登录掉线单次重试；条款真实 CDP 点击（45s/60s 实测时限） |
| `calendar.js` | `V2/booking/calendar.js` | 复制+扩展 | 保留确认解析/团体/容量/full 语义/时段/提交前 change 检查；扩展：`rule.post_en` 兼容、多领馆 `select_post` 参数、确认页返回规范化 `post`/`members`/`route`（generic 回填 `rule.route`）、`appointment_status`（含五城映射）、高亮/提示条注入与清理、`applyHighlight` 幂等 |
| `filter.py`/`releases.py` | `V2/booking/rules.py`、`release.py` | 复制+扩展 | Rule 增加 `post_en`/`post_aliases`/`highlight`；筛选状态机 `skipped_days` 与 worker 一致；黑名单/改签上限/配置化窗口/夜间校验；`releases_between` 覆盖模块 |
| `scheduler.py`/`budget.py` | `V2/booking/worker.py` 等待/刷新逻辑（`worker.py:370-391`） | 重写（结构参考） | 就位检查、T-15/T-5 固定落地、多领馆切换/轮转、夜间、恢复判定 `late_recovered`/`missed_release_at`、attempted/used 前置置位、普通刷新锚点与暂停冻结、预算窗口并集+硬上限、`stop_now` 保留意图 |
| `booker.py` | `V2/booking/worker.py:submit/update/process` | 改造 | 5 秒预算/60 秒起点、意图 fsync、`PRE_CLICK_SAFE_KINDS` 精确集合、未知返回保留意图、确认字段规范化核对、恢复检查/既有预约核对、`state.json` 副本 |
| `reschedule.py` | 无（`V2/Step-OFC` 为本地 mock，**不可复用**） | 新增 | P-2 门槛+adapter 观察字段、双源全字段比较、提交前再核对、统一结果评估表、旧 reference 消失最高告警、支持双领馆条件检查 |
| `alerts.py` | `manual_verification.py:notify` | 改造 | 复用 osascript 通知+声音；重复/回车/上限20/夜间静默+延迟汇总/级别/致命事件区分 |
| `manual.py` | `manual_verification.py:bring_to_front/request` | 改造 | 置前复用；恢复检测；剩余时间消息；主循环非阻塞状态 |
| `status.py`/`state.py` | `verify_browser_wall/status_file.py` | 改造 | 复用 `write_json_atomic` 并增加 fsync/目录 fsync；`single_writer` flock 移植为 `locks.py`；`state.json` 持久状态；status 心跳无 fsync |
| `power.py` / `redact.py` / `sleep detect` / `highlight` | 无 | 新增 | 防休眠启动+存活+`pmset` 断言+60s 复检；睡眠唤醒检测；脱敏器；高亮 |
| 凭据读取 | `scripts/executor/common/proxy_health.py:load_env` | 复制 | KEY=VALUE 解析 + 权限校验 |

---

## 19. 测试方案与验收映射（可离线，修 TD1-11/TD1-30）

### 19.1 测试层次

1. **纯单元/Fake 层（`usvisa_v3/tests/fakes.py`）**：
   - `FakePage`：脚本化 `run_js_raw`/`inspect_calendar`/`login_action` 记录调用并按预设返回 JSON/None/抛异常；`get` 按预设返回 `NavResult`/`PageNetworkError`；记录导航次数与参数（**测试用构造数据**）。
   - `FakeClock`：可推进 `now/mono/now_lower/now_upper`；`FakeRelay`：记录 `stop/set_lease/alive`；`FakeEgressProbe`：按序返回样本（成功/超时/IP 变化/不同 RTT 与 Date）；`FakeInput`；`FakeAlertSink`（含夜间延迟队列）；`FakeChromeLauncher`；`FakeProcesses`；`FakeRescheduleAdapter`（脚本化 verify_current/submit/old_state）。
2. **真实 JS 执行层（离线 mock 站点，修 TD1-11）**：
   - `usvisa_v3/tests/fixtures/pages/`：与官网 DOM 结构一致的静态 HTML（含 jQuery-UI 风格日历：`td[data-year][data-month]`、`aria-label` 日期、`select` 时段、radios、`tbody` 名额列、`fieldset[aria-label]` 时段分组、`按钮 Submit/提交`；领馆 `select` 中文/英文/中英混合选项；团体成员表；`empty` 文案；`date_only` 表单；确认页 generic/interview/waiver/取消/缺字段；条款页 `#terms-conditions-confirmation/#confidentiality-agreement/#submit-agreement`；KBA 表单 `p[id^=kbq]`/`#kba{n}_response/#continue`；登录表单 `#signInName/#password/#continue`；captcha/OTP/CF 挑战占位页；公开首页 vs 已认证首页（signout/applicant_details 链接））。
   - `tests/js_harness.py`：在 `127.0.0.1` 临时静态 HTTP 服务器（仅 loopback）上用本机 Chrome（独立临时 `--user-data-dir`，参数 `--host-resolver-rules="MAP * 127.0.0.1, EXCLUDE localhost"` 阻止外网解析；不使任何代理/官网请求）加载页面，通过 DrissionPage 执行**真实 `usvisa_v3/calendar.js` / `login.js`** 源码，传递真实 3 参/2 参。覆盖：
     - `calendar.js`：中/英/混合领馆 `isPost` 与 `select_post`（行动后模拟页面重载）、名额列有/无、名额不足排除（含全不足→`full`→跳日、部分不足仍用合格时段）、`date_only`、`empty`、`wrong_group`、`post_missing`、`staleTimes`、`choose_day`/`choose_time`/`submit` 点击前 `changed`/点击后 `clicked`、确认页 generic/interview/waiver 及英文领馆选项返回 `post`/`members`/`route`、取消/字段缺失 → `unverified_confirmation`、`route_mismatch`、`appointment_status` 四种状态与五城英文映射、高亮 class/banner 重渲染重贴与 `pointer-events:none`、提交路径排除 banner 节点。
     - `login.js`：`prefilled` 布尔、`fill_credentials` 不覆盖 mismatch/延迟 captcha 不点击、`submit_kba` 填答/mismatch/题数变化、`terms` CDP 真实点击与提交、captcha/OTP/CF 识别、`home` 认证正信号 vs 公开 `login_landing`、`error_kind` 分类。
   - 若环境暂未安装 Chrome，可由 `tests/js_harness.py --require-browser` 在 CI/本机执行；纯单测仍全部可跑（JS 层标记为必过项，不可用 fixture 替代验收 #16/#17/#18，见 §19.2）。
3. **本机无网络集成层（`tests/integration_local/`，修 TD1-30）**：
   - 真实启动 `caffeinate -dimsu -w <测试pid>`，断言进程存活并解析 `pmset -g assertions` 含 caffeinate 断言（若 `pmset` 不可用则 skip 并记录）；
   - `ChromiumOptions.set_proxy` 参数快照断言生成了 `--proxy-server=http://127.0.0.1:<port>` 及 V3 参数；
   - 真实双进程 flock 单实例测试、`SingletonLock` 构造清理测试；
   - 不访问任何真实官网/代理，不使用家宽/代理外网。
4. 人工验收记录模板：`docs/manual-verification-log.md`（登录门槛、出口变化、已有预约、人工验证跨窗口、夜间、残留 Chrome 各一条）。

### 19.2 验收标准 → 测试映射（对应需求 §14 的 28 条）

| # | 验收点 | 覆盖测试 |
| --- | --- | --- |
| 1 | 代理不通/两次采样不一致/>10s/预期IP不符 → 不开浏览器退出 | `test_egress_startup_*`（FakeEgressProbe + FakeChromeLauncher 未启动断言） |
| 2 | 首屏 challenge/blocked/network_error/超时 分支 | `test_first_screen_matrix`（含 site_error/unobserved/timeout 归失败；1015 → blocked） |
| 3 | 可见 Chrome 经 Relay、initial_egress_ip、60s 采样、85s 过期/IP 变化/lease 到期 → relay.stop | `test_browser_proxy_wiring`（含真实 ChromiumOptions 快照）、`test_egress_monitor_60_85`、`test_egress_mismatch_stops_relay`、`test_relay_set_lease_monotonic` |
| 4 | 预算到期立即停/窗口相交延期（多领馆并集）/硬上限/不换 session/stop 保留意图 | `test_budget_matrix`、`test_budget_extension_any_post`、`test_stop_now_keeps_intent` |
| 5 | 时钟 >2s 提示不阻断/无法估算退出/等待不受墙钟跳变/慢样本不抢跑/防休眠断言 | `test_clock_*`（含 `test_clock_slow_sample_not_reanchor`、`test_release_no_early_fire_under_uncertainty`）、`test_power_fake`、`test_caffeinate_real`（本机无网） |
| 6 | 无验证无 OTP 自动登录到日历；公开首页不被误判已登录；条款自动完成；掉线重试1次 | `test_login_happy_path`、`test_login_landing_not_authenticated`、`test_terms_cdp_submit`（真实 JS 层）、`test_login_lost_retry_once`、`test_login_lost_with_otp_pauses` |
| 7 | CF/atlasCaptcha/OTP → 人工门置前+通知，完成后继续不重放 | `test_manual_gate_cf/captcha/otp`、`test_captcha_no_autofill` |
| 8 | KBA 规范化/精确优先/双向包含/多命中未命中暂停/同值不兜底/不覆盖已有 | `test_match_kba_answer_*`、`test_kba_flow_*`、`test_kba_no_single_answer_fallback`（真实 JS mismatch 层） |
| 9 | 静态红线：无自动打码/过 CF/换 IP/`set_upstream` 调用 | `test_static_forbidden_identifiers`（扫描 `_captcha_solver/solve_image/_fill_login_captcha/ensure_passed/_challenge_guard/CAPTCHA_SOLVER/NET_HEAL/turnstilePatch/set_upstream`） |
| 10 | 登录掉线单次重试；验证/冲突/错误不重试 | `test_login_lost_retry_once`、`test_login_lost_with_otp_pauses`、`test_login_credential_mismatch_no_overwrite` |
| 11 | 就位检查 T-15 或启动发现未就绪提前人工并提示剩余时间 | `test_ready_check_triggers_manual_at_t15`、`test_ready_manual_message_has_remaining_time` |
| 12 | 预热 1 次/放号 1 次（`now_lb` 不提前）/T+30s 后 5min±抖动/避让/only_window/快速读页不导航 | `test_scheduler_exact_refreshes`、`test_regular_anchor_window_end`、`test_warmup_defer_margin`、`test_fast_read_no_navigation`、`test_only_in_release_window` |
| 13 | 夜间无刷新无提示音、Relay+60s 采样运行、夜间放号校验拒绝、夜后就位检查、致命事件不 deferred | `test_night_rest_behavior`、`test_night_release_validation`、`test_night_summary_at_0700`、`test_night_fatal_exit_silent` |
| 14 | 恢复跨放号：late_recovered 恰好 1 次（含放号刷新已完成再暂停）/失败不二次/错过不补刷/暂停轮询冻结 | `test_pause_across_release_late_recovered_once`、`test_late_recovered_after_release_refresh`、`test_late_recovered_failure_single_pause_no_second`、`test_missed_release_no_catchup`、`test_pause_freezes_regular_cadence` |
| 15 | 最早日期+最早时段选中提交/意图先 fsync 落盘/确认成功停机 | `test_booking_happy_path`、`test_intent_written_before_submit`（调用顺序断言）、`test_highlight_clear_on_abort` |
| 16 | 范围外/黑名单/时段过滤/多日期跳过/容量不足跳过/无列不判满 | `test_filter_*`、`test_skip_day_pref_only_times`（最早日期只有偏好外时段）、`test_skip_day_capacity_insufficient`（名额不足→跳过）、`test_today_past_times_skipped`（当天已过）、`test_skip_day_then_next_date_hit`（次早命中）、`test_refresh_clears_skipped_days`（刷新清空 skipped）、`test_times_not_mixed_across_days`、`test_calendar_capacity_real_js` |
| 17 | 成员不符暂停；双领馆门槛（P-3 observations）/T-15 切换落地/轮转/窗口内不切换/late_recovered 切 post | `test_wrong_group_pause`、`test_probe_p3_modifies_application_rejected`、`test_dual_post_ready_switch`、`test_dual_post_schedule`、`test_dual_post_no_switch_in_window`、`test_late_recovered_switch_post` |
| 18 | 高亮/提示条存在/pointer-events:none/重渲染重贴/不干扰提交/暂停清"正在提交" | `test_highlight_real_js`、`test_highlight_reattach`、`test_highlight_does_not_break_submit` |
| 19 | `unverified_confirmation` → 暂停不判成功 | `test_unverified_confirmation_pauses` |
| 20 | 网络错误单次暂停/Access Denied 不刷新/60s 无法识别暂停+证据/Page.get loading 超时 | `test_network_error_single_pause`、`test_page_get_waits_loading`、`test_blocked_no_refresh`、`test_unrecognized_watchdog_60s` |
| 21 | 提交超时停点只读 ≤60s（起点 submit 调用前）/不明暂停/未知返回保留意图/无重复提交 | `test_submit_timeout_verify_only`、`test_submit_unknown_return_keeps_intent`、`test_no_double_submit_invariant` |
| 22 | 强杀重启：选后未写意图重选不点提交；有意图只读核对/仍不明暂停；Ctrl+C 不丢意图 | `test_crash_before_intent`、`test_crash_with_intent_verify`、`test_sigint_keeps_intent` |
| 23 | 单实例锁/done 退出/残留自有 Chrome 清理/profile 锁 | `test_single_instance_flock`（真实双进程）、`test_done_exits`、`test_lingering_owned_chrome`、`test_profile_singleton_lock` |
| 24 | 非改签已有预约：匹配记录 done 退出；来源不明暂停不提交不取消；appointment_status 判据 | `test_existing_appointment_matches_done`、`test_existing_appointment_unknown_pauses`、`test_appointment_status_real_js`（4 状态） |
| 25 | P-2 门槛拒绝 + 配置布尔无法绕过 + observations.adapter 必填 | `test_probe_gate_reschedule_blocked`、`test_probe_gate_manual_bool_ignored`、`test_probe_p2_adapter_fields_required` |
| 26 | 改签筛选/提交前再核对全字段/双源全字段/失败不明不重复/成功原子扣减/旧消失新未确认最高告警/双领馆条件 | `test_reschedule_*`（FakeAdapter 全分支 + 统一 `evaluate_reschedule_outcome`）、`test_reschedule_verify_before_intent`、`test_reschedule_dual_source_mismatch`、`test_reschedule_recovery_*` |
| 27 | 脱敏/权限 700·600/清理策略/无页面输入值回显 | `test_redaction_*`、`test_file_permissions`、`test_evidence_cleanup`、`test_login_inspect_no_values` |
| 28 | 离线回归 + 真实 JS 模拟站 + 本机无网集成 + 真实官网人工记录归档 | 上述全部测试；`docs/manual-verification-log.md` 模板各场景记录 |

### 19.3 静态检查

- `test_static_forbidden_identifiers`：断言 `usvisa_v3/**`（不含 `tests/`）不出现 `_captcha_solver`、`solve_image`、`_fill_login_captcha`、`ensure_passed`、`_challenge_guard`、`CAPTCHA_SOLVER`、`NET_HEAL`、`turnstilePatch`；不调用 `set_upstream`；不出现指向 meiqian 的运行期 import。
- `calendar.js` 不含网络 `fetch/XHR`；`login.js` 不含自动提交/验证码点击逻辑；`Page.run_js_raw` 异常信息不拼接参数。

---

## 20. 风险、未决前提与探针接口

1. **P-1**：决定 `profile_mode` 默认；未完成前配置必须显式选择或从 P-1 `recommended_profile_mode` 读取。IPRoyal 过墙率约 1/3 不保证成功率。
2. **P-2**：`reschedule.py` 的 `ProbeConfiguredAdapter` 依赖 P-2 `observations.adapter` 必填字段（entry/confirmation_detection/old_reference_check/supports_post_switch）；未完成功能不可启用。双领馆+改签要求 `supports_post_switch=true`。
3. **P-3**：双领馆硬门槛要求 `result=verified` 且 `modifies_application=false`、`group_preserved=true`、`recoverable=true`；若观察到改动申请资料/不可恢复 → 必须放弃双领馆。
4. **P-4**：用于校准 `login_gate_hints` 选择器；未完成按内置特征运行，不影响架构。
5. **"至少提前 N 天"口径**：默认按"新日期 ≤ 当前预约日期 − N 个日历日"实现，配置项单一公式入口（`filter.py`），待用户确认后如需改口径只改一处。
6. **放号时间**：经验值，全部可覆盖；广州两版保留；夜间校验基于所选配置。
7. **lifetime 下限**：IPRoyal 支持 1~180 分钟，但本工具需 `lifetime-5m` 硬上限与 `max_session_minutes` 有正余量，配置校验要求 `lifetime_minutes ≥ 6`；如用户坚持 <6 分钟，需显式放宽硬上限（未支持，按安全优先拒绝）。
8. **夜间 8 小时空闲**：sticky session/CF clearance 可能失效，次日就位检查可能人工验证一次；Relay/出口监控全程在线；夜间出口熔断保持进程到 07:00 汇总。
9. **页面改版**：识别失败有 60 秒看门狗 + 暂停留证；不自动猜测新控件。
10. **时钟**：HTTP `Date` 秒级精度 + RTT 补偿；仅接受低 uncertainty 样本；触发用可靠下界（最多晚 1.5s，绝不提前）；sntp 兜底失败则自检退出。
11. **预算扩展边界**：扩展只允许到 `min(r.end, hard_cap)`（多领馆取最小 `r.end`）；扩展期间跨窗口结束直接停机并保留意图。
12. **睡眠唤醒**：`caffeinate` 不防合盖；睡眠唤醒检测会强制 `relay.stop()` 并暂停，需人工重启。

---

## 21. 实现顺序（建议里程碑）

1. **基础骨架**：`paths/config/probes/redact/evidence/state/status/clock/locks/power` + 单测（含配置校验全项、P-3 观察字段、时钟慢样本、caffeinate 本机无网测试）。
2. **代理链路**：`proxy/relay/egress/browser/gates` + `Page.get` 等待就绪 + 不可变快照 + 出口/租约测试 + 首屏分类矩阵。
3. **登录**：`login.js/login.py/manual/alerts/input_port` + 真实 JS mock 站点登录/条款/KBA/OTP/公开首页测试 + 静态红线。
4. **日历与守候**：`calendar.js` 移植与扩展（含 `appointment_status`、确认 `post`/`route`、高亮）、`filter` 多日期状态机、`releases/scheduler/budget` + FakeClock 全时序测试 + 真实 JS 日历测试。
5. **提交与恢复**：`booker`（5s/60s、意图、`PRE_CLICK_SAFE_KINDS`、恢复检查、既有预约核对）、崩溃恢复测试、`state.json` 副本与 fsync 边界测试。
6. **改签**：`reschedule.py` + `ProbeConfiguredAdapter` + 统一结果评估 + FakeAdapter 测试（含恢复路径与最高告警）；真实适配器等 P-2。
7. **收尾与人工验证**：`main_loop` 全状态串联、夜间延迟汇总、睡眠检测、文件权限/清理、`docs/manual-verification-log.md` 模板与人工低频验收清单。

---

*本文为技术方案 V2（Round 1 修订）；所有对真实官网/代理的行为仅由用户按 §15 探针/人工验收执行，程序与测试均不得自动访问真实站点。*
