# 美签 V3 技术方案 V2 Round 2 复审报告

- **评审对象**：`docs/technical-design.md`（V2，Round 1 修订版，约 1370 行）
- **对照材料**：`docs/requirements.md`（定稿）、`docs/reviews/technical-design-round-1.md`、`docs/reviews/technical-design-round-1-response.md`、只读参考 `/Users/liuli/github/meiqian` 源码
- **评审限制**：本报告仅做只读复核；未修改 `docs/requirements.md`、`docs/technical-design.md` 或任何 meiqian 文件；未访问真实官网/真实代理；未使用家庭 IP。
- **日期**：2026-12-30

---

## 一、总评与结论

### 1.1 明确结论

**有条件同意（未达共识），剩余 P0/P1 共 8 条（P0：0 条；P1：8 条，TD2-01～TD2-08；P2：11 条，TD2-09～TD2-19）。**

V2 对 Round 1 的 3 条 P0 已全部实质性修复，对 9 条 P1 中的 4 条（TD1-07/08/09/12）已完全关闭，另 5 条 P1（TD1-04/05/06/10/11）有明确修订但修订本身仍存在关键缺口或引入新矛盾。当前版本不能直接定稿进入实现；须先关闭 TD2-01～TD2-08 并同步修正 §19 测试映射，再进入实现。

### 1.2 总体评价

V2 相比 V1 结构更完整、与需求对齐度明显提高，主要进步：

- §11.2 的 `ScreeningState`/`screening_step` 已与 meiqian `worker.py:341-365` 的"先选日期→再取该日 `times`→无合格时段 `skipped` 跳下一日期→刷新清空"语义一致，TD1-01 已实质关闭。
- §11.1/§8.2 明确了 `calendar.js` 3 参、`login.js` 2 参与 `Rule.post_en`，TD1-02 已实质关闭。
- §12.2 扩展确认页 `post`/`members`/`route` 并以缺 `post` 判 `unverified_confirmation`，TD1-03 的原始 P0 已实质关闭（但 route 校验仍有新问题 TD2-08）。
- §5.3 P-3 `observations.modifies_application/group_preserved/recoverable` 字段门槛、§6.2 低 uncertainty 时钟与 `now_lb/now_ub`、§9.1 认证正信号、§7.3 不可变快照、§10.5 夜间与致命事件、§12.5 `appointment_status` 四状态、§13.4 统一改签结果评估表等均已落到正文。
- 但仍存在若干**会破坏核心安全不变量或使已设计流程无法运行**的问题：`Page.get` 在 `set_load_mode("none")` 下无新文档身份保护会读旧 DOM（TD2-01）；`late_recovered` 窗口内 `select_post` 与"窗口内绝不切换"及需求 §7.5 直接冲突（TD2-02）；`no_appointment` 用缺失证据判定可能误判已有预约并重复预约（TD2-03）；release/late_recovered 状态仅内存保存，跨重启破坏"窗口内至多 1 次导航"（TD2-04）；`submit_terms` 的 45/60 秒等待与 CDP 点击塞进 `login.js` 却以 5 秒 `run_js` 调用（TD2-06）；真实 JS 离线测试台的 HTTP 127.0.0.1 与 `calendar.js` 的 HTTPS/官网域名守卫冲突（TD2-07）。

---

## 二、TD1-01～TD1-30 关闭核对表

> 状态口径：**已关闭** = V2 正文已消除原问题且无关键遗留；**部分关闭** = 原问题方向已修订，但 V2 正文仍有缺口/新矛盾/测试未同步；**未关闭** = 未实质处理。本版无"未关闭"项，但 8 项为"部分关闭"。

