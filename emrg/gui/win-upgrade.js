"use strict";
/**
 * win-upgrade.js — Windows 一键升级里不碰 Electron 的那一半：挑资产、校验摘要、给安装器参数。
 *
 * main.js 不能跑单测（它 require electron 并在顶层建窗口），所以这几条判断住在这里，
 * 由 test/win-upgrade.test.js 真执行；main.js 只做下载、校验、启动三件接线。
 */

const crypto = require("crypto");
const fs = require("fs");
const path = require("path");

/** 摘要要过一遍两百多兆的安装器，内存只留这一块。 */
const HASH_CHUNK = 1 << 20;

/** GitHub 的「按 tag 取一个 release」地址。 */
function releaseApiUrl(tag) {
  return `https://api.github.com/repos/argszero/emrg/releases/tags/${encodeURIComponent(tag)}`;
}

/**
 * GitHub 资产的 `digest` 字段形如 `sha256:<64 位 hex>`；别的算法或缺失一律 null。
 *
 * null 不是「没校验」，是「这份 release 没给 SHA-256」——调用方据此拒绝安装，
 * 因为本安装器没有 Authenticode 签名，下载的字节能不能信只剩这一道。
 */
function parseDigest(digest) {
  const m = /^sha256:([0-9a-f]{64})$/i.exec(String(digest || "").trim());
  return m ? m[1].toLowerCase() : null;
}

/**
 * 某个 release 里的 Windows x64 安装器，或 null。
 *
 * 先找名字与版本都对得上的那一个（`EMRG-<version>-windows-x64.exe`），找不到再退到
 * 同 release 里任意 `*-windows-x64.exe`；zip 和别的平台资产一律不看。
 */
function pickInstallerAsset(release, version) {
  const assets = Array.isArray(release && release.assets) ? release.assets : [];
  const named = (n) => n && typeof n.name === "string";
  const want = version ? `EMRG-${version}-windows-x64.exe` : "";
  const hit =
    (want && assets.find((a) => named(a) && a.name === want)) ||
    assets.find((a) => named(a) && /-windows-x64\.exe$/i.test(a.name));
  if (!hit) return null;
  return {
    name: hit.name,
    url: typeof hit.browser_download_url === "string" ? hit.browser_download_url : "",
    size: Number.isFinite(hit.size) ? hit.size : 0,
    sha256: parseDigest(hit.digest),
  };
}

/**
 * 安装器的命令行：全静默、不弹消息框、不重启，并留一份安装日志。
 *
 * 没有 `/SP-`：静默模式本来就不显示启动提示。`/LOG=` 给固定主机路径，安装失败时
 * 旧进程已经关掉，这份日志就是宿主唯一能回看的东西。
 */
function installerArgs(logPath) {
  const p = String(logPath);
  // Inno 文档写的是 /LOG="filename"：路径里有空白时必须带引号，否则安装器会把后
  // 半段当成下一个参数。没有空白就不加，保持命令行原样可读。
  const log = /\s/.test(p) ? `"${p}"` : p;
  return ["/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART", `/LOG=${log}`];
}

/** 下载落点：一个临时目录里，名字用 release 自己的资产名。 */
function installerPath(dir, name) {
  return path.join(dir, name);
}

/** 算一个文件的 SHA-256，流式，不把整个文件读进内存。 */
function sha256File(filePath) {
  return new Promise((resolve, reject) => {
    const h = crypto.createHash("sha256");
    const stream = fs.createReadStream(filePath, { highWaterMark: HASH_CHUNK });
    stream.on("data", (chunk) => h.update(chunk));
    stream.on("error", reject);
    stream.on("end", () => resolve(h.digest("hex")));
  });
}

/**
 * 某个 release 里的 macOS 安装包，或 null（宿主 2026-12-16）。
 *
 * 先找名字与版本都对得上的那一个（`EMRG-<version>-macos-arm64.pkg`），找不到再退到
 * 同 release 里任意 `*-macos-*.pkg`；Windows 的 exe、zip、别的平台资产一律不看。
 */
function pickMacPkgAsset(release, version) {
  const assets = Array.isArray(release && release.assets) ? release.assets : [];
  const named = (n) => n && typeof n.name === "string";
  const want = version ? `EMRG-${version}-macos-arm64.pkg` : "";
  const hit =
    (want && assets.find((a) => named(a) && a.name === want)) ||
    assets.find((a) => named(a) && /-macos-[A-Za-z0-9_]+\.pkg$/i.test(a.name));
  if (!hit) return null;
  return {
    name: hit.name,
    url: typeof hit.browser_download_url === "string" ? hit.browser_download_url : "",
    size: Number.isFinite(hit.size) ? hit.size : 0,
    sha256: parseDigest(hit.digest),
  };
}

module.exports = {
  HASH_CHUNK,
  releaseApiUrl,
  parseDigest,
  pickInstallerAsset,
  pickMacPkgAsset,
  installerArgs,
  installerPath,
  sha256File,
};
