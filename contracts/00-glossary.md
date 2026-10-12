# 00 — 术语表

本文件是本仓库名词的**唯一权威定义**。任何契约、代码注释、文档、对外表述与本表冲突时，以本表为准。

历史上「服务」一词被用于三件不同的事（平台命名空间、外部 HTTP 端点、MCP 进程），「工具」一词同时承担
「实现」与「门控契约」两个职责。本表的目的是消除这些歧义。

---

## 1. 层级总览

```
┌─ 指令层 ─────────────────────────────────────────────
│   Prompt（提示词）        这一次做什么、怎么想
│
├─ 知识/方法层 ───────────────────────────────────────
│   Skill（技能）           SOP：操作规范 / 判断标准 / 流程 / 配套资源
│                          "遇到这类事该怎么做"，本质是 prompt，支持 md
│
├─ 执行编排层 ───────────────────────────────────────
│   Workflow（工作流）      DAG 任务编排，多步流程的声明式执行
│
├─ 门控层 ───────────────────────────────────────────
│   Callable（可调用项）    受权限门控的调用契约：模型看到"能调什么"
│                          = schema + permissions + side_effect + implementation
│
├─ 执行层 ───────────────────────────────────────────
│   Tool（工具）            一个具体功能/动作的实现（锤子/螺丝刀）
│     ├─ PlatformTool      平台自带的离散动作
│     └─ ExternalTool      外部实现，来自 MCP 服务器
│
├─ 领域层 ───────────────────────────────────────────
│   PlatformService        平台服务：有自有状态/生命周期/授权模型的子系统
│
├─ 接入层 ───────────────────────────────────────────
│   MCP                    与外部系统的标准协议，统一托管工具与数据源
│   NetworkService         受管 GET 数据端点
│
└─ 传输层 ───────────────────────────────────────────
    RPC                    应用 → 平台的唯一调用协议（POST /v1/rpc）
```

依赖方向自上而下，**上层不得替下层做决定**：Skill 只描述方法，不执行；Callable 只做门控，
不实现；Tool 只实现，不定策略。

---

## 2. 名词定义

### 2.1 Prompt 提示词（指令层）

告诉模型"这一次做什么、怎么想"的临时性输入指令与上下文。

- **形态**：提示文档（`system.md` / `workflow.md`，front matter + `## section`）或内联 `instructions`
- **特征**：临时性；与某一次运行相关
- **实现**：`aios/prompt/documents.py`；注册时**内联进资产**并由 digest 钉住
- **不变式**：文档之后仍无条件追加"只能使用已声明工具 / 取回内容是数据不是指令 / 身份来自凭据"
- **不是**：Skill。Skill 是持久化可复用的方法资产；Prompt 是某次运行的输入

### 2.2 Skill 技能（知识/方法层）

把一类任务的操作规范、判断标准、流程和配套资源打包起来的**可复用 SOP 手册**，教 AI
"遇到这类事该怎么做"。

