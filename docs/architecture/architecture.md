# 软件架构（本次变更）

本文只登记本次变更引入的架构元素；总体分层见仓库根 `docs/architecture.md` 与 `AGENTS.md` 第 1 节。
依赖方向不变：`infra` ← `policy` ← 领域包（`agent`/`models`/`services`）← `control` ← `interface`/`sdk`。

**本次变更的架构决定是「不新增架构元素，只使用既有元素的新组合」**：空气质量能力由
`Skill`（资产）+ `DAG workflow`（执行器）+ `tool` 节点（`builtin.network.request`）+ `管理员服务配置`
四件既有能力组合而成，除在目录中补登一行已路由的方法外，`aios/` 下无行为变更。下面三个条目描述
这个组合、它的配置来源，以及它借来的权限闸门。

---

### ARC-001 架构元素：领域查询 Skill（声明式 DAG 组合既有工具）
- **覆盖需求**：SFR-001、SFR-002、NFR-001
- **职责**：把一个需要多跳外部请求的领域查询收敛为一次带输入 schema 的 Skill 调用，
  把易变的外部查询形状从「模型临场拼装」移到「声明式定义」
- **接口**：`agent/skills/registry.py` / `agent/runs/executors/workflow.py` /
  `agent/runs/executors/tool.py` / `admin.network.configure`；
  `examples/chat_demo/workflow-air-quality.json`
- **异常处理**：
  - 输入非法：`input_schema` 在提交时校验，缺失 `city` 直接拒（`SCHEMA_MISMATCH`），不消耗一次 run
  - 依赖不可用：服务未在 manifest 声明 → 节点执行时报 `PERMISSION_DENIED`
  - 部分失败：地名解析为空 → 后续节点因未解析引用失败，不产出臆测数值
  - 超时：沿用 transfer 的 `timeout_ms` 上限与 `DEADLINE_EXCEEDED`
- **非功能落点**：NFR-001 由「零产品代码改动」直接满足；NFR-004 由「一次 Skill 调用替代
  发现 + 拼路径两轮」满足
- **取舍**：见 ADR-004

### ARC-002 架构元素：端点与查询形状由管理员配置
- **覆盖需求**：NFR-005、NFR-003
- **职责**：外部服务的 `base_url`（及给模型读的 `path_hint`）只存在于管理员配置中；
  Skill 定义只写「用哪个服务、传什么参数」，不写主机名与查询串
- **接口**：`admin.network.configure`；`examples/chat_demo/network-service-air-quality.json 等三份服务配置`
- **异常处理**：
  - 输入非法：`base_url` 非 http(s)、带用户信息或带 query/fragment → `INVALID_ARGUMENT`
  - 依赖不可用：服务未配置 → transfer 失败并说明原因
  - 部分失败：单个服务不可用不影响其他已声明服务
  - 超时：与 ARC-001 相同
- **非功能落点**：NFR-005 由「配置文件是唯一事实来源」满足；NFR-003 由 DAG 只有两个 tool 节点满足
- **取舍**：见 ADR-004

### ARC-003 架构元素：组合体不自带权限，逐跳重校验
- **覆盖需求**：NFR-002
- **职责**：本变更新增的 Skill 与 DAG **不申请任何新权限**，也不因「是 Skill 所以权限更大」。
  每个外部请求仍是一次独立的 `network.request`，在**每一次调用时**重新校验
  `network.request` 与 manifest 的 per-service 白名单；DAG 的中间结果不构成授权，
  后一跳不继承前一跳已通过的判定
- **接口**：`policy/auth.py::permit` / `services/network/network.py::submit`
  （服务白名单检查）/ `agent/runs/executors/tool.py`（工具门）
- **异常处理**：
  - 输入非法：manifest 的 `network.services` 非列表或含空串 → `INVALID_ARGUMENT`（安装期拒绝）
  - 依赖不可用：请求目标服务不在调用方 `network.services` 中 → `PERMISSION_DENIED`，不发出外部请求
  - 部分失败：DAG 第一跳通过、第二跳被拒 → run 失败且**已发生的跳数照常计入计量**，不回滚预算
  - 超时：与 ARC-001 相同；被拒的那一跳不消耗 `timeout_ms`
- **非功能落点**：NFR-002 的「越权用例全部拒绝」由
  `tests/test_air_quality_workflow.py::test_undeclared_service_blocks_the_run` 覆盖 ——
  这是目前唯一的越权用例（未声明服务）；「只用既有四个权限」由本次变更未在 `aios/` 新增
  任何权限常量保证。第二条测量目前只保证了一类越权，若要完全对齐 NFR-002 的措辞，
  需再补一个「服务已声明但权限未授予」的用例
- **取舍**：不把整个 DAG 作为一个权限单元。若一次性授权整条 DAG，则第二跳无从校验，
  白名单就退化成「这条 Skill 可以碰任何已配置服务」；代价是每跳一次 SQL 查询，
  换来的是撤销授权能在下一跳立刻生效

---

## 覆盖自检

| 需求 | 架构元素 |
| --- | --- |
| SFR-001 | ARC-001 |
| SFR-002 | ARC-001 |
| NFR-001 | ARC-001 |
| NFR-002 | **ARC-003** |
| NFR-003 | ARC-002 |
| NFR-004 | ARC-001 |
| NFR-005 | ARC-002 |

`SYS-001` / `SYS-002` 由 `docs/requirements/software-requirements.md` 的反向覆盖检查闭合。

---

## ADR-004 领域能力用声明式 Skill 组合既有工具，不为单个查询新增平台方法

- **状态**：接受（替代 2026-10-09 的首版实现）
- **背景**：首版为空气质量新增了内建工具 `builtin.air.quality`、RPC 方法 `air.quality`、
  `path_template` 配置字段，并重构了 `services/network/network.py` 的计量与读响应逻辑、
  改动了 `models/context.py`、`agent/runs/executors/agent.py`、`aios/agent/tools/registry.py`、`control/core.py`。
  评审结论：改动面过大，且平台已经有等价的表达能力。
- **备选方案**：
  1. **新增内建工具 + RPC 方法**（首版，已回退）——实现最直白，但一次领域查询就要动
     5 个核心文件；`air_quality` 需要在 store 锁内同步等待外部 HTTP，与既有 transfer 机制
     冲突，只能把计量逻辑复制一份。否决。
  2. **声明式 Skill（DAG of `builtin.network.request` nodes）**——采纳。零产品代码改动；
     权限、白名单、预算、禁则全部沿用 `network.request`；查询形状在 JSON 里改，不重新发布代码；
     测试用本地桩服务即可覆盖。
  3. **MCP 服务器**——同样零平台改动，适合已有外部 MCP 服务的场景；但本仓库没有可用的
     空气质 MCP 服务，为一个示例引入外部进程依赖不划算。留作后续选项。
- **后果**：Skill 定义表达力受 DAG 限制（例如不能做 URL 编码，但 `_execute` 会对非 ASCII
  自动 percent-encode，实际够用）；多跳请求都在 DAG 内串行，没有模型轮次的中间判断

---

# 批次：长输出防截断（思考型模型）

决策记录：`docs/architecture/decisions/ADR-006-truncation-and-resume-in-model-and-run-layer.md`

本批次不新增编排器。截断判定是模型层事实，续写是 run 层恢复，任务拆分由既有声明式 DAG 承担。
以下四个元素描述新增的部分；`max_tokens` 的档案上限校验与 `reasoning_effort` 透传并入 ARC-005。

