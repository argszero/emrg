/**
 * daemonBridge.ts — daemon 事件桥（Batch 5 slice 1：final switch 的地基）。
 * 源：vanilla renderer/js/app.js App.handleEvent（1411-1600）+ Chat.handleDelta 等。
 *
 * 职责：订阅 `window.emrg.onEvent`，按事件类型把帧路由到：
 * - TranscriptStore（聊天区状态机，transcript.ts 已具备全部 handler）
 * - DaemonAppStore（会话列表/打开会话/连接状态/serverId/model/evolutionCount）
 * 严格按 sid 路由（#977 教训：会话串线根因 = 无 sid 隔离；P3 后每帧带 sid）。
 *
 * 纯逻辑、零 DOM：注入 onEvent/emrg/transcript/t，可脱离 Electron 单测。
 * Shell 接线（Batch 5 后续 slice）消费 store 渲染；本模块不碰 window.emrg 默认值
 * （测试/接线层负责注入）。
 */

import type { TranslateFn } from "./utils";
import { createSnapshotStore, type SnapshotStore } from "./snapshot-store";
import type { TranscriptStore, DeltaChunk, DoneData, ToolStartData, ToolEndData } from "./transcript";
import type { OpenSessionEntry } from "./sidebar";
import type { ImageAttach } from "./composer";
import type { TreeEntry } from "./fileTree";
import type { UsageGroup } from "./usageRanking";
import { logLine } from "./log";
import {
  extractImagePaths,
  imageAttachmentPaths,
  isRemoteSessionId,
} from "./remoteImage";

/** 上一次记过日志的 open_sessions sid 序列，避免同一帧重复写。 */
let lastOpenSids = "";

/* ── 事件帧（与 main.js 广播契约一致：{ type, data, sid }） ── */

/** 一个终端，按 daemon 的 `terminal_list` 描述（docs/20261225-终端.html §03）。 */
export interface TerminalInfo {
  terminal_id: string;
  title: string;
  cwd?: string;
  shell?: string;
  cols: number;
  rows: number;
  alive: boolean;
  exit_code: number | null;
}

/** `terminal_attach` 的应答：同一份描述，加上回放的那段缓冲。 */
export interface TerminalAttachReply {
  terminal_id: string;
  title?: string;
  cols?: number;
  rows?: number;
  alive: boolean;
  exit_code: number | null;
  replay: string;
}

/** daemon 推给每个在看这个终端的连接的四帧。 */
export interface TerminalEvent {
  type: "terminal_output" | "terminal_exit" | "terminal_renamed" | "terminal_closed";
  session_id?: string;
  terminal_id?: string;
  data?: string;
  code?: number | null;
  title?: string;
}

/** sessions 事件载荷（daemon sessions_list → main 重组） */
export interface SessionsData {
  sessions?: SessionSummary[];
}
export interface SessionSummary {
  session_id: string;
  title?: string;
  [k: string]: unknown;
}

/** status 事件载荷（main 连接状态广播） */
export interface StatusData {
  connected?: boolean;
  server_id?: string;
  model?: string;
  /** 生效的图片能力（daemon pong 报的值，不是 config.toml 的声明值） */
  vision?: boolean | null;
  current_version?: string;
  evolution_count?: number | null;
  auth_failed?: boolean;
  reconnecting?: boolean;
  installing?: boolean;
}

/** pong 事件载荷（daemon 心跳） */
export interface PongData {
  identity?: { instance_id?: string };
  model?: string;
  /** 生效的图片能力（rant 2026-09-17T16:53:02：pong / model_set / config_applied 都报它） */
  vision?: boolean;
  evolution_count?: number | null;
}

/** 收件箱里的一封（`inbox` 帧的 `queue[*]`）：daemon 算好的位置与开头几个字（issue #3204）。 */
export interface QueuedItem {
  request_id: string;
  position: number;
  preview?: string;
}

/**
 * `inbox` 帧的载荷：本会话收件箱的**整条**队列，不是增量（design §03）。谁在排队、各自
 * 第几位、开头几个字都在这一个数组里，渲染层整份替换、不自己加减位置。
 * `dropped` 只在有信没投递就没了（一轮非正常结束、会话被清空/删除）时出现。
 */
export interface InboxData {
  session_id?: string;
  queue?: QueuedItem[];
  dropped?: number;
}

/**
 * `inbox_withdrawn` 帧的载荷：`withdraw_message` 命令的回执。`changed:false` 不是错误
 * （那封信已经被读走、或已经被撤了）；失败时带 `error`。
 */
export interface InboxWithdrawnData {
  session_id?: string;
  request_id?: string;
  ok?: boolean;
  changed?: boolean;
  queue?: QueuedItem[];
  error?: string;
}

/**
 * `user_message` 帧的载荷（一行落成为会话历史里的 user 消息）：新消息落盘、或排队的信
 * 被投递进正在跑的那一轮，都是这一帧。`request_id` 认领是哪一行。
 */
export interface UserMessageData {
  request_id?: string;
  /**
   * daemon 写下这条消息时那一刻 —— 用户行的时刻只从这里来（rant 2026-10-17T10:03:08）。
   */
  timestamp?: string;
}
export interface ErrorData {
  message?: string;
}

/** upgrade 事件载荷（main.js 心跳检测 installed_version ≠ current_version → 专用事件） */
export interface UpgradeData {
  current_version?: string;
  installed_version?: string;
}

/** config_applied 事件载荷（daemon 热重载广播，issue #1380/#1387） */
export interface ConfigAppliedData {
  model?: string;
  /** 重载后的生效值；`applied` 是这次真的动了的键 */
  vision?: boolean;
  applied?: string[];
}

/** 统一事件帧（onEvent 回调入参） */
export interface DaemonEventFrame {
  type: string;
  data: Record<string, unknown> & { chunks?: DeltaChunk[] } & Partial<DoneData & ToolStartData & ToolEndData & StatusData & PongData & ConfigAppliedData & SessionsData & UserMessageData & InboxData & InboxWithdrawnData & ErrorData & UpgradeData>;
  sid?: string | null;
}

/* ── App 级状态 store（桥维护，Shell 消费） ── */

export interface DaemonAppState {
  /** 连接状态（status.connected / disconnected 事件驱动） */
  connected: boolean;
  /**
   * 这台机器能不能干活：配置存在、并且里面配了 Key（只由 `applyInit` 写）。
   *
   * 与 `connected` 是两个问题，所以是两个字段：`connected` 说的是"和 daemon 的线连着"，
   * main 每次恢复/重连都会发 `status{connected:true}`；`configured` 说的是"这台机器配好了"。
   * 曾经两者共用一个字段，于是一次重连就把登录卡判成"已经能用"而收起来——宿主点完登录
   * 切回界面，码和轮询一起没了。
   */
  configured: boolean;
  /** status 附带的诊断标记 */
  authFailed: boolean;
  reconnecting: boolean;
  installing: boolean;
  serverId: string;
  model: string;
  /**
   * The daemon's **effective** image capability, or null when no frame has said.
   *
   * Three states, and the null is not padding (rant 2026-09-17T16:53:02): `true` /
   * `false` are what the daemon reported it acts on, `null` means nothing has been
   * reported yet — so a surface can say "images: yes/no" instead of claiming a
   * capability from `config.toml`'s declaration, which is a *different* value
   * (the running daemon resolved the entry-key → top-level-default priority at
   * startup, and both a `/model` switch and an `[llm] vision` reload move it).
   */
  vision: boolean | null;
  currentVersion: string;
  /**
   * The newest published release, as the daemon last read it on demand (issue #3212).
   *
   * The third of three version numbers, and the only one that describes the world rather
   * than this machine: `currentVersion` is what the process runs, the banner's installed
   * version is what is on disk, and this is what exists upstream. `null` is "not asked".
   */
  latestRelease: UpdateCheckReading | null;
  /**
   * Whether this window's main process can install a new release itself.
   *
   * True only in the installed Windows app (main.js SELF_UPDATE): the prompt's button
   * hands main a tag, which downloads the installer, verifies its SHA-256 and runs it
   * silently — the installer closes the old version and opens the new one. Source
   * checkouts and the other platforms have no such path, so a prompt there would be a
   * dead button.
   */
  canSelfUpdate: boolean;
  /**
   * The Windows one-click upgrade prompt (host, 2026-12-15): a newer release the main
   * process found on its heartbeat, carrying the tag to install. `null` = nothing to offer.
   */
  winUpdate: { tag: string; version: string } | null;
  evolutionCount: number | null;
  sessions: SessionSummary[];
  openSessions: OpenSessionEntry[];
  /**
   * The session the backend reports as current (rant 2026-11-18T18:41:06, issue #2985).
   *
   * Three states, and `undefined` is the one that keeps this honest: absent means the
   * backend has not said (an older main process, and the frames most tests emit, which
   * carry the list alone), `null` means it says it has none — the one it had was just
   * closed — and a string is that session. Reading "not reported" as "none" is how a
   * renderer switches the host away from a session nothing disowned: an absence is not
   * a negative answer.
   */
  reportedSid?: string | null;
  /** 每会话 busy 锁（P3 slice 1：done/cancelled 按 sid 释放，不误清激活会话） */
  busyBySid: Record<string, boolean>;
  /** 每会话 turn 开始时刻（epoch ms；rant 2026-09-02T10:36:26 daemon turn_start 权威广播） */
  turnStartBySid: Record<string, number>;
  /**
   * The daemon's rolling 24-hour token window (rant 2026-11-19T09:31:00).
   *
   * `null` = the daemon has not answered one yet. It is **not** per session and it is
   * not per turn: the window covers whatever was spent in the last 24 hours, so it
   * survives a session switch, a window close and a GUI restart — that figure was the
   * defect the host reported. What replaced it is one ledger in the daemon, read here.
   */
  usageWindow: UsageWindowReading | null;
  /**
   * How many rewinds of each session this client has been told about (#2351).
   *
   * A rewind rewrites the session's persisted history, so every client showing that
   * session has to rebuild its transcript from the file rather than keep the rows it
   * happens to hold. The daemon broadcasts `rewind_result` to every connection
   * subscribed to the session — the requester's own reply is forwarded by the main
   * process as the same event — so this counter is the one signal both cases share.
   * Shell watches it and reloads that session; the value itself is only ever
   * compared for change.
   */
  rewoundBySid: Record<string, number>;
  /** 每会话断线标记（P3 finalize：后台会话断线不触发全局 UI） */
  disconnectedBySid: Record<string, boolean>;
  /**
   * The session's sandbox tier, as the daemon last reported it (rant
   * 2026-09-30T09:30:16, GUI half).
   *
   * The tier belongs to the *session* and the daemon is its only writer, so the
   * GUI holds no tier of its own — this map is the display of what the daemon
   * said, written from two frames and never from a click: `sandbox_set` (both the
   * requester's own reply and another client's broadcast carry it) and
   * `resume_result.meta.sandbox`, which is the only one a session opened *later*
   * can be told by, because a broadcast is never replayed.
   *
   * An absent key means "the daemon has not said", which is not the same as
   * `workspace-write`: the chip falls back to its own default for display, but
   * nothing here should claim a tier the daemon never stated.
   */
  sandboxBySid: Record<string, string>;
  /**
   * The model this conversation chose, as the daemon last reported it (host
   * request, 2026-12-14, GUI half).
   *
   * Same shape of authority as `sandboxBySid` and the same reason for it: the
   * choice belongs to the *session*, the daemon persists it in that session's
   * `meta.json` and is its only writer, so this map is a display and never a copy.
   * It is written from two frames and never from a click — `session_model_set`
   * (the requester's own reply and every other connection's broadcast carry the
   * same payload) and `resume_result.meta.model`, the only way a session opened
   * *later* can be told, because a broadcast is never replayed.
   *
   * Three states, deliberately not two: an **absent key** means "the daemon has
   * not said", `null` means "this conversation follows the global model", and a
   * name means it chose one. Folding `null` into the global model's *name* would
   * lose the difference the daemon went out of its way to report — the moment the
   * global model moves, "follows it" and "was set to what it happens to be" part.
   */
  modelBySid: Record<string, string | null>;
  /**
   * The MCP servers this conversation enables, as the daemon last reported it
   * (host request, 2026-12-15).
   *
   * Same shape of authority as `modelBySid`: the choice belongs to the session,
   * the daemon stores it in `meta.json` and is its only writer, so this map is
   * written from the `session_mcp_set` frame and from
   * `resume_result.meta.mcp_servers` — never from a click. Three states: an
   * absent key is "the daemon has not said", `null` is "this conversation
   * follows the global MCP configuration", and a list is an explicit choice
   * (possibly empty: no MCP servers in this one).
   */
  mcpBySid: Record<string, string[] | null>;
  /**
   * The session's host-named extra writable roots, as the daemon last reported
   * them (rant 2026-10-09T09:43:39, GUI half).
   *
   * Same shape of authority as `sandboxBySid` and the same reason for it: the
   * daemon judges every path against the tier in force, persists the list in the
   * session's `meta.json`, and is its only writer — so this map is a display, not
   * a copy. It is written from a `sandbox_roots` frame (the reply to an add /
   * remove / list, or another client's broadcast of a write) and from
   * `resume_result.meta.sandbox_roots`, the only way a session opened later can be
   * told, because a broadcast is never replayed.
   *
   * An absent key means "the daemon has not said", which is not the same as an
   * empty list: a session with no roots and a session nobody has asked about are
   * different states, and only the second one should show a "loading" surface.
   */
  sandboxRootsBySid: Record<string, string[]>;
  /**
   * The same surface **typed, with provenance** (issue #2492): every grant the
   * session may write under — the ones the host named and the ones the
   * installation's default manifest supplies — each with its kind and its
   * `source`.
   *
   * It exists beside `sandboxRootsBySid` rather than replacing it because they
   * answer different questions: the path map is what this client shows as *the
   * host's list* (and what `resume_result.meta.sandbox_roots` has always
   * carried), while this one is the whole writable surface. Without it a default
   * would be invisible in the GUI, and a grant nobody can see is one nobody can
   * withdraw — the deployment constant host decision D5 deleted, back under a new
   * name.
   *
   * An absent key means "the daemon has not said", exactly as above.
   */
  sandboxGrantsBySid: Record<string, SandboxGrant[]>;
  /**
   * The last word the daemon had on a roots op for this session: a refusal (the
   * rule it named), a "nothing changed" notice, or a plain success.
   *
   * It rides the same frames as the list and is kept *beside* it rather than
   * inferred from a change in it — a `remove` of a path that was never a root
   * changes nothing and still has something to say, and an `add` at `read-only`
   * stores the path while reporting that it will not apply. Both were measured
   * on head `4eb69bab`; reading a notice as "do not store" is the bug they cost.
   */
  sandboxRootsNoticeBySid: Record<string, SandboxRootsNotice>;
  /**
   * The prompts the host typed in each session, oldest first, as the daemon holds
   * them (issue #2349, part 2/2: the GUI half of the daemon-owned input history).
   *
   * The daemon is the only writer of that list — it files every prompt it accepts
   * into `<session_dir>/input_history.jsonl` — so this map is a *reading*, taken
   * when a session is opened, and it is re-read rather than extended: a client that
   * appended its own sends would be showing itself what it typed, not what the
   * session holds, and the two part company the moment another client, a rewind or
   * a compaction touches the same session.
   *
   * An absent key means "nobody has asked about this session yet", which is not the
   * same as an empty list: a session nothing has been typed in and a session this
   * client has not asked about are different states, and only the second is loading.
   */
  inputHistoryBySid: Record<string, string[]>;
  /** upgrade 事件（心跳检测 installed ≠ current → "重启生效"横幅；null=无待重启提示） */
  upgradeBanner: { current: string; installed: string } | null;
  /**
   * The daemon's open approval question, or null when it is not asking one.
   *
   * The daemon is *blocked* on this: a confined command it was asked to run
   * waits for an answer, and no answer at all is a refusal (rant
   * 2026-09-29T15:52:38.987951+08:00, requirement 1). So the frame is not a
   * notification to decorate the transcript with — it is a state the GUI has to
   * surface, which is why it lives in the store rather than in a local ref.
   */
  pendingApproval: PendingApproval | null;
}

