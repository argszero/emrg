// conn-manager.test.js — P2 (rant 2026-08-10T15:07:19) connection manager contract
// open/close/get: daemon bootstrap + skipStart session connections + resume_session.

"use strict";

const assert = require("node:assert");
const { test, beforeEach, afterEach } = require("node:test");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const Module = require("node:module");

// ── MockWs（与 daemon_client.test.js 同款）──────────────────────────────
let currentMockWs = null;

class MockWs {
  static created = []; // 本文件内的每条 ws：用来断言「同一会话只建一条连接」
  constructor(url) {
    this.url = url;
    this.sent = [];
    this._listeners = {};
    currentMockWs = this;
    MockWs.created.push(this);
  }
  on(ev, cb) { (this._listeners[ev] = this._listeners[ev] || []).push(cb); return this; }
  once(ev, cb) {
    const wrap = (...a) => { this.off(ev, wrap); cb(...a); };
    wrap._orig = cb;
    return this.on(ev, wrap);
  }
  off(ev, cb) {
    if (!this._listeners[ev]) return this;
    this._listeners[ev] = this._listeners[ev].filter((l) => l !== cb && l._orig !== cb);
    return this;
  }
  emit(ev, ...a) { for (const cb of [...(this._listeners[ev] || [])]) cb(...a); return this; }
  send(data) { this.sent.push(typeof data === "string" ? data : JSON.stringify(data)); }
  close() { this.emit("close"); }
  destroy() { this.emit("close"); }
}

const origLoad = Module._load;
Module._load = function (request, parent, isMain) {
  if (request === "ws") return MockWs;
  return origLoad.apply(this, arguments);
};

const { ConnManager } = require("../conn-manager.js");
const { DaemonClient } = require("../daemon_client.js");

let tmpHome = null;
let origHome = null;
let origUserProfile = null;

function setupTempHome() {
  tmpHome = fs.mkdtempSync(path.join(os.tmpdir(), "emrg-conn-test-"));
  fs.mkdirSync(path.join(tmpHome, ".emrg", "global"), { recursive: true });
  origHome = process.env.HOME;
  origUserProfile = process.env.USERPROFILE;
  process.env.HOME = tmpHome;
  process.env.USERPROFILE = tmpHome;
  // 预写 port 文件（模拟已运行 daemon）——路径必须落在 tmpHome 内
  const portFile = path.join(tmpHome, ".emrg", "global", "emrgd.token");
  assert.ok(
    path.resolve(portFile).startsWith(path.resolve(tmpHome) + path.sep),
    "port file escapes tmpHome",
  );
  fs.writeFileSync(portFile, "seekrit-token");
}

function teardownTempHome() {
  if (origHome !== undefined) process.env.HOME = origHome; else delete process.env.HOME;
  if (origUserProfile !== undefined) process.env.USERPROFILE = origUserProfile; else delete process.env.USERPROFILE;
  if (tmpHome) fs.rmSync(tmpHome, { recursive: true, force: true });
  tmpHome = null;
}

async function waitForWs(predicate = () => currentMockWs) {
  const deadline = Date.now() + 2000;
  while (Date.now() < deadline) {
    if (predicate()) return currentMockWs;
    await new Promise((r) => setTimeout(r, 5));
  }
  assert.ok(false, "ws not created within timeout");
}

async function waitForAuthSent(ws) {
  const deadline = Date.now() + 2000;
  while (ws.sent.length === 0 && Date.now() < deadline) {
    await new Promise((r) => setTimeout(r, 5));
  }
  assert.ok(ws.sent.length > 0, "auth frame should be sent");
}

/** 驱动一条连接完成 auth（open → auth 帧 → auth_ok） */
async function driveAuth(ws) {
  ws.emit("open");
  await waitForAuthSent(ws);
  const authFrame = JSON.parse(ws.sent[0]);
  assert.strictEqual(authFrame.type, "auth");
  ws.emit("message", Buffer.from(JSON.stringify({ type: "auth_ok" })));
}

