# 验证记录

## P0–P2 当前验证（2026-10-09）

环境：Windows、Python 3.11、`jsonschema`、`pypdf`。项目已 `pip install -e .`
（未安装时托管进程子解释器无法 `import aios`，`tools.managed_smoke` 会失败）。
真实模型：`.aios/models.json` 指向 Volcengine Ark `glm-5.3`（真实推理，非模拟）。

### 自动化测试

- `python -m unittest discover -s tests`：**288 项全部通过**（skipped 数量随本地模型
  端点可达性在 1–3 之间浮动，无失败）。
- `python -m tools.smoke`：三个示例应用端到端通过。
- `python -m tools.managed_smoke`：签名打包、HTTP 部署、真实子进程、跨应用工作流、停止回收通过。
- 专项覆盖：
  | 能力 | 测试文件 | 项数 |
  |---|---|---|
  | P0 治理三件套（护栏/审批门/钩子） | `tests/test_governance.py` | 35 |
  | P1 显式推理工具 | `tests/test_reasoning_tools.py` | 8 |
  | P1 上下文压缩 | `tests/test_context_compaction.py` | 10 |
  | P1 调度器 | `tests/test_scheduler.py` | 16 |
  | P2 学习 | `tests/test_learning.py` | 15 |
  | P2 评测数据集与趋势（含 SDK 门面） | `tests/test_evaluation_trends.py` | 20 |
  | P2 网络预算/计量/离线队列 | `tests/test_network.py` | 15 |
  | P2 存储迁移 v3→v4 | `tests/test_migration.py` | 3 |

### 真实模型验证（P1）

- `python tools/verify_cloud_model.py --stream`：**PASS**，真实生成 2327ms、
  `simulated=False`、流式 2 chunk。
- `python tools/verify_live_p1.py`：**PASS**（退出码 0），逐项：
  | 检查 | 结果 |
  |---|---|
  | 真实模型发出 OpenAI 工具调用 | `tool_calls_observed=True` |
  | 推理笔记进入运行轨迹 | `reasoning_notes=1`，2 次模型调用 |
  | 终答非空 | True |
  | 会话压缩触发 | True |
  | 压缩后真实模型仍可回答 | `succeeded` |
  | 调度器触发实跑 | `schedule_fired=True`，运行 `succeeded` |

未配置可用端点时该工具以退出码 2 跳过（不冒充通过），真实失败退出码 1。

### 本轮修复的缺陷

**P1（由真实模型验证暴露）**

1. `aios/models/backends.py::stream_generate` **缺少空内容守卫**。非流式路径有
   `_require_content`，会把"推理模型烧完预算返回空内容"报成 `MODEL_NO_CONTENT`，
   但流式只消费 `delta.content`、丢弃 `delta.reasoning_content`，于是推理型模型
   的流式调用会**静默返回空串**，被 `ai_runtime` 当作一次成功回答交付。
   已补齐守卫（区分"只有推理"与"完全无内容"）并与���流式共用同一消息构造。
2. `tests/test_models.py` 实时流式用例对推理型模型断言 `text` 非空，属于**用例缺陷**
   （仓库既有 `test_reasoning_only_completion_reports_no_content` 已承认该情形合法）。

**P2（网络预算）**

3. `aios/services/mcp/gateway.py:226` 用**位置式** `INSERT INTO network_usage VALUES(?,?,?,?)`，
   隐式依赖表列数。`network_usage` 增加计数字段后 MCP 全部用例崩溃——
   这是被新需求暴露的既有隐患，已改为具名列并让 MCP 与 `network.request`
   共用同一请求计数（否则可绕道 MCP 规避上限）。
4. `network.request` / `ai.generate` 对**未知参数静默丢弃**。本代理仅 GET，
   传入 `method`/`body`/`headers` 会被忽略，调用方会以为发出了写请求而实际是 GET
   ——一种"看起来成功的静默语义降级"。已改为封闭参数集 + `UNSUPPORTED_FIELD`。
5. 网络预算**只按字节计**，无法约束成本（可发无限个 1 字节请求）。
   已加 `max_requests` 日额度（默认 1000，0=不限），派发计次、失败也计次、不退还。
