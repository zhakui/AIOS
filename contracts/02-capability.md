# 能力与 RPC 契约 v1

> **术语**：本文的「能力」指平台可被调用的 RPC 方法面。概念划分——**平台服务**（领域子系统）、
> **平台工具**（离散动作）、**Callable**（门控契约）、**Tool**（执行者）、**Skill**、**Workflow**、
> **MCP**（接入层）——见 [`00-glossary.md`](00-glossary.md)。

> 下表为 0.1 基线接口。0.2 新增会话、流式生成、嵌入、工作流、网络和发布接口，详见 [新增契约](05-runtime-and-deployment.md) 及服务的 `system.contracts`；旧文中的“未实现”描述只对应 0.1。

## 传输

`POST /v1/rpc`，`Content-Type: application/json`，`Authorization: Bearer <credential>`。
开发服务仅绑定 127.0.0.1。控制面最大请求 1 MiB，不接受 chunked 传输。
不提供浏览器 CORS。跨设备通信需由部署层提供 TLS 或受控隧道。

```json
{"id":"request-1","api_version":"1","method":"vehicle.read","params":{"signal":"vehicle.energy.battery_percent"}}
```

成功：`{"id":"request-1","api_version":"1","result":{...}}`。
错误：`{"id":"request-1","api_version":"1","error":{"code":"PERMISSION_DENIED","message":"...","details":null}}`。
`id` 只关联请求，不提供去重。AI 生成使用独立 `idempotency_key`。
这是一套自定义 RPC 协议，不宣称兼容 JSON-RPC 2.0。

## 应用方法

除 `system.info`、`app.self`、`app.transition` 外，应用须处于 foreground/background。

| 方法 | params | 权限/结果 |
|---|---|---|
| system.info | `{}` | 版本、实际后端、隔离级别；管理员也可用 |
| app.self | `{}` | 身份、有效权限、清单、生命周期 |
| app.transition | `state` | 状态转移 |
| capabilities.list | `{}` | 按有效权限过滤能力描述；相同方法可对应多个信号权限 |
| resource.acquire | `resource, ttl_ms?, profile?` | 见资源契约 |
| resource.renew | `lease_id, ttl_ms?` | 必须是本人租约 |
| resource.release | `lease_id` | 释放租约；失效租约报 LEASE_INVALID |
| ai.generate | `messages, model?, idempotency_key?, max_tokens?, timeout_ms?, ...` | ai.generate；同步返回 `chat.completion`（见 contracts/14） |
| task.get / task.cancel / task.forget | `task_id` | ai.generate / ai.embed；仅本应用/用户 |
| vehicle.read | `signal` | 每个信号单独校验权限 |
| vehicle.climate.submit | `temperature` | vehicle.climate.write；16–30 °C；返回 accepted |
| vehicle.command.get | `command_id` | 本人命令与 vehicle.climate.write |
| audio.recognize | `lease_id` | audio.speech.input + audio.input 租约；模拟文本 |
| audio.speak | `lease_id, text` | audio.speech.output + audio.output 租约；无真实播放 |
| camera.analyze | `lease_id` | camera.semantic.read + camera.semantic 租约；模拟座位占用 |
| storage.put | `key, value` | storage.private；JSON 值 |
| storage.get / storage.delete | `key` | storage.private；删除根对象会删除派生对象 |
| object.derive | `key, source_key, value` | storage.private + knowledge.write；根对象须存在 |
| object.search | `query` | storage.private + knowledge.read；大小写折叠子串检索 |
| events.poll | `cursor?, limit?` | 本应用/用户的事件；最多 100 条，默认 100 |

`object.search` 是词面搜索，返回最多 20 条、约 2 MiB，并包含 `truncated`，不宣称是向量检索。
派生数据只允许引用根对象。替换/删除根对象在同一 SQLite 事务中使派生对象失效。
`events.poll` 返回 cursor、oldest_cursor、gap；全局只保留最新 10000 条。客户端遇到 gap 应重新读取当前状态。
授予变更后事件再次按当前权限过滤车辆命令内容。

