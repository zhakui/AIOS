# 溯源矩阵

每条需求一行；任何一格为空即视为该阶段门禁未通过。阶段 2/3/4/5 结束时更新。

## 本文件的两个批次

**第 1 节（空气质量能力，`SYS-001`–`SYS-002`）是当前有效链路。** 其需求登记在
`docs/requirements/`，架构元素登记在 `docs/architecture/architecture.md`，
需求→架构双向映射见 `docs/architecture/traceability-architecture.md`。

**第 2 节（`1xx` 号段）是归档批次，不构成闭合链路，见该节的状态说明。** 它在工作发生时
记录了「代码落在哪里、由什么测试证明」，但它的上游需求从未按 AGENTS.md §3.1 登记——
`docs/requirements/` 中没有 `SYS-101` 及更早的登记，因此这批条目不满足 §3.2 的
「正向无遗漏 / 反向无凭空」。它的 `ARC-###` 与 `DDS-###` 同样未登记在
`docs/architecture/architecture.md` 与 `docs/design/` 中（那里只有 001–003 与 001–002 两处）。

保留它而不是删掉，是 §3.1 的要求：ID 一经分配永不重排、永不删除；但把它标成归档，
是为了不让它冒充一条已完成验证的链路。

---

## 1. 空气质量能力（声明式 DAG 组合，无平台代码改动）

决策记录：`docs/architecture/decisions/ADR-004-domain-capabilities-via-declarative-skills.md`
架构元素与需求覆盖：`docs/architecture/traceability-architecture.md`

| 需求 | 架构元素 | 详细设计 | 代码位置 | 测试 |
|---|---|---|---|---|
| SYS-001 | ARC-001 | DDS-001 | `examples/chat_demo/workflow-air-quality.json` | `tests/test_air_quality_workflow.py::test_city_resolves_and_returns_measurements` |
| SFR-001 | ARC-001 | DDS-001 | `examples/chat_demo/workflow-air-quality.json`；`agent/runs/executors/tool.py` | 同上 |
| SFR-002 | ARC-001 | DDS-001 | `examples/chat_demo/workflow-air-quality.json` | 同上 |
| NFR-001 | ARC-001 | — | 无产品代码改动；`aios/infra/catalog.py` 补登一行已路由方法 | `git diff`（零产品代码改动） |
| NFR-002 | ARC-003 | DDS-001 | `agent/runs/executors/tool.py`（工具门）；`services/network/network.py::submit`（服务白名单） | `tests/test_air_quality_workflow.py::test_undeclared_service_blocks_the_run` |
| NFR-003 | ARC-002 | DDS-001 | `examples/chat_demo/workflow-air-quality.json`（两个 tool 节点） | `tests/test_air_quality_workflow.py::test_both_requests_are_metered` |
| NFR-004 | ARC-001 | DDS-001 | `examples/chat_demo/workflow-air-quality.json` | `tests/test_air_quality_workflow.py::test_city_resolves_and_returns_measurements` |
| NFR-005 | ARC-002 | DDS-002 | `examples/chat_demo/network-service-air-quality.json`、`network-service-geocoding.json` | `tests/test_air_quality_workflow.py::test_missing_place_name_fails_the_run_without_calling_out` |

> `SYS-002` 不单列：它由 `SFR-002` 及其 NFR 承接，映射见
> `docs/architecture/traceability-architecture.md` 第 1 节。

### 本批次的已知缺口

| 项 | 说明 |
| --- | --- |
| NFR-002 只覆盖一类越权 | 需求措辞是「2 类越权用例全部拒绝」，测试中只有**未声明服务**一类；另一类（服务已声明但权限未授予）尚无用例 |
| NFR-004 的 P95 数字不可复现 | 需求写的测量方式是 `.scratch/e2e.py`，该脚本不在版本控制中；表中测试只能证明模型轮次为 2，不能证明 8.5s→5.5s |
| NFR-001 无 DDS | 架构决定本身就是「无落点」，因此没有指派的函数或类 |

---

## 2. 名词体系重构（2026-10-09 起，六阶段）——归档批次

**状态：归档。** 上游 `SYS-1xx` / `SFR-1xx` / `NFR-1xx` 从未在
`docs/requirements/` 登记，`ARC-1xx` / `DDS-1xx` 亦未在架构与详细设计文档中登记，
因此本节不满足 §3.2。它作为工作记录保留；要重新启用，须先在 `docs/requirements/`
补登上游需求，再在 `docs/architecture/architecture.md` 补登架构元素。

决策记录：`docs/architecture/decisions/ADR-002-terminology-split.md`

| 需求 | 阶段 | 架构元素 | 详细设计 | 代码位置 | 测试 |
|---|---|---|---|---|---|
| SYS-101 平台名词无语歧义，Skill/Workflow/工具/Callable/平台工具/平台服务各有唯一定义 | Phase 0 | ARC-101 | DDS-101 | `contracts/00-glossary.md`；`contracts/02`、`05`、`06` 与 `README.md` 的术语指向 | `tests/test_catalog.py`（目录与路由一致） |
| SFR-101 Agent 直接引用 Workflow，DAG 不借道 Skill | Phase 1 | ARC-102 | DDS-102 | `agent/definitions.py:13`（allowed 增 `workflows`）、`agent/runs/executors/agent.py:82`（解析为 `workflow_<n>` 函数） | `tests/test_agent_workflow_refs.py::test_agent_definition_accepts_workflows`、`::test_unknown_workflow_fails_the_run` |
| NFR-101 Agent 引用 Workflow 不得放宽权限 | Phase 1 | ARC-102 | DDS-102 | `agent/runs/executors/agent.py:83`（`permit(role,"workflow.execute")`） | `tests/test_agent_workflow_refs.py::test_undeclared_workflow_execute_permission_blocks_the_run` |
| NFR-102 Workflow 引用纳入 run 的 provenance | Phase 1 | ARC-102 | DDS-102 | `agent/runs/executors/agent.py:91`（refs 追加 workflow 引用） | `tests/test_agent_workflow_refs.py::test_agent_definition_accepts_workflows` |
| SYS-102 Skill 收敛为方法层，不承载 DAG | Phase 2 | ARC-101 | DDS-101 | `agent/definitions.py`（拒绝 `workflow` 键），`agent/skills/registry.py` | `tests/test_air_quality_workflow.py::test_a_skill_may_no_longer_carry_a_dag` |
| SFR-102 DAG 以外部队列方式动态提供，不写死进产品代码 | Phase 2 | ARC-103 | DDS-103 | `agent/workflow/root.py`、`control/core.py`（`workflow_root`） | `tests/test_extensions.py::test_workflow_root_documents_are_listed_and_executable` |
| NFR-103 工作流文档变更使引用它的 run 失效 | Phase 2 | ARC-103 | DDS-103 | `services/bus.py`（`resolve_workflow` + `refs_valid` 的 `workflow` 分支） | `tests/test_air_quality_workflow.py::test_city_resolves_and_returns_measurements` |
| NFR-104 单个畸形工作流文档不得影响启动 | Phase 2 | ARC-103 | DDS-103 | `agent/workflow/root.py::load_all` | `tests/test_extensions.py`（WorkflowRoot 加载） |
| SYS-103 空气质量能力以 DAG 形式提供 | Phase 2 | ARC-001 | DDS-001 | `examples/chat_demo/workflow-air-quality.json`、`examples/chat_demo/main.py::ensure_workflow` | `tests/test_air_quality_workflow.py::test_city_resolves_and_returns_measurements` |
| SFR-103 Skill 可用 Markdown 编写，机器字段走正文围栏 | Phase 2b | ARC-104 | DDS-104 | `agent/skills/markdown.py`、`agent/prompts/documents.py` | `tests/test_skill_markdown.py::test_prose_sections_render_into_instructions` |
| NFR-105 `content` 与 `definition` 互斥，且仅 Skill 开放 | Phase 2b | ARC-104 | DDS-104 | `services/bus.py::_compile_definition` | `tests/test_skill_markdown.py::test_content_and_definition_are_mutually_exclusive` |
| NFR-106 提示文档与 Skill 的 front matter 规则不得互相削弱 | Phase 2b | ARC-104 | DDS-104 | `agent/prompts/documents.py::split`、`agent/skills/markdown.py::_front_matter` | `tests/test_prompt_documents.py`（既有）+ `tests/test_skill_markdown.py` |
| SYS-104 Tool 与 Callable 分离：Tool 是实现，Callable 是门控契约 | Phase 3 | ARC-105 | DDS-105 | `agent/tools/registry.py` | `tests/test_callable_alias.py::test_platform_methods_are_partitioned` |
| SFR-104 平台方法按「有无自有状态子系统」分类 | Phase 3 | ARC-105 | DDS-105 | `agent/tools/registry.py::KIND_OF_METHOD` | `tests/test_callable_alias.py::test_subscription_is_a_service_not_a_tool` |
| NFR-107 `tool.*` 与 `callable.*` 行为完全等价 | Phase 3 | ARC-105 | DDS-105 | `services/bus.py::handles` / `_tool` / `_asset_method` | `tests/test_callable_alias.py::test_register_is_the_same_row_either_name` |
| NFR-108 不得同时给出 implementation 与 binding；未知 kind 报 NOT_SUPPORTED | Phase 3 | ARC-105 | DDS-105 | `agent/tools/registry.py::validate` | `tests/test_callable_alias.py::test_implementation_and_binding_are_mutually_exclusive` |
| NFR-109 未声明 permissions 时继承所达方法的最小权限 | Phase 3 | ARC-105 | DDS-105 | `agent/tools/registry.py::validate` | `tests/test_callable_alias.py::test_a_declaration_inherits_its_targets_minimum_permissions` |
| NFR-110 方法目录不得漏登新路由 | Phase 3 | ARC-101 | DDS-101 | `infra/catalog.py`（`callable.*`） | `tests/test_catalog.py::test_every_dispatched_literal_is_catalogued` |
| SYS-105 接入层两种机制（MCP / 网络服务）职责与托管强度有明确文档 | Phase 4 | ARC-106 | DDS-106 | `contracts/05-runtime-and-deployment.md`「接入层」、`contracts/06`、`README.md` | 文档一致性（术语表 ↔ 契约 ↔ README） |
| NFR-111 `policy` 层不得依赖任何领域包 | Phase 5 | ARC-107 | DDS-107 | `policy/`（learning 迁至 `services/`） | `tests/test_layering.py::test_no_upward_imports` |
| NFR-112 分层规则由测试守护，新增包必须显式归类 | Phase 5 | ARC-107 | DDS-107 | `tests/test_layering.py`、`contracts/00-glossary.md` §4 | `tests/test_layering.py::test_every_layer_package_is_mapped` |
| NFR-113 `aios/platform` → `aios/policy`、`aios/kernel` → `aios/control` 后引用全部更新 | Phase 5 | ARC-107 | DDS-107 | 51 个 `.py` import 行 + 10 份 Markdown | `tests/test_layering.py` + 全量测试 |
| SYS-106 单个工具结果不得耗尽 Agent 模型上下文 | Phase 6 | ARC-110 | DDS-108 | `agent/runs/executors/agent.py::_inline_tool_result` | `tests/test_tool_result_spill.py::test_a_large_tool_result_is_spilled_not_inlined` |
| SFR-104 溢出的工具结果可分页读回 | Phase 6 | ARC-110 | DDS-108 | `control/router/artifacts.py`、`agent/tools/registry.py` | `tests/test_tool_result_spill.py::test_the_spilled_body_pages_back_through_the_tool_gate` |
| NFR-114 Agent 模型上下文上限提至 1 MiB，会话一致 | Phase 6 | ARC-110 | DDS-108 | `agent/runs/executors/agent.py:CONTEXT_BUDGET`、`agent/sessions/sessions.py:SESSION_BUDGET` | `tests/test_tool_result_spill.py::test_context_ceiling_is_one_mebibyte` |
| NFR-115 上下文临近上限时降级而非拒绝 | Phase 6 | ARC-110 | DDS-108 | `agent/runs/loop.py::should_degrade` | `tests/test_tool_result_spill.py::test_a_run_close_to_the_context_ceiling_degrades_instead_of_failing` |

