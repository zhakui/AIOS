# AIOS 与开源 AI-native OS 对标差距分析(2026-10-23)

> **结论先行**:AIOS 的真实形态是一个 **15k 行的 Python 车载 AI 控制面**——契约/治理/可追溯性
> 达到行业罕见水准,但作为「AI-native 操作系统」,它在三个层面是结构性的空白:
> **OS 下半层**(进程托管、硬件数据面、OTA)、**AI 资源层**(模型即资源、NPU 调度、端侧推理)、
> **生态层**(MCP 只做客户端、无 VSS/A2A)。开源对标项目恰好各自占住其中一块。
> 本文给出差距定位与补齐顺序建议。
>
> **数据来源**:仓库代码实盘(3 路并行审计)+ 开源项目调研(Rutgers AIOS、MemOS、Letta、
> Agno AgentOS、OS-Copilot、AICore/Phi Silica/Foundation Models、Triton/vLLM/QNN、
> 车载行业格局)+ 一条被证伪的传闻(小鹏图灵 AIOS,见附录 B)。
> 外部数字凡未经一手验证的均标注置信度。

---

## 1. 基线:AIOS 现在是什么(代码实盘)

| 维度 | 事实 | 证据 |
|---|---|---|
| 代码规模 | `aios/` 14952 行 / 127 个 py 文件;`tests/` 11443 行 | `wc -l` |
| 对外方法 | ~218 个 RPC(140 catalog + admin 34 + 动态前缀) | `aios/infra/catalog.py` |
| 运行形态 | **严格单 Python 进程**:HTTP 线程 + 1 scheduler 线程 + 模型/工具/网络线程池,全部串行在一个 SQLite 连接 + RLock 上 | `aios/infra/database/store.py:176-189` |
| 后端 | 2 种:`FixtureBackend`(回显)、`OpenAICompatibleBackend`(真实 HTTP,非流式)。**无本地 ONNX/llama.cpp/NPU 后端** | `aios/models/backends.py:34,163` |
| 硬编码模拟 | audio.recognize/speak、camera.analyze 全部来自 `SimulatedMedia`;车辆 7 个信号 dict;`system.support` 自报 `"media": "simulator"` | `aios/simulator/media.py:47-56`、`aios/control/core.py:479` |
| 资源类别 | 仅 4 个:`compute.inference`、`audio.input`、`audio.output`、`camera.semantic`。grep `gpu|npu|vram` = **0 命中** | `aios/infra/manifest.py:47-52` |
| 进程托管 | 5 个通道(development 监护人/systemd 瞬时 unit/adb→Android/MCP stdio/PDF worker),但**没有共享的"进程类"抽象**;development 模式拒绝任何资源预算 | `aios/control/supervisor.py:27-39` |
| 数据平面 | **只有 JSON RPC**(POST /v1/rpc,Content-Length≤1MB,无 SSE/WS/chunked);媒体是 SQLite BLOB;出网是 GET-only 白名单代理 | `aios/interface/http.py:51`、`aios/services/network/network.py` |
| 多 Core | 不支持(单库独占启动,`device_id='local'` 硬编码) | `aios/infra/database/store.py:215-228,231` |

**寄居性总表**(AIOS 假借宿主的能力):进程隔离→Linux systemd 属性;Android 托管→`adb` shell;
存储→POSIX 文件;网络→urllib+TCP 栈;电源→模拟器值(无 thermal 代码);看门狗→systemd `Restart=on-failure`
(Core 内部调度线程死了不自愈,`core.py:624` 注释自认)。**没有任何一处代码做宿主↔AIOS 的能力桥接**。

**强项(对标中反而稀缺的)**:
- 契约层:`contracts/` 2351 行,含**强制执行循环契约**(08,M1–M11)、治理契约(09)——Rutgers AIOS/Letta/Agno 都没有这种成文纪律;
- 双向溯源:`SYS→SFR→ARC→DDS→代码::符号→测试` 全链条,且诚实标注了断链(归档批次);
- 治理内建:guardrails 只能收紧、hooks 拿不到凭据、审批门不重置预算、学习信号三道防线阻绝授权旁路;
- 罕见的诚实:文档明写"不能把 CI 配置的存在当作构建通过"。

---

## 2. 开源对标:行业把"AI-native OS"做成了什么

### 2.1 学术线:Rutgers AIOS + MemOS

