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
    lease = client.call("resource.acquire", {"resource": "audio.input"})
    try:
        recognized = client.call("audio.recognize", {"lease_id": lease["id"]})
    finally:
        client.call("resource.release", {"lease_id": lease["id"]})
    result = client.wait(client.generate("请回应以下模拟语音指令，只解释意图，不宣称已经播放媒体：" + recognized["text"])["id"])
    if result["state"] != "succeeded":
        print(json.dumps(result, ensure_ascii=False))
        raise SystemExit(1)
    lease = client.call("resource.acquire", {"resource": "audio.output"})
    try:
        output = client.call("audio.speak", {"lease_id": lease["id"], "text": result["result"]["text"][:4096]})
        print(json.dumps(output, ensure_ascii=False, indent=2))
    finally:
        client.call("resource.release", {"lease_id": lease["id"]})


if __name__ == "__main__":
    main()
