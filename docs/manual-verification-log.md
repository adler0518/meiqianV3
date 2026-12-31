# 人工验收记录模板（V4，对应需求 V4 / 技术方案 V7）

> 用途：记录必须由用户在真实环境/真实官网/真实代理上执行的人工验证；程序与自动化测试不得代填。真实官网与代理操作由操作人执行，研发/助手只观察结果并调整程序。
> 每次记录前请确认：使用代理通道（禁止直连/家庭 IP）、只按低频人工操作、不记录密码/安全答案/OTP/代理密码原文。
> 记录文件建议保存为 `docs/manual-verification-log-<YYYYMMDD>.md`（本文件仅为模板）。

## 0. 环境与版本

| 项 | 值 |
| --- | --- |
| 日期/时间（北京时间） | |
| V4 代码版本/commit | |
| macOS 版本 | |
| Chrome 版本 | |
| 总配置 `instances.json`（版本、启用实例 ID 列表；不写凭据） | |
| 每实例 config 关键项（按实例 ID 记：`posts`/`profile_mode`/`reschedule.enabled`/`start_mode`/`start_before_release_minutes`/`lifetime_minutes`/`max_session_minutes`） | |
| 每实例工作目录（ID → 路径；默认 `<master_dir>/instances/<id>/`） | |
| 活动登记目录（默认 `~/.usvisa_v3/active/` 或 `--active-dir`） | |
| 代理通道（供应商/入口；不写密码） | |
| 代理会话参数（session/country/lifetime_minutes，不写密码） | |
| 探针归档（按实例分别记录） | 实例 ID：；P-1：□未做 □verified；P-2：□未做 □verified；P-3（含 `post_switch_mechanism`）：□未做 □verified；P-4（含 `portal_templates`）：□未做 □verified |
| 状态台运行方式（命令、终端 `--watch` / 回环端口、访问设备仅本机） | |
| 操作人 | |

## 1. 登录门槛（验收 #6 #7 #8 #10 #27）

| 场景 | 结果（通过/失败） | 证据目录 `runs/<ts>/` | 备注（不写敏感值） |
| --- | --- | --- | --- |
| 无验证无 OTP：自动填账密 → 条款真实点击 → 进入日历 | | | |
| 公开首页不被误判已登录，正确进入 SignIn | | | |
| Cloudflare 挑战：暂停 + 窗口置前 + 强提醒；人工完成后继续且不重放提交 | | | |
| atlasCaptcha：不自动打码/不自动填充；人工完成后继续 | | | |
| 邮箱 OTP：不自动点击发送/不自动输入；人工整步完成后继续 | | | |
| KBA 规范化精确匹配成功 | | | |
| KBA 多命中/未命中/被拒 → 暂停不重试；已有答案不同不覆盖 | | | |
| 登录掉线（纯登录表单）自动重试恰好 1 次；带验证/OTP 不自动重试 | | | |
| 条款勾选由 Python 状态机 + 真实点击分步驱动（每次 JS/点击 ≤5s，45s 等待按钮可用/60s 等待离页在 Python 侧计时；挑战/验证码/OTP 转人工，超时→`terms_failed` 暂停） | | | |
| 登录掉线重试：表单无验证码/OTP 且预填与配置一致 → 保留同值点击 1 次；预填冲突 → 暂停 `credential_mismatch` 不覆盖 | | | |
| 登录不可归类页面变化（点击前的 `access` 但非登录/挑战/网络）→ 暂停 `page_changed_before_submit` | | | |
| P-4 `portal_templates.no_appointment_positive`：无预约/空状态/新预约入口 selector + 可见文案类型（不写敏感值） | | | |
| P-4 `portal_templates.appointment_markers`：已有预约记录/确认入口/详情入口 selector + 文案类型 | | | |
| P-4 `portal_templates.unknown_containers`：应判 `indeterminate` 的 iframe/未知组件 selector | | | |
| P-4 `route_calibration.generic_calendar_route` / `generic_confirmation_route`（人工确认实际 interview/waiver） | | | |
| P-4 缺失模板时启动/首次守候显式提示；未校准 `no_appointment_positive` → 核对暂停 `existing_status_unclear`；generic 路线 → 命中前暂停 `route_unverified` | | | |
| P-4 `selection_redraw_ms`：选日期/选时段局部重绘耗时（用于核对 10 秒预算） | | | |

