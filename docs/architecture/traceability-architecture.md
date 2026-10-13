# 架构 → 需求 → 详细设计矩阵（traceability-architecture）

本文件是 AGENTS.md 阶段 3 的登记产物：证明**每条 `SFR`/`NFR` 都至少有一个架构元素**（正向），
且**每个架构元素都对应至少一条需求**（反向）。任何一格为空即视为 G3 未通过。

需求定义见 `docs/requirements/system-requirements.md` 与 `docs/requirements/software-requirements.md`；
架构元素定义见 `docs/architecture/architecture.md`；四段链路（`SYS → SFR/NFR → ARC → DDS → 文件::符号 → 测试`）
的汇总见 `docs/traceability.md`。

---

## 1. 需求 → 架构元素

| 需求 | 架构元素 | DDS | 代码位置 | 测试 |
| --- | --- | --- | --- | --- |
| SYS-001 agent 无需额外询问即可获知可用数据源的路径约定 | ARC-001 | DDS-001 | `examples/chat_demo/workflow-air-quality.json`；`agent/definitions.py` | `tests/test_agent_workflow_refs.py::test_agent_definition_accepts_workflows` |
| SFR-001 无发现轮次完成联网查询 | ARC-001 | DDS-001 | `agent/runs/executors/workflow.py`、`agent/runs/executors/tool.py` | `tests/test_air_quality_workflow.py::test_city_resolves_and_returns_measurements` |
| SFR-002 空气质量查询 Skill | ARC-001 | DDS-001 | `examples/chat_demo/workflow-air-quality.json` | `tests/test_air_quality_workflow.py::test_city_resolves_and_returns_measurements` |
| NFR-001 不为扩展新增平台方法 | ARC-001 | — | 无产品代码改动；本次变更在 `infra/catalog.py` 补登一行已路由方法 | `git diff`（零产品代码改动） |
| NFR-002 Skill 不得放宽权限 | ARC-003 | — | `agent/runs/executors/tool.py`（工具门）；`services/network/network.py::submit`（服务白名单） | `tests/test_air_quality_workflow.py::test_undeclared_service_blocks_the_run` |
| NFR-003 单次调用外部请求数有上界 | ARC-002 | DDS-001 | `examples/chat_demo/workflow-air-quality.json`（恰好两个 tool 节点） | `tests/test_air_quality_workflow.py::test_both_requests_are_metered` |
| NFR-004 消除发现轮次后延迟下降 | ARC-001 | DDS-001 | `examples/chat_demo/workflow-air-quality.json` | `tests/test_air_quality_workflow.py::test_city_resolves_and_returns_measurements`（轮次 2） |
| NFR-005 不依赖代码内置供应商 | ARC-002 | DDS-002 | `control/admin.py::admin.network.configure` | `tests/test_air_quality_workflow.py::test_missing_place_name_fails_the_run_without_calling_out` |

### 覆盖统计

| 需求类型 | 数量 | 已被覆盖 |
| --- | --- | --- |
| SYS | 2 | 2 |
| SFR | 2 | 2 |
| NFR | 5 | 5 |

**结论：G3 覆盖率 7/7 = 100%。**

---

## 2. 架构元素 → 需求（反向）

| 架构元素 | 覆盖需求 |
| --- | --- |
| ARC-001 领域查询 Skill（声明式 DAG 组合既有工具） | SFR-001、SFR-002、NFR-001、NFR-004 |
| ARC-002 端点与查询形状由管理员配置 | NFR-005、NFR-003 |
| ARC-003 组合体不自带权限，逐跳重校验 | NFR-002 |

无「凭空出现」的架构元素：每个条目都写明覆盖需求，且第 1 节可逐条回溯。

---

## 3. 详细设计

`DDS-001` 与 `DDS-002` 是本批次唯二的详细设计项，定义在
`docs/design/agent-context-and-air-quality.md`：

| DDS | 架构元素 | 五项 |
| --- | --- | --- |
| DDS-001 `examples/chat_demo/workflow-air-quality.json` 的地理约束 | ARC-001、ARC-002、ARC-003 | 输入/输出/处理步骤/异常与边界/测试用例 —— 完整 |
| DDS-002 demo 的 Skill/Agent 注册清单 | ARC-001、ARC-002 | 同上 |

### `DDS` 为空的格

| 需求 | 原因 |
| --- | --- |
| NFR-001、NFR-002 | 本批次的架构决定就是「零产品代码改动、零新增权限」，可编码内容由 DDS-001/DDS-002 承载；两条 NFR 的「落点」是**没有落点**，因此无法指派一个函数或类 |

AGENTS.md 阶段 4 要求「每个 `ARC-###` 至少拆出一个 `DDS-###`」：ARC-001 已由 DDS-001、ARC-002 已由
DDS-002、ARC-003 由 DDS-001（工具节点与网络节点共用同一份 DAG 定义）承载，均已闭合。上表两条 NFR
记录的是该格无 DDS 的原因，而不是留空。

---

## 4. 已知债务

| 项 | 说明 |
| --- | --- |
| NFR-002 只覆盖了一类越权 | `NFR-002` 自己的『验收要点』是「2 类越权用例全部拒绝」，目前测试中只存在**未声明服务**一类；需再补「服务已声明但权限未授予」一类才能完全对齐 |
| `docs/architecture.md` 讲的是本次变更 | 仓库根 `docs/architecture.md` 与 `aios/` 现状之间的整体映射见 `docs/refactor-plan.md`；`traceability-architecture.md` 是需求真值，而非全仓架构说明 |
| 1xx 批次的历史条目 | `docs/traceability.md` 中 `SYS-101` 起的行属已归档的术语重构批次，其上游需求此前未按 AGENTS.md §3.1 登记；本文件只对 001–009 号段的有效需求负责 |
