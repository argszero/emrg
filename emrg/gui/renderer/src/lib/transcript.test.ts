import { describe, expect, it } from "vitest";
import {
  createTranscriptStore,
  formatToolArguments,
  type AssistantEntry,
  type ToolGroup,
  type TranscriptEntry,
  type ToolRow,
} from "./transcript";

/**
 * transcript.test.ts — 聊天区纯状态机测试（Batch 2）。
 * 镜像旧 emrg/gui/test/tool-group.test.js 的断言（工具合并组/文本穿插不合并），
 * 并覆盖 chat.js 的流式 delta / done / 会话隔离 / 清除逻辑。
 */
const identity = (k: string): string => k;

function store(opts?: { t?: (k: string) => string }) {
  return createTranscriptStore({ t: opts?.t ?? identity });
}

function assistantOf(entries: TranscriptEntry[], rid: string): AssistantEntry | undefined {
  const e = entries.find((x) => x.kind === "assistant" && x.rid === rid);
  return e?.kind === "assistant" ? e : undefined;
}

function groupOf(entries: TranscriptEntry[]): ToolGroup | undefined {
  const e = entries.find((x) => x.kind === "tool-group");
  return e?.kind === "tool-group" ? e.group : undefined;
}

function rowByCallId(entries: TranscriptEntry[], callId: string): ToolRow | undefined {
  for (const e of entries) {
    if (e.kind === "tool-row" && e.row.callId === callId) return e.row;
    if (e.kind === "tool-group") {
      const r = e.group.rows.find((x) => x.callId === callId);
      if (r) return r;
    }
  }
  return undefined;
}

