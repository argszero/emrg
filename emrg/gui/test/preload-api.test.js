"use strict";
/**
 * preload-api.test.js — window.emrg preload 桥 API 面守卫测试（React 迁移红线 #1）。
 *
 * 背景（cycle cyc20260826-131007 发现）：React 迁移设计文档 §2.2 声称 preload
 * API 46 个方法，实际 preload.js 已增长到远超它的一条清单
 * （设计文档口径过时）。此前 build-config.test.js 只抽查 listFiles/readFile 两个
 * API——没有完整 API 面的回归守卫。React 化迁移（Batch 0-5）的红线就是
 * "window.emrg 方法集合原样保留"，本测试把整个契约钉死：
 *
 *   1. `EXPECTED_INVOKE_METHODS` 里的每一个 invoke 方法 + onEvent 必须存在（防误删/改名）
 *   2. 每个方法必须调用 ipcRenderer.invoke("emrg:<同名频道>")（防频道漂移）
 *   3. onEvent 必须订阅 emrg:event 广播（防事件通道漂移）
 *
 * 实现：静态解析 preload.js 的 api 对象字面量（vm 执行会因 require("electron")
 * 失败，故用正则提取 api 块的键与调用），与冻结的期望清单比对。
 */

const { test } = require("node:test");
const assert = require("node:assert");
const fs = require("node:fs");
const path = require("node:path");

const PRELOAD = fs.readFileSync(path.join(__dirname, "..", "preload.js"), "utf8");

/** 冻结的期望 API 面：preload.js 暴露的每一个 invoke 方法（按 preload.js 实际顺序）+ onEvent */
const EXPECTED_INVOKE_METHODS = [
  "listMachines",
  "listGroupCandidates",
  "createGroup",
  "listGroups",
  "listGroupMessages",
  "sendGroupMessage",
  "groupEdit",
  "groupDelete",
  "renameMachine",
  "deleteMachine",
  "init",
  "sendMessage",
  "listSessions",
  "usageWindow",
  "checkUpdate",
  // Windows 一键升级（宿主 2026-12-15）：下载当前 release 的安装器、校验 SHA-256 后静默安装。
  "applyUpdate",
  // 宿主 2026-12-16：设置页的「安装」按钮（Windows 安装器 / macOS pkg）。
  "installUpdate",
  // 宿主 2026-12-17：下载安装的进度由主进程持有——界面切走再回来问一次就复原。
  "updateInstallState",
  "restartDaemon",
  "relaunchGui",
  "switchSession",
  "newSession",
  "deleteSession",
  "closeSession",
  "reorderOpenSessions",
  "getOpenSessions",
  "renameSession",
  "setModel",
  // 本机 MCP 配置（宿主 2026-12-15）：读配置与服务器状态、改默认启用开关、设会话自己的选择。
  "getMcp",
  "setMcp",
  "setSessionMcp",
  "setSandbox",
  "setSandboxRoots",
  "clearSession",
  "compactSession",
  "respondApproval",
  "listHistory",
  // 宿主 2026-12-26：远程会话流式答复里的图片（收尾后取回本机副本的那条通道）。
  "localizeImages",
  // 输入历史读取（issue #2349 part 2/2）：Composer 的方向键召回读的就是这一条，
  // 之前 preload 里根本没有这个通道——GUI 因此完全没有召回可言。
  "listInputHistory",
  "rewindSession",
  "listMemories",
  "readMemory",
  "listFiles",
  // issue #3026：右栏两个文件树的两个根（agent 工作目录 / 该会话的会话目录），
  // 由主进程解析——只有它同时握着 openSessions、全局会话索引与 daemon 的 cwd 判定。
  "sessionRoots",
  "readFile",
  // 宿主 2026-12-18：文档预览的整份字节读取（PDF / 表格 / Word 自己的解析器要整份文件）。
  "readFileBytes",
  // Host, 2026-12-18: Word / PowerPoint converted to PDF on the machine that owns the file.
  "convertOffice",
  // issue #3095：右栏当编辑器——保存要把正文写回磁盘，大文件判定要先问文件大小。
  // 两者都由 main 执行（renderer 没有直接写盘权限），所以各占一个 invoke 通道。
  "statFile",
  "writeFile",
  // rant 2026-11-25T11:10:45：HTML tab 的浏览器模式——显示/隐藏、地址栏导航、视图那一格
  "showBrowser",
  "hideBrowser",
  // 宿主 2026-12-18：DOM 浮层开着时让原生视图让位。
  "browserObscured",
  "browserNavigate",
  "browserBounds",
  // issue #3229：重读当前地址——磁盘上改过的本地页面要有办法再读一次
  "browserReload",
  // 宿主 2026-12-12T14:30：真实浏览器的前进后退。历史是视图自己的，所以渲染层只递方向。
  "browserBack",
  "browserForward",
  "listSkills",
  "listAgents",
  "listAgentSessions",
  // issue #2978：搜索浮层问「全部 agent 的全部会话」，一次请求，无参数
  "listAllSessions",
  "registerAgent",
  "removeAgent",
  "listTasks",
  "taskLimits",
  "triggerTask",
  "taskCreate",
  "taskUpdate",
  "taskDelete",
  // 宿主 2027-01-01：定时消息面板——整机列表与按 id 删除。
  "listScheduled",
  "cancelScheduled",
  "taskTemplateList",
  "taskTemplateCreate",
  "taskTemplateUpdate",
  "taskTemplateDelete",
  "sendRant",
  "listRants",
  // issue #2959 item 7：rant 面板的行内删除（daemon 是账本唯一写入者，main 只转发）
  "deleteRant",
  "evolutionSummary",
  "openExternal",
  "listModels",
  "openFile",
  "saveSettings",
  "getSettings",
  // Session terminals (docs/20261225-终端.html §03): one channel for the seven terminal
  // commands — five with a reply, and `terminalSend` for the two without.
  "terminal",
  "terminalSend",
  "cancel",
  "cancelQueued",
  "pickAgentDir",
  "pickSandboxRoot",
  // 宿主 2026-12-22：文件编辑器打开任意文件，选一条路径（系统选择器，只选不读）。
  "pickFile",
  "saveImage",
  "saveFile",
  // 宿主 2026-12-04T10:05:35「不走base64, 也不要有上限」：磁盘上的文件按路径复制进会话
  // 目录，字节不进 renderer。它在冻结清单里，因为这是 renderer 唯一能拿到真实路径的通道。
  "saveFilePath",
  // 宿主 2026-11-25T18:17:18：聊天区里的图能点开看之后，「另存一份」与「在文件夹中显示」
  // 两件事只能由 main 做（renderer 没有 file system，也没有 shell）。
  "saveImageCopy",
  "revealPath",
  "readClipboardImage",
  "log",
  // design §04/§06：配置服务的登录与选 profile。0.3.98 的 daemon 已经不接受未登录的
  // 机器（`unconfigured:`），而 preload 里没有这几条通道，界面就没有任何办法登录——
  // 全新安装是一台打不开的机器。七条各管一步，所以七条都在冻结清单里。
  "configState",
  "configLoginStart",
  "configLoginPoll",
  // 设备码跨窗口搬运：先写剪贴板，再开浏览器。
  "copyText",
  "configSwitchProfile",
  "configCreateProfile",
  "configDeleteProfile",
  "configLogout",
];

