# 美签 V4 产品与技术总览（人类可读流程版）

> 对应正文：需求 **V4**（`docs/requirements.md`，独立快照 `docs/versions/requirements-v4.md`）｜技术方案 **V7**（`docs/technical-design.md`，独立快照 `docs/versions/technical-design-v7.md`）。
> 本文只用流程图、短步骤和短表讲清「准备什么、怎么跑、哪里人工、什么必须停」；字段、状态机、测试编号以两份正文为准。
> 版本规则：根目录两份正文永远是最新入口；`docs/versions/` 下的历史快照只读。

---

## 一、一句话需求

**跑在自己 Mac 上的本机小工具：按配置同时运行 1～N 个完全独立实例；每个实例只走自己的固定代理和可见 Chrome，按放号节奏守候，拿到可用名额才自动选择、落盘意图并提交；遇到验证码/Cloudflare/OTP 或任何不确定情况就停下来交给人，绝不直连、绝不自动过验证、绝不重复提交。**

---

## 二、全流程一张图

```mermaid
flowchart TD
    A["准备总配置 instances.json<br/>各启用实例的 config / secrets / probes<br/>人工"] --> B["启动器预检：总配置 + 每实例配置/凭据/探针 + 跨实例静态互斥<br/>自动"]
    B -->|"启用数为 0 / 任一启用实例非法 / 冲突"| X["fail-all：0 子进程、无 Chrome/Relay<br/>不建目录不登记，退出 1<br/>人工修正"]
    B -->|"全部通过"| C["按启用数拉起独立 worker 子进程<br/>自动"]

    subgraph ONE["每个启用实例独立执行同一套流程，互不共享"]
        direction TB
        D{"start_mode"}
        D -->|"immediate 默认"| E["启动自检 + 本实例资源<br/>Chrome 检查 → caffeinate → Relay → 两次出口采样<br/>Relay 校时 → 活动登记 → 可见 Chrome → 登录"]
        D -->|"before_release"| W["SCHEDULED_WAIT 计划等待<br/>只持锁 + 1 秒状态心跳 + 倒计时<br/>不启 Relay/Chrome/caffeinate，不耗代理会话"]
        W -->|"到 T-N 或启动时已晚"| E
        W -->|"exit / Ctrl+C / EOF"| S1["安全退出<br/>worker 2，单实例 Ctrl+C 130"]
        E --> F{"首屏 / 登录 / 人工验证"}
        F -->|"challenge / 验证码 / OTP"| M["MANUAL_WAIT：窗口置前 + 强提醒<br/>人工完成后只读确认页面"]
        M --> F
        F -->|"失败/阻断"| P["暂停 + 保现场 + 强提醒"]
        F -->|"就绪"| G["T-15 就位检查 → T-5 预热 1 次<br/>放号窗口 T 刷新 + 本地快速读页"]
        G -->|"T 无可用数据"| R{"窗口内剩余 ≥5 秒且守卫安全?"}
        R -->|"是"| R1["先 fsync used，再对固定领馆补刷 1 次<br/>不切换领馆、不 open_calendar"]
        R1 -->|"拿到可用数据"| G
        R1 -->|"仍无数据 / 失败 / 被拦截"| P
        R1 -->|"挑战 / OTP"| M2["MANUAL_WAIT：人工完成后<br/>按窗口恢复分支只读检查"]
        R -->|"否"| P
        G -->|"命中合适名额"| H["高亮 → 选日期 → 选时段<br/>写提交意图并 fsync → 提交"]
        H --> I["只读核对 ≤60 秒<br/>绝不重复点击"]
        I -->|"确认一致"| K["DONE：保存证据 + 强提醒 + 本实例停机<br/>0"]
        I -->|"结果不明 / 不一致"| P
        G -->|"挑战 / OTP"| M2
        G -->|"窗口过期且未成功"| MS["记 missed + 强提醒<br/>0 导航，回普通节奏"]
    end

    C --> D
    K -.-> SB["只读状态台（独立进程）<br/>终端 --watch / 可选 127.0.0.1 只读页面"]
    P -.-> SB
    M -.-> SB
    M2 -.-> SB
    MS -.-> SB
    E -.-> SB
    W -.-> SB
    S1 -.-> SB
```

---

## 三、启动前准备什么

