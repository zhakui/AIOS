# API v1 / 实现 0.3：独立平台服务契约

> **术语**：本文标题的「平台服务」指有自有状态、生命周期与授权模型的**领域子系统**
> （`memory` / `knowledge` / `rag` / `run` …）。与它并列的概念——**Callable**（受权限门控的
> 调用契约）、**Tool**（执行者）、**平台工具**（离散动作）、**Skill**（方法层）、
> **Workflow**（DAG 编排）、**MCP**（接入层）——定义见 [`00-glossary.md`](00-glossary.md)。
> `tool.*` 系列 RPC 是 `callable.*` 的过渡别名，当前行为完全等价。

本文定义 0.3 引入的独立平台服务。全部服务通过 `/v1/rpc` 调用，鉴权、错误码与 HTTP 规则同 0.2 契约。
**每个服务都可独立调用，不要求先创建 Agent。**异步服务统一返回 Run，使用 run.* 查询与控制。

## 1. 身份与作用域

- `application_id`：清单中的应用标识；`installation_id`：同应用在不同用户/设备上的安装实例（当前 device_id='local'）。
- 会话、记忆、知识、资产、Run 均绑定 (installation_id, user_id)。共享仅在同一 user 的 installations 之间，通过 acl 显式授权。
- 安装卸载后在 installation_tombstones 留痕，防止 ID 复用；MCP/发布者允许列表引用 installation_id，因此不会误授权给新实例。

## 2. Session（需要 ai.session）

| 方法 | 行为 |
|---|---|
| session.create | seat/device/audio_zone/ttl_ms/idle_timeout_ms；状态 active，单会话单在途 Run |
| session.list / get | 分页列表与读取；摘要或消息来源失效时内容替换为红线占位并标记 redacted |
| session.attach / detach | 客户端连接登记（≤16），attach 不改变数据所有权 |
| session.suspend / resume | 暂停/恢复；suspend 会暂停该会话的在途 Run |
| session.compact | expected_revision 冲突保护；summary 记录来源引用（session_summary_refs），源删除后摘要红线 |
| session.fork | 复制消息与摘要，形成独立分支 |
| session.close | 终态；清理消息、摘要、会话作用域记忆 |

TTL 与 idle 到期由 scheduler 与请求路径共同触发；状态为 expired 后不可恢复。

## 3. 统一 Run

kind：model、embedding、tool、retrieve、rag、ingest、index、skill、agent、workflow、team、orchestrator、mcp、memory_extract、evaluation、value、wait。

```text
queued → running ↔ waiting (模型/网络/子运行/MCP)
              ↘ waiting_event → (run.signal)
              ↘ compensating → failed
任何非终态 → paused（恢复拒绝不确定外部写）
终态：succeeded / failed / cancelled / timed_out / interrupted
```

- 预算（root 汇总）：model_calls、tool_calls、child_runs、max_tokens、timeout_ms、state_bytes；请求可向下收窄。
- run.submit/get/list/cancel/pause/resume/forget/events/trace/artifacts/replay/signal。
- 幂等键 UNIQUE(installation, user, request_key)；同键不同参数 CONFLICT。
- pause 会取消在途模型/网络调用；有外部写意图（write_intent 或 side_effect≠read 的 MCP 调用）的运行不可 resume（INDETERMINATE_SIDE_EFFECT），必须人工对账。
- replay 为 recorded 模式，不重复副作用；checkpoint/result 各 ≤512 KiB。

## 4. Memory（memory.read / memory.write / memory.share）

remember(key, content, kind=fact|preference|episode|summary, metadata, provenance, ttl_ms, session_id, expected_revision)。
替换须带当前 revision；共享通过 readers=[installation_id]；provenance 中的每个引用（memory/document/asset/permission）在读取时递归校验，源删除/修订/撤权后 SOURCE_REVOKED。
session_id 记忆随会话关闭删除；TTL 到期自动清理。memory.extract 默认只返回候选 JSON（committed=false）；
请求携带 `commit=true` 时，服务端用确定性 key `auto:<source_key>:<sha256(kind\0content)[:24]>`
提交候选，重复候选计为 duplicate 而不是重写。自动 key 总数上限 512；单次候选 ≤16 条。
应用可在清单 `resources.ai.memory_auto_capture=off|episode|extract` 选择运行结束后的自动沉淀，
默认关闭；`episode` 需 `memory.write`，`extract` 另需 `ai.generate`。捕获失败只记 trace，
不回滚已成功运行，也不写入 run provenance。

