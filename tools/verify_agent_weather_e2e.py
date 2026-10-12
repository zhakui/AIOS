"""End-to-end: agent + built-in network tools against a real model and a real weather service.

Starts a Core with the configured model backend, makes sure a 'weather' network
service exists, installs the chat_demo app with its network grants, then asks the
agent a live-weather question and reports which tools the model actually used.

  python tools/verify_agent_weather_e2e.py
  python tools/verify_agent_weather_e2e.py --home .aios --model-config .aios/models.json

Exit codes: 0 network tool used, 1 model answered without tools, 2 setup failure.
"""
import argparse
import json
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

for stream in (sys.stdout, sys.stderr):
    try:  # Windows consoles default to GBK and cannot render emoji/中文 output.
        stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from aios.infra.errors import AiosError  # noqa: E402
from aios.sdk.client import Client  # noqa: E402

PY = str(ROOT / ".venv" / "Scripts" / "python.exe")
if not Path(PY).is_file():
    PY = sys.executable


def wait_healthy(endpoint, seconds=30):
    deadline = time.time() + seconds
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(endpoint + "/healthz", timeout=1) as response:
                if json.loads(response.read())["status"] == "ok":
                    return True
        except Exception:
            time.sleep(0.3)
    return False


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--home", default=str(ROOT / ".aios"))
    parser.add_argument("--models-config", default=str(ROOT / ".aios" / "models.json"))
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--question", default="成都今天的天气怎么样？请用网络工具查询实时数据。")
    args = parser.parse_args()
    home = Path(args.home)

    if not (home / "admin.token").is_file():
        subprocess.run([PY, "-m", "aios", "--home", str(home), "init"], cwd=ROOT, check=True, capture_output=True)
    else:
        print("home           : reusing existing state at", home)
    endpoint = f"http://127.0.0.1:{args.port}"
    log_path = home / "verify-agent-weather.log"
    log = log_path.open("w", encoding="utf-8", errors="replace")
    core = subprocess.Popen([PY, "-m", "aios", "--home", str(home), "serve", "--port", str(args.port),
                             "--models-config", args.models_config],
                            cwd=ROOT, stdout=log, stderr=subprocess.STDOUT)
    try:
        if not wait_healthy(endpoint):
            print("SETUP FAILED: core did not become healthy (is port %s already in use?)" % args.port)
            return 2
        admin = Client(endpoint, (home / "admin.token").read_text(encoding="utf-8").strip(), timeout=60)
        print("model backend :", admin.call("system.info")["backend"])

        # 1) weather network service
        admin.call("admin.network.configure", {"service": "weather", "config": {"base_url": "https://wttr.in"}})
        print("network service: weather -> https://wttr.in")

        # 2) reinstall chat_demo so the network grants are present
        try:
            admin.call("admin.apps.uninstall", {"app_id": "com.example.chatdemo"})
            print("reinstall      : removed previous chatdemo installation")
        except AiosError as error:
            if error.code != "NOT_FOUND":
                raise
        token_file = home / "chat-demo.token"
        if token_file.exists():
            # The CLI refuses to overwrite an existing credential file.
            token_file.unlink()
        subprocess.run([PY, "-m", "aios", "--home", str(home), "--endpoint", endpoint,
                        "install", str(ROOT / "examples" / "chat_demo" / "manifest.json"),
                        "--grant-requested", "--credential-out", str(token_file)],
                       cwd=ROOT, check=True, capture_output=True)
        app = Client(endpoint, token_file.read_text(encoding="utf-8").strip(), timeout=120)
        if app.call("app.self")["state"] != "foreground":
            app.call("app.transition", {"state": "foreground"})

        tools = sorted(t["id"] for t in app.call("tool.list") if t["id"].startswith("builtin.network"))
        print("visible tools  :", tools)
        assert "builtin.network.request" in tools, "network tools are not visible to the app"

        # 3) ask through an agent wired with the network tools
        sys.path.insert(0, str(ROOT / "examples" / "chat_demo"))
        import main as demo
        agent_id = demo.ensure_agent(app)
        print("agent          :", agent_id)
        run = app.agents.run(agent_id, args.question, max_tokens=1024, timeout_ms=60000)
        result = run.result(timeout=240)

        used, ignored = [], None
        for event in run.events(timeout=5):
            if event["type"] == "tool.finished":
                used.append(event["data"].get("tool_id"))
            elif event["type"] == "agent.tools_ignored":
                ignored = event["data"]
        print("tools used     :", used or "NONE")
        print("answer         :", (result.get("text") or "")[:400].replace("\n", " "))
        if used:
            print("AGENT_NETWORK_E2E_OK")
            return 0
        if ignored:
            print("MODEL IGNORED TOOLS; offered:", ignored.get("tools_offered"))
            print("hint           :", ignored.get("hint"))
        return 1
    except AiosError as error:
        print("RUN FAILED     :", error.code, "-", error.message)
        print("core log       :", log_path)
        return 2
    finally:
        log.close()
        core.terminate()
        try:
            core.wait(timeout=10)
        except subprocess.TimeoutExpired:
            core.kill()


if __name__ == "__main__":
    raise SystemExit(main())
