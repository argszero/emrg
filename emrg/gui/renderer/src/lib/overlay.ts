/**
 * overlay.ts — 哪些 DOM 浮层正开着（宿主 2026-12-18）。
 *
 * 右栏的 HTML 预览是一个 Electron 原生视图（`WebContentsView`），它永远画在 DOM **之上**：
 * 网页上那些 fixed 定位的对话框、搜索浮层，只要和它重叠就被整块盖住。DOM 里的东西没法把
 * 自己抬到原生视图上面，所以唯一正确的做法是让原生视图在浮层出现时让位。
 *
 * 谁开谁登记：`Dialog`（所有对话框共用的外壳）、`SearchOverlay`、`UsageRanking`、
 * `AnnotationMode`、`ImageOverlay` 在打开期间各占一格计数。`EditorPanel` 订阅这个计数，
 * 把它报给主进程（`browserObscured`），主进程据此隐藏/恢复视图。
 */
import { useEffect } from "react";

let open = 0;
const subscribers = new Set<() => void>();

function emit(): void {
  for (const cb of subscribers) cb();
}

/** 订阅计数变化；返回退订函数。与 `useSyncExternalStore` 同用。 */
export function subscribeOverlays(cb: () => void): () => void {
  subscribers.add(cb);
  return () => {
    subscribers.delete(cb);
  };
}

/** 现在开着几层浮层。 */
export function overlayCount(): number {
  return open;
}

/** 占一格；返回释放函数（可重复调用，只释放一次）。 */
export function pushOverlay(): () => void {
  open += 1;
  emit();
  let released = false;
  return () => {
    if (released) return;
    released = true;
    open -= 1;
    emit();
  };
}

/** 组件用：`active` 为真的期间占一格。 */
export function useOverlay(active: boolean): void {
  useEffect(() => {
    if (!active) return;
    return pushOverlay();
  }, [active]);
}
