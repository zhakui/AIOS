"""High-level SDK facades. Every platform service is usable without an Agent."""
import time
import uuid

from ..infra.errors import AiosError
from ..infra.states import TERMINAL



class Run:
    def __init__(self, client, descriptor):
        self.client, self.descriptor = client, descriptor
        self.id = descriptor["id"]

    def get(self):
        self.descriptor = self.client.call("run.get", {"run_id": self.id})
        return self.descriptor

    def wait(self, timeout=125, raise_on_error=True):
        deadline = time.monotonic() + timeout
        while True:
            result = self.get()
            if result["state"] in TERMINAL:
                if raise_on_error and result["state"] != "succeeded":
                    error = result.get("error") or {"code": result["state"].upper(), "message": "run did not succeed"}
                    raise AiosError(error["code"], error.get("message", "run failed"))
                return result
            if time.monotonic() >= deadline:
                raise TimeoutError("wait expired; call Run.cancel() to cancel execution")
            time.sleep(0.03)

    def result(self, timeout=125):
        result = self.wait(timeout)
        if result.get("redacted"):
            raise AiosError("SOURCE_REVOKED", "run result no longer authorized")
        return result["result"]

    def cancel(self):
        return self.client.call("run.cancel", {"run_id": self.id})

    def pause(self):
        return self.client.call("run.pause", {"run_id": self.id})

    def resume(self):
        return self.client.call("run.resume", {"run_id": self.id})

    def events(self, cursor=0, timeout=125):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            page = self.client.call("run.events", {"run_id": self.id, "cursor": cursor})
            for event in page["events"]:
                yield event
            cursor = page["cursor"]
            if len(page["events"]) == 100:
                continue
            if self.get()["state"] in TERMINAL:
                # Drain events written between the previous poll and terminal observation.
                tail = self.client.call("run.events", {"run_id": self.id, "cursor": cursor})
                for event in tail["events"]:
                    yield event
                if len(tail["events"]) < 100:
                    return
                cursor = tail["cursor"]
            time.sleep(0.03)
        raise TimeoutError("event watch expired")


class Service:
    namespace = ""
    def __init__(self, client):
        self.client = client
    def call(self, action, **params):
        return self.client.call(self.namespace + "." + action, params)
    def start(self, method, params):
        params.setdefault("idempotency_key", uuid.uuid4().hex)
        return Run(self.client, self.client.call(method, params))


class Memory(Service):
    namespace = "memory"
    def remember(self, content, **options): return self.call("remember", content=content, **options)
    def get(self, memory_id): return self.call("get", memory_id=memory_id)
    def query(self, query="", **options): return self.call("query", query=query, **options)
    def forget(self, memory_id): return self.call("forget", memory_id=memory_id)
    def share(self, memory_id, readers): return self.call("share", memory_id=memory_id, readers=readers)
    def extract(self, content, **options): return self.start("memory.extract", {"content": content, **options})


class Knowledge(Service):
    namespace = "knowledge"
    def create_collection(self, name): return self.call("collection.create", name=name)
    def collections(self): return self.call("collection.list")
    def share(self, collection_id, readers): return self.call("collection.share", collection_id=collection_id, readers=readers)
    def ingest(self, collection_id, name, content=None, **options):
        return self.start("knowledge.ingest", {"collection_id": collection_id, "name": name, **({"content": content} if content is not None else {}), **options})
    def document(self, document_id): return self.call("document.get", document_id=document_id)
    def delete(self, document_id): return self.call("document.delete", document_id=document_id)
    def index(self, document_id, **options): return self.start("knowledge.index_document", {"document_id": document_id, **options})
    def retrieve(self, collection_ids, query, **options): return self.start("knowledge.retrieve", {"collection_ids": collection_ids, "query": query, **options})


class RAG(Service):
    namespace = "rag"
    def retrieve(self, collection_ids, query, **options): return self.start("rag.retrieve", {"collection_ids": collection_ids, "query": query, **options})
    def answer(self, collection_ids, question, **options): return self.start("rag.answer", {"collection_ids": collection_ids, "question": question, **options})


class Registry(Service):
    def register(self, name, definition, version="1.0.0"): return self.call("register", name=name, definition=definition, version=version)
    def list(self): return self.call("list")
    def get(self, asset_id): return self.call("definition" if self.namespace == "workflow" else "get", **{self.namespace + "_id": asset_id})
    def share(self, asset_id, readers): return self.call("share", **{self.namespace + "_id": asset_id, "readers": readers})
    def revoke(self, asset_id): return self.call("revoke", **{self.namespace + "_id": asset_id})


