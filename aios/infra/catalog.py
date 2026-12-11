"""Method and capability catalog: the executable form of contracts/02, 05 and 06.

Two consumers, one table:

- ``capabilities.list`` -> ``describe(grants)``: the builtin methods an installation
  may discover, filtered by its effective grants. The kernel appends the exported
  provider capabilities the caller may invoke, so entries here stay limited to what the
  platform itself implements.
- ``system.contracts`` -> ``contract_info()``: the whole catalog - every builtin method
  with its required params, permission and side effects - plus the complete permission
  set, the resource table, the contract documents and the recorded migrations.

Dynamic constraints this catalog cannot express (per-signal vehicle permissions, live
leases, provider state, the original operation permission needed to read an old task)
are still enforced on every call, exactly as contracts/05 "系统发现" requires.
"""
from .manifest import PERMISSIONS, RESOURCES, resource_grants
from .vehicle import WRITABLE_SIGNALS

NONE = "none"


def method(name, permission, params=(), side_effects=NONE, contract="02", run_kind=False):
    """One catalog entry. `permission` may be a single grant or a tuple of grants that
    must all be held; `run_kind` marks methods whose grant depends on the run kind."""
    if permission is None:
        required = ()
    elif isinstance(permission, tuple):
        required = permission
    else:
        required = (permission,)
    return {"name": name, "params": list(params), "permission": required,
            "side_effects": side_effects, "contract": contract, "run_kind": run_kind}


# Run kinds map to one permission each (agent/runs.py); `run.submit` is the generic door
# onto that table, so it is described per kind rather than with a single permission.
RUN_KIND_PERMISSIONS = {
    "model": "ai.generate", "embedding": "ai.embed", "tool": "tool.invoke",
    "retrieve": "rag.read", "rag": "rag.read", "index": "knowledge.write",
    "skill": "skill.run", "agent": "agent.run", "workflow": "workflow.execute",
    "team": "team.run", "orchestrator": "orchestrator.run",
    "evaluation": "evaluation.run", "value": None,
    "wait": "workflow.execute", "ingest": "knowledge.write", "mcp": "mcp.call",
    "memory_extract": "memory.write",
}

