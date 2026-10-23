# 软件需求

每条软件需求必须声明 `来源`，且来源必须是已登记的 `SYS-###`。

**当前批次：长输出防截断（思考型模型）**，对应 `SYS-003`–`SYS-007`。历史批次见文末。

---

## 长输出防截断（思考型模型）

### SFR-003 功能需求：透传并保留供应商的停止原因
- **来源**：SYS-003
- **描述**：`models/backends.py` 的每个模型调用路径（`generate` / `generate_messages` /
  `stream_generate` / `agent_step`）都必须把供应商响应中的 `finish_reason` 提取出来，
  与 `usage` 并列放进结果对象；供应商未返回时该字段为 `None`，平台不推测取值
- **接口**：`models/backends.py::OpenAICompatibleBackend` 四个方法；结果字段 `finish_reason`
- **验收要点**：桩后端返回 `finish_reason="length"` 时，结果对象的该字段等于 `"length"`；
  未返回时为 `None`；`usage` 现有行为不变
- **异常处理**：字段类型非字符串 → `BACKEND_ERROR`（与现有 `reasoning_content` 的
  非文本 delta 同等对待，不静默丢弃）

### SFR-004 功能需求：截断检测（强标记 + 弱规则）
- **来源**：SYS-003、SYS-004
- **描述**：平台对一次模型调用的结果判定是否截断。强标记为 `finish_reason == "length"`，
  **且无论内容是否为空都判为截断**；弱规则用于供应商不返回该字段的兜底，检测未闭合的
  JSON / Markdown 代码围栏 / 句子中途结束
- **接口**：新增 `infra/truncation.py::classify`，输入 `{text, finish_reason, max_tokens,
  completion_tokens}`，输出 `{truncated: bool, reason: str, break_at: int}`
- **验收要点**：
  - `finish_reason="length"` 且内容非空 → `truncated=True`（当前漏判的情形）
  - `finish_reason="length"` 且内容为空 → `truncated=True`，`reason="length"`
  - 供应商未返回该字段 + 未闭合 JSON → `truncated=True`，`reason="incomplete_structure"`
  - `finish_reason="stop"` → `truncated=False`，不做弱规则判定（正常结束不做启发式猜测）
- **异常处理**：弱规则只在结构明显未闭合时触发；不对散文做语义猜测，不因「看起来没说完」判截断

### SFR-005 功能需求：模型步骤的自动续写
- **来源**：SYS-004
- **描述**：当 `agent/runs/router.py::_model_task` 消费到一个被判定为截断的模型结果时，
  自动发起续写：保留已有内容作为上下文续写，而非把 run 标记为失败
- **接口**：`agent/runs/router.py`；续写次数来自 run 请求的 `max_resume`（默认 0 = 不续写）
- **验收要点**：
  - 首次返回截断且 `max_resume > 0` → 续写后最终 `content` 大于单次配额
  - 续写内容与已有内容逻辑连续，不重复开头
  - 续写轮次达上限仍截断 → `LOOP_DEGRADED_NO_ANSWER`（复用既有错误码，不新增）
- **异常处理**：续写本身失败（预算耗尽 / 后端错误）→ 原样向上抛出，不吞掉

### SFR-006 功能需求：按模型档案声明的输出上限校验输出额度
- **来源**：SYS-005
- **描述**：`max_tokens` 的上限来自模型档案声明的 `max_output_tokens`，不再由代码常量决定；
  模型档案未声明时使用平台默认上限（128K）
- **接口**：`infra/catalog.py` 模型档案新增可选字段 `max_output_tokens`；
  `models/tasks.py::submit` 据此校验
- **验收要点**：
  - 声明了 `max_output_tokens: 131072` 的档案，请求 `200000` → 提交即拒 `INVALID_ARGUMENT`
  - 同一档案请求 `131072` → 通过
  - 未声明的档案行为与当前完全一致（回归保护）
- **异常处理**：档案声明值非法（非正整数）→ 档案加载时报错，不静默忽略

### SFR-007 功能需求：思考强度透传与实际消耗记录
- **来源**：SYS-007
- **描述**：`reasoning_effort` 作为可选参数进入模型请求；后端在不声明支持的档案上不发送该字段。
  实际 `reasoning_tokens` 随既有 `usage` 上报，无需新字段
- **接口**：`ai.generate` 的 `reasoning_effort`（枚举 `low|medium|high`，默认不发送）；
  `models/tasks.py::SUBMIT_FIELDS` 新增该键
