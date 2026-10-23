# 长输出防截断治理：详细设计

**实现状态**：设计完成，代码未实现四条治理线中，①③ 的主体已在
`docs/design/truncation-and-resume.md`（DDS-003~DDS-007）落地，本文件只写**新增与修订**部分。

| 治理线 | 既有 | 本文件 |
| --- | --- | --- |
| ① 参数预算控制 | 模型层已做；**run 层未通** | DDS-008、DDS-009、DDS-016 |
| ② Prompt 约束 | 无 | DDS-010 |
| ③ 截断检测 + 断点续写 | 已做（非流式）；模拟路径覆盖不到 | DDS-011 |
| ④ 任务拆解 | 仅静态声明式 | DDS-012~DDS-015 |

### DDS-017 详细设计：空回答的有界恢复

- **实现**：ARC-008
- **文件 / 符号**：
  - `aios/agent/runs/router.py::Router._retry_empty`（触发重试）
  - `aios/agent/runs/router.py::Router._refuse_empty`（非 agent 路径一律拒绝空回答）
  - `aios/agent/runs/router.py::Router._looks_empty`（判定）
- **输入**：run 请求 `empty_retries`（整数 `0..3`，默认 0）；task 的 `result` / `usage`
- **输出**：重试成功则返回真实回答；否则保留原失败
- **处理步骤**：
  1. `_looks_empty`：`text` 为空白且任务成功
  2. `round_no >= empty_retries` → 不重试
  3. 重试幂等 key 加 `:e{round}` 段：否则续写 key 与空回答 key 相同，
     `runtime.submit` 会把那个空结果原样还回来
  4. 新预算 = `min(档案上限, 上一轮实际预算 × 2)`
     （用「上一轮实际预算」而非「声明值」，否则到上限后同预算反复重试）
  5. 达到档案上限仍无增长 → 停止，保留原失败
  6. 发 `model.empty_retried` 事件，带 `from/to_max_tokens` 与 `reasoning_tokens`
- **与 `finish_reason=length` 的关系**：空回答**不是**截断。截断有正文可接，
  空回答没有，所以 `_maybe_resume` 对空文本直接返回 False，改走本条路径。
- **agent 路径的取舍**：`_refuse_empty` 显式跳过 `row["kind"] == "agent"`。
  agent 循环有自己的降级路径（`LOOP_DEGRADED_NO_ANSWER`，自己的消息，
  并保证挂起的工具调用不执行）；在这里先拒绝会用更差的结果抢先。

### DDS-018 详细设计：空续写保留半成品答案

- **实现**：ARC-006
- **文件 / 符号**：`aios/agent/runs/router.py::Router._model`
- **现象**：真实模型上观测到——对一个机械列表请求，第一轮截断产出 24 个数字，
  续写轮把已有内容作为前缀回传后反而 `MODEL_NO_CONTENT`。
  若不处理，run 带着报错失败，**已付费产出的 24 个数字全部丢弃**。
- **处理**：`_maybe_resume` 已返回 False 后，若 `_looks_empty(task)` 且
  `checkpoint["carried_text"]` 有内容，返回
  `{text: carried, degraded: True, degraded_reason: "continuation returned no content; kept partial"}`，
  并发 `model.resume_empty` 事件。不调用 `_refuse_empty`——答案不是空的，是不完整的。

### DDS-019 详细设计：拆分在 run 层的落点

- **实现**：ARC-013
- **文件 / 符号**：`aios/agent/runs/decompose.py`（新增）、
  `aios/agent/runs/router.py::Router._model`（触发）
- **输入**：`request["split"]`（run 请求）或资产声明的 `split`
- **输出**：合并后的回答
- **处理步骤**：
  1. `Router._model` 在拿到终态 task 后判定 `decompose.truncated(result)`
  2. `policy_of(request, definition)` 解析策略
  3. `recover` 两阶段：`plan`（必要时调一次 outline 模型调用）→ `run`（分批提交子 run）
  4. 每 tick 结束前 `runs.save` 持久化拆分状态
  5. DAG 侧 `executors/workflow.py` 只把节点的 `split` 透传进子 run params
- **异常与边界**：
  | 情形 | 行为 | 错误码 |
  | --- | --- | --- |
  | 未声明 `split` | 不拆分，返回截断原文 | — |
  | 达到 `max_levels` | 返回截断原文并发 `model.truncated` | — |
  | 子 run 失败 | 该项为占位段，整体成功但 `degraded=True` | — |
  | 安装并发不足 | 按 `max_concurrent_tasks` 分批提交 | — |
  | 忘记保存状态 | stall 守卫判 `LOOP_OSCILLATING` | — |
- **测试用例**：
  - `tests/test_long_output.py::test_a_length_finish_on_a_declared_node_expands_into_subtasks`
  - `tests/test_long_output.py::test_an_undeclared_node_is_never_split`


---

## DDS-008 详细设计：run 层上限与档案对齐

- **实现**：ARC-008
- **文件 / 符号**：
  - `aios/agent/runs/router.py::Router._model_task`（删掉 `1, 4096` 硬编码）
  - `aios/models/profiles.py::ModelProfiles.output_ceiling`（新增）
- **现状缺陷**：`router.py:278` 为 `integer(request.get("max_tokens", 512), "max_tokens", 1, 4096)`，
  且在 `charge` 之前执行。即使档案声明 `max_output_tokens: 131072`，run 层会先抛
  `BUDGET_EXCEEDED`，`tasks.py` 里已经写好的档案上限**永远够不着**。
- **输入**：run 请求 `max_tokens`；已解析的 model profile
- **输出**：无（校验）；`max_tokens` 以同一上限向下传给 `tasks.py`
- **处理步骤**：
  1. `profile` 解析（现有 `resolve_profile`）
  2. `ceiling = self.model_gateway.output_ceiling(profile)`
  3. `require(1 <= max_tokens <= ceiling, "INVALID_ARGUMENT", ...)`，信息同时含请求值与上限
  4. `charge` 用**同一个** `ceiling` 参与预算校验
  5. `params["max_tokens"]` 原样下传，不二次改写
- **异常与边界**：
  | 情形 | 行为 | 错误码 |
  | --- | --- | --- |
   | 档案未声明上限 | 回落平台默认 `131072`（128K，与模型层一致） | — |
  | 请求值超上限 | 提交前拒，不计费 | `INVALID_ARGUMENT` |
  | 请求值非整数 | 提交前拒 | `INVALID_ARGUMENT` |
  | 档案在运行中被改 | 沿用现有 `model_pins` 固定，运行中变更 `VERSION_CONFLICT` | `VERSION_CONFLICT` |
- **测试用例**：
  - `tests/test_long_output.py::test_a_run_may_ask_beyond_the_old_4096_ceiling`
  - `tests/test_long_output.py::test_the_run_layer_and_the_model_layer_agree_on_the_ceiling`

---

## DDS-009 详细设计：`reasoning_effort` 的三级声明与能力闸门

- **实现**：ARC-009
- **文件 / 符号**：
  - `aios/agent/definitions.py::agent`（允许字段加 `reasoning_effort`）
  - `aios/agent/runs/executors/agent.py::step_agent`（透传）
  - `aios/agent/runs/executors/workflow.py::step_workflow`（节点级覆盖）
  - `aios/agent/runs/router.py::Router._model_task`（能力闸门 + 转发）
  - `aios/models/profiles.py::ModelProfiles.capabilities`（`reasoning` 取值）
- **现状缺陷**：`_model_task` 构造的 `params` 不含该字段，agent 定义的白名单也没有，
  因此 run 驱动的调用**永远**带不上它——已实现的能力只对直接 RPC 生效。
- **输入**：资产级 `reasoning_effort`；DAG 节点 `params.reasoning_effort`；run 请求 `reasoning_effort`
- **输出**：模型请求体在已声明能力时含 `reasoning_effort`
- **处理步骤**：
  1. 优先级：run 请求 > DAG 节点 params > 资产声明；三者都缺省则不发送
  2. 档案能力检查：`require("reasoning" in capabilities or effort is None, "NOT_SUPPORTED", ...)`，
     信息含档案名与缺失能力（ADR-009）
  3. 值域检查沿用 `AIRuntime._reasoning_effort`（`low|medium|high`）
  4. 与 `max_tokens` 一起进入 params，交由既有 `AIRuntime._invoke` 决定是否真的发出
- **异常与边界**：
  | 情形 | 行为 | 错误码 |
  | --- | --- | --- |
  | 请求了但档案未声明 `reasoning` | 提交前拒，信息指名档案 | `NOT_SUPPORTED` |
  | 值不在 `low/medium/high` | 提交前拒 | `INVALID_ARGUMENT` |
  | 档案声明了但 backend 无该参数 | 不发送，不报错（ADR-009 第 2 层） | — |
  | 未声明任何值 | 请求体与本特性之前逐字节一致 | — |
- **测试用例**：
  - `tests/test_long_output.py::test_reasoning_effort_can_be_declared_on_an_asset`
  - `tests/test_long_output.py::test_a_run_request_overrides_the_asset_declaration`
  - `tests/test_long_output.py::test_reasoning_effort_on_a_profile_without_the_capability_is_refused`
  - `tests/test_long_output.py::test_not_declaring_reasoning_effort_leaves_the_request_unchanged`

---

## DDS-010 详细设计：可选平台预算指令

- **实现**：ARC-010
- **文件 / 符号**：
  - `aios/agent/prompts/directives.py`（新增，`BUDGET_DIRECTIVES` 与 `render_directives(names, budget)`）
  - `aios/agent/definitions.py::agent`（允许字段加 `budget_directives`）
  - `aios/agent/runs/executors/agent.py::step_agent`（system 消息追加）
- **输入**：资产 `budget_directives`（字符串列表）；本次调用的 `max_tokens`
- **输出**：追加到 system 消息末尾的确定性文本
- **处理步骤**：
  1. 资产未声明 `budget_directives` → 不追加，行为与本特性之前完全一致
  2. 校验每个名字在 `BUDGET_DIRECTIVES` 内，未知名字 `INVALID_ARGUMENT`
  3. `render_directives` 按**固定顺序**渲染，与 `documents.py::SECTION_ORDER` 同风格
  4. 追加在 `INVARIANTS` 之后（顺序固定，保证 digest 可复现）
  5. 记事件 `agent.budget_directives`，只带指令名列表与 id+digest，**不带渲染后正文**
- **指令集**（初版三条，均针对「无效思考」而非「压字数」）：
  | id | 含义 |
  | --- | --- |
  | `conclusion_first` | 先给结论，再给依据 |
  | `no_restate` | 不复述问题、不重述已有材料 |
  | `no_thinking_meta` | 不输出「让我想想」「首先分析一下」这类思考过程元叙述 |
- **异常与边界**：
  | 情形 | 行为 | 错误码 |
  | --- | --- | --- |
  | 未声明 | 不追加 | — |
  | 未知指令名 | 注册期拒 | `INVALID_ARGUMENT` |
  | 指令与资产文档冲突 | **不检测**。平台不解释提示文档语义（`contracts/07` §7） | — |
  | 渲染结果超长 | 指令集为固定文案，与 `MAX_CHARS` 同源上限 | `INVALID_ARGUMENT` |
- **测试用例**：
  - `tests/test_long_output.py::test_budget_directives_are_absent_unless_declared`
  - `tests/test_long_output.py::test_declared_directives_are_appended_after_invariants`
  - `tests/test_long_output.py::test_an_unknown_directive_name_is_refused_at_registration`

---

## DDS-011 详细设计：模拟后端回传 `finish_reason`

- **实现**：ARC-011
- **文件 / 符号**：
  - `aios/models/backends.py::FixtureBackend.generate` / `generate_messages` / `agent_step` / `stream_generate`
- **现状缺陷**：fixture / simulator backend 不产生 `finish_reason`，因此截断路径
  在 `tools/smoke` 与 `tools/managed_smoke` 中**永远不可能被触发**。DDS-006 的行为
  目前只在单元测试里用真实 HTTP 形状的桩验证过，端到端冒烟对它零覆盖。