---

## 附带修正

`aios/infra/catalog.py` 补登 `network.status`（早已路由但不在方法目录）。由
`tests/test_catalog.py::test_every_dispatched_literal_is_catalogued` 与
`test_no_catalogued_method_is_fabricated` 双向守护。

---

## 长输出 / 截断批次（Phase 7）

| SYS-003 | ARC-004 | DDS-004 | `aios/models/backends.py::OpenAICompatibleBackend._finish_reason` | `tests/test_truncation.py::test_finish_reason_reaches_the_task_result` |
| SYS-004 | ARC-006、ARC-007 | DDS-006 | `aios/agent/runs/router.py::Router._maybe_resume` | `tests/test_truncation.py::test_a_truncated_step_resumes_and_completes` |
| SYS-005 | ARC-007 | DDS-006 | `aios/agent/runs/router.py::Router._carries` | `tests/test_truncation.py::test_an_unfinished_but_non_truncated_answer_is_not_resumed` |
| SYS-006 | —（不新建实现） | —（见 ADR-006「SYS-006 为何不单独建条目」） | — | — |
| SYS-007 | ARC-005 | DDS-005 | `aios/models/tasks.py::AIRuntime._max_tokens` | `tests/test_truncation.py::test_a_declared_ceiling_is_enforced_at_submit` |
| SFR-003 | ARC-004 | DDS-004 | `aios/models/backends.py::OpenAICompatibleBackend.generate_messages` | `tests/test_truncation.py::test_finish_reason_reaches_the_task_result` |
| SFR-004 | ARC-004 | DDS-003 | `aios/infra/truncation.py::classify` | `tests/test_truncation.py::test_a_length_finish_is_truncation_even_with_content` |
| SFR-005 | ARC-004 | DDS-004 | `aios/models/backends.py::OpenAICompatibleBackend._finish_reason` | `tests/test_truncation.py::test_a_non_string_finish_reason_is_refused` |
| SFR-006 | ARC-006、ARC-007 | DDS-006 | `aios/agent/runs/router.py::Router._maybe_resume` | `tests/test_truncation.py::test_a_resume_is_budgeted_and_bounded` |
| SFR-007 | ARC-005 | DDS-005 | `aios/models/tasks.py::AIRuntime._max_tokens` | `tests/test_truncation.py::test_an_undeclared_profile_keeps_the_platform_default` |
| SFR-008 | ARC-005 | DDS-007 | `aios/models/tasks.py::AIRuntime._reasoning_effort` | `tests/test_truncation.py::test_reasoning_effort_is_validated_and_forwarded` |
| NFR-006 | ARC-004 | DDS-004 | `aios/models/backends.py::OpenAICompatibleBackend._finish_reason` | `tests/test_truncation.py::test_a_non_string_finish_reason_is_refused` |
| NFR-007 | ARC-006、ARC-007 | DDS-006 | `aios/agent/runs/router.py::Router.MAX_RESUME` | `tests/test_truncation.py::test_a_resume_is_budgeted_and_bounded` |
| NFR-008 | ARC-005、ARC-007 | DDS-005、DDS-006、DDS-007 | `aios/models/tasks.py::AIRuntime._max_tokens`、`router.py::Router._maybe_resume` | `tests/test_truncation.py::test_max_resume_zero_keeps_the_old_behaviour` |
| NFR-009 | ARC-004 | DDS-003 | `aios/infra/truncation.py::classify` | `tests/test_truncation.py::test_a_normal_stop_is_never_flagged` |
| NFR-010 | ARC-004 | DDS-003 | `aios/agent/runs/router.py::Router._maybe_resume` | `tests/test_truncation.py::test_an_event_carries_no_generated_text` |

---

---

## 长输出治理第二批（Phase 8）

