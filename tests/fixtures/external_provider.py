#!/usr/bin/env python3
"""A fixture Provider speaking the AIOS stdio protocol.

Every behaviour is selected by an argument so a test can drive the client through a
normal call, a provider error, a crash, a timeout, or a protocol mismatch without
mocking subprocess.
"""
import argparse
import base64
import json
import os
import struct
import sys
import time

LENGTH = struct.Struct("!I")


def read_exact(stream, size):
    chunks, remaining = [], size
    while remaining:
        chunk = stream.read(remaining)
        if not chunk:
            return None
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def send(message):
    body = json.dumps(message, ensure_ascii=False).encode("utf-8")
    sys.stdout.buffer.write(LENGTH.pack(len(body)) + body)
    sys.stdout.buffer.flush()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--protocol", type=int, default=1)
    parser.add_argument("--hang", default=None)
    parser.add_argument("--fail", default=None)
    args = parser.parse_args()

    while True:
        raw = read_exact(sys.stdin.buffer, LENGTH.size)
        if raw is None:
            return 0
        body = read_exact(sys.stdin.buffer, LENGTH.unpack(raw)[0])
        if body is None:
            return 0
        request = json.loads(body)
        request_id = request.get("id")
        method = request.get("method")
        params = request.get("params") or {}

        if method == "shutdown":
            return 0
        if method == "hello":
            send({"id": request_id, "ok": True, "result": {
                "protocol": args.protocol,
                "provider": "fixture",
                "pid": os.getpid(),
                "env": sorted(os.environ),
            }})
            continue
        if method == "capabilities":
            send({"id": request_id, "ok": True, "result": [{
                "component": "camera", "provider": "fixture", "protocol": 1,
                "simulated": False, "operations": ["capture", "open_stream"],
            }]})
            continue
        if method == args.hang:
            time.sleep(30)
            send({"id": request_id, "ok": True, "result": {"late": True}})
            continue
        if method == "die":
            os._exit(3)
        if method == args.fail:
            send({"id": request_id, "ok": False,
                  "error": {"code": "CAMERA_BUSY", "message": "lens in use"}})
            continue
        if method == "read_frame":
            send({"id": request_id, "ok": True, "result": {
                "payload_base64": base64.b64encode(b"\x89PNG\r\n\x1a\nfixture").decode(),
                "mime": "image/png",
                "timestamp_ms": int(time.time() * 1000),
                "simulated": False,
            }})
            continue
        if method == "read_chunk":
            send({"id": request_id, "ok": True, "result": {
                "payload_base64": base64.b64encode(b"opus").decode(),
                "pcm_base64": base64.b64encode(b"\x01\x02").decode(),
                "mime": "audio/opus",
            }})
            continue
        if method == "echo":
            send({"id": request_id, "ok": True, "result": params})
            continue
        send({"id": request_id, "ok": True, "result": {"method": method}})


if __name__ == "__main__":
    sys.exit(main())