## 2. 首屏与出口（验收 #1 #2 #3 #5）

| 场景 | 结果 | 证据目录 | 备注 |
| --- | --- | --- | --- |
| 首屏 `ready`：进入登录 | | | |
| 首屏 `challenge`：置前 + 强提醒，人工完成后继续 | | | |
| 首屏 `blocked`（如 Error 1015/1020）：关窗 + `relay.stop()` + 通知 + 退出 | | | |
| 首屏首次加载上限 30 秒：加载/过墙慢时等到上限；明确错误页（blocked/network_error）立即失败；网络错误/超时：关窗 + `relay.stop()` + 通知 + 退出（不重试） | | | |
| 启动出口两次采样、`initial_egress_ip`、60s 采样、status 时间字段 | | | |
| 人工断网/换出口模拟：≤85s 判 stale/IP 变化 → 立即 `relay.stop()` + 暂停 | | | |
| 系统睡眠/唤醒（合盖或 `pmset sleepnow`）：检测后 `relay.stop()` + 暂停 | | | |
| 时钟仅经同一代理 HTTPS `Date`：偏移 >2s 仅提示记录；两次无可用 `Date` 自检失败退出（无 sntp/UDP 出站） | | | |
| caffeinate 断言（`pmset -g assertions` 可见；杀 caffeinate 后 60s 内暂停） | | | |

## 3. 既有预约 / 崩溃恢复 / 单实例（验收 #21 #22 #23 #24）

| 场景 | 结果 | 证据目录 | 备注 |
| --- | --- | --- | --- |
| 非改签：官网无预约 → 正常守候 | | | |
| 非改签：官网已有预约与 `official_booking` 一致 → done 退出 | | | |
| 非改签：已完成实例再次启动 → 提示已完成直接退出，不新建运行目录，沿用上次 `DONE` | | | |
| 非改签：官网确认页/预约来源不明 → 暂停，不提交不取消 | | | |
| 非改签：P-4 未校准空状态 / 未知模板 / iframe → `indeterminate` → 暂停 `existing_status_unclear`（不当作无预约） | | | |
| 非改签：既有预约确认入口经稳定 selector（`data-usvisa-v3-status-link`）打开；selector 失效时统一正则回退 | | | |
| 非改签：已核实路径与确认页路线不一致 → 暂停 `confirmation_mismatch`；确认页路线未核实/缺失 → 暂停 `unverified_confirmation` | | | |
| 选日期后、写意图前强杀 → 重启重新筛选，不直接点提交 | | | |
| 写意图后/提交后强杀 → 重启只读核对；匹配意图成功收尾，不明则暂停 | | | |
| Ctrl+C 后 `state.json` 保留 `pending_intent` 与最终状态副本 | | | |
| 同一实例双开启动：第二个进程被本实例 flock 拒绝（跨实例并发见 §8） | | | |
| 残留自有 Chrome / `SingletonLock`：启动清理或拒绝并提示 | | | |

## 4. 守候节奏、放号窗口与条件补刷（验收 #11 #12 #14 #15 #16 #17 #18 #35 #36）