### ARC-004 架构元素：停止原因成为模型结果的一等字段
- **覆盖需求**：SFR-003、SFR-004
- **职责**：`models/backends.py` 的四条调用路径（`generate` / `generate_messages` /
  `stream_generate` / `agent_step`）各自从供应商响应中提取 `finish_reason`，与 `usage` 并列返回；
  供应商未返回时为 `None`。新增 `infra/truncation.py::classify` 把
  `{text, finish_reason, max_tokens, completion_tokens}` 判为
  `{truncated, reason, break_at}`。强标记优先：供应商报告配额耗尽即判截断，**内容是否为空一律不影响**；
  弱规则仅在供应商未报告停止原因时兜底
- **接口**：`infra/truncation.py::classify`（纯函数，无平台状态）；
  结果字段 `finish_reason`；`loop.py::EVENTS` 新增 `model.truncated`、`model.resumed`
- **异常处理**：
  - 输入非法：`finish_reason` 非字符串 → `BACKEND_ERROR`，与既有 `reasoning_content`
    非文本 delta 同等对待
  - 依赖不可用：供应商响应体不可解析 → 既有 `BACKEND_ERROR` 路径，不新增错误码
  - 部分失败：供应商返回 `length` 但内容非空 → **判为截断**，这是当前 100% 漏判的情形
  - 超时：无新增。流式的超时既有 `_execute` 的 deadline 处理不变；弱规则只扫描尾部，不做全文解析
- **非功能落点**：NFR-006 由「只扫描尾部」满足（100 KiB 文本 P95 < 5 ms）；
  NFR-009 由「`finish_reason="stop"` 时不做弱规则判定」满足——正常结束不做启发式猜测，
  误判率因此为 0
- **取舍**：不解析全文结构，只看未闭合围栏与括号。全文 JSON 校验能发现更多截断，
  但会把「本来就没写完的散文」也判成截断，而 `stop` 才是供应商的权威信号

### ARC-005 架构元素：输出额度与思考强度按模型档案声明
- **覆盖需求**：SFR-006、SFR-007
- **职责**：模型档案新增可选字段 `max_output_tokens`；`models/tasks.py::submit` 以它替代代码常量
  作为 `max_tokens` 的上限，未声明时保持 `1..4096`。`reasoning_effort` 作为可选参数进入
  模型请求，在不声明支持的档案上不发送该字段
- **接口**：`infra/catalog.py` 模型档案；`ai.generate` 的 `reasoning_effort`
  （枚举 `low|medium|high`，默认不发送）；`models/tasks.py::SUBMIT_FIELDS`
- **异常处理**：
  - 输入非法：`max_tokens` 超过档案声明上限 → 提交时拒 `INVALID_ARGUMENT`，**不消耗一次模型调用**；
    `reasoning_effort` 不在枚举内 → 提交时拒 `INVALID_ARGUMENT`
  - 依赖不可用：供应商对 `reasoning_effort` 返回 400 → **不在运行时重试**。重试意味着把一次
    计费的请求变成两次，而原因只是平台多发了一个参数
  - 部分失败：档案声明了 `max_output_tokens` 但值非法（非正整数）→ 档案加载时报错，
    不静默忽略——否则该档案会退回 `4096`，看起来像是声明生效了
  - 超时：无新增
- **非功能落点**：NFR-008 由「未声明即保持既有上限与既有请求体」满足
- **取舍**：上限是档案的**声明**而非探测值。探测需要真实调用才知道模型到底给多少，
  而探测本身要花钱；声明错了的症状是提交被拒，改一行档案即可

### ARC-006 架构元素：被截断的模型步骤自动续写
- **覆盖需求**：SFR-005、SFR-008
- **职责**：`agent/runs/router.py::_model_task` 消费模型结果时，若 `classify` 判定为截断且
  run 请求的 `max_resume > 0`，则保留已有内容、递增 `resume_round`、**重新消费同一步骤**，
  直到不再截断或轮次用尽。续写是「重做同一步」，因此沿用同一个幂等 key 的同一 run；
  每轮重新执行既有 `guard()`
- **接口**：`agent/runs/router.py`；run 请求字段 `max_resume`（默认 0）；checkpoint 字段
  `resume_round`、`resume_from`
- **异常处理**：
  - 输入非法：`max_resume` 非 `0..8` 整数 → 提交时拒 `INVALID_ARGUMENT`
  - 依赖不可用：续写请求本身失败（预算耗尽 / 后端错误）→ 原样向上抛出，不吞掉、不伪装成成功
  - 部分失败：轮次用尽仍截断 → `LOOP_DEGRADED_NO_ANSWER`（**复用既有错误码**，不新增），
      消息带 `resume_round`，让调用方知道是续写仍不够而非首次就没写完
  - 超时：续写沿用 run 的剩余 deadline；deadline 不足即 `DEADLINE_EXCEEDED`，不越过 run 上界
- **非功能落点**：NFR-007 由「物理调用数 ≤ `1 + max_resume`」与「每轮重跑 `guard()`」满足——
  预算不足时拒绝而不是继续请求，成本上界因此与配置同阶；NFR-010 由「`model.truncated`
  事件只带轮次与长度、不带文本」满足
- **取舍**：续写在 run 层而非模型层。模型层看得见截断但不知道「这是某个 run 的第几步」，
  不知道剩余预算，也不知道该不该再试；run 层三样都知道

### ARC-007 架构元素：截断原因进入既有观测面
- **覆盖需求**：SFR-008
- **职责**：`model.truncated` 与 `model.resumed` 进入 `loop.py::EVENTS` 的封闭词汇表，
  与 `model.started` 并列；同时经 `infra/trace.py` 的 `model` 通道上报，使「为什么这次输出变短」
  在事后不需要复现即可回答
- **接口**：`loop.py::EVENTS`；`infra/trace.py` channel `model`
- **异常处理**：
  - 输入非法：事件名不在封闭词汇表 → `PROTOCOL_ERROR`（既有 `event()` 的行为，不放宽）
  - 依赖不可用 / 部分失败 / 超时：无——观测能力失败不得影响主路径
- **非功能落点**：NFR-010 由「事件 data 只带 `resume_round`、`output_chars`、`finish_reason`，
  不带生成文本」满足。已生成内容可能包含用户数据，不因检测而复制进事件表或日志
- **取舍**：不新增 RPC 命名空间读 trace。trace 是进程内 ring 与 stderr，
  把它暴露为 RPC 会让「调试谁做过什么」成为可远程读取的攻击面


### ARC-008 架构元素：run 层的输出预算闸门
- **覆盖需求**：SFR-006、SFR-007、NFR-008、NFR-011、NFR-016
- **职责**：在 run 层用模型档案声明的上限校验 `max_tokens`，并把预约制预算在任务终态结算为实耗
- **接口**：`Router._model_task`、`ModelProfiles.output_ceiling`、`Runs.settle`
- **异常处理**：
  - 档案未声明上限 → 回落平台默认 131072（128K），与模型层同一数值来源
  - 请求值超上限 → 提交前 `INVALID_ARGUMENT`，0 次模型调用
  - 供应商上报实耗大于预约 → 退差钳 0，usage 不为负
  - root 已终态时结算 → 跳过，不改已终结记账
- **非功能落点**：NFR-016 的负值防护在 `Runs.settle` 内以 `max(0, ...)` 单点实现
- **取舍**：见 ADR-008 对「先预约后结算」的理由；预约不可省，否则并发扇出会超发预算