## 5. Knowledge（knowledge.read/write/share）与 RAG（rag.read）

- collection.create/list/share；document 通过 knowledge.ingest 异步摄取。
- 摄取格式：text/markdown/html（剥离 script/style）、docx（限 512 KiB 原始包）、pdf（限 512 KiB，隔离子进程解析，≤64 页、总文本 ≤256 KiB）。
- 分块 chunk_size（128..4096）+ overlap；document revision 乐观锁；delete 级联 chunks。
- knowledge.index_document：异步对 chunks 建立向量，记录 embedding_space（模型身份 hash）；中途更换模型则失败。
- rag.retrieve：mode=lexical（BM25）或 hybrid（BM25+余弦），exact-phrase 重排，返回带 ref 的来源块（citation C1..）。
- rag.answer：仅使用检索到的来源；回答中的 [Cn] 标签必须来自本次召回，可 require_citations；grounding 字段明确“仅校验标签，不证明语义蕴含”。

## 6. Callable 注册表（callable.* / tool.*，权限 tool.read/register/invoke/share）

**术语见 [`00-glossary.md`](00-glossary.md)**：**Callable** 是受权限门控的调用契约（模型看到"能调什么"），
**Tool** 是它背后的实现（"怎么做到"）。`tool.*` 是 `callable.*` 的**过渡别名**，同一张表、同一权限、
同一结果，SDK 用任一名行为一致。

definition = {description, input_schema, output_schema, permissions, implementation,
side_effect, timeout_ms}，同 (name, version) 不可变。`implementation` 也可用旧名 `binding`
（`{"type":"rpc"}` / `{"type":"mcp"}` / `{"type":"note"}`），二者互斥。

`implementation.kind` 五种取值，指向的执行者分类：

| kind | 含义 | 方法表 |
| --- | --- | --- |
| `platform_tool` | **平台工具**：平台自带的离散动作，无自有状态子系统 | `vehicle.read`、`network.status`、`network.request`、`audio.recognize`、`audio.speak`、`camera.analyze`、`code.execute` |
| `platform_service` | **平台服务**方法：有自有状态/生命周期/授权模型的子系统 | `storage.get/put/delete`、`object.search`、`memory.get/query/remember/forget`、`team.send/messages` |
| `mcp` | 外部工具，来自 MCP 服务器（stdio 本地 / http 远程） | `server_id` + `tool_name` + 可选 `server_revision` |
| `note` | 内建推理便笺 | **仅内建保留**，注册时拒绝 |

判定准则：**拥有需要跨调用保持、并受独立授权约束的状态 → 平台服务；否则 → 平台工具**。
`side_effect` 由实现方固定，不得把写标成读。未声明 `permissions` 时继承所达方法的最小权限。

`callable.invoke` 经共享 Run 机制执行，幂等、计预算、可暂停/恢复，权限在每次调用时重新校验。

