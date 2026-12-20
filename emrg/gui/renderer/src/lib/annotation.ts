/**
 * Annotation anchoring for the GUI chat (issue #3296).
 *
 * An annotation has to answer two questions after the fact: *which* occurrence of the words was
 * meant, and *where* it still is once the transcript has re-rendered, the session was reloaded, or
 * the reply was rewritten. A DOM offset answers neither — `MarkdownText` exists inside a `memo`
 * precisely because a re-render replaces those nodes — so the identity is a quote and the offset is
 * only a hint. Both selectors are the W3C Web Annotation ones, implemented by
 * `dom-anchor-text-quote` (MIT): `TextQuoteSelector{exact, prefix, suffix}` for identity,
 * `TextPositionSelector{start, end}` as the speed hint handed to its fuzzy search.
 *
 * **Acceptance is the quote verbatim.** The library searches fuzzily — prefix, then suffix, then
 * 32-character slices through `diff-match-patch`'s bitap — so a quote is still found when the text
 * around it moved or changed. What it must never do is resolve to a *different* stretch: an
 * annotation that silently moved is worse than one that says the original changed, because nothing
 * on screen tells the reader the anchor is now pointing somewhere new. So every resolution is
 * checked against `exact` and anything else is reported as unresolved.
 */

import * as textQuote from "dom-anchor-text-quote";

/** A resolved-or-not anchor, in the shape the stored record and the W3C selectors share. */
export interface AnnotationAnchor {
  /** The quoted text itself — the identity. */
  exact: string;
  /** Up to 32 characters before the quote, when they existed. */
  prefix: string;
  /** Up to 32 characters after the quote, when they existed. */
  suffix: string;
  /** Plain-text offset at anchor time. A hint for the search, never the identity. */
  start: number;
  /** Plain-text offset at anchor time. Same rule. */
  end: number;
}

export interface Annotation extends AnnotationAnchor {
  /** Stable within one message's list; the card's colour and its mark both key on it. */
  id: string;
  /** What the person wrote. Empty while the card is still a draft. */
  body: string;
}

/** One非重叠 stretch of the annotated text, carrying every annotation that covers it. */
export interface AnnotationSpan {
  start: number;
  end: number;
  /** Annotation ids covering this stretch, in the order they were created. */
  ids: string[];
}

/**
 * Elements whose text is not part of the annotatable reply, marked in the DOM.
 *
 * A finished reply's row also carries its clock, and the button that opens this mode. Both are
 * chrome: they sit inside the message, so counting them would put the time of day into every
 * offset and change a reply's fingerprint when its clock rendered — and a person could annotate
 * "11:18". The attribute is the single place that decision is made.
 */
export const ANNO_SKIP_ATTR = "data-anno-skip";

/** Every text node under `root`, in document order, skipping anything marked as chrome. */
export function textNodesOf(root: Node): Text[] {
  const doc = root.ownerDocument ?? (typeof document === "undefined" ? null : document);
  if (!doc) return [];
  const walker = doc.createTreeWalker(root, 4 /* NodeFilter.SHOW_TEXT */, {
    acceptNode(node: Node): number {
      for (let el = node.parentNode; el && el !== root; el = el.parentNode) {
        if (el.nodeType === 1 && (el as Element).hasAttribute(ANNO_SKIP_ATTR)) {
          return 2; /* NodeFilter.FILTER_REJECT */
        }
      }
      return 1; /* NodeFilter.FILTER_ACCEPT */
    },
  });
  const out: Text[] = [];
  for (let n = walker.nextNode(); n !== null; n = walker.nextNode()) out.push(n as Text);
  return out;
}

/** The text the annotation offsets are counted in: the root's own text, node by node. */
export function plainTextOf(root: Node): string {
  return textNodesOf(root)
    .map((n) => n.data)
    .join("");
}

/**
 * Where a DOM boundary sits in the root's plain text.
 *
 * A selection endpoint may be an element (a triple-click, or a drag that stopped between two
 * blocks), so a non-text container is resolved to the boundary between its children rather than
 * refused: refusing would make the commonest gesture in the feature fail.
 */
