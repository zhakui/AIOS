# 验证记录

## OpenAI 兼容 `ai.generate` 验证（2026-10-29，ARC-034..036 / ADR-012）

按 `docs/design/openai-compatibility.md`（DDS-082..086）把 `ai.generate` 切换为
OpenAI Chat Completions 请求/响应形状，并新增 `POST /v1/chat/completions`：
非流式同步返回 `chat.completion`，流式返回 `chat.completion.chunk` + `[DONE]`；
采样、`response_format`、`tools`/`tool_choice` 与 `image_url` data URL 均按封闭字段
校验。请求里的 `tools` 只是模型提示，平台不执行；图片字节不进入 fingerprint 与
会话历史。同步等待通过 `Deferred` 在平台锁释放后进行，RPC 与 HTTP 共用同一套
解析/整形实现。

### 新增验证（49 项）

| 范围 | 测试 | 项数 |
| --- | --- | --- |
| 字段封闭、采样透传、`response_format` 映射与本地校验、`tool_calls` 不执行、流式 usage、图片 data URL、会话不落图片字节、重复预算与图片上限、fingerprint 忽略 `stream_options` 但区分图片 | `tests/test_openai_chat_model.py` | 15 |
| RPC 同步返回 completion、`stream=true` 拒绝、幂等复用/冲突、模型失败、8 路并发无死锁、持锁解析拒绝、权限先于模型调用、`ai.embed` 保持异步 | `tests/test_openai_generate_rpc.py` | 8 |
| HTTP 非流式形状、`Idempotency-Key`、SSE 帧序列与 `[DONE]`、usage 帧、流式工具缓冲、失败流无 `[DONE]`、断开取消、401/403/404/400/429、10 MiB body 拒绝 | `tests/test_openai_compat.py` | 19 |
| 真实 `openai` SDK 的同步/流式/usage/工具/幂等/错误映射 | `tests/test_openai_sdk.py` | 7 |

### 目标测试

```sh
python3.11 -m unittest tests.test_openai_chat_model tests.test_openai_generate_rpc \
  tests.test_openai_compat tests.test_openai_sdk
```

**49 项通过**。SDK 测试在 `python3.11` + `openai==2.44.0` 下执行；未安装该包时
模块跳过。系统 Python 3.9 的 `openai`/`jiter` 组合在流式调用时崩溃，属于解释器
环境问题，SDK 用例统一在 3.11 下验证。

另：

```sh
python3.11 -m tools.build_docs_site   # 43 pages, 215 methods, 645 examples, 2913 links
python3.11 -m tools.smoke             # AIOS end-to-end smoke passed
```

C/C++ 示例 `cc/c++ -fsyntax-only` 通过；Rust `cargo check --examples` 通过；
Java SDK 与 `tools/JavaSmoke.java` 通过 `javac`。

### 全量验证

```sh
python3.11 -m unittest discover -s tests
```

**991 项通过，1 项跳过**：`Ran 992 tests in 1252.565s — OK (skipped=1)`。跳过项是
macOS 拒绝设置 `RLIMIT_AS`，与本次改动无关。

首轮全量回归发现两处迁移遗漏并已修复：`tests/test_http.py` 仍用旧异步 SDK 调用
（已改为同步 completion）；嵌入专用校验误写成「非 generate 操作不得带 tools」，
把合法的 `operation="agent"` 也拒掉（已收紧为只限制 `embed`）。修复后重跑受影响的
107 项用例全部通过，再执行上述全量。

### 边界

- 只实现 `/v1/chat/completions`；不做 `/v1/embeddings`、`/v1/responses`、`/v1/models`
  或 Assistants。`ai.embed` 保持异步 task 语义。
- RPC 不接受 `stream=true`；SSE 只属于 HTTP 入口，避免静默降级为一次性响应。
- 服务端不执行请求声明的 `tools`，也不提供自动工具循环；需要平台执行与审计时仍走
  `tool.invoke` 或 `agent.run`。
- 图片只接受 `image/*;base64` data URL，不抓取远程 URL；单张 4 MiB、总计 8 MiB、
  最多 8 张，仅该路由把 body 上限放宽到 10 MiB。
- 不支持 `n>1`、`logprobs`、`top_logprobs`、`presence_penalty`、`frequency_penalty`、
  `logit_bias`、`store`、`metadata`、`modalities`、旧 `functions/function_call`；
  全部显式 400 并指出字段。
- 同步与流式入口分别使用独立 semaphore（16 / 8），等待不持有平台锁；客户端断开时
  取消为 best effort，以下一次写或心跳发现为准。
- 不新增数据库表/列，`user_version` 不变；不引入 `eval` 或任意 Python 执行。

---

## 自主编排（Orchestrator）验证（2026-10-28，ARC-031..033）

按 `docs/design/orchestrator.md`（DDS-078..081）实现 `orchestrator` run kind：
Planner / Worker / Reviewer 是独立注册 Agent 的普通子 run；编排器自身不调用模型，
只解析结构化输出、校验、落盘、打开审批闸门与提交子 run。计划是线性步骤表，Worker
按步骤运行并在评审后退回重试或重新规划；链在预算/时限不足时自动提交有界、预算单调
递减的后继 root，后继用 `history` 预置已完成步骤并重新规划剩余工作。三处审批闸门
（计划、每步、终稿）复用既有 `Approvals` 机制，审批 ID 为完整 subject 哈希，且
`run.resume`/`run.pause` 不能绕过闸门。四语言 SDK 均增加 `orchestrator.run` 入口。

### 新增验证（42 项）

| 范围 | 测试 | 项数 |
| --- | --- | --- |
| 正常规划/Worker/评审/合成/终审；计划修复；allowlist；revise 重试与耗尽重规划；三处闸门；拒绝码；artifact 溢出；输出 schema 修复；链交接/重放/冲突/上限/预算单调；取消、记忆、入口隔离、事件闭集 | `tests/test_orchestrator.py` | 26 |
| 定义字段封闭、角色/allowlist 分离、无工具角色、计划线性与长度上限、chain 完整性、64 KiB 上限、权限收窄、审批点闭集 | `tests/test_orchestration_definitions.py` | 11 |
| 审批 ID 哈希与同 subject 任意状态幂等；`run.resume` 不能释放未批准闸门；`run.pause` 拒绝 `waiting_approval`；挂起应用不洗掉闸门；拒绝以 `APPROVAL_REJECTED` 结束 | `tests/test_governance.py` | 5 |

### 目标测试

```sh
python3.11 -m unittest tests.test_orchestrator tests.test_orchestration_definitions \
  tests.test_governance tests.test_sdk_surface tests.test_docs_site tests.test_catalog \
  tests.test_contracts_v2 tests.test_layering tests.test_import_hygiene \
  tests.test_service_exposure tests.test_execution_loop
```

**157 项通过**。另：

```sh
python3.11 -m tools.build_docs_site   # 43 pages, 215 methods, 645 examples
python3.11 -m tools.smoke             # AIOS end-to-end smoke passed
```

SDK 声明面通过 `tests.test_sdk_surface`；C 头文件 `cc -fsyntax-only`、Rust
`cargo check`、Java `javac` 均通过。

### 全量验证

```sh
python3.11 -m unittest discover -s tests
```

**943 项通过，3 项跳过**：`Ran 943 tests in 1207.259s — OK (skipped=3)`。
跳过项都是环境相关：1 项是 macOS 拒设 `RLIMIT_AS`，2 项是 `.aios/models.json`
配置的云端点返回配额耗尽。二者与编排器无关。

全量回归还暴露一个既有竞态：`AIRuntime.next_deadline` 先判断 `self.active` 非空，
再第二次遍历其值；worker 在两次读取之间完成并移除条目时 `min([])` 抛
`ValueError`，被调度器记录为一次平台失败。已改为一次读取后判空，并新增
`tests/test_runtime_v2.py::test_a_task_finishing_between_the_two_reads_does_not_break_the_deadline`。

### 边界

- 编排器首期只接受内联 `definition`；不支持 `orchestrator_id`、嵌套编排、
  `session_id` 与 `schedule.create(kind="orchestrator")`。Planner 只能在显式
  `worker_agent_ids` allowlist 内选择 Worker，不动态创建 Agent 资产。
- 计划是线性步骤表，不承载 `depends_on` 等 DAG 语义；需要并行/依赖图仍使用
  `team` 或 `workflow`。
- 后继是新 root：不继承 parent/session；链预算只减不增，上限为 8 个 root、24 h。
  后继重新规划剩余工作，不携带前驱计划；`steps_done` 是累计完成度口径。
- 审批闸门只在没有在途子 run 的静止点打开；应用令牌不能自批，释放只来自管理员
  `admin.approvals.decide`。拒绝后当前 root 以 `APPROVAL_REJECTED` 取消。
- 链与审批的端到端验证使用本地 stub 模型；真实模型/Provider 的时延、成本与长链
  行为仍需平台环境实测。SDK 只验证声明面与编译，未构建 Android APK 或镜像。
- 不新增数据库表/列，`user_version` 不变；没有引入 `eval` 或任意 Python 执行。

---

## 车辆硬件适配层 P4 流式通道与外部 Provider 验证（2026-10-26，ARC-030）