describe("工具合并组（rant 21:28:49，镜像 tool-group.test.js）", () => {
  it("连续工具（无文本穿插）合并为 1 组 + 摘要 + 收起/展开", () => {
    const s = store();
    // 工具 1 完成
    s.handleToolStart({ tool_call_id: "t1", tool_name: "bash", request_id: "r1" }, "s1");
    s.handleToolEnd({ tool_call_id: "t1", tool_name: "bash", elapsed: 0.4, content: "" }, "s1");
    // 工具 2 完成
    s.handleToolStart({ tool_call_id: "t2", tool_name: "read", request_id: "r1" }, "s1");
    s.handleToolEnd({ tool_call_id: "t2", tool_name: "read", elapsed: 1.2, content: "" }, "s1");
    // 工具 3 完成
    s.handleToolStart({ tool_call_id: "t3", tool_name: "edit", request_id: "r1" }, "s1");
    s.handleToolEnd({ tool_call_id: "t3", tool_name: "edit", elapsed: 0.3, content: "" }, "s1");

    const entries = s.getEntries("s1");
    const groups = entries.filter((e) => e.kind === "tool-group");
    expect(groups).toHaveLength(1); // 应合并为 1 个组
    expect(entries.filter((e) => e.kind === "tool-row")).toHaveLength(0); // 无独立行
    const group = groupOf(entries)!;
    expect(group.rows).toHaveLength(3); // 组内 3 行
    // #2980：新组默认**收起**。宿主先看到「3 次调用、1.9s、最后一条是什么」，要细节再点开。
    // 此后这个状态仍然只在点击时改变（rant 2026-10-17T19:23:08）：工具的开始与结束都不动它。
    expect(group.collapsed).toBe(true);
    // 摘要：3 个工具执行 1.9s（0.4+1.2+0.3）——在位的更新，不是重新排版
    expect(group.summary?.count).toBe(3);
    expect(group.summary?.totalElapsed.toFixed(1)).toBe("1.9");
    expect(group.summary?.timed).toBe(true);
    expect(group.barHidden).toBe(false);

    // 点击 bar → 展开（唯一会改变状态的入口）
    const gi = entries.indexOf(groups[0]!);
    s.toggleGroup("s1", gi);
    expect(group.collapsed).toBe(false);
    // 展开后再来新工具并完成 → 仍然展开（不因为 tool_end 就收起）
    s.handleToolStart({ tool_call_id: "t4", tool_name: "bash", request_id: "r1" }, "s1");
    expect(group.collapsed, "tool_start must not collapse an expanded group").toBe(false);
    s.handleToolEnd({ tool_call_id: "t4", tool_name: "bash", elapsed: 0.5, content: "" }, "s1");
    expect(group.rows).toHaveLength(4); // 新工具应并入组
    expect(group.collapsed, "tool_end must not change the state either").toBe(false);
    expect(group.summary?.count).toBe(4); // 计数照旧在位更新

    // 再点一次 → 收起，且保持收起
    s.toggleGroup("s1", gi);
    expect(group.collapsed).toBe(true);
    s.handleToolStart({ tool_call_id: "t5", tool_name: "bash", request_id: "r1" }, "s1");
    s.handleToolEnd({ tool_call_id: "t5", tool_name: "bash", elapsed: 0.1, content: "" }, "s1");
    expect(group.collapsed).toBe(true);
  });

  it("同批并行的工具（几个 tool_start 都还在跑）也合并成一组", () => {
    // batch_num 让同批的调用几乎同时开始：前一个 tool_start 还没等到自己的 tool_end，
    // 后一个就来了。分组若要求「最后一行已结束」，并行的一批各自成独立行、组永远不成立
    // ——宿主 2026-12-15 的 v0.3.119 截图就是这样：一长串平铺的行，没有折叠条。
    const s = store();
    s.handleToolStart({ tool_call_id: "p1", tool_name: "bash", request_id: "r1" }, "s1");
    s.handleToolStart({ tool_call_id: "p2", tool_name: "read", request_id: "r1" }, "s1");
    s.handleToolStart({ tool_call_id: "p3", tool_name: "grep", request_id: "r1" }, "s1");

    const entries = s.getEntries("s1");
    expect(entries.filter((e) => e.kind === "tool-row")).toHaveLength(0);
    const group = groupOf(entries)!;
    expect(group.rows.map((r) => r.callId)).toEqual(["p1", "p2", "p3"]);
    expect(group.rows.every((r) => r.status === "running")).toBe(true);
    expect(group.barHidden).toBe(false);
    expect(group.summary?.count).toBe(3);
    // 结束落在各组内自己的行上
    s.handleToolEnd({ tool_call_id: "p2", tool_name: "read", elapsed: 0.4, content: "" }, "s1");
    expect(group.rows[1]!.status).toBe("done");
    expect(group.rows[0]!.status).toBe("running");
  });

  it("五个连续工具：每个边界都不改变展开状态（rant 2026-10-17T19:23:08 的验收）", () => {
    // 记录「可见行数 + bar」这个高度代理在每一个 tool_start / tool_end 上的取值：
    // 它必须单调不减，即块永远不会在边界处缩回去。step 为单位，故用数组比对。
    const s = store();
    const heights: number[] = [];
    const sample = () => {
      const g = groupOf(s.getEntries("s1"));
      if (!g) return 0;
      return (g.barHidden ? 0 : 1) + (g.collapsed ? 0 : g.rows.length);
    };
    for (let i = 1; i <= 5; i++) {
      s.handleToolStart({ tool_call_id: `c${i}`, tool_name: "bash", request_id: "r1" }, "s1");
      heights.push(sample());
      s.handleToolEnd({ tool_call_id: `c${i}`, tool_name: "bash", elapsed: 0.2, content: "" }, "s1");
      heights.push(sample());
    }
    for (let i = 1; i < heights.length; i++) {
      expect(heights[i], `height shrank at step ${i}: ${heights.join(",")}`).toBeGreaterThanOrEqual(heights[i - 1]!);
    }
    // #2980：默认收起 ⇒ 十次边界里高度代理从头到尾都是 1（只有 bar，5 行不占高）。
    expect(heights[heights.length - 1]).toBe(1);

    // 宿主点开之后才是 5 行 + bar，而且此后每个边界都不再改变它——这两个数一起才说明
    // 「默认收起」不是把行藏起来不数，而是宿主没点就不占屏。
    s.toggleGroup("s1", 0);
    expect(sample()).toBe(6);
    s.handleToolStart({ tool_call_id: "c6", tool_name: "bash", request_id: "r1" }, "s1");
    s.handleToolEnd({ tool_call_id: "c6", tool_name: "bash", elapsed: 0.2, content: "" }, "s1");
    expect(sample()).toBe(7);
  });

  it("文本穿插不合并：工具前有文本 → 独立行", () => {
    const s = store();
    // 先来一个工具并完成
    s.handleToolStart({ tool_call_id: "t1", tool_name: "bash", request_id: "r1" }, "s1");
    s.handleToolEnd({ tool_call_id: "t1", tool_name: "bash", elapsed: 0.2, content: "" }, "s1");
    // 文本 delta（穿插）——旧测试传 text 字段，chat.js 只读 content，故不产生文本
    s.handleDelta([{ request_id: "r1", content: "" }], "s1");
    // 再来工具 → 因上一节点是助手文本，独立行
    s.handleToolStart({ tool_call_id: "t2", tool_name: "read", request_id: "r2" }, "s1");

    const entries = s.getEntries("s1");
    expect(entries.filter((e) => e.kind === "tool-group")).toHaveLength(0);
    expect(entries.filter((e) => e.kind === "tool-row")).toHaveLength(2);
  });

  it("工具→文本顺序正确（rant 2026-08-28T22:40:33）：不预建空助手条目，文本排在工具之后", () => {
    const s = store();
    // 同一轮：多个工具先到，最后才来流式文本
    s.handleToolStart({ tool_call_id: "t1", tool_name: "bash", request_id: "r1" }, "s1");
    s.handleToolEnd({ tool_call_id: "t1", tool_name: "bash", elapsed: 0.4, content: "" }, "s1");
    s.handleToolStart({ tool_call_id: "t2", tool_name: "read", request_id: "r1" }, "s1");
    s.handleToolEnd({ tool_call_id: "t2", tool_name: "read", elapsed: 1.2, content: "" }, "s1");
    s.handleToolStart({ tool_call_id: "t3", tool_name: "edit", request_id: "r1" }, "s1");
    s.handleToolEnd({ tool_call_id: "t3", tool_name: "edit", elapsed: 0.3, content: "" }, "s1");
    s.handleDelta([{ request_id: "r1", content: "汇总" }], "s1");

    const entries = s.getEntries("s1");
    // 最后一个条目是文本（assistant），工具（tool-group）在它之前 → 「工具1→工具2→…→文本」
    expect(entries[entries.length - 1].kind).toBe("assistant");
    expect(entries[entries.length - 1]).toMatchObject({ kind: "assistant", rid: "r1" });
    expect(entries.filter((e) => e.kind === "tool-group")).toHaveLength(1);
    // 首个非空文本段在工具组之后
    const asIdx = entries.findIndex((e) => e.kind === "assistant" && e.rid === "r1");
    const grpIdx = entries.findIndex((e) => e.kind === "tool-group");
    expect(asIdx).toBeGreaterThan(grpIdx);
  });
});

