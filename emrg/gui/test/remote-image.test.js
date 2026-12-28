"use strict";
/**
 * remote-image.test.js — 远程会话里的图片（宿主 2026-12-15「打开 remote session 后无法粘贴
 * 图片」）。
 *
 * 错在哪：`emrg:saveImage` 用会话的 cwd 在本机拼 `<cwd>/.emrg/sessions/<sid>/images`，而远程
 * 会话的 cwd 是另一台机器的路径——GUI 日志里的原始行就是
 *   `mkdir 'C:\Users\Administrator\...\.emrg\sessions\remote|.../images'` → ENOENT，
 * 图片没落盘，界面退回 `[📷 image]`。
 *
 * `main.js` 不被单测执行（require electron、顶层建窗口），所以判断住在 `remote-image.js`：
 * 本文件拿真临时目录、假 `sendCommand` 跑它，钉住四条：
 *   1. 粘贴的图发给会话所在那台 daemon（`save_image`），本机只写一份缓存副本，返回的是副本路径；
 *   2. 界面递回来的副本路径被换回记录里该写的那条（远程路径），且本地会话一个字不改；
 *   3. 历史消息里的远程路径换成副本路径，取回的字节真的落盘，第二次不再取；
 *   4. 取不回来的那条原样留下，历史其余部分照常返回。
 */

const { test } = require("node:test");
const assert = require("node:assert");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");

const {
  isRemoteSessionId,
  cachedPathFor,
  extensionFor,
  createRemoteImages,
} = require("../remote-image");

const REMOTE_SID = "remote|bbaf5ee7|s_261214_0924_a21a1c72";
const LOCAL_SID = "s_261214_0924_a21a1c72";
const REMOTE_PATH = "C:\\Users\\Administrator\\.emrg\\sessions\\s_261214_0924_a21a1c72\\images\\shot_ab12cd34.png";

function tmpRoot(t) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "emrg-remote-image-"));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  return dir;
}

test("isRemoteSessionId：只有 remote| 前缀的会话 id 是远程会话", () => {
  assert.equal(isRemoteSessionId(REMOTE_SID), true);
  assert.equal(isRemoteSessionId(LOCAL_SID), false);
  assert.equal(isRemoteSessionId(""), false);
  assert.equal(isRemoteSessionId(undefined), false);
});

test("cachedPathFor：同一条远程路径永远同一个本机文件，后缀取自远程名字", () => {
  const root = path.join(os.tmpdir(), "emrg-cache");
  const a = cachedPathFor(root, REMOTE_PATH);
  assert.equal(a, cachedPathFor(root, REMOTE_PATH));
  assert.equal(path.dirname(a), root);
  // 远程路径是 Windows 写法，后缀仍然取到最后一段的 .png
  assert.equal(extensionFor(REMOTE_PATH), "png");
  assert.equal(path.extname(a), ".png");
  assert.equal(extensionFor("/tmp/a.JPEG"), "jpeg");
  assert.equal(extensionFor("/tmp/noext"), "png");
  // 换一条路径就是另一个文件
  assert.notEqual(cachedPathFor(root, REMOTE_PATH), cachedPathFor(root, REMOTE_PATH + "x"));
});