- **验收要点**：
  - 指定合法值时透传；非法值在提交时拒 `INVALID_ARGUMENT`
  - 未指定时请求体不含该键（现有调用行为不变）
- **异常处理**：供应商返回 400 视为不支持，**不在运行时重试**——重试会双倍计费

### SFR-008 功能需求：截断原因可观测
- **来源**：SYS-003、SYS-004
- **描述**：截断、续写、降级三类事件进入既有 run 事件与 trace，使「为什么这次输出变短」可回答
- **接口**：`loop.py::EVENTS` 新增 `model.truncated` / `model.resumed`；trace channel `model`
- **验收要点**：一次被截断并续写的 run，其事件序列包含 `model.truncated` 与 `model.resumed`；
  正常运行两者均不出现
- **异常处理**：无（观测能力，失败不得影响主路径）

### NFR-006 非功能需求：截断判定不得引入可测量的延迟
- **来源**：SYS-003
- **类别**：性能
- **量化指标**：`classify` 对 100 KiB 文本的单次调用 P95 < 5 ms（仅扫描尾部，不全文解析）
- **测量方式**：`tests/test_truncation.py::test_classify_scans_only_the_tail`，
  用 100 KiB 与 10 KiB 输入对比耗时上界

### NFR-007 非功能需求：截断与续写不得放大单次 run 的成本上界
- **来源**：SYS-004
- **类别**：可靠性
- **量化指标**：单次 run 的物理模型调用数 ≤ `1 + max_resume`（默认 `max_resume=0` 时不放大）；
  每个续写轮次独立重新执行 `guard()`，预算不足即拒绝而非继续请求
- **测量方式**：`tests/test_truncation.py::test_a_resume_is_budgeted_and_bounded`

### NFR-008 非功能需求：默认行为零变更
- **来源**：SYS-003、SYS-004、SYS-005、SYS-007
- **类别**：可维护性
- **量化指标**：既有 424 个测试全部不修改即通过；未声明 `max_output_tokens` /
  未指定 `reasoning_effort` / `max_resume=0` 的调用，其请求体与本批次之前逐字一致
- **测量方式**：`python -m unittest discover -s tests`（无既有测试被修改）

### NFR-009 非功能需求：截断判定不得把正常结束误判为截断
- **来源**：SYS-003
- **类别**：可靠性
- **量化指标**：`finish_reason="stop"` 的调用，误判率 0；桩后端 100 组
  `stop` 响应（含含未闭合括号的中文散文）全部判为未截断
- **测量方式**：`tests/test_truncation.py::test_a_normal_stop_is_never_flagged`

### NFR-010 非功能需求：截断信息不得进入模型上下文之外的可见面
- **来源**：SYS-004
- **类别**：安全
- **量化指标**：截断检测只读取文本尾部，**不写入事件 data**；已生成内容不因检测而复制进事件表
- **测量方式**：`tests/test_truncation.py::test_an_event_carries_no_generated_text`


### SFR-009 功能需求：预算指令按资产声明追加到 system 消息
- **来源**：SYS-010
- **描述**：资产声明 `budget_directives` 后，平台在组装 system 消息时按固定顺序追加对应指令文案
- **接口**：agent.register / workflow.register 的定义字段；`agent/runs/executors/agent.py::step_agent`
- **验收要点**：未声明时请求体逐字节不变；声明后指令出现在 `INVARIANTS` 之后；渲染可由 id+digest 复现
- **异常处理**：未知指令名在注册期 `INVALID_ARGUMENT`

### SFR-010 功能需求：预算指令可被归因到输出长度变化
- **来源**：SYS-010
- **描述**：每次追加预算指令时发 `agent.budget_directives` 事件，只带指令名列表与 id+digest，不带渲染正文
- **接口**：run 事件流
- **验收要点**：事件不含指令正文；可与既有 `agent_digest` / `prompt_changed` 联合归因
- **异常处理**：事件写入失败不得影响 run 主流程

### SFR-011 功能需求：截断节点自动展开为子 run
- **来源**：SYS-011
- **描述**：声明 `split.enabled` 的节点在收到 `finish_reason=length` 后，按策略展开为 ≤`max_items` 个子 run
- **接口**：DAG `model` 节点的 `split` 字段；`agent/runs/split.py::plan`
- **验收要点**：子 run 经 `Runs.submit(parent=row)` 提交；仅在截断证据存在时触发
- **异常处理**：扇出宽度超 `child_runs` 预算 → `BUDGET_EXCEEDED`

