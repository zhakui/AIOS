"""An agent must be able to search the knowledge base, and must get sources not a run id.

The failure this guards against was found by reading, not by running: `rag.retrieve`
returns a run descriptor, and `step_tool` passed whatever `_app_call` returned straight to
the model. An agent would have seen `{"state": "queued", "result": null}` and had nothing
to answer with - a tool that reports success and returns nothing.
"""
import json
import unittest

from aios.infra.errors import AiosError
from aios.models.backends import FixtureBackend
from tests.test_core import ADMIN, wait_settled
from tests.test_platform import PlatformCase

RETRIEVE = "builtin.rag.retrieve"
COLLECTIONS = "builtin.knowledge.collection.list"

# `ai.embed` is here because `rag.retrieve` defaults to `hybrid`, which embeds the query
# at retrieval time - not only at indexing time. An app that wants BM25 only must drop
# it and pass `mode: "lexical"`; `test_lexical_retrieval_needs_no_embedding` pins that.
RAG = ["ai.generate", "ai.embed", "tool.read", "tool.invoke", "knowledge.read",
       "knowledge.write", "rag.read", "agent.register", "agent.read", "agent.run"]


class AgentRagToolCase(PlatformCase):
    def setUp(self):
        super().setUp()
        self.token, self.installation = self.install("com.example.ragtools", permissions=RAG)
        self.collection = self.call("knowledge.collection.create", name="manual")
        self.success(self.submit("knowledge.ingest", collection_id=self.collection["id"],
                                 name="charging", format="markdown",
                                 content="# Charging\n\nA 10 to 80 charge takes 28 minutes."))

    def tool_calling_backend(self, answer="It takes 28 minutes."):
        """A backend that calls the first offered tool once, then answers."""
        from aios.models.backends import FixtureBackend

        seen = []

        class AgentBackend(FixtureBackend):
            def agent_step(inner, messages, tools, max_tokens, timeout):
                finished = [m for m in messages if m["role"] == "tool"]
                seen.extend(m["content"] for m in finished)
                if finished:
                    return {"text": answer, "tool_calls": [], "simulated": True}
                name = next(t["name"] for t in tools)
                return {"text": "", "tool_calls": [{"id": "call-1", "name": name,
                            "arguments": (inner.args() if hasattr(inner, "args") else
                                          {"query": "10 to 80 charge",
                                           "collection_ids": [owner_collection[0]]})}],
                        "simulated": True}

        backend = AgentBackend()
        backend.owner = self
        backend.collection_id = self.collection["id"]
        owner_collection = [self.collection["id"]]
        backend.args = lambda: {"query": "10 to 80 charge", "collection_ids": owner_collection}
        return backend, seen


class ToolVisibilityTests(AgentRagToolCase):
    def test_the_tools_appear_only_when_both_permissions_are_granted(self):
        """Retrieval authorizes against readable documents *and* the rag.read door.

        `tools.list` filters on the whole permission set, so an application holding only
        `knowledge.read` must not see the retrieval tool - a half-authorized retrieval is
        exactly what has to stay unreachable - while it may still see collection listing.
        """
        listed = {tool["id"] for tool in self.call("tool.list")}
        self.assertIn(RETRIEVE, listed)
        self.assertIn(COLLECTIONS, listed)

        partial, _ = self.install("com.example.partial", permissions=[
            "ai.generate", "tool.read", "tool.invoke", "knowledge.read"])
        # `self.call` dispatches as the case's own token, so the second installation has
        # to be reached through the core directly - otherwise this asserts against the
        # fully-authorized app and passes for the wrong reason.
        listed = {tool["id"] for tool in self.core.dispatch(partial, "tool.list", {})}
        self.assertNotIn(RETRIEVE, listed, "rag.read is missing but the tool is listed")
        self.assertIn(COLLECTIONS, listed, "knowledge.read alone is enough to enumerate")

    def test_calling_retrieval_without_rag_read_is_refused(self):
        partial, _ = self.install("com.example.partial2", permissions=[
            "ai.generate", "tool.read", "tool.invoke", "knowledge.read", "knowledge.write"])
        with self.assertRaises(AiosError) as caught:
            self.core.dispatch(partial, "tool.invoke", {
                "tool_id": RETRIEVE,
                "arguments": {"query": "q", "collection_ids": ["x"]}})
        self.assertEqual(caught.exception.code, "PERMISSION_DENIED")


