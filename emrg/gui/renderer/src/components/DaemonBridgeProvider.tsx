import { createContext, useContext, useEffect, useRef, useState, type ReactNode } from "react";
import {
  createDaemonBridge,
  type DaemonBridge,
  type DaemonEventFrame,
  type InitResult,
  type SendMessagePayload,
} from "../lib/daemonBridge";
import { createTranscriptStore, type TranscriptStore } from "../lib/transcript";
import { useI18n, type TranslateFn } from "../lib/i18n";

/**
 * DaemonBridgeProvider — Batch 5 slice 2：daemon-event context 层（设计文档 §4.1
 * AppProviders）。PR #1016 的 lib/daemonBridge.ts 是纯逻辑地基；本组件把它接进
 * React 树：
 *
 * - 创建 TranscriptStore（聊天区状态机，与 TranscriptView 共享同一实例）和
 *   DaemonBridge（订阅 window.emrg.onEvent，发送走 window.emrg.sendMessage）。
 * - context 暴露 { bridge, transcript }；`useDaemonBridge()` 消费（Shell 及后续
 *   slice 的组件用它取会话列表 / 连接状态 / 聊天状态机）。
 * - 桥在 effect 中创建：StrictMode dev 双挂载时 dispose 清理第一次订阅（无泄漏），
 *   生产构建 StrictMode 为 no-op，单次挂载；value 就绪前一帧渲染 null。
 * - 非 Electron 环境（window.emrg 缺失）优雅降级：onEvent 返回 no-op 取消函数、
 *   sendMessage 以传入 requestId resolve —— 浏览器预览 / 单测不崩溃，store 可用。
 * - 🔧 Batch 5 修复（rant 2026-08-27T10:53:38）：挂载时调用 window.emrg.init() 并把
 *   返回值（connected/sessions/openSessions/model/serverId/evolutionCount 等）融合进
 *   bridge store。vanilla boot（app.js run 调 window.emrg.init()，line 73）用返回值
 *   初始化 config/sessions/open_sessions/model/connected；React 版此前只订阅
 *   onEvent/sendMessage、从未调 init → main.js ensureConnected() 从不执行 → GUI 永不
 *   连 daemon（常显断连）。此改动恢复 renderer 的 init 职责，不再依赖 main 兜底拉起。
 */

export interface DaemonBridgeContextValue {
  bridge: DaemonBridge;
  transcript: TranscriptStore;
  /**
   * 重新读一次启动状态（`window.emrg.init()` → `applyInit`）。
   *
   * 登录、选 profile、填 Key 之后要用它：`connected` 只由 `applyInit` 写，而这三步
   * 各自由 daemon 与 main 落定——界面这一侧能做的就是把那次读数再取一遍。
   */
  reinit: () => void;
}

const DaemonBridgeContext = createContext<DaemonBridgeContextValue | null>(null);

