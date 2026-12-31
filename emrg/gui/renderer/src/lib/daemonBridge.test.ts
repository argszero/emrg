import { describe, expect, it, vi } from "vitest";
import { createDaemonBridge, type DaemonEventFrame } from "./daemonBridge";
import { createTranscriptStore } from "./transcript";

/**
 * daemonBridge.test.ts — daemon 事件桥测试（Batch 5 slice 1）。
 * 镜像 vanilla App.handleEvent（app.js 1411-1600）：按 type 路由到 transcript/app store。
 * 严格 sid 路由（#977）：每会话独立 busy/ownStream/disconnected 状态。
 */

function setup() {
  const t = vi.fn((key: string, params?: Record<string, unknown>) => {
    if (key === "app.queued") return `queued:${params?.pos}`;
    if (key === "app.queuedResent") return `resent:${params?.n}`;
    if (key === "app.queuedCancelled") return "cancelled";
    if (key === "app.queuedDropped") return `dropped:${params?.n}`;
    if (key === "app.error") return `err:${params?.msg}`;
    if (key === "app.compactFailed") return `compactFailed:${params?.msg}`;
    return key;
  });
  const transcript = createTranscriptStore({ t });
  const sendMessage = vi.fn().mockResolvedValue({ requestId: "req-1" });
  const setSandbox = vi.fn().mockResolvedValue({ ok: true });
  const setSandboxRoots = vi.fn().mockResolvedValue({ ok: true });
  const setModel = vi.fn().mockResolvedValue({ ok: true, scope: "session" });
  const listModels = vi.fn().mockResolvedValue({
    models: [
      { name: "global-model", context_window: 200000 },
      { name: "big", context_window: 1024000 },
    ],
    current: "global-model",
    inheritsGlobal: true,
  });
  let cb: ((evt: DaemonEventFrame) => void) | null = null;
  const disposeCb = vi.fn();
  const onEvent = vi.fn((handler: (evt: DaemonEventFrame) => void) => {
    cb = handler;
    return disposeCb;
  });
  const localizeImages = vi.fn().mockResolvedValue({});
  const usageWindow = vi.fn().mockResolvedValue({
    input: null, cache: null, output: null, windowStart: null, windowEnd: null,
  });
  const bridge = createDaemonBridge({
    onEvent,
    emrg: { sendMessage, setSandbox, setSandboxRoots, setModel, listModels, usageWindow, localizeImages },
    transcript,
    t,
  });
  return {
    bridge, transcript, t, sendMessage, setSandbox, setSandboxRoots, setModel, listModels,
    usageWindow, localizeImages, onEvent, disposeCb,
    emit: (f: DaemonEventFrame) => cb?.(f),
  };
}

function entriesText(store: ReturnType<typeof createTranscriptStore>, sid: string | null = null): string[] {
  return store.getEntries(sid).map((e) =>
    e.kind === "user" ? `u:${e.text}` : e.kind === "assistant" ? `a:${e.segments.map((s) => s.text).join("")}` : e.kind === "system" ? `s:${e.text}` : `t:${e.kind}`,
  );
}

