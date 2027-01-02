import { useEffect, useMemo, useRef, useState } from "react";
import { useI18n } from "../lib/i18n";

/**
 * GroupsView — the 群 page (host, 2027-01-02).
 *
 * A group is a roster of sessions kept by the configuration service, plus a board of files on
 * the machine that made the group. The host, looking at the first two versions of this page
 * (「怎么进入群啊。你这个交互太另类了。你好好看一下飞书的群是怎么操作的」), asked for the shape
 * his own daily tool has, and then approved drawing it inside this window
 * (docs/20270102-group-ui-in-shell.html):
 *
 *   - the left column lists 群 — one row a group, clicking the row enters it;
 *   - the main area is that group's conversation: a message stream and a box saying
 *     「发送给 <群名>」 with an `@` beside it;
 *   - members, the gardener, renaming, pausing and deleting live in a drawer on the right of
 *     the main area, where the session page's inspector already sits;
 *   - a new group and a new member are dialogs centred over the window.
 *
 * The page keeps no copy of the roster or of the conversation: every read and every write is
 * one daemon command, and what comes back is what is drawn.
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

/** One thing that was said in a group, as the owner machine's board holds it. */
export interface GroupMessage {
  /** ISO instant the message was sent. */
  at?: string;
  /** The sender's address — `host:<user>@emrg` for the person at this window. */
  from?: string;
  text: string;
  /** The addresses the message names; a message naming nobody wakes only the gardener. */
  mention?: string[];
}

/** What the page hands up when a member (or the gardener) is clicked. */
export interface GroupSessionTarget {
  address: string;
  machine_id: string;
  sid: string;
}

/** A member's session address — the four parts the roster keeps, in the one grammar. */
export function memberAddress(userId: string, member: GroupMemberRow): string {
  const user = userId || "";
  if (!user || !member.machine_id || !member.aid || !member.sid) return "";
  return `session:${user}/${member.machine_id}/${member.aid}/${member.sid}@emrg`;
}

/** One session a group could name, as the daemon answered it (host, 2027-01-02). */
export interface GroupCandidate {
  /** The address the roster stores — the daemon builds it, the page only hands it back. */
  address: string;
  /** The session's title, or its id when it has none. */
  title?: string;
  agent?: string;
  /** The machine's name when the account gave it one, else the machine id. */
  machine?: string;
  sid?: string;
}

/** The candidates a filter keeps: title, agent, machine and the address all match. */
export function filterCandidates(
  candidates: GroupCandidate[],
  query: string,
): GroupCandidate[] {
  const q = query.trim().toLowerCase();
  if (!q) return candidates;
  return candidates.filter((c) =>
    [c.title, c.agent, c.machine, c.address].some((part) =>
      String(part || "").toLowerCase().includes(q),
    ),
  );
}

/** The machine a gardener address names, and its session id — from `session:<u>/<m>/<a>/<s>@emrg`. */
export function parseSessionAddress(text: string): GroupSessionTarget | null {
  const body = text.trim().replace(/^session:/, "").replace(/@emrg$/, "");
  const parts = body.split("/");
  if (parts.length !== 4 || parts.some((p) => !p)) return null;
  return { address: text.trim(), machine_id: parts[1], sid: parts[3] };
}

/** Whether this address is the person at this window (the daemon's `host:` address). */
export function isHostAddress(address: string): boolean {
  return /^host:/i.test(String(address || "").trim());
}

/** What a message's sender is called on screen: 「我」 here, a session's title there. */
export function senderName(address: string, candidates: GroupCandidate[]): string {
  const text = String(address || "").trim();
  if (!text) return "";
  if (isHostAddress(text)) return "host";
  const hit = candidates.find((c) => c.address === text);
  if (hit) return hit.title || hit.sid || text;
  const parsed = parseSessionAddress(text);
  return parsed ? parsed.sid : text;
}