describe("一个 tool_call_id 只占一行（rant 2026-11-30T16:45:44 → #3273）", () => {
  const toolEntries = (entries: TranscriptEntry[]) =>
    entries.filter((e) => e.kind === "tool-row" || e.kind === "tool-group");
  /** 数**行**，不是数条目：一个合并组是一个条目、里面装好几行。 */
  const rowsFor = (entries: TranscriptEntry[], callId: string) =>
    entries.flatMap((e) => {
      if (e.kind === "tool-row") return e.row.callId === callId ? [e.row] : [];
      if (e.kind === "tool-group") return e.group.rows.filter((r) => r.callId === callId);
      return [];
    });

  it("实时先到、回放又来同一个 id：只留一行，end 落在它身上", () => {
    const s = store();
    s.handleToolStart({ tool_call_id: "t1", tool_name: "bash", request_id: "r1" }, "s1");
    // 切进一个还在跑的会话：historyReplay 把最后一页再 start 一遍
    s.handleToolStart({ tool_call_id: "t1", tool_name: "bash", request_id: "r1" }, "s1");
    expect(toolEntries(s.getEntries("s1"))).toHaveLength(1);
    expect(rowsFor(s.getEntries("s1"), "t1")).toHaveLength(1);
    s.handleToolEnd({ tool_call_id: "t1", tool_name: "bash", elapsed: 0.4, content: "" }, "s1");
    const row = rowByCallId(s.getEntries("s1"), "t1")!;
    expect(row.status).toBe("done");
    expect(row.elapsed).toBe(0.4);
  });

  it("回放先到、实时补上缺的字段：就地补缺，不新建行", () => {
    const s = store();
    // 回放那一路不带 intent；实时那一路带
    s.handleToolStart({ tool_call_id: "t2", tool_name: "bash", request_id: "r1" }, "s1");
    s.handleToolStart(
      { tool_call_id: "t2", tool_name: "bash", request_id: "r1", intent: "列目录" },
      "s1",
    );
    expect(toolEntries(s.getEntries("s1"))).toHaveLength(1);
    expect(rowsFor(s.getEntries("s1"), "t2")).toHaveLength(1);
    expect(rowByCallId(s.getEntries("s1"), "t2")!.intent).toBe("列目录");
  });

  it("在合并组里的行被同一 id 再 start：组内不添第二行", () => {
    const s = store();
    s.handleToolStart({ tool_call_id: "t1", tool_name: "bash", request_id: "r1" }, "s1");
    s.handleToolEnd({ tool_call_id: "t1", tool_name: "bash", elapsed: 0.4, content: "" }, "s1");
    s.handleToolStart({ tool_call_id: "t2", tool_name: "read", request_id: "r1" }, "s1");
    s.handleToolStart({ tool_call_id: "t2", tool_name: "read", request_id: "r1" }, "s1");
    const group = groupOf(s.getEntries("s1"))!;
    expect(group.rows).toHaveLength(2);
    expect(group.rows.filter((r) => r.callId === "t2")).toHaveLength(1);
    s.handleToolEnd({ tool_call_id: "t2", tool_name: "read", elapsed: 0.2, content: "" }, "s1");
    expect(group.rows[1]!.status).toBe("done");
    expect(group.summary?.count).toBe(2);
  });

  it("已经结束的行被回放再 start：不翻回 running", () => {
    const s = store();
    s.handleToolStart({ tool_call_id: "t3", tool_name: "edit", request_id: "r1" }, "s1");
    s.handleToolEnd({ tool_call_id: "t3", tool_name: "edit", elapsed: 0.3, content: "" }, "s1");
    s.handleToolStart({ tool_call_id: "t3", tool_name: "edit", request_id: "r1" }, "s1");
    expect(rowsFor(s.getEntries("s1"), "t3")).toHaveLength(1);
    expect(toolEntries(s.getEntries("s1"))).toHaveLength(1);
    expect(rowByCallId(s.getEntries("s1"), "t3")!.status).toBe("done");
    expect(rowByCallId(s.getEntries("s1"), "t3")!.elapsed).toBe(0.3);
  });
});

