import { describe, expect, it, vi } from "vitest";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { ApprovalDialog } from "./ApprovalDialog";
import { I18nProvider } from "../lib/i18n";
import type { PendingApproval } from "../lib/daemonBridge";

/**
 * ApprovalDialog.test.tsx — 沙箱提权提问对话框（rant 2026-09-29T15:52:38，要求 1）。
 *
 * 这些断言守的不是版式而是**语义**：提问原样显示、两条出口各送出它对应的那个
 * 布尔值，且「离开窗口」被算作拒绝而不是没有答复 —— daemon 侧 fail-closed，
 * 客户端这一半必须同向，否则「宿主走开了」在两端会读成两件事。
 */

const PENDING: PendingApproval = {
  requestId: "appr-abc123",
  question:
    "Approve a one-hop sandbox escalation for this call only?\n  subject: npm install\n  tier: read-only → workspace-write\n  justification: npm install",
  parts: null,
  sessionId: "s1",
};

// 帧里带了各部分的提问（rant 2026-11-30T20:44:24）：命令、档位变化与理由各成一块。
const PENDING_WITH_PARTS: PendingApproval = {
  requestId: "appr-abc456",
  question: "the daemon's own sentence, which the blocks replace",
  parts: {
    subject: "npm install --save-dev vitest",
    fromTier: "workspace-write",
    toTier: "danger-full-access",
    fromMeaning: "may write inside the workspace; anything outside it stays read-only",
    toMeaning: "may write anywhere the process can reach; no fence is left",
    justification: "the run needs the user's global npm cache",
  },
  sessionId: "s1",
};

// onAnswer 是必填 prop（没有「不作答」这条路），所以夹具给一个显式缺省而不是让它
// 变成可选 —— 一个能省略 onAnswer 的夹具会允许一个没有出口的提问编译通过。
function setup(
  request: PendingApproval | null,
  props: { onAnswer?: (approved: boolean) => void } = {},
) {
  return render(
    <I18nProvider lang="zh">
      <ApprovalDialog request={request} onAnswer={props.onAnswer ?? (() => {})} />
    </I18nProvider>,
  );
}

describe("ApprovalDialog", () => {
  it("request=null → 不渲染（daemon 没有在问）", () => {
    setup(null);
    expect(screen.queryByTestId("approval-dialog")).toBeNull();
  });

  it("提问文本原样显示（换行保留，不重新排版）", () => {
    setup(PENDING);
    const q = screen.getByTestId("approval-question");
    expect(q.textContent).toBe(PENDING.question);
    expect(q.textContent).toContain("justification: npm install");
    expect((q as HTMLElement).style.whiteSpace).toBe("pre-wrap");
  });

  it("点批准 → onAnswer(true)", async () => {
    const onAnswer = vi.fn();
    setup(PENDING, { onAnswer });
    await userEvent.click(screen.getByTestId("approval-allow"));
    expect(onAnswer).toHaveBeenCalledWith(true);
  });

  it("点拒绝 → onAnswer(false)", async () => {
    const onAnswer = vi.fn();
    setup(PENDING, { onAnswer });
    await userEvent.click(screen.getByTestId("approval-deny"));
    expect(onAnswer).toHaveBeenCalledWith(false);
  });

  it("ESC 关闭 → onAnswer(false)：静默即拒绝，不是「没有答复」", async () => {
    const onAnswer = vi.fn();
    setup(PENDING, { onAnswer });
    await userEvent.keyboard("{Escape}");
    expect(onAnswer).toHaveBeenCalledWith(false);
  });

  it("界面自己说明「不回答就是拒绝」（宿主不能把超时读成它自己取消了）", () => {
    setup(PENDING);
    expect(screen.getByTestId("approval-hint").textContent).toContain("拒绝");
  });

  it("帧带 parts → 三块各就各位，命令原样、档名照旧（rant 2026-11-30T20:44:24）", () => {
    setup(PENDING_WITH_PARTS);
    // 提问的那句话不再占据整个框：宿主看到的是三块，而不是一段话。
    expect(screen.queryByTestId("approval-question")).toBeNull();
    expect(screen.getByTestId("approval-subject").textContent).toContain(
      PENDING_WITH_PARTS.parts!.subject,
    );
    const tier = screen.getByTestId("approval-tier").textContent!;
    expect(tier).toContain("workspace-write → danger-full-access");
    expect(screen.getByTestId("approval-reason").textContent).toContain(
      PENDING_WITH_PARTS.parts!.justification,
    );
  });

  it("档位含义用本语言译文；界面不认识的档照搬 daemon 那句", () => {
    // 中文界面里「放开到什么程度」必须是中文，否则宿主读到的还是原来那点英文。
    setup(PENDING_WITH_PARTS);
    const tier = screen.getByTestId("approval-tier").textContent!;
    expect(tier).toContain("工作区内可以写");
    expect(tier).toContain("不再有围栏");
    expect(tier).not.toContain("may write anywhere the process can reach");

    // 一个界面没有译文的档：显示 daemon 发来的那句，而不是把键名当含义。
    setup({
      ...PENDING_WITH_PARTS,
      parts: {
        ...PENDING_WITH_PARTS.parts!,
        toTier: "some-future-tier",
        toMeaning: "a tier this build has never heard of",
      },
    });
    const unknown = screen.getAllByTestId("approval-tier").at(-1)!.textContent!;
    expect(unknown).toContain("some-future-tier");
    expect(unknown).toContain("a tier this build has never heard of");
    expect(unknown).not.toContain("approval.tierMeaning");
  });
});
