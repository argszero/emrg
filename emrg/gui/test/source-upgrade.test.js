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

test("a machine that cannot reach pypi.org builds through the mirror with nothing configured", () => {
  const posix = src.sourceBuildScript({
    tag: "v0.4.45",
    dir: "/tmp/emrg-upgrade-v0.4.45",
    log: "/tmp/emrg-upgrade-v0.4.45/build.log",
    platform: "darwin",
  }).text;
  const win = src.sourceBuildScript({ tag: "v0.4.45", dir: "C:\\t", platform: "win32" }).text;

  // 两个脚本都先探 pypi.org，带上超时，并且探在跑 pip 的运行时脚本之前。
  assert.ok(posix.includes(`-m 8 -I '${src.PYPI_PROBE_URL}'`), "the posix probe has an 8 s ceiling");
  assert.ok(win.includes(`Invoke-WebRequest -Uri '${src.PYPI_PROBE_URL}'`), "the Windows probe asks the same host");
  assert.ok(win.includes("-TimeoutSec 8"), "the Windows probe is bounded too");
  const posixProbe = posix.indexOf(src.PYPI_PROBE_URL);
  const posixPip = posix.indexOf("bash packaging/build-runtime.sh");
  assert.ok(posixProbe > 0 && posixProbe < posixPip, "the probe runs before the step that installs with pip");
  const winProbe = win.indexOf(src.PYPI_PROBE_URL);
  const winPip = win.indexOf("packaging\\build-runtime.ps1");
  assert.ok(winProbe > 0 && winProbe < winPip, "same order on Windows");

  // 镜像只在探不通的分支里生效，而且是导出给子进程 pip 读的环境变量。
  assert.ok(posix.includes(`export PIP_INDEX_URL='${src.PYPI_MIRROR}'`));
  assert.ok(win.includes(`$env:PIP_INDEX_URL = '${src.PYPI_MIRROR}'`));
  const mirrorAt = posix.indexOf(`export PIP_INDEX_URL='${src.PYPI_MIRROR}'`);
  const answersAt = posix.indexOf("[emrg] pypi.org answers");
  assert.ok(answersAt > 0 && answersAt < mirrorAt, "the mirror is the else branch, not the default");

  // 宿主自己配过 pip 的源就不插手：环境变量或两个 pip.conf 任一个在，探测就不跑。
  assert.ok(posix.includes('[ -z "${PIP_INDEX_URL:-}" ]'), "an existing PIP_INDEX_URL is left alone");
  assert.ok(posix.includes('[ ! -f "$HOME/.config/pip/pip.conf" ]'), "an existing pip.conf is left alone");
  assert.ok(win.includes("$env:PIP_INDEX_URL"), "Windows checks the environment first");
  assert.ok(win.includes(".config\\pip\\pip.conf"), "Windows checks the pip.conf paths too");
});

test("main.js writes build.log from the same lines it shows", () => {
  assert.match(MAIN_SRC, /const log = path\.join\(dir, "build\.log"\)/, "the log file lives in the build directory");
  // 宿主 2026-12-26：日志要有时间戳，否则 116 行看不出什么时候执行了什么。
  assert.ok(
    MAIN_SRC.includes("const stamped = stampLines(parts);"),
    "each chunk is stamped before it is written anywhere",
  );
  assert.ok(
    MAIN_SRC.includes('fs.appendFileSync(log, stamped.join("\\n") + "\\n")'),
    "each chunk's stamped lines are appended to build.log as they arrive",
  );
  assert.ok(
    MAIN_SRC.includes("reportInstall({ log: (installProgress?.log || []).concat(stamped) })"),
    "the same stamped lines go to the progress box, one frame per chunk rather than one per line",
  );
  assert.ok(
    !MAIN_SRC.includes("for (const line of parts) installLog(line)"),
    "the per-line frame loop is gone",
  );
});

