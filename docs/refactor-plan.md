# AIOS 代码结构梳理与重构规划

> 状态：**规划阶段，未修改任何代码**。本文只做盘点、分类与方案设计。
> 依据：`aios/infra/catalog.py`（135 个方法）、`tests/test_layering.py`（现行分层守卫）、
> `contracts/`（契约唯一事实源）、`AGENTS.md` §1 不变式。

---

## 0. 摘要（一页看完）

**问题定性**：接口混乱不是命名问题，是**四张互不关联的路由表**并存 —— `catalog.METHODS`、`Platform.handles()`、`Core._app_call` 前缀链、`Admin.ROUTES`。运行时从不校验 catalog（`METHOD_INDEX` 只被测试引用，生产代码零使用），且 32 个 `admin.*` 方法完全不在 catalog 里。目录重构只是表象，先修路由真相源才能验证其余搬移。

**三个必须修的缺陷**（不是风格问题）：
1. 明文 API key 落库 —— `api_key_file` 读出的密钥原样写入 SQLite meta 表
2. `TERMINAL` 定义 5 次，其中一处少 `interrupted` —— 同一 run 在不同模块被判为不同终态
3. 死代码 —— `platform.py:310-329` 是资产动作表的逐字复制，引用未定义变量

**目标结构**：`infra / policy / models / agent / services / control / interface+sdk / simulator`，服务层**一个服务一个目录**，A/B/C 分类用目录内 `EXPOSURE` 声明表达（而非目录嵌套——分类是易变属性，编进路径等于每次改分类都搬目录）。

**执行**：8 阶段，一阶段一提交，每阶段全量测试 + 冒烟绿。阶段 5（catalog 成为 dispatch 真相源）是枢纽，建议优先插入——它是后续所有路由搬移的验证手段。

---

## 1. 现状总览

| 指标 | 数值 |
|---|---|
| Python 文件 | 82 个 / 10,599 行 |
| 顶层包 | 23 个 |
| 对外 RPC 方法 | 135 个（不含 `admin.*` 32 个） |
| 单文件最大 | `control/core.py` 662 行、`services/bus.py` 648 行、`runtime/models.py` 483 行 |
| 测试 | 39 个文件，377 用例 |
| 语言 SDK | C / Rust / Android 三套，方法目录已对齐 |

### 1.1 当前目录与规模

```
aios/
  assets/         164    control/       1968    foundation/    747
  interface/      753    learning/      174    mcp/           283
  memory/         111    policy/        365    prompt/        237
  rag/            293    runs/          618    runtime/       963
  sdk/             97    services/     2129    session/       259
  skills/         226    storage/       248    tools/         324
  workflows/      358    harness/       126    packaging/      91
  model_gateway.py  59
```

### 1.2 现行分层（由 `test_layering.py` 强制）

```
L0  foundation, storage, packaging
L1  policy
L2  runtime, assets, skills, tools, rag, memory, session, mcp,
    prompt, workflows, services, harness, learning   ← hub
L3  control
L4  interface, sdk
```

依赖方向守住了「无向上依赖」，但存在大量**同层横向穿透**与**L4 反向伸手**（见 §4）。

---

## 2. 按六大分类的现状映射

### 2.1 模型管理

| 现有文件 | 行数 | 现状问题 |
|---|---|---|
| `runtime/models.py` | 483 | **两个模块挤在一起**：L1-322 是 HTTP 传输适配器，L325-483 是配置文件解析器。文件名误导——它不"管理模型"，它是后端适配器。 |
| `runtime/profiles.py` | 153 | 才是真正的模型管理。但与 `models.py` **双向循环导入**（L352⇄L64），只为了 3 个正则常量。 |
| `runtime/ai_runtime.py` | 313 | 任务状态机。与 models 同属 V1，但文件名 `ai_runtime` 读起来像 V2 执行引擎，是"V1/V2"最大误解源。 |
| `model_gateway.py` | 59 | V1/V2 接缝，**但 `agent/runs/engine.py:205` 绕过它直连 `core.runtime.cancel`**。且该文件对分层测试完全隐形（顶层模块不在扫描范围）。 |
| `prompt/documents.py` | 178 | 指令文档生命周期。但 `bounded()`/`render()` 是通用 Markdown 管线，`agent/skills/markdown.py` 反向依赖它。 |
| `models/context.py` | 49 | **放错包**。它是 RAG 上下文装配，与 prompt 文档零共享符号；因分层限制无法 import session，被迫手写 SQL 查 `session_summary_refs`（L32）。 |

### 2.2 Agent（含 workflow / tools）

| 现有文件 | 现状问题 |
|---|---|
| `agent/definitions.py` | 只有**校验器**，不是注册表。真正的注册表是 `policy/assets.py::Assets`（在权限层）。包名叫 assets 却只放校验函数。 |
| `agent/runs/engine.py` + `agent/runs/loop.py` | 执行引擎（预算、检查点、降级）。职责清晰，是全仓最干净的部分。 |
| `services/steps/*.py` (8个) | 纯内部执行器（无任何 RPC），**概念属 runs，工程上被 services 依赖阻挡**（搬到 runs 会让 runs 触达 6 个域包，测试立刻红）。 |
| `workflows/legacy_steps.py` | **与 `steps/workflow.py` 是两套并存的工作流引擎**：DAG vs 顺序 steps，独立表，两套表达式求值器。`workflow.register/run` 在 services，`workflow.run` 在 control。 |
| `agent/workflow/root.py` | 外部 DAG 文档发现。定位清楚。 |
| `aios/agent/tools/registry.py` (316) | Callable 注册表。类名 `Tools` 但术语已是 Callable。 |
| `agent/skills/registry.py` | Skill 目录。与上者同名不同物；且依赖 `tools.registry.RPC`，**skills 无法独立存在**。 |

