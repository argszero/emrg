import { useCallback, useEffect, useMemo, useReducer, useRef, useState } from "react";
import { useI18n } from "../lib/i18n";
import { onViewRequest } from "../lib/viewRequest";
import { logLine } from "../lib/log";
import { useSnapshotStore } from "../hooks/useSnapshotStore";
import { useDaemonBridge } from "./DaemonBridgeProvider";
import { createProdMarkdownRenderer } from "../lib/vendorMarkdown";
import { dialogReducer, initialDialogState } from "../lib/dialog";
import { ConfirmDialog } from "./ConfirmDialog";
import { ApprovalDialog } from "./ApprovalDialog";
import { TaskFormDialog, type TaskFormPayload } from "./TaskFormDialog";
import { RantDialog } from "./RantDialog";
import type { AgentRec, RantRec, ScheduledRec, TaskRec } from "../lib/workspaceView";
import type { SessionRow } from "../lib/openSession";
import { machineIdOfRemote, resolveEntryTitle, sessionLabel, type SessionInfo } from "../lib/sidebar";
import {
  GroupDialogs,
  GroupDrawer,
  GroupList,
  GroupPane,
  memberAddress,
  type GroupCandidate,
  type GroupMessage,
  type GroupRow,
  type GroupSessionTarget,
} from "./GroupsView";
import { SessionColumn } from "./SessionColumn";
import { IconRail } from "./IconRail";
import { StatusBand } from "./StatusBand";
import { ModelChip } from "./ModelChip";
import { McpChip } from "./McpChip";
import { UsageRanking } from "./UsageRanking";
import type { UsageSegment } from "../lib/usageRanking";
import { SearchOverlay } from "./SearchOverlay";
import { ResizeHandle } from "./ResizeHandle";
import { TerminalPanel, type TerminalPanelHandle } from "./TerminalPanel";
import {
  HANDLE_WIDTH,
  LEFT_COLUMN_DEFAULT,
  LEFT_COLUMN_MIN,
  LS_LEFT_WIDTH,
  LS_RIGHT_WIDTH,
  LS_TERMINAL_HEIGHT,
  LS_TERMINAL_OPEN,
  RAIL_WIDTH,
  RIGHT_COLUMN_DEFAULT,
  RIGHT_COLUMN_MIN,
  TERMINAL_HEIGHT_DEFAULT,
  clampTerminalHeight,
  clampWidth,
  columnBounds,
  mergeSessionRows,
  persistColumnWidth,
  sessionHits,
  storedColumnWidth,
  terminalHeightBounds,
  type SidebarViewId,
} from "../lib/cockpit";
import {
  composeMessage,
  normalizeRegion,
  pageSizeOf,
  regionPxOf,
  regionSelector,
  sourceLine,
  type ComposeItem,
} from "../lib/annotation";
import { EditorPanel, type EditorPanelHandle } from "./EditorPanel";
import { LeftTrees } from "./LeftTrees";
import { WorkspaceView, type WorkspaceViewId } from "./WorkspaceView";
import { TranscriptView, type ScrollMemory } from "./TranscriptView";
import { Composer, type CommandRouting } from "./Composer";
import { DialogHost, type DialogHostHandle } from "./DialogHost";
import {
  HISTORY_PAGE,
  type HistoryPageState,
  applyHistoryPage,
  createHistoryPages,
  historyPageState,
  loadBarKey,
  unloadedRecords,
} from "../lib/history";
import { replayHistoryRecords, replayHistoryRecordsPrepend, type HistoryRecord } from "../lib/historyReplay";

/**
 * Shell — the page's five sections (issue #2969).
 *
 * 横向五段：IconRail(60) → 会话栏(218) → 拖拉把手(6) → 正文(flex:1, min-width:0) →
 * 拖拉把手(6) → 检查栏(262)。两栏的宽度与开合都住在这里：一个会卸载的组件记不住
 * 自己的宽度，而拖动之所以能移动宽度，正是因为宽度写在行内而不是样式表里。
 *
 * 旧的 Sidebar（分组 + 历史列表）与旧的 ResultPanel（自带 resizer / 产物 tab /
 * 英文空态）没有兼容层，整块删除；新做的东西只挂在这套骨架上。
 *
 * 早期 Batch 备注（Sidebar/ResultPanel 的接线）：
 * + Batch 5 slice 3 核心聊天回路接线 + slice 4 对话框路由）。
 *
 * Batch 5 slice 3：把 daemon 实时数据接到聊天回路——
 * - TranscriptView 消费共享 TranscriptStore（bridge.transcript），按 activeSid 切片
 *   （一切 store 按 sid 键控，会话串线防护 #977）；
 * - Composer 发送走 window.emrg.sendMessage（默认注入），busy 受控于 daemon 广播的
 *   busyBySid（done/cancelled/error 释放锁，#655 队列注入协议）；
 * - Sidebar 点击切换 activeSid；open_sessions 广播到达且无激活会话时自动选第一个
 *   （vanilla app.js 同语义）；
 * - ResultPanel 绑定 activeSid（per-session Tab/产物隔离）。
 *
 * Batch 5 slice 4：/指令路由到 DialogHost——
 * - Composer onCommand → Shell 路由（/help /memory /skills /rewind /rename /delete
 *   /sessions /open /resume → DialogHost；/clear /compact /version /image → runDirect）；
 * - Sidebar 新对话/打开会话按钮 → NewSessionDialog / OpenSessionDialog；
 * - DialogHost 统一持有对话框状态 + window.emrg 数据加载（vanilla dialogs.js 语义）。
 *
 * Batch 5 slice 5：workspace 视图切换——
 * - activeView 状态（"sessions" | agents | tasks | rants | settings），vanilla
 *   app.js switchView 语义：点当前面板再点一次 → toggle 回会话视图；点其他面板 →
 *   切换；点 💬 → 回会话视图；
 * - 面板视图激活时隐藏会话 chrome（transcript/composer/检查栏 —— vanilla
 *   setWorkspaceChrome("panel")），sessions 视图显示完整会话区；
 * - Sidebar nav rail（#side-nav）高亮当前视图 + onSwitchView 接线；
 * - WorkspaceView 数据接线：面板激活加载 listAgents/listTasks/listRants，项目会话子视图
 *   listAgentSessions，动作 switch-session / add-agent / delete-agent / trigger-task。
 */
/** Shell 用到的 workspace 数据桥方法（与 preload.js 通道对齐） */
interface WorkspaceBridge {
  listAgents(): Promise<AgentRec[]>;
  listAgentSessions(p: { projectPath: string }): Promise<{ sessions: SessionRow[] }>;
  /**
   * Every registered agent's sessions, in one answer (issue #2978). Optional because a
   * packaged client from before the message existed answers `undefined`, and the
   * overlay then shows what the app state already holds instead of nothing at all.
   */
  listAllSessions?(): Promise<{ sessions: SessionInfo[] }>;
  listTasks(): Promise<TaskRec[]>;
  listRants(p: { status?: string }): Promise<RantRec[]>;
  switchSession(p: { sessionId: string; projectPath?: string }): Promise<unknown>;
  /**
   * 开一条新会话（`emrg:newSession`；issue #3251）。id 由主进程本地生成、记成当前会话
   * 并落盘 —— 不问 daemon 要件何事，所以「没有会话时发送」不必先让宿主自己去建一条。
   *
   * 可选：这条消息比某些已装客户端新，未接线时「没有会话时发送」退回原来那句提示，
   * 而不是把消息发给一个说不出来的会话。
   */
  newSession?(p?: { projectPath?: string }): Promise<{ session_id: string }>;
  /**
   * 关掉一条打开的会话（`emrg:closeSession`；磁盘数据保留）。
   *
   * 可选：这条消息比某些已装客户端新，未接线时 Shell 退回「什么都不做」而不是清屏 ——
   * 清掉一份还归那条会话所有的内容，等于凭空丢掉它。
   */
  closeSession?(p: { sessionId: string }): Promise<unknown>;
  /**
   * 拖拽调序（`emrg:reorderOpenSessions`；issue #3022）：把整份新顺序交给主进程。
   *
   * 顺序的唯一真源在主进程 —— 它收下、落盘、广播，列表照那次广播画。这里再排一次
   * 就是第二个真源，而两个真源打架的样子就是「列表跳一下」。
   *
   * 可选：这条消息比某些已装客户端新，未接线时那次拖拽落空，列表不动。
   */
  reorderOpenSessions?(p: { sids: string[] }): Promise<unknown>;
  pickAgentDir(): Promise<{ path?: string } | null>;
  /**
   * The system's own file chooser, answering one absolute path (or `null` when the host
   * closed it) — the editor's door to a file no tree lists (host, 2026-12-22). Optional: a
   * build whose preload predates the channel can say nothing, and the editor then draws no
   * button rather than one that cannot answer.
   */
  pickFile?(): Promise<string | null>;
  registerAgent(p: { path: string }): Promise<{ ok?: boolean; path?: string }>;
  removeAgent(p: { name: string; path?: string }): Promise<{ ok?: boolean; error?: string; protected?: boolean }>;
  triggerTask(p: { name: string }): Promise<unknown>;
  taskCreate(p: TaskFormPayload): Promise<unknown>;
  taskUpdate(p: Partial<TaskFormPayload> & { name: string }): Promise<unknown>;
  /**
   * 间隔下限（issue #2490）：daemon 的 `MIN_INTERVAL`，由 `tasks_list` 帧上报。
   * 渲染层不保留第二份数字 —— 拿不到就没有预检，由 daemon 权威校验。
   */
  taskLimits?(): Promise<{ minInterval?: number }>;
  taskDelete(p: { name: string }): Promise<unknown>;
  /** 定时消息（宿主 2027-01-01）：整台机器排着的记录，以及按 schedule_id 删除。 */
  listScheduled?(): Promise<ScheduledRec[]>;
  cancelScheduled?(p: { schedule_id: string }): Promise<unknown>;
  taskTemplateList(): Promise<{ name: string }[]>;
  sendRant(p: { message: string; agent?: string }): Promise<{ ok?: boolean; count?: number }>;
  /** 删除一条 rant（issue #2959 item 7）——`ok: false` 表示账本里没有这一行 */
  deleteRant?(p: { timestamp: string }): Promise<{ ok?: boolean; notice?: string }>;
  /**
   * 升级横幅重启（rant 2026-09-01T20:09:41）：调 emrg:restartDaemon —— 完整 stop
   * 链（TUI→daemon，--skip-gui 跳过 GUI 防自杀）→ GUI 自己 relaunch → 新 GUI
   * ensureDaemon 用新安装代码 spawn 新 daemon。此前仅重启 GUI 外壳导致版本号死循环
   * （daemon 内存 _run_version 不更新 → 心跳持续报版本差 → 横幅永不消失）。
   */
  restartDaemon?(): Promise<unknown>;
  /** Host, 2026-12-17: 「会话升级」 — say which version the emrg-upgrade session must install. */
  sendMessage?(p: { sessionId: string | null; text: string; requestId?: string }): Promise<unknown>;
  /**
   * 宿主 2026-12-23：下载并核对这次 release（三个平台同一条路）。返回 `ok:false`
   * 时旧版本还在跑，界面把原因说给宿主听。
   */
  installUpdate?(p: { tag: string; version: string; source?: boolean }): Promise<{ ok?: boolean; error?: string; already?: boolean }>;
  /** 宿主 2026-12-23：把下载好的那一份交给独立进程（结束 EMRG、换文件、重新启动）。 */
  applyUpdate?(): Promise<{ ok?: boolean; error?: string }>;
  /** /model 直切模型（rant 2026-09-01T20:22:00：对齐 TUI，preload.js 已暴露 emrg:setModel） */
  setModel?(p: { model: string }): Promise<unknown>;
  /** 历史按需加载（rant 2026-09-01T20:19:40：GUI 打开会话不显示历史——链路从未接线） */
  listHistory?(p: {
    sessionId: string;
    limit?: number;
    /** @deprecated 距最新的 offset；历史加载已改游标（rant 2026-09-20T18:58:44） */
    offset?: number;
    /** rant 2026-09-02T10:03:29：true → daemon 同时返回 user + assistant 消息 */
    includeAssistant?: boolean;
    /**
     * rant 2026-09-20T18:58:44：true → daemon 返回**完整有序的记录序列**——含
     * `tool_result`、含只带 `tool_calls` 的助手记录，每条带绝对 `record_index`，
     * 且不再附 `preview`（回放优先取 preview 曾把 5064 字的回答显示成 81 字）。
     */
    includeRecords?: boolean;
    /** 稳定游标：只取 `record_index < beforeIndex` 的记录（分页不再用 offset 计数） */
    beforeIndex?: number;
  }): Promise<{
    messages?: HistoryRecord[];
    hasMore?: boolean;
  }>;
  /**
   * The group page (host, 2027-01-02). The roster lives in the configuration service and
   * reaches this machine through the daemon, so all five of these are one command each.
   */
  listGroupCandidates?: () => Promise<{
    candidates: Array<{
      address: string;
      title?: string;
      agent?: string;
      session_id?: string;
      machine_id?: string;
    }>;
    error?: string | null;
  }>;
  createGroup?: (p: {
    name: string;
    members: string[];
  }) => Promise<{ ok: boolean; group_id?: string; error?: string }>;
  listGroups?: () => Promise<{ groups: GroupRow[]; linked: boolean; error: string | null }>;
  listGroupMessages?: (p: { groupId: string }) => Promise<{
    messages?: GroupMessage[];
    error?: string | null;
  }>;
  sendGroupMessage?: (p: {
    groupId: string;
    message: string;
    mention: string[];
  }) => Promise<{ ok: boolean; text?: string; error?: string }>;
  groupEdit?: (p: {
    groupId: string;
    edit: { name?: string; paused?: boolean; add?: string[]; remove?: string[] };
  }) => Promise<{ ok: boolean; error?: string }>;
  groupDelete?: (p: { groupId: string }) => Promise<{ ok: boolean; error?: string }>;
}