6. 离线时 `queued` 传输**无限期停留**，占满 100 条历史上限后，
   应用**下一个**合法请求才会因错误原因失败。已加 `expires_at`（900s）与回收。
7. `network_usage` 行每应用每天一行**从不回收**。已加保留窗口（7 周期）GC。
8. `Store` **无迁移机制**，`CREATE TABLE IF NOT EXISTS` 无法为既有库加列。
   已加 `Store._migrate()`（`user_version` 3→4，增量、幂等、保留既有行），
   并用真实 v3 数据库做回归（`tests/test_migration.py`）。

**P0（上一轮）**

9. `aios/services/recording/recorder.py` 把 sqlite 原始行的 `request`/`usage`
   （JSON 字符串）当 dict 调用 `.get()`，抛 `AttributeError` 被兜底成
   `INTERNAL run execution failed`，导致所有评测运行失败。已改为 `json.loads()`。
10. `aios/services/bus.py` 的 `handles()` 与资产路由漏了 `dataset.*`，
    `dataset.register` 落到 `METHOD_NOT_FOUND`。已补。

**文档漂移**

11. `contracts/app-manifest.schema.json` 的 permissions 枚举只列 17 项，
    而 `manifest.py` 接受 39 项——差 22 项。已补齐，并加测试把两者钉在一起
    （`tests/test_contracts_v2.py`）。
12. `contracts/06-platform-services.md` §10.1 存在**截断字节**（`esets at`、
    `emaining_bytes`、`dmin.network.reset_usage`）。已修复并按新语义重写。

### 明确边界

- P0/P1/P2 覆盖的是**控制面治理与评测/调度/学习/网络预算能力**，不改变硬件侧边界：
  端侧 AI 仍为模拟（`core.py::_media`）、无 NPU/GPU 调度、无量产 OTA
  （`system_ota: False`）、无二进制数据面。见 `docs/plan-coverage-audit.md`。
- 真实模型验证只覆盖**连通性与 P1 三项**；`glm-5.3` 之外的其他供应商未验证。

---

## 0.3 当前验证（2026-09-24）

环境：Windows、Python 3.11.9（项目 venv）、JDK 17.0.12、ADB 33.0.0、cryptography、jsonschema、pypdf。
原生工具链：Rust 1.98.1（GNU toolchain，含 rust-mingw 自包含链接组件）+ Zig 0.14.1（cc/c++/ar/dlltool），经 tools/bootstrap_native.py 校验下载。

### 自动化测试

- `python -m unittest discover -v`：**71 项全部通过**。
  - 0.3 新增覆盖：同应用多用户安装实例与 Session 隔离、Session attach/compact/fork/过期、Run 幂等/队列/录制重放/暂停重启恢复、Memory revision/共享/来源失效、HTML/DOCX/PDF 摄取与 BM25+向量混合检索、RAG 引用校验与源删除红线、Tool 注册/调用/撤销、Agent 声明式工具循环、DAG 并行/条件/事件等待/补偿恢复、Team 角色与确定性评测、MCP stdio 子进程握手/发现/导入/调用/资源前缀过滤、Streamable HTTP 会话头与协议版本协商、卸载后 MCP 允许列表不复用。
- `python -m tools.smoke --java --native`：三个示例应用、Java 8 兼容编译、Rust 示例、C 与 C++ 示例全部真实 HTTP 调用通过。
- `python -m tools.managed_smoke`：签名打包、HTTP 部署、真实子进程、跨应用工作流、停止回收通过。

### 原生 SDK 构建验证

- `cargo build --release -p aios-sdk --lib --examples`：通过。组合工具链为 Rust 自包含 GNU 链接器（x86_64-w64-mingw32-gcc 作最终链接）+ Zig cc（过滤 cc-rs 的 `--target` Rust 三元组）+ zig dlltool（替代 rust-mingw 缺失的 dlltool 调用）+ `RUSTFLAGS=-C link-self-contained=yes`。
- 产物：`target/release/aios_sdk.dll`、`libaios_sdk.dll.a`、`libaios_sdk.a`、`examples/energy.exe`。
- C/C++ 示例用 `zig cc/c++ -target x86_64-windows-gnu` 直接编译并链接 `libaios_sdk.dll.a`，运行时通过 PATH 加载 `aios_sdk.dll`。