### 2.3 服务（三类）

### 2.3 服务实现层

三类服务当前**混在同一个 `services/` 包里，且有两处放错了包**：A 类和 B 类的 `steps/`、`learning/`、`memory/`、`session/`、`rag/` 散落在各自顶层目录，C 类的 `network.py` 却在 `services/` 里但由 control 构造分发（与所有其它服务装配位置相反）。目标形态见 §3.1 —— **一个服务一个目录，A/B/C 由目录内 `EXPOSURE` 声明表达**。

#### A. 内置服务（不对应用开发提供接口）→ `EXPOSURE = "internal"`

| 现有 | 说明 |
|---|---|
| `services/steps/` 8 个模块 | 零 RPC，仅经 `run.submit` 通用门进入 → 归 `agent/runs/executors/` |
| `services/extensions/extensions.py` | 仅 `admin.extensions.*`，应用不可达 |
| `learning/learning.py` | 写入口全在 `Runs.finish`，应用只有只读 + forget |
| `services/recording/recorder.py` | 仅被 `steps/evaluation.py` 调用 → 拆出 `services/recording/` |

#### B. 对外应用提供独立接口的服务 → `EXPOSURE = "api"`

| 现有 | RPC 命名空间 | 目标目录 |
|---|---|---|
| `services/bus.py::dispatch` | 门面，覆盖 60+ 方法 | `services/bus.py` |
| `agent/runs/engine.py` | `run.*` (12) | 引擎留 `agent/runs/`，门面进 `services/run/` |
| `services/knowledge/documents.py` | `knowledge.*` + `rag.*` | `services/knowledge/`（**目录名与命名空间不符**） |
| `services/objects/index.py` | `knowledge.index/vector_search/search/derive` | `services/objects/`（**另一套 knowledge**） |
| `memory/memory.py` | `memory.*` (6) | `services/memory/` |
| `agent/sessions/sessions.py` | `session.*` (10) | `agent/sessions/`（Agent 域资产，非独立服务） |
| `services/schedule/scheduler.py` | `schedule.*` (5) | `services/schedule/` |
| `services/evaluation/evaluation.py` | `evaluation.*` (4) | `services/evaluation/` |
| `services/media/media.py` | `media.*` (4) | `services/media/`（**位置在 control，分层违规**） |
| `platform.run_api/schedule_api/team_api` | `run.*` `schedule.*` `team.send/messages` | `services/{run,schedule,team}/` |
| `skills/` `tools/` `assets/` | `skill.*` `tool.*`/`callable.*` `agent.*` `workflow.*` `team.*` `dataset.*` | `agent/`（资产，非服务） |

#### C. 外置服务接入 → `EXPOSURE = "external"`

| 现有 | 机制 |
|---|---|
| `services/network/network.py` | 受管 GET 代理。在 services 包内，但由 control 构造与分发，**与所有其它服务的装配位置相反**。 |
| `services/mcp/gateway.py` | MCP 协议网关（stdio 子进程 / Streamable HTTP）。 |
| `harness/` | 隔离进程执行（PDF 解析）。**第三种外置机制，未在术语表出现**。 |
| `simulator/vehicle.py` | 车况硬件边界。`SimulatedVehicle` 是**测试替身却做默认实现**。 |

### 2.4 基础设施层

`foundation/` + `storage/` + `packaging/`。整体健康，但：

- `catalog.py` 是 **~85% 数据 + 15% 逻辑**，逻辑部分是真实的授权可见性语义（`_permits`），放不进 JSON，设计正确。
- 但 **catalog 从不参与 dispatch**。运行时路由靠 `Core._app_call` 的前缀 if 链，`Platform.handles()` 是第二张前缀表，`Admin.ROUTES` 是第三张（且 32 个 `admin.*` 方法**完全不在 catalog 里**）。
- `policy/assets.py::state_budget()` 字符串拼接出跨 9 张表的 SQL——存储层知识泄漏进权限层。

### 2.5 权限管理层

`policy/assets.py` + `policy/guardrails.py`。概念分离是对的（护栏只能挡不能放），物理分离没做完：

- `rules.py` 里混了 `Assets`（platform_assets 的 CRUD 服务）和 `state_budget`（配额统计）——**权限层里塞了仓储和配额**。
- `governance.py` 里的 `Approvals` 是 approvals 表的仓储。
- `permit()` 共 73 处调用点，分布均匀，每次调用重校验——**这一块设计是正确的，不要动**。

### 2.6 接口控制层

`control/`（9 文件 1968 行）+ `interface/` + `sdk/`。问题最集中：

**`core.py` 一个类承担 9 项职责**：组合根 / 鉴权 / RPC 路由 / 应用生命周期状态机 / 车况安全策略 / 私有对象存储（自带事务） / 调度 tick / 部署入口 / 模拟器可变状态。

