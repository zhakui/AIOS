# 车辆系统组件适配层与统一 SDK（设计定稿，DDS-067..077）

状态：需求与设计已评审，正式需求编号已映射；**P1 契约层、P2 Provider 核心、
P3 控制面/能力投影与 P4 流式通道/外部 Provider 已实现**，P5 起尚未开始。
本文件定义接口、边界、验收与任务计划；
实际范围以第 0.2/0.3/0.4 节为准。

决策依据：现有源码复核（不使用既有文档作为事实来源）+ 2026-10-26 范围确认。

已确认的四项范围：

1. Map 按推荐：路线、POI、正/逆地理编码；不做瓦片渲染、不做 turn-by-turn UI。
2. Camera/Audio 按备选：首期就定义实时流式通道与背压协议，不只做静态采集。
3. OS 顺序按推荐：Linux → Android → QNX（OEM gateway 契约）→ macOS/Windows 仅开发/模拟。
4. SDK 按推荐：Python 完整；C/Rust/Java 同批生成或强校验，四语言一致性作为验收条件。

附加需求：**系统硬件能力必须同时可被 Agent 和 Workflow 使用**。本设计通过
“能力投影（capability projection）”实现：有界、可审计的硬件操作进入平台工具表，
Workflow 继续使用声明式 DAG 的 `tool` 节点，不引入 `eval`、任意 Python 或新的执行模型。

## 0. 设计评审记录（2026-10-26）

### 0.1 评审结论

设计通过，进入 P1 契约层。评审发现并修正了五处会导致后续返工的问题：

1. **P1 范围收敛为“契约 + 惰性权限/资源 + 测试”**。原 P1 同时写入 catalog/IDL 与
   `hal` 包，会造成“可发现但无路由/无 SDK surface”的悬空方法，也会让分层测试在
   组件尚未实现时被迫放行空包。`hal` 属 P2；catalog/router/stream 属 P3。
2. **能力表必须显式区分有界与流式**。Agent/Workflow 只投影 `bounded=true` 且
   `stream=false` 的操作；订阅、player/recorder、Camera stream 只对应用 SDK 开放。
   该不变式由 `validate_operations` 与契约测试双重锁定，避免隐藏长连接钉住 run。
3. **权限不能复制信号表**。`vehicle.read/write/subscribe/unsubscribe` 的静态权限为
   空元组，继续由 `vehicle.py::SIGNAL_PERMISSIONS` 按信号域解析；否则新表会与既有
   路由分叉。
4. **帧权限与语义权限分租约**。`camera.frame.read` + `camera.frame` 独立于
   `camera.semantic.read` + `camera.semantic`，拍照/流式不得因分析授权而可达。
5. **信封禁止夹带内容**。reading 的 `data` 只允许有界 JSON（≤256 KiB）；媒体以
   `{blob_id,mime,bytes,...}` 引用表达，不得内嵌 base64/原始字节。

正式指标以 `docs/requirements/software-requirements.md` 的 NFR-038..044 为准；
本文件 3.2 的目标值已与之对齐。

### 0.2 P1 实际范围（已实现）

- `aios/infra/hardware/{contracts,types,capabilities,errors}.py`
- `aios/infra/manifest.py`：8 个新权限与 `camera.frame` 资源（仅声明，无路由）
- `contracts/app-manifest.schema.json`：权限 enum 同步
- `tests/test_hardware_contracts.py`：契约、信封、能力表不变式

未做且明确留给后续：catalog 方法、IDL、`hal` 包、Provider、router、stream 端点、
Agent 工具、SDK 门面。因此 P1 不改变任何现有 RPC 行为，也不产生悬空可发现方法。

### 0.3 P2 实际范围（已实现）

- `aios/hal/config.py`：严格 profile 校验、文件/环境加载、模拟双重开关
- `aios/hal/registry.py`：组件注册、按名称/OS/arch 选择；真实优先、模拟默认不选
- `aios/hal/health.py`：每 Provider 熔断（closed/open/half_open、冷却与探测）
- `aios/hal/manager.py`：解析、deadline、错误映射、健康/能力描述、关闭
- `aios/simulator/providers.py`：七个组件的参考 Provider；P2 时 Camera/Audio 只给
  元数据，P4 起提供明确标记 `simulated` 的合成 JPEG/PNG/NV12、Opus/PCM16 帧
- `Core`：构造 manager，注册注入/模拟 Provider，保持 `core.vehicle` 与既有 RPC 行为；
  `--simulate-hardware`、`--hardware-config`/`AIOS_HARDWARE_CONFIG`
- `tests/test_hal.py`：29 项

外部 Provider 进程协议与真正取消属 P4；`hardware.capabilities`/`hardware.health`
RPC 属 P3。P2 先提供 `HardwareManager.describe()/health()`，避免在无路由时暴露 catalog
方法。超时的 Python Provider 调用无法杀死，worker 为 daemon 线程，调用方 deadline 仍
生效；这一点在接外部进程前是诚实的边界。

### 0.4 P3 实际范围（已实现）

- `aios/infra/catalog.py`：新增 `hardware.capabilities`、`vehicle.write`、
  `camera.capture`、`audio.capture`、`audio.play_media`、`gnss.get`、
  `map.route/search/geocode/reverse_geocode`、`motion.snapshot`、`network.link`；
  `hardware.health` 保持 `hardware.*` 名称但登记为 operator-only。
- `aios/infra/idl.py`：为坐标、目的地、地址、样本数等新增输入 schema；不再为
  `vehicle.write.value` 声明错误的字符串类型。
- `aios/control/router/hardware.py`：Provider 调用、reading 校验、模拟标记一致性、
  按 grants/lease 过滤的能力发现、GNSS/Map/Motion 的有界路由。
- `aios/control/router/vehicle.py`：白名单写入、前景要求、信号权限、值域、
  每应用每信号 1 秒限速、Provider 回值确认与 `vehicle.write` 事件。
- `aios/control/router/sensing.py`：相机/麦克风有界采集与媒体播放；继续使用既有
  lease + 车辆准入；采集要求前台。
- `aios/control/router/network.py`：`network.link` 使用 `network.link.read`，
  与受管 HTTP 代理的 `network.request` 分离。
- `aios/agent/tools/registry.py`：上述有界操作进入 `PLATFORM_TOOLS`/`BUILTIN_SCHEMAS`；
  `vehicle.write` 在 `prepare` 时按信号表动态校验；Workflow 注册时静态校验
  `builtin.*` 引用。
