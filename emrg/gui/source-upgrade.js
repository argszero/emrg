"use strict";
/**
 * source-upgrade.js — the pure half of the source-based upgrade (host 2026-12-24).
 *
 * The flow matches the binary-download upgrade in `updater.js`: something prepares an
 * artifact, then `emrg:applyUpdate` hands it to a detached script that ends EMRG, puts the
 * files in place and starts the GUI again. What differs is how the artifact is produced:
 * the tagged source is cloned, its dependencies are refreshed, and the installer package
 * is compiled on this machine.
 *
 * Every desktop platform is supported with its own shell and its own artifact:
 *   macOS / Linux → `emrg-build-from-source.sh` (bash) → the .pkg / .AppImage
 *   Windows       → `emrg-build-from-source.ps1` (PowerShell) → the -files.zip install tree
 * The Windows archive is what `emrg:applyUpdate` already unpacks (Expand-Archive), so
 * the Windows build needs no Inno Setup (`iscc`).
 */

const REPO_URL = "https://github.com/argszero/emrg.git";

/**
 * The package index the build probes before it installs anything, and the mirror it
 * falls back to when that index does not answer (host 2026-12-25: pypi.org times out on
 * this machine, and pip's own retries — 6 × 15 s per package — turned a build into seven
 * minutes of silence). The script picks; the host configures nothing.
 */
const PYPI_PROBE_URL = "https://pypi.org/simple/pip/";
const PYPI_MIRROR = "https://pypi.tuna.tsinghua.edu.cn/simple";

/** Whether a local source build exists for this platform. */
function sourceBuildSupported(platform) {
  return platform === "darwin" || platform === "linux" || platform === "win32";
}

/** The directory the source checkout and its build products live in. */
function sourceBuildDir(workDir) {
  return require("node:path").join(workDir, "src");
}

/**
 * The line the script prints once the package exists. `main.js` reads the artifact path
 * off this line and nothing else, so a build that printed its progress but no marker
 * counts as a build that produced no artifact.
 */
const ARTIFACT_MARKER = "EMRG_BUILT_ARTIFACT=";

/** Read the artifact path out of the build's output, or null when no marker was printed. */
function parseArtifactLine(output) {
  const lines = String(output || "").split(/\r?\n/);
  for (let i = lines.length - 1; i >= 0; i -= 1) {
    const line = lines[i];
    if (line.startsWith(ARTIFACT_MARKER)) {
      const value = line.slice(ARTIFACT_MARKER.length).trim();
      if (value) return value;
    }
  }
  return null;
}

/** Quote one PowerShell literal (single-quoted, a quote doubles). */
function psq(s) {
  return "'" + String(s).split("'").join("''") + "'";
}

/**
 * The PowerShell script that builds the Windows update archive on this machine.
 *
 * Same order as the bash script (asserted in `test/source-upgrade.test.js`): clone →
 * dependencies → runtime → icon assets → renderer → electron-builder → pack the install
 * tree → print the marker. Every step is PowerShell or a Windows-native program
 * (node/npm, uv, python, Compress-Archive); nothing here needs bash.
 *
 * @returns {{name: string, text: string}} the file to write and what goes in it
 */
