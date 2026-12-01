"use strict";
/**
 * settings_store.js — which source the settings page reads, and where a save goes.
 *
 * `main.js` read and wrote `~/.emrg/config.toml` itself, while the daemon read the same file on
 * its own schedule and a logged-in machine's authoritative copy lived on the configuration
 * service. Nothing on screen said which copy counted (issue #3277), and `docs/config-service.html`
 * answers it: the daemon is the only reader and the only writer, so both clients ask it —
 * `get_config` to read, `set_config` to save.
 *
 * **The rule, once.** A save writes back to the source the read answered with. A `service` read
 * saves as a conditional `set_config` naming the revision that was read and writes no file at all
 * — the design's acceptance line is that a remote-mode save counts zero local writes. A `file`
 * read writes the file, because on a machine with no login the file *is* the configuration the
 * daemon starts on. One rule, so a save can never land somewhere the next read does not look.
 *
 * **Why the decision lives here.** The same reason `config_fields.js` does: `main.js` is an
 * Electron main script that no test can import, so a decision left inside it is a decision nothing
 * measures. What this module keeps from `config_fields.js` is its property — a value of the wrong
 * shape is refused by name, and a refusal writes nothing, locally or remotely.
 *
 * **Nothing here touches the disk.** `planSave` answers the text and the destination; the caller
 * performs both effects. That is what lets a test count the writes instead of inferring them.
 */

const { parse: parseToml, stringify: stringifyToml } = require("smol-toml");

const configFields = require("./config_fields.js");
const themeSetting = require("./theme_setting.js");

/** Payload keys that are a plain string in the file (the `custom` widgets of `config_fields.js`). */
const CUSTOM_STRING_IPC = configFields.FIELDS
  .filter((f) => f.control === "custom" && f.widget !== "models")
  .map((f) => f.ipc)
  .concat(["lang"]);

/** Whether a value is a revision the service could have minted.
 *
 * `Number.isInteger(true)` is false, which is the reason this is not `typeof v === "number"`: a
 * service answering `"rev": true` must not pass as revision 1, because a conditional save built on
 * a boolean is a check that never fires.
 */
function isRev(value) {
  return Number.isInteger(value);
}

/**
 * One `get_config` reply, read as a source plus its text.
 *
 * The source is read strictly. A frame naming neither of the two is a frame this client cannot
 * route, and guessing `file` for it would write a local file behind a logged-in host's back — the
 * divergence this module exists to remove — so it is refused instead.
 */
function readReply(frame) {
  const f = frame || {};
  if (f.ok === false) {
    return { ok: false, kind: typeof f.kind === "string" && f.kind ? f.kind : "unknown", status: f.status };
  }
  if (f.source !== "service" && f.source !== "file") {
    return {
      ok: false,
      kind: "bad_source",
      message: `get_config answered source=${JSON.stringify(f.source)}, which is neither the service nor the file`,
    };
  }
  const read = {
    ok: true,
    source: f.source,
    text: typeof f.toml === "string" ? f.toml : "",
  };
  // A `file` answer carries no revision, and a `service` answer whose revision is unusable cannot
  // be saved back: `set_config` refuses a save that names none. The absence is carried and
  // refused at the save rather than defaulted to 0, which no service would ever accept.
  if (f.source === "service") read.rev = isRev(f.rev) ? f.rev : null;
  return read;
}

/** Parse a read's text. Empty text is a machine with no configuration, not a parse failure. */
function parse(text) {
  const raw = typeof text === "string" ? text : "";
  if (!raw.trim()) return { ok: true, cfg: {} };
  try {
    return { ok: true, cfg: parseToml(raw) };
  } catch (e) {
    return { ok: false, kind: "bad_toml", message: String((e && e.message) || e) };
  }
}

/**
 * The payload's shape, straight from the form.
 *
 * A type check and nothing more: the values that decide what the daemon runs on are validated in
 * `coerce`/`applyAll` below, field by field, which is where a refusal can name the field.
 */
function validate(c) {
  const out = {};
  for (const k of CUSTOM_STRING_IPC) {
    if (c[k] !== undefined) out[k] = typeof c[k] === "string" ? c[k] : String(c[k]);
  }
  if (Array.isArray(c.models)) {
    // `[{name, model?, vision?}]` → `[[llm.models]]`, name required.
    out.models = c.models
      .filter((m) => m && typeof m === "object")
      .map((m) => {
        const name = String(m.name || "").trim();
        if (!name) return null;
        const item = { name };
        if (m.model && String(m.model).trim() && String(m.model).trim() !== name) item.model = String(m.model).trim();
        if (m.vision !== undefined) item.vision = Boolean(m.vision);
        return item;
      })
      .filter(Boolean);
  }
  return out;
}

