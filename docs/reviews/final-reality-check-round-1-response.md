# 终审现实复核 Round 1 意见处理对照表（提交 Round 2 复审关闭）

> 对应复核报告：`docs/reviews/final-reality-check-round-1.md`（P0：0；P1：RC1-01/02；P2：RC1-03～RC1-09）
> 修订后版本：需求 **V2**（`docs/requirements.md`，快照 `docs/versions/requirements-v2.md`）；技术方案 **V5**（`docs/technical-design.md`，快照 `docs/versions/technical-design-v5.md`）；人工验收模板同步更新（`docs/manual-verification-log.md`）
> 说明：本轮只修订文档/模板/版本归档，未写实现代码，未访问真实官网/代理/家庭 IP，未读取或输出任何凭据值；全部硬约束保持不放宽。

## 一、P1 逐条处理

| 编号 | 复核要点 | 本版处理 | 位置 |
| --- | --- | --- | --- |
| RC1-01 (P1) | P-4 在需求/设计中范围与影响不一致；人工模板缺 `portal_templates` 记录项 | **保持安全侧设计不变**：① 需求 §15.0 P-4 行重写为“登录门槛与门户模板/路线复测”，明确归档 `observations.portal_templates` 的 `no_appointment_positive`/`appointment_markers`/`unknown_containers`/`route_calibration`（可附 `selection_redraw_ms`），并写明缺失影响：缺 `no_appointment_positive` → `appointment_status` 永不返回 `no_appointment`、恢复核对暂停 `existing_status_unclear`；缺 `generic_calendar_route` → generic 路线命中前暂停 `route_unverified`；缺其他模板字段 → 未知模板/容器判 `indeterminate`；表后增加 P-4 说明，明确登录门槛不是启动硬门槛但模板/路线是正常守候必要前置。② 设计 §5.3 增加 **P-4 缺失显式提示**：启动校验不阻断，但把缺失项写入启动日志、`status.json.probe_warnings` 与 `events.jsonl`（`probe_prereq_warning`），并在首次进入 `WATCH` 前再输出一次终端提示；status 示例与说明增加 `probe_warnings`。§20 风险 4 同步。③ 人工模板 §0 探针归档行改为 `P-4（含 portal_templates）`，§1 增加 6 行记录项（正面空状态/已有预约/未知容器/路线校准/缺失警告与暂停/重绘耗时），只记录 selector 与文案类型，不写敏感值。 | 需求 §5.3 P-4 行与说明、§15.0 P-4 行（L432、L434）、验收 #24；设计 §5.3 P-4 缺失显式提示（L345）、§20 风险 4（L1612）、status `probe_warnings`（L197/L204）；人工模板 L18、L36–L41 |
| RC1-02 (P1) | 时钟兜底 `/usr/sbin/sntp` 路径不存在，且缺只读/不改系统时钟/白名单约束 | 采用复核建议 1，**删除 sntp 兜底**：时钟只使用经同一代理 Relay 的 HTTPS 响应 `Date` 头；两次启动出口采样均无可用 `Date` → 直接自检失败“无法完成时钟偏移估算”退出；不调用 `sntp`、不发起 UDP/123 或其他非 Relay/非白名单出站、不修改系统时钟。同步清理需求 §5.5 时钟行、§8 时间对齐、§12.4、§13 复用表、§14.1 #5；设计 §6.1 第 10 步、§6.2 样本计算/重锚定说明、启动流程图、§18 `clock.py` 模块行、§20 风险 10；§19.3 增加静态检查 `test_static_no_sntp_or_udp_time_source`；§19.2 #5 增补无 `Date` 自检失败测试。 | 需求 L171、L259、L336、L362、L376；设计 §6.1（L391）、§6.2（L413 附近）、启动流程（L1440）、§18（L1522）、§19.2 #5（L1570）、§19.3（L1600）、§20 风险 10（L1618）；人工模板 L54 |