| SYS-008 | ARC-008 | DDS-008、DDS-016 | `aios/agent/runs/router.py::Router._model_task`、`profiles.py::ModelProfiles.output_ceiling` | `tests/test_long_output.py::test_a_run_may_ask_beyond_the_old_4096_ceiling` |
| SYS-009 | ARC-009 | DDS-009 | `aios/agent/runs/router.py::Router._model_task` | `tests/test_long_output.py::test_reasoning_effort_on_a_profile_without_the_capability_is_refused` |
| SYS-010 | ARC-010 | DDS-010 | `aios/agent/prompts/directives.py::render_directives` | `tests/test_long_output.py::test_declared_directives_are_appended_after_invariants` |
| SYS-011 | ARC-012、ARC-013 | DDS-012、DDS-013、DDS-014、DDS-015 | `aios/agent/runs/split.py::plan`、`router.py::Router._split_task` | `tests/test_long_output.py::test_a_length_finish_on_a_declared_node_expands_into_subtasks` |
| SYS-012 | ARC-011 | DDS-011 | `aios/models/backends.py::FixtureBackend` | `tests/test_long_output.py::test_the_fixture_backend_reports_a_finish_reason` |
| SFR-009 | ARC-010 | DDS-010 | `aios/agent/prompts/directives.py` | `tests/test_long_output.py::test_declared_directives_are_appended_after_invariants` |
| SFR-010 | ARC-010 | DDS-010 | `aios/agent/runs/executors/agent.py::step_agent` | `tests/test_long_output.py::test_an_unknown_directive_name_is_refused_at_registration` |
| SFR-011 | ARC-013 | DDS-014 | `aios/agent/runs/split.py::plan` | `tests/test_long_output.py::test_an_undeclared_node_is_never_split` |
| SFR-012 | ARC-013 | DDS-015 | `aios/agent/runs/router.py::Router._split_task` | `tests/test_long_output.py::test_the_default_merge_is_a_concatenation_and_costs_nothing` |
| SFR-013 | ARC-013 | DDS-014 | `aios/agent/runs/split.py::plan` | `tests/test_long_output.py::test_recursive_splitting_stops_at_the_declared_level` |
| SFR-014 | ARC-012 | DDS-013 | `aios/agent/runs/executors/workflow.py::step_workflow` | `tests/test_long_output.py::test_a_wide_fanout_spills_instead_of_exceeding_the_checkpoint_ceiling` |
| SFR-015 | ARC-011 | DDS-011 | `aios/models/backends.py::FixtureBackend` | `tests/test_long_output.py::test_the_smoke_run_can_exercise_the_truncation_path` |
| SFR-016 | ARC-009 | DDS-009 | `aios/models/profiles.py::ModelProfiles.capabilities` | `tests/test_long_output.py::test_a_run_request_overrides_the_asset_declaration` |
| NFR-011 | ARC-008、ARC-009、ARC-010 | DDS-008、DDS-009、DDS-010 | `aios/agent/runs/router.py::Router._model_task` | `tests/test_long_output.py::test_not_declaring_reasoning_effort_leaves_the_request_unchanged` |
| NFR-012 | ARC-013 | DDS-014 | `aios/agent/runs/split.py::plan` | `tests/test_long_output.py::test_the_plan_is_a_pure_function_of_its_input` |
| NFR-013 | ARC-012、ARC-013 | DDS-012、DDS-015 | `aios/agent/runs/router.py::Router._split_task` | `tests/test_long_output.py::test_subtasks_run_as_ordinary_child_runs_and_are_charged_to_the_root` |
| NFR-014 | ARC-013 | DDS-015 | `aios/agent/runs/engine.py::Runs.submit` | `tests/test_long_output.py::test_cancelling_the_parent_cancels_the_split_children` |
| NFR-015 | ARC-009 | DDS-009 | `aios/agent/runs/router.py::Router._model_task` | `tests/test_long_output.py::test_reasoning_effort_on_a_profile_without_the_capability_is_refused` |
| NFR-016 | ARC-008 | DDS-016 | `aios/agent/runs/engine.py::Runs.settle` | `tests/test_long_output.py::test_a_provider_reporting_more_than_max_tokens_does_not_go_negative` |

---


| SYS-013 | ARC-014、ARC-016 | DDS-017 | `aios/agent/runs/router.py::Router._retry_empty` | `tests/test_empty_answer_recovery.py::test_an_answerless_call_is_retried_with_double_the_budget` |
| SYS-014 | ARC-014 | DDS-018 | `aios/agent/runs/router.py::Router._model` | `tests/test_empty_answer_recovery.py::test_an_empty_continuation_keeps_the_partial_answer` |
| SYS-015 | ARC-015 | DDS-019 | `aios/agent/runs/decompose.py::recover` | `tests/test_long_output.py::test_a_length_finish_on_a_declared_node_expands_into_subtasks` |
| SFR-017 | ARC-014 | DDS-017 | `aios/agent/runs/router.py::Router._retry_empty` | `tests/test_empty_answer_recovery.py::test_the_records_are_bounded_and_then_the_real_error_surfaces` |
| SFR-018 | ARC-014 | DDS-018 | `aios/agent/runs/router.py::Router._model` | `tests/test_empty_answer_recovery.py::test_the_degradation_is_recorded` |
| SFR-019 | ARC-015 | DDS-019 | `aios/agent/runs/decompose.py::recover` | `tests/test_long_output.py::test_an_undeclared_node_is_never_split` |
| NFR-017 | ARC-014 | DDS-017 | `aios/agent/runs/router.py::Router._retry_empty` | `tests/test_empty_answer_recovery.py::test_the_retry_stops_at_the_profiles_ceiling` |
| NFR-018 | ARC-014、ARC-016 | DDS-017 | `aios/agent/runs/router.py::Router._refuse_empty` | `tests/test_empty_answer_recovery.py::test_a_non_empty_failure_is_not_retried` |
| NFR-019 | ARC-015 | DDS-019 | `aios/agent/runs/decompose.py::recover` | `tests/test_long_output.py::test_subtasks_run_as_ordinary_child_runs_and_are_charged_to_the_root` |

---

## 长输出治理第三批（Phase 9）

## 验证记录

- 单元测试：496 passed, 1 skipped（`python -m unittest discover -s tests`）
- 冒烟：`python -m tools.smoke`、`python -m tools.managed_smoke` 均通过
- 端到端：空气质量 DAG 在本地桩服务取回 PM2.5/AQI，第二次请求的坐标由第一次解析结果注入