/** The one line that names a member: its title, then agent, then machine. */
export function memberLine(address: string, candidates: GroupCandidate[], member?: GroupMemberRow): string {
  const hit = candidates.find((c) => c.address === address);
  if (hit) {
    return [hit.title || hit.sid || "", hit.agent || "", hit.machine || ""]
      .filter(Boolean)
      .join(" · ");
  }
  if (member) return member.sid;
  const parsed = parseSessionAddress(address);
  return parsed ? parsed.sid : address;
}

/** `2027-01-02T17:20:01` → `17:20` (this client's zone); anything else → "". */
export function clockTime(at: string | undefined): string {
  const text = String(at || "");
  if (!text) return "";
  const date = new Date(text);
  if (Number.isNaN(date.getTime())) return "";
  const pad = (n: number) => String(n).padStart(2, "0");
  return `${pad(date.getHours())}:${pad(date.getMinutes())}`;
}

/**
 * A member is picked, never typed (host, 2027-01-02 「成员应该支持选择才对」): the rows are the
 * sessions the daemon answered, each a tick box, and what the page hands up is the address
 * that row carries.
 */
export function MemberPicker({
  candidates,
  picked,
  onToggle,
  testPrefix,
}: {
  candidates: GroupCandidate[];
  picked: Record<string, boolean>;
  onToggle: (address: string) => void;
  testPrefix: string;
}) {
  const { t } = useI18n();
  const [query, setQuery] = useState("");
  const count = Object.values(picked).filter(Boolean).length;
  if (candidates.length === 0) {
    return (
      <p className="grp-hint" data-testid={`${testPrefix}-none`}>
        {t("groups.noCandidates")}
      </p>
    );
  }
  const shown = filterCandidates(candidates, query);
  return (
    <div data-testid={`${testPrefix}-list`} style={{ marginTop: 6 }}>
      <div style={{ display: "flex", gap: 8, alignItems: "center" }}>
        <input
          className="grp-filter"
          data-testid={`${testPrefix}-filter`}
          value={query}
          placeholder={t("groups.pickFilter")}
          onChange={(e) => setQuery(e.target.value)}
        />
        <span className="grp-mm" data-testid={`${testPrefix}-count`}>
          {t("groups.picked", { n: String(count) })}
        </span>
      </div>
      <div className="grp-pick">
        {shown.map((c) => (
          <label key={c.address} className="grp-pk">
            <input
              type="checkbox"
              data-testid={`${testPrefix}-pick-${c.sid || c.address}`}
              checked={Boolean(picked[c.address])}
              onChange={() => onToggle(c.address)}
            />
            <span className="grp-av">{(c.title || c.sid || "?").slice(0, 1)}</span>
            <span>{c.title || c.sid || c.address}</span>
            <em>{[c.agent, c.machine].filter(Boolean).join(" · ")}</em>
          </label>
        ))}
      </div>
    </div>
  );
}

/**
 * The left column's 群 list: one row a group — its mark, its name, the last thing said in it
 * and when. Clicking a row enters that group; there is no 「打开」 button, the row is the door.
 */
