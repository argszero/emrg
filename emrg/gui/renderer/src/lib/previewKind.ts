/**
 * previewKind.ts — 一份文件该由哪个预览器打开（宿主 2026-12-18）。
 *
 * 判据只有文件名里的扩展名，**不先读一个字节**（deepseek-harness 的 documentpreview 就是这个
 * 路子：每个预览器声明自己认得哪些后缀，注册表按扩展名挑一个，文件的内容由那个预览器自己去读）。
 * 判不出来就是文本——现有编辑器管它。
 *
 * 五类：
 * - `pdf`    — 浏览器里用 PDF 渲染器显示；
 * - `sheet`  — 表格（xlsx / xls / csv / tsv），浏览器里解析成只读表格；
 * - `word`   — .docx，浏览器里用 docx-preview 排版成 HTML，不需要转换服务；
 * - `office` — 其余 Word / PowerPoint（doc / pptx / ppt），要用拥有它的那台机器上的
 *              LibreOffice 转成 PDF 才看得了；
 * - `text`   — 其余一切，走现有的文本编辑器。
 */
export type PreviewKind = "pdf" | "sheet" | "word" | "office" | "text";

/** 扩展名（小写、不带点），没有扩展名回答空串。 */
export function extensionOf(path: string): string {
  const name = String(path || "").split(/[\\/]/).pop() || "";
  const dot = name.lastIndexOf(".");
  if (dot <= 0 || dot === name.length - 1) return "";
  return name.slice(dot + 1).toLowerCase();
}

/** 扩展名 → 预览器。`text` 不在这里：它是「谁都不认」的那个答案。 */
const BY_EXTENSION: Readonly<Record<string, Exclude<PreviewKind, "text">>> = {
  pdf: "pdf",
  xlsx: "sheet",
  xls: "sheet",
  csv: "sheet",
  tsv: "sheet",
  docx: "word",
  doc: "office",
  pptx: "office",
  ppt: "office",
};

/** 一份文件的预览类型。 */
export function previewKindOf(path: string): PreviewKind {
  return BY_EXTENSION[extensionOf(path)] ?? "text";
}

/** 是不是要走「整份字节」那条读取通道（文本编辑器之外的预览器都走它）。 */
export function needsBytes(kind: PreviewKind): boolean {
  return kind !== "text";
}
