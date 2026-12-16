import { useEffect, useRef, useState } from "react";
import { useI18n } from "../lib/i18n";
import type { McpStatus } from "../lib/daemonBridge";

/**
 * McpChip — 输入框上方那一行里，显示并切换**这条会话**启用哪些 MCP 服务器
 * （宿主 2026-12-15）。
 *
 * 与旁边的 ModelChip 同一套权威规则：
 *
 * 1. **显示的是 daemon 说过的，不是这里记的。** `sessionMcp` 由 `session_mcp_set`
 *    帧与 `resume_result.meta.mcp_servers` 写进 store，这个组件只渲染。
 *    `null` = 这条会话跟随全局（全局那份默认启用清单），`undefined` = daemon 还没
 *    说过。名单里的一条（可以是空表）= 这条会话自己的选择：默认启用的可以关掉，
 *    默认不启用的可以打开。
 * 2. **清单是问出来的。** 每次打开菜单都重新问一遍本机的 `[mcp]` 配置，于是这一屏
 *    不会拿一份过期的名单让宿主选一个已经不存在的服务器。
 */

export interface McpChipProps {
  connected: boolean;
  /** 当前会话 id；没有会话时这个芯片不可点。 */
  sid: string | null;
  /** 这条会话自己的选择：`null` = 跟随全局，`undefined` = daemon 还没说过。 */
  sessionMcp?: string[] | null;
  /** 问本机的 MCP 配置与各服务器状态。`null` = 问不到。 */
  onList: () => Promise<McpStatus | null>;
  /** 选名单；`null` = 恢复默认（跟随全局）。store 由回帧写，不由这里写。 */
  onChoose: (servers: string[] | null) => Promise<boolean>;
}

export function McpChip({ connected, sid, sessionMcp, onList, onChoose }: McpChipProps) {
  const { t } = useI18n();
  const [open, setOpen] = useState(false);
  const [loading, setLoading] = useState(false);
  const [status, setStatus] = useState<McpStatus | null>(null);
  const [failed, setFailed] = useState(false);
  const wrapRef = useRef<HTMLSpanElement | null>(null);
  const reqSeq = useRef(0);

  const clickable = connected && Boolean(sid);
  const own = Array.isArray(sessionMcp);
  const shown = own
    ? t("composer.mcpChipOwn", { n: String((sessionMcp as string[]).length) })
    : t("composer.mcpFollowGlobal");

  useEffect(() => {
    if (!open) return;
    const onDown = (e: MouseEvent) => {
      if (!wrapRef.current?.contains(e.target as Node)) setOpen(false);
    };
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") setOpen(false);
    };
    window.addEventListener("mousedown", onDown);
    window.addEventListener("keydown", onKey);
    return () => {
      window.removeEventListener("mousedown", onDown);
      window.removeEventListener("keydown", onKey);
    };
  }, [open]);

  async function toggle() {
    if (!clickable) return;
    if (open) {
      setOpen(false);
      return;
    }
    setOpen(true);
    setLoading(true);
    setFailed(false);
    const seq = ++reqSeq.current;
    let answer: McpStatus | null = null;
    try {
      answer = await onList();
    } catch {
      answer = null;
    }
    if (seq !== reqSeq.current) return;
    setStatus(answer);
    setFailed(answer === null);
    setLoading(false);
  }

  /** 勾选/取消一个服务器。基准是这条会话当前生效的名单：自己的选择，或全局的默认。 */
  function toggleServer(name: string) {
    if (!status) return;
    const baseline = Array.isArray(sessionMcp)
      ? sessionMcp
      : status.servers.filter((s) => s.enabled).map((s) => s.name);
    const next = baseline.includes(name)
      ? baseline.filter((n) => n !== name)
      : [...baseline, name];
    void onChoose(next);
  }

  const title = clickable
    ? own
      ? t("composer.mcpTitleOwn", { n: String((sessionMcp as string[]).length) })
      : t("composer.mcpTitleGlobal")
    : t("composer.mcpTitleDisabled");

  return (
    <span className="model-chip-wrap" ref={wrapRef}>
      <button
        type="button"
        className={`conn-chip model-chip${own ? " own" : ""}`}
        data-testid="mcp-chip"
        title={title}
        aria-label={title}
        aria-haspopup="menu"
        aria-expanded={open}
        disabled={!clickable}
        onClick={() => void toggle()}
      >
        <svg className="chip-icon" viewBox="0 0 24 24" aria-hidden="true">
          <path d="M9 3v5M15 3v5M6 8h12v4a6 6 0 0 1-12 0V8ZM12 18v3" />
        </svg>
        {shown}
      </button>
      {open ? (
        <div className="model-menu" role="menu" data-testid="mcp-menu">
          {loading ? (
            <div className="model-menu-empty" data-testid="mcp-menu-loading">
              {t("composer.mcpLoading")}
            </div>
          ) : failed || status === null ? (
            <div className="model-menu-empty" data-testid="mcp-menu-failed">
              {t("composer.mcpLoadFailed")}
            </div>
          ) : (
            <>
              <button
                type="button"
                role="menuitem"
                className={`model-menu-item${own ? "" : " active"}`}
                data-testid="mcp-item-global"
                aria-pressed={!own}
                title={t("composer.mcpFollowGlobalTitle")}
                onMouseDown={(e) => e.preventDefault()}
                onClick={() => void onChoose(null)}
              >
                <span className="model-menu-name">{t("composer.mcpFollowGlobal")}</span>
              </button>
              {status.servers.length === 0 ? (
                <div className="model-menu-empty" data-testid="mcp-menu-empty">
                  {t("composer.mcpNoServers")}
                </div>
              ) : (
                status.servers.map((s) => {
                  const baseline = Array.isArray(sessionMcp)
                    ? sessionMcp
                    : status.servers.filter((x) => x.enabled).map((x) => x.name);
                  const on = baseline.includes(s.name);
                  return (
                    <button
                      key={s.name}
                      type="button"
                      role="menuitemcheckbox"
                      className={`model-menu-item${on ? " active" : ""}`}
                      data-testid={`mcp-item-${s.name}`}
                      aria-checked={on}
                      onMouseDown={(e) => e.preventDefault()}
                      onClick={() => toggleServer(s.name)}
                    >
                      <span className="model-menu-name">
                        {on ? "\u2713 " : ""}
                        {s.name}
                      </span>
                      <span className="model-menu-hint">{s.state}</span>
                    </button>
                  );
                })
              )}
              {own ? (
                <button
                  type="button"
                  role="menuitem"
                  className="model-menu-item"
                  data-testid="mcp-item-restore"
                  title={t("composer.mcpRestoreTitle")}
                  onMouseDown={(e) => e.preventDefault()}
                  onClick={() => void onChoose(null)}
                >
                  <span className="model-menu-name">{t("composer.mcpRestore")}</span>
                </button>
              ) : null}
            </>
          )}
        </div>
      ) : null}
    </span>
  );
}
