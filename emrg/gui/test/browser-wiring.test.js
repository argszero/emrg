"use strict";
/**
 * browser-wiring.test.js — the static half of the embedded browser's contract.
 *
 * `main.js` is never executed by a test: the suites that exist either mock `window.emrg` or
 * talk to `daemon_client` directly, and this sandbox cannot launch Electron at all. So the
 * decisions are tested where they live (`browser-policy.test.js`) and what is left here is
 * the wiring, pinned the way `boot-contract.test.js` pins the boot chain: by source shape.
 *
 * What it holds, and why each line is not decoration:
 *
 *  - the four session policies are installed on the **browser's** session, obtained from
 *    `session.fromPartition(BROWSER_PARTITION)` — not on the default session. Electron hangs
 *    permission, download and certificate policy off a `Session`, so one handler set on the
 *    default session would govern the app's own renderer too;
 *  - the download handler never calls `setSavePath`, because calling it is what turns the
 *    save dialog into a silent write;
 *  - a new window is loaded in the same view rather than denied and dropped;
 *  - leaving the tab hides the view instead of destroying it, so a return finds the page
 *    where it was.
 */

const { test } = require("node:test");
const assert = require("node:assert");
const fs = require("node:fs");
const path = require("node:path");

// Normalised once, here: a CRLF checkout makes every indexOf/slice below answer -1 and
// collapse to "", which reads as "the wiring is missing" on one platform only.
const MAIN = fs.readFileSync(path.join(__dirname, "..", "main.js"), "utf8").replace(/\r\n/g, "\n");

/** The body of one function in main.js, from its declaration to the closing brace that
 *  starts a new top-level sibling. */
function functionRegion(name) {
  const start = MAIN.indexOf(`function ${name}(`);
  assert.ok(start >= 0, `${name} must exist in main.js`);
  const next = MAIN.indexOf("\n  function ", start + 10);
  const fallback = MAIN.indexOf("\n  // ──", start + 10);
  const ends = [next, fallback].filter((i) => i > 0);
  return MAIN.slice(start, ends.length ? Math.min(...ends) : undefined);
}