- 权限别名：`RESOURCE_ALIASES` 允许 `audio.record`/`audio.play` 取得共享的
  `audio.input`/`audio.output` 租约，同时保留 `system.contracts` 的首个规范权限。
- 媒体 blob：`media.put` 增加压缩音频 MIME（mpeg/mp4/aac/ogg/opus/flac，仍拒绝
  原始 PCM/WAV），使 `audio.play_media` 与 HAL ASR 的 `media_id` 路径可用；
  `ai.generate` 仍只接受 `image/*`，不会把音频标成 `image_url` 发给模型。
- SDK surface：C/Rust/Java 已声明新增方法；`tests/test_sdk_surface.py` 将
  `OPERATOR_ONLY` 纳入排除，`hardware.health` 不进入应用 SDK。
- `tests/test_hardware_routes.py`：21 项，覆盖目录/能力表一致、grant 过滤、
  operator-only 健康、reading 校验、输入边界、采集/播放租约、写入保护、
  Provider 确认、Agent 工具与 Workflow 静态引用。

P3 当时只开放有界的一次性操作；`camera.stream.*`、`audio.player.*`、
`audio.recorder.*`、`gnss.subscribe`、`motion.subscribe`、
`network.link.subscribe` 已在能力表声明但没有 catalog 路由。这些缺口由 P4 补齐，
见第 0.5 节。

### 0.5 P4 实际范围（已实现）

- `aios/control/streams.py`：流注册表、不可猜测的 `stream.<32 hex>` ID（app/user 绑定）、
  每应用 2 条/全局 8 条配额、有界队列（camera 2 帧/8 MiB，audio 25 帧/256 KiB）、
  `drop_oldest`/`drop_newest`/`disconnect`、gap 聚合、每秒 stats、租约追踪
  （presence/generation/deadline）、应用前台/存活检查、车辆准入复查。
- Camera：`camera.stream.start/stop`；租约 `camera.frame`；仅前台；默认上限 30 s；
  Provider `open_stream/read_frame/close_stream`；断开消费者即停流。
- Audio recorder：`audio.recorder.start/stop`；租约 `audio.input`；PCM16/Opus，
  8–48 kHz、1–2 声道，默认上限 60 s；显式 `retain=true` 只持久化 Opus 为媒体 blob，
  原始 PCM 拒绝落盘。
- Audio player：`audio.player.open/play/pause/stop/seek/volume/close`；租约
  `audio.output`；`media`/`upload` 源；`network` 源明确返回 `NOT_SUPPORTED`；
  上传方向经 `/v1/hardware/stream` 的 uplink；每次控制都复查租约。
- 订阅：`gnss.subscribe/unsubscribe`、`motion.subscribe/unsubscribe`、
  `network.link.subscribe/unsubscribe`；默认间隔 1000 ms（motion 100 ms），
  默认上限 300 s；只检查权限，不占独占租约。
- HTTP：`POST /v1/hardware/stream`，`application/x-aios-frames` + chunked；
  下行在发送 200 前完成认证/权限/租约/前台/准入校验；上行首块为 JSON 元数据，
  后续块为一帧或多帧前缀；只接受 `frame`/`end`。
- 外部 Provider：`aios/hal/protocol.py` 的 `ExternalProviderClient`；stdio
  长度前缀 JSON、`hello`/`capabilities` 握手、协议版本校验、deadline 到点杀进程、
  崩溃检测、指数退避且有上界的重启、`AIOS_*`/`OPENAI_*`/凭据/代理变量清洗。
- 投影：P4 方法进入 catalog、IDL、Python/C/Rust/Java surface；流式/长生命周期方法
  仍不进入 `PLATFORM_TOOLS`，Agent/Workflow 继续只使用有界操作。
- 测试：`tests/test_hardware_stream.py`（19 项）覆盖帧序、首帧 stats、慢消费者
  gap、租约到期/后台终止、超限帧、跨应用 ID、重复消费者、HTTP 鉴权、recorder
  retention/PCM 拒绝、player 控制与上传、订阅、SDK 消费与 Agent 排除；
  `tests/test_external_provider.py`（9 项）覆盖握手、环境清洗、错误映射、超时杀进程、
  崩溃重启、重启预算与协议版本。

P4 不新增数据库表/列，流状态只在内存；进程被杀后所有流消失，应用需重新获取租约。
外部 Provider 目前只实现 stdio 传输；Unix socket/vsock 与 fd 传递留给平台 Provider
部署阶段。

---

---

## 1. 目标与非目标

### 1.1 目标

- 为车辆信号、Camera、Audio player/recorder、GNSS、Map、G-sensor、NetworkLink
  定义统一的组件契约、结果信封、错误模型和能力描述。
- 同一套 Core 可在 Linux、Android、QNX 上通过不同 Provider 运行；Provider 可以是
  进程内 Python 参考实现，也可以是外部 C/C++/Java/Kotlin/QNX 进程。
- 应用只通过权限门控的 RPC/SDK 访问组件，不能接触设备节点、驱动或 Provider 端点。
- 现有 `vehicle.*`、`audio.recognize/speak`、`camera.analyze`、`network.*` 保持兼容。
- 所有有界硬件能力都能被 Agent 工具和 Workflow DAG 节点使用；流式能力只开放给应用 SDK。
- 生产环境绝不静默回退到模拟器；模拟结果始终带 `simulated` 标记。

### 1.2 非目标

- 不实现地图瓦片渲染、地图数据授权或完整导航 UI。
- 不把原始高频音视频塞进 JSON-RPC 或 Run checkpoint。
- 不让应用或 Agent 直接构造 CAN/UDS 帧、访问设备路径或绕过平台权限。
- 不在本批实现容器级隔离；Provider 进程隔离沿用现有进程/系统服务边界。
- 不在本批引入新的 Workflow 执行模型；仍是声明式 DAG + 白名单方法。

---

## 2. 基于源码的现状与差距

