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
 *   5. 批注模式默认关，而且只有一个来源（宿主 2026-12-12T13:55）：页面打开先拿来读，浮框由
 *      文件编辑器那一栏的开关决定，主进程按视图送下去——页面自己既不改它，也没有节点让它改。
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
  const submit = PAGE_PRELOAD.slice(submitAt, submitAt + 1600);
  assert.match(submit, /exact:\s*i\.exact/, "preload 要把选中原文发出去");
  assert.match(SHELL, /const exact = typeof item\.exact === "string"/, "Shell 要读 exact");
  assert.match(SHELL, /rows\.push\(\{\s*\n?\s*exact,/, "Shell 要把 exact 交给组装函数");
  // 宿主 2026-12-09T20:55：发的是完整的定位内容。那条记录是五个字段，页面少送一个，消息里就
  // 少一个，而界面看不出少了——所以两端各钉一次。
  assert.match(submit, /prefix:\s*i\.prefix/, "preload 要把词前 32 字发出去");
  assert.match(submit, /suffix:\s*i\.suffix/, "preload 要把词后 32 字发出去");
  assert.match(submit, /start:\s*i\.start/, "preload 要把起点偏移发出去");
  assert.match(submit, /end:\s*i\.end/, "preload 要把终点偏移发出去");
  // 「换行」不是「\n」：Windows 检出的 Shell.tsx 是 CRLF，只写 \n 的图样在那条腿上永远不匹配，
  // 而源码同一个字都没差。\r?\n 才是在说这件事——两个字段相邻，中间是这一行的换行。
  assert.match(SHELL, /prefix,\r?\n\s*suffix,/, "Shell 要把整条锚点交给组装函数");
});

