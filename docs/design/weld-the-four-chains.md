# 焊四条链:详细设计(DDS-055..060)

**来源**:2026-10-24 实码复核对 `docs/aios-vs-open-aios-gap.md` 三梯队的验收复核。
第一梯队骨架已落地(包/状态机/预算/驱逐/协议槽),但四条链之间没有焊接:

1. SSE 晚开流丢 delta(实测缺陷,714 项中 1 失败)——DDS-055;
2. 供给链不查驻留链(submit 不知道模型是否 loaded)——DDS-056;
3. `npu.session` 无人认领(load 不 acquire 租约)——DDS-057;
4. 驱逐链无 tick 驱动(`evict_to_budget` 零调用点)——DDS-058;
5. 模型包 16 MiB 上限沿用 app 包,真权重装不进——DDS-059;
6. 真引擎闭环未验证(llama.cpp server 路径无实测数字)——DDS-060。

### DDS-055 详细设计:SSE 晚开流的 delta 补发

- **实现**:ARC-024(既有)
- **文件 / 符号**:`aios/interface/stream.py::stream_response`
- **问题**:流打开时任务已终态走早退路径,只发 `done` 不补 `delta`——
  违背模块承诺「流式调用方看到与轮询方完全一致的帧序」(DDS-045)。
  `tests/test_stream.py::test_stream_frames_match_the_polled_stream` 实测复现:
  流入参 `[]`,轮询 `['[AIOS held] ', 'hello']`。
- **处理步骤**:
  1. **删除早退路径**,只有一个循环:首轮从 `cursor=0` 全量扫 `task.delta`,
     已产生的 delta 在首轮回放;任务已终态时终态检查在同一轮内命中,发 done 返回。
  2. 仪器化复现(向 stream loop 写 pass 日志)后定位**真正根因**——不是早退路径:
     worker 在 handler 同一轮的 `SELECT`(读到 0 行)与终态读(读到 succeeded)之间
     写完两个 delta 并完成,**终态分支与 delta 扫描互相错过**。修复:终态命中时,
     发 done 之前对该 task 再做一次 `seq>cursor` 的补扫。
  3. 同时修掉初版的双发缺陷(循环外补发一遍、循环内又从 0 重扫):统一 `cursor`,
     补发与续流是一条路径。
- **异常与边界**:
  | 情形 | 行为 | 错误码 |
  |---|---|---|
  | 晚开流、任务已终态 | 回放全部 delta → done | — |
  | 晚开流、任务在途 | 回放已有 delta → 继续流 | — |
  | 终态与 delta 写入竞态 | 终态分支内补扫,不丢帧 | — |
  | 连接中断 | BrokenPipe 由 HTTP handler 关闭 | — |
- **测试用例**:
  - `tests/test_stream.py::test_late_stream_of_a_settled_task_replays_deltas_then_done`(新)
  - 既有 5 项全过;套件 5 连跑无 flake。

### DDS-056 详细设计:供给链查驻留链(submit × instance)

- **实现**:ARC-023(既有)
- **文件 / 符号**:`aios/models/tasks.py::AIRuntime.select_backend`;`aios/models/manager.py::ModelManager.unload`
- **问题**:`select_backend` 只查 profile 注册表,不查实例链;unload 一个正被 serve 的
  模型静默成功,submit 一个未 load 的模型也静默走非驻留路径——residency 是平行记账链。
- **处理步骤**:
  1. `ModelManager` 增 `resident(model)` 查询(loaded 即驻留);
  2. `select_backend(profile)` 增驻留耦合:profile 显式绑定包名(模型名)时,
     未驻留抛 `MODEL_NOT_RESIDENT`(错误码,可操作:先 `admin.model.instance.load`);
  3. `unload` 增占用查询:`AIRuntime.active` 中有以该 backend 为宿主的活动任务时,
     非 force 拒绝 `INVALID_STATE`(与 foreground 语义一致:不静默抽走正在服务的显存);
  4. 默认 profile(`default`/`generation`/`embedding` 别名)与未绑定包的 profile 不受约束
     ——驻留是显式选择,不是全局开关。
- **异常与边界**:
  | 情形 | 行为 | 错误码 |
  |---|---|---|
  | submit 未驻留的显式绑定 profile | 拒绝,提示 load | `MODEL_NOT_RESIDENT` |
  | unload 正被 serve 的模型(非 force) | 拒绝 | `INVALID_STATE` |
  | unload 正被 serve 的模型(force) | 允许;在途任务的下一次模型调用失败并可见 | — |
  | profile 无包绑定 | 不查驻留(现状语义) | — |
- **测试用例**:
  - `tests/test_model_packages.py::test_submit_refuses_an_unresident_bound_profile`(新)
  - `tests/test_model_packages.py::test_unload_of_a_serving_model_requires_force`(新)

### DDS-057 详细设计:load 时 acquire npu.session 租约

- **实现**:ARC-023
- **文件 / 符号**:`aios/models/manager.py::ModelManager.load`/`unload`;`aios/control/broker.py::ResourceBroker`
- **问题**:`npu.session` 只在 manifest 声明与 `system.support` 自报;没有运行路径 acquire。
- **处理步骤**:
  1. `ModelManager.load` 在预算强制**之后**向 broker acquire 一个 `npu.session` 租约
     (app 身份 = 安装期 governance/admin 调用方;`ai.generate` 权限检查沿用 broker 既有规则);
  2. 租约进 `leases` 表,deadline = ttl(缺省 3600s)——broker sweep 到期释放;
  3. `unload`/预算驱逐时 release 对应租约(`model.evicted`/`model.unloaded` 事件同源);
  4. 载入超容量时失败路径必须 release 已 acquire 的租约,不留孤儿。