| 组件 | 已有 | 缺口 |
|---|---|---|
| 车辆信号 | `VehicleAdapter`、8 个信号、`vehicle.read/subscribe/climate.submit`、点火/电量/热安全门（`aios/infra/vehicle.py`、`aios/control/router/vehicle.py`） | 只有构造函数注入；无通用执行器写入；无 Provider 发现；无外部 HAL 进程 |
| Camera | `camera.analyze`、`camera.semantic` 租约、停车门（`aios/control/router/sensing.py`） | 无拍照/帧采集/实时流；真实视觉引擎只能运行时注册 |
| Audio | `audio.recognize/speak`（ASR/TTS）、`audio.input/output` 租约 | 无媒体播放、录制、音量、音频区；无 Player/Recorder |
| GNSS | 仅 `vehicle.location.latitude/longitude` 信号 | 无 fix、精度、航向、海拔、卫星数、时间、独立订阅 |
| Map | 只有死权限 `navigation.route.request`（`aios/infra/manifest.py`） | 无方法、Provider、SDK |
| G-sensor | 无 | 无加速度/陀螺仪/冲击事件；现有订阅 500ms 轮询不适合高频数据 |
| Net | `network.status/request/get/cancel/forget` 受管 HTTP 出口代理（`aios/services/network/network.py`） | 无 Wi-Fi/蜂窝/以太网链路状态、信号强度、计量属性 |
| 跨平台 | `Supervisor` 的 `disabled/development/systemd`、Android ADB Host、QNX deploy JSON | 无统一 OS/SoC 识别、Provider 配置、版本协商、健康检查、重启/熔断 |
| SDK | C/Rust/Java 部分声明；Python 只有通用 `call` | Python 无硬件门面；三套手写 SDK 靠文本测试；Rust `Media` 重复声明不可编译 |

关键约束：

- `control` 是授权与准入的唯一位置；`hal` 不判断权限。
- `agent` 不能直接 import 服务或 HAL；通过平台工具/RPC 访问。
- Workflow 只允许声明式 DAG + 白名单工具，不允许 `eval` 或任意 Python。
- 生产默认 `UnavailableVehicle` 的行为必须保留；显式启用 simulator 才模拟。

---

## 3. 需求

### 3.1 功能需求

本设计使用 `HAL-FR-*` 作为设计期编号；正式映射见第 3.4 节（SYS-048..054、
SFR-046..056、NFR-038..044）。

| 编号 | 需求 | 验收要点 |
|---|---|---|
| HAL-FR-01 | 统一组件契约：Vehicle、Camera、Audio、GNSS、Map、Motion、NetworkLink | 每个组件有 Protocol、能力描述、结果信封、错误码 |
| HAL-FR-02 | Provider 注册、平台选择与配置 | 一个平台 profile 按 OS/SoC 选择 Provider；未配置时显式 unavailable |
| HAL-FR-03 | 车辆信号读写与订阅 | 保留现有方法；新增白名单化 `vehicle.write`，范围校验、命令归属、确认回执 |
| HAL-FR-04 | Camera 采集与实时流 | `camera.capture` 返回 blob 引用；`camera.analyze` 保留；`camera.stream.*` 提供有背压的帧流 |
| HAL-FR-05 | Audio 播放、录制与实时流 | Player/Recorder 生命周期、格式、音量；录制流与播放流有背压 |
| HAL-FR-06 | GNSS | fix、精度、航向、海拔、卫星数、时间戳；支持 `gnss.get` 与订阅 |
| HAL-FR-07 | Map | 路线、POI、正/逆地理编码；路线返回摘要 + 几何 blob 引用 |
| HAL-FR-08 | G-sensor/IMU | 有界快照（窗口 + 最大样本）和高层事件（冲击/急加速/急刹/翻转） |
| HAL-FR-09 | NetworkLink | 链路类型、在线状态、计量属性、信号强度；与现有 HTTP 代理分离 |
| HAL-FR-10 | 统一结果信封 | `component/provider/timestamp/source/sequence/quality/simulated` |
| HAL-FR-11 | 订阅、回压与限频 | 最小间隔、合并策略、环形缓冲、`dropped` 计数；无限队列禁止 |
| HAL-FR-12 | 权限、租约与安全门 | 组件/操作级授权；Camera/Mic 租约；点火、停车、低电、热安全门继续生效 |
| HAL-FR-13 | Provider 故障隔离 | 超时/崩溃/协议不匹配不拖垮 Core；健康、熔断、退避重启 |
| HAL-FR-14 | 实时流协议 | 帧头、序号、时间戳、gap/end/error 控制帧；背压与丢弃可观测 |
| HAL-FR-15 | Agent 能力投影 | 有界硬件操作成为 `builtin.*` 工具；按 grants 和 Agent 定义可见；写操作显式授权 |
| HAL-FR-16 | Workflow 能力投影 | 有界硬件操作可作为声明式 DAG 的 `tool` 节点；权限逐次复查 |
| HAL-FR-17 | 统一 SDK | Python/C/Rust/Java 方法一致；含流式客户端；生成或强校验 |
| HAL-FR-18 | 兼容与模拟 | 现有 RPC/字段/测试保持；simulator 是参考 Provider；生产不静默模拟 |

### 3.2 非功能需求

| 编号 | 要求 | 建议目标 |
|---|---|---|
| HAL-NFR-01 | 控制面延迟 | 车辆信号读取 p95 ≤ 50ms；安全检查 p99 ≤ 100ms；Camera 拍照 ≤ 500ms |
| HAL-NFR-02 | 流延迟 | Camera 端到端 p95 ≤ 150ms（不含曝光）；Audio 端到端 p95 ≤ 100ms |
| HAL-NFR-03 | 流吞吐 | 单 Camera 流默认 ≤ 30fps / 8Mbps；单 Audio 流默认 ≤ 48kHz / 256kbps |
| HAL-NFR-04 | 背压 | 队列有界；慢消费者丢帧并上报 `gap/dropped`，不阻塞 Provider、不无限增长内存 |
| HAL-NFR-05 | 新鲜度 | GNSS fix ≤ 1s；安全门读取超过 TTL 视为 stale 并 fail closed |
| HAL-NFR-06 | 故障检测 | Provider 故障检测 ≤ 2s；指数退避重启；组件级降级不阻断其他组件 |
| HAL-NFR-07 | 安全 | 应用无设备路径；Provider 最小权限；配置/凭据只来自运营商环境 |
| HAL-NFR-08 | 隐私 | Camera/Mic 需前台或显式后台授权；租约 TTL；默认不持久化原始音视频 |
| HAL-NFR-09 | 可移植性 | Linux、Android、QNX 同一协议；macOS/Windows 仅开发/模拟 |
| HAL-NFR-10 | 可观测性 | `hardware` trace；每组件延迟/错误/丢弃/重启计数 |
| HAL-NFR-11 | 版本化 | Provider 协议版本 + 组件能力版本；不兼容时报 `PROTOCOL_MISMATCH` |
| HAL-NFR-12 | 资源边界 | 最大帧、最大窗口、最大时长、最大并发流；Provider 受 CPU/内存/句柄限制 |

### 3.3 约束

