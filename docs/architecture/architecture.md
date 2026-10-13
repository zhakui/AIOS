# 软件架构（本次变更）

本文只登记本次变更引入的架构元素；总体分层见仓库根 `docs/architecture.md` 与 `AGENTS.md` 第 1 节。
依赖方向不变：`foundation/storage` ← 领域包 ← `control.Core` ← `interface`。

**本次变更的架构决定是「不新增架构元素，只使用既有元素的新组合」**：空气质量能力由
`Skill`（资产）+ `DAG workflow`（执行器）+ `tool` 节点（`builtin.network.request`）+ `管理员服务配置`
四件既有能力组合而成，`aios/` 下不新增代码路径。下面两个条目描述这个组合及其约束。

---

### ARC-001 架构元素：领域查询 Skill（声明式 DAG 组合既有工具）
- **覆盖需求**：SFR-001、SFR-002、NFR-001
- **职责**：把一个需要多跳外部请求的领域查询收敛为一次带输入 schema 的 Skill 调用，
  把易变的外部查询形状从「模型临场拼装」移到「声明式定义」
- **接口**：`skills.registry` / `services/steps/workflow.py` / `services/steps/tool.py` /
  `admin.network.configure`；`examples/chat_demo/workflow-air-quality.json`
- **异常处理**：
  - 输入非法：`input_schema` 在提交时校验，缺失 `city` 直接拒（`SCHEMA_MISMATCH`），不消耗一次 run
  - 依赖不可用：服务未在 manifest 声明 → 节点执行时报 `PERMISSION_DENIED`
  - 部分失败：地名解析为空 → 后续节点因未解析引用失败，不产出臆测数值
  - 超时：沿用 transfer 的 `timeout_ms` 上限与 `DEADLINE_EXCEEDED`
- **非功能落点**：NFR-001 由「零产品代码改动」直接满足；NFR-004 由「一次 Skill 调用替代
  发现 + 拼路径两轮」满足
- **取舍**：见 ADR-004

### ARC-002 架构元素：端点与查询形状由管理员配置
- **覆盖需求**：NFR-005、NFR-003
- **职责**：外部服务的 `base_url`（及给模型读的 `path_hint`）只存在于管理员配置中；
  Skill 定义只写「用哪个服务、传什么参数」，不写主机名与查询串
- **接口**：`admin.network.configure`；`examples/chat_demo/network-service-*.json`
- **异常处理**：
  - 输入非法：`base_url` 非 http(s)、带用户信息或带 query/fragment → `INVALID_ARGUMENT`
  - 依赖不可用：服务未配置 → transfer 失败并说明原因
  - 部分失败：单个服务不可用不影响其他已声明服务
  - 超时：与 ARC-001 相同
- **非功能落点**：NFR-005 由「配置文件是唯一事实来源」满足；NFR-003 由 DAG 只有两个 tool 节点满足
- **取舍**：见 ADR-004

---

## ADR-004 领域能力用声明式 Skill 组合既有工具，不为单个查询新增平台方法

- **状态**：接受（替代 2026-10-09 的首版实现）
- **背景**：首版为空气质量新增了内建工具 `builtin.air.quality`、RPC 方法 `air.quality`、
  `path_template` 配置字段，并重构了 `services/network.py` 的计量与读响应逻辑、
  改动了 `prompt/context.py`、`services/steps/agent.py`、`aios/agent/tools/registry.py`、`control/core.py`。
  评审结论：改动面过大，且平台已经有等价的表达能力。
- **备选方案**：
  1. **新增内建工具 + RPC 方法**（首版，已回退）——实现最直白，但一次领域查询就要动
     5 个核心文件；`air_quality` 需要在 store 锁内同步等待外部 HTTP，与既有 transfer 机制
     冲突，只能把计量逻辑复制一份。否决。
  2. **声明式 Skill（DAG of `builtin.network.request` nodes）**——采纳。零产品代码改动；
     权限、白名单、预算、禁则全部沿用 `network.request`；查询形状在 JSON 里改，不重新发布代码；
     测试用本地桩服务即可覆盖。
  3. **MCP 服务器**——同样零平台改动，适合已有外部 MCP 服务的场景；但本仓库没有可用的
     空气质 MCP 服务，为一个示例引入外部进程依赖不划算。留作后续选项。
- **后果**：Skill 定义表达力受 DAG 限制（例如不能做 URL 编码，但 `_execute` 会对非 ASCII
  自动 percent-encode，实际够用）；多跳请求都在 DAG 内串行，没有模型轮次的中间判断。
