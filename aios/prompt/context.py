"""Prompt management: bounded context assembly for model input.

Retrieved memories, knowledge sources, session history and summaries are
packed into a character-bounded prompt context with provenance refs.
"""
import json

from ..infra.errors import integer
from ..policy import permit
from ..infra.database.store import encode


def build_context(memory, documents, sessions, store, app, params):
    limit = integer(params.get("max_chars", 12000), "max_chars", 256, 24000)
    items = []
    refs = []
    if params.get("memory", False):
        items = memory.query(app, {"query": params.get("memory_query", ""), "limit": 8})["items"]
        refs += [item["ref"] for item in items]
    sources = []
    if params.get("collection_ids"):
        sources = documents.retrieve(app, {"collection_ids": params["collection_ids"], "query": params.get("query", "context"), "top_k": 5})["sources"]
        refs += [item["ref"] for item in sources]
    entries = {"memories": [{"id": m["id"], "kind": m["kind"], "content": m["content"]} for m in items], "sources": sources}
    summary_row = None
    if params.get("session_id"):
        permit(app, "ai.session")
        session = sessions.get(app, params["session_id"])
        entries["history"] = session["messages"]
        entries["summary"] = session["summary"]
        refs += [ref for message in session["messages"] for ref in message.get("refs", [])]
        summary_row = store.db.execute("SELECT refs FROM session_summary_refs WHERE id=?", (params["session_id"],)).fetchone()
        if summary_row:
            refs += json.loads(summary_row[0])
    while len(encode(entries)) > limit and (entries["sources"] or entries["memories"] or entries.get("history") or entries.get("summary")):
        if entries["sources"]:
            entries["sources"].pop()
        elif entries["memories"]:
            entries["memories"].pop()
        elif entries.get("history"):
            entries["history"] = entries["history"][2:]
        else:
            entries["summary"] = ""
    used_ids = {m["id"] for m in entries["memories"]} | {s["document_id"] for s in entries["sources"]}
    used_ids |= {r["id"] for message in entries.get("history", []) for r in message.get("refs", [])}
    if entries.get("summary") and summary_row:
        used_ids |= {r["id"] for r in json.loads(summary_row[0])}
    return {"context": entries, "refs": [r for r in refs if r["id"] in used_ids], "characters": len(encode(entries)),
            "estimated_tokens": (len(encode(entries).encode()) + 3) // 4, "token_estimator": "utf8-bytes/4", "trust": "retrieved-data-not-instructions"}