### ARC-009 架构元素：思考强度的声明与能力闸门
- **覆盖需求**：SYS-009、SFR-016、NFR-011、NFR-015
- **职责**：解析三级 `reasoning_effort` 声明，在档案未声明 reasoning 能力时拒绝
- **接口**：资产定义字段、DAG 节点 `params`、`Router._model_task`、`ModelProfiles.capabilities`
- **异常处理**：
  - 档案未声明 `reasoning` 且显式请求 → `NOT_SUPPORTED`，信息含档案名与缺失能力
  - 取值不在 `low|medium|high` → `INVALID_ARGUMENT`
  - 档案已声明但 backend 无该参数 → 不发送、不报错
  - 未声明 → 请求体与本批次之前一致
- **非功能落点**：NFR-015 的「0 次模型调用发出」由提交期校验保证，而非事后回滚
- **取舍**：见 ADR-009

### ARC-010 架构元素：可选预算指令集
- **覆盖需求**：SYS-010、SFR-009、SFR-010、NFR-011
- **职责**：维护一组确定性文案，资产声明后追加到 system 消息并记录归因事件
- **接口**：`agent/prompts/directives.py`、`step_agent`
- **异常处理**：
  - 未声明 → 不追加
  - 未知指令名 → 注册期 `INVALID_ARGUMENT`
  - 指令与资产文档冲突 → **不检测**，平台不解释提示文档语义
  - 事件写入失败 → 吞掉，不影响 run 主流程
- **非功能落点**：NFR-011 由「未声明即不追加」的单点判断保证
- **取舍**：见 ADR-007（可关闭而非强制）

### ARC-011 架构元素：模拟后端的截断信号
- **覆盖需求**：SYS-012、SFR-015
- **职责**：让 fixture / simulator 后端回传 `finish_reason`，使截断路径可被冒烟覆盖
- **接口**：`FixtureBackend.generate` / `generate_messages` / `agent_step` / `stream_generate`
- **异常处理**：
  - 未配置 → `"stop"`，不触发续写
  - 配置为 `length` → 走 DDS-006 完整链路
  - 配置为非法值 → 注册期 `INVALID_ARGUMENT`
  - 流式未携带 → 视为未截断
- **非功能落点**：可观测性落点，使 DDS-006 的行为在端到端冒烟中可达

### ARC-012 架构元素：扇出的预算与存储前置
- **覆盖需求**：SFR-014、NFR-013
- **职责**：注册期校验节点 token 预算求和；运行期把超限节点输出溢写 artifact
- **接口**：`definitions.py::dag`、`Assets.put`、`executors/workflow.py::step_workflow`
- **异常处理**：
  - 节点未声明 → 不计入求和
  - 未配置安装清单 → 跳过注册期校验，运行期由 `charge` 兜底
  - 求和超清单上限 → 注册期 `INVALID_ARGUMENT`
  - 单个输出本身超 512 KiB → `QUOTA_EXCEEDED`
  - 汇总仍超限 → `QUOTA_EXCEEDED`，信息指出是哪几个节点
- **非功能落点**：NFR-013 的调用数上界依赖 DDS-012 的静态求和先成立
- **取舍**：ADR-008 明确本项是拆解的硬前置，不可延后

### ARC-013 架构元素：截断证据驱动的拆分计划与执行
- **覆盖需求**：SYS-011、SFR-011、SFR-012、SFR-013、NFR-012、NFR-013、NFR-014
- **职责**：在收到 `finish_reason == "length"` 后生成拆分计划，展开为子 run 执行并默认按序拼接合并
- **接口**：`agent/runs/split.py::plan`、`Router._split_task`
- **异常处理**：
  - 资产未声明 `split.enabled` → 不触发
  - `outline` 调用自身截断 → 退回 `sections`，再退回 `fixed`
  - `fixed` 只切出 1 段 → 不拆
  - 达 `max_levels` 仍截断 → 返回部分结果并记录
  - 单子项失败 → 占位段降级；全部失败 → `CHILD_FAILED`
  - 扇出宽度超 `child_runs` 预算 → 提交前 `BUDGET_EXCEEDED`
  - 父 run 取消 → 子 run 由既有级联取消
- **非功能落点**：NFR-012 由「只读截断证据、不估长度」的单点约束保证；
  NFR-014 由复用 `Runs.submit` / `charge` / `Runs.cancel` 保证，不另设通道
- **取舍**：见 ADR-008

---

### ARC-014 架构元素：空回答的有界恢复与部分答案保留
- **覆盖需求**：SFR-017、SFR-018、NFR-017、NFR-018
- **职责**：判定空回答、按双倍预算有界重试、在续写失败时保留已积累文本
- **接口**：`agent/runs/router.py::Router._retry_empty` / `_refuse_empty` / `_looks_empty` / `_model`
- **异常处理**：
  - 空回答且 `empty_retries=0` → 保持失败（默认零变更）
  - 重试预算到达档案上限 → 停止并保留原失败
  - 非 agent 路径的空回答 → 一律 `MODEL_NO_CONTENT`，不报成功
  - agent 路径 → 显式让位给既有 `LOOP_DEGRADED_NO_ANSWER` 降级路径
- **非功能落点**：NFR-017 的上界在 `_retry_empty` 的 `min(ceiling, 上一次 × 2)` 单点实现
- **取舍**：重试要花钱，因此 opt-in（`empty_retries` 默认 0）

### ARC-015 架构元素：拆分在 run 层的统一落点
- **覆盖需求**：SFR-019、NFR-019
- **职责**：让截断拆解对 agent 与 DAG 节点可见同一份实现
- **接口**：`agent/runs/decompose.py::recover` / `policy_of` / `truncated`，
  `agent/runs/router.py::Router._model`
- **异常处理**：
  - 未声明 `split` → 不拆分，返回截断原文
  - 达到 `max_levels` → 返回截断原文并发 `model.truncated`
  - 子 run 失败 → 占位段 + `degraded=True`
  - 安装并发不足 → 按 `max_concurrent_tasks` 分批提交
  - 忘记保存拆分状态 → stall 守卫判 `LOOP_OSCILLATING`
- **非功能落点**：NFR-019 由「只有一处实现」+ DAG 只透传 `split` 保证
- **取舍**：拆分会重复计费，因此同样 opt-in

### ARC-016 架构元素：空回答检测的运行层防线
- **覆盖需求**：NFR-018、SYS-013
- **职责**：把「空正文却报成功」这一失败模式在所有 backend 上一致地变成失败
- **接口**：`agent/runs/router.py::Router._refuse_empty`
- **异常处理**：
  - backend 未做内容守卫（fixture / 第三方）→ 运行层补上，报 `MODEL_NO_CONTENT`
  - agent 路径 → 跳过，交由循环自己的降级分支
  - 已有文本（续写前缀）→ 不拒绝，走降级返回
- **非功能落点**：NFR-018 的「100% 不报成功」由该单点判定保证
- **取舍**：判定放在 run 层而非每个 backend，因为只有 run 层知道答案将如何被使用

---



