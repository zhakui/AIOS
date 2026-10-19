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