- Phase 9（长输出治理第三批）已实现：`tests/test_empty_answer_recovery.py` 11 项——空回答双倍预算重试、有界与档案上限、opt-in 默认关闭、空续写保留半成品、非空失败不误触发
- Phase 8（长输出治理第二批）已实现：`tests/test_long_output.py` 30 项——档案上限、思考强度能力闸门、预算指令、模拟截断信号、节点预算注册期求和、子输出溢写、截断证据驱动的自动拆解与默认拼接合并、预约结算退差
- `serve --models-config` 启动路径已修复（`core` 原先只在 else 分支构造），并加回归测试 `tests/test_cli.py::test_serve_builds_a_core_with_a_model_config`
> 工作流根目录默认 `<home>/workflows`，用 `workflow_root=<path>` 覆盖。
| SYS-016 | ARC-017 | DDS-020、DDS-021 | `aios/agent/tools/registry.py::PLATFORM_TOOLS`、`aios/agent/runs/executors/tool.py::step_tool` | `tests/test_agent_rag_tools.py::test_a_retrieval_tool_returns_sources_not_a_run_descriptor` |
| SYS-017 | ARC-017 | DDS-020 | `aios/agent/runs/executors/tool.py::step_tool` | `tests/test_agent_rag_tools.py::test_waiting_costs_no_second_tool_call` |
| SYS-018 | ARC-017 | DDS-021 | `aios/agent/tools/registry.py::PLATFORM_TOOLS` | `tests/test_agent_rag_tools.py::test_the_tools_appear_only_when_both_permissions_are_granted` |
| SFR-020 | ARC-017 | DDS-020 | `aios/agent/runs/executors/tool.py::step_tool` | `tests/test_agent_rag_tools.py::test_a_retrieval_tool_returns_sources_not_a_run_descriptor` |
| SFR-021 | ARC-017 | DDS-021 | `aios/agent/tools/registry.py::PLATFORM_TOOLS` | `tests/test_agent_rag_tools.py::test_the_tools_appear_only_when_both_permissions_are_granted` |
| SFR-022 | ARC-017 | DDS-021 | `aios/agent/tools/registry.py::BUILTIN_SCHEMAS` | `tests/test_agent_rag_tools.py::test_lexical_retrieval_needs_no_embedding_permission` |
| NFR-020 | ARC-017 | DDS-020 | `aios/agent/runs/executors/tool.py::step_tool` | `tests/test_agent_rag_tools.py::test_calling_retrieval_without_rag_read_is_refused` |
| NFR-021 | ARC-017 | DDS-020 | `aios/agent/runs/executors/tool.py::step_tool` | `tests/test_agent_rag_tools.py::test_waiting_costs_no_second_tool_call` |
| SYS-019 | ARC-018 | DDS-023 | `aios/agent/runs/executors/agent.py::_model_with_retry` | `tests/test_transient_retry.py::test_an_agent_turn_survives_one_transient_model_failure` |
| SYS-019 | ARC-018 | DDS-023 | `aios/agent/runs/loop.py::retry_allowed` | `tests/test_transient_retry.py::test_a_retry_that_cannot_finish_inside_the_deadline_is_refused` |
| SYS-020 | ARC-018 | DDS-023 | `aios/agent/runs/router.py::_task_failure` | `tests/test_transient_retry.py::test_a_codeless_message_error_still_names_its_code` |
| SFR-023 | ARC-018 | DDS-023 | `aios/agent/runs/executors/agent.py::MAX_MODEL_ATTEMPTS` | `tests/test_transient_retry.py::test_a_second_failure_still_fails_the_run` |
| NFR-022 | ARC-018 | DDS-023 | `aios/agent/runs/loop.py::RETRYABLE` | `tests/test_transient_retry.py::test_a_timeout_is_worth_retrying_but_a_rejection_is_not` |
| SYS-019 | ARC-019 | DDS-024 | `aios/agent/runs/engine.py::Runs.tick` | `tests/test_stress_findings.py::test_one_timeout_is_recorded_the_same_way_every_time` |
| SYS-020 | ARC-019 | DDS-024 | `aios/agent/runs/engine.py::Runs.cancel` | `tests/test_stress_findings.py::test_a_timeout_carries_a_reason_so_it_is_not_mistaken_for_a_cancel` |
| SFR-023 | ARC-019 | DDS-024 | `aios/agent/runs/engine.py::Runs._carries_text` | `tests/test_stress_findings.py::test_a_budget_stop_returns_the_partial_answer_instead_of_nothing` |
| NFR-022 | ARC-019 | DDS-024 | `aios/control/admin.py::Admin._system_metrics` | `tests/test_stress_findings.py::test_metrics_reports_paused_runs_after_a_restart` |
| SYS-019 | ARC-020 | DDS-025 | `aios/agent/runs/engine.py::Runs._evict_history` | `tests/test_run_history_eviction.py::test_crossing_the_cap_evicts_rather_than_refuses` |
| SFR-023 | ARC-020 | DDS-025 | `aios/agent/runs/engine.py::Runs._evict_history` | `tests/test_run_history_eviction.py::test_a_live_run_is_never_evicted` |
| NFR-022 | ARC-020 | DDS-025 | `aios/control/admin.py::Admin._system_metrics` | `tests/test_run_history_eviction.py::test_eviction_is_announced` |
| SYS-019 | ARC-021 | DDS-026 | `aios/agent/runs/engine.py::Runs.tick` | `tests/test_queue_starvation.py::test_runs_stuck_behind_a_full_queue_still_time_out` |
| NFR-022 | ARC-021 | DDS-026 | `aios/agent/runs/engine.py::Runs.tick` | `tests/test_queue_starvation.py::test_a_timed_out_queue_names_its_reason` |
| SYS-019 | ARC-022 | DDS-027 | `aios/infra/manifest.py::MAX_ACTIVE_RUNS` | `tests/test_capacity_limits.py::test_the_admission_gate_is_wide_enough_to_be_a_queue` |
| SFR-023 | ARC-022 | DDS-027 | `aios/models/tasks.py::AIRuntime._finish` | `tests/test_capacity_limits.py::test_concurrent_finishes_and_cancellations_do_not_interleave` |
| NFR-022 | ARC-022 | DDS-027 | `aios/models/tasks.py::AIRuntime.submit` | `tests/test_capacity_limits.py::test_a_busy_slot_is_a_wait_and_not_a_verdict` |
| SYS-019 | ARC-019 | DDS-028 | `tests/test_core.py::wait_settled` | `tests/test_capacity_limits.py::test_a_busy_slot_is_a_wait_and_not_a_verdict` |
| NFR-022 | ARC-019 | DDS-028 | `tests/test_long_output.py::test_a_failed_subtask_degrades_to_a_placeholder_segment` | `tests/test_long_output.py::test_a_failed_subtask_degrades_to_a_placeholder_segment` |
| SYS-019 | ARC-022 | DDS-029 | `aios/control/core.py::Core.start` | `tests/test_serve_startup.py::test_server_starts_stops_and_reports_its_port` |
| NFR-022 | ARC-022 | DDS-029 | `aios/control/core.py::Core._loop` | `tests/test_scheduler.py::test_a_due_schedule_launches_a_run_that_actually_executes` |
| SFR-023 | ARC-022 | DDS-029 | `aios/models/tasks.py::AIRuntime.on_complete` | `tests/test_execution_loop.py::test_oscillation_is_not_flagged_while_waiting_on_outstanding_work` |
| SYS-020 | ARC-022 | DDS-030 | `aios/infra/database/store.py::Store.transaction` | `tests/test_capacity_limits.py::test_concurrent_finishes_and_cancellations_do_not_interleave` |
| NFR-022 | ARC-022 | DDS-030 | `aios/control/admin.py::Admin._apps_uninstall` | `tests/test_core.py::test_uninstall_leaves_no_row_of_the_installation_anywhere` |
| SYS-019 | ARC-020 | DDS-031 | `aios/agent/runs/engine.py::Runs._trim_events` | `tests/test_run_history_eviction.py::test_the_oldest_terminal_run_is_evicted_first` |
| NFR-022 | ARC-020 | DDS-031 | `aios/agent/runs/engine.py::RUN_EVENT_CAP` | `tests/test_run_history_eviction.py::test_crossing_the_cap_evicts_rather_than_refuses` |
| SYS-019 | ARC-022 | DDS-032 | `aios/agent/runs/engine.py::Runs.submit` | `tests/test_capacity_limits.py::test_concurrent_finishes_and_cancellations_do_not_interleave` |
| SFR-023 | ARC-022 | DDS-032 | `aios/agent/runs/engine.py::Runs.charge` | `tests/test_capacity_limits.py::test_a_busy_slot_is_a_wait_and_not_a_verdict` |
| NFR-022 | ARC-022 | DDS-032 | `aios/agent/runs/engine.py::Runs.tick` | `tests/test_queue_starvation.py::test_runs_stuck_behind_a_full_queue_still_time_out` |
| SYS-020 | ARC-019 | DDS-033 | `aios/agent/sessions/sessions.py::Sessions.compact` | `tests/test_context_compaction.py::test_a_long_session_is_compacted_instead_of_rejected` |
| NFR-022 | ARC-019 | DDS-033 | `aios/policy/guardrails.py::_CREDENTIAL_PATTERN` | `tests/test_governance.py::test_credential_echo_does_not_block_words_that_merely_contain_one` |
| SYS-020 | ARC-019 | DDS-034 | `aios/control/admin.py::Admin._apps_uninstall` | `tests/test_core.py::test_uninstall_leaves_no_row_of_the_installation_anywhere` |
| NFR-022 | ARC-019 | DDS-034 | `aios/infra/trace.py::disable` | `tests/test_trace.py::test_a_file_sink_releases_its_handle_when_tracing_stops` |
| SYS-019 | ARC-019 | DDS-035 | `tests/test_long_output.py::drain` | `tests/test_long_output.py::test_a_failed_subtask_degrades_to_a_placeholder_segment` |
| NFR-022 | ARC-019 | DDS-035 | `tests/test_core.py::wait_settled` | `tests/test_long_output.py::test_subtasks_run_as_ordinary_child_runs_and_are_charged_to_the_root` |
| SYS-020 | ARC-019 | DDS-036 | `aios/control/router/capabilities.py::CapabilitiesRouter.handle` | `tests/test_catalog.py::test_the_capability_list_can_actually_be_produced` |
| NFR-022 | ARC-019 | DDS-036 | `aios/control/router/capabilities.py` | `tests/test_layering.py::test_no_upward_imports` |
| SYS-020 | ARC-022 | DDS-037 | `aios/control/core.py::Core._reap_exited` | `tests/test_android_host.py::test_signed_apk_deployment_lifecycle_and_uninstall` |
| NFR-022 | ARC-022 | DDS-037 | `aios/control/core.py::Core.tick` | `tests/test_core.py::test_user_switch_revokes_session_and_filters_data` |
| SYS-019 | ARC-022 | DDS-038 | `aios/agent/sessions/sessions.py::Sessions.transition` | `tests/test_platform.py::test_a_session_whose_deadline_passed_while_the_platform_was_down_is_swept` |
| SFR-023 | ARC-022 | DDS-038 | `aios/agent/sessions/sessions.py::Sessions.transition` | `tests/test_platform.py::test_an_expired_session_stays_terminal` |
| NFR-022 | ARC-022 | DDS-038 | `aios/agent/sessions/sessions.py::Sessions.get` | `tests/test_platform.py::test_session_attach_compact_fork_and_expiry` |
| SYS-019 | ARC-022 | DDS-039 | `aios/control/core.py::Core.tick` | `tests/test_platform.py::test_a_failing_pass_does_not_take_the_scheduler_down` |
| NFR-022 | ARC-022 | DDS-039 | `aios/control/core.py::Core._loop` | `tests/test_platform.py::test_a_failure_outside_the_sweeps_still_does_not_take_the_scheduler_down` |
| NFR-022 | ARC-022 | DDS-039 | `aios/control/core.py::Core._scheduler_failed` | `tests/test_catalog.py::test_every_dispatched_literal_is_catalogued` |
| SYS-019 | ARC-022 | DDS-040 | `aios/services/isolate/parser_worker.py::main` | `tests/test_platform.py::test_the_pdf_worker_extracts_text_on_this_platform` |
| NFR-022 | ARC-022 | DDS-040 | `aios/services/isolate/parser_worker.py::main` | `tests/test_platform.py::test_pdf_docx_parsers_and_summary_lineage` |