- **输入**：fixture 的预设回答序列；可选的截断注入配置
- **输出**：与真实 backend 同形状的结果 dict，含 `finish_reason`
- **处理步骤**：
  1. 未配置截断时返回 `finish_reason: "stop"`，与真实成功路径一致
  2. 允许 fixture 声明 `finish_reason`，使冒烟可构造截断场景
  3. `stream_generate` 以生成器 `return` 值回传，供 `tasks.py` 取用（与既有实现一致）
- **异常与边界**：
  | 情形 | 行为 | 错误码 |
  | --- | --- | --- |
  | 未配置 | `"stop"`，不触发续写 | — |
  | 配置为 `length` | 走 DDS-006 完整链路 | — |
  | 配置为非法值 | 注册期拒 | `INVALID_ARGUMENT` |
- **测试用例**：
  - `tests/test_long_output.py::test_the_fixture_backend_reports_a_finish_reason`
  - `tests/test_long_output.py::test_the_smoke_run_can_exercise_the_truncation_path`

---

## DDS-012 详细设计：per-node token 预算与注册期求和校验

- **实现**：ARC-012
- **文件 / 符号**：
  - `aios/agent/definitions.py::dag`（节点允许字段加 `max_tokens`）
  - `aios/policy/assets.py::Assets.put`（注册期预算求和）
- **前置性**：ADR-008 明确本项是拆解的**前置条件**。没有它，无法证明一次扇出的总成本。
- **输入**：各 `model` 节点声明的 `max_tokens`；安装清单 `resources.ai.max_tokens`
- **输出**：注册通过或 `INVALID_ARGUMENT`
- **处理步骤**：
  1. 节点 `max_tokens` 可缺省，缺省沿用既有默认值
  2. 注册时求和 `Σ 声明值`，与安装清单 `resources.ai.max_tokens` 比较
  3. 未声明清单时不做校验（清单才是真正的上界）
  4. 求和超限 → 注册期拒，信息给出总额与上限
- **异常与边界**：
  | 情形 | 行为 | 错误码 |
  | --- | --- | --- |
  | 节点未声明 | 不计入求和 | — |
  | 未配置清单 | 跳过校验，运行期由 `charge` 兜底 | — |
  | 求和超清单上限 | 注册期拒 | `INVALID_ARGUMENT` |
  | 清单未声明且求和很大 | 注册通过，运行期可能 `BUDGET_EXCEEDED` | `BUDGET_EXCEEDED` |
- **测试用例**：
  - `tests/test_long_output.py::test_declared_node_budgets_are_summed_against_the_installation`
  - `tests/test_long_output.py::test_a_workflow_without_declarations_still_registers`

---

## DDS-013 详细设计：子输出溢写 artifact

- **实现**：ARC-012
- **文件 / 符号**：
  - `aios/agent/runs/executors/agent.py::_inline_tool_result`（抽取可复用的溢出函数）
  - `aios/agent/runs/executors/workflow.py::step_workflow`（节点输出溢写）
- **现状缺陷**：`engine.py:183` 与 `:202` 对 checkpoint 与 result 各有 512 KiB 硬上限，
  扇出后子输出汇总会撞 `QUOTA_EXCEEDED`。这是 ADR-008 列出的**硬前置**。
- **输入**：节点输出 dict；既有 artifact 表
- **输出**：正文落 artifact，节点输出内只留 `artifact_id` + 摘要 + 前若干字符
- **处理步骤**：
  1. 复用 `executors/agent.py` 已有的 artifact 写入形状（`_inline_tool_result`）
  2. 节点输出超过阈值即溢写，`outputs[name]` 只保留引用与摘要
  3. 通过 `builtin.artifact.get` 的 `offset`/`limit` 分页回读（既有 RPC）
  4. 摘要进 refs，随 `refs_valid` 校验
- **与初稿设计的偏差（已按实现修正）**：
  - 初稿只说「摘要进 refs」，未说明 `refs_valid` 如何认识它。实现为 `refs_valid` 增加了
    `kind == "artifact"` 分支，校验该 artifact 确由本 run 产出。不加这一分支，溢写本身就会让
    run 因 `SOURCE_REVOKED` 失败——平台拒绝承认自己刚写下的产物。
- **异常与边界**：
  | 情形 | 行为 | 错误码 |
  | --- | --- | --- |
  | 输出小于阈值 | 原样内联 | — |
  | 超过阈值 | 溢写 artifact，输出内留引用 | — |
  | 单个输出本身超限 | 仍拒（一个子任务的产出不可能合法地大于 512 KiB） | `QUOTA_EXCEEDED` |
  | 汇总仍超限 | 拒，并指出是哪几个节点 | `QUOTA_EXCEEDED` |
- **测试用例**：
  - `tests/test_long_output.py::test_a_wide_fanout_spills_instead_of_exceeding_the_checkpoint_ceiling`
  - `tests/test_long_output.py::test_a_spilled_node_output_pages_back_through_the_artifact_rpc`

---

## DDS-014 详细设计：拆分计划展开

- **实现**：ARC-013
- **文件 / 符号**：
  - `aios/agent/runs/split.py::plan`（新增，策略展开，纯函数）
  - `aios/agent/runs/decompose.py::recover`（新增，子 run 提交与合并）
  - `aios/agent/runs/router.py::Router._model`（触发点）
- **输入**：节点 id、资产 `split` 配置、输入、截断证据（`finish_reason`、`output_chars`、`reasoning_tokens`）
- **输出**：≤`max_items` 个子项；每项含 `item_id` 与该子项的 `prompt` / `input`
- **处理步骤**：
  1. 仅当子调用 `finish_reason == "length"` 时触发（ADR-008：读事实，不猜长度）
  2. `strategy == "outline"`：一次短输出模型调用（`max_tokens` 收紧到 512）产出小节标题
  3. `strategy == "sections"`：按 `^#{1,3} ` 切分输入；无标题则退回 `fixed`
  4. `strategy == "fixed"`：按字符数均分
  5. 子项 id 为 `{node}-{round}-{index}`，使幂等键可推导
  6. 展开结果对同一输入恒定（`plan` 为纯函数）
- **异常与边界**：
  | 情形 | 行为 | 错误码 |
  | --- | --- | --- |
  | 资产未声明 `split.enabled` | 不触发，返回 `None` | — |
  | `max_items` 越界 | 注册期拒 | `INVALID_ARGUMENT` |
  | `outline` 调用本身截断 | 退回 `sections`，再退回 `fixed` | — |
  | `fixed` 切出 1 段 | 不拆（无意义），返回 `None` | — |
  | 达 `max_levels` 上限仍截断 | 返回部分结果并记录，不再拆 | — |
- **测试用例**：
  - `tests/test_long_output.py::test_a_length_finish_on_a_declared_node_expands_into_subtasks`
  - `tests/test_long_output.py::test_an_undeclared_node_is_never_split`
  - `tests/test_long_output.py::test_the_plan_is_a_pure_function_of_its_input`
  - `tests/test_long_output.py::test_recursive_splitting_stops_at_the_declared_level`

---

## DDS-015 详细设计：子任务执行与合并

- **实现**：ARC-013
- **文件 / 符号**：
  - `aios/agent/runs/router.py::Router._split_task`（子 run 提交与收敛）
  - 合并默认走按序拼接；`merge: "model"` 时作为一个普通 `model` 节点
- **输入**：DDS-014 的子项列表
- **输出**：拼接后的完整结果；usage 与事件
- **处理步骤**：
  1. 每个子项一次 `Runs.submit(parent=row, label=f"split-{node}-{round}-{i}")`
  2. **按安装的推理并发分批提交**，而不是一次性全部提交：本批最多提交
     `resources.max_concurrent_tasks` 个，未终态的子任务占位，直到有位置再提交下一个
  3. 子 run 走既有 `_child` 收敛语义：未终态则本 tick 返回 `WAIT`
  4. 默认合并：按 `item_id` 顺序拼接，每项冠以其小节标题，**不调用模型**
  5. `merge: "model"`：拼接结果作为一个 `model` 子 run，其截断由 DDS-006 续写处理
  6. 每轮拆分发 `model.split` 事件，带 `node`、`round`、`items`、**被浪费的探针 token 数**
- **与初稿设计的偏差（已按实现修正）**：
  - 初稿写「每个子项一次 `Runs.submit`」并默认一次性全部提交。实现改为按
    `resources.max_concurrent_tasks` 分批。一次性提交会让计划尾部被
    `QUOTA_EXCEEDED: application inference concurrency exceeded` **硬拒**——并发上限是安装的属性，
    不是 run 的属性，所以应当由拆分器适应它，而不是要求平台忽略它。这不是可选优化：
    不分批则任何超过 1 个子任务的计划都必然失败。
  - 子任务的 `max_tokens` 从节点 `params` 继承，不另设。重新决定它等于让扇出花费一笔
    没人写下来的钱。
- **异常与边界**：
  | 情形 | 行为 | 错误码 |
  | --- | --- | --- |
  | 某子项失败 | 该项降级为占位段，其余照常拼接，整体成功但标记 `degraded` | — |
  | 全部子项失败 | 整体失败 | `CHILD_FAILED` |
  | 扇出宽度超 `child_runs` 预算 | 提交前拒 | `BUDGET_EXCEEDED` |
  | 汇总超 512 KiB | 溢写 artifact（DDS-013） | `QUOTA_EXCEEDED` |
  | 父 run 被取消 | 子 run 由 `Runs.cancel` 级联取消 | — |
- **测试用例**：
  - `tests/test_long_output.py::test_subtasks_run_as_ordinary_child_runs_and_are_charged_to_the_root`
  - `tests/test_long_output.py::test_the_default_merge_is_a_concatenation_and_costs_nothing`
  - `tests/test_long_output.py::test_a_failed_subtask_degrades_to_a_placeholder_segment`
  - `tests/test_long_output.py::test_cancelling_the_parent_cancels_the_split_children`

---

## 落点变更记录（实施时修正，均已在实现中生效）

以下三项与初稿设计不一致，原因都是初稿把能力放在了到不了的位置：

1. **拆分器的落点从 DAG executor 改为 run 层的 `Router._model`**
   （`executors/workflow.py::_split_node` → `runs/decompose.py::recover`）。
   原设计里只有 workflow 的 `model` 节点能被拆分。**agent 的每一轮模型调用根本不过 DAG**，
   所以自动驾驶场景的 agent 路径完全无法触发拆解——这也正是「实施了却没生效」的原因。
   现在拆分状态存放在 run 的 checkpoint 上，任何模型调用（agent、DAG 节点、裸 model run）
   都走同一条路。DAG 侧只负责把节点声明的 `split` 塞进子 run 的 params。

2. **拆分状态必须在返回 `WAIT` 前落盘**
   实施时先返回 WAIT 而没保存，结果每个 tick 都从头重建计划、重复提交同样的子 run，
   被 stall 守卫判为 `LOOP_OSCILLATING` 终止。计划、子 run id、已完成结果都必须保存在
   checkpoint 里。

3. **`DDS-016` 的结算点从 `_maybe_resume` 改为 `Router._model` 的消费路径**
   原设计只让续写续的调用结算，但预约制对**每个**模型调用都存在，只结算续写会让绝大多数
   usage 仍是天花板。按「每次模型调用都结算」实现。


## DDS-016 详细设计：预算由预约改为结算

- **实现**：ARC-008
- **文件 / 符号**：
  - `aios/agent/runs/engine.py::Runs.settle`（新增）
  - `aios/agent/runs/router.py::Router._settle_reservation`（消费终态 task 时触发）
- **现状缺陷**：`charge({"max_tokens": output_tokens})` 记的是预约上界，
  `completion_tokens` 从不回写（`results["usage"]["completion_tokens"]` 全仓只被读、从未被记账）。
  因此 `run.get` 的 `usage.max_tokens` 是「已预约总量」，思考模型下与真实消耗差距很大。
