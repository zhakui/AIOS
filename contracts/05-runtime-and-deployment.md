# API v1 / 实现 0.2：新增契约

> **术语**：本文及本目录所有「服务」「工具」的含义以 [`00-glossary.md`](00-glossary.md) 为准。
> 接入层两件事——**MCP**（标准协议，外部进程）与**网络服务**（受管 GET 端点）——见本文「接入层」一节。

本文是 0.2 新增与变更行为的规范。旧文档中的 0.1 范围说明以本文及 `system.support` 为准。

## 清单 revision 2

- `storage.quota_mb` 使用 MiB 单位转换为 `storage_quota_bytes`，上限 1024 MiB。
- `inference.max_concurrent_requests` 转换为 `max_concurrent_tasks`；并发范围 1..64。
- 同时声明旧字段与新字段时，数值必须一致；未知策略字段返回 UNSUPPORTED_FIELD。
- 非策略扩展数据放在 `extensions`。
- `memory_limit_mb / cpu_quota_percent / tasks_limit` 仅 Linux systemd 宿主实施。
  外部身份注册不能承诺这些限制，必须使用签名部署；Android Guest 没有这套每应用 cgroup 控制，明确拒绝。
- `runtime.args` 是参数数组，禁止 shell 拼接。开发进程可使用 `{endpoint}` / `{token_file}` 占位。
  systemd 应用从 CREDENTIALS_DIRECTORY 读取凭证，不接受 token_file 参数占位。
- `runtime.android.version_code` 对应 APK versionCode；可选 `activity` 是 Activity 类名。
  APK 包名必须等于 app.id，PackageManager 使用 `--pkg` 独立验证。
- `suspend_policy=checkpoint` 保存的是平台工作流步骤，不是任意进程堆快照。
- `exports` 必须来自签名包；每项需要 input/output schema 文件与 workflow 文件。
  默认 workflow 文件为 `workflows/<能力名称>.json`。

## 系统发现

`system.support` 返回当前实际后端与运行支持；`system.contracts` 返回方法、必填参数、权限和副作用目录。
`capabilities.list` 返回当前授权可发现的内建方法与已运行应用的导出能力。
目录中的动态约束仍需调用时检查，例如车辆逐信号权限、租约、提供者状态及原始 AI 操作权限。

## 会话与模型

| 方法 | 参数 | 行为 |
|---|---|---|
| session.create | seat?, device?, audio_zone? | 创建应用/用户私有会话；最多 32 个 |
| session.get / session.close | session_id | 读取或关闭；关闭取消正在进行的 turn |
| ai.generate | `messages, model?, idempotency_key?, max_tokens?, timeout_ms?, session_id?, output_schema?, ...` | 同步返回 `chat.completion`；完整字段见 contracts/14 |
| ai.embed | input, idempotency_key, timeout_ms? | 异步嵌入，复用 task.get/cancel/forget |

需要 `ai.session`、`ai.generate` 或 `ai.embed` 对应权限。读取旧任务还需要其原始操作权限。
`ai.generate` 已切换为 OpenAI Chat Completions 请求/响应形状并同步返回；不再返回
task 描述符，公开参数不再接受 `prompt`。内部 run 引擎仍使用异步 task。
同一会话只允许一个在途 turn，成功提交时任务终态与会话历史在同一事务中落盘。
失败/取消的 turn 不写入历史。会话绑定字段是交互元数据，不代表已实现乘员识别或多音区路由。

OpenAI 兼容入口 `POST /v1/chat/completions` 提供同步与 SSE 流式两种形态；
`stream=true` 只在 HTTP 端点可用，RPC 上返回 `NOT_SUPPORTED`。
流式生成在 HTTP 端点输出 `chat.completion.chunk` 与 `[DONE]`；内部仍以
`task.delta` 事件承载增量。撤销 ai.generate 后，不再通过事件 API 暴露历史文本 delta。
事件日志有保留上限，遇到 gap 应查询最终任务状态。
结构化输出使用 `aios.schema` 的受限 JSON schema 方言，支持 type、properties、required、
additionalProperties、items、enum、数值/长度/数组上下界；不支持远程 `$ref` 或任意 schema 关键字。
`response_format.json_schema` 映射到该方言，并在输出后本地校验。
流式 delta 尚未通过最终结构化验证，不能直接用于执行命令。

### 模型层作为独立纵向（Phase 8 契约草稿）

模型调用方（Agent / DAG / 应用自身）与模型执行方可以分处两个进程。本文为这一拆分定义
**新增的**对外字段，不改任何既有方法的语义。

