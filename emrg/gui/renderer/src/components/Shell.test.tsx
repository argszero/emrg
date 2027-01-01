import { afterEach, describe, expect, it, vi } from "vitest";
import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import type { ReactNode } from "react";
import { Shell } from "./Shell";
import { DaemonBridgeProvider } from "./DaemonBridgeProvider";
import { I18nProvider } from "../lib/i18n";
import type { DaemonEventFrame } from "../lib/daemonBridge";

/**
 * Shell.test.tsx — Batch 5 slice 3：聊天回路接线测试。
 * 模拟 preload 的 window.emrg（多订阅者通道），通过 emit 投递 daemon 事件帧，
 * 验证：会话自动选择、侧边栏切换、transcript 按 sid 切片、连接状态指示、
 * 断连横幅、无会话发送提示。
 */

/** 模拟 preload 暴露的 window.emrg（与 ipcRenderer.on 语义一致） */
function mockEmrg() {
  const listeners = new Set<(evt: DaemonEventFrame) => void>();
  const onEvent = vi.fn((cb: (evt: DaemonEventFrame) => void) => {
    listeners.add(cb);
    return () => listeners.delete(cb);
  });
  const sendMessage = vi.fn().mockResolvedValue({ requestId: "req-9" });
  // DialogHost 用到的 IPC 通道（Batch 5 slice 4）：对话框数据加载 + 直接执行类指令
  const clearSession = vi.fn().mockResolvedValue({ ok: true });
  // issue #3078：`/rename <标题>` 一步改名要走的通道（DialogHost.renameNow）
  const renameSession = vi.fn().mockResolvedValue({ ok: true });
  const compactSession = vi.fn().mockResolvedValue({ ok: true });
  const listAgents = vi.fn().mockResolvedValue([{ name: "emrg", path: "/p/emrg" }]);
  // issue #2978：搜索浮层问「全部 agent 的全部会话」——一次请求，无参数
  const listAllSessions = vi.fn().mockResolvedValue({ sessions: [] });
  const listTasks = vi.fn().mockResolvedValue([{ name: "evo", type: "evolution", enabled: true, session_id: "evo", agent_path: "/p/emrg" }]);
  const listRants = vi.fn().mockResolvedValue([{ timestamp: "2026-08-26T12:00:00+08:00", agent: "emrg", status: "pending", message: "x" }]);
  // 宿主 2027-01-01：定时消息页 —— 整机列表与按 schedule_id 删除
  const listScheduled = vi.fn().mockResolvedValue([
    {
      schedule_id: "sch-1",
      session_id: "s1",
      session_title: "Alpha",
      session_found: true,
      message: "the build is green",
      rules: [{ cron: "0 8 * * *" }],
      next_at: "2027-01-01T08:00:00+08:00",
    },
  ]);
  const cancelScheduled = vi.fn().mockResolvedValue({ ok: true, schedule_id: "sch-1" });
  const listMemories = vi.fn().mockResolvedValue([]);
  const listSkills = vi.fn().mockResolvedValue({ skills: [], shadows: [] });
  const listHistory = vi.fn().mockResolvedValue({ messages: [] });
  // Issue #2349 part 2/2: the prompts the host typed in this session, as the daemon
  // holds them (oldest first) — the list the composer's ↑ walks.
  const listInputHistory = vi.fn().mockResolvedValue({ entries: ["first", "second"], hasMore: false });
  // issue #3026：右栏两个文件树 —— 两个根由主进程解析，目录一层一层问 daemon
  const listFiles = vi.fn().mockResolvedValue({ entries: [], truncated: false });
  // issue #3070：右栏编辑器读文件的那条通道。它必须在这儿有一份，否则
  // `DaemonBridgeProvider` 读到的 `window.emrg.readFile` 是 undefined，而桥把缺失当成
  // 「这个构建读不了文件」——两种情况在界面上只差一行说明，在接线层必须分得开。
  const readFile = vi.fn().mockResolvedValue({
    content: "",
    binary: false,
    truncated: false,
    totalLines: null,
    size: null,
  });
  const sessionRoots = vi.fn().mockResolvedValue({
    agentRoot: "/p/emrg",
    sessionRoot: "/p/emrg/.emrg/sessions/s1",
  });
  // Batch 5 slice 8：任务 CRUD + Rant 提交（window.emrg 桥已暴露，main.js IPC 在列）
  const taskCreate = vi.fn().mockResolvedValue({ ok: true });
  const taskUpdate = vi.fn().mockResolvedValue({ ok: true });
  const taskDelete = vi.fn().mockResolvedValue({ ok: true });
  const taskTemplateList = vi.fn().mockResolvedValue([{ name: "journal" }]);
  // issue #2490：间隔下限由 daemon 上报 —— 这里刻意给 120（不是渲染层曾写死的 60），
  // 于是「表单拿到的就是上报值」这件事在接线层可断言。
  const taskLimits = vi.fn().mockResolvedValue({ minInterval: 120 });
  const sendRant = vi.fn().mockResolvedValue({ ok: true, count: 11 });
  // Host, 2026-12-16: machine id → name, for the sidebar's remote session label.
  const listMachines = vi.fn().mockResolvedValue({ machines: [], linked: true, error: null });
  const restartDaemon = vi.fn().mockResolvedValue({ ok: true });
  // 升级（宿主 2026-12-15 / 12-23）：界面把要装的 tag 交给 main，下载与校验在那一边，
  // 替换交给独立进程；init 里 can_self_update 为真的是能自更新的安装版。
  const installUpdate = vi.fn().mockResolvedValue({ ok: true, file: "/tmp/emrg/EMRG.exe" });
  const applyUpdate = vi.fn().mockResolvedValue({ ok: true });
  const init = vi.fn().mockResolvedValue({ can_self_update: true });
  const setModel = vi.fn().mockResolvedValue({ ok: true });
  const setSandbox = vi.fn().mockResolvedValue({ ok: true });
  const setSandboxRoots = vi.fn().mockResolvedValue({ ok: true });
  const triggerTask = vi.fn().mockResolvedValue({ ok: true });
  const switchSession = vi.fn().mockResolvedValue({ ok: true });
  // issue #3251：没有会话时发送要先开一条 —— 主进程本地生成 id，不问 daemon。
  const newSession = vi.fn().mockResolvedValue({ session_id: "s-new" });
  // Rant 2026-11-18T18:41:06 item 8: closing an open session is a channel of its own —
  // the main process disconnects it and keeps the data on disk.
  const closeSession = vi.fn().mockResolvedValue({ ok: true });
  // issue #3022：拖拽调序交给主进程 —— 它落盘并广播，渲染层自己不排第二遍。
  const reorderOpenSessions = vi.fn().mockResolvedValue({ openSessions: [] });
  // Rant 2026-10-29T14:21:57: the stop button must reach the daemon for a turn this
  // client did not start, so the bridge it calls has to exist here.
  const cancel = vi.fn().mockResolvedValue({ ok: true });
  (window as unknown as { emrg?: unknown }).emrg = {
    onEvent,
    init,
    sendMessage,
    clearSession,
    compactSession,
    listAgents,
    listAllSessions,
    listTasks,
    listRants,
    listMemories,
    listSkills,
    listHistory,
    listInputHistory,
    listFiles,
    readFile,
    sessionRoots,
    taskCreate,
    taskUpdate,
    taskDelete,
    taskTemplateList,
    taskLimits,
    listScheduled,
    cancelScheduled,
    sendRant,
    listMachines,
    restartDaemon,
    installUpdate,
    applyUpdate,
    setModel,
    setSandbox,
    setSandboxRoots,
    triggerTask,
    switchSession,
    closeSession,
    reorderOpenSessions,
    cancel,
    renameSession,
    newSession,
  };
  return {
    listeners,
    onEvent,
    init,
    sendMessage,
    clearSession,
    listAgents,
    listAllSessions,
    listTasks,
    listScheduled,
    cancelScheduled,
    listRants,
    listHistory,
    listInputHistory,
    readFile,
    listFiles,
    sessionRoots,
    taskCreate,
    taskUpdate,
    taskDelete,
    taskTemplateList,
    taskLimits,
    sendRant,
    listMachines,
    restartDaemon,
    installUpdate,
    applyUpdate,
    setModel,
    setSandbox,
    setSandboxRoots,
    triggerTask,
    switchSession,
    closeSession,
    reorderOpenSessions,
    cancel,
    renameSession,
    newSession,
    emit: (evt: DaemonEventFrame) => listeners.forEach((cb) => cb(evt)),
  };
}

function wrapper(children: ReactNode) {
  return (
    <I18nProvider lang="en">
      <DaemonBridgeProvider>{children}</DaemonBridgeProvider>
    </I18nProvider>
  );
}

/**
 * `activeSid` is optional on the frame and the omission means something: the main
 * process always sends it, while a backend that predates the field sends the list
 * alone. Passing nothing keeps the frame in that older shape, so the tests that
 * predate this field keep measuring what they measured.
 */
function openSessionsFrame(
  entries: { sid: string; title?: string; projectName?: string }[],
  activeSid?: string | null,
): DaemonEventFrame {
  return {
    type: "open_sessions",
    data: activeSid === undefined ? { openSessions: entries } : { openSessions: entries, activeSid },
  };
}

function sessionsFrame(sessions: { session_id: string; title?: string }[]): DaemonEventFrame {
  return { type: "sessions", data: { sessions } };
}

function deltaFrame(sid: string, text: string): DaemonEventFrame {
  return { type: "message_delta", sid, data: { chunks: [{ request_id: `req-${sid}`, content: text }] } };
}

/** 向输入框输入文本（纯文本框：userEvent.type 打真字符，onChange 逐字收） */
async function typeIntoComposer(text: string) {
  const input = await screen.findByTestId("composer-input");
  await userEvent.type(input, text);
}

