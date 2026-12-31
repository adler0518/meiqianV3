# 技术方案 Round 3 评审意见处理对照表（供 Round 4 复审定稿）

> 对应评审报告：`docs/reviews/technical-design-round-3.md`（P0：0；P1：TD3-01/02/03；P2：TD3-04/05/06）
> 修订后文档：`docs/technical-design.md`（**V4，按 Round 3 修订；仓库中唯一正文**）
> 说明：本轮只改设计文档与人工验收模板，未改动 `docs/requirements.md`，未访问真实官网/代理/家宽，未写实现代码。

## 一、P1 逐条处理

| 编号 | 评审要点 | 本版处理 | 位置 |
| --- | --- | --- | --- |
| TD3-01 (P1) | `wait_after_action` 语义矛盾（等待 vs 执行动作），`_mark_document` 无法在动作前建立，动作可能重复执行 | 拆成两段式显式 API：`Page.begin_action(action, rule, pick=None, reloading=False) -> ActionHandle`（先 `PageGuard.require_safe()` → **先 `_mark_document()`** → 调用 `inspect_calendar(action, rule, pick)` **恰好一次** → 返回 `ActionHandle(action, old_identity, result, reloading)`）与 `Page.wait_after_action(handle, rule, deadline=20) -> NavResult`（**只读等待，不调用 `inspect_calendar(action)`/不点击/不改页面**）。全文所有调用点统一为"一次 `begin_action` + 一次 `wait_after_action`"：§10.2 T-15/T-5 `select_post` 改为 `h = begin_action("select_post", rule, reloading=True); wait_after_action(h, rule, 20)`；§12.5 `open_confirmation` 改为先 `begin_action` 检查 `h.result.kind == "clicked"` 再 `wait_after_action(h, rule, 20)`；`open_days`/`next_month`/选日选时/提交同样经 `begin_action`。新增动作次数不变量：每个动作脚本/点击全局恰为 1 次；禁止"先单独 `inspect_calendar(action)` 再 `wait_after_action(action)`"。`wait` 语义：`select_post` 按 `old_identity` 等新文档提交并核对 target/团体/route；`open_confirmation` 点击前旧身份已由 handle 记录，等待只接受确认页终态，`calendar/empty/access/loading` 不当作确认结果；局部重绘不要求新文档。 | §8.2 `ActionHandle`/`begin_action`/`wait_after_action` 与"动作与等待契约"；§10.2 切换动作契约；§12.5 打开确认页；§19.3 动作契约断言 |
| TD3-02 (P1) | `RouteTracker` generic P-4 校准"先写 `recorded_at` 再要求为空"恒假；首次未校准后重启永久无法升级；与 §14.2 冲突 | 重写 §11.1 规则 2 为**校准优先**：generic 样本且 `verified=False`、`observed_title_route==""` 时，只要 P-4 `route_calibration.generic_calendar_route ∈ {"interview","waiver"}` 合法，立即置 `verified=True, source="p4_calibration", route=该值` 并原子写+fsync、写 `route_calibrated`；**判断不以 `recorded_at` 是否为空为前提**。`recorded_at` 仅在首次为 `None` 时写入审计时间，后续不刷新、不清空。无合法 P-4 校准时保持 `auto/verified=False` 并写 `route_unverified`；补做 P-4 后重启，下一次 generic 样本按同一规则升级 `verified=True`（无需删 `state.route_state`）。已 `verified=True` 时：`source="p4_calibration"` 且当前 P-4 合法值与已核实 route 不同 → `route_mismatch` 暂停；`source="calendar_first"` 时 P-4 不得覆盖已固化显式 route，若 P-4 与显式 route 冲突 → `route_mismatch` 暂停，不静默覆盖；P-4 缺失/非法不降级。同步更新 §14.2、§20 #4/#15 文案。 | §11.1 `RouteTracker.observe` 规则 2；§14.2 路径未核实行；§20 #4/#15 |
| TD3-03 (P1) | `READY_CHECK`/`RECOVERY` 仍可在活跃窗口 `open_calendar`/`select_post`/额外 `page.get`，突破每窗口至多 1 次导航与不切领馆 | 新增统一**窗口导航预算硬不变量**（§10.3、§10.7）：活跃窗口 `[r.at, r.end)` 内，日历/领馆切换类页面导航合计**至多 1 次**，且只能是发起前已 fsync `release_attempted=true` 的 `release_refresh` 或发起前已 fsync `late_recovered_used=true` 的 `late_recovered`；`WATCH`/`READY_CHECK`/`RECOVERY`/`fast_read` 一律 0 次 `page.get`/`select_post`/`open_calendar`/额外导航；`PageGuard`/调度器断言活跃窗口内不得调用其它导航，违者 `PAUSED(EXIT_ONLY, window_nav_budget_violation)`。`READY_CHECK` 增加步骤 0 活跃窗口保护：只做纯本地只读检查，页面领馆不符直接 `post_mismatch` 暂停；home/非日历/不可读/登录页不执行 `open_calendar` 或登录导航，只写 `ready_checked` 后交 §10.7 活跃窗口分支/§10.3 唯一窗口导航；步骤 3/6 显式限定仅窗口外。`RECOVERY` 步骤 4 增加活跃窗口保护：禁止 `open_calendar`/`select_post`/`open_confirmation` 点击/额外 `page.get`，页面 home/非日历交唯一窗口导航，需点击确认入口才能核对时按 `indeterminate` 暂停并保留意图。§10.7 步骤 2 明确窗口内 home/非日历不得 `open_calendar`，直接进入窗口分支由唯一窗口导航加载日历并核对 `post==target`，无可用导航则 0 导航暂停；分支 `late_recovered_used` 的进程内人工恢复明确只读校验 `calendar/empty 且 post==target`。新增 **`fast_read` 前置保护**：任何路径进入 `fast_read` 前必须只读 `inspect_calendar("inspect", rule)` 确认为可读 `calendar/empty` 且（单领馆或 `post==target`）；不可读/非日历 → 0 导航 `PAUSED(EXIT_ONLY, window_action_outcome_uncertain)`，领馆不符 → `post_mismatch`，禁止为进入 `fast_read` 补 `open_calendar`。 | §10.3 窗口导航预算 + `fast_read` 前置保护 + `due_action`；§10.4 步骤 0/3/5/6；§10.7 步骤 2/4/6；§12.5 步骤 4；§16.2/§16.3 |