按 `docs/design/vehicle-hardware-abstraction.md`（DDS-070/071/068）实现 P4：
`aios/control/streams.py` 承载流注册、有界队列、背压、gap/stats 与租约生命周期；
`POST /v1/hardware/stream` 用 `application/x-aios-frames` 的 chunked 帧承载 camera
下行、recorder 下行和 player 上行；`aios/hal/protocol.py` 提供 stdio 长度前缀 JSON
的外部 Provider 客户端，超时即杀进程。P4 方法进入 catalog/IDL/四语言 surface，
但不进入 `PLATFORM_TOOLS`，Agent/Workflow 仍只使用有界操作。

### 新增验证（28 项）

| 范围 | 测试 | 项数 |
| --- | --- | --- |
| 帧序/首帧 stats、gap/有界队列、租约到期、后台终止、超限帧、跨应用 ID、重复消费者、HTTP 鉴权、SDK 消费 | `tests/test_hardware_stream.py` | 10 |
| Opus retention、PCM 拒绝、player 控制/上传、media 源、租约到期、HTTP uplink | 同上 | 6 |
| GNSS/Motion/NetworkLink 订阅与所有权 | 同上 | 3 |
| 外部 Provider 握手/能力/错误映射/二进制解码/环境清洗/超时/崩溃/重启预算/版本 | `tests/test_external_provider.py` | 9 |

### 目标测试

```sh
python3.11 -m unittest tests.test_hardware_stream tests.test_external_provider \
  tests.test_catalog tests.test_hardware_contracts tests.test_hal \
  tests.test_hardware_routes tests.test_stream tests.test_sdk_surface \
  tests.test_layering tests.test_import_hygiene
```

**130 项通过**（P4 新增 28 项 + 既有契约/HAL/目录/路由/流/SDK/分层检查）。

### 全量验证

```sh
python3.11 -m unittest discover -s tests
```

**结果见本批次提交前的最终记录**；P4 完成后全量回归必须保持全绿。

全量回归暴露了两个与本批相邻的既有并发缺陷：

1. `Network._execute` 在退还响应预留之前就把 transfer 置为 `succeeded`，因此
   `network.get` 看到成功后再读 `network.status`，可能仍把预留算作已用。已把预留
   退款与终态写入放入同一个 `store.lock` 临界区，并新增
   `tests/test_network.py::test_accounting_is_reconciled_before_success_is_visible`。
2. `Network.tick` 会同时被 Core 调度器和 `submit` 的立即启动调用；两个 tick 可能
   读到同一 queued 行、各预留一次响应预算并各提交一次传输，而 `active` 只保留一个
   预留记录，另一份永不退款。已加 `Network._tick_lock` 串行化 tick。该竞态正是
   高负载下预算排空测试偶发越过“剩余不足”分支的原因。

两处都不改变 RPC 协议或配额值。另将
`tests/test_stress_findings.py::test_metrics_reports_paused_runs_after_a_restart`
改为在提交前停止调度器：原测试在高负载下会被后台调度器提前跑完全部 run，
再对空的重启集合断言 `paused`，属于测试自身的时序依赖。

**最终全量结果：893 项，全绿**：
`Ran 893 tests in 1210.149s — OK (skipped=1)`。`skipped=1` 仍是 macOS 拒设
`RLIMIT_AS` 的既有按平台跳过。文档修改后再跑
`tests.test_import_hygiene tests.test_hardware_stream tests.test_external_provider`
（34 项）确认引用与 P4 行为仍一致。

### 边界

- 流状态只在内存：Core 退出或进程被杀后所有 `stream_id` 失效，应用需重新获取租约。
  这是有意的边界，避免为长连接新增数据库表/列。
- 外部 Provider 目前只实现 stdio 传输；Unix domain socket/vsock/named pipe 与 fd
  传递留给平台部署（P6）。P4 的协议帧格式已固定。
- 模拟 Camera/Audio 生成的是明确标记 `simulated=true` 的合成 JPEG/PNG/NV12 与
  Opus/PCM16 数据；生产配置仍不会自动选择模拟 Provider。
- `audio.player.open` 的 `network` 源返回 `NOT_SUPPORTED`；服务白名单与 URL 约束
  属后续阶段，不在 P4 伪造一种可用路径。
- Python SDK 已可消费 frame/gap/stats/end/error；C/Rust/Java 只有方法声明与统一调用，
  原生流客户端与实际编译属 P5。
- NFR-039 的端到端时延/吞吐仍需平台 Provider 实测；P4 只验证帧序、首帧 stats 与
  队列有界，不把模拟 Provider 的时序当作性能证据。

---

## 车辆硬件适配层 P3 控制面与能力投影验证（2026-10-26，ARC-030）

按 `docs/design/vehicle-hardware-abstraction.md`（DDS-069..076）实现 P3 的有界控制面：
新增 `hardware.capabilities`、`vehicle.write`、`camera.capture`、`audio.capture`、
`audio.play_media`、`gnss.get`、`map.*`、`motion.snapshot`、`network.link`；Provider
回答统一校验为 reading，并强制模拟标记与 Provider 一致；有界操作投影为 Agent
`builtin.*` 工具，Workflow 注册时静态校验 `builtin.*` 引用。流式接口、player/recorder
句柄与外部 Provider 进程协议仍属 P4。

### 新增验证（21 项）

| 范围 | 测试 | 项数 |
| --- | --- | --- |
| catalog/能力表一致；P4 流式/player 方法无路由 | `tests/test_hardware_routes.py` | 2 |
| grant 过滤、`hardware.health` operator-only、`system.support` 不含健康计数 | 同上 | 4 |
| GNSS/Map/Motion/NetworkLink reading 与输入边界 | 同上 | 2 |
| 相机/音频采集的租约、前台门与媒体引用；共享麦克风/扬声器权限别名；播放/识别归属 | 同上 | 5 |
| `vehicle.write` 白名单/权限/范围/限速/前台门/Provider 回值确认 | 同上 | 3 |
| Provider 信封组件、模拟标记与结构校验 | 同上 | 2 |
| Agent 工具可见性、写工具动态权限、Workflow 静态引用 | 同上 | 3 |

媒体存储的压缩音频白名单与“音频不得作为视觉内容块”另由
`tests/test_media_blobs.py::test_only_bounded_image_and_compressed_audio_types_are_accepted`
和 `tests/test_multimodal.py::test_an_audio_blob_is_not_sent_as_a_vision_content_part` 验证。

### 目标测试

```sh
python3.11 -m unittest tests.test_hardware_contracts tests.test_hal \
  tests.test_hardware_routes tests.test_layering tests.test_catalog \
  tests.test_sdk_surface tests.test_import_hygiene tests.test_service_exposure -v
```

**105 项通过**（P3 新增 21 项 + 既有契约/HAL/目录/分层/文档/SDK surface 检查）。

### 全量验证

```sh
python3.11 -m unittest discover -s tests
```

**结果：864 项，全绿**
`Ran 864 tests in 1146.407s — OK (skipped=1)`。
skipped=1 仍为 macOS 拒设 RLIMIT_AS 的既有按平台跳过。
日志中的 scheduler pass/watchdog 与 KeyboardInterrupt 文本来自既有的故障注入/线程
恢复测试，不是本批新增失败。

```sh
python3.11 -m tools.smoke
```

通过：Core HTTP、三个示例应用、fixture 模型、模拟车辆/音频链路；
`AIOS end-to-end smoke passed`。

### 边界

- P3 只开放有界的一次性操作。`camera.stream.*`、`audio.player.*`、
  `audio.recorder.*`、`gnss.subscribe`、`motion.subscribe`、
  `network.link.subscribe` 已在能力表声明但没有 catalog 路由，因此不会出现在
  `hardware.capabilities`；它们与 `/v1/hardware/stream`、背压和外部 Provider
  进程协议一起留给 P4。
- `hardware.health` 保持 `hardware.*` 名称，但由 `OPERATOR_ONLY` 声明为仅管理员可调；
  应用调用返回 `PERMISSION_DENIED`，应用 SDK 不绑定该方法。
- Camera/Audio 参考 Provider 仍不生成真实帧或 PCM：`camera.capture` 返回媒体引用与
  元数据，`audio.capture` 返回 0 字节的 PCM/Opus 引用。`audio.play_media` 只解析调用方
  自己拥有的 blob，并由 Provider 接收 `{media_id,mime,bytes}`，不接收路径或 URL。
- `media.put` 增加压缩音频 MIME，使播放与 ASR 的 `media_id` 路径可达；仍拒绝原始
  PCM/WAV。`ai.generate` 对音频 blob 返回 `INVALID_ARGUMENT`，不会把它伪装成图片
  内容块（`tests/test_multimodal.py::test_an_audio_blob_is_not_sent_as_a_vision_content_part`）。
- 进程内 Provider 的 deadline 仍只能保证调用方按时返回；真正的取消留给 P4 外部进程。
- C/Rust/Java 已声明 P3 方法，`tests/test_sdk_surface.py` 通过；Python 门面、
  流客户端与四语言实际编译属 P5。

---

## 车辆硬件适配层 P2 Provider 核心验证（2026-10-26，ARC-030）

