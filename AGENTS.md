# AGENTS.md — 车载 AIOS 开发规约

本文件是本仓库开发工作的**强制流程规范**。所有需求、架构、设计、代码必须按第 2 节的四阶段流程推进，
并按第 3 节的规则保持双向可溯源。违反门禁（Gate）的产出不得进入下一阶段。

---

## 1. 项目速览

- **形态**：面向车载场景的 AI 应用平台参考实现。`aios/` 为 Python 单进程控制面 Core（`>=3.11`），
  对外提供受控 RPC；平台服务（Memory / Knowledge / RAG / Tools / Skills / Agent / Team / Workflow /
  Session / Run / MCP / Context / Evaluation / Extensions）彼此独立可单独调用。
- **契约**：`contracts/01~06-*.md` 与 `contracts/*.schema.json` 是对外契约的**唯一事实源**。
  任何 RPC 方法、清单字段、权限语义的变更必须先改契约，再改实现。
- **分层依赖**（自下而上，禁止反向与成环）：

  ```
  foundation / storage
          ↓
  policy              # 权限、digest、ACL、护栏、审批；跨领域公共规则
          ↓
  runtime · agent · services · skills · tools · rag · memory · session · mcp · prompt
          ↓
  control →  interface  →  sdk
  ```

- **关键不变式**（违反即为缺陷，非风格问题）：
  - 身份只来自凭据，绝不从 RPC 参数取值。
  - `interface/` 只做协议适配，不含业务规则；`services/` 不感知 HTTP/SDK。
  - `policy/` 不属于任何领域包，也不依赖任何领域包（`learning` 已因此迁至领域层）。
  - `control/` 是控制面：只做鉴权、组装与资源/硬件边界，不含领域规则。
  - 分层方向由 `tests/test_layering.py` 守护，新增向上引用会被测试拦下。
  - 工作流只允许声明式 DAG + 白名单方法；无 `eval`、无任意 Python 执行。
  - 取回的外部内容一律标记为「不可信数据」，不得当作指令。
  - 模型 / 来源 / 资产身份在单个 run 内固定，运行中变更必须失败。
  - 权限在每次工具调用时重新校验，撤销授权须能取消在途执行。

### 常用命令

```sh
python -m unittest discover -s tests    # 单元测试
python -m tools.smoke                    # 端到端冒烟
python -m tools.managed_smoke            # 签名部署 + 跨应用编排
python -m aios --home .aios init         # 初始化本地 Core
python -m aios --home .aios serve        # 启动 Core（127.0.0.1:8765）
```

---

## 2. 强制开发流程

四阶段顺序执行，**不得跳阶段**。每一阶段结束必须通过对应门禁，门禁未过不得开始下一阶段。

### 阶段 1：系统需求条目化

**输入**：系统需求（用户给出的业务/系统层面描述）。
**动作**：把系统需求拆解为**无歧义、可编号、可验证**的条目，写入 `docs/requirements/system-requirements.md`。

每条目格式：

```markdown
### SYS-012 系统需求：车机离线时 RAG 检索必须可用
- **来源**：<原始系统需求出处>
- **描述**：一句话说明系统必须做到什么
- **验收要点**：可观察的判定条件（不是"性能好""体验佳"这类不可测表述）
- **优先级**：必须 / 应该 / 可以
```

要求：
- 条目粒度适中：一条需求只包含一个可独立验收的诉求；含多个诉求必须拆开。
- 不得出现"等"、"相关"、"等等"这类未穷举表述；有枚举就写全。
- 存在歧义、缺前提、需外部决策的条目，**停下来提问**，不得自行假设后继续。

### 门禁 G1：需求条目化完成

- [ ] 每条系统需求有稳定 ID（`SYS-###`），ID 一经分配不得复用或重排
- [ ] 每条都有可测的验收要点
- [ ] 无重复条目、无相互矛盾条目
- [ ] 歧义项已全部澄清

