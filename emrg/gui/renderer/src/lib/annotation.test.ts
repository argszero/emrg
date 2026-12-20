/**
 * Annotation anchoring (issue #3296). These tests take the DOM apart the way the transcript does
 * — a re-render with a different element structure, text inserted before the quote, a repeated
 * word, a rewritten source — and hold the identity to the same occurrence every time. Anything
 * weaker would resolve to *an* occurrence and report success.
 */

import { afterAll, afterEach, beforeAll, describe, expect, it, vi } from "vitest";
import {
  anchorFromRange,
  anchorLine,
  clampBox,
  composeMessage,
  contextOf,
  defaultPanelBox,
  insideLine,
  loadAnnotations,
  messageFingerprint,
  momentSelector,
  normalizeRegion,
  pageSizeOf,
  regionPxOf,
  regionSelector,
  PANEL_MIN_H,
  PANEL_MIN_W,
  PANEL_STORAGE_KEY,
  persistPanelBox,
  plainTextOf,
  relocate,
  saveAnnotations,
  sourceLine,
  splitSpans,
  storedPanelBox,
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

describe("the sent message is CommonMark", () => {
  it("falls back to the block for a record that carries no anchor", () => {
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

  it("sends the anchor record whole, not just the words", () => {
    // 宿主 2026-12-09T20:55：发出去的是完整定位内容，不简化、不改格式。
    expect(
      composeMessage([
        {
          exact: "本地",
          prefix: "前三个由档案决定，模板层与运",
          suffix: "态、技能",
          start: 51,
          end: 53,
          body: "添加“本地”",
        },
      ]),
    ).toBe(
      '{"exact":"本地","prefix":"前三个由档案决定，模板层与运","suffix":"态、技能","start":51,"end":53}' +
        "\n\n添加“本地”",
    );
  });

  it("keeps each annotation's record inside its own list item", () => {
    expect(
      composeMessage([
        { exact: "本地", prefix: "模板层与运", suffix: "态", start: 3, end: 5, body: "加这个" },
        {
          exact: "capabilityType=EXPERT_SKILL 的那些",
          prefix: "只放",
          suffix: "的技能",
          start: 40,
          end: 70,
          body: "这三个字不要",
        },
      ]),
    ).toBe(
      '1. {"exact":"本地","prefix":"模板层与运","suffix":"态","start":3,"end":5}\n\n   加这个\n\n' +
        '2. {"exact":"capabilityType=EXPERT_SKILL 的那些","prefix":"只放","suffix":"的技能","start":40,"end":70}' +
        "\n\n   这三个字不要",
    );
  });

  it("sends an anchor for a whole-block selection too, and falls back only when there is none", () => {
    // 选中整块也照样是一条锚点：前后文可能是空的，`exact` 与位置不是。
    expect(
      composeMessage([
        { exact: "整段文字", prefix: "", suffix: "", start: 0, end: 4, body: "看这里" },
      ]),
    ).toBe('{"exact":"整段文字","prefix":"","suffix":"","start":0,"end":4}\n\n看这里');
    // 老 payload 没有锚点，只有块：那一半的形状逐字不变。
    expect(composeMessage([{ paragraph: "整段文字", body: "看这里" }])).toBe(
      "> 整段文字\n\n看这里",
    );
    expect(composeMessage([{ exact: "  ", paragraph: "整段文字", body: "看这里" }])).toBe(
      "> 整段文字\n\n看这里",
    );
  });

  it("tells two copies of one word apart by their neighbours", () => {
    // 前后文就是为这一件事存在的：同一个词出现两次，只有它两侧的字能分开。
    expect(
      composeMessage([
        { exact: "弹窗", prefix: "先把这个", suffix: "关掉", start: 3, end: 5, body: "先看这个" },
      ]),
    ).toBe('{"exact":"弹窗","prefix":"先把这个","suffix":"关掉","start":3,"end":5}\n\n先看这个');
    expect(
      composeMessage([
        {
          exact: "弹窗",
          prefix: "再回来处理那个",
          suffix: "的宽度",
          start: 15,
          end: 17,
          body: "先看这个",
        },
      ]),
    ).toBe(
      '{"exact":"弹窗","prefix":"再回来处理那个","suffix":"的宽度","start":15,"end":17}\n\n先看这个',
    );
  });

  it("keeps the file address after the record and the annotation", () => {
    expect(
      composeMessage([
        {
          exact: "本地",
          prefix: "模板层与运",
          suffix: "态",
          start: 1,
          end: 3,
          body: "改这里",
          source: "`/a/b.html` · `body > p`",
        },
      ]),
    ).toBe(
      '{"exact":"本地","prefix":"模板层与运","suffix":"态","start":1,"end":3}\n\n改这里\n\n`/a/b.html` · `body > p`',
    );
  });

  it("leaves out a field the record does not carry, rather than inventing an empty one", () => {
    expect(anchorLine({ exact: "词" })).toBe('{"exact":"词"}');
    expect(anchorLine({ exact: "词", prefix: "", suffix: "" })).toBe(
      '{"exact":"词","prefix":"","suffix":""}',
    );
    expect(anchorLine({ exact: "   " })).toBe("");
  });

  it("cuts the neighbours from the text the offsets count in, so chrome cannot get in", () => {
    // 宿主 2026-12-09：suffix 里混进了回复的时钟（`…校验11:18`），因为库是从原始 DOM 截的。
    const text = "再回来处理那个弹窗的宽度，宽度不对会挡住校验";
    expect(contextOf(text, 7, 9)).toEqual({
      prefix: "再回来处理那个",
      suffix: "的宽度，宽度不对会挡住校验",
    });
    expect(contextOf(text, 0, 5)).toEqual({
      prefix: "",
      suffix: "那个弹窗的宽度，宽度不对会挡住校验",
    });
    // 偏移落在文本之外时按边界裁，不给出一段错位的前后文。
    expect(contextOf(text, -3, 3)).toEqual({
      prefix: "",
      suffix: "处理那个弹窗的宽度，宽度不对会挡住校验",
    });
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

describe("the panel's own box (host 2026-12-03T18:38:18)", () => {
  it("starts where the stylesheet used to pin it", () => {
    // 原来写死在 annotation.css 里：right: 20px; top: 76px; width: 340px。
    expect(defaultPanelBox({ w: 1200, h: 900 })).toEqual({ x: 840, y: 76, w: 340, h: 520 });
  });

  it("pulls a stored box back inside a window that shrank since", () => {
    expect(clampBox({ x: 900, y: 800, w: 340, h: 520 }, { w: 800, h: 600 })).toEqual({
      x: 460,
      y: 80,
      w: 340,
      h: 520,
    });
  });

  it("stops a drag at the floor rather than below it", () => {
    expect(clampBox({ x: 0, y: 0, w: 10, h: 10 }, { w: 800, h: 600 })).toEqual({
      x: 0,
      y: 0,
      w: PANEL_MIN_W,
      h: PANEL_MIN_H,
    });
  });

  it("answers the default for a stored value that is not four numbers", () => {
    localStorage.setItem(PANEL_STORAGE_KEY, JSON.stringify({ x: 1, y: 2 }));
    expect(storedPanelBox({ w: 1200, h: 900 })).toEqual(defaultPanelBox({ w: 1200, h: 900 }));
    localStorage.setItem(PANEL_STORAGE_KEY, "{not json");
    expect(storedPanelBox({ w: 1200, h: 900 })).toEqual(defaultPanelBox({ w: 1200, h: 900 }));
  });

  it("round-trips what was stored, clamped to today's window", () => {
    persistPanelBox({ x: 100.4, y: 200.6, w: 300, h: 400 });
    expect(storedPanelBox({ w: 1200, h: 900 })).toEqual({ x: 100, y: 201, w: 300, h: 400 });
  });
});

describe("an annotation on a previewed page carries its address", () => {
  it("keeps each source line inside the item it belongs to", () => {
    expect(
      composeMessage([
        { paragraph: "第一段", body: "改这里", source: sourceLine("/a/b.html", "body > h1") },
        { paragraph: "第二段", body: "还有这里", source: sourceLine("/a/b.html", "body > p") },
      ]),
    ).toBe(
      "1. > 第一段\n\n   改这里\n\n   `/a/b.html` · `body > h1`\n\n" +
        "2. > 第二段\n\n   还有这里\n\n   `/a/b.html` · `body > p`",
    );
  });

  it("leaves a message with no source exactly as it was before", () => {
    // 不带出处是聊天页那一批的老形状：这一半必须逐字不变，否则两个入口的消息会长得不一样。
    expect(composeMessage([{ paragraph: "第一段", body: "先改这里" }])).toBe(
      "> 第一段\n\n先改这里",
    );
  });
});

describe("a box drawn on a page (host 2026-12-04T12:03)", () => {
  it("turns the pixels a page reported into percentages of the page", () => {
    expect(normalizeRegion({ x: 100, y: 200, w: 200, h: 100 }, { w: 1000, h: 1000 })).toEqual({
      l: 10,
      t: 20,
      w: 20,
      h: 10,
    });
    // 两位小数够用：百分比说的是位置，不是像素。
    expect(normalizeRegion({ x: 1, y: 1, w: 1, h: 1 }, { w: 300, h: 300 })).toEqual({
      l: 0.33,
      t: 0.33,
      w: 0.33,
      h: 0.33,
    });
  });

  it("clamps a drag that ended past the page instead of refusing it", () => {
    // 页面比窗口短，或者指针拖出了页面：留下的那部分仍然指得着，这条批注才有用。
    expect(normalizeRegion({ x: 900, y: 900, w: 400, h: 400 }, { w: 1000, h: 1000 })).toEqual({
      l: 90,
      t: 90,
      w: 10,
      h: 10,
    });
  });

  it("refuses a box that cannot be one, and a page that claims nonsense", () => {
    expect(normalizeRegion({ x: 0, y: 0, w: 0, h: 10 }, { w: 100, h: 100 })).toBeNull();
    expect(normalizeRegion({ x: 0, y: 0, w: 10, h: 10 }, { w: 0, h: 100 })).toBeNull();
    expect(normalizeRegion({ x: 120, y: 0, w: 10, h: 10 }, { w: 100, h: 100 })).toBeNull();
    // 页面报上来的东西是一句声称，不是一个数字。
    expect(regionPxOf({ x: 1, y: 2, w: 3 })).toBeNull();
    expect(regionPxOf({ x: "1", y: 2, w: 3, h: 4 })).toBeNull();
    expect(regionPxOf(null)).toBeNull();
    expect(pageSizeOf({ w: 0, h: 10 })).toBeNull();
    expect(pageSizeOf({ w: 100 })).toBeNull();
    expect(pageSizeOf(null)).toBeNull();
  });

  it("writes the rectangle in the standard's own spelling", () => {
    expect(regionSelector({ l: 12.5, t: 30, w: 20, h: 8 })).toBe("xywh=percent:12.5,30,20,8");
  });

  it("names what the box covered, and says nothing when the page named nothing", () => {
    expect(insideLine(["h2#title", "p:nth-of-type(2)"])).toBe(
      "框内：`h2#title`、`p:nth-of-type(2)`",
    );
    expect(insideLine([])).toBe("");
    expect(insideLine(["  ", ""])).toBe("");
  });

  it("leads with the address, because a rectangle with no place points nowhere", () => {
    expect(
      composeMessage([
        {
          kind: "region",
          paragraph: "",
          body: "这块留白太多了",
          source: sourceLine("/a/b.html", "xywh=percent:10,20,20,10"),
          boxed: "季度复盘",
          inside: ["h2#title"],
        },
      ]),
    ).toBe("`/a/b.html` · `xywh=percent:10,20,20,10`\n> 季度复盘\n框内：`h2#title`\n\n这块留白太多了");
  });

  it("puts a box beside a selection in one ordered list", () => {
    expect(
      composeMessage([
        { paragraph: "弹窗出现了两次", body: "为什么" },
        {
          kind: "region",
          paragraph: "",
          body: "这里的间距不对",
          source: sourceLine("/a/b.html", "xywh=percent:50,10,20,20"),
          inside: ["div#chart"],
        },
      ]),
    ).toBe(
      "1. > 弹窗出现了两次\n\n   为什么\n\n" +
        "2. `/a/b.html` · `xywh=percent:50,10,20,20`\n   框内：`div#chart`\n\n   这里的间距不对",
    );
  });

  it("sends a box with only its address when the page could name nothing inside it", () => {
    // 一张图、一块画布：框里没有字也没有对象名，地址仍然把这块指得清。
    expect(
      composeMessage([
        {
          kind: "region",
          paragraph: "",
          body: "这张图旧了",
          source: "`/a/b.png` · `xywh=percent:0,0,100,100`",
        },
      ]),
    ).toBe("`/a/b.png` · `xywh=percent:0,0,100,100`\n\n这张图旧了");
  });

  it("omits a box whose annotation is still empty", () => {
    expect(
      composeMessage([
        {
          kind: "region",
          paragraph: "",
          body: "   ",
          source: "`/a/b.html` · `xywh=percent:1,1,1,1`",
        },
      ]),
    ).toBe("");
  });
  it("a moment in a video is spelled the way a browser reads a media fragment", () => {
    expect(momentSelector(12.34)).toBe("t=12.3s");
    expect(momentSelector(0)).toBe("t=0.0s");
    expect(momentSelector(5)).toBe("t=5.0s");
    expect(momentSelector(Number.NaN)).toBe("t=0.0s");
    expect(momentSelector(-3)).toBe("t=0.0s");
  });
});