describe("流式 delta", () => {
  it("按 rid 累加文本到当前文本段，typing=true", () => {
    const s = store();
    s.handleDelta([{ request_id: "r1", content: "Hel" }, { request_id: "r1", content: "lo" }], "s1");
    const e = assistantOf(s.getEntries("s1"), "r1");
    expect(e).toBeDefined();
    expect(e!.segments).toHaveLength(1);
    expect(e!.segments[0].text).toBe("Hello");
    expect(e!.segments[0].typing).toBe(true);
    // 条目不带「谁的消息」字段（rant 2026-09-29T15:52:49 要求 3）：形状就是这四个键。
    // 这条断言是可判的守卫——把 isOwn 之类的所有权字段加回来即红。
    // `id` 是条目的稳定标识（渲染层的 key 与订阅键），不是所有权字段：它只说"是哪一条"，
    // 不说"是谁的"。
    expect(Object.keys(e!).sort()).toEqual(["id", "kind", "rid", "segments"]);
  });

  it("上一文本段被工具封存后，新 delta 开新 AssistantEntry（rant 2026-08-31T12:30:33）", () => {
    const s = store();
    s.handleDelta([{ request_id: "r1", content: "思考中…" }], "s1");
    s.handleToolStart({ tool_call_id: "t1", tool_name: "bash", request_id: "r1" }, "s1");
    s.handleDelta([{ request_id: "r1", content: "继续输出" }], "s1");
    const entries = s.getEntries("s1");
    const assistants = entries.filter((x): x is AssistantEntry => x.kind === "assistant" && x.rid === "r1");
    // 工具后文本必须开新 entry（排在工具行之后），不能回挂到工具上方的旧 entry
    expect(assistants).toHaveLength(2);
    expect(assistants[0].segments).toHaveLength(1);
    expect(assistants[0].segments[0].text).toBe("思考中…");
    expect(assistants[0].segments[0].sealed).toBe(true);
    expect(assistants[0].segments[0].typing).toBe(false); // 封存时移除 typing（rant 21:09）
    expect(assistants[1].segments[0].text).toBe("继续输出");
    expect(assistants[1].segments[0].sealed).toBe(false);
    // 渲染顺序：文本1 → 工具行 → 文本2（与 TUI 到达顺序对齐）
    expect(entries.map((x) => x.kind)).toEqual(["assistant", "tool-row", "assistant"]);
  });

  it("多工具交错：文本→工具A→文本→工具B→文本 生成 A1→T_A→A2→T_B→A3（rant 2026-08-31T12:30:33）", () => {
    const s = store();
    s.handleDelta([{ request_id: "r1", content: "A1" }], "s1");
    s.handleToolStart({ tool_call_id: "ta", tool_name: "bash", request_id: "r1" }, "s1");
    s.handleDelta([{ request_id: "r1", content: "A2" }], "s1");
    s.handleToolStart({ tool_call_id: "tb", tool_name: "read", request_id: "r1" }, "s1");
    s.handleDelta([{ request_id: "r1", content: "A3" }], "s1");
    const kinds = s.getEntries("s1").map((x) => x.kind);
    expect(kinds).toEqual(["assistant", "tool-row", "assistant", "tool-row", "assistant"]);
    const as = s.getEntries("s1").filter((x): x is AssistantEntry => x.kind === "assistant");
    expect(as.map((a) => a.segments.map((seg) => seg.text).join(""))).toEqual(["A1", "A2", "A3"]);
    // 工具交错后同 rid 文本各自独立 entry，groupIndex 指向最新 entry → done 只停最新 typing
    s.handleDone({ request_id: "r1" }, "s1");
    expect(as[2].segments[0].typing).toBe(false);
  });

  it("done 之后到达的残留 delta 被丢弃（rant 14:11）", () => {
    const s = store();
    s.handleDelta([{ request_id: "r1", content: "done" }], "s1");
    s.handleDone({ request_id: "r1" }, "s1");
    s.handleDelta([{ request_id: "r1", content: "late" }], "s1");
    const e = assistantOf(s.getEntries("s1"), "r1");
    expect(e!.segments[0].text).toBe("done");
  });
});

describe("done 收尾", () => {
  it("done 停止 typing 且保留条目（渲染层负责 markdown）", () => {
    const s = store();
    s.handleDelta([{ request_id: "r1", content: "text" }], "s1");
    s.handleDone({ request_id: "r1" }, "s1");
    const e = assistantOf(s.getEntries("s1"), "r1");
    expect(e).toBeDefined();
    expect(e!.segments[0].typing).toBe(false);
    // done 后 groupIndex 移除：同 rid 再 tool_start 不建助手条目（rant 2026-08-28T22:40:33），
    // 助手条目只在真正的文本（delta）到达时才由 handleDelta 新建；且该 rid 已 done，
    // 后续迟到 delta 被 doneRids 丢弃（rant 14:11），故助手条目数保持 1。
    s.handleToolStart({ tool_call_id: "t1", tool_name: "bash", request_id: "r1" }, "s1");
    expect(s.getEntries("s1").filter((x) => x.kind === "assistant")).toHaveLength(1);
    s.handleDelta([{ request_id: "r1", content: "new text" }], "s1");
    expect(s.getEntries("s1").filter((x) => x.kind === "assistant")).toHaveLength(1);
  });

  it("maxRounds 截断 → 系统提示", () => {
    const s = store();
    s.handleDone({ request_id: "r1", content: "exceeded max tool rounds" }, "s1");
    expect(s.getEntries("s1").some((e) => e.kind === "system" && e.text === "chat.maxRoundsHint")).toBe(true);
    // 不匹配 → 无提示
    const s2 = store();
    s2.handleDone({ request_id: "r1", content: "normal reply" }, "s1");
    expect(s2.getEntries("s1").filter((e) => e.kind === "system")).toHaveLength(0);
  });
});