/** `approval_request` 帧的载荷（daemon `request_approval`）。 */
export interface PendingApproval {
  requestId: string;
  question: string;
  /**
   * 提问的各部分（rant 2026-11-30T20:44:24）：要执行什么、放开哪一档、为什么。
   * daemon 已经把它们分开发出来，界面才能给每一块自己的份量，而不去解析
   * `question` 那句话——解析出来的是第二份事实，正是这张对话框要避免的。
   * 老 daemon 不发这个字段，那时按 `question` 原样显示。
   */
  parts: ApprovalParts | null;
  /** 发出提问的会话；回答要写回同一条连接。 */
  sessionId: string | null;
}

/**
 * 一次提权提问的三个部分（帧里的 `parts`）。
 *
 * 两档的含义由 daemon 给（唯一生产者），界面认识这一档时用自己的译文显示，
 * 不认识的档照搬 daemon 那句——那一档只有 daemon 说得清。
 */
export interface ApprovalParts {
  subject: string;
  fromTier: string;
  toTier: string;
  fromMeaning: string;
  toMeaning: string;
  justification: string;
}

/**
 * 从帧里读出 `parts`，读不出就是 `null`。
 *
 * 判据是「至少有一个字段」：没有 `parts` 的帧、空对象、以及所有字段都空的
 * `parts`，都不该让界面用一片空白替换掉原样的提问文本。
 */
function readApprovalParts(frame: unknown): ApprovalParts | null {
  const raw = (frame as { parts?: Record<string, unknown> } | null)?.parts;
  if (!raw || typeof raw !== "object") return null;
  const text = (key: string) => (typeof raw[key] === "string" ? String(raw[key]) : "");
  const parts: ApprovalParts = {
    subject: text("subject"),
    fromTier: text("from_tier"),
    toTier: text("to_tier"),
    fromMeaning: text("from_meaning"),
    toMeaning: text("to_meaning"),
    justification: text("justification"),
  };
  return parts.subject || parts.toTier ? parts : null;
}

/**
 * What the daemon said about a roots op, beyond the list itself.
 *
 * `kind` is the *daemon's* three-way answer, not a client's guess: `error` is a
 * refusal that names the rule (`verdict.refusal`), `notice` is "nothing changed,
 * and here is why" (`verdict.notice` — an already-covered path, or a root stored
 * under a tier that gives no root), and `ok` is a write that went through. A
 * frame carrying both `error` and `roots` still has a list worth rendering: the
 * refusal is about the path, never about the roots already stored.
 */
export interface SandboxRootsNotice {
  kind: "ok" | "notice" | "error";
  text: string;
  op: string;
}

const SID_NULL = "__emrg_null_sid__";
const KEY = (sid?: string | null): string => sid || SID_NULL;

/** `resume_result` 帧的载荷（daemon `_handle_resume_session` → `meta.turn`）。 */
export interface ResumeResultData {
  type?: string;
  session_id?: string;
  meta?: {
    turn?: { running?: boolean; started_at?: number | null } | null;
    /** 会话已存的 sandbox 档位（daemon `resolve_client_tier`；未设置过也会报默认档） */
    sandbox?: string | null;
    /**
     * 这条会话自己选的模型（daemon `session.model`）。`null` = 跟随全局；键**缺席**
     * = 报这一帧的 daemon 早于这个字段，那是「没说」而不是「跟随全局」。
     */
    model?: string | null;
    /** 会话已存的额外可写根（daemon 每个快照都发；空列表 = 确实没有） */
    sandbox_roots?: string[] | null;
    /**
     * 收件箱文件里还躺着的那些信（daemon 现读收件箱算出来）。打开会话时看到的排队标记
     * 靠这一份 —— `inbox` 帧只在文件变了的时候才广播，打开时那一帧早就过去了。
     */
    queue?: QueuedItem[] | null;
  } | null;
}

/**
 * `resume_result` 快照说「这个会话的轮正在跑」时，那个轮的开始时刻（epoch ms）。
 *
 * requirement 1 给了 `meta["turn"]` 会话的轮状态（`{"running": bool, "started_at": epoch}`）
 * ——事实归 daemon，客户端只渲染它。打开一个轮已经在跑的会话，必须显示它**已经**跑了多久：
 * 所以这里返回一个**时刻**而不是时长，由读的人拿同一个时钟相减。TUI 侧的同一条规则是
 * `resume_turn_instant`（`emrg/client/app.py`），两个客户端刻意用同一个判据，免得漂移。
 *
 * `null` 覆盖所有「没什么可渲染」的形状：没有快照、会话没有轮、running 但没有可用时刻。
 */
export function resumeTurnInstantMs(meta: unknown): number | null {
  const turn = (meta as { turn?: unknown } | null | undefined)?.turn;
  if (typeof turn !== "object" || turn === null) return null;
  const t = turn as { running?: unknown; started_at?: unknown };
  if (t.running !== true) return null;
  const started = t.started_at;
  if (typeof started !== "number" || !(started > 0)) return null;
  return started * 1000;
}

/**
 * The session's stored sandbox tier from a `resume_result` snapshot, or null when
 * the frame stated none (rant 2026-09-30T09:30:16, GUI half).
 *
 * Same reasoning as `resumeTurnInstantMs` above: the snapshot is the *only* frame a
 * session opened later can learn the tier from, because `sandbox_set` is a
 * broadcast and a broadcast is never replayed. `null` means "the daemon did not
 * say", which is not a tier — claiming `workspace-write` here would put a value in
 * the store that the daemon never reported.
 */
export function resumeSandboxMode(meta: unknown): string | null {
  const mode = (meta as { sandbox?: unknown } | null | undefined)?.sandbox;
  return typeof mode === "string" && mode ? mode : null;
}

/**
 * The model a conversation chose, from a `resume_result` snapshot (host request,
 * 2026-12-14, GUI half).
 *
 * `undefined` means the snapshot did not carry the key at all — a daemon older
 * than this field — and that is *not* the same as `null`, which is the daemon
 * saying "this conversation follows the global model". Reading the absence as a
 * choice would put a claim in the store the daemon never made, and the chip would
 * then show the global model's name as though the session had picked it.
 */
export function resumeSessionModel(meta: unknown): string | null | undefined {
  const m = meta as { model?: unknown } | null | undefined;
  if (!m || typeof m !== "object" || !("model" in m)) return undefined;
  const v = m.model;
  if (v === null || v === undefined) return null;
  // An empty name is how the wire spells "follow the global model" (the same
  // spelling `session_model_set` uses), so it folds into `null` rather than
  // becoming a model named "".
  return typeof v === "string" && v ? v : null;
}

/**
 * The MCP servers a conversation selected, from a `resume_result` snapshot
 * (host request, 2026-12-15).
 *
 * `undefined` means the snapshot did not carry the key at all — a daemon older
 * than this field — which is not the same as `null`, the daemon saying "this
 * conversation follows the global MCP configuration".
 */
export function resumeSessionMcp(meta: unknown): string[] | null | undefined {
  const m = meta as { mcp_servers?: unknown } | null | undefined;
  if (!m || typeof m !== "object" || !("mcp_servers" in m)) return undefined;
  const v = m.mcp_servers;
  if (v === null || v === undefined) return null;
  if (!Array.isArray(v)) return undefined;
  return v.filter((x): x is string => typeof x === "string");
}

/**
 * The session's stored extra writable roots from a `resume_result` snapshot, or
 * null when the snapshot did not carry a list (rant 2026-10-09T09:43:39, GUI half).
 *
 * Unlike the tier, this key is written on **every** snapshot — `daemon.py` sends
 * `session.sandbox_roots` unconditionally, because an empty list is a fact about
 * the session and the `sandbox_roots` frame is a broadcast that is never replayed.
 * So `[]` here is "this session has no extra roots", and `null` is "the snapshot
 * did not say" — the two must not collapse into one, or a session opened later
 * would claim a state the daemon never reported.
 */
export function resumeSandboxRoots(meta: unknown): string[] | null {
  const roots = (meta as { sandbox_roots?: unknown } | null | undefined)?.sandbox_roots;
  if (!Array.isArray(roots)) return null;
  return roots.filter((r): r is string => typeof r === "string");
}

/**
 * One typed writable grant, as the daemon reports it (issue #2492).
 *
 * `kind` is the object's kind (`directory`, `file`, and `registry` for the kind
 * the model carries but no dialect enforces yet), and `source` says who named it:
 * `session` for a grant the host typed, `default` for an entry of the
 * installation's manifest. The GUI shows both, because a default that cannot be
 * told from a root the host named is one they cannot decide to withdraw.
 */
export interface SandboxGrant {
  kind: string;
  target: string;
  source: string;
}

/**
 * The grants a `sandbox_roots` frame or a `resume_result` snapshot carries, or
 * `null` when it carried none.
 *
 * Tolerant in one direction only, like the daemon's own reader: an entry that is
 * not a grant is **dropped**, because a malformed entry that survived would
 * describe a writable surface the run does not have.
 */
export function readSandboxGrants(value: unknown): SandboxGrant[] | null {
  if (!Array.isArray(value)) return null;
  return value.flatMap((entry): SandboxGrant[] => {
    if (!entry || typeof entry !== "object") return [];
    const { kind, target, source } = entry as Record<string, unknown>;
    if (typeof kind !== "string" || typeof target !== "string" || typeof source !== "string") {
      return [];
    }
    return [{ kind, target, source }];
  });
}

/** The typed grants a resumed session's snapshot carries, or `null` (see above). */
export function resumeSandboxGrants(meta: unknown): SandboxGrant[] | null {
  const meta_ = meta as { sandbox_grants?: unknown } | null | undefined;
  return readSandboxGrants(meta_?.sandbox_grants);
}

export function createDaemonAppStore(): SnapshotStore<DaemonAppState> {
  return createSnapshotStore<DaemonAppState>({
    connected: false,
    configured: false,
    authFailed: false,
    reconnecting: false,
    installing: false,
    serverId: "",
    model: "",
    // Nothing has reported it yet — not `false`, which would be a claim about the
    // daemon's capability made before any frame arrived (see `DaemonAppState.vision`).
    vision: null,
    currentVersion: "",
    latestRelease: null,
    canSelfUpdate: false,
    winUpdate: null,
    evolutionCount: null,
    sessions: [],
    openSessions: [],
    busyBySid: {},
    turnStartBySid: {},
    usageWindow: null,
    rewoundBySid: {},
    disconnectedBySid: {},
    sandboxBySid: {},
    modelBySid: {},
    mcpBySid: {},
    sandboxRootsBySid: {},
    sandboxGrantsBySid: {},
    sandboxRootsNoticeBySid: {},
    inputHistoryBySid: {},
    upgradeBanner: null,
    pendingApproval: null,
  });
}

/* ── MCP ── */

/** One configured MCP server, as the daemon reports it (`mcp_status` frame). */
export interface McpServerRow {
  name: string;
  transport: string;
  /** The global default this machine's `config.toml` carries for this server. */
  enabled: boolean;
  state: string;
  error: string;
  tools: string[];
}

/** This machine's `[mcp]` configuration and the state of every server. */
export interface McpStatus {
  enabled: boolean;
  servers: McpServerRow[];
}

/* ── 桥 ── */

export interface SendMessagePayload {
  sessionId: string | null;
  text: string;
  requestId?: string;
  sandbox?: string;
  /** 图片附件（rant 2026-09-02T15:23:53：透传 sendTask → daemon vision） */
  images?: ImageAttach[] | null;
}

/** window.emrg.init() 返回值（main.js emrg:init 处理器 → preload.init） */
/**
 * One answer to "is there a newer release than the one running" (issue #3212).
 *
 * One shape for both carriers — the reading the daemon carries on the opening `init` and
 * the answer a press brings back. A panel that rendered the two differently would make
 * the version line mean one thing before a click and another after it.
 */
export interface UpdateCheckReading {
  ok: boolean;
  /** Why the reading could not be taken. A failure is a state to show, not a throw. */
  error: string | null;
  tag: string | null;
  version: string | null;
  publishedAt: string | null;
  /** When the daemon took this reading, epoch seconds; null when it never did. */
  checkedAt: number | null;
  /** True when the daemon answered from its cache instead of asking GitHub. */
  cached: boolean;
  isNewer: boolean;
  compareVersion: string;
}

/**
 * The daemon's stored reading as the renderer keeps it, or null for "never asked".
 *
 * `null` and "current" render differently and must: a daemon that has not been asked
 * knows nothing about the world, and saying "up to date" on its behalf is the defect the
 * field exists to fix.
 */