其中 `_storage()`（L576-638，63 行含 `BEGIN IMMEDIATE`/`COMMIT`/`ROLLBACK`）和 `_admit()`/`_enforce_vehicle_policy()` 是**领域逻辑塞进控制面**，直接违反 `AGENTS.md`「control/ 只做鉴权、组装与资源/硬件边界」。

`admin.py` 已经完成了一次正确的拆分（32 项 ROUTES 表 + 一方法一处理函数），**这是 `core._app_call` 应该效仿的样板**，但那次拆分没做完。

---

## 3. 目标目录结构

三层组织：**大分类 / 小分类 / 功能实现**。

```
aios/
├── infra/                                  # 基础设施层 (L0)
│   ├── errors.py              ← foundation/errors.py          错误类型 + 原语校验
│   ├── schema.py              ← foundation/schema.py          有界 JSON Schema 方言
│   ├── signing.py             ← foundation/signing.py         Ed25519 发布签名
│   ├── egress.py              ← foundation/transport.py       禁止重定向的出网器
│   ├── manifest.py            ← foundation/manifest.py        清单校验 + 权限/资源总表
│   ├── catalog.py             ← foundation/catalog.py         RPC 方法目录（数据 + 可见性逻辑）
│   ├── loader.py              ← foundation/extensions.py      动态扩展模块加载
│   ├── database/
│   │   └── store.py           ← storage/store.py              SQLite + 全部物理 schema
│   └── package/
│       └── bundle.py          ← packaging/package.py          .aiosapp 打包/校验
│
├── policy/                                  # 权限管理层 (L1)
│   ├── auth.py                ← rules.permit / readable       授权原语 + ACL 谓词
│   ├── schema_rules.py        ← rules.schema_check/validate   Schema 校验包装
│   ├── sharing.py             ← rules.sharing                 跨安装共享校验
│   ├── guardrails.py          ← governance 前半               护栏目录 + 脱敏
│   ├── hooks.py               ← governance.Hooks              治理钩子
│   ├── approvals.py           ← governance.Approvals          持久审批
│   ├── quotas.py              ← rules.state_budget            跨表字节配额  ← 从权限层移出
│   └── assets.py              ← rules.Assets                  平台资产仓储  ← 从权限层移出
│
├── models/                                  # 模型管理 (L2)
│   ├── naming.py              ← runtime/profiles.CATEGORY/PROFILE  纯常量，消除循环
│   ├── backends.py            ← runtime/models.py L1-322      传输适配器
│   ├── config.py              ← runtime/models.py L325-483    配置解析 + provider 预设
│   ├── profiles.py            ← runtime/profiles.py           运行时 profile 注册表
│   ├── tasks.py               ← runtime/ai_runtime.py         任务状态机
│   ├── gateway.py             ← model_gateway.py              V1/V2 接缝
│   └── context.py             ← models/context.py             模型输入上下文装配
│
├── agent/                                   # Agent 域 (L2)
│   ├── definitions.py         ← agent/definitions.py         资产校验器
│   ├── prompts.py             ← prompt/documents.py           指令文档（资产的一种）
│   ├── runs/
│   │   ├── engine.py          ← agent/runs/engine.py                 run 引擎（预算/检查点/调度）
│   │   ├── loop.py            ← agent/runs/loop.py                 循环契约（事件/降级/退避）
│   │   ├── router.py          ← platform.step 的 kind 分派 + _model/_child
│   │   └── executors/
│   │       ├── agent.py       ← steps/agent.py
│   │       ├── workflow.py    ← steps/workflow.py
│   │       ├── team.py        ← steps/team.py
│   │       ├── tool.py        ← steps/tool.py
│   │       ├── mcp.py         ← steps/mcp.py
│   │       ├── index.py       ← steps/index.py
│   │       └── evaluation.py  ← steps/evaluation.py
│   ├── workflow/
│   │   ├── expr.py            ← legacy_steps.resolve          $ref/$json/$concat 提取到中立位置
│   │   ├── dag.py             ← legacy_steps.dag()            DAG 定义校验
│   │   ├── root.py            ← agent/workflow/root.py             外部文档发现
│   │   └── legacy.py          ← workflows/legacy_steps.py     顺序 steps 引擎
│   ├── skills/
│   │   ├── definitions.py     ← skills/definitions.py
│   │   ├── markdown.py        ← agent/skills/markdown.py
│   │   └── catalog.py         ← agent/skills/registry.py            registry → catalog
│   ├── tools/
│   │   └── registry.py        ← aios/agent/tools/registry.py             Callable 注册表
│   └── sessions/
│       └── sessions.py        ← agent/sessions/sessions.py
│
├── services/                                # 服务实现层 (L2)
│   │                          每个服务一个独立目录，见 §3.2
│   ├── bus.py                 ← platform.dispatch + handles   服务总线（纯路由/组装）
│   ├── memory/                                  B  记忆
│   ├── knowledge/                               B  知识集合与文档   ← services/knowledge/documents.py
│   ├── objects/                                 B  私有对象派生知识 ← services/objects/index.py
│   ├── media/                                   B  静态图像存储     ← services/media/media.py
│   ├── run/                                     B  run.* 生命周期门面   ← platform.run_api
│   ├── schedule/                                B  schedule.* 门面     ← platform.schedule_api
│   ├── team/                                    B  team.* 门面         ← platform.team_api
│   ├── evaluation/                              B  评估查询
│   ├── learning/                                A  策略偏好         ← learning/learning.py
│   ├── recording/                               D  评估指标写入（internal，无 RPC 命名空间）
│   ├── extensions/                              A  扩展宿主         ← services/extensions/extensions.py
│   ├── network/                                 C  受管 HTTP 代理   ← services/network/network.py
│   ├── mcp/                                     C  MCP 网关         ← services/mcp/gateway.py
│   └── isolate/                                 C  隔离进程执行     ← harness/
│       ├── parser.py                           PDF 解析子进程
│       └── process_host.py                     开发态进程守护
│
├── control/                                 # 接口控制层 (L3)
│   ├── core.py                ← core.py 瘦身版                 组合根 + 鉴权 + 分发
│   ├── router/                ← core.py 的 13 个 _xxx 分发器
│   │   ├── session.py
│   │   ├── run.py
│   │   ├── vehicle.py         ← _vehicle + _admit + _enforce_vehicle_policy
│   │   ├── objects.py         ← _storage（私有对象存储）
│   │   ├── media.py           ← _media（模拟硬件 RPC）
│   │   ├── artifacts.py       ← _artifact_get
│   │   ├── ai.py              ← _ai
│   │   └── events.py          ← _events
│   ├── lifecycle.py           ← core._transition              应用状态机
│   ├── admin.py               ← control/admin.py              （不变）
│   ├── broker.py              ← control/broker.py             （不变）
│   ├── supervisor.py          ← control/supervisor.py         （不变）
│   ├── releases.py            ← control/releases.py           （不变）
│   └── simulator/vehicle.py            ← VehicleAdapter Protocol       （移出 SimulatedVehicle）
│
├── simulator/                               # 模拟器（显式化，不再混入 control）
│   ├── vehicle.py             ← adapters.SimulatedVehicle
│   └── media.py               ← 模拟麦克风/摄像头设备（原 Core.transcript / occupancy）
│
├── interface/                               # 协议适配 (L4)
│   ├── cli.py
│   └── http.py                ← 移出 reaper 线程，tick 归 Core
│
└── sdk/                                     # 客户端 (L4)
    └── client.py              ← client.py + facades.py 合并
```

