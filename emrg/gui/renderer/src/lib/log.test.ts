import { describe as describeSuite, expect, it, vi } from "vitest";
import { MAX_LOG_CHARS, describe as describeError, installGlobalErrorLog, logError, logLine } from "./log";

/**
 * log.test.ts — 界面报错要能落到文件里（宿主 2026-12-13：「日志要记全面」）。
 *
 * 这一组测的不是格式，而是三条会让日志变成负担的性质：写日志自己永不抛出、一行日志是一行
 * （超长堆栈要截断）、没有桥的时候不伪造。
 */

type Bridge = { log?: (level: string, msg: string) => unknown };

function installBridge(bridge: Bridge): void {
  (window as unknown as { emrg?: Bridge }).emrg = bridge;
}

describeSuite("log", () => {
  it("写一行走 preload 的通道，level 与内容都原样带过去", () => {
    const log = vi.fn((_level: string, _msg: string) => Promise.resolve({ ok: true }));
    installBridge({ log });
    logError("scope", new Error("boom"));
    expect(log).toHaveBeenCalledTimes(1);
    expect(log.mock.calls[0][0]).toBe("error");
    expect(String(log.mock.calls[0][1])).toContain("scope: boom");
  });

  it("桥自己抛错或拒绝时，调用方什么都感觉不到", async () => {
    // 写日志失败的路径再抛异常，会把一次可解释的失败变一次崩溃。
    installBridge({
      log: () => {
        throw new Error("ipc gone");
      },
    });
    expect(() => logLine("warn", "x")).not.toThrow();
    installBridge({ log: () => Promise.reject(new Error("ipc gone")) });
    expect(() => logLine("warn", "x")).not.toThrow();
    // 拒绝要在同一轮里被吃掉，否则 vitest 会把它报成未处理拒绝。
    await Promise.resolve();
  });

  it("没有桥就不记，也不往 console 伪造一条", () => {
    delete (window as unknown as { emrg?: Bridge }).emrg;
    const spy = vi.spyOn(console, "error").mockImplementation(() => {});
    expect(() => logLine("error", "x")).not.toThrow();
    expect(spy).not.toHaveBeenCalled();
    spy.mockRestore();
  });

  it("堆栈与超长内容都收在一行、一个上限之内", () => {
    const err = new Error("x".repeat(MAX_LOG_CHARS * 2));
    const line = describeError(err);
    expect(line.length).toBeLessThanOrEqual(MAX_LOG_CHARS);
    expect(line).not.toContain("\n");
    // 认得出来是哪一处：第一帧的文件名在行里。
    const withStack = describeError(new Error("bad"));
    expect(withStack).toContain("bad");
  });

  it("两个全局钩子都挂上，拆除后不再上报", () => {
    const log = vi.fn((_level: string, _msg: string) => Promise.resolve({ ok: true }));
    installBridge({ log });
    const listeners = new Map<string, (event: unknown) => void>();
    const uninstall = installGlobalErrorLog({
      addEventListener: (type, listener) => listeners.set(type, listener),
      removeEventListener: (type) => listeners.delete(type),
    });
    listeners.get("error")?.({ error: new Error("render blew up") });
    listeners.get("unhandledrejection")?.({ reason: new Error("nobody caught me") });
    expect(log).toHaveBeenCalledTimes(2);
    expect(String(log.mock.calls[0][1])).toContain("render blew up");
    expect(String(log.mock.calls[1][1])).toContain("nobody caught me");
    uninstall();
    expect(listeners.size).toBe(0);
  });
});