export function reportedReading(raw: unknown): UpdateCheckReading | null {
  if (!raw || typeof raw !== "object") return null;
  const r = raw as Record<string, unknown>;
  const version = typeof r.version === "string" ? r.version : "";
  const tag = typeof r.tag === "string" ? r.tag : "";
  if (!version && !tag) return null;
  return {
    ok: true,
    error: null,
    tag: tag || `v${version}`,
    version: version || tag.replace(/^v/, ""),
    publishedAt: typeof r.published_at === "string" && r.published_at ? r.published_at : null,
    checkedAt: typeof r.checked_at === "number" ? r.checked_at : null,
    // Taken by the daemon at some earlier point, never by the press that is reading this.
    cached: true,
    isNewer: r.is_newer === true,
    compareVersion: typeof r.compare_version === "string" ? r.compare_version : "",
  };
}

export interface InitResult {
  config_exists?: boolean;
  api_key_configured?: boolean;
  /** 生效的图片能力（main.js 从 pong 透传；布尔才是读数，缺失=未知） */
  vision?: boolean | null;
  server_id?: string;
  model?: string;
  evolution_count?: number | null;
  current_version?: string;
  /**
   * The version on disk, as the daemon read it for this same pong.
   *
   * The upgrade banner had exactly one producer: the 15-second heartbeat in `main.js`.
   * Measured 2026-11-22 (rant 2026-11-22T13:43:13): installed 0.3.73 on disk, 0.3.72 in
   * the running daemon, and the prompt never appeared — that log holds `[gui] connected
   * to emrgd` and no `[gui] heartbeat started` at all. Carrying the fact on the opening
   * reading gives it a producer that no timer can withhold, so a dead heartbeat costs a
   * delay at most.
   */
  installed_version?: string;
  /** The newest published release as last read on demand (issue #3212); see `reportedReading`. */
  latest_release?: unknown;
  /**
   * Whether main can install a new release itself (host, 2026-12-15): true only in the
   * installed Windows app. Absent on an older main process, which leaves the previous
   * answer alone instead of claiming a capability this build does not have.
   */
  can_self_update?: unknown;
  version?: string;
  sessions?: SessionSummary[];
  open_sessions?: OpenSessionEntry[];
  /**
   * The session the backend restored as current.
   *
   * Spelled as `emrg:getOpenSessions`' return, the `open_sessions` broadcast and
   * `gui_state.json` spell it — one fact, one name, every carrier. It said `active_sid`
   * here and nowhere else, so this reader looked for a field no writer sent.
   */
  activeSid?: string | null;
}

/** 注入依赖（onEvent/emrg 不设默认，接线层显式传入） */
/**
 * The daemon's rolling 24-hour window (rant 2026-11-19T09:31:00).
 *
 * Three segments kept apart, and each is `null` when no response in the window reported
 * it: a client that showed 0 there would claim nothing was spent, where the truth is that
 * nothing measured it. `windowStart`/`windowEnd` say which 24 hours these are, so a client
 * can label the figure with the daemon's clock rather than its own.
 */
export interface UsageWindowReading {
  input: number | null;
  cache: number | null;
  output: number | null;
  /**
   * The same three segments for the session that was asked about (issue #3072).
   *
   * Two readings, and neither is derived from the other: the three above are the
   * **machine's** last 24 hours — every session, every background round — and these are
   * one conversation's share of the same window. Optional, because `null` for one of
   * them means "not measured" and an absent field means the same: a request that names
   * no session is answered with the machine figures and nothing on this side, and
   * falling back to the machine number here would claim one session spent the day.
   */
  sessionInput?: number | null;
  sessionCache?: number | null;
  sessionOutput?: number | null;
  /**
   * The same window grouped by session (rant 2026-11-20T17:30:50).
   *
   * One row per session the window names, plus one row whose `session` is `null` — the
   * volume recorded before rows carried a session, which belongs to no conversation. The
   * machine's three figures above are the sum of these rows and that one, so a ranking
   * and the total printed beside it cannot disagree. Absent on an older daemon, which is
   * why the panel ranks an empty list rather than inventing rows.
   */
  groups?: UsageGroup[];
  windowStart: number | null;
  windowEnd: number | null;
}

/** A count the daemon reported, or `null` — never a number invented from a bad answer. */
function aReportedCount(value: unknown): number | null {
  return typeof value === "number" && Number.isFinite(value) && value >= 0
    ? Math.floor(value)
    : null;
}

/**
 * The window's per-session rows, as the daemon grouped them.
 *
 * A row that names no session stays a row: it is the older volume, and dropping it here
 * is what would make the ranking's rows stop adding up to the machine total. Its `session`
 * is `null` rather than `""`, because an empty id is a value a caller could compare and a
 * missing one is not.
 */
function aReportedGroups(value: unknown): UsageGroup[] {
  if (!Array.isArray(value)) return [];
  const rows: UsageGroup[] = [];
  for (const raw of value) {
    if (!raw || typeof raw !== "object") continue;
    const group = raw as Record<string, unknown>;
    rows.push({
      session: typeof group.session === "string" && group.session ? group.session : null,
      calls: aReportedCount(group.calls) ?? 0,
      input: aReportedCount(group.input),
      cache: aReportedCount(group.cache),
      output: aReportedCount(group.output),
    });
  }
  return rows;
}

export interface DaemonBridgeDeps {
  onEvent: (cb: (evt: DaemonEventFrame) => void) => () => void;
  emrg: {
    sendMessage(p: SendMessagePayload): Promise<{ requestId?: string }>;
    /**
     * Close one open session (preload.closeSession；未接线时为 undefined）。
     *
     * Closing keeps the session's data on disk — it drops the connection, the open
     * entry and the content rendered for it. That is what makes reopening the same
     * session a replay of the daemon's history rather than a resume of whatever this
     * window still held in memory (rant 2026-11-18T18:41:06, item 8).
     */
    closeSession?(p: { sessionId: string }): Promise<{ ok?: boolean; closed?: boolean }>;
    /**
     * Reorder the open-session list (preload.reorderOpenSessions；未接线时为 undefined)。
     *
     * The main process owns the order (issue #3022): this hands it the sequence the user
     * dragged into place and nothing else. The list that comes back on the next
     * `open_sessions` broadcast is the answer — a renderer that also moved its own copy
     * would be right about itself and wrong as soon as main refused.
     */
    reorderOpenSessions?(p: { sids: string[] }): Promise<unknown>;
    /** Host, 2026-12-16: Settings → Machines (list, rename, delete). */
    listMachines?(): Promise<unknown>;
    /**
     * The group page (host, 2027-01-02): the roster read, a group made, a message for a whole
     * group, and the two writes. Named here for the reason every channel above is named — a
     * channel missing from this literal reaches the bridge as `undefined`, and the page would
     * then read "this build cannot ask" as "there are no groups".
     */
    listGroupCandidates?(): Promise<unknown>;
    createGroup?(p: unknown): Promise<unknown>;
    listGroups?(): Promise<unknown>;
    /** 一个群的对话历史（preload.listGroupMessages）：板上的 `messages.jsonl` 读一次。 */
    listGroupMessages?(p: unknown): Promise<unknown>;
    sendGroupMessage?(p: unknown): Promise<unknown>;
    groupEdit?(p: unknown): Promise<unknown>;
    groupDelete?(p: unknown): Promise<unknown>;
    renameMachine?(p: { machineId: string; name: string }): Promise<unknown>;
    deleteMachine?(p: { machineId: string }): Promise<unknown>;
    /**
     * 会话终端（docs/20261225-终端.html §03）：五个有应答的命令走 `terminal`，两个不等
     * 应答的（`terminal_input` / `terminal_resize`）走 `terminalSend`。在这里点名，理由与
     * 上面每个通道一样：名字缺了就变成 `undefined`，面板读成「问不了」。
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
    /**
     * 远程会话里流式到达的图片（宿主 2026-12-26；preload.localizeImages，未接线时为
     * undefined）：正文里的绝对路径交给 main，它用会话自己的连接 `read_image` 取回字节、
     * 写进本机缓存，答回 `{ 远程路径: 本机副本路径 }`。
     */
    localizeImages?(p: { sessionId: string; paths: string[] }): Promise<Record<string, string>>;
    init?(): Promise<InitResult>;
    /**
     * The daemon's rolling 24-hour token window (preload.usageWindow；未接线时为
     * undefined) — rant 2026-11-19T09:31:00.
     *
     * The daemon owns the ledger, so the GUI asks for the window instead of adding up
     * usage it happened to see: a client's own total is a second ledger, and it is the
     * one that resets every time a window closes.
     */
    usageWindow?(p?: { sessionId?: string | null }): Promise<{
      input?: unknown;
      cache?: unknown;
      output?: unknown;
      /** The named session's share of the same window, or absent when none was named. */
      session?: { input?: unknown; cache?: unknown; output?: unknown };
      /** The window grouped by session (rant 2026-11-20T17:30:50). */
      groups?: unknown;
      windowStart?: unknown;
      windowEnd?: unknown;
    }>;
    /**
     * Host, 2026-12-18: whole-file bytes for the document preview.
     *
     * `origin` names the machine the file belongs to: absent or `null` is this
     * machine, `remote|<sid>` is the machine behind that connection (host,
     * 2026-12-19 — the path alone cannot say which machine's file it is).
     */
    readFileBytes?(p: { path: string; origin?: string | null }): Promise<{
      data?: string;
      size?: number | null;
      error?: string | null;
      errorCode?: string | null;
    }>;
    /** Host, 2026-12-18: Word / PowerPoint converted to PDF on the owning machine. */
    convertOffice?(p: { path: string; origin?: string | null }): Promise<{
      data?: string;
      size?: number | null;
      error?: string | null;
      errorCode?: string | null;
    }>;
    /** 回答 daemon 的提权提问（preload.respondApproval；未接线时为 undefined） */
    respondApproval?(p: {
      sessionId: string;
      requestId: string;
      approved: boolean;
    }): Promise<{ ok?: boolean }>;
    /**
     * Set a session's sandbox tier (preload.setSandbox；未接线时为 undefined）。
     *
     * Only the intent crosses: main resolves the session's cwd and the daemon
     * stores and broadcasts the tier (rant 2026-09-30T09:30:16, GUI half).
     */
    setSandbox?(p: { sessionId: string; mode: string }): Promise<unknown>;
    /**
     * Switch one conversation's model, or hand it back to the global one with an
     * empty `model` (preload.setModel with a `sessionId`；未接线时为 undefined）。
     *
     * Only the intent crosses: main resolves the session's cwd and the daemon
     * stores the choice and broadcasts `session_model_set`.
     */
    setModel?(p: { model: string; sessionId?: string }): Promise<unknown>;
    /** This machine's MCP configuration and every server's state (preload.getMcp). */
    getMcp?(): Promise<unknown>;
    /** Edit the global `[mcp]` default-enabled switches (preload.setMcp). */
    setMcp?(p: { enabled?: boolean; servers?: Record<string, boolean> }): Promise<unknown>;
    /** Set one conversation's MCP server selection; `null` = follow global. */
    setSessionMcp?(p: { sessionId: string; servers: string[] | null }): Promise<unknown>;
    /**
     * The model table plus which one a conversation is on (preload.listModels；
     * 未接线时为 undefined）。
     *
     * The answer is `unknown` on purpose: this channel has returned a bare array
     * (a build from before a session could be named) and now returns an object,
     * and the reader below accepts either and answers `null` for anything else. A
     * narrow type here would be a claim the channel cannot keep, and the wrapper in
     * `DaemonBridgeProvider` could not satisfy it without a cast — which is the
     * same claim, only unverified.
     */
    listModels?(p?: { sessionId?: string }): Promise<unknown>;
    /**
     * Add, remove or list a session's extra writable roots (preload.setSandboxRoots；
     * 未接线时为 undefined）。
     *
     * Only the intent crosses: main resolves the session's cwd, and the daemon
     * judges the path against the tier in force, stores it and answers with a
     * `sandbox_roots` frame (rant 2026-10-09T09:43:39, GUI half).
     */
    setSandboxRoots?(p: {
      sessionId: string;
      op: "add" | "remove" | "list";
      path?: string;
    }): Promise<unknown>;
    /**
     * Read one session's input history (preload.listInputHistory；未接线时为
     * undefined）。The daemon owns the list — it files every accepted prompt per
     * session — so this is a reading of the session, never of this client
     * (issue #2349, part 2/2).
     */
    listInputHistory?(p: { sessionId: string }): Promise<{ entries?: unknown[]; hasMore?: boolean }>;
    /**
     * List one directory level (preload.listFiles；未接线时为 undefined）。
     *
     * The daemon owns the reading — `list_files` answers directories first, sorted by
     * name, dotfiles included, with a `truncated` flag and a readable error — so the
     * inspector's trees ask rather than walking anything themselves (issue #3026).
     */
    listFiles?(p: { path: string; origin?: string | null }): Promise<{
      entries?: unknown[];
      truncated?: boolean;
      error?: string | null;
      errorCode?: string | null;
    }>;
    /**
     * Read one file's text (preload.readFile；未接线时为 undefined）。
     *
     * The daemon answers `read_file`'s frame — content, a `binary` flag, `truncated` and
     * `total_lines` — so the editor shows what the tool would have returned rather than
     * a second reading of the same file (issue #3068).
     */
    readFile?(p: {
      path: string;
      startLine?: number;
      lineLimit?: number;
      origin?: string | null;
    }): Promise<{
      content?: string;
      binary?: boolean;
      truncated?: boolean;
      totalLines?: number | null;
      size?: number | null;
      error?: string | null;
      errorCode?: string | null;
    }>;
    /**
     * Ask whether the file under the panel moved on disk (preload.statFile；未接线时
     * 为 undefined）。mtime and size only — a probe runs on every focus, and reading the
     * whole file to answer a yes/no question would cost the file each time.
     */
    statFile?(p: { path: string; origin?: string | null }): Promise<{
      exists?: boolean;
      mtime?: number | null;
      size?: number | null;
    }>;
    /**
     * Write the editor's buffer back to its file (preload.writeFile；未接线时为
     * undefined）。The main process resolves the session's cwd and the daemon judges the
     * target against that session's policy, so no root travels from here.
     */
    writeFile?(p: {
      path: string;
      content: string;
      sessionId: string;
      cwd?: string;
      /** Absent or `null` = this machine; `remote|<sid>` = the machine behind `<sid>`. */
      origin?: string | null;
    }): Promise<{ mtime?: number | null; size?: number | null }>;
    /**
     * The two roots the inspector's trees hang from (preload.sessionRoots；未接线时为
     * undefined）。Only the main process can answer: it holds the open-session ledger,
     * the global session index and the daemon's own `resolve_session_cwd`.
     */
    sessionRoots?(p: {
      sessionId: string;
    }): Promise<{
      agentRoot?: string | null;
      sessionRoot?: string | null;
      /** `remote|<sid>` when the roots are another machine's; absent = this one. */
      origin?: string | null;
    }>;
  };
  transcript: TranscriptStore;
  t?: TranslateFn;
}

