# 终审现实落地复核报告（Final Reality Check Round 1）

> 复核对象：`/Users/liuli/github/meiqianv3/docs/requirements.md`（452 行，定稿）、`/Users/liuli/github/meiqianv3/docs/technical-design.md`（1634 行，V4 定稿）
> 对照材料：`docs/manual-verification-log.md`、`docs/reviews/`（仅在事实核对阶段抽查）、`/Users/liuli/github/meiqian` 现有源码与 `docs/WALL_PROXY_ATTEMPTS.md`
> 复核方式：只读通读 + 本机只读命令核验；**未访问真实官网、未使用真实代理/家庭 IP、未读取或打印任何凭据值**；未修改任何被审文件/版本快照/meiqian 文件。
> 硬约束复述（本报告不放宽、不建议绕过）：全部预约站流量必须经固定代理 Relay，禁止家宽/直连回退；人机验证/Cloudflare/OTP 一律人工；提交前意图必须 fsync，结果不明只读核对不重复提交；探针门槛以 `probes/P-<n>.json` 的 `result="verified"` 为准。

---

## 一、总评与明确结论

**总评**：两份文档在架构层面自洽，较前几版把多数“纸面逻辑”落到了可验证的事实上：代理/出口、DrissionPage 能力、日历动作契约、B2C 登录与条款真实点击、意图 fsync 与结果不明只读核对、探针归档门槛等关键点，经独立核对 meiqian 源码与本机环境后未发现系统性虚构。**未发现 P0 阻塞问题**；但存在 **2 项 P1**（P-4 探针范围在需求与设计间未对齐；时钟兜底 `sntp` 路径错误且缺少“不改系统时钟/白名单”的约束口径），以及 **7 项 P2**（版本脚注过期、`select_post` 整页重载假设未纳入 P-3 观察、20 秒首屏超时与实测 24 秒过墙的现实冲突、5 秒命中预算未考虑两段重绘、时钟延迟上界措辞偏乐观、`min_advance_days` 仍待用户确认、实现体量与过度设计风险）。

**明确结论**：
- 遗留阻塞问题：**P0 = 0**。
- 遗留重要问题：**P1 = 2**（RC1-01、RC1-02，均为局部文档/自检口径问题，不动架构与硬约束）。
- 建议：**可有条件进入实现**——架构与硬约束可作为实现基线；开工前先修订 RC1-01、RC1-02 两处（约 10 分钟文档修改），并同步 `docs/requirements.md` 的 P-4 说明与人工验证模板。若完全按现状直接实现，不会破坏安全边界（均为 fail-closed），但首次真实运行会卡在 `existing_status_unclear` 暂停，且时钟兜底分支必然路径失败。
- 非阻塞建议：**P2 = 7**（RC1-03 ~ RC1-09，可在实现过程中顺手处理）。

---

## 二、分级问题清单

### P0（阻塞）— 无

无 P0 问题。未发现与真实美签流程/代理/浏览器能力相冲突的承诺，也未发现违反硬约束的设计。

---

### P1（重要）

#### RC1-01（P1）P-4 探针在需求与设计中的范围/影响描述未对齐

- **级别**：P1
- **位置**：
  - `docs/requirements.md` §15.0（L432，P-4 行：“登录页门槛复测 … 未完成前的影响：OTP/验证码识别规则按已有页面特征实现，待复测校准”）
  - `docs/technical-design.md` §5.3（L335-341，P-4 `observations.portal_templates` 与 L341“完成 P-4 模板/路线校准是正常守候的必要前置”）、§20 风险 4（L1607）
  - `docs/manual-verification-log.md` §0（L18，仅有 P-4 复选框，无 `portal_templates` 记录项）
