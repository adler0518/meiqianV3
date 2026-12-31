# 美签放号守候与自动预约小工具（V4）· 技术方案设计

> 方案版本：**V7（2026-12-30，对应需求 V4：新增放号窗口条件补刷 1 次并与人工恢复共用唯一额外导航额度、每实例启动时间调度（`start_mode=immediate|before_release` + `SCHEDULED_WAIT` 不耗代理会话）、本机只读轻量状态台（终端 `--watch` + 可选 `127.0.0.1` 只读页面 + worker 独立 1 秒心跳）；V6 多实例并发与 V5 全部安全约束保持不变）**；本文件为最新版入口，V1→V6 独立历史快照见 `docs/versions/`
> 对应需求：`docs/requirements.md`（V4，2026-12-30，新增 §5.4 启动调度、§8.4/§8.7 条件补刷与共享窗口导航额度、§10.6 只读状态台、§14.9 验收 #35~#42）
> 设计输入事实：`/Users/liuli/github/meiqian` 现有代码（只读核实，见 §18）
> 约束：单机单人 macOS；支持配置驱动的本机多实例并发（每实例独立进程/账号/固定代理/Chrome/工作区/探针/告警）；全部预约站访问只走各自实例的固定代理，绝不直连/家宽；人机验证与 OTP 一律人工；只读状态台仅本机只读，不做远程/手机/局域网控制；本文不执行任何真实官网/代理操作

**V7 相对 V6 的关键修订（对应需求 V4）**：
1. **放号窗口条件补刷（§4.3、§10.3、§10.4、§10.7、§14、§16、§19）**：`release_state.json` 窗口新增 `release_no_data`、`release_retry_used/ok/failed`；`release_ok` 仅在 T 初始刷新拿到"可用放号数据"（新文档可读且跨全部日期/时段至少 1 个可选日期+时段，忽略筛选）时置位；可读但整页零可选日期/时段，或可重试加载失败（超时/network_error/site_error/unrecognized/空白/加载中/未观察新文档）→ `release_no_data=true`；窗口 `[T, T+30s)` 内、距结束 ≥5s、守卫安全、单飞、无待核对意图时，先 fsync `release_retry_used=true`，对已固定 target 领馆执行恰好 1 次 `page.get(CALENDAR_URL, expect="calendar", rule)`，deadline=`min(20s, max(1s, remaining_window_lb-1s))`，不得 `open_calendar`/`select_post`/切换领馆。补刷拿到可用数据且仍在窗口 → `release_retry_ok=true` 进 `fast_read`；否则 `release_retry_failed=true` 暂停 `release_retry_failed`（新增 pause reason）；遇 challenge/OTP → `MANUAL_WAIT`（`used` 保持 true），人工完成后仅只读检查（可读可用数据→`release_retry_ok` 进 fast_read 0 额外导航；零数据→pause `release_retry_failed`；不可读→`window_action_outcome_uncertain`；post 不符→`post_mismatch`）。blocked/401/403/429/限流、post 不符、已有提交意图/结果不明、挑战不自动补刷。`release_retry_used` 与 `late_recovered_used` 互斥，共用每窗口**唯一 1 次额外窗口导航额度**；每窗口日历/切换类导航合计 ≤2 次（T 刷新 1 次 + 额外 1 次），原"窗口内导航至多 1 次"硬不变量升级为"T 刷新 1 次 + 共享额外 1 次，其他路径 0 次"；成功标志永久保留，任何导航前先 fsync 对应 used；`used=true` 而 ok/failed 未落盘重启 → `window_action_outcome_uncertain`，已 failed 重启仍暂停，绝无第三次导航；`window_ok = release_ok or release_retry_ok or late_recovered_ok`。
2. **每实例启动时间调度（§4.2、§5.1、§5.4、§6.1、§6.2）**：`pacing.start_mode`（`immediate|before_release`，默认 `immediate`）与 `pacing.start_before_release_minutes=N`；`before_release` 在 worker 完成第 2 步 done 检查与第 3 步 flock 后，若本机墙钟早于下一个放号的 `T-N`，进入新状态 `SCHEDULED_WAIT`：不启动 Relay/Chrome/caffeinate、不做出口采样、不写活动登记、不锁 profile、不消耗代理会话；只持锁、写初始 status（1 秒心跳）与倒计时；到 `T-N`（或启动时已晚）后才继续原第 4~13 步；本机墙钟只决定"何时启动资源"，到点后 T-15/T-5/T 仍只用 Relay 校时后的 `now_lb`；唤醒晚于目标窗口按正常首次启动/错过规则（记 missed 强提醒、不事后补刷）；等待中 `exit`/EOF/SIGINT/SIGTERM 安全退出（worker 退出 2；单实例 Ctrl+C 130），其他命令忽略；`WAITING_START`（manual_start）仍独立并存。配置校验新增第 14 项：`N` 为整数且 `N >= warmup_minutes + 1`，满足 `N*60 + release_window_seconds + 60 + 120 <= min(max_session_minutes*60, (lifetime_minutes-5)*60)`，`immediate` 禁止设置 N；30 分钟代理示例 `lifetime_minutes=30`/`max_session_minutes=25`/`N=15` 通过；任一启用实例失败 fail-all。
3. **本机只读轻量状态台（§2.1、§2.2、§3.3、§4.2、§10.8、§15.4、§16.4、§17、§18、§19）**：新增 `status_board.py` 与 `python -m usvisa_v3 status --instances <instances.json> [--watch] [--port 8765]`（单实例 `--workdir <dir>`，ID `default`）；worker 在 done/lock 后、进入可能的 `SCHEDULED_WAIT` 前保存上次 `last_run_id`、创建本次 `runs/<ts>/` 并启动 `StatusPublisher` 独立 1 秒心跳线程，所有退出路径写最终 status（`exit_code`/`exit_reason`/`failed_stage`/`last_error` 等），新增 `process_create_time`、`start_mode`、`scheduled_start_at`、`scheduled_release_at`、`chrome_pid`、`relay_alive`、`release_retry_*` 等字段，状态枚举加入 `SCHEDULED_WAIT`；`status.json` 不再输出 `members` 明文（改为 `member_count`）；状态台只读总配置启用列表、最新 status、active.json 与 PID/创建时间/心跳，推导显示（含失联/心跳停滞/启动失败/需要人工/成功/计划等待），终端约 1 秒刷新，`--port` 仅绑定 `127.0.0.1` 的 `ThreadingHTTPServer`，仅 `GET/HEAD /` 与 `GET /api/status`（内嵌资源、无外链、`no-store`），其他方法 405，无任何控制接口/按钮，不写业务文件、不读 secrets/config 业务值、不展示成员明文或凭据，不访问外网；主动通知仍由 AlertWorker 负责。
4. **保持不变的硬约束**：固定 Relay/出口、人工验证/OTP、意图 fsync 与只读核对、探针门槛、时钟仅同一 Relay HTTPS Date、夜间静默与出口采样、多实例 fail-all 与活动登记、启动器不做业务/不等待定时点、退出码聚合与 Ctrl+C 130 均逐条保持、未放宽。历史修订 V4/V3 中"窗口导航预算至多 1 次"的旧口径已由 V7 的"T 刷新 1 次 + 共享额外 1 次"替代，仅作历史记录。

**V6 相对 V5 的关键修订（配置驱动多实例并发，对应需求 V3）**：新增 §5.0 总配置 `instances.json`（`version`、启用条目数决定并发数、`id`/`enabled`/`config`/`secrets`/可选 `workdir`）；新增 `instances.py`/`launcher.py`/`registry.py` 与 `--instances` 多实例入口、`--worker` 内部工作进程入口（单实例 `--config/--secrets` 保留并登记为 ID `default`）；启动器在任何子进程前完成总配置、每实例配置/凭据/探针门槛与跨实例静态互斥预检，任一失败**全部不启动**（fail-all）；每个启用实例在自己的子进程、独立工作目录中**原样运行 V5 单实例状态机**（Relay/出口/Chrome/profile/caffeinate/锁/状态/证据/告警互不共享），一个实例成功/暂停/熔断/退出不影响其他实例；新增用户级活动登记 `~/.usvisa_v3/active/`（flock + PID/进程创建时间清理 + 哈希声明），在出口两次采样与时钟锚定之后、打开 Chrome/SignIn 之前登记并复查 ID/账号/成员交集/代理 session/实际出口 IP/工作目录冲突，冲突或登记失败即本实例 `relay.stop()`、不开浏览器、退出 1；启动器独占 stdin 路由 `<id> ack|recheck|start|exit` 与 `ack all`，转发 Ctrl+C/SIGINT，子进程 stdin EOF 安全停止，退出码聚合 1>2>0、中断 130；数据模型/状态/事件/日志/告警/证据/探针路径全面带 `instance_id`；测试与验收映射扩展到需求 §14 的 34 条。V5 全部硬约束（固定 Relay、人工验证、意图 fsync、只读核对、探针门槛、时钟仅 HTTPS Date 等）逐条保持、未放宽。

**V5 相对 V4 的关键修订（终审现实复核 Round 1：RC1-01～RC1-09，详见 `docs/reviews/final-reality-check-round-1-response.md`）**：需求 P-4 范围与设计对齐（新增 `observations.portal_templates` 记录与缺失时启动/首次守候显式提示，人工验收模板增加模板/路线/重绘耗时记录字段）；删除 `sntp` 兜底，时钟仅接受经同一代理的 HTTPS `Date` 样本，两次无可用 `Date` 即自检失败退出（不调用 sntp/UDP、不改系统时钟）；P-3 新增必填 `post_switch_mechanism`，仅 `full_reload` 允许双领馆（`partial`/缺失拒绝）；首屏首次加载上限放宽到 30 秒（明确错误页仍提前失败；常规加载 20 秒不变）；命中后选中→提交本地预算放宽到 10 秒（覆盖两次局部重绘；写意图前超时安全放弃，写意图后 60 秒核对不变）；时钟触发最坏延迟口径改为 `2×uncertainty ≤3.0s`（绝不提前）；`min_advance_days` 明确为改签启用前用户冻结项（未确认保持改签禁用）；§21 明确先交付最小可用单领馆守候环、其余按探针门槛增量。文末版本脚注同步 V5。

**V4 相对 V3 的关键修订（Round 3：TD3-01～TD3-06，详见 `docs/reviews/technical-design-round-3-response.md`）**：动作/等待拆为 `Page.begin_action`（先 `_mark_document()` 再执行一次动作并返回 `ActionHandle`）+ `Page.wait_after_action(handle)`（只读等待、绝不重调动作），所有调用点统一"一次动作+一次 wait"；`RouteTracker` generic P-4 校准改为校准优先、`recorded_at` 仅首次审计写入、补做 P-4 重启可升级、不覆盖已固化显式 route、冲突 `route_mismatch`；`READY_CHECK`/`RECOVERY`/`fast_read` 增加活跃窗口保护（窗口内禁止 `select_post`/`open_calendar`/额外 `page.get`，每窗口页面导航预算至多 1 次，只允许 §10.3/§10.7 的唯一 `release_refresh` 或 `late_recovered`；**V7 起已升级为 T 刷新 1 次 + 共享额外 1 次，见 §10.3/§10.7**）；统一 `mark_window_failed(kind)`（成功标志永久保留；**V7 起不再写 `release_ok=false`，失败只置对应 failed**）；明确真实点击仅限登录条款/Power Pages 提交，确认入口允许 `calendar.js` 校验后一次 `.click()` 并由 `begin_action` 包在动作前标记；§19 补齐 TD3 指定测试与契约断言。

**V3 相对 V2 的关键修订（Round 2：TD2-01～TD2-19）**：`Page.get`/`wait_after_action` 增加新文档身份校验（旧 DOM 不再被当作刷新完成）；删除窗口内 `select_post`，`late_recovered` 仅允许在已固定 target 上 1 次 `page.get`，领馆不符即暂停；`appointment_status` 的 `no_appointment` 改为经 P-4 校准的正面空状态证据，未校准/未知模板一律 `indeterminate` 并暂停；窗口级 `release_state` 持久化到 `state/release_state.json`（发起导航前 fsync 置位），跨重启保持无第三次窗口导航（**V7 起口径为 T 刷新 1 次 + 共享额外 1 次，合计 ≤2；见 §10.3/§10.7**）；Relay 统一 `RLock`+`Condition(lock)` 并在锁内 `wait`；登录条款改为 Python 状态机 + `Page.real_click` 真实 CDP 点击（每次 `run_js`≤5s，45/60 秒总时限在 Python 侧）；离线真实 JS 测试台通过仅测试 payload 携带的 `test_origin` 放行 loopback；`route` 在首个日历样本处固化并持久化，确认页无 `route_verified=true` 不得判成功；其余 P2（新鲜启动 vs 恢复判定、确认入口 selector、预点击 `access/payment_gate`、`release_ok` 置位、改签 `verify_current` 非破坏性、预填一致重试、移除 `set_upstream`、夜间端点、切换间隔配置约束、多窗口 missed、测试映射）见 `docs/reviews/technical-design-round-2-response.md`。

**V2 相对 V1 的关键修订**（保留）：筛选改为与 `worker.py` 一致的"选中日期→取该日时段→无合适时段 `skipped` 跳下一日期"状态机；`calendar.js`/`login.js` 调用契约与 `Rule.post_en` 明确化；确认页返回规范化 `post`/`route`；Relay 增加单调时钟 `set_lease`；`Page.get` 等待页面就绪；双领馆 T-15 切换落地；P-3 探针增加 `modifies_application` 等校验字段；时钟改为低 uncertainty 锚点 + 可靠下界触发；登录 `home` 判据改为认证正信号；`late_recovered` 触发条件按需求 §8.7 重写；离线测试增加真实 JS 执行层；改签提交前核对时序/双源字段修正；睡眠唤醒检测；跨线程状态快照。

---

## 1. 设计目标与原则

1. **严格对齐定稿需求**：逐条实现 `docs/requirements.md` §3~§14；需求未写明的行为只在本文"设计决策"中补充并标注理由。
2. **移植而非跨项目依赖**：V3 是独立工程（`/Users/liuli/github/meiqianv3`），运行时不 `import meiqian`。需要复用的 meiqian 模块**复制进 V3 后改造**，保持文件名/函数名可对照，便于审计。
3. **默认安全，异常即停**：所有等待/重试有上限；页面网络错误单次即暂停（唯一例外：放号窗口 T 刷新无可用数据时按 §10.3/§10.7 的单次条件补刷，严格窗口内/单飞/先 fsync 额度）；出口异常立即 `relay.stop()`；提交前先落盘意图；结果不明只读核对、绝不重复提交。
4. **主循环单线程 + 独立守护线程**：业务状态机跑在一个主循环里（每 tick 处理墙钟/预算/夜间/出口/睡眠检测/暂停），出口采样、Relay、提醒重复、stdin 输入、V7 状态心跳发布各自独立线程；跨线程共享数据用锁保护不可变快照；状态心跳独立于主循环，页面加载/人工等待/睡眠等待时仍每秒更新 `status.json`。
5. **可离线测试**：浏览器/时钟/输入/提醒/代理探测通过接口注入；核心逻辑可在无网络、无真实 Chrome 的临时目录回归；另有本地 mock 站点用真实 Chrome 执行被改造的 `calendar.js`/`login.js`。
6. **进程隔离复用**：多实例由启动器为每个启用实例拉起独立 worker 子进程，worker 内运行与单实例完全相同的状态机与线程模型；跨实例不共享内存、Relay、Chrome、凭据、状态或锁，只通过只读启动预检与用户级活动登记协调互斥；启动器不做任何业务逻辑。

---

## 2. 技术栈、运行形态与目录结构

### 2.1 运行形态

- 解释器：Python 3.10+；依赖：`DrissionPage`、`requests`、`psutil`（沿用 meiqian 依赖，无新增第三方库）。
- 平台：macOS（系统通知用 `osascript`，防休眠用 `caffeinate`，断言确认用 `pmset -g assertions`）。
- 运行模式（互斥）：
  1. **多实例（正式）**：`python -m usvisa_v3 --instances <instances.json> [--active-dir <dir>]`。启动器进程预检后为每个 `enabled: true` 实例拉起一个独立 worker 子进程；启动器不打开 Chrome/Relay、不跑状态机、不自动重启子进程。
  2. **单实例（兼容保留）**：`python -m usvisa_v3 --config <config.json> --secrets <secrets.env> [--workdir <dir>] [--active-dir <dir>]`。行为与 V5 完全一致，额外以实例 ID `default` 执行同一套活动登记（与多实例互斥规则相同）；`--workdir` 缺省仓库根。
  3. **内部 worker**：`python -m usvisa_v3 --worker --instances <instances.json> --instance <id> [--active-dir <dir>]`。仅供启动器调用，不是用户入口；stdin 为启动器管道（按行接收 `ack|recheck|start|exit`，EOF 触发安全停止），stdout/stderr 继承终端。`start_mode=before_release` 时 worker 可先进入 `SCHEDULED_WAIT`，启动器仍立即派发并照常监控/转发命令。
  4. **只读状态台（V7 新增，独立只读入口，非运行模式互斥）**：`python -m usvisa_v3 status --instances <instances.json> [--watch] [--port <port>] [--active-dir <dir>]`；单实例 `python -m usvisa_v3 status --workdir <dir> [--watch] [--port <port>] [--active-dir <dir>]`（ID `default`）。可与启动器/worker 并行运行；只读总配置启用条目（ID/工作目录）、各实例最新 `status.json`、活动登记与 PID/心跳；不加载实例业务配置/凭据、不启动/不控制任何实例、不写状态/业务文件；`--port` 仅绑定 `127.0.0.1` 并提供只读 GET 页面/API。
- 「实例 ID」：多实例取总配置条目 `id`；单实例固定 `default`（配置/状态/告警/证据中写入 `instance_id`）。
- 退出码：`0` 成功（含 `done`）或正常停机；`1` 自检失败/熔断退出/活动登记冲突；`2` 暂停或人工请求后安全退出（状态已保存，含 `<id> exit`/子进程收到 SIGINT/SIGTERM/stdin EOF）；`130` 启动器被 Ctrl+C/SIGINT 中断（单实例直接运行收到 SIGINT 仍退出 130）。
- 多实例退出码由启动器聚合：任一子进程 `1` → `1`；否则任一 `2` → `2`；否则 `0`；启动器被 SIGINT 中断 → `130`。

### 2.2 目录结构

```
meiqianv3/
├── docs/                         # 需求、评审、技术方案（已有）
├── usvisa_v3/
│   ├── __main__.py               # 入口
│   ├── cli.py                    # 参数解析（--instances / --config / --worker / status 子命令）、退出码、顶层异常处理
│   ├── instances.py              # 总配置 instances.json 解析、每实例校验复用、跨实例静态互斥预检
│   ├── launcher.py               # 多实例启动器：派发 worker、stdin 命令路由、SIGINT 广播、退出码聚合
│   ├── registry.py               # 用户级活动登记（flock、哈希声明、过期 PID 清理、fail-closed）
│   ├── config.py                 # 配置/凭据解析与校验（含 V7 start_mode/N 预算校验；Secrets repr=False）
│   ├── probes.py                 # 探针归档门槛 P-1..P-4
│   ├── paths.py                  # 工作根目录、runs/state/profiles 布局与权限
│   ├── locks.py                  # 单实例 flock、profile 锁、残留自有 Chrome 清理
│   ├── clock.py                  # 单调时钟 + 服务器时间锚点（低 uncertainty）
│   ├── power.py                  # caffeinate 启动、存活与 pmset 断言检查
│   ├── redact.py                 # 脱敏器
│   ├── evidence.py               # 运行目录、日志、截图/文本、原子写（fsync 边界）
│   ├── state.py                  # 持久状态 state.json（done/意图/改签双源）
│   ├── status.py                 # status.json 发布（V7 独立 1s 心跳线程、初始/最终字段、无 fsync）
│   ├── status_board.py           # V7 只读状态台：聚合/状态推导/终端输出/可选 127.0.0.1 只读 HTTP
│   ├── proxy.py                  # 代理配置解析、IPRoyal 密码内存拼接
│   ├── relay.py                  # 移植 meiqian Relay + set_lease（monotonic）
│   ├── egress.py                 # 出口两次采样、60s 监控线程、不可变快照
│   ├── browser.py                # 可见 Chrome 启动/清理/Page 封装/多参 run_js
│   ├── gates.py                  # 渲染页分类（移植 site_check.classify_page + 1015 兜底）
│   ├── login.js                  # 登录/验证/条款/KBA/OTP 页面检查与受限动作
│   ├── login.py                  # 登录状态机 + KBA 匹配
│   ├── calendar.js               # 移植 meiqian calendar.js + 多领馆/高亮/既有预约扩展
│   ├── filter.py                 # Rule + 多日期/时段筛选状态机（skipped_days）
│   ├── route.py                  # RouteState/RouteTracker（首次日历路径固化、持久化、冲突检测）
│   ├── releases.py               # 移植 release.py + 夜间校验 + 多领馆目标计算 + 本地钟计划启动目标（仅唤醒）
│   ├── scheduler.py              # 守候节奏（就位/预热/放号/条件补刷/共享额外额度/快速读页/低频/夜间/恢复）
│   ├── budget.py                 # 会话预算与 lifetime 硬上限
│   ├── booker.py                 # 命中→选中→意图→提交→只读核对→成功收尾
│   ├── reschedule.py             # 改签适配器（P-2 门槛）、双源状态、统一结果评估
│   ├── alerts.py                 # 系统通知/声音/终端/重复提醒/夜间静默/延迟汇总（带实例 ID）
│   ├── manual.py                 # 人工验证门（置前 + 检测恢复，仅本实例窗口）
│   ├── input_port.py             # 单实例回车确认/恢复；worker 模式行命令与 stdin EOF（可注入）
│   ├── main_loop.py              # 全局主循环与状态分派（worker 内单实例状态机，含 SCHEDULED_WAIT）
│   └── tests/                    # 离线回归（见 §19）
├── instances.example.json        # 总配置示例（只读模板，不启用任何真实实例）
├── config.example.json
├── secrets.env.example
├── instances/                    # 多实例默认每实例工作目录父目录（<id>/ 由路径解析创建，700）
├── probes/                       # 单实例模式的 P-1..P-4 归档（多实例在各自工作目录下）
└── runs/                         # 单实例模式的运行证据（多实例在各自工作目录下）
```

### 2.3 工作根目录与权限（`paths.py`）

**多实例目录**（`master_dir = realpath(dirname(instances.json))`；下例 `acct-a`/`acct-b` 为启用实例，`acct-c` 停用）：

```
<master_dir>/
  instances.json                       0600  总配置
  instances/<id>/                      0700  每实例工作目录（可用条目 workdir 覆盖）
    config.json                        0600  该实例配置
    secrets.env                        0600  该实例凭据
    probes/P-<n>.json                  0600  该实例探针归档（账号指纹必须匹配本实例）
    state/state.json                   0600
    state/release_state.json           0600
    state/run.lock                     0600  本实例单实例 flock
    profiles/persistent/               0700
    runs/<YYYYMMDD-HHMMSS>/            0700  （结构同单实例，见下）
```

**单实例工作根** = `--workdir`（缺省为仓库根 `meiqianv3/`），结构不变；多实例的每个实例工作目录内部与下面完全一致：

```
<instance_workdir>/
  state/state.json               0600  持久状态（跨运行，含 route_state、instance_id）
  state/release_state.json       0600  窗口级放号调度持久状态（跨重启，见 §4.3）
  state/run.lock                 0600  单实例 flock（每实例独立）
  profiles/persistent/           0700  profile_mode=persistent
  runs/<YYYYMMDD-HHMMSS>/        0700  本次运行
    status.json                  0600  实时状态（含 instance_id）
    run.log                      0600  脱敏日志
    events.jsonl                 0600  结构化事件（含 instance_id）
    screenshots/*.png            0600
    page/*.txt                   0600
    state.json                   0600  最终状态副本（成功/暂停/停止时写）
    confirmation.json/.txt       0600
    profile/                     0700  profile_mode=fresh（运行结束删除）
  probes/P-<n>.json              0600  探针归档（按本实例账号指纹校验）
```

**用户级活动登记目录**（默认 `~/.usvisa_v3/active/`，`--active-dir` 仅用于测试隔离/特殊部署）：

```
<active_dir>/                    0700  目录权限必须 700（不存在则创建并 chmod）
  active.lock                    0600  flock 短临界区锁
  active.json                    0600  活动实例声明（§4.4），原子写 + fsync
```

- 创建目录后显式 `os.chmod(dir, 0o700)`、文件 `0o600`（不受 umask 影响）；启动校验 `instances.json`/`config.json`/`secrets.env` 若 `mode & 0o077 != 0` → 校验失败并提示 `chmod 600`。
- 启动时清理 `<instance_workdir>/runs/*` 中修改时间超过 `evidence_retention_days`（默认 30）的目录，仅限本实例 `runs/` 下。
- 多实例默认每实例工作目录为 `<master_dir>/instances/<id>/`；若条目提供 `workdir`，相对路径相对 `<master_dir>` 解析，绝对路径按原值；解析后的真实路径（含符号链接）在启用实例间必须唯一（§5.5）。
- 活动登记目录由同一系统用户的所有 V3 进程共享（单实例模式的 `default` 与多实例共用），因此能拦住跨不同总配置的同时并跑冲突。

---

## 3. 总体架构与线程模型

### 3.1 多实例编排与进程隔离（V6 新增）

```
┌──────────────────────── 启动器进程 launcher.py ─────────────────────────┐
│ preflight(instances.json)：总配置/每实例配置与探针/跨实例静态互斥         │
│   任一失败 → 打印脱敏原因，0 子进程，退出 1（fail-all）                  │
│ 全部通过 → 按 enabled:true 逐条 Popen worker（stdin=PIPE，stderr/stdout 继承）│
│ stdin 读线程：解析 `<id> ack|recheck|start|exit`、`ack all` → 写对应子进程管道 │
│ SIGINT(Ctrl+C)：向所有存活 worker 转发 SIGINT，限时等待安全退出 → 退出 130    │
│ 监控子进程退出码 → 聚合 1>2>0；不打开 Chrome/Relay、不跑状态机、不自动重启  │
└──────────────┬───────────────────────────┬───────────────────────────┘
               │ stdin 管道/信号            │ stdin 管道/信号
        ┌──────▼───────┐            ┌──────▼───────┐
        │ worker acct-a│            │ worker acct-b│   …（每个启用实例一个）
        │ 独立进程/工作区│            │ 独立进程/工作区│
        │ 单实例状态机  │            │ 单实例状态机  │
        │ Relay/Chrome │            │ Relay/Chrome │
        │ 告警/锁/证据  │            │ 告警/锁/证据  │
        └──────┬───────┘            └──────┬───────┘
               │ register/release          │
               └──────────┬────────────────┘
                          ▼
      ~/.usvisa_v3/active/active.lock + active.json（flock 串行化，跨进程互斥）
```

- **启动器不执行业务**：`launcher.py` 不导入/不调用 `browser`、`relay`、`main_loop`；不创建 Chrome/Relay/caffeinate，不读写实例状态文件，不执行业务流程。预检调用 `instances.py`：在内存中只读解析总配置与启用实例的 config/secrets 以完成校验和哈希指纹，原始凭据不写日志、不留存、不转发（worker 自行重新加载）；启动器只输出脱敏结果。它只做预检、进程派发、命令路由、信号转发与退出码聚合。
- **每实例一个 worker 进程**：worker 以 `--worker --instances <master> --instance <id>` 启动，重新解析同一总配置并只加载自己的配置/凭据/探针（不信任父进程缓存、不读取其他实例配置到内存）；`instance_id` 贯穿其状态、status、事件、日志、告警、证据路径。
- **无跨进程共享业务资源**：每个 worker 自有 Relay（随机 loopback 端口）、Chrome/profile、caffeinate、EgressMonitor、AlertWorker、InputReader（读自己的 stdin 管道）、StatusPublisher（V7）、锁、状态。任一 worker 的暂停/熔断/Relay 停止/Chrome 关闭/退出/崩溃不影响其他 worker。
- **跨进程协调只有两处**：① 启动器启动前的静态预检（只读）；② 每个 worker 启动 Chrome 前（SCHEDULED_WAIT 结束、出口两次采样与时钟锚定之后）向 `registry.py` 的活动登记注册声明（flock 串行化，§4.4/§5.6）。后者失败 → 该 worker `relay.stop()`、不打开 Chrome、退出 1。V7 的 `SCHEDULED_WAIT` 发生在活动登记之前，因此等待实例不占用登记/出口/代理会话。
- **启动器不等待定时点**：`start_mode=before_release` 的 worker 仍会被启动器立即拉起；定时等待完全由 worker 自己完成（§6.1 第 3b 步），启动器无感知，命令路由/退出码聚合/信号转发规则不变。
- **只读状态台独立于编排**：`status_board.py` 是独立只读进程（§3.3），不被启动器拉起、不计入 worker/退出码聚合，也不与任何 worker 共享内存或控制通道；可由用户随时单独运行。

### 3.2 单实例 worker 内部线程模型（V5 基础 + V7 状态心跳）

以下架构在**每个 worker 进程内部**原样运行（单实例模式亦同，V7 新增独立 `StatusPublisher` 线程）：

```
┌─────────────────────── worker 进程（单实例状态机）─────────────────────┐
│ MainLoop（主线程，tick ≤1s；快速读页期 0.2~0.5s）                    │
│  global_guards(): 停止信号 / 预算+硬上限 / 睡眠唤醒检测 /            │
│                   EgressSnapshot.breaker / 夜间标志 / caffeinate     │
│  state dispatch: SCHEDULED_WAIT → SELF_CHECK → FIRST_SCREEN → LOGIN  │
│                  → RECOVERY → WATCH → HIT → SUBMITTING → VERIFYING   │
│                  → DONE / PAUSED / MANUAL_WAIT / STOPPED             │
└───────┬───────────────┬────────────────┬───────────────┬────────────┘
        │               │                │               │
   EgressMonitor    AlertWorker     InputReader     Relay 线程
   (线程,60s采样,    (线程,30s重复,    (线程,stdin      (accept/转发 +
    锁内更新不可变    上限20次,夜间    回车/行命令)      set_lease 租约
    EgressSnapshot,   静默+延迟队列)                     看守线程)
    IP变化/stale/
    lease到期→stop)      │
        │               ▼
        │          osascript 通知+声音 / 终端日志
        ▼
   Chrome 子进程（可见，专用 profile，--proxy-server=127.0.0.1:<relay.port>）
   caffeinate 子进程（-dimsu -w <主进程pid>）
   StatusPublisher 线程（V7：独立 1s 心跳，fsync=False 原子写 status.json，
                        关键字段变化立即写；wait/阻塞期间不停更）
```

- **主循环不做阻塞等待**：人工验证、暂停、预热/放号时刻都以"状态 + 每 tick 检查条件"实现，预算、夜间、出口、睡眠检测最迟 1 个 tick 内生效（`SCHEDULED_WAIT` 的等待循环每 ≤1 秒检查停止信号/墙钟，不阻塞命令/心跳；见 §6.1 第 3a 步）。
- **StatusPublisher 生命周期（V7）**：worker 在完成 done 检查与单实例 flock 后、进入可能的 `SCHEDULED_WAIT` 前创建（保存上次 `last_run_id` 后创建本次 `runs/<ts>/`），写入初始 status（无等待时为 `SELF_CHECK`，有等待时为 `SCHEDULED_WAIT`）；独立 daemon 线程每 1 秒原子写 `status.json`（`fsync=False`）更新 `updated_at`/动态字段。主流程的每次状态/字段变更通过线程安全快照立即触发写；`process_create_time`、`pid` 启动即固定。任何退出路径（含自检失败、首屏失败、登记冲突、暂停退出、SIGINT/EOF、预算到期、done、未捕获异常）在进程退出前调用 `publisher.finalize(exit_code, exit_reason, failed_stage, state)` 写最终 `status.json`（state 为终止态 `DONE/STOPPED/PAUSED` 等，含 `last_error`），`finally` 兜底 flush；被 SIGKILL 无法写最终状态时，状态台按 PID/心跳/最后状态判定失联。
- **跨线程数据**：
  - `EgressMonitor` 与主循环通过 `threading.Lock` 保护**不可变** `EgressSnapshot`（整个对象原子替换），时钟锚点同样用不可变 `ClockAnchor` 原子替换（§6.2、§7.3）。
  - 主循环动作前统一调用 `PageGuard.require_safe()`：检查 `relay.alive()`、无 breaker、`egress.fresh(monotonic())`、未检测到睡眠；任一不满足抛 `BreakerError`。
- **所有页面 JS 调用**统一走 `Page.run_js_raw(script, *args, timeout=5)`：捕获 `ContextLostError/WaitTimeoutError/RuntimeError/TimeoutError` 返回 `None`（不把参数/异常原文写入日志），由状态机按"本次回复丢失"处理。**任何 JS 动作都不得包含长等待/轮询**（条款页 45/60 秒等待由 Python 状态机分步轮询，`Page.real_click` 真实 CDP 点击单次≤5 秒，见 §9.1/§9.3）。

### 3.3 只读状态台架构（V7 新增，`status_board.py`）

```
┌────────────────── 只读状态台进程（用户单独运行，随时可退出）──────────────────┐
│ CLI: status --instances <json> | --workdir <dir>  [--watch] [--port <port>]      │
│ Reader（只读，失败降级）:                                                       │
│   master config → 仅取启用实例 id / enabled / workdir 真实路径（不加载 config/     │
│   secrets 业务值）；每实例最新 runs/<ts>/status.json；active.json（只读）；          │
│   psutil PID + status.process_create_time；updated_at 心跳年龄                     │
│ Deriver: 白名单字段 → 状态视图（计划等待/启动自检/首屏/登录/守候/放号找号/人工/       │
│   暂停/成功/启动失败/异常退出/安全退出/失联；倒计时；Chrome/Relay/出口/预算）          │
│   ├─ 终端输出（一次 / --watch 约 1s 清屏重绘）                                    │
│   └─ 可选 HTTP（仅 127.0.0.1）: GET/HEAD / → 内嵌 HTML/CSS/JS；GET /api/status → JSON │
│        其他方法 405；无控制路由/按钮；Cache-Control: no-store；无外链资源            │
└─────────────────────────────────────────────────────────────────────────────────┘
             ▲ 只读文件/PID                                   ✗ 不写状态/不控制/不通知/不访问外网
             │
   <instance_workdir>/runs/<ts>/status.json  ← worker StatusPublisher(1s 心跳)
   <active_dir>/active.json                  ← worker registry（只读查看，不 acquire lock 写）
```

- **严格只读**：状态台不获取 `run.lock` 或 `active.lock` 写权限、不创建/修改任何状态、证据、活动登记文件；只做文件读取与 `psutil` 查询；提供 HTTP 时仅服务只读 GET/HEAD。
- **数据来源与降级**：`--instances` 只解析总配置的启用实例列表与工作目录（不校验/不读取其实例 config/secrets）；`--workdir` 单实例显示 ID `default`。读取最新运行目录（按 `runs/` 下目录名/时间排序，优先 `status.json` 合法的最新目录）；文件缺失/JSON 损坏/字段缺失/权限拒绝 → 降级为"未启动/状态不可读"并继续显示其他实例，不退出、不崩溃。`updated_at` 解析失败或缺失视为心跳未知。
- **存活与失联推导**：`worker_alive = PID 存在且非僵尸且 psutil.create_time() 与 status.process_create_time 相差 ≤1.0s`（防 PID 复用）；`heartbeat_age = now - updated_at`；心跳 > `STATUS_STALE_SECONDS = 5.0` 秒视为停滞。状态文件表明非终止态但进程已死/心跳停滞 → 显示"失联/异常退出"并保留最后状态与心跳年龄；PID 复用导致进程存活但创建时间不符 → 同样按 worker 已退出处理。等待中的 `SCHEDULED_WAIT` 进程同样靠 PID + 心跳判定存活。
- **显示状态映射**：`SCHEDULED_WAIT` → "计划等待启动"（显示目标放号/计划启动时间/倒计时、预算未开始）；`SELF_CHECK/FIRST_SCREEN/LOGIN/RECOVERY` → 启动自检/首屏/登录（失败退出时按 `failed_stage` 显示启动失败）；`READY_CHECK/WATCH` → 正常守候（显示下次普通刷新/放号倒计时）；`FAST_READ/HIT/SUBMITTING/VERIFYING` → 放号窗口找号/提交/核对；`WAITING_START` → 等待手动 `start`；`MANUAL_WAIT` → 需要你处理（`manual_reason` + 已等待时长）；`PAUSED` → 已暂停（原因/退出策略）；`DONE` → 已成功；`STOPPED` 按 `exit_code/failed_stage/exit_reason` 显示已安全退出 / 启动失败 / 异常退出；无记录或缺失 → 未启动/状态不可读。
- **白名单输出**：视图字段（终端/API 共用）`instance_id, state, state_display, step, detail, start_mode, scheduled_start_at, scheduled_release_at, next_release_at, next_release_post, countdown_seconds, worker_alive, pid, process_create_time, heartbeat_age_seconds, chrome_running, chrome_pid, relay_alive, egress_state, egress_ip, budget_state, budget_expires_at, budget_remaining_seconds, manual_required, manual_reason, manual_since, intent_pending, last_error, exit_code, exit_reason, failed_stage, release_retry_used, release_retry_ok, release_retry_failed, evidence_dir` 等。**不输出** `members` 明文（仅 `member_count`）、密码、答案、OTP、代理凭据、表单值、配置内容；`detail` 仅来自 worker 已脱敏的 status 字段。
- **本机限制**：HTTP 构造 `ThreadingHTTPServer(("127.0.0.1", port), handler)`，绑定前断言地址为回环（拒绝 `0.0.0.0`/局域网/公网输入，不提供 `--host` 选项）；不对局域网/远程/手机开放；状态台不主动告警，不替代 AlertWorker 的 macOS 通知/声音。
- **CLI 退出码**：单次输出/启动 watch/HTTP 正常退出 0；参数/端口/地址不合法退出 1；不因某实例状态文件缺失或损坏退出，仅降级显示。

---

## 4. 运行状态与数据模型

### 4.1 `state/state.json`（持久状态，跨运行）

原子写（临时文件 + `fsync` + `os.replace` + 目录 `fsync`，`state.py`）：