### 3.1 服务实现层：一个服务一个目录

服务实现层**不按 A/B/C 分目录**。分类是易变属性，编进路径意味着每次改分类都要搬目录，而搬目录又会让 `git blame` 失效。改为：**目录名 = 服务名（稳定），分类 = 目录内显式声明（可断言）**。

统一形态：

```
services/<service>/
├── __init__.py      导出该服务对外符号 + EXPOSURE 声明 + 一段说明它是什么
└── <service>.py     实现
```

需要拆分时（职责确实不同）允许多于一个模块，例如：

```
services/evaluation/
├── __init__.py      EXPOSURE = "api"
├── query.py          ← evaluations.py 的 result/trend/compare（对外读取）
└── recording.py      ← evaluations.py 的 record（仅被 executors 调用）
```

### 3.2 A/B/C 用声明表达，而不是目录

```python
# services/network/__init__.py
"""受管 HTTP 出网代理：管理员注册服务，应用按服务白名单发起 GET。"""
EXPOSURE = "external"          # internal | api | external
```

三条可断言的规则（新增 `tests/test_service_exposure.py`）：

| 声明 | 必须成立 |
|---|---|
| `internal` | 该目录下**没有任何**符号出现在 `catalog.METHODS`；只能被 `agent/runs/executors/` 和 `services/bus.py` 引用 |
| `api` | 该目录下每个对外符号都能在 `catalog.METHODS` 找到对应命名空间；只能被 `control/router/` 和 `services/bus.py` 引用 |
| `external` | 该目录下**不得** import `agent/`、`policy/` 以外的域包；只能被 `control/router/` 和 `services/bus.py` 引用 |

`EXPOSURE` 改成别的值只需改一行，测试会立刻告诉你违反了哪条 —— 而目录嵌套方案下，改分类等于搬文件，且没有任何机制提醒你更新 `test_layering.py` 的白名单。

### 3.3 这个结构的硬规则

1. **`services/` 下每个目录是一个服务**，`EXPOSURE` 声明是它属于 A/B/C 的唯一依据，且由 `test_service_exposure.py` 强制（见 §3.2）。目录名只表达"是什么服务"，不表达"给谁用"。
2. **`models/` 不得被 `agent/runs/executors/` 直接引用**，只能经 `models/gateway.py`。这使 ADR-003 的 V1/V2 拆分成为可测试的不变式。
3. **`infra/catalog.py` 必须成为 dispatch 的真相源**（见 §6 阶段 5）。
4. **`policy/` 不得含 SQL**。所有 `store.db.execute` 移入 `infra/database/repos.py`。

---

## 4. 已识别的问题清单（按处理优先级）

### P0 — 缺陷（不是风格问题）