- **输入**：task 终态的 `usage.completion_tokens`；预约量
- **输出**：root run usage 中的 `max_tokens` 扣减退差
- **处理步骤**：
  1. 提交时仍按上界预约——**必须**，否则并发扇出会超发预算
  2. task 终态时按 `max(0, 预约 - 实耗)` 退差
  3. 上报实耗 > 预约（供应商异常）时钳到 0，退差记 0，不产生负数 usage
  4. 退差只作用于 root 行，与 `charge` 的 root 记账保持同一口径
- **安全性论证**：思考模型的 `reasoning_tokens` 计入 `max_tokens` 之内，故
  `completion_tokens <= max_tokens`，退差恒非负；步骤 3 是对供应商违约的兜底。
- **异常与边界**：
  | 情形 | 行为 | 错误码 |
  | --- | --- | --- |
  | 实耗 < 预约 | 正常退差 | — |
  | 实耗 > 预约 | 钳 0，不产生负 usage | — |
  | task 失败无 usage | 不退差，预约全额计入 | — |
  | root 已终态 | 跳过结算（与 `charge` 的 `INVALID_STATE` 一致） | `INVALID_STATE` |
- **测试用例**：
  - `tests/test_long_output.py::test_actual_tokens_are_settled_back_from_the_reservation`
  - `tests/test_long_output.py::test_a_provider_reporting_more_than_max_tokens_does_not_go_negative`

---

### DDS-020 详细设计：step_tool 的 run 型工具等待分支
- **实现**：ARC-017
- **文件 / 符号**：`aios/agent/runs/executors/tool.py::step_tool`
- **输入**：checkpoint 中 `pending = {"source": "run", "id": <run_id>}`；或一次新的工具调用
- **输出**：检索信封 `{sources, retrieval, reranker, embedding_space}`，附 `redacted`
- **处理步骤**：
  1. 已有 `pending.source == "run"` → `runs.get(app, pending["id"])`
  2. `state` 属于 queued/running → `return WAIT`（不重复消费 `tool_calls`）
  3. `state != "succeeded"` → `TOOL_FAILED`，message 为 `encode(child["error"])`
  4. 取 `child["result"]`，把 `child["redacted"]` 合并进返回值
  5. 首次调用：`_app_call` 得到 run 描述符 → 写入 `pending` → `save(..., "waiting")` → `return WAIT`
- **异常与边界**：
  | 情形 | 行为 | 错误码 |
  |---|---|---|
  | 检索零命中 | 工具失败，不返回空 sources | `TOOL_FAILED` / `NO_EVIDENCE` |
  | 缺权限 | tools.list 隐藏；直接调用被拒 | `PERMISSION_DENIED` |
  | 源被撤销 | `result=null`、`redacted=true` | — |
  | 超时 | 工具 run 判 timed_out | `TOOL_FAILED` |
- **测试用例**：`tests/test_agent_rag_tools.py::test_a_retrieval_tool_returns_sources_not_a_run_descriptor`

### DDS-021 详细设计：知识库工具声明
- **实现**：ARC-017
- **文件 / 符号**：`aios/agent/tools/registry.py::PLATFORM_TOOLS`、`::BUILTIN_SCHEMAS`
- **输入**：应用 grants 与 agent 声明的 tools
- **输出**：`builtin.rag.retrieve`、`builtin.knowledge.collection.list`、`builtin.knowledge.document.get`
- **处理步骤**：
  1. 在 `PLATFORM_TOOLS` 登记方法名、权限集合与 `read` 副作用
  2. 在 `BUILTIN_SCHEMAS` 给出 description 与 input_schema（含 `additionalProperties: False`）
  3. `KIND_OF_METHOD` 自动派生出 `platform_tool`，无需改 `PLATFORM_SERVICE_METHODS`
  4. `mode` 默认取 `lexical`，不是 RPC 的 `hybrid`：调用方是模型，省略 `mode` 必须落到
     不会失败的档位。hybrid 需要 embedding 档案，无档案平台上会 NOT_SUPPORTED
  5. 声明的 `default` 由 `Tools.prepare` 填充生效（DDS-022）；在此之前它是纯装饰
- **异常与边界**：
  | 情形 | 行为 | 错误码 |
  |---|---|---|
  | 只授予 `rag.read` 缺 `knowledge.read` | 工具对 `tools.list` 不可见 | — |
  | 赋予全部检索权限但没有 embedding 档案 | 工具可见；默认 lexical 可用，显式 hybrid 失败 | `NOT_SUPPORTED` |
  | 传入未声明字段 | schema 校验拒绝，不发出检索 | `INVALID_ARGUMENT` |
  | `collection_ids` 为空 | 提交前拒绝 | `INVALID_ARGUMENT` |
- **测试用例**：`tests/test_agent_rag_tools.py::test_the_tools_appear_only_when_both_permissions_are_granted`


### DDS-022 详细设计：input_schema 声明的 default 由平台填充生效
- **实现**：ARC-017
- **来源**：实测缺陷——模型省略 `mode` 时，工具 schema 里声明的 `"default": "hybrid"` 不被应用，
  参数落到 `step_rag` 自己的 RPC 级默认（hybrid），在无 embedding 档案的平台上以
  `NOT_SUPPORTED: no model profile configured for category 'embedding'` 失败。
  契约（contracts/06）只说「参数走 input_schema」，对 `default` 未作承诺；
  JSON Schema 2020-12 将 `default` 定义为消费方**可应用**的注解。声明了却不生效是意外行为。
- **文件 / 符号**：`aios/agent/tools/registry.py::Tools.prepare`；
  调用方 `aios/agent/runs/executors/tool.py::step_tool`、`aios/services/bus.py::_tool`
- **输入**：调用方给出的 arguments
- **输出**：填充后的 arguments（新增第三返回值），defaults 来自 `input_schema.properties[*].default`
- **处理步骤**：
  1. 取 `properties` 中每个带 `default` 的键，构成底表
  2. `arguments = {**底表, **arguments}`——显式实参永远覆盖默认值
  3. 之后再 `schema_validate`，因此带 default 的必填字段也自然通过校验
  4. 返回填充结果，两个调用方都用填充后的值：tool run 的 request 因此带着默认值落库，
     幂等指纹对「省略」与「显式等于默认」稳定
- **异常与边界**：
  | 情形 | 行为 | 错误码 |
  |---|---|---|
  | schema 无 default 声明 | 行为与从前逐字节一致 | — |
  | 调用方显式传值 | 显式值覆盖，默认值不出现 | — |
  | default 类型与 schema 自身冲突 | 由既有 schema_validate 拒绝 | `INVALID_ARGUMENT` |
  | run 恢复时重复填充 | 幂等：同一 request 落库后重放结果不变 | — |
- **不做什么**：skills 的 `Skills.prepare` 不在本次范围；本缺陷来自工具路径，改动保持在工具域内。
- **测试用例**：`tests/test_agent_rag_tools.py::test_schema_defaults_are_applied_so_an_omitted_mode_still_runs`
### DDS-023 详细设计：agent 模型调用的有界重试与失败消息构造
- **实现**：ARC-018
- **文件 / 符号**：
  - `aios/agent/runs/loop.py::RETRYABLE`、`retry_allowed`、`awaiting_retry`
  - `aios/agent/runs/executors/agent.py::_model_with_retry`
  - `aios/agent/runs/router.py::_task_failure`
  - `aios/agent/runs/executors/workflow.py::step_workflow`（改为复用 `retry_allowed`）
- **输入**：checkpoint（可能含 `pending_attempt` / `not_before` / `retries`）、`row["deadline"]`
- **输出**：模型结果，或 `WAIT`（退避中），或抛出原始 `AiosError`
- **处理步骤**：
  1. `attempt = pending_attempt + 1`；若 `now < not_before` 直接返回 `WAIT`
  2. 调用 `router._model`
  3. 成功 → 清掉 `pending_attempt` / `not_before`，保留 `retries`
  4. 抛 `AiosError` → 计算 `delay = retry_backoff(attempt)`
  5. 若 `attempt >= MAX_MODEL_ATTEMPTS` 或 `not retry_allowed(code, deadline, delay)` → 清键并原样抛出
  6. 否则 `retries += 1`，写入 `pending_attempt` / `not_before`，`save(..., "waiting")`，发 `loop.progress{phase:retry}`，返回 `WAIT`
- **异常与边界**：
  | 情形 | 行为 | 错误码 |
  |---|---|---|
  | 错误码不在 `RETRYABLE` | 立即抛出，不等待不重试 | 原始码（如 `QUOTA_EXCEEDED`） |
  | `now + delay >= deadline` | 不发起重试 | 原始码（如 `DEADLINE_EXCEEDED`） |
  | 已达 `MAX_MODEL_ATTEMPTS` | 抛出第二次失败 | 原始码 |
  | 退避期间进程重启 | 从 checkpoint 续等，不重置计数 | — |
  | 退避期间 run 被取消 | `waiting` 态 run 被 cancel，不留 pending_attempt | — |
  | 失败任务无 `error` 字段 | `_task_failure` 返回 `MODEL_FAILED` + 含码说明 | `MODEL_FAILED` |
- **不做什么**：不给 workflow 节点改默认值；不引入熔断；不把 `DEADLINE_EXCEEDED` 之外的码加入白名单
- **测试用例**：
  - `tests/test_transient_retry.py::test_a_timeout_is_worth_retrying_but_a_rejection_is_not`
  - `tests/test_transient_retry.py::test_a_retry_that_cannot_finish_inside_the_deadline_is_refused`
  - `tests/test_transient_retry.py::test_a_codeless_message_error_still_names_its_code`
  - `tests/test_transient_retry.py::test_an_agent_turn_survives_one_transient_model_failure`
  - `tests/test_transient_retry.py::test_the_retry_is_recorded_in_the_checkpoint_so_a_resume_repeats_nothing`
  - `tests/test_transient_retry.py::test_a_second_failure_still_fails_the_run`
  - `tests/test_transient_retry.py::test_a_deterministic_rejection_is_never_retried`
### DDS-024 详细设计：终态记录的单一语义（超时、预算耗尽与挂起的可见性）
- **实现**：ARC-019
- **文件 / 符号**：
  - `aios/agent/runs/engine.py::Runs.tick`（`DEADLINE_EXCEEDED` / `BUDGET_EXCEEDED` 分支）
  - `aios/agent/runs/engine.py::Runs.cancel`（新增 `error` 参数）
  - `aios/agent/runs/engine.py::Runs._carries_text`
  - `aios/control/admin.py::Admin._system_metrics`
- **来源**：压测（`docs/verification.md` 压测验证（2026-10-19）P1/P2/P3）
- **输入**：run 行（含 `deadline`、`checkpoint`）、步执行抛出的 `AiosError`
- **输出**：唯一的终态 + 错误码组合
- **处理步骤**：
  1. `tick` 中 run 自身 deadline 到期 → `cancel(..., "timed_out", error=DEADLINE_EXCEEDED)`
  2. 步抛出 `DEADLINE_EXCEEDED` → 一律记 `timed_out` + 该码（不比较时钟）
  3. 步抛出 `BUDGET_EXCEEDED` 且 `checkpoint.carried_text` 非空 → 返回该正文、
     `degraded=True`，发 `loop.degraded`
  4. `admin.system.metrics` 的 `states` 增加 `runs` 一行
- **异常与边界**：
  | 情形 | 行为 | 结果状态 |
  |---|---|---|
  | run deadline 到期 | cancel 带错误码 | `timed_out` + `DEADLINE_EXCEEDED` |
  | 模型调用 lease TTL 到期 | 同上，不比较两个时钟 | `timed_out` + `DEADLINE_EXCEEDED` |
  | 预算耗尽且已有正文 | 返回部分答案 + degraded | `succeeded` + `degraded=True` |
  | 预算耗尽且无正文 | 照常失败 | `failed` + `BUDGET_EXCEEDED` |
  | 非超时类 `AiosError` | 行为不变 | `failed` + 原码 |
  | 重启后 run 处于 `paused` | 不自动续跑，改为在 metrics 可见 | 不变 |
- **不做什么**：不引入自动续跑（重放可能重复工具调用的副作用）；不比较
  `time.time()` 与 `row["deadline"]` 来判定超时（试过，仍是微秒级掷硬币）；
  不改 lease TTL 的取值