- **问题**：需求把 P-4 定义为“登录页门槛复测”（目标仅为 atlasCaptcha/CF/条款/KBA/OTP 页面特征与恢复路径），并称未完成的影响只是“识别规则待复测校准”；设计却将 P-4 扩展为包含 `portal_templates.no_appointment_positive`、`appointment_markers`、`unknown_containers`、`route_calibration`，并明确未提供这些字段时 `appointment_status` 只返回 `indeterminate`、正常守候会暂停 `existing_status_unclear`，generic 路线会暂停 `route_unverified`。两份文档对“P-4 要记录什么、不做会怎样”的口径不一致；人工验证模板也没有记录 `portal_templates` 的位置。
- **现实影响**：用户若按需求 §15.0 只复测登录门槛（不归档模板/路线字段），首次启动进入 `RECOVERY` 就会因 `no_appointment_positive` 缺失而被暂停，无法开始守候；用户会以为程序故障，而不是缺少探针数据。反之，需求标题“开工前必须完成的探针”又让 P-4 看起来是必做项，而设计 L335 写“非启动硬门槛”，运维语义容易误解。
- **建议处理口径**：
  1. 保持安全侧设计不变（未校准不猜“无预约”是正确的，不得放宽）；
  2. 修订 `requirements.md` §15.0 的 P-4 目的/影响：写明需同时归档 `observations.portal_templates`（`no_appointment_positive`/`appointment_markers`/`unknown_containers`/`route_calibration`），并写明未提供时的影响是 `RECOVERY` 暂停 `existing_status_unclear`、generic 路线暂停 `route_unverified`；
  3. 在 `manual-verification-log.md` §1 增加 `portal_templates` 记录字段（selector/文案类型，不写敏感值）；
  4. 设计可在启动自检/首次进入守候前给出显式提示：检测到 P-4 缺少 `portal_templates` 时明确告知“将在恢复核对时暂停”，把隐性暂停变成显式可预期行为。
- **是否阻塞实现**：否（不动代码架构；但必须在首次真实守候前完成文档对齐与 P-4 归档，建议开工前修订）。

#### RC1-02（P1）时钟兜底调用 `/usr/sbin/sntp` 路径不存在，且缺“只读查询/不改系统时钟/出站白名单”约束

- **级别**：P1
- **位置**：
  - `docs/technical-design.md` §6.2 启动自检第 10 步（L387：`两次响应均无可用 Date → 兜底 /usr/sbin/sntp -t 2 time.apple.com 解析偏移（仅校时用途）`）
  - `docs/technical-design.md` §6.2 样本计算/重锚定（L409、L417）、§20 风险 10（L1613）、§18 模块表（L1518、L1522 附近“sntp 兜底”）
  - `docs/requirements.md` §5.5 时钟（L171：“启动时用本机 sntp 或经同一代理的 HTTPS 响应时间戳估算偏移 … 不修改系统时钟”）、§3.2（L77“不修改系统时钟”）、§12.4（L336“只访问白名单域名，全程经固定代理 Relay”）、§14 验收（L376）
- **问题**：
  1. 本机核验（macOS 26.7.1 / Darwin 25.6.0）：`/usr/sbin/sntp` **不存在**，实际 `sntp` 位于 `/usr/bin/sntp`；按设计写死路径实现，时钟兜底分支必然 `FileNotFoundError`，最终自检失败退出；
  2. macOS `sntp` 的 man 明确其链接/支持 `clock_settime(2)`（`-S`）与 `adjtime(2)`（`-s`），设计只写了 `-t 2`，没有显式保证“绝不修改系统时钟”，与需求 §3.2/§5.5“不修改系统时钟”存在实现风险；
  3. `sntp time.apple.com` 是 UDP 123 出站，不经 Relay，也不在需求 §12.4 白名单内；需求 §5.5 自身又允许“本机 sntp”，两份文档存在内部张力。
