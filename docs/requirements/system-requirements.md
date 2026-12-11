# 系统需求

本文件是系统需求的唯一登记处。每条需求可独立验收，编号一经分配不复用、不重排。

**当前批次：长输出防截断（思考型模型）**。批次起点见下方「批次说明」。

---

## 批次说明：长输出防截断（GLM5.3 / DeepSeek V4 类思考模型）

思考型模型把 `max_tokens` 配额同时消耗在 `reasoning_content` 与 `content` 上。因此一个
「输出 8 万字报告」的请求，若只给 8 万配额，实际回答只拿到约一半甚至为零——现象上与普通模型
不同，成因也不同。本批次的需求针对这一类模型（`reasoning_content` 非空即判定为思考模型）。

平台现状与缺口（基于代码现状，非推测）：

| 能力 | 现状 | 位置 |
| --- | --- | --- |
| `reasoning_content` 解析 | **已有** | `models/backends.py` `stream_generate` / `agent_step` |
| `reasoning_tokens` 统计 | **已有** | `models/backends.py` `usage.completion_tokens_details` |
| reasoning-only 耗尽预算 → 可执行错误 | **已有** | `models/backends.py::_require_content` |
| `finish_reason` 透传 | **缺失** | backend 层 0 处引用 |
| 截断检测 | **缺失** | 只能靠「内容为空」间接推断 |
| 断点续写 | **缺失** | 无 |
| 显式 `max_tokens` 上限声明 | **缺失** | `tasks.py` 硬编码 `1..4096` |
| `reasoning_effort` 透传 | **缺失** | `SUBMIT_FIELDS` 无此项 |

**已否决的方案**（不在本批次实施，理由见 `docs/architecture/decisions/ADR-006-*`）：
- 新建 `TaskSplitter` 编排器 —— 与既有声明式 DAG 重复，且违反 AGENTS.md「工作流只允许声明式
  DAG + 白名单方法」。任务拆分解为 DAG 节点，本批次只补 run 层的能力。
- 新建 `LlmClient` —— 与 `models/gateway.py` 重复。
- 新建独立配额体系 —— 与 run 层既有 `budget/usage` 重复。

---

### SYS-003 系统需求：平台必须能区分「回答正常结束」与「因配额耗尽被截断」
- **来源**：思考模型的回答在半句话中间消失，run 记为 `succeeded`，调用方拿到残缺文本却无任何信号；`docs/verification.md` 与用户实测均出现该现象
- **描述**：模型返回后，平台必须保留供应商返回的停止原因，使「预算耗尽」成为可判定的事实，而不是靠「内容为空」反推
- **验收要点**：
  - 一次模型调用结束后，`finish_reason` 在平台内可读且原样保留供应商取值
  - `finish_reason` 报告配额耗尽时，**内容非空**的调用同样被标记为截断（这是当前完全漏判的情形）
  - 供应商未返回该字段时，平台不得臆造取值，按「未知」处理
- **优先级**：必须

### SYS-004 系统需求：被截断的输出必须可以续写完成，而不是整轮失败
- **来源**：一次 8 万字报告在 6000 token 处被截断，平台只能报错，用户必须重新提问并重新消耗全部推理成本
- **描述**：对同一逻辑步骤，平台在检测到截断后必须能够保留已生成内容并自动续写，最终返回完整结果或明确的失败原因
- **验收要点**：
  - 截断后续写，最终 `content` 长度大于单次配额，且逻辑上连续（不重复、不丢段）
  - 续写轮次有上限；达上限仍截断时返回可执行错误，而非静默返回残缺文本
  - 续写不重复计费为多次「新的任务」：同一逻辑步骤的多次调用在预算上按一次计入该步骤的额度，但物理消耗如实记录
- **优先级**：必须

### SYS-005 系统需求：模型输出额度必须由平台按声明上限校验，而非仅接受调用方传入值
- **来源**：思考模型需要远超 `4096` 的 `max_tokens`，而 `tasks.py` 将其硬限制在 `1..4096`，长输出任务根本无法表达
- **描述**：平台必须按模型档案声明的输出上限校验并传递输出额度，超出上限在提交时拒绝
- **验收要点**：
  - 超过模型声明上限的 `max_tokens` 在**提交时**即被拒绝，不消耗一次模型调用
  - 思考模型可请求的额度显著高于非思考模型，且上限来自模型档案声明而非代码常量
  - 未声明上限的模型保持现有行为
- **优先级**：必须

### SYS-006 系统需求：单次请求的总上下文占用必须与输出额度分开校验
- **来源**：长会话续写时，输入（历史 + 已生成内容 + 续写指令）会挤占总窗口；此时即使输出额度充足也会被截断，且症状与配额截断相同
- **描述**：平台必须独立校验输入占用与输出额度，并在输入触及总窗口阈值时给出与输出截断可区分的原因
- **验收要点**：
  - 输入占用触及阈值时，报错明确指向输入侧，不与「输出配额耗尽」混淆
  - 续写前必须重新校验输入占用，触及阈值时降级而非继续请求
  - 两类失败在事件与错误码上可区分
- **优先级**：应该

### SYS-007 系统需求：思考强度必须可控，且不得成为截断的隐性成因
- **来源**：同一提示在高思考档下耗尽配额、在低档下正常完成，差异无法从现有观测中解释
- **描述**：平台必须支持按业务配置选择思考强度，并将该选择透传给供应商，同时记录实际消耗的思考 token 供后续校准
- **验收要点**：
  - 思考强度作为参数透传到供应商请求；供应商不支持该参数时不发送
  - 每次调用记录实际 `reasoning_tokens`，可用于校准预估系数
  - 未指定时保持当前默认行为，不改变既有调用
