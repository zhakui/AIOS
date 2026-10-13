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

## 验证记录

- 单元测试：411 passed, 1 skipped（`python -m unittest discover -s tests`）
- 冒烟：`python -m tools.smoke`、`python -m tools.managed_smoke` 均通过
- 端到端：空气质量 DAG 在本地桩服务取回 PM2.5/AQI，第二次请求的坐标由第一次解析结果注入

> 工作流根目录默认 `<home>/workflows`，用 `workflow_root=<path>` 覆盖。
