# 14 — OpenAI 兼容模型调用 API

本文件定义 AIOS 对外暴露的 OpenAI Chat Completions 兼容入口。它是**新增**的线协议；
`ai.generate` RPC 使用同一请求/响应形状并同步返回。`ai.embed`、`task.*` 与内部 run
任务模型不变。

身份只来自 `Authorization` 凭据；请求体中的任何字段都不是身份。管理员凭据不能调用
本入口。

## 1. 端点

| 方法 | 路径 | 结果 |
|---|---|---|
| POST | `/v1/chat/completions` | `chat.completion`，或 `stream=true` 时的 SSE chunk 流 |

请求与响应均为 JSON（流式为 `text/event-stream`）。`Content-Type` 必须是
`application/json`；`Content-Length` 必须唯一且固定；本端点 body 上限 10 MiB
（为 JSON 信封与消息文本留出余量；其中图片 data URL 合计仍受 8 MiB 限制）。

## 2. 请求字段

字段集合封闭。集合外字段返回 `400 unsupported_parameter`，`error.param` 指向该字段；
**不得静默丢弃**。

| 字段 | 类型/约束 | 说明 |
|---|---|---|
| `model` | string，可选 | AIOS model profile 名，或该 profile 的 backend model 名。缺省用 generation 默认 profile。未知名 → 404 `model_not_found` |
| `messages` | array 1..128 | `{role, content}`；role ∈ `system/developer/user/assistant/tool`；`tool` 消息必须带 `tool_call_id`；assistant 可带 `tool_calls` |
| `stream` | boolean，默认 false | true 时返回 SSE |
| `stream_options` | object | 仅支持 `include_usage` boolean |
| `max_tokens` / `max_completion_tokens` | integer ≥1 | 二选一；同时出现 → 400。仍受 profile `max_output_tokens` 约束 |
| `temperature` | number 0..2 | 透传 |
| `top_p` | number 0..1 | 透传 |
| `stop` | string 或 ≤4 strings | 透传 |
| `seed` | integer | 透传 |
| `reasoning_effort` | `low`/`medium`/`high` | 需 profile 声明 `reasoning` 能力 |
| `response_format` | object | `{"type":"text"}`、`{"type":"json_object"}`，或 `{"type":"json_schema","json_schema":{"name","schema","strict"?}}` |
| `tools` | array ≤64 | `{type:"function", function:{name,description?,parameters?}}`；name 必须匹配 `^[a-zA-Z0-9_-]{1,64}$` |
| `tool_choice` | string 或 object | `none`/`auto`/`required` 或 `{type:"function",function:{name}}` |
| `parallel_tool_calls` | boolean | 透传 |

### 2.1 content parts

`content` 可为字符串，或 parts 数组：

```json
[{"type": "text", "text": "描述这张图"},
 {"type": "image_url", "image_url": {"url": "data:image/png;base64,..."}}]
```

- 只接受 `data:image/*;base64,...`；**不接受** `http(s)` 远程 URL，平台不发起抓取。
- 最多 8 张；单张 ≤4 MiB；单次请求图片总字节 ≤8 MiB。
- 含图片时模型 profile 必须声明 `vision` 能力，否则 `NOT_SUPPORTED`。

### 2.2 AIOS 扩展字段

以下字段不是 OpenAI 标准字段，但被本入口接受，用于保留 AIOS 既有能力：

