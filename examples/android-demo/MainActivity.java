package io.aios.demo;

import android.app.Activity;
import android.os.Bundle;
import android.widget.TextView;
import android.widget.ScrollView;
import io.aios.sdk.AiosClient;
import org.json.JSONObject;
import org.json.JSONArray;
import java.io.File;
import java.io.FileOutputStream;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.util.UUID;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;

/** Debug-only demo: adb run-as provisions connection.json into this app's private files. */
public final class MainActivity extends Activity {
    private final ExecutorService executor = Executors.newSingleThreadExecutor();

    private JSONObject result(String envelope) throws Exception { return new JSONObject(envelope).getJSONObject("result"); }
    private JSONObject awaitRun(AiosClient client, String envelope) throws Exception {
        JSONObject run = result(envelope);
        long deadline = System.nanoTime() + 90000000000L;
        while (!"succeeded".equals(run.getString("state"))) {
            String state = run.getString("state");
            if (state.equals("failed") || state.equals("cancelled") || state.equals("timed_out") || state.equals("interrupted")) {
                throw new java.io.IOException(run.toString());
            }
            if (System.nanoTime() > deadline) throw new java.io.IOException("run wait timeout");
            Thread.sleep(80);
            run = result(client.runs().get(run.getString("id")));
        }
        return run;
    }

    @Override public void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        TextView view = new TextView(this);
        view.setPadding(40, 60, 40, 40);
        view.setTextSize(22);
        view.setText("AIOS / Android 14 Integration Demo\nConnecting to AIOS...");
        ScrollView scroll = new ScrollView(this);
        scroll.addView(view);
        setContentView(scroll);
        executor.execute(() -> {
            JSONObject output = new JSONObject();
            try {
                JSONObject config = new JSONObject(new String(Files.readAllBytes(
                    new File(getFilesDir(), "connection.json").toPath()), StandardCharsets.UTF_8));
                AiosClient client = new AiosClient(config.getString("endpoint"), config.getString("token"));
                JSONObject info = new JSONObject(client.call("system.info", "{}")).getJSONObject("result");
                JSONObject battery = new JSONObject(client.vehicleRead("vehicle.energy.battery_percent")).getJSONObject("result");
                JSONObject task = new JSONObject(client.generate("Explain this simulated battery reading: " + battery.toString(),
                    UUID.randomUUID().toString())).getJSONObject("result");
                long deadline = System.nanoTime() + 65000000000L;
                while ("queued".equals(task.getString("state")) || "running".equals(task.getString("state"))) {
                    if (System.nanoTime() > deadline) throw new java.io.IOException("task wait timeout");
                    Thread.sleep(100);
                    task = new JSONObject(client.task(task.getString("id"))).getJSONObject("result");
                }
                output.put("success", "succeeded".equals(task.getString("state")));
                output.put("platform", info);
                output.put("battery", battery);
                output.put("task", task);
                JSONObject checks = new JSONObject();
                JSONObject memory = result(client.memory().remember("demo." + UUID.randomUUID(), "prefers a quiet cabin"));
                checks.put("memory", result(client.memory().get(memory.getString("id"))).getString("content").contains("quiet"));
                JSONArray collections = new JSONObject(client.knowledge().collections()).getJSONArray("result");
                String collectionId = null;
                for (int i = 0; i < collections.length(); i++) {
                    if ("demo.manual".equals(collections.getJSONObject(i).getString("name"))) collectionId = collections.getJSONObject(i).getString("id");
                }
                if (collectionId == null) collectionId = result(client.knowledge().createCollection("demo.manual")).getString("id");
                JSONObject ingested = awaitRun(client, client.knowledge().ingest(collectionId, "charging-" + UUID.randomUUID(), "Park the vehicle before charging."));
                String documentId = ingested.getJSONObject("result").getString("document_id");
                checks.put("knowledge", result(client.knowledge().document(documentId)).getJSONArray("chunks").length() > 0);
                JSONObject retrievalParams = new JSONObject().put("collection_ids", new JSONArray().put(collectionId))
                    .put("query", "charging").put("mode", "lexical").put("idempotency_key", UUID.randomUUID().toString());
                JSONObject retrieved = awaitRun(client, client.rag().retrieve(retrievalParams.toString()));
                checks.put("rag", retrieved.getJSONObject("result").getJSONArray("sources").length() > 0);
                checks.put("tool_registry", new JSONObject(client.tools().list()).getJSONArray("result").length() > 0);
                JSONObject tool = awaitRun(client, client.tools().invoke("builtin.vehicle.read", "{\"signal\":\"vehicle.energy.battery_percent\"}"));
                checks.put("tool_invoke", tool.getJSONObject("result").getDouble("value") == 65.0);
                JSONObject skillDefinition = new JSONObject("{\"workflow\":{\"nodes\":[{\"id\":\"read\",\"kind\":\"tool\",\"params\":{\"tool_id\":\"builtin.vehicle.read\",\"arguments\":{\"signal\":\"vehicle.energy.battery_percent\"}}}],\"output\":{\"$ref\":\"steps.read.value\"}},\"output_schema\":{\"type\":\"number\"}}");
                JSONObject skill = result(client.skills().register(new JSONObject().put("name", "demo.battery").put("version", "1.0.0").put("definition", skillDefinition).toString()));
                JSONObject skillRun = awaitRun(client, client.skills().execute(new JSONObject().put("skill_id", skill.getString("id")).put("input", new JSONObject()).put("idempotency_key", UUID.randomUUID().toString()).toString()));
                checks.put("skill", skillRun.getDouble("result") == 65.0);
                JSONObject session = result(client.sessions().create("{\"seat\":\"driver\",\"device\":\"android-demo\"}"));
                JSONObject modelRequest = new JSONObject().put("prompt", "Hello from an independent session").put("session_id", session.getString("id")).put("idempotency_key", UUID.randomUUID().toString());
                awaitRun(client, client.runs().submit(new JSONObject().put("kind", "model").put("request", modelRequest).toString()));
                checks.put("session", result(client.sessions().get(session.getString("id"))).getJSONArray("messages").length() == 2);
                client.sessions().close(session.getString("id"));
                client.memory().forget(memory.getString("id"));
                client.knowledge().delete(documentId);
                output.put("platform_services", checks);
                for (java.util.Iterator<String> it = checks.keys(); it.hasNext();) {
                    if (!checks.getBoolean(it.next())) throw new java.io.IOException("platform service check failed");
                }
                output.put("android_sdk", android.os.Build.VERSION.SDK_INT);
                output.put("package", getPackageName());
            } catch (Exception error) {
                try { output.put("success", false); output.put("error", error.toString()); }
                catch (Exception ignored) { }
            }
            try {
                String result = output.toString(2);
                File temporary = new File(getFilesDir(), "result.next");
                try (FileOutputStream stream = new FileOutputStream(temporary)) {
                    stream.write(result.getBytes(StandardCharsets.UTF_8));
                    stream.getFD().sync();
                }
                if (!temporary.renameTo(new File(getFilesDir(), "result.json"))) throw new java.io.IOException("result rename failed");
                runOnUiThread(() -> view.setText("AIOS Integration Demo\nVehicle/model data below are explicitly simulated.\n\n" + result));
            } catch (Exception error) {
                runOnUiThread(() -> view.setText(error.toString()));
            }
        });
    }

    @Override public void onDestroy() {
        executor.shutdownNow();
        super.onDestroy();
    }
}
