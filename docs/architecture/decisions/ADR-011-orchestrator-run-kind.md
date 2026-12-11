# ADR-011: 自主编排是独立 run kind，后继是新 root

- **状态**：已接受
- **来源**：SYS-055、SFR-057、SFR-059、SFR-060、ARC-031、ARC-032、ARC-033
- **实现状态**：已实现（审批、定义/入口、执行器与链续跑、四语言 SDK 投影与示例）。

## 背景

AIOS 已有两条 Agent 推理路径：`strategy=react` 的逐步工具循环，以及
`strategy=plan_execute` 的单 run 内 Plan-and-Execute（含终答级反思）。Team 提供
静态角色 DAG，但没有"对每一步的产出做独立评审、失败重试或重规划"的语义，也没有
跨越单 run 时限持续工作的机制。

目标形态是融合多种模式：

- Planner 出大纲；
- 每个步骤由独立 Worker 用完整 ReAct 执行；
- Reviewer 对每一步与终稿做反思，`revise` 重试、`replan` 重新规划；
- 最外层是自主循环，带总预算、总时限与人工审批点。

## 决策

### 1. 新增 run kind `orchestrator`，而不是新 strategy

`plan_execute` 是同一父 run 内的提示词阶段，Planner/Critic 与执行者共享同一份
authority、同一份消息上下文与同一个 run 生命周期。本需求要求角色是**独立注册的
Agent 资产**：

- 每个角色有自己的定义、模型档案、工具与权限收窄；
- Worker 的 ReAct 轨迹属于它自己的 run，不污染父上下文；
- Reviewer 失败只影响当前步骤，可以作为数据处理，而不是让父 run 直接失败。

这些都要求角色占用独立 run。新增 strategy 会把四类角色重新塞回一个 run，等于放弃
"独立 Agent"这一约束。

### 2. 不用 schedule 驱动持续运行

`schedule.create` 是"周期性替应用发起一次全新的 `run.submit`"，每次发生都是一条新链，
与前驱没有任何共享状态；它还要求目标 kind 的权限在创建时静态可判定。自主循环需要
**在预算/时限耗尽前把未完成的步骤交给后继**，并携带 `steps_done`、已花的预算与步骤
历史。这是状态交接，不是定时器。因此本批不把 `orchestrator` 暴露给 schedule。

### 3. 后继是新 root，不是 child

child run 由 `Runs.submit(parent=row)` 创建，受到三项硬约束：

- deadline 被钳制为 `min(父 deadline, now+timeout)`，跨不过前驱的时限；
- 幂等键由父 run 的 id/generation 派生，无法表达"同一逻辑链的第 N 节"；
- 终态父 run 不能再为其提交 child。

后继必须能活过前驱的 deadline、使用固定幂等键避免崩溃重放产生重复，并在前驱结束
之后才被调度。因此它是新 root，通过请求里的 `chain` 字段与前驱建立逻辑关系。前驱
在提交后继的同一 tick 内以 `succeeded + continued:true` 结束，随后调度器才可能拾取
后继，所以一条链在同一时刻至多一个非终态 root；取消当前 root 即停止整条链。

### 4. Planner 与 Reviewer 必须无工具

Planner 只产出计划，Reviewer 只产出裁决。若允许它们声明工具，就会出现两类不可控
路径：评审阶段产生副作用（"评审"变成执行），以及 Planner 用工具绕开 allowlist。
因此在提交期校验两者定义中的 `tools`、`skills`、`workflows` 为空，违反即
`INVALID_ARGUMENT`。

### 5. 审批闸门只在静止点打开

执行器一次只跑一个子 run，闸门在"计划完成"、"步骤评审完成"、"终稿完成"三个没有
在途子 run 的时刻打开。这样管理员批准/拒绝时不存在"批准了一个还在执行的动作"的
竞态，也不需要把审批信号注入正在运行的子 run。恢复路径只有
`admin.approvals.decide → runs.resume`；应用自己的 `run.resume` 不能释放待批闸门。

### 6. 计划是线性步骤表，不承载 DAG

编排器顺序执行子 run。若计划允许 `depends_on`，定义上看起来能并行，实际执行仍然
串行，这是一个只有语义、没有执行者的字段。需要依赖图或并行时使用 `team` 或
`workflow`；编排计划的职责是"按步骤完成并逐步反思"，不是通用 DAG 引擎。

### 7. 首期不接受 session 与 orchestrator 资产

- `session_id`：会话上下文由前驱持有到 run 结束，交接时无法安全转移；首期通过
  `input` 与自动记忆提供上下文。
- `orchestrator_id`：只接受内联定义，避免版本化编排资产扩散出第二套注册/分享/
  撤权生命周期。

两者都显式返回 `NOT_SUPPORTED`，不静默丢弃。

## 备选方案与否决理由

1. **在 `plan_execute` 上加多 Agent**：角色无法拥有独立定义与权限，Worker 的 ReAct
   轨迹会挤进父上下文；否决。
2. **用 `team` 表达 Planner/Worker/Reviewer**：team 的角色图在提交时静态展开，
   不能根据评审结果动态选择下一步骤或重新规划；否决。
3. **每次 handoff 复用同一个 root**：run 的 `timeout_ms` 可以在 resume 时延长，
   但这会让一个 root 无限增长、预算/审计口径失真，且 `run.deadline` 的钳制语义
   不再有界；否决。
4. **把链状态放进新表**：本批明确不新增表/列、不 bump `user_version`；链状态只存在
   checkpoint 与后继请求中，链结束即消失；否决建表。

## 后果

- 编排器自身零模型调用；所有推理成本计入子 run，并汇总到当前 root 的 `usage`。
- 一条链最多 8 个 root、总时长最多 24 小时，预算逐节递减；这是有意的上限，
  不是可配置的无限循环。
- 审批修复（哈希 ID、任意状态查重、`run.resume` 不得释放未批准闸门）是独立缺陷修复，
  先于编排器落地，也可单独验证。
- `artifact.get` 按 owner/user 归属，因此同一安装的后继可以读取前驱落盘的大结果；
  该口径是链续跑正确性的一部分，后续若收紧 artifact 权限必须同步修改链设计。