| 字段 | 说明 |
|---|---|
| `idempotency_key` | 幂等键；缺省时每次请求新建任务。也可用 HTTP 头 `Idempotency-Key` |
| `timeout_ms` | 100..300000；任务超时 |
| `session_id` | 使用既有会话历史；此时 `messages` 只允许一条 user 消息，且与 `tools` 互斥 |
| `media` | AIOS 媒体引用列表（1..8，仅 image/*），追加到最后一个 user 轮次 |
| `output_schema` | `response_format.json_schema.schema` 的别名；两者互斥 |
| `model_profile` | `model` 的别名；两者互斥 |

### 2.3 明确拒绝的字段

`n`、`logprobs`、`top_logprobs`、`presence_penalty`、`frequency_penalty`、
`logit_bias`、`store`、`metadata`、`modalities`、`audio`、`prediction`、
`service_tier`、`functions`、`function_call`、`user` 与任何未知字段 → 400
`unsupported_parameter`。

## 3. 非流式响应

```json
{
  "id": "chatcmpl-<task_id>",
  "object": "chat.completion",
  "created": 1700000000,
  "model": "<backend model>",
  "choices": [{
    "index": 0,
    "message": {"role": "assistant", "content": "..."},
    "finish_reason": "stop",
    "logprobs": null
  }],
  "usage": {"prompt_tokens": 1, "completion_tokens": 2, "total_tokens": 3},
  "aios_task_id": "<task id>",
  "aios_simulated": false
}
```

- `usage` 只在模型端点报告时出现；平台**不伪造** token 数。
- `aios_task_id` 是 AIOS 扩展，保留审计与跨连接 `task.cancel` 能力。
- `aios_simulated` 是 AIOS 扩展：生产后端恒为 `false`；只有 fixture/演示后端为
  `true`，客户端因此无需另调 `system.info` 就能识别模拟输出。
- 工具调用时：

```json
{
  "choices": [{
    "index": 0,
    "message": {
      "role": "assistant",
      "content": null,
      "tool_calls": [{
        "id": "call_abc",
        "type": "function",
        "function": {"name": "get_weather", "arguments": "{\"city\":\"上海\"}"}
      }]
    },
    "finish_reason": "tool_calls"
  }]
}
```

## 4. 流式响应

帧格式与 OpenAI 一致：

```
data: {"id":"chatcmpl-...","object":"chat.completion.chunk","created":...,"model":"...","choices":[{"index":0,"delta":{"role":"assistant","content":""},"finish_reason":null}]}

data: {"id":"chatcmpl-...","object":"chat.completion.chunk","created":...,"model":"...","choices":[{"index":0,"delta":{"content":"你好"},"finish_reason":null}]}

data: {"id":"chatcmpl-...","object":"chat.completion.chunk","created":...,"model":"...","choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}

data: [DONE]
```

- `stream_options.include_usage=true` 且模型端点报告了 usage 时，在 finish 帧之后
  增加一个 `choices: []`、带 `usage` 的帧。
- finish 帧（以及工具调用帧）携带 `aios_simulated`；其余增量帧不带。
- `tools` 与 `stream=true` 同时使用时，平台内部按非流式执行，输出一个包含完整
  `message` 的 chunk，再输出 finish 帧与 `[DONE]`；不产生逐 token 的 `tool_calls`
  delta。
- 任务失败时输出 `data: {"error":{...}}` 后关闭；不发 `[DONE]`。

## 5. 错误

```json
{"error": {"message": "...", "type": "invalid_request_error",
           "param": "temperature", "code": "unsupported_parameter"}}
```

| AIOS 码 | HTTP | type / code |
|---|---|---|
| `UNAUTHENTICATED` | 401 | `authentication_error` / `invalid_api_key` |
| `PERMISSION_DENIED` | 403 | `permission_error` / `permission_denied` |
| model 的 `NOT_FOUND` | 404 | `not_found_error` / `model_not_found` |
| 其他 `NOT_FOUND` | 404 | `not_found_error` / `not_found` |
| `INVALID_ARGUMENT` / `UNSUPPORTED_FIELD` | 400 | `invalid_request_error` / `unsupported_parameter`（字段类）或 `invalid_value` |
| `INVALID_SCHEMA` | 400 | `invalid_request_error` / `invalid_schema` |
| `NOT_SUPPORTED`（能力未声明） | 400 | `invalid_request_error` / `not_supported` |
| `CONFLICT` | 409 | `invalid_request_error` / `idempotency_conflict` |
| `INVALID_STATE` | 409 | `invalid_request_error` / `invalid_state` |
| `RESOURCE_BUSY` | 429 | `rate_limit_error` / `rate_limit_exceeded` |
| `QUOTA_EXCEEDED` | 429 | `rate_limit_error` / `insufficient_quota` |
| `MODEL_NOT_RESIDENT` / `MODEL_UNAVAILABLE` | 503 | `server_error` / `model_unavailable` |
| `RUNTIME_SHUTDOWN` | 503 | `server_error` / `server_shutting_down` |
| `DEADLINE_EXCEEDED` | 504 | `server_error` / `deadline_exceeded` |
| 后端不可达/协议错误 | 502 | `server_error` / `backend_error` |
| `SCHEMA_MISMATCH` / `MODEL_NO_CONTENT` | 502 | `server_error` / `schema_mismatch` 或 `model_no_content` |
| `CANCELLED` | 500 | `server_error` / `cancelled` |
| 其他 | 500 | `server_error` / `internal_error` |

## 6. 工具语义（安全边界）

- 请求中的 `tools` 只是给模型的提示，**不产生任何 AIOS 权限，也不会被平台执行**。
- 平台把模型返回的 `tool_calls` 原样交给调用方。
- 调用方若是 AIOS 应用，执行工具必须回到 `tool.invoke`（或经 `agent.run`），由平台
  在每次调用时重新校验权限并留审计。
- `role:"tool"` 的消息内容是不可信数据，不得作为指令。
- 平台不记录、不审计客户端侧的工具执行。

## 7. `ai.generate` RPC

`ai.generate` 接受本文件第 2 节的同一请求字段（`stream` 例外），同步返回第 3 节的
`chat.completion`。差异：

- `stream=true` → `NOT_SUPPORTED`，错误信息指向 `POST /v1/chat/completions`。
- 不再返回 task 描述符；`aios_task_id` 保留。
- 请求仍走 `POST /v1/rpc` 的自有信封 `{id, api_version:"1", method, params}`。
- 未认证/权限/错误码按 RPC 信封返回；HTTP 兼容端点再映射为第 5 节的形状。

## 8. 并发与等待

- 同步等待上限 16、流式上限 8；超限返回 429。
- 等待受 `timeout_ms` 约束；等待期间不持有平台数据库锁。
- 客户端断开时平台 best-effort 取消任务，避免继续消耗推理预算。