| 准备项 | 一句话要求 | 谁负责 |
| --- | --- | --- |
| 总配置 `instances.json` | `version:1`；`enabled:true` 的条目数就是并发实例数；每个 ID 全表唯一（停用条目的 ID 也校验） | 用户准备 |
| 每实例业务配置 | 账号、领馆/城市、日期与时段筛选、同行人、放号覆盖、节奏 `pacing` 等 | 用户准备 |
| 每实例凭据 `secrets.env` | 账号密码等；目录 0700、文件 0600；不复制到别实例工作区 | 用户准备 |
| 探针门槛 P-1～P-4 | 绑定实例账号/成员指纹；P-2 改签、P-3 双领馆需 `post_switch_mechanism="full_reload"`、P-4 模板与路线校准；布尔开关不能绕过 | 用户执行真实低频探针，程序校验 |
| 固定代理 | 每实例固定 session/出口；只走本实例 Relay；禁止家庭宽带/直连/借用别实例 Relay/自动换 IP | 用户配置，程序强制 |
| 启动调度（可选） | `pacing.start_mode` 与 `pacing.start_before_release_minutes=N`；30 分钟代理建议 `lifetime_minutes=30`、`max_session_minutes=25`、`N=15` | 用户配置 |
| 状态查看（可选） | `python -m usvisa_v3 status --instances <instances.json> [--watch] [--port 8765]`；单实例 `--workdir <dir>` | 用户本机执行 |

---

## 四、总流程：四段看清

```mermaid
flowchart LR
    subgraph P1["P1 启动前预检 · 自动"]
        direction TB
        A1["读总配置：启用数 1..N<br/>全部 ID 唯一、权限 600"] --> A2["仅校验启用实例：<br/>配置第 1~14 项 / 凭据 / 探针门槛"]
        A2 --> A3{"跨实例静态互斥<br/>账号 / 成员交集 / session / 期望IP / workdir"}
        A3 -->|"通过"| A4["拉起 N 个 worker"]
        A3 -->|"任一失败"| A5["fail-all 退出 1<br/>无子进程、无 Chrome/Relay<br/>不建 workdir/不写登记"]
    end

    subgraph P2["P2 worker 启动 · 自动 + 人工门"]
        direction TB
        B1["done 检查：已完成则提示并退出 0<br/>不新建 run，状态台沿用上次 DONE"] --> B2["本实例 flock"]
        B2 --> B3["3a 保存 prev_run_id / prev_status<br/>创建 runs/时间戳/ + StatusPublisher 1 秒心跳"]
        B3 --> B4{"start_mode"}
        B4 -->|"immediate"| B6["自检：Chrome 检查 → 清残留自有 Chrome<br/>→ caffeinate → Relay → 出口采样×2 → Relay 校时"]
        B4 -->|"before_release"| B5["3b SCHEDULED_WAIT<br/>本机墙钟等到 T-N，不启资源"]
        B5 -->|"到点"| B6
        B6 --> B7["跨实例活动登记<br/>冲突：停 Relay、无 Chrome、退出 1"]
        B7 -->|"通过"| B8["首屏分类 → 自动登录<br/>CF / 验证码 / OTP 暂停交人工"]
        B8 --> B9["现状核对 + route 观察<br/>恢复判定 → manual_start 等待（若配）"]
    end

    subgraph P3["P3 守候与放号窗口 · 自动 + 人工门"]
        direction TB
        C1["T-15 就位检查<br/>必要时人工，提示剩余时间"] --> C2["T-5 预热刷新 1 次<br/>双领馆此时必须已在目标领馆"]
        C2 --> C3["T 放号刷新 1 次<br/>仅 now_lb ≥ T 才发起"]
        C3 --> C4{"T 结果分类"}
        C4 -->|"可用数据"| C5["T..T+30s 本地快速读页<br/>0 导航，只读当前页"]
        C4 -->|"无可用数据"| C6["窗口内剩余 ≥5 秒：<br/>fsync used → 补刷 1 次"]
        C4 -->|"被拦截 / post 不符 / 结构错"| C7["暂停并强提醒"]
        C4 -->|"挑战 / OTP"| C8["MANUAL_WAIT，人工完成"]
        C6 -->|"可用"| C5
        C6 -->|"失败"| C7
        C5 -->|"命中且 route 已核实"| C9["高亮 → 选日期/时段 ≤10 秒<br/>意图 fsync → 提交"]
        C5 -->|"窗口结束未命中"| C10["记 missed（强提醒）<br/>回到 5 分钟 ±0~30 秒普通节奏"]
        C9 --> C11["只读核对 ≤60 秒"]
    end

    subgraph P4["P4 收尾 · 自动"]
        direction TB
        D1["确认页一致 → DONE 0<br/>证据 + 强提醒 + 停机"] --> D3["finalize 最终 status"]
        D2["结果不明 / 字段不符 / 失败<br/>→ 暂停 1，只读核对，绝不重复提交"] --> D3
        D4["安全退出 / Ctrl+C → STOPPED 2 / 130"] --> D3
    end

    A4 --> B1
    B9 --> C1
    C11 --> D1
    C11 --> D2
    B5 -.->|"等待中 exit / Ctrl+C"| D4
```

