package io.aios.sample;

import android.app.Activity;
import android.os.Bundle;
import android.text.InputType;
import android.widget.Button;
import android.widget.EditText;
import android.widget.LinearLayout;
import android.widget.TextView;
import io.aios.sdk.AiosClient;
import org.json.JSONObject;
import java.util.UUID;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;

/** Install examples/energy/manifest.json first, then enter its app credential here. */
public final class MainActivity extends Activity {
    private final ExecutorService worker = Executors.newSingleThreadExecutor();

    @Override public void onCreate(Bundle state) {
        super.onCreate(state);
        LinearLayout layout = new LinearLayout(this);
        layout.setOrientation(LinearLayout.VERTICAL);
        layout.setPadding(32, 48, 32, 32);
        EditText endpoint = new EditText(this);
        endpoint.setText("http://10.0.2.2:8765");
        EditText credential = new EditText(this);
        credential.setHint("Application token (not administrator token)");
        credential.setInputType(InputType.TYPE_CLASS_TEXT | InputType.TYPE_TEXT_VARIATION_PASSWORD);
        credential.setSaveEnabled(false);
        Button button = new Button(this);
        button.setText("Read energy and ask AIOS");
        TextView output = new TextView(this);
        layout.addView(endpoint); layout.addView(credential); layout.addView(button); layout.addView(output);
        setContentView(layout);
        button.setOnClickListener(v -> {
            final String url = endpoint.getText().toString();
            final String token = credential.getText().toString();
            button.setEnabled(false);
            worker.execute(() -> {
                try {
                    AiosClient client = new AiosClient(url, token);
                    JSONObject self = new JSONObject(client.call("app.self", "{}")).getJSONObject("result");
                    if (!"foreground".equals(self.getString("state"))) client.transition("foreground");
                    String energy = client.vehicleRead("vehicle.energy.battery_percent");
                    JSONObject task = new JSONObject(client.generate("Explain this battery reading: " + energy,
                            UUID.randomUUID().toString())).getJSONObject("result");
                    String id = task.getString("id");
                    long deadline = System.nanoTime() + 65000000000L;
                    while ("queued".equals(task.getString("state")) || "running".equals(task.getString("state"))) {
                        if (System.nanoTime() >= deadline || Thread.currentThread().isInterrupted()) {
                            client.cancel(id);
                            throw new java.io.IOException("Task wait cancelled");
                        }
                        Thread.sleep(100);
                        task = new JSONObject(client.task(id)).getJSONObject("result");
                    }
                    String result = task.toString(2);
                    runOnUiThread(() -> output.setText(result));
                } catch (Exception error) {
                    String message = error instanceof AiosClient.RpcException
                            ? ((AiosClient.RpcException)error).responseJson : error.toString();
                    runOnUiThread(() -> output.setText(message));
                } finally {
                    runOnUiThread(() -> button.setEnabled(true));
                }
            });
        });
    }

    @Override public void onDestroy() {
        worker.shutdownNow();
        super.onDestroy();
    }
}
