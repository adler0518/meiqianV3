# 技术方案 V3 Round 3 只读复审报告

> 审查对象：`docs/technical-design.md`（V3）
> 参照：`docs/reviews/technical-design-round-2.md`、`docs/reviews/technical-design-round-2-response.md`、`docs/requirements.md`、`docs/manual-verification-log.md`、`/Users/liuli/github/meiqian`（只读）
> 本轮只读，未修改技术方案、需求或 meiqian 文件；未访问真实官网/代理/家庭 IP。
> 结论日期：2026-12-30

## 一、总评

V3 对 Round 2 指出的方向性缺陷给出了实质性修复：`Page.get` 增加新文档身份校验与 `expect=signin` 的 `page_kind` 约束；窗口内删除了 `late_recovered` 的 `select_post`；`no_appointment` 改为 P-4 正面证据；窗口级 `release_state.json` 持久化与导航前 fsync 已落地；Relay 改为统一 `RLock + Condition`；条款流程改为 Python 状态机 + 真实点击；离线测试台增加 `test_origin` 守卫；`RouteTracker` 固化 route 且 `auto`/未核实不得判成功。多数 TD2 条目已关闭。

但 V3 仍有 **3 条 P1 内部矛盾**（动作/等待接口契约、generic route 的 P-4 校准状态机、窗口内 `open_calendar`/`select_post` 例外），会直接影响实现或破坏"窗口内至多 1 次导航、不切换领馆、核心流程可恢复"等不变量；另有 3 条 P2 需在实现前统一口径。因此尚不能进入实现。

## 二、TD2-01～TD2-19 关闭核对