按 `docs/design/vehicle-hardware-abstraction.md`（DDS-068）实现 P2：严格 profile、
Provider 注册与 OS/arch 选择、熔断/健康、带 deadline 的调用、七个参考 Provider，
并接入 `Core` 与 CLI。未新增 catalog 方法；`hardware.capabilities/health` RPC 仍属 P3。

### 新增验证（30 项）

| 范围 | 测试 | 项数 |
| --- | --- | --- |
| profile 必填/未知字段/超限/模拟双重开关/文件与环境加载 | `tests/test_hal.py` | 6 |
| Provider 注册、OS/arch 选择、真实优先、模拟默认拒绝 | `tests/test_hal.py` | 5 |
| 熔断状态机、单探测、冷却恢复 | `tests/test_hal.py` | 1 |
| manager deadline、错误清洗、调用方错误不计故障、关闭 | `tests/test_hal.py` | 8 |
| 七个参考 Provider 的模拟标记与有界行为 | `tests/test_hal.py` | 5 |
| Core 注入、默认 unavailable、配置 Provider 缺失 | `tests/test_hal.py` | 4 |
| HAL 只依赖 infra、top-level 包分层登记 | `tests/test_layering.py` | 1 |

### 目标测试

```sh
python3.11 -m unittest tests.test_hal tests.test_layering tests.test_import_hygiene -v
```

**51 项通过**（新增 30 项 + 既有分层/文档检查）。

### 全量验证

```sh
python3.11 -m unittest discover -s tests
```

**结果：842 项，全绿**
`Ran 842 tests in 1143.268s — OK (skipped=1)`。
skipped=1 仍为 macOS 拒设 RLIMIT_AS 的既有按平台跳过。

```sh
python3.11 -m tools.smoke
```

通过：Core HTTP、三个示例应用、fixture 模型、模拟车辆/音频链路。

### 边界

- deadline 对进程内 Provider 只能保证调用方按时返回；worker 是 daemon 线程，无法强杀。
  真正取消留给 P4 的外部 Provider 进程。
- Camera/Audio 参考 Provider 只返回元数据/空 PCM，不伪造帧；流式数据面在 P4。
- `hardware.capabilities/health` RPC、权限/租约执行、Agent/Workflow 投影仍在 P3。

---

## 车辆硬件适配层 P1 契约验证（2026-10-26，ARC-030）

按 `docs/design/vehicle-hardware-abstraction.md`（DDS-067..077）只落地 P1：
组件 Protocol、reading/媒体引用信封、能力表、错误码，以及 manifest 的惰性权限与
`camera.frame` 资源声明。未新增 catalog 方法、路由、`hal` 包或流端点，因此现有 RPC
行为不变。

### 新增验证（13 项）

| 范围 | 测试 | 项数 |
| --- | --- | --- |
| 能力表完整性、权限/租约可授予、流式操作不得进入 Agent/Workflow | `tests/test_hardware_contracts.py` | 7 |
| reading 信封形状、JSON/UTF-8 可表示性、内联字节上限、质量词表 | `tests/test_hardware_contracts.py` | 4 |
| 媒体引用只含元数据、尺寸/摘要/未知字段校验 | `tests/test_hardware_contracts.py` | 2 |

### 目标测试

```sh
python3.11 -m unittest tests.test_hardware_contracts tests.test_import_hygiene \
  tests.test_contracts_v2 tests.test_catalog tests.test_layering -v
```

**49 项通过**（新增 13 项 + 既有契约/目录/分层/文档引用检查）。

### 全量验证

```sh
python3.11 -m unittest discover -s tests
```

**结果：812 项，全绿**
`Ran 812 tests in 1101.236s — OK (skipped=1)`。
skipped=1 仍为 macOS 拒设 RLIMIT_AS 的既有按平台跳过。

```sh
python3.11 -m tools.smoke
```

通过：Core HTTP、三个示例应用、fixture 模型、模拟车辆/音频链路。

### 边界

- P1 只证明契约可被投影；Provider 注册、权限/租约执行、流式背压与四语言 SDK
  尚未实现，对应测试在需求文档中标记为“计划”。
- `aios/hal` 是 P2 的新顶层包；P1 不创建它，避免在无 Provider 时放行空分层。
- 文档中计划路径由 `tests/test_import_hygiene.py` 的待建标记隔离，不计为已验证。

---

## 结构收敛补充验证（2026-10-26，ARC-029）

针对三项结构问题补齐统一接口与依赖边界：感知模态注册、共用向量判定、
Plan/ReAct 执行器单向依赖；并将 `services` 对 `agent` 的引用收敛到两个命名缝。

### 新增验证（23 项）

| 范围 | 测试 | 项数 |
| --- | --- | --- |
| 感知注册表、回退与 `audio.recognize`/`audio.speak`/`camera.analyze` 路由 | `tests/test_perception.py` | 10 |
| 向量校验、范数与余弦相似度 | `tests/test_vector.py` | 11 |
| 分层约束（Plan 执行器不倒引 ReAct；服务只经两个命名缝引用 agent） | `tests/test_layering.py` | 2 |

### 全量验证

```sh
python3.11 -m unittest discover -s tests
```

**结果：799 项（上一轮 776 + 本批 23），全绿**
`Ran 799 tests in 1093.836s — OK (skipped=1)`。
skipped=1 仍为 macOS 拒设 RLIMIT_AS 的既有按平台跳过。

```sh
python3.11 -m tools.smoke
```

通过：Core HTTP、示例应用、fixture 模型、模拟车辆/音频链路。

### 边界

- `Perception` 只决定“谁应答”，权限、租约与 untrusted-data 门仍在
  `control/router/sensing.py`；未接入真实 ASR/TTS/视觉引擎。
- 向量接口只统一校验与余弦计算，不改变两处现有的排序规则与存储格式。

---

## 本轮验证（2026-10-25，Agent 运行时能力补足批次）

按 `docs/design/agent-runtime-capabilities.md`（DDS-061..066）补齐 P0 + P1：
运行内上下文压缩、Plan-and-Execute、自动记忆沉淀、受控代码执行、Run 级 SSE、
并行只读工具。P2（结果卡片、MCP OAuth/sampling/elicitation、动态 Team、具体生态工具、
向量记忆检索、容器级沙箱）明确未实施。

### 新增验证（55 项）

| 范围 | 测试 | 项数 |
| --- | --- | --- |
| 运行内压缩与工具结果溢出 | `tests/test_agent_context.py` | 10 |
| 自动记忆捕获/候选/检索 | `tests/test_memory_consolidation.py` | 14 |
| Plan-and-Execute（修复/回退/重规划/反思/schema） | `tests/test_agent_plan_execute.py` | 7 |
| 代码沙箱（进程边界 + 工具门） | `tests/test_code_sandbox.py` | 14 |
| Run SSE（重放/游标/lagged/所有权/SDK） | `tests/test_stream_run.py` | 7 |
| 只读工具批次与写串行 | `tests/test_agent_parallel_tools.py` | 3 |

结构门禁（分层、服务暴露、目录、契约、SDK surface、执行循环、迁移、文书卫生）与
上述新增测试合计 **121 项通过**。

### 全量验证

```sh
python3.11 -m unittest discover -s tests
```

**结果：776 项（基线 721 + 本批 55），全绿**
`Ran 776 tests in 1114.925s — OK (skipped=1)`。
skipped=1 为 macOS 拒设 RLIMIT_AS 的既有按平台跳过。

```sh
python3.11 -m tools.smoke
```

通过：Core HTTP、三个示例应用、fixture 模型、模拟车辆/音频链路。

本环境此前缺少 `pyproject.toml` 声明的 `pypdf`，导致 `test_platform` 两项 PDF 用例
在导入阶段报错；本批安装该声明依赖后全量通过。这不是产品代码修复。

### 全量回归暴露并修复的缺陷

- **推理工具被 code.execute 分支误伤**：`step_tool` 在判断
  `implementation["method"] == "code.execute"` 时假定所有实现都有 `method` 字段；
  `note` 绑定只有 `kind`，于是所有 `builtin.reason.*` 调用以 `KeyError('method')`
  失败。改为 `implementation.get("method")`，回归 `tests/test_reasoning_tools.py` 8 项通过。
- **plan revision 事件重复**：`_replan` 调用点与 `_plan_phase` 各发一次
  `agent.plan_revised`，且第一次没有 `added/dropped`。改为只在替代计划通过校验后
  发一条完整事件，契约同步为“仅当计划被替换时发出”。

### 边界与未验证

- 代码沙箱是**进程级隔离**，不是容器；macOS 无特权网络命名空间，audit hook 是唯一网络控制。
  生产部署需 systemd 或容器运行时（无网络）。
- 自动记忆只做 phrase + token coverage + recency 的词法检索，未引入向量检索。
- P2 能力未实施，也不在本轮声明范围内。
- 未在真实车载 SoC、Android Guest、真实模型权重或 QNX 网关上复验本批运行时；
  这些验证仍以既有 `docs/verification.md` 的边界为准。

---

## 上一轮验证（2026-10-24，四链焊接批次）

按 `docs/design/weld-the-four-chains.md`（DDS-055..060）焊接三梯队遗留的四条断链,
验证方式为逐项测试 + 压测 + 本地真引擎闭环 + 全量回归。

### 实测发现并修复的缺陷(开工时基线:714 项 1 失败)

