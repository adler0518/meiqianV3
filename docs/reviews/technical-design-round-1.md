# 技术方案 V1 对抗评审报告（Round 1）

> 评审对象：`docs/technical-design.md`（V1，1073 行）
> 对照基准：`docs/requirements.md`（定稿，L1-453）
> 事实核对：`/Users/liuli/github/meiqian` 只读抽查（未修改任何文件）
> 评审日期：2026-12-29

---

## ① 总评与明确结论

**结论：有条件同意。未达到共识，需修订 P0/P1 后复审。**

总体判断：方案在安全边界（只走固定代理 + `relay.stop()` 唯一断网手段、人工门、探针归档硬门槛、提交前 fsync 意图、只读核对不重复提交、状态原子写与崩溃恢复矩阵）上与需求高度一致，对 meiqian 的复用/改造/新增区分基本诚实，绝大多数需求条款都有落点，且给出了模块边界、线程模型和 28 条验收映射。

但按"完全符合产品需求"的标准，存在 **3 条 P0（阻塞）**、**9 条 P1（重要）**、**18 条 P2（非阻塞建议）**：

- **P0-1**：筛选选取算法把"当前已选日期的时段"直接配给"最早合格日期"，且最早日期无匹配时段时直接返回 `None`、不跳转下一日期，违反需求 §7.3/§7.4/验收 #16，常见场景（最早日期只有偏好外的时段）将永远无命中。
- **P0-2**：`calendar.js` 的调用契约（`(action, rule, pick)` 三参）与 `Rule` 负载未定义，且 `Rule` 缺少被移植 `calendar.js` 强依赖的 `post_en`，按设计字面实现会令日历动作整体失效（`rule` undefined / `post_missing`）。
- **P0-3**：确认页核对字段契约与基版 `calendar.js` 不一致（`confirmation` 返回值为 `{kind,date,time_slot,reference,route?}`，**没有 `post`**，且 generic 确认页**不返回 `route`**），按 §12.2"`post == intent.post`、`route == rule.route`"字面实现会把成功预约误判为 `confirmation_mismatch` 暂停。
- **P1 重点**：Relay `lease_until` 运行时更新机制在 meiqian 源码中不成立（`_expire` 线程只在构造即设租约时启动）；`load_mode="none"` 下 `page.get(timeout=20)` 不等待页面加载，放号刷新后可能读旧 DOM；双领馆 T-15 固定未落到页面切换、`late_recovered` 不切 post；P-3 未把"改选 post 会改动申请资料 → 放弃双领馆"做成归档字段与校验；时钟每次出口采样无 uncertainty 过滤重锚定，慢 RTT 可致提前抢跑；`late_recovered` 触发条件与需求 §8.7/验收 #14 不符；`login.js` 的 `home` 判据过弱；离线测试只做 JSON 契约样本、未真正执行被改造的 JS。

未发现与"硬约束"直接冲突的设计（无直连回退、无自动打码/过 CF/自动换 IP 调用、无布尔绕过探针）。上述问题均为可实现性/正确性/测试有效性问题，修订后可进入实现。

---

## ② 问题清单

### P0（阻塞）

#### TD1-01（P0）筛选 `pick()` 算法与需求不符：`.times` 错配日期、不跳转下一合格日期、`skipped` 状态缺失
- **位置**：`docs/technical-design.md` §11.2 L680-694（`pick()`）；§12.1 L711-714；§14.3 L869（引用 `len(skipped)` 但从未定义 `skipped`）
- **问题**：
  1. `pick()` 取 `days[0]` 后直接用 `sample["times"]` 做 `valid_time(day, t, rule, now)`。`calendar.js` 的 `times` 只属于页面**当前已选日期** `selected_day`；设计未要求 `sample["selected_day"] == day`，也未区分"日期列表"与"当前日期时段"，可能把 D2 的时段配给 D1，或误用 D2 的时段集合判断 D1。
  2. 当 `days[0]` 没有任何通过 `valid_time`（时段偏好、当天已过、名额不足）的时段时，`pick()` 直接 `return None`，**不会尝试 `days[1]`**。例如用户偏好上午、最早可约日期只有下午时段，而更晚日期有上午时段，本工具将永远不命中。
  3. 需求要求"过滤出符合全部条件的日期/时段，按规则排序取第一个"；meiqian `worker.py:341-355` 的语义是：选中 `days[0]` 后若无合格时段（`sample["times"]` 非空或 `full`）则 `skipped.add(day)`，下一轮取 `days[1]`，刷新后清空 `skipped`。设计完全缺少这一状态机。
- **依据**：需求 §7.3（L216）、§7.4（L217）、§7.7（L230）、§14.4 #16（L396）；meiqian `V2/booking/worker.py:341-355`（L341-355）、`calendar.js:143-179, 206-209`。
- **修改建议**：
  - 明确 `pick` 入参不变量：仅在 `sample.selected_day == day` 时使用 `sample.times`；`dates` 可排序筛选但时段只能对已选日期求值。
  - 引入 V3 的 `skipped_days`（按刷新周期/采样会话维护，`regular/warmup/release/late_recovered` 刷新及日历重渲染后清空，与 meiqian `skipped.clear()` 一致），`pick` 返回 `(hit, need_select_day, skip_day)` 三态：最早日期未选中 → `choose_day`；已选中但无合格时段 → 记录 `skipped` 后继续下一日期；否则给出最早合格 `Hit`。
  - 补充测试：最早日期只有偏好外时段、最早日期全部名额不足、最早日期当天时段已过、次早日期命中、`skipped` 在刷新后重置；与验收 #16 对应。

#### TD1-02（P0）`calendar.js` 调用契约与 `Rule` 负载缺失：三参未定义、`post_en` 缺失
- **位置**：`docs/technical-design.md` §8.2 L414（`run_js(script, action, params, timeout=5)`）；§11.1 L662-676（`Rule` 字段）；§12.1 L711-714（`inspect("choose_day", {...})`）；§18 L980（声称"复制+扩展"保留 calendar.js）
- **问题**：
  1. 被移植的 `calendar.js` 首行是 `const [action, rule, pick] = arguments;`（`calendar.js:2`），需要 **3 个** JS 参数；设计包装函数只描述 `(script, action, params, timeout=5)`，第 2 个业务参数为 `params`，没有 `rule`；若只传两参，`rule` 为 `undefined`，所有 `rule.route/rule.post/rule.names` 访问都会抛错（被 `run_js` 吞成 `None`，表现为永远"回复丢失"）。
  2. `calendar.js:25` 的 `isPost` 显式使用 `rule.post_en`：`[rule.post, rule.post_en, rule.post_en+" ("+rule.post+")", ...]`。设计 §11.1 的 `Rule` 只列 `posts`/`post`，**没有 `post_en`**；`rules.py:6` 的 `POSTS` 映射提供该字段，但设计校验/负载未要求。若页面领馆下拉文本为英文（如 `SHANGHAI`/`SHANGHAI (上海)`），会必然返回 `post_missing` → EXIT_ONLY 暂停。
- **依据**：`V2/booking/calendar.js:2, 25, 120-122, 155-209`；`V2/booking/rules.py:6, 30-34`；需求 §7.5（L220）、验收 #15/#16/#17。
- **修改建议**：
  - 定义专用调用封装 `inspect_calendar(action, rule, pick=None)`，明确将 `Rule` 序列化为 dict（必含 `post`、`post_en`、`names`、`route`、`route_verified`、`highlight` 等 `calendar.js` 实际读取的全部键），并用 DrissionPage 原生多参数传参（禁止字符串拼接 JS，避免注入与转义问题）。
  - 在 §11.1 `Rule` 增加 `post_en`（由 `POSTS` 表生成）并在 §5.4 配置校验/§11.2 构造处列出；补充"中文/英文/中英混合领馆选项"契约测试。
  - 明确 `login.js`（2 参）与 `calendar.js`（3 参）各自的调用签名，写入 §8.2 接口表。

