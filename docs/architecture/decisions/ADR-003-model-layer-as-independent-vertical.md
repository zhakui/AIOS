# ADR-003 模型层作为独立纵向：V2 经 RPC 调用 V1

- **状态**：草案，待审（契约部分见 `contracts/05-runtime-and-deployment.md`「模型层作为独立纵向」）
- **日期**：2026-10-10
- **影响元素**：ARC-108 / ARC-109（Phase 8）
- **前置**：Phase 7 的 `aios/models/gateway.py`——所有模型调用已经过一个可替换接缝

## 背景

Phase 6/7 之后，`runtime`（V1 模型层）与 `runs`/`services`（V2 run 层）在代码上已互不依赖，
唯一连接是 `ModelGateway` 这一个接口，且 `services/` 下不允许再出现对 `core.runtime` 的调用
（由 `tests/test_layering.py::test_services_does_not_name_the_model_layer` 守护）。

但 `InProcessModelGateway` 仍是同进程直调。要让 V2 能跑在独立进程，需要把它换成 RPC 实现。
这带来三个语义问题，本 ADR 记录取舍。

## 三个问题与决定

### 1. 幂等键跨进程失义

**问题**：V2 的模型调用幂等键是 `f"{run_id}:{label}:{generation}"`，`run_id` 是 V2 的概念。
跨进程后 V1 收到这个键仍然能存（它只是个字符串），但 V1 无法区分"上游重试同一个 run"
和"另一个上游撞了同一个键"。更要紧的是：**V2 重试时若重新提交，V1 靠这个键返回原任务、
不重复扣模型侧配额**——这个机制必须保住。

**决定**：给 `ai.generate` / `ai.embed` 增加可选请求字段 `upstream_run_id`，V1 用
`f"{upstream_run_id}:{label}:{generation}"` 构造自己的 `request_key`。上游键不进入 V1 存储。

**备选**：
- 让 V2 传自己的 run_id 但改名 `request_key` 直接透传——更少的字段，但把 V2 的命名泄漏给
  契约层，且无法表达"这是上游身份而非幂等键本身"。否决。

### 2. 身份与权限传递

**问题**：同进程时 `permit(app, "ai.generate")` 用的是 V2 已鉴权的 `app` 字典。跨进程后
V1 必须独立鉴权，因为它面对的是一个 HTTP 请求。

**决定**：**同库分进程**。V2 作为代理，用**调用方的凭据**向 V1 发请求；V1 用自己的
`_authenticate` 独立鉴权，与它直接面对应用时完全同路。两侧共享 `apps` 表（同一 `store`），
因此授权、撤销、token 轮换的语义不变。

**备选**：
- **服务间凭据**（V2 持有一张 V1 信任的凭证，调用时附上"代表谁"）：可行但引入第二种身份
  来源，直接冲撞「身份只来自凭据」这条硬不变式，且撤销授权会多一条传播链路。**本阶段否决**，
  留待跨库部署时连同调用链审计一并设计。
- **V1 信任上游、跳过鉴权**：绝对不行。这让任何一个能连上 V1 端口的进程都能花模型配额。

**代价**：V1 与 V2 必须共享数据库。这限制了部署拓扑（不能一个在车端、一个在云端），
是本 ADR 明确的已知边界。

### 3. 准入与预算的归属

**问题**：今天 V2 的 `_admit("compute.inference")` 与 V1 的 `broker.acquire` 是两道。
跨进程后若只保留一道，语义会变。

**决定**：**两道都保留**。V2 的 `_admit` 是对自己 run 的前置策略检查（例如后台应用不得使用
前台档位），V1 的准入与租约是执行侧的资源边界。二者都基于调用方凭据独立判断，不互相委托。

**备选**：只留 V1 一道。更简洁，但 V2 会在已经付出一个 run step 之后才被告知策略不允许，
且 `contracts/03-resource.md` 中"后台应用须显式声明 profile"的检查时机会变。否决。

## 新增对外字段

见 `contracts/05-runtime-and-deployment.md`：

- `upstream_run_id`（请求，可选，1..128）
- `profile` / `model_identity`（任务描述符，只读）—— 后者同时消除一次额外往返：
  V2 用它做 run 内模型身份钉扎，不必再单独查询。

## 实施范围（Phase 8）

1. `contracts/05` 增加上述字段（本文档同步）。
2. `AIRuntime.submit` 接受 `upstream_run_id` 并据此构造 `request_key`；
   `_view` 增补 `profile` / `model_identity`（自 `task_context` 读取）。
3. `aios/models/gateway.py` 新增 `RpcModelGateway`：经 `foundation/transport.py` POST `/v1/rpc`。
4. `Core` 装配支持 `model_gateway=RpcModelGateway(...)`；默认仍为 InProcess。
5. 测试：同库两 Core、两端口，`agent.run` 端到端；幂等（重试不新增 task 行、不重复计费）；
   权限（无 `ai.generate` 时 V1 拒绝且错误码回传）。

**明确不做**：跨库部署、服务间凭据、把 V1 的 `vehicle.*` / `resource.*` 也拆出去（那是 Phase 10）。

## 风险

| 风险 | 缓解 |
| --- | --- |
| 身份传递出错导致越权 | 用例：V2 不得用自身身份替调用方取结果；V1 必须因缺授权而拒绝 |
| 幂等失效导致重复计费 | 用例：同一 run 重试后 `tasks` 行数与 `model_calls` 不变 |
| 默认行为漂移 | 默认仍为 InProcess，全量 359 个测试作为回归基线 |

## 未决问题（需用户决策）

1. Phase 8 是否接受「同库分进程」这一部署边界？若必须跨库，需先做服务间凭据体系，
   工作量与风险都上一个量级。
2. `upstream_run_id` 的命名是否认可？备选：`caller_run_id`、`upstream_id`。
