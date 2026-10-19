

---

# ADR-010: agent 的知识库工具复用 run 型检索，而不是新增同步 RPC

- **状态**：已接受
- **来源**：SYS-016、SYS-017、ARC-017

## 背景

`rag.retrieve` / `knowledge.retrieve` 是 run 型方法（`bus.py:199` 直接 `runs.submit`）。
把它们登记进 `PLATFORM_TOOLS` 之后，`step_tool` 会把 `_app_call` 的返回值原样交给模型，
也就是 `{"state": "queued", "result": null}`——模型拿不到任何检索结果。

## 决策

复用现有的 run 型检索，并在 `step_tool` 增加一条 `pending.source == "run"` 的等待分支，
与既有的 `network.request` 分支（`tool.py:112-115` 提交 + `:85-90` 等待）同构。

不新增同步检索 RPC。

## 备选方案与否决理由

1. **新增同步 `knowledge.search`**
   更省（每次检索省掉一个 run 行、一组事件与一次 child_runs 计费），但：
   - 会新增一条对外契约方法，需要 SYS/SFR/ARC/DDS 与契约同步，代价更大；
   - 只能做 BM25，丢掉 hybrid 的向量召回；
   - 丢掉 `runs.get` 里现成的 `refs_valid` 源失效判定，agent 会拿着已撤销的证据作答。
   否决。

2. **让 agent 改用 `capability.invoke` 调一个已注册的 workflow**
   不改平台代码即可用，但每个应用要自己写一遍 DAG，且 agent 无法从工具返回值里看到证据。
   否决（可作为绕过手段保留）。

3. **把 `rag.answer` 也暴露为工具**
   否决：该方法内部已经会调一次模型，agent 若再调用它，等于在一步里发起两次模型调用，
   且 agent 自己看不到证据原文，只能被动接受一个被生成过的答案。
   **RAG 对 agent 的正确形态是「取回片段交给 agent 自己读」**，因此只暴露 `rag.retrieve`。

## 后果

- 每次检索多一个子 run 的存储与事件开销，这是可接受的：它换来了与 workflow 路径
  完全一致的结果形状、权限判定与源失效语义。
- `step_tool` 多一个 pending 分支，等待逻辑与 `network.request` 同构，没有引入新机制。
