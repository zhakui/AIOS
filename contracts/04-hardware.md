# 硬件适配契约（v1 扩展草案）

> 0.2 更新：Core 已支持注入包含 `name`、`SIGNAL_PERMISSIONS` 和标准 read/command 方法的适配器，策略读取不再依赖模拟器 `.values`。车辆真实接入仍待 OEM。
> 已确认目标与 Android Guest 实机结果见 [SA8255 集成说明](../deploy/sa8255-android14.md)。

## 已实现边界

- `aios.adapters.VehicleAdapter`：read(signal)、submit_climate(temperature)、command(id)。
- `aios.models.ModelBackend`：name、generate(prompt, max_tokens, timeout)。
- `SimulatedVehicle` 提供开发环境信号及人工命令确认，**默认不启用**。
- `OpenAICompatibleBackend` 调用 `/v1/chat/completions`，适合 llama.cpp、vLLM 或厂商兼容服务。
  URL、模型 ID、密钥由平台管理员配置，应用无法通过请求修改。
- **无适配器即无车辆**：不注入适配器且未传 `simulate_vehicle=True` 时，Core 使用
  `UnavailableVehicle`，`vehicle.read` / `vehicle.climate.submit` / `vehicle.command.get`
  一律返回 `VEHICLE_UNAVAILABLE`，提示原因与开启方式。
- **依赖车况的安全门不降级**：行车中禁用摄像头、低电量禁用后台任务等准入判定需要真实车速与电量
  读数；无车况时该判定**失败**而非假定"已停驶"。
- 信号词汇与每个信号所需的权限仍是平台契约（`SIGNAL_PERMISSIONS`），与是否有适配器无关，
  因此管理员可以在接入适配器之前授予权限域。
- CLI 启动时用 `aios --home .aios serve --simulate-vehicle` 显式开启模拟器；
  接入真实车辆时注入自定义适配器。

## 待硬件供应商实现的描述与生命周期

设备能力描述须包含 `device_id, vendor, model, adapter_version, api_versions, resources`，
以及可用数据格式、带宽、并发数、内存预算、实际 SLA、时间源和故障状态。
生命周期建议为 probe -> ready -> degraded/offline -> recover；状态必须可观测。

### 车辆

1. 映射平台 signal 到 OEM/COVESA VSS 语义，明确单位、精度、范围和更新频率。
2. 读值附采样时间、质量 valid/stale/unavailable、源适配器版本。
3. 提交命令必须得到唯一 command ID；区分 received/accepted/applied/failed/unknown。
4. 超时不能直接推断未执行；重试前查询车辆状态和去重上下文。
5. CAN/SOME-IP/DDS 等连接由受信车辆服务持有，应用只获得被授权的语义接口。
6. 运动控制不属于本 API；受保护域的授权、实时性和故障隔离独立设计。

### 媒体

- 明确设备所属服务，Android 桥不得另行绕过 Linux 媒体资源代理打开相同设备。
- 每个共享缓冲区包含大小、格式、planes/strides、时间戳/时钟域、sequence、同步 fence。
- 导出 FD 的权限与资源租约关联；撤销和用户切换时停止交付并回收 buffer。
- 媒体帧不进入任务事件日志，不以 JSON/base64 传输高带宽原始流。

### 算力与模型

- 模型描述应声明格式、digest、输入输出 schema、算子集、精度/量化、运行时版本和内存上界。
- 后端须说明取消粒度、抢占支持、并发限制、队列延迟和硬件计量能力。
- 模型服务控制模型实例共享；后端支持不足时返回降级等级或拒绝，不伪造实时承诺。
- 当前 HTTP 模型后端不加载模型包，也不管理 GPU/NPU 显存；加载与设备调度由外部模型服务器负责。

## 适配验证要求

真实板卡验收至少包含：启动和重启恢复、设备丢失、超时、命令重复、时钟跳变、
热限制、并发资源耗尽、租约撤销后不再交付数据、用户切换后不可访问旧缓存。
仓库测试验证控制面语义；BSP、驱动、HAL 数据面和实车测试需要指定目标硬件后补充。

## 0.4 增补：信号语义映射与热域

- 信号词汇增加 `vehicle.thermal.soc_celsius`（grant `vehicle.state.read`）；热门禁
  （默认 70°C，管理员可配置）拒绝新的推理与摄像头租约，已有租约由既有 enforce 回收。
- 平台 signal 到 COVESA VSS 4.x 的映射见 `infra/vehicle.py::VSS_REGISTRY`，
  `vehicle.vss_map` 方法报告该表；OEM 适配器可声明自己的映射覆盖。
- 音频设备与 `VehicleAdapter` 同构：`AudioAdapter`（transcribe/synthesize）由 Core 注入，
  未注入时读值 `quality=="simulated"` 自报；适配器异常 `AUDIO_BACKEND_FAILED`。