function offsetOfPoint(root: Node, container: Node, offset: number): number | null {
  if (!root.contains(container)) return null;
  if (container.nodeType === 3 /* TEXT_NODE */) {
    let total = 0;
    for (const n of textNodesOf(root)) {
      if (n === container) return total + Math.min(offset, n.data.length);
      total += n.data.length;
    }
    return null;
  }
  // Element boundary: the sum of the text before the child at `offset`.
  const children = Array.from(container.childNodes);
  const boundary = children[offset] ?? null;
  let total = 0;
  for (const n of textNodesOf(root)) {
    if (boundary && (boundary === n || boundary.contains(n))) return total;
    total += n.data.length;
  }
  return boundary === null ? total : null;
}

/** The plain-text offsets of a range, or `null` when it is not wholly inside `root`. */
export function rangeToOffsets(
  root: Node,
  range: Range,
): { start: number; end: number } | null {
  const start = offsetOfPoint(root, range.startContainer, range.startOffset);
  const end = offsetOfPoint(root, range.endContainer, range.endOffset);
  if (start === null || end === null || end < start) return null;
  return { start, end };
}

/** The DOM range for a pair of plain-text offsets, or `null` when they fall outside. */
export function offsetsToRange(root: Node, start: number, end: number): Range | null {
  const nodes = textNodesOf(root);
  const doc = root.ownerDocument;
  if (!doc) return null;
  const at = (target: number, isEnd: boolean): { node: Text; offset: number } | null => {
    let total = 0;
    for (const n of nodes) {
      const next = total + n.data.length;
      if (target < next || (isEnd && target === next)) {
        return { node: n, offset: target - total };
      }
      total = next;
    }
    return null;
  };
  const startPoint = at(start, false);
  const endPoint = at(end, true);
  if (!startPoint || !endPoint) return null;
  const range = doc.createRange();
  range.setStart(startPoint.node, startPoint.offset);
  range.setEnd(endPoint.node, endPoint.offset);
  return range;
}

/** Build both selectors for a selection, or `null` when it is empty or outside the root. */
export function anchorFromRange(root: Node, range: Range): AnnotationAnchor | null {
  const offsets = rangeToOffsets(root, range);
  if (!offsets || offsets.end === offsets.start) return null;
  const quote = textQuote.fromRange(root as HTMLElement, range) as {
    exact: string;
    prefix: string;
    suffix: string;
  };
  if (!quote.exact) return null;
  return {
    exact: quote.exact,
    prefix: quote.prefix ?? "",
    suffix: quote.suffix ?? "",
    start: offsets.start,
    end: offsets.end,
  };
}

/**
 * Find an anchor again, or answer `null` — the caller shows "the original text changed".
 *
 * The `hint` is the anchor-time offset: it only tells the fuzzy search where to start looking, so
 * text inserted before the quote costs a slower search rather than a wrong answer.
 */
export function relocate(root: Node, anchor: AnnotationAnchor): Range | null {
  let range: Range | null = null;
  try {
    range = textQuote.toRange(
      root as HTMLElement,
      { exact: anchor.exact, prefix: anchor.prefix, suffix: anchor.suffix },
      { hint: anchor.start },
    ) as Range | null;
  } catch {
    return null;
  }
  if (!range) return null;
  // Fuzzy search may land on a stretch that is *like* the quote. Only the quote itself is a
  // resolution; anything else would move the annotation without saying so.
  if (range.toString() !== anchor.exact) return null;
  return range;
}

/**
 * Split every annotation into non-overlapping stretches at each boundary, so each stretch can be
 * painted once and carry all the annotations over it.
 *
 * Ordering inside `ids` is the input order, which the caller keeps as creation order — that is the
 * order a click on a shared stretch cycles through.
 */
export function splitSpans(
  spans: readonly { id: string; start: number; end: number }[],
): AnnotationSpan[] {
  const bounds = new Set<number>();
  for (const s of spans) {
    if (s.end <= s.start) continue;
    bounds.add(s.start);
    bounds.add(s.end);
  }
  const sorted = [...bounds].sort((a, b) => a - b);
  const out: AnnotationSpan[] = [];
  for (let i = 0; i + 1 < sorted.length; i++) {
    const start = sorted[i];
    const end = sorted[i + 1];
    if (end <= start) continue;
    const ids = spans.filter((s) => s.start <= start && s.end >= end).map((s) => s.id);
    if (ids.length) out.push({ start, end, ids });
  }
  return out;
}

/** How much context a selector carries on each side — the library's own number
 *  (`dom-anchor-text-quote` uses 32). The page preload states the same number for itself, because a
 *  sandboxed preload cannot require that module. */