export function GroupList({
  groups,
  histories,
  activeGroupId = null,
  onPick,
  onNew,
  linked = true,
  error = null,
}: {
  groups: GroupRow[] | null;
  /** Each group's loaded conversation, for the last-message preview — absent = not read yet. */
  histories?: Record<string, GroupMessage[]>;
  activeGroupId?: string | null;
  onPick?: (group_id: string) => void;
  onNew?: () => void;
  linked?: boolean;
  error?: string | null;
}) {
  const { t } = useI18n();
  const rows = Array.isArray(groups) ? groups : [];
  return (
    <>
      <div className="grp-head">
        <span>{t("groups.title")}</span>
        <span className="n" data-testid="groups-count">
          {rows.length}
        </span>
        <span className="sp" />
        {onNew ? (
          <button
            type="button"
            className="grp-new"
            data-testid="groups-new"
            title={t("groups.new")}
            onClick={onNew}
          >
            ＋
          </button>
        ) : null}
      </div>
      <div className="grp-list" data-testid="groups-list">
        {error ? (
          <div className="switch-banner" role="alert" data-testid="groups-error">
            {t("groups.loadFailed", { msg: error })}
          </div>
        ) : null}
        {!linked ? (
          <p className="grp-hint" data-testid="groups-unlinked">
            {t("groups.unlinked")}
          </p>
        ) : null}
        {rows.length === 0 && linked && !error ? (
          <p className="grp-hint" data-testid="groups-empty">
            {t("groups.empty")}
          </p>
        ) : null}
        {rows.map((row) => {
          const name = row.name || row.group_id;
          const said = (histories?.[row.group_id] || []).slice(-1)[0];
          const members = (row.members || []).length;
          return (
            <button
              key={row.group_id}
              type="button"
              className={`grp-row${row.group_id === activeGroupId ? " on" : ""}`}
              data-testid={`group-row-${row.group_id}`}
              onClick={() => onPick?.(row.group_id)}
            >
              <span className="grp-av">{name.slice(0, 1)}</span>
              <span className="grp-txt">
                <span className="grp-nm">
                  {name}
                  {row.paused_at ? (
                    <span className="grp-tag" data-testid={`group-paused-${row.group_id}`}>
                      {t("groups.paused")}
                    </span>
                  ) : null}
                </span>
                <span className="grp-pv">
                  {said ? said.text : t("groups.memberCount", { n: String(members) })}
                </span>
              </span>
              <span className="grp-tm">{said ? clockTime(said.at) : ""}</span>
            </button>
          );
        })}
      </div>
    </>
  );
}

/** The one thing a group's conversation needs to say about a message's names. */
function Mentions({ row, candidates }: { row: GroupMessage; candidates: GroupCandidate[] }) {
  const names = (row.mention || []).map((address) => senderName(address, candidates)).filter(Boolean);
  if (names.length === 0) return null;
  return (
    <div className="grp-mm" data-testid="group-msg-mentions">
      {names.map((n) => `@${n}`).join(" ")}
    </div>
  );
}

/**
 * The main area once a group is entered: its name and size at the top, everything said in it
 * below, and a box that says who the next message goes to. Nobody named wakes only the
 * gardener (design §08), so the box says that outright rather than leaving the host to guess.
 */