| 场景 | 结果 | 证据目录 | 备注 |
| --- | --- | --- | --- |
| T-15 就位检查：未就绪 → 人工门强提醒且含距放号剩余时间 | | | |
| T-5 预热刷新恰好 1 次；T 放号刷新恰好 1 次（不早于 T，最坏延迟 ≤3s 即 `2×uncertainty`；窗口结束最多多读 ≤3s） | | | |
| T 刷新拿到可用数据（可读 `calendar/empty` + post 正确 + ≥1 可选日期/时段，即使全被筛选排除）→ `release_ok=true` 进快速读页，不补刷 | | | |
| T 刷新可读但整页零可选日期/时段 → `release_no_data=true`（不置 failed）→ 窗口内自动补刷 1 次 | | | |
| T 刷新可重试加载失败（超时/网络错误/站点错误/无法识别/空白/加载中/未观察新文档）→ `release_no_data=true` → 窗口内自动补刷 1 次 | | | |
| 自动补刷前先 fsync `release_retry_used=true`；仅 1 次 `page.get(CALENDAR_URL)`（新文档校验，deadline 在窗口内，固定 target，不 `open_calendar`/`select_post`/切换领馆） | | | |
| 自动补刷成功（可读 + post 正确 + ≥1 可选日期/时段 + 仍在窗口）→ `release_retry_ok=true` 进快速读页 | | | |
| 自动补刷可读零数据/失败/超时/被拦截/出窗口 → `release_retry_failed=true` 暂停 `release_retry_failed`，本窗口不再刷新 | | | |
| 自动补刷遇领馆不符 → `release_retry_failed=true` + 暂停 `post_mismatch` | | | |
| T 刷新遇 Access Denied/401/403/429/限流/明确拦截 → `release_failed=true` 暂停 `release_refresh_failed`，不自动补刷 | | | |
| T 刷新或补刷遇挑战/验证码/OTP → `MANUAL_WAIT`（不记 no_data/failed，`used` 保持 true）；人工完成后只读检查当前页：可用数据→对应 ok 进快速读页（0 额外导航）；零数据→对应 failed 暂停；post 不符→`post_mismatch`；不可读→`window_action_outcome_uncertain` | | | |
| 剩余窗口 <5 秒 → 不补刷、不导航，`release_failed=true` 暂停 `release_refresh_failed` | | | |
| 补刷/人工恢复额度写盘失败（模拟磁盘写失败）→ `release_state_io_error` 暂停，0 导航 | | | |
| 窗口内 `0.2~0.5s` 本地读页，无额外 `page.get` | | | |
| 窗口内进入 `READY_CHECK` 且页面为 home/非日历：0 次 `select_post`/`open_calendar`，只读后交窗口导航（`release_refresh`/`release_retry`/`late_recovered`） | | | |
| 窗口内恢复且页面为 home/非日历：不执行 `open_calendar`；每窗口日历/切换类页面导航合计 ≤2 次（T 刷新 1 次 + 额外 1 次，二选一），其他路径 0 次 | | | |
| T+30s 后下一次普通刷新约为 `T+30s+5min±30s`；临近 T-5 自动顺延预热 | | | |
| 人工验证跨入窗口（T-2 暂停、T+10 恢复，未 attempted）→ `late_recovered` 恰好 1 次；成功需可读 + post 正确 + 可用数据；可读零数据 → `late_recovered_failed` 暂停 | | | |
| 放号刷新成功后进程内人工恢复（额外额度未用）→ `late_recovered` 恰好 1 次；重启/其他恢复 → 0 导航 `fast_read` | | | |
| 已自动补刷（`release_retry_used=true`）后人工恢复 → 不得再 `late_recovered`，仅只读确认成功页进快速读页（0 导航），否则按已失败/未决规则暂停 | | | |
| `late_recovered` 失败 → 单次暂停，本 release 不再刷新；`late_recovered` 成功标志永久保留不被后续失败清除 | | | |
| 暂停跨过整个窗口 → `missed_release_at` 强提醒，0 次补刷；多窗口逐条 fsync 事件 + 汇总 1 条提醒 | | | |
| 命中高亮/顶部提示条（`pointer-events:none`）、日历重渲染后自动重贴 | | | |
| 命中后选中→提交 ≤10 秒（覆盖选日期/选时段两次局部重绘）；写意图前超时安全放弃不点击、窗口内可重试 | | | |
| 最早日期只有偏好外时段/名额不足/当天已过 → 跳过到次早日期命中 | | | |
| 双领馆 P-3 门槛：`post_switch_mechanism="full_reload"`；`partial`/缺失时配置校验拒绝双领馆 | | | |
| 双领馆：无临近按周期轮转；T-15 固定到下一领馆并完成切换（若需） | | | |
| 双领馆：快速读页窗口内不切换领馆；补刷/`late_recovered` 仅在已固定 target 上 `page.get` 1 次，领馆不符即暂停 `post_mismatch` | | | |
| 窗口内除 T 刷新 1 次与额外 1 次（`release_retry`/`late_recovered` 二选一）外，`select_post`/`open_calendar`/其余 `page.get` 均为 0（`Window_Nav_Budget_At_Most_Two` 人工观察日志） | | | |
| 双领馆：切换间隔不足记录 `switch_deferred_for_interval`；时钟偏差导致最早允许时点晚于 T-5 → 暂停 `post_switch_interval_blocked` | | | |
| `release_refresh` 成功后同窗口重启 → 只读校验可读且 post 正确 → `fast_read`，0 次导航（不二次刷新）；页面不可读/非日历 → 0 导航暂停 `window_action_outcome_uncertain` | | | |
| `release_refresh` 失败后重启 → 仍暂停 `release_refresh_failed`，0 次导航 | | | |
| `release_retry_failed` 后重启/人工恢复 → 仍暂停 `release_retry_failed`，0 次导航 | | | |
| `release_retry_ok` 后同窗口重启 → `fast_read`，0 导航 | | | |
| `release_retry_used=true` 但 ok/failed 未落盘（强杀/崩溃）→ 重启暂停 `window_action_outcome_uncertain`，0 导航 | | | |
| `late_recovered_failed` 后重启/崩溃 → 0 次二次导航；`late_recovered_used=true` 无结果重启 → `window_action_outcome_uncertain`，0 导航 | | | |
| 补刷/人工恢复均在导航前持久化 `used`；`release_retry_used` 与 `late_recovered_used` 互斥；绝无第三次窗口导航 | | | |
| `fresh_start` 落入窗口 → 不记 late，未 attempted 走 1 次 `release_refresh`（失败/零数据按补刷规则） | | | |
| 暂停跨多个 release 窗口 → 每个窗口各 fsync `release_missed` 事件，汇总一条 strong 提醒，`missed_releases` 列全部，按最后 `max(r.end)` 重锚，0 次补刷 | | | |
| generic 日历/P-4 路线校准：未核实 → 命中前暂停 `route_unverified` 不写意图；已核实确认页路线不符 → `confirmation_mismatch` | | | |
| generic 首次未校准落盘 → 补做 P-4 `generic_calendar_route` 后重启 → 下一次 generic 样本升级 `verified=True`（不删 `state.route_state`）；已有显式 route 不被 P-4 覆盖，冲突则暂停 `route_mismatch` | | | |
| 命中后选中→意图 fsync→提交→只读核对→成功证据→done 彻底停机 | | | |