- `aios/hal` 只依赖 `aios/infra`；不得 import `control/agent/services`。
- `control` 继续独占权限、租约、车辆准入、隐私和审计。
- `agent`/`services` 不直接 import `hal`；通过 `platform`/RPC/工具表访问。
- 新增顶层包 `hal` 必须登记到 `tests/test_layering.py`。
- 首期不新增数据库表；Provider 健康、订阅和环形缓冲放内存/现有 `meta`/配置。
  若必须持久化，单独迁移并说明。
- 流式原始帧不进入 Run checkpoint、事件表或模型上下文。

### 3.4 正式需求与设计编号映射

| 设计编号 | 正式需求 | 内容 | 架构落点 |
|---|---|---|---|
| DDS-067 | SYS-048、SFR-046、NFR-043 | 组件契约、reading 信封、媒体引用、能力表 | `aios/infra/hardware` |
| DDS-068 | SYS-048、SFR-047、NFR-041 | Provider 注册、配置选择、外部进程协议、故障隔离 | `aios/hal`（P2） |
| DDS-069 | SYS-049、SFR-048、NFR-038 | 车辆信号读写、执行器白名单、确认回执 | `infra/vehicle`、`control/router/vehicle` |
| DDS-070 | SYS-050、SFR-049、NFR-039/040 | Camera capture/analyze/stream 与背压 | `control/router/hardware`、`interface/stream` |
| DDS-071 | SYS-050、SFR-050、NFR-039/040 | Audio player/recorder/ASR/TTS 与流 | `control/router/hardware`、`interface/stream` |
| DDS-072 | SYS-051、SFR-051、NFR-038 | GNSS fix/精度/订阅 | `aios/hal` + router |
| DDS-073 | SYS-051、SFR-052 | Map route/search/geocode | `aios/hal` + router |
| DDS-074 | SYS-051、SFR-053 | Motion 有界快照与高层事件 | `aios/hal` + router |
| DDS-075 | SYS-051、SFR-054 | NetworkLink 链路状态 | `aios/hal` + router |
| DDS-076 | SYS-053、SFR-055、NFR-043 | Agent/Workflow 能力投影 | `agent/tools/registry`、DAG `tool` 节点 |
| DDS-077 | SYS-054、SFR-056、NFR-043/044 | 四语言 SDK 与流客户端 | `aios/sdk`、`sdk/{c,rust,java}` |

安全、隐私与兼容要求另由 SYS-052、NFR-042、NFR-044 覆盖，贯穿 DDS-067..077。

---

## 4. 架构

### 4.1 分层

```text
L4  SDK: Python / C / Rust / Java
      client.hardware / vehicle / camera / audio / gnss / map / motion / network
                │ JSON-RPC + 二进制流
L3  interface + control
      interface/http.py, interface/stream.py（复用现有流模块，不新建 hardware_stream.py）
      control/router/{vehicle,sensing,gnss,map,motion,network,hardware}.py
      认证、权限、租约、车辆准入、隐私、限频、事件可见性
                │ 统一组件契约
L2  aios/hal
      registry / provider manager / config / external protocol / health / circuit breaker
                │
      ┌─────────┴──────────┐
      │ 内置 Provider       │ 外部 Provider Host
      │ simulator / dev     │ Linux / Android / QNX
      └─────────┬──────────┘
                │
L0/L1  aios/infra/hardware/{types,contracts,capabilities,errors}.py
       aios/infra/{vehicle,manifest,catalog,states}.py
       aios/simulator/ 参考实现（L3，Core 注入）
```

### 4.2 新增模块

```text
aios/infra/hardware/
  types.py          Reading, GnssFix, MotionSample, MediaRef, Capability
  contracts.py      VehicleBus, Camera, AudioIo, Gnss, MapProvider, MotionSensor, NetworkLink
  capabilities.py   组件/操作描述、曝光标记、限制、OS/provider 元数据
  errors.py         COMPONENT_UNAVAILABLE / PROVIDER_TIMEOUT / STALE_DATA / ...

aios/hal/            P2 已实现 config/registry/health/manager；P4 增加 protocol.py
  config.py         --hardware-config / AIOS_HARDWARE_CONFIG 解析与白名单
  registry.py       component -> provider 注册与选择
  manager.py        解析、deadline、健康/能力描述、关闭
  health.py         熔断、冷却探测、计数
  protocol.py       P4：外部 Provider 客户端（长度前缀帧、版本协商、取消）

aios/control/router/  P3 已实现（P4 扩展流式与 player/recorder）
  hardware.py       hardware.capabilities/health；gnss.get；map.*；motion.snapshot
  vehicle.py        扩展 vehicle.write（白名单/权限/前景/限速/回值确认）
  sensing.py        扩展 camera.capture / audio.capture / audio.play_media
  network.py        扩展 network.link（与受管 HTTP 代理权限分离）

aios/interface/
  stream.py         P4：/v1/hardware/stream 二进制帧通道（复用现有流模块）

aios/simulator/
  providers.py      P2 已实现参考 Provider：车辆、camera、audio、gnss、map、motion、network
```

`simulator` 保持 L3，不并入 `hal`；`Core` 构造它并作为 Provider 注入，避免
`hal → simulator` 的上行依赖。真实 Provider 在 `aios/hal/providers/` 或外部进程。

### 4.3 Provider 模型

Python 侧组件协议（结构性 Protocol）：

```python
class Gnss(Protocol):
    name: str
    def capabilities(self): ...
    def get_fix(self): ...
    def subscribe(self, filter): ...
    def unsubscribe(self, subscription_id): ...

class Camera(Protocol):
    name: str
    def capabilities(self): ...
    def capture(self, options): ...
    def analyze(self, options): ...
    def open_stream(self, options): ...
    def read_frame(self, handle, timeout_ms): ...
    def close_stream(self, handle): ...
```

外部 Provider 协议（进程间，P4 已实现）：

```text
hello            {protocol:1, client, api_version} -> {protocol:1, provider, pid, ...}
capabilities     -> [component capability descriptors]
read/write/subscribe/unsubscribe
capture/analyze/open_stream/read_frame/close_stream
open_player/play/pause/stop/seek/set_volume/write_player/close_player
open_recorder/read_chunk/close_recorder
transcribe/synthesize/play_media
get_fix/route/search/geocode/reverse_geocode/snapshot/status
read_subscription
shutdown         graceful stop
```

- 控制帧：4 字节大端长度 + JSON；单帧上限 16 MiB。二进制字段以
  `payload_base64`/`pcm_base64` 传输，客户端解码后转成 `payload`/`pcm` 字节。
- 传输：当前实现为标准输入/输出（`aios/hal/protocol.py`）。Unix domain socket、
  vsock/hypervisor IPC、named pipe 与 fd 传递留给平台部署阶段；控制帧格式不变。
