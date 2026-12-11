"""Run from repository root: python -m examples.energy.main --token-file .aios/energy.token"""
import argparse
import json
from pathlib import Path

from aios.sdk.client import Client


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--endpoint", default="http://127.0.0.1:8765")
    parser.add_argument("--token-file", type=Path, required=True)
    args = parser.parse_args()
    client = Client(args.endpoint, args.token_file.read_text().strip())
    if client.call("app.self")["state"] != "foreground":
        client.call("app.transition", {"state": "foreground"})
    battery = client.call("vehicle.read", {"signal": "vehicle.energy.battery_percent"})
    remaining = client.call("vehicle.read", {"signal": "vehicle.energy.range_km"})
    completion = client.generate([{"role": "user", "content":
        f"根据模拟车辆电量 {battery['value']}% 和续航 {remaining['value']} km，"
        f"解释是否需要规划充电。不要编造充电站实时空位。"}])
    client.call("storage.put", {"key": "last-energy-completion", "value": completion})
    print(json.dumps(completion, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
