"""Normalize legacy and nested manifests. Unknown policy fields fail closed."""
import copy
import re
from pathlib import PurePosixPath

from .errors import require, integer, text

PERMISSIONS = frozenset({
    "ai.generate", "ai.embed", "ai.session", "workflow.execute", "network.request",
    "vehicle.state.read", "vehicle.energy.read", "vehicle.location.read",
    "vehicle.climate.read", "vehicle.climate.write", "navigation.route.request",
    "audio.speech.input", "audio.speech.output", "audio.play", "audio.record",
    "camera.semantic.read", "camera.frame.read",
    "gnss.read", "map.read", "map.route", "motion.read", "network.link.read",
    "storage.private", "knowledge.read", "knowledge.write",
    "media.read", "media.write",
    "memory.read", "memory.write", "memory.share", "knowledge.share", "rag.read",
    "tool.read", "tool.register", "tool.invoke", "tool.share", "skill.read", "skill.register", "skill.run", "skill.share",
    "agent.read", "agent.register", "agent.run", "agent.share", "team.run",
    "orchestrator.run", "mcp.call", "evaluation.run",
    "code.execute",
    "dataset.read", "dataset.register", "dataset.share",
    "workflow.read", "workflow.register", "workflow.share", "team.read", "team.register", "team.share",
})
PROFILES = ("interactive", "foreground", "background", "idle")

# How many root runs an application may have in flight at once, and how many may wait
# behind them.
#
# These were 2 and 32, and they were too small for the workload rather than merely
# conservative: a stress run at `max_active_runs` 8 and `queue_limit` 128 still saw a third
# of its submissions time out, because a run that cannot be given a slot waits for a slot
# rather than a worker. 32 and 256 are the values that make the queue a queue instead of a
# wall.
#
# They are named constants rather than literals because the run scheduler falls back to
# them when a manifest is silent, and a literal in each place is how the scheduler and the
# manifest end up disagreeing about how many runs may run.
MAX_ACTIVE_RUNS = 32
QUEUE_LIMIT = 256

# How many inferences the platform runs at once, across every application.
#
# This is the execution capacity that `max_active_runs` admits work toward, and it has to
# be at least as large as the per-app admission gate or the gate is a lie: 32 admitted runs
# against 2 inference workers is a queue of 30, and a queue of 30 against a 120s deadline
# is 30 timeouts. It is one number in three places - the worker pool, the count of active
# tasks, and the resource capacity the broker enforces - so it is named once here rather
# than written as `2` in each.
INFERENCE_CAPACITY = 32
RESOURCES = {
    "compute.inference": ("ai.generate", INFERENCE_CAPACITY),
    "audio.input": ("audio.speech.input", 1),
    "audio.output": ("audio.speech.output", 1),
    "camera.semantic": ("camera.semantic.read", 2),
    # A frame-capable camera is a separate, narrower tenancy from semantic analysis:
    # capture/streaming must not become reachable merely because analysis was granted.
    "camera.frame": ("camera.frame.read", 1),
    # The NPU session is the accelerator tenancy the AI resource kernel hands out
    # (ARC-023): a lease covers one resident model's serving context, the capacity
    # bounds how many contexts the accelerator juggles at once, and the deadline is
    # what sweeps an idle context away. Real VRAM numbers live in the model package
    # manifest; the lease is what the broker knows about.
    "npu.session": ("ai.generate", 8),
}
# A hardware lease has one tenancy but more than one permission that can justify it.
# Speech recognition and raw capture share the microphone; synthesis and media playback
# share the speaker. Listing only the speech grant on the resource would make `audio.record`
# a permission that cannot acquire the resource it is documented to authorize, and would
# make `audio.play` unable to reach the speaker. The first entry stays the canonical
# permission (published in `system.contracts`); the aliases are additional ways to pass
# the same gate.
RESOURCE_ALIASES = {
    "audio.input": frozenset({"audio.record"}),
    "audio.output": frozenset({"audio.play"}),
}


def resource_grants(resource):
    """Every grant that may acquire a lease on `resource`."""
    return frozenset({RESOURCES[resource][0]}) | RESOURCE_ALIASES.get(resource, frozenset())


def fields(value, allowed, name):
    require(isinstance(value, dict), "INVALID_ARGUMENT", f"{name} must be an object")
    require(set(value) <= set(allowed), "UNSUPPORTED_FIELD",
            f"unsupported {name} fields: {sorted(set(value) - set(allowed))}")


def permission_name(value):
    return isinstance(value, str) and (value in PERMISSIONS or
        re.fullmatch(r"capability\.[a-z][a-z0-9_.-]{1,100}\.invoke", value) is not None)


