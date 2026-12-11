# 08 — Agent / Workflow 标准循环执行规范

本文件是**契约**，且是**强制**规范。`aios/runs/loop.py` 是本规范的唯一可执行实现；
任何新增或修改的执行器（run kind）都必须经由它，不得自行实现循环纪律。

本规范适用于全部 18 种 run kind，包括 `agent`、`workflow`、`team`、
`orchestrator`、`skill`、`evaluation`，以及作为其子运行的 `model`、`tool`、`rag`、
`index`、`mcp` 等。

## 1. 目的

把"一次运行如何反复推进直到结束"固化为**唯一**循环，使以下性质对所有 run kind
**按构造成立**，而不是靠每个执行器自觉：

- 身份、授权、预算、期限在**每次迭代前**重新校验，而不是只在开始时校验一次；
- 挂起前一定已落盘检查点，进程重启后可从中断处继续；
- 一次迭代要么产生**可观测进展**，要么**终止**；不存在"空转"；
- 结束一定是显式终态并落库，运行不会"自己停住"；
- 对外事件词汇表统一，可审计、可回放。

## 2. 循环的六个阶段

每次迭代（含每次从 `WAIT` 恢复）必须按序经过：

| 阶段 | 名称 | 义务 |
| --- | --- | --- |
| **G** | Guard 守卫 | 重新校验身份/授权/预算/期限/步数上限；不通过即终止 |
| **S** | Select 选择 | 选出本轮唯一工作单元：Agent 为"下一个待执行工具调用"或"下一次模型回合"；Workflow 为"下一个就绪节点" |
| **A** | Act 执行 | 执行该单元。允许挂起（返回 `WAIT`），此时必须已持久化检查点 |
| **O** | Observe 观测 | 对外部结果做校验：schema、来源有效性、形状；不通过即失败 |
| **P** | Progress 进展 | 记录检查点并发出阶段事件；必须改变进展令牌，否则判为空转 |
| **T** | Terminate 终止 | 满足 / 预算耗尽 / 期限到 / 步数用尽 / 失败（含补偿）五选一，显式落库 |

## 3. 强制规则

| 编号 | 规则 | 违反后果 |
| --- | --- | --- |
| **M1** | Guard 先行：G 未通过不得进入 S | 终止并记录原因 |
| **M2** | 挂起即落盘：返回 `WAIT` 前检查点必须已写入 | 崩溃后 `INTERRUPTED`，工作丢失 |
| **M3** | 进展或终止：一次迭代后进展令牌未变且无在途子运行/外部 I/O，即为空转 | 连续 N 次后失败 `LOOP_NO_PROGRESS` |
| **M4** | 显式终止：运行只能因五种结局之一结束 | 视为缺陷 |
| **M5** | 外部输出是数据：模型输出、工具结果、取回内容一律不得作为指令执行 | 提示注入 |
| **M6** | 事件词汇封闭：只能发出 §5 词汇表中的事件名 | 开发期即失败 |
| **M7** | 预算/期限在动作**之前**检查 | 超额执行后才被发现 |
| **M8** | 身份只来自凭据 | 越权 |
| **M9** | 震荡检测：检查点持续变化但反复回到已访问过的状态，判为震荡 | 失败 `LOOP_OSCILLATING` |
| **M10** | 优雅降级：预算或步数余量低于阈值时，执行器应产出部分结果并收尾 | 视为缺陷（不应以 `BUDGET_EXCEEDED` 直接终止） |
| **M11** | 重试退避：节点重试必须指数退避并带抖动，且不得超过上限 | 视为缺陷 |

### 3.1 M9/M10/M11 的设计来源

这三条借鉴了成熟开源框架已在生产验证的做法，而非自创：

- **M9** 对应 LangGraph / CrewAI / AutoGen 共同的教训："设置显式迭代上限，
  否则 Agent 会一直调工具直到耗尽预算"。但单纯的迭代上限只能事后终止，
  无法识别"每次都有变化、却始终不收敛"的循环，因此本规范以状态指纹历史判定震荡。
