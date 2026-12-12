"use strict";
/**
 * integration.test.js — 协议往返集成测试（设计文档 §6.2，G73 隔离）。
 * 直接 spawn 真实 Python daemon（不测 daemon 拉起的完整路径，G126），
 * 注入 HOME/USERPROFILE 指向临时目录 → 零污染真实 ~/.emrg、不碰真实 api_key。
 *
 * 范围（全部只读或隔离内操作）：
 * - ensureConnected → ping → pong（ServerPong 结构）
 * - list_sessions / list_models / list_agents
 * - resume_session（不存在）→ 错误帧（无破坏性）
 * - delete_session（不存在）→ 错误帧
 * - daemon 被杀 → ensureConnected 重连（G43 stale port 流程）
 *
 * 跳过条件：EMRG_SKIP_INTEGRATION=1（CI 单测步骤用，集成测试在独立 CI 步骤跑，G100/#357）。
 */

const { test, before, after, skip } = require("node:test");
const assert = require("node:assert");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const { spawn } = require("node:child_process");

const { DaemonClient, generateSessionId, TOKEN_FILE, EMRGD_PORT } = require("../daemon_client.js");

// #861 (rant 2026-08-19T08:05:21) made the daemon bind a FIXED loopback port
// (56031) as its single-instance admission; #884 (rant 2026-08-20T14:32:52)
// moved the auth credential to emrgd.token (port no longer carried in any
// file). This suite spawns its OWN isolated daemon (HOME→tmp) — on any host
// where the real daemon is already running (the normal dev machine state,
// "the server is the living core"), the isolated daemon cannot bind 56031
// (EADDRINUSE) and exits → no token file → every test times out with
// "daemon token file timeout". CI stays green only because runners have no
// live daemon. Fix: probe the fixed port at module load and skip the whole
// suite (like EMRG_SKIP_INTEGRATION) when a live daemon already owns it —
// the isolated-daemon premise is impossible in that state. CI (daemon-free
// runners) still runs the full suite.
function liveDaemonOnFixedPort() {
  try {
    require("node:child_process").execSync(
      `node -e "const s=require('node:net').connect(${EMRGD_PORT},'127.0.0.1');` +
        `s.on('connect',()=>process.exit(0));s.on('error',()=>process.exit(1));` +
        `setTimeout(()=>process.exit(1),1000)"`,
      { stdio: "ignore", timeout: 2000 }
    );
    return true;
  } catch {
    return false;
  }
}

const SKIP = !!process.env.EMRG_SKIP_INTEGRATION || liveDaemonOnFixedPort();
if (SKIP) {
  skip(
    process.env.EMRG_SKIP_INTEGRATION
      ? "EMRG_SKIP_INTEGRATION=1 — 集成测试跳过（本地运行）"
      : `fixed-port admission: a live daemon owns 127.0.0.1:${EMRGD_PORT} — ` +
        "integration tests need an isolated daemon (CI runs them on daemon-free runners)"
  );
}

// ── 环境 ─────────────────────────────────────────────────
const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "emrg-gui-integ-"));
// The instance's own data root, and **no configuration file in it**: a daemon started with
// no login is unconfigured by design (design 2026-12-12 §06) — it serves the protocol and
// refuses every task, and the models it lists are `LlmConfig`'s own defaults. This fixture
// used to write `~/.emrg/global/config.toml` because the daemon read one; that file is now
// the migration's source only, so the write reached nothing and `list_models` answered a
// value the fixture had stopped producing (CI run 48989932563, `test` leg).
const tmpEmrg = path.join(tmp, ".emrg", "global");
fs.mkdirSync(tmpEmrg, { recursive: true });

const origHome = process.env.HOME;
const origUserProfile = process.env.USERPROFILE;
process.env.HOME = tmp;
process.env.USERPROFILE = tmp;