const EXPECTED_EVENT_SUBSCRIPTIONS = {
  onEvent: "emrg:event",
  // 宿主 2026-12-03T20:55：浏览器模式里本地页面上的批注浮框（应用图层压不住一个
  // contentView 子视图，所以它画在那个文档内部），main 把这批纯文本转给应用渲染层。
  onPageAnnotation: "emrg:pageAnnotation",
  // 宿主 2026-12-12T14:30：视图每次导航后把「现在在哪、能不能退/进」推上来，两个按钮据此
  // 或亮或灰。页面自己的链接也会触发它，这也是地址栏跟着走的原因。
  onBrowserNav: "emrg:browserNav",
  // 宿主 2026-12-17：下载/安装进度推进时主进程推一条过来（进度条与日志）。
  onUpdateInstall: "emrg:updateInstall",
};

/**
 * 同步桥：这些方法不返回 Promise，因为它们要在同一次事件里给出答案。
 * `filePath` 是宿主 2026-12-04T10:05:35「不走base64」那条的实现基础——`File` 的真实路径
 * 只有 renderer 侧问得到（`webUtils.getPathForFile`，它替换掉的正是 `File.path`）。
 */
const EXPECTED_SYNC_METHODS = { filePath: "webUtils.getPathForFile" };

/** 提取 api 对象字面量块（const api = { ... };） */
function extractApiBlock() {
  const m = PRELOAD.match(/const api = \{([\s\S]*?)\n\};/);
  assert.ok(m, "preload.js 中未找到 const api = { ... } 对象");
  return m[1];
}

