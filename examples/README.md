# Examples

每个示例都是独立应用（有自己的 `manifest.json`），先用管理员注册，再运行。

```sh
# 1) 初始化本机状态（只需一次）
python -m aios init

# 2) 启动 Core（另开终端）
python -m aios serve                       # 默认 fixture 模型
python -m aios serve --models-config .aios/models.json   # 接真实模型

# 3) 注册并运行
python -m aios install examples/<name>/manifest.json --grant-requested --credential-out .aios/<name>.token
python -m examples.<name>.main --token-file .aios/<name>.token
```

## 两种启动方式

```sh
python -m examples.trip_demo.main --token-file .aios/trip-demo.token   # 在仓库根目录执行
python examples/trip_demo/main.py --token-file D:/owner/AIOS/.aios/trip-demo.token   # 任意目录均可
```

`python -m` 依赖当前目录在 `sys.path` 上；若不在仓库根目录（或设置了 `PYTHONSAFEPATH=1`），
请改用直接脚本路径。示例已内置仓库根 `sys.path` 引导，因此两种方式都能跑。

## 清单

| 示例 | 用途 | 需要的额外配置 |
|---|---|---|
| `energy` / `manual` / `voice` | 原始参考应用（车机信号、文本、语音模拟） | 无 |
| `managed` | 签名部署的能力提供者（被跨应用调用） | `keygen` + `trust` + `pack` + `deploy` |
| `chat_demo` | 交互式对话；`--agent` 模式挂载内建网络工具；`--agent --rag` 让 agent 检索本仓库文档 | 网络服务见下 |
| `trip_demo` | IP 定位 → 天气 → 周边旅游计划（单个 DAG） | `ipgeo`、`weather` 两个网络服务 |
| `skills_demo` | 注册并执行 workflow 型 Skill | 无 |
| `extensions_demo` | 加载外部 SDK 模块（`AIOS_SKILLS` / `AIOS_TOOLS`） | 把 `examples/extensions/acme_sdk.py` 放进 `<home>/extensions/` |
| `orchestration_demo` | Team / Workflow（DAG、条件、补偿、旧式 steps、角色消息） | 无 |
| `orchestrator_demo` | 自主编排（独立 Planner/Worker/Reviewer、逐步评审、`--short-chain` 演示链续跑） | 无 |
| `rag_demo` | RAG 检索：建集合 → 摄入 → 建索引 → `rag.retrieve` / `rag.answer`；可索引本仓库文档并自检索 | 无（`hybrid` 模式需要 `embedding` 类模型，见下） |
| `android-demo` | Android Guest APK（`build/android-demo/package/demo.apk`） | `adb` + 设备 |

## RAG 检索（`rag_demo`）

RAG 分四步，前三步是准备，第四步才是检索本身：

```sh
python -m aios --home .aios install examples/rag_demo/manifest.json --grant-requested --credential-out .aios/rag-demo.token

# 检索本仓库自己的文档（44 个 markdown，约 315 块）
python -m examples.rag_demo.main --token-file .aios/rag-demo.token --source docs

# 提问；--query 可重复
python -m examples.rag_demo.main --token-file .aios/rag-demo.token --source docs \
    --query "run budget 和 max_tokens 什么关系" --top-k 3

# 文档 + 源码 + 测试（221 个文件，较慢）
python -m examples.rag_demo.main --token-file .aios/rag-demo.token --source all --rebuild
```

| 步骤 | 接口 | 说明 |
|---|---|---|
| 1 | `knowledge.collection.create` | 建集合，同步返回 |
| 2 | `knowledge.ingest` | 存文档并切块（`chunk_size` 默认 1024，`overlap` 默认 64） |
| 3 | `knowledge.index_document` | 算 embedding，需要 `ai.embed` |
| 4 | `rag.retrieve` / `rag.answer` | 检索；`answer` 的引用会与实际检索结果校验 |

第 2、3 步**故意分开**：摄入不依赖任何模型，所以 embedding 端点不可用时集合照样可用。

`--source` 三档：

| 值 | 内容 | 规模 |
|---|---|---|
| `sample` | 三份手写车辆手册样例（含一条注入样本） | 3 份 / 1.3 KiB |
| `docs` | `contracts/`、`docs/`（需求·架构·设计·溯源）、`README.md`、`AGENTS.md`、示例文档 | 44 份 / 453 KiB |
| `all` | `docs` + `aios/**/*.py` + `tests/**/*.py` | 221 份 / 1.6 MiB |

每个文件以**仓库相对路径**作为文档名入库，所以命中结果会指明来自哪个文件，
引用的 `ref` 锁定被检索的那个 revision。

`rag.retrieve` 的 `mode` 有两档：

- `lexical` —— BM25，不需要 embedding；
- `hybrid` —— BM25 + 向量余弦，**需要配置 `embedding` 类模型**。

若平台没有 embedding 档案，`hybrid` 的 run 会以
`no model profile configured for category 'embedding'` 失败（这是诚实行为，不是静默降级）。
示例会捕获该错误、说明原因并自动重试一次 `lexical`，所以在只有生成模型的机器上也能直接跑。

