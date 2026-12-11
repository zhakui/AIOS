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

### NFR-031 非功能需求:流式与轮询在任何时序下帧序一致
- **来源**:SYS-028、SYS-037(实测缺陷:终态与 delta 写入竞态时流少帧)
- **类别**:正确性
- **量化指标**:终态命中前补扫一次 `seq>cursor`;晚开流可回放;压测 60 次零差异
- **测量方式**:`tests/test_stream.py::test_late_stream_of_a_settled_task_replays_deltas_then_done`

### NFR-032 非功能需求:流式结果携带 token 用量
- **来源**:SYS-035(budget settle 依赖 result.usage)
- **类别**:正确性
- **量化指标**:stream_generate 的返回值携带 usage;无用量报告的后端回退字符计量;
  旧形状(纯字符串 finish_reason)保持兼容
- **测量方式**:`tests/test_models.py` + 本地真引擎闭环

### SFR-039 功能需求:模型实例加载即注册可调用 profile
- **来源**:SYS-037(焊链时发现:实例链与供给链无 join,加载的包实际不可被调用)
- **描述**:`admin.model.instance.load` 成功后以模型名注册 generation profile;
  卸载实例后该 profile 受驻留门约束(需求 SYS-037)
- **验收要点**:load → profile 可解析;unload → 解析拒绝并指名 load 路径;再 load → 同一 profile 恢复
- **测量方式**:`tests/test_model_packages.py::test_submit_refuses_an_unresident_bound_profile`

## 批次：Agent 运行时能力补足（SYS-042..047）

### SFR-040 功能需求：运行内消息上下文压缩
- **来源**：SYS-042
- **描述**：`agent/context.py::compact` 在模型调用前按消息单元压缩，阈值 0.4 MiB；
  丢弃顺序为最老无引用 → 有引用 → 新近非末尾；head、目标、pending call、最新单元 pinned
- **接口**：`aios/agent/context.py::compact`、`agent_common.ensure_setup`、
  `agent.py::step_react`、`agent_plan.py::_tail_compact`
- **验收要点**：见 SYS-042
- **异常处理**：压缩未减少体积 → `CONTEXT_LIMIT`；关闭开关时不丢弃，仍受硬上限约束

### SFR-041 功能需求：Plan-and-Execute Agent 策略
- **来源**：SYS-043
- **描述**：`strategy=plan_execute` 启用 plan→execute→synthesize→reflect 状态机；
  Planner/Critic 使用严格 JSON schema 与一次 repair；`checkpoint["plan"]` 可恢复
- **接口**：`aios/agent/definitions.py`、`aios/agent/runs/executors/agent_plan.py`、
  `agent_common.py`
- **验收要点**：见 SYS-043
- **异常处理**：两次非法计划回退 ReAct；无结果且 replan 耗尽 → `PLAN_FAILED`

### SFR-042 功能需求：自动记忆捕获与候选提交
- **来源**：SYS-044
- **描述**：根 run 成功后按 `resources.ai.memory_auto_capture` 写 episode 或提交
  `memory_extract`；候选提交使用确定性 key、去重与 512 条上限
- **接口**：`aios/infra/manifest.py`、`aios/services/memory/memory.py`、
  `aios/agent/runs/engine.py::Runs.finish`、`router.py` 的 `memory_extract`
- **验收要点**：见 SYS-044
- **异常处理**：捕获异常只 trace；单候选失败不影响其他候选

### SFR-043 功能需求：受控 Python 执行沙箱
- **来源**：SYS-045
- **描述**：`builtin.code.execute` 经工具门进入 `services/isolate/code.py`，以
  `python -I -S` 子进程运行，临时 cwd、环境白名单、rlimit、audit hook、输出上限与进程组取消
- **接口**：`aios/services/isolate/code.py`、`code_worker.py`、`agent/tools/registry.py`、
  `agent/runs/executors/tool.py`
- **验收要点**：见 SYS-045
- **异常处理**：沙箱错误作为工具数据返回，不转 `TOOL_FAILED`；不新增 RPC/catalog