- 每次调用有 deadline；到点即杀死 Provider 进程（真正的取消），不是放弃线程。
  崩溃/EOF 映射为 `COMPONENT_UNAVAILABLE`；重启按指数退避且受 `max_restarts` 限制。
- 进程环境经白名单清洗：不继承 `AIOS_*`、`OPENAI_*`、`ANTHROPIC_*`、代理变量、
  凭据目录及含 TOKEN/SECRET/PASSWORD/API_KEY 等标记的变量。
- 版本不匹配：`PROTOCOL_MISMATCH`，进程被终止，组件标记 unavailable，Core 继续运行。

### 4.4 能力描述

```json
{
  "component": "gnss",
  "provider": "android_gnss",
  "protocol": 1,
  "os": "android",
  "operations": ["get", "subscribe"],
  "limits": {"max_rate_hz": 10, "max_accuracy_m": 50},
  "exposure": {"agent": ["get"], "workflow": ["get"], "stream": ["subscribe"]},
  "simulated": false
}
```

- 应用只能看到自己 grants 允许的组件/操作（复用 `capabilities.list` 过滤）。
- Agent/Workflow 只看到 `exposure.agent/workflow` 中的有界操作。
- `stream` 只对 SDK/应用开放，不进入 Agent/Workflow 工具表。

### 4.5 结果信封

```json
{
  "component": "vehicle",
  "provider": "qnx_vehicle_gateway",
  "timestamp_ms": 1760000000000,
  "monotonic_ms": 123456,
  "sequence": 42,
  "quality": "valid",
  "simulated": false,
  "source": "vehicle_bus",
  "data": {"signal": "vehicle.state.speed_kph", "value": 42.0, "unit": "km/h"}
}
```

- 现有车辆结果继续包含 `signal/value/timestamp/quality/adapter`；新字段只做加法。
- `quality = valid | degraded | stale | simulated | unavailable`。
- `MediaRef = {blob_id, mime, bytes, width?, height?, duration_ms?}`。
- 大结果不内联：Camera 帧、Audio 录制、Map 几何使用 `blob_id`，通过现有 `media.get`
  或 artifact 读取。

### 4.6 OS/Provider 矩阵

| OS | 定位 | 建议 Provider | 说明 |
|---|---|---|---|
| Linux/systemd | 生产 Tier 1 | 厂商 HAL/总线 SDK；V4L2、ALSA、gpsd/IIO、rtnetlink/NetworkManager | 首个真实 Provider |
| Android guest/native | 生产 Tier 1 | CarPropertyManager、Camera2、AudioRecord/AudioTrack、LocationManager、SensorManager、ConnectivityManager | Java/Kotlin 或 native Host，经本地 IPC |
| QNX | 生产 Tier 2，OEM 提供 | QNX gateway Provider | 平台只实现客户端契约和一致性测试；车辆/摄像头/音频/GNSS/IMU 由 OEM 负责 |
| macOS | 开发/模拟 | simulator；可选 AVFoundation 开发 Provider | 不作为生产 |
| Windows | 开发/模拟 | simulator | 不作为生产 |

### 4.7 配置

```json
{
  "protocol": 1,
  "profile": "sa8255-qnx-android14",
  "os": "android",
  "components": {
    "vehicle": {"provider": "external", "transport": "unix:/run/aios/vehicle.sock", "timeout_ms": 200},
    "camera": {"provider": "android_camera", "transport": "unix:/run/aios/camera.sock", "timeout_ms": 1000},
    "audio": {"provider": "android_audio", "transport": "unix:/run/aios/audio.sock"},
    "gnss": {"provider": "android_gnss"},
    "map": {"provider": "cloud_map", "endpoint": "network:maps"},
    "motion": {"provider": "android_sensor"},
    "network": {"provider": "android_connectivity"}
  },
  "fallback": {"allow_simulator": false}
}
```

- CLI `--hardware-config <path>` / `AIOS_HARDWARE_CONFIG`（P2 已实现）；开发可用
  `--simulate-hardware`。
- Provider 发现：运营商配置 + `importlib.metadata` entry point 白名单（entry point
  属后续阶段）；app manifest 不能指定 Provider。
- 生产默认 unavailable；`allow_simulator` 仅在开发/测试配置中为 true；显式
  `--simulate-hardware` 与配置的 allow_simulator 是“或”关系，不会被生产 profile 覆盖。
- Provider 进程使用专用用户/权限、环境清洗、systemd/Android init/QNX 资源限制。

---

## 5. 实时流式通道

Camera/Audio 首期即实现流式协议，不采用“只返回 blob”的方案。

### 5.1 控制面

| 方法 | 作用 |
|---|---|
| `camera.stream.start {lease_id, format, max_fps, max_bitrate}` | 返回 `stream_id`、编码、分辨率、过期时间 |
| `camera.stream.stop {stream_id}` | 结束流并释放 Provider handle |
| `audio.recorder.start {lease_id, format, sample_rate, channels, max_duration_ms}` | 返回 `stream_id`、格式 |
| `audio.recorder.stop {stream_id}` | 结束录制，返回 `blob_id`（显式落盘时） |
| `audio.player.open {lease_id, source}` | `source` 只能是 media blob、允许的 network service 或上传流 |
| `audio.player.play/pause/stop/seek/volume` | 播放控制 |
| `audio.player.close {player_id}` | 释放 |
| `stream.stats {stream_id}` | delivered/dropped/bytes/latency |

流本身通过 `POST /v1/hardware/stream`：

- 请求：`{stream_id, direction}` + `Authorization: Bearer`。
- 响应：`application/x-aios-frames`，chunked。
- 录制/Camera 是 `downlink`；应用上传播放数据是 `uplink`。
- 服务端在发送 200 前重新校验：token、权限、租约、前台/隐私、车辆准入。
- 流 ID 不可猜测，绑定 app/user/lease；Provider 端点不暴露给应用。

### 5.2 帧格式

```text
offset  size  field
0       4     magic "AIOS"
4       1     version
5       1     type: 1=frame, 2=gap, 3=stats, 4=end, 5=error
6       1     flags
7       1     header_len
8       4     sequence
12      8     timestamp_ms (provider monotonic mapped to wall clock)
20      4     payload_len
24      ...   JSON header (可选) + payload
```

- Camera payload：JPEG 或 NV12，协商决定；Audio：PCM16 / Opus。
- `gap` 携带 `{dropped, from_sequence, to_sequence}`；`stats` 每秒一次。
- `end` 携带最终 `blob_id`（录制）或原因；`error` 携带统一错误码。
- 单帧上限默认 8 MiB；超限拒绝并记录。

