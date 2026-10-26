# Agent 运行时能力补足（DDS-061..066）

本批对应需求 SYS-042..047 / SFR-040..045 / NFR-033..037，契约见
`contracts/06-platform-services.md`、`contracts/08-execution-loop.md`、
`contracts/10-reasoning-and-context.md`。P2（结果卡片、MCP OAuth/sampling/elicitation、
动态 Team、具体生态工具、向量记忆检索、容器/cgroup 沙箱）明确不在本批。

## DDS-061 运行内消息单元压缩

- **决策**：在 Agent 层新增 `aios/agent/context.py`，只压缩 run 的
  `checkpoint["messages"]`，不改写 session transcript。
- **单元划分**：assistant `tool_calls` 与匹配的 `tool` 结果粘成一个单元；
  孤立 tool 单元 pinned。丢弃顺序为最老无引用 → 有引用 → 新近非末尾；
  system/summary/untrusted、最后用户目标、pending call、最后单元 pinned。
- **占位**：一条 user 消息携带 `compacted_turns`、refs（≤64）、artifact id（≤16）
  与被移除工具名（≤32）；旧占位被替换，保证上下文至多一条占位。
- **阈值**：`0.4 × 1 MiB`；Plan 的 `tail` 用 `COMPACT_AT - base_bytes` 作为剩余预算。
- **替代方案**：按 token 计数需要模型 tokenizer；按消息条数不能约束 1 MiB 字节上限。
  以 JSON 字节数为准与既有 `CONTEXT_BUDGET` 同源。
- **测试**：`tests/test_agent_context.py`。

## DDS-062 Plan-and-Execute 父运行状态机

- **决策**：plan 是父 Agent run 内的 `checkpoint["plan"]` 状态机，不新增 run kind，
  也不把 step 变成子 Agent；step 内工具调用仍走 `Router._children`。
- **阶段**：`plan → execute → synthesize → reflect → done`；失败或 revise 回到 `plan`
  （`max_replan`），planner 连续非法且无结果时回退 ReAct。
- **恢复**：每个 tick 一个动作；`active` 在模型调用前落盘；label 含
  `phase/revision/step/attempt` 或 turn 号，恢复时复用，子 run 幂等键稳定。
- **预算**：`turn_limit = min(32, max(max_steps, max_plan_steps + 4 + 2*(replan+reflect)))`；
  低余量且有结果时提前合成并标 `degraded`。
- **替代方案**：新增 `plan` run kind 需要新的 catalog/权限/预算路径，且 step 失败会变成
  `CHILD_FAILED` 而不是可重规划的数据。
- **测试**：`tests/test_agent_plan_execute.py`。

## DDS-063 自动记忆沉淀

- **决策**：`Runs.finish` 在终态落库后调用 `Memory.capture_run`，与 learning 一样 advisory；
  只处理成功的根 run，`memory_extract`/`evaluation` 除外。
- **episode**：同步写 `episode:<root_id>`，`provenance=[]`；已存在即跳过。
- **extract**：提交**独立根 run**（固定 idempotency key `memory-extract:<root_id>`），
  因为终态父 run 不能再为 child 记账；候选经 `commit=true` 用确定性 key 写入。
- **边界**：内容 ≤16 KiB；候选 ≤16/次；自动 key ≤512；逐候选隔离失败。
- **替代方案**：child run 会在父 run 终态后被预算/生命周期拒绝；同步调用模型会让
  已完成运行承担新的失败面。
- **测试**：`tests/test_memory_consolidation.py`。

## DDS-064 进程级代码沙箱

- **决策**：`builtin.code.execute` 是唯一入口，权限 `tool.invoke` + `code.execute`，
  side_effect=write；实现位于 `aios/services/isolate/`，不出现在 RPC catalog。
- **执行**：`python -I -S code_worker.py`，临时 cwd；环境白名单；
  rlimit CPU/AS/FSIZE/NOFILE/CORE；stdout/stderr 各 1 MiB；audit hook 拒绝进程/socket/
  ctypes/SQLite；父进程持 Popen，超时/取消 killpg。
- **取消**：`Runs.start_external` 线程池 + `Runs.cancelled` 谓词，不占 scheduler tick。
- **边界**：进程级隔离不是容器；macOS 无特权网络命名空间，生产需 systemd/容器。
- **替代方案**：工作流内 `eval` 被 AGENTS.md 明令禁止；容器依赖不在本批范围内。
- **测试**：`tests/test_code_sandbox.py`。

## DDS-065 Run 级 SSE

- **决策**：复用 `run.events`（同一可见性、redaction、cursor）作为唯一事件源；
  `Runs.events` 增加 `first/last`，流据此判断保留窗口是否截断。
- **帧序**：`run` 逐事件 → 终态前补扫 → `done`（完整 `run.get` 视图）；
  截断先发一次 `lagged`；15s 无事件发 `beat`。
- **准入**：发 200 前调用 `run.get` 校验所有权；HTTP Server 用 4 槽 semaphore，
  防止长连接占满普通 RPC 槽。
- **替代方案**：独立事件表/第二条推送管线会与轮询产生可见性差异。
- **测试**：`tests/test_stream_run.py`。

## DDS-066 只读工具批次

- **决策**：`_children` 先提交整批再轮询；`_batch_size` 用 `Tools.prepare` 预检，
  只有全部为 tool 且 `read/none` 才批量（≤4），否则 batch=1。
- **顺序**：子 run 按模型调用顺序创建、按同一顺序回收并追加 tool 消息；
  写/未知副作用/skill/workflow 保持串行。
- **容错**：React 保持子 run 失败即 `CHILD_FAILED`；Plan step 用 `tolerate=True`
  把失败作为工具错误数据回灌，供 replan 使用。
- **替代方案**：无条件并行会让两个写在同一条时间线上乱序，违反副作用顺序。
- **测试**：`tests/test_agent_parallel_tools.py`。
