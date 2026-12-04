"use strict";
/**
 * attachment-save.js — 附件落盘的那一半：文件名清洗、去重前缀、写盘。
 *
 * 两个入口共用这里，因为「同一个文件附两次得到同一个名字」是它们共同的承诺，而名字
 * 只该有一份拼法：
 *   1. `saveFromPath` —— 主线。拖拽/选择得到的是磁盘上的一个文件，主进程按路径复制，
 *      文件字节一个都不进 renderer 内存，也就没有大小上限（宿主 2026-12-04T10:05:35）。
 *   2. `saveFromBase64` —— 兜底。renderer 自己合成的 `File` 没有真实路径，只能把字节
 *      读成 base64 传来；这条路曾经按 base64 字符数写死 28,000,000（≈21MB 原文件）的
 *      上限，于是 21MB 以上的附件每次都只收到一句 `invalid file data`。现在没有上限。
 *
 * 这个文件被 `node:test` 真执行（`test/attachment-save.test.js`）：`main.js` 本体跑不起来
 * （它 require electron 并在顶层建窗口），所以判断住在这里，`main.js` 只做参数校验与接线。
 */

const crypto = require("crypto");
const fs = require("fs");
const path = require("path");

/** 摘要要过一遍整个文件，但内存只留这一块——30MB 的录屏与 3KB 的 txt 走同一条路。 */
const HASH_CHUNK = 1 << 20;

/**
 * 原文件名尽量保住（模型与宿主都靠它认文件），字符集与图片同名清洗，长度放宽到 80。
 * 清洗同时是路径穿越的边界：`/`、`\`、`..` 里的点被留下的只有 `._-`，分隔符一个不剩。
 */
function safeName(name, fallback) {
  const cleaned = String(name || "")
    .replace(/[^a-zA-Z0-9._-]/g, "_")
    .slice(0, 80)
    .replace(/[._]+$/, "");
  return cleaned || fallback;
}

/** 同字节 → 同文件名（与图片同一条去重性质）；摘要只能取打包运行时支持的（issue #2363）。 */
function hashFileSync(filePath) {
  const h = crypto.createHash("sha256");
  const fd = fs.openSync(filePath, "r");
  try {
    const buf = Buffer.allocUnsafe(HASH_CHUNK);
    let n;
    while ((n = fs.readSync(fd, buf, 0, HASH_CHUNK, null)) > 0) h.update(buf.subarray(0, n));
  } finally {
    fs.closeSync(fd);
  }
  return h.digest("hex");
}

/** `<stem>_<hash8>[.ext]`，落在 `dir` 下。 */
function targetPath(dir, name, hash) {
  const safe = safeName(name, "file");
  const dot = safe.lastIndexOf(".");
  const stem = dot > 0 ? safe.slice(0, dot) : safe;
  const ext = dot > 0 ? safe.slice(dot + 1) : "";
  const filename = ext ? `${stem}_${hash.slice(0, 8)}.${ext}` : `${stem}_${hash.slice(0, 8)}`;
  const finalPath = path.join(dir, filename);
  // 清洗已经去掉了所有分隔符；再确认一次目标就在 dir 里面——写错目录是唯一无法回滚的错。
  if (path.dirname(finalPath) !== dir) throw new Error("the file would land outside the session directory");
  return finalPath;
}

/**
 * 把一个磁盘上的文件复制进会话目录。
 * @returns {{path: string, bytes: number, deduped: boolean}}
 */
function saveFromPath({ src, dir, name }) {
  const st = fs.statSync(src); // 不存在的源让 ENOENT 抛给调用方：那与「文件已不在磁盘上」是同一件事
  if (!st.isFile()) throw new Error("not a regular file");
  const finalPath = targetPath(dir, name || path.basename(src), hashFileSync(src));
  fs.mkdirSync(dir, { recursive: true });
  const deduped = fs.existsSync(finalPath);
  if (!deduped) fs.copyFileSync(src, finalPath);
  return { path: finalPath, bytes: st.size, deduped };
}

/**
 * 从 base64 数据落盘——只在拿不到真实路径时用。
 * @returns {{path: string, bytes: number, deduped: boolean}}
 */
function saveFromBase64({ data, dir, name }) {
  if (typeof data !== "string" || !data) throw new Error("the file arrived with no data");
  const buf = Buffer.from(data, "base64");
  if (buf.length === 0) throw new Error("the file arrived empty (0 bytes)");
  const finalPath = targetPath(dir, name, crypto.createHash("sha256").update(buf).digest("hex"));
  fs.mkdirSync(dir, { recursive: true });
  const deduped = fs.existsSync(finalPath);
  if (!deduped) fs.writeFileSync(finalPath, buf);
  return { path: finalPath, bytes: buf.length, deduped };
}

module.exports = { safeName, hashFileSync, targetPath, saveFromPath, saveFromBase64 };
