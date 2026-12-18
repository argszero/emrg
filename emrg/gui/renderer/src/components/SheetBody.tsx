/**
 * SheetBody — 把一份表格的字节解析成只读表格（宿主 2026-12-18）。
 *
 * xlsx / xls / csv / tsv 交给 SheetJS 解析（动态 import，不打开表格不为它付启动代价），
 * 每张工作表一个标签页，格子按文本渲染。解析有上限：单元格总数超了就拒绝，而不是把
 * 几万个格子塞进 DOM。
 */
import { useEffect, useMemo, useRef, useState } from "react";
import { useI18n } from "../lib/i18n";

/** 一次解析的单元格上限（与 deepseek-harness 的 excel.maxCells 同一个想法：先拒绝，再解析）。 */
export const MAX_SHEET_CELLS = 250_000;
/** 渲染的行数上限：一份十万行的表不该让预览卡死。 */
export const MAX_SHEET_ROWS = 5000;

type Parsed = { name: string; rows: string[][] }[];

export function SheetBody({ bytes, name }: { bytes: Uint8Array; name?: string }) {
  const { t } = useI18n();
  const [sheets, setSheets] = useState<Parsed>([]);
  const [active, setActive] = useState(0);
  const [failed, setFailed] = useState<string | null>(null);
  const truncatedRef = useRef(false);

  useEffect(() => {
    let cancelled = false;
    setFailed(null);
    setSheets([]);
    truncatedRef.current = false;
    void (async () => {
      try {
        const XLSX = await import("xlsx");
        const book = XLSX.read(bytes, { type: "array", cellDates: false, raw: true });
        if (cancelled) return;
        const parsed: Parsed = [];
        let cells = 0;
        for (const sheetName of book.SheetNames) {
          const sheet = book.Sheets[sheetName];
          const matrix = XLSX.utils.sheet_to_json<string[]>(sheet, {
            header: 1,
            raw: false,
            defval: "",
            blankrows: false,
          }) as unknown[][];
          cells += matrix.reduce((n, row) => n + row.length, 0);
          if (cells > MAX_SHEET_CELLS) {
            setFailed(t("editor.previewSheetTooManyCells", { max: MAX_SHEET_CELLS }));
            return;
          }
          const rows = matrix
            .slice(0, MAX_SHEET_ROWS)
            .map((row) => row.map((cell) => (cell === null || cell === undefined ? "" : String(cell))));
          if (matrix.length > MAX_SHEET_ROWS) truncatedRef.current = true;
          parsed.push({ name: sheetName, rows });
        }
        setSheets(parsed);
        setActive(0);
      } catch (error) {
        if (!cancelled) setFailed(String((error as Error)?.message ?? error));
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [bytes, name, t]);

  const cols = useMemo(() => {
    const rows = sheets[active]?.rows ?? [];
    return rows.reduce((n, row) => Math.max(n, row.length), 0);
  }, [sheets, active]);

  if (failed) {
    return (
      <p className="editor-note editor-note-error" data-testid="doc-sheet-failed">
        {t("editor.previewSheetFailed", { reason: failed })}
      </p>
    );
  }
  const current = sheets[active];
  if (sheets.length === 0) {
    return (
      <p className="editor-note" data-testid="doc-sheet-loading">
        {t("editor.previewLoading")}
      </p>
    );
  }
  return (
    <div className="doc-preview" data-testid="doc-sheet">
      {sheets.length > 1 ? (
        <div className="doc-sheet-tabs" data-testid="doc-sheet-tabs">
          {sheets.map((s, i) => (
            <button
              key={s.name}
              type="button"
              className={i === active ? "doc-sheet-tab active" : "doc-sheet-tab"}
              data-testid="doc-sheet-tab"
              onClick={() => setActive(i)}
            >
              {s.name}
            </button>
          ))}
        </div>
      ) : null}
      <div className="doc-sheet-body">
        <table className="doc-sheet-table" data-testid="doc-sheet-table">
          <tbody>
            {(current?.rows ?? []).map((row, r) => (
              <tr key={r}>
                {Array.from({ length: cols }, (_, c) => (
                  <td key={c}>{row[c] ?? ""}</td>
                ))}
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </div>
  );
}
