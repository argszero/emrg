"use strict";
/**
 * path-origin.js — 一份文件属于哪台机器，由它带来的来源（origin）说了算，不由路径猜。
 *
 * 宿主 2026-12-19：两台机器的 home 都叫 `/Users/argszero` 时，远端会话答回的根把本机项目
 * 盖住了 —— 主进程原来按路径前缀猜归属（`remoteSessionOfPath`），于是本机文件被当成另一台
 * 机器的文件，`list_files` 带着 `remote|…` 的 session_id 过隧道，返回的是那边的旧快照。
 * 字符串分不出机器，补前缀判断也分不出，所以归属不再猜：文件请求自己带来来源。
 *
 * origin 的形状：
 *   - `null`（或缺席）：本机文件；
 *   - `remote|<sid>`：文件在那条连接 `<sid>` 的机器上，`<sid>` 是 GUI 的连接键，即整串远程
 *     会话 id（`remote|<machine>|<session>`）—— 解析时剥掉最外层 `remote|` 就是它。
 *
 * 三条规则：
 *   1. 本机文件 → 本机连接，命令不带 session_id（当前会话是不是远程与它无关）；
 *   2. 远程文件、那台机器连着 → 走它的连接，命令带那条 session_id；
 *   3. 远程文件、那台机器断着 → 抛错，绝不回落本机 —— 回落等于把同名的本机文件当成它。
 *
 * 判断住在纯模块里，`main.js` 只接 IPC（它 require electron、不被单测执行）。
 */

/** 会话 id 带 `remote|<machine>|<session>` 前缀即远程会话（`emrg/server/relay.py` 同一条）。 */
const REMOTE_PREFIX = "remote|";

function isRemoteSessionId(sessionId) {
  return typeof sessionId === "string" && sessionId.startsWith(REMOTE_PREFIX);
}

/** 一条会话的文件来源：远程会话 → `remote|<sid>`，本机会话 → null。 */
function originForSession(sessionId) {
  return isRemoteSessionId(sessionId) ? `${REMOTE_PREFIX}${sessionId}` : null;
}

/**
 * origin → 连接键。本机（null / undefined / 空串）答 null。
 * 认不出的形状直接抛：把它读成本机，正是这次要修的那类错误。
 */
function sidOfOrigin(origin) {
  if (origin === null || origin === undefined || origin === "") return null;
  if (typeof origin !== "string" || !origin.startsWith(REMOTE_PREFIX)) {
    throw new Error(`invalid origin: ${String(origin)}`);
  }
  const sid = origin.slice(REMOTE_PREFIX.length);
  if (!sid) throw new Error("invalid origin: empty session");
  return sid;
}

/**
 * 一条文件命令走哪条连接。
 *
 * @param {string|null|undefined} origin 文件带来的来源
 * @param {{getConn: (sid: string) => any, requireConn: () => any}} ports
 * @returns {{sid: string|null, conn: any}}
 */
function resolveFileConn(origin, { getConn, requireConn }) {
  const sid = sidOfOrigin(origin);
  if (sid === null) return { sid: null, conn: requireConn() };
  const own = typeof getConn === "function" ? getConn(sid) : null;
  if (!own || !own.connected) {
    throw new Error(
      `remote session ${sid} is not connected — this file is on another machine and cannot be read from here`,
    );
  }
  return { sid, conn: own };
}

module.exports = {
  REMOTE_PREFIX,
  isRemoteSessionId,
  originForSession,
  sidOfOrigin,
  resolveFileConn,
};
