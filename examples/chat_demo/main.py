"""Interactive chat demo: user input -> AIOS response.

Run from repository root (Core must be running):
  python -m examples.chat_demo.main --token-file .aios/chat-demo.token
  python -m examples.chat_demo.main --token-file .aios/chat-demo.token --no-session
  python -m examples.chat_demo.main --token-file .aios/chat-demo.token --agent
Commands inside the REPL: /new (new session), /quit (exit).

--agent mode routes every question through an agent wired with the built-in
network tools (builtin.network.status / builtin.network.request) and the
`air.quality` Workflow, so the model can actually fetch online data (weather,
PM2.5/AQI) instead of relying on training knowledge. Without --agent the demo issues
plain ai.generate calls, which never attach tools. Services are configured by an
administrator, and the air-quality DAG is a plain declarative file:
  python -m aios --home .aios call admin.network.configure --params-file examples/chat_demo/network-service-wttr.json
  python -m aios --home .aios call admin.network.configure --params-file examples/chat_demo/network-service-geocoding.json
  python -m aios --home .aios call admin.network.configure --params-file examples/chat_demo/network-service-air-quality.json
The last two feed examples/chat_demo/workflow-air-quality.json, a DAG of two
builtin.network.request nodes: the first resolves a place name to coordinates, the
second reads its air quality, and the path of the second is built from the first's
result. Changing provider means editing those JSON files, never the platform.

Terminology (contracts/00-glossary.md): the DAG above is a **Workflow** (orchestration),
not a Skill. A Skill is the method layer - prompt that teaches how to judge and handle.
"""
import argparse
import json
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[2]
try:  # allow `python examples/<name>/main.py` from any working directory
    import aios  # noqa: F401
except ModuleNotFoundError:  # pragma: no cover - convenience path
    sys.path.insert(0, str(_ROOT))
from aios.sdk.client import Client
from aios.infra.errors import AiosError

for _stream in (sys.stdout, sys.stderr):  # model output may contain emoji / CJK
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

AGENT_NAME = "chat-demo-agent"
# The persona lives in a prompt document, not in this file: see contracts/07-prompt-documents.md
# and examples/prompts/in-car/system.md. Install it with:
#   python -m aios --home .aios call admin.network.configure --params-file examples/chat_demo/network-service-wttr.json
#   python -m aios --home .aios call admin.network.configure --params-file examples/chat_demo/network-service-geocoding.json
#   python -m aios --home .aios call admin.network.configure --params-file examples/chat_demo/network-service-air-quality.json
#   (copy examples/prompts/in-car/system.md into <home>/prompts/, or set AIOS_PROMPT_ROOT)
# The air-quality DAG is declarative: see ensure_workflow() below and
# workflow-air-quality.json. It is a Workflow (orchestration), not a Skill (method layer).
WORKFLOW_DEFINITION = Path(__file__).resolve().parent / "workflow-air-quality.json"
AGENT_DEFINITION = {
    "description": "In-car chat assistant that can query online data through built-in network tools",
    "system_md": "in-car/system.md",
    "tools": ["builtin.network.status", "builtin.network.request"],
    "workflows": [],
    "model_profile": "generation",
    "max_steps": 8,
}


def agent_version(workflows):
    """Version the asset by its own definition, so editing instructions re-registers.

    Platform assets are immutable per (name, version): re-registering the same version with
    different content is rejected, and an unchanged name would otherwise keep serving the
    stale instructions forever. The patch component must be decimal, since the platform
    requires a strict `N.N.N` semantic version.

    `workflows` is a parameter rather than a field of AGENT_DEFINITION because a Workflow is
    addressed by its asset id, which is only known after registration - and the version has
    to change when that id does, so the agent is re-registered too.
    """
    import hashlib
    definition = dict(AGENT_DEFINITION, workflows=list(workflows))
    digest = hashlib.sha256(json.dumps(definition, sort_keys=True,
                                       ensure_ascii=False).encode()).hexdigest()
    return "1.0.%d" % (int(digest[:15], 16) % 1000000000)


def ensure_foreground(client):
    if client.call("app.self")["state"] != "foreground":
        client.call("app.transition", {"state": "foreground"})


def new_session(client):
    session = client.session(seat="driver", device="chat-demo")
    return session["id"]