/** 解析 api 块 → { invoke: Map<方法名, 频道>, subs: Map<方法名, 事件频道>, sync: Map<方法名, 实现> } */
function parseApiBlock(block) {
  const invoke = new Map();
  const subs = new Map();
  const sync = new Map();
  for (const line of block.split("\n")) {
    // 普通 invoke 方法：  name: (...) => ipcRenderer.invoke("emrg:xxx", ...)
    const invokeMatch = line.match(
      /^\s{2}(\w+):\s*\([^)]*\)\s*=>\s*ipcRenderer\.invoke\("([^"]+)"\s*[,)]/,
    );
    if (invokeMatch) {
      invoke.set(invokeMatch[1], invokeMatch[2]);
      continue;
    }
    // 块体方法：  onEvent: (cb) => { ... }   /   filePath: (file) => { ... }
    const subMatch = line.match(/^\s{2}(\w+):\s*\([^)]*\)\s*=>\s*\{/);
    if (subMatch) {
      subs.set(subMatch[1], "");
    }
  }
  // 块体方法按**它自己的函数体**分类：订阅 `ipcRenderer.on(` 的是事件订阅；调
  // `webUtils.getPathForFile` 的是同步桥（宿主 2026-12-04：File 的真实路径要在同一次
  // 事件里拿到，等一次 IPC 就晚了）。此前只认前两种形状，于是第三种形状写进来时
  // 这里什么都不说——一份手写清单的盲区正是它没列出的那一类。
  //
  // 切片必须在**下一个方法的定义**处停下：取到块尾会让 `filePath` 撞上后面 `onEvent`
  // 的 `ipcRenderer.on`，于是它被读成一个订阅——一个方法的名字对不上它自己的体，
  // 那条断言就在替别人回答。
  for (const name of [...subs.keys()]) {
    const own = methodRegion(block, name);
    const subscribed = own.match(/ipcRenderer\.on\("([^"]+)"/);
    if (subscribed) {
      subs.set(name, subscribed[1]);
      continue;
    }
    if (own.includes("webUtils.getPathForFile")) {
      sync.set(name, "webUtils.getPathForFile");
      subs.delete(name);
    }
  }
  return { invoke, subs, sync };
}

/** api 块里一个方法自己的那一段：从它的定义到下一个 `  name: ` 之前。 */
function methodRegion(block, name) {
  const at = block.indexOf(`  ${name}:`);
  if (at < 0) return "";
  const rest = block.slice(at + name.length + 3);
  const next = rest.match(/\n {2}\w+:/);
  return next ? rest.slice(0, next.index) : rest;
}

const api = parseApiBlock(extractApiBlock());

test("window.emrg exposes the full contract (every invoke method in the frozen list, and onEvent)", () => {
  // 每一个 invoke 方法都存在（防误删/改名）
  for (const name of EXPECTED_INVOKE_METHODS) {
    assert.ok(api.invoke.has(name), `缺少 invoke 方法 ${name}`);
  }
  assert.strictEqual(api.invoke.size, EXPECTED_INVOKE_METHODS.length, "invoke 方法数不符（新方法需同步更新本测试的冻结清单）");
  // 订阅方法存在，且订阅的是它该订阅的那条频道
  for (const [name, channel] of Object.entries(EXPECTED_EVENT_SUBSCRIPTIONS)) {
    assert.ok(api.subs.has(name), `缺少订阅方法 ${name}`);
    assert.strictEqual(api.subs.get(name), channel, `订阅方法 ${name} 应订阅 ${channel}`);
  }
  // 同步桥存在，且实现是它该调的那个 Electron API（换成猜路径或返回 Promise 都算漂移）
  for (const [name, impl] of Object.entries(EXPECTED_SYNC_METHODS)) {
    assert.ok(api.sync.has(name), `缺少同步桥方法 ${name}`);
    assert.strictEqual(api.sync.get(name), impl, `同步桥方法 ${name} 应调用 ${impl}`);
  }
  // 没有多余/未知的方法（防意外新增破坏契约——新增 API 必须显式更新冻结清单）
  const allNames = new Set([...api.invoke.keys(), ...api.subs.keys(), ...api.sync.keys()]);
  const expectedAll = new Set([
    ...EXPECTED_INVOKE_METHODS,
    ...Object.keys(EXPECTED_EVENT_SUBSCRIPTIONS),
    ...Object.keys(EXPECTED_SYNC_METHODS),
  ]);
  for (const name of allNames) {
    assert.ok(expectedAll.has(name), `api 中出现未在冻结清单中的方法 ${name}`);
  }
});

test("every invoke method maps to the emrg:<name> channel (no channel drift)", () => {
  for (const [name, channel] of api.invoke) {
    assert.strictEqual(channel, `emrg:${name}`, `方法 ${name} 的 IPC 频道 ${channel} 应为 emrg:${name}`);
  }
});

test("onEvent subscribes to the emrg:event broadcast channel", () => {
  assert.strictEqual(api.subs.get("onEvent"), "emrg:event", "onEvent 应订阅 emrg:event 广播频道");
});