export interface DaemonBridge {
  /* ── 会话终端（docs/20261225-终端.html §03）────────────────────────────── */
  /** 这个会话的终端，没有通道或 daemon 拒绝时答 `null`。 */
  terminalList(sid: string | null): Promise<TerminalInfo[] | null>;
  terminalOpen(
    sid: string,
    p: { cols: number; rows: number; shell?: string; cwd?: string },
  ): Promise<TerminalInfo | null>;
  terminalAttach(sid: string, id: string): Promise<TerminalAttachReply | null>;
  terminalRename(sid: string, id: string, title: string): Promise<boolean>;
  terminalClose(sid: string, id: string): Promise<boolean>;
  /** 键击与尺寸：没有应答，发不出去就是发不出去。 */
  terminalInput(sid: string, id: string, data: string): Promise<void>;
  terminalResize(sid: string, id: string, cols: number, rows: number): Promise<void>;
  /** 订阅四帧；返回值退订。 */
  onTerminal(cb: (evt: TerminalEvent) => void): () => void;
  /** 宿主 2026-12-16：设置 → 机器。 */
  listMachines?: () => Promise<unknown>;
  /** 群一页的六条通道（宿主 2027-01-02）。 */
  listGroupCandidates?: () => Promise<unknown>;
  createGroup?: (p: unknown) => Promise<unknown>;
  listGroups?: () => Promise<unknown>;
  listGroupMessages?: (p: unknown) => Promise<unknown>;
  sendGroupMessage?: (p: unknown) => Promise<unknown>;
  groupEdit?: (p: unknown) => Promise<unknown>;
  groupDelete?: (p: unknown) => Promise<unknown>;
  /**
   * Machine id → the name the account gave it (host, 2026-12-16): the sidebar shows a
   * remote conversation's machine by name when it has one. An absent channel or a failed
   * read answers `{}`, so the label falls back to the id's first 8 characters.
   */
  machineNames(): Promise<Record<string, string>>;
  renameMachine?: (p: { machineId: string; name: string }) => Promise<unknown>;
  deleteMachine?: (p: { machineId: string }) => Promise<unknown>;
  /** App 级状态（sessions/连接/openSessions/每会话锁） */
  store: SnapshotStore<DaemonAppState>;
  /** 取消订阅（组件卸载/断连清理时调用） */
  dispose(): void;
  /** 供接线层手动投递（测试/重放用） */
  handleFrame(frame: DaemonEventFrame): void;
  /** 把 window.emrg.init() 返回值融合进 store（对齐 vanilla boot 语义） */
  applyInit(result: InitResult): void;
  /**
   * Answer the daemon's open approval question, or do nothing when it is not
   * asking one.
   *
   * Clearing the store entry **first** is deliberate: a question that has been
   * answered must disappear even if the send itself fails, because a prompt that
   * stays on screen is one the host will answer twice — and the daemon's channel
   * takes the first answer only.
   */
  respondApproval(approved: boolean): Promise<boolean>;
  /**
   * Ask the daemon to set this session's sandbox tier (rant 2026-09-30T09:30:16,
   * GUI half). The store is updated by the `sandbox_set` frame that comes back, not
   * by this call — see the implementation.
   */
  setSandbox(sid: string | null, mode: string): Promise<boolean>;
  /**
   * Switch this conversation's model, or hand it back to the global one with an
   * empty name (host request, 2026-12-14, GUI half).
   *
   * The store is updated by the `session_model_set` frame that comes back, not by
   * this call — same rule as `setSandbox`, and the reason is the same: a client
   * that moved its own copy first would be right about itself and wrong whenever
   * the daemon refused.
   */
  setSessionModel(sid: string | null, model: string): Promise<boolean>;
  /**
   * Set this conversation's MCP server selection, or hand it back to the global
   * configuration with `null` (host request, 2026-12-15). The store is updated by
   * the `session_mcp_set` frame that comes back, not by this call.
   */
  setSessionMcp(sid: string | null, servers: string[] | null): Promise<boolean>;
  /** This machine's MCP configuration and every server's state; `null` = unreadable. */
  getMcp(): Promise<McpStatus | null>;
  /** Edit the default-enabled switches and answer with the daemon's new reading. */
  setMcp(patch: { enabled?: boolean; servers?: Record<string, boolean> }): Promise<McpStatus | null>;
  /**
   * Ask the daemon which models exist and which one this conversation is on.
   *
   * Nothing is cached here: the model table comes from configuration and
   * configuration hot-reloads, so a picker holding a list it read once would offer
   * a model that no longer exists. `null` means the question could not be asked —
   * no session, a build whose preload predates this API, or a daemon that refused —
   * and the picker says so rather than showing an empty list as though there were
   * nothing to choose.
   */
  listSessionModels(sid: string | null): Promise<{
    models: { name: string; context_window?: number }[];
    current: string;
    inheritsGlobal: boolean;
  } | null>;
  /** 会话的额外可写根：add / remove / list（daemon 裁定并回帧，客户端不自己记） */
  setSandboxRoots(sid: string | null, op: "add" | "remove" | "list", path?: string): Promise<boolean>;
  /**
   * Close one open session, keeping its data on disk.
   *
   * Answers false when there is nothing to ask with (no session, or a build whose
   * preload predates this API) and when the main process refuses — the caller must
   * not clear the window on a close that did not happen, because that would drop
   * content the session still owns.
   */
  closeSession(sid: string | null): Promise<boolean>;
  /**
   * Hand the main process a new order for the open-session list (issue #3022).
   *
   * Nothing is reordered here: main owns the order, persists it and broadcasts the list
   * back. Answers false when the channel is missing (a build whose preload predates it) or
   * the main process refused, so the caller knows the drag reached nowhere instead of
   * assuming it did.
   */
  reorderOpenSessions(sids: string[]): Promise<boolean>;
  /**
   * Tell the bridge which session the band is showing (issue #3072).
   *
   * The spend reading answers two questions at once — this conversation's last 24 hours
   * and the machine's — so the poll has to name a session, and the shell is the only
   * layer that knows which one is on screen. Switching clears the session side before
   * the new request goes out, and asks again immediately: the figures of the session
   * that was open must not stand under the new one's name.
   */
  setUsageSession(sid: string | null): void;
  /**
   * Read one session's input history from the daemon, and store it (issue #2349,
   * part 2/2).
   *
   * Returns false when there is nothing to ask with — no session, or a build whose
   * preload predates this API — rather than leaving the session looking like it has
   * an empty history. A *read failure* also answers false and stores nothing: an
   * arrow key that silently recalls nothing and a list that could not be fetched
   * look identical from the keyboard, so the absence of a key is the honest state.
   */
  listInputHistory(sid: string | null): Promise<boolean>;
  /**
   * Add a prompt this client just sent to that session's recall list, so ↑ finds it
   * immediately (issue #2349, part 2/2).
   *
   * The store is still the daemon's reading, and this does not change that: it
   * mirrors the daemon's own write — the prompt it just accepted, deduplicated
   * against the previous entry by the rule the daemon applies (`session.py`'s
   * consecutive-duplicate collapse) — and the next session switch re-reads the
   * authoritative file and replaces the whole list. Without it the recall is useless
   * in the one shape the host uses most: type five prompts, press ↑, and find the
   * list frozen where the session was opened.
   *
   * Two cases do nothing at all:
   *
   * - **The list has not been read** (absent key). Inventing a one-entry list there
   *   would claim a history this client has never seen, and the recall would then
   *   behave differently from the same session after a restart.
   * - **It duplicates the newest entry**, because that entry is what the daemon's
   *   file already holds.
   */
  notePromptSubmitted(sid: string | null, text: string): void;
  /**
   * List one directory level for the inspector's trees (issue #3026).
   *
   * Answers `null` — not an empty listing — when this build has no channel for it, so
   * the tree can say "this build cannot list directories" instead of drawing an empty
   * directory it never read. A *read* failure still throws: the daemon's message is the
   * reason the host needs ("path not found: …"), and swallowing it would turn a real
   * answer into the same blank as the unsupported case.
   */
  listDir(
    path: string,
    origin?: string | null,
  ): Promise<{ entries: TreeEntry[]; truncated: boolean } | null>;
  /**
   * Read one file for the right-hand editor (issue #3068).
   *
   * `null` when this build has no channel for it, the same answer `listDir` gives and for
   * the same reason: the panel shows "could not read this file" rather than an empty
   * file it never read. A platform that cannot show a binary's bytes is reported through
   * `binary`, which is the daemon's own judgement, not the client's.
   */
  /**
   * Which machine's file this path names (host, 2026-12-19).
   *
   * Absent or `null` = this machine. `remote|<sid>` = the machine behind connection
   * `<sid>`, and that connection must be up: a disconnected one throws rather than
   * falling back to this machine's file of the same path.
   */
  readFileBytes(
    path: string,
    origin?: string | null,
  ): Promise<{ bytes: Uint8Array; size: number | null } | null>;
  convertOffice(
    path: string,
    origin?: string | null,
  ): Promise<{ bytes: Uint8Array; size: number | null } | null>;
  readFile(path: string, window?: { startLine?: number; lineLimit?: number }, origin?: string | null): Promise<{
    content: string;
    binary: boolean;
    truncated: boolean;
    totalLines: number | null;
    size: number | null;
  } | null>;
  /**
   * Whether the file moved on disk since the panel read it.
   *
   * Three answers, not two: `exists: false` is the file being deleted under the panel,
   * which the editor reports as its own sentence rather than as "cannot tell". `null`
   * means this build has no channel for the probe at all.
   */
  statFile(
    path: string,
    origin?: string | null,
  ): Promise<{ exists: boolean; mtime: number | null; size: number | null } | null>;
  /**
   * Save one file's text, judged by the daemon against the session's own policy.
   *
   * Answers with the file's new mtime and size so the panel can record what it wrote: a
   * save whose stamp the panel forgets comes straight back as somebody else's external
   * change. `null` = this build has no channel; a refusal **throws**, because a save
   * that quietly did nothing is the one outcome an editor must never have.
   */
  saveFile(
    path: string,
    content: string,
    sid: string,
    origin?: string | null,
  ): Promise<{ mtime: number | null; size: number | null } | null>;
  /**
   * The two roots the inspector's trees hang from, for one session.
   *
   * `null` means nothing was measured — no session, or a build whose preload predates
   * this API. Both roots are `null` together when the main process cannot resolve the
   * session's working directory either; the trees then ask for a session rather than
   * rooting at a guess.
   */
  sessionRoots(sid: string | null): Promise<{
    agentRoot: string | null;
    sessionRoot: string | null;
    /** The machine those roots live on: `null` here, `remote|<sid>` on another one. */
    origin: string | null;
  } | null>;
}

