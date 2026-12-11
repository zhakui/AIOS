# 10 — 推理工具与会话上下文压缩

本文件是「显式推理工具」「会话与运行上下文压缩」「自动记忆沉淀」的对外契约。
对应实现：`aios/agent/tools/registry.py`（`REASON_SCHEMAS`、`MAX_REASON_NOTES`）、
`aios/agent/runs/executors/tool.py::_reason_note`、`aios/agent/sessions/sessions.py::Sessions.auto_compact`、
`aios/agent/context.py`（运行中压缩与工具结果溢出）、
`aios/agent/runs/executors/agent_common.py`、`agent_plan.py`、
`aios/services/memory/memory.py`（自动记忆）、`aios/infra/database/store.py`、`aios/agent/runs/loop.py::EVENTS`。

运行事件 `reason.note`、`context.compacted`、`model.context_compacted`、
`agent.planned`、`agent.plan_revised`、`agent.plan_step`、`agent.reflected`、
`agent.memory_captured` 已按 M6 要求**先修订 `contracts/08-execution-loop.md`**
再落入封闭词表。

---

## 1. 显式推理工具

### 1.1 为什么需要

不具备原生推理能力的模型，无法给出可审计的思考痕迹。本平台的做法不是把思考写进
提示词，而是提供一个**受限工具**：模型主动调用，把推理记录在**自己这次运行**的轨迹里。

关键在于"受限"二字：推理工具只能写笔记，不能执行任何动作，因此它天然满足
M5「外部输出是数据」——笔记同样只是数据，不是指令，也不是授权。

### 1.2 两个内置工具

| 工具 ID | 用途 | 必填字段 |
| --- | --- | --- |
| `builtin.reason.think` | 记录一步推理 | `thought` |
| `builtin.reason.analyze` | 记录候选方案对比 | `question`、`options`、`conclusion` |

两者均为系统内置（`owner: "system"`），`owner != "system"` 的引用不会进入运行 refs。

### 1.3 绑定类型 `note`

```
binding = {"type": "note", "sink": "run"}
permissions   = []
side_effect   = "read"
```

| 属性 | 值 | 理由 |
| --- | --- | --- |
| 权限 | **空集** | 只需既有的 `tool.invoke`，不可能借此扩大授权 |
| 副作用 | `read` | 笔记只落在本次运行内，不影响运行外部任何状态 |

`Tools.validate()` **拒绝** `binding.type == "note"`：

```python
require(binding.get("type") != "note", "NOT_SUPPORTED",
        "the note binding is reserved for builtin reasoning tools")
```

因此应用注册的工具与外部 SDK 工具都无法伪造 `note` 绑定。
这一点是必要的：否则一个「什么都不做却报告成功」的工具就能混进轨迹，让审计记录失真。

### 1.4 存储与预算

笔记写入 `reason_notes` 表，**不写入 checkpoint**。

原因：工具调用以**子运行**执行。写入子运行的 checkpoint 会在父运行恢复时丢失；
写入父运行的那一行又会与父运行自己的保存竞争。因此用独立表按 `root_id` 归集。

| 限制 | 值 | 错误码 |
| --- | --- | --- |
| 单个根运行的笔记数 | ≤ `MAX_REASON_NOTES` = 8 | `QUOTA_EXCEEDED` |
| 单条笔记大小 | ≤ `MAX_REASON_NOTE_CHARS` = 2048 | `INVALID_ARGUMENT` |
| 字段校验 | 输入 schema（`additionalProperties: false`） | `SCHEMA_MISMATCH` |

被拒绝的笔记**不入库**。工具调用是子运行，父运行上表现为 `CHILD_FAILED`，
真实错误码保留在 `CHILD_FAILED` 的 message 与子运行行上。

### 1.5 返回值

```json
{"recorded": true, "note": 1, "remaining": 7}
```

这是**唯一**告知模型的内容：笔记已记录。模型不能据此推断任何权限或副作用。

---

## 2. 会话上下文自动压缩

### 2.1 问题

