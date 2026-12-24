# EMRG Phase 4 — pack the Windows install tree into the update archive.
#
# The Windows update installs from EMRG-<version>-windows-x64-files.zip: the install
# tree itself (runtime/ + emrg-gui/EMRG/), which emrg/gui/updater.js unpacks into
# %USERPROFILE%\.emrg\global\install with Expand-Archive. This is the second half of
# packaging/make-installer.sh's windows branch (the staging + Compress-Archive) without
# Inno Setup: a host building from source does not need iscc to get an update archive.
#
# Run after build-runtime and electron-builder:
#   powershell -NoProfile -ExecutionPolicy Bypass -File packaging\pack-install-tree.ps1

$ErrorActionPreference = 'Stop'
$Root = Split-Path -Parent $PSScriptRoot
$Dist = Join-Path $Root 'dist'
$Runtime = Join-Path $Dist 'runtime'
$WinUnpacked = Join-Path $Root 'emrg\gui\dist\win-unpacked'

if (-not (Test-Path $Runtime)) {
  Write-Error "!! runtime not found ($Runtime) — run packaging\build-runtime.ps1 first"
  exit 1
}
if (-not (Test-Path $WinUnpacked)) {
  Write-Error "!! win-unpacked not found ($WinUnpacked) — run: cd emrg/gui && npm run dist first"
  exit 1
}

$Version = '0.0.0'
$verFile = Join-Path $Runtime 'version.txt'
if (Test-Path $verFile) {
  $read = (Get-Content $verFile -Raw)
  if ($read) { $Version = $read.Trim() }
}

$Stage = Join-Path ([System.IO.Path]::GetTempPath()) ("emrg-stage-" + [guid]::NewGuid().ToString('N'))
$Payload = Join-Path $Stage 'payload'
New-Item -ItemType Directory -Path $Payload -Force | Out-Null
Copy-Item -Path (Join-Path $Runtime '*') -Destination $Payload -Recurse -Force
New-Item -ItemType Directory -Path (Join-Path $Payload 'emrg-gui') -Force | Out-Null
Copy-Item -Path $WinUnpacked -Destination (Join-Path $Payload 'emrg-gui\EMRG') -Recurse -Force

New-Item -ItemType Directory -Path (Join-Path $Dist 'artifacts') -Force | Out-Null
$zip = Join-Path $Dist ("artifacts\EMRG-$Version-windows-x64-files.zip")
if (Test-Path $zip) { Remove-Item $zip -Force }
Compress-Archive -Force -Path (Join-Path $Payload '*') -DestinationPath $zip
if (-not (Test-Path $zip) -or ((Get-Item $zip).Length -eq 0)) {
  Write-Error "!! the update archive was not written: $zip"
  exit 1
}
Remove-Item $Stage -Recurse -Force
Write-Output "==> artifact: $zip"
