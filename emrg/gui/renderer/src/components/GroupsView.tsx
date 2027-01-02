import { useState } from "react";
import { useI18n } from "../lib/i18n";

/**
 * GroupsView — the 群 page (host, 2027-01-02: 「不叫军团，就叫群」).
 *
 * A group is a roster of sessions kept by the configuration service, plus a board of files on
 * the machine that made the group. This page draws the roster and nothing else: the form at the
 * top makes a group, a group opens to show its members and its gardener, and offers the four
 * things the host asked for — write one message to the whole group (mentioning whoever should
 * be woken), add or remove a member, rename, pause or resume, and delete with one
 * confirmation.
 *
 * Every change is answered by the daemon, and the roster it answers with is what the page
 * draws; the page keeps no copy of its own. Opening a member is opening a session — the same
 * action as clicking any other session — so the member row only names the address and hands it
 * up.
 */
export interface GroupMemberRow {
  machine_id: string;
  aid: string;
  sid: string;
  joined_at?: string;
}

export interface GroupRow {
  user_id?: string;
  group_id: string;
  name?: string | null;
  owner_machine?: string;
  gardener?: string | null;
  paused_at?: string | null;
  deleted_at?: string | null;
  rev?: number;
  members?: GroupMemberRow[];
}

/** What the page hands up when a member (or the gardener) is clicked. */
export interface GroupSessionTarget {
  address: string;
  machine_id: string;
  sid: string;
}

export interface GroupsViewProps {
  groups: GroupRow[] | null;
  linked?: boolean;
  error?: string | null;
  thisMachineId?: string | null;
  onOpenSession?: (target: GroupSessionTarget) => void;
  onCreate?: (p: {
    name: string;
    members: string[];
  }) => Promise<{ ok: boolean; group_id?: string; error?: string }>;
  onSend?: (p: {
    group_id: string;
    message: string;
    mention: string[];
  }) => Promise<{ ok: boolean; text?: string; error?: string }>;
  onEdit?: (p: {
    group_id: string;
    name?: string;
    paused?: boolean;
    add?: string[];
    remove?: string[];
  }) => Promise<{ ok: boolean; error?: string }>;
  onDelete?: (p: { group_id: string }) => Promise<{ ok: boolean; error?: string }>;
}

/** A member's session address — the four parts the roster keeps, in the one grammar. */
export function memberAddress(userId: string, member: GroupMemberRow): string {
  const user = userId || "";
  if (!user || !member.machine_id || !member.aid || !member.sid) return "";
  return `session:${user}/${member.machine_id}/${member.aid}/${member.sid}@emrg`;
}

/** The machine a gardener address names, and its session id — from `session:<u>/<m>/<a>/<s>@emrg`. */
export function parseSessionAddress(text: string): GroupSessionTarget | null {
  const body = text.trim().replace(/^session:/, "").replace(/@emrg$/, "");
  const parts = body.split("/");
  if (parts.length !== 4 || parts.some((p) => !p)) return null;
  return { address: text.trim(), machine_id: parts[1], sid: parts[3] };
}

