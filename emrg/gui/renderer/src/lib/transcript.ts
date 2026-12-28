import type { ImageAttach } from "./composer";
import type { TranslateFn } from "./utils";
import { rewriteImagePaths } from "./remoteImage";

/**
 * transcript.ts — 聊天区纯状态机（Batch 2，设计 §5 Batch 2 项 1–3）。
 * 源：vanilla renderer/js/chat.js（471 行）。chat.js 直接操作 DOM；本模块把
 * 消息/工具行/合并组建模为数据，React TranscriptView 消费渲染（D3：旧 vanilla
 * 保持不动直到 Batch 5 一次性切换，故本模块独立存在、可脱离 DOM 测试）。
 *
 * 迁移保真的关键行为（逐条对齐 chat.js）：
 * - P3（rant 15:07:19）会话级状态隔离：每 sid 一份 entries/groupIndex/toolRowIndex/doneRids；
 *   sid=null 为旧版单会话桶（无 sid 事件 → 行为与改造前完全一致）。
 * - 流式 delta（G122）：按 rid 累加进当前文本段；rid 已 done → 丢弃残留 delta（rant 14:11）。
 * - 文本段封存（rant 21:57:10）：助手文本段之后来工具 → 封存当前段（移除 typing），
 *   后续 delta 开新段，保持 TUI 交错顺序。
 * - 工具合并组（rant 21:28:49）：前一个工具已完成（.tool-row:not(.running)）→ 建组收编；
 *   已是组 → 新行并入；≥2 行 → bar 显示摘要（数量 + 总耗时）。**展开状态只在宿主点 bar 时
 *   改变**（rant 2026-10-17T19:23:08）：工具开始、结束、追加、摘要变大都不动它。这条规则
 *   取代了原先的「有 running 行就展开、全部完成且 ≥2 行就收起（除非 user-expanded）」。
 * - done 收尾：typing 停止、doneRids 记入（>500 清空防长期运行增长）、timeout/maxRounds
 *   提示系统消息（文案经注入 t 解析，与 copywriting.ts 同模式）。
 *
 * 本模块不含 DOM/滚动/欢迎屏副作用（append/scrollToBottom/App.updateEmptyState 属组件层）。
 */

/** 工具行（chat.js .tool-row 的数据化） */
export interface ToolRow {
  callId: string;
  toolName: string;
  /**
   * `running` → `done` / `failed` 由 `tool_end` 决定；`interrupted` 只有一种来路：
   * 这一会话的流断了（`disconnected` 帧），那一行等不到自己的 `tool_end`
   * （issue #3492）。它既不是成功也不是失败 —— 结果是未知。
   */
  status: "running" | "done" | "failed" | "interrupted";
  intent?: string;
  /**
   * 这条调用是同一批（一条 assistant 响应）里的第几个 —— `"(2/3) "`，自带尾随空格；
   * 只有一条调用时是 `""`。**由 daemon 算好，这里只负责打印**：客户端自己数就会是同一个
   * 问题的第二个答案，而错的 `(2/3)` 和对的看起来一模一样（rant 2026-10-20T12:22:21）。
   * 旧帧与旧记录没有这个字段 ⇒ `undefined` ⇒ 渲染结果与改动前逐字相同。
   */
  callLabel?: string;
  /**
   * 工具入参（rant 2026-09-30T09:17:54 → #1787）。实时是 daemon 解析好的对象；回放那一路
   * 记录里存的是 `function.arguments` 的 **JSON 字符串**，但 `historyReplay.toolCallArguments`
   * 照 daemon 的规矩（解析失败落 `{}`）先归一，所以两条路存下来的是同一形状——这正是
   * 「打开旧会话与一直开着逐项一致」那条断言能直接比对象的原因。类型仍写 unknown：
   * 呈现统一走 `formatToolArguments`，它是最终的兜底。
   */
  arguments?: unknown;
  /**
   * 这次调用花掉的秒数，取自 daemon 的 `tool_end.elapsed`（失败的那种调用也有）。
   *
   * 它与成败无关：daemon 在同一处无条件量它（`daemon.py:6110`），记录与结束帧两处都带
   * （`:6120`、`:6143`）。曾经只记成功的那些，于是失败的调用在屏幕上一个字的时间都没有——
   * 宿主 2026-12-07 要的是「每条执行完成都看得到耗时」。合并组摘要也照样把它加进去：
   * 失败那一次花掉的秒数是真的花掉了。
   */
  elapsed?: number;
  /**
   * 这一行开始执行的那一刻（epoch ms），取自 daemon 的 `tool_start.started_at`。
   *
   * 只有**还在跑**的行靠它贡献时间：组表头的耗时在运行期间每 0.1 秒往上走，走的就是
   * 「当前时刻 − 这个起点」。结束时 daemon 报的 `elapsed` 覆盖这份本地推算，屏幕上最后
   * 留下的是 daemon 量出来的那个数（rant 2026-11-19T09:31:00）。重放的老记录没有这个
   * 字段 ⇒ undefined ⇒ 不显示时间，也不拿 0 充数。
   */
  startedAtMs?: number;
  content?: string;
  /** 点击行切换输出可见性（.tool-output hidden） */
  outputExpanded: boolean;
  /** 展开全文按钮（G91/G131：content >2000 字符截断 + 展开） */
  fullExpanded: boolean;
}

/** 工具合并组（rant 21:28:49）——摘要 + 收起/展开状态 */
export interface ToolGroup {
  rows: ToolRow[];
  collapsed: boolean;
  /**
   * 组内 <2 行 → bar 隐藏（还不成一个可折叠的组）。
   *
   * 「或有 running 行」那半句随自动收起一起去掉了：现在 ≥2 行就显示 bar，**包括还在跑的
   * 时候**——这是本改动的第二个可见后果，摘要会在运行中就出现。
   */
  barHidden: boolean;
  /**
   * ≥2 行 → 摘要（数量 + 耗时），不再要求全部完成；否则 null。
   * `timed` = 至少一行量过耗时（#2980）：重放的老记录一行都没有，摘要这时不得显示 0.0s。
   */
  summary: { count: number; totalElapsed: number; timed: boolean } | null;
}

/** 助手消息文本段（同 rid 流式分段：段被工具封存后新 delta 开新段） */
export interface AssistantSegment {
  text: string;
  hasText: boolean;
  sealed: boolean;
  typing: boolean;
}

