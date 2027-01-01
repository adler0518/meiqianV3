# 美签守候 V4（usvisa_v3）

Mac 本机多实例美签预约守候工具：固定代理出口 + 可见 Chrome + 人工门（CF/验证码/OTP/KBA 绝不自动破解）+ 放号节奏调度 + 只读状态台 + 本地管理台（真实实例资料维护）。

> 约束：一律代理 IP（禁家宽/直连/自动换 IP）；绝不重复提交；结果不明一律人工核对。

## 控制台启动方式

**1）本地管理台（真实实例资料维护，可修改/补充必填项）**

```bash
cd /Users/liuli/github/meiqianv3
python3 -m usvisa_v3.admin_console --port 8765
# 输出：美签守候 V4 管理台: 127.0.0.1:8765
# 浏览器打开 http://127.0.0.1:8765/ ，Ctrl+C 停止；端口占用换 --port 8766
# 默认读取仓库根 instances.json，可用 --instances <path> 指定
```

# 1. 查谁占着 8765
lsof -nP -iTCP:8765 -sTCP:LISTEN

# 2. 拿到 PID 后温和关闭（换成上面查到的数字）
kill -INT <PID>



- 仅监听 `127.0.0.1`；读取真实 `instances.json` / `config.json` / `secrets.env`（不再包含 Mock 订单，`ORD-20261230-1001/1002` 已删除）。
- 列表与详情展示真实用户资料；详情中必填项带 `*` 号，缺项显示“待填写（必填）”，可在“资料维护”里修改/补充并保存回 `config.json` / `secrets.env`（0600）。
- 登录密码与安全答案明文不会出现在接口/页面中（只显示“已设置/未设置”）。
- 接口：`GET /`、`GET /api/orders`、`POST /api/action`（`reload`、`update_profile` + `order_id` + `profile`）。
- 测试：`python3 -m unittest usvisa_v3.tests.test_admin_console -v`

**2）只读状态台（真实实例运行观察，只读无操作）**

```bash
# 多实例
python3 -m usvisa_v3 status --instances instances.json [--watch] [--port 8765]
# 单实例
python3 -m usvisa_v3 status --workdir <workdir> [--watch] [--port 8765]
```

**3）主程序（真实抢号，需 0600 权限的 instances.json / config.json / secrets.env + P-1~P-4 探针归档）**

```bash
# 多实例（启动器先全量预检，任一失败则全部不启动）
python3 -m usvisa_v3 --instances instances.json [--active-dir ~/.usvisa_v3/active]
# 单实例（ID 记为 default）
python3 -m usvisa_v3 --config config.json --secrets secrets.env [--workdir <dir>] [--active-dir <dir>]
```

## SOP（标准作业流程）

1. **准备配置**：`chmod 600` 所有 `instances.json` / `config.json` / `secrets.env`；每实例独立 config/secrets/workdir/probes；成员、账号、固定代理 session、期望出口 IP 全局互不冲突。
2. **完成探针**（用户人工低频执行真实官网/代理）：`probes/P-1..P-4`，绑定当前账号指纹；单实例至少 P-1（决定缺省 profile_mode）；双领馆需 P-3 通过且 `post_switch_mechanism="full_reload"`；改签需 P-2 通过；P-4 校准 `no_appointment_positive` / `generic_calendar_route` / 模板。
3. **先只读观察**：运行 `python3 -m usvisa_v3 status ... --watch` 或本地管理台查看/补全真实实例资料。
4. **启动**：`python3 -m usvisa_v3 --instances instances.json`；启动器预检通过后逐个拉起 worker；`start_mode=before_release` 时 worker 先本地倒计时等待（不起 Chrome/代理），到点才 SELF_CHECK。
5. **人工门**：出现 CF/图形验证码/邮箱 OTP/KBA 时状态变 `MANUAL_WAIT`（告警 + Chrome 置前）；由**用户本人**在 Chrome 完成；程序只读检测到恢复后自动续跑（或按需回到 LOGIN/恢复核对）。
6. **放号窗口**：T-15min 就位核对、T-5min 预热、T 刷新、T..T+30s 本地快速找号、命中即提交一次（意图先 fsync），60 秒只读核对确认页；结果不明/不一致 → PAUSED/人工。
7. **成功或暂停**：
   - 成功：`DONE`，证据在 `runs/<run_id>/`（confirmation.png/.txt/.json），状态台/告警展示确认号，保存确认单。
   - `PAUSED`：看状态台 `last_error` / 告警；`EXIT_ONLY` 重启需先人工核对官网；`ENTER_RECHECK` 在启动器控制台输 `<id> recheck`。
8. **控制命令（启动器 stdin）**：`<id> ack`（确认告警）、`<id> recheck`（暂停后核对恢复）、`<id> start`（WAITING_START 放行）、`<id> exit`（让该 worker 安全退出）、`ack all`。`Ctrl+C` 转发 SIGINT 给全部 worker。
9. **停止与退出码**：worker 安全退出=2；单实例 Ctrl+C=130、SIGTERM=0；启动器 Ctrl+C=130；聚合优先级 1 > 2 > 0。
10. **离线自检**：`python3 -m unittest discover -s usvisa_v3/tests -v`。

## 流程图（覆盖当前程序全部流程与细节）

