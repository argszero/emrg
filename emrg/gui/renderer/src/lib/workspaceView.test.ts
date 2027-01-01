/**
 * workspaceView.test.ts — 工作区面板纯逻辑测试（Batch 3 WorkspaceView）。
 * 镜像 vanilla dialogs.js 行为：formatCountdown / formatRelativeTime / relTime /
 * rantTimestamp / rantSummary / rantStatusMeta / preprocessRantMarkdown /
 * buildEvolveAgents / projectHint / taskStatusBadge / taskHint / taskMeta。
 */
import { describe, expect, it, vi } from "vitest";
import {
  buildEvolveAgents,
  formatCountdown,
  formatRelativeTime,
  preprocessRantMarkdown,
  projectHint,
  rantStatusMeta,
  rantSummary,
  rantTimestamp,
  relTime,
  scheduledHead,
  scheduledRuleText,
  scheduledRulesText,
  scheduledTargetText,
  taskHint,
  taskMeta,
  taskStatusBadge,
  type TaskRec,
} from "./workspaceView";

const t = ((k: string, v?: Record<string, unknown>) =>
  v ? `${k}=${JSON.stringify(v)}` : k) as (k: string, v?: Record<string, unknown>) => string;

describe("formatCountdown", () => {
  it("≤60s → 纯秒", () => {
    expect(formatCountdown(43)).toBe("43s");
    expect(formatCountdown(0)).toBe("0s");
  });
  it("≤1h → m:ss", () => {
    expect(formatCountdown(83)).toBe("1m23s");
    expect(formatCountdown(3599)).toBe("59m59s");
  });
  it(">1h → h:mm", () => {
    expect(formatCountdown(3600)).toBe("1h00m");
    expect(formatCountdown(3930)).toBe("1h05m");
    expect(formatCountdown(7200)).toBe("2h00m");
  });
  it("负数/非数钳制为 0", () => {
    expect(formatCountdown(-5)).toBe("0s");
    expect(formatCountdown(null)).toBe("0s");
    expect(formatCountdown(undefined)).toBe("0s");
  });
});

describe("formatRelativeTime", () => {
  it("秒/分/时/天 ago", () => {
    const now = Date.now();
    expect(formatRelativeTime(new Date(now - 30_000).toISOString())).toBe("30s ago");
    expect(formatRelativeTime(new Date(now - 5 * 60_000).toISOString())).toBe("5m ago");
    expect(formatRelativeTime(new Date(now - 3 * 3600_000).toISOString())).toBe("3h ago");
    expect(formatRelativeTime(new Date(now - 2 * 86400_000).toISOString())).toBe("2d ago");
  });
  it("空/非法回退", () => {
    expect(formatRelativeTime(null)).toBe("");
    expect(formatRelativeTime("")).toBe("");
    expect(formatRelativeTime("not-a-date")).toBe("not-a-date");
  });
});

describe("relTime", () => {
  it("刚刚/分钟/小时/天（走 i18n）", () => {
    const now = Date.now();
    expect(relTime(new Date(now - 10_000).toISOString(), t)).toBe("relTime.justNow");
    expect(relTime(new Date(now - 5 * 60_000).toISOString(), t)).toBe('relTime.minutesAgo={"n":5}');
    expect(relTime(new Date(now - 2 * 3600_000).toISOString(), t)).toBe('relTime.hoursAgo={"n":2}');
    expect(relTime(new Date(now - 3 * 86400_000).toISOString(), t)).toBe('relTime.daysAgo={"n":3}');
  });
  it("缺失/非法 → 空串", () => {
    expect(relTime(null, t)).toBe("");
    expect(relTime("", t)).toBe("");
    expect(relTime("garbage", t)).toBe("");
  });
});

describe("rantTimestamp", () => {
  it("ISO → YYYY-MM-DD HH:MM", () => {
    expect(rantTimestamp("2026-08-26T12:16:48.896474+08:00")).toBe("2026-08-26 12:16");
  });
  it("缺失 → —", () => {
    expect(rantTimestamp(null)).toBe("—");
    expect(rantTimestamp("")).toBe("—");
  });
});

