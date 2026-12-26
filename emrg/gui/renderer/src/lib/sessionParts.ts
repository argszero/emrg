/**
 * sessionParts.ts — 会话地址的六段，一个地方派生（宿主 2026-12-26）。
 *
 * A session address is `base64({"user_id","mid","aid","sid"})@emrg` (`emrg/address.py`).
 * The host read one row of the search card and asked for the whole thing: agent name and
 * its aid, machine name and its mid, session name and its sid. Before this the row printed
 * `agent · sid`, and a remote id's `mid` and `sid` were glued by a bar, so neither could be
 * read off the screen nor typed into the search box.
 *
 * One rule, one place: the row prints these fields and the search box matches them, so a
 * field that shows up must be findable and a field that is findable must show.
 */
import { machineIdOfRemote } from "./sidebar";

/** What the six fields are derived from — a `SessionHit`, or any row that names as much. */
export interface SessionPartsSource {
  sid: string;
  title?: string;
  agent?: string;
  aid?: string;
  mid?: string;
  machine?: string;
}

/** One address part, named as the address names it. */
export interface SessionField {
  key: "agent" | "aid" | "machine" | "mid" | "session" | "sid";
  value: string;
}

/** The six field names, in the order a host reads them off an address. */
export const SESSION_FIELD_KEYS = ["agent", "aid", "machine", "mid", "session", "sid"] as const;

/**
 * The session's own id.
 *
 * A remote id (`remote|<machine>|<session>`, `emrg/server/relay.py`) carries the machine in
 * its first part; the session's id is the rest, and a row printing the whole thing is the
 * bar the host reported.
 */
export function sessionIdPart(sid: string): string {
  const raw = sid || "";
  if (!raw.startsWith("remote|")) return raw;
  const rest = raw.slice("remote|".length);
  const bar = rest.indexOf("|");
  return bar === -1 ? rest : rest.slice(bar + 1);
}

/** The six parts, each under its own name; a part nobody reported is empty, never invented. */
export function sessionFields(src: SessionPartsSource): SessionField[] {
  const sid = sessionIdPart(src.sid || "");
  const mid = (src.mid || "") || machineIdOfRemote(src.sid || "");
  return [
    { key: "agent", value: src.agent || "" },
    { key: "aid", value: src.aid || "" },
    { key: "machine", value: src.machine || "" },
    { key: "mid", value: mid },
    { key: "session", value: src.title || sid },
    { key: "sid", value: sid },
  ];
}

/** One row's second line: `agent emrg · aid a_… · machine mbp · mid m_… · session … · sid …`. */
export function sessionFieldLine(src: SessionPartsSource): string {
  return sessionFields(src)
    .map((f) => `${f.key} ${f.value || "—"}`)
    .join(" · ");
}

/**
 * What the search box matches: all six parts plus the raw id it was handed.
 *
 * The raw id stays in because a host who pasted `remote|…|…` off a log is looking for that
 * row; the six parts are in because a host who remembers only the machine or the agent's id
 * is looking for the same row.
 */
export function sessionSearchText(src: SessionPartsSource): string {
  return [src.sid || "", ...sessionFields(src).map((f) => f.value)].join("\n");
}