- **现实影响**：正常情况下 Cloudflare `/cdn-cgi/trace` 响应带 `Date` 头，兜底很少触发；但一旦两次采样均无 `Date`（或响应头被剥离/解析失败），当前设计会走一条必失败的路径并退出；若实现者自行把路径改成 `/usr/bin/sntp` 且调用方式带设置时钟语义/或未验证默认行为，存在违反“不修改系统时钟”的合规风险；同时真实运行会产生一个白名单外的系统出站，与“全部流量受控”口径不一致。
- **建议处理口径**（任选其一，推荐 1）：
  1. **删除 sntp 兜底**：两次 HTTPS 出口采样的 `Date` 头均不可用 → 直接自检失败“无法完成时钟偏移估算”退出（安全、不改时钟、不越白名单）；同步删除 requirements §5.5 中“本机 sntp”表述，改为“仅经同一代理的 HTTPS 响应时间戳”；或
  2. 若必须保留兜底：路径改 `/usr/bin/sntp`，明确“仅查询不设置时钟”的调用参数并在本机离线验证不触发 `clock_settime/adjtime`（验证前不得声称安全）；同时在需求 §5.5/§12.4 写明该出站是唯一白名单/Relay 例外，并明确禁止 `-S`/`-s`。
- **是否阻塞实现**：否（局部修订；但 `clock.py` 实现前必须定稿，否则兜底分支必失败、且存在时钟被修改的合规缺口）。

---

### P2（建议，非阻塞）

#### RC1-03（P2）技术方案文末版本脚注过期

- **级别**：P2
- **位置**：`docs/technical-design.md` 文末 L1634（`*本文为技术方案 V3（按 Round 2 对抗评审修订，待 Round 3 复审）…*`）与文档抬头 L3/L8（V4 定稿、Round 3/4 修订）及 `docs/reviews/technical-design-round-4.md` 结论矛盾。
- **问题**：文末仍为 V3 待 Round 3 复审的旧脚注，与当前 V4 定稿状态不符；版本快照 `docs/versions/technical-design-v4.md` 若沿用正文也会带入旧脚注。
- **现实影响**：仅文档可信度/维护混淆，不影响实现与安全。
- **建议处理口径**：将 L1634 更新为“技术方案 V4（按 Round 3/4 对抗评审修订，定稿）…”，保持一致。
- **是否阻塞实现**：否。

#### RC1-04（P2）`select_post` 按“整页重载/必须新文档”实现，但可行性依据（P-3 观察字段）未覆盖重载语义

- **级别**：P2
- **位置**：
  - `docs/technical-design.md` §8.2（L621-622：`select_post`（`reloading=True`）必须观察到新文档，旧日历 + 新 select 值不被接受；超时 `post_switch_timeout` → 暂停 `post_switch_failed`）、§10（L814、L818：`begin_action("select_post", rule, reloading=True)` + `wait_after_action(..., deadline=20)` 等待官网重载）
  - 对照 `meiqian/V2/booking/calendar.js:120-122`：`select_post` 仅设置 `post.value` 并 `dispatchEvent(new Event("change",{bubbles:true}))`
  - `docs/technical-design.md` §5.3 P-3 门槛字段（仅 `modifies_application`/`group_preserved`/`recoverable`）
- **问题**：设计假设更改领馆下拉必然触发浏览器整页文档重载（以 `window.__usvisaV3DocNonce`/`performance.timeOrigin` 变化判定新文档）。meiqian 现有脚本只能证明其派发 `change` 事件，不能证明真实官网一定是整页重载而非同文档局部刷新（ASP.NET 可能是整页 postback，也可能是局部更新/延迟导航）。P-3 探针要求记录“是否改动申请资料/团体/路径、是否可恢复、请求量变化”，但未要求记录“切换后是整页文档重载还是同文档内容切换”。
- **现实影响**：若真实官网是整页重载，当前设计成立；若是同文档局部刷新，则双领馆模式将每次都等不到“新文档”，20 秒后暂停 `post_switch_failed`，双领馆功能不可用。单领馆默认路径不受影响。
- **建议处理口径**：在 P-3 观察字段中增加必填项（如 `post_switch_reloads_document: bool` 或 `post_switch_mechanism: "full_reload"|"partial"`）；若观察为 partial，则设计需预先给出同文档终态判据（旧日历清理、新领馆下拉/团体/日历稳定且 `post==target` 连续两次一致）并仅在 P-3 证实 partial 后启用，而不是简单放宽“旧 DOM 不接受”；或在双领馆支持中明确仅支持 full_reload 并在 P-3 未记录时拒绝双领馆。
- **是否阻塞实现**：否（单领馆路径不受影响；双领馆受 P-3 门槛约束，建议在实现双领馆前补充该观察字段）。

