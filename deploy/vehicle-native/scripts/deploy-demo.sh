#!/system/bin/sh
set -e
. /data/local/aios/env.sh
python3 - <<'PY'
import json, pathlib, subprocess, time, os, glob

from aios.sdk.client import Client
from aios.interface.cli import write_secret

home = pathlib.Path("/data/local/aios/home")
bundle = pathlib.Path("/data/local/tmp/demo.aiosapp")
pub = pathlib.Path("/data/local/tmp/publisher.pub")
token = (home / "admin.token").read_text().strip()
admin = Client("http://127.0.0.1:8765", token, timeout=180)
app_id = "io.aios.demo"
adb = "/data/local/aios/usr/bin/adb"

if pub.exists():
    try:
        admin.call("admin.publisher.trust", {
            "public_key": pub.read_text().strip(),
            "app_prefix": "io.aios.",
        })
        print("trust: ok")
    except Exception as e:
        print("trust:", e)

cred = home / "demo.token"
cred_path = home / "apps" / "credentials" / (app_id + ".token")
app_token = None
if cred_path.exists():
    app_token = cred_path.read_text().strip()
elif cred.exists():
    app_token = cred.read_text().strip()

if app_token is None:
    release = admin.deploy(bundle.read_bytes(), grant_requested=True)
    app_token = release["token"]
    if cred.exists():
        cred.unlink()
    write_secret(cred, app_token)
    print("deployed:", {k: release[k] for k in release if k != "token"})
else:
    print("already installed; reusing credential")

# Reinstall release APK if package drifted / missing (pm path empty or version mismatch)
manifests = sorted(glob.glob("/data/local/aios/home/apps/releases/*/manifest.json"))
if manifests:
    release_manifest = pathlib.Path(manifests[-1])
    release_apk = release_manifest.parent / "demo.apk"
    m = json.loads(release_manifest.read_text(encoding="utf-8"))
    expected = m["runtime"]["android"]["version_code"]
    installed = None
    try:
        out = subprocess.check_output(
            ["cmd", "package", "list", "packages", "-u", "--show-versioncode", app_id],
            text=True, stderr=subprocess.DEVNULL)
        for line in out.splitlines():
            if app_id in line and "versionCode:" in line:
                installed = int(line.split("versionCode:")[1].split()[0])
    except Exception:
        pass
    if installed != expected and release_apk.exists():
        print(f"reinstall APK: installed={installed} expected={expected}")
        subprocess.check_call(
            [adb, "install", "--no-streaming", "-r", "--user", "0",
             "--pkg", app_id, str(release_apk)])

payload = json.dumps({"endpoint": "http://127.0.0.1:8765", "token": app_token})
files = pathlib.Path("/data/user/0/io.aios.demo/files")
files.mkdir(parents=True, exist_ok=True)
result_path = files / "result.json"
if result_path.exists():
    result_path.unlink()
(files / "connection.json").write_text(payload, encoding="utf-8")
st = os.stat("/data/user/0/io.aios.demo")
os.chown(files, st.st_uid, st.st_gid)
os.chown(files / "connection.json", st.st_uid, st.st_gid)
os.chmod(files, 0o700)
os.chmod(files / "connection.json", 0o600)
print("connection provisioned")

state = None
for row in admin.call("admin.apps.list", {}):
    if row.get("id") == app_id or str(row.get("id", "")).startswith(app_id):
        state = row.get("state")
        break
print("app_state:", state)
if state == "foreground":
    print("already foreground; stop then restart to re-run demo")
    print("stop:", admin.call("admin.apps.transition", {"app_id": app_id, "state": "stopped"}))
elif state not in (None, "foreground"):
    print("stop:", admin.call("admin.apps.transition", {"app_id": app_id, "state": "stopped"}))
print("transition:", admin.call("admin.apps.transition", {
    "app_id": app_id, "state": "foreground"}))

result = None
raw = ""
for _ in range(180):
    try:
        raw = result_path.read_text(encoding="utf-8", errors="replace")
        result = json.loads(raw)
        break
    except Exception:
        time.sleep(0.5)

if not result:
    print("NO_RESULT raw=", raw[:800])
    raise SystemExit(1)

print("SUCCESS", result.get("success"))
print("platform_services", result.get("platform_services"))
print("completion_object", (result.get("completion") or {}).get("object"))
print("completion_simulated", (result.get("completion") or {}).get("aios_simulated"))
print("android_sdk", result.get("android_sdk"))
print("package", result.get("package"))
report = home / "device-native-verification.json"
report.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
print("report:", report)
if not result.get("success"):
    raise SystemExit(2)
PY
echo "DEPLOY_EXIT=$?"