---

## 三梯队补齐批次（2026-10-23，DDS-041..054）

来源：`docs/aios-vs-open-aios-gap.md` 的三梯队计划；需求登记 SYS-021..036、
SFR-024..038、NFR-023..030；架构元素 ARC-023..027。

| 需求 | 架构元素 | 详细设计 | 代码位置 | 测试 |
|---|---|---|---|---|
| SYS-021 | ARC-023 | DDS-041 | `aios/models/packages.py::pack_model`、`read_model_package` | `tests/test_model_packages.py::test_tampered_blob_is_refused` |
| SYS-022 | ARC-023 | DDS-042 | `aios/models/manager.py::ModelManager.load`、`unload` | `tests/test_model_packages.py::test_install_load_unload_remove_roundtrip` |
| SYS-023 | ARC-023 | DDS-043 | `aios/models/local_backend.py::InlineLocalBackend`、`local_backend_from_profile_config` | `tests/test_model_packages.py::test_inline_local_is_deterministic` |
| SYS-024 | ARC-023 | DDS-044 | `aios/infra/audio.py::AudioAdapter`、`aios/control/router/sensing.py` | `tests/test_model_packages.py::test_local_kind_routes_to_the_protocol_slot` |
| SYS-025 | ARC-023 | DDS-041 | `aios/infra/manifest.py::RESOURCES`（npu.session） | `tests/test_model_packages.py::test_system_support_reports_the_resource_kernel` |
| SYS-026 | ARC-023 | DDS-042 | `aios/models/manager.py::ModelManager._enforce_budget`、`evict_to_budget` | `tests/test_model_packages.py::test_residency_budget_evicts_lower_level_first` |
| SYS-027 | ARC-025 | DDS-047 | `aios/control/supervisor.py::Supervisor.start`、`aios/services/isolate/process_host.py::_apply_budgets` | `tests/test_process_budget.py::test_readiness_line_reports_per_field_sources` |
| SYS-028 | ARC-024 | DDS-045 | `aios/interface/stream.py::stream_response`、`aios/interface/http.py::Handler._stream` | `tests/test_stream.py::test_sse_stream_ordered_frames_and_done` |
| SYS-029 | ARC-024 | DDS-046 | `aios/mcp_server.py::StdioSession.handle`、`TOOLS` | `tests/test_mcp_server.py::test_initialize_tools_list_and_call` |
| SYS-030 | ARC-025 | DDS-048 | `aios/control/core.py::Core._watchdog_loop` | `tests/test_scheduler.py::test_scheduler_restarts_after_kill` |
| SYS-031 | ARC-026 | DDS-049 | `aios/control/router/vehicle.py::VehicleRouter.admit`（热门禁）、`aios/infra/vehicle.py::SIGNAL_PERMISSIONS` | `tests/test_core.py::test_thermal_admission_gate` |
| SYS-032 | ARC-023 | DDS-050 | `contracts/05-runtime-and-deployment.md`（模型包与 OTA 节） | `tests/test_model_packages.py::test_system_support_reports_the_resource_kernel` |
| SYS-033 | ARC-026 | DDS-051 | `aios/infra/vehicle.py::VSS_REGISTRY`、`aios/control/router/vehicle.py`（vehicle.vss_map） | `tests/test_core.py::test_vehicle_vss_map` |
| SYS-034 | ARC-027 | DDS-052 | `aios/infra/idl.py::build_idl`、`aios/control/core.py`（system.idl） | `tests/test_core.py::test_system_idl_covers_catalog` |
| SYS-035 | ARC-027 | DDS-053 | `aios/agent/runs/executors/evaluation.py::_judge`、`aios/agent/definitions.py::dataset` | `tests/test_judge_assertion.py::test_a_judge_case_scores_the_output` |
| SYS-036 | ARC-027 | DDS-054 | `aios/selfhost.py::selfhost`、`aios/interface/cli.py`（selfhost 命令） | `tests/test_selfhost.py::test_governance_documents_are_ingested_and_retrievable` |
| SFR-024 | ARC-023 | DDS-041 | `aios/control/admin.py::_model_package_install` | `tests/test_model_packages.py::test_unsigned_package_requires_signature` |
| SFR-025 | ARC-023 | DDS-042 | `aios/models/manager.py::STATES` | `tests/test_model_packages.py::test_foreground_instance_needs_force_to_unload` |
| SFR-026 | ARC-023 | DDS-043 | `aios/models/local_backend.py::local_backend_from_profile_config` | `tests/test_model_packages.py::test_unknown_local_keys_are_refused` |
| SFR-027 | ARC-023 | DDS-044 | `aios/control/router/sensing.py`（audio.recognize/speak 注入分支） | `tests/test_model_packages.py::test_system_support_reports_the_resource_kernel` |
| SFR-028 | ARC-023 | DDS-041 | `aios/infra/manifest.py::RESOURCES` | `tests/test_model_packages.py::test_system_support_reports_the_resource_kernel` |
| SFR-029 | ARC-023 | DDS-042 | `aios/models/manager.py::LEVELS`、`DEFAULT_RESIDENCY_BUDGET` | `tests/test_model_packages.py::test_residency_budget_evicts_lower_level_first` |
| SFR-030 | ARC-025 | DDS-047 | `aios/control/supervisor.py::support`（development 预算放行） | `tests/test_process_budget.py::test_enforced_memory_cap_actually_bounds_the_child` |
| SFR-031 | ARC-024 | DDS-045 | `aios/interface/http.py::Handler._stream` | `tests/test_stream.py::test_stream_frames_match_the_polled_stream` |
| SFR-032 | ARC-024 | DDS-046 | `aios/mcp_server.py::main`（AIOS_TOKEN_FILE） | `tests/test_mcp_server.py::test_handshake_requires_a_credential` |
| SFR-033 | ARC-025 | DDS-048 | `aios/control/core.py::Core._watchdog_loop` | `tests/test_scheduler.py::test_scheduler_restarts_after_kill` |
| SFR-034 | ARC-026 | DDS-049 | `aios/control/router/vehicle.py::VehicleRouter.admit` | `tests/test_core.py::test_thermal_threshold_is_admin_configuration` |
| SFR-035 | ARC-026 | DDS-051 | `aios/infra/vehicle.py::VSS_REGISTRY` | `tests/test_core.py::test_vehicle_vss_map` |
| SFR-036 | ARC-027 | DDS-052 | `aios/infra/idl.py::schema_for_param` | `tests/test_core.py::test_system_idl_covers_catalog` |
| SFR-037 | ARC-027 | DDS-053 | `aios/agent/runs/executors/evaluation.py::_judge` | `tests/test_judge_assertion.py::test_a_failed_judge_child_records_a_case_error` |
| SFR-038 | ARC-027 | DDS-054 | `aios/selfhost.py::selfhost` | `tests/test_selfhost.py::test_reingest_is_idempotent_per_file` |
| NFR-023 | ARC-023 | DDS-041 | `aios/infra/package/bundle.py::read_package`（路径封闭复用） | `tests/test_model_packages.py::test_tampered_blob_is_refused` |
| NFR-024 | ARC-023 | DDS-042 | `aios/models/manager.py`（每次转移 emit） | `tests/test_model_packages.py::test_residency_budget_evicts_lower_level_first` |
| NFR-025 | ARC-023 | DDS-043 | `aios/models/local_backend.py`、`aios/models/backends.py::create_backend` | `tests/test_model_packages.py::test_local_kind_routes_to_the_protocol_slot` |
| NFR-026 | ARC-025 | DDS-047 | `aios/services/isolate/process_host.py::_apply_budgets` | `tests/test_process_budget.py::test_readiness_line_reports_per_field_sources` |
| NFR-027 | ARC-024 | DDS-045 | `aios/interface/stream.py::stream_response`（task.get 所有权） | `tests/test_stream.py::test_stream_of_another_users_task_is_refused` |
| NFR-028 | ARC-024 | DDS-046 | `aios/mcp_server.py::TOOLS` | `tests/test_mcp_server.py::test_no_admin_method_is_reachable_as_a_tool` |
| NFR-029 | ARC-025 | DDS-048 | `aios/control/core.py::_watchdog_loop`（is_alive 门） | `tests/test_scheduler.py::test_scheduler_restarts_after_kill` |
| NFR-030 | ARC-026 | DDS-049 | `aios/simulator/vehicle.py::SimulatedVehicle`（默认 40°C） | `tests/test_core.py::test_thermal_admission_gate` |