### Android 实机验证（v2）

- 目标：SA8255 / ARM64 / QNX Hypervisor + Android 14 Guest（用户提供平台信息；ADB 实测 API 34、arm64-v8a、Automotive、user 构建、Android 用户 0）。
- 制品：`build/android-demo/package/demo.apk`（versionCode 2，v2/v3 签名）。
- `python -m tools.android_device_smoke --serial fb353fd5 --upgrade`：通过。
- 结果 success=true，android_sdk=34，task.state=succeeded，且 `platform_services` 中 **memory、knowledge、rag、tool_registry、tool_invoke、skill、session 七项全部 true**。
- APK 保留在设备上，进程已停止。Core 在开发机运行，通过 ADB reverse 通信；模型与车辆数据为显式模拟。

### 明确边界

- Rust/C/C++ 本机构建通过 ≠ ARM64 Android 交叉编译通过；目标 ABI 验证待做。
- Zig cc 组合工具链是开发环境变通方案；生产建议使用标准 MSVC/MinGW 或容器化构建环境。
- MCP 验证使用仓库内测试服务器与本地 HTTP 服务，不代表任意第三方 MCP 服务器兼容。
- fixture 模型输出不是大模型能力；真实模型/NPU 接入仍待完成。

---

## 0.2 历史验证基线（2026-09-23）

环境：Windows、Python 3.11.9、JDK 17.0.12、cryptography 41.0.7、ADB 33.0.0。
本轮另从 Google 官方仓库下载并校验 Android 34 平台与 Build Tools 34.0.0，用于独立 Demo APK 构建。

### 自动化与跨进程验证

- `python -m unittest discover -v`：**55 项全部通过**。
- `python -m tools.smoke --java`：三个原有示例、Java 8 兼容编译与 HTTP SDK 集成通过。
- `python -m tools.managed_smoke`：CLI 密钥/签名打包、HTTP 部署、真实子进程、跨应用工作流、停止回收通过。

新增覆盖包括：嵌套资源归一化、未知字段拒绝、不可实施预算拒绝、可注入适配器、
实际进程与父管道断连回收、签名篡改及部署后修改检测、发布者撤销、应用版本与数据回退、
会话历史和取消、SSE/嵌入 HTTP 协议、结构化输出、向量源删除、跨重启检查点、
前后台转移、跨应用权限交集、网络白名单/预算/离线恢复、Android 宿主包名约束和用户切换。

### Android 14 实机验证

用户目标：SA8255 / ARM64 / QNX Hypervisor + Android 14。通过 ADB 实际确认 API 34、arm64-v8a、Automotive、用户 0、user 构建。
QNX Hypervisor 和 SoC 型号是用户提供的平台信息，没有用 Guest API 冒充硬件底层验证。

执行链路：

1. `python -m tools.build_android_demo --cache <approved-cache>`：编译 Java SDK 和 Demo，生成 DEX、打包、对齐、签名。
2. apksigner 校验：APK v2 和 v3 签名通过。
3. `python -m aios android-probe --serial <serial>`：真实设备只读探测通过。
4. `python -m tools.android_device_smoke --serial <serial>`：首次发现 ADB 33 的 exec-in 不返回安装状态；修正为标准 adb install 通道。
5. 使用 `--resume` 重试同一签名制品，完成 APK 安装、Activity 启动、SDK 调用与任务查询。
6. Demo 返回 success=true、android_sdk=34、package=io.aios.demo、task.state=succeeded。
7. AIOS 停止应用后未检测到 Demo 进程；APK 保留，未执行实机卸载。

生成制品：`build/android-demo/package/demo.apk`。
本次 APK SHA-256：`236482c5926aff8b65bc3ba8d9129961333a7a8fdef168af6fccf6378574b09a`。
原始验收 JSON：`.aios/android-demo/device-verification.json`。
重新构建签名后 APK 散列可能改变，不把该次制品散列当作长期固定发布标识。