test("a log line carries the local time it arrived, and a blank line stays blank", () => {
  const when = new Date(2026, 11, 26, 20, 39, 5);
  const out = src.stampLines(["[emrg] ===== step 1/8: git clone", "", "  "], when);
  assert.strictEqual(out[0], "2026-12-26 20:39:05 [emrg] ===== step 1/8: git clone");
  assert.strictEqual(out[1], "", "a blank line is the gap between steps, not a stamped line");
  assert.strictEqual(out[2], "  ", "whitespace-only lines are left alone too");
  assert.deepStrictEqual(src.stampLines([]), []);
});

test("the checkout is reused, and only a failed fetch falls back to a fresh clone", () => {
  // 宿主 2026-12-26：clone 一次 v0.4.51 花了 472 秒只传 6.95 MiB，而每次升级都删掉重克隆。
  const tag = "v0.4.51";
  const posix = src.sourceBuildScript({ tag, dir: "/tmp/d", log: "/tmp/d/build.log", platform: "darwin" }).text;
  const win = src.sourceBuildScript({ tag, dir: "C:\\t", platform: "win32" }).text;

  for (const [name, text] of [["posix", posix], ["windows", win]]) {
    const reuse = text.indexOf("fetch --progress --depth 1 --force origin");
    const clone = text.indexOf(`git clone --progress --depth 1 --branch '${tag}'`);
    assert.ok(reuse > 0, `${name}: the step fetches the tag into the existing checkout`);
    assert.ok(clone > reuse, `${name}: the clone is the fallback branch, after the fetch attempt`);
    assert.ok(text.includes("src/.git") || text.includes("src\\.git"), `${name}: reuse is decided by a real git checkout`);
    assert.ok(
      text.includes(`+refs/tags/${tag}:refs/tags/${tag}`),
      `${name}: the fetch asks for the tag by name`,
    );
    assert.ok(/reusable checkout/.test(text), `${name}: the fallback says why it cloned`);
  }
  // 复用的检出不能放在 `emrg-upgrade-` 前缀下：cleanupOldUpgradeDirs() 会删掉所有该前缀目录。
  assert.ok(!path.basename(src.sourceCheckoutDir()).startsWith("emrg-upgrade-"));
  assert.ok(MAIN_SRC.includes('if (!name.startsWith("emrg-upgrade-")) continue;'));
  // 上一版的产物还在 dist 里，而产物是 glob 挑的第一个文件。
  assert.ok(posix.includes('rm -rf "$CHECKOUT/src/dist"'), "the stale artifact directory is cleared before building");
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
  const clone = at("git clone --progress --depth 1 --branch 'v0.4.37'");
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
  const clone = at("git clone --progress --depth 1 --branch 'v0.4.37'");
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
  assert.match(text, /EMRG_NEEDS_TOOL=\$\{tool\}:/, "a missing tool is reported by its name");
  assert.match(text, /foreach \(\$tool in @\('git','uv','node','npm'\)\)/, "the four build tools are checked");
  // 宿主 2026-12-29 17:54:53 的失败现场：`"$tool:"` 是 scope 限定名的写法，PowerShell 解析期就报
  // InvalidVariableReferenceWithDrive，脚本一行都没执行。所以生成文本里每一个 `$name:` 都必须
  // 是真正的 scope（`${tool}:` 这种带花括号的变量不算在内），否则这份脚本根本跑不起来。
  const powershellScopes = new Set([
    "env", "script", "global", "local", "private", "variable", "function", "using", "workflow",
  ]);
  const badScopes = [...text.matchAll(/\$(\w+):/g)]
    .filter((m) => !powershellScopes.has(m[1].toLowerCase()))
    .map((m) => m[0]);
  assert.deepStrictEqual(badScopes, [], "every `$name:` in the generated script names a PowerShell scope");
  assert.ok(text.includes("'C:\\Users\\me\\AppData\\Local\\Temp\\emrg-upgrade-v0.4.37'"), "the build directory is interpolated as a PowerShell literal");
});

