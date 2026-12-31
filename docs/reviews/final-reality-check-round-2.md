# 终审现实落地复核 Round 2 报告（Final Reality Check Round 2）

> 复核对象：`/Users/liuli/github/meiqianv3/docs/requirements.md`（V2，454 行）、`/Users/liuli/github/meiqianv3/docs/technical-design.md`（V5，1641 行）、`/Users/liuli/github/meiqianv3/docs/manual-verification-log.md`（137 行）
> 对照材料：`docs/reviews/final-reality-check-round-1.md`、`docs/reviews/final-reality-check-round-1-response.md`、`docs/versions/requirements-v1.md`、`docs/versions/technical-design-v4.md`、`docs/versions/README.md`
> 复核方式：只读通读修订 diff 与关键章节 + 命令核验文件一致性；**未访问真实官网/代理/家庭 IP，未读取或输出任何凭据值**；仅新建本报告，未修改任何被审文件/快照/meiqian 文件。
> 硬约束复述（本轮逐项确认未被放宽）：全部预约站流量必须经固定代理 Relay、无直连/家宽回退、无 `set_upstream`；人机验证/Cloudflare/atlasCaptcha/OTP 一律人工；提交前意图必须 fsync 成功后才点击；结果不明只读核对、不重复提交；不调用 `sntp`/UDP 时间源、不修改系统时钟；探针门槛以 `probes/P-<n>.json` 的 `result="verified"` 为准，P-3/P-4 fail-closed。

---

## 一、总体结论

**总评**：Round 1 提出的 9 项问题均已实质处理，未停留在改字面：RC1-01（P-4 范围与影响）已同步需求、设计、人工模板三方；RC1-02（sntp 兜底）已彻底删除并新增静态禁令与测试；RC1-03～RC1-09 均有对应正文修订与测试/验收映射。全文 diff 核对显示未删除任何安全约束，未放宽代理/人工验证/意图 fsync/只读核对/探针门槛。

**明确结论**：
- 遗留阻塞问题：**P0 = 0**。
- 遗留重要问题：**P1 = 0**。
- 遗留建议问题：**P2 = 2**（均为非阻塞细节：10 秒选中预算内每次重绘等待仍封顶 2 秒；验收 #15 新增的超时/重试条款未在测试映射中显式落测试名）。
- **可以进入实现**。建议在实现 `booker.py` 与补测试时顺手处理 RC2-01/RC2-02，无需再开文档轮次。

---

## 二、RC1-01～RC1-09 逐项关闭状态与证据

### 2.1 P1 项

| 编号 | 级别 | 状态 | 独立核对证据与审查意见 |
| --- | --- | --- | --- |
| RC1-01 | P1 | **已关闭** | 需求 §15.0 P-4 行（L432）与表后说明（L434）改为“登录门槛与门户模板/路线复测”，明确归档 `observations.portal_templates` 四字段与缺失影响；验收 #24（L407 附近）同步增加 P-4 缺失警告与暂停口径。设计 §5.3（L335-345）保留安全侧默认并新增“P-4 缺失显式提示”（启动日志 + `status.json.probe_warnings` L197/L204 + `events.jsonl` + 首次 WATCH 前提示），§20 风险 4（L1612）同步。人工模板 §0（L18）与 §1（L36-41）增加模板/路线/重绘耗时记录行，且明确只记录 selector/文案类型不写敏感值。三方口径一致，未放宽“缺正面模板不判无预约”的安全默认。 |
| RC1-02 | P1 | **已关闭** | 设计 §6.1 第 10 步（L391）删除 sntp，改为两次出口采样均无可用 `Date` 即自检失败退出，明确不调用 sntp、不发起 UDP/非 Relay/非白名单出站、不改系统时钟；§6.2（L412-419）仅使用经同一代理 Relay 的 HTTPS `Date`；启动流程（L1440）、模块表（L1522）、§20 风险 10（L1618）同步。需求 §5.5（L171）、§8（L259）、§12.4（L336）、§13（L362）、§14.1 #5（L376）同步删除 sntp 并加禁止旁路出站。设计 §19.2 #5（L1570）新增无 Date 失败测试、§19.3（L1600）新增静态检查 `test_static_no_sntp_or_udp_time_source`；人工模板 L54 同步。`grep` 核验两份正文中 `sntp/time.apple.com` 仅出现在“禁止/不得包含”说明中，无残留兜底调用。<br>实现提示（非问题）：静态检查应匹配调用/命令/import 模式或剔除注释，避免源码注释“不使用 sntp”误触发。 |

