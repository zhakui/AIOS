# 09 — 治理契约：Guardrails / Approval Gate / Hooks

本文件是治理能力的对外契约唯一事实源。对应实现 `aios/policy/governance`、
`aios/control/admin.py::Admin`（`admin.approvals.*`）、`aios/services/steps/agent.py`、
`aios/services/steps/tool.py`。

治理能力回答一个问题：**这个 Agent 做了什么、依据什么、谁批准了它。**
框架只负责"能跑"，治理负责"可追责"。这正是 Agno AgentOS 与 LangGraph / CrewAI / AutoGen
的差异点，也是本平台不引入 Agno 运行时、但必须自建的部分。

---

## 1. 三类机制与边界

| 机制 | 作用 | 是否能放宽权限 | 是否能代替凭据 |
|---|---|---|---|
| **Guardrail** | 输入/输出的声明式检查，命中即**阻断** | **否**，只能收紧 | 否 |
| **Approval Gate** | 把运行挂起，等一个具名角色决定 | 否 | 否 |
| **Hook** | 审计与遥测回调 | 否 | **否**（拿不到凭据） |

三条硬约束（与 `contracts/08-execution-loop.md` 的 M5/M8 一致）：

1. **Guardrail 只能拒绝，不能放行。** 因此它永远不会成为权限放宽路径。
2. **Hook 不是身份来源。** Hook 收到的 payload 已被 `redact()` 剥离凭据字段，
   它能观察，不能代表应用行事。
3. **审批不能绕过执行循环。** 挂起发生在预算 Guard 之后、模型调用之前；
   审批放行只是让运行继续走 M1–M11，不重新获得任何权限。

---

## 2. Guardrails

### 2.1 声明位置

Agent 定义与 DAG 定义均支持 `guardrails`：

```json
{
  "instructions": "...",
  "guardrails": [
    {"id": "require_non_empty_input", "stage": "input"},
    {"id": "reject_credential_echo", "stage": "output"}
  ]
}
```

DAG 用同一字段名，语义相同：对整个工作流的输入与最终输出生效。

### 2.2 字段与封闭目录

`guardrails` 是**数组**，每项**只允许** `id` 与 `stage` 两个键。

| 字段 | 取值 | 说明 |
|---|---|---|
| `id` | 见下表 | 未收录的 `id` 在**注册期**报 `INVALID_ARGUMENT` |
| `stage` | `input` / `output` / `both` | 其他值报 `INVALID_ARGUMENT` |

| `id` | 作用 | 失败错误码 |
|---|---|---|
| `require_non_empty_input` | 输入去除空白后非空 | `GUARDRAIL_BLOCKED` |
| `bound_input_size` | 输入 ≤ 4000 字符 | `GUARDRAIL_BLOCKED` |
| `reject_credential_echo` | 输入/输出不含 `password`/`api_key`/`secret`/`token`/`credential`/`private_key` 字样（按**词**匹配，非子串：`tokenizer`/`secretary`/`tokens_used` 不算命中） | `GUARDRAIL_BLOCKED` |
| `bound_output_size` | 输出序列化后 ≤ 65536 字符 | `GUARDRAIL_BLOCKED` |

限制：最多 16 条；同一 `id` 不得重复（即使 `stage` 不同）。

**为什么是封闭目录而不是插件**：可扩展的 guardrail 会被注册期加载任意代码，等同于
绕过 `contracts/` 的白名单方法机制。字典型无法被静默拼错——一个拼错的 `id` 会直接让
注册失败，而不是悄悄失效。

**为什么拒绝 `{"on": "allow"}` 这类字段**：若允许声明"命中时放行"，Guardrail 就成了
权限放宽开关。因此 schema 层面只接受 `id`/`stage`，多余键一律 `INVALID_ARGUMENT`。

### 2.3 执行时机

| `stage` | 时机 | 失败后 |
|---|---|---|
| `input` | 预算 Guard 之后、构造消息之前 | 运行 `failed` |
| `output` | 模型返回终答、schema 校验之后、落盘之前 | 运行 `failed` |
| `both` | 两侧都执行 | 同上 |

命中任何一条即抛 `GUARDRAIL_BLOCKED`，运行转 `failed`。Guardrail **不做**部分放行、
不做内容改写——它只决定"继续"或"停止"。

---

## 3. Approval Gate

### 3.1 声明与触发

