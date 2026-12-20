/**
 * MediaBody — 图片与视频的预览，以及它们上面的标注（宿主 2026-12-21）。
 *
 * 字节已经由 `DocumentPreview` 整份取回，这里只把它们变成一条 object URL 交给 `<img>` /
 * `<video controls>`：解码是浏览器自己的事，没有第三方解析器，也不往磁盘写临时文件。这条 URL
 * 自己有一条命——它被撤销之前，整份文件的字节都挂在进程里，所以卸载时必须 revoke。
 *
 * 标注只有两种手势：
 * - 图片上拖一个框：`normalizeRegion` 把像素折成图片自身宽高的百分比（`xywh=percent:l,t,w,h`），
 *   所以窗口缩放、图片在别处显示得更大或更小时，这个框还指同一块；
 * - 视频上按「标这一刻」：记下 `video.currentTime`，标签是 `t=12.3s`。
 *
 * 已经记下的框画在图片上；视频上的时刻不画——在一段画面上画标记会挡住它，时间写在旁边的列表里。
 */
import { useEffect, useMemo, useRef, useState } from "react";
import { useI18n } from "../lib/i18n";
import { normalizeRegion, type RegionRect } from "../lib/annotation";
import { mediaMimeOf } from "../lib/previewKind";
import type { PointerEvent as ReactPointerEvent } from "react";

/** 一个媒体标注指着什么：图片上的框，或视频里的一刻。 */
export interface MediaPick {
  /** 图片上画的框，百分比。 */
  region?: RegionRect;
  /** 视频里记下的那一刻，秒。 */
  at?: number;
}

/** 拖到哪儿了，以这个框自己的像素记。 */
interface DragBox {
  x: number;
  y: number;
  w: number;
  h: number;
}

/** 两个角折成一个左上角为原点的框。 */
function boxOf(a: { x: number; y: number }, b: { x: number; y: number }): DragBox {
  return {
    x: Math.min(a.x, b.x),
    y: Math.min(a.y, b.y),
    w: Math.abs(a.x - b.x),
    h: Math.abs(a.y - b.y),
  };
}

export function MediaBody({
  path,
  kind,
  bytes,
  annoOn,
  onPickAnno,
  annoMarks,
}: {
  path: string;
  kind: "image" | "video";
  bytes: Uint8Array;
  annoOn?: boolean;
  onPickAnno?: (pick: MediaPick) => void;
  annoMarks?: MediaPick[];
}) {
  const { t } = useI18n();
  const mime = mediaMimeOf(path);
  // A copy, not the view: the bytes arrive as a possibly shared buffer, and a Blob takes neither
  // a shared one nor a slice that might still point into a larger array.
  const url = useMemo(() => {
    const copy = new Uint8Array(bytes.byteLength);
    copy.set(bytes);
    return URL.createObjectURL(new Blob([copy], { type: mime }));
  }, [bytes, mime]);
  useEffect(
    () => () => {
      URL.revokeObjectURL(url);
    },
    [url],
  );

  const [drag, setDrag] = useState<DragBox | null>(null);
  const start = useRef<{ x: number; y: number } | null>(null);
  const videoRef = useRef<HTMLVideoElement | null>(null);
  const pickable = annoOn === true && typeof onPickAnno === "function";

  /** 指针在这个框里的位置，用它自己的边界换算。 */
  const local = (e: ReactPointerEvent<HTMLDivElement>): { x: number; y: number } => {
    const box = e.currentTarget.getBoundingClientRect();
    return { x: e.clientX - box.left, y: e.clientY - box.top };
  };

  if (kind === "video") {
    return (
      <div className="doc-preview" data-testid="doc-video">
        <video
          ref={videoRef}
          className="doc-video-el"
          data-testid="doc-video-el"
          src={url}
          controls
        />
        {pickable ? (
          <button
            type="button"
            className="editor-ask-btn"
            data-testid="doc-video-mark"
            onClick={() =>
              onPickAnno?.({ at: Math.round((videoRef.current?.currentTime ?? 0) * 10) / 10 })
            }
          >
            {t("editor.videoMarkMoment")}
          </button>
        ) : null}
      </div>
    );
  }

  return (
    <div className="doc-preview" data-testid="doc-image">
      <div
        className="doc-image-frame"
        data-testid="doc-image-frame"
        data-pickable={pickable ? "true" : undefined}
        onPointerDown={(e) => {
          if (!pickable) return;
          const p = local(e);
          start.current = p;
          setDrag({ x: p.x, y: p.y, w: 0, h: 0 });
        }}
        onPointerMove={(e) => {
          const s = start.current;
          if (!s) return;
          setDrag(boxOf(s, local(e)));
        }}
        onPointerUp={(e) => {
          const s = start.current;
          start.current = null;
          setDrag(null);
          if (!s) return;
          const box = e.currentTarget.getBoundingClientRect();
          const rect = normalizeRegion(boxOf(s, local(e)), { w: box.width, h: box.height });
          if (rect) onPickAnno?.({ region: rect });
        }}
      >
        <img
          className="doc-image-el"
          data-testid="doc-image-el"
          src={url}
          alt={path.split(/[\\/]/).pop() ?? path}
          draggable={false}
        />
        {(annoMarks ?? [])
          .filter((mark) => mark.region)
          .map((mark, i) => (
            <span
              key={i}
              className="doc-image-mark"
              data-testid="doc-image-mark"
              style={{
                left: `${mark.region!.l}%`,
                top: `${mark.region!.t}%`,
                width: `${mark.region!.w}%`,
                height: `${mark.region!.h}%`,
              }}
            />
          ))}
        {drag ? (
          <span
            className="doc-image-mark doc-image-drag"
            data-testid="doc-image-drag"
            style={{
              left: `${drag.x}px`,
              top: `${drag.y}px`,
              width: `${drag.w}px`,
              height: `${drag.h}px`,
            }}
          />
        ) : null}
      </div>
    </div>
  );
}