| 编号 | Round 1 级别 | V2 状态 | V2 依据 | 核对说明 |
| --- | --- | --- | --- | --- |
| TD1-01 | P0 | 已关闭 | §11.2 L867-935，§19.2 #16 L1319 | `days` 仅用 `sample.dates`+规则+`skipped_days`；`selected_day != day` 时只 `choose_day` 不读 `times`；仅选中日使用 `sample.times`；无合格时段且 `times` 或 `full` 时加 `skipped_days`；刷新/select_post 清四类状态、局部重绘不清；与 `worker.py:341-365` 语义一致。 |
| TD1-02 | P0 | 已关闭 | §8.2 L484-488，§11.1 L838-865，§19.1 L1289-1291 | `calendar.js` 固定 3 参 `(action, rule, pick)`，`login.js` 固定 2 参；`Rule.post_en`/`calendar_payload()` 与 `inspect_calendar` 调用一致；`post_en` 由五城映射生成。 |
| TD1-03 | P0 | 已关闭 | §12.2 L974-983，§18 L1267，§19.1 L1290 | 确认页扩展返回规范化 `post`/`members`/`route`，缺 `post` 判 `unverified_confirmation`，不再硬比对基版缺失字段；`post` 经 `isPost` 校验后返回。route 比较的初始 `"auto"` 回退问题另见 TD2-08。 |
| TD1-04 | P1 | **部分关闭** | §5.2 L269-270，§6.1 L329-333，§7.1 L385-416，§18 L1260，§19.3 L1335 | 已新增单调时钟 `set_lease`、总是启动的 `_expire`、`alive()`，并明确启动首次成功采样后设置租约；但 `_expire` 伪代码在未持有 `_cond` 时调用 `self._cond.wait(...)` 会抛 `RuntimeError`，且 `_track` 用 `_lock` 与 `set_lease` 的 `_cond` 未统一（TD2-05）；`set_upstream` 保留方法与静态禁止扫描表述冲突（TD2-15）。 |
| TD1-05 | P1 | **部分关闭** | §8.2 L498-512，§19.2 #20 L1323 | 已定义 `Page.get`/`wait_after_action` 的等待循环；但在 `set_load_mode("none")` 下未校验**新文档身份**，`raw_page.get` 发出后旧页面仍可被判为 `ready`/`calendar` 并立即返回旧日历/旧登录页，`select_post` 后也可能读旧 DOM；且 `expect="signin"` 仅以 gates `ready` 返回，未核验新文档或 `page_kind`。见 TD2-01。 |
| TD1-06 | P1 | **部分关闭** | §10.2 L686-692，§10.4 L743-751，§19.2 #17 L1320 | T-15 就位固定 target、`select_post`+`wait_after_action`、进入快读前校验 `post == target` 已定义；但 §10.2 L692 又规定 `late_recovered` 在窗口内页面 post != target 时执行 `select_post`，与 L689"窗口内（[r.at,r.end)）绝不切换"及需求 §7.5/§14.4 #17"快速读页期内只查当前已加载领馆、不切换"直接矛盾。见 TD2-02。 |
| TD1-07 | P1 | 已关闭 | §5.3 L291-292，§5.4 #5/#11 L301/307，§19.2 #17 L1320 | P-3 门槛强制 `result=="verified"` 且 `modifies_application is False`、`group_preserved is True`、`recoverable is True`；字段缺失/类型不符/非 False 一律失败，禁止配置布尔绕过。 |
| TD1-08 | P1 | 已关闭 | §6.2 L343-369，§10.3 L737，§19.2 #5 L1308 | `ClockAnchor` 不可变+锁；仅接受 `uncertainty<=1.5s` 且不劣于当前 `+0.2s` 或距上次锚点 ≥900s 的样本；触发类用 `now_lb`、进入夜间用 `now_ub`、窗口结束/missed 用 `now_lb`；慢 RTT 样本丢弃。 |
| TD1-09 | P1 | 已关闭 | §9.1 L569-570，§9.3 L616-617，§19.2 #6 L1309 | `home` 改为认证正信号（`applicant_details` 链接/可见 signout/logout/`dropdown-toggle[title]` 且无 `#signInName/#password`、非 SignIn、非 atlasauth）；公开首页归 `login_landing` 并导航到 `SIGNIN_URL`。 |
| TD1-10 | P1 | **部分关闭** | §10.3 L700-708，§10.7 L790-830，§16.3 L1230-1240，§19.2 #14 L1317 | 恢复事件驱动、`late_recovered_used_at` 前置置位、失败不二次刷新、过期 `missed_release_at` 0 补刷均已在正文定义；但所有 release/late_recovered 标志仅"内存+日志"保存，进程重启/EXIT_ONLY 重启后清空，重启仍在窗口内会再次导航，违反需求 §8.7"恰好 1 次/不二次刷新"与设计自身 L830"每个 r.at 至多 1 次"不变量（TD2-04）；普通启动落入窗口也被当作恢复事件触发 `late_recovered`（TD2-09）。 |
| TD1-11 | P1 | **部分关闭** | §19.1 L1287-1292，§19.2 L1300-1331，§19.3 L1333-1336 | 已定义真实 JS 执行层与 fixtures；但测试台写的是 `127.0.0.1` 静态 **HTTP** 服务器，而由 meiqian 移植的 `calendar.js:10-11` 在 `location.protocol !== "https:"` 或 host 非 `www.usvisascheduling.com/usvisascheduling.com` 时直接返回 `{kind:"access"}`；按此设计所有真实 JS 日历测试都会只得到 `access`，无法执行/验证被改造逻辑。见 TD2-07。 |
| TD1-12 | P1 | 已关闭 | §13.1-§13.3 L1051-1076，§5.4 #11 L307 | 顺序已改为：选中新日期/时段 → 再次 `verify_current` 只读核对全字段 → 通过才写意图 → `submit_intent`；双源比较补全 `post/date/time_slot/reference/members` 与 `reschedules_remaining`；`current_appointment.post` 仅要求五城之一，双领馆+改签改由 P-2 `supports_post_switch` 约束。`verify_current` 的选中态保持为新 P2（TD2-13）。 |
| TD1-13 | P2 | 已关闭 | §10.3 L710-714，§16.2 L1227 | 普通刷新以 `r.end + interval + jitter` 为锚点；落入 `[r.at-warmup-margin, r.at-warmup)`（`margin=max(jitter,60)`）则顺延合并预热，避免临近 T-5 双请求。 |
| TD1-14 | P2 | 已关闭 | §10.3 L715-717，§19.2 #14 L1317 | 暂停记录 `pause_started_mono`；窗口外恢复 `next_regular_due_mono += paused_dur`（无值则 `resume+interval+jitter`）；窗口相关恢复由 §10.7 接管。 |
| TD1-15 | P2 | 已关闭 | §5.2 L263-270，§5.4 L295-309 | 配置校验覆盖 `fixed_session` 格式、`lifetime_minutes` 6..180、`max_session_minutes` 推导、`night_rest` 格式、账密/答案必填、P-2 adapter 必填键、双领馆+改签 `supports_post_switch`；夜间边界与切换间隔细节见 P2 TD2-16/17。 |
| TD1-16 | P2 | 已关闭 | §9.4 L654，§10.4 L748，§15.1 L1157-1160 | 人工门消息与 `status.detail` 含"距放号（<post> HH:MM）还有 X 分 Y 秒"；§15.1 给出事件→级别映射。 |
| TD1-17 | P2 | **部分关闭** | §9.1 L541-583，§9.3 L621-641，§8.2 L484-488，§3 L128 | 已删除草稿句、`LOGIN_WAIT` 统一 30s、`prefilled` 仅布尔、captcha/OTP 期间不自动填充；但 `submit_terms()` 被定义为在单个 `login.js` 动作内轮询 45s/60s 并执行"真实 CDP 点击"，而 `login_action` 固定 `page.run_js(..., timeout=5)`、§3 所有 JS 调用 timeout=5、需求 §12.6 也要求单次 `run_js` 超时 5 秒；JS 页面代码也不能发送 CDP `Input.dispatchMouseEvent`。见 TD2-06。 |
| TD1-18 | P2 | **部分关闭** | §12.5 L1019-1030，§15.3 L1180-1186，§15.4 L1191-1196 | 已定义 `appointment_status` 四状态、最终 `state.json` 副本、高亮清理表；但 `no_appointment` 以"无确认入口/无确认标题"的缺失证据判定，页面改版/入口文案未识别时会把已有预约误判为空，非改签 RECOVERY 随后继续 WATCH，存在重复预约风险（TD2-03，需求 §9 补充 L292、§14.5 #24 L407）；`has_confirmation_link` 返回的 selector 未被 `open_confirmation` 消费（TD2-10）。 |
| TD1-19 | P2 | 已关闭 | §12.1 L948-967，§12.2 L971-989 | HIT 阶段统一 `finish_deadline=mono()+5s`，`run_js` 超时取剩余预算；`submit_call_started_mono` 在调用 submit 前记录，VERIFYING 60 秒由此起算；写意图前超时回 WATCH。 |
| TD1-20 | P2 | 已关闭 | §10.5 L758-762，§15.1 L1164，§19.2 #13 L1316 | 区分进程内延迟事件与致命退出事件；夜间出口熔断/睡眠检测立即 `relay.stop()` + `PAUSED(EXIT_ONLY)` 并保持进程至 07:00 发 critical 汇总后等人工回车；07:00 汇总范围明确。 |
| TD1-21 | P2 | 已关闭 | §6.1 步骤7 L325-328，§6.3 L371-377，§19.2 #5 L1308 | `(wall_delta - mono_delta)>5s` 判睡眠唤醒→`relay.stop()`+PAUSED(EXIT_ONLY, critical)；caffeinate 启动存活/pmset 断言+运行中每 60s 复检；补本机无网集成测试。 |
| TD1-22 | P2 | 已关闭 | §3 L125-128，§7.3 L432-456，§15.4 L1192-1196 | 不可变 `EgressSnapshot`+锁内原子替换；`PageGuard.require_safe()` 检查 `relay.alive`、无 breaker、`egress_fresh`、未睡眠；fsync 边界明确：state/意图/确认/证据 fsync，`status.json` 心跳 `fsync=False`。 |
| TD1-23 | P2 | 已关闭 | §10.6 L765-788，§19.2 #4 L1307 | 预算到期遍历所有已配置领馆 release 并集，`extend_until=min(min(r.end), hard_cap)`；扩展期不新普通轮询；`stop_now` 保留 `pending_intent`、写最终证据/state 副本、`phase=paused`、退出码 1；VERIFYING 保留意图。 |
| TD1-24 | P2 | 已关闭 | §5.4 #11/#12 L307-308，§10.2 L693，§13.3 L1076 | 改签+双领馆允许但要求 P-2 `supports_post_switch=true`；`rotation_index` 进入 WATCH 按当前页领馆初始化（缺失为 0）；删除 `fixed_until`。 |
| TD1-25 | P2 | 已关闭 | §12.1 L964-966，§19.2 #21 L1324 | `PRE_CLICK_SAFE_KINDS` 精确枚举；仅明确结构化且命中白名单才清意图；`None`/超时/异常/未知 kind 一律保留意图进 VERIFYING。`access` 未纳入白名单的后果见 P2 TD2-11。 |
| TD1-26 | P2 | 已关闭 | §5.2 L269，§8.1 L472-474，§8.3 L518-519，§9.1 L541-558，§15.2 L1166-1172，§19.3 L1335 | 秘密对象 repr 隐藏；`inspect` 仅布尔/分类；静态红线补 `_fill_login_captcha`/`CAPTCHA_SOLVER`/`turnstilePatch`；挑战 detail 改人工语义；Chrome 增加 `--disable-blink-features=AutomationControlled`/`--disable-quic`/`--no-default-browser-check`。 |
| TD1-27 | P2 | 已关闭 | §8.3 L519，§8.4 L526-533，§9.1 L561，§19.2 #2 L1305 | 首屏 `site_error/unobserved/timeout` 归失败分支；classify 前预判 `Error 1015/1020/Access denied/rate limit` → blocked；`login.js` 同步识别。 |
| TD1-28 | P2 | **部分关闭** | §6 L313-341，§7.1 L385，§10.3 L736，§11.2 L880，§12.5 L1043，§19.2 #9 L1312，§19.3 L1335 | 章节重编号、清理草稿、明确筛选临时状态清理范围与 `pending_intent` 清除规则均已处理；但"全文 V3 不使用 `set_upstream` / 源码保留该方法移植版本 / 静态扫描扫描 `set_upstream` 标识符"三者仍有表述冲突（TD2-15）。 |
| TD1-29 | P2 | 已关闭 | §13.4 L1078-1098，§12.5 L1033-1034，§19.2 #26 L1329 | 统一 `evaluate_reschedule_outcome` 用于 VERIFYING 与 RECOVERY；8 种新确认×旧 reference 组合均覆盖，旧消失新未确认/无新确认+旧消失为 critical 最高告警；补 FakeAdapter 重启测试。 |
| TD1-30 | P2 | 已关闭 | §19.1 第3-4层 L1293-1298，§19.2 #28 L1331，`docs/manual-verification-log.md` 已存在 | 增加真实 `caffeinate`/`pmset`/`ChromiumOptions.set_proxy`/双进程 flock/SingletonLock 本机无网集成测试与人工验收模板。 |