| 阶段 | 自动做什么 | 人只做什么 |
| --- | --- | --- |
| P1 预检 | 校验总配置、启用实例配置/凭据/探针、跨实例静态互斥；任一失败全部不启动 | 按脱敏报错修配置/凭据/探针 |
| P2 启动 | 锁、状态心跳、计划等待或资源启动、出口与时钟自检、活动登记、登录、现状核对 | 只处理 CF/Turnstile、图形验证码、KBA/OTP 等人工门；`manual_start` 时按 `start` |
| P3 守候 | 放号调度、T 刷新、条件补刷 1 次、快速读页、命中后选择/提交/核对 | 只在挑战/OTP/需人工确认时处理页面 |
| P4 收尾 | 成功保存证据并停机；失败/不确定暂停并保留现场；任何退出写最终状态 | 核对暂停原因；不重复提交，不手工补刷过期窗口 |

---

## 五、放号窗口流程（V4 重点）

```mermaid
flowchart TD
    A["T-15 就位检查<br/>本地 inspect + 出口新鲜度"] --> B["T-5 预热：fsync warmup_attempted<br/>刷新 1 次；双领馆用 select_post 代替 page.get"]
    B --> C["T：fsync release_attempted<br/>仅 now_lb ≥ T 才刷新 1 次；新文档校验"]
    C --> D{"按全部日期/时段分类，忽略筛选"}

    D -->|"可读 calendar/empty + post 正确<br/>≥1 可选日期与时段"| OK["fsync release_ok=true<br/>进入本地快速读页"]
    D -->|"可读但整页零可选日期/时段<br/>或可重试加载失败"| ND["fsync release_no_data=true<br/>不记 failed"]
    D -->|"Access Denied / 401 / 403 / 429 / 限流 / 明确拦截"| FAIL["release_failed=true<br/>暂停 release_refresh_failed"]
    D -->|"post 不符"| PM["release_failed=true<br/>暂停 post_mismatch"]
    D -->|"结构不符"| ST["release_failed=true<br/>暂停对应结构原因"]
    D -->|"挑战 / 验证码 / OTP"| MW["转 MANUAL_WAIT<br/>不记 no_data / failed"]
    D -->|"已有提交意图 / 结果不明"| VER["只读核对，不导航不补刷"]

    ND --> E{"仍在 T 至 T+30s 窗口内<br/>无成功/失败标志、额外额度未用<br/>r.end - now_lb ≥ 5 秒、守卫安全、无待核对意图"}
    E -->|"否，剩余 <5 秒"| FAIL
    E -->|"否，其他条件不满足"| END1["不导航<br/>按对应规则等待/暂停/人工"]
    E -->|"是"| R["先 fsync release_retry_used=true<br/>对固定 target 领馆 page.get 恰好 1 次<br/>deadline 取 20 秒与 剩余窗口减 1 秒 的较小值且至少 1 秒<br/>不 open_calendar / 不 select_post / 不切领馆"]

    R --> F{"补刷结果"}
    F -->|"新文档可读 + post 正确<br/>≥1 可用日期与时段 + 仍在窗口"| ROK["fsync release_retry_ok=true<br/>进入快速读页"]
    F -->|"零数据 / 超时 / 失败 / 被拦截 / 出窗口 / 结构错"| RF["fsync release_retry_failed=true<br/>暂停 release_retry_failed"]
    F -->|"post 不符"| RPM["release_retry_failed=true<br/>暂停 post_mismatch"]
    F -->|"挑战 / OTP"| RMW["MANUAL_WAIT，used 保持 true<br/>人工完成后只读 inspect，0 导航"]

    RMW --> G{"人工完成后的只读结果"}
    G -->|"可读 + post 正确 + 可用数据"| ROK
    G -->|"可读但零数据"| RF
    G -->|"post 不符"| RPM
    G -->|"不可读"| UNC["暂停 window_action_outcome_uncertain"]

    OK --> FR["T..T+30s 快速读页：0 导航、不切换 post<br/>每 0.2~0.5 秒只读样本，直到 r.end"]
    ROK --> FR
    FR --> H{"命中条件：route 已核实<br/>且有符合筛选的名额?"}
    H -->|"否"| M1{"窗口结束且 window_ok=false?"}
    M1 -->|"是且未记"| MISS["记 missed：事件 + 状态 + 强提醒<br/>0 导航、不事后补刷"]
    M1 -->|"否"| NEXT["下一次普通刷新：T+30s + 5 分钟 ±0~30 秒"]
    H -->|"是"| SUB["高亮 + 提示条 → choose_day → choose_time ≤10 秒<br/>写 pending_intent 并 fsync → 提交"]
    SUB --> VER2["只读核对 ≤60 秒<br/>成功 DONE；不明/不一致暂停，绝不重复点击"]
```

