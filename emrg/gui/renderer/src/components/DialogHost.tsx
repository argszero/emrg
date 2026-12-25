import { forwardRef, useEffect, useImperativeHandle, useReducer, useState } from "react";
import { useI18n } from "../lib/i18n";
import { COMMANDS, hintText, usageText } from "../lib/commands";
import { helpRows, type MemoryRow, type SkillRow, type SkillShadowRow } from "../lib/dialogLists";
import { rewindPointRow, type RewindPoint } from "../lib/rewind";
import {
  isProtectedAgent,
  agentRowView,
  sessionRowView,
  type AgentRow,
  type SessionRow,
} from "../lib/openSession";
import { dialogReducer, initialDialogState } from "../lib/dialog";
import type { TranscriptStore } from "../lib/transcript";
import type { DaemonAppState, SessionSummary } from "../lib/daemonBridge";
import { ConfirmDialog } from "./ConfirmDialog";
import { RenameDialog } from "./RenameDialog";
import { HelpDialog } from "./HelpDialog";
import { MemoryDialog, type MemoryDetailView } from "./MemoryDialog";
import { SkillsDialog } from "./SkillsDialog";
import { RewindDialog } from "./RewindDialog";
import { OpenSessionDialog, type OpenSessionStep } from "./OpenSessionDialog";
import { NewSessionDialog } from "./NewSessionDialog";
import { SandboxRootsDialog } from "./SandboxRootsDialog";

/**
 * DialogHost — Batch 5 slice 4：对话框宿主 + /指令路由落地层。
 *
 * 职责（镜像 vanilla `js/dialogs.js` + `app.js handleCommand`）：
 * - 持有全部对话框的打开状态与列表数据（help/memory/skills/rewind/rename/confirm/
 *   open-session/new-session），数据经 window.emrg 加载（构造注入的组件只收 props，
 *   本层是唯一接线方）；
 * - 经 forwardRef 暴露命令式句柄 DialogHostHandle，Shell 的 onCommand 路由到这里
 *   （/help /memory /skills /rewind /rename /delete /sessions /open /resume +
 *   直接执行类 /clear /compact /version /image）；
 * - 需要会话的指令在无激活会话时经 transcript.addSystemMessage 提示（vanilla
 *   app.needSession 语义）。
 *
 * 降级：window.emrg 缺失（jsdom / 未接 preload）时对话框不崩溃——数据加载为 no-op，
 * 直接类指令（/version /image）仍可在 transcript 中给出反馈。
 */

/** DialogHost 用到的 preload 桥方法（与 preload.js 的 52 通道子集对齐） */
interface EmrgBridge {
  listAgents(): Promise<AgentRow[]>;
  listAgentSessions(p: { projectPath: string }): Promise<{ sessions: SessionRow[] }>;
  newSession(p: { projectPath: string }): Promise<{ session_id: string }>;
  pickAgentDir(): Promise<{ path?: string } | null>;
  /** 额外可写根的系统选择器（rant 2026-11-20T10:13:12）：只取一条路径，不写盘、不发命令。 */
  pickSandboxRoot(): Promise<string | null>;
  registerAgent(p: { path: string }): Promise<{ ok: boolean; path: string }>;
  switchSession(p: { sessionId: string }): Promise<unknown>;
  deleteSession(p: { sessionId: string }): Promise<unknown>;
  renameSession(p: { sessionId: string; title: string }): Promise<unknown>;
  clearSession(p: { sessionId: string }): Promise<unknown>;
  compactSession(p: { sessionId: string }): Promise<unknown>;
  listHistory(p: { sessionId: string }): Promise<{ messages: RewindPoint[]; hasMore?: boolean }>;
  rewindSession(p: { sessionId: string; recordIndex: number }): Promise<unknown>;
  listMemories(p: { scope: "session" | "agent"; sessionId?: string }): Promise<MemoryRow[]>;
  readMemory(p: { memoryId: string; scope: "session" | "agent"; sessionId?: string }): Promise<{
    id?: string;
    title?: string;
    content?: string;
  }>;
  listSkills(p?: { sessionId?: string | null }): Promise<{
    skills: SkillRow[];
    shadows: SkillShadowRow[];
  }>;
  removeAgent(p: { name: string; path: string }): Promise<{ ok: boolean; error?: string }>;
}

function bridge(): EmrgBridge | undefined {
  return (window as unknown as { emrg?: EmrgBridge }).emrg;
}