### 2.2 P2 项

| 编号 | 级别 | 状态 | 独立核对证据与审查意见 |
| --- | --- | --- | --- |
| RC1-03 | P2 | **已关闭** | 设计抬头 L3/L8 已为 V5 及对应需求 V2，文末脚注 L1641 已改为“技术方案 V5（按终审现实复核 Round 1 …修订，提交现实复核 Round 2 关闭）”，历史 V4 文字矛盾消除；`docs/versions/technical-design-v5.md` 与根文件 `diff -q` 一致（无差异），`requirements-v2.md` 与根文件一致；`docs/versions/README.md` 已索引 V5/V2 且 V4/V1 未改动。 |
| RC1-04 | P2 | **已关闭** | 需求 §5.3 `posts` 行（L133）、§7.5（L220）、§15.0 P-3 行（L431）要求 `observations.post_switch_mechanism ∈ {"full_reload","partial"}` 必填，仅 `full_reload` 允许双领馆。设计 §5.3 P-3 门槛（L337）、§5.4 校验点 5（L353）、§8.2 `select_post` 等待契约（L626）、§10.2（L798/L822）、§20 风险 3（L1611）一致；明确不支持 `partial` 同文档局部刷新，未放宽旧 DOM 判据。测试映射 #17（L1582）增加 `test_probe_p3_partial_mechanism_rejected`；人工模板 L18/L90 增加记录项。 |
| RC1-05 | P2 | **已关闭** | 需求 L125/L293/L339/L373 与 §15.0 P-1（L429 记录首屏耗时）明确“仅首屏首次加载 ≤30 秒、明确错误页提前失败、常规加载 ≤20 秒”。设计 §8.4（L642）首屏调用 `deadline=30`，§8.2 `Page.get` 内层 `raw_page.get` 超时改为 `min(deadline, remaining)` 使上限生效，§14 看门狗（L1376）同步为“首屏≤30 秒、其余≤20 秒”，测试映射 #2（L1567）标注 `deadline=30` 与错误页不等待至上限；人工模板 L50 同步。逻辑自洽，未把常规刷新一并放宽。 |
| RC1-06 | P2 | **已关闭**（引出 RC2-01 细节，见第三节） | 需求 L293/L339/L395 将命中后选中→提交预算改为 ≤10 秒，并明确写意图前超时安全放弃不点击、窗口内可重试。设计 §12.1（L1144-1149）`finish_deadline = monotonic() + 10.0`，写意图前超时清高亮回 WATCH、写意图后 60 秒核对不变；§13.3（L1298/L1302）改签重选复用 10 秒预算；§16.2（L1460）、模块表 `booker.py`（L1529）、§21（L1635）与人工模板 L41/L88 同步。安全语义未被放宽（预点击超时不写意图、不点击）。但每次选中态等待仍封顶 2 秒，见 RC2-01。 |
| RC1-07 | P2 | **已关闭** | 设计 §6.2（L417/L419）、§10.3（L877/L878）、§10.4（L902）、模块表（L1522）、§20 风险 10（L1618）统一改为“锚点误差居中时约晚 uncertainty，最坏晚/早 `2×uncertainty ≤3.0s`，绝不提前”；需求验收 #12（L389）、人工模板 L78、测试映射 #5（`test_release_worst_late_le_2x_uncertainty`）同步。`uncertainty <= 1.5s` 仅保留为样本重锚定准入条件，未再与触发延迟上界混用；数学上最坏 `2×1.5=3.0s` 自洽。 |
| RC1-08 | P2 | **已关闭**（作为改签启用前冻结项） | 需求 §5.3（L142）、§15.0 P-2（L430）、§15.2（L448）明确默认公式为“新日期 ≤ 当前预约日期 − N 个日历日”，并写明为改签启用前必须由用户冻结确认项，未确认时 `reschedule.enabled` 必须保持 false。设计 §5.4 校验点 11（L359）、§20 风险 5（L1613）同步“未确认保持 enabled=false，程序不擅自改变公式”；人工模板 §6（L124）增加确认日期/口径记录行。用户尚未确认公式属预期待办，非文档缺陷；非改签主链不受影响，改签默认禁用且仍受 P-2 verified 门槛约束。 |
| RC1-09 | P2 | **已关闭** | 设计 §21（L1629）新增“增量交付原则”：阶段 A 先交付最小可用单领馆守候环（单领馆 + 显式路线 + P-4 模板校准 + 代理/出口/登录/快速读页/意图 fsync/只读核对/恢复核对），以离线模拟站与人工验收跑通；阶段 B 按探针门槛逐项启用 P-3 `full_reload` 双领馆、P-2 + 用户确认公式后的改签、generic P-4 校准升级等；明确每个增量不得删除任何硬约束或降低 fail-closed，未启用项必须配置拒绝或安全暂停。仅交付顺序调整，未降低验收标准。 |

