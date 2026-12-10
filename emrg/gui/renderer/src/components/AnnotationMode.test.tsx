/**
 * Annotation mode (issue #3296). These cases take the two things a reader would notice — which
 * occurrence a mark covers, and what leaves the composer — and hold them to the DOM the transcript
 * actually builds, rather than to a fixture shaped for the test.
 */

import { afterAll, afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";
import { useState } from "react";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { AnnotationMode } from "./AnnotationMode";
import {
  messageFingerprint,
  offsetsToRange,
  PANEL_MIN_H,
  PANEL_MIN_W,
  plainTextOf,
  saveAnnotations,
  type Annotation,
} from "../lib/annotation";
import { t as translate } from "../lib/i18n";
// 样式表走 Vite 的 `?raw`，不走 `node:fs`（`tests/test_renderer_node_types.py`）。
import annotationCss from "../annotation.css?raw";

/** Node 22+'s experimental localStorage shadows jsdom's — same stub the storage suites install. */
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

/** The transcript's shape around a reply: body paragraphs plus chrome the mode must ignore. */
function Harness({
  html,
  sid = "s_test",
  messageKey,
  onSend,
  onClose,
}: {
  html: string;
  sid?: string;
  messageKey?: string;
  onSend: (text: string) => void;
  onClose?: () => void;
}) {
  const [root, setRoot] = useState<HTMLElement | null>(null);
  return (
    <>
      <div
        data-testid="msg"
        ref={(el) => {
          if (el && el !== root) setRoot(el);
        }}
      >
        <div className="msg-body" dangerouslySetInnerHTML={{ __html: html }} />
        <span className="msg-time" data-anno-skip="">
          11:18
        </span>
      </div>
      {root ? (
        <AnnotationMode
          sid={sid}
          root={root}
          messageKey={messageKey}
          t={translate}
          onSend={onSend}
          onClose={onClose}
        />
      ) : null}
    </>
  );
}

/** Select the `nth` occurrence of `word` inside the rendered reply and let the mode see it. */
function selectWord(word: string, nth = 1): void {
  const root = screen.getByTestId("msg");
  const text = plainTextOf(root);
  let at = -1;
  for (let i = 0; i < nth; i++) {
    at = text.indexOf(word, at + 1);
    if (at < 0) throw new Error(`no occurrence ${nth} of ${word}`);
  }
  const range = offsetsToRange(root, at, at + word.length);
  if (!range) throw new Error("no range");
  const sel = window.getSelection();
  if (!sel) throw new Error("no selection API");
  sel.removeAllRanges();
  sel.addRange(range);
  fireEvent.mouseUp(root);
}

// Both ends: a case's fingerprint resolves after its own assertions have passed, so the batch it
// persists can land before the next case renders — and two cases here share one reply's text, so
// the store is emptied on the way in as well.
beforeEach(() => {
  localStorage.clear();
});
afterEach(() => {
  localStorage.clear();
  vi.restoreAllMocks();
  window.getSelection()?.removeAllRanges();
});

const REPLY =
  "<p>先把这个弹窗关掉</p><p>再回来处理那个弹窗的宽度，宽度不对会挡住校验</p>";

describe("annotating a reply", () => {
  it("turns a selection into a card and sends the paragraph with the words that were selected", async () => {
    const sent: string[] = [];
    render(<Harness html={REPLY} onSend={(text) => sent.push(text)} />);

    selectWord("弹窗", 2);
    const body = await screen.findByTestId("anno-body");
    fireEvent.change(body, { target: { value: "这个宽度不对" } });

    fireEvent.click(screen.getByTestId("anno-send"));
    // 发出去的是那条锚点记录，完整：选中的字、它两侧各 32 字、它在正文里的位置（宿主
    // 2026-12-09T20:55）。
    expect(sent).toEqual([
      '{"exact":"弹窗","prefix":"先把这个弹窗关掉再回来处理那个","suffix":"的宽度，宽度不对会挡住校验","start":15,"end":17}' +
        "\n\n这个宽度不对",
    ]);
  });

  it("quotes the paragraph the words moved to, not the one their offset used to name", async () => {
    // An offset is where the words were, not where they are: a reply that gains a block above the
    // selection moves every one of them, while the words and their neighbours stay put. The quote
    // has to follow the words, or the opinion travels attached to a block nobody pointed at.
    const sent: string[] = [];
    const view = render(<Harness html={REPLY} onSend={(text) => sent.push(text)} />);

    selectWord("弹窗", 2);
    const body = await screen.findByTestId("anno-body");
    fireEvent.change(body, { target: { value: "这个宽度不对" } });

    view.rerender(
      <Harness html={`<p>新增的一段说明</p>${REPLY}`} onSend={(text) => sent.push(text)} />,
    );
    fireEvent.click(screen.getByTestId("anno-send"));

    // 位置跟着字走：前面新插了 7 个字，start 从 15 移到 22，锚点周围那段文本也随之前移。
    expect(sent).toEqual([
      '{"exact":"弹窗","prefix":"新增的一段说明先把这个弹窗关掉再回来处理那个","suffix":"的宽度，宽度不对会挡住校验","start":22,"end":24}' +
        "\n\n这个宽度不对",
    ]);
  });

  it("marks the occurrence that was selected, not the first repeat of the word", async () => {
    render(<Harness html={REPLY} onSend={() => {}} />);
    selectWord("弹窗", 2);

    await waitFor(() => {
      expect(screen.getByTestId("msg").querySelectorAll("mark.anno-mark")).toHaveLength(1);
    });
    const mark = screen.getByTestId("msg").querySelector("mark.anno-mark");
    expect(mark?.textContent).toBe("弹窗");
    // Its context is the second paragraph's; the first paragraph's copy is unmarked.
    expect(mark?.closest("p")?.textContent).toContain("再回来处理");
  });

  it("paints one mark per non-overlapping stretch when annotations overlap", async () => {
    render(<Harness html={REPLY} onSend={() => {}} />);
    selectWord("弹窗", 2);
    selectWord("弹窗的宽度", 1);

    await waitFor(() => {
      expect(screen.getByTestId("msg").querySelectorAll("mark.anno-mark")).toHaveLength(2);
    });
    const [whole, inner] = Array.from(
      screen.getByTestId("msg").querySelectorAll("mark.anno-mark"),
    ) as HTMLElement[];
    // The containing stretch carries both ids, so a click can cycle between them.
    expect(whole.getAttribute("data-anno-ids")?.split(",")).toHaveLength(2);
    expect(inner.getAttribute("data-anno-ids")?.split(",")).toHaveLength(1);
  });

  it("removes the mark when its card is deleted", async () => {
    render(<Harness html={REPLY} onSend={() => {}} />);
    selectWord("弹窗", 2);
    await waitFor(() => {
      expect(screen.getByTestId("msg").querySelectorAll("mark.anno-mark")).toHaveLength(1);
    });

    fireEvent.click(screen.getByLabelText(translate("annotate.delete")));
    await waitFor(() => {
      expect(screen.getByTestId("msg").querySelectorAll("mark.anno-mark")).toHaveLength(0);
    });
    expect(screen.queryAllByTestId("anno-card")).toHaveLength(0);
  });

  it("says the original changed, and keeps the words, when the reply was rewritten", async () => {
    // The transcript keys a reply by its own id, so a reply re-rendered with different words still
    // finds its batch — and an anchor that no longer points anywhere says so instead of moving.
    const stored: Annotation[] = [
      {
        id: "anno-1",
        exact: "这一段要被整段替换掉",
        prefix: "",
        suffix: "",
        start: 0,
        end: 10,
        body: "改一下措辞",
      },
    ];
    saveAnnotations("s_test", "entry-1", stored);

    render(
      <Harness html="<p>这一句是重写过的</p>" sid="s_test" messageKey="entry-1" onSend={() => {}} />,
    );
    const stale = await screen.findByTestId("anno-stale");
    expect(stale.textContent).toContain(translate("annotate.stale"));
    expect(stale.textContent).toContain("这一段要被整段替换掉");
    expect(screen.getByTestId("msg").querySelectorAll("mark.anno-mark")).toHaveLength(0);
  });

  it("loads a stored batch for the same reply and keeps it after an edit", async () => {
    const html = "<p>把弹窗的宽度调好</p>";
    const container = document.createElement("div");
    container.innerHTML = `<div class="msg-body">${html}</div>`;
    const text = plainTextOf(container);
    const key = await messageFingerprint(text);
    const at = text.indexOf("弹窗");
    saveAnnotations("s_test", key, [
      {
        id: "anno-1",
        exact: "弹窗",
        prefix: text.slice(0, at),
        suffix: text.slice(at + 2),
        start: at,
        end: at + 2,
        body: "宽度要小一点",
      },
    ]);

    render(<Harness html={html} sid="s_test" onSend={() => {}} />);
    const body = (await screen.findByTestId("anno-body")) as HTMLTextAreaElement;
    expect(body.value).toBe("宽度要小一点");

    fireEvent.change(body, { target: { value: "宽度要再小一点" } });
    await waitFor(() => {
      const raw = localStorage.getItem("emrg.annotations.s_test");
      expect(raw).toContain("宽度要再小一点");
    });
  });
});

/**
 * The panel's shape, asked of the stylesheet's own text (host 2026-12-03T16:11:38).
 *
 * This environment computes no layout, so nothing above can hold a `position`, a height bound or a
 * scroller: those live in CSS, and a test that cannot see CSS cannot hold them. Three regressions
 * would keep every DOM assertion in this file green and only show up in the host's window — the
 * panel back in the text flow, its list unbounded, and a colour written into the sheet. So each is
 * read out of the file as text.
 */
function rule(css: string, selector: string): string {
  const at = css.indexOf(`${selector} {`);
  if (at < 0) throw new Error(`no rule for ${selector}`);
  return css.slice(at, css.indexOf("}", at) + 1);
}

describe("the panel floats, and only its list scrolls (host 2026-12-03T16:11:38)", () => {
  it("panel is a fixed layer over the reply, never a box inside it", () => {
    const panel = rule(annotationCss, ".react-shell .anno-panel");
    expect(panel).toContain("position: fixed");
    // 与用量排行同一层：都浮在正文上，都在对话框（1000）和提示条（1100）之下
    expect(panel).toContain("z-index: 900");
    // 旧版是 float: right —— 每加一条批注就把被批注的段落挤窄一次
    expect(panel).not.toContain("float:");
    // 「永不大于窗口」这条边界跟着位置一起搬进了 `clampBox`（宿主 2026-12-03T18:38:18 要能
    // 拖能缩放）：样式表钉不住一个拖动产生的值，所以这里量的是面板在窗口里的实际尺寸。
    render(<Harness html={REPLY} onSend={() => {}} />);
    const el = screen.getByTestId("anno-panel");
    expect(parseFloat(el.style.width)).toBeLessThanOrEqual(window.innerWidth);
    expect(parseFloat(el.style.height)).toBeLessThanOrEqual(window.innerHeight);
  });

  it("only the list scrolls, so twenty annotations cost one scrollbar", () => {
    const list = rule(annotationCss, ".react-shell .anno-list");
    expect(list).toContain("overflow-y: auto");
    // 弹性高度必须能从内部收缩，否则滚动条落在面板身上而不是列表上
    expect(list).toContain("min-height: 0");
    // 头（标题、发送、关闭）在列表外面：滚到哪儿都点得到
    render(<Harness html={REPLY} onSend={() => {}} onClose={() => {}} />);
    const head = document.querySelector(".anno-panel-head") as HTMLElement;
    const body = screen.getByTestId("anno-list");
    expect(head.contains(body)).toBe(false);
    expect(body.parentElement?.classList.contains("anno-panel")).toBe(true);
  });

  it("writes no colour value at all, so each theme gets its own panel", () => {
    // 宿主报的原始缺陷：浅色主题下浮着一个深色块。原因就是这一层写死了回退色值
    // （`var(--panel-bg, rgba(20, 20, 24, 0.96))`），而 `--panel-bg` 全仓没有定义。
    const css = annotationCss.replace(/\/\*[\s\S]*?\*\//g, "");
    expect(css).not.toMatch(/#[0-9a-fA-F]{3,8}\b/);
    expect(css).not.toMatch(/\b(?:rgba?|hsla?)\(/);
  });

  it("the ✕ and Escape both close it", () => {
    const onClose = vi.fn();
    render(<Harness html={REPLY} onSend={() => {}} onClose={onClose} />);

    fireEvent.click(screen.getByTestId("anno-close"));
    expect(onClose).toHaveBeenCalledTimes(1);

    fireEvent.keyDown(window, { key: "Escape" });
    expect(onClose).toHaveBeenCalledTimes(2);
  });
});

describe("the panel can be moved and resized (host 2026-12-03T18:38:18)", () => {
  const box = () => {
    const el = screen.getByTestId("anno-panel");
    return {
      x: parseFloat(el.style.left),
      y: parseFloat(el.style.top),
      w: parseFloat(el.style.width),
      h: parseFloat(el.style.height),
    };
  };

  it("starts at the right edge under the status band, at the size the stylesheet used to fix", () => {
    render(<Harness html={REPLY} onSend={() => {}} />);
    expect(box()).toEqual({
      x: window.innerWidth - 340 - 20,
      y: 76,
      w: 340,
      h: 520,
    });
  });

  it("drags by its header, and never leaves the window", () => {
    render(<Harness html={REPLY} onSend={() => {}} />);
    const before = box();
    const head = screen.getByTestId("anno-head");

    fireEvent.mouseDown(head, { clientX: 500, clientY: 100, button: 0 });
    fireEvent.mouseMove(window, { clientX: 440, clientY: 140 });
    fireEvent.mouseUp(window);
    expect(box()).toEqual({ ...before, x: before.x - 60, y: before.y + 40 });

    // 拖出窗口右下角：位置被夹回来，尺寸不动
    fireEvent.mouseDown(head, { clientX: 500, clientY: 100, button: 0 });
    fireEvent.mouseMove(window, { clientX: 9000, clientY: 9000 });
    fireEvent.mouseUp(window);
    const clamped = box();
    expect(clamped.x + clamped.w).toBeLessThanOrEqual(window.innerWidth);
    expect(clamped.y + clamped.h).toBeLessThanOrEqual(window.innerHeight);
    expect(clamped.w).toBe(before.w);
    expect(clamped.h).toBe(before.h);
  });

  it("resizes from the corner, and a drag cannot make it unusable", () => {
    render(<Harness html={REPLY} onSend={() => {}} />);
    const before = box();
    const grip = screen.getByTestId("anno-grip");

    fireEvent.mouseDown(grip, { clientX: 900, clientY: 700, button: 0 });
    fireEvent.mouseMove(window, { clientX: 940, clientY: 730 });
    fireEvent.mouseUp(window);
    expect(box().w).toBe(before.w + 40);
    expect(box().h).toBe(before.h + 30);

    // 往回拖到远小于下限：停在下限，而不是缩成一条线
    fireEvent.mouseDown(grip, { clientX: 900, clientY: 700, button: 0 });
    fireEvent.mouseMove(window, { clientX: -5000, clientY: -5000 });
    fireEvent.mouseUp(window);
    expect(box().w).toBe(PANEL_MIN_W);
    expect(box().h).toBe(PANEL_MIN_H);
  });

  it("comes back where it was left, and a double-click puts it back", () => {
    const first = render(<Harness html={REPLY} onSend={() => {}} />);
    const head = screen.getByTestId("anno-head");
    fireEvent.mouseDown(head, { clientX: 500, clientY: 100, button: 0 });
    fireEvent.mouseMove(window, { clientX: 440, clientY: 140 });
    fireEvent.mouseUp(window);
    const moved = box();
    expect(moved).not.toEqual({ x: window.innerWidth - 360, y: 76, w: 340, h: 520 });
    first.unmount();

    // 位置是宿主的，不是某一条回复的：关掉再开，它还在原处
    render(<Harness html={REPLY} onSend={() => {}} />);
    expect(box()).toEqual(moved);

    fireEvent.doubleClick(screen.getByTestId("anno-head"));
    expect(box()).toEqual({
      x: window.innerWidth - 340 - 20,
      y: 76,
      w: 340,
      h: 520,
    });
  });
});