### SFR-012 功能需求：子任务结果默认按序拼接合并
- **来源**：SYS-011
- **描述**：子项结果按 `item_id` 顺序拼接、冠以小节标题合并，不额外调用模型
- **接口**：`agent/runs/router.py::Router._split_task`
- **验收要点**：默认合并不产生 `model_calls` 增量；`merge: "model"` 时才产生一次模型调用
- **异常处理**：单子项失败降级为占位段；全部失败 → `CHILD_FAILED`

### SFR-013 功能需求：拆分递归层数受限
- **来源**：SYS-011
- **描述**：`split.max_levels` 控制递归拆分深度，默认 1
- **接口**：资产 `split.max_levels`
- **验收要点**：达上限仍截断时返回部分结果并记录，不再展开
- **异常处理**：越界值注册期 `INVALID_ARGUMENT`

### SFR-014 功能需求：子输出超限时溢写 artifact
- **来源**：SYS-011
- **描述**：节点输出超过内联阈值时落 artifact，输出内只留引用与摘要
- **接口**：`builtin.artifact.get` 的 `offset` / `limit`
- **验收要点**：宽扇出不撞 `engine.py:183,202` 的 512 KiB 上限；摘要进 refs 并参与 `refs_valid`
- **异常处理**：单个输出本身超限 → `QUOTA_EXCEEDED`

### SFR-015 功能需求：fixture 后端回传 finish_reason
- **来源**：SYS-012
- **描述**：平台自带 fixture / simulator 后端在四条路径上返回 `finish_reason`
- **接口**：`aios/models/backends.py::FixtureBackend`
- **验收要点**：未配置时 `"stop"`；可配置为 `"length"` 构造截断；流式以生成器 `return` 值回传
- **异常处理**：非法值注册期 `INVALID_ARGUMENT`

### SFR-016 功能需求：reasoning_effort 的能力闸门
- **来源**：SYS-009
- **描述**：profile 未声明 `reasoning` 能力而调用方显式请求时，提交前拒绝
- **接口**：`ModelProfiles.capabilities`；`Router._model_task`
- **验收要点**：`NOT_SUPPORTED` 信息含档案名与缺失能力；backend 无该参数时降级不报错
- **异常处理**：见 NFR-015 错误码约定


### SFR-017 功能需求：空回答的有界自动恢复
- **来源**：SYS-013
- **描述**：run 请求 `empty_retries` 控制最多几次自动重试，每次以双倍输出预算重新提交
- **接口**：`agent/runs/router.py::Router._retry_empty`
- **验收要点**：默认 0 关闭；错误值 `INVALID_ARGUMENT`；事件 `model.empty_retried`
- **异常处理**：见 NFR-017

### SFR-018 功能需求：空续写保留部分答案
- **来源**：SYS-014
- **描述**：续写轮返回空内容时，保留已积累的前缀文本并以 `degraded` 返回
- **接口**：`agent/runs/router.py::Router._model`
- **验收要点**：run 成功、`degraded=True`、事件 `model.resume_empty`
- **异常处理**：任务整体失败时仍按原失败上报

### SFR-019 功能需求：拆分与续写对 agent 路径可达
- **来源**：SYS-015
- **描述**：资产或 run 请求的 `split` / `max_resume` 在 agent 的模型调用上生效
- **接口**：`agent/runs/decompose.py::recover`、`agent/runs/router.py::Router._model`
- **验收要点**：agent 截断后可拆分、可续写；与 DAG 节点同一实现
- **异常处理**：见 ARC-013 的异常表

---

### NFR-017 非功能需求：空回答恢复的成本有上界
- **来源**：SYS-013
- **类别**：成本
- **量化指标**：单次模型调用的重试次数 ≤ 3；每次重试预算 ≤ 上一轮 × 2 且 ≤ 档案上限
- **测量方式**：`tests/test_empty_answer_recovery.py::test_the_records_are_bounded_and_then_the_real_error_surfaces`

### NFR-018 非功能需求：空回答不得表现为成功
- **来源**：SYS-013
- **类别**：可靠性
- **量化指标**：空正文 + 正 `completion_tokens` 的模型结果 100% 不返回成功；
  agent 路径例外（由既有 `LOOP_DEGRADED_NO_ANSWER` 负责）
