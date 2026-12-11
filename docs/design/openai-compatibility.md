# OpenAI 兼容模型调用详细设计

**实现状态**：已实现。以下文件与测试名均经 `tests/test_import_hygiene.py` 校验。

本文件把 ARC-034、ARC-035、ARC-036 落到可编码的函数/模块。

---

## DDS-082 详细设计：OpenAI Chat Completions 请求解析与响应整形

- **实现**：ARC-034、ARC-036
- **文件 / 符号**：`aios/interface/openai.py::handle/_stream/_finish`、
  `aios/interface/http.py::Handler._chat_completions`、
  `aios/models/chat.py::parse_chat/completion/chunk`
- **输入**：HTTP body（OpenAI Chat Completions JSON）、Bearer 应用凭据
- **输出**：`chat.completion` JSON；或 `text/event-stream` 的
  `chat.completion.chunk` 帧 + `[DONE]`
- **处理步骤**：
  1. 校验 `Content-Type: application/json`、固定 `Content-Length`、body ≤10 MiB
     （图片 data URL 合计仍 ≤8 MiB）；未消费 body 就拒绝时关闭连接
  2. 认证：`core._authenticate(token)` 必须返回应用身份；管理员凭据拒绝
  3. `parse_chat` 校验字段封闭性、messages/content-parts、采样、结构化、tools、
     上限与 model→profile 解析
  4. 非流式：`core.submit_chat` → `core.wait_chat`（锁外轮询）→ `completion`
  5. 流式：`core.submit_chat(stream=True)` → 轮询 `task.delta` → `chunk` →
     finish 帧 → 可选 usage 帧 → `[DONE]`
  6. 客户端断开：best-effort `runtime.cancel(app, task_id)`
- **异常与边界**：
  | 情形 | 行为 | 错误码/HTTP |
  |---|---|---|
  | 未知或未支持字段 | 拒绝，指出 `param` | `UNSUPPORTED_FIELD` / 400 |
  | 字段越界或互斥 | 拒绝，不落任何任务 | `INVALID_ARGUMENT` / 400 |
  | 凭据无效或管理员 | 拒绝 | `UNAUTHENTICATED` / 401 |
  | 模型 profile 不存在 | 拒绝 | `NOT_FOUND` / 404 `model_not_found` |
  | 同步/流式槽位耗尽 | 拒绝 | `RESOURCE_BUSY` / 429 |
  | 任务失败/超时 | 终止流或返回错误体 | 原码；`DEADLINE_EXCEEDED` / 504 |
  | 客户端断开 | 取消任务并关闭连接 | — |
- **测试用例**：`tests/test_openai_compat.py`、`tests/test_openai_sdk.py`

## DDS-083 详细设计：`Deferred` 同步边界

- **实现**：ARC-035
- **文件 / 符号**：`aios/control/core.py::dispatch/_resolve_deferred/submit_chat/wait_chat`、
  `aios/control/router/ai.py::Deferred/handle`、`aios/models/tasks.py::submit_chat`
- **输入**：`ai.generate` 的规范化请求；应用身份
- **输出**：`chat.completion`；失败为 `AiosError`
- **处理步骤**：
  1. `AIRouter.handle` 校验权限与车辆准入后调用 `runtime.submit_chat`
  2. 返回 `Deferred(core, app, task_id, requested_model, timeout_ms)`；不等待
  3. `Core._dispatch` 返回到 `Core.dispatch` 时记录嵌套深度并已释放锁
  4. `resolve()` 调用 `wait_chat`：每次短临界区 `runtime.get`，终态则整形返回，
     否则在锁外 `sleep(0.01)`；本地等待上限超时则取消任务
  5. 任务终态 `succeeded` → completion；`failed/timed_out/interrupted` → 抛原错误码
  6. `stream=true` 在 RPC 上直接 `NOT_SUPPORTED`
- **异常与边界**：
  | 情形 | 行为 | 错误码 |
  |---|---|---|
  | 调用方（或嵌套 dispatch）仍持有 `store.lock` | 拒绝进入同步等待，避免死锁 | `INVALID_STATE` |
  | 任务超时 | 抛错，不返回半成品 | `DEADLINE_EXCEEDED` |
  | 任务被取消 | 抛错 | `CANCELLED` |
  | 幂等键复用但请求不同 | 提交期拒绝 | `CONFLICT` |
  | 8 并发同步调用 | 全部完成，无死锁 | — |
- **测试用例**：`tests/test_openai_generate_rpc.py`

## DDS-084 详细设计：聊天请求规范化

- **实现**：ARC-036
- **文件 / 符号**：`aios/models/chat.py::parse_chat`、
  `aios/models/tasks.py::AIRuntime.submit_chat`
- **输入**：OpenAI 字段 dict
- **输出**：内部提交参数 `{messages, model_profile, max_tokens, stream,
  output_schema, tools, sampling, response_format, ...}`