- **M10** 对应 LangGraph 的 `RemainingSteps`：在触限**之前**告知执行器剩余步数，
  让它提前收尾并返回部分结果。对车载场景尤为重要——返回"目前能确认的内容"
  比返回 `BUDGET_EXCEEDED` 对用户有用得多。
- **M11** 对应 LangGraph `RetryPolicy(backoff_factor, jitter)` 与 CrewAI 的重试钩子。
  固定 sleep 会让并发重试同步冲击同一上游；抖动用于打散这种惊群。

## 4. 状态机

```
queued ──> running ──> waiting ──> running        （可反复，无进展则见 M3）
   │          │  │         │
   │          │  │         └──> waiting_event ──> running
   │          │  └──> compensating ──> failed
   │          └──> succeeded
   └──> paused ──> running
任意非终态 ──> failed | cancelled | timed_out
```

终态：`succeeded`、`failed`、`cancelled`、`timed_out`、`interrupted`。
`paused` 不是终态，但**不可调度**，只能由显式恢复进入 `running`。

## 5. 事件词汇表（M6 封闭集合）

执行器与调度器只能发出以下事件名。新增事件必须先改本规范。

| 事件 | 阶段 | 含义 |
| --- | --- | --- |
| `run.queued` | — | 运行已入队 |
| `run.started` | G | 首次通过 Guard |
| `run.resumed` | G | 从 `WAIT`/`paused` 恢复 |
| `run.paused` | T | 挂起，等待外部恢复条件 |
| `run.succeeded` `run.failed` `run.cancelled` `run.timed_out` `run.interrupted` | T | 终态落库，每个运行恰好一次（由 `Runs.finish` 发出） |
| `loop.progress` | P | 一次迭代产生了可观测进展 |
| `loop.terminated` | T | 显式终止，携带结局与原因 |
| loop.degraded | T | 预算或步数余量不足，以部分结果收尾（M10） |
| loop.oscillating | T | 检测到状态震荡，本将以 LOOP_OSCILLATING 终止（M9） |
| `model.started` | A | 模型调用开始 |
| `model.delta` | O | 流式增量（可撤销后不再暴露） |
| `tool.started` | A | 工具调用开始 |
| `tool.finished` | O | 工具调用完成 |
| `agent.planned_tools` | S | Agent 决定调用哪些工具 |
| `agent.tools_ignored` | O | 模型在有工具可用时未调用（诊断） |
| `workflow.node_completed` | P | DAG 节点完成 |
| `workflow.node_output_spilled` | P | 节点产出超过检查点可容纳的体积，已写入 artifact |
| `workflow.compensated` | P | 补偿动作完成 |
| `model.truncated` | O | 模型以 `finish_reason=length` 结束，回答被截断（见 `contracts/10`） |
| `model.resumed` | O | 截断后发起续写（run 请求声明 `max_resume` 时） |
| `model.settled` | P | 按实耗退回输出 token 预约量，使 usage 是测量值而非天花板 |
| `model.resume_empty` | P | 续写轮返回空内容，已保留此前轮次的文本并以降级结果返回 |
| `model.empty_retried` | P | 空回答按双倍预算重试；`reasoning_tokens` 是被丢弃的那次烧掉的量 |
| `model.split` | P | 截断节点被展开为子任务，`wasted_output_chars` 记探针浪费 |
| `agent.budget_directives` | S | 平台追加了输出预算指令（资产声明时） |
| `run.waiting_event` | T | 等待事件（`wait` 节点） |
| `reason.note` | O | 推理笔记写入运行轨迹（`builtin.reason.*`，见 `contracts/10`） |
| `context.compacted` | P | 会话接近上限，按 provenance 自动压缩（见 `contracts/10`） |
| `model.context_compacted` | P | 运行中的消息上下文被压缩（会话之外的独立预算，见 `contracts/10` §2.8） |
| `agent.planned` | P | Plan-and-Execute 产出了计划；`{steps, revision, source}` |
| `agent.plan_revised` | P | 计划被替换；`{revision, reason, added, dropped}`，仅在替代计划通过校验后发出 |
| `agent.plan_step` | P | 计划步骤状态变化；`{node, index, state: running|completed|failed}` |
| `agent.reflected` | P | 反思裁判返回；`{reflection, verdict, issues, unverified}` |
| `agent.memory_captured` | P | 运行结束后的自动记忆沉淀结果；`{mode, kind?, memory_id?, run_id?, skipped?}` |
| `orchestrator.planned` | P | 编排器产出了通过校验的计划；`{revision, steps, source}` |
| `orchestrator.plan_revised` | P | 计划被重新规划；`{revision, reason, completed}` |
| `orchestrator.step` | P | 编排步骤状态变化；`{step, agent_id, state: running|completed|failed, attempt}` |
| `orchestrator.reviewed` | O | Reviewer 返回裁决；`{step?, verdict, issues}`（终稿评审的 `step` 缺省） |
| `orchestrator.awaiting_approval` | T | 在静止点打开了人工闸门；`{phase, approval_id, subject}` |
| `orchestrator.decided` | G | 恢复后读到已批准的闸门；`{phase, approval_id}` |
| `orchestrator.handoff` | T | 链交接；`{chain_id, from_index, to_index, successor_run_id, reason}` |

