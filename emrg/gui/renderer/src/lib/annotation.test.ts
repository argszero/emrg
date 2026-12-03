/**
 * Annotation anchoring (issue #3296). These tests take the DOM apart the way the transcript does
 * — a re-render with a different element structure, text inserted before the quote, a repeated
 * word, a rewritten source — and hold the identity to the same occurrence every time. Anything
 * weaker would resolve to *an* occurrence and report success.
 */

import { afterAll, afterEach, beforeAll, describe, expect, it, vi } from "vitest";
import {
  anchorFromRange,
  composeMessage,
  loadAnnotations,
  messageFingerprint,
  paragraphTextAt,
  plainTextOf,
  relocate,
  saveAnnotations,
  splitSpans,
  offsetsToRange,
  type Annotation,
} from "./annotation";

/**
 * Node 22+ installs an experimental global `localStorage` that is unusable without
 * `--localstorage-file`, and it shadows jsdom's — the same seam `cockpit.test.ts` stubs, for the
 * same reason. Without it every case here fails in `afterEach`, not on its own subject.
 */
function memoryStorage(): Storage {
  const map = new Map<string, string>();
  return {
    get length() {
      return map.size;
    },
    clear: () => map.clear(),
    getItem: (k: string) => map.get(k) ?? null,
    key: (i: number) => Array.from(map.keys())[i] ?? null,
    removeItem: (k: string) => {
      map.delete(k);
    },
    setItem: (k: string, v: string) => {
      map.set(k, String(v));
    },
  } as Storage;
}

const savedLocalStorage = (globalThis as Record<string, unknown>).localStorage;
beforeAll(() => {
  (globalThis as Record<string, unknown>).localStorage = memoryStorage();
});

afterAll(() => {
  (globalThis as Record<string, unknown>).localStorage = savedLocalStorage;
});

/** A root element holding `html`, attached to the document so ranges behave as in the app. */
function root(html: string): HTMLElement {
  const el = document.createElement("div");
  el.innerHTML = html;
  document.body.appendChild(el);
  return el;
}

/** The range covering the `nth` (1-based) occurrence of `word` inside `el`. */
function rangeOf(el: HTMLElement, word: string, nth = 1): Range {
  const text = plainTextOf(el);
  let at = -1;
  for (let i = 0; i < nth; i++) {
    at = text.indexOf(word, at + 1);
    if (at < 0) throw new Error(`no occurrence ${nth} of ${word}`);
  }
  const range = offsetsToRange(el, at, at + word.length);
  if (!range) throw new Error("range not built");
  return range;
}

function anchorOf(el: HTMLElement, word: string, nth = 1) {
  const anchor = anchorFromRange(el, rangeOf(el, word, nth));
  if (!anchor) throw new Error("no anchor");
  return anchor;
}

afterEach(() => {
  document.body.innerHTML = "";
  localStorage.clear();
  vi.restoreAllMocks();
});

describe("an annotation resolves to the occurrence it was made on", () => {
  it("keeps two occurrences of one word apart", () => {
    const el = root("<p>先把这个弹窗关掉</p><p>再回来处理那个弹窗的宽度</p>");
    const first = anchorOf(el, "弹窗", 1);
    const second = anchorOf(el, "弹窗", 2);

    // Same four characters, two different addresses: the quote alone would name both.
    expect(first.exact).toBe(second.exact);
    expect(first.start).toBeLessThan(second.start);

    const a = relocate(el, first);
    const b = relocate(el, second);
    expect(a?.toString()).toBe("弹窗");
    expect(b?.toString()).toBe("弹窗");
    // Which one each landed on is the whole question, so it is asserted by its context.
    expect(el.textContent?.slice(0, rangeStartIn(el, a!))).toContain("先把这个");
    expect(el.textContent?.slice(0, rangeStartIn(el, b!))).toContain("再回来处理那个");
  });

  it("still resolves when text is inserted before it and every offset moves", () => {
    const el = root("<p>先把这个弹窗关掉</p>");
    const anchor = anchorOf(el, "弹窗");
    expect(anchor.start).toBe(4);

    el.innerHTML = `<p>${"新".repeat(20)}先把这个弹窗关掉</p>`;
    const moved = relocate(el, anchor);
    expect(moved?.toString()).toBe("弹窗");
    // The stored position is now wrong by twenty characters; the quote is what found it.
    expect(rangeStartIn(el, moved!)).toBe(24);
    expect(anchor.start).not.toBe(rangeStartIn(el, moved!));
  });

  it("resolves across a restructured DOM", () => {
    const before = root("<ol><li>alpha 弹窗 one</li><li>beta 弹窗 two</li></ol>");
    const anchor = anchorOf(before, "弹窗", 2);
    document.body.innerHTML = "";

    const after = root("<div><p>alpha 弹窗 one</p><p>beta 弹窗 two</p></div>");
    const range = relocate(after, anchor);
    expect(range?.toString()).toBe("弹窗");
    expect(plainTextOf(after).slice(0, rangeStartIn(after, range!))).toContain("beta ");
  });

  it("reports a rewritten original rather than moving the anchor", () => {
    const el = root("<p>先把这个弹窗关掉</p>");
    const anchor = anchorOf(el, "先把这个弹窗关掉");
    el.innerHTML = "<p>整段话被重写了，一个字都不剩</p>";
    expect(relocate(el, anchor)).toBeNull();
  });

  it("refuses a fuzzy landing that is not the quote itself", () => {
    const el = root("<p>这一段里有个很长很长的句子要做定位</p>");
    const anchor = anchorOf(el, "很长很长的句子");
    // The same neighbourhood, one character different: a resolution here would move silently.
    el.innerHTML = "<p>这一段里有个很长很长的一段话要做定位</p>";
    expect(relocate(el, anchor)).toBeNull();
  });
});

