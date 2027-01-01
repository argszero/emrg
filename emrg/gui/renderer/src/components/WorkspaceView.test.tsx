/**
 * WorkspaceView.test.tsx — 工作区面板 React 组件测试（Batch 3）。
 * 镜像 vanilla dialogs.js 面板行为：视图切换、项目列表（auto_evolve 徽标）、
 * 项目会话子视图、任务列表（状态徽标/倒计时/meta）、Rant 列表（筛选 + 详情展开）。
 * 类名与 vanilla CSS 一致（Batch 5 复用）。
 */
import { describe, expect, it, vi } from "vitest";
import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import componentsCss from "../../css/components.css?raw";
import cockpitCss from "../cockpit.css?raw";
import { I18nProvider } from "../lib/i18n";
import { WorkspaceView, type WorkspaceViewProps } from "./WorkspaceView";
import type { MarkdownRenderer } from "../lib/markdown";
import type { AgentRec, RantRec, ScheduledRec, TaskRec } from "../lib/workspaceView";

function setup(props: Partial<WorkspaceViewProps> = {}) {
  const utils = render(
    <I18nProvider lang="zh">
      <WorkspaceView activeView="agents" agents={[]} tasks={[]} rants={[]} {...props} />
    </I18nProvider>,
  );
  return { ...utils };
}

const agent = (name: string, path?: string): AgentRec => ({
  name,
  path: path || `/proj/${name}`,
});

const task = (name: string, over: Partial<TaskRec> = {}): TaskRec => ({
  name,
  type: "evolution",
  enabled: true,
  ...over,
});

const rant = (over: Partial<RantRec> = {}): RantRec => ({
  timestamp: "2026-08-26T12:16:48+08:00",
  agent: "emrg",
  status: "pending",
  progress: null,
  message: "## 测试 rant\n正文",
  ...over,
});

/** 假渲染器（rant 2026-09-30T09:06:16 / #1763）：包一层 .md-test 便于断言渲染产物落进 DOM */
const fakeMd: MarkdownRenderer = {
  renderMarkdown: async (text) => `<div class="md-test">${text}</div>`,
  streamProject: () => false,
  streamFinalize: async () => {},
    resumeStream: async () => {},
};

