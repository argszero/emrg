import { beforeEach, describe, expect, it, vi } from "vitest";
import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { createRef } from "react";
import { I18nProvider } from "../lib/i18n";
import { TerminalPanel, INPUT_CHUNK_BYTES, type TerminalPanelHandle } from "./TerminalPanel";
import type { TerminalInfo } from "../lib/daemonBridge";

/**
 * TerminalPanel.test.tsx — 会话终端面板（docs/20261225-终端.html §02）。
 *
 * xterm 在 jsdom 里没有画布可画，所以 `@xterm/xterm` 与 `@xterm/addon-fit` 都换成一个
 * 会记账的假终端：它记下写进去的数据、被 reset 几次、`onData` 交出来的那个回调——测试
 * 因此断言的是「面板把什么写给了终端」，而不是终端画成了什么样。
 *
 * 桥也换成一份假的：这一层要证的是面板说了什么命令（list / open / attach / rename /
 * close / input），不是 daemon 怎么应答。
 */

const xt = vi.hoisted(() => ({
  writes: [] as unknown[],
  resets: 0,
  disposed: 0,
  onData: null as ((data: string) => void) | null,
}));

vi.mock("@xterm/xterm", () => {
  class FakeTerminal {
    cols = 80;
    rows = 24;
    loadAddon(): void {
      /* the fit addon is a stub here */
    }
    open(): void {
      /* no canvas in jsdom */
    }
    onData(cb: (data: string) => void): { dispose: () => void } {
      xt.onData = cb;
      return { dispose: () => undefined };
    }
    write(data: unknown): void {
      xt.writes.push(data);
    }
    reset(): void {
      xt.resets += 1;
    }
    resize(c: number, r: number): void {
      this.cols = c;
      this.rows = r;
    }
    dispose(): void {
      xt.disposed += 1;
    }
  }
  return { Terminal: FakeTerminal };
});

vi.mock("@xterm/addon-fit", () => ({
  FitAddon: class {
    fit(): void {
      /* nothing to measure */
    }
  },
}));

const h = vi.hoisted(() => ({
  bridge: {
    terminalList: vi.fn(),
    terminalOpen: vi.fn(),
    terminalAttach: vi.fn(),
    terminalRename: vi.fn(),
    terminalClose: vi.fn(),
    terminalInput: vi.fn(),
    terminalResize: vi.fn(),
    onTerminal: vi.fn(),
  },
  listeners: [] as ((evt: unknown) => void)[],
}));

vi.mock("./DaemonBridgeProvider", () => ({
  useDaemonBridge: () => ({ bridge: h.bridge, transcript: {} }),
}));

const INFO = (id: string, title = "bash"): TerminalInfo => ({
  terminal_id: id,
  title,
  cols: 80,
  rows: 24,
  alive: true,
  exit_code: null,
});

const replyOf = (id: string, over: Record<string, unknown> = {}) => ({
  terminal_id: id,
  title: "bash",
  cols: 80,
  rows: 24,
  alive: true,
  exit_code: null,
  replay: "",
  ...over,
});

/** 假终端写进去的是字节；测试把它读回字符串。 */
function textOf(data: unknown): string {
  if (typeof data === "string") return data;
  const bytes = data as Uint8Array;
  return Array.from(bytes)
    .map((b) => String.fromCharCode(b))
    .join("");
}

function setup() {
  const ref = createRef<TerminalPanelHandle>();
  const onHeight = vi.fn();
  const onCollapse = vi.fn();
  render(
    <I18nProvider lang="en">
      <TerminalPanel ref={ref} sid="s1" height={260} onHeight={onHeight} onCollapse={onCollapse} />
    </I18nProvider>,
  );
  return { ref, onHeight, onCollapse };
}

/** 挂载那次 `terminal_list` 的应答，再等它落地。 */
function listOf(...infos: TerminalInfo[]) {
  h.bridge.terminalList.mockResolvedValue(infos);
}

beforeEach(() => {
  xt.writes.length = 0;
  xt.resets = 0;
  xt.disposed = 0;
  xt.onData = null;
  h.listeners.length = 0;
  h.bridge.terminalList.mockReset().mockResolvedValue([]);
  h.bridge.terminalOpen.mockReset();
  h.bridge.terminalAttach.mockReset().mockResolvedValue(replyOf("t1"));
  h.bridge.terminalRename.mockReset().mockResolvedValue(true);
  h.bridge.terminalClose.mockReset().mockResolvedValue(true);
  h.bridge.terminalInput.mockReset().mockResolvedValue(undefined);
  h.bridge.terminalResize.mockReset().mockResolvedValue(undefined);
  h.bridge.onTerminal.mockReset().mockImplementation((cb: (evt: unknown) => void) => {
    h.listeners.push(cb);
    return () => undefined;
  });
});

