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
  plainTextOf,
  saveAnnotations,
  type Annotation,
} from "../lib/annotation";
import { t as translate } from "../lib/i18n";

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
}: {
  html: string;
  sid?: string;
  messageKey?: string;
  onSend: (text: string) => void;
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
        <AnnotationMode sid={sid} root={root} messageKey={messageKey} t={translate} onSend={onSend} />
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
  it("turns a selection into a card and sends the containing paragraph once", async () => {
    const sent: string[] = [];
    render(<Harness html={REPLY} onSend={(text) => sent.push(text)} />);

    selectWord("弹窗", 2);
    const body = await screen.findByTestId("anno-body");
    fireEvent.change(body, { target: { value: "这个宽度不对" } });

    fireEvent.click(screen.getByTestId("anno-send"));
    expect(sent).toEqual([
      "> 再回来处理那个弹窗的宽度，宽度不对会挡住校验\n\n这个宽度不对",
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