export function GroupPane({
  group,
  messages,
  candidates = [],
  error = null,
  onSend,
  onOpenSession,
  onOpenSettings,
  settingsOpen = false,
}: {
  group: GroupRow | null;
  messages: GroupMessage[];
  candidates?: GroupCandidate[];
  error?: string | null;
  onSend?: (p: {
    group_id: string;
    message: string;
    mention: string[];
  }) => Promise<{ ok: boolean; text?: string; error?: string }>;
  onOpenSession?: (target: GroupSessionTarget) => void;
  onOpenSettings?: () => void;
  settingsOpen?: boolean;
}) {
  const { t } = useI18n();
  const [draft, setDraft] = useState("");
  const [mention, setMention] = useState<Record<string, boolean>>({});
  const [atOpen, setAtOpen] = useState(false);
  const [busy, setBusy] = useState(false);
  const [note, setNote] = useState<string | null>(null);
  const endRef = useRef<HTMLDivElement | null>(null);

  // Entering another group is another conversation: a half-typed line and a mention ticked
  // for the group left behind must not be sent to the one now on screen.
  const groupId = group?.group_id || "";
  useEffect(() => {
    setDraft("");
    setMention({});
    setAtOpen(false);
    setNote(null);
  }, [groupId]);

  useEffect(() => {
    // jsdom（测试）里没有 scrollIntoView：读到了才滚，没这个方法的宿主照常渲染。
    const end = endRef.current;
    if (end && typeof end.scrollIntoView === "function") end.scrollIntoView({ block: "end" });
  }, [messages.length, groupId]);

  const members = useMemo(() => {
    if (!group) return [];
    return (group.members || [])
      .map((m) => memberAddress(group.user_id || "", m))
      .filter(Boolean);
  }, [group]);

  const named = members.filter((address) => mention[address]);
  const gardener = group?.gardener ? parseSessionAddress(group.gardener) : null;

  async function send(): Promise<void> {
    if (!onSend || !group || !draft.trim()) return;
    setBusy(true);
    try {
      const res = await onSend({
        group_id: group.group_id,
        message: draft,
        mention: named,
      });
      if (res?.ok) {
        setDraft("");
        setMention({});
        setAtOpen(false);
        setNote(null);
      } else {
        setNote(t("groups.sendFailed", { msg: res?.error || "" }));
      }
    } catch (e) {
      setNote(t("groups.sendFailed", { msg: String((e as Error)?.message || e) }));
    } finally {
      setBusy(false);
    }
  }

  if (!group) {
    return (
      <div className="grp-pane" data-testid="group-pane">
        <div className="grp-talk">
          <p className="grp-hint" data-testid="group-none">
            {t("groups.pickOne")}
          </p>
        </div>
      </div>
    );
  }

  const name = group.name || group.group_id;
  return (
    <div className="grp-pane" data-testid="group-pane">
      <div className="grp-talk">
        <div className="grp-chead">
          <span className="grp-av">{name.slice(0, 1)}</span>
          <div>
            <div className="grp-gn" data-testid="group-pane-name">
              {name}
            </div>
            <div className="grp-meta">
              {t("groups.memberCount", { n: String(members.length) })}
              {group.paused_at ? ` · ${t("groups.paused")}` : ""}
            </div>
          </div>
          <span className="sp" />
          <button
            type="button"
            className="grp-ghost"
            data-testid="group-members-btn"
            aria-pressed={settingsOpen}
            onClick={() => onOpenSettings?.()}
          >
            {t("groups.members")}
          </button>
        </div>

        <div className="grp-stream" data-testid="group-stream">
          {error ? (
            <div className="switch-banner" role="alert" data-testid="group-history-error">
              {t("groups.historyFailed", { msg: error })}
            </div>
          ) : null}
          {messages.length === 0 && !error ? (
            <div className="grp-sysmsg" data-testid="group-stream-empty">
              {t("groups.noMessages")}
            </div>
          ) : null}
          {messages.map((row, i) => {
            const mine = isHostAddress(row.from || "");
            const who = mine ? t("groups.me") : senderName(row.from || "", candidates);
            return (
              <div
                key={`${row.at || ""}-${i}`}
                className={`grp-msg${mine ? " me" : ""}`}
                data-testid="group-msg"
              >
                {mine ? null : <span className="grp-av">{who.slice(0, 1)}</span>}
                <div>
                  <div className="grp-who">
                    <b>{who}</b>
                    {clockTime(row.at)}
                  </div>
                  <div className="grp-body">{row.text}</div>
                  <Mentions row={row} candidates={candidates} />
                </div>
              </div>
            );
          })}
          <div ref={endRef} />
        </div>

        {note ? (
          <div className="grp-hint" role="status" data-testid="group-note">
            {note}
          </div>
        ) : null}

        <div className="grp-composer">
          <div className="grp-cbox">
            <textarea
              data-testid="group-draft"
              value={draft}
              placeholder={t("groups.sendTo", { name })}
              onChange={(e) => setDraft(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === "Enter" && !e.shiftKey) {
                  e.preventDefault();
                  void send();
                }
              }}
            />
            <div className="grp-cfoot">
              <button
                type="button"
                className="grp-ghost"
                data-testid="group-at-btn"
                aria-pressed={atOpen}
                onClick={() => setAtOpen((v) => !v)}
              >
                @
              </button>
              <span className="hint" data-testid="group-at-hint">
                {named.length === 0
                  ? t("groups.atHintNobody")
                  : `${t("groups.atHintWho")}${named
                      .map((a) => senderName(a, candidates))
                      .join("、")}`}
              </span>
              <button
                type="button"
                className="grp-send"
                data-testid="group-send"
                disabled={busy || !draft.trim()}
                onClick={() => void send()}
              >
                {t("groups.send")}
              </button>
            </div>
            {atOpen ? (
              <div className="grp-pick" data-testid="group-at-pick">
                {members.length === 0 ? (
                  <p className="grp-mm" style={{ padding: "6px 9px", margin: 0 }}>
                    {t("groups.noMembers")}
                  </p>
                ) : null}
                {members.map((address) => (
                  <button
                    key={address}
                    type="button"
                    className="grp-pk"
                    style={{ width: "100%", border: 0, background: "transparent", cursor: "pointer" }}
                    data-testid={`group-mention-${parseSessionAddress(address)?.sid || address}`}
                    aria-pressed={Boolean(mention[address])}
                    onClick={() =>
                      setMention((cur) => ({ ...cur, [address]: !cur[address] }))
                    }
                  >
                    <span className="grp-av">
                      {senderName(address, candidates).slice(0, 1)}
                    </span>
                    <span>{memberLine(address, candidates)}</span>
                    {mention[address] ? <em>@</em> : null}
                  </button>
                ))}
              </div>
            ) : null}
          </div>
        </div>
      </div>
    </div>
  );
}