### SFR-044 功能需求：Run 级 SSE
- **来源**：SYS-046
- **描述**：`/v1/stream` 接受 `{run_id,cursor}`，帧为 `run|lagged|beat|done`；
  `run.events` 增加 `first/last`，SDK `Run.stream()` 逐帧产出
- **接口**：`aios/interface/stream.py`、`aios/interface/http.py`、
  `aios/agent/runs/engine.py::events`、`aios/sdk/facades.py`
- **验收要点**：见 SYS-046
- **异常处理**：所有权/凭据错误在 200 前返回；流中撤权或 forget 以 `done` 说明

### SFR-045 功能需求：只读工具批次并行
- **来源**：SYS-047
- **描述**：`advance_calls` 预检最多 4 个 tool 目标，全部 read/none 才批量提交；
  `Router._children` 统一批量提交/轮询，`_child` 为单元素委托
- **接口**：`aios/agent/runs/router.py::_children`、`agent_common.py::_batch_size/advance_calls`
- **验收要点**：见 SYS-047
- **异常处理**：任一预检失败或非 tool 目标 → 退回串行，保留原失败语义

### NFR-033 非功能需求：运行内压缩不得破坏消息配对或目标
- **来源**：SYS-042
- **类别**：正确性
- **量化指标**：压缩后 tool 结果集合 = assistant call 集合；目标/head/pending 保留率 100%；
  第二次压缩零写入
- **测量方式**：`tests/test_agent_context.py`

### NFR-034 非功能需求：代码沙箱边界必须可验证且诚实描述
- **来源**：SYS-045
- **类别**：安全
- **量化指标**：进程/socket/ctypes/SQLite 拒绝 100%；环境秘密变量泄漏 0；超时/取消 5s 内返回；
  输出 ≤1 MiB；文档明确非容器隔离
- **测量方式**：`tests/test_code_sandbox.py`

### NFR-035 非功能需求：Run SSE 与轮询可见性一致
- **来源**：SYS-046
- **类别**：正确性/安全
- **量化指标**：同 cursor 下流帧序 = `run.events` 顺序；他人 run 0 帧；截断时恰好一条 `lagged`
- **测量方式**：`tests/test_stream_run.py`

### NFR-036 非功能需求：并行不得改变写副作用顺序
- **来源**：SYS-047
- **类别**：正确性
- **量化指标**：只并行 read/none；写/未知/skill/workflow 的 observe 批次大小恒为 1；
  结果顺序与模型调用顺序一致
- **测量方式**：`tests/test_agent_parallel_tools.py`

### NFR-037 非功能需求：自动记忆默认关闭且有界
- **来源**：SYS-044
- **类别**：安全/成本
- **量化指标**：off 零写入；单次候选 ≤16；自动 key ≤512；捕获失败不改变 run 终态；
  自动记忆 provenance 为空
- **测量方式**：`tests/test_memory_consolidation.py`

## 批次：车辆系统组件适配层与统一 SDK（SYS-048..054）

设计与任务拆分见 `docs/design/vehicle-hardware-abstraction.md`。本批先落契约，
Provider 实现、catalog 投影和 SDK 生成按 P2–P6 分期验收。

### SFR-046 功能需求：硬件组件契约、结果信封与能力表
- **来源**：SYS-048、SYS-053、SYS-054
- **描述**：`aios/infra/hardware` 定义 VehicleBus/Camera/AudioIo/Gnss/MapProvider/
  MotionSensor/NetworkLink 结构协议、统一 reading 信封与媒体引用；`OPERATIONS` 为每个
  操作声明权限、副作用、是否有界、是否可被 Agent/Workflow 使用、是否流式、租约与超时
- **接口**：`aios/infra/hardware/{contracts,types,capabilities,errors}.py`；
  `aios/infra/manifest.py`；`contracts/app-manifest.schema.json`
- **验收要点**：见 SYS-048、SYS-053、SYS-054
- **异常处理**：非法信封/媒体引用/能力项在构造或校验时 fail closed；流式操作不得
  同时声明为 Agent/Workflow 可见