- **测试用例**：
  - `tests/test_stress_findings.py::test_one_timeout_is_recorded_the_same_way_every_time`
  - `tests/test_stress_findings.py::test_a_timeout_carries_a_reason_so_it_is_not_mistaken_for_a_cancel`
  - `tests/test_stress_findings.py::test_a_budget_stop_returns_the_partial_answer_instead_of_nothing`
  - `tests/test_stress_findings.py::test_a_budget_stop_with_nothing_produced_still_fails`
  - `tests/test_stress_findings.py::test_metrics_reports_paused_runs_after_a_restart`
  - `tests/test_transient_retry.py::test_a_timeout_is_retried_once_and_then_reported_as_timed_out`
### DDS-025 详细设计：run 历史上限改为滚动淘汰
- **实现**：ARC-020
- **文件 / 符号**：
  - `aios/agent/runs/engine.py::RUN_HISTORY_CAP`、`Runs._evict_history`、`Runs.submit`
  - `aios/control/admin.py::Admin._system_metrics`（`history_evicted`）
- **来源**：多进程压测（`docs/verification.md` 压测验证（2026-10-19）P4）
- **问题**：上限原本在 512 处**直接拒绝**。它看起来像并发预算，于是：
  一个长驻客户端填满历史后，可以把其他所有客户端一直挡在门外，直到运维发现并清理；
  而把 429 当限流的客户端会无限退避重试，永远不会成功。
- **输入**：`app`、`count`（该应用已存 run 数）
- **输出**：服务本次提交，且存储量仍受 512 约束
- **处理步骤**：
  1. `submit` 发现 `count >= 512` → 调用 `_evict_history(app, count - 512 + 1)`
  2. 反复取最旧的**终态根 run**（`ORDER BY created ASC`）
  3. 若该树仍有非终态成员则跳过；`forget` 抛 `RESOURCE_BUSY` 则跳过
  4. `forget` 后**直接**写 `run.evicted` 审计事件 + `meta` 计数
  5. 淘汰到 `count < 512` 放行；无可淘汰对象时仍抛 `QUOTA_EXCEEDED`
- **异常与边界**：
  | 情形 | 行为 | 结果 |
  |---|---|---|
  | 超限且有可淘汰的终态树 | 淘汰最旧的直到腾出空间 | 提交成功 |
  | 超限且全部为在途 run | 不淘汰，抛错 | `QUOTA_EXCEEDED` |
  | 候选树仍有在途子 run | 跳过该候选 | 不影响其他 |
  | `forget` 遇 `RESOURCE_BUSY` | 跳过（外部 worker 未结束） | 不误删 |
  | 淘汰写入审计 | `forget` 之后直写 `run_events` | `run.evicted` 保留 |
- **不做什么**：不淘汰任何非终态 run；不做 LRU（按 `created` 最旧优先）；
  不改 `queue_limit`；不把上限调大——它仍然是存储边界
- **测试用例**：
  - `tests/test_run_history_eviction.py::test_crossing_the_cap_evicts_rather_than_refuses`
  - `tests/test_run_history_eviction.py::test_the_oldest_terminal_run_is_evicted_first`
  - `tests/test_run_history_eviction.py::test_a_live_run_is_never_evicted`
  - `tests/test_run_history_eviction.py::test_when_nothing_is_evictable_the_cap_still_refuses`
  - `tests/test_run_history_eviction.py::test_eviction_is_announced`
### DDS-026 详细设计：饱和队列中的 run 必须能够超时
- **实现**：ARC-021
- **文件 / 符号**：`aios/agent/runs/engine.py::Runs.tick`
- **来源**：压测（`docs/verification.md` 压测验证（2026-10-19）P5）
- **问题**：准入闸门（`max_active_runs` 已满、根 run 处于 paused）在**超时检查之前**
  `continue`。于是排不到槽位的 run 永远读不到自己的 deadline：
  复现中 242 次提交、队列饱和于 136，**114 个 run 永久停在 `queued`**，
  远超自身 120s deadline，而模型线程池全程空闲。
- **关键点**：卡住的不是「慢」，而是「死不了」——不能完成，也不能超时
- **处理步骤**：
  1. `context(row)` 之后**立即**检查 `now >= row["deadline"]`
  2. 命中则 `cancel(..., "timed_out", error=DEADLINE_EXCEEDED)`
  3. 只有未超时的 run 才进入 parent/root 与 `max_active_runs` 准入判断
- **异常与边界**：
  | 情形 | 行为 | 结果 |
  |---|---|---|
  | 队列满且 run 未超时 | 跳过，等下一个 tick | 保持 `queued`（正常排队） |
  | 队列满且 run 已超时 | 先超时，再谈准入 | `timed_out` + `DEADLINE_EXCEEDED` |
  | 根 run paused 的子 run 已超时 | 同上 | `timed_out`（此前同样饿死） |
  | 未超时的 run | 准入逻辑不变 | 行为不变 |
- **不做什么**：不提高 `max_active_runs`；不改变队列容量；
  不让超时绕过 `context()` 的凭据校验（仍在其后）
- **测试用例**：
  - `tests/test_queue_starvation.py::test_runs_stuck_behind_a_full_queue_still_time_out`
  - `tests/test_queue_starvation.py::test_a_timed_out_queue_names_its_reason`
### DDS-027 详细设计：准入闸门与执行容量同步放宽
- **实现**：ARC-022
- **文件 / 符号**：
  - `aios/infra/manifest.py::MAX_ACTIVE_RUNS`、`QUEUE_LIMIT`、`INFERENCE_CAPACITY`
  - `aios/agent/runs/engine.py::Runs.tick`、`Runs.cancel`、`Runs.close`
  - `aios/models/tasks.py::AIRuntime._finish`、`AIRuntime.submit`
  - `aios/control/admin.py`（无改动）
- **来源**：压测（`docs/verification.md` 压测验证（2026-10-19）P6）
- **问题**：`max_active_runs` 为 2、`queue_limit` 为 32。压测中把闸门放宽到 8/128
  仍有三分之一提交超时——因为排不到槽位的 run 只能等，而队列本身是**硬准入上限**。
- **改动**：
  | 项目 | 旧 | 新 | 位置 |
  |---|---|---|---|
  | `max_active_runs` | 2（1..8） | **32**（1..32） | 准入闸门，每应用 |
  | `queue_limit` | 32（1..128） | **256**（1..256） | 排队深度，每应用 |
  | `max_concurrent_tasks` | 1（1..2） | **32**（1..64） | 每应用推理并发 |
  | `max_leases` | 2（1..8） | **32**（1..64） | 每应用租约 |
  | `INFERENCE_CAPACITY` | 2 | **32** | 全局推理容量 / worker 池 |
- **关键点**：这五个数字是**一个**概念。准入闸门是执行容量的上游：
  32 个被放行的 run 配 2 个推理 worker，是 30 个在排队，
  而 30 个排队 run 配 120s deadline 就是 30 次超时。
  只改其中两个会让另外三个成为新的瓶颈。
- **并发安全（本次一并修掉的三处）**：
  1. `_finish` 自己取 store 锁。原先只有 `settle` 取锁，`cancel` / `cancel_app` /
     deadline sweep 直接调用——两个线程在**同一条连接**上各开一个事务，
     即 "cannot start a transaction within a transaction"。worker 从 2 涨到 32 后
     从罕见变成可达。
  2. `submit` 的「查已存在」与「插入」在同一把锁内。两线程都判定键不存在时，
     后插入者撞唯一约束，调用方看到裸的 `sqlite3.IntegrityError` 而不是它要的 task。
  3. 引擎的 `pause` 对已终态的 run 变成幂等。run 可能在步骤报错与处理之间结束，
     此时 `pause` 抛错会让异常逃出调度器。
- **异常与边界**：
  | 情形 | 行为 | 结果 |
  |---|---|---|
  | 应用自身推理槽位被占 | `RESOURCE_BUSY`（可重试），不再 `QUOTA_EXCEEDED` | run 等待重试 |
  | 全局 worker 占满 | `RESOURCE_BUSY` | run 等待重试 |
  | 同一 request_key 并发提交 | 锁内查重，后到者复用先到者的 task | 幂等 |
  | run 在报错与处理之间结束 | `pause` 幂等跳过 | 不抛异常 |
  | 超出上限 | 仍按清单校验 | `INVALID_ARGUMENT` |
- **不做什么**：不改变 `max_concurrent_tasks` 的语义（它仍是每应用的并发上限）；
  不放宽 512 的历史上限；不引入优先级或公平性调度
- **测试用例**：
  - `tests/test_capacity_limits.py::test_the_admission_gate_is_wide_enough_to_be_a_queue`
  - `tests/test_capacity_limits.py::test_the_execution_capacity_is_not_smaller_than_the_gate`
  - `tests/test_capacity_limits.py::test_a_manifest_may_declare_the_new_limits`
  - `tests/test_capacity_limits.py::test_a_busy_slot_is_a_wait_and_not_a_verdict`
  - `tests/test_capacity_limits.py::test_concurrent_finishes_and_cancellations_do_not_interleave`
### DDS-028 详细设计：把剩余的忙等待收敛到 `wait_settled`
- **实现**：ARC-019
- **文件 / 符号**：`tests/test_core.py::wait_settled`（既有），以及 19 处调用点
- **来源**：压测复跑时 `test_air_quality_workflow` 偶发失败（`workflow run never finished`）
- **问题**：`for _ in range(N): dispatch("run.get", ...)` 且**没有 sleep** 的等待方式，
  全仓还剩 19 处。它轮询得如此之快，以至于会把承载工作的工作线程饿死：
  满载时循环可以在工作线程获得任何一次调度之前就耗尽预算——
  而那点预算其实是数秒墙钟。随后它以「never finished」「did not finish」的名义失败，
  指着一个从未发生过的超时。
- **处理步骤**：
  1. 逐处改写为 `wait_settled(core, poll, states, what=...)`
  2. 状态元组**原样保留**：有几处等待的是更窄的集合
     （`("waiting", "waiting_approval")`、`("succeeded", "failed")`），
     归一化成终态集合会改变被测语义
  3. 需要驱动调度器的四处（`test_execution_loop`）加 `tick=True`
  4. 改写脚本加了四道保险：跳过范围只限循环体、行数变动超过阈值则放弃、
     写回前用 `ast` 解析、解析失败则保留原文件
- **异常与边界**：
  | 情形 | 行为 | 结果 |
  |---|---|---|
  | 等待超过墙钟预算 | `wait_settled` 抛 `AssertionError` | 明确指出超时对象 |
  | 状态元组较窄 | 原样保留 | 语义不变 |
  | 需要驱动调度器 | `tick=True` | 每轮推进一次 |
  | 改写产生语法错误 | 放弃该文件并保留原文 | 不落坏文件 |
- **不做什么**：不改变任何测试的断言与期望值，只改等待方式
- **测试用例**：`tests/test_capacity_limits.py` 与全量套件（645 项）

### DDS-029 详细设计：调度器归 Core 所有，唤醒代替轮询
- **实现**：ARC-022
- **文件 / 符号**：`aios/control/core.py::Core.start/_loop/wake/tick`、
  `aios/interface/http.py::Server.__init__`、`aios/models/tasks.py::AIRuntime.on_complete`
- **来源**：压测复跑暴露出「模型调用已结束、依赖它的 run 却要等下一个调度周期」
- **问题**：调度器原本住在 `interface/http.py`，作为 server 自己的 reaper 线程。
  由此产生三处缺陷：
  1. **不是每个 Core 都有调度器**——只有走 HTTP 的 Core 才 tick；由 CLI、测试或
     嵌入式宿主驱动的 Core 从不推进，提交进去的 run 永远停在 `queued`。
  2. **两个调度器**——Core 自己也拥有调度器后，server 的 reaper 线程与 Core 的线程
     同时推进同一批 run；`_tick_lock` 因此承载了它本不该承载的负载。
  3. **延迟下限是固定周期**——模型调用在某一趟 pass 结束后才完成，就要再等整个
     周期才能被捡起；调用方紧循环轮询还会拿着 store 锁不放，让 pass 无法开始。
