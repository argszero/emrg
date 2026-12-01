"use strict";
/**
 * settings_store.test.js — where a settings read comes from, and where a save goes (issue #3277).
 *
 * The defect: `main.js` read and wrote `~/.emrg/config.toml` while the daemon read the same file
 * on its own schedule and a logged-in machine's authoritative copy lived on the configuration
 * service. Nothing on screen said which copy counted.
 *
 * These tests pin the routing decision and the refusal property. `docs/config-service.html`'s
 * acceptance line for the settings page is that a remote-mode save counts **zero** local writes,
 * so the module holds no file handle at all and the destination comes back as a word the caller
 * acts on. The handler-level half — that the caller then obeys it — is in
 * `boot-contract.test.js`, where the real `emrg:saveSettings` arrow runs with a write spy.
 */
const { test } = require("node:test");
const assert = require("node:assert");
const fs = require("node:fs");
const path = require("node:path");

const store = require("../settings_store.js");

const SERVICE = { ok: true, source: "service", rev: 7, toml: '[llm]\nmodel = "old"\n' };
const FILE = { ok: true, source: "file", toml: '[llm]\nmodel = "old"\n' };

test("一个服务端回包读成 service + 版本号", () => {
  const read = store.readReply(SERVICE);
  assert.strictEqual(read.ok, true);
  assert.strictEqual(read.source, "service");
  assert.strictEqual(read.rev, 7);
  assert.strictEqual(read.text, SERVICE.toml);
});

test("一个文件回包读成 file，且不带版本号", () => {
  const read = store.readReply(FILE);
  assert.strictEqual(read.source, "file");
  assert.strictEqual("rev" in read, false, "文件没有可比的版本，带上一个会让保存假装有条件");
});

test("说不清来源的回包被拒，而不是当文件处理", () => {
  // 默认成 file 就等于在已登录的机器上背着宿主写本地文件——正是这次要消除的分叉。
  const read = store.readReply({ ok: true, toml: "" });
  assert.strictEqual(read.ok, false);
  assert.strictEqual(read.kind, "bad_source");
});

test("拒绝帧保留它自己的 kind", () => {
  const read = store.readReply({ ok: false, kind: "unauthorized", status: 401 });
  assert.strictEqual(read.ok, false);
  assert.strictEqual(read.kind, "unauthorized");
  assert.strictEqual(read.status, 401);
});

test("rev: true 不是 1 号版本", () => {
  // Number.isInteger(true) 是 false；用 typeof 就把它读成 1，于是一个布尔值撑起的条件保存
  // 永远不会冲突——这条测的是那个选择。
  const read = store.readReply({ ok: true, source: "service", rev: true, toml: "" });
  assert.strictEqual(read.rev, null);
  const plan = store.planSave(read, { model: "x" });
  assert.strictEqual(plan.ok, false);
  assert.strictEqual(plan.kind, "bad_rev");
});

test("服务端来源的保存带 if_rev，目标是服务端", () => {
  const plan = store.planSave(store.readReply(SERVICE), { model: "gpt-x" });
  assert.strictEqual(plan.ok, true);
  assert.strictEqual(plan.target, "service");
  assert.strictEqual(plan.if_rev, 7);
  assert.match(plan.toml, /gpt-x/);
  assert.strictEqual("path" in plan, false, "这个模块不该知道任何文件路径");
});

test("文件来源的保存目标是文件，且照旧合并写", () => {
  const plan = store.planSave(store.readReply(FILE), { model: "gpt-x", theme: "dark" });
  assert.strictEqual(plan.ok, true);
  assert.strictEqual(plan.target, "file");
  assert.match(plan.toml, /gpt-x/);
  // 一次全量读-改-写：这场保存没点到的键必须原样留着。
  assert.match(plan.toml, /\[client\]/);
  assert.doesNotMatch(plan.toml, /\[gui\]/, "老键 [gui] theme 写回去就等于两个键又并存");
});

test("一个字段不合法，整份不写，并按名字拒绝", () => {
  const plan = store.planSave(store.readReply(SERVICE), { temperature: "热", model: "gpt-x" });
  assert.strictEqual(plan.ok, false);
  assert.strictEqual(plan.field, "temperature");
  assert.match(plan.message, /\[llm\] temperature/);
  assert.strictEqual("toml" in plan, false, "被拒的保存不能带回半份文本让调用方去写");
});

test("空文本是一台还没有配置的机器，不是解析失败", () => {
  const read = store.readReply({ ok: true, source: "file", toml: "" });
  const parsed = store.parse(read.text);
  assert.strictEqual(parsed.ok, true);
  assert.deepStrictEqual(parsed.cfg, {});
  const plan = store.planSave(read, { apiKey: "sk-1", model: "m" });
  assert.strictEqual(plan.ok, true);
  assert.match(plan.toml, /sk-1/);
});

test("读不出来的文本说 bad_toml，而不是抛出去", () => {
  const plan = store.planSave({ ok: true, source: "file", text: "[llm" }, { model: "m" });
  assert.strictEqual(plan.ok, false);
  assert.strictEqual(plan.kind, "bad_toml");
});

test("没读过配置就不能保存", () => {
  const plan = store.planSave({ ok: false, kind: "not_logged_in" }, { model: "m" });
  assert.strictEqual(plan.ok, false);
  assert.strictEqual(plan.kind, "not_logged_in");
});

test("这个模块不打开任何文件：远端模式下写次数为 0 由结构保证", () => {
  const source = fs.readFileSync(path.join(__dirname, "..", "settings_store.js"), "utf8");
  assert.doesNotMatch(source, /require\(\s*["'](node:)?fs["']\s*\)/, "决定写哪里的代码不该能写");
  assert.doesNotMatch(source, /writeFileSync|writeFile\(/, "决定写哪里的代码不该能写");
});

test("每种拒绝都有一句能读给人听的话", () => {
  for (const kind of ["not_logged_in", "unauthorized", "conflict", "timeout", "daemon_unreachable"]) {
    const words = store.refusalMessage(kind);
    assert.ok(words && words.length > 10, `${kind} 的说明太短：${words}`);
  }
  assert.match(store.refusalMessage("not_logged_in"), /configuration service/);
  assert.match(store.refusalMessage("daemon_unreachable"), /daemon/);
});
