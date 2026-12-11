# ADR-012: OpenAI 兼容入口与 `ai.generate` 同步化

- **状态**：已接受
- **来源**：SYS-056、SFR-061、SFR-062、SFR-063、SFR-064、SFR-065、SFR-066、NFR-048、NFR-049、NFR-050、NFR-051
- **实现状态**：已实现（2026-10-29）

## 背景

`ai.generate` 是 AIOS 自有 RPC 信封下的异步任务接口：请求 `prompt` +
`idempotency_key`，立即返回 task 描述符，客户端用 `task.get` 轮询、用
`/v1/stream` 取 `task.delta`。OpenAI SDK 只会请求 `POST /v1/chat/completions`。
用户要求「ai.generate 接口修改为与 OpenAI 兼容」，并把验收标准明确为
**OpenAI SDK 仅改 `base_url` 与凭据即可直连**。

## 决策

### 1. 新增 wire 端点，而不是只改 RPC 参数

OpenAI SDK 不认 AIOS 的 `{id, api_version, method, params}` 信封，也不认
`/v1/rpc` 路径。只改 `ai.generate` 的 RPC 参数名，客户端仍然无法直连。因此新增
`POST /v1/chat/completions`，并让 `ai.generate` RPC 复用同一请求/响应形状；两个入口
共享解析、提交与整形实现，避免两套语义漂移。

### 2. `ai.generate` 同步化，但不删除内部 task

公开接口同步返回 `chat.completion`，不再返回 task 描述符。内部仍保留 task：
它是预算、租约、`task.delta`、会话落盘与崩溃恢复的载体，run 引擎也依赖它。
同步只是"提交后等待终态"，不是把模型调用改成阻塞式基础设施。

### 3. 用 `Deferred` 把等待移出平台锁

`Core._dispatch` 在整条调用链上持有 `store.lock`，模型 worker 也需要这把锁。若在
router 里原地等待终态会死锁。因此 router 提交后返回 `Deferred`，由 `Core.dispatch`
在 `_dispatch` 返回、锁释放后解析；解析循环只在短暂读取任务状态时取锁。

### 4. 工具调用返回客户端，平台不执行

OpenAI Chat Completions 的工具语义是客户端执行。AIOS 的工具执行必须走注册资产、
每次调用重校验权限并留审计记录，两者不能混为一谈。因此：

- 请求里的 `tools` 只是模型提示，不产生任何权限；
- 响应里的 `tool_calls` 交给调用方；
- 调用方若是 AIOS 应用，执行必须回到 `tool.invoke`；
- 需要服务端工具循环与审计的场景继续用 `agent.run`。

这样既不静默绕过 AIOS 的权限模型，也不把"客户端执行"伪装成"平台已授权"。

### 5. 图片只接受 data URL

OpenAI 允许 `image_url` 指向公网 URL。AIOS 不接受服务端抓取：那会让模型调用变成
一个 SSRF 与外泄通道，也绕过平台的媒体配额与来源校验。只接受
`data:image/*;base64,...`，并沿用数量与体积上限。

### 6. `prompt` 不保留公开 alias

用户选择直接切换。保留 `prompt` 作为静默别名会让契约出现两种输入形态，且难以在
错误信息里说清"你用的是哪一套"。公开 `ai.generate` 只接受 `messages`；内部 run
层仍用 `prompt`，因为那不是对外接口。

## 备选方案与否决理由

1. **只改 RPC 参数，不新增端点**：OpenAI SDK 仍不能直连，不满足验收；否决。
2. **新增 `/v1/chat/completions` 但保持 RPC 异步**：两套返回形状长期并存，客户端
   需要知道自己在用哪一套；用户明确选择直接切换；否决。
3. **保留 `prompt` alias**：静默双形态，错误与文档都难以封闭；否决。
4. **服务端执行 `tools` 并返回终答**：偏离 OpenAI 客户端执行语义，且会把请求里的
   工具名变成平台权限决策的输入；否决。
5. **接受远程 `image_url`**：引入服务端抓取与 SSRF 面；否决。
6. **用新表记录同步等待**：无必要；等待是内存中的短生命周期，不新增表/列。

## 后果

- 现有 `prompt` + task 调用、四语言 SDK 的 `generate`、示例与相关测试需要迁移；
  这是一次有意的破坏性变更。
- `task.get/cancel/forget` 继续服务 `ai.embed` 与内部 task；`ai.generate` 的
  completion 携带 `aios_task_id`，保留审计与跨连接取消能力。
- 同步与流式入口各自有并发上限；平台不会因为一个慢模型耗尽全部 HTTP 线程。
- 工具执行仍只有一条受审计的路径：`tool.invoke` 或 `agent.run`。