export interface AssistantEntry {
  kind: "assistant";
  rid: string;
  /**
   * 稳定条目标识：跨 delta、工具边界、回放都不变。渲染层拿它当 React key，也当
   * 「只重渲染这一条」的订阅键（见 `TranscriptStore.subscribeEntry`）。见 `nextEntryId`。
   */
  id: string;
  segments: AssistantSegment[];
  /**
   * 这条回复的时刻 —— **daemon 记下的那一个**，取自收尾帧的 `timestamp`
   * （rant 2026-10-17T10:03:08）。只有该 rid 的**最后**一个助手段带它：一轮回复被工具
   * 切成多段时，时刻属于这条消息，不属于每一段。收尾帧不带时刻（取消/超轮次/出错，
   * 那些结局本就不落盘回复）时留空，行上就不显示任何时间。
   */
  timestamp?: string;
}

export interface UserEntry {
  kind: "user";
  /** 稳定条目标识（说明见 `AssistantEntry.id`） */
  id: string;
  text: string;
  /**
   * 这条消息带的图（宿主 2026-11-25T18:17:18）。正文里对应位置是一段 `[📷 label]`
   * 占位符 —— 那是发送时写进去的，不是渲染失败的痕迹 —— 渲染层按 `position` 把它换成
   * 缩略图。没有这个字段的消息（压缩前的老记录、别的客户端发的）仍照旧只显示文字。
   */
  images?: ImageAttach[];
  /**
   * 这一行的时刻 —— daemon 写记录的那一刻（`user_message` 帧带来：新消息落盘、或排队的
   * 信被投递进正在跑的那一轮，都是它）。客户端自己点击发送时并不知道它，所以先留空、由帧
   * 补上；补不上的行（老记录、别的客户端发的）宁可没有时间，也不能由本地时钟编一个。
   */
  timestamp?: string;
  /** 发起这一行的 request id —— 帧按它认领自己那一行（见 `stampUserMessage`）。 */
  rid?: string;
  /**
   * 这一行还在 daemon 的待注入队列里时，它在队列中的位置（从 1 起算）；被注入、被撤销
   * 或整队丢弃之后**没有这个字段**（issue #3204）。
   *
   * 这是**这一行自己的状态**，不是另一条记录。旧实现把排队提示追加成一条 `system` 条目，
   * 而这份 transcript 是只追加的，于是那句「还没发出去」在消息真的发出去之后仍留在屏幕上，
   * 它唯一要说的意思由真变假、并且再也改不回来。位置一律由 daemon 给：同一条队列在两端
   * 各算一次，必然有一天算出两个数。
   */
  queuedPosition?: number;
}
export interface SystemEntry {
  kind: "system";
  /** 稳定条目标识（说明见 `AssistantEntry.id`） */
  id: string;
  text: string;
}
export interface ToolRowEntry {
  kind: "tool-row";
  /** 稳定条目标识（说明见 `AssistantEntry.id`） */
  id: string;
  row: ToolRow;
}
export interface ToolGroupEntry {
  kind: "tool-group";
  /** 稳定条目标识（说明见 `AssistantEntry.id`） */
  id: string;
  group: ToolGroup;
}

/**
 * 会话邮箱里的一封还在排队的信，`inbox` 帧的 `queue[*]` 原样一条：
 * `request_id` 认领是哪一封，`position` 从 1 起算，`preview` 是 daemon 裁好的一行开头。
 * 位置与预览都由 daemon 算（同一个事实只有一处写），客户端只照着画。
 */
export interface InboxItem {
  request_id: string;
  position: number;
  preview?: string;
}

/** 消息列表条目（渲染层按 kind 分发组件） */
export type TranscriptEntry =
  | UserEntry
  | SystemEntry
  | AssistantEntry
  | ToolRowEntry
  | ToolGroupEntry;

/**
 * 一条正文挂着的附件（`ImageAttach` / `PendingAttachment` 的共同形状）。store 只按 sid
 * 存着它，不解释里面是什么。
 */
export interface ComposerAttachment {
  path: string;
  label: string;
  position?: number;
  mime?: string;
}

/** 一条正文的附件登记：图片与文件各一份（对应 TUI 的 `_pending_images` 与文件标记）。 */
export interface ComposerAttachments {
  images: ComposerAttachment[];
  files: ComposerAttachment[];
}

/** 单会话状态桶（P3：每 sid 一份） */
export interface SessionTranscript {
  sid: string | null;
  entries: TranscriptEntry[];
  /** 顶部历史加载条（rant 14:15:12；text=null 移除） */
  loadBar: string | null;
  /** 这一会话的收件箱（daemon `inbox` 帧 / `resume_result.meta.queue` 的最后一份）；从没有过就是空数组 */
  inbox: InboxItem[];
  /** 输入框草稿（rant 2026-09-01T20:28:31：按 sid 隔离，切视图/切会话不丢） */
  draft: string;
  /**
   * 这条正文的附件登记（宿主 2026-12-28T16:36）：与草稿同一个键、同一条生命周期——
   * 切走再切回时，正文回来了，图也得跟着回来。
   */
  attachments: ComposerAttachments;
  /** rid → entries 下标（助手条目映射；done 后删除，迟到 delta 由 doneRids 拦截） */
  groupIndex: Map<string, number>;
  /** callId → { entry: 条目下标, row: 组内行号（独立行 = null） } */
  toolRowIndex: Map<string, { entry: number; row: number | null }>;
  doneRids: Set<string>;
  /**
   * `prependEntries` 的单调计数（每会话）。渲染层靠它区分「更早一页前插」与「新内容追加」：
   * 只有前插会改变**已有内容在文档中的位置**，因而只有前插需要滚差补偿（`lib/history.ts`
   * 的 `scrollCompensation`）。
   *
   * 为什么不看 `entries.length`：追加流式文本不增加条目数；而一页若整页都是重叠记录
   * （游标被压缩夹回时的去重），前插的条目数是 0 —— 两种情况下条数变化都不代表
   * 「有内容插到了前面」。
   */
  prepends: number;
}

