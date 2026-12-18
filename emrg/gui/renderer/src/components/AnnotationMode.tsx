/**
 * Annotation mode for a finished reply (issue #3296).
 *
 * A reply is annotatable only when it is done — the transcript hands this component a root element
 * holding that reply's text and nothing else. Everything about *where* an annotation points lives
 * in `lib/annotation.ts`; this file is the mode itself: cards beside the text, marks inside it, and
 * one message on the way out.
 *
 * Three decisions are worth naming here.
 *
 * **The marks are painted, not rendered.** The body arrives as sanitized HTML behind
 * `dangerouslySetInnerHTML`, so a highlight cannot come from React's own tree without giving up
 * markdown rendering. `paintMarks` therefore wraps each resolved stretch in a `<mark>` and returns
 * the undo that takes them all out again; every pass starts by undoing, so a re-render cannot nest
 * one pass inside another. Text content is unchanged by wrapping, which is why the offsets a pass
 * computed stay valid while it runs — and why it applies from the end backwards.
 *
 * **One colour per annotation, decided once.** A mark, its badge and its card read `--anno-color`
 * from the same index. A second place choosing a colour would let a mark and its card disagree
 * about which annotation is which, which is the one thing the colour is for.
 *
 * **The panel is a layer, not a column.** Where it sits is `annotation.css`'s business (`position:
 * fixed`, its own scroller); what matters here is that it stays outside `root`, so a click in it is
 * never a selection in the reply. Its two dismissals — the ✕ and Escape — are wired here, because a
 * layer that floats over the text needs a way out that does not require selecting anything.
 */

import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { useOverlay } from "../lib/overlay";
import type { CSSProperties, MouseEvent as ReactMouseEvent } from "react";
import type { TranslateFn } from "../lib/i18n";
import {
  anchorFromRange,
  clampBox,
  composeMessage,
  contextOf,
  defaultPanelBox,
  loadAnnotations,
  messageFingerprint,
  offsetsToRange,
  persistPanelBox,
  plainTextOf,
  rangeToOffsets,
  relocate,
  saveAnnotations,
  splitSpans,
  storedPanelBox,
  type Annotation,
  type ComposeItem,
  type PanelBox,
} from "../lib/annotation";

/** One colour per annotation, in creation order. */
export const ANNO_COLORS = ["#4a9eff", "#f0a020", "#43c08a", "#d0559e", "#9d7bea", "#e06a4a"];

export function annoColor(index: number): string {
  return ANNO_COLORS[Math.max(0, index) % ANNO_COLORS.length];
}

/** The window a dragged panel has to stay inside. */
function viewport(): { w: number; h: number } {
  return { w: window.innerWidth, h: window.innerHeight };
}

/** Take every mark this mode painted back out, merging the text nodes it split. */
function unwrapMarks(root: HTMLElement): void {
  const marks = Array.from(root.querySelectorAll("mark.anno-mark"));
  for (const mark of marks) {
    const parent = mark.parentNode;
    if (!parent) continue;
    while (mark.firstChild) parent.insertBefore(mark.firstChild, mark);
    parent.removeChild(mark);
    (parent as Node).normalize?.();
  }
}

/**
 * Paint one `<mark>` per non-overlapping stretch, each carrying the ids that cover it.
 *
 * Returns the undo. `colorOf` maps an annotation id to its colour, so a stretch covered by several
 * annotations takes the colour of the first and names the rest in `data-anno-ids`; a click cycles
 * through them and re-colours the stretch, which is how a shared stretch stays readable.
 */
export function paintMarks(
  root: HTMLElement,
  spans: readonly { start: number; end: number; ids: string[] }[],
  colorOf: (id: string) => string,
  onPick: (id: string) => void,
): () => void {
  unwrapMarks(root);
  const doc = root.ownerDocument;
  if (!doc) return () => {};
  for (let i = spans.length - 1; i >= 0; i--) {
    const span = spans[i];
    const range = offsetsToRange(root, span.start, span.end);
    if (!range) continue;
    const mark = doc.createElement("mark");
    mark.className = span.ids.length > 1 ? "anno-mark anno-mark-multi" : "anno-mark";
    mark.setAttribute("data-anno-ids", span.ids.join(","));
    mark.setAttribute("data-anno-cycle", "0");
    mark.style.setProperty("--anno-color", colorOf(span.ids[0]));
    mark.appendChild(range.extractContents());
    range.insertNode(mark);
  }
  const onClick = (event: Event): void => {
    const target = event.target as Element | null;
    const mark = target?.closest?.("mark.anno-mark") as HTMLElement | null;
    if (!mark) return;
    const ids = (mark.getAttribute("data-anno-ids") ?? "").split(",").filter(Boolean);
    if (!ids.length) return;
    const next = (Number(mark.getAttribute("data-anno-cycle") ?? "0") + 1) % ids.length;
    mark.setAttribute("data-anno-cycle", String(next));
    mark.style.setProperty("--anno-color", colorOf(ids[next]));
    onPick(ids[next]);
  };
  root.addEventListener("click", onClick);
  return () => {
    root.removeEventListener("click", onClick);
    unwrapMarks(root);
  };
}

