# 10 — 推理工具与会话上下文压缩

本文件是 P1 阶段「显式推理工具」与「上下文压缩」两项能力的对外契约。
对应实现：`aios/tools/registry.py`（`REASON_SCHEMAS`、`MAX_REASON_NOTES`）、
`aios/services/steps/tool.py::_reason_note`、`aios/session/sessions.py::Sessions.auto_compact`、
`aios/infra/database/store.py::reason_notes`、`aios/runs/loop.py::EVENTS`。

新增运行事件 `reason.note` 与 `context.compacted`，已按 M6 要求**先修订
`contracts/08-execution-loop.md`** 再落入封闭词表。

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