describe("rantSummary", () => {
  it("首行是一级标题 → 用这个标题", () => {
    expect(rantSummary("# 侧栏顺序\n\n## 要什么\n正文")).toBe("侧栏顺序");
  });
  it("没有一级标题 → 跳过二级及更深的节标题，取第一段正文", () => {
    expect(rantSummary("## 要什么\n\n正文第一段\n\n## 为什么\n更多")).toBe("正文第一段");
    expect(rantSummary("## 标题\n正文第二行")).toBe("正文第二行");
  });
  it("行内 markdown 与列表/引用记号都不留", () => {
    expect(rantSummary("## 要什么\n\n把 **列表** 的 `rantFirstLine` 改掉")).toBe(
      "把 列表 的 rantFirstLine 改掉",
    );
    expect(rantSummary("- 见 [文档](https://example.com) 第 3 节")).toBe("见 文档 第 3 节");
    expect(rantSummary("> 引用一句")).toBe("引用一句");
  });
  it("超过 60 字 → 截断并加省略号", () => {
    expect(rantSummary(`## 要什么\n\n${"字".repeat(70)}`)).toBe(`${"字".repeat(60)}…`);
  });
  it("正好 60 字 → 不加省略号", () => {
    expect(rantSummary(`## 要什么\n\n${"字".repeat(60)}`)).toBe("字".repeat(60));
  });
  it("只有节标题没有正文 → 退回第一个节标题的文字", () => {
    expect(rantSummary("## 要什么\n\n### 为什么")).toBe("要什么");
  });
  it("正文为空 → —", () => {
    expect(rantSummary(null)).toBe("—");
    expect(rantSummary("")).toBe("—");
    expect(rantSummary("  \n ")).toBe("—");
  });
});

describe("rantStatusMeta", () => {
  it("三态徽标类 + i18n 文案", () => {
    expect(rantStatusMeta("completed", t)).toEqual({ text: "rants.statusCompleted", badgeCls: "badge-done" });
    expect(rantStatusMeta("in_progress", t)).toEqual({ text: "rants.statusInProgress", badgeCls: "badge-warn" });
    expect(rantStatusMeta("pending", t)).toEqual({ text: "rants.statusPending", badgeCls: "badge-muted" });
    expect(rantStatusMeta(undefined, t)).toEqual({ text: "rants.statusPending", badgeCls: "badge-muted" });
  });
});

describe("preprocessRantMarkdown", () => {
  it("【段标记】短行 → #### 标题；长行/非标记保留", () => {
    expect(preprocessRantMarkdown("【现象】这里有问题")).toBe("#### 【现象】这里有问题");
    expect(preprocessRantMarkdown("【长行】" + "x".repeat(80))).toBe("【长行】" + "x".repeat(80));
    expect(preprocessRantMarkdown("普通正文")).toBe("普通正文");
    expect(preprocessRantMarkdown(null)).toBe("");
  });
});

describe("buildEvolveAgents", () => {
  it("收集 config.agent 集合（含 evolution 任务）", () => {
    const tasks: TaskRec[] = [
      { name: "a", config: { agent: "emrg" } },
      { name: "b", config: { agent: "aitokenpool" } },
      { name: "c", config: {} },
    ];
    const set = buildEvolveAgents(tasks);
    expect(set.has("emrg")).toBe(true);
    expect(set.has("aitokenpool")).toBe(true);
    expect(set.size).toBe(2);
  });
  it("空/缺省安全", () => {
    expect(buildEvolveAgents(null).size).toBe(0);
    expect(buildEvolveAgents(undefined).size).toBe(0);
  });
});

describe("projectHint", () => {
  it("路径 + 活跃时间 join ·", () => {
    const p = { name: "emrg", path: "/proj", latest_session_at: new Date(Date.now() - 10_000).toISOString() };
    expect(projectHint(p, t)).toBe("/proj · relTime.justNow");
  });
  it("无路径/无活跃 → 单段/空", () => {
    expect(projectHint({ name: "x", path: "/a" }, t)).toBe("/a");
    expect(projectHint({ name: "x" }, t)).toBe("");
  });
});