export const ANCHOR_CONTEXT = 32;

/**
 * The 32 characters either side of a stretch, cut from the same plain text the offsets count in.
 *
 * Not the library's own `prefix`/`suffix`: those are cut from the raw DOM, so the chrome this
 * feature excludes lands in them — measured 2026-12-09, a suffix read
 * `的宽度，宽度不对会挡住校验11:18`, the clock of the reply the annotation was made on. The
 * offsets already skip that chrome (`ANNO_SKIP_ATTR`); the neighbours have to be cut from the same
 * text, or the record's two halves describe two different strings.
 */
export function contextOf(
  text: string,
  start: number,
  end: number,
): { prefix: string; suffix: string } {
  const from = Math.max(0, Math.min(start, text.length));
  const to = Math.max(from, Math.min(end, text.length));
  return {
    prefix: text.slice(Math.max(0, from - ANCHOR_CONTEXT), from),
    suffix: text.slice(to, to + ANCHOR_CONTEXT),
  };
}

/**
 * One annotation's anchor as the message carries it: the record, complete, in the shape it is
 * stored — every field, none dropped.
 *
 * What travelled used to be a container this file made up: the whole block the selection sat in,
 * as a blockquote, with the picked words on a line of their own. The host rejected that pair
 * (2026-12-09T20:55): the message carried the original paragraph and not the position. What
 * travels instead is the positioning the mature scheme records — `exact` names the words,
 * `prefix` and `suffix` are what tell two copies of a word apart, `start`/`end` is where the
 * search begins. Dropping any of them is the simplification that was rejected.
 *
 * A field the item does not carry is left out rather than filled in: an empty `prefix` is a fact
 * (the quote began the text) and a missing one is a different thing.
 */
export function anchorLine(item: {
  exact?: string;
  prefix?: string;
  suffix?: string;
  start?: number;
  end?: number;
}): string {
  const exact = item.exact ?? "";
  if (exact.trim().length === 0) return "";
  const record: Record<string, string | number> = { exact };
  if (typeof item.prefix === "string") record.prefix = item.prefix;
  if (typeof item.suffix === "string") record.suffix = item.suffix;
  if (typeof item.start === "number" && Number.isFinite(item.start)) record.start = item.start;
  if (typeof item.end === "number" && Number.isFinite(item.end)) record.end = item.end;
  return JSON.stringify(record);
}

/**
 * The message a batch of annotations sends: CommonMark, each annotation's anchor on a line of its
 * own, a blank line, then what the person wrote.
 *
 * Several annotations become one ordered list rather than one paragraph per opinion: the reader
 * then has one message with numbered items in reading order, which is what keeps the reply's
 * structure intact on the way out. Nothing here invents a delimiter or a position: the anchor is
 * the record the selector library produced, and its fields are the address.
 *
 * An item with no anchor at all — a payload from an older page preload, which carried only the
 * block — still travels the old way, as a blockquote of that block. That is the one shape kept
 * from before, and only for a record that has nothing better to say.
 */