```mermaid
flowchart TD
  %% ===================== ① CLI 入口 =====================
  subgraph CLI["① CLI 入口 usvisa_v3/cli.py"]
    cli0["python -m usvisa_v3 argv"] --> cli1{"参数校验<br/>status 需且仅需 --instances/--workdir<br/>--port 0..65535<br/>--worker 不可与单实例混用"}
    cli1 -->|"非法"| cliErr["打印用法 return 1"]
    cli1 -->|"--instances 且非 --worker 非 status"| launch["启动器 launcher（多实例）"]
    cli1 -->|"--config + --secrets"| single["单实例 run_single：ID=default，workdir 默认仓库根"]
    cli1 -->|"--worker --instances --instance id"| worker["worker run_worker"]
    cli1 -->|"status"| statEntry["只读状态台 status_board"]
    cliAny["任意未捕获异常"] --> cliErr
  end

  %% ===================== ② 启动器 =====================
  subgraph LAUNCH["② 启动器 launcher.py"]
    launch --> lp["preflight(master)<br/>instances.json 版本=1、id 正则、enabled 布尔、config/secrets 非空、workdir 缺省 instances/id<br/>启用条目私权 0600；不可共用 config/secrets/workdir；config/secrets 不可在其他实例 workdir 内<br/>逐启用实例 load_config；跨实例账号/成员/固定代理 session/期望出口 IP 指纹互斥"]
    lp -->|"MasterConfigError 或 errors"| lFail["打印 [启动器] 预检失败，不启动任何实例<br/>return 1（fail-all，0 子进程）"]
    lp -->|"预检通过"| lOk["打印 [启动器] 预检通过：启用 N 个实例：ids<br/>对每个 enabled 起子进程：python -m usvisa_v3 --worker --instances master --instance id --active-dir active<br/>stdin=PIPE close_fds text bufsize=1"]
    lOk -->|"OSError"| lSpawnFail["已启动 worker 发 exit → 关 stdin → 等 30s → SIGTERM 等 5s → kill → return 1"]
    lOk --> lLoop["主循环 0.05s + stdin 读取线程"]
    lLoop --> lStdin{"stdin 一行命令"}
    lStdin -->|"ack all"| lAckAll["向所有存活 worker 写入 ack"]
    lStdin -->|"id ack/recheck/start/exit"| lRoute["路由到目标存活 worker；未知/未启用/已退出打印提示"]
    lStdin -->|"非法格式"| lUsage["打印 [启动器] 用法: id ack / recheck / start / exit 或 ack all"]
    lLoop -->|"SIGINT"| lSig["向全部存活 worker 转发 SIGINT → 等 30s → SIGTERM 5s → kill → 打印 [启动器] 已中断全部实例 → return 130"]
    lLoop -->|"stdin EOF"| lEof["关全部 worker stdin → 等 30s → SIGTERM 5s → kill → 聚合退出码"]
    lLoop -->|"全部 worker 退出"| lAgg["聚合退出码：任一 1 → 1；否则任一 2 → 2；否则其他非 0 → 1；否则 0"]
  end

  %% ===================== ③ Worker 会话启动 =====================
  subgraph SESSION["③ worker/single 会话启动 main_loop.py"]
    single --> sLoad{"load_config 校验 config.json+secrets+P1~P4"}
    sLoad -->|"失败"| sLoadErr["打印 [default] 配置/凭据校验失败 return 1"]
    sLoad -->|"通过"| runner["InstanceRunner(mode=single, id=default)"]
    worker --> wFind{"find_instance 找到且 enabled?"}
    wFind -->|"否"| wErr["打印 [id] 实例配置错误 return 1"]
    wFind -->|"是"| wLoad{"load_config"}
    wLoad -->|"失败"| wErr2["打印 [id] 配置/凭据校验失败 return 1"]
    wLoad -->|"通过"| runner2["InstanceRunner(mode=worker, id)"]
    runner --> ps
    runner2 --> ps
    ps["PersistentState.load state.json"] -->|"失败"| psErr["打印 [id] 状态文件读取失败 return 1"]
    ps -->|"ok 且 phase==done"| doneSkip["打印 [id] 已完成（约上即停），无需重复启动 return 0"]
    ps -->|"ok 且未 done"| lock["SingleInstanceLock run.lock flock 非阻塞"]
    lock -->|"占用"| lockErr["打印 [id] 本实例正在运行 return 1"]
    lock -->|"取得"| sess["_run_session_with_cleanup"]
    sess --> stageInit["_run_session 初始化：<br/>next_release_for_start → planned_release/target_post<br/>before_release：planned_start_at = release.at - N 分钟，need_wait = now < planned_start_at<br/>读 prev_phase/prev_run_id/prev_status<br/>RunEvidence(layout, uuid, instance_id, redactor)<br/>StatusPublisher（1s 心跳，初始 SCHEDULED_WAIT 或 SELF_CHECK，含 posts/target_post/member_count/probe_warnings/pid/create_time）<br/>before_release 写 next_release_at/post；need_wait 记 scheduled_wait_start<br/>_start_io：AlertWorker + InputPort + SIGINT/SIGTERM handler；写 night_rest_active"]
    stageInit --> st{"初始阶段<br/>need_wait ? SCHEDULED_WAIT : SELF_CHECK"}
    st -->|"进入阶段循环"| stages["阶段表：SCHEDULED_WAIT / SELF_CHECK / FIRST_SCREEN / LOGIN / RECOVERY / WAITING_START / WATCH / FAST_READ / MANUAL / PAUSED<br/>DONE → Result(0, done, None, DONE, None)；未知阶段 → exit 1 unexpected_error"]
    sess -->|"异常处理"| exc1{"捕获类型"}
    exc1 -->|"_StopReq"| exStop["按 req 生成 STOPPED 结果（退出码 _stop_code）"]
    exc1 -->|"_PauseReq"| exPause["_enter_pause 写入 PAUSED 后以 paused_exit 结束"]
    exc1 -->|"_Abort"| exAbort["按 abort 的 exit_code/failed_stage/exit_state 生成结果"]
    exc1 -->|"KeyboardInterrupt"| exInt["reason=sigint，single 退出码 130"]
    exc1 -->|"其他异常"| exUnexp["_unexpected_result：failed_stage SELF_CHECK/FIRST_SCREEN/LOGIN，REGISTRY 归 SELF_CHECK，其他 RUNNING；exit 1；fatal_event"]
    sess -->|"finally"| clean["_cleanup(result) 见 ⑨"]
    cmd["InputPort 命令 _on_command"] --> cmdMode{"mode"}
    cmdMode -->|"single"| cmdS["EOF 或 SCHEDULED_WAIT 忽略；其他任意输入置 ack（_enter_requested）"]
    cmdMode -->|"worker"| cmdW["eof → stdin_eof 停止；exit → stdin_exit 停止；SCHEDULED_WAIT 中忽略其他命令；ack → alerts.ack_all；recheck → _recheck_requested；start → _start_requested"]
  end

  %% ===================== ④ SCHEDULED_WAIT / SELF_CHECK / FIRST_SCREEN =====================
  subgraph BOOT["④ 计划等待 / 启动自检 / 首屏"]
    stages --> sw["SCHEDULED_WAIT：仅本地墙钟 wait_for_planned_start(0.5s)+心跳+单实例锁<br/>不启 Relay/Chrome/caffeinate；每 0.5s 更新 detail 倒计时<br/>should_stop → scheduled_wait_end(reason) → _StopReq(worker=2/single, STOPPED)<br/>到达 → scheduled_wait_end(late_by_seconds) → status SELF_CHECK → SELF_CHECK"]
    stages --> sc["SELF_CHECK：layout.prepare 失败→abort state_write_failed<br/>state.set_last_run(run_id)；bootstrap_or_compare（config_state_mismatch→abort）；set_account_fingerprint；save；_self_check_resources；普通异常→abort self_check_failed（启动自检失败，未打开浏览器）"]
    sw -->|"到达"| sc
    sc --> r1["1 _check_stop<br/>2 Chrome 可用性（不可用→abort self_check_failed Chrome 不可用）<br/>3 cleanup_owned_chrome(workdir)（失败仅 WARNING）<br/>4 profile：fresh→cleanup_stale_fresh_profiles + evidence.dir/profile；persistent→persistent_profile；check_profile_lock 失败→abort profile_occupied<br/>5 Caffeinate.start（失败→abort caffeinate_start_failed；degraded→WARNING）→ status caffeinate_pid/ok<br/>6 Relay.start(port=0)→ status relay_alive True"]
    r1 --> r2["7 startup_check(relay, expected_ip, lifetime_minutes)：两次出口采样≥1s 间隔且 IP 一致且等于 expected_ip<br/>异常→停 Relay→abort egress_startup_failed（未打开浏览器）<br/>记录 initial_ip/expected_ip/country/samples/session_start_mono；status egress_* state=verified；country 不符仅 WARNING<br/>8 Clock.from_samples（失败/无 accepted→停 Relay→abort clock_estimate_failed；offset>2000ms WARNING）→ status clock_*；event clock_anchor<br/>9 ActiveRegistry.register(Claim: instance_id,pid,create_time,account_fp,member_fps,proxy_session_fp,egress_ip,workdir_real)<br/>异常→停 Relay；RegistryConflict→event registry_conflict→abort registry_conflict(failed_stage REGISTRY)；其他→abort registry_error；event instance_registered"]
    r2 --> r3["10 ReleaseStateStore 加载（Corrupt→abort release_state_corrupt；IOError→abort release_state_io_error）<br/>11 resume_event = prev_phase==paused 或 prev_state∈{PAUSED,MANUAL_WAIT} 或 prev manual_since；resume_source = restart_from_pause / fresh_start；pause_started_wall=prev manual_since 或 updated_at；resume_at_wall=now；event resume_detected<br/>12 EgressMonitor(interval 60s, max_age 85s, on_change, evidence, probe).start（失败→abort egress_monitor_start_failed）；PageGuard(relay, monitor, sleep_detected)<br/>13 evidence.cleanup_old(retention_days, keep_current=True)<br/>14 Budget(session_start_mono, max_session_minutes, lifetime_minutes, posts, overrides, window_seconds, ready_lead)<br/>15 ChromeLauncher.launch(profile, port, guard, clock)（失败→abort chrome_launch_failed）→ status chrome_pid/running"]
    r3 --> r4["16 Scheduler(cfg, clock, store, page, guard, state, event, log, mono)；set_resume(resume_source, pause_started_wall, resume_at_wall)<br/>17 reschedule_enabled → ProbeConfiguredAdapter(否则 None；无效→abort reschedule_adapter_invalid)<br/>18 LoginMachine / ManualController / Booker(..., tick_cb=_verify_tick)<br/>19 初始化 last_wall/last_mono/last_caffeinate_check；_update_route_status；_refresh_status → FIRST_SCREEN"]
    r4 --> fs["FIRST_SCREEN：_check_stop / guards_tick / _refresh_status / status FIRST_SCREEN 首屏检查<br/>page.get(SIGNIN_URL, signin, rule, deadline=30.0)"]
    fs --> fsRes{"结果分类"}
    fsRes -->|"PageNetworkError kind∈{blocked,site_blocked,site_rate_limited}"| fsBlock["abort first_screen_blocked（首屏被拒，请换 session 或供应商重试）"]
    fsRes -->|"其他 PageNetworkError"| fsNet["abort first_screen_network_error（未重试，请重试启动）"]
    fsRes -->|"BreakerError"| fsBrk["_pause_from_breaker"]
    fsRes -->|"kind=ready 且 new_document 且 page_kind∈{sign_in,signed_in}"| loginIn["→ LOGIN"]
    fsRes -->|"kind=ready_other 且 new_document"| loginIn
    fsRes -->|"kind∈{challenge,site_challenge}"| fsMan["manual.enter(first_screen_challenge) → MANUAL"]
    fsRes -->|"BLOCKED 或其余"| fsNet
  end

  %% ===================== ⑤ LOGIN =====================
  subgraph LOGIN["⑤ 登录状态机 login.py"]
    loginIn --> lgLoop["循环：_check_stop / guards_tick / refresh / consume_enter_ack<br/>有 login_sample 则 login.resume(sample) 否则 login.step(now)"]
    lgLoop --> lgDisp{"页面分类 dispatch"}
    lgDisp -->|"blocked"| lgBlock["pause blocked（登录页被拒）"]
    lgDisp -->|"password_change"| lgPwd["pause password_change"]
    lgDisp -->|"home / schedule"| lgAuth["authenticated → RECOVERY"]
    lgDisp -->|"login_landing"| lgLand["page.get(Signin, 20s)→challenge 则 manual cf_challenge；blocked/network/site_error → fatal first_screen_*；超时 fatal first_screen_network_error；否则回 dispatch"]
    lgDisp -->|"cf_challenge / atlas_captcha / email_otp"| lgMan["manual（MANUAL_WAIT）"]
    lgDisp -->|"login_form"| lgCred["fill_credentials：mismatch→pause credential_mismatch；manual_needed(captcha/otp/其他)→manual；clicked→phase wait_login；changed→继续"]
    lgDisp -->|"kba"| lgKba["match_kba_answer：kba_error→pause kba_rejected；无提示→wait；未唯一匹配→pause kba_unmatched<br/>submit_kba：mismatch→pause kba_prefilled_conflict；changed 首次重分派、再次→pause kba_rejected；clicked→phase wait_login"]
    lgDisp -->|"terms"| lgTerms["terms_check：逐项 real_click 未勾选框（同框≤3 次，失败→pause terms_failed）；checkboxes 全勾→wait_submit<br/>wait_submit：45s 内 #submit-agreement 可用才 real_click，否则 pause terms_failed<br/>wait_leave：60s 内页面离开，否则 pause terms_failed<br/>任何阶段遇 cf/captcha/otp→manual；blocked→pause blocked"]
    lgDisp -->|"loading / unknown"| lgLoad["_loading_since 计时 >60s → pause login_stalled；否则 wait"]
    lgLoop --> lgWait["wait_login：inspect；loading/unknown >30s→pause login_stalled；login_form 带 error_kind→pause login_rejected_*；>30s 仍表单→pause login_stalled；否则重新 dispatch"]
    lgLoop --> lgOut{"LoginOutcome.kind"}
    lgOut -->|"wait / continue"| lgLoop
    lgOut -->|"manual"| lgToMan["manual.enter → MANUAL"]
    lgOut -->|"pause"| lgToPause["_PauseReq(level, policy, failed_stage=LOGIN)"]
    lgOut -->|"fatal"| lgFatal["reason first_screen_blocked→abort FIRST_SCREEN；first_screen*→abort first_screen_network_error；其余→abort LOGIN（登录失败，请重试启动）"]
    lgOut -->|"authenticated"| rec["→ RECOVERY"]
  end

  %% ===================== ⑥ RECOVERY =====================
  subgraph RECOVERY["⑥ 恢复核对 booker.recover"]
    rec --> recS["status RECOVERY 恢复核对<br/>booker.recover(active_window_fn, adapter, rule)"]
    recS --> rvCls{"gates.classify_current"}
    rvCls -->|"challenge"| rvMan["manual → MANUAL"]
    rvCls -->|"blocked / network_error / site_error"| rvPau["pause"]
    rvCls -->|"ready 且 sign_in/signed_out"| rvLogin["need_login → LOGIN"]
    rvCls -->|"其他"| rvAppt["_appointment_status：inspect_calendar(appointment_status)"]
    rvAppt --> rvIndet{"indeterminate 且 detail∈{no_context,empty_marker_not_found,appointment_status_unavailable,unknown}"}
    rvIndet -->|"是"| rvNav{"处于活跃放号窗口?"}
    rvNav -->|"是"| rvHand["window_handoff：不导航，交给窗口决策（_call_recover_window）"]
    rvNav -->|"否"| rvGet["page.get(CALENDAR_URL, calendar, 20s)：challenge→manual；blocked/网络→pause；confirmation 系列→状态；structural/payment_gate→pause；之后重新 classify_current"]
    rvIndet -->|"否"| rvHasLink{"has_confirmation_link?"}
    rvGet --> rvHasLink
    rvHasLink -->|"是且活跃窗口"| rvWinPause["pause submission_unclear/reschedule_current_unclear/existing_status_unclear（pending book 用 ENTER_RECHECK；detail window_protected_confirmation_link）"]
    rvHasLink -->|"是且窗外"| rvOpen["点击确认链接一次（open_confirmation）后重新分类"]
    rvHasLink -->|"否"| rvNoAppt{"no_appointment?"}
    rvNoAppt -->|"需 cfg.no_appointment_positive 校准，否则 indeterminate empty_state_uncalibrated"| rvUncal["indeterminate → 继续判定"]
    rvNoAppt -->|"是"| rvRecheck["隔 1s 再读一次：仅 status=no_appointment 且 positive_marker/confirmation 一致才算 no_appointment，否则 indeterminate read_inconsistent"]
    rvRecheck --> rvDecide
    rvUncal --> rvDecide
    rvAppt -->|"confirmed"| rvConf["observe(route)"]
    rvConf --> rvReDec{"改签 pending?"}
    rvReDec -->|"是"| rvEval["evaluate_reschedule_outcome → 对应 RecoveryOutcome"]
    rvReDec -->|"否"| rvDecide["recover_decide(state, status, rule, adapter, cfg, reschedule_enabled)"]
    rvDecide --> rvPend{"state 有 pending_intent(book)?"}
    rvPend -->|"是"| rvPendDec{"状态"}
    rvPendDec -->|"confirmed"| rvPMatch{"_fields_match(require_reference=False)+_route_verdict"}
    rvPMatch -->|"mismatch"| rvMM["pause confirmation_mismatch"]
    rvPMatch -->|"unverified"| rvUU["pause unverified_confirmation"]
    rvPMatch -->|"ok"| rvSucc["RecoveryOutcome success → （book/existing）finalize（失败或落空→pause submission_unclear ENTER_RECHECK finalize_recheck_drift）"]
    rvPendDec -->|"indeterminate + issue route_mismatch"| rvMM
    rvPendDec -->|"unverified_confirmation/route_unverified"| rvUU
    rvPendDec -->|"其他 indeterminate"| rvPendUnk["pause submission_unclear ENTER_RECHECK"]
    rvPend -->|"否（无改签）"| rvNoPend{"状态"}
    rvNoPend -->|"confirmed"| rvExist{"official 必填且 _fields_match(require_reference=True) 与 _route_verdict 一致?"}
    rvExist -->|"否"| rvExistUnk["pause existing_appointment_unknown / confirmation_mismatch / unverified_confirmation"]
    rvExist -->|"是"| rvProceed["outcome success（既有预约，finalize official）"]
    rvNoPend -->|"no_appointment"| rvProceed
    rvNoPend -->|"其他"| rvExistUnk2["pause existing_status_unclear"]
    rvPend -->|"改签模式（pending 为 reschedule 或 reschedule_enabled）"| rvResch{"confirmed 且与 current_appointment 一致?"}
    rvResch -->|"是"| rvRProceed["proceed reschedule_current_confirmed"]
    rvResch -->|"否（confirmed 不一致）"| rvRBad["pause reschedule_current_mismatch"]
    rvResch -->|"no_appointment / indeterminate / has_confirmation_link"| rvRUnk["pause reschedule_current_unclear"]
    rvProceed --> recAfter["_handle_recovery_outcome：success→DONE；pause→_PauseReq；manual→MANUAL；need_login→LOGIN；window_handoff→_call_recover_window + _apply_recovery_decision"]
    rvSucc --> recAfter
    recAfter --> recRot["rotation_index=0"]
    recRot --> recResume{"scheduler.resume_event?"}
    recResume -->|"是"| recWS["recover_window_state(resume_source, pause_started_wall, resume_at_wall, now_lb, mono, pending_intent) 见 ⑦"] --> recApply
    recResume -->|"否"| recApply["_apply_recovery_decision（见 ⑦ 决策表）"]
    recApply --> recNext{"下一跳"}
    recNext -->|"DONE / MANUAL / LOGIN / PAUSED / STOP"| recAfter
    recNext -->|"无（fresh / 已处理）"| recWatch["_mark_watching：state.set_phase(watching, save)；_update_route_status"]
    recWatch --> recMS{"cfg.pacing.manual_start?"}
    recMS -->|"是"| ws["WAITING_START"]
    recMS -->|"否"| wt["WATCH"]
  end

  %% ===================== ⑦ 守候调度 =====================
  subgraph WATCH["⑦ 正常守候 WATCH 与放号调度 scheduler.py"]
    wt --> wInit["_mark_watching（首次 mark_watch_start(inspect_calendar)：obs state_write_failed/route_mismatch→pause；capture 时 login.reset_retry；多领馆按 sample.post 设 rotation_index；排下次常规刷新）"]
    ws --> wsStep["WAITING_START：status WAITING_START 等待手动 start；_start_requested（single Enter）→ _mark_watching → WATCH"]
    wInit --> wLoop["WATCH 循环：_check_stop / guards_tick / refresh / consume_enter_ack"]
    wLoop --> wProg["_watch_progress_pause：kind∈{None,unrecognized_calendar,loading} 且进度键不变 >60s → 写 page-unrecognized.txt/.png → _PauseReq page_unrecognized policy=ENTER_RECHECK"]
    wProg --> wChk["check_planned_release(planned, now_lb, mono)：planned 且 now_lb≥planned.end 且未 window_ok/missed_reported → fsync missed_reported → event release_missed → reanchor → missed"]
    wChk -->|"missed"| wMissed["_apply_missed：按 post+release_at 去重写 missed 字段 + WARNING + alerts release_missed(strong, repeat=False, defer=True)"]
    wChk -->|"pause(release_state_io_error)"| wPause["_PauseReq"]
    wChk -->|"ok"| wDue["due_action(now_lb, now, pending_intent, night)"]
    wDue -->|"pending_intent"| wPendW["wait reason=pending_intent；若 pending_intent 且 pending → booker.recover → _handle_recovery_outcome"]
    wDue -->|"pause"| wPause
    wDue -->|"manual"| wMan["manual.enter → MANUAL"]
    wDue -->|"wait"| wWait["更新 status detail（_wait_detail：夜间/仅窗口/倒计时）→ sleep 继续"]
    wWait --> wLoop
    wPendW --> wLoop
    wDue --> wApproach{"有 approaching 目标?<br/>r.at - ready_lead ≤ now < r.end（取最早、posts 序）"}
    wApproach -->|"无"| wNoAp{"night?"}
    wNoAp -->|"是"| wNightWait["wait night"]
    wNoAp -->|"否"| wOnlyWin{"only_in_release_window?"}
    wOnlyWin -->|"是"| wOnlyWait["wait only_in_release_window"]
    wOnlyWin -->|"否"| wReg{"regular_due?（poll_interval + jitter ±poll_jitter；due 落 warm_at 前 max(jitter,60s) 内推到 warm_at；轮换 rotation_index）"}
    wReg -->|"是"| wRegAct["run_regular_refresh"]
    wReg -->|"否"| wNotDue["wait not_due"]
    wNightWait --> wLoop
    wOnlyWait --> wLoop
    wNotDue --> wLoop
    wApproach -->|"有，且 now 在窗口内 r.at ≤ now < r.end"| wWin["_window_action(post, r) 读/建 WindowState(post 与 release_at) 字段：<br/>ready_checked / warmup_attempted / warmup_result / release_attempted / release_ok / release_no_data / release_failed / release_retry_used / release_retry_ok / release_retry_failed / late_recovered_used / late_recovered_ok / late_recovered_failed / missed_reported<br/>派生：window_ok=任一 ok；extra_used=retry_used 或 late_used；failed=任一 failed"]
    wWin --> wWinDec{"窗口决策优先级"}
    wWinDec -->|"win.failed"| wWinFail["pause _failed_reason（release_failed→release_refresh_failed；否则 retry/late failed；否则 window_action_outcome_uncertain）"]
    wWinDec -->|"extra_used 且无 retry_ok/late_ok"| wWinUnc["pause window_action_outcome_uncertain"]
    wWinDec -->|"window_ok：release_ok 且未 extra_used 且 resume_source=in_process_manual"| wLate["run_late_recovered"]
    wWinDec -->|"window_ok 其他"| wFast["confirm_fast_read（进入 FAST_READ）"]
    wWinDec -->|"release_attempted 且 release_no_data 且未 extra_used"| wRetryRem{"剩余 <5s?"}
    wRetryRem -->|"是"| wRetryNoTime["fsync release_failed → pause release_refresh_failed（no_time_for_retry）"]
    wRetryRem -->|"否"| wRetry["run_release_retry"]
    wWinDec -->|"release_attempted（其他）"| wWinUnc
    wWinDec -->|"resume_event 且 resume_source≠fresh_start"| wLate
    wWinDec -->|"否则"| wRef["run_release_refresh"]
    wApproach -->|"有但窗外（now < r.at）"| wOutWin["窗外决策：win.failed→pause；now≥ready_at 且未 ready_checked→run_ready_check；now<warm_at 且 ready_checked 且多领馆且 page_post≠post→_switch_plan（now→run_select_post switch_due；blocked→pause post_switch_interval_blocked）；now≥warm_at：warmup_attempted→wait await_release 否则 run_warmup_refresh；night→wait night；only_in_release_window→wait；regular_due→run_regular_refresh；否则 wait not_due"]
    %% 窗口执行函数
    wRegAct --> exeReg["run_regular_refresh：活跃窗口内→pause window_nav_budget_violation active_window；guard；_begin_nav（并发→wait inflight）；_get_calendar(post, 20s)；guard/observe 失败→pause；calendar/empty→轮换 rotation_index、screening.reset、排下次刷新→ok；choose_post→ok；challenge→manual；access→classify_current（challenge→manual；blocked/network/site_error→pause；ready+sign_in/signed_out→ExecResult login；否则 pause access）；blocked→pause；wrong_group/post_missing/route_unverified/route_mismatch/payment_gate→pause；confirmation→pause unexpected_confirmation；其他→pause network_error/site_error/unrecognized_calendar"]
    wRegAct --> exeReady["run_ready_check：阶段 ready（r.at-ready_lead≤now<r.at）或 active；win.failed→pause；ready_checked 且非 active→ok；fsync ready_checked；guard；inspect_calendar；observe；challenge→manual；access/None→classify（challenge manual；blocked/network→pause；ready+sign_in/signed_out：active→ok ready_not_ready(login_in_window)，否则 ExecResult login）；窗口内纯只读：capture 多领馆 post 不符→pause post_mismatch，否则 ok ready；choose_post 校验后 ok ready_not_ready；confirmation→ok ready；其他 ok ready_not_ready；窗外：capture/choose_post 多领馆 post 不符→needs_switch；confirmation→ok ready；否则 _open_calendar_once（窗口/并发→None wait inflight；challenge manual；access classify；post mismatch）；needs_switch→_switch_with_interval（单领馆 no_switch；_switch_plan blocked→pause；deferred→ok switch_deferred_for_interval；并发→wait inflight；否则 _select_post_now）→ok ready switched"]
    wOutWin --> exeReady
    wOutWin --> exeWarm["run_warmup_refresh：pending_intent→wait；仅 warm_at≤now<r.at（now≥r.at→pause window_active_or_past；未到→wait not_warmup_time）；warmup_attempted→wait；failed→pause；guard；_begin_nav；fsync warmup_attempted<br/>多领馆且 page_post≠post→select_post 路径：_switch_plan blocked→fsync failed warmup→pause post_switch_interval_blocked；_select_post_now ok→fsync warmup_result ok、screening.reset→ok；其他→_warmup_handle_failed（manual 保留；否则 fsync failed→pause 原因或 warmup_refresh_failed）<br/>否则 _get_calendar(post, 20s)：guard 异常→fsync failed+pause；challenge→manual（不记 failed）；capture state_write_failed/route_mismatch→fsync failed+pause；多领馆 post 不符→fsync failed→pause post_mismatch；否则 fsync warmup_result ok、screening.reset→ok<br/>其余→fsync failed→pause 映射：wrong_group/post_missing/route_unverified/route_mismatch/payment_gate/choose_post→post_mismatch/confirmation→unexpected_confirmation/blocked/access/加载失败"]
    wOutWin --> exeRef["run_release_refresh：_resolve_window_args；pending_intent→wait；_window_nav_guard：非窗口→pause outside_window；非目标 active→pause not_target；failed→pause；release_attempted/extra_used/window_ok→pause refresh_already_used；guard；_begin_nav 并发→pause inflight；fsync release_attempted；_get_calendar(post, 20s)<br/>guard→fsync failed+pause；challenge→manual（不记 failed）；capture：state_write_failed→pause、route_mismatch→fsync failed+pause、多领馆 post 不符→fsync failed+pause post_mismatch<br/>has_usable_slots→fsync release_ok；now<r.end→_enter_fast_read（inspect 预检须 calendar/empty 且 post 匹配，否则 pause window_action_outcome_uncertain/post_mismatch；fast_read=True→ExecResult fast_read）；否则 reanchor→ok ok_expired<br/>无数据→fsync release_no_data；剩余<5s→fsync failed release_refresh→pause release_refresh_failed(no_data_no_time)；否则 ExecResult retry_pending<br/>blocked/access→fsync failed→pause release_refresh_failed；choose_post→fsync failed→pause post_mismatch；structural→fsync failed→pause kind；confirmation→fsync failed→pause unexpected_confirmation；其他加载失败→fsync release_no_data 后同上"]
    wWinDec --> exeRef
    wRef --> exeRef
    wWinDec --> exeRetry["run_release_retry：pending_intent→wait；failed→pause；guard：extra_used 或 window_ok 或非(release_attempted and release_no_data)→pause retry_not_allowed；guard_check；剩余<5s→fsync failed release_refresh→pause no_time_for_retry；_begin_nav 并发→pause inflight；fsync release_retry_used；deadline=min(20, max(1, remaining-1))；_get_calendar(post, deadline)<br/>guard→fsync failed+pause；challenge→manual；capture state_write_failed→pause、route_mismatch/多领馆 post 不符→fsync failed+pause；has_usable_slots 且 now<r.end→fsync release_retry_ok→screening.reset→_enter_fast_read；否则 fsync failed release_retry→pause release_retry_failed；choose_post/structural/confirmation→pause 对应原因；其他→fsync failed→pause release_retry_failed"]
    wRetry --> exeRetry
    wWinDec --> exeLate["run_late_recovered：同 release_retry 结构，字段 late_recovered_used/ok/failed<br/>guard：extra_used→pause；window_ok 且非（in_process_manual 且 resume_source=in_process_manual 且 release_ok）→pause window_already_ok；deadline=min(20,max(1,remaining-1))"]
    wLate --> exeLate
    wFast --> exeFast["confirm_fast_read：guard 后 _enter_fast_read"]
    wOutWin --> exeSel["_select_post_now：record_switch（失败→pause release_state_io_error）；begin_action(select_post, reloading=True)；already_selected→ok；clicked→wait_after_action(20s)→classify：challenge→manual；wrong_group/post_missing/route_unverified/route_mismatch/payment_gate/blocked/access→pause；choose_post→pause post_mismatch；confirmation→pause unexpected_confirmation；capture→switched；其他/超时→pause post_switch_failed 或 network"]
    exeReg --> exeHandle
    exeReady --> exeHandle
    exeWarm --> exeHandle
    exeRef --> exeHandle
    exeRetry --> exeHandle
    exeLate --> exeHandle
    exeSel --> exeHandle
    exeHandle["_handle_exec_result：fast_read→（rel 丢失→pause window_nav_budget_violation active_window_lost）否则 FAST_READ；pause→_PauseReq；manual→MANUAL；login→_handle_login_required；deferred→记录；retry_pending→status T 刷新无可用数据，准备条件补刷；wait/ok→更新 status（warmup/release_refresh ok 写 last_release_at/release_at）；其他→更新 status → sleep(0.1) 回 WATCH"]
    exeHandle --> wLoop
    exeHandle -->|"login"| hLogin["_handle_login_required：login.disconnect_retry(sample)（None→LOGIN；manual→MANUAL；pause→_PauseReq；fatal→_login_fatal；authenticated→None）否则保存 sample→LOGIN"]
  end

  %% ===================== ⑧ FAST_READ 与提交 =====================
  subgraph FAST["⑧ FAST_READ 放号找号 + 提交核对"]
    exeHandle -->|"进入 FAST_READ"| frInit["scheduler.fast_read=True；screening.reset()；status FAST_READ 放号窗口找时间 target_post/release_at"]
    frInit --> frLoop["FAST_READ 循环：_check_stop / guards_tick / refresh / consume_enter_ack"]
    frLoop --> frEnd{"now_lb ≥ r.end?"}
    frEnd -->|"是"| frFinish["reanchor_after_window + record_missed（missed→_apply_missed；pause release_state_io_error）；screening.reset；fast_read=False；_clear_runner_resume；status WATCH 守候中 → WATCH"]
    frEnd -->|"否"| frIns["inspect_calendar(inspect, rule) → scheduler._observe(sample, fast_read)（state_write_failed/route_mismatch→pause）→ _note_post → _update_route_status → _mirror_window_status"]
    frIns --> frKind{"sample.kind"}
    frKind -->|"calendar / empty"| frOk["login.reset_retry；fast_read=True；status detail 放号窗口 post 倒计时 → 进入筛选"]
    frKind -->|"None / unrecognized_calendar / loading"| frProg["进度键不变 >60s → 证据 page-unrecognized.txt/.png → _PauseReq page_unrecognized ENTER_RECHECK；否则 sleep 继续"]
    frKind -->|"challenge / site_challenge"| frChal["login.inspect → manual_kind_from_login_sample → manual.enter → MANUAL"]
    frKind -->|"blocked / site_blocked / site_rate_limited / site_network_error / site_unavailable / network_error / site_error / payment_gate / wrong_group / post_missing / route_unverified / route_mismatch"| frPauseK["pause str(kind)"]
    frKind -->|"confirmation / unverified_confirmation"| frConfP["pause unexpected_confirmation（放号窗口出现确认页，请人工核对）ENTER_RECHECK"]
    frKind -->|"access"| frAcc["login.inspect：cf_challenge/atlas_captcha/email_otp/challenge→manual；login_form→LOGIN；blocked→pause blocked；否则 pause access"]
    frKind -->|"choose_post"| frChoose{"多领馆且 sel_post ≠ post?"}
    frChoose -->|"是"| frChooseP["pause post_mismatch"]
    frChoose -->|"否"| frOk
    frOk --> frFilter["filter.screening_step(sample, rule, screening, now_lb)"]
    frFilter --> frFRes{"筛选返回"}
    frFRes -->|"WAIT / CONTINUE"| frLoop
    frFRes -->|"Action(next_month / open_days / choose_day / choose_time)"| frAct["page.begin_action(action, rule, pick, 5s)；wait_after_action(5s)<br/>Breaker→pause；PageNetworkError challenge→manual 否则 pause；PageActionError/异常→WARNING 继续；nav challenge→manual；BLOCKED→pause；confirmation/unverified→pause unexpected_confirmation ENTER_RECHECK；否则用 nsample 继续"]
    frAct --> frLoop
    frFRes -->|"ReadyHit(hit)"| frHit["booker.handle_hit(hit, now_lb)<br/>Breaker→pause_from_breaker；其他异常→pause hit_failed"]
    frHit --> hitPre{"route_state.verified?"}
    hitPre -->|"否"| hitRouteP["alerts route_unverified + pause route_unverified（需先完成 P-4 路线校准）"]
    hitPre -->|"是"| hitFlow["alert hit + highlight；reschedule_mode = reschedule_enabled 且 adapter 且 state.reschedule 存在<br/>改签：expected_current=reschedule.current_appointment（缺失→pause reschedule_current_unclear）+ adapter.open_entry（错误→pause reschedule_adapter_error/breaker）<br/>_select_flow（选日期→_wait_selected≤2s；选时段→_wait_selected≤2s；最终 inspect selection_ready；date_only 需两次一致；失败→watch hit_abandoned）<br/>改签模式再 verify_current（失败→pause reschedule_current_changed；需重选→重新 open_entry+重选+两次连续确认）"]
    hitFlow --> hitIntent["写 pending_intent(id uuid, action 为 book 或 reschedule, post, members, date, time_slot, created_at, criteria_fingerprint, run_id；改签带 previous_reference)<br/>state.set_pending_intent fsync（失败→pause state_write_failed pending_intent_write_failed）<br/>status SUBMITTING 命中已提交正在核对；event intent_created"]
    hitIntent --> hitSub["提交恰一次：改签 adapter.submit_intent；否则 page.begin_action(submit, rule, date/time_slot, timeout=min(5,remaining))"]
    hitSub --> hitSubRes{"result.kind"}
    hitSubRes -->|"PRE_CLICK_SAFE_KINDS：changed/empty/choose_post/wrong_group/post_missing/loading/route_unverified/route_mismatch/access/payment_gate/site_challenge/site_blocked/site_rate_limited/site_network_error/site_unavailable"| hitClr["clear_pending_intent（失败→pause state_write_failed）；status intent_pending False；event intent_cleared_preclick；_dispatch_pre_click → WATCH_KINDS{changed,empty,choose_post,loading}→watch preclick_*；STRUCTURAL/payment_gate/site_blocked 系列→pause；site_challenge→manual；access→classify_current（challenge→manual；blocked/network/site_error→pause；ready+{sign_in,signed_out,login_landing}→BookResult login 不重放提交；其他→pause page_changed_before_submit）；其他→pause"]
    hitSubRes -->|"clicked 或其他"| hitVerify["_verify_flow 只读核对（30 分钟改签不适用；deadline=submit_mono+60s）"]
    hitVerify --> vfLoop["status VERIFYING；循环：guard_check、tick_cb(_verify_tick)、inspect_calendar、observe"]
    vfLoop -->|"超时"| vfTimeout["alerts submission_unclear + pause submission_unclear ENTER_RECHECK（提交结果不明，请人工核对官网；程序不会重复提交）"]
    vfLoop --> vfKind{"页面/结果类型"}
    vfKind -->|"confirmation"| vfCmp["compare_confirmation(sample, intent, rule, allow_generic_route)：<br/>非 confirmation→unverified not_confirmation；post 缺/不符→unverified/mismatch post；date→mismatch date；time_slot→mismatch time_slot；members 空/不符→unverified/mismatch members；reference 空/正则不符→unverified/mismatch reference；route 未核实→unverified route_unverified；route∈{interview,waiver} 需等于记录 route；route 缺失时可校准 generic_confirmation_route→confirmed generic_route_calibrated；其余 unverified"]
    vfCmp --> vfCmpRes{"决策"}
    vfCmpRes -->|"mismatch"| vfMis["pause confirmation_mismatch detail 字段"]
    vfCmpRes -->|"unverified"| vfUnv["pause unverified_confirmation detail"]
    vfCmpRes -->|"confirmed"| vfFinal["_finalize_success：截图 confirmation.png；二次 inspect confirmation 复核（跳变→继续核对；mismatch/unverified→pause）；写 confirmation.txt/.json；state.mark_done(official, reschedule_new)（失败→恢复 state+pause state_write_failed mark_done_failed）；evidence.copy_state；highlight success；event confirmation_verified；alert success critical（预约成功 post date time_slot 确认号 reference 证据目录）；status DONE → BookResult success → DONE（清理退出 0）"]
    vfKind -->|"calendar/empty/choose_post 且未尝试"| vfOpen["_open_confirmation：begin_action(open_confirmation, 5s)；clicked→wait_after_action(20s)；PageActionError/异常保守视为已点击禁重复；already_confirmation/payment_gate/access/not_found 直接结果；nav challenge→manual、blocked 等→pause、confirmation→cmp、其余继续"]
    vfOpen --> vfLoop
    vfKind -->|"access"| vfAcc["_gate_kind：challenge→manual；blocked/network/site_error→pause；ready+sign_in/signed_out/login_landing→pause login_required（核对阶段检测到登录页，不自动登录）；未点击且未尝试过→一次 _open_confirmation"]
    vfKind -->|"challenge / site_challenge"| vfMan["manual → MANUAL（site_challenge_verify）"]
    vfKind -->|"blocked 系列 / None"| vfErr["pause verify_page_error"]
    vfKind -->|"loading / unknown"| vfLoop
    vfKind -->|"action=reschedule 分支 evaluate_reschedule_outcome"| vfRe["_handle_reschedule_outcome：success→finalize（无确认页时 _finalize_reschedule_from_status）；reschedule_old_still_present / reschedule_old_state_unknown / confirmation_mismatch / unverified_confirmation → pause；submission_unclear 非 time_up→continue；reschedule_old_gone_new_unconfirmed→critical 告警（改签最高告警：旧预约已消失但新预约未确认，请立即人工核对官网）→pause"]
  end

  %% ===================== ⑨ MANUAL / PAUSED / 守护 / 清理 =====================
  subgraph CTRL["⑨ MANUAL 人工门 / PAUSED / 全局守护 / 清理与退出"]
    fsMan --> manLoop
    lgMan --> manLoop
    frHit --> manLoop
    exPause --> manLoop
    manLoop["_step_manual：循环 _check_stop / guards_tick / refresh / consume_enter_ack<br/>manual.refresh_message(release)；manual.poll(login_machine, inspect_calendar, rule)（Breaker→pause_from_breaker；异常 WARNING 继续）"]
    manLoop --> manPk{"poll.kind"}
    manPk -->|"manual"| manStay["保持 manual：refresh_message；alerts manual:reason 重复(defer)、status MANUAL_WAIT、页面置前、写 manual-wait.txt → sleep 继续"]
    manPk -->|"access"| manAcc["保持 manual（reason access）；sleep 继续"]
    manPk -->|"waiting"| manStay
    manPk -->|"paused"| manPaused["manual.leave() → _PauseReq"]
    manPk -->|"recovered_login / recovered_calendar"| manRec["manual.leave()；scheduler.set_resume(in_process_manual, pause_started=manual.since_iso, resume_at=now)；event resume<br/>stage∈{first_screen,login} 或 recovered_login → LOGIN（保留 login_sample）<br/>否则 _call_recover_window → _apply_recovery_decision → 有下一跳返回；否则 _mark_watching → WATCH"]
    manStay --> manLoop
    manAcc --> manLoop
    manRec --> recApply
    ePauseSpec["_enter_pause：记录 req/policy/message；paused_since；scheduler.mark_pause_enter(mono)；status PAUSED step paused detail last_error；event pause；WARNING；alerts pause:reason(repeat, defer)"] --> pStep
    exPause --> ePauseSpec
    manPaused --> ePauseSpec
    lgToPause --> ePauseSpec
    wPause --> ePauseSpec
    pStep["_step_paused：guards_tick 若出现新的不同 req 则替换并 _enter_pause"]
    pStep --> pPol{"policy"}
    pPol -->|"EXIT_ONLY"| pExit["single：等待 Enter（do_enter）→ _StopReq(_stop_code(paused_exit), paused_exit, STOPPED, msg)；worker：等待 stdin exit → 同"]
    pPol -->|"ENTER_RECHECK"| pRecheck["等待 recheck（worker stdin recheck）或 single Enter（do_enter）→ do_recheck"]
    pRecheck --> pDo["do_recheck：set_resume(in_process_paused, pause_started, resume_at)；event resume；alerts.resolve_event；booker.recover → success→DONE；need_login→LOGIN；manual→MANUAL；pause→替换 req 继续；window_handoff→_call_recover_window→_apply_recovery_decision；否则若 resume_event→_call_recover_window+apply；仍 resume_event→scheduler.resume_freeze(handled_window=False)；清 pause 状态；_mark_watching；status WATCH → WATCH"]
    guards["_guards_tick（各阶段每轮调用）"] --> g1["1 睡眠检测：(wall_delta - mono_delta) > 5s → sleep_flag、guard.mark_sleeping、relay.stop、status relay_alive False、event sleep_detected、WARNING；一旦 sleep_flag → _sleep_pause_req（reason system_sleep，critical，EXIT_ONLY，提示重启并核对官网）"]
    guards --> g2["2 预算 budget.check：stop（session_hard_cap / session_budget）→ 首次 alerts budget_expired、event budget_state stop、_StopReq(1, budget_expired, BUDGET, STOPPED, 提示换新会话重启)；extended → status budget_state extended（到期前若临近放号可延到窗口结束或硬上限）"]
    guards --> g3["3 出口熔断：monitor.snapshot().breaker 或 relay 不 alive（relay_stopped/lease_expired）或 egress 不 fresh（stale）→ system_sleep 走睡眠；否则 relay.stop、status relay_alive False、_PauseReq(egress_raw, EGRESS_PAUSE_DETAIL, strong, EXIT_ONLY)"]
    guards --> g4["4 caffeinate 每 60s check_assertion：!ok → status caffeinate_ok False → _PauseReq(caffeinate_lost, 防休眠失效已暂停请重启, critical, EXIT_ONLY)；degraded 仅 WARNING"]
    guards --> g5["5 夜间：scheduler.is_night(now_lb, now_ub, night_rest) 变化 → status night_rest_active、event night_enter/night_exit"]
    clean --> c1["input.stop → alerts.stop → monitor.stop<br/>Chrome：window_on_exit==close 或 exit_code==1 → 关闭（chrome_running False），否则保留（True）<br/>_safe_stop_relay → power.stop（caffeinate）→ registry.release(key)+event registry_released → state.save → evidence.copy_state"]
    c1 --> c2["status.finalize(exit_code, exit_reason, failed_stage, state=exit_state, last_error)（失败时兜底 atomic_write_json 合并 base 字段并 fsync）→ 停 status 线程"]
    c2 --> c3["退出码：worker 恒 2；single SIGINT（Ctrl+C）130；single SIGTERM 0；预算 stop 1；其余 2；启动器聚合 1 > 2 > 0"]
  end

  %% ===================== ⑩ 状态台与管理台 =====================
  subgraph VIEW["⑩ 只读状态台 / 本地管理台"]
    statEntry --> sb["status_board：读 runs/ts/status.json + active/active.json（active_reason 校验 pid/create_time）<br/>脱敏：VIEW_FIELDS 白名单 + 隐藏非白名单值替换 [REDACTED]<br/>派生：SCHEDULED_WAIT→未开始；DONE/STOPPED 终端态；exit_code 0→已成功/安全退出；1+启动阶段{SELF_CHECK,REGISTRY,FIRST_SCREEN,LOGIN}→启动失败；1 其他→异常退出；2/130→安全退出；非 terminal 且 worker 不在或心跳>5s→失联/异常退出；PAUSED→已暂停；不可读→状态不可读"]
    sb --> sbOut{"--port / --watch"}
    sbOut -->|"--port N"| sbHttp["仅绑定 127.0.0.1 打印 127.0.0.1:N<br/>GET / HTML（1s 轮询 /api/status）；GET /api/status JSON；HEAD / 200；HEAD /api/status 405；其他 405；404"]
    sbOut -->|"--watch"| sbWatch["每 1s 清屏输出 format_text"]
    sbOut -->|"默认"| sbOnce["输出一次 format_text；出错 return 1"]
    acStart["python3 -m usvisa_v3.admin_console --port 8765 [--instances path]（0..65535 否则 return 1；host 仅 127.0.0.1）"] --> acRun["HTTP 线程 serve_forever(0.1s)；打印 美签守候 V4 管理台: 127.0.0.1:port；KeyboardInterrupt → shutdown/server_close return 0"]
    acRun --> acApi["GET/HEAD / HTML；GET /api/orders → {orders, server_time, load_error}；POST /api/action：reload 或 {order_id, action=update_profile, profile}<br/>缺 order_id→400；未知 action→400；订单不存在→404；其他路径→404；其他方法→405；响应 Cache-Control:no-store, X-Content-Type-Options:nosniff"]
    acApi --> acReal["RealAdminStore 读取真实 instances.json：每启用实例解析 config.json + secrets.env（不返回密码/安全答案明文，仅 has_password/answer_set）<br/>状态读 <workdir>/state/state.json phase（缺省 idle）；required_missing 校验账号/密码/安全答案/目标领馆/成员英文姓名/profile_mode/代理凭据<br/>update_profile 原子写回 config.json 与 secrets.env（0600），仅覆盖提供字段"]
    acReal --> acUi["前端每 1000ms 轮询 /api/orders；顶部汇总：订单记录/已抢到/守候等待中/需要人工/资料待补；列表列：状态、用户/订单、区域/领馆、成员、资料完整度、更新时间、操作；点击行开右侧详情（必填项带 * 号、待填写（必填）、“资料维护”表单：账号/密码/签证类型/领馆/日期/成员/profile_mode/安全答案 + 保存资料）"]
  end
```