/** 驱动 manager.open 的完整两段流程：引导连接 + 会话连接（含 resume_session 响应） */
async function driveOpen(manager, sid, projectPath) {
  const p = manager.open(sid, projectPath);
  // ① 引导 client：连接 → auth → 关闭
  let bootWs = await waitForWs();
  await driveAuth(bootWs);
  // 等引导 close（ensureConnected resolve → close 触发 ws.close → 新连接可能已建）
  await new Promise((r) => setTimeout(r, 10));
  // ② 会话 client：连接 → auth → resume_session → resume_result
  let sessionWs = await waitForWs(() => currentMockWs !== bootWs);
  await driveAuth(sessionWs);
  // 等 resume_session 帧发出
  const deadline = Date.now() + 2000;
  while (sessionWs.sent.length < 2 && Date.now() < deadline) {
    await new Promise((r) => setTimeout(r, 5));
  }
  const resumeFrame = JSON.parse(sessionWs.sent.at(-1));
  assert.strictEqual(resumeFrame.type, "resume_session", "session open must resume_session");
  assert.strictEqual(resumeFrame.session_id, sid);
  assert.strictEqual(resumeFrame.cwd, projectPath);
  sessionWs.emit("message", Buffer.from(JSON.stringify({ type: "resume_result", session_id: sid })));
  const conn = await p;
  return { conn, sessionWs };
}

beforeEach(() => {
  setupTempHome();
  currentMockWs = null;
  MockWs.created = [];
});
afterEach(() => {
  ConnManager.destroyAll(); // 清空泄漏实例（退避定时器 + 连接）——onRecovered flake 根因
  teardownTempHome();
  currentMockWs = null;
});

test("P2 open: 引导 daemon + skipStart 会话连接 + resume_session 自动订阅", async () => {
  const manager = new ConnManager({  });
  const { conn, sessionWs } = await driveOpen(manager, "sess-1", "/proj/a");

  assert.ok(conn instanceof DaemonClient);
  assert.strictEqual(conn.connected, true);
  assert.strictEqual(manager.get("sess-1"), conn);
  assert.deepStrictEqual(manager.all(), ["sess-1"]);
  // 会话连接 url = 预写 port 文件端口（daemon 未重启）
  assert.strictEqual(sessionWs.url, "ws://127.0.0.1:56031");
});

test("P2 open: 已打开 sid → 复用连接，不重复 resume_session", async () => {
  const manager = new ConnManager({  });
  const first = await driveOpen(manager, "sess-1", "/proj/a");
  const sentBefore = first.sessionWs.sent.length;
  const second = await manager.open("sess-1", "/proj/a");
  assert.strictEqual(second, first.conn, "same sid must reuse the same conn");
  assert.strictEqual(first.sessionWs.sent.length, sentBefore, "no second resume_session");
});

test("P2 get: 未打开 sid → null", async () => {
  const manager = new ConnManager({  });
  assert.strictEqual(manager.get("nope"), null);
});

test("P2 close: 断开并移除；再 get → null；重复 close → false", async () => {
  const manager = new ConnManager({  });
  const { conn } = await driveOpen(manager, "sess-1", "/proj/a");
  assert.strictEqual(manager.close("sess-1"), true);
  assert.strictEqual(manager.get("sess-1"), null);
  assert.strictEqual(conn.connected, false, "close must disconnect the ws");
  assert.strictEqual(manager.close("sess-1"), false, "second close returns false");
});

test("P2 close: 主动关闭标记 _intentionalClose 且不触发重启恢复", async () => {
  const manager = new ConnManager({  });
  const { conn } = await driveOpen(manager, "sess-1", "/proj/a");
  let recoverCalls = 0;
  manager.recoverAll = async () => { recoverCalls += 1; };
  assert.strictEqual(manager.close("sess-1"), true);
  assert.strictEqual(conn._intentionalClose, true, "close must mark intentional close");
  assert.strictEqual(manager.get("sess-1"), null);
  await new Promise((r) => setTimeout(r, 30));
  assert.strictEqual(recoverCalls, 0, "intentional close must not trigger restart recovery");
});