def relative_path(value, name):
    text(value, name, 256)
    path = PurePosixPath(value)
    require(not path.is_absolute() and value == path.as_posix() and
            all(part not in ("", ".", "..") for part in value.split("/")) and
            not any(c in value for c in "\\:\x00"), "INVALID_ARGUMENT", f"unsafe {name}")
    return value


def validate_manifest(manifest):
    fields(manifest, {"app", "runtime", "permissions", "resources", "lifecycle", "exports", "extensions"}, "manifest")
    m = copy.deepcopy(manifest)
    for name in ("app", "runtime", "permissions", "resources", "lifecycle"):
        require(name in m, "INVALID_ARGUMENT", f"missing {name}")
    fields(m["app"], {"id", "version", "api_version", "data_version"}, "app")
    app = m["app"]
    require(re.fullmatch(r"[a-z][a-z0-9]*(?:\.[a-z][a-z0-9_-]*)+", text(app.get("id"), "app.id", 128)),
            "INVALID_ARGUMENT", "app.id must be a reverse-domain identifier")
    require(re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", text(app.get("version"), "app.version", 32)),
            "INVALID_ARGUMENT", "version must be major.minor.patch")
    require(app.get("api_version") == "1", "API_VERSION_UNSUPPORTED", "supported API: 1")
    integer(app.get("data_version", 1), "data_version", 1, 1000000)
    fields(m["runtime"], {"type", "entrypoint", "args", "android"}, "runtime")
    require(m["runtime"].get("type") in ("agent", "native", "android", "web"),
            "INVALID_ARGUMENT", "unknown runtime type")
    if "entrypoint" in m["runtime"]:
        relative_path(m["runtime"]["entrypoint"], "entrypoint")
    if "android" in m["runtime"]:
        require(m["runtime"]["type"] == "android", "INVALID_ARGUMENT", "android options require android runtime")
        options = m["runtime"]["android"]
        fields(options, {"version_code", "activity"}, "runtime.android")
        integer(options.get("version_code"), "version_code", 1, 2100000000)
        if "activity" in options:
            require(re.fullmatch(r"[A-Za-z0-9_.$]+", text(options["activity"], "activity", 256)), "INVALID_ARGUMENT", "invalid activity class")
    args = m["runtime"].get("args", [])
    require(isinstance(args, list) and len(args) <= 32 and
            all(isinstance(a, str) and len(a) <= 1024 and "\0" not in a for a in args),
            "INVALID_ARGUMENT", "invalid runtime args")
    permissions = m["permissions"]
    require(isinstance(permissions, list) and all(permission_name(p) for p in permissions),
            "INVALID_ARGUMENT", "unknown or malformed permission")
    m["permissions"] = sorted(set(permissions))
    r = m["resources"]
    fields(r, {"max_leases", "max_concurrent_tasks", "storage_quota_bytes", "inference",
               "storage", "network", "media", "memory_limit_mb", "cpu_quota_percent", "tasks_limit", "ai"}, "resources")
    ai = r.get("ai", {})
    fields(ai, {"max_active_runs", "queue_limit", "model_calls", "tool_calls", "child_runs", "max_tokens", "timeout_ms", "state_bytes", "model_profiles", "auto_compact", "compact_keep_last", "max_schedules", "memory_auto_capture"}, "resources.ai")
    if "auto_compact" in ai:
        require(isinstance(ai["auto_compact"], bool), "INVALID_ARGUMENT", "ai.auto_compact must be boolean")
    if "compact_keep_last" in ai:
        integer(ai["compact_keep_last"], "compact_keep_last", 1, 32)
    capture = ai.get("memory_auto_capture", "off")
    require(capture in ("off", "episode", "extract"), "INVALID_ARGUMENT",
            "ai.memory_auto_capture must be off, episode or extract")
    if capture != "off":
        # Capture is a platform action taken on the application's behalf, so the app must
        # have asked for the permissions it implies. Failing at install beats silently
        # skipping capture on every run.
        require("memory.write" in m["permissions"], "INVALID_ARGUMENT",
                "ai.memory_auto_capture requires memory.write")
    if capture == "extract":
        require("ai.generate" in m["permissions"], "INVALID_ARGUMENT",
                "ai.memory_auto_capture=extract requires ai.generate")
    require(isinstance(ai.get("model_profiles", []), list) and len(ai.get("model_profiles", [])) <= 16 and
            all(isinstance(p, str) and 0 < len(p) <= 128 for p in ai.get("model_profiles", [])), "INVALID_ARGUMENT", "invalid model profile allowlist")
    for key, default, low, high in (("max_active_runs", MAX_ACTIVE_RUNS, 1, MAX_ACTIVE_RUNS),
            ("queue_limit", QUEUE_LIMIT, 1, QUEUE_LIMIT),
            ("model_calls", 1024, 1, 65536), ("tool_calls", 32, 1, 256), ("child_runs", 32, 1, 128),
            ("max_tokens", 134217728, 128, 8589934592), ("timeout_ms", 120000, 1000, 3600000),
            ("state_bytes", 1099511627776, 65536, 1099511627776)):
        if key in ai:
            integer(ai[key], key, low, high)
    if "max_schedules" in ai:
        integer(ai["max_schedules"], "max_schedules", 0, 128)
    inference = r.get("inference", {})
    fields(inference, {"profile", "max_concurrent_requests"}, "inference")
    require(inference.get("profile", "foreground") in PROFILES, "INVALID_ARGUMENT", "unknown inference profile")
    storage = r.get("storage", {})
    fields(storage, {"quota_mb"}, "storage")
    aliases = []
    if "max_concurrent_requests" in inference:
        aliases.append(("max_concurrent_tasks", inference["max_concurrent_requests"]))
    if "quota_mb" in storage:
        aliases.append(("storage_quota_bytes", integer(storage["quota_mb"], "quota_mb", 1, 1024) * 1048576))
    for key, value in aliases:
        require(key not in r or r[key] == value, "INVALID_ARGUMENT", f"conflicting {key} declarations")
        r[key] = value
    # Leases and per-app inference concurrency are the *execution* side of the admission
    # gate. A lease is what a model call holds while it runs, so an app that may have 32
    # runs in flight and may only hold 2 leases cannot use the gate it was given.
    r["max_leases"] = integer(r.get("max_leases", MAX_ACTIVE_RUNS), "max_leases", 1, 64)
    r["max_concurrent_tasks"] = integer(r.get("max_concurrent_tasks", MAX_ACTIVE_RUNS),
                                        "max_concurrent_tasks", 1, 64)
    r["storage_quota_bytes"] = integer(r.get("storage_quota_bytes", 1048576), "storage_quota_bytes", 1, 1073741824)
    for name, low, high in (("memory_limit_mb", 32, 32768), ("cpu_quota_percent", 1, 800), ("tasks_limit", 1, 256)):
        if name in r:
            integer(r[name], name, low, high)
    # Bounded media blobs: still-image sized inputs referenced by id, not a frame stream.
    # contracts/04 forbids raw PCM/video/tensor over this JSON RPC, and these bounds are
    # what keep this honest - they cap a single still and an installation's total.
    media = r.get("media", {})
    fields(media, {"max_blob_bytes", "quota_bytes"}, "media")
    integer(media.get("max_blob_bytes", 262144), "max_blob_bytes", 1, 4194304)
    integer(media.get("quota_bytes", 2097152), "quota_bytes", 1, 67108864)
    network = r.get("network", {})
    fields(network, {"services", "budget_bytes", "max_response_bytes", "max_requests"}, "network")
    services = network.get("services", [])
    require(isinstance(services, list) and len(services) <= 32 and all(
        isinstance(s, str) and re.fullmatch(r"[a-z][a-z0-9-]{0,63}", s) for s in services),
        "INVALID_ARGUMENT", "invalid network service names")
    integer(network.get("budget_bytes", 1048576), "budget_bytes", 0, 1073741824)
    integer(network.get("max_response_bytes", 262144), "max_response_bytes", 1, 1048576)
    # A payload budget alone cannot bound cost: an app can issue a million one-byte calls.
    # 0 disables counting entirely, which is the only way to say "unbounded" explicitly.
    integer(network.get("max_requests", 1000), "max_requests", 0, 1000000)
    fields(m["lifecycle"], {"background_allowed", "suspend_policy"}, "lifecycle")
    require(type(m["lifecycle"].get("background_allowed", False)) is bool,
            "INVALID_ARGUMENT", "background_allowed must be boolean")
    require(m["lifecycle"].get("suspend_policy", "cancel") in ("cancel", "checkpoint"),
            "INVALID_ARGUMENT", "unknown suspend policy")
    exports = m.get("exports", [])
    require(isinstance(exports, list) and len(exports) <= 32, "INVALID_ARGUMENT", "invalid exports")
    names = set()
    for export in exports:
        fields(export, {"name", "schema", "workflow", "permission"}, "export")
        name = text(export.get("name"), "export.name", 100)
        require(re.fullmatch(r"[a-z][a-z0-9_.-]+", name) and name not in names,
                "INVALID_ARGUMENT", "invalid or duplicate export name")
        names.add(name)
        relative_path(export.get("schema"), "export.schema")
        relative_path(export.get("workflow", "workflows/" + name + ".json"), "export.workflow")
        require(permission_name(export.get("permission", "capability." + name + ".invoke")),
                "INVALID_ARGUMENT", "invalid export permission")
    if "extensions" in m:
        require(isinstance(m["extensions"], dict), "INVALID_ARGUMENT", "extensions must be an object")
    return m