---

## 三、新发现/遗留问题清单

### P0（阻塞）— 无

### P1（重要）— 无

### P2（建议，非阻塞）

#### RC2-01（P2）10 秒选中预算与“每次选中态等待 ≤2 秒”不匹配

- **级别**：P2
- **位置**：
  - `docs/technical-design.md` §12.1（L1144 声明 10 秒总预算“覆盖选日期、选时段两次可能触发服务端局部重绘的等待”，但 L1146 等待 `selected_day == hit.date` 上限为 `≤min(2s, 剩余预算)`，L1147 等待 `selected_times == [hit.time_slot] 且 submit==true` 同样 `≤min(2s, 剩余预算)`）
  - `docs/requirements.md` §12.6（L339）、验收 #15（L395）
- **问题**：预算被放宽到 10 秒以覆盖两次局部重绘，但每次重绘后的选中态等待仍各自封顶 2 秒；若真实官网某次局部重绘耗时 2~4 秒，10 秒剩余预算不会被使用，而是等待 2 秒后判定超时、清高亮回 `WATCH`。在旧 DOM 仍短暂可见的 AJAX 局部刷新场景下，下一 tick 可能再次命中并重复触发 `choose_day` 点击，形成“点击→2 秒超时→再点击”的抖动（虽不会写意图/提交，安全无风险）。该细节与 L1144 声称的“10 秒覆盖两次局部重绘”不完全一致。
- **现实影响**：命中后 30 秒窗口内的提交成功率/时延可能受真实重绘耗时影响，属于可用性风险，不违反任何硬约束（未写意图、未点击提交、无重复提交）。
- **建议处理口径**：把两次选中态等待上限改为 `min(剩余预算, ...)`（例如不再单独封顶 2 秒，统一受 `finish_deadline` 约束；保留单次 `run_js` ≤5 秒与 `finish_deadline` 总上限），并明确在页面仍 `loading`/旧 DOM 未更新时不重复点击 `choose_day`（等待本次重绘完成或回 WATCH 后等下一 tick 重新 inspect 确认未选中再点）；同时在人工模板 P-4 的 `selection_redraw_ms` 记录值下核对 10 秒是否充足。无需改动安全语义。
- **是否阻塞实现**：否（实现 `booker.py` 时顺手修正即可）。

#### RC2-02（P2）验收 #15 新增的“10 秒 / 写意图前超时安全放弃 / 窗口内可重试”未映射到显式测试

- **级别**：P2
- **位置**：
  - `docs/requirements.md` §12.6（L339）、§14.4 #15（L395）
  - `docs/technical-design.md` §19.2 验收映射 #15（L1580：仅列 `test_booking_happy_path`、`test_route_unverified_blocks_submit`、`test_intent_written_before_submit`、`test_highlight_clear_on_abort`）；§19.3（L1600-1603）未包含选中预算超时断言