function sourceBuildScriptWindows({ tag, dir }) {
  // 宿主 2026-12-25：界面上要看得出「执行了什么命令、跑到第几步」。每一真实命令前打一行
  // `[emrg] ===== step 3/8: <命令>`，跑完打一行 `done in Ns`，进度框照这些行走。
  const cmd = (text, run = text) => [
    `Step ${psq(text)}`,
    run,
    "if ($LASTEXITCODE -ne 0) { exit 1 }",
    "DoneStep",
  ];
  const lines = [
    "$ErrorActionPreference = 'Stop'",
    // The host may have these anywhere — per-user installs, npm's global prefix, cargo.
    '$env:PATH = "$env:USERPROFILE\\.local\\bin;$env:APPDATA\\npm;$env:USERPROFILE\\.cargo\\bin;$env:PATH"',
    "foreach ($tool in @('git','uv','node','npm')) {",
    "  if (-not (Get-Command $tool -ErrorAction SilentlyContinue)) {",
    '    Write-Output "EMRG_NEEDS_TOOL=$tool: building from source needs $tool on PATH, and it was not found."',
    "    exit 3",
    "  }",
    "}",
    `New-Item -ItemType Directory -Path ${psq(dir)} -Force | Out-Null`,
    `Set-Location ${psq(dir)}`,
    "if (Test-Path src) { Remove-Item src -Recurse -Force }",
    "$script:Total = 8",
    "$script:Step = 0",
    "$script:T0 = Get-Date",
    "function Step($text) {",
    "  $script:Step++",
    "  $script:T0 = Get-Date",
    '  Write-Output ""',
    '  Write-Output ("[emrg] ===== step " + $script:Step + "/" + $script:Total + ": " + $text)',
    "}",
    "function DoneStep {",
    "  $s = [int](((Get-Date) - $script:T0).TotalSeconds)",
    '  Write-Output ("[emrg] ===== step " + $script:Step + "/" + $script:Total + " done in " + $s + "s")',
    "}",
    ...cmd(
      `git clone --progress --depth 1 --branch ${tag} ${REPO_URL} src`,
      `git clone --progress --depth 1 --branch ${psq(tag)} ${psq(REPO_URL)} src`,
    ),
    "Set-Location src",
    ...cmd("npm --prefix emrg/gui ci"),
    ...cmd("npm --prefix emrg/gui/renderer ci"),
    // 宿主 2026-12-25：连不上 pypi.org 时不让人去配 pip，脚本自己探一次再决定源；
    // 宿主已经配过源（PIP_INDEX_URL 或 pip.conf）就不插手。
    "if (-not $env:PIP_INDEX_URL -and -not (Test-Path (Join-Path $env:USERPROFILE '.config\\pip\\pip.conf')) -and -not (Test-Path (Join-Path $env:USERPROFILE '.pip\\pip.conf'))) {",
    "  $pypiOk = $false",
    `  try { Invoke-WebRequest -Uri ${psq(PYPI_PROBE_URL)} -Method Head -TimeoutSec 8 -UseBasicParsing | Out-Null; $pypiOk = $true } catch { }`,
    "  if ($pypiOk) {",
    '    Write-Output "[emrg] pypi.org answers - pip uses it"',
    "  } else {",
    `    $env:PIP_INDEX_URL = ${psq(PYPI_MIRROR)}`,
    '    Write-Output "[emrg] pypi.org does not answer - pip uses the Tsinghua mirror"',
    "  }",
    "}",
    ...cmd("powershell -NoProfile -ExecutionPolicy Bypass -File packaging\\build-runtime.ps1"),
    ...cmd("powershell -NoProfile -ExecutionPolicy Bypass -File packaging\\gen-assets.ps1"),
    ...cmd("npm --prefix emrg/gui/renderer run build"),
    ...cmd("npm --prefix emrg/gui run dist"),
    ...cmd("powershell -NoProfile -ExecutionPolicy Bypass -File packaging\\pack-install-tree.ps1"),
    "$zip = Get-ChildItem -Path (Join-Path $PWD 'dist\\artifacts') -Filter 'EMRG-*-windows-x64-files.zip' -ErrorAction SilentlyContinue | Select-Object -First 1",
    "if (-not $zip) {",
    '  Write-Output "EMRG_NEEDS_TOOL=none: the build finished but produced no installer package under dist/artifacts"',
    "  exit 4",
    "}",
    `Write-Output ("${ARTIFACT_MARKER}" + $zip.FullName)`,
    'Write-Output "[emrg] source build finished"',
  ];
  return { name: "emrg-build-from-source.ps1", text: lines.join("\r\n") + "\r\n" };
}

/**
 * The script that clones the tagged source, refreshes its dependencies and builds the
 * installer package on this machine.
 *
 * Ordering is the contract, and it is asserted in `test/source-upgrade.test.js`:
 *   clone → dependencies (npm ci in the GUI and the renderer) → runtime (build-runtime.sh,
 *   which is where `uv python install 3.13.9` and the pip dependencies happen) → icon
 *   assets → renderer build → electron-builder → make-installer.sh → print the marker.
 * Building before the dependencies are refreshed is how a stale `node_modules` ships in a
 * package that reports the new version.
 *
 * @returns {{name: string, text: string}} the file to write and what goes in it
 */