describe("createDaemonBridge", () => {
  it("订阅 onEvent 并返回 dispose（取消订阅）", () => {
    const { bridge, onEvent, disposeCb } = setup();
    expect(onEvent).toHaveBeenCalledTimes(1);
    bridge.dispose();
    expect(disposeCb).toHaveBeenCalledTimes(1);
  });

  it("message_delta → transcript.handleDelta（chunks 数组与单帧两种形态）", () => {
    const { emit, transcript } = setup();
    emit({ type: "message_delta", data: { chunks: [{ request_id: "r1", content: "Hel" }] }, sid: "s1" });
    emit({ type: "message_delta", data: { chunks: [{ request_id: "r1", content: "lo" }] }, sid: "s1" });
    const txt = entriesText(transcript, "s1");
    expect(txt.some((x) => x === "a:Hello")).toBe(true);
  });

  it("#2351：rewind_result → 丢掉该会话的行并发出重载信号（自己那次与别人的都算）", () => {
    // The defect this pins: a rewind rewrites `history.jsonl`, so a transcript that
    // keeps its rows describes a history that no longer exists. The bridge must act
    // on the *frame* — the daemon broadcasts it to every connection subscribed to
    // the session — which is what makes a second client, and a client that did not
    // perform the rewind, agree with the one that did.
    const { emit, bridge, transcript } = setup();
    emit({ type: "message_delta", data: { chunks: [{ request_id: "r1", content: "gone soon" }] }, sid: "s1" });
    expect(entriesText(transcript, "s1").length).toBeGreaterThan(0);

    emit({ type: "rewind_result", data: { session_id: "s1", ok: true, record_index: 1, kept_count: 1, removed_count: 1, removed: [{ record_index: 1, kind: "message", role: "assistant" }] }, sid: "s1" });

    // ① rows the file no longer holds are gone
    expect(entriesText(transcript, "s1")).toEqual([]);
    // ② the counter Shell reloads on has moved — the value itself is not a claim
    expect(bridge.store.get().rewoundBySid["s1"]).toBe(1);
    expect(bridge.store.get().rewoundBySid["s2"]).toBeUndefined();
  });

  it("#2351：失败的 rewind_result 不动 transcript（历史没被改写）", () => {
    // A refusal (`error`, no `ok`) leaves the file alone, so dropping the rows would
    // erase a transcript that is still exactly what is on disk.
    const { emit, bridge, transcript } = setup();
    emit({ type: "message_delta", data: { chunks: [{ request_id: "r1", content: "still here" }] }, sid: "s1" });
    emit({ type: "rewind_result", data: { error: "record_index 9 out of range (0-2)" }, sid: "s1" });
    expect(entriesText(transcript, "s1").some((x) => x.includes("still here"))).toBe(true);
    expect(bridge.store.get().rewoundBySid["s1"]).toBeUndefined();
  });

  it("done → transcript.handleDone + 该会话的 busy 收敛（daemon 的回合终局为准）", () => {
    const { emit, bridge } = setup();
    bridge.store.update((s) => ({ ...s, busyBySid: { ...s.busyBySid, s1: true } }));
    bridge.handleFrame({ type: "message_delta", data: { chunks: [{ request_id: "r1", content: "x" }] }, sid: "s1" });
    bridge.handleFrame({ type: "done", data: { request_id: "r1" }, sid: "s1" });
    expect(bridge.store.get().busyBySid["s1"]).toBe(false);
  });

  it("渲染状态里没有「谁的消息」这张表（rant 2026-09-29T15:52:49 要求 3）", () => {
    // 本连接在途的 request id 是连接内簿记，不是可渲染状态：它一旦回到 store，
    // 渲染器就能再据此给消息打「来自其他客户端」标——正是本条要求要拆掉的东西。
    const { bridge } = setup();
    expect("ownStreamRidBySid" in bridge.store.get()).toBe(false);
  });

  it("tool_started / tool_finished → 工具行状态", () => {
    const { emit, transcript } = setup();
    emit({ type: "tool_started", data: { request_id: "r1", tool_call_id: "c1", tool_name: "bash", intent: "run" }, sid: "s1" });
    const rows = transcript.getEntries("s1").filter((e) => e.kind === "tool-row");
    expect(rows).toHaveLength(1);
    emit({ type: "tool_finished", data: { tool_call_id: "c1", tool_name: "bash", elapsed: 5, content: "out" }, sid: "s1" });
    const after = transcript.getEntries("s1").filter((e) => e.kind === "tool-row");
    expect((after[0] as { row: { status: string } }).row.status).toBe("done");
  });

  it("cancelled → clearTyping + 释放锁（无 request_id 全清）+ 打中断那一行", () => {
    const { emit, bridge, transcript } = setup();
    bridge.handleFrame({ type: "message_delta", data: { chunks: [{ request_id: "r1", content: "partial" }] }, sid: "s1" });
    bridge.handleFrame({ type: "cancelled", data: {}, sid: "s1" });
    expect(bridge.store.get().busyBySid["s1"]).toBe(false);
    // Rant 2026-09-20T12:50:13：结束这轮的唯一陈述是这条回执。曾经这行由 Composer.stop()
    // 本地打（于是「按 Esc 的一端已中断，真正跑着这轮的另一端服务端毫无反应」）。
    expect(entriesText(transcript, "s1")).toContain("s:chat.interrupted");
  });

  it("cancelled 是会话级回执：旁观的一端也打那一行，且只打进它订阅的那个会话", () => {
    const { bridge, transcript } = setup();
    for (const sid of ["sA", "sB"]) {
      bridge.store.update((s) => ({ ...s, busyBySid: { ...s.busyBySid, [sid]: true } }));
    }
    // A 端发起的取消广播到所有订阅该会话的连接：这里扮演「看着 sA 的另一端」。
    bridge.handleFrame({ type: "cancelled", data: { type: "cancelled", session_id: "sA" }, sid: "sA" });
    expect(entriesText(transcript, "sA")).toContain("s:chat.interrupted");
    expect(bridge.store.get().busyBySid["sA"]).toBe(false);
    // 不在看 sA 的那个会话既不打字、也不被清 busy——它这轮还在跑。
    expect(entriesText(transcript, "sB")).not.toContain("s:chat.interrupted");
    expect(bridge.store.get().busyBySid["sB"]).toBe(true);
  });

  it("sessions / open_sessions → store 更新", () => {
    const { emit, bridge } = setup();
    emit({ type: "sessions", data: { sessions: [{ session_id: "s1", title: "T" }] }, sid: null });
    expect(bridge.store.get().sessions).toEqual([{ session_id: "s1", title: "T" }]);
    emit({ type: "open_sessions", data: { openSessions: [{ sid: "s1", projectName: "p" }] }, sid: null });
    expect(bridge.store.get().openSessions).toEqual([{ sid: "s1", projectName: "p" }]);
  });

  it("status → 连接状态 + serverId/model/version；pong → serverId/model/evolutionCount", () => {
    const { emit, bridge } = setup();
    emit({ type: "status", data: { connected: true, server_id: "sv1", model: "m1", current_version: "v1" }, sid: null });
    let st = bridge.store.get();
    expect(st.connected).toBe(true);
    expect(st.serverId).toBe("sv1");
    expect(st.model).toBe("m1");
    expect(st.currentVersion).toBe("v1");
    emit({ type: "pong", data: { identity: { instance_id: "sv2" }, model: "m2", evolution_count: 7 }, sid: null });
    st = bridge.store.get();
    expect(st.serverId).toBe("sv2");
    expect(st.model).toBe("m2");
    expect(st.evolutionCount).toBe(7);
  });

  it("生效的图片能力来自 daemon 的 pong / status / config_applied，且缺字段时不改口", () => {
    // Rant 2026-09-17T16:53:02：界面要显示 daemon 实际依据的 vision，而不是
    // config.toml 的声明值。三个报告点：pong（连接/心跳）、status（main 的
    // pong 广播）、config_applied（热重载帧）。缺字段 ≠ false：没有读数时保持
    // 上一个已知值，从未有过读数时为 null。
    const { emit, bridge } = setup();
    expect(bridge.store.get().vision).toBeNull();

    emit({ type: "pong", data: { identity: { instance_id: "sv1" }, model: "m1", vision: true }, sid: null });
    expect(bridge.store.get().vision).toBe(true);

    emit({ type: "status", data: { connected: true, model: "m1", vision: false }, sid: null });
    expect(bridge.store.get().vision).toBe(false);

    emit({ type: "config_applied", data: { model: "m2", vision: true, applied: ["vision"] }, sid: null });
    let st = bridge.store.get();
    expect(st.model).toBe("m2");
    expect(st.vision).toBe(true);

    // 不带 vision 的帧不动它（旧的 config_applied/model_set 载荷形态）
    emit({ type: "config_applied", data: { model: "m3", applied: ["max_tokens"] }, sid: null });
    st = bridge.store.get();
    expect(st.model).toBe("m3");
    expect(st.vision).toBe(true);
    emit({ type: "pong", data: { identity: { instance_id: "sv1" }, model: "m3" }, sid: null });
    expect(bridge.store.get().vision).toBe(true);
  });

  /**
   * 会话邮箱（design §03）：`inbox` 帧带的是**整条**队列（谁在排、第几位、开头几个字），
   * 界面整份替换、不自己加减位置；`dropped > 0` 时再说清走了几条；排队的信被投递时
   * `user_message` 帧认领着那一行，标记随之清掉。
   *
   * 旧形状把排队提示追加成一条 `system` 记录，而这份 transcript 只追加 —— 那句「还没发
   * 出去」在消息真的发出去之后留在屏幕上，撤不掉，也没人负责撤。
   */
  const rowOf = (store: ReturnType<typeof createTranscriptStore>, sid: string, rid: string) => {
    const e = store.getEntries(sid).find((x) => x.kind === "user" && x.rid === rid);
    return e?.kind === "user" ? e : undefined;
  };

  it("inbox 帧 → 整条队列落到本会话：我的那一行标上它的 position，且不追加系统消息", () => {
    const { emit, transcript } = setup();
    transcript.addUserMessage("hello", "s2", { requestId: "r1" });
    emit({
      type: "inbox",
      data: { session_id: "s2", queue: [{ request_id: "r1", position: 1, preview: "hello" }] },
      sid: "s2",
    });
    expect(transcript.getEntries("s2").filter((e) => e.kind === "system")).toHaveLength(0);
    expect(rowOf(transcript, "s2", "r1")?.queuedPosition).toBe(1);
    expect(transcript.getInbox("s2")).toEqual([{ request_id: "r1", position: 1, preview: "hello" }]);
  });

  it("inbox 帧整份替换：撤掉前面那条后，daemon 说谁是第几就是第几（不自己减一）", () => {
    const { emit, transcript } = setup();
    transcript.addUserMessage("a", "s2", { requestId: "r1" });
    transcript.addUserMessage("b", "s2", { requestId: "r2" });
    emit({
      type: "inbox",
      data: {
        queue: [
          { request_id: "r1", position: 1, preview: "a" },
          { request_id: "r2", position: 2, preview: "b" },
        ],
      },
      sid: "s2",
    });
    expect(rowOf(transcript, "s2", "r2")?.queuedPosition).toBe(2);

    // r1 撤回（或投递）：daemon 广播的新队列里只有 r2，它现在是第 1 位。
    emit({ type: "inbox", data: { queue: [{ request_id: "r2", position: 1, preview: "b" }] }, sid: "s2" });
    expect(rowOf(transcript, "s2", "r1")?.queuedPosition).toBeUndefined();
    expect(rowOf(transcript, "s2", "r2")?.queuedPosition).toBe(1);
    expect(transcript.getInbox("s2").map((it) => it.request_id)).toEqual(["r2"]);
  });

  it("inbox 帧的队列里没有我这一行 → 标记清掉；队列别处（另一个会话）不受影响", () => {
    const { emit, transcript } = setup();
    transcript.addUserMessage("a", "s2", { requestId: "r1" });
    transcript.addUserMessage("other", "s3", { requestId: "r9" });
    emit({
      type: "inbox",
      data: { queue: [{ request_id: "r1", position: 1 }, { request_id: "r9", position: 2 }] },
      sid: "s2",
    });
    expect(rowOf(transcript, "s2", "r1")?.queuedPosition).toBe(1);
    expect(rowOf(transcript, "s3", "r9")?.queuedPosition).toBeUndefined();

    // 空队列 = 确实没有排队的 → 标记失去意义，一起没。
    emit({ type: "inbox", data: { queue: [] }, sid: "s2" });
    expect(rowOf(transcript, "s2", "r1")?.queuedPosition).toBeUndefined();
    expect(transcript.getInbox("s2")).toEqual([]);
  });

  it("不带 queue 的 inbox 帧不动标记：undefined 不是「队列空了」", () => {
    const { emit, transcript } = setup();
    transcript.addUserMessage("a", "s2", { requestId: "r1" });
    emit({ type: "inbox", data: { queue: [{ request_id: "r1", position: 1 }] }, sid: "s2" });
    expect(rowOf(transcript, "s2", "r1")?.queuedPosition).toBe(1);
    emit({ type: "inbox", data: {}, sid: "s2" });
    expect(rowOf(transcript, "s2", "r1")?.queuedPosition).toBe(1);
  });

  it("dropped > 0：说清走了几条，并把所有排队标记清掉", () => {
    const { emit, transcript } = setup();
    transcript.addUserMessage("a", "s2", { requestId: "r1" });
    emit({
      type: "inbox",
      data: { queue: [{ request_id: "r1", position: 1 }] },
      sid: "s2",
    });
    expect(rowOf(transcript, "s2", "r1")?.queuedPosition).toBe(1);

    emit({ type: "inbox", data: { queue: [], dropped: 2 }, sid: "s2" });
    expect(rowOf(transcript, "s2", "r1")?.queuedPosition).toBeUndefined();
    expect(transcript.getInbox("s2")).toEqual([]);
    expect(entriesText(transcript, "s2")).toContain("s:dropped:2");
  });

  it("dropped 缺席或为 0 时不落系统消息（正常的队列变动不是「丢弃」）", () => {
    const { emit, transcript } = setup();
    transcript.addUserMessage("a", "s2", { requestId: "r1" });
    emit({ type: "inbox", data: { queue: [{ request_id: "r1", position: 1 }], dropped: 0 }, sid: "s2" });
    emit({ type: "inbox", data: { queue: [] }, sid: "s2" });
    expect(entriesText(transcript, "s2")).toEqual(["u:a"]);
  });

  it("user_message 帧带着我的 request_id 到达 → 那一行的排队标记清掉，时刻补上", () => {
    const { emit, transcript } = setup();
    transcript.addUserMessage("queued", "s2", { requestId: "r1" });
    emit({ type: "inbox", data: { queue: [{ request_id: "r1", position: 1, preview: "queued" }] }, sid: "s2" });
    expect(rowOf(transcript, "s2", "r1")?.queuedPosition).toBe(1);

    emit({
      type: "user_message",
      data: { request_id: "r1", timestamp: "2026-11-24T21:00:00", content: "queued" },
      sid: "s2",
    });
    const row = rowOf(transcript, "s2", "r1");
    expect(row?.queuedPosition).toBeUndefined();
    expect(row?.timestamp).toBe("2026-11-24T21:00:00");
    expect(entriesText(transcript, "s2").some((x) => x.startsWith("s:"))).toBe(false);
  });

  it("inbox_withdrawn 回执带着撤回后的整条队列 → 照它重画（幂等）；不带 queue 时是空操作", () => {
    const { emit, transcript } = setup();
    transcript.addUserMessage("a", "s2", { requestId: "r1" });
    transcript.addUserMessage("b", "s2", { requestId: "r2" });
    emit({
      type: "inbox",
      data: { queue: [{ request_id: "r1", position: 1 }, { request_id: "r2", position: 2 }] },
      sid: "s2",
    });
    emit({
      type: "inbox_withdrawn",
      data: { session_id: "s2", request_id: "r1", ok: true, changed: true, queue: [{ request_id: "r2", position: 1 }] },
      sid: "s2",
    });
    expect(rowOf(transcript, "s2", "r1")?.queuedPosition).toBeUndefined();
    expect(rowOf(transcript, "s2", "r2")?.queuedPosition).toBe(1);

    // changed:false（已经被读走或被别人撤了）不是错误，也不带队列 → 什么都不必动。
    emit({
      type: "inbox_withdrawn",
      data: { session_id: "s2", request_id: "r2", ok: true, changed: false },
      sid: "s2",
    });
    expect(rowOf(transcript, "s2", "r2")?.queuedPosition).toBe(1);
    expect(entriesText(transcript, "s2").some((x) => x.startsWith("s:"))).toBe(false);
  });

  it("compact_result：自动压缩的进度通知不显示，完成那一帧落一行系统提示", () => {
    const { emit, transcript } = setup();
    // `auto` 且一条也没压：daemon 的「正在自动压缩…」进度帧，TUI 同样跳过
    // （`emrg/client/app.py:2075`）。写了这一行，屏幕每次自动压缩都多一句空话。
    emit({
      type: "compact_result",
      data: { session_id: "s1", messages_compacted: 0, summary: "Auto-compacting...", auto: true },
      sid: "s1",
    });
    expect(entriesText(transcript, "s1")).toEqual([]);
    // 压了 22 条：与回放同一个键（#2351）
    emit({
      type: "compact_result",
      data: { session_id: "s1", messages_compacted: 22, summary: "…", auto: true },
      sid: "s1",
    });
    expect(entriesText(transcript, "s1")).toEqual(["s:app.compacted"]);
  });

  it("compact_result：没得压与失败各说各的，并按帧里的 session_id 落行", () => {
    const { emit, transcript } = setup();
    // 显式 `/compact` 撞上空历史（daemon 回 messages_compacted: 0，无 error）
    emit({
      type: "compact_result",
      data: { session_id: "s1", messages_compacted: 0, summary: "Not enough messages to compact." },
      sid: "s1",
    });
    expect(entriesText(transcript, "s1")).toEqual(["s:app.nothingToCompact"]);
    // 失败帧带 `error`，中间层按原名转来；`Compact failed:` 前缀是 daemon 的，
    // 由本地文案给出，不重复一遍。
    emit({
      type: "compact_result",
      data: { session_id: "s2", messages_compacted: 0, error: "Compact failed: boom" },
      sid: "s1",
    });
    expect(entriesText(transcript, "s2")).toEqual(["s:compactFailed:boom"]);
    expect(entriesText(transcript, "s1")).toEqual(["s:app.nothingToCompact"]);
  });

  it("compact_result 失败不冒充一轮结束：自有流锁留在原处", () => {
    const { emit, bridge, transcript } = setup();
    emit({ type: "turn_start", data: { started_at: 1756785600.5 }, sid: "s1" });
    emit({
      type: "compact_result",
      data: { session_id: "s1", messages_compacted: 0, error: "Compact failed: boom", auto: false },
      sid: "s1",
    });
    // 渲染层 `case "error"` 才是释放流锁的那一支；压缩失败走的不是它
    expect(bridge.store.get().busyBySid["s1"]).toBe(true);
    expect(entriesText(transcript, "s1")).toEqual(["s:compactFailed:boom"]);
  });

  it("turn_start → busy + turnStartBySid（epoch ms 换算，含后台/其他客户端 turn）", () => {
    const { emit, bridge } = setup();
    emit({ type: "turn_start", data: { started_at: 1756785600.5 }, sid: "s1" });
    const st = bridge.store.get();
    expect(st.busyBySid["s1"]).toBe(true);
    expect(st.turnStartBySid["s1"]).toBe(1756785600500);
  });

  it("issue #3039：轮数端到端消失——本端不再保留「每个会话在第几轮」", () => {
    // 状态带去掉了轮数那一格，所以读它的那条路也一起删：留一份没人读的状态就是第二
    // 份答案。这一帧仍然留下它原本就在做的事（重读花费），只是不再写轮数。
    const { emit, bridge } = setup();
    const has = (k: string) => Object.prototype.hasOwnProperty.call(bridge.store.get(), k);
    expect(has("roundBySid")).toBe(false);
    // 花费不是任何 per-turn 字段的事（rant 2026-11-19T09:31:00）
    expect(has("turnTokensBySid")).toBe(false);
    emit({ type: "turn_progress", data: { round: 3 }, sid: "s1" });
    expect(has("roundBySid")).toBe(false);
    // 帧本身照旧生效：turn_start 仍然置 busy
    emit({ type: "turn_start", data: { started_at: 1756785600.5 }, sid: "s1" });
    expect(bridge.store.get().busyBySid["s1"]).toBe(true);
  });

  it("rant 2026-11-19T09:31:00：花费读数是 daemon 的 24 小时窗口，三段分开、坏值不编数字", async () => {
    // 状态带的花费来自 daemon 的账本，不是本端累加：换会话、关窗口、重启 GUI 都
    // 不该把它清零。这里钉三件事：三段按 daemon 报的原样存、坏值变 null 而不是 NaN、
    // 以及它不再按会话键控（窗口是宿主的，不是某个会话的）。
    const { emit, bridge, usageWindow } = setup();
    usageWindow.mockResolvedValue({
      input: 12_300_000, cache: 11_100_000, output: 245_000,
      windowStart: 1_700_000_000, windowEnd: 1_700_086_400,
    });
    emit({ type: "turn_progress", data: {}, sid: "s1" });
    await vi.waitFor(() => expect(bridge.store.get().usageWindow).not.toBeNull());
    const reading = bridge.store.get().usageWindow!;
    expect(reading.input).toBe(12_300_000);
    expect(reading.cache).toBe(11_100_000);
    expect(reading.output).toBe(245_000);
    expect(reading.windowEnd).toBe(1_700_086_400);

    usageWindow.mockResolvedValue({ input: "abc", cache: null, output: -5, windowStart: "x" });
    emit({ type: "turn_progress", data: {}, sid: "s1" });
    await vi.waitFor(() => expect(bridge.store.get().usageWindow?.input).toBeNull());
    const bad = bridge.store.get().usageWindow!;
    expect(bad.output).toBeNull();
    expect(bad.windowStart).toBeNull();
    expect(Number.isNaN(bad.input as unknown as number)).toBe(false);
  });

  it("issue #3072：一次请求带回两个读数，本会话那份存在旁边，不顶替本机那份", async () => {
    const { bridge, usageWindow } = setup();
    usageWindow.mockResolvedValue({
      input: 262_600_000, cache: 241_000_000, output: 4_100_000,
      session: { input: 15_200_000, cache: 14_100_000, output: 245_000 },
      windowStart: 1, windowEnd: 2,
    });
    bridge.setUsageSession("s1");
    await vi.waitFor(() =>
      expect(bridge.store.get().usageWindow?.sessionInput).toBe(15_200_000));

    const reading = bridge.store.get().usageWindow!;
    expect(reading.input).toBe(262_600_000);
    expect(reading.sessionOutput).toBe(245_000);
    // the question named the session it was asking about — a request that names none
    // is answered with no session reading at all (item 5)
    expect(usageWindow).toHaveBeenLastCalledWith({ sessionId: "s1" });
  });

  it("issue #3072 第 5 条：没点名会话时，本会话那份是「没测到」，不是本机那个数", async () => {
    const { bridge, usageWindow, emit } = setup();
    usageWindow.mockResolvedValue({ input: 100, cache: 40, output: 7, windowStart: 1, windowEnd: 2 });
    // Nothing has told the bridge which session is on screen, which is a cold start's
    // state; the frame drives a read through the same path the poll uses.
    emit({ type: "turn_progress", data: {}, sid: "s1" });
    await vi.waitFor(() => expect(bridge.store.get().usageWindow?.input).toBe(100));
    // the question named no session, which is why the answer has no session side
    expect(usageWindow).toHaveBeenLastCalledWith({ sessionId: null });
    const reading = bridge.store.get().usageWindow!;
    expect(reading.sessionInput).toBeNull();
    expect(reading.sessionCache).toBeNull();
    expect(reading.sessionOutput).toBeNull();
  });

  it("issue #3072 第 7 条：换会话先清掉上一份、立刻再问，不等下一次轮询", async () => {
    const { bridge, usageWindow } = setup();
    usageWindow.mockResolvedValue({
      input: 262_600_000, cache: 1, output: 2,
      session: { input: 15_200_000, cache: 3, output: 4 },
      windowStart: 1, windowEnd: 2,
    });
    bridge.setUsageSession("s1");
    await vi.waitFor(() =>
      expect(bridge.store.get().usageWindow?.sessionInput).toBe(15_200_000));

    // the next answer is held, so what is read below is the switch's own effect
    let release: ((v: unknown) => void) | null = null;
    usageWindow.mockImplementationOnce(
      () => new Promise((res) => { release = res as (v: unknown) => void; }));
    bridge.setUsageSession("s2");

    const midSwitch = bridge.store.get().usageWindow!;
    // the previous conversation's three figures are gone before any answer arrives…
    expect(midSwitch.sessionInput).toBeNull();
    expect(midSwitch.sessionCache).toBeNull();
    expect(midSwitch.sessionOutput).toBeNull();
    // …while the machine's three stay: they belong to the window, not to a conversation
    expect(midSwitch.input).toBe(262_600_000);
    // and the question went out at once rather than at the next 15-second tick
    expect(usageWindow).toHaveBeenLastCalledWith({ sessionId: "s2" });

    release!({ input: 300, cache: 5, output: 6, session: { input: 30, cache: 7, output: 8 },
      windowStart: 1, windowEnd: 2 });
    await vi.waitFor(() => expect(bridge.store.get().usageWindow?.sessionInput).toBe(30));
  });

  it("issue #3072：换会话后迟到的旧答案不落到新会话名下", async () => {
    // A read in flight when the session changes answers about the conversation that was
    // open when it was asked. Storing it now puts one session's figures under another's
    // name — the same defect as not clearing, arriving one tick late.
    const { bridge, usageWindow } = setup();
    const held: Record<string, (v: unknown) => void> = {};
    usageWindow.mockImplementation((p?: { sessionId?: string | null }) =>
      new Promise((res) => { held[p?.sessionId ?? "none"] = res as (v: unknown) => void; }));

    bridge.setUsageSession("s1");
    bridge.setUsageSession("s2");
    held["s2"]({ input: 200, output: 2, session: { input: 20, output: 2 }, windowStart: 1, windowEnd: 2 });
    await vi.waitFor(() => expect(bridge.store.get().usageWindow?.sessionInput).toBe(20));

    held["s1"]({ input: 100, output: 1, session: { input: 10, output: 1 }, windowStart: 1, windowEnd: 2 });
    await Promise.resolve();
    await Promise.resolve();
    expect(bridge.store.get().usageWindow?.sessionInput).toBe(20);
    expect(bridge.store.get().usageWindow?.input).toBe(200);
  });

  it("rant 2026-11-20T09:54:50 第 2 条：打开即读一次，此后每 15 秒刷新一次", async () => {
    // 滚动窗口的远端跟着时钟走：只在下一次有事发生时才读的客户端，会显示一个不再缩小的
    // 数字。所以这里钉住两件事——挂载后立刻就有一读，以及之后是 15 秒而不是 15 分钟。
    vi.useFakeTimers();
    try {
      const { usageWindow } = setup();
      await vi.advanceTimersByTimeAsync(0);
      expect(usageWindow).toHaveBeenCalledTimes(1);
      await vi.advanceTimersByTimeAsync(15_000);
      expect(usageWindow).toHaveBeenCalledTimes(2);
      await vi.advanceTimersByTimeAsync(15_000);
      expect(usageWindow).toHaveBeenCalledTimes(3);
      // 没到点就不读：这条让「改慢」也红，而不是只让「改快」红。
      await vi.advanceTimersByTimeAsync(14_000);
      expect(usageWindow).toHaveBeenCalledTimes(3);
    } finally {
      vi.useRealTimers();
    }
  });

  it("rant 2026-11-20T09:54:50 第 4 条：读失败保留上一次读数，不写 0", async () => {
    // 0 是「这 24 小时没花钱」的断言。一次读失败只能说明没读到，所以上一次的读数必须
    // 留在原处——把失败写成 0，等于替 daemon 报了一个它没报的数。
    const { emit, bridge, usageWindow } = setup();
    usageWindow.mockResolvedValue({
      input: 100, cache: 10, output: 5, windowStart: 1, windowEnd: 2,
    });
    emit({ type: "turn_progress", data: {}, sid: "s1" });
    await vi.waitFor(() => expect(bridge.store.get().usageWindow?.input).toBe(100));

    usageWindow.mockRejectedValue(new Error("daemon down"));
    const callsBefore = usageWindow.mock.calls.length;
    emit({ type: "turn_progress", data: {}, sid: "s1" });
    await vi.waitFor(() => expect(usageWindow.mock.calls.length).toBe(callsBefore + 1));
    const kept = bridge.store.get().usageWindow!;
    expect(kept.input).toBe(100);
    expect(kept.cache).toBe(10);
    expect(kept.output).toBe(5);
  });

  it("turn_end → 清 busy + turnStartBySid（幂等，与 done 重复不炸）", () => {
    const { emit, bridge } = setup();
    emit({ type: "turn_start", data: { started_at: 1756785600.5 }, sid: "s1" });
    emit({ type: "turn_end", data: {}, sid: "s1" });
    let st = bridge.store.get();
    expect(st.busyBySid["s1"]).toBe(false);
    expect(st.turnStartBySid["s1"]).toBeUndefined();
    // 幂等：done 后再 turn_end 不抛错、状态保持
    emit({ type: "turn_end", data: {}, sid: "s1" });
    st = bridge.store.get();
    expect(st.busyBySid["s1"]).toBe(false);
    expect(st.turnStartBySid["s1"]).toBeUndefined();
  });

  it("resume_result 快照 → 中途打开一个已在跑的会话，计时从 daemon 的时刻起算（requirement 2）", () => {
    // rant 2026-09-27T18:41:52：`turn_start` 只在轮开始那一刻广播，中途打开的会话收不到它，
    // 所以快照里的 `meta.turn` 是唯一来源。这里的断言落在 store 上而不是渲染上：
    // 时刻必须是 daemon 给的那一个（1756785600.5s → 1756785600500ms），
    // 而不是「客户端见到它时」的 Date.now()。
    const { emit, bridge } = setup();
    emit({
      type: "command_result",
      data: { type: "resume_result", session_id: "s1", meta: { turn: { running: true, started_at: 1756785600.5 } } },
      sid: "s1",
    } as DaemonEventFrame);
    const st = bridge.store.get();
    expect(st.turnStartBySid["s1"]).toBe(1756785600500);
    expect(st.busyBySid["s1"]).toBe(true);
  });

  it("resume_result 快照说没有轮 → 清掉上一条连接留下的时刻（不能假装还在跑）", () => {
    const { emit, bridge } = setup();
    emit({ type: "turn_start", data: { started_at: 1756785600 }, sid: "s1" });
    expect(bridge.store.get().turnStartBySid["s1"]).toBe(1756785600000);
    emit({
      type: "command_result",
      data: { type: "resume_result", session_id: "s1", meta: { turn: { running: false, started_at: null } } },
      sid: "s1",
    } as DaemonEventFrame);
    const st = bridge.store.get();
    expect(st.turnStartBySid["s1"]).toBeUndefined();
    expect(st.busyBySid["s1"]).toBe(false);
  });

  it("command_result 里不是 resume_result 的帧 → 不碰轮状态（别把它当快照读）", () => {
    const { emit, bridge } = setup();
    emit({
      type: "command_result",
      data: { type: "model_set", meta: { turn: { running: true, started_at: 1756785600 } } },
      sid: "s1",
    } as DaemonEventFrame);
    expect(bridge.store.get().turnStartBySid["s1"]).toBeUndefined();
  });

  it("done / cancelled → 顺带清 turn 计时（幂等兜底）", () => {    const { emit, bridge } = setup();
    emit({ type: "turn_start", data: { started_at: 1756785600 }, sid: "s1" });
    emit({ type: "done", data: { request_id: "r1" }, sid: "s1" });
    let st = bridge.store.get();
    expect(st.turnStartBySid["s1"]).toBeUndefined();
    emit({ type: "turn_start", data: { started_at: 1756785601 }, sid: "s1" });
    emit({ type: "cancelled", data: {}, sid: "s1" });
    st = bridge.store.get();
    expect(st.busyBySid["s1"]).toBe(false);
    expect(st.turnStartBySid["s1"]).toBeUndefined();
  });

  it("error → 错误系统消息 + 释放锁", () => {
    const { emit, bridge, transcript } = setup();
    bridge.handleFrame({ type: "message_delta", data: { chunks: [{ request_id: "r1", content: "x" }] }, sid: "s1" });
    bridge.handleFrame({ type: "done", data: { request_id: "r1" }, sid: "s1" });
    emit({ type: "error", data: { message: "boom" }, sid: "s1" });
    expect(entriesText(transcript, "s1")).toContain("s:err:boom");
  });

  it("失败轮的裸 {error} 帧 → 原因文本非空地渲染出来（issue #2675）", () => {
    // The daemon announces a failed turn as a bare `{error}` frame, and the reason
    // rides `error` — not `message`. Reading only `message` rendered this template
    // with nothing in it, so a refused turn showed an empty error line in the GUI
    // while the TUI showed the reason (rant 2026-11-02T18:47:04). The assertion is
    // that the *reason text* reaches the transcript, because an empty render is
    // exactly the defect.
    const { emit, transcript } = setup();
    const reason = "LLM error: LLM request failed: 402 — 点数余额不足";
    emit({ type: "error", data: { error: reason }, sid: "s1" });

    const txt = entriesText(transcript, "s1");
    expect(txt).toContain(`s:err:${reason}`);
    expect(txt.some((x) => x === "s:err:")).toBe(false);
  });

  it("disconnected → 按 sid 标记 + 清锁 + 清队列；无 sid → 全局 connected=false", () => {
    const { emit, bridge } = setup();
    emit({ type: "status", data: { connected: true }, sid: null });
    bridge.store.update((s) => ({ ...s, busyBySid: { ...s.busyBySid, s1: true } }));
    emit({ type: "disconnected", data: {}, sid: "s1" });
    let st = bridge.store.get();
    expect(st.disconnectedBySid["s1"]).toBe(true);
    expect(st.connected).toBe(true); // 后台会话断连不触发全局
    emit({ type: "disconnected", data: {}, sid: null });
    st = bridge.store.get();
    expect(st.connected).toBe(false);
  });

  it("disconnected → 清表头计时 + 停打字 + 在跑的工具卡标成 interrupted（issue #3492）", () => {
    const { emit, bridge, transcript } = setup();
    bridge.store.update((s) => ({ ...s, busyBySid: { ...s.busyBySid, s1: true } }));
    bridge.handleFrame({ type: "turn_start", data: { session_id: "s1", started_at: 1000 }, sid: "s1" });
    bridge.handleFrame({ type: "message_delta", data: { chunks: [{ request_id: "r1", content: "部分" }] }, sid: "s1" });
    bridge.handleFrame({
      type: "tool_started",
      data: { request_id: "r1", tool_call_id: "c1", tool_name: "bash", intent: "run", started_at: 1000 },
      sid: "s1",
    });
    const row = () =>
      transcript.getEntries("s1").filter((e) => e.kind === "tool-row")[0] as { row: { status: string } };
    // 前提先钉住：断开前这个会话确实在跑、卡片确实在转 —— 否则下面的断言也可能是空过的
    expect(bridge.store.get().turnStartBySid["s1"]).toBe(1000000);
    expect(row().row.status).toBe("running");

    emit({ type: "disconnected", data: {}, sid: "s1" });

    const st = bridge.store.get();
    expect(st.busyBySid["s1"]).toBe(false);
    expect(st.disconnectedBySid["s1"]).toBe(true);
    // 秒表停：`turnStartBySid` 是那一行的计时基准，留在表上表头就还在走
    expect(st.turnStartBySid["s1"]).toBeUndefined();
    // 卡片停：等不到 `tool_end` 的那一行不是「还在跑」，也不是「失败」
    expect(row().row.status).toBe("interrupted");
    // 打字指示也停：它等的 `done` 同样不会来
    const segs = transcript
      .getEntries("s1")
      .filter((e) => e.kind === "assistant")
      .flatMap((e) => (e as { segments: { typing?: boolean }[] }).segments);
    expect(segs.every((s) => !s.typing)).toBe(true);
  });

  it("断连后 resume_result 回来 → 标记复位（横幅撤掉，宿主 2026-12-31 的截图）", () => {
    const { emit, bridge } = setup();
    emit({ type: "disconnected", data: {}, sid: "s1" });
    // 前提先钉住：断开确实立起了标记 —— 否则下面的 false 可能是空过的
    expect(bridge.store.get().disconnectedBySid["s1"]).toBe(true);
    emit({
      type: "command_result",
      data: { type: "resume_result", session_id: "s1", meta: { turn: { running: false, started_at: null } } },
      sid: "s1",
    } as DaemonEventFrame);
    expect(bridge.store.get().disconnectedBySid["s1"]).toBe(false);
  });

  it("断连后该会话的任意活帧到达都复位，不只是 resume_result", () => {
    for (const type of ["message_delta", "done", "inbox"]) {
      const { emit, bridge } = setup();
      emit({ type: "disconnected", data: {}, sid: "s1" });
      expect(bridge.store.get().disconnectedBySid["s1"]).toBe(true);
      emit({
        type,
        data: type === "message_delta" ? { chunks: [{ request_id: "r1", content: "a" }] } : {},
        sid: "s1",
      } as DaemonEventFrame);
      expect(bridge.store.get().disconnectedBySid["s1"], `${type} 到达后仍挂着断连`).toBe(false);
    }
  });

  it("复位只作用于到达的那一帧的 sid：s2 的帧不清 s1 的断开", () => {
    const { emit, bridge } = setup();
    emit({ type: "disconnected", data: {}, sid: "s1" });
    emit({ type: "disconnected", data: {}, sid: "s2" });
    emit({ type: "message_delta", data: { chunks: [{ request_id: "r1", content: "b" }] }, sid: "s2" });
    const st = bridge.store.get();
    expect(st.disconnectedBySid["s2"]).toBe(false);
    expect(st.disconnectedBySid["s1"]).toBe(true);
  });

  it("disconnected 帧自己不复位自己：重连失败又断一次，标记仍是 true", () => {
    const { emit, bridge } = setup();
    emit({ type: "disconnected", data: {}, sid: "s1" });
    emit({ type: "disconnected", data: {}, sid: "s1" });
    expect(bridge.store.get().disconnectedBySid["s1"]).toBe(true);
  });

  it("未知事件类型静默忽略", () => {
    const { emit, transcript } = setup();
    emit({ type: "future_type", data: {}, sid: null });
    expect(entriesText(transcript)).toEqual([]);
  });

  it("sid 隔离：s1 的 done 不释放 s2 的锁", () => {
    const { emit, bridge } = setup();
    // 模拟 s1 流式 + s2 流式（P3：每会话独立 busy 锁）
    bridge.store.update((s) => ({ ...s, busyBySid: { ...s.busyBySid, s1: true, s2: true } }));
    bridge.handleFrame({ type: "message_delta", data: { chunks: [{ request_id: "r1", content: "a" }] }, sid: "s1" });
    bridge.handleFrame({ type: "message_delta", data: { chunks: [{ request_id: "r2", content: "b" }] }, sid: "s2" });
    bridge.handleFrame({ type: "done", data: { request_id: "r1" }, sid: "s1" });
    const st = bridge.store.get();
    expect(st.busyBySid["s1"]).toBe(false);
    expect(st.busyBySid["s2"]).toBe(true); // s2 锁保留
  });

  it("applyInit 融合 init 返回 → store（connected/会话/model，vanilla boot 语义）", () => {
    const { bridge } = setup();
    bridge.applyInit({
      config_exists: true,
      api_key_configured: true,
      server_id: "inst-1",
      model: "gpt-4o",
      evolution_count: 42,
      current_version: "0.2.81",
      sessions: [{ session_id: "s1", title: "hello" }],
      open_sessions: [{ sid: "s1", projectName: "p" }],
    });
    let st = bridge.store.get();
    expect(st.configured).toBe(true);
    expect(st.serverId).toBe("inst-1");
    expect(st.model).toBe("gpt-4o");
    expect(st.evolutionCount).toBe(42);
    expect(st.currentVersion).toBe("0.2.81");
    expect(st.sessions).toHaveLength(1);
    expect(st.openSessions).toHaveLength(1);
  });

  it("applyInit 在 config/key 缺失时保持 configured=false（未配置降级，不崩）", () => {
    const { bridge } = setup();
    bridge.applyInit({ config_exists: false, api_key_configured: false });
    const st = bridge.store.get();
    expect(st.configured).toBe(false);
    expect(st.sessions).toHaveLength(0);
  });

  it("重连的 status 帧说的是「线连着」，不许把未配置翻成已配置（登录卡因此不能消失）", () => {
    // 宿主 2026-12-13：点登录、浏览器一弹出来，卡就没了，码与轮询一起消失。
    // 原因是这一个字段有两个写入者：applyInit 写"配好了"，status 写"连着"。
    const { emit, bridge } = setup();
    bridge.applyInit({ config_exists: false, api_key_configured: false });
    expect(bridge.store.get().configured).toBe(false);
    emit({ type: "status", data: { connected: true, model: "m1" }, sid: null });
    const st = bridge.store.get();
    expect(st.connected).toBe(true); // 连接指示牌该亮就亮
    expect(st.configured).toBe(false); // 但这台机器仍然没配好，门必须还在
  });

  it("upgrade → store.upgradeBanner；同 installed 心跳重发不重建（dedupe）", () => {
    const { emit, bridge } = setup();
    emit({ type: "upgrade", data: { current_version: "0.2.83", installed_version: "0.2.84" } });
    expect(bridge.store.get().upgradeBanner).toEqual({ current: "0.2.83", installed: "0.2.84" });
    // 心跳每 15s 重发同一版本 → 引用不变（Object.is no-op，不触发 re-render）
    const before = bridge.store.get();
    emit({ type: "upgrade", data: { current_version: "0.2.83", installed_version: "0.2.84" } });
    expect(bridge.store.get()).toBe(before);
    // 新 installed 版本 → 更新
    emit({ type: "upgrade", data: { current_version: "0.2.84", installed_version: "0.2.85" } });
    expect(bridge.store.get().upgradeBanner).toEqual({ current: "0.2.84", installed: "0.2.85" });
    // 空 installed → 忽略（dev 运行无版本数据）
    emit({ type: "upgrade", data: { current_version: "0.2.85", installed_version: "" } });
    expect(bridge.store.get().upgradeBanner).toEqual({ current: "0.2.84", installed: "0.2.85" });
  });

  // Rant 2026-11-22T13:43:13：横幅原先只有心跳一个生产者，心跳没启动时它一次都不出现
  // （实测：磁盘 0.3.73、进程 0.3.72、GUI 日志里没有 `heartbeat started`）。init 的
  // 返回也带 installed_version，于是开局这次读数就能立起同一个横幅。
  it("applyInit 也能立起升级横幅（心跳之外的第二个生产者）", () => {
    const { bridge } = setup();
    bridge.applyInit({
      config_exists: true,
      api_key_configured: true,
      current_version: "0.3.72",
      installed_version: "0.3.73",
    });
    expect(bridge.store.get().upgradeBanner).toEqual({ current: "0.3.72", installed: "0.3.73" });
  });

  it("applyInit 在版本相同 / 无读数 / 空读数时不立横幅（真值不是“没报告”，也不是“没装”）", () => {
    const { bridge } = setup();
    // 相同：没有待重启的升级
    bridge.applyInit({ config_exists: true, api_key_configured: true, current_version: "0.3.73", installed_version: "0.3.73" });
    expect(bridge.store.get().upgradeBanner).toBeNull();
    // 缺字段：更老的 main 进程不发这个字段
    bridge.applyInit({ config_exists: true, api_key_configured: true, current_version: "0.3.73" });
    expect(bridge.store.get().upgradeBanner).toBeNull();
    // 空串：没有 install 树（checkout 内存运行）
    bridge.applyInit({ config_exists: true, api_key_configured: true, current_version: "0.3.73", installed_version: "" });
    expect(bridge.store.get().upgradeBanner).toBeNull();
  });

  // Rant 2026-09-29T15:52:38.987951+08:00 后续：提问被 daemon 单方面终结（拒绝/超时），
  // 客户端必须据此关闭对话框——否则弹窗在提问早已结束后仍宣称"已答复"。
  it("approval_request → store.pendingApproval（提问承载问题与会话）", () => {
    const { emit, bridge } = setup();
    emit({ type: "approval_request", data: { request_id: "appr-1", question: "widen?" }, sid: "s1" });
    expect(bridge.store.get().pendingApproval).toEqual({
      requestId: "appr-1", question: "widen?", parts: null, sessionId: "s1",
    });
  });

  // Rant 2026-11-30T20:44:24：帧里的 `parts` 是 daemon 给的三块原料。界面据此
  // 分块显示，不去解析 `question`；帧里没有 `parts`（老 daemon、或别的提问者）
  // 时存 null，对话框照旧整段显示——不能造一个空壳块把原话顶掉。
  it("approval_request 带 parts → 原样存下三块原料", () => {
    const { emit, bridge } = setup();
    emit({
      type: "approval_request",
      data: {
        request_id: "appr-9",
        question: "widen?",
        parts: {
          subject: "npm install",
          from_tier: "read-only",
          to_tier: "workspace-write",
          from_meaning: "reads only",
          to_meaning: "writes inside the workspace",
          justification: "npm install",
        },
      },
      sid: "s1",
    });
    expect(bridge.store.get().pendingApproval?.parts).toEqual({
      subject: "npm install",
      fromTier: "read-only",
      toTier: "workspace-write",
      fromMeaning: "reads only",
      toMeaning: "writes inside the workspace",
      justification: "npm install",
    });
  });

  it("approval_request 的 parts 全空 → 当作没有，别把原话换成空白", () => {
    const { emit, bridge } = setup();
    emit({
      type: "approval_request",
      data: { request_id: "appr-10", question: "widen?", parts: {} },
      sid: "s1",
    });
    expect(bridge.store.get().pendingApproval?.parts).toBeNull();
  });

  it("approval_resolved → pendingApproval 清空（超时也算一种结局）", () => {
    const { emit, bridge } = setup();
    emit({ type: "approval_request", data: { request_id: "appr-2", question: "widen?" }, sid: "s1" });
    emit({ type: "approval_resolved", data: { request_id: "appr-2", outcome: "timed_out" }, sid: "s1" });
    expect(bridge.store.get().pendingApproval).toBeNull();
  });

  it("approval_resolved 只关掉它命名的那一问（别问的解析帧不得关本窗）", () => {
    const { emit, bridge } = setup();
    emit({ type: "approval_request", data: { request_id: "appr-3", question: "widen?" }, sid: "s1" });
    emit({ type: "approval_resolved", data: { request_id: "appr-OTHER", outcome: "refused" }, sid: "s1" });
    expect(bridge.store.get().pendingApproval?.requestId).toBe("appr-3");
    emit({ type: "approval_resolved", data: { request_id: "appr-3", outcome: "refused" }, sid: "s1" });
    expect(bridge.store.get().pendingApproval).toBeNull();
  });

  it("approval_resolved 的第三种结局（随轮取消）同样关窗——结局名不参与判定", () => {
    // The daemon announces a `cancelled` ending too, because ESC cancels the
    // handle waiting on the answer. Which word a resolution carries must not
    // decide whether the dialog closes: the two clients only need to know that
    // the question the frame names is over. A future outcome therefore cannot
    // reintroduce the stuck dialog this fix removes.
    const { emit, bridge } = setup();
    emit({ type: "approval_request", data: { request_id: "appr-4", question: "widen?" }, sid: "s1" });
    emit({ type: "approval_resolved", data: { request_id: "appr-4", outcome: "cancelled" }, sid: "s1" });
    expect(bridge.store.get().pendingApproval).toBeNull();
  });

  // Issue #1757 的要求 2，落到渲染器一侧：客户端必须能自己收尾。TUI 的自有期限
  // （`approval_question_is_still_live`）是同一规则的另一半；GUI 从前只在收到帧时
  // 关窗，于是一旦帧没到（连接断、daemon 死在提问中途、写入被打断）对话框就永远留着，
  // 而 i18n 早就写着「超时也算拒绝」。期限来自 daemon 的 `timeout_seconds`，客户端
  // 不自造数字。
  it("提问自带期限：帧没来也会到点关窗（GUI 不再无限持有）", () => {
    vi.useFakeTimers();
    try {
      const { emit, bridge } = setup();
      emit({
        type: "approval_request",
        data: { request_id: "appr-5", question: "widen?", timeout_seconds: 120 },
        sid: "s1",
      });
      expect(bridge.store.get().pendingApproval?.requestId).toBe("appr-5");
      vi.advanceTimersByTime(119_000);
      expect(bridge.store.get().pendingApproval?.requestId).toBe("appr-5");
      vi.advanceTimersByTime(1_000);
      expect(bridge.store.get().pendingApproval).toBeNull();
    } finally {
      vi.useRealTimers();
    }
  });

  it("帧先到就不留计时器：它不得在之后关掉别的一问", () => {
    vi.useFakeTimers();
    try {
      const { emit, bridge } = setup();
      emit({
        type: "approval_request",
        data: { request_id: "appr-6", question: "first?", timeout_seconds: 120 },
        sid: "s1",
      });
      emit({ type: "approval_resolved", data: { request_id: "appr-6", outcome: "approved" }, sid: "s1" });
      emit({
        type: "approval_request",
        data: { request_id: "appr-7", question: "second?", timeout_seconds: 300 },
        sid: "s1",
      });
      // 越过第一问原本的期限：它已经结束，不能顺手关掉第二问。
      vi.advanceTimersByTime(120_000);
      expect(bridge.store.get().pendingApproval?.requestId).toBe("appr-7");
      vi.advanceTimersByTime(180_000);
      expect(bridge.store.get().pendingApproval).toBeNull();
    } finally {
      vi.useRealTimers();
    }
  });

  it("daemon 没声明期限就不计时（客户端不自造数字）", () => {
    vi.useFakeTimers();
    try {
      const { emit, bridge } = setup();
      emit({ type: "approval_request", data: { request_id: "appr-8", question: "widen?" }, sid: "s1" });
      vi.advanceTimersByTime(10 * 60_000);
      expect(bridge.store.get().pendingApproval?.requestId).toBe("appr-8");
    } finally {
      vi.useRealTimers();
    }
  });

  it("host 自己答复后不留计时器（问已结束）", async () => {
    vi.useFakeTimers();
    try {
      const { emit, bridge } = setup();
      emit({
        type: "approval_request",
        data: { request_id: "appr-9", question: "widen?", timeout_seconds: 120 },
        sid: "s1",
      });
      await bridge.respondApproval(true);
      emit({
        type: "approval_request",
        data: { request_id: "appr-10", question: "next?", timeout_seconds: 300 },
        sid: "s1",
      });
      // 越过第一问原本的期限：它已被 host 答复，不能顺手关掉第二问。
      vi.advanceTimersByTime(120_000);
      expect(bridge.store.get().pendingApproval?.requestId).toBe("appr-10");
      vi.advanceTimersByTime(180_000);
      expect(bridge.store.get().pendingApproval).toBeNull();
    } finally {
      vi.useRealTimers();
    }
  });
  // ── 会话 sandbox 档位（rant 2026-09-30T09:30:16，GUI 半边）────────────────────
  // 三件事各测一边：广播进 store、快照进 store、点击只上报。第二件是广播**不会重放**
  // 的后果——打开一个早就设过档位的会话，唯一能告诉它的帧就是这份快照。

  it("sandbox_set → 该会话的档位进 store（另一个客户端设的那一份同形）", () => {
    const { emit, bridge } = setup();
    emit({ type: "sandbox_set", sid: "s1", data: { type: "sandbox_set", session_id: "s1", mode: "read-only" } });
    expect(bridge.store.get().sandboxBySid["s1"]).toBe("read-only");
  });

  it("sandbox_set 的拒绝帧（带 error、无 mode）→ 不写档位：拒绝不是一次设置", () => {
    const { emit, bridge } = setup();
    emit({ type: "sandbox_set", sid: "s1", data: { type: "sandbox_set", error: "unknown sandbox mode 'nope'" } });
    expect(bridge.store.get().sandboxBySid["s1"]).toBeUndefined();
  });

  it("resume_result 的 meta.sandbox → 会话一打开就显示已存档位", () => {
    const { emit, bridge } = setup();
    emit({
      type: "command_result",
      data: { type: "resume_result", session_id: "s1", meta: { sandbox: "danger-full-access" } },
      sid: "s1",
    } as DaemonEventFrame);
    expect(bridge.store.get().sandboxBySid["s1"]).toBe("danger-full-access");
  });

  it("resume_result 没报档位 → 不写：「daemon 没说」不是 workspace-write", () => {
    const { emit, bridge } = setup();
    emit({
      type: "command_result",
      data: { type: "resume_result", session_id: "s1", meta: { turn: { running: false, started_at: null } } },
      sid: "s1",
    } as DaemonEventFrame);
    expect(bridge.store.get().sandboxBySid["s1"]).toBeUndefined();
  });

  // ── 会话的模型（host request 2026-12-14，GUI 半边）──────────────────────────
  // 与沙箱档位同一套权威：广播进 store、快照进 store、点击只上报。多一件要测的是
  // **三个状态**——键缺席（daemon 没说）、`null`（跟随全局）、名字（自己选的）。

  it("session_model_set → 该会话的模型进 store（另一个客户端设的那一份同形）", () => {
    const { emit, bridge } = setup();
    emit({
      type: "session_model_set",
      sid: "s1",
      data: { type: "session_model_set", session_id: "s1", model: "big", inherits_global: false },
    });
    expect(bridge.store.get().modelBySid["s1"]).toBe("big");
  });

  it("session_model_set 报 inherits_global → store 里是 null，不是全局模型的名字", () => {
    // 「跟随全局」与「被设成了全局当前那个模型」是两个状态：全局一动，前者跟着动、
    // 后者不动。把 null 折成名字，芯片就会显示一个这条会话从没选过的模型。
    const { emit, bridge } = setup();
    emit({
      type: "session_model_set",
      sid: "s1",
      data: {
        type: "session_model_set", session_id: "s1", model: "",
        api_model: "global-model", inherits_global: true,
      },
    });
    expect(bridge.store.get().modelBySid["s1"]).toBeNull();
  });

  it("session_model_set 的拒绝帧（带 error）→ 不写模型：拒绝不是一次切换", () => {
    const { emit, bridge } = setup();
    emit({
      type: "session_model_set",
      sid: "s1",
      data: { type: "session_model_set", session_id: "s1", error: "requires cwd as well" },
    });
    expect(bridge.store.get().modelBySid["s1"]).toBeUndefined();
  });

  it("resume_result 的 meta.model → 会话一打开就显示已存模型", () => {
    const { emit, bridge } = setup();
    emit({
      type: "command_result",
      data: { type: "resume_result", session_id: "s1", meta: { model: "big" } },
      sid: "s1",
    } as DaemonEventFrame);
    expect(bridge.store.get().modelBySid["s1"]).toBe("big");
  });

  it("resume_result 的 meta.model 为 null → 跟随全局，写 null 而不是缺席", () => {
    const { emit, bridge } = setup();
    emit({
      type: "command_result",
      data: { type: "resume_result", session_id: "s1", meta: { model: null } },
      sid: "s1",
    } as DaemonEventFrame);
    expect(bridge.store.get().modelBySid["s1"]).toBeNull();
  });

  it("resume_result 没有 model 这个键 → 不写：旧 daemon 没说，不是「跟随全局」", () => {
    const { emit, bridge } = setup();
    emit({
      type: "command_result",
      data: { type: "resume_result", session_id: "s1", meta: { turn: { running: false, started_at: null } } },
      sid: "s1",
    } as DaemonEventFrame);
    expect(bridge.store.get().modelBySid["s1"]).toBeUndefined();
  });

  it("setSessionModel 只上报：store 不动，模型等 daemon 的 session_model_set 回来", async () => {
    const { bridge, setModel } = setup();
    await bridge.setSessionModel("s1", "big");
    expect(setModel).toHaveBeenCalledWith({ sessionId: "s1", model: "big" });
    expect(bridge.store.get().modelBySid["s1"]).toBeUndefined();
  });

  it("setSessionModel 跟随全局 = 发空模型名（不是发全局那个名字）", async () => {
    const { bridge, setModel } = setup();
    await bridge.setSessionModel("s1", "");
    expect(setModel).toHaveBeenCalledWith({ sessionId: "s1", model: "" });
  });

  it("setSessionModel 没有会话 → false：不能把一次点击落到全局模型上", async () => {
    // 没有会话时切的是 daemon 自己的模型，那是另一条通道（/model 不带会话）。
    // 走到这里来，一次点击就动了所有会话。
    const { bridge, setModel } = setup();
    expect(await bridge.setSessionModel(null, "big")).toBe(false);
    expect(setModel).not.toHaveBeenCalled();
  });

  it("listSessionModels 问的是这条会话：带上 sessionId，答出清单与当前项", async () => {
    const { bridge, listModels } = setup();
    const answer = await bridge.listSessionModels("s1");
    expect(listModels).toHaveBeenCalledWith({ sessionId: "s1" });
    expect(answer?.models.map((m) => m.name)).toEqual(["global-model", "big"]);
    expect(answer?.current).toBe("global-model");
    expect(answer?.inheritsGlobal).toBe(true);
  });

  it("listSessionModels 没有会话、或这条构建没接线 → null，不是空清单", async () => {
    const { bridge } = setup();
    expect(await bridge.listSessionModels(null)).toBeNull();
  });

  it("listSessionModels 收到旧主进程的裸数组 → 清单可用，当前项说不知道", async () => {
    // 渲染层比主进程新时不该整屏读不出来：清单照给，只是标不出哪一个是当前的。
    const { bridge, listModels } = setup();
    listModels.mockResolvedValueOnce([{ name: "a" }, { name: "b" }]);
    const answer = await bridge.listSessionModels("s1");
    expect(answer?.models.map((m) => m.name)).toEqual(["a", "b"]);
    expect(answer?.current).toBe("");
  });

  it("listSessionModels 答了一个空清单 → null：至少有一个默认模型，空就是没答上", async () => {
    const { bridge, listModels } = setup();
    listModels.mockResolvedValueOnce({ models: [], current: "", inheritsGlobal: true });
    expect(await bridge.listSessionModels("s1")).toBeNull();
  });

  it("setSandbox 只上报：store 不动，档位等 daemon 的 sandbox_set 回来", async () => {
    const { bridge, setSandbox } = setup();
    await bridge.setSandbox("s1", "read-only");
    expect(setSandbox).toHaveBeenCalledWith({ sessionId: "s1", mode: "read-only" });
    // 先改自己那份，就是「对自己正确、对别的客户端错误」的那个缺陷。
    expect(bridge.store.get().sandboxBySid["s1"]).toBeUndefined();
  });

  it("setSandbox 没有会话、或这条构建没接线 → false，不假装设上了", async () => {
    const { bridge } = setup();
    expect(await bridge.setSandbox(null, "read-only")).toBe(false);
    const noWire = createDaemonBridge({
      onEvent: vi.fn(() => vi.fn()),
      emrg: { sendMessage: vi.fn() },
      transcript: createTranscriptStore(),
    });
    expect(await noWire.setSandbox("s1", "read-only")).toBe(false);
  });

  // ── 会话额外可写根（rant 2026-10-09T09:43:39，GUI 半边）──────────────────────
  // 与档位同一套权威规则，但这条线上多一个字段：`notice`。列表与「daemon 说了什么」
  // 是两件事——一次拒绝带着**完整**的列表回来（被拒的是那个路径，不是已有的根），
  // 而一次 remove 什么都没改也可能有话要说。所以两者分开存，且分开断言。

  it("sandbox_roots 的写帧 → 列表与 ok 都进 store", () => {
    const { emit, bridge } = setup();
    emit({
      type: "sandbox_roots",
      sid: "s1",
      data: { type: "sandbox_roots", session_id: "s1", op: "add", roots: ["/tmp/scratch"], notice: null },
    });
    expect(bridge.store.get().sandboxRootsBySid["s1"]).toEqual(["/tmp/scratch"]);
    expect(bridge.store.get().sandboxRootsNoticeBySid["s1"]).toEqual({ kind: "ok", text: "", op: "add" });
  });

  it("拒绝帧（带 error）→ 列表仍要读：被拒的是那个路径，不是已有的根", () => {
    const { emit, bridge } = setup();
    emit({
      type: "sandbox_roots",
      sid: "s1",
      data: {
        type: "sandbox_roots", session_id: "s1", op: "add",
        roots: ["/tmp/kept"], error: "refusing '/': the filesystem root",
      },
    });
    expect(bridge.store.get().sandboxRootsBySid["s1"]).toEqual(["/tmp/kept"]);
    expect(bridge.store.get().sandboxRootsNoticeBySid["s1"]).toEqual({
      kind: "error", text: "refusing '/': the filesystem root", op: "add",
    });
  });

  it("notice 帧（什么都没改）→ 单独一类，不冒充成功也不冒充拒绝", () => {
    const { emit, bridge } = setup();
    emit({
      type: "sandbox_roots",
      sid: "s1",
      data: {
        type: "sandbox_roots", session_id: "s1", op: "remove", roots: [],
        notice: "'/tmp/x' was not one of this session's roots — nothing to remove",
      },
    });
    expect(bridge.store.get().sandboxRootsNoticeBySid["s1"]?.kind).toBe("notice");
  });

  it("list 帧是一句新话：它把上一次的拒绝清掉（旧话不能再主张一个已被反驳的状态）", () => {
    const { emit, bridge } = setup();
    emit({
      type: "sandbox_roots",
      sid: "s1",
      data: { type: "sandbox_roots", session_id: "s1", op: "add", roots: [], error: "nope" },
    });
    expect(bridge.store.get().sandboxRootsNoticeBySid["s1"]?.kind).toBe("error");
    emit({
      type: "sandbox_roots",
      sid: "s1",
      data: { type: "sandbox_roots", session_id: "s1", op: "list", roots: ["/tmp/a"] },
    });
    expect(bridge.store.get().sandboxRootsBySid["s1"]).toEqual(["/tmp/a"]);
    expect(bridge.store.get().sandboxRootsNoticeBySid["s1"]).toBeUndefined();
  });

  it("sandbox_roots 帧里的 grants 带着来源进 store（issue #2492）", () => {
    // 契约表（`roots`）与整张可写面（`grants`）是两个问题：前者是主人点名的那几项，
    // 后者连安装自带的默认项一起，并且每项都带 `source`。GUI 两者都要——只画 `roots`
    // 的话，默认项在 GUI 里既看不见也就无从撤回，正是 D5 删掉的那个部署常量换了名字。
    const { emit, bridge } = setup();
    emit({
      type: "sandbox_roots",
      sid: "s1",
      data: {
        type: "sandbox_roots", session_id: "s1", op: "list",
        roots: ["/tmp/named"],
        grants: [
          { kind: "directory", target: "/tmp/named", source: "session" },
          { kind: "directory", target: "/tmp/default", source: "default" },
        ],
      },
    });
    expect(bridge.store.get().sandboxGrantsBySid["s1"]).toEqual([
      { kind: "directory", target: "/tmp/named", source: "session" },
      { kind: "directory", target: "/tmp/default", source: "default" },
    ]);
    expect(bridge.store.get().sandboxRootsBySid["s1"]).toEqual(["/tmp/named"]);
  });

  it("读不懂的 grant 条目被丢掉，而不是被猜成一项授权", () => {
    // 容忍只朝一个方向：读不懂的条目消失，可写面变小。猜一个会描述出这次运行
    // 并不具备的边界。
    const { emit, bridge } = setup();
    emit({
      type: "sandbox_roots",
      sid: "s1",
      data: {
        type: "sandbox_roots", session_id: "s1", op: "list",
        grants: [{ kind: "directory", target: "/tmp/ok", source: "session" }, {}, "x", null],
      },
    });
    expect(bridge.store.get().sandboxGrantsBySid["s1"]).toEqual([
      { kind: "directory", target: "/tmp/ok", source: "session" },
    ]);
  });

  it("resume_result 的 meta.sandbox_grants → 后开的会话也能看到带来源的整张面", () => {
    const { emit, bridge } = setup();
    emit({
      type: "command_result",
      sid: "s1",
      data: {
        type: "resume_result", session_id: "s1",
        meta: {
          sandbox_roots: ["/tmp/named"],
          sandbox_grants: [{ kind: "file", target: "/tmp/named", source: "session" }],
        },
      },
    });
    expect(bridge.store.get().sandboxGrantsBySid["s1"]).toEqual([
      { kind: "file", target: "/tmp/named", source: "session" },
    ]);
  });

  it("resume_result 的 meta.sandbox_roots → 后开的会话也能看到清单（[] 是「确实没有」）", () => {
    const { emit, bridge } = setup();
    emit({
      type: "command_result",
      data: { type: "resume_result", session_id: "s1", meta: { sandbox_roots: ["/tmp/a", "/tmp/b"] } },
      sid: "s1",
    } as DaemonEventFrame);
    expect(bridge.store.get().sandboxRootsBySid["s1"]).toEqual(["/tmp/a", "/tmp/b"]);

    emit({
      type: "command_result",
      data: { type: "resume_result", session_id: "s2", meta: { sandbox_roots: [] } },
      sid: "s2",
    } as DaemonEventFrame);
    expect(bridge.store.get().sandboxRootsBySid["s2"]).toEqual([]);
  });

  it("没有会话、或没接线的构建 → 只上报；store 不动，收到帧才动", async () => {
    const { bridge, setSandboxRoots } = setup();
    expect(await bridge.setSandboxRoots("s1", "add", "/tmp/a")).toBe(true);
    expect(setSandboxRoots).toHaveBeenCalledWith({ sessionId: "s1", op: "add", path: "/tmp/a" });
    expect(bridge.store.get().sandboxRootsBySid["s1"]).toBeUndefined();

    expect(await bridge.setSandboxRoots(null, "list")).toBe(false);
    const noWire = createDaemonBridge({
      onEvent: vi.fn(() => vi.fn()),
      emrg: { sendMessage: vi.fn() },
      transcript: createTranscriptStore(),
    });
    expect(await noWire.setSandboxRoots("s1", "list")).toBe(false);
  });

  it("listInputHistory 把 daemon 的答复写进 store：按会话分开，空的文本条目被丢掉", async () => {
    const listInputHistory = vi.fn().mockResolvedValue({
      entries: ["first", "", "second"],
      hasMore: false,
    });
    const bridge = createDaemonBridge({
      onEvent: vi.fn(() => vi.fn()),
      emrg: { sendMessage: vi.fn(), listInputHistory },
      transcript: createTranscriptStore(),
    });
    expect(await bridge.listInputHistory("s1")).toBe(true);
    expect(listInputHistory).toHaveBeenCalledWith({ sessionId: "s1" });
    // 顺序就是 daemon 给的顺序（最旧在前、最新在后），因为方向键就是按这个顺序走的。
    expect(bridge.store.get().inputHistoryBySid["s1"]).toEqual(["first", "second"]);
    // 别的会话不受影响：答案按它自己的 sid 归档。
    expect(bridge.store.get().inputHistoryBySid["s2"]).toBeUndefined();
  });

  it("listInputHistory 读失败 / 没接线 / 没会话 → false，且 store 里连键都不留", async () => {
    const failing = createDaemonBridge({
      onEvent: vi.fn(() => vi.fn()),
      emrg: { sendMessage: vi.fn(), listInputHistory: vi.fn().mockRejectedValue(new Error("timeout")) },
      transcript: createTranscriptStore(),
    });
    expect(await failing.listInputHistory("s1")).toBe(false);
    // 关键：不能写一个空数组——那样"读不到"和"这个会话没输入过"在键盘上就无法区分了。
    expect(failing.store.get().inputHistoryBySid["s1"]).toBeUndefined();

    const noWire = createDaemonBridge({
      onEvent: vi.fn(() => vi.fn()),
      emrg: { sendMessage: vi.fn() },
      transcript: createTranscriptStore(),
    });
    expect(await noWire.listInputHistory("s1")).toBe(false);
    expect(await noWire.listInputHistory(null)).toBe(false);
  });

  it("notePromptSubmitted 把刚发的一条接在列表末尾，且照 daemon 的规则折叠连续重复", async () => {
    const listInputHistory = vi.fn().mockResolvedValue({ entries: ["a", "b"], hasMore: false });
    const bridge = createDaemonBridge({
      onEvent: vi.fn(() => vi.fn()),
      emrg: { sendMessage: vi.fn(), listInputHistory },
      transcript: createTranscriptStore(),
    });
    await bridge.listInputHistory("s1");
    bridge.notePromptSubmitted("s1", "c");
    expect(bridge.store.get().inputHistoryBySid["s1"]).toEqual(["a", "b", "c"]);
    // 连续同一条不再追加：daemon 的文件里也只有一条（它自己的折叠规则）。
    bridge.notePromptSubmitted("s1", "c");
    expect(bridge.store.get().inputHistoryBySid["s1"]).toEqual(["a", "b", "c"]);
    // 空白不算一次输入。
    bridge.notePromptSubmitted("s1", "   ");
    expect(bridge.store.get().inputHistoryBySid["s1"]).toEqual(["a", "b", "c"]);
    // 别的会话不受影响。
    expect(bridge.store.get().inputHistoryBySid["s2"]).toBeUndefined();
  });

  it("notePromptSubmitted 在列表还没读到时什么都不做：不凭自己发过什么编出一份历史", () => {
    const bridge = createDaemonBridge({
      onEvent: vi.fn(() => vi.fn()),
      emrg: { sendMessage: vi.fn() },
      transcript: createTranscriptStore(),
    });
    bridge.notePromptSubmitted("s1", "第一句");
    // 关键：没有键，而不是 ["第一句"]——否则"我这个客户端说过什么"就被当成了"这个
    // 会话里有什么"，而那正是 issue #2349 要消灭的两回事。
    expect(bridge.store.get().inputHistoryBySid["s1"]).toBeUndefined();
    bridge.notePromptSubmitted(null, "x");
    expect(bridge.store.get().inputHistoryBySid).toEqual({});
  });

  it("写帧在 transcript 留一行，list 不留：读是刷新，不是事件", () => {
    const { emit, transcript, bridge } = setup();
    emit({
      type: "sandbox_roots",
      sid: "s1",
      data: { type: "sandbox_roots", session_id: "s1", op: "list", roots: ["/tmp/a"] },
    });
    expect(entriesText(transcript, "s1")).toHaveLength(0);
    emit({
      type: "sandbox_roots",
      sid: "s1",
      data: { type: "sandbox_roots", session_id: "s1", op: "add", roots: ["/tmp/a", "/tmp/b"] },
    });
    expect(entriesText(transcript, "s1")).toContain("s:/tmp/b");
    // 拒绝也要说出来：另一端的失败不能只在对话框里可见。
    emit({
      type: "sandbox_roots",
      sid: "s1",
      data: { type: "sandbox_roots", session_id: "s1", op: "add", roots: ["/tmp/a"], error: "denied" },
    });
    expect(entriesText(transcript, "s1")).toContain("s:denied");
    expect(bridge.store.get().sandboxRootsBySid["s1"]).toEqual(["/tmp/a"]);
  });

});