**实现状态**：P1 契约、P2 Provider 核心、P3 有界控制面/能力投影与 P4 流式通道/
外部 Provider 已实现；P5–P7 尚未实现。SFR-049/SFR-050 的实时流与 player/recorder
在 P4 落地，SFR-056 的 Python 门面/流客户端与四语言编译属 P5；下文标注为计划的
测试名尚不存在，按 AGENTS.md 的待建约定保留。

### SFR-047 功能需求：Provider 注册、配置与外部进程协议
- **来源**：SYS-048
- **描述**：`aios/hal` 按 `(component, os)` 选择 Provider，进程内 Provider 直接注入，
  外部 Provider 经本地 IPC 启动；配置显式声明 provider、模式、设备、限频与超时；
  未配置时返回 unavailable，simulator 只能显式启用
- **接口**：`aios/hal/{registry,manager,protocol}.py`；平台配置
  `hardware.providers[]`
- **验收要点**：配置校验、版本协商、健康检查、重启退避、模块缺失降级均有测试
- **异常处理**：Provider 崩溃/协议错误只影响该组件；不得回退为模拟数据

### SFR-048 功能需求：车辆信号与执行器
- **来源**：SYS-049
- **描述**：保留 `vehicle.read/subscribe/vss_map`；新增白名单 `vehicle.write`，写入带
  范围校验、命令归属、确认回执与限频；信号权限继续由 `SIGNAL_PERMISSIONS` 按域解析
- **接口**：`aios/infra/vehicle.py`、`aios/control/router/vehicle.py`、
  `aios/infra/hardware/contracts.py::VehicleBus`
- **验收要点**：见 SYS-049
- **异常处理**：未知信号/越界值/未确认写/无域权限全部拒绝；原始总线帧不可达

### SFR-049 功能需求：Camera 采集、分析与实时流
- **来源**：SYS-050
- **描述**：新增 `camera.capture` 与 `camera.stream.start/stop`；流走
  `POST /v1/hardware/stream` 的 framed 通道，帧类型 `frame|gap|stats|end|error`；
  analyze 保持语义结果，capture 返回元数据/blob 引用
- **接口**：`aios/infra/hardware/contracts.py::Camera`、`aios/interface/stream.py`、
  `aios/control/router/sensing.py`
- **验收要点**：见 SYS-050
- **异常处理**：租约到期/前台丢失/超时立即停流并发 `end`；慢消费者按策略丢弃并上报

### SFR-050 功能需求：Audio 播放、录制、语音与实时流
- **来源**：SYS-050
- **描述**：新增 player 打开/播放/暂停/停止/定位/音量/关闭、recorder 开始/读块/停止；
  保留 `audio.recognize/speak`；录制默认不落盘，显式导出才生成 blob 引用
- **接口**：`aios/infra/hardware/contracts.py::AudioIo`、
  `aios/control/router/sensing.py`、`aios/interface/stream.py`
- **验收要点**：见 SYS-050
- **异常处理**：player/recorder 句柄跨应用或过期即拒绝；设备中断以 `error` 帧结束

### SFR-051 功能需求：GNSS 定位
- **来源**：SYS-051
- **描述**：`gnss.get` 返回 fix 类型、经纬度、精度、航向、海拔、速度、卫星数、时间；
  location 信号继续由 router 派生，不静默改写既有信号
- **接口**：`aios/infra/hardware/contracts.py::Gnss`、`aios/infra/hardware/capabilities.py`
- **验收要点**：见 SYS-051
- **异常处理**：无 fix/过期数据标记 `unavailable`/`stale`，不返回猜测坐标

### SFR-052 功能需求：Map 路线、搜索与地理编码
- **来源**：SYS-051
- **描述**：`map.route/search/geocode/reverse_geocode`；结果含距离、时长、步骤摘要或
  POI 元数据；不做瓦片渲染与 turn-by-turn 导航
- **接口**：`aios/infra/hardware/contracts.py::MapProvider`
- **验收要点**：见 SYS-051
- **异常处理**：上游超时/限流以组件错误返回；响应大小受限，外部文本视为不可信数据