#### RC1-05（P2）首屏 20 秒硬超时与 meiqian 实测“IPRoyal 过墙 24 秒”存在现实冲突

- **级别**：P2
- **位置**：
  - `docs/technical-design.md` §9（L638：`page.get(SIGNIN_URL, expect="signin", deadline=20)`）、§14 看门狗（L1372：系统正常导航加载 ≤20 秒不计入看门狗）
  - `docs/requirements.md` §9（L293：单次页面加载超时 ≤20 秒）、§12.6（L339：单次页面加载超时 ≤20 秒）
  - 对照 `meiqian/docs/WALL_PROXY_ATTEMPTS.md`（2026-12-29 记录：IPRoyal `w06147` 过墙耗时 24s）
- **问题**：首屏导航是 visible Chrome 首次经代理访问官网（含过墙/挑战页渲染），设计使用 20 秒硬 deadline，超时即按 `network_error` 关窗 + `relay.stop()` + 通知 + 退出且不重试。但 meiqian 实测曾有 24 秒才过墙的合法会话。20 秒超时会在这类慢但有效的会话上误判失败并切断代理，而 IPRoyal 本身过墙率约 1/3。
- **现实影响**：可能把“慢成功”误判为“网络错误”，浪费一次稀缺的好 IP 会话并增加人工重启次数；不会造成安全事故（fail-closed），但降低实际可用率。
- **建议处理口径**：区分“仍在渲染/过墙挑战页加载中”与“网络错误/终止错误页”：在首屏 20 秒内如果页面仍处于加载进度或挑战页，可延长至例如 30 秒（与实测 24 秒留余量），仅对明确错误页提前失败；或把首屏超时改为可配置项并在 P-1 探针中记录首屏耗时。同步需求 §9/§12.6（刷新加载仍维持 20 秒）。若不改数值，应在文档中写明“20 秒为硬边界，慢过墙可能被判失败”的预期。
- **是否阻塞实现**：否。

#### RC1-06（P2）命中后 5 秒总预算未覆盖真实官网“选日期→局部重绘→选时段→再重绘→提交”的两段延迟

- **级别**：P2
- **位置**：
  - `docs/requirements.md` §12.6（L339：“选日期→选时段→提交点击总耗时 ≤5 秒”）
  - `docs/technical-design.md` §12.1（L1140：`finish_deadline = monotonic() + 5.0`，整个选中+提交阶段共享 5 秒；写意图前超时即清高亮回 `WATCH`）
  - 对照 `meiqian/V2/booking/calendar.js:149-152`：`choose()` 对日期/时段执行 `el.click()`，可能触发局部重绘；`staleTimes` 检查要求重绘完成
