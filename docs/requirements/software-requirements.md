# 软件需求

每条软件需求必须声明 `来源`，且来源必须是已登记的 `SYS-###`。

---

### SFR-001 功能需求：agent 无需发现轮次即可完成联网查询
- **来源**：SYS-001
- **描述**：一个需要联网的领域查询（空气质量）被收敛为一次 Skill 调用；模型看到带输入 schema 的工具，
  不需要先调 `builtin.network.status` 发现路径形状，也不需要自行拼装查询串
- **接口**：`skill.register` / `skill.execute`；声明式 DAG（`examples/chat_demo/workflow-air-quality.json`）
- **验收要点**：一次空气质量查询的 agent 运行中，模型轮次为 2（调用 + 回答），工具调用为 2 次网络请求，
  且不含 `builtin.network.status`
- **异常处理**：服务未声明/未配置时在 DAG 内失败并给出可读原因，不新增平台方法

### SFR-002 功能需求：空气质量查询 Skill
- **来源**：SYS-002
- **描述**：平台提供用声明式 DAG 表达的空气质查询 Skill：输入城市名，平台侧完成「地名 → 坐标 → 测量值」
- **接口**：`skill.register` / `skill.execute`；管理员配置 `admin.network.configure`
- **验收要点**：
  - 输入 `{"city":"Chengdu"}` 返回含 `pm2_5` 与 AQI 字段的数值结果
  - 第二次请求的路径由第一次请求的解析结果拼出，模型不接触坐标换算
  - 地名无法解析时报错，不返回臆测数值
- **异常处理**：见 NFR-002、NFR-003

### NFR-001 非功能需求：不得为扩展新增平台方法
- **来源**：SYS-001
- **类别**：可维护性
- **量化指标**：本次变更对 `aios/` 下产品代码的净修改为 0 行行为变更；
  除 `foundation/catalog.py` 一行数据（补登已路由的 `network.status`）外无其他改动
- **测量方式**：`git status` / 与基线逐文件比对

### NFR-002 非功能需求：Skill 不得放宽权限
- **来源**：SYS-002
- **类别**：安全
- **量化指标**：Skill 只用到 `skill.run`、`workflow.execute`、`tool.invoke`、`network.request`；
  两个服务必须都在调用方 manifest 的 `network.services` 中，越权即报错，实测 2 类越权用例全部拒绝
- **测量方式**：`tests/test_air_quality_workflow.py::test_undeclared_service_blocks_the_run`

### NFR-003 非功能需求：单次调用的外部请求数有上界
- **来源**：SYS-002
- **类别**：可靠性
- **量化指标**：一次 Skill 调用最多 2 次外部请求（1 次解析 + 1 次查询），且两次都计入
  `network.request` 的次数与字节预算
- **测量方式**：`tests/test_air_quality_workflow.py::test_both_requests_are_metered`

### NFR-004 非功能需求：消除发现轮次后应答延迟下降
- **来源**：SYS-001
- **类别**：性能
- **量化指标**：同一提示下 agent 模型轮次由 3 降至 2；实测 P95 由 8.5s 降至 5.5s 量级（下降约 35%）
- **测量方式**：`.scratch/e2e.py`：模型轮次 2、工具调用 2 次网络请求、无 `network.status`

### NFR-005 非功能需求：不依赖代码内置供应商
- **来源**：SYS-002
- **类别**：可维护性
- **量化指标**：Skill 定义中不含主机名与凭证，端点全部来自 `admin.network.configure`；
  换供应商只改两个服务配置 JSON
- **测量方式**：`tests/test_air_quality_workflow.py` 以本地桩服务跑通全流程

---

## 反向覆盖检查

| SYS | 覆盖的 SFR/NFR |
| --- | --- |
| SYS-001 | SFR-001、NFR-001、NFR-004 |
| SYS-002 | SFR-002、NFR-002、NFR-003、NFR-005 |
