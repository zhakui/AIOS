# ADR-002 名词拆分：Skill 收敛为方法层，Workflow 独立，Tool 与 Callable 分离

- **状态**：第一阶段（术语 + Agent 引用 Workflow）已接受；后续阶段待实施
- **日期**：2026-10-09
- **影响元素**：ARC-101、ARC-102

## 背景

「服务」一词在本仓库有三义（平台 RPC 命名空间、外部 HTTP 端点、MCP 进程），「工具」一词同时承担
「实现」与「受权限门控的调用契约」两个职责。更具体的两处结构问题：

1. `aios/skills/definitions.py::skill` 一个 validator 里分了两支——`workflow` 型（DAG）与
   agent 型（instructions），两套权限推导模型共用一个 `skill.execute` 入口。
2. Agent 定义只能引用 `tools` 与 `skills`，**没有 `workflows`**。要让模型调用一个 DAG，只能把它
   包装成 Skill。平台明明已有 `workflow.register` / `workflow.run`，却因为 agent 引用不到而被迫
   挤进 Skill——这是问题 1 的根因。

## 决定

按四层模型重组名词，见 [`contracts/00-glossary.md`](../../contracts/00-glossary.md)：

| 层 | 名词 | 职责 |
| --- | --- | --- |
| 指令层 | Prompt | 这一次做什么 |
| 知识/方法层 | **Skill** | SOP，本质是 prompt，支持 md；不承载 DAG |
| 执行编排层 | **Workflow** | DAG 任务编排 |
| 门控层 | **Callable** | 受权限门控的调用契约（原 `tool` 资产的新身份） |
| 执行层 | **Tool** | 具体功能/动作的**实现**（平台工具 / MCP 外部工具） |
| 领域层 | PlatformService | 有自有状态子系统的领域能力 |
| 接入层 | MCP、NetworkService | 外部系统的标准协议、受管 GET 端点 |

Tool 的执行基底**只认 MCP**（`stdio` 本地进程 / `http` 远程），不新增声明式 `http` 绑定，也不开放
任意代码执行——安全不变式优先。

## 备选方案

1. **只改文档，不改代码与命名**（`tool.*` 保持原名，概念改述）——最省，但名字与概念长期相反，
   混淆会继续。否决。
2. **破坏性改名** `tool.*` → `callable.*`——blast radius 覆盖 SDK、示例、测试、方法目录与契约。否决。
3. **新增 `callable.*`，`tool.*` 作过渡别名**（采纳）——新概念用新名字，旧面保持可用，分两阶段收敛。
4. **Skill 增加 `kind` 字段区分两种形态**（Phase 2 的中间选项）——优于现状，但仍让两种东西共用
   一个名字与一个入口。仅作为迁移期的向后兼容手段。

## 后果

- 现有三个 Skill 资产（`builtin.battery_check`、`builtin.weather_report`、`air.quality`）
  全部为 DAG 形态，须迁到 Workflow。迁移**不以硬编码方式写回产品代码**，而是以外部 DAG 资产
  形式动态提供。
- `skill.catalog`（可发现的技能目录）语义纯化为「方法层」。
- 过渡期内 `tool.*` 与 `callable.*` 行为必须完全等价，由别名层测试保证。

## 已落地

- Phase 0：`contracts/00-glossary.md` + 02/05/06 与 README 的术语指向
- Phase 1：Agent 定义新增 `workflows` 字段，执行时解析为 `workflow_<n>` 函数，
  权限与 provenance 一并纳入（`tests/test_agent_workflow_refs.py`）
