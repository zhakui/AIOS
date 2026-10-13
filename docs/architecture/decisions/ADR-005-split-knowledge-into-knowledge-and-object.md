# ADR-005 — `knowledge.*` 的两套实现拆成 `knowledge.*` 与 `object.*`

**状态**：已采纳
**来源**：SYS-001 / docs/refactor-plan.md 决策 2

## 背景

`knowledge.*` 命名空间下长期并存两套互不相干的实现：

| 实现 | 数据表 | RPC | 语义 |
|---|---|---|---|
| `services/knowledge/documents.py::Documents` | `collections` / `documents` / `chunks` | `knowledge.collection.*`、`knowledge.document.*`、`knowledge.ingest`、`knowledge.index_document`、`knowledge.retrieve`、`rag.*` | 集合与文档知识：切块、BM25 + 余弦检索、带 ref 的 grounded answer |
| `services/objects/index.py::VectorIndex` + `core._storage` | `objects` / `vectors` / `index_jobs` | `knowledge.index`、`knowledge.vector_search`、`knowledge.search`、`knowledge.derive` | 私有对象派生知识：把应用自己 `storage.put` 的对象嵌入向量并检索 |

两者既不同源也不同生命周期，且撞名到了无法自解释的程度：

- `knowledge.index`（对私有对象做 embedding）与 `knowledge.index_document`（对文档建索引）
  是两种完全不同的机制，却共享前缀。
- `knowledge.search`（对私有对象做子串匹配）与 `rag.retrieve`（对集合做 BM25 + 余弦）
  是两种检索语义，却都在"知识"名下。
- `knowledge.retrieve` 与 `rag.retrieve` 是同一方法的纯别名。

应用开发者无法从方法名判断该用哪一个，这不是文档能补救的问题。

## 决策

把私有对象派生知识整体迁到新命名空间 **`object.*`**：

```
knowledge.index           -> object.index
knowledge.vector_search   -> object.vector_search
knowledge.search          -> object.search
knowledge.derive          -> object.derive
```

`knowledge.*` 之后只表示集合与文档知识，一个命名空间一种含义。

实现上的变化：`core._storage` 的入口条件由 `method.startswith("knowledge.")` 改为
`method.startswith("object.")`，与 `storage.*` 并列——这正好说明了归属：这两组方法操作
的是同一批 `objects` 表数据。

## 备选方案与否决理由

1. **保留 `knowledge.*`，只在文档里区分** —— 否决。撞名本身就是缺陷来源，
   文档不能解决"这两个 index 有什么区别"这种每次都要查的问题。
2. **反过来把集合知识改成 `collection.*`** —— 否决。`collection.create/list/share`
   已经存在，扩成 `collection.*` 会与 `collection` 这个"一个集合"的资源概念再次撞名，
   且 `knowledge` 一词在 RAG 语境下已是通用词，迁移收益为负。
3. **加一个新权限域 `object.read/write` 代替 `knowledge.read/write`** —— 否决，
   超出本次范围。权限名保持不变意味着这是一次纯命名迁移，调用方只需改方法名，
   不必重新评估授权。

## 影响

- **破坏性变更**，记录于 `catalog.MIGRATIONS`（0.3 → 0.4）。
- 权限不变（仍为 `storage.private` + `knowledge.read/write` + `ai.embed`），
  行为、返回值、错误码均不变。
- 三套语言 SDK 同步改名：Rust 的 `knowledge_extra()` → `objects()`，
  Android 新增 `PlatformServices.Objects`，C 的符号前缀 `aios_knowledge_*` → `aios_object_*`。

## 关联

- `contracts/02-capability.md`、`contracts/05-runtime-and-deployment.md`、
  `contracts/06-platform-services.md` 同步更新。
- `docs/refactor-plan.md` §6.3 决策 2。