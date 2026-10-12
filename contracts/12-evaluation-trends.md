# 12 — 评测数据集与指标趋势

本文件是 P2 阶段「评测数据集与指标趋势」的对外契约。
对应实现：`aios/assets/definitions.py::dataset`、`aios/services/evaluations.py`、
`aios/services/steps/evaluation.py`、`aios/infra/database/store.py::eval_results`。

`evaluation.run` 早就存在，但它只回答"这次过了几个"。提示词工程要规模化，
需要回答的是三个更难的问题：**这套断言固定吗？这段时间变好还是变坏？这次改动
有没有把本来能过的用例弄挂？** 本契约覆盖这三点。

---

## 1. 数据集（dataset 资产）

### 1.1 定义与校验

数据集是版本化、不可变的平台资产（`kind = "dataset"`），复用既有资产模型：
digest、撤销、共享、配额、`dataset.register`/`dataset.read`/`dataset.share` 权限。

```json
{
  "cases": [
    {"name": "hello", "input": "hello", "contains": ["hello"]},
    {"name": "route", "input": "去机场", "output_schema": {"type": "object"}}
  ],
  "description": "可选，≤1024 字符"
}
```

| 约束 | 值 | 错误码 |
| --- | --- | --- |
| 用例数 | 1..64 | `INVALID_ARGUMENT` |
| 用例字段 | 仅 `name`/`input`/`contains`/`not_contains`/`output_schema` | `INVALID_ARGUMENT` |
| `contains`/`not_contains` | ≤8 条字符串 | `INVALID_ARGUMENT` |
| 每个用例至少一条断言 | contains/not_contains/output_schema 三选一以上 | `INVALID_ARGUMENT` |
| 显式 `name` 在数据集内唯一 | — | `INVALID_ARGUMENT` |

用例携带**断言**而非期望文本，因此同一数据集在模型或提示词改动后仍然有效。

### 1.2 版本不可变

沿用 `Assets.put` 语义：同 `(owner, kind, name, version)` 的内容 digest 必须一致，
否则 `VERSION_CONFLICT`；改内容必须发新版本。

### 1.3 RPC

`dataset.register` / `dataset.list` / `dataset.get` / `dataset.share` / `dataset.revoke`，
走与 Skill/Agent 相同的 `_asset_method` 路径。

---

## 2. 评测运行与指标记录

### 2.1 两种取数方式

`evaluation.run` 接受：

| 参数 | 语义 |
| --- | --- |
| `cases` | 内联用例（既有行为） |
| `dataset_id` | 钉定一个数据集版本 |

二者互斥的语义由参数自然决定：给了 `dataset_id` 就用数据集的用例。

### 2.2 版本钉定

解析发生在**提交时**（不可读/已撤销的数据集直接拒绝提交，不浪费一次运行），
并写入 checkpoint（`dataset_pinned`）。因此一次运行的全部用例都按**同一个版本**
打分，即使运行中数据集被撤销或发了新版本——资产版本不可变保证钉住的 id 内容不变。

### 2.3 指标归因

终步把一行写入 `eval_results`：

| 字段 | 归因意义 |
| --- | --- |
| `agent_id` + `agent_digest` | **改动提示词会改变 digest**；只记 id 会把提示词变化混进"同一 agent"的对比 |
| `dataset_id` + `dataset_version` + `dataset_digest` | 指标对应哪套断言的哪个版本 |
| `failed_cases` | 按 case `name` 记录失败项；回归报告从这里读 |
| `model_calls`/`tool_calls`/`elapsed_ms` | 成本维度 |

**agent 资产在记录时不可用（如刚被撤销）→ digest 记为空串**，而不是让整个评测
在终步失败：digest 是对比元数据，不是运行结果。

### 2.4 记录幂等

按 `run_id` 幂等：进程若在"插入指标"与"终态落库"之间崩溃，恢复的运行会重放终步。
此时按 checkpoint 里的 `recorded` 标志**无法**防重（终步返回后 checkpoint 不再保存），
因此幂等性由数据库层保证：已有该 `run_id` 的行就直接返回已记录的结果。

---

## 3. 趋势（evaluation.trend）

```json
{
  "agent_id": "...",
  "evaluations": 4,
  "points": [ ...按 created 升序的 eval_results 视图... ],
  "pass_rate": {"first": 0.5, "last": 1.0, "min": 0.5, "max": 1.0,
                "mean": 0.75, "trend": 0.5},
  "distinct_agent_digests": ["d1", "d2"]
}
```

| 参数 | 说明 |
| --- | --- |
| `agent_id` | 必填 |
| `dataset_id` | 可选；过滤到同一套断言（**推荐**——混数据集的通过率均值没有意义） |
| `limit` | 1..100，默认 20 |

`distinct_agent_digests` 让趋势自己暴露"这段时间内提示词改过几次"：
若 >1，跨点的通过率变化可能来自提示词而非模型，应改用 compare 定位。

---

## 4. 回归对比（evaluation.compare）

```json
{
  "baseline": {...}, "candidate": {...},
  "prompt_changed": true,
  "pass_rate": {"baseline": 1.0, "candidate": 0.5, "delta": -0.5},
  "fixed_cases": [], "regressed_cases": ["bye"],
  "unresolved_failures": [],
  "verdict": "regressed"
}
```

### 4.1 硬性约束

| 约束 | 错误码 | 理由 |
| --- | --- | --- |
| baseline ≠ candidate | `INVALID_ARGUMENT` | 自比无意义 |
| 两侧 dataset_id + dataset_version 相同 | `CONFLICT` | 跨数据集/跨版本的通过率差异不可归因 |
| 失败用例一律以数据集的 `name` 标识（不得出现 `case-N` 位置标签） | `CONFLICT` | 位置标签会把不同问题静默比在一起 |

第三条的判定对象是**两侧失败用例的并集**：对比只 diff 失败集合，因此只要参与 diff 的
用例都有名字即可定位；未命名但通过的用例不进入 diff，不影响结论。

### 4.2 语义

- `fixed_cases` = baseline 失败、candidate 通过 —— 改动修好的。
- `regressed_cases` = baseline 通过、candidate 失败 —— **改动弄挂的（必须显式列出）**。
- `unresolved_failures` = 两侧都失败。
- `prompt_changed` = 两侧 agent_digest 不同。
- `verdict`：`regressed` / `improved` / `unchanged`（按 pass_rate 差值）。

### 4.3 归属

`result`/`trend`/`compare` 都要求 `evaluation.run` 权限，且只读**本 installation**
记录的行；`run_id` 不属于调用者 → `NOT_FOUND`。卸载级联删除 `eval_results`。

---

## 5. 不变量

1. **断言集不可变**：数据集版本与 digest 钉进每次评测。
2. **指标可解释**：每行同时归因 agent_digest 与 dataset 版本三元组。
3. **对比不跨断言集**：不同数据集/版本/未命名 case 直接拒绝，不报一个看似合理的数。
4. **记录不重复**：run_id 幂等，崩溃恢复不双计。
5. **读不到别人的指标**：归属隔离 + 卸载级联。