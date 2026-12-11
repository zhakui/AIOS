import io.aios.sdk.AiosClient;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Paths;

public final class JavaSmoke {
    public static void main(String[] args) throws Exception {
        String token = new String(Files.readAllBytes(Paths.get(args[1])), StandardCharsets.UTF_8).trim();
        AiosClient client = new AiosClient(args[0], token);
        String result = client.vehicleRead("vehicle.energy.battery_percent");
        if (!result.contains("battery_percent") || !result.contains("simulated")) {
            throw new AssertionError("Unexpected vehicle result: " + result);
        }
        String completion = client.generate(
            "{\"messages\":[{\"role\":\"user\",\"content\":\"Hello \\\"AIOS\\\"\\n你好 🚘\"}],"
            + "\"idempotency_key\":\"java-smoke\"}");
        if (!completion.contains("\"result\"") || !completion.contains("chat.completion")) {
            throw new AssertionError(completion);
        }
        try {
            client.call("admin.apps.list", "{}");
            throw new AssertionError("App acquired administrator access");
        } catch (AiosClient.RpcException error) {
            if (error.httpStatus != 403 || !error.responseJson.contains("PERMISSION_DENIED")) throw error;
        }
        System.out.println("Java SDK HTTP smoke passed");
    }
}