test("save：字节发给那台 daemon，本机写一份副本，返回副本路径并记得记录该写哪条", async (t) => {
  const cacheRoot = tmpRoot(t);
  const bridge = createRemoteImages({ cacheRoot });
  const bytes = Buffer.from([0x89, 0x50, 0x4e, 0x47, 1, 2, 3]);
  const calls = [];
  const sendCommand = async (type, body) => {
    calls.push({ type, body });
    assert.equal(type, "save_image");
    assert.equal(body.session_id, REMOTE_SID);
    assert.equal(body.label, "shot");
    return { type: "image_saved", path: REMOTE_PATH, mime: "image/png" };
  };

  const saved = await bridge.save({
    sessionId: REMOTE_SID,
    data: bytes.toString("base64"),
    label: "shot",
    mime: "image/png",
    sendCommand,
  });

  assert.equal(calls.length, 1);
  // 返回的是本机副本的路径，不是那台机器的路径
  assert.equal(saved.path, cachedPathFor(cacheRoot, REMOTE_PATH));
  assert.notEqual(saved.path, REMOTE_PATH);
  assert.equal(saved.mime, "image/png");
  // id 是那台机器上文件名的 stem：占位符带上它才指得回那台机器 images/ 下那份文件
  assert.equal(saved.id, "shot_ab12cd34");
  // 副本真的写了，字节与粘贴的那份一致
  assert.deepEqual(fs.readFileSync(saved.path), bytes);
  // 界面把它递回来时，记录里写的是那台机器的路径
  assert.equal(bridge.recordPathFor(saved.path), REMOTE_PATH);
  // 没见过的路径原样返回（本地会话一个字节都不动）
  assert.equal(bridge.recordPathFor("/Users/me/local.png"), "/Users/me/local.png");
});

test("save：那台 daemon 拒了，错误带着它说的原因抛给调用方", async (t) => {
  const cacheRoot = tmpRoot(t);
  const bridge = createRemoteImages({ cacheRoot });
  const sendCommand = async () => ({ type: "image_saved", error: "session not found" });
  await assert.rejects(
    bridge.save({ sessionId: REMOTE_SID, data: "AAA", label: "x", mime: "image/png", sendCommand }),
    /session not found/,
  );
  // 拒绝时没有留下缓存文件
  assert.equal(fs.existsSync(cachedPathFor(cacheRoot, REMOTE_PATH)), false);
});

test("localize：远程历史里的图片路径换成副本路径，字节落盘，第二次不再取", async (t) => {
  const cacheRoot = tmpRoot(t);
  const bridge = createRemoteImages({ cacheRoot });
  const bytes = Buffer.from([1, 2, 3, 4]);
  let reads = 0;
  const sendCommand = async (type, body) => {
    assert.equal(type, "read_image");
    assert.equal(body.session_id, REMOTE_SID);
    assert.equal(body.path, REMOTE_PATH);
    reads += 1;
    return { type: "image_content", path: REMOTE_PATH, mime: "image/png", data: bytes.toString("base64") };
  };
  const messages = [
    { record_index: 0, kind: "message", role: "user", content: "[📷 shot]", images: [{ path: REMOTE_PATH, label: "[📷 shot]" }] },
    { record_index: 1, kind: "message", role: "assistant", content: "ok" },
  ];

  const out = await bridge.localize({ sessionId: REMOTE_SID, messages, sendCommand });
  assert.equal(reads, 1);
  const local = cachedPathFor(cacheRoot, REMOTE_PATH);
  assert.equal(out[0].images[0].path, local);
  assert.equal(out[0].images[0].label, "[📷 shot]");
  assert.equal(out[1].content, "ok");
  assert.deepEqual(fs.readFileSync(local), bytes);
  // 记录里的那条原样没被改坏（调用方拿的是新对象）
  assert.equal(messages[0].images[0].path, REMOTE_PATH);
  // 记录->显示的反向映射也记下了
  assert.equal(bridge.recordPathFor(local), REMOTE_PATH);

  // 再来一次：缓存已在，一条 read_image 都不发
  await bridge.localize({ sessionId: REMOTE_SID, messages, sendCommand });
  assert.equal(reads, 1);
});

test("localize：本地会话、或没有图片的消息，一个字都不动也不发命令", async (t) => {
  const cacheRoot = tmpRoot(t);
  const bridge = createRemoteImages({ cacheRoot });
  const sendCommand = async () => {
    throw new Error("should not be called");
  };
  const messages = [{ record_index: 0, images: [{ path: REMOTE_PATH, label: "x" }] }];
  const local = await bridge.localize({ sessionId: LOCAL_SID, messages, sendCommand });
  assert.equal(local, messages);
  assert.equal(local[0].images[0].path, REMOTE_PATH);

  const none = await bridge.localize({ sessionId: REMOTE_SID, messages: null, sendCommand });
  assert.equal(none, null);
});

