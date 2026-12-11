"""Deployment manual content for the generated AIOS documentation site.

The text is authored in HTML because the site is static and dependency-free. Every
command, path and limitation below was checked against the CLI, service units and
deployment assets in this repository (AIOS 0.3.0).
"""

TITLE = "AIOS 部署详细说明书"

SECTIONS = [
    ("overview", "1. 部署形态与选择", """
<p>AIOS 是运行在车机应用域中的<strong>控制面 + AI 运行时</strong>，不是内核、BSP 或系统镜像。
它把应用身份、模型调用、记忆/知识、工具、Agent、工作流、车辆与传感器访问收敛到一条受控 RPC
（<code>/v1/rpc</code>），应用、Agent、Workflow 和四个语言的 SDK 都通过同一条路径访问。</p>

<table>
<thead><tr><th>形态</th><th>适合场景</th><th>Core 运行位置</th><th>状态</th></tr></thead>
<tbody>
<tr><td>A. 开发机回路</td><td>应用联调、SDK 验收</td><td>开发机 <code>127.0.0.1:8765</code>，Android 通过 <code>adb reverse</code> 接入</td><td>已验证</td></tr>
<tr><td>B′. 车机 root 原生</td><td>车机自包含演示、无 OEM 权限</td><td>Android Guest 的 <code>/data/local/aios</code>，root 启动 Python 运行时</td><td>SA8255 实机已验证，推荐用于非量产演示</td></tr>
<tr><td>C. 量产 OEM</td><td>量产车、系统集成</td><td>Linux Guest（systemd）常驻；Android 应用域通过系统桥访问</td><td>参考路径；系统桥/TLS/车辆网关仍需 OEM 集成</td></tr>
<tr><td>B. Termux 用户态</td><td>仅历史兼容</td><td>Android 上的 Termux</td><td>不推荐，量产不可用</td></tr>
</tbody>
</table>

<div class="callout warn">
<strong>重要边界：</strong>Core 只监听 <code>127.0.0.1</code>。跨 Guest、跨进程的 TLS / unix socket /
vsock 通道和 Android Binder 系统桥<strong>尚未在本仓库实现</strong>。量产部署不能把 loopback
端口直接暴露到不可信网络，必须由 OEM 提供受控传输和调用方身份映射。
</div>

<pre><code>开发机 A
应用 / SDK ── adb reverse ──► Android Guest (APK)
                                  │  HTTP Bearer
                                  ▼
                           开发机 AIOS Core

量产 C
Android Guest: 第三方 APK ── Binder ──► 系统桥 APK ── 受控通道 ──► Linux Guest AIOS Core
                                                                  ├─ 模型服务
                                                                  └─ VehicleAdapter ──► QNX 网关</code></pre>
"""),

    ("requirements", "2. 系统要求与运行边界", """
<h3>主机与运行时</h3>
<ul>
<li>Python <code>&gt;= 3.11</code>；使用 <code>python3.11</code> 或更高版本。</li>
<li>核心依赖：<code>jsonschema&gt;=4.18</code>、<code>pypdf&gt;=5</code>。签名发布额外安装
<code>cryptography&gt;=41</code>（<code>pip install ".[release]"</code>）。</li>
<li>Linux 生产宿主需要 systemd；Android 应用侧需要 Android 14 / API 34 / arm64-v8a（SA8255 实测目标）。</li>
<li>单实例独占一个数据目录（SQLite WAL）。<strong>不要让两个 Core 共用一个 home</strong>。</li>
</ul>

<h3>网络与资源</h3>
<table>
<thead><tr><th>项</th><th>默认/上限</th><th>说明</th></tr></thead>
<tbody>
<tr><td>监听地址</td><td><code>127.0.0.1:8765</code></td><td><code>serve --port</code> 可改端口，但绑定地址固定为 loopback。</td></tr>
<tr><td>RPC 请求体</td><td>1 B .. 1 MiB</td><td>必须是一个 <code>Content-Length</code> 的 JSON 对象；不接受 chunked 请求。</td></tr>
<tr><td>RPC 响应</td><td>≤ 4 MiB</td><td>SDK 会拒绝更大的响应。</td></tr>
<tr><td>并发 HTTP 槽</td><td>32</td><td>流式连接单独限 4 个；超过返回 <code>RESOURCE_BUSY</code>。</td></tr>
<tr><td>硬件流帧</td><td>≤ 8 MiB/帧</td><td>帧协议版本 1，magic <code>AIOS</code>，24 字节头。</td></tr>
<tr><td>SQLite</td><td>WAL 模式</td><td>备份/升级必须与运行中的 Core 协调，见第 13 节。</td></tr>
</tbody>
</table>

<h3>本仓库提供 / 不提供</h3>
<table>
<thead><tr><th>提供</th><th>不提供</th></tr></thead>
<tbody>
<tr><td>用户态 Core、AI 运行时、权限与资源代理、SDK、模拟器、systemd 模板、发布/回退、硬件 Provider 协议</td>
<td>SoC BSP、内核、Android 系统镜像、QNX 镜像、A/B 系统 OTA、厂商车辆 HAL、Android 系统桥、TLS 终止</td></tr>
</tbody>
</table>
"""),

    ("install", "3. 获取与安装", """
<h3>从源码安装（开发/验证）</h3>
<pre><code>cd /opt/aios
python3.11 -m venv .venv
. .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -e ".[release]"

python -m unittest discover -s tests
python -m tools.smoke</code></pre>
<p>全量测试约需 20 分钟（本机 800+ 个用例量级），其中真实模型用例在未配置端点时会自动跳过。
<code>tools.smoke</code> 是交付前的端到端最小闭环，输出 <code>AIOS end-to-end smoke passed</code> 才算通过。</p>

<h3>wheel 安装（车机/离线）</h3>
<pre><code># 在联网开发机构建
python -m build --wheel
# 将 wheel 和纯 Python 依赖 wheel 一并离线拷入车机
python3.11 -m pip install --no-index --find-links=/data/local/aios/wheels vehicle_aios-0.3.0-py3-none-any.whl</code></pre>
<div class="callout note">
<code>cryptography</code> 的 aarch64/Android 轮子可能不可用。车机 root 原生路径使用
NDK 交叉编译的 <code>_cffi_backend.so</code> 和纯 Python 的 cffi 包，见
<a href="deployment.html#vehicle-native">第 9 节</a> 与 <code>deploy/vehicle-native/README.md</code>。
</div>
"""),

    ("initialize", "4. 初始化与首次启动", """
<h3>创建状态目录与管理员凭据</h3>
<pre><code>python -m aios --home /var/lib/aios init</code></pre>
<ul>
<li><code>init</code> 创建 <code>&lt;home&gt;</code>（权限 0700）并写入 <code>admin.token</code>（0600）。
该文件是<strong>管理员 Bearer 凭据</strong>，不是应用凭据。</li>
<li>凭据使用 <code>O_EXCL</code> 写入：目标已存在时命令失败，不会覆盖旧 token。
<strong>不要对已初始化目录重复执行 init</strong>。</li>
<li>管理员 token 不入镜像、不入 APK、不进日志；应用凭据应由安装/部署流程单独签发。</li>
</ul>

<h3>启动 Core</h3>
<pre><code># 默认：fixture 模型，无车辆、无硬件（适合最小闭环）
python -m aios --home /var/lib/aios serve

# 开发：加入固定值模拟车辆和全部硬件模拟器
python -m aios --home /var/lib/aios serve --simulate-vehicle --simulate-hardware

# 接入真实模型配置
python -m aios --home /var/lib/aios serve --models-config /var/lib/aios/models.json

# 健康检查
curl http://127.0.0.1:8765/healthz
# {"status":"ok","api_version":"1"}</code></pre>

<p>启动日志会明确写出实际后端、模型分类和车辆模式。若日志显示 <code>backend=fixture</code>，
说明当前不是真实模型；这不是生产配置。</p>

<h3>home 目录</h3>
<pre><code>&lt;home&gt;/
├── admin.token          # 0600，管理员凭据
├── core.db              # SQLite WAL 主状态
├── apps/                # 托管应用根目录（启用 process-mode 时）
├── extensions/          # 外部 SDK 扩展模块
├── models.json          # 可选：模型分类配置
└── cloud.key            # 可选：模型端点密钥（0600，不入库）</code></pre>
"""),

    ("models", "5. 模型配置", """
<p>模型只有一种配置格式：顶层 <code>categories</code>，每个分类包含 <code>profiles</code>
和可选 <code>default</code>。同一分类可同时配置云端和端侧模型，按 default 与声明顺序回退。</p>

<pre><code>{
  "categories": {
    "generation": {
      "default": "edge-local",
      "profiles": {
        "edge-local": {
          "kind": "openai",
          "base_url": "http://127.0.0.1:8000/v1",
          "model": "qwen2.5-7b-instruct",
          "capabilities": ["generation"]
        },
        "cloud": {
          "kind": "cloud",
          "base_url": "https://api.example.com/v1",
          "model": "example-chat",
          "credential_env": "AIOS_MODEL_API_KEY"
        }
      }
    },
    "embedding": {
      "default": "bge-m3",
      "profiles": {
        "bge-m3": {
          "kind": "openai",
          "base_url": "http://127.0.0.1:8001/v1",
          "model": "bge-m3",
          "capabilities": ["embedding"]
        }
      }
    }
  }
}</code></pre>

<ul>
<li>密钥不内联：使用 <code>credential_env</code>（环境变量）或 <code>api_key_file</code>
（相对配置文件目录的 0600 文件）。</li>
<li><code>capabilities</code> 必须显式声明非对话能力。OpenAI 兼容端点默认只视为
<code>generation</code>；未声明 <code>embedding</code> 的端点不会被调用 <code>/embeddings</code>。</li>
<li>解析顺序：显式 <code>model_profile</code> → 分类 <code>default</code> → 配置顺序回退。</li>
<li>运行中切换模型会因运行身份固定而失败（<code>VERSION_CONFLICT</code>），这是可复现性要求，不是缺陷。</li>
<li>推理型模型会先消耗 reasoning token；若 <code>content</code> 为空会报
<code>MODEL_NO_CONTENT</code>，应提高 <code>max_tokens</code>（常见需要 256 以上）。</li>
</ul>

<p>配置优先级：<code>--models-config</code> → <code>AIOS_MODELS_CONFIG</code> →
<code>&lt;home&gt;/models.json</code>。运行时无需重启即可管理 profile：</p>
<pre><code>python -m aios --home /var/lib/aios call admin.model.list
python -m aios --home /var/lib/aios call admin.model.configure \
  '{"profile":"bge-m3","category":"embedding","default":true,"kind":"openai",
    "base_url":"http://127.0.0.1:8001/v1","model":"bge-m3",
    "capabilities":["embedding"]}'
python -m aios --home /var/lib/aios call admin.model.remove '{"profile":"edge-local"}'</code></pre>

<p>真端点验证工具：<code>python tools/verify_cloud_model.py --stream --embed</code>、
<code>python tools/verify_cloud_e2e.py</code>、<code>python tools/verify_model_tools.py</code>。
未配置端点时它们会跳过而不是伪装通过。</p>

<h3>OpenAI 兼容入口</h3>
<p>应用可以不改用 AIOS RPC，直接用任意 OpenAI SDK 访问
<code>POST /v1/chat/completions</code>。base_url 是 <code>http://127.0.0.1:8765/v1</code>，
api_key 是安装时签发的<strong>应用凭据</strong>；管理员凭据会被 403 拒绝。</p>
<pre><code>from openai import OpenAI
client = OpenAI(base_url="http://127.0.0.1:8765/v1", api_key=app_token)
completion = client.chat.completions.create(
    model="default",
    messages=[{"role": "user", "content": "总结当前车辆状态"}])
for chunk in client.chat.completions.create(model="default", stream=True,
        messages=[{"role": "user", "content": "你好"}]):
    pass</code></pre>
<ul>
<li>支持文本、采样参数、<code>response_format</code>、<code>tools</code>/<code>tool_choice</code>
和 <code>image_url</code> data URL；不支持远程图片 URL、<code>n&gt;1</code>、logprobs 等字段，
未知字段返回 400 <code>unsupported_parameter</code>。</li>
<li>请求体上限 10 MiB；图片单张 data URL ≤4 MiB、合计 ≤8 MiB。</li>
<li><code>tools</code> 只是给模型的提示，平台<strong>不执行</strong>；返回的
<code>tool_calls</code> 由客户端处理。AIOS 应用执行工具必须回到 <code>tool.invoke</code>，
逐次重新校验权限并留审计。</li>
<li>并发上限：同步等待 16、SSE 流 8；超限返回 429。客户端断开时 best-effort 取消任务。</li>
<li>RPC <code>ai.generate</code> 同步返回同一 <code>chat.completion</code> 形状；
RPC 传 <code>stream=true</code> 会被拒绝并提示改用 HTTP 端点。
<code>aios_task_id</code> 保留审计能力，<code>aios_simulated</code> 标识 fixture 输出。</li>
</ul>
"""),

    ("hardware", "6. 车辆与硬件 Provider", """
<p>硬件访问有两条边界：应用只能调用 <code>camera.*</code>、<code>audio.*</code>、<code>gnss.*</code>、
<code>map.*</code>、<code>motion.*</code>、<code>network.link*</code> 和 <code>vehicle.*</code>
等 RPC；Provider 在进程内实现同一组操作。应用永远不能直接打开设备节点、驱动或厂商端点。</p>

<h3>Provider 选择配置</h3>
<pre><code>{
  "protocol": 1,
  "profile": "sa8255-production",
  "os": "linux",
  "arch": "aarch64",
  "components": {
    "camera": {"provider": "vendor-camera", "timeout_ms": 5000},
    "vehicle": {"provider": "qnx-gateway", "timeout_ms": 5000}
  },
  "fallback": {"allow_simulator": false}
}</code></pre>

<ul>
<li><code>--hardware-config &lt;file&gt;</code> 或环境变量 <code>AIOS_HARDWARE_CONFIG</code> 读取该文件。</li>
<li>配置只做<strong>选择</strong>与超时声明：Provider 必须已经在进程内注册。选择顺序为
真实优先、OS/arch 精确匹配优先、再按优先级和名称。</li>
<li>模拟是双重显式：组件要声明 <code>simulated</code>（或 Provider 名为
<code>simulator</code>），且 <code>fallback.allow_simulator=true</code>。生产配置漏掉后者会拒绝启动
假设备，而不是静默使用。</li>
<li><code>--simulate-hardware</code> 会注册全部模拟 Provider；<code>--simulate-vehicle</code>
只注册模拟车辆。两者仅限开发/演示。</li>
</ul>

<div class="callout warn">
<strong>当前装配边界：</strong><code>aios/hal/protocol.py</code> 提供外部 Provider 的 stdio 客户端
（长度前缀 JSON、协议版本、deadline、进程崩溃检测、退避重启、环境变量清洗），但本版本
<strong>没有从硬件配置文件自动启动外部 Provider 的加载器</strong>。厂商适配器需要由宿主程序实例化
<code>ExternalProviderClient</code> 并注册到 <code>HardwareManager</code>，或通过自定义启动入口完成。
只写 <code>--hardware-config</code> 不会拉起厂商进程。
</div>

<p>外部 Provider 进程不会继承 <code>AIOS_*</code>、<code>OPENAI_*</code>、凭据目录、SSH/GPG 代理或
代理变量；它只拿到启动所需的 PATH、locale、临时目录和 home。Provider 是设备适配器，不是第二个
外部服务调用者。</p>
"""),

    ("linux", "7. Linux Guest / systemd 生产部署", """
<p>生产参考形态：Linux Guest 上的独立系统用户运行 Core，Android Guest 通过 OEM 提供的受控通道访问。
以下命令由设备管理员执行。</p>

<pre><code>sudo useradd --system --home /var/lib/aios --shell /usr/sbin/nologin aios
sudo install -d -o aios -g aios -m 0700 /var/lib/aios
sudo python3 -m venv /opt/aios/.venv
sudo /opt/aios/.venv/bin/pip install "/opt/aios[release]"
sudo -u aios /opt/aios/.venv/bin/aios --home /var/lib/aios init
sudo install -m 0644 /opt/aios/deploy/systemd/aios-core.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now aios-core
curl http://127.0.0.1:8765/healthz</code></pre>

<p>随仓库提供的 unit 已启用 <code>NoNewPrivileges</code>、<code>PrivateTmp</code>、
<code>PrivateDevices</code>、<code>ProtectSystem=strict</code>、空 capability 集、
<code>IPAddressDeny=any</code> + <code>IPAddressAllow=localhost</code>、内存与任务数上限。
这些限制是起点，不是量产安全认证。</p>

<h3>覆盖模型与启动参数</h3>
<pre><code>sudo systemctl edit aios-core
# [Service]
# ExecStart=
# ExecStart=/opt/aios/.venv/bin/python -m aios --home /var/lib/aios serve \
#   --backend openai --model-url http://127.0.0.1:8080/v1 --model local-model</code></pre>
<p>模型服务自行管理权重、加速器和显存；Core 只配置 OpenAI 兼容端点。不要把模型权重放进数据目录。</p>

<h3>应用进程托管</h3>
<p><code>deploy/systemd/aios-app@.service</code> 是手工托管模板：独立动态 UID、设备隔离、
内存/CPU 上限、受控凭据注入。它<strong>不会</strong>随清单安装自动同步 cgroup 限制；应用文件、
token 文件和 unit 需要管理员分别部署。<code>serve --process-mode systemd</code> 则会让 Core 创建
transient unit，需要服务管理授权；两者不要混用同一实例。</p>

<div class="callout note">
unit 中的 <code>IPAddressAllow=localhost</code> 只限制 IP 地址，不能替代逐应用的服务代理或防火墙：
应用仍可访问本机其他端口。需要强隔离时使用独立的 Linux 用户/命名空间或容器，并在系统桥做逐应用路由。
</div>
"""),

    ("android", "8. Android 应用接入", """
<h3>SDK 位置</h3>
<table>
<thead><tr><th>语言</th><th>路径</th><th>入口</th><th>返回</th></tr></thead>
<tbody>
<tr><td>Python</td><td><code>aios/sdk</code></td><td><code>Client.from_env()</code>, <code>client.call()</code></td><td><code>result</code>（出错抛 <code>AiosError</code>）</td></tr>
<tr><td>Java / Kotlin</td><td><code>sdk/android/library</code></td><td><code>new AiosClient(baseUrl, token)</code>, <code>client.call()</code></td><td>完整 JSON envelope（含 <code>result</code> 或 <code>error</code>）</td></tr>
<tr><td>Rust</td><td><code>sdk/rust</code>（crate <code>aios-sdk</code>）</td><td><code>aios_sdk::Client::new()</code>, <code>client.call()</code></td><td><code>serde_json::Value</code> 的 <code>result</code></td></tr>
<tr><td>C ABI</td><td><code>sdk/c</code></td><td><code>aios_client_new()</code>, <code>aios_rpc()</code></td><td>JSON 字符串，需 <code>aios_string_free</code></td></tr>
</tbody>
</table>

<h3>开发回路</h3>
<pre><code># 设备已连接，开发机启动 Core
python -m aios --home .aios/android-demo serve --android-serial &lt;serial&gt; --port 9876

# 端口反向映射到 Android Guest
adb -s &lt;serial&gt; reverse tcp:9876 tcp:9876

# Android 应用 endpoint 使用 http://127.0.0.1:9876
# 安装并启动应用
python -m aios --home .aios/android-demo --endpoint http://127.0.0.1:9876 \
  start io.aios.demo</code></pre>

<h3>应用侧最小步骤</h3>
<ol>
<li>应用启动时从受保护存储读取安装 token；<strong>不要把 token 写进 APK、日志或请求参数</strong>。</li>
<li>创建客户端：<code>new AiosClient("http://127.0.0.1:8765", token)</code>；模拟器访问宿主
loopback 可使用 <code>10.0.2.2:8765</code>，实机调试使用 <code>adb reverse</code>。</li>
<li>调用 <code>app.self</code> 确认安装身份，再调用 <code>app.transition</code> 进入 foreground。</li>
<li>涉及摄像头/麦克风/播放时，先 <code>resource.acquire</code> 获取租约，再调用对应方法或打开流。</li>
<li>所有调用放在工作线程；Java SDK 的读超时为 10 秒，异步操作返回 Run/Task 描述符后轮询。</li>
</ol>

<pre><code>AiosClient client = new AiosClient("http://127.0.0.1:8765", token);
client.transition("foreground");
String envelope = client.call("vehicle.read",
    "{\"signal\":\"vehicle.energy.battery_percent\"}");
// envelope 是完整 JSON；解析 result 或 error</code></pre>

<div class="callout warn">
<strong>量产缺口：</strong>当前 Android 路径是“应用内持有凭据”。量产需要 platform 签名的系统桥 APK，
把 Binder 调用方 UID / 包签名映射为 AIOS installation，并由系统桥持有 token。该桥、
明文 HTTP 的替代方案（TLS/unix socket）和 APK 兼容容器<strong>不在本仓库</strong>。
debug 示例允许明文 HTTP，量产不得沿用。
</div>
"""),

    ("vehicle-native", "9. 车机 root 原生部署（SA8255 已验证）", """
<p>该路径在 Android 14 Guest 上以 root 原生运行 Python 与 Core，不安装 Termux APK。仅把离线
Termux 预编译库作为 aarch64 Python 运行时的打包来源。完整脚本、阶段目录和校验见
<code>deploy/vehicle-native/README.md</code>。</p>

<h3>前置条件</h3>
<ul>
<li><code>adb root</code> 可用；目标设备无外网，全部制品由开发机离线推送。</li>
<li>宿主阶段目录包含：重定位后的 Python rootfs、纯 Python wheels、NDK 交叉编译的
<code>_cffi_backend.so</code> + cffi 源码、已签名 demo <code>.aiosapp</code> 与发布者公钥。</li>
<li>首次安装需写 <code>/data/local/aios</code>；SELinux permissive 更省事，但不是安全建议。</li>
</ul>

<h3>一键安装（开发机）</h3>
<pre><code>powershell -ExecutionPolicy Bypass -File deploy/vehicle-native/Install-VehicleNative.ps1 `
  -Serial &lt;serial&gt;
# -SkipRuntime  复用已装运行时
# -SkipDemo     只启动/验证 Core</code></pre>

<p>脚本执行的设备端步骤：推送脚本 → 解压 rootfs 到 <code>/data/local/aios/usr</code> →
写 <code>env.sh</code> → 离线安装 wheels 与 <code>vehicle-aios</code> → 安装
<code>_cffi_backend.so</code> → 安装设备 adb 垫片 → <code>aios init</code> → 启动 Core
（<code>--android-serial ... --adb ...</code>）→ 验证 <code>system.support</code> →
可选签名部署 demo APK 并写 <code>connection.json</code>。</p>

<h3>验证产物</h3>
<table>
<thead><tr><th>路径</th><th>含义</th></tr></thead>
<tbody>
<tr><td><code>/data/local/aios/home/device-native-verification.json</code></td><td>demo 端到端结果</td></tr>
<tr><td><code>/data/local/aios/home/admin.token</code></td><td>管理员凭据（0600）</td></tr>
<tr><td><code>/data/local/aios/home/demo.token</code></td><td>部署签发的应用凭据</td></tr>
<tr><td><code>/data/local/aios/core.log</code></td><td>Core stdout/stderr</td></tr>
<tr><td><code>/data/local/aios/core.pid</code></td><td>Core PID</td></tr>
</tbody>
</table>
<p>期望：<code>success=true</code>、<code>android_sdk=34</code>、<code>task.state=succeeded</code>，
且 <code>system.support</code> 报告 <code>package_signing=Ed25519</code>、
<code>android_apk_host=existing-guest-adb</code>。</p>

<div class="callout warn">
当前 Core 以 nohup 启动，<strong>不是开机自持久化</strong>。需要 <code>adb remount</code> 后写
<code>/system/etc/init/aios.rc</code>；在真实车辆上重启前必须得到操作者确认。root 部署也不等于
量产安全模型：它绕过了 Android 应用沙箱和系统桥，只适合受控车辆/演示。
</div>
"""),

    ("qnx", "10. 量产形态：QNX Hypervisor + Linux Guest + Android Guest", """
<pre><code>QNX Hypervisor（OEM 管理）
├─ Linux Guest（Yocto/AGL 或厂商 BSP）          ← AIOS Core 常驻域
│  ├─ aios-core.service（systemd）
│  ├─ 模型服务（llama.cpp / vLLM / QNN-HTP）
│  └─ VehicleAdapter → QNX 车辆网关
└─ Android 14 Guest                            ← 应用域
   ├─ AIOS 系统桥 APK（platform 签名 privapp）
   └─ 第三方应用（通过桥访问 AIOS）</code></pre>

<p>Linux Guest 上的 Core 安装步骤与第 7 节相同。以下工作必须由 OEM 提供，仓库内只有接口与参考：</p>
<ul>
<li>Guest 间受控通道：虚拟以太网、vsock 或 unix socket + <code>SO_PEERCRED</code>；
将 API 端点从 loopback 改为受控通道，并在其上做 TLS 或调用方身份校验。</li>
<li>Android 系统桥：把 Binder 调用方 UID / 包签名映射为 AIOS installation，替代应用内 token 文件。</li>
<li>VehicleAdapter：对接 QNX 车辆网关或 Android Vehicle HAL，完成信号映射、命令确认与故障语义。</li>
<li>系统镜像签名、A/B OTA、回滚与车辆生命周期联动。</li>
</ul>

<p class="muted">参考 profile：<code>deploy/profiles/sa8255-qnx-android14.json</code>。它声明硬件来源和
设备所有权，不替代 OEM 的 BSP/镜像与签名流程。</p>
"""),

    ("apps", "11. 应用清单、打包、签名与部署", """
<h3>最小清单</h3>
<pre><code>{
  "app": {"id": "com.example.assistant", "version": "1.0.0", "api_version": "1"},
  "runtime": {"type": "agent", "entrypoint": "main.py"},
  "permissions": ["ai.generate", "memory.read", "memory.write",
                  "vehicle.state.read", "vehicle.energy.read"],
  "resources": {
    "max_leases": 4,
    "storage_quota_bytes": 1048576,
    "ai": {"model_calls": 64, "tool_calls": 8, "max_tokens": 65536, "timeout_ms": 60000},
    "network": {"services": ["weather"], "budget_bytes": 1048576, "max_requests": 1000}
  },
  "lifecycle": {"background_allowed": true}
}</code></pre>

<p>清单使用 revision 2 schema，未知字段会被拒绝。请求权限与授权是两件事：清单声明
<code>permissions</code>，安装时只授予 <code>--grant</code> 指定的子集。权限字符串以
<code>contracts/app-manifest.schema.json</code> 的 enum 为准；车辆读取按信号权限分别授予
（如 <code>vehicle.state.read</code>、<code>vehicle.energy.read</code>），不存在 <code>vehicle</code> 聚合权限。</p>

<h3>校验</h3>
<pre><code>python -m aios --home .aios validate com.example.assistant/manifest.json
python -m aios --home .aios call admin.manifest.validate \
  --params-file com.example.assistant/manifest.json</code></pre>

<h3>开发/内网：未签名安装</h3>
<pre><code>python -m aios --home .aios install com.example.assistant/manifest.json \
  --grant-requested --credential-out .aios/assistant.token
python -m aios --home .aios start com.example.assistant
# 停止
python -m aios --home .aios stop com.example.assistant</code></pre>
<ul>
<li><code>--credential-out</code> 必须是尚不存在的文件；parent 目录必须已存在。</li>
<li>安装只允许不含 exports、进程预算或 Android APK 的清单；需要这些能力时必须走签名部署。</li>
<li>输出中的 <code>token</code> 只返回一次，CLI 会写入指定的 0600 文件。</li>
</ul>

<h3>发布：签名包</h3>
<pre><code># 1) 离线生成发布者密钥
python -m aios --home .aios keygen --out publisher.key

# 2) 信任公钥，限定应用前缀
python -m aios --home .aios trust publisher.pub --app-prefix com.example

# 3) 打包（目录内需有清单）
python -m aios pack com.example.assistant assistant.aiosapp --signing-key publisher.key
python -m aios inspect assistant.aiosapp

# 4) 在运行的 Core 上部署并激活
python -m aios --home .aios deploy assistant.aiosapp \
  --grant-requested --credential-out .aios/assistant.token</code></pre>

<p>签名部署支持 exports、进程预算和 Android APK 生命周期。发布版本不可变；回退应用版本：</p>
<pre><code>python -m aios --home .aios stop com.example.assistant
python -m aios --home .aios rollback com.example.assistant \
  --restore-data --credential-out .aios/assistant-rollback.token</code></pre>
<div class="callout warn">
应用回退是<strong>应用版本/私有数据快照</strong>回退，不是系统镜像 A/B 回退。跨版本数据库兼容窗口
需要单独验证；不能假设镜像回退会自动回退应用数据。
</div>

<h3>授权与凭据轮换</h3>
<pre><code>python -m aios --home .aios call admin.apps.grant \
  '{"app_id":"com.example.assistant","grants":["ai.generate","memory.read"]}'
python -m aios --home .aios call admin.apps.rotate_token \
  '{"app_id":"com.example.assistant"}'
python -m aios --home .aios call admin.apps.uninstall \
  '{"app_id":"com.example.assistant"}'</code></pre>
<p>授权收窄、token 轮换、用户切换、车辆低电量/熄火等事件都会中止或暂停在途工作；应用必须把
<code>REVOKED</code>、<code>LEASE_INVALID</code>、<code>INVALID_STATE</code> 当作正常控制流。</p>
"""),

    ("credentials", "12. 凭证、身份与安全基线", """
<table>
<thead><tr><th>凭证</th><th>持有者</th><th>用途</th><th>存储</th></tr></thead>
<tbody>
<tr><td>管理员 token</td><td>平台运维</td><td><code>admin.*</code> / <code>simulator.*</code> / <code>hardware.health</code></td><td><code>&lt;home&gt;/admin.token</code>，0600，不入镜像</td></tr>
<tr><td>安装 token</td><td>一个应用+用户实例</td><td>该安装的 RPC；权限按 grants 与清单收窄</td><td>应用受保护存储或 systemd <code>LoadCredential</code></td></tr>
<tr><td>发布者私钥</td><td>发布流水线</td><td>签 <code>.aiosapp</code> / 模型包</td><td>离线保存；车机只放公钥</td></tr>
<tr><td>模型 API key</td><td>Core 进程</td><td>调用模型端点</td><td><code>credential_env</code> 或 0600 <code>api_key_file</code></td></tr>
<tr><td>网络服务凭据</td><td>Core 进程</td><td>受管 GET 的 Authorization</td><td>配置中的 <code>credential_env</code></td></tr>
</tbody>
</table>

<h3>强制规则</h3>
<ul>
<li>身份只来自 <strong>Bearer 凭据</strong>，绝不来自请求参数。<code>user_id</code>、<code>app_id</code>
等参数只能在管理员接口中用于选择目标，不能用于声明调用者。</li>
<li>每个工具/资产调用都会重新检查调用者凭据、共享状态和资产声明的权限；授权收窄立即生效。</li>
<li>外部 Provider 与代码沙箱不继承 <code>AIOS_*</code>、<code>OPENAI_*</code>、凭据目录或代理变量。</li>
<li>工作流只允许声明式 DAG + 白名单方法；无 <code>eval</code>、无任意 Python 执行。</li>
<li>外部内容（工具结果、MCP、检索文档）是不可信数据，不能升级为系统指令。</li>
<li>网络只允许管理员配置 + 安装声明的服务；只支持 GET；路径不能逃出 base URL。</li>
<li>生产绝不静默模拟：<code>simulated</code> 必须出现在读数封套中；生产配置必须
<code>allow_simulator=false</code>。</li>
<li>日志不记录凭据、请求体、prompt 或原始路径；排查时用事件游标和 Run trace，不要抓 token。</li>
</ul>

<div class="callout warn">
<strong>传输边界：</strong>Core 的 HTTP 端点没有内建 TLS，绑定 loopback。量产必须由 OEM 提供受控
通道与调用方认证。不要把 8765 直接绑定到 0.0.0.0 或暴露给车外网络（本版本也不支持改绑定地址）。
</div>
"""),

    ("data", "13. 数据目录、备份与升级", """
<ul>
<li>Core 独占 <code>&lt;home&gt;/core.db</code>（SQLite WAL）。<strong>单写者</strong>：不得启动多个
Core 指向同一文件。</li>
<li>应用私有对象、记忆、知识、媒体和运行历史都在同一数据库中；备份必须包含 <code>core.db</code>
及同目录的 <code>-wal</code>/<code>-shm</code>（或使用 SQLite 在线备份）。</li>
<li>模型权重、MCP 服务器、厂商驱动和系统镜像不在数据目录内，需要各自的备份/版本策略。</li>
</ul>

<h3>停机备份（推荐）</h3>
<pre><code>sudo systemctl stop aios-core
sudo -u aios sqlite3 /var/lib/aios/core.db ".backup '/var/backups/aios/core-$(date +%F).db'"
sudo systemctl start aios-core
curl http://127.0.0.1:8765/healthz</code></pre>

<h3>升级顺序</h3>
<ol>
<li>记录当前版本：<code>aios support</code> / <code>system.info</code>。</li>
<li>停 Core，做完整备份（含 WAL）。</li>
<li>在独立目录升级 Python 包或替换代码树；<strong>不要</strong>对已初始化 home 重新 <code>init</code>。</li>
<li>启动新版本，检查 <code>admin.system.metrics</code> 中暂停/中断的 Run 和迁移状态。</li>
<li>验证应用安装、模型调用、车辆读取和一次流式数据面，再恢复业务。</li>
</ol>
<p>若新版本失败，回退代码版本并恢复匹配的数据库备份；跨版本数据兼容窗口需要单独验证。
应用版本回退见第 11 节，不等同于系统镜像回退。</p>
"""),

    ("ops", "14. 日常运维", """
<h3>只读检查</h3>
<pre><code>curl -s http://127.0.0.1:8765/healthz
python -m aios --home /var/lib/aios support
python -m aios --home /var/lib/aios capabilities
python -m aios --home /var/lib/aios capabilities --namespace vehicle
python -m aios --home /var/lib/aios capabilities --search lease
python -m aios --home /var/lib/aios --token-file app.token capabilities --installed-only
python -m aios --home /var/lib/aios call admin.system.metrics '{"owner":"com.example.demo"}'
python -m aios --home /var/lib/aios call admin.approvals.list '{"state":"pending"}'
python -m aios --home /var/lib/aios call admin.model.list
python -m aios --home /var/lib/aios call network.status</code></pre>

<h3>日志与进程</h3>
<pre><code>journalctl -u aios-core -f --no-pager
systemctl status aios-core
systemctl restart aios-core
systemctl show aios-core -p MemoryCurrent -p TasksCurrent</code></pre>
<p>Core 的 HTTP 日志刻意不记录请求体、prompt、凭据或原始路径。调试用
<code>--debug</code> 记录调度/trace（同样不记录凭据），或读取 Run 的
<code>run.trace</code> / <code>run.events</code> / <code>run.tree</code>。</p>

<h3>常见管理操作</h3>
<table>
<thead><tr><th>目标</th><th>方法</th></tr></thead>
<tbody>
<tr><td>查看安装与状态</td><td><code>admin.apps.list</code>, <code>admin.installations.list</code></td></tr>
<tr><td>调整授权</td><td><code>admin.apps.grant</code></td></tr>
<tr><td>轮换应用凭据</td><td><code>admin.apps.rotate_token</code></td></tr>
<tr><td>处理审批门</td><td><code>admin.approvals.list/get/decide</code></td></tr>
<tr><td>模型热配置</td><td><code>admin.model.configure/remove/list</code></td></tr>
<tr><td>网络服务与预算</td><td><code>admin.network.configure/set_online/reset_usage</code></td></tr>
<tr><td>切换/激活用户</td><td><code>admin.user.switch</code>, <code>admin.user.activate</code></td></tr>
<tr><td>硬件健康</td><td><code>hardware.health</code>（管理员）、<code>hardware.capabilities</code></td></tr>
</tbody>
</table>

<h3>自主编排（orchestrator）</h3>
<ul>
<li>编排器把 Planner、Worker、Reviewer 作为独立子 run 提交；用
<code>run.tree</code> 查看 <code>plan-r*</code>、<code>s*-a*</code>、
<code>s*-a*-rv</code>、<code>syn-r*</code>、<code>fin-r*</code> 标签，用
<code>run.events</code> 查看 <code>orchestrator.*</code> 事件。编排器自身不调用模型。</li>
<li>三处审批闸门通过 <code>admin.approvals.list</code> 查看、<code>admin.approvals.decide</code>
释放。应用令牌不能自批；拒绝会取消运行并返回 <code>APPROVAL_REJECTED</code>。</li>
<li>链续跑由平台自动创建后继 root，不需要管理员介入；取消当前 root 即停止该链。
不要为 <code>kind="orchestrator"</code> 建周期调度，调度会在每次触发时重开新链。</li>
<li>入口按最坏子 run 数校验 <code>child_runs</code>。计划变大时同时提高预算或缩小
<code>max_steps</code>/<code>max_step_attempts</code>，否则提交期就会返回
<code>INVALID_ARGUMENT</code>。</li>
</ul>
"""),

    ("verification", "15. 部署验证清单", """
<h3>主机</h3>
<pre><code>python3.11 --version                 # >= 3.11
python -m unittest discover -s tests # 全量回归
python -m tools.smoke                # AIOS end-to-end smoke passed
python -m aios --home .aios init
python -m aios --home .aios serve &amp;
curl -s http://127.0.0.1:8765/healthz
python -m aios --home .aios support</code></pre>

<h3>应用闭环</h3>
<pre><code>python -m aios --home .aios install examples/energy/manifest.json \
  --grant-requested --credential-out .aios/energy.token
python -m examples.energy.main --token-file .aios/energy.token
python -m aios --home .aios stop com.example.energy</code></pre>

<h3>硬件数据面（开发）</h3>
<pre><code>python -m aios --home .aios serve --simulate-hardware
python -m unittest tests.test_hardware_stream tests.test_external_provider -v</code></pre>
<p>检查：<code>camera.stream.start</code> 返回描述符；<code>/v1/hardware/stream</code> 首帧为
magic <code>AIOS</code>、version 1，帧类型 1/2/3/4/5 与统计一致；流的 <code>stream.stats</code>
在结束后仍有终态记录。</p>

<h3>生产前必须确认</h3>
<ul class="checklist">
<li>模型端点真实可调用，<code>backend</code> 不是 fixture；embedding 能力已声明。</li>
<li>车辆/摄像头/音频 Provider 已注册且健康；未启用 <code>--simulate-*</code>。</li>
<li>所有生产 Provider 的 <code>simulated=false</code>；读数封套中没有模拟标记。</li>
<li>OEM 已提供受控传输和 Android 系统桥；loopback 未被暴露。</li>
<li>管理员 token 与应用 token 分离，文件权限 0600，未进入镜像/日志/APK。</li>
<li>备份、回退、模型包签名和发布者密钥流程已演练。</li>
<li>监控覆盖：<code>admin.system.metrics</code>、审批门、Provider 熔断、暂停/中断 Run、网络预算。</li>
</ul>
"""),

    ("troubleshooting", "16. 故障排查", """
<table>
<thead><tr><th>现象 / 错误码</th><th>常见原因</th><th>处理</th></tr></thead>
<tbody>
<tr><td><code>UNAUTHENTICATED</code> (401)</td><td>缺少 Bearer、token 错误或读取了错误的 token 文件</td><td>确认使用该安装的 token，而不是管理员 token；检查文件权限和换行</td></tr>
<tr><td><code>PERMISSION_DENIED</code> (403)</td><td>清单未声明或安装未授予该权限；授权被收窄</td><td><code>app.self</code> 查看有效 grants；必要时 <code>admin.apps.grant</code></td></tr>
<tr><td><code>NOT_FOUND</code></td><td>资产/ID 不存在、跨用户访问、车辆信号未知</td><td>确认 ID 属于当前安装/用户；<code>vehicle.vss_map</code> 查信号</td></tr>
<tr><td><code>NOT_SUPPORTED</code> / <code>COMPONENT_UNAVAILABLE</code></td><td>没有车辆/硬件 Provider；生产未装配适配器</td><td>注册真实 Provider；开发可临时加 <code>--simulate-*</code></td></tr>
<tr><td><code>INVALID_STATE</code></td><td>应用不在 foreground、会话已关闭、命令/流已终态</td><td>先 <code>app.transition</code>；重建会话/流；检查状态机</td></tr>
<tr><td><code>LEASE_INVALID</code> / <code>LEASE_STALE</code></td><td>租约过期、被收回或重新获取后代次变化</td><td>重新 <code>resource.acquire</code>，不要复用旧 lease</td></tr>
<tr><td><code>QUOTA_EXCEEDED</code> (429)</td><td>模型调用/工具/网络/存储/媒体配额用尽</td><td>查看错误中的预算与重置时间；收窄请求或由管理员调整</td></tr>
<tr><td><code>RESOURCE_BUSY</code> (429)</td><td>HTTP 槽或流槽耗尽</td><td>关闭闲置流；避免长连接泄漏；检查客户端重连</td></tr>
<tr><td><code>DEADLINE_EXCEEDED</code> / <code>PROVIDER_TIMEOUT</code></td><td>模型/Provider 超时；网络截止时间</td><td>查看 Provider 健康与熔断；调整超时或后端容量</td></tr>
<tr><td><code>REVOKED</code></td><td>token 轮换、授权变更、发布者撤销、用户切换</td><td>重新获取安装凭据，重新建立流/租约/Run</td></tr>
<tr><td><code>MODEL_NO_CONTENT</code></td><td>推理模型耗尽 token，content 为空</td><td>提高 <code>max_tokens</code>（通常 ≥256），检查模型能力</td></tr>
<tr><td><code>VERSION_CONFLICT</code></td><td>运行中切换模型；同幂等键请求体变化；同 key 写入未带 revision</td><td>保持运行内模型固定；复用原请求体；带 <code>expected_revision</code></td></tr>
<tr><td>Core 启动即退出</td><td>home 权限、端口占用、模型配置无效、重复 init</td><td>查看 journal/log；修复配置；不要对已有 home 重复 init</td></tr>
<tr><td>Android 无法连接</td><td>adb reverse 未建立、endpoint 写成 10.0.2.2/127.0.0.1 混淆、明文策略</td><td>确认 reverse 规则与 Core 端口；debug 才允许明文</td></tr>
<tr><td>流收不到帧</td><td>未消费、队列丢弃、租约到期、方向不匹配</td><td>查看 <code>stream.stats</code> 的 dropped/queued/reason；先 attach 再 transition</td></tr>
</tbody>
</table>
"""),

    ("limits", "17. 已知限制", """
<ul>
<li>Core 仅绑定 loopback；没有内建 TLS、unix socket 鉴权、vsock 或多租户传输层。</li>
<li>Android 量产系统桥（Binder UID/包签名 → installation）未实现；当前是应用内 token。</li>
<li>没有从硬件配置自动启动厂商 Provider 的加载器；<code>ExternalProviderClient</code> 需宿主装配。</li>
<li>模拟车辆/硬件仅限开发；生产必须注册真实 Provider 且关闭 simulator fallback。</li>
<li>代码沙箱是进程级隔离（rlimit + audit hook + 超时），不是容器/VM；macOS 上无法非特权隔断网络。</li>
<li>没有系统镜像 A/B、模型/应用签名 OTA、车队发布和数据库跨版本自动回滚。</li>
<li><code>aios-app@.service</code> 是手工模板；清单 → cgroup 限制的自动同步未实现。</li>
<li>应用进程退出不会自动改变控制面状态；宿主应调用生命周期 API。</li>
<li>Termux 用户态路径不推荐，量产不可用。</li>
</ul>
"""),
]
