"use strict";
/**
 * annotation-wiring.test.js — 浏览器模式批注的接线守卫（宿主 2026-12-03T20:55）。
 *
 * 批注浮框只能画在浏览器视图自己的文档内部：那个视图由主进程合成在应用窗口**之上**，渲染层
 * 里的任何 DOM 图层都盖不住它。这个文件钉住那条路的四段：
 *
 *   1. 视图挂着这个 preload，而且它在打包清单里——v0.3.88 的教训是 preload 在仓里、包里没有，
 *      界面因此根本不存在，而当时测试全绿；
 *   2. 非 file: 文档里它一件事都不做：浮框与选择监听都只在地址判断之后建；
 *   3. 上行只认这个视图自己的 webContents，主进程记着的地址必须是本地文件，文件路径由主进程
 *      从那个地址算出来——页面报的地址、自称的文件，一次都不采信；
 *   4. preload 不给页面任何东西：没有 contextBridge、没有 exposeInMainWorld（注释里提到这些
 *      名字不算调用，所以先剥注释再断言）。
 *
 * 它同时钉住那个打不开的预览面板已经不在了：一套没有入口的功能，不该靠「没人调用」保持安静。
 */

const { test } = require("node:test");
const assert = require("node:assert");
const fs = require("node:fs");
const path = require("node:path");

const GUI = path.join(__dirname, "..");
const MAIN = fs.readFileSync(path.join(GUI, "main.js"), "utf8");
const APP_PRELOAD = fs.readFileSync(path.join(GUI, "preload.js"), "utf8");
const PAGE_PRELOAD = fs.readFileSync(path.join(GUI, "annotation-preload.js"), "utf8");
const SHELL = fs.readFileSync(
  path.join(GUI, "renderer", "src", "components", "Shell.tsx"),
  "utf8",
);

/** 一个函数体：从 `function <name>(` 到该函数自己的收尾行。 */
function functionBody(source, name) {
  const at = source.indexOf(`function ${name}(`);
  assert.ok(at >= 0, `main.js 里找不到 ${name}`);
  const end = source.indexOf("\n  }", at);
  return source.slice(at, end > at ? end : undefined);
}

