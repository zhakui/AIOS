# 溯源矩阵

每条需求一行；任何一格为空即视为该阶段门禁未通过。阶段 2/3/4/5 结束时更新。

## 名词体系重构（2026-10-09 起，五阶段）

决策记录：`docs/architecture/decisions/ADR-002-terminology-split.md`

| 需求 | 阶段 | 架构元素 | 详细设计 | 代码位置 | 测试 |
|---|---|---|---|---|---|
| SYS-101 平台名词无语歧义，Skill/Workflow/工具/Callable/平台工具/平台服务各有唯一定义 | Phase 0 | ARC-101 | DDS-101 | `contracts/00-glossary.md`；`contracts/02`、`05`、`06` 与 `README.md` 的术语指向 | `tests/test_catalog.py`（目录与路由一致） |
| SFR-101 Agent 直接引用 Workflow，DAG 不借道 Skill | Phase 1 | ARC-102 | DDS-102 | `aios/agent/definitions.py:13`（allowed 增 `workflows`）、`aios/agent/runs/executors/agent.py:82`（解析为 `workflow_<n>` 函数） | `tests/test_agent_workflow_refs.py::test_agent_definition_accepts_workflows`、`::test_unknown_workflow_fails_the_run` |
| NFR-101 Agent 引用 Workflow 不得放宽权限 | Phase 1 | ARC-102 | DDS-102 | `aios/agent/runs/executors/agent.py:83`（`permit(role,"workflow.execute")`） | `tests/test_agent_workflow_refs.py::test_undeclared_workflow_execute_permission_blocks_the_run` |
| NFR-102 Workflow 引用纳入 run 的 provenance | Phase 1 | ARC-102 | DDS-102 | `aios/agent/runs/executors/agent.py:91`（refs 追加 workflow 引用） | `tests/test_agent_workflow_refs.py::test_agent_definition_accepts_workflows` |
| SYS-102 Skill 收敛为方法层，不承载 DAG | Phase 2 | ARC-101 | DDS-101 | `aios/agent/definitions.py`（拒绝 `workflow` 键），`aios/agent/skills/registry.py`（`AIOS_SKILLS=[]`） | `tests/test_air_quality_workflow.py::test_a_skill_may_no_longer_carry_a_dag` |
| SFR-102 DAG 以外部队列方式动态提供，不写死进产品代码 | Phase 2 | ARC-103 | DDS-103 | `aios/agent/workflow/root.py`、`aios/control/core.py:104`（`workflow_root`）、`workflows/*.json` | `tests/test_extensions.py::test_workflow_root_documents_are_listed_and_executable` |
| NFR-103 工作流文档变更使引用它的 run 失效 | Phase 2 | ARC-103 | DDS-103 | `aios/services/bus.py`（`resolve_workflow` + `refs_valid` 的 `workflow` 分支） | `tests/test_air_quality_workflow.py::test_city_resolves_and_returns_measurements` |
| NFR-104 单个畸形工作流文档不得影响启动 | Phase 2 | ARC-103 | DDS-103 | `aios/agent/workflow/root.py::load_all`（逐文件记录失败） | `tests/test_extensions.py`（WorkflowRoot 加载） |
| SYS-103 空气质量能力以 DAG 形式提供 | Phase 2 | ARC-001 | DDS-001 | `examples/chat_demo/workflow-air-quality.json`、`examples/chat_demo/main.py::ensure_workflow` | `tests/test_air_quality_workflow.py::test_city_resolves_and_returns_measurements` |
| SFR-103 Skill 可用 Markdown 编写，机器字段走正文围栏 | Phase 2b | ARC-104 | DDS-104 | `aios/agent/skills/markdown.py`、`aios/agent/prompts/documents.py`（`bounded`/`sections`/`render` 复用） | `tests/test_skill_markdown.py::test_prose_sections_render_into_instructions`、`::test_machine_sections_land_on_the_matching_field` |
| NFR-105 `content` 与 `definition` 互斥，且仅 Skill 开放 | Phase 2b | ARC-104 | DDS-104 | `aios/services/bus.py::_compile_definition` | `tests/test_skill_markdown.py::test_content_and_definition_are_mutually_exclusive`、`::test_markdown_content_is_refused_for_a_workflow` |
| NFR-106 提示文档与 Skill 的 front matter 规则不得互相削弱 | Phase 2b | ARC-104 | DDS-104 | `aios/agent/prompts/documents.py::split`、`aios/agent/skills/markdown.py::_front_matter` | `tests/test_prompt_documents.py`（既有）+ `tests/test_skill_markdown.py`（`N.N.N` 版本） |
| SYS-104 Tool 与 Callable 分离：Tool 是实现，Callable 是门控契约 | Phase 3 | ARC-105 | DDS-105 | `aios/agent/tools/registry.py`（`PLATFORM_TOOLS` / `PLATFORM_SERVICE_METHODS` / `implementation_of`） | `tests/test_callable_alias.py::test_platform_methods_are_partitioned`、`::test_the_named_examples_fall_on_the_right_side` |
| SFR-104 平台方法按「有无自有状态子系统」分类 | Phase 3 | ARC-105 | DDS-105 | `aios/agent/tools/registry.py::KIND_OF_METHOD` | `::test_subscription_is_a_service_not_a_tool`、`::test_builtins_carry_an_implementation` |
| NFR-107 `tool.*` 与 `callable.*` 行为完全等价 | Phase 3 | ARC-105 | DDS-105 | `aios/services/bus.py::handles` / `_tool` / `_asset_method` | `::test_register_is_the_same_row_either_name`、`::test_invoke_needs_the_same_permission_either_name` |
| NFR-108 不得同时给出 implementation 与 binding；未知 kind 报 NOT_SUPPORTED | Phase 3 | ARC-105 | DDS-105 | `aios/agent/tools/registry.py::validate` | `::test_implementation_and_binding_are_mutually_exclusive`、`::test_unknown_kind_is_not_supported` |
| NFR-109 未声明 permissions 时继承所达方法的最小权限 | Phase 3 | ARC-105 | DDS-105 | `aios/agent/tools/registry.py::validate` | `::test_a_declaration_inherits_its_targets_minimum_permissions` |
| NFR-110 方法目录不得漏登新路由 | Phase 3 | ARC-101 | DDS-101 | `aios/infra/catalog.py`（`callable.*`） | `tests/test_catalog.py::test_every_dispatched_literal_is_catalogued` |
| SYS-105 接入层两种机制（MCP / 网络服务）职责与托管强度有明确文档 | Phase 4 | ARC-106 | DDS-106 | `contracts/05-runtime-and-deployment.md`「接入层」、`contracts/06 §10`、`README.md` 四层分工表 | 文档一致性（术语表 ↔ 契约 ↔ README） |
| NFR-111 `policy` 层不得依赖任何领域包 | Phase 5 | ARC-107 | DDS-107 | `aios/learning/`（learning 迁至 L2）、`aios/policy/` 仅剩 rules + governance | `tests/test_layering.py::test_no_upward_imports`、`::test_lowest_layers_import_nothing_but_downward` |
| NFR-112 分层规则由测试守护，新增包必须显式归类 | Phase 5 | ARC-107 | DDS-107 | `tests/test_layering.py`、`contracts/00-glossary.md` §4 | `tests/test_layering.py::test_every_layer_package_is_mapped` |
| NFR-113 `aios/platform` → `aios/policy`、`aios/kernel` → `aios/control` 后引用全部更新 | Phase 5 | ARC-107 | DDS-107 | 51 个 .py import 行 + 10 份 Markdown | `tests/test_layering.py` + 全量 352 tests |
| SYS-106 单个工具结果不得耗尽 Agent 模型上下文 | Phase 6 | ARC-110 | DDS-108 | `aios/agent/runs/executors/agent.py::_inline_tool_result`（64 KiB 内联 + 溢出） | `tests/test_tool_result_spill.py::test_a_large_tool_result_is_spilled_not_inlined` |
| SFR-104 溢出的工具结果可分页读回 | Phase 6 | ARC-110 | DDS-108 | `aios/control/core.py::_artifact_get`、`aios/agent/tools/registry.py`（`artifact.get`） | `tests/test_tool_result_spill.py::test_the_spilled_body_pages_back_through_the_tool_gate` |
| NFR-114 Agent 模型上下文上限提至 1 MiB，会话一致 | Phase 6 | ARC-110 | DDS-108 | `aios/agent/runs/executors/agent.py:CONTEXT_BUDGET`、`aios/agent/sessions/sessions.py:SESSION_BUDGET` | `tests/test_tool_result_spill.py::test_context_ceiling_is_one_mebibyte` |
| NFR-115 上下文临近上限时降级而非拒绝 | Phase 6 | ARC-110 | DDS-108 | `aios/agent/runs/loop.py::should_degrade(context=...)` | `tests/test_tool_result_spill.py::test_a_run_close_to_the_context_ceiling_degrades_instead_of_failing` |

