"use strict";
/**
 * daemon_client.test.js — DaemonClient 单元测试（node:test，G99 定案）。
 * 零依赖：mock ws（Module._load 注入）+ 临时 HOME + 无真实 daemon。
 *
 * 覆盖（设计文档 §6.1）：
 * - ensureConnected：token 文件读取 + auth 首帧 + auth_ok 处理
 * - 坏 JSON 帧 → 忽略不崩
 * - ws close → 触发 disconnected 事件（重连回调由 main 层调度）
 * - sendTask：payload（type=task + session_id + prompt + images + id，无 stream 字段——非 stream 路径已删）
 * - sendCommand：payload（type + params）；cancel 无多余字段（G24）
 * - 帧分类（G21+G58）：tool_start/tool_end/delta/done/cancelled/error/pong/
 *   list_result/command_result 各帧正确分类
 * - turn 生命周期广播（rant 2026-09-30T09:47:11）：turn_start/turn_end 转发到
 *   渲染层而非落进兜底；兜底日志以 `type=` 开头（可 grep 计数）
 * - 命令-响应配对（G93+G103）：配对 resolve / 超时 reject / error FIFO reject /
 *   无未决 error → 广播
 * - 同类型并发命令（measured 2026-10-13）：两条同类型命令各配一帧都兑现；超时只清掉
 *   自己那条；error 帧 reject 同类型里最早的一条事件
 * - 分组生命周期（G83+G104）：tool_start/delta 建组 → done 清理；>20 丢最老
 * - 断连 pending 请求 reject（G89/G90）
 * - generateSessionId 格式 + 碰撞兜底（G28+G81）
 * - isRunning：TCP 探测（mock net.connect，G43/G90）
 * - 启动失败诊断（issue #1283）：标记 {size,ino} / 本次启动的 log 差值 / 沉默子进程
 *   如实说没写 / 退出码与信号 / 已死子进程立即失败（对齐 daemon_manager.py #1279）
 */

const { test, beforeEach, afterEach } = require("node:test");
const assert = require("node:assert");
const Module = require("node:module");
const net = require("node:net");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");

// ── mock ws ──────────────────────────────────────────────
let currentMockWs = null;
class MockWs {
  constructor(url, opts) {
    this.url = url;
    this.opts = opts || {};
    this.sent = [];
    this._listeners = {};
    this.readyState = 0;
    currentMockWs = this; // 捕获最新实例（stale port 重拉后更新）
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
const { DaemonClient, generateSessionId, isSessionId, pickSessionCwd, TOKEN_FILE, EMRGD_PORT, EMRGD_START_ERR, installedPrefix, installedPython, installedPythonPath } = require("../daemon_client.js");
let tmpHome = null;
let origHome = null;
let origUserProfile = null;

// G129 (rant 2026-08-09T08:03:46): 测试隔离守卫——写 token 文件前断言目标路径
// 位于临时目录内。Windows 上 Node os.homedir() 优先读 USERPROFILE（HOME 无效），
// 若无此守卫，TOKEN_FILE() 会解析到真实 ~/.emrg/emrgd.token，测试假值
// ("seekrit-token") 会覆盖真实 daemon 认证文件 → 演化周期 10h 连不上。
function assertTokenFileInTmp(tokenFile) {
  const resolved = path.resolve(tokenFile);
  const tmpResolved = path.resolve(tmpHome);
  assert.ok(
    resolved.startsWith(tmpResolved + path.sep),
    `token file ${resolved} escapes tmpHome ${tmpResolved} — refusing to write`,
  );
}

function setupTempHome() {
  tmpHome = fs.mkdtempSync(path.join(os.tmpdir(), "emrg-gui-test-"));
  fs.mkdirSync(path.join(tmpHome, ".emrg", "global"), { recursive: true });
  origHome = process.env.HOME;
  origUserProfile = process.env.USERPROFILE;
  process.env.HOME = tmpHome;
  // G129: Windows os.homedir() 读 USERPROFILE —— 必须一并重定向，否则
  // os.homedir() 仍返回真实用户目录（这是 10h daemon gap 的直接根因）。
  process.env.USERPROFILE = tmpHome;
  // 预写 token 文件（模拟已运行 daemon）—— 路径必须落在 tmpHome 内
  const tokenFile = TOKEN_FILE();
  assertTokenFileInTmp(tokenFile);
  fs.writeFileSync(tokenFile, "seekrit-token");
}

function teardownTempHome() {
  if (origHome !== undefined) process.env.HOME = origHome; else delete process.env.HOME;
  if (origUserProfile !== undefined) process.env.USERPROFILE = origUserProfile; else delete process.env.USERPROFILE;
  if (tmpHome) fs.rmSync(tmpHome, { recursive: true, force: true });
  tmpHome = null;
}

/** 等待 currentMockWs 创建（轮询，超时 2s） */
async function waitForWs(predicate = () => currentMockWs) {
  const deadline = Date.now() + 2000;
  while (Date.now() < deadline) {
    if (predicate()) return currentMockWs;
    await new Promise((r) => setTimeout(r, 5));
  }
  assert.ok(false, "ws not created within timeout");
}

/** 等待 auth 帧发送（send 在 open resolve 微任务后） */
async function waitForAuthSent(ws) {
  const deadline = Date.now() + 2000;
  while (ws.sent.length === 0 && Date.now() < deadline) {
    await new Promise((r) => setTimeout(r, 5));
  }
  assert.ok(ws.sent.length > 0, "auth frame should be sent");
}

/** 建立已连接 client（模拟 auth 完成） */
async function connectClient(client) {
  const p = client.ensureConnected();
  // 驱动 mock：等 ws 创建 → open → 收 auth → 回 auth_ok
  await waitForWs();
  currentMockWs.emit("open");
  await waitForAuthSent(currentMockWs);
  const authFrame = JSON.parse(currentMockWs.sent[0]);
  assert.strictEqual(authFrame.type, "auth");
  assert.strictEqual(authFrame.token, "seekrit-token");
  currentMockWs.emit("message", Buffer.from(JSON.stringify({ type: "auth_ok" })));
  await p;
  return currentMockWs;
}

beforeEach(() => {
  setupTempHome();
  currentMockWs = null;
});
afterEach(() => {
  teardownTempHome();
  currentMockWs = null;
});

test("ensureConnected: token 文件读取 + auth 首帧 + auth_ok", async () => {
  const client = new DaemonClient();
  await connectClient(client);
  assert.strictEqual(client.connected, true);
  assert.strictEqual(client._authFailed, false);
});

test("ensureConnected: token 文件缺失 → 拉起 daemon（spawn 参数正确 G28/G68/G125）", async () => {
  fs.rmSync(TOKEN_FILE(), { force: true });
  const client = new DaemonClient();
  // stub startDaemon：模拟拉起后写 token 文件
  let spawnCalls = null;
  client.startDaemon = async function () {
    spawnCalls = { python: this._findPython(), cwd: os.homedir() };
    fs.writeFileSync(TOKEN_FILE(), "seekrit-token");
  };
  await connectClient(client);
  assert.ok(spawnCalls, "startDaemon should be called");
  // ⚡ 这里不能断言「必须落在 .venv/bin/python」——那断言的是**本机恰好有没有 venv**，
  // 不是被测代码：`_findPython` 的契约是「可执行的 .venv 优先，其次 PATH 兜底」，
  // 在一棵没有 venv 的树里（干净 worktree、未 `uv sync` 的克隆）回退到 python3 正是
  // 正确行为，写成绝对路径断言却会报 red，把环境差异误报成代码缺陷（实测于 2026-09-21
  // 测量 #1495 落地树时命中：npm test 报 1 failed，实为 worktree 无 .venv）。
  // 契约本身由下面两条「自己建 root」的用例逐分支钉住。
  assert.ok(
    path.isAbsolute(spawnCalls.python)
      ? fs.existsSync(spawnCalls.python)
      : spawnCalls.python === "python3",
    `python=${spawnCalls.python}（应为存在的绝对路径，或 PATH 兜底的 python3）`,
  );
  assert.strictEqual(spawnCalls.cwd, os.homedir());
});

/** `.venv` 里解释器的平台路径（POSIX = bin/python，Windows = Scripts\python.exe）。 */
function venvPythonIn(root) {
  return process.platform === "win32"
    ? path.join(root, ".venv", "Scripts", "python.exe")
    : path.join(root, ".venv", "bin", "python");
}

/** 测试自建的假解释器：POSIX 上必须真的可执行（X_OK 是判据的一环）。 */
function writeExecutable(file) {
  fs.mkdirSync(path.dirname(file), { recursive: true });
  fs.writeFileSync(file, "#!/bin/sh\n");
  if (process.platform !== "win32") fs.chmodSync(file, 0o755);
}

test("_findPython: 树里有可执行的 .venv 解释器就用它（G59/G61/G126）", () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "emrg-venv-"));
  try {
    const expected = venvPythonIn(root);
    writeExecutable(expected);
    assert.strictEqual(new DaemonClient()._findPython(root), expected);
  } finally {
    fs.rmSync(root, { recursive: true, force: true });
  }
});

test("_findPython: 树里没有 .venv 就回退 PATH 的 python3，不算失败", () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "emrg-venv-"));
  try {
    assert.strictEqual(new DaemonClient()._findPython(root), "python3");
  } finally {
    fs.rmSync(root, { recursive: true, force: true });
  }
});

test("approval_request / approval_resolved：两帧都直达渲染层（rant 2026-09-29T15:52:38 后续）", async () => {
  // 提问帧与解析帧都不是 `command_result`：没人发过命令，`_resolvePending` 不得吞掉。
  // 解析帧若在这里被丢掉，renderer 的对话框就永远不关——提问早已结束，窗还开着。
  //
  // **载荷也必须整帧到达**，不只是「类型到达」：`timeout_seconds` 是 renderer 那条
  // 自有期限的唯一来源（它读不了 Python 的常量），而它从 daemon 到 renderer 要过这一跳。
  // 这一跳若把载荷重建——字段照抄、新字段漏掉——GUI 就回到「帧不来就永远持有死提问」，
  // 而两个套件都不变红：按下面两条命令各跑一次即可复现，所以这条断言不是装饰。
  //   cd emrg/gui && npm test
  //   cd emrg/gui/renderer && npx vitest run
  const client = new DaemonClient();
  const ws = await connectClient(client);
  const seen = [];
  client.onEvent((type, data) => seen.push([type, data]));
  const send = (obj) => ws.emit("message", Buffer.from(JSON.stringify(obj)));
  send({
    type: "approval_request",
    session_id: "s1",
    request_id: "appr-1",
    question: "widen?",
    // 故意用一个不会是客户端默认值的数：断言的就是「daemon 声明的那个数原样到达」，
    // 若某处自己造了一个期限，这个断言会红。
    timeout_seconds: 137,
  });
  send({ type: "approval_resolved", session_id: "s1", request_id: "appr-1", outcome: "timed_out" });
  assert.deepStrictEqual(
    seen.map(([t]) => t), ["approval_request", "approval_resolved"],
    "both frames must reach the renderer",
  );
  assert.strictEqual(seen[0][1].request_id, "appr-1");
  assert.strictEqual(seen[0][1].question, "widen?");
  assert.strictEqual(
    seen[0][1].timeout_seconds, 137,
    "the question frame must arrive whole: the renderer's own bound is read from this field",
  );
  assert.strictEqual(seen[1][1].request_id, "appr-1");
  assert.strictEqual(seen[1][1].outcome, "timed_out");
});

test("P2 deltaBatchMs: 批量合并 message_delta，终态前冲刷保序（rant 14:11）", async () => {
  const client = new DaemonClient({ deltaBatchMs: 16 });
  await connectClient(client);
  const seen = [];
  client.onEvent((type, data) => seen.push([type, data]));
  const send = (obj) => currentMockWs.emit("message", Buffer.from(JSON.stringify(obj)));
  const rid = "req-b";
  // 多条 delta → 不即时发（批量模式），16ms 后合并为一次 {chunks}
  send({ request_id: rid, content: "a", done: false, delta: true });
  send({ request_id: rid, content: "b", done: false, delta: true });
  assert.deepStrictEqual(seen.filter(([t]) => t === "message_delta"), [],
    "delta must not emit immediately in batch mode");
  await new Promise((r) => setTimeout(r, 40));
  const deltas = seen.filter(([t]) => t === "message_delta");
  assert.strictEqual(deltas.length, 1, "deltas batched into one message_delta");
  assert.ok(Array.isArray(deltas[0][1].chunks), "batched payload has chunks array");
  assert.strictEqual(deltas[0][1].chunks.length, 2);
});

test("P2 deltaBatchMs: done 终态到达 → 先冲刷残留 delta 再发 done（顺序保证）", async () => {
  const client = new DaemonClient({ deltaBatchMs: 1000 }); // 定时器远未到期
  await connectClient(client);
  const seen = [];
  client.onEvent((type, data) => seen.push([type, data]));
  const send = (obj) => currentMockWs.emit("message", Buffer.from(JSON.stringify(obj)));
  const rid = "req-c";
  send({ request_id: rid, content: "a", done: false, delta: true });
  send({ request_id: rid, content: "a", done: true, delta: false });
  // delta 必须出现在 done 之前（顺序保证：delta 不晚于终态）
  const idxDelta = seen.findIndex(([t]) => t === "message_delta");
  const idxDone = seen.findIndex(([t]) => t === "done");
  assert.ok(idxDelta >= 0, "delta flushed before done");
  assert.ok(idxDone > idxDelta, "done must come after flushed delta");
  assert.strictEqual(seen[idxDelta][1].chunks.length, 1);
});

test("P2 deltaBatchMs: cancelled 终态 → 冲刷残留 delta 再发 cancelled", async () => {
  const client = new DaemonClient({ deltaBatchMs: 1000 });
  await connectClient(client);
  const seen = [];
  client.onEvent((type, data) => seen.push([type, data]));
  const send = (obj) => currentMockWs.emit("message", Buffer.from(JSON.stringify(obj)));
  send({ request_id: "req-d", content: "x", done: false, delta: true });
  send({ type: "cancelled" });
  const types = seen.map(([t]) => t);
  assert.ok(types.indexOf("message_delta") < types.indexOf("cancelled"),
    "delta must be flushed before cancelled");
  assert.strictEqual(seen.find(([t]) => t === "message_delta")[1].chunks.length, 1);
});

test("P2 deltaBatchMs: 默认 0 = 每帧即时发（既有行为回归）", async () => {
  const client = new DaemonClient();
  await connectClient(client);
  const seen = [];
  client.onEvent((type, data) => seen.push([type, data]));
  const send = (obj) => currentMockWs.emit("message", Buffer.from(JSON.stringify(obj)));
  send({ request_id: "req-e", content: "a", done: false, delta: true });
  send({ request_id: "req-e", content: "b", done: false, delta: true });
  const deltas = seen.filter(([t]) => t === "message_delta");
  assert.strictEqual(deltas.length, 2, "default mode emits per frame");
  assert.ok(!Array.isArray(deltas[0][1].chunks), "default payload is the frame, not chunks");
});

test("P2 deltaBatchMs: close 冲刷残留 delta", async () => {
  const client = new DaemonClient({ deltaBatchMs: 1000 });
  await connectClient(client);
  const seen = [];
  client.onEvent((type, data) => seen.push([type, data]));
  const send = (obj) => currentMockWs.emit("message", Buffer.from(JSON.stringify(obj)));
  send({ request_id: "req-f", content: "y", done: false, delta: true });
  client.close();
  const deltas = seen.filter(([t]) => t === "message_delta");
  assert.strictEqual(deltas.length, 1, "close must flush pending delta");
  assert.strictEqual(deltas[0][1].chunks.length, 1);
});

test("P2 deltaBatchMs: error 终态 → 冲刷残留 delta 再发 error", async () => {
  const client = new DaemonClient({ deltaBatchMs: 1000 });
  await connectClient(client);
  const seen = [];
  client.onEvent((type, data) => seen.push([type, data]));
  const send = (obj) => currentMockWs.emit("message", Buffer.from(JSON.stringify(obj)));
  send({ request_id: "req-g", content: "z", done: false, delta: true });
  send({ error: "boom" });
  const types = seen.map(([t]) => t);
  assert.ok(types.indexOf("message_delta") < types.indexOf("error"),
    "delta must be flushed before error");
  assert.strictEqual(seen.find(([t]) => t === "message_delta")[1].chunks.length, 1);
});

test("P2 skipStart: token 文件缺失 → 抛错不拉起 daemon（connManager 独占 daemon 生命周期）", async () => {
  fs.rmSync(TOKEN_FILE(), { force: true });
  const client = new DaemonClient();
  let spawnCalls = 0;
  client.startDaemon = async function () {
    spawnCalls += 1;
    throw new Error("startDaemon must not be called with skipStart");
  };
  await assert.rejects(
    () => client.ensureConnected({ skipStart: true }),
    /daemon not running \(skipStart\): no token file/
  );
  assert.strictEqual(spawnCalls, 0, "startDaemon must never be called");
  assert.strictEqual(client.connected, false);
});

test("P2 skipStart: stale port + daemon 已死 → 抛错不重拉（不删文件不 spawn）", async () => {
  // 预写 token 文件（连接用常量端口，必然失败场景由 ws error 模拟）
  fs.writeFileSync(TOKEN_FILE(), "seekrit-token"); // 127.0.0.1:1 拒绝连接
  const client = new DaemonClient();
  // 端口探测 mock：端口不通 = daemon 死（rant 15:26:42 固定端口为准）
  const origConnect = net.connect;
  net.connect = (opts) => {
    const sock = new (require("node:events").EventEmitter)();
    sock.destroy = () => {};
    setTimeout(() => sock.emit("error", new Error("ECONNREFUSED")), 1);
    return sock;
  };
  try {
    // daemon 已死（端口不通）→ 旧路径会删文件重拉；skipStart 必须拒绝
    let spawnCalls = 0;
    client.startDaemon = async function () {
      spawnCalls += 1;
      throw new Error("startDaemon must not be called with skipStart");
    };
    const p = client.ensureConnected({ skipStart: true });
    await waitForWs();
    const firstWs = currentMockWs;
    firstWs.emit("error", new Error("connect ECONNREFUSED"));
    await assert.rejects(p, /daemon unreachable \(skipStart\)/);
    assert.strictEqual(spawnCalls, 0, "startDaemon must never be called");
    // token 文件保留（connManager 重启恢复依赖它判断 daemon 状态）
    assert.ok(fs.existsSync(TOKEN_FILE()), "port file must be kept");
    assert.strictEqual(client.connected, false);
  } finally {
    net.connect = origConnect;
  }
});