describe("会话级状态隔离（P3）", () => {
  it("每 sid 独立桶；sid=null 为旧版单会话桶", () => {
    const s = store();
    s.handleDelta([{ request_id: "r1", content: "a" }], "s1");
    s.handleDelta([{ request_id: "r1", content: "b" }], "s2");
    s.handleDelta([{ request_id: "r1", content: "c" }]); // 无 sid → null 桶
    expect(assistantOf(s.getEntries("s1"), "r1")!.segments[0].text).toBe("a");
    expect(assistantOf(s.getEntries("s2"), "r1")!.segments[0].text).toBe("b");
    expect(assistantOf(s.getEntries(), "r1")!.segments[0].text).toBe("c");
    expect(s.getEntries("s1")).toHaveLength(1);
    expect(s.getEntries("s2")).toHaveLength(1);
    expect(s.getEntries()).toHaveLength(1);
  });

  it("unregisterSession 释放会话桶", () => {
    const s = store();
    s.handleDelta([{ request_id: "r1", content: "x" }], "s1");
    s.unregisterSession("s1");
    expect(s.getEntries("s1")).toHaveLength(0);
    // 再次使用自动重建（chat.js st() 惰性建桶）
    s.handleDelta([{ request_id: "r1", content: "y" }], "s1");
    expect(assistantOf(s.getEntries("s1"), "r1")!.segments[0].text).toBe("y");
  });
});

describe("clear / clearTyping / 行交互", () => {
  it("clear 重置条目、索引与加载条", () => {
    const s = store();
    s.handleToolStart({ tool_call_id: "t1", tool_name: "bash", request_id: "r1" }, "s1");
    s.handleDelta([{ request_id: "r1", content: "hi" }], "s1");
    s.setLoadBar("加载历史中…", "s1");
    s.clear("s1");
    expect(s.getEntries("s1")).toHaveLength(0);
    expect(s.getLoadBar("s1")).toBeNull();
  });

  it("clearTyping 停止所有助手段 typing", () => {
    const s = store();
    s.handleDelta([{ request_id: "r1", content: "a" }], "s1");
    s.handleDelta([{ request_id: "r2", content: "b" }], "s1");
    s.clearTyping("s1");
    for (const e of s.getEntries("s1")) {
      if (e.kind === "assistant") for (const seg of e.segments) expect(seg.typing).toBe(false);
    }
  });

  it("toggleRowOutput 切换行输出可见性", () => {
    const s = store();
    s.handleToolStart({ tool_call_id: "t1", tool_name: "bash", request_id: "r1" }, "s1");
    s.handleToolEnd({ tool_call_id: "t1", tool_name: "bash", elapsed: 0.1, content: "out" }, "s1");
    expect(rowByCallId(s.getEntries("s1"), "t1")!.outputExpanded).toBe(false);
    s.toggleRowOutput("s1", "t1");
    expect(rowByCallId(s.getEntries("s1"), "t1")!.outputExpanded).toBe(true);
  });

  it("失败的工具行同样记录耗时（它也真的花了这些秒，宿主 2026-12-07）", () => {
    const s = store();
    s.handleToolStart({ tool_call_id: "t1", tool_name: "bash", request_id: "r1" }, "s1");
    s.handleToolEnd({ tool_call_id: "t1", tool_name: "bash", elapsed: 9.9, content: "", error: "boom" }, "s1");
    const row = rowByCallId(s.getEntries("s1"), "t1")!;
    expect(row.status).toBe("failed");
    expect(row.elapsed).toBe(9.9);
  });

  it("订阅机制：变更通知 + 版本号递增", () => {
    const s = store();
    let calls = 0;
    const unsub = s.subscribe(() => calls++);
    s.addSystemMessage("x", "s1");
    expect(calls).toBe(1);
    expect(s.getVersion()).toBe(1);
    unsub();
    s.addSystemMessage("y", "s1");
    expect(calls).toBe(1);
  });
});

describe("Composer 草稿与主版本解耦（#1100 次要项：击键不重渲染聊天区）", () => {
  it("setComposerDraft 不 bump 主版本 / 不通知主订阅者；草稿通道独立递增", () => {
    const s = store();
    let calls = 0;
    let draftCalls = 0;
    const unsub = s.subscribe(() => calls++);
    const unsubDraft = s.subscribeDraft(() => draftCalls++);
    s.setComposerDraft("hi", "s1");
    expect(calls).toBe(0); // 主通道静默 —— TranscriptView 不因打字重渲染
    expect(s.getVersion()).toBe(0); // 主版本未动
    expect(draftCalls).toBe(1);
    expect(s.getDraftVersion()).toBe(1);
    expect(s.getComposerDraft("s1")).toBe("hi"); // 读写语义不变
    unsub();
    unsubDraft();
    s.setComposerDraft("again", "s1");
    expect(calls).toBe(0);
    expect(draftCalls).toBe(1); // 退订后草稿通道也不再通知
  });

  it("主通道变更不 bump draftVersion（两通道互不干扰）", () => {
    const s = store();
    s.addSystemMessage("x", "s1");
    expect(s.getVersion()).toBe(1);
    expect(s.getDraftVersion()).toBe(0);
    s.setComposerDraft("d", "s1");
    expect(s.getVersion()).toBe(1);
    expect(s.getDraftVersion()).toBe(1);
  });
});

