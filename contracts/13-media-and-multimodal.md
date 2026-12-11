# 13 — 媒体 Blob 与多模态生成

本文件是 P2 阶段「媒体 blob 存储」「持久租约 generation」「多模态生成输入」三项能力的对外契约。
对应实现：`aios/services/media/media.py`、`aios/models/tasks.py::_media_parts`、
`aios/models/backends.py`、`aios/control/broker.py::_next_generation`。

`contracts/04-hardware.md` 明确禁止把原始 PCM、视频帧、张量通过本 JSON RPC 传输。
**本契约不违反该约束**：一个 blob 是一张有界静态图或一段有界压缩音频，只上传一次，
之后按 `media_id` 引用；没有帧流、没有连续缓冲、没有 DMA 传递。图片用于模型输入，
压缩音频用于 `audio.play_media` 与硬件 ASR，两者都不把原始 PCM/视频帧放入 JSON。
它要解决的是"模型调用能引用图片、播放器能引用音频，而不必把字节在每次提示、检查点和
事件日志里反复搬运"。

---

## 1. 为什么是句柄而不是内联

把图片 base64 直接内联进 `prompt` 看似更简单，实则有三个问题：

1. **重复搬运**：同一张图每次调用都要重新编码、重新计入检查点与 `state_bytes`；
2. **无法撤销**：一帧在隐私上被判定"必须停止输出"时，内联副本已经无处可撤；
3. **无法归因**：拿不到 digest，也就无法在事件/审计里指认"模型看到的到底是哪张图"。

句柄 + digest + 租约绑定把这三件事都变成可判定的。

---

## 2. 媒体 Blob（`kind="media"`）

### 2.1 定义与约束

| 约束 | 值 | 错误码 |
| --- | --- | --- |
| mime 白名单 | 图片：`image/png` `image/jpeg` `image/webp` `image/gif` `image/bmp`；压缩音频：`audio/mpeg` `audio/mp4` `audio/aac` `audio/ogg` `audio/opus` `audio/flac` | `INVALID_ARGUMENT` |
| 单个 blob 体积 | ≤ `resources.media.max_blob_bytes`（默认 256 KiB，上限 4 MiB） | `QUOTA_EXCEEDED` |
| 本 installation 总量 | ≤ `resources.media.quota_bytes`（默认 2 MiB） | `QUOTA_EXCEEDED` |
| 空 blob | 拒绝 | `INVALID_ARGUMENT` |
| base64 合法性 | `validate=True` 严格解码 | `INVALID_ARGUMENT` |
| 未知字段 | 封闭参数集 | `UNSUPPORTED_FIELD` |

mime 是白名单而非自由字符串：它正是告诉消费方如何解释字节的信息，
无法识别的类型会静默退化成"一段文本"。

`ai.generate` 的 `media` 只接受 `image/*`；音频 blob 供 `audio.play_media` 与硬件 ASR
使用，不会以 `image_url` 的形式发给模型。`audio/wav`、`audio/pcm` 等原始 PCM 容器
不在白名单内——原始音频仍只能走 P4 的流式数据面，或经 `audio.recognize` 的既有入参。

### 2.2 RPC

| 方法 | 权限 | 说明 |
| --- | --- | --- |
| `media.put {name, mime, content_base64, lease_id?}` | `media.write` | 返回 `{media_id, digest, bytes, ...}` |
| `media.get {media_id}` | `media.read` | **只返回元数据与 digest，不返回字节** |
| `media.list` | `media.read` | 本 installation 的 blob 列表（上限 100） |
| `media.delete {media_id}` | `media.write` | 删除并释放配额 |

**字节不回传给应用**：`media.get` 只给元数据。这是有意的单向设计——
媒体字节离开平台的唯一出口是模型请求，审计面因此只有一个方向。

blob 计入 `state_budget`（`policy/rules.py`）与 `resources.media.quota_bytes`；
卸载时随 `owner` 级联删除（`admin.py::_uninstall`）。

---

## 3. 租约 generation：陈旧缓冲的检测

`contracts/04-hardware.md` 要求缓冲携带 generation 并在撤销时停止输出。
本平台用**持久递增的 generation 计数器**实现这一点：

- 每次 `resource.acquire` 从 `meta['lease.generation']` 取下一个值（数据库内原子自增）。
- blob 若绑定租约（`lease_id`），同时记录当时的 `generation`。
- 读取绑定 blob 时：
  - 租约不存在（已释放/过期/重启后失效）→ `LEASE_INVALID`，提示"需要重新采集"；
  - 租约存在但 `generation` 不一致 → `LEASE_STALE`，提示"属于被取代的一代"。

