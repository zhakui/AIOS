# AIOS ↔ Agno / AgentOS 能力对比

对比日期：2026-10-01。对比对象：Agno（agent framework）+ AgentOS（runtime）公开文档
所述能力。AIOS 现状以当前工作区代码为准，逐项核对。

---

## 1. 两者的定位差异（先说清楚，否则对比会失真）

| | Agno 体系 | AIOS |
| --- | --- | --- |
| 出发点 | 通用 agent **开发框架 + 运行时**，让 agent 更快、更省 token | 车载 **控制平面**：身份、权限、审计、可恢复执行 |
| 优化目标 | 实例化 3.2μs / 5.2KiB 内存 / 1000 并发 | 可审计、权限最小化、故障可恢复 |
| 信任模型 | 应用自己负责 | **内建**：身份只来自凭据、取回内容是数据、每次调用重校验 |

**结论先行**：Agno 的短板恰好是 AIOS 的长板（谁批准了这次动作、六个 agent 共享知识库
如何不互相污染、策略如何强制人工签署）。AIOS 原先的短板曾是 Agno 的长板
（推理工具、学习、护栏、调度、评测趋势），已在 P0–P2 逐项补齐；
余下差距是**供应商广度与团队拓扑细粒度**，而非治理能力。二者不是替代关系。

---

## 2. 逐项核对（✅ 已有 / ⚠️ 部分 / ❌ 缺失）

### 2.1 推理（Agno 的首要卖点）

| 能力 | Agno | AIOS |
| --- | --- | --- |
| 原生推理模型 | ✅ reasoning_model 独立阶段 | ✅ `model_category` / `model_profile` |
| 显式推理工具（`think()` / `analyze()`） | ✅ 四套 ReasoningTools | ✅ `builtin.reason.think` / `builtin.reason.analyze`，受限为「只写轨迹、不能执行」 |
| 思维链可观测 | ✅ `show_full_reasoning` / `stream_events` | ✅ 推理笔记进运行轨迹，`run.events` / `run.trace` 可见 |

**结论**：该差距已补齐——`contracts/10` 的受限推理工具让不具备原生推理能力的模型
也能留下可审计的思考痕迹，且权限集为空（见 §3 第 4 项）。

### 2.2 多智能体拓扑

| 能力 | Agno | AIOS |
| --- | --- | --- |
| 四种团队模式（coordinate / route / broadcast / tasks） | ✅ 一等公民，可命名可审计 | ❌ 仅 supervisor + 消息传递 |
| 嵌套团队 | ✅ | ⚠️ `team` 可作为 DAG 节点，但无团队套团队 |
| 编排拓扑可声明 | ✅ | ✅ DAG `nodes` + `depends_on` |

### 2.3 生产治理（AgentOS 层，AIOS 最该关注的差距）

| 能力 | Agno / AgentOS | AIOS | 优先级 |
| --- | --- | --- | --- |
| **护栏（输入/输出校验）** | ✅ Guardrails | ✅ 封闭目录护栏层，命中即 `GUARDRAIL_BLOCKED`，**只能收紧不能放宽** | 已实现 |
| **钩子（pre-run / post-run）** | ✅ Hooks | ✅ 4 阶段钩子，`redact()` 剥离凭据，失败即 fail closed | 已实现 |
| **人工审批门（阻塞式）** | ✅ blocking gate + 工具确认 + 外部执行移交 | ✅ `waiting_approval` 真挂起 + `admin.approvals.decide` + 凭据指纹归属 | 已实现 |
| 推理工具 | ✅ ReasoningTools | ✅ `builtin.reason.*`，受限为「只写轨迹、不能执行」，权限集为空 | 已实现 |
| 上下文压缩 | ✅ 自动摘要 | ✅ provenance 优先 + 占位消息留存 refs，可关闭 | 已实现 |
| 周期任务 | ✅ Scheduler | ✅ `schedule.*`，触发时按当前凭据授权，未运行只 missed | 已实现 |
| 学习 | ✅ LearningMachine | ✅ 仅策略信号，三道防线阻绝其成为授权来源 | 已实现 |
| 评测趋势 | ✅ 数据集 + 回归对比 | ✅ `dataset.*` 版本化数据集 + `evaluation.trend` / `compare`，按 agent digest 与数据集版本归因 | 已实现 |
| 审计模式日志 | ✅ audit-mode | ✅ 事件流 + digest 引用 | ✅ |
| 多租户隔离检索 | ✅ `isolate_vector_search` | ✅ `owner`/`user_id` 查询边界 | ✅ |
| 运行时可解析配置 | ✅ callable 工厂 | ⚠️ 仅启动期 `model_config` | 低 |

### 2.4 学习与自适应