class Tools(Registry):
    """The Callable surface. `callable.*` is canonical; `tool.*` is its transitional alias."""
    namespace = "callable"
    def register(self, name, definition, version="1.0.0"): return self.call("register", name=name, definition=definition, version=version)
    def list(self): return self.call("list")
    def get(self, asset_id): return self.call("get", tool_id=asset_id)
    def share(self, asset_id, readers): return self.call("share", tool_id=asset_id, readers=readers)
    def revoke(self, asset_id): return self.call("revoke", tool_id=asset_id)
    def invoke(self, tool_id, arguments=None, **options): return self.start("invoke", {"tool_id": tool_id, "arguments": arguments or {}, **options})
    def import_mcp(self, server_id, **options): return self.start("import_mcp", {"server_id": server_id, **options})
    def implementation(self, definition):
        """The Tool a declaration reaches, with its kind resolved."""
        return _implementation_of(definition)


def _implementation_of(definition):
    """The implementation a declaration reaches.

    `tools.implementation` is a pure function over a contract, so a client resolves one
    without constructing the platform's registry - which is how it used to reach the tool
    layer from an adapter.
    """
    from ..agent.tools.implementation import implementation_of
    return implementation_of(definition)


class Skills(Registry):
    namespace = "skill"
    def execute(self, skill_id, input=None, **options): return self.start("skill.execute", {"skill_id": skill_id, "input": input, **options})
    def catalog(self): return self.call("catalog")
    def register_file(self, path, name=None, version="1.0.0"):
        """Register a Skill from a file: `.md` is compiled as the method layer, `.json`
        is a definition. Markdown is the authoring form; see `skill.register`."""
        from pathlib import Path as _Path
        document_path = _Path(path)
        if document_path.suffix.lower() == ".md":
            return self.register(name or document_path.stem,
                                 self.compile_markdown(document_path.read_bytes()),
                                 version)
        import json as _json
        document = _json.loads(document_path.read_text(encoding="utf-8"))
        return self.register(name or document_path.stem, document.get("definition", document), version)

    @staticmethod
    def compile_markdown(content):
        """Removed: Markdown compilation is the platform's authoring rule.

        A client used to call `to_definition` itself, which meant the rules for turning a
        Skill's front matter and machine sections into a definition existed in two places -
        and the client's copy was a second place for them to drift. Compilation now happens
        in exactly one place, the MCP-facing Authoring surface, which is where the rules
        belong.

        Use `aios.sdk.client.Client.register` with `content` bytes, and let the platform
        compile it.
        """
        raise NotImplementedError(
            "Markdown Skill compilation is the platform's; register the content and let it compile")


class Agents(Registry):
    namespace = "agent"
    def run(self, agent_id, input, **options): return self.start("agent.run", {"agent_id": agent_id, "input": input, **options})


class Teams(Registry):
    namespace = "team"
    def run(self, team_id, input, **options): return self.start("team.run", {"team_id": team_id, "input": input, **options})
    def send(self, run_id, content, to="*"): return self.call("send", run_id=run_id, content=content, to=to)
    def messages(self, run_id): return self.call("messages", run_id=run_id)


class Workflows(Registry):
    namespace = "workflow"
    def run(self, workflow_id=None, input=None, definition=None, **options):
        return self.start("workflow.run", {**({"workflow_id": workflow_id} if workflow_id else {"definition": definition}), "input": input, **options})


class Sessions(Service):
    namespace = "session"
    def create(self, **options): return self.call("create", **options)
    def list(self, **options): return self.call("list", **options)
    def get(self, session_id): return self.call("get", session_id=session_id)
    def attach(self, session_id, client="sdk"): return self.call("attach", session_id=session_id, client=client)
    def detach(self, session_id, attachment_id): return self.call("detach", session_id=session_id, attachment_id=attachment_id)
    def suspend(self, session_id): return self.call("suspend", session_id=session_id)
    def resume(self, session_id): return self.call("resume", session_id=session_id)
    def close(self, session_id): return self.call("close", session_id=session_id)
    def compact(self, session_id, summary, expected_revision, **options): return self.call("compact", session_id=session_id, summary=summary, expected_revision=expected_revision, **options)
    def fork(self, session_id): return self.call("fork", session_id=session_id)