## 二、P2 逐条处理

| 编号 | 评审要点 | 本版处理 | 位置 |
| --- | --- | --- | --- |
| TD3-04 (P2) | `release_refresh` 失败分支无条件写 `release_ok=false`，与"已有成功保留"不一致 | 统一封装 `mark_window_failed(kind)`：`kind="release_refresh"` 置 `release_failed=true`，`kind="late_recovered"` 置 `late_recovered_failed=true`；**仅当 `not (release_ok or late_recovered_ok)` 时写 `release_ok=false`**，已有任一成功标志永久保留，仅额外置 failed 并强制暂停。§4.3、§10.2、§10.3（含 `release_refresh` 失败行）、§10.7（`run_late_recovered_once` 失败行）、§16.2/§16.3 全部改为该口径，不再有失败分支直接写 `release_ok=false`。 | §4.3；§10.2；§10.3；§10.7；§16.2/§16.3；§19.2 #12 |
| TD3-05 (P2) | `Page.real_click` 声称用于确认入口且禁止 JS `.click()`，但 `open_confirmation` 仍由 `calendar.js` 点击 | 采用评审方案二并明确边界：`Page.real_click`（CDP `Input.dispatchMouseEvent`）仅用于 Power Pages 只认真实鼠标事件的**登录条款勾选/提交**；确认入口是普通站内链接/按钮，允许 `calendar.js open_confirmation` 在唯一/可见/非危险节点校验通过后执行一次 `.click()`，由 `Page.begin_action` 包在动作前 `_mark_document()` 之后，全局恰 1 次；`select_post` 的 `<select>` 赋值+change 由 JS 执行。§8.2 强制措辞已改为显式边界说明，§12.5 调用与 §8.2 一致。 | §8.2 真实点击与脚本点击边界；§12.5 打开确认页 |
| TD3-06 (P2) | §19 缺 TD3 契约与状态机边界测试 | §19.1 的 FakePage 说明补充 `begin_action`/`wait_after_action` 调用先后与 `ActionHandle` 断言、窗口导航预算记录；真实 JS 层补充 `open_confirmation` 标记先行且 click 恰 1 次。§19.2 补齐指定测试：`test_wait_after_select_post_marks_before_action_once`、`test_open_confirmation_clicked_once_marks_before_click`、`test_wait_after_action_does_not_reinvoke_action`、`test_route_generic_p4_first_sample_calibrates`、`test_route_generic_uncalibrated_then_p4_restart_calibrates`、`test_route_explicit_route_not_overridden_by_p4`、`test_route_p4_conflict_pauses`、`test_ready_check_no_post_switch_or_open_calendar_in_window`、`test_recovery_home_in_window_only_release_refresh_nav`、`test_window_nav_budget_at_most_one`、`test_release_failure_preserves_prior_ok`（分别映射 #12/#14/#17/#19/#20/#24），并删除旧的 `test_route_p4_generic_calibration` 名称。§19.3 新增动作契约与窗口保护"必过断言"两条。 | §19.1；§19.2 #12/#14/#17/#19/#20/#24；§19.3 |

