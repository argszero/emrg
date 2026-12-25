import { Fragment, useEffect, useRef, useState } from "react";
import { useI18n } from "../lib/i18n";
import { agentRowView, matchesQuery, sessionRowView, type AgentRow, type SessionRow } from "../lib/openSession";
import { Dialog } from "./Dialog";
import { DialogActions } from "./HelpDialog";
import { TerminalContextMenu } from "./TerminalContextMenu";

/**
 * OpenSessionDialog — 两步打开会话对话框（Batch 4 slice 3）。
 * 镜像 vanilla `showOpenSessionDialog()` / `showAgentSessions()`：
 * - step="agents"：项目行（name/path/最近活跃 + 删除按钮）→ onPickAgent(p)
 * - step="sessions"：标题 = 打开会话 — {agent}；会话行（title||id + 当前/活跃标记）→ onPickSession(s)
 * - loading / empty / error 四态对齐 vanilla（dlg.loading / openSession.noAgents / noSessions / loadFailed）
 * - 删除按钮 → onDeleteAgent(p)（Batch 5 接线 confirmDeleteProject：受保护 → 拒绝；否则 ConfirmDialog）
 * 数据注入式：step/agents/sessions 由调用方（Batch 5 接线 window.emrg.listAgents/listAgentSessions）
 * 驱动状态机。
 */
export type OpenSessionStep = "agents" | "sessions";

export interface OpenSessionDialogProps {
  open: boolean;
  step: OpenSessionStep;
  /** null = loading；[] = 空；有值 = 列表 */
  agents?: AgentRow[] | null;
  /** step="sessions" 时的会话列表 */
  sessions?: SessionRow[] | null;
  /** step="sessions" 时的当前项目名（标题插值） */
  projectName?: string;
  currentSid?: string | null;
  error?: string | null;
  onPickAgent?: (p: AgentRow) => void;
  onPickSession?: (s: SessionRow) => void;
  onDeleteAgent?: (p: AgentRow) => void;
  onNewAgent?: () => void;
  onNewSession?: () => void;
  /** 会话行右键的「打开终端」（docs/20261225-终端.html §02）：不传就没有这一项。 */
  onOpenTerminal?: (sid: string) => void;
  onDismiss?: () => void;
}