---

### 阶段 2：软件需求（功能 + 非功能）

**输入**：`SYS-###`。
**动作**：把每条系统需求转化为软件层面的**功能需求**与**非功能需求**，
写入 `docs/requirements/software-requirements.md`。

```markdown
### SFR-031 功能需求：知识库离线检索
- **来源**：SYS-012
- **描述**：Knowledge 服务在无网络时，对已索引集合提供 BM25 检索并返回带 `ref` 的命中
- **接口**：knowledge.search / rag.retrieve
- **验收要点**：断网状态下检索返回非空结果，且每条命中含 document + revision
- **异常处理**：见 NFR-0xx 错误码约定
```

```markdown
### NFR-018 非功能需求：RAG 检索延迟
- **来源**：SYS-012
- **类别**：性能
- **量化指标**：P95 检索延迟 < 300ms（单集合 10k chunk，本机环境）
- **测量方式**：tools/ 下的基准脚本，样本数与硬件需记录
```

要求：
- 每条软件需求**必须**声明 `来源`，且来源必须是已通过 G1 的 `SYS-###`。
- 非功能需求必须**量化**。无法量化的性能/可靠性/安全需求应拆为可测量项。
- 一条系统需求可派生多条软件需求；**每条系统需求至少派生一条**（否则是遗漏，不是"不需要"）。
- 硬性不变式（身份来自凭据、权限重校验、无 eval 等）至少各对应一条 `NFR`，不得只写在文档散文里。

### 门禁 G2：软件需求完备且可溯源

- [ ] 每条 `SFR`/`NFR` 都有 `来源: SYS-###`
- [ ] 每条 `SYS-###` 至少被一条 `SFR`/`NFR` 覆盖（反向覆盖检查）
- [ ] 所有 `NFR` 均已量化
- [ ] 权限、身份、审计、隐私、可观测性等安全类需求已成条列出

---

### 阶段 3：软件架构设计

**输入**：`SFR-###` + `NFR-###`。
**动作**：设计**覆盖全部软件需求**的软件架构，写入 `docs/architecture/`。

产物：
- `docs/architecture/architecture.md` — 总体架构：模块划分、职责边界、依赖方向、数据流、控制流
- `docs/architecture/decisions/ADR-###-<slug>.md` — 架构决策记录
- 更新 `docs/architecture/traceability-architecture.md` — 需求 → 架构元素映射

架构元素编号：

```markdown
### ARC-005 架构元素：Knowledge 服务索引流水线
- **覆盖需求**：SFR-031、SFR-034、NFR-018
- **职责**：接收 ingest 完成事件，切块 + 计算 embedding，写入索引存储
- **接口**：`knowledge.index` / 内部 `IndexerWorker`
- **异常处理**：
  - embedding 端点不可用 → `MODEL_UNAVAILABLE`，索引标记 `pending`，不降级为静默成功
  - 文档超限（>512 KiB / >64 页）→ `QUOTA_EXCEEDED`，不进入切块
  - 写索引中途失败 → 事务回滚，集合 revision 不前进
- **非功能落点**：延迟预算 300ms 中的 200ms 分配给本阶段（P95）
- **取舍**：见 ADR-012
```

要求：
- **覆盖率必须为 100%**：每条 `SFR-###`/`NFR-###` 至少被一个 `ARC-###` 覆盖。
- **每条 `ARC-###` 必须显式写出异常处理**：至少覆盖"输入非法/依赖不可用/部分失败/超时"四类。
  写"进行错误处理"不算，必须写出具体策略与错误码。
- 非功能需求必须有**具体落点**：分配到哪个模块的哪个环节，用什么手段保证。
- 涉及分层、依赖方向、进程/线程模型、持久化选型、协议变更的决策，必须写 ADR，含"备选方案 + 否决理由"。
- 涉及对外 RPC 方法 / 清单字段的架构变更，必须同步 `contracts/`。

