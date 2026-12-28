"use strict";
/**
 * remote-image.js — 远程会话里的图片：字节存在会话所在的那台机器上，本机只留一份用来显示的副本。
 *
 * 宿主 2026-12-15 报「打开 remote session 后无法粘贴图片」，GUI 日志里的原始行是：
 *   `mkdir 'C:\Users\Administrator\...\.emrg\sessions\remote|.../images'` → ENOENT
 * `emrg:saveImage` 用会话的 cwd 在本机拼目录，而远程会话的 cwd 是**另一台机器**的路径：
 * 本机既没有这个目录，真正读这张图的也是拥有该会话的 daemon（`_build_user_content` 按路径
 * 打开并检查图片类型）。所以一次粘贴是两步：
 *   1. 字节发给那台 daemon 的 `save_image`，它存进会话的 `images/` 并答回那边的路径；
 *   2. 界面要画的图在本机得有个文件，同一份字节写进本机缓存，渲染层拿到的是这个路径。
 * 记录里写的是那边的路径，界面拿的是本机副本，两者的对应由 `recordPathFor` 一句话说清：
 * `emrg:sendMessage` 用它把界面递回来的路径换回记录该写的那条。
 *
 * 历史消息里的图是同一个形状、相反方向：记录里是那边的路径，显示前用 `read_image` 取回字节
 * 写进缓存，再把 `images[].path` 换成本机副本的路径。
 *
 * 判断住在纯模块里，`main.js` 只接 IPC：它 require electron、不被单测执行。
 */

const crypto = require("node:crypto");
const fs = require("node:fs");
const path = require("node:path");

/**
 * 消息正文里 Markdown 写的图片：`![alt](/abs/path.png)` 或 `![alt](C:\x.png)`。
 * 宿主 2026-12-17：远程会话的答复里，agent 画的图是用这条语法嵌进正文的；那条路径在
 * 它自己的机器上，渲染层照 `/abs → file:///abs` 一改就成了一张本机没有的破图。
 */