### SFR-053 功能需求：Motion（G-sensor/IMU）快照与事件
- **来源**：SYS-051
- **描述**：`motion.snapshot` 返回有界窗口内的加速度/角速度/姿态与派生事件；无界采样
  仅经流式通道，不进入事件表或 checkpoint
- **接口**：`aios/infra/hardware/contracts.py::MotionSensor`
- **验收要点**：见 SYS-051
- **异常处理**：窗口/样本数超限拒绝；传感器离线返回 `unavailable`

### SFR-054 功能需求：NetworkLink 链路状态
- **来源**：SYS-051
- **描述**：`network.link` 返回接口类型、在线状态、计量标志、信号强度与漫游状态；
  与既有 `network.request` HTTP 代理分离，不替代其配额与域名约束
- **接口**：`aios/infra/hardware/contracts.py::NetworkLink`、
  `aios/services/network/network.py`
- **验收要点**：见 SYS-051
- **异常处理**：未知接口名拒绝；无 Provider 时返回 `unavailable` 而非假定在线

### SFR-055 功能需求：硬件能力的 Agent 与 Workflow 投影
- **来源**：SYS-053
- **描述**：`OPERATIONS` 中 `bounded=true` 且非流式的操作投影为 `builtin.*` 平台工具；
  Agent 仅看到定义声明且 grants 允许的工具；Workflow 用声明式 DAG `tool` 节点引用
  同一工具 ID；流式/长连接操作仅 SDK 可见
- **接口**：`aios/agent/tools/registry.py`、`aios/agent/runs/executors/workflow.py`、
  `aios/infra/hardware/capabilities.py`
- **验收要点**：见 SYS-053
- **异常处理**：`validate_operations` 拒绝流式操作暴露给 Agent/Workflow；写工具不自动
  重试；不新增 `eval` 或任意代码执行路径

### SFR-056 功能需求：四语言统一 SDK
- **来源**：SYS-054
- **描述**：Python 增加 Vehicle/Camera/Audio/Gnss/Map/Motion/Network 门面与流客户端；
  C/Rust/Java 由 catalog + `OPERATIONS` 生成或强校验；保留通用 `call/rpc`
- **接口**：`aios/sdk/facades.py`、`sdk/c|rust|java`、`tests/test_sdk_surface.py`
- **验收要点**：见 SYS-054
- **异常处理**：生成漂移使 CI 失败；流客户端断线不自动重放已确认帧

### NFR-038 非功能需求：硬件控制面时延
- **来源**：SYS-048
- **类别**：性能
- **量化指标**：本地缓存的 `vehicle.read` p95 ≤50 ms；安全检查 p99 ≤100 ms；
  `camera.capture`/`motion.snapshot` ≤500 ms；Map 外呼不计入本地上限
- **测量方式**：`tests/test_hardware_latency.py`（计划）

### NFR-039 非功能需求：实时流时延与吞吐
- **来源**：SYS-050
- **类别**：性能
- **量化指标**：摄像头首帧 ≤1 s、端到端 p95 ≤150 ms（不含曝光）；音频端到端 p95 ≤100 ms；
  单 Camera 流默认 ≤30 fps/8 Mbps；单 Audio 流默认 ≤48 kHz/256 kbps
- **测量方式**：`tests/test_hardware_stream.py`（帧序/首帧 stats/队列有界已实现；
  端到端时延与吞吐待平台 Provider 实测）

### NFR-040 非功能需求：背压与内存有界
- **来源**：SYS-050
- **类别**：可靠性
- **量化指标**：单流队列不超过配置帧数；慢消费者内存增长有界；丢弃必须出现在
  `gap`/`stats`；关闭流 2 s 内释放句柄与缓冲
- **测量方式**：`tests/test_hardware_stream.py`（P4 已实现）

### NFR-041 非功能需求：Provider 故障隔离
- **来源**：SYS-048
- **类别**：可用性
- **量化指标**：Provider 故障检测 ≤2 s；外部崩溃/挂起不影响其他组件与 Core tick；
  单次调用在声明超时 +1 s 内返回错误；重启退避有上界且不无限刷日志
- **测量方式**：`tests/test_hal.py`（熔断/清洗）、`tests/test_external_provider.py`
  （超时杀进程、崩溃检测、重启预算；P4 已实现）

