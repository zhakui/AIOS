"""Model backends: the transport adapters that actually talk to a provider.

Nothing here reads configuration; `config.py` does that and calls in.
"""
import hashlib
import json
import os
import random
import time
import urllib.error
import urllib.request
from pathlib import Path

from ..infra.egress import open_request
from .naming import DEFAULT_MAX_TOKENS
from ..infra.errors import AiosError, require
from ..infra.schema import finite_number

# The wall-clock budget a caller gets when it names neither `max_tokens` nor `timeout`.
# Long enough for a reasoning model to answer, short enough that a hung call is noticed.
DEFAULT_TIMEOUT = 60.0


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
    # So an OpenAI client that names the fixture can be resolved to the default
    # profile without inventing a profile registration for the boot backend.
    model = "fixture"
    revision = "fixture-1"
    # The fixture is a text echo. It deliberately does NOT declare "vision": a bootstrap
    # backend that claimed image support would let a real app send media to a backend
    # that only ever reflects text back. Vision-capable test backends declare it explicitly.
    capabilities = frozenset({"generation", "embedding"})
    # Class-level defaults, so a subclass that overrides `__init__` without calling
    # `super().__init__()` still answers the questions the platform asks. Instance
    # attributes set in `__init__` would be missing on exactly those subclasses, and the
    # failure would surface as an opaque backend error on an unrelated path.
    finish_reason = "stop"
    # See the note in `__init__`: the platform's own default, not a smaller number a test
    # fixture has no reason to invent.
    max_output_tokens = DEFAULT_MAX_TOKENS

    def __init__(self, finish_reason="stop"):
        self.finish_reason = finish_reason
        # Deliberately NOT a lower number. The fixture is a stand-in for a provider, and a
        # provider that declared 4096 would refuse a production caller asking for 128K - so
        # tests written against it would never exercise the ceiling the platform now allows.
        # Its text output is still bounded by `max_tokens` in `generate`, which is what makes
        # a truncation here genuine rather than simulated.
        self.max_output_tokens = DEFAULT_MAX_TOKENS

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

    def output_limit(self, max_tokens=None):
        """Same rule as the real backend: an unnamed budget means the profile's ceiling."""
        if max_tokens is not None:
            return max_tokens
        return int(self.max_output_tokens or DEFAULT_MAX_TOKENS)

    def generate(self, prompt, max_tokens=None, timeout=DEFAULT_TIMEOUT):
        max_tokens = self.output_limit(max_tokens)
        text = self._plain(prompt)
        # The fixture echoes at most `max_tokens` characters, so a truncation here is
        # genuine and not simulated. It matters that the fixture reports `finish_reason`
        # at all: without it the truncation path is unreachable in smoke, because the
        # platform only knows an answer was cut short from that field.
        cut = len(text) > max_tokens
        return {"text": "[AIOS simulator] " + text[:max_tokens], "model": "fixture",
                "backend": self.name, "simulated": True,
                "usage": {"input_characters": len(text),
                          "completion_tokens": min(len(text), max_tokens)},
                "finish_reason": "length" if cut else self.finish_reason}

    def generate_messages(self, messages, max_tokens=None, timeout=DEFAULT_TIMEOUT):
        result = self.generate(messages[-1]["content"], max_tokens, timeout)
        result["usage"]["conversation_messages"] = len(messages)
        return result

    def embed(self, value, timeout):
        digest = hashlib.sha256(value.encode()).digest()
        return {"embedding": [(b - 127.5) / 127.5 for b in digest[:16]],
                "model": "fixture", "simulated": True, "backend": self.name}

    def stream_generate(self, messages, max_tokens, timeout, reasoning_effort=None,
                        include_usage=False):
        # `include_usage` is accepted rather than dropped: the fixture always reports
        # usage, so the knob changes nothing here but the request is still honoured.
        output = self.generate_messages(messages, max_tokens, timeout)
        text, reason = output["text"], output.get("finish_reason")
        for offset in range(0, len(text), 24):
            yield text[offset:offset + 24]
        # The consumer reads the reason off StopIteration; `for` would discard it.
        # Same shape as the openai stream: the generator's value carries the usage too.
        return {"finish_reason": reason, "usage": output.get("usage", {})}

    def agent_step(self, messages, tools, max_tokens, timeout, reasoning_effort=None):
        return {**self.generate_messages(messages, max_tokens, timeout), "tool_calls": []}


RETRY_STATUS = frozenset({408, 425, 429, 500, 502, 503, 504})
RETRY_ATTEMPTS = 3
RETRY_BACKOFF = 0.4
# How much of the backoff is randomised. See `open_with_retry`.
RETRY_JITTER = 0.25


