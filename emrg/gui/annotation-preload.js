"use strict";
/**
 * annotation-preload.js — annotate a local page in the editor's browser mode (host 2026-12-03T20:55).
 *
 * Browser mode is a `WebContentsView`, composited by the main process *above* the app's own
 * window. That is why the app's floating panel cannot hang over it: a DOM layer in the renderer
 * sits under whatever the main process adds with `addChildView`. So the panel for a page has to
 * be drawn inside the page, and this file is where that happens.
 *
 * A network page gets none of it. Electron cannot swap a preload on navigation, so this one is
 * mounted for every address the view loads and asks the address first: unless the document is a
 * local `file:` page it returns before building a panel or installing a listener. What a remote
 * page therefore never has is an annotation interface. What it cannot have at all is a way to
 * make an annotation travel — that gate is in the **main process**, which takes a batch only
 * from this view's own webContents, only while the address it recorded is a `file:` one, and
 * which computes the file from that address instead of believing one a page reports. The two
 * scheme tests are therefore not two carriers of one rule: this one decides whether to draw,
 * the main process decides what leaves.
 *
 * Two properties make drawing safe, and both are why nothing else lives here.
 *
 * **No `contextBridge`.** The page gets no function, no object, no `window.emrg`. This file runs in
 * a preload's own world with DOM access, draws its interface behind a closed shadow root, and is
 * the only thing that can talk to the main process. A page that runs its own scripts — every page
 * does — has nothing to reach for.
 *
 * **The message is text.** What leaves is `{ items: [{ paragraph, body, selector }] }`, plain
 * strings. No node, no element, no selector to evaluate: the main process forwards it and the
 * renderer composes the message with `composeMessage`.
 *
 * Selecting text is the whole gesture, and it is also the only one. A selection is wrapped in a
 * `<mark>` in place, its containing block becomes the quote, and the element path becomes the
 * address — the rendered words are not the source words, so the file and the element are what make
 * the annotation locatable again. The panel is built once per document, so the close button hides
 * it rather than taking it away, and the next selection brings it back with whatever was left
 * unsent. Marks are not reattached after the page reloads: this layer keeps no store, and an
 * annotation that silently moved is worse than one that is gone.
 */

const { ipcRenderer } = require("electron");

const UI_ATTR = "data-emrg-anno-ui";
const MARK_ATTR = "data-emrg-anno-mark";

/** Blocks whose text counts as "the paragraph the selection sits in". */
const BLOCK_TAGS = new Set([
  "P", "LI", "PRE", "BLOCKQUOTE", "TD", "TH", "DD", "DT",
  "H1", "H2", "H3", "H4", "H5", "H6", "SECTION", "ARTICLE", "DIV",
]);

function flatten(text) {
  return String(text || "").replace(/\s+/g, " ").trim();
}

/** Every text node under `root`, in document order. */
function textNodesOf(root) {
  const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT, null);
  const out = [];
  for (let n = walker.nextNode(); n !== null; n = walker.nextNode()) out.push(n);
  return out;
}

/** The element path from `body` to `el`, which is the annotation's address in the source. */
function selectorOf(el) {
  const parts = [];
  for (let node = el; node && node.nodeType === 1 && node !== document.body; node = node.parentElement) {
    let part = node.tagName.toLowerCase();
    if (node.id) {
      part += `#${node.id}`;
    } else {
      const parent = node.parentElement;
      if (parent) {
        const sameTag = Array.from(parent.children).filter((c) => c.tagName === node.tagName);
        if (sameTag.length > 1) part += `:nth-of-type(${sameTag.indexOf(node) + 1})`;
      }
    }
    parts.unshift(part);
  }
  return ["body", ...parts].join(" > ");
}

/** The block the selection sits in, flattened — what travels as the quote. */
function paragraphOf(node, fallbackText) {
  let el = node && node.nodeType === 1 ? node : node && node.parentElement;
  while (el && el !== document.body) {
    if (BLOCK_TAGS.has(el.tagName)) return flatten(el.textContent);
    el = el.parentElement;
  }
  return flatten(fallbackText);
}

