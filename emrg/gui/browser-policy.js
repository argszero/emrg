"use strict";
/**
 * browser-policy.js — the embedded browser's decisions, as pure functions.
 *
 * The GUI has one hardened view — `nav-policy.js`, where an external URL is handed to the
 * system browser because a remote page inside the privileged window would inherit the whole
 * `window.emrg` bridge — and this browser, which exists to do the opposite: draw a remote
 * page inside the app. Two things keep the second from being a hole in the first:
 *
 *  - it is a **different** `WebContentsView`, built with `sandbox: true` and
 *    `contextIsolation: true`, and the one preload it carries mounts nothing in a network page
 *    (`annotationAllowed`), so nothing it loads can reach the bridge;
 *  - every policy below is installed on the browser's **own partition**, never on the
 *    default session. `setPermissionRequestHandler`, `will-download`,
 *    `setCertificateVerifyProc` and `clearStorageData` hang off a `Session`, so a handler
 *    installed on the default session would also govern the app's own renderer: one granted
 *    camera permission would be granted to the UI, and one cleared browser store would take
 *    the column widths and the language with it.
 *
 * `main.js` is `node --check`ed and statically guarded, never executed by a test. So the
 * decisions live here, where a test can reach them, and `test/browser-wiring.test.js` pins
 * that `main.js` installs these and invents none of its own.
 */

/**
 * The browser's own partition.
 *
 * The `persist:` prefix is what makes it durable: Electron stores a persisted partition
 * under the app's userData as `Partitions/<name>/`, so this one is
 * `Partitions/emrg-browser/` — one directory, nameable, inspectable, deletable on its own,
 * and untouched by anything the app's own session writes.
 */
const BROWSER_PARTITION = "persist:emrg-browser";

/**
 * The schemes a page may navigate to, in the main frame or through a new window.
 *
 * `file:` is here because browser mode is entered from a local `.html` tab and starts on
 * that file. `about:` is here because a page opens `about:blank` before it writes into it;
 * refusing that breaks pages that build a document in a frame.
 */
/** 远程机器上的文件所用的方案名（见下面 `remoteUrlOf`）。 */
const REMOTE_SCHEME = "emrg-remote";

const NAV_SCHEMES = ["http:", "https:", "file:", "about:", `${REMOTE_SCHEME}:`];

/**
 * 远程机器上那些文件的地址（宿主 2026-12-26）。
 *
 * 另一个 tab 里的页面在另一台机器的盘上，`file:` 指不过去，而页面里的 css/js 写的是相对地址。
 * 所以给它们一个自己的 scheme：主进程按地址里带的那条连接的会话键，向那台机器的 daemon 取字节
 * 回来（和 VS Code 的 vscode-remote 同形）。地址长这样：
 *
 *   emrg-remote://s/<会话键的转义>/<绝对路径>
 *
 * 会话键放路径第一段 —— 地址的主机名会被 Chromium 小写化，键里有大写和 `|`，放主机位就变了。
 * 路径里的 `#`、`?`、`%` 都转义成数据：它们是文件名的一部分，不是 URL 的分隔符。
 */
/** 远程地址固定用的主机名：一个占位，真正哪台机器由路径第一段的会话键说。 */
const REMOTE_HOST = "s";

/** 一条远程地址，或 `null` 当给的东西不是它说的那种。 */
function remoteUrlOf(sid, absPath) {
  if (typeof sid !== "string" || sid.length === 0) return null;
  if (typeof absPath !== "string" || absPath.length === 0) return null;
  let text = absPath;
  if (/^[A-Za-z]:[\\/]/.test(text)) {
    // Windows 的盘符路径：`\\` 是分隔符，正斜杠在那边也认，前导 `/` 让地址有绝对路径的形状。
    text = `/${text.replace(/\\/g, "/")}`;
  } else if (!text.startsWith("/")) {
    return null;
  }
  return `${REMOTE_SCHEME}://${REMOTE_HOST}/${encodeURIComponent(sid)}${escapePath(text)}`;
}