```json
{
  "version": 1,
  "instance_id": "acct-a",
  "phase": "idle | watching | paused | done",
  "account_fingerprint": "sha256:<16 hex>",
  "official_booking": null,
  "pending_intent": null,
  "reschedule": null,
  "route_state": {"route": "auto", "verified": false, "observed_title_route": "", "source": null, "recorded_at": null},
  "done_at": null,
  "last_run_id": "<uuid>",
  "history": [{"at": "...", "event": "done|reschedule_success|intent_created|intent_cleared", "summary": "..."}]
}
```

- `instance_id`：多实例取自总配置条目 `id`；单实例模式为 `default`。每实例工作目录状态文件只属于该实例，读取/写入时校验 `state.instance_id == 当前实例 ID`，不符 → 本实例自检失败并退出 1（不覆盖、不静默复用其他实例状态，需人工确认工作目录归属）。

- `official_booking`：`{action:"book"|"reschedule", post, members:[...], date, time_slot, reference, route, confirmed_at, evidence_dir}`
- `route_state`（跨运行保留，修 TD2-08）：`route ∈ {"auto","interview","waiver"}`，`auto` 仅表示尚未核实、**永不作为已核实路径参与成功判定**；`verified=true` 时 `route` 必须为 `interview|waiver`；`observed_title_route` 记录首次日历标题观察（`""` 表示 generic）；`source ∈ {"calendar_first","p4_calibration",null}`。仅在首次得到明确日历/空日历样本（或 P-4 generic 校准）时原子写入并 fsync。
- `pending_intent`（点击提交前写入、成功/明确未点击前不清除）：
  ```json
  {"id":"<uuid>","instance_id":"acct-a","action":"book|reschedule","previous_reference":"仅改签有","post":"上海",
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

### 4.2 `runs/<ts>/status.json`（每次运行一个；V7 心跳/最终状态增强）

原子写（`fsync=False`；独立 1 秒心跳线程每 1 秒写 `updated_at` 与动态字段，关键字段变化立即写；`status.json` 只写在本实例 `runs/<ts>/` 下，0600）：

```json
{
  "version": 1, "run_id": "...", "instance_id": "acct-a", "pid": 123, "process_create_time": 1798600000.12,
  "started_at": "...", "updated_at": "...",
  "state": "SCHEDULED_WAIT|SELF_CHECK|FIRST_SCREEN|LOGIN|RECOVERY|READY_CHECK|WATCH|FAST_READ|HIT|SUBMITTING|VERIFYING|MANUAL_WAIT|PAUSED|WAITING_START|STOPPING|DONE|STOPPED",
  "start_mode": "immediate|before_release", "scheduled_start_at": null, "scheduled_release_at": null,
  "exit_code": null, "exit_reason": null, "failed_stage": null,
  "step": "当前步骤说明", "detail": "可读详情（就位/人工等待时含距放号剩余时间；SCHEDULED_WAIT 含计划启动与倒计时）",
  "posts": ["上海"], "target_post": "上海", "member_count": 2,
  "route": "interview|waiver|null", "route_verified": false,
  "egress_ip": "1.2.3.4", "initial_egress_ip": "1.2.3.4", "expected_egress_ip": "1.2.3.4",
  "egress_country": "US", "egress_checked_at": "...", "egress_valid_until": "...", "egress_state": "verified|stale|mismatch|unavailable",
  "budget_expires_at": null, "lifetime_hard_cap_at": null, "run_elapsed_seconds": 0,
  "night_rest_active": false, "next_release_at": "...", "next_release_post": "上海",
  "release_at": "...|null", "last_release_at": null, "missed_release_at": null,
  "missed_releases": [], "late_recovered": false, "late_recovered_at": null,
  "release_retry_used": false, "release_retry_ok": false, "release_retry_failed": false,
  "intent_pending": false, "manual_since": null, "manual_reason": null,
  "last_error": null, "last_screenshot": null,
  "caffeinate_pid": null, "caffeinate_ok": false, "clock_offset_ms": null, "clock_uncertainty_ms": null,
  "chrome_pid": null, "chrome_running": false, "relay_alive": false,
  "reschedule": null, "highlight": null, "probe_warnings": []
}
```

- **脱敏与白名单**：写入前经 Redactor；不含密码/答案/OTP/代理凭据/表单输入值；**不含 `members` 明文姓名**，仅 `member_count`（人数）；`instance_id` 标明归属实例（单实例为 `default`）。`detail`/`last_error`/`exit_reason` 只能为脱敏后的短文本/代码，不得含表单值或成员姓名。
- **启动即存在 + 独立心跳（V7）**：worker 完成 done 检查与单实例 flock 后、进入可能的 `SCHEDULED_WAIT` 前创建本次 `runs/<ts>/` 并启动 `StatusPublisher`（§3.2）：写入初始 status（无等待 `SELF_CHECK`，有等待 `SCHEDULED_WAIT`），包含 `pid`、`process_create_time=psutil.Process().create_time()`、`start_mode`、`scheduled_start_at`/`scheduled_release_at`（仅 before_release）、`instance_id`；独立线程每秒更新 `updated_at`（即使主线程阻塞在页面加载/人工等待/`SCHEDULED_WAIT` 循环）。
- **字段语义**：
  - `process_create_time`：worker 创建时间（秒，float），供状态台与活动登记按 PID+创建时间防复用；`pid` 为 worker 进程 PID。
  - `scheduled_start_at` / `scheduled_release_at`：`before_release` 计划启动时间与目标放号时刻（本机墙钟仅用于启动资源；状态台用于倒计时）；`immediate` 时均为 null。
  - `state=SCHEDULED_WAIT` 时：`relay_alive=false`、`chrome_pid=null`/`chrome_running=false`、`budget_expires_at/lifetime_hard_cap_at=null`、`run_elapsed_seconds=0`、`caffeinate_pid=null`、`egress_* = null`；显示"计划等待启动"。
  - `chrome_pid`/`chrome_running`：拉起 Chrome 后更新，退出/关闭后 `chrome_running=false`（保留最后 pid 可审计）；`relay_alive`：Relay 启动后为 true，`relay.stop()` 后 false。
  - `exit_code`/`exit_reason`/`failed_stage`：运行中为 null；任何退出路径 `finalize()` 写入最终值。`exit_code ∈ {0,1,2,130}`（worker 语义 0/1/2；单实例 Ctrl+C 130 亦写最终状态）；`failed_stage ∈ {"SELF_CHECK","REGISTRY","FIRST_SCREEN","LOGIN","RUNNING","BUDGET", null}`，用于状态台区分"启动失败"与运行中异常退出；`exit_reason` 为脱敏短代码（如 `self_check_failed`, `registry_conflict`, `first_screen_network_error`, `release_retry_failed`, `paused_exit`, `budget_expired`, `done`, `sigint`, `stdin_eof`, `unexpected_error`）。
  - `release_retry_used/ok/failed`：本窗口自动条件补刷指示（与 `release_state.json` 同步镜像，供状态台显示；持久事实以 `release_state.json` 为准）。
- `missed_release_at` 保存最近一次错过的放号时刻；`missed_releases` 为本次恢复/计划等待晚到中跨过的全部错过窗口摘要（`[{post, release_at}]`，修 TD2-18）；`late_recovered` 是本次运行布尔累计（V7 起仅表示人工恢复额外额度被使用）。
- `route`/`route_verified` 与 `state.route_state` 同步展示（修 TD2-08）。
- `probe_warnings` 记录 P-4 缺失字段等启动提示（脱敏无敏感值，如"缺 portal_templates.no_appointment_positive：恢复核对将暂停 existing_status_unclear"）。
- **最终状态保证（V7）**：自检失败（步骤 1~13 任一）、启动调度等待中退出、首屏失败、登录失败、登记冲突、PAUSED 退出、SIGINT/EOF、预算到期、DONE、未捕获异常均调用 `StatusPublisher.finalize()` 写最终 `status.json` 与 `state.json` 副本（如已有状态；自检早失败至少写 status）；`finally` 兜底 flush 并停止心跳线程。被 SIGKILL 未及 finalize 时，状态台按 PID 死亡/心跳 >5s 判"失联/异常退出"并显示最后状态。

### 4.3 `state/release_state.json`（窗口级放号调度持久状态，修 TD2-04/TD2-12；V7 补刷共享额度）

独立于 `state.json`，原子写（临时文件 + `fsync` + `os.replace` + 目录 `fsync`，0600）。保存最近窗口及必要历史（至少保留最近 24 小时且最多 40 个窗口键，启动时清理过期项）：

```json
{
  "version": 1,
  "windows": {
    "上海|2027-01-04T15:00:00+08:00": {
      "post": "上海",
      "release_at": "2027-01-04T15:00:00+08:00",
      "ready_checked": false,
      "warmup_attempted": false,
      "warmup_result": null,
      "release_attempted": false,
      "release_ok": false,
      "release_no_data": false,
      "release_failed": false,
      "release_retry_used": false,
      "release_retry_ok": false,
      "release_retry_failed": false,
      "late_recovered_used": false,
      "late_recovered_ok": false,
      "late_recovered_failed": false,
      "missed_reported": false,
      "updated_at": "2027-01-04T14:59:58+08:00"
    }
  },
  "last_switch_at": null,
  "last_switch_wall": null
}
```

- 键 = `f"{post}|{release_at_iso}"`；`release_at` 统一带 `+08:00`。
- **字段语义（V7）**：
  - `release_ok=true`：T 刷新拿到**可用放号数据**（新文档可读 `calendar/empty` 且跨全部日期/时段至少 1 个可选择"日期+时段"，忽略筛选；post==target）；仅有可读页面但零可选日期/时段**不再**置 `release_ok`。
  - `release_no_data=true`：T 刷新已尝试且未拿到可用放号数据（可读零可选日期/时段，或可重试加载失败：超时/`PageNetworkError`/`network_error`/`site_error`/unrecognized/空白/加载中/未观察新文档）；不是失败标志，是唯一自动补刷触发条件；被拦截/挑战/提交意图等不置此标志。
  - `release_retry_used/ok/failed`：窗口内自动条件补刷一次（`release_retry`）的持久额度/结果；`release_retry_used=true` 必须在导航前 fsync；`release_retry_ok=true` 表示补刷拿到可用数据且 post==target 且在窗口内；`release_retry_failed=true` 表示补刷失败/零数据/超时/被拦截/结构错误，窗口内不再导航。
  - `late_recovered_used/ok/failed`：人工恢复额外导航（`late_recovered`）的额度/结果（原语义保留；仅限人工验证恢复且额度未用）。
  - 派生：`window_ok = release_ok or release_retry_ok or late_recovered_ok`；`extra_used = release_retry_used or late_recovered_used`；`release_retry_used` 与 `late_recovered_used` **互斥**（任一为 true 时任何路径不得再置另一个）；每窗口导航合计 ≤2 次（T 刷新 1 次 + 额外 1 次），其他路径 0 次。
- **置位顺序（安全边界，与写意图同级）**：
  - 发起 `warmup_refresh`/`release_refresh`/`release_retry`/`late_recovered` 对应的导航前，必须先原子写并 fsync 相应 `warmup_attempted=true` / `release_attempted=true` / `release_retry_used=true` / `late_recovered_used=true`（`release_retry` 还必须满足 `not extra_used`；`late_recovered` 同样必须 `not extra_used`）；写失败 → `release_state_io_error` 暂停，不导航。
  - 导航返回并分类后 fsync 结果：warmup → `warmup_result="ok"|"failed"`；T release_refresh → 可用数据 `release_ok=true`；可读零数据或可重试加载失败 `release_no_data=true`；挑战/验证码/OTP 不写结果标志（转 `MANUAL_WAIT`）；不可重试失败调用 `mark_window_failed("release_refresh")` 置 `release_failed=true`；retry → `release_retry_ok=true` 或 `mark_window_failed("release_retry")` 置 `release_retry_failed=true`（遇 challenge 不写 failed，`release_retry_used` 保持 true，人工完成后只读 inspect 再置 ok/failed）；late → `late_recovered_ok=true` / `mark_window_failed("late_recovered")` 置 `late_recovered_failed=true`。
  - `mark_window_failed(kind)`：`warmup` 置 `warmup_result="failed"`；`release_refresh` 置 `release_failed=true`；`release_retry` 置 `release_retry_failed=true`；`late_recovered` 置 `late_recovered_failed=true`；**绝不把任何成功标志改回 false**（`release_ok`/`release_retry_ok`/`late_recovered_ok` 一旦 true 永久保留；失败只置对应 failed 并强制暂停）。
  - 记录 missed 前先 fsync `missed_reported=true`；`last_switch_at` 在每次 `select_post` 发起前写入（跨重启约束两次切换间隔，见 §10.2）。任何持久化写入失败都不得继续发起导航或判定成功。
- **兼容与损坏**：V6 旧窗口缺少新布尔字段时读取按 `false` 补齐（仍只接受 `version=1`）；字段存在但类型不符/版本不符/JSON 非法 → 自检失败 `release_state_corrupt`（不打开浏览器，退出 1）。该文件与 `state.json` 同受 `pending_intent` 恢复优先级约束，**持久化窗口状态优先于内存/上次 status 推导**。

### 4.4 用户级活动登记（`registry.py`，V6 新增）

路径：`<active_dir>/active.json`（默认 `<home>/.usvisa_v3/active/active.json`，目录 0700、文件 0600；`--active-dir` 覆盖仅用于测试/隔离部署）。**只保存哈希指纹与运行标识，不保存任何密码、安全答案、OTP、代理密码、拼接密码或明文姓名。**

```json
{
  "version": 1,
  "claims": [
    {
      "instance_id": "acct-a",
      "pid": 12345,
      "process_create_time": 1798600000.12,
      "account_fp": "sha256:<16 hex>",
      "member_fps": ["sha256:<16 hex>", "sha256:<16 hex>"],
      "proxy_session_fp": "sha256:<16 hex>",
      "egress_ip": "1.2.3.4",
      "workdir_real": "/Users/liuli/.../instances/acct-a",
      "registered_at": "2026-12-30T15:00:00+08:00",
      "updated_at": "2026-12-30T15:00:00+08:00"
    }
  ]
}
```

- 指纹口径（仅哈希、不可逆、不含原文）：
  - `account_fp` = `"sha256:" + sha256(username.strip().casefold().encode()).hexdigest()[:16]`（与 `state.account_fingerprint`/探针一致）；
  - `member_fps` = 每人对规范化后的 `"姓 名"`（去首尾空白、内部空白折叠为单空格、转大写，同 `rules.py:30` 姓名生成）计算 `"sha256:" + sha256(("member|"+name).encode()).hexdigest()[:16]`；
  - `proxy_session_fp` = `"sha256:" + sha256(f"session|{proxy_server.lower()}|{proxy_user}|{sid}".encode()).hexdigest()[:16]`；`per_run` 使用本次生成的 `sid`，`fixed` 使用配置 `fixed_session`；
  - `egress_ip` = 启动两次出口采样一致后的 `initial_egress_ip`；
  - `workdir_real` = 本实例工作目录解析后的真实绝对路径。
- 记录生命周期：`register()` 成功后写 `registered_at/updated_at`；`release()` 在 worker `finally` 中按 `(instance_id, pid, process_create_time)` 精确删除自己的记录；不写其他进程记录。
- 原子写：`active.json` 采用临时文件 + `chmod 0600` + `fsync` + `os.replace` + 目录 `fsync`；`active.lock` 用 `fcntl.flock(LOCK_EX)`（短临界区）。损坏/版本不符/字段非法 → `RegistryError`（fail-closed，不覆盖原文件）。
- 过期清理：`psutil.Process(pid)` 不存在/僵尸，或其 `create_time()` 与记录 `process_create_time` 相差超过 1.0 秒（防 PID 复用）→ 视为失效记录清理；只有确认失效才删除，存活进程记录绝不清理。

---

## 5. 配置、凭据与探针门槛

### 5.0 总配置 `instances.json`（600，V6 新增）

```json
{
  "version": 1,
  "instances": [
    {"id": "acct-a", "enabled": true, "config": "instances/acct-a/config.json", "secrets": "instances/acct-a/secrets.env"},
    {"id": "acct-b", "enabled": true, "config": "instances/acct-b/config.json", "secrets": "instances/acct-b/secrets.env"},
    {"id": "acct-c", "enabled": false, "config": "instances/acct-c/config.json", "secrets": "instances/acct-c/secrets.env"}
  ]
}
```

| 字段 | 规则 |
| --- | --- |
| `version` | 必须为整数 `1` |
| `instances` | 非空列表；至少 1 条 `enabled: true`；并发实例数 = 启用条目数（1..N）；**整个列表内 `id` 不得重复** |
| `id` | 字符串，匹配 `^[a-z0-9][a-z0-9_-]{0,31}$`；用于工作目录、告警、日志、终端命令；`enabled:false` 条目也参与 ID 格式/唯一性校验 |
| `enabled` | 必须为布尔；`false` → 不启动且**不做**其配置/凭据/探针业务校验；`true` → 纳入预检与启动 |
| `config` / `secrets` | 非空字符串；相对路径相对 `master_dir`（`instances.json` 所在目录的 realpath）解析；启用实例必须是已存在普通文件、权限无 group/other 位（`mode & 0o077 == 0`）；两文件路径及 realpath 不得相同或跨实例共用 |
| `workdir`（可选） | 非空字符串；相对 `master_dir` 解析，缺省 `instances/<id>/`；启用实例解析后的真实路径必须唯一，且不得与任何启用实例的 `config`/`secrets` 所在工作目录混用（`config`/`secrets` 不得位于其他实例 `workdir` 内）；目录不存在时由 worker 创建（0700） |

- 总配置文件本身必须存在、为普通文件、权限 `mode & 0o077 == 0`（应为 600）；符号链接解析后按真实路径比较。
- 单实例模式快捷等价：`--config` + `--secrets` + 可选 `--workdir`，实例 ID 固定 `default`，工作目录缺省仓库根；仍执行 §5.4 校验与 §5.6 活动登记。
- 每启用实例使用一份独立 `config.json`（§5.1~§5.4 全部规则逐一适用）与一份独立 `secrets.env`（§5.2），探针归档位于该实例工作目录 `probes/P-<n>.json`。
- **只读状态台读取范围（V7）**：`status --instances` 只容忍解析 `version`/`instances` 中启用的 `id`/`enabled`/`workdir`（缺省 `instances/<id>/`，相对 `master_dir` 解析），用于定位各实例最新 `status.json`；不校验/不读取实例 `config.json`/`secrets.env` 内容（总配置本身缺失/JSON 非法 → 打印错误退出 1，不改写）。`status --workdir <dir>` 直接读该目录，ID 显示 `default`。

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
    "manual_start": false,
    "start_mode": "immediate",
    "start_before_release_minutes": null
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
- **启动调度字段（V7）**：`pacing.start_mode` 缺省 `"immediate"`；`pacing.start_before_release_minutes` 仅 `start_mode="before_release"` 时为整数 N，`immediate` 时必须为 `null`/缺省。`before_release` 表示 worker 在完成 done 检查和本实例 flock 后先进入 `SCHEDULED_WAIT`，到下一个放号 `T-N` 才启动 Relay/Chrome/caffeinate/出口采样/活动登记；`manual_start`（登录后 `WAITING_START`）与 `start_mode` 相互独立、可同时配置。示例（30 分钟代理）：`lifetime_minutes=30`、`max_session_minutes=25`、`start_mode="before_release"`、`start_before_release_minutes=15`。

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
- 会话起点：**实际结束 `SCHEDULED_WAIT` 后**，Relay 启动并**第一次成功出口采样**时刻记 `session_start_mono`；随后 `relay.set_lease(session_start_mono + lifetime_minutes*60)`。计划等待期间不启动 Relay/采样、不创建会话租约、不消耗代理寿命。

### 5.3 探针归档门槛（`probes.py`）

用户人工执行探针后归档到**该实例工作目录**的 `probes/P-<n>.json`（0600；多实例默认 `<master_dir>/instances/<id>/probes/`，单实例 `<workdir>/probes/`）：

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
- `load_probe(n)`：文件不存在 / JSON 非法 / `probe != "P-{n}"` / `completed_at` 无时区或无法解析 / 指纹不匹配 → 未通过；`result != "verified"` → 未通过。加载路径固定为 `<当前实例 workdir>/probes/P-<n>.json`，**只接受与当前实例 `account_fingerprint` 匹配的归档，不跨实例复用**。
- 门槛（**不接受任何配置布尔绕过**）：
  - **P-1**：`profile_mode` 缺省时取 `P-1.observations.recommended_profile_mode`，须为 `persistent|fresh`；两者都无 → 自检失败"P-1 未完成，请显式配置 profile_mode"。
  - **P-2**：`reschedule.enabled=true` 必须 `P-2` 通过（`result=="verified"`）；且启动校验要求 `observations.adapter` 含必填键：`entry`（进入改签入口的 selector/文案）、`confirmation_detection`（确认页判定线索）、`old_reference_check`（旧确认号检查方式）、`supports_post_switch`（布尔）。缺任一键 → 自检失败"P-2 归档缺少适配器观察字段，禁止启用改签"。
  - **P-3**：`posts` 长度 2 必须 `P-3` 通过（`result=="verified"`）**且** `observations.modifies_application is False`、`observations.group_preserved is True`、`observations.recoverable is True`、`observations.post_switch_mechanism == "full_reload"`；字段缺失/类型不符/`modifies_application` 非 False/切换机制非 `full_reload` → 自检失败"P-3 未证明双领馆安全切换为整页新文档重载，必须放弃双领馆或补做探针"。
  - **P-4**（登录门槛与登录后页面模板复测）：用于校准 `login_gate_hints`（OTP/验证码识别线索），非启动硬门槛；缺失时日志提示"P-4 未完成，登录门槛按内置特征识别"。P-4 `observations` 还可包含（**修 TD2-03/TD2-08**，未提供时按安全默认处理）：
    - `portal_templates.no_appointment_positive`：经人工记录校准的"无有效预约/空状态/新预约入口"正面标记列表（`[{"selector": "...", "text": "..."}]`，text 为可见文本精确/规范化匹配）；
    - `portal_templates.appointment_markers`：已确认的预约记录/确认入口/详情入口标记列表（用于"存在预约"正面识别）；
    - `portal_templates.unknown_containers`：如可见 `iframe`、未识别预约组件等应直接判 `indeterminate` 的容器选择器；
    - `portal_templates.route_calibration`：`{"generic_calendar_route": "interview|waiver|null", "generic_confirmation_route": "interview|waiver|null"}`，仅当真实日历/确认页标题为 generic 且人工已确认实际路径时填写。
    - **校准门槛**：没有 `portal_templates.no_appointment_positive` 时，`appointment_status` 永不返回 `no_appointment`（返回 `indeterminate(detail="empty_state_uncalibrated")`）；没有 `route_calibration.generic_calendar_route` 时，generic 日历不把 `route` 标为已核实，确认页按 §12.2 判 `unverified_confirmation` 暂停。
    - **对正常守候的影响**：未校准 `no_appointment_positive` 时，恢复/启动核对中的 `appointment_status` 只返回 `indeterminate`，按 §12.5/§14.2 暂停 `existing_status_unclear`（安全侧：绝不把未识别页面当作无预约而重复提交）；未校准 `generic_calendar_route` 时 generic 路线按 `route_unverified` 暂停。因此完成 P-4 模板/路线校准（`result="verified"`）是正常守候的必要前置，由用户人工执行并归档。
  - **P-4 缺失显式提示（修 RC1-01）**：启动校验遇到 P-4 不存在或缺失 `portal_templates` 字段时不阻止启动，但必须把缺失项写入启动日志、`status.json.probe_warnings` 与 `events.jsonl`（`probe_prereq_warning`，不含敏感值），并在首次进入 `WATCH` 前再输出一次终端提示：缺 `no_appointment_positive` → "恢复核对将暂停 `existing_status_unclear`"；缺 `route_calibration.generic_calendar_route` → "generic 日历路线将暂停 `route_unverified`"；缺其他模板字段 → "未知模板按 `indeterminate` 处理"。提示只告知预期行为，不改变任何安全默认。

### 5.4 配置校验清单（`config.py:validate`，任一项失败 → 不打开浏览器，退出码 1）

1. `config.json`/`secrets.env` 权限 600；JSON/env 可解析；必填项类型/格式。
2. `account.username` 非空；`account.security_answers` 为非空字典（键值均非空字符串）；`USVISA_PASSWORD` 非空。
3. `proxy`：`pass_mode ∈ {base, assembled}`；`session ∈ {per_run, fixed}`，`fixed` 时 `fixed_session` 匹配 `^[A-Za-z0-9_-]{1,64}$`；`country` 两位字母；`lifetime_minutes` 整数 6..180；`max_session_minutes` 留空按 `lifetime_minutes-30` 推导，且最终 `1 <= max_session_minutes <= lifetime_minutes-5`；`base` 时 `IPROYAL_PASS` 非空，`assembled` 时 `PROXY_PASS` 与 `PROXY_USER` 非空；代理地址/动态网关/`expected_ip` 合法。
4. `profile_mode` 为 `persistent|fresh` 或 null（按 P-1 解析，§5.3）。
5. `posts` 为 1~2 个且均在 `上海/北京/广州/沈阳/武汉`；2 个 → P-3 门槛（含 observations 字段与 `post_switch_mechanism=="full_reload"`）。
6. `members` 至少 1 人，`surname_en`/`given_name_en` 非空；生成 `names = [f"{surname} {given}".upper()...]`（同 `rules.py:30`，去首尾空白、内部空白折叠为单空格）。
7. `date_range.start/end` 为空或合法 `YYYY-MM-DD` 且 start ≤ end；`blacklist` 日期合法；`time_prefs.parts ⊆ {morning, afternoon}`；`ranges` 为 `HH:MM-HH:MM` 且 lo ≤ hi。
8. `release_overrides` 每个城市用 `windows()` 正则解析（`re.fullmatch` 失败即报错）；城市必须为五城之一。
9. `pacing`：`ready_lead_minutes > warmup_minutes > 0`；`release_window_seconds ≥ 1`；`poll_interval_seconds ≥ 30`；**且 `poll_interval_seconds <= (ready_lead_minutes - warmup_minutes) * 60`**（修 TD2-17：保证 T-15 到 T-5 至少有一个完整刷新间隔，任何 T-15 前的切换到 T-15/T-5 切换/预热至少间隔一个完整轮询间隔）；`poll_jitter_seconds ≥ 0`；`night_rest.start/end` 匹配 `^([01]\d|2[0-3]):[0-5]\d$` 且 `start != end`。
10. **夜间校验（修 TD2-16，端点语义明确）**：夜间区间为跨午夜半开区间 `N = [23:00, 24:00) ∪ [00:00, 07:00)`（`enabled=false` 时跳过）；候选区间为闭区间 `C = [r.at - warmup_minutes, r.at]`（仅预热开始至放号时刻；放号后窗口允许顺延出夜间）；`C ∩ N ≠ ∅` → 拒绝（提示关闭夜间休息或调整放号时间/覆盖）。边界示例：`r.at=07:05, warmup=5m` → `C=[07:00,07:05]` 与 `N` 无交集 → 通过；`r.at=07:00, warmup=5m` → `[06:55,07:00]` 含夜间点 → 拒绝；`r.at=06:55, warmup=5m` → 拒绝；`r.at=23:00, warmup=5m` → `[22:55,23:00]` 含 22:55~22:59:59 → 拒绝；`r.at=22:30, warmup=5m` → 拒绝；`r.at=22:55, warmup=5m` → `[22:50,22:55]` 通过（窗口 22:55:30 仍允许）。对配置的每个城市（`release_overrides` 非空用覆盖值，否则内置）未来 8 天所有候选检查。
11. **改签**：`enabled=true` → 必须先由用户冻结确认 `min_advance_days` 公式（未确认保持 `enabled=false`，程序不擅自改变公式；确认前不得启用）→ P-2 归档通过且 `observations.adapter` 必填键齐全；`current_appointment` 必填 `post`（五城之一）/`date`/`time_slot`/`reference`/`members`（省略取全局 `members`，提供则须与全局 `members` 一致）；`min_advance_days` 非负整数；`reschedules_remaining ≥ 1`（=0 拒绝"剩余改签次数为 0"）；若同时配置 2 个 `posts`，还要求 `P-2.observations.adapter.supports_post_switch is True`，否则拒绝"P-2 探针显示改签流程不支持跨领馆切换"。
12. `posts` 2 个 + `reschedule.enabled=true`：允许，受第 11 条探针字段约束（不设无依据的固定禁令）。
13. `runtime` 数值合法（`alert_repeat_seconds ≥ 5`、`alert_max_repeats ≥ 1`、`evidence_retention_days ≥ 0`、`window_on_exit ∈ {close, keep}`）。
14. **启动调度（V7 新增）**：
    - `pacing.start_mode` 缺省 `"immediate"`，仅允许 `"immediate"|"before_release"`；`pacing.start_before_release_minutes` 仅 `before_release` 时必填整数 N（拒绝 bool/浮点/字符串/负数），且 `N >= warmup_minutes + 1`（至少给启动/登录/就位留 1 分钟；错误提示建议 N ≥ `ready_lead_minutes`，默认 15）；
    - 会话预算可行性（常量 `START_SUBMIT_VERIFY_SECONDS=60`、`START_SAFETY_MARGIN_SECONDS=120`，见 §10.1）：`N*60 + release_window_seconds + START_SUBMIT_VERIFY_SECONDS + START_SAFETY_MARGIN_SECONDS <= min(max_session_minutes*60, (lifetime_minutes-5)*60)`；不满足 → 校验拒绝并明确提示"减小 start_before_release_minutes 或增大 max_session_minutes/lifetime_minutes"；
    - `start_mode="immediate"` 时 `start_before_release_minutes` 必须缺省或 `null`（同时设置 N 即拒绝）；
    - 示例：`lifetime_minutes=30, max_session_minutes=25, start_mode="before_release", start_before_release_minutes=15` → `900+30+60+120=1110 <= min(1500,1500)` 通过；`N=21`（1260+210=1470）通过；`N=22`（1530>1500）拒绝；`N=5`（warmup=5）因 `5 < 5+1` 拒绝；`immediate` 带 N=15 拒绝。

多实例下：启动器对每个 `enabled:true` 实例调用本清单 1~14 项（探针按该实例工作目录与账号指纹）；worker 启动时再次独立执行同一校验（不信任父进程结果）。`enabled:false` 条目不调用本清单。

### 5.5 跨实例静态预检与冲突矩阵（`instances.py:preflight`，任一失败 → 0 子进程、退出 1）

启动器在创建任何子进程/Chrome/Relay 之前，按以下顺序完成：

1. 读取并校验 `instances.json` 结构、`version==1`、全部条目 `id` 格式与整表唯一、`enabled` 为布尔、`instances` 非空；收集启用条目，启用数为 0 → 失败。
2. 对启用条目：校验 `config`/`secrets` 为已存在普通文件且权限合规；解析 `workdir` 真实路径（`Path.resolve()`，不要求目录已存在）；检查所有启用实例的 `config`、`secrets`、`workdir` 真实路径两两不重复，且 `config`/`secrets` 不位于任何其他启用实例 `workdir` 内。
3. 对每个启用实例独立加载配置/凭据（§5.2）并执行 §5.4 全部校验与 §5.3 探针门槛（P-1..P-4 按该实例 `probes/` 与账号指纹）。
4. 基于已解析配置计算静态冲突指纹，按下表检查跨实例重复/交集；任一冲突或校验失败 → 输出**脱敏**错误（实例 ID、冲突类型、字段/文件路径；绝不输出密码/答案/凭据值）并退出 1；不创建子进程、不打开 Chrome、不启动 Relay。

| 冲突维度 | 静态预检（启动器） | 运行中活动登记（worker，§5.6） |
| --- | --- | --- |
| 实例 ID | 整个 `instances` 列表内唯一 | 与存活 claim 的 `instance_id` 相同 → 冲突 |
| 预约站账号 | 启用实例 `account_fp` 重复 → 拒绝 | 与存活 claim 的 `account_fp` 相同 → 冲突 |
| 申请成员 | 启用实例 `members` 规范化姓名指纹集合**有任意交集** → 拒绝 | `member_fps` 集合有任意交集 → 冲突 |
| 固定代理 session | `session=fixed` 的 `proxy_session_fp`（代理网关+代理用户名+sid）重复 → 拒绝 | 所有 claim 比较 `proxy_session_fp` 相同 → 冲突（`per_run` 随机会话哈希也应唯一） |
| 期望出口 IP | 启用实例非空 `proxy.expected_ip` / `PROXY_EXPECTED_IP` 相同（去空白）→ 拒绝 | 以实际采样 `egress_ip`（`initial_egress_ip`）相同 → 冲突（覆盖 `per_run` 撞 IP 与未配置 expected_ip 的情况） |
| 工作目录 | 启用实例 `workdir` 真实路径重复，或 `config`/`secrets` 共用/落入其他实例工作目录 → 拒绝 | 与存活 claim 的 `workdir_real` 相同 → 冲突 |
| 配置文件/凭据共用 | 启用实例 `config`/`secrets` 真实路径相同 → 拒绝 | 不落盘路径；跨总配置复用同一账号由账号/成员/工作目录指纹拦截 |

- 静态预检只读文件、不联网、不启动 Relay、不打开 Chrome、不写活动登记、不创建实例工作目录。
- 失败原因逐条列出全部冲突（按实例 ID 排序），便于一次修正；日志/终端均不打印凭据内容。

### 5.6 运行中活动登记（`registry.py`）

- `ActiveRegistry(active_dir)` 接口：
  - `register(claim: Claim) -> None`：获取 `active.lock`（`LOCK_EX|LOCK_NB` 重试，最长 5 秒；超时/失败 → `RegistryError`，fail-closed）→ 读取 `active.json`（不存在视为空；损坏/版本/字段非法 → `RegistryError` 不覆盖）→ 清理失效记录 → 检查与存活 claim 的冲突（ID、`account_fp`、`member_fps` 交集、`proxy_session_fp`、`egress_ip`、`workdir_real`）→ 冲突抛 `RegistryConflict(kind, instance_id)` → 无冲突则追加本 claim，原子写 + fsync + 目录 fsync → 释放 flock。
  - `release(claim_key)`：获取锁 → 仅删除 `(instance_id, pid, process_create_time)` 匹配的记录（不存在视为成功）→ 原子写回；异常只记日志不阻断退出流程（残留由下次清理）。
  - `active.lock` 锁内操作只做小 JSON 读写，不进行网络/浏览器/等待动作。
- worker 调用时机（§6.1 第 11 步）：完成 Relay 启动、两次出口采样与时钟锚定之后，**打开 Chrome、发起任何 SignIn/官网请求之前**；冲突或任何登记错误 → 立即 `relay.stop()`、不打开 Chrome、终端 + 带实例 ID 的 `strong` 告警、退出 1；其他已登记实例不受影响。
- 释放时机：worker 在 `finally` 中无论成功/暂停/熔断/异常/SIGINT/EOF 都尝试 `release()`；被强杀（SIGKILL/断电）的残留记录由下一次 `register()` 或启动清理按 PID + `process_create_time` 判定失效后删除。
- 登记目录权限校验：目录/文件创建为 0700/0600；若发现目录或文件 group/other 位非零 → `RegistryError`（fail-closed，不改权限静默继续）。
- 测试隔离：`--active-dir <tmp>` 让单测使用临时目录；生产默认固定 `~/.usvisa_v3/active`，不读取环境变量覆盖（避免无意绕过互斥）。

---

## 6. 启动自检与资源编排（`cli.py` + `launcher.py` + `main_loop.py:SELF_CHECK`）

### 6.0 多实例启动器流程（`launcher.py`，V6 新增）

1. `cli.py` 解析 `--instances <path> [--active-dir <dir>]`（与 `--config/--secrets`、`--worker` 互斥）；启动器校验总配置路径存在并调用 `instances.preflight()`（§5.5，含启用实例 §5.4 第 14 项启动调度校验）。
2. 预检失败：打印全部脱敏原因 → 退出 1；**不创建任何子进程、不开 Chrome/Relay、不写活动登记、不创建工作目录**。
3. 预检通过：打印启动摘要（启用数量、实例 ID 列表，不含凭据）→ 为每个启用实例按配置顺序 `Popen`：
   `[sys.executable, "-m", "usvisa_v3", "--worker", "--instances", <master_real>, "--instance", <id>, "--active-dir", <active_dir>]`；`stdin=subprocess.PIPE`、`stdout/stderr` 继承终端、`close_fds=True`；记录 `proc` 与 `(pid, create_time)`。
4. 启动一个 daemon stdin 读线程逐行读取启动器 stdin（EOF → 广播关闭）；主线程轮询子进程状态与信号标志：
   - 行命令解析：`ack all` → 向所有存活 worker 管道写 `ack\n`；`<id> <cmd>`（`cmd ∈ {ack, recheck, start, exit}`）→ 仅向该 ID 的存活 worker 写 `<cmd>\n`；未知 ID/命令/已退出 ID → 仅打印用法提示；向已退出 worker 写管道失败（BrokenPipe）只记录并忽略。
   - `SIGINT`（Ctrl+C）：记录 `interrupted=True` → 向所有存活 worker 发送 `signal.SIGINT` → 最多等待 30 秒让其保存状态/释放登记/关闭资源 → 仍存活的发送 `SIGTERM` 再等 5 秒 → 仍存活 `SIGKILL` → 退出 130。等待期间继续回收已退出子进程。
   - 启动器 stdin EOF（终端关闭/父进程退出）：关闭所有 worker 的 stdin 管道（worker 读到 EOF 走安全停止）并等待退出（最长 30 秒后同上 SIGTERM/SIGKILL），退出码按聚合规则（未中断）。
   - 所有子进程退出后：启动器退出码按 `1 > 2 > 0` 聚合；被 SIGINT 中断固定 130。启动器不自动重启任何子进程。
5. 启动器自身不设置任何业务状态：不写 `state.json`/`status.json`/`runs/`；除第 1 步预检在内存中只读解析 config/secrets 以完成校验与指纹外，不缓存、不落盘、不向 worker 传递任何凭据原文，错误输出仅含实例 ID、字段名与文件路径（脱敏）。

### 6.1 worker 启动自检顺序（单实例与每个 worker 共用）

顺序严格按需求 §6 第 3 步，**任何一步失败都不打开浏览器**；失败通知级别 `strong`（带实例 ID），夜间静默规则见 §10.5；退出码 1：

1. 解析 CLI/本实例配置/凭据 + 全部校验（§5.4；多实例由 `--worker --instances --instance` 定位条目，单实例由 `--config/--secrets/--workdir` 合成 ID `default`）。
2. 若 `state.phase == "done"`：先于任何资源启动提示"已确认预约，无需再次运行"并退出 0（需求 §11.3）。
3. 本实例：`single_writer(<instance_workdir>/state, "run.lock")` 非阻塞 flock；冲突 → 失败提示。
3a. **状态发布初始化（V7）**：先保存上次 `prev_run_id = state.last_run_id` 并（若存在）读取上次 `runs/<prev_run_id>/status.json` 摘要存入内存 `prev_status`（供第 12 步 `resume_event` 判定，避免新建本次目录后"上次"被覆盖）；若 `before_release`，用本机墙钟按第 3b 步求 `r_next` 与 `planned_start_at` 并判定是否需等待；创建本次 `runs/<ts>/`；创建并启动 `StatusPublisher`（§3.2/§4.2）：写入初始 status（`instance_id`、`pid`、`process_create_time=psutil.Process().create_time()`、`start_mode`、`scheduled_start_at`/`scheduled_release_at`、`run_id`；早于 `planned_start_at` 则为 `SCHEDULED_WAIT`，否则为 `SELF_CHECK`），启动独立 daemon 1 秒心跳线程；本步只写本实例运行目录，不创建 Relay/Chrome。
3b. **计划等待启动（V7，仅 `start_mode="before_release"`）**：
   - `releases.next_release(now_local, cfg)` 用本机墙钟与配置放号规则（内置 + `release_overrides`，Asia/Shanghai）求最近一次尚未到来的放号 `r_next`（含目标领馆 `target_post`）；`planned_start_at = r_next.at - N`（第 3a 步已计算则复用同一结果）；
   - 若 `now_local < planned_start_at`：设置 `state=SCHEDULED_WAIT`、`scheduled_start_at=planned_start_at`、`scheduled_release_at=r_next.at`、`next_release_at/r_next`、`target_post`、预算/资源/出口字段为 null/0（§4.2），每 tick（≤1 秒）只做：读本机墙钟比较 `now_local >= planned_start_at`、消费命令/停止信号；**不启动 Relay、不启动/清理 Chrome、不锁 profile、不启动 caffeinate、不采样出口、不登记活动、不初始化 EgressMonitor、不运行预算/出口守卫、不消耗代理会话**，心跳线程照常更新；`exit`/EOF/SIGINT/SIGTERM → 停止等待，写最终状态 `STOPPED`（`exit_code=2`；单实例 Ctrl+C 130；`exit_reason=stdin_exit|sigint|stdin_eof`）安全退出；`ack`/`recheck`/`start`/未知命令忽略；记录 `scheduled_wait_start` 事件；
   - 到点（`now_local >= planned_start_at`）或启动时已不早于 `planned_start_at`：记录 `scheduled_wait_end` 事件（实际时刻、晚到秒数），保持已填计划字段，状态切 `SELF_CHECK`，继续第 4~13 步；此后所有节奏判断只用第 10 步 Relay 校时后的 `now_lb`，本机墙钟不再参与放号调度；若到点后已进入或已过目标窗口，由 §10.7 普通首次启动/已过窗口规则处理（不事后补刷）；
   - 等待中系统睡眠/唤醒不触发业务守卫（无 Relay/预算）；唤醒后本机墙钟已过 `planned_start_at` 即退出等待按上条继续，是否错过由 Relay 校时后判定。
4. Chrome 可用性：定位 `/Applications/Google Chrome.app/Contents/MacOS/Google Chrome`（或 `which`）存在可执行。
5. 清理残留自有 Chrome（`locks.py`，移植 `browser_session.close_previous_chrome`）：只匹配命令行同时含 `--usvisa-v3` 标记与 `--user-data-dir=<本实例 workdir>/profiles/...` 或 `<本实例 workdir>/runs/.../profile` 的 Chrome 主进程（排除 `--type=` 子进程）；通过调试端口 quit，失败 terminate；不触碰其他实例或其他 Chrome。**设计决策**：启动一律关闭残留自有 Chrome，不附着复用（旧 Relay 端口/旧粘性会话已失效，附着不满足"固定出口"；登录态由 persistent profile 磁盘承载）。
6. 本实例 profile 锁：`profile/SingletonLock`（symlink `hostname-pid`）存在且目标 pid 存活且命令行含本 profile → 失败"profile 已被占用"；pid 已死 → 删除陈旧 symlink。`fresh` 模式先清理本实例 `runs/*/profile`。
7. 启动防休眠 `caffeinate -dimsu -w <os.getpid()>`（`power.py`）：
   - 0.3 秒后 `proc.poll() is None` 且 `psutil.pid_exists`；并执行 `pmset -g assertions` 尝试解析属于该 caffeinate pid 的 `PreventUserIdleSystemSleep`/`PreventUserIdleDisplaySleep` 断言（可解析且缺失 → 失败；命令不可用/格式不符 → 降级为进程存活并记录 `caffeinate_assertion=degraded`）；否则自检失败。
   - 运行中每 60 秒复检（`power.check_assertion`）：caffeinate 进程退出或断言消失 → `PAUSED(EXIT_ONLY, reason="caffeinate_lost", critical)`。
   - 主进程退出 `finally` 中 terminate 子进程；`-w` 保证主进程崩溃时子进程自行退出。
8. 启动本实例 Relay（`relay.py`）：`Relay(host, port, user, password, via_socks)`，`start(port=0)` 绑定 `127.0.0.1:0`；**V3 改造（修 TD2-05/TD2-15）**：`start()` 总是启动租约看守线程（租约初值为 None，线程在 `Condition(self._lock)` 锁内等待 `set_lease`），`_lock`/`_cond`/`_track`/`set_lease` 统一同一把 `RLock`；**V3 不移植也不提供 `set_upstream` 方法**（单次运行固定出口，静态检查断言 V3 源码不含该标识符）。
9. 代理出口自检（`egress.startup_check`）：
   - 经本实例 Relay 采样 `https://www.cloudflare.com/cdn-cgi/trace` 两次，间隔 ≥1.0 秒（monotonic）；每次 `probe_egress` 使用 `timeout=(5,10)`、`allow_redirects=False`、`trust_env=False`，且 wall 耗时 ≤10 秒；
   - 第一次成功采样时刻记 `session_start_mono` → `relay.set_lease(session_start_mono + lifetime_minutes*60)`；`session_start_wall` 之后由时钟锚点换算；
   - 任意一次失败/超时 → `relay.stop()`，自检失败退出；
   - 两次 IP 不一致 → 失败；`expected_ip` 存在且不等于采样 IP → 失败；
   - 否则 `initial_egress_ip = first`、`expected_egress_ip = expected_ip or first`，记录 `egress_country`（与配置 `country` 不一致只警告记录，不阻断）；
   - 两次采样保留响应 `Date` 头供第 10 步使用。
10. 时钟偏移估算与锚定（`clock.py`，见 §6.2）：
    - 用第 9 步两次采样的 HTTP `Date` 头计算 `server_epoch` / `uncertainty`，选 `uncertainty` 较小的一次锚定；`|offset vs local time.time()| > 2.0s` → 提示并记录 `clock_offset_ms/clock_uncertainty_ms`（不阻断）；
    - 两次响应均无可用 `Date` → **直接自检失败"无法完成时钟偏移估算"并退出**；不调用 `sntp`、不发起 UDP/其他非 Relay/非白名单出站，也不修改系统时钟；
    - 启动阶段**不发起任何 SignIn/官网请求**（需求 §5.2）。
11. **跨实例活动登记（V6 新增）**：构造 `Claim`（`instance_id`、当前 worker `pid` 与 `psutil.Process().create_time()`、`account_fp`、`member_fps`、`proxy_session_fp`、`egress_ip=initial_egress_ip`、`workdir_real`）→ `registry.register(claim)`；冲突/锁失败/文件损坏/写入失败 → 立即 `relay.stop()`、不打开 Chrome、告警（带实例 ID 与冲突类型，不含敏感值）、退出 1。成功后记录 `registered=True`，后续所有退出路径在 `finally` 调用 `registry.release()`。
12. 读取持久调度与恢复上下文（修 TD2-04/TD2-09）：读取 `state/release_state.json`（非法即自检失败 `release_state_corrupt`）、`state.route_state`；使用第 3a 步保存的 `prev_status`（对应 `prev_run_id` 的上次 `runs/<prev_run_id>/status.json`；文件缺失/不可读视为无历史）计算 `resume_event`（上次 `state.phase=="paused"` 或上次状态为 `PAUSED/MANUAL_WAIT`/`manual_since!=null`）；无暂停历史的普通启动/崩溃重启/计划等待后首次启动 `resume_event=False`。
13. 初始化 `EgressMonitor` 周期采样线程（60s，基于第 9 步状态启动），清理本实例超过 `evidence_retention_days` 的过期 `runs/*`（不删本次 `runs/<ts>/`），进入 `FIRST_SCREEN`。

> 多实例下各 worker 的第 1~13 步（含 3a/3b）并发执行；某 worker 自检任一失败只停自己（退出 1），启动器继续监控其他 worker。第 11 步失败必须释放第 7 步 caffeinate、第 8 步 Relay 并通过 `StatusPublisher.finalize()` 写最终状态。第 3a 步起所有退出路径（含 3b 等待中停止、自检失败）均写最终 `status.json`（§4.2）；第 2 步 done 直接退出不新建运行目录，状态台沿用上次 `DONE`。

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

- **样本计算**：仅使用经同一代理 Relay 的 HTTPS 采样响应 `Date` 头；`rtt = received_mono - started_mono`；`server_epoch = Date_epoch + 0.5 + rtt/2`；`uncertainty = 0.5 + rtt/2`。无可用 `Date` 的样本直接丢弃，无兜底时间源。
- **重锚定门槛**（修 TD1-08）：只接受 `uncertainty <= 1.5s` 的 HTTPS 样本，且满足以下之一才替换锚点：`sample.uncertainty <= current.uncertainty + 0.2`（不劣于现有精度）或 `mono - anchor.mono >= 900s`（满足每 15 分钟复测，新样本仍 ≤1.5s）。慢 RTT 样本（如 rtt 6s → uncertainty 3.5s）直接丢弃、不改变 `now()`。每次接受锚点都计算 `offset = server_epoch - time.time()`；`|offset| > 2s` 记日志警告；每 15 分钟日志复测一次 offset。
- **线程安全**：`apply_egress_sample` 与 `snapshot/now*` 均在同一把锁内读取/替换不可变 `ClockAnchor`；主循环每 tick 只取一次 `snap = clock.snapshot()` 并用其计算 `now_lb/now_ub`。
- **保守边界**（修 TD1-08 提前抢跑）：
  - 触发类（就位检查、预热刷新、放号刷新、窗口内本地读页开始）必须 `now_lb >= 目标时刻` 才动作（锚点误差居中时约晚 `uncertainty`，最坏晚 `2×uncertainty ≤3.0s`，**绝不提前**）；
  - 读页/窗口停止类（快速读页期结束、missed 判定、夜间结束）用 `now_lb >= 边界`（不提前截断窗口）；
  - 静音/进入类（进入夜间静音）用 `now_ub >= 夜间开始`（最坏提前 `2×uncertainty ≤3.0s` 静音）；
  - `valid_time` 用 `now_lb` 判断"时段已过去"（只剔除肯定已过去的时段）。
- 若连续 15 分钟没有任何被接受的带 `Date` 样本，主循环记录 `clock_uncertain` 警告（继续沿用当前锚点 + monotonic，不失败；不存在其他时间源兜底）。
- 调度不直接读 `time.time()` 做判断；不修改系统时钟。
- **V7 唯一例外**：`SCHEDULED_WAIT`（§6.1 第 3b 步）仅用本机墙钟决定"何时启动资源"（`now_local >= planned_start_at`）；它不触发任何 T-15/T-5/T 动作。退出等待后所有放号触发/窗口/静音/预算判断一律使用 Relay 校时 `now_lb/now_ub`；若本机钟与 Relay 校时偏差导致唤醒早/晚，由 §10.7 按真实校时结果处理（唤醒早则继续自检/就位；唤醒晚则按普通启动或 missed）。

### 6.3 睡眠/唤醒检测

- 主循环每 tick 记录 `last_wall = time.time()` 与 `last_mono = time.monotonic()`；若 `(wall_delta - mono_delta) > 5.0s`（macOS `monotonic()` 睡眠期间通常不前进/前进不同步）→ 判定系统睡眠/唤醒：
  - 立即置 `sleep_detected`、强制出口 stale 并 `relay.stop()`；
  - `PAUSED(EXIT_ONLY, reason="system_sleep", level="critical")`，通知"检测到系统睡眠/唤醒，代理会话可能已失效，请重启并先核对官网现状"；不再执行任何页面操作。
- 该检测在 `global_guards()` 中执行，含暂停/夜间/人工等待期间；`SCHEDULED_WAIT` 期间尚未启动 Relay/预算，不执行该业务守卫，仅由等待循环按本机墙钟判断是否到点。
- `caffeinate` 的 60 秒断言复检同样在 `global_guards()` 调度（§6 步骤 7）。

---

## 7. 代理 Relay 与出口监控

> **每实例作用域（V6）**：每个 worker 进程独立创建自己的 `Relay`（随机 loopback 端口）、`EgressMonitor`、出口凭据与 `initial_egress_ip`；实例之间不共享 Relay、不通往其他实例 Relay，任一方 `relay.stop()` 只切断本实例。`initial_egress_ip` 是 §5.6 活动登记的 `egress_ip` 来源；登记在出口采样与时钟锚定之后、Chrome 启动之前完成，登记失败时本实例 Relay 立即停止且不进入浏览器。

### 7.1 Relay（移植 `V2/verify_browser_wall/relay.py` 并改造租约，修 TD1-04/TD2-05/TD2-15）

- 保留：`Relay(host, port, user, password, via_socks=None)`、`start(port=0)`、`stop()`、转发/认证/连接跟踪、`lease_until` 语义；**V3 源码删除 `set_upstream`（不移植、不提供热切换）**，静态检查断言 `usvisa_v3/**` 中不存在 `set_upstream` 标识符（定义与调用均不允许）。
- **租约改造**：统一一把 `threading.RLock`，`Condition` 基于该锁；`_expire` 必须在持锁状态下 `wait`，`stop()` 在锁外执行且幂等：
  ```python
  # V3 relay.py
  class Relay:
      def __init__(self, ...):
          self._lock = threading.RLock()
          self._cond = threading.Condition(self._lock)
          self._lease_mono = None
          self._lease_expired = False
          self._closed = threading.Event()
          self._listener = None
          self._connections = set()

      def start(self, port=0):
          with self._lock:
              self._bind(port)
          threading.Thread(target=self._expire, daemon=True).start()   # 总是启动
          threading.Thread(target=self._accept_loop, daemon=True).start()

      def set_lease(self, deadline_mono: float):
          with self._cond:
              self._lease_mono = deadline_mono
              self._cond.notify_all()

      def _expire(self):
          while True:
              with self._cond:
                  if self._closed.is_set():
                      return
                  deadline = self._lease_mono
                  if deadline is None:
                      self._cond.wait(0.5)
                      continue
                  remaining = deadline - monotonic()
                  if remaining > 0:
                      self._cond.wait(min(30.0, remaining))
                      continue
                  self._lease_expired = True
              self.stop()          # 锁外 stop，避免死锁/重入
              return

      def _track(self, connection):
          with self._lock:
              if (self._closed.is_set() or self._lease_expired or
                      (self._lease_mono is not None and monotonic() >= self._lease_mono)):
                  raise OSError("本地代理已停止")
              self._connections.add(connection)

      def stop(self):
          with self._cond:
              if self._closed.is_set():
                  return
              self._closed.set()
              listener, conns = self._listener, list(self._connections)
              self._listener = None
              self._connections.clear()
              self._cond.notify_all()
          # 锁外关闭 listener/conns
          ...

      def alive(self) -> bool:
          with self._lock:
              return self._listener is not None and not self._closed.is_set() and not self._lease_expired
  ```
- 租约使用 `time.monotonic()`（进程内），与预算/硬上限一致；租约到期内部 `stop()` 并置 `lease_expired`（`alive()` 立即为 False），`EgressMonitor`/主循环将其作为出口熔断处理。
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

> **每实例作用域（V6）**：每个 worker 只拉起并管理本实例工作目录 profile 的可见 Chrome；`--usvisa-v3` 标记 + `--user-data-dir=<本实例 workdir>/...` 是残留清理/归属判定的唯一依据，其他实例或其他 Chrome 一律不碰。Chrome 启动必须在活动登记成功之后；活动登记失败时不得创建 Chrome。每个实例的窗口/页面/调试端口独立，人工验证置前只作用于本实例窗口（§9.4）。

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
- `profile_mode=persistent` → `<instance_workdir>/profiles/persistent`（0700，保留登录态）；`fresh` → `<instance_workdir>/runs/<ts>/profile`（0700，退出后删除，崩溃遗留下次清理）。每实例工作目录唯一（§5.5），故 profile 与 SingletonLock 天然隔离。
- 记录 `chrome_pid`；退出按 `runtime.window_on_exit`：`close`（默认，`page.quit(timeout=3)`）/`keep`（保留，下次启动按 §6.5 清理）。

### 8.2 Page 封装与 JS 调用契约（修 TD1-02/TD1-05/TD2-01/TD2-06）

```python
@dataclass(frozen=True)
class NavResult:
    kind: str                 # ready | ready_other | challenge | calendar | empty | confirmation | ...
    page_kind: str | None
    sample: dict | None
    detail: str = ""
    new_document: bool = True
    doc_time_origin: float | None = None

@dataclass(frozen=True)
class ActionHandle:
    action: str
    old_identity: dict        # begin_action 在动作前 _mark_document() 得到的旧文档身份
    result: dict | None       # 动作脚本一次性返回（如 clicked/not_found/access）
    reloading: bool

class Page:
    def run_js_raw(self, script: str, *args, timeout: float = 5.0) -> Any | None
    def login_action(self, action: str, data: dict|None = None) -> dict|None
        # page.run_js(LOGIN_JS, action, data or {}, timeout=5)   —— login.js 固定 2 参
    def inspect_calendar(self, action: str, rule: Rule, pick: dict|None = None, timeout: float = 5.0) -> dict|None
        # page.run_js(CALENDAR_JS, action, rule.calendar_payload(), pick or {}, timeout=timeout)
        # calendar.js 固定 3 参：const [action, rule, pick] = arguments;
    def real_click(self, selector: str, timeout: float = 5.0) -> bool   # CDP 真实鼠标事件
    def get(self, url: str, expect: str, rule: Rule|None = None, deadline: float = 20.0) -> NavResult
    def begin_action(self, action: str, rule: Rule, pick: dict|None = None,
                     reloading: bool = False, timeout: float = 5.0) -> ActionHandle
    def wait_after_action(self, handle: ActionHandle, rule: Rule, deadline: float = 20.0) -> NavResult
    def screenshot(self, full: bool = False) -> bytes
    def page_text(self) -> str
    def url(self) -> str; def title(self) -> str
    def bring_to_front(self) -> None      # CDP Page.bringToFront
```

- **原生多参**：DrissionPage `page.run_js(script, *args, timeout=...)` 逐参传递，禁止字符串拼接 JS（避免注入/转义问题）；异常统一转换为 `PageActionError(action, type_name)`，不携带参数/原异常文本。
- **白名单守卫**：工具主动导航只允许 `ALLOWED_NAV_HOSTS`（及诊断请求经 Relay 访问 `www.cloudflare.com/cdn-cgi/trace`）。每次观测取当前顶层 URL：若 `scheme != https` 或 host 不在 `ALLOWED_NAV_HOSTS`（`chrome-error://` 除外，由分类器判 `network_error`）→ 暂停"页面离开白名单域名"（EXIT_ONLY）。工具绝不导航到 CEAC/DS-160 等其他站点。
- **真实点击与脚本点击边界（修 TD3-05）**：`real_click(selector, timeout=5)` 通过 CDP `Input.dispatchMouseEvent`（`mouseMoved`/`mousePressed`/`mouseReleased` 于元素中心）执行，单次预算 ≤5 秒，用于需要真实鼠标事件的登录条款勾选/提交（Power Pages 只认真实鼠标事件），不得用 JS `el.click()` 冒充。确认入口是普通站内链接/按钮，允许 `calendar.js` `open_confirmation` 在唯一可见校验通过后执行一次 `.click()`（由 `Page.begin_action` 包装并在动作前记录文档身份），不要求 CDP 真实鼠标事件。`select_post` 的 `<select>` 赋值 + `change` 事件由 JS 执行。
- **新文档身份校验（修 TD2-01）**：`set_load_mode("none")` 下原生 `page.get` 异步返回，旧 DOM 仍然完整；V3 用文档内标记 + `performance.timeOrigin` 判定"主帧确实提交了新文档"：
  - `_mark_document()`：在当前文档执行 `window.__usvisaV3DocNonce = <uuid>; return {nonce: window.__usvisaV3DocNonce, time_origin: performance.timeOrigin, url: location.href}`，得到旧文档身份（若当前页不可脚本执行，则 `nonce/time_origin=None` 并记录 `page.url`）。
  - `_doc_identity()` 返回同结构；**新文档已提交**判据：旧 `nonce` 非空时，当前 `nonce != old.nonce`（新文档无该标记）或 `abs(time_origin - old.time_origin) > 0.5ms`；若当前 JS 不可用（`None`/ContextLost），仅当 `page.url` 变为非空且不同于旧 `url`（如 `chrome-error://` 或新 URL）时视为已提交；否则视为导航尚未完成/仍是旧文档，继续等待。**同 URL 重载必须靠 `nonce`/`timeOrigin` 变化识别，不依赖 URL 变化**。
- **`Page.get` 语义**：
  1. `PageGuard.require_safe()`；`assert_nav_allowed(url)`；
  2. `old = _mark_document()`；调用 `raw_page.get(url, retry=0, timeout=min(deadline, remaining))` 发起导航，记录 `t0 = monotonic()`；
  3. 等待循环（每 0.25s，直到 `monotonic() - t0 >= deadline`）：
     - **先判新文档已提交**；未提交时直接继续等待，**不调用 `gates.observe_page`/`inspect_calendar`/筛选/选择/提交**（旧 DOM 一律不可信）；
     - 已提交后 `gates.observe_page(page)`（读取前后各取一次 `_doc_identity()`，若文档身份又变化则继续等待）：
       - `network_error` / `blocked` / `site_error` → 抛 `PageNetworkError(kind, detail)`；
       - `challenge` → 返回 `NavResult(kind="challenge", new_document=True, ...)`（调用方转人工门）；
       - `ready`：
         - `expect == "signin"`：仅当 `page_kind ∈ {"sign_in","signed_in"}` 返回 `NavResult(kind="ready", page_kind=...)`；若新文档已就绪但 `page_kind` 为 `login_landing/home/schedule/payment_options` 等已知他页，返回 `NavResult(kind="ready_other", page_kind=...)`（由 LOGIN 状态机按 `login.inspect` 判定，**不当作 SignIn 就绪**）；未知/未稳定 → 继续等待；
         - `expect == "calendar"`：调用 `inspect_calendar("inspect", rule)`：`loading`/`None` → 继续等待；终态 `calendar/empty/confirmation/wrong_group/post_missing/route_unverified/route_mismatch/choose_post/access/unrecognized_calendar/payment_gate` → 返回 `NavResult(kind=..., sample=..., new_document=True, doc_time_origin=cur.time_origin)`（`access` 由调用方再看 `gates` 分类）；
       - `loading`/`unobserved` → 继续等待；
  4. 超时仍未到终态 → 抛 `PageNetworkError("timeout")`（若从未观察到新文档，detail 为 `new_document_not_observed`）。
  - 首屏、登录导航、`open_calendar`、预热刷新、放号刷新、`late_recovered` 全部走 `Page.get`；**刷新命令发出到终态返回前，主循环不执行 `inspect_calendar` 筛选/选择/提交**（不读旧 DOM）。
- **动作与等待契约（修 TD2-01/TD3-01）**：动作执行与等待拆成两个显式 API，全文统一为"一次 `begin_action` + 一次 `wait_after_action`"；`wait_after_action` **只等待、绝不再次调用动作脚本/点击**：
  - `begin_action(action, rule, pick=None, reloading=False, timeout=5.0)`：先 `PageGuard.require_safe()`（导航类动作再 `assert_nav_allowed`）；**先 `old = _mark_document()`**；再调用 `inspect_calendar(action, rule, pick, timeout=timeout)` **恰好一次**（异常转 `PageActionError`）；返回 `ActionHandle(action, old_identity=old, result=脚本返回, reloading=reloading)`。`select_post`/`open_confirmation`/`open_days`/`next_month`/选日选时/提交等所有页面动作均经此入口，动作次数恒为 1。
  - `wait_after_action(handle, rule, deadline=20)`：只读取页面状态并等待，不得调用 `inspect_calendar(action)`/点击/修改页面：
    - `select_post`（`handle.reloading=True`）：用 `handle.old_identity` 按与 `Page.get` 相同的判据确认新文档已提交 → 在新文档上等 `expect="calendar"` 终态并核对 target 领馆/团体/route；旧日历 + 新 select 值的 DOM 不被接受；超时抛 `PageNetworkError("post_switch_timeout")`，调用方按 §10.2 暂停 `post_switch_failed`，不重试。仅当 P-3 `post_switch_mechanism=="full_reload"` 才允许启用双领馆；`partial`/缺失时配置校验直接拒绝（不提供"旧 DOM + 新 select 值"或同文档局部更新的放宽）。
    - `open_days`/`next_month` 等局部重绘（`reloading=False`）：不要求新文档；每 0.25 秒只读 `inspect_calendar("inspect", rule)`，直到返回非 `loading` 且连续两次结构摘要一致或目标状态达成（deadline 5 秒），不误等整页导航。
    - `open_confirmation`：动作前的旧文档身份已由 `handle.old_identity` 记录，动作脚本只执行一次 `.click()`；点击后每 0.5s 只读 `inspect_calendar("inspect", rule)`（导航/ContextLost 异常继续重试），**只接受确认页终态**（`confirmation`/`unverified_confirmation`/`route_mismatch`/`route_unverified`/`challenge`/`blocked`）；`calendar`/`empty`/`access`/`loading`/`None` 可能仍是旧文档或导航未完成，一律继续等待至 20s；支持整页重载（文档身份变化）与同文档内容切换（新终态），旧页状态不会被当作确认结果；超时返回 `indeterminate(detail="confirmation_open_timeout")`。
  - 调用点统一写法：`h = page.begin_action("select_post", rule, reloading=True); res = page.wait_after_action(h, rule, deadline=20)`（`open_confirmation` 先检查 `h.result.kind == "clicked"` 再 wait；`open_days`/`next_month` 同理）。禁止"先单独 `inspect_calendar(action)` 再 `wait_after_action(action)`"导致动作执行两次或标记晚于动作。

### 8.3 渲染页分类（`gates.py`，移植 `site_check.PAGE_SNAPSHOT` + `classify_page`）

- 复用 `V2/verify_browser_wall/site_check.py` 的 `PAGE_SNAPSHOT`、`classify_page`、状态集合：`network_error / loading / unobserved / blocked / challenge / site_error / ready`（以及 `page_kind`：`sign_in / signed_in / payment_options / ...`）。
- **V3 修改**：
  1. 挑战页 detail 文案改为人工语义（如"官网正在进行安全验证，需要人工完成"），删除原"（程序自动处理）"字样；
  2. 在 `classify_page` 前增加 V3 阻断文案预判（修 TD1-27）：标题/正文命中 `Error 1015|Access denied|访问被拒绝|rate limit|请求过于频繁|too many requests|Error 1020|1020` → `blocked`；
  3. 返回 `Result(state, detail, awaiting_page, page_kind, nav_count)` 不变。
- `wait_page(page, predicate, timeout=20)`：每 0.25s 观察（不刷新），供 `Page.get`/`wait_after_action` 使用。

### 8.4 首屏过墙分类（状态 `FIRST_SCREEN`）

1. 用同一 Relay 拉起可见 Chrome → `nav = page.get(SIGNIN_URL, expect="signin", deadline=30)`（内部等待新文档提交并按 §8.2 等待终态，期间不重复刷新）。首屏首次加载上限 30 秒，覆盖实测曾达 24 秒的过墙/渲染；`Page.get` 一旦分类为明确错误页（`blocked`/`network_error`/`site_error`）立即失败不等到 30 秒；其余常规导航（登录后日历、`select_post`、`late_recovered`）上限仍为 20 秒。
2. 分类结果处理表（与需求 §5.2 四分支对齐；`site_error/unobserved/timeout` 归入失败分支）：

| 结果 | 动作 | 提醒级别 |
| --- | --- | --- |
| `ready`（`page_kind ∈ sign_in/signed_in`，且已确认新文档，非旧 DOM） | 进入 `LOGIN`（已登录则走认证后核对） | info |
| `ready_other`（新文档已就绪但 `page_kind` 为 `login_landing/home/schedule` 等） | 进入 `LOGIN`，由 `login.inspect` 判定（公开首页归 `login_landing` 导航回 SignIn；home/schedule 走认证后核对） | info |
| `challenge` | 进入 `MANUAL_WAIT(reason=first_screen_challenge)`：置前 + 强提醒，循环观察直到离开 challenge；离开后 `ready` → `LOGIN`；`blocked`/`network_error`/`site_error` → 按下两行 | strong |
| `blocked` | 关闭窗口、`relay.stop()`、通知"首屏被拒（可能 IP 信誉/会话问题），请换 session 或供应商重试"、退出码 1 | strong |
| `network_error` / `site_error` / `unobserved` / 超时（含 `new_document_not_observed`） | 关闭窗口、`relay.stop()`、通知"首屏网络错误/站点不可用，未重试，请重试启动"、退出码 1（等价需求失败分支，不重试刷新） | strong |

---

## 9. 登录状态机与人工验证

> **每实例作用域（V6）**：登录状态机、人工验证门、窗口置前与提醒都只运行在本 worker 进程内，操作本实例自己的 Chrome/Relay/凭据；一个实例出现 CF/atlasCaptcha/OTP 进入 `MANUAL_WAIT` 不阻断其他实例的自动流程，也不把其他实例窗口置前。人工门恢复只继续本实例状态机，不重放本实例或其他实例的已提交操作。

### 9.1 `login.js`（新写，字段级参考 `b2c.py` 与 `portal.js`，**不含任何自动打码/自动过 CF/自动换 IP**）

单一脚本，`Page.login_action(action, data)` 固定 **2 个 JS 参数** `const [action, data] = arguments;`，`action ∈ {inspect, inspect_terms, fill_credentials, submit_kba}`。**`login.js` 不包含任何长等待/轮询动作**（原 `submit_terms` 已改为 Python 状态机 + `Page.real_click`，见 §9.3，修 TD2-06）。`login.js` 入口来源守卫：仅当 `location.protocol==="https:"` 且 host ∈ `{www.usvisascheduling.com, usvisascheduling.com, atlasauth.b2clogin.com}` 时执行；测试台通过 `data.test_origin === location.origin` 且 `location.hostname==="127.0.0.1"` 显式放行 loopback（生产 payload 永不设置该字段，§19.3，修 TD2-07）。`inspect`/`inspect_terms` 返回（**只返回布尔/分类，不返回任何页面已有输入值或答案**）：

```json
{"kind": "cf_challenge|blocked|atlas_captcha|email_otp|login_form|kba|terms|password_change|home|login_landing|schedule|loading|unknown",
 "url": "...", "title": "...",
 "login_form_ready": true,
 "prefilled": {"username_nonempty": true, "password_nonempty": true},
 "captcha": {"present": true, "input_found": true, "img_found": true},
 "otp": {"present": false, "evidence": ""},
 "kba": [{"n": "1", "q": "问题原文", "has_value": false}],
 "terms": {"checkboxes": [{"selector": "#terms-conditions-confirmation", "checked": false},
                           {"selector": "#confidentiality-agreement", "checked": false}],
           "checked_count": 0, "submit": "#submit-agreement", "submit_present": true, "submit_enabled": false},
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
- `inspect_terms()`：只读返回与 `inspect` 同结构的 `kind`/`terms`/挑战或验证码状态（单次 ≤5 秒）；**不点击、不等待**。
- **条款页动作（修 TD2-06，取代原 `submit_terms`）**：`login.js` 不提供长等待/点击提交动作；条款勾选与提交由 Python `login.py` 状态机用 `Page.real_click` 驱动（§9.3）：
  - 逐项对未勾选的 `#terms-conditions-confirmation`、`#confidentiality-agreement` 调用 `Page.real_click(selector)`（CDP 真实鼠标事件），每项最多 3 次点击+回读 `inspect_terms` 确认 `checked==true`；仍失败 → 暂停 `terms_failed`（不强行 JS 篡改勾选）；
  - 两项均勾选后，Python 每 0.5 秒 `inspect_terms` 轮询 `terms.submit_enabled`，总时限 **45 秒**（从进入条款页起算，主循环计，不阻塞在 JS）；期间出现 CF 挑战/图形验证码/OTP → 转 `MANUAL_WAIT`；45 秒仍不可用 → 暂停 `terms_failed`；
  - 可用后记录 `terms_submit_started_mono`，`Page.real_click("#submit-agreement")` 真实点击一次，随后 Python 每 0.5 秒 `inspect` 轮询页面离开条款页，总时限 **60 秒**（从点击提交起算）；离开 → 按新 `kind` 继续；期间出现挑战/验证码/OTP → `MANUAL_WAIT`；60 秒未离开 → 暂停 `terms_failed`（截图/页面文本证据）；
  - 全过程**无 `ensure_passed`/`NET_HEAL` 分支**，任一单次 `run_js`/点击调用 ≤5 秒。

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
- `login_landing` → `Page.get(SIGNIN_URL, expect="signin")` 导航一次（白名单页面，等待新文档提交）；返回 `challenge` → 人工门；`ready`（sign_in/signed_in）或 `ready_other` → 继续 `inspect`；失败按 §8.4 失败分支。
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
- `terms`（Python 状态机 `TermsState(phase, entered_mono, submit_started_mono, click_attempts)`，修 TD2-06）：
  - `check`：`login_action("inspect_terms")` 读取 `terms.checkboxes`；若出现挑战/验证码/OTP → `MANUAL_WAIT`；逐项 `Page.real_click(selector)`（每项最多 3 次，每次后 0.5s `inspect_terms` 回读 `checked`），全部勾选后进入 `wait_submit`；3 次仍失败 → 暂停 `terms_failed`（EXIT_ONLY，截图）；
  - `wait_submit`：每 tick `inspect_terms`（单次≤5s）；`kind != terms` → 按新 kind 分派；挑战/验证码/OTP → `MANUAL_WAIT`；`terms.submit_enabled == true` → 记 `terms_submit_started_mono=monotonic()`，`Page.real_click("#submit-agreement")` 一次成功后进入 `wait_leave`；`monotonic() > entered_mono + 45s` → 暂停 `terms_failed`（EXIT_ONLY）；点击返回 False → 暂停 `terms_failed`；
  - `wait_leave`：每 tick `inspect`（单次≤5s）；`kind != terms` → 按新 kind 继续（通常 `home/schedule/kba`）；挑战/验证码/OTP → `MANUAL_WAIT`；`monotonic() > submit_started_mono + 60s` 仍为 `terms` → 暂停 `terms_failed`（EXIT_ONLY）；
  - 任何单个 JS/点击 ≤5 秒，45/60 秒总时限全部由主循环计算，不阻塞在 JS 内。
- `LOGIN_WAIT` 中 `inspect`：
  - 新 kind 为 `kba/terms/otp/challenge/captcha/home/schedule/login_landing` → 按对应分支继续；
  - `login_form` 且 `error_kind` 非空（`captcha`/`credentials`/`other`）→ 暂停 `login_rejected_<error_kind>`（EXIT_ONLY，不自动重试账密，避免烧 IP）；
  - `login_form` 且无错误、30 秒内无进展 → 暂停 `login_stalled`；总等待上限 30 秒/步（条款页 45s/60s 由上述 Python 状态机独立计算）。
- `loading/unknown` → 继续轮询；`LOGIN_WAIT` 总时限 30 秒，超时 → 暂停 `login_stalled`（截图/页面文本）。

**登录掉线重试**（运行期 `WATCH`/`VERIFYING` 前检查到登录页，修 TD2-14）：
- `login_retry_used` 初始 False，每次成功读到日历/空日历后重置 False。
- 页面 `inspect.kind == login_form` 且无 `captcha`/`otp`/`cf_challenge` 挑战且 `error_kind==""` 且 `login_retry_used == False` → 置 `login_retry_used=True`，走一次正常登录流程 `login_action("fill_credentials", ...)`：
  - 页面为空或预填内容与配置一致（JS 保留相同值不重填）→ 点击 `#continue` 一次，实现"无冲突内容 → 自动重试 1 次"；
  - 预填内容与配置不一致 → JS 返回 `{kind:"mismatch"}` → **暂停 `credential_mismatch`（EXIT_ONLY，绝不覆盖）**；
- 否则（有验证/OTP/挑战、`error_kind` 非空、或已重试过）→ 有验证/OTP/挑战走 `MANUAL_WAIT`，错误/已重试走暂停（EXIT_ONLY）。

**条款 + 验证人工门**：任何时刻 `inspect` 返回 `cf_challenge`/`atlas_captcha`/`email_otp` → `MANUAL_WAIT`，绝不自动点击/输入/打码。

静态红线（测试强制，§19）：V3 源码不得出现 `_captcha_solver`、`solve_image`、`_fill_login_captcha`、`ensure_passed`、`_challenge_guard`、`CAPTCHA_SOLVER`、`NET_HEAL`、`turnstilePatch`。

### 9.4 人工验证门（`manual.py`，状态 `MANUAL_WAIT`）

- 进入：`bring_to_front()` + `alerts.raise_event(event_id, level="strong", message, repeat=True)`；消息含原因与**距放号剩余时间**（若存在即将到来的 `r`：`距放号（<post> HH:MM）还有 X 分 Y 秒`；否则显示"距下次放号还有 ..."）；记 `manual_since/manual_reason`，`status.detail` 同步。
- 每 tick（0.5s）重新 `inspect`/分类，按 `resume_when(kind)` 判定恢复（如 cf_challenge 离开、captcha 离开、otp 离开、first_screen challenge 变 ready）。
- 恢复：`alerts.resolve_event(event_id)`，清 `manual_since`，记录 `pause_started_at/resume_at`，执行 §10.7 恢复判定；**不重放已提交动作**。
- 人工验证期间：预算/硬上限/夜间/睡眠/出口看守继续生效；软件不推进轮询节奏；夜间只看窗口置前、终端日志，不出声（§15.1）。

---

## 10. 守候调度器（`scheduler.py` / `releases.py` / `budget.py`）

> **每实例作用域（V6）**：调度器、`state/release_state.json`、`route_state`、预算/硬上限、夜间标志、快速读页与恢复判定都在各自 worker 内独立运行，只读写本实例工作目录；实例的放号窗口、暂停、`missed` 与 `late_recovered` 互不影响。本节所有规则对单实例与多实例 worker 完全相同。

### 10.1 常量与覆盖（移植 `V2/booking/release.py`）

- `WEEKLY`（`release.py:9-10`）：上海 `(0,15,0)`；北京 `(3,11,0)`；广州 `(1,10,0),(2,9,30)`；沈阳 `(3,12,0)`；武汉 `(3,16,0)`。
- 默认 `warmup=5m`、`window=30s`、`ready_lead=15m`、`regular=300s ± 30s`（配置可改，夜间校验用配置值）。
- `next_release(post, now, override)` 移植 `release.py:42-56` 语义；V3 另增 `releases_between(posts, now_lo, now_hi)` 返回区间内所有 `(post, Release)`，供预算与恢复判定。
- **V7 新增常量**：`RELEASE_RETRY_MIN_REMAINING_SECONDS = 5.0`；`RELEASE_RETRY_MAX_DEADLINE_SECONDS = 20.0`；`START_SUBMIT_VERIFY_SECONDS = 60`、`START_SAFETY_MARGIN_SECONDS = 120`（与 §5.4 第 14 项共用）；`STATUS_HEARTBEAT_SECONDS = 1.0`；`STATUS_STALE_SECONDS = 5.0`；`STATUS_PROC_CREATE_TOLERANCE_SECONDS = 1.0`。
- **启动调度辅助**：`releases.next_release_for_start(now_local, cfg)` 用本机墙钟 `datetime.now(CHINA)` 与 `release_overrides` 求 `posts` 中最近的未来放号 `(target_post, r_next)`（同刻按配置顺序），仅用于 `SCHEDULED_WAIT` 的 `planned_start_at = r_next.at - timedelta(minutes=N)`；到点后一切放号/窗口/静音/预算判断仍用 `Clock.now_lb/now_ub`。
- 时区：`CHINA = ZoneInfo("Asia/Shanghai")`。

### 10.2 双领馆调度（`posts` 长度 2 且 P-3 门槛通过；P-3 必须记录 `post_switch_mechanism="full_reload"`，`partial`/缺失拒绝）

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
- **临近放号固定（修 TD1-06/TD2-02/TD2-17）**：
  - `READY_CHECK` 到达 `r.at - ready_lead`（`now_lb`）时，若双领馆且当前页面领馆 != `target`：
    - 若距上次切换（内存 `last_switch_mono`，或重启后取 `release_state.last_switch_at` 换算）≥ `poll_interval_seconds`（或从未切换）→ 发起前持久化 `release_state.last_switch_at`（fsync）、记 `last_switch_mono=now_mono`；然后调用 `h = begin_action("select_post", rule, reloading=True)`（内部先 `_mark_document()` 再执行一次领馆选择）与 `wait_after_action(h, rule, deadline=20)` 等待官网重载并核对新文档中的领馆/团体/route（动作只执行 1 次）；
    - 若不足一个轮询间隔 → 记录 `switch_deferred_for_interval` 异常日志，最早允许切换时刻 = `last_switch + poll_interval`；配置校验已强制 `poll_interval_seconds <= (ready_lead_minutes - warmup_minutes)*60`，故该时刻不晚于 `r.at - warmup`；
      - 若 `last_switch + poll_interval < r.at - warmup` → 到点切换；
      - 若恰好等于 `r.at - warmup` → 允许与 T-5 预热合并（预热刷新用 `begin_action("select_post", rule, reloading=True)` + `wait_after_action(h, rule, deadline=20)` 代替 `page.get`，两者间隔至少一个完整轮询间隔）；若因时钟偏差导致最早允许时刻 > `r.at - warmup` → 不强行缩短间隔，暂停 `PAUSED(EXIT_ONLY, reason="post_switch_interval_blocked")`；
    - **无论哪种路径，最迟 T-5 预热完成时必须已位于 `target`。**
  - 从 T-15 就位检查起直到 `r.end`，`target` 固定为下一放号领馆，不轮转；**窗口内（`[r.at, r.end)`）任何路径（WATCH、READY_CHECK、RECOVERY、release_retry、late_recovered）都绝不调用 `select_post`/`open_calendar` 或切换领馆**；唯一允许的窗口页面导航是已固定的 `target` 上的显式导航：T 刷新 `release_refresh`（1 次）、条件补刷 `release_retry`（最多 1 次）或人工恢复 `late_recovered`（最多 1 次），且补刷/人工恢复共用唯一额外额度、合计 ≤2 次（§10.3/§10.7，需求 §7.5/§14.9）；其余只读当前页。
  - 进入快速读页前校验 `inspect_calendar("inspect", rule)` 返回的 `post == target`；若不符 → `PAUSED(EXIT_ONLY, reason="post_mismatch")`（不读错领馆、不在窗口内切换）。
- **切换动作契约（修 TD2-01/TD3-01；修 RC1-04）**：仅当 P-3 记录 `post_switch_mechanism=="full_reload"` 才允许双领馆（`partial`/缺失配置校验拒绝）；`h = begin_action("select_post", rule, reloading=True)` 由 `begin_action` 先记录旧文档身份、再恰好执行一次领馆选择脚本（`select_post`：设置领馆下拉并派发 change）；`wait_after_action(h, rule, deadline=20)` 只等待、不重复派发动作，必须观察到新文档并核对 `post == target`/团体/route；若返回 `wrong_group`/`post_missing` → 暂停 EXIT_ONLY；若 20 秒未出现目标领馆日历 → 暂停 EXIT_ONLY `post_switch_failed`；切换本身计为本次周期的刷新（不再叠加 `page.get`）。
- **窗口额外导航（`release_retry` / `late_recovered`）与领馆（修 TD2-02，窗口内绝不切换）**：
  - 恢复事件发生在窗口内 `[r.at, r.end)` 时，先只读 `inspect_calendar("inspect", rule)`：若当前可读日历的 `post != target` → 这是 T-15/T-5 固定不变量被破坏的异常，**直接 `PAUSED(EXIT_ONLY, reason="post_mismatch")`，不切换、不刷新、不读错领馆**；
  - 条件补刷 `release_retry` 与人工恢复 `late_recovered` 的唯一导航均固定为 `page.get(CALENDAR_URL, expect="calendar", rule, deadline=min(20, max(1, remaining_window_lb-1)))`（针对当前已加载且已固定的 `target`；不得用 `select_post`/`open_calendar` 代替）；返回终态后核对 `sample.post == target`，不符 → 调用对应 `mark_window_failed("release_retry"|"late_recovered")`（置对应 failed=true；**绝不改任何成功标志为 false**）并 `PAUSED(EXIT_ONLY, reason="post_mismatch")`；
  - 恢复事件发生在窗口前（`now < r.at`）时，按上面的 T-15/T-5 固定/切换规则切换到 `target` 后再进入窗口；窗口内页面必须已在 `target`。
- **改签 + 双领馆**：允许配置，但要求 `P-2.observations.adapter.supports_post_switch is True`（§5.4 #11）；若探针不支持，校验拒绝并引用探针字段，而不是设计单方面禁止。

### 10.3 刷新计划（核心算法，修 TD1-13/TD1-14/TD2-04/TD2-09/TD2-12；V7 条件补刷与共享额外额度）

调度状态分为持久化状态与进程内派生状态：

- **持久化部分以 §4.3 `state/release_state.json` 为唯一事实来源**，按窗口键 `post|release_at` 记录：`ready_checked`、`warmup_attempted/warmup_result`、`release_attempted/release_no_data/release_ok/release_failed`、`release_retry_used/release_retry_ok/release_retry_failed`、`late_recovered_used/late_recovered_ok/late_recovered_failed`、`missed_reported`；全局 `last_switch_at/last_switch_wall`。启动时读取并覆盖内存；所有“是否已尝试/已成功/已失败/额度已用”判定只读该文件，禁止仅凭内存或上次 `status.json` 推导。
- **派生口径**：`window_ok = release_ok or release_retry_ok or late_recovered_ok`；`extra_used = release_retry_used or late_recovered_used`；`release_retry_used` 与 `late_recovered_used` 互斥（任一为 true 时任何路径不得再置另一个）。`release_no_data` 不是失败标志，仅表示 T 刷新已尝试但未拿到可用放号数据，是自动补刷的唯一触发条件。
- **置位顺序（安全边界）**：
  - 发起 `warmup_refresh`/`release_refresh`/`release_retry`/`late_recovered` 导航前，先原子写+fsync 置对应 `warmup_attempted=true` / `release_attempted=true` / `release_retry_used=true` / `late_recovered_used=true`（后两者必须 `not extra_used`）；写失败 → `PAUSED(EXIT_ONLY, reason="release_state_io_error")`，不发起导航。
  - 导航结果 fsync：warmup → `warmup_result="ok"|"failed"`；T `release_refresh` 按下方分类置 `release_ok`/`release_no_data`/`release_failed` 或转 `MANUAL_WAIT`；`release_retry` → `release_retry_ok=true` 或 `mark_window_failed("release_retry")`（`release_retry_failed=true`）；`late_recovered` → `late_recovered_ok=true` 或 `mark_window_failed("late_recovered")`（`late_recovered_failed=true`）；挑战/验证码/OTP 不写对应 ok/failed，转 `MANUAL_WAIT` 后按 §10.7 只读判定。
  - `mark_window_failed(kind)`：`warmup` 置 `warmup_result="failed"`；`release_refresh` 置 `release_failed=true`；`release_retry` 置 `release_retry_failed=true`；`late_recovered` 置 `late_recovered_failed=true`；**绝不把任何成功标志（`release_ok`/`release_retry_ok`/`late_recovered_ok`）改回 false**；失败只置对应 failed 并强制暂停。
  - 记录 missed 前先 fsync `missed_reported=true`；`last_switch_at` 在每次 `select_post` 发起前写入。任何持久化写失败都不得继续发起导航或判定成功。
- 进程内派生状态：`last_refresh_mono`、`next_regular_due_mono`、`pause_started_mono/wall`、`resume_event`（§6.1 第 12 步 / §10.7）、`fast_read` 标志、`window_nav_inflight` 单飞标志。
- 通道角色区分：启动/窗口外恢复进入 WATCH 且 `resume_event=False` 为普通启动；上次运行处于 `MANUAL_WAIT/PAUSED` 且本次重启为恢复事件；进程内离开 `MANUAL_WAIT/PAUSED` 也是恢复事件。普通启动落入窗口（`resume_event=False`）**绝不记 `late_recovered`**：未 attempted → 按 `release_refresh` 执行 1 次；T 已 `release_no_data` 且额度未用 → 自动 `release_retry`；已 `window_ok` → 本地 `fast_read`；已失败 → 暂停（0 导航）；`used` 无结果 → `window_action_outcome_uncertain`（0 导航）。

**普通刷新时间锚点**（修 TD1-13）：
- 每次成功 `regular_refresh` 后：`next_regular_due_mono = now_mono + poll_interval + jitter()`（`jitter() ∈ [-poll_jitter_seconds, +poll_jitter_seconds]`，`jitter=false` 为 0）。
- 放号窗口结束后（`now_lb >= r.end`）：`next_regular_due_mono = r_end_mono + poll_interval + jitter()`（**以窗口结束 T+window 为锚点**，与 §16.2 一致；不再以 T 为锚点）。
- 预热后至放号前抑制普通刷新。
- **预热避让**：若计算出的 `next_regular_due_mono` 落在 `[r.at_mono - warmup_mono - margin, r.at_mono - warmup_mono)`（`margin = max(poll_jitter_seconds, 60)` 秒）→ 直接顺延为 `r.at_mono - warmup_mono`（与预热合并为一次，不出现 1 秒内两次请求）。
- **暂停冻结节奏（修 TD1-14）**：进入 MANUAL_WAIT/PAUSED 时记录 `pause_started_mono`；恢复时：
  - 若恢复判定走窗口相关动作（`release_retry`/`late_recovered`/`missed`，§10.7）→ 由 §10.7 接管，窗口结束后按 `r.end` 重锚；
  - 否则（窗口外恢复）`paused_dur = resume_mono - pause_started_mono`；若 `next_regular_due_mono` 非空则 `next_regular_due_mono += paused_dur`（保留暂停前剩余间隔，不会一恢复就刷新）；若为空则设 `resume_mono + poll_interval + jitter()`。恢复后至少先做只读恢复检查（§12.5），普通刷新仍按顺延后的时刻到来。

**每 tick 的 `due_action(now_lb, snap)`**（按优先级返回下一个动作；窗口恢复判定先由 §10.7 的 `recover_window_state()` 执行并可能直接转入 PAUSED/fast_read/动作）：

0. 若存在 `pending_intent` 或提交结果不明 → 只走 §12 只读核对，不返回任何导航/补刷动作。
1. 若 `now_lb >= hard_cap` / 预算到期 → 由 `budget` 接管（§10.6），不返回刷新动作。
2. 取 `target` 及对应最近 `r`（§10.2）：
   - 若 `r` 处于窗口 `[r.at, r.end)`（`now_lb >= r.at` 且 `now_lb < r.end`）：
     - 若 `win.release_failed or win.release_retry_failed or win.late_recovered_failed` → 不返回动作，由暂停路径保持 `PAUSED(EXIT_ONLY)`（对应 `release_refresh_failed`/`release_retry_failed`/`late_recovered_failed`；0 导航）；
     - 若 `win.release_retry_used and not win.release_retry_ok and not win.release_retry_failed`，或 `win.late_recovered_used and not win.late_recovered_ok and not win.late_recovered_failed` → `PAUSED(EXIT_ONLY, reason="window_action_outcome_uncertain")`（0 导航；额外导航结果未落盘/崩溃；进程内人工恢复由 §10.7 先处理）；
     - 若 `win.window_ok`（`release_ok or release_retry_ok or late_recovered_ok`）：
       - 若 `win.release_ok and not win.extra_used` 且处于 `in_process_manual` 恢复路径 → 由 §10.7 执行恰好 1 次 `late_recovered`；
       - 否则本地 `fast_read`（0 导航；执行前按下方 `fast_read` 前置保护；推入 `MANUAL_WAIT` 或已用额度等场景由 §10.7 分支处理）；
     - 若 `win.release_attempted and win.release_no_data and not win.extra_used`：
       - 若 `(r.end - now_lb) < RELEASE_RETRY_MIN_REMAINING_SECONDS` → fsync `mark_window_failed("release_refresh")`（`release_failed=true`）→ `PAUSED(EXIT_ONLY, reason="release_refresh_failed")`（0 导航）；
       - 否则返回 `release_retry`（前置校验与契约见下）；
     - 若 `win.release_attempted`（无 `release_no_data`/成功/失败/额外额度）→ `PAUSED(EXIT_ONLY, reason="window_action_outcome_uncertain")`（0 导航；崩溃/导航结果未落盘；挑战转人工与进程内人工恢复由 §10.7 处理）；
     - 否则（`release_attempted=false` 且 `extra_used=false`）：
       - 若本次为恢复事件（`resume_event=True` 且窗口内恢复）→ 由 §10.7 执行 1 次 `late_recovered`（不发 `release_refresh`）；
       - 否则（fresh start 落入窗口）→ 返回 `release_refresh`（发起前 fsync `release_attempted=true`；不提前抢跑）。
   - 若 `r` 在未来（`now_lb < r.at`）：
     - 若 `now_lb >= r.at - ready_lead` 且 `ready_checked == False` → 返回 `ready_check`（纯本地；必要时双领馆切换见 §10.2；完成/发起时 fsync `ready_checked=true`）；
     - 若 `now_lb >= r.at - warmup` 且 `warmup_attempted == False` → 返回 `warmup_refresh`（发起前 fsync `warmup_attempted=true`；双领馆且页面不在 target 时用 `select_post` 代替 `page.get`）；
     - 若 `now_lb >= r.at - warmup`（预热已尝试/已做）→ 抑制普通刷新，等待 `r.at`；
     - 否则按 `next_regular_due_mono` 判断普通刷新（若落在避让区间已顺延）。
3. 否则（无临近放号）：
   - 夜间休息或 `only_in_release_window=true` → 不安排普通刷新；
   - 否则 `now_lb >= next_regular_due_mono` → 返回 `regular_refresh`（发起后设 `next_regular_due_mono = None`，成功后再按上述锚点计算）。
- **启动先读**：进入 `WATCH` 时立即 `inspect_calendar("inspect", rule)` 一次（不刷新；该样本必须经 §11.1 `RouteTracker` 固化 route）；按结果筛选/处理；若成功读到日历/空，视为 `last_refresh_mono=now_mono`，`next_regular_due_mono = now_mono + poll_interval + jitter()`。
- **刷新动作执行**：
  - `warmup_refresh`：导航前已 fsync `warmup_attempted=true`；成功终态（`NavResult.kind` 为 calendar/empty 且新文档已提交）→ fsync `warmup_result="ok"`，进入等待 `r.at`；失败/超时/分类 `network_error/blocked/site_error` → fsync `warmup_result="failed"` 并**单次即暂停**（§14），不重试。
  - `release_refresh`（T 刷新）执行契约（V7）：
    - 导航前已 fsync `release_attempted=true`；`page.get(CALENDAR_URL, expect="calendar", rule, deadline=20)`（固定 target；失败不用 `select_post` 补救；单飞）；
    - **可用放号数据**：新文档可读 `calendar/empty` 且 `post==target`（单领馆跳过）、跨全部日期/时段至少 1 个可选择“日期+时段”（忽略筛选）→ fsync `release_ok=true`（**唯一置位路径**；`release_no_data` 保持 false），清空筛选临时状态并经 `RouteTracker.observe()`；若结果返回时 `now_lb < r.end` → 立即进入 `fast_read`（本地读页）；若返回时已 `now_lb >= r.end` → 不进入快速读页，按普通节奏继续（`window_ok=true`，不记 missed）；
    - **无可用放号数据（允许补刷）**：可读 `calendar/empty` 但整页零可选日期/时段，或可重试加载失败（超时/`PageNetworkError`/`network_error`/`site_error`/unrecognized/空白/加载中/未观察到新文档）→ fsync `release_no_data=true`（不置 failed）；若此刻 `(r.end - now_lb) < RELEASE_RETRY_MIN_REMAINING_SECONDS` → 不导航并 fsync `mark_window_failed("release_refresh")`（`release_failed=true`）→ `PAUSED(EXIT_ONLY, reason="release_refresh_failed")`；否则下一 tick 由 `due_action` 触发 `release_retry`；
    - **不补刷/不可重试**：Access Denied/401/403/429/限流/明确被拦截 → fsync `mark_window_failed("release_refresh")`（`release_failed=true`）→ `PAUSED(EXIT_ONLY, reason="release_refresh_failed")`，本窗口不再发起任何窗口导航；成员/团体/路线等结构不符 → fsync `release_failed=true` 并以既有对应原因暂停（如 `wrong_group`/`route_mismatch`）；`post != target` → fsync `release_failed=true` 并 `PAUSED(EXIT_ONLY, reason="post_mismatch")`；
    - **挑战/验证码/OTP** → 不写 ok/no_data/failed，转 `MANUAL_WAIT`（`release_attempted=true` 已持久化）；人工完成后按 §10.7（`release_attempted` + `in_process_manual` 占用唯一额外额度执行 1 次 `late_recovered`；重启则为 `window_action_outcome_uncertain` 0 导航）；
    - **已有提交意图/提交结果不明** → 不导航、不补刷，只读核对（§12.5）。
  - `release_retry`（自动条件补刷，V7 新增）执行契约：
    - 触发前置全部满足：`now_lb ∈ [r.at, r.end)`；`release_attempted=true` 且 `release_no_data=true`；无成功/失败标志（`window_ok=false`、`release_failed=false`、`release_retry_failed=false`、`late_recovered_failed=false`）；`extra_used=false`；`r.end - now_lb >= RELEASE_RETRY_MIN_REMAINING_SECONDS (5.0)`；`PageGuard.require_safe()` 通过（Relay 存活/出口新鲜/无 breaker/无睡眠）；无 `pending_intent` 或提交结果待核对；无人工等待；`window_nav_inflight=false`（单飞）；target 已固定；
    - 若剩余窗口 `< 5s`：不导航，fsync `mark_window_failed("release_refresh")`（`release_failed=true`）→ `PAUSED(EXIT_ONLY, reason="release_refresh_failed")`；不置 `release_retry_used`；
    - 发起前先 fsync `release_retry_used=true`（写失败 → `PAUSED(EXIT_ONLY, reason="release_state_io_error")`，不导航）；置 `window_nav_inflight=true`，写 `events.jsonl` 起始记录；
    - 唯一 1 次导航：`page.get(CALENDAR_URL, expect="calendar", rule, deadline=min(RELEASE_RETRY_MAX_DEADLINE_SECONDS, max(1.0, (r.end - now_lb) - 1.0)))`（固定 target；不得 `open_calendar`/`select_post`/切换领馆；必须观察到新文档；必须在窗口内结束）；
    - 结果（`window_nav_inflight=false`）：
      - 新文档可读 `calendar/empty`、`post==target`（单领馆跳过）、跨全部日期/时段 ≥1 个可选“日期+时段”（忽略筛选）且 `now_lb < r.end` → fsync `release_retry_ok=true`，清空筛选临时状态，`RouteTracker.observe()`，进入 `fast_read`；
      - 新文档可读但 `post != target` → fsync `mark_window_failed("release_retry")`（`release_retry_failed=true`）→ `PAUSED(EXIT_ONLY, reason="post_mismatch")`；
      - 可读零可选日期/时段；超时/`PageNetworkError`/`network_error`/`site_error`/unrecognized/空白/加载中/未观察新文档；Access Denied/401/403/429/限流/明确被拦截；结果返回时已 `now_lb >= r.end`；成员/团体/路线等结构不符 → fsync `mark_window_failed("release_retry")`（`release_retry_failed=true`）→ 结构不符按既有对应原因暂停，其余 `PAUSED(EXIT_ONLY, reason="release_retry_failed")`；窗口内不再导航；
      - 挑战/验证码/OTP → 不写 ok/failed，`release_retry_used` 保持 true，转 `MANUAL_WAIT`；人工完成后按 §10.7 只读检查当前页（0 额外导航）。
  - 成功终态（`window_ok` 置位）后清空 `skipped_days/observed_months/opened_days/date_only_seen`（§11.2），再进入读页；所有 `inspect_calendar` 结果都经 `RouteTracker.observe()` 记录/校验 route（§11.1）。
- **放号刷新精度**：主循环等待用 `wait(next_due_mono - monotonic())`；当 `r.at_mono - monotonic() <= 2s` 时 tick 上限降为 0.1s；放号刷新在 `now_lb >= r.at` 后 ≤0.2s 内发起（锚点误差居中时约晚 `uncertainty`，最坏晚 `2×uncertainty ≤3.0s`，绝不提前）。
- **快速读页期**：`[r.at, r.end)` 内只调用 `inspect_calendar("inspect", rule)`，间隔 `random.uniform(0.2,0.5)` 秒（落在 0.2~1s 内；`jitter=false` 0.2s）；不做 `page.get`/`open_calendar`/切换 post；唯一允许的站点请求是选日期/选时段/提交点击本身，以及共享额外额度内的 1 次 `release_retry` 或 `late_recovered`（§10.7）。窗口结束判定用 `now_lb >= r.end`（最多可多读 `2×uncertainty ≤3.0s`，不提前截断）。
- **窗口导航预算（V7 共享额度，硬不变量）**：对任一活跃窗口键 `post|release_at`，窗口内（`[r.at, r.end)`）由守候/恢复路径发起的**日历加载与领馆切换类页面导航**（`page.get` 到日历、`select_post`、`open_calendar`、`release_refresh`、`release_retry`、`late_recovered`）合计**至多 2 次**：T 刷新 `release_refresh` 至多 1 次（发起前 fsync `release_attempted=true`） + 唯一额外 1 次（发起前 fsync `release_retry_used=true` 的 `release_retry` 或 `late_recovered_used=true` 的 `late_recovered`，二选一、互斥）；`WATCH`/`READY_CHECK`/`RECOVERY`/`fast_read`/登录路径对窗口内页面一律 0 次此类导航。调用任何窗口导航前必须由 `PageGuard`/调度器断言：处于活跃窗口仅允许上述显式入口、`extra_used` 互斥、未超过 2 次；否则拒绝执行并 `PAUSED(EXIT_ONLY, reason="window_nav_budget_violation")`。登录流程必需的 SignIn→home 导航（§9.3）不属于日历刷新导航，但活跃窗口内不得借登录流程补 `open_calendar`/`select_post`/`release_retry`/`late_recovered`。
- **`fast_read` 前置保护（TD3-03）**：任何路径进入 `fast_read` 前必须先只读 `inspect_calendar("inspect", rule)`，要求当前页为可读 `calendar/empty` 且（单领馆或 `sample.post == target`）；若页面为 home/非日历/不可读，不得为进入 `fast_read` 补 `open_calendar`，直接 `PAUSED(EXIT_ONLY, reason="window_action_outcome_uncertain")`；若领馆不符 → `PAUSED(EXIT_ONLY, reason="post_mismatch")`。
- 每次刷新/切换/missed 写 `events.jsonl`：`{action:"regular_refresh|warmup_refresh|release_refresh|release_retry|late_recovered|select_post|release_missed", at, post, release_at, result, persisted_state}`。

### 10.4 就位检查（`READY_CHECK`）

- 触发：进入 `WATCH` 时一次；每个临近放号 `r.at - ready_lead` 首次到达（`now_lb`）时一次（每个 `release.at` 一次）；夜间结束（07:00 后首个 tick）一次。
- 动作（本地检查，**不发起 `page.get` 刷新**）：
  0. **活跃窗口保护（TD3-03，V7 共享额度）**：执行前先判定 `now_lb ∈ [r.at, r.end)`（存在活跃窗口 `r_target`）。若在活跃窗口内，READY_CHECK 只允许纯本地只读检查，**禁止 `select_post`、`open_calendar`、任何窗口导航**：
     - 只读 `inspect_calendar("inspect", rule)` 得到可读日历/empty 且双领馆 `post != target` → 直接 `PAUSED(EXIT_ONLY, reason="post_mismatch")`；
     - 页面为 home/非日历/不可读/登录页（非 challenge）→ 不执行 `open_calendar` 也不切换领馆，记录 `ready_checked=true`（本地检查已做）后结束 READY_CHECK，控制权交 §10.7 活跃窗口分支 / §10.3 `due_action`：窗口内只允许显式导航（fresh start 未 attempted → `release_refresh`；`release_no_data` 且额外未用 → `release_retry`；恢复事件且额外未用 → `late_recovered`；合计 ≤2 次，详见 §10.3/§10.7）：已 `window_ok` → 先按 §10.3 `fast_read` 前置保护只读确认页面可读且 `post==target`，否则 0 导航暂停；已 failed / attempted 无结果 / 额外 used 未 ok → 按 §10.7 分支 0 导航暂停；
     - 页面为 challenge/captcha/OTP → 仍按步骤 4 转 `MANUAL_WAIT`（无导航；人工完成后再按 §10.7 窗口分支，绝不在此补导航）。
  1. `inspect_calendar("inspect", rule)` / `gates` 当前页；
  2. 检查 `egress_fresh`、`relay.alive()`、登录态；
  3. **仅窗口外（`now_lb ∉ [r.at, r.end)`）**：双领馆且 `target` 不同 → 按 §10.2 执行/安排 `select_post`（这是就位切换，不是刷新；若合并到预热则不在此重复切换）；
  4. 页面为 challenge/captcha/OTP → 转 `MANUAL_WAIT`，消息与 `status.detail` 包含 `距放号（<post> HH:MM）还有 X 分 Y 秒`（用 `now_lb` 计算；若已过/无则写"距下次放号还有…"）；
  5. 页面为登录页/掉线 → **仅窗口外**按 §9.3 登录或掉线重试；活跃窗口内不执行登录导航（保持 0 导航），记录 `ready_not_ready` 并结束就位检查，交 §10.7 活跃窗口分支/§10.3 显式窗口导航（`release_refresh`/`release_retry`/`late_recovered`，共享 ≤2 次）处理，仍不可用则按分支暂停（`window_action_outcome_uncertain`/`post_mismatch`/对应 failed 原因）；
  6. **仅窗口外（`now_lb ∉ [r.at, r.end)`）**：页面为 home/非日历 → `open_calendar` 导航回日历（`page.get(CALENDAR_URL, expect="calendar", rule)`，属恢复导航，仅当前不在日历页时一次）；
  7. 页面为 calendar/empty/confirmation/choose_post 等 → 就绪；就位检查不刷新页面，因此 `skipped_days` 等筛选临时状态保留（仅成功刷新后清空）；fsync `release_state.windows[key].ready_checked=true`（发起/完成后标记避免重复）。
- 验收 #11：T-15 页面为 challenge/登录页 → 立即进入 `MANUAL_WAIT`/登录，不等到 T-5；提醒 `strong`。

### 10.5 夜间休息

- 判定：`in_night(now)` 支持跨午夜（默认 `[23:00, 07:00)`）：进入用 `now_ub >= start`（最坏提前 `2×uncertainty ≤3.0s` 静音），退出用 `now_lb >= end`（最坏晚 `2×uncertainty ≤3.0s`，不提前结束）；`enabled=false` 恒 False。
- 行为：不执行普通刷新/不放声；主循环 tick ≤1s；Relay + EgressMonitor 60s 采样照常运行；就位检查若落在夜间（如放号 07:05，T-15=06:50）仍做本地检查，若需人工仅窗口置前 + 日志/状态，声音延后。
- 夜间静默规则（修 TD1-20）：
  - **进程内事件**（`MANUAL_WAIT`、`PAUSED`、`missed_release_at`、出口熔断等保持进程存活的事件）：`AlertWorker` 不调用 osascript，只写 `run.log`/`events.jsonl`/`status`，加入 `deferred_alerts`；07:00 首个 tick 汇总发送一条 `strong` 摘要（列出待处理项），之后照常。
  - **致命退出事件**（自检失败、首屏 blocked/network_error、预算/硬上限停机）：进程需退出，无法延迟到 07:00；夜间仅写日志/状态/终端可见（不出声/不发通知），退出码 1。
  - **夜间出口熔断/睡眠检测**：立即 `relay.stop()`，进入 `PAUSED(EXIT_ONLY, reason=egress_*|system_sleep)`；**进程保持存活**（无任何页面/网络操作）到 07:00，记录 `deferred_alerts` 并在 07:00 发送 `critical` 告警摘要，随后等待人工回车退出（不会自动联网或继续操作）。
- 07:00 后首个 tick：结束夜间状态、执行一次就位检查、发送夜间汇总；若存在已恢复但夜间静默的 manual/暂停，按状态机继续并触发正常提醒。
- 夜间配置校验（修 TD2-16）：夜间区间半开 `N = [23:00,24:00) ∪ [00:00,07:00)`；候选闭区间仅取预热开始到放号时刻 `C = [r.at - warmup_minutes, r.at]`（含两端）；`C ∩ N ≠ ∅` 即拒绝该候选放号（窗口 `[r.at, r.end]` 可顺延出夜间，不参与拒绝判定）。例：`07:05` 放号/warmup=5m → `[07:00,07:05]` 与 `[23:00,07:00)` 不相交，通过；`07:00` 放号/warmup=5m → `[06:55,07:00]` 命中 `06:55`，拒绝；`23:00` 或 `22:30` 放号均拒绝（§5.4 #10）。

### 10.6 会话预算与 lifetime 硬上限（`budget.py`，修 TD1-23）

- 起点：`session_start_mono` = **实际结束 `SCHEDULED_WAIT`（若有）后**Relay 启动并首次成功出口采样时刻（计划等待期间不计入预算，§6.1 第 3b 步）；`budget_expires_mono = session_start_mono + max_session_minutes*60`；`hard_cap_mono = session_start_mono + (lifetime_minutes - 5)*60`；展示用 `budget_expires_at = clock.now + remaining`。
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
              # 仅允许该窗口相关动作（预热/放号/条件补刷/快速读页/就位/核对），不安排新普通轮询
          else: stop_now("session_budget", "strong")
      else:
          stop_now("session_budget", "strong")
  elif allowed_extended and now_mono >= extend_until:
      stop_now("session_budget", "strong")
  ```
  - 窗口集合遍历**所有已配置领馆**（含 override），不是只按 target；多窗口重叠取最小 `r.end`。
- **`stop_now` 语义**：停止一切页面操作 → 尽力写证据落盘（含 `state.json` 副本，保留 `pending_intent` 不清除）→ `state.phase="paused"`（**非 done**），`status` 记录 `STOPPED/budget` → 提醒（夜间仅日志/状态）→ 按 `window_on_exit` 关/留 Chrome → `relay.stop()` → 终止 caffeinate → 退出码 1。下次启动因有 `pending_intent` 先做只读核对（§12.5）；若扩展期内正处于 `VERIFYING`，同样保留意图与证据。

### 10.7 人工验证/暂停跨放号（恢复判定，修 TD1-10/TD2-02/TD2-04/TD2-09/TD2-18；V7 补刷/共享额外额度）

**恢复来源**（与 §6.1 步骤 12、§10.3 一致）：

- `resume_event=True` 仅当：a) 进程内离开 `MANUAL_WAIT`（`resume_source="in_process_manual"`，人工验证/OTP 完成后由用户确认继续）或离开 `PAUSED`（`resume_source="in_process_paused"`）；b) 本次启动读取第 3a 步保存的 `prev_status`（对应上次 `runs/<prev_run_id>/status.json`）判定上次处于暂停/人工等待（`phase=="paused"` 或 `state ∈ {PAUSED, MANUAL_WAIT}` 或 `manual_since != null`；`resume_source="restart_from_pause"`，`pause_started_wall` 取上次 `status.updated_at`，缺失/不可读则取 `resume_at_wall`）。
- 无暂停历史（首次启动、正常退出后重启、计划等待后首次启动、上次崩溃但未处于暂停）→ `resume_event=False`（`resume_source="fresh_start"`），不进入 `late_recovered`，窗口内按普通 fresh start 走 `release_refresh`/`release_retry`/已有成功态 `fast_read`/失败暂停/未决 `window_action_outcome_uncertain`；窗口外按普通节奏。
- **持久化窗口状态优先于内存/上次 status 推导**：所有判定读取 §4.3 `release_state.json` 对应窗口记录（缺失按全 false 创建，首次写入时落盘）。
- 暂停/人工等待期间轮询节奏冻结（§10.3），但 `r.at`、预算、硬上限、夜间按绝对时间继续。
- **计划等待晚到检查**：`SCHEDULED_WAIT` 的目标 `planned_release` 记入进程内存；到达 WATCH（含登录后）及每 tick 检查：若 `now_lb >= r.end` 且该窗口 `window_ok=false` 且 `missed_reported=false` → 按下方 missed 记账（fsync `missed_reported=true`、事件、`missed_release_at`/`missed_releases`、`strong` 提醒）并清除该待检查目标；0 导航、不事后补刷。若到达 WATCH 时仍在 `[r.at, r.end)` → 按 fresh start 规则（`release_refresh` 1 次 + 条件补刷 1 次）；若 `now_lb < r.at` → 正常等到 T。

**恢复判定算法 `recover_window_state(resume_source, pause_started_wall, resume_at_wall, now_lb)`**：

1. **先把“暂停期间错过的全部窗口”记账（TD2-18）**：仅当 `resume_event=True` 时，取所有已配置领馆的 release `r`，满足 `r.end <= now_lb` 且 `r.end >= pause_started_wall` 且 `r.at <= resume_at_wall`（与暂停区间相交且窗口已结束）。逐一检查持久化记录：
   - 若 `window_ok`（`release_ok or release_retry_ok or late_recovered_ok`）→ 已拿到可用数据，不记 missed；
   - 否则若 `missed_reported == False` → **先 fsync `missed_reported=true`**，写 `events.jsonl` 事件 `{action:"release_missed", post, release_at, result:"missed"}`，加入本次 `newly_missed` 列表；**绝不补刷**；
   - 记录完所有后：`status.missed_release_at = max(r.at for newly_missed ∪ 既有未清除)`，`status.missed_releases` 追加 `{post, release_at, missed_at}` 摘要；对全部 `newly_missed` 合并发送**一条** `strong` 提醒（列明每个领馆/时刻与“不补刷，按普通节奏继续”；夜间按 §10.5 静默延迟）；把普通节奏按最后结束窗口 `max(r.end)` 重锚为 `max(r.end) + poll_interval + jitter()`。若仅错过窗口（无活跃窗口），到此结束，0 次刷新。
2. **当前活跃窗口**：取目标放号 `r_target`（§10.2 `target` 对应）满足 `r.at <= now_lb < r.end`（用 `now_lb`，不提前/不延后判定）。若不存在 → 窗口外恢复，0 次窗口刷新；按 §10.3 冻结节奏恢复流程。存在时先执行**双领馆只读领馆校验**（§10.2）：只读 `inspect_calendar("inspect", rule)`，记录：
   - `page_kind`：`calendar_readable`（可读 `calendar/empty`）、`challenge`、`home_or_unreadable`、`loading_or_blocked`；
   - `post_match`：可读时 `post == target`（单领馆恒 true）；
   - `usable_slots`：可读时跨全部日期/时段是否至少 1 个可选“日期+时段”（忽略筛选；与“可用放号数据”同口径）。
   - 分支：
     - 可读且 `post_match=false` → **直接 `PAUSED(EXIT_ONLY, reason="post_mismatch")`**，不切换、不刷新、不读错领馆；
     - `challenge/captcha/OTP` → 转 `MANUAL_WAIT`（不消耗窗口导航、不写 ok/failed；已置的 used 保持 true）；人工完成后再按本节分支判定；
     - 其他继续下方分支（恢复判定阶段此处绝不执行 `open_calendar`/`select_post`/`page.get`）。
3. 若 `resume_source == "fresh_start"`：不做 late 判定，交 §10.3 `due_action`：未 attempted → 1 次 `release_refresh`；`release_no_data=true` 且额外未用 → 1 次 `release_retry`（剩余窗口 <5s 则 `release_failed=true` 暂停 `release_refresh_failed`）；`window_ok` → 0 导航 `fast_read`；任一 failed → 0 导航暂停；额外 used 无结果 / attempted 无结果 → `window_action_outcome_uncertain`（0 导航）。
4. 否则（`resume_event=True`，对照持久化状态；缺失字段一律 false；任何导航入口先断言 `now_lb < r.end`、`not extra_used`）：
   ```
   win = release_state.get(r_target)
   # A. 已失败：0 导航，保持暂停
   if win.release_failed:
       PAUSED(EXIT_ONLY, reason="release_refresh_failed", level="strong")
   elif win.release_retry_failed:
       PAUSED(EXIT_ONLY, reason="release_retry_failed", level="strong")
   elif win.late_recovered_failed:
       PAUSED(EXIT_ONLY, reason="late_recovered_failed", level="strong")
   # B. 额外额度已用但结果未落盘（挑战转人工 / 崩溃 / 强杀）
   elif extra_used and not (win.release_retry_ok or win.late_recovered_ok):
       if resume_source == "in_process_manual" and page_kind == "calendar_readable" and post_match and usable_slots:
           # 只读检查拿到可用数据：0 额外导航，补记对应 ok 后进入 fast_read
           fsync(release_retry_ok=true if win.release_retry_used else late_recovered_ok=true)
           fast_read()
       elif resume_source == "in_process_manual" and page_kind == "calendar_readable" and not post_match:
           mark_window_failed("release_retry" if win.release_retry_used else "late_recovered")
           PAUSED(EXIT_ONLY, reason="post_mismatch", level="strong")
       elif resume_source == "in_process_manual" and page_kind == "calendar_readable" and not usable_slots:
           mark_window_failed("release_retry" if win.release_retry_used else "late_recovered")
           PAUSED(EXIT_ONLY, reason="release_retry_failed" if win.release_retry_used else "late_recovered_failed", level="strong")
       else:
           PAUSED(EXIT_ONLY, reason="window_action_outcome_uncertain", level="strong")  # 含重启/崩溃/不可读，0 导航
   # C. 已有成功
   elif window_ok:
       if win.release_ok and resume_source == "in_process_manual" and not win.extra_used:
           # release_ok=true 后快速读页被人工验证打断：1 次 late_recovered（共享额外额度）
           run_late_recovered_once()
       else:
           fast_read()   # 0 导航：release_retry_ok/late_recovered_ok、重启/其他恢复；先过 fast_read 前置保护
   # D. 无成功、额外额度未用
   elif win.release_attempted and win.release_no_data:
       # T 刷新无可用数据：窗口内恢复仍按补刷规则（1 次；额度未用）
       if (r_target.end - now_lb) < RELEASE_RETRY_MIN_REMAINING_SECONDS:
           mark_window_failed("release_refresh")   # release_failed=true
           PAUSED(EXIT_ONLY, reason="release_refresh_failed", level="strong")  # 0 导航
       else:
           run_release_retry_once()
   elif win.release_attempted:
       # 无 no_data/成功/失败/额外额度：T 刷新遇挑战或崩溃结果未落盘
       if resume_source == "in_process_manual":
           run_late_recovered_once()   # 人工完成后占用唯一额外额度 1 次
       else:
           PAUSED(EXIT_ONLY, reason="window_action_outcome_uncertain", level="strong")  # 0 导航
   else:
       # 未 attempted、未 used：人工验证/暂停跨入窗口 → 占用唯一额外额度 1 次
       run_late_recovered_once()
   ```
5. **`run_release_retry_once()` 契约（自动条件补刷）**：
   - 前置：`now_lb < r.end`、`r.end - now_lb >= 5.0`、`release_attempted=true`、`release_no_data=true`、`not window_ok`、`not any failed`、`not extra_used`、`PageGuard.require_safe()`、无 `pending_intent`/未决提交核对、无人工等待、`window_nav_inflight=false`；剩余窗口 <5s → 不导航，`mark_window_failed("release_refresh")` 并暂停 `release_refresh_failed`；
   - 发起前先 fsync `release_retry_used=true`（写失败 → `PAUSED(EXIT_ONLY, reason="release_state_io_error")`，不导航）；写事件起始记录；唯一 1 次 `page.get(CALENDAR_URL, expect="calendar", rule, deadline=min(20.0, max(1.0, (r.end - now_lb) - 1.0)))`（固定 target；不得 `open_calendar`/`select_post`/切换领馆；必须观察到新文档且必须在窗口内结束）；
   - 结果：
     - 新文档可读、`post==target`、`usable_slots=true` 且 `now_lb < r.end` → fsync `release_retry_ok=true`，清空筛选临时状态、`RouteTracker.observe()`，进入 `fast_read`；
     - 可读但 `post != target` → fsync `mark_window_failed("release_retry")`（`release_retry_failed=true`）→ `PAUSED(EXIT_ONLY, reason="post_mismatch")`；
     - 可读零可用数据；超时/`PageNetworkError`/`network_error`/`site_error`/unrecognized/空白/加载中/未观察新文档；Access Denied/401/403/429/限流/明确被拦截；结果返回时已 `now_lb >= r.end`；成员/团体/路线等结构不符 → fsync `mark_window_failed("release_retry")`（`release_retry_failed=true`）→ 结构不符按既有对应原因暂停，其余 `PAUSED(EXIT_ONLY, reason="release_retry_failed")`；本窗口不再导航；
     - 挑战/验证码/OTP → 不写 ok/failed，`release_retry_used` 保持 true，转 `MANUAL_WAIT`；人工完成后只读检查（分支 B）：
       - 可读、post 正确、有可用数据 → fsync `release_retry_ok=true` → `fast_read`（0 额外导航）；
       - 可读零数据 → fsync `release_retry_failed=true` → 暂停 `release_retry_failed`；
       - post 不符 → fsync `release_retry_failed=true` → 暂停 `post_mismatch`；
       - 不可读/非日历 → 暂停 `window_action_outcome_uncertain`（0 导航）。
6. **`run_late_recovered_once()` 契约（人工恢复/暂停跨入窗口的唯一额外导航）**：
   - 前置：活跃窗口内、`extra_used=false`（未用过 `release_retry_used` 或 `late_recovered_used`）、无 success/failed 冲突（除 `release_ok=true` + 进程内人工恢复场景）、无 `pending_intent`/未决提交核对、`PageGuard.require_safe()`、单飞；`now_lb >= r.end` 时不得调用（0 导航）；
   - 发起前**先 fsync** `late_recovered_used=true`（写失败 → `release_state_io_error` 暂停，不导航）；写事件 `late_recovered` 起始记录；`late_recovered=true`（status/state 标记，仅此一次）；
   - 唯一 1 次导航固定为 `page.get(CALENDAR_URL, expect="calendar", rule, deadline=min(20.0, max(1.0, (r.end - now_lb) - 1.0)))`（固定 target；不得用 `select_post`/`open_calendar` 代替；必须观察到新文档且必须在窗口内结束）；
   - 结果：
     - 新文档可读 `calendar/empty`、`sample.post == target`（单领馆跳过）、`usable_slots=true` 且 `now_lb < r.end` → fsync `late_recovered_ok=true`（`release_ok` 保持原值），清空筛选临时状态、`RouteTracker.observe()`，进入 `fast_read`；若结果返回时已 `now_lb >= r.end` → 按失败处理（见下）；
     - 可读零可用数据/超时/`PageNetworkError`/`network_error`/`site_error`/unrecognized/空白/加载中/未观察新文档/Access Denied/401/403/429/限流/明确被拦截/结果已出窗口 → 调用 `mark_window_failed("late_recovered")`（`late_recovered_failed=true`；**不改任何成功标志**）→ `PAUSED(EXIT_ONLY, reason="late_recovered_failed", level="strong")`；
     - `sample.post != target` → `mark_window_failed("late_recovered")` → `PAUSED(EXIT_ONLY, reason="post_mismatch", level="strong")`；成员/团体/路线等结构不符 → `mark_window_failed("late_recovered")` + 既有对应结构暂停原因；
     - 挑战/验证码/OTP → 不写 failed，`late_recovered_used` 已为 true，转 `MANUAL_WAIT`；人工完成后再按分支 B 只读检查（可读+post 正确+可用数据 → `late_recovered_ok=true` + `fast_read` 0 额外导航；可读零数据 → `late_recovered_failed` 暂停；post 不符 → `late_recovered_failed` + `post_mismatch`；不可读 → `window_action_outcome_uncertain`），绝不二次刷新。
7. **不变量与校准**：
   - 每个窗口键：`release_refresh` 至多 1 次（`release_attempted`）；`release_retry` 至多 1 次（`release_retry_used`）；`late_recovered` 至多 1 次（`late_recovered_used`）；`release_retry_used` 与 `late_recovered_used` 互斥，共用唯一额外额度；**每窗口日历/领馆切换类页面导航合计 ≤2 次（T 刷新 1 次 + 额外 1 次）**；其他路径 0 次；任何进程重启/崩溃/EXIT_ONLY 都不能重置这些标志；无第三次窗口导航。
   - 成功标志永久：`release_ok`/`release_retry_ok`/`late_recovered_ok` 任一 true 后，任何后续失败/`mark_window_failed` 均不改其为 false；`window_ok = release_ok or release_retry_ok or late_recovered_ok`。
   - 崩溃/强杀恢复矩阵（无额外导航）：
     - `release_attempted=true` 而 ok/no_data/failed 未落盘 → `window_action_outcome_uncertain`（0 导航）；
     - `release_failed=true` → 重启仍暂停 `release_refresh_failed`（0 导航）；
     - `release_no_data=true` 且 `extra_used=false`：重启仍在窗口且剩余 ≥5s → 可执行 1 次 `release_retry`；剩余 <5s → `release_failed=true` 暂停 `release_refresh_failed`（0 导航）；窗口已过 → missed（§10.7 第 1 步/计划等待晚到检查），0 导航；
     - `release_retry_used=true` 而 ok/failed 未落盘 → `window_action_outcome_uncertain`（0 导航）；
     - `release_retry_failed=true` → 重启/人工恢复均暂停 `release_retry_failed`（0 导航）；已用自动补刷则不得再 `late_recovered`；
     - `release_retry_ok=true` → 重启/恢复 `fast_read`（0 导航，先过前置保护；不可读 → `window_action_outcome_uncertain`）；
     - `late_recovered_used=true` 而 ok/failed 未落盘 → 重启 `window_action_outcome_uncertain`（0 导航）；进程内人工完成仍按分支 B 只读确认；
     - `late_recovered_failed=true` → 重启/人工恢复均暂停（0 导航）；`late_recovered_ok=true` → `fast_read`（0 导航）；
     - `release_ok=true` 且同窗口重启（非进程内人工恢复）→ `fast_read`（0 导航）；进程内人工恢复且额外未用 → 1 次 `late_recovered`。
   - `missed_release_at` 记录条件：已结束窗口 `window_ok=false` 且 `missed_reported=false`（恢复事件暂停区间相交，或计划等待晚到）；`missed_reported` 只记一次；跨多个窗口逐条事件+汇总提醒；正常窗口内已 `window_ok=true` 不记 missed。
   - 暂停发生在放号前并跨过整个窗口：分支 1 逐条记 missed，0 次补刷；暂停期间放号刷新尚未发生且恢复在窗口内：分支 D 最后 else 恰好 1 次 `late_recovered`；T 刷新零数据/可重试失败且额外未用：窗口内恢复执行 1 次 `release_retry`（剩余 <5s 则 `release_failed=true` 暂停）；T 刷新成功、快速读页被验证打断 → 进程内人工恢复 1 次 `late_recovered`，重启 0 导航 `fast_read`；任意 `used` 无结果重启 → `window_action_outcome_uncertain` 0 导航。

### 10.8 状态心跳与只读状态台（V7，详见 §3.3/§4.2）

- **worker 侧**：完成 done 检查与单实例 flock 后、进入可能的 `SCHEDULED_WAIT` 前启动 `StatusPublisher`（§6.1 第 3a 步），独立 daemon 线程每 `STATUS_HEARTBEAT_SECONDS=1.0` 秒以 `fsync=False` 原子写更新本实例最新 `runs/<ts>/status.json` 的 `updated_at`、倒计时/步骤/资源/预算/额度动态字段；任何退出路径调用 `finalize(exit_code, exit_reason, failed_stage, state, last_error)` 写最终状态并由 `finally` 兜底；被 SIGKILL 时由状态台按 PID/心跳判定失联。`SCHEDULED_WAIT` 期间心跳照常、`relay_alive=false`、`chrome_running=false`、`budget_* = null`、`run_elapsed_seconds=0`。
- **状态台侧**：独立只读进程 `status_board.py`，按 §3.3 读取总配置启用列表、各实例最新 `status.json`、只读 `active.json`、PID+`process_create_time`、心跳年龄；推导展示（计划等待启动/启动自检/首屏/登录/正常守候/放号找号/需要人工/已暂停/已成功/启动失败/异常退出/安全退出/失联）与倒计时/预算；心跳 > `STATUS_STALE_SECONDS=5.0` 或 PID 死亡/创建时间不符判失联；文件缺失/损坏降级。
- **边界**：状态台不获取任何写锁、不写业务/状态文件、不访问网络、不触发告警、不读取 config/secrets 业务值；不展示 `members` 明文（仅 `member_count`）、密码、答案、OTP、代理凭据；HTTP 仅 `127.0.0.1`，仅 GET/HEAD `/` 与 GET `/api/status`，其他方法 405，无任何 ack/recheck/start/exit 控制接口/按钮，不提供远程/手机/局域网访问。
- **与管理关系**：终端命令（ack/recheck/start/exit）与确认/重试仍只通过启动器 stdin → worker 管道；状态台只是只读感知面，不改变启动器/worker 状态机。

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
    route: str                # 由 RouteTracker 派生："auto" | "interview" | "waiver"（auto 永不视为已核实）
    route_verified: bool      # 仅 RouteTracker 置真；true 时 route ∈ {interview, waiver}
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
- **路径状态模型（修 TD2-08）**：`state.route_state`（§4.1）是唯一事实来源；`Rule.route/route_verified` 每次构造/刷新时由它派生，禁止其他代码直接改写。

```python
@dataclass(frozen=True)
class RouteState:
    route: str = "auto"                  # "auto"|"interview"|"waiver"
    verified: bool = False
    observed_title_route: str = ""       # ""|"interview"|"waiver"（首次日历标题观察）
    source: str | None = None            # None|"calendar_first"|"p4_calibration"
    recorded_at: str | None = None

class RouteTracker:
    """所有 inspect_calendar 结果（含 calendar/empty/confirmation，任何状态机路径）的必经 choke point。"""
    def observe(self, sample, *, context: str) -> str:
        """返回 "" 表示无异常；返回 "route_mismatch" 时调用方必须暂停（EXIT_ONLY），不得继续选择/提交/判成功。"""
```

  `RouteTracker.observe(sample)` 规则（写 `state.route_state` 必须原子写+fsync 成功后才更新内存 `rule`；同时写 `events.jsonl`）：
  1. 仅当 `sample.kind ∈ {"calendar","empty"}` 且 `sample.route ∈ {"interview","waiver"}`（明示路线样本）时参与固化：若尚未 `verified` → 置 `route=sample.route, verified=True, observed_title_route=sample.route, source="calendar_first", recorded_at=now`，写事件 `route_recorded`；若已 `verified` 且 `sample.route != route` → 返回 `"route_mismatch"`（暂停）。若 `verified` 且相同 → 通过。
  2. `sample.kind ∈ {"calendar","empty"}` 且 `sample.route == ""`（generic 标题，修 TD3-02）：
     - **校准优先（不依赖 `recorded_at`）**：若 `verified=False` 且 `observed_title_route == ""`（尚未从显式样本固化过 route）且 P-4 `observations.portal_templates.route_calibration.generic_calendar_route ∈ {"interview","waiver"}` 合法 → 置 `route=该值, verified=True, observed_title_route="", source="p4_calibration"`，原子写+fsync 后写事件 `route_calibrated`。`recorded_at` 仅作首次审计时间（见下），**不是校准前置条件**；因此首次带 P-4 的 generic 样本可立即校准，先未校准落盘后补做 P-4 重启、再次观察到 generic 样本时也可升级为 `verified=True`。
     - **审计时间仅首次写入**：`recorded_at` 为 `None` 时写 `now`，已有值不刷新；`observed_title_route` 仅在首次 generic/未核实时写 `""`，绝不覆盖已有显式 route。
     - **无合法 P-4 校准**：保持 `route="auto", verified=False, source=None`（`auto` 永不算已核实），写事件 `route_unverified`；不删除/不清空 `recorded_at`，后续补做 P-4 后重启按下一条升级。
     - **已 `verified=True` 时**：generic 样本通过，`rule.route/route_verified` 按已核实值供确认页回填，并做一致性校验：
       - `source == "p4_calibration"` 且当前 P-4 `generic_calendar_route` 合法值与 `route_state.route` 不同 → 返回 `"route_mismatch"`（暂停），不静默覆盖；
       - `source == "calendar_first"` 时 P-4 generic 校准**不得覆盖**已固化的显式 route（保持 `source="calendar_first"` 与原 route）；若 P-4 值与显式 `route_state.route` 冲突 → 返回 `"route_mismatch"`（暂停），不静默覆盖；P-4 缺失/为空/非法不降级、不覆盖。
  3. `sample.kind == "confirmation"`：若 `verified=False` 或 `route_state.route not in {"interview","waiver"}` → 不写状态，确认核对按 §12.2 判 `unverified_confirmation`；若 `verified=True` 且 `sample.route ∈ {"interview","waiver"}` 且 `sample.route != route_state.route` → 返回 `"route_mismatch"`；`sample.route == ""`（generic 确认页）由 §12.2 结合 `rule.route_verified` 回填核对。
  4. `sample.kind` 为其他（`choose_post`/`calendar` 无路线/确认页之外）→ 不改状态、不返回异常；脚本自带的 `route_mismatch`/`route_unverified` 仍按原 kind 处理。
  5. 任何 `inspect_calendar` 调用点（启动先读、READY_CHECK、WATCH、fast_read、RECOVERY、VERIFYING、open_confirmation 后）都必须先经过 `observe`；未经过 `observe` 的样本不得进入筛选/选择/提交/成功判定。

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

> **每实例作用域（V6）**：命中、选日期/时段、写意图、提交、只读核对、成功收尾与恢复均只针对本 worker 的账号/页面/状态文件；`pending_intent` 与 `state.json` 均含 `instance_id`。成功收尾只让本实例 `done` 并退出 0，启动器与其他实例继续运行。

### 12.1 命中处理时序（`HIT → SUBMITTING → VERIFYING`，修 TD1-19/TD1-25）

1. `screening_step` 返回 `ReadyHit(hit)`：
   - **路径已核实门槛（修 TD2-08）**：先检查 `state.route_state.verified is True` 且 `route_state.route ∈ {"interview","waiver"}`；不满足 → **不写意图、不点击**，`PAUSED(EXIT_ONLY, reason="route_unverified", level="strong")`（提示"首次日历路径未核实，请完成 P-4 路线校准后重试"）。
   - `alerts.raise_event("hit", "strong", f"命中：{hit.post} {hit.date} {hit.time_slot or ''}，正在提交")`；
   - 设置 `rule.highlight = {"date": hit.date, "time_slot": hit.time_slot, "kind":"hit", "text": f"命中：{hit.post} {hit.date} {hit.time_slot or ''}，正在提交"}`，之后每次 `inspect_calendar` 自动贴高亮/提示条（§15.3）。
2. **10 秒总预算（修 RC1-06）**：`finish_deadline = monotonic() + 10.0`，覆盖选日期、选时段两次可能触发服务端局部重绘的等待、选中校验、写意图与提交点击；本阶段每次 `run_js` 的单次超时仍取 `min(5.0, max(0.2, finish_deadline - monotonic()))`；任何等待循环也以 `finish_deadline` 为上限。若在写意图前超时/页面变化 → 清空 `rule.highlight=None`（下次 inspect 清理高亮/横幅），回 `WATCH` 继续筛选（未点击，无意图；仍在快速读页期可再次命中重试，超时仅安全放弃不提交）。写意图后的提交与只读核对仍按 §12.4 的 60 秒上限，不受本预算影响。
3. 选中：
   - 若 `sample.selected_day != hit.date` → `h = page.begin_action("choose_day", rule, {"date": hit.date}, timeout=min(5.0, max(0.2, finish_deadline - monotonic())))`（先标记文档身份再恰执行一次选择，取 `h.result`）；在下一次 `inspect` 循环等待 `selected_day == hit.date`（≤min(2s, 剩余预算)）；`changed`/页面变化/超时 → 回 `WATCH`（未写意图）。
   - 若 `hit.time_slot != ""` 且 `sample.selected_times != [hit.time_slot]` → `h = page.begin_action("choose_time", rule, {"date":hit.date,"time_slot":hit.time_slot}, timeout=min(5.0, max(0.2, finish_deadline - monotonic())))`（取 `h.result`）；等待 `selected_times == [hit.time_slot]` 且 `submit==true`（≤min(2s, 剩余预算)）；失败/变化 → 回 `WATCH`（未写意图）。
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
5. **点击提交**：`submit_call_started_mono = monotonic()`（**核对 60 秒起点**）；`h = page.begin_action("submit", rule, {"date": hit.date, "time_slot": hit.time_slot}, timeout=min(5.0, max(0.2, finish_deadline - monotonic())))`，`result = h.result`（动作前已 `_mark_document` 且提交点击恰执行一次）；`result` 若含 `kind=="route_mismatch"` 等仍先经 `RouteTracker.observe` 统一判定。
   - `result == {"kind":"clicked"}`：脚本确认点击前条件满足并已调用 `buttons[0].click()` → 进入 `VERIFYING`；
   - `result` 是**明确结构化且属于预点击安全集合**（修 TD2-11）：
     `PRE_CLICK_SAFE_KINDS = {"changed","empty","choose_post","wrong_group","post_missing","loading","route_unverified","route_mismatch","access","payment_gate"} | {"site_challenge","site_blocked","site_rate_limited","site_network_error","site_unavailable"}`
     证明脚本在点击前返回（meiqian `calendar.js:172-205` 的 `changed`/`access`/`payment_gate` 均在 `click()` 之前返回）→ 先原子清除意图 `state.clear_pending_intent(intent.id)`、`rule.highlight=None`（不再等 60 秒 VERIFYING），再按下表分派：
     - `changed`/`empty`/`choose_post`/`loading` → 回 `WATCH` 重新筛选/等待（未点击）；
     - `wrong_group`/`post_missing`/`route_mismatch`/`route_unverified` → `PAUSED(EXIT_ONLY)`（对应 §14 原因；不静默回 WATCH）；
     - `payment_gate` → `PAUSED(EXIT_ONLY, reason="payment_gate")`；
     - `access` → 对当前页执行 `gates.classify_current()`：`login/signed_out` → 按 §9.3 登录流程（掉线自动重试 1 次规则，不重放提交）；`challenge`/`captcha`/`otp` → `MANUAL_WAIT`（人工，不自动点击/打码）；`blocked`/`site_blocked`/`site_rate_limited`/`network_error` → 按 §14 单次暂停/熔断；无法归类或异常 → `PAUSED(EXIT_ONLY, reason="page_changed_before_submit")`（不默认回 WATCH）；
     - `site_blocked`/`site_rate_limited`/`site_network_error`/`site_unavailable` → 按 §14 熔断；`site_challenge` → `MANUAL_WAIT`；
   - **其余一切**（`result is None`、超时、异常、或不在白名单的任何结构化返回，包括未知新 kind）→ 视为**可能已点击**：保留意图，进入只读 `VERIFYING`，绝不回 WATCH、绝不重点击。
6. 提交阶段预算/硬上限仍按 wall clock 生效：若恰在预算扩展窗口内允许完成核对到 `min(r.end, hard_cap)`；否则按 §10.6 `stop_now`（保留意图）。

### 12.2 只读核对（`VERIFYING`，上限 60 秒，修 TD1-03/TD1-18）

- 不变量：`pending_intent is not None` 期间**唯一允许的动作**是只读 `inspect_calendar("inspect", rule)` 与一次性打开确认页（`h = page.begin_action("open_confirmation", rule)`，`result.kind=="clicked"` 时 `wait_after_action(h, rule, 20)`；进程内以 `confirmation_clicked` 保证全局恰点击 1 次）以及（改签）适配器只读检查；任何路径不得调用 `submit/choose_day/choose_time`，不得重复点击确认入口。
- 起始：`verify_deadline = submit_call_started_mono + 60.0`。
- 每 tick（1 秒）：
  1. `inspect_calendar("inspect", rule)`：
     - `kind == "confirmation"`：核对成功条件（全部满足）：
       - `date == intent.date`；
       - `time_slot == intent.time_slot`（`date_only` 允许双方空串）；
       - `post == intent.post`（V3 `calendar.js` 确认页返回规范化 `post: rule.post`；若缺 `post` 字段 → 视为 `unverified_confirmation`，不判成功）；
       - `members` 集合等于 `rule.names`（脚本已按 `same(names, rule.names.map(norm))` 校验并返回 `members` 规范化数组）；
       - `reference` 合法（`^[A-Z0-9-]{5,64}$`）；
       - `route`（修 TD2-08，**必须全部满足**）：① `state.route_state.verified is True` 且 `route_state.route ∈ {"interview","waiver"}`；② `sample.route` 必须为 `route_state.route`（V3 脚本在 `rule.route_verified=true` 时对 generic 确认页回填 `rule.route`；若脚本返回空串/缺失/`"auto"` → 不允许回填，按 `unverified_confirmation` 暂停）；③ `sample.route` 为明示 `interview/waiver` 且与记录不符 → `confirmation_mismatch` 暂停；**`"auto"`/`route_verified=false` 永远不能作为成功匹配值**（不再使用 `sample.route || rule.route` 的空回退公式）；
       - 全部满足 → `finalize_success(intent, sample)`；字段不一致 → 暂停 `confirmation_mismatch`（保留意图，EXIT_ONLY，不判成功）。
     - `kind == "unverified_confirmation"` 或确认样本路线缺失/为 `"auto"`/`route_verified=false` → 暂停 `unverified_confirmation`（保留意图，EXIT_ONLY，不判成功，不重试提交）。
     - `kind == "route_mismatch"` / `wrong_group` / `post_missing` → 暂停（保留意图，EXIT_ONLY）。
     - `kind in {"calendar","empty","choose_post"}` → 若本进程尚未点击过确认入口（`confirmation_clicked=False`）：`h = page.begin_action("open_confirmation", rule)`（先 `_mark_document()` 再校验并恰点击 1 次，不 `page.get`）；`h.result.kind == "clicked"` 时 `wait_after_action(h, rule, deadline=20)` 只读等到确认页终态，再按上方确认规则核对；`confirmation_clicked=True` 后每秒只读 `inspect_calendar("inspect", rule)` 等待确认页，**绝不重复点击**；点击后 20 秒非确认终态继续只读到 60 秒 `verify_deadline`，仍不明 → `submission_unclear`；
     - `kind == "access"` → 用 `gates` 分类：登录页/挑战/blocked/network_error → 暂停（核对阶段不自动登录/不处理验证，保留意图，人工接管）；否则若 `confirmation_clicked=False` 按上一条经 `begin_action("open_confirmation", rule)` 尝试一次，已点击过则只读等待到 60 秒；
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
5. 仅本实例停机：`status.state=DONE` → 关本实例 Chrome（`window_on_exit`）→ 本实例 `relay.stop()` → 本实例 caffeinate 退出 → 释放活动登记（`finally`）→ worker 退出码 0。**本实例不再守候；其他实例继续，启动器不因某实例 success 而停止其余实例。**

### 12.4 崩溃/强杀恢复矩阵

| 崩溃时点 | 重启后行为 |
| --- | --- |
| 选日期/选时段后、写意图前 | 状态无意图 → 正常启动，进入守候重新筛选（重新选择，不直接点提交） |
| 写完意图、点击前 | 状态有 `pending_intent` → 进入只读核对：官网无确认/无预约 → 60 秒后暂停 `submission_unclear`（不重复点）；官网确认匹配意图 → 成功收尾 |
| 点击后响应丢失/进程被杀 | 同上：只读核对，匹配意图 → done；不匹配/不明 → 暂停 |
| 已确认成功但状态未写完 | 若意图仍在 → 只读核对确认页带意图匹配 → 成功收尾；若 `done` 已写入 → 直接提示已完成退出 |
| 启动核对时官网已有预约（非改签） | 匹配 `official_booking` 或 `pending_intent` → 成功收尾/done；来源不明 → 暂停，绝不提交/取消（需求 §6.4、§14.5 #24） |

### 12.5 恢复检查（`RECOVERY`，所有暂停恢复/重启都经过，修 TD1-18/TD2-03/TD2-08/TD2-10）

1. 若 `state.phase=="done"` → 提示并退出 0（启动最早期）。
2. **`appointment_status`（V3 `calendar.js` 新动作，修 TD2-03/TD2-10）**：从登录后的首页或 schedule 页执行只读检查，`inspect_calendar("appointment_status", rule)`，返回：
   ```json
   {"kind":"appointment_status", "status":"confirmed|has_confirmation_link|no_appointment|indeterminate",
    "confirmation": {"post":"上海","members":["LI TEST"],"date":"...","time_slot":"...","reference":"...","route":null},
    "link_selector": "...|null", "positive_marker": "...|null", "detail": "..."}
   ```
   **校准模板来源**：仅使用 `probes/P-4.json` 的 `observations.portal_templates`（§5.3）：`no_appointment_positive`、`appointment_markers`、`unknown_containers`、`route_calibration`；缺字段按安全默认（不返回 `no_appointment`）。
   DOM/文案判据：
   - **confirmed**：当前页标题/内容命中确认页标题正则（generic/interview/waiver）；用确认解析逻辑（**不要求 `rule.post`**，改用 `post_aliases` 把页面领馆文本映射为中文五城；无法映射 → `indeterminate`）解析 `members/date/time_slot/reference/post/route`；任一必需字段缺失/不一致/有取消文案 → `indeterminate`；
   - **has_confirmation_link**：满足认证正信号或日历页已渲染上下文；存在可见确认入口（`a/button`，不在顶部提示条/自有高亮节点内，文本匹配统一正则 `确认单|确认预约|确认信|Appointment Confirmation|Print Confirmation|Confirmation Letter`，或 href 含 `/confirmation`，或命中 `portal_templates.appointment_markers`）；存在可见 `unknown_containers`/iframe/未识别容器/`appointment_markers` 命中但无法确定唯一入口 → `indeterminate`；否则 JS 为该唯一可见入口打临时属性 `data-usvisa-v3-status-link="<随机 id>"` 并返回稳定 `link_selector`；Python 用该 selector 调用 V3 `calendar.js` 的 `open_confirmation`（见下）；
   - **no_appointment（正面证据，修 TD2-03）**：必须**同时**满足以下全部，否则 `indeterminate`：
     1. 已校准：`P-4.observations.portal_templates.no_appointment_positive` 为非空列表；缺失 → 永不返回 `no_appointment`，直接返回 `indeterminate(detail="empty_state_uncalibrated")`；
     2. 正面模板命中：列表中至少一项 `{selector, text}` 的元素可见，且其规范化可见文本包含/等于该项 `text`（`text` 为空时仅要求元素可见）；返回 `positive_marker`；
     3. 上下文成立：存在认证正信号（§9.1 第 9 条）**或**日历页上下文（已识别团体与领馆，或 `empty` 日历 + 新预约入口）；
     4. 不存在矛盾证据：可见 `appointment_markers` 任一命中、无任何确认入口/确认标题、无可见 `unknown_containers`/`iframe`、无 busy/spinner（`[aria-busy=true],[role=progressbar]` 不可见或不存在）、页面不是 login/challenge/blocked/network/unrecognized；
     5. 连续 2 次间隔 1 秒的 `appointment_status` 读取结果一致且均满足 1~4；两次之间任一变化 → `indeterminate`；
   - **indeterminate**：未校准/loading/未渲染完成/在登录页/挑战页/blocked/网络错误/超时（观察上限 20 秒）/任意未知模板、未知容器、iframe、busy、矛盾证据或解析不全。
   - `confirmation.members` 返回规范化姓名数组；`post` 为映射后的中文 canonical；`route` 仅标题明确时返回 `interview`/`waiver`，generic 返回 `null`（后续核对仅按 §12.2/§13 的严格 route 规则处理）。
   - **打开确认页（修 TD2-10/TD3-01/TD3-05）**：V3 `calendar.js` 的 `open_confirmation` 支持 `pick.selector`：校验该元素唯一、可见、非自有提示条/高亮节点且位于 `document` 内（拒绝 `script/style/iframe` 等危险节点）后执行一次 `.click()`，返回 `{kind:"clicked"}`；selector 失效/不可点时回退统一正则（与 `has_confirmation_link` 同一正则 + `appointment_markers`）找到唯一入口再点击；找不到/多个 → `{kind:"not_found"}`；页面入口资源守卫仍按 `access`/`payment_gate` 先于点击返回。确认入口为普通站内链接，允许该 JS 点击（真实鼠标 `Page.real_click` 仅限登录条款勾选/提交，§8.2）。Python 统一经动作/等待两段式 API 调用：
     - `h = page.begin_action("open_confirmation", rule, {"selector": link_selector, "src": "appointment_status"})`（内部先 `_mark_document()` 再执行一次上述脚本；不得先单独 `inspect_calendar("open_confirmation", ...)`）；
     - `h.result.kind == "clicked"` → `res = page.wait_after_action(h, rule, deadline=20)`（只读等待、绝不再次点击；见 §8.2：只接受确认页终态，旧页状态不计），在终态上重新 `appointment_status`/确认页解析：解析为 confirmed 且匹配才成功；20 秒内始终为 `calendar/empty/access/loading` 等非确认终态 → `indeterminate(detail="confirmation_open_timeout")`；
     - `not_found`/`access`/`payment_gate`/超时/异常 → 按 gates 分类，不能核对则 `indeterminate`（不重复点击已有导航；点击动作全局恰为 1 次）。
3. 按模式判定（统一入口 `recover_decide(state, appointment_status, rule, adapter)`）：
   - 有 `pending_intent`：
     - `action=="book"`：`confirmed` 且字段匹配意图（post/members/date/time_slot）**且 route 合规**：`state.route_state.verified is True` 且（`confirmation.route == route_state.route`，或 `confirmation.route is None` 且 `P-4.route_calibration.generic_confirmation_route == route_state.route`）→ 成功收尾（§12.3）；`confirmed` 字段不匹配或路线明示不符 → 暂停 `confirmation_mismatch`；`route_state` 未核实/确认路线无法核实 → 暂停 `unverified_confirmation`；`unverified/indeterminate/has_confirmation_link 打不开/no_appointment` → 暂停 `submission_unclear`（保留意图，不重复点）；**任何情况下 `"auto"`/空回退不能判成功**；
     - `action=="reschedule"`：调用 §13.4 `evaluate_reschedule_outcome(page, intent, adapter)`（读取新确认 + `adapter.read_old_reference_state`），按结果表执行（可能成功收尾/暂停/最高告警）；
   - 无 `pending_intent`，非改签：
     - `confirmed` 且匹配 `official_booking`（post/members/date/time_slot/reference；route 按上一行规则核对，不匹配 → `confirmation_mismatch`；route 未核实 → `unverified_confirmation`）→ 标记 done，提示退出；
     - `confirmed` 但不匹配（来源不明）→ 暂停 `existing_appointment_unknown`（EXIT_ONLY，绝不提交/取消）；
     - `has_confirmation_link` 打不开 / `indeterminate`（含未校准 `empty_state_uncalibrated`、未知模板、iframe、busy）→ 暂停 `existing_status_unclear`（EXIT_ONLY）；
     - `no_appointment`（已校准正面证据且两次一致）→ 继续；
   - 无 `pending_intent`，改签：
     - 先做双源校验（§13.2）；`confirmed` 必须等于 `reschedule.current_appointment` 全字段（post/date/time_slot/reference/members，route 规则同上）→ 否则暂停 `reschedule_current_mismatch`；`no_appointment`/`has_confirmation_link` 打不开/`indeterminate` → 暂停 `reschedule_current_unclear`；
4. 恢复检查只做 `inspect`/`appointment_status`/`open_confirmation`（含其确认页终态等待）/`open_calendar` 导航，绝不提交或修改官网数据；`open_calendar` 导航同样经 `Page.get` 新文档校验。**活跃窗口保护（TD3-03）**：若执行恢复检查时 `now_lb ∈ [r.at, r.end)`（存在活跃窗口 `r_target`），禁止 `open_calendar`/`select_post`/`open_confirmation` 点击/任何额外 `page.get`，只做只读 `inspect_calendar("inspect", rule)` 与 `appointment_status`：
   - 可读日历且双领馆 `post != target` → `PAUSED(EXIT_ONLY, reason="post_mismatch")`；
   - 页面为 home/非日历/不可读（非 challenge）→ 不在恢复检查里加载日历，交 §10.7 活跃窗口分支 / §10.3 窗口导航（`release_refresh`/`release_retry`/`late_recovered`，合计 ≤2 次）加载并核对 `post==target`；若窗口导航已不可用（failed/attempted 无结果/used 未 ok）→ 按 §10.7 分支 0 导航暂停；
   - `appointment_status` 为 `has_confirmation_link` 且必须点击确认入口才能核对 → 窗口内不点击，按 `indeterminate` 处理并暂停对应状态（`existing_status_unclear`/`submission_unclear`/`reschedule_current_unclear`），保留意图，不重复提交；
   - 窗口外才允许按上述步骤执行一次 `open_calendar` 恢复导航（仍需经 `Page.get` 新文档校验）。
5. 通过后由 `RouteTracker` 在首次日历/空样本固化或校验 `route_state`（§11.1；若之前已核实则跨运行保留，冲突则 `route_mismatch` 暂停）、初始化 `rotation_index`（§10.2）、清空筛选状态、进入 `WATCH`（或 `WAITING_START`）。**不得清除 `pending_intent`**（只能由成功收尾或明确预点击返回清除）。
6. **恢复判断全程经过 `RouteTracker.observe`**：`appointment_status.confirmed` 及后续日历样本都不得绕过 route 记录/冲突校验（TD2-08）。

---

## 13. 改签（`reschedule.py`，仅 `reschedule.enabled=true` 且 `probes/P-2.json` 通过时可达，修 TD1-12/TD1-24/TD1-29）

> **每实例作用域（V6）**：改签配置、`probes/P-2.json`（含 `observations.adapter`）、`state.reschedule` 与剩余次数均按实例工作目录/账号独立校验与持久化；一个实例的改签成功/最高告警/暂停不影响其他实例的预约或改签流程。

### 13.1 适配器边界（等 P-2 校准真实官网）

```python
@dataclass(frozen=True)
class VerifyResult:
    ok: bool | None            # True=全字段未变；False=变化；None=不确定/无法读取
    navigated: bool = False    # True=适配器为核对进行了导航（原选中态可能丢失，调用方必须重选确认）

class RescheduleAdapter(Protocol):
    def verify_current(self, page, rule, expected) -> VerifyResult
        # 契约（修 TD2-13）：默认必须非破坏性（当前页只读，不导航、不改变已选日期/时段/提交态）；
        # 若实现不得不导航，必须如实返回 navigated=True，调用方按 §13.3 重选后才能写意图。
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
- 命中后顺序（**严格顺序**，修 TD2-13）：
  1. 先过 §12.1 第 1 步的路径已核实门槛（`route_state.verified is True`，否则 `PAUSED(EXIT_ONLY, reason="route_unverified")`）；
  2. 通过 `adapter.open_entry` 进入改签流程（如页面需要），选中新日期/时段（复用 §12.1 选中步骤与 10 秒预算；命中高亮同 §15.3），并用 `inspect_calendar("inspect", rule)` 确认 `selected_day == hit.date`、`selected_times == [hit.time_slot]`（date_only 按日期确认）且 `submit` 可用；
  3. **写意图前调用 `adapter.verify_current(page, rule, state.reschedule.current_appointment)`** 核对当前预约全字段（post/date/time_slot/reference/members）：
     - `ok is False` 或 `ok is None` → **不写意图**，暂停 `reschedule_current_changed`（EXIT_ONLY）；
     - `ok is True` 且 `navigated is False` → 再 `inspect_calendar("inspect", rule)` 确认选中态仍满足 `selected_day == hit.date`、`selected_times == [hit.time_slot]`、`submit == True`；若选中态丢失（页面自行重绘）→ 视为需要重选，进入下一分支；
     - `ok is True` 且（`navigated is True` 或选中态丢失）→ **重新 `adapter.open_entry` + `choose_day` + `choose_time`**（带独立 10 秒选择预算、`finish_deadline` 上限），随后**再次 `inspect_calendar("inspect", rule)` 连续两次确认** `selected_day == hit.date`、`selected_times == [hit.time_slot]`、`submit == True`；重选失败/超时/页面变化 → 不写意图，回 `WATCH`（或无法识别按 §14.3 看门狗）；绝不在未确认选中态时写意图/提交；
  4. 选中态已确认后才 `state.set_pending_intent({action:"reschedule", previous_reference: old_ref, ...})`（fsync）；
  5. 立即 `adapter.submit_intent(...)`；`clicked`/`None`/未知 → `VERIFYING`（只读，≤60s，起点同 §12.1 的 `submit_call_started_mono`）；明确未点击且无副作用的结构化返回 → 走 §12.1 预点击安全白名单分派并清意图（仅白名单；不确定一律保留意图核对）。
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
- 统一动作：记录事件与证据（截图/页面文本/状态快照，尽力而为）→ `status.last_error` → `alerts` → 停止页面自动操作（保留窗口与现场）。出口/睡眠类先 `relay.stop()`。以上全部只作用于本 worker/本实例。
- **不自动重试**：任何异常路径不循环重试同一网络请求（唯一条件例外：§10.3/§10.7 放号窗口 T 刷新无可用数据时先 fsync 额度的单次 `release_retry`）；`ENTER_RECHECK` 只有人工命令（单实例终端回车；多实例 `<id> recheck`）才重新只读核对。
- **停止与信号（V6 明确多实例语义）**：
  - 单实例直接运行：Ctrl+C / SIGINT → 主循环捕获 → 保存状态（不丢已写意图）→ 拷贝 `state.json` 到运行目录 → 关闭资源（按 `window_on_exit`）→ 退出码 130；SIGTERM → 同样保存并退出 0。
  - worker 模式：收到 `exit` 命令、stdin EOF、SIGINT 或 SIGTERM → 保存状态（不丢已写意图）→ 拷贝 `state.json` → 关闭本实例 Chrome（按 `window_on_exit`）/ `relay.stop()` / caffeinate → `registry.release()` → 退出码 2（若已 `DONE` 退出 0；已进入失败路径则保持 1；`SCHEDULED_WAIT` 中同样安全停止，仅写最终状态，无 Chrome/Relay/登记可释放）。**不触碰其他实例。**
  - 启动器：Ctrl+C/SIGINT → 向所有存活 worker 发送 SIGINT，限时等待其安全退出（§6.0），启动器退出码 130；启动器不直接改写任何实例状态。

### 14.2 异常→动作对照（对齐需求 §9 全表）

| 场景 | 判定来源 | 级别/恢复策略 | 动作要点 |
| --- | --- | --- | --- |
| 总配置静态预检/跨实例互斥失败 | `instances.preflight`（§5.5） | strong / — | 启动器列出脱敏原因并退出 1；**不创建任何子进程/Chrome/Relay、不写活动登记** |
| 单实例启动前自检失败（含本实例配置/探针/启动调度校验/时钟/防休眠/profile 锁/单实例锁） | §6.1（步骤 1~13，含 3a/3b） | strong / — | **仅该实例**不打开浏览器，退出 1；已启动 `StatusPublisher` 的写最终状态；其他实例不受影响（夜间仅日志/终端） |
| 活动登记冲突/登记失败 | `registry.register`（§6.1 步骤 11、§5.6） | strong / — | 仅该实例：`relay.stop()` → 不打开 Chrome → 释放资源 → 带实例 ID 告警（冲突类型/对方实例 ID，不含敏感值）→ 退出 1；已登记实例不受影响 |
| 首屏 blocked | §8.4 | strong / — | 关窗口 + relay.stop() + 提示换 session/供应商 + 退出 1 |
| 首屏 network_error（含超时/site_error/unobserved） | §8.4 | strong / — | 关窗口 + relay.stop() + 通知 + 退出 1 |
| 首屏 challenge | gates | strong / MANUAL_WAIT | 置前+强提醒，人工完成后继续登录 |
| 运行期页面加载/刷新网络错误、超时（单次） | `PageNetworkError` / classify `network_error` | strong / EXIT_ONLY | 立即暂停，不重试刷新；提示确认代理后重启并先核对官网状态。**唯一例外**：放号窗口 T 刷新无可用数据时按 §10.3/§10.7 单次 `release_retry`（窗口内、单飞、先 fsync 额度；补刷失败/零数据/超时/被拦截 → `release_retry_failed` 暂停，不再导航） |
| 出口采样过期(>85s)/失败/IP 变化/Relay 租约到期 | EgressMonitor | strong / EXIT_ONLY | 立即 `relay.stop()` + 暂停；通知含新旧 IP/过期时长；重启换 session；夜间保持进程到 07:00 汇总 |
| 系统睡眠/唤醒检测 | §6.3 | critical / EXIT_ONLY | 立即 `relay.stop()` + 暂停 + 通知 |
| caffeinate 进程退出/断言消失 | power | critical / EXIT_ONLY | 暂停 + 通知"防休眠失效" |
| 会话预算到期/硬上限 | budget | strong(critical hard cap) / — | §10.6 立即停机（扩展窗口除外）+ 提醒"换新会话重启"；保留意图 |
| Cloudflare/Turnstile 挑战 | gates/login.js | strong / MANUAL_WAIT | 置前+强提醒；不自动点击；人工完成后继续，不重放提交 |
| atlasCaptcha | login.js | strong / MANUAL_WAIT | 不自动打码/不自动填充；提示人工；恢复后继续 |
| KBA 未匹配/多命中/被拒/预填冲突 | login.py/login.js | strong / EXIT_ONLY | 暂停不空转（不移植 3 轮重试）；提示补答案/人工处理后重启 |
| 邮箱 OTP | login.js | strong / MANUAL_WAIT | 置前+强提醒；人工在窗口完成整个 OTP 步骤；检测离开后继续 |
| 登录掉线 | login.js | strong / 见 §9.3 | 无挑战/无 captcha/无 OTP/`error_kind==""`/未重试过 → 调 `fill_credentials` 自动重试 1 次（预填为空或与配置一致保留同值点击；预填不一致 JS 返回 mismatch → 暂停 `credential_mismatch` 不覆盖）；有验证/OTP/挑战/错误/已重试 → 暂停或人工 |
| 登录账密/验证码错误、预填冲突 | login.js | strong / EXIT_ONLY | 暂停，绝不覆盖、不自动重试账密 |
| Access Denied / HTTP 401/403/429 / 限流 / 1015 / 1020 | gates/login.js/calendar | strong / EXIT_ONLY | 立即暂停，不刷新重试；提示人工确认稍后重启。放号窗口内 T 刷新/补刷遇到 → 对应 `release_failed=true`/`release_retry_failed=true` 并暂停 `release_refresh_failed`/`release_retry_failed`，不自动补刷、不事后补刷 |
| 团体成员不符 `wrong_group` / 领馆缺失 `post_missing` / `route_mismatch` / `route_unverified` / 切领馆失败 | calendar.js/login | strong / EXIT_ONLY | 暂停，不自动继续 |
| 既有预约状态无法确认（`appointment_status` 未校准空状态 `empty_state_uncalibrated` / 未知模板 / iframe / 打开确认页失败 / 两次读取不一致） | calendar.js | strong / EXIT_ONLY | 非改签无意图 → `existing_status_unclear`；有意图 → `submission_unclear`；改签 → `reschedule_current_unclear`；绝不当作无预约继续预约 |
| 路径未核实（`route_state.verified=false` 或 generic 未 P-4 校准） | RouteTracker | strong / EXIT_ONLY | 不写意图不提交 → `route_unverified`；generic 样本补做 P-4 `route_calibration.generic_calendar_route` 后重启，下一次 generic 日历/空样本即按 §11.1 规则 2 升级为 `verified=True`（无需删状态）；显式路径日历样本可直接固化；已固化显式 route 不被 P-4 覆盖，P-4 与已核实 route 冲突 → `route_mismatch` 暂停 |
| 页面改版/无法识别日历 | 看门狗（连续 60 秒无进展） | strong / ENTER_RECHECK | 暂停 + 截图/页面文本；人工检查页面后回车再核对 |
| 提交点击超时/结果不明 | booker | strong / ENTER_RECHECK（只读） | 停点；只读核对 ≤60 秒；`unverified_confirmation`→暂停不判成功；`submission_unclear`→暂停保留意图；回车只重跑只读核对，永不重复提交 |
| 改签当前预约变化/旧预约残余/旧消失新未确认 | reschedule | strong/critical / EXIT_ONLY | 见 §13.4；旧消失新未确认 = **critical 最高级告警** + 停止一切自动操作 |
| 配置与状态双源不一致 | state | strong / EXIT_ONLY | 暂停人工决定，不静默覆盖/回滚 |
| 放号 T 刷新未拿到可用放号数据（可读零可选日期/时段或可重试加载失败） | §10.3 | strong / 见动作 | 持久化 `release_no_data=true`；窗口内且距结束 ≥5s、守卫安全、无意图/单飞冲突 → 先 fsync `release_retry_used=true` 对固定 target 补刷 1 次；成功 → `release_retry_ok=true` 进快速读页；失败/零数据/超时/被拦截/结构不符 → `release_retry_failed=true` 暂停 `release_retry_failed`（结构不符按对应原因）；挑战/OTP → `MANUAL_WAIT`；剩余 <5s → 不导航 `release_failed=true` 暂停 `release_refresh_failed` |
| 窗口额外额度已用/补刷中崩溃/额度写盘失败 | §4.3/§10.3/§10.7 | strong / EXIT_ONLY | `release_retry_used` 与 `late_recovered_used` 互斥共用唯一额外额度；`used=true` 而 ok/failed 未落盘（崩溃/强杀/挑战转人工后重启）→ 暂停 `window_action_outcome_uncertain`（0 导航）；`release_retry_failed`/`late_recovered_failed` 重启仍暂停（0 导航）；持久化写失败 → 暂停 `release_state_io_error` 且不导航；绝无第三次窗口导航 |
| 计划等待启动到点过晚/等待中停止 | §6.1 第 3b 步/§10.7 | strong / — | 等待中不启动任何资源；到点后仍按普通启动自检并用 Relay 校时；未过目标窗口按 fresh start（T 刷新 + 条件补刷）；已过窗口记 `missed_release_at` 强提醒且不事后补刷；等待中 `exit`/EOF/SIGINT/SIGTERM → 写最终状态 `STOPPED` 安全退出（worker 2；单实例 Ctrl+C 130），其他命令忽略 |
| 预约成功 | booker | critical / — | 证据 → 本实例 done → 带实例 ID 强提醒 → 本实例停机（退出 0），其他实例继续 |
| 人工暂停/主动停止（Ctrl+C / `<id> exit` / stdin EOF） | 信号/输入 | — | 保存本实例状态（含意图）→ 拷贝 state.json → 按 `window_on_exit` 关本实例资源 → 释放登记 → 写最终 status → 退出（单实例 Ctrl+C 130；worker 2；`SCHEDULED_WAIT` 中仅释放锁/写状态退出） |

### 14.3 页面无法识别看门狗（60 秒）

- 仅在 `WATCH`/`VERIFYING` 中计算：`progress_key = (kind, repr(sample), len(skipped_days), len(observed_months), bool(pick))`（沿用 `worker.py:393-397`）；若 `progress_key` 变化则重置 `progress_since_mono`；当 `kind` 为 `unrecognized_calendar`/`loading`/连续 `None` 且 `monotonic()-progress_since_mono > 60` → 暂停 `ENTER_RECHECK` + 证据（`page-unrecognized.txt`、截图）。
- 人工等待、系统正常导航加载（首屏≤30 秒、其余≤20 秒）不计入看门狗；`access/confirmation/payment_gate` 不计入（各自分支处理）；`payment_gate` 直接转 `PAUSED(EXIT_ONLY, reason="payment_gate")`（V3 不负责缴费，需求 §2.2）。

### 14.4 全局守护与墙钟

- 主循环每 tick 无条件执行 `global_guards()`：停止信号 → 睡眠/唤醒检测（§6.3）→ 预算/硬上限（§10.6）→ `EgressSnapshot.breaker` → `relay.alive()`/`egress_fresh()`（页面动作前 `PageGuard.require_safe()`）→ caffeinate 周期断言（每 60s）→ 夜间标志 → 提醒心跳。任何已启动资源的状态（含 `MANUAL_WAIT`/`PAUSED`/`WAITING_START`）下都运行；**`SCHEDULED_WAIT` 例外**：尚未启动 Relay/Chrome/caffeinate/预算，不运行上述业务守卫（也不采样出口/登记活动），仅等待循环每 ≤1s 检查停止信号与本机墙钟是否到 `planned_start_at`，未启动前不消耗代理会话。
- 页面前安全检查：统一 `PageGuard.require_safe()`（§7.3），不只看 egress 时间戳，也看 Relay 存活与 breaker。
- 夜间致命/非致命事件处理见 §10.5 与 §15.1。

### 14.5 多实例终端命令、stdin 与信号（`launcher.py` + `input_port.py`，V6 新增）

- **单实例模式**：保持 V5 语义——`InputReader` 监听终端 stdin 行，空行/回车按当前状态触发确认/恢复（`ack`/`ENTER_RECHECK` 重查/`WAITING_START` 开始/`EXIT_ONLY` 退出）；Ctrl+C 由主循环信号处理安全退出 130。
- **worker 模式 stdin 协议**：由启动器独占管道写入，只接受单行命令 `ack`、`recheck`、`start`、`exit`（大小写不敏感、去首尾空白）；其他内容忽略并记日志。
  - `ack`：仅 `AlertWorker.ack_all()`（本实例），不恢复自动操作、不跳过人工门；
  - `recheck`：仅当前 `PAUSED(ENTER_RECHECK)` 时触发一次只读核对（等同单实例回车重查语义，本实例）；其他状态无业务动作；
  - `start`：仅 `WAITING_START`（`manual_start=true` 等待）时开始守候；其他状态忽略；
  - `exit`：置停止请求，主循环在当前步骤安全点保存状态、清理本实例资源、释放登记后退出 2；`SCHEDULED_WAIT` 中同样生效（只写最终状态/释放实例锁，退出 2）；
  - 管道 EOF：等同 `exit`（启动器异常终止/被杀时子进程安全停机），退出 2；
  - `SCHEDULED_WAIT` 中除 `exit` 外的 `ack`/`recheck`/`start` 及未知输入均忽略（`manual_start` 的 `start` 仅在 `WAITING_START` 生效）；单实例 Ctrl+C 在 `SCHEDULED_WAIT` 中退出 130。
- **启动器 stdin 命令**（由启动器解析，绝不把原始行广播给全部 worker）：
  - `<id> ack` / `<id> recheck` / `<id> start` / `<id> exit`：仅当 `<id>` 是本次启用的存活 worker 时向其管道发送对应单行命令；向已退出 worker 写入遇 `BrokenPipeError` 仅记录；
  - `ack all`：向所有存活 worker 发送 `ack`；
  - 未知 ID/命令/格式错误/停用条目 ID：仅在启动器终端打印用法，不发送任何命令；
  - 启动器 stdin EOF：关闭全部 worker stdin 管道并等待其安全退出（§6.0 第 4 步），退出码按聚合规则（未中断）。
- **信号**：启动器安装 `SIGINT` 处理；worker 自身安装 `SIGINT`/`SIGTERM` 安全停止处理。启动器收到 SIGINT 时不提前退出，先广播并等待（30 秒 + 5 秒宽限，超时才 SIGTERM/SIGKILL），最终退出 130。worker 在 `--worker` 模式下自行收到 SIGINT/SIGTERM 也走同一安全保存路径，退出 2。
- **退出码聚合**（启动器在所有子进程结束后计算）：存在任一子进程退出码 `1` → `1`；否则存在任一退出码 `2` → `2`；否则 `0`；启动器被 SIGINT 中断固定 `130`（即使子进程已先退出 1，中断场景仍以 130 报告，原因在终端日志保留）。

---

## 15. 提醒、页面高亮、脱敏与证据

### 15.1 提醒器（`alerts.py`，修 TD1-16/TD1-20；V6 每实例独立/V7 计划等待提醒）

- 每实例的 `AlertWorker` 只在本 worker 进程内运行，只通知本实例事件；`instance_id`（多实例为条目 `id`，单实例为 `default`）必须出现在系统通知标题/正文、终端醒目行与日志前缀中，如 `[acct-a] 人工验证：…`。
- 级别：`info`（仅日志）、`strong`（系统通知 + 声音 "Glass" + 终端醒目行，重复）、`critical`（通知 + 声音 "Basso" + 终端，重复；用于预约成功、改签最高告警、硬上限、睡眠/防休眠失效）。
- 事件与级别：命中（即将提交）`strong`；人工验证请求 `strong`；首屏 blocked/network_error `strong`；自检失败 `strong`；活动登记冲突 `strong`；页面网络错误/无法识别 `strong`；出口 stale/mismatch `strong`；改签旧消失新未确认 `critical`；改签旧仍在 `strong`；预约成功 `critical`；会话预算到期 `strong`、硬上限 `critical`；错过放号窗口（含计划等待晚到 missed）`strong`；`release_retry`/`late_recovered` 失败暂停 `strong`（按普通暂停提醒）。
- 实现：
  - `osascript -e 'display notification "<redacted message>" with title "美签守候 V4 [<instance_id>]" sound name "Glass|Basso"'`（转义沿用 `manual_verification._quote` 并补全单引号/换行处理）；终端打带时间与 `[<instance_id>]` 前缀的醒目前缀。
  - 重复：`AlertWorker` 线程维护 `{instance_id, event_id, level, message, created_mono, repeats, deferred}`；每 `alert_repeat_seconds`（30）重复，直到 `resolve_event(event_id)`（任务恢复/确认）、本实例 `ack_all()`（单实例终端回车/多实例 `<id> ack`）或达到 `alert_max_repeats`（20）/次；同一事件不叠加多个重复器。`ack all` 由启动器向每个存活 worker 各发一次 `ack`，等价于逐实例 `ack_all()`，不恢复自动操作、不跳过人工门。
  - 夜间静默：夜间 `AlertWorker` 不调用 osascript（不发通知/声音），仅写本实例 `run.log`/`events.jsonl`/`status`，加入本实例 `deferred_alerts`；07:00 首个 tick 各实例发一条属于自己实例的 `strong` 汇总（列出待处理项/延迟事件）；致命退出事件按 §10.5 直接退出不 deferred。一个实例的夜间静默/汇总不影响其他实例的声音与通知。

### 15.2 脱敏（`redact.py`，修 TD1-26）

- `Redactor` 注册秘密值：`USVISA_PASSWORD`、所有安全答案值、`IPROYAL_PASS`、拼接后的代理密码、`PROXY_PASS`；长值优先替换为 `[REDACTED]`。
- 应用于：`run.log`/`events.jsonl` 文本、通知/终端消息、`status.json` 文本字段、异常字符串与 traceback（`traceback.format_exception` 后再 redact）、状态快照文件（已排除秘密字段）。
- 禁止记录：`run_js` 参数（KBA 答案/账密仅经参数传递，日志只记 action 与耗时）；`login.js inspect` 只返回布尔/分类（不返回预填值/KBA 已有值）；`config`/`secrets` 原值；JS 异常原文（`Page.run_js_raw` 转 `PageActionError(action, type_name)`）。
- 秘密对象 dataclass `repr=False`/自定义 `__repr__` 只输出占位符。
- 页面文本只在异常/证据文件保存（目录 700/文件 600），不写入 `status.json`/通知。
- 多实例相关：`instance_id`、`workdir_real`（本机路径）、活动登记中的哈希指纹与 IP 可写入状态/日志/登记；活动登记与任何日志/通知/终端输出不得出现密码、安全答案、OTP、代理基础/拼接密码、明文姓名；启动器预检错误消息只引用实例 ID、字段名与文件路径，不展开 config/secrets 值；指纹函数输出固定 16 hex，不提供反查日志。
- 状态台与 `status.json`（V7）：`status.json` 不写 `members` 明文仅写 `member_count`、`scheduled_start_at/scheduled_release_at`、`release_retry_*`、`exit_code/exit_reason/failed_stage`、`pid/process_create_time`；状态台只按 §3.3 白名单输出已脱敏字段，不读取/不显示实例 config/secrets 业务值、配置原文、表单值或日志原文，不写任何文件/不发通知。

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

### 15.4 证据与原子写（`evidence.py`，修 TD1-18/TD1-22；V6 每实例工作目录）

- 每次运行在**本实例工作目录**下写 `runs/<YYYYMMDD-HHMMSS>/`（0700），文件 0600；多实例默认 `<master_dir>/instances/<id>/runs/...`，实例之间路径自然隔离，清理只作用于本实例目录；已完成实例再次启动不新建运行目录（直接退出，沿用上次 `DONE` 状态文件）；
- 写入：`status.json`（含 `instance_id`）、`run.log`（每行带 `instance_id`）、`events.jsonl`（每条含 `instance_id`）、`screenshots/first-screen.png`、`after-login.png`、`hit-<HHMMSS>.png`、`after-submit.png`、`confirmation.png`、`anomaly-<reason>.png`、`page/anomaly-<reason>.txt`、`confirmation.json`、`confirmation.txt`、`state-snapshots/<reason>.json`、**`state.json`（最终状态副本：成功收尾、暂停/停止、Ctrl+C、自检失败后如有状态时写入；含 `instance_id`）**；
- **原子写与 fsync 边界**：
  - `atomic_write_text/bytes/json(path, data, fsync=True)`：同目录 `NamedTemporaryFile` → `os.chmod(0o600)` → write+flush → `fsync(fd)` → `os.replace` → `fsync(dir)`；
  - `state.json`、`pending_intent`、`confirmation.json/.png/.txt`、`state.json` 副本、`state-snapshots/*` 必须 `fsync=True`；
  - `status.json`（V7）：worker 完成 done 检查与单实例 flock 后、`SCHEDULED_WAIT` 前即创建本次运行目录并写初始状态（`SCHEDULED_WAIT` 或 `SELF_CHECK`），由独立 1 秒心跳线程（`StatusPublisher`）以 `fsync=False` 原子写更新 `updated_at` 与动态字段；任何退出路径在进程内调用 `finalize()` 写最终状态（`exit_code/exit_reason/failed_stage/state`，含 `last_error`），`finally` 兜底；被 SIGKILL 无法写时状态台按 PID/心跳判失联；仅崩溃后状态可能落后 ≤1 秒，可接受；
  - `run.log`/`events.jsonl` 行缓冲 flush（不逐行 fsync）；
  - 活动登记 `active.json` 使用同一原子写（`fsync=True`），文件/目录 0600/0700。

---

## 16. 关键时序

### 16.0 多实例启动、命令与退出（V6 新增；V7 含计划等待与只读状态台）

```
python -m usvisa_v3 --instances instances.json [--active-dir <dir>]
→ launcher.preflight：
   校验总配置/权限/ID 唯一/启用数≥1 → 每启用实例 config/secrets/探针/§5.4（含第 14 项启动调度预算）
   → 跨实例静态互斥（账号/成员交集/固定 session/expected_ip/workdir/文件共用）
   任一失败 → 打印脱敏原因 → 退出 1（0 个 worker、无 Chrome/Relay、无登记）
→ 对每个 enabled:true（按配置顺序）Popen worker（stdin=PIPE，独立进程/工作目录）
   worker A（immediate）：… 出口采样 → 时钟锚定 → registry.register(A) → EgressMonitor → Chrome/SignIn …
   worker B（before_release，本机钟早于 T-N）：flock → runs/<ts>/ + StatusPublisher → SCHEDULED_WAIT
            （不启 Relay/Chrome/caffeinate/出口采样/登记/预算）→ 到 T-N 后才走相同资源步骤
   worker C：… 出口采样 → 时钟锚定 → registry.register(C) ──冲突/IP相同──► relay.stop()、无 Chrome、退出 1
   各 worker 之后完全独立（一个 done/暂停/熔断/退出/崩溃不影响其他）
→ 终端命令：`acct-a ack` → launcher 只写 worker A stdin `ack` → A 的 AlertWorker 停止重复
           `ack all` → launcher 广播 `ack`；`acct-b recheck|start|exit` 只路由到 B（SCHEDULED_WAIT 中仅 exit 生效）
→ Ctrl+C（launcher 捕获）→ 向所有存活 worker 转发 SIGINT → 各 worker 保存/清理/release（等待中仅写最终状态）→ launcher 等退 → 退出 130
→ 正常结束：全部 worker 退出后 launcher 按 1>2>0 聚合退出码
→ 只读状态台（独立终端进程，任意时刻）：python -m usvisa_v3 status --instances instances.json [--watch] [--port 8765]
           只读总配置启用 ID/工作目录、最新 status.json、active.json、PID+创建时间；不写文件/不控制/不通知
```

### 16.1 单实例/worker 启动到守候（V7：先发布状态，再按计划等待或自检）

```
parse config/env（多实例：--worker 按 instance id 定位） → §5.4 全量校验（含第 14 项）
→ 若 state.phase=="done"：提示已完成并退出 0（不新建运行目录，沿用上次 DONE）
→ 本实例 flock（run.lock）
→ [3a] 保存 prev_run_id=state.last_run_id 并读取上次 runs/<prev_run_id>/status.json → prev_status
→ 创建本次 runs/<ts>/ → 启动 StatusPublisher（初始 SCHEDULED_WAIT 或 SELF_CHECK，独立 1s 心跳）
→ [3b 仅 before_release] 本机墙钟求 r_next/planned_start_at：若 now_local < planned_start_at
      → SCHEDULED_WAIT（只持锁+心跳+倒计时；无 Relay/Chrome/caffeinate/出口/登记/profile/预算）
      → exit/EOF/SIGINT/SIGTERM → finalize(STOPPED, exit 2；单实例 130) 退出
      → now_local >= planned_start_at → 记录 scheduled_wait_end → SELF_CHECK（本机钟不再参与放号调度）
→ Chrome 可用检查 → 清本实例残留自有 Chrome → profile SingletonLock 检查
→ 本实例 caffeinate + 存活/pmset 断言
→ 本实例 Relay.start（租约看守线程已启动，lease=None）
→ 出口采样1（成功→session_start_mono, relay.set_lease(+lifetime)）→ ≥1s → 出口采样2
→ 校验一致/预期IP/耗时≤10s → 时钟估算（仅经本实例同一代理 HTTPS Date 头；两次无可用 Date 即自检失败）
→ 跨实例活动登记 registry.register（冲突/失败 → relay.stop() + 告警 + 退出 1，不开 Chrome）
→ 读取 release_state.json（非法→自检失败）→ 用 prev_status 计算 resume_event/resume_source（上次 paused/manual→恢复；否则 fresh_start）
→ EgressMonitor 启动 → 拉起本实例可见 Chrome（经本实例 Relay）→ page.get(SignIn) 首屏分类（新文档校验）
→ [challenge 人工 / blocked·network_error·超时 停机]
→ LOGIN（账密→KBA/OTP/Captcha/CF 人工门→条款 Python 状态机+real_click→home；公开首页→SignIn）
→ RECOVERY（appointment_status（P-4 校准模板）+ 双源/意图核对）→ RouteTracker 观察首个日历样本
→ 初始化 rotation → 若 resume_event 且窗口内按 §10.7 recover_window_state
→ manual_start? 等待本实例 stdin `start`（单实例回车）
→ READY_CHECK（启动就位检查）→ WATCH（先本地 inspect 一次，不刷新；RouteTracker 持续观察）
→ planned_release 晚到检查（SCHEDULED_WAIT 目标窗口已过且 window_ok=false → 记 missed，0 补刷）
```

### 16.2 放号窗口（单领馆，无异常；V7 条件补刷与共享额外额度）

```
T-15m  就位检查（本地 inspect + 出口新鲜度；必要时人工，消息含剩余时间；双领馆按 §10.2 切换/fsync last_switch_at）
T-5m   fsync warmup_attempted=true → 预热刷新恰好 1 次（双领馆 select_post 代替 page.get；新文档校验）
        成功→fsync warmup_result="ok"；失败→fsync warmup_result="failed" 并单次暂停
T      fsync release_attempted=true → 放号刷新恰好 1 次（仅 now_lb >= T 才发起；page.get + 新文档校验）
        分类（按全部日期/时段，忽略筛选）：
          · 可读 calendar/empty + post==target + ≥1 可选日期/时段 → fsync release_ok=true → fast_read
          · 可读但零可用数据 / 可重试加载失败（超时/PageNetworkError/network_error/site_error/
            unrecognized/空白/加载中/未观察新文档）→ fsync release_no_data=true（不置 failed）
          · Access Denied/401/403/429/限流/明确拦截 → mark_window_failed("release_refresh") → 暂停 release_refresh_failed
          · post 不符 → mark_window_failed("release_refresh") → 暂停 post_mismatch
          · 结构不符 → mark_window_failed + 既有结构暂停原因
          · 挑战/验证码/OTP → MANUAL_WAIT（不记 no_data/failed）
T+0.2s 若 release_no_data=true 且 now_lb < r.end、额外额度未用：
          · 剩余 < 5s → 不导航，mark_window_failed("release_refresh") → 暂停 release_refresh_failed
          · 否则 fsync release_retry_used=true → 恰好 1 次 page.get(CALENDAR_URL, expect="calendar",
            rule, deadline=min(20s, max(1s, 剩余窗口-1s)))（固定 target，不 open_calendar/select_post/切换）
              - 可读+post==target+可用数据+仍在窗口 → fsync release_retry_ok=true → fast_read
              - 零数据/失败/超时/拦截/出窗口 → fsync release_retry_failed=true → 暂停 release_retry_failed
              - post 不符 → release_retry_failed=true + 暂停 post_mismatch
              - 挑战/OTP → MANUAL_WAIT（used 保持 true）；人工完成后只读 inspect（0 导航）置 ok/failed
T..T+30s  本地 inspect 循环 0.2~0.5s（0 导航/无切换 post/不 page.get；每样本经 RouteTracker.observe；直到 now_lb >= r.end）
          命中（要求 route_state.verified=true 且 route ∈ {interview, waiver}）→ 高亮+提示条 → choose_day → choose_time（≤10s，含两次局部重绘）
          → 写意图(fsync) → submit（run_js 单次 5s；点击前安全 kind 清意图按 §12.1 分派）
          点击成功/结果不明 → VERIFYING 只读核对 ≤60s（从 submit 调用前起算）→ 成功收尾或暂停
T+30s  若 window_ok=false 且未记 missed → 记 missed（不补刷）；下一次普通刷新 = T+30s + 5m ± 30s 抖动
       窗口导航合计 ≤2 次：T 刷新 1 次 + 额外 1 次（release_retry 或 late_recovered 二选一，共享持久化额度）
```

### 16.3 人工验证跨放号 / 窗口内恢复（持久化 release_state + 共享唯一额外额度）

```
场景 A（暂停发生在放号前，未 attempted）：
T-2m   页面出现 CF 挑战 → MANUAL_WAIT（pause_started_wall 记录），置前+强提醒
T+10s  人工完成并恢复 → 恢复判定：resume_now_lb ∈ [T, T+30s)，窗口持久化全 false，resume_event=True
       → 双领馆只读校验 post：!=target → PAUSED(EXIT_ONLY, post_mismatch)（不切换不刷新）
       → 先 fsync late_recovered_used=true（确认 extra_used=false），late_recovered=true
       → 恰好 1 次 page.get(CALENDAR_URL, expect="calendar", rule)（绝不用 select_post/open_calendar）
       → 成功（可读 calendar/empty、post==target、usable_slots=true 且仍在窗口）：
           fsync late_recovered_ok=true → fast_read（0 额外导航）；否则按 r.end 重锚
       → 零数据/超时/失败/拦截/结构错误/出窗口：mark_window_failed("late_recovered")
           → PAUSED(EXIT_ONLY, late_recovered_failed)，不再刷新
       → post 不符：mark_window_failed("late_recovered") → PAUSED(EXIT_ONLY, post_mismatch)
       → 遇挑战/OTP：转 MANUAL_WAIT（used 保持 true）；人工完成后只读检查（分支 B，0 导航）：
           可读+post 正确+可用数据 → 置 late_recovered_ok=true → fast_read
           可读零数据 → late_recovered_failed 暂停；post 不符 → late_recovered_failed + post_mismatch
           不可读/已重启 → window_action_outcome_uncertain

场景 B（T 刷新成功后被人工验证打断，进程内恢复）：
T+2s   release_ok=true 持久化；页面 challenge → MANUAL_WAIT
T+15s  人工完成 → in_process_manual + release_ok=true + extra_used=false → 恰好 1 次 late_recovered（同上契约）
       失败单次暂停不二次；成功后 fast_read（0 额外导航）；若此前已用 release_retry → 0 导航仅只读 fast_read

场景 C（T 刷新无数据后自动补刷）：
T+0.3s release_no_data=true → fsync release_retry_used=true → 1 次 page.get
T+0.8s · 可读+可用数据 → release_retry_ok=true → fast_read（窗口内不再导航）
       · 挑战 → MANUAL_WAIT（used 保持 true）；人工完成后只读 inspect：可用→release_retry_ok=true+fast_read；
         零数据→release_retry_failed 暂停；post 不符→release_retry_failed+post_mismatch；不可读→window_action_outcome_uncertain
       · 零数据/失败 → release_retry_failed=true → 暂停；本窗口不再导航
T+1s   若人工在补刷失败后重新恢复 → 0 导航，仍暂停 release_retry_failed

场景 D（同窗口重启）：
T+12s 上次 release_ok/release_retry_ok/late_recovered_ok=true → 重启 restart_from_pause
       → 只读 inspect（0 导航）：可读且 post==target → fast_read；不可读/非日历 → window_action_outcome_uncertain
T+5s  上次 release_failed=true → 重启仍 PAUSED(release_refresh_failed)（0 导航）
T+5s  上次 release_retry_failed=true → 重启仍 PAUSED(release_retry_failed)（0 导航）
T+5s  上次 late_recovered_failed=true → 重启仍 PAUSED(late_recovered_failed)（0 导航）
T+5s  上次 release_no_data=true 且 extra_used=false、仍在窗口且剩余 ≥5s → 重启可执行 1 次 release_retry；
       剩余 <5s → release_failed=true 暂停 release_refresh_failed（0 导航）
       上次 used=true 而 ok/failed 未落盘（崩溃）→ PAUSED(window_action_outcome_uncertain)（0 导航）

场景 E（普通首次启动落入窗口 / 计划等待晚到）：
T+10s fresh_start → 不记 late_recovered；未 attempted → 1 次 release_refresh（fsync attempted 后导航）+ 条件补刷
T+45s 计划等待晚到或 fresh_start 已过窗口且 window_ok=false、missed_reported=false
       → fsync missed_reported=true → 事件/状态/strong 提醒 → 0 导航不补刷

场景 F（恢复时窗口已过 / 暂停跨多个窗口）：
T+45s 人工恢复 → 对所有与暂停区间相交且已结束、window_ok=false 且未记的 release 逐一 fsync missed_reported=true
       + 写 release_missed 事件；status.missed_release_at=最近一个、missed_releases 列全部；
       合并 1 条 strong 提醒；0 次补刷；按最后 r.end 重锚普通节奏
```

### 16.4 只读状态台与心跳/收尾（V7）

```
worker 第 3a 步：runs/<ts>/status.json 初始（SCHEDULED_WAIT 或 SELF_CHECK，pid/process_create_time/start_mode/
                 scheduled_*/instance_id/member_count）→ 独立 StatusPublisher 1s 心跳（fsync=False）