## 5. 异常与夜间（验收 #13 #20）

| 场景 | 结果 | 证据目录 | 备注 |
| --- | --- | --- | --- |
| 刷新网络错误/超时单次 → 暂停，不自动重试（唯一例外：放号窗口 T 刷新无可用数据时按 §4 单次 `release_retry`） | | | |
| Access Denied/401/403/429/1015 → 暂停不刷新 | | | |
| 页面改版 60s 无法识别 → 暂停 + 截图/页面文本证据 | | | |
| 提交结果不明 → 只读核对 ≤60s → `unverified_confirmation`/`submission_unclear` 暂停不判成功 | | | |
| 预算到期（非放号窗口）→ 停机提醒；窗口相交 → 完成窗口后停；硬上限先到即停 | | | |
| 夜间：无普通刷新、无通知声音；Relay + 60s 出口采样仍运行 | | | |
| 夜间出口熔断：`relay.stop()` + 保持进程到 07:00 汇总 `critical` 告警 | | | |
| 夜间配置含夜间放号 → 配置校验拒绝 | | | |

## 6. 改签（仅在 `probes/P-2.json` 通过且用户确认后执行；验收 #25 #26）

| 场景 | 结果 | 证据目录 | 备注 |
| --- | --- | --- | --- |
| 未归档 P-2 / 手填布尔 → 配置校验拒绝改签 | | | |
| P-2 `observations.adapter` 缺字段 → 拒绝改签 | | | |
| `min_advance_days` 公式已由用户冻结确认（记录确认日期/口径）；未确认时保持 `reschedule.enabled=false`，不启用改签 | | | |
| 改签筛选 `new_date <= current_date - min_advance_days` | | | |
| 选中后、写意图前官网当前预约变化 → 不写意图暂停 | | | |
| 改签提交前 `verify_current` 返回 `navigated=true` 或选中态丢失 → 重新打开入口选中日期/时段并两次只读确认选中态后才写意图；`ok=false/None` → 暂停 `reschedule_current_changed` | | | |
| 双源（config vs state）字段不一致 → 暂停不静默回滚 | | | |
| 成功：新确认全字段匹配 + 旧 reference 消失 → 同事务扣减次数 done | | | |
| 旧 reference 仍在 → 暂停（不自动取消） | | | |
| 旧 reference 消失 + 新预约未确认/不匹配 → 最高级 critical 告警，停止自动操作 | | | |
| 重启后 RECOVERY 走统一 `evaluate_reschedule_outcome` 判定 | | | |

