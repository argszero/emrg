"use strict";
/**
 * preview-annotation-wiring.test.js — 预览页批注的接线守卫（宿主 2026-12-03T18:38:18）。
 *
 * 预览是一个 `WebContentsView` 子视图，由主进程合成在应用窗口**之上**：渲染层里的任何 DOM
 * 图层都盖不住它。所以批注浮框只能画在那个文档内部，而这个文件钉住这条路的三段接线：
 *
 *   1. 预览视图挂着批注 preload，**内嵌浏览器视图没有**——后者页面碰不到 window.emrg 是它
 *      存在的边界（main.js 的注释把这条写成了规则），顺手带上就等于破掉它；
 *   2. 上行只认预览视图自己的 webContents：别的发送者自称「这是预览里的批注」不算；
 *   3. preload 不给页面任何东西——没有 contextBridge、没有 exposeInMainWorld，浮框与 IPC
 *      全在 preload 自己的世界里（注释里提到这些名字不算调用，所以先剥注释再断言）。
 */

const { test } = require("node:test");
const assert = require("node:assert");
const fs = require("node:fs");
const path = require("node:path");

const GUI = path.join(__dirname, "..");
const MAIN = fs.readFileSync(path.join(GUI, "main.js"), "utf8");
const APP_PRELOAD = fs.readFileSync(path.join(GUI, "preload.js"), "utf8");
const PREVIEW_PRELOAD = fs.readFileSync(path.join(GUI, "preview-preload.js"), "utf8");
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

test("the preview view loads the annotation preload", () => {
  const preview = functionBody(MAIN, "ensurePreviewView");
  assert.match(preview, /preload:\s*path\.join\(__dirname, "preview-preload\.js"\)/);
});

test("the embedded browser keeps none, so a remote page still reaches nothing", () => {
  const browser = functionBody(MAIN, "ensureBrowserView");
  assert.doesNotMatch(codeOnly(browser), /preload/);
});

test("the preview preload hands the page nothing at all", () => {
  const code = codeOnly(PREVIEW_PRELOAD);
  assert.doesNotMatch(code, /contextBridge/);
  assert.doesNotMatch(code, /exposeInMainWorld/);
  assert.doesNotMatch(code, /window\.emrg\s*=/);
});

test("only the preview view's own webContents can send a batch up, and the file comes from main", () => {
  const at = MAIN.indexOf('ipcMain.on("emrg:previewAnnotate"');
  assert.ok(at >= 0, "main.js 里没有 emrg:previewAnnotate 的接收处");
  const body = MAIN.slice(at, at + 900);
  assert.match(body, /previewView\.webContents !== event\.sender/);
  // 文件路径取主进程记着的 previewPath，不信页面报上来的地址
  assert.match(body, /file:\s*previewPath/);
  assert.match(body, /win\.webContents\.send\("emrg:previewAnnotate"/);
});

test("the app subscribes once and the batch leaves through the composer", () => {
  assert.match(APP_PRELOAD, /onPreviewAnnotation:/);
  assert.match(APP_PRELOAD, /ipcRenderer\.on\("emrg:previewAnnotate"/);
  assert.match(APP_PRELOAD, /removeListener\("emrg:previewAnnotate"/);
  assert.match(SHELL, /onPreviewAnnotation/);
  // 同一扇门：组装好的消息交给输入框那条路，而不是在这里自己发
  assert.match(SHELL, /composeMessage\(rows\)/);
  assert.match(SHELL, /setComposerSend\(/);
});
