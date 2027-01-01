/**
 * workspaceView.ts — 工作区面板纯逻辑（Batch 3 WorkspaceView slice）。
 * 从 vanilla `js/dialogs.js`（renderProjectList / renderTaskList / renderRantList /
 * formatCountdown / formatRelativeTime / preprocessRantMarkdown）迁移为纯函数。
 *
 * - 无 DOM / 无 daemon 依赖（Batch 5 接线）；t 注入 i18n 翻译函数
 * - 类名与 vanilla CSS 一致（.task-row/.task-badge/.task-hint/.rant-*），Batch 5 复用
 */

export type RantFilter = "" | "pending" | "in_progress" | "completed";

export interface RantRec {
  timestamp?: string;
  agent?: string;
  status?: string;
  progress?: string | null;
  message?: string;
}

export interface AgentRec {
  name?: string;
  path?: string;
  latest_session_at?: string | null;
}

/**
 * 一个调度窗口（issue #2490）：daemon 的 `schedule` 字段逐字原样。
 * 全部本地时间；`days` 可省略＝每天；`from`/`to` 为 `HH:MM`（允许 24:00）。
 */
export interface ScheduleWindow {
  days?: string;
  from: string;
  to: string;
  interval: number;
}

export interface TaskRec {
  name?: string;
  type?: string;
  running?: boolean;
  started_at?: number | null;
  next_run_in_seconds?: number | null;
  enabled?: boolean;
  interval?: number | null;
  last_run_at?: string | null;
  saturation?: { heartbeat_active?: boolean; heartbeat_interval?: number } | null;
  config?: { agent?: string; repo?: string; sandbox?: string } | null;
  /** 分时段频次窗口；缺省＝全天单一 `interval`（`list_tasks()` 逐字回报） */
  schedule?: ScheduleWindow[] | null;
  /** 任务面板「打开会话」所需字段（daemon TaskHandler.status() 返回，vanilla #924 迁移时丢失） */
  session_id?: string;
  agent?: string;
  agent_path?: string;
}

export type TFunc = (key: string, vars?: Record<string, unknown>) => string;

/* ── 时间工具 ─────────────────────────────────────────────── */

/** 倒计时格式化（vanilla formatCountdown）：≤60s "43s"；≤1h "1m23s"；>1h "1h05m"；负数钳制 0 */
export function formatCountdown(totalSeconds: number | null | undefined): string {
  const s = Math.max(0, Math.floor(Number(totalSeconds) || 0));
  if (s < 60) return `${s}s`;
  if (s < 3600) {
    const m = Math.floor(s / 60);
    const sec = s % 60;
    return `${m}m${String(sec).padStart(2, "0")}s`;
  }
  const h = Math.floor(s / 3600);
  const m = Math.floor((s % 3600) / 60);
  return `${h}h${String(m).padStart(2, "0")}m`;
}

/** 相对时间（vanilla formatRelativeTime）："5s ago / 5m ago / 3h ago / 2d ago"；非法输入回退原文 */
export function formatRelativeTime(isoStr?: string | null): string {
  if (!isoStr) return "";
  const t = Date.parse(isoStr);
  if (Number.isNaN(t)) return String(isoStr);
  const diffSec = Math.max(0, Math.floor((Date.now() - t) / 1000));
  if (diffSec < 60) return `${diffSec}s ago`;
  if (diffSec < 3600) return `${Math.floor(diffSec / 60)}m ago`;
  if (diffSec < 86400) return `${Math.floor(diffSec / 3600)}h ago`;
  return `${Math.floor(diffSec / 86400)}d ago`;
}

/** 项目行"最近活跃"（vanilla relTime）：ISO → "刚刚 / {n} 分钟前 / {n} 小时前 / {n} 天前"（走 i18n） */
export function relTime(iso?: string | null, t?: TFunc): string {
  if (!iso) return "";
  const then = new Date(iso).getTime();
  if (Number.isNaN(then)) return "";
  const diffMin = Math.floor((Date.now() - then) / 60000);
  const tr = t || ((k: string) => k);
  if (diffMin < 1) return tr("relTime.justNow");
  if (diffMin < 60) return tr("relTime.minutesAgo", { n: diffMin });
  const hrs = Math.floor(diffMin / 60);
  if (hrs < 24) return tr("relTime.hoursAgo", { n: hrs });
  const days = Math.floor(hrs / 24);
  return tr("relTime.daysAgo", { n: days });
}

/** Rant 时间列：ISO → "YYYY-MM-DD HH:MM"（slice 16 + T→空格；缺失 "—"） */
export function rantTimestamp(ts?: string | null): string {
  if (!ts) return "—";
  const s = String(ts).slice(0, 16).replace("T", " ");
  return s || "—";
}

/* ── 定时消息行（宿主 2027-01-01）───────────────────────────── */