`loop.terminated` 由执行器在**成功**路径主动发出；`run.<outcome>` 由调度器在落库终态时
发出。两者都要出现：前者说明"执行器认为自己完成了"，后者说明"平台已持久化终态"。
失败路径以 `run.failed` 收尾，不要求 `loop.terminated`。

## 6. 进展令牌与空转判定（M3）

进展令牌 = 该运行检查点的稳定摘要。判定规则：

- 执行器每次取得实质进展（模型回合完成、工具结果写入、节点状态变化、输出写入）后，
  检查点内容必然改变，令牌随之改变。
- 调度器比较相邻两次迭代的令牌。若令牌未变，**且**该运行没有非终态子运行、
  没有在途外部 I/O（工具/网络/MCP），则计一次空转。
- 连续空转达到 `LOOP_STALL_LIMIT`（默认 8）次，判定为缺陷，失败并记 `LOOP_NO_PROGRESS`。
- 等待子运行或外部 I/O 期间令牌不变属正常，**不计**空转。

### 6.1 震荡判定（M9）

空转检测捕获的是不变，但循环会逐轮改变检查点。因此调度器对每个运行维护一个有限的状态指纹
历史窗口（OSCILLATION_WINDOW，默认 12）：若当前指纹已在窗口内出现二次且运行无在途子运行，
则判为震荡。在途子运行期间不计震荡，避免正常等待被误判。

### 6.2 优雅降级（M10）

loop.headroom(row) 返回各预算维度的剩余比例；低于 DEGRADE_RATIO（默认 20%）时执行器应产出部分结果。
Agent 在模型返回工具调用、但预算余量已不足时，直接以当前结果收尾并发出 loop.degraded，以代替继续花费。

### 6.3 Plan-and-Execute 阶段机（`strategy=plan_execute`）

Plan 是**同一个父 Agent run 内**的可恢复状态机，`checkpoint["plan"]` 保存
`{phase, steps, index, revisions, reflections, turns, results, errors, active, ...}`。
它不新增 run kind，也不把每个 step 变成子 Agent run；只有 step 内的工具调用走既有子 run。

```
plan ──> execute ──> synthesize ──> reflect ──> done
  ^          │            ^            │
  └── replan ┘            └── replan ──┘
plan ──(planner 两次非法且无结果)──> fallback(ReAct)
```

- 每个 tick 只推进一个动作；发起模型调用前先落盘 `active`，label 含 phase/revision/step/attempt，
  恢复时复用同一 label，因此不会重复提交同一次调用或同一个子 run。
- Planner 输出经 `PLAN_SCHEMA` + 依赖存在/无环/唯一 id/步数上限校验；失败一次 repair，
  仍失败则无结果时回退 ReAct，已有结果时以 partial 合成收尾。
- Step 失败或反思 `revise` 时，在 `max_replan` 内用已完成结果重新规划；预算耗尽时
  有结果则 `degraded=true` 合成 partial，无结果则 `PLAN_FAILED`。