## 7. 夜间与手动操作备注

- 备注（异常现象、截图路径、后续调整）：

## 8. 多实例并发（验收 #29 #30 #31 #32 #33 #34 #42）

> 说明：默认每实例证据目录为 `instances/<id>/runs/<ts>/`；所有验证必须经各实例自己的固定代理（禁止直连/家庭 IP），不得为验收使用家庭宽带。记录只写实例 ID/路径/脱敏结果，不写密码、答案、OTP、代理凭据或明文姓名。

| 场景 | 结果（通过/失败） | 证据目录 `instances/<id>/runs/<ts>/` | 备注（不写敏感值） |
| --- | --- | --- | --- |
| 启用 N 条（如 2 条）→ 启动恰好 N 个独立 worker 子进程；`enabled: false` 条目不校验、不启动 | | | |
| 启用 0 条，或任一启用实例配置/探针门槛/启动调度校验不合法 → 全部不启动并退出 1，无部分实例、无 Chrome/Relay | | | |
| 静态互斥（实例 ID）：重复 `id` → 预检拒绝，0 个子进程，无 Chrome/Relay | | | |
| 静态互斥（账号/成员）：相同预约站账号指纹，或申请人成员集合有任意交集 → 预检拒绝 | | | |
| 静态互斥（代理/目录/文件）：同一固定代理 session（server+user+sid）、相同 `PROXY_EXPECTED_IP`、相同工作目录真实路径、共用 config/secrets 文件任一 → 预检拒绝 | | | |
| 运行期互斥（实际出口 IP）：两实例用不同代理凭据/session 但实际出口采样到同一 IP（含 `per_run` 随机撞 IP）→ 后完成采样实例在打开 Chrome/SignIn 前 `relay.stop()`、退出 1、带实例 ID strong 告警；先到者不受影响 | | | |
| 混合调度隔离：实例 A `immediate` 正常运行，实例 B `before_release` 处于 `SCHEDULED_WAIT`（不登记、不占出口/预算、状态台显示预算未开始）；A 暂停/退出/成功不影响 B 继续等待与到点启动 | | | |
| 残留活动登记清理：强杀实例留下 `active.json` 记录 → 重启/另一实例登记按 PID 存活 + 进程创建时间清理，PID 复用不误判；登记目录不可读/锁失败/写入失败 → fail-closed 不打开 Chrome | | | |
| 隔离（成功/暂停/熔断）：实例 A 成功 `done` 停机后 B 继续守候并可独立成功；A 暂停、熔断、出口异常停自身 Relay、关闭自身 Chrome 或退出，B 不受影响 | | | |
| 隔离（工作区与证据）：各实例 state/status/evidence/run.log/告警身份位于各自工作目录，互不混用；证据与 `instance_id` 一致 | | | |
| 告警/日志/状态带实例 ID：通知标题含 `[<id>]`（单实例为 `[default]`），status/events/run.log 含 `instance_id` | | | |
| 终端命令定向：`<id> ack` 只确认指定实例；`<id> recheck` 仅该实例 `ENTER_RECHECK` 生效；`<id> start` 仅该实例 `WAITING_START` 生效；`<id> exit` 仅该实例安全保存退出（退出码 2，`SCHEDULED_WAIT` 中同样生效） | | | |
| `ack all` 与非法输入：`ack all` 向全部存活实例确认且不恢复自动操作/不跳人工门；未知 ID/命令只提示用法；向已退出实例写命令不崩溃 | | | |
| 多实例人工验证：各实例独立出现 challenge/OTP/ENTER_RECHECK/WAITING_START 时逐个处理，互不重放、不跨实例点击；夜间仍不出声/不发通知 | | | |
| 信号与 EOF：Ctrl+C/SIGINT 转发全部存活实例安全保存退出（30 秒宽限后升级），启动器退出 130（等待中实例仅写最终状态）；启动器 stdin EOF 广播关闭 worker stdin 使各实例安全停止 | | | |
| 退出码聚合：任一 worker 退出 1 → 启动器 1；否则任一 2 → 2；否则 0；`--worker` 收到 `exit`/SIGINT/SIGTERM/EOF 安全退出 2（已 done 为 0，失败为 1） | | | |
| 每实例路径与探针：probes/state/evidence/锁/Chrome profile 均在各自工作目录；探针只接受与当前实例 `account_fingerprint` 匹配的归档，不跨实例复用 | | | |
| 单实例兼容：`--config/--secrets`（无 `--instances`）行为不变，实例 ID 为 `default`，同样纳入活动登记与跨实例互斥；状态台 `status --workdir` 显示 `default` | | | |
| 活动登记隐私/权限：`active.json` 仅含实例 ID、PID+进程创建时间、账号/成员/session 哈希指纹、实际出口 IP、工作目录真实路径、时间戳；无密码/安全答案/OTP/代理基础或拼接密码/明文姓名；目录 700、文件 600 | | | |
| 活动登记释放/跨进程：正常/异常退出与 Ctrl+C 后 `finally` 释放自身记录；同一系统用户不同总配置进程同样互斥；`--active-dir` 仅测试隔离、环境变量不能覆盖 | | | |
| 脱敏：静态预检错误只列实例 ID/字段名/文件路径，不展开 config/secrets 值；告警、日志、状态、证据均无敏感值 | | | |