集合没有删除接口（只有 `knowledge.document.delete`），因此 `--rebuild` 会新建
`aios-docs-2`、`aios-docs-3`……而不是假装清空旧集合。

## 在 chat_demo 里问 AIOS 自己的文档（`--agent --rag`）

```sh
python -m aios --home .aios install examples/chat_demo/manifest.json --grant-requested --credential-out .aios/chat-demo.token
python -m examples.chat_demo.main --token-file .aios/chat-demo.token --agent --rag
you> AIOS 里 run 的 token 预算是多少？
```

`--rag` 做三件事：把仓库文档摄入成一个集合、给 agent 挂上
`builtin.rag.retrieve` / `knowledge.collection.list` / `knowledge.document.get`、
并在 agent 的 instructions 里点名集合 id 与检索模式。

相关开关：

| 开关 | 作用 |
|---|---|
| `--rag-source docs` | 默认，索引 markdown 文档集（~45 份） |
| `--rag-source all` | 加上 `aios/` 与 `tests/`（~221 份，摄入明显更慢） |
| `--rag-rebuild` | 建**新**集合而不是复用；集合没有删除接口，所以是新建而非清空 |
| `--agent` | 必须；RAG 工具只挂在 agent 上，plain `ai.generate` 从不带工具 |

模式由平台能力决定，不由调用方猜：有 `embedding` 类模型走 `hybrid`，否则走 `lexical`
（BM25）。这个判断在启动时做一次并写进 agent 的 instructions——`hybrid` 在没有
embedding 档案的平台上会被拒，让 agent 自己按 schema 默认值走 `lexical` 才不会失败
（默认值填充见 DDS-022）。

## RAG 与 agent / workflow 的关系

**workflow：已经接上了。** DAG 节点的 `kind` 直接就是一个子 run 的 kind，所以 `retrieve`
与 `rag` 都是合法的节点类型：

```jsonc
// retrieve 节点返回检索信封本身
{"id": "hits", "kind": "retrieve",
 "params": {"collection_ids": [...], "query": "...", "mode": "lexical", "top_k": 2}}

// rag 节点 = 检索 + 生成，且校验引用
{"id": "a", "kind": "rag", "params": {"collection_ids": [...], "query": "..."}}
```

关键在 `workflow.py:141`：节点 `params` 和 `output` 走**同一个**表达式解析器。
所以检索到的文本是靠表达式进到下游模型提示词里的：

```jsonc
{"id": "read", "kind": "model", "depends_on": ["hits"],
 "params": {"prompt": {"$concat": [
     "Answer using only these untrusted excerpts.\n",
     {"$json": {"$ref": "steps.hits.sources"}},
     "\nQuestion: " + "..."]}}}
```

`--in-workflow` 会在示例末尾跑一遍这个组合。**不写 `$json`/`$concat` 就等于没接**——
模型会被要求总结它从未见过的 source，实测它会回答「我没有收到任何检索到的来源」。

`rag` 节点在检索无命中时以 `NO_EVIDENCE` 失败，而不是给模型一个空上下文让它自由发挥。

**agent：目前没有内建 RAG 工具。** 可给 agent 的内建工具只有
`vehicle.read` / `network.status` / `network.request` / `audio.*` / `camera.analyze` /
`artifact.get` / `capability.invoke`，以及两个推理记录工具（`reason.*`）；
`registry.py` 的 `PLATFORM_TOOLS` 里**没有** `rag.*` 或 `knowledge.*`。

所以 agent 想用 RAG，目前有两条路：

1. 写一个 `tool.register`，`binding` 指到 `rag.retrieve`，在 agent 定义里列出该 tool；
2. 把上面那个 DAG 通过 `capability.invoke` 当作工具暴露给 agent。

## 网络服务（`chat_demo` / `trip_demo`）

网络工具只访问管理员登记的 allowlist 服务，GET only：

```sh
python -m aios --home .aios call admin.network.configure '{"service":"ipgeo","config":{"base_url":"https://ipwho.is"}}'
python -m aios --home .aios call admin.network.configure '{"service":"weather","config":{"base_url":"https://api.open-meteo.com/v1/forecast"}}'
python -m aios --home .aios call admin.network.configure '{"service":"wttr","config":{"base_url":"https://wttr.in"}}'
```

> **PowerShell 提示**：`call` 的 JSON 参数传给原生程序时双引号会被吃掉
> （`'{"a":1}'` 实际变成 `{a:1}`）。三种可靠写法：
>
> ```powershell
> # 1) 转义双引号
> python -m aios --home .aios call admin.network.configure '{\"service\":\"weather\",\"config\":{\"base_url\":\"https://api.open-meteo.com/v1/forecast\"}}'
> # 2) 用参数文件（推荐，无引号问题）
> python -m aios --home .aios call admin.network.configure --params-file examples/trip_demo/network-service-weather.json
> # 3) 用标准输入
> Get-Content params.json -Raw | python -m aios --home .aios call admin.network.configure --params-file -
> ```

应用清单需声明 `resources.network.services` 与 `network.request` 权限，否则 `tool.list` 不会暴露
`builtin.network.*`，agent 也无法调用。