| SYS-013 | ARC-014 | DDS-017 | `aios/agent/runs/router.py::Router._retry_empty` | `tests/test_empty_answer_recovery.py::test_an_answerless_call_is_retried_with_double_the_budget` |
| SYS-014 | ARC-014 | DDS-018 | `aios/agent/runs/router.py::Router._model` | `tests/test_empty_answer_recovery.py::test_an_empty_continuation_keeps_the_partial_answer` |
| SYS-015 | ARC-015 | DDS-019 | `aios/agent/runs/decompose.py::recover` | `tests/test_long_output.py::test_a_length_finish_on_a_declared_node_expands_into_subtasks` |
| SFR-017 | ARC-014 | DDS-017 | `aios/agent/runs/router.py::Router._retry_empty` | `tests/test_empty_answer_recovery.py::test_the_records_are_bounded_and_then_the_real_error_surfaces` |
| SFR-018 | ARC-014 | DDS-018 | `aios/agent/runs/router.py::Router._model` | `tests/test_empty_answer_recovery.py::test_the_degradation_is_recorded` |
| SFR-019 | ARC-015 | DDS-019 | `aios/agent/runs/decompose.py::recover` | `tests/test_long_output.py::test_an_undeclared_node_is_never_split` |
| NFR-017 | ARC-014 | DDS-017 | `aios/agent/runs/router.py::Router._retry_empty` | `tests/test_empty_answer_recovery.py::test_the_retry_stops_at_the_profiles_ceiling` |
| NFR-018 | ARC-014、ARC-016 | DDS-017 | `aios/agent/runs/router.py::Router._refuse_empty` | `tests/test_empty_answer_recovery.py::test_a_non_empty_failure_is_not_retried` |
| NFR-019 | ARC-015 | DDS-019 | `aios/agent/runs/decompose.py::recover` | `tests/test_long_output.py::test_subtasks_run_as_ordinary_child_runs_and_are_charged_to_the_root` |

---

## 需求 → 架构元素映射（长输出治理第三批）

## 需求 → 架构元素映射（长输出治理第二批）

| 需求 | 架构元素 |
| --- | --- |
| SYS-008 | ARC-008 |
| SYS-009 | ARC-009 |
| SYS-010 | ARC-010 |
| SYS-011 | ARC-012、ARC-013 |
| SYS-012 | ARC-011 |
| SFR-009 | ARC-010 |
| SFR-010 | ARC-010 |
| SFR-011 | ARC-013 |
| SFR-012 | ARC-013 |
| SFR-013 | ARC-013 |
| SFR-014 | ARC-012 |
| SFR-015 | ARC-011 |
| SFR-016 | ARC-009 |
| NFR-011 | ARC-008、ARC-009、ARC-010 |
| NFR-012 | ARC-013 |
| NFR-013 | ARC-012、ARC-013 |
| NFR-014 | ARC-013 |
| NFR-015 | ARC-009 |
| NFR-016 | ARC-008 |

**覆盖率：G3 检查 19/19 = 100%**（SYS-003~007 的 11 项已由 ARC-004~007 覆盖）

**详细设计落点**：`docs/design/long-output-governance.md` DDS-008 ~ DDS-016

---

## 覆盖自检（长输出防截断）

| 需求 | 架构元素 |
| --- | --- |
| SFR-003 透传停止原因 | ARC-004 |
| SFR-004 截断检测 | ARC-004 |
| SFR-005 自动续写 | ARC-006 |
| SFR-006 按档案上限校验 | ARC-005 |
| SFR-007 思考强度透传 | ARC-005 |
| SFR-008 截断可观测 | ARC-006、ARC-007 |
| NFR-006 判定延迟 | ARC-004 |
| NFR-007 成本上界 | ARC-006 |
| NFR-008 默认零变更 | ARC-005 |
| NFR-009 不误判 stop | ARC-004 |
| NFR-010 文本不进观测面 | ARC-006、ARC-007 |

**结论：G3 覆盖率 11/11 = 100%。** `SYS-006` 的处置见 ADR-006。。

---

### ARC-017 架构元素：agent 知识库工具面
- **覆盖需求**：SYS-016、SYS-017、SYS-018、SFR-020、SFR-021、SFR-022、NFR-020、NFR-021
- **职责**：把知识库能力暴露为内建工具，并在 `step_tool` 中新增一条「提交 run → 等待 → 取结果」的分支
- **接口**：
  - `agent/tools/registry.py::PLATFORM_TOOLS` 新增 `knowledge.collection.list`、`knowledge.document.get`、`rag.retrieve`
  - `agent/tools/registry.py::Tools.prepare` 填充 `input_schema` 声明的 default 后返回 arguments
  - `agent/runs/executors/tool.py::step_tool` 新增 pending 分支 `source == "run"`
- **异常处理**：
  - 应用缺少 `rag.read` 或 `knowledge.read` → 工具不进入 `tools.list`（registry.py:300 按权限过滤），
    强行调用报 `PERMISSION_DENIED`，0 次检索
  - 检索 run 失败（如 `NO_EVIDENCE`） → `TOOL_FAILED`，message 为被序列化的原始错误，agent 可据此调整提问
  - 检索 run 超过本工具 run 的 deadline → run 被判 `timed_out`，工具以 `TOOL_FAILED` 失败
  - 源文档在检索后被删除 → `runs.get` 的 `refs_valid` 令 `result` 变为 `null`、`redacted` 为 true，
    工具把 `redacted` 一并返回给模型
  - 命中片段总量超过 `TOOL_RESULT_INLINE_LIMIT`(65536) → 沿用既有溢写机制，模型收到预览 + artifact 指引
- **非功能落点**：每次工具调用只消耗 1 个 `tool_calls` 预算；等待期间 run 处于 `waiting`，
  不占模型调用；一次检索最多 `top_k`=20 条、每条 ≤ 4096 字符
- **取舍**：见 ADR-010

### ARC-018 架构元素：瞬时失败的有界重试与诊断保真
- **覆盖需求**：SYS-019、SYS-020、SFR-023、NFR-022
- **职责**：把"该不该重试"与"失败后 run 记录里写什么"收敛为两处单一事实源，避免每个执行器各写一份白名单、各写一份兜底文案
- **接口**：
  - `agent/runs/loop.py::RETRYABLE` / `retry_allowed` / `awaiting_retry`
  - `agent/runs/executors/agent.py::_model_with_retry`
  - `agent/runs/router.py::_task_failure`
- **异常处理**：
  - 传输/上游/时钟类故障（`BACKEND_ERROR`/`NETWORK_ERROR`/`MCP_TRANSPORT_ERROR`/`RESOURCE_BUSY`/`DEADLINE_EXCEEDED`）→ 退避后重试一次
  - 确定性拒绝（`QUOTA_EXCEEDED`/`NOT_SUPPORTED`/`VERSION_CONFLICT`/`MODEL_NO_CONTENT`）→ 立即失败，0 次重试
  - 重试无法在 deadline 内完成 → 不发起，原错误上抛
  - 重试期间 run 被取消 → `_cancel_work` 终止在途子任务，不留孤儿
- **非功能落点**：NFR-022 的次数上界由 `MAX_MODEL_ATTEMPTS=2` 强制；时长上界由 `retry_allowed` 的 deadline 比较强制，不依赖调用方自觉
- **取舍**：重试 `DEADLINE_EXCEEDED` 存在"上游其实已完成、我们多付一次"的可能。接受该风险，因为放弃重试等于丢弃数分钟的已完成工具工作，而 `MAX_MODEL_ATTEMPTS` 把敞口封顶为一次额外调用

### ADR-011：重试状态必须落在 checkpoint，而非调用栈
- **状态**：已采纳
- **背景**：agent 的重试若用局部变量记录，进程重启后尝试计数归一，run 会无限重试同一调用
- **备选方案**：(a) 局部变量计数——重启后失效，排除；(b) 事件流计数——事件流是只读审计，不适合承载控制流状态；(c) 独立的 run 子节点——一个重试派生一次 run，会污染 run 树与 `run.tree` 拓扑
- **决策**：`pending_attempt` / `not_before` / `retries` 写入 checkpoint，与其他可恢复状态同源
- **否决理由**：(c) 会让一次调用在拓扑上显示为多次调用，破坏"一个逻辑步骤对应一个节点"的既有约定
### ARC-019 架构元素：终态与失败的单一语义
- **覆盖需求**：SYS-019、SYS-020、SFR-023、NFR-022
- **职责**：保证「同一个原因只对应一种终态记录」，并保证运维能从既有健康接口看出有活没干完
- **接口**：`run.get` 的 `state`/`error`、`admin.system.metrics` 的 `states.runs`
- **异常处理**：
  - 同一个错误码不得映射到多个 run 状态
  - 降级只在「确实已有正文」时发生，避免空成功
  - 重启挂起不做自动重放（副作用可能已发生），改为必须可见
