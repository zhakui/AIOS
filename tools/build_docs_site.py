#!/usr/bin/env python3
"""Generate the AIOS static documentation site.

Run:

    python -m tools.build_docs_site

Output (all self-contained, no JavaScript framework):

    docs/site/index.html           directory / landing page
    docs/site/deployment.html      detailed deployment manual
    docs/site/sdk/index.html       SDK overview and full method index
    docs/site/sdk/<namespace>.html one page per RPC namespace
    docs/site/assets/style.css
    docs/site/assets/docs.js

The method inventory, permissions, side effects and required parameters are read from
``aios.infra.catalog.METHOD_INDEX`` - the same table Core dispatch, Agent tools and all
SDKs project from. The generator refuses to build when a catalog method lacks a
description or an example omits a required parameter.
"""
from __future__ import annotations

import copy
import html
import json
import re
import tomllib
from collections import OrderedDict
from html.parser import HTMLParser
from pathlib import Path

from aios.infra.catalog import METHOD_INDEX
from aios.infra.idl import schema_for_param

from . import docs_content as content
from . import docs_deployment as deployment

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_OUT = ROOT / "docs" / "site"
LANGUAGES = ("Python", "Java", "Rust")

# Methods whose required-parameter list in the catalog does not match the implemented
# handler. The handler is the authority for a usage example; the discrepancy is called
# out in the method note so it is not silently papered over.
REQUIRED_OVERRIDES = {
    "schedule.create": ("kind", "interval_s", "request"),
}

# Fallback example values for required names that are not curated per method. Every
# catalog parameter must be covered by this table or by PARAM_OVERRIDES; otherwise the
# build fails rather than emitting a request that cannot work.
FALLBACK_VALUES = {
    "agent_id": "agent_01",
    "app_id": "com.example.demo",
    "approval_id": "approval_01",
    "arguments": {"signal": "vehicle.energy.battery_percent"},
    "artifact_id": "artifact_01",
    "attachment_id": "attach_01",
    "baseline_run_id": "run_eval_01",
    "candidate_run_id": "run_eval_02",
    "client": "android-console",
    "collection_id": "col_01",
    "collection_ids": ["col_01"],
    "command_id": "cmd_01",
    "content": "示例内容",
    "content_base64": "ZGVtby1qcGVn",
    "cron": "0 * * * *",
    "dataset_id": "dataset_01",
    "definition": {"instructions": "示例定义"},
    "destination": {"latitude": 31.1443, "longitude": 121.8083},
    "document_id": "doc_01",
    "expected_revision": 1,
    "idempotency_key": "req-0001",
    "input": "计划一次去机场的行程。",
    "key": "trip/preferences",
    "kind": "model",
    "latitude": 31.2304,
    "lease_id": "lease_01",
    "limit": 5,
    "longitude": 121.4737,
    "media_id": "media_01",
    "memory_id": "mem_01",
    "method": "tools/list",
    "mime": "image/jpeg",
    "model": "bge-m3",
    "name": "demo_asset",
    "params": {},
    "player_id": "player_01",
    "position_ms": 30000,
    "prompt": "用三句话总结当前车辆状态。",
    "provider_id": "vendor.map",
    "query": "充电站",
    "question": "如何预约充电？",
    "readers": ["com.example.assistant"],
    "request": {"prompt": "总结当前车辆状态。", "idempotency_key": "req-run-001"},
    "request_id": "transfer_01",
    "resource": "camera.frame",
    "run_id": "run_01",
    "schedule_id": "sched_01",
    "server_id": "weather",
    "service": "weather",
    "session_id": "sess_01",
    "signal": "vehicle.energy.battery_percent",
    "skill_id": "skill_01",
    "source": {"kind": "media", "media_id": "media_01"},
    "source_key": "trip/preferences",
    "state": "foreground",
    "stream_id": "stream_01",
    "summary": "用户询问了充电与路线偏好。",
    "task_id": "task_01",
    "team_id": "team_01",
    "temperature": 22,
    "tool_id": "tool_01",
    "topic": "driver.confirmed",
    "value": 24,
    "vector": [0.1, 0.2, 0.3],
    "volume": 0.8,
    "workflow_id": "workflow_01",
}


def version() -> str:
    with (ROOT / "pyproject.toml").open("rb") as stream:
        return tomllib.load(stream)["project"]["version"]


def namespace_of(method: str) -> str:
    first = method.split(".", 1)[0]
    return "capabilities" if first == "capability" else first


def required_params(method: str):
    if method in REQUIRED_OVERRIDES:
        return tuple(REQUIRED_OVERRIDES[method])
    return tuple(METHOD_INDEX[method]["params"])


def is_operator(method: str) -> bool:
    return METHOD_INDEX[method]["side_effects"].startswith("operator-only")


def example_params(method: str) -> dict:
    params = copy.deepcopy(content.PARAM_OVERRIDES.get(method))
    if params is None:
        params = {}
        for name in required_params(method):
            if name not in FALLBACK_VALUES:
                raise SystemExit(
                    "no example value for required parameter %r of %s" % (name, method))
            params[name] = copy.deepcopy(FALLBACK_VALUES[name])
    missing = [name for name in required_params(method) if name not in params]
    if missing:
        raise SystemExit(
            "example for %s omits required parameters: %s" % (method, ", ".join(missing)))
    try:
        json.dumps(params, ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError) as error:
        raise SystemExit("example for %s is not valid JSON: %s" % (method, error))
    return params


# --------------------------------------------------------------------------- examples
def py_literal(value, level=0) -> str:
    pad = "    " * level
    inner = "    " * (level + 1)
    if isinstance(value, dict):
        if not value:
            return "{}"
        rows = [inner + json.dumps(key, ensure_ascii=False) + ": " + py_literal(item, level + 1)
                for key, item in value.items()]
        return "{\n" + ",\n".join(rows) + "\n" + pad + "}"
    if isinstance(value, list):
        if not value:
            return "[]"
        return "[" + ", ".join(py_literal(item, level + 1) for item in value) + "]"
    if isinstance(value, bool):
        return "True" if value else "False"
    if value is None:
        return "None"
    return json.dumps(value, ensure_ascii=False)


def json_literal(value) -> str:
    return json.dumps(value, ensure_ascii=False, allow_nan=False)


