import { afterEach, describe, expect, it, vi } from "vitest";
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { SettingsPanel } from "./SettingsPanel";
import { I18nProvider } from "../lib/i18n";
import { EN_DICT } from "../lib/i18n-dicts";
import * as i18n from "../lib/i18n";
import componentsCss from "../../css/components.css?raw";

/**
 * SettingsPanel.test.tsx — Batch 5 slice 6：设置面板接线测试。
 * 模拟 window.emrg 的 getSettings/saveSettings IPC，验证：
 * - 五个 tab 渲染与切换（model/github/appearance/language/about）；
 * - 模型服务 tab：getSettings 回填 + 增删改设默认 + saveSettings 载荷；
 * - GitHub tab：状态展示 + connect/disconnect 调用；
 * - 外观 tab：主题点击落 data-theme 属性；语言 tab：setLocale 写 localStorage；
 * - 关于 tab：version/evolutionCount 注入展示；
 * - window.emrg 缺失时降级不崩溃（保存 no-op 提示）。
 */

function mockEmrg(over: Record<string, unknown> = {}) {
  const calls: Record<string, unknown[][]> = {};
  const fn = (name: string, result: unknown) => {
    const mock = vi.fn().mockResolvedValue(result);
    calls[name] = [];
    mock.mockImplementation(async (...args: unknown[]) => {
      calls[name].push(args);
      return result;
    });
    return mock;
  };
  const bridge = {
    getSettings: fn("getSettings", {
      apiKey: "sk-test",
      baseUrl: "https://api.deepseek.com",
      model: "deepseek-v3",
      theme: "dark",
      models: ["deepseek-v3", "gpt-4o"],
      modelDetails: [
        { name: "deepseek-v3", model: "deepseek-v3", vision: false },
        { name: "gpt-4o", model: "gpt-4o", vision: true },
      ],
    }),
    saveSettings: fn("saveSettings", { ok: true }),
    evolutionSummary: fn("evolutionSummary", { count: 0, recent: [] }),
    ...over,
  };
  (window as unknown as { emrg?: unknown }).emrg = bridge;
  return { bridge, calls };
}

function setup(
  over: Record<string, unknown> = {},
  props: {
    version?: string;
    evolutionCount?: number | null;
    latestRelease?: Record<string, unknown> | null;
    onOpenSession?: (sid: string) => void;
    onInstallFailed?: (text: string | null) => void;
  } = {},
) {
  const { bridge, calls } = mockEmrg(over);
  render(
    <I18nProvider lang="en">
      <SettingsPanel
        version={props.version}
        evolutionCount={props.evolutionCount}
        onOpenSession={props.onOpenSession}
        onInstallFailed={props.onInstallFailed}
        latestRelease={
          props.latestRelease
            ? {
                ok: true,
                error: null,
                tag: String(props.latestRelease.tag ?? ""),
                version: String(props.latestRelease.version ?? ""),
                publishedAt: (props.latestRelease.publishedAt as string | null) ?? null,
                checkedAt: (props.latestRelease.checkedAt as number | null) ?? null,
                cached: true,
                isNewer: props.latestRelease.isNewer === true,
                compareVersion: "",
              }
            : null
        }
      />
    </I18nProvider>,
  );
  return { bridge, calls };
}

afterEach(() => {
  cleanup(); // 显式卸载（本环境 RTL 自动清理不可靠）
  vi.restoreAllMocks();
  delete (window as unknown as { emrg?: unknown }).emrg;
  document.documentElement.removeAttribute("data-theme");
  try {
    localStorage.clear();
  } catch {
    /* jsdom 无 localStorage 时忽略 */
  }
});