describe("WorkspaceView", () => {
  it("面板切换：agents/tasks/rants/settings 各自渲染", async () => {
    const onSwitch = vi.fn();
    const { rerender } = setup({ onSwitch });
    expect(screen.getByTestId("panel-agents")).toBeInTheDocument();

    rerender(
      <I18nProvider lang="zh">
        <WorkspaceView activeView="tasks" onSwitch={onSwitch} />
      </I18nProvider>,
    );
    expect(screen.getByTestId("panel-tasks")).toBeInTheDocument();

    rerender(
      <I18nProvider lang="zh">
        <WorkspaceView activeView="scheduled" onSwitch={onSwitch} />
      </I18nProvider>,
    );
    expect(screen.getByTestId("panel-scheduled")).toBeInTheDocument();
    // 定时消息不在任务页里：它是自己的一页，没有触发、编辑、启用
    expect(screen.queryByTestId("panel-tasks")).not.toBeInTheDocument();

    rerender(
      <I18nProvider lang="zh">
        <WorkspaceView activeView="rants" onSwitch={onSwitch} />
      </I18nProvider>,
    );
    expect(screen.getByTestId("panel-rants")).toBeInTheDocument();

    rerender(
      <I18nProvider lang="zh">
        <WorkspaceView activeView="settings" onSwitch={onSwitch} />
      </I18nProvider>,
    );
    expect(screen.getByTestId("panel-settings")).toBeInTheDocument();
  });

  it("项目列表：空态 → empty 提示；有数据 → 行 + auto_evolve 徽标", async () => {
    setup({ agents: [] });
    expect(screen.getByTestId("agents-empty")).toBeInTheDocument();

    const agents = [agent("emrg"), agent("aitokenpool", "/scm/aitokenpool")];
    const tasks = [{ name: "emrg-task", config: { agent: "emrg" } }] as TaskRec[];
    const { rerender } = setup({ agents, tasks });
    expect(screen.getAllByTestId("agent-row")).toHaveLength(2);
    // emrg 有演化任务 → ⚡ 徽标；aitokenpool 无
    const badges = screen.getAllByTestId("agent-evolve-badge");
    expect(badges).toHaveLength(1);
    expect(badges[0]).toHaveTextContent("演化");

    rerender(
      <I18nProvider lang="zh">
        <WorkspaceView activeView="agents" agents={[agent("emrg")]} tasks={tasks} />
      </I18nProvider>,
    );
  });

  // issue #3017 第 7 条：一栏宽度会把路径裁短，整行悬停必须能看到完整路径。
  it("agent 行：整行悬停显示完整路径", () => {
    const p = agent("emrg", "/Users/argszero/.emrg/evolution/emrg");
    setup({ agents: [p] });
    expect(screen.getAllByTestId("agent-row")[0]).toHaveAttribute(
      "title",
      "/Users/argszero/.emrg/evolution/emrg",
    );
  });

  it("项目查看会话 → 子视图；返回 → 回列表", async () => {
    const p = agent("emrg");
    const onViewSessions = vi.fn();
    setup({ agents: [p], onViewAgentSessions: onViewSessions });
    await userEvent.click(screen.getByText("查看会话"));
    expect(onViewSessions).toHaveBeenCalledWith(p);
    expect(screen.getByTestId("agent-sessions")).toBeInTheDocument();
    expect(screen.getByText("emrg 的会话")).toBeInTheDocument();
    // 返回
    await userEvent.click(screen.getByText("← 返回 agent 列表"));
    expect(screen.getByTestId("agent-list")).toBeInTheDocument();
  });

  it("任务列表：状态徽标 + 倒计时 + meta + 操作回调", async () => {
    const onTrigger = vi.fn();
    const onOpenSession = vi.fn();
    const onEdit = vi.fn();
    const onDelete = vi.fn();
    const startedAt = Math.floor(Date.now() / 1000) - 100; // 100s 前启动
    const tasks = [
      task("daily-report", { running: true, started_at: startedAt }),
      task("evolve", { next_run_in_seconds: 83, session_id: "evolve", agent_path: "/proj/evolve" }),
      task("idle", {}),
    ];
    setup({ activeView: "tasks", tasks, onTriggerTask: onTrigger, onOpenSessionTask: onOpenSession, onEditTask: onEdit, onDeleteTask: onDelete, onToggleTaskEnabled: vi.fn() });
    expect(screen.getAllByTestId("task-row")).toHaveLength(3);
    const badges = screen.getAllByTestId("task-status-badge");
    expect(badges[0]).toHaveTextContent("运行中");
    expect(badges[1]).toHaveTextContent("待运行");
    expect(screen.getByText(/1m4\d?s/)).toBeInTheDocument(); // 已运行 1m40s+（评审 #1008 回归：此前恒 0s）
    // 触发：running 行按钮禁用，idle 行可点
    const triggerBtns = screen.getAllByTitle("触发");
    expect(triggerBtns[0]).toBeDisabled();
    await userEvent.click(triggerBtns[2]);
    expect(onTrigger).toHaveBeenCalledWith(tasks[2]);
    // 打开会话（vanilla #924 顺序：触发→打开会话→编辑→删除）：无 session_id 禁用
    const openBtns = screen.getAllByTitle("打开会话");
    expect(openBtns).toHaveLength(3);
    expect(openBtns[0]).toBeDisabled();
    expect(openBtns[1]).toBeEnabled();
    expect(openBtns[2]).toBeDisabled();
    await userEvent.click(openBtns[1]);
    expect(onOpenSession).toHaveBeenCalledWith(tasks[1]);
    // 行内按钮顺序：触发 → 打开会话 → 编辑 → 删除
    const firstRowBtns = screen.getAllByTestId("task-row")[0].querySelectorAll(".model-action-btn");
    expect(Array.from(firstRowBtns).map((b) => b.getAttribute("title"))).toEqual([
      "停用",
      "触发",
      "打开会话",
      "编辑",
      "删除",
    ]);
    // 编辑/删除
    await userEvent.click(screen.getAllByTitle("编辑")[0]);
    expect(onEdit).toHaveBeenCalledWith(tasks[0]);
    // 删除要问一次再答一次（issue #2959）：第一次点击把按钮变成问题，第二次才真删。
    // 以前一点就弹确认框，框压在列表上看不见是哪一行。
    await userEvent.click(screen.getAllByTitle("删除")[0]);
    expect(onDelete).not.toHaveBeenCalled();
    await userEvent.click(screen.getByTestId("row-delete-confirm"));
    expect(onDelete).toHaveBeenCalledWith(tasks[0]);
  });

  it("任务行一键启用/停用：按钮说下一步做什么，点击把这一行交回调用方", async () => {
    const onToggle = vi.fn();
    const paused = task("paused", { enabled: false });
    const live = task("live", {});
    setup({ activeView: "tasks", tasks: [paused, live], onToggleTaskEnabled: onToggle });
    const rows = screen.getAllByTestId("task-row");
    const toggleOf = (name: string) =>
      rows
        .find((r) => r.querySelector(".task-name")?.textContent === name)
        ?.querySelector('[data-testid="task-toggle-enabled"]') as HTMLButtonElement;
    expect(toggleOf("paused")).toHaveTextContent("启用");
    expect(toggleOf("live")).toHaveTextContent("停用");
    await userEvent.click(toggleOf("paused"));
    expect(onToggle).toHaveBeenCalledWith(paused);
  });

  it("任务面板激活时每秒 tick：运行时长实时递增（vanilla taskPollTimer 行为）", async () => {
    vi.useFakeTimers();
    try {
      const startedAt = Math.floor(Date.now() / 1000) - 100;
      setup({ activeView: "tasks", tasks: [task("evolve", { running: true, started_at: startedAt })] });
      expect(screen.getByText(/已运行 1m4\d?s/)).toBeInTheDocument();
      // 快进 10s → 时长递增
      await act(async () => {
        vi.advanceTimersByTime(10_000);
      });
      expect(screen.getByText(/已运行 1m5\d?s/)).toBeInTheDocument();
    } finally {
      vi.useRealTimers();
    }
  });

  it("任务空态 → taskEmpty", () => {
    setup({ activeView: "tasks", tasks: [] });
    expect(screen.getByTestId("tasks-empty")).toBeInTheDocument();
  });

  // ── 定时消息（宿主 2027-01-01）：自己的一页，只有查看与删除 ──────────

  const schedule = (over: Partial<ScheduledRec> = {}): ScheduledRec => ({
    schedule_id: "sch-1",
    session_id: "s1",
    session_title: "修登录",
    session_found: true,
    message: "the build is green",
    rules: [{ cron: "0 8 * * *" }],
    next_at: "2027-01-01T08:00:00+08:00",
    ...over,
  });

  it("定时消息空态 → scheduled-empty", () => {
    setup({ activeView: "scheduled", scheduled: [] });
    expect(screen.getByTestId("scheduled-empty")).toBeInTheDocument();
    expect(screen.queryByTestId("scheduled-list")).not.toBeInTheDocument();
  });

  it("定时消息行：目标会话 / 下次时刻 / 规则 / 正文开头，且没有触发与编辑", () => {
    setup({ activeView: "scheduled", scheduled: [schedule()] });
    const row = screen.getByTestId("scheduled-row");
    expect(row).toHaveTextContent("修登录");
    expect(screen.getByTestId("scheduled-next")).toHaveTextContent("2027-01-01 08:00");
    expect(screen.getByTestId("scheduled-rules")).toHaveTextContent("cron 0 8 * * *");
    expect(screen.getByTestId("scheduled-head")).toHaveTextContent("the build is green");
    // 定时消息不是定时任务：整行没有触发、编辑、启用/停用
    expect(screen.queryByTitle("触发")).not.toBeInTheDocument();
    expect(screen.queryByTitle("编辑")).not.toBeInTheDocument();
    expect(screen.queryByTestId("task-toggle-enabled")).not.toBeInTheDocument();
  });

  it("定时消息页把删除交回 Shell：行内确认后才调用", () => {
    const onCancel = vi.fn();
    setup({ activeView: "scheduled", scheduled: [schedule()], onCancelScheduled: onCancel });
    fireEvent.click(screen.getByTestId("row-delete"));
    expect(onCancel).not.toHaveBeenCalled();
    fireEvent.click(screen.getByTestId("row-delete-confirm"));
    expect(onCancel).toHaveBeenCalledWith(expect.objectContaining({ schedule_id: "sch-1" }));
  });

  it("会话已不在这台机器时，行里就说出来", () => {
    setup({ activeView: "scheduled", scheduled: [schedule({ session_found: false, session_title: "" })] });
    expect(screen.getByTestId("scheduled-row")).toHaveTextContent("会话已不在这台机器");
  });

  it("Rant 列表：筛选 tab + 行渲染 + 详情展开/收起", async () => {
    const rants = [
      rant({ status: "pending", message: "## 待处理\n正文" }),
      rant({ timestamp: "2026-08-26T11:00:00+08:00", status: "completed", progress: "done", message: "【完成】已处理" }),
    ];
    setup({ activeView: "rants", rants });
    expect(screen.getAllByTestId("rant-row")).toHaveLength(2);
    // 状态徽标三态
    const badges = screen.getAllByTestId("rant-status-badge");
    expect(badges[0]).toHaveTextContent("待处理");
    expect(badges[1]).toHaveTextContent("已完成");
    // 内容列摘要（issue #3015）：跳过「## 待处理」这个节标题，显示第一段正文
    expect(screen.getByText("正文", { selector: ".rant-col-content" })).toBeInTheDocument();
    // 筛选：点"已完成" → 只剩 1 行
    await userEvent.click(screen.getByRole("button", { name: "已完成" }));
    expect(screen.getAllByTestId("rant-row")).toHaveLength(1);
    expect(screen.getByText("【完成】已处理")).toBeInTheDocument();
    // 点"全部"回 2 行
    await userEvent.click(screen.getByRole("button", { name: "全部" }));
    expect(screen.getAllByTestId("rant-row")).toHaveLength(2);
    // 详情展开（【】→#### 预处理）再点收起
    await userEvent.click(screen.getAllByTestId("rant-row")[0]);
    expect(document.querySelector(".rant-detail")).not.toBeNull();
    expect(document.querySelector(".rant-md")).toHaveTextContent("正文");
    await userEvent.click(screen.getAllByTestId("rant-row")[0]);
    expect(document.querySelector(".rant-detail")).toBeNull();
  });

  // issue #3015：内容列短了，但搜索仍按整篇正文匹配——只出现在后面段落里的词必须还能搜到。
  it("Rant 搜索：摘要没显示的词仍能命中（按整篇正文匹配）", async () => {
    const rants = [
      rant({
        timestamp: "2026-11-19T10:13:01+08:00",
        message: "## 要什么\n第一段正文\n\n## 为什么\n独角兽这个词只在后面",
      }),
      rant({ timestamp: "2026-11-19T09:14:14+08:00", message: "## 要什么\n另一条" }),
    ];
    setup({ activeView: "rants", rants });
    expect(screen.getAllByTestId("rant-row")).toHaveLength(2);
    // 内容列是第一段正文，不含后面段落里的那个词
    expect(screen.getByText("第一段正文", { selector: ".rant-col-content" })).toBeInTheDocument();
    expect(screen.queryByText(/独角兽/, { selector: ".rant-col-content" })).toBeNull();
    await userEvent.type(screen.getByTestId("rants-search"), "独角兽");
    expect(screen.getAllByTestId("rant-row")).toHaveLength(1);
  });

  it("Rant 空态：filter 空 → empty；filter 有值 → emptyFiltered", async () => {
    setup({ activeView: "rants", rants: [] });
    expect(screen.getByTestId("rants-empty")).toHaveTextContent("暂无 Rant");
    await userEvent.click(screen.getByText("待处理"));
    expect(screen.getByTestId("rants-empty")).toHaveTextContent("该状态下暂无 Rant");
  });

  // ── Rant 详情：markdown 渲染 + 两个带标签区块（rant 2026-09-30T09:06:16 / #1763） ──
  // 回归形态：预处理后的字符串直接落成文本节点，渲染调用丢失 ⇒ .rant-md h4 成死代码。

  it("Rant 详情：有渲染器走 renderMarkdown，无渲染器退回纯文本（不白屏不抛错）", async () => {
    const rants = [rant({ message: "【现象】\n**加粗**正文" })];

    const plain = setup({ activeView: "rants", rants });
    await userEvent.click(screen.getByTestId("rant-row"));
    expect(document.querySelector(".rant-md")).toHaveTextContent("#### 【现象】");
    expect(document.querySelector(".rant-md .md-test")).toBeNull();
    plain.unmount();

    setup({ activeView: "rants", rants, renderer: fakeMd });
    await userEvent.click(screen.getByTestId("rant-row"));
    await waitFor(() => expect(document.querySelector(".rant-md .md-test")).not.toBeNull());
    // 渲染器收到的是预处理后的文本（#### 层次依赖 preprocessRantMarkdown 仍生效）
    expect(document.querySelector(".rant-md .md-test")).toHaveTextContent("#### 【现象】");
  });

  it("Rant 详情：内容与进度是两个带标签区块，进度全文可见且不带状态词前缀", async () => {
    const long = Array.from({ length: 6 }, (_, i) => `第 ${i + 1} 行进度`).join("\n");
    setup({ activeView: "rants", rants: [rant({ status: "completed", progress: long })], renderer: fakeMd });
    await userEvent.click(screen.getByTestId("rant-row"));
    const labels = Array.from(document.querySelectorAll(".rant-section-label")).map((el) => el.textContent);
    expect(labels).toEqual(["内容", "进度"]);
    // 全文可见（详情不截断），且旧形态的「进行中: 」状态词前缀已去掉
    expect(screen.getByTestId("rant-progress")).toHaveTextContent("第 6 行进度");
    expect(screen.getByTestId("rant-progress").textContent).toBe(long);
  });

  it("Rant 详情：无进度时显式说明（rants.noProgress）", async () => {
    setup({ activeView: "rants", rants: [rant({ progress: null })] });
    await userEvent.click(screen.getByTestId("rant-row"));
    expect(screen.getByTestId("rant-progress")).toHaveTextContent("（无进度说明）");
  });

  // ── 项目会话子视图（Batch 5 接线：真实 listAgentSessions 数据） ──

  it("项目会话：loading → 会话行（title||id + 当前标记）→ 点击选择", async () => {
    const onSelect = vi.fn();
    const { rerender } = render(
      <I18nProvider lang="zh">
        <WorkspaceView
          activeView="agents"
          agents={[agent("p1")]}
          projectSessions={null}
          onSelectAgentSession={onSelect}
        />
      </I18nProvider>,
    );
    await userEvent.click(screen.getByTitle("查看会话"));
    // loading 态
    expect(screen.getByTestId("agent-sessions-loading")).toBeTruthy();
    // 数据到达 → 会话行
    rerender(
      <I18nProvider lang="zh">
        <WorkspaceView
          activeView="agents"
          agents={[agent("p1")]}
          projectSessions={[
            { session_id: "s1", title: "会话甲", updated_at: "2026-08-26T10:00:00+08:00" },
            { session_id: "s2", updated_at: null },
          ]}
          currentSid="s1"
          onSelectAgentSession={onSelect}
        />
      </I18nProvider>,
    );
    const rows = screen.getAllByTestId("agent-session-row");
    expect(rows.length).toBe(2);
    expect(rows[0]).toHaveTextContent("会话甲"); // title 优先
    expect(rows[0]).toHaveTextContent("当前"); // currentSid 标记
    expect(rows[1]).toHaveTextContent("s2"); // 无 title → 完整 id
    await userEvent.click(rows[1]);
    expect(onSelect).toHaveBeenCalledTimes(1);
    expect(onSelect.mock.calls[0][0]).toMatchObject({ name: "p1", path: "/proj/p1" });
    expect(onSelect.mock.calls[0][1]).toBe("s2");
  });

  it("项目会话：空列表 → noSessions；错误 → loadFailed", async () => {
    const { rerender } = render(
      <I18nProvider lang="zh">
        <WorkspaceView
          activeView="agents"
          agents={[agent("p1")]}
          projectSessions={[]}
        />
      </I18nProvider>,
    );
    await userEvent.click(screen.getByTitle("查看会话"));
    expect(screen.getByTestId("agent-sessions-empty")).toHaveTextContent("暂无会话");
    rerender(
      <I18nProvider lang="zh">
        <WorkspaceView
          activeView="agents"
          agents={[agent("p1")]}
          projectSessions={null}
          projectSessionsError="boom"
        />
      </I18nProvider>,
    );
    expect(screen.getByTestId("agent-sessions-error")).toHaveTextContent("boom");
  });
});

