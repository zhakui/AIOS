# AIOS 0.2 实施与覆盖变化

基于 [0.1 审计](plan-coverage-audit.md) 按契约、应用闭环、AI/资源服务、发布更新的顺序推进。
后续用户明确了 SA8255 / ARM64 / QNX Hypervisor + Android 14 目标，并要求构建安装 Demo；已完成相应实机链路。

## 主要变化

| 0.1 缺口 | 0.2 实现及证据 | 当前边界 |
|---|---|---|
| 嵌套配额被忽略 | manifest.py 归一化和冲突检查；200 MiB 转为实际配额 | CPU/内存硬限制仅 systemd 宿主支持 |
| 未知策略静默接受 | 严格策略字段；扩展数据单独命名空间 | 不支持的执行能力明确拒绝 |
| 安装只注册清单 | 签名部署、代码目录、入口校验、真正启动进程 | 外部应用 install 注册方式仍保留 |
| 生命周期不控制进程 | supervisor + process_host + 退出回收 | 开发宿主不是强沙箱；Linux 隔离待目标验证 |
| 无包签名 | Ed25519 发布者、命名空间、撤销和启动前复验 | 信任根管理为单设备管理员模式 |
| 无应用升级回退 | active/previous 发布记录、版本/数据兼容检查、JSON 快照 | 不是系统 OTA；APK user-build 降级待 OEM |
| 无会话 | 持久化用户/应用私有多轮文本上下文、单 turn 并发 | 座位/设备为绑定元数据，无多模态会话 |
| 无流式输出 | OpenAI SSE 接入、task.delta、终态保护 | 控制面事件流，不是实时音视频流 |
| 无结构化校验 | 受限 JSON schema 方言与模型结果验证 | 不支持任意 Draft JSON Schema 特性 |
| 无嵌入/向量检索 | embeddings、异步索引、同模型余弦查询、源 hash 与删除失效 | fixture 向量无语义质量；无全文文档解析管线 |
| 无工作流检查点 | 持久化步骤、恢复、重试、暂停时间预算处理 | 仅白名单可重放工具；无任意副作用补偿 |
| exports 不注册 | 签名包注册 schema + workflow 导出 | 提供者须运行；未执行任意原生工具插件 |
| 无跨应用权限链 | 调用方/提供者/初始/当前权限交集、服务交集、深度限制 | 资源记在执行提供者域；无商业结算 |
| 无网络服务 | 服务白名单 GET、凭证代理、日响应预算、离线队列 | 非完整 Connectivity Manager；不统计全网载荷 |
| 车辆适配器固定 | 可注入 VehicleAdapter，不再依赖模拟器 values 作策略读取 | OEM 实现待提供，媒体仍模拟 |
| 无车辆信号订阅 | 按信号授权订阅和变更事件，撤权后过滤 | 当前采样轮询，不是 ECU 硬实时订阅 |
| 无 APK 宿主 | 复用 Android Guest 的安装/启动/停止/卸载、版本/包名校验 | ADB 开发通道；特权 Binder 资源桥未实现 |
| Android 只有桌面 Java 验证 | Demo APK 真正构建、签名，在目标 Android 14 设备调用 Core 成功 | Core 仍在开发机，HAL/NPU 不在本次验收内 |
| 无可观测计数 | admin.system.metrics | 无完整 tracing/车队运维控制台 |

## 已验证的闭环

1. Python 原有三示例及 Java HTTP 集成。
2. 签名包通过 HTTP 部署，实际启动 Python 子进程，跨应用能力调用后接模型任务，停止回收。
3. 工作流跨 Core 重启恢复，已完成步骤不重新执行。
4. 取消会话不污染历史、模型输出 schema 校验、流式事件及撤权过滤。
5. 网络白名单、路径限制、离线恢复、预算及重定向拒绝。
6. 发布者撤销、部署文件篡改检测、版本更新及私有 JSON 回退。
7. APK 宿主协议测试与真实 Android 14 Demo 安装、启动、SDK 调用、停止。

详细命令和证据见 [verification.md](verification.md)。

## 仍未完成，不能计为已交付

- Core 在 QNX/Android Guest 内的量产服务部署、OEM 启动和故障恢复集成。
- Vehicle HAL/QNX 域间网关与实际车辆读写；当前设备禁止 car_service shell 调试。
- 真实 ASR/TTS、唤醒、音频焦点、多音区、摄像头/EVS、DSP/ISP、受限媒体缓冲区与零拷贝数据面。
- NPU/GPU 模型装载、共享显存、抢占、优先级队列、热/功耗治理、自定义模型包与多模型路由。
- 多模态会话、完整 Agent 规划器、任意副作用补偿、授权共享记忆与文档解析。
- 每用户独立安装实例、统一物理磁盘预算、闪存寿命、真实断电/长期稳定性验证。
- 完整蜂窝/Wi-Fi/蓝牙连接管理及 Android UID 的强制全网预算。
- Binder/包签名资源桥、Android 与平台凭证的量产绑定、split APK/APEX 和 APK 数据回退。
- Console/Marketplace、分阶段车队发布、系统/模型 OTA、兼容窗口和多车型/芯片验证。
- Rust/C/C++ 工具链、目标 ARM64 ABI、Linux systemd 限制与 Gradle AAR 全量构建验证。

因此当前成果是 **具备真实 APK 验证的软件平台增量**，不是全部原规划或量产验收完成。
