import hashlib
import inspect
import json
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

from ..infra.states import TERMINAL
from ..infra.errors import AiosError, integer, require, text
from ..infra.database.store import encode
from ..infra.manifest import INFERENCE_CAPACITY
from ..infra.schema import check_schema, validate
from ..infra.trace import trace
from ..policy import state_budget
from . import chat
from .naming import DEFAULT_MAX_TOKENS



class AIRuntime:
    def __init__(self, store, broker, backend):
        self.store = store
        self.broker = broker
        self.backend = backend
        # Sized to the platform's inference capacity. The pool and the admission gate have
        # to agree: 32 admitted runs against 2 workers is a queue of 30 waiting for a
        # worker, and against a 120s deadline that is 30 timeouts rather than 32 answers.
        self.pool = ThreadPoolExecutor(max_workers=INFERENCE_CAPACITY,
                                       thread_name_prefix="aios-model")
        self.active = {}
        self.sessions = None
        # Injected by the kernel: media resolution needs the blob store and the broker,
        # which live above this layer. Set to None by tests that never use multimodal.
        self.media_resolve = None
        self.backends = {}
        self.profile_configs = {}
        self.on_delta = None
        # Injected by the kernel (ModelManager, wired beside this runtime). A profile
        # bound to a packaged model must consult residency before serving (DDS-056);
        # None means the host runs without the instance chain and nothing is gated.
        self.model_manager = None
        # Called when a task reaches a terminal state. The kernel sets this so the
        # scheduler can pick the dependent run up at once, instead of on its next
        # scheduled pass. A run waiting on a model call is not finished when the call
        # is finished - it is finished when the scheduler notices - and that gap was
        # the platform's latency floor.
        self.on_complete = None
        self.sources_valid = lambda app, refs: True
        from .profiles import ModelProfiles
        self.profiles = ModelProfiles(self)

    def select_backend(self, profile):
        require(profile in ("default", "generation", "embedding") or profile in self.backends,
                "NOT_FOUND", "model profile not registered")
        backend = self.backends.get(profile, self.backend)
        # Residency gate (DDS-056): a profile whose backend is an instance of a packaged
        # model serves only while that instance is resident. The binding is by identity,
        # not by name-matching: `load` stamps the instance's model name on the backend
        # object it hands the manager, so a profile re-registered against the same engine
        # is bound to that instance and a request for it while nothing is resident is
        # refused with the load path named - not silently answered by another profile.
        instance = getattr(backend, "instance_of", None)
        if instance is not None and self.model_manager is not None \
                and not self.model_manager.resident(instance):
            raise AiosError("MODEL_NOT_RESIDENT",
                            "model '%s' is not resident; load it with admin.model.instance.load"
                            % instance)
        return backend

    def model_identity(self, profile):
        backend = self.select_backend(profile)
        return hashlib.sha256(encode([backend.name, getattr(backend, "url", ""),
            getattr(backend, "model", backend.name), getattr(backend, "revision", "unversioned")]).encode()).hexdigest()

    def resolve_profile(self, app, category, requested=None):
        """Resolve a category (or an explicitly requested profile) against the installation allowlist."""
        declared = app["manifest"]["resources"].get("ai", {}).get("model_profiles")
        allowed = list(declared) if declared is not None else None
        return self.profiles.resolve(category, requested, allowed)

    def output_ceiling(self, profile):
        """The largest `max_tokens` this profile accepts. Read through, not restated."""
        return self.profiles.output_ceiling(profile)

    def profile_capabilities(self, profile):
        """What this profile declares. A missing profile has declared nothing."""
        try:
            return self.profiles.capabilities(self.select_backend(profile))
        except AiosError:
            return set()

    # Closed parameter set for a model call. Anything outside it is rejected rather than
    # ignored: a caller that sends `messages`, `images` or `body` would otherwise get a
    # successful run whose payload was silently discarded, which is data loss that looks
    # like success. `media` is the one multimodal field: a list of media_id references.
    SUBMIT_FIELDS = {"prompt", "input", "max_tokens", "timeout_ms", "session_id",
                     "stream", "output_schema", "idempotency_key", "model_profile", "media",
                     "reasoning_effort",
                     # OpenAI-compatible chat options. The public wire fields are
                     # normalized by `chat.parse_chat`; these are the subset `submit`
                     # forwards to the backend.
                     "temperature", "top_p", "stop", "seed", "response_format",
                     "tool_choice", "parallel_tool_calls", "stream_options"}
    MAX_MEDIA_PARTS = 8
    # What a profile may ask for when it declares no ceiling of its own. This is the
    # pre-existing platform-wide limit, kept exactly so that a profile which has not opted
    # in behaves as it did before profiles could declare anything.
    DEFAULT_MAX_TOKENS = DEFAULT_MAX_TOKENS
    REASONING_EFFORTS = ("low", "medium", "high")

    def _max_tokens(self, backend, params):
        """Read `max_tokens` against the ceiling the profile declares.

        A hard-coded 4096 is a platform-wide guess, and it is wrong for a reasoning model
        that accepts 131072 - the request is refused for asking a question the model is
        built to answer. The ceiling therefore comes from the profile, and a profile that
        declares none keeps the old number rather than inheriting someone else's.
        """
        ceiling = getattr(backend, "max_output_tokens", None) or self.DEFAULT_MAX_TOKENS
        require(isinstance(ceiling, int) and ceiling >= 1, "INVALID_ARGUMENT",
                "model profile max_output_tokens must be a positive integer")
        requested = params.get("max_tokens", ceiling)
        require(isinstance(requested, int) and not isinstance(requested, bool),
                "INVALID_ARGUMENT", "max_tokens must be an integer")
        require(1 <= requested <= ceiling, "INVALID_ARGUMENT",
                "max_tokens %s is outside this model profile's range 1..%s; "
                "profile '%s' accepts up to %s" % (requested, ceiling, params.get("model_profile", "default"), ceiling))
        return requested

    def _reasoning_effort(self, backend, params, profile_name):
        """Validate the effort knob, and only pass it on when it was actually asked for.

        An unrecognised value is refused here rather than forwarded: a provider that does
        not support the field answers with a 400, and the caller would learn about it from
        a `BACKEND_ERROR` naming a URL instead of from a message naming the wrong field.

        A profile that has not declared the capability is refused too (ADR-009). Dropping
        the field would leave the caller believing it had bought a given amount of thinking,
        while the bill reflects whatever the model did on its own.
        """
        effort = params.get("reasoning_effort")
        if effort is None:
            return None
        require(isinstance(effort, str) and effort in AIRuntime.REASONING_EFFORTS,
                "INVALID_ARGUMENT",
                "reasoning_effort must be one of: " + ", ".join(AIRuntime.REASONING_EFFORTS))
        require("reasoning" in self.profiles.capabilities(backend), "NOT_SUPPORTED",
                "model profile %r does not declare the 'reasoning' capability, so "
                "reasoning_effort=%r cannot be honoured; add capabilities:[\"reasoning\"] "
                "to the profile or drop the setting" % (profile_name, effort))
        return effort

    @staticmethod
    def _invoke(backend, method, effort, *args, options=None):
        """Call a backend, forwarding optional knobs only to backends that take them.

        Backends predate these knobs, so requiring them everywhere would break every
        existing one. A backend that does not accept a knob gets the request unchanged
        rather than an error. The public chat path does not rely on that leniency: it
        refuses a setting unless the selected profile declares the matching capability,
        so an unsupported knob is a visible `NOT_SUPPORTED`, not a silent drop.
        """
        parameters = inspect.signature(method).parameters
        kwargs = {}
        if effort is not None and "reasoning_effort" in parameters:
            kwargs["reasoning_effort"] = effort
        for name, value in (options or {}).items():
            if value is not None and name in parameters:
                kwargs[name] = value
        return method(*args, **kwargs)

    def _media_parts(self, app, media_ids):
        """Turn media blob references into OpenAI-style content parts.

        The bytes are inlined into the request body rather than passed as a handle,
        because that is what an OpenAI-compatible vision endpoint expects. The platform
        resolves and meters the bytes; the application never sees them again.

        A blob whose capture lease was revoked or superseded is refused here, which is
        the whole point of binding: a stale frame must not reach a model.
        """
        require(self.media_resolve is not None, "NOT_SUPPORTED", "media input is not available")
        require(isinstance(media_ids, list) and 1 <= len(media_ids) <= self.MAX_MEDIA_PARTS,
                "INVALID_ARGUMENT", "media must list 1..%d media_id references" % self.MAX_MEDIA_PARTS)
        parts = []
        for media_id in media_ids:
            require(isinstance(media_id, str) and media_id, "INVALID_ARGUMENT", "media_id must be a string")
            mime, encoded = self.media_resolve(app, media_id)
            # The store also carries compressed audio for playback/ASR. Only image blobs
            # can be sent as vision content; labelling audio as image_url would hand the
            # endpoint bytes it cannot interpret.
            require(mime.startswith("image/"), "INVALID_ARGUMENT",
                    "only image media can be sent to a model; %s is not image/*" % mime)
            parts.append({"type": "image_url",
                          "image_url": {"url": "data:%s;base64,%s" % (mime, encoded)}})
        return parts

    def submit(self, app, params, operation="generate", messages_override=None, tools=None):
        unknown = set(params) - self.SUBMIT_FIELDS
        require(not unknown, "UNSUPPORTED_FIELD",
                "unsupported model request fields: " + ",".join(sorted(unknown)))
        if messages_override is None:
            prompt = text(params.get("input" if operation == "embed" else "prompt"),
                          "model input", 32768)
        else:
            # A chat request carries its content in `messages`; `prompt` is only the
            # flattened text used for the session turn and traces. An image-only turn
            # legitimately has none, so emptiness is allowed - but the value is still
            # bounded so a caller cannot smuggle an unbounded string past the messages
            # budget through this side channel.
            prompt = params.get("prompt", "")
            require(isinstance(prompt, str) and len(prompt) <= 262144,
                    "INVALID_ARGUMENT", "model input must be a string (max 262144)")
        category = "embedding" if operation == "embed" else "generation"
        profile_name = self.resolve_profile(app, category, params.get("model_profile"))
        backend = self.select_backend(profile_name)
        require(operation in ("generate", "embed", "agent") and (operation != "embed" or hasattr(backend, "embed")),
                "NOT_SUPPORTED", "model operation not supported")
        key = text(params.get("idempotency_key"), "idempotency_key", 128)
        max_tokens = self._max_tokens(backend, params)
        reasoning_effort = self._reasoning_effort(backend, params, profile_name)
        timeout_ms = integer(params.get("timeout_ms", 30000), "timeout_ms", 100, 300000)
        session_id = params.get("session_id")
        if session_id is not None:
            text(session_id, "session_id", 128)
        stream = params.get("stream", False)
        require(type(stream) is bool, "INVALID_ARGUMENT", "stream must be boolean")
        require(not stream or (operation == "generate" and hasattr(backend, "stream_generate")),
                "NOT_SUPPORTED", "streaming is unavailable for this operation/backend")
        output_schema = params.get("output_schema")
        response_format = params.get("response_format")
        if response_format is not None:
            require(output_schema is None, "INVALID_ARGUMENT",
                    "send either response_format or output_schema, not both")
            # The provider sees the OpenAI object; the platform validates against the
            # schema it maps to. A provider that ignores `response_format` therefore
            # cannot turn the contract into an unvalidated answer.
            response_format, output_schema = chat.parse_response_format(response_format)
        elif output_schema is not None:
            check_schema(output_schema)
        sampling = chat.parse_sampling(params)
        tool_choice = params.get("tool_choice")
        parallel_tool_calls = params.get("parallel_tool_calls")
        if tool_choice is not None:
            require(tools, "INVALID_ARGUMENT", "tool_choice requires tool definitions")
            tool_choice = chat.parse_tool_choice(tool_choice, tools)
        if parallel_tool_calls is not None:
            require(tools, "INVALID_ARGUMENT",
                    "parallel_tool_calls requires tool definitions")
            require(type(parallel_tool_calls) is bool, "INVALID_ARGUMENT",
                    "parallel_tool_calls must be boolean")
        stream_options = params.get("stream_options")
        if stream_options is not None:
            require(isinstance(stream_options, dict) and
                    set(stream_options) <= {"include_usage"} and
                    type(stream_options.get("include_usage", False)) is bool,
                    "INVALID_ARGUMENT", "invalid stream_options")
            require(stream, "INVALID_ARGUMENT", "stream_options requires stream=true")
        # Embeddings take a string, not a turn: session history and structured output
        # were already refused for them, and the chat options join that list. The agent
        # operation is different - tools are its whole point - so the restriction is on
        # `embed`, not on every operation that is not `generate`.
        require(operation != "embed" or
                (session_id is None and output_schema is None and response_format is None
                 and not sampling and not tools and tool_choice is None
                 and parallel_tool_calls is None),
                "INVALID_ARGUMENT", "embedding cannot use chat options")
        media_ids = params.get("media")
        media_parts = None
        if media_ids is not None:
            # Multimodal is generation-only and vision-only. Failing closed here means a
            # text-only endpoint is told why rather than silently ignoring the images.
            require(operation == "generate", "INVALID_ARGUMENT", "media is only supported for generation")
            require("media.read" in app["grants"], "PERMISSION_DENIED", "media.read grant required")
            require("vision" in self.profiles.capabilities(backend), "NOT_SUPPORTED",
                    "model profile %r does not declare the 'vision' capability; "
                    "set capabilities:[\"generation\",\"vision\"] on the profile" % profile_name)
            media_parts = self._media_parts(app, media_ids)
        # A timeout is a patience bound, not part of what a request *is*. Retrying the same
        # call with longer patience is the ordinary retry, and `Router._model` clamps
        # `timeout_ms` to the deadline a run has left, which shrinks with the wall clock -
        # so including it made the fingerprint change between two attempts of the *same*
        # step and refused a replay that should have reused the task. What still separates
        # two requests is the content: prompt, messages, tools, media, limits and profile.
        # Inline image bytes are digested rather than hashed verbatim: the fingerprint
        # must distinguish two different images on the same idempotency key, but keeping
        # megabytes of base64 in the task table would double-count state that is already
        # bounded by the request. Message lists without images keep their old material,
        # so fingerprints written before this change still match on replay.
        fingerprint_input = messages_override
        if messages_override is not None and chat.has_image_parts(messages_override):
            fingerprint_input = chat.fingerprint_messages(messages_override)
        fingerprint_parts = [prompt, max_tokens, session_id, output_schema, operation,
                             stream, profile_name, fingerprint_input, tools, media_ids]
        if reasoning_effort is not None:
            # Appended only when set, so a request that does not use the knob keeps the
            # fingerprint it had before the knob existed.
            fingerprint_parts.append(reasoning_effort)
        # Same rule for the chat options: a request that does not use them keeps the
        # fingerprint it had before they existed.
        for name in ("temperature", "top_p", "stop", "seed", "response_format",
                     "tool_choice", "parallel_tool_calls"):
            if params.get(name) is not None:
                fingerprint_parts.append([name, params[name]])
        fingerprint = hashlib.sha256(encode(fingerprint_parts).encode()).hexdigest()
        existing = self.store.db.execute(
            "SELECT * FROM tasks WHERE app_id=? AND user_id=? AND request_key=?",
            (app["id"], app["user_id"], key)).fetchone()
        if existing:
            require(existing["fingerprint"] == fingerprint, "CONFLICT", "idempotency key reused with different request")
            # A repeated key with a matching request is the idempotent path: the caller
            # gets the task that key already ran, in whatever state it is in. Traced
            # because it is also the recovery path for a run replaying a step, and
            # "reused" vs "started" is exactly the distinction a truncation or a
            # cost investigation needs.
            trace("model", "task.reused", task_id=existing["id"], state=existing["state"],
                  operation=operation, profile=profile_name, app=app["id"])
            return self._view(existing)
        trace("model", "task.submit", app=app["id"], operation=operation,
              profile=profile_name, max_tokens=max_tokens,
              prompt_chars=len(prompt), messages=len(messages_override or []),
              tools=len(tools or []))
        count = self.store.db.execute("SELECT COUNT(*) FROM tasks WHERE app_id=?", (app["id"],)).fetchone()[0]
        require(count < 1000, "QUOTA_EXCEEDED", "task history full; forget terminal tasks")
        messages = messages_override or [{"role": "user", "content": prompt}]
        # Inline image parts already live in the message they arrived in. They need to be
        # carried separately only when a session rebuilds the list below.
        inline_images = []
        if messages_override and isinstance(messages_override[-1].get("content"), list):
            inline_images = [part for part in messages_override[-1]["content"]
                             if part.get("type") == "image_url"]
        history_messages = None
        if session_id:
            require("ai.session" in app["grants"], "PERMISSION_DENIED", "ai.session grant required")
            require(self.sessions is not None and hasattr(backend, "generate_messages"),
                    "NOT_SUPPORTED", "backend does not support conversation history")
            # The history the session commits is text-only: content-part bytes must not be
            # persisted in the transcript (contract 13 §4.4). The backend still receives
            # the current turn's images below.
            history_messages = self.sessions.prepare(app, session_id, prompt)
            messages = history_messages
        attach = media_parts or (inline_images if session_id else None)
        if attach:
            # Attach to the final user turn only. Parts stay out of the session history and
            # the idempotency fingerprint: they are a bounded, inlined view of blobs that
            # already have their own digest, so persisting them would double the state cost.
            messages = [dict(m) for m in messages]
            messages[-1] = dict(messages[-1])
            messages[-1]["content"] = [{"type": "text", "text": prompt}] + attach
        require(self.sources_valid(app, [ref for message in messages for ref in message.get("refs", [])]),
                "SOURCE_REVOKED", "model input contains unauthorized context")
        profile = "background" if app["state"] == "background" else app["manifest"]["resources"].get("inference", {}).get("profile", "foreground")
        permission = "ai.embed" if operation == "embed" else "ai.generate"
        lease = self.broker.acquire(app, "compute.inference", timeout_ms, profile, permission)
        task_id = uuid.uuid4().hex
        now = time.time()
        try:
            # The insert is guarded by the store lock, and so is the existence check it
            # depends on. Between them a second thread can insert the same request key -
            # the check said "new", the insert says "already exists" - and the caller sees
            # a bare `UNIQUE constraint failed` instead of the task it asked for. Two
            # inference workers made that a near-miss; the wider admission gate makes it
            # routine.
            with self.store.lock:
                clash = self.store.db.execute(
                    "SELECT * FROM tasks WHERE app_id=? AND user_id=? AND request_key=?",
                    (app["id"], app["user_id"], key)).fetchone()
                if clash is not None:
                    # Someone else got there first. Their task is the one this call means.
                    self.broker.release(app, lease["id"])
                    require(clash["fingerprint"] == fingerprint, "CONFLICT",
                            "idempotency key reused with different request")
                    trace("model", "task.reused", task_id=clash["id"],
                          state=clash["state"], operation=operation,
                          profile=profile_name, app=app["id"])
                    return self._view(clash)
                # The capacity gates are checked here, inside the same critical section
                # that registers the task in `self.active`.
                #
                # They used to be checked before the lock was taken and the registration
                # happened after it was released, so the check and the act were two
                # halves of a window: two threads could both pass `len(self.active) <
                # INFERENCE_CAPACITY` and both register, and the platform would run
                # more inferences at once than it had admitted capacity for. The count
                # of physical work - including a task that was cancelled but whose
                # worker has not exited yet - is what the limit is about, so it is
                # read where it is authoritative.
                #
                # Exceeding an application's own inference concurrency is a *wait*, not a
                # verdict: the run is legal, it simply arrived when the app's slot was
                # busy. It is reported as RESOURCE_BUSY, which the run layer retries,
                # because the alternative - a terminal QUOTA_EXCEEDED - turns a busy
                # moment into a failed run, and a queue of admitted runs is exactly the
                # situation where that happens most.
                require(len(self.active) < INFERENCE_CAPACITY, "RESOURCE_BUSY",
                        "inference workers occupied")
                require(sum(x["app_id"] == app["id"] for x in self.active.values()) <
                        app["manifest"]["resources"].get("max_concurrent_tasks", 1),
                        "RESOURCE_BUSY", "application inference concurrency exceeded")
                self.store.db.execute(
                    "INSERT INTO tasks VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (task_id, app["id"], app["user_id"], key, fingerprint,
                     "queued", None, None, now, now))
                self.store.db.execute("INSERT INTO task_context VALUES(?,?)", (task_id, encode({"operation": "embed" if operation == "embed" else "generate", "model_identity": self.model_identity(profile_name),
                    "refs": [ref for message in messages for ref in message.get("refs", [])]})))
                self.active[task_id] = {"app_id": app["id"], "user_id": app["user_id"],
                                        "lease_id": lease["id"], "deadline": self.broker.deadlines[lease["id"]],
                                        "session_id": session_id, "messages": messages,
                                        "history_messages": history_messages,
                                        "output_schema": output_schema, "operation": operation,
                                        "stream": stream, "backend": backend,
                                        "override": messages_override is not None,
                                        "tools": tools or [],
                                        "reasoning_effort": reasoning_effort,
                                        "sampling": sampling,
                                        "response_format": response_format,
                                        "tool_choice": tool_choice,
                                        "parallel_tool_calls": parallel_tool_calls,
                                        "stream_options": stream_options}
        except Exception:
            self.broker.release(app, lease["id"])
            raise
        if session_id:
            self.sessions.reserve(app, session_id, task_id)
        self.store.event("task.queued", {"task_id": task_id}, app["id"], app["user_id"])
        try:
            self.pool.submit(self._execute, task_id, app, prompt, max_tokens)
        except RuntimeError:
            self._finish(task_id, "interrupted", error={"code": "RUNTIME_SHUTDOWN"})
            self.active.pop(task_id, None)
        return self.get(app, task_id)

    def submit_chat(self, app, params):
        """Admit one OpenAI Chat Completions request as a model task.

        The task stays internal. It buys the request the same admission, idempotency,
        cancellation, deadline and audit path as every other model call; the caller
        receives a shaped `chat.completion` instead of the task descriptor, and waits
        for it *outside* the store lock (the lock is what the worker needs to finish).
        """
        request = chat.parse_chat(self, app, params)
        internal = {
            "prompt": request["prompt"],
            "idempotency_key": request["idempotency_key"] or uuid.uuid4().hex,
            "model_profile": request["model_profile"],
            "timeout_ms": request["timeout_ms"],
            "stream": request["stream"],
            "reasoning_effort": request["reasoning_effort"],
            "media": request["media"],
            "response_format": request["response_format"],
            "tool_choice": request["tool_choice"],
            "parallel_tool_calls": request["parallel_tool_calls"],
            "stream_options": request["stream_options"],
            "session_id": request["session_id"],
            **request["sampling"],
        }
        if request["max_tokens"] is not None:
            internal["max_tokens"] = request["max_tokens"]
        if request["response_format"] is None and request["output_schema"] is not None:
            internal["output_schema"] = request["output_schema"]
        # Absent means absent. Passing an explicit None would make `params.get(name,
        # default)` see null instead of the default in every consumer below.
        internal = {key: value for key, value in internal.items() if value is not None}
        view = self.submit(app, internal, "generate",
                           messages_override=request["messages"],
                           tools=request["tools"])
        # The stream adapter needs the serving model for its very first chunk, before
        # the result exists. It is not a task column: the resolved profile already
        # names the backend, so this is a derived field on the returned view only.
        backend = self.select_backend(request["model_profile"])
        view["model"] = getattr(backend, "model", request["model_profile"])
        return view

    def chat_completion(self, app, task_id, requested_model=None):
        """Shape a terminal task, re-raising its failure in the caller's frame."""
        task = self.get(app, task_id)
        if task["state"] != "succeeded":
            error = task.get("error") or {}
            raise AiosError(error.get("code", "INVALID_STATE"),
                            error.get("message", "model call did not succeed"),
                            error.get("details"))
        return chat.completion(task, requested_model)

    @staticmethod
    def _view(row):
        return {key: json.loads(row[key]) if row[key] is not None and key in {"result", "error"} else row[key]
                for key in ("id", "state", "result", "error", "created", "updated")}

    def get(self, app, task_id):
        text(task_id, "task_id", 128)
        row = self.store.db.execute("SELECT * FROM tasks WHERE id=? AND app_id=? AND user_id=?",
                                    (task_id, app["id"], app["user_id"])).fetchone()
        require(row is not None, "NOT_FOUND", "task not found")
        if "grants" in app:
            context = self.store.db.execute("SELECT context FROM task_context WHERE task_id=?", (task_id,)).fetchone()
            operation = json.loads(context[0])["operation"] if context else "generate"
            require("ai." + operation in app["grants"], "PERMISSION_DENIED", "task operation permission revoked")
        return self._view(row)

    def _complete(self, task_id, state, result=None, error=None):
        """Make a task terminal and release its slot in one critical section.

        The terminal row state and the task's entry in `self.active` have to become visible
        together. A caller that has been told a task succeeded will immediately submit the
        next one, and `submit` counts `active` to enforce the application's concurrency
        limit - so if the slot were freed a lock release later, that submission could be
        refused with `QUOTA_EXCEEDED` while the runtime was in fact idle. That window was
        real and showed up as an intermittent failure in the suite, not as a flake in the
        test: the observable state and the resource accounting disagreed.

        Idempotent: `_finish` is a compare-and-set, so a late caller cannot resurrect a finished
        task, and the pop is a no-op once the slot is gone. The lease is released by
        `_finish` itself; only the `active` entry is this method's business.

        Cancellation is deliberately not routed through here. `cancel`, `cancel_app` and the
        deadline sweep call `_finish` alone, because the worker is still running and
        `forget` refuses to drop a task whose backend has not exited - that is what keeps
        the slot occupied for a cancelled task.
        """
        with self.store.lock:
            self._finish(task_id, state, result=result, error=error)
            self.active.pop(task_id, None)
        # Outside the lock: the wake-up only sets an event, and the scheduler takes the
        # lock itself. Waking it from inside the lock would make it wait for the lock
        # it is already holding.
        if self.on_complete is not None:
            self.on_complete(task_id, state)

    def _finish(self, task_id, state, result=None, error=None):
        # The store lock is taken here, not only by the caller.
        #
        # `_finish` opens a transaction on the one shared connection, so two threads inside
        # it at once is "cannot start a transaction within a transaction" - or worse, a
        # half-interleaved commit. Only `settle` took the lock; `cancel`, `cancel_app` and
        # the deadline sweep called this directly, so a worker finishing a task could
        # interleave with a cancellation of another one. With two inference workers that
        # was rare enough to look like noise; the admission gate now admits 32 concurrent
        # runs, and it is exactly then that the race becomes reachable.
        #
        # The lock is an RLock, so the caller that already holds it is unaffected.
        with self.store.lock:
            self._finish_locked(task_id, state, result=result, error=error)

    def _finish_locked(self, task_id, state, result=None, error=None):
        info = self.active.get(task_id)
        result_json = encode(result) if result is not None else None
        error_json = encode(error) if error is not None else None
        if state == "succeeded" and result_json and info:
            app_row = self.store.db.execute("SELECT manifest FROM apps WHERE id=?", (info["app_id"],)).fetchone()
            if app_row:
                state_budget(self.store, {"id": info["app_id"], "manifest": json.loads(app_row[0])}, len(result_json.encode()))
        # One transaction, opened and closed by the store, so the lock that serializes the
        # shared connection and the transaction that makes the update atomic are the same
        # scope. A hand-written BEGIN/COMMIT pair could be entered by a second thread
        # between the two statements and end up committing half of somebody else's write.
        with self.store.transaction():
            changed = self.store.db.execute(
                "UPDATE tasks SET state=?,result=?,error=?,updated=? WHERE id=? AND state IN ('queued','running')",
                (state, result_json, error_json, time.time(), task_id)).rowcount
            if changed and info:
                if info.get("session_id"):
                    # `history_messages` is the text-only prepared list; `messages` may
                    # additionally carry the current turn's inlined images, which must
                    # not enter the transcript.
                    self.sessions.finish(info["session_id"], task_id,
                                         info.get("history_messages") or info["messages"],
                                         result if state == "succeeded" else None)
                self.store.event("task." + state, {"task_id": task_id}, info["app_id"], info["user_id"])
        if changed and info:
            lease = self.broker.leases.get(info["lease_id"])
            if lease:
                self.broker._remove(lease, "task." + state)

    def cancel(self, app, task_id):
        self.get(app, task_id)
        self._finish(task_id, "cancelled")
        return self.get(app, task_id)

    def forget(self, app, task_id):
        require(self.get(app, task_id)["state"] in TERMINAL and task_id not in self.active,
                "INVALID_STATE", "task must be terminal and backend execution finished")
        self.store.db.execute("DELETE FROM tasks WHERE id=?", (task_id,))
        self.store.db.execute("DELETE FROM task_context WHERE task_id=?", (task_id,))
        return {"forgotten": True}

    def cancel_app(self, app_id, reason):
        for task_id, info in list(self.active.items()):
            if info["app_id"] == app_id:
                self._finish(task_id, "cancelled", error={"code": "REVOKED", "message": reason})

    def tick(self):
        self.broker.sweep()
        for task_id, info in list(self.active.items()):
            if time.monotonic() >= info["deadline"]:
                self._finish(task_id, "timed_out", error={"code": "DEADLINE_EXCEEDED"})
            elif info["lease_id"] not in self.broker.leases:
                self._finish(task_id, "cancelled", error={"code": "LEASE_REVOKED"})

    def next_deadline(self):
        """When the next task deadline falls, as a delay in seconds.

        The scheduler uses this to decide how long it may sleep. A fixed interval made
        the deadline sweep as coarse as the interval: a task with a 100ms timeout could
        be found by the sweep half a second later, and it was reported as `running` for
        that whole time - which is a task that had already overrun still claiming to be
        on time.

        Returns None when there is nothing in flight, so the caller may sleep for its
        usual interval.
        """
        # Read the deadlines once, then test. `active` is mutated by workers outside this
        # call, so `if not self.active` followed by a second pass over the values could
        # observe the last entry disappear in between - and `min([])` raised inside the
        # scheduler pass, logging a failure that looked like a platform fault.
        deadlines = [info["deadline"] for info in list(self.active.values())]
        if not deadlines:
            return None
        now = time.monotonic()
        soonest = min(deadlines) - now
        return max(0.0, soonest)

    def _execute(self, task_id, app, prompt, max_tokens):
        try:
            with self.store.lock:
                self.tick()
                if self.get(app, task_id)["state"] in TERMINAL:
                    return
                self.store.db.execute("UPDATE tasks SET state='running',updated=? WHERE id=?",
                                      (time.time(), task_id))
                self.store.event("task.running", {"task_id": task_id}, app["id"], app["user_id"])
                timeout = max(0.001, self.active[task_id]["deadline"] - time.monotonic())
                info = dict(self.active[task_id])
            effort = info["reasoning_effort"]
            # Only the knobs actually provided are collected. Each is forwarded by
            # `_invoke` only when the backend signature declares it; the public chat
            # path has already refused a profile that does not declare the capability.
            options = {}
            if info.get("sampling"):
                options["sampling"] = info["sampling"]
            if info.get("response_format") is not None:
                options["response_format"] = info["response_format"]
            # The message list the model actually receives: the platform's own fields
            # stripped, so a provider is never handed a `refs` list it does not know.
            #
            # It is built once and reused. The list comprehension was rebuilt at each
            # use site, and the plain-prompt path - a sessionless `generate` call, which
            # is the most common call the platform makes - built it and then never used
            # it, because that path passes the prompt string and not the messages.
            #
            # `functools.cached_property` would need an object; a plain closure over a
            # one-element list does the same job with nothing to construct.
            cached = []

            def model_messages():
                if not cached:
                    cached.append([{k: v for k, v in message.items()
                                    if k in ("role", "content", "tool_calls", "tool_call_id", "name")}
                                   for message in info["messages"]])
                return cached[0]
            if info["operation"] == "embed":
                result = info["backend"].embed(prompt, timeout)
            elif info["operation"] == "agent" or info["tools"]:
                require(hasattr(info["backend"], "agent_step"), "NOT_SUPPORTED", "backend has no agent tool-call protocol")
                tool_options = dict(options)
                if info.get("tool_choice") is not None:
                    tool_options["tool_choice"] = info["tool_choice"]
                if info.get("parallel_tool_calls") is not None:
                    tool_options["parallel_tool_calls"] = info["parallel_tool_calls"]
                result = self._invoke(info["backend"], info["backend"].agent_step, effort,
                                      model_messages(), info["tools"], max_tokens, timeout,
                                      options=tool_options)
            elif info["stream"]:
                chunks = []
                size = 0
                stream_options = dict(options)
                if (info.get("stream_options") or {}).get("include_usage"):
                    stream_options["include_usage"] = True
                generator = self._invoke(info["backend"], info["backend"].stream_generate, effort,
                                         model_messages(), max_tokens, timeout,
                                         options=stream_options)
                finish_reason = None
                stream_usage = {}
                try:
                    while True:
                        # `for` would discard the generator's return value, and that value is
                        # how the stream reports why it ended - and now what it cost
                        # (DDS-060: a stream that reports no usage bills nothing and its
                        # budget reservation would never settle).
                        try:
                            chunk = next(generator)
                        except StopIteration as stop:
                            value = stop.value
                            if isinstance(value, dict):
                                finish_reason = value.get("finish_reason")
                                stream_usage = value.get("usage") or {}
                            elif value is not None:
                                # A backend that returns the plain finish_reason string is
                                # the old shape, kept working.
                                finish_reason = value
                            break
                        require(isinstance(chunk, str), "BACKEND_ERROR", "model delta must be text")
                        size += len(chunk.encode())
                        require(size <= 2097152, "BACKEND_ERROR", "model text exceeds output budget")
                        with self.store.lock:
                            self.tick()
                            if self.get(app, task_id)["state"] in TERMINAL:
                                return
                            require(self.sources_valid(app, [ref for m in info["messages"] for ref in m.get("refs", [])]), "SOURCE_REVOKED", "session context source invalidated")
                            state_budget(self.store, app, 2 * len(chunk.encode()) + 256)
                            self.store.event("task.delta", {"task_id": task_id, "text": chunk}, app["id"], app["user_id"])
                            if self.on_delta:
                                self.on_delta(task_id, chunk)
                        chunks.append(chunk)
                finally:
                    if hasattr(generator, "close"):
                        generator.close()
                result = {"text": "".join(chunks), "model": getattr(info["backend"], "model", info["backend"].name),
                          "backend": info["backend"].name, "simulated": info["backend"].name == "fixture",
                          "finish_reason": finish_reason}
                if stream_usage:
                    result["usage"] = stream_usage
            else:
                # A multimodal turn carries content parts, so it must go through
                # generate_messages even with no session: `generate(prompt)` would take the
                # plain-text prompt and silently drop every image part.
                multimodal = isinstance(info["messages"][-1].get("content"), list)
                # Compared by name, not by identity: each attribute access builds a fresh
                # bound method, so `is` would never hold and the wrong argument list would
                # be chosen - a prompt string passed where a message list was expected.
                # Sampling and response_format only exist on the message-list call; the
                # single-prompt path is kept for internal callers that asked for none.
                use_messages = (info["session_id"] or info["override"] or multimodal
                                or bool(options))
                call = (info["backend"].generate_messages if use_messages
                        else info["backend"].generate)
                arguments = ([model_messages(), max_tokens, timeout] if use_messages
                             else [prompt, max_tokens, timeout])
                result = self._invoke(info["backend"], call, effort, *arguments,
                                      options=options if use_messages else None)
            if info["output_schema"] is not None and not result.get("tool_calls"):
                # A tool-call turn has no content by design; the schema describes the
                # answer the client asks for after it executes the calls.
                try:
                    structured = json.loads(result["text"])
                except (ValueError, TypeError) as error:
                    raise AiosError("SCHEMA_MISMATCH", "model did not produce JSON") from error
                validate(structured, info["output_schema"])
                result["structured"] = structured
            with self.store.lock:
                self.tick()
                require(self.sources_valid(app, [ref for m in info["messages"] for ref in m.get("refs", [])]), "SOURCE_REVOKED", "session context source invalidated")
                # _finish is a compare-and-set: late outputs never resurrect a task.
                self._complete(task_id, "succeeded", result=result)
        except Exception as exc:
            error = exc.as_dict() if isinstance(exc, AiosError) else {"code": "BACKEND_ERROR", "message": "backend failed"}
            self._complete(task_id, "failed", error=error)
        finally:
            # Only reached on an early return (the task was already terminal, or was
            # cancelled while this worker was running). `_complete` is a no-op otherwise,
            # which is what lets the normal path release the slot in one step.
            self._complete(task_id, "interrupted", error={"code": "RUNTIME_SHUTDOWN"})

    def close(self):
        with self.store.lock:
            for task_id in list(self.active):
                self._finish(task_id, "interrupted", error={"code": "RUNTIME_SHUTDOWN"})
        self.pool.shutdown(wait=True, cancel_futures=False)
