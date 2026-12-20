"use strict";
/**
 * path-origin.test.js — 一份文件属于哪台机器，由它带来的来源（origin）说了算。
 *
 * 宿主 2026-12-19：两台机器的 home 都叫 `/Users/argszero` 时，远端会话答回的根把本机项目
 * 盖住了 —— 主进程按路径前缀猜归属（`remoteSessionOfPath`），本机文件被当成另一台机器的
 * 文件，`list_files` 带着 `remote|…` 的 session_id 过隧道，回来的是那边的旧快照。
 *
 * 字符串分不出机器，补前缀判断也分不出，所以归属不猜：请求自己带来 origin。本文件钉住四
 * 条：没带 origin 的是本机；远程 origin 剥一层就是连接键；本机命令不带 session_id；远程那
 * 台没连着就抛错，绝不回落本机。
 */

const { test } = require("node:test");
const assert = require("node:assert");

const {
  isRemoteSessionId,
  originForSession,
  sidOfOrigin,
  resolveFileConn,
} = require("../path-origin");

const MACHINE = "bbaf5ee7";
const REMOTE_SID = `remote|${MACHINE}|s_261214_0924_a21a1c72`;
const LOCAL_SID = "s_261214_0924_a21a1c72";
const REMOTE_ORIGIN = `remote|${REMOTE_SID}`;
/** 两台机器的 home 同名 —— 这条路径既是本机项目里的文件，也是那台机器上的同一个名字。 */
const SAME_PATH = "/Users/argszero/work/project/src/main.py";

const localConn = { name: "local", connected: true };
const remoteConn = { name: "remote", connected: true };

const ports = (over = {}) => ({
  getConn: (sid) => (sid === REMOTE_SID ? remoteConn : null),
  requireConn: () => localConn,
  ...over,
});

test("originForSession：远程会话给 remote|<sid>，本机会话给 null", () => {
  assert.equal(isRemoteSessionId(REMOTE_SID), true);
  assert.equal(isRemoteSessionId(LOCAL_SID), false);
  assert.equal(originForSession(REMOTE_SID), REMOTE_ORIGIN);
  assert.equal(originForSession(LOCAL_SID), null);
});

test("sidOfOrigin：没带 origin 的文件是本机的，命令不带 session_id", () => {
  assert.equal(sidOfOrigin(undefined), null);
  assert.equal(sidOfOrigin(null), null);
  assert.equal(sidOfOrigin(""), null);
});

test("sidOfOrigin：remote|<sid> 剥掉外层 remote| 就是连接键", () => {
  assert.equal(sidOfOrigin(REMOTE_ORIGIN), REMOTE_SID);
});

test("sidOfOrigin：认不出的 origin 抛错，不读成本机", () => {
  // 读成本机正是这次要修的那类错误：一个认不出的来源落回本机，等于把同名的本机文件
  // 当成了它。
  for (const bad of ["remote|", "s_261214_0924_a21a1c72", "/Users/argszero", 7]) {
    assert.throws(() => sidOfOrigin(bad), /invalid origin/, `应为非法：${String(bad)}`);
  }
});

test("resolveFileConn：本机文件走本机连接，sid 为 null", () => {
  for (const origin of [undefined, null]) {
    const { sid, conn } = resolveFileConn(origin, ports());
    assert.equal(sid, null);
    assert.equal(conn, localConn);
  }
});

test("resolveFileConn：远程文件走那台机器的连接，sid 是它的连接键", () => {
  const { sid, conn } = resolveFileConn(REMOTE_ORIGIN, ports());
  assert.equal(sid, REMOTE_SID);
  assert.equal(conn, remoteConn);
});

test("同一条路径，带不带 origin 是两个归属", () => {
  // 两台机器的 home 同名，路径字符串一模一样；分开它们的只有 origin。
  const mine = resolveFileConn(null, ports());
  const theirs = resolveFileConn(REMOTE_ORIGIN, ports());
  assert.equal(mine.conn, localConn);
  assert.equal(mine.sid, null);
  assert.equal(theirs.conn, remoteConn);
  assert.equal(theirs.sid, REMOTE_SID);
});

test("resolveFileConn：那台机器断着就抛错，绝不回落本机", () => {
  let asked = 0;
  const refuse = ports({
    getConn: () => ({ connected: false }),
    requireConn: () => {
      asked += 1;
      return localConn;
    },
  });
  assert.throws(() => resolveFileConn(REMOTE_ORIGIN, refuse), /not connected/);
  // 没连上就连本机连接也不该去要：落到本机等于打开另一台机器上的同名文件。
  assert.equal(asked, 0);
  // 连接压根不存在（会话没被打开过）同样拒绝。
  assert.throws(() => resolveFileConn(REMOTE_ORIGIN, ports({ getConn: () => null })), /not connected/);
});