**实机范围：APK 在 Android Guest 运行，Core 在开发机运行，通过 ADB reverse 通信；模型和车辆仍是显式模拟。**
没有把电量 65% 当作真实车辆读数，没有把 fixture 返回文本当作 NPU/大模型推理。
`car_service` shell 命令在该 user 构建上被拒绝，OEM 车辆接口与平台授权仍待接入。

### 仍未验证

- Rust/C/C++ 构建及 ARM64 目标 ABI。
- Linux systemd 受管宿主的实际隔离/资源限制。
- Gradle AAR 项目完整构建；低层工具构建 Demo 成功不代替该验证。
- 真正模型权重/NPU、真实音视频、OEM Vehicle HAL/QNX 网关。
- Android 特权 Binder 资源桥、APK 数据回退、QNX/Android 系统 OTA。
- 远端 GitHub CI；工作流文件已更新，但未声称远端运行通过。

---

## 0.1 历史验证基线

日期：2026-09-22。开发环境：Windows、Python 3.11.9、JDK/javac 17.0.12。

## 已执行并通过

### Python 回归

```sh
python -m unittest discover -v
```

**27 项测试通过**，覆盖：

- 服务端身份解析、伪造 app_id 无法提权、应用无法调用管理员方法。
- 清单申请不自动成为授权。
- 资源争用、租约归属、到期、生命周期撤销。
- 行驶中摄像头策略、低电量后台挂起。
- 温控命令受理与执行确认分离。
- AI 幂等冲突、跨应用任务隔离。
- 取消和超时后的迟到输出丢弃，取消后仍计入实际 worker 并发。
- 授权撤回取消正在运行的任务。
- 存储配额、租户隔离、源文件删除/替换时派生结果失效。
- 用户切换清理租约与媒体缓存。
- 重启保留对象/终态任务，未完成任务恢复为 interrupted。
- 卸载删除应用数据、凭证失效。
- 事件过滤、数值和清单校验、终态任务清理。
- 系统 wall clock 跳变不改变租约 TTL。
- 真正经过 HTTP 的 Python SDK 调用及协议版本/鉴权错误。
- OpenAI-compatible 后端的本地 HTTP 协议测试、输出类型校验、重定向拒绝。
- 开发包完整性校验、篡改检测和路径穿越拒绝。

模型后端测试使用本地 HTTP 测试服务，验证协议接入，不代表已经加载真实语言模型。

### 三个参考应用与 Java SDK

```sh
python -m tools.smoke --java
```

已通过：

1. 临时启动 Core HTTP 服务。
2. CLI 安装 energy/manual/voice 清单并写入独立应用凭证。
3. 各应用通过公开 Python SDK 完成车辆读取、模型任务、存储/知识和模拟音频链路。
4. 用 `javac --release 8 -Xlint:all` 编译 Java SDK 和 JavaSmoke。
5. Java SDK 通过 HTTP 读取车辆电量、提交带转义/中文/emoji 的生成请求。
6. Java 应用调用管理员方法得到 HTTP 403 / PERMISSION_DENIED。

所有示例在 fixture 模型和模拟车辆/媒体模式下运行，输出明确标识模拟来源。

## 尚未在本环境执行

| 项目 | 原因/所需环境 |
|---|---|
| Rust SDK、C ABI 编译 | 本环境无 rustc/cargo |
| C/C++ 示例构建与运行 | 本环境无 C/C++ 编译器、CMake |
| Android AAR/APK 构建 | 本环境无 Gradle 和 Android SDK |
| Android 真机/模拟器 UI | 需要 Android 宿主与设备/模拟器 |
| systemd 隔离与设备部署 | 需要 Linux 开发板或虚拟机 |
| 本地真实模型推理 | 需要模型权重和推理服务 |
| BSP、音视频 HAL、车辆总线 | 需要目标 SoC、设备和车型接口 |

`.github/workflows/ci.yml` 已配置这些语言的构建及 native HTTP smoke 作业；
工作流尚未在远端运行，不能把 CI 配置的存在当作构建通过。