### 5.3 背压

- 每流有界队列：Camera 2 帧 / 8 MiB；Audio 25 帧 / 256 KiB。
- Provider 读取非阻塞；队列满时按策略处理：
  - `drop_oldest`（P4 默认）：丢旧帧，合并为 `gap`，不阻塞 Provider。
  - `drop_newest`：丢新帧，发 `gap`。
  - `disconnect`：把流结束为 `overflow`，终帧为 `error`（`STREAM_OVERFLOW`）。
- 下游 TCP 慢导致写入阻塞时，应用层队列按同一策略丢弃，绝不无限增长。
- `stream.stats` 和 trace 记录 `delivered/dropped/bytes/last_latency_ms/queue`；
  首帧是包含 `stream_id/kind/direction/format/mime/simulated` 的 `stats`。
- 流最大时长默认：Camera 30s、Audio 录制 60s、订阅 300s；租约到期、应用后台、
  策略变化立即终止。达到时长上限是正常 `end`，安全门终止是 `error`。
- 单帧上限 8 MiB；Provider 返回超限帧时以 `STREAM_OVERFLOW` 终止而非截断。

### 5.4 安全

- Camera/Mic 必须持有对应租约；仅前台或显式后台授权。
- 行车中 Camera 流、后台 Camera/Mic 由现有 `VehicleRouter.admit` 扩展拒绝。
- 原始流默认不落盘；录制 `stop` 只有在显式 `retain=true` 时才生成 blob。
- 流开始/结束/丢弃计入审计事件；Consumer 只能读取自己租约绑定的流。

---

## 6. 组件 API 与 Agent/Workflow 曝光

| 组件 | RPC | Agent 工具 | Workflow 节点 | 权限/租约 |
|---|---|---|---|---|
| 能力 | `hardware.capabilities`、`hardware.health` | 只读能力摘要 | 否 | 按 grants 过滤；health 仅管理员 |
| Vehicle | 现有 `vehicle.read/subscribe/unsubscribe/climate.submit/command.get/vss_map`；新增 `vehicle.write` | `read` 是；`write` 需显式允许 | 是（写节点需显式工具） | 现有 `vehicle.*.read/write`；`write` 白名单 + 确认 |
| Camera | `camera.capture`、`camera.analyze`、`camera.stream.*` | `capture/analyze` 是；`stream.*` 否 | `capture/analyze` 是 | `camera.frame.read`、`camera.semantic.read`；`camera.frame`/`camera.semantic` 租约 |
| Audio | `audio.player.*`、`audio.recorder.*`、`audio.recognize/speak`；有界 `audio.capture`、`audio.play_media` | `speak/recognize/capture/play_media` 是；长生命周期 player/recorder 否 | 同上，仅有界操作 | `audio.play`、`audio.record`、`audio.speech.*`；复用 `audio.input/output` 租约 |
| GNSS | `gnss.get`、`gnss.subscribe/unsubscribe` | `get` 是；订阅否 | `get` 是 | `gnss.read`；共享读取 |
| Map | `map.route`、`map.search`、`map.geocode`、`map.reverse_geocode` | 是 | 是 | `map.read`/`map.route`；请求配额 |
| Motion | `motion.snapshot`、`motion.subscribe/unsubscribe` | `snapshot` 是；订阅否 | `snapshot` 是 | `motion.read`；窗口/样本上限 |
| Network | 现有 `network.*`；新增 `network.link`、`network.link.subscribe` | `status/request/link` 是；订阅否 | 是 | `network.request`、`network.link.read` |

流式订阅（`subscribe`/`stream.*`）只对应用 SDK 开放；Agent/Workflow 使用有界
`get/capture/snapshot/route` 或有界 `audio.capture`，避免把长连接塞进 Run。

---

## 7. 权限、租约与安全门

### 7.1 权限扩展

新增建议：

```text
gnss.read
map.read
map.route
motion.read
network.link.read
audio.play
audio.record
camera.frame.read
vehicle.<domain>.write   # 按现有 vehicle 域扩展，而非一个总写权限
```

保留全部现有权限；不把旧权限重命名。`contracts/app-manifest.schema.json` 与
`aios/infra/manifest.py` 的权限枚举必须同步，契约测试兜底。

### 7.2 租约

| 资源 | 容量 | 用途 |
|---|---|---|
| `camera.semantic` | 现有 2 | 现有语义分析 |
| `camera.frame` | 建议 1 | 拍照/实时 Camera 流 |
| `audio.input` | 现有 1 | Mic / 录制 |
| `audio.output` | 现有 1 | Speaker / 播放 |
| `gnss.fix` | 共享，无租约 | 只读 GNSS |
| `motion.stream` | 共享，无租约 | 只读 Motion |
| `map.route` | 配额，无独占租约 | 路线/POI 请求 |

共享只读组件用权限 + 限频/配额，不引入无意义的独占租约。

### 7.3 安全门

- 新租约仍走 `VehicleRouter.admit`：点火关闭、Camera 行车、低电量后台、SoC 热阈值。
- 新增：Camera/Mic 前台限制、后台显式授权、租约 TTL、隐私审计。
- 车辆执行器：归一化白名单、范围校验、命令归属、确认回执、限频；不暴露原始 CAN/UDS。
- 传感器数据进入 Agent 上下文时标记为不可信外部数据，不作为指令。
- Provider 进程：专用用户、环境清洗、rlimit/systemd/Android/QNX 限制、崩溃隔离。

---

## 8. Agent 与 Workflow 能力投影

这是附加需求的核心设计。

### 8.1 单一事实源

每个组件操作在能力描述里声明曝光方式：

```json
{
  "operation": "gnss.get",
  "side_effect": "read",
  "bounded": true,
  "exposure": {"agent": true, "workflow": true, "stream": false},
  "tool": {
    "name": "builtin.gnss.get",
    "timeout_ms": 5000,
    "input_schema": {"type": "object", "properties": {}, "additionalProperties": false}
  }
}
```

由该描述生成：

- RPC catalog 条目（`aios/infra/catalog.py`）
- `PLATFORM_TOOLS` / `BUILTIN_SCHEMAS`（Agent/Workflow 共用）
- Python/C/Rust/Java SDK 方法
- 权限/租约检查表
- 契约测试断言

避免“RPC 有、Agent 工具没有、Workflow 不能用”的三份手写表漂移。

### 8.2 Agent

- 有界读操作：`vehicle.read`、`gnss.get`、`camera.capture`、`camera.analyze`、
  `audio.recognize`、`audio.capture`、`motion.snapshot`、`map.route/search/geocode`、
  `network.link/status/request`。