- **SSE 晚开流丢 delta(DDS-055,真实产品缺陷,非测试 flake)**:
  `test_stream_frames_match_the_polled_stream` 复现率 ~30%。先修掉早退路径
  (终态任务只发 done 不补 delta)后,同一测试仍以 ~30% 失败——用仪器化
  (向 stream loop 写 pass 日志)定位**真正根因**:worker 在 handler 同一轮的
  `SELECT`(读到 0 行)与终态读(读到 succeeded)之间写完两个 delta 并完成,
  终态分支与 delta 扫描互相错过。修复:终态命中时、发 done 之前对该 task 再做一次
  `seq>cursor` 补扫。**压测 60 次零失败**(修复前 10 次 3 败)。
  新增回归测试 `test_late_stream_of_a_settled_task_replays_deltas_then_done`。

### 四链焊接(DDS-056..059)

- **供给链 × 驻留链(DDS-056)**:`admin.model.instance.load` 现在以模型名注册
  generation profile(焊链时发现:此前实例链与供给链无 join,**加载的包实际不可被
  任何调用路径使用**);`select_backend` 对 `instance_of` 印章的引擎做驻留检查,
  未驻留 → `MODEL_NOT_RESIDENT`(指名 load 路径);serving 中的实例 unload 非 force
  → `INVALID_STATE`(在途任务数可见);再 load 同一 profile 恢复服务。
  端到端手工验证:install → load(foreground) → 安装 model_profiles 白名单含
  `qwen3b` 的应用 → `ai.generate(model_profile="qwen3b")` 经 inline-local 返回
  → force unload → 同 profile 再请求 → `MODEL_NOT_RESIDENT`。
- **load × NPU 租约(DDS-057)**:load 成功前向 broker acquire 一个 `npu.session`
  租约(操作员身份,`ai.generate` 权限检查沿用 broker 规则),unload/驱逐时释放;
  8 个并发上下文占满后第 9 个 load → `RESOURCE_BUSY`,实例状态留 unloaded 且
  error 指名加速器会话不可用。acquire 失败路径释放已得租约,不留孤儿。
- **预算 × tick(DDS-058)**:`Core.tick` 的 sweep 元组增 `evict_to_budget`
  (独立 try/except,失败不拖累其余 sweep);预算调小后下一次 tick 驱逐低级实例
  (永不 force,foreground 不动)。`test_runtime_budget_shrink_drives_tick_eviction` 固定。
- **包尺寸 × 包类(DDS-059)**:`MAX_MODEL_PACKAGE = 2 GiB` 与 app 包 16 MiB 解耦;
  `read_package` 参数化;admin 安装路径上限随之放宽;路径封闭/完整性校验对两类包
  同样有效。`test_model_package_limit_is_not_the_app_limit` 用 16 MiB+1 字节 blob
  打包成功固定(app 包同尺寸拒绝)。

### 真引擎闭环(DDS-060,环境验证)

本机 ollama(0.13.5,OpenAI 兼容端点 `http://127.0.0.1:11434/v1`)注册为
`admin.model.configure` profile(`kind=openai`,default),经 SDK 全链路:

| 项 | 结果 |
|---|---|
| 非流式往返 | submit 0.00s;task `succeeded`;text=`'pong'`(usage 18/2/20) |
| 流式往返(SSE) | 9 个 delta 帧,首帧 1.23s,`state=succeeded`,文本逐词正确 |
| 压力流式(TTFT×3) | ttft=1.02s / 1.02s / 1.22s;total=1.46s / 2.86s / 2.05s;133/127/122 个 delta 事件,~550-630 字符 |

引擎本身是 ollama 云路由(gemma4:31b-cloud)——**这验证的是 AIOS 的接入路径**
(profile 注册 → 后端调用 → 流式直通 → 预算计量),不是端侧推理性能;
端侧数字(QNN/llama.cpp on SA8255)仍待 OEM 环境。

### 顺带修复:流式结果不携带 usage

真引擎闭环暴露:`OpenAICompatibleBackend.stream_generate` 收到 provider 的 usage
但生成器返回值只有 finish_reason → 流式任务 `result.usage` 为空 →
`Runs.settle` 的 token 结算落空,预算 reservation 永不结算。修复:
三个流式实现(fixture/openai/inline-local)统一返回
`{"finish_reason": ..., "usage": {...}}`,`AIRuntime._execute` 兼容旧形状
(纯字符串)。`simulated: false` 路径现在能按真实 completion_tokens 结算。

### 全量验证

全量命令 `PYTHONPATH=/Users/xavier/workspace/AIOS .venv/bin/python -u -m unittest
discover -s tests -t /Users/xavier/workspace/AIOS`。

**结果:721 项(基线 714 + 本轮 7 项新增,修复过程中一度合并丢失的
`test_system_support_reports_the_resource_kernel` 已恢复),全绿**
`Ran 721 tests in 1064.946s — OK (skipped=1)`。
(skipped=1——macOS 拒设 RLIMIT_AS 的按平台跳过;文书合规检查
`tests/test_import_hygiene.py` 拦下并修正了 3 处文书错误:
1 处引用不存在的测试名、3 处溯源行测试文件标错、NFR-031 缺 ARC 覆盖)

---

## 上一轮验证（2026-10-23，梯队补齐批次）

### 三梯队功能补齐（第一梯队 AI 资源内核 / 第二梯队 OS 下半层 / 第三梯队生态与治理）

按 `docs/aios-vs-open-aios-gap.md` 的三梯队计划补齐 16 项功能（DDS-041..054），
验证方式为逐项功能测试 + 全量回归。

**第一梯队（模型即一等资源）**：
- 模型包链路手工验证：打包（Ed25519 签名）→ install(staged)→ load
  （residency 268435456 字节）→ unload → remove；target_soc 不匹配在 load 拒。
- 篡改 blob → `INTEGRITY_ERROR`；未签名 → `SIGNATURE_REQUIRED`；未信任发布者 →
  `UNTRUSTED_PUBLISHER`；移除已加载包 → `INVALID_STATE`（`tests/test_model_packages.py`，14 项）。
- 驻留预算：300 MiB 预算下 background 实例被 foreground 装载驱逐，事件 `model.evicted`；
  foreground 驱逐需 `force=True`。
- `kind=local` 路由修复：`local` 既是协议位（进程内引擎）也是云端拼写
  （127.0.0.1 上 OpenAI 兼容服务），此前云端分支遮蔽协议分支——协议分支现在先行。

**第二梯队（OS 下半层）**：
- 进程预算（DDS-047）：development 宿主接受预算清单；guardian 按 POSIX rlimits
  逐字段施加并在 stderr 报告每字段来源（本机 macOS：`memory_limit_mb=unavailable`，
  Linux 将为 `rlimit`）；`admin.system.metrics.process_budgets` 报告实际强制来源。
  测试发现并记录了 stdin-EOF 守护语义：测试必须像 supervisor 一样持有管道。
- SSE（DDS-045）：`POST /v1/stream` 帧序与 `events.poll` 一致
  （`test_stream_frames_match_the_polled_stream`）；他人任务 404（与 task.get 同一
  所有权规则，不向陌生调用方确认任务存在）；无凭据 401；终态任务立即 done 帧。
- MCP server（DDS-046）：握手无凭据拒绝且不泄露服务器信息；工具集固定四个；
  无 grant 凭据 100% `PERMISSION_DENIED`；admin 方法不可作为工具触达
  （`tests/test_mcp_server.py`）。
- watchdog（DDS-048）：异步注入 KeyboardInterrupt 杀死调度线程（该循环只捕
  Exception），1s 内重建并继续驱动 schedule（`test_scheduler_restarts_after_kill`）。
- 热门禁（DDS-049）：70°C 拒新租约、回 60°C 恢复；阈值管理员可配
  （meta `safety.thermal_max_celsius`）；模拟器默认 40°C，存量测试零改动通过。

**第三梯队（生态与治理）**：
- VSS 映射（DDS-051）：8 个平台信号一一映射 COVESA VSS path/unit/range；
  `vehicle.vss_map` 行为经 `test_vehicle_vss_map` 固定。
- system.idl（DDS-052）：schema 全目录覆盖（与 METHOD_INDEX 集合相等断言）；
  推断不出的参数保持 `{}`。
- judge（DDS-053）：judge 分数 0..1 记入 case；低于 min_score 判失败；
  judge 子 run 失败记 case error 而非崩溃 run（`tests/test_judge_assertion.py`）。
- selfhost（DDS-054）：contracts/ 与 docs/requirements/ 摄取进专用
  `aios.governance` 租户；同内容再跑幂等、文档零重复；缺目录显式报告
  （`tests/test_selfhost.py`）。

**文书随行**：SYS-021..036、SFR-024..038、NFR-023..030、ARC-023..027、
DDS-041..054 已登记；`contracts/04/05/06` 增补 0.4 附录；未实现条目以
「实现状态：设计完成，代码未实现」标记（文档引用测试与该标记共同把
「文档引用必须真实」机械化）。

**迁移测试修正**：`tests/test_migration.py` 不再硬编码 `CURRENT_VERSION=5`，
从 Store 的实际 user_version 取值——schema 版本升级（5→6，model_packages 表）
不再让迁移套件误报。

### 全量验证