def rust_literal(value, level=0) -> str:
    # json! is a token macro; JSON object/list syntax with quoted keys is valid input.
    pad = "    " * level
    inner = "    " * (level + 1)
    if isinstance(value, dict):
        if not value:
            return "{}"
        rows = [inner + json.dumps(key, ensure_ascii=False) + ": " + rust_literal(item, level + 1)
                for key, item in value.items()]
        return "{\n" + ",\n".join(rows) + "\n" + pad + "}"
    if isinstance(value, list):
        return "[" + ", ".join(rust_literal(item, level + 1) for item in value) + "]"
    if isinstance(value, bool):
        return "true" if value else "false"
    if value is None:
        return "null"
    return json.dumps(value, ensure_ascii=False)


def java_json(value) -> str:
    """A Java string literal containing the JSON object."""
    raw = json_literal(value)
    escaped = (raw.replace("\\", "\\\\").replace('"', '\\"')
                  .replace("\n", "\\n").replace("\r", "\\r").replace("\t", "\\t"))
    return '"' + escaped + '"'


def python_example(method: str, params: dict) -> str:
    if is_operator(method):
        setup = (
            "import json\n"
            "from pathlib import Path\n"
            "from aios.sdk import Client\n\n"
            "client = Client(\"http://127.0.0.1:8765\",\n"
            "                Path(\"admin.token\").read_text().strip())\n")
    else:
        setup = (
            "import json\n"
            "from aios.sdk import Client\n\n"
            "client = Client.from_env()          # AIOS_ENDPOINT + AIOS_TOKEN_FILE\n")
    return (
        setup +
        "params = " + py_literal(params) + "\n"
        "result = client.call(" + json.dumps(method) + ", params)\n"
        "print(json.dumps(result, ensure_ascii=False, indent=2))"
    )


def java_example(method: str, params: dict) -> str:
    credential = "admin.token" if is_operator(method) else "app.token"
    return (
        "import io.aios.sdk.AiosClient;\n\n"
        "String token = new String(java.nio.file.Files.readAllBytes(\n"
        "        java.nio.file.Paths.get(\"" + credential + "\")),\n"
        "        java.nio.charset.StandardCharsets.UTF_8).trim();\n"
        "AiosClient client = new AiosClient(\"http://127.0.0.1:8765\", token);\n"
        "String envelope = client.call(" + json.dumps(method) + ", " + java_json(params) + ");\n"
        "// envelope is the full JSON object; the method result is envelope.get(\"result\")"
    )


def rust_example(method: str, params: dict) -> str:
    credential = "admin.token" if is_operator(method) else "app.token"
    return (
        "use aios_sdk::Client;\n"
        "use serde_json::json;\n\n"
        "fn main() -> Result<(), Box<dyn std::error::Error>> {\n"
        "    let token = std::fs::read_to_string(\"" + credential + "\")?;\n"
        "    let client = Client::new(\"http://127.0.0.1:8765\", token.trim())?;\n"
        "    let result = client.call(" + json.dumps(method) + ", json!(" + rust_literal(params) + "))?;\n"
        "    println!(\"{}\", serde_json::to_string_pretty(&result)?);\n"
        "    Ok(())\n"
        "}"
    )


# ------------------------------------------------------------------------------- HTML
def esc(value) -> str:
    return html.escape(str(value), quote=True)


def badge(text: str, kind: str = "") -> str:
    return '<span class="badge %s">%s</span>' % (esc(kind), esc(text))


def type_label(name: str, value) -> str:
    schema = schema_for_param(name)
    if schema.get("type"):
        pieces = [schema["type"]]
        if "enum" in schema:
            pieces.append("∈ " + " / ".join(str(item) for item in schema["enum"]))
        if "minimum" in schema:
            pieces.append("≥ " + str(schema["minimum"]))
        if "maximum" in schema:
            pieces.append("≤ " + str(schema["maximum"]))
        if "minLength" in schema:
            pieces.append("长度 ≥ " + str(schema["minLength"]))
        if "maxLength" in schema:
            pieces.append("长度 ≤ " + str(schema["maxLength"]))
        if "maxItems" in schema:
            pieces.append("≤ " + str(schema["maxItems"]) + " 项")
        return "，".join(pieces)
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int):
        return "integer"
    if isinstance(value, float):
        return "number"
    if isinstance(value, list):
        return "array"
    if isinstance(value, dict):
        return "object"
    if isinstance(value, str):
        return "string"
    return "JSON"


def params_table(method: str, params: dict) -> str:
    required = set(required_params(method))
    rows = []
    ordered = [name for name in params if name in required] + \
              [name for name in params if name not in required]
    for name in ordered:
        value = params[name]
        rendered = json_literal(value)
        if len(rendered) > 160:
            rendered = rendered[:157] + "..."
        rows.append(
            "<tr><td><code>%s</code></td><td>%s</td><td>%s</td><td><code>%s</code></td></tr>"
            % (esc(name), "必填" if name in required else "可选",
               esc(type_label(name, value)), esc(rendered)))
    if not rows:
        return '<p class="muted">无必填参数。</p>'
    return (
        "<table class=\"params\"><thead><tr><th>参数</th><th>必填</th><th>类型/约束</th>"
        "<th>示例值</th></tr></thead><tbody>" + "".join(rows) + "</tbody></table>")


def code_block(language: str, code: str) -> str:
    return (
        '<div class="example"><div class="example-head"><span>%s</span>'
        '<button type="button" class="copy" data-copy>复制</button></div>'
        '<pre><code class="lang-%s">%s</code></pre></div>'
        % (esc(language), esc(language.lower()), esc(code)))