- **测量方式**：`tests/test_empty_answer_recovery.py` 全部用例

### NFR-019 非功能需求：agent 与 DAG 的行为一致
- **来源**：SYS-015
- **类别**：正确性
- **量化指标**：拆分实现只有一处（`agent/runs/decompose.py`），
  DAG 节点与 agent 调用同一符号
- **测量方式**：`tests/test_long_output.py::test_a_length_finish_on_a_declared_node_expands_into_subtasks` 与 `tests/test_long_output.py::test_an_undeclared_node_is_never_split` 与 import hygiene 守卫


---

### NFR-011 非功能需求：默认零变更
- **来源**：SYS-008、SYS-009、SYS-010
- **类别**：兼容性
- **量化指标**：未声明任何新字段的资产，其模型请求体与本批次之前逐字节一致；未声明 `max_output_tokens` 的档案上限为平台默认（128K），且 run 层与提交层报出的上一致
- **测量方式**：`tests/test_long_output.py::test_not_declaring_reasoning_effort_leaves_the_request_unchanged` 等

### NFR-012 非功能需求：拆分不产生事前长度猜测
- **来源**：SYS-011
- **类别**：正确性
- **量化指标**：拆分触发条件 100% 依赖 `finish_reason == "length"` 证据；系统在任何情况下都不得由输入大小推断所需输出长度并据此分派
- **测量方式**：`tests/test_long_output.py::test_the_plan_is_a_pure_function_of_its_input` 与
  `::test_a_length_finish_on_a_declared_node_expands_into_subtasks`

### NFR-013 非功能需求：探针浪费必须可见且有上界
- **来源**：SYS-011
- **类别**：成本
- **量化指标**：被浪费的探针 token 数记入 run usage 与 `model.split` 事件；
  单次请求的模型调用数上界为 `1 + max_items * max_levels + 1`（末位为可选合并调用）
- **测量方式**：`tests/test_long_output.py::test_subtasks_run_as_ordinary_child_runs_and_are_charged_to_the_root`

### NFR-014 非功能需求：拆分子 run 的权限与可观测性与普通子 run 一致
- **来源**：SYS-011
- **类别**：安全 / 可观测性
- **量化指标**：拆出的子 run 100% 走既有 `Runs.submit` 与 `charge`；取消父 run 时子 run 100% 被级联取消；
  子 run 100% 不从参数取值身份
- **测量方式**：`tests/test_long_output.py::test_cancelling_the_parent_cancels_the_split_children`

### NFR-015 非功能需求：能力缺失与取值非法必须在提交前失败
- **来源**：SYS-009
- **类别**：可靠性
- **量化指标**：`reasoning_effort` 缺失能力 → `NOT_SUPPORTED`，0 次模型调用发出；
  取值非法 → `INVALID_ARGUMENT`，0 次模型调用发出
- **测量方式**：`tests/test_long_output.py::test_reasoning_effort_on_a_profile_without_the_capability_is_refused`

### NFR-016 非功能需求：预算记账不得因结算产生负值
- **来源**：SYS-008
- **类别**：正确性
- **量化指标**：结算后 root run 的 `usage.max_tokens` 在任何供应商返回值下均 ≥ 0；退差 ≤ 预约量
- **测量方式**：`tests/test_long_output.py::test_a_provider_reporting_more_than_max_tokens_does_not_go_negative`

---

### 反向覆盖检查（长输出防截断）

| SYS | 覆盖的 SFR/NFR |
| --- | --- |
| SYS-003 区分正常结束与截断 | SFR-003、SFR-004、NFR-006、NFR-009 |
| SYS-004 截断可续写 | SFR-005、NFR-007 |
| SYS-005 输出额度按声明上限校验 | SFR-006 |
| SYS-006 输入占用与输出额度分开校验 | 由既有 `state_budget` / checkpoint 上限承担；见 ADR-006「本批次不新增」 |
| SYS-007 思考强度可控 | SFR-007 |

---

## 历史批次：空气质量能力

### SFR-001 功能需求：agent 无需发现轮次即可完成联网查询
- **来源**：SYS-001
- **描述**：一个需要联网的领域查询（空气质量）被收敛为一次 Skill 调用；模型看到带输入 schema 的工具，
  不需要先调 `builtin.network.status` 发现路径形状，也不需要自行拼装查询串