- 写操作：`vehicle.write`、`audio.play_media`、`audio.speak` 标记 `side_effect=write`；
  默认不出现在 Agent 可用工具中，除非 Agent 定义显式列出并持有权限。
- 流式操作（`camera.stream.*`、`audio.player.*` 长生命周期、`gnss.subscribe`、
  `motion.subscribe`）不进入 Agent 工具表；Agent 使用有界快照/采集。
- `camera.capture`/`audio.capture` 返回 `MediaRef`；`camera.analyze`/`audio.recognize`
  接受可选 `blob_id`，让 Agent 能在一次采集后做语义分析，而不把 base64 塞进上下文。
- 工具结果走现有 result spill；大块内容不进入模型消息。
- 能力摘要（可用组件、是否模拟、质量）可作为平台元数据注入 setup context；
  传感器读数本身始终是 untrusted data。
- 所有工具调用仍经过现有 `tool.invoke` + 组件权限双重检查；Agent 不能扩大授权。

### 8.3 Workflow

- 继续使用声明式 DAG 的 `tool` 节点：
  ```json
  {"id": "fix", "kind": "tool",
   "params": {"tool_id": "builtin.gnss.get", "arguments": {}}}
  ```
- 有界读写硬件操作自动成为可绑定的 `builtin.*` 工具；不需要新节点类型，也不允许
  任意 Python/eval。
- 写节点默认 `max_attempts=1`，不自动重试；需要补偿时使用现有 `compensation`
  机制显式声明。
- 流式操作不进入 DAG；需要窗口数据时使用 `motion.snapshot`、`audio.capture`、
  `camera.capture`。
- 权限逐节点复查：`workflow.execute` 之外，调用子工具时仍检查组件权限/租约；
  不因为 Workflow 被授权就继承所有硬件权限。
- 注册/编译期对可静态解析的 `builtin.*` 工具做存在性和曝光校验；用户自定义
  Callable 仍按运行时授权解析。
- 大结果（Map 几何、Camera/Audio blob）使用现有节点输出溢出和 artifact 引用。

### 8.4 验收

- 一个 Agent 能读取 GNSS、车辆信号、Motion 快照、NetworkLink；写操作未授权时不可见/被拒。
- 一个声明式 Workflow 能按 `vehicle.read → gnss.get → map.route` 执行，权限逐次检查。
- 同一组件方法只在一处声明，RPC/Tool/Workflow/SDK 自动一致。
- 流式方法不出现在 Agent/Workflow 工具表。
- Agent/Workflow 不能通过参数指定 Provider、设备路径、租约外资源或原始 CAN 帧。

---

## 9. SDK 统一

### 9.1 Python

```python
client.hardware.capabilities()
client.vehicle.read("vehicle.state.speed_kph")
client.gnss.get()
client.motion.snapshot(window_ms=2000, max_samples=50)
client.camera.capture(format="jpeg")
client.map.route(destination={"lat": 31.2, "lon": 121.5})

with client.camera.stream(format="jpeg", max_fps=15) as stream:
    for frame in stream:
        ...

with client.audio.recorder(format="pcm16") as rec:
    for chunk in rec:
        ...
```

- 新增 `client.vehicle/audio/camera/gnss/map/motion/network/hardware`。
- 通用结果 `Reading/Result` 至少含 `quality/timestamp/simulated/provider`。
- 流式 API 隐藏 HTTP 帧细节，暴露迭代器 + 背压统计。

### 9.2 C/Rust/Java

- 从 catalog + 组件能力描述生成或强校验，不再依赖手工漂移。
- 流式 SDK 提供帧回调/迭代器和 `gap/stats` 回调。
- 修复现有 Rust `Media` 重复声明、Java accessor 缺口、C header 与 catalog 不一致。
- `tests/test_sdk_surface.py` 扩展为：目录方法覆盖、组件能力覆盖、四语言编译检查。

---

## 10. 兼容与迁移

- 现有方法名、返回字段、错误码保持；新增字段可选。
- `vehicle.location.*` 保留；GNSS 是新增独立组件，首期不做隐式改写。
- `audio.recognize/speak`、`camera.analyze`、`network.*` 保持。
- `Perception` 变成新 Provider 模型的兼容包装；`VehicleAdapter` 继续可用。
- 现有 simulator 作为参考 Provider；`--simulate-vehicle` 行为不变。
- 生产默认 unavailable；只有显式 `allow_simulator` 才模拟。
- 首期不新增数据库表；健康/订阅/流状态在内存，配置在文件/现有 `meta`。
- 新增 `aios/hal` 后更新分层测试；`agent/services` 不得 import `hal`。

---

## 11. 可观测性与运维

- Trace 类别：`hardware`，事件包含 component、operation、provider、latency、status、
  `simulated`、`dropped`。
- 指标：调用总数/错误数/延迟分位、Provider 重启次数、队列深度、丢帧数、流数量。
- `system.support` 增加按组件的 `provider/status/simulated/os`。
- 管理员方法 `hardware.health` 返回 Provider 状态、最后错误、版本、队列深度。
- Provider 失败在 trace 中带明确错误码，不把底层异常文本直接暴露给应用。

---

## 12. 测试与验收

### 12.1 测试层次

| 层次 | 内容 |
|---|---|
| 契约测试 | 每个 Provider 对同一套组件契约；simulator 作为参考实现 |
| 单元测试 | 能力描述、错误映射、权限、租约、结果信封、超时 |
| 集成测试 | RPC + 权限 + 租约 + 准入 + SDK |
| 流测试 | 帧顺序、gap、背压、慢消费者、租约到期、断开重连、最大帧/时长 |
| Agent/Workflow | 工具可见性、写权限、DAG 节点、结果溢出、流方法不可用 |
| 故障注入 | Provider 崩溃、超时、协议不匹配、队列满、传感器 stale |
| 跨平台 | Linux 真实 Provider；Android Provider；QNX gateway 契约；macOS 模拟 |
| SDK | 四语言方法一致性、编译、流客户端 |

### 12.2 验收标准

- 现有全量测试保持通过；新增契约/流/Agent/Workflow 测试通过。
- 无权限/无租约时不可访问；跨应用流 ID 不可复用；租约到期流立即终止。
- 慢消费者下内存有界，`gap`/`dropped` 可观测，Provider 不被阻塞。
- 同一能力在 RPC、Agent 工具、Workflow、四语言 SDK 中方法一致。
- 生产未配置 Provider 时显式 unavailable，不静默模拟。
- Linux 真实 Provider 完成端到端；Android/QNX 完成契约或实机验证。