describe("taskStatusBadge", () => {
  const mk = (over: Partial<TaskRec>): TaskRec => ({ name: "t", ...over });
  it("running → 运行中 + 真实时长（评审 #1008：不再硬编码 0s）", () => {
    const now = Date.now();
    // started_at 100s 前 → 已运行 1m40s（now 可注入，确定性）
    const b = taskStatusBadge(mk({ running: true, started_at: Math.floor(now / 1000) - 100 }), t, now);
    expect(b?.cls).toBe("task-running-badge");
    expect(b?.text).toBe("app.taskRunningBadge");
    expect(b?.countdown).toContain('"n":"1m40s"');
  });
  it("running 无 started_at → 无时长", () => {
    const b = taskStatusBadge(mk({ running: true }), t);
    expect(b?.countdown).toBeUndefined();
  });
  it("next_run → 待运行 + 倒计时", () => {
    const b = taskStatusBadge(mk({ next_run_in_seconds: 83 }), t);
    expect(b?.cls).toBe("task-pending-badge");
    expect(b?.text).toBe("app.taskPendingBadge");
    expect(b?.countdown).toContain('"n":"1m23s"');
  });
  it("enabled → 待调度", () => {
    expect(taskStatusBadge(mk({ enabled: true }), t)?.cls).toBe("task-idle-badge");
    expect(taskStatusBadge(mk({}), t)?.cls).toBe("task-idle-badge");
  });
  it("disabled → null", () => {
    expect(taskStatusBadge(mk({ enabled: false }), t)).toBeNull();
  });
});

describe("taskHint", () => {
  it("项目 / 间隔 / 停用 join ·", () => {
    const h = taskHint({ config: { agent: "emrg" }, interval: 1800 }, t);
    expect(h).toBe('emrg · app.taskInterval={"n":1800}');
    expect(taskHint({ enabled: false }, t)).toBe("app.taskDisabled");
  });
});

describe("taskMeta", () => {
  it("上次运行 + 降频（只认 heartbeat_active）", () => {
    const m = taskMeta(
      { last_run_at: new Date(Date.now() - 300_000).toISOString(), saturation: { heartbeat_active: true, heartbeat_interval: 60 } },
      t,
    );
    expect(m.length).toBe(2);
    expect(m[0].text).toContain("app.taskLastRun");
    expect(m[1].key).toBe("throttled");
    expect(m[1].badgeCls).toBe("task-saturation-badge");
  });
  it("未运行 + 无降频", () => {
    const m = taskMeta({}, t);
    expect(m.length).toBe(1);
    expect(m[0].text).toBe("app.taskNoRunYet");
  });
  it("empty_cycles 不触发降频（只认 heartbeat_active）", () => {
    const m = taskMeta({ saturation: { heartbeat_active: false } as TaskRec["saturation"] }, t);
    expect(m.some((x) => x.key === "throttled")).toBe(false);
  });
});

// 确保 t 被使用（避免 lint 未使用告警）
void vi;

describe("定时消息的三列（宿主 2027-01-01）", () => {
  it("规则：cron 原样、起止写成 →、空规则 —", () => {
    expect(scheduledRuleText({ cron: "0 8 * * 1-5" })).toBe("cron 0 8 * * 1-5");
    expect(scheduledRuleText({ start: "2027-01-01T08:00:00+08:00", end: "2027-01-02T08:00:00+08:00" }))
      .toBe("2027-01-01 08:00 → 2027-01-02 08:00");
    expect(scheduledRuleText({ start: "2027-01-01T08:00:00+08:00" })).toBe("2027-01-01 08:00");
    expect(scheduledRuleText({ end: "2027-01-02T08:00:00+08:00" })).toBe("→ 2027-01-02 08:00");
    expect(scheduledRuleText({})).toBe("—");
  });
  it("规则列：多条用 ; 连，空列表 —", () => {
    expect(scheduledRulesText([{ cron: "0 8 * * *" }, { start: "2027-01-01T08:00:00+08:00" }]))
      .toBe("cron 0 8 * * * ; 2027-01-01 08:00");
    expect(scheduledRulesText([])).toBe("—");
    expect(scheduledRulesText(null)).toBe("—");
  });
  it("正文开头：空白归一、60 字截断加省略号、空 —", () => {
    expect(scheduledHead("  hello \n  world  ")).toBe("hello world");
    expect(scheduledHead("x".repeat(60))).toBe("x".repeat(60));
    expect(scheduledHead("x".repeat(61))).toBe(`${"x".repeat(60)}…`);
    expect(scheduledHead("")).toBe("—");
  });
  it("目标会话：有标题用标题、没有退回 id、会话不在本机就标明", () => {
    expect(scheduledTargetText({ session_id: "s1", session_title: "修登录", session_found: true }, t))
      .toBe("修登录");
    expect(scheduledTargetText({ session_id: "s1", session_title: "", session_found: true }, t)).toBe("s1");
    expect(scheduledTargetText({ session_id: "s1", session_found: false }, t)).toBe("s1 · scheduled.sessionGone");
  });
});