- **接口**：`skill.register` / `skill.execute`；声明式 DAG（`examples/chat_demo/workflow-air-quality.json`）
- **验收要点**：一次空气质量查询的 agent 运行中，模型轮次为 2（调用 + 回答），工具调用为 2 次网络请求，
  且不含 `builtin.network.status`
- **异常处理**：服务未声明/未配置时在 DAG 内失败并给出可读原因，不新增平台方法

### SFR-002 功能需求：空气质量查询 Skill
- **来源**：SYS-002
- **描述**：平台提供用声明式 DAG 表达的空气质查询 Skill：输入城市名，平台侧完成「地名 → 坐标 → 测量值」
- **接口**：`skill.register` / `skill.execute`；管理员配置 `admin.network.configure`
- **验收要点**：
  - 输入 `{"city":"Chengdu"}` 返回含 `pm2_5` 与 AQI 字段的数值结果
  - 第二次请求的路径由第一次请求的解析结果拼出，模型不接触坐标换算
  - 地名无法解析时报错，不返回臆测数值
- **异常处理**：见 NFR-002、NFR-003

### NFR-001 非功能需求：不得为扩展新增平台方法
- **来源**：SYS-001
- **类别**：可维护性
- **量化指标**：本次变更对 `aios/` 下产品代码的净修改为 0 行行为变更；
  除 `foundation/catalog.py` 一行数据（补登已路由的 `network.status`）外无其他改动
- **测量方式**：`git status` / 与基线逐文件比对

### NFR-002 非功能需求：Skill 不得放宽权限
- **来源**：SYS-002
- **类别**：安全
- **量化指标**：Skill 只用到 `skill.run`、`workflow.execute`、`tool.invoke`、`network.request`；
  两个服务必须都在调用方 manifest 的 `network.services` 中，越权即报错，实测 2 类越权用例全部拒绝
- **测量方式**：`tests/test_air_quality_workflow.py::test_undeclared_service_blocks_the_run`

### NFR-003 非功能需求：单次调用的外部请求数有上界
- **来源**：SYS-002
- **类别**：可靠性
- **量化指标**：一次 Skill 调用最多 2 次外部请求（1 次解析 + 1 次查询），且两次都计入
  `network.request` 的次数与字节预算
- **测量方式**：`tests/test_air_quality_workflow.py::test_both_requests_are_metered`

### NFR-004 非功能需求：消除发现轮次后应答延迟下降
- **来源**：SYS-001
- **类别**：性能
- **量化指标**：同一提示下 agent 模型轮次由 3 降至 2；实测 P95 由 8.5s 降至 5.5s 量级（下降约 35%）
- **测量方式**：`.scratch/e2e.py`：模型轮次 2、工具调用 2 次网络请求、无 `network.status`

### NFR-005 非功能需求：不依赖代码内置供应商
- **来源**：SYS-002
- **类别**：可维护性
- **量化指标**：Skill 定义中不含主机名与凭证，端点全部来自 `admin.network.configure`；
  换供应商只改两个服务配置 JSON
- **测量方式**：`tests/test_air_quality_workflow.py` 以本地桩服务跑通全流程

---

## 反向覆盖检查

| SYS | 覆盖的 SFR/NFR |
| --- | --- |
| SYS-001 | SFR-001、NFR-001、NFR-004 |
| SYS-002 | SFR-002、NFR-002、NFR-003、NFR-005 |

---

### SFR-020 功能需求：agent 检索知识库
- **来源**：SYS-016
- **描述**：应用在 agent 定义中列出 `builtin.rag.retrieve` 后，agent 可用自然语言查询检索其集合
- **接口**：`tools.list` / `tool.invoke`（`builtin.rag.retrieve`）
- **验收要点**：检索返回 `sources`，每条含 `citation`、`name`、`document_id`、`revision`、`score`、`ref`
- **异常处理**：见 NFR-020 与 ARC-017 的异常表

### SFR-021 功能需求：agent 列出可检索集合
- **来源**：SYS-018
- **描述**：`builtin.knowledge.collection.list` 返回当前应用的集合，agent 据此选择 `collection_ids`
- **接口**：`tools.list` / `tool.invoke`（`builtin.knowledge.collection.list`）
- **验收要点**：返回数组含 `id` 与 `name`
- **异常处理**：无集合时返回空数组，不报错

