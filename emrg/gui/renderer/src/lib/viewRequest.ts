/**
 * viewRequest — 登录闸门请主界面把页面切到设置（宿主 2026-12-30）。
 *
 * 闸门与 Shell 是 App 下并列的两个兄弟节点，谁也不握谁的 state：闸门里「去设置填 Key」
 * 那颗按钮要换的是 Shell 的 activeView。这一条就是它们之间唯一的线——一张模块级的订阅表，
 * 闸门发一个页面名，Shell 收到就切过去。
 */

export type ViewRequest = "settings";

const listeners = new Set<(view: ViewRequest) => void>();

/** 闸门这一侧：请主界面换到这一页。没有 Shell 在听（测试里）就是一次空发。 */
export function requestView(view: ViewRequest): void {
  for (const listener of [...listeners]) listener(view);
}

/** Shell 这一侧：收，并给出退订函数，交给 effect 的清理。 */
export function onViewRequest(listener: (view: ViewRequest) => void): () => void {
  listeners.add(listener);
  return () => {
    listeners.delete(listener);
  };
}