def open_with_retry(request, timeout, attempts=RETRY_ATTEMPTS):
    """Open a model request, retrying transient upstream failures.

    Model calls are side-effect free from the platform's point of view and runs
    are checkpointed, so replaying a request after a gateway hiccup (502/503/504,
    429, dropped connection) is safe and keeps a flaky relay from failing a run.

    The backoff is jittered. It was a fixed `0.4 * (attempt + 1)`, which meant every
    client that hit the same gateway at the same moment retried at the same moment -
    so the thundering herd the backoff was meant to absorb was the herd it created.
    The jitter is a fraction of the delay rather than an additive constant, so it
    never shortens the wait below what the retry needs and never pushes it past the
    call's own timeout budget by more than a quarter of a second.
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
        delay = RETRY_BACKOFF * (attempt + 1)
        delay += random.uniform(0, delay * RETRY_JITTER)
        time.sleep(delay)
    raise failure


def _apply_chat_options(payload, sampling=None, response_format=None):
    """Write only the chat options the caller actually supplied.

    An unset field must leave the body untouched: a provider that has never heard of
    `seed` or `response_format` rejects the whole request rather than ignoring it.
    """
    for name, value in (sampling or {}).items():
        if value is not None:
            payload[name] = value
    if response_format is not None:
        payload["response_format"] = response_format


class OpenAICompatibleBackend:
    name = "openai-compatible"
    # These are protocol capabilities, not a promise about a particular provider's
    # implementation: the OpenAI wire format defines them, and an endpoint that
    # rejects one says so at request time. A profile may narrow the set explicitly
    # (`capabilities` in its config) when its provider is known not to support them.
    capabilities = frozenset({"generation", "sampling", "structured_output", "tool_calling"})

    def __init__(self, base_url, model, api_key="", revision="unversioned", capabilities=None,
                 max_output_tokens=None):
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
        # Optional. A profile that declares no ceiling falls back to the platform default
        # in ModelTasks, so an undeclared limit is a normal profile rather than an error.
        self.max_output_tokens = max_output_tokens

    def output_limit(self, max_tokens=None):
        """The `max_tokens` to send when the caller does not name one.

        The backend is the last place that still has both facts: what the profile permits
        and what the platform allows. Making the parameter optional here means a caller that
        has no reason to care no longer has to invent a number - and an invented number is
        how `max_tokens=256` ended up asking a reasoning model for 256 tokens of *total*
        output, which it spends on reasoning before writing anything.
        """
        if max_tokens is not None:
            return max_tokens
        ceiling = self.max_output_tokens or DEFAULT_MAX_TOKENS
        return int(ceiling)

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

    def generate(self, prompt, max_tokens=None, timeout=DEFAULT_TIMEOUT, reasoning_effort=None,
                 sampling=None, response_format=None):
        return self.generate_messages([{"role": "user", "content": prompt}], max_tokens,
                                      timeout, reasoning_effort=reasoning_effort,
                                      sampling=sampling, response_format=response_format)

    def generate_messages(self, messages, max_tokens=None, timeout=DEFAULT_TIMEOUT,
                          reasoning_effort=None, sampling=None, response_format=None):
        max_tokens = self.output_limit(max_tokens)
        payload = {"model": self.model, "messages": messages,
                   "max_tokens": max_tokens, "stream": False}
        # Only sent when asked for. A provider that has never heard of the field would
        # reject a request containing it, so an unset value must leave the body untouched.
        if reasoning_effort is not None:
            payload["reasoning_effort"] = reasoning_effort
        _apply_chat_options(payload, sampling, response_format)
        body = json.dumps(payload).encode()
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
                    "simulated": False, "usage": usage,
                    "finish_reason": self._finish_reason(result)}
        except urllib.error.HTTPError as exc:
            raise AiosError("BACKEND_ERROR", f"model backend rejected request: HTTP {exc.code}") from exc
        except urllib.error.URLError as error:
            raise self._unreachable("generation", error) from error
        except (TimeoutError, ValueError, KeyError, IndexError, TypeError) as error:
            raise self._unparseable("generation", error) from error

    @staticmethod
    def _finish_reason(payload):
        """The supplier's own answer about *why* it stopped.

        This is the only trustworthy signal that a response was cut short. A response can
        be perfectly readable and still be half an answer, and the caller cannot tell from
        the text alone - so the value is passed through rather than re-derived.

        A non-string is refused rather than coerced: a number or object here means the
        endpoint is not speaking the documented protocol, and quietly treating it as "no
        reason" would hide the fact behind a fallback that guesses from the text.
        """
        choice = payload["choices"][0]
        reason = choice.get("finish_reason") if isinstance(choice, dict) else None
        require(reason is None or isinstance(reason, str), "BACKEND_ERROR",
                "finish_reason must be a string when present")
        return reason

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

    def stream_generate(self, messages, max_tokens=None, timeout=DEFAULT_TIMEOUT,
                        reasoning_effort=None, sampling=None, response_format=None,
                        include_usage=False):
        max_tokens = self.output_limit(max_tokens)
        payload = {"model": self.model, "messages": messages, "max_tokens": max_tokens, "stream": True}
        if reasoning_effort is not None:
            payload["reasoning_effort"] = reasoning_effort
        _apply_chat_options(payload, sampling, response_format)
        if include_usage:
            payload["stream_options"] = {"include_usage": True}
        request = urllib.request.Request(self.url,
            data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json", "Authorization": "Bearer " + self.api_key})
        try:
            with open_with_retry(request, timeout=timeout) as response:
                total = 0
                saw_content = False
                saw_reasoning = False
                reasoning_tokens = 0
                # Held here and returned as the generator's value rather than on `self`:
                # one backend instance serves every task, so a per-call answer has nowhere
                # safe to live but the generator that produced it.
                finish_reason = None
                usage = {}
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
                        # The final chunk may carry the provider's token usage; a stream
                        # that ends without one reports an empty dict, and the caller
                        # meters by characters instead (see tasks.py).
                        return {"finish_reason": finish_reason, "usage": usage}
                    item = json.loads(data)
                    item_usage = item.get("usage")
                    if isinstance(item_usage, dict):
                        usage = item_usage
                        reasoning_tokens = max(reasoning_tokens, int(
                            (usage.get("completion_tokens_details") or {}).get("reasoning_tokens") or 0))
                    if not item.get("choices"):
                        continue
                    choice = item["choices"][0]
                    reason = choice.get("finish_reason")
                    require(reason is None or isinstance(reason, str), "BACKEND_ERROR",
                            "finish_reason must be a string when present")
                    # The last non-null wins: the terminal chunk before [DONE] carries it,
                    # while every earlier chunk repeats it as null.
                    if reason is not None:
                        finish_reason = reason
                    delta = choice.get("delta") or {}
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
                " - raise max_tokens, shorten the prompt, set reasoning_effort=low to spend"
                " less of the budget on thinking, or use a non-reasoning model")

    def agent_step(self, messages, tools, max_tokens=None, timeout=DEFAULT_TIMEOUT,
                   reasoning_effort=None, sampling=None, response_format=None,
                   tool_choice=None, parallel_tool_calls=None):
        max_tokens = self.output_limit(max_tokens)
        body = {"model": self.model, "messages": messages, "max_tokens": max_tokens, "stream": False}
        if reasoning_effort is not None:
            body["reasoning_effort"] = reasoning_effort
        _apply_chat_options(body, sampling, response_format)
        if tools:
            body["tools"] = [{"type": "function", "function": t} for t in tools]
        if tool_choice is not None:
            body["tool_choice"] = tool_choice
        if parallel_tool_calls is not None:
            body["parallel_tool_calls"] = parallel_tool_calls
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
                    "tools_offered": len(tools or []),
                    "finish_reason": self._finish_reason(result)}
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
        max_output_tokens=config.get("max_output_tokens") or None,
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
                   credential_env=None, revision="unversioned", env=None, capabilities=None,
                   max_output_tokens=None):
    kind = (kind or "fixture").lower()
    if kind in ("fixture", "simulator", "sim", "local-fixture"):
        return FixtureBackend()
    # One cloud path, not two.
    #
    # There used to be a branch for the "openai"/"cloud" spellings and a second for the
    # named providers in `CLOUD_PROVIDERS`, and the second was the first with the
    # provider filled in. They built the same backend from the same resolution, so a
    # change to one was a change that had to be made to the other, and the kind a
    # caller passed decided which of the two it reached.
    if kind == "local":
        # The local-inference protocol slot. The reference implementation runs in-process;
        # a real engine (llama.cpp server, Qualcomm Genie) is wired in by replacing this
        # constructor, not by pretending it is an OpenAI endpoint - pretending would
        # silently lose every field the local protocol carries.
        from .local_backend import local_backend_from_profile_config
        config = {"kind": kind, "revision": revision,
                  "capabilities": capabilities, "max_output_tokens": max_output_tokens}
        if base_url is not None:
            # A caller-supplied base_url is meaningless for an in-process engine; it
            # goes through so the profile validator refuses it instead of dropping it.
            config["base_url"] = base_url
        return local_backend_from_profile_config(config)
    if kind in ("openai", "openai-compatible", "cloud", "cloud-model", "openai-compatible-cloud") \
            or kind in CLOUD_PROVIDERS:
        resolved_provider = provider
        if resolved_provider is None:
            # A named provider speaks for itself: `deepseek` resolves as `deepseek`.
            # The generic spellings do not name one - except `openai`, which does, and
            # only when the caller gave no base URL of its own (a base URL means the
            # caller is pointing at a particular deployment, not at the provider).
            # `local` names the on-box OpenAI-compatible endpoint (deploy/models.example.json),
            # so it stays a cloud-path spelling; the *protocol* slot for an in-process
            # local engine is the `kind == "local"` branch above, which is checked first.
            if kind in CLOUD_PROVIDERS:
                resolved_provider = kind
            elif kind == "openai" and base_url is None:
                resolved_provider = "openai"
        config = resolve_cloud_config(provider=resolved_provider, base_url=base_url, model=model,
                                      api_key=api_key, credential_env=credential_env,
                                      revision=revision, env=env)
        return OpenAICompatibleBackend(config["base_url"], config["model"], config["api_key"],
                                       config["revision"], capabilities,
                                       max_output_tokens=max_output_tokens)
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