def method_card(method: str) -> str:
    entry = METHOD_INDEX[method]
    params = example_params(method)
    description = content.DESCRIPTIONS[method]
    tags = []
    if is_operator(method):
        tags.append(badge("仅管理员", "operator"))
    if method in content.RUN_METHODS:
        tags.append(badge("异步", "async"))
    if method in content.STREAM_METHODS:
        tags.append(badge("数据面", "stream"))
    if not tags:
        tags.append(badge("同步 RPC", "sync"))
    permissions = entry["permission"]
    permission_text = "、".join(permissions) if permissions else "凭据即可（无额外业务权限）"
    note = content.NOTES.get(method)
    note_html = ""
    if is_operator(method):
        note_html += (
            '<div class="callout warn"><strong>运维接口：</strong>必须使用管理员凭据。'
            '不要把它签发给应用，也不要把管理员 token 写入应用配置。</div>')
    if note:
        note_html += '<div class="callout note">%s</div>' % esc(note)
    examples = "".join([
        code_block("Python", python_example(method, params)),
        code_block("Java", java_example(method, params)),
        code_block("Rust", rust_example(method, params)),
    ])
    return """
<article class="method" id="method-{anchor}" data-method="{method}">
  <header class="method-head">
    <h2><a class="anchor" href="#method-{anchor}">#</a> <code>{method}</code></h2>
    <div class="badges">{tags}</div>
  </header>
  <p>{description}</p>
  <dl class="facts">
    <div><dt>权限</dt><dd><code>{permissions}</code></dd></div>
    <div><dt>副作用</dt><dd>{side_effects}</dd></div>
    <div><dt>契约</dt><dd>{contract}</dd></div>
  </dl>
  {note}
  <h3>参数</h3>
  {params}
  <h3>调用示例</h3>
  <p class="muted">示例使用通用 <code>call</code> 入口，因此对每个方法都成立。Java 返回完整
  envelope；Python 与 Rust 返回 <code>result</code>。生产代码应复用同一个客户端，并让
  <code>idempotency_key</code> 在重试同一逻辑请求时保持不变。</p>
  <div class="examples">{examples}</div>
</article>
""".format(
        anchor=esc(method), method=esc(method), tags="".join(tags),
        description=esc(description), permissions=esc(permission_text),
        side_effects=esc(entry["side_effects"]), contract=esc(entry["contract"]),
        note=note_html, params=params_table(method, params), examples=examples)


def page(title: str, body: str, prefix: str, *, description: str = "") -> str:
    return """<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="description" content="{description}">
<title>{title} · AIOS {version}</title>
<link rel="stylesheet" href="{prefix}assets/style.css">
</head>
<body>
<header class="topbar">
  <a class="brand" href="{prefix}index.html"><span class="mark">A</span> AIOS 文档</a>
  <nav>
    <a href="{prefix}index.html">目录</a>
    <a href="{prefix}deployment.html">部署说明书</a>
    <a href="{prefix}sdk/index.html">SDK 接口</a>
  </nav>
  <span class="version">v{version}</span>
</header>
<main>{body}</main>
<footer class="footer">
  <p>AIOS {version} · 文档由 <code>tools/build_docs_site.py</code> 从方法目录与 SDK 源码生成。
  示例中的 endpoint 默认是 <code>http://127.0.0.1:8765</code>。</p>
</footer>
<script src="{prefix}assets/docs.js"></script>
</body>
</html>
""".format(title=esc(title), body=body, prefix=prefix,
           description=esc(description), version=version())


# ------------------------------------------------------------------------------- pages
def deployment_page() -> str:
    toc = "".join('<li><a href="#%s">%s</a></li>' % (esc(anchor), esc(title))
                  for anchor, title, _ in deployment.SECTIONS)
    sections = "".join(
        '<section id="%s" class="manual-section"><h2>%s</h2>%s</section>'
        % (esc(anchor), esc(title), body) for anchor, title, body in deployment.SECTIONS)
    body = """
<div class="manual-layout">
  <aside class="sidebar manual-toc">
    <p class="eyebrow">部署说明书</p>
    <ol>{toc}</ol>
  </aside>
  <div class="content manual">
    <div class="hero compact">
      <p class="eyebrow">AIOS {version}</p>
      <h1>部署详细说明书</h1>
      <p>从开发机回路到车机 root 原生，再到 QNX + Linux Guest + Android Guest 量产形态：
      安装、初始化、模型与硬件 Provider、应用签名部署、凭证、备份、验证和故障排查。</p>
    </div>
    <div class="callout warn"><strong>先读边界：</strong>本仓库交付用户态参考平台，
    不包含 BSP、内核、Android/QNX 镜像、TLS 终止、Android 系统桥或量产量产 OTA。
    第 17 节列出全部已知限制。</div>
    {sections}
  </div>
</div>
""".format(version=version(), toc=toc, sections=sections)
    return page(deployment.TITLE, body, "")


def _index_rows(prefix: str = "sdk/") -> str:
    rows = []
    for method in sorted(METHOD_INDEX):
        entry = METHOD_INDEX[method]
        ns = namespace_of(method)
        flags = []
        if is_operator(method):
            flags.append(badge("管理员", "operator"))
        if method in content.RUN_METHODS:
            flags.append(badge("异步", "async"))
        rows.append(
            '<tr data-search-text="{text}"><td><a href="{prefix}{ns}.html#method-{anchor}">'
            '<code>{method}</code></a></td><td>{ns}</td><td>{permission}</td>'
            '<td>{flags}</td></tr>'.format(
                text=esc((method + " " + ns + " " + entry["side_effects"]).lower()),
                prefix=esc(prefix), ns=esc(ns), anchor=esc(method), method=esc(method),
                permission=esc("、".join(entry["permission"]) or "—"),
                flags=" ".join(flags) or "—"))
    return "".join(rows)


def _namespace_cards(prefix: str = "sdk/") -> str:
    cards = []
    for ns in content.NAMESPACE_ORDER:
        label, intro = content.NAMESPACE_META[ns]
        count = sum(1 for method in METHOD_INDEX if namespace_of(method) == ns)
        cards.append(
            '<a class="card" href="%s%s.html"><span class="card-count">%d 个方法</span>'
            '<h3>%s</h3><p><code>%s.*</code></p><p>%s</p></a>'
            % (esc(prefix), esc(ns), count, esc(label), esc(ns), esc(intro)))
    return "".join(cards)