## 二、P2 逐条处理

| 编号 | 复核要点 | 本版处理 | 位置 |
| --- | --- | --- | --- |
| RC1-03 (P2) | 文末版本脚注仍为 V3 待 Round 3 复审 | 文末脚注改为：技术方案 V5（按终审现实复核 Round 1 的 RC1-01～RC1-09 修订，提交现实复核 Round 2 关闭；V4 已通过 Round 4 定稿，历史快照见 `docs/versions/`）。抬头版本号/对应需求/修订摘要同步 V5，历史 V4 快照保持不变。 | 设计 L3、L8、L1641 |
| RC1-04 (P2) | `select_post` 整页重载假设未纳入 P-3 观察字段 | 需求 §5.3 `posts` 行、§7.5、§15.0 P-3 行均要求 `observations.post_switch_mechanism ∈ {"full_reload","partial"}` 必填；仅 `full_reload` 允许双领馆，`partial`/缺失配置校验拒绝（本版不引入旧 DOM + 新 select 值或同文档局部更新放宽）。设计 §5.3 P-3 门槛、§5.4 校验点 5、§8.2 `select_post` 等待契约、§10.2 标题/切换契约、§20 风险 3 同步；测试映射 #17 增加 `test_probe_p3_partial_mechanism_rejected`；人工模板 §0/§4 增加记录项。 | 需求 L133、L220、L431；设计 L337、L353、L626、L798、L822、L1579、L1611；人工模板 L18、L90 |
| RC1-05 (P2) | 首屏 20 秒硬超时与实测 24 秒过墙冲突 | 区分首屏首次加载与常规导航：首屏首次加载上限 **30 秒**（仍在加载/过墙时等待至上限；`Page.get` 一旦分类为明确错误页 `blocked/network_error/site_error` 仍立即失败，不等 30 秒）；其余常规页面加载/刷新仍为 20 秒。`Page.get` 内层 `raw_page.get` 超时改为 `min(deadline, remaining)`，使 30 秒上限实际生效；看门狗不计入时间同步为“首屏≤30 秒、其余≤20 秒”；P-1 探针要求记录首屏耗时；需求/验收/人工模板同步，测试映射 #2 标注 `deadline=30` 与明确错误页不等到上限。 | 需求 L125、L293、L339、L373、§15.0 P-1；设计 L611、L642、L1376、L1567；人工模板 L50 |
| RC1-06 (P2) | 命中后 5 秒总预算未覆盖两段局部重绘 | 命中后选中→提交点击本地预算放宽为 **10 秒**（`finish_deadline = monotonic() + 10.0`），明确覆盖选日期/选时段两次服务端局部重绘等待、选中校验、写意图与提交点击；单次 `run_js` 上限仍 5 秒；写意图前超时/页面变化仍安全放弃、清高亮回 `WATCH`（窗口内可重试且不提交）；写意图后提交与只读核对仍为 60 秒。改签重选复用 10 秒预算；需求 §9/§12.6/验收 #15、设计 §12.1 §13.3 §18 `booker.py` 时间线/§21 与人工模板同步；P-4 可附 `selection_redraw_ms` 作为实测依据。 | 需求 L293、L339、L395、§15.0 P-4；设计 L1144、L1298、L1302、L1460、L1529、L1635；人工模板 L41、L88 |
| RC1-07 (P2) | 时钟“最多晚 uncertainty ≤1.5s”未计入锚点最坏误差（应为 2×uncertainty ≤3s） | 全部触发/窗口/夜间边界口径改为：`now_lb` 保证**绝不提前**；锚点误差居中时约晚 `uncertainty`，最坏晚 `2×uncertainty ≤3.0s`；窗口结束最多多读 `2×uncertainty ≤3.0s`；夜间进入最坏提前 `2×uncertainty ≤3.0s`。设计 §6.2、§10.3、§10.5、§20 风险 10、模块表同步；需求验收 #12、人工模板 §4 与测试映射 #5（`test_release_worst_late_le_2x_uncertainty`）同步。 | 需求 L389 验收 #12；设计 L417、L419、L877、L878、L902、L1522、L1570、L1618；人工模板 L78 |
| RC1-08 (P2) | `min_advance_days` 公式待用户确认 | 公式保持默认“新日期 ≤ 当前预约日期 − N 个日历日”，并明确为**改签启用前必须由用户冻结确认项**；未确认时 `reschedule.enabled` 必须保持 false，程序不启用改签筛选/不加默认启用。需求 §5.3、§15.0 P-2/P-3、§15.2，设计 §5.4 校验 11、§20 风险 5、人工模板 §6 已写明；非改签主链不受影响。 | 需求 L142、L430、L448；设计 L359、L1613；人工模板 L124 |
| RC1-09 (P2) | 实现体量偏大，建议先交付最小可用守候环 | 设计 §21 增加“增量交付原则”：阶段 A 先交付最小可用单领馆守候环（单领馆 + 显式路线 + P-4 模板校准 + 代理/出口/登录/快速读页/意图 fsync/只读核对/恢复核对），以离线模拟站与人工验收跑通；阶段 B 再按探针门槛逐项启用 P-3 `full_reload` 双领馆、P-2 + 用户确认公式后的改签、generic P-4 校准升级、双领馆+改签组合；强调不得为简化删除任何硬约束或降低 fail-closed，未启用项必须配置校验拒绝或安全暂停。 | 设计 §21（L1629 起） |

