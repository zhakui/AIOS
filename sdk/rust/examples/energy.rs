use aios_sdk::Client;
use serde_json::json;
use std::{env, fs};

fn main() -> Result<(), Box<dyn std::error::Error>> {
    let token = fs::read_to_string(env::var("AIOS_TOKEN_FILE")?)?;
    let client = Client::new(&env::var("AIOS_ENDPOINT").unwrap_or("http://127.0.0.1:8765".into()), token.trim())?;
    let state = client.call("app.self", json!({}))?;
    if state["state"] != "foreground" { client.transition("foreground")?; }
    let energy = client.vehicle_read("vehicle.energy.battery_percent")?;
    println!("Battery: {energy}");
    let completion = client.generate(json!({
        "messages": [{"role": "user",
                      "content": format!("Explain this battery reading: {energy}")}],
    }))?;
    println!("{}", completion["choices"][0]["message"]["content"]);
    Ok(())
}
