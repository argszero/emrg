import { describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { I18nProvider } from "../lib/i18n";
import {
  GroupDialogs,
  GroupDrawer,
  GroupList,
  GroupPane,
  clockTime,
  filterCandidates,
  memberAddress,
  parseSessionAddress,
  senderName,
  type GroupCandidate,
  type GroupMessage,
  type GroupRow,
} from "./GroupsView";

/**
 * GroupsView.test.tsx — the 群 page (host, 2027-01-02 17:23「是的，看起来是对的。可以去实现了」).
 *
 * The page is the shape the host approved in docs/20270102-group-ui-in-shell.html: the left
 * column lists groups, a row enters one, the main area is that group's conversation and the
 * settings live in a drawer. So the assertions are the clicks that shape turns into — a row
 * enters its group, a message carries exactly the addresses that were named, a delete asks
 * twice, a new group sends the rows that were ticked.
 */

function wrapper(node: React.ReactNode) {
  return <I18nProvider lang="en">{node}</I18nProvider>;
}

const GID = "g_270102_1330_aaaaaaaa";
const OTHER = "g_270102_1301_bbbbbbbb";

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
    name: "值班表巡检",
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

const SAID: GroupMessage[] = [
  {
    at: "2027-01-02T17:05:00",
    from: "session:52026/m_one/a_one/s_one@emrg",
    text: "今晚谁值班？",
    mention: [],
  },
  {
    at: "2027-01-02T17:06:00",
    from: "host:52026@emrg",
    text: "今晚我盯。",
    mention: ["session:52026/m_one/a_one/s_one@emrg"],
  },
];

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

  it("一句话的发言人是「我」或那个会话的标题，时间是当天的时分", () => {
    expect(senderName("host:52026@emrg", CANDIDATES)).toBe("host");
    expect(senderName("session:52026/m_one/a_one/s_one@emrg", CANDIDATES)).toBe("值班表");
    expect(senderName("session:52026/m_x/a_x/s_x@emrg", CANDIDATES)).toBe("s_x");
    expect(clockTime("2027-01-02T17:05:00")).toMatch(/^\d\d:\d\d$/);
    expect(clockTime("")).toBe("");
    expect(clockTime("not a time")).toBe("");
  });

  it("左栏一行一个群，点一行交出去的是那个群的 id", () => {
    const onPick = vi.fn();
    render(
      wrapper(
        <GroupList
          groups={[group(), group({ group_id: OTHER, name: "发版盯梢" })]}
          activeGroupId={GID}
          onPick={onPick}
        />,
      ),
    );
    expect(screen.getByTestId("groups-count").textContent).toBe("2");
    expect(screen.getByTestId(`group-row-${GID}`).textContent).toContain("值班表巡检");
    fireEvent.click(screen.getByTestId(`group-row-${OTHER}`));
    expect(onPick).toHaveBeenCalledWith(OTHER);
  });

  it("空名册说的是「还没有群」，没连上配置服务也说出来", () => {
    const { rerender } = render(wrapper(<GroupList groups={[]} />));
    expect(screen.getByTestId("groups-empty")).toBeTruthy();
    rerender(wrapper(<GroupList groups={[]} linked={false} />));
    expect(screen.getByTestId("groups-unlinked")).toBeTruthy();
    rerender(wrapper(<GroupList groups={[]} error="that machine is not online" />));
    expect(screen.getByTestId("groups-error").textContent).toContain("that machine is not online");
  });

  it("暂停的群在列表行上挂着标记", () => {
    render(wrapper(<GroupList groups={[group({ paused_at: "2027-01-02T17:00:00" })]} />));
    expect(screen.getByTestId(`group-paused-${GID}`)).toBeTruthy();
  });

  it("进了群，主区就是那个群的对话，自己说的靠右", () => {
    render(wrapper(<GroupPane group={group()} messages={SAID} candidates={CANDIDATES} />));
    expect(screen.getByTestId("group-pane-name").textContent).toBe("值班表巡检");
    const rows = screen.getAllByTestId("group-msg");
    expect(rows).toHaveLength(2);
    expect(rows[0].className).not.toContain("me");
    expect(rows[0].textContent).toContain("值班表");
    expect(rows[1].className).toContain("me");
    expect(rows[1].textContent).toContain("今晚我盯。");
  });

  it("没人说过话就直说，读不到历史说读不到", () => {
    const { rerender } = render(wrapper(<GroupPane group={group()} messages={[]} />));
    expect(screen.getByTestId("group-stream-empty")).toBeTruthy();
    rerender(
      wrapper(<GroupPane group={group()} messages={[]} error="mbp did not answer within 10s" />),
    );
    expect(screen.getByTestId("group-history-error").textContent).toContain("did not answer");
  });

  it("没点名就发：mention 是空的，输入框边上写着只有园丁会被叫醒", async () => {
    const onSend = vi.fn().mockResolvedValue({ ok: true, text: "" });
    render(wrapper(<GroupPane group={group()} messages={[]} onSend={onSend} />));
    expect(screen.getByTestId("group-draft").getAttribute("placeholder")).toContain("值班表巡检");
    expect(screen.getByTestId("group-at-hint").textContent).toBe(
      "Nobody named: only the gardener wakes",
    );
    fireEvent.change(screen.getByTestId("group-draft"), { target: { value: "都看一眼" } });
    fireEvent.click(screen.getByTestId("group-send"));
    await waitFor(() => expect(onSend).toHaveBeenCalledTimes(1));
    expect(onSend).toHaveBeenCalledWith({ group_id: GID, message: "都看一眼", mention: [] });
  });

  it("点了名再发：mention 只有点过的那个地址", async () => {
    const onSend = vi.fn().mockResolvedValue({ ok: true, text: "抄给 2 个成员" });
    render(wrapper(<GroupPane group={group()} messages={[]} candidates={CANDIDATES} onSend={onSend} />));
    fireEvent.click(screen.getByTestId("group-at-btn"));
    const one = screen.getByTestId("group-mention-s_one");
    expect(one.getAttribute("aria-pressed")).toBe("false");
    fireEvent.click(one);
    expect(one.getAttribute("aria-pressed")).toBe("true");
    expect(screen.getByTestId("group-at-hint").textContent).toContain("值班表");
    fireEvent.change(screen.getByTestId("group-draft"), { target: { value: "今晚谁值班" } });
    fireEvent.click(screen.getByTestId("group-send"));
    await waitFor(() => expect(onSend).toHaveBeenCalledTimes(1));
    expect(onSend).toHaveBeenCalledWith({
      group_id: GID,
      message: "今晚谁值班",
      mention: ["session:52026/m_one/a_one/s_one@emrg"],
    });
  });

  it("抽屉里暂停交出去的是 paused: true，删组要点两次并且只删一次", async () => {
    const onEdit = vi.fn().mockResolvedValue({ ok: true });
    const onDelete = vi.fn().mockResolvedValue({ ok: true });
    render(wrapper(<GroupDrawer group={group()} candidates={CANDIDATES} onEdit={onEdit} onDelete={onDelete} />));
    fireEvent.click(screen.getByTestId("group-pause"));
    await waitFor(() => expect(onEdit).toHaveBeenCalledTimes(1));
    expect(onEdit).toHaveBeenCalledWith({ group_id: GID, paused: true });
    const del = screen.getByTestId("group-delete");
    fireEvent.click(del);
    expect(onDelete).not.toHaveBeenCalled();
    expect(del.textContent).toBe("Click again to delete this group");
    fireEvent.click(del);
    await waitFor(() => expect(onDelete).toHaveBeenCalledTimes(1));
    expect(onDelete).toHaveBeenCalledWith({ group_id: GID });
  });

  it("新建群的弹层：成员从列表里勾，交上去的是勾中那些地址", async () => {
    const onCreate = vi.fn().mockResolvedValue({ ok: true, group_id: GID });
    const onClose = vi.fn();
    render(wrapper(<GroupDialogs newOpen candidates={CANDIDATES} onCreate={onCreate} onClose={onClose} />));
    fireEvent.change(screen.getByTestId("group-new-name"), { target: { value: " 值班群 " } });
    fireEvent.click(screen.getByTestId("group-new-member-pick-s_two"));
    fireEvent.click(screen.getByTestId("group-create"));
    await waitFor(() => expect(onCreate).toHaveBeenCalledTimes(1));
    expect(onCreate).toHaveBeenCalledWith({
      name: "值班群",
      members: ["session:52026/m_two/a_two/s_two@emrg"],
    });
    await waitFor(() => expect(onClose).toHaveBeenCalled());
  });

  it("加成员：已经在组里的不出现在候选里，勾中的交给加人那条", async () => {
    const onAdd = vi.fn().mockResolvedValue({ ok: true });
    render(
      wrapper(
        <GroupDialogs
          addTo={group()}
          candidates={CANDIDATES}
          existing={["session:52026/m_one/a_one/s_one@emrg"]}
          onAdd={onAdd}
        />,
      ),
    );
    expect(screen.queryByTestId("group-add-member-pick-s_one")).toBeNull();
    fireEvent.click(screen.getByTestId("group-add-member-pick-s_three"));
    fireEvent.click(screen.getByTestId("group-add-confirm"));
    await waitFor(() => expect(onAdd).toHaveBeenCalledTimes(1));
    expect(onAdd).toHaveBeenCalledWith({
      group_id: GID,
      add: ["session:52026/m_three/a_three/s_three@emrg"],
    });
  });

  it("筛选框按标题、agent 或机器留下候选", () => {
    expect(filterCandidates(CANDIDATES, "值班").map((c) => c.sid)).toEqual(["s_one"]);
    expect(filterCandidates(CANDIDATES, "mbp").map((c) => c.sid)).toEqual(["s_three"]);
    expect(filterCandidates(CANDIDATES, "  ").length).toBe(CANDIDATES.length);
    expect(filterCandidates(CANDIDATES, "查无此会")).toEqual([]);
  });
});