export function composeMessage(items: readonly ComposeItem[]): string {
  const usable = items.filter((i) => i.body.trim().length > 0);
  if (usable.length === 0) return "";
  const quoteOf = (paragraph: string): string[] => {
    const lines = paragraph.split("\n").map((l) => l.trim()).filter((l) => l.length > 0);
    const source = lines.length ? lines : [""];
    return source.map((l) => (l.length ? `> ${l}` : ">"));
  };
  /**
   * What a box leads with, and why it leads.
   *
   * A selection's heading is its paragraph — the quoted words are the identity, the file address a
   * supplement, which is why that address still trails the opinion below where it has always been.
   * A box has no words to identify it: `xywh` names a rectangle, and a rectangle with no address is
   * a shape with no place. So the box leads with its address, then the text the box held as a
   * blockquote, then the objects the page named inside it. "Where first, then what you wrote" holds
   * for both, and only the heading differs.
   */
  /** What a text selection leads with: its anchor, complete — or, for a record that carries none,
   *  the block it sat in. */
  const anchorOf = (item: ComposeItem): string[] => {
    const line = anchorLine(item);
    return line ? [line] : quoteOf(item.paragraph ?? "");
  };
  const headingOf = (item: ComposeItem): string[] => {
    if (item.kind !== "region") return anchorOf(item);
    const out: string[] = [];
    if (item.source) out.push(item.source);
    if (item.boxed && item.boxed.trim().length > 0) out.push(...quoteOf(item.boxed));
    const inside = insideLine(item.inside ?? []);
    if (inside.length > 0) out.push(inside);
    return out;
  };
  const bodyOf = (item: ComposeItem, indent: string): string[] =>
    item.body
      .trim()
      .split("\n")
      .map((l) => `${indent}${l}`.trimEnd());
  if (usable.length === 1) {
    const [only] = usable;
    if (only.kind === "region") {
      const heading = headingOf(only);
      return heading.length > 0
        ? `${heading.join("\n")}\n\n${only.body.trim()}`
        : only.body.trim();
    }
    const origin = only.source ? `\n\n${only.source}` : "";
    return `${anchorOf(only).join("\n")}\n\n${only.body.trim()}${origin}`;
  }
  return usable
    .map((item, i) => {
      if (item.kind === "region") {
        const heading = headingOf(item);
        const body = bodyOf(item, "   ");
        if (heading.length === 0) return body.join("\n").trim();
        return [
          `${i + 1}. ${heading[0]}`,
          ...heading.slice(1).map((l) => `   ${l}`),
          "",
          ...body,
        ].join("\n");
      }
      const lines = anchorOf(item);
      const head = `${i + 1}. ${lines[0]}`;
      const rest = lines.slice(1).map((l) => `   ${l}`);
      const body = bodyOf(item, "   ");
      // The origin line stays inside the item it belongs to: an annotation on a rendered page is
      // useless to the reader without the file it came from, and leaving it out of the list item
      // would put the address of the second page under the first one's opinion.
      const origin = item.source ? ["", `   ${item.source}`] : [];
      return [head, ...rest, "", ...body, ...origin].join("\n");
    })
    .join("\n\n");
}

/**
 * The one line that says where an annotation on a rendered page points — the file and the element,
 * as a code span each.
 *
 * The words alone are not an address: the same sentence appears in a dozen files, and the rendered
 * text is not the source text (markdown wrote it). The element path is what turns "this line" into
 * a place in the file the model can open.
 */
export function sourceLine(file: string, selector: string): string {
  return `\`${file}\` · \`${selector}\``;
}

/* ── A box drawn on a page (host 2026-12-04T12:03) ───────────────────────
 *
 * Browser mode's second gesture. A selection says *which words*; a box says *which area*, and on a
 * rendered page an area is often all there is to point at — a chart, a table, a margin that is
 * wrong. The record is the W3C Web Annotation rectangle, `xywh=percent:l,t,w,h`: percentages
 * rather than pixels, so the box still means the same thing at another window size and after the
 * page reflows, and a spelling other tools already read rather than one invented here.
 *
 * The percentages are taken against the **document**, not the viewport. A box low on a scrolled
 * page, recorded against the viewport, would move to the top of the page when it is read from its
 * start — silently, which is the one failure an anchor must not have.
 */

/** A box on a page, as percentages of the page's own width and height. */
export interface RegionRect {
  l: number;
  t: number;
  w: number;
  h: number;
}

/** Pixels as the page measured them: the box, and the size of the page it was drawn on. */
export interface RegionPx {
  x: number;
  y: number;
  w: number;
  h: number;
}

/** Four finite numbers, or `null`. A payload from a page is a claim, so each field is checked. */
export function regionPxOf(raw: unknown): RegionPx | null {
  if (!raw || typeof raw !== "object") return null;
  const { x, y, w, h } = raw as Partial<RegionPx>;
  if (![x, y, w, h].every((n) => typeof n === "number" && Number.isFinite(n))) return null;
  return { x: x as number, y: y as number, w: w as number, h: h as number };
}

/** The page's own size, or `null` — the denominator, so it has to be real and positive. */
export function pageSizeOf(raw: unknown): { w: number; h: number } | null {
  if (!raw || typeof raw !== "object") return null;
  const { w, h } = raw as Partial<{ w: number; h: number }>;
  if (![w, h].every((n) => typeof n === "number" && Number.isFinite(n))) return null;
  if ((w as number) <= 0 || (h as number) <= 0) return null;
  return { w: w as number, h: h as number };
}

/**
 * The box as percentages of the page, clamped to it, or `null` when it cannot be one.
 *
 * A drag can end past the page's edge (a document shorter than the window, a page that grew under
 * the pointer), and a percentage outside 0–100 points nowhere. Clamping keeps the part that exists
 * instead of refusing the annotation the person just drew.
 */