### NFR-042 非功能需求：硬件权限、隐私与秘密隔离
- **来源**：SYS-052、SYS-053
- **类别**：安全
- **量化指标**：跨应用租约/流句柄接受率 0；Camera/Mic 后台未授权采集 0；Provider 环境
  继承 `AIOS_*`/`OPENAI_*`/凭据/代理变量数 0；原始音视频默认落盘 0
- **测量方式**：`tests/test_hardware_stream.py`（流所有权/鉴权）、
  `tests/test_external_provider.py`（环境清洗）、`tests/test_hardware_contracts.py`

### NFR-043 非功能需求：跨面能力一致
- **来源**：SYS-053、SYS-054
- **类别**：一致性
- **量化指标**：RPC/Agent 工具/Workflow 节点/四语言 SDK 的方法与权限差异 0；
  `validate_operations` 与 `tests/test_hardware_contracts.py` 在 CI 中始终执行
- **测量方式**：`tests/test_hardware_contracts.py`；`tests/test_sdk_surface.py`（扩展）

### NFR-044 非功能需求：兼容性与不静默模拟
- **来源**：SYS-048、SYS-054
- **类别**：兼容性/正确性
- **量化指标**：现有车辆/摄像头/音频方法行为与返回字段零变化；生产未配置 Provider
  时 simulated 结果数 0；模拟结果 100% 带 `simulated=true`
- **测量方式**：`tests/test_hardware_contracts.py`、`tests/test_core.py`、
  `tests/test_vehicle_optional.py`，P3 起增加硬件 Provider 回归

## 批次：自主编排（SYS-055）

**实现状态**：已实现（定义/入口、审批与链续跑、执行器、四语言 SDK 投影与示例）。

设计见 `docs/architecture/architecture.md` 的 ARC-031..033 与
`docs/design/orchestrator.md` 的 DDS-078..081；契约见 `contracts/06`、`08`、`09`、
`10`、`11`。Planner / Worker / Reviewer 是**独立子 run**，不是同一 run 内换提示词。

### SFR-057 功能需求：orchestrator run kind 与编排定义
- **来源**：SYS-055
- **描述**：新增 `orchestrator.run`（权限 `orchestrator.run`）。定义声明
  `planner_agent_id`、`worker_agent_ids[1..8]`、`reviewer_agent_id`、可选
  `synthesizer_agent_id`（默认 planner）、`max_steps(1..16)`、`max_replans(0..4)`、
  `max_step_attempts(1..3)`、`approval_points ⊆ {plan,step,final}`、可选
  `input_schema`/`output_schema`/`permissions`/`chain`。只接受内联定义；`orchestrator_id`、
  `session_id`、嵌套编排与 `schedule.create` 首期拒绝
- **接口**：`aios/agent/definitions.py::orchestrator`、
  `aios/agent/runs/executors/orchestrator.py::step_orchestrator`、`aios/services/bus.py`
- **验收要点**：未知字段、重复 worker、planner/reviewer 出现在 worker allowlist、
  planner/reviewer 声明 `tools`/`skills`/`workflows`、`chain` 缺项、定义 >64 KiB
  全部在提交期拒绝；合法定义产生 planner 子 run
- **异常处理**：结构错误 `INVALID_ARGUMENT`；生成期间计划非法且有部分结果时降级收尾，
  无结果时 `PLAN_FAILED`

### SFR-058 功能需求：Planner 只能在 allowlist 内选择 Worker
- **来源**：SYS-055
- **描述**：计划是线性步骤表 `{steps:[{id, agent_id, instruction, acceptance}]}`，按数组
  顺序执行；`agent_id` 必须属于 `worker_agent_ids`，id 唯一、步数 ≤ `max_steps`。
  Planner 与 Reviewer 的定义必须无工具；每个子 Agent 仍走自己的 `role_for` 收窄，
  编排定义声明的 `permissions` 是整棵子树的授权上限