function wsBridge(): WorkspaceBridge | undefined {
  return (window as unknown as { emrg?: WorkspaceBridge }).emrg;
}

export function Shell() {
  const { t } = useI18n();
  const { bridge, transcript } = useDaemonBridge();
  const appState = useSnapshotStore(bridge.store);
  const [activeSid, setActiveSid] = useState<string | null>(null);
  const [activeView, setActiveView] = useState<"sessions" | WorkspaceViewId>("sessions");
  // ── The cockpit's four pieces of shell state (issue #2959) ──
  //
  // Column widths and what is open live here rather than in the components they size:
  // a column that unmounts takes its own state with it, so a width held inside the
  // sidebar would reset every time the host hid and showed it. The width is written
  // inline (never in a stylesheet), which is what makes a drag able to move it, and it
  // is remembered under one key per column so closing one never forgets the other.
  const [leftWidth, setLeftWidth] = useState(() => storedColumnWidth(LS_LEFT_WIDTH, LEFT_COLUMN_DEFAULT));
  const [rightWidth, setRightWidth] = useState(() => storedColumnWidth(LS_RIGHT_WIDTH, RIGHT_COLUMN_DEFAULT));
  const [leftOpen, setLeftOpen] = useState(true);
  // The right column starts closed (host, 2026-12-03): it holds the file editor, which is
  // something the host asks for on purpose, so the conversation keeps the width until then.
  // Nothing remembers this choice — closed is the beginning of every launch, and opening a
  // file from the session column is what opens it.
  const [rightOpen, setRightOpen] = useState(false);
  // ── 会话终端面板（docs/20261225-终端.html §02）──
  //
  // 开合与高度记在这里，理由与三个栏宽相同：面板一收就卸载，宿主下午开的那个 shell
  // 不该下次开窗时又从头收起。面板按会话挂（`key={activeSid}`），换会话看到的是那个
  // 会话自己的终端——shell 活在 daemon 里，收起面板不动它们。
  const [terminalOpen, setTerminalOpen] = useState(() => {
    try {
      return localStorage.getItem(LS_TERMINAL_OPEN) === "1";
    } catch {
      return false;
    }
  });
  const [terminalHeight, setTerminalHeight] = useState(() =>
    clampTerminalHeight(
      storedColumnWidth(LS_TERMINAL_HEIGHT, TERMINAL_HEIGHT_DEFAULT),
      typeof window !== "undefined" ? window.innerHeight : 900,
    ),
  );
  const terminalPanelRef = useRef<TerminalPanelHandle | null>(null);
  // 右键的可能是此刻没在看的那个会话：请求在这儿等到它成为当前会话（见 openTerminalFor）。
  const [terminalRequest, setTerminalRequest] = useState<{
    sid: string;
    cwd: string | null;
  } | null>(null);
  // 请求等到它那个会话成了当前会话，才交给面板。
  useEffect(() => {
    if (!terminalRequest || !terminalOpen) return;
    if (terminalRequest.sid !== activeSid) return;
    terminalPanelRef.current?.requestOpen(terminalRequest.cwd);
    setTerminalRequest(null);
  }, [terminalRequest, terminalOpen, activeSid]);
  const [searchOpen, setSearchOpen] = useState(false);
  // Host, 2026-12-16: machine id → the name the account gave it, so a remote
  // conversation in the list shows "mbp" where the id's first 8 characters stood.
  const [machineNames, setMachineNames] = useState<Record<string, string>>({});
  // The group roster (host, 2027-01-02). Read once per visit to the page and again after
  // every change, because the daemon answers each change with the roster itself.
  const [groups, setGroups] = useState<GroupRow[] | null>(null);
  const [groupCandidates, setGroupCandidates] = useState<GroupCandidate[]>([]);
  const [groupsLinked, setGroupsLinked] = useState(true);
  const [groupsError, setGroupsError] = useState<string | null>(null);
  // 点进一个群（宿主 2027-01-02 17:23「是的，看起来是对的。可以去实现了」）：左栏列表里被选
  // 中的那一行，主区就是它的对话；成员与群设置收在主区右边的抽屉里，新建群与加成员是弹层。
  const [activeGroupId, setActiveGroupId] = useState<string | null>(null);
  const [groupHistory, setGroupHistory] = useState<Record<string, GroupMessage[]>>({});
  const [groupHistoryError, setGroupHistoryError] = useState<Record<string, string>>({});
  const [groupSettingsOpen, setGroupSettingsOpen] = useState(false);
  const [groupNewOpen, setGroupNewOpen] = useState(false);
  const [groupAddOpen, setGroupAddOpen] = useState(false);
  const groupHistoryAsked = useRef<Set<string>>(new Set());
  // The remote machines named in the open list: refetched on mount, when a new one
  // appears, and when the window leaves the settings page (where a name is edited).
  const remoteMachineKey = appState.openSessions
    .map((o) => machineIdOfRemote(o.sid))
    .filter(Boolean)
    .sort()
    .join(",");
  useEffect(() => {
    let live = true;
    void bridge
      .machineNames()
      .then((names) => {
        if (live) setMachineNames(names);
      })
      .catch(() => {});
    return () => {
      live = false;
    };
    // `connected` is the dependency that was missing (host, 2026-12-17): the first fetch
    // ran at mount, before the daemon connection was up, so `emrg:listMachines` threw
    // and `machineNames` returned {} — and nothing asked again until the window changed
    // view or a new machine appeared, so the sidebar kept printing the id's first 8
    // characters for a machine the account has named.
  }, [bridge, remoteMachineKey, activeView, appState.connected]);
  // The window width is read once and then tracked: the left column's ceiling is what
  // the window leaves the body, so it has to be a live number, not a constant.
  const [windowWidth, setWindowWidth] = useState(() =>
    typeof window === "undefined" ? 1440 : window.innerWidth,
  );
  const dialogHost = useRef<DialogHostHandle>(null);
  // `/rewind` picked a message and that message's text goes back into the composer
  // (issue #2384). A request, not a controlled value: the input's live content belongs
  // to the host, so each pick carries a fresh id and the composer applies it once.
  const [composerInsert, setComposerInsert] = useState<{ id: number; text: string } | null>(null);
  const composerInsertSeq = useRef(0);
  // A batch of annotations is sent as if it had been typed (issue #3296): the transcript composes
  // the message and this layer turns it into one request for the composer, which owns the rest.
  const [composerSend, setComposerSend] = useState<{ id: number; text: string } | null>(null);
  const composerSendSeq = useRef(0);
  // workspace 面板数据（Batch 5 接线：项目/任务/Rant 真实列表 + 项目会话）
  const [agents, setAgents] = useState<AgentRec[]>([]);
  const [tasks, setTasks] = useState<TaskRec[]>([]);
  const [scheduled, setScheduled] = useState<ScheduledRec[]>([]);
  const [rants, setRants] = useState<RantRec[]>([]);
  const [projectSessions, setAgentSessions] = useState<SessionRow[] | null>(null);
  const [projectSessionsError, setAgentSessionsError] = useState<string | null>(null);
  // 切会话被拒时的可见提示（issue #2637）：拒绝必须落在人操作的那个面板上，
  // 而不是一个不在屏幕上的转录或一个未处理的 Promise。
  const [switchError, setSwitchError] = useState<string | null>(null);
  // Host, 2026-12-17: why an update install did not start. The settings page closes
  // as soon as the switch opens emrg-upgrade, so this banner in the main area is
  // where the host reads the reason instead of a hint on a page that is gone.
  const [installNotice, setInstallNotice] = useState<string | null>(null);
  const [dialogState, dispatch] = useReducer(dialogReducer, initialDialogState);
  // Batch 5 slice 8：任务表单 + Rant 对话框（vanilla openTaskForm/openRantForm 语义）
  const [taskForm, setTaskForm] = useState<{ task: TaskRec | null } | null>(null);
  /** 间隔下限：daemon 上报的值（undefined = 还没问到，表单就不预检） */
  const [minInterval, setMinInterval] = useState<number | undefined>(undefined);
  const [rantOpen, setRantOpen] = useState(false);
  const [taskTypes, setTaskTypes] = useState<string[]>([]);
  // 升级横幅（rant 2026-08-27T21:54:51：React 迁移丢 upgrade 事件）：dismissed 记录
  // 已提示过的 installed 版本（vanilla state.lastKnownVersion 语义——心跳每 15s 重发
  // 同一版本，不重复弹）；restarting 防重复点击（relaunch 后进程即退出）。
  const [dismissedUpgrade, setDismissedUpgrade] = useState<string | null>(null);
  const [restarting, setRestarting] = useState(false);
  // Windows 一键升级（宿主 2026-12-15）：phase 是这一次点击的进度，dismissed 记已提示过
  // 的 tag（同一个版本不重复弹），error 是主进程说「升级没有开始」时的那句话。
  const [winUpgradePhase, setWinUpgradePhase] = useState<"idle" | "downloading" | "launching">("idle");
  const [winUpgradeError, setWinUpgradeError] = useState<string | null>(null);
  const [dismissedWinUpdate, setDismissedWinUpdate] = useState<string | null>(null);
  // 会话信息行（rant 2026-09-01T20:16:55：对齐 TUI 状态栏——id/name/agent/消息数/轮计时）
  //
  // 计时基准是 **daemon 的轮开始时刻**（`turnStartBySid`，由 `turn_start` 帧、或打开会话时的
  // `resume_result` 快照 `meta.turn` 写入），不是本客户端见到 busy 的那一刻（rant
  // 2026-09-27T18:41:52，requirement 2「计时由 daemon 给」）：中途打开一个已经跑了 5 分钟的轮
  // ——别的客户端起的，或定时任务起的——必须显示 05:00 并继续每秒 +1，而不是从 00:00 起算。
  // 基准与 TUI 状态栏、侧边栏的 `[m:ss]` 同一来源（同一个 `started_at`），三处不可能对不上。
  const activeTurnStart = activeSid ? appState.turnStartBySid[activeSid] : undefined;

  // Rant 2026-09-02T10:36:26：每个运行会话的 [m:ss] 计时——任意会话有轮在跑时共享一个 1s
  // tick 触发重渲染（Sidebar 与上面的会话信息行都在渲染时读 Date.now() 自行推导 elapsed，
  // 所以多会话复用同一定时器，没有第二个只服务一处的 interval）。
  const [, setSidebarTick] = useState(0);
  const hasRunningSessions = Object.keys(appState.turnStartBySid).length > 0;
  useEffect(() => {
    if (!hasRunningSessions) return;
    let n = 0;
    const iv = setInterval(() => {
      setSidebarTick((t) => t + 1);
      n += 1;
      // 宿主 2026-12-18：聊天区每秒整体下移一行 `.msg-time` 的闪烁成因未定，这个 1 秒节拍
      // 是唯一同频的东西，所以每拍记一行 DOM 里的时刻行数——哪一拍少一个就是它。
      const rows =
        typeof document === "undefined" ? -1 : document.querySelectorAll(".msg-time").length;
      logLine("info", `[flick:tick] n=${n} msg_time=${rows}`);
    }, 1000);
    return () => clearInterval(iv);
  }, [hasRunningSessions]);

  // The window is what a column's ceiling is measured against (issue #2959 item 4), so
  // a resized window has to move that ceiling rather than leave a stale one behind.
  useEffect(() => {
    const onResize = () => setWindowWidth(window.innerWidth);
    window.addEventListener("resize", onResize);
    return () => window.removeEventListener("resize", onResize);
  }, []);

  // A batch of annotations made on a local page in the editor's browser mode (host
  // 2026-12-03T20:55). That panel is drawn inside the page — the app's own layer sits under a
  // `contentView` child, so it cannot cover one — and it arrives as text over IPC. It leaves
  // through the composer, the same door the transcript's own batch uses: queueing, the user
  // record and the session all live on that path.
  useEffect(() => {
    const emrg = (
      window as unknown as {
        emrg?: { onPageAnnotation?: (cb: (payload: unknown) => void) => () => void };
      }
    ).emrg;
    if (!emrg?.onPageAnnotation) return;
    return emrg.onPageAnnotation((raw) => {
      const data = raw as { file?: unknown; items?: unknown } | null;
      const file = typeof data?.file === "string" ? data.file : "";
      const rows: ComposeItem[] = [];
      for (const entry of Array.isArray(data?.items) ? data.items : []) {
        const item = entry as {
          kind?: unknown;
          paragraph?: unknown;
          body?: unknown;
          selector?: unknown;
          exact?: unknown;
          prefix?: unknown;
          suffix?: unknown;
          start?: unknown;
          end?: unknown;
          inside?: unknown;
          box?: unknown;
          page?: unknown;
        };
        const body = typeof item.body === "string" ? item.body : "";
        // The words the person picked, which the blockquote alone cannot say (host 2026-12-03T22:08).
        const exact = typeof item.exact === "string" ? item.exact : "";
        if (!body.trim()) continue;
        // A box drawn on the page (host 2026-12-04T12:03). The page reports pixels and its own
        // size; the rectangle the message carries is `xywh=percent:…`, computed here from those two
        // numbers — so the arithmetic is a tested function and not a claim a page makes about
        // itself. A box that cannot be one (no size, a page with no extent) is dropped rather than
        // sent as a rectangle pointing nowhere.
        if (item.kind === "region") {
          const px = regionPxOf(item.box);
          const size = pageSizeOf(item.page);
          const rect = px && size ? normalizeRegion(px, size) : null;
          if (!rect) continue;
          const inside = Array.isArray(item.inside)
            ? item.inside.filter((n): n is string => typeof n === "string")
            : [];
          rows.push({
            kind: "region",
            paragraph: "",
            body,
            boxed: exact,
            inside,
            source: file ? sourceLine(file, regionSelector(rect)) : undefined,
          });
          continue;
        }
        const paragraph = typeof item.paragraph === "string" ? item.paragraph : "";
        const selector = typeof item.selector === "string" ? item.selector : "";
        // The anchor the page captured, whole: the words, their 32-character neighbours either
        // side, and where they sit in the page's text. The block is only the fallback for a page
        // that reported no anchor at all.
        const prefix = typeof item.prefix === "string" ? item.prefix : undefined;
        const suffix = typeof item.suffix === "string" ? item.suffix : undefined;
        const start =
          typeof item.start === "number" && Number.isFinite(item.start) ? item.start : undefined;
        const end = typeof item.end === "number" && Number.isFinite(item.end) ? item.end : undefined;
        if (!exact && !paragraph) continue;
        rows.push({
          exact,
          prefix,
          suffix,
          start,
          end,
          paragraph,
          body,
          source: selector && file ? sourceLine(file, selector) : undefined,
        });
      }
      const composed = composeMessage(rows);
      if (!composed) return;
      // Host, 2026-12-18: an annotation batch fills the input box instead of sending itself,
      // so the host can add whatever else they want to say before pressing enter.
      composerInsertSeq.current += 1;
      setComposerInsert({ id: composerInsertSeq.current, text: composed });
    });
  }, []);
  const activeSessionEntry = appState.openSessions.find((o) => o.sid === activeSid);
  const activeKnown = appState.sessions.find((s) => s.session_id === activeSid);
  const activeAgent = activeSessionEntry?.projectName || "";
  // The band shows the session's name (issue #3089). `resolveEntryTitle` is the one rule
  // the session column already uses, so the two cannot disagree; the daemon's session
  // list is the fallback for a session that is open but not yet in the open list.
  const activeSessionName = activeSessionEntry
    ? resolveEntryTitle(activeSessionEntry, appState.sessions)
    : (activeKnown?.title ?? "");
  const activeMsgCount = (activeKnown as { message_count?: number } | undefined)?.message_count ?? 0;
  // The turn's elapsed time is no longer formatted here: the status band does it from
  // `startedAtMs` (`formatElapsed`, the same reader the sidebar's stopwatch uses), so
  // the shell keeps no second copy of that arithmetic to drift from it.

  /**
   * 当前会话以**后台广播的那条**为准（rant 2026-11-18T18:41:06 清单 2，issue #2985 遗留项）。
   *
   * 以前这里只有一条规则：没有激活会话就取 `openSessions[0]` —— 也就是渲染层自己按
   * 列表顺序挑一条，而列表顺序是「最近活跃」，不是「后台当前」。三条取值必须分开读：
   *   - `undefined` 后台没说过（旧主进程、测试帧）：不动，沿用旧规则；
   *   - `string`    就是这条：采用它，不许再按列表挑；
   *   - `null`      后台刚关掉它的当前会话：按规则挑一条仍然有效的，**并且告诉后台**
   *                （清单 9），否则下一条广播还把 `null` 送回来，页面停在空白。
   */
  useEffect(() => {
    const reported = appState.reportedSid;
    if (reported === undefined) {
      if (activeSid === null && appState.openSessions.length > 0) {
        const sid = appState.openSessions[0].sid;
        setActiveSid(sid);
        void loadHistory(sid);
      }
      return;
    }
    if (typeof reported === "string") {
      if (reported === activeSid) return;
      setActiveSid(reported);
      setActiveView("sessions");
      void loadHistory(reported);
      return;
    }
    // reported === null：当前会话没了。挑一条仍然有效的（列表按 lastActive 降序），
    // 没有任何一条就退回「没有会话」——留着旧的 sid 只会让页面看着有会话却是空的。
    const next = appState.openSessions[0]?.sid ?? null;
    if (next === null) {
      if (activeSid !== null) setActiveSid(null);
      return;
    }
    if (next !== activeSid) void selectSession(next);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [appState.reportedSid, appState.openSessions, activeSid]);

  // ── The band's spend reading follows the session on screen (issue #3072) ──
  //
  // The daemon answers two readings from one question — this session's last 24 hours and
  // the machine's — so the poll has to name a session, and this is the layer that knows
  // which one is open. Telling the bridge here, rather than in the band, is what makes a
  // switch clear the previous conversation's figures *before* the new request lands: the
  // band only ever renders what the bridge holds.
  useEffect(() => {
    bridge.setUsageSession(activeSid);
  }, [bridge, activeSid]);

  /** 重新装配一个会话的 transcript：丢掉分页状态与「已加载」标记，从头回放一次。 */
  async function reloadHistory(sid: string) {
    historyLoadedRef.current.delete(sid);
    historyPagesRef.current.delete(sid);
    transcript.clear(sid);
    await loadHistory(sid);
  }

  /**
   * 一次 rewind 之后重建这个会话的 transcript（#2351）。
   *
   * daemon 把 `rewind_result` 广播给订阅该会话的每个连接，改写的是同一份落盘历史；
   * 本客户端自己做的那次也经主进程转发成同一个事件（`main.js:emrg:rewindSession`），
   * 于是这里只有一条规则：**谁被告知历史被改写了，谁的屏幕就从那份历史重新长出来**，
   * 而不是各自猜着删掉最后 N 行。计数器只比较变化，值本身没有含义。
   */
  const rewoundCount = activeSid ? appState.rewoundBySid[activeSid] : undefined;
  useEffect(() => {
    if (!activeSid || rewoundCount === undefined) return;
    void reloadHistory(activeSid);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [rewoundCount, activeSid]);

  /**
   * 会话的输入历史（issue #2349 part 2/2，GUI 半边）。
   *
   * 列表属于**会话**、由 daemon 落盘（每接受一条 prompt 就写 `<session_dir>/
   * input_history.jsonl`），所以每次切到某个会话都重新问一次，而不是让 Composer
   * 自己记：换会话、重开客户端、rewind、compact 之后它都还是对的，因为唯一的
   * 写入者不是这个进程。读失败时 store 里保持"没有这个键"（= 还没读到），Composer
   * 于是把方向键留给光标——一份读不到的列表和一个空列表在键盘上不该有两种表现。
   */
  useEffect(() => {
    if (!activeSid) return;
    void bridge.listInputHistory(activeSid);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [activeSid]);

  // ── workspace 面板数据加载（vanilla loadTaskMeta/renderRantList 语义） ──
  async function loadAgents() {
    const b = wsBridge();
    if (!b?.listAgents) return;
    try {
      setAgents(await b.listAgents());
    } catch {
      setAgents([]);
    }
  }

  async function loadTasks() {
    const b = wsBridge();
    if (!b?.listTasks) return;
    try {
      setTasks(await b.listTasks());
    } catch {
      setTasks([]);
    }
  }

  async function loadScheduled() {
    const b = wsBridge();
    if (!b?.listScheduled) return;
    try {
      setScheduled(await b.listScheduled());
    } catch {
      setScheduled([]);
    }
  }

  async function loadRants() {
    const b = wsBridge();
    if (!b?.listRants) return;
    try {
      setRants(await b.listRants({}));
    } catch {
      setRants([]);
    }
  }

  async function loadProjectSessions(p: AgentRec) {
    const b = wsBridge();
    if (!b?.listAgentSessions || !p.path) return;
    setAgentSessions(null);
    setAgentSessionsError(null);
    try {
      const res = await b.listAgentSessions({ projectPath: p.path });
      setAgentSessions(res.sessions ?? []);
    } catch (e) {
      setAgentSessionsError((e as Error)?.message ?? String(e));
    }
  }

  // 面板激活 → 加载对应数据（每次进入刷新，vanilla 面板激活时拉取）
  /**
   * The sessions a group member can be (host, 2027-01-02 「成员应该支持选择才对」): the list
   * the daemon builds — its own register plus every machine's published listing, each row
   * with the address that names it. A failed read leaves an empty list, which the page says
   * out loud rather than drawing a picker with nothing in it.
   */
  async function loadGroupCandidates(): Promise<void> {
    const b = wsBridge();
    if (!b?.listGroupCandidates) return;
    try {
      const res = await b.listGroupCandidates();
      const rows = Array.isArray(res.candidates) ? res.candidates : [];
      setGroupCandidates(
        rows
          .filter((c) => c && typeof c.address === "string" && c.address)
          .map((c) => ({
            address: c.address,
            title: c.title || "",
            agent: c.agent || "",
            sid: c.session_id || "",
            machine:
              (machineNames && c.machine_id ? machineNames[c.machine_id] : "") ||
              c.machine_id ||
              "",
          })),
      );
    } catch {
      setGroupCandidates([]);
    }
  }

  async function loadGroups(): Promise<void> {
    const b = wsBridge();
    if (!b?.listGroups) return;
    setGroupsError(null);
    try {
      const res = await b.listGroups();
      setGroups(Array.isArray(res.groups) ? res.groups : []);
      setGroupsLinked(res.linked !== false);
      if (res.error) setGroupsError(String(res.error));
    } catch (e) {
      setGroups([]);
      setGroupsLinked(false);
      setGroupsError((e as Error)?.message ?? String(e));
    }
  }

  /**
   * Make a group from the page (host, 2027-01-02 「怎么新建 group?」). The name may be empty
   * and so may the members: an empty group is one the page can fill in later. The daemon
   * answers only once the pushed roster names the new group, so the reload below draws it.
   */
  async function createGroup(p: {
    name: string;
    members: string[];
  }): Promise<{ ok: boolean; group_id?: string; error?: string }> {
    const b = wsBridge();
    if (!b?.createGroup) return { ok: false, error: "createGroup unavailable" };
    const res = await b.createGroup({ name: p.name, members: p.members });
    if (res.ok) {
      // 建完就进这个群：刚建的群还是一张白纸，停在空白的「点一个群」上等于没建。
      if (res.group_id) setActiveGroupId(res.group_id);
      void loadGroups();
    }
    return res;
  }

  /**
   * 一个群的对话（宿主 2027-01-02「点进一个群是一片会话」）：历史是 owner 机器板上的
   * `messages.jsonl`，daemon 本机读或按机器要。读不到就说读不到——不画一条空的消息流，
   * 让「读失败」长得跟「没人说过话」一样。
   */
  async function loadGroupHistory(groupId: string): Promise<void> {
    const b = wsBridge();
    if (!b?.listGroupMessages || !groupId) return;
    try {
      const res = await b.listGroupMessages({ groupId });
      setGroupHistory((cur) => ({
        ...cur,
        [groupId]: Array.isArray(res.messages) ? res.messages : [],
      }));
      setGroupHistoryError((cur) => {
        if (!res.error) {
          if (!(groupId in cur)) return cur;
          const rest = { ...cur };
          delete rest[groupId];
          return rest;
        }
        return { ...cur, [groupId]: String(res.error) };
      });
    } catch (e) {
      setGroupHistoryError((cur) => ({ ...cur, [groupId]: (e as Error)?.message ?? String(e) }));
    }
  }

  async function sendGroupMessage(p: {
    group_id: string;
    message: string;
    mention: string[];
  }): Promise<{ ok: boolean; text?: string; error?: string }> {
    const b = wsBridge();
    if (!b?.sendGroupMessage) return { ok: false, error: "sendGroupMessage unavailable" };
    const res = await b.sendGroupMessage({
      groupId: p.group_id,
      message: p.message,
      mention: p.mention,
    });
    // 发出去了就把对话重读一遍：daemon 在回答之前已经把这一条写进板上那份历史。
    if (res.ok) {
      void loadGroups();
      void loadGroupHistory(p.group_id);
    }
    return res;
  }

  async function editGroup(p: {
    group_id: string;
    name?: string;
    paused?: boolean;
    add?: string[];
    remove?: string[];
  }): Promise<{ ok: boolean; error?: string }> {
    const b = wsBridge();
    if (!b?.groupEdit) return { ok: false, error: "groupEdit unavailable" };
    const { group_id, ...edit } = p;
    const res = await b.groupEdit({ groupId: group_id, edit });
    if (res.ok) void loadGroups();
    return { ok: res.ok, error: res.error };
  }

  async function deleteGroup(p: { group_id: string }): Promise<{ ok: boolean; error?: string }> {
    const b = wsBridge();
    if (!b?.groupDelete) return { ok: false, error: "groupDelete unavailable" };
    const res = await b.groupDelete({ groupId: p.group_id });
    if (res.ok) void loadGroups();
    return { ok: res.ok, error: res.error };
  }

  /**
   * A member is a session — opening one is opening that conversation. A session on this
   * computer opens by its own id; one on another machine is the `remote|<machine>|<session>`
   * id the open list already carries. Which of the two this is comes from the sessions in
   * hand, not from a machine id the renderer was never given.
   */
  function openGroupSession(target: GroupSessionTarget): void {
    const local = allSessions.some((s) => s.session_id === target.sid);
    void selectSession(local ? target.sid : `remote|${target.machine_id}|${target.sid}`);
  }

  // 名册一到就把每个群最近一句话读出来（左栏每行的预览），并让主区有一个进得去的群——
  // 一次问遍是合算的：一个账号的群是个位数，每个群问的就是那一份历史。
  useEffect(() => {
    if (activeView !== "groups" || !groups) return;
    for (const row of groups) {
      if (groupHistoryAsked.current.has(row.group_id)) continue;
      groupHistoryAsked.current.add(row.group_id);
      void loadGroupHistory(row.group_id);
    }
    if (activeGroupId && groups.some((g) => g.group_id === activeGroupId)) return;
    setActiveGroupId(groups.length > 0 ? groups[0].group_id : null);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [activeView, groups, activeGroupId]);

  useEffect(() => {
    if (activeView === "agents") void loadAgents();
    else if (activeView === "tasks") void loadTasks();
    else if (activeView === "scheduled") void loadScheduled();
    else if (activeView === "rants") void loadRants();
    else if (activeView === "groups") {
      void loadGroups();
      void loadGroupCandidates();
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [activeView]);

  // 任务面板激活时每 5s 轮询任务状态（vanilla startTaskPoll，rant 2026-08-22T07:18:35 方案 B：
  // 宿主确认轮询、可接受几秒滞后）——让"运行中→待运行"切换与下次倒计时 ≤5s 内自动更新，
  // 不引入事件推送。幂等：重复启动先清旧定时器；离开任务视图清除防泄漏；轮询失败静默下轮重试。
  useEffect(() => {
    if (activeView !== "tasks" && activeView !== "scheduled") return;
    const id = setInterval(() => {
      // 定时消息页自己轮询：一条到点后被投递、被对方删掉，都该在几秒内从这一页上掉下去。
      if (activeView === "tasks") void loadTasks();
      else void loadScheduled();
    }, 5000);
    return () => clearInterval(id);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [activeView]);

  // ── workspace 面板动作（vanilla dialogs.js 语义） ──
  async function addProject() {
    const b = wsBridge();
    if (!b?.pickAgentDir || !b?.registerAgent) return;
    try {
      const res = await b.pickAgentDir();
      if (!res?.path) return;
      await b.registerAgent({ path: res.path });
      await loadAgents();
    } catch (e) {
      transcript.addSystemMessage(t("deleteAgent.failed", { msg: (e as Error)?.message ?? String(e) }), activeSid);
    }
  }

  /**
   * Remove an agent — no confirmation dialog, because the row already asked.
   *
   * Issue #2959 item 7 moved the question onto the row itself (`WorkspaceView`'s
   * `deleteControl`): the first click turns the button into "delete?", the second
   * answers it. Keeping a modal on top of that would ask twice for one deletion, and
   * the modal is the worse of the two askings — it covers the list, so the host can no
   * longer see which row they are answering about.
   */
  async function deleteAgent(p: AgentRec) {
    const b = wsBridge();
    if (!b?.removeAgent) return;
    try {
      await b.removeAgent({ name: p.name || "", path: p.path || "" });
      await loadAgents();
    } catch (e) {
      transcript.addSystemMessage(t("deleteAgent.failed", { msg: (e as Error)?.message ?? String(e) }), activeSid);
    }
  }

  async function selectProjectSession(p: Pick<AgentRec, "path">, sid: string) {
    const b = wsBridge();
    if (!b?.switchSession) return;
    try {
      // The row's own agent travels with the switch (issue #2978). Without it the main
      // process has to work the directory out afterwards, and a history row belonging
      // to another agent could open under whichever agent happened to be active — the
      // messages then read out of the wrong directory, or out of an empty one.
      await b.switchSession({ sessionId: sid, ...(p.path ? { projectPath: p.path } : {}) });
    } catch (e) {
      // 切换失败：人没有离开当前视图，所以拒绝要出现在**这里**（issue #2637）——
      // 以前这一行没有 try，拒绝变成未处理的 Promise rejection，点一下像没反应。
      setSwitchError((e as Error)?.message ?? String(e));
      return;
    }
    setSwitchError(null);
    setActiveSid(sid);
    setActiveView("sessions");
    void loadHistory(sid);
  }

  /** 任务面板「打开会话」：switchSession 到任务所属会话（vanilla #924 行为迁移） */
  async function openTaskSession(task: TaskRec) {
    if (!task.session_id) return;
    const b = wsBridge();
    if (!b?.switchSession) return;
    try {
      await b.switchSession({ sessionId: task.session_id, projectPath: task.agent_path });
      setSwitchError(null);
      setActiveSid(task.session_id);
      setActiveView("sessions");
      void loadHistory(task.session_id);
    } catch (e) {
      // 以前这条拒绝被写进 `activeSid` 的会话记录，而人正看着任务面板 —— 消息落在
      // 一个不在屏幕上的转录里。面板视图上方的横幅才是人操作的地方（issue #2637）。
      setSwitchError((e as Error)?.message ?? String(e));
    }
  }

  async function triggerTask(task: TaskRec) {
    const b = wsBridge();
    if (!b?.triggerTask || !task.name) return;
    try {
      await b.triggerTask({ name: task.name });
      transcript.addSystemMessage(t("app.triggered", { n: task.name }), activeSid);
      await loadTasks();
    } catch (e) {
      transcript.addSystemMessage(t("app.triggerFailed", { msg: (e as Error)?.message ?? String(e) }), activeSid);
    }
  }

  // ── Batch 5 slice 8：任务表单 + Rant 对话框（vanilla openTaskForm/openRantForm 语义） ──
  /** 打开任务表单：加载类型下拉（taskTemplateList）+ 项目列表 → 预填 */
  async function openTaskForm(task: TaskRec) {
    const b = wsBridge();
    const isEdit = Boolean(task?.name);
    if (b?.taskTemplateList && taskTypes.length === 0) {
      try {
        const tpls = await b.taskTemplateList();
        const names = (tpls || []).map((tp) => tp.name);
        // 类型清单来自 daemon 的 list_templates()，它回的是内置 + 自定义（issue #3113）。
        // 这里的 unshift 只是兜底：回包若连 evolution 都没有，下拉仍能选到一个能跑的类型。
        if (!names.includes("evolution")) names.unshift("evolution");
        setTaskTypes(names);
      } catch {
        setTaskTypes(["evolution"]);
      }
    }
    if (taskTypes.length === 0 && !isEdit) {
      // 首次打开且模板加载失败 → 仍可用 evolution 内置类型
      setTaskTypes((prev) => (prev.length ? prev : ["evolution"]));
    }
    if (!isEdit) await loadAgents(); // 新建需要项目下拉
    // 下限先问 daemon（issue #2490）：问不到保持 undefined，表单不预检
    if (b?.taskLimits) {
      try {
        const limits = await b.taskLimits();
        if (typeof limits?.minInterval === "number") setMinInterval(limits.minInterval);
      } catch {
        /* 拿不到就交给 daemon 权威校验 */
      }
    }
    setTaskForm({ task: isEdit ? task : null });
  }

  async function saveTask(payload: TaskFormPayload) {
    const b = wsBridge();
    const editing = taskForm?.task?.name ? taskForm.task.name : null;
    if (!b) return;
    try {
      if (editing) await b.taskUpdate({ ...payload, name: editing });
      else await b.taskCreate(payload);
      transcript.addSystemMessage(t("settings.taskSaved"), activeSid);
      await loadTasks();
    } catch (e) {
      transcript.addSystemMessage(t("app.tasksFailed", { msg: (e as Error)?.message ?? String(e) }), activeSid);
    }
  }

  /** Same rule as `deleteAgent`: the row asked, so this only answers. */
  async function deleteTask(task: TaskRec) {
    const b = wsBridge();
    if (!b?.taskDelete || !task.name) return;
    try {
      await b.taskDelete({ name: task.name });
      transcript.addSystemMessage(t("settings.taskDeleted"), activeSid);
      await loadTasks();
    } catch (e) {
      transcript.addSystemMessage(t("app.tasksFailed", { msg: (e as Error)?.message ?? String(e) }), activeSid);
    }
  }

  /** 定时消息的删除（宿主 2027-01-01）：行里已经问过，这里只回答。 */
  async function cancelScheduled(rec: ScheduledRec) {
    const b = wsBridge();
    if (!b?.cancelScheduled || !rec.schedule_id) return;
    try {
      await b.cancelScheduled({ schedule_id: rec.schedule_id });
      transcript.addSystemMessage(t("scheduled.deleted"), activeSid);
      await loadScheduled();
    } catch (e) {
      transcript.addSystemMessage(t("app.tasksFailed", { msg: (e as Error)?.message ?? String(e) }), activeSid);
    }
  }

  /** 任务行的启用/停用开关（宿主 2026-12-28）：只发 name 与 enabled，其余字段 daemon 不动。 */
  async function toggleTaskEnabled(task: TaskRec) {
    const b = wsBridge();
    if (!b || !task.name) return;
    try {
      await b.taskUpdate({ name: task.name, enabled: task.enabled === false });
      await loadTasks();
    } catch (e) {
      transcript.addSystemMessage(t("app.tasksFailed", { msg: (e as Error)?.message ?? String(e) }), activeSid);
    }
  }

  async function submitRant(payload: { message: string; agent: string }) {
    const b = wsBridge();
    if (!b?.sendRant) return;
    try {
      const res = await b.sendRant(payload);
      transcript.addSystemMessage(t("rants.sent", { count: res?.count ?? "" }), activeSid);
      await loadRants();
    } catch (e) {
      transcript.addSystemMessage(t("rants.sendFailed", { msg: (e as Error)?.message ?? String(e) }), activeSid);
    }
  }

  /**
   * Remove a rant row (issue #2959 item 7).
   *
   * The daemon owns the ledger, so this is a request rather than an edit: it reports
   * `ok: false` when no row carried that timestamp, and the panel is reloaded from the
   * daemon either way. Reloading on refusal matters — a list that keeps a row the
   * ledger no longer has is a list that will lie until the next refresh.
   */
  async function deleteRant(r: RantRec) {
    const b = wsBridge();
    if (!b?.deleteRant || !r.timestamp) return;
    try {
      const res = await b.deleteRant({ timestamp: String(r.timestamp) });
      if (res?.ok === false) {
        transcript.addSystemMessage(
          t("rants.deleteFailed", { msg: res.notice || "" }),
          activeSid,
        );
      }
    } catch (e) {
      transcript.addSystemMessage(
        t("rants.deleteFailed", { msg: (e as Error)?.message ?? String(e) }),
        activeSid,
      );
    }
    await loadRants();
  }

  /** 打开 Rant 对话框：vanilla openRantForm 语义 —— 显式 listAgents 填充项目下拉 */
  async function newRant() {
    if (agents.length === 0) await loadAgents();
    setRantOpen(true);
  }

  const busy = activeSid ? (appState.busyBySid[activeSid] ?? false) : false;
  const disconnected = activeSid ? (appState.disconnectedBySid[activeSid] ?? false) : false;

  // 宿主 2026-12-18：断线横幅若瞬现一帧，内容同样被顶下一行。挂上与撤下各留一行。
  const flickBannerRef = useRef(false);
  useEffect(() => {
    if (flickBannerRef.current === disconnected) return;
    flickBannerRef.current = disconnected;
    logLine(
      "info",
      `[flick:banner] conn=${disconnected ? "on" : "off"} sid=${activeSid ?? ""} busy=${busy ? 1 : 0}`,
    );
  }, [disconnected, activeSid, busy]);

  // ── The status band's daemon reading: the spend ──
  //
  // The spend is the daemon's rolling 24-hour window (rant 2026-11-19T09:31:00), read by
  // the bridge and not counted here: a client that added up the usage it happened to see
  // would answer with its own arithmetic the moment a stream restarts or another window
  // watches the same turn. `null` is "not reported", which the band renders as `—` rather
  // than as zero tokens. The turn's round counter sat beside it and was removed (issue
  // #3039): the row already says a turn is running and for how long.
  const usageWindow = appState.usageWindow;

  /**
   * Which segment's ranking is open (rant 2026-11-20T17:30:50), `null` for none.
   *
   * One segment at a time because one table can only carry one scale: the ranking is the
   * segment the host clicked on the band, and switching means clicking another reading.
   *
   * The clicked button travels with the segment (issue #3123), because the panel hangs
   * under the reading that opened it rather than in the middle of the window. So the state
   * is the pair, and the three dismissals are each one decision: the reading that opened it
   * closes it, either of the other two switches to that one, and a click anywhere else is
   * the panel's own outside-click to handle.
   */
  const [ranking, setRanking] = useState<{
    segment: UsageSegment;
    anchor: HTMLElement | null;
  } | null>(null);

  const toggleRanking = (segment: UsageSegment, anchor: HTMLElement | null) => {
    setRanking((prev) =>
      // The same reading twice is a close, not a re-open: a control that cannot undo
      // itself makes the host hunt for the one that can.
      prev && prev.segment === segment ? null : { segment, anchor },
    );
  };

  /**
   * A session's title for the ranking's first column: the open list first (it carries the
   * title the host is reading right now), then the daemon's known sessions. Unknown is
   * `undefined`, and the panel prints the id alone rather than an invented name.
   */
  const sessionNameOf = (sid: string): string | undefined =>
    appState.openSessions.find((entry) => entry.sid === sid)?.title ??
    appState.sessions.find((entry) => entry.session_id === sid)?.title;

  /**
   * Where the inspector's two trees are rooted (issue #3026).
   *
   * Both roots come from the main process, because it is the only layer holding the
   * open-session ledger, the global session index and the daemon's own reading of a
   * session's working directory. `null` means "not measured" — no session, or a build
   * that cannot answer — and the tree says so rather than rooting at a guess.
   *
   * The turn's tool calls are no longer this column's business: they are already on
   * screen as transcript rows, with the duration the daemon measured, and a second list
   * of them here was a copy that could disagree with the one being watched.
   */
  const [roots, setRoots] = useState<{
    agentRoot: string | null;
    sessionRoot: string | null;
    origin: string | null;
  }>({
    agentRoot: null,
    sessionRoot: null,
    origin: null,
  });
  useEffect(() => {
    let live = true;
    if (!activeSid) {
      setRoots({ agentRoot: null, sessionRoot: null, origin: null });
      return () => {
        live = false;
      };
    }
    // A build whose preload has no such channel **rejects** rather than answering, and
    // an unhandled rejection here is a console error in the app and a red suite in CI
    // (measured: run 44472804661, where a test removed `window.emrg` while this call was
    // in flight). `null` is the answer the trees already render as "not measured", so a
    // failure keeps both roots null instead of escaping.
    void bridge
      .sessionRoots(activeSid)
      .then((r) => {
        if (live && r) setRoots(r);
      })
      .catch(() => {
        if (live) setRoots({ agentRoot: null, sessionRoot: null, origin: null });
      });
    return () => {
      live = false;
    };
  }, [bridge, activeSid]);
  // Every file channel below takes the machine the file lives on and hands it to the
  // bridge: `null` or absent is this computer, `remote|<sid>` is the one behind that
  // connection. Dropping it here is what made a remote session's sidebar ask this
  // machine for the other machine's directories — and its files — and get "path not
  // found" for every one of them.
  const loadDir = useCallback(
    (p: string, origin?: string | null) => bridge.listDir(p, origin),
    [bridge],
  );
  const loadFile = useCallback(
    (p: string, window?: { startLine?: number; lineLimit?: number }, origin?: string | null) =>
      bridge.readFile(p, window, origin),
    [bridge],
  );
  // Host, 2026-12-18: the document preview reads whole bytes (PDF / sheet / Office), not text pages.
  const loadBytes = useCallback(
    (p: string, origin?: string | null) => bridge.readFileBytes(p, origin),
    [bridge],
  );
  // Host, 2026-12-18: Word / PowerPoint go through LibreOffice on the machine that owns the file.
  const loadOfficePdf = useCallback(
    (p: string, origin?: string | null) => bridge.convertOffice(p, origin),
    [bridge],
  );
  // The editor's other two channels (issue #3095): what it needs to write a buffer back,
  // and to answer whether the file under an open tab moved on disk.
  const saveFile = useCallback(
    (p: string, content: string, sid: string, origin?: string | null) =>
      bridge.saveFile(p, content, sid, origin),
    [bridge],
  );
  const statFile = useCallback(
    (p: string, origin?: string | null) => bridge.statFile(p, origin),
    [bridge],
  );
  // Host, 2026-12-22: the editor's door to a file no tree lists. The chooser belongs to the
  // OS, asked through the main process, and what comes back is the same absolute path a
  // click in a tree hands over. Read once: the channel is on `window.emrg` from load on.
  const pickFile = useMemo(() => {
    const ask = wsBridge()?.pickFile;
    return ask ? () => ask() : undefined;
  }, []);
  // The editor's tabs are opened from the session column's trees, so this column needs a
  // handle on the panel that owns them (issue #3068).
  const editorRef = useRef<EditorPanelHandle | null>(null);
  // A column that is closed has no panel mounted, so it has no handle either: a file picked
  // in the session column would be handed to nothing. The request waits here for the one
  // render it takes the column to open, and opening it is what mounts the panel.
  const pendingEditorOpen = useRef<{
    path: string;
    root: string;
    preview: boolean;
    origin: string | null;
  } | null>(null);
  const openFileInEditor = useCallback(
    (req: { path: string; root: string; pin: boolean; origin?: string | null }) => {
      const open = {
        path: req.path,
        root: req.root,
        preview: !req.pin,
        // Without this the tab opens as a file of *this* machine even when the row was
        // clicked in another machine's tree, and its first read comes back not found.
        origin: req.origin ?? null,
      };
      if (editorRef.current) {
        editorRef.current.openFile(open);
        return;
      }
      pendingEditorOpen.current = open;
      setRightOpen(true);
    },
    [],
  );
  useEffect(() => {
    const pending = pendingEditorOpen.current;
    if (!rightOpen || !pending || !editorRef.current) return;
    pendingEditorOpen.current = null;
    editorRef.current.openFile(pending);
  }, [rightOpen]);

  /**
   * The whole register's sessions, fetched each time the overlay opens (issue #2978).
   *
   * `appState.sessions` is the active agent's listing — what the left column shows —
   * and the overlay's subject is every registered agent, so it asks once on open
   * rather than once per agent. Read on open rather than on mount for the reason the
   * daemon reads its register live: an agent registered while the app is running must
   * be findable next time the box opens.
   *
   * A daemon that cannot answer leaves what the app state already holds. The host
   * opened this box to find a session, and an error surface where the results go is
   * not an answer to that.
   */
  const [allSessions, setAllSessions] = useState<SessionInfo[]>([]);
  useEffect(() => {
    if (!searchOpen) return;
    const ask = wsBridge()?.listAllSessions;
    if (!ask) return;
    let live = true;
    void (async () => {
      try {
        const res = await ask();
        if (live) setAllSessions(res.sessions ?? []);
      } catch {
        if (live) setAllSessions([]);
      }
    })();
    return () => {
      live = false;
    };
  }, [searchOpen]);

  /** What the search overlay can reach: the open sessions plus every agent's listing. */
  const searchHits = useMemo(
    () =>
      sessionHits(
        appState.openSessions,
        mergeSessionRows(appState.sessions, allSessions),
        machineNames,
      ),
    [appState.openSessions, appState.sessions, allSessions, machineNames],
  );

  /** The left column's bounds for this window, and the width it renders at today. */
  const leftReserved =
    RAIL_WIDTH + HANDLE_WIDTH + (rightOpen ? rightWidth + HANDLE_WIDTH : 0);
  const leftBounds = columnBounds(windowWidth, leftReserved, LEFT_COLUMN_MIN);
  const effectiveLeftWidth = clampWidth(leftWidth, leftBounds);

  /**
   * The inspector column's bounds, the same rule as the session column's: what the
   * window leaves once the rail, both handles and the session column are taken. The
   * body reserves nothing (issue #2969) — a column may be dragged to the window's own
   * edge, and the only floor is the column's own minimum, which keeps it retrievable.
   */
  const rightReserved =
    RAIL_WIDTH + HANDLE_WIDTH + (leftOpen ? effectiveLeftWidth + HANDLE_WIDTH : 0);
  const rightBounds = columnBounds(windowWidth, rightReserved, RIGHT_COLUMN_MIN);
  const effectiveRightWidth = clampWidth(rightWidth, rightBounds);

  /** Remember a column width and the drag that produced it, in one place each. */
  function resizeLeft(px: number) {
    setLeftWidth(px);
    persistColumnWidth(LS_LEFT_WIDTH, px);
  }

  function resizeRight(px: number) {
    setRightWidth(px);
    persistColumnWidth(LS_RIGHT_WIDTH, px);
  }

  /** 终端面板的高度：和栏宽一样，一个地方存、一个地方写。 */
  function resizeTerminal(px: number) {
    const next = clampTerminalHeight(px, window.innerHeight);
    setTerminalHeight(next);
    persistColumnWidth(LS_TERMINAL_HEIGHT, next);
  }

  function persistTerminalOpen(open: boolean) {
    setTerminalOpen(open);
    try {
      localStorage.setItem(LS_TERMINAL_OPEN, open ? "1" : "0");
    } catch {
      /* 存储被拒就只是记不住这次选择 */
    }
  }

  /**
   * 打开这个会话的终端面板（会话行与目录树的右键入口，docs/20261225-终端.html §02）。
   *
   * 目录树给的是那一行的路径，文件行给的也是——父目录由 daemon 算；渲染层不拼路径。
   * 换会话时请求先停在 `terminalRequest`：面板跟着 `activeSid` 挂，换过去才拿得到 ref。
   */
  function openTerminalFor(sid: string | null, cwd?: string | null): void {
    if (!sid) return;
    persistTerminalOpen(true);
    setTerminalRequest({ sid, cwd: cwd ?? null });
    if (sid !== activeSid) void selectSession(sid);
  }

  /** 工作区视图切换（vanilla app.js switchView 语义）：
   *  点当前面板 → toggle 回会话视图；点其他面板 → 切换；点 sessions → 回会话视图 */
  /**
   * 登录闸门那句「去设置里填」发来的换页请求（宿主 2026-12-30）。
   *
   * 它与点导航栏不是一回事：`switchView` 点当前面板会 toggle 回会话，而这里要的就是设置页
   * 本身，所以直接 set。闸门与 Shell 是兄弟节点，这条线是 `lib/viewRequest`。
   */
  useEffect(
    () =>
      onViewRequest((view) => {
        setSwitchError(null);
        setActiveView(view);
      }),
    [],
  );

  function switchView(view: SidebarViewId): void {
    // 换视图即离开那次失败的操作现场，提示随之退场（issue #2637）
    setSwitchError(null);
    if (view === "sessions") {
      setActiveView("sessions");
      return;
    }
    setActiveView((cur) => (cur === view ? "sessions" : view));
  }

  /**
   * A session picked in the search overlay.
   *
   * Two cases, and the difference is not cosmetic: a session already open in this
   * client is just a change of focus, while one the daemon merely listed has to be
   * resumed — `switch_session` is what makes the daemon adopt it, so its cwd and its
   * history arrive with it. Picking the second kind with the first kind's path leaves
   * a window pointed at a session the server never opened.
   */
  async function pickSession(sid: string): Promise<void> {
    if (appState.openSessions.some((o) => o.sid === sid)) {
      selectSession(sid);
      return;
    }
    // The overlay row carries the agent it belongs to (issue #2978), so the session
    // opens under that agent. A row whose listing named no directory passes none, and
    // the daemon's own session index answers instead of any default here.
    const row = searchHits.find((h) => h.sid === sid);
    await selectProjectSession({ path: row?.cwd }, sid);
  }

  /**
   * 没有会话时发送，先开一条（issue #3251）。
   *
   * 开一条会话不问 daemon 要件何事：主进程自己生成 id、把它记成当前会话、落盘并广播
   * （`emrg:newSession`）。所以「新装后第一句话撞墙」不是设计所限，是没有人替宿主走这
   * 一步。要不要开、开在哪儿由这一层决定，`Composer` 只要一个 id。
   *
   * 交回 `null` 表示开不出来（这个构建的桥没有这条通道、或主进程拒绝）：输入框那头照旧
   * 只回一句提示，绝不假装消息已经发出去。
   */
  async function ensureSessionForSend(): Promise<string | null> {
    const create = wsBridge()?.newSession;
    if (!create) return null;
    let sid: string | null = null;
    try {
      sid = (await create({}))?.session_id ?? null;
    } catch {
      return null;
    }
    if (!sid) return null;
    // 主进程已经把它记成当前会话（`currentSessionId`），这里只把屏幕换过去。不再发一次
    // `switchSession`：那是对同一个事实写第二遍，两条通道打架的样子就是「屏幕在 A、
    // 后台在 B」—— rant 2026-11-18T18:41:06 报的那一类。
    setSwitchError(null);
    setActiveSid(sid);
    setActiveView("sessions");
    return sid;
  }

  /**
   * 选择会话：对话区、输入框、**后台当前会话**在同一次操作里换过去
   * （rant 2026-11-18T18:41:06 清单 1「三处同一」）。
   *
   * 以前这里只改本地的 `activeSid`，后台当前会话原地不动 —— 屏幕在 B、后台在 A，
   * 之后所有「以当前会话为准」的操作都落在 A 上，正是这条 rant 的形状。
   *
   * 顺序不是风格：先问后台，成功才换屏幕。反过来在后台拒绝时留下半切状态（屏幕 B、
   * 后台 A、输入框发到 B）。后台没有这条通道（jsdom / 未接 preload）时退回纯本地切换，
   * 因为那时「后台当前会话」这个量不存在，而不是它拒绝了。
   */
  async function selectSession(sid: string | null): Promise<void> {
    if (!sid) {
      setActiveSid(null);
      setActiveView("sessions");
      return;
    }
    const b = wsBridge();
    if (b?.switchSession) {
      try {
        await b.switchSession({ sessionId: sid });
      } catch (e) {
        // 人没有离开当前会话，所以拒绝必须出现在这里，而不是变成一次没反应的点击。
        setSwitchError((e as Error)?.message ?? String(e));
        return;
      }
    }
    setSwitchError(null);
    setActiveSid(sid);
    setActiveView("sessions");
    void loadHistory(sid);
  }

  /**
   * 关闭一条打开的会话：断开它的连接、清掉为它渲染的内容，**磁盘上的数据保留**
   * （rant 2026-11-18T18:41:06 清单 8）。
   *
   * 三件事必须一起做，少一件就落回这条 rant 报的那类「看着有会话、页面却是空的」：
   * 主进程断开并移出列表、这里清掉渲染内容、**把「已加载」标记一并删掉**。
   * 第三条最容易漏 —— 只清内容不删标记，之后重开这条会话时 `loadHistory` 会因为
   * 它还在集合里直接返回，历史一条都回放不出来，而页面看起来就像那条会话本来就是空的。
   *
   * 关闭失败时什么都不清：主进程说没关掉，内容就还是那条会话的，清掉等于凭空丢内容。
   * 主进程的拒绝是抛出来的（非法 session id），所以这里的失败就是那次 `catch`。
   */
  /**
   * 拖拽调序（issue #3022）：把新顺序交给主进程，顺序的唯一真源在那里。
   *
   * 这里不动本地数组：主进程收下、落盘、广播 `open_sessions`，新顺序从那次广播回来。
   * 失败就什么都不做 —— 列表照旧显示，下一次广播仍是真相。
   */
  async function reorderOpenSessionList(sids: string[]): Promise<void> {
    const b = wsBridge();
    if (!b?.reorderOpenSessions) return;
    await b.reorderOpenSessions({ sids });
  }

  async function closeOpenSession(sid: string): Promise<void> {
    const b = wsBridge();
    if (!b?.closeSession) return;
    try {
      await b.closeSession({ sessionId: sid });
    } catch {
      return;
    }
    transcript.clear(sid);
    scrollMemoryRef.current.delete(sid); // 清单第 9 条：关掉再打开 = 首次打开
    // 「已加载」标记和分页游标一起丢掉，与 `reloadHistory` 清的是同一对：留下游标，
    // 重开时第一页会从旧游标往前取，最新那些记录一页都不在里面。
    historyLoadedRef.current.delete(sid);
    historyPagesRef.current.delete(sid);
    // 关掉的若是当前会话，交给 `reportedSid === null` 那条规则去挑下一条仍然有效的，
    // 而不是在这里自己按列表顺序选 —— 那正是清单 2 禁止的写法。
    if (activeSid === sid) setActiveSid(null);
  }

  // ── 历史按需加载（rant 2026-09-01T20:19:40：GUI 打开会话不显示历史——链路从未接线）──
  // 切会话加载最近一页（limit 50），滚动到顶加载更早一页；游标是绝对 record_index
  // （daemon before_index），不再是「距最新的 offset」（rant 2026-09-20T18:58:44：offset
  // 在翻页间来了新消息时会平移 → 重复 + 更早内容不可达）。回放复用实时那一套 handler
  // （lib/historyReplay.ts），不再走「preview 优先」的旧路径。historyLoaded 集合防重复加载
  // （切换走/回来不重复 append）。
  const historyPagesRef = useRef<ReturnType<typeof createHistoryPages>>(createHistoryPages());
  const historyLoadedRef = useRef<Set<string>>(new Set());
  /**
   * 每条会话的滚动位置（issue #3024 清单第 6、7 条）。归 Shell 而不是 TranscriptView：
   * 切到别的页面时整个聊天区被卸载，位置必须活过那一次卸载。关闭会话时一并删掉
   * （清单第 9 条：关掉再打开按首次打开处理，落在底部）。
   */
  const scrollMemoryRef = useRef<ScrollMemory>(new Map());
  const historyTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);

  /**
   * 分页状态住在 ref 的 Map 里（游标与去重集合也住在那里，它是**唯一真源**）。Shell 在
   * 渲染时读它，于是**每落定一页就必须重渲染一次** —— 否则 `hasMore`/`loading` 会停在
   * 上一页的取值上：翻到头之后顶部条仍旧是「可点的按钮」（点下去 `loadOlderHistory`
   * 因为 `!st.hasMore` 立刻 return），正是宿主报障里「长得像能点、点下去是死的」那一类。
   * 这里只做「叫一次重渲染」，不把那两个事实再抄进 state —— 第二个家就是下一份会漂移的副本。
   */
  const [, publishPaging] = useReducer((n: number) => n + 1, 0);

  /**
   * 加载状态的**唯一写入点**：改了就叫一次重渲染。
   *
   * 只在每个 loader 的 `finally` 里发布是不够的 —— 那样 `st.loading = true` 从未到达
   * 渲染：翻页途中顶部条仍是**可点的 BUTTON**，点下去在 `st.loading` 早退处什么也不做
   * （宿主报障里「长得像能点、点下去是死的」那一类，只是换了一个分支），而
   * `canLoadOlder(hasMore, loading)` 的 `loading` 那一半在生产里恒为 false。两个写入点
   * 各写一遍 `publishPaging()` 也不对：同一条规则的两份副本，漏一处不会有任何信号
   * ——`TranscriptView.test.tsx` 是**传 prop** 钉的组件契约，看不见生产读取点。
   * 所以收成一个函数，进入与落定都走它（issue #1979，评审 cyc20261009-151044）。
   */
  function setPagingLoading(st: HistoryPageState, loading: boolean) {
    const changed = st.loading !== loading;
    st.loading = loading;
    if (changed) publishPaging();
  }

  /**
   * 顶部条文案：规则在 `lib/history.ts:loadBarKey` 一处，两个写入点都走这里。
   * `paged` = 这是一次翻页的结果（首屏那次传 false —— 问的问题不同，见该函数的注释）。
   */
  function loadBarText(hasMore: boolean, paged: boolean): string | null {
    const key = loadBarKey(hasMore, paged);
    return key ? t(key) : null;
  }

  /** 切会话：加载最近一页历史（回放进 transcript）。 */
  async function loadHistory(sid: string) {
    if (historyLoadedRef.current.has(sid)) return;
    const b = wsBridge();
    if (!b?.listHistory) return;
    const st = historyPageState(historyPagesRef.current, sid);
    if (st.loading) return;
    setPagingLoading(st, true);
    try {
      const res = await b.listHistory({ sessionId: sid, limit: HISTORY_PAGE, includeRecords: true });
      const page = res.messages || [];
      replayHistoryRecords(unloadedRecords(st, page), sid, transcript);
      applyHistoryPage(st, page, !!res.hasMore);
      transcript.setLoadBar(loadBarText(st.hasMore, false), sid);
      historyLoadedRef.current.add(sid);
    } catch (e) {
      transcript.addSystemMessage(
        t("app.historyFailed", { msg: (e as Error)?.message ?? String(e) }),
        sid,
      );
    } finally {
      // 落定也走同一个写入点：`hasMore` / `oldestIndex` 是在 try 里改的，这一句把它们一起推出去。
      setPagingLoading(st, false);
    }
  }

  /** 滚动到顶：加载更早一页（游标 = 最早已加载记录的 record_index；整块前插 + 滚差补偿由渲染层处理）。 */
  async function loadOlderHistory(sid: string | null) {
    if (!sid) return;
    const b = wsBridge();
    if (!b?.listHistory) return;
    const st = historyPageState(historyPagesRef.current, sid);
    if (!st.hasMore || st.loading || st.oldestIndex === null) return;
    setPagingLoading(st, true);
    try {
      const res = await b.listHistory({
        sessionId: sid,
        limit: HISTORY_PAGE,
        includeRecords: true,
        beforeIndex: st.oldestIndex,
      });
      const page = res.messages || [];
      // 更早一页整体插到最前（回放在独立缓冲里跑同一套 handler，落点由 prependEntries 决定）
      replayHistoryRecordsPrepend(unloadedRecords(st, page), sid, transcript);
      applyHistoryPage(st, page, !!res.hasMore);
      transcript.setLoadBar(loadBarText(st.hasMore, true), sid);
    } catch (e) {
      transcript.addSystemMessage(
        t("app.historyFailed", { msg: (e as Error)?.message ?? String(e) }),
        sid,
      );
    } finally {
      // 落定也走同一个写入点：`hasMore` / `oldestIndex` 是在 try 里改的，这一句把它们一起推出去。
      setPagingLoading(st, false);
    }
  }

  /** 滚动到顶触发（TranscriptView onScroll → 这里防抖 150ms，vanilla 同）。 */
  function onScrollTop() {
    if (historyTimerRef.current) clearTimeout(historyTimerRef.current);
    historyTimerRef.current = setTimeout(() => void loadOlderHistory(activeSid), 150);
  }

  // 分页状态 → 判定的两条事实。此前这里先把两者合成一个 `canLoadOlder` 布尔再传下去，
  // 容器从此分不清「没有更早的页」与「正在取」——而判定本可以只有一处（issue #1979）。
  const activePaging = activeSid ? historyPageState(historyPagesRef.current, activeSid) : null;

  const isPanelView = activeView !== "sessions";
  // 左栏里点中的那个群，以及它那份对话（还没读到就是空数组，不是「没人说过话」）。
  const activeGroup = (groups || []).find((g) => g.group_id === activeGroupId) ?? null;
  // 生产 markdown 渲染器（真实 vendor marked/DOMPurify/hljs，Batch 5 承诺项）——
  // 一次构造复用；缺省降级在 TranscriptView 内部仍兜底
  const mdRenderer = useMemo(() => createProdMarkdownRenderer(), []);

  /** Composer 的 /指令路由（vanilla handleCommand 的 React 版；无对话框的指令进 runDirect） */
  function handleCommand(routing: CommandRouting): void {
    const h = dialogHost.current;
    if (!h) return;
    switch (routing.cmd) {
      case "/help":
        h.openHelp();
        break;
      case "/memory":
        h.openMemory(routing.args?.[0]);
        break;
      case "/skills":
        h.openSkills();
        break;
      // rant 2026-10-09T09:43:39（GUI 半边）：额外可写根的入口也是 /sandbox（与 TUI
      // 同名同子命令），因为宿主 2026-10-09 已拍板「并入现有的 /sandbox」。
      case "/sandbox":
        h.openSandbox(routing.args ?? []);
        break;
      case "/rewind":
        h.openRewind();
        break;
      // 带参数就当场做，不带参数才问人（issue #3078 第 5、6 条）。多词标题由
      // parseInput 切成多段后再 join 回来，原样保留，不取第一个词。
      case "/rename": {
        const title = (routing.args ?? []).join(" ").trim();
        if (title) void h.renameNow(title);
        else h.openRename();
        break;
      }
      case "/delete":
        h.openDelete(routing.args?.[0] || undefined);
        break;
      case "/sessions":
      case "/open":
        h.openSessions();
        break;
      case "/resume":
        if (routing.args && routing.args.length > 0) h.resumeSession(routing.args[0]);
        else h.openSessions();
        break;
      case "/clear":
      case "/compact":
      case "/version":
      case "/image":
        void h.runDirect(routing.cmd, routing.args ?? []);
        break;
      // rant 2026-09-01T20:22:00：/model /rant /trigger 接线（此前落 cmdUnknown）
      case "/model":
        void handleModelCommand(routing.args ?? []);
        break;
      case "/rant":
        void handleRantCommand(routing.args ?? []);
        break;
      case "/trigger":
        void handleTriggerCommand(routing.args ?? []);
        break;
      default:
        transcript.addSystemMessage(t("app.cmdUnknown", { cmd: routing.cmd }), activeSid);
    }
  }

  /** /model：有参 → 直切模型（对齐 TUI /model <name>）；无参 → 设置面板。 */
  async function handleModelCommand(args: string[]) {
    const name = args[0]?.trim();
    if (name) {
      const b = wsBridge();
      if (!b?.setModel) return;
      try {
        await b.setModel({ model: name });
        transcript.addSystemMessage(t("app.modelSwitched", { model: name }), activeSid);
      } catch (e) {
        transcript.addSystemMessage(
          t("app.modelSwitchFailed", { msg: (e as Error)?.message ?? String(e) }),
          activeSid,
        );
      }
    } else {
      switchView("settings");
    }
  }

  /** /rant：有参 → 直发（/@name 前缀指定目标，对齐 TUI）；无参/空内容 → 对话框。 */
  async function handleRantCommand(args: string[]) {
    const first = args[0] ?? "";
    let agent = "";
    let message = args.join(" ");
    if (first.startsWith("@")) {
      agent = first.slice(1);
      message = args.slice(1).join(" ");
    }
    if (!message.trim()) {
      await newRant();
      return;
    }
    await submitRant({ message, agent });
  }

  /** /trigger：有参 → 直发任务；无参 → 任务面板。 */
  async function handleTriggerCommand(args: string[]) {
    const name = args[0]?.trim();
    if (name) {
      const b = wsBridge();
      if (!b?.triggerTask) return;
      try {
        await b.triggerTask({ name });
        transcript.addSystemMessage(t("app.triggered", { n: name }), activeSid);
        await loadTasks();
      } catch (e) {
        transcript.addSystemMessage(
          t("app.triggerFailed", { msg: (e as Error)?.message ?? String(e) }),
          activeSid,
        );
      }
    } else {
      switchView("tasks");
    }
  }

  /** 升级横幅重启（rant 2026-09-01T20:09:41）：调 emrg:restartDaemon 完整重启链
   *  （stop_all --skip-gui → GUI relaunch → 新 daemon）。TUI 会被 stop 链杀掉，
   *   用户需手动重开（设计如此）。失败 → 系统消息。 */
  async function handleUpgradeRestart() {
    const b = wsBridge();
    if (!b?.restartDaemon) return;
    setRestarting(true);
    try {
      await b.restartDaemon();
      // 成功：进程即将退出重启，无需清理（restarting 状态随进程消亡）
    } catch (e) {
      setRestarting(false);
      transcript.addSystemMessage(
        t("app.upgradeRestartFailed", { msg: e instanceof Error ? e.message : String(e) }),
        activeSid,
      );
    }
  }

  /** 横幅上的「立即升级」（宿主 2026-12-15 / 12-23）：一次点击做完两步 —— 主进程下载并
   *  核对 SHA-256，再把那一份交给独立进程换文件。这里只把「没有开始」的原因留在横幅上。 */
  async function handleWinUpgrade() {
    const w = appState.winUpdate;
    if (!w) return;
    const b = wsBridge();
    if (!b?.installUpdate) return;
    setWinUpgradeError(null);
    setWinUpgradePhase("downloading");
    try {
      const res = await b.installUpdate({ tag: w.tag, version: w.version });
      if (res && res.ok === false) {
        if (res.already) {
          setWinUpgradePhase("launching");
          return;
        }
        setWinUpgradePhase("idle");
        setWinUpgradeError(res.error || t("app.unknownError"));
        return;
      }
      const handed = await b.applyUpdate?.();
      if (handed && handed.ok === false) {
        setWinUpgradePhase("idle");
        setWinUpgradeError(handed.error || t("app.unknownError"));
        return;
      }
      setWinUpgradePhase("launching");
    } catch (e) {
      setWinUpgradePhase("idle");
      setWinUpgradeError(e instanceof Error ? e.message : String(e));
    }
  }

  const upgradeBanner = appState.upgradeBanner;
  const showUpgradeBanner =
    upgradeBanner && upgradeBanner.installed !== "" && upgradeBanner.installed !== dismissedUpgrade;
  const winUpdate = appState.winUpdate;

  return (
    <div className="react-shell" data-testid="react-shell">
      {showUpgradeBanner ? (
        <div id="upgrade-banner" role="status" data-testid="upgrade-banner">
          <span id="upgrade-banner-msg">
            {upgradeBanner.current && upgradeBanner.current !== upgradeBanner.installed
              ? t("app.upgradeBannerMsgFromTo", { from: upgradeBanner.current, to: upgradeBanner.installed })
              : t("app.upgradeBannerMsg", { version: upgradeBanner.installed })}
          </span>
          <button
            type="button"
            id="upgrade-banner-restart"
            className="btn btn-primary"
            data-testid="upgrade-banner-restart"
            disabled={restarting}
            onClick={() => void handleUpgradeRestart()}
          >
            {t("app.upgradeRestartBtn")}
          </button>
          <button
            type="button"
            id="upgrade-banner-dismiss"
            className="btn btn-ghost"
            title="✕"
            data-testid="upgrade-banner-dismiss"
            onClick={() => setDismissedUpgrade(upgradeBanner.installed)}
          >
            ✕
          </button>
        </div>
      ) : null}
      {appState.canSelfUpdate && winUpdate && winUpdate.tag !== dismissedWinUpdate ? (
        <div id="win-update-banner" role="status" data-testid="win-update-banner">
          <span id="win-update-banner-msg" data-testid="win-update-banner-msg">
            {winUpgradePhase === "downloading"
              ? t("app.winUpdateDownloading")
              : winUpgradePhase === "launching"
                ? t("app.winUpdateLaunching")
                : winUpgradeError
                  ? t("app.winUpdateFailed", { msg: winUpgradeError })
                  : t("app.winUpdateBannerMsg", { version: winUpdate.version })}
          </span>
          <button
            type="button"
            id="win-update-start"
            className="btn btn-primary"
            data-testid="win-update-start"
            disabled={winUpgradePhase !== "idle"}
            onClick={() => void handleWinUpgrade()}
          >
            {t("app.winUpdateStartBtn")}
          </button>
          <button
            type="button"
            id="win-update-dismiss"
            className="btn btn-ghost"
            title="✕"
            data-testid="win-update-dismiss"
            onClick={() => setDismissedWinUpdate(winUpdate.tag)}
          >
            ✕
          </button>
        </div>
      ) : null}
      <StatusBand
        running={busy}
        startedAtMs={activeTurnStart}
        usage={usageWindow}
        sessionId={activeSid}
        sessionName={activeSessionName}
        leftOpen={leftOpen}
        rightOpen={rightOpen}
        onToggleLeft={() => setLeftOpen((v) => !v)}
        onToggleRight={() => setRightOpen((v) => !v)}
        onOpenRanking={toggleRanking}
      />
      <UsageRanking
        open={ranking !== null}
        segment={ranking?.segment ?? "input"}
        anchor={ranking?.anchor ?? null}
        reading={usageWindow}
        nameOf={sessionNameOf}
        onOpenSession={(sid) => {
          // Item 8: the click opens that conversation, and the panel gets out of the way
          // in the same act — a panel left standing over the session it opened reads as a
          // second thing to dismiss.
          setRanking(null);
          void selectSession(sid);
        }}
        onClose={() => setRanking(null)}
      />
      <div className="react-shell-body">
        <IconRail activeView={activeView} onSwitchView={switchView} />
        {leftOpen ? (
          <>
            <aside
              className="react-shell-session"
              data-testid="session-column-aside"
              style={{ width: effectiveLeftWidth, flex: "none" }}
            >
              {activeView === "groups" ? (
                /* 群这一页，左栏列的是群（宿主 2027-01-02：飞书里的群就是左栏一行，
                   点哪一行进哪个群）——会话列表与两棵树在别页照旧。 */
                <GroupList
                  groups={groups}
                  histories={groupHistory}
                  activeGroupId={activeGroupId}
                  linked={groupsLinked}
                  error={groupsError}
                  onPick={(gid) => {
                    setActiveGroupId(gid);
                    setGroupSettingsOpen(false);
                  }}
                  onNew={() => setGroupNewOpen(true)}
                />
              ) : (
                <>
                  <SessionColumn
                    openSessions={appState.openSessions}
                    knownSessions={appState.sessions}
                    activeSid={activeSid}
                    turnStartBySid={appState.turnStartBySid}
                    onSelect={selectSession}
                    onClose={(sid) => void closeOpenSession(sid)}
                    onReorder={(sids) => void reorderOpenSessionList(sids)}
                    onSearch={() => setSearchOpen(true)}
                    onNew={() => dialogHost.current?.openNewSession()}
                    onOpenTerminal={(sid) => openTerminalFor(sid)}
                    labelFn={(agent, title, sid) => sessionLabel(agent, title, sid, machineNames)}
                  />
                  {/* The two trees, under the session list (issue #3068): what is running
                      above, what it is writing to below. */}
                  <LeftTrees
                    agentRoot={roots.agentRoot}
                    sessionRoot={roots.sessionRoot}
                    sessionRoots={activeSid ? (appState.sandboxRootsBySid[activeSid] ?? null) : null}
                    origin={roots.origin}
                    loadDir={loadDir}
                    onOpenFile={openFileInEditor}
                    onOpenTerminal={activeSid ? (path: string) => openTerminalFor(activeSid, path) : undefined}
                  />
                </>
              )}
            </aside>
            {/* Both handles are siblings of the columns they resize, never children: a
                6px strip inside the thing it sizes cannot be hit once that thing is 0. */}
            <ResizeHandle
              side="left"
              width={effectiveLeftWidth}
              bounds={leftBounds}
              onResize={resizeLeft}
              onReset={() => resizeLeft(LEFT_COLUMN_DEFAULT)}
            />
          </>
        ) : null}
        <main className="react-shell-main" data-testid="react-shell-main">
          {/* 切换被拒时人还停在原视图，而原视图可能是会话视图 —— 横幅属于整个主区，
              不属于面板分支（issue #2637 只搬进了面板，会话视图里点远程会话失败仍然没反应）。 */}
          {switchError ? (
            <div className="switch-banner" role="alert" data-testid="switch-error">
              {t("app.switchFailed", { msg: switchError })}
            </div>
          ) : null}
          {installNotice ? (
            <div className="switch-banner" role="alert" data-testid="install-error-banner">
              {installNotice}
            </div>
          ) : null}
          {activeView === "groups" ? (
            /* 主区是一个进了的群：上面群名与人数，中间消息流，下面写着发给谁的输入框；
               成员与群设置占右边 280px，和会话页的检查栏同一个位置。 */
            <div
              className="grp-pane"
              data-testid="groups-view"
            >
              <GroupPane
                group={activeGroup}
                messages={activeGroup ? (groupHistory[activeGroup.group_id] ?? []) : []}
                candidates={groupCandidates}
                error={activeGroup ? (groupHistoryError[activeGroup.group_id] ?? null) : null}
                settingsOpen={groupSettingsOpen}
                onOpenSettings={() => setGroupSettingsOpen((v) => !v)}
                onSend={sendGroupMessage}
                onOpenSession={openGroupSession}
              />
              {groupSettingsOpen && activeGroup ? (
                <GroupDrawer
                  group={activeGroup}
                  candidates={groupCandidates}
                  onEdit={editGroup}
                  onDelete={deleteGroup}
                  onOpenSession={openGroupSession}
                  onAddMember={() => setGroupAddOpen(true)}
                  onClose={() => setGroupSettingsOpen(false)}
                />
              ) : null}
            </div>
          ) : isPanelView ? (
            <>
              <WorkspaceView
                activeView={activeView}
                onSwitch={switchView}
                agents={agents}
                tasks={tasks}
                rants={rants}
                projectSessions={projectSessions}
                projectSessionsError={projectSessionsError}
                currentSid={activeSid}
                version={appState.currentVersion}
                latestRelease={appState.latestRelease}
                evolutionCount={appState.evolutionCount}
                onViewAgentSessions={(p) => void loadProjectSessions(p)}
                onSelectAgentSession={(p, sid) => void selectProjectSession(p, sid)}
                onOpenSession={(sid) => void selectSession(sid)}
                onOpenTerminal={(sid) => openTerminalFor(sid)}
                onInstallFailed={setInstallNotice}
                onAddAgent={() => void addProject()}
                onDeleteAgent={(p) => void deleteAgent(p)}
                onTriggerTask={(task) => void triggerTask(task)}
                onOpenSessionTask={(task) => void openTaskSession(task)}
                onEditTask={(task) => void openTaskForm(task)}
                onDeleteTask={(task) => void deleteTask(task)}
                onToggleTaskEnabled={(task) => void toggleTaskEnabled(task)}
                scheduled={scheduled}
                onCancelScheduled={(rec) => void cancelScheduled(rec)}
                onNewRant={() => void newRant()}
                onDeleteRant={(r) => void deleteRant(r)}
                renderer={mdRenderer}
              />
            </>
          ) : (
            <>
              {disconnected ? (
                <div className="conn-banner" role="alert" data-testid="conn-banner">
                  {t("app.sessionDisconnected")}
                </div>
              ) : null}
              <TranscriptView
                store={transcript}
                sid={activeSid}
                renderer={mdRenderer}
                hasMore={activePaging?.hasMore ?? false}
                loading={activePaging?.loading ?? false}
                onLoadOlder={onScrollTop}
                // 会话各自的滚动位置（issue #3024 清单第 6、7 条）：这一层活过聊天区的卸载
                scrollMemory={scrollMemoryRef}
                // A batch of annotations becomes one message (issue #3296). Host, 2026-12-18:
                // it fills the input box rather than being sent here, so the host can add
                // more before pressing enter.
                onAnnotateSend={(text) => {
                  composerInsertSeq.current += 1;
                  setComposerInsert({ id: composerInsertSeq.current, text });
                }}
              />
              <Composer
                store={transcript}
                sid={activeSid}
                busy={busy}
                onCommand={handleCommand}
                // The session's sandbox tier, as the daemon reported it (rant
                // 2026-09-30T09:30:16, GUI half): `sandbox_set` for a change made
                // anywhere, `resume_result.meta.sandbox` for the session this client
                // just opened. `null` = the daemon has not said, and the chip shows
                // its own default rather than pretending to know.
                sandbox={activeSid ? (appState.sandboxBySid[activeSid] ?? null) : null}
                onSandboxChange={(mode) => void bridge.setSandbox(activeSid, mode)}
                // 会话的额外可写根（rant 2026-10-09T09:43:39, GUI half）：同一个
                // 权威规则——列表是 daemon 的，`sandbox_roots` 帧写它，
                // `resume_result.meta.sandbox_roots` 是后开会话唯一的来源；这里只显示，
                // 并在有人问过之前保持 `null`（= 未知，不是 0）。
                sandboxRoots={activeSid ? (appState.sandboxRootsBySid[activeSid] ?? null) : null}
                // 会话的输入历史（issue #2349 part 2/2）：同一份权威——列表是 daemon 的，
                // 由上面的 effect 按会话读取；`null` = 还没问过（方向键因此照常移动光标）。
                inputHistory={activeSid ? (appState.inputHistoryBySid[activeSid] ?? null) : null}
                // 刚刚发出去的那条也进召回列表（issue #2349 part 2/2）：daemon 已经接受了
                // 它，所以它的文件现在就以这段文字结尾；不跟上，↑ 在「刚打完五句话的新
                // 会话」里就只能翻到会话打开那一刻为止——而那正是宿主最常按 ↑ 的时候。
                onPromptSent={(sid, text) => bridge.notePromptSubmitted(sid, text)}
                // 没有会话时发送先开一条（issue #3251）：怎么开是这一层的事，输入框只要
                // 一个 id —— 拿到就把这条消息发给它，而不是先回一句「请先创建一个对话」。
                onEnsureSession={ensureSessionForSend}
                onManageSandboxRoots={() => dialogHost.current?.openSandbox([])}
                // /rewind 的选中结果（issue #2384）：文本由 DialogHost 交上来，这里只
                // 负责给它一个新 id——同一个 id 只应用一次，宿主之后打的字不会被盖掉。
                insertRequest={composerInsert}
                // 用掉了就撤掉（宿主 2026-12-29：切到关于页再回来，输入框里又长出上次那批
                // 批注）。输入框在面板视图下会卸载，它自己记不住"已经生效过"。
                onInsertApplied={(id) =>
                  setComposerInsert((cur) => (cur && cur.id === id ? null : cur))
                }
                sendRequest={composerSend}
                // The band carries only what moves; the model and the connection do
                // not, so they live where the model is switched — the composer's chip
                // row (issue #2969). Same readings as before, one row lower.
                //
                // The chip is a control, not a label (host request, 2026-12-14, GUI
                // half): it switches *this conversation's* model through the daemon,
                // which already had the scope and already answered it — the GUI was
                // the only client with no way to ask. The session's own choice comes
                // from the store the daemon writes, never from a click.
                modelChip={
                  <ModelChip
                    connected={appState.connected}
                    globalModel={appState.model}
                    vision={appState.vision}
                    sessionModel={activeSid ? appState.modelBySid[activeSid] : undefined}
                    sid={activeSid}
                    onList={() => bridge.listSessionModels(activeSid)}
                    onChoose={(model) => bridge.setSessionModel(activeSid, model)}
                  />
                }
                mcpChip={
                  <McpChip
                    connected={appState.connected}
                    sid={activeSid}
                    sessionMcp={activeSid ? appState.mcpBySid[activeSid] : undefined}
                    onList={() => bridge.getMcp()}
                    onChoose={(servers) => bridge.setSessionMcp(activeSid, servers)}
                  />
                }
              />
              {/* 会话终端（docs/20261225-终端.html §02）：在输入框下面、主列里面，
                  高度由它自己的上边缘拖出来。 */}
              {activeSid && terminalOpen ? (
                <TerminalPanel
                  key={activeSid}
                  ref={terminalPanelRef}
                  sid={activeSid}
                  height={terminalHeight}
                  onHeight={resizeTerminal}
                  onCollapse={() => persistTerminalOpen(false)}
                />
              ) : null}
            </>
          )}
        </main>
        {rightOpen ? (
          <>
            <ResizeHandle
              side="right"
              width={effectiveRightWidth}
              bounds={rightBounds}
              onResize={resizeRight}
              onReset={() => resizeRight(RIGHT_COLUMN_DEFAULT)}
            />
            <aside
              className="react-shell-inspector"
              data-testid="inspector-aside"
              style={{ width: effectiveRightWidth, flex: "none" }}
            >
              <EditorPanel
                ref={editorRef}
                sid={activeSid}
                loadFile={loadFile}
                loadBytes={loadBytes}
                loadOfficePdf={loadOfficePdf}
                saveFile={saveFile}
                statFile={statFile}
                pickFile={pickFile}
                // Annotations made on the text in the editor fill the input box (host,
                // 2026-12-18) — the same door the transcript's batch and a page's batch use.
                onAnnotateSend={(text) => {
                  composerInsertSeq.current += 1;
                  setComposerInsert({ id: composerInsertSeq.current, text });
                }}
              />
            </aside>
          </>
        ) : null}
        {/* The history browser (item 6): the sessions the left column no longer lists.
            It sits above the dialogs because it is a reading surface, not a question —
            picking a row switches sessions and closes it. */}
        <SearchOverlay
          open={searchOpen}
          hits={searchHits}
          onClose={() => setSearchOpen(false)}
          onPick={(sid) => {
            setSearchOpen(false);
            void pickSession(sid);
          }}
        />
        {/* 新建群与加成员：窗口中央的弹层（宿主照着飞书说的那张）。 */}
        <GroupDialogs
          newOpen={groupNewOpen}
          addTo={groupAddOpen ? activeGroup : null}
          candidates={groupCandidates}
          existing={
            activeGroup
              ? (activeGroup.members || [])
                  .map((m) => memberAddress(activeGroup.user_id || "", m))
                  .filter(Boolean)
              : []
          }
          onCreate={createGroup}
          onAdd={(p) => editGroup({ group_id: p.group_id, add: p.add })}
          onClose={() => {
            setGroupNewOpen(false);
            setGroupAddOpen(false);
          }}
        />
        <DialogHost
          ref={dialogHost}
          sid={activeSid}
          sessions={appState.sessions}
          transcript={transcript}
          appState={appState}
          onSwitchSession={selectSession}
          onSandboxRootsOp={(op, path) => void bridge.setSandboxRoots(activeSid, op, path)}
          // 会话行的右键入口（docs/20261225-终端.html §02）：对话框先关，再开这个会话的终端。
          onOpenTerminal={(sid) => openTerminalFor(sid)}
          // 回退选中的那条的**原文**交回输入框（issue #2384）：与 TUI 同一个行为，
          // 两端在 rewind 之后的差别只剩下渲染方式。
          onRewindPicked={(text) => {
            composerInsertSeq.current += 1;
            setComposerInsert({ id: composerInsertSeq.current, text });
          }}
        />
        <ConfirmDialog request={dialogState.confirm} onDismiss={() => dispatch({ type: "close-confirm" })} />
        {/*
          daemon 的提权提问（rant 2026-09-29T15:52:38）。它渲染在 DialogHost 之外、
          与 ConfirmDialog 并列：提问属于**连接**而不属于某个对话框状态机，daemon
          正在阻塞等它，任何一层「稍后打开」都会把答复推到一个已超时的提问上。
        */}
        <ApprovalDialog
          request={appState.pendingApproval}
          onAnswer={(approved) => void bridge.respondApproval(approved)}
        />
        <TaskFormDialog
          request={taskForm}
          types={taskTypes}
          agents={agents}
          minInterval={minInterval}
          onSubmit={(payload) => void saveTask(payload)}
          onDismiss={() => setTaskForm(null)}
        />
        <RantDialog
          open={rantOpen}
          agents={agents}
          onSubmit={(payload) => void submitRant(payload)}
          onDismiss={() => setRantOpen(false)}
        />
      </div>
    </div>
  );
}