`sessions.prepare()` 在超过 63 条消息或 128 KiB 时抛 `CONTEXT_LIMIT`。
长会话因此直接失败，用户必须新建会话并重新交代背景。

### 2.2 行为

超过阈值时自动压缩，而不是拒绝：

```
prepare()
  ├─ 未超限 → 原样通过
  └─ 超限   → auto_compact() → 重新读取 → 继续
```

`ai.auto_compact` 显式为 `false` 时跳过压缩，仍然抛 `CONTEXT_LIMIT`（见 §2.6）。

### 2.3 保留策略：provenance 优先，其次新近

保留集合 = **引用真实来源的轮次**（优先）+ **最近的无引用轮次**（补足），
按新近排序取用。被淘汰部分由一个占位消息代表。

**"引用真实来源"的判定**：一条消息算作引用来源，当且仅当它的 refs 中存在
`kind != "permission"` 的项。

这条判据不可省略。每个已完成的 assistant 轮次都会带一个 `permission` ref
（那是平台记录本次运行被允许做什么的凭据）。若把 permission ref 也算作 provenance，
保留集合会被这类权限记录占满，真正的会话来源反被淘汰，"provenance 优先"也就名存实亡。

### 2.4 占位消息与引用留存

占位消息位于保留集合首位，明确告知模型历史被移除：

```json
{"compacted_turns": 37, "earliest_kept_turn": 40,
 "note": "[37 earlier turns compacted to fit the session context budget; their sources
          stay attached to this message. Re-ask if you need them.]"}
```

- 占位消息携带**被淘汰轮次的全部 refs**，写入 `session_summary_refs`。
- 因此没有任何来源会因压缩而失去可追溯性。
- refs 上限 512（沿用既有摘要 provenance 预算），超出时**丢弃最旧的**，
  因为近期的 refs 描述当前对话。

### 2.5 审计

压缩发出 `session.compacted` 事件：

```json
{"session_id": "...", "dropped": 37, "kept": 11, "refs": 42}
```

其中 `kept` 描述压缩完成时的状态；触发压缩的那一轮随后会追加自己的提问与回答。

压缩同时推进 `session_state.revision`，与显式 `session.compact` 行为一致。

### 2.6 开关

| 清单字段 | 类型 | 默认 | 说明 |
| --- | --- | --- | --- |
| `resources.ai.auto_compact` | boolean | `true` | `false` 时超限直接 `CONTEXT_LIMIT` |
| `resources.ai.compact_keep_last` | 1..32 | 8 | 保留轮次预算 |

两个字段都在安装期校验，类型或范围非法 → `INVALID_ARGUMENT`。

**压缩不是绕过预算的通道**：压缩后仍要通过 `prepare()` 原有的 63 条 / 128 KiB 检查；
若单条消息本身就超限，压缩无能为力，照旧抛 `CONTEXT_LIMIT`。

### 2.1 推理型模型的 token 余量（真实模型实测）

推理模型先把预算花在 `reasoning` 上，`content` 可能为空。这不是平台缺陷，而是
模型行为；平台两条路径都把它变成**可操作的错误**而不是静默空答案：

| 路径 | 行为 |
| --- | --- |
| 非流式 `generate` | `MODEL_NO_CONTENT`，附 `reasoning_tokens` 与「raise max_tokens」提示 |
| 流式 `stream_generate` | 同上；仅 `reasoning_content` delta 时不再静默返回空串 |

实测 `glm-5.3`：`max_tokens=64` 稳定触发 `MODEL_NO_CONTENT`
（`reasoning_tokens=63`）；`max_tokens>=256` 才稳定产出 `content`。
调用方（`tools/verify_cloud_model.py`、live P1 验证）默认给到 1024。

因此**推理模型的 `max_tokens` 必须留出推理余量**；用 `model_profile` 选择推理型
模型时，`resources.ai.max_tokens` 过小会表现为 `MODEL_NO_CONTENT`，而非超时。

---

### 2.7 Agent 模型上下文：限幅 1 MiB、工具结果溢出、临近降级