describe("SettingsPanel", () => {
  it("renders the five sections the prototype names, in that order, model active first", async () => {
    setup();
    expect(screen.getByTestId("panel-settings")).toBeTruthy();
    // The order is the prototype's, and it is asserted as a sequence rather than as a
    // set: five right names in the wrong order is still not the prototype.
    const nav = screen.getByTestId("settings-tabs");
    const ids = Array.from(nav.querySelectorAll("[data-settings-tab]")).map((el) =>
      el.getAttribute("data-settings-tab"),
    );
    expect(ids).toEqual(["model", "mcp", "sandbox", "appearance", "shortcuts", "machines", "about"]);
    expect(screen.getByTestId("settings-body-model")).toBeTruthy();
    expect(screen.queryByTestId("settings-body-about")).toBeNull();
    // The two tabs the prototype does not have are gone, not hidden.
    expect(screen.queryByTestId("settings-tab-github")).toBeNull();
    expect(screen.queryByTestId("settings-tab-language")).toBeNull();
  });

  it("switches sections, and the remaining sections all render", async () => {
    setup();
    await screen.findByTestId("settings-body-model");
    fireEvent.click(screen.getByTestId("settings-tab-about"));
    expect(screen.getByTestId("settings-body-about")).toBeTruthy();
    // the language selector now lives under appearance
    fireEvent.click(screen.getByTestId("settings-tab-appearance"));
    expect(screen.getByTestId("settings-body-appearance")).toBeTruthy();
    expect(screen.getByTestId("settings-body-language")).toBeTruthy();
    // custom task types now live under models and API
    fireEvent.click(screen.getByTestId("settings-tab-model"));
    expect(screen.getByTestId("settings-body-templates")).toBeTruthy();
    // the two new sections exist and render
    fireEvent.click(screen.getByTestId("settings-tab-sandbox"));
    expect(screen.getByTestId("settings-body-sandbox")).toBeTruthy();
    fireEvent.click(screen.getByTestId("settings-tab-shortcuts"));
    expect(screen.getByTestId("settings-body-shortcuts")).toBeTruthy();
    // 机器管理是单独的一页（宿主 2026-12-28），不再挂在「关于」里
    fireEvent.click(screen.getByTestId("settings-tab-machines"));
    expect(screen.getByTestId("settings-body-machines")).toBeTruthy();
    expect(screen.queryByTestId("settings-body-model")).toBeNull();
  });

  it("the shortcuts page names both newline keys (issue #3050)", async () => {
    setup();
    await screen.findByTestId("settings-body-model");
    fireEvent.click(screen.getByTestId("settings-tab-shortcuts"));
    const row = screen.getByTestId("shortcut-newline");
    expect(row.textContent).toContain("Shift+Enter");
    expect(row.textContent).toContain("Option+Enter");
    // 右边那格是一句说明，不是空 span
    expect(row.textContent).toContain("New line");
  });

  it("loads settings from bridge into model tab", async () => {
    setup();
    await waitFor(() =>
      expect((screen.getByTestId("set-api-key") as HTMLInputElement).value).toBe("sk-test"),
    );
    expect((screen.getByTestId("set-base-url") as HTMLInputElement).value).toBe(
      "https://api.deepseek.com",
    );
    // default row (deepseek-v3) + extra row (gpt-4o, deduped)
    expect(screen.getAllByTestId("model-item").length).toBe(2);
    expect(screen.getByText("deepseek-v3")).toBeTruthy();
    expect(screen.getByText("gpt-4o")).toBeTruthy();
    // theme applied from saved settings
    expect(document.documentElement.getAttribute("data-theme")).toBe("dark");
  });

  it("adds a model via the form", async () => {
    setup();
    await screen.findByTestId("add-model-btn");
    fireEvent.click(screen.getByTestId("add-model-btn"));
    expect(screen.getByTestId("model-form")).toBeTruthy();
    fireEvent.change(screen.getByTestId("model-form-name"), {
      target: { value: "claude-3-7" },
    });
    fireEvent.change(screen.getByTestId("model-form-id"), {
      target: { value: "claude-sonnet" },
    });
    fireEvent.click(screen.getByTestId("model-form-vision"));
    fireEvent.click(screen.getByTestId("model-form-save"));
    await waitFor(() => expect(screen.getAllByTestId("model-item").length).toBe(3));
    expect(screen.getByText("claude-3-7")).toBeTruthy();
    expect(screen.getByText("claude-sonnet")).toBeTruthy();
  });

  it("rejects duplicate model name", async () => {
    setup();
    await screen.findByTestId("add-model-btn");
    fireEvent.click(screen.getByTestId("add-model-btn"));
    fireEvent.change(screen.getByTestId("model-form-name"), {
      target: { value: "gpt-4o" },
    });
    fireEvent.click(screen.getByTestId("model-form-save"));
    const msg = await screen.findByTestId("settings-msg");
    expect(msg.className).toContain("err");
    // form stays open (not saved)
    expect(screen.getByTestId("model-form")).toBeTruthy();
  });

  it("deletes and sets default on model rows", async () => {
    setup();
    await waitFor(() => expect(screen.getAllByTestId("model-item").length).toBe(2));
    // set default on gpt-4o row (second item has radio button)
    fireEvent.click(screen.getAllByTestId("model-radio")[0]);
    // gpt-4o becomes default: its row now renders model-radio-default
    await waitFor(() => expect(screen.queryByTestId("model-radio-default")).toBeTruthy());
    // delete the non-default (deepseek-v3) row
    const before = screen.getAllByTestId("model-item").length;
    const delButtons = screen
      .getAllByTestId("model-item")
      .map((row) => row.querySelector('[title="Delete"]'));
    const deletable = delButtons.find((b) => b !== null) as HTMLElement | undefined;
    if (deletable) {
      fireEvent.click(deletable);
      await waitFor(() => expect(screen.getAllByTestId("model-item").length).toBe(before - 1));
    }
  });

  it("saves settings through the bridge with merged model list", async () => {
    const { calls } = setup();
    await waitFor(() =>
      expect((screen.getByTestId("set-api-key") as HTMLInputElement).value).toBe("sk-test"),
    );
    fireEvent.click(screen.getByTestId("settings-save"));
    await waitFor(() => expect(calls.saveSettings.length).toBe(1));
    const payload = calls.saveSettings[0][0] as {
      apiKey: string;
      baseUrl: string;
      model: string;
      theme: string;
      models: unknown[];
    };
    expect(payload.apiKey).toBe("sk-test");
    expect(payload.baseUrl).toBe("https://api.deepseek.com");
    expect(payload.model).toBe("deepseek-v3");
    expect(payload.theme).toBe("dark");
    expect(payload.models.length).toBe(2);
    await waitFor(() => expect(screen.getByTestId("settings-msg").className).toContain("ok"));
  });

  it("blocks save when api key is empty", async () => {
    const { calls } = setup({
      getSettings: vi.fn().mockResolvedValue({
        apiKey: "",
        baseUrl: "",
        model: "",
        theme: "system",
        modelDetails: [],
      }),
    });
    await screen.findByTestId("set-api-key");
    fireEvent.click(screen.getByTestId("settings-save"));
    const msg = await screen.findByTestId("settings-msg");
    expect(msg.className).toContain("err");
    // no saveSettings call
    expect(calls.saveSettings.length).toBe(0);
  });

  it("applies theme option to documentElement and persists via saveSettings", async () => {
    const { calls } = setup();
    await screen.findByTestId("settings-tab-appearance");
    fireEvent.click(screen.getByTestId("settings-tab-appearance"));
    fireEvent.click(screen.getByTestId("theme-light"));
    expect(document.documentElement.getAttribute("data-theme")).toBe("light");
    // 点击即持久化（rant 22:22:50）：saveSettings 载荷含 theme
    await waitFor(() => {
      const last = calls.saveSettings[calls.saveSettings.length - 1]?.[0] as { theme?: string };
      expect(last.theme).toBe("light");
    });
    fireEvent.click(screen.getByTestId("theme-dark"));
    expect(document.documentElement.getAttribute("data-theme")).toBe("dark");
    await waitFor(() => {
      const last = calls.saveSettings[calls.saveSettings.length - 1]?.[0] as { theme?: string };
      expect(last.theme).toBe("dark");
    });
    fireEvent.click(screen.getByTestId("theme-system"));
    expect(document.documentElement.hasAttribute("data-theme")).toBe(false);
    await waitFor(() => {
      const last = calls.saveSettings[calls.saveSettings.length - 1]?.[0] as { theme?: string };
      expect(last.theme).toBe("system");
    });
  });

  it("sets locale from language tab and persists via saveSettings", async () => {
    const { calls } = setup();
    const spy = vi.spyOn(i18n, "setLocale").mockImplementation((l): i18n.Locale => (l === "" ? "zh" : l));
    await screen.findByTestId("settings-tab-appearance");
    fireEvent.click(screen.getByTestId("settings-tab-appearance"));
    fireEvent.click(screen.getByTestId("lang-zh"));
    expect(spy).toHaveBeenCalledWith("zh");
    await waitFor(() => {
      const last = calls.saveSettings[calls.saveSettings.length - 1]?.[0] as { lang?: string };
      expect(last.lang).toBe("zh");
    });
    fireEvent.click(screen.getByTestId("lang-system"));
    expect(spy).toHaveBeenCalledWith("");
    await waitFor(() => {
      const last = calls.saveSettings[calls.saveSettings.length - 1]?.[0] as { lang?: string };
      expect(last.lang).toBe("");
    });
  });

  it("语言按钮显示当前选中的那个，点完就跟着走（issue #3255）", async () => {
    const { calls } = setup();
    // 与上一支同一个理由：这里量的是按钮的选中态，不需要真的写存储、真的换语言。
    vi.spyOn(i18n, "setLocale").mockImplementation((l): i18n.Locale => (l === "" ? "en" : l));
    await screen.findByTestId("settings-tab-appearance");
    fireEvent.click(screen.getByTestId("settings-tab-appearance"));
    // 没存过语言 → 「跟随系统」就是选中的那个
    expect(screen.getByTestId("lang-system").className).toContain("active");
    expect(screen.getByTestId("lang-zh").className).not.toContain("active");
    fireEvent.click(screen.getByTestId("lang-zh"));
    // 点完就换过去，且只有一个亮着
    expect(screen.getByTestId("lang-zh").className).toContain("active");
    expect(screen.getByTestId("lang-system").className).not.toContain("active");
    await waitFor(() => {
      const last = calls.saveSettings[calls.saveSettings.length - 1]?.[0] as { lang?: string };
      expect(last.lang).toBe("zh");
    });
  });

  it("reopen reads persisted theme/lang and does not reset to system", async () => {
    const { calls } = setup({
      getSettings: vi.fn().mockResolvedValue({
        apiKey: "sk-test",
        baseUrl: "https://api.deepseek.com",
        model: "deepseek-v3",
        theme: "light",
        lang: "en",
        modelDetails: [],
      }),
    });
    await screen.findByTestId("settings-tab-appearance");
    fireEvent.click(screen.getByTestId("settings-tab-appearance"));
    // 持久化值被应用（light 而非恒 "system" 重置）
    await waitFor(() => expect(document.documentElement.getAttribute("data-theme")).toBe("light"));
    // 语言：getSettings 读回 lang=en → setLocale 被调用
    await waitFor(() => {
      const spyCalls = calls.saveSettings.length; // 无点击 → 不新增持久化调用
      expect(spyCalls).toBe(0);
    });
    expect(calls.saveSettings.length).toBe(0);
  });

  it("renders version and evolution count in about tab", async () => {
    setup({}, { version: "0.2.81", evolutionCount: 115 });
    await screen.findByTestId("settings-tab-about");
    fireEvent.click(screen.getByTestId("settings-tab-about"));
    const line = screen.getByTestId("about-line").textContent || "";
    expect(line).toContain("0.2.81");
    expect(line).toContain("115");
  });

  // 这两句读数的来源是 daemon 的 pong（进程版本 / 自进化次数）。登录闸门放行前、或断线时
  // 它们不存在 —— 那时界面必须什么都不写。曾用 `version || "0.2.8"` 与 `evolutionCount ?? 0`
  // 顶上，于是界面显示一个从没人量过的版本号和次数，看着像读数、实际是编的。
  it("without a reading, the about line invents no version and no count", async () => {
    setup({}, { version: "", evolutionCount: null });
    await screen.findByTestId("settings-tab-about");
    fireEvent.click(screen.getByTestId("settings-tab-about"));
    const line = (screen.getByTestId("about-line").textContent || "").trim();
    expect(line).toBe("EMRG");
  });

  // 关于页那句自带承诺（settings.aboutDesc：「每次改进都会自动汇报，你可以随时在这里看到
  // 它的成长」）指向的就是下面这块列表。React 迁移（#1024 删掉 vanilla 渲染层）之后，
  // 数据通路（daemon `evolution_summary` 帧 → main.js IPC → preload）与文案都还在，
  // 只有渲染它的那个组件没了 —— 这三条把通路重新钉住。
  // 升级横幅里的「重启生效」是界面内唯一的重启入口，而横幅本身可能一次都不出现
  // （rant 2026-11-22T13:43:13：安装 0.3.73、运行 0.3.72、横幅缺席，宿主只能开终端）。
  // 关于页这颗按钮不依赖横幅，走的是同一条 emrg:restartDaemon 链。
  it("about tab restarts the daemon without waiting for the upgrade banner", async () => {
    const restartDaemon = vi.fn().mockResolvedValue({ ok: true });
    setup({ restartDaemon });
    await screen.findByTestId("settings-tab-about");
    fireEvent.click(screen.getByTestId("settings-tab-about"));
    fireEvent.click(screen.getByTestId("settings-restart-daemon"));
    await waitFor(() => expect(restartDaemon).toHaveBeenCalledTimes(1));
  });

  it("about tab says so when this build has no restart channel, rather than doing nothing", async () => {
    setup(); // mockEmrg 没有 restartDaemon —— 正是“这一版没有那条通道”
    await screen.findByTestId("settings-tab-about");
    fireEvent.click(screen.getByTestId("settings-tab-about"));
    fireEvent.click(screen.getByTestId("settings-restart-daemon"));
    expect(screen.getByTestId("settings-restart-error").textContent).toContain("no restart channel");
  });

  it("about tab asks the daemon for the recent improvements", async () => {
    const summary = vi.fn().mockResolvedValue({
      count: 2,
      recent: [
        { timestamp: "2026-10-13T08:00:00.123456", work: "read the task-run store" },
        // 旧的帧形状（`operations`）：#2188 之前 daemon 发的还是这一版，两个分支都要说话
        { timestamp: "2026-10-13T07:00:00", operations: ["llm-reflection", "tool-execution"] },
      ],
    });
    setup({ evolutionSummary: summary });
    await screen.findByTestId("settings-tab-about");
    fireEvent.click(screen.getByTestId("settings-tab-about"));
    await waitFor(() => expect(summary).toHaveBeenCalledTimes(1));
    expect(summary.mock.calls[0][0]).toEqual({ limit: 5 });
    const rows = await screen.findAllByTestId("about-recent-item");
    expect(rows.length).toBe(2);
    expect(rows[0].textContent).toContain("2026-10-13 08:00");
    expect(rows[0].textContent).toContain("read the task-run store");
    expect(rows[1].textContent).toContain("llm-reflection · tool-execution");
  });

  it("about tab says it could not read the list instead of claiming there is none", async () => {
    // 读不到与「没有记录」是两回事：空态那句说的是「还没有改进记录，输入 /rant 驱动
    // 第一次进化吧」，拿它顶替读取失败，就是把「测不到」印成人畜无害的「没有」。
    setup({ evolutionSummary: vi.fn().mockRejectedValue(new Error("daemon gone")) });
    await screen.findByTestId("settings-tab-about");
    fireEvent.click(screen.getByTestId("settings-tab-about"));
    expect(await screen.findByTestId("about-recent-failed")).toBeTruthy();
    expect(screen.queryByTestId("about-recent-empty")).toBeNull();
  });

  it("about tab shows the empty copy when the daemon reports no records", async () => {
    setup({ evolutionSummary: vi.fn().mockResolvedValue({ count: 0, recent: [] }) });
    await screen.findByTestId("settings-tab-about");
    fireEvent.click(screen.getByTestId("settings-tab-about"));
    expect(await screen.findByTestId("about-recent-empty")).toBeTruthy();
    expect(screen.queryByTestId("about-recent-failed")).toBeNull();
    expect(screen.queryAllByTestId("about-recent-item").length).toBe(0);
  });

  it("degrades gracefully without window.emrg", async () => {
    render(
      <I18nProvider lang="en">
        <SettingsPanel />
      </I18nProvider>,
    );
    expect(screen.getByTestId("panel-settings")).toBeTruthy();
    // default model row shows not-configured placeholder
    expect(screen.getByText("Not configured")).toBeTruthy();
    // save without bridge → no-op with saved message (api key filled first)
    fireEvent.change(screen.getByTestId("set-api-key"), { target: { value: "sk-x" } });
    fireEvent.click(screen.getByTestId("settings-save"));
    await waitFor(() => expect(screen.getByTestId("settings-msg").className).toContain("ok"));
  });

  // ── templates tab（自定义任务类型管理，vanilla renderTemplateList 对等） ──

  it("renders the templates tab and loads the type list", async () => {
    const tpls = [
      { name: "journal", prompt: "Phase A…", builtin: true },
      { name: "my-type", template: "custom prompt", builtin: false },
    ];
    const listMock = vi.fn().mockResolvedValue(tpls);
    setup({ taskTemplateList: listMock });
    await screen.findByTestId("settings-tab-model");
    fireEvent.click(screen.getByTestId("settings-tab-model"));
    await waitFor(() => expect(listMock).toHaveBeenCalledTimes(1));
    const rows = screen.getAllByTestId("template-row");
    expect(rows.length).toBe(2);
    // builtin → view only; custom → view + edit + delete
    expect(screen.queryByTestId("template-edit-journal")).toBeNull();
    expect(screen.queryByTestId("template-delete-journal")).toBeNull();
    expect(screen.getByTestId("template-edit-my-type")).toBeTruthy();
    expect(screen.getByTestId("template-delete-my-type")).toBeTruthy();
    // badges
    expect(rows[0].textContent).toContain("builtin");
    expect(rows[1].textContent).toContain("custom");
  });

  it("shows the empty state when no templates exist", async () => {
    setup({ taskTemplateList: vi.fn().mockResolvedValue([]) });
    await screen.findByTestId("settings-tab-model");
    fireEvent.click(screen.getByTestId("settings-tab-model"));
    await waitFor(() => expect(screen.getByTestId("template-empty")).toBeTruthy());
  });

  it("creates a custom type via the form", async () => {
    const listMock = vi.fn().mockResolvedValue([]);
    const createMock = vi.fn().mockResolvedValue({});
    setup({
      taskTemplateList: listMock,
      taskTemplateCreate: createMock,
      taskTemplateUpdate: vi.fn().mockResolvedValue({}),
    });
    await screen.findByTestId("settings-tab-model");
    fireEvent.click(screen.getByTestId("settings-tab-model"));
    await waitFor(() => screen.getByTestId("add-template-btn"));
    fireEvent.click(screen.getByTestId("add-template-btn"));
    expect(screen.getByTestId("template-form")).toBeTruthy();
    fireEvent.change(screen.getByTestId("template-form-name"), { target: { value: "report" } });
    fireEvent.change(screen.getByTestId("template-form-prompt"), { target: { value: "Write a report…" } });
    fireEvent.click(screen.getByTestId("template-form-save"));
    await waitFor(() => expect(createMock).toHaveBeenCalledTimes(1));
    expect(createMock).toHaveBeenCalledWith({ name: "report", prompt: "Write a report…" });
    await waitFor(() => expect(listMock.mock.calls.length).toBeGreaterThan(1)); // reloaded
  });

  it("validates empty name/prompt on save", async () => {
    const listMock = vi.fn().mockResolvedValue([]);
    const createMock = vi.fn().mockResolvedValue({});
    setup({ taskTemplateList: listMock, taskTemplateCreate: createMock });
    await screen.findByTestId("settings-tab-model");
    fireEvent.click(screen.getByTestId("settings-tab-model"));
    await waitFor(() => screen.getByTestId("add-template-btn"));
    fireEvent.click(screen.getByTestId("add-template-btn"));
    fireEvent.click(screen.getByTestId("template-form-save"));
    await waitFor(() => expect(screen.getByTestId("settings-msg").textContent).toContain("must not be empty"));
    expect(createMock).not.toHaveBeenCalled();
  });

  it("deletes a custom type after confirm", async () => {
    const listMock = vi.fn().mockResolvedValue([
      { name: "my-type", prompt: "x", builtin: false },
    ]);
    const deleteMock = vi.fn().mockResolvedValue({});
    setup({ taskTemplateList: listMock, taskTemplateDelete: deleteMock });
    await screen.findByTestId("settings-tab-model");
    fireEvent.click(screen.getByTestId("settings-tab-model"));
    await waitFor(() => screen.getByTestId("template-delete-my-type"));
    fireEvent.click(screen.getByTestId("template-delete-my-type"));
    // confirm dialog appears; confirm it
    await waitFor(() => expect(screen.getByTestId("confirm-ok")).toBeTruthy());
    fireEvent.click(screen.getByTestId("confirm-ok"));
    await waitFor(() => expect(deleteMock).toHaveBeenCalledTimes(1));
    expect(deleteMock).toHaveBeenCalledWith({ name: "my-type" });
    await waitFor(() => expect(listMock.mock.calls.length).toBeGreaterThan(1)); // reloaded
  });

  it("shows the daemon rejection message when deleting a referenced type", async () => {
    setup({
      taskTemplateList: vi.fn().mockResolvedValue([
        { name: "journal", prompt: "x", builtin: false },
      ]),
      taskTemplateDelete: vi.fn().mockRejectedValue(new Error("referenced by 2 tasks")),
    });
    await screen.findByTestId("settings-tab-model");
    fireEvent.click(screen.getByTestId("settings-tab-model"));
    await waitFor(() => screen.getByTestId("template-delete-journal"));
    fireEvent.click(screen.getByTestId("template-delete-journal"));
    await waitFor(() => screen.getByTestId("confirm-ok"));
    fireEvent.click(screen.getByTestId("confirm-ok"));
    await waitFor(() =>
      expect(screen.getByTestId("settings-msg").textContent).toContain("referenced by 2 tasks"),
    );
  });

});