/* ── 事件入参（与 main/daemon 协议字段对齐，仅取 chat.js 用到的） ── */
export interface DeltaChunk {
  request_id?: string;
  content?: string;
}
export interface DoneData {
  request_id?: string;
  timeout?: boolean;
  content?: string;
  /**
   * 这条回复的时刻，与落盘记录里的是**同一个字符串**（`daemon.py` 收尾帧）。
   * 缺席 = 这一轮没有回复落盘（取消 / 超轮次 / 出错），行上就该没有时间。
   */
  timestamp?: string;
}
export interface ToolStartData {
  request_id?: string;
  tool_call_id: string;
  tool_name: string;
  intent?: string;
  /** daemon 的 `tool_start` 帧本就带 `arguments`（解析好的对象）——此前在这里被丢掉。 */
  arguments?: unknown;
  /** 同批第几个，daemon 算好的成品字符串（`"(2/3) "` / `""`）——rant 2026-10-20T12:22:21。 */
  call_label?: string;
  /** 这次调用开始执行的那一刻（epoch 秒），由 daemon 在开始那一帧下发；老帧没有这个字段。 */
  started_at?: number;
}
export interface ToolEndData {
  tool_call_id: string;
  tool_name: string;
  elapsed?: number;
  content?: string;
  error?: unknown;
}

/** 订阅接口（React useSyncExternalStore 消费） */
export interface TranscriptStore {
  subscribe(listener: () => void): () => void;
  /** 单调版本号：每次变更 +1（getSnapshot 缓存值，稳定引用） */
  getVersion(): number;
  /**
   * **结构**版本号：只在条目集合本身变化时 +1（新增 / 前插 / 清空、顶部历史条、换会话）。
   *
   * 与 `getVersion` 的分工就是流式输出的成本：`getVersion` 每个 token 都动，订阅它的组件
   * 因此整棵树重渲染；列表只关心「有没有多/少一条」，所以它读这一条。文本增长归条目自己的
   * `getEntryVersion`，于是每帧的渲染成本与条目数无关。
   */
  getStructureVersion(): number;
  /** 单条目版本号：只有这一个条目被写过时才 +1（未知 id 恒为 0） */
  getEntryVersion(id: string): number;
  /** 订阅单个条目：只为该条目的写入通知，别的条目被写动不了它 */
  subscribeEntry(id: string, listener: () => void): () => void;
  /** 草稿独立变更通道（#1100 次要项：击键不 bump 主版本 → TranscriptView 不因打字重渲染） */
  subscribeDraft(listener: () => void): () => void;
  /** 草稿版本号：仅 setComposerDraft 递增，与主版本互不干扰 */
  getDraftVersion(): number;
  registerSession(sid: string | null): void;
  unregisterSession(sid?: string | null): void;
  st(sid?: string | null): SessionTranscript;
  getEntries(sid?: string | null): TranscriptEntry[];
  getLoadBar(sid?: string | null): string | null;
  /**
   * 该会话发生过多少次前插（单调递增，见 `SessionTranscript.prepends`）。渲染层用它触发
   * 滚差补偿：前插把已有内容整体下移，补偿必须发生在**同一次提交内**，所以需要一个能被
   * `useSyncExternalStore` 读到的、与 entries 分开的信号。
   */
  getPrepends(sid?: string | null): number;
  handleDelta(chunks: DeltaChunk[], sid?: string | null): void;
  handleDone(data: DoneData, sid?: string | null): void;
  handleToolStart(data: ToolStartData, sid?: string | null): void;
  handleToolEnd(data: ToolEndData, sid?: string | null): void;
  clearTyping(sid?: string | null): void;
  /**
   * 把这一会话里还在跑的工具行标成 `interrupted`：流断了，`tool_end` 不会再来，
   * 留着 `running` 的话卡片一直转圈、秒表冻在断开那一刻（issue #3492）。
   */
  interruptRunningTools(sid?: string | null): void;
  clear(sid?: string | null): void;
  /**
   * 追加一条用户消息。`meta.requestId` 让后来到达的 `user_message` 帧认领这一行
   * （`stampUserMessage`）；`meta.timestamp` 只有回放那一路用得上 —— 那是
   * 记录里 daemon 写下的时刻，不是客户端时钟（rant 2026-10-17T10:03:08）。
   */
  addUserMessage(
    text: string,
    sid?: string | null,
    meta?: { requestId?: string; timestamp?: string; images?: ImageAttach[] },
  ): void;
  /**
   * 给 `rid` 那一行用户消息补上 daemon 的时刻。找不到该行（例如别的客户端发的消息）
   * 就什么也不做 —— 绝不退化成「给最后一行盖章」。
   *
   * 答出有没有这一行（宿主 2026-12-16）：认领成功是 true，没有那一行是 false —— 调用方
   * 据此决定要不要把帧里带的正文补成一行（另一台机器上的 GUI 发起的消息，本机没有乐观行）。
   */
  stampUserMessage(rid: string, timestamp?: string | null, sid?: string | null): boolean;
  /**
   * 把 `rid` 那一行标成「排队中，第 N 位」，或传 `null` 撤销这个标记（issue #3204）。
   * 位置只来自 daemon 的队列帧；找不到该行就什么也不做 —— 与 `stampUserMessage` 同一条
   * 规则：绝不退化成「改最后一行」。
   */
  setQueuedPosition(rid: string, position: number | null, sid?: string | null): void;
  /** 整队丢弃：清掉本会话所有行的排队标记（位置也随队列一起失去意义）。 */
  clearQueuedMarkers(sid?: string | null): void;
  /** 这一会话的收件箱（`inbox` 帧那一份，`preview` 也在这里）；从没有过就是空数组。 */
  getInbox(sid?: string | null): InboxItem[];
  /**
   * 用 daemon 给的整条队列替换本会话的收件箱，并照它重画每一行的排队标记（`inbox` 帧、
   * `resume_result.meta.queue`）。`undefined` 是「这一帧没说」，不是「队列空了」。
   */
  setInbox(queue: InboxItem[] | undefined, sid?: string | null): void;
  /**
   * 远程会话里刚收尾的助手消息（宿主 2026-12-26）：把主进程取回的本机副本路径换回正文。
   * 只动 `rid` 那几条（一条回复被工具切成多段时是几条）。返回有没有改动——没有可改的
   * 就不碰版本，空跑一次 mutate 会让整片聊天区重渲染。
   */
  localizeAssistantImages(
    rid: string | undefined,
    mapping: Record<string, string>,
    sid?: string | null,
  ): boolean;
  /** 同一件事的用户那一行：正文与 `images[].path` 一起换（别的 GUI 发到远程会话的消息）。 */
  localizeUserImages(
    rid: string | undefined,
    mapping: Record<string, string>,
    sid?: string | null,
  ): boolean;
  addSystemMessage(text: string, sid?: string | null): void;
  /**
   * 把一段回放出来的条目整块插到最前（rant 2026-09-20T18:58:44：更早一页由实时 handler
   * 回放成条目，落点在这里）。record→entry 的映射不在本方法里 —— 它只负责落点。
   */
  prependEntries(entries: TranscriptEntry[], sid?: string | null): void;
  setLoadBar(text: string | null, sid?: string | null): void;
  /** 输入框草稿读写（rant 2026-09-01T20:28:31：按 sid 隔离，切视图/切会话不丢） */
  getComposerDraft(sid?: string | null): string;
  setComposerDraft(text: string, sid?: string | null): void;
  /**
   * 输入框附件登记（宿主 2026-12-28T16:36：贴好的图切走会话再切回就没了，发送时
   * `images=0` 而正文里还留着 `[📷 …]`）。与草稿同键，走自己的通道：读它的只有
   * Composer 自己。
   */
  getComposerAttachments(sid?: string | null): ComposerAttachments;
  setComposerAttachments(items: ComposerAttachments, sid?: string | null): void;
  toggleRowOutput(sid: string | null, callId: string): void;
  expandRowContent(sid: string | null, callId: string): void;
  toggleGroup(sid: string | null, entryIndex: number): void;
}