### SFR-022 功能需求：agent 读取单篇文档
- **来源**：SYS-016
- **描述**：`builtin.knowledge.document.get` 让 agent 在命中片段不足以回答时读取全文与 chunk 结构
- **接口**：`tools.list` / `tool.invoke`（`builtin.knowledge.document.get`）
- **验收要点**：返回文档元信息与 `chunks`
- **异常处理**：文档不存在报 `NOT_FOUND`；已撤销则返回空并标记 `redacted`

### NFR-020 非功能需求：知识库工具的权限与可观测性
- **来源**：SYS-017
- **类别**：安全 / 可观测
- **量化指标**：
  - 每次工具调用记录 `tool.started` / `tool.finished` 事件，且 refs 中含 `rag.read`、`knowledge.read`
  - 无权限应用在 `tools.list` 中看不到该工具（0 次检索）
  - 检索失败必须以非空 message 上报，不得返回 `result: null` 而无错误
- **测量方式**：`tests/test_agent_rag_tools.py` 三个用例分别断言事件、隐藏与失败路径

### NFR-021 非功能需求：等待不放大成本
- **来源**：SYS-017
- **类别**：性能
- **量化指标**：一次检索工具调用只消费 1 个 `tool_calls`；等待轮询期间 run 处于 `waiting`，
  不占用模型调用；命中片段总长 > 65536 字节时溢写为 artifact，模型只收到预览
- **测量方式**：`tests/test_agent_rag_tools.py::test_waiting_costs_no_second_tool_call`

### SFR-023 功能需求：瞬时失败的诊断保真与有界重试
- **来源**：SYS-019、SYS-020
- **描述**：模型任务失败时以错误码为主构造 message；可重试错误码集中在 `RETRYABLE`；agent 单次模型调用失败后按退避重试一次，且重试必须能在 run deadline 内完成；重试状态写入 checkpoint 以便进程重启后继续
- **接口**：`agent.run`（内部 `step_agent`）、`ai.generate`、`run.get` 的 `error`
- **验收要点**：`run.error.message` 含错误码；一次瞬时故障后 run 成功且事件流出现 `phase=retry`；两次故障后 run 失败且错误码为原始码；`checkpoint.retries` 单调递增
- **异常处理**：
  - 错误码不在 `RETRYABLE` → 直接抛出，不重试
  - `now + delay >= deadline` → 不重试（重试注定无法完成）
  - 尝试次数达到 `MAX_MODEL_ATTEMPTS` → 抛出原始错误
  - 重试期间进程重启 → 从 checkpoint 的 `not_before` 继续等待，不重新计数

### NFR-022 非功能需求：重试的有界性与总时长上界
- **来源**：SYS-019
- **类别**：可靠性
- **量化指标**：单次模型调用最多 2 次尝试（含首次）；workflow 节点重试须满足 `now + delay < run.deadline`；退避 base 0.4s、cap 8s、抖动 ±25%；重试不得使 run 的总墙超过其原 deadline
- **测量方式**：`tests/test_transient_retry.py`

---

## AI 资源内核与 OS 下半层(三梯队补齐)

### SFR-024 功能需求:模型包安装、校验与登记
- **来源**:SYS-021
- **描述**:新增 `aios/models/packages.py`:`pack_model(dir, dest, key)` 打包 manifest.json + blobs/;
  `install(data)` 校验散列/签名/manifest 字段封闭;登记进 `model_packages` 表
- **接口**:`admin.model.package.install/list/remove`(ROUTES 追加)
- **验收要点**:见 SYS-021 四条
- **异常处理**:manifest 字段非法 → `INVALID_ARGUMENT`;超 16 MiB → `INVALID_PACKAGE`

### SFR-025 功能需求:模型实例生命周期状态机
- **来源**:SYS-022
- **描述**:新增 `aios/models/manager.py::ModelManager`:load/unload/status/evict,
  状态 unloaded/loading/loaded/unloading,每次转移追踪事件
- **接口**:`admin.model.instance.load/unload/list`
- **验收要点**:见 SYS-022 四条
- **异常处理**:unloading 中再 unload → 幂等;loading 失败 → 状态回 unloaded 且 error 可见

### SFR-026 功能需求:LocalInferenceBackend 协议与参考实现
- **来源**:SYS-023
- **描述**:`aios/models/local_backend.py` 定义协议并实现 `InlineLocalBackend`
  (规则式生成/嵌入,确定性,零依赖);`create_backend kind=local` 接入