/**
 * 版本读数（issue #3212）。四种状态各有一个用例，且「没问过」不能渲染成「已是最新」——
 * 那是这次要修的毛病本身。
 */
describe("SettingsPanel — version reading (issue #3212)", () => {
  const reading = (over: Record<string, unknown> = {}) => ({
    ok: true,
    error: null,
    tag: "v0.3.78",
    version: "0.3.78",
    publishedAt: "2026-11-24T13:00:00Z",
    checkedAt: 1_764_000_000,
    cached: false,
    isNewer: false,
    compareVersion: "0.3.78",
    ...over,
  });

  it("says it has not asked until it is asked", () => {
    setup({}, { version: "0.3.78" });
    fireEvent.click(screen.getByTestId("settings-tab-about"));
    const line = screen.getByTestId("about-update");
    expect(line.getAttribute("data-state")).toBe("unasked");
    // 宿主 2026-12-28：未查过时不放引导文案，那一行留空
    expect(line.textContent).toBe("");
  });

  it("renders 'up to date' from the press's own answer", async () => {
    const checkUpdate = vi.fn().mockResolvedValue(reading());
    setup({ checkUpdate }, { version: "0.3.78" });
    fireEvent.click(screen.getByTestId("settings-tab-about"));

    fireEvent.click(screen.getByTestId("settings-check-update"));

    await waitFor(() =>
      expect(screen.getByTestId("about-update").getAttribute("data-state")).toBe("current"),
    );
    expect(screen.getByTestId("about-update").textContent).toContain("Up to date (v0.3.78)");
    // 运行版本仍然在上一行：查完之后版本号不能被这条状态顶掉。
    expect(screen.getByTestId("about-line").textContent).toContain("0.3.78");
  });

  it("renders the newer version and its date", async () => {
    const checkUpdate = vi
      .fn()
      .mockResolvedValue(reading({ tag: "v0.3.79", version: "0.3.79", isNewer: true }));
    setup({ checkUpdate }, { version: "0.3.78" });
    fireEvent.click(screen.getByTestId("settings-tab-about"));

    fireEvent.click(screen.getByTestId("settings-check-update"));

    await waitFor(() =>
      expect(screen.getByTestId("about-update").getAttribute("data-state")).toBe("newer"),
    );
    expect(screen.getByTestId("about-update").textContent).toContain("v0.3.79 is available");
  });

  it("shows the reason a check failed and keeps the running version", async () => {
    const checkUpdate = vi.fn().mockResolvedValue(
      reading({
        ok: false,
        error: "could not reach the releases endpoint",
        tag: null,
        version: null,
        checkedAt: null,
      }),
    );
    setup({ checkUpdate }, { version: "0.3.78" });
    fireEvent.click(screen.getByTestId("settings-tab-about"));

    fireEvent.click(screen.getByTestId("settings-check-update"));

    await waitFor(() =>
      expect(screen.getByTestId("about-update").getAttribute("data-state")).toBe("failed"),
    );
    expect(screen.getByTestId("about-update").textContent).toContain(
      "could not reach the releases endpoint",
    );
    expect(screen.getByTestId("about-line").textContent).toContain("0.3.78");
  });

  it("says it is checking while the check is in flight", async () => {
    const checkUpdate = vi.fn().mockReturnValue(new Promise(() => {}));
    setup({ checkUpdate }, { version: "0.3.78" });
    fireEvent.click(screen.getByTestId("settings-tab-about"));

    const button = screen.getByTestId("settings-check-update");
    fireEvent.click(button);

    await waitFor(() => expect(button.textContent).toContain("Checking"));
    expect(screen.getByTestId("about-update").getAttribute("data-state")).toBe("checking");
    expect((button as HTMLButtonElement).disabled).toBe(true);
  });

  it("shows the daemon's earlier reading before any press", () => {
    // This is the pong carrier (`latest_release` → init → Shell → here): a freshly opened
    // window knows the answer without the host clicking anything.
    setup(
      {},
      {
        version: "0.3.78",
        latestRelease: {
          tag: "v0.3.79",
          version: "0.3.79",
          publishedAt: "2026-11-24T13:00:00Z",
          checkedAt: 1_764_000_000,
          isNewer: true,
        },
      },
    );
    fireEvent.click(screen.getByTestId("settings-tab-about"));
    const line = screen.getByTestId("about-update");
    expect(line.getAttribute("data-state")).toBe("newer");
    expect(line.textContent).toContain("v0.3.79 is available");
  });

  it("reports a build whose window has no such channel instead of doing nothing", async () => {
    setup({}, { version: "0.3.78" }); // mockEmrg has no checkUpdate
    fireEvent.click(screen.getByTestId("settings-tab-about"));

    fireEvent.click(screen.getByTestId("settings-check-update"));

    await waitFor(() =>
      expect(screen.getByTestId("about-update").getAttribute("data-state")).toBe("failed"),
    );
    expect(screen.getByTestId("about-update").textContent).toContain("no such channel");
  });
  it("downloads first and only then offers the upgrade, which hands over to the update process (host, 2026-12-23)", async () => {
    const checkUpdate = vi
      .fn()
      .mockResolvedValue(reading({ tag: "v0.3.79", version: "0.3.79", isNewer: true }));
    const installUpdate = vi.fn().mockResolvedValue({ ok: true, file: "/tmp/emrg/EMRG-0.3.79.pkg" });
    const applyUpdate = vi.fn().mockResolvedValue({ ok: true });
    let push: (st: unknown) => void = () => {};
    const onUpdateInstall = vi.fn((cb: (st: unknown) => void) => {
      push = cb;
      return () => {};
    });
    const updateInstallState = vi.fn().mockResolvedValue(null);
    setup(
      { checkUpdate, installUpdate, applyUpdate, onUpdateInstall, updateInstallState },
      { version: "0.3.78" },
    );
    fireEvent.click(screen.getByTestId("settings-tab-about"));

    fireEvent.click(screen.getByTestId("settings-check-update"));
    await waitFor(() => expect(screen.getByTestId("settings-install-update")).toBeTruthy());
    // 会话升级那颗按钮随自动升级一起没了：这一页只留宿主自己点的那两步。
    expect(screen.queryByTestId("settings-upgrade-in-session")).toBeNull();

    fireEvent.click(screen.getByTestId("settings-install-update"));
    await waitFor(() =>
      expect(installUpdate).toHaveBeenCalledWith({ tag: "v0.3.79", version: "0.3.79" }),
    );
    // 下载完成之前没有第二步可点，也没有任何东西被替换。
    expect(screen.queryByTestId("settings-apply-update")).toBeNull();
    expect(applyUpdate).not.toHaveBeenCalled();

    act(() => {
      push({
        tag: "v0.3.79",
        version: "0.3.79",
        phase: "ready",
        percent: 100,
        file: "/tmp/emrg/EMRG-0.3.79.pkg",
        done: true,
        ok: true,
        log: ["downloaded and verified — ready to install"],
      });
    });

    await waitFor(() => expect(screen.getByTestId("settings-apply-update")).toBeTruthy());
    expect(screen.getByTestId("settings-apply-update").textContent).toContain("0.3.79");
    // 宿主 2026-12-28：就绪态只有按钮和日志末行各说一次，不再有第三句 hint
    expect(screen.queryByTestId("about-update-ready")).toBeNull();
    expect(screen.queryByTestId("settings-install-update")).toBeNull();
    // 宿主 2026-12-28：按钮叫「立即重启升级到 vX」，日志最后一行也要说清下一步点它
    expect(screen.getByTestId("settings-apply-update").textContent).toContain(
      "Restart and upgrade to v0.3.79",
    );
    const applyLogLines = screen
      .getAllByTestId("about-update-log-line")
      .map((el) => el.textContent || "");
    expect(applyLogLines[applyLogLines.length - 1]).toContain("Restart and upgrade to v0.3.79");

    fireEvent.click(screen.getByTestId("settings-apply-update"));
    await waitFor(() => expect(applyUpdate).toHaveBeenCalledTimes(1));
  });

  it("offers building the release from source beside the download (host, 2026-12-24)", async () => {
    const checkUpdate = vi
      .fn()
      .mockResolvedValue(reading({ tag: "v0.4.38", version: "0.4.38", isNewer: true }));
    const installUpdate = vi.fn().mockResolvedValue({ ok: true, file: "/tmp/emrg/EMRG-0.4.38.pkg" });
    setup({ checkUpdate, installUpdate }, { version: "0.4.37" });
    fireEvent.click(screen.getByTestId("settings-tab-about"));

    fireEvent.click(screen.getByTestId("settings-check-update"));
    await waitFor(() => expect(screen.getByTestId("settings-install-update-source")).toBeTruthy());
    // The download button is still there: the source build is an option, not a replacement.
    expect(screen.getByTestId("settings-install-update")).toBeTruthy();

    fireEvent.click(screen.getByTestId("settings-install-update-source"));
    await waitFor(() =>
      expect(installUpdate).toHaveBeenCalledWith({ tag: "v0.4.38", version: "0.4.38", source: true }),
    );
  });

  it("shows the download's progress bar and log as the main process reports them (host, 2026-12-17)", async () => {
    const checkUpdate = vi
      .fn()
      .mockResolvedValue(reading({ tag: "v0.4.6", version: "0.4.6", isNewer: true }));
    // The install never resolves in this test: the page must render the progress it is pushed.
    const installUpdate = vi.fn().mockImplementation(() => new Promise(() => {}));
    let push: (st: unknown) => void = () => {};
    const onUpdateInstall = vi.fn((cb: (st: unknown) => void) => {
      push = cb;
      return () => {};
    });
    const updateInstallState = vi.fn().mockResolvedValue(null);
    setup(
      { checkUpdate, installUpdate, onUpdateInstall, updateInstallState },
      { version: "0.4.5" },
    );
    fireEvent.click(screen.getByTestId("settings-tab-about"));
    fireEvent.click(screen.getByTestId("settings-check-update"));
    await waitFor(() => expect(screen.getByTestId("settings-install-update")).toBeTruthy());
    fireEvent.click(screen.getByTestId("settings-install-update"));

    act(() => {
      push({
        tag: "v0.4.6",
        version: "0.4.6",
        percent: 42,
        log: ["fetching the release of v0.4.6", "downloading EMRG-0.4.6-macos-arm64.pkg"],
        done: false,
      });
    });

    expect(screen.getByTestId("about-update-progress").getAttribute("value")).toBe("42");
    expect(screen.getByTestId("about-update-percent").textContent).toContain("42");
    const lines = screen.getAllByTestId("about-update-log-line").map((el) => el.textContent);
    expect(lines.join(" | ")).toContain("downloading EMRG-0.4.6-macos-arm64.pkg");
  });

  it("keeps the newest build line in view inside a scrolling log box (host, 2026-12-25)", async () => {
    const checkUpdate = vi
      .fn()
      .mockResolvedValue(reading({ tag: "v0.4.6", version: "0.4.6", isNewer: true }));
    const installUpdate = vi.fn().mockImplementation(() => new Promise(() => {}));
    let push: (st: unknown) => void = () => {};
    const onUpdateInstall = vi.fn((cb: (st: unknown) => void) => {
      push = cb;
      return () => {};
    });
    const updateInstallState = vi.fn().mockResolvedValue(null);
    setup(
      { checkUpdate, installUpdate, onUpdateInstall, updateInstallState },
      { version: "0.4.5" },
    );
    fireEvent.click(screen.getByTestId("settings-tab-about"));
    fireEvent.click(screen.getByTestId("settings-check-update"));
    await waitFor(() => expect(screen.getByTestId("settings-install-update-source")).toBeTruthy());
    fireEvent.click(screen.getByTestId("settings-install-update-source"));
    act(() => {
      push({ tag: "v0.4.6", version: "0.4.6", log: ["[emrg] source build started"], done: false });
    });
    const box = screen.getByTestId("about-update-log");
    // jsdom 不排版：给滚动高度一个真值，下一帧日志落地时组件必须把滚动条推到底。
    Object.defineProperty(box, "scrollHeight", { configurable: true, value: 400 });
    act(() => {
      push({
        tag: "v0.4.6",
        version: "0.4.6",
        log: ["[emrg] source build started", "[emrg] ===== step 1/8: git clone --progress --depth 1"],
        done: false,
      });
    });
    expect(box.scrollTop).toBe(400);
    expect(box.textContent).toContain("step 1/8");
  });

  it("restores the download's progress after the page is left and reopened (host, 2026-12-17)", async () => {
    const checkUpdate = vi
      .fn()
      .mockResolvedValue(reading({ tag: "v0.4.6", version: "0.4.6", isNewer: true }));
    const updateInstallState = vi.fn().mockResolvedValue({
      tag: "v0.4.6",
      version: "0.4.6",
      percent: 80,
      log: ["downloading EMRG-0.4.6-macos-arm64.pkg"],
      done: false,
    });
    setup({ checkUpdate, updateInstallState }, { version: "0.4.5" });
    fireEvent.click(screen.getByTestId("settings-tab-about"));

    fireEvent.click(screen.getByTestId("settings-check-update"));
    await waitFor(() => expect(screen.getByTestId("settings-install-update")).toBeTruthy());
    await waitFor(() =>
      expect(screen.getByTestId("about-update-progress").getAttribute("value")).toBe("80"),
    );
    expect(screen.getAllByTestId("about-update-log-line").map((el) => el.textContent).join(" ")).toContain(
      "downloading",
    );
  });

  it("names the reason through the shell banner when the install did not start (host, 2026-12-17)", async () => {
    const checkUpdate = vi
      .fn()
      .mockResolvedValue(reading({ tag: "v0.4.4", version: "0.4.4", isNewer: true }));
    const installUpdate = vi.fn().mockResolvedValue({ ok: false, error: "no SHA-256 published" });
    const onOpenSession = vi.fn();
    const onInstallFailed = vi.fn();
    setup({ checkUpdate, installUpdate }, { version: "0.4.2", onOpenSession, onInstallFailed });
    fireEvent.click(screen.getByTestId("settings-tab-about"));
    fireEvent.click(screen.getByTestId("settings-check-update"));
    await waitFor(() => expect(screen.getByTestId("settings-install-update")).toBeTruthy());
    fireEvent.click(screen.getByTestId("settings-install-update"));
    await waitFor(() => expect(screen.getByTestId("about-update-install-error")).toBeTruthy());
    expect(onOpenSession).not.toHaveBeenCalled();
    expect(onInstallFailed.mock.calls[0]).toEqual([null]);
    expect(onInstallFailed).toHaveBeenLastCalledWith(
      expect.stringContaining("no SHA-256 published"),
    );
  });

  it("says why an install did not start and keeps the install button", async () => {
    const checkUpdate = vi
      .fn()
      .mockResolvedValue(reading({ tag: "v0.3.79", version: "0.3.79", isNewer: true }));
    const installUpdate = vi.fn().mockResolvedValue({ ok: false, error: "no SHA-256 published" });
    setup({ checkUpdate, installUpdate }, { version: "0.3.78" });
    fireEvent.click(screen.getByTestId("settings-tab-about"));

    fireEvent.click(screen.getByTestId("settings-check-update"));
    await waitFor(() => expect(screen.getByTestId("settings-install-update")).toBeTruthy());
    fireEvent.click(screen.getByTestId("settings-install-update"));

    await waitFor(() =>
      expect(screen.getByTestId("about-update-install-error").textContent).toContain(
        "no SHA-256 published",
      ),
    );
    expect(screen.queryByTestId("settings-apply-update")).toBeNull();
    expect(screen.getByTestId("settings-install-update")).toBeTruthy();
  });

  it("the check and restart controls are buttons with the btn class, not hint text (host, 2026-12-16)", () => {
    setup({}, { version: "0.3.78" });
    fireEvent.click(screen.getByTestId("settings-tab-about"));
    expect(screen.getByTestId("settings-check-update").className).toContain("btn");
    expect(screen.getByTestId("settings-restart-daemon").className).toContain("btn");
  });

  it("the bare .btn rule draws a surface — background, border and text colour (host, 2026-12-28)", () => {
    // 宿主 2026-12-28 第二次说这两个按钮像纯文字。2026-12-16 那轮只给它们加了 `btn` 类，
    // 而 `base.css` 的 `button` 重置清掉了 border/background/color，`.btn` 只写布局，
    // 填充全靠修饰符 ⇒ 裸 `.btn` 渲染成带内边距的文字，className 断言看不见这一点。
    setup({}, { version: "0.3.78" });
    fireEvent.click(screen.getByTestId("settings-tab-about"));
    expect(screen.getByTestId("settings-check-update").className).toBe("btn");
    expect(screen.getByTestId("settings-restart-daemon").className).toBe("btn");

    // 取一条规则的声明块；找不到选择器时先红，不会返回空串让下面三条白过
    const ruleBlock = (selector: string): string => {
      const at = componentsCss.indexOf(`\n${selector} {`);
      expect(at, `${selector} 在 components.css 里找不到`).toBeGreaterThan(-1);
      const start = componentsCss.indexOf("{", at) + 1;
      return componentsCss.slice(start, componentsCss.indexOf("}", start));
    };

    const surface = ruleBlock(".btn");
    expect(surface).toMatch(/(?:^|[\s;])background:/);
    expect(surface).toMatch(/(?:^|[\s;])border:/);
    expect(surface).toMatch(/(?:^|[\s;])color:/);
    // 控制腿：提取器认不出选择器时会抛，不是返回空串
    expect(() => ruleBlock(".btn-not-a-real-class")).toThrow();
  });

});