test("the browser's policies hang off its own partition, never the default session", () => {
  const region = functionRegion("applyBrowserPolicy");
  // The subject: a Session built from the persisted partition this feature owns.
  assert.match(
    region,
    /setPermissionRequestHandler/,
    "a permission handler must be installed, or Electron's default decides",
  );
  assert.match(
    region,
    /\.on\(\s*"will-download"/,
    "a download handler must be installed, or a download lands wherever Electron puts it",
  );
  assert.match(
    region,
    /setCertificateVerifyProc/,
    "the certificate verdict must be stated, not inherited",
  );
  // And the other half: nothing in main.js may name the default session at all. One handler
  // there also governs the app's renderer, and one clearStorageData there takes the column
  // widths and the language with it.
  assert.doesNotMatch(
    MAIN,
    /defaultSession/,
    "the browser's policies must not reach the app's own session",
  );
  const created = functionRegion("ensureBrowserView");
  assert.match(
    created,
    /session\.fromPartition\(\s*BROWSER_PARTITION\s*\)/,
    "the policies' subject is the browser's partition, named once as a constant",
  );
  assert.match(
    created,
    /applyBrowserPolicy\(/,
    "the view that is built must be the one the policies are installed for",
  );
});

test("the download dialog is never skipped by writing a path", () => {
  assert.doesNotMatch(
    MAIN,
    /setSavePath\s*\(/,
    "calling setSavePath is what makes a download silent; the dialog is the requirement",
  );
  assert.match(
    functionRegion("applyBrowserPolicy"),
    /setSaveDialogOptions\(/,
    "the dialog is pre-filled with the file's own name",
  );
});

test("a new window loads in the same view instead of being dropped", () => {
  const region = functionRegion("applyBrowserPolicy");
  assert.match(region, /setWindowOpenHandler\(/, "a window-open handler must exist");
  assert.match(region, /newWindowTarget\(/, "the decision comes from the policy module");
  assert.match(
    region,
    /loadURL\(/,
    "the target is loaded in this view: denying and dropping is what loses the click",
  );
});

test("leaving the tab hides the view and does not destroy it", () => {
  const region = functionRegion("updateBrowserBounds");
  assert.match(region, /setVisible\(false\)/, "an unfilled box means hidden");
  assert.doesNotMatch(
    MAIN,
    /browserView\.destroy\(|browserView\.webContents\.close\(/,
    "a hidden page must keep its contents: destroying it is what a reload on return would hide",
  );
  assert.match(
    MAIN,
    /ipcMain\.handle\(\s*"emrg:hideBrowser"/,
    "the renderer needs a channel to hide it when the tab is switched away",
  );
});

test("both views read frame navigation off the event object Electron 31 passes", () => {
  // The defect this pins was live and silent: `will-frame-navigate`'s listener receives ONE
  // argument (`WebContentsWillFrameNavigateEventParams` — url and isMainFrame are properties),
  // so a handler written `(event, url, isInPlace, isMainFrame)` reads `undefined` twice, the
  // condition is falsy, and every navigation it was written to refuse is allowed. A source
  // shape is all a test can reach here, because main.js is never executed by a suite.
  // A comment may quote the broken shape — the one in main.js explains it, in prose — so the
  // shape is looked for in code with its comment lines removed, and only where an arrow's
  // parameter list ends in `=>`. Matching the comment is how this guard first failed itself.
  const codeOnly = (text) => text.replace(/^\s*\/\/.*$/gm, "");
  const POSITIONAL = /\(\s*(?:event|details|_?e)\s*,\s*_?url\s*,\s*_?isInPlace\s*,\s*_?isMainFrame\s*\)\s*=>/;

  const browser = functionRegion("applyBrowserPolicy");
  assert.match(browser, /will-frame-navigate/, "the browser view installs the handler");
  assert.match(
    browser,
    /blocksMainFrameNavigation\(/,
    "the browser's verdict comes from the policy module, which a test can call",
  );
  assert.doesNotMatch(
    codeOnly(browser),
    POSITIONAL,
    "positional arguments are undefined in Electron 31 — the policy then never fires",
  );

  const preview = functionRegion("ensureBrowserView");
  assert.match(preview, /will-frame-navigate|applyBrowserPolicy/, "the browser's handlers hang off its own view");
});

test("前进后退走视图自己的历史，界面只知道能不能走（宿主 2026-12-12T14:30）", () => {
  // 历史是视图的，不是主进程另存的一份：所以「能不能退/进」问视图，「退/进」动视图的历史。
  // 另存一份必然有一份是旧的，而旧的那一份会把一个真能点的按钮画成灰的。
  const step = functionRegion("stepBrowser");
  assert.match(step, /canGoBack\(\)/, "能不能退由视图回答");
  assert.match(step, /canGoForward\(\)/, "能不能进由视图回答");
  assert.match(step, /goBack\(\)/, "退是走历史");
  assert.match(step, /goForward\(\)/, "进也是走历史");
  assert.doesNotMatch(
    step,
    /loadURL\(/,
    "重新载入上一个地址不是后退：它会丢掉滚动位置、填了一半的表单和页面自己写的状态",
  );
  assert.match(MAIN, /ipcMain\.handle\(\s*"emrg:browserBack"/, "渲染层要有一条能退的路");
  assert.match(MAIN, /ipcMain\.handle\(\s*"emrg:browserForward"/, "也要有一条能进的路");

  // 页面自己也会换地址——点链接、表单、`location.href`。不跟着走，重载会刷回上一次输入的
  // 地址，页面批注算出来的文件也是错的那一份；而地址栏会永远停在最早那一页。
  const view = functionRegion("ensureBrowserView");
  assert.match(view, /did-navigate/, "载入完要跟一次");
  assert.match(view, /did-navigate-in-page/, "同一页里的锚点跳转也是历史在动");
  assert.match(view, /getURL\(\)/, "跟的地址来自视图，不是这里记着的那个");
  const push = functionRegion("pushNavState");
  assert.match(push, /canGoBack/, "推给界面的答案里要有「能不能退」");
  assert.match(push, /emrg:browserNav/, "还要有一条送到渲染层的路");
});

test("远程机器的文件由浏览器自己的 scheme 送进视图（宿主 2026-12-26）", () => {
  // 远程页面里的 css/js 写的是相对地址，`file:` 指不到另一台机器的盘上。方案名与地址换算住在
  // 纯模块里（browser-policy.test.js 真执行它），这里钉的是接线：特权在 app ready 之前登记，
  // 处理器装在浏览器自己的分区上，字节来自那台机器连接的 read_file_bytes。
  assert.match(
    MAIN,
    /protocol\.registerSchemesAsPrivileged\(/,
    "自定义方案要在 app ready 前登记特权，否则页面里的相对资源不被当成同源",
  );
  assert.match(MAIN, /REMOTE_SCHEME/, "方案名只有一处声明，两边读同一个常量");
  const handler = functionRegion("registerIpc");
  assert.match(
    handler,
    /fromPartition\(\s*BROWSER_PARTITION\s*\)\.protocol\.handle\(/,
    "处理器装在浏览器的分区上，绝不落到默认 session",
  );
  assert.match(handler, /parseRemoteUrl\(/, "地址由纯模块解析，这里不自己切字符串");
  assert.match(handler, /read_file_bytes/, "字节来自拥有那份文件的那台机器的 daemon");
  assert.doesNotMatch(
    handler,
    /protocol\.handle\([^)]*defaultSession/,
    "这条通道不能落在应用自己的会话上",
  );
  // 远程来源的页面不再被一句「打不开」挡回去。
  const show = functionRegion("showBrowser");
  assert.match(show, /remoteUrlOf\(/, "远程页的地址是 emrg-remote，而不是本机的 file:");
  // 宿主 2026-12-30：换文件时清掉视图的历史——共用的视图会把上一个文件的页面留在「后退」里，
  // 界面上的 tab 却已经写着另一个文件。
  const clearHistory = functionRegion("clearBrowserHistory");
  assert.match(
    clearHistory,
    /clearHistory\(\)|navigationHistory\.clear\(\)/,
    "清历史走视图自己的接口：Electron 31 在 webContents 上，32 起在 navigationHistory 上",
  );
  assert.match(
    show,
    /clearBrowserHistory\(\)/,
    "showBrowser 换了文件要调它，否则 B 的后退会退回 A 那一页",
  );
  assert.doesNotMatch(show, /error: "remote"/, "远程来源不再是拒绝的理由");
});