test("P6 close: 在忙连接（ownStream）先 cancel 再 close", async () => {
  const manager = new ConnManager({  });
  // 停用自动恢复（本测试专注 close 行为；单连接全关会触发重启判定）
  manager.recoverAll = async () => {};
  const busy = await driveOpen(manager, "sess-busy", "/proj/a");
  busy.conn.ownStream = true;
  busy.sessionWs.sent.length = 0; // 清空历史帧，聚焦 close 行为
  assert.strictEqual(manager.close("sess-busy"), true);
  const lastFrame = JSON.parse(busy.sessionWs.sent.at(-1));
  assert.strictEqual(lastFrame.type, "cancel", "busy close must send cancel before disconnect");
  assert.strictEqual(busy.conn.connected, false, "close must disconnect the ws");
});

test("P6 close: 空闲连接 close 不 cancel", async () => {
  const manager = new ConnManager({  });
  manager.recoverAll = async () => {};
  const idle = await driveOpen(manager, "sess-idle", "/proj/a");
  idle.sessionWs.sent.length = 0;
  assert.strictEqual(manager.close("sess-idle"), true);
  assert.strictEqual(idle.sessionWs.sent.length, 0, "idle close must not send cancel");
  assert.strictEqual(idle.conn.connected, false, "close must disconnect the ws");
});

test("P2 open: 断连残留连接 → 关闭重开（不返回 stale conn）", async () => {
  const manager = new ConnManager({  });
  const s1 = await driveOpen(manager, "sess-1", "/proj/a");
  // 停用自动恢复（本测试专注 open 的 stale 处理；自动恢复由前序测试覆盖）——
  // 否则单会话全断会被判定为 daemon 重启自动 recoverAll
  const origRecover = manager.recoverAll.bind(manager);
  manager.recoverAll = async () => {};
  // 模拟真断连（非主动关闭）：ws close → conn.connected=false
  s1.sessionWs.emit("close");
  await new Promise((r) => setTimeout(r, 30));
  assert.strictEqual(manager.get("sess-1").connected, false, "conn dropped");

  // 再次 open → 必须重开新连接（stale conn 不可复用）
  const p = manager.open("sess-1", "/proj/a");
  const deadline = Date.now() + 2000;
  while (Date.now() < deadline && currentMockWs === s1.sessionWs) {
    await new Promise((r) => setTimeout(r, 5));
  }
  const newWs = await waitForWs(() => currentMockWs !== s1.sessionWs);
  await driveAuth(newWs);
  const d2 = Date.now() + 2000;
  while (newWs.sent.length < 2 && Date.now() < d2) await new Promise((r) => setTimeout(r, 5));
  const f = JSON.parse(newWs.sent.at(-1));
  if (f.type === "resume_session") {
    newWs.emit("message", Buffer.from(JSON.stringify({ type: "resume_result", session_id: f.session_id })));
  }
  const conn = await p;
  manager.recoverAll = origRecover;
  assert.strictEqual(conn.connected, true, "reopened conn connected");
  assert.notStrictEqual(conn, s1.conn, "must be a fresh conn, not the stale one");
  assert.strictEqual(manager.get("sess-1"), conn);
});

test("P2 单连接退避: 多会话中单条断 → 独立退避重开该会话（不触发全量恢复）", async () => {
  const manager = new ConnManager({ singleRetryDelayMs: 20 });
  const s1 = await driveOpen(manager, "sess-1", "/proj/a");
  const s2 = await driveOpen(manager, "sess-2", "/proj/b");
  let recoverCalls = 0;
  const origRecover = manager.recoverAll.bind(manager);
  manager.recoverAll = async () => { recoverCalls += 1; };

  // 只有 s1 断（s2 仍连）→ 非重启 → 不 recoverAll，走单连接退避
  s1.sessionWs.emit("close");
  await new Promise((r) => setTimeout(r, 10));
  assert.strictEqual(recoverCalls, 0, "single drop must not trigger recoverAll");

  // 退避到期 → 重开 s1（stale 关闭重开 + resume 重订阅）
  const deadline = Date.now() + 4000;
  let newWs = null;
  while (Date.now() < deadline && !newWs) {
    if (currentMockWs && currentMockWs !== s1.sessionWs && currentMockWs !== s2.sessionWs) newWs = currentMockWs;
    await new Promise((r) => setTimeout(r, 5));
  }
  assert.ok(newWs, "retry must open a new ws for the dropped session");
  await driveAuth(newWs);
  const d2 = Date.now() + 2000;
  while (newWs.sent.length < 2 && Date.now() < d2) await new Promise((r) => setTimeout(r, 5));
  const f = JSON.parse(newWs.sent.at(-1));
  if (f.type === "resume_session") {
    newWs.emit("message", Buffer.from(JSON.stringify({ type: "resume_result", session_id: f.session_id })));
  }
  // 等重开完成
  const d3 = Date.now() + 4000;
  while (Date.now() < d3 && !manager.get("sess-1")?.connected) await new Promise((r) => setTimeout(r, 5));
  assert.strictEqual(manager.get("sess-1").connected, true, "session 1 reconnected via single retry");
  assert.strictEqual(manager.get("sess-2").connected, true, "session 2 untouched");
  manager.recoverAll = origRecover;
});

