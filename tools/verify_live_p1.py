#!/usr/bin/env python3
"""Live P1 verification: reasoning tools, session compaction and scheduler on a real model.

Unlike tests/test_reasoning_tools.py (fixture doubles), this drives the three P1 features
through a configured OpenAI-compatible endpoint, because the behaviours that matter here
only misbehave against a real model: whether it actually emits OpenAI tool calls, whether a
reasoning model returns content after spending budget on reasoning, and whether a compacted
context is still usable.

Usage:
  python tools/verify_live_p1.py
  python tools/verify_live_p1.py --config .aios/models.json --json

Exit code 0 means every stage passed against the live endpoint; 2 means the live model was
not reachable/configured (nothing was asserted). Real failures exit 1.
"""
import argparse
import json
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from aios.infra.errors import AiosError
from aios.control.core import Core
from aios.models import load_model_config, select_profile

# Reasoning models can spend the whole budget on thinking; keep generous headroom.
SEED_MAX_TOKENS = 1024
ANSWER_MAX_TOKENS = 1024
MIN_SCHEDULE_INTERVAL_S = 60
TERMINAL = {"succeeded", "failed", "cancelled", "timed_out", "interrupted"}


def configured(config_path, category):
    """Return (config, profile_name) or raise AiosError explaining why live checks must skip."""
    config = load_model_config(config_path)
    name, profile = select_profile(config, category)
    if not profile.get("enabled", True):
        raise AiosError("INVALID_ARGUMENT", "model profile enabled=false")
    if not profile.get("api_key") and not profile.get("credential_env"):
        raise AiosError("INVALID_ARGUMENT", "api_key_file empty or missing")
    if "YOUR-" in (profile.get("base_url") or "") or "YOUR-" in (profile.get("model") or ""):
        raise AiosError("INVALID_ARGUMENT", "placeholder base_url/model")
    return config, name