def index_page() -> str:
    deploy_toc = "".join('<li><a href="deployment.html#%s">%s</a></li>'
                         % (esc(anchor), esc(title)) for anchor, title, _ in deployment.SECTIONS)
    body = """
<div class="hero">
  <p class="eyebrow">AIOS {version} · Documentation</p>
  <h1>AIOS 部署与 SDK 接口文档</h1>
  <p class="lead">面向车载 AI 应用、Agent 与 Workflow 的统一硬件访问与控制面。
  两份文档都从当前源码生成：部署命令来自 CLI 与服务资产，接口目录来自
  <code>METHOD_INDEX</code>，每个接口都给出 Python、Java、Rust 三个语言的调用实例。</p>
  <div class="hero-actions">
    <a class="button primary" href="deployment.html">阅读部署详细说明书</a>
    <a class="button" href="sdk/index.html">浏览 {count} 个 SDK 接口</a>
  </div>
</div>

<div class="grid two">
  <a class="card feature" href="deployment.html">
    <span class="card-count">部署</span>
    <h2>从开发机到量产车机</h2>
    <p>开发回路、Linux/systemd、Android 应用、车机 root 原生、QNX 量产形态；
    模型与硬件 Provider、签名部署、凭证、备份、运维与验证清单。</p>
  </a>
  <a class="card feature" href="sdk/index.html">
    <span class="card-count">接口</span>
    <h2>{count} 个方法，三个语言实例</h2>
    <p>身份、权限、错误封套、Run/流数据面；按命名空间浏览，或从完整索引直接跳转。
    运维方法单独标记。</p>
  </a>
</div>

<section class="band">
  <h2>快速开始</h2>
  <pre><code>python3.11 -m venv .venv &amp;&amp; . .venv/bin/activate
python -m pip install -e ".[release]"

python -m aios init
python -m aios serve --simulate-vehicle
# 另一个终端
python -m aios install examples/energy/manifest.json --grant-requested \\
  --credential-out .aios/energy.token
python -m aios start com.example.energy</code></pre>
</section>

<div class="columns">
  <section>
    <h2>部署说明书目录</h2>
    <ol class="toc">{deploy_toc}</ol>
  </section>
  <section>
    <h2>SDK 接口命名空间</h2>
    <div class="ns-list">{namespaces}</div>
  </section>
</div>

<section class="band" id="all-methods">
  <div class="section-head">
    <div><h2>全部接口索引</h2>
    <p class="muted">共 {count} 个方法。点击方法名进入对应命名空间页面，页面内含权限、
    副作用、参数表和 Python / Java / Rust 示例。</p></div>
    <input type="search" class="search" data-search="method-table-body"
           placeholder="搜索方法、命名空间或副作用…" aria-label="搜索接口">
  </div>
  <div class="table-wrap">
    <table class="methods"><thead><tr><th>方法</th><th>命名空间</th><th>权限</th><th>标记</th></tr></thead>
    <tbody id="method-table-body">{rows}</tbody></table>
  </div>
</section>

<div class="callout note">
  <strong>阅读顺序建议：</strong>先看 <a href="deployment.html#overview">部署形态</a> 确认目标环境，
  再看 <a href="sdk/index.html#auth">认证与错误封套</a>，然后按业务命名空间查阅方法。
  运维方法要求管理员凭据，不能用于应用。
</div>
""".format(version=version(), count=len(METHOD_INDEX), deploy_toc=deploy_toc,
           namespaces=_namespace_cards(), rows=_index_rows())
    return page("目录", body, "", description="AIOS 部署说明书与 SDK 接口文档目录")