#### TD1-03（P0）确认页核对字段契约不成立：`confirmation` 无 `post`，generic 确认页无 `route`
- **位置**：`docs/technical-design.md` §12.2 L734-737（`date==intent.date`、`post==intent.post`、`members` 集合、`reference`、`route==rule.route`）；§12.3 L749-750；§18 L980（仅说"保留确认页解析"）
- **问题**：
  1. 基版 `calendar.js:54-73` 的确认页返回为 `{kind:"confirmation",date,time_slot,reference, ...(observed?{route:observed}:{})}`，**不返回 `post`**（`post` 只在内部 `posts.every(isPost)` 校验）；设计 §12.2 要求 `post == intent.post`，按字面实现永远缺字段。
  2. `route` 仅在标题命中 `interviewConfirmation`/`waiverConfirmation` 时返回（`observed`）；标题为 generic（`预约确认单`/`Appointment Confirmation`）时 `observed=""`，**不返回 `route`**（`calendar.js:54-57, 72`）。设计要求"`route` 与记录的 `rule.route` 一致（脚本 `route_mismatch` 会先返回）"，但 `routeIssue` 对 generic 标题不会返回 `route_mismatch`（`planned!=auto` 且 `route_verified=true` 时直接放行，返回值没有 route）。按字面比较 `sample.get("route") != rule.route` 会把成功预约判为 `confirmation_mismatch` 暂停。
  3. meiqian `worker.py:300` 的处理是 `route = sample.get("route") or rule["route"]`；V3 设计未保留该 fallback。
- **依据**：`V2/booking/calendar.js:14-24, 54-73`；`V2/booking/worker.py:297-302`；需求 §11.1（L314）、验收 #15（L395）。
- **修改建议**：
  - 在 V3 `calendar.js` 扩展说明中显式规定：`confirmation` 必须返回规范化的 `post`（即已校验通过的 `rule.post`）以及 `route`（`observed || rule.route`，generic 标题在 `route_verified=true` 时回填已记录路径）；若暂不扩展 JS，则 Python 侧按 `sample.get("route") or rule.route` 处理，且 `post` 缺失视为 `unverified_confirmation`。
  - 增加 generic 确认页、specific 确认页、领馆英文名、route_mismatch 四个契约测试；并把确认页返回字段写入 §12.2 的输入契约表。

---

### P1（重要）

#### TD1-04（P1）Relay `lease_until` 运行时设置/更新路径在 meiqian 实现中不成立，且设计自相矛盾
- **位置**：`docs/technical-design.md` §6 步骤 8 L316、§7.1 L351-353（"V3 不使用 `set_upstream`"）、§7.3 L384（"通过 `set_upstream` 同参更新或构造时传入绝对时间"）
- **问题**：
  1. meiqian `Relay.start()` 只有在 `self._lease_until is not None` 时才启动 `_expire` 线程（`relay.py:98-100`），`_expire` 内 `deadline is None` 直接返回（L108-109）。设计 §6 步骤 8 说"启动 Relay（lease_until=None 先不设租约）"，首次采样后再"设置/覆盖"——若通过改属性或 `set_upstream` 设置，**`_expire` 线程不会启动**，到点自停兜底失效。
  2. `set_upstream()`（L71-88）虽更新 `_lease_until`，但它会断开全部存量连接；且设计 §7.1 又说"不使用 `set_upstream`"，两处矛盾。启动自检期间虽暂无线程外连接，但该路径不可靠。
  3. `_track()` 使用墙钟 `time.time()`（L130）；设计调度全部使用 `Clock.now()`/monotonic，若本机墙钟跳变（或时钟偏移估算前）会导致租约提前/延后触发。
- **依据**：`V2/verify_browser_wall/relay.py:58-101, 103-115, 128-132`；设计 §6 L316、§7.3 L384。
- **修改建议**：
  - 在移植的 `Relay` 增加线程安全的 `set_lease(deadline_mono_or_epoch)`：在锁内更新租约并在 `_expire` 线程未启动时启动之；或者首次采样后重建 Relay（会更换本地端口，需要同步更新 Chrome 代理，不推荐）；更简单：`_expire` 改为由 `set_lease`/`start` 统一启动、循环读取可变租约（沿 meiqian L104-115 的续期复核思路）。
  - 租约基准改用 `time.monotonic()`（进程内），与预算/硬上限一致；删除"通过 `set_upstream` 更新租约"的表述，并说明 V3 的 `set_upstream` 永不调用（可加静态检查）。

#### TD1-05（P1）`set_load_mode("none")` 下 `page.get(timeout=20)` 不等待页面加载，刷新/导航失败语义与快速读页会读旧 DOM
- **位置**：`docs/technical-design.md` §8.1 L407（`set_load_mode("none")`）；§8.2 L413（`Page.get` 仅调用 `page.get(url, retry=0, timeout=timeout)` 并声称异常/超时向上抛）；§8.4 L427；§10.3 L586-587（刷新失败判定与"刷新后 `observe_page`"）；§12.1 #5
- **问题**：
  1. meiqian 的 `owned_browser`/`open_chrome` 均设置 `load_mode="none"`（`V2/step2/browser_session.py:95`、`browser_session.py:184`），此时 `page.get(..., timeout=20)` 在导航发起后即返回，**不会等待加载完成，也不会因加载超时抛错**；页面加载失败通常体现为后续分类器读到 `chrome-error://`（`site_check.classify_page` → `network_error`），或读到 `loading`。
  2. 设计 §8.2 声称 `Page.get` 会因超时抛 `PageNetworkError`，但未定义"哪一步等待、等待多久、读到 loading 怎么办"。按字面实现：
     - 首屏：§8.4 有一句"渲染页分类器等待就绪，上限 20 秒"尚可兜底；
     - 放号/预热刷新：§10.3 说执行 `page.get(CALENDAR_URL)` 后直接"刷新后 `observe_page`"并进入本地读页——若导航尚未完成，`inspect` 读到的是**旧页面 DOM**（旧日历），在放号窗口内可能基于旧数据选择/点击（页面正在卸载，点击结果不可预测），或把 `loading` 误当正常；
     - 要求 §12.6"单次页面加载超时 ≤20 秒"与 §9"页面加载/刷新网络错误单次即暂停"无法被可靠触发。
- **依据**：`V2/step2/browser_session.py:78-99`、`V2/verify_browser_wall/browser_session.py:184`、`V2/booking/worker.py:381-391`（meiqian 靠后续 `inspect` 轮询 `loading` 状态）；需求 §9 补充规则（L293）、§12.6（L339）、验收 #12/#20。
- **修改建议**：
  - 将 `Page.get(url, deadline=20s)` 定义为：发起 `page.get(url, retry=0, timeout=20)` → 随后 `wait_page` 每 0.25s `observe_page`，直到分类为终态（`ready/blocked/network_error/site_error` 或日历动作所需的 `calendar/empty/...`）或达到 20s 墙钟/单调时限；超时、`network_error`、导航异常统一抛 `PageNetworkError`（或返回明确分类），由调用方按"单次即暂停"处理。
  - 首屏、登录后导航、预热刷新、放号刷新、`late_recovered`、`open_calendar` 全部走该封装；并明确"刷新命令发出后到页面就绪前不进入本地读页/不执行选择动作"。
  - 补充离线测试：`FakePage` 模拟 get 后先 `loading` 后 `calendar`、get 后永远 `loading` 超时、get 后 `network_error`；断言放号刷新在 loading 期间不执行 `inspect/pick`。

#### TD1-06（P1）双领馆"放号前 15 分钟起固定到下一放号领馆"未落到页面，`late_recovered` 也不切 post
- **位置**：`docs/technical-design.md` §10.2 L546-556（`approaching` 只计算 `target`，"切换只发生在某个刷新周期开始时"）；§10.4 L592-598（就位检查"纯本地，不刷新"）；§10.7 L643（`refresh_once(CALENDAR_URL, kind="late_recovered")`）
- **问题**：
  1. 需求 §7.5（L221）与验收 #17 明确"放号前 15 分钟（就位检查）起，把页面固定到下一个即将到放号时刻的领馆，直到窗口结束后才允许切换"。设计在 T-15 只计算逻辑 `target`，**不切换页面**；若当前页在另一领馆，`target` 直到下一次普通刷新或 T-5 预热才会通过 `select_post` 落到页面（§10.3 还允许把普通刷新顺延到预热时刻）。这期间（最多 10 分钟）就位检查检查的是错误领馆页面，且若人工门跨越 T-15~T-5，窗口时可能仍在错误领馆。
  2. 若 T-5 预热/窗口刷新因暂停未发生，恢复时 §10.7 的 `late_recovered` 只做 `refresh_once(CALENDAR_URL)`，**没有任何 `select_post` 到 target 的动作**；在双领馆下会在错误领馆的日历上读页/尝试提交（若目标领馆本有号），或漏掉目标领馆放号。
  3. `fixed_until` 变量定义后未使用；`select_post` 作为刷新后如何等待官网重载（`wait_page`）与重新核对团体/领馆未写明。