def run_live(config, category, report, timeout_s):
    home = Path(tempfile.mkdtemp(prefix="aios-live-p1-"))
    from tests.test_core import ADMIN, manifest
    core = Core(home / "core.db", ADMIN, model_config=config)
    m = manifest("com.example.live", ["agent.register", "agent.read", "agent.run", "ai.generate",
                                      "tool.read", "tool.invoke", "ai.session"])
    m["resources"].update({"ai": {"model_calls": 128, "tool_calls": 128, "child_runs": 128,
                                  "max_tokens": 8192, "timeout_ms": 300000,
                                  "auto_compact": True, "compact_keep_last": 4, "max_schedules": 8}})
    installed = core.dispatch(ADMIN, "admin.apps.install", {"manifest": m, "grants": m["permissions"]})
    token = installed["token"]
    core.dispatch(token, "app.transition", {"state": "foreground"})

    def settle_run(run_id, budget):
        deadline = time.monotonic() + budget
        while time.monotonic() < deadline:
            st = core.dispatch(token, "run.get", {"run_id": run_id})
            if st["state"] in TERMINAL:
                return st
            time.sleep(0.05)
        raise AiosError("TIMEOUT", "run did not settle: " + run_id)

    def settle_task(task_id, budget):
        deadline = time.monotonic() + budget
        while time.monotonic() < deadline:
            st = core.dispatch(token, "task.get", {"task_id": task_id})
            if st["state"] in TERMINAL:
                return st
            time.sleep(0.05)
        raise AiosError("TIMEOUT", "task did not settle: " + task_id)

    def require_ok(st, stage):
        if st["state"] != "succeeded":
            report["errors"].append({"stage": stage, "state": st["state"], **(st.get("error") or {})})
        return st["state"] == "succeeded"

    try:
        # ---- 1) reasoning tools: the model must actually emit an OpenAI tool call ----
        agent = core.dispatch(token, "agent.register", {
            "name": "live-reasoner", "definition": {
                "instructions": ("Always call builtin.reason.think once to record your plan, "
                                 "then answer in one short sentence."),
                "tools": ["builtin.reason.think"], "max_steps": 4}})["id"]
        run = core.dispatch(token, "agent.run", {"agent_id": agent,
                                                 "input": "用一句话说明为什么停车时要注意后方来车。",
                                                 "idempotency_key": "live-reason-1"})
        st = settle_run(run["id"], timeout_s)
        report["checks"]["reasoning_run_state"] = st["state"]
        if require_ok(st, "reasoning"):
            events = core.dispatch(token, "run.events", {"run_id": run["id"]})["events"]
            notes = [e for e in events if e["type"] == "reason.note"]
            report["checks"]["reasoning_notes"] = len(notes)
            report["checks"]["reasoning_model_calls"] = st["usage"]["model_calls"]
            report["checks"]["reasoning_final_text_nonempty"] = bool((st["result"] or {}).get("text", "").strip())
            backend = core.runtime.backends.get(category == "generation" and "default" or category)
            report["checks"]["tool_calls_observed"] = bool(getattr(backend, "tool_calls_observed", False))
            if not notes:
                report["errors"].append({"stage": "reasoning", "message": "live model never called builtin.reason.think"})
            if not report["checks"]["reasoning_final_text_nonempty"]:
                report["errors"].append({"stage": "reasoning", "message": "live model returned empty final answer"})

        # ---- 2) session compaction: cross the byte budget, then answer on the real model ----
        session = core.dispatch(token, "session.create", {"name": "live-session"})["id"]
        filler = "请记住这段用于触发压缩的文本。 " * 900
        compacted = False
        for i in range(14):
            task = core.dispatch(token, "ai.generate", {"prompt": filler, "session_id": session,
                                                        "max_tokens": SEED_MAX_TOKENS,
                                                        "idempotency_key": "live-seed-%d" % i})
            ts = settle_task(task["id"], timeout_s)
            if not require_ok(ts, "compaction-seed"):
                break
            view = core.dispatch(token, "session.get", {"session_id": session})
            if i > 0 and len(view.get("messages") or []) <= 8:
                compacted = True
                break
        report["checks"]["compaction_triggered"] = compacted
        if not compacted:
            report["errors"].append({"stage": "compaction", "message": "byte threshold never triggered compaction"})
        post = core.dispatch(token, "ai.generate", {"prompt": "用一句话总结前面提到的主题。",
                                                    "session_id": session, "max_tokens": ANSWER_MAX_TOKENS,
                                                    "idempotency_key": "live-post-compact"})
        ps = settle_task(post["id"], timeout_s)
        report["checks"]["post_compaction_turn_state"] = ps["state"]
        require_ok(ps, "compaction-post")

        # ---- 3) scheduler: a periodic task must fire and run on the live model ----
        sched = core.dispatch(token, "schedule.create", {
            "kind": "agent", "interval_s": MIN_SCHEDULE_INTERVAL_S,
            "request": {"agent_id": agent, "input": "报时：请只回答 ok。"}})
        sid = sched["schedule_id"]
        deadline = time.monotonic() + MIN_SCHEDULE_INTERVAL_S + 45
        fired = None
        while time.monotonic() < deadline:
            got = core.dispatch(token, "schedule.get", {"schedule_id": sid})
            if got.get("last_run"):
                fired = got
                break
            time.sleep(1.0)
        report["checks"]["schedule_fired"] = bool(fired)
        if fired:
            report["checks"]["schedule_fired_count"] = fired.get("fired")
            sr = settle_run(fired["last_run"], timeout_s)
            report["checks"]["schedule_run_state"] = sr["state"]
            require_ok(sr, "scheduler")
        else:
            report["errors"].append({"stage": "scheduler", "message": "schedule never fired"})
        core.dispatch(token, "schedule.delete", {"schedule_id": sid})
    finally:
        core.close()


def main():
    parser = argparse.ArgumentParser(description="Live P1 verification against a real model")
    parser.add_argument("--config", type=Path, default=ROOT / ".aios" / "models.json")
    parser.add_argument("--category", default="generation")
    parser.add_argument("--timeout", type=float, default=120.0, help="per-run settle budget in seconds")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()

    report = {"checks": {}, "errors": [], "skipped": False, "config": str(args.config)}
    try:
        config, name = configured(args.config, args.category)
        report["profile"] = name
        report["model"] = config["categories"][args.category]["profiles"][name].get("model")
    except AiosError as exc:
        report["skipped"] = True
        report["errors"].append(exc.as_dict())
        return finish(report, args.json, 2)

    try:
        run_live(config, args.category, report, args.timeout)
    except AiosError as exc:
        report["errors"].append({"stage": "live", **exc.as_dict()})
        return finish(report, args.json, 1)
    except Exception as exc:  # noqa: BLE001 - a harness fault must be visible, not swallowed
        import traceback
        report["errors"].append({"stage": "harness", "exception": repr(exc),
                                 "traceback": traceback.format_exc()[-1500:]})
        return finish(report, args.json, 1)
    return finish(report, args.json, 0 if not report["errors"] else 1)


def finish(report, as_json, code):
    if as_json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print("[%s] live P1 verification (reasoning / compaction / scheduler)" %
              ("SKIP" if report["skipped"] else ("PASS" if code == 0 else "FAIL")))
        for name, value in report["checks"].items():
            print("  check %s: %s" % (name, value))
        for err in report["errors"]:
            print("  error [%s] %s: %s" % (err.get("stage", "?"), err.get("code", ""), err.get("message", err)))
    return code


if __name__ == "__main__":
    sys.exit(main())