### 门禁 G3：架构覆盖全部需求且异常完备

- [ ] 100% `SFR`/`NFR` 被至少一个 `ARC-###` 覆盖（用 `docs/architecture/traceability-architecture.md` 逐条核对）
- [ ] 每个 `ARC-###` 都有 ≥4 类异常的显式处理策略与错误码
- [ ] 每条 `NFR` 有可指认的实现落点，不是空话
- [ ] 所有改变分层/依赖/契约的决策有 ADR
- [ ] 受影响的 `contracts/*.md` 与 `*.schema.json` 已同步

---

### 阶段 4：软件详细设计

**输入**：`ARC-###`。
**动作**：把架构落成可编码级别的详细设计，写入 `docs/design/`。

```markdown
### DDS-007 详细设计：IndexerWorker.index_document
- **实现**：ARC-005
- **文件 / 符号**：`aios/agent/runs/executors/index.py::IndexerWorker.index_document`
- **输入**：document_id, expected_revision
- **输出**：IndexResult{document_id, revision, chunk_count, retrieval_mode}
- **处理步骤**：
  1. 读取文档并校验大小/页数上限，超限抛 `QUOTA_EXCEEDED`
  2. 按 chunk 策略切块
  3. 解析 embedding 分类的 model profile；缺失抛 `NOT_SUPPORTED`
  4. 批量求 embedding；端点失败抛 `MODEL_UNAVAILABLE`
  5. 写索引，CAS 更新集合 revision
- **异常与边界**：
  | 情形 | 行为 | 错误码 |
  |---|---|---|
  | 文档超限 | 拒绝，不落任何数据 | `QUOTA_EXCEEDED` |
  | expected_revision 不匹配 | 拒绝，提示当前 revision | `VERSION_CONFLICT` |
  | embedding 端点超时 | 指数退避 2 次后失败 | `MODEL_UNAVAILABLE` |
  | 进程在步骤 5 中断 | 事务回滚，revision 不前进 | — |
- **测试用例**：`tests/test_index.py::test_index_quota_exceeded` 等
```

要求：
- 每个 `ARC-###` 至少拆出一个 `DDS-###`；**每个 `DDS-###` 的粒度应可直接对应一个函数/类/模块**。
- 必须写清**输入、输出、处理步骤、异常与边界、测试用例**五项，缺一不可。
- 必须指名**落到的文件与符号**，路径相对于仓库根。
- 必须指明**测试用例名称**；写"补充单测"不算。

### 门禁 G4：详细设计可编码且可测

- [ ] 每个 `ARC-###` 都有对应 `DDS-###`
- [ ] 每条 `DDS-###` 五项齐全，且有具体文件路径与符号名
- [ ] 每条 `DDS-###` 指名了存在的测试用例（可以是待建，但名称必须确定）

---

### 阶段 5：代码开发

**输入**：`DDS-###`。
**动作**：按详细设计实现，并补齐测试。

要求：
- **只实现已在 `DDS-###` 中设计过的内容。** 编码中发现设计不足 → 回到阶段 4 补充设计，再继续编码，
  **不得边写边改设计**，也不得在代码里塞设计之外的逻辑。
- 每处实现处标注来源注释：`# DDS-007` 或 `# ARC-005 / SYS-012`。
- 每条 `DDS-###` 指定的测试用例必须真实存在且通过。
- 不得引入 `DDS`/`ARC` 未覆盖的依赖、配置项、对外接口。

### 门禁 G5：实现完成（交付前）

- [ ] `python -m unittest discover -s tests` 全绿（贴实际输出）
- [ ] 受影响模块的冒烟通过
- [ ] 每条 `DDS-###` 的测试用例存在且通过
- [ ] 架构/契约文档与实现一致（无文档写了但没做，也无代码做了但没写）

---

## 3. 溯源规则

### 3.1 ID 体系