主线程阻塞（SCHEDULED_WAIT/页面加载/人工等待/暂停）期间心跳照常；状态/字段变化立即触发写
状态台（独立进程，任意时刻）：
  python -m usvisa_v3 status --instances instances.json [--watch] [--port 8765] [--active-dir <dir>]
  或单实例：python -m usvisa_v3 status --workdir <workdir>（ID=default）
  → 只读 master 启用 ID/workdir、最新 runs/*/status.json、active.json（只读）、psutil PID+create_time、心跳年龄
  → 推导展示：计划等待启动/启动自检/首屏/登录/正常守候/放号窗口找号/需要人工/已暂停/已成功/
               启动失败/异常退出/安全退出/失联；倒计时/预算/Chrome/Relay/出口/重试标记/退出码
  → 心跳 >5s 或 PID 死亡/创建时间不符（PID 复用）→ 失联/异常退出（保留最后状态）
  → 文件缺失/损坏/权限拒绝 → 降级显示，不影响其他实例
  → 可选 HTTP 仅 127.0.0.1：GET/HEAD /、GET /api/status；其他方法 405；no-store；无外链；无控制按钮
worker 退出（任何原因）→ StatusPublisher.finalize(exit_code, exit_reason, failed_stage, state)
  → 原子写最终 status.json（终止态 + 退出码/原因/失败阶段/最后错误）→ finally flush → 心跳线程停止
  → SIGKILL 未 finalize：状态台按 PID/心跳判失联/异常退出
状态台不写任何文件、不加锁、不发通知、不访问外网、不控制 worker；终端命令仍只经 launcher stdin → worker

---

## 17. 可观测性与日志事件

- `events.jsonl` 事件类型（每条含 `at`, `mono`, `run_id`, **`instance_id`**, `type`, `data`，经 Redactor）：
  `self_check`, `release_state_loaded`, `resume_detected`, `scheduled_wait_start/end`（`data` 含 `scheduled_start_at`, `scheduled_release_at`, `target_post`, 晚到秒数；无敏感值）,
  `first_screen`, `login_step`, `terms_step`,
  `manual_wait_start/end`, `ready_check`,
  `refresh`（`kind=regular|warmup|release|release_retry|late_recovered|select_post`，含 `post`, `release_at`, `result`, `release_no_data`, `usable_slots`, `persisted_state`；V7 新增 `release_retry` 与无数据/可用槽位结果，`persisted_state` 记录 `release_ok/release_no_data/release_retry_used/ok/failed/late_recovered_used/ok/failed`）,
  `release_missed`（每个错过窗口一条，含计划等待晚到；`{action:"release_missed", post, release_at, result:"missed"}`）,
  `route_recorded`, `route_calibrated`, `route_unverified`, `route_mismatch`,
  `inspect_kind`, `open_confirmation`, `screening_skip`（`skipped_days`）, `hit`, `intent_written/cleared`,
  `submit_clicked`, `submit_preclick_safe`, `verify_result`, `egress_sample/verdict`, `sleep_detected`,
  `budget_state`, `night_enter/exit`, `clock_anchor/clock_uncertain`, `pause/resume`,
  `switch_deferred_for_interval`, `post_switch_interval_blocked`, `window_action_outcome_uncertain`,
  `instance_registered`（含 `egress_ip`、`workdir_real`）, `registry_conflict`（冲突类型/对方实例 ID，无敏感值）, `registry_released`,
  `command_received`（`ack|recheck|start|exit`）, `stdin_eof`, `exit_requested`,
  `alerts_deferred/flush`, `stop`, `done`。
- 状态相关事件仅由 worker 写入 `status.json`（含心跳/最终状态），不写入 `events.jsonl`；只读状态台（`status_board.py`）**只读** status/active 文件与 PID 信息，不写任何 `events.jsonl`/状态/日志/文件，不产生告警。心跳写入失败只降级记录于 worker 日志，不阻断业务，但退出前 `finalize()` 失败须由 `finally` 兜底并记录 `status_finalize_failed` 日志（不含敏感值）。
- 启动器不写 `events.jsonl`；启动器生命周期行（预检摘要/错误、worker 启停、命令路由、信号、退出码聚合）打印到终端 stdout/stderr，带 `[launcher]` 前缀且不输出凭据。
- 日志级别：INFO 正常状态变化（含 `scheduled_wait_start/end`、`release_no_data` 触发补刷、心跳/最终状态写入摘要）；WARNING 降级（国家不符、时钟偏移 >2s、`clock_uncertain`、断言降级、`switch_deferred_for_interval`、`route_unverified`、`stdin_eof`、心跳写失败、状态台降级读取）；ERROR 熔断（含持久化状态 I/O 错误 `release_state_io_error`、`window_action_outcome_uncertain`、`release_state_corrupt` 自检失败、`registry_conflict`/`registry_error`、补刷/恢复失败暂停）。

---

## 18. 模块移植/改造对照（与需求 §13 对应）

| V3 模块 | meiqian 对应 | 方式 | 改造点/证据 |
| --- | --- | --- | --- |
| `instances.py` | 无 | 新增（V6/V7） | 总配置 `instances.json` 解析（version/instances/id/enabled/config/secrets/workdir）；启用数 1..N、ID 全表唯一（停用条目 ID 仍校验）、权限 600、真实路径唯一；`enabled:false` 条目跳过配置/凭据/探针校验且不启动；每启用实例复用 `config.py`/`probes.py` 校验（含 V7 第 14 项启动调度预算）；跨实例静态互斥（账号/成员交集/固定 session/expected_ip/workdir/文件共用）；规范化指纹函数（account/member/proxy_session，仅 16 hex）；错误输出强制脱敏；不导入 browser/relay/main_loop |
| `config.py`/`probes.py` | 无 | 改造（V7） | `pacing.start_mode`（`immediate|before_release`，默认 `immediate`）与 `start_before_release_minutes=N`；第 14 项校验：`before_release` 必须整数 N（非 bool）、`N >= warmup_minutes+1`、`N*60 + release_window_seconds + 60 + 120 <= min(max_session_minutes*60, (lifetime_minutes-5)*60)`；`immediate` 禁止设置 N（须 null/缺省）；任何启用实例失败 fail-all；探针门槛 P-1..P-4 不变 |
| `launcher.py` | 无 | 新增（V6） | 调用 preflight fail-all；按 enabled 数 Popen 独立 worker（stdin=PIPE、继承终端）；独占 stdin 解析 `<id> ack/recheck/start/exit` 与 `ack all` 并只路由目标管道；SIGINT 广播 + 30s/5s 宽限等待 + SIGKILL 兜底；stdin EOF 广播关闭；退出码聚合 1>2>0、SIGINT→130；不自动重启、不读写实例状态、不开 Chrome/Relay、不解析依赖凭据值 |
| `registry.py` | 无 | 新增（V6） | 用户级 `~/.usvisa_v3/active/`（0700/0600，`--active-dir` 仅测试）；`active.lock` flock（非阻塞重试≤5s，超时 fail-closed）；`active.json` 原子写+fsync；PID 存活 + `psutil.create_time`（±1s）清理失效记录；冲突维度 ID/account_fp/member_fps 交集/proxy_session_fp/egress_ip/workdir_real；`register/release` 精确 claim；损坏/权限异常 fail-closed；不保存敏感字段 |
| `cli.py` | 无 | 改造（V6/V7） | 四模式互斥解析（`--instances` / `--config --secrets` / `--worker --instances --instance` / `status --instances|--workdir [--watch] [--port] [--active-dir]`）+ `--active-dir`；单实例合成 ID `default`；多实例交给 `launcher`；worker 传给单实例入口并透传 `instance_id`；`status` 子命令交给只读状态台（不启动 worker/不写状态）；退出码 0/1/2/130 与聚合说明；`status` 正常 0、参数/端口/地址不合法 1 |
| `status_board.py` | 无 | 新增（V7） | 只读状态台：解析总配置启用 ID/工作目录、读取各实例最新 `runs/*/status.json`（缺失/损坏降级）、只读 `active.json`、`psutil` PID+`process_create_time`+心跳年龄（>5s stale、PID 复用按已退出）、状态映射/倒计时/预算/启动失败/失联；终端 `--watch`（约 1s 重绘）；可选 `ThreadingHTTPServer` 仅绑定 `127.0.0.1`，GET/HEAD `/` 与 GET `/api/status`、其他方法 405、`no-store`、内联资源无外链、无控制按钮；白名单输出无 `members` 明文仅 `member_count`、无凭据/答案/OTP/配置原文；不获取锁、不写文件、不发通知、不访问外网、不控制 worker |
| `paths.py` | 无 | 改造（V6） | `master_dir = realpath(instances.json 所在目录)`；每实例 workdir 解析（缺省 `instances/<id>/`，相对 master_dir，realpath 唯一校验辅助）；probes 路径固定 `<instance_workdir>/probes/`；`active_dir` 默认 `~/.usvisa_v3/active`；每实例目录 0700/文件 0600 |
| `input_port.py` | 无 | 改造（V6） | 单实例：V5 回车语义不变（空行按状态 ack/重查/开始/退出）；worker：仅接受 launcher 管道单行 `ack\|recheck\|start\|exit`（忽略其他内容），状态受限触发（recheck 仅 ENTER_RECHECK、start 仅 WAITING_START），stdin EOF 置安全停止请求；可注入测试 |
| `relay.py` | `V2/verify_browser_wall/relay.py` | 复制+改造 | 保留转发/认证/stop/lease；新增单调时钟 `set_lease`、统一 `RLock`+`Condition(lock)`、总是启动且在锁内 wait 的 `_expire`、`alive()`；**V3 源码删除 `set_upstream`（定义与调用均不允许，静态测试断言源码不含该标识符）** |
| `proxy.py` | `browser_session.py:read_proxy_config`、`scripts/local/check_iproyal.py:48-50` | 改造 | 新增 `PROXY_PASS_MODE=base\|assembled`、IPRoyal 内存拼接、`session=per_run\|fixed`、lifetime/max_session 推导校验、静态/动态网关校验沿用；秘密对象 repr 隐藏 |
| `egress.py` | `egress_health.py`、`browser_session.py:lookup_egress` | 改造 | 保留 60s/85s；新增 `probe_egress` 返回 IP/国家/Date/耗时、启动两次采样 ≥1s/≤10s、不可变 `EgressSnapshot`、mismatch/stale/lease 到期直接 `relay.stop()`、Date 供时钟锚定 |
| `clock.py` | 无 | 新增 | 单调时钟 + 不可变锚点；仅经同一代理 HTTPS `Date` 样本（无可用 Date 即自检失败，不调用 sntp/UDP）；低 uncertainty 过滤；`now_lower/now_upper` 保守边界（最坏晚/早 `2×uncertainty ≤3.0s`）；15 分钟复测 |
| `browser.py` | `browser_session.open_chrome`、`step2/browser_session.owned_browser` | 改造 | 新增 Relay 代理接线（booking 主链原未接）、可见 Chrome、`--usvisa-v3`、profile_mode、SingletonLock、白名单守卫、`Page.get`/`wait_after_action` 新文档身份校验（nonce+timeOrigin+URL）、`Page.real_click` 真实 CDP 点击、多参 `run_js`、`PageGuard` |
| `gates.py` | `V2/verify_browser_wall/site_check.py` | 复制+扩展 | 复用 `PAGE_SNAPSHOT/classify_page`；挑战文案改人工语义；增加 1015/1020 等阻断预判；不自动点击 |
| `login.js`/`login.py` | `b2c.py`（`login/handle_login_kba/_match_kba_answer/handle_terms/_login_kba_present/_CAPTCHA_JS`）、`V2/step2/portal.js`、`b2c.authenticated_app_page` | 重写（字段级参考） | **剥离** `_captcha_solver`/`_fill_login_captcha`/`solve_image`/`_challenge_guard`/`ensure_passed`/`NET_HEAL`；删除单答案兜底与 KBA 3 轮重试；`home` 用认证正信号；`login_landing` 导回 SignIn；`prefilled` 仅布尔、冲突 `mismatch` 不覆盖；OTP 识别；人工门；登录掉线单次重试（预填一致保留同值点击）；**`login.js` 仅只读 `inspect_terms`/动作无长等待，条款由 Python `TermsState`+`Page.real_click` 分步驱动（每次 JS/点击≤5s，45s/60s 总时限 Python 侧），无 `submit_terms`**；测试来源守卫仅 `test_origin===origin && hostname==="127.0.0.1"` 放行（生产 payload 永不设置） |
| `calendar.js` | `V2/booking/calendar.js` | 复制+扩展 | 保留确认解析/团体/容量/full 语义/时段/提交前 change 检查；保留 HTTPS+官网 host 守卫，额外仅当 `rule.test_origin === location.origin && location.hostname === "127.0.0.1"` 放行测试台；扩展：`rule.post_en` 兼容、多领馆 `select_post` 参数、确认页返回规范化 `post`/`members`/`route`（generic 仅在 `route_verified=true` 回填 `rule.route`）、`appointment_status`（四状态；`no_appointment` 需 P-4 正面模板校准；返回 `link_selector` 稳定 selector）、`open_confirmation(pick.selector)` 点击与统一正则回退、高亮/提示条注入与清理、`applyHighlight` 幂等；无网络 fetch/XHR |
| `filter.py`/`route.py`/`releases.py` | `V2/booking/rules.py`、`release.py` | 复制+扩展（V7） | Rule 增加 `post_en`/`post_aliases`/`highlight`；`RouteTracker` 在所有日历/空/确认样本固化/校验 `route_state` 并持久化（`auto` 永不算已核实）；筛选状态机 `skipped_days` 与 worker 一致；黑名单/改签上限/配置化窗口/夜间校验；`releases_between` 覆盖模块；V7 新增 `next_release_for_start(now_local, cfg)`（仅本机墙钟求下一个放号与 `planned_start_at`，不参与 T 触发）与 `usable_slots` 统计辅助（忽略筛选跨全部日期/时段） |
| `scheduler.py`/`budget.py` | `V2/booking/worker.py` 等待/刷新逻辑（`worker.py:370-391`） | 重写（结构参考，V7 扩展） | 就位检查、T-15/T-5 固定落地、多领馆切换/轮转/间隔约束、夜间、恢复判定 `late_recovered`/`missed_releases`、**窗口级 `state/release_state.json` 原子持久化（发起导航前 fsync attempted/used）**、fresh start 与恢复分离、多窗口 missed、窗口内绝不切换 post、普通刷新锚点与暂停冻结、预算窗口并集+硬上限、`stop_now` 保留意图；V7 新增 T 刷新可用数据分类（`release_ok`/`release_no_data`）、窗口内条件补刷 `release_retry`（剩余 ≥5s、单飞、先 fsync `release_retry_used`、deadline 截断）、`release_retry_used` 与 `late_recovered_used` 互斥共享唯一额外额度（每窗口导航合计 ≤2）、`mark_window_failed` 不清成功标志、崩溃/重启矩阵、`SCHEDULED_WAIT` 计划等待（不启动资源/不耗会话/本机墙钟仅唤醒）、`planned_release` 晚到 missed 检查、预算 `session_start_mono` 自等待结束+Relay 启动+首次采样后起算 |
| `booker.py` | `V2/booking/worker.py:submit/update/process` | 改造 | 10 秒本地预算（覆盖两次局部重绘；写意图前超时安全放弃）/60 秒核对起点、意图 fsync、`PRE_CLICK_SAFE_KINDS` 含 `access`/`payment_gate` 且分派 gates/暂停、未知返回保留意图、确认字段规范化核对、严格 route 成功条件（`auto`/未核实绝不成功）、恢复检查（P-4 正面模板 + `open_confirmation(selector)`）、既有预约核对、`state.json` 副本 |
| `reschedule.py` | 无（`V2/Step-OFC` 为本地 mock，**不可复用**） | 新增 | P-2 门槛+adapter 观察字段、双源全字段比较、`verify_current -> VerifyResult(ok,navigated)` 非破坏契约、提交前再核对+导航后重选确认、统一结果评估表、旧 reference 消失最高告警、支持双领馆条件检查 |
| `alerts.py` | `manual_verification.py:notify` | 改造（V6/V7） | 复用 osascript 通知+声音（标题 `美签守候 V4 [<instance_id>]`）；**通知标题/终端/日志带 `instance_id`**；重复/回车/本实例 `ack`/上限20/夜间静默+按实例延迟汇总/级别/致命事件区分；多 missed（含计划等待晚到）合并一条汇总；`release_retry`/`late_recovered` 失败暂停 strong；`ack all` 由启动器逐实例转发，不跨实例共享 AlertWorker |
| `manual.py` | `manual_verification.py:bring_to_front/request` | 改造 | 置前仅本实例 Chrome 窗口；恢复检测；剩余时间消息；主循环非阻塞状态 |
| `status.py`/`state.py` | `verify_browser_wall/status_file.py` | 改造（V7） | 复用 `write_json_atomic` 并增加 fsync/目录 fsync；`state.json` 持久状态含 `route_state`、`instance_id`；`pending_intent` 含 `instance_id`；`state/release_state.json`（0600、原子+fsync、30/40 窗口清理、损坏自检失败，V7 新增 `release_no_data`/`release_retry_used/ok/failed` 与派生 `window_ok/extra_used`）；`StatusPublisher` 独立 1s 心跳线程（`fsync=False` 原子写 `status.json`、状态/字段变化立即写、线程安全快照）、初始字段 `pid/process_create_time/start_mode/scheduled_*/member_count`、`finalize(exit_code, exit_reason, failed_stage, state)` 保证任何退出路径写最终状态、`finally` 兜底；status/events 均含 `instance_id`；`members` 明文绝不入 status（仅 `member_count`）；`single_writer` flock 移植为 `locks.py` 且每实例独立（残留清理按本实例 workdir + `--usvisa-v3` 过滤） |
| `power.py` / `redact.py` / `sleep detect` / `highlight` | 无 | 新增 | 防休眠启动+存活+`pmset` 断言+60s 复检；睡眠唤醒检测；脱敏器；高亮 |
| 凭据读取 | `scripts/executor/common/proxy_health.py:load_env` | 复制 | KEY=VALUE 解析 + 权限校验 |

---

## 19. 测试方案与验收映射（可离线，修 TD1-11/TD1-30/TD2-06/TD2-07/TD2-19）

### 19.1 测试层次

1. **纯单元/Fake 层（`usvisa_v3/tests/fakes.py`）**：
   - `FakePage`：脚本化 `run_js_raw`/`inspect_calendar`/`login_action`/`real_click`/`begin_action`/`wait_after_action` 记录调用并按预设返回 JSON/None/抛异常；`get` 按预设返回 `NavResult`/`PageNetworkError`；**支持文档身份模拟**（每文档 `nonce`/`timeOrigin`/`url`，可设“旧文档仍可读但新文档未提交”场景，供 TD2-01/TD3-01 测试）；`begin_action` 记录 `mark_document` 与动作脚本的调用先后及 `ActionHandle`，`wait_after_action` 仅产生等待/只读 inspect，不触发动作脚本；记录动作序列与窗口时间戳（断言窗口内无 `select_post`/`open_calendar`/多余导航，fast_read/READY_CHECK/RECOVERY 导航 0 次；窗口内页面导航合计 ≤2：T 刷新 1 次 + 额外 1 次 `release_retry`/`late_recovered` 二选一）。
   - `FakeClock`：可推进 `now/mono/now_lower/now_upper`；`FakeRelay`：记录 `stop/set_lease/alive`；`FakeEgressProbe`：按序返回样本（成功/超时/IP 变化/不同 RTT 与 Date）；`FakeInput`；`FakeAlertSink`（含夜间延迟队列）；`FakeChromeLauncher`；`FakeProcesses`；`FakeRescheduleAdapter`（脚本化 `verify_current` 返回 `VerifyResult(ok, navigated)`/`submit`/`old_state`）；`FakeP4Templates`（有/无校准模板）。
   - `ReleaseStateStore` 使用临时目录真实原子写测试：fsync 置位顺序、跨实例读取、权限 600、损坏/版本非法自检失败；V6 缺新布尔按 false、字段类型错误/JSON 损坏 `release_state_corrupt`；`FakePage`/`FakeClock` 模拟同一窗口内重启/崩溃（重新实例化调度器读取同一 `release_state.json`）；覆盖 `release_no_data`、`release_retry_used/ok/failed`、`extra_used` 互斥、`window_ok` 派生、`mark_window_failed` 不清成功标志、写盘失败 `release_state_io_error` 不导航。
   - **V7 调度/状态台测试件**：`FakeLocalClock`/可推进本机墙钟模拟 `before_release` 等待与晚到；记录型 `FakeResourceFactory`（断言 `SCHEDULED_WAIT` 期间 Relay/Chrome/caffeinate/EgressProbe/Registry/profile/预算守卫调用均为 0）；`FakePublisherSink` 记录心跳/变更/最终写并注入写失败；状态台测试用临时 `runs/<ts>/status.json` 集合 + 可注入 `psutil` 探测（PID 存活/僵尸/创建时间偏差）+ `FakeClock` 控制心跳年龄；`status_board` HTTP 用真实 `ThreadingHTTPServer` 绑定 `127.0.0.1:0` 测试 GET/HEAD/405/no-store/无外链/无控制路由。
   - **多实例测试件（V6）**：`FakeWorkerHandle`/可注入 `spawn_fn`（启动器测试记录派发命令/参数/管道，不真正启动 Chrome）；临时目录 `ActiveRegistry` 真实 flock 测试（两实例同 IP/账号/成员交集/session/workdir/ID 冲突；过期 PID 与 PID 复用清理；损坏 JSON/权限异常 fail-closed；release 精确删除）；`FakeInput` 增加 worker 行命令与 EOF 注入；`FakeClock` 推进启动器等待宽限；启动器测试用假子进程返回预设退出码/忽略 SIGINT 以验证 30s+5s 升级与 1>2>0/130 聚合。
2. **真实 JS 执行层（离线 mock 站点，修 TD1-11/TD2-06/TD2-07）**：
   - **来源方案（方案 A，已落盘）**：`calendar.js`/`login.js` 保留生产守卫（仅 `https:` 且 host ∈ `{www.usvisascheduling.com, usvisascheduling.com}`；login 另加 `atlasauth.b2clogin.com`），并额外仅当 `rule.test_origin === location.origin && location.hostname === "127.0.0.1"` 时放行 loopback；**生产 `Rule.calendar_payload()`/`login_action` payload 永不产出 `test_origin` 键**（静态测试断言），只有 `tests/js_harness.py` 构造测试 payload 时注入当前 mock origin。
   - `usvisa_v3/tests/fixtures/pages/`：与官网 DOM 结构一致的静态 HTML（含 jQuery-UI 风格日历：`td[data-year][data-month]`、`aria-label` 日期、`select` 时段、radios、`tbody` 名额列、`fieldset[aria-label]` 时段分组、`按钮 Submit/提交`；领馆 `select` 中文/英文/中英混合选项；团体成员表；`empty` 文案；`date_only` 表单；确认页 generic/interview/waiver/取消/缺字段；条款页 `#terms-conditions-confirmation/#confidentiality-agreement/#submit-agreement`；KBA 表单 `p[id^=kbq]`/`#kba{n}_response/#continue`；登录表单 `#signInName/#password/#continue`；captcha/OTP/CF 挑战占位页；公开首页 vs 已认证首页（signout/applicant_details 链接）；**portal_templates 校准样本**：已校准空状态页（新预约入口/无预约文案）、未校准空状态页、已有预约但确认入口改为 "Appointment Details"/折叠菜单/未知组件/iframe、`Print Confirmation`/`Confirmation Letter`/href `/confirmation` 链接页、generic 日历/确认页）。mock 路由含 `/zh-CN/SignIn`、`/zh-CN/`、`/zh-CN/schedule/`、`/zh-CN/TermsAndConditions`。
   - `tests/js_harness.py`：在 `127.0.0.1` 临时静态 HTTP 服务器（仅 loopback）上用本机 Chrome（独立临时 `--user-data-dir`，参数 `--host-resolver-rules="MAP * 127.0.0.1, EXCLUDE localhost"` 阻止外网解析；不启用代理/不产生任何官网请求）加载页面，通过 DrissionPage 执行**真实 `usvisa_v3/calendar.js` / `login.js`** 源码，传递真实 3 参/2 参；`test_js_harness_origin_guard` 在 mock 来源真实执行 `calendar.js` 至少一个 `inspect` 得到 `{kind:"calendar"}`（非 `access`），并断言生产 payload 无 `test_origin`。覆盖：
     - `calendar.js`：中/英/混合领馆 `isPost` 与 `select_post`（行动后模拟页面重载）、名额列有/无、名额不足排除（含全不足→`full`→跳日、部分不足仍用合格时段）、`date_only`、`empty`、`wrong_group`、`post_missing`、`staleTimes`、`choose_day`/`choose_time`/`submit` 点击前 `changed`/`access`/`payment_gate` 返回在 click 之前、点击后 `clicked`、确认页 generic/interview/waiver 及英文领馆选项返回 `post`/`members`/`route`（generic 仅在 `route_verified=true` 回填 `rule.route`）、取消/字段缺失/空 route + `route_verified=false` → `unverified_confirmation`、`route_mismatch`、`appointment_status` 四状态与五城英文映射（含正面空状态、未校准空状态、未知模板/iframe/busy、`link_selector` 稳定 selector）、`open_confirmation(pick.selector)` 与统一正则回退（校验唯一/可见后恰执行 1 次 `.click()`，`begin_action` 标记先行）、高亮 class/banner 重渲染重贴与 `pointer-events:none`、提交/字段解析排除 banner 节点。
     - `login.js`：`prefilled` 布尔、`fill_credentials` 不覆盖 `mismatch`/延迟 captcha 不点击、`submit_kba` 填答/mismatch/题数变化、`inspect_terms` 只读且**单次调用≤5s、内部无 45/60 秒等待循环**、captcha/OTP/CF 识别、`home` 认证正信号 vs 公开 `login_landing`、`error_kind` 分类；条款流程在真实 JS 层用真实 Chrome CDP `Input.dispatchMouseEvent`（`Page.real_click`）驱动勾选/提交，按钮延迟可用/60s 不离页用加速时钟 + 真实 `TermsState` 状态机验证（每 tick JS 调用≤5s），挑战→MANUAL_WAIT。
   - 若环境暂未安装 Chrome，可由 `tests/js_harness.py --require-browser` 在 CI/本机执行；纯单测仍全部可跑（JS 层标记为必过项，不可用 fixture 替代验收 #16/#17/#18，见 §19.2）。