const SID_NULL = "__emrg_null_sid__";

/**
 * 条目 id 的发号器是**模块级**的，不是每 store 一个：回放路径在一个临时 store 里跑实时
 * handler，再把得到的条目整块 `prependEntries` 交给真正的 store（`historyReplay.ts`），
 * 所以同一条目会换 store —— 发号器若按 store 计，跨 store 就撞号，而 id 同时是渲染层的
 * React key 和订阅键，撞号等于两条消息共用一个订阅。
 */
let entrySeq = 0;
function nextEntryId(): string {
  entrySeq += 1;
  return `e${entrySeq}`;
}

function assistantHasText(entry: AssistantEntry): boolean {
  return entry.segments.some((seg) => seg.hasText);
}

/**
 * 工具入参的可读呈现（rant 2026-09-30T09:17:54 → #1787）。
 *
 * 两条来路都要能渲染，所以入参类型是 unknown：
 * - **实时**：`tool_start.arguments` 是 daemon 解析好的对象 → 缩进 JSON；
 * - **回放**：记录里的 `function.arguments` 是 JSON **字符串**（回放已按 daemon 的规矩归一成
 *   对象，这里是第二道保险）→ 先试解析（成功则缩进，失败原样返回，绝不让一条坏记录把整屏拖垮）。
 *
 * 无参（undefined/null/空串/空对象）→ 空串，调用方据此不渲染「输入」段：daemon 对空载荷
 * 与解析失败都发 `{}`（它自己的 `try/except` 落 `{}`），把它画成「输入 {}」是噪音，
 * 而「没有输入」这件事由「没有这一段」表达得更准确 —— 与 TUI 的 `_format_args` 同口径
 * （`if not args: return ""`），也与实时那一路一致（回放同样得 `{}`、同样不渲染）。
 */
export function formatToolArguments(value: unknown): string {
  if (value === undefined || value === null) return "";
  let payload: unknown = value;
  if (typeof value === "string") {
    const trimmed = value.trim();
    if (!trimmed) return "";
    try {
      payload = JSON.parse(trimmed);
    } catch {
      // 坏载荷（截断/非 JSON）：原样返回，能看见多少是多少
      return value;
    }
  }
  if (payload === null || payload === undefined) return "";
  if (typeof payload === "object" && !Array.isArray(payload) && Object.keys(payload as object).length === 0) {
    return "";
  }
  try {
    const rendered = JSON.stringify(payload, null, 2);
    return rendered === undefined ? String(payload) : rendered;
  } catch {
    return String(payload);
  }
}

/** 更新工具合并组的**摘要**——只数数，不动展开状态（rant 2026-10-17T19:23:08）。
 *
 * 这里曾经按「有没有 running 行」决定收起：`collapsed = !userExpanded`（≥2 行且全部完成）
 * 与 `collapsed = false`（有 running 行）。于是**每一个工具边界都翻转一次**——`tool_end`
 * 收起、`tool_start` 展开——组的高度在 1 行与 N 行之间来回摆，五个工具摆五次，滚动位置跟着跳。
 * `userExpanded` 只保护「宿主亲手展开过」的组，没被点过的组照样每调一次翻一次；而旧测试
 * 恰恰把这个翻转断言为正确行为，所以套件一直是绿的。
 *
 * 规则：**组的展开状态只在宿主点它的 bar 时改变**（`toggleGroup`），别的时候——工具开始、
 * 结束、追加、摘要变大——都不动。新建的组初始是展开的（进行中的工具必须看得见），且此后
 * 不会自己收起：轨道允许一次性的收尾收起，但那是有意的设计选择，不是"每调一次顺手收一下"。
 */
function updateToolGroup(group: ToolGroup): void {
  if (group.rows.length >= 2) {
    // #2980：只对**量过**耗时的行求和。一行都没有（重放的老记录）时 `timed` 为 false，
    // 渲染层据此选一句不含时间的文案——而不是拿 0 去显示成 `0.0s`。
    const timedRows = group.rows.filter((r) => r.elapsed !== undefined);
    const total = timedRows.reduce((acc, r) => acc + (r.elapsed ?? 0), 0);
    // `timed` 只由**已结束**的行决定。还在跑的那几行由渲染层按「当前时刻 − 起点」实时入账
    // （summaryLine）——那一段不是「已量过的耗时」，模型这层替它记账就是把同一件事写两遍，
    // 两处只要有一处改了就互相矛盾（反向验证里删掉模型这层，渲染层的行为一个字都没变）。
    group.summary = {
      count: group.rows.length,
      totalElapsed: total,
      timed: timedRows.length > 0,
    };
    group.barHidden = false;
  } else {
    // 组内仅 1 行 → 还没有可折叠的东西，bar 不显示
    group.summary = null;
    group.barHidden = true;
  }
}

/**
 * 往 entries 前面插入条目之后，把两张「按 entries 下标索引」的表整体后移。
 *
 * `groupIndex`（rid → 该流当前的助手段）与 `toolRowIndex`（tool_call_id → 条目下标/行号）
 * 存的都是下标；前插而不移位，后续到达的实时 delta / tool_end 就会命中错位的条目。
 * 加载更早一页正是往最前面插入，所以这不是理论问题（rant 2026-09-20T18:58:44 的回放
 * 把它变成必然）。
 */
