"use strict";
/**
 * win-upgrade.test.js — Windows 一键升级的纯判断（宿主 2026-12-15）。
 *
 * main.js 不能跑单测（顶层 require electron），所以资产挑选、摘要解析、安装器参数与
 * 流式 SHA-256 都住在 win-upgrade.js 里被这里真执行；main.js 只做下载、校验、启动
 * 三件接线，本文件顺带静态钉住那几处接线不被悄悄删掉。
 */

const { test } = require("node:test");
const assert = require("node:assert");
const crypto = require("node:crypto");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");

const {
  releaseApiUrl,
  parseDigest,
  pickInstallerAsset,
  pickMacPkgAsset,
  installerArgs,
  installerPath,
  sha256File,
} = require("../win-upgrade");

test("releaseApiUrl encodes the tag and points at the repository releases", () => {
  assert.strictEqual(
    releaseApiUrl("v0.3.121"),
    "https://api.github.com/repos/argszero/emrg/releases/tags/v0.3.121",
  );
  assert.match(releaseApiUrl("v1.0/../x"), /%2F/);
});

test("parseDigest accepts only a sha256 digest and lowercases it", () => {
  const hex = "A".repeat(64);
  assert.strictEqual(parseDigest(`sha256:${hex}`), "a".repeat(64));
  assert.strictEqual(parseDigest("  sha256:" + "b".repeat(64) + " "), "b".repeat(64));
  assert.strictEqual(parseDigest(""), null);
  assert.strictEqual(parseDigest(undefined), null);
  assert.strictEqual(parseDigest("sha512:" + "a".repeat(64)), null);
  assert.strictEqual(parseDigest("sha256:" + "a".repeat(63)), null);
});

test("pickInstallerAsset prefers the asset named for the version, else any windows-x64 exe", () => {
  const digest = "sha256:" + "c".repeat(64);
  const release = {
    assets: [
      { name: "EMRG-0.3.121-macos-arm64.zip", browser_download_url: "https://x/b.zip", size: 1, digest },
      { name: "EMRG-0.3.121-windows-x64.exe", browser_download_url: "https://x/a.exe", size: 123, digest },
    ],
  };
  const hit = pickInstallerAsset(release, "0.3.121");
  assert.deepStrictEqual(hit, {
    name: "EMRG-0.3.121-windows-x64.exe",
    url: "https://x/a.exe",
    size: 123,
    sha256: "c".repeat(64),
  });
  // 版本名是优先项而不是硬条件：资产改名后仍取 windows-x64 的 exe，而不是让提示
  // 指向一个装不上的资产。
  const moved = pickInstallerAsset(release, "9.9.9");
  assert.strictEqual(moved.name, "EMRG-0.3.121-windows-x64.exe");
  assert.strictEqual(pickInstallerAsset({ assets: [] }, "0.3.121"), null);
  assert.strictEqual(pickInstallerAsset({}, "0.3.121"), null);
  // 没给 SHA-256 的 release 仍取到资产，但 sha256 是 null：调用方据此拒绝安装，
  // 不把「没有摘要」当成「不用校验」。
  const undigested = pickInstallerAsset(
    { assets: [{ name: "EMRG-1-windows-x64.exe", browser_download_url: "u" }] },
    "1",
  );
  assert.strictEqual(undigested.sha256, null);
  assert.strictEqual(undigested.size, 0);
});

test("pickMacPkgAsset picks the version's macos pkg and refuses another platform's asset", () => {
  const digest = "sha256:" + "d".repeat(64);
  const release = {
    assets: [
      { name: "EMRG-0.4.0-windows-x64.exe", browser_download_url: "https://x/a.exe", size: 1, digest },
      { name: "EMRG-0.4.0-macos-arm64.pkg", browser_download_url: "https://x/a.pkg", size: 9, digest },
    ],
  };
  assert.deepStrictEqual(pickMacPkgAsset(release, "0.4.0"), {
    name: "EMRG-0.4.0-macos-arm64.pkg",
    url: "https://x/a.pkg",
    size: 9,
    sha256: "d".repeat(64),
  });
  // No pkg at all: null, not the Windows installer — a mac install must never run an exe.
  assert.strictEqual(pickMacPkgAsset({ assets: [release.assets[0]] }, "0.4.0"), null);
});

test("installerArgs is a silent, no-restart install with a log file", () => {
  const args = installerArgs("C:\\Temp\\emrg-upgrade\\install.log");
  assert.ok(args.includes("/VERYSILENT"));
  assert.ok(args.includes("/SUPPRESSMSGBOXES"));
  assert.ok(args.includes("/NORESTART"));
  assert.ok(args.includes("/LOG=C:\\Temp\\emrg-upgrade\\install.log"));
  // Inno 文档写的是 /LOG="filename"：带空白的路径要加引号。
  const quoted = installerArgs("C:\\Users\\John Doe\\Temp\\install.log");
  assert.ok(quoted.includes('/LOG="C:\\Users\\John Doe\\Temp\\install.log"'));
});

test("installerPath joins the asset name under the temp dir", () => {
  assert.strictEqual(
    installerPath("C:\\Temp\\emrg-upgrade", "EMRG-0.3.121-windows-x64.exe"),
    path.join("C:\\Temp\\emrg-upgrade", "EMRG-0.3.121-windows-x64.exe"),
  );
});

test("sha256File streams the real hash of a file", async () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "win-upgrade-test-"));
  try {
    const file = path.join(dir, "installer.exe");
    const bytes = crypto.randomBytes(3 * (1 << 20) + 17);
    fs.writeFileSync(file, bytes);
    const expected = crypto.createHash("sha256").update(bytes).digest("hex");
    assert.strictEqual(await sha256File(file), expected);
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test("main.js wires the update channels to the pure modules (host 2026-12-23: download, then apply)", () => {
  const main = fs.readFileSync(path.join(__dirname, "..", "main.js"), "utf8");
  assert.match(main, /require\("\.\/win-upgrade"\)/);
  assert.match(main, /require\("\.\/updater"\)/);
  assert.match(main, /ipcMain\.handle\("emrg:installUpdate"/);
  assert.match(main, /ipcMain\.handle\("emrg:applyUpdate"/);
  assert.match(main, /pickUpdateAsset\(/);
  assert.match(main, /applyUpdateScript\(/);
  assert.match(main, /applySpawn\(/);
  assert.match(main, /sha256File\(/);
  assert.match(main, /sendToRenderer\("update_available"/);
  // 旧的「下载完立刻 call 安装器」那条路没有了：两个入口都没了。
  assert.doesNotMatch(main, /ipcMain\.handle\("emrg:startWinUpgrade"/);
  assert.doesNotMatch(main, /\.\/usr\/sbin\/installer/);
});
