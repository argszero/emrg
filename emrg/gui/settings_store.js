"use strict";
/**
 * settings_store.js — what the settings page sends, and to which keys.
 *
 * The daemon is the only reader and the only writer of the configuration (design §01): the
 * page asks it with `get_config` and saves with `set_config`, and nothing here touches a file.
 *
 * **The rule, once.** A save carries the keys it changed and no others. `planSave` compares the
 * form against the profile that was read and answers `{set, unset}` — so the service's comments,
 * its key order, the keys this client's version does not recognise, and the keys another machine
 * wrote since this page opened all survive: none of them appears in the request. A value that is
 * the same before and after is not sent either, which is what makes a save of one control one key.
 *
 * **Why the decision lives here.** `main.js` is an Electron main script that no test can import,
 * so a decision left inside it is a decision nothing measures. What this module keeps from
 * `config_fields.js` is its property — a value of the wrong shape is refused by name, and a
 * refusal writes nothing, locally or remotely.
 *
 * **Nothing here touches the disk.** `planSave` answers the keys; the caller sends them.
 */

const { parse: parseToml } = require("smol-toml");

const configFields = require("./config_fields.js");
const themeSetting = require("./theme_setting.js");

/** Payload keys that are a plain string in the file (the `custom` widgets of `config_fields.js`). */
const CUSTOM_STRING_IPC = configFields.FIELDS
  .filter((f) => f.control === "custom" && f.widget !== "models")
  .map((f) => f.ipc)
  .concat(["lang"]);

/** A table, as opposed to a TOML array or a leaf. */
function isTable(value) {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}

/**
 * A parsed document as dotted paths to leaves.
 *
 * An array is a leaf on purpose: `[[llm.models]]` is one field from the form's side (the model
 * list), so editing one row re-sends the whole array — and a nested object is not a leaf, so
 * `[llm] usage` travels as `llm.usage.include_usage`.
 */
function flatten(doc, prefix, out) {
  const into = out || {};
  for (const [key, value] of Object.entries(doc || {})) {
    const at = prefix ? `${prefix}.${key}` : key;
    if (isTable(value)) flatten(value, at, into);
    else into[at] = value;
  }
  return into;
}

/** Whether two leaves are the same value, key order included for an array of tables. */
function sameLeaf(a, b) {
  if (a === b) return true;
  if (a === undefined || b === undefined) return false;
  return JSON.stringify(a) === JSON.stringify(b);
}

/**
 * One `get_config` reply, read as the profile this machine runs on.
 *
 * `logged_in: false` is not a failure — it is a machine that has no key file yet, and the answer
 * is the login rather than a retry. A reply that is not logged in must not carry a body this
 * client would save on top of, so `text` is empty in that case whatever the frame holds.
 */
function readReply(frame) {
  const f = frame || {};
  if (f.ok === false) {
    return {
      ok: false,
      kind: typeof f.kind === "string" && f.kind ? f.kind : "unknown",
      status: f.status,
    };
  }
  if (typeof f.toml !== "string") {
    return {
      ok: false,
      kind: "bad_reply",
      message: "the daemon answered no configuration text, so there is nothing to show",
    };
  }
  const loggedIn = f.logged_in === true;
  return {
    ok: true,
    loggedIn,
    login: typeof f.login === "string" ? f.login : "",
    profiles: Array.isArray(f.profiles)
      ? f.profiles
          .filter((p) => p && typeof p.name === "string")
          .map((p) => ({ name: p.name, rev: Number.isInteger(p.rev) ? p.rev : 0 }))
      : [],
    activeName: typeof f.active === "string" && f.active ? f.active : "",
    rev: Number.isInteger(f.rev) ? f.rev : 0,
    text: loggedIn ? f.toml : "",
  };
}

/** The read's text as a document, or the refusal that says it could not be parsed. */
function documentOf(text) {
  if (!text || !String(text).trim()) return { ok: true, doc: {} };
  try {
    const doc = parseToml(String(text));
    if (!isTable(doc)) return { ok: false, kind: "bad_toml" };
    return { ok: true, doc };
  } catch {
    return { ok: false, kind: "bad_toml" };
  }
}

/**
 * What changed between two documents, as the request the service takes.
 *
 * Only the differing paths travel. A path present in the old document and gone in the new one is
 * cleared with `unset` rather than an empty string, because an empty string is itself a value —
 * and a path a new one has replaced as a table (`llm.models` over `llm.models`) is not unset.
 */