test("P2 closeAll: 全部关闭", async () => {
  const manager = new ConnManager({  });
  await driveOpen(manager, "sess-1", "/proj/a");
  await driveOpen(manager, "sess-2", "/proj/b");
  manager.closeAll();
  assert.strictEqual(manager.all().length, 0);
});

test("P2 重启恢复: 所有连接同窗口断开 → 判定重启并自动 recoverAll", async () => {
  const manager = new ConnManager({  });
  const s1 = await driveOpen(manager, "sess-1", "/proj/a");
  const s2 = await driveOpen(manager, "sess-2", "/proj/b");
  assert.deepStrictEqual(manager.all().sort(), ["sess-1", "sess-2"]);

  // 第一条断 → 未全部断，不应判定重启
  let recoverCalls = 0;
  manager.recoverAll = async () => { recoverCalls += 1; }; // 防真恢复挂起
  s1.sessionWs.emit("close");
  assert.strictEqual(manager._restartDetected(), false);
  await new Promise((r) => setTimeout(r, 30));
  assert.strictEqual(recoverCalls, 0, "single drop must not trigger recovery");

  // 第二条断（同窗口）→ 全部断 → 判定重启 + 自动 recoverAll
  s2.sessionWs.emit("close");
  assert.strictEqual(manager._restartDetected(), true);
  await new Promise((r) => setTimeout(r, 30));
  assert.strictEqual(recoverCalls, 1, "recoverAll must be triggered once on full drop");
});

test("P2 重启恢复: 单条断开 → 不判定重启、不 recoverAll", async () => {
  const manager = new ConnManager({  });
  const s1 = await driveOpen(manager, "sess-1", "/proj/a");
  await driveOpen(manager, "sess-2", "/proj/b");
  let recoverCalls = 0;
  manager.recoverAll = async () => { recoverCalls += 1; };
  s1.sessionWs.emit("close"); // 只有一条断
  await new Promise((r) => setTimeout(r, 30));
  assert.strictEqual(manager._restartDetected(), false, "single drop must not detect restart");
  assert.strictEqual(recoverCalls, 0, "recoverAll must not be triggered on single drop");
});

test("P2 重启恢复: recoverAll 重连重订阅全部会话（复用 open 序列）", async () => {
  const manager = new ConnManager({  });
  const s1 = await driveOpen(manager, "sess-1", "/proj/a");
  const s2 = await driveOpen(manager, "sess-2", "/proj/b");
  // 关闭自动触发（本测试专注 recoverAll 本体；自动触发已在上一测试覆盖）
  const origRecover = manager.recoverAll.bind(manager);
  manager.recoverAll = async () => {};
  s1.sessionWs.emit("close");
  s2.sessionWs.emit("close");
  await new Promise((r) => setTimeout(r, 30));
  manager.recoverAll = origRecover;

  // 并发驱动恢复期间出现的每条连接（2 引导 + 2 会话 = 4 条）
  // processed 集合：循环内创建的 ws 不会被跳过（prev 快照法会漏掉内循环期间
  // 新建的连接 → 死锁：等"下一个" ws 而当前未驱动的 ws 正卡住 open）
  // stale 集合：恢复前已关闭的旧连接 ws（s1/s2 sessionWs）不算"新连接"，
  // 否则驱动会拿旧连接凑数（已发过 resume → 误判 reopened 提前退出）
  let reopened = 0;
  const processed = new Set();
  const stale = new Set([s1.sessionWs, s2.sessionWs]);
  const deadline = Date.now() + 4000;
  const driver = (async () => {
    while (reopened < 2 && Date.now() < deadline) {
      const ws = await waitForWs(() => !processed.has(currentMockWs) && !stale.has(currentMockWs));
      processed.add(ws);
      await driveAuth(ws);
      // 等 resume 帧（仅会话连接发）；引导连接不发则直接跳过
      const d2 = Date.now() + 300;
      while (ws.sent.length < 2 && Date.now() < d2) await new Promise((r) => setTimeout(r, 5));
      if (ws.sent.length >= 2) {
        const f = JSON.parse(ws.sent.at(-1));
        if (f.type === "resume_session") {
          ws.emit("message", Buffer.from(JSON.stringify({ type: "resume_result", session_id: f.session_id })));
          reopened += 1;
        }
      }
    }
  })();

  await manager.recoverAll();
  await driver;
  assert.strictEqual(reopened, 2, "both sessions reopened");
  assert.deepStrictEqual(manager.all().sort(), ["sess-1", "sess-2"], "sessions restored");
  for (const sid of manager.all()) {
    assert.strictEqual(manager.get(sid).connected, true, `session ${sid} reconnected`);
  }
});