/**
 * rant 2026-09-30T09:17:54 → #1787（Part 2/2）：工具入参此前在 handleToolStart 被丢掉，
 * 于是 GUI 的展开详情里没有「输入」可看。这两组测试钉住「存下来」与「能渲染」两件事，
 * 两者缺一，视图那一段就只能是空的。
 */
describe("工具入参：卡片持有 + 可读呈现（#1787）", () => {
  it("handleToolStart 把 arguments 存到行上（不再丢弃）", () => {
    const s = store();
    s.handleToolStart(
      {
        tool_call_id: "t1",
        tool_name: "bash",
        request_id: "r1",
        intent: "check config",
        arguments: { command: "ls -la", intent: "check config" },
      },
      "s1",
    );
    const entry = (s.getEntries("s1") as TranscriptEntry[])[0];
    expect(entry.kind).toBe("tool-row");
    const row = (entry as { row: ToolRow }).row;
    expect(row.toolName).toBe("bash");
    expect(row.arguments).toEqual({ command: "ls -la", intent: "check config" });
  });

  it("无 arguments 的两条来路都不炸（缺省 undefined）", () => {
    const s = store();
    s.handleToolStart({ tool_call_id: "t1", tool_name: "read", request_id: "r1" }, "s1");
    const row = ((s.getEntries("s1") as TranscriptEntry[])[0] as { row: ToolRow }).row;
    expect(row.arguments).toBeUndefined();
    expect(formatToolArguments(row.arguments)).toBe("");
  });

  it("实时的对象入参 → 缩进 JSON", () => {
    expect(formatToolArguments({ a: 1, b: "x" })).toBe('{\n  "a": 1,\n  "b": "x"\n}');
  });

  it("回放的 JSON 字符串入参 → 解析后缩进（与实时同一形态）", () => {
    expect(formatToolArguments('{"a":1,"b":"x"}')).toBe('{\n  "a": 1,\n  "b": "x"\n}');
  });

  it("截断/非法 JSON 的字符串 → 原样返回，不让一条坏记录把整屏拖垮", () => {
    expect(formatToolArguments('{"a": 1, "b"')).toBe('{"a": 1, "b"');
  });

  it("undefined / null / 空串 → 空串（视图据此不渲染「输入」段）", () => {
    expect(formatToolArguments(undefined)).toBe("");
    expect(formatToolArguments(null)).toBe("");
    expect(formatToolArguments("   ")).toBe("");
  });
});

/**
 * 消息的时刻（rant 2026-10-17T10:03:08 → issue #2340）。事实只有一条来源：daemon 写在帧里/
 * 记录里的那个字符串。客户端不盖章、不换算，缺席就留空。
 */
describe("消息时刻", () => {
  it("done 带来的时刻落在该 rid 的最后一段助手上（一轮被工具切成多段也只算一条消息）", () => {
    const st = store();
    st.handleDelta([{ request_id: "r1", content: "first" }], "s1");
    st.handleToolStart({ request_id: "r1", tool_call_id: "c1", tool_name: "bash" }, "s1");
    st.handleToolEnd({ tool_call_id: "c1", tool_name: "bash", content: "ok" }, "s1");
    st.handleDelta([{ request_id: "r1", content: "second" }], "s1");
    st.handleDone({ request_id: "r1", timestamp: "2026-10-17T10:27:55+08:00" }, "s1");

    const assistants = st.getEntries("s1").filter((e) => e.kind === "assistant") as AssistantEntry[];
    expect(assistants).toHaveLength(2);
    // 时刻属于「这条回复」，不属于每一段：只有最后一段带它
    expect(assistants[0].timestamp).toBeUndefined();
    expect(assistants[1].timestamp).toBe("2026-10-17T10:27:55+08:00");
  });

  it("收尾帧不带时刻 → 行上没有时间（取消 / 超轮次 / 出错本就没有回复落盘）", () => {
    const st = store();
    st.handleDelta([{ request_id: "r1", content: "partial" }], "s1");
    st.handleDone({ request_id: "r1", timeout: true }, "s1");
    expect(assistantOf(st.getEntries("s1"), "r1")!.timestamp).toBeUndefined();
    // 连空串也不写：渲染层据此不画元素（空串与缺席在数据里可辨，在屏幕上都是「没有」）
    expect(assistantOf(st.getEntries("s1"), "r1")!.timestamp ?? "").toBe("");
  });

  it("用户行记下 request id，stampUserMessage 按 id 补 daemon 的时刻", () => {
    const st = store();
    st.addUserMessage("mine", "s1", { requestId: "req-1" });
    st.addUserMessage("also mine", "s1", { requestId: "req-2" });
    st.stampUserMessage("req-2", "2026-10-17T10:28:01+08:00", "s1");
    const rows = st.getEntries("s1") as Array<{ kind: string; text: string; timestamp?: string }>;
    expect(rows[0].timestamp).toBeUndefined();
    expect(rows[1].timestamp).toBe("2026-10-17T10:28:01+08:00");
  });

  it("stampUserMessage 认不到那一行就什么都不做（别的客户端发的消息不该被盖成我的时刻）", () => {
    const st = store();
    st.addUserMessage("mine", "s1", { requestId: "req-1" });
    const before = st.getVersion();
    st.stampUserMessage("req-unknown", "2026-10-17T10:28:01+08:00", "s1");
    const rows = st.getEntries("s1") as Array<{ timestamp?: string }>;
    expect(rows[0].timestamp).toBeUndefined();
    // 没有盖章就不该通知订阅者：一次没发生的变更不该触发一次渲染
    expect(st.getVersion()).toBe(before);
  });
});