METHODS = [
    # --- discovery and lifecycle (no permission) ---
    method("system.info", None),
    method("system.support", None, (), "reports the actual backend and what this build supports"),
    method("system.contracts", None, (), "the whole method catalog, unfiltered"),
    method("system.idl", None, (), "generated method-level input schemas (JSON schema)"),
    method("app.self", None),
    method("app.transition", None, ("state",), "lifecycle transition; background apps must declare it"),
    method("capabilities.list", None),

    # --- resource leases ---
    method("resource.acquire", "resource", ("resource",),
           "acquires a bounded lease; the resource's own permission is checked", "03"),
    method("resource.renew", "resource", ("lease_id",), "extends one of the caller's own leases", "03"),
    method("resource.release", "resource", ("lease_id",), "releases one of the caller's own leases", "03"),

    # --- model calls and their tasks ---
    method("ai.generate", "ai.generate", ("messages",),
           "synchronous OpenAI-compatible chat completion; consumes inference budget"),
    method("ai.embed", "ai.embed", ("input", "idempotency_key"),
           "consumes inference budget; creates a persistent task", "05"),
    method("task.get", "ai.generate", ("task_id",), "reading an old task needs its original operation permission"),
    method("task.cancel", "ai.generate", ("task_id",),
           "cancels an owned task; an in-flight model call keeps its slot"),
    method("task.forget", "ai.generate", ("task_id",), "deletes a terminal owned task and frees its key"),

    # --- sessions ---
    method("session.create", "ai.session", (), "creates an app/user private session", "05"),
    method("session.list", "ai.session", (), NONE, "05"),
    method("session.get", "ai.session", ("session_id",), NONE, "05"),
    method("session.attach", "ai.session", ("session_id",), "attaches a client to a session", "05"),
    method("session.detach", "ai.session", ("attachment_id",), "detaches one attachment", "05"),
    method("session.compact", "ai.session", ("session_id", "summary", "expected_revision"),
           "replaces history; revision must match", "05"),
    method("session.fork", "ai.session", ("session_id",), "creates a copy of a session", "05"),
    method("session.suspend", "ai.session", ("session_id",), "suspends a session", "05"),
    method("session.resume", "ai.session", ("session_id",), "resumes a suspended session", "05"),
    method("session.close", "ai.session", ("session_id",), "closes a session and cancels its in-flight turn", "05"),

    # --- vehicle ---
    method("vehicle.read", "vehicle", ("signal",), NONE),
    method("vehicle.subscribe", "vehicle", ("signal",), "registers a change subscription for one signal", "05"),
    method("vehicle.unsubscribe", "vehicle", ("signal",), "removes one subscription", "05"),
    method("vehicle.climate.submit", "vehicle.climate.write", ("temperature",),
           "submits a climate command; accepted is not succeeded"),
    method("vehicle.command.get", "vehicle.climate.write", ("command_id",), NONE),
    method("vehicle.vss_map", ("vehicle.state.read", "vehicle.energy.read"), (),
           "the COVESA VSS mapping of the platform signal vocabulary", "04"),
    method("vehicle.write", "vehicle", ("signal", "value"),
           "writes one whitelisted signal after range, policy and rate checks", "04"),

    # --- private storage and derived knowledge ---
    method("storage.put", "storage.private", ("key", "value"), "writes the caller's private JSON object"),
    method("storage.get", "storage.private", ("key",), NONE),
    method("storage.delete", "storage.private", ("key",),
           "deletes a root object and its derived objects in one transaction"),
    method("object.derive", ("storage.private", "knowledge.write"), ("key", "source_key", "value"),
           "writes a derived object; the root must exist"),
    method("object.search", ("storage.private", "knowledge.read"), ("query",),
           "case-folded substring search over private objects"),
    method("object.index", ("storage.private", "knowledge.write", "ai.embed"), ("key", "idempotency_key"),
           "submits an embedding task for a private object; consumes inference budget", "05"),
    method("object.vector_search", ("storage.private", "knowledge.read"), ("vector", "model", "limit"),
           "cosine search over the caller's private index", "05"),

    # --- media blobs ---
    method("media.put", "media.write", ("name", "mime", "content_base64"),
           "stores a bounded image or compressed audio clip; counts against the media quota", "13"),
    method("media.get", "media.read", ("media_id",), NONE, "13"),
    method("media.list", "media.read", (), "lists the installation's blobs", "13"),
    method("media.delete", "media.write", ("media_id",), "deletes an owned blob and frees quota", "13"),

    # --- network proxy ---
    method("network.status", "network.request", (), NONE, "05"),
    method("network.request", "network.request", ("service",),
           "spends request count and payload budget; GET only", "05"),
    method("callable.list", "tool.read", (), NONE, "06"),
    method("callable.get", "tool.read", ("tool_id",), NONE, "06"),
    method("callable.invoke", "tool.invoke", ("tool_id", "arguments", "idempotency_key"),
           "executes a Callable as a Run; its permissions are rechecked per call", "06"),
    method("callable.import_mcp", "tool.register", ("server_id",),
           "imports an MCP server's tools as Callables bound to its revision", "06"),
    method("artifact.get", "tool.invoke", ("artifact_id",),
           "pages a spilled tool result back into the model context", "06"),
    method("network.get", "network.request", ("request_id",), NONE, "05"),
    method("network.cancel", "network.request", ("request_id",),
           "cancels an owned transfer; its worker keeps the slot until it exits", "05"),
    method("network.forget", "network.request", ("request_id",), "deletes an owned terminal transfer", "05"),
    method("network.link", "network.link.read", (), NONE, "04"),

    # --- hardware components (P3/P4) --------------------------------------
    # Bounded operations and the control half of the data plane. Stream data itself is
    # carried by POST /v1/hardware/stream; these methods only mint and release handles.
    # All of them stay out of the Agent/Workflow tool table (see capabilities.py).
    method("hardware.capabilities", None, (),
           "the hardware operations this installation may call", "04"),
    method("camera.capture", "camera.frame.read", ("lease_id",),
           "captures one still and returns a media reference; needs a frame lease", "04"),
    method("audio.capture", "audio.record", ("lease_id",),
           "captures a bounded audio window; needs an input lease", "04"),
    method("audio.play_media", ("audio.play", "media.read"), ("lease_id", "media_id"),
           "plays one owned media blob; needs an output lease", "04"),
    method("gnss.get", "gnss.read", (), NONE, "04"),
    method("map.route", "map.route", ("destination",),
           "requests a route; the provider's map data is not embedded", "04"),
    method("map.search", "map.read", ("query",), NONE, "04"),
    method("map.geocode", "map.read", ("address",), NONE, "04"),
    method("map.reverse_geocode", "map.read", ("latitude", "longitude"), NONE, "04"),
    method("motion.snapshot", "motion.read", (),
           "returns one bounded window of motion samples", "04"),
    method("camera.stream.start", "camera.frame.read", ("lease_id",),
           "opens a bounded camera frame stream; needs a live frame lease", "04"),
    method("camera.stream.stop", "camera.frame.read", ("stream_id",),
           "ends a camera stream and releases its provider handle", "04"),
    method("audio.recorder.start", "audio.record", ("lease_id",),
           "opens a bounded recorder; needs a live input lease", "04"),
    method("audio.recorder.stop", "audio.record", ("stream_id",),
           "ends a recorder; retain=true stores an Opus blob", "04"),
    method("audio.player.open", "audio.play", ("lease_id", "source"),
           "opens a media or upload player; needs an output lease", "04"),
    method("audio.player.play", "audio.play", ("player_id",), NONE, "04"),
    method("audio.player.pause", "audio.play", ("player_id",), NONE, "04"),
    method("audio.player.stop", "audio.play", ("player_id",), NONE, "04"),
    method("audio.player.seek", "audio.play", ("player_id", "position_ms"), NONE, "04"),
    method("audio.player.volume", "audio.play", ("player_id", "volume"), NONE, "04"),
    method("audio.player.close", "audio.play", ("player_id",), NONE, "04"),
    method("gnss.subscribe", "gnss.read", (),
           "opens a downlink subscription; no lease, sampled at interval_ms", "04"),
    method("gnss.unsubscribe", "gnss.read", ("stream_id",), NONE, "04"),
    method("motion.subscribe", "motion.read", (),
           "opens a downlink motion subscription; sampled at interval_ms", "04"),
    method("motion.unsubscribe", "motion.read", ("stream_id",), NONE, "04"),
    method("network.link.subscribe", "network.link.read", (),
           "opens a downlink link-state subscription", "04"),
    method("network.link.unsubscribe", "network.link.read", ("stream_id",), NONE, "04"),
    method("stream.stats", None, ("stream_id",),
           "delivered/dropped/bytes/latency for an owned stream", "04"),

    # --- events ---
    method("events.poll", None, (), "advances the caller's cursor"),

    # --- workflows ---
    # One form only. `workflow.submit/get/cancel/resume/forget` served the sequential
    # step engine and were removed with it; `workflow.run` is the entry point and a run
    # is observed through `run.*`.

    # --- exported capabilities ---
    method("capability.invoke", "capability.export",
           ("provider_id", "name", "input", "idempotency_key"),
           "runs a provider's exported DAG workflow under the permission intersection", "05"),

    # --- platform services (contracts/06) ---
    method("memory.remember", "memory.write", (), "stores an installation-scoped memory", "06"),
    method("memory.get", "memory.read", ("memory_id",), NONE, "06"),
    method("memory.query", "memory.read", (), NONE, "06"),
    method("memory.forget", "memory.write", ("memory_id",), "deletes an owned memory", "06"),
    method("memory.share", "memory.share", ("memory_id", "readers"), "grants read access to other installations", "06"),
    method("memory.extract", ("memory.write", "ai.generate"), ("content",),
           "extracts memories; consumes an inference slot", "06"),
    method("knowledge.collection.create", "knowledge.write", ("name",), "creates a collection", "06"),
    method("knowledge.collection.list", "knowledge.read", (), NONE, "06"),
    method("knowledge.collection.share", "knowledge.share", ("collection_id", "readers"),
           "grants read access to a collection", "06"),
    method("knowledge.document.get", "knowledge.read", ("document_id",), NONE, "06"),
    method("knowledge.document.delete", "knowledge.write", ("document_id",), "deletes a document and its index", "06"),
    method("knowledge.ingest", "knowledge.write", ("collection_id", "name", "idempotency_key"),
           "starts an ingest pipeline run", "06"),
    method("knowledge.index_document", "ai.embed", ("document_id", "idempotency_key"),
           "starts an indexing run", "06"),
    method("knowledge.retrieve", "rag.read", ("collection_ids", "query", "idempotency_key"),
           "starts a hybrid retrieval run", "06"),
    method("rag.retrieve", "rag.read", ("collection_ids", "query", "idempotency_key"),
           "starts a hybrid retrieval run", "06"),
    method("rag.answer", ("rag.read", "ai.generate"), ("collection_ids", "question", "idempotency_key"),
           "starts a grounded answer run", "06"),
    method("context.build", "ai.session", (), "assembles memory + knowledge + session context", "06"),

    method("tool.list", None, (), NONE, "06"),
    method("tool.get", "tool.read", ("tool_id",), NONE, "06"),
    method("tool.invoke", "tool.invoke", ("tool_id", "arguments", "idempotency_key"),
           "executes a registered tool under its own declared permissions", "06"),
    method("tool.register", "tool.register", ("name", "definition"), "registers a tool", "06"),
    method("tool.share", "tool.share", ("tool_id", "readers"), "grants read access to a tool", "06"),
    method("tool.revoke", "tool.share", ("tool_id",), "revokes one share", "06"),
    method("tool.import_mcp", "tool.register", ("server_id",), "imports an MCP server's tools", "06"),
    # `callable.*` is the canonical spelling of `tool.*`; `tool.*` is retained as a
    # transitional alias. Both resolve to the same rows, permissions and validator
    # (contracts/00-glossary.md), so the catalog lists both rather than making a client
    # guess which spelling this build accepts.
    method("callable.register", "tool.register", ("name", "definition"),
           "registers a callable; alias of tool.register", "06"),
    method("callable.share", "tool.share", ("tool_id", "readers"),
           "grants read access to a callable; alias of tool.share", "06"),
    method("callable.revoke", "tool.share", ("tool_id",), "revokes one share", "06"),

    method("skill.register", "skill.register", ("name", "definition"), "registers a skill", "06"),
    method("skill.list", "skill.read", (), NONE, "06"),
    method("skill.get", "skill.read", ("skill_id",), NONE, "06"),
    method("skill.catalog", "skill.read", (),
           "the builtin skill catalogue: what the platform can already do", "06"),
    method("skill.share", "skill.share", ("skill_id", "readers"),
           "grants read access to a skill; built-in skills cannot be shared", "06"),
    method("skill.revoke", "skill.share", ("skill_id",),
           "revokes one share; built-in skills cannot be revoked", "06"),
    method("skill.execute", "skill.run", ("skill_id", "input", "idempotency_key"),
           "executes a skill; the skill's own permissions are rechecked", "06"),
    method("agent.register", "agent.register", ("name", "definition"), "registers an agent", "06"),
    method("agent.list", "agent.read", (), NONE, "06"),
    method("agent.get", "agent.read", ("agent_id",), NONE, "06"),
    method("agent.share", "agent.share", ("agent_id", "readers"), "grants read access to an agent", "06"),
    method("agent.revoke", "agent.share", ("agent_id",), "revokes one share", "06"),
    method("agent.run", "agent.run", ("agent_id", "input", "idempotency_key"),
           "runs an agent's model-and-tool loop", "06"),
    method("team.register", "team.register", ("name", "definition"), "registers a team", "06"),
    method("team.list", "team.read", (), NONE, "06"),
    method("team.get", "team.read", ("team_id",), NONE, "06"),
    method("team.share", "team.share", ("team_id", "readers"), "grants read access to a team", "06"),
    method("team.revoke", "team.share", ("team_id",), "revokes one share", "06"),
    method("team.run", "team.run", ("team_id", "input", "idempotency_key"),
           "runs a multi-agent role DAG under one parent budget", "06"),
    method("team.send", "team.run", ("run_id", "content"), "posts a message into a team run", "06"),
    method("team.messages", "team.read", ("run_id",), NONE, "06"),
    method("orchestrator.run", "orchestrator.run", ("definition", "input", "idempotency_key"),
           "runs planner/worker/reviewer agents with per-step review and approval gates", "06"),

    method("workflow.register", "workflow.register", ("name", "definition"), "registers a DAG workflow", "06"),
    method("workflow.list", "workflow.read", (), NONE, "06"),
    method("workflow.definition", "workflow.read", ("workflow_id",), NONE, "06"),
    method("workflow.share", "workflow.share", ("workflow_id", "readers"),
           "grants read access to a workflow", "06"),
    method("workflow.revoke", "workflow.share", ("workflow_id",), "revokes one share", "06"),
    method("workflow.run", "workflow.execute", ("workflow_id", "input", "idempotency_key"),
           "runs a registered workflow", "06"),

    method("dataset.register", "dataset.register", ("name", "definition"), "registers a versioned dataset", "06"),
    method("dataset.list", "dataset.read", (), NONE, "06"),
    method("dataset.get", "dataset.read", ("dataset_id",), NONE, "06"),
    method("dataset.share", "dataset.share", ("dataset_id", "readers"),
           "grants read access to a dataset", "06"),
    method("dataset.revoke", "dataset.share", ("dataset_id",), "revokes one share", "06"),

    method("evaluation.run", "evaluation.run", ("agent_id", "dataset_id", "idempotency_key"),
           "starts an evaluation run; requires agent.run", "06"),
    method("evaluation.result", "evaluation.run", ("run_id",), NONE, "06"),
    method("evaluation.trend", "evaluation.run", ("agent_id",), NONE, "06"),
    method("evaluation.compare", "evaluation.run", ("baseline_run_id", "candidate_run_id"), NONE, "06"),

    method("learning.preferences", None, (), NONE, "11"),
    method("learning.hint", None, ("signal",), NONE, "11"),
    method("learning.forget", None, (), "clears the installation's learned signals", "11"),

    method("schedule.create", "schedule.kind", ("kind", "cron", "request"),
           "creates a bounded schedule; the run's own permission is checked when it fires", "11"),
    method("schedule.list", None, (), NONE, "11"),
    method("schedule.get", None, ("schedule_id",), NONE, "11"),
    method("schedule.update", "schedule.kind", ("schedule_id",),
           "changes a schedule; its run permission is rechecked", "11"),
    method("schedule.delete", "schedule.kind", ("schedule_id",), "deletes a schedule", "11"),

    method("run.submit", "run.kind", ("kind", "request", "idempotency_key"),
           "the generic run door; the permission is the kind's", "06", run_kind=True),
    method("run.list", None, (), NONE, "06"),
    method("run.get", "run.kind", ("run_id",), NONE, "06", run_kind=True),
    method("run.tree", "run.kind", ("run_id",),
           "one read-only call: every run in the tree plus a workflow's exact per-node state",
           "06", run_kind=True),
    method("run.cancel", "run.kind", ("run_id",), "cancels an owned run", "06", run_kind=True),
    method("run.pause", "run.kind", ("run_id",), "pauses a checkpointed run", "06", run_kind=True),
    method("run.resume", "run.kind", ("run_id",), "resumes a paused run; grants are rechecked", "06", run_kind=True),
    method("run.forget", "run.kind", ("run_id",), "deletes an owned terminal run", "06", run_kind=True),
    method("run.events", "run.kind", ("run_id",), NONE, "06", run_kind=True),
    method("run.trace", "run.kind", ("run_id",), NONE, "06", run_kind=True),
    method("run.artifacts", "run.kind", ("run_id",), NONE, "06", run_kind=True),
    method("run.replay", "run.kind", ("run_id",), "replays a terminal run without repeating effects", "06", run_kind=True),
    method("run.signal", "run.kind", ("run_id", "topic", "value"), "delivers a wait signal", "06", run_kind=True),

    method("mcp.servers", None, (), NONE, "06"),
    method("mcp.discover", "mcp.call", ("server_id",), "lists a server's tools", "06"),
    method("mcp.request", "mcp.call", ("server_id", "method", "params", "idempotency_key"),
           "calls an MCP server under its configured permissions", "06"),
    method("mcp.close", "mcp.call", ("server_id",), "disconnects a server", "06"),
]

