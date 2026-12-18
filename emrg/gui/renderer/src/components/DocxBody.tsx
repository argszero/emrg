/**
 * DocxBody — 在浏览器里把一份 .docx 排版成 HTML（宿主 2026-12-18）。
 *
 * 这台机器没有 LibreOffice，所以 Word 文档不走「转成 PDF」那条路：docx-preview 直接读
 * OOXML 包，自己排成 HTML。字体和分页与 Word 会有出入，但不依赖任何外部程序，拿到字节就能看。
 *
 * docx-preview 走动态 import，所以不打开 Word 文档的窗口不为它的解析器付启动代价。
 */
import { useEffect, useRef, useState } from "react";
import { useI18n } from "../lib/i18n";

export function DocxBody({ bytes }: { bytes: Uint8Array }) {
  const { t } = useI18n();
  const hostRef = useRef<HTMLDivElement | null>(null);
  const [failed, setFailed] = useState<string | null>(null);

  useEffect(() => {
    let cancelled = false;
    const host = hostRef.current;
    if (!host) return;
    host.innerHTML = "";
    setFailed(null);
    void (async () => {
      try {
        const { renderAsync } = await import("docx-preview");
        if (cancelled) return;
        // A copy of the bytes: JSZip takes the buffer it is handed, and the caller keeps its own.
        const data = bytes.slice();
        const blob = new Blob([data.buffer as ArrayBuffer], {
          type: "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        });
        await renderAsync(blob, host, host, {
          className: "doc-docx-page",
          inWrapper: true,
          breakPages: true,
          renderHeaders: true,
          renderFooters: true,
          renderFootnotes: true,
          renderEndnotes: true,
        });
        if (cancelled) return;
        host.dataset.ready = "1";
      } catch (error) {
        if (!cancelled) setFailed(String((error as Error)?.message ?? error));
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [bytes, t]);

  if (failed) {
    return (
      <p className="editor-note editor-note-error" data-testid="doc-docx-failed">
        {t("editor.previewDocxFailed", { reason: failed })}
      </p>
    );
  }
  return (
    <div className="doc-preview" data-testid="doc-docx">
      <div className="doc-docx-pages" ref={hostRef} />
    </div>
  );
}
