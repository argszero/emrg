"use strict";
/**
 * boot-contract.test.js — GUI 启动链路契约守卫（v0.2.81 断连回归，rant 2026-08-27T10:53:38）。
 *
 * v0.2.81 事故：React 迁移（Batch 5）丢掉了 `window.emrg.init()` 调用——renderer 只订阅
 * onEvent + sendMessage，从不调 init；而 main.js 的 ensureConnected()（唯一通向 daemon
 * websocket 的路径）只能由 emrg:init / saveSettings / scheduleReconnect 触发。init 不调 →
 * ensureConnected 永不执行 → GUI 永久断连（常显断连横幅），v0.2.81 发布后才被宿主发现。
 *
 * 修复（#1036，renderer 侧：DaemonBridgeProvider 挂载即调 window.emrg.init()，含运行时
 * 单测）恢复了链路。本守卫钉死 main.js + preload 两侧的静态契约——这两层没有任何运行时
 * 测试覆盖（renderer 测试全部 mock window.emrg；integration 测试直接打 daemon_client，
 * 不走 main.js boot 路径），防止未来重构静默破坏。renderer 侧（v0.2.81 事故点本体）除
 * #1036 运行时单测外，本守卫同样加静态钉死：即使未来重构删除运行时测试或绕过组件挂载
 * 路径，源码调用位也立即变红：
 *
 *   renderer 挂载（#1036 运行时测试 + 本守卫静态钉死）
 *     → window.emrg.init()
 *       → preload init → ipcRenderer.invoke("emrg:init")        ← 本守卫
 *         → main.js emrg:init handler → ensureConnected()        ← 本守卫
 *           → daemon websocket
 *
 * 断言均为静态正则（build-config.test.js 同款模式）：廉价、无运行时依赖、全 CI 步骤可跑。
 */

const { test } = require("node:test");
const assert = require("node:assert");
const fs = require("node:fs");
const path = require("node:path");

const GUI_ROOT = path.join(__dirname, "..");

/**
 * 主进程的日志，作为桩。
 *
 * 保存与新建都新加了一行日志（宿主 2026-12-14：「设置了没保存住」当时在这份文件里没有
 * 任何证据），而下面几条用例跑的是 main.js 里的真实箭头：`new Function` 注入的就是模块
 * 作用域，少注入一个名字，箭头一执行就 ReferenceError。签名一改，每个假货都得跟着改。
 */
const quietLogger = { info() {}, warn() {}, error() {}, debug() {} };

function read(rel) {
  // Normalise the line ending here, once, so every assertion in this file reads
  // text whose newlines are "\n" whatever the checkout did. A sentinel written as
  // "\n  }\n" is a property of the file's content, not of the platform, but a CRLF
  // checkout makes indexOf answer -1 and the slice collapse to "" — measured
  // 2026-10-22: the same assertion passed on Linux and macOS and failed on Windows
  // with `actual: ''`. The assertions themselves are unchanged.
  return fs.readFileSync(path.join(GUI_ROOT, rel), "utf8").replace(/\r\n/g, "\n");
}

test("boot chain: main.js emrg:init handler must call ensureConnected()", () => {
  // 唯一通向 daemon websocket 的引导路径。若未来重构把 ensureConnected 移出 init、
  // 改名或删除，静态守卫立即红——没有任何运行时测试覆盖 main 侧这条链。
  const main = read("main.js");
  const handler = main.match(/ipcMain\.handle\("emrg:init"[\s\S]*?\n\s*\}\);/);
  assert.ok(handler, "main.js must contain an emrg:init ipcMain.handle block");
  assert.match(
    handler[0],
    /ensureConnected\(\)/,
    "emrg:init handler must call ensureConnected() — this is the only renderer-driven " +
      "path to the daemon websocket (v0.2.81 regression: dropping renderer init dropped " +
      "the connection)."
  );
  // design 2026-12-12 §01：本机没有配置文件可查。`config_exists` 由 daemon 的回答派生 ——
  // 未登录、或登录了但没选 profile，都是 false —— 所以这条链先连 daemon 再问，而一个先查
  // 本地文件的 `fs.existsSync(configPath())` 正是这次要删掉的第二个来源。
  assert.match(
    handler[0],
    /configExists = Boolean\(parsed\.ok && read\.activeName\)/,
    "emrg:init must derive config existence from the daemon's answer, not from a local file."
  );
  assert.doesNotMatch(
    handler[0],
    /fs\.existsSync\(configPath\(\)\)/,
    "a local file check here reintroduces the second source the design removes."
  );
  assert.match(
    handler[0],
    /if \(!configExists \|\| !keyConfigured\)/,
    "emrg:init must still return early for a machine with nothing to run on."
  );
});

