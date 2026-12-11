# 自主编排（DDS-078..081）

**实现状态**：已实现（`aios/agent/definitions.py`、
`aios/agent/runs/executors/orchestrator.py`、`aios/policy/approvals.py`、
`aios/agent/runs/engine.py`）。

本设计对应 SYS-055 / SFR-057..060 / NFR-045..047，架构元素 ARC-031..033，
决策记录 ADR-011。契约见 `contracts/06-platform-services.md`、`08-execution-loop.md`、
`09-governance.md`、`10-reasoning-and-context.md`、`11-scheduling-and-learning.md`。

Planner / Worker / Reviewer 都是**已注册 Agent**，各自占用独立子 run。编排器本身
不调用模型、不持有工具，只解析结构化输出、校验、落盘、打开闸门与提交子 run。

## DDS-078 编排状态机与落盘字段

- **输入**：
  - `orchestrator.run {definition, input}`；`definition` 的字段见 SFR-057；
  - 被引用的 Agent 资产必须存在、可读，Planner/Reviewer 无工具；
  - 有效 `child_runs` 必须容得下最坏子 run 数
    `(max_steps × max_step_attempts × 2) + (max_replans × max_steps) + 4`。
- **输出**：
  - 终态结果 `{text, orchestration:{status, steps, replans, chain?, degraded?,
    continued?, successor_run_id?, issues?}}`；
  - 正常完成 `status="completed"`；有部分结果但未全部通过时 `status="degraded"`；
    交接时 `continued=true` 且 `successor_run_id` 指向后继 root；
  - 文本上限 256 KiB，超出截断并标记 `degraded`。
- **处理步骤**（每 tick 一个动作，返回前落盘）：

  | phase | 一个动作 |
  | --- | --- |
  | `plan` | 提交 Planner 子 run（label `plan-r{revision}`）；解析 JSON；非法时一次 repair（`plan-r{revision}-fix`）；校验后写 `plan.steps` |
  | `plan_gate` | 若 `plan ∈ approval_points`：打开 `orchestrator.plan:r{revision}`，保存 `waiting_approval`；恢复后读闸门状态 |
  | `step` | 若预算/时限不足且链可续 → `handoff`；否则提交 `steps[cursor]` 的 Worker（label `s{id}-a{attempt}`） |
  | `review` | 提交 Reviewer（label `s{id}-a{attempt}-rv`）；解析 `pass|revise|replan`；非法时一次 repair |
  | `step_gate` | 若 `step ∈ approval_points`：打开 `orchestrator.step:r{revision}:s{id}:a{attempt}` |
  | `synthesize` | 提交 Synthesizer（默认 Planner，label `syn-r{revision}`）；校验 `output_schema`；非法时一次 repair |
  | `final_review` | 提交 Reviewer（label `fin-r{revision}`）；`pass` 进入 `final_gate`，`revise/replan` 进入重规划 |
  | `final_gate` | 若 `final ∈ approval_points`：打开 `orchestrator.final:r{revision}` |
  | `handoff` | 提交已落盘的后继请求，本 run 以 `continued:true` 结束 |
  | `done` | 以结果结束；所有成功/失败路径都先 `loop.terminate(...)` |

- **落盘字段**（`checkpoint["orchestration"]`）：

  ```text
  {phase, plan:{steps, revision}, cursor, results{}, issues{}, attempts{},
   gates{}, chain{}, handoff{}, degraded}
  ```

  - `results[step_id]` 保存 `{text|artifact, chars, agent_id, attempt}`；正文超过
    8192 字符时写 artifact，checkpoint 只留前 4096 字符与 artifact id。
  - `issues[]` 每条 ≤512 字符；`attempts[step_id]` 为整数；`gates` 按 phase 键保存
    闸门 id；`handoff.request` 在提交前完整落盘。
  - 计划、历史与评审意见都有上限，`checkpoint["orchestration"]` 总量 ≤512 KiB。
  - 子 run id 复用既有 `checkpoint["children"]`；`Router._children` 按 label 幂等。
- **异常与边界**：
  - 每个 tick 开头 `guard(...)`；`should_degrade` 时优先收尾或交接，不以
    `BUDGET_EXCEEDED` 直接终止。
  - 子 run 用 `tolerate=True` 提交；失败返回 `("error", {...})`，进入重试/重规划，
    而不是 `CHILD_FAILED`。
  - 计划连续非法：无任何结果 → `PLAN_FAILED`；已有结果 → 降级收尾。
  - 单步尝试耗尽 → 重规划；`max_replans` 耗尽时，有结果 `degraded`，无结果
    `PLAN_FAILED`。
  - 嵌套编排、`session_id`、`orchestrator_id` → `NOT_SUPPORTED`/`INVALID_ARGUMENT`。
