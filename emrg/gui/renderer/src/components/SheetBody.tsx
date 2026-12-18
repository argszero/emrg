/**
 * SheetBody — 把一份表格的字节解析成只读表格（宿主 2026-12-18）。
 *
 * xlsx / xls / csv / tsv 交给 SheetJS 解析（动态 import，不打开表格不为它付启动代价），
 * 每张工作表一个标签页，格子按文本渲染。解析有上限：单元格总数超了就拒绝，而不是把
 * 几万个格子塞进 DOM。
 *
 * 列头写着 A、B、C……，行首写着行号，表头与行号在滚动时留在原处：单元格的坐标和批注里
 * 写的坐标得是同一套说法。批注模式打开后点一格就是引用那一格（`Sheet1!B3`）。
 */
import { useEffect, useMemo, useRef, useState } from "react";
import { useI18n } from "../lib/i18n";

/** 一次解析的单元格上限（与 deepseek-harness 的 excel.maxCells 同一个想法：先拒绝，再解析）。 */
export const MAX_SHEET_CELLS = 250_000;
/** 渲染的行数上限：一份十万行的表不该让预览卡死。 */
export const MAX_SHEET_ROWS = 5000;

type Parsed = { name: string; rows: string[][] }[];

/** 被批注点到的一格：哪张表、哪个坐标（A1 写法）、格子里写着什么。 */
export interface SheetCellPick {
  sheet: string;
  ref: string;
  text: string;
}

/** 列号（从 0 起）写成表格里的字母：0 → A，26 → AA。 */
export function columnName(index: number): string {
  let n = index;
  let out = "";
  while (n >= 0) {
    out = String.fromCharCode(65 + (n % 26)) + out;
    n = Math.floor(n / 26) - 1;
  }
  return out;
}

export function SheetBody({
  bytes,
  name,
  annoOn = false,
  onPickAnno,
  annoMarks,
}: {
  bytes: Uint8Array;
  name?: string;
  /** 批注模式：点一格引用那一格；关着的时候表格只是表格。 */
  annoOn?: boolean;
  onPickAnno?: (pick: SheetCellPick) => void;
  /** 已经记下、还没发出去的批注，在表上标出对应的格子。 */
  annoMarks?: SheetCellPick[];
}) {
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
            // 空行留着：坐标是从这张表的第一行数起的，跳掉一行,后面每一格的坐标都会说错。
            blankrows: true,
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

  /** 这张表上已经记下的批注格，按 A1 坐标索引。 */
  const marked = useMemo(() => {
    const set = new Set<string>();
    const currentName = sheets[active]?.name;
    for (const mark of annoMarks ?? []) {
      if (mark.sheet === currentName) set.add(mark.ref);
    }
    return set;
  }, [annoMarks, sheets, active]);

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
  const pickable = annoOn && typeof onPickAnno === "function";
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
          <thead>
            <tr>
              <th className="doc-sheet-corner" />
              {Array.from({ length: cols }, (_, c) => (
                <th key={c} className="doc-sheet-colhead">
                  {columnName(c)}
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {(current?.rows ?? []).map((row, r) => (
              <tr key={r}>
                <th className="doc-sheet-rownum">{r + 1}</th>
                {Array.from({ length: cols }, (_, c) => {
                  const value = row[c] ?? "";
                  const ref = `${columnName(c)}${r + 1}`;
                  const classes = ["doc-sheet-cell"];
                  if (marked.has(ref)) classes.push("doc-sheet-mark");
                  if (pickable && value.trim() !== "") classes.push("doc-sheet-pickable");
                  return (
                    <td
                      key={c}
                      className={classes.join(" ")}
                      data-cell={ref}
                      onClick={() => {
                        if (!pickable || value.trim() === "") return;
                        onPickAnno?.({ sheet: current?.name ?? "", ref, text: value });
                      }}
                    >
                      {value}
                    </td>
                  );
                })}
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </div>
  );
}