| 编号 | 原级别 | V3 状态 | 依据与说明 |
| --- | --- | --- | --- |
| TD2-01 | P1 | **部分关闭** | §8.2 L592-607 已实现 nonce/timeOrigin/URL 新文档判据、旧 DOM 不进入 observe/inspect、`expect=signin` 只接受 `sign_in/signed_in` 或 `ready_other`。但 `wait_after_action` 契约与调用点冲突（TD3-01），"动作前 `_mark_document`"在现有调用顺序下无法成立。 |
| TD2-02 | P1 | **已关闭** | §10.2 L803-810、§10.7 L942-956 已删除窗口内 `select_post`；`late_recovered` 仅允许已固定 target 上 1 次 `page.get`，post 不符即暂停 `post_mismatch`；§19.2 #17 测试已改为断言不切换。窗口内 `open_calendar` 残留见 TD3-03。 |
| TD2-03 | P1 | **已关闭** | §12.5 L1188-1201：`no_appointment` 必须同时满足 P-4 `no_appointment_positive` 非空并命中、上下文成立、无矛盾证据、连续两次 1s 一致；未校准/未知模板/iframe/busy 一律 `indeterminate` 并暂停 `existing_status_unclear`；`recover_decide` 不再以缺失证据进入 WATCH。 |
| TD2-04 | P1 | **已关闭** | §4.3、§10.3 L813-821、§10.7 L940-958：窗口级 attempted/ok/failed/used 持久化，导航前 fsync；跨重启分支覆盖失败不重试、成功后 0 导航 fast_read、attempted 未落盘暂停、late 已用不二次；`missed_reported` 先 fsync。P2 置位措辞不一致见 TD3-04。 |
| TD2-05 | P1 | **已关闭** | §7.1 L430-496：`_lock=RLock`、`_cond=Condition(_lock)`；`_expire` 在 `with self._cond` 内 `wait`；到期锁内置 `_lease_expired=True` 后锁外 `stop()`；`_track`/`alive` 同锁保护；`stop()` 幂等。 |
| TD2-06 | P1 | **已关闭** | §9.1/§9.3：`login.js` 仅保留只读 `inspect_terms` 等短动作，删除 `submit_terms` 与 45/60s 等待；Python `TermsState` 逐项 `Page.real_click`，45s 等提交可用、60s 等离页在 Python 侧计时，挑战/验证码/OTP 转人工。确认入口点击矛盾另见 TD3-05（P2）。 |
| TD2-07 | P1 | **已关闭** | §9.1/§19.1/§19.3：生产 `calendar_payload`/`login_action` payload 不产出 `test_origin`；仅 loopback `127.0.0.1` 且规则显式携带同源 `test_origin` 放行；harness 注入并断言；静态测试覆盖生产 payload 无该键。 |
| TD2-08 | P1 | **部分关闭** | §11.1 `RouteTracker` 已在首份日历/空样本固化 route 并持久化；§12.2/§12.5 严格校验 `verified is True` 且 route 一致，`auto`/空回退不会判成功；确认页 generic 回填受 `route_verified` 限制。但 T-2 条 P-4 generic 校准条件自相矛盾且首次未校准后无法再校准（TD3-02）。 |
| TD2-09 | P2 | **已关闭** | §6.1 步骤 11、§10.3 L823-825、§10.7 L923-926：仅上次暂停/人工等待或进程内离开暂停才算 `resume_event`；`fresh_start` 落入窗口不记 `late_recovered`，未 attempted 走 1 次 `release_refresh`，已 ok 走 0 导航 fast_read。 |
| TD2-10 | P2 | **已关闭** | §12.5 L1203-1205：`has_confirmation_link` 的 `link_selector` 传入 `open_confirmation`，失效回退统一正则；`§19.2 #24` 有 `test_open_confirmation_selector_uses_link_selector`；等待契约问题归入 TD3-01/05。 |
| TD2-11 | P2 | **已关闭** | §12.1 `PRE_CLICK_SAFE_KINDS` 已含 `access`、`payment_gate`，仅明确结构化返回才清意图；`None`/异常/未知保留意图进入 VERIFYING；§19.2 #21 有对应测试。 |
| TD2-12 | P2 | **已关闭** | §10.3 L857-859 已明确 `release_refresh` 成功 fsync `release_ok=true, release_failed=false` 并立即进入 fast_read；失败置 failed 并单次暂停。P2 无条件清 `release_ok` 的措辞见 TD3-04。 |
| TD2-13 | P2 | **已关闭** | §13.1-§13.3：`verify_current -> VerifyResult(ok, navigated)` 默认非破坏；`navigated=true` 或选中态丢失时重新打开入口选日期/时段，两次只读确认后才写意图；`ok=false/None` 暂停 `reschedule_current_changed`。 |
| TD2-14 | P2 | **已关闭** | §9.3 L718-761：掉线重试仅在无验证/OTP/challenge/error_kind 且未重试过时调用 `fill_credentials`；预填一致保留同值，冲突 `mismatch` 暂停不覆盖。 |
| TD2-15 | P2 | **已关闭** | §7.1 已从 V3 Relay 删除 `set_upstream`；§19.3 静态扫描对 `usvisa_v3/**`（不含 tests）禁止定义与调用；不再有"保留方法/禁止标识符"冲突。 |
| TD2-16 | P2 | **已关闭** | §10.5 夜间为半开区间 `[23:00,24:00) ∪ [00:00,07:00)`，候选预热点 `C=[r.at-warmup, r.at]` 闭区间，`C∩N≠∅` 拒绝；§19.2 #13 含 07:00/06:55/23:00/22:30 拒绝与 07:05/22:55 通过边界测试。 |
| TD2-17 | P2 | **已关闭** | §5.2 配置校验强制 `poll_interval_seconds <= (ready_lead_minutes - warmup_minutes)*60`；§10.2 L800-801 在最早允许切换晚于 `r.at-warmup` 时暂停 `post_switch_interval_blocked`；§19.2 #17 有切换间隔测试。 |
| TD2-18 | P2 | **已关闭** | §10.7 L934-938 遍历所有已配置领馆的窗口，对与暂停区间相交且已结束的窗口逐一 fsync `missed_reported`/事件，汇总一条强提醒，`missed_releases` 列全部，按 `max(r.end)` 重锚，0 补刷；§19.2 #14 有跨多窗口测试。 |
| TD2-19 | P2 | **部分关闭** | §19 已同步多数新行为并移除 `test_late_recovered_switch_post` 等错误编码。仍缺：`wait_after_action` 单次动作/先标记后动作的契约断言、P-4 generic route 先未校准后校准重启测试、窗口内 `READY_CHECK`/`RECOVERY` 不 `open_calendar`/`select_post` 测试。 |