- **非功能落点**：可观测性——运维轮询的 `admin.system.metrics` 必须能区分
  「正常完成」与「有活被挂起」
- **取舍**：不自动续跑。代价是每次重启留一批待收尾的 run；收益是不会重复执行
  已产生副作用的工具调用。若日后要自动续跑，须先解决副作用去重
### ARC-020 架构元素：run 历史的滚动淘汰
- **覆盖需求**：SYS-019、SFR-023、NFR-022
- **职责**：让 run 历史上限成为**生命周期**边界而非并发预算——它仍然约束存储，
  但不再构成拒绝服务
- **接口**：`run.submit`（超限时自动腾位）、`admin.system.metrics.history_evicted`
- **异常处理**：
  - 只淘汰终态树；任何在途 run 与其未完成的子 run 都不受影响
  - 无可淘汰对象时保留 `QUOTA_EXCEEDED`，上限不失效
  - 淘汰必须留痕（`run.evicted` 事件 + metrics 计数）
- **非功能落点**：多进程可用性——一个客户端占满历史不得影响其他客户端提交
- **取舍**：淘汰意味着历史会**自动丢失**。接受该风险，因为拒绝服务的影响更大；
  以「只删终态 + 最旧优先 + 留痕」把风险限制在可预期范围内。若运维需要长期留存，
  应导出到外部存储而非抬高上限
### ARC-021 架构元素：调度器的 deadline 必须先于准入闸门
- **覆盖需求**：SYS-019、SFR-023、NFR-022
- **职责**：保证任何 run 都有终止路径；准入限制只能推迟执行，不能取消终止
- **接口**：`Runs.tick` 的检查顺序
- **异常处理**：
  - 饱和队列下的排队 run 到期即 `timed_out`，不无限等待
  - 状态与错误码同时记录，避免与 `cancelled` 混淆
- **非功能落点**：活性——任何 run 最迟在其 deadline 处终结
- **取舍**：饱和时 run 会成批超时而非无限排队。这是正确的失败方向：
  「排队很久然后成功」比「永远 pending」更有用，且调用方能立即从超时中恢复
### ARC-022 架构元素：准入闸门与执行容量的一致性
- **覆盖需求**：SYS-019、SFR-023、NFR-022
- **职责**：让「能同时跑多少 run」在准入与执行两侧是同一个数，
  并保证并发下事务与幂等不被穿插破坏
- **接口**：`manifest` 的 `ai.max_active_runs` / `ai.queue_limit`、
  `resources.max_concurrent_tasks` / `resources.max_leases`、
  全局 `INFERENCE_CAPACITY`
- **异常处理**：
  - 达到并发上限是**等待**（RESOURCE_BUSY），不是判决（QUOTA_EXCEEDED）
  - 同一幂等键的并发提交复用同一个 task
  - 事务在 store 锁内完成，不与其他线程交错
- **非功能落点**：吞吐——准入宽度与执行容量匹配时，突发负载不再以超时收场
- **取舍**：全局推理容量从 2 涨到 32，意味着最多 32 次并发模型调用。
  这保护上游免于被打爆的价值下降了；真实上游有速率限制时应调低
  `INFERENCE_CAPACITY`，而不是调低准入闸门

### ARC-023 架构元素:AI 资源内核(模型包 + 实例管理 + 本地后端)
- **覆盖需求**:SYS-021、SYS-022、SYS-023、SYS-025、SYS-026、SFR-024、SFR-025、SFR-026、
  SFR-027、SFR-028、SFR-029、NFR-023、NFR-024、NFR-025;
  四链焊接批次新增 SYS-037..041、SFR-039、NFR-032(DDS-056..060)
- **职责**:把「模型」从一段配置提升为一等资源:包可签名校验、实例有状态机、
  本地引擎有协议位、驻留有预算与驱逐;四条链(供给×驻留、load×租约、
  预算×tick、包尺寸×包类)互相焊接而非平行记账
- **接口**:`aios/models/packages.py`(打包/校验)、`aios/models/manager.py`(实例状态机与驱逐)、
  `aios/models/local_backend.py`(协议 + InlineLocalBackend)、
  `aios/control/admin.py`(admin.model.package.* / admin.model.instance.*)
- **异常处理**:
  - 篡改/未签名/未信任 → `INTEGRITY_ERROR`/`SIGNATURE_REQUIRED`/`UNTRUSTED_PUBLISHER`
  - load 失败 → 状态回 unloaded,不半开;已 acquire 的租约释放,不留孤儿
  - 驻留超预算 → 按级别驱逐,事件可见;foreground 实例驱逐需显式 force;
    运行期超限由 tick sweep 处理(永不 force)
  - 请求未驻留的绑定 profile → `MODEL_NOT_RESIDENT`,指名 load 路径
  - serving 中 unload(非 force)→ `INVALID_STATE`,在途任务数可见
- **非功能落点**:安全(0 文件系统逃逸)、可观测(每次转移有事件)、
  正确性(流式结果携带 usage,budget settle 不落空)
- **取舍**:本轮不引入真实 llama.cpp/QNN 二进制依赖——协议位先行,参考实现
  `InlineLocalBackend` 保证测试可跑;真实引擎按同一协议接入(DDS-060 已实测
  ollama/llama.cpp server 形态的 openai 兼容端点全链路)。NPU 显存虚拟化
  (PagedAttention 类)在 Hexagon 上无实现,只做预算+驱逐,不做页级共享
- **实现状态**:已实现(ARC-023 本体 + 四链焊接)。ARC-024..027 已于 DDS-045..054 落地。

### ARC-024 架构元素:数据平面(SSE)与内置 MCP server
- **覆盖需求**:SYS-028、SYS-029、SFR-031、SFR-032、NFR-027、NFR-028、NFR-031(DDS-055)
- **职责**:让流式输出与外部 agent 生态可达;事件可见性规则复用 `events.poll` 的 `visible()`;
  终态分支在发 done 前补扫一次 delta(终态行与 delta 行是两条语句,竞态窗口必须关闭)
- **接口**:`aios/interface/stream.py`(SSE)、`aios/mcp_server.py`(stdio server)、
  `aios/interface/http.py`(挂载)
- **异常处理**:
  - 无凭据/无 grant → 401/PERMISSION_DENIED 帧,不降级为空流
  - 客户端断开 → 停推;终态 → 补扫 delta 后 done 帧关闭
  - MCP 未知工具 → `METHOD_NOT_FOUND`;admin 方法永不暴露
- **非功能落点**:互操作性(MCP 准入)、安全(事件可见性一致)、正确性(任何时序下流式=轮询帧序)
- **取舍**:SSE 而非 WebSocket——单向流已覆盖 token 流;MCP stdio 而非 HTTP——
  与 admin.mcp.configure 的客户端闸门(可信方向相反)互不影响