**核对统计**：已关闭 22 项；部分关闭 8 项（TD1-04、TD1-05、TD1-06、TD1-10、TD1-11、TD1-17、TD1-18、TD1-28）；未关闭 0 项。Round 1 的 3 条 P0 均已关闭；9 条 P1 中 4 条已关闭（TD1-07/08/09/12）、5 条部分关闭（TD1-04/05/06/10/11）。

---

## 三、剩余问题清单（TD2-xx）

### TD2-01（P1）`Page.get`/`wait_after_action` 无新文档身份校验，旧 DOM 可被当作刷新完成

- **位置**：`docs/technical-design.md:498-512`（§8.2）、`docs/technical-design.md:128`（§3）、`docs/technical-design.md:617`（§9.3 `login_landing`）、`docs/technical-design.md:692`（§10.2 `late_recovered`）。
- **问题**：`Page.get` 在 `raw_page.get(url, retry=0, timeout=...)` 后立即进入「每 0.25s observe_page → gates ready → inspect_calendar」循环，但没有记录/校验旧文档身份（例如 `performance.timeOrigin`、navigation/loader id、文档内导航标记、或主帧新文档提交事件）。在 `set_load_mode("none")` 下 `raw_page.get` 是异步返回，旧页面 DOM 仍然完整：若当前已在日历页，第一次循环就会看到旧日历并判定 `ready`+`calendar` 立即返回；若当前是 `login_landing` 且 `expect="signin"`，旧页面为 `ready` 就直接返回 `ready`，没有等待新 SignIn 文档。放号刷新/预热刷新因此可能拿到旧日历（甚至基于旧 DOM 继续筛选/选择），L511 的"不会读旧 DOM"结论不成立。`wait_after_action` 同理：`select_post` 已把 `post` select 的值改成目标领馆并派发 `change`，重载尚未开始时旧日历 + 新 post 值的 DOM 可被 `inspect_calendar` 判 `calendar`，`wait_after_action` 提前返回。`open_calendar`/登录跳转也受影响。
- **依据**：§8.2 L500-510 的等待循环只读取当前页面状态；Modal `set_load_mode("none")` 实为不等待加载（V2 自己 L498 已说明）；`wait_after_action` L511 只是复用同等待逻辑；§9.3 L617 在 `login_landing` 仅调用 `Page.get(SIGNIN_URL, expect="signin")` 后继续 `inspect`。需求 §8.4「放号时刻刷新 1 次（不提前抢跑）」、§10 排版/识别基于新页面，若刷新未完成读取旧数据将直接影响命中/提交。
- **修改建议**：
  1. 导航前生成/注入本页面文档标记（如 `window.__usvisaV3DocToken = <token>`），或通过 CDP/DrissionPage 记录旧文档 `performance.timeOrigin`/loaderId；`Page.get` 必须确认"主帧新文档已提交且处于 loading/新 ready 过渡"后才开始分类/inspect；同 URL 重载必须依赖 `timeOrigin`/loaderId 变化而非 URL 变化；`set_load_mode("none")` 下用主帧导航事件或 `readyState` + 身份变化的组合判定，并保留 20 秒超时。
  2. `wait_after_action` 对 `select_post`（会触发页面重载）应用同样的"新文档身份"等待；对 `open_days`/`next_month` 这类局部重绘动作则等待旧文档内状态稳定（可选身份或控件变化），不要误等整页导航。
  3. `Page.get(expect="signin")` 在 `ready` 时还需确认 `page_kind` 为 `sign_in/signed_in`（或等待新文档后由 `login.inspect` 判定），不应把旧 landing 页 `ready` 直接当 SignIn 就绪。
  4. 补 FakePage 旧 DOM→(触发 get)→loading→新 DOM 测试：旧日历先返回 `calendar` 时必须继续等待直到新文档；旧 SignIn/旧 landing 页面不得被 `expect="signin"` 提前接受；`select_post` 不加载完成前不得返回成功。
- **验证建议**：`test_page_get_ignores_stale_document`、`test_page_get_same_url_reload_waits_new_document`、`test_wait_after_select_post_waits_reload`、`test_page_get_signin_does_not_accept_old_landing`。

### TD2-02（P1）§10.2 `late_recovered` 在放号窗口内执行 `select_post`，与"窗口内绝不切换"及需求 §7.5 直接冲突

- **位置**：`docs/technical-design.md:689-690`、`docs/technical-design.md:692`、`docs/technical-design.md:738`、`docs/technical-design.md:1236`、`docs/technical-design.md:1320`。
- **问题**：§10.2 L689 明确"从 T-15 就位检查起直到 r.end，target 固定……窗口内（[r.at, r.end)）绝不切换"，L690/L738 再次要求快读期不切换 post，L738 更写明快速读页期不额外导航/刷新（唯一允许站点请求是点击与 1 次 `late_recovered`）。但同一节 L692 又规定 `late_recovered` 恢复时若页面领馆 != `target`，使用 `select_post` 切换到 target + `wait_after_action` 作为"唯一 1 次导航"，§16.3 L1236 同样写入"若页面不在 target 则 select_post+wait"。这直接违反需求 §7.5/§14.4 #17「快速读页期（放号后 30 秒）内只查当前已加载领馆、不切换」「放号前 15 分钟起固定到下一放号领馆，直到该窗口（放号后 30 秒）结束后才允许切换」。而且 `late_recovered` 的 1 次刷新语义是"立即刷新页面 1 次"（需求 §8.7/§14.3 #14），不是"窗口内切换领馆"。此外 V2 测试 `test_late_recovered_switch_post`（L1320）反向固化了错误行为。
- **依据**：需求 `docs/requirements.md:220-221`（双领馆轮转/固定/快速读页期不切换/两次切换间隔）、`:247`（快速读页期只读已加载页面）、`:397`（验收 #17）。
- **修改建议**：
  1. 删除 §10.2 L692、§16.3 L1236 中窗口内 `select_post` 分支；明确 `late_recovered` 只允许 1 次 `page.get(CALENDAR_URL, expect="calendar", rule)`（针对当前已加载且已固定的 target）。
  2. 若恢复时（窗口内）检测到页面 post != target：这是 T-15/T-5 固定不变量被破坏的异常，直接 `PAUSED(EXIT_ONLY, reason="post_mismatch")`，不切换、不读错领馆；若在窗口前恢复，按 §10.2 T-15 切换规则处理后再进入窗口。
  3. 修正 `test_late_recovered_switch_post` 为断言"窗口内绝不调用 select_post，post 不符即暂停"；补 `late_recovered` 在 post==target 时只执行 1 次 `page.get` 的测试。
- **验证建议**：在 FakePage 记录动作序列，断言 `[r.at, r.end)` 内不会出现 `select_post`/`open_calendar`/额外导航；仅允许 `inspect`/选日/选时/提交/1 次 `late_recovered page.get`。

### TD2-03（P1）§12.5 `no_appointment` 用缺失证据判定，页面改版可能误判已有预约为空并导致重复预约

