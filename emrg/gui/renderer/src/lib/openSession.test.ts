import { describe, expect, it } from "vitest";
import { isProtectedAgent, agentRowView, matchesQuery, sessionRowView } from "./openSession";
import type { AgentRow } from "./openSession";

/**
 * openSession.test.ts — 打开/新建会话行格式化测试（Batch 4 slice 3）。
 * 镜像 vanilla showOpenSessionDialog / showAgentSessions / isProtectedAgent。
 */

const t = (key: string) => key; // 透传 i18n key（relTime 缺省即回退 key）

describe("agentRowView", () => {
  it("label = name；hint = path；active = relTime", () => {
    const v = agentRowView({ name: "emrg", path: "/x/emrg", latest_session_at: new Date().toISOString() }, t);
    expect(v.label).toBe("emrg");
    expect(v.hint).toBe("/x/emrg");
    expect(v.active).not.toBe("");
  });

  it("无 name → path 兜底；无 path → 空串", () => {
    expect(agentRowView({ path: "/only/path" }).label).toBe("/only/path");
    expect(agentRowView({ name: "n" }).hint).toBe("");
    expect(agentRowView({}).label).toBe("");
  });

  it("无 latest_session_at → active 空串", () => {
    expect(agentRowView({ name: "a" }).active).toBe("");
  });
});

describe("matchesQuery", () => {
  it("空查询与只有空格的查询都匹配全部", () => {
    expect(matchesQuery("", "emrg", "/p/emrg")).toBe(true);
    expect(matchesQuery("   ", "emrg", "/p/emrg")).toBe(true);
  });

  it("单个关键词按字段任意一处命中，忽略大小写", () => {
    expect(matchesQuery("EMRG", "emrg", "/p/emrg")).toBe(true);
    expect(matchesQuery("emrg", null, undefined)).toBe(false);
  });

  it("空格分开的多个关键词，每个都要有字段命中（宿主 2026-12-29）", () => {
    // 两个词落在不同字段上：名字是 emrg，路径里有 task
    expect(matchesQuery("emrg task", "emrg", "/p/emrg-task")).toBe(true);
    // 词序与多余空白不影响
    expect(matchesQuery("  TASK   emrg ", "emrg", "/p/emrg-task")).toBe(true);
    // 有一个词没有着落就没有命中，不是「命中一半」
    expect(matchesQuery("emrg nope", "emrg", "/p/emrg-task")).toBe(false);
  });
});

describe("isProtectedAgent", () => {
  it("内置 emrg / emrg-task 受保护", () => {
    expect(isProtectedAgent({ name: "emrg" })).toBe(true);
    expect(isProtectedAgent({ name: "emrg-task" })).toBe(true);
  });

  it("其他项目不保护", () => {
    expect(isProtectedAgent({ name: "aitokenpool" })).toBe(false);
    expect(isProtectedAgent({})).toBe(false);
    expect(isProtectedAgent(undefined as unknown as AgentRow)).toBe(false);
  });
});

describe("sessionRowView", () => {
  it("label = title || session_id（name-or-id 规则）", () => {
    expect(sessionRowView({ session_id: "s1", title: "我的会话" }, null).label).toBe("我的会话");
    expect(sessionRowView({ session_id: "s1" }, null).label).toBe("s1");
  });

  it("当前会话 → marks 含 app.current；有 updated_at → 追加相对时间", () => {
    const v = sessionRowView(
      { session_id: "s1", updated_at: new Date().toISOString() },
      "s1",
      (k) => k,
    );
    expect(v.marks[0]).toBe("app.current");
    expect(v.marks.length).toBe(2);
  });

  it("非当前 + 无 updated_at → marks 空", () => {
    expect(sessionRowView({ session_id: "s2" }, "s1").marks).toEqual([]);
  });
});