export interface AnnotationModeProps {
  /** the session the batch belongs to; annotations are stored per session */
  sid: string;
  /** the element holding one finished reply's text — never the whole transcript */
  root: HTMLElement | null;
  /**
   * The reply's own id, when the caller has one. Preferred over the derived fingerprint: an id
   * outlives a re-render *and* an edit to the words, so a reply whose text changed still shows its
   * batch and says which annotations no longer point at anything — where a text-derived key would
   * lose the whole batch without a word.
   */
  messageKey?: string;
  t: TranslateFn;
  /** send one user message; the caller owns the channel */
  onSend: (text: string) => void;
  /**
   * Close the panel. Optional so a caller that mounts the mode permanently still works, but the
   * floating panel always passes one: it covers the reply it describes, so it has to be dismissible.
   */
  onClose?: () => void;
}

export function AnnotationMode({ sid, root, messageKey, t, onSend, onClose }: AnnotationModeProps) {
  // Host, 2026-12-18: mounted only while the panel is open; the right column's native
  // browser view would be painted above it.
  useOverlay(true);
  const [items, setItems] = useState<Annotation[]>([]);
  const [active, setActive] = useState<string | null>(null);
  const [stale, setStale] = useState<string[]>([]);
  const [keyError, setKeyError] = useState(false);
  const keyRef = useRef<string | null>(null);
  const seqRef = useRef(0);
  const loadedRef = useRef(false);

  // Where the panel sits and how big it is (host 2026-12-03T18:38:18). State rather than a rule in
  // the stylesheet: a drag produces a position, and a style sheet cannot clamp one. The one rule the
  // CSS used to carry — never larger than the window — moved into `clampBox` with it.
  const [box, setBox] = useState<PanelBox>(() => storedPanelBox(viewport()));
  const [drag, setDrag] = useState<"move" | "resize" | null>(null);
  const dragStart = useRef<{
    kind: "move" | "resize";
    x: number;
    y: number;
    box: PanelBox;
  } | null>(null);

  // Put it back where it was left: a position is the reader's choice, so it outlives the panel
  // closing and outlives the reply it was opened on.
  useEffect(() => {
    persistPanelBox(box);
  }, [box]);

  // One pair of window listeners for the whole drag. `anno-dragging` on the body does what
  // `col-resizing` does for a column handle: the pointer crosses the reply on its way, and a
  // selection there would create a new annotation mid-drag.
  useEffect(() => {
    if (!drag) return;
    document.body.classList.add("anno-dragging");
    const onMove = (event: MouseEvent): void => {
      const start = dragStart.current;
      if (!start) return;
      const dx = event.clientX - start.x;
      const dy = event.clientY - start.y;
      const next =
        start.kind === "move"
          ? { ...start.box, x: start.box.x + dx, y: start.box.y + dy }
          : { ...start.box, w: start.box.w + dx, h: start.box.h + dy };
      setBox(clampBox(next, viewport()));
    };
    const onUp = (): void => setDrag(null);
    window.addEventListener("mousemove", onMove);
    window.addEventListener("mouseup", onUp);
    return () => {
      window.removeEventListener("mousemove", onMove);
      window.removeEventListener("mouseup", onUp);
      document.body.classList.remove("anno-dragging");
    };
  }, [drag]);

  const beginDrag = (kind: "move" | "resize", event: ReactMouseEvent): void => {
    if (event.button !== 0) return;
    event.preventDefault();
    dragStart.current = { kind, x: event.clientX, y: event.clientY, box };
    setDrag(kind);
  };

  // Load this reply's stored annotations. The key is the reply's own text, so the same words give
  // the same key across reloads and a rewritten reply keeps its own (different) key.
  useEffect(() => {
    loadedRef.current = false;
    keyRef.current = null;
    setKeyError(false);
    if (!root) return;
    let cancelled = false;
    void (async () => {
      let key: string;
      if (messageKey) {
        key = messageKey;
      } else {
        try {
          key = await messageFingerprint(plainTextOf(root));
        } catch {
          if (!cancelled) setKeyError(true);
          return;
        }
      }
      if (cancelled) return;
      keyRef.current = key;
      const stored = loadAnnotations(sid, key);
      const unresolved = stored.filter((a) => !relocate(root, a)).map((a) => a.id);
      // A person can select before the fingerprint resolves — a digest is async, so the batch they
      // already started is there first. Stored annotations merge *underneath* it, because the
      // words on screen are the newer statement of what they meant.
      setItems((prev) => {
        if (prev.length === 0) return stored;
        const mine = new Set(prev.map((a) => a.id));
        return [...stored.filter((a) => !mine.has(a.id)), ...prev];
      });
      setStale((prev) => [...new Set([...unresolved, ...prev])]);
      loadedRef.current = true;
    })();
    return () => {
      cancelled = true;
    };
  }, [root, sid, messageKey]);

  // Persist after every change, and never before the load — a save firing first would write an
  // empty batch over a stored one.
  useEffect(() => {
    if (!loadedRef.current || !keyRef.current) return;
    saveAnnotations(sid, keyRef.current, items);
  }, [items, sid]);

  // Escape leaves. The panel floats over the reply and holds focus while a body is typed, so the
  // keyboard needs the same way out the ✕ gives the pointer.
  useEffect(() => {
    if (!onClose) return;
    const onKey = (event: KeyboardEvent): void => {
      if (event.key !== "Escape") return;
      event.preventDefault();
      onClose();
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [onClose]);

  const addFromSelection = useCallback(
    (range: Range, replaceId?: string) => {
      if (!root) return;
      const anchor = anchorFromRange(root, range);
      if (!anchor) return;
      if (replaceId) {
        setItems((prev) => prev.map((a) => (a.id === replaceId ? { ...a, ...anchor } : a)));
        setStale((prev) => prev.filter((id) => id !== replaceId));
        setActive(replaceId);
        return;
      }
      // Stamped with the moment as well as the count: a stored batch carries `anno-<n>` ids from
      // the session that made it, so counting alone would collide with them and one would be lost.
      const id = `anno-${Date.now().toString(36)}-${++seqRef.current}`;
      // New annotations go last, so the list's order is the order they were made in — the order
      // the sent list numbers them, and the order a shared mark cycles through.
      setItems((prev) => [...prev, { id, body: "", ...anchor }]);
      setActive(id);
    },
    [root],
  );

  const currentRange = useCallback((): Range | null => {
    if (!root) return null;
    const sel = root.ownerDocument?.getSelection?.() ?? null;
    if (!sel || sel.rangeCount === 0 || sel.isCollapsed) return null;
    const range = sel.getRangeAt(0);
    if (!root.contains(range.commonAncestorContainer)) return null;
    return range;
  }, [root]);

  // Selecting inside the reply is the gesture that makes an annotation; nothing else is.
  useEffect(() => {
    if (!root) return;
    const onSelect = (): void => {
      const range = currentRange();
      if (range) addFromSelection(range);
    };
    root.addEventListener("mouseup", onSelect);
    root.addEventListener("keyup", onSelect);
    return () => {
      root.removeEventListener("mouseup", onSelect);
      root.removeEventListener("keyup", onSelect);
    };
  }, [root, addFromSelection, currentRange]);

  // Resolve, split, paint. A pass starts by undoing the previous one, so the marks always describe
  // the current set of annotations and never a superseded one.
  useLayoutEffect(() => {
    if (!root) return;
    const resolved: { id: string; start: number; end: number }[] = [];
    for (const a of items) {
      if (stale.includes(a.id)) continue;
      const range = relocate(root, a);
      if (!range) continue;
      const offsets = rangeToOffsets(root, range);
      if (offsets) resolved.push({ id: a.id, start: offsets.start, end: offsets.end });
    }
    const colorOf = (id: string): string => annoColor(items.findIndex((a) => a.id === id));
    return paintMarks(root, splitSpans(resolved), colorOf, setActive);
  }, [root, items, stale]);

  const sendable = useMemo(() => items.filter((a) => a.body.trim().length > 0), [items]);

  const doSend = (): void => {
    if (!root || sendable.length === 0) return;
    const el = root;
    // The anchor travels whole, with the position it resolves to now: `start` is where the words
    // were picked, and a reply that gained a block above them moves every offset after it, so a
    // stale number would point the reader at a different sentence. The neighbours are cut from the
    // same text those offsets count in, so the record's halves agree and a reply's clock — chrome
    // this mode excludes — cannot leak into them. An anchor the reply no longer holds has nothing
    // to resolve, and its captured record is what goes.
    const plain = plainTextOf(el);
    const anchorOf = (a: Annotation): ComposeItem => {
      let offsets: { start: number; end: number } | null = null;
      if (!stale.includes(a.id)) {
        const range = relocate(el, a);
        offsets = range ? rangeToOffsets(el, range) : null;
      }
      if (!offsets) {
        return {
          body: a.body,
          exact: a.exact,
          prefix: a.prefix,
          suffix: a.suffix,
          start: a.start,
          end: a.end,
        };
      }
      const around = contextOf(plain, offsets.start, offsets.end);
      return {
        body: a.body,
        exact: a.exact,
        prefix: around.prefix,
        suffix: around.suffix,
        start: offsets.start,
        end: offsets.end,
      };
    };
    const composed = composeMessage(sendable.map(anchorOf));
    if (!composed) return;
    onSend(composed);
    setItems([]);
    setStale([]);
    setActive(null);
  };

  const reattach = (id: string): void => {
    const range = currentRange();
    if (range) addFromSelection(range, id);
  };

  return (
    <aside
      className="anno-panel"
      data-testid="anno-panel"
      role="dialog"
      aria-label={t("annotate.title")}
      style={{ left: box.x, top: box.y, width: box.w, height: box.h }}
    >
      <div
        className="anno-panel-head"
        data-testid="anno-head"
        title={t("annotate.move")}
        onMouseDown={(event) => {
          // A press on send or close belongs to that button, not to the drag: otherwise the ✕
          // would move the panel instead of closing it.
          if ((event.target as Element | null)?.closest?.("button")) return;
          beginDrag("move", event);
        }}
        onDoubleClick={(event) => {
          if ((event.target as Element | null)?.closest?.("button")) return;
          setBox(defaultPanelBox(viewport()));
        }}
      >
        <span className="anno-panel-title">{t("annotate.title")}</span>
        <span className="anno-panel-actions">
          <button
            type="button"
            className="anno-send"
            data-testid="anno-send"
            onClick={doSend}
            disabled={sendable.length === 0}
          >
            {t("annotate.send")}
          </button>
          {onClose ? (
            <button
              type="button"
              className="anno-close"
              data-testid="anno-close"
              title={t("annotate.close")}
              aria-label={t("annotate.close")}
              onClick={onClose}
            >
              ✕
            </button>
          ) : null}
        </span>
      </div>
      {/* Everything below the head scrolls, and nothing else does. */}
      <div className="anno-list" data-testid="anno-list">
        {keyError ? (
          <p className="anno-stale" data-testid="anno-key-error">
            {t("annotate.keyUnavailable")}
          </p>
        ) : null}
        {!keyError && items.length === 0 ? (
          <p className="anno-hint" data-testid="anno-hint">
            {t("annotate.hint")}
          </p>
        ) : null}
        {items.map((a, i) => (
          <div
            key={a.id}
            className={`anno-card${a.id === active ? " active" : ""}`}
            data-testid="anno-card"
            data-anno-id={a.id}
            style={{ "--anno-color": annoColor(i) } as CSSProperties}
          >
            <div className="anno-card-head">
              <span className="anno-badge">{i + 1}</span>
              <button
                type="button"
                className="anno-del"
                title={t("annotate.delete")}
                aria-label={t("annotate.delete")}
                onClick={() => setItems((prev) => prev.filter((x) => x.id !== a.id))}
              >
                ✕
              </button>
            </div>
            {stale.includes(a.id) ? (
              <div className="anno-stale" data-testid="anno-stale">
                {t("annotate.stale")}
                <code className="anno-stale-quote">{a.exact}</code>
                <button type="button" className="anno-reattach" onClick={() => reattach(a.id)}>
                  {t("annotate.reattach")}
                </button>
              </div>
            ) : (
              <div className="anno-quote">{a.exact}</div>
            )}
            <textarea
              className="anno-body"
              data-testid="anno-body"
              value={a.body}
              placeholder={t("annotate.placeholder")}
              onChange={(e) => {
                const body = e.target.value;
                setItems((prev) => prev.map((x) => (x.id === a.id ? { ...x, body } : x)));
              }}
            />
          </div>
        ))}
      </div>
      {/* The corner is the only resize surface: the header already means "move", so a second
          meaning anywhere else would make the panel jump on a stray press. */}
      <div
        className="anno-grip"
        data-testid="anno-grip"
        title={t("annotate.resize")}
        onMouseDown={(event) => beginDrag("resize", event)}
      />
    </aside>
  );
}