test("Phase4: _findDaemonExecutable 打包模式定位捆绑 emrgd（POSIX）", async () => {
  const client = new DaemonClient({ isPackaged: true });
  const exe = client._findDaemonExecutable();
  const expected = path.join(os.homedir(), ".emrg", "global", "install", "bin", process.platform === "win32" ? "emrgd.cmd" : "emrgd");
  assert.strictEqual(exe, expected);
  // #3172：分家后 installer 的落点是 ~/.emrg/global/install，旧拼写 ~/.emrg/install
  // 在宿主机上根本不存在 —— 断言两者分得开，这条守卫才不会再被旧拼写满足。
  assert.ok(exe.includes(path.join(".emrg", "global", "install", "bin")), `exe=${exe}`);
});

// ── #3172：安装树按「version.txt + bin/」认，一条推导喂三个调用点 ───────────────
// 实测（宿主机 2026-11-23 10:39）：~/.emrg/install 不存在，真树在
// ~/.emrg/global/install/{version.txt,bin,source,lib}；emrg-gui.log 记着
// `spawning packaged daemon: /Users/argszero/.emrg/install/bin/emrgd`，
// 点「重启生效」得到 `ModuleNotFoundError: No module named 'emrg'`。

test("#3172: version.txt + bin/ 都在的那棵树才是安装树，post-split 优先", () => {
  const post = path.join(os.homedir(), ".emrg", "global", "install");
  const pre = path.join(os.homedir(), ".emrg", "install");
  for (const dir of [post, pre]) {
    fs.mkdirSync(path.join(dir, "bin"), { recursive: true });
    fs.writeFileSync(path.join(dir, "version.txt"), dir === post ? "0.3.74" : "0.3.40");
  }
  assert.strictEqual(installedPrefix(), post, "两棵树都在时 installer 的落点赢");
  // 两半缺一不可：只剩 version.txt 的旧树不算安装树（upgrade.py:running_install_dir
  // 同一条规则 —— version.txt 单独匹配一个散落文件，bin/ 单独匹配一棵没版本的树）。
  fs.rmSync(post, { recursive: true, force: true });
  fs.rmSync(path.join(pre, "bin"), { recursive: true, force: true });
  assert.strictEqual(
    installedPrefix(),
    post,
    "半棵树不能被当成安装树；没有安装时给出 installer 的落点，而不是分家前的旧路径",
  );
});

test("#3172: 分家前装的树仍然认（~/.emrg/install）", () => {
  const pre = path.join(os.homedir(), ".emrg", "install");
  fs.mkdirSync(path.join(pre, "bin"), { recursive: true });
  fs.writeFileSync(path.join(pre, "version.txt"), "0.3.40");
  assert.strictEqual(installedPrefix(), pre);
  assert.ok(installedPythonPath().startsWith(pre + path.sep), installedPythonPath());
});

test("#3172: 解释器与 PYTHONPATH 都出自同一个前缀（宿主点重启用的就是它）", () => {
  const post = path.join(os.homedir(), ".emrg", "global", "install");
  const bin = path.join(post, "bin");
  fs.mkdirSync(bin, { recursive: true });
  fs.writeFileSync(path.join(post, "version.txt"), "0.3.74");
  const pyName = process.platform === "win32" ? "python.exe" : "python";
  const py = path.join(bin, pyName);
  fs.writeFileSync(py, "");
  if (process.platform !== "win32") fs.chmodSync(py, 0o755);
  assert.strictEqual(installedPython(), py, "安装树里的 python，而不是 PATH 的 python3");
  assert.strictEqual(
    installedPythonPath(),
    [path.join(post, "source"), path.join(post, "lib")].join(path.delimiter),
    "PYTHONPATH 指向同一个前缀 —— 上一个缺陷正是解释器与前缀指了两个地方",
  );
  const client = new DaemonClient({ isPackaged: true });
  assert.ok(client._findDaemonExecutable().startsWith(post + path.sep));
  assert.strictEqual(client._findInstalledPython(), py);
  assert.strictEqual(client._installedPythonPath(), installedPythonPath());
});

test("Phase4: isPackaged startDaemon 走捆绑 emrgd 分支（非 python -m）", async () => {
  const client = new DaemonClient({ isPackaged: true });
  // _findPython 只存在于源码分支；打包分支调用 _findDaemonExecutable。
  const exe = client._findDaemonExecutable();
  assert.ok(exe.endsWith("emrgd") || exe.endsWith("emrgd.cmd"), `exe=${exe}`);
  // 打包分支绝不能触达 _findPython：置为抛错，若被调用测试即失败。
  client._findPython = () => { throw new Error("_findPython must not be called in packaged mode"); };
  // _findDaemonExecutable 返回真实路径；真实 spawn 会执行该文件——用一个
  // 必然超时失败但能证明走了打包分支的方式：spawn 的 emrgd 不存在时 error 事件。
  // 更稳：stub isRunning 恒 false + 缩短等待，捕获 startDaemon 抛的超时错，
  // 说明它没有走 _findPython（否则直接抛上面的错）。
  client.isRunning = async () => false;
  const realSpawn = require("child_process").spawn;
  const childProcess = require("child_process");
  // daemon_client 顶层解构 { spawn }——只能替换 require.cache 中的模块导出。
  // 简化：monkey-patch childProcess.spawn 无法生效，改用 spy 模块缓存。
  // 这里直接验证：打包分支下 spawn 的 cmd 是 emrgd（通过临时替换模块再 require）。
  const cacheKey = require.resolve("../daemon_client.js");
  const originalModule = require.cache[cacheKey];
  delete require.cache[cacheKey];
  const origSpawn = require("child_process").spawn;
  let captured = null;
  require("child_process").spawn = (cmd, args, opts) => {
    captured = { cmd, args, opts };
    return { unref() {}, pid: 1234 };
  };
  let DaemonClientPackaged;
  try {
    DaemonClientPackaged = require("../daemon_client.js").DaemonClient;
    const c2 = new DaemonClientPackaged({ isPackaged: true });
    c2._findPython = () => { throw new Error("_findPython must not be called in packaged mode"); };
    c2.isRunning = async () => true;
    const child = await c2.startDaemon();
    assert.strictEqual(child.pid, 1234);
    assert.ok(captured, "spawn should be called");
    assert.ok(String(captured.cmd).endsWith("emrgd") || String(captured.cmd).endsWith("emrgd.cmd"), `cmd=${captured.cmd}`);
    assert.deepStrictEqual(captured.args, []);
    assert.strictEqual(captured.opts.detached, true);
  } finally {
    require("child_process").spawn = origSpawn;
    require.cache[cacheKey] = originalModule;
  }
});

test("G43 stale port: 连接失败（port 文件存在但拒绝）→ 删文件重拉", async () => {
  const client = new DaemonClient();
  // 端口探测 mock：端口不通 = daemon 死（rant 15:26:42 固定端口为准）
  const origConnect = net.connect;
  net.connect = (opts) => {
    const sock = new (require("node:events").EventEmitter)();
    sock.destroy = () => {};
    setTimeout(() => sock.emit("error", new Error("ECONNREFUSED")), 1);
    return sock;
  };
  try {
    let respawned = false;
    client.startDaemon = async function () {
      respawned = true;
      fs.writeFileSync(TOKEN_FILE(), "seekrit-token");
    };
    const p = client.ensureConnected();
    await waitForWs();
    const firstWs = currentMockWs;
    firstWs.emit("error", new Error("connect ECONNREFUSED"));
    // 重拉后创建第二个 ws → open → auth → auth_ok
    await waitForWs(() => currentMockWs !== firstWs);
    assert.ok(respawned, "startDaemon should respawn after stale port");
    assert.strictEqual(fs.existsSync(TOKEN_FILE()), true);
    assert.strictEqual(currentMockWs.url, "ws://127.0.0.1:" + EMRGD_PORT);
    currentMockWs.emit("open");
    await waitForAuthSent(currentMockWs);
    currentMockWs.emit("message", Buffer.from(JSON.stringify({ type: "auth_ok" })));
    await p;
    assert.strictEqual(client.connected, true);
  } finally {
    net.connect = origConnect;
  }
});

test("rant 15:26:42 加固：daemon 端口活着 → ws 失败不删 token 文件、不重拉", async () => {
  const client = new DaemonClient();
  // mock net.connect：端口通 = daemon 活着（固定端口 ground truth，不再读 emrgd.pid）
  const origConnect = net.connect;
  net.connect = (opts) => {
    const sock = new (require("node:events").EventEmitter)();
    sock.destroy = () => {};
    setTimeout(() => sock.emit("connect"), 1);
    return sock;
  };
  try {
    const tokenFile = TOKEN_FILE();
    fs.writeFileSync(tokenFile, "seekrit-token");
    assert.strictEqual(await client._daemonProcessAlive(), true, "端口通 → true");

    let respawned = false;
    client.startDaemon = async function () { respawned = true; };
    const p = client.ensureConnected();
    await waitForWs();
    const firstWs = currentMockWs;
    firstWs.emit("error", new Error("connect ECONNREFUSED"));
    // 守卫路径：不删文件、不重拉，直接抛"daemon unreachable (port alive)"
    await assert.rejects(p, /daemon unreachable \(port alive\)/);
    assert.strictEqual(fs.existsSync(tokenFile), true, "token 文件必须保留（daemon 还活着）");
    assert.strictEqual(respawned, false, "端口活着 → 不重拉 daemon（防风暴）");
  } finally {
    net.connect = origConnect;
  }
});

test("rant 15:26:42 加固：daemon 真死了（端口不通）→ 仍删文件重拉", async () => {
  const client = new DaemonClient();
  // mock net.connect：端口不通 = daemon 死了（pid 文件存在与否都不再影响判断）
  const origConnect = net.connect;
  net.connect = (opts) => {
    const sock = new (require("node:events").EventEmitter)();
    sock.destroy = () => {};
    setTimeout(() => sock.emit("error", new Error("ECONNREFUSED")), 1);
    return sock;
  };
  try {
    assert.strictEqual(await client._daemonProcessAlive(), false, "端口不通 → false");

    let respawned = false;
    client.startDaemon = async function () {
      respawned = true;
      fs.writeFileSync(TOKEN_FILE(), "seekrit-token");
    };
    const p = client.ensureConnected();
    await waitForWs();
    const firstWs = currentMockWs;
    firstWs.emit("error", new Error("connect ECONNREFUSED"));
    await waitForWs(() => currentMockWs !== firstWs);
    assert.ok(respawned, "真死 → 重拉 daemon");
    currentMockWs.emit("open");
    await waitForAuthSent(currentMockWs);
    currentMockWs.emit("message", Buffer.from(JSON.stringify({ type: "auth_ok" })));
    await p;
    assert.strictEqual(client.connected, true);
  } finally {
    net.connect = origConnect;
  }
});

test("rant 15:26:42：emrgd.pid 缺失/存在都不再是存活依据——固定端口为准", async () => {
  const client = new DaemonClient();
  const origConnect = net.connect;
  net.connect = (opts) => {
    const sock = new (require("node:events").EventEmitter)();
    sock.destroy = () => {};
    setTimeout(() => sock.emit("error", new Error("ECONNREFUSED")), 1);
    return sock;
  };
  try {
    // 即使 emrgd.pid 存在（指向当前活进程），端口不通 → 仍判死（pid 文件不参与判断）
    fs.writeFileSync(path.join(tmpHome, ".emrg", "emrgd.pid"), String(process.pid));
    assert.strictEqual(await client._daemonProcessAlive(), false, "端口不通 → false（pid 存在也无效）");
  } finally {
    net.connect = origConnect;
  }
});

test("rant 13:16:36 ⑤ spawn 节流：超 MAX_SPAWN_ATTEMPTS 后不再拉起 daemon", async () => {
  const client = new DaemonClient();
  let spawnCount = 0;
  // 镜像真实 startDaemon 的节流语义（检查上限 → 计数 +1 → spawn → 超时失败）
  client.startDaemon = async function () {
    if (this._spawnAttempts >= 3) {
      throw new Error("daemon failed to start after 3 attempts — please start it manually");
    }
    this._spawnAttempts += 1;
    spawnCount += 1;
    await new Promise((r) => setTimeout(r, 5));
    throw new Error("emrgd failed to start within 5.0s");
  };
  for (let i = 0; i < 3; i++) {
    await assert.rejects(client.startDaemon(), /emrgd failed to start within 5\.0s/);
  }
  assert.strictEqual(spawnCount, 3, "3 次尝试内每次都会真正 spawn");
  // 第 4 次：不再 spawn，直接抛节流错误
  await assert.rejects(client.startDaemon(), /after 3 attempts/);
  assert.strictEqual(spawnCount, 3, "超过上限后不再 spawn（防窗口/重试风暴）");
  assert.strictEqual(client._spawnAttempts, 3);
});

test("rant 13:16:36 ⑤ spawn 节流计数在成功连接后归零", async () => {
  const client = new DaemonClient();
  // 先失败一次（计数 +1），再成功 auth → 计数归零
  client.startDaemon = async function () {
    this._spawnAttempts += 1; // 镜像真实 startDaemon 的计数
    await new Promise((r) => setTimeout(r, 10));
    throw new Error("emrgd failed to start within 5.0s");
  };
  client.isRunning = async () => false;
  await assert.rejects(client.startDaemon(), /emrgd failed to start within 5\.0s/);
  assert.strictEqual(client._spawnAttempts, 1);
  // 恢复真实 startDaemon（token 文件已预写 → ensureConnected 直接 ws → auth_ok）
  delete client.startDaemon;
  const p = client.ensureConnected();
  await waitForWs();
  currentMockWs.emit("open");
  await waitForAuthSent(currentMockWs);
  currentMockWs.emit("message", Buffer.from(JSON.stringify({ type: "auth_ok" })));
  await p;
  assert.strictEqual(client.connected, true);
  assert.strictEqual(client._spawnAttempts, 0, "成功连接后 spawn 节流计数必须归零");
});

test("auth 失败（G88）：auth_ok 前 close → 停止自动重试", async () => {
  const client = new DaemonClient();
  const p = client.ensureConnected();
  await waitForWs();
  currentMockWs.emit("open");
  await waitForAuthSent(currentMockWs);
  currentMockWs.emit("close"); // auth 前断开
  await assert.rejects(p, /authentication failed/);
  assert.strictEqual(client._authFailed, true, "auth failed flag set → main 停止重连");
});

test("auth 超时（G142）：reject + _authFailed + ws.close + listener 清理", async () => {
  // 注入 30ms 短超时（生产默认 10s）——快速触发超时路径
  const client = new DaemonClient({ authTimeoutMs: 30 });
  const p = client.ensureConnected();
  await waitForWs();
  currentMockWs.emit("open");
  await waitForAuthSent(currentMockWs);
  // 不回 auth_ok 也不 close → 30ms 后 timer 触发
  await assert.rejects(p, /auth timeout/);
  assert.strictEqual(client._authFailed, true, "auth timeout → _authFailed（G88 停止重试）");
  // 超时后 ws 被 close（mock close 会 emit close → 但 listener 已清理，不会二次 reject）
  const ws = currentMockWs;
  const closeCbCount = (ws._listeners["close"] || []).length;
  assert.strictEqual(closeCbCount, 0, "close listener 已清理（防泄漏）");
  const msgCbCount = (ws._listeners["message"] || []).length;
  assert.strictEqual(msgCbCount, 0, "message listener 已清理（防泄漏）");
  // ws.close() 被调用（emit close 后无异常 = 清理生效）
  ws.emit("close");
});

test("坏 JSON 帧 → 忽略不崩（R53）", async () => {
  const client = new DaemonClient();
  await connectClient(client);
  const events = [];
  client.onEvent((t) => events.push(t));
  currentMockWs.emit("message", Buffer.from("{bad json"));
  currentMockWs.emit("message", Buffer.from("not json at all"));
  assert.deepStrictEqual(events, []);
  assert.strictEqual(client.connected, true);
});

test("ws close → disconnected 事件 + pending reject（G89/G90）", async () => {
  const client = new DaemonClient();
  await connectClient(client);
  const events = [];
  client.onEvent((t) => events.push(t));
  const pending = client.sendCommandAndWait("list_sessions", { cwd: tmpHome }, 5000);
  currentMockWs.emit("close");
  await assert.rejects(pending, /connection closed/);
  assert.ok(events.includes("disconnected"));
  assert.strictEqual(client.connected, false);
});

test("断连清 _currentStream（#338 回归：断连后无虚假 done）", async () => {
  const client = new DaemonClient();
  await connectClient(client);
  // 发起任务 → _currentStream 建立
  const rid = client.sendTask({ sessionId: "s_260803_1730_abcd1234", cwd: tmpHome, prompt: "hi" });
  assert.ok(client._currentStream, "_currentStream 已建立");
  assert.ok(client._currentStream.requestId === rid);
  const doneEvents = [];
  client.onEvent((t, d) => { if (t === "done") doneEvents.push(d); });
  // 断连 → clearActiveStream 清 _currentStream（#338）
  currentMockWs.emit("close");
  assert.strictEqual(client._currentStream, null, "断连后 _currentStream 被清（#338）");
  await new Promise((r) => setTimeout(r, 40));
  assert.deepStrictEqual(doneEvents, [], "断连后无虚假 done 事件");
});

test("sendTask payload（G32，无 stream 字段——rant 21:20:38）", async () => {
  const client = new DaemonClient();
  await connectClient(client);
  const rid = client.sendTask({ sessionId: "s_260803_1730_abcd1234", cwd: "/proj", prompt: "hello", images: null });
  const frame = JSON.parse(currentMockWs.sent.at(-1));
  assert.strictEqual(frame.type, "task");
  assert.strictEqual(frame.id, rid, "request_id 作为 id 字段");
  assert.strictEqual(frame.session_id, "s_260803_1730_abcd1234");
  assert.strictEqual(frame.cwd, "/proj");
  assert.strictEqual(frame.prompt, "hello");
    assert.strictEqual(frame.images, null);
  assert.strictEqual(frame.sandbox, "workspace-write", "rant 18:18：默认沙箱档位应随每条消息发送");
  assert.ok(frame.timestamp);
});