- **问题**：真实官网（ASP.NET 风格）选日期、选时段各可能触发一次服务端局部重绘；经美国住宅代理 RTT + 渲染，每次 1~3 秒都属常见。5 秒总预算要覆盖两次重绘等待 + 两次校验 + 写意图 + 点击提交，较紧。设计虽在写意图前超时失败（安全）并回到 `WATCH` 可在快速读页期重试，但若每次都超过 5 秒，整个 30 秒放号窗口可能反复“选中→超时清高亮”，始终提交不出去。
- **现实影响**：可用性/命中率风险，尤其放号窗口只有 30 秒时；不影响安全性（不会误提交、不会重复提交）。
- **建议处理口径**：把 5 秒定位为“无服务端重绘时的本地预算”，或经 P-3/P-4 实测选中重绘耗时后，把整个选中+提交预算放宽到 8~10 秒（仍远小于 30 秒窗口），写意图后提交核对的 60 秒不变；同时在设计/需求中明确“写意图前超时安全放弃并在窗口内重试”的行为已被验收覆盖。若维持 5 秒，应在 P-3/P-4 归档中记录真实选中耗时作为依据。
- **是否阻塞实现**：否。

#### RC1-07（P2）时钟“最多晚 uncertainty ≤1.5s”与保守下界的最坏延迟（约 2×uncertainty ≤3s）不一致

- **级别**：P2
- **位置**：
  - `docs/technical-design.md` §6.2（L413：“触发类 … 必须 `now_lb >= 目标时刻` 才动作（最多晚 `uncertainty ≤1.5s`，绝不提前）”）、§10（L873：“最多晚 uncertainty ≤1.5s”）、§20 风险 10（L1613：“最多晚 1.5s”）
  - 同一 §6.2 定义：`now_lower() = now - uncertainty`（L404 附近方法定义）、L409 `server_epoch = Date_epoch + 0.5 + rtt/2`、`uncertainty = 0.5 + rtt/2`
- **问题**：动作触发条件是 `now_lb = estimate - uncertainty >= target`。若锚点估计误差最坏达到 `uncertainty`（`estimate = true + uncertainty`），则实际触发时真实时间最多为 `target + 2×uncertainty`；按 `uncertainty ≤1.5s` 最坏可晚约 3 秒（典型无偏/误差小时约 `uncertainty`）。文档写成“最多晚 uncertainty ≤1.5s”偏乐观，验收口径会与实际行为不符（虽然 3 秒相对 30 秒窗口影响有限）。
- **现实影响**：放号刷新最坏可能晚于 T 约 3 秒（仍在 T+30 秒快速读页窗口内），不会提前抢跑；但若验收按“≤1.5s”检查会误判失败，或让人误以为上界是 1.5 秒。
- **建议处理口径**：改写为“最坏晚 `2×uncertainty ≤3s`（锚点误差居中时约 `uncertainty`），绝不提前”，或通过更严格的锚点定义/误差口径把上界重新推导为 ≤1.5s 并同步修改实现；建议同时对“预热/放号刷新实际发起时刻”在验收中允许 ≤3s 偏差。
- **是否阻塞实现**：否。

#### RC1-08（P2）`min_advance_days` 公式仍标注“待用户确认”，实现前需冻结口径

- **级别**：P2
- **位置**：
  - `docs/requirements.md` §5.3 配置表（L142）、§15.2（L446：“此为默认口径，待用户确认（若用户本意是‘新预约距今天至少 N 天’可调整公式）”）
  - `docs/technical-design.md` §20 风险 5（“按默认口径实现，配置项单一公式入口（`filter.py`），待用户确认后如需改口径只改一处”）
- **问题**：改签筛选的核心比较公式（`new_date <= current_date - N 天` 还是 `new_date >= today + N 天`）尚未由用户最终确认。虽然设计已收敛为单点配置、两处文档一致，但产品语义未定。
- **现实影响**：若用户本意是“新日期距今天至少 N 天”，而按默认“新日期 ≤ 当前预约日期 − N 天”实现，改签筛选会选出不满足用户预期的日期；改签默认关闭且受 P-2 门槛约束，短期不影响非改签守候，但会导致改签验收返工。
- **建议处理口径**：进入 `filter.py`/改签实现前，由用户明确选择公式并同步 requirements §15.2/配置说明（仅改一处常量或条件表达式）；若暂时不确定，保持改签默认禁用并明确该项为改签启用前待确认项。
- **是否阻塞实现**：否（非改签主链不受影响；改签启用前必须确认）。