| 前缀 | 含义 | 存放位置 |
|---|---|---|
| `SYS-###` | 系统需求 | `docs/requirements/system-requirements.md` |
| `SFR-###` | 软件功能需求 | `docs/requirements/software-requirements.md` |
| `NFR-###` | 软件非功能需求 | `docs/requirements/software-requirements.md` |
| `ARC-###` | 架构元素 | `docs/architecture/architecture.md` |
| `ADR-###` | 架构决策记录 | `docs/architecture/decisions/` |
| `DDS-###` | 详细设计项 | `docs/design/` |

规则：
- ID 顺序递增，**一经分配永不复用、永不重排、永不删除**。作废的条目标记 `状态：作废` 并写明作废原因与替代 ID。
- 每个下游 ID 必须在正文中出现 `来源：` / `覆盖需求：` / `实现：` 字段指向上游 ID。

### 3.2 溯源链必须闭合

```
SYS-###  →  SFR/NFR-###  →  ARC-###  →  DDS-###  →  文件::符号  →  测试用例
```

四段链路要求：
1. **正向无遗漏**：每个上游 ID 至少有一个下游（`SYS` 至少一条 `SFR/NFR`；`SFR/NFR` 至少一个 `ARC`；
   `ARC` 至少一个 `DDS`；`DDS` 至少一个测试）。
2. **反向无凭空**：每个下游 ID 必须声明上游，不允许"凭空出现"的需求或设计。
3. **代码有出处**：非平凡实现（新增/修改的函数、类、公共接口）须能回溯到 `DDS-###`；
   在改动处写 `# DDS-###` 或 `# ARC-###` 注释。

### 3.3 溯源矩阵

维护 `docs/traceability.md`，每条需求一行：

| 需求 | 架构元素 | 详细设计 | 代码位置 | 测试 |
|---|---|---|---|---|
| SYS-012 | ARC-005 | DDS-007 | `aios/agent/runs/executors/index.py:120` | `tests/test_index.py::test_index_quota_exceeded` |
| NFR-018 | ARC-005 | DDS-007 | 同上 | `tests/test_index.py::test_index_latency_p95` |

规则：
- **在阶段 2/3/4/5 每次结束时更新**该文件。
- 任何一格为空即视为该阶段门禁未通过。

---

## 4. 工作方式约定

### 4.1 不确定时的默认动作

- **禁止猜测**。信息不足时按顺序：先 `Grep` / `Glob` 定位，再 `Read` 确认，然后才动手改。
- 需要跨文件统计、批量查询、交叉验证时，**写临时脚本**（放 `.scratch/`）运行一次拿到结论，
  不要靠反复单条命令拼凑。脚本用完不必提交。
- 找不到命令/配置/入口时，从 `pyproject.toml`、`Makefile`、`README.md`、`.github/workflows/ci.yml` 里查，
  **不要问用户**。
- 改代码前先读相邻同类文件，沿用既有命名、目录与实现风格。

### 4.2 停止条件

- 同一问题**连续 2 次修正仍失败** → 停止，输出：已尝试方案 + 失败输出 + 2 个候选方向。
- 需要凭据、外部账号、生产数据 → 停下来问，不得绕过或伪造。
- 需要删除/重写任务范围外的文件 → 先确认。
- 遇到 `permission denied` → 不要重试、不要换路径绕过。
- 需求/设计存在歧义且无法从仓库推断出答案 → 停下来问，不要假设。

### 4.3 汇报格式

- **完成**：说明改了什么，并贴出验证命令的**实际输出**（不贴"应该通过了"）。
- **未完成**：说明卡在哪一步、缺什么、需要谁做什么决定。

### 4.4 禁止事项

- 未经明确要求不执行 `git commit` / `git push`。
- 不提交密钥、token、`.aios/*.key`、`.aios/*.token` 等敏感文件。
- 不为了让测试通过而删除测试、跳过断言、放宽校验。
- 不改动与当前任务无关的文件。
