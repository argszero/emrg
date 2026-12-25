"use strict";
/**
 * source-upgrade.test.js — the pure half of the source-based upgrade (host 2026-12-24).
 *
 * The upgrade path is the same as the binary download's after the artifact exists; what
 * this file pins is the build itself: the source is cloned before anything is built, the
 * dependencies are refreshed before the build uses them, the marker line names the
 * artifact, and a platform with no source build says so instead of pretending.
 */
const { test } = require("node:test");
const assert = require("node:assert");
const fs = require("node:fs");
const path = require("node:path");

const src = require("../source-upgrade.js");

const MAIN_SRC = fs.readFileSync(path.join(__dirname, "..", "main.js"), "utf-8");

test("the posix build leaves its output on stdout, so the progress box has something to show", () => {
  const text = src.sourceBuildScript({
    tag: "v0.4.43",
    dir: "/tmp/emrg-upgrade-v0.4.43",
    log: "/tmp/emrg-upgrade-v0.4.43/build.log",
    platform: "darwin",
  }).text;
  // 宿主 2026-12-25：`exec >> build.log 2>&1` 让六分钟的构建在界面上只有一行。
  const redirects = text.split("\n").filter((l) => /^\s*exec\s+\d?>>?/.test(l));
  assert.deepStrictEqual(
    redirects,
    [],
    "the script must not send its own output to a file: main.js reads this stdout for the progress box",
  );
});

test("main.js writes build.log from the same lines it shows", () => {
  assert.match(MAIN_SRC, /const log = path\.join\(dir, "build\.log"\)/, "the log file lives in the build directory");
  assert.ok(
    MAIN_SRC.includes('fs.appendFileSync(log, parts.join("\\n") + "\\n")'),
    "each chunk's lines are appended to build.log as they arrive",
  );
  assert.ok(
    MAIN_SRC.includes("reportInstall({ log: (installProgress?.log || []).concat(parts) })"),
    "the same lines go to the progress box, one frame per chunk rather than one per line",
  );
  assert.ok(
    !MAIN_SRC.includes("for (const line of parts) installLog(line)"),
    "the per-line frame loop is gone",
  );
});

test("every desktop platform carries a local source build", () => {
  assert.strictEqual(src.sourceBuildSupported("darwin"), true);
  assert.strictEqual(src.sourceBuildSupported("linux"), true);
  assert.strictEqual(src.sourceBuildSupported("win32"), true);
  assert.strictEqual(src.sourceBuildSupported("freebsd"), false);
});

test("the build clones the tag, refreshes dependencies and only then builds", () => {
  const plan = src.sourceBuildScript({
    tag: "v0.4.37",
    dir: "/tmp/emrg-upgrade-v0.4.37",
    log: "/tmp/emrg-upgrade-v0.4.37/build.log",
    platform: "darwin",
  });
  assert.strictEqual(plan.name, "emrg-build-from-source.sh");
  const text = plan.text;
  const at = (needle) => {
    const i = text.indexOf(needle);
    assert.ok(i >= 0, `the script must contain: ${needle}`);
    return i;
  };
  const clone = at("git clone --depth 1 --branch 'v0.4.37'");
  const guiDeps = at("npm --prefix emrg/gui ci");
  const rendererDeps = at("npm --prefix emrg/gui/renderer ci");
  const runtime = at("bash packaging/build-runtime.sh");
  const rendererBuild = at("npm --prefix emrg/gui/renderer run build");
  const dist = at("npm --prefix emrg/gui run dist");
  const installer = at("bash packaging/make-installer.sh");
  const marker = at(src.ARTIFACT_MARKER);
  assert.ok(clone < guiDeps, "dependencies are refreshed after the clone");
  assert.ok(guiDeps < rendererDeps, "the GUI and the renderer are both refreshed");
  assert.ok(rendererDeps < runtime, "the runtime builds on refreshed dependencies");
  assert.ok(runtime < rendererBuild, "the renderer builds after the runtime");
  assert.ok(rendererBuild < dist, "electron-builder packages the renderer that was just built");
  assert.ok(dist < installer, "the installer wraps the built GUI");
  assert.ok(installer < marker, "the artifact is named after the installer writes it");
  assert.match(text, /set -u/, "an unset variable stops the build rather than passing empty");
});