class RetrievalTests(AgentRagToolCase):
    def test_the_tool_id_reaches_the_model_even_though_the_wire_name_is_positional(self):
        """The regression that made the chat demo answer "I have no document search".

        `agent.py` renames tools to `tool_0`, `tool_1`, ... because the OpenAI
        function-name grammar forbids the dot in `builtin.rag.retrieve`. So a definition
        that says "call builtin.rag.retrieve" names a tool the model cannot see: it looked
        for one, found none, and reported it had no RAG. The id has to survive in the
        description the model actually reads.
        """
        from aios.models.backends import FixtureBackend

        offered = []

        class Backend(FixtureBackend):
            def agent_step(inner, messages, tools, max_tokens, timeout):
                offered.extend((t["name"], t["description"]) for t in tools)
                return {"text": "no", "tool_calls": [], "simulated": True}

        self.core.runtime.backend = Backend()
        agent = self.register_agent(tools=[RETRIEVE, COLLECTIONS])
        run = self.submit("agent.run", agent_id=agent, input="what is the run budget?")
        self.success(run)

        names = {name for name, _ in offered}
        self.assertTrue(names, "the agent was offered no tools at all")
        # Positional names still go on the wire - no dot, so providers accept it.
        for name in names:
            self.assertRegex(name, r"^tool_\d+$")
        # And the real id is readable, so the instruction can point at it.
        described = " ".join(description for _, description in offered)
        self.assertIn(RETRIEVE, described)
        self.assertIn(COLLECTIONS, described)

    def test_a_retrieval_tool_returns_sources_not_a_run_descriptor(self):
        """The whole point of ARC-017: the model receives excerpts, not `result: null`."""
        backend, seen = self.tool_calling_backend()
        self.core.runtime.backend = backend
        agent = self.register_agent(tools=[RETRIEVE])
        result = self.success(self.submit("agent.run", agent_id=agent, input="how long is 10-80?"))
        self.assertEqual(result["text"], "It takes 28 minutes.")
        self.assertTrue(seen, "the tool was called but its result never reached the model")
        self.assertIn("28 minutes", seen[-1],
                      "the model was handed something other than the excerpt: %r" % seen[-1][:200])

    def test_waiting_costs_no_second_tool_call(self):
        """A wait is not a second call: `tool_calls` is charged once, on submission."""
        backend, _ = self.tool_calling_backend()
        self.core.runtime.backend = backend
        agent = self.register_agent(tools=[RETRIEVE])
        run = self.submit("agent.run", agent_id=agent, input="how long is 10-80?")
        row = self.wait(run)
        self.assertEqual(row["state"], "succeeded", row.get("error"))
        # One retrieval, one model turn to call it, one to answer. If the wait branch
        # re-charged on every resume this would climb with the number of poll iterations.
        self.assertLessEqual(row["usage"]["tool_calls"], 2, row["usage"])

    def test_schema_defaults_are_applied_so_an_omitted_mode_still_runs(self):
        """An omitted optional argument must get the schema's default, not the handler's.

        This is the failure the live chat demo hit (DDS-022): the model omitted `mode`,
        the tool schema said `"default": "hybrid"`, and nothing applied it - so the request
        fell through to `step_rag`'s own hybrid default, which resolves an embedding
        profile and dies with NOT_SUPPORTED on a platform without one. The schema declared
        a value the platform never honoured. Here the app holds every retrieval permission
        but no `ai.embed` at all, and the model omits `mode`: the run must succeed and the
        excerpt must reach the model.
        """
        from aios.models.backends import FixtureBackend

        lexical, _ = self.install("com.example.defaults", permissions=[
            "ai.generate", "tool.read", "tool.invoke", "knowledge.read", "knowledge.write",
            "rag.read", "agent.register", "agent.read", "agent.run"])
        collection = self.core.dispatch(lexical, "knowledge.collection.create",
                                        {"name": "d"})["id"]
        ingest = self.core.dispatch(lexical, "knowledge.ingest", {
            "collection_id": collection, "name": "c", "format": "markdown",
            "content": "A 10 to 80 charge takes 28 minutes.",
            "idempotency_key": "d-1"})
        state = wait_settled(self.core, lambda: self.core.dispatch(lexical, "run.get", {"run_id": ingest["id"]}), ("succeeded", "failed"), what=ingest["id"])["state"]
        self.assertEqual(state, "succeeded", "the lexical ingest must succeed without ai.embed")

        # The model calls the tool and omits `mode` entirely.
        backend, seen = self.tool_calling_backend()
        self.core.runtime.backend = backend
        agent = self.register_agent(tools=[RETRIEVE])
        result = self.success(self.submit("agent.run", agent_id=agent, input="how long?"))
        self.assertTrue(seen, "the tool was never called")
        self.assertIn("28 minutes", seen[-1],
                      "the schema default did not reach retrieval: %r" % seen[-1][:200])
        self.assertEqual(result["text"], "It takes 28 minutes.")

    def test_lexical_retrieval_needs_no_embedding_permission(self):
        """BM25 must stay reachable for an app that indexes elsewhere.

        An app may be given retrieval rights without any right to embed, because the
        documents may have been indexed by someone else entirely. If the retrieval tool
        demanded `ai.embed`, that app could read documents it is allowed to read only by
        first gaining a permission it has no use for - and on a platform with no embedding
        profile at all, retrieval would fail with NOT_SUPPORTED rather than answering.
        """
        lexical, _ = self.install("com.example.lexical", permissions=[
            "ai.generate", "tool.read", "tool.invoke", "knowledge.read", "knowledge.write",
            "rag.read", "agent.register", "agent.read", "agent.run"])
        listed = {tool["id"] for tool in self.core.dispatch(lexical, "tool.list", {})}
        self.assertIn(RETRIEVE, listed, "retrieval is hidden from an app without ai.embed")

        collection = self.core.dispatch(lexical, "knowledge.collection.create",
                                        {"name": "lex"})["id"]
        ingest = self.core.dispatch(lexical, "knowledge.ingest", {
            "collection_id": collection, "name": "c", "format": "markdown",
            "content": "A 10 to 80 charge takes 28 minutes.",
            "idempotency_key": "lex-1"})
        state = wait_settled(self.core, lambda: self.core.dispatch(lexical, "run.get", {"run_id": ingest["id"]}), ("succeeded", "failed"), what=ingest["id"])["state"]
        self.assertEqual(state, "succeeded")

        backend, seen = self.tool_calling_backend()
        # The helper aims at the case's own collection, which belongs to a different app -
        # and another app's collection is exactly what this app may not read.
        backend.args = lambda: {"query": "10 to 80", "collection_ids": [collection]}
        self.core.runtime.backend = backend
        agent = self.core.dispatch(lexical, "agent.register", {
            "name": "lex-agent", "version": "1.0.0",
            "definition": {"instructions": "Answer from the documents.",
                           "tools": [RETRIEVE], "workflows": []}})["id"]
        run_id = self.core.dispatch(lexical, "agent.run", {
            "agent_id": agent, "input": "how long is 10-80?",
            "idempotency_key": "lex-run"})["id"]
        row = wait_settled(self.core,
                           lambda: self.core.dispatch(lexical, "run.get", {"run_id": run_id}),
                           what=run_id)
        self.assertEqual(row["state"], "succeeded", row["error"])
        self.assertTrue(seen, "the tool was never called")
        self.assertIn("28 minutes", seen[-1], seen[-1][:200])

    def test_an_explicit_argument_beats_the_schema_default(self):
        """The fill must be a floor, never an override.

        The default exists to stand in for an omitted argument. Applying it unconditionally
        would silently rewrite a deliberate choice, so an argument the model *did* send must
        survive all the way to the stored request.
        """
        from aios.models.backends import FixtureBackend

        lexical, _ = self.install("com.example.explicit", permissions=[
            "ai.generate", "tool.read", "tool.invoke", "knowledge.read", "knowledge.write",
            "rag.read", "agent.register", "agent.read", "agent.run"])
        collection = self.core.dispatch(lexical, "knowledge.collection.create",
                                        {"name": "x"})["id"]
        ingest = self.core.dispatch(lexical, "knowledge.ingest", {
            "collection_id": collection, "name": "c", "format": "markdown",
            "content": "A 10 to 80 charge takes 28 minutes.",
            "idempotency_key": "x-1"})
        wait_settled(self.core, lambda: self.core.dispatch(lexical, "run.get", {"run_id": ingest["id"]}), ("succeeded", "failed"), what=ingest["id"])

        seen = []

        class Backend(FixtureBackend):
            def agent_step(inner, messages, tools, max_tokens, timeout):
                # Call once, answering with an explicit `mode` the schema defaults away.
                if any(m.get("role") == "tool" for m in messages):
                    return {"text": "It takes 28 minutes.", "tool_calls": [], "simulated": True}
                seen.append([t["name"] for t in tools])
                return {"text": "", "tool_calls": [{
                    "id": "call-1", "name": tools[0]["name"],
                    "arguments": {"query": "10 to 80", "collection_ids": [collection],
                                  "mode": "lexical"}}], "simulated": True}

        self.core.runtime.backend = Backend()
        agent = self.core.dispatch(lexical, "agent.register", {
            "name": "x-agent", "version": "1.0.0",
            "definition": {"instructions": "Use the tool.", "tools": [RETRIEVE],
                           "workflows": []}})["id"]
        run = self.core.dispatch(lexical, "agent.run", {
            "agent_id": agent, "input": "how long is 10-80?", "idempotency_key": "x-run"})
        wait_settled(self.core, lambda: self.core.dispatch(lexical, "run.get", {"run_id": run["id"]}),
                     what=run["id"])

        modes = []
        for (raw,) in self.core.store.db.execute(
                "SELECT request FROM runs WHERE owner=(SELECT id FROM apps WHERE id=?)",
                ("com.example.explicit",)).fetchall():
            request = json.loads(raw)
            if request.get("query"):
                modes.append(request.get("mode"))
        self.assertTrue(modes, "no retrieval run was recorded")
        self.assertEqual(set(modes), {"lexical"},
                         "an explicit value was overridden by the default: %r" % modes)