## 9. 启动调度与只读状态台（验收 #37 #38 #39 #40 #41）

> 说明：启动调度验证使用真实或临时配置；状态台验证只在本机终端/本机浏览器进行，不开放局域网/远程/手机。所有真实代理/官网操作仍由操作人执行。

### 9.1 配置校验（#38）

| 场景 | 结果（通过/失败） | 证据/命令输出摘要 | 备注 |
| --- | --- | --- | --- |
| 默认缺省 `start_mode=immediate`，未配置 N → 校验通过并立即启动资源 | | | |
| `start_mode` 非法值 → 配置校验拒绝（退出 1，不打开浏览器） | | | |
| `before_release` 但 N 缺失/布尔/小数 → 拒绝 | | | |
| `before_release` N < `warmup_minutes + 1` → 拒绝 | | | |
| `immediate` 同时设置 N → 拒绝 | | | |
| 预算公式边界：`N×60 + release_window_seconds + 60 + 120 <= min(max_session_minutes×60, (lifetime_minutes-5)×60)`，刚好相等通过、超 1 秒拒绝 | | | |
| 30 分钟代理示例 `lifetime_minutes=30`、`max_session_minutes=25`：N=15 通过、N=21 通过、N=22 拒绝、N=5 拒绝 | | | |
| `lifetime_minutes` <6 或 >180、`max_session_minutes` 超范围、或配置仍在用旧字段名 `lifetime` → 拒绝并提示 | | | |
| `max_session_minutes` 缺省推导 <1 且未显式指定 → 拒绝；显式合法值 → 通过 | | | |
| 多实例任一启用实例的启动调度校验失败 → 全部不启动、0 子进程、无 Chrome/Relay | | | |