def sdk_index_page() -> str:
    body = """
<div class="hero compact">
  <p class="eyebrow">SDK Reference</p>
  <h1>AIOS SDK 接口文档</h1>
  <p>统一 RPC：<code>POST http://127.0.0.1:8765/v1/rpc</code>，Bearer 认证，
  JSON envelope。下列 @@COUNT@@ 个方法来自当前 <code>METHOD_INDEX</code>，每个方法都给出
  Python、Java、Rust 示例。</p>
</div>

<section id="auth">
<h2>认证、请求与错误封套</h2>
<div class="grid two">
<div>
<h3>请求</h3>
<pre><code>POST /v1/rpc
Authorization: Bearer &lt;installation token&gt;
Content-Type: application/json

{
  "id": "请求唯一标识（1..128 字符）",
  "api_version": "1",
  "method": "vehicle.read",
  "params": {"signal": "vehicle.energy.battery_percent"}
}</code></pre>
<p class="muted">请求体必须是 1 B..1 MiB 的 JSON 对象，且恰好一个 <code>Content-Length</code>。
不接受 chunked 请求。</p>
</div>
<div>
<h3>成功 / 失败</h3>
<pre><code>{"id": "...", "api_version": "1", "result": {...}}

{"id": "...", "api_version": "1",
 "error": {"code": "PERMISSION_DENIED",
           "message": "...", "details": ...}}</pre>
<p class="muted">HTTP 401/403/404/429 同时携带同一错误封套。客户端应优先读
<code>error.code</code>，不要匹配 message 文本。</p>
</div>
</div>

<table>
<thead><tr><th>错误码</th><th>典型含义</th></tr></thead>
<tbody>
<tr><td><code>UNAUTHENTICATED</code></td><td>缺少或无法验证 Bearer 凭据</td></tr>
<tr><td><code>PERMISSION_DENIED</code></td><td>凭据有效，但安装未授予该权限</td></tr>
<tr><td><code>NOT_FOUND</code></td><td>ID 不存在、不属于当前安装/用户或已被删除</td></tr>
<tr><td><code>REVOKED</code></td><td>凭据轮换、授权收窄或发布者被撤销</td></tr>
<tr><td><code>INVALID_STATE</code></td><td>生命周期/会话/流状态不允许该操作</td></tr>
<tr><td><code>LEASE_INVALID</code> / <code>LEASE_STALE</code></td><td>资源租约过期、被收回或代次变化</td></tr>
<tr><td><code>QUOTA_EXCEEDED</code></td><td>模型、工具、网络、存储或媒体预算耗尽</td></tr>
<tr><td><code>RESOURCE_BUSY</code></td><td>HTTP 或流并发槽已满</td></tr>
<tr><td><code>DEADLINE_EXCEEDED</code> / <code>PROVIDER_TIMEOUT</code></td><td>模型/Provider/网络超时</td></tr>
<tr><td><code>INVALID_ARGUMENT</code></td><td>字段、类型、范围或未知字段错误</td></tr>
<tr><td><code>NOT_SUPPORTED</code></td><td>当前构建/后端/Provider 不提供该能力</td></tr>
<tr><td><code>CONFLICT</code> / <code>VERSION_CONFLICT</code></td><td>幂等键/版本/模型身份冲突</td></tr>
</tbody>
</table>
</section>

<section id="sdks">
<h2>四个语言入口</h2>
<table>
<thead><tr><th>SDK</th><th>初始化</th><th>调用</th><th>返回 / 错误</th></tr></thead>
<tbody>
<tr><td>Python</td><td><code>Client.from_env()</code> 或 <code>Client(endpoint, token)</code></td>
<td><code>client.call(method, params)</code></td><td>返回 result；抛 <code>AiosError(code, message, details)</code></td></tr>
<tr><td>Java / Kotlin</td><td><code>new AiosClient(baseUrl, token)</code></td>
<td><code>client.call(method, paramsJson)</code></td><td>返回完整 envelope；HTTP 错误抛 <code>RpcException</code></td></tr>
<tr><td>Rust</td><td><code>aios_sdk::Client::new(endpoint, token)?</code></td>
<td><code>client.call(method, serde_json::json!({...}))?</code></td><td>返回 result；错误为 <code>aios_sdk::Error</code></td></tr>
<tr><td>C ABI</td><td><code>aios_client_new(endpoint, token)</code></td>
<td><code>aios_rpc(client, method, params_json, &amp;out)</code></td><td>JSON 字符串；用 <code>aios_string_free</code> 释放</td></tr>
</tbody>
</table>

<div class="grid three">
<div>
<h3>Python</h3>
<pre><code>from aios.sdk import Client

client = Client.from_env()
state = client.call("app.self")
client.call("app.transition", {"state": "foreground"})</code></pre>
</div>
<div>
<h3>Java</h3>
<pre><code>AiosClient client =
    new AiosClient("http://127.0.0.1:8765", token);
String envelope =
    client.call("app.self", "{}");
client.transition("foreground");</code></pre>
</div>
<div>
<h3>Rust</h3>
<pre><code>let client = aios_sdk::Client::new(
    "http://127.0.0.1:8765", token.trim())?;
let state = client.call("app.self",
    serde_json::json!({}))?;
client.transition("foreground")?;</code></pre>
</div>
</div>

<p class="muted">Python SDK 另有独立服务 facade（<code>client.memory.*</code>、
<code>client.runs.*</code>、<code>client.camera.*</code> 等）；Java 提供
<code>client.memory()</code> 等服务对象；Rust 提供 <code>client.memory()</code> 等。
facade 只是对同一方法的类型化包装。</p>
</section>

<section id="async">
<h2>异步执行与数据面</h2>
<div class="grid two">
<div>
<h3>Run / Task</h3>
<p>模型、Agent、Workflow、工具、RAG、评测等调用返回 <strong>Run</strong> 或 <strong>Task</strong>
描述符，不阻塞到结果。用 <code>run.get</code> / <code>task.get</code> 轮询，或用
<code>run.events</code> 增量读取；Python 的 <code>Run.wait()</code> 与 Rust 的
<code>Run::wait()</code> 已封装轮询。</p>
<pre><code>run = client.call("workflow.run", {
    "workflow_id": "trip", "input": {},
    "idempotency_key": "req-001"})
while True:
    state = client.call("run.get", {"run_id": run["id"]})
    if state["state"] in ("succeeded", "failed", "cancelled",
                          "timed_out", "interrupted"):
        break
    time.sleep(0.05)</code></pre>
</div>
<div>
<h3>流</h3>
<p><code>camera.stream.start</code>、<code>audio.recorder.start</code>、
<code>audio.player.open</code>（upload）和订阅方法返回 stream 描述符。帧/采样从
<code>POST /v1/hardware/stream</code> 读取或写入，使用 <code>application/x-aios-frames</code>
分块帧协议；Run 事件使用 <code>POST /v1/stream</code> 的 SSE。</p>
<pre><code>POST /v1/hardware/stream
Authorization: Bearer ...
Content-Type: application/json

{"stream_id": "stream.…", "direction": "downlink"}

→ 200, Transfer-Encoding: chunked
  frame: magic AIOS | version 1 | type 1=data
         | seq | timestamp_ms | payload</code></pre>
</div>
</div>
</section>

<section id="namespaces">
<h2>按命名空间浏览</h2>
<div class="grid three">@@NAMESPACES@@</div>
</section>

<section id="methods" class="band">
  <div class="section-head">
    <div><h2>全部方法</h2><p class="muted">共 @@COUNT@@ 个。运维方法以“管理员”标记。</p></div>
    <input type="search" class="search" data-search="sdk-method-body"
           placeholder="搜索方法、命名空间或副作用…" aria-label="搜索接口">
  </div>
  <div class="table-wrap">
    <table class="methods"><thead><tr><th>方法</th><th>命名空间</th><th>权限</th><th>标记</th></tr></thead>
    <tbody id="sdk-method-body">@@ROWS@@</tbody></table>
  </div>
</section>
""".replace("@@COUNT@@", str(len(METHOD_INDEX))).replace(
        "@@NAMESPACES@@", _namespace_cards(prefix="")).replace("@@ROWS@@", _index_rows(prefix=""))
    return page("SDK 接口文档", body, "../",
                description="AIOS SDK 接口文档：全部 RPC 方法与 Python、Java、Rust 示例")