# Methods that additionally need a live lease. The lease is a separate call, so discovery
# reports it instead of hiding the requirement until the call fails.
LEASE_REQUIRED = {
    "audio.recognize": "audio.input",
    "audio.speak": "audio.output",
    "camera.analyze": "camera.semantic",
}
for _name, _resource in LEASE_REQUIRED.items():
    METHODS.append(method(_name, RESOURCES[_resource][0], ("lease_id",),
                          "simulated in this build; requires a live lease", "04"))

# Built after every entry is appended, so the index can never go stale.
METHOD_INDEX = {entry["name"]: entry for entry in METHODS}

# ---- the operator plane -----------------------------------------------------
# `admin.*` and `simulator.*` are not application-facing, so they carry no permission and
# never appear in `describe()`. They are catalogued anyway: a method the kernel routes but
# the catalog does not name is invisible to `system.contracts` and to the SDK surface
# tests, which is how the whole operator surface previously went missing.
for _name in (
    "admin.extensions.status", "admin.extensions.load", "admin.mcp.configure",
    "admin.model.list", "admin.model.configure", "admin.model.remove",
    "admin.user.activate", "admin.user.switch", "admin.installations.list",
    "admin.approvals.list", "admin.approvals.get", "admin.approvals.decide",
    "admin.android.probe", "admin.android.pending", "admin.system.metrics",
    "admin.manifest.validate", "admin.publisher.trust", "admin.publisher.revoke",
    "admin.network.configure", "admin.network.set_online", "admin.network.reset_usage",
    "admin.apps.install", "admin.apps.list", "admin.apps.releases", "admin.apps.rollback",
    "admin.apps.grant", "admin.apps.transition", "admin.apps.rotate_token",
    "admin.apps.uninstall",
    "admin.model.package.install", "admin.model.package.list", "admin.model.package.remove",
    "admin.model.instance.load", "admin.model.instance.unload", "admin.model.instance.status",
    "simulator.vehicle.set", "simulator.command.confirm", "simulator.media.set",
    # Hardware health is a diagnostic, not an application capability. It deliberately
    # keeps the `hardware.*` family name so it sits beside capabilities in documentation,
    # but the dispatcher requires the administrator credential, like the prefixes above.
    "hardware.health",
):
    METHODS.append(method(_name, None, (),
                          "operator-only: requires the administrator credential", "02"))