describe("Shell (Batch 5 slice 3 chat wiring)", () => {
  it("the session's sandbox tier is the daemon's: a broadcast moves the chip, a click asks (rant 2026-09-30T09:30:16, GUI half)", async () => {
    const m = mockEmrg();
    render(wrapper(<Shell />));
    await waitFor(() => expect(m.onEvent).toHaveBeenCalledTimes(1));
    m.emit(openSessionsFrame([{ sid: "s1", title: "Alpha" }]));
    await waitFor(() => expect(screen.getAllByTestId("open-session-item")).toHaveLength(1));
    // Nothing has reported a tier yet → the chip shows its own default, which is not
    // a claim about the daemon (the store key is absent, not "workspace-write").
    await waitFor(() => expect(screen.getByTestId("sandbox-workspace-write").getAttribute("aria-pressed")).toBe("true"));
    // A tier set in the TUI arrives as this frame — the chip follows the daemon.
    m.emit({ type: "sandbox_set", sid: "s1", data: { type: "sandbox_set", session_id: "s1", mode: "read-only" } });
    await waitFor(() => expect(screen.getByTestId("sandbox-read-only").getAttribute("aria-pressed")).toBe("true"));
    expect(screen.getByTestId("sandbox-workspace-write").getAttribute("aria-pressed")).toBe("false");
    // Clicking asks the daemon and moves nothing by itself.
    await userEvent.click(screen.getByTestId("sandbox-danger-full-access"));
    await waitFor(() => expect(m.setSandbox).toHaveBeenCalledWith({ sessionId: "s1", mode: "danger-full-access" }));
    expect(screen.getByTestId("sandbox-read-only").getAttribute("aria-pressed")).toBe("true");
  });

  it("the session's extra writable roots are the daemon's too: the frame moves the chip, and the click opens the one surface that can name one (rant 2026-10-09T09:43:39, GUI half)", async () => {
    const m = mockEmrg();
    render(wrapper(<Shell />));
    await waitFor(() => expect(m.onEvent).toHaveBeenCalledTimes(1));
    m.emit(openSessionsFrame([{ sid: "s1", title: "Alpha" }]));
    await waitFor(() => expect(screen.getAllByTestId("open-session-item")).toHaveLength(1));
    // Nobody has asked yet → the chip is there but claims no count: `0` would be a
    // state the daemon never reported (same rule as the tier chip above it).
    await waitFor(() => expect(screen.getByTestId("sandbox-roots-open")).toHaveTextContent("Roots"));
    expect(screen.getByTestId("sandbox-roots-open")).not.toHaveTextContent("Roots 0");
    // A root added by the TUI (or another GUI) arrives as this frame and the chip follows.
    m.emit({
      type: "sandbox_roots",
      sid: "s1",
      data: { type: "sandbox_roots", session_id: "s1", op: "add", roots: ["/tmp/scratch"] },
    });
    await waitFor(() => expect(screen.getByTestId("sandbox-roots-open")).toHaveTextContent("Roots 1"));
    // The click sends nothing but the read the dialog needs on open — the whole point
    // of this test: preload → provider → bridge → dialog is a chain of four names, and
    // a name missing from any of them ends as a dialog that opens and says nothing.
    await userEvent.click(screen.getByTestId("sandbox-roots-open"));
    await waitFor(() => expect(screen.getByTestId("sandbox-roots-dialog")).toBeInTheDocument());
    await waitFor(() => expect(m.setSandboxRoots).toHaveBeenCalledWith({ sessionId: "s1", op: "list", path: "" }));
    expect(screen.getByTestId("sandbox-roots-row")).toHaveAttribute("data-root", "/tmp/scratch");
    // Type a path and add it: the op leaves on the same chain, and the list on screen
    // does **not** move by itself — only the daemon's next frame may move it.
    await userEvent.type(screen.getByTestId("sandbox-roots-path"), "/tmp/other");
    await userEvent.click(screen.getByTestId("sandbox-roots-add"));
    await waitFor(() => expect(m.setSandboxRoots).toHaveBeenCalledWith({ sessionId: "s1", op: "add", path: "/tmp/other" }));
    expect(screen.getAllByTestId("sandbox-roots-row")).toHaveLength(1);
  });

  afterEach(() => {
    delete (window as unknown as { emrg?: unknown }).emrg;
  });

  it("renders the chat loop (transcript + composer) without window.emrg (degradation)", async () => {
    render(wrapper(<Shell />));
    await waitFor(() => expect(screen.getByTestId("transcript-view")).toBeInTheDocument());
    expect(screen.getByTestId("composer")).toBeInTheDocument();
    expect(screen.getByTestId("session-column-aside")).toBeInTheDocument();
    // 无 emrg → 连接状态点灰色（未连接）
    expect(screen.getByTestId("conn-status").querySelector(".conn-dot")?.className).toContain("gray");
  });

  it("a roots read that fails is swallowed instead of escaping as an unhandled rejection (issue #3026)", async () => {
    // The inspector's two roots come from the main process, and a build whose preload
    // lacks the channel **rejects** rather than answering. Shell owes that rejection a
    // handler: without one it escapes as an unhandled rejection — a console error in the
    // app, and a red suite in CI (measured: run 44472804661, where a test removed
    // `window.emrg` while this call was in flight and the renderer step failed on it).
    // `process` is not in the renderer's type set — `tsconfig.json` names exactly two
    // type packages, neither Node's — so it is reached through the global object by
    // shape, the same cast this file already uses for `window.emrg`. (Measured: an
    // ancestor `@types/node` made a plain `process.on` green locally and TS2591 red on
    // CI's Linux leg, where the renderer tree is installed on its own.)
    const host = globalThis as unknown as {
      process?: {
        on: (event: "unhandledRejection", handler: (reason: unknown) => void) => void;
        off: (event: "unhandledRejection", handler: (reason: unknown) => void) => void;
      };
    };
    const seen: unknown[] = [];
    const onRejection = (reason: unknown) => seen.push(reason);
    host.process?.on("unhandledRejection", onRejection);
    try {
      const m = mockEmrg();
      m.sessionRoots.mockRejectedValue(new Error("sessionRoots unavailable"));
      render(wrapper(<Shell />));
      await waitFor(() => expect(m.onEvent).toHaveBeenCalledTimes(1));
      m.emit(openSessionsFrame([{ sid: "s1", title: "Alpha" }]));
      await waitFor(() => expect(m.sessionRoots).toHaveBeenCalled());
      // Flush the microtask queue the rejection would travel on.
      await new Promise((resolve) => setTimeout(resolve, 20));
      expect(seen).toEqual([]);
      expect(screen.getByTestId("transcript-view")).toBeInTheDocument();
    } finally {
      host.process?.off("unhandledRejection", onRejection);
    }
  });

  it("auto-selects the first open session and renders its transcript from broadcasts", async () => {
    const m = mockEmrg();
    render(wrapper(<Shell />));
    await waitFor(() => expect(m.onEvent).toHaveBeenCalledTimes(1));
    m.emit(openSessionsFrame([{ sid: "s1", title: "Alpha" }, { sid: "s2", title: "Beta" }]));
    m.emit(sessionsFrame([{ session_id: "s1", title: "Alpha" }, { session_id: "s2", title: "Beta" }]));
    await waitFor(() => expect(screen.getAllByTestId("open-session-item")).toHaveLength(2));
    // 自动选中第一个会话 → s1 条目带 active
    expect(screen.getAllByTestId("open-session-item")[0].className).toContain("active");
    // s1 的 delta 到达 → transcript 显示
    m.emit(deltaFrame("s1", "Hello from s1"));
    await waitFor(() => expect(screen.getByText("Hello from s1")).toBeInTheDocument());
  });

  it("clicking a sidebar session switches the transcript to that session (sid-scoped)", async () => {
    const m = mockEmrg();
    render(wrapper(<Shell />));
    await waitFor(() => expect(m.onEvent).toHaveBeenCalledTimes(1));
    m.emit(openSessionsFrame([{ sid: "s1", title: "Alpha" }, { sid: "s2", title: "Beta" }]));
    await waitFor(() => expect(screen.getAllByTestId("open-session-item")).toHaveLength(2));
    // 两个会话都有内容，但 s1 激活 → 只显示 s1
    m.emit(deltaFrame("s1", "content-one"));
    m.emit(deltaFrame("s2", "content-two"));
    await waitFor(() => expect(screen.getByText("content-one")).toBeInTheDocument());
    expect(screen.queryByText("content-two")).not.toBeInTheDocument();
    // 点击 s2 → 激活切换，transcript 显示 s2 内容
    const s2 = screen.getAllByTestId("open-session-item").find((el) => el.dataset.sid === "s2");
    expect(s2).toBeTruthy();
    fireEvent.click(s2 as HTMLElement);
    await waitFor(() => expect(screen.getByText("content-two")).toBeInTheDocument());
    expect(screen.queryByText("content-one")).not.toBeInTheDocument();
    expect((screen.getAllByTestId("open-session-item").find((el) => el.dataset.sid === "s2"))?.className).toContain("active");
  });

  /**
   * The screen shows the session the backend says is current, not the one that
   * happens to sit first in the list (rant 2026-11-18T18:41:06).
   *
   * The list is ordered by last activity, so its first row is a guess at the
   * backend's current session and a wrong one whenever the host has clicked around:
   * after a reload the window would show B while the backend still had A, and every
   * later "act on the current session" landed on the wrong session.
   */
  it("采用后台报告的当前会话，而不是列表里的第一条", async () => {
    const m = mockEmrg();
    render(wrapper(<Shell />));
    await waitFor(() => expect(m.onEvent).toHaveBeenCalledTimes(1));
    // 「Beta」在列表里排第二，后台说当前会话是它。
    m.emit(openSessionsFrame([{ sid: "s1", title: "Alpha" }, { sid: "s2", title: "Beta" }], "s2"));
    await waitFor(() => expect(screen.getAllByTestId("open-session-item")).toHaveLength(2));
    const item = (sid: string) => screen.getAllByTestId("open-session-item").find((el) => el.dataset.sid === sid);
    await waitFor(() => expect(item("s2")?.className).toContain("active"));
    expect(item("s1")?.className).not.toContain("active");
  });

  it("点击会话条目时告诉后台（switchSession），不只换屏幕", async () => {
    const m = mockEmrg();
    render(wrapper(<Shell />));
    await waitFor(() => expect(m.onEvent).toHaveBeenCalledTimes(1));
    m.emit(openSessionsFrame([{ sid: "s1", title: "Alpha" }, { sid: "s2", title: "Beta" }]));
    await waitFor(() => expect(screen.getAllByTestId("open-session-item")).toHaveLength(2));
    const s2 = screen.getAllByTestId("open-session-item").find((el) => el.dataset.sid === "s2");
    expect(s2).toBeTruthy();
    fireEvent.click(s2 as HTMLElement);
    // 后台跟着换 —— 只有屏幕换了的话，之后所有「以当前会话为准」的操作仍落在 s1 上。
    await waitFor(() => expect(m.switchSession).toHaveBeenCalledWith({ sessionId: "s2" }));
  });

  it("#2351：rewind_result 让 Shell 从落盘历史重建该会话，而不是删掉手里最后 N 行", async () => {
    // The defect this pins: `rewind_result` used to be the requesting client's own
    // business, and a client that answered it by deleting its last N rows stayed right
    // only while it still held them. The daemon now broadcasts the frame to every
    // connection subscribed to the session — so the rule is "whoever is told the history
    // was rewritten rebuilds from the file", and the rebuild is this effect. Without it
    // the transcript is cleared and never refilled: measured, deleting the effect left
    // all 686 renderer tests green.
    const m = mockEmrg();
    let rewritten = false;
    m.listHistory.mockImplementation(() =>
      Promise.resolve(
        rewritten
          ? { messages: [{ record_index: 0, kind: "message", role: "user", content: "kept row" }], hasMore: false }
          : { messages: [], hasMore: false },
      ),
    );
    render(wrapper(<Shell />));
    await waitFor(() => expect(m.onEvent).toHaveBeenCalledTimes(1));
    m.emit(openSessionsFrame([{ sid: "s1", title: "Alpha" }]));
    await waitFor(() => expect(m.listHistory).toHaveBeenCalledTimes(1));
    // A row that arrived live — the rewind removes it, and the file after the rewrite
    // no longer holds it.
    m.emit(deltaFrame("s1", "the row the rewind removed"));
    await waitFor(() => expect(screen.getByText("the row the rewind removed")).toBeInTheDocument());

    rewritten = true;
    m.emit({
      type: "rewind_result",
      sid: "s1",
      data: {
        type: "rewind_result",
        session_id: "s1",
        ok: true,
        record_index: 1,
        kept_count: 1,
        removed_count: 1,
        removed: [{ record_index: 1, kind: "message", role: "assistant" }],
      },
    });
    // ① the file is read again — this is the assertion the effect alone satisfies
    await waitFor(() => expect(m.listHistory).toHaveBeenCalledTimes(2));
    // ② what the rebuilt transcript shows comes from the file, not from the rows the
    //    client happened to hold
    await waitFor(() => expect(screen.getByText("kept row")).toBeInTheDocument());
    expect(screen.queryByText("the row the rewind removed")).not.toBeInTheDocument();
  });

  it("loads a session's history as records and replays them like the live stream (rant 2026-09-20T18:58:44)", async () => {
    const m = mockEmrg();
    // 一条远超 80 字的助手消息 + 一轮工具 + 收尾文本：旧路径取 preview 只会显示 81 字，
    // 且工具活动整条不显示（list_history 当时不发 tool_result）。
    const long = `L${"o".repeat(600)}ng`;
    const records = [
      { record_index: 0, kind: "message", role: "user", content: "看看这个仓库" },
      {
        record_index: 1,
        kind: "message",
        role: "assistant",
        content: long,
        tool_calls: [{ id: "c1", function: { name: "bash", arguments: '{"intent":"list the files"}' } }],
      },
      { record_index: 2, kind: "tool_result", tool_call_id: "c1", tool_name: "bash", content: "a\nb\n" },
      { record_index: 3, kind: "message", role: "assistant", content: "结论：一切正常。" },
    ];
    // 桥的替身照 daemon 的两种回答来回答（缺省模式 = preview 截断、只有消息；records 模式
    // = 完整记录序列）——于是「GUI 改回缺省模式」这个真实退化会在这里变红，而不是只断言
    // 一个参数名。
    m.listHistory.mockImplementation((p: { includeRecords?: boolean }) =>
      Promise.resolve(
        p?.includeRecords
          ? { messages: records, hasMore: false }
          : {
              messages: [
                { record_index: 0, role: "user", content: "看看这个仓库", preview: "看看这个仓库" },
                { record_index: 1, role: "assistant", content: long, preview: `${long.slice(0, 80)}…` },
              ],
              hasMore: false,
            },
      ),
    );
    const { container } = render(wrapper(<Shell />));
    await waitFor(() => expect(m.onEvent).toHaveBeenCalledTimes(1));
    m.emit(openSessionsFrame([{ sid: "s1", title: "Alpha" }]));
    await waitFor(() => expect(m.listHistory).toHaveBeenCalledTimes(1));

    // 1) 问的是完整记录序列（不是 preview 截断的那一版）
    expect(m.listHistory).toHaveBeenCalledWith(
      expect.objectContaining({ sessionId: "s1", includeRecords: true }),
    );
    // 2) 正文完整（截断时这里只会出现 81 字）
    await waitFor(() => expect(screen.getByText(long)).toBeInTheDocument());
    // 3) 工具活动与 intent 在历史里也看得见
    await waitFor(() => expect(container.querySelectorAll(".tool-row")).toHaveLength(1));
    expect(container.querySelector(".tool-intent")?.textContent).toBe("list the files");
    expect(screen.getByText("结论：一切正常。")).toBeInTheDocument();
  });

  /**
   * 两页记录（更新的一页 + 更早的一页），桥的替身照 `before_index` 回答：带游标 = 更早那一页，
   * 不带 = 又一份最新页。于是「游标丢了」这个真实退化在断言里可辨，而不只是断言一个参数名。
   */
  function mockTwoHistoryPages(m: ReturnType<typeof mockEmrg>) {
    const newest = [
      { record_index: 4, kind: "message", role: "user", content: "newest-1" },
      { record_index: 5, kind: "message", role: "assistant", content: "newest-2" },
      { record_index: 6, kind: "message", role: "user", content: "newest-3" },
    ];
    const older = [
      { record_index: 1, kind: "message", role: "user", content: "older-1" },
      { record_index: 2, kind: "message", role: "assistant", content: "older-2" },
      { record_index: 3, kind: "message", role: "user", content: "older-3" },
    ];
    m.listHistory.mockImplementation((p: { beforeIndex?: number } = {}) =>
      Promise.resolve(
        p.beforeIndex != null
          ? { messages: older, hasMore: false }
          : { messages: newest, hasMore: true },
      ),
    );
    return { newest, older };
  }

  /** 打开一个会话，等第一页落定，再把滚动位置带到顶部（TranscriptView 的 capture 监听在 scrollTop<=2 时上翻）。 */
  async function openSessionAndScrollToTop(
    m: ReturnType<typeof mockEmrg>,
    container: HTMLElement,
    firstPageText: string,
  ) {
    await waitFor(() => expect(m.onEvent).toHaveBeenCalledTimes(1));
    m.emit(openSessionsFrame([{ sid: "s1", title: "Alpha" }]));
    await waitFor(() => expect(m.listHistory).toHaveBeenCalledTimes(1));
    // 第一页真的渲染出来（此时 hasMore 已落定 → canLoadOlder(hasMore, loading) 为真），再模拟上翻。
    await waitFor(() => expect(screen.getByText(firstPageText)).toBeInTheDocument());
    const viewport = container.querySelector<HTMLElement>('[data-testid="transcript-view"]');
    expect(viewport).not.toBeNull();
    Object.defineProperty(viewport, "scrollTop", { value: 0, configurable: true, writable: true });
    Object.defineProperty(viewport, "scrollHeight", { value: 1000, configurable: true });
    Object.defineProperty(viewport, "clientHeight", { value: 400, configurable: true });
    act(() => {
      // 真机上读者要上翻，先到的是滚轮；跟随开关只认输入（issue #3046）
      viewport!.dispatchEvent(new WheelEvent("wheel", { bubbles: true }));
      viewport!.dispatchEvent(new Event("scroll", { bubbles: false }));
    });
  }

  it("asks for the records BEFORE the oldest loaded one when scrolled to the top (rant 2026-09-20T18:58:44)", async () => {
    // 该 rant 的第三条缺陷是「分页会重复、会漏、会让更早内容不可达」，修法是游标改成
    // 最早已加载记录的绝对 record_index。游标一旦丢失，页 2 会再取一次最新页，而
    // `loaded` 会把整页滤空 —— 视图永不前进，且套件全绿（issue #1493 的变异臂实测）。
    const m = mockEmrg();
    const { older } = mockTwoHistoryPages(m);
    const { container } = render(wrapper(<Shell />));
    await openSessionAndScrollToTop(m, container, "newest-1");

    await waitFor(() => expect(m.listHistory).toHaveBeenCalledTimes(2));
    expect(m.listHistory).toHaveBeenNthCalledWith(
      2,
      expect.objectContaining({ sessionId: "s1", includeRecords: true, beforeIndex: 4 }),
    );
    // 更早一页确实进了视图，而不是被 `loaded` 去重滤空。
    await waitFor(() => expect(screen.getByText(older[0].content)).toBeInTheDocument());
  });

  it("clicking the load bar asks for the older page, same cursor as the scroll path (host report 2026-10-08)", async () => {
    // 宿主报障：「点击加载更早消息，没有任何效果」。断在接缝上：条形件的 onClick → Shell 的
    // onScrollTop（150ms 防抖）→ loadOlderHistory。滚动那条路一直是好的，两条路必须落到同一个
    // 游标上——所以这里断言的不是「回调被调用」，而是 daemon 真收到了 beforeIndex=4 那一页。
    const m = mockEmrg();
    const { older } = mockTwoHistoryPages(m);
    render(wrapper(<Shell />));
    await waitFor(() => expect(m.onEvent).toHaveBeenCalledTimes(1));
    m.emit(openSessionsFrame([{ sid: "s1", title: "Alpha" }]));
    await waitFor(() => expect(m.listHistory).toHaveBeenCalledTimes(1));
    await waitFor(() => expect(screen.getByText("newest-1")).toBeInTheDocument());

    fireEvent.click(screen.getByTestId("history-load-bar"));

    await waitFor(() => expect(m.listHistory).toHaveBeenCalledTimes(2));
    expect(m.listHistory).toHaveBeenNthCalledWith(
      2,
      expect.objectContaining({ sessionId: "s1", includeRecords: true, beforeIndex: 4 }),
    );
    await waitFor(() => expect(screen.getByText(older[0].content)).toBeInTheDocument());
  });

  it("prepends an older page as one block, keeping record order (rant 2026-09-20T18:58:44)", async () => {
    const m = mockEmrg();
    const { newest, older } = mockTwoHistoryPages(m);
    const { container } = render(wrapper(<Shell />));
    await openSessionAndScrollToTop(m, container, "newest-1");
    await waitFor(() => expect(screen.getByText(older[2].content)).toBeInTheDocument());

    // 文本在容器里的先后 = DOM 顺序：更早一页整块在当前页之前，且页内仍是记录顺序
    // （倒序 unshift 会让页内反而颠倒，这一条同时钉住「前插」和「不翻转」）。
    const text = container.querySelector('[data-testid="transcript-view"]')?.textContent ?? "";
    const at = (s: string) => text.indexOf(s);
    expect(at(older[0].content)).toBeGreaterThanOrEqual(0);
    expect(at(older[2].content)).toBeLessThan(at(newest[0].content));
    expect(at(older[0].content)).toBeLessThan(at(older[2].content));
  });

  it("the load bar stays silent on the first page when there is no earlier page (rant 2026-10-09T09:25:00)", async () => {
    // 「没有更早的页」这句话是**回答**，而首屏没人问过：vanilla `app.js:838-841` 首屏
    // 只有一个 `if (hasMore)` 分支，else 在翻页那条路径上。规则现在只有一处
    // （`lib/history.ts:loadBarKey`），这条断言钉住它在用户眼前的那一半。
    const m = mockEmrg();
    m.listHistory.mockResolvedValue({
      messages: [{ record_index: 1, kind: "message", role: "user", content: "only-1" }],
      hasMore: false,
    });
    render(wrapper(<Shell />));
    await waitFor(() => expect(m.onEvent).toHaveBeenCalledTimes(1));
    m.emit(openSessionsFrame([{ sid: "s1", title: "Alpha" }]));
    await waitFor(() => expect(screen.getByText("only-1")).toBeInTheDocument());
    expect(screen.queryByTestId("history-load-bar")).toBeNull();
  });

  it("after paging to the end the bar says so — and is a status line, not a control", async () => {
    const m = mockEmrg();
    const { older } = mockTwoHistoryPages(m); // 更早那页 hasMore:false = 翻到头了
    const { container } = render(wrapper(<Shell />));
    await openSessionAndScrollToTop(m, container, "newest-1");
    await waitFor(() => expect(screen.getByText(older[0].content)).toBeInTheDocument());
    const bar = screen.getByTestId("history-load-bar");
    expect(bar.tagName).toBe("DIV");
    expect(bar.textContent).toBe("No more history");
  });

  it("while an older page is in flight the bar is already not a control (rant 2026-10-09T09:25:00)", async () => {
    // 钉的是**生产读取点**，不是组件契约：`canLoadOlder(hasMore, loading)` 的 `loading`
    // 那一半到底会不会被渲染出来。只在每个 loader 的 `finally` 里 publish 时，`loading =
    // true` 从未到达渲染 —— 翻页途中顶部条仍是可点的 BUTTON，点下去在 `st.loading` 早退处
    // 什么也不做（宿主报障里「长得像能点、点下去是死的」那一类，换了一个分支）。复查
    // cyc20261009-151044 的否决就断在这里：把更早那页换成一个**未兑现**的 promise，
    // 在它还没落定时问 DOM 要标签名。`TranscriptView.test.tsx` 传 prop 看不见这一条。
    const m = mockEmrg();
    let release: (v: unknown) => void = () => {};
    const pending = new Promise((res) => { release = res; });
    const newest = [{ record_index: 4, kind: "message", role: "user", content: "newest-1" }];
    const older = [{ record_index: 1, kind: "message", role: "user", content: "older-1" }];
    m.listHistory.mockImplementation((p: { beforeIndex?: number } = {}) =>
      p.beforeIndex != null
        ? (pending as Promise<{ messages: unknown[]; hasMore: boolean }>)
        : Promise.resolve({ messages: newest, hasMore: true }),
    );
    render(wrapper(<Shell />));
    await waitFor(() => expect(m.onEvent).toHaveBeenCalledTimes(1));
    m.emit(openSessionsFrame([{ sid: "s1", title: "Alpha" }]));
    await waitFor(() => expect(m.listHistory).toHaveBeenCalledTimes(1));
    await waitFor(() => expect(screen.getByText("newest-1")).toBeInTheDocument());

    fireEvent.click(screen.getByTestId("history-load-bar"));
    await waitFor(() => expect(m.listHistory).toHaveBeenCalledTimes(2));
    // 此刻更早那页还没落定：条形件必须已经退化成状态文字。
    expect(screen.getByTestId("history-load-bar").tagName).toBe("DIV");

    // 落定之后仍然不是控件（翻到头了），并且更早那页真的进来了。
    act(() => release({ messages: older, hasMore: false }));
    await waitFor(() => expect(screen.getByText(older[0].content)).toBeInTheDocument());
    expect(screen.getByTestId("history-load-bar").tagName).toBe("DIV");
  });

  it("shows the connection status + model from the status broadcast", async () => {
    const m = mockEmrg();
    render(wrapper(<Shell />));
    await waitFor(() => expect(m.onEvent).toHaveBeenCalledTimes(1));
    m.emit({ type: "status", data: { connected: true, model: "claude-3.7" } });
    await waitFor(() => expect(screen.getByTestId("conn-status").textContent).toContain("claude-3.7"));
    expect(screen.getByTestId("conn-status").querySelector(".conn-dot")?.className).toContain("green");
  });

  it("shows the daemon's effective image capability, not a declaration (rant 2026-09-17T16:53:02)", async () => {
    const m = mockEmrg();
    render(wrapper(<Shell />));
    await waitFor(() => expect(m.onEvent).toHaveBeenCalledTimes(1));
    // 没有读数 → 没有标记：null 既不是 true 也不是 false（宣告"支持图片"要靠 daemon 说）
    m.emit({ type: "status", data: { connected: true, model: "claude-3.7" } });
    await waitFor(() => expect(screen.getByTestId("conn-status").textContent).toContain("claude-3.7"));
    expect(screen.queryByTestId("conn-vision")).not.toBeInTheDocument();

    m.emit({ type: "pong", data: { identity: { instance_id: "sv1" }, model: "claude-3.7", vision: true } });
    await waitFor(() => expect(screen.getByTestId("conn-vision").textContent).toBe("images"));
    expect(screen.getByTestId("conn-vision").className).toContain("on");

    // daemon 移动了生效值（/model 切到无视觉模型）→ 标记跟着变，不必等重连
    m.emit({ type: "config_applied", data: { model: "kimi-k2", vision: false, applied: ["vision"] } });
    await waitFor(() => expect(screen.getByTestId("conn-vision").textContent).toBe("no images"));
    expect(screen.getByTestId("conn-vision").className).toContain("off");

    // 断连后不再宣称任何能力（模型名也退回 disconnected 文案）
    m.emit({ type: "status", data: { connected: false } });
    await waitFor(() => expect(screen.queryByTestId("conn-vision")).not.toBeInTheDocument());
  });

  it("shows the disconnected banner when the active session broadcasts disconnected", async () => {
    const m = mockEmrg();
    render(wrapper(<Shell />));
    await waitFor(() => expect(m.onEvent).toHaveBeenCalledTimes(1));
    m.emit(openSessionsFrame([{ sid: "s1", title: "Alpha" }]));
    await waitFor(() => expect(screen.getAllByTestId("open-session-item")).toHaveLength(1));
    m.emit({ type: "disconnected", sid: "s1", data: {} });
    await waitFor(() => expect(screen.getByTestId("conn-banner")).toBeInTheDocument());
  });

  it("composer send with no active session shows the need-session hint", async () => {
    render(wrapper(<Shell />));
    await waitFor(() => expect(screen.getByTestId("composer-input")).toBeInTheDocument());
    await typeIntoComposer("hello");
    fireEvent.click(screen.getByTestId("composer-send"));
    await waitFor(() => expect(screen.getByText("Start a conversation first.")).toBeInTheDocument());
  });

  // ── Batch 5 slice 4：/指令路由 + 侧边栏按钮 ──

  it("/help command opens the help dialog", async () => {
    render(wrapper(<Shell />));
    await waitFor(() => expect(screen.getByTestId("composer-input")).toBeInTheDocument());
    await typeIntoComposer("/help");
    fireEvent.click(screen.getByTestId("composer-send"));
    await waitFor(() => expect(screen.getByTestId("help-dialog")).toBeInTheDocument());
    expect(screen.getAllByTestId("help-row").length).toBeGreaterThanOrEqual(16);
  });

  it("/rename with an active session opens the rename dialog", async () => {
    const m = mockEmrg();
    render(wrapper(<Shell />));
    await waitFor(() => expect(m.onEvent).toHaveBeenCalledTimes(1));
    m.emit(openSessionsFrame([{ sid: "s1", title: "Alpha" }]));
    m.emit(sessionsFrame([{ session_id: "s1", title: "Alpha" }]));
    await waitFor(() => expect(screen.getAllByTestId("open-session-item")).toHaveLength(1));
    await typeIntoComposer("/rename");
    fireEvent.click(screen.getByTestId("composer-send"));
    await waitFor(() => expect(screen.getByTestId("rename-dialog")).toBeInTheDocument());
  });

  /**
   * issue #3078 第 6 条：带参数的 `/rename` 一步做完，不弹面板；多词标题原样保留。
   * 参数先被切成多段再 join 回来——这条测试正是那个 join 的检验点：丢掉任何一段、
   * 或者只取第一个词，这里的断言都会红。
   */
  it("/rename with a title renames in one step and opens no panel", async () => {
    const m = mockEmrg();
    render(wrapper(<Shell />));
    await waitFor(() => expect(m.onEvent).toHaveBeenCalledTimes(1));
    m.emit(openSessionsFrame([{ sid: "s1", title: "Alpha" }]));
    m.emit(sessionsFrame([{ session_id: "s1", title: "Alpha" }]));
    await waitFor(() => expect(screen.getAllByTestId("open-session-item")).toHaveLength(1));
    await typeIntoComposer("/rename 十月 第三周 周报");
    fireEvent.click(screen.getByTestId("composer-send"));
    await waitFor(() =>
      expect(m.renameSession).toHaveBeenCalledWith({ sessionId: "s1", title: "十月 第三周 周报" }),
    );
    expect(screen.queryByTestId("rename-dialog")).toBeNull();
  });

  // The two entry points left the sidebar when it became the open-sessions list
  // (issue #2959) and landed in the session column's header; the band carried a second
  // pair until issue #3028 removed it, so these tests click the one that stayed.
  it("the session column's「+」opens the new-session dialog", async () => {
    render(wrapper(<Shell />));
    await waitFor(() => expect(screen.getByTestId("session-col-new")).toBeInTheDocument());
    fireEvent.click(screen.getByTestId("session-col-new"));
    await waitFor(() => expect(screen.getByTestId("new-session-dialog")).toBeInTheDocument());
  });

  it("the session column's search opens the overlay and a hit switches session", async () => {
    const m = mockEmrg();
    render(wrapper(<Shell />));
    await waitFor(() => expect(m.onEvent).toHaveBeenCalledTimes(1));
    // s2 is known to the daemon but not open, so the overlay is the only way to reach
    // it — which is exactly what the open-sessions column stopped offering.
    m.emit(sessionsFrame([{ session_id: "s1", title: "Alpha" }, { session_id: "s2", title: "Beta" }]));
    m.emit(openSessionsFrame([{ sid: "s1", title: "Alpha" }]));
    await waitFor(() => expect(screen.getAllByTestId("open-session-item")).toHaveLength(1));
    fireEvent.click(screen.getByTestId("session-col-search"));
    await waitFor(() => expect(screen.getByTestId("search-overlay")).toBeInTheDocument());
    fireEvent.change(screen.getByTestId("search-input"), { target: { value: "beta" } });
    const hit = await screen.findByTestId("search-hit");
    expect(hit).toHaveAttribute("data-sid", "s2");
    fireEvent.click(hit);
    await waitFor(() => expect(screen.queryByTestId("search-overlay")).not.toBeInTheDocument());
    expect(m.switchSession).toHaveBeenCalledWith({ sessionId: "s2" });
  });

  // issue #2978：浮层的历史面是**全部** agent 的会话，且每行按它自己的 agent 打开。
  // 这不只是「多一个来源」：以前只有 appState.sessions —— 当前 agent 那一份，于是别的
  // agent 的会话在框里根本不存在，宿主只能自己记住哪些 agent 搜得到。
  it("search overlay reaches every agent's sessions, and opens a row under its own agent", async () => {
    const m = mockEmrg();
    m.listAllSessions.mockResolvedValue({
      sessions: [
        { session_id: "s1", title: "Alpha", agent: "emrg", cwd: "/p/emrg", updated_at: new Date().toISOString() },
        { session_id: "s2", title: "别人的", agent: "aitokenpool", cwd: "/p/atp", updated_at: new Date().toISOString() },
      ],
    });
    render(wrapper(<Shell />));
    await waitFor(() => expect(m.onEvent).toHaveBeenCalledTimes(1));
    // 当前 agent 只认得 s1 —— s2 只存在于「全部 agent」那一次请求里。
    m.emit(sessionsFrame([{ session_id: "s1", title: "Alpha" }]));
    m.emit(openSessionsFrame([{ sid: "s1", title: "Alpha" }]));
    await waitFor(() => expect(screen.getAllByTestId("open-session-item")).toHaveLength(1));

    fireEvent.click(screen.getByTestId("session-col-search"));
    await waitFor(() => expect(screen.getByTestId("search-overlay")).toBeInTheDocument());
    // 一次请求够到全部 agent：不是每个 agent 各问一次。
    await waitFor(() => expect(m.listAllSessions).toHaveBeenCalledTimes(1));
    await waitFor(() => expect(screen.getByTestId("search-count")).toHaveTextContent("2"));

    // 只出现在 agent 名里的关键词，也能命中属于那个 agent 的会话。
    fireEvent.change(screen.getByTestId("search-input"), { target: { value: "aitokenpool" } });
    const hit = await screen.findByTestId("search-hit");
    expect(hit).toHaveAttribute("data-sid", "s2");
    fireEvent.click(hit);

    // 关键的一半：开在它自己的 agent 下，而不是当前激活的那一个。
    await waitFor(() =>
      expect(m.switchSession).toHaveBeenCalledWith({ sessionId: "s2", projectPath: "/p/atp" }),
    );
  });

  it("/clear with an active session calls clearSession and shows the cleared message", async () => {
    const m = mockEmrg();
    render(wrapper(<Shell />));
    await waitFor(() => expect(m.onEvent).toHaveBeenCalledTimes(1));
    m.emit(openSessionsFrame([{ sid: "s1", title: "Alpha" }]));
    await waitFor(() => expect(screen.getAllByTestId("open-session-item")).toHaveLength(1));
    await typeIntoComposer("/clear");
    fireEvent.click(screen.getByTestId("composer-send"));
    await waitFor(() => expect(screen.getByText("Current conversation cleared.")).toBeInTheDocument());
  });

  // ── Batch 5 slice 5：workspace 视图切换（vanilla switchView 语义） ──

  it("默认 sessions 视图：显示会话区（transcript/composer），不显示面板", async () => {
    render(wrapper(<Shell />));
    await waitFor(() => expect(screen.getByTestId("transcript-view")).toBeInTheDocument());
    expect(screen.getByTestId("composer")).toBeInTheDocument();
    expect(screen.queryByTestId("workspace-view")).not.toBeInTheDocument();
    expect(screen.queryByTestId("panel-agents")).not.toBeInTheDocument();
  });

  it("点击 nav-agents → 面板视图：显示项目面板，隐藏会话 chrome", async () => {
    render(wrapper(<Shell />));
    await waitFor(() => expect(screen.getByTestId("composer")).toBeInTheDocument());
    fireEvent.click(screen.getByTestId("nav-agents"));
    await waitFor(() => expect(screen.getByTestId("panel-agents")).toBeInTheDocument());
    expect(screen.getByTestId("nav-agents").className).toContain("active");
    // 面板视图隐藏会话 chrome（vanilla setWorkspaceChrome("panel")）
    expect(screen.queryByTestId("transcript-view")).not.toBeInTheDocument();
    expect(screen.queryByTestId("composer")).not.toBeInTheDocument();
  });

  it("点击当前激活面板 → toggle 回会话视图（vanilla 语义）", async () => {
    render(wrapper(<Shell />));
    await waitFor(() => expect(screen.getByTestId("composer")).toBeInTheDocument());
    fireEvent.click(screen.getByTestId("nav-agents"));
    await waitFor(() => expect(screen.getByTestId("panel-agents")).toBeInTheDocument());
    // 再点同一面板 → 关闭回会话
    fireEvent.click(screen.getByTestId("nav-agents"));
    await waitFor(() => expect(screen.queryByTestId("panel-agents")).not.toBeInTheDocument());
    expect(screen.getByTestId("composer")).toBeInTheDocument();
    expect(screen.getByTestId("nav-agents").className).not.toContain("active");
  });

  it("面板间切换：agents → tasks → settings", async () => {
    render(wrapper(<Shell />));
    await waitFor(() => expect(screen.getByTestId("composer")).toBeInTheDocument());
    fireEvent.click(screen.getByTestId("nav-agents"));
    await waitFor(() => expect(screen.getByTestId("panel-agents")).toBeInTheDocument());
    fireEvent.click(screen.getByTestId("nav-tasks"));
    await waitFor(() => expect(screen.getByTestId("panel-tasks")).toBeInTheDocument());
    expect(screen.queryByTestId("panel-agents")).not.toBeInTheDocument();
    fireEvent.click(screen.getByTestId("nav-settings"));
    await waitFor(() => expect(screen.getByTestId("panel-settings")).toBeInTheDocument());
    expect(screen.queryByTestId("panel-tasks")).not.toBeInTheDocument();
  });

  it("面板视图下点击会话条目 → 回会话视图并切换 sid", async () => {
    const m = mockEmrg();
    render(wrapper(<Shell />));
    await waitFor(() => expect(m.onEvent).toHaveBeenCalledTimes(1));
    m.emit(openSessionsFrame([{ sid: "s1", title: "Alpha" }, { sid: "s2", title: "Beta" }]));
    await waitFor(() => expect(screen.getAllByTestId("open-session-item")).toHaveLength(2));
    // 打开面板
    fireEvent.click(screen.getByTestId("nav-rants"));
    await waitFor(() => expect(screen.getByTestId("panel-rants")).toBeInTheDocument());
    // 点击 s2 → 回会话视图，s2 激活
    const s2 = screen.getAllByTestId("open-session-item").find((el) => el.dataset.sid === "s2");
    expect(s2).toBeTruthy();
    fireEvent.click(s2 as HTMLElement);
    await waitFor(() => expect(screen.queryByTestId("panel-rants")).not.toBeInTheDocument());
    expect(screen.getByTestId("composer")).toBeInTheDocument();
    expect((screen.getAllByTestId("open-session-item").find((el) => el.dataset.sid === "s2"))?.className).toContain("active");
    expect(screen.getByTestId("nav-sessions").className).toContain("active");
  });

  // ── Batch 5 slice 7：workspace 面板数据接线（真实 listAgents/listTasks/listRants） ──

  it("进入定时消息页 → 加载 listScheduled 并渲染行；删除走 cancelScheduled", async () => {
    const m = mockEmrg();
    render(wrapper(<Shell />));
    await waitFor(() => expect(screen.getByTestId("composer")).toBeInTheDocument());
    // 它是自己的一页：定时任务页不该替它加载（宿主 2027-01-01）
    fireEvent.click(screen.getByTestId("nav-tasks"));
    await waitFor(() => expect(screen.getByTestId("panel-tasks")).toBeInTheDocument());
    expect(m.listScheduled).not.toHaveBeenCalled();
    fireEvent.click(screen.getByTestId("nav-scheduled"));
    await waitFor(() => expect(m.listScheduled).toHaveBeenCalledTimes(1));
    await waitFor(() => expect(screen.getByTestId("scheduled-row")).toBeInTheDocument());
    expect(screen.getByTestId("scheduled-row")).toHaveTextContent("Alpha");
    expect(screen.getByTestId("scheduled-head")).toHaveTextContent("the build is green");
    // 行内确认：第一下只是问，第二下才删
    fireEvent.click(screen.getByTestId("row-delete"));
    expect(m.cancelScheduled).not.toHaveBeenCalled();
    fireEvent.click(screen.getByTestId("row-delete-confirm"));
    await waitFor(() => expect(m.cancelScheduled).toHaveBeenCalledWith({ schedule_id: "sch-1" }));
    await waitFor(() => expect(m.listScheduled).toHaveBeenCalledTimes(2));
  });

  it("进入任务面板 → 加载 listTasks 并渲染任务行", async () => {
    const m = mockEmrg();
    render(wrapper(<Shell />));
    await waitFor(() => expect(screen.getByTestId("composer")).toBeInTheDocument());
    fireEvent.click(screen.getByTestId("nav-tasks"));
    await waitFor(() => expect(m.listTasks).toHaveBeenCalledTimes(1));
    await waitFor(() => expect(screen.getByTestId("task-row")).toBeInTheDocument());
    expect(screen.getByTestId("task-row")).toHaveTextContent("evo");
  });

  it("任务行「打开会话」→ switchSession(sessionId, projectPath) + 回到会话视图（vanilla #924）", async () => {
    const m = mockEmrg();
    render(wrapper(<Shell />));
    await waitFor(() => expect(screen.getByTestId("composer")).toBeInTheDocument());
    fireEvent.click(screen.getByTestId("nav-tasks"));
    await waitFor(() => expect(screen.getByTestId("task-row")).toBeInTheDocument());
    // 打开会话按钮存在且可点（有 session_id）
    const openBtn = screen.getByTitle("Open session");
    expect(openBtn).toBeEnabled();
    fireEvent.click(openBtn);
    await waitFor(() =>
      expect(m.switchSession).toHaveBeenCalledWith({ sessionId: "evo", projectPath: "/p/emrg" }),
    );
    // 切回会话视图（transcript + composer 可见）
    await waitFor(() => expect(screen.getByTestId("composer")).toBeInTheDocument());
    expect(screen.queryByTestId("panel-tasks")).not.toBeInTheDocument();
  });

  it("切换被拒（issue #2637）：任务面板原地不动，拒绝出现在人操作的面板上，不写进没人看的转录", async () => {
    const m = mockEmrg();
    m.switchSession.mockRejectedValueOnce(new Error("boom-guard"));
    render(wrapper(<Shell />));
    await waitFor(() => expect(screen.getByTestId("composer")).toBeInTheDocument());
    fireEvent.click(screen.getByTestId("nav-tasks"));
    await waitFor(() => expect(screen.getByTestId("task-row")).toBeInTheDocument());
    fireEvent.click(screen.getByTitle("Open session"));
    // 拒绝可见：横幅就在任务面板上方
    const banner = await screen.findByTestId("switch-error");
    expect(banner).toHaveTextContent("boom-guard");
    // 人没有被搬走：仍在任务面板，会话视图没有被切换过去
    expect(screen.getByTestId("panel-tasks")).toBeInTheDocument();
    expect(screen.queryByTestId("composer")).not.toBeInTheDocument();
  });

  it("切换被拒后再次成功 → 横幅退场并进入会话视图（issue #2637）", async () => {
    const m = mockEmrg();
    m.switchSession.mockRejectedValueOnce(new Error("boom-guard"));
    render(wrapper(<Shell />));
    await waitFor(() => expect(screen.getByTestId("composer")).toBeInTheDocument());
    fireEvent.click(screen.getByTestId("nav-tasks"));
    await waitFor(() => expect(screen.getByTestId("task-row")).toBeInTheDocument());
    fireEvent.click(screen.getByTitle("Open session"));
    await screen.findByTestId("switch-error");
    // 第二次点击：mock 已回落到默认 resolve
    fireEvent.click(screen.getByTitle("Open session"));
    await waitFor(() => expect(screen.getByTestId("composer")).toBeInTheDocument());
    expect(screen.queryByTestId("switch-error")).not.toBeInTheDocument();
  });

  it("进入 Rant 面板 → 加载 listRants 并渲染 rant 行", async () => {
    const m = mockEmrg();
    render(wrapper(<Shell />));
    await waitFor(() => expect(screen.getByTestId("composer")).toBeInTheDocument());
    fireEvent.click(screen.getByTestId("nav-rants"));
    await waitFor(() => expect(m.listRants).toHaveBeenCalledTimes(1));
    await waitFor(() => expect(screen.getByTestId("rant-row")).toBeInTheDocument());
  });

  it("展开 Rant 行 → 详情走真实 markdown 渲染器（Shell 把渲染器传进 WorkspaceView，rant 2026-09-30T09:06:16）", async () => {
    // 守卫点：Shell → WorkspaceView → RantList 的 renderer 接线（回归正是断在这里）。
    // 走真实 createProdMarkdownRenderer（marked/DOMPurify 经 vendorMarkdown 注入），
    // 因此断言的是真渲染产物：#### 【现象】 → <h4>。
    const m = mockEmrg();
    m.listRants.mockResolvedValue([
      { timestamp: "2026-09-30T09:06:16+08:00", agent: "emrg", status: "pending", message: "【现象】\n**加粗**正文" },
    ]);
    render(wrapper(<Shell />));
    await waitFor(() => expect(screen.getByTestId("composer")).toBeInTheDocument());
    fireEvent.click(screen.getByTestId("nav-rants"));
    await waitFor(() => expect(screen.getByTestId("rant-row")).toBeInTheDocument());
    fireEvent.click(screen.getByTestId("rant-row"));
    await waitFor(() => expect(document.querySelector(".rant-md h4")).not.toBeNull());
    expect(document.querySelector(".rant-md strong")).not.toBeNull();
  });

  it("进入项目面板 → 加载 listAgents；查看会话 → listAgentSessions 加载会话行", async () => {
    const m = mockEmrg();
    m.listAgents.mockResolvedValue([{ name: "p1", path: "/p/p1" }]);
    (window as unknown as { emrg: { listAgentSessions?: unknown } }).emrg.listAgentSessions =
      vi.fn().mockResolvedValue({ sessions: [{ session_id: "s1", title: "会话一" }] });
    render(wrapper(<Shell />));
    await waitFor(() => expect(screen.getByTestId("composer")).toBeInTheDocument());
    fireEvent.click(screen.getByTestId("nav-agents"));
    await waitFor(() => expect(m.listAgents).toHaveBeenCalled());
    await waitFor(() => expect(screen.getByTestId("agent-row")).toBeInTheDocument());
    // 查看会话 → 会话子视图加载（en 标题 "Sessions"；限定在项目行内避免与侧栏撞名）
    const row = screen.getByTestId("agent-row");
    fireEvent.click(row.querySelector('button[title="Sessions"]') as HTMLButtonElement);
    await waitFor(() =>
      expect((window as unknown as { emrg: { listAgentSessions?: unknown } }).emrg.listAgentSessions).toHaveBeenCalled(),
    );
    await waitFor(() => expect(screen.getByTestId("agent-session-row")).toBeInTheDocument());
    expect(screen.getByTestId("agent-session-row")).toHaveTextContent("会话一");
  });

  it("项目会话切换被拒（issue #2771）：拒绝出现在人操作的项目面板上，人没有被搬走", async () => {
    // 侧栏之外的第二条切换路径：项目面板的会话子视图（agent-session-row → onSelectAgentSession
    // → selectProjectSession）。此前那条 catch 没有任何测试走过 —— 删掉它整套仍然 52 passed，
    // 而「切换被拒时把拒绝显示给点的人」这句话就只剩另一半被证明。
    const m = mockEmrg();
    m.listAgents.mockResolvedValue([{ name: "p1", path: "/p/p1" }]);
    (window as unknown as { emrg: { listAgentSessions?: unknown } }).emrg.listAgentSessions =
      vi.fn().mockResolvedValue({ sessions: [{ session_id: "s1", title: "会话一" }] });
    m.switchSession.mockRejectedValueOnce(new Error("boom-project"));
    render(wrapper(<Shell />));
    await waitFor(() => expect(screen.getByTestId("composer")).toBeInTheDocument());
    fireEvent.click(screen.getByTestId("nav-agents"));
    await waitFor(() => expect(screen.getByTestId("agent-row")).toBeInTheDocument());
    const row = screen.getByTestId("agent-row");
    fireEvent.click(row.querySelector('button[title="Sessions"]') as HTMLButtonElement);
    await waitFor(() => expect(screen.getByTestId("agent-session-row")).toBeInTheDocument());
    // 点那一行 —— 这一击此前在整套测试里从未发生
    fireEvent.click(screen.getByTestId("agent-session-row"));
    // 拒绝可见：横幅带 daemon 交来的消息
    const banner = await screen.findByTestId("switch-error");
    expect(banner).toHaveTextContent("boom-project");
    // 人没有被搬走：仍在项目面板，会话视图没有被切过去
    expect(screen.getByTestId("panel-agents")).toBeInTheDocument();
    expect(screen.queryByTestId("composer")).not.toBeInTheDocument();
  });

  it("会话视图里切换被拒：横幅出现在主区，人留在原会话（远程会话点不开的那一半）", async () => {
    // issue #2637 把横幅搬进了面板分支，可人本来就可能在会话视图里点侧栏 ——
    // 点一个远程会话失败时横幅根本不渲染，屏幕看起来就是「点了没反应」。
    const m = mockEmrg();
    render(wrapper(<Shell />));
    await waitFor(() => expect(m.onEvent).toHaveBeenCalledTimes(1));
    m.emit(openSessionsFrame([{ sid: "s1", title: "Alpha" }, { sid: "remote|m1|s2", title: "Remote" }]));
    await waitFor(() => expect(screen.getAllByTestId("open-session-item")).toHaveLength(2));
    m.switchSession.mockRejectedValueOnce(new Error("boom-sidebar"));
    const remote = screen.getAllByTestId("open-session-item").find((el) => el.dataset.sid === "remote|m1|s2");
    fireEvent.click(remote as HTMLElement);
    const banner = await screen.findByTestId("switch-error");
    expect(banner).toHaveTextContent("boom-sidebar");
    // 人没有被搬走：仍在会话视图，输入框还在
    expect(screen.getByTestId("composer")).toBeInTheDocument();
    expect(screen.queryByTestId("panel-tasks")).not.toBeInTheDocument();
  });

  it("侧栏里远程会话有机器名时印名字而不是 id 前 8 位（宿主 2026-12-16）", async () => {
    const m = mockEmrg();
    m.listMachines.mockResolvedValue({
      machines: [{ machine_id: "m1", name: "mbp", online: true }],
      linked: true,
      error: null,
    });
    render(wrapper(<Shell />));
    await waitFor(() => expect(m.onEvent).toHaveBeenCalledTimes(1));
    await waitFor(() => expect(m.listMachines).toHaveBeenCalled());
    m.emit(openSessionsFrame([{ sid: "remote|m1|s2" }]));
    await waitFor(() => expect(screen.getAllByTestId("open-session-item")).toHaveLength(1));
    expect(screen.getByTestId("open-session-item").textContent).toContain("mbp/");
  });

  it("机器名在 daemon 连上之后再取一次（宿主 2026-12-17）", async () => {
    // The first fetch runs at mount, before the daemon connection is up: the answer is an
    // empty map, so the sidebar falls back to the id's first 8 characters. Nothing asked
    // again until the connection came up — the missing dependency this test pins.
    const m = mockEmrg();
    m.listMachines.mockResolvedValueOnce({ machines: [], linked: true, error: null });
    render(wrapper(<Shell />));
    await waitFor(() => expect(m.onEvent).toHaveBeenCalledTimes(1));
    m.emit(openSessionsFrame([{ sid: "remote|m1|s2", title: "Alpha" }]));
    await waitFor(() => expect(screen.getAllByTestId("open-session-item")).toHaveLength(1));
    expect(screen.getByTestId("open-session-item").textContent).toContain("m1/");

    m.listMachines.mockResolvedValue({
      machines: [{ machine_id: "m1", name: "mbp", online: true }],
      linked: true,
      error: null,
    });
    m.emit({ type: "status", data: { connected: true, model: "x" } });
    await waitFor(() =>
      expect(screen.getByTestId("open-session-item").textContent).toContain("mbp/"),
    );
  });

  it("侧栏里远程会话有标题时印标题，不是会话 id（宿主 2026-12-17）", async () => {
    const m = mockEmrg();
    m.listMachines.mockResolvedValue({
      machines: [{ machine_id: "m1", name: "mbp", online: true }],
      linked: true,
      error: null,
    });
    render(wrapper(<Shell />));
    await waitFor(() => expect(m.onEvent).toHaveBeenCalledTimes(1));
    m.emit(
      openSessionsFrame([
        { sid: "remote|m1|s_260803_0946_bf50", projectName: "pku-paper-3d", title: "paper-main" },
      ]),
    );
    await waitFor(() => expect(screen.getAllByTestId("open-session-item")).toHaveLength(1));
    const text = screen.getByTestId("open-session-item").textContent;
    expect(text).toContain("mbp/pku-paper-3d/paper-main");
    expect(text).not.toContain("s_260803_0946_bf50");
  });

  // ── Batch 5 slice 8：任务表单 + Rant 对话框接线 ──

  it("任务面板激活时每 5s 轮询 listTasks（vanilla startTaskPoll 语义）", async () => {
    vi.useFakeTimers();
    try {
      const m = mockEmrg();
      render(wrapper(<Shell />));
      await vi.waitFor(() => expect(screen.getByTestId("composer")).toBeInTheDocument());
      fireEvent.click(screen.getByTestId("nav-tasks"));
      await vi.waitFor(() => expect(screen.getByTestId("task-row")).toBeInTheDocument());
      const callsAfterActivation = m.listTasks.mock.calls.length;
      expect(callsAfterActivation).toBeGreaterThanOrEqual(1);
      // 快进 5s → 再次轮询；再快进 10s → 至少再两次
      await act(async () => {
        vi.advanceTimersByTime(5000);
      });
      await act(async () => {
        vi.advanceTimersByTime(10_000);
      });
      expect(m.listTasks.mock.calls.length).toBeGreaterThanOrEqual(callsAfterActivation + 2);
    } finally {
      vi.useRealTimers();
    }
  });

  it("任务面板「＋ 添加任务」→ 打开表单 → 保存 → taskCreate + 刷新列表", async () => {
    const m = mockEmrg();
    render(wrapper(<Shell />));
    await waitFor(() => expect(screen.getByTestId("composer")).toBeInTheDocument());
    fireEvent.click(screen.getByTestId("nav-tasks"));
    await waitFor(() => expect(screen.getByTestId("task-row")).toBeInTheDocument());
    // 打开表单（任务行按钮 + 底部添加按钮均触发 openTaskForm）
    fireEvent.click(screen.getByText("＋ Add task"));
    await waitFor(() => expect(screen.getByTestId("task-form-dialog")).toBeInTheDocument());
    // 类型下拉来自 taskTemplateList（journal）+ evolution 兜底
    const typeSel = screen.getByTestId("task-form-type") as HTMLSelectElement;
    await waitFor(() => expect(m.taskTemplateList).toHaveBeenCalled());
    expect(typeSel.options.length).toBeGreaterThanOrEqual(2);
    // 填表保存
    fireEvent.change(screen.getByTestId("task-form-name"), { target: { value: "t2" } });
    fireEvent.click(screen.getByTestId("task-form-save"));
    await waitFor(() => expect(m.taskCreate).toHaveBeenCalledTimes(1));
    const payload = m.taskCreate.mock.calls[0][0];
    expect(payload.name).toBe("t2");
    expect(payload.interval).toBe(1800);
    await waitFor(() => expect(m.listTasks).toHaveBeenCalledTimes(2)); // 初始 + 保存后刷新
    expect(screen.queryByTestId("task-form-dialog")).not.toBeInTheDocument();
  });

  it("表单的间隔下限来自 daemon 上报（taskLimits），不是渲染层写死的数", async () => {
    const m = mockEmrg();
    render(wrapper(<Shell />));
    await waitFor(() => expect(screen.getByTestId("composer")).toBeInTheDocument());
    fireEvent.click(screen.getByTestId("nav-tasks"));
    await waitFor(() => expect(screen.getByTestId("task-row")).toBeInTheDocument());
    fireEvent.click(screen.getByText("＋ Add task"));
    await waitFor(() => expect(screen.getByTestId("task-form-dialog")).toBeInTheDocument());
    // 接线本身：表单打开时问过 daemon 的下限
    await waitFor(() => expect(m.taskLimits).toHaveBeenCalled());

    fireEvent.change(screen.getByTestId("task-form-name"), { target: { value: "t3" } });
    // 上报值是 120：写成 60（渲染层曾经写死的那个数）必须被拒，且错误文案带 120
    fireEvent.change(screen.getByTestId("task-form-interval"), { target: { value: "60" } });
    fireEvent.click(screen.getByTestId("task-form-save"));
    expect(screen.getByTestId("task-form-error")).toHaveTextContent("120");
    expect(m.taskCreate).not.toHaveBeenCalled();

    fireEvent.change(screen.getByTestId("task-form-interval"), { target: { value: "120" } });
    fireEvent.click(screen.getByTestId("task-form-save"));
    await waitFor(() => expect(m.taskCreate).toHaveBeenCalledTimes(1));
    expect(m.taskCreate.mock.calls[0][0].interval).toBe(120);
  });

  it("任务行「Edit」→ 表单预填 + name 只读 → 保存 → taskUpdate（不改名）", async () => {
    const m = mockEmrg();
    render(wrapper(<Shell />));
    await waitFor(() => expect(screen.getByTestId("composer")).toBeInTheDocument());
    fireEvent.click(screen.getByTestId("nav-tasks"));
    await waitFor(() => expect(screen.getByTestId("task-row")).toBeInTheDocument());
    fireEvent.click(screen.getByTitle("Edit"));
    await waitFor(() => expect(screen.getByTestId("task-form-dialog")).toBeInTheDocument());
    // 预填由 TaskFormDialog 的 useEffect 在 mount 后执行（vanilla openTaskForm 语义，
    // 见 #1031 同类 flaky 修复）。用 waitFor 等待 effect 填充值，避免在 effect 跑完前
    // 读到空 name.value（#1035 轮询测试的 fake-timer/async 交错曾偶发暴露此竞态）。
    const name = screen.getByTestId("task-form-name") as HTMLInputElement;
    await waitFor(() => expect(name.value).toBe("evo"));
    expect(name.disabled).toBe(true);
    fireEvent.change(screen.getByTestId("task-form-interval"), { target: { value: "7200" } });
    fireEvent.click(screen.getByTestId("task-form-save"));
    await waitFor(() => expect(m.taskUpdate).toHaveBeenCalledTimes(1));
    expect(m.taskUpdate.mock.calls[0][0]).toMatchObject({ name: "evo", interval: 7200 });
    expect(m.taskCreate).not.toHaveBeenCalled();
  });

  it("任务行「Delete」→ 确认弹窗 → taskDelete + 刷新", async () => {
    const m = mockEmrg();
    render(wrapper(<Shell />));
    await waitFor(() => expect(screen.getByTestId("composer")).toBeInTheDocument());
    fireEvent.click(screen.getByTestId("nav-tasks"));
    await waitFor(() => expect(screen.getByTestId("task-row")).toBeInTheDocument());
    // A delete is asked and answered on the row itself (issue #2959 item 7): the first
    // click turns the button into the question, the second answers it, and no dialog
    // opens over the list the host is reading.
    fireEvent.click(screen.getByTitle("Delete"));
    expect(m.taskDelete).not.toHaveBeenCalled();
    fireEvent.click(screen.getByTestId("row-delete-confirm"));
    await waitFor(() => expect(m.taskDelete).toHaveBeenCalledWith({ name: "evo" }));
    await waitFor(() => expect(m.listTasks).toHaveBeenCalledTimes(2));
  });

  it("任务行「Disable」→ taskUpdate 只带 name 与 enabled，不打开表单", async () => {
    const m = mockEmrg();
    render(wrapper(<Shell />));
    await waitFor(() => expect(screen.getByTestId("composer")).toBeInTheDocument());
    fireEvent.click(screen.getByTestId("nav-tasks"));
    await waitFor(() => expect(screen.getByTestId("task-row")).toBeInTheDocument());
    fireEvent.click(screen.getByTitle("Disable"));
    await waitFor(() => expect(m.taskUpdate).toHaveBeenCalledTimes(1));
    // 只带这两项：daemon 对没带的字段不动，带整份表单等于把所有字段重写一遍
    expect(m.taskUpdate.mock.calls[0][0]).toEqual({ name: "evo", enabled: false });
    expect(screen.queryByTestId("task-form-dialog")).not.toBeInTheDocument();
    await waitFor(() => expect(m.listTasks).toHaveBeenCalledTimes(2));
  });

  it("Rant 面板「＋ New rant」→ 对话框 → 提交 → sendRant + 刷新列表", async () => {
    const m = mockEmrg();
    render(wrapper(<Shell />));
    await waitFor(() => expect(screen.getByTestId("composer")).toBeInTheDocument());
    fireEvent.click(screen.getByTestId("nav-rants"));
    await waitFor(() => expect(screen.getByTestId("rant-row")).toBeInTheDocument());
    fireEvent.click(screen.getByText("＋ New rant"));
    await waitFor(() => expect(screen.getByTestId("rant-dialog")).toBeInTheDocument());
    // 项目下拉含已注册项目 emrg
    const sel = screen.getByTestId("rant-agent") as HTMLSelectElement;
    expect(Array.from(sel.options).some((o) => o.value === "emrg")).toBe(true);
    fireEvent.change(screen.getByTestId("rant-message"), { target: { value: "测试 rant" } });
    fireEvent.change(screen.getByTestId("rant-agent"), { target: { value: "emrg" } });
    fireEvent.click(screen.getByTestId("rant-submit"));
    await waitFor(() => expect(m.sendRant).toHaveBeenCalledWith({ message: "测试 rant", agent: "emrg" }));
    await waitFor(() => expect(m.listRants).toHaveBeenCalledTimes(2));
    expect(screen.queryByTestId("rant-dialog")).not.toBeInTheDocument();
  });

  it("upgrade 事件 → 渲染升级横幅；重启按钮调 restartDaemon（完整重启链，修版本号死循环）；dismiss 后同版本不重现", async () => {
    const m = mockEmrg();
    render(wrapper(<Shell />));
    await waitFor(() => expect(m.onEvent).toHaveBeenCalledTimes(1));
    // 初始无横幅
    expect(screen.queryByTestId("upgrade-banner")).not.toBeInTheDocument();
    // 心跳 upgrade 帧（installed 0.2.84 ≠ current 0.2.83）
    act(() => {
      m.emit({ type: "upgrade", data: { current_version: "0.2.83", installed_version: "0.2.84" } });
    });
    const banner = await screen.findByTestId("upgrade-banner");
    expect(banner).toBeInTheDocument();
    // from→to 文案（en 词典）
    expect(screen.getByText(/upgraded from 0\.2\.83 to 0\.2\.84/i)).toBeInTheDocument();
    // 重启按钮 → restartDaemon（rant 2026-09-01T20:09:41：完整 stop 链 + GUI relaunch，
    // 否则 daemon 内存版本不更新 → 心跳持续报版本差 → 横幅死循环）
    fireEvent.click(screen.getByTestId("upgrade-banner-restart"));
    await waitFor(() => expect(m.restartDaemon).toHaveBeenCalledTimes(1));
    // dismiss → 隐藏；同版本心跳重发不重现（vanilla lastKnownVersion 语义）
    fireEvent.click(screen.getByTestId("upgrade-banner-dismiss"));
    expect(screen.queryByTestId("upgrade-banner")).not.toBeInTheDocument();
    act(() => {
      m.emit({ type: "upgrade", data: { current_version: "0.2.83", installed_version: "0.2.84" } });
    });
    expect(screen.queryByTestId("upgrade-banner")).not.toBeInTheDocument();
  });

  it("Windows 一键升级：update_available 帧 → 横幅；点按钮把 tag/version 交给 main；没开始的原因留在横幅上", async () => {
    const m = mockEmrg();
    render(wrapper(<Shell />));
    await waitFor(() => expect(m.onEvent).toHaveBeenCalledTimes(1));
    await waitFor(() => expect(m.init).toHaveBeenCalled());
    expect(screen.queryByTestId("win-update-banner")).not.toBeInTheDocument();
    act(() => {
      m.emit({ type: "update_available", data: { tag: "v0.3.122", version: "0.3.122" } });
    });
    const banner = await screen.findByTestId("win-update-banner");
    expect(banner).toHaveTextContent("v0.3.122");
    // main 说「升级没有开始」时，旧版本还在跑：原因必须出现在横幅上。
    m.installUpdate.mockResolvedValueOnce({ ok: false, error: "no SHA-256 published" });
    fireEvent.click(screen.getByTestId("win-update-start"));
    await waitFor(() =>
      expect(m.installUpdate).toHaveBeenCalledWith({ tag: "v0.3.122", version: "0.3.122" }),
    );
    await waitFor(() =>
      expect(screen.getByTestId("win-update-banner-msg")).toHaveTextContent("no SHA-256 published"),
    );
    // 同一个 tag dismiss 之后不再出现。
    fireEvent.click(screen.getByTestId("win-update-dismiss"));
    expect(screen.queryByTestId("win-update-banner")).not.toBeInTheDocument();
  });
});

