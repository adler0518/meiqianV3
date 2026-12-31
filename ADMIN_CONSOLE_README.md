# 美签守候 V4 管理台启动说明

管理台用于展示真实 `instances.json` 中启用的实例，并维护/补全其中的用户资料：一个用户/订单 = 一条记录；列表页一行一个用户/订单，只展示必要核心信息；点击一行后在右侧详情中查看完整信息、必填项缺失提示，并可在“资料维护”里修改和补充资料。

管理台不再包含两条 Mock 订单（原 `ORD-20261230-1001` 陈先生、`ORD-20261230-1002` 林女士已删除），也不再模拟开抢流程。

## 启动管理台

在项目根目录执行：

```bash
cd /Users/liuli/github/meiqianv3
python3 -m usvisa_v3.admin_console --port 8765
```

默认读取仓库根目录的 `instances.json`；也可以用 `--instances <path>` 指定其他总配置文件：

```bash
python3 -m usvisa_v3.admin_console --port 8765 --instances /path/to/instances.json
```

启动成功后会看到：

```text
美签守候 V4 管理台: 127.0.0.1:8765
```

浏览器打开：

```text
http://127.0.0.1:8765/
```

停止服务：`Ctrl + C`。如果 `8765` 端口被占用，可以换一个端口，例如 `--port 8766`。

## 当前真实数据

仓库根 `instances.json` 目前启用 1 个真实实例：

| 实例 ID | 账号用户名 | 目标领馆 | 签证类型 | 状态 |
| --- | --- | --- | --- | --- |
| `gj_shanghai` | `GJ197105258914` | 上海 | B1/B2 | 未开始（资料待补） |

对应文件（均保持 `0600` 权限）：

- `instances.json`
- `instances/gj_shanghai/config.json`
- `instances/gj_shanghai/secrets.env`

当前尚未提供、需要用户后续在详情中补填的必填项：**成员英文姓名（surname_en / given_name_en）**。在补齐之前，主程序预检会拒绝启动该实例，这是有意的 fail-closed 行为。

已录入但接口与页面**不会展示明文**的字段：

- 登录密码（`secrets.env` 的 `USVISA_PASSWORD`）：页面只显示“已设置”或“未设置”，修改时输入新值即可，留空表示不修改。
- 安全问答答案：页面只显示问题与“已设置/未设置”，答案留空表示不修改。

## 页面展示内容

列表页每行展示一个用户/订单：

- 状态徽章：`未开始`、`计划等待`、`启动自检`、`登录中`、`正常守候`、`已抢到`、`已暂停`、`已停止`、`需要人工` 等（读取 `<workdir>/state/state.json` 的 `phase`，无状态文件时为“未开始”）
- 用户/订单编号与签证类型
- 区域/领区与目标领馆
- 成员数与成员英文姓名是否已补齐
- 资料完整度：必填项缺失数量与缺失项名称
- 更新时间

顶部汇总展示：订单记录数、已抢到数量、守候/等待中数量、需要人工数量、资料待补数量。

点击列表中的任意一行后，右侧详情抽屉展示：

- 完整资料摘要：订单编号、用户/申请人、账号用户名*、登录密码*、签证类型、区域/领区、目标领馆*、日期范围、时段偏好、成员数、profile_mode*、当前状态、放号规则*、代理凭据*、安全问题*（`*` 为必填标志）
- 必填项缺失横幅：列出仍待补充的必填项
- “资料维护”表单：账号用户名*、登录密码*、签证类型、目标领馆*、profile_mode*、日期范围开始/结束、成员英文姓名*（可添加/删除成员）、安全问题答案*（已设置留空不修改）
- “保存资料”按钮：把有变化的字段写回该实例的 `config.json` / `secrets.env`（0600，原子写入）

抢号执行仍由主程序负责（`python3 -m usvisa_v3 --instances instances.json`），本管理台不启动 Chrome/代理，也不会伪造“抢到成功”的结果。

## HTTP 接口

管理台仅监听 `127.0.0.1`。

获取页面：

```bash
curl http://127.0.0.1:8765/
```

获取订单列表：

```bash
curl http://127.0.0.1:8765/api/orders
```

返回字段说明（敏感字段不会返回）：

- `order_id`、`user_name`、`username`、`visa_type`、`region`、`target_post`
- `date_range_start`、`date_range_end`、`preferred_slot_text`、`member_count`、`members`、`member_ready`
- `has_password`（布尔）、`proxy_configured`（布尔）、`security_questions`（仅问题与 `answer_set`）
- `profile_mode`、`required_missing`（待补必填项列表）
- `status`、`status_label`、`current_step`、`detail`、`release_rule`、`created_at`、`updated_at`

更新资料：

```bash
curl -X POST http://127.0.0.1:8765/api/action \
  -H "Content-Type: application/json" \
  -d '{
    "order_id": "gj_shanghai",
    "action": "update_profile",
    "profile": {
      "username": "GJ197105258914",
      "visa_type": "B1/B2",
      "target_post": "上海",
      "profile_mode": "persistent",
      "date_start": "",
      "date_end": "",
      "members": [{"surname_en": "ZHANG", "given_name_en": "SAN"}],
      "password": "留空或省略表示不修改",
      "security_answers": {"您母亲的姓氏是什么?": "留空或省略表示不修改"}
    }
  }'
```

重新加载 `instances.json`：

```bash
curl -X POST http://127.0.0.1:8765/api/action \
  -H "Content-Type: application/json" \
  -d '{"action":"reload"}'
```

错误返回：

- 缺少 `order_id` → 400
- 未知 action → 400
- 订单不存在 → 404
- 字段校验失败（如目标领馆不在五城、日期非 `YYYY-MM-DD`、start 晚于 end、members 非列表）→ 400
- 其他路径 → 404；不支持的方法 → 405

## 状态流转

管理台只读状态文件，不模拟流转：

| `state.json` phase | 页面显示 |
| --- | --- |
| `idle` / 缺失 | 未开始 |
| `SCHEDULED_WAIT` | 计划等待 |
| `SELF_CHECK` | 启动自检 |
| `FIRST_SCREEN` | 首屏检查 |
| `LOGIN` | 登录中 |
| `RECOVERY` | 恢复核对 |
| `WATCH` / `READY_CHECK` | 正常守候 |
| `FAST_READ` | 放号找号 |
| `HIT` / `SUBMITTING` | 提交预约 |
| `VERIFYING` | 核对确认 |
| `WAITING_START` | 等待启动 |
| `MANUAL_WAIT` | 需要人工 |
| `PAUSED` | 已暂停 |
| `STOPPING` | 正在停止 |
| `DONE` | 已抢到 |
| `STOPPED` | 已停止 |

## 自动化自测

```bash
python3 -m unittest usvisa_v3.tests.test_admin_console -v
```

测试覆盖：

- 读取真实实例且不包含 Mock 订单、不泄露密码/代理密文/安全答案明文
- 必填项缺失检测与页面 `*` 号/“待填写（必填）”/“保存资料”契约
- 资料保存写回 `config.json` / `secrets.env` 并保持 0600 权限
- 字段校验错误与 404/400 返回
- HTTP GET/HEAD/POST 接口、405/404 与安全响应头

## 边界说明

- 管理台仅监听 `127.0.0.1`，不要暴露到公网。
- 管理台展示的运行状态来自真实 `state.json` 与 `config.json`，不会伪造抢号结果。
- 主程序启动仍受完整预检约束（必填项、探针门槛、权限 0600、夜间放号冲突等）。
- 登录密码与安全答案明文只写入 `secrets.env` / `config.json`（0600），不会通过接口返回。