- **优先级**：应该

### SYS-008 系统需求：思考模型的输出上限必须由模型档案决定，而非平台写死的常数
- **来源**：同上第二阶段治理（参数预算控制）
- **描述**：调用方请求的输出 token 上限以所选模型档案声明的 `max_output_tokens` 为准，档案未声明时回落到平台默认（128K）
- **验收要点**：
  - 档案声明 131072 时，run 层允许请求 100000，不再在提交前被平台默认值拒
  - run 层与模型层使用同一个上限数值，不出现「一层放行、另一层拒绝」
  - 档案未声明时行为与本需求之前完全一致
- **优先级**：必须

### SYS-009 系统需求：思考强度必须能从资产声明，并在档案不支持时被显式拒绝
- **来源**：同上第二阶段治理（参数预算控制）
- **描述**：`reasoning_effort` 可在资产、DAG 节点、run 请求三级声明；调用方显式指定而模型档案未声明 reasoning 能力时，平台必须在提交前拒绝而非静默丢弃
- **验收要点**：
  - 三级优先级可验证：run 请求覆盖资产声明
  - 档案未声明 `reasoning` 能力 + 显式请求 → `NOT_SUPPORTED`，信息含档案名与缺失能力
  - 档案已声明但 backend 无该参数 → 不发送、不报错
  - 三者都未声明 → 请求体与本需求之前逐字节一致
- **优先级**：必须

### SYS-010 系统需求：平台应提供可选的输出预算指令以压缩无效思考
- **来源**：同上第二阶段治理（Prompt 约束）
- **描述**：平台提供一组针对无效思考的预算指令，资产显式声明后追加到 system 消息；未声明则行为完全不变
- **验收要点**：
  - 未声明 `budget_directives` 的资产，请求体与本需求之前一致
  - 声明后指令以固定顺序追加在平台不变式之后，渲染结果可由 id + digest 复现
  - 未知指令名在注册期被拒
  - 平台明确不保证指令被模型遵守，本需求不得被描述为「保证不截断」
- **优先级**：应该

### SYS-011 系统需求：长任务应能自动拆解为多个子任务完成
- **来源**：同上第二阶段治理（任务拆解）
- **描述**：资产声明允许拆分后，当某次模型调用以 `finish_reason=length` 截断时，平台依据该证据生成计划，把该节点展开为多个子 run 执行并合并，不需要作者预先手写 N 个节点
- **验收要点**：
  - 仅在截断证据存在时触发，不做事前长度猜测
  - 拆出的子 run 与既有子 run 同源：同一凭据、同一预算记账、同一取消级联
  - 合并默认不调用模型
  - 拆分递归层数有显式上限，默认 1
  - 被浪费的探针 token 数记入 usage 与事件
- **优先级**：应该

### SYS-012 系统需求：截断治理必须能在平台自带的模拟路径上被验证
- **来源**：同上第二阶段治理（截断检测）
- **描述**：平台自带的 fixture / simulator 模型后端必须回传 `finish_reason`，使截断与续写路径可被端到端冒烟覆盖
- **验收要点**：
  - fixture 后端在未配置截断时返回 `finish_reason: "stop"`
  - 可配置为 `length` 以在冒烟中构造截断场景
  - 冒烟脚本存在覆盖截断续写的用例
- **优先级**：应该

### SYS-013 系统需求：模型把预算全部用于推理而返回空内容时，平台必须在 run 内自行恢复
- **来源**：第三阶段治理（空回答恢复）
- **描述**：当一次模型调用以 `finish_reason=length` 与空正文结束时，若 run 声明了 `empty_retries`，平台应自动以加倍的输出预算重试，而不是让 run 失败并依赖运维手工调大 `max_tokens`
- **验收要点**：
  - 首次调用空回答 → 以双倍预算重试 → 成功，事件 `model.empty_retried` 带 from/to 预算
  - 重试次数有上界（默认 0 即关闭，上限 3）
  - 预算到达档案上限仍无增长时停止，并保留原失败
  - 空回答一律不得被报告为「成功的空结果」
- **优先级**：应该

### SYS-014 系统需求：续写失败不得丢弃已产出的部分答案
- **来源**：第三阶段治理（真实模型观测到的回归）
- **描述**：断点续写的后续轮次若返回空内容，平台必须保留此前轮次已产出并已付费的文本，以降级结果返回，而不是让整个 run 失败
- **验收要点**：
  - 第一轮截断产出文本、续写轮空回答 → run 成功、`degraded=True`、原文本在结果中
  - 事件 `model.resume_empty` 记录保留的字符数
  - 正常续写（后续轮有正文）行为不变
- **优先级**：必须

### SYS-015 系统需求：截断治理必须对 agent 路径可达
- **来源**：第三阶段治理（agent 路径覆盖）
- **描述**：任务拆解与断点续写必须能在 agent 的模型调用上触发，不能只对 workflow DAG 的 `model` 节点生效
- **验收要点**：
  - agent 定义的 `split` 声明能在截断后展开子任务
  - agent 的 `max_resume` 能在截断后续写
  - DAG 节点与 agent 走同一份实现
- **优先级**：必须

---

---

---

## 批次边界

**本批次不实施**：任务自动拆分（由既有声明式 DAG 承担，见 ADR-006）、Prompt 模板分档
（由既有 `agent/prompts/` 承担）、流式断点续写（先做非流式，流式的断点位置需要额外协议设计）。

**验收口径**：以 GLM5.3 / GLM5.3-Flash / DeepSeek V4 的 OpenAI 兼容响应为基准；测试用桩后端
构造 `finish_reason=length` 的响应，不依赖真实凭据。

---

## 历史批次

