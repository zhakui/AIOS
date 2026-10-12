# AIOS 0.3 实施与覆盖变化

基于 [0.2 实施记录](implementation-0.2.md) 按 P0 → P3 推进 AI Runtime 平台化：
独立 Memory、Knowledge/RAG、Tool Registry、Skill、Agent Harness、MCP、Multi-Agent、DAG 工作流与统一 Run。
后续实机验证通过 Android 14 Guest 的独立服务 SDK 调用；Rust/C/C++ SDK 完成本机构建与冒烟验证。

## 新增能力

| 模块 | 0.3 实现 | 当前边界 |
|---|---|---|
| 安装实例 | application_id 与 installation_id 分离；同应用多用户/多实例独立数据域；卸载墓碑防止 ID 复用 | 单机单设备 device_id='local'，多设备实例需进一步接入安装目录服务 |
| Session | active/suspended/closed/expired 状态机、attach/detach、compact 摘要（带来源引用与失效红线）、fork、TTL/idle 过期、单 turn 并发 | 座位/设备仍为绑定元数据；多模态会话待媒体数据面 |
| 统一 Run | queued/running/waiting/waiting_event/compensating/paused + 终态；父子预算（模型/token/工具/子运行/超时/状态字节）、公平调度与老化、幂等、检查点、resume/replay/trace/artifacts | 模型任务与工作流仍是两套底层实现（task_* 表与 runs 表），通过统一视图暴露 |
| Memory | 独立服务：remember/get/query/share/forget；revision 冲突保护、TTL、来源引用校验（源删除后引用不可读）、会话作用域记忆随会话关闭清理 | 记忆提取返回候选不自动提交；无语义向量记忆 |
| Knowledge | 独立集合/文档：文本/Markdown/HTML/DOCX/PDF 解析（PDF 在资源受限子进程）、分块、revision、共享、删除联动 | 扫描件需 OCR 适配器；仅应用/共享集合作用域 |
| RAG | BM25 + 可选余弦向量混合召回、精确短语重排、C1 引用标签校验（禁止编造引用）、require_citations | 无神经重排器；citation 只校验标签存在性，不证明语义蕴含 |
| Tool Registry | 内建 builtin.*（RPC 绑定）与注册工具；input/output JSON Schema 校验、副作用标记、注册资产不可变 | 原生进程工具暂不开放；写操作 pause 后不可恢复（INDETERMINATE_SIDE_EFFECT） |
| Skill | 注册资产：prompt 型（instructions）与 workflow 型；作为 Agent 可用能力或直接 skill.execute | 无在线技能市场；测试评估为确定性断言 |
| Agent Harness | instructions + 声明式工具/技能/知识/记忆组装；模型 tool_calls 循环（≤8 步）、上下文/状态字节预算、来源引用随步骤记录、输出 schema 校验 | 依赖后端 agent_step（OpenAI 工具调用或 fixture）；无长时自主规划 |
| MCP | stdio + Streamable HTTP 客户端：initialize/协商、服务端请求处理（roots/ping）、工具/资源/提示发现、工具导入与调用、按安装实例隔离连接、凭据代理、结果预算 | 远程 POST 模式；不支持 SSE-only 服务器推送通道；MCP Server 侧未实现 |
| Multi-Agent | Team 资产：角色 DAG（agent 子运行）、依赖执行、supervisor 汇总、team.send/messages（服务器端角色绑定）、父预算与取消传播 | 角色间消息是广播记录，非点对点加密；无跨进程 Agent 沙箱 |
| DAG Workflow | nodes + depends_on 并行调度、when 条件（eq/ne/all/any/not）、有限重试、显式 compensation（逆序工具调用）、wait 节点 + run.signal | 补偿覆盖 DAG 失败路径；任务中途崩溃重放语义见契约 |
| Evaluation | evaluation.run：对 Agent 的确定性断言（contains/not_contains/output_schema），录制重放（只读，不重复副作用） | 无模型裁判（LLM-as-judge） |

## SDK 独立服务接口

四个语言的 SDK 都把 Memory、Knowledge/RAG、Tool、Skill、Agent、Team、Workflow、Session、Run、MCP、Context、Evaluation 作为**独立可调用的平台服务**暴露，不要求经过 Agent：

- **Python**：`aios.sdk_services` 提供 `client.memory/knowledge/rag/tools/skills/agents/teams/workflows/sessions/runs/mcp/context/evaluation`，Run 对象支持 wait/result/cancel/pause/resume/events。
- **Android Java**：`io.aios.sdk.PlatformServices`，`AiosClient` 增加 13 个服务访问器；原始 JSON envelope 返回，调用方用 JSONObject 解析。
- **Rust**：`aios_sdk::services` 提供借用式服务句柄与 `Run`（get/cancel/pause/resume/events/wait）。
- **C**：`sdk/c/include/aios_services.h` 为每个服务方法生成 inline 封装；**C++**：`aios_services.hpp` 提供 RAII 风格 Memory/Knowledge/RAG/ToolRegistry/Skills/Runs 类。
- Android Demo APK（versionCode 2）在 SA8255/QNX + Android 14 设备上真实调用 Memory、Knowledge、RAG、Tool Registry、Skill、Session 全部通过。

## 实机与构建验证

- `io.aios.demo` v2：Android 14 (API 34) / arm64-v8a 实机安装、启动、SDK 调用七项独立服务、停止。
- Rust SDK：`cargo build --release` 通过（Rust 1.98.1 GNU toolchain + Zig cc + zig dlltool + MinGW ld 组合）。
- C/C++ 示例：zig cc/c++ 直接编译并通过真实 HTTP 调用读取车辆模拟信号。
- `python -m tools.smoke --native --java` 全链路通过；`tools.managed_smoke` 通过；`tools.android_device_smoke --upgrade` 通过。
- 71 项单元/集成测试通过，覆盖安装实例隔离、Session 状态机、Run 恢复、Memory revision、RAG 失效、Tool 注册、Agent 工具循环、DAG 补偿、Team、MCP stdio/HTTP 协议等。

## 仍未完成（不能计为已交付）

- OEM Vehicle HAL / QNX 网关真实车辆数据；当前 vehicle 数据仍标记 simulated。
- 真实音频/摄像头媒体数据面、NPU 模型装载、多模态会话输入。
- AIOS 作为 MCP Server 暴露能力；LLM-as-judge 评测；神经重排；多设备安装目录。
- 生产 Binder 特权桥、量产 OTA、系统镜像签名与回滚。
- ARM64 Android 目标的 Rust/C/C++ SDK 交叉编译与真机加载验证。
- 远端 CI 全部作业首次通过记录。

0.3 是“平台服务与 SDK 完整可用”的版本，不是量产车载 OS 完成版。