## 三、安全不变量自检

- 固定代理 Relay、无 `set_upstream`/无直连/无家宽回退：未改动；新增“不做 sntp/UDP 等旁路出站”。
- 人工验证/CF/atlasCaptcha/邮箱 OTP 一律人工：未改动；未新增任何自动绕过。
- 意图先 fsync 后点击、结果不明只读核对不重复提交、窗口导航预算硬不变量、失败单次即暂停/熔断：未放宽。
- 探针门槛不接受配置布尔绕过：P-3 仅新增更严格的 `post_switch_mechanism=="full_reload"` 门槛；P-4 缺失保持安全侧暂停（`existing_status_unclear`/`route_unverified`），仅增加显式警告，不放开判定。
- 超时调整（首屏 30 秒、命中本地 10 秒）均有硬上限，写意图前超时仍是安全放弃，不引入重复提交路径。
- 文档版本：需求 V1 / 方案 V1～V4 历史快照未修改；新增需求 V2、方案 V5 独立快照并与根目录入口一致；`docs/versions/README.md` 索引已更新。

## 四、一致性自检

- 全文已无 sntp 兜底调用：`/usr/sbin/sntp`、`time.apple.com` 仅出现在“禁止/静态检查不得包含”的说明中。
- 全文已无“5 秒总预算”/`finish_deadline = monotonic() + 5.0`；10 秒总预算与单次 `run_js` 5 秒上限区分明确。
- 全文已无“最多晚 uncertainty ≤1.5s”表述；`uncertainty <= 1.5s` 仅保留为样本重锚定的精度准入条件，不再与触发延迟上界混淆。
- P-3/P-4 字段在需求、设计、人工模板、测试映射中名称一致；文末版本脚注 V3/V4 矛盾已消除。

## 五、复审请求

请基于 `docs/requirements.md`（V2）、`docs/technical-design.md`（V5）与 `docs/manual-verification-log.md` 做 Round 2 只读复审：确认 RC1-01/RC1-02 两项 P1 是否关闭，并核对 RC1-03～RC1-09 的处理是否引入新的现实性或文档一致性问题。若确认无遗留 P0/P1，请将结论与逐项关闭情况写入 `docs/reviews/final-reality-check-round-2.md`；如仍有问题，请列明位置与修订要求，我会继续处理。
