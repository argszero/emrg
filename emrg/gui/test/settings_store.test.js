"use strict";
/**
 * settings_store.test.js — where a settings read comes from, and what a save carries
 * (issue #3277, design 2026-12-12 §01).
 *
 * The defect: `main.js` read and wrote `~/.emrg/config.toml` while the daemon read the same
 * file on its own schedule and a logged-in machine's authoritative copy lived on the
 * configuration service. Nothing on screen said which copy counted.
 *
 * The design answers with one source: the daemon asks the service for this machine's active
 * profile and holds it in memory, and the page reads it with `get_config` and writes it with
 * `set_config`. There is no local copy to fall back to — a local copy is the second source
 * this design removes — so the module holds no file handle at all, and every refusal it can
 * answer (not logged in, no profile selected, unparseable text) is a refusal rather than a
 * quiet turn to a file.
 *
 * The handler-level half — that `main.js` obeys the plan and sends it — is in
 * `boot-contract.test.js`, where the real `emrg:saveSettings` arrow runs against a stub
 * connection.
 */
const { test } = require("node:test");
const assert = require("node:assert");
const fs = require("node:fs");
const path = require("node:path");

const store = require("../settings_store.js");
const fields = require("../config_fields.js").FIELDS;

/**
 * One `get_config` reply as the daemon sends it: the profile this machine selected, its text,
 * and the login that made it reachable. `logged_in: false` is a machine with no key file yet —
 * a state the page shows as "log in", not as a read failure.
 */
const FRAME = {
  ok: true,
  logged_in: true,
  login: "someone",
  active: "default",
  rev: 7,
  profiles: [{ name: "default", rev: 7 }],
  toml: '[llm]\nmodel = "old"\n\n[gui]\ntheme = "light"\n',
};
const OLD = '[llm]\nmodel = "old"\n';

/** The read a page holds after one frame. */
function read(frame) {
  return store.readReply(frame || FRAME);
}

test("一个回包读成这台机器的 profile、它的名字与文本", () => {
  const r = read();
  assert.strictEqual(r.ok, true);
  assert.strictEqual(r.loggedIn, true);
  assert.strictEqual(r.activeName, "default");
  assert.deepStrictEqual(r.profiles, [{ name: "default", rev: 7 }]);
  assert.strictEqual(r.text, FRAME.toml);
});

test("没登录的回包不带可写的文本", () => {
  // A page that kept the text would save onto a profile this machine cannot reach; the empty
  // text is what makes the save refuse instead of writing something half-remembered.
  const r = store.readReply({ ok: true, logged_in: false, toml: FRAME.toml });
  assert.strictEqual(r.loggedIn, false);
  assert.strictEqual(r.text, "");
  const plan = store.planSave(r, { model: "gpt-x" });
  assert.strictEqual(plan.ok, false);
  assert.strictEqual(plan.kind, "not_logged_in");
});

test("没有选 profile 的机器不能保存，也不是回落到文件", () => {
  const r = store.readReply({ ok: true, logged_in: true, active: "", toml: OLD });
  assert.strictEqual(r.activeName, "");
  const plan = store.planSave(r, { model: "gpt-x" });
  assert.strictEqual(plan.ok, false);
  assert.strictEqual(plan.kind, "no_active_profile");
  assert.match(plan.message, /selected no profile/);
});

test("拒绝帧保留它自己的 kind 与状态", () => {
  const r = store.readReply({ ok: false, kind: "unauthorized", status: 401 });
  assert.strictEqual(r.ok, false);
  assert.strictEqual(r.kind, "unauthorized");
  assert.strictEqual(r.status, 401);
});

test("没带文本的回包被拒，而不是当成一台空配置的机器", () => {
  const r = store.readReply({ ok: true, logged_in: true, active: "default" });
  assert.strictEqual(r.ok, false);
  assert.strictEqual(r.kind, "bad_reply");
});

test("一次保存只带动了的那一个键", () => {
  const plan = store.planSave(read(), { model: "gpt-x" });
  assert.strictEqual(plan.ok, true);
  assert.strictEqual(plan.profile, "default");
  assert.deepStrictEqual(plan.set, { "llm.model": "gpt-x" });
  assert.deepStrictEqual(plan.unset, []);
  assert.strictEqual(plan.changed, 1);
  assert.strictEqual("toml" in plan, false, "这场保存不产出全文，也就不可能整份覆盖");
  assert.strictEqual("path" in plan, false, "这个模块不该知道任何文件路径");
});