- **位置**：`docs/technical-design.md:1025-1029`、`docs/technical-design.md:1031-1039`。
- **问题**：`no_appointment` 判定为「认证正信号存在 + 页面无任何确认入口/确认标题 + 无 busy/spinner + 连续 2 次间隔 1 秒读取一致且均为无确认」。这是基于"未匹配到确认入口/标题"的缺失证据；若官网改版了确认入口文案/结构（例如"预约详情/Appointment Details/查看预约"不在匹配列表、入口在折叠菜单/其他页面、或确认信息嵌在 iframe/新组件），页面仍满足"无确认入口/无确认标题"，就会返回 `no_appointment`。非改签且无 `pending_intent` 时 §12.5 L1039 随后继续进入 WATCH，可能再次预约已有预约，违反需求 §9 补充「恢复后若发现官网已有有效预约（与上次意图/成功记录一致），直接按成功收尾，不再重复约」及 §14.5 #24「来源不明则暂停，绝不提交/取消」。此外 `no_appointment` 只要求认证正信号，若用户当前在已渲染的 schedule 日历页但认证正信号样式不同，容易误返回 `indeterminate` 造成保守暂停（后者是安全侧但影响可用性）。
- **依据**：需求 `docs/requirements.md:292`（补充规则）、`:407`（验收 #24）、`:191`（恢复/已有预约语义）、`:314`（成功标准）；V2 §12.5 L1027-1029 的判据；`calendar.js` 基版没有 `appointment_status`，真实站模板未经探针校准。
- **修改建议**：
  1. `no_appointment` 必须有**正面负证据**：经探针/人工记录校准的"无有效预约/无即将到来的预约/新预约入口（Schedule New Appointment）"页面模板指纹或明确空状态文案，且认证正信号/日历页上下文成立；不能仅以"没找到确认链接/标题"推断。
  2. 任何未命中的确认相关入口、未知文案、未知容器、iframe、加载中/异常模板一律 `indeterminate`；`recover_decide` 对无 `pending_intent` 非改签且 `indeterminate` 一律暂停 `existing_status_unclear`（EXIT_ONLY），绝不进入 WATCH。
  3. 若 `appointment_status` 从已渲染日历页读取，`no_appointment` 的上下文应接受"日历页 + 团体/领馆已识别 + 空日历/新预约入口"作为正面上下文，或将其纳入认证正信号，避免正常日历页被误判 `indeterminate`。
  4. 明确 `no_appointment` 需由 P-? 探针/人工记录校准（例如 P-2 或补充 P-5 字段/人工验收记录），在模板未校准时默认 `indeterminate` 更安全。
- **验证建议**：真实 JS fixtures 增加"已有预约但确认入口文案改为 Appointment Details/折叠菜单/未知模板"页面，断言 `appointment_status` 返回 `indeterminate` 而非 `no_appointment`；增加"已认证空状态页面"fixture 返回 `no_appointment`；`recover_decide` 断言 `indeterminate`/`no_appointment` 在无 intent 时的安全分支。

### TD2-04（P1）release/late_recovered 状态仅保存在内存，重启后破坏"每 r.at 窗口至多 1 次导航、失败不二次刷新"

- **位置**：`docs/technical-design.md:697-708`（§10.3 状态"内存+日志"）、`docs/technical-design.md:792-830`（§10.7 重启恢复与不变量）、`docs/requirements.md:257-258`（§8.7 恢复时序）。
- **问题**：`ready_checked_at`、`warmup_attempted_at`、`release_attempted_at`、`release_ok_at`、`late_recovered_used_at`、`late_recovered_ok_at/failed_at`、`missed_reported_at` 全部是内存状态（L697 明确"内存+日志"）。V2 又把"重启场景"当作恢复事件（L792：`pause_started_at` 取上次 `status.json.updated_at`），但新进程启动后这些 flags 全为 None/False：
  1. 放号刷新失败 → `PAUSED(EXIT_ONLY)`（`late_recovered_failed` 或网络错误）→ 用户在同一窗口内重启：新进程 `late_recovered_used_at(r.at)` 为空，§10.7 满足 `resume_now_lb < r.end and r.at <= resume_at`，会再执行 1 次 `late_recovered` 导航，合计窗口内已有 2 次导航（原 release_refresh + 重启 late_recovered）。
  2. 放号刷新成功 → 暂停/进程退出 → 同窗口重启：`release_ok_at` 丢失，新进程会再次走 `late_recovered`（额外导航），或在窗口已过时误记 `missed_release_at`。
  3. `late_recovered` 本身失败后 EXIT_ONLY 重启仍在窗口内：再次获得一次 `late_recovered` 机会，违反需求 §8.7「该刷新失败/超时按 §9 单次暂停，不二次刷新」及 §14.3 #14「恰好 1 次」。
  这使 L830「关键不变量：每个 r.at 在窗口内至多 1 次 release_refresh/late_recovered 导航（成功或失败合计）」与 L828 的不重复结论只在单进程内成立，跨暂停/EXIT_ONLY/崩溃重启不成立。
- **依据**：需求 `docs/requirements.md:257-258`、`:391`（验收 #14）；V2 §10.3 L697-708、§10.7 L792-830。
- **修改建议**：
  1. 将窗口级状态持久化（可放在 `state.json` 新增 `runtime/release_state` 字段或独立原子写 `state/release_state.json`，fsync）：至少记录 `{release_at, post, attempted, ok, late_recovered_used, late_recovered_ok, late_recovered_failed, missed_reported, updated_at}`，覆盖最近窗口及必要历史（保留至少 24h/最近 N 个窗口，启动时清理过期项）。
  2. 每次发起 `warmup/release/late_recovered` 前先持久化置位（fsync 成功后动作），与意图写入同样的安全边界；恢复/启动核对时读取该状态：若本窗口已 attempted/used → `release_refresh`/`late_recovered` 导航次数为 0；失败记录存在 → 直接 `PAUSED(EXIT_ONLY, late_recovered_failed)`；已成功且窗口内 → 仅本地 fast_read（0 导航）；已过窗口且未成功 → 按规则记录 missed 不补刷。
  3. 明确重启场景的 `pause_started_at` 与持久化状态冲突时的优先级（持久化窗口状态优先于内存推导），并在 §10.7 写入判定顺序。
- **验证建议**：FakeClock/FakePage 重启模拟测试：`release_refresh` 失败→EXIT_ONLY→同窗口重启→断言 0 次新 release/late_recovered 导航且暂停；`release_refresh` 成功后暂停→同窗口重启→0 次导航进入 fast_read；`late_recovered` 失败→重启→0 次新导航；窗口过后重启→只记 missed 不补刷；崩溃（写 attempted 后刚发请求即 kill）→重启不二次导航。

### TD2-05（P1）Relay `_expire` 在未持有 `_cond` 时调用 `wait()`，租约看守线程会立即异常退出；锁对象也不统一

- **位置**：`docs/technical-design.md:389-414`（§7.1 V3 relay.py 伪代码）。
- **问题**：`_expire` 伪代码：
  ```python
  with self._cond:
      deadline = self._lease_mono
  if deadline is None:
      self._cond.wait(0.5); continue
  ...
  self._cond.wait(min(30, remaining))
  ```
  两处 `self._cond.wait(...)` 均在离开 `with self._cond:` 后调用；Python `Condition.wait()` 要求调用线程持有底层锁，否则立即抛 `RuntimeError: cannot wait on un-acquired lock`。`start()` 总是启动该线程且初始 `_lease_mono=None`，所以线程第一轮就异常死亡，租约到期永不触发 `stop()`，`set_lease` 的 `notify_all` 也没有等待者。另 `set_lease` 用 `self._cond`、`_track` 用 `self._lock`（L410），若 `_cond` 不是基于 `_lock` 构造，则租约写入与 `_track` 检查之间无共同锁保护，存在竞态。基版 `relay.py:103-114` 用的是 `self._closed.wait(...)`（Event），不会出现该问题；V2 改造引入了此回归。
