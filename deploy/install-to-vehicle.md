# 将 AIOS 安装到车机（SA8255 / QNX + Android 14）

本文给出三种安装路径。选择依据：是否拥有 OEM/Linux Guest 权限、车机是否有网络、是否允许在车机上安装第三方运行时。

## 实测前提（2026-09-24，fb353fd5）

| 项 | 实测结果 | 影响 |
|---|---|---|
| 系统 | Android 14 / API 34 / arm64-v8a / Automotive / **user + test-keys** | 可用，但 /system 默认只读 |
| ADB | 在线，**`adb root` 可用**（adbd 已 root） | 可 root 部署、改 data 分区 |
| root | **有**（uid=0，SELinux Permissive，`ro.debuggable=1`） | 可直接装运行时、起 Core |
| 车机网络 | 对外不可达，仅本地链路 | 车机不能联网；全部离线 adb push |
| 车机 Python | 系统无 Python | 需注入运行时（已验证） |
| 已装三方应用 | io.aios.demo（我方 Demo） | 无 Termux 等用户态环境 |

结论：**root 路径已端到端打通**（见路径 B′）；无 root 时仍可走 A 或旧路径 B（Termux，不推荐）。

---

## 路径 A：开发回路（已验证）

```text
开发机 AIOS Core ←─ ADB reverse ─→ Android Guest 上的 APK（io.aios.demo / 你的应用）
```

适合：功能联调、SDK/平台服务验收。已由 `tools/android_device_smoke.py` 完整验证。

```powershell
adb -s <serial> reverse tcp:9876 tcp:9876
python -m aios --home .aios/android-demo serve --android-serial <serial> --port 9876
# 另一终端：
python -m aios --home .aios/android-demo --endpoint http://127.0.0.1:9876 start io.aios.demo
```

优点：零改动、立刻可用。限制：依赖开发机在线；不是车机自包含部署。

## 路径 B′：车机 root 本地部署（**已端到端验证，推荐**）

在车机 root 下原生运行 Python + AIOS Core，**不安装 Termux APK**。仅借用离线打包的 aarch64 二进制。

完整说明与脚本：**`deploy/vehicle-native/README.md`**

一键安装（开发机）：

```powershell
powershell -ExecutionPolicy Bypass -File D:\owner\AIOS\deploy\vehicle-native\Install-VehicleNative.ps1 -Serial fb353fd5
```

已验证结果（`device-native-verification.json`）：

- `success=true`，`android_sdk=34`，`package=io.aios.demo`
- `task.state=succeeded`
- 平台服务全部 true：`memory/knowledge/rag/tool_registry/tool_invoke/skill/session`
- Core：`package_signing=Ed25519`，`android_apk_host=existing-guest-adb`
- Demo 循环地址：`http://127.0.0.1:8765`（无需 adb reverse）

要点：

1. 离线 rootfs（Termux Python 3.14 重定位）→ `/data/local/aios/usr`
2. NDK 交叉编译 `_cffi_backend.so` + cffi/pycparser → Ed25519 可用
3. 设备端 `adb` 垫片 → Core 以 AndroidHost 安装/启动 APK
4. root 直写 `/data/user/0/io.aios.demo/files/connection.json`（root adbd 下 `run-as` 不可用）
5. 幂等安装脚本 `install-core.sh` 已复跑通过

注意：

- 车机无外网，全部制品开发机准备后 `adb push`。
- Termux **APK 不会**装到车上；仅其预编译库被解包重定位。
- Core 当前 nohup 启动；开机持久化需 reboot + `adb remount` 后写 `init.rc`（见 vehicle-native/README）。

## 路径 B（旧）：Termux 用户态（不推荐）

在车机上用 Termux 用户态跑 Core（无 root 备选）。需 `adb install termux.apk` 并离线 `dpkg -i` 依赖，步骤见历史版本。开发时注意后台杀进程；量产不可用。优先改用 B′。

## 路径 C：量产部署（推荐，需 OEM）

```text
QNX Hypervisor（OEM 管理）
├─ Linux Guest（Yocto/AGL 或厂商 BSP）          ← AIOS Core 常驻域
│   ├─ aios-core.service（systemd，已提供模板）
│   ├─ 模型服务（llama.cpp / vLLM / QNN-HTP）
│   └─ VehicleAdapter → QNX 车辆网关
└─ Android 14 Guest                            ← 应用域（现有）
    ├─ AIOS 系统桥 APK（平台签名 privapp）：Binder UID/包签名 → installation
    └─ 第三方 APK（io.aios.demo 等，现有流程）
```

步骤（在 OEM 提供的 Linux Guest 上执行，需 root/系统镜像构建权限）：

```sh
sudo useradd --system --home /var/lib/aios --shell /usr/sbin/nologin aios
sudo install -d -o aios -g aios -m 0700 /var/lib/aios
sudo python3 -m venv /opt/aios/.venv
sudo /opt/aios/.venv/bin/pip install "/opt/aios[release]"
sudo -u aios /opt/aios/.venv/bin/aios --home /var/lib/aios init
sudo install -m 0644 /opt/aios/deploy/systemd/aios-core.service /etc/systemd/system/
sudo systemctl enable --now aios-core
```

量产还需（均需 OEM 输入，当前仓库未实现）：
- Guest 间虚拟以太网或 vsock，AIOS API 端点从 loopback 改为受控通道（TLS 或 unix socket + SO_PEERCRED）。
- Android 系统桥：platform 签名 privapp，把 Binder 调用方 UID/包签名映射为 AIOS installation，替代当前“应用内凭证文件”。
- VehicleAdapter 实现：对接 QNX 网关 / Vehicle HAL（当前 user 构建禁止 car_service shell 调试）。
- 系统镜像签名、A/B OTA、RollbackManager 集成。

## 凭证与数据

- 管理员 token：`.aios/*/admin.token`（init 生成，0600），不入镜像、不入 APK。
- 发布者密钥：`keygen` 产物，离线保存；车机只放公钥（trust）。
- 数据目录：Core 独占一个 home（SQLite WAL）；量产备份按 deploy/README.md 的升级/回退说明处理。

## 选择建议

| 场景 | 推荐路径 |
|---|---|
| 立即联调平台服务/SDK | A（已验证） |
| 希望车机自包含、可演示，但无 OEM 权限 | B（Termux 离线注入） |
| 目标量产 | C（Linux Guest + Android 系统桥 + QNX 网关） |
