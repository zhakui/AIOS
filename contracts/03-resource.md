# 资源契约 v1

> 本文为 0.1 基线。0.2 已支持嵌套配额归一化、1 GiB JSON 配额上限、网络载荷预算及 systemd 进程预算；推理租约使用声明 profile，前后台切换不再直接取消任务。当前规则见 [新增契约](05-runtime-and-deployment.md)。

```text
申请 -> 权限/状态/配额校验 -> 受限租约 -> 使用 -> 续租/撤销 -> 释放
```

租约字段：`id, app_id, user_id, resource, expires_at, profile, granted_service_level`。
`expires_at` 为 Unix 秒；租约仅在当前服务实例内有效，重启不恢复。
内部 TTL 使用单调时钟，系统校时不延长或提前结束租约。
ttl_ms 为 100..60000，默认 30000；同一时间内每应用 max_leases 默认 32，可配置 1..64。
使用/续租/释放都验证应用和用户归属；过期/撤销不可续租，必须重新申请。

| 资源 | 权限 | 全局容量 | 实际功能 |
|---|---|---|---|
| compute.inference | ai.generate | 32 | 模型调用准入 |
| audio.input | audio.speech.input | 1 | 模拟驾驶位语义会话 |
| audio.output | audio.speech.output | 1 | 模拟语音输出请求 |
| camera.semantic | camera.semantic.read | 2 | 模拟舱内语义结果 |

AI Runtime 自动申请内部计算租约，应用通常不应先自行占用 compute.inference。
租约容量与实际模型 worker 容量共同约束准入。忙时直接返回 RESOURCE_BUSY，不建立无界队列。
应用 max_concurrent_tasks 默认 32，上限 64。
超过应用自身的推理并发时返回 RESOURCE_BUSY 而非 QUOTA_EXCEEDED：并发被占满是「等一会儿」，不是「这个请求不合法」，run 层会重试而不是把 run 判死。

## 服务等级

profile 支持 interactive、foreground、background、idle，表达请求类别。
本实现采用先到先得和显式拒绝，**不提供抢占、优先级重排、GPU 隔离或硬实时保证**。
`granted_service_level` 一律为 best_effort。后台应用仅能申请 background/idle 媒体租约。
当前内部 AI 租约使用 foreground 类别，后台 AI 的准入/撤销由应用生命周期和车辆策略额外实施。

## 状态和撤销

- 点火关闭：禁止新租约，挂起应用、取消任务、撤销全部租约。
- 行驶中：参考策略禁止 camera.semantic，已有租约撤销。
- 电量 <20%：禁止 background/idle，并挂起后台应用。
- 用户切换、生命周期变更、权限变更、凭证轮换、卸载：对应租约撤销。
- 100 ms 周期扫描过期；每次请求也同步扫描，因此授权检查不依赖后台定时器。
- 任务取消只取消逻辑结果，后端实际退出前仍计入 worker 并发预算。

## 存储

应用 JSON 对象及派生对象共用 storage_quota_bytes，默认 1 MiB，最大 64 MiB。
计量包括 key/value/source_key 的 UTF-8 大小，不包括 SQLite 页和 WAL 开销；单对象上限 1 MiB。
任务结果独立按最多 1000 条记录限制，不计入对象配额；生产部署需另设字节预算与保留策略。
SQLite WAL + synchronous=FULL 支持一致性恢复；物理介质的断电保证依赖文件系统和硬件。
DELETE 实施逻辑不可检索，不保证闪存、备份和 WAL 的取证级擦除。

## 未来数据面

原始 PCM、视频帧、张量不通过本 JSON RPC 发送。未来 HAL 数据面须提供受限句柄/FD、
buffer layout、clock domain、fence、租约 generation，并在撤销时停止输出和回收映射。
当前没有声称实现共享内存、DMA-BUF、网络预算代理、音区焦点、NPU 配额或网络隔离。
