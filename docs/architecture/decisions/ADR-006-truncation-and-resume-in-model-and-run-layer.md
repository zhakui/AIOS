# ADR-006 截断与续写落在模型层与 run 层，不新建 TaskSplitter 编排器

- **状态**：接受
- **日期**：2026-10-13
- **相关需求**：SYS-003、SYS-004、SYS-005、SYS-006、SYS-007

## 背景

思考型模型（GLM5.3 / DeepSeek V4，`reasoning_content` 非空）把 `max_tokens` 配额同时消耗在
推理与回答上，长输出请求因此在半途被截断，而平台当前无法判定这件事：`finish_reason` 在
backend 层 0 处引用，只能靠「返回内容为空」间接推断，于是**内容非空的截断 100% 漏判**。

外部方案建议新建六个模块：`TokenBudgetManager`、`PromptManager`、`LlmClient`、
`TruncateDetector`、`ResumeManager`、`TaskSplitter`。逐项对照仓库现状后，其中四项与既有能力
重复。

## 决策

**采纳，但不按模块名落地。** 每个能力落在它已经所属的层：

| 外部方案的模块 | 本仓库的落点 | 理由 |
| --- | --- | --- |
| `LlmClient` | **不新建** —— `models/gateway.py` + `models/backends.py` | 已封装流式/非流式、`reasoning_content`、`usage`；再包一层只是转发 |
| `PromptManager` | **不新建** —— `agent/prompts/` | 指令文档已是资产，有摘要与 digest |
| `TokenBudgetManager` | **不另立配额** —— run 层既有 `budget/usage/guard()` | 另立一套会让「一次 run 的成本上界」有两个真值 |
| `TruncateDetector` | **新建** `infra/truncation.py` | 截断是模型层事实：只有它看得见 `finish_reason` 与 `usage` |
| `ResumeManager` | **新建逻辑，落 `_model_task`** | 续写是「重做同一步骤」，由 run 层负责，模型层只提供判定 |
| `TaskSplitter` | **不新建** | 见下 |

## 否决 TaskSplitter 的理由

1. **与既有 DAG 重复。** AGENTS.md §1 规定「工作流只允许声明式 DAG + 白名单方法；无 `eval`、
   无任意 Python 执行」。任务拆分就是编排，已有 `workflow.register` + DAG 节点 + `builtin.*`
   工具可表达。再引入一个由 LLM 动态调度子 Agent 的编排器，等于开第二个执行引擎。
2. **它要求的东西平台已经具备。** 子 Agent 的预算、检查点、取消、溯源、权限重校验，都由 child
   run 提供（`_child()`）。缺的只是「怎么把一件事拆成 N 件」——那是 DAG 的作者职责，不是运行时。
3. **风险不对称。** 自动拆分会在模型判断失误时把一个请求放大成 N 个，成本与时延都不可控；声明式
   DAG 由人审核，失败时责任明确。

因此本批次**只做模型层与 run 层**，并在 run 未能完成时给出可执行的降级错误，由调用方决定是否改用
声明式 DAG 拆分。

## SYS-006 为何本批次不新增

需求要求「输入占用与输出额度分开校验」。现状：

- 输出额度：`tasks.py` 的 `max_tokens` 校验 + run 的 `budget.max_tokens` 计费。
- 输入占用：run checkpoint 的 `524288` 字节上限（`engine.py::save`）+ `policy.state_budget`
  的状态字节上限。

两者已经是两条独立的路径与两个独立的错误码（`QUOTA_EXCEEDED` 带不同消息）。本批次新增
`max_output_tokens` 时保持这一分离，**不为「本批次」而新增第三条校验**。续写会放大输入占用
（把已生成内容带入上下文），这一放大由 `NFR-007` 的「每轮重新执行 `guard()`」覆盖，属于既有机制
的复用而非新增需求。

若上线后实测发现输入侧触顶时仍无法与输出侧区分，再按新需求登记，不在本次预支。

## 后果

- **收益**：`finish_reason` 成为一等事实；内容非空的截断从漏判变为可判定；长输出任务有自动恢复路径。
- **代价**：截断判定是启发式（弱规则），可能误判——由 `NFR-009` 把误判率钉为 0 来约束
  `finish_reason="stop"` 的情形；强标记本身不误判。
- **不变**：默认 `max_resume=0`，不声明 `max_output_tokens`、不指定 `reasoning_effort` 的调用，
  请求体与本批次之前逐字一致（`NFR-008`）。