工具 = {description, input_schema, output_schema, permissions, binding, side_effect, timeout_ms}，同 (name, version) 不可变。
binding：rpc（白名单内建方法）或 mcp（server_id+tool_name+revision 绑定）。
builtin.* 为内建：builtin.vehicle.read、builtin.storage.*、builtin.memory.*、builtin.network.status、builtin.network.request、builtin.team.* 等，side_effect 由服务端固定，不允许把写标记为读。builtin.network.status 零配置返回在线状态/已配置服务/当日预算用量；builtin.network.request 走 allowlist 服务 GET 代理（需清单声明 services 并由管理员配置 base_url）。需要固定路径形状的领域查询用 Skill/DAG 组合这两个工具实现，不新增内建工具。builtin.rag.retrieve、builtin.knowledge.collection.list、builtin.knowledge.document.get。
tool.invoke 参数走 input_schema（JSON Schema 2020-12，禁远程 $ref），输出走 output_schema；写工具先标记 write_intent 再执行。
tool.import_mcp 将发现的 MCP 工具转为绑定当前 server revision 的注册工具；配置 revision 变化后调用失败。
外部 SDK 注册：扩展目录（默认 `<home>/extensions`，Core 构造参数 `extension_root` 可覆盖）内的 `*.py` 模块可声明 `AIOS_SKILLS` / `AIOS_TOOLS`，启动时自动加载。加载只 import 模块读取声明式定义，逐条经 skill/tool 校验器验证后注册为系统资产（skill.<name> / sdk.<name>），绑定仍走既有 rpc/mcp 白名单，不授予任何环境权限。rpc 绑定未声明 permissions 时自动取该方法的最小权限。仅管理员可 `admin.extensions.load {name}` 重载，`admin.extensions.status` 查看已加载模块。模块必须位于扩展目录内（拒绝路径上跳）。

### 6.1 受控代码执行 `builtin.code.execute`

代码执行**不是 RPC 方法、不进方法目录、不新增服务命名空间**。应用只能经
`callable.invoke` / Agent 工具调用到达它；入口同时要求 `tool.invoke` 与 `code.execute`，
`side_effect=write`（先写 `write_intent` 再执行）。

| 项 | 契约 |
| --- | --- |
| 输入 | `{code (≤64 KiB, 必填), timeout_ms (100..10000, 默认 5000), stdin (≤64 KiB), files ({相对路径: 文本}，≤16 个、单文件 ≤256 KiB)}` |
| 输出 | `{stdout, stderr, exit_code, truncated}`；未捕获异常追加 `result:"Type: message"`；沙箱失败返回 `{error, message}` |
| 错误即数据 | `TIMEOUT`、`CANCELLED`、`CPU_LIMIT`、`WORKER_FAILED`、`SANDBOX_FAILED`、`INVALID_ARGUMENT` **不**转成 `TOOL_FAILED`，模型可据此改代码 |
| 执行 | 子进程 `python -I -S`，临时工作目录，环境白名单（不继承 `AIOS_*`/`OPENAI_*`/凭据/proxy 变量） |
| 资源上限 | `RLIMIT_CPU=ceil(timeout)+1s`、`RLIMIT_AS=512 MiB`、`RLIMIT_FSIZE=8 MiB`、`RLIMIT_NOFILE=64`；stdout/stderr 各 ≤1 MiB 并标记 `truncated` |
| 能力拒绝 | audit hook 拒绝进程创建、socket、ctypes、SQLite、`os.exec*/spawn*/fork/kill/putenv` |
| 取消/超时 | 取消谓词或 deadline 触发 `killpg(SIGKILL)`（Windows `taskkill /T /F`），进程组整体消失 |
| 调度 | 经 external 线程池执行，不占用 scheduler tick；临时目录在 `finally` 清理 |

**隔离边界是进程级，不是容器。** macOS 无特权网络命名空间，audit hook 是那里的唯一网络控制；
需要更强保证的生产部署必须把该执行器置于 systemd 或容器运行时（无网络）。

## 7. Skill / Workflow / Agent（skill.* / workflow.* / agent.*）

**职责划分见 [`00-glossary.md`](00-glossary.md)**：Skill 是**方法层**（怎么判断与处理，本质是 prompt），
Workflow 是**编排层**（DAG，按什么顺序做什么）。