METHOD_INDEX = {entry["name"]: entry for entry in METHODS}

# Namespace prefix -> owner. Dispatch checks this so a method can never be routed by a
# caller that is not entitled to it: an installation token may not reach `admin.` or
# `simulator.`, whatever the catalog says about its permission.
OPERATOR_PREFIXES = ("admin.", "simulator.")
# Operator-only names outside the two prefixes. `hardware.health` is documented beside
# `hardware.capabilities`, so renaming it into the admin namespace would make the
# hardware surface read as if applications could fetch it.
OPERATOR_ONLY = frozenset({"hardware.health"})

# Vehicle read methods are described against any vehicle read grant: one method can map to
# several signal permissions (contracts/02), so the kernel narrows them to `signals`.
VEHICLE_READ_GRANTS = frozenset({p for p in PERMISSIONS if p.startswith("vehicle.") and p.endswith(".read")})
VEHICLE_READ_METHODS = frozenset({"vehicle.read", "vehicle.subscribe", "vehicle.unsubscribe"})
VEHICLE_WRITE_METHODS = frozenset({"vehicle.write"})
VEHICLE_WRITE_GRANTS = frozenset(spec["permission"] for spec in WRITABLE_SIGNALS.values())

CONTRACTS = (
    "01-application.md", "02-capability.md", "03-resource.md", "04-hardware.md",
    "05-runtime-and-deployment.md", "06-platform-services.md", "07-prompt-documents.md",
    "08-execution-loop.md", "09-governance.md", "10-reasoning-and-context.md",
    "11-scheduling-and-learning.md", "12-evaluation-trends.md", "13-media-and-multimodal.md",
)
SCHEMAS = ("app-manifest.schema.json", "rpc.schema.json")