test("sendTask 外部预生成 requestId（G143）", async () => {
  const client = new DaemonClient();
  await connectClient(client);
  const outer = "s_260803_1730_outer1234";
  const rid = client.sendTask({ sessionId: "s_260803_1730_abcd1234", cwd: "/proj", prompt: "hi", requestId: outer });
  assert.strictEqual(rid, outer, "返回外部预生成 id");
  const frame = JSON.parse(currentMockWs.sent.at(-1));
  assert.strictEqual(frame.id, outer, "payload id 用外部预生成 id");
  assert.strictEqual(client._currentStream.requestId, outer, "_setCurrentStream 用外部 id（send 前自有流标记）");
});

test("sendCommand payload + cancel 无多余字段（G24）", async () => {
  const client = new DaemonClient();
  await connectClient(client);
  client.sendCommand("cancel");
  const frame = JSON.parse(currentMockWs.sent.at(-1));
  assert.deepStrictEqual(frame, { type: "cancel" });
  client.sendCommand("set_model", { model: "gpt-4o" });
  const f2 = JSON.parse(currentMockWs.sent.at(-1));
  assert.deepStrictEqual(f2, { type: "set_model", model: "gpt-4o" });
});

test("sendCommand 帧形状：set_config 的三个键与 type 同级（v0.3.107）", async () => {
  // The daemon reads `set`/`unset`/`profile` off the frame itself, the way it reads
  // `put_profile`'s `name`/`body`. A nested `payload` is the shape it does not read, and with
  // that shape every save from this client was answered `bad_request` while the frame looked
  // right here (measured 2026-12-13, v0.3.106).
  const client = new DaemonClient();
  await connectClient(client);
  client.sendCommand("set_config", {
    profile: "default",
    set: { "llm.model": "m" },
    unset: ["llm.temperature"],
  });
  const frame = JSON.parse(currentMockWs.sent.at(-1));
  assert.deepStrictEqual(frame, {
    type: "set_config",
    profile: "default",
    set: { "llm.model": "m" },
    unset: ["llm.temperature"],
  });
});

test("sendCommand 帧形状：payload 带 type 字段不覆盖消息类型（rant 2026-08-14T21:48）", async () => {
  // task CRUD payload 含任务类型字段 type（如 "evolution"）——消息类型必须保留，
  // 否则 daemon 路由失败返回 unknown message type，GUI 保存无响应。
  const client = new DaemonClient();
  await connectClient(client);
  client.sendCommand("task_create", { type: "evolution", name: "t1", agent: "p1" });
  const frame = JSON.parse(currentMockWs.sent.at(-1));
  assert.strictEqual(frame.type, "task_create", "wire 消息类型必须保留，不被 payload 的 type 覆盖");
  assert.strictEqual(frame.name, "t1");
  assert.strictEqual(frame.type, "task_create");
});

test("帧分类（G21+G58）：各帧事件分发正确", async () => {
  const client = new DaemonClient();
  await connectClient(client);
  const seen = [];
  client.onEvent((type, data) => seen.push([type, data]));

  const send = (obj) => currentMockWs.emit("message", Buffer.from(JSON.stringify(obj)));
  const rid = "req-1";
  send({ type: "tool_start", request_id: rid, tool_name: "bash", tool_call_id: "tc1", arguments: {} });
  send({ type: "tool_end", request_id: rid, tool_name: "bash", tool_call_id: "tc1", content: "out", error: false });
  send({ request_id: rid, content: "hi", done: false, delta: true });
  send({ request_id: rid, content: "hi", done: true, delta: false });
  send({ type: "cancelled" });
  send({ error: "boom" });
  send({ identity: { instance_id: "i1" }, uptime_seconds: 10, evolution_count: 3, model: "m1" });
  send({ type: "sessions_list", sessions: [] });
  send({ type: "files_list", path: "/tmp", entries: [] }); // 右栏工作区 P1：list_result 白名单
  send({ type: "resume_result", session_id: "s1" });
  send({ type: "model_set", model: "m2" });
  send({ type: "session_deleted", session_id: "s1" });
  // 会话级模型切换的回帧（host request 2026-12-14, GUI half）：daemon 给会话作用域
  // 的 `set_model` 回的是这个名字，不是 `model_set`。
  send({ type: "session_model_set", session_id: "s1", model: "big", inherits_global: false });

  const types = seen.map(([t]) => t);
  assert.deepStrictEqual(types, [
    "tool_started", "tool_finished", "message_delta", "group_cleared", "done", "cancelled", "error", "pong",
    "list_result", "list_result", "command_result", "command_result", "command_result",
    "session_model_set",
  ]);
  // pong 帧数据
  const pong = seen.find(([t]) => t === "pong")[1];
  assert.strictEqual(pong.identity.instance_id, "i1");
  assert.strictEqual(pong.uptime_seconds, 10);
  assert.strictEqual(pong.model, "m1");
  // resume_result/model_set/session_deleted 落 command_result
  const cmd = seen.filter(([t]) => t === "command_result");
  assert.strictEqual(cmd.length, 3);
});

test("session_model_set 的拒绝帧（带 error）→ 仍走模型这一面，不落进通用 error 流", async () => {
  // daemon 对「给了 session_id 却没给 cwd」的拒绝，回的就是 `session_model_set`
  // 这个名字（`_handle_set_model`）。它必须在 `frame.error` 兜底**之前**被认领：
  // 否则宿主点了一下模型，看到的是一条来路不明的全局错误，而那一行芯片什么也没说。
  const client = new DaemonClient();
  await connectClient(client);
  const seen = [];
  client.onEvent((type, data) => seen.push([type, data]));

  currentMockWs.emit("message", Buffer.from(JSON.stringify({
    type: "session_model_set",
    session_id: "s1",
    error: "set_model with a session_id requires cwd as well",
  })));

  assert.deepStrictEqual(seen.map(([t]) => t), ["session_model_set"]);
  assert.strictEqual(seen[0][1].error, "set_model with a session_id requires cwd as well");
});

test("sendSetSessionModel：会话作用域的 set_model 带 session_id 与 cwd，且不等回帧", async () => {
  // 「跟随全局」发的是空模型名——daemon 把它存成**没有选择**。这条载荷上少了
  // session_id 或 cwd，daemon 就会去改全局模型：一次点击动了所有会话。
  const client = new DaemonClient();
  await connectClient(client);

  client.sendSetSessionModel({ sessionId: "s1", cwd: "/p/emrg", model: "big" });
  client.sendSetSessionModel({ sessionId: "s1", cwd: "/p/emrg", model: "" });

  const sent = currentMockWs.sent
    .map((s) => JSON.parse(s))
    .filter((f) => f.type === "set_model"); // 连接自己先发 auth 首帧，它不是这次点击的载荷
  assert.deepStrictEqual(sent[0], { type: "set_model", session_id: "s1", cwd: "/p/emrg", model: "big" });
  assert.deepStrictEqual(sent[1], { type: "set_model", session_id: "s1", cwd: "/p/emrg", model: "" });
  // fire-and-forget：回帧就是事件本身，挂进 `_pending` 会在渲染层看到之前把它吃掉。
  assert.strictEqual(client._pending.size, 0);
});

test("#2982：有人 await 时 resume_result 仍然到达渲染层（等待者与渲染层都要）", async () => {
  // 一次真实的「打开一个已经在跑的会话」：`conn-manager` 先 await `resume_session`，
  // daemon 回带 `meta.turn` 快照的 `resume_result`，主进程再把它转给渲染层。这一帧
  // 被 `_resolvePending` 认领之后还必须照发：认领只说明等待者拿到了，不说明渲染层
  // 用不着。此前认领直接 return，于是 daemon 的轮开始时刻（计时器的唯一来源，中途
  // 打开的会话没有 `turn_start` 可听）只留在主进程一行日志里，GUI 的计时器起不来、
  // 格子里也不显示「正在运行」——同一帧的去向取决于此刻是否恰好有人在 await。
  const client = new DaemonClient();
  await connectClient(client);
  const seen = [];
  client.onEvent((type, data) => seen.push([type, data]));

  const meta = { turn: { running: true, started_at: 1756785600.5 } };
  const pending = client.sendCommandAndWait("resume_session", { session_id: "s1", cwd: tmpHome }, 2000);
  await new Promise((r) => setTimeout(r, 10));
  currentMockWs.emit("message", Buffer.from(JSON.stringify({ type: "resume_result", session_id: "s1", meta })));

  // ① 等待者仍然拿到这一帧——补发不是改嫁
  const resolved = await pending;
  assert.strictEqual(resolved.type, "resume_result");
  assert.deepStrictEqual(resolved.meta, meta);

  // ② 渲染层也拿到：命令结果事件、原样的 type 与快照
  const cmd = seen.filter(([t]) => t === "command_result");
  assert.strictEqual(cmd.length, 1, "一帧只转发一次");
  assert.strictEqual(cmd[0][1].type, "resume_result");
  assert.deepStrictEqual(cmd[0][1].meta.turn, meta.turn);

  // ③ 反面：名单外的类型不顺手转发。`rewind_result` 由 `main.js` 自己补发，
  //    这里再发一遍就是渲染两遍。
  const p2 = client.sendCommandAndWait("rewind_session", { session_id: "s1", cwd: tmpHome, record_index: 0 }, 2000);
  await new Promise((r) => setTimeout(r, 10));
  currentMockWs.emit("message", Buffer.from(JSON.stringify({ type: "rewind_result", session_id: "s1", ok: true })));
  await p2;
  assert.strictEqual(seen.filter(([t]) => t === "command_result").length, 1, "名单外的类型不得被转发");
});

test("#2351：rewind_result 帧转发（另一个客户端改写本会话历史时的重载信号）", async () => {
  // 同一个缝（`_classify` 兜底只记日志、不发事件），但两头都要看：daemon 现在把
  // `rewind_result` 广播给订阅该会话的每个连接，改写的是同一份 `history.jsonl`——
  // 中间层不转发，别的客户端做的那次 rewind 在 GUI 里就是「什么都没发生」，屏幕继续
  // 显示一份已经不存在于磁盘的历史。自己那次由主进程转发（`main.js`），不走这里。
  const warned = [];
  const client = new DaemonClient({ logger: { info: () => {}, warn: (m) => warned.push(m) } });
  await connectClient(client);
  const seen = [];
  client.onEvent((type, data) => seen.push([type, data]));

  const send = (obj) => currentMockWs.emit("message", Buffer.from(JSON.stringify(obj)));
  const frame = {
    type: "rewind_result",
    session_id: "s1",
    ok: true,
    record_index: 2,
    kept_count: 2,
    removed_count: 1,
    removed: [{ record_index: 2, kind: "message", role: "assistant" }],
  };
  send(frame);

  // ① 按原名转发 —— 渲染层 switch 的就是这个名字
  assert.deepStrictEqual(seen.map(([t]) => t), ["rewind_result"]);
  // ② 负载原样带过去：删哪几行由渲染层决定，中间层不做二次解释
  assert.strictEqual(seen[0][1].session_id, "s1");
  assert.deepStrictEqual(seen[0][1].removed, frame.removed);
  assert.strictEqual(seen[0][1].kept_count, 2);
  // ③ 不再落入兜底
  assert.deepStrictEqual(warned.filter((m) => m.includes("unknown frame")), []);
});

test("rant 2026-09-30T09:47:11：turn_start/turn_end 广播转发（GUI 会话计时基准）", async () => {
  // 这个 bug 的形状是「daemon 发了、渲染层要了、中间层丢了」：`turn_start`/`turn_end`
  // 落进 `_classify` 的兜底分支，只记日志、不发事件 —— 于是 `daemonBridge.ts` 的
  // `case "turn_start"/"turn_end"` 永不触发，会话计时既起不来也清不掉。
  // 实测（`~/.emrg/emrg-gui.log`）：turn_start 丢 703、turn_end 丢 704。
  // 守卫就放在断掉的那道缝上（`_classify`），所以假 logger 的 warn 是断言的一半。
  const warned = [];
  const client = new DaemonClient({ logger: { info: () => {}, warn: (m) => warned.push(m) } });
  await connectClient(client);
  const seen = [];
  client.onEvent((type, data) => seen.push([type, data]));

  const send = (obj) => currentMockWs.emit("message", Buffer.from(JSON.stringify(obj)));
  const STARTED = 1756785600.5;
  send({ type: "turn_start", session_id: "s1", started_at: STARTED });
  send({ type: "turn_end", session_id: "s1" });

  // ① 按原名转发 —— 渲染层 switch 的就是这两个名字
  assert.deepStrictEqual(seen.map(([t]) => t), ["turn_start", "turn_end"]);
  // ② 负载原样带过去：秒 → 毫秒的换算在渲染层，中间层不做二次解释
  assert.strictEqual(seen[0][1].started_at, STARTED);
  assert.strictEqual(seen[0][1].session_id, "s1");
  assert.strictEqual(seen[1][1].session_id, "s1");
  // ③ 不再落入兜底（「只记日志、不发事件」正是本 bug 的形状）
  assert.deepStrictEqual(warned.filter((m) => m.includes("unknown frame")), []);
});

test("issue #2959：turn_progress 帧转发（状态带的轮次与 token 读数）", async () => {
  // 与 turn_start 同一个形状的缝：daemon 在每一轮开头广播它，渲染层的
  // `case "turn_progress"` 是唯一读者，而这一层按**点名**的类型转发 —— 不点名就落进
  // 兜底，只记一行日志、不发事件。状态带于是永远显示 «—»，可 daemon 明明每一轮
  // 都说了。守卫放在断掉的这道缝上，所以假 logger 的 warn 是断言的一半。
  const warned = [];
  const client = new DaemonClient({ logger: { info: () => {}, warn: (m) => warned.push(m) } });
  await connectClient(client);
  const seen = [];
  client.onEvent((type, data) => seen.push([type, data]));

  const send = (obj) => currentMockWs.emit("message", Buffer.from(JSON.stringify(obj)));
  send({ type: "turn_progress", session_id: "s1", request_id: "r1", round: 2, tokens: 1843 });

  // ① 按原名转发 —— 渲染层 switch 的就是这个名字
  assert.deepStrictEqual(seen.map(([t]) => t), ["turn_progress"]);
  // ② 负载原样带过去：轮次与 token 由 daemon 算，中间层不二次解释
  assert.strictEqual(seen[0][1].round, 2);
  assert.strictEqual(seen[0][1].tokens, 1843);
  // ③ 不再落入兜底
  assert.deepStrictEqual(warned.filter((m) => m.includes("unknown frame")), []);
});

test("compact_result 广播转发（宿主 2026-12-18）：按原名发事件，不再落未知帧兜底", async () => {
  // 同一条缝上的又一个成员：daemon 把压缩结果 `_broadcast` 给订阅该会话的每个连接
  // （`_handle_compact`、自动压缩的进度通知与完成）。渲染层按 TUI 的语义给它落一行
  // 系统提示。中间层此前没有分支：实测（`~/.emrg/emrg-gui.log`，2026-12-18）
  // `unknown frame type=compact_result` 8543 行，而兜底那一行打印整帧 —— `summary`
  // 是压缩摘要全文，GUI 日志被这一个类型撑大。
  const warned = [];
  const client = new DaemonClient({ logger: { info: () => {}, warn: (m) => warned.push(m) } });
  await connectClient(client);
  const seen = [];
  client.onEvent((type, data) => seen.push([type, data]));

  const send = (obj) => currentMockWs.emit("message", Buffer.from(JSON.stringify(obj)));
  send({
    type: "compact_result", session_id: "s1", messages_compacted: 12,
    summary: "the earlier turns, summarised", auto: true,
  });

  // ① 按原名转发 —— 渲染层 switch 的就是这个名字
  assert.deepStrictEqual(seen.map(([t]) => t), ["compact_result"]);
  // ② 负载原样带过去：跳过进度通知的判据（`auto` + `messages_compacted`）在渲染层
  assert.strictEqual(seen[0][1].messages_compacted, 12);
  assert.strictEqual(seen[0][1].auto, true);
  assert.strictEqual(seen[0][1].session_id, "s1");
  // ③ 不再落入兜底（那一行会把整帧写进日志）
  assert.deepStrictEqual(warned.filter((m) => m.includes("unknown frame")), []);
});

test("rant 2026-10-09T09:43:39：sandbox_roots 帧转发（GUI 的额外可写根，含拒绝帧）", async () => {
  // 与 turn_start 同一个形状的缝：daemon 广播、渲染层有 case、中间层把它丢进兜底。
  // 这里多一层理由：拒绝也是这**同一个** type（daemon 对三种 op、两条路径都回
  // `sandbox_roots`），所以「转发」必须覆盖拒绝帧，否则被拒的路径在 GUI 里无声无息。
  const warned = [];
  const client = new DaemonClient({ logger: { info: () => {}, warn: (m) => warned.push(m) } });
  await connectClient(client);
  const seen = [];
  client.onEvent((type, data) => seen.push([type, data]));

  const send = (obj) => currentMockWs.emit("message", Buffer.from(JSON.stringify(obj)));
  send({ type: "sandbox_roots", session_id: "s1", op: "add", roots: ["/tmp/scratch"], notice: null });
  send({ type: "sandbox_roots", session_id: "s1", op: "add", roots: [], error: "refusing '/': the filesystem root" });
  send({ type: "sandbox_roots", session_id: "s1", op: "list", roots: ["/tmp/scratch"] });

  assert.deepStrictEqual(seen.map(([t]) => t), ["sandbox_roots", "sandbox_roots", "sandbox_roots"]);
  // 负载原样带过去：路径的规范化与裁定是 daemon 的事，中间层不二次解释。
  assert.deepStrictEqual(seen[0][1].roots, ["/tmp/scratch"]);
  assert.strictEqual(seen[0][1].op, "add");
  assert.strictEqual(seen[1][1].error, "refusing '/': the filesystem root");
  assert.strictEqual(seen[2][1].op, "list");
  assert.deepStrictEqual(warned.filter((m) => m.includes("unknown frame")), []);
});