test("the app subscribes once and the batch leaves through the composer", () => {
  assert.match(APP_PRELOAD, /onPageAnnotation:/);
  assert.match(APP_PRELOAD, /ipcRenderer\.on\("emrg:pageAnnotation"/);
  assert.match(APP_PRELOAD, /removeListener\("emrg:pageAnnotation"/);
  assert.match(SHELL, /onPageAnnotation/);
  // 同一扇门：组装好的消息填进输入框（宿主 2026-12-18：批注先落到输入框，宿主可以再补充），
  // 不是在这里自己发出去。
  assert.match(SHELL, /composeMessage\(rows\)/);
  assert.match(SHELL, /setComposerInsert\(/);
  assert.doesNotMatch(
    SHELL,
    /composeMessage\(rows\)[\s\S]{0,200}setComposerSend\(/,
    "批注不再直接发送：它进输入框",
  );
});

test("a box is the second gesture, and it is the one that owns the drag", () => {
  // 宿主 2026-12-04T12:03：页面上一块图、一张表、一处错的留白，选字指不清，只有框住才指得清。
  const code = codeOnly(PAGE_PRELOAD);
  // 两种手势并排，一次只开一种——它们是同一次拖拽，不能同时听着。
  assert.match(code, /textMode\.textContent = "选字"/);
  assert.match(code, /regionMode\.textContent = "画框"/);
  assert.match(code, /setMode\("text"\)/, "打开页面时是选字");
  assert.match(code, /aria-pressed/, "当前是哪种手势要看得出");
  // 画框靠一层接管拖拽的覆盖层，而且只在画框模式里出现：常驻的话页面上的链接一个都点不动。
  assert.match(code, /overlay\.addEventListener\("mousedown"/);
  assert.match(code, /overlay\.addEventListener\("mouseup"/);
  assert.match(code, /overlay\.style\.display = next === "region"/);
  // 选字那条路在画框模式里必须停下：同一段拖拽只能是一种手势。
  assert.match(code, /if \(mode !== "text"\) return;/);
});

test("a box travels as a box: the numbers the page measured, and what it covered", () => {
  const code = codeOnly(PAGE_PRELOAD);
  // 页面只报它量到的四个数加页面尺寸；百分比在渲染层算，那里有测试钉着。
  const submitAt = code.indexOf("const submit = ()");
  assert.ok(submitAt >= 0, "找不到 submit");
  const submit = code.slice(submitAt, submitAt + 1600);
  assert.match(submit, /kind: "region"/);
  assert.match(submit, /box: i\.box/);
  assert.match(submit, /page: i\.page/);
  assert.match(submit, /inside: i\.inside/);
  // 框里的东西两层：一块区域里的文字，和页面自己给出的对象名。
  assert.match(code, /const textInBox = \(vp\) =>/);
  assert.match(code, /const insideOfBox = \(vp\) =>/);
  assert.match(code, /elementsFromPoint/);
  // 一个点不是框。
  assert.match(code, /BOX_MIN_SIDE/);
  // 框留在页面上的位置按文档坐标画，滚动时跟着页面走，而不是跟着窗口。
  assert.match(code, /window\.scrollX/);
});

test("the panel says what a box holds, and deleting it takes the box off the page", () => {
  const code = codeOnly(PAGE_PRELOAD);
  assert.match(code, /框内：\$\{item\.inside\.join/);
  assert.match(code, /const dropPaint = \(item\) =>/);
  // 删一条批注要把它的框一起摘掉，否则页面上留着一个解释不了自己的方框。
  const delAt = code.indexOf('del.addEventListener("click"');
  assert.ok(delAt >= 0, "找不到删除按钮");
  assert.match(code.slice(delAt, delAt + 200), /dropPaint\(item\)/);
});

test("the renderer turns the page's pixels into the standard rectangle", () => {
  // `xywh=percent:…` 是 W3C Web Annotation 已有的写法，不是这里自造的。
  assert.match(SHELL, /normalizeRegion\(px, size\)/);
  assert.match(SHELL, /regionSelector\(rect\)/);
  assert.match(SHELL, /sourceLine\(file, regionSelector\(rect\)\)/);
  // 算不出矩形的框不发：一个指向不存在的矩形，比没有这条批注更糟。
  assert.match(SHELL, /if \(!rect\) continue;/);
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

test("批注模式默认关：页面载入不再自己把浮框打开（宿主 2026-12-12T13:55）", () => {
  const code = codeOnly(PAGE_PRELOAD);
  assert.match(code, /let annoOn = false/, "默认值必须是关");
  // 载入过程中一次 show() 都不许有。以前它在 main() 里无条件调一次，于是每个本地页面一打开
  // 就是批注模式，得先关掉才有地方读页面。
  const mainAt = code.indexOf("function main()");
  const modeAt = code.indexOf("let annoOn = false", mainAt);
  assert.ok(mainAt >= 0 && modeAt > mainAt, "找不到模式开关在 main() 里的位置");
  assert.doesNotMatch(
    code.slice(mainAt, modeAt),
    /^\s*show\(\);$/m,
    "载入时不得自己 show()",
  );
  // 开关只有这一个来源：主进程按视图送进来
  assert.match(code, /ipcRenderer\.on\("emrg:annoMode"/);
  assert.match(code, /const setAnnoOn = \(next\) => \{/);
  // 关着的时候选字就是选字：这一层不改 DOM，也没有浮框可叫回来
  const selectAt = code.indexOf('document.addEventListener("mouseup"');
  assert.ok(selectAt >= 0, "找不到选字处理处");
  assert.match(code.slice(selectAt, selectAt + 400), /if \(!annoOn\) return;/, "选字那条路要读这个开关");
});

test("开关走完整条路：渲染层发出，主进程只认自己的窗口，再按视图送下去", () => {
  assert.match(
    APP_PRELOAD,
    /setAnnoMode: \(on\) => ipcRenderer\.send\("emrg:annoMode", !!on\)/,
    "渲染层要有一条发得出去的路",
  );
  // 开关是主进程的状态，不是页面的
  assert.match(MAIN, /let browserAnnoOn = false/);
  assert.match(MAIN, /ipcMain\.on\("emrg:annoMode"/);
  // 页面那边没有任何一条能改它的路：发送者必须是窗口自己的渲染层
  assert.match(MAIN, /event\.sender !== win\.webContents\) return;/);
  // 每次载入补送一次，否则翻一页批注就悄悄没了，而界面上没有任何东西说为什么
  const view = functionBody(MAIN, "ensureBrowserView");
  assert.match(view, /did-finish-load/);
  assert.match(view, /send\("emrg:annoMode", browserAnnoOn\)/);
});
