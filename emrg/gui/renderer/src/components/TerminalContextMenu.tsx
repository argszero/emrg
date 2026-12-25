import { useEffect, useRef } from "react";
import { ContextMenu } from "./ContextMenu";
import { useI18n } from "../lib/i18n";

/**
 * TerminalContextMenu — the right-click menu a session row offers (docs/20261225-终端.html §02).
 *
 * One item, 「打开终端」. Three lists draw session rows — the session column's
 * `open-session-item`, the agent-sessions list's `agent-session-row` and the open-session
 * dialog's `open-session-session` — and each one mounts this when a row is right-clicked,
 * so the menu itself is written once. The context menu is the repository's existing
 * `ContextMenu` (the directory trees and the editor panel already use it).
 */
export interface TerminalContextMenuProps {
  anchor: { x: number; y: number };
  testId: string;
  onOpenTerminal: () => void;
  onDismiss: () => void;
}

export function TerminalContextMenu({
  anchor,
  testId,
  onOpenTerminal,
  onDismiss,
}: TerminalContextMenuProps) {
  const { t } = useI18n();
  const menuRef = useRef<HTMLDivElement | null>(null);

  // A press anywhere but the menu, or Escape, dismisses it: the menu is fixed at the
  // pointer and a scroll or a click elsewhere would leave it standing over nothing.
  useEffect(() => {
    const onDown = (e: MouseEvent): void => {
      if (menuRef.current?.contains(e.target as Node)) return;
      onDismiss();
    };
    const onKey = (e: KeyboardEvent): void => {
      if (e.key === "Escape") onDismiss();
    };
    document.addEventListener("mousedown", onDown);
    document.addEventListener("keydown", onKey);
    return () => {
      document.removeEventListener("mousedown", onDown);
      document.removeEventListener("keydown", onKey);
    };
  }, [onDismiss]);

  return (
    <ContextMenu<"terminal">
      anchor={anchor}
      items={[{ id: "terminal", label: t("terminal.openMenu"), testId: `${testId}-terminal` }]}
      active={0}
      testId={testId}
      menuRef={menuRef}
      onPick={() => onOpenTerminal()}
      onHover={() => {}}
    />
  );
}