MIGRATIONS = (
    {"from": "0.1", "to": "0.2",
     "change": "sessions, streamed generation, embeddings, workflows, network proxy"},
    {"from": "0.2", "to": "0.3",
     "change": "platform services, budget generations, media blobs, multimodal input"},
    {"from": "0.3", "to": "0.4",
     "change": "private derived knowledge moved from knowledge.* to object.* "
               "(knowledge.index -> object.index, knowledge.vector_search -> object.vector_search, "
               "knowledge.search -> object.search, knowledge.derive -> object.derive); "
               "the sequential workflow engine and workflow.submit/get/cancel/resume/forget removed"},
)


def _permits(entry, grants):
    """Would this installation's grants let it call the method?"""
    required = entry["permission"]
    if not required:
        return True
    if entry["name"] in VEHICLE_READ_METHODS:
        return bool(grants & VEHICLE_READ_GRANTS)
    if entry["name"] in VEHICLE_WRITE_METHODS:
        return bool(grants & VEHICLE_WRITE_GRANTS)
    if "vehicle" in required:
        # per-signal permission: shown when any vehicle read grant is held
        return bool(grants & VEHICLE_READ_GRANTS)
    if "resource" in required:
        return bool(grants & {grant for name in RESOURCES for grant in resource_grants(name)})
    if "schedule.kind" in required or "run.kind" in required:
        return bool(grants & set(RUN_KIND_PERMISSIONS.values()))
    if any(permission.startswith("capability.") for permission in required):
        # The kernel appends the concrete exports it may invoke; this entry only shows
        # when the installation actually holds some exported-capability grant.
        return any(grant.startswith("capability.") and grant.endswith(".invoke") for grant in grants)
    return all(permission in grants for permission in required)