function findPython() {
  // G129: 本文件位于 emrg/gui/test/ —— 必须上溯 3 级到仓库根（emrg/gui/ 下的
  // daemon_client.js 才是 2 级）。此前只上溯 2 级解析到 emrg/ 包目录，找不到
  // .venv → 回退 PATH python3/python；本机 PATH python 是损坏的
  // ~/.emrg/install/bin/python.exe（Failed to import encodings）→ daemon 起不来。
  const root = path.resolve(__dirname, "..", "..", ".."); // test → gui → emrg → 仓库根
  const candidates = [
    path.join(root, ".venv", "bin", "python"),
    path.join(root, ".venv", "Scripts", "python.exe"),
    "python3",
    "python",
  ];
  for (const c of candidates) {
    if (c.startsWith("/") || c.includes(path.sep)) {
      try { fs.accessSync(c, fs.constants.X_OK); return c; } catch { continue; }
    }
    return c;
  }
  return "python3";
}

let daemonProc = null;
let client = null;

function daemonLogTail() {
  // What a startup failure leaves behind, and the only place it does: this suite spawns
  // with `stdio: "ignore"` on purpose, so without this tail a failed daemon leaves one
  // word — "timeout" — for a cause that is sitting in its own log. Absent logs are a
  // reading too, and it is the default: a child that dies before installing a handler
  // writes nothing at all, which is why the message says so rather than printing nothing.
  const logs = path.join(tmp, ".emrg", "global", "logs");
  const parts = [];
  for (const name of ["emrgd.log", "emrgd-crash.log", "emrgd-start.err"]) {
    try {
      const text = fs.readFileSync(path.join(logs, name), "utf8").trim();
      if (text) {
        parts.push(`\n  --- ${name} (last 20 lines) ---\n` + text.split("\n").slice(-20).join("\n"));
      }
    } catch { /* not written */ }
  }
  return parts.length
    ? parts.join("")
    : `\n  (no daemon log under ${logs} — the child wrote nothing)`;
}

function waitForPortFile(timeoutMs = 15000) {
  const deadline = Date.now() + timeoutMs;
  return new Promise((resolve, reject) => {
    const check = () => {
      try {
        const text = fs.readFileSync(TOKEN_FILE(tmp), "utf8");
        if (text && text.trim()) return resolve(text);
      } catch { /* not yet */ }
      if (Date.now() > deadline) {
        return reject(new Error("daemon token file timeout" + daemonLogTail()));
      }
      setTimeout(check, 200);
    };
    check();
  });
}

function spawnDaemon() {
  const python = findPython();
  const child = spawn(python, ["-m", "emrg.server"], {
    env: { ...process.env, HOME: tmp, USERPROFILE: tmp },
    stdio: "ignore",
    detached: true,
  });
  child.unref();
  return child;
}

before(async () => {
  // ⚠️ EMRG_SKIP_INTEGRATION 时 skip() 只跳过测试体，before() 仍执行——
  //    必须显式短路，否则 Windows CI 单测步骤会 spawn daemon 超时（daemon port file timeout）
  //    #861/#884 后同样的短路也适用于 live-daemon 自动跳过（固定端口已被真实 daemon 占用时
  //    隔离 daemon 无法启动，waitForPortFile 必超时——见文件头注释）。
  if (SKIP) return;
  daemonProc = spawnDaemon();
  await waitForPortFile();
  client = new DaemonClient({  });
  await client.ensureConnected();
});

// G130 (rant 2026-08-09T08:03:46 follow-up): POSIX process-group kill
// process.kill(-pid) is a no-op on Windows (throws ESRCH — negative PIDs are
// not supported), so killed daemons stayed alive as orphans and test 7
// ("daemon 被杀 → ensureConnected 重连") failed locally. Use taskkill /T /F
// (tree kill) on win32, keep the POSIX group kill elsewhere.
function killProcessTree(pid, signal) {
  if (process.platform === "win32") {
    try {
      require("node:child_process").execSync(`taskkill /PID ${pid} /T /F`, {
        stdio: "ignore",
        windowsHide: true,
      });
    } catch { /* process already gone */ }
    return;
  }
  try { process.kill(-pid, signal); } catch { /* ignore */ }
}

async function killDaemon(child) {
  if (!child) return;
  // SIGTERM → 等待退出（最多 3s）→ SIGKILL 兜底（防 detached 孤儿残留）
  killProcessTree(child.pid);
  const deadline = Date.now() + 3000;
  while (Date.now() < deadline && child.exitCode === null) {
    await new Promise((r) => setTimeout(r, 100));
  }
  if (child.exitCode === null) {
    killProcessTree(child.pid, "SIGKILL");
  }
}