const MD_IMAGE_SRC = /!\[([^\]]*)\]\(\s*([^()\s]+)(\s+"[^"]*")?\s*\)/g;

/** 一条 Markdown 图片 src 是不是那台机器上的绝对路径（根绝对 `/…` 或盘符 `C:\…`）。 */
function isAbsoluteHostPath(p) {
  return typeof p === "string" && (p.startsWith("/") || /^[a-zA-Z]:[\\/]/.test(p));
}

/** 会话 id 带 `remote|<machine>|<session>` 前缀即远程会话（`emrg/server/relay.py` 同一条）。 */
const REMOTE_PREFIX = "remote|";

function isRemoteSessionId(sessionId) {
  return typeof sessionId === "string" && sessionId.startsWith(REMOTE_PREFIX);
}

/** 远程路径可能是另一平台的写法（Windows 反斜杠），只取最后一段的后缀。 */
function extensionFor(remotePath) {
  const base = String(remotePath).split(/[\\/]/).pop() || "";
  const m = /\.([A-Za-z0-9]{1,8})$/.exec(base);
  const ext = m ? m[1].toLowerCase() : "png";
  return ["png", "jpg", "jpeg", "gif", "webp", "bmp", "svg"].includes(ext) ? ext : "png";
}

/** 一条远程路径在本机缓存里的位置：路径定名，同一张图只有一个副本。 */
function cachedPathFor(cacheRoot, remotePath) {
  const hash = crypto.createHash("sha256").update(String(remotePath)).digest("hex").slice(0, 16);
  return path.join(cacheRoot, `${hash}.${extensionFor(remotePath)}`);
}

/** 一个上传分片的大小（base64 之前）。三字节对齐，切片再编码不会互相影响。 */
const UPLOAD_CHUNK_BYTES = 3 * 1024 * 1024;

/**
 * 把一份字节发到会话所在的那台机器，落在它自己会话目录的 `files/` 下。
 *
 * 宿主 2026-12-16：远程会话里拖进来的文件被存成了**本机**的
 * `<cwd>/.emrg/sessions/remote|…/files/…`，而跑这一轮对话的 daemon 在另一台机器上，
 * 它读这个路径只得到 `No such file or directory`。所以字节走隧道交给那台 daemon 的
 * `save_attachment`，记录里写它答回的路径。
 *
 * 为什么要分片：两台机器之间的每一段 socket（本机 daemon 的 16MB 帧上限、服务端 relay、
 * 对端 daemon）都按帧设了上限，把一个大文件塞进一帧就等于给它定了一个随 socket 配置浮动
 * 的上限。`chunk` 之后只有分片大小这一个数。
 */
async function saveAttachment({ sessionId, data, name, sendCommand, chunkBytes = UPLOAD_CHUNK_BYTES }) {
  const uploadId = crypto.randomUUID();
  const total = Math.max(1, Math.ceil(data.length / chunkBytes));
  let answer = null;
  for (let i = 0; i < total; i++) {
    const chunk = data.subarray(i * chunkBytes, (i + 1) * chunkBytes);
    const frame = await sendCommand("save_attachment", {
      session_id: sessionId,
      upload_id: uploadId,
      name: name || "file",
      chunk: chunk.toString("base64"),
      last: i === total - 1,
    });
    if (!frame || frame.error) {
      throw new Error((frame && frame.error) || "remote session refused the attachment");
    }
    if (i === total - 1) answer = frame;
  }
  if (!answer || typeof answer.path !== "string" || !answer.path) {
    throw new Error("remote session answered no attachment path");
  }
  return { path: answer.path, bytes: data.length };
}

/**
 * 一台 GUI 进程里的两个方向。
 *
 * @param {{cacheRoot: string, exists?: (p: string) => boolean, logger?: {warn: Function}}} opts
 */
function createRemoteImages({ cacheRoot, exists = fs.existsSync, logger = console }) {
  // 本机副本 → 记录里那条路径。只活在这一次运行里：界面上的待发图片、历史里换过的路径，
  // 都是同一个进程里的东西，GUI 一重启两份都没了。
  const recordPathByLocal = new Map();

  function mark(local, remotePath) {
    recordPathByLocal.set(local, remotePath);
    return local;
  }

  function writeCache(local, base64) {
    fs.mkdirSync(path.dirname(local), { recursive: true });
    fs.writeFileSync(local, Buffer.from(base64, "base64"));
    return local;
  }

  async function fetchInto(local, { sessionId, remotePath, sendCommand }) {
    const frame = await sendCommand("read_image", { session_id: sessionId, path: remotePath });
    if (!frame || typeof frame.data !== "string" || !frame.data) {
      throw new Error((frame && frame.error) || "remote session returned no image data");
    }
    writeCache(local, frame.data);
  }

  /**
   * 把粘贴的图片存进会话所在的那台机器，返回本机可显示的那份副本的路径。
   *
   * @returns {Promise<{path: string, mime: string, id: string|undefined}>}
   */
  async function save({ sessionId, data, label, mime, sendCommand }) {
    const frame = await sendCommand("save_image", { session_id: sessionId, data, label, mime });
    if (!frame || typeof frame.path !== "string" || !frame.path) {
      throw new Error((frame && frame.error) || "remote session returned no image path");
    }
    const local = cachedPathFor(cacheRoot, frame.path);
    // 那台机器存下的就是这份字节，客户端手里本来就有——不必再取一趟。
    if (!exists(local)) writeCache(local, data);
    mark(local, frame.path);
    // id = 那台机器上文件名的 stem：占位符带上它，正文里那句 `[📷 …]` 才指得回那台
    // 机器 `images/` 下的那份文件（宿主 2026-12-28T16:36）。
    const base = String(frame.path).split(/[\\/]/).pop() || "";
    const id = base.replace(/\.[A-Za-z0-9]{1,8}$/, "");
    return {
      path: local,
      mime: typeof frame.mime === "string" && frame.mime ? frame.mime : mime,
      id: id || undefined,
    };
  }

  /** 本机缓存里的那份副本（上一次已经取回来的路径）——不必再去那台机器问一次。 */
  function isCachedPath(p) {
    return typeof p === "string" && path.resolve(p).startsWith(path.resolve(cacheRoot) + path.sep);
  }

  /** 同一张图只取一次；取不回来的记一行告警，返回 false。 */
  function ensureFor(sessionId, sendCommand, attempts) {
    return (remotePath) => {
      const local = cachedPathFor(cacheRoot, remotePath);
      if (exists(local)) {
        mark(local, remotePath);
        return Promise.resolve(true);
      }
      let attempt = attempts.get(remotePath);
      if (!attempt) {
        attempt = fetchInto(local, { sessionId, remotePath, sendCommand }).then(
          () => {
            mark(local, remotePath);
            return true;
          },
          (e) => {
            logger.warn(`[gui:remoteImage] ${remotePath}: ${e && e.message ? e.message : e}`);
            return false;
          },
        );
        attempts.set(remotePath, attempt);
      }
      return attempt;
    };
  }

  /**
   * 一批远程路径 → 本机副本路径（取不回的那条不出现在答案里）。
   *
   * 宿主 2026-12-26：历史走 `localize`，而正在流式输出的答复不经过 `listHistory` —— 那条
   * 答复收尾时渲染层把正文里的绝对路径递过来，取回字节这件事与历史是同一件，所以只有这一处。
   * 返回值是普通对象，因为它要原样过 IPC。
   *
   * @returns {Promise<Record<string, string>>} 远程路径 → 本机副本路径
   */
  async function localizePaths({ sessionId, paths, sendCommand }) {
    const copied = {};
    if (!isRemoteSessionId(sessionId) || !Array.isArray(paths)) return copied;
    const attempts = new Map(); // remotePath → Promise<boolean>
    const ensure = ensureFor(sessionId, sendCommand, attempts);
    const wanted = [...new Set(paths.filter((p) => isAbsoluteHostPath(p) && !isCachedPath(p)))];
    await Promise.all(
      wanted.map(async (p) => {
        if (await ensure(p)) copied[p] = cachedPathFor(cacheRoot, p);
      }),
    );
    return copied;
  }

  /**
   * 历史消息里的图片：记录里是那台机器的路径，换成这台机器能打开的那份副本。
   * 取不回来的那条原样留下（渲染层画不出来，但记录的形状不因一次网络失败而变）。
   */
  async function localize({ sessionId, messages, sendCommand }) {
    if (!isRemoteSessionId(sessionId) || !Array.isArray(messages)) return messages;
    // 一页历史里同一张图可能被几条消息引用，一次要取的也可能有十几张：同一条路径只取一次，
    // 各条一起发出去——慢的只是网络，逐张排队的等待没有道理。返回顺序与消息原样一致。
    const wanted = [];
    for (const message of messages) {
      if (!message || typeof message !== "object") continue;
      if (Array.isArray(message.images)) {
        for (const image of message.images) {
          if (image && typeof image.path === "string") wanted.push(image.path);
        }
      }
      // 正文里嵌的图（宿主 2026-12-17）：agent 画完一张图会用 `![…](/…/tmp/out.png)` 嵌进
      // 答复，那条路径在那台机器上。取回字节写进本机缓存，src 换成副本路径；取不回的、
      // 不是绝对路径的（相对、http、data:）原样留下。
      if (typeof message.content === "string" && message.content.includes("![")) {
        for (const m of message.content.matchAll(MD_IMAGE_SRC)) {
          if (isAbsoluteHostPath(m[2])) wanted.push(m[2]);
        }
      }
    }
    const copied = await localizePaths({ sessionId, paths: wanted, sendCommand });
    const localFor = (p) => (Object.prototype.hasOwnProperty.call(copied, p) ? copied[p] : "");
    if (Object.keys(copied).length === 0) return messages;

    return messages.map((message) => {
      if (!message || typeof message !== "object") return message;
      const images = Array.isArray(message.images) ? message.images : null;
      let imagesChanged = false;
      const nextImages = images
        ? images.map((image) => {
            const remotePath = image && typeof image.path === "string" ? image.path : "";
            const local = remotePath ? localFor(remotePath) : "";
            if (!local) return image;
            imagesChanged = true;
            return { ...image, path: local };
          })
        : images;
      const content =
        typeof message.content === "string" && message.content.includes("![")
          ? message.content.replace(MD_IMAGE_SRC, (whole, alt, src, title) => {
              const local = localFor(src);
              return local ? `![${alt}](${local}${title || ""})` : whole;
            })
          : message.content;
      if (content === message.content && !imagesChanged) return message;
      return { ...message, ...(images ? { images: nextImages } : {}), content };
    });
  }

  /** 界面递回来的路径 → 记录该写的那条。本地会话、或没见过的路径：原样。 */
  function recordPathFor(p) {
    return recordPathByLocal.get(p) || p;
  }

  return { save, localize, localizePaths, recordPathFor };
}

module.exports = {
  REMOTE_PREFIX,
  UPLOAD_CHUNK_BYTES,
  isRemoteSessionId,
  extensionFor,
  cachedPathFor,
  createRemoteImages,
  saveAttachment,
};