### 5.1 硬规则速查

| 规则 | 口径 |
| --- | --- |
| 可用放号数据 | 新文档可读 `calendar/empty`、`post == target`，跨全部日期/时段至少 1 个可选日期+时段（忽略筛选） |
| 有可选时段但全被筛选排除 | 不算无数据，不补刷 |
| 不自动补刷的情况 | Access Denied/401/403/429/限流/被拦截、post 不符、结构不符、挑战/验证码/OTP、已有提交意图/结果不明 |
| 每窗口导航额度 | T 刷新 1 次 + 额外 1 次，合计 **≤2 次**；额外额度由 `release_retry` 与人工恢复 `late_recovered` 互斥共享；其他路径 0 次 |
| 导航前持久化 | 任何窗口导航前先 fsync 对应 `used`；写盘失败 → `release_state_io_error` 暂停且不导航 |
| 成功标志 | `release_ok` / `release_retry_ok` / `late_recovered_ok` 任一置位即 `window_ok`；永久保留，后续失败不得清除 |
| 失败标志 | 只置对应 `failed`；已失败重启仍暂停；`used=true` 但 ok/failed 未落盘 → `window_action_outcome_uncertain`，0 导航 |
| 状态文件 | `release_state.json` 缺失的 V6 布尔字段按 false；JSON/版本/类型错误 → `release_state_corrupt` 自检失败 |
| 绝无第三次导航 | 不论人工恢复、重启还是崩溃，每窗口最多 T 1 次 + 额外 1 次 |

---

## 六、人工验证跨放号：恢复怎么走

> 恢复前先记账：对暂停期间已结束且未成功的窗口逐一 fsync 记 missed（0 导航），再按当前是否在窗口内分支。

```mermaid
flowchart TD
    A["人工验证完成，页面恢复（resume_event）"] --> B{"恢复发生在窗口内?"}
    B -->|"否，仍在窗口前"| C["按正常 T-15/T-5 流程继续"]
    B -->|"是，T 至 T+30s 窗口内"| D{"持久化状态（按优先级判定）"}
    D -->|"已有失败标志"| P["保持暂停，0 导航<br/>release_refresh_failed / release_retry_failed / late_recovered_failed"]
    D -->|"extra_used=true 且对应 ok 未置位"| U["进程内人工恢复：只读 inspect<br/>可用 → 置对应 ok 进快速读页 0 导航<br/>零数据 → 对应 failed 暂停；post 不符 → post_mismatch<br/>重启/不可读 → window_action_outcome_uncertain"]
    D -->|"已有成功标志 window_ok=true"| E{"release_ok=true 且进程内人工恢复<br/>且额外额度未用?"}
    E -->|"是"| L["先 fsync late_recovered_used=true<br/>对固定 target 刷新恰好 1 次"]
    E -->|"否"| Z["0 额外导航<br/>只读当前页：可读且 post 正确 → 快速读页<br/>否则 window_action_outcome_uncertain"]
    D -->|"release_attempted 且 release_no_data=true<br/>额外额度未用"| R{"剩余 ≥5 秒?"}
    R -->|"是"| RR["走 release_retry 补刷 1 次"]
    R -->|"否"| RF["release_failed=true<br/>暂停 release_refresh_failed"]
    D -->|"release_attempted 但无标志<br/>（T 刷新结果未落盘）"| S{"进程内人工恢复?"}
    S -->|"是"| LR["按 late_recovered 刷新 1 次"]
    S -->|"否（重启）"| U2["暂停 window_action_outcome_uncertain<br/>0 导航"]
    D -->|"未 attempted、无标志"| LR
    D -->|"已过窗口"| MISS["对每个已结束且未成功的窗口记 missed<br/>0 导航、不补刷"]

    L --> OK["成功：可读 + post 正确 + ≥1 可用日期/时段<br/>且仍在窗口 → fsync late_recovered_ok=true<br/>进入快速读页 0 额外导航"]
    L --> FAIL["零数据/超时/失败/被拦截/出窗口/结构错<br/>→ late_recovered_failed 暂停"]
    L --> PM["post 不符 → late_recovered_failed + post_mismatch"]
    L --> MW["挑战/OTP → MANUAL_WAIT，used 保持 true<br/>人工完成后再只读检查；不可读/已重启 → window_action_outcome_uncertain"]
```