- Skill：声明一类任务的操作规范、判断标准、流程与配套资源；持久化、模块化、可复用。
  **不承载 DAG**；需要流程编排时注册 Workflow 并在 Agent 中引用。
  - **Markdown 编写**：`skill.register` 接受 `content`（md 文本）或 `definition`，二者互斥。
    front matter 写 `name` / `version`（`N.N.N`）/ `description`；正文的散文节渲染为
    `instructions`，机器节（`tools` / `skills` / `workflows` / `knowledge` /
    `input_schema` / `output_schema` / `permissions`）用一个 ```json 围栏给出。
    `content` 只对 Skill 开放，Workflow 仍用 `definition`——DAG 是编排数据，不是供审阅的散文。
  - **发现**：注册资产走 `skill.list`；`skill.catalog` 仅列内建 Skill。
- Workflow：`{"nodes":[...]}` 的声明式 DAG，入口 `workflow.register` / `workflow.run`。
  **Agent 通过定义的 `workflows` 字段直接引用**（≤16 个 id），执行时以 `workflow_<n>` 函数暴露给模型，
  经共享子 Run 机制运行；也需要 `workflow.execute` 与工作流自身声明。
  外部 DAG 还可以放进工作流根目录（默认 `<home>/workflows/*.json`）由 Core 启动时加载，
  按名称引用；文件被修改会使引用它的 run 失效（ref 按 digest 比对）。
- Skill 与 Workflow 可同时被一个 Agent 引用，各自占用独立函数位。
- Agent = {instructions, tools, skills, workflows, knowledge, memory=none|read,
  model_profile, max_steps(≤32), input/output_schema, permissions(收窄),
  reasoning_effort(low|medium|high), budget_directives([conclusion_first|no_restate|no_thinking_meta]),
  strategy(react|plan_execute), max_plan_steps(1..16), max_replan(0..4), max_reflections(0..8),
  context:{keep_last(2..32)}}。plan 字段仅在 `strategy=plan_execute` 时可声明。
- Skill 资产三类来源：内建目录（`skill.builtin.*`，由扩展模块或工作流根提供）、
  扩展模块（`skill.<name>`）、应用注册（uid）。内建 Skill 不可 share/revoke。
- 执行：组装 system instructions + 受信上下文（记忆/知识为 untrusted 数据）→ agent_step（OpenAI tools 协议或 fixture）→ 声明工具/技能的顺序调用（子 Run）→ 终答。工具调用名由平台映射，模型输出越界即失败。
- model_profile 必须在清单 resources.ai.model_profiles 中声明；配置持久化，按 profile 固化模型身份，运行中途切换即失败。
- 模型按分类配置（generation/embedding/rerank/...）：每类有 default 与回退顺序，profile 可来自云端或端侧端点。调用只给分类时按 default→顺序解析；显式 model_profile 必须属于该分类。`default`/`generation`/`embedding` 作为分类别名兼容旧资产。能力由 `capabilities` 声明，对话端点默认只有 generation，缺向量模型时 embedding 类直接报 NOT_SUPPORTED。
- profile 可声明 `max_output_tokens`（输出 token 上限）；未声明时用平台默认 131072（128K）。run 层与提交层共用同一个上限数值。
- 上限同时就是**默认发送值**：未指定 `max_tokens` 的调用按该上限预约预算，run 层与提交层取同一个数。
- 由此推出 run 预算必须容纳多次预约。记账判据是 `usage + 预约 <= budget`，所以 run 的 token 总额度默认取 `上限 × model_calls`（平台默认 131072 × 1024 = 134217728），即一个 run 在物理上花不完的数——**默认不设上限**，它只是兜底。
- run 轮次默认同样不设上限：`model_calls` 默认 1024，作用是拦住失控循环而不是限制正常工作；一个需要 20 轮的 agent 应当跑完，而不是失败。
- 两者都可通过 SDK 主动设置：`run.submit` / `agent.run` / `workflow.run` 的 `budget.model_calls` 与 `budget.max_tokens`；管理员也可在安装清单 `resources.ai` 收紧。真正的墙是 `timeout_ms`（默认 120000，上限 3600000）。
- `capabilities` 中的 `reasoning` 表示该 profile 接受 `reasoning_effort`。声明缺失而调用方显式指定时**拒绝**（NOT_SUPPORTED，信息指名档案），不静默丢弃——被丢弃的显式参数会让调用方的思考预算假设失效，而账单已经产生。已声明但 backend 对象无该参数时降级为不发送。
- `reasoning_effort` 三级声明，优先级 run 请求 > DAG 节点 params > 资产。均未声明则请求体与该特性之前一致。
- `budget_directives` 未声明即不追加；声明后平台把对应指令追加在 system 消息的不变式之后，发 `agent.budget_directives` 事件（只带指令名与 digest）。指令只影响概率、不给长度上界；边界由 `max_tokens`、续写与拆解兜底。
- 输出 token 按预约计入预算、任务终态后按 `completion_tokens` 退差（`model.settled`），因此 usage 是实耗而非天花板；供应商上报超过 `max_tokens` 时退差钳 0，usage 不为负。
- 空回答的恢复是 opt-in 的：`empty_retries`（0..3，默认 0）声明后，一次调用若以 `finish_reason=length` 与空正文结束，run 会以双倍输出预算重试，上限为模型档案声明的上限；到顶仍无增长则保留原失败并发 `model.empty_retried`。
- 空回答**不是**截断：截断有正文可接，空回答没有。因此 `max_resume` 对空文本不触发，由 `empty_retries` 负责。
- 续写轮返回空内容时不失败：保留此前轮次已产出并已付费的文本，以 `degraded=True` 返回并发 `model.resume_empty`。丢弃已付费的产出换一个报错，比降级返回更糟。
- agent 不经过 `_refuse_empty`：该路径留给 agent 循环自己的降级分支（`LOOP_DEGRADED_NO_ANSWER`，并保证挂起的工具调用不执行）。

### 7.1 自主编排（orchestrator.run）

`orchestrator.run {definition, input, idempotency_key?}` 需要 `orchestrator.run` 权限。
编排器**自身不调用模型、不持有工具**；Planner、Worker、Reviewer 都是已注册 Agent，
各自以普通子 run 执行。一次只跑一个子 run，按计划数组顺序推进。计划是**线性步骤表**，
不承载 DAG 语义；需要并行或依赖图时使用 `team` / `workflow`。

```text
definition = {
  planner_agent_id, worker_agent_ids[1..8], reviewer_agent_id,
  synthesizer_agent_id?, max_steps(1..16), max_replans(0..4),
  max_step_attempts(1..3), approval_points ⊆ {plan, step, final},
  input_schema?, output_schema?, permissions?, chain?
}
chain = {enabled, max_runs(1..8), deadline_ms(60000..86400000)}
```

| 约束 | 行为 |
| --- | --- |
| 定义来源 | 只接受内联 `definition`；`orchestrator_id` → `NOT_SUPPORTED` |
| 会话 | 不接受 `session_id` → `NOT_SUPPORTED`；上下文由 `input`、步骤摘要与自动记忆提供 |
| 嵌套 | orchestrator 子 run 中出现 `parent` → `INVALID_ARGUMENT` |
| 调度 | `schedule.create` 不接受 `kind="orchestrator"` → `NOT_SUPPORTED` |
| 角色 | Planner/Reviewer 的 `tools`/`skills`/`workflows` 必须为空，否则 `INVALID_ARGUMENT` |
| allowlist | 计划中的 `agent_id` 必须属于 `worker_agent_ids`；id 唯一、步数 ≤ `max_steps` |
| 权限 | 编排定义声明的 `permissions` 是整棵子树的授权上限；若声明必须含 `agent.run` 与 `ai.generate`；每个子 Agent 再按自己的 `role_for` 收窄 |
| 预算 | 每个子 run 的模型/工具用量记到编排器 root；另扣 1 个 `child_runs`。入口按最坏子 run 数 `(max_steps × max_step_attempts × 2) + (max_replans × max_steps) + 4` 校验有效 `child_runs`，装不下即拒绝 |
| 失败 | 子 run 用 `tolerate` 提交，失败作为数据进入重试/重规划，而非 `CHILD_FAILED` |

计划：`{steps:[{id, agent_id, instruction, acceptance}]}`，`instruction` 与
`acceptance` ≤4096 字符；不接受 `depends_on` 或未知字段。Planner 输出非法时一次
repair；仍有步骤结果时降级收尾，无结果时 `PLAN_FAILED`。Reviewer 输出
`{verdict: pass|revise|replan, issues[]}`；`revise` 在同一步重试（受
`max_step_attempts` 约束），尝试耗尽或 `replan` 时重新规划（受 `max_replans` 约束）。

审批：`approval_points` 可启用三处闸门，subject 为
`orchestrator.plan:r{revision}`、`orchestrator.step:r{revision}:s{id}:a{attempt}`、
`orchestrator.final:r{revision}`。闸门只在没有在途子 run 的静止点打开，运行置
`waiting_approval`；释放路径只有 `admin.approvals.decide`（见 `09-governance.md`）。
拒绝以 `APPROVAL_REJECTED` 结束。

链续跑：`chain.enabled` 时平台生成 `chain_id`，首个 root 为 `index=0`。剩余预算
（任一维度 ≤20%）或剩余 deadline <60 s 时，把剩余步骤交给后继**新 root**：

- 请求携带 `chain={chain_id, index, max_runs, deadline_at, budget_cap, spent,
  replans, steps_done, history, definition_digest}`；`budget_cap` 覆盖
  `model_calls`/`tool_calls`/`child_runs`/`max_tokens`，`deadline_at` 覆盖总时限；
- 后继幂等键固定为 `orchestrator:<chain_id>:<index>`；后继请求在提交前完整落盘；
- 后继预算 `budget[k] = max(1, budget_cap[k] - spent[k])`，`timeout_ms` 取剩余时间
  与清单上限的较小者；预算只减不增；
- 后继用 `history`（每条 ≤2 KiB、总 ≤16 KiB）预置已完成步骤的 `results`，再重新
  规划剩余工作；新计划只能使用剩余槽位（`len(results) + len(steps) ≤ max_steps`），
  不得复用已完成或已失败的 id；`input` 仍为原任务原文；
- 后继 `definition` 摘要必须与前驱 `definition_digest` 一致，否则 `CONFLICT`；
- 同一链同一时刻至多一个非终态 root；取消当前 root 即停止链。链上限为 ≤8 root、
  ≤24 h；前驱以 `continued:true` 结束，不触发自动记忆沉淀；
- `artifact.get` 按 `(owner, user_id)` 判定，因此同一安装的后继可读前驱产物。

结果：`{text, orchestration:{status, steps, replans, chain?, degraded?, continued?,
successor_run_id?, issues?}}`；`status` 为 `completed` 或 `degraded`，`text` ≤256 KiB，
超出截断并置 `degraded`。

| 情形 | 错误码 |
| --- | --- |
| 定义字段非法 / allowlist 非法 / 预算装不下 | `INVALID_ARGUMENT` |
| `session_id`、`orchestrator_id`、嵌套编排、schedule | `NOT_SUPPORTED` |
| 后继定义摘要不一致 / 链状态自相矛盾 | `CONFLICT` |
| 无任何步骤结果且计划/重规划耗尽 | `PLAN_FAILED` |
| 管理员拒绝审批 | `APPROVAL_REJECTED` |
| 缺少 `orchestrator.run`/`agent.run`/`ai.generate` | `PERMISSION_DENIED` |

## 8. Team（team.run）

team 资产 = {agents:[{name, agent_id, input, depends_on}], supervisor?, output}；角色 DAG 并行调度，supervisor 汇总。
team.send 只能在运行中发送，sender 由服务端按子 Run 角色绑定；team.messages 对角色过滤（*/自己/收件人为自己）。消息 ≤128 条。父预算共享，取消传播。