function diff(before, after, profile) {
  const a = flatten(before);
  const b = flatten(after);
  const set = {};
  for (const [at, value] of Object.entries(b)) {
    if (!sameLeaf(a[at], value)) set[at] = value;
  }
  const setPaths = Object.keys(set);
  const unset = Object.keys(a).filter((at) => {
    if (at in b) return false;
    // A table the new document writes below this path is not gone, only reshaped.
    return !setPaths.some((q) => q.startsWith(`${at}.`));
  });
  return { ok: true, profile, set, unset, changed: setPaths.length + unset.length };
}

/** The refusal a caller cannot route: nothing was read, or the machine is not logged in. */
function routeRefusal(read) {
  if (!read || !read.ok) {
    return {
      ok: false,
      kind: (read && read.kind) || "unknown",
      message: (read && read.message) || refusalMessage((read && read.kind) || "unknown"),
    };
  }
  if (read.loggedIn !== true) {
    return { ok: false, kind: "not_logged_in", message: refusalMessage("not_logged_in") };
  }
  if (!read.activeName) {
    return { ok: false, kind: "no_active_profile", message: refusalMessage("no_active_profile") };
  }
  return null;
}

/**
 * 「新建配置」这一步：这个名字是要新建，还是已经在了。
 *
 * 服务端的 `put_profile` 写的是**整份文档**，`body: ""` 就是一份空配置——所以对一个已有的
 * 名字发它，等于把那份配置连同 Key、接口地址、模型一起抹掉。界面随后如实显示空，宿主读到的
 * 却是「我设置了，没保存住」。这个动作在装了 0.3.108 的机器上被走过一遍（2026-12-14）：同一
 * 个名字再点一次「新建」，配置从四个键变成零个，屏幕上写的是「已建好并切到 …」。
 *
 * 判存在性在这里，一次读就够：名字已在账号里 → 只切过去，一个字都不写。
 */
function createPlan(read, name) {
  if (!read || !read.ok) {
    return {
      ok: false,
      kind: (read && read.kind) || "unknown",
      message: (read && read.message) || refusalMessage((read && read.kind) || "unknown"),
    };
  }
  // 账号里一个配置都没有，正是新建的正当场景，所以这里不要求 `activeName`：`routeRefusal`
  // 那条说的是「一次保存没有落点」，而这里正在造那个落点。
  if (read.loggedIn !== true) {
    return { ok: false, kind: "not_logged_in", message: refusalMessage("not_logged_in") };
  }
  if (typeof name !== "string" || !name.trim()) {
    return { ok: false, kind: "bad_request", message: "a new profile needs a name" };
  }
  const target = name.trim();
  const exists = (read.profiles || []).some((p) => p && p.name === target);
  return { ok: true, profile: target, create: !exists };
}

/**
 * A whole document, diffed against the one that was read.
 *
 * This is what a caller that produces text rather than field values uses — the ATP login rewrites
 * four keys of the text it read — so the request is still only the keys that moved.
 */
function planWrite(read, text) {
  const refusal = routeRefusal(read);
  if (refusal) return refusal;
  const before = documentOf(read.text);
  if (!before.ok) return { ok: false, kind: before.kind, message: refusalMessage(before.kind) };
  const after = documentOf(text);
  if (!after.ok) return { ok: false, kind: after.kind, message: refusalMessage(after.kind) };
  return diff(before.doc, after.doc, read.activeName);
}

/**
 * The form's payload as the values this module writes, with each one's type settled.
 *
 * The payload's keys are the renderer's (`apiKey`, `model`, `theme`, `lang`), and each is a
 * plain string in the file; `models` is the one structured field, sent as
 * `[{name, model?, vision?}]` and written as `[[llm.models]]` with `name` required. A row with
 * no name is dropped rather than written nameless — the renderer's empty row is a blank the host
 * has not filled in yet, not a model called "".
 */
function validate(c) {
  const out = {};
  for (const k of CUSTOM_STRING_IPC) {
    if (c[k] !== undefined) out[k] = typeof c[k] === "string" ? c[k] : String(c[k]);
  }
  if (Array.isArray(c.models)) {
    out.models = c.models
      .filter((m) => m && typeof m === "object")
      .map((m) => {
        const name = String(m.name || "").trim();
        if (!name) return null;
        const item = { name };
        if (m.model && String(m.model).trim() && String(m.model).trim() !== name) {
          item.model = String(m.model).trim();
        }
        if (m.vision !== undefined) item.vision = Boolean(m.vision);
        return item;
      })
      .filter(Boolean);
  }
  return out;
}

/**
 * The save: what was read plus what the form sent, answered as the keys to send.
 *
 * Returns one of:
 *
 *   `{ok: true, profile, set, unset, changed}` — send it as `set_config`, write no file
 *   `{ok: false, field, message}`              — a value refused by name, nothing written
 *   `{ok: false, kind, message}`               — the save has nowhere to go
 *
 * The order is the property: every value is validated **before** anything is returned as
 * sendable, so a form with one bad field produces no request at all.
 */
