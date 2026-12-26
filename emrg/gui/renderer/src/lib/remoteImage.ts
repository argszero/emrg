/**
 * remoteImage.ts — 远程会话里正在流式到达的图片（宿主 2026-12-26）。
 *
 * 历史那半边已经修了：`emrg:listHistory` 在 main 里过一遍 `remoteImages.localize`，
 * 把那台机器上的图片换成这台机器的副本。实时那半边没有——`message_delta` → `done`
 * 原样到渲染层，`![…](/abs/path.png)` 被归一成 `file:///abs/path.png`（本机没有这个文件），
 * 屏幕上只剩 alt 文字。
 *
 * 这一份只管正文的读与改写（纯函数、零 DOM、零 IPC）：谁去取字节、什么时候取，在
 * `daemonBridge.ts` 与 `main.js` 那两侧。改写的语法与 main 的 `remote-image.js` 同一条
 * （`MD_IMAGE_SRC`、绝对路径判据）——两处必须认同一张图片长什么样。
 */

/** 消息正文里 Markdown 写的图片：`![alt](/abs/path.png)` 或 `![alt](C:\x.png)`。 */
const MD_IMAGE_SRC = /!\[([^\]]*)\]\(\s*([^()\s]+)(\s+"[^"]*")?\s*\)/g;

/** 会话 id 带 `remote|<machine>|<session>` 前缀即远程会话（`emrg/server/relay.py` 同一条）。 */
export function isRemoteSessionId(sid: unknown): boolean {
  return typeof sid === "string" && sid.startsWith("remote|");
}

/** 一条 Markdown 图片 src 是不是那台机器上的绝对路径（根绝对 `/…` 或盘符 `C:\…`）。 */
export function isHostAbsolutePath(p: unknown): boolean {
  return typeof p === "string" && (p.startsWith("/") || /^[a-zA-Z]:[\\/]/.test(p));
}

/** 正文里 Markdown 图片的绝对路径（去重，保持出现顺序）。 */
export function extractImagePaths(text: unknown): string[] {
  if (typeof text !== "string" || !text.includes("![")) return [];
  const out: string[] = [];
  for (const m of text.matchAll(MD_IMAGE_SRC)) {
    if (isHostAbsolutePath(m[2]) && !out.includes(m[2])) out.push(m[2]);
  }
  return out;
}

/**
 * 按主进程答回的映射把正文里的远程路径换成本机副本；不在映射里的（取不回的、本来就在
 * 这台机器上的、http/相对/data:）原样留下——一次网络失败不该把正文改成别的样子。
 */
export function rewriteImagePaths(text: unknown, mapping: Record<string, string>): string {
  if (typeof text !== "string") return "";
  if (!text.includes("![") || !mapping) return text;
  if (Object.keys(mapping).length === 0) return text;
  return text.replace(MD_IMAGE_SRC, (whole, alt, src, title) => {
    const local = Object.prototype.hasOwnProperty.call(mapping, src) ? mapping[src] : "";
    return local ? `![${alt}](${local}${title || ""})` : whole;
  });
}

/** 用户那一行带的图（`images[].path`）：历史与实时同形，路径同样可能是那台机器上的。 */
export function imageAttachmentPaths(images: unknown): string[] {
  if (!Array.isArray(images)) return [];
  const out: string[] = [];
  for (const image of images) {
    const p =
      image && typeof (image as { path?: unknown }).path === "string"
        ? (image as { path: string }).path
        : "";
    if (p && isHostAbsolutePath(p) && !out.includes(p)) out.push(p);
  }
  return out;
}