---

## 七、启动调度：放到放号前 N 分钟再启动

```mermaid
flowchart TD
    A["worker 启动：解析配置并完成第 1~14 项校验"] --> B{"state.phase 已是 done?"}
    B -->|"是"| B0["提示已完成并退出 0<br/>不新建 run 目录，状态台沿用上次 DONE"]
    B -->|"否"| C["取得本实例 run.lock"]
    C --> D["3a 保存 prev_run_id / prev_status<br/>创建本次 runs/时间戳/ 并启动 1 秒状态心跳"]
    D --> E{"start_mode"}
    E -->|"immediate 默认"| S["直接进入自检与资源启动"]
    E -->|"before_release"| F["本机墙钟求下一个放号 r<br/>planned_start_at = r.at - N 分钟"]
    F --> G{"now_local 早于 planned_start_at?"}
    G -->|"否，已到点或已晚"| H["记录 scheduled_wait_end<br/>进入自检与资源启动"]
    G -->|"是"| W["SCHEDULED_WAIT<br/>只持锁 + 状态心跳 + 倒计时<br/>不启 Relay/Chrome/caffeinate<br/>不采样出口、不写活动登记、不锁 profile、不耗代理会话"]
    W -->|"exit / EOF / SIGINT / SIGTERM"| X["写最终状态安全退出<br/>worker 2；单实例 Ctrl+C 130"]
    W -->|"其他命令"| W
    W -->|"now_local ≥ planned_start_at"| H
    H --> I["完整自检：Chrome → caffeinate → Relay → 出口采样×2<br/>→ 仅经本实例 Relay HTTPS Date 校时 → 活动登记 → 首屏 → 登录"]
    I --> J["此后 T-15 / T-5 / T 与窗口判断只用 Relay 校时的 now_lb<br/>本机墙钟不再参与放号调度"]
    J --> K{"到达 WATCH 时已过目标窗口?"}
    K -->|"仍在窗口内"| L["按普通首次启动：T 刷新 1 次 + 条件补刷 ≤1 次"]
    K -->|"窗口已结束"| M["记 missed + 强提醒，0 导航<br/>不事后补刷"]
```

### 7.1 配置校验（第 14 项）

| 项目 | 规则 |
| --- | --- |
| `start_mode` | 仅 `immediate`（缺省）或 `before_release` |
| `start_before_release_minutes = N` | `before_release` 必填；非布尔整数；`N >= warmup_minutes + 1`；`immediate` 时必须缺省/null |
| 预算公式 | `N×60 + release_window_seconds + 60 + 120 <= min(max_session_minutes×60, (lifetime_minutes-5)×60)` |
| 常量含义 | 60 秒 = 选中→提交→核对预算；120 秒 = 启动安全余量 |
| `lifetime_minutes` | 范围 6..180；旧字段名 `lifetime` 不再有效 |
| `max_session_minutes` | 缺省 `lifetime_minutes - 30`；范围 `1..lifetime_minutes-5`；推导值 <1 必须显式指定 |
| 30 分钟代理示例 | `lifetime_minutes=30`、`max_session_minutes=25`：N=15 通过（1110 ≤ 1500）｜N=21 通过（1470 ≤ 1500）｜N=22 拒绝（1530 > 1500）｜N=5 拒绝（小于 warmup+1） |
| 失败后果 | 任一启用实例校验失败 → fail-all：0 子进程、无 Chrome/Relay、不建 workdir/不写登记 |

---

## 八、只读状态台：随时看清每个实例