const STYLE = `
:host { all: initial; }
* { box-sizing: border-box; }
.panel {
  position: fixed; z-index: 2147483000; display: flex; flex-direction: column;
  min-width: 240px; min-height: 160px; overflow: hidden;
  background: #1b1f2a; color: #e6e9f0; border: 1px solid #39404f;
  border-radius: 10px; box-shadow: 0 16px 40px rgba(0, 0, 0, .55);
  font: 13px/1.55 -apple-system, "PingFang SC", system-ui, sans-serif;
}
.head {
  display: flex; align-items: center; gap: 7px; flex: none;
  padding: 7px 8px; background: #232937; border-bottom: 1px solid #333a49;
  cursor: move; user-select: none;
}
.title { font-weight: 600; }
.count { color: #8b93a7; font-size: 12px; }
.spacer { flex: 1 1 auto; }
.head button {
  background: transparent; border: 0; color: #9aa3b4; cursor: pointer;
  font: inherit; font-size: 13px; line-height: 1; padding: 2px 5px; border-radius: 5px;
}
.head button:hover { background: #2f3646; color: #fff; }
.head .send { color: #8ab4ff; border: 1px solid #3a5581; background: #1d2534; font-size: 12px; }
.head .send:disabled { opacity: .45; cursor: not-allowed; }
.list { flex: 1 1 auto; min-height: 0; overflow-y: auto; padding: 8px; display: flex; flex-direction: column; gap: 7px; }
.hint { color: #78818f; }
.card { border-left: 3px solid var(--c); background: #161a23; border-radius: 5px; padding: 6px 8px; }
.card .top { display: flex; align-items: center; gap: 6px; margin-bottom: 4px; }
.badge {
  display: inline-flex; align-items: center; justify-content: center;
  min-width: 16px; height: 16px; padding: 0 3px; border-radius: 8px;
  background: var(--c); color: #0f1116; font-size: 11px; font-weight: 700;
}
.card .del { margin-left: auto; background: transparent; border: 0; color: #6b7280; cursor: pointer; font: inherit; }
.quote { font-style: italic; color: #9aa3b4; font-size: 12px; margin-bottom: 5px; white-space: pre-wrap; }
textarea {
  width: 100%; height: 46px; resize: vertical; background: #12151c; color: #e6e9f0;
  border: 1px solid #333a49; border-radius: 5px; padding: 5px 6px; font: inherit; font-size: 12px;
}
textarea:focus { outline: none; border-color: #4f7cd6; }
.grip { position: absolute; right: 0; bottom: 0; width: 16px; height: 16px; cursor: nwse-resize; }
.grip::after {
  content: ""; position: absolute; right: 4px; bottom: 4px; width: 8px; height: 8px;
  border-right: 2px solid #55607a; border-bottom: 2px solid #55607a;
}
`;

const COLORS = ["#4a9eff", "#f0a020", "#43c08a", "#d0559e", "#9d7bea", "#e06a4a"];

/** The whole interface, created once, behind a closed shadow root. */
function buildPanel() {
  const host = document.createElement("div");
  host.setAttribute(UI_ATTR, "");
  const shadow = host.attachShadow({ mode: "closed" });
  const style = document.createElement("style");
  style.textContent = STYLE;

  const panel = document.createElement("div");
  panel.className = "panel";

  const head = document.createElement("div");
  head.className = "head";
  const gripDots = document.createElement("span");
  gripDots.textContent = "⋮⋮";
  gripDots.style.color = "#5f6879";
  const title = document.createElement("span");
  title.className = "title";
  title.textContent = "批注";
  const count = document.createElement("span");
  count.className = "count";
  const spacer = document.createElement("span");
  spacer.className = "spacer";
  const send = document.createElement("button");
  send.type = "button";
  send.className = "send";
  send.textContent = "发送";
  send.disabled = true;
  const close = document.createElement("button");
  close.type = "button";
  close.textContent = "✕";
  head.append(gripDots, title, count, spacer, send, close);

  const list = document.createElement("div");
  list.className = "list";

  const grip = document.createElement("div");
  grip.className = "grip";

  panel.append(head, list, grip);
  shadow.append(style, panel);
  document.documentElement.appendChild(host);
  return { host, panel, head, count, list, send, close, grip };
}

