#Requires -Version 5.1
<#
  AIOS vehicle-native installer (Windows host -> Android guest via ADB).
  Deploys Python runtime + AIOS Core on-device as root, then optionally the demo APK package.
  Offline: host must already hold aios-rootfs.tar.gz, aios-wheels, _cffi_backend.so, cffi-pkg, scripts.
#>
param(
  [string]$Serial = "fb353fd5",
  [string]$Stage = "$env:LOCALAPPDATA\Temp\opencode\aios-device-stage",
  [switch]$SkipDemo,
  [switch]$SkipRuntime
)

$ErrorActionPreference = "Stop"
function Invoke-Adb {
  param([Parameter(ValueFromRemainingArguments=$true)]$Args)
  & adb -s $Serial @Args
  if ($LASTEXITCODE -ne 0) { throw "adb failed: $Args (exit $LASTEXITCODE)" }
}

Write-Host "== AIOS vehicle-native install (serial=$Serial) =="
Invoke-Adb root | Out-Null
Start-Sleep -Seconds 1
Invoke-Adb shell "id" | Out-Null

# Push scripts
$scriptDir = Join-Path $PSScriptRoot "scripts"
Invoke-Adb shell "mkdir -p /data/local/tmp/aios-scripts /data/local/tmp/aios-wheels /data/local/aios/home"
Get-ChildItem $scriptDir -Filter *.sh | ForEach-Object {
  $text = [System.IO.File]::ReadAllText($_.FullName) -replace "`r`n", "`n"
  $tmp = Join-Path $env:TEMP $_.Name
  [System.IO.File]::WriteAllText($tmp, $text, (New-Object System.Text.UTF8Encoding($false)))
  Invoke-Adb push $tmp ("/data/local/tmp/aios-scripts/" + $_.Name) | Out-Null
  Remove-Item $tmp -Force
}
Invoke-Adb shell "chmod 755 /data/local/tmp/aios-scripts/*.sh"

if (-not $SkipRuntime) {
  # rootfs
  $rootfs = Join-Path $Stage "rootfs.tar.gz"
  if (Test-Path $rootfs) {
    if (-not (Invoke-Adb shell "test -x /data/local/aios/usr/bin/python3 && echo YES || echo NO") -match "YES") {
      Write-Host "pushing rootfs..."
      Invoke-Adb push $rootfs /data/local/tmp/aios-rootfs.tar.gz | Out-Null
    }
  }
  # wheels
  $wheels = Join-Path $Stage "wheels"
  if (Test-Path $wheels) {
    Get-ChildItem $wheels -File | ForEach-Object {
      Invoke-Adb push $_.FullName ("/data/local/tmp/aios-wheels/" + $_.Name) | Out-Null
    }
  }
  # cffi artifacts
  $cffiSo = Join-Path $Stage "build\_cffi_backend.so"
  if (Test-Path $cffiSo) { Invoke-Adb push $cffiSo /data/local/tmp/_cffi_backend.so | Out-Null }
  $cffiPkg = Join-Path $Stage "build\cffi-pkg\cffi"
  if (Test-Path $cffiPkg) {
    Invoke-Adb shell "rm -rf /data/local/tmp/cffi-pkg; mkdir -p /data/local/tmp/cffi-pkg"
    Invoke-Adb push $cffiPkg /data/local/tmp/cffi-pkg/cffi | Out-Null
  }
}

Write-Host "installing core on device..."
$out = Invoke-Adb shell "sh /data/local/tmp/aios-scripts/install-core.sh"
Write-Host $out
if ($out -notmatch "INSTALL_CORE_OK") { throw "core install failed" }

if (-not $SkipDemo) {
  $demo = "D:\owner\AIOS\.aios\vehicle-native\demo.aiosapp"
  $pub  = "D:\owner\AIOS\.aios\vehicle-native\publisher.pub"
  if ((Test-Path $demo) -and (Test-Path $pub)) {
    Invoke-Adb push $demo /data/local/tmp/demo.aiosapp | Out-Null
    Invoke-Adb push $pub  /data/local/tmp/publisher.pub  | Out-Null
    if (Test-Path (Join-Path $scriptDir "deploy-demo.sh")) {
      $t = Join-Path $env:TEMP "deploy-demo.sh"
      $text = [System.IO.File]::ReadAllText((Join-Path $scriptDir "deploy-demo.sh")) -replace "`r`n", "`n"
      [System.IO.File]::WriteAllText($t, $text, (New-Object System.Text.UTF8Encoding($false)))
      Invoke-Adb push $t /data/local/tmp/deploy-demo.sh | Out-Null
      Remove-Item $t -Force
      Invoke-Adb shell "chmod 755 /data/local/tmp/deploy-demo.sh"
      Write-Host "deploying demo..."
      $deployOut = Invoke-Adb shell "sh /data/local/tmp/deploy-demo.sh"
      Write-Host $deployOut
      if ($deployOut -notmatch "SUCCESS True") { throw "demo deploy failed" }
      Invoke-Adb shell "cat /data/local/aios/home/device-native-verification.json"
    }
  } else {
    Write-Host "skip demo: package/key not found under .aios\vehicle-native"
  }
}

Write-Host "AIOS_VEHICLE_NATIVE_INSTALL_OK"