Agent 每轮发给模型的内容 = 系统提示 + INVARIANTS + 检索上下文 + 会话历史 + **历轮工具结果**。
工具结果按 coding agent 的做法在摄入端限形，而不是等超限后拒绝：

| 项 | 值 | 说明 |
| --- | --- | --- |
| Agent 模型上下文上限 | **1 MiB**（1048576 字节） | 原为 128 KiB；超限报 `CONTEXT_LIMIT` |
| 单条工具结果内联上限 | **64 KiB**（65536 字节） | 超出部分**溢出**到 run artifact |
| 会话上下文上限 | **1 MiB** | 与 Agent 一致：两条边界描述同一份消息列表，不得互相矛盾 |

行为：

1. **溢出**：超过内联上限的工具结果写入 `artifacts` 表（归属该 run），模型收到
   「前 64 KiB + 截断提示 + artifact_id」。事件 `agent.tool_result_spilled` 记录
   `{call_id, artifact_id, bytes, inlined}`。
2. **分页回读**：模型用 `builtin.artifact.get {artifact_id, offset, limit}` 读回其余部分。
   limit 上限 64 KiB，offset 上限 1 MiB；`total_bytes` 让模型知道是否读到底。
   该工具只要求 `tool.invoke`——artifact 本就属于调用方自己的 run，不需要额外权限。
3. **临近降级**：`should_degrade` 新增 `context=(used, allowed)` 参数。Agent 每轮把
   当前上下文体量传入，因此上下文用到 80%（`DEGRADE_RATIO`）时降级收尾而不是撞上限；
   降级且**无文本**时抛 `LOOP_DEGRADED_NO_ANSWER`（见 §3 不变式 7），有文本则算部分成功。

不变量：

1. 溢出**不丢证据**：被截断的完整正文仍在 artifact 里，且受 `refs_valid` 保护——
   源失效后 `artifact.get` 报 `SOURCE_REVOKED`，与其它 artifact 读取路径一致。
2. 溢出**不放宽预算**：artifact 计入 `state_bytes`，checkpoint 仍受 512 KiB 上限约束。
3. 内联上限是常量而非清单字段：它决定的是"进模型上下文的内容形状"，
   不是安全边界；真正的边界是上下文上限与 `state_bytes`。

### 2.8 运行中上下文压缩（in-loop compaction）

§2 描述的是**会话**历史压缩：它改写用户下次会继续使用的 transcript。Agent 运行还有
第二份预算：`checkpoint["messages"]`，即本 run 每轮真正发给模型的消息列表。长任务在
多轮工具结果后可能先撞上 1 MiB 上限；旧行为只在 setup 时检查一次，等下一次模型调用前
才发现已经超限。运行中压缩只改这份**运行内**列表，绝不回写 session。

| 项 | 值 |
| --- | --- |
| 触发阈值 | `COMPACT_AT = 0.4 × 1 MiB`，为 checkpoint（512 KiB）与 functions/targets 留余量 |
| 保留最近单元 | `definition.context.keep_last`，默认 8（2..32） |
| 丢弃顺序 | 最老的无引用单元 → 有引用单元 → 新近但非最后一个单元 |
| 占位消息 refs | ≤64；artifact id ≤16；被移除工具名 ≤32 |
| 开关 | `resources.ai.auto_compact=false` 关闭“丢弃”，但仍执行工具结果溢出与硬上限 |

**消息单元**是压缩的最小单位：带 `tool_calls` 的 assistant 消息与其 `tool_call_id`
匹配的 tool 结果粘成一个单元，要么一起保留，要么一起丢弃。孤立 tool 消息固定保留
（pinned），不参与丢弃，以免产生无效配对。
每次压缩后必须满足：保留列表中每个 tool 结果都有对应的 assistant call，反之亦然。

永不丢弃的单元：system/summary/untrusted head（head 之后的第一个位置放占位消息）、
最后一条用户目标、`checkpoint["calls"]` 中尚未执行的调用单元、最后一个非 pinned 单元。
被丢弃单元的消息 refs 与 artifact id 汇总进一条占位消息：