describe("TerminalPanel", () => {
  it("没有终端时给空状态，宿主与终端都还没被开出来", async () => {
    listOf();
    setup();
    await waitFor(() => expect(h.bridge.terminalList).toHaveBeenCalledWith("s1"));
    expect(screen.getByTestId("terminal-empty")).toBeInTheDocument();
    expect(screen.getByTestId("terminal-empty-open")).toBeInTheDocument();
    expect(screen.queryAllByTestId("terminal-tab")).toHaveLength(0);
    expect(h.bridge.terminalAttach).not.toHaveBeenCalled();
  });

  it("点「+ 开一个」：先 terminal_open 再 terminal_attach，标签出现", async () => {
    listOf();
    h.bridge.terminalOpen.mockResolvedValue(INFO("t1"));
    h.bridge.terminalAttach.mockResolvedValue(replyOf("t1"));
    setup();
    await waitFor(() => expect(screen.getByTestId("terminal-empty-open")).toBeInTheDocument());

    fireEvent.click(screen.getByTestId("terminal-empty-open"));

    await waitFor(() => expect(h.bridge.terminalOpen).toHaveBeenCalledTimes(1));
    expect(h.bridge.terminalOpen).toHaveBeenCalledWith("s1", { cols: 80, rows: 24 });
    await waitFor(() => expect(h.bridge.terminalAttach).toHaveBeenCalledWith("s1", "t1"));
    await waitFor(() => expect(screen.getAllByTestId("terminal-tab")).toHaveLength(1));
    expect(screen.queryByTestId("terminal-empty")).toBeNull();
  });

  it("挂载：列出这个会话的终端，接上活着的那条，回放写进终端", async () => {
    listOf(INFO("t1"));
    h.bridge.terminalAttach.mockResolvedValue(replyOf("t1", { replay: btoa("hi") }));
    setup();
    await waitFor(() => expect(h.bridge.terminalAttach).toHaveBeenCalledWith("s1", "t1"));
    await waitFor(() => expect(screen.getAllByTestId("terminal-tab")).toHaveLength(1));
    expect(xt.writes.map(textOf).join("")).toContain("hi");
  });

  it("点另一个标签就再 attach 一次：输出只认当前那个", async () => {
    listOf(INFO("t1"), INFO("t2", "zsh"));
    h.bridge.terminalAttach.mockImplementation(async (_sid: string, id: string) => replyOf(id));
    setup();
    await waitFor(() => expect(h.bridge.terminalAttach).toHaveBeenCalledWith("s1", "t1"));
    const tabs = screen.getAllByTestId("terminal-tab");
    expect(tabs).toHaveLength(2);

    fireEvent.click(tabs[1]);

    await waitFor(() => expect(h.bridge.terminalAttach).toHaveBeenLastCalledWith("s1", "t2"));
    // 换过去之后，写给别的终端的输出不该落在这个终端上
    xt.writes.length = 0;
    act(() => {
      for (const cb of h.listeners) {
        cb({ type: "terminal_output", terminal_id: "t1", data: btoa("for-t1") });
      }
    });
    expect(xt.writes.map(textOf).join("")).not.toContain("for-t1");
    act(() => {
      for (const cb of h.listeners) {
        cb({ type: "terminal_output", terminal_id: "t2", data: btoa("for-t2") });
      }
    });
    expect(xt.writes.map(textOf).join("")).toContain("for-t2");
  });

  it("双击标签改名：terminal_rename，标题截到 64 字", async () => {
    listOf(INFO("t1"));
    setup();
    await waitFor(() => expect(screen.getAllByTestId("terminal-tab")).toHaveLength(1));

    fireEvent.doubleClick(screen.getAllByTestId("terminal-tab")[0]);
    const input = screen.getByTestId("terminal-tab-input");
    fireEvent.change(input, { target: { value: "b".repeat(80) } });
    fireEvent.keyDown(input, { key: "Enter" });

    await waitFor(() => expect(h.bridge.terminalRename).toHaveBeenCalledTimes(1));
    const [, id, title] = h.bridge.terminalRename.mock.calls[0];
    expect(id).toBe("t1");
    expect(title).toHaveLength(64);
  });

  it("还活着的标签点 ×：先问，确认之后才 terminal_close", async () => {
    listOf(INFO("t1"));
    setup();
    await waitFor(() => expect(screen.getAllByTestId("terminal-tab")).toHaveLength(1));

    fireEvent.click(screen.getByTestId("terminal-tab-close"));

    await waitFor(() => expect(screen.getByTestId("confirm-dialog")).toBeInTheDocument());
    expect(h.bridge.terminalClose).not.toHaveBeenCalled();

    fireEvent.click(screen.getByTestId("confirm-ok"));

    await waitFor(() => expect(h.bridge.terminalClose).toHaveBeenCalledWith("s1", "t1"));
  });

  it("已经退出的标签点 ×：不再问，直接关", async () => {
    listOf({ ...INFO("t1"), alive: false, exit_code: 0 });
    setup();
    await waitFor(() => expect(screen.getAllByTestId("terminal-tab")).toHaveLength(1));

    fireEvent.click(screen.getByTestId("terminal-tab-close"));

    await waitFor(() => expect(h.bridge.terminalClose).toHaveBeenCalledWith("s1", "t1"));
    expect(screen.queryByTestId("confirm-dialog")).toBeNull();
  });

  it("terminal_output 写给终端，terminal_exit 把标签标成已退出", async () => {
    listOf(INFO("t1"));
    setup();
    await waitFor(() => expect(screen.getAllByTestId("terminal-tab")).toHaveLength(1));

    act(() => {
      for (const cb of h.listeners) {
        cb({ type: "terminal_output", terminal_id: "t1", data: btoa("hello") });
      }
    });
    expect(xt.writes.map(textOf).join("")).toContain("hello");

    act(() => {
      for (const cb of h.listeners) {
        cb({ type: "terminal_exit", terminal_id: "t1", code: 3 });
      }
    });
    await waitFor(() => expect(screen.getAllByTestId("terminal-tab")[0]).toHaveClass("exited"));
    expect(xt.writes.map(textOf).join("")).toContain("3");
  });

  it("输入按 64 KiB 原始字节切片发出，一块不超过一片", async () => {
    listOf(INFO("t1"));
    setup();
    await waitFor(() => expect(xt.onData).not.toBeNull());

    const typed = "x".repeat(INPUT_CHUNK_BYTES + 100);
    act(() => {
      xt.onData?.(typed);
    });

    await waitFor(() => expect(h.bridge.terminalInput).toHaveBeenCalledTimes(2));
    const sizes = h.bridge.terminalInput.mock.calls.map(([, , data]) => atob(data).length);
    expect(sizes).toEqual([INPUT_CHUNK_BYTES, 100]);
    expect(sizes.every((n) => n <= INPUT_CHUNK_BYTES)).toBe(true);
    expect(h.bridge.terminalInput).toHaveBeenCalledWith(
      "s1",
      "t1",
      expect.any(String),
    );
  });

  it("requestOpen(cwd) 把右键那一行的路径带出去开终端", async () => {
    listOf();
    h.bridge.terminalOpen.mockResolvedValue(INFO("t1"));
    const { ref } = setup();
    await waitFor(() => expect(h.bridge.terminalList).toHaveBeenCalled());

    act(() => {
      ref.current?.requestOpen("/r/src");
    });

    await waitFor(() => expect(h.bridge.terminalOpen).toHaveBeenCalledTimes(1));
    expect(h.bridge.terminalOpen).toHaveBeenCalledWith("s1", { cols: 80, rows: 24, cwd: "/r/src" });
  });

  it("requestOpen 时已经有活着的终端：接上它，不再开新的", async () => {
    listOf(INFO("t1"));
    const { ref } = setup();
    await waitFor(() => expect(h.bridge.terminalAttach).toHaveBeenCalledWith("s1", "t1"));
    h.bridge.terminalAttach.mockClear();

    act(() => {
      ref.current?.requestOpen("/r/src");
    });

    await waitFor(() => expect(h.bridge.terminalAttach).toHaveBeenCalledWith("s1", "t1"));
    expect(h.bridge.terminalOpen).not.toHaveBeenCalled();
  });

  it("卸载：终端被 dispose（面板收起时 shell 还在 daemon 里跑）", async () => {
    listOf(INFO("t1"));
    const view = render(
      <I18nProvider lang="en">
        <TerminalPanel sid="s1" height={260} onHeight={vi.fn()} onCollapse={vi.fn()} />
      </I18nProvider>,
    );
    await waitFor(() => expect(screen.getAllByTestId("terminal-tab")).toHaveLength(1));
    view.unmount();
    expect(xt.disposed).toBe(1);
  });
});