| | Rutgers AIOS(6.5k★,v0.3.0) | MemOS(12k★,Apache-2.0) |
|---|---|---|
| 定位 | **明确的中间层**,论文原文:"AIOS kernel relies on OS system calls to access physical resources" | 记忆中间件,不碰底层 OS |
| 核心抽象 | agent≈process;context interruption(快照/恢复抢占);LRU-K 记忆换页 | MemCube(记忆+治理元数据);三类记忆 ↔ I/O buffer / cache / registers;提升-降级迁移 |
| OS 隐喻深度 | 调度+虚拟内存级 | 只到"调度与存储层级",无地址空间/分页/保护 |
| 可移植到 AIOS 的 | **context snapshot 换时间片**(安全请求抢占娱乐 agent 的长生成) | **治理属性组**:Origin Signature、TTL、合规标签、版本链回滚 |
| 局限 | FIFO/RR 过简,Rust 重写只是骨架,2026 后半年放缓 | benchmark 口径被社区质疑;MemCube 治理属性落地成熟度不明 |

### 2.2 Agent runtime 线:Letta + Agno AgentOS + OS-Copilot

| | Letta(25.2k★) | Agno AgentOS(42.9k★,v3.1.9) | OS-Copilot(1.8k★) |
|---|---|---|---|
| 占的层 | 有状态 agent 运行时 + 自编辑记忆 | **runtime + control plane(平台运维)**,三者中最完整 | 桌面 GUI/文件/命令的坐标抽象 |
| 关键机制 | 主线/归档分页记忆;agent 调 agent;**sleep-time compute**(空闲算力预演,~5x 精度) | durable session、Docker/Bedrock 沙箱隔离、checkpoint store、RBAC、OTel、REST+MCP 双出口 | App/File/CLI tensor;COAT |
| 状态 | 重心转 letta-code CLI harness;sleep-time 无产品化数字 | 6-8 周一个 release,云厂商栈深绑,**无边缘/车机分发路线** | 已停滞,只能当学术参考 |

### 2.3 "模型即资源"线(离 AIOS 目标最直接)

三大消费 OS 已收敛同一形态:**OS 托管的无互联网权限系统服务 + 自动升级的权重 + policy-as-code 准入 + 设备级限流**:

