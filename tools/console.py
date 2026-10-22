"""Local operator console for AIOS runtimes.

    # 1. a Core, with a vehicle adapter so applications can reach the foreground
    python -m aios --home .aios serve --simulate-vehicle --port 8765 \
        --models-config .aios/models.json

    # 2. the console, holding an *application* credential
    python -m tools.console --token-file .aios/chat-demo.token
    # then open http://127.0.0.1:8766

The credential must belong to an application, not to the administrator. The console reads
an application's runs, and an administrator credential resolves to no application at all:
`run.list` then fails with a bare `INTERNAL` - the Core cannot tell "this caller has no
app" from "this call went wrong", and the console is left showing nothing with no reason.
An application credential is also the one that matches what the operator is looking at: that
app's runs, that app's sessions.

The application must be in the foreground to answer at all; a stopped application answers
`INVALID_STATE`, which is the platform refusing to serve an app it has not brought up.

Why this is a separate server rather than pages served by `aios serve`:

  * the Core binds to loopback only and exposes three routes (`/healthz`, `/v1/rpc`,
    `/v1/packages`), so it cannot serve an asset;
  * `contracts/02` forbids CORS, so a browser page may not call the Core cross-origin.

So the console is an origin of its own on :8766 and forwards `/rpc` to the Core from
here, holding the credential server-side. The browser never sees the token. That is the
same authority the operator already has by running the Core locally - it is a viewer, not
an escalation.

What it shows, and why each field is honest:

  * **runs** - root runs from `run.list`.
  * **tree** - `run.tree`, so sub-runs carry the label they were dispatched with
    (`node-read-1`, `call-2-0`) instead of a bare id.
  * **nodes** - a workflow's exact per-node state from `run.tree`. `skipped` and `pending`
    are genuinely different here: the engine records a skip and emits no event, so nothing
    outside the platform could tell them apart. The console does not guess.
  * **events** - `run.events`, the audit trail.
  * **session** - `session.get`, which carries the turns.
"""
import argparse
import json
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import urlsplit

# The page is a real file, not a Python string: CSS and JavaScript get an editor, syntax
# highlighting and no quote escaping. Kept next to this module so the console stays one
# command to run.
PAGE = (Path(__file__).resolve().parent / "console_assets" / "index.html").read_text(
    encoding="utf-8")


class Handler(BaseHTTPRequestHandler):
    endpoint = None
    token = None

    def _send(self, status, body, content_type):
        raw = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        # Compare the path only. Matching `self.path` exactly meant `/?run=...` - i.e. every
        # deep link - fell through to 404, so a bookmarked or shared run URL showed a blank
        # page. `urlsplit` also keeps a `?`-containing path from being mistaken for a file.
        path = urlsplit(self.path).path
        if path in ("/", "/index.html"):
            self._send(200, PAGE, "text/html; charset=utf-8")
        elif path == "/favicon.ico":
            # The page carries an inline SVG mark; answer with it rather than 404 so the
            # browser stops asking on every reload.
            self._send(200,
                       '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">'
                       '<rect width="32" height="32" rx="9" fill="#38bdf8"/>'
                       '<text x="16" y="22" font-family="sans-serif" font-size="15" '
                       'font-weight="700" text-anchor="middle" fill="#04121e">AI</text></svg>',
                       "image/svg+xml")
        else:
            self._send(404, "not found", "text/plain")

    def do_POST(self):
        if urlsplit(self.path).path != "/rpc":
            return self._send(404, "not found", "text/plain")
        length = int(self.headers.get("Content-Length") or 0)
        request = json.loads(self.rfile.read(length) or b"{}")
        body = json.dumps({"id": "console", "api_version": "1",
                           "method": request.get("method"),
                           "params": request.get("params", {})}).encode()
        upstream = urllib.request.Request(
            self.endpoint.rstrip("/") + "/v1/rpc", data=body,
            headers={"Content-Type": "application/json",
                     "Authorization": "Bearer " + self.token})
        try:
            with urllib.request.urlopen(upstream, timeout=30) as response:
                payload = json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as error:
            self._send(error.code, error.read().decode("utf-8", "replace"),
                       "application/json")
            return
        except Exception as error:  # noqa: BLE001 - the console must not die on one call
            self._send(502, json.dumps({"error": {"code": "UPSTREAM",
                                                   "message": str(error)}}),
                       "application/json")
            return
        self._send(200, json.dumps(payload, ensure_ascii=False), "application/json")

    def log_message(self, *args):
        pass


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--endpoint", default="http://127.0.0.1:8765")
    parser.add_argument("--token-file", type=Path, required=True,
                        help="application or administrator credential; never sent to the browser")
    parser.add_argument("--port", type=int, default=8766)
    args = parser.parse_args()

    Handler.endpoint = args.endpoint
    Handler.token = args.token_file.read_text(encoding="utf-8").strip()
    server = HTTPServer(("127.0.0.1", args.port), Handler)
    print("AIOS console on http://127.0.0.1:%d  (proxying %s)" % (args.port, args.endpoint))
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print()
    finally:
        server.server_close()


if __name__ == "__main__":
    main()