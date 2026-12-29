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

/**
 * 复用的检出目录，所有 tag 共用一份。
 *
 * 宿主 2026-12-26：实测 clone 一次 v0.4.51 花 472 秒只传了 6.95 MiB（10–21 KiB/s），而每次
 * 源码升级都 `rm -rf src` 重新克隆。检出留在这里，第 1 步只 fetch 一个 tag。名字刻意不以
 * `emrg-upgrade-` 开头：`main.js` 的 `cleanupOldUpgradeDirs()` 会删掉 tmpdir 下所有该前缀
 * 的目录，检出放在那里等于每次升级开头被删掉。
 */
function sourceCheckoutDir() {
  return require("node:path").join(require("node:os").tmpdir(), "emrg-source-checkout");
}

/**
 * 宿主 2026-12-26：日志要看出什么时候执行了什么。每一非空行前缀本地时间
 * `YYYY-MM-DD HH:MM:SS `，空行原样保留（它是步骤之间的间隔）。
 * `main.js` 写 build.log 与推给进度框之前都先过这里，所以文件与界面同一份。
 */
function stampLines(lines, when = new Date()) {
  const pad = (n) => String(n).padStart(2, "0");
  const stamp =
    `${when.getFullYear()}-${pad(when.getMonth() + 1)}-${pad(when.getDate())} ` +
    `${pad(when.getHours())}:${pad(when.getMinutes())}:${pad(when.getSeconds())}`;
  return (lines || []).map((line) => (String(line).trim() ? `${stamp} ${line}` : String(line)));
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
function sourceBuildScriptWindows({ tag, dir, checkout = sourceCheckoutDir() }) {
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
    // 宿主 2026-12-29 17:54:53：`"$tool:"` 被 PowerShell 当成 scope 限定名，解析期就报
    // InvalidVariableReferenceWithDrive，整份脚本一行都没跑。写成 "${tool}:" 才是变量加冒号。
    '    Write-Output "EMRG_NEEDS_TOOL=${tool}: building from source needs $tool on PATH, and it was not found."',
    "    exit 3",
    "  }",
    "}",
    `New-Item -ItemType Directory -Path ${psq(dir)} -Force | Out-Null`,
    `Set-Location ${psq(dir)}`,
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
    `$checkout = ${psq(checkout)}`,
    "New-Item -ItemType Directory -Path $checkout -Force | Out-Null",
    `Step ${psq(`git clone --progress --depth 1 --branch ${tag} ${REPO_URL} src (reuse the checkout when it is there)`)}`,
    "$reused = $false",
    "if (Test-Path (Join-Path $checkout 'src\\.git')) {",
    `  & git -C (Join-Path $checkout 'src') fetch --progress --depth 1 --force origin ${psq(`+refs/tags/${tag}:refs/tags/${tag}`)}`,
    "  if ($LASTEXITCODE -eq 0) {",
    `    & git -C (Join-Path $checkout 'src') -c advice.detachedHead=false checkout --force --detach ${psq(tag)}`,
    "    if ($LASTEXITCODE -eq 0) { $reused = $true }",
    "  }",
    "}",
    "if ($reused) {",
    '  Write-Output ("[emrg] reusing the checkout at " + (Join-Path $checkout "src"))',
    "} else {",
    '  Write-Output ("[emrg] no reusable checkout at " + (Join-Path $checkout "src") + " - cloning the tag")',
    "  if (Test-Path (Join-Path $checkout 'src')) { Remove-Item (Join-Path $checkout 'src') -Recurse -Force }",
    `  & git clone --progress --depth 1 --branch ${psq(tag)} ${psq(REPO_URL)} (Join-Path $checkout 'src')`,
    "  if ($LASTEXITCODE -ne 0) { exit 1 }",
    "}",
    // 上一版的安装包还在 dist\\artifacts 里，而产物是按 EMRG-*-windows-x64-files.zip 挑的。
    "foreach ($stale in @('dist','emrg\\gui\\dist','emrg\\gui\\renderer\\dist')) {",
    "  $p = Join-Path (Join-Path $checkout 'src') $stale",
    "  if (Test-Path $p) { Remove-Item $p -Recurse -Force }",
    "}",
    "if (Test-Path src) { Remove-Item src -Recurse -Force }",
    "New-Item -ItemType Junction -Path src -Target (Join-Path $checkout 'src') | Out-Null",
    "DoneStep",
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
function sourceBuildScript({ tag, dir, platform = process.platform, checkout = sourceCheckoutDir() }) {
  if (platform === "win32") return sourceBuildScriptWindows({ tag, dir, checkout });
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
    `CHECKOUT=${q(checkout)}`,
    `mkdir -p ${q(dir)} "$CHECKOUT" || exit 1`,
    `cd ${q(dir)} || exit 1`,
    `step ${q(`git clone --progress --depth 1 --branch ${tag} ${REPO_URL} src (reuse the checkout when it is there)`)}`,
    `if [ -d "$CHECKOUT/src/.git" ] && git -C "$CHECKOUT/src" fetch --progress --depth 1 --force origin ${q(`+refs/tags/${tag}:refs/tags/${tag}`)} && git -C "$CHECKOUT/src" -c advice.detachedHead=false checkout --force --detach ${q(tag)}; then`,
    `  echo "[emrg] reusing the checkout at $CHECKOUT/src"`,
    "else",
    `  echo "[emrg] no reusable checkout at $CHECKOUT/src - cloning the tag"`,
    `  rm -rf "$CHECKOUT/src"`,
    `  git clone --progress --depth 1 --branch ${q(tag)} ${q(REPO_URL)} "$CHECKOUT/src" || exit 1`,
    "fi",
    // 上一版的安装包还躺在 dist/artifacts 里，而产物是 `ls EMRG-*.pkg | head -1` 挑的。
    `rm -rf "$CHECKOUT/src/dist" "$CHECKOUT/src/emrg/gui/dist" "$CHECKOUT/src/emrg/gui/renderer/dist"`,
    `rm -rf src && ln -s "$CHECKOUT/src" src || exit 1`,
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
  sourceCheckoutDir,
  stampLines,
  sourceBuildScript,
  sourceBuildSpawn,
  parseArtifactLine,
  psq,
};