/** 一条定时规则：`scheduled_messages.RULE_FIELDS` 的三个字段，都可缺。 */
export interface ScheduledRule {
  start?: string;
  end?: string;
  cron?: string;
}

/** 本机排着的一条定时消息（daemon `scheduled_list` 的一行）。 */
export interface ScheduledRec {
  schedule_id?: string;
  session_id?: string;
  /** 目标会话的标题（daemon 读那条会话的 meta.json）；空 ⇒ 这一行没有标题 */
  session_title?: string;
  /** 目标会话是否还在这台机器上：false 的排程到点会被跳过，宿主该看见 */
  session_found?: boolean;
  sender?: string;
  message?: string;
  rules?: ScheduledRule[] | null;
  tz_offset?: string;
  next_at?: string;
  created_at?: string;
}

/** 一条规则的文字：`cron` 原样，`start`/`end` 写成 `起 → 止`；空规则 "—"。 */
export function scheduledRuleText(rule: ScheduledRule): string {
  const parts: string[] = [];
  if (rule.cron) parts.push(`cron ${rule.cron}`);
  const start = rule.start ? rantTimestamp(rule.start) : "";
  const end = rule.end ? rantTimestamp(rule.end) : "";
  if (start && end) parts.push(`${start} → ${end}`);
  else if (start) parts.push(start);
  else if (end) parts.push(`→ ${end}`);
  return parts.join(" · ") || "—";
}

/** 规则列：多条规则用 ` ; ` 连起来；没有规则 "—"。 */
export function scheduledRulesText(rules?: ScheduledRule[] | null): string {
  const parts = (rules || []).map(scheduledRuleText).filter((s) => s && s !== "—");
  return parts.length ? parts.join(" ; ") : "—";
}

/** 一条定时消息正文的开头：空白归一，超过 60 字截断加省略号，空 "—"。 */
export function scheduledHead(message?: string | null): string {
  const body = String(message || "").replace(/\s+/g, " ").trim();
  if (!body) return "—";
  return body.length > 60 ? `${body.slice(0, 60)}…` : body;
}

/** 目标会话列：有标题用标题，没有退回 session_id；会话已不在这台机器就说明它。 */
export function scheduledTargetText(rec: ScheduledRec, t?: TFunc): string {
  const named = rec.session_title || rec.session_id || "—";
  if (rec.session_found === false) {
    const tr = t || ((k: string) => k);
    return `${named} · ${tr("scheduled.sessionGone")}`;
  }
  return named;
}

/* ── Rant 行工具 ─────────────────────────────────────────── */

/** 内容列摘要的长度上限：超出即截断并加省略号（issue #3015） */
const RANT_SUMMARY_MAX = 60;

/** 行内 markdown 记号全部去掉：链接只留文字、行内代码去反引号、强调记号去掉，空白归一成单个空格 */
function plainInline(line: string): string {
  return line
    .replace(/^#{1,6}\s+/, "") // 标题记号
    .replace(/^(?:[-*+]\s+|>\s?|\d+[.)]\s+)+/, "") // 列表与引用记号（后有空白，才不误伤 **加粗**）
    .replace(/!?\[([^\]]*)\]\([^)]*\)/g, "$1") // 链接与图片只留文字
    .replace(/`+([^`]*)`+/g, "$1") // 行内代码
    .replace(/(\*\*|__)(.*?)\1/g, "$2") // 加粗
    .replace(/(\*|_)(.*?)\1/g, "$2") // 斜体
    .replace(/~~(.*?)~~/g, "$1") // 删除线
    .replace(/\s+/g, " ")
    .trim();
}

/**
 * 内容列摘要（issue #3015）：首行是一级标题就用这个标题，否则跳过二级及更深的节标题、取第一段正文；
 * 全篇只有节标题时退回第一个节标题的文字；去掉行内 markdown 记号，按 60 字截断加省略号；缺失 "—"。
 *
 * 列里显示的必须是这一条在说什么。取「文档第一行」时，按本仓四段式写的 rant 首行都是「## 要什么」，
 * 列表里好几条长得一模一样，展开才能分辨。
 */
export function rantSummary(message?: string | null): string {
  const lines = String(message || "")
    .split("\n")
    .map((line) => line.trim())
    .filter((line) => line !== "");
  if (!lines.length) return "—";
  const isSectionHeading = (line: string) => /^#{2,6}\s+/.test(line);
  let picked: string;
  if (/^#\s+/.test(lines[0])) {
    picked = lines[0];
  } else {
    // 二级及更深的节标题不是正文：跳过它们，取第一段正文；一个正文行都没有时退回第一个节标题。
    picked = lines.find((line) => !isSectionHeading(line)) ?? lines[0];
  }
  const text = plainInline(picked);
  if (!text) return "—";
  return text.length > RANT_SUMMARY_MAX ? `${text.slice(0, RANT_SUMMARY_MAX)}…` : text;
}

export interface RantStatusMeta {
  text: string;
  badgeCls: string;
}

/** 状态徽标三态（completed 绿 / in_progress 琥珀 / pending 灰），文案走 i18n */
export function rantStatusMeta(status?: string | null, t?: TFunc): RantStatusMeta {
  const st = status || "pending";
  const tr = t || ((k: string) => k);
  if (st === "completed") return { text: tr("rants.statusCompleted"), badgeCls: "badge-done" };
  if (st === "in_progress") return { text: tr("rants.statusInProgress"), badgeCls: "badge-warn" };
  return { text: tr("rants.statusPending"), badgeCls: "badge-muted" };
}

/** 【xxx】段标记 → #### 标题（vanilla preprocessRantMarkdown）：仅短行（≤60 字符），原文保留 */
export function preprocessRantMarkdown(text?: string | null): string {
  if (!text) return text || "";
  return String(text).split("\n").map((line) => {
    const t = line.trim();
    if (/^【[^】]{1,24}】/.test(t) && t.length <= 60) return `#### ${t}`;
    return line;
  }).join("\n");
}