/**
 * The drawer on the right of a group's conversation: who is in it, the gardener, and the
 * three settings — rename, pause, delete. It sits where the session page's inspector sits,
 * so the conversation keeps its width until the host asks for the settings.
 */
export function GroupDrawer({
  group,
  candidates = [],
  onEdit,
  onDelete,
  onOpenSession,
  onAddMember,
  onClose,
}: {
  group: GroupRow;
  candidates?: GroupCandidate[];
  onEdit?: (p: {
    group_id: string;
    name?: string;
    paused?: boolean;
    add?: string[];
    remove?: string[];
  }) => Promise<{ ok: boolean; error?: string }>;
  onDelete?: (p: { group_id: string }) => Promise<{ ok: boolean; error?: string }>;
  onOpenSession?: (target: GroupSessionTarget) => void;
  onAddMember?: () => void;
  onClose?: () => void;
}) {
  const { t } = useI18n();
  const [name, setName] = useState(group.name || "");
  const [busy, setBusy] = useState(false);
  const [confirm, setConfirm] = useState(false);
  const [note, setNote] = useState<string | null>(null);

  useEffect(() => {
    setName(group.name || "");
    setConfirm(false);
    setNote(null);
  }, [group.group_id, group.name]);

  async function run(
    fn: () => Promise<{ ok: boolean; error?: string }> | undefined,
  ): Promise<void> {
    setBusy(true);
    try {
      const res = await fn();
      if (res && !res.ok) setNote(String(res.error || "refused"));
      else setNote(null);
    } catch (e) {
      setNote(String((e as Error)?.message || e));
    } finally {
      setBusy(false);
    }
  }

  const members = (group.members || [])
    .map((m) => ({ member: m, address: memberAddress(group.user_id || "", m) }))
    .filter((r) => r.address);
  const gardener = group.gardener ? parseSessionAddress(group.gardener) : null;

  return (
    <aside className="grp-drawer" data-testid="group-drawer">
      <div className="grp-dhead">
        <span>{t("groups.settings")}</span>
        <span className="sp" />
        <button
          type="button"
          className="grp-x"
          data-testid="group-drawer-close"
          onClick={() => onClose?.()}
        >
          ✕
        </button>
      </div>
      {note ? (
        <div className="grp-dsec" role="alert" data-testid="group-drawer-note">
          {note}
        </div>
      ) : null}

      <div className="grp-dsec">
        <h4>{t("groups.members")}</h4>
        {members.length === 0 ? <div className="grp-mm">{t("groups.noMembers")}</div> : null}
        {members.map(({ member, address }) => (
          <div className="grp-mem" key={address} data-testid={`group-member-${member.sid}`}>
            <span className="grp-av">{memberLine(address, candidates, member).slice(0, 1)}</span>
            <span className="grp-mn">
              {memberLine(address, candidates, member)}
              <div className="grp-mm">{member.sid}</div>
            </span>
            {onOpenSession ? (
              <button
                type="button"
                className="grp-x"
                data-testid={`group-open-${member.sid}`}
                onClick={() =>
                  onOpenSession({ address, machine_id: member.machine_id, sid: member.sid })
                }
              >
                {t("groups.openSession")}
              </button>
            ) : null}
            <button
              type="button"
              className="grp-x"
              disabled={busy}
              data-testid={`group-remove-${member.sid}`}
              onClick={() => void run(() => onEdit?.({ group_id: group.group_id, remove: [address] }))}
            >
              {t("groups.remove")}
            </button>
          </div>
        ))}
        {onAddMember ? (
          <button
            type="button"
            className="grp-ghost"
            style={{ marginTop: 6 }}
            data-testid="group-add-open"
            onClick={() => onAddMember()}
          >
            {t("groups.addMember")}
          </button>
        ) : null}
      </div>

      <div className="grp-dsec">
        <h4>{t("groups.gardener")}</h4>
        {group.gardener ? (
          <div className="grp-mem" data-testid={`group-gardener-${group.group_id}`}>
            <span className="grp-av y">{t("groups.gardenerMark")}</span>
            <span className="grp-mn">
              {memberLine(group.gardener, candidates)}
              {gardener ? <div className="grp-mm">{`${t("groups.gardener")} · ${gardener.machine_id}`}</div> : null}
            </span>
            {onOpenSession && gardener ? (
              <button
                type="button"
                className="grp-x"
                data-testid={`group-open-gardener-${group.group_id}`}
                onClick={() => onOpenSession(gardener)}
              >
                {t("groups.openSession")}
              </button>
            ) : null}
          </div>
        ) : (
          <div className="grp-mm">{t("groups.noGardener")}</div>
        )}
      </div>

      <div className="grp-dsec">
        <h4>{t("groups.rename")}</h4>
        <input
          className="grp-edit"
          data-testid="group-rename-input"
          value={name}
          placeholder={t("groups.renamePlaceholder")}
          onChange={(e) => setName(e.target.value)}
        />
        <button
          type="button"
          className="grp-ghost"
          disabled={busy || !name.trim() || name.trim() === (group.name || "")}
          data-testid="group-rename"
          onClick={() => void run(() => onEdit?.({ group_id: group.group_id, name: name.trim() }))}
        >
          {t("groups.rename")}
        </button>
      </div>

      <div className="grp-dsec">
        <button
          type="button"
          className="grp-ghost"
          disabled={busy}
          data-testid="group-pause"
          onClick={() =>
            void run(() => onEdit?.({ group_id: group.group_id, paused: !group.paused_at }))
          }
        >
          {group.paused_at ? t("groups.resume") : t("groups.pause")}
        </button>{" "}
        <button
          type="button"
          className="grp-ghost"
          style={{ color: "var(--red)" }}
          disabled={busy}
          data-testid="group-delete"
          onClick={() => {
            if (confirm) void run(() => onDelete?.({ group_id: group.group_id }));
            else setConfirm(true);
          }}
        >
          {confirm ? t("groups.deleteConfirm") : t("groups.delete")}
        </button>
      </div>
    </aside>
  );
}

