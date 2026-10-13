# ADR-001 外部端点与路径模板由管理员配置，不写死在代码里

- **状态**：**作废**（2026-10-09）。被 ADR-004 替代。
- **作废原因**：本 ADR 为实现空气质量查询新增了内建工具 `builtin.air.quality`、RPC 方法
  `air.quality` 与 `path_template` 配置字段，并重构了 `services/network/network.py`。
  评审结论是改动面过大——一个领域查询不该改变五个核心文件；且实现上需要在 store 锁内
  同步等待外部 HTTP，与既有 transfer 机制冲突，只能把计量逻辑复制一份。
- **替代**：ADR-004。同样的问题改由「声明式 Skill / Workflow 组合
  `builtin.network.request`」解决，平台代码零改动。
  本文保留仅作为决策轨迹；其中的安全论证（外部服务必须由 `admin.network.configure` 注册）
  已由 `contracts/05` 的接入层一节承载。

## 背景

空气质量工具需要两个外部端点：地名解析（城市名 → 经纬度）与空气质量查询（经纬度 → PM2.5/AQI）。
现有 `admin.network.configure` 只接受 `base_url`、`credential_env`、`path_hint`，其中 `path_hint`
是**给人读**的一句示例，模型必须自己把它拼成 URL——这正是用户遇到的"模型猜路径"问题的根源。

## 备选方案

1. **把 open-meteo 的主机名与查询串写进代码**
   - 优点：实现最快，无需管理员配置。
   - 否决理由：违反 `contracts/05` 确立的"外部服务由 `admin.network.configure` 注册"原则；
     换供应商必须改代码并重新发布；测试只能打真实外网，无法离线复现。
2. **继续只提供人读 `path_hint`**
   - 优点：无需扩展配置 schema。
   - 否决理由：模型仍需临场拼路径，本次要消除的猜测来源原样保留；错误要到调用时才暴露。
3. **新增机器可读 `path_template`，端点仍走 `admin.network.configure`**（采纳）
   - 占位符由平台替换并做 URL 编码，主机名/路径逃逸被既有禁则挡住。
   - 代码不含任何供应商契约；测试用本地桩服务即可覆盖全流程。
   - 代价：管理员需为两个服务各配一条模板；未配置时工具明确失败。

## 决定

采用方案 3。`path_template` 是可选字段，缺失时工具以 `NOT_SUPPORTED` 失败并给出配置示例，
不静默退化为"猜测"或"空成功"。
