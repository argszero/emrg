"use strict";
/**
 * gui-log-rotation.test.js — GUI 日志有上限（measured 2026-12-28）。
 *
 * `~/.emrg/global/logs/emrg-gui.log` 当天 25 MiB，而旁边 daemon 的 `emrgd.log` 被
 * `RotatingFileHandler(maxBytes=10 MiB, backupCount=3)` 定住。差别只在 `createLogger`：
 * 它用纯 append 打开，一次都没滚过，于是文件等于 GUI 全部运行时间的总和。
 *
 * 为什么断言源码形状：`main.js` 是 Electron 主进程，`node --test` 里 require 不了它，
 * 而把「判断大小再改名」在测试里重写一遍守的是副本、不是那个写入方。所以这里读的
 * 就是 `createLogger` 本体：阈值是数字、判的是同一个路径的大小、滚的是同一个路径，
 * 并且滚发生在 `openSync` 之前 —— 三条缺一，文件就能重新长到没有边。
 */
const { test } = require("node:test");
const assert = require("node:assert");
const fs = require("node:fs");
const path = require("node:path");

const MAIN_JS = path.join(__dirname, "..", "main.js");
const source = fs.readFileSync(MAIN_JS, "utf8");

/** 注释不是代码：剥块注释，再剥行注释（`://` 不是行注释的起点）。 */
function stripComments(src) {
  const withoutBlocks = src.replace(/\/\*[\s\S]*?\*\//g, "");
  return withoutBlocks.replace(/(^|[^:])\/\/[^\n]*/g, "$1");
}

const CODE = stripComments(source);

/** `createLogger` 的函数体：从它的声明到下一个顶层 `function` 之前。 */
function createLoggerBody() {
  const start = CODE.indexOf("function createLogger()");
  assert.ok(start >= 0, "main.js must still declare function createLogger()");
  const rest = CODE.slice(start + 1);
  const next = rest.indexOf("\n  function ");
  return next < 0 ? CODE.slice(start) : CODE.slice(start, start + 1 + next);
}

const BODY = createLoggerBody();

test("the GUI log has a numeric byte ceiling", () => {
  const m = BODY.match(/const LOG_MAX_BYTES = (\d+) \* 1024 \* 1024;/);
  assert.ok(m, "createLogger must declare LOG_MAX_BYTES as a numeric literal");
  const bytes = Number(m[1]) * 1024 * 1024;
  assert.ok(bytes > 0 && bytes <= 20 * 1024 * 1024,
    `the ceiling must be a real bound, got ${bytes} bytes`);
});

test("the size of that same path is what is compared against it", () => {
  assert.match(BODY, /fs\.statSync\(logPath\)\.size > LOG_MAX_BYTES/,
    "the comparison must read the size of the log it is about to open");
});

test("the roll renames that path aside, before the append is opened", () => {
  const roll = BODY.indexOf("fs.renameSync(logPath,");
  const open = BODY.indexOf("fs.openSync(logPath,");
  assert.ok(roll >= 0, "the oversized log must be rolled with fs.renameSync(logPath, …)");
  assert.ok(open >= 0, "createLogger must still open the log");
  assert.ok(roll < open, "the roll must happen before fs.openSync opens the file again");
  assert.match(BODY.slice(roll, roll + 60), /\$\{logPath\}\.1`|logPath \+ ['"]\.1['"]/,
    "the rolled copy must land at <logPath>.1 — one backup, not an unbounded family");
});
