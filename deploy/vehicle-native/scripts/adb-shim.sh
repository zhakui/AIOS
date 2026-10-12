#!/system/bin/sh
# On-device adb shim for AIOS AndroidHost (Core runs on the same device).
# Translates the small adb command surface AndroidHost uses into local shell/pm/am.
if [ "$1" = "-s" ]; then
  shift 2
fi
cmd="$1"
[ -n "$cmd" ] || { echo "adb shim: missing command" >&2; exit 2; }
shift
case "$cmd" in
  get-state)
    echo "device"
    ;;
  shell)
    # AndroidHost.shell passes a single pre-joined string.
    if [ "$#" -eq 1 ]; then
      exec sh -c "$1"
    fi
    exec sh -c "$*"
    ;;
  install)
    user=0
    pkg=""
    path=""
    while [ "$#" -gt 0 ]; do
      case "$1" in
        --no-streaming|-r) shift ;;
        --user) user="$2"; shift 2 ;;
        --pkg) pkg="$2"; shift 2 ;;
        *) path="$1"; shift ;;
      esac
    done
    [ -n "$path" ] || { echo "install: missing apk path" >&2; exit 2; }
    out=$(pm install -r --user "$user" "$path" 2>&1)
    rc=$?
    printf '%s\n' "$out"
    exit $rc
    ;;
  uninstall)
    # cmd package uninstall --user N package
    user=0
    pkg=""
    while [ "$#" -gt 0 ]; do
      case "$1" in
        --user) user="$2"; shift 2 ;;
        --pkg) shift 2 ;;
        -r) shift ;;
        *) pkg="$1"; shift ;;
      esac
    done
    out=$(cmd package uninstall --user "$user" "$pkg" 2>&1)
    rc=$?
    printf '%s\n' "$out"
    exit $rc
    ;;
  reverse)
    # Core on-device does not need host port forwarding.
    exit 0
    ;;
  start-server|kill-server|version|--version)
    echo "Android Debug Bridge shim 1.0 (AIOS on-device)"
    exit 0
    ;;
  *)
    echo "adb shim: unsupported command: $cmd" >&2
    exit 2
    ;;
esac