- **依据**：需求 §7.5（L218-221）、§8.3（L243）、§14.4 #17（L397）；meiqian `calendar.js:120-123`（`select_post` 仅 dispatch change，不等待加载）。
- **修改建议**：
  - 明确"固定"的落地点：在 T-15 就位检查时若 `page_post != approaching_target`，立即执行一次 `select_post`（作为该周期的切换请求，遵守"两次切换至少间隔一个完整刷新间隔"，不计入放号窗口内；若距上次切换不足一个刷新间隔则记录例外并顺延到允许时点，但必须早于 T-5 预热）；或明确要求预热刷新必须完成 `select_post` 并等待加载成功，窗口内 `late_recovered` 前若页面不在 target 则只允许先切 post 再刷新一次（仍算 1 次 late_recovered 导航）。
  - `late_recovered` 的刷新动作改为"确保 target post（必要时 select_post）→ 等待加载 → 1 次刷新"；`select_post` 后统一 `wait_page` 并重新执行团体/领馆/路径校验。
  - 补充测试：双领馆 + 页面初始在 B + approaching A 在 T-15 切换；T-5 前暂停且恢复落在窗口内时页面不在 target 的行为；快速读页期不切换。

#### TD1-07（P1）P-3 探针门槛未把"改选 post 会修改申请资料则必须放弃双领馆"变成可校验的归档字段
- **位置**：`docs/technical-design.md` §5.3 L280-284（`load_probe` 只判 `result=="verified"`）；§10.2 L557（只写"若探针 P-3 观察到会改动申请资料 → 需求规定必须放弃双领馆"）；§20 L1050
- **问题**：需求 §7.5（L220）把"若发现改选 post 会修改申请资料，则必须放弃双领馆"列为硬规则；§15.0 P-3 的通过标准是"确认是否改动申请资料/团体/路径、是否可恢复、请求量变化"，归档含 `observations`。但设计门槛只检查 `result=="verified"`，**没有任何 `observations` 字段定义与校验**；若 P-3 标记 `verified` 但实际观察到"修改申请资料"，配置 2 个领馆仍会被放行，直接违反需求。同理"是否可恢复"也未纳入校验。
- **依据**：需求 §7.5（L220）、§15.0（L431）、验收 #17（L397）；设计 L280-284、L1050。
- **修改建议**：
  - 在探针 schema 中为 P-3 增加必填 `observations` 字段，例如 `modifies_application: false`（或 `side_effect: "none"`）、`group_preserved: true`、`recoverable: true`，并将 `load_probe`/双领馆门槛改为：`result=="verified"` 且这些字段为安全值才允许 `posts` 长度 2，否则自检失败并提示"P-3 观察到改选 post 会改动申请资料，必须放弃双领馆"。
  - 补充离线测试（P-3 verified 但 modifies_application=true → 拒绝；字段缺失 → 拒绝；字段齐全 → 放行）。

#### TD1-08（P1）时钟运行中每次采样无 uncertainty 过滤重锚定，可能提前触发放号刷新；跨线程更新锚点无保护
- **位置**：`docs/technical-design.md` §6 步骤 10 L325-328（`offset`/`uncertainty` 计算）；§6.10 L338（`apply_egress_sample` 刷新锚点）；§7.3 L377（EgressMonitor 调用 `clock.apply_egress_sample`）；§10.3 L584-585（临近 `r.at` tick 0.1s、不提前抢跑）
- **问题**：
  1. 启动时设计会取两次采样中 `uncertainty` 较小的一次；但运行中 EgressMonitor **每次成功采样只要带 `Date` 头就重锚定**，没有 `uncertainty` 门槛、没有最小 RTT 过滤、没有平滑。出口采样走住宅代理，RTT 波动大（meiqian 注释提到首请求耗时长，`browser_session.py:194`）；一次耗时 6s 的采样给出 `uncertainty=3.5s`，`server_epoch` 最多高估 ~3s，会让 `Clock.now()` 瞬间前跳数秒，**在放号时刻前触发 `release_refresh`**，违反需求 §8.4"不提前抢跑"与验收 #12（`FakeClock` 测试发现不了）。
  2. 同理可能跨过 `release_at+30s` 边界、影响"当天已过时段"判断（`valid_time` 用 `clock.now()`）与 23:00/07:00 夜间边界。`Date` 头只有秒级精度本身已带 ±0.5s（加半 RTT 误差）。
  3. `EgressMonitor` 线程直接改写 `Clock` 锚点，主循环并发读取；设计未说明锁/原子快照。
- **依据**：设计 L325-328、L338、L342、L377、L584；需求 §5.5（L171）、§8.4（L245）、§8.8（L259）、验收 #5/#12。
- **修改建议**：
  - 只接受 `uncertainty ≤ 1.5s`（可配置，且必须包含事件采样点 `<=10s` 内的低 RTT 样本）的采样重锚定；或维护滑动窗口内 `uncertainty` 最小的锚点（仅在更优时替换），避免慢样本拉偏。
  - 放号触发改用"服务器可靠下界"：`now_lower_bound = now - uncertainty`；仅当 `now_lower_bound >= r.at` 才刷新（最多晚 uncertainty，不提前抢跑）；窗口结束/时间偏好/夜间边界同理使用保守方向或显式容忍度。
  - `Clock.apply_egress_sample` 用锁或不可变 `(anchor_mono, anchor_server, uncertainty)` 元组原子替换；离线测试注入"慢 RTT 样本使 offset 前跳"场景并断言不提前刷新。

#### TD1-09（P1）`login.js` 的 `home` 判据过弱，可能把未登录公开首页误判为已登录并跳过登录
- **位置**：`docs/technical-design.md` §9.1 L468（"home：官网首页（有 开始申请/继续申请/continue application 或有 signout）"）；§9.3 L500（`home/schedule` → 登录完成）
- **问题**：`usvisascheduling.com/zh-CN/` 公开首页本身就有"开始申请/继续申请"类引导文案/入口；meiqian 的两个已实测判据都更严格：`site_check.py:127-133` 要求 `has_signout` 且正文非纯 signout；`b2c.py:125-149 authenticated_app_page()` 用 `a[href*="/applicant_details/application_details"]` 或 `/signout|/logout` 或 `a.dropdown-toggle[title]` 文本前缀匹配。按设计字面，登录态过期落到公开首页时 `inspect.kind == "home"` → 设计认为"登录完成，转 RECOVERY"；RECOVERY 随后读取不到现行预约/日历，可能暂停 `indeterminate`（安全但不满足需求 #6 自动登录，且掩盖真实原因）。另外 `login.js` 的 `login_form` 优先级在 `home` 之后，若公开页同时含"开始申请"和登录入口不会被识别为 `login_form`。
- **依据**：`scripts/executor/step2_register/b2c.py:125-149`；`V2/verify_browser_wall/site_check.py:126-135`；需求 §6.3（L189）、§14.2 #6/#10。
- **修改建议**：
  - `home`/已登录判据改为复用 `authenticated_app_page` 的正信号（`applicant_details` 链接、`/signout|/logout`、`dropdown-toggle[title]` 匹配）之一，且排除存在 `#signInName/#password` 或当前 URL 为 `/SignIn` / `atlasauth` 登录域的情况；未登录公开首页归类为 `login_landing`/`login_form` 并进入登录流程。
  - 增加测试：公开首页（含"开始申请"按钮、无 signout/applicant 链接）→ 不判已登录；已登录首页（有 applicant_details 链接但无 signout）→ 判已登录。

#### TD1-10（P1）`late_recovered` 触发条件与需求 §8.7/验收 #14 不符；刷新失败标志时序可导致窗口内二次刷新
- **位置**：`docs/technical-design.md` §10.7 L638-653（`if r.at <= now < r.end and not release_refresh_done(r.at)`；L643-646；L653 例外说明）
- **问题**：
  1. 需求 §8.7（L257）与验收 #14（L391）规定："恢复时用当前绝对时间判定：若 `now ∈ [release_at, release_at+30s]` → 立即刷新 1 次并记录 `late_recovered=true`（唯一允许的窗口内额外刷新；该刷新失败/超时按 §9 单次暂停，不二次刷新）"。设计却以 `not release_refresh_done(r.at)` 为前提，并在 L653 明确"若暂停发生在放号后刷新已做、快速读页期内被验证打断：恢复时若仍在窗口内直接回本地读页，不触发 late_recovered"。这是**直接违反** §8.7/§8.4 例外（"人工验证在快速读页期内恢复时的 1 次 late_recovered 刷新"），验收 #14 的"在 release_at+30s 内恢复 → 恰好 1 次 late_recovered 刷新"会失败。
  2. 伪代码中 `late_recovered_used_at = r.at` 在刷新前设置，但 `release_refresh_done(r.at) = True` 写在 `refresh_once(...)` 之后；若刷新失败/超时按 L645"单次暂停"提前退出，`release_refresh_done` 仍为 `False`。恢复后（即便 `late_recovered_used_at == r.at` 阻止了分支内刷新）主循环的 `due_action` 仍可能看到 `release_refresh_done(r.at)==False` 且 `now < r.end` → 再次触发 `release_refresh`，形成窗口内**第二次导航**，违反"不二次刷新"与"快速读页期仅允许 1 次 late_recovered"。
  3. "恢复"的判定需区分"暂停/人工门 episode"；用 `late_recovered_used_at`（按 release 记）与"每次恢复最多 1 次"的口径需写清（同一窗口内如果二次暂停恢复不得再刷）。
