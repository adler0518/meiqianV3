# 文档版本归档说明

> 规则：每次形成新的正式版本，都新增一个带版本号的独立文件；**历史版本只读保留，不再覆盖**。根目录的 `requirements.md` 和 `technical-design.md` 永远是最新入口。

## 一、目录结构

```text
docs/
├── requirements.md                    # 需求：最新版入口（当前 = 需求 V4）
├── technical-design.md                # 技术方案：最新版入口（当前 = 方案 V7）
├── product-and-technical-guide.md     # 人类可读总览（V4/V7：一句话需求 + 流程图 + 步骤/人工自动分工，含条件补刷、启动调度、只读状态台、多实例并发）
├── manual-verification-log.md         # 人工验收记录模板（对应需求 V4 / 方案 V7）
├── versions/                          # 独立版本快照（历史可查）
│   ├── README.md                      # 本文件：版本索引与规则
│   ├── requirements-v1.md             # 需求 V1（原定稿，历史快照）
│   ├── requirements-v2.md             # 需求 V2（现实复核 RC1 对齐，历史快照）
│   ├── requirements-v3.md             # 需求 V3（配置驱动多实例并发，历史快照）
│   ├── requirements-v4.md             # 需求 V4（放号条件补刷 + 启动调度 + 只读状态台，当前最新）
│   ├── technical-design-v1.md         # 技术方案 V1
│   ├── technical-design-v2.md         # 技术方案 V2
│   ├── technical-design-v3.md         # 技术方案 V3
│   ├── technical-design-v4.md         # 技术方案 V4（Round 4 定稿，历史快照）
│   ├── technical-design-v5.md         # 技术方案 V5（现实复核 RC1 修订，历史快照）
│   ├── technical-design-v6.md         # 技术方案 V6（配置驱动多实例并发，历史快照）
│   └── technical-design-v7.md         # 技术方案 V7（V4 增强落地，当前最新）
└── reviews/                           # 对抗评审/复核过程记录，不是正文
    ├── requirements-round-1.md        # 评审 agent 对需求的意见报告
    ├── requirements-round-1-response.md # 我方逐条处理对照表
    ├── requirements-round-2.md
    ├── requirements-round-2-response.md
    ├── requirements-round-3.md
    ├── technical-design-round-1.md    # 评审 V1 的报告
    ├── technical-design-round-1-response.md # 按 Round 1 修订为 V2 的对照表
    ├── technical-design-round-2.md    # 评审 V2 的报告
    ├── technical-design-round-2-response.md # 按 Round 2 修订为 V3 的对照表
    ├── technical-design-round-3.md    # 评审 V3 的报告
    ├── technical-design-round-3-response.md # 按 Round 3 修订为 V4 的对照表
    ├── technical-design-round-4.md    # 评审 V4 的最终报告（同意定稿）
    ├── final-reality-check-round-1.md # 独立现实性复核报告（V4 定稿）
    ├── final-reality-check-round-1-response.md # 按现实复核 RC1 修订为需求 V2/方案 V5 的对照表
    └── final-reality-check-round-2.md # 现实复核 Round 2 复审报告（结论：可以进入实现，P0=0/P1=0/P2=2）
```

## 二、技术方案版本索引

| 版本 | 独立文件 | 状态 | 对应评审报告 | 对应处理对照表 |
| --- | --- | --- | --- | --- |
| V1 | `versions/technical-design-v1.md` | 初稿，1073 行 | `reviews/technical-design-round-1.md` | `reviews/technical-design-round-1-response.md`（修订后产出 V2） |
| V2 | `versions/technical-design-v2.md` | Round 1 修订版，1369 行 | `reviews/technical-design-round-2.md` | `reviews/technical-design-round-2-response.md`（修订后产出 V3） |
| V3 | `versions/technical-design-v3.md` | Round 2 修订版，1594 行 | `reviews/technical-design-round-3.md` | `reviews/technical-design-round-3-response.md`（修订后产出 V4） |
| V4 | `versions/technical-design-v4.md` | Round 4 定稿（历史快照，1634 行） | `reviews/technical-design-round-4.md`（结论：同意，技术方案定稿，可进入实现） | 处理对照表同 Round 3 response 文件（含末尾 TD3-07 同步说明） |
| V5 | `versions/technical-design-v5.md` | 历史快照；按终审现实复核 Round 1（RC1-01～RC1-09）修订，1641 行；已通过现实复核 Round 2（RC1 全部关闭，P0=0/P1=0/P2=2） | `reviews/final-reality-check-round-1.md`（P0=0、P1=2、P2=7）、`reviews/final-reality-check-round-2.md`（通过，P0=0/P1=0/P2=2） | `reviews/final-reality-check-round-1-response.md`（修订后产出 V5） |
| V6 | `versions/technical-design-v6.md` | 历史快照；按用户确认的“配置驱动多实例并发”产品决策增量，1914 行；在 V5 基础上新增总配置/启动器 fail-all 预检/独立 worker 进程/活动登记实时互斥/命令路由与退出码聚合，V5 全部安全约束保持不变；沿用 V5 现实复核通过结论（无新增对抗评审轮次） | 产品决策增量（对应需求 V3）；安全基线与 V5 相同，见 `reviews/final-reality-check-round-2.md` | —（无新增对照表；修订摘要见 V6 抬头） |
| V7 | `versions/technical-design-v7.md` | **当前最新版**（2184 行）；对应需求 V4，在 V6 基础上新增：① 放号窗口 T 刷新无可用数据时条件补刷 1 次（`release_retry`），与人工恢复 `late_recovered` 互斥共用唯一额外导航额度，每窗口日历/切换导航 ≤2 次；② 每实例启动调度 `start_mode=immediate|before_release` + `SCHEDULED_WAIT`（不启资源、不耗代理会话、本机墙钟仅负责唤醒，第 14 项预算校验）；③ 本机只读状态台（`status` 终端 `--watch` + 可选 `127.0.0.1` 只读页面）与 worker 独立 1 秒心跳/任意退出路径最终状态；V5/V6 全部安全约束与多实例语义保持不变（无新增对抗评审轮次） | 产品决策增量（用户确认的补刷/启动调度/状态台 3 项增强，对应需求 V4）；安全基线沿用 V6 | —（无新增对照表；修订摘要见 V7 抬头与 §0） |