## 9. DAG Workflow（workflow.register/run）

nodes ≤32：{id, kind, params, depends_on, when, max_attempts(≤3), compensation:{tool_id, arguments}, split?}。
`split` 仅适用于 `model` 节点：{enabled, strategy(outline|sections|fixed), max_items(2..8), max_levels(0..2), merge(concat|model)}。
`split` 只在节点以 `finish_reason=length` 截断时触发——平台不按输入长度预测输出长度，因为同一输入可能产出 500 字或 20000 字。被触发时按策略展开为若干子 Run（普通 model 子 Run，同凭据、同预算记账、同取消级联），默认按序拼接合并（`merge=concat`，不额外调用模型）。注册期对各 model 节点声明的 `params.max_tokens` 求和，超过安装清单 `resources.ai.max_tokens` 即拒绝。
支持 value/wait 等节点与 $ref/$json/$concat 表达式；when 支持 eq/ne/all/any/not。
表达式上下文为 {input, steps}，steps.<节点id> 为该节点结果；$ref 取原值（字符串可直接用于 $concat，数字不行），$json 做 JSON 编码（数字转文本、字符串带引号），$concat 要求全部片段为字符串。
network.request 的 JSON 响应会在结果中附带结构化 `json` 字段（≤64 KiB 时解析），因此下游节点可用 {"$ref": "steps.locate.json.latitude"} 直接取字段并拼出下一个请求，无需模型往返。
失败进入 compensating：先取消运行中兄弟节点，再按完成逆序对带 compensation 的已提交节点执行显式补偿。
run.signal 唤醒 wait 节点并按 schema 校验值。workflow 也可作为其他节点的 kind 嵌套。