- **异常与边界**:
  | 情形 | 行为 | 错误码 |
  |---|---|---|
  | npu.session 容量满(8 个上下文) | load 拒绝,显存预算仍未触及 | `RESOURCE_BUSY` |
  | 租约到期,sweep 释放 | 实例仍在(语义:加速器上下文被回收,驻留记录保留) | — |
  | acquire 成功但后续 load 失败 | release,不留孤儿租约 | — |
  | broker 不可用 | load 拒绝(预算与租约是同一扇门的两半) | — |
- **测试用例**:
  - `tests/test_model_packages.py::test_load_acquires_a_npu_session_lease`(新;含 unload 释放断言)
  - `tests/test_model_packages.py::test_exhausted_npu_sessions_refuse_load`(新)

### DDS-058 详细设计:驱逐链进调度 tick

- **实现**:ARC-023
- **文件 / 符号**:`aios/models/manager.py::ModelManager.evict_to_budget`;`aios/control/core.py::Core.tick`
- **问题**:`evict_to_budget` 零调用点;预算只在 load 时强制,运行期压力(residency
  budget 被调小)不会触发驱逐。
- **处理步骤**:
  1. `Core.tick` 的 sweep 元组增 `self.model_manager.evict_to_budget`,独立 try/except
     (单一子系统失败不拖累其余 sweep——既有的独立 sweep 纪律);
  2. `evict_to_budget` 维持「tick 永不 force 驱逐」语义:超预算是压力,不是判决;
  3. 驱逐产生的 `model.evicted` 事件已有,无需新增。
- **异常与边界**:
  | 情形 | 行为 | 错误码 |
  |---|---|---|
  | 预算被调小、超限 | 下一次 tick 驱逐低级实例至预算内 | — |
  | 只剩 foreground 且超限 | tick 不动它(永不 force) | — |
  | 驱逐异常 | 记入 scheduler 失败计数,不中断其余 sweep | — |
- **测试用例**:
  - `tests/test_model_packages.py::test_runtime_budget_shrink_drives_tick_eviction`(新)

### DDS-059 详细设计:模型包上限与 app 包解耦

- **实现**:ARC-023
- **文件 / 符号**:`aios/infra/package/bundle.py::MAX_PACKAGE`;`aios/models/packages.py`
- **问题**:`MAX_PACKAGE=16MiB` 同时约束 app 包与模型 blob;真权重(哪怕 2B Q4)装不进,
  packages.py 的 docstring 自己写了「real model weights ride outside this path」。
- **处理步骤**:
  1. `bundle.py` 增 `MAX_MODEL_PACKAGE = 2 GiB`(app 包维持 16 MiB 不动);
  2. `read_model_package`/`pack_model` 走模型上限;`require` 消息区分两种包;
  3. HTTP 上传体上限(`http.py` 的 17 MiB)只服务 app 包安装路径,模型包经文件路径
     或独立 admin 端点安装(本 build 先走 admin.file 安装路径,体上限另调)。
- **异常与边界**:
  | 情形 | 行为 | 错误码 |
  |---|---|---|
  | 模型包 ≤ 2 GiB | 接受 | — |
  | 模型包 > 2 GiB | 拒绝 | `INVALID_ARGUMENT` |
  | app 包 > 16 MiB | 拒绝(不变) | `INVALID_ARGUMENT` |
  | HTTP 体超限 | 拒绝(不变) | — |
- **测试用例**:
  - `tests/test_model_packages.py::test_model_package_limit_is_not_the_app_limit`(新)

### DDS-060 详细设计:真引擎闭环验证(llama.cpp server)

- **实现**:ARC-023(验证性质,不新增代码语义)
- **文件 / 符号**:`aios/models/profiles.py::ModelProfiles.register`;`docs/verification.md`
- **问题**:LLM 供给只有 fixture/inline-local/远端 OpenAI;本地真引擎(llama.cpp server
  是 OpenAI 兼容的)从未被注册实测——「本地推理后端接口位」有了,「有没有人走过」没有。
- **处理步骤**:
  1. 本机起 llama.cpp server(或 `llama-server`),`admin.model.register` 注册
     openai profile 指向 `http://127.0.0.1:<port>/v1`;
  2. 跑 `ai.generate`(非流式 + `stream=True` 两路),记录首 token 延迟与吞吐;
  3. 数字写入 `docs/verification.md`;若无环境,把「如何接」写清并明确这是环境限制
     而非功能缺失(`system.support` 的 `generation_streaming` 已按 backend 能力自报)。
- **异常与边界**:
  | 情形 | 行为 |
  |---|---|
  | 本机无 llama.cpp | 文档化跳过;以 inline-local 闭环为准 |
  | 端点不可达 | `MODEL_UNAVAILABLE`(既有路径) |
- **测试用例**:无新单测(环境验证);既有 `tests/test_model_categories.py` 覆盖注册路径。