/**
 * 时刻从帧走到行上（rant 2026-10-17T10:03:08 → issue #2340）。daemon 早就把时刻发出来了；
 * 这里守住中间这层：`done` 与 `user_message` 两个帧各自把 daemon 写的那个字符串放到对的
 * 那一行上，且只在帧真的带了它的时候（排队的信被投递时也是 `user_message`）。
 */
describe("消息时刻的三个来源", () => {
  const stampOf = (store: ReturnType<typeof createTranscriptStore>, sid: string, kind: "user" | "assistant") => {
    const e = store.getEntries(sid).find((x) => x.kind === kind) as { timestamp?: string } | undefined;
    return e?.timestamp;
  };

  it("done 帧的 timestamp 落到助手行上", () => {
    const { bridge, transcript } = setup();
    bridge.handleFrame({ type: "message_delta", data: { chunks: [{ request_id: "r1", content: "hi" }] }, sid: "s1" });
    bridge.handleFrame({ type: "done", data: { request_id: "r1", timestamp: "2026-10-17T10:28:09+08:00" }, sid: "s1" });
    expect(stampOf(transcript, "s1", "assistant")).toBe("2026-10-17T10:28:09+08:00");
  });

  it("user_message 帧按 request_id 给那一行补时刻，不碰别的行", () => {
    const { bridge, transcript } = setup();
    transcript.addUserMessage("mine", "s1", { requestId: "req-1" });
    transcript.addUserMessage("other", "s1", { requestId: "req-2" });
    bridge.handleFrame({
      type: "user_message",
      data: { request_id: "req-1", timestamp: "2026-10-17T10:27:55+08:00" },
      sid: "s1",
    });
    const rows = transcript.getEntries("s1") as Array<{ text: string; timestamp?: string }>;
    expect(rows[0].timestamp).toBe("2026-10-17T10:27:55+08:00");
    expect(rows[1].timestamp).toBeUndefined();
  });

  it("user_message 帧认不到那一行时什么也不做（另一个客户端发的消息）", () => {
    const { bridge, transcript } = setup();
    transcript.addUserMessage("mine", "s1", { requestId: "req-1" });
    bridge.handleFrame({
      type: "user_message",
      data: { request_id: "someone-else", timestamp: "2026-10-17T10:27:55+08:00" },
      sid: "s1",
    });
    expect(stampOf(transcript, "s1", "user")).toBeUndefined();
  });

  it("另一个客户端发的用户消息：帧里带正文时补成一行（宿主 2026-12-16，远程会话）", () => {
    const { bridge, transcript } = setup();
    bridge.handleFrame({
      type: "user_message",
      data: {
        request_id: "from-other-gui",
        timestamp: "2026-12-16T09:24:00+08:00",
        content: "远端抽帧的脚本拿回来",
      },
      sid: "remote|m|s1",
    });
    const rows = transcript.getEntries("remote|m|s1") as Array<{ kind: string; text: string; rid?: string; timestamp?: string }>;
    expect(rows.length).toBe(1);
    expect(rows[0].kind).toBe("user");
    expect(rows[0].text).toBe("远端抽帧的脚本拿回来");
    expect(rows[0].rid).toBe("from-other-gui");
    expect(rows[0].timestamp).toBe("2026-12-16T09:24:00+08:00");
  });

  it("帧里没带正文时仍旧什么也不做（旧版 daemon 只发时刻）", () => {
    const { bridge, transcript } = setup();
    transcript.addUserMessage("mine", "s1", { requestId: "req-1" });
    bridge.handleFrame({
      type: "user_message",
      data: { request_id: "someone-else", timestamp: "2026-10-17T10:27:55+08:00" },
      sid: "s1",
    });
    expect(transcript.getEntries("s1").length).toBe(1);
  });

  it("user_message 帧给排队的用户行补时刻（那一行从发送起就在屏幕上）", () => {
    const { bridge, transcript } = setup();
    transcript.addUserMessage("queued", "s1", { requestId: "req-9" });
    transcript.setInbox([{ request_id: "req-9", position: 1 }], "s1");
    expect((transcript.getEntries("s1")[0] as { queuedPosition?: number }).queuedPosition).toBe(1);
    bridge.handleFrame({
      type: "user_message",
      data: { request_id: "req-9", timestamp: "2026-10-17T10:31:02+08:00" },
      sid: "s1",
    });
    expect(stampOf(transcript, "s1", "user")).toBe("2026-10-17T10:31:02+08:00");
    expect((transcript.getEntries("s1")[0] as { queuedPosition?: number }).queuedPosition).toBeUndefined();
  });

  it("帧里没有 timestamp 时不写任何值（缺席就是缺席，不拿空串冒充）", () => {
    const { bridge, transcript } = setup();
    transcript.addUserMessage("mine", "s1", { requestId: "req-1" });
    bridge.handleFrame({ type: "user_message", data: { request_id: "req-1" }, sid: "s1" });
    bridge.handleFrame({ type: "message_delta", data: { chunks: [{ request_id: "r1", content: "hi" }] }, sid: "s1" });
    bridge.handleFrame({ type: "done", data: { request_id: "r1" }, sid: "s1" });
    expect(stampOf(transcript, "s1", "user")).toBeUndefined();
    expect(stampOf(transcript, "s1", "assistant")).toBeUndefined();
  });

});

