/**
 * DocumentPreview — 右栏编辑器里的文档预览（宿主 2026-12-18）。
 *
 * 按扩展名挑预览器（`previewKindOf`，deepseek-harness documentpreview 的注册表思路）：
 * pdf 走 pdfjs、表格走 SheetJS，Word / PowerPoint 要由拥有这份文件的那台机器用 LibreOffice
 * 转成 PDF 才看得了 —— 没有转换服务时把这句话说出来，不假装能打开。
 *
 * 字节由 `loadBytes` 取（daemon 的 `read_file_bytes`，整份文件一帧），不是文本编辑器那种分页读。
 */
import { useEffect, useState } from "react";
import { useI18n } from "../lib/i18n";
import { previewKindOf, type PreviewKind } from "../lib/previewKind";
import { PdfBody } from "./PdfBody";
import { SheetBody } from "./SheetBody";

export interface DocumentBytes {
  bytes: Uint8Array;
  size: number | null;
}

export type LoadBytes = (path: string) => Promise<DocumentBytes | null>;

type State =
  | { status: "loading" }
  | { status: "unavailable" }
  | { status: "office" }
  | { status: "failed"; message: string }
  | { status: "ready"; bytes: Uint8Array };

export function DocumentPreview({
  path,
  kind: givenKind,
  loadBytes,
}: {
  path: string;
  kind?: PreviewKind;
  loadBytes?: LoadBytes;
}) {
  const { t } = useI18n();
  const kind = givenKind ?? previewKindOf(path);
  const [state, setState] = useState<State>({ status: "loading" });

  useEffect(() => {
    if (kind === "office") {
      // Word / PowerPoint is not parsed in the browser: the owning machine converts it to
      // PDF with LibreOffice first, and that conversion service is not wired here yet.
      setState({ status: "office" });
      return;
    }
    if (!loadBytes) {
      setState({ status: "unavailable" });
      return;
    }
    let cancelled = false;
    setState({ status: "loading" });
    void (async () => {
      try {
        const answer = await loadBytes(path);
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
  }, [path, kind, loadBytes]);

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
  if (kind === "pdf") {
    return <PdfBody bytes={state.bytes} />;
  }
  return <SheetBody bytes={state.bytes} name={path} />;
}