3. **本机无网络集成层（`tests/integration_local/`，修 TD1-30）**：
   - 真实启动 `caffeinate -dimsu -w <测试pid>`，断言进程存活并解析 `pmset -g assertions` 含 caffeinate 断言（若 `pmset` 不可用则 skip 并记录）；
   - `ChromiumOptions.set_proxy` 参数快照断言生成了 `--proxy-server=http://127.0.0.1:<port>` 及 V3 参数；
   - 真实双进程 flock 单实例测试、`SingletonLock` 构造清理测试；真实双进程 `registry` 互斥/过期清理/权限测试（临时 `--active-dir`）；
   - 真实子进程调用 `python -m usvisa_v3 --instances <temp instances.json>`：总配置/静态冲突/配置校验失败场景断言退出 1 且 0 子进程、无 Chrome/Relay/工作目录副作用；`--worker` 仅用无网络桩配置验证命令管道/EOF/SIGINT 安全退出 2（不启动真实 Chrome/Relay 的注入替身）；
   - 临时工作根验证 `state/release_state.json` 原子写/0600/损坏自检 `release_state_corrupt` 退出 1（不打开浏览器）、每实例工作目录隔离与证据清理只作用于本实例；
   - V7 本机无网集成：真实启动 `python -m usvisa_v3 status --instances ... --port 0`（临时 status 文件）验证输出与 HTTP 响应、退出码；临时配置 `before_release` 早于 `T-N` 启动 worker 桩验证 `SCHEDULED_WAIT` 期间无 Relay/Chrome/caffeinate/登记/预算文件产生、`exit`/SIGINT 写最终状态并按 2/130 退出；
   - 不访问任何真实官网/代理，不使用家宽/代理外网。