#### RC1-09（P2）实现体量偏大，存在过度设计导致落地周期/缺陷面扩大的风险

- **级别**：P2
- **位置**：`docs/technical-design.md` 全篇（1634 行、约 10+ 模块、`release_state.json` 多窗口持久化、RouteTracker 校准、双领馆切换间隔、改签适配器、`Page.begin_action/wait_after_action` 新文档身份、约 28 条验收 + 大量指定单测）、§21 实现顺序（L1601 起 7 个里程碑）
- **问题**：面向“本机单人工具”的定位，设计的持久状态机、跨重启窗口标志、路线校准、双领馆、改签适配器、真实点击边界与失败矩阵相当庞大。虽然都源于前几轮对抗评审补洞，且硬约束（不重复提交、代理不落家宽、人工验证）必须保留，但一次性实现全部内容会显著拉长首个可用版本，并增加实现偏离/状态组合缺陷的概率。
- **现实影响**：开发周期与维护成本高；状态组合（暂停恢复、窗口跨重启、多 missed、route 校准升级、改签重选）容易出现测试覆盖不到的边界 bug；但这些大多是 fail-closed 暂停，不会直接造成重复提交或直连。
- **建议处理口径**：按 §21 里程碑先交付“最小可用守候环”：单领馆 + 显式路线 + P-4 模板校准 + 代理/出口/登录/快速读页/意图 fsync/只读核对/恢复核对；把双领馆（P-3）、改签（P-2）、RouteTracker generic 校准升级等作为后续增量，按探针门槛逐项启用；确保每个增量不改变既有安全不变量，并用离线模拟站回归。不要为了简化而删除已定的硬约束或降低 fail-closed 标准。
- **是否阻塞实现**：否（实现顺序建议，非架构缺陷）。

---

## 三、已独立核验且未发现实质问题的现实风险点与依据

以下为本次复核中实际核对过的事实与文档一致性项，列出依据以供追溯（除上述已列问题外未发现新的实质问题）：

1. **硬约束在文档中未被放宽**
   - 依据：`requirements.md` §12.4 L336（白名单 + 全程固定代理 Relay，禁止直连/家宽）、§15.1 L437-441（OTP 人工、人机验证人工、意图先落盘、结果不明先核对不重复提交）、`technical-design.md` §7（Relay 无 `set_upstream` 回退、出口异常 `relay.stop()`）、§12（意图 fsync、`PRE_CLICK_SAFE_KINDS` 保留意图、60 秒只读核对不重复点）、§9（无自动打码/无 `NET_HEAL`）。复核中未发现任何建议绕过硬约束的语句。

2. **登录页 B2C / 条款 / KBA / OTP 能力与 meiqian 事实一致**
   - 依据：`meiqian/scripts/executor/step2_register/b2c.py`：`B2C_HOST="atlasauth.b2clogin.com"`、`handle_terms` 的 `#terms-conditions-confirmation`/`#confidentiality-agreement`/`#submit-agreement` 及 Power Pages 只认真实 CDP 鼠标事件的注释、`_login_kba_present`/`p[id^=kbq]`/`#kba{n}_response`、`_CAPTCHA_JS` 与 `_page_error` 选择器，均与设计 §9 引用一致；`_match_kba_answer` 的单答案兜底在需求 §5.1 L108 与设计 §9 中明确禁止复用，符合“多命中/未命中暂停”口径。
   - `technical-design.md` L601 明确条款勾选/提交用 `Page.real_click`（CDP `Input.dispatchMouseEvent`），与 b2c 注释一致；确认入口为普通站内链接允许 `calendar.js` 唯一 `.click()` 并标注不冒充真实鼠标点击。

