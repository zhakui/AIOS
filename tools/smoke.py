"""Real HTTP integration for reference apps and optional Java/native SDKs."""
import argparse
import os
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

from aios.interface.cli import write_secret
from aios.control.core import Core
from aios.interface.http import Server

ROOT = Path(__file__).resolve().parents[1]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--java", action="store_true")
    parser.add_argument("--native", action="store_true")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="aios-smoke-") as temp:
        home = Path(temp)
        admin_token = "smoke-only-administrator-token-not-for-production"
        write_secret(home / "admin.token", admin_token)
        core = Core(home / "core.db", admin_token, simulate_vehicle=True)
        server = Server(("127.0.0.1", 0), core)
        core.start()
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        endpoint = f"http://127.0.0.1:{server.server_port}"
        tokens = {}
        try:
            for name in ("energy", "manual", "voice"):
                token_file = home / (name + ".token")
                subprocess.run([sys.executable, "-m", "aios", "--home", str(home), "--endpoint", endpoint,
                                "install", str(ROOT / "examples" / name / "manifest.json"), "--grant-requested",
                                "--credential-out", str(token_file)], cwd=ROOT, check=True)
                tokens[name] = (token_file.read_text().strip(), token_file)
                subprocess.run([sys.executable, "-m", f"examples.{name}.main", "--endpoint", endpoint,
                                "--token-file", str(token_file)], cwd=ROOT, check=True)
            if args.java:
                classes = home / "java-classes"
                classes.mkdir()
                subprocess.run(["javac", "--release", "8", "-Xlint:all", "-d", str(classes),
                                str(ROOT / "sdk/android/library/src/main/java/io/aios/sdk/AiosClient.java"),
                                str(ROOT / "sdk/android/library/src/main/java/io/aios/sdk/PlatformServices.java"),
                                str(ROOT / "tools/JavaSmoke.java")], check=True)
                subprocess.run(["java", "-cp", str(classes), "JavaSmoke", endpoint, str(tokens["energy"][1])], check=True)
            if args.native:
                env = {**os.environ, "AIOS_ENDPOINT": endpoint, "AIOS_APP_TOKEN": tokens["energy"][0],
                       "AIOS_TOKEN_FILE": str(tokens["energy"][1]),
                       "PATH": str(ROOT / "target/release") + os.pathsep + os.environ.get("PATH", "")}
                # Wait for Java's asynchronous request before reusing the energy app quota.
                for _ in range(200):
                    with core.store.lock:
                        active = bool(core.runtime.active)
                    if not active:
                        break
                    threading.Event().wait(0.01)
                subprocess.run(["cargo", "run", "--release", "-p", "aios-sdk", "--example", "energy"], cwd=ROOT, env=env, check=True)
                exe = ".exe" if os.name == "nt" else ""
                subprocess.run([str(ROOT / "build/native/aios_energy_c") + exe], env=env, check=True)
                subprocess.run([str(ROOT / "build/native/aios_energy_cpp") + exe], env=env, check=True)
        finally:
            server.shutdown()
            thread.join()
            server.server_close()
            core.close()
    print("AIOS end-to-end smoke passed")


if __name__ == "__main__":
    main()
