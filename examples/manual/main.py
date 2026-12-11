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
    source = client.call("object.search", {"query": "充电"})
    completion = client.generate([{"role": "user", "content":
        "仅依据以下演示手册回答充电前需要做什么，并注明这是模拟资料："
        + json.dumps(source, ensure_ascii=False)}])
    answer = completion["choices"][0]["message"]["content"]
    client.call("object.derive", {"key": "answer", "source_key": "manual", "value": answer})
    print(json.dumps(completion, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