- **接口**:`aios/models/backends.py::create_backend`
- **验收要点**:三种后端同一测试;`ai.generate` 能选中 local profile
- **异常处理**:未知 kind → `INVALID_ARGUMENT`(现行为)

### SFR-027 功能需求:AudioAdapter 注入点
- **来源**:SYS-024
- **描述**:`aios/infra/audio.py` 定义 Protocol;Core 构造参数 `audio=None`,
  传则 `SensingRouter` 走适配器,不传走 SimulatedMedia
- **接口**:`aios/control/router/sensing.py`
- **验收要点**:见 SYS-024
- **异常处理**:适配器抛错 → `AUDIO_BACKEND_FAILED`

### SFR-028 功能需求:npu.session 资源类别
- **来源**:SYS-025
- **描述**:`infra/manifest.py` RESOURCES 增 `npu.session` (permission `ai.generate` 专用不变,容量 8);
  broker 无需改动(容量检查是通用的)
- **接口**:`aios/control/broker.py`(经 RESOURCES 表)
- **验收要点**:见 SYS-025
- **异常处理**:未知资源 → `INVALID_ARGUMENT`(现行为)

### SFR-029 功能需求:多模型驻留预算与分级驱逐
- **来源**:SYS-026
- **描述**:`ModelManager` 维护驻留字节数与全局预算(meta 键 `model.residency_budget_bytes`,默认 8 GiB);
  超限时按 profile 级别驱逐;事件 `model.evicted`
- **接口**:`aios/models/manager.py`;`admin.model.configure` 可带 budget
- **验收要点**:见 SYS-026
- **异常处理**:驱逐 foreground 实例必须显式强制(force=True),否则 `INVALID_STATE`

**实现状态**：设计完成，代码未实现。以下 SFR-030..038、NFR-026..030 属第二、三梯队
（第一梯队 SFR-024..029、NFR-023..025 已实现并有测试）。

### SFR-030 功能需求:development 宿主的 rlimit 预算
- **来源**:SYS-027
- **描述**:`supervisor.py` development 分支:有 budget 的 manifest 在 POSIX 下
  用 `resource.setrlimit`(RLIMIT_AS/RLIMIT_CPU)构造子进程;不可强制则显式报错
- **接口**:`aios/control/supervisor.py`;`aios/services/isolate/process_host.py`
- **验收要点**:见 SYS-027
- **异常处理**:平台不支持限制(如 macOS RLIMIT_AS)→ 进程仍启动,预算来源标记 `unavailable`

### SFR-031 功能需求:POST /v1/stream(SSE)
- **来源**:SYS-028
- **描述**:`aios/interface/stream.py`:SSE handler,帧格式 `event: delta|done|error`,
  事件源为 events 表按 task_id 过滤,心跳 15s
- **接口**:`aios/interface/http.py::Server` 挂载
- **验收要点**:见 SYS-028
- **异常处理**:客户端断开 → 停止推送;终态后关闭

### SFR-032 功能需求:内置 stdio MCP server
- **来源**:SYS-029
- **描述**:`aios/mcp_server.py`:JSON-RPC over stdio(initialize/list/call),
  四个工具 memory_query/knowledge_retrieve/vehicle_read/ai_generate,
  调用凭据来自 AIOS_TOKEN_FILE
- **接口**:新文件 + `aios/interface/cli.py` 可选入口
- **验收要点**:见 SYS-029
- **异常处理**:未知工具 → `METHOD_NOT_FOUND`

### SFR-033 功能需求:调度器 watchdog
- **来源**:SYS-030
- **描述**:`core.py` 增 watchdog 线程(1s 间隔),`is_alive()` 为 False 时重建,
  追踪 `scheduler.restart`
- **接口**:`aios/control/core.py`
- **验收要点**:见 SYS-030
- **异常处理**:重建失败 → 记录并继续尝试

### SFR-034 功能需求:热门禁
- **来源**:SYS-031
- **描述**:信号表加 `vehicle.thermal.soc_celsius`;`VehicleRouter.admit` 增热门禁;
  阈值 meta 键 `safety.thermal_max_celsius` 默认 70
- **接口**:`aios/infra/vehicle.py`、`aios/control/router/vehicle.py`
- **验收要点**:见 SYS-031
- **异常处理**:无读数 → 维持"失败而非假定"原则

