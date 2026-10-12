import json
import hashlib
import os
import time
import urllib.error
import urllib.request
from pathlib import Path

"""Model backends: the transport adapters that actually talk to a provider.

Nothing here reads configuration; `config.py` does that and calls in.
"""
import os

from ..infra.errors import AiosError, require
from ..infra.egress import open_request
from ..infra.schema import finite_number
import json
import time
import urllib.error
import urllib.request
from pathlib import Path


CLOUD_PROVIDERS = {
    "openai": {"base_url": "https://api.openai.com/v1", "credential_env": "OPENAI_API_KEY", "default_model": "gpt-4o-mini"},
    "deepseek": {"base_url": "https://api.deepseek.com/v1", "credential_env": "DEEPSEEK_API_KEY", "default_model": "deepseek-chat"},
    "dashscope": {"base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1", "credential_env": "DASHSCOPE_API_KEY", "default_model": "qwen-plus"},
    "moonshot": {"base_url": "https://api.moonshot.cn/v1", "credential_env": "MOONSHOT_API_KEY", "default_model": "moonshot-v1-8k"},
    "zhipu": {"base_url": "https://open.bigmodel.cn/api/paas/v4", "credential_env": "ZHIPU_API_KEY", "default_model": "glm-4-flash"},
    "local": {"base_url": "http://127.0.0.1:8080/v1", "credential_env": "AIOS_MODEL_API_KEY", "default_model": "local-model"},
}