export function createDaemonBridge(deps: DaemonBridgeDeps): DaemonBridge {
  const { onEvent, emrg, transcript, t } = deps;
  const tt: TranslateFn = t ?? ((key: string): string => key);
  const store = createDaemonAppStore();

  // 排队归 daemon：收件箱文件是队列唯一的一份状态，客户端不再留一张待重发表。
  // 以前这里有一张 `queuedSends`（sid → 待重发的条目），靠旧的 `queued_requeue` 帧
  // 自己重发；那套随旧帧名一起删掉了。现在本端只认 `inbox` 帧画出来的那一条队列。

  function sidBusy(sid: string | null, busy: boolean): void {
    const k = KEY(sid);
    store.update((s) => ({ ...s, busyBySid: { ...s.busyBySid, [k]: busy } }));
  }

  /** 清除该会话的 turn 计时（turn_end/done/cancelled/disconnected 幂等调用）。 */
  function clearTurnTimer(sid: string | null): void {
    const k = KEY(sid);
    const { [k]: _drop, ...rest } = store.get().turnStartBySid;
    if (_drop !== undefined || store.get().busyBySid[k]) {
      store.update((s) => ({
        ...s,
        busyBySid: { ...s.busyBySid, [k]: false },
        turnStartBySid: rest,
      }));
    }
  }
  /**
   * Per-session request id **this connection** has in flight (the requeue path).
   *
   * Connection-local on purpose, and not part of `DaemonAppState` (rant 2026-09-29T15:52:49
   * requirement 3). It answers "when does this connection's stream end", which the lock
   * needs; it does not answer "whose message is this", which no client may decide. The
   * table used to live in the store, where the renderer read it to tag a message as
   * "from another client" — a per-client view of a session, when the daemon is the only
   * state source and a client is only a renderer. Nothing renders it now.
   */
  const inflightRidBySid = new Map<string, string | null>();

  /**
   * The bound on the question on screen: the timer and the request it belongs to.
   *
   * Issue #1757. `pendingApproval` used to be cleared only by a frame, so the
   * dialog outlived the question whenever the frame did not arrive — a dropped
   * connection, a daemon that died mid-question, a resolution whose write was
   * interrupted. The TUI's own bound is its half of the same rule
   * (`approval_question_is_still_live`, `emrg/client/app.py`); this is the
   * renderer's, and it is deliberately the *last* thing to close the dialog: a
   * frame that arrives first clears it and cancels the timer.
   *
   * The instant is the daemon's, never this client's — the value rides the
   * request frame (`timeout_seconds`). A frame that declares none arms nothing,
   * because a client that cannot measure the bound must not invent one: guessing
   * would either close a live question early or claim a deadline the daemon
   * never set.
   */
  let approvalBound: { requestId: string; handle: ReturnType<typeof setTimeout> } | null = null;

  function clearApprovalBound(): void {
    if (approvalBound) {
      clearTimeout(approvalBound.handle);
      approvalBound = null;
    }
  }

  function armApprovalBound(requestId: string, timeoutSeconds: unknown): void {
    clearApprovalBound();
    const seconds =
      typeof timeoutSeconds === "number" && Number.isFinite(timeoutSeconds) && timeoutSeconds > 0
        ? timeoutSeconds
        : null;
    if (seconds === null) return;
    approvalBound = {
      requestId,
      handle: setTimeout(() => {
        approvalBound = null;
        // Only the question this timer was armed for: a later question has its
        // own timer, and an earlier one must not dismiss it.
        const current = store.get().pendingApproval;
        if (current && current.requestId === requestId) {
          store.update((s) => ({ ...s, pendingApproval: null }));
        }
      }, seconds * 1000),
    };
  }

  function setInflightRid(sid: string | null, rid: string | null): void {
    inflightRidBySid.set(KEY(sid), rid);
  }
  function sidDisconnected(sid: string | null, v: boolean): void {
    const k = KEY(sid);
    store.update((s) => ({ ...s, disconnectedBySid: { ...s.disconnectedBySid, [k]: v } }));
  }

  /** done/cancelled 释放该事件所属会话的锁（vanilla：仅当 request 匹配或 timeout） */
  function releaseOwnStream(sid: string | null, requestId?: string | null, force = false): void {
    const rid = inflightRidBySid.get(KEY(sid)) ?? null;
    if (force || (requestId && (rid === requestId))) {
      sidBusy(sid, false);
      setInflightRid(sid, null);
    }
  }

  /**
   * 用 daemon 给出的整条队列重画本会话的收件箱与排队标记（issue #3204，现在是会话邮箱）。
   *
   * 队列是**目标状态**，不是增量：一个数组说完谁还在队列里、各自第几位、开头几个字，
   * 所以 `transcript.setInbox` 整份替换本会话的收件箱并照它重画每一行的标记。自己「把
   * 后面的位置减一」是同一个问题的第二个答案，两个答案里总有一个会先错。
   *
   * `undefined` 不等于空数组：不带 `queue` 的帧是「这一帧没说」，照空数组处理会抹掉屏幕上
   * 真实的排队标记。
   */
  function applyQueue(queue: QueuedItem[] | undefined, sid: string | null): void {
    if (!Array.isArray(queue)) return;
    transcript.setInbox(queue, sid);
  }

  /* ── 会话终端（docs/20261225-终端.html §03）────────────────────────────── */

  const terminalListeners = new Set<(evt: TerminalEvent) => void>();

  function emitTerminal(evt: TerminalEvent): void {
    for (const cb of terminalListeners) {
      try {
        cb(evt);
      } catch {
        // 一个听众抛错不是另一个的错。
      }
    }
  }

  /**
   * 一个要有应答的终端命令，或 `null`。
   *
   * `null` 有两种来源，面板对两者做同一件事（不当成发生了）：没有通道可问，或者
   * daemon 拒绝了——拒绝的帧带 `error`，main 的 `_resolvePending` 会把它变成 reject，
   * 两个形状在这里合流。
   */
  async function terminalCommand(
    sid: string | null,
    command: string,
    params?: Record<string, unknown>,
  ): Promise<Record<string, unknown> | null> {
    if (!sid || !emrg.terminal) return null;
    try {
      const answer = await emrg.terminal({ sessionId: sid, command, params });
      if (!answer || typeof answer !== "object") return null;
      const raw = answer as Record<string, unknown>;
      if (typeof raw.error === "string") return null;
      return raw;
    } catch {
      return null;
    }
  }

  /** 描述读成面板要的形状：没有 id 的就不是终端；缺的列数按 80×24。 */
  function terminalInfoOf(raw: unknown): TerminalInfo | null {
    if (!raw || typeof raw !== "object") return null;
    const r = raw as Record<string, unknown>;
    const id = typeof r.terminal_id === "string" ? r.terminal_id : "";
    if (!id) return null;
    return {
      terminal_id: id,
      title: typeof r.title === "string" && r.title ? r.title : id,
      cwd: typeof r.cwd === "string" ? r.cwd : undefined,
      shell: typeof r.shell === "string" ? r.shell : undefined,
      cols: typeof r.cols === "number" && r.cols > 0 ? r.cols : 80,
      rows: typeof r.rows === "number" && r.rows > 0 ? r.rows : 24,
      alive: r.alive !== false,
      exit_code: typeof r.exit_code === "number" ? r.exit_code : null,
    };
  }

  async function terminalList(sid: string | null): Promise<TerminalInfo[] | null> {
    const raw = await terminalCommand(sid, "terminal_list");
    if (!raw) return null;
    const list = Array.isArray(raw.terminals) ? raw.terminals : [];
    return list.map(terminalInfoOf).filter((x): x is TerminalInfo => x !== null);
  }

  async function terminalOpen(
    sid: string,
    p: { cols: number; rows: number; shell?: string; cwd?: string },
  ): Promise<TerminalInfo | null> {
    return terminalInfoOf(await terminalCommand(sid, "terminal_open", p));
  }

  async function terminalAttach(sid: string, id: string): Promise<TerminalAttachReply | null> {
    const raw = await terminalCommand(sid, "terminal_attach", { terminal_id: id });
    const info = terminalInfoOf(raw);
    if (!raw || !info) return null;
    return {
      terminal_id: info.terminal_id,
      title: info.title,
      cols: info.cols,
      rows: info.rows,
      alive: info.alive,
      exit_code: info.exit_code,
      replay: typeof raw.replay === "string" ? raw.replay : "",
    };
  }

  async function terminalRename(sid: string, id: string, title: string): Promise<boolean> {
    return (await terminalCommand(sid, "terminal_rename", { terminal_id: id, title })) !== null;
  }

  async function terminalClose(sid: string, id: string): Promise<boolean> {
    return (await terminalCommand(sid, "terminal_close", { terminal_id: id })) !== null;
  }

  /** 两个没有应答的命令：没通道、或连接断了，都是沉默——面板下次 attach 会知道。 */
  async function terminalFire(
    sid: string,
    command: string,
    params: Record<string, unknown>,
  ): Promise<void> {
    if (!sid || !emrg.terminalSend) return;
    try {
      await emrg.terminalSend({ sessionId: sid, command, params });
    } catch {
      // 断了的连接由下一次 attach 说明。
    }
  }

  async function terminalInput(sid: string, id: string, data: string): Promise<void> {
    return terminalFire(sid, "terminal_input", { terminal_id: id, data });
  }

  async function terminalResize(
    sid: string,
    id: string,
    cols: number,
    rows: number,
  ): Promise<void> {
    return terminalFire(sid, "terminal_resize", { terminal_id: id, cols, rows });
  }

  function onTerminal(cb: (evt: TerminalEvent) => void): () => void {
    terminalListeners.add(cb);
    return () => {
      terminalListeners.delete(cb);
    };
  }

  function handleFrame(frame: DaemonEventFrame): void {
    const { type, data } = frame;
    const sid = frame.sid ?? null;
    // 一帧还在来的帧就是「那个会话又回来了」。`disconnected` 只在隧道断掉那一刻说一次，
    // 断点续传、轮次继续、队列重报都不会再有人替它撤销——横幅于是挂到窗口关闭为止
    // （宿主 2026-12-31 的截图：resume 成功的同一分钟 banner 还在，当天 v0.4.77 那台机器
    // 记了 10 次）。除了 `disconnected` 自己，来谁的帧就撤谁的标记。
    if (sid && type !== "disconnected" && store.get().disconnectedBySid[KEY(sid)]) {
      sidDisconnected(sid, false);
    }
    switch (type) {
      case "terminal_output":
      case "terminal_exit":
      case "terminal_renamed":
      case "terminal_closed": {
        // 会话终端（docs/20261225-终端.html §03）：daemon 把四帧推给每个在看这个会话的
        // 连接，`data` 就是那一帧本身。不是当前标签的输出由面板丢掉——切回去会重新
        // attach，`terminal_attached` 回放漏掉的那段，所以丢得掉。
        const evt = data as unknown as TerminalEvent;
        emitTerminal({
          ...evt,
          type: type as TerminalEvent["type"],
          session_id: evt?.session_id ?? sid ?? undefined,
        });
        break;
      }
      case "command_result": {
        // 打开会话时 daemon 的轮状态快照（requirement 1：`resume_result` 的 `meta.turn`）。
        // `turn_start` 只在轮**开始的那一刻**广播，所以一个中途打开的会话永远收不到它 ——
        // 没有这一支，中途打开就只能从 00:00 起算（rant 2026-09-27T18:41:52 requirement 2）。
        // 快照说「没有轮在跑」时也要**清**：上一条连接留下的时刻不能假装这一轮还在跑，
        // 这正是 TUI 那一半已经做过的事（`emrg/client/app.py`，stage「requirement 3 TUI half」）。
        const resume = data as ResumeResultData;
        if (resume?.type !== "resume_result") break;
        const k = KEY(resume.session_id ?? sid);
        const startedMs = resumeTurnInstantMs(resume.meta);
        const { [k]: _drop, ...rest } = store.get().turnStartBySid;
        // The tier the session already carries (rant 2026-09-30T09:30:16, GUI half):
        // `sandbox_set` is broadcast and never replayed, so this snapshot is the only
        // way a session opened *after* the change can show it.
        const storedTier = resumeSandboxMode(resume.meta);
        // And the model this conversation chose (host request, 2026-12-14, GUI
        // half), for the same reason: `session_model_set` is a broadcast and is
        // never replayed, so a session opened after the switch — by the TUI, by
        // another GUI, or by this one before a restart — has no other way to learn
        // it. `undefined` (a daemon older than the field) leaves the store alone.
        const storedModel = resumeSessionModel(resume.meta);
        // And the MCP server selection (host request, 2026-12-15), for the same
        // reason: `session_mcp_set` is a broadcast and is never replayed.
        const storedMcp = resumeSessionMcp(resume.meta);
        // The roots ride the same snapshot and for the same reason (rant
        // 2026-10-09T09:43:39, GUI half): the `sandbox_roots` frame is a broadcast
        // that is never replayed, so a session opened *after* a root was added —
        // by the TUI, by another GUI, or by this one before a restart — has no
        // other way to learn the list.
        const storedRoots = resumeSandboxRoots(resume.meta);
        // And the same surface typed, so a session opened later shows the
        // manifest's entries with their provenance rather than only the roots
        // someone typed (issue #2492).
        const storedGrants = resumeSandboxGrants(resume.meta);
        // 打开会话时收件箱里还躺着的那些信（design §03：`inbox` 帧只在文件变了时广播，
        // 打开时那一帧早就过去了）。照它重画排队标记；带着空数组来的也一样 —— 那是
        // 「确实没有排队」，不是「没说」。
        const storedQueue = resume.meta?.queue;
        if (Array.isArray(storedQueue)) applyQueue(storedQueue, resume.session_id ?? sid);
        store.update((s) => ({
          ...s,
          turnStartBySid: startedMs === null ? rest : { ...s.turnStartBySid, [k]: startedMs },
          busyBySid: { ...s.busyBySid, [k]: startedMs !== null },
          ...(storedTier === null
            ? {}
            : { sandboxBySid: { ...s.sandboxBySid, [k]: storedTier } }),
          ...(storedModel === undefined
            ? {}
            : { modelBySid: { ...s.modelBySid, [k]: storedModel } }),
          ...(storedMcp === undefined
            ? {}
            : { mcpBySid: { ...s.mcpBySid, [k]: storedMcp } }),
          ...(storedRoots === null
            ? {}
            : { sandboxRootsBySid: { ...s.sandboxRootsBySid, [k]: storedRoots } }),
          ...(storedGrants === null
            ? {}
            : { sandboxGrantsBySid: { ...s.sandboxGrantsBySid, [k]: storedGrants } }),
        }));
        break;
      }
      case "rewind_result": {
        // A rewind — this client's own, or another client's on the same session
        // (#2351). The daemon rewrote `history.jsonl`, so every row this transcript
        // holds about that session describes a history that no longer exists: drop
        // them and let Shell replay the file. Acting on the *frame* rather than on
        // the click is what makes a second client and a reconnecting one agree with
        // the one that did the rewind.
        const rw = data as { session_id?: string; ok?: boolean };
        const rwSid = rw?.session_id ?? sid;
        if (!rwSid || rw?.ok !== true) break;
        transcript.clear(rwSid);
        store.update((s) => ({
          ...s,
          rewoundBySid: {
            ...s.rewoundBySid,
            [rwSid]: (s.rewoundBySid[rwSid] ?? 0) + 1,
          },
        }));
        break;
      }
      case "session_model_set": {
        // One conversation's model, from whichever path carried it: this client's
        // own reply to a switch, or another connection's broadcast of one made in
        // the TUI or by the `session_model` tool (host request, 2026-12-14, GUI
        // half). A refusal is this same type carrying `error` and no `model` key,
        // so it is not read as a choice — and the store keeps whatever the daemon
        // last said rather than being cleared by a switch that did not happen.
        const d = data as {
          session_id?: string; model?: unknown; inherits_global?: unknown; error?: unknown;
        };
        if (!("model" in d) || d.error) break;
        const k = KEY(d.session_id ?? sid);
        // `inherits_global` is the daemon's own word on whether a choice exists;
        // the empty `model` that accompanies it is the same fact spelled as a name.
        // Reading the flag first means a model whose name happens to equal the
        // global one is still shown as a choice, which is what the host made.
        const inherits = d.inherits_global === true || d.model === "";
        store.update((s) => ({
          ...s,
          modelBySid: {
            ...s.modelBySid,
            [k]: inherits ? null : (d.model as string),
          },
        }));
        break;
      }
      case "session_mcp_set": {
        // One conversation's MCP server selection (host request, 2026-12-15): this
        // client's own reply to a switch, or another connection's broadcast of one
        // made in the TUI or by another window. A refusal is this same type
        // carrying `error`, so it is not read as a selection.
        const d = data as { session_id?: string; servers?: unknown; error?: unknown };
        if (d.error || !("servers" in d)) break;
        const k = KEY(d.session_id ?? sid);
        const servers = Array.isArray(d.servers)
          ? d.servers.filter((x): x is string => typeof x === "string")
          : null;
        store.update((s) => ({
          ...s,
          mcpBySid: { ...s.mcpBySid, [k]: servers },
        }));
        break;
      }
      case "sandbox_set": {
        // The session's tier, from whichever of the two frames carried it: the
        // requester's own reply and every other connection's broadcast are the same
        // payload (rant 2026-09-30T09:30:16, GUI half). A refusal is this same type
        // carrying `error` and no usable `mode`, so it is not read as a tier.
        const d = data as { session_id?: string; mode?: unknown; error?: unknown };
        if (typeof d.mode !== "string" || !d.mode) break;
        const k = KEY(d.session_id ?? sid);
        store.update((s) => ({
          ...s,
          sandboxBySid: { ...s.sandboxBySid, [k]: d.mode as string },
        }));
        break;
      }
      case "sandbox_roots": {
        // The session's extra writable roots, from whichever path carried them:
        // the requester's own reply for an add / remove / list, or another
        // connection's broadcast of a write (rant 2026-10-09T09:43:39, GUI half).
        // A refusal is this same type carrying `error`, so it is read as the
        // daemon's answer about the *path* — the list beside it is still the
        // state the session carries, which is why `roots` is read first and
        // unconditionally.
        const d = data as {
          session_id?: string; op?: unknown; roots?: unknown; grants?: unknown;
          error?: unknown; notice?: unknown;
        };
        const k = KEY(d.session_id ?? sid);
        const roots = Array.isArray(d.roots)
          ? d.roots.filter((r): r is string => typeof r === "string")
          : null;
        const grants = readSandboxGrants(d.grants);
        const error = typeof d.error === "string" && d.error ? d.error : "";
        const notice = typeof d.notice === "string" && d.notice ? d.notice : "";
        const op = typeof d.op === "string" ? d.op : "";
        const said: SandboxRootsNotice | null = error
          ? { kind: "error", text: error, op }
          : notice
            ? { kind: "notice", text: notice, op }
            : op && op !== "list"
              ? { kind: "ok", text: "", op }
              : null;
        store.update((s) => {
          // The notice is the daemon's *latest* word, so a frame that carries none
          // clears the one before it: `op=list` is a fresh read of the list, and a
          // refusal shown against a path the host has since fixed would be a claim
          // about a state the daemon has just contradicted. The words themselves do
          // not vanish — a refusal also lands in the transcript (below).
          const notices = { ...s.sandboxRootsNoticeBySid };
          if (said === null) delete notices[k];
          else notices[k] = said;
          return {
            ...s,
            ...(roots === null ? {} : { sandboxRootsBySid: { ...s.sandboxRootsBySid, [k]: roots } }),
            ...(grants === null
              ? {}
              : { sandboxGrantsBySid: { ...s.sandboxGrantsBySid, [k]: grants } }),
            sandboxRootsNoticeBySid: notices,
          };
        });
        // `op=list` answers only the connection that asked, so the TUI half shows
        // the listing in its chat. The GUI's surface is the dialog, which reads
        // the store — a system message for a read would put a line in the
        // transcript every time the dialog opens. A *write* (or its refusal) is
        // worth a line: another client's change would otherwise be invisible to a
        // GUI user who is not looking at the dialog.
        if (op && op !== "list") {
          const text = error || notice || (roots?.length ? roots[roots.length - 1] : "");
          if (text) transcript.addSystemMessage(text, d.session_id ?? sid ?? null);
        }
        break;
      }
      case "turn_start": {
        // Rant 2026-09-02T10:36:26：daemon 权威 turn 开始（含后台演化/其他客户端
        // turn）——记 start 时刻并置 busy；计时基准与 TUI 同一来源。
        //
        // 花费不是这里的事（rant 2026-11-19T09:31:00）：那是最近 24 小时的窗口，
        // 换会话、关窗口、重启 GUI 都不该动它，所以它不由「新一轮」清零。
        // 轮数也不再记（issue #3039）：状态带已去掉那一格，本端留一份没人读的
        // 「第几轮」就是第二份答案。
        const startedAt = (data as { started_at?: number }).started_at;
        const k = KEY(sid);
        if (typeof startedAt === "number" && startedAt > 0) {
          store.update((s) => ({
            ...s,
            busyBySid: { ...s.busyBySid, [k]: true },
            turnStartBySid: { ...s.turnStartBySid, [k]: startedAt * 1000 },
          }));
        }
        break;
      }
      case "turn_progress": {
        // daemon 在每一轮开头广播这一帧。状态带不再读它的轮数（issue #3039）：那一格
        // 已从行里去掉，本端不再保留「每个会话在第几轮」——留一份没人读的状态就是第二
        // 份答案。这一帧仍然有用，用的正是它原本就在做的那件事：花费的重读。
        //
        // 花费由 daemon 记账（rant 2026-11-19T09:31:00），每一帧到达时重读一次。
        void refreshUsageWindow();
        break;
      }
      case "turn_end": {
        // daemon 权威 turn 结束——清 busy + 计时（与 done/cancelled 幂等）。
        const k = KEY(sid);
        const { [k]: _drop, ...rest } = store.get().turnStartBySid;
        store.update((s) => ({
          ...s,
          busyBySid: { ...s.busyBySid, [k]: false },
          turnStartBySid: rest,
        }));
        break;
      }
      case "user_message": {
        // 新消息落盘的回执：这一行是客户端乐观画出来的，时刻只有 daemon 知道
        // （`daemon.py` 的 `user_message` 帧带 `request_id` + `timestamp`）。
        // 中间层此前把它当无人认领的帧丢掉，于是用户行的时钟永远空着 ——
        // 现在按帧点名的那一行补上。
        //
        // 宿主 2026-12-16：远程会话里从另一个 GUI 发消息，只有发起的那个 GUI 画了用户行，
        // 这边只看到 assistant 的流 —— 因为这一端没有那一行的乐观副本。daemon 现在把
        // 正文（`content`，有图时还有 `images`）一起广播，认不到 rid 的行就补成一行。
        // 一封信从收件箱被投递进当前回合（或新消息落盘）也是这一帧 —— 它到了，就说明
        // 那一行不再是排队中的消息：标记随事实自己清掉（issue #3204 要求 1）。
        const rid = (data as UserMessageData).request_id;
        const ts = (data as UserMessageData).timestamp;
        const body = data as unknown as { content?: unknown; images?: unknown };
        const stamped = rid ? transcript.stampUserMessage(rid, ts, sid) : false;
        if (!stamped && rid && typeof body.content === "string" && body.content !== "") {
          transcript.addUserMessage(body.content, sid, {
            requestId: rid,
            timestamp: typeof ts === "string" ? ts : undefined,
            images: Array.isArray(body.images) ? (body.images as never) : undefined,
          });
        }
        if (rid) transcript.setQueuedPosition(rid, null, sid);
        localizeLiveUserImages(sid, rid);
        break;
      }
      case "message_delta":
        transcript.handleDelta(data.chunks || [data], sid);
        break;
      case "done":
        transcript.handleDone(data as DoneData, sid);
        releaseOwnStream(sid, (data as DoneData).request_id, Boolean((data as DoneData).timeout));
        clearTurnTimer(sid);
        localizeLiveImages(sid, (data as DoneData).request_id);
        break;
      case "tool_started":
        transcript.handleToolStart(data as ToolStartData, sid);
        break;
      case "tool_finished":
        transcript.handleToolEnd(data as ToolEndData, sid);
        break;
      case "cancelled":
        // 结束这一轮的唯一陈述（rant 2026-09-20T12:50:13）。daemon 的 cancelled 是
        // **会话级回执**，广播给订阅该会话的每个客户端，所以问的一方与旁观的一方拿到的
        // 是同一条——曾经这条语句在 Composer.stop() 里本地生成（清 typing + 打一行 +
        // 置 busy=false），于是「按 Esc 的一端点停止、真正跑着这轮的另一端服务端毫无反应」
        // 而两边都显示已中断。本地那套已删除，保留这里一处。
        transcript.clearTyping(sid);
        transcript.addSystemMessage(tt("chat.interrupted"), sid);
        releaseOwnStream(sid, null, true);
        clearTurnTimer(sid);
        localizeLiveImages(sid);
        break;
      case "inbox": {
        // 会话邮箱的整条队列（design §03）：收件箱文件一变，daemon 就把**整条**队列广播
        // 给订阅该会话的每个连接。它不是增量，是目标状态 —— 整份替换这一会话的收件箱
        // 并照它重画每一行的排队标记（`transcript.setInbox`），自己加减位置是同一个问题
        // 的第二个答案。
        const inbox = data as InboxData;
        applyQueue(inbox.queue, sid);
        // 有信没投递就没了（回合被停、会话被清空/删除）：队列本身已经不含那几封了，标记
        // 随它一起清掉；剩下要说的是**走了几条**（issue #3204 要求 6）。
        if (typeof inbox.dropped === "number" && inbox.dropped > 0) {
          transcript.clearQueuedMarkers(sid);
          transcript.addSystemMessage(tt("app.queuedDropped", { n: inbox.dropped }), sid);
        }
        break;
      }
      case "inbox_withdrawn": {
        // `withdraw_message` 命令的回执。撤回本身已经在 daemon 那边广播成 `inbox` 帧进了
        // 每个订阅者；这一帧是发给发起方的应答（`sendCommandAndWait` 认领，带 error 时
        // 也是一句拒绝）。它自己带的整条队列照画一遍 —— 幂等，且让这一帧自给自足。
        const iw = data as InboxWithdrawnData;
        if (Array.isArray(iw.queue)) applyQueue(iw.queue, iw.session_id ?? sid);
        break;
      }
      case "compact_result": {
        // 压缩的结果（宿主 2026-12-18，GUI half）。daemon 在自动压缩与显式 `/compact`
        // 之后都广播这一帧，TUI 的同一分支在 `emrg/client/app.py:2075`：自动压缩的
        // 进度通知（`auto` 且一条也没压）不显示，其余落一行系统提示。成功那句与回放
        // 共用 `app.compacted`（#2351）；失败和「没有可压缩的消息」各用自己的键，
        // 不把没压过的说成压过。失败帧由中间层按原名转来（不是通用 error 事件），
        // 所以这里也接 `error`。
        const cd = data as {
          session_id?: string;
          messages_compacted?: number;
          error?: string;
          auto?: boolean;
        };
        const compacted = cd.messages_compacted ?? 1;
        if (cd.auto && compacted === 0) break;
        const target = cd.session_id ?? sid ?? null;
        if (cd.error) {
          transcript.addSystemMessage(
            tt("app.compactFailed", { msg: String(cd.error).replace(/^Compact failed:\s*/i, "") }),
            target,
          );
        } else if (compacted === 0) {
          transcript.addSystemMessage(tt("app.nothingToCompact"), target);
        } else {
          transcript.addSystemMessage(tt("app.compacted"), target);
        }
        break;
      }
      case "error": {
        // A failed turn is announced as a bare `{error}` frame (`daemon.py`), which is
        // the same shape every command refusal uses — the sentence rides `error`, not
        // `message`. Reading only `message` rendered this template with nothing in it,
        // so a refused turn showed an empty error line in the GUI while the TUI showed
        // the reason (rant 2026-11-02T18:47:04). A frame that does carry `message`
        // still wins, because that is the shape the type-specific events use.
        const failure = data as { message?: unknown; error?: unknown };
        const reason =
          typeof failure.message === "string" && failure.message
            ? failure.message
            : typeof failure.error === "string"
              ? failure.error
              : "";
        transcript.addSystemMessage(tt("app.error", { msg: reason }), sid);
        releaseOwnStream(sid, null, true);
        break;
      }
      case "pong": {
        const pong = data as PongData;
        store.update((s) => ({
          ...s,
          serverId: pong.identity?.instance_id || s.serverId,
          model: pong.model || s.model,
          // A pong that carries no boolean says nothing about the capability, so the
          // last reported value stands rather than being reset to unknown.
          vision: typeof pong.vision === "boolean" ? pong.vision : s.vision,
          evolutionCount: pong.evolution_count ?? s.evolutionCount,
        }));
        break;
      }
      case "config_applied": {
        // daemon 热重载广播（issue #1374/#1380/#1387）：改 `[llm] vision` 或 model
        // 后，客户端只会从 pong / model_set 学到新值，而重载既不是两者之一 —— 这个
        // 帧就是为"客户端展示的字段动了"而发的。与 pong 同语义：非布尔不动。
        const ca = data as ConfigAppliedData;
        store.update((s) => ({
          ...s,
          model: ca.model || s.model,
          vision: typeof ca.vision === "boolean" ? ca.vision : s.vision,
        }));
        break;
      }
      case "status": {
        const st = data as StatusData;
        store.update((s) => ({
          ...s,
          connected: st.connected ?? s.connected,
          authFailed: st.auth_failed ?? s.authFailed,
          reconnecting: st.reconnecting ?? s.reconnecting,
          installing: st.installing ?? s.installing,
          serverId: st.server_id || s.serverId,
          model: st.model || s.model,
          vision: typeof st.vision === "boolean" ? st.vision : s.vision,
          currentVersion: st.current_version || s.currentVersion,
        }));
        break;
      }
      case "sessions": {
        const sd = data as SessionsData;
        store.update((s) => ({ ...s, sessions: sd.sessions || [] }));
        break;
      }
      case "open_sessions": {
        const os = data as { openSessions?: OpenSessionEntry[]; activeSid?: string | null };
        // 宿主 2026-12-18：侧栏行互相覆盖时，这一帧是 renderer 唯一的整表替换点。条数或
        // sid 序列一变就留一行，日志里即可看出是不是这里把远程行抹掉的。
        const nextSids = (os.openSessions || []).map((e) => e.sid).join(",");
        if (nextSids !== lastOpenSids) {
          lastOpenSids = nextSids;
          logLine(
            "info",
            `[renderer:open_sessions] count=${(os.openSessions || []).length} sids=${nextSids} active=${os.activeSid ?? ""}`,
          );
        }
        store.update((s) => ({
          ...s,
          openSessions: os.openSessions || [],
          // The broadcast carries the backend's current session beside the list; take
          // it only when the payload actually carries the key, and keep `null`
          // distinct from "no such field" (see `reportedSid`).
          ...("activeSid" in os ? { reportedSid: os.activeSid ?? null } : {}),
        }));
        break;
      }
      case "disconnected": {
        sidBusy(sid, false);
        setInflightRid(sid, null);
        sidDisconnected(sid, true);
        clearTurnTimer(sid);
        // 流断了就没有下一条了：打字指示与还在跑的工具卡都在等一个不会来的收尾帧
        // （`done` / `tool_end`），不在这里停下它们，屏幕会一直说「正在跑」——
        // 而这一帧正是「那边不再跑了」的唯一陈述（issue #3492）。
        transcript.clearTyping(sid);
        transcript.interruptRunningTools(sid);
        // 队列留在 daemon 那边（收件箱文件），断连时这里不清标记：它们说的是那边的事实，
        // 重连时 `resume_result.meta.queue` 会把整条队列再报一遍。
        if (!sid) {
          store.update((s) => ({ ...s, connected: false }));
        }
        break;
      }
      case "approval_request": {
        // Rant 2026-09-29T15:52:38.987951+08:00, requirement 1: the daemon asks a
        // client before it widens a confined call, and a client that stays silent
        // is a refusal. The frame carries the question, so it is stored whole —
        // and `sid` is kept beside it because the answer has to travel back on the
        // same session's connection.
        const ap = data as { request_id?: string; question?: string; timeout_seconds?: number };
        const requestId = String(ap?.request_id || "");
        if (requestId) {
          store.update((s) => ({
            ...s,
            pendingApproval: {
              requestId,
              question: String(ap?.question || ""),
              parts: readApprovalParts(data),
              sessionId: sid,
            },
          }));
          // The daemon declares how long it will wait; this dialog is bounded by
          // that number, not by the arrival of a frame that may never come
          // (issue #1757: "no timer, no dismissal" is the defect).
          armApprovalBound(requestId, ap?.timeout_seconds);
        }
        break;
      }
      case "approval_resolved": {
        // Rant 2026-09-29T15:52:38.987951+08:00 follow-up: the daemon refuses a
        // confined call at its own timeout and says so here. Without this the
        // dialog outlived the question — it stayed up reporting an answer nobody
        // accepted, while i18n already promised "a timeout counts as a denial".
        // Only a frame naming the question on screen closes it: a resolved
        // request from another session must not dismiss this one.
        const ar = data as { request_id?: string };
        const resolvedId = String(ar?.request_id || "");
        const current = store.get().pendingApproval;
        if (current && resolvedId && current.requestId === resolvedId) {
          // The frame closed it first, so its timer must not fire later: it is
          // armed for a request id this store no longer holds, but a timer that
          // outlives its question is a leak with a state write attached.
          clearApprovalBound();
          store.update((s) => ({ ...s, pendingApproval: null }));
        }
        break;
      }
      case "upgrade": {
        // 心跳每 15s 检测到 installed ≠ current 都会重发；同一 installed 版本只
        // 写一次 store（vanilla lastKnownVersion 语义：不重复弹，dismiss 后不再出现）。
        const up = data as UpgradeData;
        const installed = up.installed_version || "";
        if (installed && installed !== store.get().upgradeBanner?.installed) {
          store.update((s) => ({
            ...s,
            upgradeBanner: { current: up.current_version || s.currentVersion, installed },
          }));
        }
        break;
      }
      case "update_available": {
        // Windows 一键升级（宿主 2026-12-15）：主进程在心跳里发现一个更新的 release。
        // 同一个 tag 只写一次 store，重复的帧不重复渲染。
        const wu = data as { tag?: unknown; version?: unknown };
        const tag = typeof wu?.tag === "string" ? wu.tag : "";
        if (tag && tag !== store.get().winUpdate?.tag) {
          store.update((s) => ({
            ...s,
            winUpdate: {
              tag,
              version:
                typeof wu.version === "string" && wu.version ? wu.version : tag.replace(/^v/, ""),
            },
          }));
        }
        break;
      }
      default:
        // 未知事件类型：忽略（vanilla 同语义，未来类型静默兼容）
        break;
    }
  }

  /**
   * How often a still client re-reads the window (rant 2026-11-19T09:31:00, item 4).
   *
   * A rolling window's far edge moves with the clock: records age out whether or not
   * anything is happening here, so a client that only read on news would show a figure
   * that stops shrinking.
   */
  const USAGE_WINDOW_POLL_MS = 15_000;

  /**
   * The session the band is showing, or `null` before the shell says (issue #3072).
   *
   * Held here rather than passed to every refresh, because two of the three moments that
   * re-read the window — the 15-second poll and the mount read — have no session argument
   * of their own, and they still have to ask about the conversation on screen.
   */
  let usageSessionId: string | null = null;

  /**
   * Ask the daemon for its 24-hour window and store the three segments.
   *
   * Armed only when the main process actually exposes the read: a renderer talking to an
   * older main process has no reading to show, and inventing a zero for it would be a
   * claim about spending that nothing measured.
   */
  async function refreshUsageWindow(): Promise<void> {
    const ask = emrg.usageWindow;
    if (typeof ask !== "function") return;
    // The session this read is about, captured before the await: a switch during the
    // read would otherwise land the old conversation's figures under the new one's name.
    const asked = usageSessionId;
    try {
      const answer = await ask({ sessionId: asked });
      if (asked !== usageSessionId) return;
      const session = answer?.session;
      store.update((s) => ({
        ...s,
        usageWindow: {
          input: aReportedCount(answer?.input),
          cache: aReportedCount(answer?.cache),
          output: aReportedCount(answer?.output),
          // Never the machine figure as a stand-in: a request that named no session has
          // no session reading, and one conversation did not spend the whole day.
          sessionInput: aReportedCount(session?.input),
          sessionCache: aReportedCount(session?.cache),
          sessionOutput: aReportedCount(session?.output),
          groups: aReportedGroups(answer?.groups),
          windowStart: typeof answer?.windowStart === "number" ? answer.windowStart : null,
          windowEnd: typeof answer?.windowEnd === "number" ? answer.windowEnd : null,
        },
      }));
    } catch {
      // A read that failed is "not reported": the previous reading stands rather than
      // being replaced by zero, which would claim nothing was spent.
    }
  }

  /**
   * Which session the band is showing (issue #3072).
   *
   * Called by the shell when the session on screen changes, and it does two things in
   * this order: clear the session side, so the conversation that was open cannot stand
   * under the new one's name while the request is in flight, then ask again at once
   * rather than at the next poll (item 7). The machine side is untouched — it belongs to
   * the window, not to a conversation.
   */
  function setUsageSession(sid: string | null): void {
    const next = typeof sid === "string" && sid ? sid : null;
    if (next === usageSessionId) return;
    usageSessionId = next;
    store.update((s) =>
      s.usageWindow
        ? {
            ...s,
            usageWindow: {
              ...s.usageWindow,
              sessionInput: null,
              sessionCache: null,
              sessionOutput: null,
            },
          }
        : s,
    );
    void refreshUsageWindow();
  }

  const usageTimer: ReturnType<typeof setInterval> | null =
    typeof emrg.usageWindow === "function"
      ? setInterval(() => { void refreshUsageWindow(); }, USAGE_WINDOW_POLL_MS)
      : null;
  if (usageTimer !== null) void refreshUsageWindow();

  /**
   * 远程会话里刚收尾（或被停下）的答复：正文里 `![…](/abs/path.png)` 的路径在那台机器上，
   * 本机渲染出来只剩 alt 文字（宿主 2026-12-26）。`emrg:listHistory` 那一路在 main 里过
   * `remoteImages.localize`，实时那一路不经过它——所以收尾帧之后把正文里找到的绝对路径
   * 递给 main 取回字节，拿回本机副本的映射再换回正文。取不回来就原样留着。
   */
  function localizeLiveImages(sid: string | null | undefined, rid?: string): void {
    const ask = emrg.localizeImages;
    if (typeof ask !== "function" || !isRemoteSessionId(sid)) return;
    const paths: string[] = [];
    for (const e of transcript.getEntries(sid)) {
      if (e.kind !== "assistant") continue;
      if (rid && e.rid !== rid) continue;
      for (const seg of e.segments) paths.push(...extractImagePaths(seg.text));
    }
    if (paths.length === 0) return;
    void ask({ sessionId: sid as string, paths })
      .then((mapping) => {
        if (mapping && typeof mapping === "object") {
          transcript.localizeAssistantImages(rid, mapping, sid);
        }
      })
      .catch(() => {
        /* 取不回来就原样留着：破图胜过把正文改没 */
      });
  }

  /** 同一个问题的用户那一行：另一个 GUI 发到远程会话的消息，图也是那台机器上的路径。 */
  function localizeLiveUserImages(sid: string | null | undefined, rid: string | undefined): void {
    const ask = emrg.localizeImages;
    if (typeof ask !== "function" || !isRemoteSessionId(sid) || !rid) return;
    const entry = transcript.getEntries(sid).find((e) => e.kind === "user" && e.rid === rid);
    if (!entry || entry.kind !== "user") return;
    const paths = [...extractImagePaths(entry.text), ...imageAttachmentPaths(entry.images)];
    if (paths.length === 0) return;
    void ask({ sessionId: sid as string, paths })
      .then((mapping) => {
        if (mapping && typeof mapping === "object") {
          transcript.localizeUserImages(rid, mapping, sid);
        }
      })
      .catch(() => {});
  }

  const unsubscribe = onEvent((evt) => handleFrame(evt));
  // Teardown takes the bound with it: a timer armed for a question this bridge
  // will never render again is a write into a dead store (issue #1757).
  const dispose = (): void => {
    clearApprovalBound();
    if (usageTimer !== null) clearInterval(usageTimer);
    unsubscribe();
  };

  function applyInit(result: InitResult): void {
    if (!result) return;
    // Read before the update, because the rule below compares against what the store
    // already knew rather than against a half-applied copy of itself.
    const before = store.get();
    const runningVersion = result.current_version || before.currentVersion;
    const installedVersion = result.installed_version || "";
    store.update((s) => ({
      ...s,
      // 「这台机器配好了」= 配置存在 + 配了 Key。它写在 `configured` 而不是 `connected`：
      // 后者由 status 帧驱动，说的是连接，两者混用会让登录卡在重连时自己消失。
      configured: Boolean(result.config_exists && result.api_key_configured),
      serverId: result.server_id || s.serverId,
      model: result.model || s.model,
      vision: typeof result.vision === "boolean" ? result.vision : s.vision,
      evolutionCount: result.evolution_count ?? s.evolutionCount,
      currentVersion: result.current_version || s.currentVersion,
      // Absent on a main process older than this field, and absent for a daemon that has
      // never been asked: both leave what was known alone rather than claiming "current".
      latestRelease: reportedReading(result.latest_release) ?? s.latestRelease,
      canSelfUpdate:
        typeof result.can_self_update === "boolean" ? result.can_self_update : s.canSelfUpdate,
      // The same test the `upgrade` frame applies, on the opening reading
      // (rant 2026-11-22T13:43:13). One rule, two carriers: the frame arrives every
      // 15 s from a timer, and a timer that never starts used to mean an installed
      // release the host was never told about. `undefined` (a main process older than
      // this field) and `""` (no install tree, as in a checkout) both mean "nothing to
      // offer" and leave whatever was known alone; neither is "not reported yet".
      ...(installedVersion && installedVersion !== runningVersion
        ? { upgradeBanner: { current: runningVersion, installed: installedVersion } }
        : {}),
      sessions: result.sessions || s.sessions,
      openSessions: result.open_sessions || s.openSessions,
      // The opening reading, from the same field the later broadcasts send. Absent
      // (an older main process) leaves whatever was known alone rather than claiming
      // the backend has no current session.
      ...(result.activeSid !== undefined ? { reportedSid: result.activeSid ?? null } : {}),
    }));
    // 宿主 2026-12-18：init 同样是 openSessions 的整表来源，条数或 sid 序列变化留一行。
    const initSids = (result.open_sessions || []).map((e) => e.sid).join(",");
    if (initSids !== lastOpenSids) {
      lastOpenSids = initSids;
      logLine(
        "info",
        `[renderer:init] open_sessions count=${(result.open_sessions || []).length} sids=${initSids}`,
      );
    }
    // item 4: opening a window is one of the three moments the reading is refreshed.
    void refreshUsageWindow();
  }

  async function respondApproval(approved: boolean): Promise<boolean> {
    const pending = store.get().pendingApproval;
    // The host answered, so the question is over on this side too: the bound was
    // armed for a question that no longer exists (issue #1757).
    clearApprovalBound();
    store.update((s) => ({ ...s, pendingApproval: null }));
    if (!pending) return false;
    const responder = emrg.respondApproval;
    if (!responder) return false;
    try {
      await responder({
        sessionId: pending.sessionId || "",
        requestId: pending.requestId,
        approved,
      });
    } catch {
      // The answer did not reach the daemon. It is not retried: the daemon's
      // channel is fail-closed and its timeout is the fallback, so a silent
      // command is reported by the daemon, not guessed at here.
      return false;
    }
    return true;
  }

  /**
   * Ask the daemon to set this session's sandbox tier.
   *
   * Nothing is written to the store here, and that is the point (rant
   * 2026-09-30T09:30:16, GUI half): the click is a request, not a state change, and
   * the tier the chip then shows is the one the daemon's `sandbox_set` frame
   * reports. A client that moved its own copy first would be right about itself and
   * wrong about every other client whenever the daemon refused.
   *
   * Returns false when there is nothing to ask with — no session, or a build whose
   * preload predates this API — rather than pretending the tier was set.
   */
  async function setSandbox(sid: string | null, mode: string): Promise<boolean> {
    if (!sid) return false;
    const sender = emrg.setSandbox;
    if (typeof sender !== "function") return false;
    try {
      await sender({ sessionId: sid, mode });
    } catch {
      return false;
    }
    return true;
  }

  async function setSessionModel(sid: string | null, model: string): Promise<boolean> {
    // No session = nothing to switch: the daemon's own model is a different
    // channel (`/model` without a session), and routing a click here onto it would
    // move every conversation because one chip was clicked.
    if (!sid) return false;
    const sender = emrg.setModel;
    if (typeof sender !== "function") return false;
    try {
      await sender({ sessionId: sid, model });
    } catch {
      return false;
    }
    return true;
  }

  async function setSessionMcp(sid: string | null, servers: string[] | null): Promise<boolean> {
    if (!sid) return false;
    const sender = emrg.setSessionMcp;
    if (typeof sender !== "function") return false;
    try {
      await sender({ sessionId: sid, servers });
    } catch {
      return false;
    }
    return true;
  }

  function readMcpStatus(answer: unknown): McpStatus | null {
    const obj = answer as { enabled?: unknown; servers?: unknown } | null;
    if (!obj || typeof obj !== "object" || !Array.isArray(obj.servers)) return null;
    const servers: McpServerRow[] = [];
    for (const raw of obj.servers) {
      if (!raw || typeof raw !== "object") continue;
      const r = raw as Record<string, unknown>;
      if (typeof r.name !== "string" || !r.name) continue;
      servers.push({
        name: r.name,
        transport: typeof r.transport === "string" ? r.transport : "",
        enabled: r.enabled !== false,
        state: typeof r.state === "string" ? r.state : "",
        error: typeof r.error === "string" ? r.error : "",
        tools: Array.isArray(r.tools) ? r.tools.filter((x): x is string => typeof x === "string") : [],
      });
    }
    return { enabled: obj.enabled !== false, servers };
  }

  async function machineNames(): Promise<Record<string, string>> {
    const sender = emrg.listMachines;
    if (typeof sender !== "function") return {};
    try {
      const res = (await sender()) as
        | { machines?: Array<{ machine_id?: unknown; name?: unknown }> }
        | null;
      const out: Record<string, string> = {};
      const rows = res && Array.isArray(res.machines) ? res.machines : [];
      for (const row of rows) {
        const id = row && typeof row.machine_id === "string" ? row.machine_id : "";
        const name = row && typeof row.name === "string" ? row.name.trim() : "";
        if (id && name) out[id] = name;
      }
      return out;
    } catch {
      return {};
    }
  }

  async function getMcp(): Promise<McpStatus | null> {
    const sender = emrg.getMcp;
    if (typeof sender !== "function") return null;
    try {
      return readMcpStatus(await sender());
    } catch {
      return null;
    }
  }

  async function setMcp(patch: {
    enabled?: boolean;
    servers?: Record<string, boolean>;
  }): Promise<McpStatus | null> {
    const sender = emrg.setMcp;
    if (typeof sender !== "function") return null;
    try {
      return readMcpStatus(await sender(patch));
    } catch {
      return null;
    }
  }

  async function listSessionModels(sid: string | null): Promise<{
    models: { name: string; context_window?: number }[];
    current: string;
    inheritsGlobal: boolean;
  } | null> {
    if (!sid) return null;
    const sender = emrg.listModels;
    if (typeof sender !== "function") return null;
    let answer: unknown;
    try {
      answer = await sender({ sessionId: sid });
    } catch {
      return null;
    }
    // An array is the shape this channel returned before a session could be named
    // (a bare list, with no way to say which entry was current). It is read here
    // rather than rejected so a renderer built against a newer preload still works
    // against an older main process — the list is usable, the current model simply
    // is not known, and the picker then marks nothing.
    if (Array.isArray(answer)) {
      return {
        models: answer.filter(
          (m): m is { name: string; context_window?: number } =>
            Boolean(m) && typeof (m as { name?: unknown }).name === "string",
        ),
        current: "",
        inheritsGlobal: true,
      };
    }
    const obj = answer as {
      models?: unknown; current?: unknown; inheritsGlobal?: unknown;
    } | null;
    if (!obj || typeof obj !== "object") return null;
    const models = Array.isArray(obj.models)
      ? obj.models.filter(
          (m): m is { name: string; context_window?: number } =>
            Boolean(m) && typeof (m as { name?: unknown }).name === "string",
        )
      : [];
    // An empty list with no error is still an answer worth showing as a failure:
    // there is always at least the profile's default model, so nothing coming back
    // means the question was not answered, not that there is nothing to choose.
    if (models.length === 0) return null;
    return {
      models,
      current: typeof obj.current === "string" ? obj.current : "",
      inheritsGlobal: obj.inheritsGlobal !== false,
    };
  }

  /**
   * Close one open session (item 8 of rant 2026-11-18T18:41:06).
   *
   * One channel and one answer: the main process owns what closing *is* — disconnect,
   * drop the open entry, keep the disk data — and this returns whether that happened.
   * The renderer clears what it rendered only on `true`, through its own call site,
   * because this layer holds no transcript.
   */
  async function closeSession(sid: string | null): Promise<boolean> {
    if (!sid) return false;
    const sender = emrg.closeSession;
    if (typeof sender !== "function") return false;
    try {
      await sender({ sessionId: sid });
    } catch {
      return false;
    }
    return true;
  }

  /**
   * Give the main process a new order for the open-session list (issue #3022).
   *
   * Nothing is reordered in this layer: main owns the order, persists it and broadcasts
   * the list back, and that broadcast is what the sidebar draws. Returns false when there
   * is nothing to ask with — a build whose preload predates this API, or an empty order.
   */
  async function reorderOpenSessions(sids: string[]): Promise<boolean> {
    if (!Array.isArray(sids) || sids.length === 0) return false;
    const sender = emrg.reorderOpenSessions;
    if (typeof sender !== "function") return false;
    try {
      await sender({ sids });
    } catch {
      return false;
    }
    return true;
  }

  /**
   * Ask the daemon to add, remove or list this session's extra writable roots.
   *
   * Nothing is written to the store here, and that is the same point
   * `setSandbox` makes (rant 2026-10-09T09:43:39, GUI half): the host names a
   * path, the daemon judges it against the tier in force and answers with a
   * `sandbox_roots` frame, and that frame is what the list renders. A client that
   * moved its own copy first would be right about itself and wrong whenever the
   * daemon refused — and it refuses on rules (a path it cannot read, a protected
   * file, the workspace itself) no client can restate.
   *
   * Returns false when there is nothing to ask with — no session, or a build
   * whose preload predates this API — rather than pretending the op was sent.
   */
  async function setSandboxRoots(
    sid: string | null,
    op: "add" | "remove" | "list",
    path = "",
  ): Promise<boolean> {
    if (!sid) return false;
    const sender = emrg.setSandboxRoots;
    if (typeof sender !== "function") return false;
    try {
      await sender({ sessionId: sid, op, path });
    } catch {
      return false;
    }
    return true;
  }

  /**
   * Read one session's input history from the daemon and store it (issue #2349,
   * part 2/2).
   *
   * What it deliberately does *not* do:
   *
   * - **It does not append what this client sends** — that is `notePromptSubmitted`'s
   *   job, and it is a *mirror*, not a second authority: it appends the prompt the
   *   daemon has just accepted, collapsing a repeat of the newest entry exactly as
   *   the daemon does, and the next read here replaces the list whole. Neither half
   *   counts on its own: without the mirror, ↑ in a session the host has been typing
   *   in stops at the moment the session was opened; without this read, a list that
   *   only ever grew by what this client sent would miss the other client, a rewind
   *   and a compaction.
   * - **It stores nothing on failure.** An error and an empty history must not look
   *   the same from the keyboard, so a failed read leaves the key absent — the
   *   composer then treats the recall as unavailable rather than as "you typed
   *   nothing".
   *
   * The reply is per-session, so a late answer for a session the host has already
   * left is kept under *its own* id: switching back must not need a second read,
   * and nobody else's session is overwritten by it.
   */
  async function listInputHistory(sid: string | null): Promise<boolean> {
    if (!sid) return false;
    const ask = emrg.listInputHistory;
    if (typeof ask !== "function") return false;
    try {
      const answer = await ask({ sessionId: sid });
      const entries = Array.isArray(answer?.entries) ? answer.entries : [];
      const texts = entries.map((entry) => String(entry ?? "")).filter((text) => text !== "");
      store.update((state) => ({
        ...state,
        inputHistoryBySid: { ...state.inputHistoryBySid, [sid]: texts },
      }));
      return true;
    } catch {
      return false;
    }
  }

  /**
   * Mirror a prompt this client just sent into that session's recall list.
   *
   * The daemon has accepted it, so its file now ends with this text (unless it was
   * already the last entry — the daemon collapses consecutive duplicates). This is
   * the same rule, applied to the list this client was handed, so the list keeps
   * meaning "what the session holds" rather than "what this client sent": the next
   * read overwrites it whole, and any drift is corrected rather than accumulated.
   */
  /**
   * One directory level for the inspector's trees (issue #3026).
   *
   * `null` is "this build has no channel", which the tree renders as its own sentence.
   * A failure to *read* is rethrown instead: the daemon's message is the reason the host
   * needs, and folding it into the same blank would hide a path that does not exist.
   */
  async function listDir(
    p: string,
    origin?: string | null,
  ): Promise<{ entries: TreeEntry[]; truncated: boolean } | null> {
    if (!emrg.listFiles) return null;
    const answer = await emrg.listFiles(filePayload(p, origin));
    // The channel hands a failed listing back as data — an `errorCode` on a thrown Error
    // does not survive the IPC boundary. Throwing it again *here* keeps the tree's
    // contract (a listing that failed throws) while carrying the code the tree turns into
    // a sentence, exactly as `readFile` does below.
    if (answer?.error) {
      const failure = new Error(answer.error) as Error & { errorCode?: string | null };
      failure.errorCode = answer.errorCode ?? null;
      throw failure;
    }
    return {
      entries: Array.isArray(answer?.entries) ? (answer.entries as TreeEntry[]) : [],
      truncated: !!answer?.truncated,
    };
  }

  /**
   * The payload for a file command: a local file carries no `origin` field at all,
   * a remote one names its machine (host, 2026-12-19).
   */
  function filePayload(path: string, origin?: string | null): { path: string; origin?: string | null } {
    return origin != null ? { path, origin } : { path };
  }

  /** Read one file for the editor; `null` = this build has no channel for it. */
  async function readFile(
    p: string,
    window?: { startLine?: number; lineLimit?: number },
    origin?: string | null,
  ): Promise<{
    content: string;
    binary: boolean;
    truncated: boolean;
    totalLines: number | null;
    size: number | null;
  } | null> {
    if (!emrg.readFile) return null;
    const params: { path: string; startLine?: number; lineLimit?: number; origin?: string | null } =
      filePayload(p, origin);
    if (window?.startLine !== undefined) params.startLine = window.startLine;
    if (window?.lineLimit !== undefined) params.lineLimit = window.lineLimit;
    const answer = await emrg.readFile(params);
    // The channel hands a failure back as data, because a code attached to a thrown Error
    // would not survive the IPC boundary. Re-throwing it *here*, inside the renderer,
    // keeps the panel's contract — a read that failed throws — while carrying the code
    // that the panel turns into a sentence (issue #3210).
    if (answer?.error) {
      const failure = new Error(answer.error) as Error & { errorCode?: string | null };
      failure.errorCode = answer.errorCode ?? null;
      throw failure;
    }
    return {
      content: typeof answer?.content === "string" ? answer.content : "",
      binary: !!answer?.binary,
      truncated: !!answer?.truncated,
      totalLines: typeof answer?.totalLines === "number" ? answer.totalLines : null,
      size: typeof answer?.size === "number" ? answer.size : null,
    };
  }

  /**
   * Read one file's whole bytes for the document preview (host, 2026-12-18).
   * `null` = this build has no channel; a failure throws with its code, the same contract
   * `readFile` keeps (issue #3210): the panel turns the code into a sentence.
   */
  async function readFileBytes(
    p: string,
    origin?: string | null,
  ): Promise<{ bytes: Uint8Array; size: number | null } | null> {
    if (!emrg.readFileBytes) return null;
    const answer = await emrg.readFileBytes(filePayload(p, origin));
    if (answer?.error) {
      const failure = new Error(answer.error) as Error & { errorCode?: string | null };
      failure.errorCode = answer.errorCode ?? null;
      throw failure;
    }
    const binary = atob(typeof answer?.data === "string" ? answer.data : "");
    const bytes = new Uint8Array(binary.length);
    for (let i = 0; i < binary.length; i++) bytes[i] = binary.charCodeAt(i);
    return { bytes, size: typeof answer?.size === "number" ? answer.size : null };
  }

  /**
   * Convert one Word / PowerPoint file to PDF bytes on the machine that owns it
   * (host, 2026-12-18). Same contract as `readFileBytes`: `null` = no channel, a failure
   * throws carrying the daemon's `errorCode` (`no_libreoffice` is the one the preview
   * turns into a sentence about installing LibreOffice).
   */
  async function convertOffice(
    p: string,
    origin?: string | null,
  ): Promise<{ bytes: Uint8Array; size: number | null } | null> {
    if (!emrg.convertOffice) return null;
    const answer = await emrg.convertOffice(filePayload(p, origin));
    if (answer?.error) {
      const failure = new Error(answer.error) as Error & { errorCode?: string | null };
      failure.errorCode = answer.errorCode ?? null;
      throw failure;
    }
    const binary = atob(typeof answer?.data === "string" ? answer.data : "");
    const bytes = new Uint8Array(binary.length);
    for (let i = 0; i < binary.length; i++) bytes[i] = binary.charCodeAt(i);
    return { bytes, size: typeof answer?.size === "number" ? answer.size : null };
  }

  /** Ask whether the file moved; `null` = this build has no probe. */
  async function statFile(
    p: string,
    origin?: string | null,
  ): Promise<{ exists: boolean; mtime: number | null; size: number | null } | null> {
    if (!emrg.statFile) return null;
    const answer = await emrg.statFile(filePayload(p, origin));
    return {
      exists: answer?.exists !== false,
      mtime: typeof answer?.mtime === "number" ? answer.mtime : null,
      size: typeof answer?.size === "number" ? answer.size : null,
    };
  }

  /** Save one file; `null` = this build has no channel, a refusal throws. */
  async function saveFile(
    p: string,
    content: string,
    sid: string,
    origin?: string | null,
  ): Promise<{ mtime: number | null; size: number | null } | null> {
    if (!emrg.writeFile) return null;
    const answer = await emrg.writeFile({ ...filePayload(p, origin), content, sessionId: sid });
    return {
      mtime: typeof answer?.mtime === "number" ? answer.mtime : null,
      size: typeof answer?.size === "number" ? answer.size : null,
    };
  }

  /** The two roots for one session; `null` = nothing was measured. */
  async function sessionRoots(sid: string | null): Promise<{
    agentRoot: string | null;
    sessionRoot: string | null;
    origin: string | null;
  } | null> {
    if (!sid || !emrg.sessionRoots) return null;
    const answer = await emrg.sessionRoots({ sessionId: sid });
    const str = (v: unknown): string | null => (typeof v === "string" && v ? v : null);
    return {
      agentRoot: str(answer?.agentRoot),
      sessionRoot: str(answer?.sessionRoot),
      // The machine, kept rather than dropped: a root read without its origin is a path
      // asked of the wrong computer (host, 2026-12-19).
      origin: str(answer?.origin),
    };
  }

  function notePromptSubmitted(sid: string | null, text: string): void {
    const prompt = text.trim();
    if (!sid || !prompt) return;
    store.update((state) => {
      const current = state.inputHistoryBySid[sid];
      // Not read yet: there is no list to extend, and making one up would show this
      // client's own past as if it were the session's.
      if (!current) return state;
      if (current.length > 0 && current[current.length - 1] === prompt) return state;
      return {
        ...state,
        inputHistoryBySid: { ...state.inputHistoryBySid, [sid]: [...current, prompt] },
      };
    });
  }

  return {
    store,
    dispose,
    handleFrame,
    applyInit,
    respondApproval,
    setSandbox,
    setSessionModel,
    setSessionMcp,
    getMcp,
    setMcp,
    machineNames,
    listSessionModels,
    setSandboxRoots,
    closeSession,
    reorderOpenSessions,
    setUsageSession,
    listInputHistory,
    notePromptSubmitted,
    listDir,
    readFile,
    readFileBytes,
    convertOffice,
    statFile,
    saveFile,
    sessionRoots,
    terminalList,
    terminalOpen,
    terminalAttach,
    terminalRename,
    terminalClose,
    terminalInput,
    terminalResize,
    onTerminal,
  };
}
