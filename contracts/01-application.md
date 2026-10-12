# 应用契约 v1（参考实现 0.1）

> 本文保留 0.1 基线语义。0.2 已增加签名部署、受管进程、APK 宿主与版本回退；最新规范见 [0.2 运行时与部署契约](05-runtime-and-deployment.md)。

机器可读清单见 `app-manifest.schema.json`，运行时校验位于 `aios/manifest.py`。

## 身份、权限和数据域

- 应用 ID 使用反向域名；API 版本必须为字符串 `"1"`。
- 管理员安装时指定用户，服务端生成 256 位随机凭证，仅返回一次，数据库存储 SHA-256 摘要。
- 一个 app ID 当前只支持一个安装用户；多用户安装实例需要未来扩展 installation ID。
- 请求身份来自 Bearer 凭证。`app_id`、用户、权限等请求参数不能改变调用主体。
- 清单权限是申请项。初始有效权限是管理员 `grants` 与清单的子集；未授予即拒绝。
- 数据和事件按 `(app_id, user_id)` 隔离；活动用户切换立即使原用户凭证不可使用。
- 凭证轮换使旧凭证失效，撤销租约和任务。设备部署须由受信安装器把凭证交给应用实例。

## 生命周期

| 当前状态 | 可转移状态 |
|---|---|
| installed | foreground、stopped |
| stopped | foreground |
| foreground | background、suspended、stopped |
| background | foreground、suspended、stopped |
| suspended | foreground、stopped |

后台运行要求 `background_allowed=true`。进入运行态要求点火状态允许；低电量禁止后台运行。
每次转移都撤销原租约、取消活动 AI 任务，应用重新申请资源。
熄火、用户切换使运行应用挂起。重启后已注册应用为 stopped，未启动过的 installed 保留。

**这些状态是服务访问生命周期，不代表本实现已经启动、冻结或杀死 OS 进程。**
开发模式由开发者启动进程；Linux 的进程隔离模板见 `deploy/systemd/aios-app@.service`。
`runtime.type` 和 `entrypoint` 是部署元数据。WebView、Android Activity、原生程序由各自宿主运行。

## 开发包

`.aiosapp` 是 ZIP，含 `manifest.json`、应用文件、`integrity.json`（文件 SHA-256 清单）。
限制 256 个应用文件，展开内容不超过 16 MiB；拒绝重复条目、路径穿越和源目录符号链接。
`pack` 不覆盖已有文件；`inspect` 校验内容；`install` 校验包后注册身份和清单。
当前不会解压/执行包，不加载其 Python 模块。散列证明内容一致性，**不是发布者签名**。

量产签名、信任根、签名撤销、制品仓库、独立升级、数据迁移与回滚属于后续发布服务工作。
当前重复安装返回 CONFLICT，不把覆盖安装伪装成原子升级。

## 兼容性规则

API v1 已有字段与错误码维持含义；新增可选字段应由客户端忽略。未知方法返回 METHOD_NOT_FOUND。
不支持的 API 版本直接拒绝。清单扩展字段可以保留，但只有文档列出的配额/权限被实施；
例如自行添加 `memory_limit_mb` 不会自动设置 cgroup。
