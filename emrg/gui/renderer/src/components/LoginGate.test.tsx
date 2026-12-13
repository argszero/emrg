import { describe, expect, it, vi, afterEach } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { LoginGate, nextPollDelayMs, type ConfigState } from "./LoginGate";
import { ZH_DICT } from "../lib/i18n-dicts";
import { I18nProvider } from "../lib/i18n";

/**
 * LoginGate.test.tsx — 未配置机器上那道门（design §04/§06）。
 *
 * 这一屏存在的理由是一个已经发生过的缺陷：0.3.98 的服务端开始拒绝未登录的机器，而界面里
 * 没有任何地方能登录，于是全新安装是一台打不开的机器。所以这里的每条用例对应"一个全新安装
 * 的人必须能走完的一步"，而不是组件内部的实现细节。
 *
 * `window.emrg` 换成一份替身：组件只通过它说话，所以这组用例不需要 Electron、不需要
 * Provider，也不需要 socket。文案比对读的是字典本身（`ZH_DICT`），不另抄一份中文——
 * 抄一份就等于允许界面和字典各说各的。
 */

type Channels = Record<string, unknown>;

const GATE_STATE: ConfigState = {
  ok: true,
  kind: "",
  loggedIn: false,
  login: "",
  active: "",
  profiles: [],
  keyConfigured: false,
};

function install(overrides: Partial<Channels> = {}): Channels {
  const channels: Channels = {
    configState: vi.fn(async () => GATE_STATE),
    configLoginStart: vi.fn(async () => ({
      ok: true,
      deviceCode: "dev-123",
      userCode: "ABCD-1234",
      verificationUri: "https://example.test/device",
      interval: 1,
      expiresIn: 900,
    })),
    configLoginPoll: vi.fn(async () => ({ ok: true, login: "argszero" })),
    configSwitchProfile: vi.fn(async () => ({ ok: true, active: "work" })),
    configCreateProfile: vi.fn(async () => ({ ok: true, active: "default" })),
    configSaveKey: vi.fn(async () => ({ ok: true })),
    openExternal: vi.fn(async () => undefined),
    ...overrides,
  };
  (window as unknown as { emrg?: Channels }).emrg = channels;
  return channels;
}

/** 这一屏固定在中文里：文案比对读的就是 ZH_DICT，两边不会各说各的。 */
function renderGate(props: { configured: boolean; onReady: () => void }) {
  return render(
    <I18nProvider lang="zh">
      <LoginGate {...props} />
    </I18nProvider>,
  );
}

afterEach(() => {
  delete (window as unknown as { emrg?: Channels }).emrg;
  vi.restoreAllMocks();
});

