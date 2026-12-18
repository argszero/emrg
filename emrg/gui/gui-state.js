// gui-state.js — P4 of the GUI multi-session rant (2026-08-10T15:07:19)
//
// gui_state.json persistence: { openSessions: [{sid, projectName, projectPath,
// openedAt, lastActive}], activeSid }.
//
// This slice (P4 slice 1) covers the WRITE path (main.js keeps open sessions
// alive across switches, persists them, and exposes close/get IPC). The READ
// path (restore on boot + sidebar UI) lands in P4 slice 2.
//
// Design notes (from the rant):
// - Open sessions = cross-agent tabs (aligned with the TUI multi-open model).
// - Cap 20: never persist more than the cap.
// - Write is atomic (.tmp + rename) so a crash mid-write never corrupts state.
//
// **The array order is the sidebar order (issue #3022).** A session's position is fixed
// when it is opened and moved only by the user dragging its row; activity never reorders
// anything. So every function here preserves the order it is handed, and the one thing
// `lastActive` decides is which entry the cap drops — the longest inactive. A sort by
// `lastActive` here would move a row under the reader's eyes the moment that session
// received a message, which is the defect this rule exists to prevent.
"use strict";

const fs = require("fs");
const path = require("path");

const DEFAULT_CAP = 20;

// 项目名是路径最后一段，两种分隔符都切。远程会话的项目路径来自另一台机器：Windows 上写的
// `C:\Users\Administrator\.emrg\global\evolution\emrg` 在 macOS 上 path.basename 不按反斜杠
// 切，整条路径成了"项目名"，侧边栏一行被撑满（宿主 2026-12-15T21:03）。
function projectNameOf(projectPath) {
  const s = String(projectPath || "");
  const parts = s.split(/[\\/]+/).filter(Boolean);
  return parts[parts.length - 1] || s;
}

function guiStatePath(homeDir) {
  return path.join(homeDir, ".emrg", "global", "gui_state.json");
}

// 远程会话的目录在拥有它的那台机器上，所以切过去时 `openSession` 拿到的路径是空串
// （main.js 的 `isRemoteSessionId` 分支）。要求路径非空会把这个条目当垃圾：下一次
// `addOpened` 把整张表按幸存者重建，于是打开任何一个会话都把侧边栏的远程行一次抹光。
// 只有 `remote|…` 这一种 id 允许空路径，本机会话仍必须带路径。
const REMOTE_SID = /^remote\|/;

function isOpenEntry(s) {
  if (!s || typeof s.sid !== "string" || !s.sid) return false;
  if (typeof s.projectPath !== "string") return false;
  return !!s.projectPath || REMOTE_SID.test(s.sid);
}

// Which entry the cap drops first: the one inactive longest. A missing stamp is the
// oldest there is, and the index breaks ties, so the answer never depends on how stable
// the sort happens to be.
function oldestFirst(entries) {
  return entries
    .map((entry, index) => ({ entry, index }))
    .sort((a, b) => {
      const cmp = String(a.entry.lastActive || "").localeCompare(String(b.entry.lastActive || ""));
      return cmp !== 0 ? cmp : a.index - b.index;
    });
}

// Keep at most `cap`, dropping the longest-inactive entries. `keepSid` is never dropped:
// it is the session that was just opened, and evicting it would leave the caller holding
// a row for a session that is not in the list.
function trimToCap(entries, cap = DEFAULT_CAP, keepSid = null) {
  if (entries.length <= cap) return { kept: entries, evicted: [] };
  const droppable = entries.filter((s) => s.sid !== keepSid);
  const drop = new Set(
    oldestFirst(droppable)
      .slice(0, entries.length - cap)
      .map((x) => x.entry.sid)
  );
  return {
    kept: entries.filter((s) => !drop.has(s.sid)),
    evicted: entries.filter((s) => drop.has(s.sid)).map((s) => s.sid),
  };
}

// 清洗 openSessions：跳过失效条目（缺 sid/projectPath），**保持数组顺序**，只按
// 「最久没有活动」裁到 cap（默认 20）。写盘前与恢复（slice 2）共用同一规则。
function sanitizeOpenSessions(list, cap = DEFAULT_CAP) {
  return trimToCap((list || []).filter(isOpenEntry), cap).kept;
}

// 恢复时的白名单（issue #3350）：盘上保存的打开会话里，哪些可以重开。
//
// `knownSids` 是 daemon 的 **agent 注册表**里真实存在的会话 id 集合，或者 null —— 读不到
// 注册表。null 不是「一条都不存在」：读失败给出的答案是「不知道」，而把「不知道」当成
// 「不存在」删条目，正是重启后侧边栏塌空的那条路。空集合同理，一个刚起来的 daemon 报
// 零个会话与读失败在这一层无法区分，所以也不窄化。
//
// 顺序保持入参顺序（issue #3022 的位置规则由调用方接住），入参不被修改。
function restorableOpenSessions(saved, knownSids) {
  const entries = (saved || []).filter(isOpenEntry);
  const known = !!knownSids && typeof knownSids.has === "function" && knownSids.size > 0;
  if (!known) return entries;
  return entries.filter((e) => knownSids.has(e.sid));
}

// A session opened for the first time goes to the TOP of the list. One already open keeps
// both its position and its `openedAt` — only `lastActive` moves, and only the cap reads
// it. The evicted sids are returned so the caller can drop their connections as well,
// rather than keeping a live connection behind a row that no longer exists.
function addOpened(entries, entry, cap = DEFAULT_CAP) {
  const valid = (entries || []).filter(isOpenEntry);
  if (valid.some((s) => s.sid === entry.sid)) return { entries: valid, evicted: [] };
  const { kept, evicted } = trimToCap([entry, ...valid], cap, entry.sid);
  return { entries: kept, evicted };
}

// Apply a drag: the named sids take exactly the order given, and any entry the caller did
// not name keeps its relative position after them. An unknown sid is skipped rather than
// inserted as a hole.
function reorderOpenSessions(entries, sids) {
  const remaining = new Set((entries || []).filter(isOpenEntry).map((s) => s.sid));
  const bySid = new Map((entries || []).filter(isOpenEntry).map((s) => [s.sid, s]));
  const next = [];
  for (const sid of sids || []) {
    if (!remaining.has(sid)) continue;
    next.push(bySid.get(sid));
    remaining.delete(sid);
  }
  for (const entry of entries || []) {
    if (!remaining.has(entry.sid)) continue;
    next.push(entry);
    remaining.delete(entry.sid);
  }
  return next;
}

// 原子写：tmp + rename（镜像 install-info.json 原子写 #569 模式）。
// 目录缺失 → 创建。写失败 → 抛（调用方捕获并记录，不阻断主流程）。
function saveGuiState(homeDir, state) {
  const p = guiStatePath(homeDir);
  fs.mkdirSync(path.dirname(p), { recursive: true });
  const tmp = p + ".tmp";
  fs.writeFileSync(tmp, JSON.stringify(state, null, 2) + "\n", "utf8");
  fs.renameSync(tmp, p);
}

module.exports = {
  projectNameOf,
  guiStatePath,
  sanitizeOpenSessions,
  restorableOpenSessions,
  addOpened,
  reorderOpenSessions,
  trimToCap,
  saveGuiState,
  DEFAULT_CAP,
};