> 说明：V1、V3、V4 来自文件历史快照；V2 按当时的完整写入与 11 次修订操作还原，行数与 Round 2 报告描述的约 1370 行一致；V5 在 V4 基础上按现实复核报告修订并新增独立快照；V6 在 V5 基础上按配置驱动多实例并发决策新增独立快照；V7 在 V6 基础上按需求 V4 三项增强新增独立快照。V1～V6 均只读保留、不再修改。

## 三、需求文档版本索引

| 版本 | 独立文件 | 状态 | 评审/复核记录 |
| --- | --- | --- | --- |
| V1 | `versions/requirements-v1.md` | 原定稿（历史快照，452 行） | `reviews/requirements-round-1.md` ~ `round-3.md` 及各 `*-response.md` |
| V2 | `versions/requirements-v2.md` | 历史快照（454 行）；按现实复核 RC1-01/02/04/05/06/07/08 对齐；已通过现实复核 Round 2（RC1 全部关闭） | `reviews/final-reality-check-round-1.md`、`reviews/final-reality-check-round-1-response.md`、`reviews/final-reality-check-round-2.md` |
| V3 | `versions/requirements-v3.md` | 历史快照（536 行）；新增配置驱动的多实例并发（§5.0 总配置、§5.6 跨实例互斥与运行中活动登记、§14.8 验收 #29～#34），V2 全部安全约束保持不变 | 产品决策增量（用户确认总览中的多实例流程）；安全基线沿用 V2 现实复核结论（无新增对抗评审轮次） |
| V4 | `versions/requirements-v4.md` | **当前最新版**（595 行）；在 V3 基础上新增：① 放号 T 刷新无可用数据窗口内条件补刷 1 次并与人工恢复 `late_recovered` 共享唯一额外额度（§8.4、§8.7、§14.9 #35/#36）；② 每实例启动时间调度 `start_mode=immediate|before_release` + `SCHEDULED_WAIT` 与预算校验（§5.1、§8.10、§14.9 #37/#38）；③ 本机只读轻量状态台（`status` 终端 `--watch` + 可选 `127.0.0.1` 只读页面、worker 1 秒心跳/最终状态，§5.5、§8.11、§10、§14.9 #39~#42）；V3 多实例与全部安全约束保持不变 | 产品决策增量（用户确认的补刷/启动调度/状态台 3 项增强）；安全基线沿用 V3 |

> 说明：需求在 V1 定稿前经历了草稿、第 2 版、第 3 版的对抗修订，过程保留在 `reviews/requirements-round-*` 中；定稿作为需求 V1 归档。V2 为终审现实复核后的对齐修订版；V3 为配置驱动多实例并发正式升版；V4 为条件补刷/启动调度/只读状态台正式升版。V1～V3 历史快照只读保留。

## 四、后续版本规则

- 改技术方案：复制当前 `technical-design.md` 的思路另存为 `versions/technical-design-v(N+1).md`，修改后同步根目录 `technical-design.md`，并在上表登记。
- 改需求：同理递增 `versions/requirements-v(N+1).md`。
- `reviews/` 只放评审报告和逐条处理对照表，不替代正文版本文件。
- 每个版本文件头部必须写明版本号、日期、状态和结论；定稿版本不得再原地修改。
