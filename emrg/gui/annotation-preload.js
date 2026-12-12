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
 * **The message is text.** What leaves is `{ items: [...] }`, plain strings and numbers. No node,
 * no element, no selector to evaluate: the main process forwards it and the renderer composes the
 * message with `composeMessage`.
 *
 * **Two gestures, because they answer two different questions** (host 2026-12-04T12:03). Selecting
 * words says *which words*; a drag that draws a box says *which area* — a chart, a table, a margin
 * that is wrong. On a rendered page an area is often all there is to point at, and no selection can
 * name one. They cannot both listen to the same drag, so the panel carries a switch and the box
 * gesture owns a transparent overlay that swallows the drag; text mode leaves no overlay in the
 * page at all, because one that sat there quietly would make every link unclickable.
 *
 * A selection is wrapped in a `<mark>` in place, its containing block becomes the quote, and the
 * element path becomes the address — the rendered words are not the source words, so the file and
 * the element are what make the annotation locatable again. A box is painted in the page's own
 * coordinates and reported as pixels plus the page size, so the renderer can turn it into the
 * standard's `xywh=percent:…` and the arithmetic has a test instead of a claim from a page. The
 * panel is built once per document, so the close button hides it rather than taking it away, and
 * the next annotation brings it back with whatever was left unsent. Marks and rings are not
 * reattached after the page reloads: this layer keeps no store, and an annotation that silently
 * moved is worse than one that is gone.
 */

const { ipcRenderer } = require("electron");

const UI_ATTR = "data-emrg-anno-ui";
const MARK_ATTR = "data-emrg-anno-mark";
const BOX_ATTR = "data-emrg-anno-box";

/** Blocks whose text counts as "the paragraph the selection sits in". */
const BLOCK_TAGS = new Set([
  "P", "LI", "PRE", "BLOCKQUOTE", "TD", "TH", "DD", "DT",
  "H1", "H2", "H3", "H4", "H5", "H6", "SECTION", "ARTICLE", "DIV",
]);

/**
 * Elements worth naming when a box covers them. A `div` wrapper and a `span` shim name nothing: the
 * list exists so the model can act on a name, not so that every node shows up.
 */
const NAMED_TAGS = new Set([
  "H1", "H2", "H3", "H4", "H5", "H6", "P", "LI", "UL", "OL", "DL", "DT", "DD",
  "PRE", "CODE", "BLOCKQUOTE", "TABLE", "THEAD", "TBODY", "TR", "TD", "TH",
  "IMG", "FIGURE", "FIGCAPTION", "A", "BUTTON", "INPUT", "TEXTAREA", "SELECT", "LABEL",
  "SECTION", "ARTICLE", "HEADER", "FOOTER", "NAV", "ASIDE", "VIDEO", "CANVAS", "SVG",
]);

/** How much of the page's own text a box carries out. Past this the message is a page, not a note. */
const BOX_TEXT_LIMIT = 600;

/** Below this a drag is a click with a shaky hand, not a box. */
const BOX_MIN_SIDE = 8;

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

/**
 * The rest of the selector: the 32 characters either side of the words, and where the words sit in
 * the page's own text.
 *
 * The app builds these with `dom-anchor-text-quote`, which a sandboxed preload cannot require (no
 * `require` for local files). So the same rule is stated once here, over the same thing the library
 * reads: the text nodes in document order, 32 characters of context, the offsets counted in that
 * text. `ANCHOR_CONTEXT` in the renderer's `lib/annotation.ts` is the same 32. It has to run before
 * the mark wraps the words — wrapping splits the nodes it counts.
 */
const CONTEXT = 32;
function anchorOf(range) {
  const nodes = textNodesOf(document.body);
  let total = 0;
  let start = -1;
  let end = -1;
  for (const n of nodes) {
    const len = n.data.length;
    if (start < 0 && n === range.startContainer) start = total + range.startOffset;
    if (end < 0 && n === range.endContainer) end = total + range.endOffset;
    total += len;
  }
  if (start < 0 || end < start) return null;
  const full = nodes.map((n) => n.data).join("");
  return {
    prefix: flatten(full.slice(Math.max(0, start - CONTEXT), start)),
    suffix: flatten(full.slice(end, end + CONTEXT)),
    start,
    end,
  };
}