function sourceBuildScript({ tag, dir, platform = process.platform }) {
  if (platform === "win32") return sourceBuildScriptWindows({ tag, dir });
  const q = (s) => "'" + String(s).split("'").join("'\\''") + "'";
  const lines = [
    "#!/bin/bash",
    // No `exec >> build.log`: the parent reads this stdout for the progress box, and a
    // script that sends its own output to a file leaves that box at one line for a build
    // that takes minutes (host 2026-12-25). `main.js` writes the log file from the same
    // lines instead.
    "set -u",
    "echo '[emrg] source build started'",
    // 宿主 2026-12-25：界面上要看得出「执行了什么命令、跑到第几步」。每一真实命令前打一行
    // `[emrg] ===== step 3/8: <命令>`，跑完打一行 `done in Ns`，进度框照这些行走。
    "TOTAL=8",
    "STEP=0",
    'step() { STEP=$((STEP+1)); T0=$SECONDS; echo; echo "[emrg] ===== step $STEP/$TOTAL: $1"; }',
    'done_step() { echo "[emrg] ===== step $STEP/$TOTAL done in $((SECONDS-T0))s"; }',
    // The host may have these anywhere — asdf shims, ~/.local/bin, Homebrew — and a
    // non-interactive shell does not read the rc files that put them on PATH.
    'export PATH="$HOME/.local/bin:$HOME/.asdf/shims:$HOME/.cargo/bin:/opt/homebrew/bin:/usr/local/bin:$PATH"',
    "for tool in git uv node npm; do",
    '  if ! command -v "$tool" >/dev/null 2>&1; then',
    '    echo "EMRG_NEEDS_TOOL=$tool: building from source needs $tool on PATH, and it was not found."',
    "    exit 3",
    "  fi",
    "done",
    `mkdir -p ${q(dir)} || exit 1`,
    `cd ${q(dir)} || exit 1`,
    `rm -rf src`,
    `step ${q(`git clone --progress --depth 1 --branch ${tag} ${REPO_URL} src`)}`,
    `git clone --progress --depth 1 --branch ${q(tag)} ${q(REPO_URL)} src || exit 1`,
    "done_step",
    `cd src || exit 1`,
    // Dependencies first: the GUI's own devDependencies (electron, electron-builder) and
    // the renderer's (vite, typescript) are what the build below runs on.
    `step ${q("npm --prefix emrg/gui ci")}`,
    "npm --prefix emrg/gui ci || exit 1",
    "done_step",
    `step ${q("npm --prefix emrg/gui/renderer ci")}`,
    "npm --prefix emrg/gui/renderer ci || exit 1",
    "done_step",
    // 宿主 2026-12-25：连不上 pypi.org 时不让人去配 pip，脚本自己探一次再决定源；
    // 宿主已经配过源（PIP_INDEX_URL 或 pip.conf）就不插手。探测带 8 秒上限。
    'if [ -z "${PIP_INDEX_URL:-}" ] && [ ! -f "$HOME/.config/pip/pip.conf" ] && [ ! -f "$HOME/.pip/pip.conf" ]; then',
    `  if curl -fsS -o /dev/null -m 8 -I ${q(PYPI_PROBE_URL)} 2>/dev/null; then`,
    '    echo "[emrg] pypi.org answers - pip uses it"',
    "  else",
    `    export PIP_INDEX_URL=${q(PYPI_MIRROR)}`,
    '    echo "[emrg] pypi.org does not answer - pip uses the Tsinghua mirror"',
    "  fi",
    "fi",
    `step ${q("bash packaging/build-runtime.sh")}`,
    "bash packaging/build-runtime.sh || exit 1",
    "done_step",
    `step ${q("bash packaging/gen-assets.sh")}`,
    "bash packaging/gen-assets.sh || exit 1",
    "done_step",
    `step ${q("npm --prefix emrg/gui/renderer run build")}`,
    "npm --prefix emrg/gui/renderer run build || exit 1",
    "done_step",
    `step ${q("npm --prefix emrg/gui run dist")}`,
    "npm --prefix emrg/gui run dist || exit 1",
    "done_step",
    `step ${q(`bash packaging/make-installer.sh ${platform === "darwin" ? "darwin" : "linux"}`)}`,
    `bash packaging/make-installer.sh ${q(platform === "darwin" ? "darwin" : "linux")} || exit 1`,
    "done_step",
    `ARTIFACT="$(ls dist/artifacts/EMRG-*.pkg dist/artifacts/EMRG-*.AppImage 2>/dev/null | head -1)"`,
    'if [ -z "$ARTIFACT" ]; then',
    '  echo "EMRG_NEEDS_TOOL=none: the build finished but produced no installer package under dist/artifacts"',
    "  exit 4",
    "fi",
    `echo "${ARTIFACT_MARKER}$PWD/$ARTIFACT"`,
    "echo '[emrg] source build finished'",
  ];
  return { name: "emrg-build-from-source.sh", text: lines.join("\n") + "\n" };
}

/** How `main.js` starts the build script on this platform. */
function sourceBuildSpawn(platform, scriptPath) {
  if (platform === "win32") {
    return {
      command: "powershell.exe",
      args: ["-NoProfile", "-ExecutionPolicy", "Bypass", "-File", scriptPath],
    };
  }
  return { command: "/bin/bash", args: [scriptPath] };
}

module.exports = {
  REPO_URL,
  ARTIFACT_MARKER,
  PYPI_PROBE_URL,
  PYPI_MIRROR,
  sourceBuildSupported,
  sourceBuildDir,
  sourceBuildScript,
  sourceBuildSpawn,
  parseArtifactLine,
  psq,
};
