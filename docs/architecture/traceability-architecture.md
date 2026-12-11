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

---

## 5. 自主编排：SYS-055 / SFR-057..060 / NFR-045..047

**实现状态**：已实现（执行器、审批、链续跑、四语言 SDK 投影与示例）。

架构元素见 ARC-031（执行器与线性计划）、ARC-032（静止点审批闸门）、ARC-033（链式
续跑）；详细设计见 `docs/design/orchestrator.md` 的 DDS-078..081。

### 需求 → 架构元素

| 需求 | 架构元素 | DDS | 代码位置 | 验证 |
| --- | --- | --- | --- | --- |
| SYS-055 自主循环执行与受控停止 | ARC-031、ARC-032、ARC-033 | DDS-078..081 | `aios/agent/runs/executors/orchestrator.py` | `tests/test_orchestrator.py` |
| SFR-057 orchestrator run kind 与定义 | ARC-031 | DDS-078 | `aios/agent/definitions.py`、`aios/services/bus.py` | `tests/test_orchestration_definitions.py::test_the_definition_is_closed` |
| SFR-058 allowlist 与无工具角色 | ARC-031 | DDS-081 | `aios/agent/runs/executors/orchestrator.py::_validate_plan` | `tests/test_orchestrator.py::test_a_worker_outside_the_allowlist_is_refused` |
| SFR-059 三处人工审批 | ARC-032 | DDS-079 | `aios/policy/approvals.py`、`aios/agent/runs/engine.py` | `tests/test_governance.py::test_a_resume_cannot_release_an_unapproved_gate` |
| SFR-060 链式续跑 | ARC-033 | DDS-080 | `aios/agent/runs/executors/orchestrator.py::_build_handoff`、`::_handoff_phase` | `tests/test_orchestrator.py::test_a_chain_hands_off_a_successor_root` |
| NFR-045 单动作与有界检查点 | ARC-031 | DDS-078 | `aios/agent/runs/executors/orchestrator.py` | `tests/test_orchestrator.py::test_a_large_step_result_spills_to_an_artifact` |
| NFR-046 链上限与预算单调性 | ARC-033 | DDS-080 | `aios/agent/runs/executors/orchestrator.py::_handoff_due`、`::_build_handoff` | `tests/test_orchestrator.py::test_the_chain_stops_at_its_limits` |
| NFR-047 审批不可绕过且可审计 | ARC-032 | DDS-079 | `aios/policy/approvals.py`、`aios/control/admin.py` | `tests/test_governance.py::test_a_rejection_cancels_with_approval_rejected` |

### 架构元素 → 需求（反向）

| 架构元素 | 覆盖需求 |
| --- | --- |
| ARC-031 编排器执行器与线性计划 | SYS-055、SFR-057、SFR-058、NFR-045 |
| ARC-032 静止点审批闸门 | SYS-055、SFR-059、NFR-047 |
| ARC-033 链式自主续跑 | SYS-055、SFR-060、NFR-046 |

### 详细设计五项

| DDS | 架构元素 | 输入 | 输出 | 处理步骤 | 异常与边界 | 测试用例 |
| --- | --- | --- | --- | --- | --- | --- |
| DDS-078 | ARC-031 | 定义 + 输入 + 有效预算 | 结果 + orchestration 状态 | 线性阶段机，每 tick 一个动作 | 定义/预算非法拒绝；计划非法降级或 `PLAN_FAILED` | `tests/test_orchestrator.py` |
| DDS-079 | ARC-032 | `approval_points` + subject | `waiting_approval` + 决策 | 哈希 ID、任意状态幂等、静止点开闸 | resume/pause 绕过修复；拒绝带码 | `tests/test_governance.py` |
| DDS-080 | ARC-033 | `chain` + 当前 usage | 后继 root + `continued` | 触发、落盘请求、固定幂等键提交 | 上限、预算单调、定义摘要一致 | `tests/test_orchestrator.py` |
| DDS-081 | ARC-031 | Planner/Reviewer 输出 | 校验后的计划/裁决 | 解析、一次 repair、重试/重规划 | allowlist、重复 id、裁决非法 | `tests/test_orchestration_definitions.py` |