3. **代理粘性 IP / 租约 / 出口新鲜度与现有实现一致**
   - 依据：`meiqian/scripts/local/check_iproyal.py` 密码侧拼接 `f"{base_pass}_session-{session}_country-{country}_lifetime-{lifetime}"`、`lifetime` 支持 1m~180m，与文档默认 `lifetime=180m`、密码侧参数说明一致；`meiqian/V2/verify_browser_wall/egress_health.py:10-11` `PROBE_INTERVAL=60`、`PROBE_MAX_AGE=60+25=85`，与设计 L533/L539 一致；`relay.py` 的 `lease_until`/`_expire` 与设计 §7 的 `RLock`+`Condition`+租约硬上限逻辑相容；设计明确承认 `V2/booking/worker.py` 原未接代理/Relay/出口监控（requirements §13 L350 与设计模块表均如实标注为“V3 必须新增接线”），未虚报复用。

4. **DrissionPage 4.1.1.4 API 与设计用法可落地**
   - 依据：本机只读检查 `/usr/local/lib/python3.14/site-packages/DrissionPage`：
     - `run_js(self, script, *args, as_expr=False, timeout=None)` 支持多参数脚本调用（`calendar.js` 的 `arguments` 三参契约可用）；
     - `get(self, url, show_errmsg=False, retry=None, interval=None, timeout=None)` 存在；`_d_connect` 在 `_load_mode == "none"` 时于 `Page.navigate` 后立即返回、不等待加载结束，因此设计提出的“新文档身份（nonce + `performance.timeOrigin`）不可省略”是现实必要措施，不是过度设计；
     - `set_load_mode`/`set_proxy`/`set_user_data_path`/`set_local_port`/`quit(timeout, force, del_data)`/`run_cdp`/`get_screenshot(full_page=...)` 均存在；
     - `set_proxy(f"http://127.0.0.1:{relay.port}")` 与 `browser_session.open_chrome` 现有用法一致，设计未使用不存在的 API。

5. **日历 DOM / 确认页 / 筛选语义与 `calendar.js` 源码一致**
   - 依据：`meiqian/V2/booking/calendar.js`：动作契约 `const [action, rule, pick] = arguments`、HTTPS + 官网 host 守卫、确认页 `generic/interview/waiver` 正则、`isPost` 多领馆名称匹配、`fields()` 表格/标签取值、`routeIssue` 路由校验、容量表头 `^(剩余名额|可用名额|Available|Slots Available)$` 与名额不足过滤、`date_only`/`staleTimes`/`month` 字段，均与设计 §8/§11/§12 的复用与扩展描述一致；`open_confirmation` 用 `follow()` 点击、`select_post` L120-122 行为与设计引用相符（`select_post` 重载假设的 P-3 缺口已单列为 RC1-04）。
   - 设计明确 generic 确认页在 `route_verified=false` 时不得判成功（`"auto"` 绝不作为已核实路径），与 `calendar.js:21-24,87` 原逻辑相比是安全的收紧。

6. **改签能力如实界定为“仅本地演示站点实现 + P-2 门槛”**
   - 依据：`meiqian/V2/Step-OFC/` 为 mock/演示站点（无真实改签实现）；需求 §15.0 P-2 要求人工走真实官网流程并归档 `probes/P-2.json`（`result="verified"`），设计 §13 通过 `ProbeConfiguredAdapter` 与 P-2 必填观察字段（`entry`/`confirmation_detection`/`old_reference_check`/`supports_post_switch`）门控，且默认 `reschedule.enabled=false`。未发现把 mock 能力虚报为真实官网可用的表述。

7. **放号时间/刷新预算/持久化窗口逻辑与 meiqian 经验值一致**
   - 依据：`meiqian/V2/booking/release.py` 的 `WEEKLY` 放号时间表、`WARMUP=5m`、`WINDOW=30s` 与需求 §15.2/设计 §10 一致；`worker.py` 的 60 秒无进展看门狗与 `PRE_CLICK_STATES` 语义被设计 §14 沿用并扩展；设计新增 `state/release_state.json` 在导航前 fsync 置位（`release_attempted`/`late_recovered_used`），跨重启保持“每窗口至多 1 次导航、失败不二次刷新”，与需求 §8.4/§14.3 验收口径一致，核验未发现逻辑矛盾。