全量命令 `PYTHONPATH=/Users/xavier/workspace/AIOS .venv/bin/python -u -m unittest
discover -s tests -t /Users/xavier/workspace/AIOS`。

- 首轮：714 项，2 失败 2 错误 1 跳过——全部由三个真实缺陷引起，已修复：
  - **`process_host._apply_budgets` 的 `import resource` 写成了函数局部**，
    而 `_set_rlimit` 是模块级函数：子进程守护一申请预算就在
    `NameError: resource` 上炸掉，三个预算测试（单元、子进程就绪行、
    混合上报）连锁失败。修正为模块级 `try: import resource`（Windows 无
    resource 模块，置 None 后 `_apply_budgets` 全字段报 unavailable）。
    逐模块验证没抓住它，因为**逐模块跑测试不经过守护进程路径**——
    这正是全量验证存在的理由。
  - **SDK 表面落后于目录**：`system.idl` 与 `vehicle.vss_map` 登记进目录后
    没进三个 SDK（C/Rust/Java）。`system.idl` 归入 GENERIC_ONLY（system.*
    发现族同列，经通用传输可达）；`vehicle.vss_map` 为三个 SDK 各补一个
    具名方法（C 头 `aios_vehicle_vss_map`、Rust `vss_map=>` 宏项、
    Java `vssMap()`）。
  - **`test_sse_stream_ordered_frames_and_done` 的时序竞态**：fixture 后端
    一次 dispatch 内就把任务跑完（实测 20 连发 19 次在打开流前已终态），
    流打开时无 delta 可发、直接 done。这不是流实现的问题（终态任务立即
    回 done 本来就是 DDS-045 的行为），是测试自己的假设错了。改用
    `HeldBackend`：后端扣住第一个块直到测试确认流已打开，帧序测试从此
    与机器负载无关；终态立即 done 的测试仍保留，用 fixture。
  - 溯源行初版有两处格式错：`::类名::方法` 两级写法无法被
    `test_a_documentation_test_reference_resolves` 解析（其正则只取方法名），
    已压平为「文件::方法」单级写法；两行把
    `test_system_support_reports_the_resource_kernel` 误标到 test_core.py，
    已改回 test_model_packages.py——溯源检查把这两处都拦下了。
- 第二轮：714 项，1 失败（SSE 时序竞态，即上条）。
- 第三轮：714 项，2 失败——是本轮文书的示例文字被引用检查当成了真实
  路径（示例不得写成路径形状）；已改为不带路径的表述。
- **末轮：714 项全绿（ok, skipped=1——macOS 拒设 RLIMIT_AS 的按平台跳过，
  见 DDS-040 节）**。

---

## 上一轮验证（2026-10-23 上午）

### 「pypdf 版本问题」是仓库自己的缺陷——已修（DDS-040）

上一轮把唯一剩下的失败
`tests/test_platform.py::test_pdf_docx_parsers_and_summary_lineage`
记为「本地 `pypdf` 版本未产出内容，与本仓库代码无关」。**这个结论是错的。**

重新单跑 worker 本身（不经 ingest 路径），最小 PDF 同样失败，stderr 里是：

```
File "aios/services/isolate/parser_worker.py", line 25, in main
    resource.setrlimit(resource.RLIMIT_AS, (536870912, 536870912))
ValueError: current limit exceeds maximum limit
```

**根因**：macOS 把 `RLIMIT_AS` / `RLIMIT_RSS` 的硬上限放在无穷大，并且**不允许调低**——
`setrlimit` 对任何更小的值都抛 `ValueError`。worker 一启动就给自己上限制，
异常在 `import pypdf` **之前**，进程带着退出码 1 死掉，主进程把空 stdout
读成解析失败。这台机器上**每一个 PDF 摄取**都因此成了 `INVALID_DOCUMENT`。
worker 从来没运行到解析那一步，「pypdf 版本」从未参与。

**修复**：`RLIMIT_CPU` 与 `RLIMIT_AS` 逐个尝试设置，可设则设、
`ValueError`/`OSError` 则跳过（DDS-040 详细设计见
`docs/design/long-output-governance.md`）。

**验证**：
- 全量套件：**660 项，0 失败**（含新增回归测试
  `test_the_pdf_worker_extracts_text_on_this_platform`——直接调用 worker，
  不经 ingest 路径）。
- Linux 语义未变：两个限制在该平台实测可设，照常生效；Windows 走 Job Object
  分支，不受影响。
- 主进程侧的全部预算（512 KiB 文档、64 页、256 KiB 文本、10 s 超时）原样保留。

**教训**：这是同一个教训的第二次命中——先有 `cryptography` 缺失掩盖了
`test_android_host.py` 整个文件（DDS-037），现在又有「1 个失败」的记录
在两次会话间**原样照抄**而没有重查。一个失败被转抄得越久，
它看起来就越像「已结」，而它越可能是没人看过的东西。

---

## 上一轮验证（2026-10-22）

本轮把上一轮遗留的在途改动落地，并找出并修掉一个**一直存在的偶发失败**。

### 一个偶发失败的根因（DDS-035）

全量套件出现一个**每次换一个测试**的失败：连跑 4 次，命中 4 个不同的用例——
`test_long_output::test_a_failed_subtask_degrades_to_a_placeholder_segment`、
`test_long_output::test_subtasks_run_as_ordinary_child_runs_and_are_charged_to_the_root`、
`test_runtime_v2::test_embedding_index_source_deletion_and_operation_authorization`。
失败形态都是「run 没有 settle」，run 停在 `waiting`。

**排除过的解释**：

- 调度线程崩溃：把 `Core._loop` 包了一层异常捕获跑完整套件，**scheduler deaths: 0**。
- 单个用例的缺陷：`tests.test_long_output` 整模块 30 项全过；单独跑失败用例也过。
- 与本轮改动相关：把工作区切到 `HEAD`（不含在途改动）另跑一次，失败消失，但那次
  运行在 `tests/test_service_exposure.py` 上因缺少 `extensions` 目录而整体报错，
  **不足以作为对照**。

**真正的根因**：`tests/test_long_output.py::drain` 仍是忙等待
（`for _ in range(ticks): dispatch("run.get", ...)`，无 sleep）。DDS-028 声称已把
全仓 19 处忙等待收敛到 `wait_settled`，但 `.scratch/scan_waits2.py` 的正则
`range\(\d+\)` **只匹配字面量数字**——以参数为边界的循环（`range(ticks)`）对它
不可见，于是扫描报「0 处残留」，而这一处活了下来。

这个忙等待会饿死承载工作的工作线程：它能在 worker 被调度一次之前就耗尽 800 次
迭代预算，然后报「run did not settle」——**一个从未发生过的超时**。单跑模块不出现、
只有整跑（负载高）时才出现，正是 `tests/test_core.py::wait_settled` 文档里描述的
失败形态。

**修复**：两处。

1. `tests/test_long_output.py::drain` 改用 `wait_settled`，状态元组**保持原样**
   （不加入 `interrupted`——这个文件的 run 不会到达该状态，放宽集合会改变被测语义）。
2. `.scratch/scan_waits2.py` 改用 `ast` 解析，不再逐行读：
   - 匹配**任何**边界与任何循环变量，不再只认字面量；
   - 只看循环**自己**的函数体（进入 `if`/`try`/`with`，但不进入嵌套循环或嵌套
     函数），避免把「体内含有一个带 sleep 的内层轮询」的外层循环误报成忙等待。

**扫描器本身经过验证**：把 `drain` 临时改回忙等待形态，扫描器报 1 处；改回后报 0 处。
一个报零的扫描器，只有在它确实能报非零时才可信。

### 本轮落地的在途改动（DDS-029~DDS-034）

上一轮（`285017b`）之后有 33 个文件的未提交改动，本轮补齐设计条目与溯源后一并落地：

| 主题 | DDS | 落点 |
|---|---|---|
| 调度器归 Core 所有，唤醒代替轮询 | DDS-029 | `control/core.py::Core.start/_loop/wake/tick` |
| 共享连接上的事务由上下文管理器拥有 | DDS-030 | `infra/database/store.py::Store.transaction` |
| run 事件树有上限，只裁最旧 | DDS-031 | `agent/runs/engine.py::Runs._trim_events` |
| run 步进中的原子性与不重复写 | DDS-032 | `agent/runs/engine.py::Runs.tick/submit/charge/settle/save` |
| 会话压缩按位置选取，按名称判定凭据 | DDS-033 | `agent/sessions/sessions.py`、`policy/guardrails.py` |
| 卸载不留残行，追踪配置进程级且可关闭 | DDS-034 | `control/admin.py`、`infra/trace.py` |

### 一个可路由但必然报错的方法（DDS-036）

用 `pyflakes` 全量扫描时发现 `aios/control/router/capabilities.py` 用了 `describe()`
却**没有导入**它——`capabilities.list` 每次调用都抛
`NameError: name 'describe' is not defined`。

这个方法此前**从未被任何测试调用过**：目录测试只检查「它在目录里」与「它的权限字段
合法」，没有一处真的调它。于是一个**可路由、被广告、且必然报错**的方法长期存在。
失败形态尤其难认：`NameError` 出现在路由器深处，不是契约里的错误码。

