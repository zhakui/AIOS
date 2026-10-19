# 详细设计

每条 DDS 对应一个可编码单元，五项齐全，路径相对仓库根。

**当前批次：长输出防截断（思考型模型）**，实现 ARC-004/005/006/007。
历史批次见文末。

---

### DDS-003 详细设计：`infra/truncation.py` 的截断判定
- **实现**：ARC-004
- **文件 / 符号**：`aios/infra/truncation.py::classify`
- **输入**：`text`（生成内容，可为空串）、`finish_reason`（`str` 或 `None`）、
  `max_tokens`（本次请求额度）、`completion_tokens`（供应商报告的输出 token，可为 `None`）
- **输出**：`{"truncated": bool, "reason": str, "break_at": int}`。`reason` 取值：
  `"length"`（供应商报告配额耗尽）、`"incomplete_structure"`（弱规则命中结构未闭合）、
  `""`（未截断）
- **处理步骤**：
  1. **强标记**：`finish_reason == "length"` → 立即返回 `truncated=True, reason="length"`，
     `break_at=len(text)`。**不看内容是否为空** —— 这是当前 100% 漏判的情形
  2. `finish_reason` 为 `None` → 进入弱规则；为其他字符串（`stop` / `content_filter` 等）
     → 返回未截断，**不做任何启发式判断**
  3. **弱规则**（仅在 `finish_reason is None` 时执行）：只看**尾部 `TAIL_WINDOW=4096` 个字符**，
     检测三类未闭合——JSON 的 `{`/`[` 计数未归零、Markdown 的 ``` 围栏数为奇数、
     字符串字面量未闭合（未转义的引号计数为奇）。命中即 `truncated=True,
     reason="incomplete_structure"`，`break_at` 为尾部窗口起点
  4. `completion_tokens >= max_tokens` 且未命中上述任何一条 → **不判截断**。
     token 顶到上限但供应商说 `stop` 时，供应商是权威
- **异常与边界**：
  | 情形 | 行为 | 错误码 |
  |---|---|---|
  | `text` 为空 | 强标记照常生效；弱规则下空串视为未截断 | — |
  | `finish_reason` 非字符串且非 `None` | 调用方（backend）拒绝，不进入本函数 | `BACKEND_ERROR` |
  | 文本含中文/emoji | 尾部窗口按**字符**切分，不做字节偏移换算 | — |
  | 文本恰好在窗口边界截断 | 可能漏判（窗口外仍有未闭合结构）；可接受，强标记兜底 | — |
- **测试用例**：
  - `tests/test_truncation.py::test_a_length_finish_is_truncation_even_with_content`
  - `tests/test_truncation.py::test_a_normal_stop_is_never_flagged`
  - `tests/test_truncation.py::test_a_missing_finish_reason_falls_back_to_structure`
  - `tests/test_truncation.py::test_classify_scans_only_the_tail`

### DDS-004 详细设计：backend 四条路径透传 `finish_reason`
- **实现**：ARC-004
- **文件 / 符号**：`aios/models/backends.py::OpenAICompatibleBackend.generate_messages`
  （`generate` / `stream_generate` / `agent_step` 均经由它或共享同一份响应解析）
- **输入**：供应商响应 JSON（已在 `response.json()` 中取得）
- **输出**：结果对象新增 `"finish_reason"` 键，取 `response.get("finish_reason")`，
  校验为 `str` 或缺失
- **处理步骤**：
  1. 非流式路径：解析 `response.json()` 后，`choice = data["choices"][0]`，
     `finish_reason = choice.get("finish_reason")`
  2. `require(finish_reason is None or isinstance(finish_reason, str), "BACKEND_ERROR", ...)`
  3. 放入返回 dict 的 `finish_reason`
  4. 流式路径：累计 chunk 的 `delta` 不含 `finish_reason`，它出现在以 `data: [DONE]`
     之前的**最后一个含 `finish_reason` 的 chunk** 的 `choice` 中；在该处捕获
  5. `agent_step` 路径复用 `generate_messages` 的响应解析，故自动获得该字段
- **异常与边界**：
  | 情形 | 行为 | 错误码 |
  |---|---|---|
  | 供应商未返回该字段 | 结果对象中为 `None` | — |
  | 字段类型非字符串 | 拒绝，不静默转成 `None` | `BACKEND_ERROR` |
  | 流式全程无 `finish_reason`（如连接中断） | 现有流错误路径先触发 | 既有码 |
- **测试用例**：
  - `tests/test_truncation.py::test_finish_reason_reaches_the_task_result`
  - `tests/test_truncation.py::test_a_non_string_finish_reason_is_refused`

### DDS-005 详细设计：模型档案声明输出上限
- **实现**：ARC-005
- **文件 / 符号**：`aios/infra/catalog.py`（模型档案加载）；`aios/models/tasks.py::AIRuntime.submit`
- **输入**：模型档案 JSON 的可选 `max_output_tokens`；请求的 `max_tokens`
- **输出**：校验通过则照常建任务；否则 `INVALID_ARGUMENT`
- **处理步骤**：
  1. `models/tasks.py` 的 `SUBMIT_FIELDS` 不变（`max_output_tokens` 不是请求字段，是档案字段）
  2. `submit` 中 `select_backend(profile_name)` 之后，取该档案的 `max_output_tokens`
  3. 档案未声明 → 上限沿用平台默认（这原本是各处硬编码的 `4096`，现为 131072 / 128K）
  4. 声明为正整数 → 上限取该值
  5. `require(1 <= max_tokens <= ceiling, "INVALID_ARGUMENT", ...)`，消息同时报出请求值与上限值
  6. 档案加载期校验：`max_output_tokens` 若存在且不是正整数 → 档案加载报错（不静默忽略）
- **异常与边界**：
  | 情形 | 行为 | 错误码 |
  |---|---|---|
   | 档案未声明 | 沿用平台默认 131072（128K） | — |
  | 声明非正整数 | 档案加载时失败 | 档案校验错误 |
  | 请求超上限 | 提交时拒绝，**不建任务、不计费** | `INVALID_ARGUMENT` |
  | 请求上限恰等于声明值 | 通过 | — |
- **测试用例**：
  - `tests/test_truncation.py::test_a_declared_ceiling_is_enforced_at_submit`
  - `tests/test_truncation.py::test_an_undeclared_profile_keeps_the_platform_default`

### DDS-006 详细设计：截断自动续写
- **实现**：ARC-006、ARC-007
- **文件 / 符号**：`aios/agent/runs/router.py::Router._model_task` / `Router._maybe_resume` /
  `Router._carries` / `Router._continuation`
- **输入**：run 请求 `max_resume`（整数 `0..8`，默认 0）；checkpoint 键 `resume_round`（默认 0）、
  `carried_text`（已并入续写前缀的文本）、`carried_label`（持有该文本的 label）
- **输出**：`_model_task` 在续写时返回 `WAIT`；run 最终 `result.text` 为拼接后的完整回答
- **处理步骤**：
  1. 消费到终态 task，取 `result = task["result"]`
  2. `verdict = classify(text, finish_reason, completion_tokens=usage.completion_tokens)`
  3. 未判定为截断 → 返回 task，run 状态机照原路走完
  4. 判定为截断时：
     - 发 `run.model.truncated` 事件，只带 `label`、`resume_round`、`output_chars`、`finish_reason`
     - `resume_round >= max_resume` → **不再续写**，返回截断文本（见下「与初稿的偏差」）
     - 否则 `checkpoint["carried_text"] += text`、`carried_label = label`、`resume_round += 1`，
       发 `run.model.resumed`，`pop("pending")`，`save(row, checkpoint, "queued")`
  5. 下一 tick 重入 `_model_task`，`_continuation` 把 `carried_text` 作为 assistant 前缀消息
     追加到 `messages`（无 messages 时拼到 `prompt` 末尾），并附「从中途继续、不得重复已生成内容」的指令
  6. 续写成功后，`_model` 用 `carried_text` + 本轮文本拼出完整回答交给调用方
- **幂等 key**：`{run_id}:{label}:{generation}:r{resume_round}`（第 0 轮不带 `:r` 后缀）。
  **round 必须进入 key**：否则续写会命中首轮那条已终态的 task，`runtime.submit` 直接把被截断的旧
  结果还回来，循环停在一个永远不会变长的答案上。
- **与初稿设计的偏差（已按实现修正）**：
  - 初稿写 `checkpoint["resume_from"] = len(text)`，实现改为 `carried_text` 存全文。
    存长度无法把已生成内容送进下一次请求，而续写必须带着它，否则模型会重写整节。
  - 初稿写「预算用尽 → `LOOP_DEGRADED_NO_ANSWER` 让 run 失败」，实现改为返回截断文本并保持
    run 成功。NFR-008 要求 `max_resume=0` 不改变既有行为；默认配置下抛错会让所有既有调用方
    开始失败。截断已通过 `model.truncated` 事件与 trace 记录，不再是静默的。
  - `carried_text` 绑定 `carried_label`：续写状态挂在 run 级 checkpoint 上，被所有步骤共享，
    不绑定 label 会让同一次 run 里后一个步骤拿到前一个步骤的半截文本。
- **异常与边界**：
  | 情形 | 行为 | 错误码 |
  |---|---|---|
  | `max_resume` 非 0..8 整数 | 提交时拒 | `INVALID_ARGUMENT` |
  | 预算用尽但仍截断 | 返回截断文本，run 成功，并发 `model.truncated` | — |
  | 本轮加续写超 run 预算 | `guard()` 拒绝，原因如实呈现 | `BUDGET_EXCEEDED` |
  | 剩余 deadline 不足 | 提交时即拒 | `DEADLINE_EXCEEDED` |
  | `max_resume=0`（默认） | 截断时直接返回，行为与本特性之前一致 | — |
- **测试用例**：
  - `tests/test_truncation.py::test_a_truncated_step_resumes_and_completes`
  - `tests/test_truncation.py::test_a_resume_is_budgeted_and_bounded`
  - `tests/test_truncation.py::test_max_resume_zero_keeps_the_old_behaviour`
  - `tests/test_truncation.py::test_an_event_carries_no_generated_text`
  - `tests/test_truncation.py::test_a_resume_stops_when_the_answer_completes`
  - `tests/test_truncation.py::test_an_unfinished_but_non_truncated_answer_is_not_resumed`

### DDS-007 详细设计：`reasoning_effort` 透传
- **实现**：ARC-005
- **文件 / 符号**：`aios/models/tasks.py::SUBMIT_FIELDS` 与请求体构造；
  `aios/models/backends.py::OpenAICompatibleBackend` 请求体
- **输入**：`ai.generate` 的 `reasoning_effort`（`low` / `medium` / `high`，缺省不发送）
- **输出**：供应商请求体在调用方显式指定时含该键
- **处理步骤**：
  1. `SUBMIT_FIELDS` 新增 `"reasoning_effort"`（否则被 `UNSUPPORTED_FIELD` 拒绝）
  2. `submit` 校验取值属于枚举，否则 `INVALID_ARGUMENT`
  3. 存入 `self.active[task_id]`，由 `_execute` 取出
  4. backend 在**档案声明支持**时才把该键放进请求体；未声明支持则不发送
- **异常与边界**：
  | 情形 | 行为 | 错误码 |
  |---|---|---|
  | 取值不在枚举 | 提交时拒 | `INVALID_ARGUMENT` |
  | 未指定 | 请求体不含该键（既有调用逐字不变） | — |
  | 供应商返回 400 | **不重试**，原样作为 `BACKEND_ERROR` 上抛 | `BACKEND_ERROR` |
- **测试用例**：
  - `tests/test_truncation.py::test_reasoning_effort_is_validated_and_forwarded`
  - `tests/test_truncation.py::test_omitting_reasoning_effort_changes_nothing`

---

## 历史批次：空气质量能力

### DDS-001 详细设计：`workflow-air-quality.json`（空气质量查询 Workflow）