def ensure_agent(client, workflows):
    """Register the agent under a version derived from its definition.

    Asset versions are immutable, so keying the version on the definition means editing
    AGENT_DEFINITION takes effect on the next run instead of silently reusing the old one.
    """
    version = agent_version(workflows)
    for item in client.agents.list():
        if item.get("name") == AGENT_NAME and item.get("version") == version:
            return item["id"]
    return client.agents.register(AGENT_NAME, dict(AGENT_DEFINITION, workflows=list(workflows)),
                                  version=version)["id"]


def ensure_workflow(client):
    """Register the air-quality Workflow from its declarative definition file.

    The DAG is two `builtin.network.request` nodes chained with $ref: the path of the second
    node is built from the first node's result. Nothing here knows any provider's API - the
    two endpoints and their query shapes live in the service configs an administrator
    registers, which is why air quality needs no platform change at all.

    It is a Workflow (orchestration), not a Skill (method layer): see
    contracts/00-glossary.md.
    """
    document = json.loads(WORKFLOW_DEFINITION.read_text(encoding="utf-8"))
    name, definition = document["name"], document["definition"]
    version = document.get("version", "1.0.0")
    for item in _WORKFLOW_LIST(client):
        if item.get("name") == name and item.get("version") == version:
            return item["id"]
    return client.call("workflow.register", {"name": name, "version": version,
                                             "definition": definition})["id"]


def _WORKFLOW_LIST(client):
    try:
        return client.call("workflow.list")
    except AiosError:
        # No workflow.read grant: the agent can still run the workflow, it just cannot
        # enumerate the catalogue, so registration proceeds blind.
        return []


