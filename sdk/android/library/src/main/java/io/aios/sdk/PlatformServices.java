package io.aios.sdk;

import java.io.IOException;
import java.util.UUID;

/** Independent service facades. Responses are API envelopes; async calls return run descriptors. */
public final class PlatformServices {
    private PlatformServices() { }
    private static String q(String value) { return AiosClient.quote(value); }
    private static String id(String name, String value) { return "{" + q(name) + ":" + q(value) + "}"; }

    public static class Service {
        protected final AiosClient client;
        protected final String namespace;
        Service(AiosClient client, String namespace) { this.client = client; this.namespace = namespace; }
        public String call(String action, String paramsJson) throws IOException { return client.call(namespace + "." + action, paramsJson); }
    }
    public static class Registry extends Service {
        Registry(AiosClient client, String namespace) { super(client, namespace); }
        public String register(String paramsJson) throws IOException { return call("register", paramsJson); }
        public String list() throws IOException { return call("list", "{}"); }
        public String get(String assetId) throws IOException { return call("get", id(namespace + "_id", assetId)); }
        // A workflow is read by definition; both actions are part of the public surface.
        public String definition(String assetId) throws IOException { return call("definition", id("workflow_id", assetId)); }
        public String share(String paramsJson) throws IOException { return call("share", paramsJson); }
        public String revoke(String assetId) throws IOException { return call("revoke", id(namespace + "_id", assetId)); }
    }
    public static final class Memory extends Service {
        Memory(AiosClient client) { super(client, "memory"); }
        public String remember(String key, String content) throws IOException { return call("remember", "{\"key\":" + q(key) + ",\"content\":" + q(content) + "}"); }
        public String remember(String paramsJson) throws IOException { return call("remember", paramsJson); }
        public String get(String memoryId) throws IOException { return call("get", id("memory_id", memoryId)); }
        public String query(String query) throws IOException { return call("query", id("query", query)); }
        public String share(String paramsJson) throws IOException { return call("share", paramsJson); }
        public String forget(String memoryId) throws IOException { return call("forget", id("memory_id", memoryId)); }
        public String extract(String paramsJson) throws IOException { return call("extract", paramsJson); }
    }
    public static final class Knowledge extends Service {
        Knowledge(AiosClient client) { super(client, "knowledge"); }
        public String createCollection(String name) throws IOException { return call("collection.create", id("name", name)); }
        public String collections() throws IOException { return call("collection.list", "{}"); }
        public String share(String paramsJson) throws IOException { return call("collection.share", paramsJson); }
        public String ingest(String paramsJson) throws IOException { return call("ingest", paramsJson); }
        public String ingest(String collectionId, String name, String content) throws IOException {
            return ingest("{\"collection_id\":" + q(collectionId) + ",\"name\":" + q(name) + ",\"content\":" + q(content) + ",\"idempotency_key\":" + q(UUID.randomUUID().toString()) + "}");
        }
        public String document(String documentId) throws IOException { return call("document.get", id("document_id", documentId)); }
        public String delete(String documentId) throws IOException { return call("document.delete", id("document_id", documentId)); }
        public String index(String paramsJson) throws IOException { return call("index_document", paramsJson); }
        public String retrieve(String paramsJson) throws IOException { return call("retrieve", paramsJson); }
        public String indexObject(String paramsJson) throws IOException { return call("index", paramsJson); }
        public String vectorSearch(String paramsJson) throws IOException { return call("vector_search", paramsJson); }
        public String search(String query) throws IOException { return call("search", id("query", query)); }
        public String derive(String paramsJson) throws IOException { return call("derive", paramsJson); }
    }    public static final class RAG extends Service {
        RAG(AiosClient client) { super(client, "rag"); }
        public String retrieve(String paramsJson) throws IOException { return call("retrieve", paramsJson); }
        public String answer(String paramsJson) throws IOException { return call("answer", paramsJson); }
    }
    public static final class Tools extends Registry {
        Tools(AiosClient client) { super(client, "tool"); }
        public String invoke(String paramsJson) throws IOException { return call("invoke", paramsJson); }
        public String invoke(String toolId, String argumentsJson) throws IOException {
            return invoke("{\"tool_id\":" + q(toolId) + ",\"arguments\":" + argumentsJson + ",\"idempotency_key\":" + q(UUID.randomUUID().toString()) + "}");
        }
        public String importMcp(String paramsJson) throws IOException { return call("import_mcp", paramsJson); }
    }
    public static final class Skills extends Registry {
        Skills(AiosClient client) { super(client, "skill"); }
        public String execute(String paramsJson) throws IOException { return call("execute", paramsJson); }
        public String catalog() throws IOException { return call("catalog", "{}"); }
    }
    public static final class Agents extends Registry {
        Agents(AiosClient client) { super(client, "agent"); }
        public String run(String paramsJson) throws IOException { return call("run", paramsJson); }
        public String share(String paramsJson) throws IOException { return call("share", paramsJson); }
        public String revoke(String agentId) throws IOException { return call("revoke", id("agent_id", agentId)); }
    }
    public static final class Teams extends Registry {
        Teams(AiosClient client) { super(client, "team"); }
        public String run(String paramsJson) throws IOException { return call("run", paramsJson); }
        public String send(String paramsJson) throws IOException { return call("send", paramsJson); }
        public String messages(String runId) throws IOException { return call("messages", id("run_id", runId)); }
        public String share(String paramsJson) throws IOException { return call("share", paramsJson); }
        public String revoke(String teamId) throws IOException { return call("revoke", id("team_id", teamId)); }
    }
    public static final class Workflows extends Registry {
        Workflows(AiosClient client) { super(client, "workflow"); }
        public String run(String paramsJson) throws IOException { return call("run", paramsJson); }
        public String submit(String paramsJson) throws IOException { return call("submit", paramsJson); }
        public String cancel(String workflowId) throws IOException { return call("cancel", id("workflow_id", workflowId)); }
        public String resume(String workflowId) throws IOException { return call("resume", id("workflow_id", workflowId)); }
        public String forget(String workflowId) throws IOException { return call("forget", id("workflow_id", workflowId)); }
    }
    public static final class Sessions extends Service {
        Sessions(AiosClient client) { super(client, "session"); }
        public String create(String paramsJson) throws IOException { return call("create", paramsJson); }
        public String list() throws IOException { return call("list", "{}"); }
        public String get(String sessionId) throws IOException { return call("get", id("session_id", sessionId)); }
        public String attach(String paramsJson) throws IOException { return call("attach", paramsJson); }
        public String detach(String paramsJson) throws IOException { return call("detach", paramsJson); }
        public String compact(String paramsJson) throws IOException { return call("compact", paramsJson); }
        public String fork(String sessionId) throws IOException { return call("fork", id("session_id", sessionId)); }
        public String suspend(String sessionId) throws IOException { return call("suspend", id("session_id", sessionId)); }
        public String resume(String sessionId) throws IOException { return call("resume", id("session_id", sessionId)); }
        public String close(String sessionId) throws IOException { return call("close", id("session_id", sessionId)); }
    }
    public static final class Runs extends Service {
        Runs(AiosClient client) { super(client, "run"); }
        public String submit(String paramsJson) throws IOException { return call("submit", paramsJson); }
        public String get(String runId) throws IOException { return call("get", id("run_id", runId)); }
        public String list() throws IOException { return call("list", "{}"); }
        public String events(String runId, long cursor) throws IOException { return call("events", "{\"run_id\":" + q(runId) + ",\"cursor\":" + cursor + "}"); }
        public String pause(String runId) throws IOException { return call("pause", id("run_id", runId)); }
        public String resume(String runId) throws IOException { return call("resume", id("run_id", runId)); }
        public String cancel(String runId) throws IOException { return call("cancel", id("run_id", runId)); }
        public String forget(String runId) throws IOException { return call("forget", id("run_id", runId)); }
        public String artifacts(String runId) throws IOException { return call("artifacts", id("run_id", runId)); }
        public String replay(String runId) throws IOException { return call("replay", id("run_id", runId)); }
        public String signal(String paramsJson) throws IOException { return call("signal", paramsJson); }
    }
    public static final class MCP extends Service {
        MCP(AiosClient client) { super(client, "mcp"); }
        public String servers() throws IOException { return call("servers", "{}"); }
        public String discover(String paramsJson) throws IOException { return call("discover", paramsJson); }
        public String request(String paramsJson) throws IOException { return call("request", paramsJson); }
        public String close(String serverId) throws IOException { return call("close", id("server_id", serverId)); }
    }
    public static final class Context extends Service {
        Context(AiosClient client) { super(client, "context"); }
        public String build(String paramsJson) throws IOException { return call("build", paramsJson); }
    }
    public static final class Orchestrators extends Service {
        Orchestrators(AiosClient client) { super(client, "orchestrator"); }
        public String run(String paramsJson) throws IOException { return call("run", paramsJson); }
    }
    public static final class Evaluation extends Service {
        Evaluation(AiosClient client) { super(client, "evaluation"); }
        public String run(String paramsJson) throws IOException { return call("run", paramsJson); }
        public String result(String runId) throws IOException { return call("result", id("run_id", runId)); }
        public String trend(String agentId) throws IOException { return call("trend", id("agent_id", agentId)); }
        public String compare(String paramsJson) throws IOException { return call("compare", paramsJson); }
    }
    /** `tool` is the transitional alias of this namespace: same registry, either name works. */
    public static final class Callables extends Registry {
        Callables(AiosClient client) { super(client, "callable"); }
        public String invoke(String paramsJson) throws IOException { return call("invoke", paramsJson); }
        public String invoke(String toolId, String argumentsJson) throws IOException {
            return invoke("{\"tool_id\":" + q(toolId) + ",\"arguments\":" + argumentsJson + ",\"idempotency_key\":" + q(UUID.randomUUID().toString()) + "}");
        }
        public String importMcp(String paramsJson) throws IOException { return call("import_mcp", paramsJson); }
    }    /** Paging a spilled tool result back into a model context. */
    public static final class Artifacts extends Service {
        Artifacts(AiosClient client) { super(client, "artifact"); }
        public String get(String paramsJson) throws IOException { return call("get", paramsJson); }
        public String get(String artifactId, int offset, int limit) throws IOException {
            return get("{\"artifact_id\":" + q(artifactId) + ",\"offset\":" + offset + ",\"limit\":" + limit + "}");
        }
    }
    public static final class Media extends Service {
        Media(AiosClient client) { super(client, "media"); }
        public String put(String name, String mime, String contentBase64) throws IOException {
            return put("{\"name\":" + q(name) + ",\"mime\":" + q(mime) + ",\"content_base64\":" + q(contentBase64) + "}");
        }
        public String put(String paramsJson) throws IOException { return call("put", paramsJson); }
        public String get(String mediaId) throws IOException { return call("get", id("media_id", mediaId)); }
        public String list() throws IOException { return call("list", "{}"); }
        public String delete(String mediaId) throws IOException { return call("delete", id("media_id", mediaId)); }
    }
    public static final class Datasets extends Registry {
        Datasets(AiosClient client) { super(client, "dataset"); }
    }
    public static final class Schedules extends Service {
        Schedules(AiosClient client) { super(client, "schedule"); }
        public String create(String paramsJson) throws IOException { return call("create", paramsJson); }
        public String list() throws IOException { return call("list", "{}"); }
        public String get(String scheduleId) throws IOException { return call("get", id("schedule_id", scheduleId)); }
        public String update(String paramsJson) throws IOException { return call("update", paramsJson); }
        public String delete(String scheduleId) throws IOException { return call("delete", id("schedule_id", scheduleId)); }
    }
    public static final class Learning extends Service {
        Learning(AiosClient client) { super(client, "learning"); }
        public String preferences() throws IOException { return call("preferences", "{}"); }
        public String hint(String paramsJson) throws IOException { return call("hint", paramsJson); }
        public String forget() throws IOException { return call("forget", "{}"); }
    }
    public static final class Networks extends Service {
        Networks(AiosClient client) { super(client, "network"); }
        public String request(String paramsJson) throws IOException { return call("request", paramsJson); }
        public String get(String requestId) throws IOException { return call("get", id("request_id", requestId)); }
        public String cancel(String requestId) throws IOException { return call("cancel", id("request_id", requestId)); }
        public String forget(String requestId) throws IOException { return call("forget", id("request_id", requestId)); }
        public String status() throws IOException { return call("status", "{}"); }
        public String link() throws IOException { return call("link", "{}"); }
        public String linkSubscribe(String paramsJson) throws IOException { return call("link.subscribe", paramsJson); }
        public String linkUnsubscribe(String streamId) throws IOException { return call("link.unsubscribe", id("stream_id", streamId)); }
    }
    public static final class Vehicles extends Service {
        Vehicles(AiosClient client) { super(client, "vehicle"); }
        public String read(String signal) throws IOException { return call("read", id("signal", signal)); }
        public String write(String paramsJson) throws IOException { return call("write", paramsJson); }
        public String subscribe(String signal) throws IOException { return call("subscribe", id("signal", signal)); }
        public String unsubscribe(String signal) throws IOException { return call("unsubscribe", id("signal", signal)); }
        public String climateSubmit(String paramsJson) throws IOException { return call("climate.submit", paramsJson); }
        public String commandGet(String commandId) throws IOException { return call("command.get", id("command_id", commandId)); }
        public String vssMap() throws IOException { return call("vss_map", "{}"); }
    }
    public static final class Resources extends Service {
        Resources(AiosClient client) { super(client, "resource"); }
        public String acquire(String resource) throws IOException { return acquire(resource, 30000); }
        public String acquire(String resource, int ttlMs) throws IOException {
            return call("acquire", id("resource", resource) + ",\"ttl_ms\":" + ttlMs);
        }
        public String renew(String leaseId) throws IOException { return call("renew", id("lease_id", leaseId)); }
        public String release(String leaseId) throws IOException { return call("release", id("lease_id", leaseId)); }
    }
    public static final class Storage extends Service {
        Storage(AiosClient client) { super(client, "storage"); }
        public String put(String paramsJson) throws IOException { return call("put", paramsJson); }
        public String get(String key) throws IOException { return call("get", id("key", key)); }
        public String delete(String key) throws IOException { return call("delete", id("key", key)); }
    }
    /** Private derived knowledge over an installation's own objects. Not the same service
     *  as {@link Knowledge}: that one indexes collections and documents, this one embeds
     *  and searches whatever the installation has stored under {@code storage.*}. */
    public static final class Objects extends Service {
        Objects(AiosClient client) { super(client, "object"); }
        public String index(String paramsJson) throws IOException { return call("index", paramsJson); }
        public String search(String query) throws IOException { return call("search", id("query", query)); }
        public String vectorSearch(String paramsJson) throws IOException { return call("vector_search", paramsJson); }
        public String derive(String paramsJson) throws IOException { return call("derive", paramsJson); }
    }
    public static final class Ai extends Service {
        Ai(AiosClient client) { super(client, "ai"); }
        public String generate(String paramsJson) throws IOException { return call("generate", paramsJson); }
        public String embed(String paramsJson) throws IOException { return call("embed", paramsJson); }
    }
    public static final class Audio extends Service {
        Audio(AiosClient client) { super(client, "audio"); }
        public String recognize(String leaseId) throws IOException { return call("recognize", id("lease_id", leaseId)); }
        public String speak(String leaseId, String text) throws IOException {
            return call("speak", "{\"lease_id\":" + q(leaseId) + ",\"text\":" + q(text) + "}");
        }
        public String capture(String paramsJson) throws IOException { return call("capture", paramsJson); }
        public String playMedia(String paramsJson) throws IOException { return call("play_media", paramsJson); }
        public String recorderStart(String paramsJson) throws IOException { return call("recorder.start", paramsJson); }
        public String recorderStop(String paramsJson) throws IOException { return call("recorder.stop", paramsJson); }
        public String playerOpen(String paramsJson) throws IOException { return call("player.open", paramsJson); }
        public String playerPlay(String playerId) throws IOException { return call("player.play", id("player_id", playerId)); }
        public String playerPause(String playerId) throws IOException { return call("player.pause", id("player_id", playerId)); }
        public String playerStop(String playerId) throws IOException { return call("player.stop", id("player_id", playerId)); }
        public String playerSeek(String paramsJson) throws IOException { return call("player.seek", paramsJson); }
        public String playerVolume(String paramsJson) throws IOException { return call("player.volume", paramsJson); }
        public String playerClose(String playerId) throws IOException { return call("player.close", id("player_id", playerId)); }
    }
    public static final class Camera extends Service {
        Camera(AiosClient client) { super(client, "camera"); }
        public String analyze(String leaseId) throws IOException { return call("analyze", id("lease_id", leaseId)); }
        public String capture(String paramsJson) throws IOException { return call("capture", paramsJson); }
        public String streamStart(String paramsJson) throws IOException { return call("stream.start", paramsJson); }
        public String streamStop(String streamId) throws IOException { return call("stream.stop", id("stream_id", streamId)); }
    }
    public static final class Hardware extends Service {
        Hardware(AiosClient client) { super(client, "hardware"); }
        public String capabilities() throws IOException { return call("capabilities", "{}"); }
    }
    public static final class Gnss extends Service {
        Gnss(AiosClient client) { super(client, "gnss"); }
        public String get() throws IOException { return call("get", "{}"); }
        public String subscribe(String paramsJson) throws IOException { return call("subscribe", paramsJson); }
        public String unsubscribe(String streamId) throws IOException { return call("unsubscribe", id("stream_id", streamId)); }
    }
    public static final class Map extends Service {
        Map(AiosClient client) { super(client, "map"); }
        public String route(String paramsJson) throws IOException { return call("route", paramsJson); }
        public String search(String paramsJson) throws IOException { return call("search", paramsJson); }
        public String geocode(String paramsJson) throws IOException { return call("geocode", paramsJson); }
        public String reverseGeocode(String paramsJson) throws IOException { return call("reverse_geocode", paramsJson); }
    }
    public static final class Motion extends Service {
        Motion(AiosClient client) { super(client, "motion"); }
        public String snapshot(String paramsJson) throws IOException { return call("snapshot", paramsJson); }
        public String subscribe(String paramsJson) throws IOException { return call("subscribe", paramsJson); }
        public String unsubscribe(String streamId) throws IOException { return call("unsubscribe", id("stream_id", streamId)); }
    }
    /** Bounded transport statistics for an owned stream. Frame data uses the binary endpoint. */
    public static final class Streams extends Service {
        Streams(AiosClient client) { super(client, "stream"); }
        public String stats(String streamId) throws IOException { return call("stats", id("stream_id", streamId)); }
    }
    public static final class Events extends Service {
        Events(AiosClient client) { super(client, "events"); }
        public String poll() throws IOException { return call("poll", "{}"); }
    }
}