def namespace_page(ns: str) -> str:
    label, intro = content.NAMESPACE_META[ns]
    methods = sorted(method for method in METHOD_INDEX if namespace_of(method) == ns)
    nav = "".join(
        '<a class="%s" href="%s.html"><code>%s</code><span>%s</span></a>'
        % ("current" if item == ns else "", esc(item), esc(item),
           esc(content.NAMESPACE_META[item][0]))
        for item in content.NAMESPACE_ORDER)
    toc = "".join('<li><a href="#method-%s"><code>%s</code></a></li>'
                  % (esc(method), esc(method)) for method in methods)
    cards = "".join(method_card(method) for method in methods)
    operator = any(is_operator(method) for method in methods)
    operator_note = (
        '<div class="callout warn"><strong>本页包含运维接口。</strong>'
        '标记“仅管理员”的方法只能使用管理员凭据；不要签发给应用。</div>'
        if operator else "")
    body = """
<div class="docs-layout">
  <aside class="sidebar">
    <p class="eyebrow">SDK 命名空间</p>
    <nav class="ns-nav">{nav}</nav>
  </aside>
  <div class="content">
    <p class="breadcrumb"><a href="../index.html">目录</a> /
      <a href="../sdk/index.html">SDK</a> / <code>{ns}.*</code></p>
    <div class="hero compact">
      <p class="eyebrow">{ns}.*</p>
      <h1>{label}</h1>
      <p>{intro}</p>
      <p class="muted">{count} 个方法。每个方法都提供 Python、Java、Rust 示例。</p>
    </div>
    {operator_note}
    <details class="page-toc" open>
      <summary>本页方法</summary>
      <ol>{toc}</ol>
    </details>
    {cards}
    <p class="pager"><a href="../sdk/index.html">← 返回全部命名空间</a>
      <a href="../deployment.html">部署说明书 →</a></p>
  </div>
</div>
""".format(nav=nav, ns=esc(ns), label=esc(label), intro=esc(intro),
           count=len(methods), toc=toc, cards=cards, operator_note=operator_note)
    return page("%s.* %s" % (ns, label), body, "../",
                description="AIOS SDK %s 接口文档" % ns)