- **依据**：需求 §8.4（L247）、§8.7（L257）、验收 #12/#14（L389, L391）；设计 L638-653。
- **修改建议**：
  - 恢复逻辑改为以"恢复事件"驱动：离开 `MANUAL_WAIT`/`PAUSED`（或重启恢复）且 `now ∈ [r.at, r.end)` 时，若该 release 的 `late_recovered_used_at != r.at` → 置位（先持久化/置 `release_refresh_done=True`）→ 执行恰好 1 次 `late_recovered` 刷新（含 TD1-06 的 target post 保证）；刷新失败/超时 → 进入单次暂停，且此后本 release 不再触发任何 `release_refresh`/`late_recovered`（`now` 过期后按 `missed` 计）。
  - 刷新动作的 `*_done` 标志必须在发起副作用前置位（至少失败时也置位），并在 `due_action` 中排除已置位的 release；伪代码要给出状态转换表。
  - 增加测试：放号刷新已完成后、快速读页期内暂停并在窗口内恢复 → 恰好 1 次 late_recovered；late_recovered 失败后再次恢复/继续 → 0 次额外刷新并暂停；暂停前跨入窗口 → 1 次；窗口外恢复 → missed 且 0 次。

#### TD1-11（P1）离线测试只提供 `calendar.js`/`login.js` 契约样本，未真正执行被移植与扩展的 JS
- **位置**：`docs/technical-design.md` §19.1 L996-1003（`FakePage`、`tests/fixtures/` JSON 样本）；§19.2 L1024-1027（`test_calendar_capacity_absent_not_full（JS 契约样本）`、`test_highlight_reattach（JS 契约 + 提交路径回归）`）
- **问题**：V3 对 `calendar.js` 做了实质性扩展（多领馆 `select_post`、提取 `post`、`appointment_status`、`full` 修正、高亮/提示条注入与重贴），对 `login.js` 是重写（captcha/OTP/条款/KBA）。但离线测试只 mock `run_js` 返回 JSON，**没有任何执行真实 JS 的测试**；这些扩展的 bug 无法被发现（例如 TD1-02/03 的字段契约、`select_post` 对英文选项、高亮节点重新贴回、`fields()` 是否被 banner 干扰、`calendar.js` 的 `no slot` 判空、提交前 `changed` 分支）。验收 #16/#17/#18/#28 要求"离线模拟站/临时状态目录回归覆盖核心逻辑"——fixture 不是模拟站，映射表存在过度声明。
- **依据**：需求 §12.7（L341-342）、验收 #16-#18（L396-398）、#28（L417）；设计 §19.1-19.2。
- **修改建议**：
  - 增加"离线模拟站"层：在 `tests/fixtures/pages/` 放与真实页面 DOM 结构一致的本地 HTML（含 jQuery-UI 风格日历、团体成员、领馆下拉、名额表头、确认页、条款页、KBA 页、captcha/OTP 占位），用本机 Chrome + `file://`（或 `http://127.0.0.1` 临时静态服务器，测试环境仅循环地址且不经代理/不访问白名单外域名）通过 DrissionPage 执行真实 `calendar.js`/`login.js`，覆盖：中文/英文领馆选项与 `select_post`、名额列有/无、`date_only`、确认页 generic/specific 与 `post`/`route` 字段、高亮重贴与 `pointer-events:none`、提交前 `changed`、条款真实点击、KBA 精确/包含/多命中、captcha/OTP 识别；测试使用独立 `--user-data-dir` 并禁用网络（阻断导航到非本地）。
  - 若不想在测试引入 Chrome，可用 Node（开发机已有）或纯 Python DOM 解析做 JS 逻辑单测，但必须执行真实脚本源码而非手写样本。

#### TD1-12（P1）改签提交前核对时序、双源比对字段与需求不一致
- **位置**：`docs/technical-design.md` §13.3 L821（顺序改为 ①核对当前预约未变化 → ②选中 → ③写意图 → ④提交）；§13.2 L812（比对 `current_appointment（post/date/time/reference）` 与 `reschedules_remaining`）；§5.4 L294（`current_appointment ... 与配置 members/posts 一致`）；§13.3 L821 残留草稿"清不确定态？"
- **问题**：
  1. 需求 §7.6（L226）要求"提交前发现原预约 reference 已变化 → 暂停"。设计把 `verify_current` 放在**选中日期/时段之前**，从核对到写意图/点击提交之间有数秒（含页面重渲染、等待选中），窗口内 reference 若变化（例如人工在官网另改了预约）仍会提交；应在写意图前（最好紧邻提交点击前）再次只读核对。
  2. 需求 §5.3（L145）要求"再次启动时若配置值与状态值不一致 → 暂停，要求人工确认采用哪个（不会静默回滚次数）"。设计 §13.2 比对字段少了配置中的 `time_slot`、`members`，状态与配置在这些字段不一致时会被静默忽略。
  3. §5.4 #7 把 `current_appointment` 要求"与配置 `posts` 一致"——若改签目标领馆与当前预约领馆不同（如现约广州、想改约上海），可能被启动校验拒绝；需求只要求 `current_appointment.post` 合法，未要求属于目标 `posts`。
  4. L821 留有"清不确定态？"草稿句，方案文本需清理并给出确定顺序。
- **依据**：需求 §5.3（L141-145）、§7.6（L222-229）、§13 改签清单（L363）；设计 L294、L812、L821。
- **修改建议**：
  - 顺序定为：选中新日期/时段 → **再次 `verify_current` 只读核对当前预约与旧 reference 未变化（含成员/post/date/time）** → 通过才 `set_pending_intent`（fsync）→ 立即提交；若期间变化或不确定 → 不写意图、暂停。
  - 双源比对字段统一为 `post/date/time_slot/reference/members` 全量比较（配置缺省明确规则）；`current_appointment.post` 只校验为五城之一，不强制等于目标 `posts`；更新相关测试。

---

### P2（非阻塞建议）

#### TD1-13（P2）普通刷新计时基准自相矛盾，且临近预热可能出现 1 秒内两次刷新
- **位置**：`docs/technical-design.md` §10.3 L564（`next_regular_due_mono = 上次刷新 + 300 ± jitter`）、L577（"若加抖动后落到 `>= r.at - warmup` 则顺延到预热时刻"）vs §16.2 L943（"T+30s 普通节奏下一个刷新 = T+30s + 5m ± 30s 抖动"）
- **问题**：按 §10.3 把 `release` 刷新（T）计为上次刷新，则下次普通刷新是 `T+5m±`；按 §16.2 则是 `T+30s+5m±`，差 30 秒。另普通刷新若落在 `T-5m-ε`（例如 T-5:01 之前 1 秒）不会被顺延，紧接着 T-5 预热刷新，形成 1 秒内两次请求，与"安全低频/不猛刷"不符。
- **建议**：统一以"窗口结束（T+30s）"作为下次普通刷新的计时锚点并写入 §10.3；普通刷新若落在 `[r.at-warmup-安全余量, r.at-warmup)`（建议余量 ≥ jitter 或 60s）内直接顺延到预热时刻，测试断言两者间隔。

#### TD1-14（P2）"暂停期间不推进轮询等节奏计时"未落地
- **位置**：`docs/technical-design.md` §10.7 L635、§10.3 L564；需求 §8.7（L256）
- **问题**：设计用 monotonic 的 `next_regular_due_mono` 计时，暂停期间时间照走，恢复后（窗口外）会立刻触发一次 `regular_refresh`，与"暂停期间不推进轮询等节奏计时"字面不符（且恢复即刷新可能与恢复检查叠加）。
- **建议**：恢复时按暂停时长顺延 `next_regular_due_mono`（或明确记录"暂停期间冻结，恢复后至少留半个间隔"），并在测试中验证；窗口内恢复由 TD1-10 的 `late_recovered` 单独管辖，避免叠加。