def describe(grants):
    """The builtin methods an installation may discover, filtered by its grants.

    Each entry carries method, required params, permission, side effects and the contract
    that defines it. The kernel adds the permitted vehicle signals to the three vehicle
    read methods and then appends the exported capabilities the caller may invoke.
    """
    grants = set(grants or ())
    # `METHODS` also names the operator plane so `system.contracts` can describe the whole
    # surface. Discovery must not hand those names to an installation: an operator method
    # with no permission would otherwise pass `_permits` and appear app-callable.
    return [dict(entry) for entry in METHODS
            if not entry["name"].startswith(OPERATOR_PREFIXES)
            and entry["name"] not in OPERATOR_ONLY
            and _permits(entry, grants)]


def contract_info():
    """The whole method catalog for `system.contracts`.

    Every builtin method with required params, permission and side effects, plus the
    complete permission set, the resource table, the contract documents and the recorded
    migrations. It carries no secrets: no credential values and no token digests.
    """
    return {"api_version": "1", "methods": list(METHODS),
            "run_kind_permissions": dict(RUN_KIND_PERMISSIONS),
            "contract_documents": list(CONTRACTS), "schemas": list(SCHEMAS),
            "permissions": sorted(PERMISSIONS),
            "resources": {name: {"permission": value[0], "capacity": value[1]}
                          for name, value in sorted(RESOURCES.items())},
            "migrations": list(MIGRATIONS)}