/** The two dialogs a group page needs: a new group, and a new member for the group on screen. */
export function GroupDialogs({
  newOpen = false,
  addTo = null,
  candidates = [],
  existing = [],
  onCreate,
  onAdd,
  onClose,
}: {
  newOpen?: boolean;
  /** The group a member is being added to, or null. */
  addTo?: GroupRow | null;
  candidates?: GroupCandidate[];
  /** The addresses already in `addTo`, which the picker must not offer again. */
  existing?: string[];
  onCreate?: (p: {
    name: string;
    members: string[];
  }) => Promise<{ ok: boolean; group_id?: string; error?: string }>;
  onAdd?: (p: { group_id: string; add: string[] }) => Promise<{ ok: boolean; error?: string }>;
  onClose?: () => void;
}) {
  const { t } = useI18n();
  const [name, setName] = useState("");
  const [newPick, setNewPick] = useState<Record<string, boolean>>({});
  const [addPick, setAddPick] = useState<Record<string, boolean>>({});
  const [busy, setBusy] = useState(false);
  const [note, setNote] = useState<string | null>(null);

  useEffect(() => {
    if (newOpen) {
      setName("");
      setNewPick({});
      setNote(null);
    }
  }, [newOpen]);
  useEffect(() => {
    if (addTo) {
      setAddPick({});
      setNote(null);
    }
  }, [addTo?.group_id]);

  async function create(): Promise<void> {
    if (!onCreate) return;
    const members = Object.keys(newPick).filter((address) => newPick[address]);
    setBusy(true);
    try {
      const res = await onCreate({ name: name.trim(), members });
      if (res?.ok) onClose?.();
      else setNote(t("groups.createFailed", { msg: res?.error || "" }));
    } catch (e) {
      setNote(t("groups.createFailed", { msg: String((e as Error)?.message || e) }));
    } finally {
      setBusy(false);
    }
  }

  async function add(): Promise<void> {
    if (!onAdd || !addTo) return;
    const picked = Object.keys(addPick).filter((address) => addPick[address]);
    if (picked.length === 0) return;
    setBusy(true);
    try {
      const res = await onAdd({ group_id: addTo.group_id, add: picked });
      if (res?.ok) onClose?.();
      else setNote(String(res?.error || "refused"));
    } catch (e) {
      setNote(String((e as Error)?.message || e));
    } finally {
      setBusy(false);
    }
  }

  const inGroup = new Set(existing);
  const addable = candidates.filter((c) => !inGroup.has(c.address));

  return (
    <>
      {newOpen ? (
        <div className="grp-mask" data-testid="group-new-dialog">
          <div className="grp-dlg">
            <h3>{t("groups.new")}</h3>
            <input
              data-testid="group-new-name"
              value={name}
              placeholder={t("groups.newName")}
              onChange={(e) => setName(e.target.value)}
            />
            <MemberPicker
              candidates={candidates}
              picked={newPick}
              onToggle={(address) => setNewPick((cur) => ({ ...cur, [address]: !cur[address] }))}
              testPrefix="group-new-member"
            />
            {note ? <div className="grp-mm">{note}</div> : null}
            <div className="grp-dfoot">
              <button type="button" className="grp-ghost" data-testid="group-new-cancel" onClick={() => onClose?.()}>
                {t("groups.cancel")}
              </button>
              <button
                type="button"
                className="grp-send"
                disabled={busy}
                data-testid="group-create"
                onClick={() => void create()}
              >
                {t("groups.create")}
              </button>
            </div>
          </div>
        </div>
      ) : null}

      {addTo ? (
        <div className="grp-mask" data-testid="group-add-dialog">
          <div className="grp-dlg">
            <h3>{`${t("groups.addMember")} · ${addTo.name || addTo.group_id}`}</h3>
            <MemberPicker
              candidates={addable}
              picked={addPick}
              onToggle={(address) => setAddPick((cur) => ({ ...cur, [address]: !cur[address] }))}
              testPrefix="group-add-member"
            />
            {note ? <div className="grp-mm">{note}</div> : null}
            <div className="grp-dfoot">
              <button type="button" className="grp-ghost" data-testid="group-add-cancel" onClick={() => onClose?.()}>
                {t("groups.cancel")}
              </button>
              <button
                type="button"
                className="grp-send"
                disabled={busy || Object.values(addPick).every((v) => !v)}
                data-testid="group-add-confirm"
                onClick={() => void add()}
              >
                {t("groups.addConfirm")}
              </button>
            </div>
          </div>
        </div>
      ) : null}
    </>
  );
}