| # | 问题 | 位置 | 影响 |
|---|---|---|---|
| 1 | **明文 API key 落库**：`api_key_file` 读出的密钥原样进 `meta['model.profiles']` | `runtime/models.py:384` → `profiles.py:45,81` | 一次 `admin.model.configure` 就把机器上所有 file-key 密钥明文写入 SQLite |
| 2 | **`TERMINAL` 定义 5 次，其中 `legacy_steps.py:23` 少 `interrupted`** | 5 处 | 同一 run 在不同模块被判为不同终态 |
| 3 | **死代码**：`platform.py:310-329` 是 `_asset_method` 的逐字复制，引用未定义 `action` | pyflakes 确认 | 后续改资产动作表会漏改这一份 |
| 4 | **`workflows/__init__.py` 三次覆写 `__all__`**，最终只剩 `["WorkflowRoot"]` | L5→L7→L8 | `StepWorkflows`/`resolve`/`validate_step_definition` 实际未导出 |
| 5 | **`learning.py:15,17` 未使用的 import** 是 `learning→runs` 违规依赖的唯一来源 | 2 行 | 删掉即可消除违规 |
| 6 | **`models/context.py:32` 手写 SQL** 查 session 表 | 1 行 | 分层限制的产物，修法应是移动函数而非放宽规则 |
| 7 | **catalog 与实际路由漂移**：32 个 `admin.*` 方法不在 `METHODS` | `admin.py:33-66` | `system.contracts` 对外广告了一个不含运维面的表面 |
| 8 | **`contracts/app-manifest.schema.json` 与 `manifest.PERMISSIONS` 是两份无关联的 48 项重复** | 已验证当前完全一致 | 纯靠运气保持一致 |
| 9 | **死代码** `steps/index.py:32` 游离 `"""None"""`；`models.backend_from_env` 零调用方 | — | — |

### P1 — 分层违规

| # | 问题 | 位置 |
|---|---|---|
| 10 | **L4 反向依赖 L2**：`aios/sdk/client.py:11` 为一个 5 元素常量 import `runtime.ai_runtime`；`facades.py:132,158` 调 `tools.registry` / `skills.markdown` | 违反 `AGENTS.md`「interface/ 不含业务规则」 |
| 11 | **`interface ↔ sdk` 循环依赖** | `cli.py:10` ↔ `client.py:23` |
| 12 | **`control/` 内含领域逻辑**：`_storage()` 63 行带事务；`media.py` 是完整 B 类服务 | 违反「control/ 只做鉴权、组装与资源/硬件边界」 |
| 13 | **字符串导入逃过 AST 检查**：`supervisor.py:19` 的 `find_spec("aios.harness.process_host")` | 分层测试看不见这条真实边 |
| 14 | **`new DAG 引擎 import legacy_steps`** 取 `resolve` | C1 |
| 15 | **legacy 引擎回调进 control**：`core.py:80` 注入 `_app_call`，形成 control→legacy→control→services 重入，**绕过 Runs 的预算/停滞检测/溯源重校验** | C2（严重） |

### P2 — 重复与不一致

| # | 问题 |
|---|---|
| 16 | "profile config → backend" 写 了 **4 遍**（`models.py:417`、`profiles.py:68`、`core.py:31`、`admin.py:116`），其中两份在安全语义上已分叉（即 P0-1 的根因） |
| 17 | `models.py ⇄ profiles.py` 循环导入 |
| 18 | **4 张路由表**：catalog / `Platform.handles()` / `Core._app_call` / `Admin.ROUTES`，无任何测试关联它们 |
| 19 | **两套工作流引擎** + **两套表达式求值器** + **`workflow.*` 命名空间跨两层** |
| 20 | **`knowledge.*` 命名空间下有两套互不相干的实现**（`services/knowledge/documents.py` vs `services/objects/index.py`），且 `knowledge.index` 与 `knowledge.index_document` 语义完全不同却撞名 |
| 21 | **`TERMINAL` × 5**、**`SESSION_BUDGET`/`CONTEXT_BUDGET` 各定义一次靠注释保持一致**、**重试退避两套** |
| 22 | 两个 `tick()` 循环跑两张 run 表，都由 `Core.tick()` 驱动 |
| 23 | 三处模型配置从环境读取，**三份实现**，其中 `models.backend_from_env` 是死代码；`env=` 注入参数在三处被忽略，实际读 `os.environ` |

### P3 — 术语与命名

| # | 问题 |
|---|---|
| 24 | "workflow" **5 种含义**：资产种类 / run 种类 / 两种定义格式 / 引擎实例 / 文档来源 |
| 25 | "asset" **4 种含义**：`assets/` 包（校验器）/ `policy.Assets`（存储）/ 行结构 / 溯源 ref 类型 |
| 26 | "registry" **3 种含义**：`agent/skills/registry.py` / `aios/agent/tools/registry.py` / `facades.Registry`（SDK 基类） |
| 27 | `KINDS` 是两组不相交常量共用一个名字（DAG 节点种类 vs 工具实现种类） |
| 28 | "profile" **2 种含义**：模型 profile / 推理优先级 profile（`foreground`/`background`/`idle`），两者同在 `Core` 类里 |
| 29 | `README.md:254` 仍描述 `aios/agent/` 和 `aios/platform/` —— **两个目录都已不存在** |

---

## 5. 迁移映射表