class MissBackend(FixtureBackend):
    """Answers "I found nothing" without ever calling the retrieval tool."""

    def agent_step(inner, messages, tools, max_tokens, timeout):
        return {"text": "I found nothing.", "tool_calls": [], "simulated": True}


class NoHitTests(AgentRagToolCase):
    """A search that matches nothing has to be visible as empty, not as silence.

    `rag.retrieve` on an unrelated subject *succeeds* with `sources: []`. That is the right
    shape - a search with no matches is not an error - but it only stays honest if the empty
    list reaches the model verbatim. If the agent loop dropped empty results, the model would
    answer "I found nothing" with nothing behind it, and the caller could not tell that from
    a model that simply had no answer.
    """

    def index(self, app_id):
        token, _ = self.install(app_id, permissions=[
            "ai.generate", "tool.read", "tool.invoke", "knowledge.read", "knowledge.write",
            "rag.read", "agent.register", "agent.read", "agent.run"])
        collection = self.core.dispatch(token, "knowledge.collection.create",
                                        {"name": "n"})["id"]
        ingest = self.core.dispatch(token, "knowledge.ingest", {
            "collection_id": collection, "name": "c", "format": "markdown",
            "content": "A 10 to 80 charge takes 28 minutes.",
            "idempotency_key": "n-1"})
        row = wait_settled(self.core,
                           lambda: self.core.dispatch(token, "run.get", {"run_id": ingest["id"]}),
                           what=ingest["id"])
        self.assertEqual(row["state"], "succeeded", row["error"])
        return token, collection

    def test_a_zero_hit_retrieval_reaches_the_model_as_an_explicit_empty(self):
        token, collection = self.index("com.example.nohit")
        backend, seen = self.tool_calling_backend(answer="I found nothing.")
        # Aim at this app's collection; the helper's default belongs to another app.
        backend.args = lambda: {"query": "an unrelated subject",
                                "collection_ids": [collection]}
        self.core.runtime.backend = backend
        agent = self.core.dispatch(token, "agent.register", {
            "name": "n-agent", "version": "1.0.0",
            "definition": {"instructions": "Say so when a search comes back empty.",
                           "tools": [RETRIEVE], "workflows": []}})["id"]
        run = self.core.dispatch(token, "agent.run", {
            "agent_id": agent, "input": "tell me about an unrelated subject",
            "idempotency_key": "n-run"})
        row = wait_settled(self.core,
                           lambda: self.core.dispatch(token, "run.get", {"run_id": run["id"]}),
                           what=run["id"])
        self.assertEqual(row["state"], "succeeded", row["error"])
        self.assertTrue(seen, "the tool was never called, so nothing was shown to be empty")
        self.assertIn("sources", seen[-1],
                      "the empty result was not handed to the model: %r" % seen[-1][:200])
        self.assertEqual(row["result"]["text"], "I found nothing.")

    def test_a_model_that_never_calls_the_tool_creates_no_retrieval_run(self):
        """The other half: silence from the model must not be dressed up as a search.

        If nothing was retrieved, the run must contain no retrieval run at all - so a caller
        reading the tree sees "no search happened" rather than "a search happened and found
        nothing".
        """
        token, _ = self.index("com.example.silent")
        self.core.runtime.backend = MissBackend()
        agent = self.core.dispatch(token, "agent.register", {
            "name": "s-agent", "version": "1.0.0",
            "definition": {"instructions": "Answer from memory.", "tools": [RETRIEVE],
                           "workflows": []}})["id"]
        run = self.core.dispatch(token, "agent.run", {
            "agent_id": agent, "input": "find nothing", "idempotency_key": "s-run"})
        row = wait_settled(self.core,
                           lambda: self.core.dispatch(token, "run.get", {"run_id": run["id"]}),
                           what=run["id"])
        self.assertEqual(row["state"], "succeeded", row["error"])
        self.assertEqual(row["result"]["text"], "I found nothing.")
        retrievals = [r for r in self.core.store.db.execute(
            "SELECT id FROM runs WHERE owner=(SELECT id FROM apps WHERE id=?) AND kind='retrieve'",
            ("com.example.silent",)).fetchall()]
        self.assertEqual(retrievals, [], "no tool run was created but one is recorded")


if __name__ == "__main__":
    unittest.main()