class FixtureBackend:
    """Deterministic development fixture, not a language model."""
    name = "fixture"
    revision = "fixture-1"
    # The fixture is a text echo. It deliberately does NOT declare "vision": a bootstrap
    # backend that claimed image support would let a real app send media to a backend
    # that only ever reflects text back. Vision-capable test backends declare it explicitly.
    capabilities = frozenset({"generation", "embedding"})

    @staticmethod
    def _plain(content):
        """Flatten a message content that may be OpenAI-style content parts.

        The fixture is a text echo, so it must not choke on a multimodal part list. Text
        parts are concatenated and non-text parts are described rather than dropped
        silently, so a test can assert that an image actually reached the model call.
        """
        if isinstance(content, str):
            return content
        parts = []
        for part in content or []:
            if not isinstance(part, dict):
                continue
            if part.get("type") == "text":
                parts.append(str(part.get("text", "")))
            elif part.get("type") == "image_url":
                url = str((part.get("image_url") or {}).get("url", ""))
                mime = url.split(";", 1)[0] if url.startswith("data:") else "image"
                parts.append("[%s %d bytes]" % (mime, len(url) * 3 // 4))
        return " ".join(parts)

    def generate(self, prompt, max_tokens, timeout):
        text = self._plain(prompt)
        return {"text": "[AIOS simulator] " + text[:max_tokens], "model": "fixture",
                "backend": self.name, "simulated": True,
                "usage": {"input_characters": len(text)}}

    def generate_messages(self, messages, max_tokens, timeout):
        result = self.generate(messages[-1]["content"], max_tokens, timeout)
        result["usage"]["conversation_messages"] = len(messages)
        return result

    def embed(self, value, timeout):
        digest = hashlib.sha256(value.encode()).digest()
        return {"embedding": [(b - 127.5) / 127.5 for b in digest[:16]],
                "model": "fixture", "simulated": True, "backend": self.name}

    def stream_generate(self, messages, max_tokens, timeout):
        output = self.generate_messages(messages, max_tokens, timeout)["text"]
        for offset in range(0, len(output), 24):
            yield output[offset:offset + 24]

    def agent_step(self, messages, tools, max_tokens, timeout):
        return {**self.generate_messages(messages, max_tokens, timeout), "tool_calls": []}


RETRY_STATUS = frozenset({408, 425, 429, 500, 502, 503, 504})
RETRY_ATTEMPTS = 3
RETRY_BACKOFF = 0.4


def open_with_retry(request, timeout, attempts=RETRY_ATTEMPTS):
    """Open a model request, retrying transient upstream failures.

    Model calls are side-effect free from the platform's point of view and runs
    are checkpointed, so replaying a request after a gateway hiccup (502/503/504,
    429, dropped connection) is safe and keeps a flaky relay from failing a run.
    """
    failure = None
    for attempt in range(attempts):
        try:
            return open_request(request, timeout=timeout)
        except urllib.error.HTTPError as error:
            if error.code not in RETRY_STATUS or attempt == attempts - 1:
                raise
            failure = error
        except (urllib.error.URLError, TimeoutError) as error:
            if attempt == attempts - 1:
                raise
            failure = error
        time.sleep(RETRY_BACKOFF * (attempt + 1))
    raise failure


class OpenAICompatibleBackend:
    name = "openai-compatible"
    capabilities = frozenset({"generation"})

    def __init__(self, base_url, model, api_key="", revision="unversioned", capabilities=None):
        require(base_url.startswith(("http://", "https://")), "INVALID_ARGUMENT", "invalid model URL")
        self.base_url = base_url.rstrip("/")
        self.url = self.base_url + "/chat/completions"
        self.embedding_url = self.base_url + "/embeddings"
        self.model = model
        self.api_key = api_key
        self.revision = revision
        self.tool_calls_observed = False
        self.tool_calling_rejected = False
        if capabilities:
            self.capabilities = frozenset(capabilities)

    def _unreachable(self, operation, error):
        """Name why a model call never got an answer.

        Without this the same BACKEND_ERROR covers "nothing is listening", "DNS failed",
        "TLS was rejected", "the call timed out" and "the body was not JSON" - five
        different operator actions collapsed into one opaque string. The reason is
        carried on the exception; the credential never appears in the message.
        """
        reason = getattr(error, "reason", None)
        detail = str(reason) if reason is not None else (str(error) or type(error).__name__)
        return AiosError("BACKEND_ERROR",
                         f"{operation} could not reach the model endpoint: {detail} "
                         f"(endpoint={self.base_url} model={self.model}). "
                         "Start the gateway, or fix base_url with admin.model.configure")

    def _unparseable(self, operation, error):
        """Name a response that arrived but is not the documented OpenAI shape."""
        detail = str(error) or type(error).__name__
        return AiosError("BACKEND_ERROR",
                         f"{operation} got a response that is not OpenAI-compatible: {detail} "
                         f"(endpoint={self.base_url} model={self.model}); expected "
                         "choices[0].message")

    def generate(self, prompt, max_tokens, timeout):
        return self.generate_messages([{"role": "user", "content": prompt}], max_tokens, timeout)

    def generate_messages(self, messages, max_tokens, timeout):
        body = json.dumps({"model": self.model, "messages": messages,
                           "max_tokens": max_tokens, "stream": False}).encode()
        request = urllib.request.Request(self.url, data=body, headers={
            "Content-Type": "application/json", "Authorization": "Bearer " + self.api_key})
        try:
            with open_with_retry(request, timeout=timeout) as response:
                raw = response.read(2097153)
            require(len(raw) <= 2097152, "BACKEND_ERROR", "model response too large")
            result = json.loads(raw)
            content = result["choices"][0]["message"]["content"]
            require(isinstance(content, str), "BACKEND_ERROR", "model output must be text")
            usage = result.get("usage", {}) or {}
            self._require_content(content, usage, max_tokens)
            return {"text": content, "model": self.model, "backend": self.name,
                    "simulated": False, "usage": usage}
        except urllib.error.HTTPError as exc:
            raise AiosError("BACKEND_ERROR", f"model backend rejected request: HTTP {exc.code}") from exc
        except urllib.error.URLError as error:
            raise self._unreachable("generation", error) from error
        except (TimeoutError, ValueError, KeyError, IndexError, TypeError) as error:
            raise self._unparseable("generation", error) from error

    @staticmethod
    def _require_content(content, usage, max_tokens):
        """Turn a reasoning-only completion into an actionable error.

        Reasoning models can spend the whole token budget on reasoning and return
        no content at all. Surfacing that immediately is far more useful than an
        empty answer or a later timeout.
        """
        if content.strip():
            return
        completion = usage.get("completion_tokens")
        reasoning = (usage.get("completion_tokens_details") or {}).get("reasoning_tokens")
        if completion and completion >= max_tokens:
            raise AiosError("MODEL_NO_CONTENT", OpenAICompatibleBackend._no_content_message(
                max_tokens, reasoning=bool(reasoning), reasoning_tokens=reasoning or 0))

    def embed(self, value, timeout):
        request = urllib.request.Request(self.embedding_url,
            data=json.dumps({"model": self.model, "input": value}).encode(),
            headers={"Content-Type": "application/json", "Authorization": "Bearer " + self.api_key})
        try:
            with open_with_retry(request, timeout=timeout) as response:
                raw = response.read(2097153)
            require(len(raw) <= 2097152, "BACKEND_ERROR", "embedding response too large")
            result = json.loads(raw)
            vector = result["data"][0]["embedding"]
            require(isinstance(vector, list) and 1 <= len(vector) <= 4096 and all(
                finite_number(v) for v in vector), "BACKEND_ERROR", "invalid embedding vector")
            return {"embedding": vector, "model": self.model, "backend": self.name,
                    "simulated": False, "usage": result.get("usage", {})}
        except urllib.error.HTTPError as exc:
            raise AiosError("BACKEND_ERROR", f"embedding backend rejected request: HTTP {exc.code}") from exc
        except urllib.error.URLError as error:
            raise self._unreachable("embedding", error) from error
        except (TimeoutError, ValueError, KeyError, IndexError, TypeError) as error:
            raise self._unparseable("embedding", error) from error

    def stream_generate(self, messages, max_tokens, timeout):
        request = urllib.request.Request(self.url,
            data=json.dumps({"model": self.model, "messages": messages, "max_tokens": max_tokens, "stream": True}).encode(),
            headers={"Content-Type": "application/json", "Authorization": "Bearer " + self.api_key})
        try:
            with open_with_retry(request, timeout=timeout) as response:
                total = 0
                saw_content = False
                saw_reasoning = False
                reasoning_tokens = 0
                while True:
                    line = response.readline(65537)
                    require(line, "BACKEND_ERROR", "model stream ended without DONE")
                    total += len(line)
                    require(len(line) <= 65536 and total <= 8388608, "BACKEND_ERROR", "model stream exceeds transport budget")
                    if not line.startswith(b"data:"):
                        continue
                    data = line[5:].strip()
                    if data == b"[DONE]":
                        # A reasoning model streams its thinking as `reasoning_content` and
                        # may never emit `content`. The non-streaming path already turns that
                        # into an actionable MODEL_NO_CONTENT (see _require_content); streaming
                        # must not silently hand the caller an empty string instead.
                        if not saw_content:
                            raise AiosError("MODEL_NO_CONTENT", self._no_content_message(
                                max_tokens, reasoning=saw_reasoning, reasoning_tokens=reasoning_tokens))
                        return
                    item = json.loads(data)
                    usage = item.get("usage")
                    if isinstance(usage, dict):
                        reasoning_tokens = max(reasoning_tokens, int(
                            (usage.get("completion_tokens_details") or {}).get("reasoning_tokens") or 0))
                    if not item.get("choices"):
                        continue
                    delta = item["choices"][0].get("delta") or {}
                    reasoning = delta.get("reasoning_content")
                    if reasoning:
                        require(isinstance(reasoning, str), "BACKEND_ERROR", "non-text reasoning delta")
                        saw_reasoning = True
                    content = delta.get("content")
                    require(content is None or isinstance(content, str), "BACKEND_ERROR", "non-text model delta")
                    if content:
                        saw_content = True
                        yield content
        except urllib.error.HTTPError as exc:
            raise AiosError("BACKEND_ERROR", f"streaming backend rejected request: HTTP {exc.code}") from exc
        except urllib.error.URLError as error:
            raise self._unreachable("streaming generation", error) from error
        except (TimeoutError, ValueError, KeyError, IndexError, TypeError) as error:
            raise self._unparseable("streaming generation", error) from error

    @staticmethod
    def _no_content_message(max_tokens, reasoning=False, reasoning_tokens=0):
        detail = f" (reasoning_tokens={reasoning_tokens})" if reasoning_tokens else ""
        cause = "the model spent the stream on reasoning" if reasoning else "the model returned no content"
        return (f"model returned no content: {cause} within max_tokens={max_tokens}{detail}"
                " - raise max_tokens, shorten the prompt, or use a non-reasoning model")

    def agent_step(self, messages, tools, max_tokens, timeout):
        body = {"model": self.model, "messages": messages, "max_tokens": max_tokens, "stream": False}
        if tools:
            body["tools"] = [{"type": "function", "function": t} for t in tools]
        request = urllib.request.Request(self.url, data=json.dumps(body).encode(),
            headers={"Content-Type": "application/json", "Authorization": "Bearer " + self.api_key})
        try:
            with open_with_retry(request, timeout=timeout) as response:
                raw = response.read(2097153)
            require(len(raw) <= 2097152, "BACKEND_ERROR", "agent response too large")
            result = json.loads(raw)
            message = result["choices"][0]["message"]
            content = message.get("content") or ""
            require(isinstance(content, str), "BACKEND_ERROR", "agent content must be text")
            calls = message.get("tool_calls", [])
            require(isinstance(calls, list) and len(calls) <= 8, "BACKEND_ERROR", "too many model tool calls")
            parsed = []
            for call in calls:
                require(call.get("type") == "function", "BACKEND_ERROR", "unsupported tool call type")
                arguments = json.loads(call["function"]["arguments"])
                require(isinstance(arguments, dict), "BACKEND_ERROR", "tool arguments must be an object")
                parsed.append({"id": call["id"], "name": call["function"]["name"], "arguments": arguments})
            if tools:
                # Track whether this endpoint honours the OpenAI tool-calling protocol at all.
                self.tool_calls_observed = self.tool_calls_observed or bool(parsed)
            if not content.strip() and not parsed:
                # A turn that produced neither text nor a tool call is a failure, not an
                # empty success: the agent loop would otherwise commit a blank assistant
                # message to the session and report the run as succeeded. This is the same
                # guard the single-prompt path applies, and reasoning-only models make it
                # reachable exactly here - they spend the whole budget on reasoning.
                reasoning = message.get("reasoning_content")
                usage = result.get("usage", {}) or {}
                detail = usage.get("completion_tokens_details") or {}
                raise AiosError("MODEL_NO_CONTENT", OpenAICompatibleBackend._no_content_message(
                    max_tokens, reasoning=bool(reasoning), reasoning_tokens=detail.get("reasoning_tokens") or 0))
            return {"text": content, "tool_calls": parsed, "model": self.model, "backend": self.name,
                    "simulated": False, "usage": result.get("usage", {}),
                    "tools_offered": len(tools or [])}
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = exc.read(512).decode("utf-8", "replace")
            except Exception:
                pass
            if tools and exc.code in (400, 404, 422) and "tool" in detail.lower():
                self.tool_calling_rejected = True
                raise AiosError("NOT_SUPPORTED",
                                "model endpoint rejected the tool definitions (no OpenAI tool-calling support)") from exc
            raise AiosError("BACKEND_ERROR", f"agent backend rejected request: HTTP {exc.code}") from exc
        except urllib.error.URLError as error:
            raise self._unreachable("agent step", error) from error
        except (TimeoutError, ValueError, KeyError, IndexError, TypeError) as error:
            raise self._unparseable("agent step", error) from error
def resolve_cloud_config(provider=None, base_url=None, model=None, api_key=None,
                         credential_env=None, revision="unversioned", env=None):
    env = os.environ if env is None else env
    preset = CLOUD_PROVIDERS.get(provider or "", {})
    if provider:
        require(provider in CLOUD_PROVIDERS, "INVALID_ARGUMENT",
                "unknown cloud provider; one of " + ",".join(sorted(CLOUD_PROVIDERS)))
    resolved_base = base_url or preset.get("base_url") or env.get("AIOS_MODEL_URL") or env.get("AIOS_CLOUD_BASE_URL")
    require(isinstance(resolved_base, str) and resolved_base.startswith(("http://", "https://")),
            "INVALID_ARGUMENT", "cloud model base_url is required (provider/base_url/AIOS_MODEL_URL)")
    resolved_model = model or preset.get("default_model") or env.get("AIOS_MODEL") or env.get("AIOS_CLOUD_MODEL")
    require(isinstance(resolved_model, str) and resolved_model,
            "INVALID_ARGUMENT", "cloud model name is required (model/AIOS_MODEL)")
    resolved_cred_env = credential_env or preset.get("credential_env") or "AIOS_MODEL_API_KEY"
    key = (api_key if isinstance(api_key, str) and api_key else
           env.get(resolved_cred_env) or env.get("AIOS_MODEL_API_KEY") or "")
    return {
        "provider": provider or ("custom" if not base_url else "custom"),
        "base_url": resolved_base.rstrip("/"),
        "model": resolved_model,
        "api_key": key,
        "credential_env": resolved_cred_env,
        "revision": revision,
    }


def backend_from_profile_config(config, env=None):
    """The one place a profile config becomes a backend.

    Four call sites used to build this by hand and had already drifted: two of them
    resolved `api_key` differently. `api_key_file` profiles carry a resolved secret in
    their config, and a secret must never reach `persist()` - the path is enough to read
    it back, so the file path is what a stored config keeps.

    Precedence: an explicit `api_key`, then `credential_env`, then `api_key_file`.
    """
    env = os.environ if env is None else env
    credential_env = config.get("credential_env") or ""
    api_key = config.get("api_key") or (env.get(credential_env) if credential_env else None)
    if not api_key:
        api_key = read_api_key_file(config.get("api_key_file"), config.get("config_path"))
    return create_backend(
        kind=config.get("kind", "openai"), provider=config.get("provider") or None,
        base_url=config.get("base_url"), model=config.get("model"),
        api_key=api_key or None,
        credential_env=credential_env or None, revision=config.get("revision", "unversioned"),
        capabilities=config.get("capabilities") or None,
    )


def read_api_key_file(key_file, config_path=None):
    """Read a secret from disk. Returns None when the profile has no key file."""
    if not key_file:
        return None
    path = Path(key_file)
    if not path.is_absolute() and config_path:
        path = (Path(config_path).parent / path).resolve()
    require(path.is_file(), "INVALID_ARGUMENT", f"api_key_file not found: {path}")
    return path.read_text(encoding="utf-8").strip() or None


def storable_profile_config(config):
    """A profile config with every secret removed.

    Persisting this instead of the raw config is what keeps plaintext API keys out of
    the database: `api_key_file` survives because a path is not a secret.
    """
    return {key: value for key, value in config.items() if key != "api_key"}


def create_backend(kind="fixture", provider=None, base_url=None, model=None, api_key=None,
                   credential_env=None, revision="unversioned", env=None, capabilities=None):
    kind = (kind or "fixture").lower()
    if kind in ("fixture", "simulator", "sim", "local-fixture"):
        return FixtureBackend()
    if kind in ("openai", "openai-compatible", "cloud", "cloud-model", "openai-compatible-cloud"):
        resolved_provider = provider
        if resolved_provider is None and base_url is None and kind == "openai":
            resolved_provider = "openai"
        config = resolve_cloud_config(provider=resolved_provider, base_url=base_url, model=model,
                                      api_key=api_key, credential_env=credential_env,
                                      revision=revision, env=env)
        return OpenAICompatibleBackend(config["base_url"], config["model"], config["api_key"], config["revision"], capabilities)
    if kind in CLOUD_PROVIDERS:
        config = resolve_cloud_config(provider=kind, base_url=base_url, model=model,
                                      api_key=api_key, credential_env=credential_env,
                                      revision=revision, env=env)
        return OpenAICompatibleBackend(config["base_url"], config["model"], config["api_key"], config["revision"], capabilities)
    raise AiosError("INVALID_ARGUMENT", f"unknown model backend kind: {kind}")


def backend_from_env(env=None):
    env = os.environ if env is None else env
    kind = env.get("AIOS_BACKEND", "fixture").strip() or "fixture"
    return create_backend(
        kind=kind,
        provider=env.get("AIOS_CLOUD_PROVIDER") or None,
        base_url=env.get("AIOS_MODEL_URL") or env.get("AIOS_CLOUD_BASE_URL") or None,
        model=env.get("AIOS_MODEL") or env.get("AIOS_CLOUD_MODEL") or None,
        api_key=None,
        credential_env=env.get("AIOS_MODEL_CREDENTIAL_ENV") or None,
        revision=env.get("AIOS_MODEL_REVISION", "unversioned"),
        env=env,
    )