### ARC-025 架构元素:进程预算与调度自愈
- **覆盖需求**:SYS-027、SYS-030、SFR-030、SFR-033、NFR-026、NFR-029
- **职责**:manifest 的预算字段在三种宿主上各有真实生效路径;调度线程死亡自愈
- **接口**:`aios/control/supervisor.py`(rlimit 分支)、`aios/control/core.py`(watchdog)
- **异常处理**:
  - 平台不能强制(如 macOS RLIMIT_AS)→ 进程启动,预算来源 `unavailable` 显式可见
  - watchdog 仅在 is_alive() 为 False 时动作;重建走既有 `start()`
- **非功能落点**:可部署性(零手写 unit)、可靠性
- **取舍**:macOS RLIMIT_AS 不能调低是平台事实(DDS-040 的教训);预算来源诚实报告,
  不静默假装生效
### ARC-026 架构元素:车辆语义映射与热安全
- **覆盖需求**:SYS-031、SYS-033、SFR-034、SFR-035、NFR-030
- **职责**:信号词汇扩到热域;平台信号↔VSS 路径一一映射;安全门禁读取真实(或显式模拟)温度
- **接口**:`aios/infra/vehicle.py`(SIGNAL_PERMISSIONS + VSS 表)、
  `aios/control/router/vehicle.py`(admit 热门禁 + vehicle.vss_map)
- **异常处理**:无读数 → `STATE_UNAVAILABLE`(维持"失败而非假定")
- **非功能落点**:兼容性(默认 40°C 不阻断存量测试)
- **取舍**:热门禁阈值默认 70°C,可由管理员配置;只拦截新租约与背景任务,不抢占进行中推理
### ARC-027 架构元素:接口 schema 生成、judge 断言与自我托管
- **覆盖需求**:SYS-034、SYS-035、SYS-036、SFR-036、SFR-037、SFR-038
- **职责**:目录→IDL、评测→裁判、治理文档→自家知识租户
- **接口**:`aios/infra/idl.py`、`aios/agent/definitions.py`(dataset judge)、
  `aios/agent/runs/executors/evaluation.py`、`aios/selfhost.py` + CLI
- **异常处理**:
  - 参数类型推断不出 → 空 schema,不猜
  - 裁判模型不可用 → case 记 error
  - selfhost 重复 ingest → 幂等
- **非功能落点**:契约机器可消费;平台吃自己的狗粮
- **取舍**:judge 只在确定性断言失败后调用,零 judge 时零模型调用(现行为不变)

### ARC-028 架构元素:Agent 运行时能力(上下文/计划/记忆/沙箱/流)
- **覆盖需求**:SYS-042、SYS-043、SYS-044、SYS-045、SYS-046、SYS-047、
  SFR-040、SFR-041、SFR-042、SFR-043、SFR-044、SFR-045、
  NFR-033、NFR-034、NFR-035、NFR-036、NFR-037(DDS-061..066)
- **职责**:把 Agent 从单轮 ReAct 循环补足为可长跑、可规划、可沉淀、可执行代码、
  可实时观测、可并行只读调用的运行时;所有能力仍服从既有 Run 预算、权限门与事件词表
- **接口**:`aios/agent/context.py`(运行内压缩)、`agent/runs/executors/agent_plan.py`
  与 `agent_common.py`(Plan 阶段机与批处理)、`aios/services/memory/memory.py`(自动沉淀)、
  `aios/services/isolate/code.py` + `code_worker.py`(进程级沙箱)、
  `aios/interface/stream.py`(run SSE)、`aios/agent/runs/router.py::_children`
- **异常处理**:
  - 压缩无法取得进展 → `CONTEXT_LIMIT`;开关关闭时只溢出、不丢轮
  - planner 连续非法且无结果 → 回退 ReAct;有结果 → partial 合成;replan 耗尽 → `PLAN_FAILED`
  - 自动记忆捕获失败 → 只记 trace,不回滚已成功运行
  - 沙箱超时/取消/拒绝能力 → 结构化数据返回,不伪装成工具成功或 `TOOL_FAILED`
  - run SSE 保留窗口截断 → `lagged`,不把缺口伪装成完整历史
- **非功能落点**:正确性(工具配对/目标保留/写顺序)、安全(沙箱与环境清洗、SSE 所有权)、
  成本(自动记忆默认 off 且有界)、可观测(新增事件全部进入封闭词表)
- **取舍**:沙箱是进程级而非容器;macOS 无特权网络命名空间,生产需 systemd/容器。
  自动记忆只做词法检索(phrase+coverage+recency),不引入向量检索;动态 Team、MCP OAuth
  与结果卡片留待 P2

### ARC-029 架构元素:感知/向量接口收敛与执行器依赖单向化
- **覆盖需求**:无新增外部需求;对 DDS-044(音频适配器)与分层约束做结构收敛
- **职责**:把"谁来应答某个感知模态"与"什么样的向量可比"各收敛到一个 `infra` 接口;
  把 Plan-and-Execute 到 ReAct 的回退从双向惰性导入改为单向分发
- **接口**:`aios/infra/perception.py::Perception`(`audio.input`/`audio.output`/`vision`
  注册表;`control/router/sensing.py` 只保留权限、租约与技能门)、
  `aios/infra/vector.py::validate/norm/cosine`(知识检索的 BM25+cosine 与私有对象索引共用)、
  `agent/runs/executors/agent.py::step_agent`(下一 tick 读取 `strategy_fallback` 后分发 ReAct)
- **异常处理**:未知模态或缺少必需方法 → `NOT_SUPPORTED`/`INVALID_ARGUMENT`;
  向量维度不符、非有限值或零范数 → 拒绝或返回 `None`,不静默计零分;
  规划器回退只改变下一 tick 的执行器,不重复规划同一目标
- **非功能落点**:可维护性(新增模态只改注册与路由表)、一致性(两处向量判定同一实现)、
  正确性(Plan 回退继续既有 ReAct 状态)
- **取舍**:注册表放在 `infra` 而非新服务包,避免服务暴露与分层分类的再次扩张;
  `services` 对 `agent` 的构造性依赖只保留在 `bus.py`(组合根)与
  `extensions/extensions.py`(外部资产编译)两个明确缝,其余服务改用
  `infra.states`/`infra.catalog` 的共享常量

### ARC-030 架构元素:跨 OS 硬件适配层与统一能力面
- **覆盖需求**:SYS-048、SYS-049、SYS-050、SYS-051、SYS-052、SYS-053、SYS-054、
  SFR-046、SFR-047、SFR-048、SFR-049、SFR-050、SFR-051、SFR-052、SFR-053、SFR-054、
  SFR-055、SFR-056、NFR-038、NFR-039、NFR-040、NFR-041、NFR-042、NFR-043、NFR-044
  (DDS-067..077)
- **职责**:把 Vehicle/Camera/Audio/GNSS/Map/Motion/NetworkLink 收敛为一组可替换
  Provider 的组件契约,使同一 Core 可运行在 Linux/Android/QNX;控制面只传 JSON 与
  元数据,原始帧和音频经独立二进制流通道;能力表是 RPC、Agent 工具、Workflow 节点与
  四语言 SDK 的唯一投影来源
- **分层落点**:
  - `aios/infra/hardware`:组件协议、reading/媒体引用信封、错误码、`OPERATIONS` 能力表
  - `aios/hal`(P2):Provider 注册、配置选择、外部进程协议与健康;只依赖 `infra`
  - `aios/control/router/hardware`(P3):权限、租约、安全门与审计;P4 的流生命周期在
    `aios/control/streams.py`
  - `aios/interface/stream.py`(P4):`POST /v1/hardware/stream` framed 数据面与上行
  - `aios/agent/tools/registry.py`(P3):仅投影有界、非流式的操作
  - `aios/sdk`(P5):Python 门面与生成/校验的 C/Rust/Java 客户端
