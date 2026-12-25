import { forwardRef, useEffect, useImperativeHandle, useRef, useState } from "react";
import { Terminal as XTerm } from "@xterm/xterm";
import { FitAddon } from "@xterm/addon-fit";
import { useI18n } from "../lib/i18n";
import { useDaemonBridge } from "./DaemonBridgeProvider";
import { ResizeHandle } from "./ResizeHandle";
import { ConfirmDialog } from "./ConfirmDialog";
import {
  LS_TERMINAL_SHELL,
  TERMINAL_HEIGHT_DEFAULT,
  terminalHeightBounds,
} from "../lib/cockpit";
import type { TerminalInfo } from "../lib/daemonBridge";

/**
 * TerminalPanel — the session's terminals, drawn under the composer
 * (docs/20261225-终端.html §02).
 *
 * The pty lives in the daemon; this is only its display. The panel keeps no terminal
 * state beyond what is on screen: the list comes from `terminal_list`, output from
 * `terminal_output`, a tab's death from `terminal_exit` / `terminal_closed`. Folding the
 * panel unmounts this component and leaves every shell running — the next mount lists
 * them again and `terminal_attach` replays the last 128 KiB.
 */

/** Raw bytes per `terminal_input` frame (design §03 "输入分片"): the wire frame limit is
 *  16 MiB on all three hops and a bigger paste makes websockets close the connection,
 *  so the renderer slices at 64 KiB of raw bytes and sends the pieces in order. */
export const INPUT_CHUNK_BYTES = 64 * 1024;

export function bytesToBase64(bytes: Uint8Array): string {
  let binary = "";
  const step = 0x8000;
  for (let i = 0; i < bytes.length; i += step) {
    binary += String.fromCharCode(...bytes.subarray(i, i + step));
  }
  return btoa(binary);
}

export function base64ToBytes(b64: string): Uint8Array {
  const bin = atob(b64 || "");
  const out = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) out[i] = bin.charCodeAt(i);
  return out;
}

function readStoredShell(): string | null {
  try {
    return localStorage.getItem(LS_TERMINAL_SHELL);
  } catch {
    return null;
  }
}

/** Windows is the one platform where the shell is a choice (design §02 / §05). */
function isWindows(): boolean {
  if (typeof navigator === "undefined") return false;
  return /Win/i.test(`${navigator.platform ?? ""} ${navigator.userAgent ?? ""}`);
}

export interface TerminalPanelHandle {
  /**
   * Open this session's panel's terminal: reuse a live one, and start one when there is
   * none alive (design §02, the session-row and directory-tree right-click entries).
   * `cwd` is the right-clicked directory row — or a file row's path, which the daemon
   * turns into its parent; the renderer never assembles a path.
   */
  requestOpen: (cwd?: string | null) => void;
}

export interface TerminalPanelProps {
  sid: string;
  height: number;
  onHeight: (px: number) => void;
  onCollapse: () => void;
}

