"use strict";
/**
 * updater.test.js — the pure half of the host-driven update (host 2026-12-23).
 *
 * Two things can be wrong without anything throwing: picking the wrong asset out of a
 * release, and writing a script whose steps arrive in the wrong order. Both are asserted
 * here on the real module. The ordering one is the reason this file exists at all — a
 * script that replaces files before it ends the process holding them destroys the install
 * it was meant to move, and the download it reports would still read as verified.
 */
const { test } = require("node:test");
const assert = require("node:assert");

const up = require("../updater.js");

function asset(name, extra = {}) {
  return {
    name,
    browser_download_url: `https://example.test/${name}`,
    size: 10,
    digest: "sha256:" + "a".repeat(64),
    ...extra,
  };
}

function release(...assets) {
  return { tag_name: "v0.4.34", assets };
}

test("pickWindowsFilesAsset takes the payload zip, not the installer or the plain zip", () => {
  const rel = release(
    asset("EMRG-0.4.34-windows-x64.exe"),
    asset("EMRG-0.4.34-windows-x64.zip"),
    asset("EMRG-0.4.34-windows-x64-files.zip"),
    asset("EMRG-0.4.34-macos-arm64.pkg"),
  );
  const hit = up.pickWindowsFilesAsset(rel, "0.4.34");
  assert.strictEqual(hit.name, "EMRG-0.4.34-windows-x64-files.zip");
  assert.strictEqual(hit.sha256, "a".repeat(64), "the digest travels with the asset");

  // A release whose asset name drifted still resolves by suffix.
  const moved = up.pickWindowsFilesAsset(release(asset("EMRG-9.9.9-windows-x64-files.zip")), "0.4.34");
  assert.strictEqual(moved.name, "EMRG-9.9.9-windows-x64-files.zip");

  assert.strictEqual(up.pickWindowsFilesAsset(release(asset("EMRG-0.4.34-windows-x64.exe")), "0.4.34"), null);
  assert.strictEqual(up.pickWindowsFilesAsset({ assets: [] }, "0.4.34"), null);
  assert.strictEqual(up.pickWindowsFilesAsset({}, "0.4.34"), null);
});

test("pickLinuxAppImageAsset matches this machine's architecture only", () => {
  const rel = release(
    asset("EMRG-0.4.34-x86_64.AppImage"),
    asset("EMRG-0.4.34-aarch64.AppImage"),
    asset("EMRG-0.4.34-x86_64.AppImage.zsync"),
  );
  assert.strictEqual(up.pickLinuxAppImageAsset(rel, "0.4.34", "x64").name, "EMRG-0.4.34-x86_64.AppImage");
  assert.strictEqual(up.pickLinuxAppImageAsset(rel, "0.4.34", "arm64").name, "EMRG-0.4.34-aarch64.AppImage");
  assert.strictEqual(up.pickLinuxAppImageAsset(release(asset("EMRG-0.4.34-macos-arm64.pkg")), "0.4.34", "x64"), null);
});

test("pickUpdateAsset answers each platform with its own asset, and refuses an unknown one", () => {
  const rel = release(
    asset("EMRG-0.4.34-windows-x64-files.zip"),
    asset("EMRG-0.4.34-macos-arm64.pkg"),
    asset("EMRG-0.4.34-x86_64.AppImage"),
  );
  assert.strictEqual(up.pickUpdateAsset(rel, "0.4.34", "win32", "x64").name, "EMRG-0.4.34-windows-x64-files.zip");
  assert.strictEqual(up.pickUpdateAsset(rel, "0.4.34", "darwin", "arm64").name, "EMRG-0.4.34-macos-arm64.pkg");
  assert.strictEqual(up.pickUpdateAsset(rel, "0.4.34", "linux", "x64").name, "EMRG-0.4.34-x86_64.AppImage");
  assert.strictEqual(up.pickUpdateAsset(rel, "0.4.34", "freebsd", "x64"), null);
});

test("the Windows script stops the tree, unpacks, and only then starts the GUI", () => {
  const plan = up.applyUpdateScript({
    platform: "win32",
    install: "C:\\Users\\John Doe\\.emrg\\global\\install",
    file: "C:\\Temp\\emrg-upgrade-v0.4.34\\EMRG-0.4.34-windows-x64-files.zip",
    pid: 4321,
    tmp: "C:\\Temp\\emrg-upgrade-v0.4.34",
    log: "C:\\Temp\\emrg-upgrade-v0.4.34\\install.log",
    appImage: "",
    home: "C:\\Users\\John Doe",
  });
  assert.strictEqual(plan.name, "emrg-apply-update.cmd");
  const text = plan.text;
  const stop = text.indexOf("stop_all.py\" --tree 4321");
  const unpack = text.indexOf("Expand-Archive");
  const start = text.indexOf("start \"\" \"%INSTALL%\\emrg-gui\\EMRG\\EMRG.exe\"");
  assert.ok(stop > -1, "the script hands the GUI's pid to the tree stop");
  assert.ok(unpack > -1, "the payload zip is unpacked into the install tree");
  assert.ok(start > -1, "the GUI is started again");
  assert.ok(stop < unpack && unpack < start, `order: stop(${stop}) < unpack(${unpack}) < start(${start})`);
  assert.ok(text.indexOf("timeout /t 1") > -1, "the app gets a moment to exit before anything is touched");
  assert.ok(text.indexOf("timeout /t 1") < stop);
});