#### TD1-15（P2）配置校验清单缺项与默认推导未写明
- **位置**：`docs/technical-design.md` §5.2 L256-261、§5.4 L286-296
- **问题**：未校验/说明：`session="fixed"` 时 `fixed_session` 必填非空；`max_session_minutes` 缺省应按 `lifetime_minutes - 30` 推导而非固定 150（用户改 lifetime 时）；`lifetime_minutes` 下限需保证硬上限 > 0（`lifetime-5≥1`，即建议 `lifetime≥6` 且 `max_session_minutes≤lifetime-5`、合法范围非空）；`night_rest.start/end` 格式与 `start != end`；`account.username`、`security_answers`、`USVISA_PASSWORD` 非空；`reschedule.enabled=true` 时启动期校验 `probes/P-2.json.observations.adapter` 必需字段存在（避免跑到命中才失败）。
- **建议**：在 §5.4 补齐逐项校验表与错误文案，并加离线测试。

#### TD1-16（P2）就位检查提示缺"距放号剩余时间"；部分异常提醒级别未明确
- **位置**：`docs/technical-design.md` §10.4 L592-599；§14.2 L847-849
- **问题**：需求 §8.3（L243）要求就位检查未就绪时"提前触发人工验证并提示距放号剩余时间"；设计未在 MANUAL_WAIT 消息/状态中写入剩余时间。§14.2 首屏 `network_error` 需求要求"强提醒"（§9 表 L270），设计表只写"提示"；自检失败"终端 + 通知"在夜间静默下的级别需统一。
- **建议**：就位检查/预热前的 MANUAL_WAIT 消息模板含 `距放号还有 X 分 Y 秒` 并进 `status.detail`；明确各场景 alert level（strong/critical）与夜间静默规则。

#### TD1-17（P2）登录状态机文本与部分时限待清理/校正
- **位置**：`docs/technical-design.md` §9.3 L507（"只填不提交时？"草稿）、L507（LOGIN_WAIT ≤30 秒）vs L514（总时限 45 秒）；L513（等待 `#submit-agreement` 可用 ≤15 秒、离开条款页 ≤20 秒）；L503（captcha 状态可先填账密）；§9.1 L449（`prefilled` 仅 username）
- **问题**：
  1. 30s 与 45s 两处不一致；草稿句需删除。
  2. meiqian `handle_terms` 实测等待 `#submit-agreement` 可用 45 秒、离开条款页 60 秒；设计收紧到 15s/20s，慢网络/住宅代理下可能误暂停（要求"失败则暂停"允许，但应与实测一致或给出依据），建议恢复至接近实测值（如 45s/60s，仍受全局预算约束）。
  3. captcha 状态下"若登录表单可填且为空/匹配，可先填账号密码（不点提交）"与需求"暂停自动操作"存在口径张力；建议不做自动填充（让人类在窗口完成）或在需求确认后保留并写入状态说明。
  4. `login.js` inspect 的 `prefilled` 只展示 username；正文却要求 `#password` 同规则检查（portal.js:148-149）。需在 schema 增加 `prefilled.password` 标记（只返回"非空/与配置是否一致"，不返回明文）。
- **建议**：统一超时值、清理草稿、补 `prefilled.password`；明确 captcha 期间是否允许预填并测试。

#### TD1-18（P2）RECOVERY 的 `appointment_status` 算法与字段规范化未定义；证据/高亮收尾缺项
- **位置**：`docs/technical-design.md` §12.5 L772-775；§12.2 L735；§15.3 L904-906；§15.4 L912
- **问题**：
  1. 新动作 `appointment_status` 只给了返回枚举（`confirmation/has_confirmation_link/no_appointment/indeterminate`），未定义判定信号：`no_appointment` 的"可识别 home/calendar"具体选择器/文案、如何区分"页面未渲染完成"与"确实无预约"、确认链接匹配用 generic 还是 route 专用、`members` 如何读取（确认页才有所选成员）、`post` 中文/英文规范化（`intent.post` 为中文，页面可能英文）。误判 `no_appointment` 会放过本应暂停的"来源不明"分支。
  2. 证据清单没有把最终 `state.json` 副本放入 `runs/<ts>/`（需求 §11.2"最终状态 JSON"）；`state-snapshots` 仅异常时写。
  3. 高亮/提示条在选中失败回 `WATCH`、暂停、意图清除时未定义是否清除（当前会残留"正在提交"横幅误导人工）。
- **建议**：在 §12.5 给出 `appointment_status` 的 DOM/文案判据表、正负信号与超时映射 `indeterminate`；确认 `confirmation` 返回规范化 `post` 与 `members`；证据补 `state.json` 快照；定义 `highlight=null` 的清理时机并测试。

#### TD1-19（P2）"选日期→选时段→提交 ≤5 秒"总预算未真正约束；核对 60 秒起算点需明确
- **位置**：`docs/technical-design.md` §12.1 L711-714（每步等待 ≤2 秒、每步 `run_js timeout=5`）、L727（核对最多 60 秒）；需求 §12.6（L339）
- **问题**：两次 2s 等待 + 3 次 `run_js`（每次最坏 5s 超时）可超过 5 秒；未设整体 deadline。提交点击返回 `None` 需等 `run_js` 超时 5s 后才进入 `VERIFYING`，60 秒核对实际从点击起算约 65 秒，与"提交后核对 ≤60 秒"字面差 5s。
- **建议**：为 HIT 选择-提交阶段设统一 `finish_deadline = mono()+5s`，各 `run_js` 超时取 `min(5s, 剩余)`；`submit_clicked_at_mono` 在调用 submit 前记录，VERIFYING 的 60s 以上述时刻为起点（或明确验收口径）。

#### TD1-20（P2）夜间致命事件无法"07:00 补声"、夜间出口熔断处置未定义
- **位置**：`docs/technical-design.md` §10.5 L605-606；§15.1 L889；§14.2 L851
- **问题**：L606 称"含夜间启动后进入人工验证/自检失败…07:00 补声"，但自检失败/首屏 blocked 已按流程退出进程，"07:00 补声"无法发生，且自检失败时也没有窗口可置前。夜间出口熔断（breach）时处于 `PAUSED(egress)` EXIT_ONLY：是保持进程到 07:00 汇总告警，还是立即静默退出？需求 §8.6 说"夜间异常仍记录，07:00 后汇总提醒"，而"保持 Relay/Chrome 存活"已无意义（Relay 已断）。
- **建议**：区分"进程内可延迟事件（平级 MANUAL_WAIT/暂停/提醒）"与"致命退出事件（自检失败/首屏失败/预算硬上限）"：前者夜间静默记录、07:00 汇总；后者夜间仅写日志/状态并退出（终端可见）。明确夜间出口熔断后的存活/退出策略与 07:00 汇总范围。

#### TD1-21（P2）macOS `time.monotonic()` 睡眠暂停与唤醒检测缺失；防休眠断言偏弱
- **位置**：`docs/technical-design.md` §6 步骤 7 L313-315；§6.10 L333-343；§7.3 L374-380
- **问题**：macOS 上 `time.monotonic()`（mach_absolute_time）在系统睡眠期间不前进，而 `Clock.now()` 的服务器锚点+单调漂移也会冻结；一旦盖子合上/强制睡眠，60s 采样、85s 新鲜度、30s 重复提醒、60s 看门狗全部"暂停"，唤醒后可能带着超期出口状态继续页面操作，且墙钟/放号时间已大幅跳变。`caffeinate -w` 只防空闲睡眠，不能防合盖；设计没有睡眠/唤醒检测。另外 caffeinate 生效断言只检查子进程存活 0.3s，`pmset -g assertions` 记录但不校验，偏弱。
- **建议**：每 tick 比较 `time.time()` 增量与 `monotonic()` 增量，如墙钟跳变 > 阈值而单调差小 → 判定睡眠/唤醒：立即强制 egress stale → `relay.stop()` + 暂停（需重启/人工核对），并记事件；尽力解析 `pmset -g assertions` 中 caffeinate 创建的断言（PreventUserIdleSystemSleep/DisplaySleep）作为断言确认（不可用再降级为进程存活）。