export function OpenSessionDialog({
  open,
  step,
  agents = null,
  sessions = null,
  projectName = "",
  currentSid = null,
  error = null,
  onPickAgent,
  onPickSession,
  onDeleteAgent,
  onNewAgent,
  onNewSession,
  onOpenTerminal,
  onDismiss,
}: OpenSessionDialogProps) {
  const { t } = useI18n();
  const title = step === "sessions" ? t("openSession.titleAgent", { agent: projectName || "…" }) : t("openSession.title");

  // 两个列表各一个搜索框，共用一份查询状态：清空即恢复全部（要求 3）。
  const [query, setQuery] = useState("");
  // 右键菜单的锚点与它那一行（一次只开一个）。
  const [termMenu, setTermMenu] = useState<{ x: number; y: number; sid: string } | null>(null);
  const searchRef = useRef<HTMLInputElement | null>(null);
  const searchLabel = step === "agents" ? t("openSession.searchAgents") : t("openSession.searchSessions");

  // 打开对话框或走到下一步时清空查询并把焦点放进搜索框（要求 4）——进去直接打字，
  // 不用先点一下。查询属于上一次的列表，带进下一次就会让新列表看着是空的。
  useEffect(() => {
    if (!open) return;
    setQuery("");
    searchRef.current?.focus();
  }, [open, step]);

  const renderProjects = () => {
    if (error) {
      return (
        <div className="help-row" data-testid="open-session-error">
          <span className="help-hint">{t("openSession.loadFailed", { msg: error })}</span>
        </div>
      );
    }
    if (agents === null) {
      return (
        <div className="help-row" data-testid="open-session-loading">
          <span className="help-hint">{t("dlg.loading")}</span>
        </div>
      );
    }
    if (agents.length === 0) {
      return (
        <div className="help-row" data-testid="open-session-empty">
          <span className="help-hint">{t("openSession.noAgents")}</span>
        </div>
      );
    }
    const shown = agents.filter((p) => matchesQuery(query, p.name, p.path));
    if (shown.length === 0) {
      return (
        <div className="help-row" data-testid="open-session-no-matches">
          <span className="help-hint">{t("openSession.noMatches")}</span>
        </div>
      );
    }
    return shown.map((p) => {
      const v = agentRowView(p, t);
      return (
        <div className="help-row" key={p.path || p.name || ""} data-testid="open-session-agent" style={{ display: "flex", alignItems: "center", gap: "var(--sp-2)" }}>
          <button
            type="button"
            className="help-row-main"
            data-testid="open-session-pick"
            onClick={() => onPickAgent?.(p)}
            style={{ flex: 1, textAlign: "left", cursor: "pointer", background: "none", border: "none", display: "flex", flexDirection: "column", alignItems: "flex-start", padding: 0 }}
          >
            <span className="help-cmd">{v.label}</span>
            <span className="help-hint">{v.hint}</span>
            {v.active ? <span className="help-hint">{v.active}</span> : null}
          </button>
          <button
            type="button"
            className="btn btn-ghost"
            data-testid="open-session-delete"
            title={t("deleteAgent.delete")}
            onClick={() => onDeleteAgent?.(p)}
            style={{ padding: "2px 8px", flexShrink: 0 }}
          >
            {t("deleteAgent.delete")}
          </button>
        </div>
      );
    });
  };

  const renderSessions = () => {
    if (error) {
      return (
        <div className="help-row" data-testid="open-session-error">
          <span className="help-hint">{t("openSession.loadFailed", { msg: error })}</span>
        </div>
      );
    }
    if (sessions === null) {
      return (
        <div className="help-row" data-testid="open-session-loading">
          <span className="help-hint">{t("dlg.loading")}</span>
        </div>
      );
    }
    if (sessions.length === 0) {
      return (
        <div className="help-row" data-testid="open-session-empty">
          <span className="help-hint">{t("openSession.noSessions")}</span>
        </div>
      );
    }
    const shown = sessions.filter((s) => matchesQuery(query, s.title, s.session_id));
    if (shown.length === 0) {
      return (
        <div className="help-row" data-testid="open-session-no-matches">
          <span className="help-hint">{t("openSession.noMatches")}</span>
        </div>
      );
    }
    return shown.map((s) => {
      const v = sessionRowView(s, currentSid, t);
      return (
        <Fragment key={s.session_id}>
          <button
            type="button"
            className="help-row"
            data-testid="open-session-session"
            onClick={() => onPickSession?.(s)}
            onContextMenu={(e) => {
              if (!onOpenTerminal) return;
              e.preventDefault();
              setTermMenu({ x: e.clientX, y: e.clientY, sid: s.session_id });
            }}
            style={{ width: "100%", textAlign: "left", cursor: "pointer", background: "none", border: "none" }}
          >
            <span className="help-cmd">{v.label}</span>
            <span className="help-hint">{v.marks.join(" · ")}</span>
          </button>
          {termMenu?.sid === s.session_id ? (
            <TerminalContextMenu
              anchor={{ x: termMenu.x, y: termMenu.y }}
              testId="open-session-row-menu"
              onOpenTerminal={() => {
                setTermMenu(null);
                onOpenTerminal?.(s.session_id);
              }}
              onDismiss={() => setTermMenu(null)}
            />
          ) : null}
        </Fragment>
      );
    });
  };

  if (!open) return null;
  return (
    <Dialog open title={title} onClose={onDismiss} testId="open-session-dialog">
      <p style={{ color: "var(--text-2)", fontSize: "var(--fs-secondary)", margin: "0 0 var(--sp-3)" }}>
        {t("openSession.desc")}
      </p>
      <input
        ref={searchRef}
        type="text"
        data-testid="open-session-search"
        aria-label={searchLabel}
        placeholder={searchLabel}
        value={query}
        onChange={(e) => setQuery(e.target.value)}
        style={{ width: "100%", boxSizing: "border-box", margin: "0 0 var(--sp-2)", padding: "4px 8px" }}
      />
      <div className="help-list" data-testid="open-session-list">
        {step === "agents" ? renderProjects() : renderSessions()}
      </div>
      <div className="dialog-actions">
        <button type="button" className="btn btn-ghost" data-testid="open-session-new-session" onClick={onNewSession}>
          {t("newSession.openButton")}
        </button>
        <button type="button" className="btn btn-ghost" data-testid="open-session-new-agent" onClick={onNewAgent}>
          {t("openSession.newAgent")}
        </button>
      </div>
      <DialogActions onDismiss={onDismiss} />
    </Dialog>
  );
}
