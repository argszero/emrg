"use strict";
/**
 * main.js — Electron main 进程。
 * 职责：窗口创建、daemon 生命周期（拉起/重连）、daemon_client 管理、IPC handler。
 * 安全：contextIsolation + nodeIntegration:false + sandbox:true（renderer 零网络权限）。
 */

const { app, BrowserWindow, clipboard, dialog, ipcMain, Menu, protocol, session, shell, WebContentsView } = require("electron");
const fs = require("fs");
const https = require("https");
const os = require("os");
const path = require("path");
const { pathToFileURL, fileURLToPath } = require("url");
const { spawn } = require("child_process");
const crypto = require("crypto");
const { parse: parseToml } = require("smol-toml");
const { generateSessionId, isSessionId, pickSessionCwd, installedPython, installedPythonPath } = require("./daemon_client");
// 升级里不碰 Electron 的那一半（宿主 2026-12-15 / 12-23）：挑哪个资产、校验哪个摘要、
// 替换脚本长什么样都住在纯模块里（test/updater.test.js 真执行它）；这里只做下载、校验、
// 启动那个脚本。
const { releaseApiUrl, installerPath, sha256File } = require("./win-upgrade");
const { pickUpdateAsset, applyUpdateScript, applySpawn } = require("./updater");
// 宿主 2026-12-24：基于源码的升级 —— 不下载二进制，先 git 源码、更新依赖，再本地编译成
// 安装包；后半段（结束 EMRG、换文件、重启）与下载路径共用同一个 `emrg:applyUpdate`。
const { sourceBuildSupported, sourceBuildScript, sourceBuildSpawn, parseArtifactLine, stampLines } = require("./source-upgrade");
// 附件落盘的名字与写盘（宿主 2026-12-04T10:05:35）：这个文件不被单测执行，所以判断住在
// 那个纯模块里，这里只接 IPC。
const { saveFromPath: saveAttachmentFromPath, saveFromBase64: saveAttachment } = require("./attachment-save");
// 宿主 2026-12-15：远程会话的图片落在会话所在的那台机器上，本机只留一份用来显示的副本。
const { createRemoteImages, isRemoteSessionId, saveAttachment: sendRemoteAttachment } = require("./remote-image");
// 宿主 2026-12-19：一份文件属于哪台机器，由它带来的来源（origin）说了算，不由路径猜 ——
// 两台机器的 home 同名时，前缀匹配把本机文件判成了另一台机器的。判断住在纯模块里，
// 这里只接 IPC（test/path-origin.test.js 真执行它）。
const { originForSession, sidOfOrigin, resolveFileConn } = require("./path-origin");
const settingsStore = require("./settings_store.js");
const { ConnManager } = require("./conn-manager");
const {
  projectNameOf,
  guiStatePath,
  sanitizeOpenSessions,
  restorableOpenSessions,
  addOpened,
  reorderOpenSessions,
  saveGuiState,
  DEFAULT_CAP,
} = require("./gui-state");
const { externalNavPolicy } = require("./nav-policy");
// 内嵌浏览器的每一项决定（rant 2026-11-25T11:10:45）：这个文件只被 `node --check` 和静态
// 守卫看、不被单测执行，所以判断住在那个纯模块里，这里只把答案接到 Electron 上。
const {
  BROWSER_PARTITION,
  REMOTE_SCHEME,
  addressTarget,
  blocksMainFrameNavigation,
  browserRect,
  certificateResult,
  newWindowTarget,
  pageStillCurrent,
  permissionGranted,
  saveDialogOptions,
  annotationAllowed,
  mimeTypeFor,
  parseRemoteUrl,
  remoteUrlOf,
} = require("./browser-policy");
const { frameSessionId } = require("./frame-route");
// 主题的唯一读写（issue #3013）：`[client] theme` 是唯一真源，面板上的 `system` 即 `auto`。
const themeSetting = require("./theme_setting");
// 配置字段清单（issue #3221）：`config-fields.json` 是唯一一份，本文件只照它校验、读回和落盘。
const configFields = require("./config_fields");
// 窗口标题的唯一组合规则（issue #3040）：main 进程只调它，绝不自己拼标题字符串。
const { APP_NAME } = require("./window-title");
const APP_VERSION = require("./package.json").version;
// 服务给账号里第一份配置起的名字（`remote_config.DEFAULT_PROFILE`）。界面上「新建 profile」
// 不填名字时用它，所以两个进程说的是同一个词，而不是各写一个字符串。
const DEFAULT_PROFILE_NAME = "default";

// ── Windows 一键升级的网络两小步（宿主 2026-12-15）────────────────────────
// 判断住在 win-upgrade.js，Electron 接线在 main() 里；这两个函数只做 https 取 JSON
// 与把安装器流式写进临时目录，跟着重定向走（GitHub 的资产下载 302 到另一台主机）。

// GitHub 的未登录接口每小时只给 60 次（一个网络共用），用完了回 403 和一句
// `API rate limit exceeded…`（宿主 2026-12-29 撞上过）。把那句话交给宿主，
// 而不是只丢一个 `HTTP 403 from <url>`。
function describeHttpFailure(code, url, body) {
  let message = "";
  try {
    const parsed = JSON.parse(body);
    if (parsed && typeof parsed.message === "string") message = parsed.message;
  } catch (e) {
    // A body that is not JSON still leaves the status code to report.
  }
  if ((code === 403 || code === 429) && /rate limit/i.test(message)) {
    return `GitHub's release API allows 60 unauthenticated requests an hour for this network and that budget is spent. Try again later (${message})`;
  }
  return message ? `HTTP ${code} from ${url}: ${message}` : `HTTP ${code} from ${url}`;
}

function httpsGetJson(url, timeoutMs = 20000, redirects = 0) {
  return new Promise((resolve, reject) => {
    const req = https.get(
      url,
      {
        headers: { "User-Agent": "emrg-gui", Accept: "application/vnd.github+json" },
        timeout: timeoutMs,
      },
      (res) => {
        const code = res.statusCode || 0;
        if (code >= 300 && code < 400 && res.headers.location && redirects < 5) {
          res.resume();
          resolve(
            httpsGetJson(new URL(res.headers.location, url).toString(), timeoutMs, redirects + 1),
          );
          return;
        }
        if (code !== 200) {
          let failureBody = "";
          res.setEncoding("utf8");
          res.on("data", (chunk) => { failureBody += chunk; });
          res.on("end", () => reject(new Error(describeHttpFailure(code, url, failureBody))));
          res.on("error", reject);
          return;
        }
        let body = "";
        res.setEncoding("utf8");
        res.on("data", (chunk) => { body += chunk; });
        res.on("end", () => {
          try {
            resolve(JSON.parse(body));
          } catch (e) {
            reject(new Error(`invalid JSON from ${url}: ${e.message}`));
          }
        });
        res.on("error", reject);
      },
    );
    req.on("timeout", () => req.destroy(new Error(`timeout fetching ${url}`)));
    req.on("error", reject);
  });
}

function downloadToFile(url, dest, timeoutMs = 300000, redirects = 0, onProgress = null) {
  return new Promise((resolve, reject) => {
    const req = https.get(url, { headers: { "User-Agent": "emrg-gui" }, timeout: timeoutMs }, (res) => {
      const code = res.statusCode || 0;
      if (code >= 300 && code < 400 && res.headers.location && redirects < 5) {
        res.resume();
        resolve(
          downloadToFile(new URL(res.headers.location, url).toString(), dest, timeoutMs, redirects + 1, onProgress),
        );
        return;
      }
      if (code !== 200) {
        res.resume();
        reject(new Error(`HTTP ${code} from ${url}`));
        return;
      }
      const out = fs.createWriteStream(dest);
      let done = false;
      const total = Number(res.headers["content-length"] || 0) || 0;
      let got = 0;
      if (onProgress) res.on("data", (chunk) => { got += chunk.length; onProgress(got, total); });
      const fail = (err) => {
        if (done) return;
        done = true;
        out.destroy();
        try { fs.rmSync(dest, { force: true }); } catch { /* ignore */ }
        reject(err);
      };
      res.on("error", fail);
      out.on("error", fail);
      out.on("finish", () => {
        if (done) return;
        done = true;
        resolve();
      });
      res.pipe(out);
    });
    req.on("timeout", () => req.destroy(new Error(`timeout downloading ${url}`)));
    req.on("error", reject);
  });
}

/** 上一次升级留下的安装包目录（两百多兆）在下次升级开始前清掉。 */
function cleanupOldUpgradeDirs() {
  try {
    const base = os.tmpdir();
    for (const name of fs.readdirSync(base)) {
      if (!name.startsWith("emrg-upgrade-")) continue;
      try {
        fs.rmSync(path.join(base, name), { recursive: true, force: true });
      } catch { /* ignore */ }
    }
  } catch { /* ignore */ }
}

// issue #1100 加固：导航策略只放行应用自身 renderer dist 前缀内的 file:// URL
// （loadFile/reload/SPA 自导航），其余本地文件一律 deny——防任意本地 HTML 加载进
// 特权主窗口（继承 window.emrg 全量桥）。以 / 结尾保证前缀边界匹配。
const RENDERER_DIST_URL = pathToFileURL(path.join(__dirname, "renderer", "dist")).href + "/";

// ── 单实例锁（G85/G120：第二个实例退出并 focus 已有窗口）──
if (!app.requestSingleInstanceLock()) {
  app.quit();
} else {
  main();
}

// 宿主 2026-12-26：远程页面（另一台机器上的 html）要能加载它同目录的 css/js。相对资源只能由
// 一个真正的方案来承载，`file:` 指不到另一台机器上，所以给远程文件自己的 scheme —— 每个请求
// 都由主进程向那台机器的 daemon 取字节。这三条特权各有去处：`standard` 让相对地址与同源判断
// 成立，`secure` 让页面不算「不安全来源」，`supportFetchAPI`+`stream` 让 fetch 与流式都走得通。
protocol.registerSchemesAsPrivileged([
  {
    scheme: REMOTE_SCHEME,
    privileges: { standard: true, secure: true, supportFetchAPI: true, stream: true, corsEnabled: true },
  },
]);