test("localize：两条消息引用同一张图，只向那台机器取一次", async (t) => {
  const cacheRoot = tmpRoot(t);
  const bridge = createRemoteImages({ cacheRoot });
  const bytes = Buffer.from([9, 8, 7]);
  let reads = 0;
  const sendCommand = async () => {
    reads += 1;
    return { type: "image_content", path: REMOTE_PATH, mime: "image/png", data: bytes.toString("base64") };
  };
  const messages = [
    { record_index: 0, images: [{ path: REMOTE_PATH, label: "[📷 a]" }] },
    { record_index: 1, images: [{ path: REMOTE_PATH, label: "[📷 a]" }] },
  ];
  const out = await bridge.localize({ sessionId: REMOTE_SID, messages, sendCommand });
  assert.equal(reads, 1);
  const local = cachedPathFor(cacheRoot, REMOTE_PATH);
  assert.equal(out[0].images[0].path, local);
  assert.equal(out[1].images[0].path, local);
});

test("localize：取不回来的那张原样留下，其余历史照常返回", async (t) => {
  const cacheRoot = tmpRoot(t);
  const warnings = [];
  const bridge = createRemoteImages({ cacheRoot, logger: { warn: (line) => warnings.push(line) } });
  const sendCommand = async () => ({ type: "image_content", error: "the file is gone" });
  const messages = [
    { record_index: 0, images: [{ path: REMOTE_PATH, label: "[📷 shot]" }], content: "[📷 shot]" },
  ];
  const out = await bridge.localize({ sessionId: REMOTE_SID, messages, sendCommand });
  assert.equal(out[0].images[0].path, REMOTE_PATH);
  assert.equal(out[0].content, "[📷 shot]");
  assert.equal(warnings.length, 1);
  assert.match(warnings[0], /the file is gone/);
  // 失败不留半个缓存文件
  assert.equal(fs.existsSync(cachedPathFor(cacheRoot, REMOTE_PATH)), false);
});

// ── 4b. 正文里嵌的图（宿主 2026-12-17） ───────────────────────────────────────
//
// agent 画完一张图会把路径写进答复正文：`![…](/…/sessions/<sid>/tmp/out.png)`。渲染层把
// 根绝对路径改成 `file:///…` 去加载，而那个文件在那台机器上 —— 屏幕上就是一张带 alt 的破图。

test("localize：正文里 Markdown 写的远程图片换成副本路径", async (t) => {
  const cacheRoot = tmpRoot(t);
  const bridge = createRemoteImages({ cacheRoot });
  const bytes = Buffer.from([5, 6, 7]);
  const asked = [];
  const sendCommand = async (type, body) => {
    asked.push(body.path);
    return { type: "image_content", path: body.path, mime: "image/png", data: bytes.toString("base64") };
  };
  const content = "画好了：\n\n![理想模型](/remote/sessions/s1/tmp/gexp/R3.png)\n\n说明。";
  const messages = [{ record_index: 0, role: "assistant", content }];

  const out = await bridge.localize({ sessionId: REMOTE_SID, messages, sendCommand });

  const local = cachedPathFor(cacheRoot, "/remote/sessions/s1/tmp/gexp/R3.png");
  assert.equal(asked.length, 1);
  assert.equal(out[0].content, `画好了：\n\n![理想模型](${local})\n\n说明。`);
  assert.deepEqual(fs.readFileSync(local), bytes);

  // 再读一遍：副本已在，一条 read_image 都不发
  await bridge.localize({ sessionId: REMOTE_SID, messages, sendCommand });
  assert.equal(asked.length, 1);
});

