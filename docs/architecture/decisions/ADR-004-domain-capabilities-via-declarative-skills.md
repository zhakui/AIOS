# ADR-004 领域能力用声明式 Skill 组合既有工具，不为单个查询新增平台方法

- **状态**：第一阶段已接受；替代 ADR-001（已作废）
- **日期**：2026-10-09
- **影响元素**：ARC-001、ARC-002

## 背景

首版为空气质量查询新增了内建工具 `builtin.air.quality`、RPC 方法 `air.quality`、
`path_template` 配置字段，并重构了 `services/network/network.py` 的计量与读响应逻辑，同时改动
`models/context.py`、`agent/runs/executors/agent.py`、`aios/agent/tools/registry.py`、`control/core.py`、
`foundation/catalog.py` 与两份契约。

评审结论是改动面过大：一个领域查询不该改变五个核心文件。而且其中一处实现困难恰好说明了
问题——`air_quality` 在 store 锁内被同步调用，而 transfer 机制需要同一把锁才能推进，
只能把计量逻辑复制一份绕开。

## 备选方案

1. **新增内建工具 + RPC 方法**（首版，已回退）
   - 优点：调用面最短，一次 RPC 拿到结果。
   - 否决理由：核心文件改动面大；与既有 transfer 机制的锁模型冲突，导致计量逻辑被复制；
     测试必须联外网或大量打桩。
2. **声明式 Skill：DAG 的 tool 节点绑定 `builtin.network.request`，用 `$ref` 串起两次请求**（采纳）
   - 零产品代码改动；权限、per-service 白名单、字节/次数预算、路径禁则全部沿用 `network.request`。
   - 查询形状写在 JSON 里，换供应商只改配置，不重新发布代码。
   - 代价：表达力受 DAG 限制；多跳请求串行执行，中间没有模型判断。
3. **MCP 服务器**
   - 零平台改动，适合已有外部 MCP 服务的场景。
   - 留作后续选项：本仓库没有可用的空气质 MCP 服务，为一个示例引入外部进程依赖不划算。

## 决定

采用方案 2。空气质量能力由 `examples/chat_demo/workflow-air-quality.json` 与两个服务配置 JSON
表达，平台侧不改代码。