## 10. MCP（mcp.call，配置 admin.mcp.configure）——接入层

**MCP 是接入层**：与外部系统连接的标准协议，解决「去哪里拿数据、调什么 API」，
让工具与数据源统一托管、跨平台复用。它同时是 **Tool 的执行基底**——外部工具由 MCP 服务器提供，
经 `callable.import_mcp` 导入后成为普通 Callable，共用同一调用门禁与 Run 机制。
两种接入机制（MCP / 网络服务）的托管强度差异见 [`05-runtime-and-deployment.md`](05-runtime-and-deployment.md)
「接入层」一节——**不要期待它们行为一致**。

配置：transport=stdio（argv 数组）| http（Streamable HTTP，POST 优先，可回退 SSE）；allowed_installations、allowed_tools、read_only_tools、resource_prefixes、allowed_prompts、permissions、credential_env。
连接按 (installation, user, server_id, config_revision) 隔离；支持服务端 roots/ping 请求；配置修改即断开并换 revision。
资源 URI 做 3 次解码与路径上跳检查；结果按 network max_response_bytes 计量，计入每日预算。

### 10.1 网络额度计量与恢复

额度按 **返回体积累加**，以 UTC 日历日为周期：调用时先预留
min(max_response_bytes, 剩余额度)，完成后按实际体积结算。预留在 I/O 失败时
**不退回**，以防止通过反复失败绕过额度。