### 9.2 `SCHEDULED_WAIT` 行为（#37）

| 场景 | 结果 | 证据目录 | 备注 |
| --- | --- | --- | --- |
| `before_release` 且本机墙钟早于下一个放号 `T-N` → worker 进入 `SCHEDULED_WAIT`；status 初始即存在且显示目标放号/计划启动时间/倒计时 | | | |
| 等待期间不启动 Relay/Chrome/caffeinate、不做出口采样、不写活动登记、不锁 profile、不消耗代理会话；`active.json` 无该实例记录；进程/端口/子进程清单无新增；状态台预算显示“未开始” | | | |
| 等待期间 `status.json` 心跳约 1 秒更新（即使主线程等待/系统负载高）；`SCHEDULED_WAIT` 状态字段 `relay_alive=false`/`chrome_running=false`/预算字段为 null | | | |
| 到点 `T-N`（或启动时已晚于 `T-N`）→ 记录 `scheduled_wait_end`，才完整执行自检、两次出口采样、Relay HTTPS `Date` 校时、活动登记、首屏与登录 | | | |
| 到点后 T-15/T-5/T 调度仍只用 Relay 校时后的时间；故意让本机墙钟偏离 ±>2s，观察放号刷新不因本机钟提前/推迟触发（偏移仅记录） | | | |
| 模拟休眠/本机钟晚醒使唤醒落在放号窗口内 → 按普通 fresh start 处理：1 次 T 刷新 + 条件补刷最多 1 次 | | | |
| 模拟休眠/本机钟晚醒使唤醒晚于窗口结束 → 记 `missed_release_at` 强提醒，0 次事后补刷，按普通节奏继续 | | | |
| 等待中 `exit` / 启动器 Ctrl+C / SIGINT / SIGTERM / stdin EOF → 仅写最终状态 `STOPPED`（退出码 2；单实例 Ctrl+C 130）安全退出，无资源清理遗留 | | | |
| 等待中 `ack`/`recheck`/`start` 命令 → 忽略，不改变等待状态，不触发业务动作 | | | |
| `start_mode=before_release` 且 `manual_start=true` 并存 → 到点自检登录后进入 `WAITING_START` 等待人工 `start`，两个状态互不混淆 | | | |
| `start_mode=immediate` → 不进入 `SCHEDULED_WAIT`，立即自检并启动资源 | | | |

### 9.3 只读状态台显示与生命周期（#39）