- **依据**：V2 §6.1 L329 要求租约看守线程；§7.1 L416 要求租约到期内部 `stop()` 作为出口熔断；需求 §12 安全要求 lifetime 硬上限/出口切断。基版实现 `/Users/liuli/github/meiqian/V2/verify_browser_wall/relay.py:103-114` 可对照。
- **修改建议**：
  1. 统一使用一把锁：在 `Relay.__init__` 定义 `self._lock = threading.RLock()`（或 Lock）与 `self._cond = threading.Condition(self._lock)`，`set_lease`/`_expire`/`_track`/`stop` 均在 `with self._lock:` 下访问 `_lease_mono`/`_closed`；或保留 `Event` 用于唤醒，租约到期用墙钟/单调钟循环轮询（如 `while ...: with lock: ...; timeout=min(...); ...`）。
  2. `_expire` 改为在锁内 wait，且 `stop()` 不在持锁状态下调用（避免死锁/重入问题），在锁外执行 `stop()`。
  3. 将 `_lease_expired=True` 的写入同样置于锁内，并确保 `stop()` 幂等。
  4. 单测覆盖：`start()` 后 `_expire` 线程存活；`set_lease(mono+1)` 到期调用 `stop()` 且 `alive()==False`；到期前 `set_lease` 续期不会提前停；`_track` 在到期后拒绝连接。
- **验证建议**：`test_relay_set_lease_monotonic`（真实本地 loopback 监听，不访问外网）、`test_relay_expire_stops_and_alive_false`、`test_relay_set_lease_extends`。

### TD2-06（P1）`submit_terms` 的 45/60 秒等待与"真实 CDP 点击"无法在 `login.js` + 5 秒 `run_js` 契约内完成

- **位置**：`docs/technical-design.md:484-488`（§8.2 `login_action` timeout=5）、`docs/technical-design.md:128`（§3 所有 JS 调用 timeout=5）、`docs/technical-design.md:583`（§9.1 `submit_terms`）、`docs/technical-design.md:633-636`（§9.3）。
- **问题**：
  1. `login_action` 固定 `page.run_js(LOGIN_JS, action, data or {}, timeout=5)`，§3 也规定所有页面 JS 调用 `timeout=5`；需求 §12.6 明确"单次 `run_js` 超时 5 秒"。
  2. §9.1 `submit_terms()` 要求单个 JS 动作内部轮询 `#submit-agreement` 可用 ≤45 秒、轮询页面离开条款页 ≤60 秒；5 秒 timeout 必然在等待中途超时，登录条款页无法完成，验收 #6（首次条款页自动完成）不可达。
  3. §9.1 还要求 `submit_terms()` 做"真实 CDP 点击"（Power Pages 只认真实鼠标事件）；CDP `Input.dispatchMouseEvent` 是浏览器协议层动作，普通页面 `run_js` 内 JS 无 CDP 通道，JS 只能 `el.click()`/合成事件，正是基版 `b2c.handle_terms`（`b2c.py:172-230`）用 Python `_click`（`b2c.py:62`）解决的问题。
- **依据**：V2 §8.2 L485、§3 L128、§9.1 L583；需求 `docs/requirements.md:339`（单次 `run_js` 超时 5 秒）、`:380`（验收 #6）；meiqian `/Users/liuli/github/meiqian/scripts/executor/step2_register/b2c.py:172-230`（基版为 Python 循环 + `_click` 真实点击，不是单次 JS 轮询）。
- **修改建议**：
  1. 将条款流程改为 Python 状态机驱动、每次 JS/Python 动作 ≤5 秒：`inspect_terms`（5s 内检查表单渲染/两项勾选状态/按钮可用/是否出现挑战/验证码/是否离页）→ Python 真实点击（DrissionPage 元素 `click()` 或 CDP `Input.dispatchMouseEvent`，带回读重试）→ Python 轮询 `inspect_terms`（≤45s/≤60s 总时限由主循环计）→ Python 点击 `#submit-agreement`（真实点击）→ Python 轮询离页/挑战/验证码。任何单个 `run_js` 不超过 5s；总等待时限在 Python 侧控制。
  2. `login.js` 只保留只读 `inspect_terms`/辅助状态读取与必要的非受信任点击动作接口；明确 `submit_terms` 不再作为单个 JS 动作实现（从 `action` 枚举移除或改名为 Python 驱动步骤）。
  3. 更新 §9.3、§19.1/§19.2 测试用例（条款真实点击/45s/60s/挑战/失败暂停）与 §17 事件记录。
- **验证建议**：真实 JS 层 + Fake/Cdp 点击桩测试：提交按钮 45 秒后才可用时仍成功（Python 轮询，单次 `run_js` ≤5s 断言）；60 秒未离页→`terms_failed`；点击遇挑战→`manual_needed`/`MANUAL_WAIT`；`fill_credentials`/`submit_kba` 仍保持 5s 契约。

### TD2-07（P1）真实 JS 离线测试台的 HTTP 127.0.0.1 来源与 `calendar.js` 的 HTTPS/官网 host 守卫冲突，测试无法按设计执行

- **位置**：`docs/technical-design.md:1287-1292`（§19.1 第 2 层）、`docs/technical-design.md:1267`（§18 calendar.js 复制+扩展）、`docs/technical-design.md:1336`（§19.3 静态检查）。
- **问题**：§19.1 规定在 `127.0.0.1` 临时静态 **HTTP** 服务器上加载 mock 页面，通过 DrissionPage 执行真实 `usvisa_v3/calendar.js` / `login.js`，并用 `--host-resolver-rules="MAP * 127.0.0.1, EXCLUDE localhost"` 阻止外网。V2 §18 说 `calendar.js` 自 meiqian `V2/booking/calendar.js` 复制+扩展，未说明移除/改写其入口守卫；基版 `calendar.js:10-11` 明确：
  ```js
  if (here.protocol !== "https:" || !["www.usvisascheduling.com","usvisascheduling.com"].includes(here.host))
    return {kind:"access"};
  ```
  若按 §19.1 以 `http://127.0.0.1:<port>/...` 加载，真实 `calendar.js` 会对所有动作返回 `{kind:"access"}`，§19.1 声称覆盖的领馆/日历/名额/full/date_only/确认页/`appointment_status`/高亮等全部无法测试；若改用 `https://www.usvisascheduling.com` 经 `--host-resolver-rules` 指向 127.0.0.1，则需本地 HTTPS 证书与 443 端口（`location.host` 包含非 443 端口也会失败），§19.1 未给出路径/cert/端口方案。`login.js` 如沿用同样的官网 host 守卫也会遇到相同问题。
- **依据**：`/Users/liuli/github/meiqian/V2/booking/calendar.js:10-11`；V2 §19.1 L1289（127.0.0.1 HTTP）、§18 L1267（未提 guard 改造）、需求 §12.7/§14.5 #28（离线模拟站回归要求）。
- **修改建议**：
  1. 明确离线 harness 的来源方案并落盘：方案 A（推荐）——在 `calendar.js`/`login.js` 中加入**仅由规则 payload 显式测试开关授权**的 loopback 来源允许（如 `rule.test_origin === location.origin && location.hostname === "127.0.0.1"`，生产 payload 永不设置该字段，静态测试断言生产 Rule payload 不含 `test_origin`）；或方案 B——本地 HTTPS server + 自签证书 + `--ignore-certificate-errors` + Chrome 代理/端口映射使 `location.protocol==="https:"` 且 `location.host` 为官网域名（需解决 443 端口/证书信任链路并写入测试文档）。
  2. §19.1 明确 mock 页面 URL、Chrome 启动参数、证书/来源开关与 `calendar.js`/`login.js` 守卫的关系；§19.3 静态检查补充"生产 payload 不含测试来源开关"。
  3. 增加 `test_js_harness_origin_guard`：在 mock 来源下真实执行 `calendar.js` 至少一个 `inspect` 得到 `{kind:"calendar"}`（非 `access`），防止回归为全 `access`。
- **验证建议**：同上；另确保 harness 不访问外网（Chrome `--host-resolver-rules`/代理禁用/loopback 监听检查）。

### TD2-08（P1）实际路径 route 未在第一份日历样本处可靠固化，`"auto"`/`route_verified=false` 下确认页 route 校验可被空回退绕过