export const TerminalPanel = forwardRef<TerminalPanelHandle, TerminalPanelProps>(
  function TerminalPanel({ sid, height, onHeight, onCollapse }, ref) {
    const { bridge } = useDaemonBridge();
    const { t } = useI18n();
    const tRef = useRef(t);
    tRef.current = t;

    const [terminals, setTerminals] = useState<TerminalInfo[]>([]);
    const [activeId, setActiveId] = useState<string | null>(null);
    const [confirmId, setConfirmId] = useState<string | null>(null);
    const [editingId, setEditingId] = useState<string | null>(null);
    const [editTitle, setEditTitle] = useState("");
    const [shellMenu, setShellMenu] = useState<{ x: number; y: number } | null>(null);

    const termsRef = useRef<TerminalInfo[]>([]);
    termsRef.current = terminals;
    const activeRef = useRef<string | null>(null);
    activeRef.current = activeId;
    const hostRef = useRef<HTMLDivElement | null>(null);
    const xtermRef = useRef<XTerm | null>(null);
    const fitRef = useRef<FitAddon | null>(null);
    const sizeRef = useRef({ cols: 0, rows: 0 });
    // Every list/open/attach/close runs through one chain: two of them in flight at once
    // (a mount listing while a right-click opens) would otherwise draw whichever answered
    // last rather than the state they were meant to produce.
    const chainRef = useRef<Promise<unknown>>(Promise.resolve());

    function enqueue<T>(fn: () => Promise<T>): Promise<T> {
      const next = chainRef.current.then(fn, fn);
      chainRef.current = next.catch(() => undefined);
      return next;
    }

    function setList(next: TerminalInfo[]): void {
      termsRef.current = next;
      setTerminals(next);
    }

    function syncList(): Promise<TerminalInfo[]> {
      return bridge.terminalList(sid).then((list) => {
        const arr = list ?? [];
        setList(arr);
        return arr;
      });
    }

    function ensureXterm(): XTerm | null {
      if (xtermRef.current) return xtermRef.current;
      const host = hostRef.current;
      if (!host) return null;
      const xt = new XTerm({
        cursorBlink: true,
        fontSize: 12,
        fontFamily: "ui-monospace, SFMono-Regular, Menlo, Consolas, monospace",
        scrollback: 2000,
      });
      const fit = new FitAddon();
      xt.loadAddon(fit);
      xt.open(host);
      xt.onData((data: string) => {
        const id = activeRef.current;
        if (!id) return;
        const bytes = new TextEncoder().encode(data);
        for (let i = 0; i < bytes.length; i += INPUT_CHUNK_BYTES) {
          void bridge.terminalInput(sid, id, bytesToBase64(bytes.subarray(i, i + INPUT_CHUNK_BYTES)));
        }
      });
      xtermRef.current = xt;
      fitRef.current = fit;
      return xt;
    }

    function fitAndResize(): void {
      const xt = xtermRef.current;
      const fit = fitRef.current;
      if (!xt || !fit) return;
      try {
        fit.fit();
      } catch {
        return;
      }
      const { cols, rows } = xt;
      if (cols < 1 || rows < 1) return;
      const changed = sizeRef.current.cols !== cols || sizeRef.current.rows !== rows;
      sizeRef.current = { cols, rows };
      const id = activeRef.current;
      if (!id || !changed) return;
      void bridge.terminalResize(sid, id, cols, rows);
    }

    async function attach(id: string): Promise<void> {
      const reply = await bridge.terminalAttach(sid, id);
      if (!reply) return;
      if (reply.title) {
        const next = termsRef.current.map((x) =>
          x.terminal_id === id ? { ...x, title: reply.title ?? x.title } : x,
        );
        setList(next);
      }
      const xt = ensureXterm();
      if (!xt) return;
      xt.reset();
      if (reply.replay) xt.write(base64ToBytes(reply.replay));
      if (
        typeof reply.cols === "number" &&
        typeof reply.rows === "number" &&
        reply.cols > 0 &&
        reply.rows > 0
      ) {
        try {
          xt.resize(reply.cols, reply.rows);
        } catch {
          /* a jsdom terminal has no measure to resize against */
        }
      }
      fitAndResize();
      if (reply.alive === false && typeof reply.exit_code === "number") {
        xt.write(`\r\n${tRef.current("terminal.exited", { code: String(reply.exit_code) })}\r\n`);
      }
    }

    async function openOne(cwd?: string | null, shell?: string | null): Promise<TerminalInfo | null> {
      const size = sizeRef.current;
      const params: { cols: number; rows: number; cwd?: string; shell?: string } = {
        cols: size.cols > 0 ? size.cols : 80,
        rows: size.rows > 0 ? size.rows : 24,
      };
      if (cwd) params.cwd = cwd;
      if (shell) params.shell = shell;
      else if (isWindows()) {
        const stored = readStoredShell();
        if (stored) params.shell = stored;
      }
      const info = await bridge.terminalOpen(sid, params);
      if (!info || !info.terminal_id) return null;
      const entry: TerminalInfo = { ...info, alive: true, exit_code: null };
      setList([...termsRef.current.filter((x) => x.terminal_id !== entry.terminal_id), entry]);
      activeRef.current = entry.terminal_id;
      setActiveId(entry.terminal_id);
      return entry;
    }

    async function openAndAttach(cwd?: string | null, shell?: string | null): Promise<void> {
      const info = await openOne(cwd, shell);
      if (info) await attach(info.terminal_id);
    }

    async function requestOpenInner(cwd?: string | null): Promise<void> {
      const list = await syncList();
      const alive = list.find((x) => x.alive);
      if (alive) {
        activeRef.current = alive.terminal_id;
        setActiveId(alive.terminal_id);
        await attach(alive.terminal_id);
        return;
      }
      await openAndAttach(cwd);
    }

    function requestOpen(cwd?: string | null): void {
      void enqueue(() => requestOpenInner(cwd));
    }

    async function selectTerminal(id: string): Promise<void> {
      if (activeRef.current === id) return;
      activeRef.current = id;
      setActiveId(id);
      await enqueue(() => attach(id));
    }

    async function closeTab(id: string): Promise<void> {
      await bridge.terminalClose(sid, id);
      const next = termsRef.current.filter((x) => x.terminal_id !== id);
      setList(next);
      if (activeRef.current === id) {
        const pick = next.find((x) => x.alive) ?? next[0] ?? null;
        activeRef.current = pick ? pick.terminal_id : null;
        setActiveId(pick ? pick.terminal_id : null);
        if (pick) await enqueue(() => attach(pick.terminal_id));
        else xtermRef.current?.reset();
      }
    }

    function requestClose(info: TerminalInfo): void {
      if (info.alive) setConfirmId(info.terminal_id);
      else void closeTab(info.terminal_id);
    }

    async function commitRename(id: string): Promise<void> {
      const title = editTitle.trim().slice(0, 64);
      setEditingId(null);
      if (!title) return;
      const ok = await bridge.terminalRename(sid, id, title);
      if (!ok) return;
      setList(termsRef.current.map((x) => (x.terminal_id === id ? { ...x, title } : x)));
    }

    useImperativeHandle(ref, () => ({ requestOpen }), [sid]);

    // Mount: list this session's terminals and attach to the one that was shown — or the
    // first alive one, or the first, so a panel with exited tabs still shows its buffer.
    useEffect(() => {
      let live = true;
      void enqueue(async () => {
        const list = await syncList();
        if (!live) return;
        const current = activeRef.current;
        const pick =
          list.find((x) => x.terminal_id === current) ??
          list.find((x) => x.alive) ??
          list[0] ??
          null;
        if (pick) {
          activeRef.current = pick.terminal_id;
          setActiveId(pick.terminal_id);
          await attach(pick.terminal_id);
        }
      });
      return () => {
        live = false;
        try {
          xtermRef.current?.dispose();
        } catch {
          /* a terminal that never opened has nothing to dispose */
        }
        xtermRef.current = null;
        fitRef.current = null;
      };
    }, [sid]);

    // The four frames the daemon pushes. Output for another tab is dropped: switching to
    // that tab re-attaches, and `terminal_attached` replays what was missed.
    useEffect(() => {
      const off = bridge.onTerminal((evt) => {
        const evtSid = evt.session_id ?? sid;
        if (evtSid !== sid) return;
        const id = evt.terminal_id ?? "";
        if (evt.type === "terminal_output") {
          if (id !== activeRef.current) return;
          if (xtermRef.current && evt.data) xtermRef.current.write(base64ToBytes(evt.data));
          return;
        }
        if (evt.type === "terminal_exit") {
          setList(
            termsRef.current.map((x) =>
              x.terminal_id === id ? { ...x, alive: false, exit_code: evt.code ?? null } : x,
            ),
          );
          if (id === activeRef.current && xtermRef.current) {
            xtermRef.current.write(
              `\r\n${tRef.current("terminal.exited", { code: String(evt.code ?? 0) })}\r\n`,
            );
          }
          return;
        }
        if (evt.type === "terminal_renamed") {
          setList(
            termsRef.current.map((x) =>
              x.terminal_id === id ? { ...x, title: evt.title ?? x.title } : x,
            ),
          );
          return;
        }
        if (evt.type === "terminal_closed") {
          const next = termsRef.current.filter((x) => x.terminal_id !== id);
          setList(next);
          if (activeRef.current === id) {
            const pick = next.find((x) => x.alive) ?? next[0] ?? null;
            activeRef.current = pick ? pick.terminal_id : null;
            setActiveId(pick ? pick.terminal_id : null);
            if (pick) void enqueue(() => attach(pick.terminal_id));
            else xtermRef.current?.reset();
          }
        }
      });
      return off;
    }, [bridge, sid]);

    useEffect(() => {
      const onWin = (): void => fitAndResize();
      window.addEventListener("resize", onWin);
      return () => window.removeEventListener("resize", onWin);
    }, []);

    const hasTerminals = terminals.length > 0;
    useEffect(() => {
      fitAndResize();
    }, [height, activeId, hasTerminals]);

    useEffect(() => {
      const host = hostRef.current;
      if (!host || typeof ResizeObserver === "undefined") return;
      const ro = new ResizeObserver(() => fitAndResize());
      ro.observe(host);
      return () => ro.disconnect();
    }, [activeId, hasTerminals]);

    const confirming = confirmId
      ? (terminals.find((x) => x.terminal_id === confirmId) ?? null)
      : null;
    const bounds = terminalHeightBounds(typeof window !== "undefined" ? window.innerHeight : 900);

    return (
      <section className="terminal-panel" data-testid="terminal-panel" style={{ height }}>
        <ResizeHandle
          side="bottom"
          width={height}
          bounds={bounds}
          onResize={onHeight}
          onReset={() => onHeight(TERMINAL_HEIGHT_DEFAULT)}
        />
        <div className="terminal-tabs" data-testid="terminal-tabs">
          {terminals.map((info) => (
            <div
              key={info.terminal_id}
              className={`terminal-tab${info.terminal_id === activeId ? " active" : ""}${
                info.alive ? "" : " exited"
              }`}
              data-testid="terminal-tab"
              data-tid={info.terminal_id}
              onClick={() => void selectTerminal(info.terminal_id)}
              onDoubleClick={() => {
                setEditingId(info.terminal_id);
                setEditTitle(info.title);
              }}
            >
              {editingId === info.terminal_id ? (
                <input
                  className="terminal-tab-input"
                  data-testid="terminal-tab-input"
                  value={editTitle}
                  autoFocus
                  maxLength={64}
                  onChange={(e) => setEditTitle(e.target.value)}
                  onClick={(e) => e.stopPropagation()}
                  onBlur={() => void commitRename(info.terminal_id)}
                  onKeyDown={(e) => {
                    if (e.key === "Enter") void commitRename(info.terminal_id);
                    else if (e.key === "Escape") setEditingId(null);
                  }}
                />
              ) : (
                <span
                  className="terminal-tab-title"
                  data-testid="terminal-tab-title"
                  title={t("terminal.renameHint")}
                >
                  {info.title}
                </span>
              )}
              <button
                type="button"
                className="terminal-tab-close"
                data-testid="terminal-tab-close"
                title={t("terminal.closeTab")}
                aria-label={t("terminal.closeTab")}
                onClick={(e) => {
                  e.stopPropagation();
                  requestClose(info);
                }}
              >
                ×
              </button>
            </div>
          ))}
          <button
            type="button"
            className="terminal-new"
            data-testid="terminal-new"
            title={t("terminal.newTerminal")}
            aria-label={t("terminal.newTerminal")}
            onClick={(e) => {
              if (isWindows()) {
                const r = (e.currentTarget as HTMLElement).getBoundingClientRect();
                setShellMenu({ x: r.left, y: r.bottom });
              } else {
                void enqueue(() => openAndAttach());
              }
            }}
          >
            +
          </button>
          <span className="terminal-tabs-spacer" />
          <button
            type="button"
            className="terminal-collapse"
            data-testid="terminal-collapse"
            onClick={onCollapse}
          >
            {t("terminal.collapse")}
          </button>
        </div>
        {/* 宿主 div 从第一次渲染起就在 DOM 里：`terminal_open` 的应答一到，`attach` 就
            要 `open(host)`，而那次 `setList` 之后 React 还没重绘——按条件渲染的宿主那时
            还是 `null`，第一个终端就会开出一片空白。空状态因此是盖在上面的一层。 */}
        <div className="terminal-body">
          <div className="terminal-host" data-testid="terminal-host" ref={hostRef} />
          {hasTerminals ? null : (
            <div className="terminal-empty" data-testid="terminal-empty">
              <button
                type="button"
                className="btn btn-ghost"
                data-testid="terminal-empty-open"
                onClick={() => void enqueue(() => openAndAttach())}
              >
                {t("terminal.openOne")}
              </button>
            </div>
          )}
        </div>
        {shellMenu ? (
          <div
            className="terminal-shell-menu"
            data-testid="terminal-shell-menu"
            style={{ position: "fixed", left: shellMenu.x, top: shellMenu.y }}
          >
            {(["powershell", "cmd"] as const).map((sh) => (
              <button
                key={sh}
                type="button"
                className="ctx-item"
                data-testid={`terminal-shell-${sh}`}
                onClick={() => {
                  setShellMenu(null);
                  try {
                    localStorage.setItem(LS_TERMINAL_SHELL, sh);
                  } catch {
                    /* denied storage forgets which shell was picked */
                  }
                  void enqueue(() => openAndAttach(undefined, sh));
                }}
              >
                {t(sh === "powershell" ? "terminal.shellPowershell" : "terminal.shellCmd")}
              </button>
            ))}
          </div>
        ) : null}
        <ConfirmDialog
          request={
            confirming
              ? {
                  title: t("terminal.closeConfirmTitle"),
                  message: t("terminal.closeConfirm", { title: confirming.title }),
                  okText: "terminal.closeConfirmOk",
                  danger: true,
                  onOk: () => closeTab(confirming.terminal_id),
                }
              : null
          }
          onDismiss={() => setConfirmId(null)}
        />
      </section>
    );
  },
);
