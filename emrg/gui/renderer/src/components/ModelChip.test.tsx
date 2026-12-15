import { describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { ModelChip, type ModelList } from "./ModelChip";
import { I18nProvider } from "../lib/i18n";

/**
 * ModelChip.test.tsx — 输入框那一行里，切换**这条会话**模型的芯片。
 *
 * host request 2026-12-14 的 GUI 半边：daemon 与 TUI 早就能按会话切模型
 * （`_handle_set_model` 的会话作用域、`/model <name>`），GUI 这里此前是一个
 * `<span>`——它把全局模型念出来，点不动。所以这一组测的不是样式，而是三件
 * 会让这个功能「看起来在、其实不在」的事：
 *
 * 1. 点击真的问出清单并把它画出来（一个不弹菜单的按钮和一个 span 没区别）；
 * 2. 选一个模型发的是**会话作用域**的意图，而显示值不在这里改——它等回帧；
 * 3. 「跟随全局」发的是空名字，不是全局模型的名字（两者在全局一动就分开）。
 */

const LIST: ModelList = {
  models: [
    { name: "global-model", context_window: 200000 },
    { name: "big", context_window: 1024000 },
  ],
  current: "global-model",
  inheritsGlobal: true,
};

function setup(props: Partial<Parameters<typeof ModelChip>[0]> = {}) {
  const onList = vi.fn().mockResolvedValue(LIST);
  const onChoose = vi.fn().mockResolvedValue(true);
  render(
    <I18nProvider lang="en">
      <ModelChip
        connected
        globalModel="global-model"
        vision={null}
        sessionModel={undefined}
        sid="s1"
        onList={onList}
        onChoose={onChoose}
        {...props}
      />
    </I18nProvider>,
  );
  return { onList, onChoose, chip: screen.getByTestId("conn-status") };
}

describe("ModelChip", () => {
  it("没点之前只有芯片，没有菜单", () => {
    setup();
    expect(screen.queryByTestId("model-menu")).toBeNull();
  });

  it("点一下 → 问出清单并画出来，全局那个标成当前", async () => {
    const { onList } = setup();
    fireEvent.click(screen.getByTestId("conn-status"));
    await waitFor(() => expect(screen.getByTestId("model-menu")).toBeTruthy());
    expect(onList).toHaveBeenCalledTimes(1);
    expect(screen.getByTestId("model-item-big")).toBeTruthy();
    // 清单自己报了 `inheritsGlobal: true`，所以标出来的是「跟随全局」那一行——
    // 而不是全局模型自己的那一行：这两个状态在全局模型一动就分开。
    expect(screen.getByTestId("model-item-global").className).toContain("active");
    expect(screen.getByTestId("model-item-global-model").className).not.toContain("active");
  });

  it("store 里已有这条会话的选择 → 标出来的是那个模型，不是「跟随全局」", async () => {
    setup({ sessionModel: "big" });
    fireEvent.click(screen.getByTestId("conn-status"));
    await waitFor(() => expect(screen.getByTestId("model-menu")).toBeTruthy());
    expect(screen.getByTestId("model-item-big").className).toContain("active");
    expect(screen.getByTestId("model-item-global").className).not.toContain("active");
  });

  it("每次打开都重新问一遍：模型表来自配置，配置会热重载", async () => {
    const { onList } = setup();
    fireEvent.click(screen.getByTestId("conn-status"));
    await waitFor(() => expect(screen.getByTestId("model-menu")).toBeTruthy());
    fireEvent.click(screen.getByTestId("conn-status"));
    await waitFor(() => expect(screen.queryByTestId("model-menu")).toBeNull());
    fireEvent.click(screen.getByTestId("conn-status"));
    await waitFor(() => expect(screen.getByTestId("model-menu")).toBeTruthy());
    expect(onList).toHaveBeenCalledTimes(2);
  });

  it("选一个模型 → 发那条意图，并且不在这里改显示值（等 daemon 的回帧）", async () => {
    const { onChoose } = setup({ sessionModel: null });
    fireEvent.click(screen.getByTestId("conn-status"));
    await waitFor(() => expect(screen.getByTestId("model-menu")).toBeTruthy());
    fireEvent.click(screen.getByTestId("model-item-big"));
    await waitFor(() => expect(onChoose).toHaveBeenCalledWith("big"));
    // 自己先改一遍，就是「对自己正确、对 daemon 的拒绝错误」那个缺陷：
    // 芯片会显示一个没有生效的模型。
    expect(screen.getByTestId("conn-status").textContent).toContain("global-model");
  });

  it("选「跟随全局」→ 发空名字，不是发全局模型的名字", async () => {
    const { onChoose } = setup({ sessionModel: "big" });
    fireEvent.click(screen.getByTestId("conn-status"));
    await waitFor(() => expect(screen.getByTestId("model-menu")).toBeTruthy());
    fireEvent.click(screen.getByTestId("model-item-global"));
    await waitFor(() => expect(onChoose).toHaveBeenCalledWith(""));
  });

  it("会话自己选了模型 → 芯片显示那个名字，并标成「自己的」", () => {
    setup({ sessionModel: "big" });
    const chip = screen.getByTestId("conn-status");
    expect(chip.textContent).toContain("big");
    expect(chip.className).toContain("own");
  });

  it("跟随全局（sessionModel=null）→ 显示全局名字，但不标成自己的", () => {
    // 两个状态显示同一个名字，区别只在「这是不是这条会话选的」——而它决定了
    // 全局模型一动，这条会话跟不跟着动。
    setup({ sessionModel: null });
    const chip = screen.getByTestId("conn-status");
    expect(chip.textContent).toContain("global-model");
    expect(chip.className).not.toContain("own");
  });

  it("daemon 还没说过（undefined）→ 显示全局名字，同样不声称是这条会话选的", () => {
    setup({ sessionModel: undefined });
    expect(screen.getByTestId("conn-status").className).not.toContain("own");
  });

  it("没有会话 → 芯片不可点：没有东西可以切", () => {
    setup({ sid: null });
    const chip = screen.getByTestId("conn-status") as HTMLButtonElement;
    expect(chip.disabled).toBe(true);
    fireEvent.click(chip);
    expect(screen.queryByTestId("model-menu")).toBeNull();
  });

  it("断连 → 说断连，不显示一个此刻并不生效的模型名", () => {
    setup({ connected: false });
    expect(screen.getByTestId("conn-status").textContent).toContain("Connection lost");
  });

  it("问不到清单 → 菜单说读不到，不画一个空清单当作「没得选」", async () => {
    setup({ onList: vi.fn().mockResolvedValue(null) });
    fireEvent.click(screen.getByTestId("conn-status"));
    await waitFor(() => expect(screen.getByTestId("model-menu-failed")).toBeTruthy());
  });

  it("问清单时抛错 → 同样说读不到，不把异常留成一直转的「加载中」", async () => {
    setup({ onList: vi.fn().mockRejectedValue(new Error("daemon not connected")) });
    fireEvent.click(screen.getByTestId("conn-status"));
    await waitFor(() => expect(screen.getByTestId("model-menu-failed")).toBeTruthy());
  });

  it("Esc 关掉菜单", async () => {
    setup();
    fireEvent.click(screen.getByTestId("conn-status"));
    await waitFor(() => expect(screen.getByTestId("model-menu")).toBeTruthy());
    fireEvent.keyDown(window, { key: "Escape" });
    await waitFor(() => expect(screen.queryByTestId("model-menu")).toBeNull());
  });

  it("点菜单外面关掉菜单", async () => {
    setup();
    fireEvent.click(screen.getByTestId("conn-status"));
    await waitFor(() => expect(screen.getByTestId("model-menu")).toBeTruthy());
    fireEvent.mouseDown(document.body);
    await waitFor(() => expect(screen.queryByTestId("model-menu")).toBeNull());
  });

  it("vision 还没人报过 → 不画那个徽标（不假装知道 daemon 能不能看图）", () => {
    setup({ vision: null });
    expect(screen.queryByTestId("conn-vision")).toBeNull();
  });

  it("vision 报了 → 徽标在，且芯片仍然是那个可点的按钮", () => {
    setup({ vision: true });
    expect(screen.getByTestId("conn-vision")).toBeTruthy();
    expect(screen.getByTestId("conn-status").tagName).toBe("BUTTON");
  });
});