4. 人工验收记录模板：`docs/manual-verification-log.md`（V4：登录门槛、出口变化、已有预约、人工验证跨窗口/条件补刷、夜间、残留 Chrome、双领馆窗口内不切换、generic 路线/P-4 校准、release_state 重启、条款 Python 状态机、启动计划等待/晚到、只读状态台显示/只读边界、多实例并发隔离/冲突/终端命令/状态台各一条）。

### 19.2 验收标准 → 测试映射（对应需求 §14 的 42 条）

| # | 验收点 | 覆盖测试 |
| --- | --- | --- |
| 1 | 代理不通/两次采样不一致/>10s/预期IP不符 → 不开浏览器退出 | `test_egress_startup_*`（FakeEgressProbe + FakeChromeLauncher 未启动断言） |
| 2 | 首屏 challenge/blocked/network_error/超时 分支（首屏 30 秒上限；新文档未提交不读旧 DOM；明确错误页立即失败） | `test_first_screen_matrix`（`deadline=30`，含 site_error/unobserved/timeout 归失败；明确错误页不等待到 30 秒；1015 → blocked；`new_document_not_observed`） |
| 3 | 可见 Chrome 经 Relay、initial_egress_ip、60s 采样、85s 过期/IP 变化/lease 到期 → relay.stop | `test_browser_proxy_wiring`（含真实 ChromiumOptions 快照）、`test_egress_monitor_60_85`、`test_egress_mismatch_stops_relay`、`test_relay_worker_holds_lock_alive`、`test_relay_set_lease_monotonic`、`test_relay_set_lease_extends`、`test_relay_expire_stops_and_alive_false`、`test_relay_track_rejects_after_expire` |
| 4 | 预算到期立即停/窗口相交延期（多领馆并集）/硬上限/不换 session/stop 保留意图 | `test_budget_matrix`、`test_budget_extension_any_post`、`test_stop_now_keeps_intent` |
| 5 | 时钟 >2s 提示不阻断/无可用 Date 自检失败退出（无 sntp）/等待不受墙钟跳变/慢样本不抢跑/最坏晚 ≤3s 且绝不提前/防休眠断言 | `test_clock_*`（含 `test_clock_slow_sample_not_reanchor`、`test_clock_missing_date_fails_startup_no_sntp`、`test_release_no_early_fire_under_uncertainty`、`test_release_worst_late_le_2x_uncertainty`）、`test_power_fake`、`test_caffeinate_real`（本机无网） |
| 6 | 无验证无 OTP 自动登录到日历；公开首页不被误判已登录；条款 Python 状态机自动完成（单次 JS≤5s）；掉线重试 1 次 | `test_login_happy_path`、`test_login_landing_not_authenticated`、`test_terms_python_state_machine_sets_enabled_after_45s`（断言每次 JS 调用≤5s）、`test_terms_timeout_60s_pauses`、`test_terms_real_click_challenge_manual`、`test_terms_inspect_real_js`、`test_login_lost_retry_once`、`test_login_lost_with_otp_pauses` |
| 7 | CF/atlasCaptcha/OTP → 人工门置前+通知，完成后继续不重放 | `test_manual_gate_cf/captcha/otp`、`test_captcha_no_autofill` |
| 8 | KBA 规范化/精确优先/双向包含/多命中未命中暂停/同值不兜底/不覆盖已有 | `test_match_kba_answer_*`、`test_kba_flow_*`、`test_kba_no_single_answer_fallback`（真实 JS mismatch 层） |
| 9 | 静态红线：无自动打码/过 CF/换 IP/`set_upstream`；生产 payload 无 `test_origin`；`login.js` 无 `submit_terms`/长等待 | `test_static_forbidden_identifiers`（扫描 `usvisa_v3/**`（不含 tests）：`_captcha_solver/solve_image/_fill_login_captcha/ensure_passed/_challenge_guard/CAPTCHA_SOLVER/NET_HEAL/turnstilePatch/set_upstream` 均不得出现，含定义与调用）、`test_static_production_payload_has_no_test_origin`、`test_static_login_js_terms_no_long_wait`、`test_js_harness_origin_guard` |
| 10 | 登录掉线单次重试（预填为空/一致保留同值；不一致不覆盖）；验证/冲突/错误不重试 | `test_login_lost_retry_once`、`test_login_lost_retry_prefilled_same`、`test_login_lost_prefilled_conflict_pauses`、`test_login_lost_with_otp_pauses`、`test_login_credential_mismatch_no_overwrite` |
| 11 | 就位检查 T-15 或启动发现未就绪提前人工并提示剩余时间 | `test_ready_check_triggers_manual_at_t15`、`test_ready_manual_message_has_remaining_time` |
| 12 | 预热 1 次/放号 1 次（`now_lb` 不提前）/attempted 先 fsync/可用数据才置 `release_ok` 进 fast_read/无数据或可重试加载失败置 `release_no_data` 并窗口内补刷 1 次/失败不重试且保留既有成功标志/窗口导航合计 ≤2/T+30s 后 5min±抖动/避让/only_window/快读不导航 | `test_scheduler_exact_refreshes`、`test_warmup_attempted_persisted_before_nav`、`test_release_refresh_success_sets_ok_and_enters_fast_read`、`test_release_refresh_readable_zero_slots_sets_no_data_not_ok`、`test_release_refresh_retryable_failure_sets_no_data`、`test_release_refresh_failure_no_retry`（Access Denied/401/403/429/限流不补刷）、`test_release_failure_preserves_prior_ok`（已有 `release_ok`/`release_retry_ok`/`late_recovered_ok` 时失败仅置 failed、不清成功）、`test_window_nav_budget_at_most_two`（每窗口导航合计 ≤2：T 1 次 + 额外 1 次）、`test_regular_anchor_window_end`、`test_warmup_defer_margin`、`test_fast_read_no_navigation`、`test_only_in_release_window` |
| 13 | 夜间无刷新无提示音、Relay+60s 采样运行、夜间放号校验边界拒绝、夜后就位检查、致命事件不 deferred | `test_night_rest_behavior`、`test_night_release_validation_boundaries`（07:05 通过、07:00/06:55/23:00/22:30 拒绝、22:55 通过）、`test_night_summary_at_0700`、`test_night_fatal_exit_silent` |
| 14 | 恢复跨放号：fresh start 不记 late_recovered；窗口内恢复最多 1 次额外导航（补刷/late 共享）；成功需可读+post 正确+可用数据；零数据失败；重启不二次；多窗口 missed 不补刷；暂停轮询冻结 | `test_pause_across_release_late_recovered_once`、`test_late_recovered_after_release_refresh_inprocess_manual`、`test_late_recovered_failure_single_pause_no_second`、`test_late_recovered_zero_data_fails`、`test_late_recovered_failure_restart_no_second_nav`、`test_release_refresh_failure_restart_stays_paused`、`test_restart_from_pause_release_ok_fast_read_no_nav`、`test_crash_after_attempted_restart_no_second_nav`、`test_fresh_start_in_window_not_late_recovered`、`test_restart_from_pause_uses_recovery`、`test_recovery_shared_extra_budget_no_third_nav`、`test_missed_release_no_catchup`、`test_pause_spans_multiple_releases_missed_events`、`test_pause_freezes_regular_cadence`、`test_recovery_home_in_window_only_release_refresh_nav`（窗口内 home 恢复不 `open_calendar`）、`test_window_nav_budget_at_most_two` |
| 15 | 最早日期+最早时段选中提交/route 已核实门槛/意图先 fsync 落盘/确认成功停机 | `test_booking_happy_path`、`test_route_unverified_blocks_submit`、`test_intent_written_before_submit`（调用顺序断言）、`test_highlight_clear_on_abort` |
| 16 | 范围外/黑名单/时段过滤/多日期跳过/容量不足跳过/无列不判满 | `test_filter_*`、`test_skip_day_pref_only_times`（最早日期只有偏好外时段）、`test_skip_day_capacity_insufficient`（名额不足→跳过）、`test_today_past_times_skipped`（当天已过）、`test_skip_day_then_next_date_hit`（次早命中）、`test_refresh_clears_skipped_days`（刷新清空 skipped）、`test_times_not_mixed_across_days`、`test_calendar_capacity_real_js` |
| 17 | 成员不符暂停；双领馆门槛（P-3 observations）/T-15 切换落地/轮转/切换间隔约束/窗口内绝不切换/领馆不符暂停 | `test_wrong_group_pause`、`test_probe_p3_modifies_application_rejected`、`test_probe_p3_partial_mechanism_rejected`、`test_dual_post_ready_switch`、`test_dual_post_switch_interval_constraint`、`test_dual_post_schedule`、`test_dual_post_no_switch_in_window`、`test_late_recovered_no_select_post_in_window_pauses_on_post_mismatch`、`test_late_recovered_single_page_get_when_post_matches`、`test_ready_check_no_post_switch_or_open_calendar_in_window`（窗口内 READY_CHECK 纯只读，不切换/不 open_calendar）、`test_window_nav_budget_at_most_two`（窗口内所有路径页面导航合计 ≤2：T 1 + 额外 1） |
| 18 | 高亮/提示条存在/pointer-events:none/重渲染重贴/不干扰提交/暂停清"正在提交" | `test_highlight_real_js`、`test_highlight_reattach`、`test_highlight_does_not_break_submit`、`test_highlight_banner_excluded_from_fields` |
| 19 | `unverified_confirmation` → 暂停不判成功；`"auto"`/未核实 route 绝不成功；路线固化与校准（generic 首次校准、先未校准后补 P-4 重启升级、不覆盖显式 route、冲突暂停） | `test_unverified_confirmation_pauses`、`test_route_auto_never_matches_confirmation`、`test_generic_confirmation_requires_verified_route`、`test_route_mismatch_confirmation_pauses`、`test_route_record_first_calendar_sample_persists`、`test_route_generic_p4_first_sample_calibrates`、`test_route_generic_uncalibrated_then_p4_restart_calibrates`、`test_route_explicit_route_not_overridden_by_p4`、`test_route_p4_conflict_pauses` |
| 20 | 网络错误单次暂停/Access Denied 不刷新/60s 无法识别暂停+证据/Page.get 旧 DOM 与同 URL 重载等待新文档 | `test_network_error_single_pause`、`test_page_get_waits_loading`、`test_page_get_ignores_stale_document`、`test_page_get_same_url_reload_waits_new_document`、`test_page_get_signin_does_not_accept_old_landing`、`test_wait_after_select_post_waits_reload`、`test_wait_after_select_post_marks_before_action_once`（先 `_mark_document` 后动作且 `select_post` 恰 1 次）、`test_wait_after_action_does_not_reinvoke_action`（wait 不重调动作脚本）、`test_blocked_no_refresh`、`test_unrecognized_watchdog_60s` |
| 21 | 提交超时停点只读 ≤60s（起点 submit 调用前）/不明暂停/未知返回保留意图/预点击 access·payment_gate 不白等/无重复提交 | `test_submit_timeout_verify_only`、`test_submit_unknown_return_keeps_intent`、`test_submit_access_preclick_gates_no_verify_wait`、`test_submit_payment_gate_preclick_pauses`、`test_submit_preclick_safe_clears_intent`、`test_no_double_submit_invariant` |
| 22 | 强杀重启：选后未写意图重选不点提交；有意图只读核对/仍不明暂停；Ctrl+C 不丢意图 | `test_crash_before_intent`、`test_crash_with_intent_verify`、`test_sigint_keeps_intent` |
| 23 | 同一实例重复启动：单实例锁（每实例独立）生效；done 退出；残留自有 Chrome 仅清理本实例；profile 锁 | `test_single_instance_flock`（真实双进程）、`test_done_exits`、`test_lingering_owned_chrome`（仅匹配本实例 workdir）、`test_profile_singleton_lock`、`test_worker_same_instance_flock_conflict` |
| 24 | 非改签已有预约：匹配记录 done 退出；来源不明暂停不提交不取消；`appointment_status` 正面校准/未知模板不误判 | `test_existing_appointment_matches_done`、`test_existing_appointment_unknown_pauses`、`test_appointment_status_real_js`、`test_appointment_status_calibrated_empty_state`、`test_appointment_status_uncalibrated_indeterminate`、`test_appointment_status_unknown_template_indeterminate`、`test_appointment_status_unknown_container_or_iframe_indeterminate`、`test_recover_indeterminate_pauses_no_watch`、`test_p4_missing_templates_warns_before_watch`、`test_open_confirmation_selector_uses_link_selector`、`test_open_confirmation_clicked_once_marks_before_click`（标记在点击前、click 恰 1 次、wait 不重点击）、`test_has_confirmation_link_unified_regex` |
| 25 | P-2 门槛拒绝 + 配置布尔无法绕过 + observations.adapter 必填 | `test_probe_gate_reschedule_blocked`、`test_probe_gate_manual_bool_ignored`、`test_probe_p2_adapter_fields_required` |
| 26 | 改签筛选/提交前再核对全字段/verify_current 非破坏与导航重选/双源全字段/失败不明不重复/成功原子扣减/旧消失新未确认最高告警/双领馆条件 | `test_reschedule_*`（FakeAdapter 全分支 + 统一 `evaluate_reschedule_outcome`）、`test_reschedule_verify_before_intent`、`test_reschedule_verify_current_non_destructive`、`test_reschedule_verify_nav_reselects_before_intent`、`test_reschedule_dual_source_mismatch`、`test_reschedule_recovery_*` |
| 27 | 脱敏/权限 700·600/清理策略/无页面输入值回显 | `test_redaction_*`、`test_file_permissions`、`test_evidence_cleanup`、`test_login_inspect_no_values` |
| 28 | 离线回归 + 真实 JS 模拟站（含来源守卫）+ 本机无网集成 + 真实官网人工记录归档；多实例离线回归包含在总回归内 | 上述全部测试（含 #29~#42 的多实例/调度/状态台测试）；`docs/manual-verification-log.md` 模板各场景记录（含 §8 多实例验收） |
| 29 | 启用 N 条 → 恰好 N 个子进程；`enabled:false` 不校验其配置/凭据/探针、不启动（ID 格式/唯一性仍校验）；启用数 0 或任一不合法 → 全部不启动退出 1 | `test_master_enabled_count_spawns_n`、`test_master_disabled_instance_not_validated_or_spawned`、`test_master_zero_enabled_fails_no_spawn`、`test_preflight_any_invalid_fails_all_no_spawn`（注入 `spawn_fn` 断言 0 次）、`test_disabled_entry_invalid_config_ignored` |
| 30 | 静态互斥：重复 ID/账号指纹/成员交集/同一固定 session/同一 expected_ip/同一 workdir/共用 config·secrets → 预检拒绝 0 子进程 | `test_preflight_duplicate_id_rejected`（含停用条目占 ID）、`test_preflight_duplicate_account_fp_rejected`、`test_preflight_member_intersection_rejected`（整组不同但有交集）、`test_preflight_fixed_session_duplicate_rejected`、`test_preflight_expected_ip_duplicate_rejected`、`test_preflight_workdir_duplicate_or_shared_files_rejected`、`test_preflight_failure_no_subprocess_no_side_effects` |
| 31 | 运行期实际出口同 IP → 后到者 Chrome/SignIn 前停 Relay 退出 1 告警，先到者不受影响；过期 PID/创建时间清理 | `test_registry_register_conflict_egress_ip`（真实临时目录 flock，两 claim 同 IP）、`test_registry_conflict_stops_relay_before_chrome`（断言 `relay.stop` 且 `ChromeLauncher` 0 调用）、`test_registry_stale_pid_cleanup`、`test_registry_pid_reuse_create_time_cleanup`、`test_registry_claim_release_precise` |
| 32 | 隔离：一个实例 done/暂停/熔断/停 Relay/关 Chrome/退出不影响其他实例 | `test_launcher_instances_independent_exit`（假 worker A 退出 0，B 继续运行并可成功）、`test_worker_success_exits_zero_launcher_keeps_others`、`test_worker_pause_or_breaker_scoped_no_broadcast`、`test_each_instance_own_workdir_state_evidence` |
| 33 | 告警/日志/状态带实例 ID；`<id> ack/recheck/start/exit` 与 `ack all` 作用范围正确；多实例人工验证逐个处理；Ctrl+C 转发全部实例安全退出 | `test_alert_title_and_log_include_instance_id`、`test_status_and_events_include_instance_id`、`test_launcher_route_command_only_target`、`test_launcher_ack_all_broadcasts_ack`、`test_launcher_unknown_id_or_command_noop`、`test_worker_input_ack_does_not_resume`、`test_worker_recheck_only_when_enter_recheck`、`test_worker_start_only_when_waiting_start`、`test_worker_exit_saves_cleanup_exit2`、`test_launcher_sigint_broadcast_grace_then_kill_exit130`、`test_worker_stdin_eof_graceful_stop`、`test_launcher_stdin_eof_broadcast_close`、`test_multi_instance_manual_gates_independent` |
| 34 | 每实例探针/状态/证据/锁/profile 独立；活动登记无敏感字段；退出码聚合 1>2>0、Ctrl+C→130 | `test_instance_workdir_layout_permissions_700_600`、`test_probe_archive_path_and_account_fp_per_instance`、`test_registry_claim_schema_no_sensitive_fields`（字段白名单断言，无 password/answer/otp/name 明文）、`test_launcher_exit_aggregation_1_gt_2_gt_0`（矩阵 0/2/1 组合）、`test_launcher_sigint_exit_130_overrides_codes`、`test_per_instance_evidence_cleanup_isolated` |
| 35 | 条件补刷触发与边界：T 刷新可读零数据或可重试加载失败 → `release_no_data`；窗口内、剩余 ≥5s、守卫安全、无意图 → 先 fsync `release_retry_used` 再对固定 target `page.get` 1 次（deadline 在窗口内，不 `open_calendar`/`select_post`/切领馆）；补刷可用数据 → `release_retry_ok` 进 fast_read；零数据/失败 → `release_retry_failed` 暂停；被拦截/post 不符/挑战/已有意图不自动补刷（挑战 `MANUAL_WAIT`，恢复只读检查分支 B）；剩余 <5s 不导航并 `release_failed` 暂停 `release_refresh_failed`；有可选时段但全被筛选排除不算无数据 | `test_release_retry_trigger_zero_slots`、`test_release_retry_trigger_retryable_errors`（timeout/PageNetworkError/network_error/site_error/unrecognized/blank/loading/new_document_not_observed）、`test_release_retry_blocked_429_denied_not_retried`、`test_release_retry_success_sets_ok_enters_fast_read`、`test_release_retry_zero_data_or_failure_pauses`、`test_release_retry_post_mismatch_pauses`、`test_release_retry_remaining_lt_5s_no_nav_release_refresh_failed`、`test_release_retry_window_deadline_bounded`、`test_release_retry_used_fsync_before_nav`、`test_release_retry_io_error_no_nav`、`test_release_retry_no_nav_with_pending_intent`、`test_release_retry_not_triggered_when_slots_filtered_out`（有槽位但被筛选全排除仍 `release_ok=true`、0 补刷）、`test_release_retry_requires_safe_guard`、`test_release_retry_single_flight`、`test_release_retry_challenge_manual_then_readonly_branch`（可读可用→ok+fast_read 0 导航；零数据→failed；post 不符→failed+post_mismatch；不可读→uncertain）、`test_release_retry_never_open_calendar_or_select_post` |
| 36 | 窗口唯一额度与崩溃恢复：`release_retry_used`/`late_recovered_used` 互斥共享额外额度；每窗口导航合计 ≤2、其他路径 0；`used` 先 fsync；`release_state_io_error` 暂停不导航；成功标志永久；`used=true` 无结果重启 → `window_action_outcome_uncertain`（0 导航）；已失败重启仍暂停；已用补刷不得再 late；绝无第三次导航 | `test_release_state_v6_missing_new_fields_default_false`、`test_release_state_wrong_type_or_version_corrupt`、`test_extra_budget_mutual_exclusion_retry_and_late`、`test_window_nav_budget_at_most_two`（覆盖 T+retry、T+late、T 成功、失败、重启）、`test_success_flags_permanent_mark_failed_never_clears`、`test_release_state_io_error_no_nav`、`test_crash_after_retry_used_restart_uncertain_no_nav`、`test_crash_after_late_used_restart_uncertain_no_nav`、`test_restart_retry_failed_stays_paused_no_nav`、`test_restart_late_failed_stays_paused_no_nav`、`test_retry_used_then_manual_recovery_never_late`、`test_no_third_window_navigation_invariant`、`test_restart_release_retry_ok_fast_read_no_nav`、`test_release_ok_restart_fast_read_no_nav`、`test_fast_read_precondition_unreadable_uncertain` |
| 37 | 启动时间调度行为：`immediate` 立即启动资源；`before_release` 完成 done 检查+flock 后若本机墙钟早于 `T-N` 进入 `SCHEDULED_WAIT`；等待仅持锁+写 status/1s 心跳（目标放号/计划启动/倒计时），不启动 Relay/Chrome/caffeinate、不采样出口、不写登记、不锁 profile、不耗代理会话；到点/启动已晚才走完整自检/采样/Relay 校时/登记/首屏/登录；T 调度仍只用 Relay 校时 `now_lb`；唤醒晚于窗口记 missed 不补刷；等待中 `exit`/EOF/SIGINT/SIGTERM 安全停止写最终状态（worker 2/单实例 130），其他命令忽略；`manual_start` 独立可并存 | `test_start_mode_immediate_no_wait`、`test_before_release_early_enters_scheduled_wait`、`test_scheduled_wait_no_resources_started`（FakeResourceFactory 断言 Relay/Chrome/caffeinate/EgressProbe/Registry/profile/预算 0 调用）、`test_scheduled_wait_status_initial_heartbeat`、`test_scheduled_wait_wake_at_planned_start_then_self_check`、`test_before_release_already_late_skips_wait`、`test_scheduled_wait_wake_inside_window_fresh_start_retry_budget`、`test_scheduled_wait_wake_after_window_missed_no_catchup`、`test_scheduled_wait_exit_eof_sigint_sigterm_final_status_exit_codes`、`test_scheduled_wait_ignores_other_commands`、`test_scheduled_wait_after_wait_t_uses_relay_clock_not_local`、`test_scheduled_wait_manual_start_coexist`、`test_scheduled_wait_sleep_local_wall_clock` |
| 38 | 启动调度配置校验：`start_mode` 仅 `immediate|before_release`（缺省 immediate）；`before_release` N 为非 bool 整数且 `N>=warmup_minutes+1`、满足预算公式 `N*60+release_window_seconds+60+120 <= min(max_session_minutes*60,(lifetime_minutes-5)*60)`；`immediate` 配 N 拒绝；`lifetime_minutes` 6..180、`max_session_minutes` 默认/范围/显式要求；30 分钟示例 30/25/N=15 通过、N=21 通过、N=22 拒绝、N=5 拒绝；多实例任一启用失败 fail-all | `test_start_mode_default_immediate`、`test_start_mode_invalid_value_rejected`、`test_before_release_requires_integer_n`、`test_before_release_n_bool_or_float_rejected`、`test_before_release_n_min_warmup_plus_one`、`test_before_release_budget_formula_boundary`（N*60+30+60+120 ≤ min(max_session*60,(lifetime-5)*60) 边界通过/超 1 秒拒绝）、`test_immediate_with_n_rejected`、`test_lifetime_minutes_range_and_legacy_name_rejected`、`test_max_session_minutes_default_and_explicit_required_when_below_one`、`test_start_schedule_example_30min_pass_fail_matrix`（30/25/15、21/22、N=5）、`test_preflight_start_schedule_fail_all_no_spawn`（任一启用实例配置非法→0 子进程/无资源） |
| 39 | 只读状态台显示与生命周期：`status --instances ... [--watch] [--port]`（单实例 `--workdir` 显示 `default`）列出各启用实例状态/下一步倒计时/Chrome/Relay/出口新鲜度/预算（等待显示未开始）/待人工原因与时长/`pending_intent`/失败阶段/退出码/最近错误/证据目录；worker 进入等待前写初始状态并启动独立 1 秒心跳（阻塞/加载仍更新），所有退出路径写最终状态；状态台 PID+`process_create_time` 防复用、心跳 >5s 判失联/停滞、文件缺失/损坏降级不崩溃 | `test_status_board_maps_all_states`（SCHEDULED_WAIT/启动自检/首屏/登录/守候/放号找号/人工/暂停/成功/启动失败/异常退出/安全退出/失联）、`test_status_board_countdown_budget_wait_not_started`、`test_status_board_liveness_pid_alive_zombie_dead`、`test_status_board_pid_reuse_create_time_mismatch_dead`、`test_status_board_heartbeat_stale_after_5s`、`test_status_board_missing_corrupt_permission_degrade_keeps_others`、`test_worker_initial_status_before_scheduled_wait`、`test_status_publisher_heartbeat_during_blocking_wait`、`test_status_publisher_immediate_write_on_state_change`、`test_worker_finalize_status_all_exit_paths`（自检失败/首屏失败/登记冲突/暂停/退出/SIGINT/EOF/预算/done/异常）、`test_status_finalize_failure_finally_fallback`、`test_status_board_exit_codes_zero_and_one`、`test_status_board_single_instance_workdir_default` |
| 40 | 只读状态台安全边界：HTTP 仅 `127.0.0.1`，拒绝 `0.0.0.0`/局域网/公网；仅 GET/HEAD `/` 与 GET `/api/status`，POST/PUT/DELETE 等 405；无 ack/recheck/start/exit 控制按钮或接口；内嵌资源无外链、不访问外网、不写任何业务/状态文件、不触发提醒；`Cache-Control: no-store`；无远程/手机访问；主动通知仍只由各实例 macOS 强提醒负责 | `test_status_board_http_loopback_only_rejects_non_loopback`（无 `--host` 选项，非法地址/端口退出 1）、`test_status_board_http_get_head_ok_other_methods_405`、`test_status_board_http_api_status_json`、`test_status_board_http_cache_control_no_store`、`test_status_board_http_no_control_routes_or_buttons`（页面/接口无 ack/recheck/start/exit 控件与 POST 路由）、`test_status_board_http_no_external_urls_or_assets`、`test_status_board_no_writes_no_locks_no_alerts_no_network`（只读快照对比临时目录 mtime/内容；FakeAlertSink 0 调用；静态无 socket 客户端/requests/urllib 外连）、`test_status_board_reads_active_json_readonly_no_lock_acquire` |
| 41 | 只读状态台隐私与权限：只读总配置实例 ID/启用状态/工作目录、各实例最新 status.json、active.json（只读）、PID 信息；不读取 config/secrets 内容（`secrets.env` 不读）；终端/API/页面仅白名单脱敏字段，无成员明文（仅 `member_count`）、密码、答案、OTP、代理凭据、表单值/证件信息；状态/证据目录 700、文件 600 | `test_status_board_does_not_read_config_or_secrets`（计数 open 调用/内容注入陷阱）、`test_status_board_whitelist_no_members_plaintext_only_member_count`、`test_status_board_no_sensitive_values_in_terminal_api_html`（注入密码/答案/OTP/代理密码/成员姓名到 status 源文件后输出必无明文）、`test_status_board_ignores_unknown_sensitive_fields`、`test_status_board_http_inline_no_external_assets`、`test_status_and_evidence_permissions_700_600_v7`、`test_status_publisher_status_schema_whitelist` |
| 42 | 多实例与状态台/调度隔离：各启用实例独立计划等待/启动/暂停/成功/失败互不影响；`SCHEDULED_WAIT` 实例不进入活动登记、不占出口/会话预算且状态台显示预算未开始；禁用条目不出现/不启动/不校验业务配置；状态台分别显示每启用实例且不把一实例死亡/错误串到其他实例；单实例 `--workdir` 显示 `default` | `test_launcher_mixed_immediate_and_scheduled_wait_isolated`、`test_scheduled_wait_instance_not_registered_no_egress_no_budget`、`test_status_board_multi_instance_independent_states_and_errors`（一实例 status 缺失/损坏/失联不影响另一实例显示）、`test_status_board_disabled_entries_not_listed`、`test_status_board_single_workdir_default`、`test_launcher_exit_aggregation_with_scheduled_wait_stop`（等待中 exit 2 参与聚合）、`test_scheduled_wait_one_exit_other_keeps_waiting` |