- **处理步骤**：
  1. 拒绝未知字段；记录第一个未知字段名用于 `param`
  2. 校验 `messages`（1..128、role 集合、content 字符串或 parts）；`tool` 消息必须
     带 `tool_call_id`；assistant 可带 `tool_calls`
  3. 校验 content parts：text；image_url 只接受 data URL，数量/体积上限
  4. `max_tokens` 与 `max_completion_tokens` 互斥；采样字段范围校验
  5. `response_format` 与 `output_schema` 互斥；`json_schema` 通过
     `check_schema` 校验受限方言
  6. 解析 `model`/`model_profile`：先 profile 名，再 backend model 名；未知名
     `NOT_FOUND`
  7. `session_id` 与多条 messages/tools 互斥；`media` 作为扩展追加图片
  8. 生成稳定 fingerprint 输入（messages/tools/采样/response_format）；内联图片
     只以 SHA-256 摘要进入 fingerprint，原始 base64 不落任务表
- **异常与边界**：
  | 情形 | 行为 | 错误码 |
  |---|---|---|
  | 空 messages / 非法 role | 拒绝 | `INVALID_ARGUMENT` |
  | 图片 >8、单张 data URL >4 MiB 或总 >8 MiB | 拒绝 | `QUOTA_EXCEEDED` |
  | 远程 image_url | 拒绝，不抓取 | `INVALID_ARGUMENT` |
  | tools >64 或 schema 非法 | 拒绝 | `QUOTA_EXCEEDED` / `INVALID_ARGUMENT` |
  | `n>1` / `logprobs` 等 | 拒绝 | `UNSUPPORTED_FIELD` |
  | profile 未声明 `vision` 且有图片 | 拒绝 | `NOT_SUPPORTED` |
- **测试用例**：`tests/test_openai_chat_model.py`

## DDS-085 详细设计：后端参数透传与工具返回

- **实现**：ARC-036
- **文件 / 符号**：`aios/models/backends.py::OpenAICompatibleBackend.generate_messages/
  stream_generate/agent_step`
- **输入**：规范化后的 messages、采样、response_format、tools/choice
- **输出**：`{text, tool_calls?, finish_reason, usage, model}`
- **处理步骤**：
  1. 仅当字段存在时写入 payload：`temperature/top_p/stop/seed/response_format`
  2. `tools` 存在时按 `{"type":"function","function":{...}}` 包装，并写入
     `tool_choice`、`parallel_tool_calls`
  3. 流式时写入 `stream_options: {include_usage: true}`（仅当请求要求）
  4. 解析 `choices[0].message.tool_calls`：只接受 `type=="function"`，arguments
     必须是 JSON 对象，最多 8 个
  5. 响应整形把 arguments 重新编码为 JSON 字符串；有 tool_calls 时
     `finish_reason="tool_calls"`、`content=null`
  6. 不在平台侧执行任何工具
- **异常与边界**：
  | 情形 | 行为 | 错误码 |
  |---|---|---|
  | 上游拒绝字段 | 透传为后端错误 | `BACKEND_ERROR` |
  | 非 function 工具调用 | 失败，不猜测 | `BACKEND_ERROR` |
  | 工具参数非对象 | 失败 | `BACKEND_ERROR` |
  | 上游无 usage | 响应省略 usage | — |
  | 上游无 content 且无 tool_calls | 失败 | `MODEL_NO_CONTENT` |
- **测试用例**：`tests/test_openai_chat_model.py`

## DDS-086 详细设计：SSE chunk 映射

- **实现**：ARC-034
- **文件 / 符号**：`aios/interface/openai.py::_stream/_finish`
- **输入**：task_id、`task.delta` 事件、终态 task
- **输出**：OpenAI SSE 帧序列
- **处理步骤**：
  1. 首个 assistant chunk：`delta: {"role":"assistant","content":""}`
  2. 每个 delta：`delta: {"content": "<text>"}`，`finish_reason: null`
  3. 终态：`delta: {}`，`finish_reason` 取任务结果
  4. `stream_options.include_usage` 且任务有 usage：空 choices 的 usage 帧
  5. 最后 `data: [DONE]`
  6. 工具调用：不发增量 delta；终态后发一个包含完整 `tool_calls` 的 chunk
- **异常与边界**：
  | 情形 | 行为 | 错误码 |
  |---|---|---|
  | 任务失败 | 发 `{"error":...}` 帧后关闭，不伪造 `[DONE]` | 原码 |
  | 事件被保留上限截断 | 以终态结果为准 | — |
  | 客户端断开 | 下一次写失败时取消任务并停止写帧 | — |
  | 心跳 | 只发 SSE 注释行（`: keep-alive`），不发 `data:` 帧 | — |
- **测试用例**：`tests/test_openai_compat.py`