test("the macOS script installs the pkg into the home domain and reopens the app", () => {
  const plan = up.applyUpdateScript({
    platform: "darwin",
    install: "/Users/me/.emrg/global/install",
    file: "/tmp/emrg-upgrade-v0.4.34/EMRG-0.4.34-macos-arm64.pkg",
    pid: 4321,
    tmp: "/tmp/emrg-upgrade-v0.4.34",
    log: "/tmp/emrg-upgrade-v0.4.34/install.log",
    appImage: "",
    home: "/Users/me",
  });
  assert.strictEqual(plan.name, "emrg-apply-update.sh");
  const text = plan.text;
  assert.ok(text.startsWith("#!/bin/bash"), "the file is run by bash, so it names bash");
  const stop = text.indexOf("--tree 4321");
  const install = text.indexOf("/usr/sbin/installer -pkg");
  const open = text.indexOf("open -a");
  assert.ok(stop > -1 && install > stop && open > install, "stop, install, reopen");
  assert.ok(text.includes("-target CurrentUserHomeDirectory"), "no elevation: the user's own home");
  assert.ok(text.includes("'/Users/me/Applications/EMRG.app'"));
  assert.ok(!/sudo/.test(text), "the update never asks for a password it cannot show");
});

test("the Linux script replaces the running AppImage and refreshes the install tree", () => {
  const plan = up.applyUpdateScript({
    platform: "linux",
    install: "/home/me/.emrg/global/install",
    file: "/tmp/emrg-upgrade-v0.4.34/EMRG-0.4.34-x86_64.AppImage",
    pid: 4321,
    tmp: "/tmp/emrg-upgrade-v0.4.34",
    log: "/tmp/emrg-upgrade-v0.4.34/install.log",
    appImage: "/home/me/Apps/EMRG-0.4.34-x86_64.AppImage",
    home: "/home/me",
  });
  const text = plan.text;
  const stop = text.indexOf("--tree 4321");
  const swap = text.indexOf("mv -f");
  const extract = text.indexOf("--appimage-extract");
  const relaunch = text.lastIndexOf("'/home/me/Apps/EMRG-0.4.34-x86_64.AppImage'");
  assert.ok(stop > -1 && stop < swap, "the tree dies before the file it runs from moves");
  assert.ok(swap < extract && extract < relaunch, "replace, refresh the runtime, start again");
  assert.ok(text.indexOf("chmod +x") > swap, "the replaced image stays executable");
});

test("shq survives a space and a quote; cmdq doubles the quote it cannot escape", () => {
  assert.strictEqual(up.shq("/tmp/a b/x.pkg"), "'/tmp/a b/x.pkg'");
  assert.strictEqual(up.shq("it's"), "'it'\\''s'");
  assert.strictEqual(up.cmdq('C:\\Temp\\a b\\x.zip'), '"C:\\Temp\\a b\\x.zip"');
  assert.strictEqual(up.shq("a'b"), "'a'\\''b'");
  // A path carrying a metacharacter is quoted, an empty one is not turned into '' by accident.
  assert.ok(up.looksUnsafe("a&b"));
  assert.ok(!up.looksUnsafe("/plain/path-1.2/file.pkg"));
});

test("applySpawn starts the script detached, through cmd on Windows and bash elsewhere", () => {
  const win = up.applySpawn("win32", "C:\\Temp\\emrg-apply-update.cmd");
  assert.strictEqual(win.command, "cmd.exe");
  assert.deepStrictEqual(win.args, ["/d", "/c", "C:\\Temp\\emrg-apply-update.cmd"]);
  assert.deepStrictEqual(win.options, { windowsHide: true });

  const mac = up.applySpawn("darwin", "/tmp/emrg-apply-update.sh");
  assert.strictEqual(mac.command, "/bin/bash");
  assert.deepStrictEqual(mac.args, ["/tmp/emrg-apply-update.sh"]);
  assert.deepStrictEqual(mac.options, {});
});