### Round 1 原 8 项部分关闭复核

| 编号 | 状态 | 说明 |
| --- | --- | --- |
| TD1-04 | 已补齐 | TD2-05 关闭锁/Condition；TD2-15 关闭 `set_upstream` 矛盾。 |
| TD1-05 | 部分补齐 | `Page.get` 新文档校验已完成；`wait_after_action` 动作/等待顺序仍有 TD3-01。 |
| TD1-06 | 已补齐 | 窗口内 `late_recovered` 不再 `select_post`；`READY_CHECK`/恢复期的窗口外动作约束仍见 TD3-03。 |
| TD1-10 | 已补齐 | `release_state` 持久化 + `fresh_start` 区分关闭 TD2-04/09。 |
| TD1-11 | 已补齐 | TD2-07 来源守卫关闭。 |
| TD1-17 | 已补齐 | 条款改为 Python 状态机 + 真点击，关闭 TD2-06。 |
| TD1-18 | 已补齐 | 正面空状态 + selector 消费关闭 TD2-03/10。 |
| TD1-28 | 已补齐 | 编号/草稿/`set_upstream`/清理语义已统一。 |

## 三、新发现问题

### TD3-01（P1）`wait_after_action` 是"执行动作并等待"还是"等待已执行动作"自相矛盾，`_mark_document` 时机不可实现

- **位置**：§8.2 L581-582、L609-612；§10.2 L798、L805；§12.5 L1203-1204。
- **问题**：
  - §8.2 把 `wait_after_action` 语义写成内部**调用 `inspect_calendar(action, rule, pick)`**：`select_post` 条明确"动作前先 `_mark_document()`；调用 `inspect_calendar(action, rule, pick)` → 执行与 Page.get 相同的新文档等待"；`open_confirmation` 条也写"点击前记录文档身份；点击后每 0.5s inspect…"。
  - 但所有调用点都是**先单独执行动作，再调用 `wait_after_action`**：§10.2 L798 "执行一次 `select_post` …；随后 `wait_after_action("select_post", ...)`"；L805 "`inspect_calendar("select_post", rule)` 设置领馆下拉并派发 change → `wait_after_action(...)`"；§12.5 L1203-1204 先 `inspect_calendar("open_confirmation", ...)` 返回 `clicked`，再调用 `Page.wait_after_action("open_confirmation", ...)`。
  - 后果：按 §8.2 实现会重复执行 `select_post`/点击（双 reload/双 click）；按调用点实现为"只等待"，则 `wait_after_action` 在动作之后才进入，无法在动作前 `_mark_document()`；若此时旧文档已开始/完成 reload，标记可能打在旧文档或新文档上，导致新文档判据错误（同 URL 重载等不到而 20s 超时 `post_switch_failed`，或把已变化的状态误判）。`open_confirmation` 还因此未统一"点击前记录身份"，且 §8.2 说只接受确认终态，实际 `challenge/blocked` 也可能来自旧页（虽然当前调用路径较少遇到）。
- **依据**：§8.2 L609-612 的"动作前先 `_mark_document()`；调用 `inspect_calendar(action)`"与 §10.2 L798/L805、§12.5 L1203-1204 的先后顺序直接冲突；TD2-01 要求新文档身份在导航前建立，否则同 URL/异步 `set_load_mode("none")` 无法可靠判定。
- **修改建议**：
  1. 二选一并全文统一。推荐拆成两个明确 API：`Page.begin_action(action, rule, pick, reloading)`（先 `_mark_document()`、校验选择器、执行一次动作并返回旧文档身份）与 `Page.wait_after_action(action, rule, old_identity, deadline)`（只等待，不再次调用 `inspect_calendar(action)`）；或让 `wait_after_action` 成为唯一的"标记→动作→等待"入口，并删除所有调用点的前置动作调用。无论哪种，`open_confirmation` 的点击必须在 `_mark_document()` 之后且只执行一次。
  2. 明确 `open_confirmation` 等待只接受确认页相关终态；`select_post` 等待必须核对新文档 + `post/group/route`；调用点统一写成"一次动作 + 一次 wait"。
  3. §19 增加 FakePage 断言：`select_post`/`open_confirmation` 动作调用次数各为 1；`_mark_document` 发生在动作之前；同 URL 重载与同文档内容切换各测一次。