export function normalizeRegion(px: RegionPx, page: { w: number; h: number }): RegionRect | null {
  if (!(px.w > 0) || !(px.h > 0)) return null;
  if (!(page.w > 0) || !(page.h > 0)) return null;
  const left = Math.min(Math.max(px.x, 0), page.w);
  const top = Math.min(Math.max(px.y, 0), page.h);
  const right = Math.min(Math.max(px.x + px.w, left), page.w);
  const bottom = Math.min(Math.max(px.y + px.h, top), page.h);
  if (!(right > left) || !(bottom > top)) return null;
  const pct = (part: number, whole: number): number => Math.round((part / whole) * 10000) / 100;
  return {
    l: pct(left, page.w),
    t: pct(top, page.h),
    w: pct(right - left, page.w),
    h: pct(bottom - top, page.h),
  };
}

/** The box in the standard's own spelling: `xywh=percent:12.5,30,20,8`. */
export function regionSelector(rect: RegionRect): string {
  return `xywh=percent:${rect.l},${rect.t},${rect.w},${rect.h}`;
}

/**
 * A moment in a video, in the media-fragment spelling `t=12.3s` (host, 2026-12-21).
 *
 * The same `t=` a browser reads in `file.mp4#t=12.3`, so a note about a frame is a place a person
 * can paste into a player, not a number this file invented. One decimal: a tenth of a second is
 * finer than a note about a frame needs and it keeps the label the same length for any duration.
 */
export function momentSelector(seconds: number): string {
  const at = Number.isFinite(seconds) && seconds > 0 ? seconds : 0;
  return `t=${(Math.round(at * 10) / 10).toFixed(1)}s`;
}