/**
 * The whole save: what was read plus what the form sent, answered as where to write and what.
 *
 * Returns one of:
 *
 *   `{ok: true, target: "service", toml, if_rev, changed}` — send it as `set_config`, write no file
 *   `{ok: true, target: "file", toml, changed}`            — write the file, send nothing
 *   `{ok: false, field, message}`                          — a value refused by name, nothing written
 *   `{ok: false, kind, message}`                           — the save has nowhere to go
 *
 * The order is the property: every value is validated **before** anything is returned as writable,
 * so a form with one bad field produces no text at all rather than a partial file.
 */
function planSave(read, payload) {
  if (!read || !read.ok) {
    return { ok: false, kind: (read && read.kind) || "unknown", message: (read && read.message) || "the configuration could not be read" };
  }
  if (read.source !== "service" && read.source !== "file") {
    return { ok: false, kind: "bad_source", message: `no save can be routed for source=${JSON.stringify(read.source)}` };
  }
  const parsed = parse(read.text);
  if (!parsed.ok) return parsed;
  const toml = parsed.cfg;
  const cfg = validate(payload || {});
  // Full read-modify-write: every key this call does not name survives, which is why the parsed
  // text is the base and not a fresh object.
  toml.llm = toml.llm && typeof toml.llm === "object" ? toml.llm : {};
  if (cfg.apiKey !== undefined) toml.llm.api_key = cfg.apiKey;
  if (cfg.baseUrl !== undefined) toml.llm.base_url = cfg.baseUrl;
  if (cfg.model !== undefined) toml.llm.model = cfg.model;
  if (cfg.theme !== undefined) {
    // One key (issue #3013): `[client] theme` is written and the legacy `[gui] theme` is removed —
    // writing without removing re-seeds both keys on every save, and the TUI reads `[client]`.
    themeSetting.writeTheme(toml, cfg.theme);
  }
  if (cfg.lang !== undefined) {
    toml.gui = toml.gui && typeof toml.gui === "object" ? toml.gui : {};
    toml.gui.lang = cfg.lang;
  }
  if (cfg.models !== undefined) {
    // §7.1: merge `[[llm.models]]`, keeping the advanced fields of an entry that is still there.
    const existing = Array.isArray(toml.llm.models) ? toml.llm.models : [];
    toml.llm.models = cfg.models.map((item) => {
      const prev = existing.find((p) => (p.name || p.model) === item.name);
      return { ...(prev || {}), ...item };
    });
  }
  // Every automatic control at once: `applyAll` validates all of them before it writes any, so a
  // refusal here leaves `toml` untouched and there is no text to send.
  const applied = configFields.applyAll(toml, payload || {});
  if (!applied.ok) return { ok: false, field: applied.field, message: applied.message };

  const text = stringifyToml(toml);
  if (read.source === "service") {
    if (!isRev(read.rev)) {
      return {
        ok: false,
        kind: "bad_rev",
        message: "the configuration service answered no revision, so this save cannot say which version it replaces",
      };
    }
    return { ok: true, target: "service", toml: text, if_rev: read.rev, changed: applied.changed };
  }
  return { ok: true, target: "file", toml: text, changed: applied.changed };
}

/** What a client should tell the host about a refused save, in the refusal's own terms. */
function refusalMessage(kind) {
  switch (kind) {
    case "not_logged_in":
      return "this machine has not logged in to the configuration service, so a save has nowhere to go";
    case "unauthorized":
      return "the configuration service refused this machine's token — log in again";
    case "conflict":
      return "another machine saved the configuration first — reload it and save again";
    case "too_large":
      return "the configuration is over the service's size limit";
    case "bad_toml":
      return "the configuration service could not parse this configuration";
    case "timeout":
    case "unreachable":
      return "the configuration service did not answer";
    case "daemon_unreachable":
      return "the daemon is not running, so the configuration it holds cannot be reached";
    default:
      return kind ? `the configuration could not be saved (${kind})` : "the configuration could not be saved";
  }
}

module.exports = { CUSTOM_STRING_IPC, isRev, readReply, parse, validate, planSave, refusalMessage };
