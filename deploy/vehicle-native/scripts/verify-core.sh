#!/system/bin/sh
. /data/local/aios/env.sh
python3 - <<'PY'
import json, urllib.request, pathlib
token = pathlib.Path("/data/local/aios/home/admin.token").read_text().strip()
req = urllib.request.Request(
    "http://127.0.0.1:8765/v1/rpc",
    data=json.dumps({"id": "verify-1", "api_version": "1", "method": "system.support", "params": {}}).encode(),
    headers={"Content-Type": "application/json", "Authorization": "Bearer " + token},
    method="POST",
)
with urllib.request.urlopen(req, timeout=5) as resp:
    body = json.loads(resp.read())
print("HEALTH_OK", json.dumps(body, ensure_ascii=False))
PY
echo VERIFY_EXIT=$?
