/**
 * log.ts — 界面的错误要落到文件里，而不是只进 console。
 *
 * 宿主 2026-12-13：「你日志要记全面，方便报错时找原因。」这一条之前不成立：preload 早就
 * 有 `window.emrg.log`，main 早就有 `emrg:log` 处理器，两者之间却没有任何调用者——一次
 * 渲染崩溃只走 `console.error`，而打包后的应用没有终端，那行字进不了任何文件。于是宿主
 * 报「点了没反应」时，两边日志都干干净净。
 *
 * 这里的规则有三条，对应三次误判：
 * - **一条日志失败绝不影响功能**：写日志的路径自己永不抛出，桥没有、返回拒绝都一样；
 * - **一条日志是一行**：堆栈只留前几帧，消息截到上限，否则一次崩溃把整份文件刷掉；
 * - **没有桥就不记，不编**：不往 console 伪造一条「已记录」。
 */

export type LogLevel = "info" | "warn" | "error" | "debug";

/** 一次日志最多带多少字符。main 那一侧还会再截一次，这里先守住成本。 */
export const MAX_LOG_CHARS = 1200;

interface LogBridge {
  log?: (level: string, msg: string) => unknown;
}

function bridge(): LogBridge | undefined {
  if (typeof window === "undefined") return undefined;
  return (window as unknown as { emrg?: LogBridge }).emrg;
}

/**
 * 写一行日志。永不抛出：写日志失败的路径再去抛异常，会把一次可解释的失败变成一次崩溃。
 */
export function logLine(level: LogLevel, msg: string): void {
  const b = bridge();
  if (!b?.log) return;
  try {
    const answer = b.log(level, msg.slice(0, MAX_LOG_CHARS));
    // preload 的通道是 `ipcRenderer.invoke`，也就是一个 promise：它的拒绝同样不能漏到
    // 调用方——那正是「轮询抛出去没人接」这一类缺陷的形状。
    if (answer && typeof (answer as Promise<unknown>).catch === "function") {
      void (answer as Promise<unknown>).catch(() => undefined);
    }
  } catch {
    /* 日志不可用时什么都不做，功能照旧 */
  }
}

/** 把任意一个抛出物读成一句可贴进日志的话：消息，加上前几帧。 */
export function describe(err: unknown): string {
  if (err === null || err === undefined) return "(no error value)";
  if (typeof err === "string") return err.slice(0, MAX_LOG_CHARS);
  if (typeof err === "object") {
    const e = err as { message?: unknown; stack?: unknown };
    const message = typeof e.message === "string" ? e.message : String(err);
    const stack = typeof e.stack === "string" ? e.stack : "";
    // 堆栈的第一行通常重复消息，跳过它；留四帧足够认出是哪一处。
    const frames = stack
      .split("\n")
      .filter((line) => line.trim() && !line.includes(message))
      .slice(0, 4)
      .map((line) => line.trim())
      .join(" | ");
    const line = frames ? `${message} @ ${frames}` : message;
    return line.slice(0, MAX_LOG_CHARS);
  }
  return String(err).slice(0, MAX_LOG_CHARS);
}

/** 记一次失败，带上它发生在哪。 */
export function logError(scope: string, err: unknown): void {
  logLine("error", `${scope}: ${describe(err)}`);
}

interface ErrorTarget {
  addEventListener: (type: string, listener: (event: unknown) => void) => void;
  removeEventListener: (type: string, listener: (event: unknown) => void) => void;
}

/**
 * 挂上两个全局钩子，返回拆除函数。
 *
 * `error` 抓同步抛出与资源加载失败，`unhandledrejection` 抓没人接的 promise——后者正是
 * 0.3.101 那一类静默停摆的形状：定时器还在跑，异常凭空消失，界面上没有第二句话。
 */
export function installGlobalErrorLog(target?: ErrorTarget): () => void {
  const t = target ?? (typeof window === "undefined" ? undefined : (window as unknown as ErrorTarget));
  if (!t) return () => {};
  const onError = (event: unknown): void => {
    const e = event as { error?: unknown; message?: unknown };
    logError("window.error", e?.error ?? e?.message ?? "(no detail)");
  };
  const onRejection = (event: unknown): void => {
    const e = event as { reason?: unknown };
    logError("unhandledrejection", e?.reason ?? "(no reason)");
  };
  try {
    t.addEventListener("error", onError);
    t.addEventListener("unhandledrejection", onRejection);
  } catch {
    return () => {};
  }
  return () => {
    try {
      t.removeEventListener("error", onError);
      t.removeEventListener("unhandledrejection", onRejection);
    } catch {
      /* 拆除失败无可挽回，也不必抛 */
    }
  };
}
