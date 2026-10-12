# AIOS vehicle-native (root, no Termux)

On-device deployment of AIOS Python runtime + Core for the SA8255 Android 14 guest, executed as root over ADB. No Termux APK is installed; Termux-built binaries are only used as an offline packaging source for Python/aarch64.

## Prerequisites

- Device serial (example `fb353fd5`), `adb root` available, SELinux permissive preferred.
- Host stage directory (default `%LOCALAPPDATA%\Temp\opencode\aios-device-stage`) containing:
  - `rootfs.tar.gz` — relocalized Termux Python 3.14 runtime under `/data/local/aios/usr`
  - `wheels/` — offline pure wheels (jsonschema, pypdf, vehicle-aios, pycparser, …)
  - `build\_cffi_backend.so` — aarch64-android NDK build of cffi backend
  - `build\cffi-pkg\cffi` — pure cffi package sources
- Signed demo package: `D:\owner\AIOS\.aios\vehicle-native\{demo.aiosapp,publisher.pub}`

## One-shot install (host)

```powershell
powershell -ExecutionPolicy Bypass -File D:\owner\AIOS\deploy\vehicle-native\Install-VehicleNative.ps1 `
  -Serial fb353fd5
```

Switches:

- `-SkipRuntime` — reuse already-installed on-device Python/AIOS
- `-SkipDemo` — only start/verify Core

## On-device steps performed

1. Push scripts from `deploy\vehicle-native\scripts` to `/data/local/tmp/aios-scripts`.
2. Extract `aios-rootfs.tar.gz` → `/data/local/aios/usr` if Python missing.
3. Write `/data/local/aios/env.sh` (`PREFIX`, `LD_LIBRARY_PATH`, `PYTHONHOME`, …).
4. Install offline wheels + `vehicle-aios`; place `_cffi_backend.so` + `cffi` package.
5. Install device `adb` shim at `/data/local/aios/usr/bin/adb` (Core uses it as Android host).
6. `aios init` → admin token; start Core:
   `python3 -m aios --home /data/local/aios/home serve --port 8765 --android-serial … --adb …`
7. Health: `POST /v1/rpc system.support` must report `package_signing=Ed25519`, `android_apk_host=existing-guest-adb`.
8. Optional demo: trust publisher, deploy `.aiosapp` (installs APK via shim), provision
   `/data/user/0/io.aios.demo/files/connection.json`, transition foreground, collect `result.json`.

## Verification artifacts

| Path | Meaning |
|------|---------|
| `/data/local/aios/home/device-native-verification.json` | Demo end-to-end result (`success`, platform services) |
| `/data/local/aios/home/admin.token` | Admin Bearer credential |
| `/data/local/aios/home/demo.token` | App credential from deploy |
| `/data/local/aios/core.log` | Core stdout/stderr |
| `/data/local/aios/core.pid` | Core PID |

Expected demo fields: `success=true`, `android_sdk=34`, `package=io.aios.demo`, all of
`memory/knowledge/rag/tool_registry/tool_invoke/skill/session` true, `task.state=succeeded`.

## Manual scripts

```sh
adb -s fb353fd5 root
adb -s fb353fd5 shell sh /data/local/tmp/aios-scripts/install-core.sh
adb -s fb353fd5 shell sh /data/local/tmp/deploy-demo.sh
adb -s fb353fd5 shell sh /data/local/tmp/aios-scripts/verify-core.sh
```

## Rebuild `_cffi_backend.so` (host, NDK)

```powershell
$clang = "…\android-ndk-r27c\toolchains\llvm\prebuilt\windows-x86_64\bin\clang.exe"
& $clang --target=aarch64-linux-android24 -shared -fPIC -O2 `
  -I "$stage\rootfs\usr\include\python3.14" -I "$stage\rootfs\usr\include" `
  -DFFI_BUILDING=1 -DUSE__THREAD -DHAVE_SYNC_SYNCHRONIZE -DNDEBUG `
  "$stage\src\cffi-src\cffi-2.1.1\src\c\_cffi_backend.c" `
  -L "$stage\rootfs\usr\lib" -lpython3.14 -lffi `
  -Wl,-rpath,/data/local/aios/usr/lib -o "$stage\build\_cffi_backend.so"
```

## Boot persistence (optional, requires reboot)

`adb disable-verity` already succeeded on this device. After reboot:

1. `adb remount` (overlayfs) should make `/system` writable.
2. Install `/system/etc/init/aios.rc` starting Core at boot.
3. Confirm with user before rebooting the vehicle.

## Notes

- Termux APK is **not** installed on the vehicle.
- Device has no outbound internet; all artifacts are pushed offline.
- `run-as` is unavailable under root adbd; connection.json is written as root to the app UID path.
- OpenSSL legacy provider warning is harmless (Ed25519 still works).