| 字段 | 位置 | 约束 | 用途 |
| --- | --- | --- | --- |
| `upstream_run_id` | `ai.generate` / `ai.embed` 请求 | 字符串 1..128 | 上游 run 的身份。模型侧据此构造任务幂等键，使上游重试不二次计费 |
| `profile` | 任务描述符（提交响应与 `task.get`） | 只读 | 本次调用实际选用的 profile |
| `model_identity` | 同左 | 只读，sha256 | 本次调用的模型身份，供上游做 run 内钉扎 |

要点：

- **身份仍只来自凭据**。代理调用方以**调用方的凭据**发请求，模型侧独立鉴权；
  不得使用服务间凭据代替调用方身份，也不得让模型侧因"来自可信上游"而跳过鉴权。
- **幂等键在两侧各自构造**。上游用 `f"{run_id}:{label}:{generation}"`，模型侧用
  `f"{upstream_run_id}:{label}:{generation}"`；前者不进入模型侧存储。
- **准入与预算在两侧分别执行**。上游扣自己 run 的 `model_calls` / `max_tokens` 预算，
  模型侧做自己的准入与 `compute.inference` 租约。二者不是二选一。
- **`upstream_run_id` 不影响既有调用方**：不传时行为与现在完全一致。

## 工作流与跨应用能力

`workflow.run` 接收 definition、inputs、idempotency_key；get/cancel/resume/forget 使用 workflow_id。
submit 需要 workflow.execute；其余方法限制为所属应用/用户，并在执行或恢复时再次检查原始授权。

定义支持 1..32 个有唯一 id 的步骤；每步 method、params、max_attempts（1..3）。
可用工具：vehicle.read、storage.get/put、object.search/derive、ai.generate、network.request、capability.invoke。
不接受管理员方法、任意 Python、运动控制或不可安全重放的车辆写命令。

表达式：`$ref` 读取 input/steps 的字段，`$json` 编码 JSON，`$concat` 拼接字符串；没有 eval。
output 默认返回步骤结果字典。单工作流输出最多 256 KiB，每应用历史最多 64 条。
timeout_ms 默认 120000、最大 300000；显式 paused 时间不计入执行预算。

步骤完成后保存 cursor/outputs。暂停取消在途模型/网络/子工作流，恢复从最后完成的步骤继续；
未提交步骤允许重放，**不提供任意外部副作用 exactly-once 保证**。
自动重试仅用于失败的异步步骤，并受 max_attempts 限制。不可回滚动作不加入当前工具白名单，未提供通用补偿引擎。

`capability.invoke` 参数为 provider_id、name、inputs、idempotency_key。
调用者须有导出声明的 permission，默认 `capability.<name>.invoke`。
每一步有效权限为当前及提交时调用方权限、当前及提交时提供者权限的交集；网络服务列表也取交集。
执行的数据和资源作用域是当前能力提供者，同一用户，不能读取调用方私有文件。
提供者版本变化、凭证轮换、授权撤销会使原委托失效。嵌套深度小于 4。
复合能力作为步骤暂停后可重新执行该子工作流，因此导出工作流同样只能使用当前可重放工具集。

领域能力（如空气质量查询）用现有机制组合，不新增平台方法：一个 DAG 的 `tool` 节点绑定
`builtin.network.request`，由 `$ref` / `$concat` 把上一步结果拼成下一步路径，模型只看到一次
带输入 schema 的 Skill 调用。路由、白名单、预算、禁则全部沿用 `network.request`，因此扩展不需要
改平台代码，也不新增 RPC 表面（示例见 `examples/chat_demo/workflow-air-quality.json`）。

## 接入层：MCP 与网络服务

接入层解决「去哪里拿数据、调什么 API」。本平台提供**两种**接入机制，托管强度不同，
**不要期待它们行为一致**：

| | **MCP** | **网络服务** |
| --- | --- | --- |
| 定位 | 与外部系统的标准协议，让工具与数据源统一托管、跨平台复用 | 受平台托管的 GET 数据端点 |
| 传输 | `stdio`（本地进程）或 `http`（远程） | 平台进程内 HTTP 代理 |
| 能力 | 完整 MCP 协议：工具、资源、提示词 | 仅 GET 取数 |
| 路径控制 | 无（由 MCP 服务端自己管） | 禁 scheme/host/上跳/控制字符，%XX 三重解码 |
| 重定向 | 由服务端决定 | **禁跟随**（`NoRedirect`） |
| 可见性 | `allowed_installations` + `allowed_tools` + `read_only_tools` + `resource_prefixes` + `allowed_prompts` | 应用清单 `network.services` 逐个声明 |
| 配额 | `permissions` + 工具白名单 | 字节 + 次数双配额（按 UTC 日） |
| 生命周期 | `revision` 自增，配置变更使旧绑定失效（`REVOKED`） | `meta.network.services` 持久化，重启保留 |
| 与 Tool 的关系 | **Tool 的执行基底**：MCP 工具即 Tool | 由**平台工具** `network.request` 触达 |

