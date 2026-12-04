"use strict";
/**
 * attachment-save.test.js — 附件落盘的两条路（宿主 2026-12-04T10:05:35：
 * 「不走base64, 也不要有上限」）。
 *
 * 错在哪：`main.js` 的 `emrg:saveFile` 按 base64 **字符数**写死了 28,000,000 的上限，
 * 换算成原文件是 21,000,000 字节。于是 21MB 以上的附件每次都只收到一句
 * `invalid file data`，界面上只剩「文件未插入：落盘失败」——宿主今天连试 5 次全中，
 * 日志里 11 次成功最大 18.8MB、21 次失败没有一次超过 21MB，分界线就是它自己。
 *
 * 为什么此前没有测试拦住：`main.js` 从不被单测执行（它 require electron 并在顶层建窗口），
 * 于是那个 handler 里的任何数字都量不到。判断因此搬到 `attachment-save.js`——它只 require
 * `crypto/fs/path`，本文件用真的临时目录真跑它，22MB 的文件就是那条回归线。
 *
 * 钉住的性质：
 *   1. 比旧上限大的文件按路径复制成功，字节数不变（回归：这条以前必红）；
 *   2. 同一个文件附两次得到同一个名字，第二次不再写盘（去重）；
 *   3. 文件名清洗同时是路径穿越的边界——目标是会话目录里的一个普通名字；
 *   4. 源文件不在磁盘上 → ENOENT（调用方据此说「文件已不在磁盘上」）；
 *   5. base64 那条兜底路与路径那条算出**同一个名字**：命名只有一份拼法；
 *   6. `main.js` 里不再有任何附件大小上限（拿字符数当边界的那个数字必须消失）。
 */

const { test } = require("node:test");
const assert = require("node:assert");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");

const { saveFromPath, saveFromBase64 } = require("../attachment-save");

const MAIN_JS = path.join(__dirname, "..", "main.js");

/** 旧上限换算成原文件字节：28,000,000 个 base64 字符 ≈ 21,000,000 字节。 */
const OLD_CAP_BYTES = 21_000_000;

/** 一个用完就删的临时根（真实磁盘，不是 mock）。 */
function tmpRoot(t) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "emrg-attachment-"));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  return dir;
}

test("a file bigger than the old 21MB cap is copied by path", (t) => {
  const root = tmpRoot(t);
  const src = path.join(root, "screen recording.mov");
  const bytes = OLD_CAP_BYTES + 1_000_000; // 22MB：旧上限之外，正是今天失败的那一档
  fs.writeFileSync(src, Buffer.alloc(bytes, 7));
  const dir = path.join(root, "files");

  const saved = saveFromPath({ src, dir, name: "screen recording.mov" });

  assert.strictEqual(saved.bytes, bytes, "返回的字节数必须是源文件的大小");
  assert.strictEqual(fs.statSync(saved.path).size, bytes, "落盘后的文件必须一样大——截断就是丢数据");
  assert.strictEqual(path.dirname(saved.path), dir, "目标必须在这个会话目录里");
  assert.deepStrictEqual(fs.readFileSync(saved.path).subarray(0, 4), Buffer.alloc(4, 7), "内容必须是源文件的字节");
  assert.strictEqual(saved.deduped, false, "第一次写盘不是去重");
});

test("the same file attached twice keeps one name and is not written twice", (t) => {
  const root = tmpRoot(t);
  const src = path.join(root, "notes.txt");
  fs.writeFileSync(src, "hello");
  const dir = path.join(root, "files");

  const first = saveFromPath({ src, dir, name: "notes.txt" });
  const second = saveFromPath({ src, dir, name: "notes.txt" });

  assert.strictEqual(second.path, first.path, "同一个文件两次必须得到同一个名字");
  assert.strictEqual(second.deduped, true, "第二次应当认出目标已存在，不再写盘");
  assert.deepStrictEqual(
    fs.readdirSync(dir),
    [path.basename(first.path)],
    "目录里只应该有一个文件：去重不是复制出第二个",
  );
});

test("a name carrying separators lands as a plain name inside the session dir", (t) => {
  const root = tmpRoot(t);
  const src = path.join(root, "payload");
  fs.writeFileSync(src, "x");
  const dir = path.join(root, "files");

  const saved = saveFromPath({ src, dir, name: "../../etc/passwd" });

  assert.strictEqual(path.dirname(saved.path), dir, "清洗后的名字不许把目标挪出会话目录");
  assert.ok(!path.basename(saved.path).includes("/"), "名字里不许留下分隔符");
  assert.ok(!path.basename(saved.path).includes("\\"), "名字里不许留下分隔符");
});

test("a source that is gone from disk answers ENOENT", (t) => {
  const root = tmpRoot(t);
  const dir = path.join(root, "files");

  assert.throws(
    () => saveFromPath({ src: path.join(root, "gone.mov"), dir, name: "gone.mov" }),
    (err) => err.code === "ENOENT",
    "源文件不在磁盘上必须是 ENOENT：调用方靠这个码说「文件已不在磁盘上」，而不是一句 invalid data",
  );
});

test("both routes name identical bytes the same", (t) => {
  const root = tmpRoot(t);
  const src = path.join(root, "same.csv");
  const body = "a,b\n1,2\n";
  fs.writeFileSync(src, body);
  const byPath = path.join(root, "by-path");
  const byData = path.join(root, "by-data");

  const a = saveFromPath({ src, dir: byPath, name: "same.csv" });
  const b = saveFromBase64({ data: Buffer.from(body).toString("base64"), dir: byData, name: "same.csv" });

  assert.strictEqual(path.basename(b.path), path.basename(a.path), "两条路算出同一个名字：命名只该有一份拼法");
  assert.strictEqual(b.bytes, a.bytes, "同一个文件的字节数必须一致");
});

test("main.js carries no attachment size cap any more", () => {
  const main = fs.readFileSync(MAIN_JS, "utf-8").replace(/\r\n/g, "\n");
  // 那个数字是 base64 字符数形式的 21MB 上限：它让 21MB 以上的附件全部失败。
  assert.ok(
    !/28_000_000/.test(main),
    "main.js 里仍留着 28_000_000 这个上限——21MB 以上的附件会继续被拒成 invalid file data",
  );
  // 上限不能换个名字回来：两个附件入口都不许再拿 data.length 当边界（名字长度、mime 长度除外）。
  const capChecks = main.match(/data\.length\s*>/g) || [];
  assert.deepStrictEqual(capChecks, [], "附件数据不许再有长度上限：文件大小不是拒绝的理由");
});