// ── P2 rewire（rant 15:07:19）：daemon 级连接 + onOpen 钩子 + resume:false ──

test("P2 ensureDaemon: 保留 daemon 级连接（复用，不重复建连）", async () => {
  const manager = new ConnManager({  });
  const p = manager.ensureDaemon();
  const bootWs = await waitForWs();
  await driveAuth(bootWs);
  const dm = await p;
  assert.ok(dm instanceof DaemonClient, "ensureDaemon returns a DaemonClient");
  assert.strictEqual(manager.daemonConn(), dm, "daemon conn accessible via daemonConn()");
  assert.strictEqual(dm.connected, true);
  // 再次 ensureDaemon → 同一实例（不新开连接）
  const dm2 = await manager.ensureDaemon();
  assert.strictEqual(dm2, dm, "second ensureDaemon reuses the daemon conn");
});

test("P2 open: 复用 ensureDaemon 连接（无重复引导）+ resume_session 照常", async () => {
  const manager = new ConnManager({  });
  const p0 = manager.ensureDaemon();
  const bootWs = await waitForWs();
  await driveAuth(bootWs);
  const dm = await p0;
  assert.strictEqual(manager.daemonConn(), dm);
  const p = manager.open("sess-1", "/proj/a");
  let sessionWs = await waitForWs(() => currentMockWs !== bootWs);
  await driveAuth(sessionWs);
  const deadline = Date.now() + 2000;
  while (sessionWs.sent.length < 2 && Date.now() < deadline) {
    await new Promise((r) => setTimeout(r, 5));
  }
  const resumeFrame = JSON.parse(sessionWs.sent.at(-1));
  assert.strictEqual(resumeFrame.type, "resume_session");
  sessionWs.emit("message", Buffer.from(JSON.stringify({ type: "resume_result", session_id: "sess-1" })));
  const conn = await p;
  assert.strictEqual(manager.get("sess-1"), conn);
  // 仅一个引导连接（daemon 级连接未被重复创建）
  assert.strictEqual(currentMockWs, sessionWs);
});

test("P2 open({resume:false}): 新会话首条消息前不 resume_session（daemon 隐式订阅）", async () => {
  const manager = new ConnManager({  });
  const p = manager.open("sess-new", "/proj/a", { resume: false });
  const bootWs = await waitForWs();
  await driveAuth(bootWs);
  await new Promise((r) => setTimeout(r, 10));
  let sessionWs = await waitForWs(() => currentMockWs !== bootWs);
  await driveAuth(sessionWs);
  // 等一小段时间确认无 resume_session 发出（只有 auth 一条）
  await new Promise((r) => setTimeout(r, 50));
  const frames = sessionWs.sent.map((s) => JSON.parse(s));
  assert.ok(!frames.some((f) => f.type === "resume_session"), "resume:false must not resume");
  const conn = await p;
  assert.strictEqual(conn.connected, true);
});

