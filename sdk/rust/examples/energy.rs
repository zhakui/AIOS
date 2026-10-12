use aios_sdk::{request_key, Client};
use std::{env, fs, thread, time::{Duration, Instant}};

fn main() -> Result<(), Box<dyn std::error::Error>> {
    let token = fs::read_to_string(env::var("AIOS_TOKEN_FILE")?)?;
    let client = Client::new(&env::var("AIOS_ENDPOINT").unwrap_or("http://127.0.0.1:8765".into()), token.trim())?;
    let state = client.call("app.self", serde_json::json!({}))?;
    if state["state"] != "foreground" { client.transition("foreground")?; }
    let energy = client.vehicle_read("vehicle.energy.battery_percent")?;
    println!("Battery: {energy}");
    let task = client.generate(&format!("Explain this battery reading: {energy}"), &request_key())?;
    let id = task["id"].as_str().ok_or("missing task id")?;
    let deadline = Instant::now() + Duration::from_secs(65);
    loop {
        let result = client.task(id)?;
        if result["state"] != "queued" && result["state"] != "running" {
            println!("{result}");
            break;
        }
        if Instant::now() >= deadline { client.cancel(id)?; return Err("wait timed out".into()); }
        thread::sleep(Duration::from_millis(100));
    }
    Ok(())
}