describe("Shell — 会话信息行 + /指令接线（rant 2026-09-01T20:16:55 / 20:22:00）", () => {
  afterEach(() => {
    delete (window as unknown as { emrg?: unknown }).emrg;
  });

  it("状态带只提当前会话的名字与 id，不提别的会话、模型、消息条数（issue #3089）", async () => {
    const m = mockEmrg();
    render(wrapper(<Shell />));
    await waitFor(() => expect(m.onEvent).toHaveBeenCalledTimes(1));
    m.emit(openSessionsFrame([{ sid: "s1", title: "Alpha" }, { sid: "s2", title: "Beta" }]));
    m.emit({
      type: "sessions",
      data: {
        sessions: [
          { session_id: "s1", title: "Alpha", message_count: 5 },
          { session_id: "s2", title: "Beta", message_count: 9 },
        ],
      },
    });
    await waitFor(() => expect(screen.getByTestId("status-band")).toBeInTheDocument());
    const band = screen.getByTestId("status-band");
    // 会话从标题栏搬进状态带（rant 2026-11-20T18:09:49）：标题栏由系统画，里面的 id
    // 拖不动也复制不出来。这一格提当前那一个会话，别的不提。
    await waitFor(() => expect(screen.getByTestId("band-session-name")).toHaveTextContent("Alpha"));
    expect(screen.getByTestId("band-session-id")).toHaveTextContent("s1");
    expect(band.textContent).not.toContain("Beta");
    expect(band.textContent).not.toContain("s2");
    // 这两样仍然不在这行里：模型在输入框那儿切，条数是会话栏的事
    expect(band.textContent).not.toMatch(/\bmsgs\b/);
    expect(band.textContent).not.toContain("deepseek");
    // 改了名就跟着换（清单 6）：这一格读的是打开会话的名字，不是切会话那一刻的快照
    m.emit(openSessionsFrame([{ sid: "s1", title: "Alpha renamed" }, { sid: "s2", title: "Beta" }]));
    await waitFor(() =>
      expect(screen.getByTestId("band-session-name")).toHaveTextContent("Alpha renamed"),
    );
    expect(screen.getByTestId("band-session-id")).toHaveTextContent("s1");
  });

  it("中途打开一个已在跑的会话：计时从 daemon 的快照时刻起算（rant 2026-09-27T18:41:52 requirement 2）", async () => {
    // 这一轮不是本客户端起的（另一个客户端，或者定时任务），`turn_start` 已经过去了，
    // 所以打开时只有 `resume_result` 的 `meta.turn` 带着它。计时必须显示**已经**跑了多久，
    // 而不是从 00:00 起算 —— 分钟数是确定的，秒不必断言（只在断言与渲染之间会走一两秒）。
    const m = mockEmrg();
    render(wrapper(<Shell />));
    await waitFor(() => expect(m.onEvent).toHaveBeenCalledTimes(1));
    m.emit(openSessionsFrame([{ sid: "s1", title: "Alpha" }]));
    await waitFor(() => expect(screen.getByTestId("composer-input")).toBeInTheDocument());
    const startedAt = Math.floor(Date.now() / 1000) - 305; // 5 分 5 秒前开始
    m.emit({
      type: "command_result",
      data: { type: "resume_result", session_id: "s1", meta: { turn: { running: true, started_at: startedAt } } },
      sid: "s1",
    });
    await waitFor(() =>
      expect(screen.getByTestId("band-elapsed").textContent).toMatch(/\[\d+:\d\d\]/),
    );
  });

  it("侧栏那一行也有计时与运行点，且从快照时刻起算（issue #2982 清单 3、验收 2）", async () => {
    // 上面那条读的是**状态带**（`band-elapsed`）；这条 rant 说的是**侧栏那一行**。
    // 两个面读同一份 `turnStartBySid`，但没有任何测试读过行——于是「行上显示计时与
    // 运行点」从来没有被守过：删掉 Shell 传给 `<SessionColumn>` 的 `turnStartBySid`，
    // 上面那条仍然全绿，而人在侧栏上看到的是一条看着空闲的会话。
    //
    // 断言的是**已经跑过多久**，不是「有个字符串」：分钟数 ≥ 5 才说明基准是 daemon
    // 给的时刻（305 秒前）。从 00:00 起算会得到 [0:0x]，这个下界正是它与它的区分器。
    const m = mockEmrg();
    render(wrapper(<Shell />));
    await waitFor(() => expect(m.onEvent).toHaveBeenCalledTimes(1));
    m.emit(openSessionsFrame([{ sid: "s1", title: "Alpha" }]));
    await waitFor(() => expect(screen.getByTestId("composer-input")).toBeInTheDocument());
    m.emit({
      type: "command_result",
      data: {
        type: "resume_result",
        session_id: "s1",
        meta: { turn: { running: true, started_at: Math.floor(Date.now() / 1000) - 305 } },
      },
      sid: "s1",
    });

    const row = () => {
      const el = screen.getAllByTestId("open-session-item").find((r) => r.dataset.sid === "s1");
      expect(el).toBeTruthy();
      return el as HTMLElement;
    };
    await waitFor(() => expect(within(row()).getByTestId("open-session-timer")).toBeInTheDocument());
    expect(within(row()).getByTestId("open-session-run-dot")).toBeInTheDocument();
    const shown = within(row()).getByTestId("open-session-timer").textContent ?? "";
    const mins = Number(shown.match(/^\[(\d+):\d\d\]$/)?.[1]);
    expect(Number.isFinite(mins)).toBe(true);
    expect(mins).toBeGreaterThanOrEqual(5);
  });

  it("快照说没有轮在跑 → 侧栏那一行的计时与运行点都不留下（issue #2982 清单 6）", async () => {
    // 同一行的另一半：上一条连接说这一轮在跑，这条快照说没有。行上不能停着上一轮的
    // 时刻——那会让人以为会话还在跑，而停止按钮点下去什么也不会发生。
    const m = mockEmrg();
    render(wrapper(<Shell />));
    await waitFor(() => expect(m.onEvent).toHaveBeenCalledTimes(1));
    m.emit(openSessionsFrame([{ sid: "s1", title: "Alpha" }]));
    await waitFor(() => expect(screen.getByTestId("composer-input")).toBeInTheDocument());
    m.emit({ type: "turn_start", data: { started_at: Math.floor(Date.now() / 1000) - 305 }, sid: "s1" });
    await waitFor(() => expect(screen.getByTestId("open-session-timer")).toBeInTheDocument());
    expect(screen.getByTestId("open-session-run-dot")).toBeInTheDocument();

    m.emit({
      type: "command_result",
      data: { type: "resume_result", session_id: "s1", meta: { turn: { running: false, started_at: null } } },
      sid: "s1",
    });
    await waitFor(() => expect(screen.queryByTestId("open-session-timer")).toBeNull());
    expect(screen.queryByTestId("open-session-run-dot")).toBeNull();
  });

  it("停止按钮跟着会话走，而不是跟着本端发没发过请求（rant 2026-10-29T14:21:57）", async () => {
    // 这一轮不是本端发起的：定时任务的一次 tick，或者另一个客户端。本端从未调用
    // `sendMessage`，只收到 daemon 的 `turn_start` 广播。
    //
    // TUI 的 Esc 曾经只看「本端有请求在飞」（`busy`），于是这种轮在屏幕上跑着、
    // 计时在走，按 Esc 却什么都没发生，只能去开 GUI 或者杀掉 daemon。GUI 这边
    // 读的是 `busyBySid[activeSid]` —— daemon 广播的会话级事实 —— 所以本来是好的；
    // 这条测试把「本来是好的」变成「再也不能变坏」：删掉 Shell 里那一行
    // `busy = appState.busyBySid[activeSid]`，停止按钮就不会出现，本测试变红。
    const m = mockEmrg();
    render(wrapper(<Shell />));
    await waitFor(() => expect(m.onEvent).toHaveBeenCalledTimes(1));
    m.emit(openSessionsFrame([{ sid: "s1", title: "Alpha" }]));
    await waitFor(() => expect(screen.getByTestId("composer-input")).toBeInTheDocument());
    m.emit({ type: "turn_start", data: { started_at: Math.floor(Date.now() / 1000) }, sid: "s1" });

    const stop = await screen.findByTestId("composer-stop");
    expect(m.sendMessage).not.toHaveBeenCalled(); // 本端确实没发起过这一轮
    fireEvent.click(stop);
    await waitFor(() => expect(m.cancel).toHaveBeenCalledWith("s1"));
  });

  it("快照说没有轮在跑 → 会话信息行不显示计时（不得留下上一轮的时刻）", async () => {
    const m = mockEmrg();
    render(wrapper(<Shell />));
    await waitFor(() => expect(m.onEvent).toHaveBeenCalledTimes(1));
    m.emit(openSessionsFrame([{ sid: "s1", title: "Alpha" }]));
    await waitFor(() => expect(screen.getByTestId("composer-input")).toBeInTheDocument());
    m.emit({ type: "turn_start", data: { started_at: Math.floor(Date.now() / 1000) - 305 }, sid: "s1" });
    await waitFor(() => expect(screen.getByTestId("band-elapsed").textContent).toMatch(/\[\d+:\d\d\]/));
    m.emit({
      type: "command_result",
      data: { type: "resume_result", session_id: "s1", meta: { turn: { running: false, started_at: null } } },
      sid: "s1",
    });
    await waitFor(() =>
      expect(screen.getByTestId("band-elapsed").textContent).not.toMatch(/\[\d\d:\d\d\]/),
    );
  });

  it("turn_end → 头部计时消失（rant 2026-09-30T09:47:11 requirement 5，与 done/cancelled 幂等）", async () => {
    // 上一支只走快照清空；这一支走**实时**关闭路径：轮结束时 daemon 广播 `turn_end`，
    // 头部 [m:ss] 必须随之消失（不得停住、不得残留）。这条与下面那条 live 起点配对，
    // 一起覆盖「起得来 + 停得掉」——中间层丢掉这两帧时它们一起变红。
    const m = mockEmrg();
    render(wrapper(<Shell />));
    await waitFor(() => expect(m.onEvent).toHaveBeenCalledTimes(1));
    m.emit(openSessionsFrame([{ sid: "s1", title: "Alpha" }]));
    await waitFor(() => expect(screen.getByTestId("composer-input")).toBeInTheDocument());
    m.emit({ type: "turn_start", data: { started_at: Math.floor(Date.now() / 1000) - 305 }, sid: "s1" });
    await waitFor(() => expect(screen.getByTestId("band-elapsed").textContent).toMatch(/\[\d+:\d\d\]/));
    m.emit({ type: "turn_end", data: {}, sid: "s1" });
    await waitFor(() =>
      expect(screen.getByTestId("band-elapsed").textContent).not.toMatch(/\[\d\d:\d\d\]/),
    );
  });

  it("/model <name> → setModel 直切（对齐 TUI）；无参 → 设置面板", async () => {    const m = mockEmrg();
    render(wrapper(<Shell />));
    await waitFor(() => expect(m.onEvent).toHaveBeenCalledTimes(1));
    m.emit(openSessionsFrame([{ sid: "s1", title: "Alpha" }]));
    await waitFor(() => expect(screen.getByTestId("composer-input")).toBeInTheDocument());
    await typeIntoComposer("/model deepseek-chat");
    const input = await screen.findByTestId("composer-input");
    input.dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", bubbles: true, cancelable: true }));
    await waitFor(() => expect(m.setModel).toHaveBeenCalledWith({ model: "deepseek-chat" }));
  });

  it("/trigger <name> → triggerTask 直发（对齐 TUI）", async () => {
    const m = mockEmrg();
    render(wrapper(<Shell />));
    await waitFor(() => expect(m.onEvent).toHaveBeenCalledTimes(1));
    m.emit(openSessionsFrame([{ sid: "s1", title: "Alpha" }]));
    await waitFor(() => expect(screen.getByTestId("composer-input")).toBeInTheDocument());
    await typeIntoComposer("/trigger evo");
    const input = await screen.findByTestId("composer-input");
    input.dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", bubbles: true, cancelable: true }));
    await waitFor(() => expect(m.listTasks).toHaveBeenCalled());
  });

  it("/rant @emrg hello → sendRant 直发（对齐 TUI @agent 前缀）", async () => {
    const m = mockEmrg();
    render(wrapper(<Shell />));
    await waitFor(() => expect(m.onEvent).toHaveBeenCalledTimes(1));
    m.emit(openSessionsFrame([{ sid: "s1", title: "Alpha" }]));
    await waitFor(() => expect(screen.getByTestId("composer-input")).toBeInTheDocument());
    await typeIntoComposer("/rant @emrg hello world");
    const input = await screen.findByTestId("composer-input");
    input.dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", bubbles: true, cancelable: true }));
    await waitFor(() =>
      expect(m.sendRant).toHaveBeenCalledWith({ message: "hello world", agent: "emrg" }),
    );
  });

  // ── 输入历史召回（issue #2349 part 2/2）：三件分开测过的东西在**这里**被要求接上 ──
  // bridge 有自己的测试（listInputHistory 写 store、notePromptSubmitted 追加），Composer
  // 有自己的测试（方向键怎么走），Shell 两者都不测 —— 而那几条接线恰恰是上一张 ❌ 点名的
  // 东西：删掉任意一条，其余全套仍然绿。这两条测试就是那些接线的看守。

  /** 输入框当前文本（纯文本框：值在 `value` 上，不在 textContent 上） */
  const composerText = () => (screen.getByTestId("composer-input") as HTMLTextAreaElement).value;

  /** 在输入框上按一个键（Composer 的 handleKeyDown 挂在同一个元素上） */
  function pressInComposer(key: string) {
    screen.getByTestId("composer-input").dispatchEvent(
      new KeyboardEvent("keydown", { key, bubbles: true, cancelable: true }),
    );
  }

  /** 等 bridge 把一次 IPC 答复落进 store（答复在微任务里落地） */
  async function settle() {
    await act(async () => {
      await Promise.resolve();
    });
  }

  it("会话一打开就去 daemon 取这个会话的输入历史，取到的那份直接给方向键用（issue #2349 part 2/2）", async () => {
    const m = mockEmrg();
    render(wrapper(<Shell />));
    await waitFor(() => expect(m.onEvent).toHaveBeenCalledTimes(1));
    m.emit(openSessionsFrame([{ sid: "s1", title: "Alpha" }]));
    await waitFor(() => expect(screen.getByTestId("composer-input")).toBeInTheDocument());
    // ① 按**会话**读：列表的权威在 daemon，客户端手上没有自己的副本。
    //    这条断言红 ⇒ 真机上方向键永远空着。
    await waitFor(() => expect(m.listInputHistory).toHaveBeenCalledWith({ sessionId: "s1" }));
    await settle();
    // ② 读到的列表必须真的交到 Composer 手上（Shell → provider → prop → 方向键）：
    //    任何一环缺名，IPC 通了、store 有了，键盘上仍然什么也不发生。
    pressInComposer("ArrowUp");
    await waitFor(() => expect(composerText()).toBe("second"));
    pressInComposer("ArrowUp");
    await waitFor(() => expect(composerText()).toBe("first"));
    pressInComposer("ArrowDown");
    await waitFor(() => expect(composerText()).toBe("second"));
  });

  it("刚发出去的那一条立刻进召回列表：↑ 先撞见它，再往回才是 daemon 交来的旧条目（issue #2349 part 2/2）", async () => {
    const m = mockEmrg();
    render(wrapper(<Shell />));
    await waitFor(() => expect(m.onEvent).toHaveBeenCalledTimes(1));
    m.emit(openSessionsFrame([{ sid: "s1", title: "Alpha" }]));
    await waitFor(() => expect(m.listInputHistory).toHaveBeenCalledWith({ sessionId: "s1" }));
    await settle();
    await typeIntoComposer("hello there");
    pressInComposer("Enter");
    await waitFor(() => expect(m.sendMessage).toHaveBeenCalled());
    await settle();
    // ③ 发送成功后 Shell 要把这一条接进列表（onPromptSent → notePromptSubmitted）。
    //    删掉那条接线 ⇒ 这里只翻得到 "second"，也就是上一张 ❌ 描述的那个缺陷：
    //    在刚打了五句话的会话里按 ↑，列表停在会话打开那一刻。
    pressInComposer("ArrowUp");
    await waitFor(() => expect(composerText()).toBe("hello there"));
    pressInComposer("ArrowUp");
    await waitFor(() => expect(composerText()).toBe("second"));
  });

  it("没有会话时发送：先开一条，再把这句话发给它（issue #3251）", async () => {
    const m = mockEmrg();
    render(wrapper(<Shell />));
    await waitFor(() => expect(m.onEvent).toHaveBeenCalledTimes(1));
    // 一条会话都没开 —— 新装机器就是这个样子：按钮可用，却没有可发往的会话。
    await typeIntoComposer("hello");
    pressInComposer("Enter");
    await waitFor(() => expect(m.newSession).toHaveBeenCalledWith({}));
    await waitFor(() => expect(m.sendMessage).toHaveBeenCalledTimes(1));
    // ① 发给开出来的那个会话，不是某个空 id：这一条就是「发了但没人收」的反面。
    const sent = m.sendMessage.mock.calls[0][0] as { sessionId: string; text: string };
    expect(sent.sessionId).toBe("s-new");
    expect(sent.text).toBe("hello");
    // ② 屏幕上是那句话，不是「请先创建一个对话」——后者正是这条 issue 要拆的墙。
    expect(screen.queryByText("Start a conversation first.")).toBeNull();
  });

  it("发送途中切会话：这条 prompt 记进它发出去的那个会话，不进宿主切过去的会话（veto cyc20261019-023629，issue #2349）", async () => {
    // 实测形状：send `typed in s1` → 在 send 解析之前切到 s2 → 在 s2 按 ↑。
    // 若上报闭包住「渲染时 activeSid」，s2 的召回列表会凭空多出一条它的 daemon 文件里
    // 不存在的 prompt —— 正是 issue #2349 要消灭的那件事（新会话翻出上一个会话的输入）。
    const m = mockEmrg();
    let release: (v: { requestId: string }) => void = () => {};
    m.sendMessage.mockImplementation(() => new Promise<{ requestId: string }>((r) => { release = r; }));
    m.listInputHistory.mockImplementation((p: { sessionId: string }) =>
      Promise.resolve({ entries: p.sessionId === "s1" ? ["first"] : ["second"], hasMore: false }),
    );
    render(wrapper(<Shell />));
    await waitFor(() => expect(m.onEvent).toHaveBeenCalledTimes(1));
    m.emit(openSessionsFrame([{ sid: "s1", title: "Alpha" }, { sid: "s2", title: "Beta" }]));
    await waitFor(() => expect(m.listInputHistory).toHaveBeenCalledWith({ sessionId: "s1" }));
    await settle();

    await typeIntoComposer("typed in s1");
    pressInComposer("Enter");
    await waitFor(() => expect(m.sendMessage).toHaveBeenCalledTimes(1));

    // 发送还没解析就先切走：现在激活的是 s2，并已读到 s2 自己的列表 ["second"]。
    await userEvent.click(screen.getAllByTestId("open-session-item")[1]);
    await waitFor(() => expect(m.listInputHistory).toHaveBeenCalledWith({ sessionId: "s2" }));
    await settle();
    // 放行那次发送：它属于 s1，必须落在 s1 名下。
    await act(async () => {
      release({ requestId: "req-9" });
    });
    await settle();

    // s2 的列表仍是它自己的：↑ 得到 "second"，不是 "typed in s1"。
    pressInComposer("ArrowUp");
    await waitFor(() => expect(composerText()).toBe("second"));
  });

  /**
   * 关闭一条打开的会话，是**三条**路一起走（rant 2026-11-18T18:41:06 清单 8）：
   * 告诉主进程（它负责断连并把这条移出打开列表）、清掉这条会话已渲染的内容、
   * 把这份内容仍然有效的前提（「已加载」标记与分页游标）一并作废。
   *
   * 少走第一条，界面看着关掉了而后台连接还在；少走第二、三条，页面就落回这条 rant
   * 报的那类形状 —— 看着有会话，内容却是空的，因为重开时 `loadHistory` 认为不用再读。
   */
  it("点击关闭：告诉主进程这条会话要关，并清掉它渲染的内容", async () => {
    const m = mockEmrg();
    render(wrapper(<Shell />));
    await waitFor(() => expect(m.onEvent).toHaveBeenCalledTimes(1));
    m.emit(openSessionsFrame([{ sid: "s1", title: "Alpha" }, { sid: "s2", title: "Beta" }], "s1"));
    await waitFor(() => expect(screen.getAllByTestId("open-session-item")).toHaveLength(2));
    m.emit(deltaFrame("s1", "content-one"));
    await waitFor(() => expect(screen.getByText("content-one")).toBeInTheDocument());

    const close = screen.getAllByTestId("close-open-session").find((el) => el.dataset.sid === "s1");
    expect(close).toBeTruthy();
    fireEvent.click(close as HTMLElement);

    await waitFor(() => expect(m.closeSession).toHaveBeenCalledWith({ sessionId: "s1" }));
    // 点的是 s1，就只是 s1：一条关闭不能顺手动到别的会话。
    expect(m.closeSession).toHaveBeenCalledTimes(1);
    // 内容归那条会话所有：它被关掉了，就不该再挂在这个窗口里。
    await waitFor(() => expect(screen.queryByText("content-one")).not.toBeInTheDocument());
  });

  /**
   * 拖拽调序（issue #3022）：拖完的新顺序交给主进程，形状是 `{ sids }`。
   *
   * 量的是接线，不是列的算法 —— 列的算法在 `SessionColumn.test.tsx`。少了这条线，
   * 列算得再对也交不到任何地方：松手后界面回到原样，而所有单元测试都是绿的。
   * `{ sids }` 也必须在这里量 —— 主进程解构的就是这个字段，交一个裸数组过去，
   * 收到的 `sids` 是 undefined，主进程只会抛「invalid sids」。
   */
  it("拖拽会话行 → 新顺序交给主进程（emrg:reorderOpenSessions）", async () => {
    const m = mockEmrg();
    render(wrapper(<Shell />));
    await waitFor(() => expect(m.onEvent).toHaveBeenCalledTimes(1));
    m.emit(openSessionsFrame([{ sid: "s1", title: "Alpha" }, { sid: "s2", title: "Beta" }]));
    await waitFor(() => expect(screen.getAllByTestId("open-session-item")).toHaveLength(2));

    // 拖拽事件挂在行外层的包装 div 上，不是按钮本身。
    const rowFor = (sid: string): HTMLElement => {
      const item = screen.getAllByTestId("open-session-item").find((el) => el.dataset.sid === sid);
      expect(item).toBeTruthy();
      return (item as HTMLElement).parentElement as HTMLElement;
    };
    // 把 s2 拖到 s1 上：其余各行相对不动，只挪这一行。
    fireEvent.dragStart(rowFor("s2"));
    fireEvent.dragOver(rowFor("s1"));
    fireEvent.drop(rowFor("s1"));

    await waitFor(() => expect(m.reorderOpenSessions).toHaveBeenCalledWith({ sids: ["s2", "s1"] }));
    // 只交一次：渲染层不改自己那份顺序，新顺序从主进程的广播回来。
    expect(m.reorderOpenSessions).toHaveBeenCalledTimes(1);
  });

  /**
   * 「关闭后再打开」必须重新走磁盘历史，而不是沿用窗口里还记着的「这条已加载」
   * （rant 2026-11-18T18:41:06 清单 8 后半）。
   *
   * 这条断言只有删掉那句标记才红：留着它，重开时 `loadHistory` 直接返回，历史一条
   * 都不回放，而页面看起来就像这条会话本来就是空的 —— 正是这条 rant 的形状。
   */
  it("关掉再打开同一条会话时，历史重新从 daemon 读一遍", async () => {
    const m = mockEmrg();
    // 关的那一帧 IPC 先不落定：主进程的广播（这条已移出打开列表、当前会话为空）在它之前
    // 到达，这正是生产的顺序 —— 这里照抄，否则量到的是另一种时序。
    let releaseClose: () => void = () => {};
    m.closeSession.mockImplementation(() => new Promise<void>((r) => { releaseClose = () => r(); }));
    let reopened = false;
    m.listHistory.mockImplementation(() =>
      Promise.resolve(
        reopened
          ? { messages: [{ record_index: 0, kind: "message", role: "user", content: "from disk" }], hasMore: false }
          : { messages: [], hasMore: false },
      ),
    );
    render(wrapper(<Shell />));
    await waitFor(() => expect(m.onEvent).toHaveBeenCalledTimes(1));
    m.emit(openSessionsFrame([{ sid: "s1", title: "Alpha" }], "s1"));
    await waitFor(() => expect(m.listHistory).toHaveBeenCalledTimes(1));

    fireEvent.click(screen.getByTestId("close-open-session"));
    await waitFor(() => expect(m.closeSession).toHaveBeenCalledWith({ sessionId: "s1" }));
    // 主进程关闭后广播：打开列表里没有它了，当前会话也没有了。
    m.emit(openSessionsFrame([], null));
    await waitFor(() => expect(screen.queryByTestId("open-session-item")).toBeNull());

    reopened = true;
    await act(async () => {
      releaseClose();
    });
    // 再打开同一条：历史必须重新问 daemon 一遍。留着「已加载」标记的话，
    // `loadHistory` 在这一行直接返回，历史一条都不回放 —— 页面看着就像它本来是空的。
    m.emit(openSessionsFrame([{ sid: "s1", title: "Alpha" }], "s1"));
    await waitFor(() => expect(m.listHistory).toHaveBeenCalledTimes(2));
    // 读回来的是磁盘上那份，不是窗口里残留的那份。
    await waitFor(() => expect(screen.getByText("from disk")).toBeInTheDocument());
  });

  /**
   * 主进程拒绝关闭时，窗口里什么都不清：内容仍归那条会话所有，清掉等于凭空丢内容。
   * 一个「关不掉也照清」的实现会把这条路走成上次一次丢一次。
   */
  it("关闭被主进程拒绝时，内容原样留着", async () => {
    const m = mockEmrg();
    m.closeSession.mockRejectedValueOnce(new Error("refused"));
    render(wrapper(<Shell />));
    await waitFor(() => expect(m.onEvent).toHaveBeenCalledTimes(1));
    m.emit(openSessionsFrame([{ sid: "s1", title: "Alpha" }], "s1"));
    await waitFor(() => expect(screen.getAllByTestId("open-session-item")).toHaveLength(1));
    m.emit(deltaFrame("s1", "content-one"));
    await waitFor(() => expect(screen.getByText("content-one")).toBeInTheDocument());

    fireEvent.click(screen.getByTestId("close-open-session"));
    await waitFor(() => expect(m.closeSession).toHaveBeenCalledTimes(1));
    expect(screen.getByText("content-one")).toBeInTheDocument();
  });

  /**
   * 关闭会话连它的滚动位置记录一起丢（issue #3024 清单第 9 条）：关掉再打开按**首次
   * 打开**处理，落在底部，而不是回到关闭前上翻到的那一处。
   *
   * 记录若不删，这条就红在 500 上：重开时它被当成「回来过的地方」，而那条会话在磁盘上
   * 已经是另一次打开。jsdom 没有布局，三条度量挂在原型上读一个可变对象。
   */
  it("关掉再打开同一条会话时，滚动位置按首次打开处理（issue #3024 清单第 9 条）", async () => {
    const metrics = { scrollTop: 0, scrollHeight: 2000, clientHeight: 400 };
    Object.defineProperty(HTMLElement.prototype, "scrollHeight", {
      configurable: true,
      get: () => metrics.scrollHeight,
    });
    Object.defineProperty(HTMLElement.prototype, "clientHeight", {
      configurable: true,
      get: () => metrics.clientHeight,
    });
    Object.defineProperty(HTMLElement.prototype, "scrollTop", {
      configurable: true,
      get: () => metrics.scrollTop,
      set: (v: number) => {
        metrics.scrollTop = v;
      },
    });
    try {
      const m = mockEmrg();
      // 关闭那一帧 IPC 先不落定：主进程的广播在它之前到达（生产就是这个顺序），
      // 否则关闭的后续会在重开之后才跑，把刚重开的会话又清掉——量到的是另一种时序。
      let releaseClose: () => void = () => {};
      m.closeSession.mockImplementation(() => new Promise<void>((r) => { releaseClose = () => r(); }));
      // 重开时从磁盘读回一条：它出现就证明「s1 真的又是当前会话」，断言不是空转
      let reopened = false;
      m.listHistory.mockImplementation(() =>
        Promise.resolve(
          reopened
            ? { messages: [{ record_index: 0, kind: "message", role: "user", content: "from disk" }], hasMore: false }
            : { messages: [], hasMore: false },
        ),
      );
      render(wrapper(<Shell />));
      await waitFor(() => expect(m.onEvent).toHaveBeenCalledTimes(1));
      m.emit(openSessionsFrame([{ sid: "s1", title: "Alpha" }], "s1"));
      m.emit(deltaFrame("s1", "content-one"));
      await waitFor(() => expect(screen.getByText("content-one")).toBeInTheDocument());

      const viewport = document.querySelector(".transcript-view") as HTMLElement;
      metrics.scrollTop = 500; // 读者上翻离底
      fireEvent.wheel(viewport); // 真机上滚轮先到，位置变化与 scroll 随后（issue #3046）
      fireEvent.scroll(viewport);
      expect(screen.getByTestId("back-to-bottom")).toBeInTheDocument();

      fireEvent.click(screen.getByTestId("close-open-session"));
      await waitFor(() => expect(m.closeSession).toHaveBeenCalledWith({ sessionId: "s1" }));
      m.emit(openSessionsFrame([], null));
      await waitFor(() => expect(screen.queryByTestId("open-session-item")).toBeNull());

      reopened = true;
      await act(async () => {
        releaseClose();
      });
      m.emit(openSessionsFrame([{ sid: "s1", title: "Alpha" }], "s1"));
      await waitFor(() => expect(screen.getByText("from disk")).toBeInTheDocument());

      // 首次打开 = 贴底 + 跟随。记录若不删，这里留下的是关闭前的 500（离底 1100px）。
      await waitFor(() =>
        expect(metrics.scrollHeight - metrics.clientHeight - metrics.scrollTop).toBeLessThanOrEqual(0),
      );
      expect(screen.queryByTestId("back-to-bottom")).toBeNull();
    } finally {
      delete (HTMLElement.prototype as { scrollHeight?: unknown }).scrollHeight;
      delete (HTMLElement.prototype as { clientHeight?: unknown }).clientHeight;
      delete (HTMLElement.prototype as { scrollTop?: unknown }).scrollTop;
    }
  });
});