test("P2 open 失败: resume 报错（会话已删）→ 连接关闭不泄漏 + 抛出", async () => {
  const manager = new ConnManager({  });
  const p = manager.open("sess-gone", "/proj/a");
  const bootWs = await waitForWs();
  await driveAuth(bootWs);
  await new Promise((r) => setTimeout(r, 10));
  let sessionWs = await waitForWs(() => currentMockWs !== bootWs);
  await driveAuth(sessionWs);
  const deadline = Date.now() + 2000;
  while (sessionWs.sent.length < 2 && Date.now() < deadline) {
    await new Promise((r) => setTimeout(r, 5));
  }
  // 监视 DaemonClient.close —— open 失败必须关闭半开连接（防泄漏）
  const closeCalls = [];
  const origClose = DaemonClient.prototype.close;
  DaemonClient.prototype.close = function () { closeCalls.push(this); return origClose.apply(this, arguments); };
  try {
    sessionWs.emit("message", Buffer.from(JSON.stringify({ type: "resume_result", error: "session not found" })));
    await assert.rejects(() => p, /session not found/);
  } finally {
    DaemonClient.prototype.close = origClose;
  }
  assert.strictEqual(closeCalls.length, 1, "failed open must close the half-open conn");
  assert.strictEqual(manager.get("sess-gone"), null, "failed open must not be registered");
});

test("#2982 打开一条正在跑的会话：快照经打开钩子送到渲染层（全链路，不手塞帧）", async () => {
  // 这条用例走的是真实的路：`open()` 建连接 → `resume_session` → daemon 回带 `meta`
  // 的快照 → 钩子把它交给渲染层的那一份。手工往渲染层塞一帧证明不了任何东西——
  // 缺的正是「谁把它送过去」这一环（`main.js` 的桥在 resume **之后**才挂，所以回执
  // 到达时没有监听者）。
  const logs = [];
  const manager = new ConnManager({
    logger: { info: (m) => logs.push(String(m)), warn: () => {}, error: () => {} },
  });
  const sink = []; // 渲染层收到的东西（代替 main.js 的 webContents.send）
  manager.onOpen((sid, conn, projectPath, snapshot) => {
    conn.onEvent((type, data) => sink.push({ type, data, sid }));
    if (snapshot && snapshot.type === "resume_result") sink.push({ type: "command_result", data: snapshot, sid });
  });

  const meta = {
    turn: { running: true, started_at: 1756785600.5 },
    sandbox: "read-only",
    sandbox_roots: ["/tmp/a"],
    sandbox_grants: [{ kind: "dir", target: "/tmp/a", source: "session" }],
  };

  const p = manager.open("sess-run", "/proj/a");
  const bootWs = await waitForWs();
  await driveAuth(bootWs);
  await new Promise((r) => setTimeout(r, 10));
  const sessionWs = await waitForWs(() => currentMockWs !== bootWs);
  await driveAuth(sessionWs);
  const deadline = Date.now() + 2000;
  while (sessionWs.sent.length < 2 && Date.now() < deadline) await new Promise((r) => setTimeout(r, 5));
  assert.strictEqual(JSON.parse(sessionWs.sent.at(-1)).type, "resume_session");
  sessionWs.emit("message", Buffer.from(JSON.stringify({ type: "resume_result", session_id: "sess-run", meta })));
  await p;

  // ① 恰好一帧到渲染层，且带的就是 daemon 的那份快照（四项都在，不是只落地一半）
  const forwarded = sink.filter((e) => e.type === "command_result");
  assert.strictEqual(forwarded.length, 1, "打开会话只该送一帧快照");
  assert.strictEqual(forwarded[0].sid, "sess-run");
  assert.deepStrictEqual(forwarded[0].data.meta, meta);
  // ② 对账日志：在跑与否 + 开始时刻，一行可读，不必去解析被截断的 JSON
  assert.ok(
    logs.some((m) => m.includes("resume snapshot") && m.includes("running=true") && m.includes("started_at=1756785600.5")),
    `a line naming running and started_at is required, got: ${logs.filter((m) => m.includes("resume")).join(" | ")}`,
  );
});