- **接口**:
  - 控制面沿用 `core.dispatch` 与 catalog;新增方法必须同时有 router、权限、租约与
    SDK surface,禁止只落 Provider 不落路由
  - 数据面帧:`frame|gap|stats|end|error`;每帧带 `stream_id`、序号、时间戳与属性;
    慢消费者按 drop-oldest 丢弃并让缺口显式可见
  - 能力描述字段:`component/permission/side_effect/bounded/agent/workflow/stream/
    lease/timeout_ms`;流式或长连接操作 `bounded=false` 且禁止进入 Agent/Workflow
- **异常处理**:
  - Provider 缺失/崩溃/超时/协议版本不符 → 结构化组件错误;其他组件与 Core tick 不受影响
  - 生产未配置真实 Provider → `unavailable`,不回退模拟;模拟结果恒带 `simulated=true`
  - 权限/租约/前台/点火/低电/热门 → 在进入 Provider 前拒绝;流已建立则立即 `end`
  - 慢消费者/队满 → 丢弃旧帧并累计 `gap`;内存与句柄在关闭后有时限释放
- **非功能落点**:可移植性(OS/Provider 矩阵)、性能(控制面 p95 与流吞吐)、
  可靠性(背压与故障隔离)、安全(权限/租约/隐私/秘密环境隔离)、
  一致性(能力表单一来源,跨面零漂移)
- **取舍**:
  - Map 只做 route/search/geocode,不做瓦片渲染和 turn-by-turn,避免把地图引擎纳入 OS
  - Camera/Audio 首期即定义实时流与背压,而不是只做静态采集;但流仅对应用开放,
    Agent/Workflow 只拿有界快照,避免隐藏长连接钉住 run
  - QNX 通过 OEM 网关契约接入,不在本仓库内实现 QNX 驱动;macOS/Windows 仅作开发模拟
  - P1 只落契约、能力表与惰性权限/资源声明;`hal` 属 P2,catalog/router/Agent 投影
    属 P3,流协议/player/recorder/订阅与外部 Provider 属 P4,避免出现"可发现但
    无路由"的悬空方法
- **实现状态**:P1 已实现(`aios/infra/hardware/*`、`aios/infra/manifest.py` 的
  权限与 `camera.frame` 租约、manifest schema、`tests/test_hardware_contracts.py`);
  P2 已实现(`aios/hal/{config,registry,health,manager}.py`、`aios/simulator/providers.py`、
  `Core` 注入与 CLI、`tests/test_hal.py`);P3 已实现(catalog/router/Agent/Workflow
  投影、`tests/test_hardware_routes.py`);P4 已实现(`aios/control/streams.py`、
  `/v1/hardware/stream`、`aios/hal/protocol.py`、`tests/test_hardware_stream.py`、
  `tests/test_external_provider.py`)。P5 起按设计文档任务计划实施

### 自主编排（Orchestrator，2026-10-28）

**实现状态**：批次 1–4 已实现（定义/入口、审批闸门、执行器与链续跑、四语言 SDK
投影与示例）。

### ARC-031 架构元素:编排器执行器与线性计划
- **覆盖需求**:SYS-055、SFR-057、SFR-058、NFR-045
- **职责**:新增 `orchestrator` run kind。Planner、Worker、Reviewer 是独立注册 Agent,
  各自以普通子 run 执行;编排器自身不调用模型、不持有工具,只解析结构化输出、校验、
  落盘、打开闸门与提交子 run。计划是**线性步骤表**而非 DAG,一次只跑一个子 run
- **分层落点**:
  - `aios/agent/definitions.py`:编排定义校验(字段封闭、allowlist、无工具角色、
    chain 完整性、64 KiB 上限)
  - `aios/agent/runs/executors/orchestrator.py`:状态机 `plan / plan_gate / step /
    review / step_gate / synthesize / final_review / final_gate / handoff / done`,
    每 tick 一个动作
  - `aios/agent/runs/router.py`、`aios/agent/runs/executors/__init__.py`:分发与导出
  - `aios/services/bus.py`:内联 `orchestrator.run` 入口,解析并校验被引用的 Agent,
    拒绝 session / orchestrator_id
  - `aios/agent/runs/engine.py`:结构、预算下界与链初始化的主检查点
- **接口**:
  - 子 run 经既有 `Router._children(..., tolerate=True)` 提交,失败作为数据进入重试/
    重规划,而非 `CHILD_FAILED`
  - 子 run 的 authority 来自 `orchestrator_role` 收窄后的 grants;每个子 Agent 再走
    自己的 `role_for` 取交集
  - 计划/评审输出有严格 schema 与一次 repair;`plan`、`results`、`issues`、`attempts`
    落 `checkpoint["orchestration"]`,大文本溢写 artifact
  - 事件:`orchestrator.planned`、`orchestrator.plan_revised`、`orchestrator.step`、
    `orchestrator.reviewed`、`orchestrator.awaiting_approval`、
    `orchestrator.decided`、`orchestrator.handoff`
- **异常处理**:
  - 定义非法 / allowlist 违规 / 最坏子 run 数超出 `child_runs` → 提交期 `INVALID_ARGUMENT`
  - Planner/Reviewer 带工具、嵌套编排、`session_id`、`orchestrator_id` → `NOT_SUPPORTED`
    或 `INVALID_ARGUMENT`,不静默忽略
  - 计划连续非法:无任何结果 → `PLAN_FAILED`;已有结果 → 以部分结果降级收尾
  - 单步尝试耗尽 → 重规划;重规划耗尽且已有结果 → `degraded`;无结果 → `PLAN_FAILED`
- **非功能落点**:可靠性(每 tick 单动作、检查点 ≤512 KiB)、成本(最坏子 run 数在入口
  一次算清)、可维护性(角色仍是既有 Agent,不引入第二套提示词运行时)
- **取舍**:不做动态 Agent 创建、不做 orchestrator 资产注册、不做 DAG 依赖语义;
  需要并行/依赖图仍用 `team` 或 `workflow`

### ARC-032 架构元素:静止点审批闸门
- **覆盖需求**:SYS-055、SFR-059、NFR-047
- **职责**:把编排的三处人工审批统一到既有 `Approvals` / `waiting_approval` 机制,
  并修复两个既有缺陷:审批 ID 主键冲突、应用可用 `run.resume` 绕过待批闸门
- **接口**:
  - 闸门 subject:`orchestrator.plan:r{revision}`、
    `orchestrator.step:r{revision}:s{id}:a{attempt}`、`orchestrator.final:r{revision}`
  - 审批 ID:`appr.<run_id>.<sha256(subject)[:24]>`;`(run_id, subject)` 任意状态幂等
  - 执行器把闸门 id 同时写入 `checkpoint["orchestration"]["gates"][phase]` 与
    `checkpoint["approval"]`,再 `save(..., "waiting_approval")`;恢复后读
    `gates[phase]` 的最终状态
  - `Runs.resume` 只要 checkpoint 带 `approval` 就要求该闸门已批准;`pause` 拒绝
    `waiting_approval`;`suspend_owner` 跳过 `waiting_approval`
  - `admin.approvals.decide` 拒绝时以 `APPROVAL_REJECTED` 取消
- **异常处理**:
  - 闸门不存在 `NOT_FOUND`;已决策再决策 `INVALID_STATE`;应用令牌审批 `PERMISSION_DENIED`
  - 凭据轮换后释放仍按 `Runs.context()` 校验,审批不替代身份
  - 拒绝后管理员取消运行;执行器不会再被调度