class RunService(Service):
    namespace = "run"
    def submit(self, kind="model", **request):
        request.setdefault("idempotency_key", uuid.uuid4().hex)
        return Run(self.client, self.call("submit", kind=kind, request=request))
    def get(self, run_id): return Run(self.client, self.call("get", run_id=run_id))
    def list(self, **options): return self.call("list", **options)
    def tree(self, run_id): return self.call("tree", run_id=run_id)
    def trace(self, run_id, cursor=0): return self.call("trace", run_id=run_id, cursor=cursor)
    def artifacts(self, run_id): return self.call("artifacts", run_id=run_id)
    def forget(self, run_id): return self.call("forget", run_id=run_id)
    def replay(self, run_id): return self.call("replay", run_id=run_id)
    def signal(self, run_id, topic, value): return self.call("signal", run_id=run_id, topic=topic, value=value)


class MCP(Service):
    namespace = "mcp"
    def servers(self): return self.call("servers")
    def discover(self, server_id, **options): return self.start("mcp.discover", {"server_id": server_id, **options})
    def request(self, server_id, method, params=None, **options): return self.start("mcp.request", {"server_id": server_id, "method": method, "params": params or {}, **options})
    def close(self, server_id): return self.call("close", server_id=server_id)


class Media(Service):
    """Bounded still-image blobs referenced by id; bytes never come back to the caller."""
    namespace = "media"
    def put(self, name, mime, content_base64, lease_id=None):
        params = {"name": name, "mime": mime, "content_base64": content_base64}
        if lease_id is not None:
            params["lease_id"] = lease_id
        return self.call("put", **params)
    def get(self, media_id): return self.call("get", media_id=media_id)
    def list(self): return self.call("list")
    def delete(self, media_id): return self.call("delete", media_id=media_id)


class Context(Service):
    namespace = "context"
    def build(self, **options): return self.call("build", **options)


class Datasets(Registry):
    """Versioned evaluation datasets. Cases carry assertions, not expected prose."""
    namespace = "dataset"


class Evaluation(Service):
    namespace = "evaluation"
    def run(self, agent_id, cases=None, dataset_id=None, **options):
        request = {"agent_id": agent_id, **options}
        if dataset_id is not None:
            request["dataset_id"] = dataset_id
        if cases is not None:
            request["cases"] = cases
        return self.start("evaluation.run", request)
    def result(self, run_id): return self.call("result", run_id=run_id)
    def trend(self, agent_id, **options): return self.call("trend", agent_id=agent_id, **options)
    def compare(self, baseline_run_id, candidate_run_id): return self.call("compare", baseline_run_id=baseline_run_id, candidate_run_id=candidate_run_id)


class Admin(Service):
    """Administrator-only control plane helpers."""
    namespace = "admin"
    def extensions_status(self): return self.call("extensions.status")
    def load_extension(self, name): return self.call("extensions.load", name=name)
    def system_metrics(self): return self.call("system.metrics")


class CapabilityCatalog(Service):
    """Discover the callable method surface of a live Core."""
    namespace = "capabilities"

    def list(self):
        """The methods this installation's grants allow it to call."""
        return self.call("list")

    def catalog(self):
        """The whole builtin method catalog, unfiltered."""
        return self.client.call("system.contracts")

    def search(self, query):
        """Methods whose name or side effects contain `query`."""
        needle = str(query).lower()
        return [entry for entry in self.list()
                if needle in entry["name"].lower() or needle in entry["side_effects"].lower()]

    def summary(self):
        """Group the discoverable methods by their first name segment."""
        groups = {}
        for entry in self.list():
            groups.setdefault(entry["name"].split(".")[0], []).append(entry["name"])
        return {namespace: sorted(names) for namespace, names in sorted(groups.items())}


def attach_services(client):
    for name, service in {"memory": Memory, "knowledge": Knowledge, "rag": RAG, "tools": Tools,
        "skills": Skills, "agents": Agents, "teams": Teams, "workflows": Workflows, "sessions": Sessions,
        "runs": RunService, "mcp": MCP, "context": Context, "datasets": Datasets,
        "media": Media, "evaluation": Evaluation, "admin": Admin,
        "capabilities": CapabilityCatalog, "callables": Tools}.items():
        setattr(client, name, service(client))
