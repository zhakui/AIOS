# SA8255 / QNX Hypervisor + Android 14 集成

## 已确认的平台

用户提供：Qualcomm SA8255、ARM64、QNX Hypervisor + Android 14，硬件已连接，可 ADB 接入。
实机只读探测确认：API 34、arm64-v8a、Automotive 特性、当前 Android 用户 0、user 构建，ADB shell UID 2000。
QNX 及 SoC 型号来自用户提供；未通过 Guest shell宣称验证 QNX 启动链或底层驱动。

`cmd car_service help` 被系统拒绝并返回“requires non-user build”。本次没有获取 root、改 SELinux、解锁或修改车辆控制域。

## 当前实际部署结构

```text
开发机：AIOS Core 0.2 / 签名发布 / 任务与资源服务
             │ ADB reverse + API v1
             ▼
QNX Hypervisor（OEM 管理）
  └─ Android 14 Guest
       ├─ PackageManager / ART：运行 io.aios.demo
       ├─ Android UID/应用私有目录：保存 Demo 连接凭证
       └─ Android/OEM HAL：继续拥有音频、显示、位置等硬件
```

这里复用已经存在的 Android Guest 来承载 APK，没有新增 Android 容器或替换现有系统镜像。
Core 尚未固化为 Guest 本地系统服务或独立 Linux Guest 服务。

## Demo 验收结果

- 包名 `io.aios.demo`，versionCode=1。
- 使用官方 Android 34 工具构建，通过 APK v2/v3 签名校验。
- 经过 AIOS Ed25519 包部署流程安装到现有设备。
- AIOS 启动 Activity；Demo 通过 Java SDK 查询 system.info、模拟电量、提交并查询生成任务。
- 返回 success=true，Android SDK=34，任务 succeeded。
- AIOS force-stop 后未检测到 Demo 进程。
- APK 保留安装；本次未卸载 Demo，也未改动其他座舱应用。
- 开发用反向端口在验证结束后清理；Core 已停止。

APK：`build/android-demo/package/demo.apk`。
持久化验收记录：`.aios/android-demo/device-verification.json`。
管理员与应用凭证位于 `.aios/android-demo/`，被 gitignore 排除，不应提交或放进 APK。

本次模型为 fixture，车辆为 simulator，UI 和返回值明确标记 simulated。
证明的是 **APK 生命周期 + SDK + Core + 任务接口链路**，不是实际车辆电量或 NPU 推理验收。

## APK 开发包

```json
{
  "app": {"id": "io.aios.demo", "version": "1.0.0", "api_version": "1"},
  "runtime": {
    "type": "android",
    "entrypoint": "demo.apk",
    "android": {"version_code": 1, "activity": ".MainActivity"}
  },
  "permissions": ["ai.generate", "vehicle.energy.read"],
  "resources": {},
  "lifecycle": {"background_allowed": false}
}
```

APK 本身需要 Android 签名；`.aiosapp` 另外由平台发布者签名。包名必须匹配 app.id。
不接管已经存在但未由此 AIOS 安装记录管理的包，避免覆盖座舱系统应用。
当前支持单 APK，不支持 split APK/APEX；APK 包仍受当前开发制品大小上限约束。

## 后续 OEM 集成输入

1. Vehicle HAL / QNX 网关的只读属性接口、单位、权限、信号更新和异常语义。
2. Android 平台签名/privapp 权限白名单，以及 Binder 系统桥的发布方式。
3. 音频焦点/多音区、摄像头或 EVS 的所属服务；当前设备 feature 列表不能证明第三方 Camera API 可读取车辆摄像头。
4. SA8255 推理后端、可用模型格式、NPU SDK/驱动与资源预算。
5. Core 的最终部署域及可信服务启动方式；不能把 Linux systemd unit 直接放进 Android/QNX 使用。
6. Android/QNX 版本更新、RollbackManager、镜像签名和 OTA 接口。

当前 ADB 适配是集成和验证通道。量产应由受信 Android 系统桥绑定调用 UID/包签名、托管凭证、统一资源访问，
而不是给第三方 APK 管理员凭证或开放 ADB。
