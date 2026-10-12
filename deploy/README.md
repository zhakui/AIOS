# Linux 部署

> Linux/systemd 部署用于 Linux 宿主。已确认的 SA8255 / QNX + Android 14 目标应阅读 [专用集成说明](sa8255-android14.md)，不能直接套用 Linux unit。
> 0.2 的受管进程由 `serve --process-mode systemd` 创建 transient unit；需要服务管理授权。原 `aios-app@` 文件仍是手工托管参考。

目标为提供 Python 3.11+、systemd 的 Linux 应用域。仓库交付用户态参考平台，不包含 SoC BSP、内核镜像或 Android 系统镜像。

## 开发板部署

将仓库放入 `/opt/aios`。以下命令由设备管理员执行：

```sh
sudo useradd --system --home /var/lib/aios --shell /usr/sbin/nologin aios
sudo install -d -o aios -g aios -m 0700 /var/lib/aios
sudo python3 -m venv /opt/aios/.venv
sudo /opt/aios/.venv/bin/pip install "/opt/aios[release]"
sudo -u aios /opt/aios/.venv/bin/aios --home /var/lib/aios init
sudo install -m 0644 /opt/aios/deploy/systemd/aios-core.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now aios-core
curl http://127.0.0.1:8765/healthz
```

服务独占一个数据目录；不要运行多个 Core 进程共享同一个 SQLite 文件。
安装步骤会新建管理员凭证；不要对已初始化目录重复执行 init。
系统服务仅有本机网络访问，设备访问默认隔离。真实 HAL 宜独立受信进程部署。
真实模型可通过 systemd drop-in 覆盖 ExecStart：

```ini
[Service]
ExecStart=
ExecStart=/opt/aios/.venv/bin/python -m aios --home /var/lib/aios serve --backend openai --model-url http://127.0.0.1:8080/v1 --model local-model
```

模型服务自行管理模型权重和加速器。当前默认 fixture 只用于集成测试。

## 模型配置（唯一格式：按分类）

模板：[models.example.json](models.example.json)。复制到 `.aios/models.json`（不入库），
API key 单独写入 `api_key_file` 指向的文件（默认 `.aios/cloud.key`，仅一行 key）：

```sh
cp deploy/models.example.json .aios/models.json
echo "sk-..." > .aios/cloud.key            # 或改 api_key_file 指向已有 key 文件
python tools/verify_cloud_model.py         # 连通性验证（generate/stream/embed）
python -m aios serve --models-config .aios/models.json
# 也可用环境变量：AIOS_MODELS_CONFIG=/path/models.json
```

只有这一种格式：顶层必须声明 categories，每个分类含 profiles 与可选 default。
同一分类可同时放云端与端侧模型；generation 通用对话、embedding 向量、
erank 等。

profile 可用键：kind/provider（预设 openai/deepseek/dashscope/moonshot/zhipu，或 cloud/openai 自定义）、
ase_url+model、pi_key_file（相对配置文件目录）、credential_env、
evision、	imeout_ms、
enabled（false 禁用）、capabilities（如 ["embedding"]）。_comment 仅作说明，加载时忽略。

`json
{"categories": {
  "generation": {"default": "glm-5.3", "profiles": {
    "glm-5.3":    {"kind": "cloud", "base_url": "...", "model": "glm-5.3", "credential_env": "AIOS_MODEL_API_KEY"},
    "edge-local": {"kind": "openai", "base_url": "http://127.0.0.1:8000/v1", "model": "qwen2.5-7b-instruct"}}},
  "embedding":  {"default": "bge-m3", "profiles": {
    "bge-m3": {"kind": "openai", "base_url": "http://127.0.0.1:8001/v1", "model": "bge-m3", "capabilities": ["embedding"]}}}}}
`

- capabilities 必须显式声明非对话能力：openai 兼容端点默认只算 generation，
  因此未声明 embedding 的端点不会去调 /embeddings（报 NOT_SUPPORTED: no model profile configured for category 'embedding'）