Agent 定义可声明 `approval_required: true`。运行首次进入执行时（在 Guardrail 之后、
模型调用之前）：

1. 以 `(run_id, subject)` 为幂等键打开闸门，`subject` 形如 `agent.run:<run_id>`；
2. `runs.state` 置为 **`waiting_approval`**；
3. 步骤返回 `WAIT`，运行挂起，**`usage.model_calls` 保持为 0**。

`waiting_approval` **不在**调度器扫描的状态集合
（`queued / running / waiting / waiting_event / compensating`）内，因此挂起是真挂起，
不会被 tick 重新拉起执行。

### 3.2 闸门记录

`approvals` 表每行：

| 字段 | 说明 |
|---|---|
| `id` | `appr.<run_id>.<sha256(subject)[:24]>`；**完整 subject** 参与哈希，重规划/重试后的同名闸门不会撞主键 |
| `run_id` / `root_id` / `owner` | 归属，便于按运行检索 |
| `subject` | 闸门标识，`(run_id, subject)` 任意状态唯一且幂等 |
| `reason` / `payload` | 为什么需要人批、要批什么 |
| `state` | `pending` → `approved` / `rejected` |
| `decided_by` | **决策人身份，来自认证凭据，不是参数** |
| `decision` / `note` / `decided` | 决策内容与时间 |

闸门**决策后不删除**，保留可审计（`admin.approvals.list` 默认返回最近 200 条）。

### 3.3 RPC

| 方法 | 权限 | 说明 |
|---|---|---|
| `admin.approvals.list` | 管理员 | 参数 `state`：`pending`（默认）/`approved`/`rejected`/`all` |
| `admin.approvals.get` | 管理员 | 参数 `approval_id` |
| `admin.approvals.decide` | **仅管理员** | 参数 `approval_id`、`decision`（`approved`/`rejected`）、可选 `note` |

错误码：

| 情形 | 错误码 |
|---|---|
| 闸门不存在 | `NOT_FOUND` |
| 已决策过再决策 | `INVALID_STATE` |
| `decision` 非枚举值 | `INVALID_ARGUMENT` |
| 应用令牌调用 | `PERMISSION_DENIED` |

### 3.4 决策后的运行处理

| 决策 | 运行行为 |
|---|---|
| `approved` | `runs.resume()` → 回到调度集合，继续 M1–M11 |
| `rejected` | `runs.cancel(error={code:"APPROVAL_REJECTED"})` → 运行 `cancelled`，不执行任何后续步骤；错误码进入 `run.error` 供审计与 SDK 读取 |

释放运行时代理以**运行所属 installation** 的身份执行，`Runs.context()` 仍会校验
`token_hash == authority.credential_hash`。即：管理员批准了，但如果运行期间凭据已轮换，
释放依然失败（`REVOKED`）——审批不能替代 M8。

### 3.5 幂等与重复

- `request()` 对同一 `(run_id, subject)` **任意状态**幂等：pending/approved/rejected
  都返回原闸门，不插入第二行。subject 本身携带 revision/step/attempt，因此不同闸门
  不会互相命中。
- 闸门**只在静止点打开**：编排器的计划、每步与终稿三处闸门都在没有在途子 run 时
  请求，不存在"子 run 仍在执行时被放行"的竞态。
- `resume()` 会清除 checkpoint 中的 `approval` 标记；执行器另有 `gates[phase]`
  记录闸门 id，恢复后据此读取最终状态，闸门不会二次触发。
- `decide()` 对已决策闸门报 `INVALID_STATE`，不覆盖首次决策。

### 3.6 闸门 subject

| 来源 | subject |
|---|---|
| Agent（`approval_required`） | `agent.run:<run_id>` |
| 编排计划 | `orchestrator.plan:r{revision}` |
| 编排步骤 | `orchestrator.step:r{revision}:s{step_id}:a{attempt}` |
| 编排终稿 | `orchestrator.final:r{revision}` |

---

## 4. Hooks

### 4.1 声明与解析

Agent 定义可声明 `hooks`（Hook 名数组，最多 4 个，不得重复）。解析规则：

1. 只在**扩展根目录**加载的模块中查找；
2. 目标属性必须带标记 `aios_hook = True`，否则视为不存在；
3. 找不到即 `HOOK_UNAVAILABLE` —— **fail closed**。

之所以要求显式标记：否则清单只要写一个属性名，就能调到扩展模块里任意同名函数，
等于把扩展内部函数表变成可调用面。