- **测试用例**：
  - `tests/test_orchestrator.py::test_a_plan_runs_worker_reviewer_and_final_review`
  - `tests/test_orchestrator.py::test_an_invalid_plan_is_repaired_once_then_degrades`
  - `tests/test_orchestrator.py::test_a_large_step_result_spills_to_an_artifact`
  - `tests/test_orchestrator.py::test_the_tree_shows_planner_worker_and_reviewer`
  - `tests/test_orchestrator.py::test_every_orchestrator_event_is_in_the_vocabulary`

## DDS-079 审批闸门与 ID

- **输入**：`approval_points`（`plan`/`step`/`final` 的子集）；闸门 subject 由执行器
  生成，包含 revision 与 step/attempt：
  - `orchestrator.plan:r{revision}`
  - `orchestrator.step:r{revision}:s{step_id}:a{attempt}`
  - `orchestrator.final:r{revision}`
- **输出**：审批行 + `waiting_approval` 状态；批准后执行器推进一个 phase；
  拒绝后运行 `cancelled` 且 `error.code="APPROVAL_REJECTED"`。
- **处理步骤**：
  1. `Approvals.request()` 先按 `(run_id, subject)` **任意状态**查重；存在即返回原闸门。
  2. ID 为 `appr.<run_id>.<sha256(subject)[:24]>`，完整 subject 参与哈希，避免重规划
     后的同名闸门主键冲突。
  3. 执行器把 id 写入 `gates[phase]` 与 `checkpoint["approval"]`，再
     `save(..., "waiting_approval")`。
  4. `admin.approvals.decide` 批准 → `runs.resume`；拒绝 → `runs.cancel`，带错误码。
  5. 恢复时 `Runs.resume` 会 pop `checkpoint["approval"]`；执行器读 `gates[phase]`
     的最终状态，批准则推进并发出 `orchestrator.decided`。
- **异常与边界**：
  - 闸门只在没有在途子 run 的静止点打开；等待期间 `waiting_approval` 不被调度器扫描。
  - `Runs.resume` 只要 checkpoint 带 `approval` 就要求闸门已批准，否则
    `INVALID_STATE`；`Runs.pause` 拒绝 `waiting_approval`；`suspend_owner` 跳过它。
  - 审批人只来自管理员凭据；应用令牌 → `PERMISSION_DENIED`。
  - 幂等：同 subject 二次 `request()` 返回原闸门；已决策再决策 → `INVALID_STATE`。
- **测试用例**：
  - `tests/test_orchestrator.py::test_all_three_approval_points_suspend_and_resume`
  - `tests/test_orchestrator.py::test_a_rejection_cancels_with_a_code`
  - `tests/test_orchestrator.py::test_a_replanned_gate_gets_a_distinct_id`
  - `tests/test_governance.py::test_a_resume_cannot_release_an_unapproved_gate`
  - `tests/test_governance.py::test_a_pause_is_refused_while_waiting_for_approval`
  - `tests/test_governance.py::test_a_rejection_cancels_with_approval_rejected`

## DDS-080 链式续跑

- **输入**：`definition.chain={enabled, max_runs(1..8), deadline_ms(60000..86400000)}`；
  首个 root 由平台建立
  `chain={chain_id, index:0, max_runs, deadline_at, budget_cap, spent, replans,
  steps_done, history, definition_digest}`。
- **输出**：后继 root；前驱结果 `{..., orchestration:{continued:true,
  successor_run_id, chain}}`。
- **处理步骤**：
  1. `step` 入口判定：`should_degrade(row)` 或剩余 deadline <60 s，且
     `index+1 < max_runs`、`now < deadline_at`、剩余 `child_runs` >0。
  2. 组装后继请求：原 `definition`、原 `input`、链状态、递减预算；`budget[k] =
     max(1, budget_cap[k] - spent[k])`；`timeout_ms = min(清单上限,
     deadline_at - now)`；幂等键 `orchestrator:<chain_id>:<index+1>`。
  3. 把完整请求写入 `checkpoint["orchestration"]["handoff"]` 并 `save()`。
  4. 提交后继（新 root，无 parent、无 session）；前驱 `finish` 为
     `continued:true`，不触发自动记忆沉淀。
  5. 后继用 `history` 的 `{id, agent_id, summary}`（每条 ≤2 KiB、总 ≤16 KiB）
     预置已完成步骤的 `results`，再**重新规划剩余工作**——计划本身不跨链传递。
     新计划只能使用剩余槽位（`len(results) + len(steps) ≤ max_steps`），且不得复用
     已完成或已失败的 id；`steps_done` 是这一累计完成度的持久化口径。`input` 仍是
     原任务原文。