/**
 * The cockpit's two wires (issue #3070).
 *
 * #3069 joined the session column's trees to the right-hand editor with two links that
 * nothing measured: `LeftTrees.onOpenFile` → the panel handle, and `bridge.readFile` →
 * the preload channel. Both components had tests of their own, and both of those tests
 * hand the component the very thing the wire supplies — so cutting either wire left the
 * suite green while a click on a file row silently opened nothing. These two tests drive
 * the seam instead: a real `Shell`, a fake preload, a click on a row, and the panel's own
 * DOM as the only witness.
 */
describe("the right column's opening state (host, 2026-12-03)", () => {
  it("新打开时右栏是关的，状态带上那个开关一按才出现", async () => {
    const m = mockEmrg();
    render(wrapper(<Shell />));
    await waitFor(() => expect(m.onEvent).toHaveBeenCalledTimes(1));
    expect(screen.getByTestId("status-band")).toBeInTheDocument();
    // 关着的时候它连挂载都不该有：留在树里只是不显示，就等于还在占位置、还在读文件。
    expect(screen.queryByTestId("inspector-aside")).toBeNull();
    fireEvent.click(screen.getByTestId("band-toggle-right"));
    expect(await screen.findByTestId("inspector-aside")).toBeInTheDocument();
    // 再按一次收回去，和打开对称。
    fireEvent.click(screen.getByTestId("band-toggle-right"));
    await waitFor(() => expect(screen.queryByTestId("inspector-aside")).toBeNull());
  });
});

