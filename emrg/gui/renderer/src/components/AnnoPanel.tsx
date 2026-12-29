/**
 * The annotation panel both surfaces share (host 2026-12-29).
 *
 * A reply in the transcript and a stretch of a text file are the same job: pick something, say
 * something about it, send the batch as one message. They were two interfaces — the transcript's
 * floating panel and the editor's dock under the file — and the host read the second one as a
 * different feature that also sent the wrong words. So the panel is one component and both
 * surfaces hand it their cards.
 *
 * What it owns: where it sits and how big (dragged by the head, resized from the corner, kept in
 * `storedPanelBox` so the position is the person's and outlives the panel), the numbered and
 * coloured cards, the send button's enabled state, and Escape as the way out. What it does not
 * own: what a card quotes, whether it still points anywhere, and the message a send composes —
 * those are the surface's own facts and stay with it.
 */

import { useEffect, useRef, useState } from "react";
import type { CSSProperties, MouseEvent as ReactMouseEvent, ReactNode } from "react";
import type { TranslateFn } from "../lib/i18n";
import {
  clampBox,
  defaultPanelBox,
  persistPanelBox,
  storedPanelBox,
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

/** One card: what it quotes, what has been written about it, and whether it is the picked one. */
export interface AnnoPanelCard {
  id: string;
  /** The words the note is about — or, when there are none (a box, a moment), its address. */
  quote: string;
  body: string;
  /** The card the last selection belongs to; the list's own order is creation order. */
  active?: boolean;
  /**
   * What stands in for the quote when the anchor no longer resolves. The transcript's reply can
   * be rewritten under a note, and then the card has to say so rather than quote words that are
   * gone; a file's note has no such state, so it leaves this out.
   */
  stale?: ReactNode;
}

export interface AnnoPanelProps {
  t: TranslateFn;
  items: readonly AnnoPanelCard[];
  /** Shown in place of the cards while there are none: how to start a note here. */
  hint: string;
  onBody: (id: string, body: string) => void;
  onDelete: (id: string) => void;
  onSend: () => void;
  /** Dismiss the panel. Absent means the surface has no second way out besides its own switch. */
  onClose?: () => void;
  /** A line above the cards that is not a card — the transcript's "this reply cannot be keyed". */
  notice?: ReactNode;
}

export function AnnoPanel({
  t,
  items,
  hint,
  onBody,
  onDelete,
  onSend,
  onClose,
  notice,
}: AnnoPanelProps) {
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
  // closing and outlives the note it was opened on.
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

  // Escape leaves. The panel floats over what it describes and holds focus while a body is typed,
  // so the keyboard needs the same way out the ✕ gives the pointer.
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

  const sendable = items.some((a) => a.body.trim().length > 0);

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
          {items.length > 0 ? (
            <span className="anno-panel-count" data-testid="anno-count">
              {items.length}
            </span>
          ) : null}
          <button
            type="button"
            className="anno-send"
            data-testid="anno-send"
            onClick={onSend}
            disabled={!sendable}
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
        {notice}
        {!notice && items.length === 0 ? (
          <p className="anno-hint" data-testid="anno-hint">
            {hint}
          </p>
        ) : null}
        {items.map((a, i) => (
          <div
            key={a.id}
            className={`anno-card${a.active ? " active" : ""}`}
            data-testid="anno-card"
            data-anno-id={a.id}
            style={{ "--anno-color": annoColor(i) } as CSSProperties}
          >
            <div className="anno-card-head">
              <span className="anno-badge">{i + 1}</span>
              <button
                type="button"
                className="anno-del"
                data-testid="anno-del"
                title={t("annotate.delete")}
                aria-label={t("annotate.delete")}
                onClick={() => onDelete(a.id)}
              >
                ✕
              </button>
            </div>
            {a.stale ?? <div className="anno-quote">{a.quote}</div>}
            <textarea
              className="anno-body"
              data-testid="anno-body"
              value={a.body}
              placeholder={t("annotate.placeholder")}
              onChange={(e) => onBody(a.id, e.target.value)}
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