| 现有路径 | 目标路径 | 阶段 | 风险 |
|---|---|---|---|
| `foundation/errors.py` | `infra/errors.py` | 1 | 低（纯改名，全仓引用） |
| `foundation/{schema,signing,transport,manifest,catalog,extensions}.py` | `infra/{schema,signing,egress,manifest,catalog,loader}.py` | 1 | 低 |
| `storage/store.py` | `infra/database/store.py` | 1 | 低 |
| `packaging/package.py` | `infra/package/bundle.py` | 1 | 低 |
| `policy/assets.py` | 拆为 `policy/auth.py` + `policy/schema_rules.py` + `policy/sharing.py` + `policy/quotas.py` + `policy/assets.py` | 3 | **中**：拆散后 `Assets`/`state_budget` 进入 infra/database/repos.py |
| `policy/guardrails.py` | 拆为 `policy/{guardrails,hooks,approvals}.py` | 3 | 低 |
| `runtime/models.py` L1-322 | `models/backends.py` | 2 | 中 |
| `runtime/models.py` L325-483 | `models/config.py` | 2 | 中 |
| `runtime/profiles.py` + `models/config.py` 的正则 | `models/naming.py` | 2 | 中（消除循环） |
| `runtime/profiles.py` | `models/profiles.py` | 2 | 中 |
| `runtime/ai_runtime.py` | `models/tasks.py` | 2 | 中 |
| `model_gateway.py` | `models/gateway.py` | 2 | 低 |
| `models/context.py` | `models/context.py` | 2 | 低 |
| `prompt/documents.py` | `agent/prompts/documents.py` | 2 | 中 |
| `agent/definitions.py` | `agent/definitions.py` | 2 | 低 |
| `agent/runs/engine.py` | `agent/runs/engine.py` | 4 | **高**：枢纽模块 |
| `agent/runs/loop.py` | `agent/runs/loop.py` | 4 | 中 |
| `services/steps/*.py` | `agent/runs/executors/*.py` | **5** | **已完成**（`platform` 依赖原样保留，函数签名未变） |
| `platform.step` 路由 | `agent/runs/router.py` | 5 | **已完成** |
| `workflows/legacy_steps.py::resolve` | `agent/workflow/expr.py` | 4 | 低 |
| `workflows/legacy_steps.py` 其余 | `agent/workflow/expr.py` | 4 | 中 |
| `agent/workflow/root.py` | `agent/workflow/root.py` | 4 | 低 |
| `skills/*` | `agent/skills/*`（`registry.py`→`catalog.py`） | 4 | 低 |
| `aios/agent/tools/registry.py` | `agent/tools/registry.py` | 4 | 低 |
| `agent/sessions/sessions.py` | `agent/sessions/sessions.py` | 4 | 低 |
| `services/knowledge/documents.py` | `services/knowledge/` | 6 | 中 |
| `services/objects/index.py` | `services/objects/` | 6 | 中 |
| `memory/memory.py` | `services/memory/` | 6 | 低 |
| `services/media/media.py` | `services/media/` | 6 | 中（需注入 lease_lookup 回调） |
| `services/evaluation/evaluation.py` 的查询部分 | `services/evaluation/` | 6 | 中（按 `record` / `query` 拆分） |
| `services/recording/recorder.py` | `services/recording/` | 6 | **已完成**（`internal`；并带走 `row_view`，`eval_results` 只在写入侧解码） |
| `services/schedule/scheduler.py` | `services/schedule/` | 6 | 低 |
| `learning/learning.py` | `services/learning/` | 6 | 低 |
| `services/extensions/extensions.py` | `services/extensions/` | 6 | 低 |
| `services/network/network.py` | `services/network/` | 6 | 中 |
| `services/mcp/gateway.py` | `services/mcp/` | 6 | 中 |
| `harness/*` | `services/isolate/` | 6 | 低 |
| `platform.{run,schedule,team}_api` | `services/{run,schedule,team}/` | 6 | **已完成** |
| `services/bus.py` | 拆为 `services/bus.py` + `services/{run,schedule,team}/` + `agent/runs/router.py` | **7** | **已完成** |
| `core.py::_storage` | `control/router/objects.py` | 7 | **已完成** |
| `core.py::_vehicle` 系 | `control/router/vehicle.py` | 7 | **已完成** |
| `core.py::_transition` | `control/lifecycle.py` | 7 | **已完成** |
| `core.py` 其余 | `control/core.py` + `control/router/*` | 7 | **已完成**（拆出 ai / artifacts / capabilities / events / network / resource / sensing / session） |
| `core.py::_media` 的模拟读数 | `simulator/media.py` | 7 | **已完成**（权限与 lease 判定留在 `control/router/sensing.py`，读数来自设备） |
| `adapters.SimulatedVehicle` | `simulator/vehicle.py` | 7 | **已完成**（`simulator/vehicle.py` 保留契约：信号表 + `VehicleAdapter`） |
| `aios/sdk/facades.py` | 并入 `aios/sdk/client.py` | 7 | 高（消除 interface↔sdk 循环） |
| `interface/http.py` reaper | 移入 `control/core.py::start()` | 8 | 中 |

---

## 6. 执行计划

### 6.0 总体原则

| 原则 | 说明 |
|---|---|
| **一阶段一提交** | 每个阶段一个独立提交，绿灯后才进下一阶段。任一阶段可单独 `git revert` |
| **纯搬移优先于改逻辑** | 改名/搬文件与行为修改分开提交，出问题能二分定位 |
| **守卫先行** | 新增架构守卫测试与搬移同一个提交，避免"搬完再补测试"的假绿 |
| **每阶段必跑全量** | `python -m unittest discover -s tests` + `tools.smoke` + `tools.managed_smoke` |

### 6.1 阶段明细

#### 阶段 1 — 基础设施层归并（低风险，先做）