## 四链焊接批次(2026-10-24,DDS-055..060)

设计文档:`docs/design/weld-the-four-chains.md`。

| SYS | ARC | DDS | 代码 | 测试 |
|---|---|---|---|---|
| SYS-028 | ARC-024 | DDS-055 | `aios/interface/stream.py::stream_response`（终态前补扫） | `tests/test_stream.py::test_late_stream_of_a_settled_task_replays_deltas_then_done` |
| SYS-037 | ARC-023 | DDS-056 | `aios/models/tasks.py::AIRuntime.select_backend`（MODEL_NOT_RESIDENT）、`aios/models/manager.py::ModelManager.resident`/`unload`、`aios/control/admin.py::_model_instance_load`（注册 profile） | `tests/test_model_packages.py::test_submit_refuses_an_unresident_bound_profile` |
| SYS-037 | ARC-023 | DDS-056 | `aios/models/manager.py::ModelManager.unload`（in_flight 保护） | `tests/test_model_packages.py::test_unload_of_a_serving_model_requires_force` |
| SYS-038 | ARC-023 | DDS-057 | `aios/models/manager.py::ModelManager._acquire_lease`/`_release_lease`、`aios/control/core.py`（broker 注入） | `tests/test_model_packages.py::test_load_acquires_a_npu_session_lease` |
| SYS-038 | ARC-023 | DDS-057 | `aios/models/manager.py::load`（容量满拒绝） | `tests/test_model_packages.py::test_exhausted_npu_sessions_refuse_load` |
| SYS-039 | ARC-023 | DDS-058 | `aios/control/core.py::Core.tick`（sweep 元组增 evict_to_budget） | `tests/test_model_packages.py::test_runtime_budget_shrink_drives_tick_eviction` |
| SYS-040 | ARC-023 | DDS-059 | `aios/infra/package/bundle.py::MAX_MODEL_PACKAGE`、`aios/models/packages.py` | `tests/test_model_packages.py::test_model_package_limit_is_not_the_app_limit` |
| SYS-041 | ARC-023 | DDS-060 | `aios/models/profiles.py::ModelProfiles.register`（真引擎闭环验证） | `docs/verification.md`（本地引擎 SLA 数字） |
| SFR-039 | ARC-023 | DDS-056 | `aios/models/manager.py::ModelManager.load`（instance_of 印章） | `tests/test_model_packages.py::test_submit_refuses_an_unresident_bound_profile` |
| NFR-031 | ARC-024 | DDS-055 | `aios/interface/stream.py::stream_response` | `tests/test_stream.py::test_stream_frames_match_the_polled_stream` |
| NFR-032 | ARC-023 | DDS-060 | `aios/models/backends.py::OpenAICompatibleBackend.stream_generate`、`aios/models/local_backend.py::InlineLocalBackend.stream_generate`、`aios/models/tasks.py::_execute` | `tests/test_stream.py::test_sse_stream_ordered_frames_and_done` |

---

## Agent 运行时能力补足批次（2026-10-25，DDS-061..066）

设计文档：`docs/design/agent-runtime-capabilities.md`；架构元素：ARC-028。
范围：P0 + P1（运行内压缩、Plan-and-Execute、自动记忆、代码沙箱、run SSE、只读并行）。
P2 明确未实施。

| 需求 | 架构元素 | 详细设计 | 代码位置 | 测试 |
|---|---|---|---|---|
| SYS-042 | ARC-028 | DDS-061 | `aios/agent/context.py::compact`、`agent_common.ensure_setup`、`agent_plan._tail_compact` | `tests/test_agent_context.py::test_large_history_is_compacted_and_tool_pairs_stay_valid` |
| SFR-040 | ARC-028 | DDS-061 | `aios/agent/context.py`、`aios/agent/runs/executors/agent.py` | `tests/test_agent_context.py::test_large_history_is_compacted_and_tool_pairs_stay_valid` |
| NFR-033 | ARC-028 | DDS-061 | `aios/agent/context.py::_units`/`compact` | `tests/test_agent_context.py::test_cited_turns_outlive_plain_turns_but_not_the_newest_ones` |
| SYS-043 | ARC-028 | DDS-062 | `aios/agent/runs/executors/agent_plan.py`、`agent_common.py`、`aios/agent/definitions.py` | `tests/test_agent_plan_execute.py::test_a_plan_runs_each_step_then_synthesises_and_reflects` |
| SFR-041 | ARC-028 | DDS-062 | `aios/agent/runs/executors/agent_plan.py::step_plan_execute` | `tests/test_agent_plan_execute.py::test_a_plan_runs_each_step_then_synthesises_and_reflects` |
| SFR-041 | ARC-028 | DDS-062 | `agent_plan._plan_phase`/`_replan`/`_fail_step` | `tests/test_agent_plan_execute.py::test_a_failed_step_is_replanned_without_losing_completed_work` |
| SFR-041 | ARC-028 | DDS-062 | `agent_plan._reflect_phase` | `tests/test_agent_plan_execute.py::test_a_revise_verdict_replans_and_then_synthesises_again` |
| SYS-044 | ARC-028 | DDS-063 | `aios/services/memory/memory.py::capture_run/commit_candidates`、`Runs.finish` | `tests/test_memory_consolidation.py::test_episode_mode_writes_one_record_without_run_provenance` |
| SFR-042 | ARC-028 | DDS-063 | `aios/services/memory/memory.py::capture_run`、`aios/infra/manifest.py` | `tests/test_memory_consolidation.py::test_episode_mode_writes_one_record_without_run_provenance` |
| SFR-042 | ARC-028 | DDS-063 | `aios/agent/runs/engine.py::Runs.finish`、`aios/agent/runs/router.py`（memory_extract commit） | `tests/test_memory_consolidation.py::test_extract_mode_submits_an_independent_root_run` |
| NFR-037 | ARC-028 | DDS-063 | `aios/services/memory/memory.py::commit_candidates`（MAX_AUTO_MEMORIES） | `tests/test_memory_consolidation.py::test_the_automatic_memory_cap_refuses_new_keys` |
| SYS-045 | ARC-028 | DDS-064 | `aios/services/isolate/code.py`、`code_worker.py`、`agent/tools/registry.py` | `tests/test_code_sandbox.py::test_stdout_and_stdin_are_data` |
| SFR-043 | ARC-028 | DDS-064 | `aios/agent/runs/executors/tool.py`（code.execute 分支）、`aios/services/bus.py` | `tests/test_code_sandbox.py::test_an_agent_can_run_code_through_the_tool_gate` |
| NFR-034 | ARC-028 | DDS-064 | `aios/services/isolate/code_worker.py::_limits/_install_audit_hook` | `tests/test_code_sandbox.py::test_environment_is_scrubbed`、`::test_process_creation_is_refused`、`::test_sockets_are_refused` |
| SYS-046 | ARC-028 | DDS-065 | `aios/interface/stream.py::_run_stream`、`aios/agent/runs/engine.py::events` | `tests/test_stream_run.py::test_a_late_stream_replays_the_run_trace_then_done` |
| SFR-044 | ARC-028 | DDS-065 | `aios/sdk/facades.py::Run.stream`、`aios/interface/http.py`（4 流槽） | `tests/test_stream_run.py::test_the_sdk_stream_yields_the_same_events` |
| NFR-035 | ARC-028 | DDS-065 | `aios/interface/stream.py::_run_stream`（run.get 准入、lagged） | `tests/test_stream_run.py::test_a_trimmed_range_emits_one_lagged_frame`、`::test_a_foreign_run_is_not_found_before_frames_start` |
| SYS-047 | ARC-028 | DDS-066 | `aios/agent/runs/router.py::_children`、`agent_common._batch_size/advance_calls` | `tests/test_agent_parallel_tools.py::test_two_read_calls_are_dispatched_as_one_batch` |
| SFR-045 | ARC-028 | DDS-066 | `agent_common.advance_calls` | `tests/test_agent_parallel_tools.py::test_two_read_calls_are_dispatched_as_one_batch` |
| NFR-036 | ARC-028 | DDS-066 | `agent_common._batch_size`（read/none 预检） | `tests/test_agent_parallel_tools.py::test_two_write_calls_stay_serial` |

---

## 结构收敛（2026-10-26，ARC-029）

无新增外部需求；以下为内部结构约束，由测试固定。