test("the script names a missing build tool instead of failing obscurely", () => {
  const text = src.sourceBuildScript({
    tag: "v0.4.37",
    dir: "/tmp/d",
    log: "/tmp/d/build.log",
    platform: "linux",
  }).text;
  for (const tool of ["git", "uv", "node", "npm"]) {
    assert.ok(text.includes(`for tool in git uv node npm`) || text.includes(tool));
  }
  assert.match(text, /EMRG_NEEDS_TOOL=\$tool/, "a missing tool is reported by its name");
  assert.match(text, /\$HOME\/\.local\/bin/, "the host's own tool directories are on PATH");
  assert.match(text, /\$HOME\/\.asdf\/shims/, "asdf shims are on PATH");
});

test("the Windows build is a PowerShell script that packs the install tree, not bash", () => {
  const plan = src.sourceBuildScript({
    tag: "v0.4.37",
    dir: "C:\\Users\\me\\AppData\\Local\\Temp\\emrg-upgrade-v0.4.37",
    log: "C:\\Users\\me\\AppData\\Local\\Temp\\emrg-upgrade-v0.4.37\\build.log",
    platform: "win32",
  });
  assert.strictEqual(plan.name, "emrg-build-from-source.ps1");
  const text = plan.text;
  assert.ok(!text.includes("/bin/bash"), "the Windows build must not ask for bash");
  const at = (needle) => {
    const i = text.indexOf(needle);
    assert.ok(i >= 0, `the Windows script must contain: ${needle}`);
    return i;
  };
  const clone = at("git clone --depth 1 --branch 'v0.4.37'");
  const guiDeps = at("npm --prefix emrg/gui ci");
  const rendererDeps = at("npm --prefix emrg/gui/renderer ci");
  const runtime = at("packaging\\build-runtime.ps1");
  const icons = at("packaging\\gen-assets.ps1");
  const rendererBuild = at("npm --prefix emrg/gui/renderer run build");
  const dist = at("npm --prefix emrg/gui run dist");
  const pack = at("packaging\\pack-install-tree.ps1");
  const marker = at(src.ARTIFACT_MARKER);
  assert.ok(clone < guiDeps, "dependencies are refreshed after the clone");
  assert.ok(guiDeps < rendererDeps, "the GUI and the renderer are both refreshed");
  assert.ok(rendererDeps < runtime, "the runtime builds on refreshed dependencies");
  assert.ok(runtime < icons, "icons are generated after the runtime python exists");
  assert.ok(icons < rendererBuild, "icon assets exist before the GUI is built");
  assert.ok(rendererBuild < dist, "electron-builder packages the renderer that was just built");
  assert.ok(dist < pack, "the install tree is packed from the built GUI");
  assert.ok(pack < marker, "the artifact is named after the archive is written");
  assert.match(text, /-windows-x64-files\.zip/, "the artifact is the install-tree archive the update unpacks");
  assert.match(text, /EMRG_NEEDS_TOOL=\$tool/, "a missing tool is reported by its name");
  assert.match(text, /foreach \(\$tool in @\('git','uv','node','npm'\)\)/, "the four build tools are checked");
  assert.ok(text.includes("'C:\\Users\\me\\AppData\\Local\\Temp\\emrg-upgrade-v0.4.37'"), "the build directory is interpolated as a PowerShell literal");
});

test("the Windows build is launched with powershell, the others with bash", () => {
  const win = src.sourceBuildSpawn("win32", "C:\\Temp\\emrg-build-from-source.ps1");
  assert.strictEqual(win.command, "powershell.exe");
  assert.deepStrictEqual(win.args, ["-NoProfile", "-ExecutionPolicy", "Bypass", "-File", "C:\\Temp\\emrg-build-from-source.ps1"]);
  const posix = src.sourceBuildSpawn("darwin", "/tmp/emrg-build-from-source.sh");
  assert.strictEqual(posix.command, "/bin/bash");
  assert.deepStrictEqual(posix.args, ["/tmp/emrg-build-from-source.sh"]);
});

test("the artifact path is read off the marker line only", () => {
  const out = [
    "[emrg] building the installer package",
    "[emrg] source build finished",
    `${src.ARTIFACT_MARKER}/tmp/x/src/dist/artifacts/EMRG-0.4.37-macos-arm64.pkg`,
  ].join("\n");
  assert.strictEqual(
    src.parseArtifactLine(out),
    "/tmp/x/src/dist/artifacts/EMRG-0.4.37-macos-arm64.pkg",
  );
  assert.strictEqual(src.parseArtifactLine("[emrg] source build finished\n"), null);
  assert.strictEqual(src.parseArtifactLine(""), null);
  assert.strictEqual(src.parseArtifactLine(`${src.ARTIFACT_MARKER}\n`), null);
});