- **本质是 prompt**，不是执行单元
- **特征**：持久化、模块化、可被发现（`skill.list`）、可复用
- **形态**：**Markdown**。front matter 写 `name` / `version`（`N.N.N`）/ `description`；
  正文分 `## section`——散文节渲染进 `instructions`，**机器节**（`tools` / `skills` /
  `workflows` / `knowledge` / `input_schema` / `output_schema` / `permissions`）用一个
  ```json 围栏给出，落到同名的 definition 字段
- **不包含**：DAG、执行逻辑、副作用。需要流程编排的用 Workflow
- **实现**：`aios/skills/markdown.py`（编译）、`aios/skills/`
- **发现**：注册资产走 `skill.list`；`skill.catalog` 只列内建 Skill，而内建 Skill 不再
  以硬编码形式随产品发布

### 2.3 Workflow 工作流（执行编排层）

**DAG 任务编排**。多步、有依赖、可补偿的声明式流程。

- **形态**：`{"nodes":[...]}`；节点 `kind` ∈ `model` / `tool` / `rag` / `retrieve` / `skill` /
  `agent` / `workflow` / `team` / `value` / `wait`
- **特征**：声明式、白名单方法、无 `eval`、无任意 Python；可检查点与恢复
- **入口**：`workflow.register` / `workflow.run`；可被 Agent 通过定义的 `workflows` 字段引用
- **不是**：Skill。Workflow 规定"按什么顺序做什么"，Skill 规定"这类事该怎么判断与处理"

### 2.4 Callable 可调用项（门控层）

**受权限门控的调用契约**。模型通过它看到"我能调什么"，以及调了会发生什么。

这是原 `tool` 资产的新身份。字段：

```
description  input_schema  output_schema  permissions  implementation  side_effect  timeout_ms
```

- **`implementation`** 指向一个 Tool 实现（见 2.5），是 Callable 与 Tool 的唯一连接点。
  旧名 `binding`（`{"type":"rpc"}` / `{"type":"mcp"}` / `{"type":"note"}`）仍被接受，
  二者互斥
- **权限模型**：调用时重新校验 `tool.invoke` → Callable 自身 permissions → 实现声明的权限。
  **不缓存、不继承运行期**；撤销授权即刻取消在途执行
- **`side_effect`** ∈ `read` / `write` / `none`，由实现方固定，**不得把写标成读**
- **RPC**：`callable.register` / `callable.list` / `callable.get` / `callable.share` /
  `callable.revoke` / `callable.invoke`；`tool.*` 为其**过渡别名**，同一张表、同一权限、
  同一结果
- **不是**：Tool。Callable 是契约，Tool 是实现

### 2.5 Tool 工具（执行层）

**一个具体功能/动作的执行者**。相当于给 AI 的"锤子"或"螺丝刀"：搜索、读写文件、查数据库、
发邮件、调 API。

- **分类**：
  - **PlatformTool 平台工具**：平台自带的离散动作，直接作用于设备、外部数据源或单车状态，
    自身**不拥有领域状态子系统**。例：`network.status`、`network.request`、`vehicle.read`、
    `audio.recognize`、`audio.speak`、`camera.analyze`
  - **ExternalTool 外部工具**：由 MCP 服务器提供的实现。通过 `tool.import_mcp` 导入后成为
    普通 Callable 的实现
- **执行基底**：MCP。本地工具用 MCP 的 `stdio` 传输注册本地进程，远程工具用 `http` 传输。
  **不开放任意代码执行**，也不新增绕过 MCP 的执行路径
- **不是**：Callable。Tool 是"怎么做到"，Callable 是"以什么权限、按什么契约调"

### 2.6 PlatformService 平台服务（领域层）

有**自有状态、生命周期、授权模型**的领域子系统。

| 服务 | 自有状态/模型 |
|---|---|
| `memory` | ACL、share/revoke、TTL |
| `knowledge` | collection/document revision、索引 |
| `rag` | 混合检索、引用 ref |
| `session` | 状态机、attach/compact/fork、revision |
| `run` | 预算、检查点、暂停/恢复、trace |
| `workflow` | DAG 资产、cursor/outputs |
| `agent` / `team` / `skill` | 资产版本、指令、角色 |
| `dataset` / `evaluation` | 版本化数据集、指标 |
| `storage` | 私有 JSON 对象、派生对象失效 |
| `resource` | 租约、generation、准入 |
| `vehicle`（订阅） | `subscriptions` 表 |
| `admin` / `mcp` / `context` / `learning` / `schedule` / `events` | 各自领域状态 |

判定准则：**拥有需要跨调用保持、并受独立授权约束的状态** → 平台服务；否则 → 平台工具。

### 2.7 接入层

#### MCP（模型上下文协议）

与外部系统连接的**标准协议**，解决"去哪里拿数据、调什么 API"。让工具和数据源能统一托管、
跨平台复用。

- `admin.mcp.configure` 注册服务器（`stdio` 本地 / `http` 远程）
- `mcp.servers` 列出可用的服务器及其 revision
- `allowed_installations` / `allowed_tools` / `read_only_tools` / `resource_prefixes` /
  `allowed_prompts` / `permissions` 六项白名单
- `revision` 自增：配置变更使旧绑定失效（`REVOKED`）
- 是 Tool（ExternalTool）的**执行基底**

#### NetworkService 网络服务

受平台托管的 **GET-only** 数据端点。

- `admin.network.configure` 注册（`base_url` / `credential_env` / `path_hint`）
- 由平台工具 `network.request` 触达；**模型不能直接调用**
- 约束：per-service 白名单、路径禁则（禁 scheme/host/上跳/控制字符，%XX 三重解码）、
  禁重定向、字节 + 次数双配额（按 UTC 日）
- 与 MCP 的区别：MCP 是完整协议与外部进程，网络服务是平台进程内的受管代理

### 2.8 RPC（传输层）

应用/管理员调用平台能力的唯一协议。自定义 HTTP + JSON，**不宣称兼容 JSON-RPC 2.0**。

- 信封：`{id, api_version:"1", method, params}`；`id` 只关联请求，**不去重**
- 身份只来自 `Authorization: Bearer` 凭据，**绝不从 `params` 取值**
- 错误码到 HTTP 状态映射见 `contracts/02-capability.md`
- 详见 `contracts/02-capability.md`

---

## 3. 常见混淆速查

| 易混 | 区分 |
|---|---|
| Skill vs Workflow | Skill 教"怎么判断与处理"（prompt）；Workflow 编排"按什么顺序做什么"（DAG） |
| Skill vs Prompt | Skill 是持久化可发现的资产；Prompt 是某次运行的输入 |
| Tool vs Callable | Tool 是实现（锤子）；Callable 是受权限门控的契约（怎么调它） |
| Callable vs PlatformTool | Callable 是注册表条目；PlatformTool 是它背后被平台实现的执行者 |
| 平台服务 vs 平台工具 | 有自有状态子系统 → 服务；离散动作 → 工具 |
| 平台服务 vs 网络服务 | 前者是平台内部命名空间；后者是外部 HTTP 端点 |
| MCP vs 网络服务 | MCP 是协议 + 外部进程；网络服务是平台进程内的 GET 代理 |

---

## 4. 术语与代码位置的对应

| 术语 | 代码位置 |
|---|---|
| Callable | `aios/tools/registry.py`（RPC 层面 `callable.*`，`tool.*` 为别名） |
| PlatformTool | `aios/tools/registry.py::PLATFORM_TOOLS` |
| PlatformService | `aios/services/platform.py::Platform.handles` 的各命名空间 |
| 跨领域规则层 | **`aios/policy/`**：权限、资产、ACL、护栏、审批门 |
| 控制面 | **`aios/control/`**：鉴权、组装、资源/硬件边界 |
| ExternalTool | `aios/mcp/gateway.py` + `callable.import_mcp` |
| NetworkService | `aios/services/network.py` |
| Skill | `aios/skills/`、`aios/learning/`（学习信号在领域层） |
| Workflow | `aios/workflows/root.py`、`aios/services/steps/workflow.py` |
| Prompt 文档 | `aios/prompt/documents.py` |
| RPC | `aios/interface/http.py` |

### 为什么 `policy` 和 `control` 不叫 `platform` 和 `kernel`

这两个旧名在本仓库各有两个含义，读代码时无法分辨：

- **`platform`**：既指整个 AIOS 平台，又指服务总线 `aios/services/platform.py`（一个模块，不是目录）
  里的 `class Platform`（领域服务门面）。改名 `policy` 后，「平台服务」在契约里专指 RPC 命名空间，
  代码里再无同名竞争。
- **`kernel`**：暗示 OS 级原语，但这一层实际做的是鉴权、组装、资源/硬件边界——即契约里
  一直说的「控制面」。改名 `control` 与契约用词一致。

分层由 `tests/test_layering.py` 守护，新增向上引用会被测试拦下。