test("localize：正文里非绝对路径的图片（http、相对、data:）一个字都不动", async (t) => {
  const cacheRoot = tmpRoot(t);
  const bridge = createRemoteImages({ cacheRoot });
  const sendCommand = async () => {
    throw new Error("should not be called");
  };
  const content = "![a](https://x/y.png) ![b](rel/z.png) ![c](data:image/png;base64,AAA)";
  const messages = [{ record_index: 0, role: "assistant", content }];

  const out = await bridge.localize({ sessionId: REMOTE_SID, messages, sendCommand });

  assert.equal(out[0].content, content);
});

test("localize：取不回的正文图片，src 原样留下，正文其余照常", async (t) => {
  const cacheRoot = tmpRoot(t);
  const warnings = [];
  const bridge = createRemoteImages({ cacheRoot, logger: { warn: (line) => warnings.push(line) } });
  const sendCommand = async () => ({ type: "image_content", error: "no such file" });
  const content = "![missing](/remote/sessions/s1/tmp/gone.png)";
  const out = await bridge.localize({
    sessionId: REMOTE_SID,
    messages: [{ record_index: 0, role: "assistant", content }],
    sendCommand,
  });
  assert.equal(out[0].content, content);
  assert.equal(warnings.length, 1);
});

// ── 5. 拖进远程会话的文件：字节发到拥有它的那台机器（宿主 2026-12-16） ──────────

const { saveAttachment } = require("../remote-image");

test("saveAttachment：一个文件按片发完，答回那台机器上的路径", async () => {
  const sent = [];
  const remotePath = "C:\\Users\\Administrator\\.emrg\\sessions\\s_1\\files\\doc_ab12cd34.docx";
  const sendCommand = async (type, body) => {
    sent.push({ type, body });
    return body.last ? { type: "attachment_saved", path: remotePath, bytes: 7 } : { type: "attachment_saved", received: sent.length };
  };
  const bytes = Buffer.alloc(10, 1);
  const saved = await saveAttachment({ sessionId: REMOTE_SID, data: bytes, name: "doc.docx", sendCommand, chunkBytes: 4 });
  assert.equal(saved.path, remotePath);
  assert.equal(saved.bytes, 10);
  assert.deepEqual(sent.map((s) => s.type), ["save_attachment", "save_attachment", "save_attachment"]);
  // 每次都是同一个 upload_id，只有最后一片 last=true，字节拼回去是原样
  assert.equal(new Set(sent.map((s) => s.body.upload_id)).size, 1);
  assert.deepEqual(sent.map((s) => s.body.last), [false, false, true]);
  assert.deepEqual(Buffer.concat(sent.map((s) => Buffer.from(s.body.chunk, "base64"))), bytes);
  assert.equal(sent[0].body.name, "doc.docx");
  assert.equal(sent[0].body.session_id, REMOTE_SID);
});

test("saveAttachment：那台机器拒绝时抛出它的原因，不返回假路径", async () => {
  const sendCommand = async () => ({ type: "attachment_saved", error: "session s_1 not found" });
  await assert.rejects(
    () => saveAttachment({ sessionId: REMOTE_SID, data: Buffer.from("x"), name: "a.txt", sendCommand }),
    /session s_1 not found/,
  );
});

// ── 6. 实时答复里的图片：路径 → 本机副本的批量入口（宿主 2026-12-26） ──────────────
//
// 宿主的原话：要显示远程图片，当然包含历史和实时，只改历史就是理解偏差（记过一次）。
// 历史走 `localize`（上面第 3、4 条），实时那一路不经过 listHistory —— 渲染层把收尾答复
// 正文里的绝对路径递过来，取字节这件事与历史是同一件，所以只有 `localizePaths` 一处。