#### TD1-22（P2）跨线程共享状态与"页面动作前检查"不完整；status 心跳 fsync 过重
- **位置**：`docs/technical-design.md` §3 L118-120；§7.3 L374-386；§8.2 L416；§15.4 L914
- **问题**：
  1. EgressMonitor 线程更新 `ip/country/checked_at/valid_until`、时钟锚点与 breaker 标志，主循环并发读写；未定义锁/不可变快照，状态可能撕裂或丢更新。
  2. 设计说"每次页面动作前主循环检查 `egress_fresh()`"，但未检查 `relay` 是否存活；若 Relay 因 lease 到期/外部停止而未及置 breaker（0.5s 看守周期），0.5s 窗口内仍可能发页面动作。应在动作前同时检查 `relay.alive` 与 breaker。
  3. `status.json` 每秒写入且走 `fsync=True` 原子写（L914 说 state/status 全部走 fsync），1 小时 3600 次 fsync + 目录 fsync；meiqian `HEARTBEAT_SECONDS=5`，需求只要求可观测。建议 status 心跳无 fsync/降频，fsync 只用于 `state.json`（尤其意图）。
- **建议**：EgressMonitor 通过锁保护快照并由主循环读取；`Page` 动作前断言 `relay.alive && breaker无 && egress_fresh`；status 心跳改为 1s 写入但不 fsync（或 2-5s），明确意图/状态的 fsync 边界。

#### TD1-23（P2）预算延期只按 target post 计算窗口；扩展窗口内停机与 VERIFYING 的衔接需明确
- **位置**：`docs/technical-design.md` §10.6 L614-630
- **问题**：`r = release of target post such that r.at-ready_lead <= expiry_wall <= r.end`；双领馆且自定义放号时间重叠时，target（按最小 r.at 选）可能不是 expiry 所在窗口的领馆 → 误判不在放号周期而立即停机。另外扩展期内 `stop_now` 在 `r.end` 停机，若此时 `VERIFYING` 有 `pending_intent`（例如 T+29s 才点击提交），会关闭 Chrome/relay 留下未决意图——需求允许（窗口后立即停机），但设计应显式写明"状态/证据已落盘、pending_intent 保留、下次启动先只读核对"，避免实现者误清意图。
- **建议**：延期判断遍历所有已配置领馆（及 override）的 release 窗口取并集；`stop_now` 明确保留 `pending_intent` 与证据、`phase=paused`（非 done），并加测试（窗口末点击提交 → 到点停机状态）。

#### TD1-24（P2）设计自加的"改签仅允许单领馆"与轮转初值/变量细节
- **位置**：`docs/technical-design.md` §10.2 L544-558；§5.4 L294
- **问题**：需求未禁止"双领馆 + 改签"组合；设计 §10.2 单方面禁止（"配置校验拒绝组合"）属于需求外限制，需用户确认或移除。另 `rotation_index` 初值固定 0，未考虑登录后当前页面已选领馆，可能导致首个周期重复检查同领馆（与"A/B 交替、每周期 1 个"验收口径可能不符）；`fixed_until` 未使用；第 2 领馆的团体成员/领馆核对时机需与切换动作绑定。
- **建议**：将组合限制标为"设计决策，待用户确认"或支持；`rotation_index` 根据当前页领馆初始化（或明确首次轮转起点）；清理无用变量。

#### TD1-25（P2）`PRE_CLICK_STATES` 用"等"未枚举，意图清除白名单需与 V3 `calendar.js` 对齐
- **位置**：`docs/technical-design.md` §12.1 L725
- **问题**：meiqian `PRE_CLICK_STATES` 为 `{"changed","empty","choose_post","wrong_group","post_missing","loading","route_unverified","route_mismatch"} | ACCESS_STATES`（`worker.py:26`），并**没有** `calendar`；设计写成"含 calendar/empty/choose_post/... 等"。若把非白名单的结构化返回误当"未点击"并清除意图，而实际已点击（例如扩展返回新 `kind`），将破坏"已有意图必须核对、绝不重复提交"不变量。
- **建议**：精确枚举 V3 的 pre-click 返回集合；只有明确白名单中的结构化返回才清除意图；任何未识别结构化返回/异常/None 一律视为"可能已点击"，保留意图并进入 VERIFYING。补充对应测试。

#### TD1-26（P2）安全卫生与细节移植
- **位置**：`docs/technical-design.md` §5.2 L257；§8.1 L406；§9.1 L460；§15.2；§19.3 L1040；§18 L978
- **问题与建议**：
  - 代理/凭据 dataclass 应 `repr=False` 或自定义 `__repr__` 隐藏密码（meiqian `ProxyConfig` 已 `repr=False`，设计未提）；`inspect` 返回的 `prefilled` 用户名、KBA 既有 `value` 可能来自其他账号，禁止写入任何日志/证据（当前只提了参数不入日志）。
  - 静态红线扫描建议加入 `_fill_login_captcha`（需求 §13 明确剥离）及 `CAPTCHA_SOLVER` 等变体。
  - `site_check.py:108` 挑战页 detail 文案含"（程序自动处理）"，V3 移植时必须改为人工验证语义，避免状态/通知误导。
  - `Chrome` 参数可考虑沿用 meiqian 的 `--disable-blink-features=AutomationControlled`、`--disable-quic`、`--no-default-browser-check`（降低过墙难度；非需求强制）。
  - 需求 §13 说改签以外不修改官网数据：`terms` 的 JS 设值兜底只改勾选状态（表单提交），可接受。

#### TD1-27（P2）首屏/登录分类分支与需求表的对应说明
- **位置**：`docs/technical-design.md` §8.4 L428-436；§9.1 L460-468
- **问题**：需求 §5.2 首屏只列四分支；设计增加 `site_error/unobserved/timeout` → 关闭窗口 + relay.stop + 退出，行为正确但与需求表不完全一一对应，应在需求映射表注明（等价于失败不重试）。`login.js` 判定 `blocked` 提到 HTTP 403/429/1020/1015，而 `site_check.PAGE_SNAPSHOT` 的 `BLOCK_MESSAGES` 未含 1015，需在 login.js 兜底实现（文案/标题检测），否则可能漏判 1015 为 challenge/site_error。
- **建议**：补 1015 检测选择器/文案；映射表加注首屏扩展分支与通知级别。

#### TD1-28（P2）文档编号与表述清理
- **位置**：`docs/technical-design.md` §6 步骤 10 L324 与 §6.10 L331；§7.3 L372 与 §6 步骤 9 重复描述"启动后 first sample..."；§13.3 L821 草稿句；§12.5 L787 "清除 pending_intent 相关临时状态"；§18 L974（"原样保留 ... set_upstream" 与 §7.1 不用 set_upstream 矛盾）
- **问题与建议**：明确启动两次采样由主循环自检完成、`EgressMonitor` 在自检通过后才启动周期采样；删除草稿句；把"清除 pending_intent 相关临时状态"改为"仅清除与意图无关的临时状态；pending_intent 只能由成功收尾/明确未点击清除"；统一 §6/§7 表述和章节编号。

#### TD1-29（P2）改签适配器在 RECOVERY 中"旧 reference 消失"的核对入口未贯通
- **位置**：`docs/technical-design.md` §12.5 L778（"改签还需旧 reference 消失"）、§13.1 L803（`read_old_reference_state`）
- **问题**：§12.5 的 pending intent 分支只用 `existing`（新确认字段）匹配意图 + "改签还需旧 reference 消失"，但未说明如何调用 `RescheduleAdapter.read_old_reference_state`、旧 reference 的"present/gone/unknown"如何影响正常收尾/最高告警/暂停。崩溃恢复路径必须与 §13.3 的判定一致（old gone + new unconfirmed → critical；old present + new confirmed → pause）。
- **建议**：在 §12.5 引用 §13.3 的完整判定矩阵并给出统一入口函数，补齐 FakeAdapter 测试（含重启场景）。

#### TD1-30（P2）需求 §12.6 性能/验收口径补充
- **位置**：`docs/technical-design.md` §19.2 L1010（`FakeChromeLauncher`）、L1013（`test_power_caffeinate_fake`）
- **问题**：验收 #5 要求"防休眠断言生效（进程/断言存在）"、验收 #3 要求真实 Chrome 经 Relay，离线 fake 测试无法覆盖真实 macOS `caffeinate`/`pmset` 断言与 DrissionPage 启动参数；建议增加一条仅本机、无网络依赖的集成测试：真实启动 `caffeinate -dimsu -w <test pid>` 校验存活/`pmset` 输出（或标记为可选）、以及 `ChromiumOptions.set_proxy` 生成参数快照测试；真实官网/代理仍不进入自动化。
- **建议**：在 §19 增加本机无网络集成测试与 `manual-verification-log.md` 模板创建任务。

---

## ③ 需求逐项覆盖核对表

