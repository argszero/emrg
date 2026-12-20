/**
 * previewKind.ts — 一份文件该由哪个预览器打开（宿主 2026-12-18）。
 *
 * 判据只有文件名里的扩展名，**不先读一个字节**（deepseek-harness 的 documentpreview 就是这个
 * 路子：每个预览器声明自己认得哪些后缀，注册表按扩展名挑一个，文件的内容由那个预览器自己去读）。
 * 判不出来就是文本——现有编辑器管它。
 *
 * 七类：
 * - `pdf`    — 浏览器里用 PDF 渲染器显示；
 * - `sheet`  — 表格（xlsx / xls / csv / tsv），浏览器里解析成只读表格；
 * - `word`   — .docx，浏览器里用 docx-preview 排版成 HTML，不需要转换服务；
 * - `office` — 其余 Word / PowerPoint（doc / pptx / ppt），要用拥有它的那台机器上的
 *              LibreOffice 转成 PDF 才看得了；
 * - `image`  — 图片（png / jpg / jpeg / gif / webp / bmp / ico / avif），字节交给 `<img>`；
 * - `video`  — 视频（mp4 / webm / mov / m4v / ogv / mkv），字节交给 `<video controls>`；
 * - `text`   — 其余一切，走现有的文本编辑器。
 *
 * svg 不在图片里：它是文字，要改它就得让编辑器打开它。
 */
export type PreviewKind = "pdf" | "sheet" | "word" | "office" | "image" | "video" | "text";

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
  png: "image",
  jpg: "image",
  jpeg: "image",
  gif: "image",
  webp: "image",
  bmp: "image",
  ico: "image",
  avif: "image",
  mp4: "video",
  webm: "video",
  mov: "video",
  m4v: "video",
  ogv: "video",
  mkv: "video",
};

/**
 * 图片与视频的 MIME：`<img>` 和 `<video>` 拿到一串没有类型声明的字节时不会去猜，所以这一层必须
 * 自己说出来。扩展名不认识就回答空字节流——浏览器说它放不了，比按错类型解码要好。
 */
const MEDIA_MIME: Readonly<Record<string, string>> = {
  png: "image/png",
  jpg: "image/jpeg",
  jpeg: "image/jpeg",
  gif: "image/gif",
  webp: "image/webp",
  bmp: "image/bmp",
  ico: "image/x-icon",
  avif: "image/avif",
  mp4: "video/mp4",
  webm: "video/webm",
  mov: "video/quicktime",
  m4v: "video/x-m4v",
  ogv: "video/ogg",
  mkv: "video/x-matroska",
};

/** 一份媒体文件的 MIME，按扩展名；认不出来回答 `application/octet-stream`。 */
export function mediaMimeOf(path: string): string {
  return MEDIA_MIME[extensionOf(path)] ?? "application/octet-stream";
}

/** 一份文件的预览类型。 */
export function previewKindOf(path: string): PreviewKind {
  return BY_EXTENSION[extensionOf(path)] ?? "text";
}

/** 是不是要走「整份字节」那条读取通道（文本编辑器之外的预览器都走它）。 */
export function needsBytes(kind: PreviewKind): boolean {
  return kind !== "text";
}