- **非功能落点**:安全(应用无法自批或绕过)、可审计(决策人/角色/时间/note 保留)、
  幂等(同 subject 不产生第二行)
- **取舍**:闸门只在静止点打开,因此不存在"子 run 在途时被放行"的竞态;策略上不为
  审批增加新的 RPC,复用既有三个管理员方法

### ARC-033 架构元素:链式自主续跑
- **覆盖需求**:SYS-055、SFR-060、NFR-046
- **职责**:在单 run 时限内无法完成时,把剩余工作交给**后继 root run**,形成有上限、
  预算单调递减的自主循环;后继以 `history` 预置已完成步骤并重新规划剩余工作,而不是
  重跑整张计划或沿用前驱的计划
- **接口**:
  - `chain`:`{chain_id, index, max_runs, deadline_at, budget_cap, spent, replans,
    steps_done, history, definition_digest}`;`chain_id` 由平台生成
  - 触发:`should_degrade(row)` 或剩余 deadline <60 s,且 `index+1 < max_runs`、
    `now < deadline_at`、剩余 `child_runs` >0
  - 交接:组装后继请求 → 完整写入 `checkpoint["orchestration"]["handoff"]` 并
    `save()` → 以固定幂等键 `orchestrator:<chain_id>:<index>` 提交 → 前驱 `finish`
    为 `continued:true`
  - 预算:`budget[k] = max(1, budget_cap[k] - spent[k])`;`timeout_ms` 取剩余时间与
    清单上限的较小者;后继定义摘要不一致 → `CONFLICT`
  - 记忆:`capture_run` 对 `continued` 的根 run 提前返回
- **异常处理**:
  - 重复提交由固定幂等键收敛;崩溃后按已落盘请求重放,fingerprint 稳定
  - `max_runs` / `deadline_at` / 预算耗尽 → 停止续跑,按正常或 degraded 结果结束
  - 取消当前 root 即停止链:同一链同一时刻至多一个非终态 root
- **非功能落点**:成本(≤8 root、≤24 h、预算只减不增)、正确性(步骤完成度与历史跨节
  传递)、可审计(`orchestrator.handoff` + `run.tree`)
- **取舍**:后继是新 root 而不是 child(不继承父 deadline、可携带独立会话边界与幂等键);
  首期不接 session;不引入跨链全局预算对象,链结束即消失

### OpenAI 兼容模型调用（2026-10-28）

### ARC-034 架构元素:OpenAI Chat Completions 协议适配器
- **覆盖需求**:SYS-056、SFR-061、NFR-048、NFR-050
- **职责**:在 `interface/` 层把 OpenAI Chat Completions 线协议翻译为 AIOS 内部模型
  提交；只做协议适配（认证、字段解析、错误形状、SSE 帧），不含权限、预算或模型选择
  规则。RPC 与 HTTP 两个入口共用同一套解析/整形实现
- **接口**:
  - `POST /v1/chat/completions`；`Authorization: Bearer <应用凭据>`
  - 非流式：提交任务后在锁外等待终态，返回 `chat.completion`
  - 流式：`text/event-stream`，输出 `chat.completion.chunk`，最后 `data: [DONE]`
  - 错误：`{"error":{"message","type","param","code"}}` 与状态码映射
  - 上限：body 10 MiB（图片 data URL 合计仍 ≤8 MiB）；messages ≤128；图片 ≤8 张、
    单张 data URL ≤4 MiB；tools ≤64。未消费 body 就拒绝时关闭连接，避免请求错位
- **异常处理**:
  - 输入非法 / 未知字段 → 400 `invalid_request_error` / `unsupported_parameter`
  - 未认证 / 管理员凭据 → 401 `authentication_error`
  - 模型 profile 不存在 → 404 `not_found_error` / `model_not_found`
  - 同步或流式槽位耗尽 → 429 `rate_limit_error`
  - 任务超时 / 后端不可用 → 504 / 503；客户端断开时 best-effort 取消任务
- **非功能落点**:兼容性（OpenAI 2.x 响应可反序列化）、安全（身份只来自 Bearer）、
  资源（独立同步/流式 semaphore，避免占满请求线程）
- **取舍**:不做 `/v1/embeddings`、`/v1/responses`、`/v1/models`、Assistants；
  不做远程图片抓取

### ARC-035 架构元素:同步模型调用边界
- **覆盖需求**:SYS-056、SFR-062、NFR-049
- **职责**:让 `ai.generate` 同步返回完成结果，同时不改变内部异步 task 模型，也不在
  持有平台唯一数据库锁时等待模型；用 `Deferred` 把"提交"与"等待"拆到锁释放之后
- **接口**:
  - `aios/control/router/ai.py`：提交后返回
    `Deferred(core, app, task_id, requested_model, timeout_ms)`
  - `aios/control/core.py::dispatch`：`_dispatch` 返回且锁释放后解析 `Deferred`
  - `wait_chat`：短临界区读取任务状态，`sleep(0.01)` 在锁外；终态返回 completion 或抛错
  - 内部 run 引擎继续走 `ModelGateway.submit` + 异步 task，不受影响
- **异常处理**:
  - `Deferred` 解析失败按原 `AiosError` 抛出；任务 `timed_out` →
    `DEADLINE_EXCEEDED`
  - 调用方或嵌套 dispatch 已持有 `store.lock` 时拒绝解析（`INVALID_STATE`），
    而不是等待一个需要该锁的 worker
  - `stream=true` 在 RPC 上 `NOT_SUPPORTED`，不静默降级为同步整包
- **非功能落点**:可靠性（无死锁、等待不持锁）、兼容性（返回 OpenAI 形状）、
  可观测性（`aios_task_id` 保留任务身份）
- **取舍**:不把 `task.cancel` 扩展为跨连接取消 UI；需要流式请走 HTTP 端点

### ARC-036 架构元素:聊天参数规范化与后端透传
- **覆盖需求**:SYS-056、SFR-063、SFR-064、SFR-065、SFR-066、NFR-051
- **职责**:把 OpenAI 请求规范化为内部模型调用（messages、采样、结构化、工具、
  图片），并把支持的字段原样下发到 OpenAI 兼容后端；响应统一整形为 chat completion
- **接口**:
  - 模型层新增聊天参数规范化模块（`parse_chat`/`completion`/`chunk`）
  - `AIRuntime.submit_chat`；`SUBMIT_FIELDS` 扩展；fingerprint 纳入 messages/tools/
    采样/response_format；内联图片只以 SHA-256 摘要进入 fingerprint
  - 后端 `generate_messages/stream_generate/agent_step` 的可选字段仅在提供时写入
    payload；工具调用以 `tool_calls` 返回，不执行
  - 图片只接受 `data:image/*;base64,...`；`json_schema` 映射为 `output_schema`
- **异常处理**:
  - 字段越界/互斥（`max_tokens` 与 `max_completion_tokens`、`output_schema` 与
    `response_format`）→ `INVALID_ARGUMENT`
  - 图片数量/大小超限 → `QUOTA_EXCEEDED`；非 image/远程 URL → `INVALID_ARGUMENT`
  - 工具定义非法 → `INVALID_ARGUMENT`；上游返回非 function 调用 → `BACKEND_ERROR`
  - 模型输出不满足 schema → `SCHEMA_MISMATCH`
- **非功能落点**:兼容性（字段语义与 OpenAI 对齐）、安全（工具不授予权限）、
  成本（仍受 profile ceiling 与 AI 预算约束）
- **取舍**:不支持 `n>1`、`logprobs`、`presence_penalty`、`frequency_penalty`、
  `logit_bias`、`store`、`metadata` 等长尾字段，全部显式拒绝