### 4.2 阶段

| 阶段 | 时机 |
|---|---|
| `pre_run` / `post_run` | Agent 运行开始前 / 终答产出后 |
| `pre_tool` / `post_tool` | 工具调用前后 |

Agent 的 `hooks` 作用于自身运行；`pre_tool`/`post_tool` 用**平台级** `tool_hooks`
（管理员配置），保证工作流节点和 Skill 触发的工具调用也在观测范围内。

### 4.3 脱敏（强制）

Hook 收到的 payload 经 `redact()` 过滤，以下键**永不出现**：

```
token_hash  grants  manifest  authority  credential_hash
admin_hash  api_key  credential
```

`redact()` 对映射做键过滤；`core._resolve_hook` 保证 Hook 拿不到凭据，
因此 Hook **不能**成为第二条身份路径，也不能读取授权集合。

### 4.4 失败即失败

| 情形 | 错误码 | 说明 |
|---|---|---|
| Hook 未安装/未标记 | `HOOK_UNAVAILABLE` | 运行 `failed`，fail closed |
| Hook 抛异常 | `HOOK_FAILED` | 只暴露异常**类型名**，不暴露 message/traceback |
| Hook 成功 | — | 透传，不影响结果 |

Hook 抛出的 `AiosError` 原样传播，便于扩展用错误码表达业务拒绝。

---

## 5. 与执行循环的关系

治理嵌在 `step_agent` 内，位于既有不变量之间：

```
permit(ai.generate)
  → guard(预算 / 期限 / 步数)          M1 M2 M3
  → schema_validate(input)
  → guardrail(input) + hook(pre_run)          §2 §4
  → [approval_required] → waiting_approval 挂起  §3
  → 模型调用 …（工具调用内再次 guard + hook(pre_tool/post_tool)）
  → guardrail(output) + hook(post_run)        §2 §4
  → terminate(succeeded)
```

因此：

- 挂起前预算已校验，不会"白跑"再要审批；
- Guardrail 阻断记为 `failed`，带错误码，可审计；
- 审批放行不重置预算、不放宽工具范围、不改变终止条件。

---

## 6. 状态机补充

新增运行状态 **`waiting_approval`**：

| 状态 | 可被调度器拾取 | 可 `resume` | 可 `pause` | 终态 |
|---|---|---|---|---|
| `waiting_approval` | **否** | 是（仅经 `admin.approvals.decide`） | **否**（`INVALID_STATE`） | 否 |
| `paused` | 否 | 是（`run.resume`）；若 checkpoint 带闸门 id，则该闸门必须已批准 | 是（幂等） | 否 |

- `run.resume` 不能释放 `waiting_approval`。实现上，checkpoint 中存在
  `approval` 的 run 只能在该闸门状态为 `approved` 时恢复；`waiting_approval` 与
  "从 `waiting_approval` 暂停过的" `paused` 都覆盖到。违反者 `INVALID_STATE`。
- `run.pause` 拒绝 `waiting_approval`，否则"暂停再恢复"会把待批状态洗成普通暂停。
- 应用挂起/停止（`suspend_owner`）跳过 `waiting_approval`：这些 run 本就停在闸门上，
  不转成 `paused`；应用恢复后它们仍等管理员决策。
- 因此 `waiting_approval` 回到执行的唯一路径是 `admin.approvals.decide` 的批准路径；
  拒绝路径是 `cancelled`。

---

## 7. 安全约束汇总

1. 身份只来自凭据：审批人取认证凭据，应用令牌不能审批自己的闸门。
2. Hook 不持凭据：`redact()` 剥离授权与凭据字段，且只认带标记的扩展函数。
3. Guardrail 不可放宽：只能阻断，schema 不接受放行语义。
4. 释放仍重校验：`Runs.context()` 在恢复时重查凭据与授权交集。
5. 失败关闭：Hook 缺失/异常、未知 Guardrail、非法闸门状态一律拒绝而非降级。
6. 待批闸门不可由应用释放：`run.resume` 对未批准的闸门、`run.pause` 对
   `waiting_approval` 均报 `INVALID_STATE`；应用挂起不改变闸门状态。
7. 审批 ID 无碰撞：完整 subject 哈希 + `(run_id, subject)` 任意状态幂等，使重规划与
   重试可以安全地再次请求同名阶段的闸门。