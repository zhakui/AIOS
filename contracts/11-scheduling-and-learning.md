# 11 — 调度与学习

本文件是 P1 阶段「调度器」与「学习能力」两项能力的对外契约。
对应实现：`aios/services/scheduler.py`、`aios/policy/learning.py`、
`aios/runs/runs.py::Runs.finish`、`aios/infra/database/store.py::schedules / learning_signals`。

这两项能力有一个共同的诱惑：**让平台在没有人的情况下自己决定做什么、做什么权限**。
本契约的绝大部分内容就是为了把这条路堵死。

---

## 1. 共同原则

| 机制 | 存了什么 | **刻意没存什么** |
| --- | --- | --- |
| 调度器 | 运行 kind + request + 间隔 | 凭据、grants、authority 快照 |
| 学习 | 策略信号（工具偏好、检索来源） | 任何权限/凭据/manifest 字段 |

两者都从**当前凭据**取得授权，而不是从自己保存的东西。

---

## 2. 调度器

### 2.1 语义

调度器是**周期性地替应用发起一次 `run.submit`**。它不是一种新的执行路径。

### 2.2 授权来源（关键）

触发时，调度器用 `owner` + `user_id` 从存储解析出安装实例，以**该实例当前的
token_hash 与 grants** 提交运行。因此：

| 情况 | 结果 |
| --- | --- |
| 凭据已轮换 | 授权随之改变（按新凭据判定），不是沿用旧快照 |
| 应用已卸载 | `_resolve_app` 失败 → **missed**，不执行 |
| 用户未激活 | 同上 → missed |
| 应用既非 foreground 也非 background | **missed**，不执行 |

`Runs.context()` 在运行推进时仍校验 `token_hash == authority.credential_hash`，
凭据轮换会让在途运行失败（M8 保持）。

### 2.3 RPC

| 方法 | 说明 |
| --- | --- |
| `schedule.create` | 参数 `kind`、`request`、`interval_s`、可选 `start_at` |
| `schedule.list` | 本 installation 的全部调度 |
| `schedule.get` | 参数 `schedule_id` |
| `schedule.update` | 可改 `interval_s` / `request` / `state`(`active`/`paused`) |
| `schedule.delete` | 参数 `schedule_id` |

创建时的权限就是**目标运行自己的权限**（`PERMISSIONS[kind]`，如 `agent` → `agent.run`）。
`update` / `delete` 同样重新校验该权限。

| 限制 | 值 | 错误码 |
| --- | --- | --- |
| `interval_s` | 60 ~ 2592000 | `INVALID_ARGUMENT` |
| 单 installation 活跃调度数 | `resources.ai.max_schedules`，默认 16 | `QUOTA_EXCEEDED` |
| `request` 中禁止 `idempotency_key` | — | `INVALID_ARGUMENT` |
| `kind` 不得为 `orchestrator` | 自主编排不走周期触发 | `NOT_SUPPORTED` |

**为什么拒绝 `orchestrator`**：调度器每次触发都是一条**全新的链**，与前驱没有共享
`steps_done`、预算与历史；而自主编排的持续运行是"在预算/时限耗尽前把未完成步骤交给
后继"，这是状态交接，不是定时器。首期不把 `orchestrator` 暴露给 schedule；需要周期
编排的应用应自行创建带 `chain` 的新链，并接受每次都是新任务。

### 2.4 幂等键：每一次发生都必须不同

第 N 次发生使用：

```
<schedule_id>:<revision>:<fired + index>
```

`fired` 只在 `_reschedule()` 中推进，因此：

- 连续多次触发 → 键各不相同 → **每次都真的产生一个运行**；
- 同一 tick 内重试（如崩溃后重放）→ 键相同 → 幂等收敛，不会重复副作用。

这是必需的正确性条件：若每次都用同一个键，第二次之后全部会被幂等去重成空操作，
而 `fired` 计数却仍在增长。

### 2.5 补跑上界

平台停机后重启，`next_at` 可能已过期数小时。单个 tick 最多释放
`MAX_CATCH_UP` = 3 次发生，其余计入 `missed`：

```sql
overdue  = int((now - next_at) / interval_s) + 1
released = min(overdue, 3)
misses   = overdue - released
next_at  = now + interval_s
```

`missed` 必须可见，避免"停机一小时后一次性打满预算"。

### 2.6 审计与生命周期

- 每次触发/错过发出 `schedule.fired` / `schedule.missed` 平台事件。
- 提交被拒（如目标资产已删除）发出 `schedule.error`，含错误码，且**不重试同一 tick**。
- `admin.apps.uninstall` 级联删除该 installation 的全部调度。