describe("the cockpit's file-row wire (issue #3070)", () => {
  it("点左栏的文件行 → 右栏开一个标签，读的是这一行的绝对路径，正文真的到了面板上", async () => {
    const m = mockEmrg();
    m.listFiles.mockResolvedValue({
      entries: [{ name: "notes.txt", path: "/p/emrg/notes.txt", type: "file" }],
      truncated: false,
    });
    m.readFile.mockResolvedValue({
      content: "the seam\nsecond line",
      binary: false,
      truncated: false,
      totalLines: 2,
      size: 20,
    });
    render(wrapper(<Shell />));
    await waitFor(() => expect(m.onEvent).toHaveBeenCalledTimes(1));
    m.emit(openSessionsFrame([{ sid: "s1", title: "Alpha" }], "s1"));

    // 右栏一开始是关的（宿主 2026-12-03），面板没挂载也就没有把手 —— 下面这一行
    // 证明「点文件」自己是把右栏打开的，不是靠它本来就在。
    expect(screen.queryByTestId("inspector-aside")).toBeNull();

    // agent 目录默认收起（rant 2026-11-20T17:56:07 清单 2）：先展开再点行
    fireEvent.click(await screen.findByTestId("left-group-agent-row"));
    const row = await screen.findByTestId("left-tree-agent-row");
    expect(row).toHaveAttribute("data-kind", "text");
    fireEvent.click(row);

    // 标签出现了：把 onOpenFile 从 LeftTrees 上摘掉，或者 editorRef 不接，这里就红。
    const tab = await screen.findByTestId("editor-tab");
    expect(tab).toHaveAttribute("data-path", "/p/emrg/notes.txt");
    // 交上去的是这一行的绝对路径，不是文件名、也不是根的相对路径。
    await waitFor(() => expect(m.readFile).toHaveBeenCalledWith({ path: "/p/emrg/notes.txt" }));
    // 正文从那条通道一路到了面板：真读到和「读出空」在界面上差着一个 dom。
    await waitFor(() => expect(screen.getByTestId("editor-surface")).toHaveTextContent("the seam"));
  });

  it("这个构建没有读文件通道时，面板说读不了，不装作读到了一个空文件", async () => {
    const m = mockEmrg();
    m.listFiles.mockResolvedValue({
      entries: [{ name: "notes.txt", path: "/p/emrg/notes.txt", type: "file" }],
      truncated: false,
    });
    // 通道缺席 —— 这正是 `DaemonBridgeProvider` 那个字面量漏写一个名字时的样子。
    delete (m as { readFile?: unknown }).readFile;
    delete ((window as unknown as { emrg: { readFile?: unknown } }).emrg).readFile;
    render(wrapper(<Shell />));
    await waitFor(() => expect(m.onEvent).toHaveBeenCalledTimes(1));
    m.emit(openSessionsFrame([{ sid: "s1", title: "Alpha" }], "s1"));

    fireEvent.click(await screen.findByTestId("left-group-agent-row"));
    fireEvent.click(await screen.findByTestId("left-tree-agent-row"));

    const failed = await screen.findByTestId("editor-failed");
    expect(failed).toBeInTheDocument();
    expect(screen.queryByTestId("editor-surface")).toBeNull();
  });
});