/** 列表式对话框（各自持有 open 布尔 + 数据加载 effect） */
type ListDialogKind = "help" | "memory" | "skills" | "rewind" | "sessions" | "newSession" | "sandboxRoots";
type ListDialogOpen = Record<ListDialogKind, boolean>;

const CLOSED: ListDialogOpen = {
  help: false,
  memory: false,
  skills: false,
  rewind: false,
  sessions: false,
  newSession: false,
  sandboxRoots: false,
};

export interface DialogHostProps {
  /** 激活会话（null = 未激活） */
  sid: string | null;
  /** 已知会话列表（重命名当前标题用；bridge.store.sessions） */
  sessions: SessionSummary[];
  /** 聊天状态机（无会话提示 / /clear /compact 系统消息） */
  transcript: TranscriptStore;
  /** 应用级状态（/version 的版本/实例/模型/进化次数） */
  appState: DaemonAppState;
  /** 会话切换（Shell setActiveSid；删除激活会话时传 null 让 Shell 自动选相邻） */
  onSwitchSession: (sid: string | null) => void;
  /**
   * 会话额外可写根的 add / remove / list（rant 2026-10-09T09:43:39, GUI half）。
   *
   * Shell 把它接到 `bridge.setSandboxRoots` —— 与 `setSandbox` 同一条路：本层只上报
   * 意图，daemon 按当前档位裁定路径、落盘并回 `sandbox_roots` 帧，列表由那份帧渲染。
   * 未接线（单测 / 无 preload）时为 undefined：对话框仍可打开并显示「未知」，
   * 只是发不出命令。
   */
  onSandboxRootsOp?: (op: "add" | "remove" | "list", path: string) => void;
  /**
   * `/rewind` 选中某一条之后，把那条的**原文**交给输入框（issue #2384）。
   *
   * 回退本身走 `rewindSession`，历史由 daemon 改写、转录由 Shell 依据广播重建；这里
   * 交上去的只是文字。之所以在对话框这一层取：选中项与它的 `content` 只在这里同时
   * 可见，行里显示的是被截断的 `preview`，用它回填会把一条长消息截成 60 字。未接线
   * （单测 / 无 preload）时为 undefined：回退照常生效，只是不回填。
   */
  onRewindPicked?: (text: string) => void;
  /**
   * 会话行右键的「打开终端」（docs/20261225-终端.html §02）。对话框这一层只负责先把
   * 自己关上再交出去：终端面板在主列里，开着对话框看不到它。
   */
  onOpenTerminal?: (sid: string) => void;
}

export interface DialogHostHandle {
  openHelp(): void;
  openMemory(scopeArg?: string): void;
  openSkills(): void;
  openRewind(): void;
  openRename(sid?: string): void;
  /** `/rename <标题>`：有参数就地改名，不弹面板 */
  renameNow(title: string): void | Promise<void>;
  openDelete(sid?: string): void;
  openSessions(): void;
  openNewSession(): void;
  /**
   * /sandbox [add|remove <路径> | list]（rant 2026-10-09T09:43:39, GUI half）。
   *
   * 无参或 `list` → 打开对话框（打开即向 daemon 要一次 list）；`add`/`remove` 带路径
   * → 直接发那一次写；其余 → 一行用法提示。TUI 的 `/sandbox <mode>` 在 GUI 里不另开一条
   * 命令：档位在这里是输入框上方那三个按钮，再加一条同名命令只会让两条路各说各话。
   */
  openSandbox(args: string[]): void;
  /** /resume <id>：直接切换会话 */
  resumeSession(sid: string): void;
  /** /clear /compact /version /image：无需对话框的直接执行类指令 */
  runDirect(cmd: string, args: string[]): Promise<void>;
}