### SYS-001 系统需求：agent 无需额外询问即可获知可用数据源的路径约定
- **来源**：用户在 chat_demo 中提问空气质量，agent 只能先调 `builtin.network.status` 才发现路径形状，白耗一整轮模型调用
- **描述**：agent 启动时必须已经掌握本次运行被授权使用的网络服务及其路径约定，不需要为"发现"而额外调用工具
- **验收要点**：
  - 一次需要联网回答的 agent 运行中，`builtin.network.status` 不再是必经调用
  - 注入的路径约定出现在模型可见上下文里，且被标记为不可信数据
- **优先级**：应该

> **2026-10-09 修订**：本条原设计为在 `build_context` 注入服务约定，触及 `prompt/`、`services/steps/`、
> `services/bus.py` 三个核心文件。评审意见是改动面过大、要求无侵入。现改为**不改平台**，
> 由 Skill 在定义中固化调用形状（见 SYS-002 的方案），使模型拿到的是"一次带输入 schema 的 Skill 调用"
> 而不是"先发现再拼路径"，同样消除了发现轮次。本条保留为需求记录，实现方式以 DDS-001 为准。

### SYS-002 系统需求：agent 能查询城市空气质量并给出结构化数值
- **来源**：用户提问"查询 PM2.5 和 AQI 数值"，唯一声明的服务 `wttr` 不提供空气质量指标，agent 只能拒答
- **描述**：平台必须提供把「城市 → 空气质量数值」收敛为一个工具调用的能力，使 agent 不必自行拼装外部 API 路径
- **验收要点**：
  - 输入城市名（或经纬度）可返回 PM2.5 与 AQI 数值
  - 城市名由平台侧解析为坐标，模型不接触坐标换算
  - 未配置端点时报错可执行，而不是空结果或臆测数值
- **优先级**：必须

---

## 澄清记录

| 问题 | 结论 |
| --- | --- |
| 是否引入开放网页搜索 | 否。检索边界仍为清单声明服务 + GET 代理 + 路径约定，这是 `contracts/05` 的安全不变式 |
| 外部 API 端点写死在代码里 | 否。端点与路径模板由管理员配置，代码不硬编码供应商契约（见 ADR-004） |
| 是否新增权限 | 否。工具复用 `network.request`，并按既有 per-service 白名单要求清单声明 |

---

### SYS-016 系统需求：agent 可通过内建工具检索平台知识库
- **来源**：用户指定「agent 接入 RAG 选择方案 1，新增加 PLATFORM_TOOLS 工具 rag.* 和 knowledge.*」
- **描述**：平台内建的 `PLATFORM_TOOLS` 只暴露车辆、网络、音频、摄像头、artifact、capability，
  不含任何知识库检索能力；agent 因此无法自主检索，只能由 workflow 预先把检索结果塞进提示词
- **验收要点**：
  - agent 定义中列出知识库工具后，`tools.list` 可见，且仅当应用同时持有全部所需权限时可见
  - agent 调用检索工具后，模型的下一轮输入中含实际命中片段，而非 run 描述符
  - 工具返回的每条命中可回溯到 `document_id` 与 `revision`
- **优先级**：应该

### SYS-017 系统需求：知识库工具必须等待检索 run 收敛后再返回
- **来源**：SYS-016
- **描述**：`rag.retrieve` / `knowledge.retrieve` 是 run 型方法，直接绑定为工具时
  `tool.py` 拿到的是 `{"state":"queued","result":null}`，模型看不到任何检索结果
- **验收要点**：
  - 工具调用不返回 `result: null`
  - 检索 run 失败时，工具以 `TOOL_FAILED` 失败并携带原始错误码，不静默返回空结果
  - 源文档被撤销时，工具结果标记为已失效，模型可据此知道证据已不可用
- **优先级**：必须

### SYS-018 系统需求：agent 需能自行发现可检索的集合
- **来源**：SYS-016
- **描述**：检索工具要求调用方给出 `collection_ids`，agent 若无法列出集合则无从选择
- **验收要点**：agent 可通过工具列出当前应用的集合名称与 id
- **优先级**：应该

### SYS-019 系统需求：上游瞬时故障不得直接终结一次已完成多步工作的任务
- **来源**：真实故障 `run.ba888917dbf3424aacd6954accccb760`（agent 执行"成都天气+空气+周边游"，第 3 次模型调用上游挂起约 109s，run 判 `DEADLINE_EXCEEDED`，此前已完成的 6 次工具调用与 2 轮模型调用全部作废）
- **描述**：模型或网络的一次瞬时故障，不得使已经取得实质进展的 agent run 直接失败
- **验收要点**：注入一次 `DEADLINE_EXCEEDED` 后 run 仍能到达 `succeeded`；注入两次则 run 失败；单次模型调用最多 2 次尝试；`QUOTA_EXCEEDED` 等确定性拒绝 0 次重试
- **优先级**：必须

### SYS-020 系统需求：失败原因必须能从运行记录直接读出
- **来源**：同一故障的界面表现——真实错误码为 `DEADLINE_EXCEEDED`，界面却显示 `model request did not succeed`
- **描述**：run 失败时，错误码与错误信息都必须出现在 run 记录中，不得被通用文案替换
- **验收要点**：无 message 的错误码在 `run.error.message` 中仍能读到该码；不得出现不含错误码的兜底文案
- **优先级**：必须

---

## 批次说明：AI 资源内核与 OS 下半层（三梯队补齐,2026-10-23）

目标:把 AIOS 从「车载 AI 控制面」推进到「寄居式 AI-native 操作系统」。差距定位见
`docs/aios-vs-open-aios-gap.md`;三个梯队 16 项中,本轮实施 12 项(其余 4 项为生态/低优先)。

