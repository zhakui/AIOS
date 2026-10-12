#!/system/bin/sh
# Rewrite env.sh with explicit printf to avoid any transfer corruption.
printf '%s\n' \
  'export ANDROID_ROOT=/system' \
  'export PREFIX=/data/local/aios/usr' \
  'export LD_LIBRARY_PATH=/data/local/aios/usr/lib' \
  'export PYTHONHOME=/data/local/aios/usr' \
  'export PATH=/data/local/aios/usr/bin:$PATH' \
  'export HOME=/data/local/aios/home' \
  'export TMPDIR=/data/local/tmp' \
  'export PYTHONSAFEPATH=1' \
  > /data/local/aios/env.sh
chmod 644 /data/local/aios/env.sh
echo "=== env.sh ==="
cat /data/local/aios/env.sh
echo "=== source test ==="
. /data/local/aios/env.sh
echo "PYTHONHOME=$PYTHONHOME"
echo "PREFIX=$PREFIX"
python3 --version
python3 -c 'import encodings; print("ENC_OK")'
python3 -c 'import aios; print("AIOS_OK")'
python3 -c 'from aios.signing import keygen; k=keygen(); print("SIGN_OK", k["key_id"][:16])'
echo FIX_EXIT=$?