| 项 | 内容 |
|---|---|
| 改动 | `foundation/` → `infra/`（6 文件改名）、`storage/store.py` → `infra/database/store.py`、`packaging/` → `infra/package/` |
| 逻辑变更 | 无。仅改包名与 import 路径 |
| 为什么先做 | 后续阶段 3、6 都要往 `infra/` 里搬东西，先把地基命名定死 |
| 门禁 | 全量测试 + 冒烟全绿 |
| 回滚 | 单提交 revert |

#### 阶段 2 — 模型管理拆分（含 P0 安全修复）

| 项 | 内容 |
|---|---|
| 改动 | `runtime/models.py` 拆为 `models/{backends,config}.py`；3 个正则常量抽到 `models/naming.py` 消除 `models ⇄ profiles` 循环；4 处"profile config → backend"合并为 1 个函数 |
| 顺带修复 | **P0-1 明文密钥落库**：`api_key_file` 读出的 key 不再进 `meta['model.profiles']`，持久化前剥离 `api_key` |
| 新增测试 | `test_model_config.py::test_api_key_never_persisted`（断言 DB 行内不含密钥） |
| 门禁 | `test_model_categories.py` `test_model_gateway.py` + 全量 |
| 风险 | 中。凭据解析有 3 种不一致实现，合并时须逐个对齐语义 |

#### 阶段 3 — 权限层瘦身

| 项 | 内容 |
|---|---|
| 改动 | `policy/assets.py` 拆为 `auth.py` / `schema_rules.py` / `sharing.py`；`Assets` → `policy/assets.py`；`state_budget` → `policy/quotas.py`；`governance.py` 拆为 `guardrails.py` / `hooks.py` / `approvals.py` |
| 关键约束 | **`permit()` 的 73 处调用点与语义完全不动**。只搬文件位置，不碰逻辑 |
| 新增守卫 | `policy/` 不得含 SQL（`store.db.execute` / `INSERT` / `UPDATE`） |
| 门禁 | `test_layering.py` 更新 + 全量 |
| 风险 | 中。`Assets` 被 `services/bus.py` 使用，需同步改注入点 |

#### 阶段 4 — Agent 域收敛

| 项 | 内容 |
|---|---|
| 改动 | `runs/` → `agent/runs/`；`workflows/` → `agent/workflow/`；`skills/` → `agent/skills/`（`registry.py`→`catalog.py`）；`tools/` → `agent/tools/`；`session/` → `agent/sessions/`；`prompt/documents.py` → `agent/prompts/documents.py` |
| 前置 | `legacy_steps.resolve` 先抽到 `agent/workflow/expr.py`（解掉新 DAG 引擎对 legacy 的依赖） |
| 顺带清理 | `workflows/__init__.py` 三次覆写 `__all__`（P0-4）；`legacy_steps.TERMINAL` 缺 `interrupted`（P0-2） |
| 不做 | **不搬 `services/steps/`**（见阶段 5 前置说明） |
| 门禁 | `test_runtime_v2.py` `test_releases.py` `test_air_quality_workflow.py` + 全量 |
| 风险 | 中。`run.*` 是全仓枢纽，改动面最广 |

#### 阶段 5 — catalog 成为 dispatch 真相源（价值最高）

| 项 | 内容 |
|---|---|
| 改动 | ① `_app_call` 首行加 `require(method in METHOD_INDEX, "METHOD_NOT_FOUND")`；② 把 `Admin.ROUTES` 32 个方法纳入 `catalog`（或显式声明为不入目录的运维面）；③ 合并 `Platform.handles()` 与 `_app_call` 的前缀表为单一 Route 注册表；④ `contracts/app-manifest.schema.json` 权限枚举由 `manifest.PERMISSIONS` 生成，不再手写 |
| 新增守卫 | 5 条：路由表一致 / `Admin.ROUTES ⊆ METHOD_INDEX` / catalog 权限 ⊆ `manifest.PERMISSIONS` / schema 权限表一致 / dispatch 校验 |
| 收益 | 一次性关闭 **3 类问题**：4 张路由表并存（P2-18）、`admin.*` 不在 catalog（P0-7）、schema 与代码权限表重复（P0-8）。同时可删除 `test_catalog.py` 里手写的 40 项 `NOT_METHODS` |
| 门禁 | 全量 + 新守卫 |
| 风险 | 中。`_app_call` 是所有 RPC 的入口，改错影响面 100% |
| 为什么放这里 | 它是后续所有搬移的**验证手段**：阶段 6/7 搬路由时，没有它就无法证明路由表没漂移 |

#### 阶段 6 — 服务层一服务一目录

| 项 | 内容 |
|---|---|
| 改动 | 见 §5 阶段 6 行。`media.py` 迁出 control 前，先把租约查询改为注入的 `lease_lookup` 回调（照 `model_gateway` 模式） |
| 拆分 | `evaluations.py` → `evaluation/`（查询，B）+ `recording/`（写入，A） |
| 新增守卫 | `test_service_exposure.py`：`EXPOSURE` 三条规则 |
| 门禁 | 新守卫 + `test_layering.py` 更新 + 全量 |
| 风险 | 中。`network.py` 由 control 构造、其它服务由 platform 构造，装配位置要统一 |

#### 阶段 7 — 控制面瘦身（收益第二大）