```mermaid
flowchart LR
    subgraph WP["worker 侧 · 自动"]
        direction TB
        W1["done 检查 + flock 后"] --> W2["3a 创建本次 runs/时间戳/<br/>初始 status：SCHEDULED_WAIT 或 SELF_CHECK"]
        W2 --> W3["StatusPublisher 独立守护线程<br/>1 秒心跳；主线程阻塞也照常更新<br/>字段变化立即写"]
        W3 --> W4["任何退出路径 finalize：<br/>exit_code / exit_reason / failed_stage / state"]
        W4 --> W5["原子写最终 status.json<br/>SIGKILL 未写则由状态台判失联"]
    end

    subgraph RD["状态台侧 · 只读"]
        direction TB
        R1["读取总配置：启用实例 ID / workdir<br/>禁用条目不显示"] --> R2["读最新 runs/时间戳/status.json<br/>缺失/损坏/无权限 → 降级显示"]
        R2 --> R3["只读 active.json<br/>只读 PID + process_create_time + 心跳年龄"]
        R3 --> R4["推导显示状态 / 倒计时 / 预算 / 重试标记<br/>Chrome / Relay / 出口新鲜度 / 退出码"]
        R4 --> R5["终端一次打印 或 --watch 约 1 秒刷新"]
        R4 --> R6["可选 HTTP：仅 127.0.0.1<br/>GET/HEAD / 与 GET /api/status<br/>其他方法 405"]
    end
```

### 8.1 状态怎么看

| 状态 | 判定/含义 | 用户动作 |
| --- | --- | --- |
| 计划等待启动 | `SCHEDULED_WAIT`：只持锁 + 心跳；Relay/Chrome 未启动、预算未开始 | 等倒计时；可 `exit` 安全停止 |
| 启动自检 / 首屏 / 登录 | worker 正在启动资源、自检、登录或恢复 | 等；需要验证时会转“需要人工” |
| 正常守候 | 已就绪，等 T-15 / T-5 / T 或普通刷新 | 等；看下次刷新倒计时 |
| 等待手动开始 | `manual_start=true` 的 `WAITING_START`：已登录并就绪，等 `start` | 终端发送 `<id> start` 或单实例回车 |
| 放号窗口找号 | 正在 T 刷新/补刷/快速读页/命中提交流程 | 等结果，不操作 |
| 需要人工 | `MANUAL_WAIT`：CF / 验证码 / OTP / 需确认 | 按窗口和原因处理，完成后程序只读确认 |
| 已暂停 | 熔断/失败/不确定，保留现场 | 看失败阶段和原因，必要时 `recheck` |
| 已成功 | `DONE`，证据已保存，本实例停机 | 无需操作；再次启动只提示已完成 |
| 启动失败 / 异常退出 | 启动阶段失败或非正常退出，带失败阶段/退出码 | 按错误修正后重启 |
| 安全退出 | `STOPPED`，退出码 2 或 130 | 下次正常重启 |
| 失联 | 心跳超过约 5 秒未更新，或 PID 已死/创建时间不符（PID 复用） | 查进程/日志；状态台只报告不控制 |

### 8.2 状态台边界

| 项目 | 允许 | 禁止/不做 |
| --- | --- | --- |
| 绑定地址 | 仅 `127.0.0.1`（`--port` 显式开启） | `0.0.0.0`、局域网、公网、远程/手机访问 |
| HTTP | `GET/HEAD /`、`GET /api/status`、`Cache-Control: no-store` | `POST/PUT/DELETE` 等（405）、任何控制按钮/接口、外链资源、访问外网 |
| 数据 | 启用 ID、状态、倒计时、预算、出口/心跳、Chrome/Relay 存活、失败阶段、退出码、`member_count`、重试标记 | 成员明文 `members`、密码/答案/OTP/代理凭据、config/secrets 业务值 |
| 行为 | 只读文件与 PID 信息、终端/本机页面展示 | 写任何业务/状态/日志文件、加锁、发通知、`ack/recheck/start/exit` 控制 |
| 退出码 | 正常 0 | 参数/端口/地址非法 1；单实例文件损坏只降级不影响其他实例 |

---

## 九、多实例并发怎么跑

