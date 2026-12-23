/**
 * DocumentPreview — 右栏编辑器里的文档预览（宿主 2026-12-18）。
 *
 * 按扩展名挑预览器（`previewKindOf`，deepseek-harness documentpreview 的注册表思路）：
 * pdf 走 pdfjs、表格走 SheetJS、.docx 在浏览器里用 docx-preview 排版；其余 Word / PowerPoint
 * （doc / pptx / ppt）由拥有这份文件的那台机器用 LibreOffice 转成 PDF（`loadPdf`），再交给
 * 同一个 PDF 预览 —— 没有转换服务、或那台机器没装 LibreOffice 时把这句话说出来，不假装能打开。
 *
 * 字节由 `loadBytes` 取（daemon 的 `read_file_bytes`，整份文件一帧），不是文本编辑器那种分页读。
 */
import { useEffect, useState } from "react";
import { useI18n } from "../lib/i18n";
import { previewKindOf, type PreviewKind } from "../lib/previewKind";
import { PdfBody } from "./PdfBody";
import { DocxBody } from "./DocxBody";
import { SheetBody, type SheetCellPick } from "./SheetBody";
import { MediaBody, type MediaPick } from "./MediaBody";

export interface DocumentBytes {
  bytes: Uint8Array;
  size: number | null;
}

export type LoadBytes = (path: string, origin?: string | null) => Promise<DocumentBytes | null>;

type State =
  | { status: "loading" }
  | { status: "unavailable" }
  | { status: "office" }
  | { status: "failed"; message: string }
  | { status: "ready"; bytes: Uint8Array };

export function DocumentPreview({
  path,
  kind: givenKind,
  origin = null,
  loadBytes,
  loadPdf,
  annoOn,
  onPickAnno,
  annoMarks,
  onPickMedia,
  mediaMarks,
}: {
  path: string;
  kind?: PreviewKind;
  /** The machine the file lives on: `null` = this one, `remote|<sid>` = another. */
  origin?: string | null;
  loadBytes?: LoadBytes;
  /** Converts a Word / PowerPoint file to PDF on the machine that owns it (host, 2026-12-18). */
  loadPdf?: LoadBytes;
  /** Annotation mode for a spreadsheet: a click on a cell quotes that cell. */
  annoOn?: boolean;
  onPickAnno?: (pick: SheetCellPick) => void;
  annoMarks?: SheetCellPick[];
  /** Annotation mode for a picture or a video: a box on a picture, a moment in a video. */
  onPickMedia?: (pick: MediaPick) => void;
  mediaMarks?: MediaPick[];
}) {
  const { t } = useI18n();
  const kind = givenKind ?? previewKindOf(path);
  const [state, setState] = useState<State>({ status: "loading" });

  useEffect(() => {
    if (kind === "office") {
      // Word / PowerPoint is not parsed in the browser: the owning machine converts it to
      // PDF with LibreOffice, and the same PDF body then renders those bytes. With no
      // converter channel, or no LibreOffice on that machine, the preview says so.
      if (!loadPdf) {
        setState({ status: "office" });
        return;
      }
      let officeCancelled = false;
      setState({ status: "loading" });
      void (async () => {
        try {
          const answer = await loadPdf(path, origin);
          if (officeCancelled) return;
          if (!answer) {
            setState({ status: "office" });
            return;
          }
          setState({ status: "ready", bytes: answer.bytes });
        } catch (error) {
          if (officeCancelled) return;
          const code = (error as { errorCode?: string | null } | null)?.errorCode ?? null;
          if (code === "no_libreoffice") {
            setState({ status: "office" });
            return;
          }
          setState({ status: "failed", message: String((error as Error)?.message ?? error) });
        }
      })();
      return () => {
        officeCancelled = true;
      };
    }
    if (!loadBytes) {
      setState({ status: "unavailable" });
      return;
    }
    let cancelled = false;
    setState({ status: "loading" });
    void (async () => {
      try {
        const answer = await loadBytes(path, origin);
        if (cancelled) return;
        if (!answer) {
          setState({ status: "unavailable" });
          return;
        }
        setState({ status: "ready", bytes: answer.bytes });
      } catch (error) {
        if (cancelled) return;
        setState({ status: "failed", message: String((error as Error)?.message ?? error) });
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [path, kind, origin, loadBytes, loadPdf]);

  if (state.status === "loading") {
    return (
      <p className="editor-note" data-testid="doc-preview-loading">
        {t("editor.previewLoading")}
      </p>
    );
  }
  if (state.status === "unavailable") {
    return (
      <p className="editor-note" data-testid="doc-preview-unavailable">
        {t("editor.previewUnavailable")}
      </p>
    );
  }
  if (state.status === "office") {
    return (
      <p className="editor-note" data-testid="doc-preview-office">
        {t("editor.previewOfficeNeedsConversion")}
      </p>
    );
  }
  if (state.status === "failed") {
    return (
      <p className="editor-note editor-note-error" data-testid="doc-preview-failed">
        {t("editor.previewFailed", { reason: state.message })}
      </p>
    );
  }
  if (kind === "pdf" || kind === "office") {
    return <PdfBody bytes={state.bytes} />;
  }
  if (kind === "image" || kind === "video") {
    return (
      <MediaBody
        path={path}
        kind={kind}
        bytes={state.bytes}
        annoOn={annoOn}
        onPickAnno={onPickMedia}
        annoMarks={mediaMarks}
      />
    );
  }
  if (kind === "word") {
    return <DocxBody bytes={state.bytes} />;
  }
  return (
    <SheetBody
      bytes={state.bytes}
      name={path}
      annoOn={annoOn}
      onPickAnno={onPickAnno}
      annoMarks={annoMarks}
    />
  );
}
