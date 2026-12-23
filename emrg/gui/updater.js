"use strict";
/**
 * updater.js — the pure half of the host-driven update (host 2026-12-23).
 *
 * `main.js` cannot run under the unit tests (it requires electron and opens a window at
 * require time), so every decision that can be wrong on its own lives here and is really
 * executed by `test/updater.test.js`: which asset a platform installs from, and the text
 * of the script that finishes the job after the app has exited.
 *
 * The flow is one shape on all three platforms: download and verify first (`main.js`), then
 * hand over to a detached script that (1) ends the EMRG process tree, (2) puts the new
 * files in place, (3) starts the GUI again. An ordering test lives in the test file, because
 * a script whose steps arrive in the wrong order destroys the install it was meant to move.
 */

const { parseDigest } = require("./win-upgrade.js");

/** A release asset as the script needs it: name, download link, size, SHA-256. */
function assetOf(hit) {
  if (!hit) return null;
  return {
    name: hit.name,
    url: typeof hit.browser_download_url === "string" ? hit.browser_download_url : "",
    size: Number.isFinite(hit.size) ? hit.size : 0,
    sha256: parseDigest(hit.digest),
  };
}

/** Every asset of a release, whatever the release object came back as. */
function assetsOf(release) {
  return Array.isArray(release && release.assets) ? release.assets : [];
}

/**
 * The Windows payload archive: the install tree, not the installer.
 *
 * The installer (`EMRG-<version>-windows-x64.exe`) asks a host to click through Inno and
 * gave the update a second code path to keep right. The zip beside it holds the same tree
 * the installer would lay down, so the update can unpack it into place and start the GUI.
 */
function pickWindowsFilesAsset(release, version) {
  const assets = assetsOf(release);
  const named = (n) => n && typeof n.name === "string";
  const want = version ? `EMRG-${version}-windows-x64-files.zip` : "";
  const hit =
    (want && assets.find((a) => named(a) && a.name === want)) ||
    assets.find((a) => named(a) && /-windows-x64-files\.zip$/i.test(a.name));
  return assetOf(hit);
}

/** The macOS installer package (`EMRG-<version>-macos-arm64.pkg`). */
function pickMacPkgAsset(release, version) {
  const assets = assetsOf(release);
  const named = (n) => n && typeof n.name === "string";
  const want = version ? `EMRG-${version}-macos-arm64.pkg` : "";
  const hit =
    (want && assets.find((a) => named(a) && a.name === want)) ||
    assets.find((a) => named(a) && /-macos-[A-Za-z0-9_]+\.pkg$/i.test(a.name));
  return assetOf(hit);
}

/**
 * The Linux AppImage for this machine's architecture.
 *
 * The AppImage is both the app and the installer: the file a host runs is the file that
 * gets replaced, and the runtime inside it is what the install tree is refreshed from.
 */
function pickLinuxAppImageAsset(release, version, arch) {
  const assets = assetsOf(release);
  const named = (n) => n && typeof n.name === "string";
  const wantArch = arch === "arm64" || arch === "aarch64" ? "aarch64" : "x86_64";
  const want = version ? `EMRG-${version}-${wantArch}.AppImage` : "";
  const hit =
    (want && assets.find((a) => named(a) && a.name === want)) ||
    assets.find((a) => named(a) && new RegExp(`-${wantArch}\\.AppImage$`, "i").test(a.name));
  return assetOf(hit);
}

/** The asset this platform installs from, or null when the release carries none. */
function pickUpdateAsset(release, version, platform, arch) {
  if (platform === "win32") return pickWindowsFilesAsset(release, version);
  if (platform === "darwin") return pickMacPkgAsset(release, version);
  if (platform === "linux") return pickLinuxAppImageAsset(release, version, arch);
  return null;
}

/** Quote one argument for a POSIX shell, single-quoted, so a path with spaces survives. */
function shq(s) {
  return "'" + String(s).split("'").join("'\\''") + "'";
}

