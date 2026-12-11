package io.aios.sdk;

import java.io.ByteArrayOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.net.HttpURLConnection;
import java.net.URL;
import java.nio.charset.StandardCharsets;
import java.util.UUID;

/** Android Java/Kotlin compatible API v1 transport. Invoke on a worker thread.
 * Successful calls return the complete JSON envelope; Android callers can parse with JSONObject.
 * This class deliberately has no Android dependencies and is also usable from desktop Java 8+.
 */
public final class AiosClient {
    private final URL endpoint;
    private final String token;

    public AiosClient(String baseUrl, String token) throws IOException {
        URL base = new URL(baseUrl);
        if (!("http".equals(base.getProtocol()) || "https".equals(base.getProtocol()))
                || base.getHost().isEmpty() || base.getUserInfo() != null
                || base.getQuery() != null || base.getRef() != null
                || token == null || token.isEmpty() || token.contains("\r") || token.contains("\n")) {
            throw new IllegalArgumentException("Invalid endpoint or credential");
        }
        this.endpoint = new URL(baseUrl.replaceAll("/+$", "") + "/v1/rpc");
        this.token = token;
    }

    public String call(String method, String paramsJson) throws IOException {
        if (method == null || paramsJson == null || !paramsJson.trim().startsWith("{")) {
            throw new IllegalArgumentException("Method and JSON object params required");
        }
        String body = "{\"id\":" + quote(UUID.randomUUID().toString())
                + ",\"api_version\":\"1\",\"method\":" + quote(method) + ",\"params\":" + paramsJson + "}";
        byte[] bytes = body.getBytes(StandardCharsets.UTF_8);
        if (bytes.length > 1048576) throw new IllegalArgumentException("Request too large");
        HttpURLConnection connection = (HttpURLConnection) endpoint.openConnection();
        connection.setConnectTimeout(10000);
        connection.setReadTimeout(10000);
        connection.setInstanceFollowRedirects(false);
        connection.setRequestMethod("POST");
        connection.setRequestProperty("Content-Type", "application/json");
        connection.setRequestProperty("Authorization", "Bearer " + token);
        connection.setFixedLengthStreamingMode(bytes.length);
        connection.setDoOutput(true);
        try {
            try (OutputStream output = connection.getOutputStream()) { output.write(bytes); }
            int status = connection.getResponseCode();
            InputStream stream = status >= 400 ? connection.getErrorStream() : connection.getInputStream();
            String response = read(stream);
            if (status < 200 || status >= 300) throw new RpcException(status, response);
            return response;
        } finally {
            connection.disconnect();
        }
    }

    public String transition(String state) throws IOException {
        return call("app.transition", "{\"state\":" + quote(state) + "}");
    }

    public String vehicleRead(String signal) throws IOException {
        return call("vehicle.read", "{\"signal\":" + quote(signal) + "}");
    }

    /**
     * One synchronous OpenAI-compatible chat completion.
     *
     * <p>{@code requestJson} is the OpenAI request body, e.g.
     * {@code {"messages":[{"role":"user","content":"hi"}]}}. The result is a
     * {@code chat.completion} object, not a task descriptor.
     */
    public String generate(String requestJson) throws IOException {
        return call("ai.generate", requestJson);
    }

    public String task(String taskId) throws IOException {
        return call("task.get", "{\"task_id\":" + quote(taskId) + "}");
    }

    public String cancel(String taskId) throws IOException {
        return call("task.cancel", "{\"task_id\":" + quote(taskId) + "}");
    }

    public String acquire(String resource, int ttlMs) throws IOException {
        return call("resource.acquire", "{\"resource\":" + quote(resource) + ",\"ttl_ms\":" + ttlMs + "}");
    }

    public String release(String leaseId) throws IOException {
        return call("resource.release", "{\"lease_id\":" + quote(leaseId) + "}");
    }

    private static String read(InputStream stream) throws IOException {
        if (stream == null) return "";
        try (InputStream input = stream; ByteArrayOutputStream out = new ByteArrayOutputStream()) {
            byte[] buffer = new byte[8192];
            int count;
            while ((count = input.read(buffer)) != -1) {
                if (out.size() + count > 4194304) throw new IOException("Response too large");
                out.write(buffer, 0, count);
            }
            return new String(out.toByteArray(), StandardCharsets.UTF_8);
        }
    }

    static String quote(String value) {
        if (value == null) throw new IllegalArgumentException("Null string");
        StringBuilder out = new StringBuilder("\"");
        for (int i = 0; i < value.length(); i++) {
            char c = value.charAt(i);
            if (c == '"' || c == '\\') out.append('\\').append(c);
            else if (c < 0x20 || Character.isSurrogate(c)) out.append(String.format("\\u%04x", (int)c));
            else out.append(c);
        }
        return out.append('"').toString();
    }

    public static final class RpcException extends IOException {
        private static final long serialVersionUID = 1L;
        public final int httpStatus;
        /** Structured API error envelope, parse error.code for programmatic handling. */
        public final String responseJson;
        public RpcException(int status, String response) {
            super("AIOS HTTP " + status);
            this.httpStatus = status;
            this.responseJson = response;
        }
    }

    public PlatformServices.Memory memory() { return new PlatformServices.Memory(this); }
    public PlatformServices.Knowledge knowledge() { return new PlatformServices.Knowledge(this); }
    public PlatformServices.RAG rag() { return new PlatformServices.RAG(this); }
    public PlatformServices.Objects objects() { return new PlatformServices.Objects(this); }
    public PlatformServices.Tools tools() { return new PlatformServices.Tools(this); }
    public PlatformServices.Skills skills() { return new PlatformServices.Skills(this); }
    public PlatformServices.Agents agents() { return new PlatformServices.Agents(this); }
    public PlatformServices.Teams teams() { return new PlatformServices.Teams(this); }
    public PlatformServices.Workflows workflows() { return new PlatformServices.Workflows(this); }
    public PlatformServices.Orchestrators orchestrators() { return new PlatformServices.Orchestrators(this); }
    public PlatformServices.Sessions sessions() { return new PlatformServices.Sessions(this); }
    public PlatformServices.Runs runs() { return new PlatformServices.Runs(this); }
    public PlatformServices.MCP mcp() { return new PlatformServices.MCP(this); }
    public PlatformServices.Context context() { return new PlatformServices.Context(this); }
    public PlatformServices.Evaluation evaluation() { return new PlatformServices.Evaluation(this); }
    public PlatformServices.Callables callables() { return new PlatformServices.Callables(this); }
    public PlatformServices.Artifacts artifacts() { return new PlatformServices.Artifacts(this); }
    public PlatformServices.Media media() { return new PlatformServices.Media(this); }
    public PlatformServices.Datasets datasets() { return new PlatformServices.Datasets(this); }
    public PlatformServices.Schedules schedules() { return new PlatformServices.Schedules(this); }
    public PlatformServices.Learning learning() { return new PlatformServices.Learning(this); }
    public PlatformServices.Networks networks() { return new PlatformServices.Networks(this); }
}
