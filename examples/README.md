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
| `chat_demo` | 交互式对话；`--agent` 模式挂载内建网络工具 | 网络服务见下 |
| `trip_demo` | IP 定位 → 天气 → 周边旅游计划（单个 DAG） | `ipgeo`、`weather` 两个网络服务 |
| `skills_demo` | 注册并执行 workflow 型 Skill | 无 |
| `extensions_demo` | 加载外部 SDK 模块（`AIOS_SKILLS` / `AIOS_TOOLS`） | 把 `examples/extensions/acme_sdk.py` 放进 `<home>/extensions/` |
| `orchestration_demo` | Team / Workflow（DAG、条件、补偿、旧式 steps、角色消息） | 无 |
| `android-demo` | Android Guest APK（`build/android-demo/package/demo.apk`） | `adb` + 设备 |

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