核心判据:**模型是否被 OS 当作一等资源管理**(对标 Apple AICore / Windows Phi Silica /
Android AICore 的系统服务形态)。设计来源全部是行业收敛形态,不发明新抽象:
模型包 = Ollama blob+manifest 式;生命周期 = Triton model management 式;
驱逐 = vLLM sleep mode 式;NPU 租约 = QNN setPowerConfig 语义的 OS 层重建;
进程托管 = manifest→宿主原语的单一翻译层。

### SYS-021 系统需求:模型包必须是内容寻址、可签名、可校验的一等资源
- **来源**:差距分析第一梯队第 1 项;现状 grep `model.package|gguf` 零命中,`contracts/04` 自认"当前 HTTP 模型后端不加载模型包"
- **描述**:模型包(packaged model)以 manifest 描述参数量/量化/license/target_soc/sha256,
  blob 内容寻址存储,Ed25519 发布者签名沿用既有 trust_keys 体系
- **验收要点**:
  - `admin.model.package.install` 校验 manifest、文件散列与签名;篡改 → `INTEGRITY_ERROR`
  - 未信任的发布者 → `UNTRUSTED_PUBLISHER`(与 apps 同规则)
  - 包路径穿越/符号链接/重复条目被拒
  - `admin.model.package.list` / `remove`;remove 仅允许移除未装载的包
- **优先级**:必须

### SYS-022 系统需求:模型实例有显式装载生命周期与状态机
- **来源**:差距分析第一梯队第 2 项;对标 Triton explicit model control
- **描述**:模型包可 load/unload/status,状态机 `unloaded→loading→loaded→unloading`,
  load 可带覆盖参数,预热是 API 的一部分
- **验收要点**:
  - load→loaded→unload→unloaded 全链路;unload 后资源计数归零
  - `admin.model.instance.list` 报告每个实例的包、状态、租约数、驻留字节
  - 重复 load 幂等;load 不存在的包 → `NOT_FOUND`
- **优先级**:必须

### SYS-023 系统需求:本地推理后端是可插拔接口位,fixture/OpenAI/本地同一测试集通过
- **来源**:差距分析第一梯队第 3 项;现状 `create_backend` 实际只有 OpenAI-compatible 一条路
- **描述**:定义 `LocalInferenceBackend` 协议(与 `VehicleAdapter` 同形):name/revision/capabilities/
  generate/generate_messages/embed/stream_generate/agent_step,**并由内存内的 `InlineLocalBackend`
  提供参考实现**(测试与开发用,不引入 llama.cpp 等重依赖);行业引擎(llama.cpp/Genie)按同一协议接入
- **验收要点**:
  - 三种后端(fixture/openai/inline-local)走同一套测试语义
  - `local` profile 经 `admin.model.configure kind=local` 注册并被 `ai.generate` 选中
  - 协议缺方法 → `NOT_SUPPORTED`,不伪造
- **优先级**:必须

### SYS-024 系统需求:真实语音适配器作为设备注入,模拟器退为默认
- **来源**:差距分析第一梯队第 4 项;现状 `SimulatedMedia` 硬编码返回
- **描述**:与 `VehicleAdapter` 同构的 `AudioAdapter` Protocol(transcribe/synthesize),
  注入后 `audio.recognize`/`audio.speak` 走真实引擎;未注入保持模拟并**自报 simulated**
- **验收要点**:
  - 注入的适配器收到 audio 输入并返回 transcript;`quality != simulated`
  - 未注入时读值 `quality == simulated` 且 `system.support` 报 `media: simulator`
  - 适配器异常 → `AUDIO_BACKEND_FAILED`,不吞
- **优先级**:应该

### SYS-025 系统需求:broker 增加可枚举资源类别,NPU 会话按租约授予
- **来源**:差距分析第一梯队第 5 项;现状 RESOURCES 仅 4 类,无 GPU/NPU 计量
- **描述**:`npu.session` 成为 broker 资源类别:容量可配、可按 profile 准入、到期自动驱逐、
  与低电量/热门禁联动
- **验收要点**:
  - acquire/renew/release 全链路;超容量 → `RESOURCE_BUSY`
  - 低电量(<20%)时 background 的 npu 租约被 sweep 回收
  - 租约到期驱逐时发生 `resource.revoked` 事件
- **优先级**:必须

### SYS-026 系统需求:多模型驻留有显式预算与分级驱逐
- **来源**:差距分析第一梯队第 6 项;对标 vLLM sleep mode level1/level2
- **描述**:模型实例声明 `weights_bytes/kv_cache_bytes`,平台驻留总预算可配;超限时按
  profile 等级(unloaded < idle < background < foreground)驱逐低级别实例,驱逐可见
- **验收要点**:
  - 驻留超预算 → 最低级别实例被驱逐并记录 `model.evicted`
  - foreground 实例不驱逐 idle 之外更高优先级;预算内零驱逐
- **优先级**:应该

### SYS-027 系统需求:应用进程托管由 manifest 驱动,三种宿主等价可声明
- **来源**:差距分析第二梯队第 7 项;`aios-app@.service` 自注 "not yet driven by manifest installation"
- **描述**:安装清单声明 runtime 资源(memory_limit_mb/cpu_quota_percent/tasks_limit)后,
  systemd 宿主自动生成预算属性,development 宿主用 rlimit 等价强制,Android 宿主显式报告不支持
- **验收要点**:
  - development 模式安装带预算 manifest → 进程受 rlimit 限制(内存/cpu)
  - system.metrics 报告每个受管进程的预算生效来源
  - Android guest 不伪造预算,显式 `process_budgets: false`
- **优先级**:必须

