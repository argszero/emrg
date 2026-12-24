# EMRG Phase 4 — generate the icon assets on Windows from PowerShell.
#
# icon.svg → 1024x1024 icon.png (rsvg-convert when present, else Chrome/Edge
# headless with the transparent HTML wrapper and --default-background-color=00000000),
# then packaging/icon_assets.py derives icon-512/256.png and icon.ico from it.
# The render is checked for both defects: a blank/transparent icon and one that lost
# its alpha channel (the white ring of rant 2026-10-13T17:45:42).
#
# Run from the repo root: powershell -NoProfile -ExecutionPolicy Bypass -File packaging\gen-assets.ps1

$ErrorActionPreference = 'Stop'
$Root = Split-Path -Parent $PSScriptRoot
$Out = Join-Path $Root 'packaging\assets'
$Svg = Join-Path $Out 'icon.svg'
$Png = Join-Path $Out 'icon.png'
$Helper = Join-Path $Root 'packaging\icon_assets.py'

if (-not (Test-Path $Svg)) { Write-Error "ERROR: $Svg not found — design source missing"; exit 1 }

# The runtime python built earlier (build-runtime.ps1) is the reliable interpreter here.
$python = $null
foreach ($cand in @('python-dist\python.exe', 'python-dist\python3.13.exe')) {
  $p = Join-Path $Root ("dist\runtime\bin\$cand")
  if (Test-Path $p) { $python = $p; break }
}
if (-not $python) {
  $cmd = Get-Command python -ErrorAction SilentlyContinue
  if ($cmd) { $python = $cmd.Source }
}
if (-not $python) { Write-Error "ERROR: no python found to derive the icon assets"; exit 1 }

function Test-Icon {
  & $python $Helper check $Png 2>$null | Out-Null
  return ($LASTEXITCODE -eq 0)
}

function Render-Icon {
  $rsvg = Get-Command rsvg-convert -ErrorAction SilentlyContinue
  if ($rsvg) {
    Write-Output "    renderer: rsvg-convert"
    & rsvg-convert -w 1024 -h 1024 $Svg -o $Png 2>$null
    if ((Test-Path $Png) -and (Test-Icon)) { return $true }
    Write-Output "    rsvg-convert produced a blank/transparent icon — falling back to Chrome/Edge headless"
  }
  $html = Join-Path $Out '.icon-render.html'
  $svgUrl = 'file:///' + $Svg.Replace('\', '/')
  $pageUrl = 'file:///' + $html.Replace('\', '/')
  $page = '<!DOCTYPE html><html><head><meta charset="utf-8">' +
    '<style>html,body{margin:0;padding:0;background:transparent}</style></head>' +
    '<body><img src="' + $svgUrl + '" width="1024" height="1024"></body></html>'
  [System.IO.File]::WriteAllText($html, $page, (New-Object System.Text.UTF8Encoding($false)))
  $browsers = @()
  if ($env:ProgramFiles) { $browsers += (Join-Path $env:ProgramFiles 'Google\Chrome\Application\chrome.exe') }
  if (${env:ProgramFiles(x86)}) { $browsers += (Join-Path ${env:ProgramFiles(x86)} 'Microsoft\Edge\Application\msedge.exe') }
  if ($env:LOCALAPPDATA) { $browsers += (Join-Path $env:LOCALAPPDATA 'Google\Chrome\Application\chrome.exe') }
  $profile = Join-Path ([System.IO.Path]::GetTempPath()) ("emrg-icon-chrome-" + [guid]::NewGuid().ToString('N'))
  foreach ($b in $browsers) {
    if (-not (Test-Path $b)) { continue }
    Write-Output "    renderer: $b (headless, HTML wrapper, transparent bg)"
    $bargs = @(
      '--headless', '--disable-gpu', '--hide-scrollbars', '--force-device-scale-factor=1',
      '--allow-file-access-from-files', '--default-background-color=00000000',
      "--user-data-dir=`"$profile`"",
      "--screenshot=`"$Png`"", '--window-size=1024,1024', "`"$pageUrl`""
    )
    $proc = Start-Process -FilePath $b -ArgumentList $bargs -PassThru -WindowStyle Hidden
    if (-not $proc.WaitForExit(120000)) { try { $proc.Kill() } catch {} }
    if ((Test-Path $Png) -and (Test-Icon)) {
      Remove-Item $html -Force -ErrorAction SilentlyContinue
      Remove-Item $profile -Recurse -Force -ErrorAction SilentlyContinue
      return $true
    }
  }
  Remove-Item $html -Force -ErrorAction SilentlyContinue
  Remove-Item $profile -Recurse -Force -ErrorAction SilentlyContinue
  return $false
}

Write-Output "==> rendering icon.svg to 1024x1024 icon.png"
if (-not (Render-Icon)) { Write-Error "ERROR: no SVG renderer produced an opaque icon (rsvg-convert / Chrome / Edge)"; exit 1 }

Write-Output "==> resizing to 512/256"
& $python $Helper sizes $Png $Out
if ($LASTEXITCODE -ne 0) { exit 1 }

Write-Output "==> icon.ico (multi-size, win)"
& $python $Helper ico $Png (Join-Path $Out 'icon.ico')
if ($LASTEXITCODE -ne 0) { exit 1 }

foreach ($name in @('icon.png', 'icon-512.png', 'icon-256.png', 'icon.ico')) {
  $p = Join-Path $Out $name
  if (-not (Test-Path $p) -or ((Get-Item $p).Length -eq 0)) { Write-Error "ERROR: $name was not written"; exit 1 }
}
Write-Output "==> icon assets OK"