# ----------------------------------------------------------------------------- assets
CSS = """\
:root {
  --bg: #f7f8fa; --surface: #ffffff; --ink: #18202c; --muted: #5c6878;
  --line: #dfe4ea; --accent: #0b5fff; --accent-soft: #e8f0ff;
  --warn: #a35b00; --warn-bg: #fff6e5; --note: #0b5fff; --note-bg: #eef4ff;
  --code-bg: #111827; --code-ink: #e5e7eb; --radius: 10px;
}
* { box-sizing: border-box; }
html { scroll-behavior: smooth; }
body {
  margin: 0; background: var(--bg); color: var(--ink);
  font: 15px/1.7 -apple-system, BlinkMacSystemFont, "Segoe UI", "Noto Sans SC",
        "PingFang SC", "Microsoft YaHei", sans-serif;
}
a { color: var(--accent); text-decoration: none; }
a:hover { text-decoration: underline; }
code, pre, .mono { font-family: "SFMono-Regular", Consolas, "Liberation Mono", Menlo, monospace; }
code { font-size: .9em; background: #eef1f5; padding: .1em .32em; border-radius: 4px; }
pre { margin: 0; overflow: auto; background: var(--code-bg); color: var(--code-ink);
      padding: 16px 18px; border-radius: 0 0 var(--radius) var(--radius); line-height: 1.55; }
pre code { background: none; padding: 0; color: inherit; font-size: 12.5px; }
h1, h2, h3 { line-height: 1.3; letter-spacing: -.01em; }
h1 { font-size: clamp(28px, 4vw, 44px); margin: .3em 0; }
h2 { font-size: 23px; margin: 2.2em 0 .6em; }
h3 { font-size: 17px; margin: 1.6em 0 .5em; }
p { margin: .7em 0; }
ul, ol { padding-left: 1.4em; }
li { margin: .25em 0; }
table { width: 100%; border-collapse: collapse; margin: 1em 0; background: var(--surface); }
th, td { text-align: left; padding: 9px 12px; border-bottom: 1px solid var(--line);
         vertical-align: top; font-size: 14px; }
th { background: #f0f3f7; font-weight: 600; }
.table-wrap { overflow: auto; border: 1px solid var(--line); border-radius: var(--radius); }
.table-wrap table { margin: 0; }
.topbar {
  position: sticky; top: 0; z-index: 20; display: flex; align-items: center; gap: 24px;
  padding: 0 28px; height: 58px; background: rgba(255,255,255,.94);
  backdrop-filter: blur(8px); border-bottom: 1px solid var(--line);
}
.brand { font-weight: 650; color: var(--ink); display: flex; align-items: center; gap: 9px; }
.brand:hover { text-decoration: none; }
.mark { display: inline-grid; place-items: center; width: 26px; height: 26px;
        border-radius: 7px; background: var(--accent); color: #fff; font-weight: 700; }
.topbar nav { display: flex; gap: 18px; flex: 1; }
.topbar nav a { color: var(--muted); font-size: 14px; }
.topbar nav a:hover { color: var(--accent); text-decoration: none; }
.version { color: var(--muted); font-size: 12px; border: 1px solid var(--line);
           padding: 2px 8px; border-radius: 999px; }
main { max-width: 1280px; margin: 0 auto; padding: 34px 28px 64px; }
.footer { max-width: 1280px; margin: 0 auto; padding: 24px 28px 48px;
          border-top: 1px solid var(--line); color: var(--muted); font-size: 13px; }
.hero { padding: 32px 0 12px; }
.hero.compact h1 { margin-top: 0; }
.hero .lead { font-size: 17px; color: var(--muted); max-width: 900px; }
.eyebrow { text-transform: uppercase; letter-spacing: .09em; font-size: 11px;
           font-weight: 650; color: var(--accent); margin: 0 0 6px; }
.hero-actions { display: flex; flex-wrap: wrap; gap: 12px; margin-top: 22px; }
.button { display: inline-block; padding: 10px 17px; border-radius: 8px;
          border: 1px solid var(--line); background: var(--surface); color: var(--ink);
          font-weight: 550; }
.button.primary { background: var(--accent); border-color: var(--accent); color: #fff; }
.button:hover { text-decoration: none; transform: translateY(-1px); }
.grid { display: grid; gap: 16px; }
.grid.two { grid-template-columns: repeat(2, minmax(0, 1fr)); }
.grid.three { grid-template-columns: repeat(3, minmax(0, 1fr)); }
.card { display: block; background: var(--surface); border: 1px solid var(--line);
        border-radius: var(--radius); padding: 20px; color: var(--ink); }
.card:hover { border-color: var(--accent); text-decoration: none; box-shadow: 0 4px 18px rgba(11,95,255,.08); }
.card h2, .card h3 { margin: .2em 0 .4em; }
.card p { color: var(--muted); font-size: 14px; }
.card-count { font-size: 11px; letter-spacing: .06em; text-transform: uppercase;
              color: var(--accent); font-weight: 700; }
.feature { padding: 26px; }
.band { background: var(--surface); border: 1px solid var(--line); border-radius: var(--radius);
        padding: 22px 24px; margin: 22px 0; }
.columns { display: grid; grid-template-columns: 1fr 1.35fr; gap: 34px; margin-top: 26px; }
.toc { columns: 2; column-gap: 30px; font-size: 14px; }
.toc li { break-inside: avoid; }
.ns-list { columns: 2; font-size: 14px; }
.section-head { display: flex; align-items: flex-end; justify-content: space-between;
                gap: 18px; flex-wrap: wrap; }
.section-head h2 { margin-top: 0; }
.search { border: 1px solid var(--line); background: #fff; border-radius: 8px;
          padding: 9px 12px; min-width: 280px; font: inherit; }
.search:focus { outline: 2px solid var(--accent-soft); border-color: var(--accent); }
.methods td:first-child { white-space: nowrap; }
.badge { display: inline-block; font-size: 11px; font-weight: 650; padding: 2px 8px;
         border-radius: 999px; border: 1px solid var(--line); color: var(--muted);
         background: #f6f8fb; white-space: nowrap; }
.badge.operator { color: #9a3412; background: #fff1e8; border-color: #f5c9ad; }
.badge.async { color: #075985; background: #e8f6ff; border-color: #bae6fd; }
.badge.stream { color: #065f46; background: #e9fbf4; border-color: #b7ead8; }
.badge.sync { color: #475569; }
.manual-layout, .docs-layout { display: grid; grid-template-columns: 270px minmax(0, 1fr); gap: 36px; }
.sidebar { position: sticky; top: 82px; align-self: start; max-height: calc(100vh - 100px);
           overflow: auto; padding-right: 8px; }
.sidebar ol { padding-left: 1.2em; font-size: 13px; }
.manual-toc li { margin: .35em 0; }
.ns-nav { display: flex; flex-direction: column; gap: 2px; margin-top: 10px; }
.ns-nav a { padding: 6px 9px; border-radius: 6px; color: var(--muted); font-size: 13px;
            display: flex; justify-content: space-between; gap: 8px; }
.ns-nav a span { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.ns-nav a:hover, .ns-nav a.current { background: var(--accent-soft); color: var(--accent); text-decoration: none; }
.ns-nav code { background: none; padding: 0; }
.content { min-width: 0; }
.breadcrumb { font-size: 13px; color: var(--muted); margin: 0; }
.manual-section { padding-top: 8px; scroll-margin-top: 80px; }
.manual h2 { padding-top: 18px; border-top: 1px solid var(--line); }
.page-toc { margin: 18px 0 28px; background: var(--surface); border: 1px solid var(--line);
            border-radius: var(--radius); padding: 12px 18px; }
.page-toc summary { cursor: pointer; font-weight: 600; }
.page-toc ol { columns: 3; column-gap: 24px; font-size: 13px; }
.method { background: var(--surface); border: 1px solid var(--line); border-radius: var(--radius);
          padding: 24px 26px; margin: 26px 0; scroll-margin-top: 78px; }
.method-head { display: flex; align-items: flex-start; justify-content: space-between;
               gap: 16px; flex-wrap: wrap; }
.method-head h2 { margin: 0; font-size: 21px; }
.method-head h2 code { background: none; padding: 0; font-size: 20px; }
.method .anchor { color: #b8c2cf; font-weight: 400; }
.method .anchor:hover { color: var(--accent); text-decoration: none; }
.badges { display: flex; gap: 6px; flex-wrap: wrap; }
.facts { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 10px;
         margin: 14px 0; }
.facts div { border: 1px solid var(--line); border-radius: 8px; padding: 8px 11px; }
.facts dt { font-size: 11px; color: var(--muted); text-transform: uppercase;
            letter-spacing: .05em; }
.facts dd { margin: 3px 0 0; font-size: 13px; }
.params td:nth-child(4) code { white-space: pre-wrap; word-break: break-word; }
.callout { border-left: 4px solid var(--note); background: var(--note-bg);
           padding: 11px 15px; border-radius: 0 8px 8px 0; margin: 14px 0; font-size: 14px; }
.callout.warn { border-color: var(--warn); background: var(--warn-bg); color: #5b3400; }
.example { border: 1px solid var(--line); border-radius: var(--radius); overflow: hidden;
           margin: 12px 0; }
.example-head { display: flex; align-items: center; justify-content: space-between;
                padding: 7px 13px; background: #f0f3f7; border-bottom: 1px solid var(--line);
                font-size: 12px; font-weight: 650; }
.copy { border: 1px solid var(--line); background: #fff; border-radius: 6px;
        padding: 2px 9px; font: inherit; font-size: 11px; cursor: pointer; color: var(--muted); }
.copy:hover { color: var(--accent); border-color: var(--accent); }
.pager { display: flex; justify-content: space-between; margin-top: 36px; padding-top: 18px;
         border-top: 1px solid var(--line); }
.muted { color: var(--muted); font-size: 13px; }
.checklist { list-style: none; padding-left: 0; }
.checklist li { padding-left: 1.7em; position: relative; margin: .55em 0; }
.checklist li::before { content: "☐"; position: absolute; left: 0; color: var(--accent); }
@media (max-width: 980px) {
  .manual-layout, .docs-layout { grid-template-columns: 1fr; }
  .sidebar { position: static; max-height: none; }
  .ns-nav { flex-direction: row; flex-wrap: wrap; }
  .grid.two, .grid.three { grid-template-columns: 1fr; }
  .columns { grid-template-columns: 1fr; }
  .page-toc ol { columns: 1; }
  .facts { grid-template-columns: 1fr; }
}
@media (max-width: 640px) {
  main { padding: 22px 16px 44px; }
  .topbar { padding: 0 14px; gap: 12px; }
  .topbar nav { gap: 10px; font-size: 13px; }
  .version { display: none; }
  .method { padding: 18px 16px; }
  .toc, .ns-list { columns: 1; }
}
"""

