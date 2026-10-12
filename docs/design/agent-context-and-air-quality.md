# 详细设计

每条 DDS 对应一个可编码单元，五项齐全，路径相对仓库根。本次变更**不新增平台代码**，
两条 DDS 描述的是声明式资产与其运行路径。

---

### DDS-001 详细设计：`workflow-air-quality.json`（空气质量查询 Workflow）
- **实现**：ARC-001
- **文件 / 符号**：`examples/chat_demo/workflow-air-quality.json`
- **输入**：`{"city": string}`（`input_schema` 要求，缺失即 `SCHEMA_MISMATCH`）
- **输出**：`{city, admin1, country, latitude, longitude, pm2_5, european_aqi, us_aqi, units}`
- **处理步骤**：
  1. 节点 `locate`（`kind: tool`）调用 `builtin.network.request`，`service=geocode`，
     `path` 由 `$concat` 拼出：`?name=` + `$ref input.city` + `&count=1&language=zh&format=json`
  2. 节点 `measure`（`kind: tool`，`depends_on: [locate]`）再次调用 `builtin.network.request`，
     `service=air-quality`，`path` 由 `$concat` 拼出，坐标取 `$ref steps.locate.json.results.0.latitude`
     与 `...longitude`，经 `$json` 序列化进字符串
  3. `output` 用 `$ref` 指向 `steps.measure.json.current.*` 与 `steps.locate.json.results.0.*`
  4. 执行器把 `tool` 节点结果写入 `outputs`，`services/steps/tool.py::_structured_body`
     在响应体是 JSON 时附加 `json` 键，因此第 2、3 步的 `$ref` 可导航
- **异常与边界**：
  | 情形 | 行为 | 错误码 |
  |---|---|---|
  | 缺 `city` | 提交时即拒，不消耗 run | `SCHEMA_MISMATCH` |
  | `geocode` 未在清单声明 | 节点执行失败，run failed | `PERMISSION_DENIED` |
  | `air-quality` 未配置 | 节点执行失败，run failed | `NOT_FOUND` |
  | 地名解析返回空 `results` | `results.0` 引用未解析，run failed | `INVALID_ARGUMENT` |
  | 服务超时 | transfer 上报，节点失败 | `DEADLINE_EXCEEDED` |
  | 非 2xx 响应 | 节点失败，计一次失败请求 | `NETWORK_ERROR` |
- **测试用例**：`tests/test_air_quality_workflow.py::test_city_resolves_and_returns_measurements`、
  `::test_coordinates_are_metered`（`test_both_hops_are_metered`）、
  `::test_undeclared_service_blocks_the_run`、`::test_missing_place_name_is_refused_by_the_schema`

### DDS-002 详细设计：demo 对 Skill / Agent 的注册与接线
- **实现**：ARC-001
- **文件 / 符号**：`examples/chat_demo/main.py::ensure_skill`、`::agent_version`、`::ensure_agent`、
  `examples/chat_demo/manifest.json`
- **输入**：`workflow-air-quality.json` 的内容；管理员已配置 `wttr` / `geocode` / `air-quality`
- **输出**：已注册的 Skill 资产 id、引用该 id 的 Agent 资产 id
- **处理步骤**：
  1. `ensure_skill` 读 JSON，以 `name` / `version` / `definition` 调 `skill.register`；幂等（已存在则返回现有 id）
  2. `agent_version(skills)` 把 skill id 纳入定义摘要，id 变化即换版本
  3. `ensure_agent(client, skills)` 以该版本注册 Agent，`skills=[skill_id]`
  4. Agent 执行时 `services/steps/agent.py` 把 Skill 解析为 `skill_<n>` 函数交给模型
- **异常与边界**：
  | 情形 | 行为 | 错误码 |
  |---|---|---|
  | Skill 文件缺失/非法 JSON | 启动即失败并打印路径 | `OSError` / `ValueError` |
  | 服务未配置 | Skill 仍注册成功，run 到节点才失败 | `NOT_FOUND` |
  | 缺 `skill.register` 授权 | 打印告警并继续（agent 无该 Skill） | `PERMISSION_DENIED` |
  | Skill 重复注册同版本 | 返回既有资产，不报冲突 | — |
- **测试用例**：`tests/test_air_quality_workflow.py::test_city_resolves_and_returns_measurements`（注册路径）