test("没动任何键的保存是一个空请求", () => {
  // The half that keeps another machine's write: a control the host opened and closed without
  // changing sends nothing, so the service is not asked to rewrite a profile nobody edited.
  const plan = store.planSave(read(), { model: "old" });
  assert.strictEqual(plan.ok, true);
  assert.deepStrictEqual(plan.set, {});
  assert.deepStrictEqual(plan.unset, []);
  assert.strictEqual(plan.changed, 0);
});

test("主题写在 [client] 并把老键 [gui] theme 清掉", () => {
  // One key (issue #3013): the TUI reads `[client] theme`, so a save writes that one and clears
  // the legacy spelling — otherwise both keys ride along and the two readers disagree.
  const plan = store.planSave(read(), { theme: "dark" });
  assert.strictEqual(plan.ok, true);
  assert.strictEqual(plan.set["client.theme"], "dark");
  assert.deepStrictEqual(plan.unset, ["gui.theme"]);
});

test("模型表整数组是一个字段，老条目的高级字段留着", () => {
  const frame = {
    ...FRAME,
    toml: '[llm]\nmodel = "old"\n\n[[llm.models]]\nname = "a"\nmodel = "a-real"\nvision = true\n',
  };
  const plan = store.planSave(read(frame), { models: [{ name: "a" }, { name: "b" }] });
  assert.strictEqual(plan.ok, true);
  assert.deepStrictEqual(plan.set["llm.models"], [
    { name: "a", model: "a-real", vision: true },
    { name: "b" },
  ]);
});

test("一个字段不合法，整份不发，并按名字拒绝", () => {
  const plan = store.planSave(read(), { temperature: "热", model: "gpt-x" });
  assert.strictEqual(plan.ok, false);
  assert.strictEqual(plan.field, "temperature");
  assert.match(plan.message, /\[llm\] temperature/);
  assert.strictEqual("set" in plan, false, "被拒的保存不能带回半份请求让调用方去发");
});

test("空文本是一台还没有配置的机器，不是解析失败", () => {
  const r = store.readReply({ ok: true, logged_in: true, active: "default", toml: "" });
  const parsed = store.parse(r.text);
  assert.strictEqual(parsed.ok, true);
  assert.deepStrictEqual(parsed.cfg, {});
  const plan = store.planSave(r, { apiKey: "sk-1", model: "m" });
  assert.strictEqual(plan.ok, true);
  assert.deepStrictEqual(plan.set, { "llm.api_key": "sk-1", "llm.model": "m" });
});

test("读不出来的文本说 bad_toml，而不是抛出去", () => {
  const r = store.readReply({ ok: true, logged_in: true, active: "default", toml: "[llm" });
  const plan = store.planSave(r, { model: "m" });
  assert.strictEqual(plan.ok, false);
  assert.strictEqual(plan.kind, "bad_toml");
  assert.match(plan.message, /could not parse/);
});

test("没读过配置就不能保存", () => {
  const plan = store.planSave({ ok: false, kind: "not_logged_in" }, { model: "m" });
  assert.strictEqual(plan.ok, false);
  assert.strictEqual(plan.kind, "not_logged_in");
});

test("整份文本改写的请求仍只带移动过的键", () => {
  // What the ATP login uses: it rewrites some keys of the text it read, and the request must
  // still name only those.
  const text = '[llm]\nmodel = "new"\napi_key = "sk-other"\n\n[gui]\ntheme = "light"\n';
  const plan = store.planWrite(read(), text);
  assert.strictEqual(plan.ok, true);
  assert.deepStrictEqual(Object.keys(plan.set).sort(), ["llm.api_key", "llm.model"]);
  assert.deepStrictEqual(plan.unset, []);
});