- **处理步骤**：
  1. `Core.__init__` 末尾调用 `self.start()`，调度线程成为 Core 的自有部件；
     `interface/http.py` 删掉 reaper 线程。
  2. 引入 `_tick_lock`（调度器与调度器之间）与 store 锁（数据之间）两把锁，
     顺序固定为 **tick 锁 → store 锁**，绝不反向。
  3. store 锁**不再横跨整趟 pass**：子系统各自在写入处取锁，run 引擎只在一��� run
     的整步内持锁——那一步是「读—判—写」，必须原子。
  4. `_wake` 事件 + `_wake_count` 计数器替代固定 `sleep(0.1)`：计数器在 tick **之前**
     取走，事件在等待 **返回之后** 才清除，两处都不会吞掉一次唤醒。
  5. `AIRuntime.on_complete` 在任务进入终态时回调 `Core.wake()`。
- **异常与边界**：
  | 情形 | 行为 | 结果 |
  |---|---|---|
  | 同一 Core 的两处 tick 撞车 | `_tick_lock` 串行化 | 一趟 pass 一趟 pass 地跑 |
  | RPC 与 tick 同时在等锁 | RPC 只取 store 锁，tick 只取 tick 锁 | 不会互相等 |
  | 调度线程异常退出 | `_loop` 无兜底，线程为 daemon | 该 Core 不再推进（**已知边界**） |
  | `wake()` 在 tick 忙时到达 | 计数器累加，下一轮读到 | 唤醒不丢 |
  | `tick(wait=False)` 被别人占着 | 立即返回，不等待 | 调度器线程不被拖住 |
- **不做什么**：不引入优先级抢占、不改变 run 的准入规则
- **测试用例**：`tests/test_serve_startup.py::test_server_starts_stops_and_reports_its_port`、
  `tests/test_scheduler.py`、`tests/test_execution_loop.py`

### DDS-030 详细设计：共享连接上的事务由一个上下文管理器拥有
- **实现**：ARC-022
- **文件 / 符号**：`aios/infra/database/store.py::Store.transaction`、
  `aios/control/admin.py::Admin._apps_uninstall`、`aios/control/releases.py::Releases`、
  `aios/control/router/objects.py::ObjectsRouter`、`aios/services/knowledge/documents.py::Documents`
- **来源**：把 store 锁横跨整趟 pass 之后，`BEGIN IMMEDIATE` 与锁的边界不再一致
- **问题**：平台只有一条 `sqlite3.Connection`，靠一把锁串行化。手写的
  `BEGIN IMMEDIATE … COMMIT` 只有在**整块**都在同一把锁内才是原子的。原先不是：
  两个线程可以同时在这条连接上开着事务，第二个 `BEGIN` 要么报
  「cannot start a transaction within a transaction」，要么把自己的写**插进**第一个
  线程的事务里一起提交——数据库于是装着一次操作的一半和另一次操作的一半。
- **处理步骤**：
  1. 新增 `Store.transaction()` 上下文管理器，同时拥有锁与事务：锁全程持有，
     事务是 `IMMEDIATE`（写锁提前取，两个写者会在 `BEGIN` 处快速失败而不是写到一半）。
  2. 嵌套按**线程**计数（`_depth` 是 `threading.local`）：内层 `transaction()` 加入外层
     而不是发第二个 `BEGIN`；只有开事务的那个线程负责 COMMIT/ROLLBACK。
  3. 回滚失败不得替换原始异常：ROLLBACK 的 `sqlite3.Error` 被吞掉，原异常重新抛出。
  4. 五处手写事务改为 `with store.transaction():`。
- **异常与边界**：
  | 情形 | 行为 | 结果 |
  |---|---|---|
  | 内层块失败 | 外层回滚 | 内层不提交，外层一并回滚 |
  | 外层块失败 | 回滚并重抛 | 原异常保留 |
  | ROLLBACK 本身失败 | 吞掉回滚错误 | 原异常照常抛出 |
  | 另一线程开事务 | 阻塞在 store 锁 | 不会交错进本线程的事务 |
- **不做什么**：不改变事务的边界语义，只把边界与锁绑在一起
- **测试用例**：`tests/test_capacity_limits.py::test_concurrent_finishes_and_cancellations_do_not_interleave`、
  `tests/test_core.py::test_uninstall_leaves_no_row_of_the_installation_anywhere`

### DDS-031 详细设计：run 事件树有上限，且只裁最旧的事件
- **实现**：ARC-020
- **文件 / 符号**：`aios/agent/runs/engine.py::Runs._trim_events`、`RUN_EVENT_CAP`
- **来源**：`run_events` 表按安装封顶（512 棵树），但**事件日志本身没有上限**
- **问题**：每一步都写一行事件，一个跑三十步的 run 留下三十行，比 run 本身活得还久。
  跑过几百个长 run 的安装会积攒十万行事件，全部计入安装的状态预算——预算被没人
  读得懂的历史吃掉，长驻安装最终拒绝自己的写入。
- **处理步骤**：
  1. 每棵树的事件上限 `RUN_EVENT_CAP = 200`，**按树**裁剪：一棵吵闹的树不能挤掉
     另一棵树的��史。
  2. **先计数、后删除**：删除是写操作，而库是 `synchronous=FULL`，每次写都是一次
     fsync。无条件删除让「记录一条事件」的代价变成每事件一次 fsync——而这正是
     计数所避免的。
  3. 裁掉最旧的事件：轨迹是从游标**向前**读的，解释 run 如何结束的那几条才是值得留的。
- **异常与边界**：
  | 情形 | 行为 | 结果 |
  |---|---|---|
  | 树内事件 ≤ 上限 | 只计数，不写 | 零额外 fsync |
  | 树内事件 > 上限 | 删到剩 200 条 | 保留最新事件 |
  | 另一棵树事件满 | 不受影响 | 裁剪按树隔离 |
- **不做什么**：不改变事件的内容与顺序，不做跨树淘汰
- **测试用例**：`tests/test_run_history_eviction.py`、`tests/test_long_output.py`

### DDS-032 详细设计：run 步进中的原子性与不重复写
- **实现**：ARC-022
- **文件 / 符号**：`aios/agent/runs/engine.py::Runs.tick/submit/charge/settle/save`、
  `aios/models/tasks.py::AIRuntime.submit/_complete`、`aios/control/broker.py::ResourceBroker.acquire`
- **来源**：把准入闸门从 2 放宽到 32 之后，三处原本罕见的竞争变成可达
- **问题与处理步骤**：
  1. **幂等键的查与插必须是一步**（`Runs.submit`）。原先查完再插，中间没有锁：
     两个线程都判定键不存在，后插入者撞唯一约束，调用方看到裸的
     `sqlite3.IntegrityError` 而不是它要的 run。查与插现在同在 store 锁内，
     输掉竞争的一方拿到赢家创建的 run。
  2. **预算的读与写必须是一步**（`Runs.charge` / `settle`）。两个共享同一个 root 的
     run（子 run 就 charge 到 root）可以同时读到同一份 usage、同时认为还有余额、
     然后同时写——后一次写丢掉前一次，于是 run 为一次调用付了两次的钱，
     root 可以精确地多花「两个线程争用的那一份」。
  3. **租约的配额检查与发放必须是一步**（`ResourceBroker.acquire`）。原先两个线程
     都能数到有余量、都发一份租约，`max_leases` 就成了建议值而非约束。
  4. **tick 里的行必须读成 `dict`**（`Runs.tick`）。`sqlite3.Row` 不能就地更新，
     于是 tick 改完状态后仍在用那份旧副本，执行器再把旧状态写回去——被提升为
     `running` 的 run 在同一趟 tick 里被降回 `queued`，终其一生都是 `queued`；
     准入闸门数的是 `running`/`waiting`，于是它数不到这个 run，
     `max_active_runs` 从未被强制执行。
  5. **`save` 只在真的变了时写**（`Runs.save`）。一步在等待模型调用时会被每个 tick
     重新进入，原先每次都重写同样的 checkpoint，而库是 `synchronous=FULL`——
     一排等着的 run 把调度器一半的时间花在写本来就正确的行上。
     `updated` 不再被这种重入戳动：它意味着「这个 run 有进展」，而没有进展的重入不是。
- **异常与边界**：
  | 情形 | 行为 | 结果 |
  |---|---|---|
  | 同一幂等键并发提交 | 输者复用赢者的 run | 不再抛裸 IntegrityError |
  | 同一键但请求不同 | `CONFLICT` | 键复用仍被拒绝 |
  | 并发 charge 同一 root | 临界区内读改写 | 不超支、不丢账 |
  | 并发 acquire 同一资源 | 临界区内检查并发放 | 不超发租约 |
  | tick 中途 run 被取消 | 行在锁内重读 | 已取消的 run 不会复活 |
  | `save` 时 run 已不存在 | 直接返回 | 不写不存在的行 |
- **不做什么**：不改变预算语义、不改变幂等键的规则
- **测试用例**：`tests/test_capacity_limits.py::test_concurrent_finishes_and_cancellations_do_not_interleave`、
  `tests/test_run_history_eviction.py::test_crossing_the_cap_evicts_rather_than_refuses`、
  `tests/test_queue_starvation.py::test_runs_stuck_behind_a_full_queue_still_time_out`

### DDS-033 详细设计：会话压缩按位置选取，按名称判定凭据
- **实现**：ARC-019
- **文件 / 符号**：`aios/agent/sessions/sessions.py::Sessions.compact/get/_summary_refs`、
  `aios/policy/guardrails.py::_CREDENTIAL_PATTERN`
- **来源**：两个「看起来在工作、其实没有」的缺陷
- **问题与处理步骤**：
  1. **压缩用 `id(m)` 选消息**——`id()` 是内存地址，复制一份列表地址就变了，
     于是选择静默地什么都没留下，压缩变成空操作并报「nothing left to compact」。
     改为按**位置**选取：位置才是「最后 N 条」真正的含义。
  2. **会话过期只由清扫器记录**——`get()` 读回的行在清扫器跑到之前一直说 `active`，
     问一个早已过期的会话得到「还活着」。**deadline 才是事实，清扫器只是记账**。
  3. **摘要的 refs 被读两遍**——`get()` 要读一次判断是否已脱敏，`prepare()` 调完
     `get()` 再读一次。改为一次读取、随参数传下去。
  4. **凭据回显按子串匹配**——`tokenizer`（词表）、`secretary`（人）、`max_tokens`
     （平台自己的字段名）全被拦下。一个会被普通英文触发的护栏，是运维会关掉的护栏，
     而关掉的护栏什么都不保护。改为按**词**匹配：单数词不得被字母延续，
     复数形式只认整名。
- **异常与边界**：
  | 情形 | 行为 | 结果 |
  |---|---|---|
  | 压缩后无可保留消息 | `CONTEXT_LIMIT` | 语义与原来一致 |
  | 会话已过期但清扫器未跑 | `get()` 报 `expired` | 状态与事实一致 |
  | 摘要来源被吊销 | 摘要显示脱敏占位 | 不可信来源不得当指令 |
  | 输出含 `tokenizer` / `secretary` | 不拦 | 不误伤普通英文 |
  | 输出含 `db_secret` / `user_password` | 拦 | 复合名下的凭据仍被拦下 |
  | 输出含 `max_tokens` | 不拦 | 平台不拦自己的词汇 |
- **不做什么**：不改压缩的保留条数规则、不改护栏的其余五条
- **测试用例**：`tests/test_governance.py::test_credential_echo_matches_a_credential_under_any_name`、
  `tests/test_governance.py::test_credential_echo_does_not_block_words_that_merely_contain_one`、
  `tests/test_context_compaction.py`

### DDS-034 详细设计：卸载不留残行，追踪配置进程级且可关闭
- **实现**：ARC-019
- **文件 / 符号**：`aios/control/admin.py::Admin._apps_uninstall`、
  `aios/services/bus.py::Bus.uninstall`、`aios/infra/trace.py::enable/disable/environment_sink`