已补 import，并新增回归测试（真的调用该方法，断言返回非空、每项带
`name`/`permission`、平台路由的方法出现在平台广告的列表里）。该测试经反向验证：
临时移除 import，测试立即失败。

同一轮扫描还发现 **5 处死代码**——DDS-028 把轮询改写为 `wait_settled` 时，
循环末尾的 `self.fail(...)` / `raise AssertionError(...)` 被留在了 `return` 之后。
它们引用了一个**并不存在的变量** `row`。已全部删除（全仓 `unreachable statements: 0`）。

### 自动化测试

装上 `cryptography` 之后：

- `PYTHONPATH=. .venv/bin/python -m unittest discover -s tests`：当时 **655 项，
  连续 3 次运行结果一致**——每次 **1 项失败**。
  - 当时唯一失败：`tests/test_platform.py::test_pdf_docx_parsers_and_summary_lineage`
    ——`INVALID_DOCUMENT: PDF extraction failed or exceeded budget`。
    **当时记为「本地 pypdf 版本问题，与本仓库代码无关」——这个结论是错的**，
    根因是 DDS-040：worker 在 macOS 上 `setrlimit(RLIMIT_AS)` 必然抛 `ValueError`，
    pypdf 根本没机会运行。已于 2026-10-23 修复，见下文。
  - 此前那 8 项 Ed25519 签名错误随 `cryptography` 一起消失。
  - 第 655 项是本轮新增的回归测试
    (`tests/test_catalog.py::test_the_capability_list_can_actually_be_produced`)。
  - **本轮开头那个偶发失败已消失**：修复前 4 次运行里命中 3 次、每次换一个测试；
    改用 `wait_settled` 后连续 3 次运行不再复现。
- `pyflakes`（`aios/` `tests/` `tools/`）：**无 `undefined name`**，无死代码引用；
  剩余的只有未使用的 import 与未使用的局部变量（不影响行为）。

### 装上 `cryptography` 之后，暴露出一个被掩盖的真实回归（DDS-037）

把 `cryptography` 装进项目 venv（`pip install cryptography`）之后，那 8 项
「已知失败」**全部通过**——于是 `tests/test_android_host.py` 第一次真正跑了起来，
并立刻暴露一个**本轮在途改动引入的回归**：

```
FAIL: test_signed_apk_deployment_lifecycle_and_uninstall
AssertionError: 'foreground' != 'stopped'
```

**根因**：调度器原本住在 `dispatch` 里，所以**每次 RPC 都顺带跑一趟 tick**，
而 tick 里有「回收已退出的进程」这一步。安卓宿主切换用户后应用必须停掉，
这条检测走 `supervisor.exited()`——而测试在切换用户**之后**紧接着读 `app.self`，
指望这次读取顺带完成回收。调度器移出 `dispatch` 之后，`app.self` 不再顺带 tick，
于是它报告的是**认证那一刻的旧状态**。

**这个缺陷此前一直被掩盖**：`cryptography` 未安装 ⇒ `test_android_host` 根本没有执行。

**已验证是本轮引入**：把 `HEAD` 检出到独立 worktree、补上 `aios/services/extensions/`
（该目录在工作区有、HEAD 没有），在**装上 `cryptography` 的同一环境**下跑
`tests.test_android_host`——**HEAD 通过**，带在途改动则失败。

**修复**：把回收步骤抽为 `Core._reap_exited()`，除调度器外，
**报告应用状态的那条路径**（`app.self`）也调用它，并在回收后**重读该应用的行**
（认证时取到的副本仍写着 `foreground`）。

**教训**：那 9 项「已知失败」此前被当作环境问题搁置，其中一项掩盖了一个真实回归。
「已知失败」应当被当作**待查**而不是**已结**——尤其当它挡住的是一整个测试文件时。

装上 `cryptography` 后的完整结果：
- `tests/test_releases.py` + `tests/test_android_host.py`：**9 项全过**。
- `python -m tools.managed_smoke`：**通过**（签名打包、HTTP 部署、真实子进程、
  跨应用工作流、停止回收）。
- `python -m tools.smoke`：**通过**。
- 当时唯一剩下的失败是 `tests/test_platform.py` 的 PDF 解析
  （当时记为 `pypdf` 版本问题——2026-10-23 查明根因是 DDS-040，见下文）。

### 明确边界（本轮未覆盖）

- **对照实验不充分**：见上「排除过的解释」第三条——`HEAD` 上那次运行因缺少
  `extensions` 目录整体报错，**不能证明本轮改动引入了这个偶发失败，也不能证明
  没有**。结论依据的是根因分析（忙等待 + 扫描器漏检），不是对照实验。
- 单进程 SQLite；未压多 Core 共享存储。

### 调度线程无兜底——已修（DDS-039）

上一条边界（`Core._loop` 无异常捕获）在本轮被真实触发了一次，而**触发它的正是
本轮自己的改动**。见下节。

---

## 会话过期把调度器带走（DDS-038、DDS-039）

### 现象

`python -m aios --home .aios serve --simulate-vehicle --port 8765 --models-config .aios/models.json`
启动即崩：

```
Exception in thread aios-scheduler:
  File "aios/control/core.py", line 603, in _loop
    self.tick(wait=False)
  File "aios/control/core.py", line 534, in tick
    self.sessions.tick()
  File "aios/agent/sessions/sessions.py", line 173, in tick
    self.transition({"id": row["app_id"], "user_id": row["user_id"]}, row["id"], "expired")
  File "aios/agent/sessions/sessions.py", line 127, in transition
    require(state in {"active", "suspended", "closed", "expired"} and
aios.infra.errors.AiosError: session is terminal
```

HTTP 服务照常起来（traceback 下面就是 `AIOS listening at http://127.0.0.1:8765`），
**但调度器线程已经死了**，而且没有任何东西会重启它。

### 根因：合成态被当成了守卫

DDS-033 给 `Sessions.get()` 加了「按截止时间合成 `expired`」——为了让调用方不被
告知一个已经过期的会话还活着。这个合成**是对的**。

但 `Sessions.transition()` 的守卫读的也是这个合成值：

```python
old = self.get(app, session_id)["state"]
require(... and old in ("active", "suspended"), "INVALID_STATE", "session is terminal")
```

而扫除器要做的恰恰是 `active` → `expired` 这一步。于是守卫看到的是「已经过期」的
会话，判定它是终态，**拒绝执行它唯一存在的理由**。

这是两个不同的问题被当成了一个：「这个会话现在是什么状态」包含截止时间；
「这个会话还能不能改状态」不包含。

**触发是确定性的**：`.aios/core.db` 里有 4 个 `state='active'` 且 TTL 已过的会话
（服务停机期间过期的），任何一次用旧库启动都会在第一次扫除时撞上。

### 验证是本轮引入的

- 在 **venv 的 3.11** 上确定性复现（系统 3.9 不是原因，尽管那个 traceback 确实
  来自 3.9——`python` 走的是 `/usr/bin/python3`，而项目要求 `>=3.11`）：
  ```
  stored state : active
  get() state  : expired
  tick RAISED: AiosError INVALID_STATE session is terminal
  ```
- 在 `HEAD~1`（改动前）上同一场景：**`OLD tick OK -> stored: expired`**，正常。

### 修复（三层）

1. **DDS-038**：守卫改读 `session_state.state`（存储态），`get()` 继续合成
   `expired`。过期被记账，且过期会话**仍然不可恢复**（契约 `contracts/06` 要求）。
2. **DDS-039（子系统隔离）**：`Core.tick` 里每个子系统的 tick **各自**包一层
   `try`。此前一轮里任何一个抛异常，**它后面的子系统根本没被轮到**——会话记不上账
   表现出来的是「整个平台都不动了」。现在只有这一个子系统停摆。
3. **DDS-039（循环兜底）**：`Core._loop` 整个循环体包一层 `try`，
   失败被**记录**（日志 + `scheduler.pass_failed` 追踪事件），循环继续。

第 2 层是写测试时才发现的：第一版只加了循环兜底，测试**仍然失败**——因为失败
发生在 pass 内部，异常直接跳过了后面的 `self.platform.tick()`，run 因此永远停在
`queued`。这说明只保住线程不够，还得保住这一轮。

### 反证（每一层都是承重的）

| 撤掉哪一处 | 结果 |
|---|---|
| DDS-038（守卫改回读合成态） | 复现原错误 `session is terminal`，2 个用例报错 |
| DDS-039 子系统隔离 | 调度器活着，但 run 停在 `queued`，用例失败 |
| DDS-039 循环兜底 | 调度器线程死亡（`is_alive()` 为 False），用例失败 |

### 端到端对照（同一份数据库，各跑一次）

```
PRE-FIX : CRASHED (expired-active=5)   # AiosError: session is terminal
POST-FIX: no traceback (expired-active=5)
```

### 结果

- 全量套件：当时 **659 项，1 失败**（`test_pdf_docx_parsers_and_summary_lineage`，
  当时记为本地 `pypdf` 版本问题——2026-10-23 查明根因是 DDS-040，见下文）。
- `python -m tools.smoke`：**通过**。
- `python -m tools.managed_smoke`：**通过**。
- 忙等待扫描：**0**。
- 新增 4 个用例：`test_a_session_whose_deadline_passed_while_the_platform_was_down_is_swept`、
  `test_an_expired_session_stays_terminal`、
  `test_a_failing_pass_does_not_take_the_scheduler_down`、
  `test_a_failure_outside_the_sweeps_still_does_not_take_the_scheduler_down`。