### 车辆信号

| 信号 | 权限 | 单位/值 |
|---|---|---|
| vehicle.state.speed_kph | vehicle.state.read | km/h |
| vehicle.state.ignition | vehicle.state.read | boolean |
| vehicle.energy.battery_percent | vehicle.energy.read | % |
| vehicle.energy.range_km | vehicle.energy.read | km |
| vehicle.location.latitude / longitude | vehicle.location.read | degrees |
| vehicle.climate.target_celsius | vehicle.climate.read | °C |

每个读结果含 timestamp（Unix 秒）、quality、adapter。当前 quality=simulated。
命令 accepted 仅表示受理，必须查询 succeeded/failed 后才能描述执行结果。
当前由管理员 `simulator.command.confirm` 确认；没有底盘/运动控制 RPC。

### AI 任务

```text
queued -> running -> succeeded / failed
   └──────────────-> cancelled / timed_out / interrupted
```

prompt 最多 32768 字符，max_tokens=1..131072（未指定时取该 profile 的上限），timeout_ms=100..60000（默认 30000）。
上限 131072（128K）是平台默认，profile 可用 `max_output_tokens` 覆盖；**上限同时也是默认发送值**，
未指定 `max_tokens` 的调用按该上限预约预算。run 层与提交层取同一个数。
这一默认值要求 run 的 token 总额度至少为 `上限 × model_calls`，否则第二次调用无处可放——
记账判据是 `usage + 预约 <= budget`，而 run 预算默认取 `131072 × 1024 = 134217728`，即默认不设实际上限。
同一应用/用户的相同幂等键及相同请求返回原任务；同键不同参数报 CONFLICT。
任务持久化，不持久化原始 prompt；结果仍属于用户数据。
取消/超时禁止迟到结果提交，但不承诺远端模型服务器立即停止计算。
正在执行的模型调用仍占并发槽，直到后端返回，防止以反复取消绕过准入。
进程重启把未完成任务标为 interrupted，不自动重复具有潜在副作用的任务。
每应用最多保留 1000 个任务；`task.forget` 仅允许后端已退出的终态任务，删除后其幂等键可以复用。
本版未实现流式 token、工作流检查点、自动工具执行和跨应用委托。

## 管理员方法

| 方法 | params |
|---|---|
| admin.apps.install | `manifest, grants?, user_id?`，默认 grants=[]、user=当前用户 |
| admin.apps.list | `{}` |
| admin.apps.grant | `app_id, grants`，替换全部有效授权并撤销租约/任务 |
| admin.apps.transition | `app_id, state` |
| admin.apps.rotate_token | `app_id`，返回新 token |
| admin.apps.uninstall | `app_id`，事务删除身份、任务、存储和事件 |
| admin.user.switch | `user_id` |
| simulator.vehicle.set | `signal, value` |
| simulator.command.confirm | `command_id, success` |
| simulator.media.set | `transcript?, occupancy?` |

## 错误码

UNAUTHENTICATED(401)、PERMISSION_DENIED(403)、NOT_FOUND(404)、RESOURCE_BUSY / QUOTA_EXCEEDED(429)。
INVALID_ARGUMENT、INVALID_STATE、STATE_RESTRICTED、LEASE_INVALID、CONFLICT、API_VERSION_UNSUPPORTED、
METHOD_NOT_FOUND 默认 HTTP 400。INTERNAL 为 500。
任务结果还可能含 BACKEND_ERROR、DEADLINE_EXCEEDED、LEASE_REVOKED、REVOKED、RUNTIME_RESTART、RUNTIME_SHUTDOWN。
客户端以 `error.code` 判断原因，不匹配自然语言 message。

## 能力注册扩展约束

未来动态能力注册必须提供输入输出 schema、权限、超时、幂等/副作用描述。
跨应用调用必须携带服务端签发的授权上下文，并计算调用链权限交集；不能让调用方指定另一应用身份。
本版仅提供内建能力发现，不注册和执行第三方工具。