- **来源**：运维面：卸载后的安装仍在指标与审批队列里出现
- **问题与处理步骤**：
  1. **卸载漏表**——`reason_notes`（按 owner 键）与 `approvals`（按 owner 键）不在删除
     列表里，卸载后这两张表里该安装的行永远留着；`admin.approvals.list` 仍显示一个
     已经不存在的应用在等审批，运维还能去处理它。补进删除列表，并按各自的键列删除。
  2. **追踪配置是线程局部**——平台长出调度线程后，run 引擎的决策（进入哪一步、
     提交了哪个模型调用、run 怎么结束）全在那个线程上做，线程局部配置意味着那个
     线程**什么都不记**：trace 里有 dispatch 的来龙去脉，没有 run 本身。
     改为进程级（环形缓冲本来就是跨线程共享且有锁保护的）。
  3. **file sink 泄漏文件描述符**——句柄在 sink 建立时打开，此后没人能关它，
     每开一次 tracing 的 Core 泄漏一个 fd，测试里建几个 Core 就把描述符用光。
     `disable()` 现在会关掉 sink 持有的句柄；关句柄失败不得阻止追踪停止。
- **异常与边界**：
  | 情形 | 行为 | 结果 |
  |---|---|---|
  | 卸载后查 approvals / reason_notes | 行数为 0 | 不再有孤儿行 |
  | 两个 Core 同时开着追踪 | 共享一份配置 | 进程级配置，一处关闭全部关闭 |
  | sink 的 `close()` 抛异常 | 吞掉 | 追踪照常停止 |
  | 追踪关闭后读环形缓冲 | 仍可读 | 关闭只停记录，不清历史 |
- **不做什么**：不改追踪事件的词汇与脱敏规则
- **测试用例**：`tests/test_core.py::test_uninstall_leaves_no_row_of_the_installation_anywhere`、
  `tests/test_trace.py::test_a_file_sink_releases_its_handle_when_tracing_stops`、
  `tests/test_trace.py::test_a_traced_run_names_the_steps_it_took`

### DDS-035 详细设计：忙等待的扫描器必须看得见变量边界
- **实现**：ARC-019
- **文件 / 符号**：`tests/test_long_output.py::drain`、
  `tests/test_core.py::wait_settled`（既有）、扫描脚本 `.scratch/scan_waits2.py`
  （临时脚本，按 AGENTS.md §4.1 不入版本控制）
- **来源**：DDS-028 声称已收敛全部忙等待，扫描器却报「0 处残留」
- **问题**：扫描器的正则是 `range\(\d+\)`，**只匹配字面量**。以参数作为边界的循环
  （`for _ in range(ticks)`）对它不可见——而 `tests/test_long_output.py::drain` 正是这一种，
  于是它在「清除全部忙等待」的那一轮里活了下来。**报告零的扫描器，其价值等于它的
  覆盖率，而覆盖率是会悄悄腐烂的。**
- **处理步骤**：
  1. `tests/test_long_output.py::drain` 改用 `wait_settled`，状态元组**保持原样**
     （不加入 `interrupted`——这个文件的 run 不会到达该状态）。
  2. 扫描脚本改为用 `ast` 解析，不再逐行读：匹配**任何**边界与任何循环变量。
  3. 只看**循环自己的**函数体：进入 `if`/`try`/`with`，但不进入嵌套循环或嵌套函数
     ——后者根本不随外层循环执行。原先逐行读法会把「体内恰好含有一个（带 sleep 的）
     内层轮询」的外层循环误报成忙等待。
  4. 内层轮询有自己的 `sleep` 时不算忙等待；这正是内层安全的那个条件。
- **异常与边界**：
  | 情形 | 行为 | 结果 |
  |---|---|---|
  | 边界是变量或参数 | 匹配 | 不再漏 |
  | 体内含带 sleep 的嵌套轮询 | 内层不算忙等待 | 不误报 |
  | 体内含不带 sleep 的嵌套轮询 | 内层算忙等待 | 仍被抓到 |
  | 文件语法错误 | 报 PARSE ERROR | 不静默跳过 |
- **扫描器本身经过验证**：把 `drain` 临时改回忙等待形态，扫描器报 1 处；改回后报 0 处。
  一个报零的扫描器，只有在它确实能报非零时才可信。
- **不做什么**：不改变任何测试的断言与期望值
- **测试用例**：`tests/test_long_output.py::test_a_failed_subtask_degrades_to_a_placeholder_segment`、
  `tests/test_long_output.py::test_subtasks_run_as_ordinary_child_runs_and_are_charged_to_the_root`
  （全量套件 655 项，连续 3 次运行结果一致）

### DDS-036 详细设计：可路由的方法必须真的能应答
- **实现**：ARC-019
- **文件 / 符号**：`aios/control/router/capabilities.py::CapabilitiesRouter.handle`、
  `tests/test_catalog.py::test_the_capability_list_can_actually_be_produced`
- **来源**：本轮用 `pyflakes` 全量扫描时发现 `undefined name 'describe'`
- **问题**：`capabilities.list` 调用了 `describe()` 却**没有导入**它，于是每次调用都抛
  `NameError: name 'describe' is not defined`。该方法此前**从未被任何测试调用过**——
  目录测试只检查「这个方法在目录里」与「它的权限字段合法」，没有任何一处真的调它。
  于是一个**可路由、被广告、且必然报错**的方法长期存在。
  这个失败形态尤其难认：`NameError` 出现在路由器的深处，不是契约里的错误码，
  上层的错误处理不会把它当成「这个方法没实现」。
- **处理步骤**：
  1. `aios/control/router/capabilities.py` 补 `from ...infra.catalog import describe`。
  2. 新增回归测试：**真的调用** `capabilities.list`，并断言它返回非空、每项都带
     `name` 与 `permission`、且平台路由的方法出现在平台广告的列表里。
  3. 该测试经反向验证：临时移除那一行 import，测试立即失败（`NameError`）。
- **异常与边界**：
  | 情形 | 行为 | 结果 |
  |---|---|---|
  | 方法可路由但缺 import | `NameError` | **本轮修复的缺陷** |
  | 方法被调用但返回空列表 | 断言失败 | 空列表不算「能应答」 |
  | 列表项缺 `name`/`permission` | 断言失败 | 工具选择器读的就是这两项 |
  | 分层规则 | `control/router` → `infra/catalog` | `tests/test_layering.py` 通过 |
- **不做什么**：不改变目录内容、不改变方法的权限语义
- **测试用例**：`tests/test_catalog.py::test_the_capability_list_can_actually_be_produced`、
  `tests/test_layering.py::test_no_upward_imports`

### DDS-037 详细设计：报告进程状态之前，先确认进程还在
- **实现**：ARC-022
- **文件 / 符号**：`aios/control/core.py::Core._reap_exited`、
  `aios/control/core.py::Core.tick`、`aios/control/core.py::Core._dispatch`
- **来源**：把调度器从 `dispatch` 移出之后，`test_android_host` 失败
- **问题**：调度器原本住在 `dispatch` 里，因此**每次 RPC 都会顺带跑一趟 tick**，
  而 tick 里有「回收已退出的进程」这一步。安卓宿主切换用户（`adb.user` 10）后，
  应用必须停掉；这条检测就走 `supervisor.exited()`，而测试在切换用户**之后**紧接着
  读 `app.self`，指望这次读取顺带完成回收。

  调度器移出 `dispatch` 之后，`app.self` 不再顺带 tick，于是这次读取报告的是
  **认证那一刻的旧状态**：`foreground`，而进程其实已经没了。
  这个缺陷此前被掩盖了——`cryptography` 未安装，`test_android_host` 根本没有跑过。
- **处理步骤**：
  1. 把「回收已退出的进程」从 tick 里抽出为 `Core._reap_exited()`，两处调用。
  2. 除调度器外，**报告应用状态的那条路径**（`app.self`）也调用它。
  3. 回收后**重读该应用的行**：认证时取到的 `app` 副本仍写着 `foreground`，
     而回收刚把它改成 `stopped`。
- **理由**：这个检测回答的是「**进程还在吗**」，而答案的用处在于**读状态的人**。
  调度器每 0.5 秒问一次只是碰巧——在两次询问之间读状态的调用方，看到的是一个
  已经退出却仍被报成在运行的进程。检测的触发条件应当是「有人要读状态」，而不是
  「周期到了」。
- **异常与边界**：
  | 情形 | 行为 | 结果 |
  |---|---|---|
  | 进程仍在运行 | `exited()` 返回空 | 幂等，不改任何状态 |
  | 进程已退出 | 撤销租约、挂起 run、置 `stopped` | 状态与事实一致 |
  | 安卓用户已切换 | 停掉 guest 里的包 | 应用被停 |
  | 回收后读状态 | 重读行 | 报的是回收后的状态 |
  | `store.lock` 已被持有 | RLock 可重入 | 不会自锁 |
- **不做什么**：不改变回收本身的语义、不改变 `supervisor.exited()` 的判定
- **测试用例**：`tests/test_android_host.py::test_signed_apk_deployment_lifecycle_and_uninstall`、
  `tests/test_core.py`、`tests/test_serve_startup.py`

### DDS-038 详细设计：状态转移读存储态，合成态只给调用方看
- **实现**：ARC-022
- **文件 / 符号**：`aios/agent/sessions/sessions.py::Sessions.transition`、
  `aios/agent/sessions/sessions.py::Sessions.get`、
  `aios/agent/sessions/sessions.py::Sessions.tick`
- **来源**：DDS-033 为会话加了「按截止时间合成 `expired`」之后，`serve` 启动即崩
- **问题**：`Sessions.get()` 会为「截止时间已过、但扫除器还没记账」的会话合成
  `expired` 状态 —— 这是对的：调用方不该被告知一个已经过期的会话还活着。
  但 `Sessions.transition()` 的守卫读的**也是这个合成值**：

  ```python
  old = self.get(app, session_id)["state"]
  require(... and old in ("active", "suspended"), "INVALID_STATE", "session is terminal")
  ```

  而扫除器要做的恰恰是 `active` → `expired` 这一步。于是守卫看到的是一个
  「已经过期」的会话，判定它是终态，**拒绝执行它唯一存在的理由**。

  失败形式比「拒绝」更糟：这个异常抛在**调度器线程**上，而调度器循环没有任何
  `try`，线程就此结束，而没有任何东西会重启它。平台随即静默地停止推进——
  run 不再前进、会话不再过期、超时不再触发——HTTP 服务却还在应答，
  于是每一种症状都像「一台健康的服务器丢了一个 run」。

  触发条件是确定性的：任何一次用旧数据库启动服务，只要有一个会话的 TTL 在
  服务停机期间过期，第一次扫除就会撞上它。
- **处理步骤**：
  1. 守卫改为读 `session_state.state`（**存储态**），而不是 `get()` 的合成态。
  2. 对外的 `get()` 继续合成 `expired` —— 那个修复本身是对的，不动。
  3. 补一条测试：断言过期被**记账**，且过期会话**仍然不可恢复**。
- **理由**：这是两个不同的问题。
  「这个会话现在是什么状态」包含截止时间；「这个会话还能不能改状态」不包含。
  把前者用作后者的判据，等于把一条唯一出路堵死。
- **异常与边界**：
  | 情形 | 行为 | 结果 |
  |---|---|---|
  | TTL 已过、未记账 | 守卫读存储态 `active` | 扫除成功，记账为 `expired` |
  | 已记账为 `expired` | 守卫读存储态 `expired` | 拒绝转移，仍是终态 |
  | 已记账为 `closed` | 守卫读存储态 `closed` | 拒绝转移，仍是终态 |
  | idle 超时 | 存储态仍是 `active` | 不受影响（`get()` 不合成 idle 过期） |
  | 调用方读状态 | 仍返回合成的 `expired` | 调用方看到真相 |
- **不做什么**：不改变会话状态机本身（`active/suspended/closed/expired` 四态不变）、
  不让 `expired` 可恢复（契约 `contracts/06-platform-services.md` 明确要求）