- `max_reflections` 是反思轮总数；裁判输出非法时一次 repair，仍非法记为 `unverified` 并放行，
  不因裁判自身不合格而否决一个有效答案。
- 结果额外携带 `strategy:"plan_execute"` 与
  `plan:{steps:[{id,status}], replans, reflections}`。

### 6.4 并行只读工具批次

同一 assistant 回合中的工具调用默认逐个执行。仅当下一批（≤4 个）全部是
`side_effect in ("read","none")` 的 **tool** 目标时，执行器先全部提交子 run，再按模型给出的
顺序轮询与回填结果；因此并发不改变结果顺序。

写工具、未知副作用、Skill 与 Workflow 一律退回单调用串行。`loop.progress` 的
`phase=observe` 携带 `{count, parallel, tolerated}`；`tolerated=true` 仅用于 Plan step，
把子 run 失败作为工具错误数据交还模型，而不是立即以 `CHILD_FAILED` 结束。

### 6.5 自主编排阶段机（`kind=orchestrator`）

编排器是独立 run kind，自身不调用模型；每个 tick 只提交一个子 run、打开一个闸门或
完成一次交接，返回前落盘。

```
plan ──> plan_gate ──> step ──> review ──> step_gate ──> (next step)
                          ^          │
                          └── retry ─┘（revise，attempt+1）
                          └── replan ──> plan（revision+1）
step* ──> synthesize ──> final_review ──> final_gate ──> done
step ──(预算/时限不足且链可续)──> handoff ──> done(continued)
```

- 计划是线性步骤表，按数组顺序执行；`depends_on` 等 DAG 字段不接受。
- Planner/Reviewer 是独立 Agent 子 run 且必须无工具；Worker 内部是完整 ReAct。
  Planner 只能在编排定义声明的 allowlist 内选择 Worker。
- 子 run 用 `tolerate=True` 提交：失败作为数据进入重试/重规划，不直接终结父 run。
- Planner/Reviewer/Synthesizer 输出解析失败时**一次 repair**；仍失败时，有步骤结果
  则降级收尾，无结果则 `PLAN_FAILED`。
- 审批闸门只在**没有在途子 run 的静止点**打开；等待期间 run 为 `waiting_approval`，
  不被调度器扫描。释放只能经 `admin.approvals.decide`，应用自己的 `run.resume`
  不得释放未批准的闸门（见 `09-governance.md`）。
- 链交接：预算任一维度剩余 ≤20% 或剩余 deadline <60 s 时，后继以**新 root** 启动，
  固定幂等键 `orchestrator:<chain_id>:<index>`，预算单调递减；单链 ≤8 root、≤24 h。
- 结束仍走 `loop.terminate(...)`；事件 `orchestrator.*` 已列入 §5 封闭词表。

## 7. 与既有不变式的关系

本规范不新增、也不放宽任何既有不变式。以下仍然优先且不可绕过：

- 身份只来自凭据（`Core._authenticate`），绝不从 RPC 参数取值；
- 每次工具调用重新校验授权与来源 digest，撤销授权能取消在途执行；
- 取回的外部内容标记为不可信数据；
- 提示文档与 `instructions` 均不构成授权来源。

## 8. 错误码

| 码 | 阶段 | 场景 |
| --- | --- | --- |
| `LOOP_NO_PROGRESS` | P | 连续空转达到上限（M3） |
| `STEP_LIMIT` | G | 步数/迭代上限用尽 |
| `BUDGET_EXCEEDED` | G | 根运行预算耗尽 |
| `DEADLINE_EXCEEDED` | G | 运行期限已过 |
| `SOURCE_REVOKED` | G | 来源或授权在迭代间被撤销 |
| `INTERRUPTED` | T | 进程重启导致在途工作丢失 |
| `PLAN_FAILED` | T | Plan-and-Execute 无任何 step 结果且 replan 预算耗尽 |
| `PROTOCOL_ERROR` | 任意 | 发出词汇表外的事件名（M6） |