| 约束 | 架构元素 | 代码位置 | 测试 |
|---|---|---|---|
| 一种感知模态只有一个应答者；真实适配器优先，模拟设备如实标记 | ARC-029 | `aios/infra/perception.py::Perception`、`aios/control/router/sensing.py` | `tests/test_perception.py::test_a_registered_vision_adapter_overrides_the_simulator` |
| 知识检索与私有对象索引共用同一套向量校验/范数/余弦 | ARC-029 | `aios/infra/vector.py`、`services/knowledge/documents.py`、`services/objects/index.py` | `tests/test_vector.py::test_incomparable_vectors_score_none` |
| Plan 执行器不得引用 ReAct 执行器；回退由 `step_agent` 在下一 tick 分发 | ARC-029 | `agent/runs/executors/agent.py::step_agent`、`agent_plan._fallback` | `tests/test_layering.py::test_the_plan_executor_does_not_import_the_react_executor` |
| 服务只经 `bus.py` 与 `extensions.py` 两个命名缝引用 agent | ARC-029 | `services/bus.py`、`services/extensions/extensions.py` | `tests/test_layering.py::test_services_reaches_the_agent_only_at_named_seams` |

---

## 车辆硬件适配层批次（2026-10-26，DDS-067..077）

设计文档：`docs/design/vehicle-hardware-abstraction.md`；架构元素：ARC-030。
范围：P1 契约层、P2 Provider 核心、P3 控制面/能力投影与 P4 流式通道/外部 Provider
已实现；P5–P7 尚未实现。下表中“计划”的代码位置与测试文件不是现状，不得当作已验证事实。

### P1 已实现（契约与不变式）

| 需求 | ARC | DDS | 状态 | 代码位置 | 验证 |
|---|---|---|---|---|---|
| SYS-048 | ARC-030 | DDS-067/068 | P1 契约 + P2 Provider 核心已实现；路由计划 P3 | `aios/infra/hardware/contracts.py`、`aios/hal/manager.py` | `tests/test_hardware_contracts.py::test_every_component_has_a_protocol_and_bounded_agent_operations`、`tests/test_hal.py::test_hardware_simulation_registers_every_component` |
| SFR-046 | ARC-030 | DDS-067 | 已实现 | `aios/infra/hardware/{contracts,types,capabilities,errors}.py`、`aios/infra/manifest.py`、`contracts/app-manifest.schema.json` | `tests/test_hardware_contracts.py::test_the_whole_table_validates`、`::test_a_reading_round_trips_with_optional_fields` |
| SFR-055 | ARC-030 | DDS-076 | 流式排除不变式 P1；有界工具/Workflow 投影 P3 | `aios/infra/hardware/capabilities.py::validate_operations`、`aios/agent/tools/registry.py` | `tests/test_hardware_contracts.py::test_streaming_is_app_only`、`tests/test_hardware_routes.py::test_new_builtins_are_visible_and_streaming_tools_are_not` |
| NFR-043 | ARC-030 | DDS-067/076/077 | 契约不变式 P1；有界操作跨 RPC/Agent/Workflow/SDK 声明 P3；Python 门面与编译 P5 | `aios/infra/hardware/capabilities.py::validate_operations`、`aios/infra/catalog.py`、`sdk/{c,rust,java}` | `tests/test_hardware_contracts.py::test_every_nonempty_permission_is_grantable`、`tests/test_hardware_routes.py::test_new_builtins_are_visible_and_streaming_tools_are_not`、`tests/test_sdk_surface.py` |
| NFR-044 | ARC-030 | DDS-067/068/077 | 信封/上限 P1；不静默模拟 P2 | `aios/infra/hardware/types.py`、`aios/hal/config.py`、`aios/hal/registry.py` | `tests/test_hardware_contracts.py::test_large_inline_data_is_refused`、`tests/test_hal.py::test_a_simulator_is_never_selected_without_permission` |

### P2 已实现（Provider 核心）

| 需求 | ARC | DDS | 状态 | 代码位置 | 验证 |
|---|---|---|---|---|---|
| SFR-047 | ARC-030 | DDS-068 | 配置/注册/选择/健康已实现；外部进程协议 P4 | `aios/hal/{config,registry,health,manager,protocol}.py` | `tests/test_hal.py::test_an_exact_platform_match_wins_over_a_portable_provider`、`::test_a_slow_provider_hits_the_deadline_then_opens_the_breaker`、`tests/test_external_provider.py::test_handshake_and_capabilities` |
| NFR-041 | ARC-030 | DDS-068 | deadline/熔断/错误清洗 P2；外部进程取消与重启预算 P4 | `aios/hal/manager.py`、`aios/hal/health.py`、`aios/hal/protocol.py` | `tests/test_hal.py::test_a_provider_failure_is_sanitized_and_opens_the_breaker`、`::test_a_caller_error_does_not_open_the_breaker`、`tests/test_external_provider.py::test_a_timeout_kills_the_process_and_the_next_call_restarts`、`::test_the_restart_budget_is_finite` |
| NFR-044 | ARC-030 | DDS-068 | 生产不静默模拟 P2；真实 Provider 验收 P6 | `aios/hal/config.py`（allow_simulator）、`aios/hal/registry.py`（真实优先） | `tests/test_hal.py::test_a_simulator_needs_the_fallback_switch`、`::test_without_a_flag_the_vehicle_is_unavailable_and_no_provider_exists` |

**实现状态**：P1–P4 已实现；P5–P7 仍为计划（见文末）。

### P3 已实现（有界控制面与能力投影）

| 需求 | ARC | DDS | 状态 | 代码位置 | 验证 |
|---|---|---|---|---|---|
| SYS-049 | ARC-030 | DDS-069 | 已实现 | `aios/infra/vehicle.py::WRITABLE_SIGNALS`、`aios/control/router/vehicle.py::_write` | `tests/test_hardware_routes.py::test_a_write_is_whitelisted_foreground_rate_limited_and_confirmed` |
| SFR-048 | ARC-030 | DDS-069 | 已实现 | 同上 | `tests/test_hardware_routes.py::test_a_write_is_whitelisted_foreground_rate_limited_and_confirmed`、`::test_a_provider_answer_must_confirm_the_written_value` |
| SYS-050 | ARC-030 | DDS-070/071 | 有界采集/播放 P3；实时流与 player/recorder P4 | `aios/control/router/sensing.py`、`aios/control/streams.py`、`aios/interface/stream.py` | `tests/test_hardware_routes.py::test_recording_and_playback_share_the_audio_tenancies`、`tests/test_hardware_stream.py` |
| SFR-049 | ARC-030 | DDS-070 | 已实现（capture P3、stream P4） | `aios/control/router/sensing.py::_bounded`、`aios/control/streams.py::start_camera` | `tests/test_hardware_routes.py::test_camera_capture_needs_the_frame_lease_and_a_foreground_app`、`tests/test_hardware_stream.py::test_frames_are_ordered_and_terminate_with_end`、`::test_lease_expiry_terminates_an_open_stream` |
| SFR-050 | ARC-030 | DDS-071 | 已实现（有界操作 P3、player/recorder P4） | `aios/control/router/sensing.py::_bounded`、`aios/control/streams.py::{start_recorder,open_player}`、`aios/interface/stream.py` | `tests/test_hardware_routes.py::test_recording_and_playback_share_the_audio_tenancies`、`tests/test_hardware_stream.py::test_opus_recording_can_be_retained_as_a_blob`、`::test_http_uplink_accepts_framed_chunks` |
| SYS-051 | ARC-030 | DDS-072..075 | 已实现 | `aios/control/router/hardware.py`、`aios/simulator/providers.py` | `tests/test_hardware_routes.py::test_gnss_map_motion_and_network_link_return_readings` |
| SFR-051 | ARC-030 | DDS-072 | 已实现 | `aios/control/router/hardware.py::handle`（`gnss.get`） | `tests/test_hardware_routes.py::test_gnss_map_motion_and_network_link_return_readings` |
| SFR-052 | ARC-030 | DDS-073 | 已实现 | `aios/control/router/hardware.py::_route_options` | `tests/test_hardware_routes.py::test_gnss_map_motion_and_network_link_return_readings` |
| SFR-053 | ARC-030 | DDS-074 | 已实现 | `aios/control/router/hardware.py`（`motion.snapshot` 边界） | `tests/test_hardware_routes.py::test_map_and_motion_inputs_are_bounded` |
| SFR-054 | ARC-030 | DDS-075 | 已实现 | `aios/control/router/network.py`（`network.link`） | `tests/test_hardware_routes.py::test_gnss_map_motion_and_network_link_return_readings` |
| SYS-052 | ARC-030 | DDS-067..077 | 有界操作 P3；流生命周期/租约追踪/Provider 环境隔离 P4 | `aios/infra/manifest.py`、`aios/control/broker.py`、`aios/control/streams.py`、`aios/hal/protocol.py` | `tests/test_hardware_routes.py::test_camera_capture_needs_the_frame_lease_and_a_foreground_app`、`tests/test_hardware_stream.py::test_lease_expiry_terminates_an_open_stream`、`tests/test_external_provider.py::test_the_provider_environment_carries_no_credentials_or_proxies` |
| SYS-053 | ARC-030 | DDS-076 | 已实现 | `aios/agent/tools/registry.py`（`PLATFORM_TOOLS`/`BUILTIN_SCHEMAS`/`validate_workflow`） | `tests/test_hardware_routes.py::test_new_builtins_are_visible_and_streaming_tools_are_not` |
| SYS-054 | ARC-030 | DDS-077 | C/Rust/Java 声明 P3；Python 门面、流客户端与编译 P5 | `sdk/c/include/aios_services.h`、`sdk/rust/src/services.rs`、`sdk/android/.../PlatformServices.java` | `tests/test_sdk_surface.py` |
| SFR-056 | ARC-030 | DDS-077 | 有界方法四语言声明 P3；Python 门面/流客户端/编译 P5 | 同上 | `tests/test_sdk_surface.py::test_every_catalogued_method_is_surfaced` |
| NFR-042 | ARC-030 | DDS-067..077 | 权限/租约执行 P3；流所有权与 Provider 环境隔离 P4；实机加固 P6/P7 | `aios/infra/manifest.py`、`aios/control/streams.py`、`aios/hal/protocol.py` | `tests/test_hardware_stream.py::test_cross_installation_stream_ids_are_not_found`、`::test_the_http_endpoint_requires_a_credential`、`tests/test_external_provider.py::test_the_provider_environment_carries_no_credentials_or_proxies` |