- **测试用例**：`tests/test_platform.py::test_a_session_whose_deadline_passed_while_the_platform_was_down_is_swept`、
  `tests/test_platform.py::test_an_expired_session_stays_terminal`

### DDS-039 详细设计：调度器的一轮失败不得带走线程，也不得吃掉其它子系统
- **实现**：ARC-022
- **文件 / 符号**：`aios/control/core.py::Core._loop`、
  `aios/control/core.py::Core.tick`、`aios/control/core.py::Core._scheduler_failed`
- **来源**：DDS-038 的异常暴露出来：调度器线程没有 `try`
- **问题**：后台线程死掉是最坏的失败形态 —— **没有任何东西报告它**，
  而它的缺席被误读成「没事可做」。`Core.start()` 只在 `self._scheduler is None` 时启动
  调度器，而线程异常退出后 `self._scheduler` 仍持有那个已死的对象，所以它永远不会被重启。

  而且这不只是「线程死了」：一轮 tick 里跑着运行引擎、会话存储、向量索引、
  网络服务和平台总线，**它们之间没有任何隔离**。任何一个抛异常，
  这一轮就到此为止 —— 它**后面的**子系统根本没有被轮到。
  于是一个会话记不上账，表现出来的是「整个平台都不动了」。
- **处理步骤**：
  1. `Core.tick` 里每个子系统的 tick **各自**包一层 `try`：
     一个子系统失败，不影响其它子系统轮到自己。
  2. `Core._loop` 整个循环体包一层 `try`：失败被记录，循环继续。
     这一层覆盖的是 tick 之外的事（计算最近截止时间、等待唤醒）。
  3. 失败被**记录**：写日志（类型与错误码，不写可能引用调用方输入的 message），
     并发一条 `scheduler.pass_failed` 追踪事件。
- **理由**：子系统之间是独立的 —— 运行引擎不需要会话扫除器先跑过，
  平台总线也不需要网络服务先跑过。所以一个失败不得让其它子系统失去这一轮。
  而「记录下来」和「继续跑」同样重要：静默地继续和一个死掉的线程一样，
  因为症状都是「平台不再推进」。
- **异常与边界**：
  | 情形 | 行为 | 结果 |
  |---|---|---|
  | 某个子系统的 tick 抛异常 | 记日志 + 追踪，其余子系统照常 | 只有这一个子系统停摆 |
  | 计算截止时间抛异常 | 循环体捕获 | 线程存活 |
  | 异常发生在 `tick` 之外 | 循环体捕获 | 线程存活 |
  | 记录本身抛异常 | `_scheduler_failed` 内的 `trace` 不抛 | 不会二次失败 |
  | `store.lock` 被持有 | 沿用既有锁序 | 不会自锁 |
- **不做什么**：不改变任何子系统的 tick 语义、不吞掉异常（异常仍然被记录）、
  不在失败时重启调度器（线程不死，不需要重启）
- **测试用例**：`tests/test_platform.py::test_a_failing_pass_does_not_take_the_scheduler_down`、
  `tests/test_platform.py::test_a_failure_outside_the_sweeps_still_does_not_take_the_scheduler_down`




### DDS-040 详细设计：PDF 解析 worker 在强制不了的限制上不得自杀
- **实现**：ARC-022
- **文件 / 符号**：`aios/services/isolate/parser_worker.py::main`
- **来源**：`tests/test_platform.py::test_pdf_docx_parsers_and_summary_lineage`
  自 2026-10-09 起一直失败，被记录为「pypdf 版本问题，与本仓库代码无关」。
  装上 `cryptography`、`test_android_host.py` 第一次真正跑起来、DDS-037 那个被掩盖
  的回归浮出之后，这条「已知失败」成了环境里唯一剩下的一个——重新查了它。
- **问题**：worker 子进程的第一件事是给自己上资源限制。在 macOS 上
  `setrlimit(RLIMIT_AS, 512 MiB)` **必然抛 `ValueError`（current limit exceeds
  maximum limit）**——macOS 一直把 `RLIMIT_AS` 和 `RLIMIT_RSS` 的硬上限放在无穷大，
  并且**不允许调低**。异常发生在任何 `try` 之前，worker 收尾退出（退出码 1），
  主进程把空 stdout 读成解析失败，于是**这台机器上每一个 PDF 摄取都成了
  `INVALID_DOCUMENT`**。那个「已知的 pypdf 版本问题」从来不是 pypdf 的事，
  worker 在 `import pypdf` 之前就已经死了。
- **处理步骤**：
  1. 两个限制各试各的：`RLIMIT_CPU` 与 `RLIMIT_AS` 包在同一轮循环里逐个
     `setrlimit`，可设则设，`ValueError`/`OSError` 则跳过。
  2. Linux 上两个限制照常生效（实测可设）；Windows 走 Job Object 分支，不受影响。
- **理由**：一个限制在某个平台上设不了，是平台的边界，不是解析失败。
  worker 的资源预算（页数、字节数、超时、退出码）其余全部由
  `parse_pdf_isolated` 与任务预算承担；把「能强制几项就强制几项」当作成功，
  把「无法强制某一项」当作崩溃，等于在 macOS 上永远不解析 PDF。
- **异常与边界**：
  | 情形 | 行为 | 结果 |
  |---|---|---|
  | Linux 上设 `RLIMIT_AS` 失败 | 不发生（实测可设）；若发生则跳过 | CPU 限制仍在 |
  | macOS 上设 `RLIMIT_AS` | 跳过（系统不允许调低） | CPU 限制生效，PDF 正常解析 |
  | Windows | 走 Job Object 分支，不进这个循环 | 不受影响 |
  | worker 超时 / 输出超限 | 主进程照旧报 `INVALID_DOCUMENT` | 语义不变 |
- **不做什么**：不放宽主进程侧的任何预算（512 KiB 文档、64 页、256 KiB 文本、
  10 s 超时原样保留）；不引入平台分支（`sys.platform` 判断）——轮询尝试本身
  就是平台无关的。
- **测试用例**：`tests/test_platform.py::test_the_pdf_worker_extracts_text_on_this_platform`
  （直接调用 worker，不经过 ingest 路径——失败只可能来自 worker 本身；
  端到端路径由 `test_pdf_docx_parsers_and_summary_lineage` 继续覆盖）。

### DDS-041 详细设计:模型包——打包、校验与登记
- **实现**:ARC-023
- **文件 / 符号**:`aios/models/packages.py::pack_model/install/list_packages/remove_package`
- **来源**:差距分析第一梯队第 1 项;Ollama blob+manifest 形态;现有 `infra/package/bundle.py` 的路径与签名纪律
- **问题**:模型只是一段配置(base_url+model);没有包格式、没有版本、没有防篡改——
  「模型是 OS 资源」无物可指。且 `contracts/04` 已自列为缺口。
- **处理步骤**:
  1. `model-package.json` manifest(字段封闭):`{name, family, parameters, quantization, license, target_soc, sdk_version, blobs:[{path,bytes,sha256}]}`;blobs 内容寻址(sha256)。
  2. `pack_model` 生成 zip(model-package.json + blobs/);`sign` 复用 Ed25519 trust_keys。
  3. `install(data)`:复用 `_read_package` 的路径/符号链接/重复条目纪律,校验 inventory、签名与 app 前缀;登记 `model_packages` 表(digest 主键,name/staging 状态)。
  4. `remove_package`:仅 `unloaded` 状态可移除。
- **理由**:包格式是 AI 资源内核的地基——没有它,装载/驱逐/OTA 都没有对象。签名沿用 apps 的信任体系,不发明第二个。
- **异常与边界**:
  | 情形 | 行为 | 结果 |
  |---|---|---|
  | blob 散列不符 | `INTEGRITY_ERROR` | 拒绝,无半登记 |
  | 未信任发布者 | `UNTRUSTED_PUBLISHER` | 与 apps 同规则 |
  | target_soc 与本机不符 | 仍可安装(staged),load 时拒绝 | 车队制品可先分发 |
  | remove 已装载包 | `INVALID_STATE` | 先 unload |
- **不做什么**:不做 blob 去重/硬链接/分段上传;不改 models.example.json 的 profile 形状
- **测试用例**:`tests/test_model_packages.py::test_package_install_tamper_and_removal`
### DDS-042 详细设计:模型实例状态机与分级驱逐
- **实现**:ARC-023
- **文件 / 符号**:`aios/models/manager.py::ModelManager.load/unload/status/evict`
- **来源**:差距分析第一梯队第 2+6 项;Triton model management;vLLM sleep mode
- **问题**:没有"装载"概念;多模型驻留无预算——最坏情形是配置 16 个云端 profile 也不占资源,但一旦有本地实例,显存无人管。
- **处理步骤**:
  1. `ModelManager` 持有 `instances`(包 digest→状态)与租约计数。
  2. 状态机:unloaded→loading→loaded→unloading→unloaded;转移各发 trace 事件。
  3. `load(model, params)`:校验包存在与本 SoC 匹配;`InlineLocalBackend` 即装即用(加载为驻留字节)。
  4. 驻留预算:meta 键 `model.residency_budget_bytes`(默认 8 GiB);`residency()` 报告当前驻留与预算。
  5. `evict()`:超限时按(unloaded<idle<background<foreground)排序,驱逐最低级别并加锁数;事件 `model.evicted`;foreground 需 force=True。
- **理由**:状态机与预算分离:状态机管"装了没有",预算管"装得下吗"。合并会导致驱逐不可见。
- **异常与边界**:
  | 情形 | 行为 | 结果 |
  |---|---|---|
  | 重复 load 已 loaded | 幂等返回 | 不重复计费 |
  | load 失败(包损) | 回 unloaded,error 可见 | 不半开 |
  | evict 无可逐实例 | 返回 insufficient | 调用方分支 |
  | budget 调小至当前驻留以下 | 下一次 evict 收敛 | 不立即抢占 |
- **不做什么**:不做 GPU handle 抽象、不做 NPU 页共享、不做跨进程 residency
- **测试用例**:`tests/test_model_packages.py::test_model_instance_lifecycle_and_eviction`
### DDS-043 详细设计:LocalInferenceBackend 协议与 InlineLocalBackend
- **实现**:ARC-023
- **文件 / 符号**:`aios/models/local_backend.py::LocalInferenceBackend/InlineLocalBackend`
- **来源**:差距分析第一梯队第 3 项;LM Studio 引擎可插拔;现有 backend 协议
- **问题**:`create_backend` 名义开放实际只有 openai;本地引擎没有接口位,接 llama.cpp/Genie 无从谈起。
- **处理步骤**:
  1. 协议=现有 backend duck-type(name/revision/capabilities/generate/generate_messages/embed/stream_generate/agent_step)。
  2. `InlineLocalBackend`:规则式(计算 prompt 的 sha256 取模决定回应文本;embedding=确定性 hash 向量);capabilities={generation, embedding}。
  3. `create_backend kind=local`:按 params 构造,revision 必填。
  4. 测试:三后端同一 generate/embed/stream 测试集。
- **理由**:先立协议位,再接引擎;反过来(先接一个引擎)会把该引擎的形状变成事实标准。
- **异常与边界**:
  | 情形 | 行为 | 结果 |
  |---|---|---|
  | 协议缺方法 | `NOT_SUPPORTED`(tasks.submit 已检查) | 不伪造 |
  | kind=local 无 revision | `INVALID_ARGUMENT` | 拒绝 |
- **不做什么**:不做 prompt cache、不做 token counting API
- **测试用例**:`tests/test_local_backend.py::test_three_backends_same_semantics`
### DDS-044 详细设计:AudioAdapter 注入点
- **实现**:ARC-024(配套)
- **文件 / 符号**:`aios/infra/audio.py::AudioAdapter`;`aios/control/router/sensing.py`
- **来源**:差距分析第一梯队第 4 项;`VehicleAdapter` 同构
- **问题**:`audio.recognize/speak` 硬编码模拟;真实引擎无接入口。
- **处理步骤**:
  1. Protocol:`{name, transcribe(content_bytes, mime)->{text,confidence}, synthesize(text)->{content_bytes,mime}}`。
  2. Core 构造参数 `audio=None`;注入则 `SensingRouter` 调适配器,结果无 `simulated` 标记。
  3. 未注入保持 SimulatedMedia,`quality=="simulated"` 语义不变。
  4. 适配器异常 → `AUDIO_BACKEND_FAILED`(AiosError),原样上抛。