- **接口**：`orchestrator._validate_plan`、`orchestrator_role`、`Router._children`
- **验收要点**：allowlist 之外、重复 id、超步数、缺失验收标准的计划被拒；一次修复
  后仍非法按 SFR-057 的异常路径处理；Worker 只能拿到定义声明的工具
- **异常处理**：模型输出视为不可信数据，解析失败只触发一次修复，不让计划文本成为指令

### SFR-059 功能需求：计划 / 每步 / 终稿三处人工审批
- **来源**：SYS-055
- **描述**：`approval_points` 可选择启用三处闸门：计划 `orchestrator.plan:r{revision}`、
  每步 `orchestrator.step:r{revision}:s{id}:a{attempt}`、终稿
  `orchestrator.final:r{revision}`。闸门只在没有在途子 run 的静止点打开；执行器把闸门
  id 落盘并置 `waiting_approval`。审批 ID 为完整 subject 的哈希，同一 subject 任意状态
  幂等
- **接口**：`Approvals.request/decide/get`、`aios/control/admin.py::_approvals_decide`、
  `Runs.pause/resume/suspend_owner`
- **验收要点**：三处闸门分别挂起、批准后继续；拒绝将 run 置 `cancelled` 且
  `error.code == "APPROVAL_REJECTED"`；同一 subject 二次请求返回原闸门而非主键冲突；
  `run.resume` 不能释放未批准的闸门，`run.pause` 拒绝 `waiting_approval`，
  应用挂起不把闸门洗成 `paused`
- **异常处理**：闸门不存在 `NOT_FOUND`、重复决策 `INVALID_STATE`、应用令牌审批
  `PERMISSION_DENIED`；决策人只来自认证凭据

### SFR-060 功能需求：近预算/时限时自动续跑后继 root
- **来源**：SYS-055
- **描述**：`chain.enabled` 时，首个 root 以平台生成 `chain_id`、`index=0`、
  `budget_cap` 与 `deadline_at` 建立链。步骤入口在 `should_degrade` 或剩余 <60 s 时
  交接：把完整后继请求落盘，再以固定幂等键 `orchestrator:<chain_id>:<index>` 提交
  **新 root**；前驱以 `continued:true` 结束。后继用 `history` 预置已完成步骤的
  `results`，重新规划剩余工作，不重跑已完成步骤且不使用超出 `max_steps` 的槽位；
  定义摘要必须与前驱逐字节一致
- **接口**：`orchestrator._build_handoff`、`orchestrator._handoff_phase`、
  `Runs.submit`、`Runs.finish`
- **验收要点**：预算/时限不足产生后继且前驱 `continued:true`；崩溃重放不重复创建；
  `max_runs`、`deadline_at` 或剩余预算耗尽即停止；链预算单调递减；同一链同一时刻
  至多一个非终态 root；取消当前 root 即终止链；定义不一致 `CONFLICT`；`continued`
  的前驱不触发自动记忆沉淀
- **异常处理**：后继请求在提交前已完整落盘，重试按原样重放；`artifact.get` 的
  owner/user 口径使同一安装的后继仍可读前驱产物，该依赖写入契约

### NFR-045 非功能需求：每 tick 一个动作且检查点有界
- **来源**：SYS-055
- **类别**：可靠性
- **量化指标**：每个 tick 最多提交一个子 run 或打开一个闸门，返回前状态已落盘；
  `checkpoint["orchestration"]` ≤512 KiB；计划、步骤结果、评审意见与链历史均有字符上限，
  超限部分溢写 artifact 且只保留 id 与摘要
- **测量方式**：`tests/test_orchestrator.py::test_a_large_step_result_spills_to_an_artifact`
  与 `tests/test_catalog.py` 的既有检查点上限断言

### NFR-046 非功能需求：链上限与预算单调性
- **来源**：SYS-055
- **类别**：成本
- **量化指标**：单链 ≤8 个 root、总时长 ≤24 h（`chain.deadline_ms`
  60000..86400000）；每个后继的预算维度 ≤ `budget_cap[k] - spent[k]` 且 ≥1；
  `spent` 跨链节累加；入口按最坏子 run 数
  `(max_steps × max_step_attempts × 2) + (max_replans × max_steps) + 4`
  与有效 `child_runs` 比较，装不下即拒绝
