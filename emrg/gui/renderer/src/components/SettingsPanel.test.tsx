import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { SettingsPanel } from "./SettingsPanel";
import { I18nProvider } from "../lib/i18n";
import * as i18n from "../lib/i18n";

/**
 * SettingsPanel.test.tsx — Batch 5 slice 6：设置面板接线测试。
 * 模拟 window.emrg 的 getSettings/saveSettings/githubStatus/githubConnect/
 * githubDisconnect IPC，验证：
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
    githubStatus: fn("githubStatus", { authenticated: true, user: "argszero" }),
    githubConnect: fn("githubConnect", { ok: true, user: "argszero" }),
    githubDisconnect: fn("githubDisconnect", { ok: true }),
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
  } = {},
) {
  const { bridge, calls } = mockEmrg(over);
  render(
    <I18nProvider lang="en">
      <SettingsPanel
        version={props.version}
        evolutionCount={props.evolutionCount}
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
    expect(ids).toEqual(["model", "sandbox", "appearance", "shortcuts", "about"]);
    expect(screen.getByTestId("settings-body-model")).toBeTruthy();
    expect(screen.queryByTestId("settings-body-about")).toBeNull();
    // The two tabs the prototype does not have are gone, not hidden.
    expect(screen.queryByTestId("settings-tab-github")).toBeNull();
    expect(screen.queryByTestId("settings-tab-language")).toBeNull();
  });

  it("switches sections, and the dropped tabs' content is still reachable", async () => {
    setup();
    await screen.findByTestId("settings-body-model");
    // GitHub's connection UI now lives under about
    fireEvent.click(screen.getByTestId("settings-tab-about"));
    expect(screen.getByTestId("settings-body-about")).toBeTruthy();
    expect(screen.getByTestId("settings-body-github")).toBeTruthy();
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

  it("shows github status and connects/disconnects", async () => {
    const { calls } = setup();
    fireEvent.click(screen.getByTestId("settings-tab-about"));
    await waitFor(() =>
      expect(screen.getByTestId("github-status").textContent).toContain("argszero"),
    );
    fireEvent.change(screen.getByTestId("set-github-token"), { target: { value: "ghp_x" } });
    fireEvent.click(screen.getByTestId("github-connect-btn"));
    await waitFor(() => expect(calls.githubConnect.length).toBe(1));
    expect(calls.githubConnect[0][0]).toEqual({ token: "ghp_x" });
    fireEvent.click(screen.getByTestId("github-disconnect-btn"));
    await waitFor(() => expect(calls.githubDisconnect.length).toBe(1));
    await waitFor(() =>
      expect(screen.getByTestId("github-status").textContent).not.toContain("argszero"),
    );
  });

  /**
   * Issue #2113 — the device flow (daemon `github_connect_web` → main.js → preload
   * `githubConnectWeb`) and the dialog component were both complete, and nothing rendered the
   * dialog, so a pasted PAT was the only path. These two tests live at the seam that was
   * missing: they drive the panel, not the dialog with injected props, because a fake-injected
   * component test cannot fail when the wire is cut.
   */
  it("starts the GitHub device flow without a token and shows the code", async () => {
    const githubConnectWeb = vi
      .fn()
      .mockResolvedValue({ ok: true, code: "ABCD-1234", url: "https://github.com/login/device" });
    const openExternal = vi.fn().mockResolvedValue({ ok: true });
    setup({
      githubConnectWeb,
      openExternal,
      // not authenticated, or the poller below would close the dialog under the assertions
      githubStatus: vi.fn().mockResolvedValue({ authenticated: false, user: null }),
    });

    fireEvent.click(screen.getByTestId("settings-tab-about"));
    fireEvent.click(screen.getByTestId("github-device-btn"));

    await waitFor(() => expect(githubConnectWeb).toHaveBeenCalledTimes(1));
    await waitFor(() =>
      expect(screen.getByTestId("github-device-code").textContent).toBe("ABCD-1234"),
    );
    expect(screen.getByTestId("github-device-wait")).toBeTruthy();

    fireEvent.click(screen.getByTestId("github-device-open"));
    await waitFor(() =>
      expect(openExternal).toHaveBeenCalledWith({ url: "https://github.com/login/device" }),
    );

    // Dismiss closes it; no token was ever typed.
    fireEvent.click(screen.getByTestId("github-device-close"));
    await waitFor(() => expect(screen.queryByTestId("github-device-code")).toBeNull());
  });

  it("closes the device dialog once github_status reports authenticated", async () => {
    let authenticated = false;
    const githubStatus = vi
      .fn()
      .mockImplementation(async () => ({
        authenticated,
        user: authenticated ? "argszero" : null,
      }));
    const githubConnectWeb = vi
      .fn()
      .mockResolvedValue({ ok: true, code: "WXYZ-9876", url: "https://github.com/login/device" });
    setup({ githubStatus, githubConnectWeb });

    fireEvent.click(screen.getByTestId("settings-tab-about"));
    fireEvent.click(screen.getByTestId("github-device-btn"));
    await waitFor(() => expect(screen.getByTestId("github-device-code")).toBeTruthy());

    // The daemon never pushes a device-flow result: the panel has to poll.
    authenticated = true;
    await waitFor(
      () => expect(screen.queryByTestId("github-device-code")).toBeNull(),
      { timeout: 5000 },
    );
    expect(screen.getByTestId("github-status").textContent).toContain("argszero");
  });

  it("short-circuits the device flow when the daemon reports an existing login", async () => {
    const githubConnectWeb = vi
      .fn()
      .mockResolvedValue({ ok: true, user: "argszero", code: null, url: null, error: "already_authenticated" });
    setup({
      githubConnectWeb,
      // unauthenticated on mount, so only the short-circuit can put a user in the status row
      githubStatus: vi.fn().mockResolvedValue({ authenticated: false, user: null }),
    });

    fireEvent.click(screen.getByTestId("settings-tab-about"));
    fireEvent.click(screen.getByTestId("github-device-btn"));

    await waitFor(() =>
      expect(screen.getByTestId("github-status").textContent).toContain("argszero"),
    );
    expect(screen.queryByTestId("github-device-code")).toBeNull();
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

  // ── aitokenpool 账号登录（issue #2774）────────────────────
  const ATP_BASES = {
    default: "https://aitokenpool.args.fun",
    alternatives: ["https://atp-dev.shenbiai.net"],
  };
  const ATP_CODE = {
    ok: true,
    deviceCode: "dev-1",
    userCode: "ABCD-1234",
    verificationUri: "https://aitokenpool.args.fun/device",
    expiresIn: 900,
    interval: 1,
  };
  /** 没有正在用的 key —— 覆盖确认不参与的那些用例用它 */
  const EMPTY_SETTINGS = {
    apiKey: "",
    baseUrl: "",
    model: "",
    theme: "system",
    modelDetails: [],
  };

  async function atpReady(over: Record<string, unknown>) {
    setup({ atpBases: vi.fn().mockResolvedValue(ATP_BASES), ...over });
    await waitFor(() =>
      expect((screen.getByTestId("atp-base") as HTMLSelectElement).value).toBe(
        "https://aitokenpool.args.fun",
      ),
    );
  }

  it("starts the aitokenpool login at the default address and shows a copyable code", async () => {
    const atpDeviceStart = vi.fn().mockResolvedValue(ATP_CODE);
    const openExternal = vi.fn().mockResolvedValue({ ok: true });
    await atpReady({
      atpDeviceStart,
      openExternal,
      atpDevicePoll: vi.fn().mockResolvedValue({ status: "pending" }),
    });

    fireEvent.click(screen.getByTestId("atp-signin"));
    await waitFor(() =>
      expect(atpDeviceStart).toHaveBeenCalledWith({ base: "https://aitokenpool.args.fun" }),
    );
    await waitFor(() => expect(screen.getByTestId("atp-device-code").textContent).toBe("ABCD-1234"));
    expect(screen.getByTestId("atp-login-wait")).toBeTruthy();

    fireEvent.click(screen.getByTestId("atp-open"));
    await waitFor(() =>
      expect(openExternal).toHaveBeenCalledWith({ url: "https://aitokenpool.args.fun/device" }),
    );

    fireEvent.click(screen.getByTestId("atp-login-close"));
    await waitFor(() => expect(screen.queryByTestId("atp-device-code")).toBeNull());
  });

  it("writes the aitokenpool config once the probe passes and fills the three fields", async () => {
    const atpApply = vi.fn().mockResolvedValue({
      ok: true,
      model: "deepseek-flash",
      contextWindow: 200000,
      baseUrl: "https://aitokenpool.args.fun/v1",
    });
    await atpReady({
      getSettings: vi.fn().mockResolvedValue(EMPTY_SETTINGS),
      atpDeviceStart: vi.fn().mockResolvedValue(ATP_CODE),
      atpDevicePoll: vi.fn().mockResolvedValue({ status: "ok", apiKey: "atp-key", login: "argszero" }),
      atpApply,
    });

    fireEvent.click(screen.getByTestId("atp-signin"));
    await waitFor(() => expect(atpApply).toHaveBeenCalledTimes(1), { timeout: 5000 });
    expect(atpApply).toHaveBeenCalledWith({
      base: "https://aitokenpool.args.fun",
      apiKey: "atp-key",
    });

    await waitFor(() =>
      expect((screen.getByTestId("set-api-key") as HTMLInputElement).value).toBe("atp-key"),
    );
    expect((screen.getByTestId("set-base-url") as HTMLInputElement).value).toBe(
      "https://aitokenpool.args.fun/v1",
    );
    // 要求 9：对话框关掉，提示带 GitHub 用户名与就绪的模型名
    await waitFor(() => expect(screen.queryByTestId("atp-device-code")).toBeNull());
    const msg = screen.getByTestId("settings-msg").textContent || "";
    expect(msg).toContain("argszero");
    expect(msg).toContain("deepseek-flash");
    // 新模型出现在模型清单里，且没有第二条同名条目
    await waitFor(() => expect(screen.getByTestId("model-list").textContent).toContain("deepseek-flash"));
  });

  it("asks before replacing the key in use, and a cancel calls the write zero times", async () => {
    const atpApply = vi.fn().mockResolvedValue({ ok: true, model: "deepseek-flash", baseUrl: "x" });
    await atpReady({
      // 默认 mock 的 getSettings 带回 sk-test：正在用的 key 非空
      atpDeviceStart: vi.fn().mockResolvedValue(ATP_CODE),
      atpDevicePoll: vi.fn().mockResolvedValue({ status: "ok", apiKey: "atp-key", login: "argszero" }),
      atpApply,
    });

    fireEvent.click(screen.getByTestId("atp-signin"));
    await waitFor(() => expect(screen.getByTestId("confirm-ok")).toBeTruthy(), { timeout: 5000 });
    fireEvent.click(screen.getByTestId("confirm-cancel"));

    // 验收 2 的原话：数调用次数，不是「文件内容没变」
    await waitFor(() => expect(screen.queryByTestId("confirm-ok")).toBeNull());
    expect(atpApply).toHaveBeenCalledTimes(0);
    expect(screen.queryByTestId("atp-device-code")).toBeNull();
  });

  it("replaces the key in use once the overwrite is confirmed", async () => {
    const atpApply = vi.fn().mockResolvedValue({
      ok: true,
      model: "deepseek-flash",
      baseUrl: "https://aitokenpool.args.fun/v1",
    });
    await atpReady({
      atpDeviceStart: vi.fn().mockResolvedValue(ATP_CODE),
      atpDevicePoll: vi.fn().mockResolvedValue({ status: "ok", apiKey: "atp-key", login: "argszero" }),
      atpApply,
    });

    fireEvent.click(screen.getByTestId("atp-signin"));
    await waitFor(() => expect(screen.getByTestId("confirm-ok")).toBeTruthy(), { timeout: 5000 });
    fireEvent.click(screen.getByTestId("confirm-ok"));
    await waitFor(() => expect(atpApply).toHaveBeenCalledTimes(1), { timeout: 5000 });
    expect(atpApply).toHaveBeenCalledWith({
      base: "https://aitokenpool.args.fun",
      apiKey: "atp-key",
    });
  });

  it("a slow_down is invisible: the interval moves and the dialog keeps waiting", async () => {
    let polls = 0;
    const atpDevicePoll = vi.fn().mockImplementation(async () => {
      polls += 1;
      if (polls === 1) return { status: "slow_down", interval: 1 };
      return { status: "ok", apiKey: "atp-key", login: "argszero" };
    });
    const atpApply = vi.fn().mockResolvedValue({
      ok: true,
      model: "deepseek-flash",
      baseUrl: "https://aitokenpool.args.fun/v1",
    });
    await atpReady({
      getSettings: vi.fn().mockResolvedValue(EMPTY_SETTINGS),
      atpDeviceStart: vi.fn().mockResolvedValue(ATP_CODE),
      atpDevicePoll,
      atpApply,
    });

    fireEvent.click(screen.getByTestId("atp-signin"));
    await waitFor(() => expect(atpDevicePoll).toHaveBeenCalled(), { timeout: 5000 });
    // 429 不给用户看：没有错误行，对话框还在等
    expect(screen.queryByTestId("atp-login-error")).toBeNull();
    await waitFor(() => expect(atpApply).toHaveBeenCalledTimes(1), { timeout: 6000 });
    expect(screen.queryByTestId("atp-login-error")).toBeNull();
  });

  it("says GitHub login is off when the address answers 503", async () => {
    await atpReady({
      atpDeviceStart: vi.fn().mockResolvedValue({ ok: false, error: "not_enabled", status: 503 }),
    });
    fireEvent.click(screen.getByTestId("atp-signin"));
    await waitFor(() =>
      expect(screen.getByTestId("settings-msg").textContent).toContain("not enabled at this address"),
    );
    expect(screen.queryByTestId("atp-device-code")).toBeNull();
  });

  it("says the code expired and what to do when the server answers 410", async () => {
    await atpReady({
      atpDeviceStart: vi.fn().mockResolvedValue(ATP_CODE),
      atpDevicePoll: vi.fn().mockResolvedValue({ status: "expired", httpStatus: 410 }),
    });
    fireEvent.click(screen.getByTestId("atp-signin"));
    await waitFor(() => expect(screen.getByTestId("atp-login-error")).toBeTruthy(), { timeout: 5000 });
    expect(screen.getByTestId("atp-login-error").textContent).toContain("expired");
  });

  it("says the authorization was denied when the server answers 403", async () => {
    await atpReady({
      atpDeviceStart: vi.fn().mockResolvedValue(ATP_CODE),
      atpDevicePoll: vi.fn().mockResolvedValue({ status: "denied", httpStatus: 403 }),
    });
    fireEvent.click(screen.getByTestId("atp-signin"));
    await waitFor(() => expect(screen.getByTestId("atp-login-error")).toBeTruthy(), { timeout: 5000 });
    expect(screen.getByTestId("atp-login-error").textContent).toContain("denied");
  });

  it("names the address it could not reach instead of saying it failed", async () => {
    await atpReady({
      atpDeviceStart: vi.fn().mockResolvedValue({ ok: false, error: "unreachable" }),
    });
    fireEvent.click(screen.getByTestId("atp-signin"));
    await waitFor(() =>
      expect(screen.getByTestId("settings-msg").textContent).toContain("aitokenpool.args.fun"),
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
    expect(line.textContent).toContain("Not checked yet");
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
          { ipc: "updateEnabled", section: "update", field: "enabled", kind: "bool", tab: "about", default: true, value: true },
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
    // 关于页：自动更新开关 + 那句"检查间隔不可配"
    fireEvent.click(screen.getByTestId("settings-tab-about"));
    expect((screen.getByTestId("set-field-updateEnabled") as HTMLInputElement).checked).toBe(true);
    expect(screen.getByTestId("settings-update-interval-note").textContent).toContain("5 minutes");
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
});