```mermaid
flowchart TD
    A["用户：instances.json 启用 1..N 个条目"] --> B["启动器预检 fail-all<br/>ID 全表校验 + 仅启用实例业务校验<br/>+ 跨实例静态互斥"]
    B -->|"任一失败"| X["全部不启动，退出 1<br/>0 子进程、无 Chrome/Relay/workdir/登记"]
    B -->|"通过"| C["为每个启用实例拉起独立 worker 子进程"]
    C --> D["每个 worker 独立：<br/>配置 / 凭据 / 固定代理 Relay / 出口 / Chrome / profile<br/>caffeinate / 工作区 / 探针 / 告警 / 日志"]
    D --> E["worker 等待或启动资源<br/>两次出口采样 + Relay 校时后"]
    E --> F["打开 Chrome/SignIn 前写活动登记<br/>~/.usvisa_v3/active：active.lock + active.json<br/>登记 ID/账号指纹/成员指纹/session/实际出口/workdir"]
    F -->|"冲突或登记失败"| Y["仅本实例停 Relay、不开 Chrome<br/>告警并退出 1，不影响其他实例"]
    F -->|"通过"| G["继续本实例独立状态机"]
    G --> H["启动器独占 stdin 路由命令<br/>id ack / recheck / start / exit；ack all"]
    H --> I["Ctrl+C：启动器向所有存活 worker 转发 SIGINT<br/>30 秒 + 5 秒升级等待 → 启动器 130"]
    G --> J["一个实例成功 / 暂停 / 熔断 / 退出<br/>只影响该实例"]
    J --> K["全部退出后聚合退出码：<br/>任一 1 → 1；否则任一 2 → 2；否则 0；中断 130"]
```

| 规则 | 口径 |
| --- | --- |
| 并发数 | `instances.json` 中 `enabled:true` 的条目数；必须 1..N；全停用 → fail-all |
| 停用条目 | 跳过配置/凭据/探针校验、不启动、不出现在状态台；但 ID 仍参与全表唯一校验 |
| 静态互斥 | 启用实例之间：ID、账号、重叠申请成员、固定代理 session、期望出口 IP、工作目录、config/secrets 共用均冲突即 fail-all |
| 运行中互斥 | 出口采样两次并完成 Relay 校时后、打开 Chrome/SignIn 前登记；检查 ID/账号/成员交集/session/实际出口 IP/workdir；冲突只停自己 Relay |
| 活动登记 | `~/.usvisa_v3/active/` 目录 0700、文件 0600；`active.lock` flock；`active.json` 原子写 + fsync；失效记录按 PID 存活 + 创建时间清理 |
| 命令 | `<id> ack`、`<id> recheck`、`<id> start`、`<id> exit`、`ack all`；`SCHEDULED_WAIT` 中仅 `exit` 生效，其他忽略 |
| 启动器边界 | 只做预检、拉起、路由命令、转发信号、聚合退出码；不执行业务、不开 Chrome/Relay、不动实例状态 |
| 退出码 | worker：成功 0、失败 1、安全退出 2、单实例 Ctrl+C 130；启动器 Ctrl+C 130；正常聚合 1 > 2 > 0 |

---

## 十、人工 vs 自动分工

| 环节 | 自动完成 | 必须人工 |
| --- | --- | --- |
| 预检与启动 | 配置/凭据/探针校验、fail-all、锁、心跳、计划等待、资源启动、出口/时钟自检、活动登记 | 修配置/凭据/探针；处理启动阻断 |
| 登录 | 填账密、提交、条款状态机与真实点击、页面分类 | CF/Turnstile、图形验证码、KBA、邮箱 OTP |
| 守候 | T-15 就位检查、T-5 预热、T 刷新、条件补刷 1 次、快速读页、普通刷新、夜间静默 | 页面出现挑战/异常时处理并确认恢复 |
| 命中提交 | 高亮、选日期/时段、写意图 fsync、提交、只读核对 ≤60 秒 | 结果不明/字段不符时人工核对，不允许重复提交 |
| 成功 | 保存证据、强提醒、标记 DONE 并停机 | 无 |
| 异常 | 暂停、保现场、强提醒、判定 missed、记录状态 | 按暂停原因人工处理；不手工补刷过期窗口 |
| 状态查看 | 终端 `--watch` / 本机只读页面 | 远程/手机控制不做；主动通知由 macOS 提醒负责 |
| 真实官网与代理探针 | 程序与测试不自动访问真实站点 | 用户按人工验收模板低频执行；助手只观察结果并调整程序 |

---

## 十一、节奏与硬约束