/**
 * 条目级订阅：**流式一个 token 只脏一条**。
 *
 * 契约有两半，缺任何一半都修不好那件事：
 * - **写入**只登记被写的那一条（`subscribeEntry` / `getEntryVersion`）——文本增长走这里；
 * - **集合**变化才前进结构版本（`getStructureVersion`）——新增/前插/清空/顶部条走这里。
 *
 * 视图那侧的验收（每条条目各自重渲染几次）在 `TranscriptView.test.tsx`；这里钉住状态机
 * 这一半，并钉住 id 的稳定与唯一——它是渲染层的 React key 与订阅键。
 */
describe("条目级订阅：流式只脏一条", () => {
  it("一次 delta 只 bump 正在写的那一条，别的条目一次都不动", () => {
    const s = store();
    s.addUserMessage("q", "s1");
    s.handleDelta([{ request_id: "r1", content: "a" }], "s1");
    const [user, live] = s.getEntries("s1");
    expect(user.kind).toBe("user");
    expect(live.kind).toBe("assistant");
    const userBefore = s.getEntryVersion(user.id);
    const liveBefore = s.getEntryVersion(live.id);

    s.handleDelta([{ request_id: "r1", content: "b" }], "s1");

    expect(s.getEntryVersion(live.id)).toBe(liveBefore + 1);
    expect(s.getEntryVersion(user.id)).toBe(userBefore); // 历史条目：零写入、零通知
    // 未知 id 恒为 0，绝不是一个会随别的条目跳动的数
    expect(s.getEntryVersion("no-such-entry")).toBe(0);
  });

  it("subscribeEntry 只为那一条通知；退订后不再通知", () => {
    const s = store();
    s.handleDelta([{ request_id: "r1", content: "a" }], "s1");
    s.handleDelta([{ request_id: "r2", content: "b" }], "s1");
    const [first, second] = s.getEntries("s1");
    let firstCalls = 0;
    let secondCalls = 0;
    const un1 = s.subscribeEntry(first.id, () => firstCalls++);
    const un2 = s.subscribeEntry(second.id, () => secondCalls++);

    s.handleDelta([{ request_id: "r2", content: "!" }], "s1");
    expect(secondCalls).toBe(1);
    expect(firstCalls).toBe(0);

    un1();
    un2();
    s.handleDelta([{ request_id: "r2", content: "?" }], "s1");
    expect(secondCalls).toBe(1); // 退订后不再通知
    expect(firstCalls).toBe(0);
  });

  it("结构版本只在条目集合变化时前进：新增 / 前插 / 顶部条 / 清空；纯文本增长与收尾都不动", () => {
    const s = store();
    const v0 = s.getStructureVersion();

    s.addUserMessage("q", "s1");
    expect(s.getStructureVersion()).toBe(v0 + 1);
    s.handleDelta([{ request_id: "r1", content: "a" }], "s1"); // 新条目
    expect(s.getStructureVersion()).toBe(v0 + 2);

    const before = s.getStructureVersion();
    s.handleDelta([{ request_id: "r1", content: "b" }], "s1"); // 文本增长
    expect(s.getStructureVersion()).toBe(before);
    s.handleDone({ request_id: "r1", timestamp: "2026-11-03T15:00:00+08:00" }, "s1"); // 封口
    expect(s.getStructureVersion()).toBe(before);

    s.prependEntries([{ kind: "user", id: "t-prepended", text: "old" }], "s1");
    expect(s.getStructureVersion()).toBe(before + 1);
    s.setLoadBar("加载历史中…", "s1");
    expect(s.getStructureVersion()).toBe(before + 2);
    s.clear("s1");
    expect(s.getStructureVersion()).toBe(before + 3);
  });

  it("主版本号仍然是「每次变更 +1」——既有订阅者读到的语义没变", () => {
    const s = store();
    const v0 = s.getVersion();
    s.addUserMessage("q", "s1");
    s.handleDelta([{ request_id: "r1", content: "a" }], "s1");
    s.handleDelta([{ request_id: "r1", content: "b" }], "s1");
    expect(s.getVersion()).toBe(v0 + 3);
  });

  it("条目 id 跨 delta / 收尾不变，且两个 store 之间的 id 不撞号（回放把条目交给另一个 store）", () => {
    const a = store();
    a.handleDelta([{ request_id: "r1", content: "a" }], "s1");
    const id = a.getEntries("s1")[0].id;
    a.handleDelta([{ request_id: "r1", content: "b" }], "s1");
    a.handleDone({ request_id: "r1" }, "s1");
    expect(a.getEntries("s1")[0].id).toBe(id);
    // 同一会话里两条条目的 id 必须不同（撞号 = 两条消息共用一个 React key 与订阅）
    a.handleDelta([{ request_id: "r2", content: "c" }], "s1");
    const ids = a.getEntries("s1").map((e) => e.id);
    expect(new Set(ids).size).toBe(ids.length);

    const b = store();
    b.handleDelta([{ request_id: "r1", content: "a" }], "s1");
    expect(b.getEntries("s1")[0].id).not.toBe(id);
  });
});