export function GroupsView({
  groups,
  linked = true,
  error = null,
  thisMachineId = null,
  onOpenSession,
  onCreate,
  onSend,
  onEdit,
  onDelete,
}: GroupsViewProps) {
  const { t } = useI18n();
  const [open, setOpen] = useState<string | null>(null);
  const [draft, setDraft] = useState("");
  const [mention, setMention] = useState<Record<string, boolean>>({});
  const [addDraft, setAddDraft] = useState("");
  const [renameDraft, setRenameDraft] = useState("");
  const [newName, setNewName] = useState("");
  const [newMembers, setNewMembers] = useState("");
  const [confirmDelete, setConfirmDelete] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [note, setNote] = useState<{ kind: "ok" | "err"; text: string } | null>(null);

  function report(kind: "ok" | "err", text: string): void {
    setNote({ kind, text });
  }

  /**
   * Make a group. An empty name and an empty member list are both allowed — a group can be
   * named and filled later, and the roster is what the daemon answers with, not this page.
   */
  async function create(): Promise<void> {
    if (!onCreate) return;
    const members = newMembers
      .split(/[\r\n,]+/)
      .map((line) => line.trim())
      .filter(Boolean);
    setBusy(true);
    try {
      const res = await onCreate({ name: newName.trim(), members });
      if (res?.ok) {
        report("ok", t("groups.created", { msg: res.group_id || "" }));
        setNewName("");
        setNewMembers("");
      } else {
        report("err", t("groups.createFailed", { msg: res?.error || "" }));
      }
    } catch (e) {
      report("err", t("groups.createFailed", { msg: String((e as Error)?.message || e) }));
    } finally {
      setBusy(false);
    }
  }

  async function send(row: GroupRow): Promise<void> {
    if (!onSend || !draft.trim()) return;
    const mentions = (row.members || [])
      .map((m) => memberAddress(row.user_id || "", m))
      .filter((address) => address && mention[address]);
    setBusy(true);
    try {
      const res = await onSend({
        group_id: row.group_id,
        message: draft,
        mention: mentions,
      });
      if (res?.ok) {
        report("ok", t("groups.sent", { msg: res.text || "" }));
        setDraft("");
        setMention({});
      } else {
        report("err", t("groups.sendFailed", { msg: res?.error || "" }));
      }
    } catch (e) {
      report("err", t("groups.sendFailed", { msg: String((e as Error)?.message || e) }));
    } finally {
      setBusy(false);
    }
  }

  async function edit(
    row: GroupRow,
    patch: { name?: string; paused?: boolean; add?: string[]; remove?: string[] },
  ): Promise<void> {
    if (!onEdit) return;
    setBusy(true);
    try {
      const res = await onEdit({ group_id: row.group_id, ...patch });
      if (!res?.ok) report("err", String(res?.error || "refused"));
      else setNote(null);
    } catch (e) {
      report("err", String((e as Error)?.message || e));
    } finally {
      setBusy(false);
    }
  }

  async function remove(row: GroupRow): Promise<void> {
    if (!onDelete) return;
    setBusy(true);
    try {
      const res = await onDelete({ group_id: row.group_id });
      if (res?.ok) {
        setConfirmDelete(null);
        setOpen(null);
        setNote(null);
      } else {
        report("err", String(res?.error || "refused"));
      }
    } catch (e) {
      report("err", String((e as Error)?.message || e));
    } finally {
      setBusy(false);
    }
  }

  const rows = Array.isArray(groups) ? groups : null;

  return (
    <div data-testid="groups-body">
      <h2 className="workspace-view-title">{t("groups.title")}</h2>
      {onCreate ? (
        <div className="settings-group" data-testid="groups-create">
          <div className="settings-group-title">{t("groups.new")}</div>
          <input
            className="composer-input"
            data-testid="group-new-name"
            value={newName}
            placeholder={t("groups.newName")}
            onChange={(e) => setNewName(e.target.value)}
          />
          <textarea
            className="composer-input"
            data-testid="group-new-members"
            value={newMembers}
            placeholder={t("groups.newMembers")}
            onChange={(e) => setNewMembers(e.target.value)}
            rows={2}
            style={{ marginTop: 6 }}
          />
          <div style={{ display: "flex", gap: 8, marginTop: 6 }}>
            <button
              type="button"
              className="btn btn-ghost"
              disabled={busy}
              data-testid="group-create"
              onClick={() => void create()}
            >
              {t("groups.create")}
            </button>
          </div>
        </div>
      ) : null}
      {error ? (
        <div className="switch-banner" role="alert" data-testid="groups-error">
          {t("groups.loadFailed", { msg: error })}
        </div>
      ) : null}
      {!linked ? (
        <p className="workspace-hint" data-testid="groups-unlinked">
          {t("groups.unlinked")}
        </p>
      ) : null}
      {note ? (
        <div
          className="switch-banner"
          role="status"
          data-testid="groups-note"
          data-kind={note.kind}
        >
          {note.text}
        </div>
      ) : null}
      {rows !== null && rows.length === 0 ? (
        <p className="workspace-hint" data-testid="groups-empty">
          {t("groups.empty")}
        </p>
      ) : null}
      {(rows || []).map((row) => {
        const isOpen = open === row.group_id;
        const members = row.members || [];
        const gardener = row.gardener ? parseSessionAddress(row.gardener) : null;
        return (
          <div className="settings-group" key={row.group_id} data-testid={`group-${row.group_id}`}>
            <div className="settings-group-title" style={{ display: "flex", gap: 8 }}>
              <button
                type="button"
                className="panel-tab"
                data-testid={`group-toggle-${row.group_id}`}
                onClick={() => setOpen(isOpen ? null : row.group_id)}
              >
                {isOpen ? t("groups.close") : t("groups.open")}
              </button>
              <span data-testid={`group-name-${row.group_id}`}>
                {row.name || row.group_id}
              </span>
              {row.paused_at ? (
                <span data-testid={`group-paused-${row.group_id}`}>{t("groups.paused")}</span>
              ) : null}
              <span className="workspace-hint">
                {members.length} · {t("groups.owner")} {row.owner_machine || "?"}
              </span>
            </div>

            {isOpen ? (
              <div data-testid={`group-detail-${row.group_id}`}>
                <div className="settings-group-title">{t("groups.members")}</div>
                {members.length === 0 ? (
                  <p className="workspace-hint">{t("groups.noMembers")}</p>
                ) : null}
                {members.map((member) => {
                  const address = memberAddress(row.user_id || "", member);
                  const mine = thisMachineId && member.machine_id === thisMachineId;
                  return (
                    <div
                      key={address || `${member.machine_id}/${member.aid}/${member.sid}`}
                      data-testid={`group-member-${row.group_id}-${member.sid}`}
                      style={{ display: "flex", gap: 8, alignItems: "center" }}
                    >
                      <span className="workspace-hint">
                        {address || `${member.machine_id}/${member.aid}/${member.sid}`}
                        {mine ? " ·" : ""}
                      </span>
                      <button
                        type="button"
                        className="panel-tab"
                        data-testid={`group-mention-${member.sid}`}
                        aria-pressed={Boolean(mention[address])}
                        onClick={() =>
                          setMention((cur) => ({ ...cur, [address]: !cur[address] }))
                        }
                      >
                        {t("groups.mention")}
                      </button>
                      {onOpenSession ? (
                        <button
                          type="button"
                          className="panel-tab"
                          data-testid={`group-open-${member.sid}`}
                          onClick={() =>
                            onOpenSession({
                              address,
                              machine_id: member.machine_id,
                              sid: member.sid,
                            })
                          }
                        >
                          {t("groups.openSession")}
                        </button>
                      ) : null}
                      <button
                        type="button"
                        className="panel-tab"
                        disabled={busy}
                        data-testid={`group-remove-${member.sid}`}
                        onClick={() => void edit(row, { remove: [address] })}
                      >
                        {t("groups.remove")}
                      </button>
                    </div>
                  );
                })}

                <div className="settings-group-title" style={{ marginTop: 8 }}>
                  {t("groups.gardener")}
                </div>
                {row.gardener ? (
                  <div style={{ display: "flex", gap: 8, alignItems: "center" }}>
                    <span className="workspace-hint" data-testid={`group-gardener-${row.group_id}`}>
                      {row.gardener}
                    </span>
                    {onOpenSession && gardener ? (
                      <button
                        type="button"
                        className="panel-tab"
                        data-testid={`group-open-gardener-${row.group_id}`}
                        onClick={() => onOpenSession(gardener)}
                      >
                        {t("groups.openSession")}
                      </button>
                    ) : null}
                  </div>
                ) : (
                  <p className="workspace-hint">{t("groups.noGardener")}</p>
                )}

                <div className="settings-group-title" style={{ marginTop: 8 }}>
                  {t("groups.mentionHint")}
                </div>
                <textarea
                  className="composer-input"
                  data-testid={`group-draft-${row.group_id}`}
                  value={draft}
                  placeholder={t("groups.messagePlaceholder")}
                  onChange={(e) => setDraft(e.target.value)}
                  rows={3}
                />
                <div style={{ display: "flex", gap: 8, marginTop: 6 }}>
                  <button
                    type="button"
                    className="btn btn-ghost"
                    disabled={busy || !draft.trim()}
                    data-testid={`group-send-${row.group_id}`}
                    onClick={() => void send(row)}
                  >
                    {t("groups.send")}
                  </button>
                </div>

                <div style={{ display: "flex", gap: 8, marginTop: 12 }}>
                  <input
                    className="composer-input"
                    data-testid={`group-add-input-${row.group_id}`}
                    value={addDraft}
                    placeholder={t("groups.addMemberPlaceholder")}
                    onChange={(e) => setAddDraft(e.target.value)}
                  />
                  <button
                    type="button"
                    className="btn btn-ghost"
                    disabled={busy || !addDraft.trim()}
                    data-testid={`group-add-${row.group_id}`}
                    onClick={() => {
                      void edit(row, { add: [addDraft.trim()] }).then(() => setAddDraft(""));
                    }}
                  >
                    {t("groups.addMember")}
                  </button>
                </div>

                <div style={{ display: "flex", gap: 8, marginTop: 8 }}>
                  <input
                    className="composer-input"
                    data-testid={`group-rename-input-${row.group_id}`}
                    value={renameDraft}
                    placeholder={t("groups.renamePlaceholder")}
                    onChange={(e) => setRenameDraft(e.target.value)}
                  />
                  <button
                    type="button"
                    className="btn btn-ghost"
                    disabled={busy || !renameDraft.trim()}
                    data-testid={`group-rename-${row.group_id}`}
                    onClick={() => {
                      void edit(row, { name: renameDraft.trim() }).then(() => setRenameDraft(""));
                    }}
                  >
                    {t("groups.rename")}
                  </button>
                </div>

                <div style={{ display: "flex", gap: 8, marginTop: 8 }}>
                  <button
                    type="button"
                    className="btn btn-ghost"
                    disabled={busy}
                    data-testid={`group-pause-${row.group_id}`}
                    onClick={() => void edit(row, { paused: !row.paused_at })}
                  >
                    {row.paused_at ? t("groups.resume") : t("groups.pause")}
                  </button>
                  <button
                    type="button"
                    className="model-action-btn danger"
                    disabled={busy}
                    data-testid={`group-delete-${row.group_id}`}
                    onClick={() => {
                      if (confirmDelete === row.group_id) void remove(row);
                      else setConfirmDelete(row.group_id);
                    }}
                  >
                    {confirmDelete === row.group_id
                      ? t("groups.deleteConfirm")
                      : t("groups.delete")}
                  </button>
                </div>
              </div>
            ) : null}
          </div>
        );
      })}
    </div>
  );
}