- **验证建议**：`test_wait_after_select_post_marks_before_action_once`、`test_open_confirmation_clicked_once_marks_before_click`、`test_wait_after_action_does_not_reinvoke_action`。

### TD3-02（P1）`RouteTracker` 的 P-4 generic 路线校准条件自相矛盾，且首次未校准样本后永久无法校准

- **位置**：§11.1 L1020；§14.2 L1323；§20 #4。
- **问题**：规则 2 写"若尚未 `verified` → 记录 `observed_title_route=""`、`recorded_at` 若为空则写入；若 P-4 `generic_calendar_route ∈ {...}` 存在且 `route_state.recorded_at` 为空（首次样本）→ 置 `verified=True` …；否则保持 `auto`/`verified=False`"。
  1. 按字面顺序先"若为空则写入 `recorded_at`"，随后再判断 `recorded_at` 为空，条件永远为假——即使首次样本时 P-4 已校准，generic 日历也可能永远无法置 `verified=True`。
  2. 即使实现者把 P-4 判断提前：若用户首次运行尚未完成 P-4（P-4 不是启动硬门槛，§20 #4 明确），generic 日历样本会持久化 `recorded_at` 并保持 `auto/verified=False`，随后按 §14.2 "待 P-4 `route_calibration` … 核实后重启"，重启后 `recorded_at` 已非空，规则 2 不再允许校准，`route_unverified` 永久无法解除（除非人工删 `state.route_state`）。
  3. 这与 §14.2 L1323"待 P-4 route_calibration 或显式路径日历样本核实后重启"直接冲突；也导致 `test_route_p4_generic_calibration` 只能测首次带 P-4 的理想路径，无法覆盖先未校准后补 P-4 的真实流程。
- **修改建议**：
  1. 规则 2 拆成"校准优先"：若 `verified=False` 且无已观察到的显式相反 route（`observed_title_route==""`），只要 P-4 `generic_calendar_route` 合法，就置 `verified=True, source="p4_calibration"` 并写 `route_calibrated`；`recorded_at` 只做审计时间，不作为校准的前置门槛。仅当 P-4 不存在/非法时保持 `auto/verified=False` 并写 `route_unverified`。
  2. 允许后续补做 P-4 后重启升级，但必须拒绝覆盖已从显式样本固化的 route；若 `observed_title_route` 与 P-4 校准冲突则暂停 `route_mismatch`，不静默覆盖。
  3. 明确 `recorded_at` 仅在首次写入，更新时不刷新；`§14.2` 与 `§11.1` 文案一致。
- **验证建议**：`test_route_generic_p4_first_sample_calibrates`；`test_route_generic_uncalibrated_then_p4_restart_calibrates`；`test_route_explicit_route_not_overridden_by_p4`；`test_route_p4_conflict_pauses`。

### TD3-03（P1）窗口内禁止 `open_calendar`/`select_post` 的约束只在 §10.2/§10.3 成立，`READY_CHECK` 与 RECOVERY 仍可执行 `open_calendar`/切换

- **位置**：§10.2 L803；§10.4 L864-875（步骤 3、6）；§12.5 L1217；§10.7 L928-940。
- **问题**：
  - §10.2 要求窗口 `[r.at, r.end)` 内"绝不调用 `select_post`/`open_calendar`/任何切换领馆动作"，§10.7 也要求窗口内只由 1 次 `late_recovered`/`release_refresh` 导航。
  - 但 §10.4 `READY_CHECK` 触发条件包含"进入 WATCH 时一次"；其步骤 3 写"双领馆且 target 不同 → 按 §10.2 执行/安排 `select_post`"，步骤 6 写"页面为 home/非日历 → `open_calendar` 导航回日历（`page.get(...)`）"，并未排除当前正处于活跃窗口。fresh start 落入窗口、且恢复后页面为 home/非日历或当前领馆不是 target 时，会先发生 `select_post`/`open_calendar`，随后 §10.3 又因 `release_attempted=False` 发起 1 次 `release_refresh`，合计 2 次窗口内导航（且可能窗口内切领馆），违反硬约束。
  - §12.5 步骤 4 的恢复检查同样允许 `open_calendar` 导航，未声明在活跃窗口内禁止；§10.7 步骤 2 仅做"可读日历 post 校验"，页面不可读/非日历（home/登录页）时仍会继续到步骤 3/4，随后可能触发上述动作。