**为什么计数器必须持久而租约可以不持久**：租约本身不跨重启（`contracts/03-resource.md`
已声明），但如果计数器也随进程归零，重启后重新获取的租约可能复用旧 generation，
被撤销的采集就会重新"看起来有效"。计数器持久、租约不持久，才既满足 fail closed，
又不改变既有的租约生命周期语义。

绑定只接受采集类租约（`camera.semantic` / `audio.input`）；绑到 `audio.output` 之类
非采集租约 → `INVALID_ARGUMENT`。

---

## 4. 多模态生成（`ai.generate`）

多模态有两条入口，字节都不经过客户端二次解析：

1. **AIOS 扩展 `media`**：引用平台已存储的 blob（`media_id`）。
2. **OpenAI content parts**：请求 `messages[].content` 直接携带
   `data:image/*;base64,...`。

两条入口最终都变成相同的 OpenAI content-parts 线格式。

### 4.1 `media` 扩展字段

```json
{"messages": [{"role": "user", "content": "描述这张图"}],
 "media": ["media.abc..."], "max_tokens": 256}
```

| 约束 | 值 | 错误码 |
| --- | --- | --- |
| `media` 元素个数 | 1..8 | `INVALID_ARGUMENT` |
| 仅 `generation`（`ai.embed` 不可带 media） | — | `INVALID_ARGUMENT` |
| 需 `media.read` 授权 | — | `PERMISSION_DENIED` |
| 模型 profile 须声明 `vision` 能力 | — | `NOT_SUPPORTED` |
| blob 须属于调用方 installation | — | `NOT_FOUND` |

### 4.2 OpenAI content parts

```json
{"messages": [{"role": "user", "content": [
  {"type": "text", "text": "描述这张图"},
  {"type": "image_url", "image_url": {"url": "data:image/png;base64,..."}}]}]}
```

| 约束 | 值 | 错误码 |
| --- | --- | --- |
| 图片数量 | ≤8 | `QUOTA_EXCEEDED` |
| 单张 data URL | ≤4 MiB | `QUOTA_EXCEEDED` |
| 单次图片总字节 | ≤8 MiB | `QUOTA_EXCEEDED` |
| MIME | 仅 `image/*` | `INVALID_ARGUMENT` |
| URL 形态 | 仅 data URL；不接受 http(s) | `INVALID_ARGUMENT` |
| 模型 profile 须声明 `vision` 能力 | — | `NOT_SUPPORTED` |

平台**不抓取**远程 URL；图片直接内联到后端请求。带图片的调用走
`generate_messages`，纯文本仍可走单 prompt 的 `generate`。

### 4.3 失败关闭

模型 profile 未在 `capabilities` 声明 `vision` → `NOT_SUPPORTED`，并给出改法。
这是刻意的：让"端点其实不支持图片"变成一句可执行的提示，而不是让图片被静默忽略、
返回一段基于纯文本的臆测。

### 4.4 不进会话与指纹的字节

content-parts 只在本次模型请求内存在，不进会话历史。幂等指纹也不含原始字节：
`media` 路径记录 `media_id` 列表；内联 `image_url` 路径只把每张图的 SHA-256 摘要
放进指纹，足以区分两幅不同的图，又不会把数 MB base64 复制进任务表（原始
base64 只受请求体与图片配额约束）。陈旧捕获的判定发生在解析时刻（§3），与历史无关。

---

## 5. 不变量

1. **不是数据面**：无帧流、无共享内存、无 FD 传递；只有有界静态图/压缩音频 + 句柄。
2. **字节单向**：媒体字节不回传应用，只在模型请求中离开平台。
3. **陈旧即拒**：租约撤销或被取代的采集，在进入模型前被拒绝。
4. **能力必须声明**：`vision` 未声明即拒，不静默忽略图片。
5. **可归因**：每行记录都带 digest，模型看到的字节可被指认。
6. **配额与预算**：blob 同时计入 `state_budget` 与 `resources.media.quota_bytes`，卸载级联回收。

---

## 6. 明确未实现

真实 ASR/TTS/视觉推理仍不存在：`audio.recognize`/`camera.analyze` 返回模拟值
（`control/core.py::_media`）。本契约打通的是"图片如何安全地到达模型"，
不是"图片如何被采集与理解"。摄像头/麦克风数据面、NPU 推理、模型包托管
见 `contracts/04-hardware.md` 与 `docs/plan-coverage-audit.md`。