### 仍未覆盖

- 调度器失败**不重启**：线程不死，所以不需要重启；但若线程因别的原因死掉
  （例如 `SystemExit`），仍无兜底。本轮只处理了 `Exception`。
- 未做多 Core 共享存储下的并发压测。

---

## 压测验证（2026-10-19）

目的：在逼近各项硬性上限的条件下，找出配额失效、状态记录不一致与资源泄漏。
工具：`.scratch/stress.py`，12 个场景，每个场景独立 home 目录，互不影响。
后端：**模拟后端**。本次测的是 AIOS 本身；上游网关的延迟与抖动不在结论范围内。

### 压测前确认的边界

| 项目 | 默认 / 上限 | 来源 |
|---|---|---|
| run 历史 | 512 | `agent/runs/engine.py:95` |
| session 数 | 32 | `agent/sessions/sessions.py:30` |
| 队列 | `max_active_runs` 2 + `queue_limit` 32 | `infra/manifest.py:94` |
| 并发任务 | `max_concurrent_tasks` 默认 1，最大 2 | `infra/manifest.py:116` |
| `model_calls` | 1024（1–65536） | `infra/manifest.py:95` |
| `tool_calls` / `child_runs` | 32 / 32 | 同上 |
| run 超时 | `timeout_ms` 120000 | 同上 |
| 防抖 / 振荡 | `STALL_LIMIT` 8、`OSCILLATION_WINDOW` 12 | `agent/runs/loop.py:74` |

### P1 同一个超时被记成两种终态（已修复）

6 次完全相同的 2 秒超时，得到两种结果：

| 终态 | 错误码 | 次数 |
|---|---|---|
| `failed` | `DEADLINE_EXCEEDED` | 3 / 6 |
| `timed_out` | *（无）* | 3 / 6 |

**根因（初判有误，此处更正）**：最初判断是两个 deadline 检查在竞争同一个时钟。实际上
run 的 `deadline` 与模型调用的 lease TTL 都由同一份剩余时间推导
（`models/tasks.py:190`），是**同一个到期被两个不完全相等的浮点时钟各看一次**——
两者相差微秒级，谁先被 tick 看到就决定了记录结果。

**修复**：`agent/runs/engine.py` 中 `DEADLINE_EXCEEDED` 一律记为
`timed_out` + `DEADLINE_EXCEEDED`；run 自身 deadline 到期时也补写错误码。
错误码已经说明「时间用完了」，状态就不应再随时钟微差摇摆。

**试过并否决的做法**：只在 `time.time() >= row["deadline"]` 时才记 `timed_out`。
这会让结果取决于两个等义时钟之间的微秒差，仍是掷硬币，故不采用。

修复后：6/6 一致。

复现：`.scratch/stress.py timeoutstate`
回归：`tests/test_stress_findings.py::test_one_timeout_is_recorded_the_same_way_every_time`

### P1 预算耗尽会丢弃已生成的正文

预算 2 / 4 / 8 三档，模型调用数**精确等于**预算（从不超支），随后一律
`BUDGET_EXCEEDED`，且 `result` 为空——已经生成并已计费的正文全部丢失。

对比：`max_resume` 耗尽时是**返回部分答案并成功**（见 `tests/test_truncation.py::test_a_resume_is_budgeted_and_bounded`）。
两个几乎相同的停止条件，对调用方答案的结果完全相反。

影响：调用方为已经付过钱的输出买单却拿不到任何东西。

建议：预算停止走与 `max_resume` 相同的降级路径（`loop.should_degrade`），
返回部分答案 + `loop.degraded`，而不是 `failed` 且无结果。

**已修复**：`agent/runs/engine.py` 在 `BUDGET_EXCEEDED` 且 checkpoint 已带 `carried_text`
时，返回该部分答案并标记 `degraded`，同时发 `loop.degraded`；没有正文时仍照常失败，
避免退化成「空成功」。修复后 budget=2/4/8 三档均为 `succeeded` + `degraded=True` +
正文保留，且用量仍精确等于预算。

回归：`tests/test_stress_findings.py::test_a_budget_stop_returns_the_partial_answer_instead_of_nothing`
复现：`.scratch/stress.py budgets`

### P2 重启挂起在途任务而非自动恢复

硬重启（不 `close()`）后，60 个 run 中 17–24 个停在 `paused`。

**不是数据丢失**：全部可通过 `run.resume` 恢复（不可恢复数为 0）。
但车机重启是日常操作，这意味着每次重启都留下一批需要显式收尾的 run。

建议：若产品接受「重启后自动续跑」，把 `paused` 改为在下一个 tick 自动恢复；
若坚持显式恢复，则应在 `run.tree` / 控制台里把「paused」显著标出，
让运维知道有活没干完。

**已修复（只做可观测性一侧）**：`admin.system.metrics` 原先聚合 apps / tasks /
workflows / transfers 四张表，**唯独不含 runs**，所以重启后挂起的任务对运维完全不可见。
现已加入 `states.runs`，并与 `run.list` 的计数做一致性校验。

**刻意不做自动续跑**：`_recover` 挂起在途任务是有意的取舍——断电后盲目重放，
可能重复执行已经产生副作用的工具调用。只有在挂起可见的前提下，这个取舍才安全。
若产品决定要自动续跑，需要先解决副作用去重，那是另一个设计问题。

回归：`tests/test_stress_findings.py::test_metrics_reports_paused_runs_after_a_restart`
复现：`.scratch/stress.py restart`

### P1 run 历史上限会把其他客户端永久挡在门外（已修复）

多进程压测（1 Core + 16 个客户端进程，走 HTTP）暴露：960 次提交里，
**第 512 个之后全部 `HTTP 429 QUOTA_EXCEEDED: run history full`**，成功 512、拒绝 448。

问题不在于拒绝本身——上限是 512，本来就该有界——而在于：

1. 一个长驻客户端填满历史后，其他所有客户端**一直**被挡，直到有人显式 `run.forget`；
2. 错误是 `HTTP 429`，语义上像「限流，请稍后重试」，但实际是历史配额满了，
   按 429 的常规做法退避重试会**永远失败**；
3. 客户端 P95 从 866ms 涨到 4118ms，最长 **25.6 秒**，16 个进程在争抢同一个 512 的池子。

**已修复**：上限改为滚动淘汰最旧的终态 run 树（见 ARC-020 / DDS-025）。
修复后同样 16×60=960 次提交：

| | 修复前 | 客户端自救 | 修复后 |
|---|---|---|---|
| 成功 | 512 | 954 | **960 / 960** |
| 拒绝 | 448 | 0 | **0** |
| 吞吐 | 9.4 runs/s | 4.0 runs/s | **7.1 runs/s** |
| P95 | 4118 ms | 6171 ms | **2913 ms** |
| 最长 | 25635 ms | 61627 ms | 28682 ms |
| Core 内存储 | 512 | 512 | **512**（仍受界） |

中间一列是「让客户端自己回收历史」的方案，能跑通但**明显更差**：每个客户端都要
自己发明淘汰策略，而 `run.list` 只返回最新 100 条，于是它们回收的是「近期窗口」
而非真正的最旧数据——既费 RPC（452 次淘汰）又把 P95 拉长。策略应当在平台侧。

复现：`.scratch/stress_http_clients.py 16 60`
回归：`tests/test_run_history_eviction.py::test_crossing_the_cap_evicts_rather_than_refuses`

### 压测覆盖范围的更正

此前记录的「多进程 / 网络未覆盖」是准确的，但需要补充本次补测：

- **1 Core + N 客户端进程（走 HTTP）**——这是实际拓扑（托管应用进程通过
  `AIOS_ENDPOINT` 调 Core，并不打开数据库），已补测，16 进程 × 60。
- **2 Core 共享一个 SQLite**——不是受支持的拓扑。实测 `PRAGMA integrity_check`
  仍为 `ok`（未损坏），但会出现 `sqlite3.IntegrityError`（幂等键唯一约束冲突）
  与 `database is locked`，失败方式不干净。属于运维误用，未修。

### P1 饱和队列会让 run 永久卡死（已修复）

这是本次全量压测最有价值的发现，而且**在干净进程里可复现**，与并发无关。

复现：单个 Core，提交 242 个 run，根队列饱和在 136（`max_active_runs` 8 +
`queue_limit` 128）。结果：

| | 修复前 | 修复后 |
|---|---|---|
| 最终仍非终态的 run | **114** | **0** |
| 全部 settle 耗时 | 685.8s | 119.2s |
| 模型线程池 | 全程空闲 | 正常 |

根因是 `Runs.tick` 里的**检查顺序**：

```python
elif row["state"] == "queued":
    occupied = ...
    if occupied >= max_active_runs:
        continue            # ← 在这里就跳过了
    ...
if now >= row["deadline"]:
    cancel(..., "timed_out")
```

排不到槽位的 run 在读到自己的 deadline 之前就被 `continue` 掉了。而占着槽位的
run 又要等前面的让位——**彼此互等，谁也走不了**。这不是「慢」，是「死不了」：
不能完成，也不能超时。