function main() {
  const logger = createLogger();
  const remoteImages = createRemoteImages({
    cacheRoot: path.join(os.homedir(), ".emrg", "global", "remote-images"),
    logger,
  });
  /**
   * 宿主 2026-12-16：远程会话里拖进来的文件发到拥有该会话的那台机器，记录里写它答回的路径。
   * 字节走会话自己的连接（隧道），不落本机。
   */
  async function forwardAttachmentToRemote(sessionId, buf, name) {
    let conn = connManager?.get(sessionId);
    if (!conn || !conn.connected) {
      conn = await openSession(sessionId, resolveSessionCwd(sessionId) || DEFAULT_CWD, { resume: false });
    }
    const saved = await sendRemoteAttachment({
      sessionId,
      data: buf,
      name,
      sendCommand: (type, body) => conn.sendCommandAndWait(type, body, 60000),
    });
    logger.info(`[gui:saveAttachment] sid=${sessionId} remote ${path.basename(saved.path)} (${saved.bytes} bytes)`);
    return saved;
  }
  let win = null;
  let connManager = null; // P2（rant 15:07:19）：连接管理器 = daemon 生命周期唯一 owner
  // Rant 2026-08-20T16:03:31：GUI"工作目录"概念已删除——无项目上下文时的兜底 cwd 固定为 home。
  const DEFAULT_CWD = os.homedir();
  let configExists = false;
  let currentSessionId = null;
  // 远程会话的两个根目录（sid → {agentRoot, sessionRoot}），由拥有该会话的那台机器回答
  // （`session_roots`）。它只回答「这条会话的根是什么」（保存时拿它当 cwd 兜底）——不再
  // 用来推断某个路径属于哪台机器：归属由文件带来的 origin 说了算，因为两台机器的 home
  // 可以同名（宿主 2026-12-19）。
  const remoteRoots = new Map();
  let reconnectTimer = null;
  // Rant 2026-08-09T13:16:36 ③/⑤：重连指数退避（1s→2s→4s→…封顶 60s）。
  // 之前固定 1s——daemon 缺失时每 5s 一轮 spawn，弹窗/日志风暴。成功连接后复位。
  let reconnectDelayMs = 1000;
  const MAX_RECONNECT_DELAY_MS = 60_000;
  // Rant 2026-08-09T13:16:36 ⑤：daemon_stopped 提示每个连接生命周期只发一次——
  // 否则退避封顶 60s 后每轮重试都命中节流、渲染层每分钟追加一条重复系统消息
  // （对称 TUI app.py _throttle_warned，PR #594）。成功连接后复位。
  let daemonStoppedNotified = false;
  let stopping = false;
  // Rant 2026-08-21T12:44:34：定时探活心跳——daemon 级 disconnected 事件此前无人
  // 监听（grep 证实），断连只能靠 ws close 被动通知；心跳每 15s ping 一次，
  // 无 pong 或连接已断 → 主动 scheduleReconnect（指数退避已有）。
  let heartbeatTimer = null;
  // The installed version the upgrade frame was last announced for. Only the first
  // tick naming a given version logs, because the tick repeats every 15 s and a
  // line per tick would bury the rest of the file.
  let lastUpgradeAnnounced = null;
  // Windows 一键升级（宿主 2026-12-15）：最后一个已推给界面的新版本 tag、上次问
  // daemon「有没有新版」的时刻，以及安装器是否已经起过去（同一个 GUI 里只起一次）。
  let lastAnnouncedRelease = null;
  let lastReleaseCheckAt = 0;
  let winUpgradeLaunched = false;
  // 宿主 2026-12-29：15 分钟问一次（原先 5 分钟）。daemon 侧缓存 300 秒，所以每问必出网。
  const RELEASE_CHECK_MS = 900_000;
  // 这台机器上的界面能不能自己把新版本装上（宿主 2026-12-23）：三个平台的安装版都能 ——
  // Windows 解压安装树 zip、macOS 跑 pkg、Linux 换掉正在运行的 AppImage。源码模式没有可
  // 覆盖的安装目录，不该弹点得动的按钮。
  const SELF_UPDATE = app.isPackaged
    && (process.platform === "win32" || process.platform === "darwin" || process.platform === "linux");
  const HEARTBEAT_MS = 15_000;
  // P4（rant 15:07:19）：跨项目打开的会话状态——sid → {projectName, projectPath,
  // lastActive}。写盘防抖 1s（打开/关闭/切换时更新，镜像 rant 设计）。
  let openSessions = new Map();
  let guiStateTimer = null;
  const GUI_STATE_DEBOUNCE_MS = 1000;
  // 标题就是产品名（issue #3089）：会话从标题栏搬进状态带，因为标题栏由系统画，
  // 里面的会话 id 拖不动也复制不出来。标题既然不随会话变，就不需要重算器——一条不
  // 接受任何会话的规则不会过期，原先那七处重算也就没有存在的理由。
  // Rant 2026-08-25T17:38:56（GUI 会话串线/空历史，根因 1+2）：会话级命令的 cwd
  // 必须取该会话**真实所属项目**——兜底 DEFAULT_CWD（homedir）会让所有 GUI 会话
  // 历史从 ~/.emrg/sessions/ 读取 → 一律空窗口，且 resume/task 在错误 cwd 误建
  // 0-message 幽灵会话。解析顺序：openSessions 簿记 projectPath → 全局
  // sessions_index.json（sid → 会话目录，cwd = 目录上溯 3 级）→ null（未知）。
  // 调用方对 null 决策：新会话兜底 DEFAULT_CWD，已存在会话交由 daemon not_found
  // 处理（switchSession 已有 fallback），绝不隐式回退 homedir。
  function resolveSessionCwd(sessionId) {
    const known = openSessions.get(sessionId)?.projectPath;
    if (known) return known;
    try {
      const idx = JSON.parse(fs.readFileSync(path.join(os.homedir(), ".emrg", "global", "sessions_index.json"), "utf8"));
      const dir = idx[sessionId];
      if (typeof dir === "string" && dir) {
        // dir = <cwd>/.emrg/sessions/<sid> → cwd = 上溯 3 级（兼容 home 级会话 ~/.emrg/sessions/…）
        return path.dirname(path.dirname(path.dirname(dir)));
      }
    } catch { /* index 缺失/损坏 → 未知（null） */ }
    return null;
  }

  /** The cwd a session command may carry.
   *
   * A remote conversation's directory lives on the machine that owns it. The tunnel
   * fills it in on the way in (`TunnelSocket._with_cwd`), and now that the tunnel no
   * longer strips a cwd the client sent, this machine's guess must not travel at all:
   * it names a path that does not exist over there. Same rule as `targetPath` in
   * `emrg:switchSession` — the empty string lets the owning machine decide.
   */
  function sessionCommandCwd(sessionId) {
    return isRemoteSessionId(sessionId) ? "" : resolveSessionCwd(sessionId) || DEFAULT_CWD;
  }

  // 会话的真实项目目录：先问 daemon，问不到才退回上面那套本地推断（issue #2484）。
  //
  // 此前 GUI 只读本地 `sessions_index.json`，读不到就由调用方 `|| DEFAULT_CWD` 兜到
  // homedir —— daemon 的 `_handle_resume_session` 早把这条写进注释：cwd 落错的客户端
  // 会在 `~/.emrg/sessions/<sid>/` 误建 0 消息幽灵会话，真会话反而打不开。而 daemon
  // 本来就持有这个事实（全局会话索引），并且有专门的 `resolve_session_cwd` 命令：
  // `index` 带回项目路径，`unknown` 只把请求值当候选回显（不冒充事实）。TUI 每次打开
  // 都先问（app.py 的 /resume 与会话选择器两处），GUI 此前一处都没有。
  //
  // 返回 null 表示「daemon 也说不准」，候选值由调用方决定 —— 这里绝不兜 homedir。
  async function askSessionCwd(sessionId, candidateCwd) {
    const conn = connManager?.daemonConn();
    if (!conn || !conn.connected) return null;
    try {
      const frame = await conn.sendCommandAndWait(
        "resolve_session_cwd",
        { session_id: sessionId, cwd: candidateCwd || DEFAULT_CWD },
        3000,
      );
      return pickSessionCwd(frame, null);
    } catch (e) {
      // 超时或错误帧：与 daemon 的 unknown 同义 —— 客户端保留自己的候选
      logger.warn(`[gui] resolve_session_cwd failed sid=${sessionId}: ${e.message}`);
      return null;
    }
  }

  // 内嵌浏览器：编辑器里 .html tab 的页面就是这个视图。它有自己的分区（cookie/登录态独立、
  // 跨重启保留），切换 tab 只隐藏、不销毁，所以切回来页面还在原处（要求 2）。
  let browserView = null;
  let browserAdded = false;
  let browserVisible = false;
  // 宿主 2026-12-18：原生 view 画在 DOM 之上 —— 有 DOM 浮层（对话框、搜索、用量面板、
  // 灯箱、批注面板）开着时它必须让位，否则会把浮层整块盖住。浮层数由渲染层报来。
  let browserObscured = false;
  let browserUrl = null;        // 当前页面地址（同一个地址、文件也没变，就不重新 load）
  let browserMtimeMs = null;    // 那个地址是本地文件时，load 它那一刻的 mtime（issue #3229）
  // 视图里那一页属于哪个文件（宿主 2026-12-30）。视图只有一个，历史却会跨文件累积：从 A 的页面
  // 跳到 B 的页面，B 的「后退」会退到 A 那一页，而界面上的 tab 还写着 B。
  let browserFileKey = null;
  let browserBox = null;        // renderer 量出的那一格（CSS px）
  // 批注模式（宿主 2026-12-12T13:55）：默认关。开关在文件编辑器那一栏，主进程只记这个状态、
  // 按视图送下去——页面既改不了它，也不该自己决定要不要被批注。
  let browserAnnoOn = false;
  // 前进后退（宿主 2026-12-12T14:30）。历史是视图自己的，所以这两个动作也归这里：界面递一个
  // 方向，能走多远由视图回答，界面只知道「现在能不能退、能不能进」。

  // ── 窗口 ────────────────────────────────────────────────

  // rant 2026-08-11T17:37:03：打包版曾用 Electron 默认图标（蓝色原子球）。
  // package.json build.mac/win/linux.icon 显式指向 packaging/assets 单文件修复主图标；
  // 这里为 Windows/Linux 窗口标题栏提供运行时图标（打包版经 extraResources 落到 resources/icon.png）。
  // 两个候选都从 emrg/gui/ 出发解析：打包版 main.js 在 resources/app/，`../icon.png` 即
  // resources/icon.png（extraResources 的 to）；源码版要的是仓库根目录的产物，因此是
  // `../../packaging/assets/` —— 写少一级会落到不存在的 emrg/packaging/，被下面的
  // existsSync 静默跳过，窗口一直用默认图标（package.json 的同族引用见 #1958）。
  function windowIconPath() {
    const candidates = [
      path.join(__dirname, "..", "icon.png"), // packaged: resources/icon.png（extraResources）
      path.join(__dirname, "..", "..", "packaging", "assets", "icon.png"), // source: 仓库根 packaging/assets/icon.png
    ];
    return candidates.find((p) => fs.existsSync(p)) || undefined;
  }

  function createWindow() {
    win = new BrowserWindow({
      width: 1000,
      height: 700,
      icon: windowIconPath(),
      // 页面自己的 <title> 加载后会被 Electron 采用；两处都是同一个常数，由测试比对
      title: APP_NAME,
      webPreferences: {
        contextIsolation: true,
        nodeIntegration: false,
        sandbox: true,
        preload: path.join(__dirname, "preload.js"),
        backgroundThrottling: false, // G92：后台窗口流式不延迟
      },
    });
    win.loadFile(path.join(__dirname, "renderer", "dist", "index.html"));
    // P2.3：窗口尺寸变化 → 预览 bounds 跟随（右对齐矩形）
    win.on("resize", () => updateBrowserBounds());
    // G87：窗口状态持久化
    restoreWindowBounds(win);
    win.on("close", () => saveWindowBounds(win));
    // G101：renderer 崩溃恢复
    win.webContents.on("render-process-gone", () => {
      logger.warn("[gui] renderer gone — reloading");
      win.loadFile(path.join(__dirname, "renderer", "dist", "index.html"));
    });
    win.webContents.on("unresponsive", () => {
      logger.warn("[gui] renderer unresponsive");
    });
    // Rant 2026-09-01T20:33:44：主窗口导航拦截——聊天区链接点击不得把应用导航成网页。
    // 仅 renderer dist 前缀内 file:// 放行（loadFile/reload），其余 file:// deny，
    // 外链一律交系统浏览器（shell.openExternal）——issue #1100 加固。
    win.webContents.on("will-navigate", (event, url) => {
      const policy = externalNavPolicy(url, RENDERER_DIST_URL);
      if (policy === "allow") return;
      event.preventDefault();
      if (policy === "open-external") {
        shell.openExternal(url).catch((e) => logger.warn(`[gui] openExternal failed: ${e.message}`));
      }
    });
    // 防 target=_blank / window.open（与 will-navigate 互补）
    win.webContents.setWindowOpenHandler(({ url }) => {
      if (externalNavPolicy(url, RENDERER_DIST_URL) === "open-external") {
        shell.openExternal(url).catch((e) => logger.warn(`[gui] openExternal failed: ${e.message}`));
      }
      return { action: "deny" };
    });
  }

  function restoreWindowBounds(w) {
    try {
      const p = path.join(os.homedir(), ".emrg", "global", "gui-window.json");
      if (fs.existsSync(p)) {
        const b = JSON.parse(fs.readFileSync(p, "utf8"));
        w.setBounds(b);
      }
    } catch (e) { logger.debug(`[gui] window restore failed: ${e.message}`); }
  }
  function saveWindowBounds(w) {
    try {
      const p = path.join(os.homedir(), ".emrg", "global", "gui-window.json");
      fs.mkdirSync(path.dirname(p), { recursive: true });
      fs.writeFileSync(p, JSON.stringify(w.getBounds()), { mode: 0o600 });
    } catch (e) { logger.debug(`[gui] window save failed: ${e.message}`); }
  }

  // ── 日志（G84）──────────────────────────────────────────

  function createLogger() {
    // Rant 2026-10-09T14:20:18: the application log directory, shared with the
    // daemon and pinned by tests/test_log_dir_pairing.py (JS cannot import Python).
    const logDir = path.join(os.homedir(), ".emrg", "global", "logs");
    const logPath = path.join(logDir, "emrg-gui.log");
    const LOG_MAX_BYTES = 10 * 1024 * 1024;
    let fd = null;
    try {
      fs.mkdirSync(logDir, { recursive: true });
      // This file is opened with a plain append and had no bound: measured 2026-12-28
      // at 25 MiB on this host, next to the daemon's emrgd.log, which its
      // `RotatingFileHandler` holds at 10 MiB × 3 (`emrg/server/__main__.py`). One
      // backup, rolled at start, keeps the previous run's tail and nothing older.
      if (fs.statSync(logPath).size > LOG_MAX_BYTES) {
        fs.renameSync(logPath, `${logPath}.1`);
      }
      fd = fs.openSync(logPath, "a");
    } catch { /* 日志不可用时降级 console；文件还不存在时也走这里，第一次写会创建它 */ }
    const write = (level, msg) => {
      const line = `[${new Date().toISOString()}] [${level}] ${msg}\n`;
      if (fd) { try { fs.writeSync(fd, line); } catch { /* ignore */ } }
      // eslint-disable-next-line no-console
      if (process.env.EMRG_GUI_DEBUG) console.log(line.trim());
    };
    return {
      info: (m) => write("INFO", m),
      warn: (m) => write("WARN", m),
      debug: (m) => write("DEBUG", m),
      error: (m, e) => write("ERROR", `${m} ${e?.stack || e || ""}`),
    };
  }

  // ── config 工具（G60/G69/G116/G117）────────────────────


  function isKeyConfigured(key) {
    // G117：占位符 sk-... 视为未配置
    return !!key && key !== "sk-...";
  }

  // ── IPC（G102/G114 输入校验）────────────────────────────

  // 宿主 2026-10-17：不再按"命名方案"校验会话 id，只保留路径安全（见 daemon_client.js
  // 的 `isSessionId`）——任务会话的 id 就是任务名，白名单会把它挡在门外。
  function validateSessionId(id) {
    return isSessionId(id);
  }

  function validateText(t) {
    return typeof t === "string" && t.length > 0 && t.length <= 20000;
  }

  // rant 2026-09-02T15:23:53：images 透传护栏（{path,label?,position?,mime?}[]）
  function validateImages(imgs) {
    if (imgs === null || imgs === undefined) return true;
    if (!Array.isArray(imgs) || imgs.length > 12) return false;
    for (const it of imgs) {
      if (!it || typeof it !== "object") return false;
      if (typeof it.path !== "string" || !it.path || it.path.length > 1024) return false;
      if (it.label !== undefined && (typeof it.label !== "string" || it.label.length > 200)) return false;
      if (
        it.position !== undefined &&
        (typeof it.position !== "number" || !Number.isInteger(it.position) || it.position < 0 || it.position > 20000)
      ) {
        return false;
      }
      if (it.mime !== undefined && (typeof it.mime !== "string" || !/^image\/[\w.+-]+$/.test(it.mime))) return false;
    }
    return true;
  }

  // 走自定义控件的字符串键，从字段清单取，不再手写一份——手写白名单正是缺陷本身
  // （issue #3221）：没被列出的键被静默丢掉，保存却报成功，于是表单说"已保存"而文件没动。
  // `models` 下面有自己一段；`lang` 落在 `[gui]`、不是 `config.py` 的字段，也不在四节清单里。
  /** The key file's path, named here once beside the configuration's (issue #3277).
   *
   * `emrg/config.py`'s `AUTH_FILE_NAME` owns this name; `tests/test_config_field_coverage.py`
   * compares the two spellings, so a rename on one side cannot leave this one reading a file that
   * no longer exists. What it is for: a machine holding a key file is served by the service, so a
   * missing daemon there is a refusal rather than a licence to read the local file.
   */
  /**
   * The configuration, and the source it came from — the daemon's answer whenever it can give one.
   *
   * The daemon is the only reader (design §01), so this never opens a file: a machine with no
   * login answers `loggedIn: false`, and a daemon that is down is a refusal rather than a licence
   * to read a local copy — a local copy is the second source this design removes.
   */
  async function settingsRead() {
    const current = () => connManager?.daemonConn() || null;
    if (!current() || !current().connected) {
      try {
        await ensureConnected();
      } catch {
        // No daemon, so no service either — the refusal below is the answer.
      }
    }
    const conn = current();
    if (!conn || !conn.connected) return { ok: false, kind: "daemon_unreachable" };
    try {
      // Fifteen seconds because the daemon's own fetch to the service is bounded at ten.
      return settingsStore.readReply(await conn.sendCommandAndWait("get_config", {}, 15000));
    } catch (e) {
      return { ok: false, kind: "unreachable", message: e.message };
    }
  }

  function registerIpc() {
    ipcMain.handle("emrg:init", async () => {
      // G34/G71/G112：daemon 起来 → 取配置 → ping → list_sessions。
      // 本机有没有配置，由 daemon 回答（design §01）：未登录或没选 profile 就是
      // `config_exists: false`，界面照旧显示"未配置"——不再有一个本地文件可查。
      try {
        await ensureConnected();
      } catch {
        return { config_exists: false, api_key_configured: false, server_id: "", model: "", version: APP_VERSION, can_self_update: SELF_UPDATE };
      }
      const read = await settingsRead();
      const parsed = read.ok && read.loggedIn ? settingsStore.parse(read.text) : { ok: false };
      const cfg = parsed.ok ? parsed.cfg : {};
      configExists = Boolean(parsed.ok && read.activeName);
      const keyConfigured = parsed.ok && isKeyConfigured(cfg.llm?.api_key);
      // The gate needs four answers, not one. "No daemon", "not logged in", "no profile
      // picked" and "no key in it" are four different instructions, and the single
      // `config_exists: false` merged them into one — which is how 0.3.98 shipped a machine
      // that required a login nothing in the interface could perform.
      const gate = {
        logged_in: Boolean(read.ok && read.loggedIn),
        active_profile: read.ok ? read.activeName || "" : "",
        profiles: read.ok ? read.profiles || [] : [],
        login: read.ok ? read.login || "" : "",
        config_error: read.ok ? "" : read.kind || "unknown",
      };
      if (!configExists || !keyConfigured) {
        return { config_exists: configExists, api_key_configured: keyConfigured, server_id: "", model: "", version: APP_VERSION, can_self_update: SELF_UPDATE, ...gate };
      }
      const pong = await waitForPong();
      const sessions = await listSessions();
      // P4 slice 2：启动恢复打开会话（gui_state.json → 重开连接 + resume 重订阅）。
      // 这里**不**把 `sessions` 交给它当白名单：那是家目录这一个 agent 的列表（issue #3350）。
      await restoreOpenSessions();
      return {
        config_exists: true,
        api_key_configured: true,
        server_id: pong?.identity?.instance_id || "",
        model: pong?.model || "",
        // 生效的图片能力，不是 profile 里的声明值（rant 2026-09-17T16:53:02）：
        // daemon 在 pong 里报的是它实际依据的值，切换模型 / 热重载都会移动它。
        // 声明值仍由设置面板编辑；这里给界面一个"现在到底是什么"的读数。
        vision: typeof pong?.vision === "boolean" ? pong.vision : null,
        // G19：init 透传演化计数（waitForPong 已消耗 pong）。No pong, no count:
        // `null` says "not read", 0 would claim the daemon has never evolved.
        evolution_count: pong?.evolution_count ?? null,
        current_version: pong?.current_version || "", // rant 18:30:57：进程实际运行版本（升级横幅对比基准；14:38:27 起为内存版本）
        // Rant 2026-11-22T13:43:13：升级横幅原先只有心跳一个生产者，而心跳没启动时
        // 横幅一次都不出现（实测：磁盘 0.3.73、进程 0.3.72、日志里没有 heartbeat
        // started）。这里让开局这次读数也带上磁盘版本，由 applyInit 设同一个横幅——
        // 定时器缺席最多让横幅晚到，不再让它缺席。
        installed_version: pong?.installed_version || "",
        // issue #3212：远端最新版是第三个版本号，与"进程在跑的"和"磁盘上装的"都不同。
        // 只在确实问过一次之后才有值；为 null 表示没问过，不等于"已是最新"。
        latest_release: pong?.latest_release ?? null,
        can_self_update: SELF_UPDATE,
        version: APP_VERSION, // WorkBuddy P3：版本号随 package.json 走（此前 renderer 硬编码 v0.2.7）
        sessions,
        open_sessions: openSessionsList(),
        // One name for this fact across every carrier (rant 2026-11-18T18:41:06):
        // `emrg:getOpenSessions`' return, the `open_sessions` broadcast and
        // `gui_state.json` all say `activeSid`; this one said `active_sid`, so the
        // renderer read a field no other carrier sent and adopted nothing. Absent
        // means "not reported", `null` means "none" — they are not the same answer.
        activeSid: currentSessionId, // P4 slice 2：恢复后的激活会话（renderer 直接采用）
        ...gate,
      };
    });

    ipcMain.handle("emrg:sendMessage", async (_e, { sessionId, text, requestId, sandbox, images }) => {
      if (!validateSessionId(sessionId)) throw new Error("invalid session_id");
      if (!validateText(text)) throw new Error("invalid text");
      if (!validateImages(images)) throw new Error("invalid images"); // rant 2026-09-02T15:23:53
      if (requestId !== undefined && (typeof requestId !== "string" || requestId.length < 8 || requestId.length > 64)) {
        throw new Error("invalid request_id"); // G143：renderer 预生成 id 的格式护栏
      }
      // P2：每会话独立连接——首条消息前自动打开（新会话不 resume，daemon 隐式订阅）
      // P5 slice 2：cwd 取该会话所属项目（跨项目会话用其项目路径，非全局 projectDir）
      // issue #2484：候选 cwd 先交给 daemon 判定 —— 它说 index 就以它为准（那是事实），
      // 说 unknown 或问不到才用调用方给的 projectPath，最后才退回本地索引推断。
      let sessionCwd = sessionCommandCwd(sessionId);
      let conn = connManager?.get(sessionId);
      if (!conn || !conn.connected) {
        // issue #2484：这次打开带 resume:false，daemon 的幽灵会话校验
        // （_handle_resume_session：meta 缺失/0 消息时按全局索引核对 cwd）没有机会跑，
        // 随后的 sendTask 就把这里的 cwd 交给了 daemon 的取/建路径。所以打开前先问准。
        const asked = isRemoteSessionId(sessionId)
          ? null
          : await askSessionCwd(sessionId, DEFAULT_CWD);
        if (asked) sessionCwd = asked;
        conn = await openSession(sessionId, sessionCwd, { resume: false });
      }
      // One line per operation, each naming its session (rant 2026-11-18T18:41:06,
      // item 10): switching already logged its own, and these five were silent, so a
      // record of what happened to which session could not be reconstructed from the
      // log at all.
      logger.info(`[gui:send] sid=${sessionId} chars=${text.length} images=${Array.isArray(images) ? images.length : 0}`);
      // 宿主 2026-12-15：远程会话的图，记录里写的是那台机器上的路径（那条消息就是那边的
      // daemon 读的）；界面手里是本机副本的路径（`emrg:saveImage` 给它的那条），发出去之前换回去。
      const recordImages = Array.isArray(images)
        ? images.map((it) => ({ ...it, path: remoteImages.recordPathFor(it.path) }))
        : images ?? null;
      markSessionActive(sessionId); // P4：发送 = 会话活动 → lastActive + 持久化
      let rid;
      try {
        // G143：renderer 预生成 requestId（send 前标记自有流，消除 IPC 往返竞态窗口）
        // Rant 2026-08-20T18:18：sandbox 档位（read-only / workspace-write / danger-full-access）
        // G65：conn.sendTask 内部标记 ownStream（每连接独立锁）
        // rant 2026-09-02T15:23:53：images 透传（daemon_client.sendTask 早已支持）
        rid = conn.sendTask({ sessionId, cwd: sessionCwd, prompt: text, requestId, sandbox, images: recordImages });
      } catch (e) {
        conn._releaseOwnStream(); // sendTask 抛异常（ws.send 失败）→ 释放锁，防 G65 锁泄漏
        throw e;
      }
      return { ok: true, requestId: rid }; // G124：回传 requestId → renderer 识别自有流
    });

    // rant 2026-09-02T15:23:53：图片落盘——<projectRoot>/.emrg/sessions/<sid>/images/
    // {safeLabel}_{hash8}.{ext}（TUI 同款命名约定：label 清洗 + 8-hex hash 前缀，
    // 同图重复粘贴去重）。⚠️ 哈希算法与 TUI 不同：TUI 用 Python blake2b(digest_size=4)，
    // GUI 用 sha256 前 8 hex —— 两端同字节的文件名 hash 不同（同一图在 TUI/GUI 各贴
    // 一次会各存一份，功能无碍，仅存储），GUI 自身去重自洽（同字节 → 同文件名 → 跳过写盘）。
    //
    /**
     * `<root>/.emrg/sessions/<id>` 的**唯一**构造点。
     *
     * 三个调用方共用同一个会话目录：图片与任意文件落盘到它下面的子目录，右栏的会话文件树要它的根。
     * 路径只能有一份拼法——`tests/test_session.py` 钉住 GUI 侧「整个 Electron 客户端里只有一处
     * 拼出这段路径」，与 Python 侧由单一 producer 产出的那条规则对齐。它们共享文件系统、不共享
     * 运行时，所以这里不可能调用 Python 那份，能做的是不要出现第二份。
     *
     * 根并不总是同一个：会话目录可能建在项目里（`<cwd>/.emrg/sessions/<id>`），也可能是 home 级
     * 的（`~/.emrg/sessions/<id>`）。所以根由调用方给，**拼法**留在这里。
     */
    function sessionDir(root, sessionId) {
      return path.join(root, ".emrg", "sessions", sessionId);
    }

    function sessionSubdir(sessionId, sub) {
      const projectRoot = resolveSessionCwd(sessionId) || DEFAULT_CWD;
      return path.join(sessionDir(projectRoot, sessionId), sub);
    }

    // ⚠️ 算法只能从**打包运行时**支持的摘要里选，不能从开发机上的 node 选（issue #2363）：
    // Electron 自带的 Node 编译在 BoringSSL 上，它报的摘要是 md4/md5/ripemd160/sha1/
    // sha224/sha256/sha384/sha512/sha512-256，**没有 blake2b**。这里原本用 blake2b512，
    // 开发机的 node 有它就全绿，而打包版每次调用都抛 `Digest method not supported`
    // —— 图片输入因此从未成功过一次。改了算法只要保住「同字节 → 同文件名」这条去重性质
    // 即可，那是这个 hash 唯一的职责。守卫：test/image-hash.test.js。
    ipcMain.handle("emrg:saveImage", async (_e, { sessionId, data, label, mime } = {}) => {
      // 每次拒绝都留一行日志（rant 2026-09-30T09:35:04 要求 3）：此前被 throw 拒绝时
      // 一行都不写，于是「IPC 从未被走到」与「走到了但被拒」在日志里完全无法区分
      const refuse = (why) => {
        logger.warn(`[gui:saveImage] refused: ${why}`);
        throw new Error(why);
      };
      if (!validateSessionId(sessionId)) refuse("invalid session_id");
      // 没有大小上限（宿主 2026-12-04T10:05:35「也不要有上限」）：这条路只在拿不到真实路径时
      // 才走（剪贴板里的图），拒绝一个宿主真想贴的图没有意义。
      if (typeof data !== "string" || !data) refuse("invalid image data");
      if (typeof label !== "string" || !label || label.length > 200) refuse("invalid label");
      const mm = /^image\/([\w.+-]+)$/.exec(mime || "image/png");
      if (!mm) refuse("invalid mime");
      // 扩展名白名单（与 Composer SUPPORTED_IMAGE_MIME 一致）
      const EXT_BY_SUB = { png: "png", jpeg: "jpg", gif: "gif", webp: "webp", bmp: "bmp", "svg+xml": "svg" };
      const ext = EXT_BY_SUB[mm[1].toLowerCase()];
      if (!ext) refuse(`unsupported image type ${mm[1].toLowerCase()}`);
      const buf = Buffer.from(data, "base64");
      if (buf.length === 0) refuse("invalid image data");
      // 宿主 2026-12-15「打开 remote session 后无法粘贴图片」：远程会话的 cwd 是另一台机器
      // 的路径，`sessionSubdir` 拼出的目录本机建不出来（日志里就是那条
      // `mkdir 'C:\Users\...\sessions\remote|.../images'` → ENOENT），而真正读这张图的是
      // 拥有该会话的 daemon。所以字节交给它落盘，本机只留一份用来显示的副本。
      if (isRemoteSessionId(sessionId)) {
        const conn = connManager?.get(sessionId) || activeConn();
        if (!conn || !conn.connected) refuse("daemon not connected");
        try {
          const saved = await remoteImages.save({
            sessionId,
            data,
            label,
            mime: `image/${mm[1].toLowerCase()}`,
            sendCommand: (type, body) => conn.sendCommandAndWait(type, body, 20000),
          });
          logger.info(`[gui:saveImage] sid=${sessionId} remote, local copy ${path.basename(saved.path)} (${buf.length} bytes)`);
          return saved;
        } catch (e) {
          refuse(e && e.message ? e.message : String(e));
        }
      }
      const imagesDir = sessionSubdir(sessionId, "images");
      fs.mkdirSync(imagesDir, { recursive: true });
      // 文件名字面清洗镜像 TUI safe_label（. 保留以便 .png 类后缀友好，去尾部 ._）
      const safeLabel = label.replace(/[^a-zA-Z0-9._-]/g, "_").slice(0, 40).replace(/[._]+$/, "") || "image";
      const h = crypto.createHash("sha256").update(buf).digest("hex").slice(0, 8);
      const filename = `${safeLabel}_${h}.${ext}`;
      const finalPath = path.join(imagesDir, filename);
      if (!fs.existsSync(finalPath)) fs.writeFileSync(finalPath, buf); // 同名去重
      logger.info(`[gui:saveImage] sid=${sessionId} ${filename} (${buf.length} bytes)`);
      // `id` = 文件名去掉扩展名，就是能找到这张图的那串字（宿主 2026-12-28T16:36：
      // 「生成唯一的id能找到这个图片」）。渲染层把它放进正文占位符，消息里那个
      // `[📷 image_039d5272]` 于是自己指得回会话 `images/` 下的那份文件。
      return { path: finalPath, mime: `image/${mm[1].toLowerCase()}`, id: `${safeLabel}_${h}` };
    });

    // 任意文件附件（issue #2920）：与 `emrg:saveImage` 同一条落盘路径、同一套命名与去重，
    // 落点从 `images/` 换成 `files/`。
    //
    // 分成两个 IPC 而不是一个，是因为两端**拿到的东西不一样**：图片的落盘结果要变成 vision
    // 内容随消息发给模型（`images[]`），其它文件只是一段路径文字，模型自己用 read 工具去读。
    // 一个 handler 既返回 mime 又返回路径、由调用方猜哪一半有用，是把两种语义压进一个字段。
    //
    // 这里留下的是拿不到真实路径时的兜底，并且**没有大小上限**：上限曾按 base64 字符数
    // 写死 28,000,000（≈21MB 原文件），于是 21MB 以上的附件每次都只收到一句
    // `invalid file data`——宿主一个 11.5MB 的 .mov 能落盘，稍大一点的就永远不行，界面
    // 上一句人话都没有（宿主 2026-12-04 连试 5 次）。上限不是安全边界：真正该做的是
    // 让文件走下面那条按路径复制的路，而不是替宿主决定他的文件太大。
    ipcMain.handle("emrg:saveFile", async (_e, { sessionId, data, name, mime } = {}) => {
      const refuse = (why) => {
        logger.warn(`[gui:saveFile] refused: ${why}`);
        throw new Error(why);
      };
      if (!validateSessionId(sessionId)) refuse("invalid session_id");
      if (typeof data !== "string" || !data) refuse("no file data reached the main process");
      if (typeof name !== "string" || !name || name.length > 200) refuse("invalid file name");
      if (mime !== undefined && (typeof mime !== "string" || mime.length > 200)) refuse("invalid mime");
      // 宿主 2026-12-16：远程会话的附件存到拥有它的那台机器（见 remote-image.js 的
      // saveAttachment），本机不写这份字节。
      if (isRemoteSessionId(sessionId)) {
        try {
          return await forwardAttachmentToRemote(sessionId, Buffer.from(data, "base64"), name);
        } catch (e) {
          refuse(e && e.message ? e.message : String(e));
        }
      }
      let saved;
      try {
        saved = saveAttachment({ data, dir: sessionSubdir(sessionId, "files"), name });
      } catch (e) {
        refuse(e && e.message ? e.message : String(e));
      }
      logger.info(`[gui:saveFile] sid=${sessionId} ${path.basename(saved.path)} (${saved.bytes} bytes)`);
      return { path: saved.path };
    });

    // 附件落盘的主线（宿主 2026-12-04T10:05:35「不走base64, 也不要有上限」）：渲染层
    // 交上来的是磁盘上的**真实路径**（preload 的 `filePath` → Electron 的
    // `webUtils.getPathForFile`），主进程按路径复制进会话目录。于是 11.5MB 的 .mov 与
    // 3KB 的 txt 走同一条路，renderer 里既不出现 base64 也不出现整份文件——没有上限可言。
    ipcMain.handle("emrg:saveFilePath", async (_e, { sessionId, path: src, name, mime } = {}) => {
      const refuse = (why) => {
        logger.warn(`[gui:saveFilePath] refused: ${why}`);
        throw new Error(why);
      };
      if (!validateSessionId(sessionId)) refuse("invalid session_id");
      if (typeof src !== "string" || !src || !path.isAbsolute(src)) refuse("no file path for this attachment");
      if (name !== undefined && (typeof name !== "string" || name.length > 200)) refuse("invalid file name");
      if (mime !== undefined && (typeof mime !== "string" || mime.length > 200)) refuse("invalid mime");
      // 宿主 2026-12-16：远程会话里拖进来的文件发给那台机器。此前它按本机路径存进
      // `<cwd>/.emrg/sessions/remote|…/files/`，跑这一轮的 daemon 在另一台机器上，
      // 读到的是 No such file or directory。
      if (isRemoteSessionId(sessionId)) {
        let buf;
        try {
          const st = fs.statSync(src);
          if (!st.isFile()) refuse("not a regular file");
          buf = fs.readFileSync(src);
        } catch (e) {
          refuse(e && e.code === "ENOENT" ? `the file is gone from disk: ${path.basename(src)}` : String(e && e.message ? e.message : e));
        }
        try {
          return await forwardAttachmentToRemote(sessionId, buf, name || path.basename(src));
        } catch (e) {
          refuse(e && e.message ? e.message : String(e));
        }
      }
      let saved;
      try {
        saved = saveAttachmentFromPath({ src, dir: sessionSubdir(sessionId, "files"), name });
      } catch (e) {
        const why = e && e.message ? e.message : String(e);
        refuse(e && e.code === "ENOENT" ? `the file is gone from disk: ${path.basename(src)}` : why);
      }
      logger.info(
        `[gui:saveFilePath] sid=${sessionId} ${path.basename(saved.path)} (${saved.bytes} bytes) from ${src}` +
          (saved.deduped ? " [deduped]" : ""),
      );
      return { path: saved.path };
    });

    // 宿主 2026-11-25T18:17:18：聊天区里的图能点开之后，「另存一份」与「在文件夹中显示」
    // 这两步只能落在主进程 —— renderer 既没有 file system 也没有 shell。
    //
    // 两个 handler 都只接受**绝对路径**：路径就是记录里 `images[].path` 那一项，源文件
    // 已经在会话的 images/ 下，这里不猜目录、不重命名、不复制到别处（去重命名是落盘那一侧
    // 的职责，两个入口各造一套名字迟早会分叉）。
    ipcMain.handle("emrg:saveImageCopy", async (_e, { path: src } = {}) => {
      if (typeof src !== "string" || !path.isAbsolute(src)) throw new Error("invalid image path");
      if (!fs.existsSync(src)) throw new Error("the image is gone from disk");
      const res = await dialog.showSaveDialog(win, { defaultPath: path.basename(src) });
      if (res.canceled || !res.filePath) return { saved: false };
      fs.copyFileSync(src, res.filePath);
      logger.info(`[gui:saveImageCopy] ${src} -> ${res.filePath}`);
      return { saved: true, path: res.filePath };
    });

    ipcMain.handle("emrg:revealPath", async (_e, { path: src } = {}) => {
      if (typeof src !== "string" || !path.isAbsolute(src)) throw new Error("invalid path");
      if (!fs.existsSync(src)) throw new Error("the file is gone from disk");
      shell.showItemInFolder(src);
      return { ok: true };
    });

    // rant 2026-09-30T09:35:04 要求 4：「系统给的图不受白名单所限」。
    //
    // macOS 把菜单栏、截图工具给的图声明为 `image/tiff`，而 renderer 不能解码 TIFF
    // （Chromium 只出 png/jpeg/gif/webp/bmp/svg，且 canvas 无 TIFF 解码器）—— 于是
    // 「系统给的图」在 GUI 只能被拒绝，而 TUI 能收：同一个矛盾。转换必须发生在有
    // NSImage 的一侧，TUI 的做法是向 macOS 要 `«class PNGf»`
    // （`emrg/client/app.py::_extract_clipboard_image`），这里是同一个动作 ——
    // Electron 的 `clipboard.readImage()` 经 NSImage 解码，`toPNG()` 重新编码。
    // 此后白名单只是「不必转换就能直接收」的快路径，不再是「系统给什么」的边界。
    //
    // 读剪贴板失败/为空都返回 null 并留一行日志：renderer 会把它变成输入框旁的可见
    // 提示（要求 3），所以「剪贴板里没有图」与「读失败」在日志里也分得开。
    ipcMain.handle("emrg:readClipboardImage", async () => {
      try {
        const img = clipboard.readImage();
        if (!img || img.isEmpty()) {
          logger.info("[gui:readClipboardImage] empty: the clipboard holds no image");
          return null;
        }
        const buf = img.toPNG();
        if (!buf || buf.length === 0) {
          logger.warn("[gui:readClipboardImage] refused: the clipboard image converted to 0 bytes");
          return null;
        }
        const size = img.getSize();
        logger.info(`[gui:readClipboardImage] ${buf.length} bytes as PNG (${size.width}x${size.height})`);
        return { data: buf.toString("base64"), mime: "image/png", name: "clipboard.png" };
      } catch (e) {
        const why = e && e.message ? e.message : String(e);
        logger.warn(`[gui:readClipboardImage] refused: ${why}`);
        throw new Error(`clipboard image unavailable: ${why}`);
      }
    });

    ipcMain.handle("emrg:listSessions", async () => listSessions());

    // Rant 2026-08-21T12:44:34：一键"重启生效"。旧实现只发 shutdown —— daemon 会被
    // TUI 客户端拉回（TUI 断线自动重连+自动 spawn，emrg/client/app.py:378-394），
    // 而 GUI 自己永不重连（实证 emrg-gui.log 11:41：杀 daemon 后 36 分钟无重连，
    // 状态栏绿点假象 + "daemon not connected"）。
    // 新实现：spawn `python -m emrg._stop_all --skip-gui` —— 复用全链路 stop
    // （顺序 GUI→TUI→daemon，客户端先死不会重拉 daemon；--skip-gui 跳过 stop_gui，
    // 否则 taskkill /IM EMRG.exe / ps-scan EMRG.app 会杀掉 GUI 主进程本身，
    // relaunch 永不执行）→ 等 exit 0 → GUI 自己 app.relaunch() + app.exit(0) →
    // 新 GUI 进程启动 → ensureDaemon 用新安装代码 spawn 新 daemon。TUI 不需要感知
    // 重启（直接被杀，不会进重连循环）。
    // 打包模式：宿主 PATH python3 无 `emrg` 可导入 → 用安装版运行时 python +
    // PYTHONPATH（daemon_client 的 installedPython/installedPythonPath）。
    //
    // #3172：打包与否由 main 进程自己说（app.isPackaged），不再借连接对象的
    // `_isPackaged`——没连上 daemon 时 dc 是 null，旧写法把整条重启链降级成宿主
    // PATH 的 python3（无 PYTHONPATH），于是宿主 2026-11-23 点「重启生效」得到
    // `ModuleNotFoundError: No module named 'emrg'`。解析也不再看连接对象，路径
    // 只有一处推导（daemon_client.installedPrefix：`~/.emrg/global/install` 优先，
    // 分家前的 `~/.emrg/install` 次之）。
    ipcMain.handle("emrg:restartDaemon", async () => {
      const dc = connManager?.daemonConn();
      const packaged = app.isPackaged;
      const python = packaged ? installedPython() : (dc?._findPython() || "python3");
      const spawnOpts = {
        cwd: os.homedir(),
        stdio: ["ignore", "ignore", "pipe"],
      };
      if (packaged) spawnOpts.env = { ...process.env, PYTHONPATH: installedPythonPath() };
      if (process.platform === "win32") spawnOpts.windowsHide = true; // 防黑窗（源码模式同 G68）
      const result = await new Promise((resolve) => {
        const child = spawn(python, ["-m", "emrg._stop_all", "--skip-gui"], spawnOpts);
        let err = "";
        child.stderr?.on("data", (d) => { err += String(d); });
        child.on("error", (e) => resolve({ ok: false, error: `spawn failed: ${e.message}` }));
        child.on("close", (code) => resolve(
          code === 0
            ? { ok: true }
            : { ok: false, error: `stop_all exit ${code}: ${err.slice(-500)}` }
        ));
      });
      if (!result.ok) throw new Error(result.error);
      app.relaunch(); // 新 GUI 进程启动 → ensureDaemon 用新安装代码 spawn 新 daemon
      app.exit(0);
      return { ok: true };
    });

    // 升级横幅重启（rant 2026-08-27T21:54:51 旧决策 → 2026-09-01T20:09:41 更正）：
    // 旧实现仅重启 GUI 进程本身（relaunchGui），绝不触碰 daemon —— 但 daemon 内存
    // _run_version 不更新 → 心跳持续报 installed≠current → 横幅死循环、版本显示
    // 永远落后。更正：升级横幅按钮改调 emrg:restartDaemon（完整 stop 链 + GUI relaunch
    // + 新 daemon）。relaunchGui 保留仅为其他"仅重启外壳"场景（无版本更新诉求）。
    ipcMain.handle("emrg:relaunchGui", async () => {
      app.relaunch();
      app.exit(0);
      return { ok: true };
    });

    ipcMain.handle("emrg:switchSession", async (_e, { sessionId, projectPath } = {}) => {
      logger.info(`[gui:switch] REQUEST sid=${sessionId} projectPath=${projectPath}`);
      if (!validateSessionId(sessionId)) {
        logger.warn(`[gui:switch] REJECT invalid session_id=${sessionId}`);
        throw new Error("invalid session_id");
      }
      // P6（rant 15:07:19 边界）：projectPath 校验（跨项目打开时传项目路径）
      if (projectPath !== undefined && (typeof projectPath !== "string" || !projectPath.trim())) {
        logger.warn(`[gui:switch] REJECT invalid agent path=${projectPath}`);
        throw new Error("invalid agent path");
      }
      // 上限 20（issue #3022）：打开第 21 条时挤掉「最久没有活动」的那一条，不再拒绝。
      // 旧规则（rant 15:07:19）是「提示不自动关」；新要求是「只挤掉最久无活动的一条，
      // 其余行一个都不许挪位」。后者更晚，而且给出了具体替代，所以拒绝在这里退场。
      // 挤出落在 touchOpenSession：只有那里知道条目与连接的对应关系，能连带关掉连接。
      // 切会话不再因「当前会话仍在流式」而拒绝（issue #2637）：切走只打开/复用**目标**
      // 会话的连接，旧连接原样保留（见下方 openSession 之后的 P4 注释），所以一个正在
      // 生成的回合不受切换影响。真正会切断回合的是主动关闭——`ConnManager.close()`
      // 先发 cancel 再断 ws，那条路径不变。
      const prevSid = currentSessionId;
      logger.info(`[gui:switch] prevSid=${prevSid} → target=${sessionId}, openSessions.size=${openSessions.size}`);
      // 宿主 2026-12-18：切换一开始就把当前会话指向目标。openSession 里每一次
      // touchOpenSession 都会广播一条 open_sessions，而那条广播带的 activeSid 只能是
      // 目标——带着正在离开的那一条，renderer 就收到「后台当前会话还是旧会话」，把屏幕
      // 切回去，两边互相盖，形成无用户操作的来回切换。失败时下面回滚到 prevSid。
      currentSessionId = sessionId;
      // G110：切会话清空旧连接分组缓存（含 timer），防广播"幽灵"残留
      connManager?.get(prevSid)?.clearGroups();
      // P5 slice 2：跨项目打开——用该项目路径 resume（非全局 projectDir）
      // Rant 2026-08-25T17:38:56 根因 2：fallback 链去掉 DEFAULT_CWD——未知会话
      // 交 daemon not_found 处理（下方已有 fallback 到最近会话），绝不隐式回退
      // homedir 误建幽灵会话。
      // issue #2484：先问 daemon「这个会话在哪个项目」，再退回本地推断。
      // 顺序即优先级：daemon 的 index 答案是事实，projectPath 是调用方的候选，
      // 本地索引读不到才轮到它 —— 三者都没有就交 null 给 daemon 回 not_found，
      // 绝不隐式回退 homedir（那正是幽灵会话的来源）。
      // Host, 2026-12-17: a remote conversation's directory is on the machine that owns
      // it, and asking this daemon costs the full 3-second timeout every time (measured
      // 13:54:09.572 → 13:54:12.578, exactly 3.006 s, on every remote switch — the frame
      // is carried to the other machine and never answered here). The tunnel fills the
      // cwd it needs, so the ask is skipped for a remote id and the switch is as instant
      // as a local one.
      const asked = isRemoteSessionId(sessionId)
        ? null
        : await askSessionCwd(sessionId, projectPath || DEFAULT_CWD);
      // 宿主 2026-12-16：远程会话的目录在另一台机器上，本机查不到是常态 —
      // `resolve_session_cwd` 超时（3 秒）或本地索引里没有 `remote|…` 这一行时它就是
      // null，而 `touchOpenSession` 会拿它拼路径（`path.basename(null)` →
      // `ERR_INVALID_ARG_TYPE`），于是切换整个失败。对端的目录由隧道自己填
      // （`TunnelSocket._with_cwd`），空串就够；本地会话仍交 null —— 那是让 daemon
      // 回 not_found 的既有契约，不回退 homedir。
      const found = asked || projectPath || resolveSessionCwd(sessionId);
      const targetPath = found || (isRemoteSessionId(sessionId) ? "" : null);
      logger.info(`[gui:switch] openSession start sid=${sessionId} targetPath=${targetPath} asked=${asked}`);
      try {
        await openSession(sessionId, targetPath); // 打开（新）会话连接 + resume_session 自动订阅
        logger.info(`[gui:switch] openSession OK sid=${sessionId} targetPath=${targetPath}`);
      } catch (e) {
        logger.error(`[gui:switch] openSession FAILED sid=${sessionId} targetPath=${targetPath}`, e);
        // 目标没打开：上面预置的当前会话必须回滚成离开的那一条（或 null），并广播这条
        // 真相。留着预置值，renderer 下一次广播就会收到一个并不存在的激活会话。
        currentSessionId = prevSid;
        broadcastOpenSessions();
        // G106：被动删除恢复——resume error → 刷新列表 + 切最近
        if (/not found|error/i.test(e.message)) {
          connManager?.close(sessionId); // 防御：失败连接已由 open 内部关闭
          logger.warn(`[gui:switch] session not found — falling back to recent sid=${sessionId}`);
          return listSessions().then((sessions) => {
            const next = sessions[0]?.session_id || null;
            return { error: "session_not_found", sessions, next_session: next };
          });
        }
        throw e;
      }
      currentSessionId = sessionId;
      // P4（rant 15:07:19）：多会话保持——切走**不再关闭**旧会话连接（浏览器 tab
      // 效果：切回继续生成/看现场）。关闭走 emrg:closeSession（P4 slice 2 侧边栏）。
      markSessionActive(sessionId); // 更新 lastActive + activeSid 防抖写盘
      logger.info(`[gui:switch] DONE sid=${sessionId} currentSessionId=${currentSessionId}`);
      return {};
    });

    ipcMain.handle("emrg:deleteSession", async (_e, { sessionId }) => {
      if (!validateSessionId(sessionId)) throw new Error("invalid session_id");
      await requireConn().sendCommandAndWait("delete_session", { session_id: sessionId, cwd: sessionCommandCwd(sessionId) }, 5000);
      logger.info(`[gui:delete] sid=${sessionId}`); // item 10
      remoteRoots.delete(sessionId); // 会话没了，它答回的根跟着作废（宿主 2026-12-19）
      connManager?.close(sessionId); // P2：删除会话 → 关闭该会话连接（若打开）
      openSessions.delete(sessionId); // P4：删除（删数据）→ 一并移出打开会话簿记
      schedulePersistGuiState();
      broadcastOpenSessions();
      return { ok: true };
    });

    ipcMain.handle("emrg:renameSession", async (_e, { sessionId, title }) => {
      if (!validateSessionId(sessionId)) throw new Error("invalid session_id");
      const clean = String(title || "").trim().slice(0, 80); // 截断超长标题
      if (!clean) throw new Error("empty title");
      const frame = await requireConn().sendCommandAndWait("rename_session", { session_id: sessionId, cwd: sessionCommandCwd(sessionId), title: clean }, 5000);
      logger.info(`[gui:rename] sid=${sessionId} title=${frame.title || clean}`); // item 10
      // 跨项目会话重命名成功后立即同步侧边栏标题（rant 12:01:44）
      const v = openSessions.get(sessionId);
      if (v) {
        v.title = frame.title || clean;
        broadcastOpenSessions();
      }
      return { ok: true, title: frame.title || clean };
    });

    // P4（rant 15:07:19）：关闭会话 = 断开连接 + 移除 + 持久化，**保留磁盘数据**
    // （与 delete_session 区分：关闭留数据 / 删除删数据）。
    ipcMain.handle("emrg:closeSession", async (_e, { sessionId }) => {
      if (!validateSessionId(sessionId)) throw new Error("invalid session_id");
      return closeSession(sessionId);
    });

    // P4：跨项目打开会话列表（侧边栏数据源，slice 2 消费）
    ipcMain.handle("emrg:getOpenSessions", async () => ({
      openSessions: openSessionsList(),
      activeSid: currentSessionId,
    }));

    // issue #3022：侧边栏拖拽调序。顺序只有一个真源（主进程），拖完立刻落盘；
    // 渲染层收到广播就照新顺序画，自己不排第二次。
    ipcMain.handle("emrg:reorderOpenSessions", async (_e, { sids } = {}) => {
      if (!Array.isArray(sids) || sids.some((sid) => !validateSessionId(sid))) {
        throw new Error("invalid sids");
      }
      applyOpenOrder(reorderOpenSessions(openSessionsList(), sids));
      schedulePersistGuiState();
      broadcastOpenSessions();
      return { openSessions: openSessionsList(), activeSid: currentSessionId };
    });

    ipcMain.handle("emrg:newSession", async (_e, { projectPath } = {}) => {
      // P6（rant 15:07:19 边界）：projectPath 校验（新建会话指定项目时）
      if (projectPath !== undefined && (typeof projectPath !== "string" || !projectPath.trim())) {
        throw new Error("invalid agent path");
      }
      // G14/G81：本地生成 session_id（无 new_session 消息）
      const sid = generateSessionId();
      // 同步 main 侧会话状态：重连后 resume 正确会话（G41）
      currentSessionId = sid;
      // P5 slice 2：新会话指定项目 → 先记簿记（发送时用其 cwd 建连接）
      if (projectPath) touchOpenSession(sid, projectPath);
      // P4：新会话在首条消息前不建连接（sendMessage 自动 open）——此处仅标记激活
      // 并刷新持久化（activeSid 前进；openSessions 条目随 openSession 落簿记）
      schedulePersistGuiState();
      broadcastOpenSessions();
      return { session_id: sid };
    });

    ipcMain.handle("emrg:clearSession", async (_e, { sessionId }) => {
      // GUI / 指令 P1：/clear — 清空当前会话（daemon 协议 clear_session 已存在）
      if (!validateSessionId(sessionId)) throw new Error("invalid session_id");
      await requireConn().sendCommandAndWait("clear_session", { session_id: sessionId, cwd: sessionCommandCwd(sessionId) }, 5000);
      return { ok: true };
    });

    ipcMain.handle("emrg:compactSession", async (_e, { sessionId }) => {
      // GUI / 指令 P1：/compact — 压缩当前会话历史（daemon 协议 compact 已存在）
      if (!validateSessionId(sessionId)) throw new Error("invalid session_id");
      const frame = await requireConn().sendCommandAndWait("compact", { session_id: sessionId, cwd: sessionCommandCwd(sessionId) }, 5000);
      // 回执里的 `messages_compacted` 决定渲染层说什么（`DialogHost` 的 `/compact`）：
      // 真压了，还是没有可压缩的消息 —— 只回 `{ok:true}` 的话这两件事分不开。
      return {
        ok: !frame?.error,
        messages_compacted: frame?.messages_compacted ?? null,
        ...(frame?.error ? { error: String(frame.error) } : {}),
      };
    });

    ipcMain.handle("emrg:respondApproval", async (_e, { sessionId, requestId, approved } = {}) => {
      // The GUI's half of the approval channel (rant
      // 2026-09-29T15:52:38.987951+08:00, requirement 1). Written through the
      // session's own connection so the answer reaches the daemon on the
      // session whose call is waiting; a bare boolean is sent, because the
      // daemon's reader treats anything it cannot map as a refusal.
      if (!validateSessionId(sessionId)) throw new Error("invalid session_id");
      if (!requestId) throw new Error("invalid request_id");
      await requireConn().sendCommand("approval_response", {
        session_id: sessionId,
        request_id: String(requestId),
        approved: approved === true,
      });
      return { ok: true };
    });

    ipcMain.handle("emrg:listHistory", async (_e, { sessionId, limit, offset, includeAssistant, includeRecords, beforeIndex } = {}) => {
      // GUI / 指令 P2：/rewind + rant 14:15:12 历史按需加载（limit/offset 可选）
      if (!validateSessionId(sessionId)) throw new Error("invalid session_id");
      // Rant 2026-08-25T17:38:56 根因 1（P0）：历史/记忆命令的 cwd 必须取会话真实
      // 项目路径——硬编码 DEFAULT_CWD 使所有 GUI 会话从 ~/.emrg/sessions/ 读取 → 空历史。
      const payload = { session_id: sessionId, cwd: sessionCommandCwd(sessionId) };
      if (limit != null) payload.limit = limit;
      if (offset != null) payload.offset = offset;
      // Rant 2026-09-02T10:03:29：includeAssistant=true（历史加载）→ daemon 同时返回
      // user + assistant 消息；缺省（/rewind 弹窗）保持 user-only 向后兼容。
      if (includeAssistant != null) payload.include_assistant = includeAssistant;
      // Rant 2026-09-20T18:58:44（GUI 回放一致性）：历史加载改问 `include_records` ——
      // 完整有序的记录序列（含 tool_result、含只带 tool_calls 的助手记录，每条带
      // record_index，且不含 preview 截断）；游标同步改为绝对 record_index
      // （`before_index`），因为 offset 是从最新往回数的，翻页间来了新消息窗口就平移。
      if (includeRecords != null) payload.include_records = includeRecords;
      if (beforeIndex != null) payload.before_index = beforeIndex;
      const frame = await requireConn().sendCommandAndWait("list_history", payload, 5000);
      // 宿主 2026-12-15：远程会话的历史图片记在那台机器上，本机打不开——取回字节写进缓存，
      // 每条的 `images[].path` 换成这台机器的副本路径，渲染层照旧画 `file://` 路径。
      const messages = await remoteImages.localize({
        sessionId,
        messages: frame.messages || [],
        sendCommand: (type, body) => requireConn().sendCommandAndWait(type, body, 20000),
      });
      return { messages, hasMore: !!frame.has_more };
    });

    ipcMain.handle("emrg:localizeImages", async (_e, { sessionId, paths } = {}) => {
      // 宿主 2026-12-26：远程会话正在流式输出的答复不经过 `emrg:listHistory`，而它正文里
      // 嵌的 `![…](/abs/path.png)` 同样是那台机器上的路径（历史那半边已修，实时那半边没有）。
      // 答复收尾后渲染层把正文里找到的绝对路径递过来，这里取回字节写进本机缓存，答回
      // `{ 远程路径: 本机副本路径 }`；取不回的那条不出现在答案里（渲染层原样留下）。
      if (!validateSessionId(sessionId)) throw new Error("invalid session_id");
      if (!isRemoteSessionId(sessionId)) return {};
      const list = (Array.isArray(paths) ? paths : [])
        .filter((p) => typeof p === "string" && p)
        .slice(0, 24);
      if (list.length === 0) return {};
      // 这条帧说的是 `sessionId` 的正文，所以用它自己的连接（`requireConn` 是当前激活的那条
      // 会话的连接——后台会话收尾时它可能不是同一条）。
      const conn = (connManager && connManager.get(sessionId)) || requireConn();
      return remoteImages.localizePaths({
        sessionId,
        paths: list,
        sendCommand: (type, body) => conn.sendCommandAndWait(type, body, 20000),
      });
    });

    ipcMain.handle("emrg:listInputHistory", async (_e, { sessionId } = {}) => {
      // Issue #2349 part 2/2 — the GUI half of the daemon-owned input history.
      //
      // The list is the *session's*, not this client's: the daemon files each prompt
      // it accepts and answers `list_input_history` from `<session_dir>/input_history.jsonl`,
      // which is what makes recall survive a client restart, a rewind, a compaction and
      // the other client. So the only thing this handler may do is ask — it holds no
      // copy, and a GUI that cached one would be recalling its own past, not the host's.
      //
      // `cwd` resolves from the session exactly as `emrg:listHistory` does (rant
      // 2026-08-25T17:38:56): a hardcoded DEFAULT_CWD reads every session from the
      // wrong agent and answers an empty list that looks like "nothing typed yet".
      if (!validateSessionId(sessionId)) throw new Error("invalid session_id");
      const payload = { session_id: sessionId, cwd: sessionCommandCwd(sessionId) };
      const frame = await requireConn().sendCommandAndWait("list_input_history", payload, 5000);
      // `entries` arrives oldest-first within the returned window (newest last), which
      // is the order the arrow keys walk; hand the renderer the texts only.
      const entries = Array.isArray(frame.entries) ? frame.entries : [];
      return {
        entries: entries.map((entry) => String((entry && entry.text) || "")).filter((text) => text !== ""),
        hasMore: !!frame.has_more,
      };
    });

    ipcMain.handle("emrg:rewindSession", async (_e, { sessionId, recordIndex }) => {
      // GUI / 指令 P2：/rewind — 回退到指定历史消息点（daemon 协议 rewind_session 已存在）
      if (!validateSessionId(sessionId)) throw new Error("invalid session_id");
      if (typeof recordIndex !== "number" || !Number.isInteger(recordIndex) || recordIndex < 0) {
        throw new Error("invalid record_index");
      }
      const frame = await requireConn().sendCommandAndWait(
        "rewind_session",
        { session_id: sessionId, cwd: sessionCommandCwd(sessionId), record_index: recordIndex },
        5000
      );
      // The requester's own answer never reaches the renderer as an event:
      // `daemon_client._classify` resolves the pending command with it and stops
      // (#2351). Forward it here so the client that did the rewind takes the same
      // path as every other client watching the session — its transcript is rebuilt
      // from the truncated history rather than patched by deleting rows.
      if (win && !win.isDestroyed()) {
        win.webContents.send("emrg:event", { type: "rewind_result", data: frame, sid: sessionId });
      }
      return { ok: true, removedCount: frame.removed_count ?? 0 };
    });

    ipcMain.handle("emrg:listMemories", async (_e, { scope = "agent", sessionId } = {}) => {
      // GUI / 指令 P3：/memory — 列出记忆（daemon list_memories → memories_list）
      // 记忆命令同样按会话真实项目取 cwd（scope=session 时用该会话，agent 时用当前会话）
      const memCwd = resolveSessionCwd(sessionId || currentSessionId) || DEFAULT_CWD;
      const params = { scope, cwd: memCwd };
      if (scope === "session") {
        if (!validateSessionId(sessionId)) throw new Error("invalid session_id");
        params.session_id = sessionId;
      }
      const frame = await requireConn().sendCommandAndWait("list_memories", params, 5000);
      return frame.memories || [];
    });

    ipcMain.handle("emrg:readMemory", async (_e, { memoryId, scope = "agent", sessionId } = {}) => {
      // GUI / 指令 P3：/memory <id> — 读取单条记忆（daemon read_memory → memory_content）
      if (typeof memoryId !== "string" || !memoryId.trim()) throw new Error("invalid memory_id");
      const params = { scope, memory_id: memoryId.trim(), cwd: resolveSessionCwd(sessionId || currentSessionId) || DEFAULT_CWD };
      if (scope === "session") {
        if (!validateSessionId(sessionId)) throw new Error("invalid session_id");
        params.session_id = sessionId;
      }
      const frame = await requireConn().sendCommandAndWait("read_memory", params, 5000);
      return frame.memory || { id: memoryId, content: "" };
    });

    // 右栏工作区面板 P1（rant 2026-08-11T12:20:35）：list_files / read_file 透传
    // 走 requireConn() = 当前会话连接天然认证；daemon list_files → files_list
    // Rant 2026-11-19T09:31:00：状态带的花费读数是最近 24 小时的滚动窗口，由 daemon
    // 记账（重启不归零）。渲染层只读这一份，不自己累加——否则窗口一关就从零开始，
    // 正是宿主不接受的那个口径。
    // Rant 2026-11-20T12:22:49 / issue #3072：同一个请求再带上当前会话，daemon 就在
    // 本机三个数旁边多回这个会话的三个数。本机那份不变；没带会话时 daemon 回「没测到」，
    // 渲染层不得拿本机数顶上。
    ipcMain.handle("emrg:usageWindow", async (_e, { sessionId } = {}) => {
      const payload = typeof sessionId === "string" && sessionId ? { session_id: sessionId } : {};
      const frame = await requireConn().sendCommandAndWait("usage_window", payload, 10000);
      if (frame.error) throw new Error(frame.error);
      const session = frame.session && typeof frame.session === "object" ? frame.session : {};
      return {
        input: frame.input ?? null,
        cache: frame.cache ?? null,
        output: frame.output ?? null,
        windowStart: frame.window_start ?? null,
        windowEnd: frame.window_end ?? null,
        session: {
          input: session.input ?? null,
          cache: session.cache ?? null,
          output: session.output ?? null,
        },
        // Rant 2026-11-20T17:30:50: the same window grouped by session, one row per
        // session plus the row whose `session` is null (volume from before rows carried a
        // session). Passed through rather than recomputed — the daemon is the ledger's
        // only reader, and a second grouping here would be a second ledger.
        groups: Array.isArray(frame.groups)
          ? frame.groups.map((g) => ({
              session: typeof g?.session === "string" && g.session ? g.session : null,
              calls: Number.isFinite(g?.calls) ? g.calls : 0,
              input: Number.isFinite(g?.input) ? g.input : null,
              cache: Number.isFinite(g?.cache) ? g.cache : null,
              output: Number.isFinite(g?.output) ? g.output : null,
            }))
          : [],
      };
    });

    ipcMain.handle("emrg:checkUpdate", async (_e, { force } = {}) => {
      // 查一次失败是**页面要渲染的一种状态**，不是异常：宿主问了一个问题，"连不上
      // GitHub" 就是它该看到的答案，并且要和仍然可见的版本号并排显示。所以 ok:false
      // 作为数据返回，只有通道本身坏了才抛。
      const frame = await requireConn().sendCommandAndWait(
        "check_update",
        force === true ? { force: true } : {},
        20000,
      );
      return {
        ok: frame.ok === true,
        error: typeof frame.error === "string" && frame.error ? frame.error : null,
        tag: typeof frame.tag === "string" ? frame.tag : null,
        version: typeof frame.version === "string" ? frame.version : null,
        publishedAt: typeof frame.published_at === "string" ? frame.published_at : null,
        checkedAt: Number.isFinite(frame.checked_at) ? frame.checked_at : null,
        cached: frame.cached === true,
        isNewer: frame.is_newer === true,
        compareVersion: typeof frame.compare_version === "string" ? frame.compare_version : "",
      };
    });

    // 宿主 2026-12-17：下载安装的进度。主进程留着这一份，界面切走再回来问一次就复原；
    // 每次推进同时推一条 `update_install` 给渲染层。
    let installProgress = null;
    function reportInstall(patch) {
      installProgress = { ...(installProgress || {}), ...patch, at: Date.now() };
      if (Array.isArray(installProgress.log) && installProgress.log.length > 200) {
        installProgress = { ...installProgress, log: installProgress.log.slice(-200) };
      }
      pushInstallProgress();
      return installProgress;
    }
    function pushInstallProgress() {
      // Its own channel, never `emrg:event`: that one is the daemon's frame stream, and a
      // second speaker on it reads as an unknown frame type to whoever is listening.
      if (win && !win.isDestroyed()) win.webContents.send("emrg:updateInstall", installProgress);
    }
    function startInstallProgress(tag, version) {
      installProgress = {
        tag, version, phase: "starting", percent: null, log: [],
        done: false, ok: null, error: null, at: Date.now(),
      };
      pushInstallProgress();
      return installProgress;
    }
    function installLog(line) {
      return reportInstall({ log: (installProgress?.log || []).concat([String(line)]) });
    }
    function installProgressPercent(got, total) {
      if (!total) return reportInstall({ percent: null });
      return reportInstall({ percent: Math.max(0, Math.min(100, Math.round((got / total) * 100))) });
    }

    // 宿主 2026-12-23：三个平台一条流程。点「下载」把 release 的资产取下来、核对
    // SHA-256，停在「就绪」；点「升级到 vX」才由独立进程动手（`emrg:applyUpdate`）。
    // 下载器自己不是替换者：它一退出，安装目录里的文件锁才松得开。
    async function downloadUpdate(tag, version) {
      if (winUpgradeLaunched) return { ok: false, already: true };
      winUpgradeLaunched = true;
      const dir = path.join(os.tmpdir(), `emrg-upgrade-${tag}`);
      startInstallProgress(tag, version);
      try {
        cleanupOldUpgradeDirs();
        fs.mkdirSync(dir, { recursive: true });
        installLog(`fetching the release of ${tag}`);
        const release = await httpsGetJson(releaseApiUrl(tag));
        const asset = pickUpdateAsset(release, version, process.platform, process.arch);
        if (!asset) throw new Error(`Release ${tag} carries no update for this platform.`);
        if (!asset.url) throw new Error(`Release ${tag} gives no download link for ${asset.name}.`);
        if (!asset.sha256) {
          throw new Error(`Release ${tag} publishes no SHA-256 for ${asset.name}; the download cannot be trusted.`);
        }
        const file = installerPath(dir, asset.name);
        installLog(`downloading ${asset.name}`);
        await downloadToFile(asset.url, file, 300000, 0, installProgressPercent);
        installLog("checking the SHA-256 of the download");
        const got = await sha256File(file);
        if (got !== asset.sha256) {
          try { fs.rmSync(file, { force: true }); } catch { /* ignore */ }
          throw new Error("The downloaded update did not match the published SHA-256.");
        }
        logger.info(`[gui] update downloaded and verified: ${tag} (${asset.name})`);
        installLog("downloaded and verified — ready to install");
        reportInstall({ phase: "ready", done: true, ok: true, percent: 100, file, asset: asset.name });
        return { ok: true, asset: asset.name, file };
      } catch (e) {
        winUpgradeLaunched = false;
        logger.warn(`[gui] update download failed: ${e.message}`);
        installLog(`failed: ${e.message}`);
        reportInstall({ phase: "failed", done: true, ok: false, error: e.message });
        return { ok: false, error: e.message };
      }
    }

    // 宿主 2026-12-24：基于源码的升级。过程与下面下载那条一致，只是产物的来处不同 ——
    // 克隆 tag 对应的源码、更新依赖、本地编译出安装包，然后同样停在 `ready`，
    // 由 `emrg:applyUpdate` 接手。构建脚本写在纯模块里（test/source-upgrade.test.js 钉顺序）。
    async function buildUpdateFromSource(tag, version) {
      if (winUpgradeLaunched) return { ok: false, already: true };
      if (!sourceBuildSupported(process.platform)) {
        return {
          ok: false,
          error: "Building from source is not available on this platform.",
        };
      }
      winUpgradeLaunched = true;
      const dir = path.join(os.tmpdir(), `emrg-upgrade-${tag}`);
      const log = path.join(dir, "build.log");
      startInstallProgress(tag, version);
      try {
        cleanupOldUpgradeDirs();
        fs.mkdirSync(dir, { recursive: true });
        // 宿主 2026-12-25：构建脚本不再把 stdout 重定向进文件 —— 那样界面上六分钟只有一行。
        // 现在是这里写 build.log，写的正是推给进度框的那些行，所以文件与界面同一份。
        fs.writeFileSync(log, "");
        const plan = sourceBuildScript({ tag, dir, platform: process.platform });
        const scriptPath = path.join(dir, plan.name);
        fs.writeFileSync(scriptPath, plan.text, { encoding: "utf8", mode: 0o755 });
        installLog(`building ${tag} from source (git clone, dependencies, local compile) — log: ${log}`);
        const how = sourceBuildSpawn(process.platform, scriptPath);
        const output = await new Promise((resolve, reject) => {
          const child = spawn(how.command, how.args, { cwd: dir, env: process.env });
          let buffer = "";
          let all = "";
          const take = (chunk) => {
            all += chunk;
            buffer += chunk;
            const parts = buffer.split(/\r?\n/);
            buffer = parts.pop() || "";
            if (!parts.length) return;
            const stamped = stampLines(parts);
            fs.appendFileSync(log, stamped.join("\n") + "\n");
            reportInstall({ log: (installProgress?.log || []).concat(stamped) });
          };
          child.stdout.on("data", (b) => take(b.toString("utf8")));
          child.stderr.on("data", (b) => take(b.toString("utf8")));
          child.once("error", reject);
          child.once("close", (code) => {
            if (buffer) {
              const tail = stampLines([buffer])[0];
              fs.appendFileSync(log, tail + "\n");
              installLog(tail);
            }
            resolve({ code, all: all + buffer });
          });
        });
        if (output.code !== 0) {
          const said = output.all.split(/\r?\n/).map((l) => l.trim()).filter(Boolean).pop() || "";
          throw new Error(`${said || `the source build exited ${output.code}`} (full log: ${log})`);
        }
        const artifact = parseArtifactLine(output.all);
        if (!artifact || !fs.existsSync(artifact)) {
          throw new Error("the source build finished but produced no installer package");
        }
        logger.info(`[gui] built from source and ready: ${tag} (${path.basename(artifact)})`);
        installLog("built from source — ready to install");
        reportInstall({ phase: "ready", done: true, ok: true, percent: 100, file: artifact, asset: path.basename(artifact) });
        return { ok: true, asset: path.basename(artifact), file: artifact };
      } catch (e) {
        winUpgradeLaunched = false;
        logger.warn(`[gui] source build failed: ${e.message}`);
        const failedLine = stampLines([`failed: ${e.message}`])[0];
        try { fs.appendFileSync(log, failedLine + "\n"); } catch { /* ignore */ }
        installLog(failedLine);
        reportInstall({ phase: "failed", done: true, ok: false, error: e.message });
        return { ok: false, error: e.message };
      }
    }

    // 宿主 2026-12-23：下载完、核对过的那一份，由这个进程之外的一个脚本装上去。
    // 脚本按序做三件事：结束 EMRG 的整个进程树（更新脚本自己的祖先链除外）、把新文件
    // 放到该在的位置、重新启动 GUI。它 detached 出去，不随这个进程退出。
    ipcMain.handle("emrg:applyUpdate", async () => {
      const p = installProgress;
      if (!p || p.phase !== "ready" || !p.file) {
        return { ok: false, error: "No downloaded update is ready to install." };
      }
      const appImage = process.env.APPIMAGE || "";
      if (process.platform === "linux" && !appImage) {
        return { ok: false, error: "This build does not know which AppImage file it was started from." };
      }
      try {
        const dir = path.dirname(p.file);
        const plan = applyUpdateScript({
          platform: process.platform,
          install: path.join(os.homedir(), ".emrg", "global", "install"),
          file: p.file,
          pid: process.pid,
          tmp: dir,
          log: path.join(dir, "install.log"),
          appImage,
          home: os.homedir(),
        });
        const scriptPath = path.join(dir, plan.name);
        fs.writeFileSync(scriptPath, plan.text, { encoding: "utf8", mode: 0o755 });
        fs.chmodSync(scriptPath, 0o755);
        const how = applySpawn(process.platform, scriptPath);
        await new Promise((resolve, reject) => {
          const child = spawn(how.command, how.args, {
            detached: true, stdio: "ignore", ...how.options,
          });
          child.once("error", reject);
          child.once("spawn", () => { child.unref(); resolve(); });
        });
        logger.info(`[gui] update handoff: ${p.tag} -> ${scriptPath}`);
        installLog(`handed over to ${plan.name}`);
        reportInstall({ phase: "applying" });
        // 替换脚本第一步就是结束 EMRG 的进程树。这个进程先自己退出，让文件锁松开，
        // 也让宿主看到的是一次干净的关闭而不是被杀。
        setTimeout(() => { app.exit(0); }, 500);
        return { ok: true, script: scriptPath };
      } catch (e) {
        logger.warn(`[gui] update handoff failed: ${e.message}`);
        installLog(`failed to start the update: ${e.message}`);
        reportInstall({ phase: "failed", done: true, ok: false, error: e.message });
        return { ok: false, error: e.message };
      }
    });

    // 宿主 2026-12-23：点「下载」的那一下 —— 只下载、核对，不替换任何文件。
    ipcMain.handle("emrg:installUpdate", async (_e, payload) => {
      const tag = typeof payload?.tag === "string" ? payload.tag.trim() : "";
      if (!/^v\d+[\w.+-]*$/.test(tag)) return { ok: false, error: "No release tag was given." };
      const version = typeof payload?.version === "string" ? payload.version : "";
      if (!SELF_UPDATE) return { ok: false, error: "This build cannot install an update by itself." };
      if (payload?.source === true) return buildUpdateFromSource(tag, version);
      return downloadUpdate(tag, version);
    });

    ipcMain.handle("emrg:updateInstallState", async () => installProgress);

    /**
     * 一条文件命令走哪条连接：文件带来的 `origin` 说它属于哪台机器，不由路径猜。
     *
     * 不带 origin 的是本机文件 —— 走本机连接、命令不带 session_id，与「当前会话是不是远程」
     * 无关（编辑器同时开着别的机器的文件）。带 `remote|<sid>` 的走那条连接；那台机器此刻
     * 没连着就抛错，绝不落回本机：同名的本机文件不是它（宿主 2026-12-19）。
     */
    function fileConnFor(origin) {
      return resolveFileConn(origin, {
        getConn: (sid) => connManager?.get(sid),
        requireConn,
      });
    }

    ipcMain.handle("emrg:listFiles", async (_e, { path: p, origin } = {}) => {
      if (typeof p !== "string" || !p.trim()) throw new Error("invalid path");
      const { sid, conn } = fileConnFor(origin);
      const payload = { path: p.trim(), ...(sid ? { session_id: sid } : {}) };
      const frame = await conn.sendCommandAndWait("list_files", payload, 10000);
      // A failed listing is **data here, not a throw**, for the reason readFile's own note
      // gives: `ipcRenderer.invoke` rebuilds an Error from its message alone, so a code
      // attached to one does not survive — and the code is what lets the tree name the
      // failure instead of reprinting this frame's text.
      return {
        entries: frame.entries || [],
        truncated: !!frame.truncated,
        error: frame.error || null,
        errorCode: frame.error_code || null,
      };
    });

    // issue #3026：右栏两个文件树的两个根。agent 根 = 该会话所属 agent 的工作目录；
    // 会话根 = 该会话自己的会话目录。两者都在主进程解析，因为只有它同时握着 openSessions
    // 簿记、全局 sessions_index.json 与 daemon 的 resolve_session_cwd。
    //
    // 会话目录可能建在项目里（<cwd>/.emrg/sessions/<sid>），也可能是 home 级会话
    // （~/.emrg/sessions/<sid>）——先看哪个真实存在，都不存在时给项目里的那个，
    // 让树去说「路径不存在」而不是由这里假装知道。
    ipcMain.handle("emrg:sessionRoots", async (_e, { sessionId } = {}) => {
      if (!validateSessionId(sessionId)) throw new Error("invalid session_id");
      // 宿主 2026-12-17：右栏三个目录组在远程会话下全是空的 —— 这里曾经对 `remote|…` 直接
      // 回答「没有根」，因为目录在另一台机器上、本机编不出路径（宿主 2026-12-16 那次修掉了
      // 「path must be absolute」）。根目录由拥有该会话的那台机器回答（`session_roots`，经
      // 会话自己的隧道过去），本机只照抄；答案记进 `remoteRoots`（保存时的 cwd 兜底）。
      // 回帧另带 `origin`：两棵树据此把「哪台机器」随每个打开的请求一起交给文件命令。
      const origin = originForSession(sessionId);
      if (isRemoteSessionId(sessionId)) {
        const conn = connManager?.get(sessionId) || connManager?.daemonConn();
        if (!conn || !conn.connected) return { agentRoot: null, sessionRoot: null, origin };
        try {
          const frame = await conn.sendCommandAndWait(
            "session_roots",
            { session_id: sessionId },
            10000,
          );
          const roots = {
            agentRoot:
              typeof frame?.agentRoot === "string" && frame.agentRoot ? frame.agentRoot : null,
            sessionRoot:
              typeof frame?.sessionRoot === "string" && frame.sessionRoot ? frame.sessionRoot : null,
          };
          if (roots.agentRoot || roots.sessionRoot) remoteRoots.set(sessionId, roots);
          else remoteRoots.delete(sessionId);
          // The origin travels back with the roots. It is what the trees attach to every
          // directory read and every file they open; without it a remote path is asked of
          // this machine, where it does not exist.
          return { ...roots, origin };
        } catch (e) {
          logger.warn(`[gui] session_roots failed sid=${sessionId}: ${e.message}`);
          return { agentRoot: null, sessionRoot: null, origin };
        }
      }
      let cwd = resolveSessionCwd(sessionId);
      if (!cwd) cwd = await askSessionCwd(sessionId, DEFAULT_CWD);
      if (!cwd) return { agentRoot: null, sessionRoot: null };
      const inProject = sessionDir(cwd, sessionId);
      const inHome = sessionDir(os.homedir(), sessionId);
      let sessionRoot = inProject;
      if (!fs.existsSync(inProject) && fs.existsSync(inHome)) sessionRoot = inHome;
      return { agentRoot: cwd, sessionRoot };
    });

    // Session terminals (docs/20261225-终端.html §03): one channel for every terminal command,
    // because every check lives in the daemon — whether the session exists, whether the
    // terminal id belongs to it, whether the directory is legal — and this process only
    // forwards. `command` picks the frame and `params` carries the rest; the reply frame
    // comes back as-is (the daemon's error frames name the reply type, so a refusal
    // arrives as a rejected invoke carrying its own sentence).
    const TERMINAL_COMMANDS = new Set([
      "terminal_list",
      "terminal_open",
      "terminal_attach",
      "terminal_rename",
      "terminal_close",
    ]);

    ipcMain.handle("emrg:terminal", async (_e, { sessionId, command, params } = {}) => {
      if (!validateSessionId(sessionId)) throw new Error("invalid session_id");
      if (!TERMINAL_COMMANDS.has(command)) throw new Error("invalid terminal command");
      const conn = connManager?.get(sessionId) || connManager?.daemonConn();
      if (!conn || !conn.connected) return { error: "daemon not connected" };
      return await conn.sendCommandAndWait(
        command,
        { ...(params || {}), session_id: sessionId },
        10000,
      );
    });

    // The two commands with no reply: a keystroke and a resize. `sendCommandAndWait`
    // would leave one 20-second waiter behind per key press; `sendCommand` sends and
    // forgets, the same way `emrg:cancel` does.
    ipcMain.handle("emrg:terminalSend", async (_e, { sessionId, command, params } = {}) => {
      if (!validateSessionId(sessionId)) throw new Error("invalid session_id");
      if (command !== "terminal_input" && command !== "terminal_resize") {
        throw new Error("invalid terminal command");
      }
      const conn = connManager?.get(sessionId) || connManager?.daemonConn();
      if (!conn || !conn.connected) return { ok: false };
      try {
        await conn.sendCommand(command, { ...(params || {}), session_id: sessionId });
      } catch {
        /* a connection that dropped mid-keystroke is not a renderer error */
      }
      return { ok: true };
    });

    ipcMain.handle("emrg:readFile", async (_e, { path: p, startLine, lineLimit, origin } = {}) => {
      if (typeof p !== "string" || !p.trim()) throw new Error("invalid path");
      const params = { path: p.trim() };
      if (startLine !== undefined) params.start_line = startLine;
      if (lineLimit !== undefined) params.line_limit = lineLimit;
      const { sid, conn } = fileConnFor(origin);
      if (sid) params.session_id = sid;
      const frame = await conn.sendCommandAndWait("read_file", params, 10000);
      // A failed read is **data here, not a throw**. `ipcRenderer.invoke` rebuilds an
      // Error from its message alone, so a `error_code` attached to one would not survive
      // the boundary — and that code is what lets the panel say *which* failure this is
      // instead of one sentence for all of them (issue #3210).
      return {
        content: frame.content || "",
        binary: !!frame.binary,
        truncated: !!frame.truncated,
        totalLines: typeof frame.total_lines === "number" ? frame.total_lines : null,
        size: typeof frame.size === "number" ? frame.size : null,
        error: frame.error || null,
        errorCode: frame.error_code || null,
      };
    });

    // 宿主 2026-12-18：文档预览（PDF / 表格 / Word / PowerPoint）要的是**整份字节**，
    // 不是 `read_file` 那种一页一页的文本。一帧 base64 回去；失败与 readFile 同款，
    // 把 errorCode 作为数据交回渲染层（issue #3210）。
    // 宿主 2026-12-18：不设大小上限 —— 17 MB 的表格、几百页的 PDF 都要能打开。daemon 按
    // offset 一次给一片（每片 ≤ 4 MiB 原始字节，base64 之后仍在 16 MiB 帧上限内），这里逐片
    // 取齐，整份交回渲染层。一片失败就把 daemon 的 error / errorCode 原样交回去。
    const readAllChunks = async (conn, command, payload, timeoutMs) => {
      const parts = [];
      let offset = 0;
      let size = null;
      for (;;) {
        const frame = await conn.sendCommandAndWait(command, { ...payload, offset }, timeoutMs);
        if (frame.error) {
          return {
            data: "",
            size: typeof frame.size === "number" ? frame.size : null,
            error: frame.error,
            errorCode: frame.error_code || null,
          };
        }
        const chunk = Buffer.from(typeof frame.data === "string" ? frame.data : "", "base64");
        parts.push(chunk);
        if (typeof frame.size === "number") size = frame.size;
        offset += chunk.length;
        // 空片 = 文件在这之前就结束（或 daemon 换成了不带分片的旧版本）；size 到手时按它收尾。
        if (chunk.length === 0 || (size !== null && offset >= size)) break;
      }
      return {
        data: Buffer.concat(parts).toString("base64"),
        size,
        error: null,
        errorCode: null,
      };
    };

    // 宿主 2026-12-26：远程页面的相对资源（同目录 css/js/图片、子页）。处理装在两处之一：
    // 浏览器自己的分区上，请求按地址第一段的会话键找到那台机器的连接，交给 read_file_bytes 回答。
    // 找不到连接就答 502 —— 不是回落本机的同名文件：两台机器可以有同一个路径，那不是这一份。
    session.fromPartition(BROWSER_PARTITION).protocol.handle(REMOTE_SCHEME, async (request) => {
      const parsed = parseRemoteUrl(request.url);
      if (!parsed) return new Response("bad remote address", { status: 400 });
      const conn = connManager?.get(parsed.sid);
      if (!conn || !conn.connected) return new Response("remote machine is not connected", { status: 502 });
      try {
        const frame = await readAllChunks(
          conn,
          "read_file_bytes",
          { path: parsed.path, session_id: parsed.sid },
          30000,
        );
        if (frame.error) return new Response(String(frame.error), { status: 404 });
        const bytes = Buffer.from(typeof frame.data === "string" ? frame.data : "", "base64");
        return new Response(bytes, {
          status: 200,
          headers: { "content-type": mimeTypeFor(parsed.path), "cache-control": "no-store" },
        });
      } catch (e) {
        logger.warn(`[gui] remote file failed: ${e.message}`);
        return new Response("remote read failed", { status: 502 });
      }
    });

    ipcMain.handle("emrg:readFileBytes", async (_e, { path: p, origin } = {}) => {
      if (typeof p !== "string" || !p.trim()) throw new Error("invalid path");
      const { sid, conn } = fileConnFor(origin);
      const payload = { path: p.trim(), ...(sid ? { session_id: sid } : {}) };
      return await readAllChunks(conn, "read_file_bytes", payload, 30000);
    });

    // 宿主 2026-12-18：Word / PowerPoint 不在浏览器里解析 —— 拥有这份文件的那台机器用
    // LibreOffice 把它转成 PDF（daemon 的 `convert_office` → `office_pdf`），再由同一个 PDF
    // 预览显示。失败照 readFileBytes 的样子把 errorCode 交给渲染层。
    ipcMain.handle("emrg:convertOffice", async (_e, { path: p, origin } = {}) => {
      if (typeof p !== "string" || !p.trim()) throw new Error("invalid path");
      const { sid, conn } = fileConnFor(origin);
      const payload = { path: p.trim(), ...(sid ? { session_id: sid } : {}) };
      return await readAllChunks(conn, "convert_office", payload, 150000);
    });

    // Rant 2026-11-20T18:01:52: the editor's two file channels.
    //
    // A probe, not a read: the panel already holds the text, so the only thing it cannot
    // know is whether the bytes under it moved. mtime and size answer that and cost no
    // content, which is what lets the probe run on every focus.
    ipcMain.handle("emrg:statFile", async (_e, { path: p, origin } = {}) => {
      if (typeof p !== "string" || !p.trim()) throw new Error("invalid path");
      const { sid, conn } = fileConnFor(origin);
      const statPayload = { path: p.trim(), ...(sid ? { session_id: sid } : {}) };
      const frame = await conn.sendCommandAndWait("stat_file", statPayload, 10000);
      if (frame.error) throw new Error(frame.error);
      return {
        exists: frame.exists !== false,
        mtime: typeof frame.mtime === "number" ? frame.mtime : null,
        size: typeof frame.size === "number" ? frame.size : null,
      };
    });

    // The save. The daemon judges it against the session's own policy — the same
    // boundary the agent's `write` tool honours — so this handler resolves the session's
    // cwd rather than accepting a caller-supplied root to write under.
    ipcMain.handle("emrg:writeFile", async (_e, { path: p, content, sessionId, cwd, origin } = {}) => {
      if (typeof p !== "string" || !p.trim()) throw new Error("invalid path");
      if (typeof content !== "string") throw new Error("content must be a string");
      if (!validateSessionId(sessionId)) throw new Error("invalid session_id");
      // 文件在哪台机器上由 origin 说 —— 本机文件走本机连接、远程文件走那条连接、断了就抛错；
      // `sessionId` 仍是写入策略的边界（daemon 按会话的 cwd 判这份路径能不能写），与归属无关。
      const { sid, conn } = fileConnFor(origin);
      // 远程文件的 cwd 在另一台机器上：本机索引里没有它，问了也是 null，所以用那台机器答回的
      // agent 根（`session_roots`）；都没问到时才落到 DEFAULT_CWD。
      const remoteRoot = sid ? remoteRoots.get(sid) : null;
      const frame = await conn.sendCommandAndWait("write_file", {
        path: p.trim(),
        content,
        session_id: sessionId,
        cwd:
          cwd ||
          resolveSessionCwd(sessionId) ||
          (remoteRoot && remoteRoot.agentRoot) ||
          DEFAULT_CWD,
      }, 30000);
      if (frame.error) throw new Error(frame.error);
      return {
        mtime: typeof frame.mtime === "number" ? frame.mtime : null,
        size: typeof frame.size === "number" ? frame.size : null,
      };
    });

    // 页面上选中的文字（宿主 2026-12-03T20:55）：批注浮框画在浏览器视图自己的文档里——那是
    // 一个原生子视图，应用的 DOM 图层盖不住它。上行口只有这一个，三个前提都在主进程这一侧：
    // 发送者必须是浏览器视图本身、它此刻载着的必须是一个本地 file: 页面、文件路径由这里从那个
    // 地址算出来。页面报什么地址、自称是哪个文件，都不采信。
    ipcMain.on("emrg:pageAnnotate", (event, payload) => {
      if (!browserView || browserView.webContents !== event.sender) return;
      if (!annotationAllowed(browserUrl)) return;
      const items = Array.isArray(payload && payload.items) ? payload.items : [];
      if (!items.length) return;
      let file = null;
      try {
        file = fileURLToPath(browserUrl);
      } catch {
        return;
      }
      if (win && !win.isDestroyed()) {
        // 内嵌浏览器只载本机 file: 页面（上面的地址就是从本机路径算出来的），所以来源明确是
        // 本机：渲染层拿这条批注时不必再向当前会话借归属（宿主 2026-12-19）。
        win.webContents.send("emrg:pageAnnotation", { file, items, origin: null });
      }
    });

    // 批注模式的开关（宿主 2026-12-12T13:55）。只有应用自己的渲染层能改它：发送者必须是窗口
    // 自己的 webContents，页面那边连一条能发上来的路都没有。改完按视图送下去，视图还没建就等于
    // 先记着——建视图时 `did-finish-load` 会补这一次。
    ipcMain.on("emrg:annoMode", (event, on) => {
      if (!win || win.isDestroyed() || event.sender !== win.webContents) return;
      browserAnnoOn = !!on;
      if (browserView && !browserView.webContents.isDestroyed()) {
        browserView.webContents.send("emrg:annoMode", browserAnnoOn);
      }
    });

    // ── 内嵌浏览器（rant 2026-11-25T11:10:45）─────────────────────────
    // 浏览器 tab 的四个通道：显示、隐藏、地址栏导航，以及 renderer 量出的那一格。
    // 这一格由 renderer 给而不是由这里算：原生 view 盖在 DOM 上的位置，只有量过它的人知道。
    ipcMain.handle("emrg:showBrowser", async (_e, { path: p, url, origin } = {}) => showBrowser(p, url, origin));
    ipcMain.handle("emrg:hideBrowser", async () => {
      hideBrowser();
      return { ok: true };
    });
    ipcMain.handle("emrg:browserNavigate", async (_e, { target } = {}) => navigateBrowser(target));
    // issue #3229：第五个通道。前四个都改不了屏幕上的页面，于是「磁盘上改了、浏览器里还是旧的」
    // 在界面上无处可点。
    ipcMain.handle("emrg:browserReload", async (_e, { target } = {}) => reloadBrowser(target));
    // 前进后退（宿主 2026-12-12T14:30）：真实浏览器里这两个键动的是它自己的历史，所以这里
    // 递的只是一个方向，剩下由视图回答。
    ipcMain.handle("emrg:browserBack", async () => stepBrowser(-1));
    ipcMain.handle("emrg:browserForward", async () => stepBrowser(1));
    ipcMain.handle("emrg:browserBounds", async (_e, box = {}) => {
      browserBox = box;
      updateBrowserBounds();
      return { ok: true };
    });
    // 宿主 2026-12-18：渲染层的浮层计数变了 —— 有浮层开着就先把原生视图藏起来，
    // 浮层关掉再原样放回来（隐藏不销毁，页面还在原处）。
    ipcMain.handle("emrg:browserObscured", async (_e, { obscured } = {}) => {
      browserObscured = obscured === true;
      updateBrowserBounds();
      return { ok: true };
    });

    ipcMain.handle("emrg:listSkills", async (_e, { sessionId } = {}) => {
      // GUI / 指令 P3：/skills — daemon 回答（list_skills → skills_list）。
      //
      // #2569 判据 2 之前这里自己扫目录：`~/.emrg/skills` 与 `DEFAULT_CWD/.emrg/skills`
      // 两条根由 JS 硬编码，frontmatter 用自己的正则解析。由此三个偏差：agent 根该由
      // loader 解析到「最近的带 .git 祖先」（`_agent_root`），固定常量让 cwd 不同的会话
      // 列出错的根；同名声明被两条根各推一行、看起来同样生效；`<dir>/<name>/SKILL.md`
      // 形态的 bundled 技能被 `.md` 过滤整类跳过。
      //
      // 这里**刻意不留兜底**：没有「daemon 不答就自己扫」的分支 —— 兜底就是第二份实现
      // 复活的地方。会话目录解析不到、连接不在、或命令超时，都落到对话框已有的错误行。
      // 无会话时传空 cwd：那是「没有会话的调用者」，由 loader 自己的契约决定怎么读，
      // 而不是由 GUI 猜一个默认根。
      const cwd = resolveSessionCwd(sessionId);
      const frame = await requireConn().sendCommandAndWait("list_skills", { cwd: cwd || "" }, 5000);
      return { skills: frame.skills || [], shadows: frame.shadows || [] };
    });

    ipcMain.handle("emrg:listAgents", async () => {
      // GUI / 指令 P4：/rant 项目下拉 — daemon list_agents → agents_list
      const frame = await requireConn().sendCommandAndWait("list_agents", {}, 5000);
      return frame.agents || [];
    });

    // P5（rant 15:07:19）：某项目的会话列表（list_sessions(cwd=projectPath)）
    ipcMain.handle("emrg:listAgentSessions", async (_e, { projectPath }) => {
      if (typeof projectPath !== "string" || !projectPath) throw new Error("invalid agent path");
      const frame = await requireConn().sendCommandAndWait("list_sessions", { cwd: projectPath }, 5000);
      return { sessions: frame.sessions || [] };
    });

    // 搜索浮层的历史面（issue #2978）：**全部** 已注册 agent 的全部会话，一次问完。
    //
    // 与上面那条的区别不是参数多少，而是主语：这条的主语是 daemon 的 agent 注册表，
    // 不是调用方给的一个目录。所以这里刻意**不传 cwd、也不兜 DEFAULT_CWD** ——
    // 「拿一个默认目录充当全部」正是被登记的那个缺陷（宿主 43 个 agent、80 个会话，
    // 浮层只够到 12 个），在这条路径上写死任何目录都会把它原样复活。每行自带
    // `agent` 与 `cwd`，渲染层据此把这一行开在它自己的 agent 下。
    ipcMain.handle("emrg:listAllSessions", async () => {
      const frame = await requireConn().sendCommandAndWait("list_all_sessions", {}, 5000);
      return { sessions: frame.sessions || [] };
    });

    // P5：新建项目 = 轻量命令带 cwd → daemon 隐式 _touch_agent 注册（零改动）
    ipcMain.handle("emrg:registerAgent", async (_e, { path: p }) => {
      if (typeof p !== "string" || !p) throw new Error("invalid agent path");
      try {
        fs.accessSync(p, fs.constants.W_OK); // 目录可写校验（G121）
      } catch {
        throw new Error("agent directory not writable");
      }
      await requireConn().sendCommandAndWait("list_sessions", { cwd: p }, 5000); // 隐式注册
      return { ok: true, path: p };
    });

    // P5 slice 2：删除项目 = 只删 agents.yml 条目（保留磁盘数据）+ 关闭该项目已打开会话
    // 受保护项目不可删除（内置 agent emrg / 内置 task emrg-task → 演化依赖，删了悬空）；
    // `.emrg` 是 _touch_agent 历史记录**非内置 → 可删**（再次访问重新注册）。
    // 返回 { ok, removed, closed: [sids] }；renderer 收到后负责切换激活会话。
    ipcMain.handle("emrg:removeAgent", async (_e, { name, path: p } = {}) => {
      if (typeof name !== "string" || !name.trim()) throw new Error("invalid agent name");
      // 受保护项目：内置 agent `emrg` + 内置 task `emrg-task`
      if (name === "emrg" || name === "emrg-task") {
        return { ok: false, protected: true, error: "protected system agent" };
      }
      // 该项目已打开的会话 → 关闭连接 + 移除 + 写盘（激活中先切相邻由 renderer 处理）
      const closed = [];
      for (const [sid, v] of [...openSessions.entries()]) {
        if (v.projectPath === p || v.projectName === name) {
          connManager?.close(sid);
          openSessions.delete(sid);
          closed.push(sid);
        }
      }
      if (currentSessionId && closed.includes(currentSessionId)) {
        currentSessionId = null; // 激活会话被关 → 无激活（renderer 切相邻）
      }
      const frame = await requireConn().sendCommandAndWait("remove_agent", { name: name.trim() }, 5000);
      schedulePersistGuiState();
      broadcastOpenSessions();
      return { ok: true, removed: Boolean(frame.removed), closed, name };
    });

    ipcMain.handle("emrg:listTasks", async () => {
      // GUI / 指令 P4：/trigger — daemon list_tasks → tasks_list
      const frame = await requireConn().sendCommandAndWait("list_tasks", {}, 5000);
      return frame.tasks || [];
    });

    ipcMain.handle("emrg:taskLimits", async () => {
      // 间隔下限的唯一来源是 daemon 的 MIN_INTERVAL（issue #2490）：渲染层问这里，
      // 不再自己写一份。拿不到就走 undefined，让 daemon 的权威校验说话。
      const frame = await requireConn().sendCommandAndWait("list_tasks", {}, 5000);
      const v = frame.min_interval;
      return typeof v === "number" && Number.isFinite(v) ? { minInterval: v } : {};
    });

    // renderer → main 日志桥（rant 2026-08-24：打开会话链路排障）。级别白名单，
    // 消息截断到 2000 字符防刷屏。写同一 emrg-gui.log，时间线可与 main 日志对齐。
    ipcMain.handle("emrg:log", async (_e, { level, msg } = {}) => {
      const lv = ["info", "warn", "error", "debug"].includes(level) ? level : "info";
      const text = typeof msg === "string" ? msg.slice(0, 2000) : String(msg).slice(0, 2000);
      try { logger[lv](`[renderer] ${text}`); } catch { /* 日志失败不影响功能 */ }
      return { ok: true };
    });

    ipcMain.handle("emrg:triggerTask", async (_e, { name }) => {
      // GUI / 指令 P4：/trigger <name> — daemon trigger_task → trigger_result
      if (typeof name !== "string" || !name.trim()) throw new Error("invalid task name");
      const frame = await requireConn().sendCommandAndWait("trigger_task", { name: name.trim() }, 5000);
      return frame;
    });

    // ── Task/template CRUD IPC (rant 2026-08-12T18:23:15 P3) ──────────
    ipcMain.handle("emrg:taskCreate", async (_e, payload) => {
      const { name, type, agent, interval, enabled, repo, description, sandbox, schedule } = payload || {};
      if (typeof name !== "string" || !name.trim()) throw new Error("invalid task name");
      if (typeof type !== "string" || !type.trim()) throw new Error("invalid task type");
      if (typeof agent !== "string" || !agent.trim()) throw new Error("invalid agent");
      // `schedule` 必须原样转发：这张固定字段表此前把它丢掉，于是 GUI 永远只能建
      // 单一频次的任务，daemon 收了也白收（issue #2490）。只有 payload 真的带了这个
      // 键才发，缺席＝不声明，与 task_update 的「缺省不动该字段」一致。
      const fields = {
        name: name.trim(), task_type: type.trim(), agent: agent.trim(),
        interval, enabled, repo, description, sandbox,
      };
      if ("schedule" in (payload || {})) fields.schedule = schedule;
      const frame = await requireConn().sendCommandAndWait("task_create", fields, 8000);
      if (!frame.ok && frame.error) throw new Error(frame.error);
      return frame;
    });

    ipcMain.handle("emrg:taskUpdate", async (_e, payload) => {
      const { name, type, ...fields } = payload || {};
      if (typeof name !== "string" || !name.trim()) throw new Error("invalid task name");
      if (type !== undefined && typeof type !== "string") throw new Error("invalid task type");
      if (type !== undefined && type.trim()) fields.task_type = type.trim();
      const frame = await requireConn().sendCommandAndWait("task_update", { name: name.trim(), ...fields }, 8000);
      if (!frame.ok && frame.error) throw new Error(frame.error);
      return frame;
    });

    ipcMain.handle("emrg:taskDelete", async (_e, { name }) => {
      if (typeof name !== "string" || !name.trim()) throw new Error("invalid task name");
      const frame = await requireConn().sendCommandAndWait("task_delete", { name: name.trim() }, 8000);
      if (!frame.ok && frame.error) throw new Error(frame.error);
      return frame;
    });

    // ── 定时消息（宿主 2027-01-01）─────────────────────────────────────
    // 面板看的是整台机器的记录文件，而不是某一条会话的地址；删除按 schedule_id。
    ipcMain.handle("emrg:listScheduled", async () => {
      const frame = await requireConn().sendCommandAndWait("list_scheduled", {}, 5000);
      return frame.schedules || [];
    });

    ipcMain.handle("emrg:cancelScheduled", async (_e, { schedule_id } = {}) => {
      if (typeof schedule_id !== "string" || !schedule_id.trim()) {
        throw new Error("invalid schedule_id");
      }
      const frame = await requireConn().sendCommandAndWait(
        "cancel_scheduled", { schedule_id: schedule_id.trim() }, 8000,
      );
      if (!frame.ok && frame.error) throw new Error(frame.error);
      return frame;
    });

    ipcMain.handle("emrg:taskTemplateList", async () => {
      const frame = await requireConn().sendCommandAndWait("task_template_list", {}, 5000);
      return frame.templates || [];
    });

    ipcMain.handle("emrg:taskTemplateCreate", async (_e, { name, prompt }) => {
      if (typeof name !== "string" || !name.trim()) throw new Error("invalid template name");
      if (typeof prompt !== "string" || !prompt.trim()) throw new Error("invalid template prompt");
      const frame = await requireConn().sendCommandAndWait("task_template_create", { name: name.trim(), prompt }, 8000);
      if (!frame.ok && frame.error) throw new Error(frame.error);
      return frame;
    });

    ipcMain.handle("emrg:taskTemplateUpdate", async (_e, { name, prompt }) => {
      if (typeof name !== "string" || !name.trim()) throw new Error("invalid template name");
      if (typeof prompt !== "string" || !prompt.trim()) throw new Error("invalid template prompt");
      const frame = await requireConn().sendCommandAndWait("task_template_update", { name: name.trim(), prompt }, 8000);
      if (!frame.ok && frame.error) throw new Error(frame.error);
      return frame;
    });

    ipcMain.handle("emrg:taskTemplateDelete", async (_e, { name }) => {
      if (typeof name !== "string" || !name.trim()) throw new Error("invalid template name");
      const frame = await requireConn().sendCommandAndWait("task_template_delete", { name: name.trim() }, 8000);
      if (!frame.ok && frame.error) throw new Error(frame.error);
      return frame;
    });

    // rant 14:10:14 P4：rant 面板 — 读取 rants.jsonl（可选 status 筛选）
    ipcMain.handle("emrg:listRants", async (_e, { status = "" } = {}) => {
      if (typeof status !== "string") throw new Error("invalid status");
      const frame = await requireConn().sendCommandAndWait("list_rants", { status: status.trim() }, 5000);
      return frame.rants || [];
    });

    ipcMain.handle("emrg:deleteRant", async (_e, { timestamp } = {}) => {
      // issue #2959 item 7：rant 行删除。daemon 是账本的唯一写入者，这里只转发时间戳
      // 并回报它的判定——`ok: false`（没有这一行）必须传回渲染层，否则界面会把一次
      // 什么都没删的点击显示成已删除。
      if (typeof timestamp !== "string" || !timestamp.trim()) {
        throw new Error("invalid rant timestamp");
      }
      const frame = await requireConn().sendCommandAndWait(
        "delete_rant",
        { timestamp: timestamp.trim() },
        5000,
      );
      return { ok: frame.ok === true, notice: frame.notice || "" };
    });

    ipcMain.handle("emrg:sendRant", async (_e, { message, agent = "" } = {}) => {
      // GUI / 指令 P4：/rant — 提交反馈到演化系统（daemon rant 协议，字段序与 rants.jsonl 一致）
      if (typeof message !== "string" || !message.trim()) throw new Error("invalid rant message");
      const frame = await requireConn().sendCommandAndWait("rant", {
        message: message.trim().slice(0, 10000),
        agent: String(agent || "").trim(),
        // timestamp deliberately NOT sent: daemon stamps rants with local time
        // (rant 2026-08-07T13:34Z — GUI previously sent new Date().toISOString(),
        // which is UTC and 8h behind on UTC+8 hosts)
      }, 5000);
      return { ok: true, count: frame.count ?? 0 };
    });

    ipcMain.handle("emrg:evolutionSummary", async (_e, { limit = 5 } = {}) => {
      // GUI / 指令 P3：自进化可见化 — daemon evolution_summary（count + 最近改进）
      const frame = await requireConn().sendCommandAndWait("evolution_summary", { limit }, 5000);
      return { count: frame.count ?? 0, recent: frame.recent || [] };
    });

    ipcMain.handle("emrg:openExternal", async (_e, { url }) => {
      // Windows GCM rant Stage 2b：打开 device flow 授权页（默认浏览器）
      if (typeof url !== "string" || !/^https:\/\//.test(url)) return { ok: false };
      await shell.openExternal(url);
      return { ok: true };
    });

    ipcMain.handle("emrg:setModel", async (_e, { model, sessionId }) => {
      // Two scopes behind one channel, because the daemon has two scopes behind one
      // command (`_handle_set_model`): naming a session switches *that conversation*,
      // naming none switches the daemon's model that every conversation follows.
      // The renderer states the intent and nothing else — the cwd the command must
      // carry is resolved here, with the same helper `emrg:setSandbox` uses, so no
      // client holds a copy of it.
      if (sessionId) {
        if (!validateSessionId(sessionId)) throw new Error("invalid session_id");
        const sessionCwd = resolveSessionCwd(sessionId) || DEFAULT_CWD;
        let conn = connManager?.get(sessionId);
        if (!conn || !conn.connected) {
          // Same defensive open as `emrg:setSandbox`: a click after a reconnect must
          // work rather than silently doing nothing.
          conn = await openSession(sessionId, sessionCwd, { resume: false });
        }
        // Fire-and-forget: the `session_model_set` frame is the answer, and it is
        // forwarded to the renderer by `daemon_client._classify`. Awaiting it here
        // would claim the requester's own reply before the renderer saw it.
        conn.sendSetSessionModel({ sessionId, cwd: sessionCwd, model });
        return { ok: true, scope: "session" };
      }
      await requireConn().sendCommandAndWait("set_model", { model }, 5000);
      return { ok: true, scope: "global" };
    });

    // MCP configuration (host request, 2026-12-15). The daemon owns the file
    // (this machine's local config, its `[mcp]` section), not the configuration
    // service: these
    // channels read and edit that section and nothing else. `set_mcp` answers with
    // the same `mcp_status` frame it broadcasts, so the renderer redraws from the
    // daemon's answer rather than from its own click.
    // 宿主 2026-12-16：设置 → 机器。三条命令都走 daemon（配置服务的凭据只在 daemon 手里），
    // 本层只把帧交回去。
    // 宿主 2027-01-02：群（group）一页。名册住在配置服务上，daemon 收着它推下来的那一份
    // （`groups` 帧），本层只把命令交过去、把帧交回来 —— 与「设置 → 机器」同一条路。
    // 建群（宿主 2027-01-02「怎么新建 group?」）：与 `group` 工具的 create 同一条命令
    // （daemon `group_create`）。服务端建完把名册推给本账号每台机器，daemon 等到本机
    // 名册上有这一行才作答 —— 拿到 group_id 的那一刻，页面重读的名册里已经有它。
    // 可选的成员（宿主 2027-01-02「成员应该支持选择才对」）：这个账号的每台机器上、每个
    // agent 下的会话，各带一条能直接进名册的地址 —— 地址由 daemon 拼，页面只画勾选框。
    ipcMain.handle("emrg:listGroupCandidates", async () => {
      try {
        const frame = await requireConn().sendCommandAndWait(
          "group_candidates",
          {},
          15000,
        );
        return {
          candidates: Array.isArray(frame.candidates) ? frame.candidates : [],
          error: frame.error || null,
        };
      } catch (err) {
        logger.warn(`[gui:listGroupCandidates] failed: ${err?.message || err}`);
        return { candidates: [], error: String(err?.message || err) };
      }
    });

    ipcMain.handle("emrg:createGroup", async (_e, payload = {}) => {
      const name = typeof payload.name === "string" ? payload.name.trim() : "";
      const members = Array.isArray(payload.members)
        ? payload.members
            .filter((m) => typeof m === "string" && m.trim())
            .map((m) => m.trim())
        : [];
      try {
        const frame = await requireConn().sendCommandAndWait(
          "group_create",
          { name, members },
          20000,
        );
        if (frame.error) return { ok: false, error: String(frame.error) };
        return {
          ok: true,
          group_id: String(frame.group_id || ""),
          group: frame.group || null,
        };
      } catch (err) {
        logger.warn(`[gui:createGroup] failed: ${err?.message || err}`);
        return { ok: false, error: String(err?.message || err) };
      }
    });

    ipcMain.handle("emrg:listGroups", async () => {
      try {
        const frame = await requireConn().sendCommandAndWait("list_groups", {}, 12000);
        return {
          groups: frame.groups || [],
          linked: frame.linked !== false,
          error: frame.error || null,
        };
      } catch (err) {
        logger.warn(`[gui:listGroups] failed: ${err?.message || err}`);
        return { groups: [], linked: false, error: String(err?.message || err) };
      }
    });

    // 群里的对话（宿主 2027-01-02「点进一个群是一片会话」）：历史就是 owner 机器板上的
    // `messages.jsonl`，直接读文件或按机器转发这一段都在 daemon 里，本层只把帧交回去。
    ipcMain.handle("emrg:listGroupMessages", async (_e, payload = {}) => {
      const groupId = typeof payload.groupId === "string" ? payload.groupId.trim() : "";
      if (!groupId) return { messages: [], error: "invalid group_id" };
      try {
        const frame = await requireConn().sendCommandAndWait(
          "group_messages",
          { group_id: groupId },
          20000,
        );
        return {
          messages: Array.isArray(frame.messages) ? frame.messages : [],
          error: frame.error || null,
        };
      } catch (err) {
        logger.warn(`[gui:listGroupMessages] gid=${groupId} failed: ${err?.message || err}`);
        return { messages: [], error: String(err?.message || err) };
      }
    });

    // 往一个组发一句话：同一条正文抄给每个成员，@ 到的那些被叫醒，没 @ 任何人时被叫醒的
    // 是园丁。收件人是组，不是一封信 —— 所以命令叫 `group_message`。
    ipcMain.handle("emrg:sendGroupMessage", async (_e, payload = {}) => {
      const groupId = typeof payload.groupId === "string" ? payload.groupId.trim() : "";
      const message = typeof payload.message === "string" ? payload.message : "";
      const mention = Array.isArray(payload.mention)
        ? payload.mention.filter((m) => typeof m === "string")
        : [];
      if (!groupId) return { ok: false, error: "invalid group_id" };
      if (!message.trim()) return { ok: false, error: "empty message" };
      try {
        const frame = await requireConn().sendCommandAndWait(
          "group_message",
          { group_id: groupId, message, mention },
          20000,
        );
        if (frame.error) return { ok: false, error: String(frame.error) };
        return { ok: true, text: String(frame.text || "") };
      } catch (err) {
        logger.warn(`[gui:sendGroupMessage] gid=${groupId} failed: ${err?.message || err}`);
        return { ok: false, error: String(err?.message || err) };
      }
    });

    // 名册的写：改名、暂停／恢复、加人与移人都是同一个 PATCH；删组另给一条。
    ipcMain.handle("emrg:groupEdit", async (_e, payload = {}) => {
      const groupId = typeof payload.groupId === "string" ? payload.groupId.trim() : "";
      const edit = payload.edit && typeof payload.edit === "object" ? payload.edit : null;
      if (!groupId || !edit || Object.keys(edit).length === 0) {
        return { ok: false, error: "invalid group edit" };
      }
      try {
        const frame = await requireConn().sendCommandAndWait(
          "group_edit",
          { group_id: groupId, edit },
          15000,
        );
        if (frame.error) return { ok: false, error: String(frame.error) };
        return { ok: true, group: frame.group || null };
      } catch (err) {
        logger.warn(`[gui:groupEdit] gid=${groupId} failed: ${err?.message || err}`);
        return { ok: false, error: String(err?.message || err) };
      }
    });

    ipcMain.handle("emrg:groupDelete", async (_e, payload = {}) => {
      const groupId = typeof payload.groupId === "string" ? payload.groupId.trim() : "";
      if (!groupId) return { ok: false, error: "invalid group_id" };
      try {
        const frame = await requireConn().sendCommandAndWait(
          "group_delete", { group_id: groupId }, 15000,
        );
        if (frame.error) return { ok: false, error: String(frame.error) };
        return { ok: true, group: frame.group || null };
      } catch (err) {
        logger.warn(`[gui:groupDelete] gid=${groupId} failed: ${err?.message || err}`);
        return { ok: false, error: String(err?.message || err) };
      }
    });

    ipcMain.handle("emrg:listMachines", async () => {
      const frame = await requireConn().sendCommandAndWait("list_machines", {}, 12000);
      return {
        machines: frame.machines || [],
        linked: frame.linked !== false,
        error: frame.error || null,
      };
    });

    ipcMain.handle("emrg:renameMachine", async (_e, { machineId, name } = {}) => {
      if (typeof machineId !== "string" || !machineId) throw new Error("invalid machine_id");
      if (typeof name !== "string") throw new Error("invalid name");
      const frame = await requireConn().sendCommandAndWait(
        "rename_machine",
        { machine_id: machineId, name: name.trim() },
        12000,
      );
      return { ok: frame.ok === true, error: frame.error || null, kind: frame.kind || null };
    });

    ipcMain.handle("emrg:deleteMachine", async (_e, { machineId } = {}) => {
      if (typeof machineId !== "string" || !machineId) throw new Error("invalid machine_id");
      const frame = await requireConn().sendCommandAndWait(
        "delete_machine",
        { machine_id: machineId },
        12000,
      );
      return { ok: frame.ok === true, error: frame.error || null, kind: frame.kind || null };
    });

    ipcMain.handle("emrg:getMcp", async () => {
      const frame = await requireConn().sendCommandAndWait("get_mcp", {}, 5000);
      return { enabled: frame.enabled !== false, servers: frame.servers || [] };
    });

    ipcMain.handle("emrg:setMcp", async (_e, payload = {}) => {
      const cmd = {};
      if (typeof payload?.enabled === "boolean") cmd.enabled = payload.enabled;
      if (payload?.servers && typeof payload.servers === "object") cmd.servers = payload.servers;
      const frame = await requireConn().sendCommandAndWait("set_mcp", cmd, 10000);
      return { ok: true, enabled: frame.enabled !== false, servers: frame.servers || [] };
    });

    ipcMain.handle("emrg:setSessionMcp", async (_e, { sessionId, servers }) => {
      // Same shape as `emrg:setModel`: the renderer states the intent, this resolves
      // the cwd the command must carry, and the `session_mcp_set` frame is the answer.
      if (!validateSessionId(sessionId)) throw new Error("invalid session_id");
      if (servers !== null && !Array.isArray(servers)) throw new Error("invalid servers");
      const sessionCwd = resolveSessionCwd(sessionId) || DEFAULT_CWD;
      let conn = connManager?.get(sessionId);
      if (!conn || !conn.connected) {
        conn = await openSession(sessionId, sessionCwd, { resume: false });
      }
      conn.sendSetSessionMcp({ sessionId, cwd: sessionCwd, servers });
      return { ok: true };
    });

    // The daemon owns the tier vocabulary (`emrg/server/policy.py::SANDBOX_MODES`).
    // This copy is only the GUI boundary's cheap check before the wire; the daemon
    // refuses an unknown mode on its own (`_handle_set_sandbox`) and says so.
    const SANDBOX_MODES = ["read-only", "workspace-write", "danger-full-access"];

    ipcMain.handle("emrg:setSandbox", async (_e, { sessionId, mode }) => {
      // Rant 2026-09-30T09:30:16 (GUI half): the renderer states the intent and nothing
      // else. The tier is the *session's*, so it is the daemon that stores and broadcasts
      // it; the cwd the command must carry is resolved here, with the same helper
      // `emrg:sendMessage` uses, so no client has to hold a copy of either.
      if (!validateSessionId(sessionId)) throw new Error("invalid session_id");
      if (!SANDBOX_MODES.includes(mode)) throw new Error("invalid sandbox mode");
      const sessionCwd = resolveSessionCwd(sessionId) || DEFAULT_CWD;
      let conn = connManager?.get(sessionId);
      if (!conn || !conn.connected) {
        // Same defensive open as `emrg:sendMessage`: a click after a reconnect must work
        // rather than silently doing nothing.
        conn = await openSession(sessionId, sessionCwd, { resume: false });
      }
      conn.sendSetSandbox({ sessionId, cwd: sessionCwd, mode });
      return { ok: true };
    });

    // The daemon's own op vocabulary (`_handle_set_sandbox_roots`). The check is
    // cheap and local; the daemon validates the *path* — against the tier in
    // force, and by its own rules — and that verdict is the only one that counts.
    const SANDBOX_ROOT_OPS = ["add", "remove", "list"];

    ipcMain.handle("emrg:setSandboxRoots", async (_e, { sessionId, op, path }) => {
      // Rant 2026-10-09T09:43:39 (GUI half): the host names a path, the daemon
      // judges it. Same shape as `emrg:setSandbox` — the renderer states the
      // intent, this resolves the cwd the command must carry, and no client keeps
      // a copy of the root list.
      if (!validateSessionId(sessionId)) throw new Error("invalid session_id");
      if (!SANDBOX_ROOT_OPS.includes(op)) throw new Error("invalid sandbox roots op");
      // An empty path is the daemon's to refuse (`judge_extra_root` answers with
      // the rule it could not read); the boundary only refuses a non-string so a
      // malformed IPC payload cannot reach the wire.
      if (path !== undefined && typeof path !== "string") throw new Error("invalid path");
      const sessionCwd = resolveSessionCwd(sessionId) || DEFAULT_CWD;
      let conn = connManager?.get(sessionId);
      if (!conn || !conn.connected) {
        // Same defensive open as `emrg:setSandbox`: a click after a reconnect must
        // work rather than silently doing nothing.
        conn = await openSession(sessionId, sessionCwd, { resume: false });
      }
      conn.sendSetSandboxRoots({ sessionId, cwd: sessionCwd, op, path: path ?? "" });
      return { ok: true };
    });

    ipcMain.handle("emrg:openFile", async (_e, { filePath, origin } = {}) => {
      // GUI / 指令 WorkBuddy P1：产物面板打开文件（系统默认程序）
      if (typeof filePath !== "string" || !filePath.trim()) throw new Error("invalid file path");
      // 远程文件只能用那台机器自己的程序打开，这里没有那条通路 —— 明说打不开，不去本机
      // 解析一个同名路径（宿主 2026-12-19）。
      if (sidOfOrigin(origin) !== null) return { ok: false, error: "remote_unsupported" };
      const p = path.resolve(filePath.trim());
      if (!fs.existsSync(p)) return { ok: false, error: "file_not_found" };
      const err = await shell.openPath(p);
      return { ok: err === "", error: err || "" };
    });

    ipcMain.handle("emrg:listModels", async (_e, payload) => {
      // One frame answers all three questions a picker has (`_handle_list_models`):
      // the list, which entry is current, and whether the conversation chose one at
      // all. Without `inherits_global` the picker could show only a name, and
      // "follows the global model" would read the same as "was set to the model the
      // global one happens to be" until the global model moved.
      //
      // The shape is an object on both paths rather than the bare array it used to
      // return: nothing consumed the array (no renderer call site existed), and a
      // channel that answers two shapes depending on its argument is one a caller
      // has to guess at.
      const sessionId = payload?.sessionId;
      if (sessionId) {
        if (!validateSessionId(sessionId)) throw new Error("invalid session_id");
        const sessionCwd = resolveSessionCwd(sessionId) || DEFAULT_CWD;
        let conn = connManager?.get(sessionId);
        if (!conn || !conn.connected) {
          conn = await openSession(sessionId, sessionCwd, { resume: false });
        }
        const frame = await conn.sendCommandAndWait(
          "list_models", { session_id: sessionId, cwd: sessionCwd }, 5000,
        );
        return {
          models: frame.models || [],
          current: frame.current || "",
          inheritsGlobal: frame.inherits_global !== false,
        };
      }
      const frame = await requireConn().sendCommandAndWait("list_models", {}, 5000);
      return { models: frame.models || [], current: frame.current || "", inheritsGlobal: true };
    });

    ipcMain.handle("emrg:getSettings", async () => {
      // issue #3277: the daemon is the only reader. It answers the
      // configuration it would run on and names the source it took — the service for a machine
      // that has logged in, the file otherwise — so the page shows the copy that counts.
      const read = await settingsRead();
      // 这一屏读失败时，页面拿到的是一个异常，而异常不写文件：宿主 2026-12-14 报「设置了没
      // 保存住、切回来又是空的」时，日志里没有这一屏读到了什么、也没读失败过。三条拒绝各自留
      // 一行，面板上的红字才有出处。
      if (!read.ok) {
        logger.warn(`[gui:getSettings] refused kind=${read.kind || "(none)"}`);
        throw new Error(settingsStore.refusalMessage(read.kind));
      }
      if (!read.loggedIn) {
        logger.warn("[gui:getSettings] refused kind=not_logged_in");
        throw new Error(settingsStore.refusalMessage("not_logged_in"));
      }
      const parsed = settingsStore.parse(read.text);
      if (!parsed.ok) {
        logger.warn(`[gui:getSettings] refused kind=bad_toml len=${(read.text || "").length}`);
        throw new Error(settingsStore.refusalMessage("bad_toml"));
      }
      const cfg = parsed.cfg;
      const key = cfg.llm?.api_key || "";
      // G118：占位符返回空串；camelCase 形状
      // models：name 字符串数组（向后兼容旧 renderer 下拉）；modelDetails：完整对象数组（§7.1 多模型编辑用）
      const models = (cfg.llm?.models || []).map((m) => m.name || m.model);
      const modelDetails = (cfg.llm?.models || []).map((m) => ({
        name: m.name || m.model || "",
        ...(m.model && m.model !== (m.name || "") ? { model: m.model } : {}),
        ...(m.vision !== undefined ? { vision: m.vision } : {}),
      }));
      // issue #3221：表单里每个自动控件都照这份清单画，值也从这里读回。文件没有的键答声明的
      // 默认值、不是空框——空框读起来像"没设置"，而 daemon 正跑在默认值上。
      const fields = configFields.AUTO_FIELDS.map((entry) => ({
        ipc: entry.ipc,
        section: entry.section,
        field: entry.field,
        kind: entry.kind,
        tab: entry.tab,
        default: entry.default,
        ...(entry.min !== undefined ? { min: entry.min } : {}),
        ...(entry.max !== undefined ? { max: entry.max } : {}),
        value: configFields.readField(cfg, entry),
      }));
      return {
        apiKey: isKeyConfigured(key) ? key : "",
        baseUrl: cfg.llm?.base_url || "",
        model: cfg.llm?.model || "",
        models,
        modelDetails,
        fields,
        // 一个键（issue #3013）：`[client] theme` 是唯一真源，TUI 读的也是它；老安装里的
        // `[gui] theme` 仍然被读，于是升级后宿主原来的选择不会丢。
        theme: themeSetting.themeForUi(cfg),
        lang: cfg.gui?.lang || "", // rant 22:22:50：语言持久化（""=跟随系统 / zh / en）
        // Which copy this page is showing: one answer now, because there is one source. The
        // field stays for a renderer that reads it, and the next stage (the page's login prompt)
        // needs exactly this.
        source: "service",
      };
    });

    ipcMain.handle("emrg:saveSettings", async (_e, rawConfig) => {
      const wasRunning = Boolean(connManager?.daemonConn()?.connected); // G123：daemon 已连 = 运行中
      // design §01: the daemon is the only reader and the only writer. This reads the profile it
      // runs on and sends back only the keys the form actually moved — a key this page did not
      // touch never appears in the request, so another machine's write survives untouched.
      const read = await settingsRead();
      if (!read.ok) return { ok: false, message: settingsStore.refusalMessage(read.kind) };
      const plan = settingsStore.planSave(read, rawConfig || {});
      if (!plan.ok) {
        // A refusal names the field it refused and sends nothing — the property
        // `config_fields.js` held on the file path, now held on the request.
        return { ok: false, field: plan.field || "", message: plan.message };
      }
      const conn = connManager?.daemonConn();
      if (!conn || !conn.connected) {
        return { ok: false, message: settingsStore.refusalMessage("daemon_unreachable") };
      }
      if (!plan.changed) {
        // Nothing moved, so nothing is sent: a save of one unchanged control is not a write.
        // 记一行，是因为「按了保存、屏幕上写着已保存、服务端却什么都没变」正是这一支，而它
        // 在此之前和一次真的写进配置的保存长得一模一样（host 2026-12-14）。
        logger.info(`[gui:saveSettings] profile=${plan.profile} changed=0 — nothing sent`);
        return {
          ok: true,
          daemon_was_running: wasRunning,
          source: "service",
          changed: 0,
          profile: plan.profile,
        };
      }
      const res = await conn.sendCommandAndWait(
        "set_config",
        { profile: plan.profile, set: plan.set, unset: plan.unset },
        15000,
      );
      if (!res || res.ok === false) {
        return { ok: false, message: settingsStore.refusalMessage(res && res.kind, res && res.status) };
      }
      // The daemon fetches the profile again and applies it in place, so this waits for no timer
      // and writes no local copy (design §06).
      // 这一行是「哪些键、写进了哪份配置、服务端给了第几版」的唯一记录：宿主的报告里缺的正是
      // 它（2026-12-14）。
      logger.info(
        `[gui:saveSettings] profile=${plan.profile} changed=${plan.changed} rev=${res.rev}`
          + ` keys=${[...Object.keys(plan.set), ...plan.unset.map((u) => `-${u}`)].join(",") || "(none)"}`,
      );
      return {
        ok: true,
        daemon_was_running: wasRunning,
        source: "service",
        changed: plan.changed,
        rev: res.rev,
        profile: plan.profile,
      };
    });

    // ── The login and the profile choice (design §04/§06) ─────────────────────────
    //
    // Since #3365 the daemon refuses to work for a machine with no key file, and answers
    // `login_start` / `login_poll` / `switch_profile`. Until now nothing in the interface
    // could send any of them, so a fresh 0.3.98 install was a machine that could not be
    // configured by hand at all. These seven channels are the screen's way to reach the
    // daemon: the renderer has no socket, so each step is one command and one answer.

    /** Where the gate stands, in the four answers a screen has to tell apart. */
    async function configState() {
      const read = await settingsRead();
      if (!read.ok) {
        return {
          ok: false,
          kind: read.kind || "unknown",
          loggedIn: false,
          login: "",
          active: "",
          profiles: [],
          keyConfigured: false,
        };
      }
      const parsed = read.loggedIn ? settingsStore.parse(read.text) : { ok: false };
      return {
        ok: true,
        kind: "",
        loggedIn: Boolean(read.loggedIn),
        login: read.login || "",
        active: read.activeName || "",
        profiles: read.profiles || [],
        keyConfigured: Boolean(parsed.ok && isKeyConfigured(parsed.cfg.llm?.api_key)),
      };
    }

    /**
     * One command to the daemon, or the reason no answer came back.
     *
     * 宿主 2026-12-13：「日志要记全面，方便报错时找原因。」配置这一屏的六个通道都从这一处
     * 出去，所以它的失败在这里第一次有记录：哪条命令、什么 kind、花了多久。成功不记——
     * `configState` 每几秒重读一次，记成功会把这个文件变成一份计数表。
     */
    async function configCommand(type, payload, timeoutMs) {
      const askedAt = Date.now();
      try {
        await ensureConnected();
      } catch (e) {
        logger.warn(`[gui:config] ${type} → daemon_unreachable after ${Date.now() - askedAt}ms (${e?.message || e})`);
        return { ok: false, kind: "daemon_unreachable" };
      }
      const conn = connManager?.daemonConn() || null;
      if (!conn || !conn.connected) {
        logger.warn(`[gui:config] ${type} → daemon_unreachable after ${Date.now() - askedAt}ms (no connection)`);
        return { ok: false, kind: "daemon_unreachable" };
      }
      let frame;
      try {
        frame = await conn.sendCommandAndWait(type, payload, timeoutMs);
      } catch (e) {
        logger.warn(`[gui:config] ${type} → unreachable after ${Date.now() - askedAt}ms (${e?.message || e})`);
        return { ok: false, kind: "unreachable", message: e.message };
      }
      // 服务的拒绝也是一次回答，带着它自己的 kind 与 detail；漏掉这一行，界面上的红字
      // 就是这份日志里唯一没有出处的断言。
      if (frame && frame.ok === false) {
        logger.warn(
          `[gui:config] ${type} → kind=${frame.kind || "(none)"} after ${Date.now() - askedAt}ms`
            + `${frame.detail ? ` detail=${frame.detail}` : ""}`,
        );
      }
      return frame;
    }

    ipcMain.handle("emrg:configState", async () => configState());

    // 设备码先落到剪贴板，再开浏览器：窗口被浏览器盖住时，宿主回到 EMRG 也只需要粘贴。
    ipcMain.handle("emrg:copyText", async (_e, { text } = {}) => {
      if (typeof text !== "string" || !text) return { ok: false, kind: "bad_request" };
      clipboard.writeText(text);
      return { ok: true };
    });

    ipcMain.handle("emrg:configLoginStart", async () => {
      // 30 秒，而不是 20：daemon 自己给服务端的等待是 25 秒（remote_config
      // LOGIN_TIMEOUT_SECONDS），窗口若先放弃，就会把一次还在飞的登录报成 unreachable
      // ——这正是 #3369 在客户端与服务端之间修掉的那个赛跑，只是高了一层。
      const askedAt = Date.now();
      const frame = await configCommand("login_start", {}, 30000);
      const took = Date.now() - askedAt;
      if (!frame || frame.ok === false) {
        // 这一次为什么没问到，`configCommand` 已经写了那一行（`[gui:config] login_start`）；
        // 两个地方各写一遍，只会让宿主读的那份文件多一行同样的字。
        return { ok: false, kind: (frame && frame.kind) || "unreachable" };
      }
      logger.info(`[gui:login] start ok user_code=${frame.user_code || ""} in ${took}ms`);
      return {
        ok: true,
        deviceCode: frame.device_code || "",
        userCode: frame.user_code || "",
        verificationUri: frame.verification_uri || "",
        interval: Number.isFinite(frame.interval) ? frame.interval : 5,
        expiresIn: Number.isFinite(frame.expires_in) ? frame.expires_in : 900,
      };
    });

    ipcMain.handle("emrg:configLoginPoll", async (_e, { deviceCode } = {}) => {
      if (typeof deviceCode !== "string" || !deviceCode) return { ok: false, kind: "bad_request" };
      // One poll per call: the timer belongs to the window that can also cancel it.
      const askedAt = Date.now();
      const frame = await configCommand("login_poll", { device_code: deviceCode }, 30000);
      const took = Date.now() - askedAt;
      if (!frame || frame.ok === false) {
        // `pending` 与 `slow_down` 都走这一支，也都在 `configCommand` 里留了行——宿主按下
        // 「继续」时服务怎么答的，只有那份文件能回答。
        return {
          ok: false,
          kind: (frame && frame.kind) || "unreachable",
          retryAfter: frame && Number.isFinite(frame.retry_after) ? frame.retry_after : null,
        };
      }
      logger.info(`[gui:login] poll ok login=${frame.login || "(none)"} in ${took}ms`);
      return { ok: true, login: frame.login || "", migration: frame.migration ?? null };
    });

    ipcMain.handle("emrg:configSwitchProfile", async (_e, { name } = {}) => {
      if (typeof name !== "string" || !name.trim()) return { ok: false, kind: "bad_request" };
      // The daemon re-reads and applies the profile in place (`_apply_active_profile`), so a
      // machine stops being unconfigured at this answer and needs no restart.
      const frame = await configCommand("switch_profile", { name: name.trim() }, 20000);
      if (!frame || frame.ok === false) return { ok: false, kind: (frame && frame.kind) || "unreachable" };
      return { ok: true, active: frame.active || name.trim() };
    });

    ipcMain.handle("emrg:configCreateProfile", async (_e, { name } = {}) => {
      // An account that has never held a configuration has no profile to pick, and a picker
      // over nothing is a dead end. `default` is the service's own name for the first one
      // (`remote_config.DEFAULT_PROFILE`); the key step follows on the same screen.
      const target = typeof name === "string" && name.trim() ? name.trim() : DEFAULT_PROFILE_NAME;
      // `put_profile` 写的是整份文档，所以对一个**已有**的名字发空 body，就是把它连同 Key、
      // 接口地址、模型一起抹掉。宿主的原话「我创建了 oMLX 的 profile，设置了……但是没保存住，
      // 切换一下回来又空了」正是这一步：他点「新建」敲的是 `oMLX`，而 `oMLX` 早就在账号里。
      // 名字要一个账号里没有的，才建；已经有的，只切过去。
      const read = await settingsRead();
      const plan = settingsStore.createPlan(read, target);
      if (!plan.ok) return { ok: false, kind: plan.kind || "unreachable" };
      if (plan.create) {
        const wrote = await configCommand("put_profile", { name: plan.profile, body: "" }, 20000);
        if (!wrote || wrote.ok === false) return { ok: false, kind: (wrote && wrote.kind) || "unreachable" };
      }
      const picked = await configCommand("switch_profile", { name: plan.profile }, 20000);
      if (!picked || picked.ok === false) return { ok: false, kind: (picked && picked.kind) || "unreachable" };
      logger.info(`[gui:config] create name=${plan.profile} created=${plan.create}`);
      return { ok: true, active: plan.profile, created: plan.create };
    });

    // Host, 2026-12-16: the settings page creates profiles but could not delete one.
    // The service refuses the profile a machine is using (409, kind "in_use"), and the
    // answer is data either way — the page shows the reason.
    ipcMain.handle("emrg:configDeleteProfile", async (_e, { name } = {}) => {
      if (typeof name !== "string" || !name.trim()) return { ok: false, kind: "bad_request" };
      const frame = await configCommand("delete_profile", { name: name.trim() }, 20000);
      if (!frame || frame.ok === false) return { ok: false, kind: (frame && frame.kind) || "unreachable" };
      logger.info(`[gui:config] delete name=${name.trim()}`);
      return { ok: true, deleted: frame.deleted || name.trim() };
    });

    ipcMain.handle("emrg:configLogout", async () => {
      const frame = await configCommand("logout", {}, 20000);
      if (!frame || frame.ok === false) return { ok: false, kind: (frame && frame.kind) || "unreachable" };
      // The daemon revokes the token on the service and forgets it here; this machine is
      // unconfigured again, so the report of the old configuration goes with it.
      configExists = false;
      return { ok: true, wasLoggedIn: frame.was_logged_in === true };
    });

    ipcMain.handle("emrg:cancel", async (_e, sessionId) => {
      // The cancel names the *session*, not the connection (rant 2026-09-20T12:50:13).
      // The daemon resolves the turn from the session's own registration and broadcasts
      // the `cancelled` receipt to every client watching it, so a stop asked for here
      // stops the same turn for a peer client — and the peer's stop stops this one's.
      // Nothing is asked for when there is no session to name: a bare `{type:"cancel"}`
      // is not a fallback, it is the defect (the daemon would answer it by resolving
      // *this connection's* last session).
      // G24：无参 → 现在带 sid
      // G141：断连边界——ws 可能已 null/closed（_onClose 后 connected=false），sendCommand 抛异常
      // 不能让它泄漏为 IPC reject → renderer unhandled rejection（对比 sendMessage 的 try-catch 防护）
      const c = activeConn();
      if (sessionId && c?.ws) {
        try { await c.sendCommand("cancel", { session_id: sessionId }); } catch { /* 断连时忽略 */ }
      }
      // P2：cancel 发到当前激活连接（自有流所在连接），并释放其 G65 锁。
      // 这是连接锁（G65 切会话），不是 UI 的乐观陈述：daemon 的会话级 cancelled
      // 回执不带 request_id，故 `daemon_client._classify` 不认领它，锁在此处释放；
      // 「已中断」的文案与 busy 一律由那条回执产生（见 daemonBridge cancelled 分支）。
      c?._releaseOwnStream();
      return { ok: true };
    });

    ipcMain.handle("emrg:cancelQueued", async (_e, { sessionId, requestId } = {}) => {
      // issue #3204: withdraw ONE queued message. Every removal path before this one
      // popped the whole pending list, so a client could only express "drop the queue"
      // — which is why the interface had no delete control to offer.
      //
      // The command is `withdraw_message` (the letter is one row of the session's inbox
      // file now), and the daemon answers `inbox_withdrawn` — the name the command→ack
      // table in `daemon_client.js` maps it to. The acknowledgement carries the queue as
      // it now stands. A failure is reported rather than thrown across IPC: a rejected
      // invoke becomes an unhandled rejection in the renderer (the same guard
      // `emrg:cancel` keeps).
      if (!validateSessionId(sessionId)) return { ok: false, error: "invalid session_id" };
      if (typeof requestId !== "string" || requestId.length < 1 || requestId.length > 64) {
        return { ok: false, error: "invalid request_id" };
      }
      try {
        const res = await requireConn().sendCommandAndWait(
          "withdraw_message",
          { session_id: sessionId, request_id: requestId },
          5000,
        );
        return { ok: true, queue: res?.queue ?? null };
      } catch (err) {
        logger.warn(`[gui:cancelQueued] sid=${sessionId} rid=${requestId} failed: ${err?.message || err}`);
        return { ok: false, error: String(err?.message || err) };
      }
    });

    ipcMain.handle("emrg:pickAgentDir", async () => {
      // G70/G115：只选不写盘（保存才落盘）
      const res = await dialog.showOpenDialog(win, { properties: ["openDirectory"] });
      return res.canceled ? null : res.filePaths[0];
    });

    ipcMain.handle("emrg:pickSandboxRoot", async () => {
      // 额外可写根要一条一字不差的绝对路径（rant 2026-11-20T10:13:12）：手打容易错，
      // 错了只换来一句拒绝。系统选择器点两下就到。macOS 的对话框能同时列文件与目录；
      // Windows/Linux 的对话框一次只能选一种，那里固定为选目录。
      const properties = process.platform === "darwin" ? ["openFile", "openDirectory"] : ["openDirectory"];
      const res = await dialog.showOpenDialog(win, { properties });
      return res.canceled ? null : (res.filePaths[0] ?? null);
    });

    // 宿主 2026-12-22：文件编辑器要能打开任意一个文件，包括任何树都不列的那些。这个通道
    // 只负责「选」——对话框交给系统，回来的是一条绝对路径；读哪一条、开成哪个标签由编辑器
    // 决定，走的是文件树交路径时同一条路。
    ipcMain.handle("emrg:pickFile", async () => {
      const res = await dialog.showOpenDialog(win, { properties: ["openFile"] });
      return res.canceled ? null : (res.filePaths[0] ?? null);
    });
  }

  // ── daemon 生命周期（P2：connManager 为 daemon 唯一 owner）──────────

  // 惰性初始化 connManager（挂事件桥 + 恢复钩子）。
  function ensureConnManager() {
    if (connManager) return connManager;
    connManager = new ConnManager({ logger, isPackaged: app.isPackaged });
    // 每个新会话连接建立时挂 renderer 事件桥（附带 sid；含 recoverAll 重开路径）
    connManager.onOpen((sid, conn, projectPath, resumeSnapshot) => {
      conn.onEvent((type, data) => {
        // P4：消息活动刷新该会话 lastActive（激活/发送/done 更新，写盘防抖 1s）
        if (type === "done" || type === "message_delta") touchOpenSession(sid, projectPath);
        if (win && !win.isDestroyed()) {
          // 主动关闭（切走/删除）不触发断线横幅——真断连/daemon 重启照常转发
          if (type === "disconnected" && conn._intentionalClose) return;
          // 这一帧落在哪个会话下：帧自报的 `session_id` 胜过连接的（rant
          // 2026-11-24T14:29:19，规则与它的取舍在 `frame-route.js`）。`sid` 是这条
          // **连接**为哪个会话开的，无条件盖上去会让一条别人的帧和这个会话自己的帧
          // 在信封上完全一样，而渲染层就是按 `sid` 分桶的 —— 于是那张工具卡被画进
          // 了错误的会话，且它开卡的帧到了、关卡的帧没到，永远转圈。
          win.webContents.send("emrg:event", { type, data, sid: frameSessionId(data, sid) });
        }
      });
      // 打开会话时 daemon 的那份快照（issue #2982）。上面的桥是**现在**才挂上的，
      // 而快照在本次 `resume_session` 的回执里就已经到了——那一刻没有任何监听者，
      // 只挂着等它会被投进一个空集合。所以显式送一次，形状与桥送出去的每一帧相同
      // （`command_result`），渲染层读的就是它：轮的运行与否与开始时刻、沙箱档位、
      // 额外可写根、授权面全在这一帧的 `meta` 里。房间里有桥时别再送第二遍：同一个
      // 回执既被等待者取走、又进入事件流，是 `daemon_client` 那一半的事（它只在确有
      // 监听者时才发得出去，而这里正是没有监听者的那条路）。
      if (resumeSnapshot && resumeSnapshot.type === "resume_result" && win && !win.isDestroyed()) {
        win.webContents.send("emrg:event", { type: "command_result", data: resumeSnapshot, sid });
      }
    });
    // daemon 重启恢复完成后刷新 UI 状态（对齐旧 G41 重连成功块）
    connManager.onRecovered(async () => {
      try {
        const sessions = await listSessions();
        sendToRenderer("sessions", { sessions });
        const pong = await waitForPong();
        // vision = pong 报的生效值（rant 2026-09-17T16:53:02）：模型切换与 [llm] vision
        // 热重载都会移动它，所以它跟着同一次 pong 一起过桥，界面读的就是它。
        sendToRenderer("status", { connected: true, server_id: pong?.identity?.instance_id, model: pong?.model, vision: typeof pong?.vision === "boolean" ? pong.vision : null, current_version: pong?.current_version || "" });
        logger.info("[gui] connManager recovery complete");
      } catch (e) {
        logger.warn(`[gui] post-recovery refresh failed: ${e.message}`);
      }
    });
    return connManager;
  }

  // 当前激活连接：有会话连接用会话连接（同一 daemon，命令通用）；否则 daemon 级连接。
  function activeConn() {
    if (!connManager) return null;
    if (currentSessionId) {
      const c = connManager.get(currentSessionId);
      if (c) return c;
    }
    return connManager.daemonConn();
  }

  // 同步取可用连接（未连 → 抛错，与旧 `if (!client?.connected) throw` 语义一致）。
  function requireConn() {
    const c = activeConn();
    if (!c || !c.connected) throw new Error("daemon not connected");
    return c;
  }

  // 打开（或复用）会话连接；事件桥由 onOpen 钩子统一挂（含 recoverAll 重开）。
  async function openSession(sid, projectPath, { resume = true } = {}) {
    const existing = connManager.get(sid);
    if (existing && existing.connected) {
      touchOpenSession(sid, projectPath); // P4：复用连接也刷新打开会话状态
      return existing;
    }
    const conn = await connManager.open(sid, projectPath, { resume });
    touchOpenSession(sid, projectPath);
    return conn;
  }

  // ── P4 openSessions 簿记 + gui_state.json 持久化 ──────────────────

  // 记录/刷新一个打开会话（复用连接、恢复重开、recoverAll 均刷新）
  // issue #3022：数组顺序就是侧边栏顺序，Map 的插入顺序照着它重建。
  function applyOpenOrder(entries) {
    // 宿主 2026-12-18：侧栏行互相覆盖时无法从日志看出表被谁重建。这一处 clear+重建是整表
    // 换血的唯一入口，前后各取一次 sid 列表，只在真的变了时写一行。
    const before = openSessionsList().map((e) => e.sid);
    openSessions.clear();
    for (const entry of entries) openSessions.set(entry.sid, entry);
    const after = entries.map((e) => e.sid);
    if (before.join(",") !== after.join(",")) {
      logger.info(
        `[gui:open] order before=${before.length} after=${after.length} before_sids=${before.join(",")} after_sids=${after.join(",")}`,
      );
    }
  }

  function touchOpenSession(sid, projectPath, openedAt) {
    // ⚠️ (rant 2026-08-28T22:28:47) 保留已有 v 字段（含 title）：
    // 每次 message_delta 重写时若丢弃 title，侧边栏会在「名字→id」间抖动；
    // 异步 listSessions 拉回的 title 必须跨调用保留。
    //
    // issue #3022：位置与 openedAt 在**第一次**打开时写定，此后只有 lastActive 动，
    // 而 lastActive 只供上限裁剪读。新会话排最上面；已打开的会话原地不动，所以
    // 切会话、来消息、完成帧都不会让任何一行换位置。
    const now = new Date().toISOString();
    const prev = openSessions.get(sid);
    if (prev) {
      // 宿主 2026-12-18：远程会话的目录在另一台机器上，projectPath 是空串，而条目的
      // projectName 装的是那台机器上会话所属的 agent 名（见下面远程分支）。空路径不覆盖它，
      // 否则每来一条消息，侧栏那一行就从 `机器/agent/标题` 退回 `机器//标题`。
      if (projectPath || !isRemoteSessionId(sid)) {
        prev.projectName = projectNameOf(projectPath);
      }
      prev.projectPath = projectPath;
      prev.lastActive = now;
    } else {
      const entry = {
        sid,
        projectName: projectNameOf(projectPath),
        projectPath,
        openedAt: openedAt || now,
        lastActive: now,
      };
      const { entries, evicted } = addOpened(openSessionsList(), entry, DEFAULT_CAP);
      for (const gone of evicted) {
        // 被挤出的条目不能再留着连接：连接还在，就没有任何一行能关掉它。
        connManager?.close(gone);
        logger.info(`[gui:open] evicted longest-inactive sid=${gone} (cap ${DEFAULT_CAP})`);
      }
      applyOpenOrder(entries);
    }
    broadcastOpenSessions();
    // Host, 2026-12-17: a remote conversation's title lives on the machine that owns it.
    // `listSessions(projectPath)` lists this machine's own agent directory and never holds
    // a `remote|…` row, so the entry's title stayed empty and the sidebar fell back to the
    // id — even though the roster's listing carries the title. `list_all_sessions` is the
    // one answer that includes the remote rows (issue #2978).
    if (isRemoteSessionId(sid)) {
      listAllSessions()
        .then((sessions) => {
          const v = openSessions.get(sid);
          if (!v) return;
          const s = sessions.find((x) => x && x.session_id === sid);
          if (!s) return;
          // 宿主 2026-12-18：`list_all_sessions` 的远程行带 `agent` —— 那台机器上这一会话
          // 所属的项目名。侧栏标签是 `机器/agent/会话名`，缺了它中段是空的。
          const agent = typeof s.agent === "string" ? s.agent : "";
          let changed = false;
          if (s.title) {
            v.title = s.title;
            changed = true;
          }
          if (agent && v.projectName !== agent) {
            v.projectName = agent;
            changed = true;
          }
          if (changed) broadcastOpenSessions();
        })
        .catch(() => { /* 拉取失败保持 undefined → 侧边栏 sid 兜底 */ });
      return;
    }
    // 跨项目标题（rant 12:01:44）：异步拉该会话所在项目列表取 title——
    // 找到则 v.title = s.title 并广播（失败/无 title → 保持 undefined → 侧边栏 sid 兜底）
    // 没有路径就没有可问的目录（远程会话的 cwd 在另一台机器上，见 projectNameOf）。
    if (!projectPath) return;
    listSessions(projectPath)
      .then((sessions) => {
        const v = openSessions.get(sid);
        if (!v) return; // 会话已关闭/移除
        const s = sessions.find((x) => x.session_id === sid);
        if (s && s.title) {
          v.title = s.title;
          broadcastOpenSessions();
        }
      })
      .catch(() => { /* 拉取失败保持 undefined → sid 兜底 */ });
  }

  // 激活会话变化（切换/新会话/发送）→ 更新 lastActive + activeSid → 防抖写盘
  function markSessionActive(sid) {
    if (sid && openSessions.has(sid)) {
      openSessions.get(sid).lastActive = new Date().toISOString();
    }
    schedulePersistGuiState();
    broadcastOpenSessions();
  }

  function schedulePersistGuiState() {
    if (guiStateTimer) clearTimeout(guiStateTimer);
    guiStateTimer = setTimeout(() => {
      guiStateTimer = null;
      persistGuiStateNow();
    }, GUI_STATE_DEBOUNCE_MS);
    guiStateTimer.unref?.();
  }

  function persistGuiStateNow() {
    try {
      const entries = [...openSessions.entries()].map(([sid, v]) => ({
        sid,
        projectName: v.projectName,
        projectPath: v.projectPath,
        // issue #3022：openedAt 与数组顺序一起落盘，重启后复原的是读到的那一版。
        openedAt: v.openedAt,
        lastActive: v.lastActive,
      }));
      const state = {
        openSessions: sanitizeOpenSessions(entries), // 写盘侧也守上限 20
        activeSid: currentSessionId,
      };
      saveGuiState(os.homedir(), state);
    } catch (e) {
      logger.warn(`[gui] gui_state.json persist failed: ${e.message}`);
    }
  }

  // 读盘 + 清洗（启动恢复用；损坏/缺失 → 空）
  function readGuiState() {
    try {
      const p = guiStatePath(os.homedir());
      if (!fs.existsSync(p)) return { openSessions: [], activeSid: null };
      const raw = JSON.parse(fs.readFileSync(p, "utf8"));
      return {
        openSessions: sanitizeOpenSessions(raw.openSessions || []),
        activeSid: raw.activeSid || null,
      };
    } catch (e) {
      logger.warn(`[gui] gui_state.json read failed: ${e.message}`);
      return { openSessions: [], activeSid: null };
    }
  }

  // 这台机器上有哪些会话 id（issue #3350）：主语是 daemon 的 agent 注册表，不是某个目录。
  // `list_sessions` 只列**一个** cwd 的会话，所以拿它的返回值当白名单时，别的项目下的
  // 打开会话一条都命中不了 —— 被判失效、删掉、再被 schedulePersistGuiState 写回盘，
  // 重启后侧边栏就空了。读不到注册表 → null，调用方据此一条都不删。
  async function knownSessionIds() {
    try {
      const frame = await requireConn().sendCommandAndWait("list_all_sessions", {}, 5000);
      if (!Array.isArray(frame?.sessions)) return null;
      return new Set(frame.sessions.map((s) => s && s.session_id).filter(Boolean));
    } catch (e) {
      logger.warn(`[gui] list_all_sessions failed, keeping saved open sessions: ${e.message}`);
      return null;
    }
  }

  // P4 slice 2：启动恢复——gui_state.json 中的打开会话（上限 20）逐个重开连接 +
  // resume 重订阅；activeSid 失效 → 第一个有效；注册表里没有的条目跳过 + 重写盘。
  async function restoreOpenSessions() {
    const { openSessions: saved, activeSid } = readGuiState();
    const restorable = restorableOpenSessions(saved, await knownSessionIds());
    // issue #3022：先把盘上的顺序放回 Map（失效条目剔除），再逐条重开连接。恢复的是
    // 用户离开时的位置与打开时刻，不是重开顺序——openSession 走到的 touchOpenSession
    // 见到条目已在，就不会重写 openedAt，也不会把它挪到最上面。
    applyOpenOrder(restorable.slice(0, DEFAULT_CAP));
    let restored = 0;
    for (const entry of restorable) {
      if (restored >= DEFAULT_CAP) break; // 恢复上限（sanitize 已守，双保险）
      try {
        await openSession(entry.sid, entry.projectPath); // resume 重订阅
        restored += 1;
      } catch (e) {
        // 打不开 ≠ 不存在：注册表刚说它在，这里的失败是连接层面的事。条目留着，侧边栏
        // 还能点它重试；删掉就是同一个缺陷换一条路（issue #3350）。
        logger.warn(`[gui] restore session ${entry.sid} failed, kept: ${e.message}`);
      }
    }
    // activeSid：优先恢复原激活；失效 → 第一个有效
    if (openSessions.has(activeSid)) {
      currentSessionId = activeSid;
    } else if (openSessions.size > 0) {
      currentSessionId = openSessionsList()[0].sid;
    }
    schedulePersistGuiState(); // 失效条目剔除后重写盘
    broadcastOpenSessions();
    return restored;
  }

  // 通知 renderer 打开会话列表变化（侧边栏数据源，slice 2）
  // 宿主 2026-12-18：广播是 renderer 那一侧唯一的 openSessions 来源，条数变了却看不见原因，
  // 所以列表或激活会话一变就留一行；touchOpenSession 每条消息都会调用，未变时不写。
  let lastOpenBroadcastKey = "";
  function broadcastOpenSessions() {
    const list = openSessionsList();
    const key = `${list.map((e) => e.sid).join(",")}|${currentSessionId ?? ""}`;
    if (key !== lastOpenBroadcastKey) {
      lastOpenBroadcastKey = key;
      logger.info(
        `[gui:open] broadcast count=${list.length} active=${currentSessionId ?? ""} sids=${list.map((e) => e.sid).join(",")}`,
      );
    }
    sendToRenderer("open_sessions", {
      openSessions: list,
      activeSid: currentSessionId,
    });
  }

  // 关闭会话（保留磁盘数据）：断连 + 移除 + 持久化。P4 slice 2 侧边栏"关闭"入口用。
  async function closeSession(sid) {
    const entry = openSessions.get(sid);
    logger.info(`[gui:close] sid=${sid} was_open=${!!entry}`); // item 10：关闭留一行带 sid 的日志
    connManager?.close(sid); // 主动关闭（_intentionalClose 抑制断线横幅）
    openSessions.delete(sid);
    schedulePersistGuiState();
    if (currentSessionId === sid) currentSessionId = null; // 关闭激活会话 → 无激活
    broadcastOpenSessions();
    return { ok: true, closed: !!entry };
  }

  function openSessionsList() {
    // issue #3022：**不排序**。这里的顺序就是侧边栏的顺序，由打开时刻与拖拽决定；
    // 一旦按 lastActive 排回去，别的会话来一条消息就会把整列挪一次。
    return [...openSessions.entries()].map(([sid, v]) => ({
      sid,
      projectName: v.projectName,
      projectPath: v.projectPath,
      openedAt: v.openedAt,
      lastActive: v.lastActive,
      title: v.title,
    }));
  }

  function guiStateFilePath() {
    return guiStatePath(os.homedir());
  }

  async function ensureConnected() {
    ensureConnManager();
    try {
      await connManager.ensureDaemon();
      logger.info("[gui] connected to emrgd");
      cancelReconnect();
      reconnectDelayMs = 1000; // 退避复位
      daemonStoppedNotified = false; // 节流提示复位（下个生命周期可再提示）
      startHeartbeat(); // rant 2026-08-21T12:44:34：定时探活（断连主动重连）
      sendToRenderer("status", { connected: true });
    } catch (e) {
      const dm = connManager.daemonConn();
      if (dm?._authFailed) {
        // G88：认证失败 → 停止自动重试
        sendToRenderer("status", { connected: false, auth_failed: true, error: e.message });
        return;
      }
      // Rant 2026-08-09T13:16:36 ⑤：spawn 节流命中 → 告知宿主真实原因
      // （含 emrgd.log 尾部），不再无限拉起 daemon。只提示一次，防退避重试
      // 每分钟重复追加系统消息。
      if (String(e.message).includes("after 3 attempts") && !daemonStoppedNotified) {
        daemonStoppedNotified = true;
        sendToRenderer("status", { connected: false, daemon_stopped: true, error: e.message });
      }
      logger.warn(`[gui] ensureConnected failed: ${e.message}`);
      scheduleReconnect();
    }
  }

  // daemon 级重连退避（connManager 重启恢复覆盖会话连接；此处覆盖"无会话连接
  // 时 daemon 连接不可用"的初始/空闲场景）。
  function scheduleReconnect() {
    if (stopping || reconnectTimer) return;
    stopHeartbeat(); // 重连期间不再心跳（心跳失败路径会再调本函数，防叠）
    const delay = reconnectDelayMs;
    reconnectDelayMs = Math.min(reconnectDelayMs * 2, MAX_RECONNECT_DELAY_MS); // 指数退避
    reconnectTimer = setTimeout(async () => {
      reconnectTimer = null;
      sendToRenderer("status", { connected: false, reconnecting: true });
      await ensureConnected();
      if (connManager.daemonConn()?.connected) {
        // G41（P2 改写）：恢复当前会话连接（若 daemon 重启后未由 recoverAll 重开）
        if (currentSessionId && !connManager.get(currentSessionId)) {
          try { await openSession(currentSessionId, resolveSessionCwd(currentSessionId) || DEFAULT_CWD); } catch { /* 会话可能已删 */ }
        }
        const sessions = await listSessions();
        sendToRenderer("sessions", { sessions });
        const pong = await waitForPong();
        // vision = pong 报的生效值（rant 2026-09-17T16:53:02）：模型切换与 [llm] vision
        // 热重载都会移动它，所以它跟着同一次 pong 一起过桥，界面读的就是它。
        sendToRenderer("status", { connected: true, server_id: pong?.identity?.instance_id, model: pong?.model, vision: typeof pong?.vision === "boolean" ? pong.vision : null, current_version: pong?.current_version || "" });
      }
    }, delay);
  }

  function cancelReconnect() {
    if (reconnectTimer) { clearTimeout(reconnectTimer); reconnectTimer = null; }
  }

  async function waitForPong(timeoutMs = 3000, connOverride = null) {
    const conn = connOverride || activeConn();
    if (!conn || !conn.connected) return null; // 未连接 → 直接超时语义（不抛）
    return new Promise((resolve) => {
      const off = conn.onEvent((type, data) => {
        if (type === "pong") {
          off();
          clearTimeout(timer);
          resolve(data);
        }
      });
      const timer = setTimeout(() => { off(); resolve(null); }, timeoutMs);
      conn.sendCommand("ping");
    });
  }

  // ── 心跳探活（rant 2026-08-21T12:44:34）─────────────────────
  function startHeartbeat() {
    if (heartbeatTimer || stopping) return;
    heartbeatTimer = setInterval(() => { _heartbeatTick(); }, HEARTBEAT_MS);
    logger.info(`[gui] heartbeat started (every ${HEARTBEAT_MS / 1000}s)`);
  }

  function stopHeartbeat() {
    if (heartbeatTimer) { clearInterval(heartbeatTimer); heartbeatTimer = null; }
  }

  async function _heartbeatTick() {
    if (stopping) { stopHeartbeat(); return; }
    const conn = connManager?.daemonConn();
    if (!conn) return;
    if (!conn.connected) {
      // daemon 级断连无人监听（旧缺陷）→ 心跳主动补触发重连
      logger.warn("[gui] heartbeat: daemon connection dropped — scheduling reconnect");
      stopHeartbeat();
      scheduleReconnect();
      return;
    }
    const pong = await waitForPong(3000, conn);
    if (!pong) {
      logger.warn("[gui] heartbeat: no pong from daemon — scheduling reconnect");
      stopHeartbeat();
      try { conn.close(); } catch { /* ignore */ }
      scheduleReconnect();
      return;
    }
    // Rant 2026-08-21T14:38:27：升级判断——installed_version（磁盘实时）≠
    // current_version（进程内存运行版本）且 installed 非空 → 发专用 upgrade 事件
    // （不复用 status，避免 handleStatus 副作用刷屏），由 renderer 弹横幅。
    if (pong.installed_version && pong.installed_version !== pong.current_version) {
      // Rant 2026-11-22T13:43:13: a frame that was never emitted left no trace, so "no
      // upgrade pending" and "the producer never ran" read identically in this file.
      // One line per installed version says which of the two it was.
      if (pong.installed_version !== lastUpgradeAnnounced) {
        lastUpgradeAnnounced = pong.installed_version;
        logger.info(`[gui] upgrade pending: installed ${pong.installed_version} ≠ running ${pong.current_version}`);
      }
      sendToRenderer("upgrade", {
        current_version: pong.current_version || "",
        installed_version: pong.installed_version,
      });
    }
    // Windows 一键升级（宿主 2026-12-15）：这段只在能以安装器自更新的机器上跑。daemon
    // 没被问过时 pong 里没有读数，就每 5 分钟问一次（daemon 侧缓存住答案，多数请求不
    // 碰网络）；读数确实更新、且不是磁盘上那个正在等重启的版本，就把提示推给界面一次。
    if (SELF_UPDATE) {
      if (Date.now() - lastReleaseCheckAt >= RELEASE_CHECK_MS) {
        lastReleaseCheckAt = Date.now();
        try {
          await conn.sendCommandAndWait("check_update", {}, 20000);
        } catch (e) {
          logger.warn(`[gui] check_update failed: ${e.message}`);
        }
      }
      const latest = pong.latest_release || null;
      const pendingRestart = pong.installed_version && pong.installed_version !== pong.current_version;
      const alreadyOnDisk = pendingRestart && latest && latest.version === pong.installed_version;
      if (latest && latest.is_newer && latest.tag && !alreadyOnDisk && latest.tag !== lastAnnouncedRelease) {
        lastAnnouncedRelease = latest.tag;
        logger.info(`[gui] update available: ${latest.tag} (running ${pong.current_version || "unknown"})`);
        sendToRenderer("update_available", {
          tag: latest.tag,
          version: typeof latest.version === "string" ? latest.version : "",
        });
      }
    }
  }

  async function listSessions(cwd = DEFAULT_CWD) {
    try {
      const frame = await requireConn().sendCommandAndWait("list_sessions", { cwd }, 5000);
      return frame.sessions || [];
    } catch (e) {
      logger.warn(`[gui] list_sessions failed: ${e.message}`);
      return [];
    }
  }

  // The whole register's sessions, this machine's and the other machines' (issue #2978).
  // The remote rows are the only place a `remote|…` id's title can be read from.
  async function listAllSessions() {
    try {
      const frame = await requireConn().sendCommandAndWait("list_all_sessions", {}, 5000);
      return frame.sessions || [];
    } catch (e) {
      logger.warn(`[gui] list_all_sessions failed: ${e.message}`);
      return [];
    }
  }

  function sendToRenderer(type, data) {
    if (win && !win.isDestroyed()) {
      win.webContents.send("emrg:event", { type, data });
    }
  }

  // ── 内嵌浏览器（rant 2026-11-25T11:10:45）──────────────────────────
  //
  // 这个视图存在的理由就是在应用里显示远程页面。挡住它变成 nav-policy 那条规则的漏洞的是
  // 两件事：它是一个**独立**的 view（sandbox + contextIsolation，页面碰不到 window.emrg；
  // 它挂的那个 preload 在非 file: 文档里一件事都不做），以及下面这些策略全部装在它自己的
  // 分区上，绝不落到默认 session。

  /** 把浏览器的策略装到它自己的分区上。
   *
   *  三者都挂在 Session 上而不是 WebContents 上：装在默认 session 上就等于同时装了应用
   *  自己的界面——放行一次权限会连界面一起放行，清一次数据会连列宽和语言一起清掉。 */
  function applyBrowserPolicy(browserSession, contents) {
    browserSession.setPermissionRequestHandler((_wc, permission, callback) => {
      callback(permissionGranted(permission));
    });
    // 请求处理器只回答「问」的那一半；不设 check 处理器时，一部分 API 仍走 Chromium 默认。
    browserSession.setPermissionCheckHandler(() => permissionGranted("check"));
    // 下载只预填一个文件名，绝不调 setSavePath——调用它就是把保存框换成一次静默落盘；
    // 不调用时 Electron 才走自己的例行程序弹出保存框。
    browserSession.on("will-download", (_event, item) => {
      item.setSaveDialogOptions(saveDialogOptions(item.getFilename()));
    });
    // -3 = 用 Chromium 自己的校验结论：有效证书照常打开，无效证书显示错误页，两端都不越权。
    browserSession.setCertificateVerifyProc((_request, callback) => callback(certificateResult()));

    // 要新窗口的链接在同一个 view 里打开；deny 掉的是「另开一个没有策略的窗口」。
    contents.setWindowOpenHandler(({ url }) => {
      const target = newWindowTarget(url);
      if (target) void contents.loadURL(target);
      return { action: "deny" };
    });
    // Electron 31 给这个事件的监听器只传**一个** details 对象（`.d.ts` 的
    // `WebContentsWillFrameNavigateEventParams`：url / isMainFrame 是它的属性）。写成
    // `(event, url, isInPlace, isMainFrame)` 会让这两个名字都是 undefined，判断恒假，
    // 策略静默失效——所以判断搬进纯函数，这里只负责把对象交给它。
    contents.on("will-frame-navigate", (details) => {
      if (blocksMainFrameNavigation(details)) details.preventDefault();
    });
    // 开发者工具：F12 与 ⌥⌘I（其它平台 Ctrl+Alt+I），右键菜单的 Inspect 走 inspectElement。
    contents.on("before-input-event", (event, input) => {
      if (input.type !== "keyDown") return;
      const key = String(input.key || "").toLowerCase();
      const inspector = key === "f12" || ((input.meta || input.control) && input.alt && key === "i");
      if (!inspector) return;
      event.preventDefault();
      contents.openDevTools({ mode: "detach" });
    });
    contents.on("context-menu", (_event, params) => {
      Menu.buildFromTemplate([
        { label: "Inspect", click: () => contents.inspectElement(params.x, params.y) },
      ]).popup();
    });
  }

  /** 懒创建浏览器视图：第一次进浏览器模式才建，之后一直复用（页面因此不重新加载）。 */
  function ensureBrowserView() {
    if (browserView) return browserView;
    const browserSession = session.fromPartition(BROWSER_PARTITION);
    const view = new WebContentsView({
      webPreferences: {
        partition: BROWSER_PARTITION,
        sandbox: true,
        contextIsolation: true,
        nodeIntegration: false,
        // 只为本地页面上的批注而挂，而它只能挂在视图上：Electron 没有「按导航换 preload」
        // 这回事。所以边界由文档自己判——preload 在任何非 `file:` 文档里第一件事就是返回，
        // 一个监听器也不装；主进程也不采信页面的话，只认自己记着的那个地址。远程页面因此
        // 既拿不到界面，也发不出消息，browser-policy.js 那条边界没有松。
        preload: path.join(__dirname, "annotation-preload.js"),
      },
    });
    applyBrowserPolicy(browserSession, view.webContents);
    // 每次载入都要重新说一遍：preload 是随文档跑的，新文档的第一件事就是把自己置成关，而编辑器
    // 那一栏的开关还亮着。不补这一句，翻一次页批注就悄悄没了，界面上没有任何东西说为什么。
    view.webContents.on("did-finish-load", () => {
      if (!view.webContents.isDestroyed()) {
        view.webContents.send("emrg:annoMode", browserAnnoOn);
      }
    });
    // 页面自己也会换地址：点链接、前进后退、`location.href`。所以「现在是哪一页」不能只在
    // `loadURL` 那一处记——不跟着走，重载会重载上一次输入的那个地址，页面批注算出来的文件
    // 也是错的那一份。`did-navigate-in-page` 是同一个地址里的锚点跳转，历史也跟着动。
    const trackNav = () => {
      if (view.webContents.isDestroyed()) return;
      browserUrl = view.webContents.getURL() || null;
      browserMtimeMs = fileMtimeMs(browserUrl);
      pushNavState();
    };
    view.webContents.on("did-navigate", trackNav);
    view.webContents.on("did-navigate-in-page", trackNav);
    browserView = view;
    return view;
  }

  /**
   * 清掉视图自己的历史（宿主 2026-12-30）。
   *
   * 视图只有一个，历史却会跨文件累积：给 B 打开浏览器模式之后按「后退」，回到的是 A 那一页，
   * 而界面上的 tab 还写着 B、地址栏还是 A 的地址。所以换文件时清一次，「后退」只在本文件这一页
   * 的历史里走；同一个文件里从地址栏跳走的那些页仍然留着。
   */
  function clearBrowserHistory() {
    const contents =
      browserView && !browserView.webContents.isDestroyed() ? browserView.webContents : null;
    if (!contents) return;
    // Electron 31 的接口挂在 webContents 上，32 起搬到 navigationHistory。
    if (typeof contents.clearHistory === "function") contents.clearHistory();
    else if (
      contents.navigationHistory &&
      typeof contents.navigationHistory.clear === "function"
    ) {
      contents.navigationHistory.clear();
    }
  }

  /**
   * 把「现在在哪、能不能退、能不能进」告诉界面（宿主 2026-12-12T14:30）。
   *
   * 这三个答案只有视图自己知道，所以问它，不在这里另存一份历史——两份历史必然有一份是旧的，
   * 而旧的这一份会让一个真能点的按钮变成灰的。
   */
  function pushNavState() {
    if (!win || win.isDestroyed()) return;
    const contents =
      browserView && !browserView.webContents.isDestroyed() ? browserView.webContents : null;
    win.webContents.send("emrg:browserNav", {
      url: contents ? contents.getURL() || null : null,
      canGoBack: contents ? contents.canGoBack() : false,
      canGoForward: contents ? contents.canGoForward() : false,
    });
  }

  /**
   * 前进或后退一格。
   *
   * 走视图自己的历史，而不是把上一个地址重新 `loadURL` 一遍：重新载入会丢掉滚动位置、表单里
   * 填了一半的字和页面自己写下的状态，而真实浏览器的「后退」找回的是那一页本身。走到头什么
   * 也不做——按钮那一侧已经灰了，这是同一句话在服务端的一半。
   */
  function stepBrowser(direction) {
    const contents =
      browserView && !browserView.webContents.isDestroyed() ? browserView.webContents : null;
    if (!contents) return { ok: false, error: "nothing_loaded" };
    if (direction < 0) {
      if (!contents.canGoBack()) return { ok: false, error: "no_history" };
      contents.goBack();
      return { ok: true };
    }
    if (!contents.canGoForward()) return { ok: false, error: "no_history" };
    contents.goForward();
    return { ok: true };
  }

  /** 把视图挂进窗口（只挂一次）。 */
  function attachBrowserView(view) {
    if (browserAdded || !win || win.isDestroyed()) return;
    win.contentView.addChildView(view);
    browserAdded = true;
  }

  /** 让视图跟着 renderer 量出来的那一格走；量不出格子（栏收起、没有浏览器 tab）就隐藏。 */
  function updateBrowserBounds() {
    if (!browserView || !win || win.isDestroyed()) return;
    const rect = browserVisible && !browserObscured ? browserRect(browserBox) : null;
    if (!rect) { browserView.setVisible(false); return; }
    browserView.setBounds(rect);
    browserView.setVisible(true);
  }

  /** 本地文件那一刻的 mtime；不是文件、读不到，都答 null（答案只用来判断「还是不是那一份」）。 */
  function fileMtimeMs(url) {
    if (typeof url !== "string" || !/^file:/i.test(url)) return null;
    try {
      return fs.statSync(fileURLToPath(url)).mtimeMs;
    } catch {
      return null;
    }
  }

  /**
   * 把地址装进视图。同一个地址、磁盘上那份文件也没变，就不重新 load——「切回来页面还在原处」。
   * 文件变了就必须重读（issue #3229）：本地面板存在的理由就是边改边看，视图里那一份是旧的，
   * 面板就白开了。判断在 browser-policy.js 里，这里只把 mtime 交上去。
   */
  async function loadBrowserUrl(target) {
    const view = ensureBrowserView();
    attachBrowserView(view);
    // 屏幕上现在是什么。一次失败的导航以前会留下一个已挂上、空白的视图，把本来能用的页面
    // 一起带走（issue #3229），所以失败时要能放回去。
    const previous = browserUrl;
    const mtimeMs = fileMtimeMs(target);
    if (pageStillCurrent({ target, loaded: browserUrl, loadedMtimeMs: browserMtimeMs, mtimeMs })) {
      // 没有重新载入也要答一次：界面刚切回这个 tab，那份地址在切换时已经被它清掉了。
      pushNavState();
      return { ok: true, url: target };
    }
    try {
      await view.webContents.loadURL(target);
      browserUrl = target;
      browserMtimeMs = mtimeMs;
      // 一次成功的载入也是一次历史变化：新地址进了历史，前一页才可以后退回去。
      pushNavState();
      return { ok: true, url: target };
    } catch (e) {
      logger.warn(`[gui] browser load failed: ${e.message}`);
      if (previous && previous !== target) {
        try {
          await view.webContents.loadURL(previous);
        } catch (restoreError) {
          logger.warn(`[gui] browser restore failed: ${restoreError.message}`);
        }
      }
      return { ok: false, error: String(e.message || "load_failed") };
    }
  }

  /**
   * 重载当前地址（issue #3229）：说「重载」的人要的就是再读一次，所以「同一个地址不再 load」
   * 这条规则在这里被显式绕过。本地文件绕开缓存，改过的内容才会出现。
   */
  async function reloadBrowser(raw) {
    if (!browserView || !browserUrl) return { ok: false, error: "nothing_loaded" };
    let target = browserUrl;
    if (typeof raw === "string" && raw.trim()) {
      const current = parseRemoteUrl(browserUrl);
      const parsed = addressTarget(raw, current === null ? undefined : { remoteSid: current.sid });
      if (!parsed.ok) return { ok: false, error: parsed.error };
      target = parsed.url;
    }
    if (target === browserUrl) {
      browserView.webContents.reloadIgnoringCache();
      browserMtimeMs = fileMtimeMs(target);
      return { ok: true, url: target };
    }
    return loadBrowserUrl(target);
  }

  /**
   * 打开（或切回）浏览器 tab：`url` 优先，否则是这个 HTML 文件的地址。
   *
   * 宿主 2026-12-26：远程来源也打开了。那台机器上的页面走 `emrg-remote:`，字节由它的 daemon
   * 送来，所以同目录的 css/js 与图片按相对地址照样加载；仍然不去本机找一个同名文件。
   */
  async function showBrowser(p, url, origin) {
    let remoteSid = null;
    try {
      remoteSid = sidOfOrigin(origin);
    } catch {
      return { ok: false, error: "invalid" };
    }
    const options = remoteSid === null ? undefined : { remoteSid };
    let target = null;
    if (typeof url === "string" && url.trim()) {
      const parsed = addressTarget(url, options);
      if (!parsed.ok) return { ok: false, error: parsed.error };
      target = parsed.url;
    } else if (typeof p === "string" && p.trim()) {
      if (remoteSid !== null) {
        if (!/\.html?$/i.test(p.trim())) return { ok: false, error: "not_html" };
        target = remoteUrlOf(remoteSid, p.trim());
        if (target === null) return { ok: false, error: "invalid" };
      } else {
        const abs = path.resolve(p.trim());
        if (!/\.html?$/i.test(abs)) return { ok: false, error: "not_html" };
        if (!fs.existsSync(abs)) return { ok: false, error: "file_not_found" };
        target = pathToFileURL(abs).href;
      }
    } else {
      return { ok: false, error: "invalid" };
    }
    const key = `${origin ?? ""}\u0000${typeof p === "string" ? p.trim() : ""}\u0000${
      typeof url === "string" ? url.trim() : ""
    }`;
    const switched = browserFileKey !== null && browserFileKey !== key;
    const loaded = await loadBrowserUrl(target);
    if (!loaded.ok) return loaded;
    browserFileKey = key;
    if (switched) {
      // 换文件：清掉共用的历史，再报一次「现在能不能退」——清完就是不能退。
      clearBrowserHistory();
      pushNavState();
    }
    browserVisible = true;
    updateBrowserBounds();
    return loaded;
  }

  /** 地址栏：把打进去的文本当成地址来读，读不出来就把理由交给界面。 */
  async function navigateBrowser(raw) {
    // 现在的页在哪台机器上，这一段文本就往哪台机器读（远程页里输 `/p/a.html` 说的是那一台）。
    const current = parseRemoteUrl(browserUrl);
    const parsed = addressTarget(raw, current === null ? undefined : { remoteSid: current.sid });
    if (!parsed.ok) return { ok: false, error: parsed.error };
    const loaded = await loadBrowserUrl(parsed.url);
    if (!loaded.ok) return loaded;
    browserVisible = true;
    updateBrowserBounds();
    return loaded;
  }

  /** 切走 tab、收起栏、关标签：只隐藏。销毁会把页面连同滚动位置一起丢掉。 */
  function hideBrowser() {
    browserVisible = false;
    updateBrowserBounds();
  }

  // ── 应用生命周期 ────────────────────────────────────────

  app.on("second-instance", () => {
    if (win) {
      if (win.isMinimized()) win.restore();
      win.focus();
    }
  });

  // ── Phase 4 AppImage 自解压（rant #12 §5 R65/R88/R93）──────────
  // AppImage 是自解压安装器：首次运行把 resourcesPath/runtime 复制到
  // ~/.emrg/install/（稳定路径，非 AppImage 挂载），并建 ~/.local/bin/emrg 软链。
  // 仅 Linux（process.env.APPIMAGE 存在）；macOS/Windows 由安装器直接放置。
  function ensureAppImageExtracted() {
    if (process.platform !== "linux" || !process.env.APPIMAGE) return;
    const home = os.homedir();
    const installBin = path.join(home, ".emrg", "global", "install", "bin");
    if (fs.existsSync(installBin)) return; // 已解压
    const runtimeSrc = path.join(process.resourcesPath, "runtime");
    if (!fs.existsSync(runtimeSrc)) return;
    try {
      // R88：先 mkdir ~/.local/bin 否则 symlinkSync ENOENT
      fs.mkdirSync(path.join(home, ".local", "bin"), { recursive: true });
      // R93：250MB 复制期间显示"正在安装 EMRG..."提示防误判卡死
      if (win && !win.isDestroyed()) {
        win.webContents.send("emrg:event", { type: "status", data: { connected: false, installing: true } });
      }
      fs.cpSync(runtimeSrc, path.join(home, ".emrg", "global", "install"), { recursive: true });
      const link = path.join(home, ".local", "bin", "emrg");
      if (!fs.existsSync(link)) {
        fs.symlinkSync(path.join(home, ".emrg", "global", "install", "bin", "emrg"), link, "file");
      }
      logger.info("[gui] AppImage runtime extracted to ~/.emrg/global/install/");
    } catch (e) {
      logger.error("[gui] AppImage extraction failed (retry on next launch)", e);
    } finally {
      if (win && !win.isDestroyed()) {
        win.webContents.send("emrg:event", { type: "status", data: { connected: false, installing: false } });
      }
    }
  }

  app.whenReady().then(() => {
    registerIpc();
    createWindow();
    ensureAppImageExtracted(); // R65：自解压归 main.js（electron-builder AppRun 无官方自定义）
    app.on("activate", () => {
      if (BrowserWindow.getAllWindows().length === 0) createWindow();
    });
  });

  app.on("window-all-closed", () => {
    stopping = true;
    cancelReconnect();
    stopHeartbeat(); // rant 2026-08-21T12:44:34：退出清理心跳定时器
    persistGuiStateNow(); // P4：退出前冲刷未落盘的打开会话状态（防抖 timer 取消）
    connManager?.closeAll(); // P2：关闭全部会话连接 + daemon 级连接
    // 窗口关闭自动销毁子 view（R5-⑤ 无需手动清理）；复位状态防二次使用
    browserView = null;
    browserAdded = false;
    browserVisible = false;
    browserUrl = null;
    browserMtimeMs = null;
    browserBox = null;
    if (process.platform !== "darwin") app.quit();
  });

  process.on("uncaughtException", (e) => logger.error("[gui] uncaughtException", e));
  // 没人接的 promise 不会走上面那一条：Electron 主进程里它默认沉进控制台，而打包后的应用
  // 没有终端。宿主 2026-12-13 报「点了没反应」，能查下去靠的就是这一行落进 emrg-gui.log。
  process.on("unhandledRejection", (reason) => logger.error("[gui] unhandledRejection", reason));
}