/* ── 项目面板工具 ────────────────────────────────────────── */

/** auto_evolve 徽标集合：tasks.yml 中 config.agent 与项目名相同（含 evolution 类型） */
export function buildEvolveAgents(tasks: TaskRec[] | null | undefined): Set<string> {
  const set = new Set<string>();
  for (const t of tasks || []) {
    const proj = t?.config?.agent;
    if (proj) set.add(proj);
  }
  return set;
}

/** 项目行 hint：路径 + 相对活跃时间（join " · "） */
export function projectHint(p: AgentRec, t?: TFunc): string {
  const parts: string[] = [];
  if (p.path) parts.push(p.path);
  const act = relTime(p.latest_session_at, t);
  if (act) parts.push(act);
  return parts.join(" · ");
}

/* ── 任务面板工具 ────────────────────────────────────────── */

export interface TaskBadge {
  cls: string;
  text: string;
  /** 倒计时/时长显示（可选） */
  countdown?: string;
}

/**
 * 任务行状态徽标：running → 运行中；next_run → 待运行+倒计时；enabled → 待调度；否则无徽标。
 * `now` 可注入（测试用；默认 Date.now()）。running 时长 = now − started_at（秒），
 * 不再硬编码 0s（评审 #1008 发现：vanilla 每帧 tick 实时时长，静态 0s 是回归）。
 */
export function taskStatusBadge(t: TaskRec, tFn?: TFunc, now: number = Date.now()): TaskBadge | null {
  const tr = tFn || ((k: string) => k);
  if (t.running) {
    const b: TaskBadge = { cls: "task-running-badge", text: tr("app.taskRunningBadge") };
    if (t.started_at != null) {
      const elapsed = Math.max(0, Math.floor(now / 1000 - Number(t.started_at)));
      b.countdown = tr("app.taskRunningDuration", { n: formatCountdown(elapsed) });
    }
    return b;
  }
  if (t.next_run_in_seconds != null) {
    return {
      cls: "task-pending-badge",
      text: tr("app.taskPendingBadge"),
      countdown: tr("app.taskNextRun", { n: formatCountdown(t.next_run_in_seconds) }),
    };
  }
  if (t.enabled !== false) {
    return { cls: "task-idle-badge", text: tr("app.taskIdleBadge") };
  }
  return null;
}

/** 任务行 hint：项目 / 间隔 / 已停用（join " · "） */
export function taskHint(t: TaskRec, tFn?: TFunc): string {
  const tr = tFn || ((k: string) => k);
  const parts: string[] = [];
  if (t.config?.agent) parts.push(t.config.agent);
  if (t.interval != null) parts.push(tr("app.taskInterval", { n: t.interval }));
  if (t.enabled === false) parts.push(tr("app.taskDisabled"));
  return parts.join(" · ");
}

export interface TaskMeta {
  key: string;
  text: string;
  badgeCls?: string;
}

/** 任务行 meta：上次运行（相对时间）+ 降频标识（只认 heartbeat_active） */
export function taskMeta(t: TaskRec, tFn?: TFunc): TaskMeta[] {
  const tr = tFn || ((k: string) => k);
  const out: TaskMeta[] = [];
  if (t.last_run_at) {
    out.push({ key: "lastRun", text: tr("app.taskLastRun", { n: formatRelativeTime(t.last_run_at) }) });
  } else {
    out.push({ key: "noRunYet", text: tr("app.taskNoRunYet") });
  }
  const sat = t.saturation;
  if (sat && sat.heartbeat_active) {
    out.push({
      key: "throttled",
      text: tr("app.taskThrottled", { m: formatCountdown(sat.heartbeat_interval) }),
      badgeCls: "task-saturation-badge",
    });
  }
  return out;
}