after(async () => {
  if (client) { try { client.close(); } catch { /* ignore */ } }
  // 清理 before spawn 的 daemon + 重连测试中 startDaemon 重拉的 daemon（G43 孤儿修复）
  await killDaemon(daemonProc);
  if (client && client._daemonChild && client._daemonChild !== daemonProc) {
    await killDaemon(client._daemonChild);
  }
  try { process.env.HOME = origHome; } catch { /* ignore */ }
  try { process.env.USERPROFILE = origUserProfile; } catch { /* ignore */ }
  try { fs.rmSync(tmp, { recursive: true, force: true }); } catch { /* ignore */ }
});

test("ping → pong（ServerPong 结构）", { skip: SKIP }, async () => {
  const pong = await new Promise((resolve, reject) => {
    const timer = setTimeout(() => reject(new Error("pong timeout")), 5000);
    const off = client.onEvent((type, data) => {
      if (type === "pong") { off(); clearTimeout(timer); resolve(data); }
    });
    client.sendCommand("ping");
  });
  assert.ok(pong.identity, "identity present");
  assert.ok(pong.identity.instance_id, "instance_id present");
  assert.ok(pong.uptime_seconds >= 0);
  assert.ok(typeof pong.evolution_count === "number");
  assert.ok(pong.model, "model present");
});

test("list_sessions → sessions_list（隔离环境空列表）", { skip: SKIP }, async () => {
  const frame = await client.sendCommandAndWait("list_sessions", { cwd: tmp }, 5000);
  assert.strictEqual(frame.type, "sessions_list");
  assert.ok(Array.isArray(frame.sessions));
});

test("list_models → models_list", { skip: SKIP }, async () => {
  const frame = await client.sendCommandAndWait("list_models", {}, 5000);
  assert.strictEqual(frame.type, "models_list");
  assert.ok(Array.isArray(frame.models));
  // The frame's shape, not a value: this daemon has no profile, so the model it reports is
  // `LlmConfig`'s default rather than one this fixture chose. Asserting the default's name
  // here would pin a Python constant in a node test; what the round trip owes is a row with
  // a name and a window.
  assert.ok(frame.models.length > 0, `models are empty: ${JSON.stringify(frame.models)}`);
  for (const m of frame.models) {
    assert.strictEqual(typeof (m.name || m.model), "string", JSON.stringify(frame.models));
    assert.strictEqual(typeof m.context_window, "number", JSON.stringify(frame.models));
  }
});

test("list_agents → agents_list（空）", { skip: SKIP }, async () => {
  const frame = await client.sendCommandAndWait("list_agents", { cwd: tmp }, 5000);
  assert.strictEqual(frame.type, "agents_list");
  assert.ok(Array.isArray(frame.agents));
});

test("resume_session（不存在）→ 错误帧（无破坏性）", { skip: SKIP }, async () => {
  const sid = generateSessionId();
  await assert.rejects(
    client.sendCommandAndWait("resume_session", { session_id: sid, cwd: tmp }, 5000),
    /not found|error/i
  );
});

test("delete_session（不存在）→ 错误帧（无破坏性）", { skip: SKIP }, async () => {
  const sid = generateSessionId();
  await assert.rejects(
    client.sendCommandAndWait("delete_session", { session_id: sid, cwd: tmp }, 5000),
    /not found|error/i
  );
});

test("daemon 被杀 → ensureConnected 重连（G43 stale port 流程）", { skip: SKIP }, async () => {
  // 杀 daemon（不删 token 文件）→ 连接应失败 → stale 检测 → 删文件重拉
  killProcessTree(daemonProc.pid);
  await new Promise((r) => setTimeout(r, 800));
  assert.strictEqual(client.connected, false, "daemon killed → disconnected");
  // ensureConnected 应自动重拉（G43 stale port）
  await client.ensureConnected();
  assert.strictEqual(client.connected, true);
  assert.ok(fs.existsSync(TOKEN_FILE(tmp)), "new token file written");
  // 重连后可继续通信
  const frame = await client.sendCommandAndWait("list_sessions", { cwd: tmp }, 5000);
  assert.strictEqual(frame.type, "sessions_list");
});
