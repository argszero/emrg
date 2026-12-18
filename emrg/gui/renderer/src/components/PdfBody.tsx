/**
 * PdfBody — 用 pdfjs 把一份 PDF 的字节画成一列页面（宿主 2026-12-18）。
 *
 * 字节由调用方给（`DocumentPreview` 从 daemon 的 `read_file_bytes` 取回）；这里只做渲染：
 * pdfjs 与它的 worker 走**动态 import**，所以不打开 PDF 的窗口不为它付启动代价（deepseek
 * 的 documentpreview 也是把 pdf.js 放进一个按需加载的独立 chunk）。
 */
import { useEffect, useRef, useState } from "react";
import { useI18n } from "../lib/i18n";

/** 一次渲染的页数上限：一份几百页的 PDF 不该把预览变成一次全量重排。 */
export const MAX_PDF_PAGES = 50;

export function PdfBody({ bytes }: { bytes: Uint8Array }) {
  const { t } = useI18n();
  const hostRef = useRef<HTMLDivElement | null>(null);
  const [pages, setPages] = useState(0);
  const [failed, setFailed] = useState<string | null>(null);

  useEffect(() => {
    let cancelled = false;
    const host = hostRef.current;
    if (!host) return;
    host.innerHTML = "";
    setFailed(null);
    setPages(0);
    void (async () => {
      try {
        // The legacy build, not the default one: pdfjs v6 calls `Promise.try`, which arrived in
        // Chromium 128 and this app's Electron 31 runs Chromium 126. Both the legacy main module
        // and the legacy worker bundle the core-js polyfill for it (grep `target: 'Promise'`);
        // the default build has none, which is why a PDF preview died before drawing anything.
        const pdfjs = await import("pdfjs-dist/legacy/build/pdf.mjs");
        const worker = await import("pdfjs-dist/legacy/build/pdf.worker.min.mjs?url");
        pdfjs.GlobalWorkerOptions.workerSrc = (worker as { default: string }).default;
        const doc = await pdfjs.getDocument({ data: bytes.slice() }).promise;
        if (cancelled) return;
        const total = Math.min(doc.numPages, MAX_PDF_PAGES);
        setPages(total);
        for (let n = 1; n <= total; n++) {
          if (cancelled) return;
          const page = await doc.getPage(n);
          const viewport = page.getViewport({ scale: 1.5 });
          const canvas = document.createElement("canvas");
          canvas.className = "doc-pdf-page";
          canvas.dataset.page = String(n);
          canvas.width = Math.floor(viewport.width);
          canvas.height = Math.floor(viewport.height);
          host.appendChild(canvas);
          const ctx = canvas.getContext("2d");
          if (!ctx) continue;
          await page.render({ canvas, canvasContext: ctx, viewport }).promise;
        }
      } catch (error) {
        if (!cancelled) setFailed(String((error as Error)?.message ?? error));
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [bytes]);

  if (failed) {
    return (
      <p className="editor-note editor-note-error" data-testid="doc-pdf-failed">
        {t("editor.previewPdfFailed", { reason: failed })}
      </p>
    );
  }
  return (
    <div className="doc-preview" data-testid="doc-pdf" data-pages={pages}>
      <div className="doc-pdf-pages" ref={hostRef} />
    </div>
  );
}