- **位置**：`docs/technical-design.md:852-853`（§11.1 `Rule.route/route_verified`）、`docs/technical-design.md:981`（§12.2 route 校验）、`docs/technical-design.md:1036`/`1043`（§12.5）、`docs/requirements.md:314`/`451`（需求 §11.1 路线核对）。
- **问题**：需求 §11.1/§14.4 #15（`docs/requirements.md:314`、`:451`）要求"按首次进入日历页记录的实际路径（面签/免面签）核对确认页"。V2 `Rule.route` 初始值可为 `"auto"`（配置无 route 字段，§5.1 未配置；§11.1 注释列 `"auto"|"interview"|"waiver"`），`route_verified` 初始 false；仅 §12.5 第 5 步 L1043 提到"通过后记录实际 route（首次日历样本的 route 写入 rule.route 与 route_verified=True）"。但：
  - 首次启动若 `appointment_status` 从 home 页读取且无既有预约，尚未取得日历样本即进入 WATCH；§10.3 L735"启动先读"只调用 `inspect_calendar("inspect")` 一次，未要求写回 `rule.route/route_verified`。若实现未在 WATCH 首次日历样本处固化，`rule.route` 保持 `"auto"`。
  - §12.2 L981 的核对公式为 `sample.route || rule.route == rule.route`。当 `rule.route=="auto"` 且 `route_verified==false`：generic 确认页返回 `sample.route=""` → `"" || "auto" == "auto"` 为真，**未核对实际路径也判成功**；若确认页标题明确为 `interview`/`waiver` 而 `rule.route` 仍为 `"auto"`，则 `"interview" != "auto"` → 误判 `confirmation_mismatch`。
  - V3 脚本扩展规则"generic 标题在 `route_verified=true` 时回填 `rule.route`，缺省再 fallback `rule.route`"（§12.2 L981）同样在 `route_verified=false` 时退化。
- **依据**：需求 `docs/requirements.md:314`（成功标准：按首次进入日历页记录的实际路径核对确认页）、`:451`（首次进入日历页记录实际路径）；V2 §11.1 L852-853、§12.2 L981、§12.5 L1036/L1043、§10.3 L735。
- **修改建议**：
  1. 明确捕获点：在 WATCH/READY_CHECK/首次 `inspect_calendar("inspect")` 得到 `calendar`/`empty` 样本且 `sample.route ∈ {"interview","waiver"}` 时，立即写 `rule.route=sample.route`、`route_verified=True`，并持久化到 state/status 证据（记录首次进入日历路径）；若首次日历标题为 generic（`sample.route==""`），记录 `route=""` 并保持 `route_verified=False`（或按探针校准确定实际路径），不得将 `"auto"` 当作已核实路径。
  2. §12.2 成功条件改为：必须 `route_verified==True` 且 `rule.route in {"interview","waiver"}`；确认页 `sample.route` 若返回明示值必须等于 `rule.route`；generic 确认页只有在 `route_verified==True` 时才允许以 `rule.route` 回填通过，否则判 `unverified_confirmation`/暂停（不得以 `"auto"` 空回退通过）。
  3. 若确认页标题明示路线与 `rule.route` 冲突，应 `confirmation_mismatch` 暂停；确认页 generic 且首次日历也是 generic 时，按需求由探针/人工确认路径策略后设计（默认暂停/核对，不静默成功）。
  4. 补测试：首次日历 interview 后 generic 确认成功（route 回填 interview）；首次日历未记录 route 时 generic 确认不判成功；waiver 日历 + interview 确认暂停；确认页缺 route 且 `route_verified=false` 暂停。
- **验证建议**：真实 JS 层确认页 generic/interview/waiver fixtures + Python `confirm_matches` 单测覆盖 `rule.route` 各初始状态；断言 `"auto"` 永不作为成功匹配值。

---

### TD2-09（P2）普通新启动落入放号窗口被当作恢复事件，误记 `late_recovered` 且绕过正常启动语义

- **位置**：`docs/technical-design.md:792-795`（§10.7 "或启动完成进入核对前"）、`docs/technical-design.md:1230-1240`。
- **问题**：§10.7 将"启动完成进入核对前"一律视为恢复事件；`pause_started_at` 在无上次 `status.json` 时取 `resume_at`，因此普通首次启动/正常启动恰好落在 `[r.at, r.end)` 内会满足 `resume_now_lb < r.end and r.at <= resume_at`，触发 1 次 `late_recovered` 导航并记录 `late_recovered=true`、`release_attempted_at=True`。需求 §8.7 的 `late_recovered` 语义明确针对"人工验证/OTP 跨放号恢复"（`docs/requirements.md:257`、验收 #14 `:391`）；普通启动是否应记 `late_recovered` 未定义。功能上虽仍是 1 次刷新（相当于晚启动的 release_refresh），但状态/统计/测试口径会混淆，且与 TD2-04 的持久化语义叠加时容易误判。
- **修改建议**：仅当存在上次暂停/人工等待记录（`state.phase=="paused"` 或上次 `status.json` 的 `manual_since`/`state==PAUSED|MANUAL_WAIT`，或运行内从 MANUAL_WAIT/PAUSED 离开）时才走恢复判定；无暂停历史的普通启动按 `due_action` 的窗口规则处理（窗口内按 `release_refresh` 或明确的启动迟到策略，不设置 `late_recovered`），并写入测试口径。
- **验证建议**：`test_fresh_start_in_window_not_late_recovered`、`test_restart_from_pause_uses_recovery`。

### TD2-10（P2）`has_confirmation_link` 返回的 `link_selector` 未被 `open_confirmation` 使用，检测与打开正则不一致

- **位置**：`docs/technical-design.md:1027-1028`（§12.5）、`docs/technical-design.md:1033`、`docs/technical-design.md:1038`。
- **问题**：`appointment_status` 的 `has_confirmation_link` 检测入口文本匹配 `确认单|确认预约|确认信|Appointment Confirmation|Print Confirmation|Confirmation Letter` 或 href 含 `/confirmation`，并返回 `link_selector`；但 §12.5 随后的"调用既有 `open_confirmation`（页面内点击）"在基版 `calendar.js` 中只匹配 `waiverConfirmation/interviewConfirmation/genericConfirmation`（如"预约确认单/面签确认/Interview Appointment Confirmation/Appointment Confirmation"），不识别"确认预约/Print Confirmation/Confirmation Letter/href /confirmation"。因此 `has_confirmation_link` 判真但 `open_confirmation` 找不到链接时，会被归为"打不开"→ `existing_status_unclear` 暂停（虽安全但不满足已有预约正常核对/成功收尾，验收 #24 可用性受影响）。
- **修改建议**：让 `open_confirmation` 接受 `appointment_status` 返回的 `link_selector`（或由 Python 用真实 CDP 点击该 selector），仅在 selector 失效时回退到既有正则；或统一两处匹配规则并补真实 JS fixtures 覆盖 `确认预约`/`Print Confirmation`/`Confirmation Letter`/`href=/confirmation`。
- **验证建议**：真实 JS 层 `appointment_status` + `open_confirmation(selector)` 联动测试。

### TD2-11（P2）提交返回 `{kind:"access"}`（明确在点击前返回）未列入 `PRE_CLICK_SAFE_KINDS`，导致不必要地保留意图白等 60 秒并暂停 `submission_unclear`

- **位置**：`docs/technical-design.md:965-966`（§12.1）。
- **问题**：基版 `calendar.js` 在 host/protocol、非 schedule 路径/标题不匹配时会在任何点击前返回 `{kind:"access"}`（`/Users/liuli/github/meiqian/V2/booking/calendar.js:10-11,90,98,104`）。V2 `PRE_CLICK_SAFE_KINDS` 未包含 `access`（也未包含 `payment_gate`），按 L966 会当"可能已点击"保留意图进入 VERIFYING，白等 60 秒后 `submission_unclear` 暂停。虽然不会重复提交（安全侧），但把明确未点击的页面跳转/守卫返回误报为结果不明，影响恢复体验与验收 #21 的语义清晰性。
- **修改建议**：明确 `access`（及 `payment_gate` 等仅在 submit 点击前返回的 kind）在 submit 路径应经 `gates` 分类：登录/挑战/blocked/network_error → 按 §14 暂停（保留或清除意图按是否可能点击处理；此类返回发生在点击前可清意图）；否则清意图回 WATCH。或将 `access` 纳入预点击安全集合但单独走 gates 分类，不直接回 WATCH。
- **验证建议**：FakePage 返回 submit→`access` 时断言不进入 60s VERIFYING、按 gates 分支处理；真实 JS 层断言 access 返回位于 click 前。