### 19.3 静态检查

- `test_static_forbidden_identifiers`：断言 `usvisa_v3/**`（不含 `tests/`）不出现 `_captcha_solver`、`solve_image`、`_fill_login_captcha`、`ensure_passed`、`_challenge_guard`、`CAPTCHA_SOLVER`、`NET_HEAL`、`turnstilePatch`、`set_upstream`（定义与调用均不允许，V3 `relay.py` 已删除该方法）；不出现指向 meiqian 的运行期 import。
- `test_static_production_payload_has_no_test_origin`：生产 `Rule.calendar_payload()`/`login_action` 构造的 payload 不含 `test_origin` 键；`tests/js_harness.py` 是唯一测试注入点；JS 守卫仅 `rule.test_origin === location.origin && location.hostname === "127.0.0.1"` 放行。
- `test_static_login_js_terms_no_long_wait`：`login.js` 不含 `submit_terms`、不含 45/60 秒等待循环/自旋；条款只提供只读 `inspect_terms`（真实点击由 Python `Page.real_click` 经 CDP 执行），实际 45/60 秒由 Python `TermsState` 计时。
- `test_static_no_sntp_or_udp_time_source`：`usvisa_v3/**` 源码不含 `sntp`/`time.apple.com`/`/usr/bin/sntp`/`/usr/sbin/sntp` 调用，也不含 UDP/123 时间源；时钟只接受经 Relay 的 HTTPS `Date` 样本。
- `calendar.js` 不含网络 `fetch/XHR`；`login.js` 不含自动提交/验证码点击逻辑；`Page.run_js_raw` 异常信息不拼接参数。
- **动作契约必过断言（TD3-01/TD3-06）**：`test_wait_after_select_post_marks_before_action_once`、`test_open_confirmation_clicked_once_marks_before_click`、`test_wait_after_action_does_not_reinvoke_action` 断言 `_mark_document` 先于动作、动作调用恰 1 次、`wait_after_action` 不调用动作脚本，覆盖同 URL 重载与同文档内容切换；生产代码禁止"先单独 `inspect_calendar(action)` 再 `wait_after_action(action)`"的调用模式（`begin_action` 为唯一动作发起点）。
- **窗口保护必过断言（TD3-03/TD3-06；V7 修订）**：`test_ready_check_no_post_switch_or_open_calendar_in_window`、`test_recovery_home_in_window_only_release_refresh_nav`、`test_window_nav_budget_at_most_two` 断言活跃窗口内 `READY_CHECK`/`RECOVERY`/`fast_read` 的 `select_post`/`open_calendar`/额外 `page.get` 调用数为 0，窗口内页面导航合计 ≤2（T 刷新 1 次 + 额外 1 次 `release_retry`/`late_recovered` 二选一；每次导航前均已 fsync 对应 `release_attempted`/`release_retry_used`/`late_recovered_used`，且 `release_retry_used`/`late_recovered_used` 互斥）。
- **多实例静态检查（V6 新增）**：
  - `test_static_launcher_no_business_imports`：`launcher.py`/`instances.py` 不导入 `usvisa_v3.browser`、`usvisa_v3.relay`、`usvisa_v3.main_loop`；`launcher.py` 不调用 `Popen` 以外方式启动 Chrome/Relay，不读写实例 `state/`/`runs/`。
  - `test_static_registry_no_sensitive_fields`：`registry.py` 的 claim 构造/序列化字段白名单仅 `instance_id/pid/process_create_time/account_fp/member_fps/proxy_session_fp/egress_ip/workdir_real/registered_at/updated_at`；源码不出现写 `password`/`security_answers`/`USVISA_PASSWORD`/`IPROYAL_PASS`/`PROXY_PASS` 到登记文件的路径。
  - `test_static_active_dir_not_env_override`：活动登记目录只由 `--active-dir` 参数或默认 `~/.usvisa_v3/active` 决定，不读取环境变量覆盖（防止无意绕过互斥）。
  - `test_static_per_instance_state_machine_unchanged`：`main_loop.py`/`scheduler.py`/`booker.py` 的入口仍以单实例上下文运行，不含按其他实例 ID 分派分支或跨实例共享全局变量。
