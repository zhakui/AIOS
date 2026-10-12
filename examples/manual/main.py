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
    client.call("storage.put", {"key": "manual", "value": "演示手册：充电前驻车，确认充电接口和线缆完好。具体操作应以真实车型手册为准。"})
    source = client.call("knowledge.search", {"query": "充电"})
    task = client.generate("仅依据以下演示手册回答充电前需要做什么，并注明这是模拟资料：" + json.dumps(source, ensure_ascii=False))
    result = client.wait(task["id"])
    if result["state"] == "succeeded":
        client.call("knowledge.derive", {"key": "answer", "source_key": "manual", "value": result["result"]["text"]})
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if result["state"] != "succeeded":
        raise SystemExit(1)


if __name__ == "__main__":
    main()