## 空气质量能力（声明式 Skill 组合，无平台代码改动）

决策记录：`docs/architecture/decisions/ADR-004-domain-capabilities-via-declarative-skills.md`

| 需求 | 架构元素 | 详细设计 | 代码位置 | 测试 |
|---|---|---|---|---|
| SYS-001 | ARC-001 | DDS-001 | `examples/chat_demo/workflow-air-quality.json` | `tests/test_air_quality_workflow.py::test_city_resolves_and_returns_measurements` |
| SFR-001 | ARC-001 | DDS-002 | `examples/chat_demo/main.py::ensure_workflow` | 同上 |
| SFR-002 | ARC-001 | DDS-001 | `examples/chat_demo/workflow-air-quality.json` | 同上 |
| NFR-002 | ARC-002 | DDS-001 | `examples/chat_demo/manifest.json` | `tests/test_air_quality_workflow.py::test_undeclared_service_blocks_the_run` |
| NFR-003 | ARC-002 | DDS-001 | `examples/chat_demo/workflow-air-quality.json` | `tests/test_air_quality_workflow.py::test_both_requests_are_metered` |
| NFR-004 | ARC-001 | DDS-001 | `aios/agent/runs/executors/agent.py` | `tests/test_agent_network_hints.py::test_hints_reach_the_model_when_a_network_tool_is_declared` |
| NFR-005 | ARC-002 | DDS-001 | `examples/chat_demo/network-service-*.json` | `tests/test_air_quality_workflow.py`（本地桩端点） |

## 附带修正

`aios/infra/catalog.py` 补登 `network.status`（早已路由但不在方法目录）。由
`tests/test_catalog.py::test_every_dispatched_literal_is_catalogued` 与
`test_no_catalogued_method_is_fabricated` 双向守护。

## 验证记录

- 单元测试：352 passed, 1 skipped（`python -m unittest discover -s tests`）
- 冒烟：`python -m tools.smoke`、`python -m tools.managed_smoke` 均通过
- 端到端：空气质量 DAG 在本地桩服务取回 PM2.5/AQI，第二次请求的坐标由第一次解析结果注入

> **注意**：Phase 1/2 需要重启 Core 才能生效——运行中的 Core 仍加载旧代码。
> 工作流根目录默认 `<home>/workflows`，用 `workflow_root=<path>` 覆盖；
> 仓库自带的两份文档在 `workflows/`，可复制到 `<home>/workflows`。

see ios/services/steps/agent.py:82 for the resolve step.