/** Quote one argument for a Windows batch file (the whole value inside double quotes). */
function cmdq(s) {
  return '"' + String(s).replace(/"/g, '""') + '"';
}

/** Pipe a line into `cmdq`/`shq` only when it can carry a shell metacharacter. */
function looksUnsafe(s) {
  return /[&|<>^%!$`"']/.test(String(s));
}

/**
 * The script that ends EMRG, installs the downloaded update and starts the GUI again.
 *
 * `install` is the directory the running install lives in (`~/.emrg/global/install`),
 * `file` is the verified download, `pid` is the GUI that is about to exit, and `tmp` is
 * where the Linux leg unpacks. Every path is interpolated only after the platform's own
 * quoting helper, because the install path on Windows carries the user's name.
 *
 * @returns {{name: string, text: string}} the file to write and what goes in it
 */
function applyUpdateScript({ platform, install, file, pid, tmp, log, appImage, home }) {
  const wait = platform === "win32"
    ? "timeout /t 1 /nobreak > nul"
    : "sleep 1";
  if (platform === "win32") {
    const lines = [
      "@echo off",
      "setlocal",
      `set "INSTALL=${install}"`,
      `set "LOG=${log}"`,
      `echo [emrg] update started >> "%LOG%" 2>&1`,
      wait,
      // The tree first: the GUI is this script's grandparent, so the update script itself
      // sits inside the tree — stop_all excludes its own ancestor chain and kills the rest.
      `"%INSTALL%\\bin\\python.exe" "%INSTALL%\\bin\\stop_all.py" --tree ${pid} >> "%LOG%" 2>&1`,
      `powershell -NoProfile -ExecutionPolicy Bypass -Command "Expand-Archive -LiteralPath ${cmdq(file).replace(/"/g, "'")} -DestinationPath ${cmdq(install).replace(/"/g, "'")} -Force" >> "%LOG%" 2>&1`,
      `start "" "%INSTALL%\\emrg-gui\\EMRG\\EMRG.exe"`,
    ];
    return { name: "emrg-apply-update.cmd", text: lines.join("\r\n") + "\r\n" };
  }

  const stop = `${shq(install + "/bin/python")} ${shq(install + "/bin/stop_all.py")} --tree ${pid}`;
  const head = [
    "#!/bin/bash",
    `exec >> ${shq(log)} 2>&1`,
    "echo '[emrg] update started'",
    wait,
    stop,
  ];
  if (platform === "darwin") {
    // The pkg is a currentUserHome package: its payload lands in the install tree and its
    // postinstall copies EMRG.app into ~/Applications. No elevation, so nothing here asks
    // the host for a password the app cannot show.
    const lines = head.concat([
      `/usr/sbin/installer -pkg ${shq(file)} -target CurrentUserHomeDirectory`,
      `open -a ${shq((home || "") + "/Applications/EMRG.app")}`,
    ]);
    return { name: "emrg-apply-update.sh", text: lines.join("\n") + "\n" };
  }

  // Linux: the AppImage the host ran is the file that gets replaced, and the runtime
  // inside it is what the install tree is refreshed from. `mv` on the same filesystem is
  // one rename, so a half-copied image is never what the host's launcher points at.
  const lines = head.concat([
    `${shq("cp")} -f ${shq(file)} ${shq(file + ".new")}`,
    `mv -f ${shq(file + ".new")} ${shq(appImage)}`,
    `chmod +x ${shq(appImage)}`,
    `rm -rf ${shq(tmp + "/squashfs-root")}`,
    `mkdir -p ${shq(tmp)}`,
    `cd ${shq(tmp)} && ${shq(appImage)} --appimage-extract > /dev/null 2>&1`,
    `cp -Rf ${shq(tmp + "/squashfs-root/resources/runtime/.")} ${shq(install + "/")}`,
    shq(appImage),
  ]);
  return { name: "emrg-apply-update.sh", text: lines.join("\n") + "\n" };
}

/** How to start the script detached, so it outlives the app that wrote it. */
function applySpawn(platform, scriptPath) {
  if (platform === "win32") {
    return { command: "cmd.exe", args: ["/d", "/c", scriptPath], options: { windowsHide: true } };
  }
  return { command: "/bin/bash", args: [scriptPath], options: {} };
}

module.exports = {
  pickWindowsFilesAsset,
  pickMacPkgAsset,
  pickLinuxAppImageAsset,
  pickUpdateAsset,
  applyUpdateScript,
  applySpawn,
  shq,
  cmdq,
  looksUnsafe,
};