**派发次数**与字节额度共用 `network_usage` 同一行、按 `max_requests` 独立统计：
次数在派发时 +1 且**永不退还**（请求已到达服务方），失败的请求同样计次。
`network.status` 必须同时给出两套计数与各自的 `resets_at`。

额度耗尽时导致请求失败（对 agent 工具调用即为 TOOL_FAILED），错误信息必须包含已用/总额、
`resets_at` 时间与可行的处理方式（提高 `network.budget_bytes` 或 `network.max_requests`），
以便操作员和模型都能理解。若剩余额度小于本次响应体积，则报"响应超出剩余额度"
并建议改用更紧凑的响应格式。

`network.status` 返回 `remaining_bytes`、`remaining_requests` 与 `resets_at`。
`admin.network.reset_usage` 可由管理员清空当前周期的计数（不改变清单上限），
供 UTC 日切换不符合车辆使用节奏时恢复。

MCP 结果体积与 `network.request` 计入同一额度与同一请求计数，不得成为绕过上限的旁路。

## 11. Context / Evaluation

context.build(memory, collection_ids, query, session_id, max_chars)：按权限组装 untrusted 上下文与 refs，token 估算为 utf8-bytes/4（明示估算方式）。
evaluation.run(agent_id, cases | dataset_id)：确定性断言（contains/not_contains/output_schema），子评估为只读回放约束，不允许执行写工具。
用例可内联，也可取自版本化数据集资产（`dataset.*`）；评测结束后写入一条指标记录，
按 agent digest 与数据集版本三元组归因，见 `12-evaluation-trends.md`。