test("boot chain: preload exposes init -> emrg:init IPC channel", () => {
  // preload 桥契约：init 方法必须映射到 emrg:init 频道（preload-api.test.js 已守卫存在性；
  // 这里钉死频道映射，防止改名错位）。
  const preload = read("preload.js");
  assert.match(
    preload,
    /init:\s*\(\)\s*=>\s*ipcRenderer\.invoke\("emrg:init"\)/,
    "preload.js must map init() → ipcRenderer.invoke(\"emrg:init\") — the channel name " +
      "is part of the boot contract."
  );
});

test("boot chain: ensureConnected must exist and be the daemon-connect entry", () => {
  // ensureConnected 本身必须存在（conn-manager 职责）且不是空实现——防止"调用保留、
  // 实现被掏空"的隐性回归。
  const main = read("main.js");
  assert.match(
    main,
    /function ensureConnected|ensureConnected\s*=|const ensureConnected/,
    "main.js must define ensureConnected (the daemon websocket entry point)."
  );
  const connManager = read("conn-manager.js");
  assert.match(
    connManager,
    /ensureConnected/,
    "conn-manager.js must expose ensureConnected — main.js delegates to it."
  );
});

test("boot chain: the window icon candidates resolve to the products they name", () => {
  // 不是 boot 链的一环，但同属"main.js 静态契约"这一族，而且形状与上面几条一样：源码里
  // 写着一件事，运行时不声不响地做另一件。
  //
  // rant 2026-08-11T17:37:03 的修复在两个载体各写了同一串路径：package.json 的 refs（#1958
  // 修正）与本函数的 source 候选。后者写少一级——从 emrg/gui/ 出发 `../packaging/assets/icon.png`
  // 落在不存在的 emrg/packaging/assets/icon.png，而产物在仓库根 packaging/assets/icon.png
  // （gen-assets.sh 写出的地方）。`candidates.find(fs.existsSync)` 静默跳过写错的路径，所以它
  // 一直返回 undefined：源码启动的窗口用 Electron 默认图标，而注释声称指向仓库产物。
  //
  // 断言量的是**路径算术**（照 main.js 自己写的字面量解析），不是拼写：只把字面量抄一遍的
  // 守卫在路径改对之前也会通过。
  const main = read("main.js");
  const fn = main.match(/function windowIconPath\(\)\s*\{[\s\S]*?\n  \}/);
  assert.ok(fn, "main.js must define windowIconPath()");
  const candidates = [...fn[0].matchAll(/path\.join\(__dirname((?:\s*,\s*"[^"]*")+)\)/g)].map(
    (call) => [...call[1].matchAll(/"([^"]*)"/g)].map((part) => part[1])
  );
  assert.ok(
    candidates.length >= 2,
    `windowIconPath must list its candidates as path.join(__dirname, ...) calls (got ${candidates.length})`
  );
  const resolved = candidates.map((parts) => path.resolve(GUI_ROOT, ...parts));
  // packaged：extraResources 的 to:"icon.png" 落在 resources/icon.png，而打包版 main.js 在
  // resources/app/ —— 所以从 emrg/gui/ 读是 `../icon.png`。
  const packaged = path.resolve(GUI_ROOT, "..", "icon.png");
  assert.ok(
    resolved.includes(packaged),
    `the packaged candidate must resolve to resources/icon.png (${packaged}); got ${JSON.stringify(resolved)}`
  );
  // source：仓库根目录的 packaging/assets/icon.png —— gen-assets.sh 的产物，不是 emrg/ 下的副本。
  const repoRoot = path.resolve(GUI_ROOT, "..", "..");
  const source = path.join(repoRoot, "packaging", "assets", "icon.png");
  assert.ok(
    resolved.includes(source),
    `the source candidate must resolve to ${source} (gen-assets.sh's product), not to a copy ` +
      `under emrg/ — a path one level short is skipped silently by existsSync and the window ` +
      `falls back to Electron's default icon; got ${JSON.stringify(resolved)}`
  );
});

test("boot chain: renderer DaemonBridgeProvider must call window.emrg.init() on mount", () => {
  // v0.2.81 事故点本体（rant 2026-08-27T10:53:38）：React 迁移把 renderer 的 init 调用
  // 整个丢掉——main 侧 ensureConnected() 的唯一 renderer 驱动入口消失 → GUI 永不断连。
  // #1036 运行时单测覆盖行为；本守卫用静态正则钉死源码调用位：即使未来重构删除运行时
  // 测试或绕过组件挂载路径（如改由非组件模块直接建桥），也立即变红。
  const provider = read("renderer/src/components/DaemonBridgeProvider.tsx");
  assert.match(
    provider,
    /emrg\?\.init\?\.\(\)/,
    "DaemonBridgeProvider mount effect must call window.emrg.init() — this is the " +
      "renderer's only path to the daemon websocket (v0.2.81 regression dropped this call)."
  );
  // init 返回值必须融合进 bridge store：只调用不消费（调用被保留、结果被丢弃）同样
  // 造成 connected=false 假死——v0.2.81 症状的隐性变体。
  assert.match(
    provider,
    /bridge\.applyInit\(result\)/,
    "init() result must be fused into the bridge store via applyInit — calling init " +
      "and dropping the result leaves the GUI disconnected (v0.2.81 symptom)."
  );
  // Provider 必须真实挂载进 App 树：移除挂载点 = 移除整个 init 链（且运行时单测独立
  // render 组件，无法捕获此回归）。
  const app = read("renderer/src/App.tsx");
  assert.match(
    app,
    /import \{ DaemonBridgeProvider \} from "\.\/components\/DaemonBridgeProvider"/,
    "App.tsx must mount DaemonBridgeProvider — unmounting it drops the entire init chain."
  );
});

/**
 * The arrow function of an `ipcMain.handle("<channel>", …)` registration, read out of
 * main.js by brace-walking rather than by a lazy regex: the handler's own closing brace is
 * spelled `});` on the last line, so a regex that stops before that line truncates the
 * function it means to extract (measured while writing this guard).
 */
function handlerArrow(source, channel) {
  const at = source.indexOf(`ipcMain.handle("${channel}"`);
  if (at < 0) return null;
  const start = source.indexOf("async (", at);
  if (start < 0) return null;
  // Walk the parameter list to its own closing paren before looking for the body's brace. A
  // handler that takes the IPC event and a payload spells `async (_e, payload) => {`, and a
  // search for `async () => {` simply finds nothing there — `emrg:saveSettings` is that shape,
  // which is what made this helper read the parameter list instead of assuming it is empty. The
  // walk also survives a destructured parameter (`withdraw_message`'s handler takes one), because the first
  // `{` after the closing paren is the body whatever the parameters held.
  let parens = 0;
  let i = source.indexOf("(", start);
  for (; i < source.length; i++) {
    if (source[i] === "(") parens++;
    else if (source[i] === ")" && --parens === 0) break;
  }
  let depth = 0;
  for (let j = source.indexOf("{", i); j < source.length; j++) {
    if (source[j] === "{") depth++;
    else if (source[j] === "}" && --depth === 0) return source.slice(start, j + 1);
  }
  return null;
}

// ── issue #2484：GUI 打开会话前，必须先问 daemon「它在哪个项目」 ──
//
// main.js 这一层没有运行时测试（renderer 测试全 mock window.emrg，integration 测试
// 直接打 daemon_client），所以用与本文件同款的静态钉子。被钉住的是一条因果链：
// 本地 sessions_index.json 读不到 → 调用方 `|| os.homedir()` → 带 resume:false 的
// 预打开绕过 daemon 的幽灵会话校验（_handle_resume_session 只在 resume 时核对 cwd）
// → daemon 照单创建 `~/.emrg/sessions/<sid>/`，真会话（另一个项目下的同名 id）再也打不开。

function handlerRegion(src, name) {
  const start = src.indexOf(`ipcMain.handle("${name}"`);
  assert.ok(start >= 0, `${name} handler 必须存在于 main.js`);
  const next = src.indexOf("ipcMain.handle(", start + 10);
  return src.slice(start, next === -1 ? undefined : next);
}

test("issue #2484: emrg:switchSession asks the daemon before it opens a session", () => {
  const region = handlerRegion(read("main.js"), "emrg:switchSession");
  assert.match(
    region,
    /await askSessionCwd\(/,
    "switchSession must ask the daemon where the session lives: its own index lookup " +
      "answers null for a session it cannot place, and the caller then opens at the home directory.",
  );
  assert.match(
    region,
    /asked \|\| projectPath \|\| resolveSessionCwd\(sessionId\)/,
    "precedence must be daemon answer > the caller's agent > the local index guess, so a " +
      "session from another agent opens where it really lives rather than where we guessed.",
  );
});

// ── 宿主 2026-12-17：切到远程会话要卡 3 秒 ──
//
// 实测 13:54:09.572 REQUEST → 13:54:12.578 openSession start，正好 3.006 秒 = `askSessionCwd`
// 的 3000ms 超时：那个 `resolve_session_cwd` 带着 `remote|…` 的 session_id，被中继转到另一台
// 机器上，本机永远等不到答案。远程会话的目录由隧道自己填，这一问对它是纯等待。
test("宿主 2026-12-17: a remote session's switch does not wait for resolve_session_cwd", () => {
  const src = read("main.js");

  const region = handlerRegion(src, "emrg:switchSession");
  assert.match(
    region,
    /isRemoteSessionId\(sessionId\)\s*\?\s*null\s*:\s*await askSessionCwd\(/,
    "远程会话的切换不能等 resolve_session_cwd：一次 3 秒超时，每次切换都付"
  );

  const send = handlerRegion(src, "emrg:sendMessage");
  assert.match(
    send,
    /isRemoteSessionId\(sessionId\)\s*\?\s*null\s*:\s*await askSessionCwd\(/,
    "发送路径的预打开对远程会话同样要走空"
  );
});

test("issue #2484: the send path's pre-open asks the daemon first, and does so before opening", () => {
  const region = handlerRegion(read("main.js"), "emrg:sendMessage");
  const openAt = region.indexOf("openSession(sessionId, sessionCwd, { resume: false })");
  assert.ok(openAt > 0, "send path still pre-opens with resume:false (the window this guards)");
  const beforeOpen = region.slice(0, openAt);
  assert.match(
    beforeOpen,
    /await askSessionCwd\(/,
    "the ask must happen BEFORE the resume:false open: that open skips the daemon's ghost " +
      "check, so the cwd it carries is the cwd the session gets created at.",
  );
});

test("issue #2484: askSessionCwd asks, judges, and never falls back to the home directory", () => {
  const src = read("main.js");
  const start = src.indexOf("async function askSessionCwd(");
  assert.ok(start > 0, "askSessionCwd must exist");
  const body = src.slice(start, src.indexOf("\n  }\n", start) + 4);
  assert.match(body, /sendCommandAndWait\(\s*"resolve_session_cwd"/, "it must send the daemon's own command");
  assert.match(body, /pickSessionCwd\(frame, null\)/, "an answer that is not `index` must not become a fact");
  assert.match(body, /return null;/, "an unanswerable question returns null for the caller to decide");
  assert.ok(
    !/DEFAULT_CWD/.test(body.split("candidateCwd || DEFAULT_CWD")[1] || ""),
    "DEFAULT_CWD may be the candidate it sends, never the value it returns",
  );
});

test("issue #2490: emrg:taskCreate forwards `schedule`, and only when the payload carries it", () => {
  // `schedule` is a top-level field of a task record. This handler built its
  // `task_create` payload from a fixed destructured list, so the key was dropped on
  // the floor and the GUI could only ever create a one-frequency task — the daemon
  // accepted the field the whole time. No runtime test covers the main process, which
  // is why this guard reads the source: it asserts the payload is built from a value
  // it forwards, not from a list that omits the field.
  const src = read("main.js");
  const start = src.indexOf('ipcMain.handle("emrg:taskCreate"');
  assert.ok(start > 0, "main.js must contain an emrg:taskCreate handler");
  const body = src.slice(start, src.indexOf('\n    });\n', start) + 8);
  assert.match(
    body,
    /schedule/,
    "emrg:taskCreate must name `schedule` — dropping it means the GUI can never create " +
      "a task with time-of-day windows (issue #2490)."
  );
  assert.match(
    body,
    /"schedule" in \(payload \|\| \{\}\)/,
    "the key must be forwarded only when the payload carries it: an absent key means " +
      "'do not touch the field', which is what keeps a pre-existing task's windows."
  );
  assert.match(
    body,
    /sendCommandAndWait\("task_create",\s*fields/,
    "the forwarded value has to reach the daemon command, not sit in a local object."
  );
});

test("issue #2490: emrg:taskLimits reports the daemon's own minimum, never a literal", () => {
  // The renderer's interval floor is the daemon's MIN_INTERVAL. The only honest way to
  // give it to the GUI is to report it, so this handler must read the field out of the
  // daemon's frame — a number written here would be the second copy the issue removes.
  const src = read("main.js");
  const start = src.indexOf('ipcMain.handle("emrg:taskLimits"');
  assert.ok(start > 0, "main.js must contain an emrg:taskLimits handler");
  const body = src.slice(start, src.indexOf('\n    });\n', start) + 8);
  assert.match(body, /frame\.min_interval/, "the floor is read from the daemon's frame");
  assert.ok(
    !/\b60\b/.test(body),
    "no literal floor may live in this handler — that is the copy issue #2490 removes"
  );
});

test("upgrade prompt: the opening reading carries the installed version (rant 2026-11-22T13:43:13)", () => {
  // The banner had exactly one producer: the 15-second heartbeat. Measured on the host
  // 2026-11-22 — installed 0.3.73 on disk, 0.3.72 in the running daemon, and the GUI
  // log held `[gui] connected to emrgd` with no `[gui] heartbeat started` anywhere in
  // 197 lines, so the prompt never appeared and the host had no in-GUI restart entry
  // either. This guard pins the second carrier (`emrg:init`'s return, which the
  // renderer's applyInit turns into the same banner) and the one line that tells a
  // silent producer apart from one that never ran.
  const src = read("main.js");
  const start = src.indexOf('ipcMain.handle("emrg:init"');
  assert.ok(start > 0, "main.js must contain an emrg:init handler");
  const body = src.slice(start, src.indexOf("\n    });\n", start) + 8);
  assert.match(
    body,
    /installed_version: pong\?\.installed_version/,
    "emrg:init must forward the disk version it already read, so the banner does not " +
      "depend on a timer that can fail to start"
  );
  const tick = src.indexOf("async function _heartbeatTick");
  assert.ok(tick > 0, "main.js must contain _heartbeatTick");
  const tickBody = src.slice(tick, src.indexOf("\n  async function listSessions", tick));
  assert.match(
    tickBody,
    /logger\.info\(`\[gui\] upgrade pending: installed/,
    "raising the banner has to leave a log line, or 'nothing pending' and 'the " +
      "producer never ran' read identically in emrg-gui.log"
  );
});

test("#3172: 「重启生效」用的是安装树自己的解释器，不是宿主 PATH 的 python3", () => {
  // Measured on the host 2026-11-23 10:41: the banner said 0.3.74 was installed and
  // offered 「重启生效」; pressing it twice printed
  //   `Error invoking remote method 'emrg:restartDaemon': … stop_all exit 1:
  //    /Applications/Xcode.app/…/python3: Error while finding module specification
  //    for 'emrg._stop_all' (ModuleNotFoundError: No module named 'emrg')`
  // because daemon_client spelled the install tree `~/.emrg/install` while the installer
  // has written `~/.emrg/global/install` since the home-layout split. This guard holds
  // the handler to the one resolver and to main's own `app.isPackaged`: borrowing that
  // flag from a connection object, which is null when nothing is connected, would
  // degrade the whole chain to PATH python3 again with every unit test green.
  const src = read("main.js");
  const start = src.indexOf('ipcMain.handle("emrg:restartDaemon"');
  assert.ok(start > 0, "main.js must contain an emrg:restartDaemon handler");
  const body = src.slice(start, src.indexOf("\n    });\n", start) + 8);
  assert.ok(body.length > 200, "the handler body must have been sliced, not empty");
  assert.match(body, /const packaged = app\.isPackaged;/, "打包与否由 main 自己判");
  assert.match(body, /packaged \? installedPython\(\)/, "解释器来自安装树");
  assert.match(body, /PYTHONPATH: installedPythonPath\(\)/, "PYTHONPATH 与解释器同一前缀");
  assert.ok(
    !/_isPackaged|\.emrg", "install"/.test(body),
    "旧拼写与借来的打包标志都不得回到这条链上"
  );
  // 解析只有一个生产者：daemon_client 里的 installedPrefix 自己认树，两个包装函数
  // 不再各拼一次路径（上一个缺陷就是三处拼写各错各的）。
  const dcSrc = read("daemon_client.js");
  for (const fn of ["installedPython", "installedPythonPath"]) {
    const at = dcSrc.indexOf(`function ${fn}(`);
    assert.ok(at > 0, `daemon_client.js must define ${fn}`);
    const fnBody = dcSrc.slice(at, dcSrc.indexOf("\n}\n", at));
    assert.ok(
      fnBody.includes("installedPrefix()"),
      `${fn} must derive from installedPrefix(), not spell a path of its own`
    );
  }
});

test("settings save: a read is sent as set_config, carrying only the keys that moved", async () => {
  // The design's acceptance line for this page: one source, and a save that names the keys it
  // moved. Driven rather than matched — the real arrow runs, the connection is a stub, and the
  // request it sends is the measurement. A regex for `set_config` would bless the spelling of a
  // line without asking what travelled with it.
  const arrow = handlerArrow(read("main.js"), "emrg:saveSettings");
  assert.ok(arrow, "main.js must contain an emrg:saveSettings ipcMain.handle arrow");
  const settingsStore = require("../settings_store.js");
  assert.doesNotMatch(
    arrow,
    /writeConfigText|ensureConfigTemplate|writeFileSync/,
    "a save has no local writer to reach for: the daemon is the only writer (design §01)"
  );
  const sent = [];
  const handler = new Function("connManager", "settingsRead", "settingsStore", "logger", `return (${arrow});`);
  const frame = {
    ok: true,
    logged_in: true,
    active: "default",
    rev: 7,
    profiles: [{ name: "default", rev: 7 }],
    toml: '[llm]\nmodel = "old"\n',
  };

  const res = await handler(
    {
      daemonConn: () => ({
        connected: true,
        sendCommandAndWait: async (type, payload) => {
          sent.push([type, payload]);
          return { ok: true, rev: 8 };
        },
      }),
    },
    async () => settingsStore.readReply(frame),
    settingsStore,
    quietLogger
  )(null, { model: "gpt-x" });

  assert.strictEqual(sent.length, 1, "exactly one command, and it is the save");
  assert.strictEqual(sent[0][0], "set_config");
  assert.deepStrictEqual(
    sent[0][1],
    { profile: "default", set: { "llm.model": "gpt-x" }, unset: [] },
    "one key moved, so one key travels — and the profile it goes into is the one that was read"
  );
  assert.deepStrictEqual(res, {
    ok: true,
    daemon_was_running: true,
    source: "service",
    changed: 1,
    rev: 8,
    // 这一页现在回答「写进了哪份配置」：宿主的报告里缺的正是这句话（2026-12-14）。
    profile: "default",
  });
});

test("settings save: a machine that has not logged in is refused, and nothing is sent", async () => {
  // The refusal is the half a local fallback would have hidden: on a machine with no key file
  // there is no profile to write, so the page says so and the wire stays quiet.
  const arrow = handlerArrow(read("main.js"), "emrg:saveSettings");
  const settingsStore = require("../settings_store.js");
  const sent = [];
  const handler = new Function("connManager", "settingsRead", "settingsStore", "logger", `return (${arrow});`);

  const res = await handler(
    { daemonConn: () => ({ connected: true, sendCommandAndWait: async (t) => sent.push(t) }) },
    async () => settingsStore.readReply({ ok: true, logged_in: false, toml: '[llm]\nmodel = "old"\n' }),
    settingsStore,
    quietLogger
  )(null, { model: "gpt-x" });

  assert.deepStrictEqual(sent, [], "a machine with nowhere to save must not ask the daemon to save");
  assert.strictEqual(res.ok, false);
  assert.match(res.message, /configuration service/);
});

test("settings save: a refused field writes nothing at all", async () => {
  // issue #3221's property, held on the request: a value of the wrong shape is refused by name
  // and nothing moves — the refusal must not reach the wire.
  const arrow = handlerArrow(read("main.js"), "emrg:saveSettings");
  const settingsStore = require("../settings_store.js");
  const sent = [];
  const handler = new Function("connManager", "settingsRead", "settingsStore", "logger", `return (${arrow});`);

  const res = await handler(
    { daemonConn: () => ({ connected: true, sendCommandAndWait: async (t) => sent.push(t) }) },
    async () =>
      settingsStore.readReply({
        ok: true,
        logged_in: true,
        active: "default",
        rev: 3,
        toml: '[llm]\nmodel = "old"\n',
      }),
    settingsStore,
    quietLogger
  )(null, { temperature: "nominal" });

  assert.deepStrictEqual(sent, []);
  assert.strictEqual(res.ok, false);
  assert.strictEqual(res.field, "temperature");
  assert.match(res.message, /\[llm\] temperature/);
});

// ── issue #3350：重启后打开列表塌空 ──
//
// 恢复时的白名单取错主语：`listSessions()` 列的是**家目录这一个 agent** 的会话，而
// gui_state.json 里存的是跨项目的打开会话。实测那份文件 5 条里 4 条跨 agent，全部被判
// 失效、删除、再由 schedulePersistGuiState 写回盘 —— 列表在重启后真的没了，不是没显示。
// 判断本身住在 gui-state.js（`restorableOpenSessions`，有运行时测试）；这里钉住 main.js
// 的接线，因为这一层没有任何运行时测试跑得到。
test("issue #3350: restore asks the agent register, and a failed read deletes nothing", () => {
  const src = read("main.js");

  const start = src.indexOf("async function restoreOpenSessions(");
  assert.ok(start > 0, "restoreOpenSessions 必须存在");
  const body = src.slice(start, src.indexOf("\n  }\n", start) + 4);
  assert.match(body, /knownSessionIds\(\)/, "恢复的白名单来自注册表读取");
  assert.doesNotMatch(
    body,
    /listSessions\(/,
    "回归即复活：listSessions 的 cwd 默认是家目录，只列一个 agent 的会话"
  );
  assert.doesNotMatch(
    body,
    /openSessions\.delete\(/,
    "打不开一个会话不等于它不存在 —— 删掉条目就是换了条路的同一个缺陷"
  );

  const ks = src.indexOf("async function knownSessionIds(");
  assert.ok(ks > 0, "knownSessionIds 必须存在");
  const ksBody = src.slice(ks, src.indexOf("\n  }\n", ks) + 4);
  assert.match(ksBody, /sendCommandAndWait\(\s*"list_all_sessions"/, "主语是注册表，不是某个目录");
  assert.match(ksBody, /return null/, "读不到就是不知道：给出 null，让调用方一条都不删");
  assert.doesNotMatch(ksBody, /DEFAULT_CWD|os\.homedir\(\)/, "在这条路径上写死任何目录都会复活缺陷");
});

// ── 宿主 2026-12-17：远程会话的右栏三个目录组是空的 ──
//
// `emrg:sessionRoots` 对 `remote|…` 直接回答「没有根」，树就画成「先选一个会话」。根目录在
// 那台机器上，只能由它回答（`session_roots`）；而文件命令不带上 `session_id` 就过不了隧道，
// 本机 daemon 会拿另一台机器的路径问自己。
test("宿主 2026-12-17: a remote session's roots and file commands are answered by its own machine", () => {
  const src = read("main.js");

  const roots = handlerArrow(src, "emrg:sessionRoots");
  assert.ok(roots, "emrg:sessionRoots 必须存在");
  assert.doesNotMatch(
    roots,
    /isRemoteSessionId\(sessionId\)\)\s*return\s*\{\s*agentRoot:\s*null/,
    "远程会话不能再直接回答「没有根」"
  );
  assert.match(roots, /sendCommandAndWait\(\s*"session_roots"/, "根目录要问拥有该会话的那台机器");
  assert.match(roots, /remoteRoots\.set\(/, "答案要记下来，文件命令据此认出是哪台机器");

  for (const channel of ["emrg:listFiles", "emrg:readFile", "emrg:statFile"]) {
    const body = handlerArrow(src, channel);
    assert.ok(body, `${channel} 必须存在`);
    assert.match(body, /fileConnFor\(/, `${channel} 要走 fileConnFor 选连接`);
  }
  const list = handlerArrow(src, "emrg:listFiles");
  assert.match(list, /session_id:\s*sid/, "远程路径的 list_files 要带 session_id 才过得了隧道");
});

// ── 宿主 2026-12-17：侧栏里远端会话印的是 id，不是标题 ──
//
// `touchOpenSession` 给打开条目补标题时问的是 `listSessions(projectPath)` —— 那是**本机**这个
// agent 目录的清单，永远不含 `remote|…` 这一行，于是远端条目的 title 一直是空的，侧栏退回 id。
// 名册的 listing 本来就带 title，`list_all_sessions` 是唯一把它交回来的答案（issue #2978）。
test("宿主 2026-12-17: a remote session's title is read from list_all_sessions, not the local cwd", () => {
  const src = read("main.js");

  const start = src.indexOf("function touchOpenSession(");
  assert.ok(start > 0, "touchOpenSession 必须存在");
  const body = src.slice(start, src.indexOf("\n  }\n", start) + 4);
  assert.match(
    body,
    /isRemoteSessionId\(sid\)[\s\S]*?listAllSessions\(/,
    "远端条目的标题只能从 list_all_sessions 里那一行读回来"
  );
  // 锚到那条 if 本身：`isRemoteSessionId(sid)` 现在也出现在上面「空路径不覆盖 projectName」
  // 的守卫里，按裸串找会把注释里的 `listSessions(projectPath)` 一起圈进来。
  const remoteBranch = body.slice(body.indexOf("if (isRemoteSessionId(sid)) {"));
  assert.ok(
    remoteBranch.indexOf("listAllSessions()") < remoteBranch.indexOf("listSessions("),
    "远端分支必须先走 list_all_sessions：本机 cwd 的清单里没有这一行"
  );

  const la = src.indexOf("async function listAllSessions(");
  assert.ok(la > 0, "listAllSessions 必须存在");
  const laBody = src.slice(la, src.indexOf("\n  }\n", la) + 4);
  assert.match(laBody, /sendCommandAndWait\(\s*"list_all_sessions"/, "主语是整份注册表，不是某个目录");
});

/**
 * 宿主 2026-12-18：侧栏远程会话一行是 `机器//标题` —— 中段的 agent 名是空的。
 * 条目上的 `projectName` 是侧栏标签的 agent 段，远程条目的目录在另一台机器上，
 * `projectPath` 为空 ⇒ `projectNameOf("")` 得空串；它的真值在 `list_all_sessions`
 * 远程行的 `agent` 上。两处都要钉住：远程分支把 agent 写进 `projectName`，且每次
 * touch 的空路径不得把它抹回空串（每条消息都会 touch 一次）。
 */
test("宿主 2026-12-18: a remote entry's agent comes from list_all_sessions, and an empty path never clears it", () => {
  const src = read("main.js");

  const start = src.indexOf("function touchOpenSession(");
  assert.ok(start > 0, "touchOpenSession 必须存在");
  const body = src.slice(start, src.indexOf("\n  }\n", start) + 4);
  // 锚到那条 if 本身：`isRemoteSessionId(sid)` 现在也出现在上面「空路径不覆盖 projectName」
  // 的守卫里，按裸串找会把注释里的 `listSessions(projectPath)` 一起圈进来。
  const remoteBranch = body.slice(body.indexOf("if (isRemoteSessionId(sid)) {"));
  assert.match(
    remoteBranch,
    /s\.agent[\s\S]*?v\.projectName\s*=\s*agent/,
    "远程条目的 agent 名要从 list_all_sessions 那一行的 agent 字段写进 projectName",
  );

  const prevBranch = body.slice(body.indexOf("if (prev) {"), body.indexOf("} else {"));
  assert.match(
    prevBranch,
    /if \(projectPath \|\| !isRemoteSessionId\(sid\)\)\s*\{\s*prev\.projectName\s*=/,
    "空 projectPath 的远程条目不得被 projectNameOf(\"\") 抹掉 agent 名",
  );
});

/**
 * 「新建配置」这一步的接线（measured 2026-12-14 on an installed 0.3.108）。
 *
 * 宿主建了 `oMLX`、填了接口地址、API key 和模型，切走再切回来是空的，屏幕上写着已保存。
 * 原因是这一支对着**已有**的名字发了 `put_profile {body: ""}`——`put_profile` 写的是整份
 * 文档，空文档就是一份空配置，于是那份配置连同三个键一起没了。
 *
 * 上面 `createPlan` 的用例只证明这个判据本身想得对；缺陷在 `emrg:configCreateProfile` 这条
 * 箭头上，所以这里驱动真正的箭头：发出去的帧就是唯一能证明的顺序。
 */
test("create profile: a name the account already holds sends no put_profile at all", async () => {
  const arrow = handlerArrow(read("main.js"), "emrg:configCreateProfile");
  assert.ok(arrow, "emrg:configCreateProfile 必须存在");
  const settingsStore = require("../settings_store.js");
  const sent = [];
  const handler = new Function(
    "configCommand",
    "settingsRead",
    "settingsStore",
    "logger",
    "DEFAULT_PROFILE_NAME",
    `return (${arrow});`
  );

  const res = await handler(
    async (type, payload) => {
      sent.push([type, payload]);
      return { ok: true, active: payload && payload.name };
    },
    async () =>
      settingsStore.readReply({
        ok: true,
        logged_in: true,
        active: "default",
        toml: '[llm]\nbase_url = "http://10.10.0.28:8000/v1"\n',
        profiles: [
          { name: "default", rev: 9 },
          { name: "oMLX", rev: 6 },
        ],
      }),
    settingsStore,
    quietLogger,
    "default"
  )(null, { name: "oMLX" });

  assert.deepStrictEqual(
    sent,
    [["switch_profile", { name: "oMLX" }]],
    "名字已经在账号里：只切过去，一个 put_profile 都不发——空 body 会抹掉那份配置"
  );
  assert.deepStrictEqual(res, { ok: true, active: "oMLX", created: false });
});

test("create profile: a name the account does not hold is written, then switched to", async () => {
  const arrow = handlerArrow(read("main.js"), "emrg:configCreateProfile");
  const settingsStore = require("../settings_store.js");
  const sent = [];
  const handler = new Function(
    "configCommand",
    "settingsRead",
    "settingsStore",
    "logger",
    "DEFAULT_PROFILE_NAME",
    `return (${arrow});`
  );

  const res = await handler(
    async (type, payload) => {
      sent.push([type, payload]);
      return { ok: true, active: payload && payload.name };
    },
    async () =>
      settingsStore.readReply({
        ok: true,
        logged_in: true,
        active: "default",
        toml: "",
        profiles: [{ name: "default", rev: 9 }],
      }),
    settingsStore,
    quietLogger,
    "default"
  )(null, { name: "zz-probe" });

  assert.deepStrictEqual(sent, [
    ["put_profile", { name: "zz-probe", body: "" }],
    ["switch_profile", { name: "zz-probe" }],
  ]);
  assert.deepStrictEqual(res, { ok: true, active: "zz-probe", created: true });
});

// ── 宿主 2026-12-23：远程会话的左栏三棵树满屏 path not found ──
//
// 根目录问对了机器，文件命令却没带上那台机器：`emrg:sessionRoots` 的远程成功分支丢掉了
// `origin`，渲染层拿不到它，每一次 list_files 都被本机 daemon 拿另一台机器的路径去问自己。
// 同时失败只有一句文本可读 —— 树把 `path not found: /Users/…` 原封不动印给宿主。
test("宿主 2026-12-23: the roots answer names its machine and a failed listing carries a code", () => {
  const src = read("main.js");

  const roots = handlerArrow(src, "emrg:sessionRoots");
  assert.match(
    roots,
    /return\s*\{\s*\.\.\.roots,\s*origin\s*\}/,
    "远程根的成功答案要带上 origin：不带上，树就把另一台机器的路径问本机"
  );

  const list = handlerArrow(src, "emrg:listFiles");
  assert.doesNotMatch(
    list,
    /throw new Error\(frame\.error\)/,
    "失败不能再抛：ipcRenderer 只从 message 重建 Error，挂在它上面的错误码过不去"
  );
  assert.match(list, /errorCode:\s*frame\.error_code/, "失败当数据交回，并带上 daemon 的错误码");
});