### TD2-12（P2）普通 `release_refresh` 成功/失败是否显式置 `release_ok_at` 未写入执行步骤

- **位置**：`docs/technical-design.md:703-705`（状态定义）、`docs/technical-design.md:723-726`（`due_action` fast_read 依赖）、`docs/technical-design.md:736`（刷新动作执行）。
- **问题**：§10.3 L704 仅以括号描述 `release_ok_at`"释放刷新导航成功返回终态后置；用于状态"，但刷新动作执行段 L736 只写 `page.get`/失败暂停/清空筛选状态，§16.2 也只描述刷新 1 次，没有明确"成功置 `release_ok_at(r.at)=True`、失败置 False"的步骤；而 L725 `fast_read` 条件依赖 `release_ok_at(r.at)`。实现者若遗漏置位，放号刷新成功后不会进入快速读页期；若失败置位语义不清，配合 §10.7 可能误走 late_recovered/重刷。
- **修改建议**：在 §10.3 刷新执行段与 §16.2 明确写出：`release_refresh` 发起前 `release_attempted_at=True` 并持久化；返回终态成功后 `release_ok_at=True`（持久化）→ 进入 fast_read；`PageNetworkError`/失败/暂停时 `release_ok_at=False` 且本节不再发 release_refresh；补 `test_release_refresh_success_sets_ok_and_enters_fast_read`、`test_release_refresh_failure_no_retry`。
- **验证建议**：FakeClock/FakePage 在 r.at 后断言动作序列 `release_refresh` → `fast_read`。

### TD2-13（P2）改签 `verify_current` 在选中新日期/时段之后调用，未约束其不得导航/破坏已选状态

- **位置**：`docs/technical-design.md:1053-1056`（§13.1 Protocol）、`docs/technical-design.md:1072-1074`（§13.3 顺序）。
- **问题**：§13.3 要求先通过 `open_entry` 选中新日期/时段，再调用 `adapter.verify_current(page, rule, expected)` 只读核对当前预约全字段；`verify_current` 只约定"只读核对"，未约定不得导航或改变页面状态；而同一 Protocol 的 `read_old_reference_state` 明确"必要时只读导航到预约记录"。若适配器实现 `verify_current` 需要跳转到预约详情页，已选的新日期/时段会丢失，随后 `submit_intent` 提交失去选中态或失败。
- **修改建议**：在 Protocol 明确 `verify_current` 必须非破坏性（在当前页读取或使用不会丢失已选控件的只读接口）；若必须导航，则 `verify_current` 返回后须重新 `open_entry`/重新选中并通过 `inspect_calendar` 再次确认 `selected_day == intent.date`、`selected_times == [intent.time_slot]`，再写意图并 `submit_intent`；FakeAdapter 增加 `verify_current` 导航导致重选的测试。
- **验证建议**：`test_reschedule_verify_nav_reselects_before_intent`、`test_reschedule_verify_current_non_destructive`。

### TD2-14（P2）登录掉线自动重试条件要求两字段均为空，排除了"页面已预填且与配置一致"的无冲突场景

- **位置**：`docs/technical-design.md:643-646`（§9.3）。
- **问题**：需求 §9 表（`docs/requirements.md:191`、`:278`、验收 #10 `:384`）：登录掉线"无验证码/无 OTP 且页面无冲突内容 → 自动重试登录 1 次；有验证码/OTP/已填内容不符 → 直接暂停；页面已有不同账号内容绝不覆盖"。V2 L645 要求 `prefilled.username_nonempty == false && prefilled.password_nonempty == false` 才自动重试；若持久 profile/浏览器自动填充使预填字段非空但值一致（无冲突），V2 会直接暂停而不自动重试 1 次，与需求"无冲突内容→自动重试"不一致。同时 `inspect` 只返回布尔，Python 无法判断预填值是否一致，但 `fill_credentials` JS 已有"已有相同值不动 / 不一致返回 mismatch"的安全机制（§9.1 L576）。
- **修改建议**：将自动重试判定改为"无 captcha/OTP/challenge/error_kind 且 `login_retry_used==False`"，然后调用正常登录流程 `fill_credentials`：JS 侧对一致预填保持并点击，对不一致返回 `mismatch` → 暂停；这样不覆盖现有内容且满足无冲突重试 1 次。
- **验证建议**：`test_login_lost_retry_prefilled_same`（一致预填→重试 1 次）、`test_login_lost_prefilled_conflict_pauses`（不一致→mismatch 暂停不覆盖）。

### TD2-15（P2）`set_upstream` 保留在 V3 源码与静态检查"扫描到标识符即失败"仍存在表述矛盾

- **位置**：`docs/technical-design.md:385`（§7.1）、`docs/technical-design.md:1312`（§19.2 #9）、`docs/technical-design.md:1335`（§19.3）。
- **问题**：§7.1 L385 说 V3 "源码中保留该方法的移植版本但静态测试禁止 V3 调用"；§19.2 #9 L1312 写"静态红线……`set_upstream` 调用"，测试说明是扫描 `.../set_upstream` 标识符（若按字面扫描整个 `usvisa_v3/**`，方法定义 `def set_upstream` 会触发失败）；§19.3 L1335 写"不调用 `set_upstream`"（偏向调用检查）。三处口径不一致，容易导致测试实现/静态断言误报，也与"全文 V3 不使用 set_upstream"（TD1-28 回复）不符。
- **修改建议**：最简为 V3 `relay.py` 直接删除 `set_upstream` 方法（单次运行固定出口，无热切换需求），仅保留构造参数/`set_lease`；若确需保留移植方法，则 §19.3 静态检查改为 AST/正则只检查调用表达式（排除 `def`）并明确说明，且 §7.1 与 §19.2 #9 统一措辞。
- **验证建议**：静态测试对故意插入 `relay.set_upstream(...)` 调用应失败、对不存在的定义/仅 def 不失败（按选定方案）。

### TD2-16（P2）夜间校验区间端点语义未定义（半开夜间 vs 闭区间候选）

- **位置**：`docs/technical-design.md:305-306`（§5.4 #10）、`docs/technical-design.md:756`/`763`（§10.5）。
- **问题**：需求 `docs/requirements.md:139`/`:251`/`:390` 要求拒绝"放号时刻或预热时段落在夜间休息区间内（除非关闭夜间休息）"。V2 夜间判定为半开 `[23:00,07:00)`（L756），但 §5.4 #10 用"闭区间 `[r.at - warmup_minutes, r.at + release_window_seconds]` 与夜间区间相交"描述，未说明夜间端点是否按半开、是否包含 `r.end`/预热左端点。例如放号 T=07:05、预热 5 分钟 → 候选区间 `[07:00, 07:05:30]`：按半开夜间 `[23:00,07:00)` 不应拒绝（且 §10.5 L757 明确 07:05 放号时 06:50 就位检查在夜间仍做本地检查），但若实现把夜间当闭区间 `[23:00,07:00]` 会误拒合法配置；反向若漏查放号时刻恰好 23:00 等边界也可能误放行。
- **修改建议**：明确相交判定公式：夜间 `N = [23:00,07:00)`（跨午夜按半开拆分），仅检查预热时段与放号时刻 `[r.at-warmup, r.at]`（是否包含窗口 `r.at+window` 按产品定义明确，建议只要求预热开始至放号时刻不落入夜间，窗口可顺延出夜间）；补边界测试：`07:05` 放号通过、`07:00` 放号/`06:55` 预热拒绝、`23:00` 放号拒绝、`22:30` 放号+5m 预热拒绝。
- **验证建议**：`test_night_release_validation_boundaries`。