function main() {
  const ui = buildPanel();
  /** `{ id, exact, paragraph, selector, body, mark }` — creation order is send order. */
  const items = [];
  let seq = 0;

  const viewport = () => ({ w: window.innerWidth, h: window.innerHeight });
  const clamp = (v, lo, hi) => Math.max(lo, Math.min(hi, v));

  // The panel starts at the top right of the page, the same place the chat's panel starts.
  const box = { x: Math.max(0, window.innerWidth - 360), y: 76, w: 320, h: 320 };
  const place = () => {
    ui.panel.style.left = `${box.x}px`;
    ui.panel.style.top = `${box.y}px`;
    ui.panel.style.width = `${box.w}px`;
    ui.panel.style.height = `${box.h}px`;
  };

  // Closing hides the panel; it does not destroy it. The panel is built once, when the document
  // loads, so a close that took it out of the DOM would be a feature that works once per page
  // load — the host closed it, selected another paragraph, and nothing came back. `show` puts it
  // back where it was, pulled inside the viewport if the page was resized in between.
  const show = () => {
    const vp = viewport();
    box.x = clamp(box.x, 0, Math.max(0, vp.w - box.w));
    box.y = clamp(box.y, 0, Math.max(0, vp.h - box.h));
    place();
    ui.host.style.display = "";
  };
  const hide = () => {
    ui.host.style.display = "none";
  };
  show();

  const render = () => {
    ui.count.textContent = items.length ? String(items.length) : "";
    ui.send.disabled = !items.some((i) => i.body.trim().length > 0);
    ui.list.textContent = "";
    if (items.length === 0) {
      const hint = document.createElement("p");
      hint.className = "hint";
      hint.textContent = "在页面上选一段文字开始批注";
      ui.list.append(hint);
      return;
    }
    items.forEach((item, index) => {
      const card = document.createElement("div");
      card.className = "card";
      card.style.setProperty("--c", COLORS[index % COLORS.length]);

      const top = document.createElement("div");
      top.className = "top";
      const badge = document.createElement("span");
      badge.className = "badge";
      badge.textContent = String(index + 1);
      const del = document.createElement("button");
      del.type = "button";
      del.className = "del";
      del.textContent = "✕";
      del.addEventListener("click", () => {
        if (item.mark && item.mark.parentNode) {
          const mark = item.mark;
          while (mark.firstChild) mark.parentNode.insertBefore(mark.firstChild, mark);
          mark.parentNode.removeChild(mark);
          mark.parentNode.normalize && mark.parentNode.normalize();
        }
        items.splice(items.indexOf(item), 1);
        render();
      });
      top.append(badge, del);

      const quote = document.createElement("div");
      quote.className = "quote";
      quote.textContent = item.exact;

      const body = document.createElement("textarea");
      body.value = item.body;
      body.placeholder = "这条批注要说什么";
      body.addEventListener("input", () => {
        item.body = body.value;
        ui.send.disabled = !items.some((i) => i.body.trim().length > 0);
      });

      card.append(top, quote, body);
      ui.list.append(card);
    });
  };
  render();

  // ── What leaves the page ────────────────────────────────────────────
  const submit = () => {
    const payload = items
      .filter((i) => i.body.trim().length > 0)
      // `exact` travels with the block, not instead of it (host 2026-12-03T22:08): the container
      // says which paragraph, and only the selected words say which part of it the annotation is
      // about. Sending the block alone left the model reading a whole paragraph and guessing.
      .map((i) => ({
        exact: i.exact,
        paragraph: i.paragraph,
        body: i.body.trim(),
        selector: i.selector,
      }));
    if (payload.length === 0) return;
    ipcRenderer.send("emrg:pageAnnotate", { items: payload });
    items.length = 0;
    render();
    hide();
  };
  ui.send.addEventListener("click", submit);
  // Closing keeps the annotations that have not been sent: their marks are still on the page, and
  // a panel that threw them away would leave marks explaining nothing.
  ui.close.addEventListener("click", hide);

  // ── Moving and resizing: the panel belongs to the person dragging it ──
  let drag = null;
  const begin = (kind, event) => {
    if (event.button !== 0) return;
    event.preventDefault();
    drag = { kind, x: event.clientX, y: event.clientY, box: { ...box } };
  };
  ui.head.addEventListener("mousedown", (event) => {
    if (event.target.closest("button")) return;
    begin("move", event);
  });
  ui.head.addEventListener("dblclick", (event) => {
    if (event.target.closest("button")) return;
    box.x = Math.max(0, window.innerWidth - 360);
    box.y = 76;
    box.w = 320;
    box.h = 320;
    place();
  });
  ui.grip.addEventListener("mousedown", (event) => {
    event.stopPropagation();
    begin("resize", event);
  });
  window.addEventListener("mousemove", (event) => {
    if (!drag) return;
    const dx = event.clientX - drag.x;
    const dy = event.clientY - drag.y;
    const vp = viewport();
    if (drag.kind === "move") {
      box.x = clamp(drag.box.x + dx, 0, Math.max(0, vp.w - box.w));
      box.y = clamp(drag.box.y + dy, 0, Math.max(0, vp.h - box.h));
    } else {
      box.w = clamp(drag.box.w + dx, 240, Math.max(240, vp.w - box.x));
      box.h = clamp(drag.box.h + dy, 160, Math.max(160, vp.h - box.y));
    }
    place();
  });
  window.addEventListener("mouseup", () => {
    drag = null;
  });

  // ── Selecting text is the gesture that makes an annotation ───────────
  document.addEventListener("mouseup", (event) => {
    const path = typeof event.composedPath === "function" ? event.composedPath() : [];
    if (path.includes(ui.host)) return;
    const selection = window.getSelection();
    if (!selection || selection.rangeCount === 0 || selection.isCollapsed) return;
    const range = selection.getRangeAt(0);
    if (!document.body.contains(range.commonAncestorContainer)) return;
    const exact = flatten(range.toString());
    if (!exact) return;

    const anchorNode = range.startContainer;
    const block = anchorNode.nodeType === 1 ? anchorNode : anchorNode.parentElement;
    const id = `panno-${Date.now().toString(36)}-${++seq}`;
    let mark;
    try {
      mark = document.createElement("mark");
      mark.setAttribute(MARK_ATTR, id);
      mark.style.background = "rgba(255, 205, 0, .22)";
      mark.style.borderBottom = "2px solid rgba(255, 205, 0, .65)";
      mark.appendChild(range.extractContents());
      range.insertNode(mark);
    } catch {
      return; // a selection the DOM refuses to wrap is not an annotation
    }
    selection.removeAllRanges();

    items.push({
      id,
      exact,
      paragraph: paragraphOf(block, exact),
      selector: selectorOf(block && block.nodeType === 1 ? block : document.body),
      body: "",
      mark,
    });
    render();
    // Selecting text is also how a closed panel comes back — it is the same gesture that makes
    // an annotation, and the only gesture this layer offers.
    show();
  });
}

// The address is asked before anything is built, and a page that is not a local file gets
// nothing: no panel, no listener, no message. `location.protocol` is read here rather than a
// helper being required because a sandboxed preload has no `require` for local files — which is
// also why this check decides only whether to *draw*, and the main process decides what leaves.
if (location.protocol !== "file:") {
  // A network page. Draw nothing.
} else if (document.readyState === "loading") {
  document.addEventListener("DOMContentLoaded", main, { once: true });
} else {
  main();
}