test("a fresh clone is never asked to fall back to a 2014 source package", () => {
  // 宿主 2026-12-26 的失败现场：pip 把 jinja2 一路退回 2.7.3-2.6 的 sdist，其 setup.py
  // 还写着 `from setuptools import Feature` ⇒ `Failed to build 'jinja2'`。两平台都要
  // 只接受 wheel，这样那次退版在这条路径上不可能发生。
  const root = path.join(__dirname, "..", "..", "..", "packaging");
  const sh = fs.readFileSync(path.join(root, "build-runtime.sh"), "utf-8");
  const ps1 = fs.readFileSync(path.join(root, "build-runtime.ps1"), "utf-8");
  assert.ok(sh.includes("--only-binary :all: --target"), "the posix runtime install accepts wheels only");
  assert.ok(ps1.includes("--only-binary :all: --target"), "and so does the Windows one");
  for (const [name, text] of [["sh", sh], ["ps1", ps1]]) {
    assert.ok(
      text.includes("rich httpx pyyaml jinja2 websockets"),
      `${name}: the five runtime packages are still the ones installed`,
    );
  }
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

test("every build step is numbered and timed, so the host can see which command is running", () => {
  // 宿主 2026-12-25：源码编译要跑好几分钟，界面上只有一句「正在编译」等于卡死。
  // 每一步都打一行 `[emrg] ===== step N/TOTAL: 命令`，跑完打一行耗时。
  const tag = "v0.4.47";
  const posix = src.sourceBuildScript({ tag, dir: "/tmp/d", log: "/tmp/d/build.log", platform: "darwin" }).text;
  const win = src.sourceBuildScript({ tag, dir: "C:\\t", platform: "win32" }).text;

  const total = Number((posix.match(/^TOTAL=(\d+)$/m) || [])[1]);
  assert.ok(total > 0, "the posix script declares its step count");
  assert.strictEqual([...posix.matchAll(/^step '/gm)].length, total, "every posix step is announced exactly once");
  assert.strictEqual([...posix.matchAll(/^done_step$/gm)].length, total, "and closed exactly once");

  const winTotal = Number((win.match(/^\$script:Total = (\d+)$/m) || [])[1]);
  assert.strictEqual(winTotal, total, "both platforms plan the same number of steps");
  assert.strictEqual([...win.matchAll(/^Step '/gm)].length, total, "every Windows step is announced exactly once");
  assert.strictEqual([...win.matchAll(/^DoneStep$/gm)].length, total, "and closed exactly once");

  // 步号行必须在它那一步的真实命令之前，命令本身照跑的那一条写，克隆带 --progress。
  const cloneAt = posix.indexOf("git clone --progress --depth 1 --branch 'v0.4.47'");
  const cloneStep = posix.indexOf("step 'git clone --progress --depth 1 --branch v0.4.47");
  assert.ok(cloneStep >= 0 && cloneStep < cloneAt, "the clone is announced before it runs, with --progress on");
  const winCloneAt = win.indexOf("git clone --progress --depth 1 --branch 'v0.4.47'");
  const winCloneStep = win.indexOf("Step 'git clone --progress --depth 1 --branch v0.4.47");
  assert.ok(winCloneStep >= 0 && winCloneStep < winCloneAt, "same on Windows");
  assert.ok(posix.includes('echo "[emrg] ===== step $STEP/$TOTAL: $1"'), "the line names the step and its command");
  assert.ok(
    win.includes('"[emrg] ===== step " + $script:Step + "/" + $script:Total + ": " + $text'),
    "the Windows line has the same shape",
  );
  assert.ok(posix.includes("done in $((SECONDS-T0))s"), "each step reports how long it took");
  assert.ok(win.includes('" done in " + $s + "s"'), "and so does Windows");
});
