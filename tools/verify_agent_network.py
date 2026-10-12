"""End-to-end: agent wired with builtin network tools actually fetches live data.

Spins up an in-process Core (fixture backend), installs chat_demo with network
grants, configures a "weather" network service backed by a local fake wttr.in,
then runs the agent and asserts it queried the network service instead of
answering from training knowledge.
"""
import http.server
import json
import shutil
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from aios.interface.cli import write_secret  # noqa: E402
from aios.control.core import Core  # noqa: E402
from aios.models import FixtureBackend  # noqa: E402
from aios.sdk.client import Client  # noqa: E402
from aios.interface.http import Server  # noqa: E402

PY = str(ROOT / ".venv" / "Scripts" / "python.exe") if (ROOT / ".venv" / "Scripts" / "python.exe").exists() else sys.executable


class WeatherAgentBackend(FixtureBackend):
    """Scripted tool-calling backend: fetch status, then weather, then answer."""

    def agent_step(self, messages, tools, max_tokens, timeout):
        done = [m for m in messages if m["role"] == "tool"]
        # Agent registers functions in tool declaration order: status first, request second.
        status_fn = tools[0]["name"] if len(tools) >= 1 else "tool_0"
        request_fn = tools[1]["name"] if len(tools) >= 2 else "tool_1"
        if len(done) >= 2:
            weather = json.loads(done[-1]["content"])
            body = json.loads(weather["body"])
            current = body["current_condition"][0]
            area = body["nearest_area"][0]["areaName"][0]["value"]
            return {"text": f"Live weather in {area}: {current['temp_C']}C, {current['weatherDesc'][0]['value']}",
                    "tool_calls": [], "simulated": True}
        if len(done) == 1:
            return {"text": "", "tool_calls": [{"id": "call-2", "name": request_fn,
                    "arguments": {"service": "weather", "path": "Chengdu?format=j1"}}], "simulated": True}
        return {"text": "", "tool_calls": [{"id": "call-1", "name": status_fn, "arguments": {}}], "simulated": True}


class Weather(http.server.BaseHTTPRequestHandler):
    hits = []

    def do_GET(self):
        Weather.hits.append(self.path)
        body = json.dumps({"current_condition": [{"temp_C": "27", "weatherDesc": [{"value": "Sunny"}]}],
                           "nearest_area": [{"areaName": [{"value": "Chengdu"}]}]}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def main():
    weather = http.server.HTTPServer(("127.0.0.1", 0), Weather)
    threading.Thread(target=weather.serve_forever, daemon=True).start()

    home = Path(tempfile.mkdtemp(prefix="aios-agent-net-"))
    admin_token = "verify-agent-network-admin-token-0123456789"
    write_secret(home / "admin.token", admin_token)
    core = Core(home / "core.db", admin_token)
    core.runtime.backend = WeatherAgentBackend()
    server = Server(("127.0.0.1", 0), core)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    endpoint = f"http://127.0.0.1:{server.server_port}"
    try:
        admin = Client(endpoint, admin_token, timeout=30)
        admin.call("admin.network.configure", {"service": "weather",
                   "config": {"base_url": f"http://127.0.0.1:{weather.server_port}"}})

        token_file = home / "chat-demo.token"
        subprocess.run([PY, "-m", "aios", "--home", str(home), "--endpoint", endpoint,
                        "install", str(ROOT / "examples" / "chat_demo" / "manifest.json"),
                        "--grant-requested", "--credential-out", str(token_file)],
                       cwd=ROOT, check=True, capture_output=True)
        app = Client(endpoint, token_file.read_text().strip(), timeout=60)
        if app.call("app.self")["state"] != "foreground":
            app.call("app.transition", {"state": "foreground"})

        sys.path.insert(0, str(ROOT / "examples" / "chat_demo"))
        import main as demo

        agent_id = demo.ensure_agent(app)
        print("agent_id:", agent_id)
        result = demo.ask_agent(app, agent_id, "What's the live weather in Chengdu right now?", None, 512, 30000)
        text = result.get("text", "")
        print("agent final text:", text)
        print("weather service hits:", Weather.hits)
        assert Weather.hits, "agent never used the network service"
        assert "27" in text or "Sunny" in text, f"live data not in answer: {text!r}"
        print("AGENT_NETWORK_OK")
    finally:
        server.shutdown()
        server.server_close()
        core.close()
        weather.server_close()
        shutil.rmtree(home, ignore_errors=True)


if __name__ == "__main__":
    main()