### SYS-028 系统需求:流式输出有 SSE 数据平面
- **来源**:差距分析第二梯队第 8 项;现状 http.py 只有一次性 JSON 响应;`stream_generate` 已有但到达不了端外
- **描述**:新增 `POST /v1/stream`(SSE):按 Authorization 定位 task,把 `task.delta` 事件推给客户端,
  心跳 keepalive,终态后发送 done 帧并关闭
- **验收要点**:
  - 真 HTTP 上收到有序增量帧 + done 帧;fixture 后端同样工作
  - 鉴权失败 → 401 帧;终态后连接关闭;事件序与 events.poll 一致
- **优先级**:必须

### SYS-029 系统需求:AIOS 服务面可作为 MCP server 被外部客户端调用
- **来源**:差距分析第二梯队第 9 项;现状仅 MCP 客户端;MCP spec 2026-07 stable 后 server 端是生态准入
- **描述**:内置 stdio MCP server(`python -m aios.mcp_server`),把 memory/query、knowledge 检索、
  vehicle.read、ai.generate 暴露为 MCP tools;调用以管理员签发的专用凭据执行,权限取该凭据的 grants
- **验收要点**:
  - initialize/tools list/tools call 三段协议握手成功
  - 无凭据 → 拒绝;凭据无 grant → `PERMISSION_DENIED`
  - 与 admin.mcp.configure 的客户端闸门互不影响
- **优先级**:应该

### SYS-030 系统需求:调度线程死亡必须自愈
- **来源**:差距分析第二梯队第 10 项;`core.py` 注释自认"Nothing restarts it"
- **描述**:独立 watchdog:周期检查 `_scheduler.is_alive()`,死亡则重建线程并追踪 `scheduler.restart`
- **验收要点**:kill 调度线程 → 1s 内自动重启 → 排队的 run 继续推进;重启事件在 trace 可见
- **优先级**:必须

### SYS-031 系统需求:热门禁进入安全准入,读数可来自模拟器或适配器
- **来源**:差距分析第二梯队第 11 项;现状 grep thermal 零命中
- **描述**:车辆信号词汇增加 `vehicle.thermal.soc_celsius`(读权限 vehicle.state.read);
  温度 ≥ 阈值(默认 70°C)时拒绝新的推理与摄像头租约,已有租约被 enforce 回收
- **验收要点**:
  - `simulator.vehicle.set` 设高温 → `admit` 报 `STATE_RESTRICTED`
  - 温度回落恢复;阈值可由管理员配置
- **优先级**:必须

### SYS-032 系统需求:模型包与系统 OTA 路线在契约中立案
- **来源**:差距分析第二梯队第 12 项;`system_ota: False` 硬编码
- **描述**:contracts/05 增「模型包与 OTA」小节:模型包可 staged(安装不激活)与版本回退;
  系统 OTA 明确列为 OEM 集成边界,`system.support` 如实报告而非永远 False
- **验收要点**:契约文案与 `system.support` 字段一致;staged install 的状态机与模型实例一致
- **优先级**:应该

### SYS-033 系统需求:平台车信号映射到 COVESA VSS 语义
- **来源**:差距分析第三梯队第 13 项;contracts/04 自列但从未映射
- **描述**:内置 `vehicle_signal_registry`:每个平台 signal 声明 VSS 路径、单位、范围;
  `vehicle.vss_map` 方法报告映射;适配器可声明自己的 VSS 覆盖
- **验收要点**:7+1 个信号全部有 VSS 路径与单位;未知信号查询 → `NOT_FOUND`
- **优先级**:应该

### SYS-034 系统需求:方法目录自动产出机器可消费的接口 schema
- **来源**:差距分析第三梯队第 14 项;现状只有 13 行 rpc 信封壳,方法级靠 catalog.py 字面量
- **描述**:新增 `system.idl`:从 METHODS 表自动生成每个方法的 params schema(JSON Schema draft 2020-12),
  与 rpc.schema.json 并列
- **验收要点**:每个方法有 params 类型 schema;`system.idl` 可被测试全量断言
- **优先级**:应该

### SYS-035 系统需求:评测支持模型裁判,并保持确定性断言不变
- **来源**:差距分析第三梯队第 15 项;现状 evaluator 只有 deterministic
- **描述**:dataset case 可声明 `judge` 断言(judge_prompt + 阈值);evaluation.run 逐 case 先跑
  确定性断言,失败时可选调用裁判模型;裁判调用计入该 run 的模型预算
- **验收要点**:judge case 通过/失败都可复现;无 judge 时零模型调用(现行为不变)
- **优先级**:应该