describe("LoginGate", () => {
  it("界面已经能用时不画任何东西", () => {
    install();
    renderGate({ configured: true, onReady: () => {} });
    expect(screen.queryByTestId("login-gate")).toBeNull();
  });

  it("没登录时只说登录这一件事，并给出登录按钮", async () => {
    install();
    renderGate({ configured: false, onReady: () => {} });
    expect(await screen.findByTestId("login-gate")).toBeInTheDocument();
    expect(screen.getByText(ZH_DICT["gate.notLoggedIn"])).toBeInTheDocument();
    expect(screen.getByText(ZH_DICT["gate.login"])).toBeInTheDocument();
    // 这一步不该让人看见"选配置"或"填 Key"——那是后面两步，先把现在这一步做完。
    expect(screen.queryByText(ZH_DICT["gate.pick"])).toBeNull();
  });

  it("服务端没起来时说的是另一件事，并给一次重试", async () => {
    install({
      configState: vi.fn(async () => ({ ...GATE_STATE, ok: false, kind: "daemon_unreachable" })),
    });
    renderGate({ configured: false, onReady: () => {} });
    await screen.findByTestId("login-gate");
    expect(screen.getByText(ZH_DICT["gate.daemonDown"])).toBeInTheDocument();
    await userEvent.click(screen.getByText(ZH_DICT["gate.retry"]));
    expect((window as unknown as { emrg: Channels }).emrg.configState).toHaveBeenCalledTimes(2);
  });

  it("点登录出设备码，轮询成功后重新读一次启动状态", async () => {
    const channels = install();
    const onReady = vi.fn();
    renderGate({ configured: false, onReady });
    await screen.findByTestId("login-gate");
    await userEvent.click(screen.getByText(ZH_DICT["gate.login"]));
    // 码和地址都要看得见：宿主得把码抄到浏览器里，所以它是这一屏的主体。
    expect(await screen.findByText("ABCD-1234")).toBeInTheDocument();
    expect(screen.getByText(/example\.test\/device/)).toBeInTheDocument();
    expect(channels.openExternal).toHaveBeenCalledWith({ url: "https://example.test/device" });
    // 轮询是这一步的完成信号：它成功之后 `connected` 才会被重新读。
    await waitFor(() => expect(onReady).toHaveBeenCalledTimes(1), { timeout: 4000 });
    expect((channels.configLoginPoll as ReturnType<typeof vi.fn>).mock.calls[0][0]).toEqual({
      deviceCode: "dev-123",
    });
  });

  it("一次询问抛出去没人接时，卡片写明这次没问到，码还留着", async () => {
    // 宿主 2026-12-13：浏览器里授权成功了，卡片仍停在"授权完成后这一屏会自己继续"，
    // 没有红字也没有按钮——`await` 抛出没人接，轮询活着而界面永远不动。
    install({
      configLoginPoll: vi.fn(async () => {
        throw new Error("ipc broke");
      }),
    });
    renderGate({ configured: false, onReady: () => {} });
    await screen.findByTestId("login-gate");
    await userEvent.click(screen.getByText(ZH_DICT["gate.login"]));
    expect(
      await screen.findByText(ZH_DICT["gate.pollFailed"].replace("{msg}", "ipc broke"), undefined, {
        timeout: 4000,
      }),
    ).toBeInTheDocument();
    expect(screen.getByText("ABCD-1234")).toBeInTheDocument();
  });

  it("轮询还在等待，但 daemon 说已经登录了：卡片自己走到选配置", async () => {
    // 界面推进不能只靠"某一条回包说成功"：token 已经落地了就该往下走。
    let reads = 0;
    install({
      configLoginPoll: vi.fn(async () => ({ ok: false, kind: "pending" })),
      configState: vi.fn(async () => {
        reads += 1;
        return reads === 1 ? GATE_STATE : { ...GATE_STATE, loggedIn: true, login: "argszero" };
      }),
    });
    renderGate({ configured: false, onReady: () => {} });
    await screen.findByTestId("login-gate");
    await userEvent.click(screen.getByText(ZH_DICT["gate.login"]));
    expect(
      await screen.findByText(ZH_DICT["gate.pick"], undefined, { timeout: 4000 }),
    ).toBeInTheDocument();
  });

  it("点「我已经授权了，继续」立刻再问一次登录结果", async () => {
    const channels = install({
      configLoginPoll: vi.fn(async () => ({ ok: true, login: "argszero" })),
    });
    const onReady = vi.fn();
    renderGate({ configured: false, onReady });
    await screen.findByTestId("login-gate");
    await userEvent.click(screen.getByText(ZH_DICT["gate.login"]));
    await screen.findByText("ABCD-1234");
    const before = (channels.configLoginPoll as ReturnType<typeof vi.fn>).mock.calls.length;
    await userEvent.click(screen.getByTestId("login-gate-resume"));
    await waitFor(() => expect(onReady).toHaveBeenCalledTimes(1), { timeout: 3000 });
    expect((channels.configLoginPoll as ReturnType<typeof vi.fn>).mock.calls.length).toBeGreaterThan(
      before,
    );
  });

  it("服务说还在等时，卡片写出这一跳的时刻，而不是一片安静", async () => {
    // 宿主 2026-12-13：按了「我已经授权了，继续」，界面不动也不报错。授权之前服务
    // 的正常回答就是 pending，而这一支原来把 error 清成空字符串——这一跳于是消失。
    install({
      configLoginStart: vi.fn(async () => ({
        ok: true,
        deviceCode: "dev-123",
        userCode: "ABCD-1234",
        verificationUri: "https://example.test/device",
        interval: 900,
        expiresIn: 900,
      })),
      configLoginPoll: vi.fn(async () => ({ ok: false, kind: "pending" })),
    });
    renderGate({ configured: false, onReady: () => {} });
    await screen.findByTestId("login-gate");
    await userEvent.click(screen.getByText(ZH_DICT["gate.login"]));
    await screen.findByText("ABCD-1234");
    await userEvent.click(screen.getByTestId("login-gate-resume"));
    const note = await screen.findByTestId("login-gate-note");
    // 模板里的 {at} 必须是真实的时分秒：不带时刻的「还在等你确认」，宿主仍分不清自己
    // 按的那一下有没有问出去。拆模板而不是抄一份中文，两边才不会各说各的。
    const [head, tail] = ZH_DICT["gate.pollPending"].split("{at}");
    expect(note.textContent).toMatch(new RegExp(`^${head}\\d{2}:\\d{2}:\\d{2}${tail}$`));
    // 码还在：服务还在等，重新获取是另一步。
    expect(screen.getByText("ABCD-1234")).toBeInTheDocument();
  });

  it("登录成功之后，上一跳失败的红字不留在屏幕上", async () => {
    // 实测 2026-12-13：服务端已经 `device login granted login=pm25coder`，卡片上却同时写着
    // 「登录没能完成（unreachable）」和「选一个这台机器使用的配置」。宿主只能问一句
    // 「到底是成功了还是失败」。红字属于那一跳，不属于这一屏的现在。
    const loggedIn = {
      ...GATE_STATE,
      loggedIn: true,
      login: "pm25coder",
      profiles: [{ name: "default", rev: 1 }],
    };
    // 第一跳的失败必须看得见（账号那时还没在里面），第二次问到了才消失——两次都断言，
    // 否则「清得太早」和「一直不清」在屏幕上是同一张卡片。
    let polls = 0;
    install({
      configState: vi.fn(async () => (polls >= 2 ? loggedIn : GATE_STATE)),
      configLoginPoll: vi.fn(async () => {
        polls += 1;
        return polls === 1 ? { ok: false, kind: "upstream" } : { ok: true, login: "pm25coder" };
      }),
    });
    renderGate({ configured: false, onReady: () => {} });
    await screen.findByTestId("login-gate");
    await userEvent.click(screen.getByText(ZH_DICT["gate.login"]));
    await screen.findByText("ABCD-1234");
    await userEvent.click(screen.getByTestId("login-gate-resume"));
    // 第一跳：服务连不上 GitHub，这一句是红的。
    expect(await screen.findByText(ZH_DICT["gate.upstream"])).toBeInTheDocument();
    // 同一跳之后的重读发现账号已经在了：卡片走到选配置，红字必须跟着消失。
    expect(await screen.findByText(ZH_DICT["gate.pick"])).toBeInTheDocument();
    await waitFor(() => expect(screen.queryByText(ZH_DICT["gate.upstream"])).toBeNull());
  });

  it("一次询问没问到答案，算还在等，不算登录失败", async () => {
    // 界面这一侧三十秒没等到 daemon 的回包时，kind 是 `unreachable`。把这一跳印成
    // 「登录没能完成」，等于让一次还在飞的登录看起来已经死了。
    install({
      configLoginPoll: vi.fn(async () => ({ ok: false, kind: "unreachable" })),
    });
    renderGate({ configured: false, onReady: () => {} });
    await screen.findByTestId("login-gate");
    await userEvent.click(screen.getByText(ZH_DICT["gate.login"]));
    await screen.findByText("ABCD-1234");
    await userEvent.click(screen.getByTestId("login-gate-resume"));
    const note = await screen.findByTestId("login-gate-note");
    expect(note.textContent).toBe(
      ZH_DICT["gate.pollFailed"].replace("{msg}", "unreachable"),
    );
    expect(screen.queryByText(ZH_DICT["gate.loginFailed"].replace("{kind}", "unreachable"))).toBeNull();
    // 码还在，轮询也还在：这一步随时可以再问一次。
    expect(screen.getByText("ABCD-1234")).toBeInTheDocument();
  });

  it("服务说问得太快时，卡片写明下一次等多久", async () => {
    // 2026-12-13 服务端日志：连着五条 slow_down、间隔正好 5 秒——按固定间隔问的轮询在同一个
    // 「太快」上反复撞。服务把这件事单独答出来之后，卡片必须把新的等待说出口。
    install({
      configLoginStart: vi.fn(async () => ({
        ok: true,
        deviceCode: "dev-123",
        userCode: "ABCD-1234",
        verificationUri: "https://example.test/device",
        interval: 5,
        expiresIn: 900,
      })),
      configLoginPoll: vi.fn(async () => ({ ok: false, kind: "slow_down" })),
    });
    renderGate({ configured: false, onReady: () => {} });
    await screen.findByTestId("login-gate");
    await userEvent.click(screen.getByText(ZH_DICT["gate.login"]));
    await screen.findByText("ABCD-1234");
    await userEvent.click(screen.getByTestId("login-gate-resume"));
    const note = await screen.findByTestId("login-gate-note");
    const [head, rest] = ZH_DICT["gate.pollSlowed"].split("{at}");
    const [middle, tail] = rest.split("{wait}");
    // 5 秒的间隔加一步就是 10 秒：模板里的数来自组件算出的间隔，不是抄来的常数。
    expect(note.textContent).toMatch(
      new RegExp(`^${head}\\d{2}:\\d{2}:\\d{2}${middle}10${tail}$`),
    );
  });

  it("问得太快是在当前间隔上加一步，不是回到起点", () => {
    // 每一跳都加在同一个数上，等于没有放慢：这是固定 setInterval 撞不出答案的原因。
    expect(nextPollDelayMs({ ok: false, kind: "slow_down" }, 5000)).toBe(10000);
    expect(nextPollDelayMs({ ok: false, kind: "slow_down" }, 10000)).toBe(15000);
    expect(nextPollDelayMs({ ok: false, kind: "pending" }, 5000)).toBe(5000);
    // 服务直接给了秒数就用它，其余照旧。
    expect(nextPollDelayMs({ ok: false, kind: "pending", retryAfter: 8 }, 5000)).toBe(8000);
    expect(nextPollDelayMs(undefined, 5000)).toBe(5000);
  });

  it("按下的当下先说在问，不让人以为按空了", async () => {
    // 一次询问最长可以等三十秒。这三十秒里按钮只是变灰，没有一个字就等于没按。
    let release: (v: unknown) => void = () => {};
    const inflight = new Promise((resolve) => {
      release = resolve;
    });
    install({
      configLoginStart: vi.fn(async () => ({
        ok: true,
        deviceCode: "dev-123",
        userCode: "ABCD-1234",
        verificationUri: "https://example.test/device",
        interval: 900,
        expiresIn: 900,
      })),
      configLoginPoll: vi.fn(() => inflight),
    });
    renderGate({ configured: false, onReady: () => {} });
    await screen.findByTestId("login-gate");
    await userEvent.click(screen.getByText(ZH_DICT["gate.login"]));
    await screen.findByText("ABCD-1234");
    await userEvent.click(screen.getByTestId("login-gate-resume"));
    expect(await screen.findByText(ZH_DICT["gate.polling"])).toBeInTheDocument();
    release({ ok: false, kind: "pending" });
    await screen.findByTestId("login-gate-note");
  });

  it("服务连不上 GitHub 时说的是这件事，而不是甩出一个 kind", async () => {
    // 2026-12-13 实测：服务自己连不上 GitHub，回的是 502「github did not answer usefully」，
    // 客户端已经按它的话重试过一次。把这个 kind 原样印在卡片上，等于让宿主去查一件
    // 不是他做的事。
    const channels = install({
      configLoginStart: vi.fn(async () => ({ ok: false, kind: "upstream" })),
    });
    renderGate({ configured: false, onReady: () => {} });
    await screen.findByTestId("login-gate");
    await userEvent.click(screen.getByText(ZH_DICT["gate.login"]));
    expect(await screen.findByText(ZH_DICT["gate.upstream"])).toBeInTheDocument();
    // 没有码就没有下一跳：这一屏不能落到一片空白上。
    expect(
      (channels.configLoginPoll as ReturnType<typeof vi.fn>).mock.calls.length,
    ).toBe(0);
  });

  it("取码失败后自己开下一轮，不用人按", async () => {
    // 宿主 2026-12-13 定的规矩：每次最多 25 秒报一次失败，然后自己开始下一次，轮数不限。
    // 一次失败就停在原地等人再按，等于把「服务刚才不通」说成「你得自己一直点」。
    const channels = install({
      configLoginStart: vi
        .fn()
        .mockResolvedValueOnce({ ok: false, kind: "unreachable" })
        .mockResolvedValueOnce({
          ok: true,
          deviceCode: "dev-9",
          userCode: "WXYZ-9999",
          verificationUri: "https://example.test/device",
          interval: 900,
          expiresIn: 900,
        }),
    });
    renderGate({ configured: false, onReady: () => {} });
    await screen.findByTestId("login-gate");
    await userEvent.click(screen.getByText(ZH_DICT["gate.login"]));
    // 这一轮失败写在卡片上，并说清是第几次、还会自己再试。
    const said = ZH_DICT["gate.startRetrying"]
      .replace("{kind}", "unreachable")
      .replace("{n}", "1");
    expect(await screen.findByText(said)).toBeInTheDocument();
    // 两秒后那一轮自己发出去了，码因此出现。
    expect(await screen.findByText("WXYZ-9999", undefined, { timeout: 4000 })).toBeInTheDocument();
    expect((channels.configLoginStart as ReturnType<typeof vi.fn>).mock.calls.length).toBe(2);
  });

  it("登录了但没选配置：列出账号里的配置，点一个就选它", async () => {
    const channels = install({
      configState: vi.fn(async () => ({
        ...GATE_STATE,
        loggedIn: true,
        login: "argszero",
        profiles: [{ name: "work", rev: 3 }, { name: "home", rev: 1 }],
      })),
    });
    const onReady = vi.fn();
    renderGate({ configured: false, onReady });
    await screen.findByTestId("login-gate");
    expect(screen.getByText(ZH_DICT["gate.pick"])).toBeInTheDocument();
    await userEvent.click(screen.getByText("work"));
    expect(channels.configSwitchProfile).toHaveBeenCalledWith({ name: "work" });
    await waitFor(() => expect(onReady).toHaveBeenCalledTimes(1));
  });

  it("账号里一个配置都没有：建一个再选中，而不是给一个空的选择器", async () => {
    const channels = install({
      configState: vi.fn(async () => ({ ...GATE_STATE, loggedIn: true, login: "argszero" })),
    });
    const onReady = vi.fn();
    renderGate({ configured: false, onReady });
    await screen.findByTestId("login-gate");
    expect(screen.getByText(ZH_DICT["gate.none"].replace("{name}", "default"))).toBeInTheDocument();
    await userEvent.click(screen.getByText(ZH_DICT["gate.createAndPick"]));
    expect(channels.configCreateProfile).toHaveBeenCalledWith({ name: "default" });
    await waitFor(() => expect(onReady).toHaveBeenCalledTimes(1));
  });

  it("选了配置但里面没有 Key：填上并保存，这一屏才结束", async () => {
    const channels = install({
      configState: vi.fn(async () => ({
        ...GATE_STATE,
        loggedIn: true,
        login: "argszero",
        active: "work",
        profiles: [{ name: "work", rev: 3 }],
      })),
    });
    const onReady = vi.fn();
    renderGate({ configured: false, onReady });
    await screen.findByTestId("login-gate");
    const input = screen.getByTestId("login-gate-key");
    await userEvent.type(input, "  sk-test-key  ");
    await userEvent.click(screen.getByText(ZH_DICT["gate.save"]));
    // 前后空格不进配置：一个粘贴来的 Key 带着换行或空格是常事，而配置里那串要能直接用。
    expect(channels.configSaveKey).toHaveBeenCalledWith({ apiKey: "sk-test-key" });
    await waitFor(() => expect(onReady).toHaveBeenCalledTimes(1));
  });

  it("保存失败时留下原因，而不是悄悄结束", async () => {
    const channels = install({
      configState: vi.fn(async () => ({
        ...GATE_STATE,
        loggedIn: true,
        login: "argszero",
        active: "work",
        profiles: [{ name: "work", rev: 3 }],
      })),
      configSaveKey: vi.fn(async () => ({ ok: false, kind: "bad_request" })),
    });
    const onReady = vi.fn();
    renderGate({ configured: false, onReady });
    await screen.findByTestId("login-gate");
    await userEvent.type(screen.getByTestId("login-gate-key"), "sk-nope");
    await userEvent.click(screen.getByText(ZH_DICT["gate.save"]));
    expect(
      await screen.findByText(ZH_DICT["gate.saveFailed"].replace("{kind}", "bad_request")),
    ).toBeInTheDocument();
    expect(onReady).not.toHaveBeenCalled();
    expect(channels.configSaveKey).toHaveBeenCalledTimes(1);
  });
});