def ask(client, prompt, session_id, max_tokens, timeout_ms):
    params = {"max_tokens": max_tokens, "timeout_ms": timeout_ms}
    if session_id:
        params["session_id"] = session_id
    task = client.generate(prompt, **params)
    result = client.wait(task["id"], timeout=max(65, timeout_ms // 1000 + 30))
    if result["state"] != "succeeded":
        raise AiosError("TASK_FAILED", f"task {result['state']}: {result.get('error')}")
    return result["result"]


def ask_agent(client, agent_id, prompt, session_id, max_tokens, timeout_ms):
    options = {"max_tokens": max_tokens, "timeout_ms": timeout_ms}
    if session_id:
        options["session_id"] = session_id
    run = client.agents.run(agent_id, prompt, **options)
    result = run.result(timeout=max(65, timeout_ms // 1000 + 30))
    report_tool_usage(run, result)
    return result


def report_tool_usage(run, result):
    """Surface whether the agent actually used its network tools."""
    used, ignored = [], None
    try:
        for event in run.events(timeout=2):
            if event["type"] == "tool.finished":
                used.append(event["data"].get("tool_id"))
            elif event["type"] == "agent.tools_ignored":
                ignored = event["data"]
    except TimeoutError:
        pass
    if used:
        print(f"      [tools] {', '.join(used)}")
    elif ignored:
        offered = ", ".join(ignored.get("tools_offered", []))
        print(f"      [tools] none used; offered {offered}")
        print(f"      [tools] the model answered without calling tools - check endpoint tool-calling support:")
        print(f"              python tools/verify_model_tools.py")
    else:
        print("      [tools] no tool activity recorded")


def main():
    parser = argparse.ArgumentParser(description="AIOS interactive chat demo")
    parser.add_argument("--endpoint", default="http://127.0.0.1:8765")
    parser.add_argument("--token-file", type=Path, required=True)
    parser.add_argument("--max-tokens", type=int, default=512,
                        help="reasoning models need headroom; raise if answers come back empty")
    parser.add_argument("--timeout-ms", type=int, default=30000)
    parser.add_argument("--no-session", action="store_true", help="stateless single-turn mode")
    parser.add_argument("--agent", action="store_true",
                        help="route questions through an agent with built-in network tools (live data)")
    args = parser.parse_args()

    client = Client(args.endpoint, args.token_file.read_text().strip(), timeout=max(10, args.timeout_ms // 1000 + 30))
    ensure_foreground(client)

    agent_id = None
    workflows = []
    if args.agent:
        # The Workflow is registered first: the agent references it by asset id, which only
        # exists after registration, and the agent version depends on that id.
        try:
            workflows = [ensure_workflow(client)]
        except AiosError as error:
            # Grants live on the installed application, not in examples/chat_demo/manifest.json,
            # so a manifest that gained permissions needs a reinstall to take effect. The demo
            # must not widen its own authority, so it says so and carries on degraded.
            print(f"      [workflow] 空气质量 Workflow 未就绪：{error.message}")
            print("             这个安装的授权早于 manifest 的更新，需重装后才可获得 "
                  "workflow.register / workflow.read：")
            print("             python -m aios --home .aios install examples/chat_demo/manifest.json "
                  "--grant-requested --credential-out .aios/chat-demo.token")
            print("             （重装会轮换该 token 文件；旧 token 随即失效）")
        agent_id = ensure_agent(client, workflows)

    info = client.call("system.info")
    support = client.call("system.support")
    profiles = support.get("model_profiles", {})
    generation = (profiles.get("categories") or {}).get("generation") or {}
    model_label = generation.get("model") or info.get("backend")
    backend_label = generation.get("backend", info.get("backend"))
    print(f"AIOS chat demo | model={model_label} backend={backend_label} "
          f"simulated={info.get('backend') == 'fixture' and not generation} "
          f"mode={'agent+network' if args.agent else 'plain'} "
          f"session={'off' if args.no_session else 'on'} | /new /quit")
    if generation.get("profile") and profiles.get("boot_backend") == "fixture":
        print(f"      [model] 分类 generation -> profile={generation['profile']}（boot backend 为 fixture）")

    services, hints = [], {}
    try:
        status = client.call("network.status", {})
        services = status.get("services", [])
        hints = status.get("service_hints", {}) or {}
    except AiosError:
        pass
    if args.agent:
        print(f"      [net] 可用网络服务：{services or '（无，agent 只能凭模型知识回答）'}")
        if workflows:
            print("      [workflow] air.quality 已注册（城市名 -> PM2.5 / AQI）")
        else:
            print("      [workflow] 空气质量 Workflow 未注册，模型只能凭知识回答空气质量问题")
    elif services:
        # ai.generate never attaches tools, so say so up front instead of letting the model
        # claim it "cannot access the internet" mid-conversation.
        print(f"      [net] 当前 plain 模式不挂载任何工具；可用网络服务：{services}")
        print("           问实时数据（天气/行情等）请加 --agent 重启，否则模型只能凭训练知识回答。")

    session_id = None
    if not args.no_session:
        session_id = new_session(client)

    while True:
        try:
            prompt = input("you> ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            break
        if not prompt:
            continue
        if prompt in ("/quit", "/exit"):
            break
        if prompt == "/new":
            if args.no_session:
                print("(stateless mode, nothing to reset)")
                continue
            if session_id:
                client.call("session.close", {"session_id": session_id})
            session_id = new_session(client)
            print(f"(new session {session_id})")
            continue
        try:
            if args.agent:
                result = ask_agent(client, agent_id, prompt, session_id, args.max_tokens, args.timeout_ms)
            else:
                result = ask(client, prompt, session_id, args.max_tokens, args.timeout_ms)
        except (AiosError, TimeoutError) as exc:
            message = exc.message if isinstance(exc, AiosError) else str(exc)
            print(f"aios> [error] {message}")
            if isinstance(exc, AiosError) and "NETWORK_ERROR" in (message or ""):
                print("      [net] 服务返回了非 2xx。常见原因：模型猜的 path 与该服务的真实 API 不匹配。")
                print(f"           本应用可用的服务：{services or '（无）'}")
                for name, hint in (hints or {}).items():
                    print(f"           {name} 的 path 约定：{hint}")
                if not hints:
                    print("           该服务未配置 path_hint，模型只能靠猜；用 admin.network.configure 补一个。")
            continue
        text = (result.get("text") or "").strip()
        marker = "simulated" if result.get("simulated") else "real"
        if result.get("degraded"):
            # The loop stopped early rather than answering. Say so, and say why: an empty
            # "succeeded" result is indistinguishable from a model that had nothing to say.
            print(f"aios> [{result.get('model')} {marker}] (no answer: {result.get('reason') or 'degraded'})")
            print("           这通常是 run 预算被之前的模型调用预约占满；")

            print("           调低 --max-tokens（例如 512），或调高清单里的 resources.ai.max_tokens。")
            continue
        print(f"aios> [{result.get('model')} {marker}] {text or '(empty response; try --max-tokens 1024)'}")

    if session_id:
        client.call("session.close", {"session_id": session_id})
    print("bye")


if __name__ == "__main__":
    main()