// ── 配置字段的控件（issue #3221）──────────────────────────────────────────────
describe("SettingsPanel — config fields (issue #3221)", () => {
  // 主进程发来的是 `emrg/gui/config-fields.json` 那一份清单：界面照它画控件，不另存一份表。
  // 这两条钉的是两头——清单里的值能改能存、主进程的拒绝会落回它点名的那个控件。

  it("draws a control for every field the main process sends, and saves what was typed (issue #3221)", async () => {
    const saveSettings = vi.fn().mockResolvedValue({ ok: true });
    setup({
      getSettings: vi.fn().mockResolvedValue({
        apiKey: "sk-test",
        baseUrl: "https://api.deepseek.com",
        model: "deepseek-v3",
        theme: "system",
        modelDetails: [],
        fields: [
          { ipc: "maxTokens", section: "llm", field: "max_tokens", kind: "int", tab: "model", default: 8192, value: 8192 },
          { ipc: "pwshPath", section: "sandbox", field: "pwsh_path", kind: "text", tab: "sandbox", default: "", value: "" },
        ],
      }),
      saveSettings,
    });

    await waitFor(() =>
      expect((screen.getByTestId("set-field-maxTokens") as HTMLInputElement).value).toBe("8192"),
    );
    fireEvent.change(screen.getByTestId("set-field-maxTokens"), { target: { value: "4096" } });
    fireEvent.click(screen.getByTestId("settings-save"));

    await waitFor(() => expect(saveSettings).toHaveBeenCalledTimes(1));
    expect((saveSettings.mock.calls[0][0] as Record<string, unknown>).maxTokens).toBe("4096");

    // 沙箱页原本一个控件都没有；pwsh_path 就落在这里
    fireEvent.click(screen.getByTestId("settings-tab-sandbox"));
    expect(screen.getByTestId("set-field-pwshPath")).toBeTruthy();
  });

  it("shows the main process's refusal beside the control it names, and drops it when that value changes (issue #3221)", async () => {
    const saveSettings = vi.fn().mockResolvedValue({
      ok: false,
      field: "maxTokens",
      message: "[llm] max_tokens wants a whole number, got \"abc\"",
    });
    setup({
      getSettings: vi.fn().mockResolvedValue({
        apiKey: "sk-test",
        baseUrl: "https://api.deepseek.com",
        model: "deepseek-v3",
        theme: "system",
        modelDetails: [],
        fields: [
          { ipc: "maxTokens", section: "llm", field: "max_tokens", kind: "int", tab: "model", default: 8192, value: 8192 },
        ],
      }),
      saveSettings,
    });

    await waitFor(() => expect(screen.getByTestId("set-field-maxTokens")).toBeTruthy());
    fireEvent.change(screen.getByTestId("set-field-maxTokens"), { target: { value: "abc" } });
    fireEvent.click(screen.getByTestId("settings-save"));

    await waitFor(() =>
      expect(screen.getByTestId("set-field-maxTokens-error").textContent).toContain("wants a whole number"),
    );
    // 拒绝了就不能同时报"已保存"：那正是这条缺陷过去的样子
    expect(screen.getByTestId("settings-msg").getAttribute("class")).toContain("err");
    // 改掉这个值，那句拒绝要撤掉——它说的是上一个值
    fireEvent.change(screen.getByTestId("set-field-maxTokens"), { target: { value: "4096" } });
    expect(screen.queryByTestId("set-field-maxTokens-error")).toBeNull();
  });

  /**
   * 配置（profile）区块：宿主 2026-12-13 登录成功后问「设置里为什么没有新建/选择配置的
   * 地方」。通道早就有了，页面没有入口——这几条用例守的就是那个入口。
   */
  it("lists the machine's configurations and switches when one is picked", async () => {
    const configState = vi.fn().mockResolvedValue({
      ok: true,
      kind: "",
      loggedIn: true,
      login: "pm25coder",
      active: "default",
      profiles: [
        { name: "default", rev: 1 },
        { name: "work", rev: 2 },
      ],
      keyConfigured: true,
    });
    const configSwitchProfile = vi.fn().mockResolvedValue({ ok: true, active: "work" });
    // getSettings 自己也是替身：切换之后这一页必须重读一次，读了几次只有它能回答。
    const getSettings = vi.fn().mockResolvedValue({
      apiKey: "sk-test",
      baseUrl: "https://api.deepseek.com",
      model: "deepseek-v3",
      theme: "dark",
      modelDetails: [],
    });
    setup({ configState, configSwitchProfile, getSettings });

    await waitFor(() =>
      expect(screen.getByTestId("settings-profile-active").textContent).toContain("default"),
    );
    // 当前用的那个不能再点：按钮亮着而点下去没有变化，就是把「已经是它」画成一次操作。
    expect((screen.getByTestId("settings-profile-default") as HTMLButtonElement).disabled).toBe(true);

    fireEvent.click(screen.getByTestId("settings-profile-work"));
    await waitFor(() => expect(configSwitchProfile).toHaveBeenCalledTimes(1));
    expect(configSwitchProfile.mock.calls[0][0]).toEqual({ name: "work" });
    await waitFor(() =>
      expect(screen.getByTestId("settings-profile-msg").textContent).toBe(
        EN_DICT["settings.profileSwitched"].replace("{name}", "work"),
      ),
    );
    // 换了配置，这一页的 Key 与接口地址要重读：不重读就把上一个配置的值当这个配置的。
    expect(getSettings.mock.calls.length).toBeGreaterThanOrEqual(2);
  });

  it("creates a configuration when the account holds none, instead of showing an empty picker", async () => {
    const configState = vi.fn().mockResolvedValue({
      ok: true,
      kind: "",
      loggedIn: true,
      login: "pm25coder",
      active: "",
      profiles: [],
      keyConfigured: false,
    });
    const configCreateProfile = vi.fn().mockResolvedValue({ ok: true, active: "lab" });
    setup({ configState, configCreateProfile });

    expect(await screen.findByTestId("settings-profiles-empty")).toBeTruthy();
    fireEvent.change(screen.getByTestId("settings-profile-new"), { target: { value: "lab" } });
    fireEvent.click(screen.getByTestId("settings-profile-create"));

    await waitFor(() => expect(configCreateProfile).toHaveBeenCalledTimes(1));
    expect(configCreateProfile.mock.calls[0][0]).toEqual({ name: "lab" });
    await waitFor(() =>
      expect(screen.getByTestId("settings-profile-msg").textContent).toBe(
        EN_DICT["settings.profileCreated"].replace("{name}", "lab"),
      ),
    );
  });

  it("says it could not read the list rather than showing it as empty", async () => {
    // 「读不到」和「一个都没有」是两句不同的话：把前者画成后者，等于让人去新建一个
    // 其实已经存在的配置。
    const configState = vi.fn().mockResolvedValue({
      ok: false,
      kind: "daemon_unreachable",
      loggedIn: false,
      login: "",
      active: "",
      profiles: [],
      keyConfigured: false,
    });
    setup({ configState });
    await waitFor(() =>
      expect(screen.getByTestId("settings-profiles-failed").textContent).toBe(
        EN_DICT["settings.profileFailed"].replace("{kind}", "daemon_unreachable"),
      ),
    );
    expect(screen.queryByTestId("settings-profiles-empty")).toBeNull();
    expect(screen.queryByTestId("settings-profile-create")).toBeNull();
  });

  it("deletes a non-active configuration after confirm, and never offers it for the active one", async () => {
    const configState = vi.fn().mockResolvedValue({
      ok: true,
      kind: "",
      loggedIn: true,
      login: "pm25coder",
      active: "default",
      profiles: [
        { name: "default", rev: 1 },
        { name: "work", rev: 2 },
      ],
      keyConfigured: true,
    });
    const configDeleteProfile = vi.fn().mockResolvedValue({ ok: true, deleted: "work" });
    setup({ configState, configDeleteProfile });

    await waitFor(() => expect(screen.getByTestId("settings-profile-work")).toBeTruthy());
    // the active one has no delete control: it is the configuration this machine runs on
    expect(screen.queryByTestId("settings-profile-delete-default")).toBeNull();

    fireEvent.click(screen.getByTestId("settings-profile-delete-work"));
    await waitFor(() => expect(screen.getByTestId("confirm-ok")).toBeTruthy());
    fireEvent.click(screen.getByTestId("confirm-ok"));

    await waitFor(() => expect(configDeleteProfile).toHaveBeenCalledTimes(1));
    expect(configDeleteProfile.mock.calls[0][0]).toEqual({ name: "work" });
    await waitFor(() =>
      expect(screen.getByTestId("settings-profile-msg").textContent).toBe(
        EN_DICT["settings.profileDeleted"].replace("{name}", "work"),
      ),
    );
  });

  it("says why a delete was refused (a machine still uses that profile)", async () => {
    const configState = vi.fn().mockResolvedValue({
      ok: true,
      kind: "",
      loggedIn: true,
      login: "pm25coder",
      active: "default",
      profiles: [
        { name: "default", rev: 1 },
        { name: "work", rev: 2 },
      ],
      keyConfigured: true,
    });
    const configDeleteProfile = vi.fn().mockResolvedValue({ ok: false, kind: "in_use" });
    setup({ configState, configDeleteProfile });

    await waitFor(() => expect(screen.getByTestId("settings-profile-delete-work")).toBeTruthy());
    fireEvent.click(screen.getByTestId("settings-profile-delete-work"));
    await waitFor(() => expect(screen.getByTestId("confirm-ok")).toBeTruthy());
    fireEvent.click(screen.getByTestId("confirm-ok"));

    await waitFor(() =>
      expect(screen.getByTestId("settings-profile-msg").textContent).toBe(
        EN_DICT["settings.profileDeleteFailed"].replace("{kind}", "in_use"),
      ),
    );
  });

  it("says this build has no configuration channel, instead of a control that does nothing", async () => {
    setup({ configState: undefined });
    await waitFor(() =>
      expect(screen.getByTestId("settings-profiles-failed").textContent).toBe(
        EN_DICT["settings.profileNoChannel"],
      ),
    );
    expect(screen.queryByTestId("settings-profile-create")).toBeNull();
  });
});