/** preload.js 暴露的 window.emrg 最小形状（init/onEvent/sendMessage 三个通道） */
interface EmrgWindow {
  emrg?: {
    /**
     * 会话终端的两个通道（docs/20261225-终端.html §03）。在这里点名，理由与上面每个
     * 通道相同：preload.js 已经暴露了 `terminal` / `terminalSend`，名字缺在这份字面量
     * 里就变成 `undefined`，桥把它答成「这条通道没有」，面板于是永远打不开终端。
     */
    terminal?: (p: {
      sessionId: string;
      command: string;
      params?: Record<string, unknown>;
    }) => Promise<unknown>;
    terminalSend?: (p: {
      sessionId: string;
      command: string;
      params?: Record<string, unknown>;
    }) => Promise<unknown>;
    init?: () => Promise<InitResult>;
    onEvent?: (cb: (evt: DaemonEventFrame) => void) => () => void;
    sendMessage?: (p: SendMessagePayload) => Promise<{ requestId?: string }>;
    /**
     * The two optional channels the bridge needs as well, and the reason this
     * interface is not just "init/onEvent/sendMessage" any more: a method that
     * exists in preload.js but is absent from *this* literal reaches the bridge as
     * `undefined`, and the bridge then answers from its no-op default — which for
     * `respondApproval` meant the GUI's approval dialog sent nothing at all (rant
     * 2026-09-29T15:52:38, GUI half; found 2026-10-08).
     */
    setSandbox?: (p: { sessionId: string; mode: string }) => Promise<unknown>;
    /**
     * One conversation's model, or the daemon's own when no session is named (host
     * request, 2026-12-14, GUI half). Named here for the same reason as the others:
     * preload.js exposes `emrg:setModel`, and a name missing from *this* literal
     * reaches the bridge as `undefined`, which it reports as "this build cannot do
     * it" — a chip that opens its picker and then switches nothing.
     */
    setModel?: (p: { model: string; sessionId?: string }) => Promise<unknown>;
    /**
     * This machine's MCP configuration and every server's state (host request,
     * 2026-12-15). Listed here for the same reason as the channels above: a name
     * missing from *this* literal reaches the bridge as `undefined`, and the
     * settings page then reads "this build cannot ask" as "no MCP servers".
     */
    getMcp?: () => Promise<unknown>;
    /** The account's machines, and the two edits the settings page offers (host, 2026-12-16). */
    listMachines?: () => Promise<unknown>;
    listGroupCandidates?: () => Promise<unknown>;
    createGroup?: (p: unknown) => Promise<unknown>;
    listGroups?: () => Promise<unknown>;
    listGroupMessages?: (p: unknown) => Promise<unknown>;
    sendGroupMessage?: (p: unknown) => Promise<unknown>;
    groupEdit?: (p: unknown) => Promise<unknown>;
    groupDelete?: (p: unknown) => Promise<unknown>;
    renameMachine?: (p: { machineId: string; name: string }) => Promise<unknown>;
    deleteMachine?: (p: { machineId: string }) => Promise<unknown>;
    /** The global `[mcp]` default-enabled switches. */
    setMcp?: (p: { enabled?: boolean; servers?: Record<string, boolean> }) => Promise<unknown>;
    /** One conversation's MCP server selection; `servers: null` = follow global. */
    setSessionMcp?: (p: { sessionId: string; servers: string[] | null }) => Promise<unknown>;
    /**
     * The model table plus which one a conversation is on. Listed for the same
     * reason, with one difference worth naming: a missing *read* channel must not
     * reach the picker as an empty list, because "this build cannot ask" and
     * "there is nothing to choose" render as the same empty menu.
     */
    listModels?: (p?: { sessionId?: string }) => Promise<unknown>;
    /**
     * The session's extra writable roots (rant 2026-10-09T09:43:39, GUI half).
     * Listed here for the same reason as the two above: preload.js exposes it,
     * and a name missing from *this* literal reaches the bridge as `undefined`,
     * which the bridge reports as "this build cannot do it" — a GUI that opens
     * the dialog and then sends nothing.
     */
    setSandboxRoots?: (p: {
      sessionId: string;
      op: "add" | "remove" | "list";
      path?: string;
    }) => Promise<unknown>;
    respondApproval?: (p: {
      sessionId: string;
      requestId: string;
      approved: boolean;
    }) => Promise<{ ok?: boolean }>;
    /**
     * The prompts the host typed in one session, as the daemon holds them
     * (issue #2349, part 2/2). Named here for the same reason as the four above:
     * preload.js exposes `emrg:listInputHistory`, and a name missing from *this*
     * literal reaches the bridge as `undefined`, which the bridge reports as
     * "this build cannot do it" — so the composer's ↑ has no list to walk, in a
     * build that ships the whole recall path.
     */
    listInputHistory?: (p: { sessionId: string }) => Promise<{ entries?: unknown[]; hasMore?: boolean }>;
    /**
     * 宿主 2026-12-26：远程会话实时答复里的图片。preload.js 已暴露 `localizeImages`，
     * 名字缺在这份字面量里就变成 undefined，桥把它读成「这条通道没有」——正文里的远程
     * 路径于是永远停在破图上，和历史那半边修好之前一模一样。
     */
    localizeImages?: (p: { sessionId: string; paths: string[] }) => Promise<Record<string, string>>;
    /**
     * The inspector's two trees (issue #3026): one directory level, and the two roots.
     * Named in *this* literal for the same reason as the four above — a channel missing
     * here reaches the bridge as `undefined`, which it reads as "this build cannot do
     * it", so the column would say it cannot list directories in a build that can.
     */
    listFiles?: (p: { path: string }) => Promise<{ entries?: unknown[]; truncated?: boolean }>;
    /**
     * The right-hand editor's file read (issue #3068): one file's text, or the daemon's
     * reason it has none. Named here for the reason documented on `usageWindow` below —
     * a channel missing from this literal reaches the bridge as `undefined`, which the
     * bridge reads as "this build cannot read files".
     */
    /** Host, 2026-12-18: whole-file bytes for the document preview. */
    readFileBytes?: (p: { path: string }) => Promise<{
      data?: string;
      size?: number | null;
      error?: string | null;
      errorCode?: string | null;
    }>;
    /** Host, 2026-12-18: Word / PowerPoint converted to PDF on the owning machine. */
    convertOffice?: (p: { path: string }) => Promise<{
      data?: string;
      size?: number | null;
      error?: string | null;
      errorCode?: string | null;
    }>;
    readFile?: (p: {
      path: string;
      startLine?: number;
      lineLimit?: number;
    }) => Promise<{
      content?: string;
      binary?: boolean;
      truncated?: boolean;
      totalLines?: number | null;
      size?: number | null;
      error?: string | null;
      errorCode?: string | null;
    }>;
    /**
     * The right-hand editor's disk probe and its write-back (preload.statFile /
     * preload.writeFile), for the same reason `usageWindow` below carries its own note: a
     * channel missing from this literal reaches the bridge as `undefined`, its `saveFile`
     * answers `null`, and every layer under it is complete while nothing is ever written.
     */
    statFile?: (p: { path: string }) => Promise<{
      exists?: boolean;
      mtime?: number | null;
      size?: number | null;
    }>;
    writeFile?: (p: {
      path: string;
      content: string;
      sessionId: string;
    }) => Promise<{ mtime?: number | null; size?: number | null }>;
    sessionRoots?: (p: {
      sessionId: string;
    }) => Promise<{ agentRoot?: string | null; sessionRoot?: string | null }>;
    /**
     * The daemon's rolling 24-hour token window (rant 2026-11-20T09:54:50).
     *
     * Same class of defect as the ones above, and the reason it went unnoticed for a
     * whole release: every layer below this literal was complete — preload exposed
     * `emrg:usageWindow`, main.js handled it, the daemon answered, the bridge polled it
     * every 15 seconds — and the band still showed three `—`, because `emrg.usageWindow`
     * was undefined here, so the bridge took its "this build cannot ask" branch and never
     * armed the timer. A channel is only as present as this literal.
     */
    usageWindow?: (p?: { sessionId?: string | null }) => Promise<{
      input?: unknown;
      cache?: unknown;
      output?: unknown;
      /** The named session's share of the same window (issue #3072). */
      session?: { input?: unknown; cache?: unknown; output?: unknown };
      windowStart?: unknown;
      windowEnd?: unknown;
    }>;
    /**
     * Close an open session, and reorder that list (preload.closeSession /
     * preload.reorderOpenSessions).
     *
     * The two the guard in DaemonBridgeProvider.test.tsx found beside `usageWindow`:
     * `createDaemonBridge` takes both off the object it is handed, so with no entry here
     * its own `closeSession` / `reorderOpenSessions` answered `false` — "this build
     * cannot do it" — while the shell, reaching `window.emrg` directly, worked. One
     * working caller hid a broken bridge method. They are named here so the bridge's
     * answer is an answer rather than a shrug.
     */
    closeSession?: (p: { sessionId: string }) => Promise<{ ok?: boolean; closed?: boolean }>;
    reorderOpenSessions?: (p: { sids: string[] }) => Promise<unknown>;
    /**
     * The configuration login's channels (`LoginGate.tsx`). Named here for the same reason
     * as the ones above: a name missing from this literal reaches the component as
     * `undefined`, and the gate then reports "this build cannot do it" — a screen whose
     * buttons send nothing, which is the defect this whole file's comments are about.
     */
    configState?: () => Promise<unknown>;
    configLoginStart?: () => Promise<unknown>;
    configLoginPoll?: (p: { deviceCode: string }) => Promise<unknown>;
    configSwitchProfile?: (p: { name: string }) => Promise<unknown>;
    configCreateProfile?: (p: { name: string }) => Promise<unknown>;
    configLogout?: () => Promise<unknown>;
    openExternal?: (p: { url: string }) => Promise<unknown>;
  };
}