- **V7 静态检查（条件补刷/启动调度/只读状态台）**：
  - `test_static_status_board_readonly`：`status_board.py` 不出现写文件/改权限/删除调用（`write_text`/`write_bytes`/`open(..., "w"|"a"|"x")`/`os.replace`/`os.remove`/`os.unlink`/`shutil`/`chmod`/`rename`/`mkdir`）、不获取 `run.lock`/`active.lock`、不导入/调用 `AlertWorker`/`notify`/`osascript`/`launcher`/`main_loop`/`relay`/`browser`；允许的写仅内存 HTTP 响应。
  - `test_static_status_board_http_readonly`：仅定义 `do_GET`/`do_HEAD`（无 `do_POST`/`do_PUT`/`do_DELETE`/`do_PATCH` 或通用写路由）；GET 路由仅 `/` 与 `/api/status`，其他方法/路径返回 405/404；绑定地址硬编码/强制 `127.0.0.1`，源码不含 `0.0.0.0`、`--host` 参数、`HTTPServer(("",` 等非回环绑定；响应含 `Cache-Control: no-store`；HTML/CSS/JS 模板不含外部 `http://`/`https://` 资源引用（`src`/`href`/`@import`/`fetch` 外链）；无 ack/recheck/start/exit 控件或表单/按钮。
  - `test_static_status_board_no_network_client`：`status_board.py` 不使用 `requests`/`httpx`/`urllib.request`/`socket.create_connection` 等出站客户端；仅标准库 `http.server` + `psutil`（无其他第三方依赖）；不调用 `subprocess`/`Popen`/`os.kill` 控制 worker。
  - `test_static_status_board_whitelist_fields`：视图白名单/终端/API 输出字段仅 §3.3 列表；源码不读取 `config.json`/`secrets.env` 内容（只解析总配置 `instances.json` 的 `id/enabled/workdir` 与 status/active），不输出 `members` 明文（仅 `member_count`）、密码/答案/OTP/代理密码字段。
  - `test_static_scheduled_wait_no_resource_init`：`SCHEDULED_WAIT` 等待循环/`wait_for_planned_start` 函数源码不出现 `Relay(`/`launch_chrome`/`ChromeLauncher`/`Caffeinate`/`caffeinate`/`registry.register`/`probe_egress`/`EgressMonitor`/`set_lease` 调用；到点后仅返回继续自检步骤。
  - `test_static_release_retry_single_nav_path`：窗口内 `page.get`/`select_post`/`open_calendar` 仅存在于 §10.3/§10.7 的 `release_refresh`/`release_retry`/`late_recovered`/固定 T-15 切换路径；源码中 `release_retry` 与 `late_recovered` 导航前均在同函数/同事务先持久化对应 `used` 标志且互为互斥检查（`not extra_used`）；`mark_window_failed` 实现不含任何将 `release_ok/release_retry_ok/late_recovered_ok` 写 false 的分支。
  - `test_static_alert_title_v4`：告警标题为 `美签守候 V4 [<instance_id>]`，V6 标题残留扫描为 0。