- 裸单模型文档（无 categories）不再接受，加载时报错并提示迁移方式
- 也可不用配置文件：serve --backend openai --model gpt-4o-mini（key 从 OPENAI_API_KEY 读取）
- 单测 	ests.test_models 含真端点 live 用例，未配置/未填 key 时自动 skip

真端点验证分三层（按需执行）：

`sh
# 1) 后端级：直接调端点 API（generate/stream/embed）
python tools/verify_cloud_model.py --stream --embed

# 2) 单测级：含真端点 live 用例（未配置自动 skip）
python -m unittest tests.test_models -v

# 3) 平台级端到端：起真实 Core → 装应用 → foreground → ai.generate → 断言非模拟输出
python tools/verify_cloud_e2e.py                 # 默认 .aios/models.json，端口 8871
python tools/verify_cloud_e2e.py --json          # 机器可读报告
```

注意：推理型模型（如 GLM thinking）reasoning 先消耗 token 预算，`--max-tokens` 需要 256+，否则 content 可能为空。
端点是否支持 tool calling 用 `python tools/verify_model_tools.py` 判定（支持 / 忽略 / 拒绝 三种结论）。

运行时管理（管理员，无需重启）：

```sh
python -m aios --home .aios call admin.model.list
python -m aios --home .aios call admin.model.configure '{"profile":"bge-m3","category":"embedding","default":true,"kind":"openai","base_url":"http://127.0.0.1:8001/v1","model":"bge-m3","capabilities":["embedding"]}'
python -m aios --home .aios call admin.model.remove '{"profile":"edge-local"}'
```

分类解析规则：显式 `model_profile` 必须已配置且属于该分类 → 否则取该分类 `default` → 再按配置顺序回退；
`default`/`generation`/`embedding` 仍作为分类别名兼容旧资产。应用可在清单 `resources.ai.model_profiles`
声明允许的 profile（未声明则用分类默认）；运行中切换模型会因身份固定失败（`VERSION_CONFLICT`）。

## 应用进程托管模板

`aios-app@.service` 示例提供独立动态 UID、设备隔离、内存/CPU 限制和受控凭证注入。
先以管理员 CLI 注册应用，把应用文件手工部署到 `/opt/aios/apps/<instance>/`，
把其 app token 放到 `/etc/aios/apps/<instance>.token`（root:root、0600），再启动对应实例。
这些文件不要给应用进程写权限。模板启动 Python 示例；原生程序需用 drop-in 修改 ExecStart。

限制值目前是模板常量，没有清单 -> cgroup 自动同步。IP 地址规则依赖 systemd/cgroup-BPF 支持；
只允许 loopback 仍能访问其他本机端口，不能替代逐应用服务代理/防火墙策略。
应用退出不会自动改变控制面状态，应由宿主调用生命周期 API；现阶段尚无监督器把二者原子关联。

## Android

Android APP 在其 Android 宿主里运行，通过 SDK 调用 AIOS。模拟器默认使用 `10.0.2.2:8765` 访问宿主 loopback；
设备可用 `adb reverse tcp:8765 tcp:8765`，SDK endpoint 使用 `http://127.0.0.1:8765`。
仅 debug 示例允许明文 HTTP。量产桥需把 Binder 调用 UID/包签名映射到 AIOS 身份，凭证由系统桥持有。
当前提供的是应用内凭证 SDK，没有实现 Binder 特权代理和 APK 兼容容器。

## OTA 和恢复

当前持久化为 SQLite WAL；单次生成任务重启标记 interrupted，0.2 工作流可从持久化步骤检查点恢复。
0.2 已实现应用发布版本与私有 JSON 对象快照回退，详见运行时与部署契约；这不是系统镜像回退。
系统镜像 A/B、模型和应用签名升级、数据库迁移/回滚、车队发布不在本版实现范围内。
真实升级前需要单独设计数据兼容窗口；不能假设镜像回滚会自动回滚应用数据。
