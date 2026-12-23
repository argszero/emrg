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
 * Only macOS and Linux have a script here — the Windows installer is built by Inno Setup
 * (`iscc`), which this flow does not carry — and `sourceBuildSupported` is the question
 * `main.js` asks before it writes one.
 */

const REPO_URL = "https://github.com/argszero/emrg.git";

/** Whether a local source build exists for this platform. */
function sourceBuildSupported(platform) {
  return platform === "darwin" || platform === "linux";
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
function sourceBuildScript({ tag, dir, log }) {
  const q = (s) => "'" + String(s).split("'").join("'\\''") + "'";
  const lines = [
    "#!/bin/bash",
    `exec >> ${q(log)} 2>&1`,
    "set -u",
    "echo '[emrg] source build started'",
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
    `echo "[emrg] cloning ${REPO_URL} at ${tag}"`,
    `git clone --depth 1 --branch ${q(tag)} ${q(REPO_URL)} src || exit 1`,
    `cd src || exit 1`,
    // Dependencies first: the GUI's own devDependencies (electron, electron-builder) and
    // the renderer's (vite, typescript) are what the build below runs on.
    'echo "[emrg] refreshing dependencies (emrg/gui)"',
    "npm --prefix emrg/gui ci || exit 1",
    'echo "[emrg] refreshing dependencies (emrg/gui/renderer)"',
    "npm --prefix emrg/gui/renderer ci || exit 1",
    'echo "[emrg] building the runtime (standalone python, pip deps, source)"',
    "bash packaging/build-runtime.sh || exit 1",
    'echo "[emrg] generating icon assets"',
    "bash packaging/gen-assets.sh || exit 1",
    'echo "[emrg] building the renderer"',
    "npm --prefix emrg/gui/renderer run build || exit 1",
    'echo "[emrg] running electron-builder"',
    "npm --prefix emrg/gui run dist || exit 1",
    'echo "[emrg] building the installer package"',
    `bash packaging/make-installer.sh ${q(process.platform === "darwin" ? "darwin" : "linux")} || exit 1`,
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

module.exports = {
  REPO_URL,
  ARTIFACT_MARKER,
  sourceBuildSupported,
  sourceBuildDir,
  sourceBuildScript,
  parseArtifactLine,
};