| 项目 | 口径 |
| --- | --- |
| 放号节奏 | T-15 就位检查 → T-5 预热 1 次 → T 刷新 1 次 → T..T+30s 本地快速读页（需求 0.2～1 秒；技术实现 0.2～0.5 秒） |
| 窗口外 | 每 5 分钟 ±0～30 秒普通刷新 |
| 夜间静默 | 23:00–07:00 不响铃，只记录并延迟汇总；Chrome/Relay 与 60 秒出口采样照常 |
| 页面时限 | 首屏 ≤30 秒；常规页面 ≤20 秒；选中→提交 ≤10 秒；提交后只读核对 ≤60 秒 |
| 代理 | 每实例固定 Relay；禁止家庭宽带/本机直连、`set_upstream`、自动切 IP、借用他实例 Relay |
| 时钟 | 只接受经本实例同一代理的 HTTPS `Date` 头；不 `sntp`、不 UDP、不改系统时钟；偏移 >2 秒只告警记录；两次无 `Date` 自检失败；`now_lb` 绝不提前触发，最坏晚 ≤3 秒 |
| 验证 | Cloudflare/Turnstile/图形验证码/邮箱 OTP 一律人工；不自动点击、不自动解题、不自动收 OTP |
| 提交安全 | 提交前 fsync 完整意图（含 `instance_id`/`pending_intent`）；结果不明立即停止点击，只读核对 ≤60 秒；绝不重复提交 |
| 探针门槛 | P-1/P-2/P-3/P-4 绑定实例账号/成员指纹；P-3 双领馆必须 `post_switch_mechanism="full_reload"`；布尔开关不能绕过 |
| 文件权限 | 配置/凭据/登记文件 0600，目录 0700；每实例 probes/logs/状态/证据独立 |
| 隐私 | 密码、答案、OTP、代理密码、拼接密码不进入日志/通知/状态/证据/截图文本 |
| 不做 | 远程/手机/局域网管理或控制、自动过验证、自动换 IP、自动重试重复提交、事后补刷过期窗口 |

---

## 十二、命令与产物

| 场景 | 命令 / 路径 | 说明 |
| --- | --- | --- |
| 多实例启动 | `python -m usvisa_v3 --instances <instances.json>` | 启动器预检 fail-all 后拉起启用实例 |
| 单实例启动 | `python -m usvisa_v3 --config <config.json> --secrets <secrets.env>` | ID 记为 `default` |
| 状态总览 | `python -m usvisa_v3 status --instances <instances.json> [--watch] [--port 8765]` | 只读；`--port` 仅绑定 `127.0.0.1` |
| 单实例状态 | `python -m usvisa_v3 status --workdir <dir> [--watch] [--port 8765]` | ID 显示 `default` |
| 启动器命令 | `<id> ack` / `<id> recheck` / `<id> start` / `<id> exit`；`ack all` | 只路由到目标实例；`SCHEDULED_WAIT` 仅 `exit` 生效 |
| 每实例状态 | `<workdir>/runs/<时间戳>/status.json` | 1 秒心跳；任何退出路径写最终状态 |
| 窗口持久化 | `<workdir>/state/release_state.json` | `release_no_data`、`release_retry_*`、`late_recovered_*`；0600 原子 + fsync |
| 运行登记 | `~/.usvisa_v3/active/active.json` | 只在出口采样与校时之后、打开 Chrome 前登记；冲突只停自己 Relay |
| 证据与日志 | `<workdir>/runs/<时间戳>/` | 成功截图/文本/日志；按实例隔离并脱敏 |

---

## 十三、交付检查与正文入口

```mermaid
flowchart LR
    A["需求 V4 · 验收 42 条<br/>第 1~34 条 V1～V3 基线 + 第 35~42 条 V4 增强"] --> B["技术 V7 · §19.2 测试映射 42 条<br/>§19.3 静态红线检查"]
    B --> C["离线/本机无网自动测试<br/>Fake + 真实 JS 测试台 + 子进程场景"]
    C --> D["用户人工低频验收<br/>真实代理与官网探针、放号/补刷、启动调度、状态台"]
    D --> E{"逐条留证通过?"}
    E -->|"否"| F["按失败项修程序<br/>不绕过硬约束"]
    F --> C
    E -->|"是"| G["可进入下一阶段"]
```

| 文档 | 位置 | 用途 |
| --- | --- | --- |
| 需求正文 V4 | `docs/requirements.md`（快照 `docs/versions/requirements-v4.md`） | 产品口径、安全边界、§14 验收 42 条 |
| 技术方案 V7 | `docs/technical-design.md`（快照 `docs/versions/technical-design-v7.md`） | 状态机、字段、流程、§19 测试与静态红线 |
| 人工验收记录 | `docs/manual-verification-log.md` | 用户执行真实低频验证并留证；助手只观察结果并调整程序 |
| 版本索引 | `docs/versions/README.md` | 历史版本只读清单与当前最新版说明 |
| 历史快照 | `docs/versions/requirements-v1..v3.md`、`technical-design-v1..v6.md` | 只读留档，不再修改 |
