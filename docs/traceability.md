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