---

## 13. 任务计划

估算按 2 名熟悉该代码库的工程师，不含 OEM Provider 交付等待。

| 阶段 | 工作 | 交付物 | 出口标准 | 估算 |
|---|---|---|---|---|
| P0 范围冻结 | 本设计评审；确认 Map 提供方、真实流格式、Android/QNX 接入方式 | 本文件 + 验收矩阵 | 评审通过 | 3 天 |
| P1 契约层 | `infra/hardware` 类型/协议/能力/错误；manifest 权限与资源仅声明；契约测试。**不含 catalog/IDL/路由/`hal`** | 契约模块 + 契约测试 | 不改变现有行为；schema parity 通过；不产生悬空方法 | 1 周（已完成） |
| P2 Provider 核心 | `hal` 注册表、配置、生命周期、健康/熔断；simulator 参考 Provider；Core 注入；`hal` 分层登记 | simulator Provider + `HardwareManager.describe()`（RPC 投影留给 P3） | 旧全量测试绿；Provider 契约测试绿；分层测试覆盖 `hal` | 2 周（已完成） |
| P3 控制面与能力投影 | 车辆/相机/音频/GNSS/Map/Motion/NetworkLink 路由；权限/租约/准入；Agent 工具与 Workflow `tool` 节点投影 | RPC + 工具表 + 示例 Agent/Workflow | 权限、租约、写保护、DAG 用硬件工具通过 | 2.5 周（已完成） |
| P4 流式通道与外部 Provider | `/v1/hardware/stream` 帧协议、背压、流生命周期；外部 Provider 协议、版本协商、进程监督 | 流服务 + 外部 Host 客户端 | 帧/gap/背压/租约/进程崩溃测试通过 | 2.5 周（已完成） |
| P5 SDK 统一 | Python 门面与流客户端；C/Rust/Java 生成或强校验；修复现有漂移 | 四语言 SDK + parity/编译测试 | 方法全覆盖；流客户端可用；四语言编译 | 1.5 周 |
| P6 平台 Provider | Linux 首个真实 Provider；Android Provider；QNX gateway 契约/stub；macOS 开发模拟 | OS Provider/接入说明 | Linux 端到端；Android/QNX 契约验证 | 3 周 |
| P7 加固验收 | 性能、隐私、故障注入、可观测、文档/traceability、全量回归 | 验证记录 + 运维手册 | 全量测试/smoke/延迟预算通过 | 1.5 周 |

里程碑：

- **M1**：契约冻结，权限/租约/能力表确定。
- **M2**：simulator Provider 完整，绑定操作在 RPC/Agent/Workflow/SDK 一致。
- **M3**：Camera/Audio 流式通道通过背压与安全验收。
- **M4**：四语言 SDK 一致并可编译。
- **M5**：Linux 真实 Provider 通过；Android/QNX 完成契约接入。

总计约 14–15 人周，不含厂商 SDK 等待与 QNX 实机联调。

---

## 14. 风险

| 风险 | 影响 | 缓解 |
|---|---|---|
| 实时流内存/带宽失控 | OOM、卡顿 | 有界队列、最大帧/码率/时长、丢帧 + gap、Provider 不阻塞 |
| Map 供应商/授权差异 | 跨平台行为不一致 | 首期只定义 route/search/geocode 契约；Provider 适配，不内建地图数据 |
| Android/QNX Provider 不可得 | 跨平台延期 | P1 先冻结协议；QNX 由 OEM 实现，平台提供一致性测试 |
| Provider 崩溃/阻塞 | 核心不可用 | 外部进程、deadline、熔断、退避重启、组件级降级 |
| Agent/Workflow 写操作误用 | 车辆安全/权限扩大 | 默认只读；写工具显式允许；side_effect=write；不自动重试；补偿显式 |
| 传感器内容提示注入 | Agent 被误导 | 标记 untrusted data；不作为指令；工具结果不改变策略 |
| SDK 继续漂移 | 多语言能力不一致 | 单一能力源生成/强校验；四语言编译进 CI |
| 生产静默模拟 | 虚假安全信号 | 默认 unavailable；simulator 显式启用；结果带 `simulated` |
| 权限模型扩张回归 | 旧应用失败 | 保留旧权限/方法；新权限只用于新增能力；契约测试兜底 |
| 分层破坏 | 架构退化 | `hal` 只依赖 `infra`；`control` 独占授权；分层测试锁定 |

---

## 15. 外部依赖与待确认

1. Map 首期由哪个 Provider 提供（本地离线 / 云端 / OEM SDK），以及配额和缓存策略。
2. Android Provider 的承载方式：Java/Kotlin 服务 + 本地 IPC，还是 native Host；
   Core 自身如何随 Android 部署（现有脚本 vs 后续打包）。
3. QNX gateway 的 IPC 形式和 OEM 交付时间。
4. Camera/Audio 首期编码：JPEG/NV12、PCM16/Opus 的取舍；由 OEM 能力协商决定。
5. 真实 Linux Provider 的首个车辆总线来源（厂商 SDK / CAN / D-Bus / 文件接口）。

以上不影响契约与阶段 1–3；进入 P6 前必须确定。

---

## 16. 下一步

1. ~~评审本文件与第 15 节的外部依赖。~~ 已于 2026-10-26 完成，见第 0 节。
2. ~~将 `HAL-FR/HAL-NFR` 映射为正式 SYS/SFR/NFR，补 ARC-030 与 traceability。~~
   已完成：SYS-048..054、SFR-046..056、NFR-038..044、ARC-030。
3. ~~进入 P1（契约层）先加契约和测试，不改行为。~~ 已完成；P1 出口条件见第 0.2 节。
4. ~~P2：`aios/hal` 注册表、配置选择、simulator 参考 Provider 与 Core 注入。~~
   已完成；边界见第 0.3 节。
5. ~~P3：catalog/IDL、`hardware.capabilities/health` RPC、组件路由与
   Agent/Workflow 投影。~~ 已完成；边界见第 0.4 节。
6. ~~P4：`/v1/hardware/stream` 帧协议与背压、流生命周期、player/recorder
   句柄、订阅，以及外部 Provider 进程协议与真正取消。~~ 已完成；边界见第 0.5 节。
7. 下一步是 P5：把 Python SDK 门面/流客户端补齐，并把 C/Rust/Java 声明与
   catalog 的强校验升级为可编译的 parity 测试。进入 P6 前仍需冻结第 15 节
   的外部依赖答案；每个阶段保持全量回归。