/** The names of the objects inside the box, as one line — or `""` when the page named none. */
export function insideLine(names: readonly string[]): string {
  const clean = names.map((n) => n.trim()).filter((n) => n.length > 0).slice(0, 8);
  if (clean.length === 0) return "";
  return `框内：${clean.map((n) => `\`${n}\``).join("、")}`;
}

/** One annotation on its way out: a selection in a reply or a page, or a box on a page. */
export interface ComposeItem {
  /** The block the selection sat in. Only read when the item carries no anchor — a payload from
   *  an older page preload. A record with an anchor has no block to send. */
  paragraph?: string;
  body: string;
  /** The words that were selected. */
  exact?: string;
  /** Up to 32 characters before the words, as the selector recorded them. */
  prefix?: string;
  /** Up to 32 characters after them. */
  suffix?: string;
  /** Plain-text offset of the words: where they are when the anchor resolves, else where they
   *  were anchored. The hint the search starts from. */
  start?: number;
  /** End of that stretch, on the same plain text. */
  end?: number;
  /** Where it points: `sourceLine(...)` for both kinds. */
  source?: string;
  /** `"region"` for a box; absent means a text selection. */
  kind?: "text" | "region";
  /** The text the box held, quoted the way a selection's paragraph is. */
  boxed?: string;
  /** The names of the objects inside the box, in the page's own terms. */
  inside?: readonly string[];
}

/** First 12 hex characters of the SHA-256 of a reply's plain text — the message's key. */
export async function messageFingerprint(plain: string): Promise<string> {
  const subtle = globalThis.crypto?.subtle;
  if (!subtle) {
    // Refused rather than substituted: a weaker hash would key annotations under a name that a
    // different reply could collide with, and nothing would ever report the collision.
    throw new Error("SubtleCrypto is unavailable, so a reply cannot be keyed");
  }
  const digest = await subtle.digest("SHA-256", new TextEncoder().encode(plain));
  return [...new Uint8Array(digest)]
    .map((b) => b.toString(16).padStart(2, "0"))
    .join("")
    .slice(0, 12);
}

/* ── The panel's own geometry (host 2026-12-03T18:38:18) ────────────────
 *
 * The panel used to be placed by the stylesheet: `top: 76px; right: 20px; width: 340px`. That is
 * one position for every person on every window, and the host asked to move it and resize it. So
 * the box became state — and the one rule the CSS used to carry, "never larger than the window",
 * had to move with it, into `clampBox`, because a style sheet cannot clamp a value a drag produces.
 */

/** Where the annotation panel sits and how big it is, in CSS pixels from the window's top-left. */
export interface PanelBox {
  x: number;
  y: number;
  w: number;
  h: number;
}

/** Below these the panel is a header with no room for a card; a drag stops here. */
export const PANEL_MIN_W = 240;
export const PANEL_MIN_H = 160;

/** Where the panel starts: the right edge, under the status band — where the CSS put it. */
export function defaultPanelBox(viewport: { w: number; h: number }): PanelBox {
  const w = Math.min(340, Math.max(PANEL_MIN_W, viewport.w - 24));
  const h = Math.min(520, Math.max(PANEL_MIN_H, viewport.h - 168));
  return { x: Math.max(0, viewport.w - w - 20), y: 76, w, h };
}

/**
 * A box the window can hold: at least the minimum, at most the window, and never hanging off an
 * edge. A window that shrank since the box was stored gives a smaller box, not an unreachable one.
 */
export function clampBox(box: PanelBox, viewport: { w: number; h: number }): PanelBox {
  const w = Math.min(Math.max(box.w, PANEL_MIN_W), Math.max(PANEL_MIN_W, viewport.w));
  const h = Math.min(Math.max(box.h, PANEL_MIN_H), Math.max(PANEL_MIN_H, viewport.h));
  return {
    w,
    h,
    x: Math.min(Math.max(box.x, 0), Math.max(0, viewport.w - w)),
    y: Math.min(Math.max(box.y, 0), Math.max(0, viewport.h - h)),
  };
}

export const PANEL_STORAGE_KEY = "emrg.anno.panel";

/** The stored box, clamped to today's window; anything unreadable answers the default. */
export function storedPanelBox(viewport: { w: number; h: number }): PanelBox {
  const fallback = defaultPanelBox(viewport);
  const store = storage();
  if (!store) return fallback;
  try {
    const raw = store.getItem(PANEL_STORAGE_KEY);
    if (!raw) return fallback;
    const parsed = JSON.parse(raw) as Partial<PanelBox> | null;
    if (!parsed || typeof parsed !== "object") return fallback;
    const { x, y, w, h } = parsed;
    if (![x, y, w, h].every((n) => typeof n === "number" && Number.isFinite(n))) return fallback;
    return clampBox({ x: x as number, y: y as number, w: w as number, h: h as number }, viewport);
  } catch {
    return fallback;
  }
}

/** Remember where the panel was put. A denied write costs the position, never the panel. */
export function persistPanelBox(box: PanelBox): void {
  const store = storage();
  if (!store) return;
  try {
    store.setItem(
      PANEL_STORAGE_KEY,
      JSON.stringify({
        x: Math.round(box.x),
        y: Math.round(box.y),
        w: Math.round(box.w),
        h: Math.round(box.h),
      }),
    );
  } catch {
    /* storage denied or full: the panel still moves, it just forgets next launch */
  }
}

export const ANNOTATION_STORAGE_PREFIX = "emrg.annotations.";

type StoredState = Record<string, Annotation[]>;

function storage(): Storage | null {
  try {
    return typeof localStorage === "undefined" ? null : localStorage;
  } catch {
    return null;
  }
}

/** Everything stored for one session, or `{}` — a denied or corrupt store reads as nothing yet. */
export function loadAnnotationState(sid: string): StoredState {
  const store = storage();
  if (!store) return {};
  try {
    const raw = store.getItem(`${ANNOTATION_STORAGE_PREFIX}${sid}`);
    if (!raw) return {};
    const parsed = JSON.parse(raw) as unknown;
    if (!parsed || typeof parsed !== "object") return {};
    return parsed as StoredState;
  } catch {
    return {};
  }
}

export function loadAnnotations(sid: string, messageKey: string): Annotation[] {
  const list = loadAnnotationState(sid)[messageKey];
  return Array.isArray(list) ? list : [];
}

/**
 * Persist one message's annotations, leaving the session's other messages alone.
 *
 * A denied write is not an error the person has to see: the batch stays on screen and only its
 * persistence is lost, which is the same bargain `storedColumnWidth` makes.
 */
export function saveAnnotations(
  sid: string,
  messageKey: string,
  list: readonly Annotation[],
): void {
  const store = storage();
  if (!store) return;
  try {
    const state = loadAnnotationState(sid);
    state[messageKey] = [...list];
    store.setItem(`${ANNOTATION_STORAGE_PREFIX}${sid}`, JSON.stringify(state));
  } catch {
    /* storage denied or full: the annotations stay in memory only */
  }
}