test("#2982 快照说没在跑：同样送出去（渲染层据此清掉计时与忙标记）", async () => {
  // 反面同样是一次投递：不送，渲染层就无从知道「这条会话已经不在跑了」，只能一直
  // 显示上一条连接留下的时刻（rant 清单第 6 项）。
  const manager = new ConnManager({ logger: { info: () => {}, warn: () => {}, error: () => {} } });
  const sink = [];
  manager.onOpen((sid, conn, projectPath, snapshot) => {
    if (snapshot && snapshot.type === "resume_result") sink.push({ type: "command_result", data: snapshot, sid });
  });

  const meta = { turn: { running: false, started_at: null } };
  const p = manager.open("sess-idle", "/proj/b");
  const bootWs = await waitForWs();
  await driveAuth(bootWs);
  await new Promise((r) => setTimeout(r, 10));
  const sessionWs = await waitForWs(() => currentMockWs !== bootWs);
  await driveAuth(sessionWs);
  const deadline = Date.now() + 2000;
  while (sessionWs.sent.length < 2 && Date.now() < deadline) await new Promise((r) => setTimeout(r, 5));
  sessionWs.emit("message", Buffer.from(JSON.stringify({ type: "resume_result", session_id: "sess-idle", meta })));
  await p;

  assert.strictEqual(sink.filter((e) => e.type === "command_result").length, 1);
  assert.deepStrictEqual(sink[0].data.meta.turn, { running: false, started_at: null });
});

test("P2 onOpen 钩子: 新会话连接建立时触发（含 recoverAll 重开路径）", async () => {
  const manager = new ConnManager({  });
  const opened = [];
  manager.onOpen((sid, conn) => opened.push([sid, conn]));
  const s1 = await driveOpen(manager, "sess-1", "/proj/a");
  const s2 = await driveOpen(manager, "sess-2", "/proj/b");
  assert.deepStrictEqual(opened.map(([sid]) => sid), ["sess-1", "sess-2"]);

  // recoverAll 重开 → 钩子再次触发（重开路径也要挂事件桥）
  const origRecover = manager.recoverAll.bind(manager);
  manager.recoverAll = async () => {};
  s1.sessionWs.emit("close");
  s2.sessionWs.emit("close");
  await new Promise((r) => setTimeout(r, 30));
  manager.recoverAll = origRecover;

  let reopened = 0;
  const processed = new Set();
  const stale = new Set([s1.sessionWs, s2.sessionWs]);
  const deadline = Date.now() + 4000;
  const driver = (async () => {
    while (reopened < 2 && Date.now() < deadline) {
      const ws = await waitForWs(() => !processed.has(currentMockWs) && !stale.has(currentMockWs));
      processed.add(ws);
      await driveAuth(ws);
      const d2 = Date.now() + 300;
      while (ws.sent.length < 2 && Date.now() < d2) await new Promise((r) => setTimeout(r, 5));
      if (ws.sent.length >= 2) {
        const f = JSON.parse(ws.sent.at(-1));
        if (f.type === "resume_session") {
          ws.emit("message", Buffer.from(JSON.stringify({ type: "resume_result", session_id: f.session_id })));
          reopened += 1;
        }
      }
    }
  })();
  await manager.recoverAll();
  await driver;
  assert.strictEqual(reopened, 2, "both sessions reopened");
  assert.deepStrictEqual(opened.map(([sid]) => sid), ["sess-1", "sess-2", "sess-1", "sess-2"],
    "onOpen fires again for recovered conns");
});

test("P2 onRecovered 钩子: recoverAll 完成后触发（main.js 刷新 UI 状态用）", async () => {
  const manager = new ConnManager({  });
  let recovered = 0;
  manager.onRecovered(() => { recovered += 1; });
  const s1 = await driveOpen(manager, "sess-1", "/proj/a");
  const origRecover = manager.recoverAll.bind(manager);
  manager.recoverAll = async () => {};
  s1.sessionWs.emit("close");
  await new Promise((r) => setTimeout(r, 30));
  manager.recoverAll = origRecover;

  let reopened = 0;
  const processed = new Set();
  const stale = new Set([s1.sessionWs]);
  const deadline = Date.now() + 4000;
  const driver = (async () => {
    while (reopened < 1 && Date.now() < deadline) {
      const ws = await waitForWs(() => !processed.has(currentMockWs) && !stale.has(currentMockWs));
      processed.add(ws);
      await driveAuth(ws);
      const d2 = Date.now() + 300;
      while (ws.sent.length < 2 && Date.now() < d2) await new Promise((r) => setTimeout(r, 5));
      if (ws.sent.length >= 2) {
        const f = JSON.parse(ws.sent.at(-1));
        if (f.type === "resume_session") {
          ws.emit("message", Buffer.from(JSON.stringify({ type: "resume_result", session_id: f.session_id })));
          reopened += 1;
        }
      }
    }
  })();
  await manager.recoverAll();
  await driver;
  assert.strictEqual(reopened, 1);
  assert.strictEqual(recovered, 1, "onRecovered must fire after recoverAll completes");
});