| 需求条款 | 覆盖结论 | 缺口/备注 |
| --- | --- | --- |
| §3.1 做（1~9） | 覆盖 | 第 5/6 项受 TD1-01/03 影响；第 8 项夜间致命事件见 TD1-20 |
| §3.2 不做（1~7） | 覆盖 | 静态红线测试可行；建议补 `_fill_login_captcha`（TD1-26） |
| §4 名词 | 覆盖 | — |
| §5.1 账号与 KBA | 部分 | 匹配算法正确；`login.js` `home` 判据、`prefilled.password` 见 TD1-09/TD1-17 |
| §5.2 代理/出口/首屏 | 部分 | 两次 60/85、密码格式、首屏四分支正确；Relay 租约 TD1-04、时钟重锚 TD1-08、配置默认项 TD1-15 |
| §5.3 选号条件 | 部分 | 探针门槛正确；P-3 观察字段缺口 TD1-07；改签与领馆一致性 TD1-12；双领馆+改签限制 TD1-24 |
| §5.4 守候节奏配置 | 覆盖 | 夜间校验/优先级解释清楚；参数校验补项 TD1-15 |
| §5.5 异常提醒运行 | 部分 | 提醒重复/20/夜间/权限/清理/时钟/防休眠均有；防休眠断言与睡眠唤醒 TD1-21、夜间致命事件 TD1-20、status fsync TD1-22 |
| §6 使用流程 1~7 | 部分 | 启动顺序合理（时钟移到出口采样后复用 Date 可接受）；首次筛选 TD1-01、刷新等待 TD1-05、确认契约 TD1-03、夜间自检 TD1-20 |
| §7.1~7.4 筛选/排序/名额 | **缺口** | TD1-01（times 错配/不跳日期/无 skipped） |
| §7.5 领馆与双领馆 | 部分 | TD1-06（T-15 固定落地、late_recovered）、TD1-07（P-3 字段）、TD1-24 |
| §7.6 改签规则 | 部分 | TD1-12（提交前核对时序/双源字段）、TD1-29（恢复路径判定）、P-2 适配器占位合理 |
| §7.7 任一时段 | 缺口 | 同 TD1-01 |
| §8.1~8.2 时区/放号表 | 覆盖 | `WEEKLY`/`next_release` 核对一致 |
| §8.3 就位检查 | 部分 | 触发点齐全；提示距放号时间缺 TD1-16；双领馆固定 TD1-06 |
| §8.4~8.5 节奏 | 部分 | 预热/放号/30s/低频/抖动/only_window 齐全；刷新等待 TD1-05、计时基准 TD1-13、时钟抢跑 TD1-08 |
| §8.6 夜间 | 部分 | 行为/优先级/校验齐全；致命事件与出口熔断生命周期 TD1-20 |
| §8.7 跨放号时序 | **不符** | TD1-10（late_recovered 以 `release_refresh_done` 拦截、失败标志时序）、TD1-14（暂停时钟） |
| §8.8~8.9 时钟/异常 | 部分 | TD1-08、TD1-05 |
| §9 异常/熔断/恢复全表 | 部分 | 绝大部分映射正确；夜间生命周期 TD1-20、登录判定 TD1-09、改签核对 TD1-12/TD1-29、轮询暂停 TD1-14 |
| §10.1~10.2 提醒 | 覆盖 | 事件/方式/30s/20 次/回车/夜间静默均有；级别细节 TD1-16 |
| §10.3 高亮/提示条 | 部分 | 注入/pointer-events/重贴/不干扰均有；清理时机 TD1-18、真实 JS 测试 TD1-11 |
| §10.4 脱敏 | 覆盖 | Redactor/禁记参数/traceback 过滤合理；短答案替换/inspect 回显见 TD1-26 |
| §11.1 成功标准 | **部分/缺口** | 确认字段契约 TD1-03、route 记录与固定 TD1-18 |
| §11.2 证据 | 部分 | 截图/文本/日志/权限/30 天清理齐全；缺最终 state.json 副本 TD1-18 |
| §11.3 持久化 done | 覆盖 | — |
| §11.4 改签计数原子性 | 覆盖（依赖 TD1-12/29 修复） | 同事务更新正确 |
| §12.1 单实例/残留/profile 锁 | 覆盖 | 关闭不留附着为明确设计决策且合理；SingletonLock 处理清楚 |
| §12.2 可恢复/崩溃矩阵 | 部分 | 矩阵完整；PRE_CLICK 白名单 TD1-25、刷新 done 标志 TD1-10、意图保留声明 TD1-28 |
| §12.3 不死循环 | 覆盖 | 等待均有上限 |
| §12.4 安全 | 部分 | 白名单/代理/权限合理；睡眠唤醒 TD1-21、日志回显 TD1-26 |
| §12.5 可观测 status.json | 覆盖 | 字段齐全，无明显缺口 |
| §12.6 性能可测 | 部分 | run_js 5s/加载 20s/读页 0.2~0.5 符合；总 5 秒未约束 TD1-19、加载等待 TD1-05 |
| §12.7 测试 | **部分** | 离线 fixture 不等同"离线模拟站" TD1-11；真实人工记录模板待落地 |
| §13 复用清单（表 15 行） | 覆盖 | 抽查事实基本吻合；`relay` 租约与 `set_upstream` 自述矛盾 TD1-04；`post_en` 缺失 TD1-02 |
| §14.1 #1~5 验收 | 部分 | #3/#4/#5 受 TD1-04/08/21/22 影响 |
| §14.2 #6~11 | 部分 | #6/#10 受 TD1-09；#8/#9 正确 |
| §14.3 #12~14 | **部分/不符** | #12/#13 受 TD1-05/08/13/14；#14 直接受 TD1-10 |
| §14.4 #15~19 | **部分/缺口** | #15 受 TD1-01/03；#16 受 TD1-01；#17 受 TD1-06/07；#18 测试深度 TD1-11；#19 正确 |
| §14.5 #20~24 | 部分 | #21 起算点 TD1-19；其余覆盖 |
| §14.6 #25~26 | 部分 | #25 正确；#26 受 TD1-12/29 |
| §14.7 #27~28 | 部分 | #27 基本覆盖；#28 受 TD1-11 |
| §15 探针/默认值 | 部分 | P-1/P-2/P-4 门槛合理；P-3 观察字段缺失 TD1-07 |

---

## ④ meiqian 事实抽查结果