export function DaemonBridgeProvider({ children }: { children: ReactNode }) {
  const { t } = useI18n();
  // t 每次渲染可能是新函数对象（无 I18nProvider 时 useI18n 回退路径每帧新建），
  // 若把 t 放进 effect deps 会无限重建桥（事件处理时翻译需取最新 t）→ 用 ref 桥接：
  // 桥只在挂载时创建一次（deps []），翻译始终委托给 tRef.current（最新词典）。
  const tRef = useRef(t);
  tRef.current = t;
  const [value, setValue] = useState<DaemonBridgeContextValue | null>(null);

  useEffect(() => {
    const tt: TranslateFn = (key, params) => tRef.current(key, params);
    const transcript = createTranscriptStore({ t: tt });
    const bridge = createDaemonBridge({
      onEvent: (cb) => {
        const emrg = (window as unknown as EmrgWindow).emrg;
        return emrg?.onEvent ? emrg.onEvent(cb) : () => {};
      },
      emrg: {
        init: async () => {
          const emrg = (window as unknown as EmrgWindow).emrg;
          if (!emrg?.init) return {};
          return emrg.init();
        },
        sendMessage: async (p) => {
          const emrg = (window as unknown as EmrgWindow).emrg;
          if (!emrg?.sendMessage) return { requestId: p.requestId };
          return emrg.sendMessage(p);
        },
        // Both wrappers read `window.emrg` per call (like the two above, to tolerate a
        // late-injected bridge) and **throw** when the channel is absent, because the
        // bridge distinguishes the two answers: a missing method is "this build cannot
        // do it" (`false`), which a wrapper that always resolved would misreport as
        // "done". Same reason the refusal path is a `throw` here and not a silent no-op.
        setSandbox: async (p) => {
          const emrg = (window as unknown as EmrgWindow).emrg;
          if (!emrg?.setSandbox) throw new Error("setSandbox unavailable");
          return emrg.setSandbox(p);
        },
        // The roots op, on the same terms: read `window.emrg` per call, and throw
        // rather than resolve when the channel is missing, so the bridge's `false`
        // keeps meaning "this build cannot do it" instead of "done".
        setSandboxRoots: async (p) => {
          const emrg = (window as unknown as EmrgWindow).emrg;
          if (!emrg?.setSandboxRoots) throw new Error("setSandboxRoots unavailable");
          return emrg.setSandboxRoots(p);
        },
        // Without this the GUI's approval dialog answered nothing: the click reached
        // `bridge.respondApproval`, found `emrg.respondApproval` undefined and returned
        // false, while `emrg:respondApproval` sat in main.js and preload.js unreached —
        // the daemon then held the confined call until its own timeout refused it
        // (rant 2026-09-29T15:52:38, GUI half).
        respondApproval: async (p) => {
          const emrg = (window as unknown as EmrgWindow).emrg;
          if (!emrg?.respondApproval) throw new Error("respondApproval unavailable");
          return emrg.respondApproval(p);
        },
        // The session's input history, on the same terms as the four above: read
        // `window.emrg` per call, and throw when the channel is missing rather than
        // resolve an empty list — "this build cannot ask" and "the host typed nothing"
        // must not look the same from the keyboard (issue #2349, part 2/2).
        listInputHistory: async (p) => {
          const emrg = (window as unknown as EmrgWindow).emrg;
          if (!emrg?.listInputHistory) throw new Error("listInputHistory unavailable");
          return emrg.listInputHistory(p);
        },
        // 宿主 2026-12-26：远程会话实时答复里的图。每次调用重读 `window.emrg`，缺通道就
        // throw——桥的 catch 让正文原样留着（破图），而不是把它当成「都换好了」。
        localizeImages: async (p) => {
          const emrg = (window as unknown as EmrgWindow).emrg;
          if (!emrg?.localizeImages) throw new Error("localizeImages unavailable");
          return emrg.localizeImages(p);
        },
        // The inspector's two trees (issue #3026), on the same terms again: read
        // `window.emrg` per call, and throw when the channel is missing so the bridge's
        // `null` keeps meaning "this build cannot ask" rather than "the directory is
        // empty" — the two render as different sentences on purpose.
        listFiles: async (p) => {
          const emrg = (window as unknown as EmrgWindow).emrg;
          if (!emrg?.listFiles) throw new Error("listFiles unavailable");
          return emrg.listFiles(p);
        },
        // The editor's file read (issue #3068), on the same terms once more.
        readFile: async (p) => {
          const emrg = (window as unknown as EmrgWindow).emrg;
          if (!emrg?.readFile) throw new Error("readFile unavailable");
          return emrg.readFile(p);
        },
        // Host, 2026-12-18: the whole bytes of one file for the document preview
        // (PDF, spreadsheet, Word/PowerPoint) — `readFile` pages text and cannot serve one.
        readFileBytes: async (p) => {
          const emrg = (window as unknown as EmrgWindow).emrg;
          if (!emrg?.readFileBytes) throw new Error("readFileBytes unavailable");
          return emrg.readFileBytes(p);
        },
        // Host, 2026-12-18: Word / PowerPoint — the owning machine runs LibreOffice and the
        // answer is the converted PDF's bytes.
        convertOffice: async (p) => {
          const emrg = (window as unknown as EmrgWindow).emrg;
          if (!emrg?.convertOffice) throw new Error("convertOffice unavailable");
          return emrg.convertOffice(p);
        },
        // Both throw rather than resolve a hollow answer. A missing write channel resolved
        // as `null` reaches the panel as "saved, and the disk reported nothing", which
        // takes the dirty dot off a file nobody wrote; the panel's own catch keeps the dot
        // and prints the reason, which is the promise item 3 makes.
        statFile: async (p) => {
          const emrg = (window as unknown as EmrgWindow).emrg;
          if (!emrg?.statFile) throw new Error("statFile unavailable");
          return emrg.statFile(p);
        },
        writeFile: async (p) => {
          const emrg = (window as unknown as EmrgWindow).emrg;
          if (!emrg?.writeFile) throw new Error("writeFile unavailable");
          return emrg.writeFile(p);
        },
        sessionRoots: async (p) => {
          const emrg = (window as unknown as EmrgWindow).emrg;
          if (!emrg?.sessionRoots) throw new Error("sessionRoots unavailable");
          return emrg.sessionRoots(p);
        },
        // 会话终端的两个通道（docs/20261225-终端.html §03），照上面同一套：每次调用重读
        // `window.emrg`，缺通道就 throw——桥把它折成 `null`（有应答的五个）或沉默（两个
        // 不等应答的），面板因此显示「打不开」而不是显示一个空终端。
        terminal: async (p) => {
          const emrg = (window as unknown as EmrgWindow).emrg;
          if (!emrg?.terminal) throw new Error("terminal unavailable");
          return emrg.terminal(p);
        },
        terminalSend: async (p) => {
          const emrg = (window as unknown as EmrgWindow).emrg;
          if (!emrg?.terminalSend) throw new Error("terminalSend unavailable");
          return emrg.terminalSend(p);
        },
        // The 24-hour window, on the same terms and for the same reason: read
        // `window.emrg` per call, and throw when the channel is missing rather than
        // resolve an empty reading — "the daemon did not answer" and "nothing was spent
        // in 24 hours" are different claims, and only the bridge may tell them apart.
        // The throw lands in `refreshUsageWindow`'s catch, which keeps the previous
        // reading, so a failed read shows the last number instead of a zero.
        // The session the bridge is asking about rides through unchanged (issue #3072):
        // this wrapper's job is to be present and to throw, never to decide which
        // conversation the reading describes.
        usageWindow: async (p) => {
          const emrg = (window as unknown as EmrgWindow).emrg;
          if (!emrg?.usageWindow) throw new Error("usageWindow unavailable");
          return emrg.usageWindow(p);
        },
        closeSession: async (p) => {
          const emrg = (window as unknown as EmrgWindow).emrg;
          if (!emrg?.closeSession) throw new Error("closeSession unavailable");
          return emrg.closeSession(p);
        },
        // One conversation's model (host request, 2026-12-14, GUI half), on the same
        // terms: read `window.emrg` per call, and throw when the channel is missing
        // rather than resolving — the bridge answers `false` for "this build cannot
        // do it", and a wrapper that always resolved would report "switched" for a
        // click that never left the renderer.
        setModel: async (p) => {
          const emrg = (window as unknown as EmrgWindow).emrg;
          if (!emrg?.setModel) throw new Error("setModel unavailable");
          return emrg.setModel(p);
        },
        // The three MCP channels (host request, 2026-12-15), on the same terms: read
        // `window.emrg` per call and throw when the channel is missing, so the bridge
        // can answer `false` / `null` for "this build cannot do it" rather than
        // reporting a configuration it never read.
        getMcp: async () => {
          const emrg = (window as unknown as EmrgWindow).emrg;
          if (!emrg?.getMcp) throw new Error("getMcp unavailable");
          return emrg.getMcp();
        },
        setMcp: async (p) => {
          const emrg = (window as unknown as EmrgWindow).emrg;
          if (!emrg?.setMcp) throw new Error("setMcp unavailable");
          return emrg.setMcp(p);
        },
        setSessionMcp: async (p) => {
          const emrg = (window as unknown as EmrgWindow).emrg;
          if (!emrg?.setSessionMcp) throw new Error("setSessionMcp unavailable");
          return emrg.setSessionMcp(p);
        },
        // The model table, and the same distinction one layer up: "this build cannot
        // ask" must not reach the picker as an empty list, which would read as
        // "there is nothing to choose" and leave the host with no way to tell the two
        // apart. The throw lands in the bridge's catch, which answers `null`, and the
        // picker says it could not read the list.
        listModels: async (p) => {
          const emrg = (window as unknown as EmrgWindow).emrg;
          if (!emrg?.listModels) throw new Error("listModels unavailable");
          return emrg.listModels(p);
        },
        reorderOpenSessions: async (p) => {
          const emrg = (window as unknown as EmrgWindow).emrg;
          if (!emrg?.reorderOpenSessions) throw new Error("reorderOpenSessions unavailable");
          return emrg.reorderOpenSessions(p);
        },
        listMachines: async () => {
          const emrg = (window as unknown as EmrgWindow).emrg;
          if (!emrg?.listMachines) throw new Error("listMachines unavailable");
          return emrg.listMachines();
        },
        // 群一页的五条通道（宿主 2027-01-02）：与「机器」那三条同一形状 —— 缺一个就抛，
        // 抛出去由 bridge 收成 null，页面说的是「读不到」，不是「没有群」。
        listGroupCandidates: async () => {
          const emrg = (window as unknown as EmrgWindow).emrg;
          if (!emrg?.listGroupCandidates) {
            throw new Error("listGroupCandidates unavailable");
          }
          return emrg.listGroupCandidates();
        },
        createGroup: async (p) => {
          const emrg = (window as unknown as EmrgWindow).emrg;
          if (!emrg?.createGroup) throw new Error("createGroup unavailable");
          return emrg.createGroup(p);
        },
        listGroups: async () => {
          const emrg = (window as unknown as EmrgWindow).emrg;
          if (!emrg?.listGroups) throw new Error("listGroups unavailable");
          return emrg.listGroups();
        },
        sendGroupMessage: async (p) => {
          const emrg = (window as unknown as EmrgWindow).emrg;
          if (!emrg?.sendGroupMessage) throw new Error("sendGroupMessage unavailable");
          return emrg.sendGroupMessage(p);
        },
        listGroupMessages: async (p) => {
          const emrg = (window as unknown as EmrgWindow).emrg;
          if (!emrg?.listGroupMessages) throw new Error("listGroupMessages unavailable");
          return emrg.listGroupMessages(p);
        },
        groupEdit: async (p) => {
          const emrg = (window as unknown as EmrgWindow).emrg;
          if (!emrg?.groupEdit) throw new Error("groupEdit unavailable");
          return emrg.groupEdit(p);
        },
        groupDelete: async (p) => {
          const emrg = (window as unknown as EmrgWindow).emrg;
          if (!emrg?.groupDelete) throw new Error("groupDelete unavailable");
          return emrg.groupDelete(p);
        },
        renameMachine: async (p) => {
          const emrg = (window as unknown as EmrgWindow).emrg;
          if (!emrg?.renameMachine) throw new Error("renameMachine unavailable");
          return emrg.renameMachine(p);
        },
        deleteMachine: async (p) => {
          const emrg = (window as unknown as EmrgWindow).emrg;
          if (!emrg?.deleteMachine) throw new Error("deleteMachine unavailable");
          return emrg.deleteMachine(p);
        },
      },
      transcript,
      t: tt,
    });
    // 🔧 Batch 5 修复：挂载即 init，把 init 返回值（连接状态/会话列表/model 等）
    // 融合进 store。vanilla boot 语义：init 成功（config_exists && api_key_configured）
    // 才置 connected=true；config/key 缺失则由 main 返回 config_exists=false /
    // api_key_configured=false → connected 保持 false（UI 显示"未配置"降级，不崩）。
    void (async () => {
      try {
        const result = await (window as unknown as EmrgWindow).emrg?.init?.();
        if (result) bridge.applyInit(result);
      } catch (e) {
        // init 失败（daemon 未就绪/通道缺失）：静默降级，连接状态由后续事件驱动
        console.error("[emrg] gui init failed", e);
      }
    })();
    // 登录 / 选 profile / 填 Key 之后的那一次重读。与上面开局那一跳是同一条链，
    // 只是发起者从"挂载"换成了"宿主刚把机器配置好"。
    const reinit = (): void => {
      void (async () => {
        try {
          const result = await (window as unknown as EmrgWindow).emrg?.init?.();
          if (result) bridge.applyInit(result);
        } catch (e) {
          console.error("[emrg] gui reinit failed", e);
        }
      })();
    };
    setValue({ bridge, transcript, reinit });
    return () => bridge.dispose();
  }, []);

  if (!value) return null;
  return <DaemonBridgeContext.Provider value={value}>{children}</DaemonBridgeContext.Provider>;
}

/** 消费 hook：返回 { bridge, transcript }；Provider 之外调用抛错（接线错误快速暴露） */
export function useDaemonBridge(): DaemonBridgeContextValue {
  const ctx = useContext(DaemonBridgeContext);
  if (!ctx) throw new Error("useDaemonBridge must be used within DaemonBridgeProvider");
  return ctx;
}

/**
 * The same context, for a consumer that may be mounted outside the provider.
 *
 * The settings panel logs out from the shell, under the provider — but its tests mount
 * the panel alone, with no bridge and no Electron. Logging out has to re-read the boot
 * state so the login gate covers the screen again, and that `reinit` lives in this
 * context; "no provider here" is a panel with no shell to tell, not a wiring error.
 */
export function useDaemonBridgeOptional(): DaemonBridgeContextValue | null {
  return useContext(DaemonBridgeContext);
}