- **测量方式**：`tests/test_orchestrator.py::test_the_chain_stops_at_its_limits`、
  `::test_the_budget_is_monotonic_across_the_chain`

### NFR-047 非功能需求：审批不可绕过且拒绝可审计
- **来源**：SYS-055
- **类别**：安全
- **量化指标**：`waiting_approval` 只能经 `admin.approvals.decide` 释放；
  `run.resume` 对未批准闸门 0 放行；`run.pause` 对 `waiting_approval` 0 成功；
  应用令牌审批 0 成功；拒绝 100% 带 `APPROVAL_REJECTED` 并保留决策人、角色、时间与 note
- **测量方式**：`tests/test_governance.py::test_a_resume_cannot_release_an_unapproved_gate`、
  `::test_a_rejection_cancels_with_approval_rejected`

## 批次说明：OpenAI 兼容模型调用（2026-10-28）

### SFR-061 功能需求：OpenAI Chat Completions HTTP 端点
- **来源**：SYS-056
- **描述**：新增 `POST /v1/chat/completions`。Bearer 应用凭据认证；接受
  `model`、`messages`、`stream`、`stream_options`、`max_tokens` 或
  `max_completion_tokens`、`temperature`、`top_p`、`stop`、`seed`、
  `reasoning_effort`、`response_format`、`tools`、`tool_choice`、
  `parallel_tool_calls` 与图片 content-parts；返回 `chat.completion`，`stream=true`
  时返回 `chat.completion.chunk` 帧并以 `[DONE]` 结束
- **接口**：`POST /v1/chat/completions`
- **验收要点**：OpenAI SDK 直连成功；非流式与流式响应字段符合 OpenAI 2.x；错误为
  OpenAI `error` 对象且状态码映射正确；管理员凭据 `401`/`403` 拒绝
- **异常处理**：未知字段 `400 unsupported_parameter`；模型不存在 `404
  model_not_found`；鉴权失败 `401 authentication_error`；并发满 `429
  rate_limit_error`；后端不可用 `503`；超时 `504`

### SFR-062 功能需求：`ai.generate` 同步化并采用 OpenAI 形状
- **来源**：SYS-056
- **描述**：`ai.generate` RPC 接受与 HTTP 端点相同的请求字段，同步等待任务终态后
  返回同一个 `chat.completion` 对象；不再返回 task 描述符；公开参数不再接受
  `prompt`。内部 run 引擎继续使用异步 task 与 `ModelGateway`
- **接口**：`ai.generate`
- **验收要点**：`core.dispatch(app_token, "ai.generate", {model, messages})` 直接返回
  completion；`aios_task_id` 可用于审计/取消；相同幂等键与相同请求返回同一
  `aios_task_id`，不同请求 `CONFLICT`；8 个并发同步调用全部完成且无死锁
- **异常处理**：`stream=true` 返回 `NOT_SUPPORTED` 并提示使用 HTTP 端点；任务失败以
  原错误码抛出；等待超时 `DEADLINE_EXCEEDED`

### SFR-063 功能需求：采样参数透传到模型后端
- **来源**：SYS-056
- **描述**：`temperature`（0..2）、`top_p`（0..1）、`stop`（字符串或 ≤4 字符串）、
  `seed`（整数）在存在时写入 OpenAI 兼容请求体；未提供时不发送，保持既有请求形状
- **接口**：`OpenAICompatibleBackend.generate_messages/stream_generate/agent_step`
- **验收要点**：桩后端记录到的 payload 与请求逐字段一致；未提供的字段不出现在
  payload；`max_tokens` 仍受 profile ceiling 约束
- **异常处理**：越界值 `INVALID_ARGUMENT`；后端拒绝字段 `BACKEND_ERROR`

### SFR-064 功能需求：结构化输出
- **来源**：SYS-056
- **描述**：`response_format` 支持 `text`、`json_object` 与 `json_schema`；
  `json_schema` 的 schema 映射为 AIOS `output_schema`，既转发给后端也由平台用受限
  方言本地校验；`json_object` 只要求输出可解析为 JSON 对象