- **问题**：需求 #15 与本版设计 §12.1 新增了“选中→提交 ≤10 秒；写意图前超时安全放弃不点击、窗口内可重试”的行为要求，但 §19.2 #15 未列出验证选中预算超时不写意图/不点击提交/窗口内重试的测试；`test_highlight_clear_on_abort` 覆盖的是高亮清理，不等于预算超时安全放弃的调用顺序断言。
- **现实影响**：文档层面验收映射不完整，实现时可能遗漏对“10 秒超时→无意图→未点击→窗口内重试”的回归覆盖，增加后续回归风险；不影响安全设计本身。
- **建议处理口径**：在 §19.2 #15 与 §19.3 增加显式测试名并描述断言，例如：`test_selection_budget_timeout_aborts_before_intent_no_click`（假时钟推进超过 10 秒，断言 `set_pending_intent`/提交点击调用次数为 0、高亮清空、回 `WATCH`）、`test_selection_retry_within_fast_read_after_abort`（同一快速读页期下一次命中可重试并在预算内提交）、`test_selection_waits_use_remaining_budget`（对应 RC2-01 修复后的等待上限），并同步需求验收 #15 的描述。
- **是否阻塞实现**：否（补测试映射即可）。

---

## 四、安全硬约束未被放宽的独立核验

1. **版本 diff 核验**：对比 `docs/versions/requirements-v1.md → requirements.md` 与 `docs/versions/technical-design-v4.md → technical-design.md`，删除行仅涉及旧表述替换（旧 P-3 门槛、旧 `sntp` 兜底、旧 `≤5 秒` 预算、旧 `≤20 秒` 首屏调用、旧脚注等），未删除任何代理 Relay/人工验证/意图 fsync/只读核对/探针门槛条款。
2. **固定代理 Relay**：`set_upstream` 仍被列为静态禁用标识；Relay 无直连/家宽回退、出口异常/租约到期即 `relay.stop()` 逻辑未改；新增“不做 sntp/UDP 等旁路出站”强化而非放宽。
3. **人工验证**：条款真实点击边界、`login.js` 无自动提交/打码/过 CF 逻辑、`_challenge_guard`/`NET_HEAL`/`ensure_passed` 静态禁用列表均保留；人工模板所有场景未删减，仅新增 P-4/首屏/时钟/双领馆记录项。
4. **意图 fsync 与只读核对**：§12.1 第 4/5 步仍为“写意图原子 + fsync 成功后才允许点击”，`PRE_CLICK_SAFE_KINDS` 清意图仅限点击前已返回的安全 kind；写意图后 60 秒只读核对、结果不明保留意图不重复提交未变；10 秒预算超时只发生在写意图前且安全放弃。
5. **探针门槛 fail-closed**：P-3 新增更严格的 `post_switch_mechanism=="full_reload"` 要求；P-4 缺失仅增加显式提示/`probe_warnings`，未改变“缺 `no_appointment_positive` 永不判 `no_appointment`”“缺 generic 路线校准不核实 route”的安全默认；`load_probe` 校验 `result=="verified"`、指纹、时间戳与配置布尔不可绕过的口径未变。
6. **快照一致性**：`diff -q docs/requirements.md docs/versions/requirements-v2.md` 与 `diff -q docs/technical-design.md docs/versions/technical-design-v5.md` 均无差异；历史 V1/V4 快照与 Round 1 报告未改动。
7. **未新增现实世界越界承诺**：首屏 30 秒/命中 10 秒调整均有硬上限且与现有超时并存说明；时钟最坏延迟上界与验收一致；改签公式仍未获用户确认，明确保持禁用；无任何访问真实站点/代理/凭据的文字或脚本动作。

---

## 五、复核边界与声明

- 本次仅新建本文件 `docs/reviews/final-reality-check-round-2.md`；未修改 `docs/requirements.md`、`docs/technical-design.md`、`docs/manual-verification-log.md`、`docs/versions/` 下任何快照或 `/Users/liuli/github/meiqian` 任何文件。
- 未访问真实官网/代理/家庭 IP，未读取或输出任何密码、安全答案、OTP、代理凭据值；所有核验为本地只读文件检查与字符串/diff 检查。

**结论复述**：P0 = 0，P1 = 0，P2 = 2（RC2-01、RC2-02）；RC1-01～RC1-09 全部关闭；**可以进入实现**。