### P4 已实现（流式通道与外部 Provider）

| 需求 | ARC | DDS | 状态 | 代码位置 | 验证 |
|---|---|---|---|---|---|
| NFR-039 | ARC-030 | DDS-070/071 | 帧序/首帧协商/每秒 stats 已实现；延迟预算待平台 Provider P7 实测 | `aios/control/streams.py`、`aios/interface/stream.py` | `tests/test_hardware_stream.py::test_frames_are_ordered_and_terminate_with_end` |
| NFR-040 | ARC-030 | DDS-070/071 | 已实现：有界队列、gap 聚合、单帧/时长上限 | `aios/control/streams.py`、`aios/interface/stream.py` | `tests/test_hardware_stream.py::test_a_slow_consumer_gets_a_gap_not_an_unbounded_queue`、`::test_an_oversize_frame_becomes_an_error_frame` |
| NFR-041 | ARC-030 | DDS-068 | 已实现：外部进程超时杀进程、崩溃检测、有界重启 | `aios/hal/protocol.py` | `tests/test_external_provider.py::test_a_timeout_kills_the_process_and_the_next_call_restarts`、`::test_a_crash_is_detected_and_counted` |
| SFR-047 | ARC-030 | DDS-068 | 已实现：stdio 长度前缀 JSON、版本协商、环境清洗 | `aios/hal/protocol.py` | `tests/test_external_provider.py::test_handshake_and_capabilities`、`::test_a_protocol_version_mismatch_is_refused` |
| SFR-049 | ARC-030 | DDS-070 | 已实现：camera downlink、租约/前台终止 | `aios/control/streams.py` | `tests/test_hardware_stream.py::test_frames_are_ordered_and_terminate_with_end`、`::test_lease_expiry_terminates_an_open_stream` |
| SFR-050 | ARC-030 | DDS-071 | 已实现：player 控制/上传、recorder retention | `aios/control/streams.py`、`aios/interface/stream.py` | `tests/test_hardware_stream.py::test_opus_recording_can_be_retained_as_a_blob`、`::test_http_uplink_accepts_framed_chunks` |
| SFR-051/053/054 | ARC-030 | DDS-072..075 | 订阅走同一流通道 | `aios/control/streams.py::subscribe` | `tests/test_hardware_stream.py::test_gnss_subscription_streams_simulated_readings` |

### P7 计划

**实现状态**：设计完成，代码未实现（P7）；以下测试名为待建，不得当作已验证事实。

| 需求 | ARC | DDS | 状态 | 计划代码位置 | 计划验证 |
|---|---|---|---|---|---|
| NFR-038 | ARC-030 | DDS-069 | 计划 P7 | `aios/hal` 延迟指标 | `tests/test_hardware_latency.py`（计划） |

---

## 自主编排批次（2026-10-28，DDS-078..081）

**实现状态**：已实现（执行器、审批、链续跑、四语言 SDK 投影与示例）。以下测试名均
已落地并通过。

设计文档：`docs/design/orchestrator.md`；架构元素：ARC-031..033；决策：ADR-011。
范围：`orchestrator` run kind、三处审批、链式续跑与四语言 SDK 投影。

| 需求 | 架构元素 | 详细设计 | 状态 | 代码位置 | 验证 |
|---|---|---|---|---|---|
| SYS-055 | ARC-031/032/033 | DDS-078..081 | 已实现 | `aios/agent/runs/executors/orchestrator.py` | `tests/test_orchestrator.py` |
| SFR-057 | ARC-031 | DDS-078 | 已实现 | `aios/agent/definitions.py`、`aios/services/bus.py` | `tests/test_orchestration_definitions.py::test_the_definition_is_closed` |
| SFR-058 | ARC-031 | DDS-081 | 已实现 | `aios/agent/runs/executors/orchestrator.py::_validate_plan` | `tests/test_orchestrator.py::test_a_worker_outside_the_allowlist_is_refused` |
| SFR-059 | ARC-032 | DDS-079 | 已实现 | `aios/policy/approvals.py`、`aios/agent/runs/engine.py` | `tests/test_governance.py::test_a_resume_cannot_release_an_unapproved_gate` |
| SFR-060 | ARC-033 | DDS-080 | 已实现 | `aios/agent/runs/executors/orchestrator.py::_build_handoff`、`::_handoff_phase` | `tests/test_orchestrator.py::test_a_chain_hands_off_a_successor_root` |
| NFR-045 | ARC-031 | DDS-078 | 已实现 | `aios/agent/runs/executors/orchestrator.py` | `tests/test_orchestrator.py::test_a_large_step_result_spills_to_an_artifact` |
| NFR-046 | ARC-033 | DDS-080 | 已实现 | `aios/agent/runs/executors/orchestrator.py::_handoff_due`、`::_build_handoff` | `tests/test_orchestrator.py::test_the_chain_stops_at_its_limits` |
| NFR-047 | ARC-032 | DDS-079 | 已实现 | `aios/policy/approvals.py`、`aios/control/admin.py` | `tests/test_governance.py::test_a_rejection_cancels_with_approval_rejected` |

## OpenAI 兼容模型调用（2026-10-28）

**实现状态**：已实现（2026-10-29）；以下测试已落地并通过。

| 需求 | 架构元素 | 详细设计 | 状态 | 代码位置 | 测试 |
| --- | --- | --- | --- | --- | --- |
| SYS-056 | ARC-034、ARC-035、ARC-036 | DDS-082..086 | 已实现 | `aios/interface/openai.py`、`aios/models/chat.py` | `tests/test_openai_compat.py`、`tests/test_openai_generate_rpc.py` |
| SFR-061 | ARC-034 | DDS-082 | 已实现 | `aios/interface/openai.py` | `tests/test_openai_compat.py` |
| SFR-062 | ARC-035 | DDS-083 | 已实现 | `aios/control/router/ai.py`、`aios/control/core.py` | `tests/test_openai_generate_rpc.py` |
| SFR-063 | ARC-036 | DDS-085 | 已实现 | `aios/models/backends.py` | `tests/test_openai_chat_model.py` |
| SFR-064 | ARC-036 | DDS-084、DDS-085 | 已实现 | `aios/models/chat.py` | `tests/test_openai_chat_model.py` |
| SFR-065 | ARC-036 | DDS-085 | 已实现 | `aios/models/backends.py` | `tests/test_openai_chat_model.py` |
| SFR-066 | ARC-036 | DDS-084 | 已实现 | `aios/models/chat.py` | `tests/test_openai_chat_model.py` |
| NFR-048 | ARC-034 | DDS-082 | 已实现 | `aios/interface/openai.py` | `tests/test_openai_compat.py` |
| NFR-049 | ARC-035 | DDS-083 | 已实现 | `aios/control/core.py` | `tests/test_openai_generate_rpc.py` |
| NFR-050 | ARC-034 | DDS-082、DDS-086 | 已实现 | `aios/interface/openai.py` | `tests/test_openai_sdk.py` |
| NFR-051 | ARC-036 | DDS-085 | 已实现 | `aios/models/chat.py` | `tests/test_openai_chat_model.py` |