test("localizePaths：同一张图只取一次，取回的字节能写进缓存，答案按远程路径给本机副本", async (t) => {
  const cacheRoot = tmpRoot(t);
  const bridge = createRemoteImages({ cacheRoot });
  const a = "/Users/x/.emrg/sessions/s1/tmp/wishadmin/pc-top.jpg";
  const b = "C:\\Users\\x\\.emrg\\sessions\\s1\\tmp\\pc-pool.jpg";
  // 第二张本机早就有副本（上一次历史加载取回来的）：不再问那台机器
  const cachedB = cachedPathFor(cacheRoot, b);
  fs.mkdirSync(cacheRoot, { recursive: true });
  fs.writeFileSync(cachedB, Buffer.from("already here"));

  const asked = [];
  const sendCommand = async (type, body) => {
    asked.push({ type, path: body.path });
    return { type: "image_content", data: Buffer.from("jpeg-bytes").toString("base64") };
  };

  const copied = await bridge.localizePaths({ sessionId: REMOTE_SID, paths: [a, b, a], sendCommand });

  assert.deepEqual(asked, [{ type: "read_image", path: a }]);
  assert.deepEqual(copied, { [a]: cachedPathFor(cacheRoot, a), [b]: cachedB });
  assert.equal(fs.readFileSync(cachedPathFor(cacheRoot, a), "utf8"), "jpeg-bytes");
});

test("localizePaths：本机缓存里的路径与相对/外链一律不取（缓存路径再问一遍就是问错地方）", async (t) => {
  const cacheRoot = tmpRoot(t);
  const bridge = createRemoteImages({ cacheRoot });
  const already = cachedPathFor(cacheRoot, "/remote/tmp/a.png");
  const sendCommand = async () => {
    throw new Error("should not be called");
  };
  const copied = await bridge.localizePaths({
    sessionId: REMOTE_SID,
    paths: [already, "rel/a.png", "https://x/a.png", "data:image/png;base64,AA"],
    sendCommand,
  });
  assert.deepEqual(copied, {});
});

test("localizePaths：本地会话一条都不取（答案空对象）", async (t) => {
  const cacheRoot = tmpRoot(t);
  const bridge = createRemoteImages({ cacheRoot });
  const sendCommand = async () => {
    throw new Error("should not be called");
  };
  const copied = await bridge.localizePaths({
    sessionId: LOCAL_SID,
    paths: ["/tmp/a.png"],
    sendCommand,
  });
  assert.deepEqual(copied, {});
});

test("localizePaths：取不回的那条不出现在答案里，并记一行告警", async (t) => {
  const cacheRoot = tmpRoot(t);
  const warnings = [];
  const bridge = createRemoteImages({ cacheRoot, logger: { warn: (line) => warnings.push(line) } });
  const sendCommand = async () => ({ type: "image_content", error: "no such file" });
  const copied = await bridge.localizePaths({
    sessionId: REMOTE_SID,
    paths: ["/remote/tmp/gone.png"],
    sendCommand,
  });
  assert.deepEqual(copied, {});
  assert.equal(warnings.length, 1);
  assert.match(warnings[0], /gone\.png/);
});

test("localizePaths 取回的字节让 localize 少走一趟：两边共用同一份缓存", async (t) => {
  const cacheRoot = tmpRoot(t);
  const bridge = createRemoteImages({ cacheRoot });
  const remotePath = "/remote/tmp/same.png";
  let calls = 0;
  const sendCommand = async () => {
    calls += 1;
    return { type: "image_content", data: Buffer.from("png").toString("base64") };
  };
  await bridge.localizePaths({ sessionId: REMOTE_SID, paths: [remotePath], sendCommand });
  const out = await bridge.localize({
    sessionId: REMOTE_SID,
    messages: [{ record_index: 0, role: "assistant", content: `![a](${remotePath})` }],
    sendCommand,
  });
  assert.equal(calls, 1);
  assert.equal(out[0].content, `![a](${cachedPathFor(cacheRoot, remotePath)})`);
});