JS = """\
(function () {
  document.querySelectorAll("[data-copy]").forEach(function (button) {
    button.addEventListener("click", function () {
      var code = button.closest(".example").querySelector("code");
      if (!code) return;
      var text = code.textContent;
      var done = function () {
        button.textContent = "已复制";
        setTimeout(function () { button.textContent = "复制"; }, 1400);
      };
      if (navigator.clipboard && navigator.clipboard.writeText) {
        navigator.clipboard.writeText(text).then(done, function () {});
      } else {
        var area = document.createElement("textarea");
        area.value = text; document.body.appendChild(area); area.select();
        try { document.execCommand("copy"); done(); } catch (e) {}
        document.body.removeChild(area);
      }
    });
  });

  document.querySelectorAll("input[data-search]").forEach(function (input) {
    var body = document.getElementById(input.dataset.search);
    if (!body) return;
    input.addEventListener("input", function () {
      var needle = input.value.trim().toLowerCase();
      body.querySelectorAll("tr[data-search-text]").forEach(function (row) {
        row.hidden = needle !== "" && row.dataset.searchText.indexOf(needle) === -1;
      });
    });
  });

  if ("IntersectionObserver" in window) {
    var links = Array.prototype.slice.call(
      document.querySelectorAll(".manual-toc a[href^='#']"));
    var byId = {};
    links.forEach(function (link) {
      byId[decodeURIComponent(link.getAttribute("href").slice(1))] = link;
    });
    var observer = new IntersectionObserver(function (entries) {
      entries.forEach(function (entry) {
        if (!entry.isIntersecting) return;
        links.forEach(function (link) { link.classList.remove("active"); });
        var link = byId[entry.target.id];
        if (link) { link.classList.add("active"); }
      });
    }, { rootMargin: "-20% 0px -70% 0px" });
    document.querySelectorAll(".manual-section").forEach(function (section) {
      observer.observe(section);
    });
  }
})();
"""


# ------------------------------------------------------------------------- validation
class Links(HTMLParser):
    def __init__(self):
        super().__init__()
        self.hrefs = []
        self.ids = set()

    def handle_starttag(self, tag, attrs):
        attributes = dict(attrs)
        if "id" in attributes:
            self.ids.add(attributes["id"])
        if tag == "a" and "href" in attributes:
            self.hrefs.append(attributes["href"])


def validate_site(out: Path = DEFAULT_OUT) -> dict:
    """Check coverage and every internal link/fragment. Raises on failure."""
    out = Path(out).resolve()
    pages = sorted(out.rglob("*.html"))
    if not pages:
        raise SystemExit("no HTML generated in %s" % out)
    parsed = {}
    for path in pages:
        parser = Links()
        parser.feed(path.read_text(encoding="utf-8"))
        parsed[path.resolve()] = parser

    missing = []
    for path, parser in parsed.items():
        for href in parser.hrefs:
            if href.startswith(("http://", "https://", "mailto:", "javascript:")) or href == "":
                continue
            target, _, fragment = href.partition("#")
            if target:
                destination = (path.parent / target).resolve()
                if not destination.is_file():
                    missing.append("%s -> %s (file)" % (path.relative_to(out), href))
                    continue
            else:
                destination = path
            if fragment:
                other = parsed.get(destination.resolve())
                if other is None:
                    if destination.suffix == ".html":
                        missing.append("%s -> %s (unparsed)" % (path.relative_to(out), href))
                    continue
                if fragment not in other.ids:
                    missing.append("%s -> %s (fragment)" % (path.relative_to(out), href))
    if missing:
        raise SystemExit("broken links:\n  " + "\n  ".join(missing))

    methods = set(METHOD_INDEX)
    generated_examples = 0
    anchored = set()
    for path, parser in parsed.items():
        if path.parent.name == "sdk" and path.name != "index.html":
            anchored.update(name for name in parser.ids if name.startswith("method-"))
            text = path.read_text(encoding="utf-8")
            generated_examples += text.count('class="example"')
            for language in LANGUAGES:
                if '<span>%s</span>' % language not in text:
                    if any(namespace_of(m) == path.stem for m in methods):
                        raise SystemExit("%s has no %s examples" % (path.name, language))
    expected = {"method-" + method for method in methods}
    if anchored != expected:
        raise SystemExit("method page anchors differ: missing=%r extra=%r"
                         % (sorted(expected - anchored)[:5], sorted(anchored - expected)[:5]))
    if generated_examples != len(methods) * len(LANGUAGES):
        raise SystemExit("expected %d examples, found %d"
                         % (len(methods) * len(LANGUAGES), generated_examples))
    return {"pages": len(pages), "methods": len(methods),
            "examples": generated_examples, "links": sum(len(p.hrefs) for p in parsed.values())}


def build_site(out: Path = DEFAULT_OUT) -> dict:
    out = Path(out)
    (out / "sdk").mkdir(parents=True, exist_ok=True)
    (out / "assets").mkdir(parents=True, exist_ok=True)

    catalog = set(METHOD_INDEX)
    described = set(content.DESCRIPTIONS)
    if catalog != described:
        raise SystemExit(
            "descriptions and catalog differ: missing=%r extra=%r"
            % (sorted(catalog - described)[:10], sorted(described - catalog)[:10]))
    namespaces = {namespace_of(method) for method in catalog}
    ordered = [ns for ns in content.NAMESPACE_ORDER if ns in namespaces]
    if set(ordered) != namespaces:
        raise SystemExit("namespace order covers %r, catalog has %r"
                         % (set(ordered), namespaces))
    for ns in ordered:
        if ns not in content.NAMESPACE_META:
            raise SystemExit("no namespace metadata for " + ns)

    # Force every example to be constructed (and validated) before writing any page.
    for method in METHOD_INDEX:
        example_params(method)

    (out / "assets" / "style.css").write_text(CSS, encoding="utf-8")
    (out / "assets" / "docs.js").write_text(JS, encoding="utf-8")
    (out / "index.html").write_text(index_page(), encoding="utf-8")
    (out / "deployment.html").write_text(deployment_page(), encoding="utf-8")
    (out / "sdk" / "index.html").write_text(sdk_index_page(), encoding="utf-8")
    for ns in ordered:
        (out / "sdk" / (ns + ".html")).write_text(namespace_page(ns), encoding="utf-8")
    return validate_site(out)


def main():
    result = build_site()
    print("AIOS docs site: %(pages)d pages, %(methods)d methods, "
          "%(examples)d examples, %(links)d links" % result)
    print("open %s" % (DEFAULT_OUT / "index.html"))


if __name__ == "__main__":
    main()
