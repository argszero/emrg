import type { CSSProperties } from "react";
import { useI18n } from "../lib/i18n";
import type { PendingApproval } from "../lib/daemonBridge";
import { Dialog } from "./Dialog";

// 三块各自的份量：标题小、正文正常、命令等宽可选中。份量是这张对话框的唯一职
// 责之一——三行同字号同灰色时，宿主看不出哪一行是要害（rant 2026-11-30T20:44:24）。
const BLOCK: CSSProperties = { marginBottom: 10 };
const LABEL: CSSProperties = {
  color: "var(--text-3)",
  fontSize: "var(--fs-secondary)",
  marginBottom: 2,
};
const BODY: CSSProperties = {
  color: "var(--text-1)",
  fontSize: "var(--fs-secondary)",
  whiteSpace: "pre-wrap",
};
const SUBJECT: CSSProperties = {
  ...BODY,
  margin: 0,
  fontFamily: "var(--font-mono, ui-monospace, monospace)",
  userSelect: "text",
};
const MEANING: CSSProperties = { color: "var(--text-3)", fontSize: "var(--fs-secondary)" };

/**
 * ApprovalDialog — daemon 的提权提问（rant 2026-09-29T15:52:38.987951+08:00，要求 1）。
 *
 * 这不是一条可忽略的通知：daemon 正**阻塞**在这个问题上 —— 一条被要求在其上运行
 * 的受限命令在等答复，而「没有任何答复」按 fail-closed 规则就是拒绝。因此：
 *
 * - **只有两个出口，且两条都作答**：批准 / 拒绝，以及 ESC（= 拒绝）。组件没有
 *   「稍后再说」的第三条路 —— 静默地与同意是不同的两件事，而这里最坏的一种解读
 *   必须不可能发生：不回答永远不会变成批准（daemon 侧超时同样落到拒绝）。
 * - **daemon 说了什么就显示什么，但不把它的排版当成唯一的排版**（rant
 *   2026-11-30T20:44:24）：帧里带 `parts` 时，要执行的、放开哪一档、为什么各
 *   成一块，每块有自己的份量——宿主在放开一条边界，得先看清放开的是什么。没有
 *   `parts` 的老帧仍把 `question` 原样显示（`pre-wrap` 保留换行）。两种情况都
 *   不另写句子：块显示的就是 daemon 发来的那批字段。
 */
export interface ApprovalDialogProps {
  /** daemon 正在等答复的提问；null = 没有未决提问。 */
  request: PendingApproval | null;
  /** 作答（true=批准，false=拒绝）。作答后对话框即关闭。 */
  onAnswer: (approved: boolean) => void;
}

export function ApprovalDialog({ request, onAnswer }: ApprovalDialogProps) {
  const { t } = useI18n();
  if (!request) return null;

  // ESC / 关闭等同于拒绝：daemon 侧的超时也已经落到拒绝，所以这是同一个答案的
  // 两种到达方式，而不是一个额外的「不理它」。组件不持有自己的可见状态 ——
  // 提问是否还在屏幕上由 store 决定，作答即清空（调用方的 respondApproval）。
  const parts = request.parts;

  /**
   * 一档的含义：界面认识这一档时用自己的译文，不认识的档照搬 daemon 那句。
   *
   * `t` 对缺失的键原样返回键名，所以「译文 === 键」就是「没有这条译文」——判据
   * 不用另立一份「已翻译的档位」清单，那种清单漏一个档就会把键名当含义显示。
   */
  const meaningOf = (tier: string, meaning: string) => {
    const key = `approval.tierMeaning.${tier}`;
    const translated = t(key);
    return translated === key ? meaning : translated;
  };

  return (
    <Dialog
      open
      title={t("approval.title")}
      onClose={() => onAnswer(false)}
      testId="approval-dialog"
      actions={
        <>
          <button
            type="button"
            className="btn btn-ghost"
            data-testid="approval-deny"
            onClick={() => onAnswer(false)}
          >
            {t("approval.deny")}
          </button>
          <button
            type="button"
            className="btn btn-primary"
            data-testid="approval-allow"
            onClick={() => onAnswer(true)}
          >
            {t("approval.allow")}
          </button>
        </>
      }
    >
      {parts ? (
        <>
          <div className="approval-block" data-testid="approval-subject" style={BLOCK}>
            <div style={LABEL}>{t("approval.subject")}</div>
            <pre style={SUBJECT}>{parts.subject}</pre>
          </div>
          <div className="approval-block" data-testid="approval-tier" style={BLOCK}>
            <div style={LABEL}>{t("approval.tier")}</div>
            <div style={BODY}>
              {parts.fromTier} → {parts.toTier}
            </div>
            <div style={MEANING}>{meaningOf(parts.fromTier, parts.fromMeaning)}</div>
            <div style={MEANING}>{meaningOf(parts.toTier, parts.toMeaning)}</div>
          </div>
          <div className="approval-block" data-testid="approval-reason" style={BLOCK}>
            <div style={LABEL}>{t("approval.reason")}</div>
            <div style={BODY}>{parts.justification}</div>
          </div>
        </>
      ) : (
        <p
          className="approval-question"
          data-testid="approval-question"
          style={BODY}
        >
          {request.question}
        </p>
      )}
      <p
        className="approval-hint"
        data-testid="approval-hint"
        style={{ color: "var(--text-3)", fontSize: "var(--fs-secondary)" }}
      >
        {t("approval.silenceIsDenial")}
      </p>
    </Dialog>
  );
}