- **接口**：`aios/models/chat.py`、`aios/infra/schema.py::validate`
- **验收要点**：合法 schema 透传并在输出不符时 `SCHEMA_MISMATCH`；超出受限方言的
  关键字 `INVALID_ARGUMENT`；`output_schema` 与 `response_format` 同时出现拒绝
- **异常处理**：schema 非法 `INVALID_ARGUMENT`；模型输出非法 `SCHEMA_MISMATCH`

### SFR-065 功能需求：工具调用返回给客户端
- **来源**：SYS-056
- **描述**：接受 `tools`、`tool_choice`、`parallel_tool_calls` 并原样下发；模型返回的
  工具调用以 `tool_calls` 放入 assistant 消息，`finish_reason="tool_calls"`。平台
  **不执行**这些工具定义，也不因它们授予任何权限
- **接口**：`aios/models/backends.py::agent_step`、响应整形
- **验收要点**：桩后端返回 tool_calls 时响应含 `id/type/function.name/arguments`；
  请求中的工具定义不触发任何 `tool.invoke` 或车辆访问；`tool_choice` 原样下发
- **异常处理**：工具定义非法 `INVALID_ARGUMENT`；工具名或数量超限 `QUOTA_EXCEEDED`；
  上游返回非 function 调用 `BACKEND_ERROR`

### SFR-066 功能需求：图片 content-parts 只接受 data URL
- **来源**：SYS-056
- **描述**：`messages[].content` 可为 parts 数组，支持 `text` 与 `image_url`；图片
  只接受 `data:image/*;base64,...`，最多 8 张、单张 ≤4 MiB、总 ≤8 MiB；
  `http(s)` 远程 URL 显式拒绝
- **接口**：`aios/models/chat.py`、`/v1/chat/completions`
- **验收要点**：合法图片原样进入后端 messages；超过数量/大小 `QUOTA_EXCEEDED`；
  非 image MIME 或远程 URL `INVALID_ARGUMENT`；不发起任何网络抓取
- **异常处理**：data URL 结构非法 `INVALID_ARGUMENT`；profile 未声明 `vision`
  `NOT_SUPPORTED`

### NFR-048 非功能需求：参数封闭与 OpenAI 错误形状
- **来源**：SYS-056
- **类别**：兼容性
- **量化指标**：请求字段集合封闭；未支持字段 100% 返回 400 且 `error.code ==
  "unsupported_parameter"`、`error.param` 指向具体字段；0 个未知字段被静默丢弃；
  错误体只含 `message/type/param/code` 四个键
- **测量方式**：新增 OpenAI 兼容性用例覆盖每个支持字段与一组不支持字段

### NFR-049 非功能需求：同步等待不持有平台锁且并发有界
- **来源**：SYS-056
- **类别**：可靠性
- **量化指标**：同步模型调用在等待期间 0 次持有 `store.lock`；8 个并发同步
  `ai.generate` 在 10 s 内全部完成（fixture 后端）；同步等待并发上限 16、流式 8，
  超限返回 429；等待受任务 `timeout_ms`（≤300000 ms）约束
- **测量方式**：并发死锁回归用例与等待/流式槽位用例

### NFR-050 非功能需求：OpenAI SDK 一致性
- **来源**：SYS-056
- **类别**：兼容性
- **量化指标**：`openai` Python SDK 2.x 在未修改 SDK 代码的前提下完成非流式与流式
  chat completion；响应可被 SDK 反序列化为 `ChatCompletion` /
  `ChatCompletionChunk`；安装包缺失时该用例 skip 而非失败
- **测量方式**：新增 SDK 集成用例（urllib 线协议用例始终运行）

### NFR-051 非功能需求：工具定义不授予权限
- **来源**：SYS-056
- **类别**：安全
- **量化指标**：请求携带任意 `tools` 时，平台产生的 `tool.invoke` 子 run 数为 0；
  模型返回的 `tool_calls` 只出现在响应中，不写入任何执行队列；`role:"tool"` 内容
  只作为不可信数据进入消息列表
- **测量方式**：用例在携带工具定义的请求前后比对工具调用计数与审计事件