- **Apple Foundation Models**(~3B):entitlement 准入;端侧不出设备,云端 Private Cloud Compute。
- **Windows Phi Silica**(~3.3B):模型存 `C:\Windows\SystemAI\`,随 OS 更新;部分 API 需 LAF token。
- **Android AICore/Gemini Nano**:独立可更新的 Play 系统服务 APK;**无互联网权限**;应用 `getFeatureStatus()`,永不自管权重。
- 开源侧范本 **Ollama**:内容寻址 blob + manifest + Modelfile;**LM Studio** 把 runtime 引擎与模型目录彻底分离。

模型生命周期 API 的现成参照系:
- **NVIDIA Triton**:`/v2/repository/models/{name}/load|unload` + explicit control mode + warmup → **AIOS 模型装载/驱逐 API 可直接照抄**。
- **vLLM sleep mode**:level1/level2 分级卸载、`wake_up(tags=["weights"|"kv_cache"])` → **端侧显存预算+驱逐语义**。
- **ExecuTorch .pte**:flatbuffer + schema 版本 tag + 编译期 memory planning → 模型包版本管理最佳实践。
- **QNN context binary**:绑定 `htp_arch/soc_model`,跨 SoC 不可复用 → manifest 必须声明 target_soc/sdk_version。
- **离车机远的**:vLLM PagedAttention 在 Hexagon 上无实现(仅 PR #17812 实验,W4A16);KServe/Kueue 是云 GPU 语境。

### 2.4 车载行业线(2026-10)

**三层共识模型**:①底座层(自研内核:QNX/鸿蒙微内核/SkyOS-H/Linux)——**没有一家公开把 LLM 写进 OS 内核**;②模型/Agent 层(NOMI GPT、MindVLA ~4B MoE 双 Orin-X、华为 WAS、百度 AI-Driver);③生态/互操作层(MCP/VSS/Eclipse SDV)。

最硬的公开数字:SA8255P 上 W4A16 Qwen2.5-2.7B @ 53.7 tok/s(arXiv:2506.11509,抓取失败、**转述需核原文**);ExecuTorch+Llama3 在骁龙 8 Gen 3(Mercedes,首 token -50%、内存 -80%,PyTorch 官宣)。

标准侧:MCP spec 2026-07-28 stable,已入 LF Agentic AI Foundation,**车载 MCP 生态已真实出现**(VeecleOS、Bosch Browser-to-Car、Red Hat AI In Car);A2A v1.0.x 但**车企采用≈0**;VSS 4.0/4.1 + COVESA AI SIG;**SOAFEE 已并入 COVESA**;Elisa 汽车安全组挑战 QNX 垄断。

**压力排序(对 AIOS 这条路径)**:
1. **MCP + VSS 组合**——不兼容将失去互操作生态;
2. **Qualcomm Genie/qai-appbuilder/ExecuTorch**——同一颗 SA8255 跑 LLM 的官方路径,llama.cpp QNN backend 已死;
3. ~~小鹏开源图灵 AIOS~~——**已证伪**(附录 B);
4. A2A 压力极低,仅作宣称即可。

---

## 3. 差距定位:AI-native OS 完整形态 vs AIOS 现状

一个「寄居式 AI-native OS」的完整形态 = **七层**。逐层对照:

| # | 层 | AI-native OS 应有 | AIOS 现状 | 缺口等级 |
|---|---|---|---|---|
| L0 | 宿主 | 传统 OS 内核/驱动/hypervisor | **假借**(QNX+Android14,正确选择) | ✅ 定位正确 |
| L1 | 进程/隔离 | 统一进程抽象:uid/cgroup/namespace/IPC/生命周期信号 | 5 个互不相通的托管通道;development 模式零隔离;调度线程死了不自愈 | 🔴 结构性 |
| L2 | 存储/文件 | 层级文件系统、句柄、权限位、配额树 | SQLite 单文件 46 表 + JSON 列;`SUM()` 字节数当配额 | 🟡 可缓 |
| L3 | 网络 | 协议栈、DNS、防火墙、QoS | GET-only 白名单代理;`online` 是管理员手动布尔 | 🟡 可缓 |
| L4 | **AI 资源内核** | **模型即进程**:装载/驱逐/版本/准入/显存租约/NPU 调度/多模型并发 | **完全没有**。无 GPU/NPU 代码、无模型包托管、`model_calls` 是唯一 AI 计量 | 🔴 **核心缺口** |
| L5 | AI 运行时 | 多轮 agent loop、记忆、工具、工作流、评测、学习 | **行业第一梯队**:统一 Run 17 种 kind、M1–M11、治理三件套、评测趋势 | ✅ **最大优势** |
| L6 | 生态/分发 | MCP server 端、VSS、签名证书链、市场、OTA | MCP 仅客户端(POST 模式,无 SSE);无 VSS;Ed25519 有但无证书链;OTA=hardcoded False | 🔴 结构性 |

**一句话**:AIOS 已经把 L5 做到了开源 agent-runtime 的一梯队(Letta/Agno 水准),但 **L4 完全空缺——而这恰恰是行业(尤其消费 OS 三巨头)公认"AI-native"的判据**:模型是不是被 OS 当作一等资源管理。L1/L6 是寄居式路线的必修课,L2/L3 可以继续假借宿主。

### 3.1 产品设计差距

1. **目标形态未定义**:`architecture.md` 六层映射是 0.1 基线,"后续目标"列从未变成需求;没有一份文档回答"AIOS 1.0 什么样"。
2. **"OS"语境只活在审计文档里**:`SYS/SFR/NFR` 45 条需求里,**进程托管/调度/电源/多用户/安全启动零命中**——OS 级能力从未被登记为需求。这与 Rutgers AIOS 形成讽刺对照:后者的论文是先定义"OS 应有什么"再实现。
3. **演示闭环 vs 生产闭环**:三个示例应用 + fixture 模型跑通了"平台完整性"故事,但没有一个"真实用户价值"场景(真实 ASR→Agent→TTS 全链路)。
4. **生态位空缺**:对标 Agno 有 control plane、Letta 有 chat UI,AIOS 的 operator 面是 31 个 admin RPC——无控制台、无应用市场、无开发者门户(审计文档自己列了,从未立项)。

### 3.2 需求分析差距

按「AI-native OS」目标,当前需求体系**缺整章**:

| 缺失主题 | 具体内容 | 对标 |
|---|---|---|
| SYS:模型资源管理 | 模型包格式/签名/版本;装载/驱逐状态机;预热;多模型显存预算 | Triton/AICore/Ollama |
| SYS:NPU/算力调度 | 设备枚举、context 租约、优先级抢占、功耗配置 | QNN setPowerConfig |
| SYS:端侧推理闭环 | 真实 ASR/TTS/视觉的 SLA(首 token <250ms 级)、降级链 | 蔚来 NOMI <1.5s 口径 |
| SYS:进程托管 | 统一进程类、manifest→systemd/Android 自动化、崩溃上报与重启策略 | systemd 模板已写"not yet driven by manifest" |
| SYS:OTA/升级 | 分阶段 OTA、兼容窗口、回滚(architecture.md 阶段三写了,无需求) | SkyOS/DriveOS |
| SYS:热/功耗 | 热管理完全缺失(grep thermal=0);低电量的读值来源是模拟器 | 车规刚需 |
| NFR:数据面 | 媒体数据面(contracts/04 只有草案)、zero-copy、时间戳同步 | architecture.md 自己承认 |
| NFR:互操作 | MCP server 端、VSS 映射层 | 生态准入条件 |

### 3.3 架构设计差距

1. **单进程单锁是天花板**。218 个方法全在一个 SQLite RLock 上;AI-native OS 的负载(多模型并发、流式媒体、多应用)会先在这里堵死。多 Core 共享存储/分布式无任何代码。**建议**:先把"服务=进程"做实(独立 Core 服务可组合),而不是重写 Rust 内核(`plan-coverage-audit.md` 的判断依然成立:核心差距是系统能力,不是语言)。
2. **数据平面缺失是第二天花板**。无 SSE/WebSocket→流式 LLM 输出无法出端;无 Unix FD/共享内存→contracts/04 的媒体契约兑现不了。
3. **隔离模型薄**。5 个托管通道无共同抽象;PDF worker 是唯一的"受限进程"样板,但 development 模式(默认!)零预算零沙箱。寄居式路线下,应该把"进程=一条宿主原语(systemd unit / Android 组件 / rlimit 进程)"收敛成统一 API,而不是现在这种每个通道各写一遍。
4. **契约体系的方法级 schema 缺失**。只有 2 个 schema 文件且 rpc.schema.json 是 13 行信封壳;方法级 I/O 靠 `catalog.py` 里的 Python 字面量。要成为"OS",接口契约必须机器可消费(IDL 级)。
5. **模型后端不可插拔的幻觉**:`create_backend` 名义上开放,实际 OpenAI-compatible 一家;没有"本地推理引擎"接口位。行业最小形态是 LLAMA/GGUF 文件 + Ollama 式服务,或者 QNN context binary + Genie——AIOS 连接口都没定义。

---

## 4. 补齐清单(按 AI-native OS 目标排序)

### 第一梯队——AI 资源内核(L4,目标判据)

| # | 事项 | 设计来源(照抄对象) | 验收形态 |
|---|---|---|---|
| 1 | **模型包格式**:内容寻址 blob+manifest(参数/量化/license/target_soc/sha256),签名沿用现有 Ed25519 | Ollama + ExecuTorch .pte tag | `model.install/list/remove` + 篡改拒绝测试 |
| 2 | **模型生命周期 API**:load/unload/status/warmup,状态机 READY/UNAVAILABLE | Triton model management | load→ready→unload→显存归零测试 |
| 3 | **本地推理后端接口位**:定义 `LocalInferenceBackend` 协议,首实现选 llama.cpp(开发)或 QNN Genie(SA8255) | LM Studio 引擎可插拔 | fixture/OpenAI/本地三种后端同一测试集 |
| 4 | **真实 ASR/TTS**:sherpa-onnx(ASR+VAD+TTS)+ CosyVoice-300M QNN 版 | sherpa-onnx v1.13.8 | 真实音频文件→文本→TTS 音频往返 |
| 5 | **NPU 租约**:broker 增 `npu.session` 资源类别,priority/独占/显存配额,到期驱逐 | QNN setPowerConfig + vLLM sleep mode | 租约到期自动驱逐 + 低电量挂起联动 |
| 6 | **多模型显存预算**:weights/kv_cache 分级,驱逐按优先级 | vLLM sleep mode level1/2 | 显存超限时按 profile 降级 |

### 第二梯队——OS 下半层(L1/L6,寄居式必修课)

| # | 事项 | 设计来源 | 验收形态 |
|---|---|---|---|
| 7 | **统一进程抽象**:manifest→宿主原语的单一翻译层(systemd/Android/rlimit),development 模式至少 rlimit | supervisor.py 三模式收敛 | 一个 manifest 字段在三种宿主上产生等价预算 |
| 8 | **流式数据平面**:SSE(最低)+ WebSocket(次之);token 流直通 | Agno 50+ 端点有 SSE/WS | 流式 LLM 输出经 RPC 到 SDK |
| 9 | **MCP server 端**:把 AIOS 自己的服务面暴露为 MCP 工具 | MCP spec 2026-07 stable | Claude/任一 MCP 客户端调用 AIOS memory/vehicle |
| 10 | **调度器自愈**:watchdog 线程重启死掉的 scheduler(现注释自认不重启) | 常规 OS 纪律 | kill 线程→自动恢复测试 |
| 11 | **热管理**:温度信号进 broker(哪怕先从模拟器读) | 车规刚需 | 高温拒绝新推理租约 |
| 12 | **OTA 路线图落地**:apps 版本回滚已有,系统/模型包 OTA 先出契约 | architecture.md 阶段三 | 契约文档先行 |

### 第三梯队——生态(L6)与治理债务

| # | 事项 | 说明 |
|---|---|---|
| 13 | VSS 适配层:车信号 dict(7 个)→ VSS 4.x 映射,进 COVESA 词汇 | 互操作准入 |
| 14 | 方法级 IDL/schema:catalog.py → JSON Schema 自动生成 | "OS 接口契约机器可消费" |
| 15 | LLM-as-judge 评测 + 团队拓扑四种模式 | 对标 Agno,低优先 |
| 16 | **把 AIOS 自己的契约/需求 ingest 进自己的 knowledge**(平台吃自己的狗粮) | 差距分析过程中发现的结构性讽刺:平台治理别人的应用,自己的治理文档却是"文件里的散文" |

### 不建议做的

- **Rust/C++ 重写内核**——Audit 已判断:差距是系统能力不是语言;Rutgers AIOS 的 aios-rs 也只是骨架。
- **追赶 PagedAttention/数据中心 KV 虚拟化**——Hexagon 上无实现,先做编译期 memory planning + 分级驱逐即可。
- **把 A2A 当主攻**——车企采用≈0,MCP 优先。
- **GUI/桌面替代层**(OS-Copilot 方向)——与车载定位无关。

---

## 5. 对标定位一句话

> 行业把"AI-native OS"收敛为三层共识:传统内核不动、模型/Agent 做决策层、MCP/VSS 做互操作。
> AIOS 在第 2 层已达开源一梯队,但 **"模型即一等资源"的第 2.5 层(AI 资源内核)是空白的**——
> 这正是消费 OS 三巨头(AICore/Phi Silica/Foundation Models)用行动投票的方向,也是 AIOS
> 从"控制面"走向"操作系统"的唯一必经之路。第一梯队的 6 项就是这条路的施工图。

---

## 附录 A:证据与置信度

| 论断 | 置信度 | 备注 |
|---|---|---|
| AIOS 代码事实(行数/方法数/模拟点) | 高 | 3 路独立审计交叉一致 |
| Rutgers AIOS/MemOS/Letta/Agno 定位与抽象 | 高 | 多源一致 |
| MCP 2026-07 stable、LF 托管 | 高 | 官方 spec |
| SA8255P 53.7 tok/s | 低 | PDF 抓取失败,转述 |
| 理想 MindVLA Thor <100ms | 中 | 官方宣传,无独立复现 |
| 小鹏开源图灵 AIOS | **证伪** | 见附录 B |

## 附录 B:被证伪的传闻——"小鹏开源图灵 AIOS"

车载调研中发现"小鹏 2025-11 开源约 35 万行图灵 AIOS(os-xiaopeng/turing-aios)"的流传。
**核查(2026-10-23)**:`os-xiaopeng/turing-aios` GitHub 404;组织不存在;全站搜索零命中;
小鹏疑似官方组织 `XiaopengMotors` 存在但 public_repos=0;无任何媒体报道。
**判定:宣传与物证不符,本报告不将其作为对标物**。教训:车载调研报告里的孤立信源宣称
必须先核实再引用——与仓库自己的「已知失败不是已结问题」是同一条纪律。
