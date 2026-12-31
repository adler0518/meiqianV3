# 技术方案 V4 Round 4 只读复审报告

> 审查对象：`docs/technical-design.md`（V4，原地修订）
> 参照：`docs/reviews/technical-design-round-3.md`、`docs/reviews/technical-design-round-3-response.md`
> 本轮只读，未修改 `technical-design.md`、`requirements.md` 或 meiqian 文件；未访问真实官网/代理/家宽。
> 日期：2026-12-30

## 一、总评

V4 对 Round 3 的 3 条 P1 与 3 条 P2 均作出了实质修订。动作/等待已拆为 `begin_action` + `wait_after_action(handle)` 两段式，调用点不再"先单独 `inspect_calendar(action)` 再 `wait_after_action(action)`"；`RouteTracker` generic 路线改为校准优先，支持补做 P-4 后重启升级且不覆盖显式 route；活跃窗口导航预算已覆盖 `READY_CHECK`、`RECOVERY`、`fast_read` 与 `fast_read` 前置保护；`mark_window_failed(kind)` 统一保留既有成功标志；真实点击边界与 §19 测试已补齐。未发现遗留 P0/P1。

## 二、TD3 逐条状态

| 编号 | 原级别 | 状态 | 依据 |
| --- | --- | --- | --- |
| TD3-01 | P1 | **已关闭** | §8.2 L575-625 定义 `ActionHandle`、`begin_action`（`PageGuard.require_safe` → `_mark_document` → `inspect_calendar(action)` 恰一次）与 `wait_after_action(handle)`（只读等待，不调用动作/不点击）；§10.2 L811-818、§12.2 L1170/L1184、§12.5 L1237-1238 均改为 `begin_action` 后 `wait_after_action`；旧"先单独 `inspect_calendar(action)` 再 `wait_after_action`"已清零；`open_confirmation` 先检查 `h.result.kind == "clicked"` 再等待，`select_post` 用 `handle.old_identity` 判新文档；§19.2 #20/#24、§19.3 有动作先后与单次断言。 |
| TD3-02 | P1 | **已关闭** | §11.1 L1048-1053：generic 样本在 `verified=False`、`observed_title_route==""` 时只要 P-4 `generic_calendar_route` 合法即置 `verified=True, source="p4_calibration"`，不以 `recorded_at` 为空前置；`recorded_at` 仅首次写入；先未校准后补 P-4 重启可升级；`source="calendar_first"` 不被 P-4 覆盖，P-4 与已核实 route 冲突返回 `route_mismatch`；§14.2 L1361、§20 #4/#15 文案一致；§19.2 #19 四测试齐全。 |
| TD3-03 | P1 | **已关闭** | §10.3 L875-876 建立窗口导航预算硬不变量（每活跃窗口页面导航合计 ≤1，仅允许发起前已 fsync 的 `release_refresh` 或 `late_recovered`；`WATCH`/`READY_CHECK`/`RECOVERY`/`fast_read` 0 次 `page.get`/`select_post`/`open_calendar`，违者 `window_nav_budget_violation`）及 `fast_read` 前置只读校验（不可读/非日历 0 导航暂停，领馆不符 `post_mismatch`）；§10.4 L883-892 增加步骤 0 活跃窗口保护且步骤 3/5/6 限定窗口外；§10.7 L947-952 窗口内 home/非日历不 `open_calendar`，交唯一窗口导航；§12.5 L1251-1255 增加 RECOVERY 活跃窗口保护（禁止 `open_calendar`/`select_post`/`open_confirmation` 点击/额外 `page.get`，需点确认入口则 `indeterminate` 暂停保留意图）。§19.1/§19.2 #14/#17、§19.3 有窗口断言测试。 |
| TD3-04 | P2 | **已关闭** | §4.3 L233、§10.2 L822、§10.3 L831/L871、§10.7 L988、§16.2/§16.3 统一为 `mark_window_failed(kind)`：仅当 `not (release_ok or late_recovered_ok)` 时写 `release_ok=false`，已有成功标志永久保留；无失败分支无条件清 `release_ok`；§19.2 #12 有 `test_release_failure_preserves_prior_ok`。 |
| TD3-05 | P2 | **已关闭** | §8.2 L601 明确真实点击仅用于登录条款勾选/提交（Power Pages 要求），确认入口允许 `calendar.js open_confirmation` 校验后执行一次 `.click()` 并由 `begin_action` 标记先行；§12.5 L1234-1238 与 §19.1 真实 JS 测试一致，不再与 `Page.real_click` 冲突。 |
| TD3-06 | P2 | **已关闭** | §19.1 FakePage 增加 `ActionHandle`/`begin_action`/`wait_after_action` 先后与窗口导航记录；§19.2 #12/#14/#17/#19/#20/#24 补齐全部指定测试；旧 `test_route_p4_generic_calibration` 已移除；§19.3 增加动作契约与窗口保护必过断言。 |

Round 3 部分关闭项复核：TD2-01、TD2-08、TD2-19 均因上述修订补齐，现已关闭；TD1-05 随 `begin_action`/`wait_after_action` 闭合。

## 三、非阻塞实现注意（P2，不要求再修订正文）

- **TD3-07（P2）§12.1 仍直接调用 `inspect_calendar("choose_day"/"choose_time"/"submit", ...)`**：位置 §12.1 L1142-1143、L1155；§8.2 L620 已声明"选日选时/提交等所有页面动作均经 `begin_action`"且 `begin_action` 是 `PageGuard.require_safe()` 的唯一入口。这里不涉及 `wait_after_action` 重调或标记时机，动作次数仍为 1、意图 fsync 顺序不变，故不阻塞定稿；实现时建议统一改为 `h = page.begin_action("choose_day"/"choose_time"/"submit", ...)` 并使用 `h.result`，或在 §8.2 明确 `begin_action` 仅覆盖需要新文档/等待契约的动作（`select_post`/`open_confirmation`）及所有导航类动作，而选日/选时/提交仍须先调用 `PageGuard.require_safe()`。建议随实现同步对齐，不改变本方案结论。

## 四、安全不变量复核

- 固定代理、不直连/家宽：未改动，保持原设计。
- 人工验证/CF/验证码/OTP 不自动绕过：未改动，条款真实点击边界已明确。
- 提交意图先 fsync、结果不明只读核对、不重复提交：§12.1-§12.3 顺序未变；`begin_action` 单次动作约束进一步降低重复点击风险。
- 探针门槛（P-2/P-3/P-4 归档字段）：未放宽；P-4 generic 路线补校准链路已闭合。
- 窗口内至多 1 次导航、不切领馆：§10.3/§10.4/§10.7/§12.5 已闭环。
- 单实例/权限/脱敏/夜间/预算硬上限：未改动，保持原设计。

## 五、最终结论

**同意，技术方案定稿，可进入实现。**

TD3-01～TD3-06 均已关闭，无遗留 P0/P1；TD3-07（P2）为实现时调用点对齐建议，可在编码阶段一并处理。