/** The page's own size, which is what a box's percentages are taken against. */
function pageSize() {
  const de = document.documentElement;
  const body = document.body || de;
  return {
    w: Math.max(de.scrollWidth, body.scrollWidth, de.clientWidth),
    h: Math.max(de.scrollHeight, body.scrollHeight, de.clientHeight),
  };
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
.modes { display: flex; gap: 6px; flex: none; padding: 6px 8px; background: #1f2431; border-bottom: 1px solid #333a49; }
.modes .mode {
  background: #171b24; color: #9aa3b4; border: 1px solid #333a49; border-radius: 999px;
  font: inherit; font-size: 12px; line-height: 1; padding: 4px 10px; cursor: pointer;
}
.modes .mode:hover { border-color: #4a5265; color: #cfd6e4; }
.modes .mode[aria-pressed="true"] { background: #2b3d5c; border-color: #4f7cd6; color: #dbe6ff; }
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
.inside { color: #78818f; font-size: 11px; margin-bottom: 5px; }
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

  // Two gestures side by side (host 2026-12-04T12:03). They are the same drag on the same page, so
  // exactly one is on at a time, and the switch is these two buttons: a modifier key would turn
  // "box this area" into a combination someone has to remember before they can do it.
  const modes = document.createElement("div");
  modes.className = "modes";
  const textMode = document.createElement("button");
  textMode.type = "button";
  textMode.className = "mode";
  textMode.dataset.mode = "text";
  textMode.textContent = "选字";
  const regionMode = document.createElement("button");
  regionMode.type = "button";
  regionMode.className = "mode";
  regionMode.dataset.mode = "region";
  regionMode.textContent = "画框";
  modes.append(textMode, regionMode);

  const list = document.createElement("div");
  list.className = "list";

  const grip = document.createElement("div");
  grip.className = "grip";

  panel.append(head, modes, list, grip);
  shadow.append(style, panel);
  document.documentElement.appendChild(host);
  return {
    host, panel, head, modes, textMode, regionMode, count, list, send, close, grip,
  };
}

function main() {
  const ui = buildPanel();
  /** `{ id, kind, exact, paragraph, selector, inside, box, page, body, mark }` — creation order is send order. */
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

  /** Take one annotation's own drawing back out of the page. */
  const dropPaint = (item) => {
    const mark = item.mark;
    if (!mark || !mark.parentNode) return;
    if (item.kind === "region") {
      mark.parentNode.removeChild(mark);
      return;
    }
    while (mark.firstChild) mark.parentNode.insertBefore(mark.firstChild, mark);
    mark.parentNode.removeChild(mark);
    mark.parentNode.normalize && mark.parentNode.normalize();
  };

  const render = () => {
    ui.count.textContent = items.length ? String(items.length) : "";
    ui.send.disabled = !items.some((i) => i.body.trim().length > 0);
    ui.list.textContent = "";
    if (items.length === 0) {
      const hint = document.createElement("p");
      hint.className = "hint";
      hint.textContent = "在页面上选一段文字，或切到「画框」框住一块";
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
        dropPaint(item);
        items.splice(items.indexOf(item), 1);
        render();
      });
      top.append(badge, del);

      const quote = document.createElement("div");
      quote.className = "quote";
      quote.textContent = item.kind === "region"
        ? (item.exact || `框选（框内 ${item.inside.length} 个对象）`)
        : item.exact;

      const body = document.createElement("textarea");
      body.value = item.body;
      body.placeholder = "这条批注要说什么";
      body.addEventListener("input", () => {
        item.body = body.value;
        ui.send.disabled = !items.some((i) => i.body.trim().length > 0);
      });

      card.append(top, quote);
      // A box names what it covers, in the page's own words. The boxed text can be empty — a chart,
      // an image, a spacer — and then the names are the only thing that says what the box is about.
      if (item.kind === "region" && item.exact && item.inside.length) {
        const inside = document.createElement("div");
        inside.className = "inside";
        inside.textContent = `框内：${item.inside.join("、")}`;
        card.append(inside);
      }
      card.append(body);
      ui.list.append(card);
    });
  };
  render();

  // ── Two gestures: a selection says which words, a box says which area ──
  //
  // The overlay is the box gesture's whole surface: a transparent layer over the page that swallows
  // the drag, so a drag draws a box instead of selecting text. It exists only in region mode —
  // left in the page it would make every link unclickable, and nothing on screen would say why.
  // The rings a finished box leaves behind are painted in the page's own coordinates (`position:
  // absolute` under `<html>`, where the containing block is the document origin), so scrolling
  // moves them with the page they mark rather than with the window.
  const overlay = document.createElement("div");
  overlay.setAttribute(UI_ATTR, "");
  overlay.style.cssText =
    "position:fixed;inset:0;z-index:2147482900;display:none;cursor:crosshair;user-select:none;";
  const band = document.createElement("div");
  band.style.cssText =
    "position:absolute;display:none;border:1px solid #7aa7ff;background:rgba(74,158,255,.16);";
  overlay.appendChild(band);
  document.documentElement.appendChild(overlay);

  let mode = "text";
  const setMode = (next) => {
    mode = next;
    ui.textMode.setAttribute("aria-pressed", String(next === "text"));
    ui.regionMode.setAttribute("aria-pressed", String(next === "region"));
    overlay.style.display = next === "region" ? "" : "none";
    band.style.display = "none";
  };
  ui.textMode.addEventListener("click", () => setMode("text"));
  ui.regionMode.addEventListener("click", () => setMode("region"));
  setMode("text");

  // 批注模式默认关（宿主 2026-12-12T13:55）。一个页面打开首先是拿来读的，浮框一出现就得先关掉
  // 才有地方看；而「选中文字」在关着的时候也只是选中文字。开关在文件编辑器那一栏，主进程按视图
  // 送进来——页面自己改不了这件事，也没有节点让它改。
  let annoOn = false;
  const setAnnoOn = (next) => {
    annoOn = !!next;
    if (annoOn) {
      show();
      return;
    }
    // 浮框收起来，里面没发出去的批注还在；画框那层也撤掉，否则页面上的链接一个都点不动。
    hide();
    setMode("text");
  };
  setAnnoOn(false);
  ipcRenderer.on("emrg:annoMode", (_event, on) => setAnnoOn(on));

  /** The page's own words inside the box, flattened — what the model reads instead of a picture. */
  const textInBox = (vp) => {
    const parts = [];
    let total = 0;
    const nodes = textNodesOf(document.body || document.documentElement);
    for (const node of nodes) {
      if (!node.data || !node.data.trim()) continue;
      const range = document.createRange();
      range.selectNodeContents(node);
      const rect = range.getBoundingClientRect();
      if (!rect || (!rect.width && !rect.height)) continue;
      if (rect.bottom < vp.top || rect.top > vp.top + vp.height) continue;
      if (rect.right < vp.left || rect.left > vp.left + vp.width) continue;
      parts.push(node.data);
      total += node.data.length;
      if (total >= BOX_TEXT_LIMIT) break;
    }
    return flatten(parts.join(" ")).slice(0, BOX_TEXT_LIMIT);
  };

  /** One element's name in the terms the page uses: its tag, its id, its alt, or its first words. */
  const nameOf = (el) => {
    const tag = el.tagName.toLowerCase();
    const id = el.id ? `#${el.id}` : "";
    const alt = tag === "img" ? flatten(el.getAttribute("alt") || "").slice(0, 24) : "";
    const text = alt ? "" : flatten(el.textContent || "").slice(0, 24);
    const tail = alt ? `「${alt}」` : text ? `「${text}」` : "";
    return `${tag}${id}${tail}`;
  };

  /**
   * What the box covers, named — sampled on a grid inside it rather than by walking every node.
   *
   * `elementsFromPoint` answers the whole stack under a point, not just the topmost, so the overlay
   * that is drawing the box does not hide the page beneath it; this layer's own nodes are skipped
   * by attribute. A grid can miss an element smaller than one cell, which is the price of naming a
   * region in a document that may hold thousands of them.
   */
  const insideOfBox = (vp) => {
    const seen = new Set();
    const out = [];
    const COLS = 4;
    const ROWS = 4;
    for (let i = 0; i < COLS; i++) {
      for (let j = 0; j < ROWS; j++) {
        const x = vp.left + (vp.width * (i + 0.5)) / COLS;
        const y = vp.top + (vp.height * (j + 0.5)) / ROWS;
        for (const el of document.elementsFromPoint(x, y)) {
          if (!el || el.nodeType !== 1) continue;
          if (el === document.documentElement || el === document.body) continue;
          if (el.hasAttribute(UI_ATTR) || el.hasAttribute(MARK_ATTR) || el.hasAttribute(BOX_ATTR)) {
            continue;
          }
          if (!NAMED_TAGS.has(el.tagName) && !el.id) continue;
          const name = nameOf(el);
          if (seen.has(name)) continue;
          seen.add(name);
          out.push(name);
          if (out.length >= 8) return out;
        }
      }
    }
    return out;
  };

  /** A finished drag becomes one annotation: the ring, the box it marks, and what the box holds. */
  const addRegion = (vp) => {
    const page = pageSize();
    const rect = {
      x: vp.left + window.scrollX,
      y: vp.top + window.scrollY,
      w: vp.width,
      h: vp.height,
    };
    const id = `pbox-${Date.now().toString(36)}-${++seq}`;
    const ring = document.createElement("div");
    ring.setAttribute(BOX_ATTR, id);
    ring.style.cssText =
      "position:absolute;pointer-events:none;z-index:2147482000;border-radius:2px;" +
      "border:2px solid rgba(74,158,255,.85);background:rgba(74,158,255,.10);" +
      `left:${rect.x}px;top:${rect.y}px;width:${rect.w}px;height:${rect.h}px;`;
    document.documentElement.appendChild(ring);
    items.push({
      id,
      kind: "region",
      exact: textInBox(vp),
      inside: insideOfBox(vp),
      box: rect,
      page,
      body: "",
      mark: ring,
    });
    render();
    show();
  };

  let draw = null;
  const bandTo = (x, y) => {
    band.style.left = `${Math.min(draw.x, x)}px`;
    band.style.top = `${Math.min(draw.y, y)}px`;
    band.style.width = `${Math.abs(x - draw.x)}px`;
    band.style.height = `${Math.abs(y - draw.y)}px`;
  };
  overlay.addEventListener("mousedown", (event) => {
    if (event.button !== 0) return;
    event.preventDefault();
    draw = { x: event.clientX, y: event.clientY };
    band.style.display = "";
    bandTo(event.clientX, event.clientY);
  });
  overlay.addEventListener("mousemove", (event) => {
    if (draw) bandTo(event.clientX, event.clientY);
  });
  overlay.addEventListener("mouseup", (event) => {
    if (!draw) return;
    const start = draw;
    draw = null;
    band.style.display = "none";
    const vp = {
      left: Math.min(start.x, event.clientX),
      top: Math.min(start.y, event.clientY),
      width: Math.abs(event.clientX - start.x),
      height: Math.abs(event.clientY - start.y),
    };
    // A click is not a box: without this floor, every click in the page would leave an empty one.
    if (vp.width < BOX_MIN_SIDE || vp.height < BOX_MIN_SIDE) return;
    addRegion(vp);
  });
  // Escape is the way back to selecting without reaching for the switch — the gesture that is on
  // now covers the page, so the way out has to be as immediate as the way in.
  window.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && mode === "region") setMode("text");
  });

  // ── What leaves the page ────────────────────────────────────────────
  const submit = () => {
    const payload = items
      .filter((i) => i.body.trim().length > 0)
      // `exact` travels with the block, not instead of it (host 2026-12-03T22:08): the container
      // says which paragraph, and only the selected words say which part of it the annotation is
      // about. Sending the block alone left the model reading a whole paragraph and guessing.
      //
      // A box travels as four numbers plus the page size, and the renderer turns them into the
      // standard's `xywh=percent:…`. The percentages are computed there rather than here so the
      // arithmetic has a test; this side only reports what it measured.
      .map((i) => (i.kind === "region"
        ? {
          kind: "region",
          exact: i.exact,
          inside: i.inside,
          box: i.box,
          page: i.page,
          body: i.body.trim(),
        }
        : {
          exact: i.exact,
          prefix: i.prefix,
          suffix: i.suffix,
          start: i.start,
          end: i.end,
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

  // ── Selecting text is the other gesture that makes an annotation ─────
  document.addEventListener("mouseup", (event) => {
    // 批注关着的时候，选字就是选字：这一层不装监听器、不改 DOM，也没有浮框可叫回来。
    if (!annoOn) return;
    // A drag in region mode is drawing a box, not selecting words. The overlay above the page
    // already keeps the drag from reaching the text; this is the same rule stated once more where
    // the handler that would break it lives.
    if (mode !== "text") return;
    const path = typeof event.composedPath === "function" ? event.composedPath() : [];
    if (path.includes(ui.host)) return;
    const selection = window.getSelection();
    if (!selection || selection.rangeCount === 0 || selection.isCollapsed) return;
    const range = selection.getRangeAt(0);
    if (!document.body.contains(range.commonAncestorContainer)) return;
    const exact = flatten(range.toString());
    if (!exact) return;
    const anchor = anchorOf(range);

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
      kind: "text",
      exact,
      ...(anchor || {}),
      paragraph: paragraphOf(block, exact),
      selector: selectorOf(block && block.nodeType === 1 ? block : document.body),
      body: "",
      mark,
    });
    render();
    // Selecting text is also how a closed panel comes back — it is the same gesture that makes
    // an annotation, and one of the two gestures this layer offers.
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