/** 远程地址读回 `{ sid, path }`，不是远程地址就答 `null`。 */
function parseRemoteUrl(url) {
  if (typeof url !== "string") return null;
  const prefix = `${REMOTE_SCHEME}://`;
  if (url.slice(0, prefix.length).toLowerCase() !== prefix) return null;
  // 查询串和片段是地址的语法，不是文件名的一部分：远程页里 `style.css?v=1` 这样的相对地址解析
  // 过来会把 `?v=1` 一并带进地址，不切掉就会拿它当文件名，文件读不到，扩展名也认不出。
  // 文件名里真的 `?`、`#` 在 `remoteUrlOf` 那边已经转义成 `%3F`、`%23`，所以这里先切再解码。
  const full = url.slice(prefix.length);
  const syntaxAt = full.search(/[?#]/);
  const rest = syntaxAt < 0 ? full : full.slice(0, syntaxAt);
  const slash = rest.indexOf("/");
  if (slash < 0) return null;
  if (rest.slice(0, slash) !== REMOTE_HOST) return null;
  const tail = rest.slice(slash + 1);
  const cut = tail.indexOf("/");
  const sidText = cut < 0 ? tail : tail.slice(0, cut);
  const pathText = cut < 0 ? "" : tail.slice(cut);
  let sid;
  let filePath;
  try {
    sid = decodeURIComponent(sidText);
    filePath = decodeURIComponent(pathText);
  } catch {
    return null;
  }
  if (sid.length === 0 || filePath.length === 0) return null;
  // 盘符路径是 `/C:/…` 的形状，那头要的是 `C:/…`。
  if (/^\/[A-Za-z]:/.test(filePath)) filePath = filePath.slice(1);
  return { sid, path: filePath };
}

/** 按扩展名给一份文件定内容类型：远程取回来的字节要带对类型，css/js 才会被执行。 */
const MIME_BY_EXTENSION = {
  html: "text/html; charset=utf-8",
  htm: "text/html; charset=utf-8",
  css: "text/css; charset=utf-8",
  js: "text/javascript; charset=utf-8",
  mjs: "text/javascript; charset=utf-8",
  json: "application/json; charset=utf-8",
  map: "application/json; charset=utf-8",
  svg: "image/svg+xml",
  png: "image/png",
  jpg: "image/jpeg",
  jpeg: "image/jpeg",
  gif: "image/gif",
  webp: "image/webp",
  avif: "image/avif",
  ico: "image/x-icon",
  woff: "font/woff",
  woff2: "font/woff2",
  ttf: "font/ttf",
  otf: "font/otf",
  wasm: "application/wasm",
  mp4: "video/mp4",
  webm: "video/webm",
  mp3: "audio/mpeg",
  wav: "audio/wav",
  txt: "text/plain; charset=utf-8",
  xml: "application/xml; charset=utf-8",
};

function mimeTypeFor(filePath) {
  if (typeof filePath !== "string") return "application/octet-stream";
  const match = /\.([A-Za-z0-9]+)$/.exec(filePath);
  const ext = match ? match[1].toLowerCase() : "";
  return MIME_BY_EXTENSION[ext] || "application/octet-stream";
}

/** Hosts that mean "this machine", which is served over http rather than https. */
const LOCAL_HOSTS = ["localhost", "127.0.0.1", "[::1]", "0.0.0.0"];

/** The scheme of a URL, or `null` when the text is not one. */
function schemeOf(url) {
  try {
    return new URL(url).protocol;
  } catch {
    return null;
  }
}

/**
 * Whether the annotation layer belongs in the page at this address: only a local `file:` page.
 *
 * The layer draws a floating panel inside the page — the app's own window is composited *under*
 * a `WebContentsView`, so inside the document is the only place a panel can hang over a page.
 * That is a favour to the host reading a page they are editing, and it stops at `file:`. A
 * network page is somebody else's code: no interface of ours is drawn into it, and — because
 * `annotation-preload.js` asks this first and returns before installing anything — no listener
 * is left in it either. Electron cannot swap a preload on navigation, so this predicate, asked
 * in the document, is the boundary rather than a property of the view.
 */
function annotationAllowed(url) {
  return typeof url === "string" && /^file:/i.test(url);
}

/** Whether a page may go to this URL at all. */
function navAllowed(url) {
  if (typeof url !== "string" || url.length === 0) return false;
  const scheme = schemeOf(url);
  return scheme !== null && NAV_SCHEMES.includes(scheme);
}

/**
 * What a page's navigation policy answers for a URL: `"allow"` or `"deny"`.
 *
 * A denial here is a main-frame navigation being cancelled, so the browser shows the page
 * it was on rather than replacing itself with something it cannot render.
 */
function browserNavPolicy(url) {
  return navAllowed(url) ? "allow" : "deny";
}

/**
 * Whether a `will-frame-navigate` is to be cancelled, from the event Electron actually passes.
 *
 * The listener receives **one** argument — the event object, carrying `url` and `isMainFrame`
 * as properties (`WebContentsWillFrameNavigateEventParams` in Electron 31's own declarations) —
 * and not the older `(event, url, isInPlace, isMainFrame)`. Reading the positional form leaves
 * both names `undefined`, so the test collapses to `undefined && …`: falsy, and every main-frame
 * navigation the policy exists to refuse is quietly allowed. Taking the object keeps the
 * decision pure, so a test can hand it the shape the runtime hands it.
 */
function blocksMainFrameNavigation(details) {
  if (!details || typeof details !== "object") return false;
  if (details.isMainFrame !== true) return false;
  return browserNavPolicy(details.url) !== "allow";
}

/**
 * What a page's request for a new window becomes: the URL to load **in the same view**, or
 * `null` when the request is refused outright.
 *
 * A second Electron window would be a window with no policy on it, so `window.open` and
 * `target="_blank"` are turned into an in-place navigation rather than honoured.
 */
function newWindowTarget(url) {
  return navAllowed(url) ? url : null;
}

/**
 * Whether the page already on screen answers a load of `target` (issue #3229).
 *
 * `loaded` is the address the view holds, `loadedMtimeMs` the file's stamp when it was loaded,
 * and `mtimeMs` its stamp now (`null` when the target is not a file). Three answers, and the
 * third is the one this function exists for:
 *
 *  - a different address always loads;
 *  - a `file:` address loads again when the file on disk changed, because the reason to have
 *    a local page in the panel at all is that the host is editing it — a copy from before the
 *    edit is the defect, and it is invisible until the GUI restarts. An unchanged one is not
 *    reloaded, so switching tabs stays as cheap as it was;
 *  - a network page is the view's own business: Chromium keeps it, and re-fetching it on every
 *    tab switch would throw away scroll position and whatever was typed into it.
 */
function pageStillCurrent({ target, loaded, loadedMtimeMs, mtimeMs }) {
  if (typeof target !== "string" || target !== loaded) return false;
  if (!/^file:/i.test(target)) return true;
  if (typeof loadedMtimeMs !== "number" || typeof mtimeMs !== "number") return false;
  return loadedMtimeMs === mtimeMs;
}

/** Whether typed text names a path on this machine rather than a host (issue #3229). */
function isLocalPath(text) {
  // A POSIX absolute path — but not the protocol-relative `//host/path`, which names a host.
  if (text.startsWith("/")) return !text.startsWith("//");
  // A Windows drive: `C:\Users\me\a.html` or `C:/Users/me/a.html`.
  return /^[a-zA-Z]:[\\/]/.test(text);
}

/** The characters a path may carry unescaped: RFC 3986's `pchar` set, plus the separator. */
const PATH_SAFE = /[A-Za-z0-9\-._~!$&'()*+,;=:@/]/;

/** Escape a path so a URL carries it as data — a space, a CJK name and a delimiter alike. */
function escapePath(text) {
  let out = "";
  for (const ch of text) out += PATH_SAFE.test(ch) ? ch : encodeURIComponent(ch);
  return out;
}

/**
 * The `file:` address of a local path, keeping what a path carries as data.
 *
 * `#`, `?` and a bare `%` are URL syntax, so inside a path they are data and not syntax: a file
 * named `re#1.html` is not `re` with a fragment. Reading them as syntax fails silently —
 * `file:///tmp/re#1.html` names a file called `re`, so the bar reported success and opened a
 * file the host never asked for, and a name holding `%` produced an address `fileURLToPath`
 * refuses to decode at all. The separator is the same mistake in the other direction: `\` splits
 * a path on Windows and is an ordinary character in a name elsewhere, so it is read as a
 * separator in the drive shape only, and `/tmp/a\b.html` keeps its backslash.
 *
 * The criterion is a round trip: the address's own path, decoded, is the path that was typed.
 * The escape is spelled out here, per character, rather than taken from `pathToFileURL` — that
 * one resolves its argument first, so on Windows it reads `/tmp/a.html` against the working
 * directory's drive and answers `file:///C:/tmp/a.html`: a different address for the same typed
 * text, no round trip surviving it, and an address bar whose meaning changes with the host.
 *
 * A drive path is absolute on Windows only. Setting the path on the URL keeps its shape on a
 * host where it names nothing, rather than letting the setter read it as relative. That setter
 * escapes `#` and `?` and leaves `%` alone, so the one character it does not escape is escaped
 * before it.
 */
function fileUrlOf(text) {
  // A leading `/` is a POSIX absolute path, and there `\` is an ordinary character in a name
  // rather than a separator: `/tmp/a\b.html` is one file in `/tmp`. The text is escaped as it
  // stands — rewriting its backslash built the address of `/tmp/a/b.html`, a file in a
  // directory nobody named, with the bar still answering `ok`.
  if (text.startsWith("/")) return `file://${escapePath(text)}`;
  // A drive path is absolute on Windows only, and there `\` really is the separator.
  const normalized = text.replace(/\\/g, "/");
  const url = new URL("file:///");
  url.pathname = `/${normalized.replace(/%/g, "%25")}`;
  return url.href;
}

/**
 * What the address bar's text means: `{ ok: true, url }`, or `{ ok: false, error }` with one
 * of `"empty"`, `"scheme"`, `"invalid"`.
 *
 * Typed text is not a URL. `example.com` and `localhost:3000` are what a person writes, and
 * `new URL` throws on the first and reads the second as a `localhost:` protocol. So a text
 * with no usable scheme is read as a host: `https` by default, `http` when it names this
 * machine (a page served from a local directory is not usually behind TLS), and a scheme the
 * browser cannot render — `javascript:`, `data:` — is refused rather than repaired.
 */
function addressTarget(raw, options) {
  if (typeof raw !== "string") return { ok: false, error: "empty" };
  const text = raw.trim();
  if (text.length === 0) return { ok: false, error: "empty" };

  // A path on this machine is a file, not a host, and it is read that way before anything
  // else looks at the text. Why it has to be first: `/Users/me/report.html` carries no
  // scheme, and the first segment split on `[/?#]` is empty, so the host branch below built
  // `https:///Users/me/report.html` — an address Chromium parses with host `users`, a name
  // that does not resolve. The navigation then really happened and really failed, which is
  // the blank page: the address bar had no path route at all.
  // 远程页面上的地址栏说的是那一台机器的路径（宿主 2026-12-26）：同样一段文本，落在另一台
  // 机器上是另一台机器的文件，所以这一支先于 `file:`，由 `remoteSid` 说明是哪一台。
  const remoteSid = options && typeof options.remoteSid === "string" ? options.remoteSid : null;
  if (isLocalPath(text)) {
    if (remoteSid !== null && remoteSid.length > 0) {
      const remote = remoteUrlOf(remoteSid, text);
      if (remote === null) return { ok: false, error: "invalid" };
      return { ok: true, url: remote };
    }
    return { ok: true, url: fileUrlOf(text) };
  }

  const match = /^([a-zA-Z][a-zA-Z0-9+.-]*):/.exec(text);
  const scheme = match ? `${match[1].toLowerCase()}:` : null;
  if (scheme !== null && NAV_SCHEMES.includes(scheme)) {
    // A rendered scheme still has to name something. `http://` is a scheme and no host — and
    // `new URL` refuses it outright, which is why the scheme is read from the text here and
    // not from a successful parse. `about:blank` names no host and is a page all the same, so
    // only the two network schemes are held to it.
    if (scheme === "http:" || scheme === "https:") {
      try {
        if (!new URL(text).host) return { ok: false, error: "invalid" };
      } catch {
        return { ok: false, error: "invalid" };
      }
    }
    return { ok: true, url: text };
  }
  if (scheme !== null) {
    // `localhost:3000` arrives here as the protocol `localhost:`; anything whose colon is
    // followed by a port number is a host, and the rest is a scheme the browser cannot load.
    if (!/^\d+(\/|$|\?|#)/.test(text.slice(match[0].length))) return { ok: false, error: "scheme" };
  }

  const host = text.split(/[/?#]/)[0].replace(/:\d+$/, "").toLowerCase();
  // A text whose first segment is empty names no host at all. A path can no longer reach
  // here (the branch above took it), so what is left is a malformed address — refused where
  // the bar can say so, instead of navigating the view at something that cannot resolve.
  if (host.length === 0) return { ok: false, error: "invalid" };
  const local = LOCAL_HOSTS.includes(host) || /^\d{1,3}(\.\d{1,3}){3}$/.test(host);
  const url = `${local ? "http" : "https"}://${text}`;
  if (schemeOf(url) === null) return { ok: false, error: "invalid" };
  return { ok: true, url };
}

/**
 * Whether a page's permission request is granted. Never.
 *
 * Camera, microphone, notifications, geolocation and clipboard reads are the five this
 * answers for by name; every other permission gets the same answer, because a default that
 * has to be added to is a default that grants what nobody thought about. Answering `false`
 * here is also what suppresses the system prompt: no prompt, no grant.
 */
function permissionGranted() {
  return false;
}

/**
 * The certificate verdict handed back to Chromium: `-3`, which means "use your own
 * verification result".
 *
 * The other two values are wrong for this browser on purpose: `0` accepts every certificate
 * including a self-signed one, and `-2` rejects every certificate including a valid one. `-3`
 * leaves the decision where it belongs, so an invalid certificate fails and the page shows
 * the error — which is the whole of what this browser is willing to do about it.
 */
function certificateResult() {
  return -3;
}

/**
 * What a download's save dialog is pre-filled with.
 *
 * Only the file's own name: the directory stays the dialog's to ask. The name is not the
 * dialog's, and it is not this app's either — `main.js` hands it `item.getFilename()`, which
 * Electron derives from the response's `Content-Disposition`, and the remote page writes that
 * header while the person clicking Save does not. So the name is read as what it is: a claim
 * from elsewhere. Its last segment is what can be a file's own name, both separators count
 * (`/` and `\` — the name crosses no filesystem boundary this code can see), and C0/DEL go,
 * because no file name contains them and a newline is how one name is stored as two. A name
 * with nothing left after that pre-fills nothing, which is this function's answer for "no
 * name" and not a second policy.
 *
 * `main.js` must never call `setSavePath`, because calling it is what turns the dialog into a
 * silent write; the typing leaves the path unset, and Electron's own routine then shows the
 * dialog.
 */
function saveDialogOptions(filename) {
  if (typeof filename !== "string") return {};
  const lastSegment = filename.split(/[\\/]/).pop() ?? "";
  const name = lastSegment.replace(/[\u0000-\u001f\u007f]/g, "").trim();
  // `..` and `.` are directory references, not names; a row of dots is nothing to pre-fill.
  if (name.length === 0 || /^\.+$/.test(name)) return {};
  return { defaultPath: name };
}

/**
 * Where the browser view goes, from the box the renderer measured, or `null` when there is
 * no box to fill.
 *
 * `null` is the caller's instruction to **hide** the view rather than to set a zero-sized
 * one: a zero-sized view still takes part in layout, and the column being collapsed is a
 * reason to keep the page alive off screen, not to shrink it to a point.
 */
function browserRect(box) {
  if (!box || typeof box !== "object") return null;
  const pick = (value) => (typeof value === "number" && Number.isFinite(value) ? Math.round(value) : null);
  const x = pick(box.x);
  const y = pick(box.y);
  const width = pick(box.width);
  const height = pick(box.height);
  if (x === null || y === null || width === null || height === null) return null;
  if (width < 1 || height < 1) return null;
  return { x, y, width, height };
}

module.exports = {
  BROWSER_PARTITION,
  NAV_SCHEMES,
  addressTarget,
  annotationAllowed,
  blocksMainFrameNavigation,
  browserNavPolicy,
  browserRect,
  certificateResult,
  fileUrlOf,
  isLocalPath,
  mimeTypeFor,
  parseRemoteUrl,
  remoteUrlOf,
  REMOTE_SCHEME,
  navAllowed,
  newWindowTarget,
  pageStillCurrent,
  permissionGranted,
  saveDialogOptions,
};