function shiftIndexes(s: SessionTranscript, delta: number): void {
  for (const [rid, i] of s.groupIndex) s.groupIndex.set(rid, i + delta);
  for (const [callId, loc] of s.toolRowIndex) {
    s.toolRowIndex.set(callId, { entry: loc.entry + delta, row: loc.row });
  }
}

export function createTranscriptStore(opts: { t?: TranslateFn } = {}): TranscriptStore {
  const t = opts.t ?? ((key: string): string => key);
  const sessions = new Map<string, SessionTranscript>();
  let version = 0;
  let structureVersion = 0;
  let draftVersion = 0;
  const listeners = new Set<() => void>();
  const draftListeners = new Set<() => void>();
  /** 条目 id → 该条目自己的版本号（只在该条目被写过时 +1） */
  const entryVersions = new Map<string, number>();
  /** 条目 id → 只订阅这一个条目的监听器 */
  const entryListeners = new Map<string, Set<() => void>>();
  /** 本次 mutation 已写过的条目 id（mutation 外的写入不回滚也不通知） */
  let dirtyEntries: Set<string> | null = null;

  function notify(dirty: Set<string>): void {
    version++;
    // 条目通道：只通知被写过的条目。流式一个 token 只脏一条 → 只有那一条重渲染。
    for (const id of dirty) {
      entryVersions.set(id, (entryVersions.get(id) ?? 0) + 1);
      const set = entryListeners.get(id);
      if (set) for (const listener of [...set]) listener();
    }
    for (const listener of [...listeners]) listener();
  }

  /** 草稿通道通知：只 bump draftVersion，不碰主版本（打字只重渲染草稿订阅者） */
  function notifyDraft(): void {
    draftVersion++;
    for (const listener of [...draftListeners]) listener();
  }

  function key(sid?: string | null): string {
    return sid || SID_NULL;
  }

  function st(sid?: string | null): SessionTranscript {
    const k = key(sid);
    let s = sessions.get(k);
    if (!s) {
      s = {
        sid: sid || null,
        entries: [],
        loadBar: null,
        inbox: [],
        draft: "",
        attachments: { images: [], files: [] },
        groupIndex: new Map(),
        toolRowIndex: new Map(),
        doneRids: new Set(),
        prepends: 0,
      };
      sessions.set(k, s);
    }
    return s;
  }

  /**
   * 变更包装：所有 mutation 走这里统一通知订阅者。
   *
   * 一次变更里「哪些条目被写过」必须由 mutation 自己登记（`touchEntry`）—— 就地改的对象
   * 没有引用变化可供比较，显式登记是唯一不会漏的判据；「条目集合本身变了」同样显式登记
   * （`structural`）。登记错漏不会静默：视图那侧的守卫按条目数计渲染，漏登记会读成
   * 「整条会话都重渲染了」。
   */
  function mutate(fn: () => void): void {
    const prev = dirtyEntries;
    const dirty = new Set<string>();
    dirtyEntries = dirty;
    try {
      fn();
    } finally {
      dirtyEntries = prev;
    }
    notify(dirty);
  }

  /** 登记「这个条目被写过了」（mutation 之外调用是空操作） */
  function touchEntry(entry: { id: string } | undefined | null): void {
    if (entry && dirtyEntries) dirtyEntries.add(entry.id);
  }

  /** 登记「条目集合本身变了」：列表组件据此重读 entries */
  function structural(): void {
    structureVersion++;
  }

  /** 草稿变更包装：只通知草稿订阅者（不触发聊天区重渲染） */
  function mutateDraft(fn: () => void): void {
    fn();
    notifyDraft();
  }

  function findRow(
    s: SessionTranscript,
    callId: string,
  ): { row: ToolRow; entry: number; rowIdx: number | null } | undefined {
    const loc = s.toolRowIndex.get(callId);
    if (!loc) return undefined;
    const entry = s.entries[loc.entry];
    if (!entry) return undefined;
    if (entry.kind === "tool-row" && entry.row.callId === callId) {
      return { row: entry.row, entry: loc.entry, rowIdx: null };
    }
    if (entry.kind === "tool-group") {
      const row = entry.group.rows[loc.row ?? -1];
      if (row && row.callId === callId) return { row, entry: loc.entry, rowIdx: loc.row };
    }
    return undefined;
  }

  function handleDelta(chunks: DeltaChunk[], sid?: string | null): void {
    mutate(() => {
      const s = st(sid);
      for (const chunk of chunks) {
        const rid = chunk.request_id;
        if (!rid || s.doneRids.has(rid)) continue; // rant 14:11：已 done 的流丢弃残留 delta
        let entryIndex = s.groupIndex.get(rid);
        let entry = entryIndex !== undefined ? s.entries[entryIndex] : undefined;
        if (!entry || entry.kind !== "assistant") {
          const e: AssistantEntry = { kind: "assistant", id: nextEntryId(), rid, segments: [] };
          s.entries.push(e);
          s.groupIndex.set(rid, s.entries.length - 1);
          structural();
        }
        let as = s.entries[s.groupIndex.get(rid)!] as AssistantEntry;
        const active = as.segments[as.segments.length - 1];
        if (!active || active.sealed) {
          if (active && active.sealed) {
            // rant 2026-08-31T12:30:33：上一文本段被工具行“封存”后，本 rid 的后续
            // 文本必须开【新的独立 AssistantEntry】push 到 entries 尾部并更新
            // groupIndex[rid]，而不是在原 entry 内追加 segment —— 否则工具后产生的
            // 文本会经 groupIndex 回挂到工具上方的旧 entry，被渲染在工具上方
            // （“文本→工具”错序：工具后文本永远在工具之上）。新 entry 排在工具行
            // 之后，与 TUI 的到达顺序语义对齐（文本1→工具→文本2）。
            const e: AssistantEntry = { kind: "assistant", id: nextEntryId(), rid, segments: [] };
            s.entries.push(e);
            s.groupIndex.set(rid, s.entries.length - 1);
            as = e;
            structural();
          }
          as.segments.push({ text: "", hasText: false, sealed: false, typing: true });
        }
        const seg = as.segments[as.segments.length - 1];
        const content = chunk.content || "";
        if (content) seg.hasText = true;
        seg.text += content;
        // 流式的一个 chunk 只写这一条 —— 视图因此只重渲染这一条（每条成本与条目数无关）
        touchEntry(as);
      }
    });
  }

  function handleDone(data: DoneData, sid?: string | null): void {
    mutate(() => {
      const s = st(sid);
      const rid = data.request_id;
      if (rid) {
        s.doneRids.add(rid);
        if (s.doneRids.size > 500) s.doneRids.clear(); // UUID 不复用，超限即清
        const entryIndex = s.groupIndex.get(rid);
        if (entryIndex !== undefined) {
          const entry = s.entries[entryIndex];
          if (entry && entry.kind === "assistant") {
            for (const seg of entry.segments) seg.typing = false;
            // 收尾帧带来的时刻写到**这一段回复的行**上 —— groupIndex[rid] 指的正是该 rid
            // 最后一个助手条目，工具把一轮回复切成多段时，时刻属于消息而非每段。
            // 帧不带时刻（取消/超轮次/出错，本就没有回复落盘）→ 行上留空。
            if (data.timestamp) entry.timestamp = data.timestamp;
            // 收尾同样只改这一条：封口（typing=false）+ 时刻
            touchEntry(entry);
          }
          s.groupIndex.delete(rid); // 渲染完成 → 移除映射（chat.js groupNodes.delete）
        }
      }
      // 工具调用次数上限中断（跨项目教训：截断的工作不提示 = 用户拿半成品）
      if (data.content && /exceeded/i.test(data.content) && /max|limit|round/i.test(data.content)) {
        s.entries.push({ kind: "system", id: nextEntryId(), text: t("chat.maxRoundsHint") });
        structural();
      }
    });
  }

  function handleToolStart(data: ToolStartData, sid?: string | null): void {
    mutate(() => {
      const s = st(sid);
      // rant 2026-11-30T16:45:44：一个 tool_call_id 只占一行。历史回放（historyReplay）
      // 与实时事件走的是同一套 handler，切进一个还在跑的会话时同一批 id 会再 start 一遍；
      // 此前这里只按「前一条是什么」决定合并，不认 id，于是直接 push 了第二行并把
      // toolRowIndex 改指到新行：旧行永远收不到自己的 end（一直停在「正在运行命令…」），
      // 新行收到 end（带耗时），屏幕上一对两行。认到已有行就地补缺，不再新建、不再重指索引。
      const existing = findRow(s, data.tool_call_id);
      if (existing) {
        let wrote = false;
        if (data.intent && !existing.row.intent) {
          existing.row.intent = data.intent;
          wrote = true;
        }
        if (data.arguments && !existing.row.arguments) {
          existing.row.arguments = data.arguments;
          wrote = true;
        }
        if (data.call_label && !existing.row.callLabel) {
          existing.row.callLabel = data.call_label;
          wrote = true;
        }
        // 已在跑的行保持 running：end 还没到，它确实还在跑。已 done/failed 的行不再翻回
        // running —— 同一个 id 的 end 已经落过，回放补不上任何东西。
        if (wrote) touchEntry(s.entries[existing.entry]);
        return;
      }
      const rid = data.request_id;
      if (rid) {
        let entryIndex = s.groupIndex.get(rid);
        let entry = entryIndex !== undefined ? s.entries[entryIndex] : undefined;
        // rant 2026-08-28T22:40:33：不再预建空 AssistantEntry。tool_start 不含任何文本，
        // 若在此建一个空 assistant 节点，它会固定在 entries 中被推到所有工具之前，
        // 后续 message_delta 经 groupIndex 找到这个空节点把文本塞进去 → 文本被渲染在
        // 工具上方（「文本 → 全部工具」）。文本只在真正的 message_delta 到达时
        // （handleDelta）才新建 AssistantEntry，使工具行按真实到达顺序进入 entries，
        // 顺序恢复为「工具1→工具2→…→文本」。
        if (entry && entry.kind === "assistant" && assistantHasText(entry)) {
          // rant 21:57:10：已有文本段之后来了工具 → 封存当前段
          const active = entry.segments[entry.segments.length - 1];
          active.sealed = true;
          // rant 21:09：已结束的文本段不再闪烁——封存时移除 typing
          active.typing = false;
          touchEntry(entry);
        }
      }
      const row: ToolRow = {
        callId: data.tool_call_id,
        toolName: data.tool_name,
        status: "running",
        intent: data.intent,
        arguments: data.arguments,
        // daemon 给什么就存什么，不数、不拼（rant 2026-10-20T12:22:21）。
        callLabel: data.call_label,
        // 起点同样是 daemon 给的（epoch 秒 → 毫秒）；客户端不自己取起点，否则屏幕上
        // 走着的数与结束时 daemon 报的数会是两段不同的区间（rant 2026-11-19T09:31:00）。
        startedAtMs: typeof data.started_at === "number" ? data.started_at * 1000 : undefined,
        outputExpanded: false,
        fullExpanded: false,
      };
      // rant 21:28:49：连续工具合并 —— 最后条目判定
      // 1) 前一个条目是一条工具行（不论它是否还在跑）→ 新建 .tool-group，把旧行移入 rows，新行也入 rows。
      //    「已完成」这个前提曾经写成 `.tool-row:not(.running)`，串行执行时它等价于「有一条工具行」；
      //    batch_num 让同批的调用几乎同时开始（多个 tool_start 抢在任何一个 tool_end 之前），
      //    于是每一行都是 running，组永远建不起来，屏幕变成一长串平铺的行（宿主 2026-12-15）
      // 2) 已是 .tool-group → 新行直接入其 rows（**不**动展开状态：组收起时新工具也留在
      //    收起里；展开只由宿主点 bar 决定，rant 2026-10-17T19:23:08）
      // 3) 其他（文本/用户消息/无条目）→ 独立 .tool-row（文本穿插不合并）
      const last = s.entries[s.entries.length - 1];
      if (last && last.kind === "tool-row") {
        const group: ToolGroup = {
          rows: [last.row, row],
          // #2980：新组默认**收起**。此前写死 `false`，于是跑过十几个工具的会话就是十几行
          // 竖在屏幕上；宿主要先看见「几次调用、多久、最后一条是什么」，要细节时再点开。
          // 收起状态此后仍然只由点击改变（rant 2026-10-17T19:23:08），边界不翻转。
          collapsed: true,
          barHidden: true,
          summary: null,
        };
        s.entries[s.entries.length - 1] = { kind: "tool-group", id: nextEntryId(), group };
        structural();
        s.toolRowIndex.set(last.row.callId, { entry: s.entries.length - 1, row: 0 });
        s.toolRowIndex.set(row.callId, { entry: s.entries.length - 1, row: 1 });
        updateToolGroup(group);
      } else if (last && last.kind === "tool-group") {
        const g = last.group;
        g.rows.push(row);
        touchEntry(last);
        // 不展开、不收起了：宿主收起过的组，新工具也保持收起（rant 2026-10-17T19:23:08）。
        // 正在跑的那一行如果要一直看得见，那是另一条"常显"行的事，不是把上面的行翻开的理由。
        s.toolRowIndex.set(row.callId, { entry: s.entries.length - 1, row: g.rows.length - 1 });
        updateToolGroup(g);
      } else {
        s.entries.push({ kind: "tool-row", id: nextEntryId(), row });
        s.toolRowIndex.set(row.callId, { entry: s.entries.length - 1, row: null });
        structural();
      }
    });
  }

  function handleToolEnd(data: ToolEndData, sid?: string | null): void {
    mutate(() => {
      const s = st(sid);
      const found = findRow(s, data.tool_call_id);
      if (!found) return;
      const ok = !data.error;
      found.row.status = ok ? "done" : "failed";
      // rant 21:08：spinner 停止（数据层 = status 切换）。耗时不再看 ok：daemon 量的是
      // 「这次调用花了多久」，成与败都量、都发，客户端扔掉它只会让失败的那条行少一段
      // 宿主想看的信息（宿主 2026-12-07）。
      if (data.elapsed !== undefined) found.row.elapsed = data.elapsed;
      if (data.content) found.row.content = data.content;
      // 该行在合并组内 → 更新组摘要（数量 + 总耗时）与收起状态
      if (found.rowIdx !== null) {
        const entry = s.entries[found.entry];
        if (entry && entry.kind === "tool-group") updateToolGroup(entry.group);
      }
      // 状态 / 耗时 / 输出都写在这一条上：只让它重渲染
      touchEntry(s.entries[found.entry]);
    });
  }

  function clearTyping(sid?: string | null): void {
    mutate(() => {
      const s = st(sid);
      for (const e of s.entries) {
        if (e.kind === "assistant") {
          for (const seg of e.segments) seg.typing = false;
          touchEntry(e);
        }
      }
    });
  }

  /**
   * 这一会话的流断了（`disconnected` 帧）：还在跑的工具行不会再有 `tool_end`，把它们的
   * 状态从 `running` 挪到 `interrupted`（issue #3492）。`running` 是屏幕上唯一还在转的
   * 东西，流一断它就成了一句已经停止的谎。`done` / `failed` 的行不动 —— 它们的结果已经
   * 落过。耗时也不在这里补写：daemon 没量过这一段，客户端推算的值只活在运行期间
   * （rant 2026-11-19T09:31:00），硬填一个数就是把没量过的说成量过的。
   */
  function interruptRunningTools(sid?: string | null): void {
    mutate(() => {
      const s = st(sid);
      for (const e of s.entries) {
        if (e.kind === "tool-row") {
          if (e.row.status !== "running") continue;
          e.row.status = "interrupted";
          touchEntry(e);
        } else if (e.kind === "tool-group") {
          let hit = false;
          for (const row of e.group.rows) {
            if (row.status !== "running") continue;
            row.status = "interrupted";
            hit = true;
          }
          if (!hit) continue;
          updateToolGroup(e.group);
          touchEntry(e);
        }
      }
    });
  }

  function clear(sid?: string | null): void {
    mutate(() => {
      const s = st(sid);
      // 清空消息但保留容器（app.js 的 .session-header 属组件层 DOM，不在此模型内）
      s.entries = [];
      s.groupIndex.clear();
      s.toolRowIndex.clear();
      s.doneRids.clear();
      s.loadBar = null;
      structural();
    });
  }

  return {
    subscribe: (listener) => {
      listeners.add(listener);
      return () => {
        listeners.delete(listener);
      };
    },
    getVersion: () => version,
    getStructureVersion: () => structureVersion,
    getEntryVersion: (id) => entryVersions.get(id) ?? 0,
    subscribeEntry: (id, listener) => {
      let bucket = entryListeners.get(id);
      if (!bucket) {
        bucket = new Set();
        entryListeners.set(id, bucket);
      }
      const set = bucket;
      set.add(listener);
      return () => {
        set.delete(listener);
        // 空桶回收：条目被清掉的会话不能让监听器表无限长
        if (!set.size && entryListeners.get(id) === set) entryListeners.delete(id);
      };
    },
    subscribeDraft: (listener) => {
      draftListeners.add(listener);
      return () => {
        draftListeners.delete(listener);
      };
    },
    getDraftVersion: () => draftVersion,
    registerSession: (sid) => {
      st(sid);
    },
    unregisterSession: (sid) => {
      mutate(() => {
        sessions.delete(key(sid));
      });
    },
    st,
    getEntries: (sid) => st(sid).entries,
    getLoadBar: (sid) => st(sid).loadBar,
    getPrepends: (sid) => st(sid).prepends,
    getComposerDraft: (sid) => st(sid).draft,
    getComposerAttachments: (sid) => st(sid).attachments,
    handleDelta,
    handleDone,
    handleToolStart,
    handleToolEnd,
    clearTyping,
    interruptRunningTools,
    clear,
    addUserMessage: (text, sid, meta) => {
      mutate(() => {
        const entry: UserEntry = { kind: "user", id: nextEntryId(), text };
        if (meta?.requestId) entry.rid = meta.requestId;
        if (meta?.timestamp) entry.timestamp = meta.timestamp;
        if (meta?.images?.length) entry.images = meta.images;
        st(sid).entries.push(entry);
        structural();
      });
    },
    stampUserMessage: (rid, timestamp, sid) => {
      if (!rid || !timestamp) return false;
      const s = st(sid);
      // 从后往前找：同一个 rid 只可能有一行，但重发过的行可能重复，取最近的那一行。
      for (let i = s.entries.length - 1; i >= 0; i--) {
        const e = s.entries[i];
        if (e.kind === "user" && e.rid === rid) {
          mutate(() => {
            e.timestamp = timestamp;
            touchEntry(e);
          });
          return true;
        }
      }
      // 找不到就不动：`st(sid)` 已经在上面建过桶，不该为了补一个时刻而触发一次渲染。
      return false;
    },
    setQueuedPosition: (rid, position, sid) => {
      if (!rid) return;
      const s = st(sid);
      for (let i = s.entries.length - 1; i >= 0; i--) {
        const e = s.entries[i];
        if (e.kind !== "user" || e.rid !== rid) continue;
        mutate(() => {
          if (position === null) delete e.queuedPosition;
          else e.queuedPosition = position;
          touchEntry(e);
        });
        return;
      }
    },
    clearQueuedMarkers: (sid) => {
      const s = st(sid);
      // 先看有没有要清的：这个方法会在每次断连、每帧整队丢弃时被调用，而没有标记是常态。
      // 空跑一次 `mutate` 会把版本推上去，聊天区就为一次「什么也没改」整片重渲染。
      if (!s.entries.some((e) => e.kind === "user" && e.queuedPosition !== undefined)) return;
      mutate(() => {
        for (const e of s.entries) {
          if (e.kind === "user" && e.queuedPosition !== undefined) {
            delete e.queuedPosition;
            touchEntry(e);
          }
        }
      });
    },
    getInbox: (sid) => st(sid).inbox,
    setInbox: (queue, sid) => {
      // `undefined` 是「这一帧没说」（旧 daemon 不带 queue），照空数组处理会抹掉屏幕上
      // 真实的排队标记 —— 与 `applyQueue` 同一条规则。
      if (!Array.isArray(queue)) return;
      const s = st(sid);
      mutate(() => {
        const next: InboxItem[] = [];
        for (const item of queue) {
          if (!item || typeof item.request_id !== "string" || !item.request_id) continue;
          next.push({
            request_id: item.request_id,
            position:
              typeof item.position === "number" && Number.isFinite(item.position)
                ? item.position
                : next.length + 1,
            ...(typeof item.preview === "string" ? { preview: item.preview } : {}),
          });
        }
        s.inbox = next;
        // 标记是目标状态，不是增量：谁在数组里就标上它给的那一位，不在的清掉。自己
        // 「把后面的位置减一」是同一个问题的第二个答案，两个答案里总有一个会先错。
        const wanted = new Map(next.map((it) => [it.request_id, it.position]));
        for (const e of s.entries) {
          if (e.kind !== "user") continue;
          const pos = e.rid ? wanted.get(e.rid) : undefined;
          if (pos === undefined) {
            if (e.queuedPosition !== undefined) {
              delete e.queuedPosition;
              touchEntry(e);
            }
          } else if (e.queuedPosition !== pos) {
            e.queuedPosition = pos;
            touchEntry(e);
          }
        }
      });
    },
    localizeAssistantImages: (rid, mapping, sid) => {
      if (!mapping || Object.keys(mapping).length === 0) return false;
      const s = st(sid);
      const hits: Array<{ entry: AssistantEntry; seg: AssistantSegment; next: string }> = [];
      for (const e of s.entries) {
        if (e.kind !== "assistant") continue;
        // `rid` 缺席（cancelled 帧不带它）就扫这个会话的每一条助手条目。
        if (rid && e.rid !== rid) continue;
        for (const seg of e.segments) {
          const next = rewriteImagePaths(seg.text, mapping);
          if (next !== seg.text) hits.push({ entry: e, seg, next });
        }
      }
      if (hits.length === 0) return false;
      mutate(() => {
        for (const hit of hits) {
          hit.seg.text = hit.next;
          touchEntry(hit.entry);
        }
      });
      return true;
    },
    localizeUserImages: (rid, mapping, sid) => {
      if (!rid || !mapping || Object.keys(mapping).length === 0) return false;
      const s = st(sid);
      const entry = [...s.entries]
        .reverse()
        .find((e): e is UserEntry => e.kind === "user" && e.rid === rid);
      if (!entry) return false;
      const nextText = rewriteImagePaths(entry.text, mapping);
      let imagesChanged = false;
      const nextImages = Array.isArray(entry.images)
        ? entry.images.map((image) => {
            const p = image && typeof image.path === "string" ? image.path : "";
            const local = p && Object.prototype.hasOwnProperty.call(mapping, p) ? mapping[p] : "";
            if (!local) return image;
            imagesChanged = true;
            return { ...image, path: local };
          })
        : undefined;
      if (nextText === entry.text && !imagesChanged) return false;
      mutate(() => {
        entry.text = nextText;
        if (imagesChanged && nextImages) entry.images = nextImages;
        touchEntry(entry);
      });
      return true;
    },
    addSystemMessage: (text, sid) => {
      mutate(() => {
        st(sid).entries.push({ kind: "system", id: nextEntryId(), text });
        structural();
      });
    },
    prependEntries: (entries, sid) => {
      mutate(() => {
        const s = st(sid);
        if (!entries.length) return;
        s.prepends++;
        shiftIndexes(s, entries.length);
        s.entries.unshift(...entries);
        structural();
      });
    },
    setLoadBar: (text, sid) => {
      mutate(() => {
        st(sid).loadBar = text;
        structural();
      });
    },
    setComposerDraft: (text, sid) => {
      // #1100 次要项：草稿写走独立通道，不 bump 主版本 → 打字不重渲染 TranscriptView
      mutateDraft(() => {
        st(sid).draft = text;
      });
    },
    setComposerAttachments: (items, sid) => {
      // 与草稿同键，但不进通知通道：读这份登记的是 Composer 自己，它手上就是这份 state
      const s = st(sid);
      s.attachments = { images: items.images, files: items.files };
    },
    toggleRowOutput: (sid, callId) => {
      mutate(() => {
        const s = st(sid);
        const found = findRow(s, callId);
        if (found) {
          found.row.outputExpanded = !found.row.outputExpanded;
          // 展开的是这一行所在的条目：只让它重渲染
          touchEntry(s.entries[found.entry]);
        }
      });
    },
    expandRowContent: (sid, callId) => {
      mutate(() => {
        const s = st(sid);
        const found = findRow(s, callId);
        if (found) {
          found.row.fullExpanded = true;
          touchEntry(s.entries[found.entry]);
        }
      });
    },
    toggleGroup: (sid, entryIndex) => {
      mutate(() => {
        const entry = st(sid).entries[entryIndex];
        if (!entry || entry.kind !== "tool-group") return;
        // 唯一会改变展开状态的地方（rant 2026-10-17T19:23:08）：一个布尔量，一个写入点。
        entry.group.collapsed = !entry.group.collapsed;
        touchEntry(entry);
      });
    },
  };
}