function planSave(read, payload) {
  const refusal = routeRefusal(read);
  if (refusal) return refusal;
  const parsed = documentOf(read.text);
  if (!parsed.ok) return { ok: false, kind: parsed.kind, message: refusalMessage(parsed.kind) };

  const cfg = validate(payload || {});
  // The read document is the base, so every key this call does not name survives untouched — and
  // an untouched key is also not sent, which is the half that keeps another machine's write.
  const next = JSON.parse(JSON.stringify(parsed.doc));
  next.llm = isTable(next.llm) ? next.llm : {};
  if (cfg.apiKey !== undefined) next.llm.api_key = cfg.apiKey;
  // The interface address travels with the save like every other key. It did not (measured
  // 2026-12-14 on an installed 0.3.107: the form reported the save, the service answered
  // `ok` with a new revision, and the profile held no `base_url` at all), because this
  // function names the custom entries one by one and this one was never named.
  //
  // A cleared box is the key's **absence**, not an empty string: the service takes `unset`
  // for the first and the daemon then uses its default, while `""` is a value it would try
  // to reach.
  if (cfg.baseUrl !== undefined) {
    if (cfg.baseUrl.trim() === "") delete next.llm.base_url;
    else next.llm.base_url = cfg.baseUrl.trim();
  }
  if (cfg.model !== undefined) next.llm.model = cfg.model;
  if (cfg.theme !== undefined) {
    // One key (issue #3013): `[client] theme` is written and the legacy `[gui] theme` is cleared —
    // otherwise both spellings are seeded on every save and the TUI reads `[client]`.
    themeSetting.writeTheme(next, cfg.theme);
  }
  if (cfg.lang !== undefined) {
    next.gui = isTable(next.gui) ? next.gui : {};
    next.gui.lang = cfg.lang;
  }
  if (cfg.models !== undefined) {
    // §07.1: merge `[[llm.models]]`, keeping the advanced fields of an entry that is still there.
    const existing = Array.isArray(next.llm.models) ? next.llm.models : [];
    next.llm.models = cfg.models.map((item) => {
      const prev = existing.find((p) => (p.name || p.model) === item.name);
      return { ...(prev || {}), ...item };
    });
  }
  // Every automatic control at once: `applyAll` validates all of them before it writes any, so a
  // refusal here leaves the document untouched and there is no request to send.
  const applied = configFields.applyAll(next, payload || {});
  if (!applied.ok) return { ok: false, field: applied.field, message: applied.message };

  return diff(parsed.doc, next, read.activeName);
}

/** What a client should tell the host about a refused save, in the refusal's own terms.
 *
 * `status` separates the two sides a `bad_request` can come from, because the host's next
 * move differs: a refusal with no status never left this machine — emrg read the request and
 * would not send it — while a `400` is the service's own answer about the keys. Blaming the
 * service for both was wrong exactly where it cost most: a v0.3.106 install answered every
 * save from its own daemon and the screen said the service refused the keys (measured
 * 2026-12-13).
 */
function refusalMessage(kind, status) {
  switch (kind) {
    case "not_logged_in":
      return "this machine has not logged in to the configuration service, so a save has nowhere to go";
    case "no_active_profile":
      return "this machine has selected no profile, so there is no configuration to save into";
    case "unauthorized":
      return "the configuration service refused this machine's token — log in again";
    case "too_large":
      return "the configuration is over the service's size limit";
    case "bad_toml":
      return "the configuration service could not parse this configuration";
    case "bad_request":
      return status === null || status === undefined
        ? "emrg refused this save before sending it: the request did not carry a change it could read"
        : "the configuration service refused one of these keys";
    case "not_found":
      return "the configuration service no longer holds this profile";
    case "timeout":
    case "unreachable":
      return "the configuration service did not answer";
    case "daemon_unreachable":
      return "the daemon is not running, so the configuration it holds cannot be reached";
    default:
      return kind ? `the configuration could not be saved (${kind})` : "the configuration could not be saved";
  }
}

/** The read's text as `{ok, cfg}` — the shape `main.js` reads a form's values out of. */
function parse(text) {
  const parsed = documentOf(text);
  if (!parsed.ok) return parsed;
  return { ok: true, cfg: parsed.doc };
}

module.exports = {
  CUSTOM_STRING_IPC,
  flatten,
  readReply,
  documentOf,
  createPlan,
  diff,
  parse,
  validate,
  planSave,
  planWrite,
  refusalMessage,
};