/**
 * 排队是消息行自己的状态（issue #3204）。
 *
 * 旧形状把排队提示追加成一条 `system` 条目 —— 只追加的 transcript 撤不掉它，于是那句
 * 「还没发出去」在消息真的发出去之后仍留在屏幕上，唯一要说的意思由真变假。这组测试钉住
 * 新形状的两个方向：标上去会显示，撤销之后**没有那个字段**（不是留个空值）。
 */
describe("排队标记长在消息行上（#3204）", () => {
  const userRow = (s: ReturnType<typeof store>, sid = "s1") => {
    const e = s.getEntries(sid).find((x) => x.kind === "user");
    return e?.kind === "user" ? e : undefined;
  };

  it("setQueuedPosition 标到 rid 那一行；没有这条 rid 时什么也不做", () => {
    const s = store();
    s.addUserMessage("first", "s1", { requestId: "r1" });
    s.setQueuedPosition("r1", 2, "s1");
    expect(userRow(s, "s1")?.queuedPosition).toBe(2);

    // 认不到的 rid 绝不能退化成「改最后一行」——那句规则与 stampUserMessage 同一条。
    s.addUserMessage("second", "s1", { requestId: "r2" });
    s.setQueuedPosition("nope", 9, "s1");
    expect(userRow(s, "s1")?.queuedPosition).toBe(2);
    expect(s.getEntries("s1").filter((e) => e.kind === "user").map((e) => (e.kind === "user" ? e.queuedPosition : null)))
      .toEqual([2, undefined]);
  });

  it("传 null 之后字段消失，而不是留一个空值（那会让「在不在队列里」有两种假）", () => {
    const s = store();
    s.addUserMessage("hello", "s1", { requestId: "r1" });
    s.setQueuedPosition("r1", 1, "s1");
    s.setQueuedPosition("r1", null, "s1");
    expect(userRow(s, "s1")?.queuedPosition).toBeUndefined();
  });

  it("clearQueuedMarkers 只清排队中的行，且没有标记时不触发重渲染", () => {
    const s = store();
    s.addUserMessage("sent", "s1", { requestId: "r1" });
    s.addUserMessage("waiting", "s1", { requestId: "r2" });
    s.setQueuedPosition("r2", 1, "s1");
    const before = s.getVersion();
    s.clearQueuedMarkers("s1");
    const rows = s.getEntries("s1").filter((e) => e.kind === "user");
    expect(rows.map((e) => (e.kind === "user" ? e.queuedPosition : null))).toEqual([undefined, undefined]);
    expect(s.getVersion()).toBeGreaterThan(before);

    // 已经没有人排队时再清一次：不该把版本推上去（否则每次断连都重渲染一遍聊天区）
    const v = s.getVersion();
    s.clearQueuedMarkers("s1");
    expect(s.getVersion()).toBe(v);
  });

  it("setInbox 整份替换本会话的收件箱，并按它标上 / 清掉每一行的位置", () => {
    const s = store();
    s.addUserMessage("a", "s1", { requestId: "r1" });
    s.addUserMessage("b", "s1", { requestId: "r2" });
    s.setInbox(
      [
        { request_id: "r1", position: 1, preview: "a" },
        { request_id: "r2", position: 2, preview: "b" },
        { request_id: "elsewhere", position: 3, preview: "TUI 发来的" },
      ],
      "s1",
    );
    expect(s.getInbox("s1").map((it) => [it.request_id, it.position])).toEqual([
      ["r1", 1], ["r2", 2], ["elsewhere", 3],
    ]);
    expect(userRow(s, "s1")?.queuedPosition).toBe(1);

    // daemon 说 r1 不在了、r2 升到第 1 位：整份替换，不 merge，也不自己减一。
    s.setInbox([{ request_id: "r2", position: 1, preview: "b" }], "s1");
    const rows = s.getEntries("s1").filter((e) => e.kind === "user");
    expect(rows.map((e) => (e.kind === "user" ? e.queuedPosition : null))).toEqual([undefined, 1]);
    expect(s.getInbox("s1")).toEqual([{ request_id: "r2", position: 1, preview: "b" }]);
  });

  it("setInbox 的 undefined 是「这一帧没说」，不是空队列：标记原样留着", () => {
    const s = store();
    s.addUserMessage("a", "s1", { requestId: "r1" });
    s.setInbox([{ request_id: "r1", position: 1, preview: "a" }], "s1");
    s.setInbox(undefined, "s1");
    expect(userRow(s, "s1")?.queuedPosition).toBe(1);
    expect(s.getInbox("s1")).toHaveLength(1);
  });

  it("getInbox 从没有过的会话是空数组；各会话各一份", () => {
    const s = store();
    s.setInbox([{ request_id: "r1", position: 1 }], "s1");
    expect(s.getInbox("s2")).toEqual([]);
    expect(s.getInbox("s1")).toHaveLength(1);
  });
});