| 能力 | Agno | AIOS |
| --- | --- | --- |
| 从反馈/结果中学习 | ✅ LearningMachine（团队级） | ✅ 仅策略信号（`tool_choice`/`retrieval_source`），三道防线阻绝其成为授权来源 |
| 上下文压缩（长会话保窗口） | ✅ Compression | ✅ provenance 优先自动压缩 + 占位消息留存 refs，可关闭 |
| 记忆：用户事实/偏好 | ✅ Memory 驱动 | ✅ `memory.remember`（fact/preference/episode） | ✅ |

### 2.5 运行与运维

| 能力 | Agno / AgentOS | AIOS |
| --- | --- | --- |
| 后台执行 | ✅ Background execution | ✅ `run.submit` 立即返回 + `run.get`/`run.events` |
| **调度器（cron / 周期）** | ✅ Scheduler | ✅ `schedule.*` 周期任务，触发时按当前凭据授权，未运行只记 missed | ✅ |
| 评测 | ✅ Evals（准确率/性能/可靠性） | ✅ `evaluation.run` + 版本化数据集 + 趋势聚合 + 回归对比 | ✅ |
| 可观测 | ✅ OpenTelemetry | ✅ 事件流 + `run.trace` + `artifacts` | ✅ |
| 签名部署 / OTA | — | ✅ 签名包 + 版本回滚 | ✅ |

### 2.6 生态

| 能力 | Agno | AIOS |
| --- | --- | --- |
| 模型供应商 | ✅ 30+ | ⚠️ `create_backend` + 少量预设 |
| 工具集成 | ✅ 100+ | ✅ 内建 + MCP + 外部 SDK 扩展 |
| 多语言 SDK | ⚠️ Python 为主 | ✅ Python / Rust / C / Android 四端 |

---

## 3. 需要加强的功能（按建议优先级）

### P0 — 治理三件套（AgentOS 的核心）✅ 已实现

> 状态：2026-10 全部落地，契约见 `contracts/09-governance.md`，测试见 `tests/test_governance.py`（35 项）。

1. **护栏层（Guardrails）** ✅
   `Agent` 与 DAG 定义均接受 `guardrails`，`step_agent` 在输入与终答两端调用。
   采用**封闭目录**（`require_non_empty_input` / `bound_input_size` /
   `reject_credential_echo` / `bound_output_size`），未知 `id` 在注册期即
   `INVALID_ARGUMENT`；schema 只接受 `id`/`stage`，**不提供"放行"语义**，
   因此护栏永远只是收紧权限，不能成为放宽路径。命中即 `GUARDRAIL_BLOCKED`。
   车载硬规则（如"行驶中禁止导航操作"）可通过扩展目录后续补充。

2. **审批门（Approval Gate）** ✅
   `approval_required: true` 使运行进入新状态 `waiting_approval`，该状态**不在调度器
   扫描集合内**，因此是真挂起；闸门落 `approvals` 表，`(run_id, subject)` 幂等。
   RPC：`admin.approvals.list` / `get` / `decide`。
   放行以**运行所属 installation** 的身份 resume，`Runs.context()` 仍重校验
   `token_hash == authority.credential_hash`——凭据轮换后审批无法顶替（M8 保持）。
   `decided_by` 记录认证凭据指纹（`admin:<12hex>`）+ `decided_role`，决策可追溯。

3. **钩子（Hooks）** ✅
   `pre_run`/`post_run` 由 Agent 定义声明；`pre_tool`/`post_tool` 为**平台级**
   `tool_hooks`（管理员配置），覆盖工作流与 Skill 触发的调用。
   扩展解析必须带 `aios_hook = True` 标记，否则视为不存在（否则清单可调到扩展任意函数）。
   `redact()` 剥离 `token_hash`/`grants`/`manifest`/`authority`/`credential_hash`/
   `admin_hash`/`api_key`/`credential`，**钩子拿不到凭据**。
   缺失→`HOOK_UNAVAILABLE`，异常→`HOOK_FAILED`（只暴露异常类型名），**一律 fail closed**。

**P0 落地过程中守住的边界**：Guardrail 只能拒绝；Hook 不是身份来源；审批不绕过 M1–M11
（挂起发生在预算 Guard 之后、模型调用之前，放行不重置预算、不放宽工具范围）。

### P1 — 推理与调度 ✅ 已实现

> 状态：2026-10 落地。契约 `contracts/10-reasoning-and-context.md`、
> `contracts/11-scheduling-and-learning.md`；测试 `tests/test_reasoning_tools.py`(8)、
> `tests/test_context_compaction.py`(10)、`tests/test_scheduler.py`(16)。

4. **显式推理工具（`think` / `analyze`）** ✅
   `builtin.reason.think` / `builtin.reason.analyze`，绑定类型 `note`：
   **只能写自己这次运行的轨迹，不能执行任何动作**，权限集为空、`side_effect: read`。
   `Tools.validate()` 拒绝 `note` 绑定，因此应用与外部 SDK 工具都伪造不出
   「什么都不做却报告成功」的工具。单根运行 ≤ 8 条笔记，≤ 2048 字符。