**MCP 是外部实现的正当入口**：要新增「发邮件」「查数据库」这类能力，应起一个 MCP 服务器
（本地用 `stdio`，远程用 `http`），而不是要求平台新增 RPC。这也意味着平台不为任意代码
执行开口子——外部逻辑始终在平台进程之外。

### MCP

`admin.mcp.configure {server_id, config}`，`config` 字段：
`transport`（stdio/http）、`command`/`cwd`/`env`（stdio）、`url`/`credential_env`（http）、
`allowed_installations`（必填）、`allowed_tools`、`read_only_tools`、`resource_prefixes`、
`allowed_prompts`、`permissions`。

- `mcp.servers`：列出该应用可用的服务器及其 `revision` 与 `transport`
- `mcp.discover` / `mcp.request`：列工具 / 直接调用
- `callable.import_mcp {server_id}`：把该服务器的工具导入为 Callable，**绑定当前 revision**；
  revision 变化即失效。导入后与其它 Callable 无差别，共用同一调用门禁与 Run 机制

### 网络服务

`admin.network.configure {service, config:{base_url, credential_env?, path_hint?}}` 注册可信服务。
`path_hint` 是给模型读的路径示例；路径形状由调用方按示例拼装，模型猜路径是外部调用失败的最常见原因。
应用清单声明 services、budget_bytes、max_response_bytes、max_requests，调用需要 network.request 权限。

- network.request：service、path?、timeout_ms?；返回可查询的异步 request ID，仅 GET。
- network.get/cancel/forget：request_id。
- network.status：在线开关、已声明服务、UTC 日预算和已用/预留字节、请求计数。
- admin.network.set_online：控制代理离线队列；不是蜂窝/Wi-Fi 驱动。

拒绝跨 origin 路径、目录上跳和重定向。外部密钥来自管理员指定环境变量，不返回给应用。
预算统计响应载荷，先预留最大响应，完成后释放未使用量；部分失败可保守计满预留量。
不包含 TCP/TLS/HTTP 头流量，也不统计绕过代理的网络；Android 全网 UID 限额仍需 OEM 网络策略。
在途调用取消后不交付结果，实际网络 worker 退出前仍占并发槽。

### 请求次数预算（`max_requests`）

载荷预算按字节计，**无法约束成本**：应用可以发出任意多个 1 字节请求。
因此 `resources.network.max_requests`（默认 1000，0 表示不限）按 UTC 日统计**派发次数**，
且与字节预算共用 `network_usage` 同一行、在同一条语句里原子累加。

两种计量的语义刻意不同：

| 计量 | 计入时机 | 是否退还 |
| --- | --- | --- |
| 字节 | 调用前预留 `min(max_response_bytes, 剩余)` | 完成后按实际体积结算；I/O 失败保守计满 |
| 次数 | 派发时 +1 | **不退**：请求已经到达服务方 |

失败的请求同样消耗一次配额，否则"反复失败"就成了一条免费通道。
MCP 调用与 `network.request` 共用同一额度，否则应用可以把全部流量绕道 MCP 服务器规避上限。

### 参数封闭

`network.request` 与 `ai.generate`/`ai.embed` 使用封闭参数集，集合外的字段报
`UNSUPPORTED_FIELD` 而不是被忽略。本代理仅支持 GET：若调用方传入 `method`/`body`/
`headers` 而被静默丢弃，它会以为自己发出了写请求，实际平台执行的是一次普通 GET——
这是一种"看起来成功的静默语义降级"，因此必须显式拒绝。

### 离线队列有界

离线时 `queued` 传输不再无限期停留：超过 `QUEUE_TTL_S`（900 秒）仍未投递的请求转为
`failed` / `DEADLINE_EXCEEDED`。否则停机期间累积的 `queued` 行会占满 100 条历史上限，
导致应用**下一个**合法请求因错误的原因失败。
`network_usage` 行按保留窗口（7 个周期）回收，避免每应用每天一行无限增长。