- **依据**：需求 §7.5/§14.4 #17（窗口内只查当前已加载领馆、不切换）与 §8.4（放号时刻刷新 1 次）明确窗口内导航预算至多 1 次；§10.2 L803 与 §10.4 步骤 3/6、§12.5 步骤 4 直接冲突。
- **修改建议**：
  1. 在 `READY_CHECK`、`RECOVERY` 的 `open_calendar`/切换分支统一加保护：若 `now_lb ∈ [r.at, r.end)` 且存在活跃窗口（双领馆且是 `r_target` 窗口），禁止 `select_post`/`open_calendar`/额外 `page.get`；页面不在 target 或非日历 → 记录 `post_mismatch`/`ready_not_ready` 并按窗口语义暂停，或仅允许 §10.3 的唯一 `release_refresh`/`late_recovered` 导航来加载日历（该导航本身即计数 1 次、发起前 fsync attempted/used）。
  2. 明确 `§10.7` 步骤 2 对"不可读日历/非日历"的窗口处理：不得继续执行 `open_calendar`，应在窗口内走 `release_refresh`（fresh）或 `late_recovered`（restart/manual）唯一一次导航；若不是目标领馆则 `post_mismatch` 暂停。
  3. §19.2 #17/#14 增加 FakePage 断言：窗口内从 WATCH 进入 `READY_CHECK`、从 home 恢复、双领馆 target 不同，`select_post`/`open_calendar` 调用数均为 0，窗口内页面导航总数 ≤1。
- **验证建议**：`test_ready_check_no_post_switch_or_open_calendar_in_window`、`test_recovery_home_in_window_only_release_refresh_nav`、`test_window_nav_budget_at_most_one`。

### TD3-04（P2）`release_refresh` 失败无条件写 `release_ok=false`，与"已有成功仅置失败并暂停"的口径不一致

- **位置**：§4.3 L231；§10.3 L818、L857-858；§10.7 L945-947。
- **问题**：§4.3 与 §10.3 开头规定"失败…若此前无成功记录才清 `release_ok`，已有 `release_ok=true` 时仅置失败并强制暂停"；但 §10.3 L858 `release_refresh` 失败分支直接写 `fsync release_failed=true, release_ok=false`，未加"此前无成功"条件。正常流程中 `release_ok=true` 后不会再发 `release_refresh`，但异常/扩展路径若出现会造成语义不一致（`release_ok` 被清后，`recover_window_state` 的分支优先级仍先判 `release_failed` 暂停，安全性尚可，但证据/审计字段错误）。
- **修改建议**：统一封装 `mark_window_failed(kind)`：仅当 `not (release_ok or late_recovered_ok)` 时清 `release_ok`；成功标志永远保留；在 §10.3 L858 改用该口径。补审计字段测试。
- **验证建议**：`test_release_failure_preserves_prior_ok`。

### TD3-05（P2）`Page.real_click` 声称用于确认入口并禁止 JS `.click()`，但 §12.5 的 `open_confirmation` 仍由 `calendar.js` 执行 `.click()`