test("这个模块不打开任何文件：唯一来源是 daemon 时写本地为 0 由结构保证", () => {
  const source = fs.readFileSync(path.join(__dirname, "..", "settings_store.js"), "utf8");
  assert.doesNotMatch(source, /require\(\s*["'](node:)?fs["']\s*\)/, "决定写哪里的代码不该能写");
  assert.doesNotMatch(source, /writeFileSync|writeFile\(/, "决定写哪里的代码不该能写");
});

test("接口地址随保存一起发", () => {
  // 实测 2026-12-14：安装版 0.3.107 上建了 oMLX，填了接口地址、API key、模型，界面说保存了，
  // 服务也答 `ok` 并给了新 rev，而 profile 里根本没有 `base_url` 这个键——切走再切回来，地址
  // 是空的。原因就在这个函数：custom 条目它一个一个点名写，`baseUrl` 从来没被点名。
  const plan = store.planSave(read(), { baseUrl: "https://mlx.example:8080/v1" });
  assert.strictEqual(plan.ok, true);
  assert.deepStrictEqual(plan.set, { "llm.base_url": "https://mlx.example:8080/v1" });
});

test("清空接口地址是去掉这个键，不是写一个空串", () => {
  // 空串是一个值，而且是 daemon 会照着去连的地址；没填过也没写过时更不该发请求。
  const wrote = read({ ...FRAME, toml: '[llm]\nbase_url = "https://old.example/v1"\n' });
  const cleared = store.planSave(wrote, { baseUrl: "" });
  assert.strictEqual(cleared.ok, true);
  assert.deepStrictEqual(cleared.set, {});
  assert.deepStrictEqual(cleared.unset, ["llm.base_url"]);

  const never = store.planSave(read(), { baseUrl: "" });
  assert.deepStrictEqual(never.set, {});
  assert.deepStrictEqual(never.unset, []);
});

test("清单里每个 custom 条目都有一条写它的路", () => {
  // 这条守的是类别而不是某一个键：一个条目画在表单上、值却没有任何一行写进文档时，保存会
  // 报成功而配置不动。清单是唯一来源，所以守卫也从清单出发——新加一个 custom 条目而忘了写，
  // 这里就红。
  const value = {
    apiKey: "sk-test",
    baseUrl: "https://probe.example/v1",
    model: "probe-model",
    models: [{ name: "probe-model" }],
    theme: "dark",
  };
  // 两个条目写的不是自己的落点：模型表整数组一个字段，主题写 `[client]` 并清掉老键。
  const lands = { models: "llm.models", theme: "client.theme" };
  const custom = fields.filter((f) => f.control === "custom");
  assert.ok(custom.length >= 5, `custom 条目只有 ${custom.length} 个，这份守卫没读到清单`);
  for (const entry of custom) {
    const plan = store.planSave(read(), { [entry.ipc]: value[entry.ipc] });
    assert.strictEqual(plan.ok, true, `${entry.ipc}: 保存被拒了`);
    const at = lands[entry.ipc] || `${entry.section}.${entry.key}`;
    assert.ok(
      plan.set[at] !== undefined || plan.unset.includes(at),
      `${entry.ipc}: 没有写 ${at}，保存会报成功而配置不动`,
    );
  }
});

test("每种拒绝都有一句能读给人听的话", () => {
  const kinds = [
    "not_logged_in",
    "no_active_profile",
    "unauthorized",
    "bad_toml",
    "bad_reply",
    "timeout",
    "daemon_unreachable",
  ];
  for (const kind of kinds) {
    const words = store.refusalMessage(kind);
    assert.ok(words && words.length > 10, `${kind} 的说明太短：${words}`);
  }
  assert.match(store.refusalMessage("not_logged_in"), /configuration service/);
  assert.match(store.refusalMessage("daemon_unreachable"), /daemon/);
});

/**
 * 「新建配置」这一步的判据（measured 2026-12-14 on an installed 0.3.108）。
 *
 * `put_profile` writes the **whole** document, so an empty body sent under a name the account
 * already holds erases that configuration — its key, its address and its model list. The host
 * reported exactly that as "I set it and it did not save, switching back it is empty": he had
 * typed an existing name into the new-profile box.
 */
test("createPlan: a name the account already holds is switched to, never written over", () => {
  const read = store.readReply({
    ok: true,
    logged_in: true,
    active: "default",
    toml: "",
    profiles: [
      { name: "default", rev: 7 },
      { name: "oMLX", rev: 5 },
    ],
  });
  assert.deepEqual(store.createPlan(read, "oMLX"), { ok: true, profile: "oMLX", create: false });
});

test("createPlan: a name the account does not hold is created, trimmed", () => {
  const read = store.readReply({
    ok: true,
    logged_in: true,
    active: "default",
    toml: "",
    profiles: [{ name: "default", rev: 7 }],
  });
  assert.deepEqual(store.createPlan(read, "  oMLX "), { ok: true, profile: "oMLX", create: true });
});

test("createPlan: an account with no profile at all is still a create, not a refusal", () => {
  // `active: null` is the state the new-profile box exists for, so the missing selection
  // cannot be the refusal that keeps it out.
  const read = store.readReply({
    ok: true,
    logged_in: true,
    active: null,
    toml: "",
    profiles: [],
  });
  assert.deepEqual(store.createPlan(read, "default"), { ok: true, profile: "default", create: true });
});

test("createPlan: no login or no name is a refusal, and creates nothing", () => {
  const out = store.createPlan(store.readReply({ ok: true, logged_in: false, toml: "" }), "oMLX");
  assert.equal(out.ok, false);
  assert.equal(out.kind, "not_logged_in");
  const unnamed = store.createPlan(
    store.readReply({ ok: true, logged_in: true, active: "default", toml: "", profiles: [] }),
    "   ",
  );
  assert.equal(unnamed.ok, false);
  assert.equal(unnamed.kind, "bad_request");
});