## 12. 事件与隐私

Run 事件按 (installation, user) 过滤；task.delta 暴露前校验任务上下文的引用仍有效；撤权后历史流式文本与检索结果不再可读。
Run 结果与 artifact 随来源失效整体置 redacted，不返回内容。

- 内建知识库工具（ARC-017 / ADR-010）：
  - `builtin.rag.retrieve`：检索。**需同时持有 `knowledge.read` 与 `rag.read`**，
    否则不出现在 `tool.list` 中（`tools.list` 按整个权限集合过滤）。
  - `builtin.knowledge.collection.list`：列出可检索集合，只需 `knowledge.read`；无集合时返回 `[]` 而非报错。
  - `builtin.knowledge.document.get`：读取单篇文档全文与 chunk 结构，只需 `knowledge.read`。
- `rag.retrieve` 是 **run 型方法**。作为工具调用时，`step_tool` 必须等待该 run 收敛后再把结果交给模型；
  直接透传 `_app_call` 的返回值会让模型收到 `{"state":"queued","result":null}`——
  工具报成功但没有任何证据可用。
- `rag.retrieve` 默认 `hybrid`，而 **hybrid 在检索时也要 `ai.embed`**（要嵌入查询本身，不只是建索引时）。
  没有 `ai.embed` 的应用必须显式传 `mode: "lexical"`，否则工具在 `tools.list` 可见却在首次调用时失败。
  作为工具的 `builtin.rag.retrieve` 默认值是 `lexical`（见上「声明了默认值的可选参数」），RPC 直调仍是 `hybrid`。

## input_schema 的 default 由平台填充

- 工具 `input_schema.properties[*].default` **由平台填充**：`tool.invoke` 与 agent 的工具调用都会把
  声明过默认值的可选参数补上后再校验与执行。调用方显式给出的值永远覆盖默认值。
- 契约此前只说「参数走 input_schema」，对 `default` 未作承诺；JSON Schema 2020-12 将 `default`
  定义为消费方**可应用**的注解。填充发生在 schema 校验之前，因此带默认值的必填字段也自然通过。
- 实现：`agent/tools/registry.py::Tools.prepare`，细节见 `docs/design` 的 DDS-022。
  `skills` 的 input 不在本约定内。
- 工具结果携带每条命中的 `ref`（document + revision）。源文档在检索后被删除时，
  结果标记 `redacted` 并清空 `sources`，而不是让 agent 继续引用已撤销的证据。

## 0.4 增补：流式数据平面与 MCP server 端

- `POST /v1/stream`（SSE）：请求体**恰好二选一** `{task_id}` 或 `{run_id, cursor}`，
  凭据与 /v1/rpc 同规则。
  - task 模式：帧为 `event: delta|beat|done`，内容与 `events.poll` 的 `task.delta` 完全一致。
  - run 模式：在发 200 前用 `run.get` 校验所有权；帧为 `event: run|lagged|beat|done`。
    `run` 数据复用 `run.events`（同一可见性、redaction 与 cursor）；保留的 200 条树事件
    不含请求 cursor 时先发一次 `lagged {first_available, resume_hint:"run.events"}`；
    终态前补扫事件，最后发携带完整 `run.get` 视图的 `done`。流中运行被 forget 发
    `{state:"forgotten"}`，凭据撤权发 `{state:"unavailable", error}`。
  - 每 15s 无事件发 `beat`；同时最多 4 条流（超出 429 `RESOURCE_BUSY`）；
    鉴权或所有权失败时返回 4xx，不建立流。
- 内置 stdio MCP server（`python -m aios.mcp_server`）：协议 2025-06-18 与客户端闸门一致，
  工具集固定四个（memory_query/knowledge_retrieve/vehicle_read/ai_generate），
  调用凭据由 `AIOS_TOKEN_FILE` 指定，权限取该凭据 grants；admin/simulator 方法永不暴露。
- `system.idl`：从方法目录自动生成的逐方法 params schema（机器可消费），与
  `contracts/rpc.schema.json` 并列；目录未声明的参数不出现在 schema 中。