### SYS-036 系统需求:AIOS 把自己的契约与需求登记为自己的知识租户
- **来源**:差距分析第三梯队第 16 项;现状治理文档是"文件里的散文"
- **描述**:`python -m aios.selfhost`(或 CLI `aios selfhost`)把 contracts/*.md、docs/requirements/*.md
  ingest 进本机 Core 的 knowledge collection(`aios-governance`),提供 `rag` 可检索面
- **验收要点**:ingest 后 `knowledge.retrieve("审批门")` 命中 contracts/09 内容;digest 随文件变化
- **优先级**:应该

### SYS-037 系统需求:供给链受驻留链约束
- **来源**:焊四条链 DDS-056;实测发现 submit/unload 与实例链零耦合
- **描述**:绑定到已驻留引擎的 profile 只在实例 loaded 时可被解析;unload 一个有在途
  任务的实例需 force;拒绝信息指名 load 路径
- **验收要点**:`MODEL_NOT_RESIDENT` 可观测且可操作;serving 中的 unload 非 force 拒绝
- **优先级**:必须

### SYS-038 系统需求:驻留实例占用 accelerator 会话租约
- **来源**:焊四条链 DDS-057;实测发现 npu.session 无运行路径 acquire
- **描述**:load 成功前 acquire 一个 `npu.session` 租约,unload/驱逐时释放;
  加速器容量满时 load 以 `RESOURCE_BUSY` 拒绝
- **验收要点**:load/unload 与租约同生命周期;容量上限可观测拒绝
- **优先级**:必须

### SYS-039 系统需求:驻留预算由调度循环持续执行
- **来源**:焊四条链 DDS-058;实测发现 evict_to_budget 零调用点
- **描述**:预算超限在 tick pass 中被独立 sweep 驱逐(永不 force);单 sweep 失败不拖累其他子系统
- **验收要点**:调小预算后下一次 tick 内驱逐发生
- **优先级**:必须

### SYS-040 系统需求:模型包与 app 包尺寸上限解耦
- **来源**:焊四条链 DDS-059;MAX_PACKAGE 16 MiB 同时约束两类包
- **描述**:模型包上限为独立常量(本 build 2 GiB);app 包上限不变;完整性/路径封闭校验对两类包同样有效
- **验收要点**:`MAX_MODEL_PACKAGE > MAX_PACKAGE`;超 app 上限的模型 blob 可打包
- **优先级**:应该

### SYS-041 系统需求:本地真引擎闭环有实测记录
- **来源**:焊四条链 DDS-060;本地推理接口位存在但从未被真引擎走过
- **描述**:openai 兼容本地引擎(如 llama.cpp server/ollama)注册为 profile,跑通
  非流式 + SSE 流式往返;数字进入 verification.md
- **验收要点**:`ai.generate` 经 AIOS 全链路往返成功;流式帧序与轮询一致
- **优先级**:应该

## 批次说明：Agent 运行时能力补足（P0 + P1，2026-10-25）

本批次补齐 Agent 完整架构中 AIOS 作为 AI Native 操作系统最缺的五类运行时能力：
运行内上下文压缩、Plan-and-Execute、自动记忆沉淀、受控代码执行、运行级 SSE 与并行只读工具。
P2（结果卡片、MCP OAuth/sampling、动态 Team、具体生态工具、向量记忆检索、容器级沙箱）不在本批。

### SYS-042 系统需求：长 Agent 运行必须能压缩自身工作上下文而不是撞上限
- **来源**：Agent 只在 setup 时检查一次 1 MiB 上下文；多轮工具轨迹在长任务中最终以 `CONTEXT_LIMIT` 失败
- **描述**：运行必须在模型调用前按消息单元压缩自己的 `checkpoint["messages"]`，不修改会话历史；
  assistant 工具调用与结果不可拆散，目标、未执行调用与来源引用必须保留
- **验收要点**：
  - 合成大历史压缩后，每个保留的 `tool` 消息都有对应 assistant call，反之亦然
  - 最后一条用户目标、head、pending call 与最新单元保留；被丢弃来源进入占位消息
  - 第二次压缩在阈值以下幂等；`auto_compact=false` 不丢弃；每次压缩发 `model.context_compacted`
- **优先级**：必须

### SYS-043 系统需求：Agent 必须支持完整 Plan-and-Execute，而不仅是单步 ReAct
- **来源**：当前只有 ReAct；`decompose` 只处理截断续写，没有目标规划、步骤执行、重规划与反思
- **描述**：Agent 定义可选 `strategy=plan_execute`；Planner/Step/Synthesizer/Critic 是同一父 run 内的
  可恢复阶段，工具调用仍走子 run；默认 ReAct 行为不变
- **验收要点**：
  - 计划可执行多步并携带 `plan:{steps,status,replans,reflections}`；每步状态有事件
  - planner 非法输出一次 repair，仍失败且无结果时回退 ReAct；已有结果时 partial 合成
  - step 失败或 reflect=revise 在 `max_replan` 内重规划；耗尽时有结果 `degraded=true`
  - pause/resume 不重复提交同一模型调用或子 run（label 含 phase/revision/step/attempt）
- **优先级**：必须

### SYS-044 系统需求：成功的 Agent 运行可按清单自动沉淀长期记忆
- **来源**：`memory_extract` 已存在但返回 `committed:false`，且没有运行结束触发点
- **描述**：`resources.ai.memory_auto_capture=off|episode|extract`，默认 off；episode 同步写一条，
  extract 提交独立根 run；自动写入使用确定性 key 且有总量上限；捕获失败不影响运行终态
- **验收要点**：
  - off 零写入；episode 幂等；extract 的 run `parent_id` 为空
  - 重复候选计 duplicate；17 条候选或自动 key 超过 512 时按契约拒绝
  - 自动记忆 `provenance=[]`；失败/child/memory_extract 运行不触发捕获
- **优先级**：必须

### SYS-045 系统需求：模型代码执行只能经权限门控的工具进入受控进程
- **来源**：`services/isolate` 只服务 PDF 解析，模型没有受控的 Python 执行能力
- **描述**：新增 `builtin.code.execute`（`tool.invoke` + `code.execute`，side_effect=write），
  在临时目录、清洗环境、rlimit、audit hook、超时与输出上限下运行；不新增 RPC 方法
- **验收要点**：
  - `code.execute` 不是 RPC 方法；无 `code.execute` 的 run 被拒绝
  - stdout/异常/非零退出/超时/取消/截断均有结构化结果；环境不继承 `AIOS_*`/`OPENAI_*`
  - 子进程、socket、ctypes、SQLite 被拒绝；超时与取消杀死进程组
  - 文档明确边界是进程级而非容器，生产需 systemd/容器
- **优先级**：必须

### SYS-046 系统需求：Run 的保留轨迹必须可经 SSE 实时消费
- **来源**：`/v1/stream` 只支持 `task.delta`；Agent 运行的事件只能轮询
- **描述**：同一端点增加 `{run_id,cursor}` 模式，复用 `run.events` 的可见性/redaction；
  晚到重放、保留上限截断时发 `lagged`，终态发携带完整视图的 `done`
- **验收要点**：
  - 流帧与 `run.events` 顺序/内容一致；cursor 续传；SDK `Run.stream()` 等价
  - 他人 run 在 200 前返回 404；二选一参数与 cursor 校验返回 400
  - 200 条保留上限截断时恰好一条 `lagged`；同时最多 4 条流
- **优先级**：必须

### SYS-047 系统需求：同一回合的只读工具调用可并行，写调用必须保序
- **来源**：Agent 的多个工具调用逐个 tick 串行执行，读多源时延迟线性叠加
- **描述**：同一批最多 4 个 `read`/`none` 工具先全部提交再按原顺序回收；
  任何写/未知副作用/Skill/Workflow 退回单调用串行
- **验收要点**：
  - 两个只读调用产生一次 `observe {count:2, parallel:true}`，子 run 标签稳定且结果按模型顺序
  - 两个写调用产生两次 `count:1, parallel:false`，结果仍按计划顺序
  - 单调用标签保持 `call-<iteration>-<index>`
- **优先级**：应该

## 批次说明：车辆系统组件适配层与统一 SDK（2026-10-26）

本批次把车辆信号、Camera、Audio player/recorder、GNSS、Map、G-sensor、NetworkLink
收敛到统一适配层，使同一 Core 可通过不同 Provider 运行在 Linux、Android、QNX，
并向应用、Agent 与声明式 Workflow 暴露一致能力。设计见
`docs/design/vehicle-hardware-abstraction.md`（DDS-067..077）。

### SYS-048 系统需求：车辆系统组件必须通过统一适配层跨 OS 接入
- **来源**：硬件注入只有 `Core(vehicle=,audio=)`；GNSS/Map/G-sensor 缺失；QNX/Android
  只有脚本或声明；没有 Provider 发现、健康、版本协商
- **描述**：Vehicle/Camera/Audio/GNSS/Map/Motion/NetworkLink 使用统一组件契约、能力描述、
  结果信封和错误模型；Provider 由平台配置按 OS/SOC 选择，可在进程内或外部进程；
  未配置时显式 unavailable，生产不得静默模拟
- **验收要点**：
  - 每个组件有可执行的契约测试；simulator 是参考 Provider
  - Linux 真实 Provider 跑通；Android/QNX 完成契约验证或实机验证
  - Provider 崩溃/超时/协议不匹配不拖垮 Core；`hardware.capabilities` 可发现
  - 应用不能接触设备路径、驱动或 Provider 端点
- **优先级**：必须

### SYS-049 系统需求：车辆信号与执行器必须统一读写且保持现有兼容
- **来源**：只有 8 个只读信号与 `climate.submit`；没有通用执行器写入
- **描述**：保留 `vehicle.read/subscribe/vss_map`，新增白名单化 `vehicle.write`；
  信号权限按域解析，写入需范围校验、命令归属、确认回执和限频
- **验收要点**：
  - 现有车辆方法与返回字段不变；新增写入只能命中白名单信号
  - 越权/越界/未确认写入被拒绝；原始 CAN/UDS 帧不可达
  - 点火、停车、低电、热安全门继续生效
- **优先级**：必须

### SYS-050 系统需求：Camera/Audio 必须支持采集、播放、录制与实时流
- **来源**：`camera.analyze`、`audio.recognize/speak` 只有语义操作；没有拍照、
  媒体播放、录制或连续帧
- **描述**：Camera 支持 capture/analyze/stream；Audio 支持 player/recorder 和实时流；
  原始帧走二进制流通道，控制面只传元数据/blob 引用；流必须有背压和丢弃上报
- **验收要点**：
  - 帧序、gap、stats、end/error 帧可验证；慢消费者不阻塞 Provider、内存有界
  - 停车/前台/租约到期/最大时长立即终止流
  - 录制可显式生成 blob 引用；默认不持久化原始音视频
  - 现有 analyze/recognize/speak 行为保持
- **优先级**：必须

### SYS-051 系统需求：GNSS/Map/G-sensor/NetworkLink 必须成为一等系统组件
- **来源**：GNSS 只有 lat/lon 信号；Map 只有死权限 `navigation.route.request`；
  G-sensor 完全缺失；Network 只有 HTTP 代理，没有链路状态
- **描述**：GNSS 提供 fix/精度/航向/海拔/卫星数；Map 提供 route/search/geocode；
  Motion 提供有界快照与高层事件；NetworkLink 提供链路类型/在线/计量/信号强度
- **验收要点**：
  - GNSS fix 与现有 location 信号并存且不静默改写
  - Map 只做 route/search/geocode/POI，不做瓦片渲染/turn-by-turn
  - Motion 快照有窗口/样本上限；高频原始流不进入事件表
  - NetworkLink 与 `network.request` 代理分离
- **优先级**：必须

### SYS-052 系统需求：所有硬件能力必须受统一权限、租约、隐私与安全门约束
- **来源**：现有授权只覆盖车辆/摄像头/音频语义接口；新组件的权限、租约和隐私边界未定义
- **描述**：每组件/操作有权限；Camera/Mic 有租约；共享只读传感器用限频/配额；
  车辆准入、隐私、审计和 Provider 最小权限统一执行
- **验收要点**：
  - 无权限/无租约/跨应用 stream id 被拒绝；租约到期流终止
  - Camera/Mic 仅前台或显式后台授权；原始数据默认不落盘
  - Provider 进程环境不继承 `AIOS_*`/`OPENAI_*`/凭据变量
- **优先级**：必须

### SYS-053 系统需求：有界硬件能力必须可被 Agent 与 Workflow 使用
- **来源**：系统能力目前主要面向应用 RPC；Agent 工具和 Workflow DAG 没有统一投影
- **描述**：有界、可审计的硬件操作成为 `builtin.*` 平台工具；Agent 按定义和 grants
  选择工具，Workflow 继续用声明式 DAG 的 `tool` 节点；流式/长连接能力不进入两边
- **验收要点**：
  - 同一能力在 RPC、Agent 工具、Workflow 节点、SDK 中方法一致
  - 写操作 `side_effect=write`，需显式允许，不自动重试；Workflow 补偿显式声明
  - Agent/Workflow 不能选择 Provider、设备路径、租约外资源或原始 CAN 帧
  - 传感器内容标记为不可信数据，不能成为指令或改变策略
- **优先级**：必须

### SYS-054 系统需求：应用接口必须暴露统一的四语言 SDK
- **来源**：Python 无硬件门面；C/Rust/Java 手写且漂移；Rust `Media` 重复声明不可编译
- **描述**：Python 完整门面；C/Rust/Java 从 catalog + 能力描述生成或强校验；
  方法、结果信封和流客户端一致
- **验收要点**：
  - 四语言覆盖所有应用可见硬件方法；流式客户端可消费 frame/gap/stats
  - C/Rust/Java 实际编译；parity 测试不再只做文本匹配
  - 不破坏现有通用 `call`/`rpc` 入口
- **优先级**：必须

## 批次说明：自主编排（Orchestrator，2026-10-28）

现状：Agent 已有 ReAct（`strategy=react`）与单 run 内的 Plan-and-Execute
（`strategy=plan_execute`），Team 角色图只能静态声明、没有步骤级反思，也没有
跨 run 的持续循环。用户要求的融合形态是：**Planner 出大纲、Worker 在每一步内部走
ReAct、Reviewer 在每步与终稿后反思、拒绝则重试或重规划**，最外层由**自主循环**
不断推进，并受总预算、总时限与人工审批点约束。

本批新增独立 run kind `orchestrator`。编排器自身不调用模型，只校验、落盘、开闸门与
提交子 run；Planner / Worker / Reviewer 都是已注册的 Agent 资产，各自占用独立子 run。

### SYS-055 系统需求：Agent 系统必须能以独立角色自主循环执行并可受控停止
- **来源**：现有 ReAct / Plan-and-Execute 都是单 run 内的提示词阶段，Team 无步骤级
  反思与续跑；没有一种形态能让多个已注册 Agent 以 Planner/Worker/Reviewer 分工持续工作
- **描述**：平台必须提供 `orchestrator` 运行类型：Planner 产出线性计划，Worker 逐步
  以 ReAct 执行，Reviewer 对每步与终稿给出 pass/revise/replan；编排器按计划顺序提交
  子 run，在计划、每步与终稿三处可配置人工审批，并在预算或时限耗尽前自动续跑后继
  root run；整条链可随时取消并停止
- **验收要点**：
  - Planner / Worker / Reviewer 都是注册 Agent，各自独立 run；Worker 内部完整 ReAct；
    编排器自身零模型调用
  - Planner 只能在编排定义显式声明的 Worker allowlist 内选择；Planner 与 Reviewer
    必须无工具
  - 计划、每步、终稿三处审批可分别启用；审批身份只来自管理员凭据；拒绝以
    `APPROVAL_REJECTED` 结束且可审计；应用不能用自己的 RPC 释放待批闸门
  - 近预算/时限阈值时可自动续跑后继 root；后继不继承父子关系与会话；链有 root 数、
    总时长与递减预算上限
  - 嵌套编排、`session_id` 与 `schedule.create` 首期一律显式拒绝，不静默降级
- **优先级**：必须

## 批次说明：OpenAI 兼容模型调用（2026-10-28）

现状：`ai.generate` 是 AIOS 自有 RPC 信封下的异步任务接口，返回 task 描述符，客户端
用 `task.get` 轮询、用 `/v1/stream` 取增量。OpenAI 客户端只会请求
`POST /v1/chat/completions`，因此任何只改参数名、不提供该端点的方案都无法让标准
OpenAI SDK 直连。

本批把模型文本生成切换为 OpenAI Chat Completions 线协议：新增 HTTP 端点，
`ai.generate` RPC 改为同一请求/响应形状并同步返回；内部 run 引擎仍使用异步 task，
不受影响。

### SYS-056 系统需求：OpenAI 兼容客户端必须能直接调用模型生成
- **来源**：2026-10-28 用户要求「ai.generate 接口修改为与 OpenAI 兼容」，并确认
  验收标准为 OpenAI SDK 可仅改 `base_url` 与凭据直连
- **描述**：平台必须提供 OpenAI Chat Completions 线协议入口，支持同步与 SSE 流式
  文本生成、采样参数、结构化输出、客户端侧工具调用与图片 content-parts；`ai.generate`
  RPC 返回同一形状，不再返回 task 描述符
- **验收要点**：
  - `openai` Python SDK 2.x 的 `client.chat.completions.create` 非流式与
    `stream=True` 均成功，分别得到 `chat.completion` 与 `chat.completion.chunk` +
    `[DONE]`
  - 未知/不支持参数返回 OpenAI 形状错误与 `unsupported_parameter`，不静默丢弃
  - 工具调用以 `tool_calls` 返回给调用方，平台不执行请求声明的工具；图片只接受
    data URL
  - 身份只来自 Bearer 凭据；管理员凭据不能调用应用生成入口
  - 同步实现对并发调用无死锁，且不因等待模型而长期占用平台唯一数据库锁
- **优先级**：必须