## OpenAI 兼容模型调用（2026-10-28）

**实现状态**：已实现（2026-10-29）；以下测试已落地并通过。

### 需求 → 架构元素

| 需求 | 架构元素 | DDS | 代码位置 | 验证 |
| --- | --- | --- | --- | --- |
| SYS-056 OpenAI 兼容客户端可直连 | ARC-034、ARC-035、ARC-036 | DDS-082..086 | `aios/interface/openai.py`、`aios/models/chat.py` | `tests/test_openai_compat.py` |
| SFR-061 Chat Completions HTTP 端点 | ARC-034 | DDS-082、DDS-086 | `aios/interface/openai.py` | `tests/test_openai_compat.py` |
| SFR-062 `ai.generate` 同步化 | ARC-035 | DDS-083 | `aios/control/router/ai.py`、`aios/control/core.py` | `tests/test_openai_generate_rpc.py` |
| SFR-063 采样参数透传 | ARC-036 | DDS-085 | `aios/models/backends.py` | `tests/test_openai_chat_model.py` |
| SFR-064 结构化输出 | ARC-036 | DDS-084、DDS-085 | `aios/models/chat.py` | `tests/test_openai_chat_model.py` |
| SFR-065 工具调用返回客户端 | ARC-036 | DDS-085 | `aios/models/backends.py` | `tests/test_openai_chat_model.py` |
| SFR-066 图片 data URL | ARC-036 | DDS-084 | `aios/models/chat.py` | `tests/test_openai_chat_model.py` |
| NFR-048 参数封闭与错误形状 | ARC-034 | DDS-082 | `aios/interface/openai.py` | `tests/test_openai_compat.py` |
| NFR-049 同步等待不持锁 | ARC-035 | DDS-083 | `aios/control/core.py` | `tests/test_openai_generate_rpc.py` |
| NFR-050 OpenAI SDK 一致性 | ARC-034 | DDS-082、DDS-086 | `aios/interface/openai.py` | `tests/test_openai_sdk.py` |
| NFR-051 工具定义不授予权限 | ARC-036 | DDS-085 | `aios/models/chat.py` | `tests/test_openai_chat_model.py` |

### 架构元素 → 需求（反向）

| 架构元素 | 覆盖需求 |
| --- | --- |
| ARC-034 OpenAI Chat Completions 协议适配器 | SYS-056、SFR-061、NFR-048、NFR-050 |
| ARC-035 同步模型调用边界 | SYS-056、SFR-062、NFR-049 |
| ARC-036 聊天参数规范化与后端透传 | SYS-056、SFR-063、SFR-064、SFR-065、SFR-066、NFR-051 |

### 详细设计五项

| DDS | 架构元素 | 输入 | 输出 | 处理步骤 | 异常与边界 | 测试用例 |
| --- | --- | --- | --- | --- | --- | --- |
| DDS-082 | ARC-034 | Chat Completions 请求 | completion / SSE 帧 | 认证、解析、提交、响应整形 | 未知字段、鉴权、模型不存在、槽位耗尽 | `tests/test_openai_compat.py` |
| DDS-083 | ARC-035 | 规范化请求 | 同步 completion | 提交后 `Deferred`，锁释放后等待 | 超时、取消、幂等冲突、并发 | `tests/test_openai_generate_rpc.py` |
| DDS-084 | ARC-036 | OpenAI 字段 dict | 内部提交参数 | 封闭校验、消息/图片/工具、model 解析 | 越界、互斥、超量、远程 URL | `tests/test_openai_chat_model.py` |
| DDS-085 | ARC-036 | messages/采样/工具 | 后端结果与 tool_calls | 按需写入 payload、解析工具调用 | 上游拒绝、非法调用、无内容 | `tests/test_openai_chat_model.py` |
| DDS-086 | ARC-034 | task.delta + 终态 | SSE chunk 序列 | 角色帧、增量、finish、usage、DONE | 失败、截断、断开 | `tests/test_openai_compat.py` |