describe("多会话并行：每条更新只进它自己的窗口（rant 2026-11-18T18:41:06 / issue #2985）", () => {
  // 这组用例钉的是「并行」本身。实现已经是对的（#977 起按帧携带的 sid 键控），但原先
  // 只有单帧隔离的一条用例，钉不住两条会话同时在跑：改「当前会话」最省事的两种写法
  // ——切走就只订阅当前那条、切走就把内容清掉——都能让旧用例全绿。

  it("两条会话同时流式、更新交替到达 → 各自窗口只装自己的内容，条数各自对", () => {
    const { emit, transcript } = setup();
    // A 三条、B 五条，交替到达（真实情况里帧就是交错进来的）
    for (let i = 0; i < 5; i += 1) {
      if (i < 3) {
        emit({ type: "message_delta", data: { chunks: [{ request_id: `a${i}`, content: `A-${i}` }] }, sid: "s1" });
      }
      emit({ type: "message_delta", data: { chunks: [{ request_id: `b${i}`, content: `B-${i}` }] }, sid: "s2" });
    }

    const a = entriesText(transcript, "s1").filter((x) => x.startsWith("a:"));
    const b = entriesText(transcript, "s2").filter((x) => x.startsWith("a:"));
    expect(a).toHaveLength(3);
    expect(b).toHaveLength(5);
    // 自己的都在，别人的一条都没有
    expect(a.join("|")).toContain("A-0");
    expect(a.join("|")).toContain("A-2");
    expect(a.join("|")).not.toContain("B-");
    expect(b.join("|")).toContain("B-4");
    expect(b.join("|")).not.toContain("A-");
  });

  it("切走不丢：当前会话是 s2 时，s1 的更新照常进 s1 的窗口", () => {
    const { emit, bridge, transcript } = setup();
    bridge.store.update((s) => ({ ...s, sessionId: "s2" }));
    emit({ type: "message_delta", data: { chunks: [{ request_id: "a1", content: "离开期间的一段" }] }, sid: "s1" });
    expect(entriesText(transcript, "s1").join("|")).toContain("离开期间的一段");
    // 而它没有因为「不是当前会话」被塞进当前那条
    expect(entriesText(transcript, "s2")).toEqual([]);
  });

  it("切走再切回：条数正确、最后一条文本正确、不是空的", () => {
    const { emit, bridge, transcript } = setup();
    bridge.store.update((s) => ({ ...s, sessionId: "s1" }));
    emit({ type: "message_delta", data: { chunks: [{ request_id: "a1", content: "第一条" }] }, sid: "s1" });

    // 切到 s2，s1 在后台又长了两条
    bridge.store.update((s) => ({ ...s, sessionId: "s2" }));
    emit({ type: "message_delta", data: { chunks: [{ request_id: "a2", content: "第二条" }] }, sid: "s1" });
    emit({ type: "message_delta", data: { chunks: [{ request_id: "a3", content: "第三条" }] }, sid: "s1" });

    // 切回 s1
    bridge.store.update((s) => ({ ...s, sessionId: "s1" }));
    const back = entriesText(transcript, "s1").filter((x) => x.startsWith("a:"));
    expect(back).toHaveLength(3);
    expect(back[back.length - 1]).toBe("a:第三条");
  });

  it("忙与回合状态按会话各存一份：切走不丢，done 只收敛它自己那条", () => {
    const { emit, bridge } = setup();
    bridge.store.update((s) => ({ ...s, busyBySid: { s1: true, s2: true }, sessionId: "s2" }));
    emit({ type: "done", data: { request_id: "a1" }, sid: "s1" });
    expect(bridge.store.get().busyBySid.s1).toBe(false);
    // 另一条还在跑：它的忙不能跟着被收敛
    expect(bridge.store.get().busyBySid.s2).toBe(true);
  });

  it("帧按自己携带的 sid 落地，与当前会话是哪条无关（变异：一律落到当前会话即红）", () => {
    const { emit, bridge, transcript } = setup();
    bridge.store.update((s) => ({ ...s, sessionId: "s1" }));
    emit({ type: "message_delta", data: { chunks: [{ request_id: "z1", content: "属于 s2 的" }] }, sid: "s2" });
    expect(entriesText(transcript, "s1")).toEqual([]);
    expect(entriesText(transcript, "s2").join("|")).toContain("属于 s2 的");
  });

  it("关闭会话只清掉它自己的窗口，别的一条不动", () => {
    const { emit, transcript } = setup();
    emit({ type: "message_delta", data: { chunks: [{ request_id: "a1", content: "s1 的" }] }, sid: "s1" });
    emit({ type: "message_delta", data: { chunks: [{ request_id: "b1", content: "s2 的" }] }, sid: "s2" });
    transcript.clear("s1");
    expect(entriesText(transcript, "s1")).toEqual([]);
    expect(entriesText(transcript, "s2").join("|")).toContain("s2 的");
  });
});