## 三、Round 3 中"部分关闭"项的恢复关闭依据

| 编号 | Round 3 状态 | 本次补齐后的关闭依据 |
| --- | --- | --- |
| TD2-01 (P1) | 部分关闭（因 TD3-01） | §8.2 `begin_action` 先 `_mark_document()` 再恰好一次动作，`wait_after_action(handle)` 只等待；§10.2/§12.5 调用点统一；§19 三个动作契约测试覆盖点击/重调与同 URL 重载。 |
| TD2-08 (P1) | 部分关闭（因 TD3-02） | §11.1 规则 2 校准优先、`recorded_at` 仅审计、补 P-4 重启可升级、不覆盖显式 route、冲突 `route_mismatch`；§14.2/§20 同步；§19 #19 新四测试覆盖。 |
| TD2-19 (P2) | 部分关闭（因 TD3-06） | §19.1/§19.2/§19.3 已补齐全部指定测试名与契约断言，无旧 `test_route_p4_generic_calibration` 残留。 |
| TD1-05 (P1) | Round 3 部分补齐 | `Page.get` 新文档校验 + 本次 `begin_action`/`wait_after_action` 拆分后，动作前标记、只执行一次、等待不重调动作均闭合，TD1-05 整体关闭。 |

## 四、一致性自检

- `grep` 检查：全文已无先 `inspect_calendar("select_post"/"open_confirmation", ...)` 再 `wait_after_action("...", ...)` 的旧调用；无失败分支无条件写 `release_ok=false`（仅在 `mark_window_failed` 明示条件处出现）；`recorded_at` 不再作为校准前置条件；`test_route_p4_generic_calibration` 已替换。
- 安全不变量未放宽：固定代理不直连/家宽、人机验证/OTP 人工、意图 fsync 先于提交、结果不明只读不重复提交、探针字段门槛、夜间/预算/单实例/脱敏保持原设计；本轮仅文档与人工验收记录模板改动。
- `docs/manual-verification-log.md` 已同步窗口内 `READY_CHECK`/恢复不切换不 `open_calendar`、窗口导航预算、generic 先未校准后补 P-4 升级/冲突场景验收项。

## 五、复审请求

请对 `docs/technical-design.md`（V4）做 Round 4 只读复审：TD3-01/02/03 已按评审建议完成，TD3-04/05/06 已同步。若确认无遗留 P0/P1，请将结论明确写为 **"同意，技术方案定稿，可进入实现"** 并写入 `docs/reviews/technical-design-round-4.md`；如仍有关键问题，请只列位置与修订要求，我会立即处理。


## 六、Round 4 复审后的 P2 实现注意同步（TD3-07）

- Round 4 报告已给出最终结论“同意，技术方案定稿，可进入实现”，仅附非阻塞 P2（TD3-07）：§12.1 仍直接调用 `inspect_calendar("choose_day"/"choose_time"/"submit", ...)`。已按建议同步：§8.2 `inspect_calendar`/`begin_action` 增加 `timeout` 参数；§12.1 选中与提交统一改为 `h = page.begin_action("choose_day"/"choose_time"/"submit", rule, pick, timeout=min(5.0, 剩余预算))` 并取 `h.result`，动作前标记与 5 秒总预算/意图 fsync 顺序不变。此为无行为变化的调用点对齐，不影响 Round 4 定稿结论。