| 设计声明 | 抽查结论 | 证据（文件:行） |
| --- | --- | --- |
| `relay.py` 可原样复用，`lease_until` 到点自停，可在启动后通过 `set_upstream` 更新租约 | **不成立（部分）**：`Relay`/`open_socks_tunnel`/`stop`/`lease_until` 逻辑真实存在；但 `_expire` 线程仅当 `start()` 时 `_lease_until is not None` 才启动（L98-100）；`set_upstream` 只改值/断连接，不启动 `_expire`（L71-88）；`_track` 用墙钟 `time.time()`（L130）。设计"通过 set_upstream 更新租约"不可行，见 TD1-04 | `V2/verify_browser_wall/relay.py:58-132` |
| `egress_health.py` 60s 采样 / 85s 新鲜度（60+25） | **成立**：`PROBE_INTERVAL=60`，`PROBE_MAX_AGE=PROBE_INTERVAL+STALE_AFTER_SECONDS(=25)=85`；`update_egress` 还用 `lease_until` 截断 `valid_until`（设计未提，建议知悉） | `V2/verify_browser_wall/egress_health.py:10-11, 27-53`；`status_file.py:12` |
| `site_check.classify_page` 状态集 `network_error/loading/unobserved/blocked/challenge/site_error/ready`（+timeout） | **成立**：完全一致；`wait_for_signin` 超时返回 `timeout`（L169）；挑战页 detail 写"（程序自动处理）"，V3 移植必须改文案 | `V2/verify_browser_wall/site_check.py:95-136, 155-169`（L108） |
| `calendar.js` 动作集与返回字段（设计 §11.2/§12 引用） | **部分不符**：动作 `inspect/choose_day/choose_time/submit/open_confirmation/open_calendar/open_days/next_month/select_post` 存在；`confirmation` 返回**无 `post`**、generic 标题**无 `route`**（见 TD1-03）；`isPost` 依赖 `rule.post_en`（设计 Rule 缺，TD1-02）；名额表头匹配 `剩余名额|可用名额|Available|Slots Available` 且 `remaining < people.length` 跳过（L171-176，与设计一致）；无列不判满（与设计一致）；`full` 判定 `insufficient || (disabledTime && !times.length)`（L208）；submit 点击前返回 `{kind:"changed"}`（L198），点击后 `{kind:"clicked"}`（L200）；`PRE_CLICK_STATES` 无 `calendar`（worker.py:26） | `V2/booking/calendar.js:2, 14-25, 54-73, 120-122, 155-209`；`V2/booking/worker.py:26, 297-302` |
| 设计引用 `worker.py:356-359` date_only、`worker.py:370-391` 等待、`worker.py:393-397` 看门狗、`worker.py:300` route fallback | **成立**：date_only 需两次连续读到同一日期（356-359）；刷新/等待逻辑 370-391；看门狗 key 与 60s（393-397）；确认路径 `route = sample.get("route") or rule["route"]`（300）；`login_existing()` 仅 `portal_account.created` 才动作（238-247） | `V2/booking/worker.py:238-247, 297-302, 341-355, 356-359, 370-397` |
| `b2c.py` 条款需真实 CDP 点击、`_match_kba_answer` 单答案兜底需删除、`handle_login_kba` 3 轮需删除、OTP 只在注册态 | **成立**：`_click` 用元素原生点击 + JS 兜底（L62-81），`handle_terms` 注释实测"Power Pages 只认真实 CDP 鼠标事件"、勾选两项+JS 设值兜底+等待 45s/60s（L172-250）；`_match_kba_answer` 含 distinct=1 兜底（L506-521）；`handle_login_kba` 最多 3 轮（L520-540）；`portal.js` 仅 `register/security` 处理 `email_ver_*`（L129-133）；`_CAPTCHA_JS`/`_captcha_solver`/`_fill_login_captcha`/`_challenge_guard`/`NET_HEAL`/`ensure_passed` 均存在（L151, 172-250, 601-712） | `scripts/executor/step2_register/b2c.py:62-81, 125-149, 172-250, 496-540, 601-712`；`V2/step2/portal.js:129-133, 148-149` |
| 登录预填不同值不覆盖（设计引 `portal.js:147-149`） | **基本成立**（实际判定在 L148-149，L147 为注释，行号偏差 1 行）；`mismatch:true` 逻辑一致 | `V2/step2/portal.js:147-150` |
| 预约主链未接入代理/Relay/出口监控 | **成立**：`worker.open_browser` → `portal_browser(profile, url)`，`proxy=None` 默认；`owned_browser` 虽支持 proxy 参数但未传；verify_wall 的 `open_chrome` 才设置代理 | `V2/booking/worker.py:29-30`；`V2/step2/browser_session.py:41-109`（L106-109） |
| `check_iproyal.py` 密码拼接格式与默认国家 `cn` | **成立**：`build_pass = f"{base}_session-{session}_country-{country}_lifetime-{lifetime}"`（L48-50）；默认 country `cn`（L114）；sid `"v3"+hex(10)` 与该格式兼容；`check_iproyal` 本身直连网关不经 Relay，V3 经 Relay 转发无冲突 | `scripts/local/check_iproyal.py:48-50, 114` |
| `status_file.py` 原子写无 fsync、flock 单写者可复用 | **成立**：`write_json_atomic` 仅 flush+replace，无 fsync/目录 fsync（L42-53）；`single_writer` 非阻塞/带 timeout 的 flock（L19-33）可移植 | `V2/verify_browser_wall/status_file.py:19-53` |
| `manual_verification.py` 置前 + osascript 通知/声音 | **成立**：`Page.bringToFront`（L13-17）；`display notification ... sound name "Glass"`（L20-27）；`_quote` 仅转义 `\` 和 `"`（L36-37） | `V2/verify_browser_wall/manual_verification.py:13-37` |
| `release.py` 五城放号窗口/预热 5m/窗口 30s/`next_release` 语义 | **成立**：`WEEKLY` 五城含广州两版（L9-10）；`WARMUP=5m`/`WINDOW=30s`（L11-12）；`next_release` override 为空才用内置，且对"刚过 30s 窗口"会推进到下周（L42-56）；设计没有提供"取最近已过去 release"的辅助函数，§10.7 需自行实现 | `V2/booking/release.py:9-12, 28-56` |
| `rules.py` names 大写拼接、时段过滤、`POSTS` 映射含 post_en | **成立**：`names` 生成 `SURNAME GIVEN` 大写（L30-31）；`POSTS` 含中文→英文映射（L6）；`eligible_times` 用 `lo <= value <= hi` 字符串比较（L43-53）；`eligible_days` 实现日期下限/范围（L37-40）；设计 Rule 未带 `post_en`（TD1-02） | `V2/booking/rules.py:6, 30-34, 37-53` |
| `read_proxy_config` 动态网关判定与格式 | **成立**：`dynamic_gateway` 为 `kdlfps.com`/`*.kdlfps.com` 或 user 含 `-period-N`（L54-56）；带静态 `PROXY_EXPECTED_IP` 时拒绝动态（L94-101）；`PROXY_SERVER` 必须 HTTP host:port，`PROXY_VIA_SOCKS` 格式校验（L71-91） | `V2/verify_browser_wall/browser_session.py:54-103` |
| `browser_session.open_chrome` 设代理、`load_mode none`、超时脚本 5s/页面 20s | **成立**：`set_proxy("http://127.0.0.1:{relay.port}")`（L181）；`set_load_mode("none")`（L184）；`owned_browser` `set_timeouts(page_load=20, script=5)`（L79/94）与 `load_mode.none()`（L78/95）——由此产生 TD1-05 | `V2/verify_browser_wall/browser_session.py:158-187`；`V2/step2/browser_session.py:78-99` |
| `close_previous_chrome` 只匹配自有标记 + profile 的进程 | **成立**：要求 `OWNER_FLAG in cmdline` 且非 `--type=` 子进程，且 `--user-data-dir` 匹配目标或临时 profile，通过 `--remote-debugging-port` 连接 quit，失败 terminate（L106-146）；设计"一律关闭残留不留附着"可复用该逻辑 | `V2/verify_browser_wall/browser_session.py:106-146` |
| `proxy_health.load_env` 简单 KEY=VALUE 解析 | **成立**（忽略 `#` 注释、`split("=",1)`、.strip） | `scripts/executor/common/proxy_health.py:53-64` |

---

## ⑤ 值得肯定的设计点

1. **硬约束贯彻彻底**：`relay.stop()` 作为唯一切断手段、Chrome 仅配置本地代理无直连回退、`requests.trust_env=False` 经本地 Relay 诊断、静态红线测试禁止 `_captcha_solver/solve_image/ensure_passed/_challenge_guard/NET_HEAL/turnstilePatch`，并在设计文本中明确不移植 b2c 自动能力。
2. **提交安全不变量清晰**：意图 fsync 先于点击、结构化 pre-click 才清意图、结果不明只读核对 ≤60s、`unverified_confirmation` 不判成功、改签旧 reference 消失但新未确认升级为 critical、崩溃恢复矩阵覆盖五个时点。
3. **探针归档硬门槛**：`probes/P-n.json` + `result=verified` + 账号指纹 + 无布尔绕过；P-1/P-2/P-3/P-4 的影响与配置校验对应清楚。
4. **状态/观测/证据设计完整**：`state.json`/`status.json` 字段覆盖需求 §12.5；原子写补 fsync+目录 fsync；runs 700/600、30 天清理、脱敏器注册所有秘密并覆盖 traceback/状态快照。
5. **预算与窗口规则**：`max_session_minutes` 与 `lifetime-5m` 硬上限、窗口相交延期、停止路径（Chrome/relay/caffeinate/状态）结构清楚；夜间/暂停期间出口监控仍运行；`late_recovered`/`missed_release_at` 语义识别到位（仅细节条件需按 TD1-10 修正）。
6. **对 meiqian 事实的诚实区分**：新增能力（防休眠、时钟、高亮、改签、OTP 识别）不冒称复用；识别出 b2c 单答案兜底/3 轮重试/自动过 CF、worker 未接代理、status_file 无 fsync、`portal.js` 预填不覆盖、`login_existing` 限制、`check_iproyal` 密码格式等真实坑点，抽查基本属实。
7. **工程可测试性方向好**：依赖注入（FakePage/FakeClock/FakeRelay/FakeEgressProbe/FakeInput/FakeAlertSink/FakeRescheduleAdapter）、非阻塞主循环 + 守护线程、28 条验收逐条映射测试名，便于落地（需按 TD1-11 补真实 JS 执行层）。
8. **未发现需要整体推翻的架构替代方案**：单进程单线程主循环 + 独立监控/提醒线程、本地 Relay、移植改造模块的总体方案已足够简单；无需引入新框架或 Playwright。仅建议在局部做简化（如 `Relay.set_lease` 替代重建/`set_upstream`；时钟仅采用低 uncertainty 锚点而非每采样重锚）。

---

*评审完毕。本报告未修改 `docs/requirements.md`、`docs/technical-design.md` 及 `/Users/liuli/github/meiqian` 任何文件。*