5. **上下文压缩** ✅
   会话超 63 条 / 128 KiB 时自动压缩而非直接 `CONTEXT_LIMIT`：
   **provenance 优先、新近其次**，被淘汰轮次由携带其 refs 的占位消息代表。
   判据上有个必要细节：assistant 轮次普遍带 `permission` ref，若不排除，
   保留集合会被权限记录占满，真正的会话来源反被淘汰。
   `resources.ai.auto_compact=false` 可关闭，`compact_keep_last` 控制保留预算。

6. **调度器（cron / 周期任务）** ✅
   `schedule.create/list/get/update/delete` + `schedules` 表，由 `tick()` 释放。
   **调度器不持有授权**：触发时用当前凭据解析 installation，
   表里没有 `grants`/`token_hash` 列；应用未运行则 `missed` 而非执行。
   单 tick 补跑上界 3 次，避免停机后一次性打满预算。

### P2 — 评测与自适应 ✅ 已实现

> 状态：2026-10 落地。契约 `contracts/12-evaluation-trends.md`，
> 测试 `tests/test_evaluation_trends.py`(20)。

7. **评测数据集与指标趋势** ✅
   单次 `evaluation.run` 只回答"过了几个"，不足以支撑规模化提示词工程。
   现补齐三件事：**数据集版本**（`dataset.*` 平台资产，digest + 版本不可变，
   用例携带断言而非期望文本，故跨提示词/模型改动仍有效）、**多次运行指标聚合**
   （`evaluation.trend`，按 `agent_id` 升序返回点序列与 pass_rate 统计）、
   **回归对比**（`evaluation.compare`，显式列出 `fixed_cases` /
   `regressed_cases` / `unresolved_failures`）。
   关键取舍：每条指标同时归因 **agent digest** 与 **数据集三元组**，
   只记 agent id 会把"改了提示词"混进"换了模型"的对比里；
   对比拒绝跨数据集版本或跨未命名（位置）用例，避免报出一个看似合理的错数。
   实现见 `aios/services/evaluation/evaluation.py`。

8. **学习（LearningMachine 等价物）** ✅ 已实现（按前述边界）
   契约 `contracts/11-scheduling-and-learning.md` §3，测试 `tests/test_learning.py`(15)。
   **只学策略、不学权限**：仅 `tool_choice` 与 `retrieval_source` 两个信号。
   张力按三条结构性防线化解，而非靠约定：
   - `learning_signals` 表**没有**任何能存权限/凭据的列；
   - 值校验拒绝含 `grant`/`permission`/`token`/`credential`/`authority` 的字符串；
   - `learning.hint()` 对每个工具值**按调用方 grants 重新过滤**，
     即使直接写库伪造信号也交不到模型手上。
   另外没有 `learning.write`：信号只能由运行结果推导，
   否则「学习」就退化成应用给自己发授权的旁路。

---

## 4. 不建议照搬的

| Agno 能力 | 为什么不建议 |
| --- | --- |
| 100+ 工具集成 | AIOS 的外部扩展模型（签名根目录 + 声明式绑定）更严格，引入大量集成会削弱审计 |
| ~3μs 实例化、5.2KiB 内存 | 与控制平面目标无关；AIOS 的瓶颈在模型延迟，不在实例化 |
| 内建 FastAPI 服务 | AIOS 已有 `interface/http.py`，保持协议适配层唯一 |
| ReasoningTools 自动注入提示 | AIOS 的提示词必须走 `contracts/07` 的文档规范，不允许代码隐式注入 |

---

## 5. 一句话总结

Agno 证明了**框架层不该回答"谁批准了这次动作"**，AgentOS 补上了这一层。
AIOS 从第一天就把治理内建了（凭据授权、digest 引用、不可信内容标记、可恢复执行），
这是 Agno 需要额外一层才能获得的东西——**不要为了追平 Agno 的功能列表而稀释这些不变量**。

P0 治理三件套见 `contracts/09-governance.md`，P1 推理/压缩/调度见
`contracts/10-reasoning-and-context.md` 与 `contracts/11-scheduling-and-learning.md`，
P2 评测数据集与趋势见 `contracts/12-evaluation-trends.md`。

至此 P0+P1+P2 均已落地，§2 逐项核对表中的功能性差距（推理工具、上下文压缩、
调度器、学习、评测趋势）已全部补齐。剩余差距转为**非功能性/生态性**：
模型供应商广度（§2.6）、运行时可解析配置（§2.3 低优先级），
以及 §2.2 的团队拓扑细粒度（四种命名模式、嵌套团队）。

值得注意的是差距的性质：Agno 领先的是**功能广度**，AIOS 领先的是**可追责性**。
学习能力尤其说明了这一点——两方都有"从轨迹里积累经验"，
但只有 AIOS 的版本能被审计成"这些偏好从哪几次运行的哪些证据得出，
且在任何一步都无法扩大授权"。补评测趋势时应继续保持这个取舍，
而不是把 AgentOS 的管理界面照搬过来。