/* ── The delete confirmation's layout (issue #3265) ─────────────
 * A confirmation that cannot fit used to take the difference out of its own labels:
 * two characters stacked onto two lines, and the row two lines of text tall. Nothing
 * in this suite renders layout, so the constraints are read off the stylesheets the
 * app actually loads — and the reader is first proved able to say no, because a
 * reader that has only ever answered "fine" has measured nothing.
 */

type Sheets = { components: string; cockpit: string };

/** One selector's declaration body, or `null` when no such rule exists. */
function ruleBody(sheet: string, selector: string): string | null {
  const at = sheet.indexOf(`${selector} {`);
  if (at < 0) return null;
  const open = sheet.indexOf("{", at);
  const close = sheet.indexOf("}", open);
  if (open < 0 || close < 0) return null;
  return sheet.slice(open + 1, close);
}

/** A rule's declarations, normalised, with the prose comments in them dropped. */
function declarations(body: string | null): Set<string> {
  if (body === null) return new Set();
  return new Set(
    body
      .split(";")
      .map((d) => d.replace(/\/\*[\s\S]*?\*\//g, "").trim().replace(/\s+/g, " "))
      .filter(Boolean),
  );
}

/** Rewrite one rule's body with a declaration removed — the fixture arm's only move. */
function without(sheet: string, selector: string, declaration: string): string {
  const at = sheet.indexOf(`${selector} {`);
  if (at < 0) return sheet;
  const open = sheet.indexOf("{", at);
  const close = sheet.indexOf("}", open);
  const body = sheet.slice(open + 1, close);
  return `${sheet.slice(0, open + 1)}${body.replace(declaration, "")}${sheet.slice(close)}`;
}

/** Every rule the confirmation depends on, and what each must declare. */
const CONFIRM_RULES: Array<[keyof Sheets, string, string[]]> = [
  ["components", ".model-action-btn", ["white-space: nowrap", "flex: none"]],
  ["cockpit", ".row-confirm", ["white-space: nowrap", "flex: none"]],
  // The columns do not move (that much `cockpit.test.ts` already pins), so the wider
  // group leaves the 50px action cell. Which side it leaves on is this declaration:
  // aligned to the end, it spills towards the content it covers; aligned to the start
  // it spills out of the row altogether.
  ["cockpit", ".rant-col-actions", ["justify-content: flex-end"]],
];

function confirmViolations(sheets: Sheets, rules = CONFIRM_RULES): string[] {
  const out: string[] = [];
  for (const [sheet, selector, needs] of rules) {
    const got = declarations(ruleBody(sheets[sheet], selector));
    for (const need of needs) {
      if (!got.has(need)) out.push(`${selector} is missing \`${need}\``);
    }
  }
  return out;
}

describe("delete confirmation: layout constraints", () => {
  const real: Sheets = { components: componentsCss, cockpit: cockpitCss };

  it("行内动作按钮的标签不折行，也不许被压到文字宽度以下", () => {
    const modelBtn = CONFIRM_RULES.filter(([, selector]) => selector === ".model-action-btn");
    expect(confirmViolations(real, modelBtn)).toEqual([]);
  });

  it("确认区域同样不折行、不收缩，并从正文那一侧越出动作列", () => {
    const group = CONFIRM_RULES.filter(([, selector]) => selector !== ".model-action-btn");
    expect(confirmViolations(real, group)).toEqual([]);
  });

  it("任意一条约束被删掉，上面两条读数就报出来 —— 否则它们只是在读空气", () => {
    for (const [sheet, selector, needs] of CONFIRM_RULES) {
      for (const need of needs) {
        const broken: Sheets = { ...real, [sheet]: without(real[sheet], selector, need) };
        expect(confirmViolations(broken), `${selector} 少了 ${need} 应当被报出`).toContain(
          `${selector} is missing \`${need}\``,
        );
      }
    }
  });
});