**已修复**：把 deadline 检查提到两个准入闸门之前。队列满只影响「什么时候开始」，
不再影响「什么时候必须结束」。

修复后同一次压测里，`burst` 场景出现 `{'succeeded': 426, 'timed_out': 216}`——
216 个超时是**正确**的：它们在队列里等了 120s，deadline 到期就该结束。
但这也暴露一个配置问题见下。

### 遗留问题：`max_active_runs` 与 `queue_limit` 的取值（已处理）

修复把「无限挂起」变成了「成批超时」。方向正确，但没有回答容量问题：
默认 `max_active_runs` 只有 **2**，`queue_limit` **32**，而压测中
`max_active_runs` 提到 8、`queue_limit` 提到 128 时，642 个 run 里仍有 216 个超时。

也就是说队列在设计上就是个**硬准入上限**，不是「尽量多接」。

**已处理**：`max_active_runs` 提到 **32**、`queue_limit` 提到 **256**，
并且与执行容量一起放大（每应用推理并发与租约、全局推理容量同为 32）。
单独放行准入闸门会让 105/200 的提交硬失败——细节见下一节 P1。
实测 200/200 成功，0 拒绝，0 超时。

**仍然成立的一点**：超时对调用方来说是失败，不是排队。
若真实上游有速率限制，应当调低全局 `INFERENCE_CAPACITY`，
而不是调低准入闸门——闸门是「能接多少活」，容量是「能同时干多少活」。

复现：`.scratch/stress.py burst`
回归：`tests/test_queue_starvation.py::test_runs_stuck_behind_a_full_queue_still_time_out`

### P1 准入闸门单独放宽会把等待变成硬失败（已修复）

`max_active_runs` 32 / `queue_limit` 256 单独生效时，**200 次提交里 105 次直接失败**：

```
{'succeeded': 95, 'failed': 105}  {'QUOTA_EXCEEDED': 105}
```

错误信息是 `application inference concurrency exceeded`。原因是放行 32 个 run 之后，
每应用推理并发上限仍是 1，第二个并发调用撞上上限，
而这个上限报的是 `QUOTA_EXCEEDED`——run 层只对 `RESOURCE_BUSY` 重试，
于是**排队被当成了判决**。

**已修复**，三处：

1. 达到每应用推理并发上限改为 `RESOURCE_BUSY`：槽位被占满是「等一会儿」，
   不是「这个请求不合法」。
2. 每应用 `max_concurrent_tasks` 与 `max_leases` 随闸门一起放大（32 / 32），
   否则闸门放行的 run 拿不到执行配额。
3. 全局推理容量与 worker 池从 2 涨到 32：闸门 32 配容量 2 就是 30 个排队 run。

### 并发一放大就暴露的三处竞争（已修复）

worker 从 2 涨到 32 之后，原本罕见的三处竞争变成了可达：

1. **`_finish` 的事务未加锁**——只有 `settle` 取 store 锁，
   `cancel` / `cancel_app` / deadline sweep 直接调用，
   两个线程在同一条 SQLite 连接上各开一个事务。
   A/B 实测：**有锁 0 异常，无锁 31 异常**，且无锁时 run 永远不结束、队列随之堵死。
2. **`submit` 的查重与插入不原子**——两线程都判定键不存在时，
   后插入者撞唯一约束，调用方看到裸的 `sqlite3.IntegrityError`。
3. **`pause` 对已终态 run 抛错**——run 在步骤报错与处理之间结束时，
   异常会逃出调度器。

### 修复后的实测

| 配置 | 结果 | 耗时 |
|---|---|---|
| 旧默认（2/32/2/1/2） | 200/200 成功 | 2.3s |
| 新默认（32/256/32/32/32） | 200/200 成功 | — |
| 只改闸门（32/256，容量仍 2） | 200/200 成功 | 1.7s |

压测 `burst` 场景（200 次提交，驱动式测量）：**200/200 成功，0 拒绝，0 超时**，
峰值积压 127。

### 压测台自身的一个问题（已修）

`burst` 场景原先用 16 个线程每 2ms 轮询一次 `run.get`——约 8000 次/秒的读，
打在同一把要串行化的锁上。**观察者成了负载**：平台实际能跑到约 170 runs/s，
而带轮询的测量只有 0.5 runs/s，于是大量 run 被误判成超时。
场景改为直接驱动调度器、最后一次性读结果。

这解释了此前「扩容后超时反而变多」的现象：不是平台退步，是测量方式失真。

复现：`.scratch/stress.py burst`
回归：`tests/test_capacity_limits.py::test_a_busy_slot_is_a_wait_and_not_a_verdict`

### 忙等待的收口（已修复）

全仓 19 处 `for _ in range(N)` 形态的等待没有 sleep，会饿死工作线程。
其中一个在压测复跑时以 `workflow run never finished` 的形式暴露出来。

改写脚本本身也有教训：上一版脚本的「跳过循环」步骤在找不到 `self.fail` 时
会一路跑到文件末尾，**吞掉了三个测试文件的后半部分**。这一版加了四道保险——
跳过范围只限循环体、行数变动超过阈值即放弃、写回前 `ast` 解析、
解析失败保留原文件——并且其中一道在第一次运行时就拦下了
`test_execution_loop.py`（它的循环体里多一行 `core.tick()`），没有落坏文件。

复现：`.scratch/scan_waits2.py`（扫描残留）、`tests/test_core.py::wait_settled`

### 本轮验证为正确的部分

| 项目 | 结果 |
|---|---|
| run 历史上限 | 恰好 512 后 `QUOTA_EXCEEDED`；`run.forget` 后可再提交 |
| session 上限 | 恰好 32 后 `QUOTA_EXCEEDED` |
| 队列上限 | 峰值积压恰好 136 = `max_active_runs` 8 + `queue_limit` 128 |
| 预算预留 | budget=2/4/8 → used=2/4/8，**零超支** |
| 取消风暴 | 20 次并发取消后，存活子 run = 0（无孤儿） |
| 8 线程并发 | 200 提交 / 0 错误 / 0 重复幂等键 / 无死锁 |
| 延迟 | P50 12.5ms · P95 16.5ms · P99 18.2ms · max 27ms |
| 存储增长 | ~3.3 KB/run，4 条事件/run，事件载荷 891B |
| 事件不含生成正文 | 通过（NFR-010 成立） |
| deadline 精度 | 声明 2s，实测 2.0s |

### 明确边界（本轮未覆盖）

- **上游真实行为**：全程模拟后端。上游 429/502、超时、流式中断均未压。
- **真实并发**：只有 `threads` 场景用真线程；其余场景单线程 dispatch，
  不反映真实锁竞争与调度抖动。
- **多进程 / 网络**：单进程 SQLite，未压多 Core 共享存储。
- **组合运行偶发卡死**：12 个场景同进程一起跑有时会停住（疑似 deadline 场景遗留的
  睡眠线程与 Windows 文件锁），单独跑每个场景均正常。未确证其根因，
  但它与 P1-1 竞争同一段 deadline 逻辑，可能相关。
- **一个被证伪的假设**：曾怀疑「超时后被遗弃的后端调用仍占用并发许可」。
  实测许可在 deadline 时即释放，新任务 0.0s 完成。但已确认
  **deadline 只停止等待、不中断后端调用**（线程从 +2s 跑到 +12s）。


## P0–P2 当前验证（2026-10-09）

环境：Windows、Python 3.11、`jsonschema`、`pypdf`。项目已 `pip install -e .`
（未安装时托管进程子解释器无法 `import aios`，`tools.managed_smoke` 会失败）。
真实模型：`.aios/models.json` 指向 Volcengine Ark `glm-5.3`（真实推理，非模拟）。

### 自动化测试

- `python -m unittest discover -s tests`：**654 项，9 项失败**（skipped 数量随本地模型
  端点可达性在 1–3 之间浮动）。9 项失败均与本仓库代码无关：
  - 8 项在 `tests/test_releases.py` / `tests/test_android_host.py`：环境未安装
    `cryptography`（`pip install vehicle-aios[release]`），Ed25519 签名不可用；
  - 1 项在 `tests/test_platform.py`：`INVALID_DOCUMENT: PDF extraction failed or
    exceeded budget`。（当时记为本地 `pypdf` 版本问题；2026-10-23 查明根因是
    DDS-040，与本仓库代码有关。）
- `python -m tools.smoke`：三个示例应用端到端通过。
- `python -m tools.managed_smoke`：签名打包、HTTP 部署、真实子进程、跨应用工作流、停止回收通过。
- 专项覆盖：
  | 能力 | 测试文件 | 项数 |
  |---|---|---|
  | P0 治理三件套（护栏/审批门/钩子） | `tests/test_governance.py` | 37 |
  | P1 显式推理工具 | `tests/test_reasoning_tools.py` | 8 |
  | P1 上下文压缩 | `tests/test_context_compaction.py` | 10 |
  | P1 调度器 | `tests/test_scheduler.py` | 16 |
  | P2 学习 | `tests/test_learning.py` | 15 |
  | P2 评测数据集与趋势（含 SDK 门面） | `tests/test_evaluation_trends.py` | 20 |
  | P2 网络预算/计量/离线队列 | `tests/test_network.py` | 15 |
  | P2 存储迁移 v3→v4 | `tests/test_migration.py` | 4 |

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