### TD2-17（P2）双领馆 T-15 切换与"两次切换至少间隔一个完整刷新间隔"在 `poll_interval > ready_lead - warmup` 时可能冲突

- **位置**：`docs/technical-design.md:686-691`（§10.2）、`docs/technical-design.md:305`（§5.4 #9）。
- **问题**：§10.2 L688 若距上次切换不足 `poll_interval_seconds` 则延后到 `last_switch_mono + interval`，若该时刻晚于 `r.at - warmup` 则"把切换合并进 T-5 预热动作"。需求 `docs/requirements.md:220` 要求"两次切换至少间隔一个完整刷新间隔"。若配置允许 `poll_interval_seconds > ready_lead_minutes*60 - warmup_minutes*60`（如 ready_lead=15m、warmup=5m、poll_interval=15m）且上次切换恰在 T-15 前，则合并到 T-5 的切换与上次间隔可小于 15m，违反需求。
- **修改建议**：在 §5.4 #9 增加配置约束或在切换调度中保证间隔：例如要求 `poll_interval_seconds <= (ready_lead_minutes - warmup_minutes)*60`（保证 T-15 到 T-5 之间至少一个完整轮询间隔），或若无法满足则提前暂停/报配置错误；补边界测试。
- **验证建议**：`test_dual_post_switch_interval_constraint`。

### TD2-18（P2）暂停跨多个放号窗口时仅记录最近一个 `r` 的 missed，其他错过窗口无提醒/无记录

- **位置**：`docs/technical-design.md:792`、`docs/technical-design.md:818-827`。
- **问题**：§10.7 从所有已配置领馆 release 中取满足条件"的最近一个 `r`"，`resume_now_lb >= r.end` 时只对这一个 `r` 记录 `missed_release_at`/提醒；若人工暂停/夜间/故障跨过两个领馆的两个放号窗口（或广州双窗口），较早窗口只按"取最近一个"被忽略，未在 `events.jsonl`/提醒中记录错过。需求 §8.7/§14.3 #14 要求恢复时已过 `release_at+30s` 记录 `missed_release_at`（单一字段虽可只存最近，但事件/提醒记录应有可追踪性）。
- **修改建议**：明确多窗口跨过的处理：对 `(pause_started_at, resume_at]` 内已结束的所有 release 逐一写 `release_missed` 事件/日志；`status.missed_release_at` 保存最近一次（或增加 `missed_releases` 列表）；仅对最近一个发送主强提醒或合并汇总；补多窗口暂停测试。
- **验证建议**：`test_pause_spans_multiple_releases_missed_events`。

### TD2-19（P2）§19 测试映射需随上述修订同步（若干测试名称/断言编码了错误行为或遗漏新场景）

- **位置**：`docs/technical-design.md:1300-1331`（§19.2）、`docs/technical-design.md:1287-1292`（§19.1）。
- **问题**：例如 §19.2 #17 的 `test_late_recovered_switch_post` 编码了窗口内切 post 的错误行为（应先按 TD2-02 修正）；`test_page_get_waits_loading` 未覆盖旧文档身份；条款测试需改为 Python 驱动分步/CDP 点击（TD2-06）；真实 JS harness 需补来源守卫断言（TD2-07）；`appointment_status` 需补未知模板→`indeterminate`（TD2-03）；release 状态持久化需重启测试（TD2-04）；route 记录/确认校验测试（TD2-08）。
- **修改建议**：在修复 TD2-01～TD2-08 时同步更新 §19.1/§19.2/#9 等映射，保证每条新行为有离线测试覆盖；避免测试名称与需求相反。
- **验证建议**：测试清单评审 + CI 覆盖检查。

---

## 四、V2 事实抽查与需求覆盖补充

### 4.1 meiqian 事实抽查（只读）

- **IPRoyal 密码拼接**：`/Users/liuli/github/meiqian/scripts/local/check_iproyal.py:48-50` 为 `f"{base_pass}_session-{session}_country-{country}_lifetime-{lifetime}"`，V2 §5.2 L267 `f"{base}_session-{sid}_country-{country}_lifetime-{lifetime_minutes}m"` 格式一致；默认 `country=us`（符合需求 §13 提示的 V3 默认），`lifetime_minutes` 整数 6..180 与基版 `--lifetime 1m~180m` 及 V3 硬上限推导一致。
- **`relay.py` 基版**：`/Users/liuli/github/meiqian/V2/verify_browser_wall/relay.py:59-114` 使用 `time.time()`、`_closed` Event wait、仅在 `lease_until` 非空时启动 `_expire`；V2 的改造方向（单调时钟、`set_lease`、总是启动、`alive()`）正确，但伪代码存在 TD2-05 的锁问题，且 §7.1 保留 `set_upstream` 与静态检查矛盾（TD2-15）。
- **`calendar.js` 基版**：`/Users/liuli/github/meiqian/V2/booking/calendar.js:10-11` 有 HTTPS/官网 host 守卫（影响 TD2-07）；`:21 isPost`、`:72 confirmation` 返回无 `post`（确认 TD1-03 的扩展必要）；`:90/98/104` 预点击返回 `access`（TD2-11）；`:172-205` 确认正则与 `PRE_CLICK_SAFE_KINDS` 对照一致（`changed` 在 `click()` 之前返回，确认 TD1-25 白名单逻辑成立）。
- **`worker.py` 基版**：`/Users/liuli/github/meiqian/V2/booking/worker.py:341-365` 证实 V2 §11.2 的 `skipped`/`observed_months`/`date_only_seen`/刷新清空筛选语义与 Reference 一致。
- **`b2c.py` 基版**：`/Users/liuli/github/meiqian/scripts/executor/step2_register/b2c.py:62` 的 `_click` 为 Python CDP/真实点击封装，`:172-230 handle_terms` 是 Python 循环（45s 等待 + 60s 离页），证实 TD2-06：不能把 45/60s 与"真实 CDP 点击"塞进单个 5 秒 `run_js` 的 `login.js`。

### 4.2 需求覆盖结论

V2 对需求 §3～§14 的覆盖较 V1 明显完善；除上述 TD2 问题外，核心条款（单机单人、固定代理/家宽禁用、人工验证/CF/OTP/打码红线、意图先 fsync、结果不明只读核对不重复提交、探针归档字段门槛、单实例/profile 锁/证据权限/脱敏/夜间/预算硬上限/双源改签/统一结果评估）均已有专门章节映射。未发现与定稿需求硬约束相反的设计方向（除 TD2-02 窗口内切 post 与 TD2-03 缺失证据判定两处直接违背需求条款的局部规则）。

---

## 五、值得肯定的修订点

1. **筛选状态机**：§11.2 完全对齐 `worker.py` 的日期先选、局部重绘不清 `skipped`、刷新清空的复杂语义，并给出 7 类测试映射。
2. **探针门槛**：P-2/P-3 从"布尔缓存"提升为归档 `observations` 字段强校验，直接满足"禁止手工布尔绕过"。
3. **时钟与安全边界**：不可变 `ClockAnchor` + 低 uncertainty 过滤 + `now_lb/now_ub` 保守触发方向明确，慢 RTT 不抢跑。
4. **改签统一评估器**：§13.4 的 8 组合表覆盖旧 reference gone/present/unknown 与新确认 match/mismatch/unverified/absent，旧消失新未确认定为 critical 最高告警，较 V1 完整。
5. **fsync 边界**：§15.4 明确 state/意图/确认/证据 fsync 与 status 心跳免 fsync，答案清晰可测。
6. **测试规划**：真实 JS 层、本机无网集成层、人工验收模板的方向正确（需修正 TD2-06/07 的可执行性细节）。

---

## 六、最终结论（重申）

**有条件同意（未达共识），剩余 P0/P1 共 8 条（P0：0 条；P1：8 条，TD2-01～TD2-08）。**

- 请优先修复 TD2-01～TD2-08（均为 P1），并同步更新 §19 测试映射（TD2-19）；
- P2（TD2-09～TD2-18）建议在实现前/实现中一并处理；
- 完成 P1 修订并复审关闭后，可进入实现阶段；当前 V2 不建议直接定稿。