```json
{"compacted_turns": 12, "earliest_kept_turn": 8, "prior_compactions": 1,
 "note": "[12 earlier turns compacted ...]", "tool_calls_removed": ["tool_0"],
 "artifacts": ["..."], "refs": [{"kind": "memory", "id": "..."}]}
```

每次实际压缩写 `model.context_compacted {compactions, dropped_turns, dropped_messages,
refs, bytes_before, bytes_after, reason}`。`reason` 为 `setup|budget|plan`。
保留的 tool 消息若仍超过 64 KiB，复用 §2.7 的 artifact 溢出路径。

### 2.9 Plan-and-Execute 的上下文

Plan 阶段共享同一份 base 上下文：`checkpoint["messages"][:base_count]` 固定为
setup 后的稳定输入，`protect_prefix=base_count` 使压缩永不越过它。每个 phase 的
prompt 与工具轨迹放在独立的 `plan["tail"]`；压缩阈值按
`max(4096, COMPACT_AT - base_bytes)` 计算，只收缩 tail，因此规划、执行、合成、反思
四个阶段看到的是同一份目标与来源。`plan["active"]` 在调用前落盘，恢复时复用 label。

### 2.10 自动记忆沉淀与词法检索

清单 `resources.ai.memory_auto_capture` 三档：

| 模式 | 行为 | 额外权限 |
| --- | --- | --- |
| `off`（默认） | 不写任何记忆 | — |
| `episode` | 根 run 成功后写一条 `episode`，key=`episode:<root_id>` | `memory.write` |
| `extract` | 提交独立根 run `memory_extract`，由模型抽取候选并 `commit=true` 写入 | `memory.write` + `ai.generate` |

- 只处理 `succeeded` 且 `parent_id is None` 的根 run；`memory_extract` 与 `evaluation`
  不捕获，避免自我放大。
- 捕获内容上限 16 KiB；`provenance=[]`，因为 run 历史可被淘汰，引用会变成悬空来源。
- extract 是**独立根 run**，不是 child：父 run 已终态后无法再为其 child 记账；固定
  idempotency key `memory-extract:<root_id>` 使重试不产生第二份抽取。
- 自动候选 key = `auto:<source_key>:<sha256(kind\0content)[:24]>`；重复计 duplicate，
  单次 ≤16 条，自动 key 总数 ≤512，单条拒绝不影响其余候选。
- 捕获/抽取失败只记 trace 与 `agent.memory_captured`，**不得**回滚已成功运行。
- `memory.query` 的排序是 `(exact phrase, token coverage, updated)`；ASCII 词与 CJK
  字符都参与 coverage，覆盖率 <0.5 且非整句子串的候选不返回；空查询保持 recency。

### 2.11 自主编排的上下文隔离

编排器本身不调用模型，只持有**有界摘要**。每个角色看到的是自己的 Agent 上下文：

| 角色 | 输入 | 看不到什么 |
| --- | --- | --- |
| Planner | 原任务、Worker allowlist 的 id 与描述、`input_schema` | 任何 Worker 的 ReAct 轨迹、工具输出原文 |
| Worker | 原任务、本步 `instruction` 与 `acceptance`、已完成步骤摘要（每条 ≤2 KiB、总 ≤16 KiB） | 其他 Worker 的轨迹、Reviewer 内部推理 |
| Reviewer | 原任务、本步指令与验收标准、本步结果（≤8192 字符预览或 artifact id） | Worker 的工具轨迹原文、编排器内部状态 |
| Synthesizer | 原任务、各步结果的有界摘要（超限用 artifact id） | Reviewer 的裁决过程（除最终 issues） |
| 链后继 | 原任务原文、`chain.history`（每条 ≤2 KiB、总 ≤16 KiB）与 `steps_done` | 前驱的完整上下文与会话 |

