#!/system/bin/sh
# AIOS native on-device installer (root). Idempotent.
# Assumes: rootfs already extracted to /data/local/aios/usr (or will extract tarball from /data/local/tmp).
set -e
export ANDROID_ROOT=/system
export PREFIX=/data/local/aios/usr
export LD_LIBRARY_PATH=/data/local/aios/usr/lib
export PYTHONHOME=/data/local/aios/usr
export PATH=/data/local/aios/usr/bin:$PATH
export HOME=/data/local/aios/home
export TMPDIR=/data/local/tmp
export PYTHONSAFEPATH=1

echo "== AIOS native install =="

# 1) Extract runtime if missing
if [ ! -x /data/local/aios/usr/bin/python3 ]; then
  if [ -f /data/local/tmp/aios-rootfs.tar.gz ]; then
    echo "extracting rootfs..."
    mkdir -p /data/local/aios
    toybox tar -xzf /data/local/tmp/aios-rootfs.tar.gz -C /data/local/aios
  else
    echo "MISSING: /data/local/aios/usr/bin/python3 and no /data/local/tmp/aios-rootfs.tar.gz" >&2
    exit 1
  fi
fi

# 2) env.sh
cat > /data/local/aios/env.sh <<'EOF'
export ANDROID_ROOT=/system
export PREFIX=/data/local/aios/usr
export LD_LIBRARY_PATH=/data/local/aios/usr/lib
export PYTHONHOME=/data/local/aios/usr
export PATH=/data/local/aios/usr/bin:$PATH
export HOME=/data/local/aios/home
export TMPDIR=/data/local/tmp
export PYTHONSAFEPATH=1
EOF
chmod 644 /data/local/aios/env.sh

# 3) adb shim
if [ -d /data/local/tmp/aios-scripts ]; then
  cp /data/local/tmp/aios-scripts/adb-shim.sh /data/local/aios/usr/bin/adb 2>/dev/null || true
elif [ -f /data/local/tmp/adb-shim.sh ]; then
  cp /data/local/tmp/adb-shim.sh /data/local/aios/usr/bin/adb
fi
chmod 755 /data/local/aios/usr/bin/adb 2>/dev/null || true

# 4) Offline wheels + package install
mkdir -p /data/local/tmp/aios-wheels /data/local/aios/home
if [ -d /data/local/tmp/aios-wheels ]; then
  python3 -m pip install --no-index --find-links=/data/local/tmp/aios-wheels \
    jsonschema jsonschema-specifications referencing attrs typing-extensions pypdf \
    setuptools pycparser 2>/dev/null || true
  python3 -m pip install --no-index --find-links=/data/local/tmp/aios-wheels vehicle-aios || true
fi

# 5) cffi backend if present in stage
if [ -f /data/local/tmp/_cffi_backend.so ]; then
  SP=$(python3 -c 'import sysconfig; print(sysconfig.get_paths()["purelib"])')
  cp /data/local/tmp/_cffi_backend.so "$SP/"
fi
if [ -d /data/local/tmp/cffi-pkg/cffi ]; then
  SP=$(python3 -c 'import sysconfig; print(sysconfig.get_paths()["purelib"])')
  rm -rf "$SP/cffi"
  cp -r /data/local/tmp/cffi-pkg/cffi "$SP/"
fi

# 6) Verify crypto + aios
python3 - <<'PY'
import cffi, _cffi_backend
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
k = Ed25519PrivateKey.generate(); k.public_key().verify(k.sign(b"x"), b"x")
import aios
print("CRYPTO_OK", aios.__name__)
PY

# 7) Init + start core
mkdir -p /data/local/aios/home
if [ ! -f /data/local/aios/home/admin.token ]; then
  python3 -m aios --home /data/local/aios/home init
fi
if [ -f /data/local/aios/core.pid ]; then
  OLD=$(cat /data/local/aios/core.pid)
  kill "$OLD" 2>/dev/null || true
  sleep 0.5
fi
nohup python3 -m aios --home /data/local/aios/home serve \
  --port 8765 --backend fixture \
  --android-serial fb353fd5 --adb /data/local/aios/usr/bin/adb \
  > /data/local/aios/core.log 2>&1 &
echo $! > /data/local/aios/core.pid
sleep 1.5
if ! kill -0 "$(cat /data/local/aios/core.pid)" 2>/dev/null; then
  echo "CORE_FAILED" >&2
  cat /data/local/aios/core.log >&2
  exit 1
fi
echo "CORE_STARTED pid=$(cat /data/local/aios/core.pid)"

# 8) Health check
python3 - <<'PY'
import json, pathlib, urllib.request
token = pathlib.Path("/data/local/aios/home/admin.token").read_text().strip()
req = urllib.request.Request(
    "http://127.0.0.1:8765/v1/rpc",
    data=json.dumps({"id":"install-1","api_version":"1","method":"system.support","params":{}}).encode(),
    headers={"Content-Type":"application/json","Authorization":"Bearer "+token},
    method="POST",
)
with urllib.request.urlopen(req, timeout=5) as resp:
    body = json.loads(resp.read())
assert body["result"]["package_signing"] == "Ed25519"
print("HEALTH_OK", body["result"]["android_apk_host"])
PY

echo "INSTALL_CORE_OK"