test("会话邮箱：inbox 帧转发（渲染层的排队标记靠它整条重画）", async () => {
  // 与 turn_start / sandbox_roots 同一个形状的缝：daemon 广播、渲染层有 case、
  // 中间层不认就把它丢进兜底。渲染层 daemonBridge.ts 的 `case "inbox"` 照这一帧
  // 整份替换本会话的收件箱并重画每一行的排队标记（design §03）；这一层按名字转发，
  // 转发名单里没有它，标记就永远不会出现（#2189 的同一类断点，只是帧换了名字）。
  const warned = [];
  const client = new DaemonClient({ logger: { info: () => {}, warn: (m) => warned.push(m) } });
  await connectClient(client);
  const seen = [];
  client.onEvent((type, data) => seen.push([type, data]));

  const send = (obj) => currentMockWs.emit("message", Buffer.from(JSON.stringify(obj)));
  send({
    type: "inbox",
    session_id: "s1",
    queue: [{ request_id: "r1", position: 2, preview: "hello there" }],
    dropped: 1,
  });

  // ① 按原名转发 —— 渲染层 switch 的就是这个名字
  assert.deepStrictEqual(seen.map(([t]) => t), ["inbox"]);
  // ② 负载原样带过去：位置、预览、丢了几条都由渲染层读，中间层不二次解释
  assert.deepStrictEqual(seen[0][1].queue, [{ request_id: "r1", position: 2, preview: "hello there" }]);
  assert.strictEqual(seen[0][1].dropped, 1);
  // ③ 不再落入兜底（「只记日志、不发事件」正是本 bug 的形状）
  assert.deepStrictEqual(warned.filter((m) => m.includes("unknown frame")), []);
});

test("disconnected 帧按原名转发给渲染层，不落兜底日志（issue #3492）", async () => {
  // 远端的流一断就发这一帧（`relay.py::_tell_client_dropped`），它是「那边不再跑了」的
  // 唯一陈述。中间层此前没有它的分支 ⇒ 落进兜底只记一行 warning、不发事件，渲染层那个
  // 早就写好的 `case "disconnected"` 因而不可达，于是远端答完十六分钟后本机那一行还写着
  // `Running [25:54]`，工具卡一直转圈（本机日志 38 行 `unknown frame type=disconnected`）。
  const warned = [];
  const client = new DaemonClient({ logger: { info: () => {}, warn: (m) => warned.push(m) } });
  await connectClient(client);
  const seen = [];
  client.onEvent((type, data) => seen.push([type, data]));

  const send = (obj) => currentMockWs.emit("message", Buffer.from(JSON.stringify(obj)));
  send({ type: "disconnected", session_id: "remote|m_261224_1746_2650ea89|ios-app-task" });

  // ① 按原名转发 —— 渲染层 switch 的就是这个名字
  assert.deepStrictEqual(seen.map(([t]) => t), ["disconnected"]);
  // ② 自带的 session_id 原样带过去：`frame-route.js` 按它把帧落到对的会话桶
  assert.strictEqual(seen[0][1].session_id, "remote|m_261224_1746_2650ea89|ios-app-task");
  // ③ 不再落入兜底（「只记日志、不发事件」正是本 bug 的形状）
  assert.deepStrictEqual(warned.filter((m) => m.includes("unknown frame")), []);
});

test("旧的队列帧名已退场：五个名字都不再转发，只落兜底日志", async () => {
  // `task_queued` / `steer_committed` / `queued_requeue` / `queued_cancelled` /
  // `queue_changed` 都被 `inbox` 取代，daemon 不再广播它们。客户端这边不留兼容分支：
  // 中间层转发名单里没有这五个名字，渲染层的五个旧 case 也一起删了 —— 这一条钉住
  // 「转发名单里确实没有它们」，免得哪天有人把旧名字加回去、让一条不存在的帧重新有声明。
  const warned = [];
  const client = new DaemonClient({ logger: { info: () => {}, warn: (m) => warned.push(m) } });
  await connectClient(client);
  const seen = [];
  client.onEvent((type, data) => seen.push([type, data]));

  const send = (obj) => currentMockWs.emit("message", Buffer.from(JSON.stringify(obj)));
  for (const type of ["task_queued", "steer_committed", "queued_requeue", "queued_cancelled", "queue_changed"]) {
    send({ type, session_id: "s1" });
  }
  assert.deepStrictEqual(seen, []);
  for (const type of ["task_queued", "steer_committed", "queued_requeue", "queued_cancelled", "queue_changed"]) {
    assert.ok(warned.some((m) => m.includes(`unknown frame type=${type}`)), `${type} 应落兜底日志`);
  }
});

test("withdraw_message 命令用 inbox_withdrawn 回答（命令名与回执名不同，靠映射表配对）", async () => {
  // 缺这张表里的那一行，客户端会按命令名等一个永不出现的帧，删除按钮等满超时后报失败，
  // 而信其实早就撤掉了（issue #3204 的同一类，帧名换了）。
  const client = new DaemonClient({ logger: { info: () => {}, warn: () => {} } });
  await connectClient(client);
  const p = client.sendCommandAndWait("withdraw_message", { session_id: "s1", request_id: "r1" }, 2000);
  currentMockWs.emit("message", Buffer.from(JSON.stringify({
    type: "inbox_withdrawn",
    session_id: "s1",
    request_id: "r1",
    ok: true,
    changed: true,
    queue: [],
  })));
  const frame = await p;
  assert.strictEqual(frame.type, "inbox_withdrawn");
  assert.strictEqual(frame.changed, true);
});