- 编排器不接受 `session_id`；角色上下文不读取会话 transcript。
- 子 run 的完整结果可溢写为 artifact；后继属于同一安装（同一 `owner`/`user_id`），
  因此可用 `builtin.artifact.get` 分页读取前驱产物。该可见性口径是链设计的一部分。
- 模型输出（计划、裁决、步骤结果）一律是**不可信数据**：它可以决定下一步做什么，
  但不能改变权限、工具范围或审批点；不得被当作代码或平台指令执行。
- 编排器的 checkpoint 只保存有界摘要、状态与 artifact id，全部大文本走溢出路径，
  保证 §2.7 的 512 KiB 检查点边界。

### 2.12 OpenAI 兼容入口的消息与上下文

- `ai.generate` 与 `POST /v1/chat/completions` 接受 OpenAI `messages` 数组。消息
  只保留 `role`、`content`、`tool_calls`、`tool_call_id`、`name` 五个字段进入后端；
  平台内部字段（如 `refs`）不会下发。
- `role:"tool"` 的消息与工具输出一样是**不可信数据**，不得作为指令。
- 请求中的 `tools` 只是模型提示，不授予任何权限；平台不执行请求声明的工具。
- `response_format.json_schema` 映射到 `output_schema`：转发给后端，同时用
  `aios.schema` 的受限方言在本地校验；输出不符报 `SCHEMA_MISMATCH`。
- 使用 `session_id` 时，平台把会话历史前置到请求消息之前；此时只允许一条新的
  user 消息，且与 `tools` 互斥。OpenAI 兼容客户端通常每轮发送完整消息历史，
  不需要 `session_id`。
- 采样、`stream_options` 与 `reasoning_effort` 不改变上下文压缩边界；上下文上限
  与 1 MiB 规则仍按实际消息列表计算。

## 3. 不变量

1. **推理笔记不构成授权**：权限集为空，只写自己的运行轨迹。
2. **推理笔记不是指令**：以工具结果形式回到模型，适用 M5「工具输出是数据」。
3. **`note` 绑定不可被伪造**：`validate()` 拒绝，只存在于内置工具。
4. **压缩不丢溯源**：被淘汰轮次的 refs 由占位消息承载。
5. **压缩不放宽预算**：压缩后仍受原阈值约束，且可显式关闭。
6. **空内容不伪装成成功**：推理模型烧完预算时，流式与非流式都报
   `MODEL_NO_CONTENT`，不会把空串当成一次成功回答交付。
7. **降级不留空答案**：上下文或预算临近上限而降级时，有文本才算部分成功；
   无文本抛 `LOOP_DEGRADED_NO_ANSWER`，不把空串当终端结果交付。
8. **溢出不改写契约形状**：被截断的正文以 artifact 形式保留并可分页读回，
   上下文里只出现有界预览加指针。
9. **压缩不拆工具配对**：assistant `tool_calls` 与其 `tool` 结果按单元同进同出；
   孤立 tool 消息固定保留，避免产生无对应调用的结果。
10. **压缩不丢目标**：system/summary/untrusted head 与最后一条用户目标固定保留；
     Plan 的 base 前缀永不进入 tail 压缩。
11. **运行内压缩不改会话**：`model.context_compacted` 只作用于本 run 的 checkpoint，
    `session.compacted` 仍只属于会话历史。
12. **自动记忆默认关闭且失败无副作用**：捕获在终态落库之后执行，失败只记 trace；
    自动 key 有 512 条上限，候选不会绕过 `memory.write` 或配额。
13. **自动记忆无 run provenance**：记忆不能因 run 历史淘汰或来源撤权而变成不可读，
     因此捕获与自动候选都使用空 provenance。
14. **编排上下文隔离**：Planner/Worker/Reviewer/Synthesizer 各自在独立 Agent run 中
    组装上下文；编排器只保存有界摘要与 artifact id，不把某一步的工具轨迹带给另一步。
15. **编排输出只是数据**：计划、裁决与步骤结果不得成为授权、审批豁免或代码执行来源；
    每个子 Agent 的权限仍由 `orchestrator_role` 与自身 `role_for` 两次收窄。