export const DialogHost = forwardRef<DialogHostHandle, DialogHostProps>(function DialogHost(
  { sid, sessions, transcript, appState, onSwitchSession, onSandboxRootsOp, onRewindPicked, onOpenTerminal },
  ref,
) {
  const { t } = useI18n();
  // confirm/rename 走 lib/dialog 的 reducer（vanilla showConfirm/showRename 请求槽）
  const [dialogState, dispatch] = useReducer(dialogReducer, initialDialogState);
  const [listDialog, setListDialog] = useState<ListDialogOpen>(CLOSED);
  const [memoryScope, setMemoryScope] = useState<"session" | "agent">("agent");

  // 列表数据（null = loading）
  const [agents, setAgents] = useState<AgentRow[] | null>(null);
  const [openStep, setOpenStep] = useState<OpenSessionStep>("agents");
  const [openSessions, setOpenSessions] = useState<SessionRow[] | null>(null);
  const [openProjectName, setOpenProjectName] = useState("");
  const [sessionsError, setSessionsError] = useState<string | null>(null);
  const [memories, setMemories] = useState<MemoryRow[] | null>(null);
  const [memoryDetail, setMemoryDetail] = useState<MemoryDetailView | null>(null);
  const [memoryError, setMemoryError] = useState<string | null>(null);
  const [skills, setSkills] = useState<SkillRow[] | null>(null);
  const [skillsError, setSkillsError] = useState<string | null>(null);
  const [skillShadows, setSkillShadows] = useState<SkillShadowRow[]>([]);
  const [points, setPoints] = useState<RewindPoint[] | null>(null);
  const [rewindError, setRewindError] = useState<string | null>(null);

  const openDialog = (kind: ListDialogKind) => setListDialog((s) => ({ ...s, [kind]: true }));
  const closeDialog = (kind: ListDialogKind) => setListDialog((s) => ({ ...s, [kind]: false }));

  /** 无激活会话 → 系统提示并返回 false（vanilla needSession 守卫） */
  function needSession(): boolean {
    if (sid) return true;
    transcript.addSystemMessage(t("app.needSession"), sid);
    return false;
  }

  // ── 数据加载（打开即拉取；bridge 缺失时 no-op 降级） ──

  // agents：open-session / new-session 共用
  useEffect(() => {
    if (!listDialog.sessions && !listDialog.newSession) return;
    const b = bridge();
    if (!b) return;
    let cancelled = false;
    setAgents(null);
    setSessionsError(null);
    b.listAgents()
      .then((rows) => {
        if (!cancelled) setAgents(rows);
      })
      .catch((e) => {
        if (!cancelled) setSessionsError((e as Error)?.message ?? String(e));
      });
    return () => {
      cancelled = true;
    };
  }, [listDialog.sessions, listDialog.newSession]);

  // memories（/memory [session|agent]）
  useEffect(() => {
    if (!listDialog.memory) return;
    const b = bridge();
    if (!b) return;
    let cancelled = false;
    setMemories(null);
    setMemoryDetail(null);
    setMemoryError(null);
    b.listMemories({ scope: memoryScope, sessionId: sid ?? undefined })
      .then((rows) => {
        if (!cancelled) setMemories(rows);
      })
      .catch((e) => {
        if (!cancelled) setMemoryError((e as Error)?.message ?? String(e));
      });
    return () => {
      cancelled = true;
    };
  }, [listDialog.memory, memoryScope, sid]);

  // skills（/skills）
  useEffect(() => {
    if (!listDialog.skills) return;
    const b = bridge();
    if (!b) return;
    let cancelled = false;
    setSkills(null);
    setSkillsError(null);
    setSkillShadows([]);
    // 会话自己的目录决定了 agent 根（loader 上溯到最近的 .git 祖先），所以 sid 进依赖：
    // 换会话就是换一棵技能树，不能沿用上一个会话的答案。
    b.listSkills({ sessionId: sid })
      .then((r) => {
        if (cancelled) return;
        setSkills(r.skills);
        setSkillShadows(r.shadows);
      })
      .catch((e) => {
        if (!cancelled) setSkillsError((e as Error)?.message ?? String(e));
      });
    return () => {
      cancelled = true;
    };
  }, [listDialog.skills, sid]);

  // rewind（/rewind — 需要激活会话）
  useEffect(() => {
    if (!listDialog.rewind) return;
    const b = bridge();
    if (!b || !sid) return;
    let cancelled = false;
    setPoints(null);
    setRewindError(null);
    b.listHistory({ sessionId: sid })
      .then(({ messages }) => {
        if (!cancelled) setPoints(messages);
      })
      .catch((e) => {
        if (!cancelled) setRewindError((e as Error)?.message ?? String(e));
      });
    return () => {
      cancelled = true;
    };
  }, [listDialog.rewind, sid]);

  // ── 命令路由动作 ──

  function openMemory(scopeArg?: string): void {
    setMemoryScope(scopeArg === "session" ? "session" : "agent");
    openDialog("memory");
  }

  function openRename(sidOverride?: string): void {
    const target = sidOverride ?? sid;
    if (!target) {
      if (!sid) transcript.addSystemMessage(t("app.needSession"), sid);
      return;
    }
    const cur = sessions.find((s) => s.session_id === target);
    dispatch({ type: "open-rename", payload: { sessionId: target, currentTitle: cur?.title } });
  }

  /**
   * `/rename <标题>`：有参数就地改名，不弹面板（issue #3078）。
   * 只有不带参数时才该问人——那时人已经在面板里，预填当前标题并全选。
   * 标题原样提交：多词标题在被 `Shell` 用 `join(" ")` 合回来之前没有被任何一层拆开。
   */
  async function renameNow(title: string): Promise<void> {
    const trimmed = title.trim();
    if (!sid) {
      transcript.addSystemMessage(t("app.needSession"), sid);
      return;
    }
    if (!trimmed) {
      openRename();
      return;
    }
    const b = bridge();
    if (b) await b.renameSession({ sessionId: sid, title: trimmed });
  }

  /**
   * /sandbox [add <路径> | remove <路径> | list]（rant 2026-10-09T09:43:39, GUI half）。
   *
   * 打开对话框与 `list` 是同一条路：本层没有列表可显，列表是 daemon 的，而 `list` 帧
   * 只回答发问的那条连接（一个显示刷新不是状态变更，所以不广播）——因此「要列表」与
   * 「打开那个能看见列表的地方」在同一次点击里完成，对话框挂载即发 `list`。
   * 写操作不必先开对话框：`add`/`remove` 直接发，回帧会落到 transcript 与 store。
   */
  function openSandbox(args: string[]): void {
    const sub = (args[0] ?? "").trim().toLowerCase();
    const rest = args.slice(1).join(" ").trim();
    if (!sub || sub === "list") {
      if (!needSession()) return;
      openDialog("sandboxRoots");
      return;
    }
    if (sub === "add" || sub === "remove") {
      if (!needSession()) return;
      // 空路径由本层挡下（`main.js` 也放行空串让 daemon 自己裁）：这里能给出
      // 一条能照抄的用法，而 daemon 的拒绝文本是给「路径不合规」用的。
      if (!rest) {
        transcript.addSystemMessage(t("sandboxRoots.needPath", { op: sub }), sid);
        return;
      }
      onSandboxRootsOp?.(sub, rest);
      return;
    }
    transcript.addSystemMessage(t("sandboxRoots.usage"), sid);
  }

  function openDelete(sidOverride?: string): void {
    const target = sidOverride ?? sid;
    if (!target) {
      if (!sid) transcript.addSystemMessage(t("app.needSession"), sid);
      return;
    }
    dispatch({
      type: "open-confirm",
      payload: {
        title: t("copy.deleteConfirmTitle"),
        message: t("copy.deleteConfirmBody"),
        okText: "dlg.delete",
        danger: true,
        onOk: async () => {
          const b = bridge();
          if (b) await b.deleteSession({ sessionId: target });
          if (target === sid) onSwitchSession(null); // 删除激活会话 → Shell 自动选相邻
        },
      },
    });
  }

  /** 打开会话两步流：项目 → 会话（vanilla showOpenSessionDialog） */
  async function pickProject(p: AgentRow): Promise<void> {
    const b = bridge();
    if (!b || !p.path) return;
    setOpenStep("sessions");
    setOpenProjectName(p.name || p.path);
    setOpenSessions(null);
    setSessionsError(null);
    try {
      const res = await b.listAgentSessions({ projectPath: p.path });
      setOpenSessions(res.sessions ?? []);
    } catch (e) {
      setSessionsError((e as Error)?.message ?? String(e));
    }
  }

  /** 删除项目：受保护 → 拒绝提示；否则确认后 removeAgent + 重载列表 */
  function deleteAgent(p: AgentRow): void {
    if (isProtectedAgent(p)) {
      dispatch({
        type: "open-confirm",
        payload: {
          title: t("deleteAgent.title"),
          message: t("deleteAgent.protectedBody", { name: String(p.name || p.path || "") }),
          okText: "dlg.gotIt",
          danger: false,
        },
      });
      return;
    }
    dispatch({
      type: "open-confirm",
      payload: {
        title: t("deleteAgent.title"),
        message: t("deleteAgent.body", { name: String(p.name || p.path || "") }),
        okText: "dlg.delete",
        danger: true,
        onOk: async () => {
          const b = bridge();
          if (!b) return;
          const res = await b.removeAgent({ name: p.name || "", path: p.path || "" });
          if (res && res.error) {
            transcript.addSystemMessage(t("deleteAgent.failed", { msg: String(res.error) }), sid);
          } else {
            transcript.addSystemMessage(t("deleteAgent.removed", { name: String(p.name || p.path || "") }), sid);
            setAgents(null); // 重载项目列表
          }
        },
      },
    });
  }

  /** 新建项目 = 选目录 → 注册 → 重载项目列表（vanilla new-session 的 new-agent 路径） */
  async function newAgent(): Promise<void> {
    const b = bridge();
    if (!b) return;
    try {
      const res = await b.pickAgentDir();
      if (!res?.path) return;
      await b.registerAgent({ path: res.path });
      setAgents(null);
      const rows = await b.listAgents();
      setAgents(rows);
    } catch (e) {
      setSessionsError((e as Error)?.message ?? String(e));
    }
  }

  /** 新建会话：在选中项目创建 → 切到新会话并关闭 */
  async function createSession(projectPath: string): Promise<void> {
    const b = bridge();
    if (!b) return;
    const res = await b.newSession({ projectPath });
    if (res?.session_id) onSwitchSession(res.session_id);
    closeDialog("newSession");
  }

  /** /clear /compact /version /image：直接执行（无需对话框） */
  async function runDirect(cmd: string, _args: string[]): Promise<void> {
    const b = bridge();
    switch (cmd) {
      case "/clear":
        if (!needSession()) return;
        if (b) await b.clearSession({ sessionId: sid as string });
        transcript.clear(sid);
        transcript.addSystemMessage(t("app.cleared"), sid);
        break;
      case "/compact": {
        if (!needSession()) return;
        // 回执由 daemon 的 `compact_result` 说三件事（TUI 同一分支，`app.py:2075`）：
        // 失败、没有可压缩的消息、真压了。此前这里不看回执，一律写「已压缩」——
        // 空会话上跑 `/compact` 也报压过。
        try {
          const res = (b
            ? await b.compactSession({ sessionId: sid as string })
            : null) as { messages_compacted?: number | null; error?: string } | null;
          if (res?.error) {
            transcript.addSystemMessage(
              t("app.compactFailed", {
                msg: String(res.error).replace(/^Compact failed:\s*/i, ""),
              }),
              sid,
            );
          } else if (res && res.messages_compacted === 0) {
            transcript.addSystemMessage(t("app.nothingToCompact"), sid);
          } else {
            transcript.addSystemMessage(t("app.compacted"), sid);
          }
        } catch (e) {
          // daemon 压缩失败时那一帧带 `error`，中间层按 G103 让等待者被拒绝。
          transcript.addSystemMessage(
            t("app.compactFailed", {
              msg: ((e as Error)?.message ?? String(e)).replace(/^Compact failed:\s*/i, ""),
            }),
            sid,
          );
        }
        break;
      }
      case "/version": {
        // 版本号与进化次数都来自 daemon 的 pong；登录闸门放行前、或断线时它们不存在。
        // 不存在就说「未知」，不拿 "0.2.8" 和 0 冒充一次真实的读数。
        const named = {
          ver: appState.currentVersion || t("app.unknown"),
          id: appState.serverId || t("app.unknown"),
          model: appState.model || t("app.unknown"),
        };
        transcript.addSystemMessage(
          appState.evolutionCount === null
            ? t("app.versionInfoNoCount", named)
            : t("app.versionInfo", { ...named, n: appState.evolutionCount }),
          sid,
        );
        break;
      }
      case "/image":
        transcript.addSystemMessage(t("app.imagePaste"), sid);
        break;
      default:
        transcript.addSystemMessage(t("app.cmdUnknown", { cmd }), sid);
    }
  }

  useImperativeHandle(ref, () => ({
    openHelp: () => openDialog("help"),
    openMemory,
    openSkills: () => openDialog("skills"),
    openRewind: () => {
      if (!needSession()) return;
      openDialog("rewind");
    },
    openRename,
    renameNow,
    openDelete,
    openSessions: () => {
      setOpenStep("agents");
      openDialog("sessions");
    },
    openNewSession: () => openDialog("newSession"),
    openSandbox,
    resumeSession: (target) => onSwitchSession(target),
    runDirect,
  }));

  return (
    <>
      <ConfirmDialog request={dialogState.confirm} onDismiss={() => dispatch({ type: "close-confirm" })} />
      <RenameDialog
        request={dialogState.rename}
        onSubmit={async (sessionId, title) => {
          const b = bridge();
          if (b) await b.renameSession({ sessionId, title });
          dispatch({ type: "close-rename" });
        }}
        onDismiss={() => dispatch({ type: "close-rename" })}
      />
      <HelpDialog
        open={listDialog.help}
        rows={helpRows(COMMANDS, (cmd) => hintText(cmd, t), (cmd) => usageText(cmd, t))}
        onDismiss={() => closeDialog("help")}
      />
      <MemoryDialog
        open={listDialog.memory}
        memories={memories}
        scope={memoryScope}
        error={memoryError}
        detail={memoryDetail}
        onSelect={async (id) => {
          const b = bridge();
          if (!b) return;
          try {
            const m = await b.readMemory({ memoryId: id, scope: memoryScope, sessionId: sid ?? undefined });
            // vanilla showMemoryDialog 同款截断：详情 title 80 / body 2000（大记忆不整页渲染）
            setMemoryDetail({
              title: String(m.title || id).slice(0, 80),
              body: String(m.content || "").slice(0, 2000),
            });
          } catch (e) {
            setMemoryError((e as Error)?.message ?? String(e));
          }
        }}
        onDismiss={() => closeDialog("memory")}
      />
      <SkillsDialog
        open={listDialog.skills}
        skills={skills}
        shadows={skillShadows}
        error={skillsError}
        onDismiss={() => closeDialog("skills")}
      />
      <RewindDialog
        open={listDialog.rewind}
        points={points}
        error={rewindError}
        onPick={async (index) => {
          const b = bridge();
          if (!b || !sid) return;
          try {
            await b.rewindSession({ sessionId: sid, recordIndex: index });
            // 选中那条的**原文**（issue #2384）：行里画的是 `preview`（60 字截断），
            // 拿它回填会把一条长消息截短，而 `/rewind` 的用意正是「重新说一遍」。
            // 只在回退被接受之后交：被拒绝的回退不该改动宿主的输入框。
            const picked = points?.find((p) => p.record_index === index);
            if (picked) onRewindPicked?.(String(picked.content ?? picked.preview ?? ""));
            closeDialog("rewind");
          } catch (e) {
            setRewindError((e as Error)?.message ?? String(e));
          }
        }}
        onDismiss={() => closeDialog("rewind")}
      />
      <OpenSessionDialog
        open={listDialog.sessions}
        step={openStep}
        agents={openStep === "agents" ? agents : null}
        sessions={openStep === "sessions" ? openSessions : null}
        projectName={openProjectName}
        currentSid={sid}
        error={sessionsError}
        onPickAgent={pickProject}
        onPickSession={async (s) => {
          const b = bridge();
          if (b) await b.switchSession({ sessionId: s.session_id });
          onSwitchSession(s.session_id);
          closeDialog("sessions");
        }}
        onDeleteAgent={deleteAgent}
        onNewAgent={newAgent}
        onNewSession={() => {
          closeDialog("sessions");
          openDialog("newSession");
        }}
        onOpenTerminal={(sid) => {
          closeDialog("sessions");
          onOpenTerminal?.(sid);
        }}
        onDismiss={() => closeDialog("sessions")}
      />
      <NewSessionDialog
        open={listDialog.newSession}
        agents={agents}
        error={sessionsError}
        onPickAgent={(p) => {
          if (p.path) void createSession(p.path);
        }}
        onNewAgent={newAgent}
        onDismiss={() => closeDialog("newSession")}
      />
      <SandboxRootsDialog
        open={listDialog.sandboxRoots}
        sid={sid}
        // 两处 `sid ? … : null` 不是防御性写法：store 的键是会话，没有激活会话时
        // 没有可问的主语，界面该显示的是「先开一个会话」而不是一个借来的列表。
        // `?? null` 与 `sandboxBySid` 同一个语义：缺席 = daemon 还没说，不是空列表。
        roots={sid ? (appState.sandboxRootsBySid[sid] ?? null) : null}
        grants={sid ? (appState.sandboxGrantsBySid[sid] ?? null) : null}
        notice={sid ? (appState.sandboxRootsNoticeBySid[sid] ?? null) : null}
        onOp={onSandboxRootsOp}
        onPick={async () => {
          const b = bridge();
          if (!b?.pickSandboxRoot) return null;
          return await b.pickSandboxRoot();
        }}
        onDismiss={() => closeDialog("sandboxRoots")}
      />
    </>
  );
});

// 类型 re-export（测试/调用方构造行视图用）
export { agentRowView, sessionRowView, rewindPointRow };