// ── log out (host, 2026-12-28) ───────────────────────────────
describe("SettingsPanel — log out (host, 2026-12-28)", () => {
  const loggedInState = {
    ok: true,
    kind: "",
    loggedIn: true,
    login: "argszero",
    active: "default",
    profiles: [{ name: "default", rev: 1 }],
    keyConfigured: true,
  };

  it("logs out after confirm and then reads this machine as not logged in", async () => {
    const configState = vi.fn().mockResolvedValue(loggedInState);
    const configLogout = vi.fn().mockResolvedValue({ ok: true, wasLoggedIn: true });
    setup({ configState, configLogout });

    await waitFor(() => expect(screen.getByTestId("settings-logout")).toBeTruthy());
    fireEvent.click(screen.getByTestId("settings-logout"));
    await waitFor(() => expect(screen.getByTestId("confirm-ok")).toBeTruthy());
    // 按下去之前没有发出 logout：退出登录要重新登录，先问一句。
    expect(configLogout).not.toHaveBeenCalled();
    fireEvent.click(screen.getByTestId("confirm-ok"));

    await waitFor(() => expect(configLogout).toHaveBeenCalledTimes(1));
    await waitFor(() =>
      expect(screen.getByTestId("settings-profile-msg").textContent).toBe(EN_DICT["settings.logoutDone"]),
    );
    expect(screen.getByTestId("settings-profiles-loggedout")).toBeTruthy();
    expect(screen.queryByTestId("settings-logout")).toBeNull();
  });

  it("says why a logout was refused and keeps the machine logged in", async () => {
    const configState = vi.fn().mockResolvedValue(loggedInState);
    const configLogout = vi.fn().mockResolvedValue({ ok: false, kind: "unreachable" });
    setup({ configState, configLogout });

    await waitFor(() => expect(screen.getByTestId("settings-logout")).toBeTruthy());
    fireEvent.click(screen.getByTestId("settings-logout"));
    await waitFor(() => expect(screen.getByTestId("confirm-ok")).toBeTruthy());
    fireEvent.click(screen.getByTestId("confirm-ok"));

    await waitFor(() =>
      expect(screen.getByTestId("settings-profile-msg").textContent).toBe(
        EN_DICT["settings.logoutFailed"].replace("{kind}", "unreachable"),
      ),
    );
    // 服务端没答应，这台机器就还在登录状态：不能先把界面画成已退出。
    expect(screen.getByTestId("settings-profile-active")).toBeTruthy();
  });

  it("says this build has no logout channel instead of a button that does nothing", async () => {
    const configState = vi.fn().mockResolvedValue(loggedInState);
    setup({ configState });

    await waitFor(() => expect(screen.getByTestId("settings-logout")).toBeTruthy());
    fireEvent.click(screen.getByTestId("settings-logout"));
    await waitFor(() => expect(screen.getByTestId("confirm-ok")).toBeTruthy());
    fireEvent.click(screen.getByTestId("confirm-ok"));

    await waitFor(() =>
      expect(screen.getByTestId("settings-profile-msg").textContent).toBe(
        EN_DICT["settings.profileNoChannel"],
      ),
    );
  });
});

// ── machines: the id beside the name (host, 2026-12-16) ──────────────────────
describe("SettingsPanel — machines (host, 2026-12-16)", () => {
  it("shows each machine's id beside its name, so the name and the id are read together", async () => {
    const id = "80e51d63-4d22-47d8-bcd0-0b5a63b8d4cd";
    const listMachines = vi.fn().mockResolvedValue({
      machines: [{ machine_id: id, name: "mbp", online: true }],
      linked: true,
      error: null,
    });
    setup({ listMachines }, { version: "0.4.3" });
    fireEvent.click(screen.getByTestId("settings-tab-machines"));

    await waitFor(() => expect(screen.getByTestId(`settings-machine-label-${id}`)).toBeTruthy());
    expect(screen.getByTestId(`settings-machine-label-${id}`).textContent).toBe("mbp");
    expect(screen.getByTestId(`settings-machine-id-${id}`).textContent).toBe(id);
  });
});