test("P6 destroy: 清空退避定时器 + 关闭全部连接（防 unref 定时器泄漏跨测试干扰）", async () => {
  const manager = new ConnManager({ singleRetryDelayMs: 200 });
  const s1 = await driveOpen(manager, "sess-1", "/proj/a");
  const s2 = await driveOpen(manager, "sess-2", "/proj/b");
  // 只断 s1（s2 仍连）→ 非重启 → 单连接退避，200ms 定时器 pending
  s1.sessionWs.emit("close");
  await new Promise((r) => setTimeout(r, 30));
  assert.strictEqual(manager._singleRetries.size, 1, "backoff timer scheduled");
  const before = currentMockWs; // s2.sessionWs（最后一个创建的 ws）
  manager.destroy();
  assert.strictEqual(manager._singleRetries.size, 0, "destroy clears backoff timers");
  assert.deepStrictEqual(manager.all(), [], "destroy closes all conns");
  await new Promise((r) => setTimeout(r, 250));
  assert.strictEqual(currentMockWs, before, "no stray connection created after destroy");
});

test("open 单飞：同一会话在途的第二次 open 复用同一条连接（不建第二条）", async () => {
  // A remote resume takes hundreds of milliseconds, and a second open of the same session
  // issued inside that window used to build a second DaemonClient. `main.js` bridges every
  // opened connection to the renderer, so each frame then arrived twice and a streaming
  // reply read as each chunk written twice.
  const lines = [];
  const logger = {
    info: (...a) => lines.push(a.map(String).join(" ")),
    warn: (...a) => lines.push(a.map(String).join(" ")),
    error: (...a) => lines.push(a.map(String).join(" ")),
    debug: () => {},
  };
  const manager = new ConnManager({ logger });
  const sid = "remote|m-1|s_9";

  const p1 = manager.open(sid, "");
  const p2 = manager.open(sid, ""); // 在途窗口内的第二次调用：必须加入第一次，而不是另起一条

  // 判别点必须在这里：修复前第二次 open 会另起一条引导连接，而那条连接永远等不到 auth，
  // 若只等最终结果，测试会卡住而不是失败（实测 300s 超时被杀）。
  await new Promise((r) => setTimeout(r, 50));
  assert.strictEqual(MockWs.created.length, 1,
    `同一会话在途的两次 open 只许建一条 ws，实得 ${MockWs.created.length}`);

  const bootWs = await waitForWs();
  await driveAuth(bootWs);
  await new Promise((r) => setTimeout(r, 10));
  const sessionWs = await waitForWs(() => currentMockWs !== bootWs);
  await driveAuth(sessionWs);
  const deadline = Date.now() + 2000;
  while (sessionWs.sent.length < 2 && Date.now() < deadline) {
    await new Promise((r) => setTimeout(r, 5));
  }
  const resumeFrame = JSON.parse(sessionWs.sent.at(-1));
  assert.strictEqual(resumeFrame.type, "resume_session", "会话连接必须发 resume_session");
  assert.strictEqual(resumeFrame.session_id, sid);
  sessionWs.emit("message", Buffer.from(JSON.stringify({ type: "resume_result", session_id: sid })));

  const [c1, c2] = await Promise.all([p1, p2]);
  assert.strictEqual(c1, c2, "同一会话的两次 open 必须是同一条连接");
  assert.strictEqual(currentMockWs, sessionWs, "第二次 open 不得再建一条 ws");
  const created = lines.filter((l) => l.includes("open create DaemonClient"));
  assert.strictEqual(created.length, 1, `每个打开会话只许一个 DaemonClient，实得 ${created.length}`);
});