describe("a remote session's sidebar tree asks that machine (host, 2026-12-23)", () => {
  it("根带回来的 origin 随每一次读目录一起交上去", async () => {
    const m = mockEmrg();
    const origin = "remote|mbp|s1";
    const sessionRoot = "/Users/other/agent/.emrg/sessions/s1";
    m.sessionRoots.mockResolvedValue({ agentRoot: "/Users/other/agent", sessionRoot, origin });
    render(wrapper(<Shell />));
    await waitFor(() => expect(m.onEvent).toHaveBeenCalledTimes(1));
    m.emit(openSessionsFrame([{ sid: "s1", title: "Remote" }], "s1"));
    await waitFor(() => expect(m.sessionRoots).toHaveBeenCalledWith({ sessionId: "s1" }));
    // 会话目录那一组默认展开，所以它一拿到根就去读 —— 而读的不带 origin 就会问本机
    await waitFor(() => expect(m.listFiles).toHaveBeenCalledWith({ path: sessionRoot, origin }));
  });
});

describe("一次性插入只用一次（宿主 2026-12-29：切去关于页再回来，输入框里又长出上次那批批注）", () => {
  it("/rewind 回填 → 宿主发出去 → 切到设置页再回来，输入框还是空的", async () => {
    const m = mockEmrg();
    // DialogHost 自己读 window.emrg 取这条通道，不走 bridge store。
    (window as unknown as { emrg: Record<string, unknown> }).emrg.rewindSession = vi
      .fn()
      .mockResolvedValue({ ok: true });
    m.listHistory.mockResolvedValue({ messages: [{ record_index: 3, content: "上次那句" }] });
    render(wrapper(<Shell />));
    await waitFor(() => expect(m.onEvent).toHaveBeenCalledTimes(1));
    m.emit(openSessionsFrame([{ sid: "s1", title: "Alpha" }], "s1"));
    const text = () => (screen.getByTestId("composer-input") as HTMLTextAreaElement).value;
    await waitFor(() => expect(screen.getByTestId("composer-input")).toBeInTheDocument());

    // ① 真的走一次一次性插入：/rewind 选一条，原文回到输入框。
    await userEvent.type(screen.getByTestId("composer-input"), "/rewind");
    fireEvent.click(screen.getByTestId("composer-send"));
    fireEvent.click(await screen.findByTestId("rewind-point"));
    await waitFor(() => expect(text()).toBe("上次那句"));

    // ② 宿主把它发出去：输入框空了，这份会话的草稿也空了。
    fireEvent.click(screen.getByTestId("composer-send"));
    await waitFor(() => expect(text()).toBe(""));

    // ③ 切到设置页（输入框卸载），再切回来：那条请求已经被用掉了，不该再填一遍。
    fireEvent.click(screen.getByTestId("nav-settings"));
    await waitFor(() => expect(screen.getByTestId("panel-settings")).toBeInTheDocument());
    fireEvent.click(screen.getByTestId("nav-sessions"));
    await waitFor(() => expect(screen.getByTestId("composer-input")).toBeInTheDocument());
    expect(text()).toBe("");
  });
});