---

## 20. 风险、未决前提与探针接口

1. **P-1**：决定 `profile_mode` 默认；未完成前配置必须显式选择或从 P-1 `recommended_profile_mode` 读取。IPRoyal 过墙率约 1/3 不保证成功率。
2. **P-2**：`reschedule.py` 的 `ProbeConfiguredAdapter` 依赖 P-2 `observations.adapter` 必填字段（entry/confirmation_detection/old_reference_check/supports_post_switch）；未完成功能不可启用。双领馆+改签要求 `supports_post_switch=true`。
3. **P-3**：双领馆硬门槛要求 `result=verified` 且 `modifies_application=false`、`group_preserved=true`、`recoverable=true`、`post_switch_mechanism="full_reload"`；若观察到改动申请资料/不可恢复/局部刷新（`partial`）或未记录切换机制 → 必须放弃双领馆（本版不支持同文档局部刷新切换）。
4. **P-4**：校准 `login_gate_hints` 选择器，并新增 `observations.portal_templates`（`no_appointment_positive`/`appointment_markers`/`unknown_containers`/`route_calibration`）；可附 `selection_redraw_ms` 记录选日期/选时段局部重绘耗时。启动自检与首次进入 `WATCH` 前会显式提示缺失字段及将发生的暂停（`probe_warnings`/日志）。P-4 不是启动硬门槛，但**未校准 `no_appointment_positive` 时 `appointment_status` 永不返回 `no_appointment`**，恢复检查会暂停 `existing_status_unclear`（安全侧，绝不误判无预约而重复约）；未校准 `route_calibration.generic_calendar_route` 时 generic 日历不核实路径，命中前暂停 `route_unverified`，补做 P-4 后重启观察下一次 generic 样本即可升级为 `verified=True`（§11.1 规则 2，不覆盖已固化显式 route，冲突 `route_mismatch`）；因此完成 P-4 模板/路线校准是正常守候的必要前置（用户人工执行并归档）。
5. **"至少提前 N 天"口径**：默认按"新日期 ≤ 当前预约日期 − N 个日历日"实现，配置项单一公式入口（`filter.py`）；**改签启用前必须由用户冻结确认该公式，未确认前保持 `reschedule.enabled=false`，程序不启用改签筛选**；确认后如需改口径只改一处。
6. **放号时间**：经验值，全部可覆盖；广州两版保留；夜间校验基于所选配置。
7. **lifetime 下限**：IPRoyal 支持 1~180 分钟，但本工具需 `lifetime-5m` 硬上限与 `max_session_minutes` 有正余量，配置校验要求 `lifetime_minutes ≥ 6`；如用户坚持 <6 分钟，需显式放宽硬上限（未支持，按安全优先拒绝）。
8. **夜间 8 小时空闲**：sticky session/CF clearance 可能失效，次日就位检查可能人工验证一次；Relay/出口监控全程在线；夜间出口熔断保持进程到 07:00 汇总。
9. **页面改版**：识别失败有 60 秒看门狗 + 暂停留证；不自动猜测新控件。
10. **时钟**：仅经同一代理 Relay 的 HTTPS `Date` 秒级精度 + RTT 补偿；仅接受低 uncertainty 样本；无可用 `Date` 直接自检失败退出（不使用 sntp/UDP，不改系统时钟）；触发用可靠下界（居中约晚 `uncertainty`，最坏晚 `2×uncertainty ≤3.0s`，绝不提前）；窗口结束最多多读 `2×uncertainty ≤3.0s`。
11. **预算扩展边界**：扩展只允许到 `min(r.end, hard_cap)`（多领馆取最小 `r.end`）；扩展期间跨窗口结束直接停机并保留意图。
12. **睡眠唤醒**：`caffeinate` 不防合盖；睡眠唤醒检测会强制 `relay.stop()` 并暂停，需人工重启。
13. **`release_state.json` 持久化**：文件损坏/版本不符 → 启动自检失败退出 1（不打开浏览器，避免丢失“已尝试”信息）；磁盘写失败按 `release_state_io_error` 暂停不导航；磁盘异常需人工检查后重启。
14. **页面改版/确认入口变化**：`appointment_status` 依赖 P-4 正面模板；未校准或遇到未知容器一律 `indeterminate` 并暂停 `existing_status_unclear`，由用户人工确认官网既有预约并补做 P-4 校准，程序不猜测。
15. **generic 路线**：日历标题为 generic 且无 P-4 路线校准时不能完成提交/成功核对（`route_unverified` 暂停）；需人工在 P-4 记录 `generic_calendar_route`/`generic_confirmation_route` 后重启，下一次 generic 样本按 §11.1 规则 2 升级校准，或提供显式路线日历样本直接固化；不得覆盖已固化显式 route，冲突则 `route_mismatch`。
16. **多实例实际出口撞 IP（V6）**：不同代理凭据/随机 `per_run` session 仍可能被供应商映射到同一出口 IP；静态预检无法预知，只能由 §5.6 活动登记在打开 Chrome 前按实际 `initial_egress_ip` 拦截后到者（停 Relay、无 Chrome、退出 1、告警、不自动重试）。用户需为被拒实例更换代理会话/凭据后重启；先到实例不受影响。运行中 IP 变化由各自 EgressMonitor 独立熔断。
17. **多实例资源开销与人工验证（V6）**：N 个实例 ≈ N 份 Chrome 进程/内存/窗口与 N 个 caffeinate；启用数无硬编码上限，实际由本机账号数、代理会话资源与内存决定。人工验证/置前按实例独立发生，操作者需按带实例 ID 的提醒逐个处理；不做“批量自动点击”或跨实例转发验证。
18. **活动登记目录与旧记录（V6）**：`~/.usvisa_v3/active/active.json` 损坏/权限不符 → 所有新实例登记 fail-closed 拒绝启动（不覆盖原文件，需人工检查修复/移走）；PID 复用通过 `process_create_time ±1s` 防误删；被 SIGKILL 的残留 claim 由下一次登记清理，不会永久阻塞。
19. **启动器异常终止（V6）**：启动器被 SIGKILL 时，子进程 stdin 管道关闭（EOF）触发各自安全保存/释放登记/退出 2；若子进程也被强杀，状态已 fsync（意图不丢）、flock 由内核释放、活动登记由下一次 PID 清理；启动器不提供自动拉起/自动重启，需用户重新执行命令。
20. **停用条目与后续启用（V6）**：`enabled:false` 条目不做配置/凭据/探针校验（可能已过期或不完整）；改为 `enabled:true` 后必须重新通过完整预检，任一失败仍 fail-all 不启动任何实例。探针归档按实例工作目录与账号指纹隔离，不能跨实例复用。
21. **放号条件补刷与唯一额度（V7）**：“可用放号数据”统一按新文档可读且跨全部日期/时段至少 1 个可选“日期+时段”（忽略筛选、要求 post==target）判定；有槽位但全被筛选排除不补刷；被拦截/限流/领馆不符/结构错误/挑战/已有提交意图不自动补刷。每窗口最多 2 次日历/领馆切换导航（T 1 次 + 额外 1 次 `release_retry`/`late_recovered` 二选一），任何 `used` 先 fsync 再导航；补刷结果返回已出窗口按失败处理；磁盘写失败 `release_state_io_error` 暂停不导航。用户若观察到 T 零数据但补刷仍失败，按暂停提示人工核对，不手工补刷过期窗口。
22. **启动调度依赖本机墙钟与休眠（V7）**：`before_release` 只用本机墙钟决定“何时启动资源”，本机钟漂移/手动改时/系统休眠可能早启动或晚启动；到点后仍须完整自检、Relay 两次出口采样与 HTTPS `Date` 校时，T 调度只用 Relay 校时后的 `now_lb`，绝不因本机钟提前触发。晚于目标窗口按普通首次启动/已过窗口规则记 missed 强提醒、不事后补刷；等待中休眠唤醒后按本机墙钟判断是否到点，唤醒时已过窗口则由 Relay 校时判定 missed。用户应预留 `N` 与代理会话预算余量，等待期间不要手动休眠；等待中可 `exit`/Ctrl+C 安全停止。
23. **只读状态台范围与隐私（V7）**：状态台仅本机终端/回环 HTTP，供本机浏览器打开，**不提供手机/局域网/远程访问**（用户原提问“手机端是否可看”→ 本版本明确不提供移动端/远程入口，避免把本机状态暴露到网络，也不作为控制面）。状态台只读文件与 PID 信息、不获取锁/不写任何文件/不通知/不控制 worker；终端命令仍只经启动器 stdin。状态文件脱敏白名单（无 `members` 明文，仅 `member_count`）；状态台不读实例 config/secrets。某实例状态文件缺失/损坏/权限拒绝仅降级该实例显示，不影响其他实例。
24. **状态心跳与最终状态（V7）**：worker 完成 done 检查与 flock 后即建运行目录并启 1 秒心跳，`SCHEDULED_WAIT`/页面加载/人工等待/暂停期间心跳不停；`status.json` 原子写 `fsync=False`，崩溃后最多落后约 1 秒；任何正常/异常退出路径调用 `finalize()` 写最终状态（退出码 0/1/2/130、原因、失败阶段），`finally` 兜底；被 SIGKILL 或状态写失败无法 finalize 时由状态台按 PID 死亡/创建时间不符/心跳 >5s 判失联/异常退出并保留最后状态，人工以终端/日志为准。done 实例再次启动不建运行目录，状态台沿用上次 `DONE`。

---

## 21. 实现顺序（建议里程碑）

**增量交付原则（修 RC1-09）**：先交付**阶段 A 最小可用守候环**——单领馆 + 显式路线 + P-4 模板校准 + 代理/出口/登录/快速读页/意图 fsync/只读核对/恢复核对（里程碑 1~5 中与单领馆共享部分），先用离线模拟站与人工验收跑通；**阶段 B 按探针门槛逐项增量启用**：P-3 `full_reload` 双领馆（里程碑 4）、P-2 + 用户确认公式后的改签（里程碑 5/6）、RouteTracker generic P-4 校准升级（里程碑 4）、双领馆+改签组合（P-2 `supports_post_switch`）。每个增量不得删除任何硬约束或降低 fail-closed 标准（固定代理/人工验证/意图 fsync/结果不明只读核对/探针门槛）；阶段 A 未启用项必须由配置校验拒绝或安全暂停，不得半成品放行。

1. **基础骨架**：`paths/config/probes/redact/evidence/state/status/clock/locks/power` + 单测（含配置校验全项、P-3 观察字段、P-4 portal_templates/route 字段、时钟慢样本、caffeinate 本机无网测试、`release_state.json` 原子写/损坏测试）。
2. **代理链路**：`proxy/relay/egress/browser/gates` + `Page.get`/`wait_after_action` 新文档身份校验 + `Page.real_click` + 不可变快照 + 出口/租约锁测试 + 首屏分类矩阵。
3. **登录**：`login.js/login.py/manual/alerts/input_port` + 真实 JS mock 站点（含 `test_origin` 来源守卫）登录/KBA/OTP/公开首页测试 + Python 条款 `TermsState`+`real_click` 测试 + 静态红线。
4. **日历与守候**：`calendar.js` 移植与扩展（含 `appointment_status` P-4 校准、确认 `post`/`route`、`open_confirmation(selector)`、高亮）、`route.py` RouteTracker、`filter` 多日期状态机、`releases/scheduler/budget`（release_state 持久化、fresh/resume 区分、多 missed）+ FakeClock 全时序/重启测试 + 真实 JS 日历测试。
5. **提交与恢复**：`booker`（10s 本地预算/60s 核对起点、意图、route 严格校验、`PRE_CLICK_SAFE_KINDS` 含 access/payment_gate、恢复检查 P-4 正模板+selector、既有预约核对）、崩溃恢复测试、`state.json` 副本与 fsync 边界测试。
6. **改签**：`reschedule.py` + `ProbeConfiguredAdapter` + `VerifyResult` 非破坏/重选 + 统一结果评估 + FakeAdapter 测试（含恢复路径与最高告警）；真实适配器等 P-2。
7. **收尾与人工验证**：`main_loop` 全状态串联、夜间延迟汇总、睡眠检测、文件权限/清理、`docs/manual-verification-log.md` 模板（含 V3 双领馆/route/P-4/release_state/条款验收项）与人工低频验收清单。
8. **多实例并发（V6，阶段 C）**：在不改动单实例状态机的前提下新增 `instances.py/launcher.py/registry.py`、`cli.py` 三模式入口、`paths.py` 每实例目录、`input_port.py` worker 命令与 EOF、`status/events/alerts/evidence` 的 `instance_id` 与按实例前缀；完成 §19.2 #29~#34 全部离线测试（含临时目录真实 flock/活动登记冲突/过期清理/启动器命令路由/信号广播/退出码聚合/隔离）与 `--instances` 真实子进程预检失败场景；同步人工验收模板 §8（多实例并发）并由用户人工低频验证。阶段 C 不新增任何自动解决验证码/CF/换 IP/跨实例回退能力，不降低 fail-closed。
9. **V4 增强（V7，阶段 D）**：在既有单实例状态机内扩展 `release_state`/调度（`release_no_data`、可用数据分类、`release_retry` 单次补刷、与 `late_recovered` 互斥共享额外额度、`mark_window_failed` 不清成功标志、崩溃/重启分支、`planned_release` 晚到 missed）、`config.py` 第 14 项启动调度校验与 `main_loop` 第 3a/3b 步 `StatusPublisher` + `SCHEDULED_WAIT`（不启资源/不耗会话/本机墙钟仅唤醒/晚到规则）、`releases.next_release_for_start`；新增只读 `status_board.py` 与 `cli.py status` 子命令（`--instances/--workdir/--watch/--port/--active-dir`，回环 HTTP GET/HEAD 只读）；更新 `alerts/status/events/evidence` 字段与标题 V4；完成 §19.2 #35~#42 全部离线/本机无网测试与 §19.3 V7 静态检查，同步人工验收模板 §4/§10（条件补刷、共享额度、启动等待、状态台）并由用户在真实代理通道低频验收。不新增任何自动过验证码/CF/换 IP/远程控制/手机端/局域网能力。

---

*本文为技术方案 V7（V4 增强：放号窗口 T 刷新无可用数据时条件补刷 1 次、与人工恢复 `late_recovered` 共用每窗口唯一额外导航额度；每实例启动调度 `start_mode=immediate|before_release` + `SCHEDULED_WAIT` 不启资源/不耗代理会话；本机只读状态台（终端 `--watch` + 可选 `127.0.0.1` 只读页面）与 worker 独立 1 秒心跳/最终状态；V6 多实例并发与 V5 全部安全约束保持不变；V1→V6 历史快照见 `docs/versions/`）；对应需求 V4；所有对真实官网/代理的行为仅由用户按 §15/§19 探针与人工验收执行，程序与测试均不得自动访问真实站点。*