- **理由**:与 vehicle 同构——门禁在 router,读数在设备;换读数不需要换门禁。
- **异常与边界**:
  | 情形 | 行为 | 结果 |
  |---|---|---|
  | 适配器抛错 | `AUDIO_BACKEND_FAILED` | 不吞,不回落模拟 |
  | 未注入 | `quality=="simulated"` | 自报 |
- **不做什么**:不做流式 ASR(WebRTC 级)、不做扬声器路由
- **测试用例**:`tests/test_local_backend.py::test_injected_audio_adapter_is_used`
### DDS-045 详细设计:POST /v1/stream(SSE 数据平面)
- **实现**:ARC-024
- **文件 / 符号**:`aios/interface/stream.py::StreamHandler`;`aios/interface/http.py::Server`
- **来源**:差距分析第二梯队第 8 项;`stream_generate`/`task.delta` 已有但端外不可达
- **问题**:token 增量写进了 events 表(events.poll 可见),但没有流式端点;外部调用方只能轮询。
- **处理步骤**:
  1. `POST /v1/stream` body `{task_id}`;Authorization 定位凭据(与 /v1/rpc 同规则)。
  2. 校验:凭据存在、guard_task 通过、`ai.generate` 在 grants。
  3. 推送:轮询 events 表(seq>cursor,type=="task.delta" AND data.task_id==task_id),每帧 `event: delta\ndata: {text}`;无事件时心跳注释帧;终态 → `event: done` 携带最终 state/result,关闭。
  4. Content-Type: `text/event-stream`;每帧 flush。
- **理由**:复用 events 表的既有可见性规则与删除纪律,不新造第二事件流。
- **异常与边界**:
  | 情形 | 行为 | 结果 |
  |---|---|---|
  | 鉴权失败 | 401 + error 帧 | 不建立流 |
  | task 不属于调用者 | 403 | 同 |
  | task 已终态 | 立即 done 帧 | 不报错 |
  | 客户端断开 | 停推,连接清理 | 无泄漏 |
- **不做什么**:不做 WebSocket、不做双向流
- **测试用例**:`tests/test_stream.py::test_sse_stream_ordered_frames_and_done`
### DDS-046 详细设计:内置 stdio MCP server
- **实现**:ARC-024
- **文件 / 符号**:`aios/mcp_server.py::main`
- **来源**:差距分析第二梯队第 9 项;MCP spec 2025-06-18(本仓客户端已实现同版本)
- **问题**:AIOS 服务面只有 RPC;外部 agent(Claude 等)接入无门。
- **处理步骤**:
  1. stdio JSON-RPC:`initialize`(protocolVersion/客户端能力握手)→`tools/list`→`tools/call`。
  2. 工具集固定四个:`memory_query`、`knowledge_retrieve`、`vehicle_read`、`ai_generate`。
  3. 执行:每调用构造 dispatch 凭据(AIOS_TOKEN_FILE);无凭据/无 grant 拒绝。
  4. 不暴露 admin/simulator;未知工具 `METHOD_NOT_FOUND`。
- **理由**:stdio 与客户端闸门(admin.mcp.configure,方向=平台→外部)互不影响;
  凭据专用化让权限交点可审计。
- **异常与边界**:
  | 情形 | 行为 | 结果 |
  |---|---|---|
  | 无凭据 | initialize 拒绝 | 不握手 |
  | grant 缺失 | tools/call 报 `PERMISSION_DENIED` | 不伪造成功 |
- **测试用例**:`tests/test_mcp_server.py::test_stdio_server_handshake_and_permission`
### DDS-047 详细设计:进程预算(development 宿主 rlimit)
- **实现**:ARC-025
- **文件 / 符号**:`aios/control/supervisor.py::Supervisor._spawn`;`aios/services/isolate/process_host.py`
- **来源**:差距分析第二梯队第 7 项;`aios-app@.service` 自注;DDS-040 的 rlimit 平台事实
- **问题**:development 模式对带预算 manifest 直接拒绝,而它是默认模式;app_root 部署故事与预算不闭环。
- **处理步骤**:
  1. development + POSIX:memory_limit_mb→RLIMIT_AS,cpu_quota_percent→RLIMIT_CPU(百分比对 CPU 时间无意义,取每核时间片近似:cpu_quota%×1s 每秒上限的近似不可行——实际用 RLIMIT_NICE 拒绝,报告 `unavailable`);tasks_limit→不强制(进程级无意义)。
  2. RLIMIT_AS 设不进(如 macOS)→ 标记 `unavailable`,不崩溃(DDS-040 同纪律)。
  3. metrics 报告每个受管进程的预算生效来源(`systemd`/`rlimit`/`unavailable`)。
- **理由**:预算来源显式,是 DDS-040 的直接延续:能强制就强制,不能就报告。
- **异常与边界**:
  | 情形 | 行为 | 结果 |
  |---|---|---|
  | Linux RLIMIT_AS | 生效 | 来源 rlimit |
  | macOS RLIMIT_AS | 跳过 | 来源 unavailable |
  | Android | 显式拒绝带预算 manifest(现状) | 不伪造 |
- **不做什么**:不做 cgroup 直接操作、不做 Windows Job Object 应用化
- **测试用例**:`tests/test_process_budget.py::test_development_budget_enforced`
### DDS-048 详细设计:调度器 watchdog 自愈
- **实现**:ARC-025
- **文件 / 符号**:`aios/control/core.py::Core._watchdog`
- **来源**:差距分析第二梯队第 10 项;`core.py` 自注
- **问题**:调度线程死于不可恢复异常后,`start()` 因 `self._scheduler is not None` 不再启动。这是在途改动的既有边界(verification.md 已声明"本轮只处理 Exception")。
- **处理步骤**:
  1. watchdog daemon 线程:每 1s 检查 `self._scheduler.is_alive()`。
  2. 死亡→ `self._scheduler=None` → 复用 `start()` 重建;追踪 `scheduler.restart`。
  3. close 时先停 watchdog。
- **理由**:线程死掉不被重启是最坏的失败形态(同 DDS-048 自注);watchdog 只读状态,不碰 tick 锁。
- **异常与边界**:
  | 情形 | 行为 | 结果 |
  |---|---|---|
  | 线程存活 | 无动作 | 零竞争 |
  | 线程死亡 | 重建 | trace 可见 |
  | close 时 | watchdog 先停 | 不重建已关闭的 Core |
- **不做什么**:不做退避策略(1s 固定)、不做 restart 上限
- **测试用例**:`tests/test_scheduler.py::test_scheduler_restarts_after_kill`
### DDS-049 详细设计:热门禁
- **实现**:ARC-026
- **文件 / 符号**:`aios/infra/vehicle.py::SIGNAL_PERMISSIONS`、`aios/control/router/vehicle.py::VehicleRouter.admit`
- **来源**:差距分析第二梯队第 11 项;contracts/04 适配验证要求(热限制)
- **问题**:热管理缺失;适配验证要求已把它列为验收项。
- **处理步骤**:
  1. 信号词汇 + `vehicle.thermal.soc_celsius`(grant vehicle.state.read);模拟器默认 40.0。
  2. `admit`:读温度,≥meta 阈值(默认 70)→ `STATE_RESTRICTED`(推理/摄像头)。
  3. `enforce` 已有 AiosError 回收路径自动覆盖。
  4. 阈值可配置:meta 键 `safety.thermal_max_celsius`。
- **理由**:放 vocabulary + 一个 admit 检查,门禁/资源/事件全部复用存量。
- **异常与边界**:
  | 情形 | 行为 | 结果 |
  |---|---|---|
  | 温度达标 | 新推理/摄像头租约被拒 | 已有租约 enforce 回收 |
  | 无读数 | `STATE_UNAVAILABLE` | 失败而非假定 |
- **不做什么**:不抢进行中推理、不做滞回
- **测试用例**:`tests/test_core.py::test_thermal_admission_gate`
### DDS-050 详细设计:模型包与 OTA 契约立案
- **实现**:ARC-023(配套)
- **文件 / 符号**:`contracts/05-runtime-and-deployment.md`;`aios/control/core.py::system.support`
- **来源**:差距分析第二梯队第 12 项
- **问题**:`system_ota: False` 是硬编码;模型包托管在契约中无立案。
- **处理步骤**:
  1. contracts/05「签名部署、更新与回退」后新增小节:模型包 install(staged)/activate/remove;系统 OTA 保持 OEM 边界声明。
  2. `system.support` 增 `model_packages: staged-install-list-remove`;`system_ota` 保持 False 但附说明字段。
- **理由**:契约先行(AGENTS.md 阶段门),实现可以滞后但契约不缺席。
- **测试用例**:`tests/test_core.py::test_system_support_reports_model_packages`
### DDS-051 详细设计:VSS 语义映射与 vehicle.vss_map
- **实现**:ARC-026
- **文件 / 符号**:`aios/infra/vehicle.py::VSS_REGISTRY`;`aios/control/router/vehicle.py::vehicle.vss_map`
- **来源**:差距分析第三梯队第 13 项;contracts/04 "映射平台 signal 到 OEM/COVESA VSS 语义"
- **问题**:contracts/04 列了要求,无映射表。
- **处理步骤**:
  1. VSS 表:8 个 signal→{vss_path, unit, min, max}(Vehicle.VehicleSpeed/IsMoving/…, Vehicle.Cabin…)。
  2. `vehicle.vss_map`(无新权限,vehicle read grant)返回全表;适配器可声明 override(本 build 不接入,留接口)。
- **测试用例**:`tests/test_core.py::test_vehicle_vss_map`
### DDS-052 详细设计:system.idl 从目录自动生成接口 schema
- **实现**:ARC-027
- **文件 / 符号**:`aios/infra/idl.py::build_idl`;`aios/control/core.py::system.idl`
- **来源**:差距分析第三梯队第 14 项;catalog.py 的 params 元组已有名字
- **问题**:接口契约散文级;方法级 I/O 机器不可消费。
- **处理步骤**:
  1. params 表已有名字;按参数名启发式推断类型(含 `id`/`key`/`name`→string;`_ms`→integer;未知→{})。
  2. `system.idl` 返回 `{method:{type:"object",properties:{...},required:[...]}}`。
- **测试用例**:`tests/test_core.py::test_system_idl_covers_catalog`
### DDS-053 详细设计:judge 断言
- **实现**:ARC-027
- **文件 / 符号**:`aios/agent/definitions.py::dataset`、`aios/agent/runs/executors/evaluation.py`
- **来源**:差距分析第三梯队第 15 项
- **问题**:评测只有确定性断言;主观质量无从评估。
- **处理步骤**:
  1. dataset case 允许 `judge:{judge_prompt, min_score?}`;确定性断言仍然可用(两者不互斥)。
  2. 执行器:确定性断言全过后若声明 judge,调用一次裁判模型(prompt+case 输入+output),分数 0..1;`min_score` 缺省 0.7。
  3. 裁判计入 run 模型预算;失败记 error。
- **测试用例**:`tests/test_evaluation_trends.py` 追加或 `tests/test_local_backend.py`
### DDS-054 详细设计:自我托管(selfhost)
- **实现**:ARC-027
- **文件 / 符号**:`aios/selfhost.py::selfhost`;`aios/interface/cli.py::cmd_selfhost`
- **来源**:差距分析第三梯队第 16 项
- **问题**:治理文档是散文;平台不消费自己的规则。
- **处理步骤**:
  1. 本机 Core(admin token)建 collection `aios-governance`;contracts/*.md 与 docs/requirements/*.md 逐个 ingest(html 格式,名称=相对路径)。
  2. idempotency:digest 以 (相对路径+内容 sha256) 为基;相同 digest 幂等返回。
  3. 验收:retrieve 命中。
- **测试用例**:`tests/test_cli.py` 追加或 `tests/test_selfhost.py`