/** Where a range starts in the root's plain text — the reading the assertions above compare. */
function rangeStartIn(el: HTMLElement, range: Range): number {
  const prefix = el.ownerDocument.createRange();
  prefix.selectNodeContents(el);
  prefix.setEnd(range.startContainer, range.startOffset);
  return prefix.toString().length;
}

describe("overlapping annotations are split at every boundary", () => {
  it("splits three mutually overlapping spans", () => {
    const spans = splitSpans([
      { id: "a", start: 0, end: 10 },
      { id: "b", start: 5, end: 15 },
      { id: "c", start: 8, end: 20 },
    ]);
    expect(spans).toEqual([
      { start: 0, end: 5, ids: ["a"] },
      { start: 5, end: 8, ids: ["a", "b"] },
      { start: 8, end: 10, ids: ["a", "b", "c"] },
      { start: 10, end: 15, ids: ["b", "c"] },
      { start: 15, end: 20, ids: ["c"] },
    ]);
  });

  it("keeps a single character and a whole sentence as separate stretches", () => {
    const spans = splitSpans([
      { id: "word", start: 4, end: 5 },
      { id: "sentence", start: 0, end: 12 },
    ]);
    expect(spans).toEqual([
      { start: 0, end: 4, ids: ["sentence"] },
      { start: 4, end: 5, ids: ["word", "sentence"] },
      { start: 5, end: 12, ids: ["sentence"] },
    ]);
  });

  it("collapses two ranges over exactly the same stretch into one", () => {
    const spans = splitSpans([
      { id: "first", start: 3, end: 9 },
      { id: "second", start: 3, end: 9 },
    ]);
    expect(spans).toEqual([{ start: 3, end: 9, ids: ["first", "second"] }]);
  });

  it("ignores an empty range rather than painting nothing at a boundary", () => {
    expect(splitSpans([{ id: "empty", start: 5, end: 5 }])).toEqual([]);
  });
});

describe("the paragraph travels with the annotation", () => {
  it("names the block the selection sits in, not the quoted words", () => {
    const el = root("<p>第一段内容</p><p>第二段里有个弹窗要关掉</p>");
    expect(paragraphTextAt(el, anchorOf(el, "弹窗").start)).toBe("第二段里有个弹窗要关掉");
  });

  it("flattens a block whose text is broken across elements", () => {
    const el = root("<p>先看 <code>alpha</code> 再 说 弹窗</p>");
    expect(paragraphTextAt(el, anchorOf(el, "弹窗").start)).toBe("先看 alpha 再 说 弹窗");
  });
});

describe("the sent message is CommonMark", () => {
  it("quotes the paragraph, then the annotation, for one annotation", () => {
    expect(composeMessage([{ paragraph: "第二段里有个弹窗要关掉", body: "这个宽度不对" }])).toBe(
      "> 第二段里有个弹窗要关掉\n\n这个宽度不对",
    );
  });

  it("puts several annotations in one ordered list, in the order given", () => {
    const sent = composeMessage([
      { paragraph: "第一段", body: "先改这里" },
      { paragraph: "第二段", body: "再改这里" },
    ]);
    expect(sent).toBe("1. > 第一段\n\n   先改这里\n\n2. > 第二段\n\n   再改这里");
  });

  it("omits an annotation whose body is still empty", () => {
    expect(composeMessage([{ paragraph: "第一段", body: "   " }])).toBe("");
    expect(
      composeMessage([
        { paragraph: "第一段", body: "" },
        { paragraph: "第二段", body: "只发这一条" },
      ]),
    ).toBe("> 第二段\n\n只发这一条");
  });

  it("keeps a multi-line body's lines inside the list item", () => {
    expect(
      composeMessage([
        { paragraph: "甲", body: "一" },
        { paragraph: "乙", body: "第一行\n第二行" },
      ]),
    ).toBe("1. > 甲\n\n   一\n\n2. > 乙\n\n   第一行\n   第二行");
  });
});

describe("a reply is keyed by its own text, per session", () => {
  it("takes twelve hex characters of the text's SHA-256", async () => {
    const key = await messageFingerprint("一段回复的正文");
    expect(key).toMatch(/^[0-9a-f]{12}$/);
    // The same text keys the same; a changed reply does not.
    expect(await messageFingerprint("一段回复的正文")).toBe(key);
    expect(await messageFingerprint("一段回复的正文。")).not.toBe(key);
  });

  it("round-trips one message's annotations without touching another's", () => {
    const one: Annotation[] = [
      { id: "a1", exact: "弹窗", prefix: "", suffix: "", start: 3, end: 5, body: "改宽度" },
    ];
    const two: Annotation[] = [
      { id: "b1", exact: "校验", prefix: "", suffix: "", start: 0, end: 2, body: "不对" },
    ];
    saveAnnotations("s_1", "msg-one", one);
    saveAnnotations("s_1", "msg-two", two);

    expect(loadAnnotations("s_1", "msg-one")).toEqual(one);
    expect(loadAnnotations("s_1", "msg-two")).toEqual(two);
    expect(loadAnnotations("s_2", "msg-one")).toEqual([]);
  });

  it("keeps working when storage refuses the write", () => {
    vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
      throw new Error("denied");
    });
    expect(() => saveAnnotations("s_1", "m", [])).not.toThrow();
    expect(loadAnnotations("s_1", "m")).toEqual([]);
  });

  it("reads a corrupt record as nothing yet rather than throwing", () => {
    localStorage.setItem("emrg.annotations.s_1", "{not json");
    expect(loadAnnotations("s_1", "m")).toEqual([]);
  });
});
