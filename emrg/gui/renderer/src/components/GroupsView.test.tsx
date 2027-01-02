import { describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { I18nProvider } from "../lib/i18n";
import {
  GroupsView,
  filterCandidates,
  memberAddress,
  parseSessionAddress,
  type GroupCandidate,
  type GroupRow,
} from "./GroupsView";

/**
 * GroupsView.test.tsx — the 群 page (host, 2027-01-02).
 *
 * The page keeps no copy of the roster: it draws what the daemon answered and hands every
 * change up. So the assertions are the four things a click must reach — a message carries
 * the addresses that were mentioned and no others, a delete asks twice and then calls once,
 * and an empty roster says so instead of looking like a page that failed to load.
 */

function wrapper(node: React.ReactNode) {
  return <I18nProvider lang="en">{node}</I18nProvider>;
}

const GID = "g_270102_1330_aaaaaaaa";

/** Three sessions the daemon could answer as pickable members. */
const CANDIDATES: GroupCandidate[] = [
  {
    address: "session:52026/m_one/a_one/s_one@emrg",
    title: "值班表",
    agent: "emrg",
    machine: "本机",
    sid: "s_one",
  },
  {
    address: "session:52026/m_two/a_two/s_two@emrg",
    title: "发版",
    agent: "emrg",
    machine: "本机",
    sid: "s_two",
  },
  {
    address: "session:52026/m_three/a_three/s_three@emrg",
    title: "远端那个",
    agent: "argszero",
    machine: "mbp",
    sid: "s_three",
  },
];

function group(over: Partial<GroupRow> = {}): GroupRow {
  return {
    user_id: "52026",
    group_id: GID,
    name: "一军",
    owner_machine: "m_261228_2242_e01e006a",
    gardener: `session:52026/m_261228_2242_e01e006a/a_261224_1003_9e27b730/gardener-${GID}@emrg`,
    paused_at: null,
    members: [
      { machine_id: "m_one", aid: "a_one", sid: "s_one" },
      { machine_id: "m_two", aid: "a_two", sid: "s_two" },
    ],
    ...over,
  };
}

describe("GroupsView", () => {
  it("成员地址是四段那一个文法，缺一段就是空串", () => {
    const m = { machine_id: "m_1", aid: "a_1", sid: "s_1" };
    expect(memberAddress("52026", m)).toBe("session:52026/m_1/a_1/s_1@emrg");
    expect(memberAddress("", m)).toBe("");
    expect(memberAddress("52026", { machine_id: "m_1", aid: "a_1", sid: "" })).toBe("");
  });

  it("园丁地址读得回机器与 sid，读不成的返回 null", () => {
    const text = "session:52026/m_abc/a_x/gardener-g_1@emrg";
    expect(parseSessionAddress(text)).toEqual({
      address: text,
      machine_id: "m_abc",
      sid: "gardener-g_1",
    });
    expect(parseSessionAddress("session:52026/m_abc@emrg")).toBeNull();
    expect(parseSessionAddress("")).toBeNull();
  });

  it("空名册说的是「还没有组」，不是一片空白", () => {
    render(wrapper(<GroupsView groups={[]} />));
    expect(screen.getByTestId("groups-empty")).toBeTruthy();
    expect(screen.queryByTestId(`group-${GID}`)).toBeNull();
  });

  it("没连上配置服务时说出来，读到错也说出来", () => {
    const { rerender } = render(wrapper(<GroupsView groups={[]} linked={false} />));
    expect(screen.getByTestId("groups-unlinked")).toBeTruthy();
    rerender(wrapper(<GroupsView groups={[]} error="that machine is not online" />));
    expect(screen.getByTestId("groups-error").textContent).toContain("that machine is not online");
  });

  it("删组要点两次：一次只问，第二次才删，而且只删一次", async () => {
    const onDelete = vi.fn().mockResolvedValue({ ok: true });
    render(wrapper(<GroupsView groups={[group()]} onDelete={onDelete} />));
    fireEvent.click(screen.getByTestId(`group-toggle-${GID}`));
    const btn = screen.getByTestId(`group-delete-${GID}`);
    fireEvent.click(btn);
    expect(onDelete).not.toHaveBeenCalled();
    expect(btn.textContent).toBe("Click again to delete this group");
    fireEvent.click(btn);
    await waitFor(() => expect(onDelete).toHaveBeenCalledTimes(1));
    expect(onDelete).toHaveBeenCalledWith({ group_id: GID });
  });

  it("发出去的 mention 只有点过名的那个成员", async () => {
    const onSend = vi.fn().mockResolvedValue({ ok: true, text: "抄给 2 个成员" });
    render(wrapper(<GroupsView groups={[group()]} onSend={onSend} />));
    fireEvent.click(screen.getByTestId(`group-toggle-${GID}`));
    const mentionOne = screen.getByTestId("group-mention-s_one");
    expect(mentionOne.getAttribute("aria-pressed")).toBe("false");
    fireEvent.click(mentionOne);
    expect(mentionOne.getAttribute("aria-pressed")).toBe("true");
    fireEvent.change(screen.getByTestId(`group-draft-${GID}`), {
      target: { value: "今晚谁值班" },
    });
    fireEvent.click(screen.getByTestId(`group-send-${GID}`));
    await waitFor(() => expect(onSend).toHaveBeenCalledTimes(1));
    expect(onSend).toHaveBeenCalledWith({
      group_id: GID,
      message: "今晚谁值班",
      mention: ["session:52026/m_one/a_one/s_one@emrg"],
    });
  });

  it("没点名就发，mention 是空的", async () => {
    const onSend = vi.fn().mockResolvedValue({ ok: true, text: "" });
    render(wrapper(<GroupsView groups={[group()]} onSend={onSend} />));
    fireEvent.click(screen.getByTestId(`group-toggle-${GID}`));
    fireEvent.change(screen.getByTestId(`group-draft-${GID}`), { target: { value: "都看一眼" } });
    fireEvent.click(screen.getByTestId(`group-send-${GID}`));
    await waitFor(() => expect(onSend).toHaveBeenCalledTimes(1));
    expect(onSend.mock.calls[0][0].mention).toEqual([]);
  });

  it("新建群：成员从列表里勾，交上去的是勾中那些地址", async () => {
    const onCreate = vi.fn().mockResolvedValue({ ok: true, group_id: GID });
    render(
      wrapper(<GroupsView groups={[]} onCreate={onCreate} candidates={CANDIDATES} />),
    );
    fireEvent.change(screen.getByTestId("group-new-name"), { target: { value: " 值班群 " } });
    fireEvent.click(screen.getByTestId("group-new-member-pick-s_two"));
    fireEvent.click(screen.getByTestId("group-create"));
    await waitFor(() => expect(onCreate).toHaveBeenCalledTimes(1));
    expect(onCreate).toHaveBeenCalledWith({
      name: "值班群",
      members: ["session:52026/m_two/a_two/s_two@emrg"],
    });
    await waitFor(() =>
      expect(screen.getByTestId("groups-note").textContent).toContain(GID),
    );
  });

  it("筛选框按标题、agent 或机器留下候选", () => {
    expect(filterCandidates(CANDIDATES, "值班").map((c) => c.sid)).toEqual(["s_one"]);
    expect(filterCandidates(CANDIDATES, "mbp").map((c) => c.sid)).toEqual(["s_three"]);
    expect(filterCandidates(CANDIDATES, "  ").length).toBe(CANDIDATES.length);
    expect(filterCandidates(CANDIDATES, "查无此会")).toEqual([]);
  });

  it("没给候选时说出来，不画一个空名单", () => {
    render(wrapper(<GroupsView groups={[]} onCreate={vi.fn()} />));
    expect(screen.getByTestId("group-new-member-none")).toBeTruthy();
  });

  it("加成员：已经在组里的不出现在候选里，勾中的交给加人那条", async () => {
    const onEdit = vi.fn().mockResolvedValue({ ok: true });
    render(
      wrapper(<GroupsView groups={[group()]} candidates={CANDIDATES} onEdit={onEdit} />),
    );
    fireEvent.click(screen.getByTestId(`group-toggle-${GID}`));
    expect(screen.queryByTestId(`group-add-member-${GID}-pick-s_one`)).toBeNull();
    fireEvent.click(screen.getByTestId(`group-add-member-${GID}-pick-s_three`));
    fireEvent.click(screen.getByTestId(`group-add-${GID}`));
    await waitFor(() => expect(onEdit).toHaveBeenCalledTimes(1));
    expect(onEdit).toHaveBeenCalledWith({
      group_id: GID,
      add: ["session:52026/m_three/a_three/s_three@emrg"],
    });
  });

  it("没有 onCreate 就不画新建那一块：页面不假装能建群", () => {
    render(wrapper(<GroupsView groups={[]} />));
    expect(screen.queryByTestId("groups-create")).toBeNull();
  });

  it("暂停的组带着标记，按一下交出去的是 true", async () => {
    const onEdit = vi.fn().mockResolvedValue({ ok: true });
    render(wrapper(<GroupsView groups={[group()]} onEdit={onEdit} />));
    fireEvent.click(screen.getByTestId(`group-toggle-${GID}`));
    expect(screen.queryByTestId(`group-paused-${GID}`)).toBeNull();
    fireEvent.click(screen.getByTestId(`group-pause-${GID}`));
    await waitFor(() => expect(onEdit).toHaveBeenCalledTimes(1));
    expect(onEdit).toHaveBeenCalledWith({ group_id: GID, paused: true });
  });
});