| 场景 | 结果 | 证据/截图摘要 | 备注 |
| --- | --- | --- | --- |
| `python -m usvisa_v3 status --instances <instances.json> [--watch]` 列出各启用实例：ID、总状态、下一步、倒计时、Chrome/Relay 存活、出口新鲜度、预算、待人工原因/等待时长、`pending_intent`、目标领馆/下次放号、失败阶段/退出码/最近错误、证据目录 | | | |
| 状态覆盖：计划等待启动（`SCHEDULED_WAIT`）、启动自检、首屏、登录、正常守候、放号窗口找号、等待手动 `start`、需要人工（`MANUAL_WAIT`）、已暂停、已成功（`DONE`）、启动失败、异常退出、已安全退出、失联/心跳停滞 | | | |
| 等待中显示预算未开始；运行中显示预算到期/剩余；Chrome 拉起后 `chrome_pid`/`chrome_running=true`，Relay 存活状态正确，退出后为 false | | | |
| worker 在进入 `SCHEDULED_WAIT` 前即创建 `runs/<ts>/status.json` 并显示初始状态；页面加载/人工等待/暂停阻塞时心跳仍约 1 秒更新 | | | |
| 所有退出路径写最终状态：自检失败、首屏失败、登记冲突、`PAUSED` 退出、`DONE`、预算到期、`exit`/EOF/SIGINT、未捕获异常 | | | |
| 强杀 worker（SIGKILL，无法写最终状态）→ 状态台按 PID 死亡/心跳 >5s 显示失联/异常退出并保留最后状态；重启后恢复显示 | | | |
| 模拟 PID 复用（进程存活但 `process_create_time` 与 status 不一致）→ 不误判存活，显示失联/已退出 | | | |
| 某实例 `status.json` 缺失/JSON 损坏/权限拒绝 → 该实例降级显示（未启动/状态不可读/失联），其他实例正常显示，状态台不退出/不崩溃 | | | |
| 状态台 `--watch` 约 1 秒刷新；单次模式输出后退 0；非法参数/端口/地址退 1 | | | |
| 单实例 `status --workdir <dir>` 显示 ID `default` | | | |
| 禁用条目（`enabled:false`）不出现在运行列表，不启动 | | | |

### 9.4 只读状态台安全边界与隐私（#40 #41）

| 场景 | 结果 | 证据/命令摘要 | 备注 |
| --- | --- | --- | --- |
| HTTP 仅绑定 `127.0.0.1`；不提供 `--host` 选项，输入 `0.0.0.0`/局域网 IP/非法端口 → 拒绝并退 1；局域网其他设备/手机无法访问 | | | |
| 仅 `GET`/`HEAD /` 与 `GET /api/status` 返回 200；`POST`/`PUT`/`DELETE`/`PATCH` 等返回 405；页面与接口无 `ack`/`recheck`/`start`/`exit` 控制按钮/路由/表单 | | | |
| 响应含 `Cache-Control: no-store`；HTML/CSS/JS 全部内嵌、无外部 URL/外链资源；浏览器断网/DevTools 网络面板确认无对外请求 | | | |
| 状态台不写任何业务/状态/证据/登记文件（运行前后目录内容/mtime 对比一致）、不获取 `run.lock`/`active.lock` 写锁、不触发 macOS 通知/声音（系统通知中心无新增）、不控制/不重启 worker | | | |
| 状态台不读取实例 `config.json`/`secrets.env` 内容；只读取总配置启用列表/工作目录、最新 `status.json`、`active.json`（只读）、PID 信息 | | | |
| 输出（终端/API/页面）无 `members` 明文姓名，仅显示 `member_count`；人工在源 status 注入/检查并确认无密码、安全答案、OTP、代理基础/拼接密码、页面表单值 | | | |
| 状态/证据目录 700、文件 600；状态台仅本机回环，不提供手机/远程/局域网入口；不替代实例告警与终端命令 | | | |
| 多实例状态台：分别显示每个启用实例且一实例死亡/错误/缺失不串到其他实例；多实例混合状态（等待/运行/暂停/成功/失联）同时正确 | | | |

## 10. 结论

- 操作人签名/日期：