/** 去掉注释，留下会执行的代码——注释里提到一个名字不是一次调用。 */
function codeOnly(source) {
  return source.replace(/\/\*[\s\S]*?\*\//g, "").replace(/^[ \t]*\/\/.*$/gm, "");
}

test("the browser view loads the annotation preload, and the package ships it", () => {
  const view = functionBody(MAIN, "ensureBrowserView");
  assert.match(view, /preload:\s*path\.join\(__dirname, "annotation-preload\.js"\)/);
  // 一个 preload 不是被 `require` 载入的，所以没有哪条扫描会替它进包；它漏在清单外的症状是
  // 功能整个不存在，而不是一个报错。
  const pkg = JSON.parse(fs.readFileSync(path.join(GUI, "package.json"), "utf8"));
  const files = (pkg.build && pkg.build.files) || [];
  assert.ok(files.includes("annotation-preload.js"), "build.files 必须点名这个 preload");
});

test("a network page gets no interface: the address is asked before anything is built", () => {
  const guard = PAGE_PRELOAD.indexOf('location.protocol !== "file:"');
  assert.ok(guard >= 0, "preload 要先问地址");
  const call = PAGE_PRELOAD.indexOf("main();");
  assert.ok(call > guard, "main() 只在那个判断的 else 里跑");
  assert.strictEqual(PAGE_PRELOAD.lastIndexOf("main();"), call, "只有一处调用点");
  // 浮框与选择监听都建在 main() 里面，所以「唯一的调用点在那个判断的 else 里」就是这一条的全部。
});

test("only this view's own webContents can send a batch up, and the file comes from main", () => {
  const at = MAIN.indexOf('ipcMain.on("emrg:pageAnnotate"');
  assert.ok(at >= 0, "main.js 里没有 emrg:pageAnnotate 的接收处");
  const body = MAIN.slice(at, at + 1200);
  assert.match(body, /browserView\.webContents !== event\.sender/, "发送者必须是这个视图本身");
  assert.match(body, /annotationAllowed\(browserUrl\)/, "地址必须是本地文件，判断来自策略模块");
  // 文件路径由主进程从自己记着的地址算，页面报上来的文件名不算。
  assert.match(body, /fileURLToPath\(browserUrl\)/);
  assert.doesNotMatch(body, /payload\.(file|path)/, "页面自报的路径不进这条链路");
  assert.match(body, /win\.webContents\.send\("emrg:pageAnnotation"/);
});

test("the annotation preload hands the page nothing at all", () => {
  const code = codeOnly(PAGE_PRELOAD);
  assert.doesNotMatch(code, /contextBridge/);
  assert.doesNotMatch(code, /exposeInMainWorld/);
  assert.doesNotMatch(code, /window\.emrg\s*=/);
});

test("closing the panel hides it, so the next selection brings it back", () => {
  // 宿主 2026-12-03T21:47：点关闭之后，再选文字就没有任何反应。原因是关闭把面板从文档里摘掉，
  // 而面板只在文档加载时建一次——一个每个页面只能开一次的功能。关闭只能是隐藏。
  const code = codeOnly(PAGE_PRELOAD);
  assert.doesNotMatch(code, /ui\.host\.remove\(\)/, "关闭或发送都不得把面板摘出文档");
  assert.match(code, /ui\.close\.addEventListener\("click", hide\)/, "关闭绑到隐藏");
  assert.match(code, /style\.display = "none"/, "隐藏就是 display:none");
  // 选字是这一层唯一的手势，也是把面板叫回来的那一个。
  const selectAt = code.indexOf('document.addEventListener("mouseup"');
  assert.ok(selectAt >= 0, "找不到选字处理处");
  const tail = code.slice(selectAt);
  assert.match(tail, /show\(\)/, "选字之后要把面板显示出来");
});

test("the words the person selected travel out of the page, not just the block around them", () => {
  // 宿主 2026-12-03T22:08：整段引文里看不出选中了哪几个字——preload 采集了 `exact`，却在
  // 组装 payload 时丢掉，于是消息里只有整段。这条线要两端都钉住，少一端就静默回退。
  const submitAt = PAGE_PRELOAD.indexOf("const submit = ()");
  assert.ok(submitAt >= 0, "找不到 submit");
  const submit = PAGE_PRELOAD.slice(submitAt, submitAt + 900);
  assert.match(submit, /exact:\s*i\.exact/, "preload 要把选中原文发出去");
  assert.match(SHELL, /const exact = typeof item\.exact === "string"/, "Shell 要读 exact");
  assert.match(SHELL, /rows\.push\(\{\s*\n?\s*exact,/, "Shell 要把 exact 交给组装函数");
});

test("the app subscribes once and the batch leaves through the composer", () => {
  assert.match(APP_PRELOAD, /onPageAnnotation:/);
  assert.match(APP_PRELOAD, /ipcRenderer\.on\("emrg:pageAnnotation"/);
  assert.match(APP_PRELOAD, /removeListener\("emrg:pageAnnotation"/);
  assert.match(SHELL, /onPageAnnotation/);
  // 同一扇门：组装好的消息交给输入框那条路，而不是在这里自己发。
  assert.match(SHELL, /composeMessage\(rows\)/);
  assert.match(SHELL, /setComposerSend\(/);
});

test("the preview panel nobody could open is gone", () => {
  // 宿主 2026-12-03：那个面板没有任何入口——没有按钮、没有菜单、没有快捷键能打开它，批注被
  // 装在一个打不开的视图里。删掉之后，这些通道不该以任何形式留在代码里。
  assert.ok(!fs.existsSync(path.join(GUI, "preview-preload.js")), "preview-preload.js 还在");
  for (const channel of [
    "emrg:previewHtml",
    "emrg:closePreview",
    "emrg:panelResized",
    "emrg:getPreviewState",
    "emrg:previewAnnotate",
    "ensurePreviewView",
    "showPreview",
  ]) {
    assert.ok(MAIN.indexOf(channel) < 0, `main.js 里还留着 ${channel}`);
  }
  for (const api of [
    "previewHtml",
    "closePreview",
    "panelResized",
    "getPreviewState",
    "onPreviewAnnotation",
  ]) {
    assert.ok(APP_PRELOAD.indexOf(api) < 0, `preload.js 还暴露着 ${api}`);
  }
});
