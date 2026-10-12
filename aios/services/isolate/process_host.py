"""Development process guardian: EOF on the parent's pipe reaps the application tree."""
import os
import signal
import subprocess
import sys
import threading


def main():
    child = subprocess.Popen(sys.argv[1:], stdin=subprocess.DEVNULL, start_new_session=os.name != "nt")
    stopping = threading.Event()

    def parent_pipe():
        try:
            # Raw descriptor avoids holding BufferedReader's lock during interpreter exit.
            os.read(sys.stdin.fileno(), 1)
        finally:
            stopping.set()

    threading.Thread(target=parent_pipe, daemon=True).start()
    signal.signal(signal.SIGTERM, lambda *_: stopping.set())
    signal.signal(signal.SIGINT, lambda *_: stopping.set())
    try:
        while not stopping.wait(0.1):
            if child.poll() is not None:
                return child.returncode
    finally:
        if child.poll() is None:
            if os.name == "nt":
                subprocess.run(["taskkill", "/PID", str(child.pid), "/T", "/F"], capture_output=True, timeout=10)
            else:
                os.killpg(child.pid, signal.SIGTERM)
            try:
                child.wait(timeout=2)
            except subprocess.TimeoutExpired:
                if os.name != "nt":
                    os.killpg(child.pid, signal.SIGKILL)
                else:
                    child.kill()
                child.wait(timeout=5)
    return child.returncode or 0


if __name__ == "__main__":
    raise SystemExit(main())