| 项 | 内容 |
|---|---|
| 改动 | `core.py` 662 行 → ~230 行。`_storage` → `control/router/objects.py`；车况安全策略 → `control/router/vehicle.py`；`_transition` → `control/lifecycle.py`；13 个分发器 → `control/router/*`；`platform.py` 拆为 `services/bus.py` + 各服务目录 + `agent/runs/router.py` |
| 样板 | **照抄 `admin.py` 的 `ROUTES` 表形态**（32 项路由表 + 一方法一处理函数），不要发明新方案 |
| 顺带修复 | `platform.py:310-329` 死代码（P0-3）；`SimulatedVehicle` 迁 `simulator/` |
| 前置 | 阶段 5 已完成，否则无法验证路由重构正确性 |
| 门禁 | 全量 + 两个冒烟 |
| 风险 | **最高**。改动量最大且集中在系统主干 |

#### 阶段 8 — 接口层收口

| 项 | 内容 |
|---|---|
| 改动 | `aios/sdk/facades.py` 并入 `aios/sdk/client.py`，消除 `interface ↔ sdk` 循环；`http.py` 的 10Hz reaper 线程移入 `core.start()`；`client.py:11` 对 `runtime.ai_runtime` 的 import 去掉（`TERMINAL` 提到 `infra/`） |
| 新增守卫 | L4 不得 import L2 域包；全仓 import 图无环；字符串形式的动态 import 必须声明 |
| 门禁 | `test_sdk_surface.py` + 全量 |
| 风险 | 中。C/Rust/Android 三套 SDK 方法表需同步 |
| 为什么最后 | 阶段 5/7 都会改 RPC 表面，最后统一对齐语言 SDK 成本最低 |

### 6.2 阶段依赖图

```
1 infra 改名
   └─▶ 2 模型拆分 ──▶ (P0-1 修复)
          └─▶ 3 权限瘦身
                 └─▶ 4 Agent 收敛
                        └─▶ 5 catalog 真相源 ★
                               ├─▶ 6 服务一目录
                               │      └─▶ 7 控制面瘦身
                               │             └─▶ 8 接口收口
                               └─▶ (7、8 都依赖 5 提供验证手段)
```

★ = 阶段 5 是整个计划的枢纽，建议优先插入执行。

### 6.3 需要提前决策的三个点

| # | 决策 | 不定会怎样 | 建议 |
|---|---|---|---|
| 1 | `workflow.run`（legacy steps 引擎）废弃还是改名？ | 阶段 4 无法决定 `agent/workflow/expr.py` 的最终形态 | **改名保留**（如 `stepworkflow.run`），因为 `capability.invoke` 与发布导出流程在用；废弃需先补替代路径 |
| 2 | `services/objects/index.py` 的 `knowledge.index/vector_search/search/derive` 是否迁新命名空间？ | 阶段 6 的 `services/objects/` 与 `services/knowledge/` 职责边界画不清 | **迁**。`knowledge.index` 与 `knowledge.index_document` 语义完全不同却撞名，留着必被误用；迁移走 ADR + 契约同步 |
| 3 | `SimulatedVehicle` 是否改为「必须显式启用」？ | 阶段 7 不知它算生产实现还是测试替身 | **改**。当前不注入 adapter 就是模拟器，等于仿真器是默认生产路径；改为显式启用可让 `simulator/` 的边界清晰 |

三个决策都不阻塞阶段 1–3，建议阶段 1 先行、决策 2 在阶段 6 前给出即可。

---

## 7. 配套需要新增的架构守卫

`tests/test_layering.py` 目前只守「无向上依赖」，而现存缺陷**全部**是同层横向穿透与 L4 反向伸手。建议新增：

| 守卫 | 捕获什么 |
|---|---|
| **`test_service_exposure.py`：`services/*/EXPOSURE` 三条规则**（见 §3.2） | internal 泄漏出 RPC、external 反向依赖域包、api 与 catalog 脱节 |
| L4 不得 import L2 域包 | `facades.py:132,158`、`client.py:11` |
| 全仓 import 图无环 | `interface ↔ sdk` |
| 字符串形式的动态 import 必须声明 | `supervisor.py:19` 的 `find_spec` |
| `Admin.ROUTES ⊆ METHOD_INDEX` | 32 个 admin 方法 |
| 所有路由表必须一致（可删除 `test_catalog.py` 的手写 NOT_METHODS 40 项） | 4 张表并存 |
| dispatch 必须校验 `method in METHOD_INDEX` | 路由与目录漂移 |
| `policy/` 不得含 SQL | `Assets`/`state_budget`/`Approvals` |
| `control/` 不得含领域事务 | `_storage` |
| 终态词表全仓只声明一次 | `TERMINAL` × 5 |
| `catalog` 权限 ⊆ `manifest.PERMISSIONS` | 两份权限表 |

---

## 8. 明确**不建议**做的事

- **不要重写 `services/bus.py` 的分发逻辑**。`admin.py` 的 `ROUTES` 表形态已经是对的，直接照抄即可，不需要"更优雅"的方案。
- **不要为了目录好看而移动 `steps/`**。它是全仓唯一让 `runs` 能触达域包的枢纽，在阶段 7 拆分 `platform.py` 之前搬它会同时破坏 `runs` 的窄面和 `services` 的 hub 地位。先拆 bus 再搬。
- **不要动 `permit()` 的调用方式**。73 处每次调用重校验是本仓最正确的设计之一，与"撤销授权须能取消在途执行"直接相关。
- **不要为了减少文件数而合并小文件**。`learning/` 174 行、`memory/` 111 行虽小，但领域边界清晰，正是分类结构的价值所在。