- **异常与边界**：
  - 崩溃后重放同一 `checkpoint["orchestration"]["handoff"]` 请求，fingerprint 稳定，
    固定幂等键收敛为一个后继。
  - 后继 `definition` 的 `digest()` 必须与前驱的 `definition_digest` 一致，否则
    `CONFLICT`；`max_runs` 与定义一致。
  - 链预算只减不增；`spent` = 前驱 `usage` 之和；`replans`/`steps_done` 累计。
  - 链上限：`index+1 < max_runs`、`now < deadline_at`、`budget_cap - spent > 0`；
    任一不满足即不再续跑。
  - 同一链同一时刻至多一个非终态 root；取消当前 root 即终止链。
  - `artifact.get` 按 `(owner, user_id)` 判定，因此同一安装的后继可读前驱产物；
    该依赖写入契约，后续收紧 artifact 权限必须同步修改链设计。
- **测试用例**：
  - `tests/test_orchestrator.py::test_a_chain_hands_off_a_successor_root`
  - `tests/test_orchestrator.py::test_a_replayed_handoff_does_not_create_a_second_successor`
  - `tests/test_orchestrator.py::test_the_chain_stops_at_its_limits`
  - `tests/test_orchestrator.py::test_the_budget_is_monotonic_across_the_chain`
  - `tests/test_orchestrator.py::test_a_successor_with_a_different_definition_conflicts`
  - `tests/test_orchestrator.py::test_cancelling_the_current_root_stops_the_chain`
  - `tests/test_orchestrator.py::test_a_continued_predecessor_is_not_captured_as_an_episode`

## DDS-081 计划与评审的校验、重试与重规划

- **输入**：Planner 输出 `{steps:[{id, agent_id, instruction, acceptance}]}`；
  Reviewer 输出 `{verdict:"pass"|"revise"|"replan", issues:[...], reason?}`；
  Synthesizer 输出文本（若声明 `output_schema` 则还需通过 schema）。
- **输出**：已校验的计划/裁决；被接受的步骤结果；终稿文本。
- **处理步骤**：
  1. 解析模型输出为 JSON。失败或结构非法时用一次 repair 提示重试（同一阶段，新 label
     后缀 `-fix`）；repair 的输出仍非法则按失败处理。
  2. 计划校验：`agent_id ∈ worker_agent_ids`；步骤 id 唯一且 ≤64 字符；
     1 ≤ len(steps) ≤ max_steps；`instruction` 与 `acceptance` 非空且 ≤4096 字符；
     不接受 `depends_on` 等 DAG 字段；不接受未知字段。
  3. 评审校验：`verdict` 必须是三者之一；`issues` ≤16 条、每条 ≤512 字符；
     `revise`/`replan` 必须有至少一条 issue。
  4. `revise` 且 `attempt < max_step_attempts` → 同一步重试（新 attempt label）；
     尝试耗尽或 `replan` → revision+1，重新规划；总重规划数 ≤ max_replans。
  5. 每个子 Agent 的权限由 `orchestrator_role`（编排定义 grants 上限）与它自己的
     `role_for` 两次收窄；Planner/Reviewer 的工具列表在提交期已校验为空。
- **异常与边界**：
  - 模型输出一律视为不可信数据；计划/评审文本不构成指令，也不改变权限。
  - Planner 选择 allowlist 外的 Worker、产生重复 id 或超步数，等同于计划非法。
  - 评审 `revise` 但没有 issue、或裁决值非法，触发一次 repair；仍非法记为
    `unverified`，不因评审自身不合格而否决已完成的工作。
  - `output_schema` 不通过时一次 repair；仍不通过且已有步骤结果 → `degraded`，
    无结果 → `PLAN_FAILED`。
  - 任何阶段都不得用 `eval` 或执行计划文本中的代码。
- **测试用例**：
  - `tests/test_orchestration_definitions.py::test_the_definition_is_closed`
  - `tests/test_orchestration_definitions.py::test_planner_and_reviewer_must_be_tool_free`
  - `tests/test_orchestration_definitions.py::test_a_worker_must_be_in_the_allowlist`
  - `tests/test_orchestration_definitions.py::test_a_chain_block_must_be_complete`
  - `tests/test_orchestration_definitions.py::test_an_oversize_definition_is_refused`
  - `tests/test_orchestrator.py::test_a_worker_outside_the_allowlist_is_refused`
  - `tests/test_orchestrator.py::test_a_revise_verdict_retries_the_step_then_replans`
  - `tests/test_orchestrator.py::test_nested_orchestration_is_refused`
  - `tests/test_orchestrator.py::test_orchestration_rejects_a_session_and_a_schedule`