### 存储迁移

`network_usage` / `transfers` 的新增列通过 `Store._migrate()` 以 `ALTER TABLE ADD COLUMN`
增量补齐（`user_version` 3 → 4）。该迁移幂等、保留既有行，且新库直接由 `SCHEMA` 建表。

`object.index {key,idempotency_key}` 对私有源对象提交嵌入任务；须有 storage.private、knowledge.write、ai.embed。
完成后仅在源内容 hash 仍匹配且权限仍有效时建立索引。
`object.vector_search {vector,model,limit?}` 使用余弦相似度，返回 key/score 引用；同维度及同 model 才比较。
替换/删除源对象同步使其索引失效。fixture 嵌入是确定性测试向量，没有语义检索质量承诺。

对象配额目前只计私有 JSON；会话、工作流、任务、索引另有数量/大小边界，尚未合并为统一磁盘物理配额。

## 签名部署、更新与回退

1. `pack --signing-key` 对包含 manifest 在内的文件散列清单做 Ed25519 签名。
2. 管理员 `admin.publisher.trust` 注册 public_key 与 app_prefix；revoke 终止其当前受管应用。
3. `POST /v1/packages` 上传 octet-stream，查询参数 user、重复 grant、grant_requested=1。
4. 服务端校验发布者、命名空间、所有文件、入口、导出 schema 和工作流。
5. 发布文件到内容寻址目录，数据库事务切换 active/previous 指针；激活后状态为 stopped。
6. 启动前重新验证已部署文件散列。原生/Python 宿主调用实际进程，退出后撤销资源。

更新要求应用已停止、版本递增、runtime.type 和 data_version 保持兼容。
不支持的应用数据迁移返回 MIGRATION_REQUIRED。每次激活轮换凭证，旧工作流委托不能继续执行。
`admin.apps.rollback` 恢复上个版本，可选 restore_data=true 恢复升级前的私有 JSON 对象快照并清除向量索引。
会话/任务历史、应用自行在 OS 文件系统保存的数据不在该快照内。

APK 使用现有 Android Guest 的PackageManager/ART 承载。PackageManager 校验 APK 自身签名及包名，AIOS 外层校验平台发布签名。
安装前记录持久化 intent；若 Android 安装与 Core 激活之间中断，禁止启动旧指针，需重试同一签名包。
`admin.android.pending` 可查看待协调项。user 构建的 APK 降级/数据回退要求 OEM RollbackManager，当前明确返回 NOT_SUPPORTED。
跨 Android 用户启动被拒绝；运行中发现 Android 用户变化或连接丢失，撤销 AIOS 运行态。

## 模型包与 OTA

模型是一等资源：包可分发、可校验、可装载、可回退。

1. **包格式**：zip，含 `model-package.json`（字段封闭：name、family、parameters、quantization、
   license、target_soc、sdk_version、blobs[path/bytes/sha256]）与 `blobs/`；blob 以 sha256 内容寻址。
2. **签名**：沿用 Ed25519 `admin.publisher.trust` 体系；`target_soc` 不同仍可安装（staged），装载时按本机 SoC 拒绝。
3. **生命周期**：`admin.model.package.install`（staged）→ `admin.model.instance.load`（unloaded→loading→loaded）→
   `admin.model.instance.unload` → `admin.model.package.remove`（仅 unloaded 可移除）。每次转移发追踪事件。
4. **驻留预算**：全局 `model.residency_budget_bytes`（默认 8 GiB）；驻留超限时按
   profile 等级（unloaded < idle < background < foreground）驱逐最低级别实例，事件 `model.evicted`；
   foreground 实例驱逐须显式 force。
5. **系统 OTA**：系统镜像/内核/驱动升级是 OEM 集成边界，本平台不做；`system.support` 如实报告。

本节是 0.4 迁移立案的一部分；实现可滞后，契约不缺席。

## 宿主与验证边界

- development：实际进程与父进程断连回收，没有强 OS 沙箱。
- systemd：动态 UID、只读代码挂载、设备/能力限制、cgroup 预算；需授权的 Linux systemd 管理接口，当前环境未实测。
- Android Guest：现有 Android 14 的 APK 生命周期，当前通过开发机 ADB 控制；不修改 QNX Hypervisor。
- admin.system.metrics：应用/任务/工作流/网络状态计数、活动 worker/进程/租约数量。

本版仍无生产 Binder 资源桥、原始媒体数据面、车队发布平台或系统镜像 OTA（模型包托管见上一节）。
