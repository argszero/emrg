"use strict";
/**
 * preload-api.test.js — window.emrg preload 桥 API 面守卫测试（React 迁移红线 #1）。
 *
 * 背景（cycle cyc20260826-131007 发现）：React 迁移设计文档 §2.2 声称 preload
 * API 46 个方法，实际 preload.js 已增长到 58 个 invoke 方法 + onEvent 订阅
 * （设计文档口径过时）。此前 build-config.test.js 只抽查 listFiles/readFile 两个
 * API——没有完整 API 面的回归守卫。React 化迁移（Batch 0-5）的红线就是
 * "window.emrg 方法集合原样保留"，本测试把整个契约钉死：
 *
 *   1. 全部 58 个 invoke 方法 + onEvent 必须存在（防误删/改名）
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
  "init",
  "sendMessage",
  "listSessions",
  "usageWindow",
  "checkUpdate",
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
  "setSandbox",
  "setSandboxRoots",
  "clearSession",
  "compactSession",
  "respondApproval",
  "listHistory",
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
  // issue #3095：右栏当编辑器——保存要把正文写回磁盘，大文件判定要先问文件大小。
  // 两者都由 main 执行（renderer 没有直接写盘权限），所以各占一个 invoke 通道。
  "statFile",
  "writeFile",
  "previewHtml",
  "closePreview",
  "panelResized",
  "getPreviewState",
  // rant 2026-11-25T11:10:45：HTML tab 的浏览器模式——显示/隐藏、地址栏导航、视图那一格
  "showBrowser",
  "hideBrowser",
  "browserNavigate",
  "browserBounds",
  // issue #3229：重读当前地址——磁盘上改过的本地页面要有办法再读一次
  "browserReload",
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
  "taskTemplateList",
  "taskTemplateCreate",
  "taskTemplateUpdate",
  "taskTemplateDelete",
  "sendRant",
  "listRants",
  // issue #2959 item 7：rant 面板的行内删除（daemon 是账本唯一写入者，main 只转发）
  "deleteRant",
  "evolutionSummary",
  "githubStatus",
  "githubConnect",
  "githubDisconnect",
  "githubConnectWeb",
  // issue #2774：aitokenpool 用 GitHub 账号登录——出码、轮询、写配置都在 main
  // （renderer 没有网络权限），地址表也由 main 说，界面不另存常量。
  "atpBases",
  "atpDeviceStart",
  "atpDevicePoll",
  "atpApply",
  "openExternal",
  "listModels",
  "openFile",
  "saveSettings",
  "getSettings",
  "cancel",
  "cancelQueued",
  "pickAgentDir",
  "pickSandboxRoot",
  "saveImage",
  "saveFile",
  // 宿主 2026-11-25T18:17:18：聊天区里的图能点开看之后，「另存一份」与「在文件夹中显示」
  // 两件事只能由 main 做（renderer 没有 file system，也没有 shell）。
  "saveImageCopy",
  "revealPath",
  "readClipboardImage",
  "log",
];

const EXPECTED_EVENT_SUBSCRIPTIONS = {
  onEvent: "emrg:event",
  // 宿主 2026-12-03T18:38:18：预览页里画的批注浮框（应用图层压不住一个 contentView 子视图，
  // 所以它画在那个文档内部），main 把这批纯文本转给应用渲染层。
  onPreviewAnnotation: "emrg:previewAnnotate",
};

/** 提取 api 对象字面量块（const api = { ... };） */
function extractApiBlock() {
  const m = PRELOAD.match(/const api = \{([\s\S]*?)\n\};/);
  assert.ok(m, "preload.js 中未找到 const api = { ... } 对象");
  return m[1];
}

/** 解析 api 块 → { invoke: Map<方法名, 频道>, subs: Map<方法名, 事件频道> } */
function parseApiBlock(block) {
  const invoke = new Map();
  const subs = new Map();
  for (const line of block.split("\n")) {
    // 普通 invoke 方法：  name: (...) => ipcRenderer.invoke("emrg:xxx", ...)
    const invokeMatch = line.match(
      /^\s{2}(\w+):\s*\([^)]*\)\s*=>\s*ipcRenderer\.invoke\("([^"]+)"\s*[,)]/,
    );
    if (invokeMatch) {
      invoke.set(invokeMatch[1], invokeMatch[2]);
      continue;
    }
    // onEvent 订阅：  onEvent: (cb) => { ... ipcRenderer.on("emrg:event", ...) }
    const subMatch = line.match(/^\s{2}(\w+):\s*\([^)]*\)\s*=>\s*\{/);
    if (subMatch) {
      subs.set(subMatch[1], "");
    }
  }
  // 每个订阅方法的频道从它自己的函数体里提取：从它的定义到下一个 `ipcRenderer.on(` 之间只有
  // 它自己的那一次订阅，所以按方法名逐个取，而不是只认 onEvent 一个。
  for (const name of subs.keys()) {
    const at = block.indexOf(`  ${name}:`);
    if (at < 0) continue;
    const own = block.slice(at).match(/ipcRenderer\.on\("([^"]+)"/);
    if (own) subs.set(name, own[1]);
  }
  return { invoke, subs };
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
  // 没有多余/未知的方法（防意外新增破坏契约——新增 API 必须显式更新冻结清单）
  const allNames = new Set([...api.invoke.keys(), ...api.subs.keys()]);
  const expectedAll = new Set([
    ...EXPECTED_INVOKE_METHODS,
    ...Object.keys(EXPECTED_EVENT_SUBSCRIPTIONS),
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