8. **时钟/防休眠/系统环境可执行性**
   - 依据：本机 `which caffeinate` → `/usr/bin/caffeinate`，`which pmset` → `/usr/bin/pmset`；设计 §5.5/§6 使用 `caffeinate`/`pmset -g assertions` 断言可行；时钟使用 `time.monotonic()` 锚点 + 保守 `now_lb/now_ub` 防提前抢跑方向正确。唯一具体缺陷是 `sntp` 路径与只读约束（已列为 RC1-02），以及上界措辞偏乐观（RC1-07）。

9. **意图 fsync / 结果不明只读核对 / 崩溃恢复闭环**
   - 依据：设计 §12.2-§12.5：提交前 `state.json` 意图 fsync；`PRE_CLICK_SAFE_KINDS` 只覆盖点击前已确认安全的 `access`/`payment_gate` 等分支；未知返回保留意图；确认页只接受终态且 `route_state.verified` 严格校验；20 秒打不开确认入口继续只读到 60 秒，不重复点击；重启 `RECOVERY` 仅只读核对 `pending_intent`，匹配才收尾、不明则暂停 `submission_unclear`。与需求 §12/§14.2 的“不重复提交、不明暂停”一致。

10. **探针归档门槛与人工验收模板**
    - 依据：`requirements.md` §15.0 要求 `probes/P-<n>.json` 且 `result="verified"`，设计 `load_probe()` §5.3 校验 `probe` 编号、`completed_at` 带时区、`account_fingerprint` 与 `result`，配置布尔不可绕过；P-1 profile_mode、P-2 reschedule adapter、P-3 双领馆（`modifies_application=false`/`group_preserved=true`/`recoverable=true`）门槛均在需求和设计中一致。`docs/manual-verification-log.md` 覆盖登录门槛、首屏/出口、既有预约/崩溃/单实例、放号窗口/重启恢复、异常/夜间、改签各场景（P-4 `portal_templates` 字段缺口已列为 RC1-01）。
    - 抽查 `docs/reviews/technical-design-round-4.md` 中 P2 提到“§12.1 仍直接 `inspect_calendar` 调用”，在 current V4 正文 §12.1（L1142/L1143/L1155）实际已统一为 `begin_action`/`wait_after_action`，该旧问题已按当前磁盘文本关闭，未受旧评审结论影响。

11. **现实时长风险未隐藏**
    - 首屏 20 秒 vs 实测 24 秒、命中 5 秒总预算 vs 两段重绘、时钟最坏延迟，均已在本报告 RC1-05/RC1-06/RC1-07 单独列出，未因“已多轮评审”而放过。

---

## 四、复核边界与未修改声明

- 本次仅新建/写入本文件 `docs/reviews/final-reality-check-round-1.md`。
- 未修改 `docs/requirements.md`、`docs/technical-design.md`、`docs/versions/` 下任何快照、`docs/reviews/` 下其它既有文件，以及 `/Users/liuli/github/meiqian` 的任何文件。
- 未访问真实官网（`usvisascheduling.com` / `atlasauth.b2clogin.com` 等），未调用真实代理或家庭 IP，未读取或打印任何密码、安全答案、OTP、代理凭据值。
- 未运行任何会触发真实网络/浏览器的实现代码；所有本机核验均为只读命令（二进制/文档/已安装包 inspection）。

**结论复述**：无 P0；存在 2 项 P1（RC1-01、RC1-02）与 7 项 P2（RC1-03 ~ RC1-09）；建议开工前先修订 2 项 P1 并对齐需求 P-4 说明与人工验证模板，其余可在实现过程中按里程碑处理。
