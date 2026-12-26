# EMRG Phase 4 — build dist/runtime on Windows from PowerShell.
#
# The Windows port of packaging/build-runtime.sh: standalone CPython 3.13.9 via uv,
# the python-dist copy + the DLLs beside the python.exe copies (R100), the launcher
# .cmd files normalized to pure CRLF (R126), the source copy, the pip --target lib/
# and version.txt. Same layout the bash script writes; no bash needed.
#
# Run from the repo root: powershell -NoProfile -ExecutionPolicy Bypass -File packaging\build-runtime.ps1

$ErrorActionPreference = 'Stop'
$Root = Split-Path -Parent $PSScriptRoot
$Dist = Join-Path $Root 'dist\runtime'
$PyVer = '3.13.9'

function Invoke-Native {
  param([scriptblock]$Command)
  & $Command
  if ($LASTEXITCODE -ne 0) { throw "command failed with exit code $LASTEXITCODE" }
}

Write-Output "==> building runtime at $Dist"
if (Test-Path $Dist) { Remove-Item $Dist -Recurse -Force }
foreach ($d in @('bin\python-dist', 'bin', 'source', 'lib', 'assets')) {
  New-Item -ItemType Directory -Path (Join-Path $Dist $d) -Force | Out-Null
}

# ── 1. standalone CPython (uv python install 3.13.9, locked patch R69) ──
Write-Output "==> installing standalone python $PyVer"
Invoke-Native { uv python install $PyVer }
$pyDir = ((Invoke-Native { uv python dir }) | Select-Object -Last 1).ToString().Trim()
$pyRoot = Get-ChildItem -Path $pyDir -Directory -Filter "cpython-$PyVer-*" | Select-Object -First 1
if (-not $pyRoot) { Write-Error "cannot locate standalone python under $pyDir"; exit 1 }
Copy-Item -Path (Join-Path $pyRoot.FullName '*') -Destination (Join-Path $Dist 'bin\python-dist') -Recurse -Force

# ── 2. bin: python.exe copies + DLLs, launchers, CRLF ──
$bin = Join-Path $Dist 'bin'
$pd = Join-Path $bin 'python-dist'
$pyExe = $null
foreach ($cand in @('python3.13.exe', 'python.exe')) {
  $p = Join-Path $pd $cand
  if (Test-Path $p) { $pyExe = $p; break }
}
if (-not $pyExe) { Write-Error "standalone python exe not found under $pd"; exit 1 }
Copy-Item $pyExe (Join-Path $bin 'python.exe') -Force
Copy-Item $pyExe (Join-Path $bin 'python3.exe') -Force
# R100: the DLLs live at the root of python-dist — the bin\python.exe copies miss them.
Get-ChildItem -Path $pd -Filter '*.dll' -File | ForEach-Object {
  Copy-Item $_.FullName (Join-Path $bin $_.Name) -Force
}

foreach ($name in @('emrg', 'emrgd', 'emrg.cmd', 'emrgd.cmd', 'emrg-uninstall')) {
  $src = Join-Path $Root ("bin\$name")
  if (Test-Path $src) { Copy-Item $src (Join-Path $bin $name) -Force }
}
Copy-Item (Join-Path $Root 'emrg\_stop_all.py') (Join-Path $bin 'stop_all.py') -Force

# R126: pure CRLF for the .cmd launchers, asserted (cmd.exe misparses bare LF).
$utf8 = New-Object System.Text.UTF8Encoding($false)
foreach ($name in @('emrg.cmd', 'emrgd.cmd')) {
  $f = Join-Path $bin $name
  if (-not (Test-Path $f)) { continue }
  $text = $utf8.GetString([System.IO.File]::ReadAllBytes($f)).Replace("`r`n", "`n").Replace("`n", "`r`n")
  [System.IO.File]::WriteAllBytes($f, $utf8.GetBytes($text))
  $again = [System.IO.File]::ReadAllBytes($f)
  $cr = @($again | Where-Object { $_ -eq 13 }).Count
  $lf = @($again | Where-Object { $_ -eq 10 }).Count
  if ($lf -eq 0 -or $cr -ne $lf) { throw "$name CRLF normalization failed" }
}

# ── 3. source/ (emrg/ only, excluding gui node_modules and dist, R14) ──
Write-Output "==> copying source"
$srcDst = Join-Path $Dist 'source'
Copy-Item (Join-Path $Root 'emrg') (Join-Path $srcDst 'emrg') -Recurse -Force
foreach ($rel in @('emrg\gui\node_modules', 'emrg\gui\dist')) {
  $p = Join-Path $srcDst $rel
  if (Test-Path $p) { Remove-Item $p -Recurse -Force }
}
Get-ChildItem -Path (Join-Path $srcDst 'emrg') -Recurse -Directory -Filter '__pycache__' -ErrorAction SilentlyContinue |
  Remove-Item -Recurse -Force
Get-ChildItem -Path (Join-Path $srcDst 'emrg') -Recurse -File -Filter '*.pyc' -ErrorAction SilentlyContinue |
  Remove-Item -Force
New-Item -ItemType File -Path (Join-Path $srcDst 'py.typed') -Force | Out-Null
if (Test-Path (Join-Path $Root 'LICENSE')) {
  Copy-Item (Join-Path $Root 'LICENSE') (Join-Path $srcDst 'LICENSE') -Force
}

# ── 4. lib/ (pip --target, full dependency tree R3/R43) ──
Write-Output "==> installing deps to lib/"
# 2026-12-26: without --only-binary pip walks jinja2 back to 2.7.3-2.6 sdists whose
# setup.py still says `from setuptools import Feature`, which modern setuptools dropped.
Invoke-Native { & $pyExe -m pip install --quiet --only-binary :all: --target (Join-Path $Dist 'lib') rich httpx pyyaml jinja2 websockets }

# ── 5. assets/LICENSE/version ──
if (Test-Path (Join-Path $Root 'LICENSE')) {
  Copy-Item (Join-Path $Root 'LICENSE') (Join-Path $Dist 'assets\LICENSE') -Force
} else {
  Set-Content -Path (Join-Path $Dist 'assets\LICENSE') -Value 'Apache-2.0' -NoNewline
}
$srcSlash = (Join-Path $Dist 'source').Replace('\', '/')
$ver = (& $pyExe -c "import sys; sys.path.insert(0, '$srcSlash'); import emrg as e; print(e.__version__)" 2>$null | Select-Object -Last 1)
if ($ver) { $ver = $ver.ToString().Trim() }
if (-not $ver) {
  $line = Select-String -Path (Join-Path $Root 'emrg\__init__.py') -Pattern '__version__\s*=\s*"([^"]+)"' | Select-Object -First 1
  if ($line) { $ver = $line.Matches[0].Groups[1].Value }
}
if (-not $ver) { Write-Error "could not read the EMRG version from the source tree"; exit 1 }
Set-Content -Path (Join-Path $Dist 'version.txt') -Value $ver -NoNewline

$size = (Get-ChildItem -Path $Dist -Recurse -File | Measure-Object -Property Length -Sum).Sum
Write-Output ("==> runtime size: {0:N1} MB" -f ($size / 1MB))
Write-Output "==> runtime built OK"