/**
 * 远程会话的实时图片（宿主 2026-12-26）。
 *
 * 宿主的原话：要显示远程图片，当然包含历史和实时，只改历史就是理解偏差（记过一次）。
 * 历史那半边由 main 的 `emrg:listHistory` 过 `remoteImages.localize`；实时这半边
 * （`message_delta` → `done`）不经过它，正文里 `![…](/abs/path.png)` 于是只剩 alt 文字。
 * 下面钉住：收尾后把路径递给 main、把回来的映射换进正文、本地会话一个字不动。
 */
describe("远程会话实时图片", () => {
  const REMOTE = "remote|m_1|s1";

  it("done 之后：正文里的绝对路径交给 main，回来的映射换进正文（多段同 rid 都算）", async () => {
    const { emit, transcript, localizeImages } = setup();
    const remotePath = "/Users/x/.emrg/sessions/s1/tmp/wishadmin/pc-top.jpg";
    emit({
      type: "message_delta",
      data: { chunks: [{ request_id: "r1", content: "看这里\n![PC 顶部](" + remotePath + ")\n" }] },
      sid: REMOTE,
    });
    localizeImages.mockResolvedValue({ [remotePath]: "/cache/2bf30dd9d4aecb61.jpg" });
    emit({ type: "done", data: { request_id: "r1" }, sid: REMOTE });

    await vi.waitFor(() => {
      expect(localizeImages).toHaveBeenCalledWith({ sessionId: REMOTE, paths: [remotePath] });
      const rows = transcript.getEntries(REMOTE) as Array<{ kind: string; segments?: Array<{ text: string }> }>;
      expect(rows[0].segments?.map((s) => s.text).join("")).toBe(
        "看这里\n![PC 顶部](/cache/2bf30dd9d4aecb61.jpg)\n",
      );
    });
  });

  it("本地会话：不调用 localizeImages（路径就在本机，不必取）", async () => {
    const { emit, transcript, localizeImages } = setup();
    emit({
      type: "message_delta",
      data: { chunks: [{ request_id: "r1", content: "![本地](/tmp/a.png)" }] },
      sid: "s1",
    });
    emit({ type: "done", data: { request_id: "r1" }, sid: "s1" });
    await Promise.resolve();
    expect(localizeImages).not.toHaveBeenCalled();
    expect(entriesText(transcript, "s1")).toContain("a:![本地](/tmp/a.png)");
  });

  it("取不回来（映射是空的）时正文原样——破图胜过把正文改没", async () => {
    const { emit, transcript, localizeImages } = setup();
    localizeImages.mockResolvedValue({});
    const content = "![取不回](/remote/tmp/gone.png)";
    emit({ type: "message_delta", data: { chunks: [{ request_id: "r1", content }] }, sid: REMOTE });
    emit({ type: "done", data: { request_id: "r1" }, sid: REMOTE });
    await vi.waitFor(() => expect(localizeImages).toHaveBeenCalled());
    expect(entriesText(transcript, REMOTE)).toContain("a:" + content);
  });

  it("正文里没有图：不调用 localizeImages（不为一条纯文字答复多花一次 IPC）", async () => {
    const { emit, localizeImages } = setup();
    emit({ type: "message_delta", data: { chunks: [{ request_id: "r1", content: "纯文字" }] }, sid: REMOTE });
    emit({ type: "done", data: { request_id: "r1" }, sid: REMOTE });
    await Promise.resolve();
    expect(localizeImages).not.toHaveBeenCalled();
  });

  it("cancelled 帧不带 request_id：扫该会话的助手条目，把它们的远程图取回来", async () => {
    const { emit, transcript, localizeImages } = setup();
    emit({
      type: "message_delta",
      data: { chunks: [{ request_id: "r1", content: "![半截](/remote/tmp/half.png)" }] },
      sid: REMOTE,
    });
    localizeImages.mockResolvedValue({ "/remote/tmp/half.png": "/cache/half.png" });
    emit({ type: "cancelled", data: {}, sid: REMOTE });
    await vi.waitFor(() => {
      expect(entriesText(transcript, REMOTE)).toContain("a:![半截](/cache/half.png)");
    });
  });

  it("另一个 GUI 发到远程会话的消息：images[].path 换成本机副本", async () => {
    const { emit, transcript, localizeImages } = setup();
    localizeImages.mockResolvedValue({ "C:\\Users\\x\\images\\shot.png": "/cache/shot.png" });
    emit({
      type: "user_message",
      data: {
        request_id: "req-9",
        timestamp: "2026-12-26T18:40:00+08:00",
        content: "看这张 [📷 shot]",
        images: [{ path: "C:\\Users\\x\\images\\shot.png", label: "shot", position: 5 }],
      },
      sid: REMOTE,
    });
    await vi.waitFor(() => {
      const row = transcript.getEntries(REMOTE)[0] as { kind: string; images?: Array<{ path: string }> };
      expect(row.kind).toBe("user");
      expect(row.images?.[0].path).toBe("/cache/shot.png");
    });
  });

  it("旧构建没有 localizeImages 通道：正文原样，不抛错", async () => {
    const transcript = createTranscriptStore({ t: (k: string) => k });
    let cb: ((evt: DaemonEventFrame) => void) | null = null;
    const bridge = createDaemonBridge({
      onEvent: (h) => {
        cb = h;
        return () => {};
      },
      emrg: { sendMessage: vi.fn() },
      transcript,
      t: (k: string) => k,
    });
    cb!({ type: "message_delta", data: { chunks: [{ request_id: "r1", content: "![a](/remote/a.png)" }] }, sid: REMOTE });
    cb!({ type: "done", data: { request_id: "r1" }, sid: REMOTE });
    await Promise.resolve();
    expect(entriesText(transcript, REMOTE)).toContain("a:![a](/remote/a.png)");
    bridge.dispose();
  });
});