### SFR-035 功能需求:VSS 映射与 vehicle.vss_map
- **来源**:SYS-033
- **描述**:`aios/infra/vehicle.py` 增加 VSS 表(signal→{path,unit,range});router 增 `vehicle.vss_map`
- **接口**:`aios/infra/vehicle.py`、`aios/control/router/vehicle.py`
- **验收要点**:见 SYS-033
- **异常处理**:未知信号 → `NOT_FOUND`

### SFR-036 功能需求:system.idl 接口 schema 生成
- **来源**:SYS-034
- **描述**:`aios/infra/idl.py` 从 METHODS 表自动生成 params schema(布尔/整数/字符串/对象按参数名推断),
  `system.idl` 暴露
- **接口**:`aios/control/core.py`
- **验收要点**:每个方法可被断言
- **异常处理**:推断不出 → schema 为 `{}`,不猜

### SFR-037 功能需求:judge 断言
- **来源**:SYS-035
- **描述**:`definitions.dataset` 接受 `judge` 字段(judge_prompt 1..4096 字符,可选 min_score);
  评测执行器在确定性断言失败后调用裁判模型一次,结果 0..1 记入 case
- **接口**:`aios/agent/definitions.py`、`aios/agent/runs/executors/evaluation.py`
- **验收要点**:见 SYS-035
- **异常处理**:裁判模型不可用 → case 记 error 而非崩溃

### SFR-038 功能需求:自我托管(selfhost)
- **来源**:SYS-036
- **描述**:`aios/selfhost.py` 把 contracts/ 与 docs/requirements/ 的 md ingest 进 `aios-governance` 集合,
  idempotency digest 以文件内容为基;CLI 增 `aios selfhost`
- **接口**:`aios/interface/cli.py`
- **验收要点**:见 SYS-036
- **异常处理**:空目录 → `NOT_FOUND`;已 ingest 相同 digest → 幂等返回

### NFR-023 非功能需求:模型包校验不得引入文件系统逃逸
- **来源**:SYS-021
- **类别**:安全
- **量化指标**:路径穿越/符号链接/重复条目 0 通过;包展开总大小 ≤ 16 MiB + 64 KiB
- **测量方式**:`tests/test_model_packages.py`

### NFR-024 非功能需求:模型生命周期变更必须可见
- **来源**:SYS-022、SYS-026
- **类别**:可观测性
- **量化指标**:load/unload/evict 每次转移各产生 ≥1 条 trace 事件;驱逐事件含被逐 profile 与原因
- **测量方式**:`tests/test_model_packages.py`

### NFR-025 非功能需求:三后端行为语义一致
- **来源**:SYS-023
- **类别**:兼容性
- **量化指标**:fixture/openai 桩/inline-local 在同一 generate/embed 测试集中结果一致率 100%(除文本内容差异)
- **测量方式**:`tests/test_model_packages.py`

### NFR-026 非功能需求:进程预算强制不得依赖管理员手写 unit
- **来源**:SYS-027
- **类别**:可部署性
- **量化指标**:development 宿主 rlimit 生效(子进程内可观测);Android/不支持平台显式报告而非静默
- **测量方式**:`tests/test_process_budget.py`

### NFR-027 非功能需求:流式帧不得绕过事件可见性规则
- **来源**:SYS-028
- **类别**:安全
- **量化指标**:无凭据 0 帧;他人 task 0 帧;事件序与 events.poll 完全一致
- **测量方式**:`tests/test_stream.py`

### NFR-028 非功能需求:MCP server 暴露面最小化
- **来源**:SYS-029
- **类别**:安全
- **量化指标**:工具集固定为四个;无 grant 的凭据 100% 被 `PERMISSION_DENIED`;不暴露 admin 方法
- **测量方式**:`tests/test_mcp_server.py`

### NFR-029 非功能需求:watchdog 不得与 tick 竞争
- **来源**:SYS-030
- **类别**:可靠性
- **量化指标**:watchdog 仅在 `is_alive()` 为 False 时动作;重启路径复用既有 `start()`(tick 锁语义不变)
- **测量方式**:`tests/test_scheduler.py` 追加

### NFR-030 非功能需求:热门禁不得默认阻断存量测试
- **来源**:SYS-031
- **类别**:兼容性
- **量化指标**:模拟器默认温度 40°C(低于阈值);全部存量测试零改动通过
- **测量方式**:全量套件
