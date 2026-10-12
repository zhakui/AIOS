#!/system/bin/sh
set -e
. /data/local/aios/env.sh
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
if kill -0 "$(cat /data/local/aios/core.pid)" 2>/dev/null; then
  echo "CORE_STARTED pid=$(cat /data/local/aios/core.pid)"
else
  echo "CORE_FAILED"
  cat /data/local/aios/core.log
  exit 1
fi