### 2.7 表结构（`schedules`）

```
id, owner, user_id, kind, request, interval_s, next_at, state,
last_run, fired, missed, created, revision
```

**没有 `grants` / `token_hash` / `authority` 列** —— 表结构本身就是一道防线，
使得"调度器保存授权"这一实现无法写出来。

---

## 3. 学习

### 3.1 定位

`docs/agno-comparison.md` 已指出张力：自动学习与「派生状态不得成为授权来源」冲突。
本设计的取舍是**只学策略，不学权限**：

| 信号 | 含义 |
| --- | --- |
| `tool_choice` | 哪个工具调用路线在本次运行中奏效 |
| `retrieval_source` | 哪个检索来源回答了问题 |

**仅此两个信号。** 不学习权限、不学习凭据、不学习身份、不学习工具白名单。

### 3.2 证据来源与单位

信号在 `Runs.finish()` 时从**该运行自身的行**推导，不从提示词、不从模型输出、不从外部内容。

- `kind == "tool"` 的运行：其 `request.tool_id` + 自身结局 → `tool_choice`
- `workflow.node_completed` 事件 → `retrieval_source`

**为什么不用 `tool.started` 事件**：`Tools.prepare()` 的参数与权限校验可能在
`tool.started` 发出之前就拒绝调用，而那正是最值得学习的失败。

**证据单位是根运行**，不是事件、也不是子运行：一次工具调用以子运行结束，
若按子运行计数，一次 agent 运行就会产生两条观察，凭据毫无根据地被采信。
因此按 `root_id` 去重。

失败记为 `failed:<tool_id>`，同样计入 `samples` 但不计 `successes`。

### 3.3 采信门槛

`min_samples = 2`：单个根运行的观察**不足以**形成偏好。

### 3.4 输出

```json
{"signal": "tool_choice", "preferred_tools": ["builtin.vehicle.read"],
 "basis": "observed-run-outcomes"}
```

`basis` 是强制字段：任何提示都必须能说明自己是怎么来的。

### 3.5 结构上的三道防线

| 防线 | 实现 |
| --- | --- |
| 表里无处存权限 | `learning_signals` 无 `grants`/`authority`/`permission`/`token_hash`/`manifest` 列 |
| 值里写不进权限 | `_validate_signal()` 对含 `grant`/`permission`/`token`/`credential`/`authority`/`manifest` 的值报 `PERMISSION_DENIED` |
| 输出再按凭据过滤 | `hint()` 对每个工具值重新校验 `set(tool.permissions) <= set(app.grants)` |

第三道是关键：即使有人直接写库伪造信号，`hint()` 也不会把它交给模型 ——
因为 `Tools.prepare()` 在每次调用时本就会重新校验，提示无法成为第二条路径。

### 3.6 RPC（只读为主）

| 方法 | 说明 |
| --- | --- |
| `learning.preferences` | 本 installation 的偏好列表（含 samples/successes/score） |
| `learning.hint` | 参数 `signal`；`tool_choice` 需要 `tool.invoke` 权限 |
| `learning.forget` | 清空本 installation 的全部学习记录 |

**没有 `learning.write`**：应用不能直接写入信号。信号只能由运行结果推导。
这是刻意的——否则"学习"就退化成应用给自己发授权的旁路。

### 3.7 学习不得影响运行结果

`observe()` 捕获全部异常。学习是优化，不是判据：
一次已经正确完成的运行，不会因为学习侧出问题而被改判。

`Runs.finish()` 中学习调用位于终态落库与 `run.<outcome>` 事件之后。

### 3.8 生命周期

- 按 `(owner, user_id)` 隔离；换 installation / 换用户即不继承。
- `admin.apps.uninstall` 级联删除。
- 单 installation 信号数上限 256，超限 `QUOTA_EXCEEDED`（被 `observe()` 吞掉，不影响运行）。

---

## 4. 不变量汇总

1. **调度器不持有授权**：触发时用当前凭据解析 installation；表里没有权限列。
2. **调度器不越过生命周期**：未运行的应用只 `missed`，不执行。
3. **补跑有上界**：单 tick ≤ 3 次，其余计入 `missed`。
4. **每次发生键不同**：否则第二次起变成空操作而 `fired` 仍在增长。
5. **学习只学策略**：仅 `tool_choice` 与 `retrieval_source`。
6. **学习不可成为授权**：三道防线（表结构、值校验、按凭据过滤）。
7. **学习不可直接写入**：无 `learning.write`，信号只来自运行结果。
8. **学习不影响判定**：`observe()` 不抛异常，不改写已落库的终态。