// ── `_broadcast` 载荷的切分与类型推导 ────────────────────────
// 从生产者读：把 `daemon.py` 里每个 `_broadcast(...)` 调用的实参列表原样切出来，
// 再从里面取 `type`。**切分必须按括号配平**，不能用「不含花括号的段」那种正则：
// `\{([^{}]*)\}` 在载荷里第一个 `{` 就停（f-string 替换字段、嵌套字典都算），
// 实测漏掉 5 个（共 35 个）调用点 —— 而漏掉的正是这条守卫声称覆盖的对象。
function broadcastPayloads(daemonPy) {
  const out = [];
  const re = /_broadcast\(/g;
  let m;
  while ((m = re.exec(daemonPy)) !== null) {
    const before = daemonPy.slice(Math.max(0, m.index - 20), m.index);
    if (/(async\s+)?def\s+$/.test(before)) continue; // 方法自身的签名不是调用
    let depth = 0;
    let j = m.index + m[0].length - 1; // 指向 '('
    for (; j < daemonPy.length; j += 1) {
      const c = daemonPy[j];
      if (c === "(") depth += 1;
      else if (c === ")") {
        depth -= 1;
        if (depth === 0) break;
      }
    }
    out.push(daemonPy.slice(m.index, j + 1));
  }
  return out;
}

// `_broadcast(` 的出现次数，减去方法签名那一处 —— 切分结果的条数必须等于它。
function broadcastCallCount(daemonPy) {
  const all = (daemonPy.match(/_broadcast\(/g) || []).length;
  const defs = (daemonPy.match(/(async\s+)?def\s+_broadcast\s*\(/g) || []).length;
  return all - defs;
}

function broadcastFrameTypes(daemonPy) {
  const types = new Set();
  for (const source of broadcastPayloads(daemonPy)) {
    const t = /"type":\s*f?"([a-z_]+)"/.exec(source);
    if (t) types.add(t[1]);
  }
  return types;
}

test("守卫：daemon `_broadcast` 的每一种帧类型，中间层要么转发、要么在豁免表里具名", async () => {
  // 这条缝已经断过三次（turn_start/turn_end → #2189 的 task_queued/steer_committed
  // → 同类的 queued_requeue/queued_cancelled；它们现在都并成了 `inbox` / `user_message`），
  // 每次都靠「有人注意到日志」才发现。
  // 一次一例的测试挡不住第四例，所以这里不比对手抄的名单，而是**从生产者读**：
  // 解析 `emrg/server/daemon.py` 里每个 `_broadcast(..., {...})` 载荷的 `type`，
  // 逐个喂给连着 mock ws 的 DaemonClient，任何落进兜底的类型都必须在这张豁免表里
  // 具名并给出理由 —— 否则断言失败。
  //
  // 手抄的名单本身就是一种读数（漏项与重名同样看不见），所以这份类型集合是**推导**
  // 出来的，不是写死的；下面第一条断言兜住推导本身失败（解析不到东西时不能算通过），
  // 第二条兜住推导**漏读**（切分漏掉调用点时，少读的那几个正是它该覆盖的）。
  const daemonPy = fs.readFileSync(
    path.join(__dirname, "..", "..", "server", "daemon.py"), "utf8");
  const payloads = broadcastPayloads(daemonPy);
  const broadcastTypes = broadcastFrameTypes(daemonPy);
  // ① 被测对象非空：解析坏了要让本测试红，而不是静默地「全都没问题」。
  //    门槛是量出来的，不是拍的：2026-12-24 实测 9 种 —— 旧的五个队列帧
  //    （task_queued / steer_committed / queued_requeue / queued_cancelled /
  //    queue_changed）并成了 `inbox`，所以它从 13 降到 9。
  assert.ok(broadcastTypes.size >= 9,
    `只从 daemon.py 解析出 ${broadcastTypes.size} 种广播帧 —— 解析式失效了，本次测量无效`);
  // ①b 切分不许漏读：每一个 `_broadcast(...)` 调用都要切出来（漏掉的那些＝守卫的
  //     盲区，读不到就永远不会被判定，于是第四例照样能溜过去）
  assert.strictEqual(payloads.length, broadcastCallCount(daemonPy),
    `从 daemon.py 切出 ${payloads.length} 段调用，文件里有 ${broadcastCallCount(daemonPy)} 个 —— 切分漏掉了调用点`);

  // ② 中间层**故意**不转发给渲染层的类型。每条都要写清理由：渲染层没有 case 的
  //    （TUI 独有）、或本就是别的会话命令的回执。写进这里＝承认它会被兜底记一行。
  const NOT_FORWARDED = {
    // 曾在此处、现在都已按原名转发的两条：
    //   - `compact_result`：渲染层新增 `case "compact_result"`（宿主 2026-12-18），
    //     原来「渲染层无 case」的理由不再成立 —— 豁免留着就是名单说谎，④ 会当场变红。
    //   - `user_message`：「TUI 独有」—— rant 2026-10-17T10:03:08 之后它是渲染层给
    //     用户行补时刻的唯一来源（`daemonBridge.ts` 的 `case "user_message"`）。
  };

  const warned = [];
  const client = new DaemonClient({ logger: { info: () => {}, warn: (m) => warned.push(m) } });
  await connectClient(client);
  const send = (obj) => currentMockWs.emit("message", Buffer.from(JSON.stringify(obj)));
  for (const type of broadcastTypes) send({ type, session_id: "s1" });

  const dropped = [...broadcastTypes]
    .filter((t) => warned.some((m) => m.includes(`unknown frame type=${t}`)));
  // ③ 落进兜底的类型必须全部在豁免表里具名 —— 第四例会在这里失败
  assert.deepStrictEqual(dropped.filter((t) => !(t in NOT_FORWARDED)), []);
  // ④ 豁免表不许腐烂：写进去的类型必须确实还被丢着（转发后又忘了删＝名单说谎）
  assert.deepStrictEqual(
    Object.keys(NOT_FORWARDED).filter((t) => !dropped.includes(t)), []);
});

test("守卫的载荷切分按花括号配平：带 f-string 的载荷里，帧类型也看得见", () => {
  // 反向臂。`\{([^{}]*)\}` 这类正则在载荷里第一个 `{` 处就停，因此**看不见**载荷里
  // 带 f-string 替换字段的调用点 —— 实测 master 上漏 5 个（共 35 个），漏掉的恰好是
  // 这条守卫声称覆盖的对象：daemon.py 里 `f"...{self._max_tool_rounds}..."` 这种写法。
  // 这条臂在旧正则下必红（切出来的是空集），钉住「按配平切」这个性质本身。
  const withFstring = [
    "await self._broadcast(session_id, {",
    '    "type": "fstring_frame",',
    '    "content": f"rounds={self._max_tool_rounds}",',
    "})",
  ].join("\n");
  assert.deepStrictEqual([...broadcastFrameTypes(withFstring)], ["fstring_frame"]);
  assert.strictEqual(broadcastPayloads(withFstring).length, 1);

  // 正向方向的反面：切出来的载荷没有 `type`（`done` 形状）时，不许凭空造出一个类型 ——
  // 「读得更多」不能变成「编得更多」，否则豁免表会开始收到不存在的名字。
  const typeless = 'await self._broadcast(session_id, {"done": True, "content": f"{n}"})';
  assert.deepStrictEqual([...broadcastFrameTypes(typeless)], []);
  assert.strictEqual(broadcastPayloads(typeless).length, 1);

  // 方法签名不是调用：不能被算进切分结果（否则 ①b 的等式永远差一，或反过来掩盖漏读）
  const defOnly = "    async def _broadcast(self, session_id: str, data: dict) -> None:";
  assert.strictEqual(broadcastPayloads(defOnly).length, 0);
  assert.strictEqual(broadcastCallCount(defOnly), 0);
});

test("sendSetSandboxRoots：帧形状与 daemon 的 op 词表一致（缺 path 也发空串）", async () => {
  const client = new DaemonClient();
  await connectClient(client);
  client.sendSetSandboxRoots({ sessionId: "s1", cwd: "/w", op: "add", path: "/tmp/a" });
  assert.deepStrictEqual(JSON.parse(currentMockWs.sent.at(-1)), {
    type: "set_sandbox_roots", session_id: "s1", cwd: "/w", op: "add", path: "/tmp/a",
  });
  client.sendSetSandboxRoots({ sessionId: "s1", cwd: "/w", op: "list" });
  assert.deepStrictEqual(JSON.parse(currentMockWs.sent.at(-1)), {
    type: "set_sandbox_roots", session_id: "s1", cwd: "/w", op: "list", path: "",
  });
});

test("兜底日志以 type= 开头——下次可 grep 计数，不必从截断 JSON 里抠类型", async () => {
  const warned = [];
  const client = new DaemonClient({ logger: { info: () => {}, warn: (m) => warned.push(m) } });
  await connectClient(client);
  const send = (obj) => currentMockWs.emit("message", Buffer.from(JSON.stringify(obj)));
  // 别的会话发出的命令回执：daemon 广播给全部订阅者（daemon.py:1518），
  // 本连接既不认领也不该转发 —— 落到兜底是**预期**的，但它必须留痕。
  send({ type: "templates_list", templates: [] });
  // 连 type 都没有的帧（老 `error` FIFO 之外的裸帧）：也要能说出是哪种
  send({ nothing: 1 });
  assert.strictEqual(warned.length, 2);
  assert.match(warned[0], /unknown frame type=templates_list/);
  assert.match(warned[1], /unknown frame type=<no-type>/);
});

test("命令-响应配对（G93）：list_sessions → sessions_list resolve", async () => {
  const client = new DaemonClient();
  await connectClient(client);
  const p = client.sendCommandAndWait("list_sessions", { cwd: tmpHome }, 2000);
  await new Promise((r) => setTimeout(r, 10));
  currentMockWs.emit("message", Buffer.from(JSON.stringify({ type: "sessions_list", sessions: [{ session_id: "s1" }] })));
  const res = await p;
  assert.strictEqual(res.type, "sessions_list");
  assert.strictEqual(res.sessions.length, 1);
});

test("RESPONSE_TYPES 映射表与 daemon 命令名一致（修正 clear/rename/trigger + 补 rewind/read_memory）", async () => {
  const client = new DaemonClient();
  await connectClient(client);
  // clear_session → clear_result（原 clear 映射会超时）
  const p1 = client.sendCommandAndWait("clear_session", { session_id: "s1", cwd: tmpHome }, 2000);
  await new Promise((r) => setTimeout(r, 10));
  currentMockWs.emit("message", Buffer.from(JSON.stringify({ type: "clear_result", ok: true })));
  const r1 = await p1;
  assert.strictEqual(r1.type, "clear_result");
  // rename_session → rename_result
  const p2 = client.sendCommandAndWait("rename_session", { session_id: "s1", cwd: tmpHome, title: "t" }, 2000);
  await new Promise((r) => setTimeout(r, 10));
  currentMockWs.emit("message", Buffer.from(JSON.stringify({ type: "rename_result", ok: true })));
  const r2 = await p2;
  assert.strictEqual(r2.type, "rename_result");
  // trigger_task → trigger_result
  const p3 = client.sendCommandAndWait("trigger_task", { task: "x" }, 2000);
  await new Promise((r) => setTimeout(r, 10));
  currentMockWs.emit("message", Buffer.from(JSON.stringify({ type: "trigger_result", ok: true })));
  const r3 = await p3;
  assert.strictEqual(r3.type, "trigger_result");
  // rewind_session → rewind_result（补缺）
  const p4 = client.sendCommandAndWait("rewind_session", { session_id: "s1", cwd: tmpHome, record_index: 0 }, 2000);
  await new Promise((r) => setTimeout(r, 10));
  currentMockWs.emit("message", Buffer.from(JSON.stringify({ type: "rewind_result", ok: true })));
  const r4 = await p4;
  assert.strictEqual(r4.type, "rewind_result");
  // read_memory → memory_content（补缺）
  const p5 = client.sendCommandAndWait("read_memory", { name: "m" }, 2000);
  await new Promise((r) => setTimeout(r, 10));
  currentMockWs.emit("message", Buffer.from(JSON.stringify({ type: "memory_content", content: "x" })));
  const r5 = await p5;
  assert.strictEqual(r5.type, "memory_content");
  // github_connect → github_connect_result（Windows GCM rant Stage 2）
  const p6 = client.sendCommandAndWait("github_connect", { token: "ghp_x" }, 2000);
  await new Promise((r) => setTimeout(r, 10));
  currentMockWs.emit("message", Buffer.from(JSON.stringify({ type: "github_connect_result", ok: true, user: "octocat", error: null })));
  const r6 = await p6;
  assert.strictEqual(r6.type, "github_connect_result");
  assert.strictEqual(r6.ok, true);
  // github_disconnect → github_disconnect_result（Windows GCM rant Stage 2）
  const p7 = client.sendCommandAndWait("github_disconnect", {}, 2000);
  await new Promise((r) => setTimeout(r, 10));
  currentMockWs.emit("message", Buffer.from(JSON.stringify({ type: "github_disconnect_result", ok: true, error: null })));
  const r7 = await p7;
  assert.strictEqual(r7.type, "github_disconnect_result");
  assert.strictEqual(r7.ok, true);
  // github_connect_web → github_connect_web_result（Windows GCM rant Stage 2b）
  const p8 = client.sendCommandAndWait("github_connect_web", {}, 2000);
  await new Promise((r) => setTimeout(r, 10));
  currentMockWs.emit("message", Buffer.from(JSON.stringify({ type: "github_connect_web_result", ok: true, code: "ABCD-1234", url: "https://github.com/login/device", error: null })));
  const r8 = await p8;
  assert.strictEqual(r8.type, "github_connect_web_result");
  assert.strictEqual(r8.code, "ABCD-1234");
  // list_files → files_list（右栏工作区面板 P1，rant 2026-08-11T12:20:35）
  const p9 = client.sendCommandAndWait("list_files", { path: "/tmp" }, 2000);
  await new Promise((r) => setTimeout(r, 10));
  currentMockWs.emit("message", Buffer.from(JSON.stringify({ type: "files_list", path: "/tmp", entries: [], truncated: false })));
  const r9 = await p9;
  assert.strictEqual(r9.type, "files_list");
  assert.deepStrictEqual(r9.entries, []);
  // read_file → file_content（右栏工作区面板 P1）
  const p10 = client.sendCommandAndWait("read_file", { path: "/tmp/a.txt" }, 2000);
  await new Promise((r) => setTimeout(r, 10));
  currentMockWs.emit("message", Buffer.from(JSON.stringify({ type: "file_content", path: "/tmp/a.txt", content: "hi", binary: false })));
  const r10 = await p10;
  assert.strictEqual(r10.type, "file_content");
  assert.strictEqual(r10.content, "hi");
  // list_rants → rants_list（rant 14:10:14 P4：rant 面板）
  const p11 = client.sendCommandAndWait("list_rants", { status: "completed" }, 2000);
  await new Promise((r) => setTimeout(r, 10));
  currentMockWs.emit("message", Buffer.from(JSON.stringify({ type: "rants_list", rants: [{ timestamp: "x", status: "completed", message: "m" }] })));
  const r11 = await p11;
  assert.strictEqual(r11.type, "rants_list");
  assert.strictEqual(r11.rants.length, 1);
});

test("list_input_history → input_history（issue #2349 part 2/2：GUI 的输入历史召回）", async () => {
  const client = new DaemonClient();
  await connectClient(client);
  // The daemon answers a `list_input_history` command with an `input_history` frame.
  // Without the mapping the counter waits for a frame type nobody sends and the
  // composer's recall times out into "you typed nothing" — the shape this test pins.
  const p = client.sendCommandAndWait(
    "list_input_history",
    { session_id: "s1", cwd: tmpHome },
    2000
  );
  await new Promise((r) => setTimeout(r, 10));
  currentMockWs.emit(
    "message",
    Buffer.from(
      JSON.stringify({
        type: "input_history",
        session_id: "s1",
        entries: [
          { index: 0, text: "first", timestamp: "2026-10-18T10:00:00" },
          { index: 1, text: "second", timestamp: "2026-10-18T10:01:00" },
        ],
        has_more: false,
      })
    )
  );
  const r = await p;
  assert.strictEqual(r.type, "input_history");
  // Oldest first, newest last: that is the order the arrow keys walk.
  assert.deepStrictEqual(
    r.entries.map((e) => e.text),
    ["first", "second"]
  );
});

test("rant 18:23:15 P2/P3：RESPONSE_TYPES 覆盖任务/模板 CRUD（task_result / templates_list / template_result）", async () => {
  const client = new DaemonClient();
  await connectClient(client);
  const send = (obj) => currentMockWs.emit("message", Buffer.from(JSON.stringify(obj)));
  // task_create → task_result
  const p1 = client.sendCommandAndWait("task_create", { name: "t1", type: "evolution", agent: "emrg", interval: 600 }, 2000);
  await new Promise((r) => setTimeout(r, 10));
  send({ type: "task_result", ok: true, task: { name: "t1" }, summary: { added: ["t1"] } });
  const r1 = await p1;
  assert.strictEqual(r1.type, "task_result");
  assert.strictEqual(r1.ok, true);
  assert.deepStrictEqual(r1.summary.added, ["t1"]);
  // task_update → task_result
  const p2 = client.sendCommandAndWait("task_update", { name: "t1", interval: 1200 }, 2000);
  await new Promise((r) => setTimeout(r, 10));
  send({ type: "task_result", ok: true, task: { name: "t1", interval: 1200 } });
  const r2 = await p2;
  assert.strictEqual(r2.type, "task_result");
  assert.strictEqual(r2.task.interval, 1200);
  // task_delete → task_result
  const p3 = client.sendCommandAndWait("task_delete", { name: "t1" }, 2000);
  await new Promise((r) => setTimeout(r, 10));
  send({ type: "task_result", ok: true, summary: { removed: ["t1"] } });
  const r3 = await p3;
  assert.strictEqual(r3.type, "task_result");
  assert.deepStrictEqual(r3.summary.removed, ["t1"]);
  // task_template_list → templates_list
  const p4 = client.sendCommandAndWait("task_template_list", {}, 2000);
  await new Promise((r) => setTimeout(r, 10));
  send({ type: "templates_list", templates: [{ name: "evolution", builtin: true }, { name: "sync", builtin: false }] });
  const r4 = await p4;
  assert.strictEqual(r4.type, "templates_list");
  assert.strictEqual(r4.templates.length, 2);
  // task_template_create / update / delete → template_result
  const p5 = client.sendCommandAndWait("task_template_create", { name: "sync", prompt: "# s" }, 2000);
  await new Promise((r) => setTimeout(r, 10));
  send({ type: "template_result", ok: true });
  const r5 = await p5;
  assert.strictEqual(r5.type, "template_result");
  assert.strictEqual(r5.ok, true);
  const p6 = client.sendCommandAndWait("task_template_update", { name: "sync", prompt: "# s2" }, 2000);
  await new Promise((r) => setTimeout(r, 10));
  send({ type: "template_result", ok: true });
  const r6 = await p6;
  assert.strictEqual(r6.type, "template_result");
  const p7 = client.sendCommandAndWait("task_template_delete", { name: "sync" }, 2000);
  await new Promise((r) => setTimeout(r, 10));
  // G103：带 error 键的帧 reject 未决命令（daemon template_result 错误形态）
  send({ type: "template_result", ok: false, error: "builtin task type is read-only" });
  await assert.rejects(p7, /read-only/);
});

test("命令-响应配对超时 → reject（G93）", async () => {
  const client = new DaemonClient();
  await connectClient(client);
  await assert.rejects(
    client.sendCommandAndWait("list_sessions", { cwd: tmpHome }, 50),
    /command timeout: list_sessions/
  );
});

test("error 帧 FIFO reject 最早未决（G103）；无未决 error → 广播", async () => {
  const client = new DaemonClient();
  await connectClient(client);
  const seen = [];
  client.onEvent((t, d) => seen.push([t, d]));
  // 两个未决命令，error 帧 reject 最早
  const p1 = client.sendCommandAndWait("list_sessions", { cwd: tmpHome }, 2000);
  const p2 = client.sendCommandAndWait("list_agents", {}, 2000);
  await new Promise((r) => setTimeout(r, 10));
  currentMockWs.emit("message", Buffer.from(JSON.stringify({ error: "first failed" })));
  await assert.rejects(p1, /first failed/);
  assert.strictEqual(client._pending.size, 1, "p2 仍未决");
  // resolve p2 后无未决，error → 广播事件
  currentMockWs.emit("message", Buffer.from(JSON.stringify({ type: "agents_list", agents: [] })));
  await p2;
  currentMockWs.emit("message", Buffer.from(JSON.stringify({ error: "broadcast error" })));
  assert.ok(seen.some(([t, d]) => t === "error" && d.error === "broadcast error"));
});

// ── 同一响应类型的并发命令（measured 2026-10-13）─────────────────────────
//
// One connection can carry two commands of the **same** type at once — the GUI's own
// `listSessions` has four independent callers (startup `emrg:init`, the post-recovery
// refresh, the `emrg:switchSession` not-found fallback, the renderer's
// `emrg:listSessions`) — and the daemon answers **each frame it received**, one per
// command. Keying the pending index by response type (`_pending.set(respType, entry)`)
// made the older command's promise wait for an answer that could no longer reach it: it
// rejected `command timeout` although the daemon had answered, the surplus frame found no
// entry and fell into the broadcast branch, and the timeout callback's by-key cleanup
// (`_pending.delete(respType)`) could delete a **newer** command's entry, leaving that one
// to time out too. Measured on this host's own `~/.emrg/emrg-gui.log`: 18,075
// `list_sessions failed: command timeout: list_sessions` lines, in runs 0.2–0.6 s apart —
// the shape of N calls each rejected five seconds later. Three arms: the queue, the
// identity-bound cleanup, and the error frame's FIFO choice.

test("同类型两条命令同时在飞：各配一帧，两条都兑现", async () => {
  const client = new DaemonClient();
  await connectClient(client);
  const send = (obj) => currentMockWs.emit("message", Buffer.from(JSON.stringify(obj)));
  const p1 = client.sendCommandAndWait("list_sessions", { cwd: tmpHome }, 2000);
  const p2 = client.sendCommandAndWait("list_sessions", { cwd: tmpHome }, 2000);
  await new Promise((r) => setTimeout(r, 10));
  // The daemon answers per frame: two frames, one per command.
  send({ type: "sessions_list", sessions: [{ session_id: "a" }] });
  send({ type: "sessions_list", sessions: [{ session_id: "b" }] });
  const [r1, r2] = await Promise.all([p1, p2]);
  assert.strictEqual(r1.sessions[0].session_id, "a", "最早的命令配最早的一帧");
  assert.strictEqual(r2.sessions[0].session_id, "b");
  assert.strictEqual(client._pending.size, 0);
  assert.strictEqual(client._pendingFifo.length, 0);
});

test("超时只清掉自己那条：同类型后来者仍被答案兑现", async () => {
  const client = new DaemonClient();
  await connectClient(client);
  const send = (obj) => currentMockWs.emit("message", Buffer.from(JSON.stringify(obj)));
  const p1 = client.sendCommandAndWait("list_sessions", { cwd: tmpHome }, 30);
  const timedOut = assert.rejects(p1, /command timeout: list_sessions/);
  await new Promise((r) => setTimeout(r, 10));
  const p2 = client.sendCommandAndWait("list_sessions", { cwd: tmpHome }, 2000);
  await timedOut;
  assert.strictEqual(client._pending.size, 1, "超时的那条不得带走后来者");
  assert.strictEqual(client._pendingFifo.length, 1);
  send({ type: "sessions_list", sessions: [{ session_id: "b" }] });
  const r2 = await p2;
  assert.strictEqual(r2.sessions[0].session_id, "b");
  assert.strictEqual(client._pending.size, 0);
  assert.strictEqual(client._pendingFifo.length, 0);
});

test("error 帧 reject 同类型里最早的那条，后来者仍活", async () => {
  const client = new DaemonClient();
  await connectClient(client);
  const send = (obj) => currentMockWs.emit("message", Buffer.from(JSON.stringify(obj)));
  const p1 = client.sendCommandAndWait("list_sessions", { cwd: tmpHome }, 2000);
  const p2 = client.sendCommandAndWait("list_sessions", { cwd: tmpHome }, 2000);
  await new Promise((r) => setTimeout(r, 10));
  send({ error: "boom" });
  await assert.rejects(p1, /boom/);
  assert.strictEqual(client._pending.size, 1, "p2 仍未决");
  assert.strictEqual(client._pendingFifo.length, 1);
  send({ type: "sessions_list", sessions: [{ session_id: "b" }] });
  const r2 = await p2;
  assert.strictEqual(r2.sessions[0].session_id, "b");
});

// ── 带 type 的 error 帧按同类型配对（measured 2026-12-18，issue #3455）────────
//
// `_resolvePending` rejected the **oldest** pending command for every frame carrying an
// `error` key. The daemon names the reply it answers, so a `files_list` error (the tree of
// a stale extra root, `path not found`) was handed to the older `session_roots` call while
// the real `session_roots` answer arrived with nobody waiting — the host's own GUI log,
// 2026-12-18T13:19:30.003Z. Three arms: the misdelivered error, the error that does belong
// to a waiting command, and an error-bearing frame that has its own branch (`sandbox_set`).

test("files_list 的 error 不带走等回包的 session_roots（issue #3455）", async () => {
  const client = new DaemonClient();
  await connectClient(client);
  const send = (obj) => currentMockWs.emit("message", Buffer.from(JSON.stringify(obj)));
  const seen = [];
  client.onEvent((t, d) => seen.push([t, d]));
  const roots = client.sendCommandAndWait("session_roots", { session_id: "s1" }, 2000);
  await new Promise((r) => setTimeout(r, 10));
  send({ type: "files_list", error: "path not found: /Users/argszero/Library/Caches/org.swift.swiftpm" });
  await new Promise((r) => setTimeout(r, 10));
  assert.strictEqual(client._pending.size, 1, "session_roots 仍在等自己的回答");
  assert.strictEqual(client._pendingFifo.length, 1);
  assert.ok(
    seen.some(([t, d]) => t === "list_result" && /path not found/.test(d.error)),
    "files_list 的失败仍到达它自己的去向（无人等它时的 list_result 分支）"
  );
  send({ type: "session_roots", agentRoot: "/a", sessionRoot: "/b" });
  const frame = await roots;
  assert.strictEqual(frame.sessionRoot, "/b", "真正的 session_roots 回答被兑现");
  assert.strictEqual(client._pending.size, 0);
});

test("两条不同类型同时在飞：error 帧按 type 配对到 files_list，session_roots 照常兑现", async () => {
  const client = new DaemonClient();
  await connectClient(client);
  const send = (obj) => currentMockWs.emit("message", Buffer.from(JSON.stringify(obj)));
  const roots = client.sendCommandAndWait("session_roots", { session_id: "s1" }, 2000);
  const listing = client.sendCommandAndWait("list_files", { path: "/gone" }, 2000);
  await new Promise((r) => setTimeout(r, 10));
  send({ type: "files_list", error: "path not found: /gone" });
  await assert.rejects(listing, /path not found/);
  assert.strictEqual(client._pending.size, 1, "session_roots 未被别人的失败带走");
  send({ type: "session_roots", agentRoot: "/a", sessionRoot: "/b" });
  const frame = await roots;
  assert.strictEqual(frame.sessionRoot, "/b");
  assert.strictEqual(client._pending.size, 0);
});

test("自带分支的帧带 error 时不顶掉待决命令（sandbox_set 拒绝）", async () => {
  const client = new DaemonClient();
  await connectClient(client);
  const send = (obj) => currentMockWs.emit("message", Buffer.from(JSON.stringify(obj)));
  const seen = [];
  client.onEvent((t, d) => seen.push([t, d]));
  const roots = client.sendCommandAndWait("session_roots", { session_id: "s1" }, 2000);
  await new Promise((r) => setTimeout(r, 10));
  send({ type: "sandbox_set", session_id: "s1", error: "mode not allowed" });
  await new Promise((r) => setTimeout(r, 10));
  assert.strictEqual(client._pending.size, 1, "sandbox_set 的拒绝不是 session_roots 的失败");
  assert.ok(
    seen.some(([t, d]) => t === "sandbox_set" && d.error === "mode not allowed"),
    "拒绝到达它自己的 surface"
  );
  send({ type: "session_roots", agentRoot: "/a", sessionRoot: "/b" });
  const frame = await roots;
  assert.strictEqual(frame.sessionRoot, "/b");
});

test("分组生命周期（G83+G104）：建组 → done 清理；>20 丢最老", async () => {
  const client = new DaemonClient();
  await connectClient(client);
  const send = (obj) => currentMockWs.emit("message", Buffer.from(JSON.stringify(obj)));
  // tool_start 建组（G104）
  send({ type: "tool_start", request_id: "r1", tool_name: "bash", tool_call_id: "t1" });
  assert.strictEqual(client._groups.size, 1);
  send({ request_id: "r2", content: "x", done: false, delta: true });
  assert.strictEqual(client._groups.size, 2);
  send({ request_id: "r1", content: "done", done: true, delta: false });
  assert.strictEqual(client._groups.has("r1"), false, "done 清理分组");
  assert.strictEqual(client._groups.has("r2"), true);
  // >20 丢最老
  for (let i = 0; i < 30; i++) send({ request_id: `bulk-${i}`, content: "", done: false, delta: true });
  assert.ok(client._groups.size <= 20, `group size ${client._groups.size} capped at 20`);
  // G110：clearGroups 清空全部（含 timer）
  const cleared = [];
  client.onEvent((t, d) => { if (t === "group_cleared") cleared.push(d.requestId); });
  client.clearGroups();
  assert.strictEqual(client._groups.size, 0, "clearGroups empties all groups");
  assert.ok(cleared.length >= 2, `group_cleared emitted for ${cleared.length} groups`);
});

test("generateSessionId 格式（G28+G81）", () => {
  const sid = generateSessionId();
  assert.match(sid, /^s_\d{6}_\d{4}_[0-9a-f]{8}$/);
  // 100 次调用无重复（随机碰撞兜底）
  const seen = new Set();
  for (let i = 0; i < 100; i++) seen.add(generateSessionId());
  assert.strictEqual(seen.size, 100);
});

test("isSessionId 不查命名方案，只查路径安全（宿主 2026-10-17）", () => {
  // 定时任务的会话 id 现在就是任务名，所以凡是"看起来像名字"的都必须放行——
  // 原先的白名单只认 s_<...>_<hex> 与 emrg-evolution-<...>，裸任务名会被挡在
  // GUI 门外，而报错只说 `invalid session_id`（main.js 每个 IPC 都先问这个谓词）。
  for (const id of ["emrg-task", "competition-task", "silicon-science-cs-journal-task",
                    "OfficeCLI-opensource-task", "s_260808_0857_387c852f"]) {
    assert.strictEqual(isSessionId(id), true, `${id} must be accepted`);
  }
  // 剩下的只有路径安全：id 会拼进 `<cwd>/.emrg/sessions/<id>`，逃出目录的必须拒绝。
  for (const id of ["", ".", "..", "../etc", "a/b", "a\\b", "cwd\u0000x", "x".repeat(129)]) {
    assert.strictEqual(isSessionId(id), false, `${JSON.stringify(id)} must be refused`);
  }
  assert.strictEqual(isSessionId(42), false, "a non-string is not an id");
  assert.strictEqual(isSessionId(null), false, "null is not an id");
});

test("isRunning：TCP 探测（G43/G90）", async () => {
  const client = new DaemonClient();
  // mock net.connect：成功 → true
  const origConnect = net.connect;
  net.connect = (opts) => {
    const sock = new (require("node:events").EventEmitter)();
    sock.destroy = () => {};
    setTimeout(() => sock.emit("connect"), 1);
    return sock;
  };
  try {
    assert.strictEqual(await client.isRunning(), true);
  } finally {
    net.connect = origConnect;
  }
  // token 文件缺失 → false
  fs.rmSync(TOKEN_FILE(), { force: true });
  assert.strictEqual(await client.isRunning(), false);
});

test("断连 pending 请求全部 reject + disconnected（G89）", async () => {
  const client = new DaemonClient();
  await connectClient(client);
  const pending = [
    client.sendCommandAndWait("list_sessions", { cwd: tmpHome }, 5000),
    client.sendCommandAndWait("list_agents", {}, 5000),
  ];
  await new Promise((r) => setTimeout(r, 10));
  currentMockWs.emit("close");
  for (const p of pending) await assert.rejects(p, /connection closed/);
  assert.strictEqual(client._pending.size, 0);
  assert.strictEqual(client._pendingFifo.length, 0);
});

// ── Rant 2026-08-09T18:47:37（GUI 连不上 daemon 回归）──────────────────

test("16:03:31: token 固定读规范 ~/.emrg → 存在则不 spawn 直接连接", async () => {
  // setupTempHome 已把 HOME/USERPROFILE 重定向到 tmpHome 并预写 ~/.emrg/emrgd.token；
  // projectDir 概念删除后（rant 2026-08-20T16:03:31）token 固定读该位置。
  const client = new DaemonClient();
  let spawned = false;
  client.startDaemon = async function () { spawned = true; };
  await connectClient(client);
  assert.strictEqual(spawned, false, "规范位置有 token 文件 → 必须复用，不 spawn");
  assert.strictEqual(client.connected, true);
  assert.strictEqual(currentMockWs.url, "ws://127.0.0.1:" + EMRGD_PORT, "连接 canonical home port");
});

test("16:03:31: stale token + spawn 节流失败 → probe 诚实失败，抛原始错误（不假装复用）", async () => {
  // 宿主场景：token 文件存在（stale，无 daemon 监听）。ws 失败 → 端口探测死 →
  // 删 stale token → spawn 节流抛错 → probe 无 token 可复用 → 诚实抛原始错误
  // （projectDir 概念删除后 token 只有一个规范位置，probe 复用需 token 存在）。
  const client = new DaemonClient();
  // 端口探测 mock：端口不通 = daemon 死（rant 15:26:42 固定端口为准，不再读 emrgd.pid）
  const origConnect = net.connect;
  net.connect = (opts) => {
    const sock = new (require("node:events").EventEmitter)();
    sock.destroy = () => {};
    setTimeout(() => sock.emit("error", new Error("ECONNREFUSED")), 1);
    return sock;
  };
  try {
  // spawn 命中节流（正是宿主看到的假错误 "after 3 attempts"）
  client.startDaemon = async function () {
    throw new Error("daemon failed to start after 3 attempts — please start it manually");
  };
  // 捕获日志 → 断言 4 状态诊断字段齐全（B1/B3）
  const logs = [];
  client.logger = { info: (...a) => logs.push(a.join(" ")), warn: (...a) => logs.push(a.join(" ")) };
  const p = client.ensureConnected();
  await waitForWs();
  const firstWs = currentMockWs;
  firstWs.emit("error", new Error("connect ECONNREFUSED")); // stale：拒绝
  await assert.rejects(() => p, /daemon failed to start after 3 attempts/, "诚实抛原始错误");
  const probeLine = logs.find((l) => l.includes("probe:"));
  assert.ok(probeLine, "必须输出 probe 诊断日志");
  assert.match(probeLine, /token_file_exists=false/, "token 已被删 → probe 如实上报");
  assert.match(probeLine, /token_file_content=/);
  assert.match(probeLine, /daemon_alive\(ping\)=/);
  assert.match(probeLine, /spawn_result=failed\(daemon failed to start after 3 attempts/);
  assert.ok(logs.some((l) => l.includes("no existing daemon reachable, giving up")), "诚实放弃日志");
  } finally {
    net.connect = origConnect;
  }
});

// ── P2 自有流锁（G65 每连接独立；rant 15:07:19）──────────────────────────

test("P2 ownStream: sendTask 恒标记 ownStream + requestId（非 stream 路径已删）", async () => {
  const client = new DaemonClient();
  await connectClient(client);
  const rid = client.sendTask({ sessionId: "s_260803_1730_abcd1234", cwd: "/proj", prompt: "hi", requestId: "req-own-1" });
  assert.strictEqual(client.ownStream, true, "ownStream set unconditionally");
  assert.strictEqual(client.ownStreamRequestId, "req-own-1");
  assert.strictEqual(rid, "req-own-1");
});

test("P2 ownStream: 自有 done（request 匹配）→ 释放锁；广播 done（不匹配）→ 保持", async () => {
  const client = new DaemonClient();
  await connectClient(client);
  client.sendTask({ sessionId: "s_260803_1730_abcd1234", cwd: "/proj", prompt: "hi", requestId: "req-own-2" });
  const send = (obj) => currentMockWs.emit("message", Buffer.from(JSON.stringify(obj)));
  // 广播 done（其他客户端/其他流）→ 锁保持
  send({ request_id: "req-other", done: true, delta: false });
  assert.strictEqual(client.ownStream, true, "broadcast done must not release own lock");
  // 自有 done → 释放
  send({ request_id: "req-own-2", done: true, delta: false });
  assert.strictEqual(client.ownStream, false, "own done must release lock");
  assert.strictEqual(client.ownStreamRequestId, null);
});

test("P2 ownStream: session busy 即发 error → 释放锁（防 G65 锁泄漏）", async () => {
  const client = new DaemonClient();
  await connectClient(client);
  client.sendTask({ sessionId: "s_260803_1730_abcd1234", cwd: "/proj", prompt: "hi", requestId: "req-own-4" });
  const send = (obj) => currentMockWs.emit("message", Buffer.from(JSON.stringify(obj)));
  send({ error: "session busy: another stream running" });
  assert.strictEqual(client.ownStream, false, "session busy error must release lock");
});

test("P2 ownStream: cancelled（request 匹配）→ 释放锁", async () => {
  const client = new DaemonClient();
  await connectClient(client);
  client.sendTask({ sessionId: "s_260803_1730_abcd1234", cwd: "/proj", prompt: "hi", requestId: "req-own-5" });
  const send = (obj) => currentMockWs.emit("message", Buffer.from(JSON.stringify(obj)));
  send({ type: "cancelled", request_id: "req-own-5" });
  assert.strictEqual(client.ownStream, false, "own cancelled must release lock");
});

test("P2 ownStream: 断连 → 释放锁", async () => {
  const client = new DaemonClient();
  await connectClient(client);
  client.sendTask({ sessionId: "s_260803_1730_abcd1234", cwd: "/proj", prompt: "hi", requestId: "req-own-6" });
  assert.strictEqual(client.ownStream, true);
  client.close();
  assert.strictEqual(client.ownStream, false, "disconnect must release lock");
});

// ── 启动失败诊断（issue #1283 = daemon_manager.py #1279 的 GUI 半边）──────────
// ⚠️ 本组不 spawn 真实进程、不探测端口、不触碰真实 daemon（MANIFESTO 第四条附则二）：
// spawn 打桩，isRunning 打桩。测的是纯部件（标记/差值读取/失败描述）＋打桩驱动的等待循环。

/** emrgd.log 的规范位置（HOME/USERPROFILE 已被 beforeEach 重定向到临时目录）。
 *  Rant 2026-10-09T14:20:18：应用级日志进了 ~/.emrg/logs/，所以这个夹具也必须读
 *  代码读的那个目录——它写、_readLogTail 读，两边不同的话这些测试就是在测空气。 */
const logFile = () => {
  const file = path.join(os.homedir(), ".emrg", "global", "logs", "emrgd.log");
  fs.mkdirSync(path.dirname(file), { recursive: true });
  return file;
};

/** 子进程 stderr 诊断文件的位置——同样在 logs/ 下，目录一并建好。
 *  生产代码 `_openStartStderr()` 自己会 mkdir，但夹具是直接写的，所以这里也得建。 */
const startErrFile = () => {
  const file = EMRGD_START_ERR();
  fs.mkdirSync(path.dirname(file), { recursive: true });
  return file;
};

test("#1283 本次没写 → 尾部为空；本次写了 → 只给本次的字节", () => {
  const client = new DaemonClient();
  fs.writeFileSync(logFile(), "old run: SystemExit: SIGTERM (15) received\n");
  const mark = client._logMark(logFile());
  assert.strictEqual(client._readLogTail(15, mark, logFile()), "");
  fs.appendFileSync(logFile(), "this attempt: config.toml is not valid TOML\n");
  const got = client._readLogTail(15, mark, logFile());
  assert.ok(got.includes("this attempt"));
  assert.ok(!got.includes("old run"), "上一轮的历史不得出现在本次的尾部里");
});

test("#1283 行数只在本次新增的范围内数", () => {
  const client = new DaemonClient();
  fs.writeFileSync(logFile(), "old\n");
  const mark = client._logMark(logFile());
  const block = Array.from({ length: 20 }, (_, i) => `new${i}`).join("\n");
  fs.appendFileSync(logFile(), `${block}\n`);
  assert.deepStrictEqual(
    client._readLogTail(3, mark, logFile()).split("\n"),
    ["new17", "new18", "new19"],
  );
});

test("#1283 日志不存在/不可读不是异常", () => {
  const client = new DaemonClient();
  const missing = path.join(os.homedir(), ".emrg", "nope.log");
  assert.strictEqual(client._readLogTail(15, client._logMark(missing), missing), "");
  assert.deepStrictEqual(client._logMark(missing), { size: 0, ino: null });
});

test("#1283 裸 offset 不是标记：响亮失败，而不是静默读错文件", () => {
  const client = new DaemonClient();
  fs.writeFileSync(logFile(), "previous\n");
  assert.throws(() => client._readLogTail(15, fs.statSync(logFile()).size, logFile()), TypeError);
});

test("#1283 标记取自文件本身，是文件中的一个点（不是常量/字符串长度）", () => {
  const client = new DaemonClient();
  fs.writeFileSync(logFile(), "previous run\n");
  const mark = client._logMark(logFile());
  assert.strictEqual(mark.size, fs.statSync(logFile()).size);
  assert.ok(mark.size > 0);
  assert.strictEqual(mark.ino, fs.statSync(logFile()).ino);
  fs.appendFileSync(logFile(), "this attempt\n");
  assert.ok(client._logMark(logFile()).size > mark.size, "标记必须随文件前进");
  assert.strictEqual(client._readLogTail(15, mark, logFile()).trim(), "this attempt");
});

test("#1283 原地截断（ino 不变、字节变少）→ 从 0 读起", () => {
  const client = new DaemonClient();
  fs.writeFileSync(logFile(), "previous run: SystemExit: SIGTERM (15) received\n");
  const mark = client._logMark(logFile());
  fs.writeFileSync(logFile(), "this attempt: config.toml is not valid TOML\n");
  assert.strictEqual(fs.statSync(logFile()).ino, mark.ino, "原地截断：还是标记所指的那个文件");
  assert.ok(fs.statSync(logFile()).size < mark.size, "regime：标记已越过文件末尾");
  const got = client._readLogTail(15, mark, logFile());
  assert.ok(got.includes("this attempt"));
  assert.ok(!got.includes("SIGTERM"));
});

test("#1283 标记所指的文件已不在（rotate 的形状）→ 整个文件都属于本次", () => {
  // 真实生产者是 RotatingFileHandler：旧文件改名、同名新文件重建，标记所指的
  // 那个文件从该路径上消失。这里用另一个文件确定性地重现该形状（ino 必不同），
  // 并选 size 判别不了的那一侧：新文件比标记大，标记落在新文件内部——
  // 只看 size 会从中间读起，把本次的第一行切掉。
  const client = new DaemonClient();
  fs.writeFileSync(logFile(), "previous ".repeat(200));
  const mark = client._logMark(logFile());
  const after = path.join(os.homedir(), ".emrg", "emrgd.log.rebuilt");
  fs.writeFileSync(after, `THIS-ATTEMPT\n${"y".repeat(4096)}`);
  assert.notStrictEqual(fs.statSync(after).ino, mark.ino);
  assert.ok(fs.statSync(after).size > mark.size, "regime：尺寸判别不了，只有身份能");
  const got = client._readLogTail(15, mark, after);
  assert.ok(got.startsWith("THIS-ATTEMPT"), "整文件都算本次的：第一行不得被切掉");
  assert.ok(!got.includes("previous"));
});

test("#1283 沉默死掉的子进程：如实说没写，并给出退出码", () => {
  const client = new DaemonClient();
  fs.writeFileSync(logFile(), "previous run: SystemExit: SIGTERM (15) received\n");
  const mark = client._logMark(logFile());
  const detail = client._startupFailureDetail(mark, { exitCode: 7 });
  assert.ok(detail.includes("wrote nothing"));
  assert.ok(detail.includes("exit=7"));
  assert.ok(!detail.includes("SIGTERM"), "上一轮的关闭不得当作本次的原因");
  assert.ok(detail.includes("previous run"), "仍明说更早的输出来自上一轮");
});

test("#1283 被信号杀掉的子进程报 signal，不报 still running", () => {
  const client = new DaemonClient();
  fs.writeFileSync(logFile(), "previous\n");
  const mark = client._logMark(logFile());
  const detail = client._startupFailureDetail(mark, { exitCode: null, signalCode: "SIGKILL" });
  assert.ok(detail.includes("signal=SIGKILL"), "Node 把信号放在 signalCode，不放进 exitCode");
  assert.ok(!detail.includes("still running"));
});

test("#1283 本次写了东西 → 报本次的行", () => {
  const client = new DaemonClient();
  fs.writeFileSync(logFile(), "previous\n");
  const mark = client._logMark(logFile());
  fs.appendFileSync(logFile(), "this attempt: Traceback ...\nRuntimeError: bad config\n");
  const detail = client._startupFailureDetail(mark, { exitCode: 1 });
  assert.ok(detail.includes("written by this start attempt"));
  assert.ok(detail.includes("RuntimeError: bad config"));
  assert.ok(!detail.includes("previous"));
});

test("#1283 已死的子进程立即失败（不烧完整个窗口）", async () => {
  const client = new DaemonClient();
  fs.writeFileSync(logFile(), "previous\n");
  const mark = client._logMark(logFile());
  client.isRunning = async () => false;
  const t0 = Date.now();
  await assert.rejects(
    client._awaitDaemonReady({ exitCode: 143 }, mark, 5_000),
    (err) => err.message.includes("exited during startup") && err.message.includes("exit=143"),
  );
  assert.ok(Date.now() - t0 < 1000, "5s 的窗口不该被烧完");
});

test("#1283 非 number 的 exitCode 不得读成“已退出”（只认文档化的 number|null）", async () => {
  // 对照 daemon_manager.py 既有断言：非 int 的 returncode 不算退出——否则替身
  // 对象会把一次活的等待变成"启动即死"，诊断修复反过来变成启动回归。
  const client = new DaemonClient();
  client.isRunning = async () => false;
  await assert.rejects(
    client._awaitDaemonReady({ exitCode: "7" }, client._logMark(logFile()), 1),
    (err) => err.message.includes("failed to start within "),
  );
});

test("#1283 活着的子进程没起来 → 报窗口 + still running", async () => {
  const client = new DaemonClient();
  client.isRunning = async () => false;
  await assert.rejects(
    client._awaitDaemonReady({ exitCode: null }, client._logMark(logFile()), 1),
    (err) => err.message.includes("failed to start within ") && err.message.includes("still running"),
  );
});

test("#1283 子进程起来了 → 安静返回", async () => {
  const client = new DaemonClient();
  client.isRunning = async () => true;
  const child = { pid: 4242 };
  assert.strictEqual(await client._awaitDaemonReady(child, client._logMark(logFile()), 1000), child);
});

// ── issue #1276 item 5：GUI 也认 EMRG_START_TIMEOUT ──────────────────────────
// 对照 emrg/client/daemon_manager.py 的 `_start_window_seconds()`：同一个变量、同一套
// 回落规则。GUI 是**非开发者宿主**的入口，而窗口此前只有 SPAWN_WAIT_MS 这一个源码
// 常量，且被打包进 app.asar —— 最需要抬高它的宿主恰恰是唯一够不着它的人。
// 这里不 spawn 任何 daemon：启动路径的测试一律把 spawn 打桩（MANIFESTO 第四条附则二）。

test("#1276 GUI：窗口未设置时用 GUI 自己的默认值（5000ms）", () => {
  const client = new DaemonClient();
  assert.strictEqual(client._startWindowMs({}), 5_000);
  assert.strictEqual(client._startWindowMs({ EMRG_START_TIMEOUT: "" }), 5_000, "空串 = 未设置");
  assert.strictEqual(client._startWindowMs({ EMRG_START_TIMEOUT: "   " }), 5_000, "空白 = 未设置");
});

test("#1276 GUI：设置后按秒换算（整数、小数、前后空白）", () => {
  const client = new DaemonClient();
  assert.strictEqual(client._startWindowMs({ EMRG_START_TIMEOUT: "12" }), 12_000);
  assert.strictEqual(client._startWindowMs({ EMRG_START_TIMEOUT: "4.5" }), 4_500);
  assert.strictEqual(client._startWindowMs({ EMRG_START_TIMEOUT: " 5 " }), 5_000);
});

test("#1276 GUI：非正/非有限/非数字 → 回落默认并告警（调参不得成为启动失败的原因）", () => {
  const warnings = [];
  const client = new DaemonClient({
    logger: { info: () => {}, warn: (m) => warnings.push(m) },
  });
  for (const bad of ["abc", "0", "-5", "nan", "Infinity", "5s"]) {
    assert.strictEqual(
      client._startWindowMs({ EMRG_START_TIMEOUT: bad }), 5_000, `${bad} → 默认`,
    );
  }
  assert.strictEqual(warnings.length, 6, "每个坏值一次告警");
  assert.ok(
    warnings[0].includes("EMRG_START_TIMEOUT='abc'"),
    `告警须点名变量与值，宿主才知道是哪个变量：${warnings[0]}`,
  );
});

// ── issue #1410：两侧剥离的填充字符集必须是同一个 ──────────────────────────────
// 两条入口原先各用自己宿主语言的默认归一化（Python `str.strip()` / JS `.trim()`），
// 而两个默认集不同（实测：Python 29 个码位、JS 25 个）。这里枚举 JS 自己的默认集——
// `trim()` 只在这个引擎里存在，所以这一半的枚举不能放在 pytest 那边。文本一致性与
// Python 侧的枚举在 tests/test_start_window_padding_pairing.py。

const GUI_SOURCE = fs.readFileSync(path.join(__dirname, "..", "daemon_client.js"), "utf8");

test("#1410 GUI：声明的填充类覆盖 JS 默认所 trim 的每一个码位，且恰好是并集", () => {
  const m = GUI_SOURCE.match(/const START_WINDOW_PADDING = String\.raw`([^`]*)`;/);
  assert.ok(m, "daemon_client.js 不再声明 START_WINDOW_PADDING");
  const text = m[1];
  assert.ok(text, "空的字符类会剥不掉任何东西，等于把每个取值都当未设置");

  const member = new RegExp(`^[${text}]$`);
  const strippedByTrim = [];
  const inClass = [];
  for (let cp = 0; cp <= 0x10ffff; cp++) {
    const ch = String.fromCodePoint(cp);
    if (member.test(ch)) inClass.push(cp);
    if (ch.trim() === "") strippedByTrim.push(cp);
  }
  const hex = (a) => a.map((c) => "0x" + c.toString(16));
  assert.deepStrictEqual(
    hex(strippedByTrim.filter((c) => !inClass.includes(c))), [],
    "这个类丢掉了 trim() 会剥掉的码位",
  );
  // 恰好是并集：比 JS 默认宽出来的只能是 Python-only 的那五个（见 issue #1410）
  assert.deepStrictEqual(
    hex(inClass.filter((c) => !strippedByTrim.includes(c))),
    ["0x1c", "0x1d", "0x1e", "0x1f", "0x85"],
  );

  // 声明必须真的被解析器用上：留着 `.trim()` 会通过所有以 ASCII 空格拼写的用例，
  // 只在这六个码位上失败——一个看起来正确的变体。
  const body = GUI_SOURCE.slice(GUI_SOURCE.indexOf("_startWindowMs(env = process.env)"));
  assert.ok(
    body.slice(0, 200).includes("START_WINDOW_TRIM"),
    "解析器没有用共享的字符类",
  );
  assert.ok(
    !body.slice(0, 200).includes(`?? "").trim()`),
    "解析器仍在用 JS 的默认归一化",
  );
});

test("#1410 GUI：两侧都不认的填充码位（U+200B）仍然被拒绝", () => {
  const warned = [];
  const client = new DaemonClient({ logger: { info: () => {}, warn: (m) => warned.push(m) } });
  assert.strictEqual(client._startWindowMs({ EMRG_START_TIMEOUT: "\u200b30" }), 5_000,
    "零宽空格不是任一语言的空白，必须照旧当笔误拒绝");
  assert.strictEqual(warned.length, 1, "被拒绝的值必须告警");
});

test("#1276 GUI：取值形态与客户端一致（同一份清单，两侧的测试都读它）", () => {
  const fixture = JSON.parse(
    fs.readFileSync(
      path.join(__dirname, "..", "..", "..", "tests", "data", "start_window_shapes.json"), "utf8",
    ),
  );
  const cases = fixture.values;
  const malformed = cases.filter((c) => c.kind === "malformed");
  assert.ok(cases.length >= 25, `清单缩水：${cases.length} 个取值`);
  assert.ok(malformed.length >= 10, `坏值那一半缩水：${malformed.length} 个`);

  for (const c of cases) {
    const warned = [];
    const client = new DaemonClient({ logger: { info: () => {}, warn: (m) => warned.push(m) } });
    const ms = client._startWindowMs({ EMRG_START_TIMEOUT: c.value });
    // 清单说的是这个值**含义**（秒），两侧一致；"至少一个轮询"是各自实现里的下界，
    // 见下面那条测试。客户端的下界在 `_start_window_attempts()`（max(1, ...)），
    // GUI 的在 `_startWindowMs` 里 —— 位置不同，规则同一条。
    const expected = Math.max(c.seconds * 1000, 300);
    if (c.kind === "duration") {
      assert.ok(Math.abs(ms - expected) < 1e-6, `${c.value} 应按秒换算，得到 ${ms}`);
      assert.strictEqual(warned.length, 0, `${c.value} 是合法时长，不该告警`);
    } else {
      assert.strictEqual(ms, 5_000, `${c.value} 应回落 GUI 自己的默认值`);
      if (c.kind === "malformed") {
        assert.strictEqual(warned.length, 1, `${c.value} 必须告警——静默回落会掩盖笔误`);
      } else {
        assert.strictEqual(warned.length, 0, `${c.value} 是"未设置"的写法，不该告警`);
      }
    }
  }
});

test("#1276 GUI：报告说不出它没等过的界（低于一个轮询的窗口被抬到 0.3s）", async () => {
  const client = new DaemonClient();
  client.isRunning = async () => false;
  // 没有下界时：窗口 10ms，真的等 ~0.3s，文案却说 "within 0.0s" —— 实测 303ms。
  assert.strictEqual(client._startWindowMs({ EMRG_START_TIMEOUT: "0.01" }), 300);
  assert.strictEqual(client._startWindowMs({ EMRG_START_TIMEOUT: "0.001" }), 300);
  const t0 = Date.now();
  await assert.rejects(
    client._awaitDaemonReady(
      { exitCode: null }, client._logMark(logFile()),
      client._startWindowMs({ EMRG_START_TIMEOUT: "0.01" }),
    ),
    (err) => err.message.includes("failed to start within 0.3s"),
  );
  // 说 0.3s，就真的等过至少 0.3s（客户端对同一个取值也报 0.3s）
  assert.ok(Date.now() - t0 >= 250, "报告是下界：不能等得比它说的还短");
});

test("#1276 GUI：真实 spawn 路径把解析出的窗口交给等待（spawn 打桩，不拉起 daemon）", async () => {  const childProcess = require("child_process");
  const { EventEmitter } = require("events");
  const origSpawn = childProcess.spawn;
  const origTimeout = process.env.EMRG_START_TIMEOUT;
  let stubbed = 0;
  try {
    childProcess.spawn = () => {
      stubbed += 1;
      const child = new EventEmitter();
      child.unref = () => {};
      child.pid = 4242;
      child.exitCode = null;
      child.signalCode = null;
      return child;
    };
    const client = new DaemonClient();
    let seen = null;
    client._awaitDaemonReady = async (child, mark, waitMs) => { seen = waitMs; return child; };
    process.env.EMRG_START_TIMEOUT = "12";
    await client.startDaemon();
    assert.strictEqual(seen, 12_000, "12 → 12000ms，且是启动那一刻读的");
    delete process.env.EMRG_START_TIMEOUT;
    await client.startDaemon();
    assert.strictEqual(seen, 5_000, "未设置 → GUI 默认 5000ms");
    // 桩真的接管了吗——"打桩"这句话必须自己可证（v0.2.97 Build Release 35479263507）：
    // daemon_client 顶层解构 `{ spawn }` 时，这里改属性是**空操作**，测试嘴上说不拉起
    // daemon，实际拉起三个，Windows 上被 afterEach 的 rmdir EBUSY 抓个正着。
    // 数到 0 就说明桩被绕过了——此时真 spawn 已经发生，本断言先炸。
    assert.strictEqual(stubbed, 2, "两次 startDaemon 都必须走桩，否则真的拉起了 daemon");
  } finally {
    childProcess.spawn = origSpawn;
    if (origTimeout === undefined) delete process.env.EMRG_START_TIMEOUT;
    else process.env.EMRG_START_TIMEOUT = origTimeout;
  }
});

test("#1276 GUI：打包模式的 spawn 路径同样吃这个窗口（spawn 打桩，不拉起 daemon）", async () => {
  const childProcess = require("child_process");
  const { EventEmitter } = require("events");
  const origSpawn = childProcess.spawn;
  const origTimeout = process.env.EMRG_START_TIMEOUT;
  let stubbed = 0;
  try {
    childProcess.spawn = () => {
      stubbed += 1;
      const child = new EventEmitter();
      child.unref = () => {};
      child.pid = 4242;
      child.exitCode = null;
      child.signalCode = null;
      return child;
    };
    // 打包模式是**非开发者宿主**真正走的那条路（app.asar 里的 emrgd），所以它单独
    // 钉一次：只改源码模式那一处的变异臂，在这条测试存在之前是查不出来的。
    const client = new DaemonClient({ isPackaged: true });
    let seen = null;
    client._awaitDaemonReady = async (child, mark, waitMs) => { seen = waitMs; return child; };
    process.env.EMRG_START_TIMEOUT = "12";
    await client.startDaemon();
    assert.strictEqual(seen, 12_000, "打包路径同样把解析出的窗口交给等待");
    assert.strictEqual(stubbed, 1, "打包路径的 spawn 也必须走桩（同 96：空桩 = 真拉起 daemon）");
  } finally {
    childProcess.spawn = origSpawn;
    if (origTimeout === undefined) delete process.env.EMRG_START_TIMEOUT;
    else process.env.EMRG_START_TIMEOUT = origTimeout;
  }
});

test("#1276 GUI：失败文案报真的等过的窗口，不是敲进去的数", async () => {
  const client = new DaemonClient();
  client.isRunning = async () => false;
  const t0 = Date.now();
  await assert.rejects(
    client._awaitDaemonReady(
      { exitCode: null }, client._logMark(logFile()),
      client._startWindowMs({ EMRG_START_TIMEOUT: "0.3" }),
    ),
    (err) => err.message.includes("failed to start within 0.3s"),
  );
  assert.ok(Date.now() - t0 < 2000, "0.3s 的窗口不该被烧成别的数");
});

// ── 子进程自己的 stderr：装日志 handler 之前就死掉的失败只有这一个出口 ────────
// 对照 emrg/client/daemon_manager.py 的 `_truncate_start_stderr` / `_read_start_stderr`
// （issue #1276 item 4）。这里不 spawn 任何 daemon：直接开文件、写文件、读回来。

test("#1276 本次启动的 stderr 文件被截断：报给宿主的只有本次的字节", () => {
  const client = new DaemonClient();
  const err = startErrFile();
  assert.ok(path.resolve(err).startsWith(path.resolve(tmpHome) + path.sep), "诊断文件必须在临时 HOME 内");
  fs.writeFileSync(err, "previous attempt: ImportError: no such patch\n");
  const fd = client._openStartStderr();
  assert.notStrictEqual(fd, null);
  try {
    assert.strictEqual(fs.readFileSync(err, "utf8"), "", "上一轮的字节必须消失");
    fs.writeSync(fd, "this attempt: ImportError: real cause\n");
  } finally {
    fs.closeSync(fd);
  }
  assert.strictEqual(client._readStartStderr().trim(), "this attempt: ImportError: real cause");
});

test("#1276 在装日志 handler 之前死掉的子进程：由它自己的 stderr 说出原因", () => {
  const client = new DaemonClient();
  fs.writeFileSync(logFile(), "previous run: SystemExit: SIGTERM (15) received\n");
  const mark = client._logMark(logFile());
  fs.writeFileSync(startErrFile(), "Traceback (most recent call last):\nImportError: boom\n");
  const detail = client._startupFailureDetail(mark, { exitCode: 1 }, undefined, EMRGD_START_ERR());
  assert.ok(detail.includes("ImportError: boom"), "子进程自己的原因就是这一节新增的事实");
  assert.ok(!detail.includes("SIGTERM"), "上一轮的关闭仍不得当作本次的原因");
  assert.ok(detail.includes("wrote nothing to emrgd.log"), "log 那一半照样如实说");
});

test("#1276 子进程的遗言排在日志尾巴之前（顺序即论证）", () => {
  const client = new DaemonClient();
  fs.writeFileSync(logFile(), "previous\n");
  const mark = client._logMark(logFile());
  fs.appendFileSync(logFile(), "this attempt: config.toml is not valid TOML\n");
  fs.writeFileSync(startErrFile(), "child: ImportError: no module named 'x'\n");
  const detail = client._startupFailureDetail(mark, { exitCode: 1 }, undefined, EMRGD_START_ERR());
  assert.ok(detail.includes("ImportError") && detail.includes("config.toml"));
  assert.ok(detail.indexOf("ImportError") < detail.indexOf("config.toml"));
});

test("#1276 未捕获的那一路说「未捕获」，不说「子进程没写」（沉默是测量，不是推断）", () => {
  const client = new DaemonClient();
  fs.writeFileSync(logFile(), "previous run: SystemExit: SIGTERM (15) received\n");
  const mark = client._logMark(logFile());
  // 不给 stderrFile：spawn 开不出诊断文件时交出来的就是这个形状（子进程 stderr
  // 走 "ignore"）。这一路压根没读，所以不得替它宣布沉默。
  const detail = client._startupFailureDetail(mark, { exitCode: 9 });
  assert.ok(detail.includes("wrote nothing to emrgd.log"));
  assert.ok(detail.includes("not captured"), "没读过的那一路要如实说没读");
  assert.ok(!detail.includes("wrote nothing to its own stderr"),
    "这一路没有可读的文件，它的沉默无从得知");
  assert.ok(detail.includes("exit=9"));
  assert.ok(detail.includes("previous run"), "仍明说更早的输出来自上一轮");
});

test("#1276 捕获了却真的没写：这一句沉默才成立", () => {
  const client = new DaemonClient();
  fs.writeFileSync(logFile(), "previous run: SystemExit: SIGTERM (15) received\n");
  const mark = client._logMark(logFile());
  const fd = client._openStartStderr(); // 本次截断打开，随后读回空
  assert.notStrictEqual(fd, null);
  fs.closeSync(fd);
  const detail = client._startupFailureDetail(mark, { exitCode: 9 }, undefined, EMRGD_START_ERR());
  assert.ok(detail.includes("wrote nothing to its own stderr"), "读过且为空，这句是测量出来的");
  assert.ok(!detail.includes("not captured"));
  assert.ok(detail.includes("exit=9"));
});

test("#1276 stderr 的行上限保住 traceback 的结尾，读不到不抛异常", () => {
  const client = new DaemonClient();
  const frames = Array.from({ length: 60 }, (_, i) => `  File "f${i}.py", line ${i}, in <module>`).join("\n");
  fs.writeFileSync(startErrFile(), `Traceback (most recent call last):\n${frames}\nImportError: the cause\n`);
  const got = client._readStartStderr();
  assert.ok(got.includes("ImportError: the cause"), "最后一行才是说出原因的那一行");
  assert.strictEqual(got.split(/\r?\n/).length, 40, "上限 40 行，且确实生效");
  // 这里原来断言 `=== ""`，正是被并成一体的那个答案：读失败与读到空文件无法区分，
  // 报告于是对一条从没读过的通道宣布沉默。现在是第三种答案 null——仍然不抛异常。
  assert.strictEqual(client._readStartStderr(40, path.join(tmpHome, ".emrg", "nope.err")), null);
});

test("#1276 读不到的那一路不叫沉默（第三种事实：命名了却读不到）", () => {
  // 对照 emrg/client/daemon_manager.py 的 `_read_start_stderr`（issue #1276 item 4）。
  // 上一版只有两种状态：给了路径就读，读回 `""` 就说"子进程没写"——而**打不开**的文件
  // 也回 `""`，于是同一句（这一节存在的理由就是不许再说它）被印在了一条从没读过的通道上。
  const client = new DaemonClient();
  fs.writeFileSync(logFile(), "previous run: SystemExit: SIGTERM (15) received\n");
  const mark = client._logMark(logFile());
  const absent = path.join(tmpHome, ".emrg", "absence.err"); // 从不创建，故读失败
  const detail = client._startupFailureDetail(mark, { exitCode: 9 }, undefined, absent);
  assert.ok(!detail.includes("wrote nothing to its own stderr"),
    "这一路没有被读过，它的沉默无从得知");
  assert.ok(detail.includes("could not be read"));
  assert.ok(detail.includes("exit=9"));

  // 第三种不能靠牺牲第二种换来：同一个路径，真的打开并留空，沉默那句才成立。
  fs.writeFileSync(absent, "");
  const empty = client._startupFailureDetail(mark, { exitCode: 9 }, undefined, absent);
  assert.ok(empty.includes("wrote nothing to its own stderr"));
  assert.ok(!empty.includes("could not be read"));
});

test("#1276 spawn 把 stderr 接到诊断文件，而不是丢弃", () => {
  // 接线本身：诊断在上面，但 spawn 不把 fd 传下去就是死代码。断言源码而不是调用
  // ——调用会 spawn 真实 daemon（并先走 cleanup_server 的停止路径）。四个片段各是
  // 一条"这一路变死"的路：从哪个路径开 fd、子进程的 stderr 就是它、以及**报告拿到的
  // 是这一个 fd 的结果**（`errFd === null ? null : EMRGD_START_ERR()`——开不出来就
  // 交 null，报告才会说"未捕获"而不是"子进程没写"）。
  const src = fs.readFileSync(require.resolve("../daemon_client.js"), "utf8").replace(/\r\n/g, "\n");
  assert.ok(src.includes('stdio: ["ignore", "ignore", errFd === null ? "ignore" : errFd]'));
  assert.ok(src.includes('stdio: ["ignore", "ignore", errFdSource === null ? "ignore" : errFdSource]'));
  assert.ok(src.includes("const errFd = this._openStartStderr();"));
  assert.ok(src.includes("const errFdSource = this._openStartStderr();"));
  assert.ok(src.includes("errFd === null ? null : EMRGD_START_ERR()"));
  assert.ok(src.includes("errFdSource === null ? null : EMRGD_START_ERR()"));
});

// ── 第三种状态：spawn 本身失败（ENOENT）──────────────────────────────────────
// 打包路径 `~/.emrg/install/bin/emrgd` 是 `_findDaemonExecutable()` 无条件拼出来的
// （不检查存在），源码路径 `_findPython()` 在 .venv 缺失时退回裸 "python3"/"python"
// （也不检查）⇒ 装坏 / 第一次启动就能到。它既不是"退出"也不是"还在跑"。

test("#1283 从未启动：pid 同步可见，'error' 补上名字（ENOENT）", () => {
  const client = new DaemonClient();
  let onError = null;
  const child = {
    pid: undefined, // 本机 node 26.5.0 实测：spawn 不存在的路径时同步就是 undefined
    exitCode: null,
    signalCode: null,
    once(ev, cb) { if (ev === "error") onError = cb; },
  };
  const state = client._watchSpawn(child);
  assert.strictEqual(state.neverStarted, true, "不必等 'error'：pid 就是判据");
  assert.strictEqual(state.err, null);
  assert.strictEqual(client._neverStartedName(state), "");
  onError(Object.assign(new Error("spawn /nonexistent/emrgd-missing ENOENT"), { code: "ENOENT" }));
  assert.strictEqual(state.neverStarted, true);
  assert.strictEqual(state.err.code, "ENOENT");
  assert.strictEqual(client._neverStartedName(state), " (ENOENT)");
});

test("#1283 从未启动 → never started，绝不是 still running，也不烧窗口", async () => {
  const client = new DaemonClient();
  fs.writeFileSync(logFile(), "previous\n");
  const mark = client._logMark(logFile());
  client.isRunning = async () => false;
  const child = { pid: undefined, exitCode: null, signalCode: null, once() {} };
  const state = client._watchSpawn(child);
  const t0 = Date.now();
  await assert.rejects(
    client._awaitDaemonReady(child, mark, 5_000, state),
    (err) => err.message.includes("never started")
      && !err.message.includes("still running")
      && !err.message.includes("failed to start within ")
      && !err.message.includes("exited during startup"),
  );
  assert.ok(Date.now() - t0 < 1000, "5s 的窗口不该被烧完");
});

test("#1283 从未启动的详细文案：仍说本次没写，并点名 ENOENT", () => {
  const client = new DaemonClient();
  fs.writeFileSync(logFile(), "previous run: SystemExit: SIGTERM (15) received\n");
  const mark = client._logMark(logFile());
  const state = { err: { code: "ENOENT" }, neverStarted: true };
  const detail = client._startupFailureDetail(mark, { pid: undefined }, state);
  assert.ok(detail.includes("never started (ENOENT)"));
  assert.ok(detail.includes("wrote nothing"));
  assert.ok(!detail.includes("still running"));
  assert.ok(!detail.includes("SIGTERM"));
});

test("#1283 startDaemon：spawn 打桩为 ENOENT → 立即失败并点名，不冒到 uncaughtException", async () => {
  // 真 spawn 会拉起 daemon——一律打桩（MANIFESTO 第四条附则二）。替身是真正的
  // EventEmitter：没有 'error' 监听者时 node --test 会因未处理的 'error' 抛错 ⇒
  // 这条测试同时证明「监听器确实挂上了」。
  const childProcess = require("child_process");
  const { EventEmitter } = require("events");
  const cacheKey = require.resolve("../daemon_client.js");
  const originalModule = require.cache[cacheKey];
  const origSpawn = childProcess.spawn;
  const file = logFile();
  fs.writeFileSync(file, "previous run: SystemExit: SIGTERM (15) received\n");
  try {
    delete require.cache[cacheKey];
    childProcess.spawn = () => {
      const child = new EventEmitter();
      child.unref = () => {};
      child.pid = undefined;
      child.exitCode = null;
      child.signalCode = null;
      setImmediate(() => child.emit(
        "error", Object.assign(new Error("spawn /nonexistent/emrgd-missing ENOENT"), { code: "ENOENT" }),
      ));
      return child;
    };
    const Reloaded = require("../daemon_client.js").DaemonClient;
    const c = new Reloaded();
    // 真实路径：探测是异步的 ⇒ 'error' 在第一次检查之前就已经送达，名字拿得到。
    c.isRunning = async () => { await new Promise((r) => setTimeout(r, 5)); return false; };
    const t0 = Date.now();
    await assert.rejects(
      c.startDaemon(),
      (err) => err.message.includes("never started (ENOENT)")
        && !err.message.includes("still running")
        && !err.message.includes("failed to start within "),
    );
    assert.ok(Date.now() - t0 < 1000, "ENOENT 不该烧满 5s 窗口");
  } finally {
    childProcess.spawn = origSpawn;
    require.cache[cacheKey] = originalModule;
  }
});

test("#1283 startDaemon：标记在 spawn 之前取，失败信息只含本次写入", async () => {
  // 真实 spawn 会拉起 daemon——一律打桩（MANIFESTO 第四条附则二）。打桩的替身
  // 在 spawn 返回后立刻写日志并立刻死掉，正是"标记必须早于子进程"的场景。
  const childProcess = require("child_process");
  const cacheKey = require.resolve("../daemon_client.js");
  const originalModule = require.cache[cacheKey];
  const origSpawn = childProcess.spawn;
  const file = logFile();
  fs.writeFileSync(file, "previous run: SystemExit: SIGTERM (15) received\n");
  try {
    delete require.cache[cacheKey];
    childProcess.spawn = () => {
      fs.appendFileSync(file, "this attempt: ModuleNotFoundError: No module named 'emrg'\n");
      return { unref() {}, pid: 999, exitCode: 3 };
    };
    const Reloaded = require("../daemon_client.js").DaemonClient;
    const c = new Reloaded();
    c.isRunning = async () => false;
    await assert.rejects(
      c.startDaemon(),
      (err) => err.message.includes("exit=3")
        && err.message.includes("ModuleNotFoundError")
        && !err.message.includes("SIGTERM"),
    );
  } finally {
    childProcess.spawn = origSpawn;
    require.cache[cacheKey] = originalModule;
  }
});

// ── issue #2484：先问 daemon「这个会话在哪个项目」 ──
//
// GUI 此前只读本地 sessions_index.json，读不到就用 `|| os.homedir()` 兜底，
// 而 daemon 的幽灵会话校验只挂在 resume_session 上 —— 发送路径的预打开带
// resume:false，于是 cwd 直接进了 daemon 的取/建路径。这两条测试钉住 GUI 侧
// 问得出去、答得回来，以及「答得不准时不冒充事实」。

test("resolve_session_cwd 一问一答（issue #2484：GUI 侧此前无此命令）", async () => {
  const client = new DaemonClient();
  await connectClient(client);
  const p = client.sendCommandAndWait(
    "resolve_session_cwd",
    { session_id: "feishu-inbox", cwd: "/Users/argszero" },
    2000,
  );
  await new Promise((r) => setTimeout(r, 10));
  const sent = JSON.parse(currentMockWs.sent.at(-1));
  assert.strictEqual(sent.type, "resolve_session_cwd", "命令名即帧 type");
  assert.strictEqual(sent.session_id, "feishu-inbox");
  assert.strictEqual(sent.cwd, "/Users/argszero", "客户端自己的 cwd 只作候选发出");
  currentMockWs.emit("message", Buffer.from(JSON.stringify({
    type: "session_cwd_result",
    session_id: "feishu-inbox",
    cwd: "/Users/argszero/.emrg",
    source: "index",
  })));
  const res = await p;
  assert.strictEqual(res.type, "session_cwd_result", "映射表认得出响应帧（缺映射会超时）");
  assert.strictEqual(pickSessionCwd(res, null), "/Users/argszero/.emrg", "index 答案即事实");
});

test("pickSessionCwd：只有 index 答案是事实，其余一律退回调用方候选（issue #2484）", () => {
  const fallback = "/proj/caller";
  // index + 非空 cwd → daemon 说了算（跨项目会话的唯一正解）
  assert.strictEqual(pickSessionCwd({ source: "index", cwd: "/proj/real" }, fallback), "/proj/real");
  // unknown → daemon 无法保证；回显的 requested_cwd 只是候选，绝不采信
  assert.strictEqual(
    pickSessionCwd({ source: "unknown", cwd: null, requested_cwd: "/proj/caller" }, fallback),
    fallback,
  );
  // 声称 index 却是空/非字符串 → 不冒充事实
  assert.strictEqual(pickSessionCwd({ source: "index", cwd: "" }, fallback), fallback);
  assert.strictEqual(pickSessionCwd({ source: "index", cwd: "   " }, fallback), fallback);
  assert.strictEqual(pickSessionCwd({ source: "index", cwd: null }, fallback), fallback);
  assert.strictEqual(pickSessionCwd({ source: "index", cwd: 42 }, fallback), fallback);
  // 缺 source、不可读的帧 → 候选
  assert.strictEqual(pickSessionCwd({ cwd: "/proj/x" }, fallback), fallback);
  assert.strictEqual(pickSessionCwd(null, fallback), fallback);
  assert.strictEqual(pickSessionCwd(undefined, fallback), fallback);
  assert.strictEqual(pickSessionCwd("session_cwd_result", fallback), fallback);
  // 默认候选是 null —— 兜底由调用方决定，这里绝不自己变出 homedir
  assert.strictEqual(pickSessionCwd({ source: "unknown", cwd: null }), null);
  assert.strictEqual(pickSessionCwd({ source: "index", cwd: "/proj/real" }), "/proj/real");
});

// ── issue #3103：命令名与回包名的配对是两个方向一条规则 ────────────────────────
//
// `sendCommandAndWait` 里那行 `RESPONSE_TYPES[commandType] || commandType` 是唯一规则：
// 表里没有的命令按**命令名**等回包。所以一个命令缺配对、或一个配对指向 daemon 从不发的
// 名字，症状完全一样——帧到了没人认领，落进兜底日志，调用方等满超时。五个命令就是这样
// 各等了 5～30 秒然后报失败，而 daemon 那边早就做完了。
//
// 这两半必须都在，缺一半就有一半的错法看不见：
//   ① 源码配对：枚举调用点（不是手写清单——清单是同一份代码的第二个读法，会跟着漂），
//      逐个问 daemon 是否真的发这个帧名。覆盖全部命令，两个方向一起管。
//   ② 运行时认领：帧到了，真的被那个调用方拿到——配对表写对了但 `_classify` 先把帧
//      转到别处去，只有这一半看得见。
test("issue #3103：每个等待回包的命令名都配到一个 daemon 真的会发的帧", async () => {
  const guiDir = path.resolve(__dirname, "..");
  const mainSrc = fs.readFileSync(path.join(guiDir, "main.js"), "utf8");
  const clientSrc = fs.readFileSync(path.join(guiDir, "daemon_client.js"), "utf8");
  const daemonSrc = fs.readFileSync(path.resolve(guiDir, "..", "server", "daemon.py"), "utf8");

  // 跨行写法必须算进来：`delete_rant` 就是三行写的，单行模式会漏掉它，
  // 而漏掉一个调用点等于给这条规则开一个后门。
  const commands = [
    ...new Set([...mainSrc.matchAll(/sendCommandAndWait\(\s*["']([a-z_]+)["']/g)].map((m) => m[1])),
  ].sort();
  assert.ok(
    commands.length >= 30,
    `枚举到的命令只有 ${commands.length} 个——空集合或过小的集合会让下面每条断言白过`,
  );

  const block = clientSrc.slice(clientSrc.indexOf("const RESPONSE_TYPES = {"));
  assert.ok(clientSrc.includes("const RESPONSE_TYPES = {"), "找不到配对表 const RESPONSE_TYPES");
  const tableSrc = block.slice(0, block.indexOf("\n};"));
  const table = new Map(
    [...tableSrc.matchAll(/^\s+([a-z_]+):\s*"([a-z_]+)"/gm)].map((m) => [m[1], m[2]]),
  );
  assert.ok(table.size >= 30, `配对表只读到 ${table.size} 条——读法失效时不能当通过`);

  const sent = new Set([...daemonSrc.matchAll(/"type":\s*"([a-z_]+)"/g)].map((m) => m[1]));
  assert.ok(sent.size >= 30, `daemon 侧只读到 ${sent.size} 个帧名——读法失效时不能当通过`);

  const faults = [];
  for (const cmd of commands) {
    // 与 `sendCommandAndWait` 同一行规则，不另立一套
    const frame = table.get(cmd) || cmd;
    if (sent.has(frame)) continue;
    faults.push(
      table.has(cmd)
        ? `${cmd}: 配对表指向 "${frame}"，而 daemon 从不发这个帧名`
        : `${cmd}: 不在配对表里，回落到命令名 "${cmd}"，而 daemon 也不发这个名字的帧`,
    );
  }
  assert.deepStrictEqual(faults, [], `命令与回包名对不上（issue #3103）：\n${faults.join("\n")}`);
});

// 终端的命令→应答名在 daemon 侧收在一处（`emrg/server/terminal.py::REPLY_TYPES`），
// 客户端那张表就是 `RESPONSE_TYPES`。#3103 那条用正则扫两边正文的字面量，等于把
// 「命令名必须写成字面量」当成了额外约束；这条比的是两张表，主进程把命令名放
// 变量里转发也照常写。
test("终端：daemon 的 REPLY_TYPES 与客户端 RESPONSE_TYPES 逐条一致", () => {
  const guiDir = path.resolve(__dirname, "..");
  const clientSrc = fs.readFileSync(path.join(guiDir, "daemon_client.js"), "utf8");
  const termSrc = fs.readFileSync(path.resolve(guiDir, "..", "server", "terminal.py"), "utf8");

  const block = clientSrc.slice(clientSrc.indexOf("const RESPONSE_TYPES = {"));
  const tableSrc = block.slice(0, block.indexOf("\n};"));
  const table = new Map(
    [...tableSrc.matchAll(/^\s+([a-z_]+):\s*"([a-z_]+)"/gm)].map((m) => [m[1], m[2]]),
  );

  const tblock = termSrc.slice(termSrc.indexOf("REPLY_TYPES = {"));
  const tsrc = tblock.slice(0, tblock.indexOf("\n}"));
  const pairs = [...tsrc.matchAll(/"([a-z_]+)":\s*"([a-z_]+)"/g)].map((m) => [m[1], m[2]]);
  assert.ok(pairs.length >= 5, `未能从 terminal.py 读出 REPLY_TYPES（读到 ${pairs.length} 条）`);

  for (const [cmd, frame] of pairs) {
    assert.strictEqual(
      table.get(cmd),
      frame,
      `${cmd} 在 daemon 答应 ${frame}，客户端表里写的是 ${table.get(cmd)}`,
    );
  }
});

test("issue #3103：五条回包真的被等待它的调用方认领", async () => {
  const client = new DaemonClient();
  await connectClient(client);
  const send = (obj) => currentMockWs.emit("message", Buffer.from(JSON.stringify(obj)));
  const cases = [
    ["stat_file", { path: "/tmp/x" }, { type: "file_stat", path: "/tmp/x", exists: true, mtime: 1, size: 2 }],
    ["write_file", { path: "/tmp/x", content: "hi", session_id: "s1", cwd: tmpHome }, { type: "file_written", path: "/tmp/x", mtime: 3, size: 2 }],
    ["delete_rant", { timestamp: "2026-01-01T00:00:00" }, { type: "rant_deleted", ok: true, notice: "", timestamp: "2026-01-01T00:00:00" }],
    ["remove_agent", { name: "x" }, { type: "agent_removed", removed: true, name: "x" }],
    ["rant", { message: "m", agent: "emrg" }, { type: "rant_recorded", ok: true, count: 7 }],
  ];
  for (const [cmd, payload, frame] of cases) {
    const p = client.sendCommandAndWait(cmd, payload, 2000);
    await new Promise((r) => setTimeout(r, 10));
    send(frame);
    const got = await p; // 认领不到就在这里等到 2000 ms 后 reject
    assert.strictEqual(got.type, frame.type, `${cmd} 等的是 ${frame.type}`);
  }
});

// ── `check_update` 的 error 是读数，不是这条命令失败（宿主 2026-12-29 11:31）──────
//
// `_resolvePending` 把任何带 `error` 的帧当作那条命令失败：daemon 答的
// `{type:"check_update", ok:false, error:"could not reach the releases endpoint"}`
// 于是让主进程的 await 抛出去，宿主在「版本」那一栏读到的是
// `Error invoking remote method 'emrg:checkUpdate': Error: …` —— 原因那句话一个字也没到。
// 对照的一臂是上面「两条不同类型同时在飞」那条：`files_list` 带 error 仍旧 reject。
test("check_update 的 ok:false 兑现给调用方（宿主 2026-12-29）", async () => {
  const client = new DaemonClient();
  await connectClient(client);
  const send = (obj) => currentMockWs.emit("message", Buffer.from(JSON.stringify(obj)));
  const reading = client.sendCommandAndWait("check_update", {}, 2000);
  await new Promise((r) => setTimeout(r, 10));
  send({
    type: "check_update",
    ok: false,
    error: "could not reach the releases endpoint",
    tag: null,
    version: null,
    published_at: null,
    checked_at: null,
    cached: false,
    is_newer: false,
    compare_version: "0.4.64",
  });
  const frame = await reading;
  assert.strictEqual(frame.ok, false, "读数本身到了，没有被当成异常");
  assert.strictEqual(frame.error, "could not reach the releases endpoint");
  assert.strictEqual(frame.compare_version, "0.4.64");
  assert.strictEqual(client._pending.size, 0);
});