- **位置**：§8.2 L591；§12.5 L1203；meiqian `V2/booking/calendar.js:88-92`。
- **问题**：§8.2 定义 `real_click` "仅供登录条款勾选/提交与已校准 selector 的确认入口使用。不得用 JS `el.click()` 冒充 Power Pages 要求的真实鼠标事件"；但 §12.5 明确 `open_confirmation(pick.selector)` 由 `calendar.js` 校验后 `.click()`，未走 `Page.real_click`。若确认入口只是普通链接/按钮，JS 点击通常可行；但正文的强制措辞与实现路径矛盾，且 `select_post` 的 `<select>` change 事件仍依赖 JS。需明确哪些控件必须真实鼠标、哪些允许脚本派发；否则验收时无法判定是否合规。
- **修改建议**：二选一：Either 将 `open_confirmation` 改为 Python 先用 JS 只读返回稳定 selector，再 `Page.real_click(selector)`，之后 `wait_after_action` 等待确认终态（推荐，与 L591 一致）；或修改 L591 措辞，明确真实点击仅限登录条款/提交，确认入口允许 `calendar.js` 内点击并给出理由与真实 JS 测试。无论哪种，需与 TD3-01 的动作/等待契约一起定稿。
- **验证建议**：真实 JS 层 `test_open_confirmation_uses_real_click` 或静态/文档契约测试。

### TD3-06（P2）§19 未覆盖本轮剩余契约与状态机边界

- **位置**：§19.1-§19.3。
- **问题**：已有测试映射较完整，但缺少：`wait_after_action` 单次动作/标记先行断言；generic route 先未校准、后补 P-4 重启校准；窗口内 `READY_CHECK`/RECOVERY 禁止 `open_calendar`/`select_post`；`release_refresh` 失败保留既有 `release_ok` 的审计断言。若按当前测试清单实现，TD3-01～04 可能全部"测试通过但设计已偏离"。
- **修改建议**：按各 TD3 的"验证建议"补入 §19.2 #14/#17/#19/#20/#21/#24 与 §19.3；测试名须显式编码正确顺序与计数，不编码错误行为。
- **验证建议**：测试清单评审 + 静态/调用次数断言。

## 四、安全不变量与需求硬约束抽查

- 固定代理、不直连/家宽：§5.2/§7.1/§7.3 仍保持，单测覆盖出口不一致/超时/过期/IP 变化/租约到期 `relay.stop()`；本轮未发现放宽。
- 人工验证/CF/验证码/邮箱 OTP 不自动绕过：条款改为人工门；登录/KBA/OTP 路径未发现自动打码或自动提交；静态红线保留。
- 提交意图先 fsync、结果不明只读核对、不重复提交：§12.1-§12.3、§13.3-§13.4 保持；`PRE_CLICK_SAFE_KINDS` 精确集合、60s 只读起点、改签统一结果表完整；未发现新回归。
- 探针门槛：P-2/P-3/P-4 仍为归档文件字段门槛，无布尔绕过；P-4 未校准安全暂停方向正确（但 generic route 校准状态机需按 TD3-02 修复）。
- 窗口内至多 1 次导航、不切 post：`late_recovered` 已修，但 `READY_CHECK`/RECOVERY 的 `open_calendar`/切换例外需按 TD3-03 修复，否则仍可能突破。
- 单实例/权限/脱敏/夜间/预算硬上限：未发现 V3 引入违反。

## 五、最终结论

**有条件同意（未达共识），剩余 P0/P1 共 3 条（P0：0 条；P1：TD3-01、TD3-02、TD3-03）。**

必须修订项：
1. **TD3-01**：统一 `wait_after_action` 契约（动作前标记、动作只执行一次、等待不重复调用动作），同步 §8.2/§10.2/§12.5 与 §19 测试。
2. **TD3-02**：修复 `RouteTracker` P-4 generic 路线校准条件，支持首次校准及"先未校准→补 P-4→重启"升级，且不覆盖显式已固化 route；同步 §14.2 文案与测试。
3. **TD3-03**：在 `READY_CHECK`/RECOVERY 增加窗口保护，窗口内禁止 `open_calendar`/`select_post`/额外导航，确保每窗口至多 1 次 `release_refresh`/`late_recovered` 导航；补窗口导航预算测试。

建议同步修订（P2，不单独阻塞但应在实现前处理）：TD3-04 置位口径统一、TD3-05 确认入口点击方式与 §8.2 一致、TD3-06 §19 测试映射补全。完成上述 3 条 P1 并同步测试后，可再次复审确认定稿。
