import json
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import os
from pathlib import Path

from ..infra.errors import AiosError
from ..infra.states import TERMINAL
from ..infra.egress import open_request


class Client:
    def __init__(self, endpoint, token, timeout=10):
        url = urllib.parse.urlsplit(endpoint)
        if url.scheme not in ("http", "https") or not url.hostname or url.username or url.password:
            raise ValueError("endpoint must be an HTTP(S) URL without credentials")
        self.endpoint = endpoint.rstrip("/") + "/v1/rpc"
        self.token = token
        self.timeout = timeout
        from .facades import attach_services
        attach_services(self)

    @classmethod
    def from_env(cls):
        credential = os.environ.get("AIOS_TOKEN_FILE")
        if not credential and os.environ.get("CREDENTIALS_DIRECTORY"):
            credential = str(Path(os.environ["CREDENTIALS_DIRECTORY"]) / "app.token")
        if not credential:
            raise ValueError("AIOS_TOKEN_FILE or systemd CREDENTIALS_DIRECTORY required")
        return cls(os.environ.get("AIOS_ENDPOINT", "http://127.0.0.1:8765"), Path(credential).read_text(encoding="utf-8").strip())

    def deploy(self, package, grants=None, grant_requested=False, user_id="driver"):
        query = [("user", user_id)] + [("grant", g) for g in grants or []]
        if grant_requested:
            query.append(("grant_requested", "1"))
        request = urllib.request.Request(self.endpoint.removesuffix("/v1/rpc") + "/v1/packages?" + urllib.parse.urlencode(query),
                    data=package, headers={"Authorization": "Bearer " + self.token, "Content-Type": "application/octet-stream"})
        try:
            response = open_request(request, self.timeout)
        except urllib.error.HTTPError as error:
            response = error
        with response:
            result = json.loads(response.read(1048576))
        if "error" in result:
            error = result["error"]
            raise AiosError(error["code"], error.get("message", "deployment failed"))
        return result["result"]

    def session(self, seat="driver", device="console"):
        return self.call("session.create", {"seat": seat, "device": device})

    def workflow(self, definition, inputs=None, idempotency_key=None):
        """Run an inline DAG. Observed through `run.*`, like every other run."""
        return self.call("workflow.run", {"definition": definition, "input": inputs or {},
                        "idempotency_key": idempotency_key or uuid.uuid4().hex})

    def call(self, method, params=None):
        request_id = uuid.uuid4().hex
        body = json.dumps({"id": request_id, "api_version": "1", "method": method,
                           "params": params or {}}, allow_nan=False).encode()
        request = urllib.request.Request(self.endpoint, data=body, headers={
            "Authorization": "Bearer " + self.token, "Content-Type": "application/json"})
        try:
            response = open_request(request, timeout=self.timeout)
        except urllib.error.HTTPError as exc:
            response = exc
        with response:
            raw = response.read(4194305)
        if len(raw) > 4194304:
            raise AiosError("PROTOCOL_ERROR", "response too large")
        result = json.loads(raw)
        if result.get("id") != request_id or result.get("api_version") != "1":
            raise AiosError("PROTOCOL_ERROR", "response identity/version mismatch")
        if "error" in result:
            error = result["error"]
            raise AiosError(error["code"], error.get("message", "request failed"), error.get("details"))
        return result["result"]

    def generate(self, messages, model=None, **options):
        """One OpenAI-compatible chat completion, synchronous.

        `messages` is the OpenAI message list (`[{"role": "user", "content": ...}]`);
        `model` selects a profile, and the remaining keyword arguments are the chat
        options the platform accepts (`temperature`, `tools`, `response_format`, ...).
        The return value is a `chat.completion` object, not a task descriptor - use
        `wait` only for operations that still return a task, such as `ai.embed`.
        """
        params = {"messages": messages, **options}
        if model is not None:
            params["model"] = model
        return self.call("ai.generate", params)

    def wait(self, task_id, timeout=65):
        deadline = time.monotonic() + timeout
        while True:
            task = self.call("task.get", {"task_id": task_id})
            if task["state"] in TERMINAL:
                return task
            if time.monotonic() >= deadline:
                raise TimeoutError("client wait expired; use task.cancel to cancel server work")
            time.sleep(0.05)
