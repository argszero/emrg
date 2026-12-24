import { describe, expect, it } from "vitest";
import {
  CMD_MENU_CLOSED,
  collectImageFiles,
  declaredTypes,
  declaresImageOrFile,
  imagePlaceholder,
  menuForPrefix,
  menuForInput,
  menuNavigate,
  resolveSendImages,
  toSafeImageLabel,
  withdrawQueued,
} from "./composer";

/**
 * composer.test.ts — 补全菜单状态机 + 撤回排队消息的出口（Batch 2 remainder）。
 * 镜像 vanilla app.js：CommandMenu（480-526）/ keydown 导航（~1710-1735）。
 *
 * 客户端不再记队列：`inbox` 帧整条重画（`daemonBridge.test.ts` 与
 * `transcript.test.ts` 的 `setInbox` 用例），这里只留「请 daemon 撤掉一封」那一条
 * 出口（`withdraw_message`，经 `emrg:cancelQueued` IPC）。
 */
const identity = (k: string): string => k;

describe("menuForPrefix", () => {
  it("returns matching completions with index 0 (vanilla showCmdMenu)", () => {
    const m = menuForPrefix("/c", identity);
    expect(m.items.length).toBeGreaterThan(0);
    expect(m.items[0].cmd.startsWith("/c")).toBe(true);
    expect(m.index).toBe(0);
    expect(m.items.every((it) => it.cmd.startsWith("/c"))).toBe(true);
  });

  it("closes menu when no match (vanilla: items.length===0 → hideCmdMenu)", () => {
    expect(menuForPrefix("/zzz", identity)).toBe(CMD_MENU_CLOSED);
  });

  it("full command prefix narrows to the single command", () => {
    const m = menuForPrefix("/clear", identity);
    expect(m.items.map((it) => it.cmd)).toEqual(["/clear"]);
  });

  it("hint is resolved through the injected translate fn", () => {
    const t = (k: string): string => `[${k}]`;
    const m = menuForPrefix("/clear", t);
    expect(m.items[0].hint).toBe("[cmd.clear.hint]");
  });
});

/**
 * 「什么时候该有清单」只有这一处判断（issue #3078 第 3、4 条）：三条界线各自是一条测试，
 * 因为三条里任何一条漏掉，症状都不同——漏掉空格是清单死不走开，漏掉打全是回车被吞。
 */
describe("menuForInput", () => {
  it("不在指令词上就没有清单：不以 / 开头", () => {
    expect(menuForInput("hello", identity)).toBe(CMD_MENU_CLOSED);
    expect(menuForInput("", identity)).toBe(CMD_MENU_CLOSED);
    expect(menuForInput("   ", identity)).toBe(CMD_MENU_CLOSED);
  });

  it("出现空白就没有清单——判的是原文，不是去掉空白后的文本", () => {
    // `/help ` 去空白之后还是 `/help`，拿它去判会把清单重新弹出来
    expect(menuForInput("/help ", identity)).toBe(CMD_MENU_CLOSED);
    expect(menuForInput("/help x", identity)).toBe(CMD_MENU_CLOSED);
  });

  it("指令名打全就没有清单（回车要交给执行，不许被清单截住）", () => {
    expect(menuForInput("/clear", identity)).toBe(CMD_MENU_CLOSED);
    expect(menuForInput("/CLEAR", identity)).toBe(CMD_MENU_CLOSED);
  });

  it("前缀没打全时按前缀过滤，选中第 0 项", () => {
    const m = menuForInput("/c", identity);
    expect(m.items.length).toBeGreaterThan(0);
    expect(m.index).toBe(0);
    expect(m.items.every((it) => it.cmd.startsWith("/c"))).toBe(true);
  });
});

describe("menuNavigate", () => {
  const t = identity;
  const m = menuForPrefix("/c", t);

  it("ArrowDown wraps forward (vanilla (index+1) % n)", () => {
    const next = menuNavigate(m, 1);
    expect(next.index).toBe(1);
    const wrapped = menuNavigate({ items: m.items, index: m.items.length - 1 }, 1);
    expect(wrapped.index).toBe(0);
  });

  it("ArrowUp wraps backward (vanilla (index-1+n) % n)", () => {
    const prev = menuNavigate({ items: m.items, index: 0 }, -1);
    expect(prev.index).toBe(m.items.length - 1);
    const prev2 = menuNavigate({ items: m.items, index: 2 }, -1);
    expect(prev2.index).toBe(1);
  });

  it("closed menu navigation is a no-op", () => {
    expect(menuNavigate(CMD_MENU_CLOSED, 1)).toBe(CMD_MENU_CLOSED);
    expect(menuNavigate(CMD_MENU_CLOSED, -1)).toBe(CMD_MENU_CLOSED);
  });

  it("is immutable — original state unchanged", () => {
    const next = menuNavigate(m, 1);
    expect(next).not.toBe(m);
    expect(m.index).toBe(0);
  });
});

/* ── 图片附加纯函数（rant 2026-09-02T15:23:53：GUI 粘贴/拖拽图片）── */

describe("imagePlaceholder / toSafeImageLabel", () => {
  it("builds the TUI-identical literal placeholder", () => {
    expect(imagePlaceholder("shot")).toBe("[📷 shot]");
    expect(imagePlaceholder("Image 1")).toBe("[📷 Image 1]");
  });

  it("sanitizes labels like TUI safe_label (alnum/._- else _, cap 40, strip trailing ._)", () => {
    expect(toSafeImageLabel("my photo")).toBe("my_photo");
    expect(toSafeImageLabel("a.b")).toBe("a.b");
    expect(toSafeImageLabel("x__.")).toBe("x"); // rstrip 语义同 TUI：清整段尾部 ._
    expect(toSafeImageLabel("!!!")).toBe("image");
    expect(toSafeImageLabel("")).toBe("image");
    expect(toSafeImageLabel("🙂")).toBe("image");
    expect(toSafeImageLabel("a".repeat(60)).length).toBe(40);
  });
});

describe("resolveSendImages", () => {
  const img = (label: string, path = `/p/${label}.png`, mime = "image/png") => ({ path, label, mime });

  it("keeps images whose placeholder is still in the text, computing positions (TUI semantics)", () => {
    const pending = [img("[📷 a]"), img("[📷 b]")];
    const out = resolveSendImages(pending, "lead [📷 b] tail [📷 a] end");
    // both kept; positions = indexOf literal label; sorted ascending
    expect(out.map((i) => i.label)).toEqual(["[📷 b]", "[📷 a]"]);
    expect(out[0].position).toBe("lead ".length);
    expect(out[1].position).toBe("lead [📷 b] tail ".length);
  });

  it("drops images whose placeholder was deleted from the text", () => {
    const pending = [img("[📷 kept]"), img("[📷 gone]")];
    const out = resolveSendImages(pending, "only [📷 kept] here");
    expect(out).toHaveLength(1);
    expect(out[0].label).toBe("[📷 kept]");
    expect(out[0].position).toBe(5);
  });

  it("returns empty array when nothing remains", () => {
    expect(resolveSendImages([img("[📷 a]")], "no placeholders here")).toEqual([]);
    expect(resolveSendImages([], "text")).toEqual([]);
  });
});

describe("collectImageFiles — 粘贴/拖拽事件的两个面都取", () => {
  const png = new File(["x"], "shot.png", { type: "image/png" });
  const tiff = new File(["x"], "shot.tiff", { type: "image/tiff" });

  it("finds images in `files` (the drag shape)", () => {
    expect(collectImageFiles({ files: [png] })).toEqual([png]);
  });

  it("finds images in `items` when `files` is empty (the paste shape Chromium delivers)", () => {
    // 本文件守护的正是这一条：只读 files 会得到空数组，于是 handlePaste 静默 return false，
    // 宿主看到「Cmd+V 没有任何效果」而日志里一行都没有（rant 2026-09-30T09:35:04）。
    const carrier = {
      files: [] as File[],
      items: [{ kind: "file", type: "image/png", getAsFile: () => png }],
    };
    expect(collectImageFiles(carrier)).toEqual([png]);
  });

  it("reads `files` and adds nothing from `items` on top of it", () => {
    // `items` is the fallback, not a second pile: when `files` carries an image, `items` is
    // the same file seen from another face and must not contribute an extra entry.
    const carrier = {
      files: [png],
      items: [
        { kind: "file", type: "image/png", getAsFile: () => png },
        { kind: "file", type: "image/tiff", getAsFile: () => tiff },
      ],
    };
    expect(collectImageFiles(carrier)).toEqual([png]);
  });

  it("counts one pasted image once, though the two faces hand back different File objects", () => {
    // The real paste shape, and the defect it caused: Chromium exposes the clipboard image
    // through both faces as **two distinct `File` objects with the same content**, so
    // identity de-duplication let both through and one paste became two attachments
    // (`attach 2 file(s)` on every paste in the log). Same name, size and type, two objects.
    const fromFiles = new File(["x"], "image.png", { type: "image/png" });
    const fromItems = new File(["x"], "image.png", { type: "image/png" });
    expect(fromFiles).not.toBe(fromItems);
    const carrier = {
      files: [fromFiles],
      items: [{ kind: "file", type: "image/png", getAsFile: () => fromItems }],
    };
    const out = collectImageFiles(carrier);
    expect(out).toHaveLength(1);
    expect(out[0]).toBe(fromFiles);
  });

  it("keeps a genuine multi-file drag, including two files with the same name and type", () => {
    // Nothing here de-duplicates by content: `files` is what the user handed over, so two
    // distinct files stay two.
    const second = new File(["x"], "shot.png", { type: "image/png" });
    expect(collectImageFiles({ files: [png, second] })).toEqual([png, second]);
  });

  it("ignores non-image carriers (string items, text kinds, nulls)", () => {
    const carrier = {
      files: [new File(["t"], "a.txt", { type: "text/plain" })],
      items: [
        { kind: "string", type: "text/plain", getAsFile: () => null },
        { kind: "file", type: "text/plain", getAsFile: () => new File(["t"], "b.txt", { type: "text/plain" }) },
        { kind: "file", type: "image/png", getAsFile: () => null },
      ],
    };
    expect(collectImageFiles(carrier)).toEqual([]);
  });

  it("is null-safe and typeless-safe (a File with no type is not an image)", () => {
    expect(collectImageFiles(null)).toEqual([]);
    expect(collectImageFiles(undefined)).toEqual([]);
    expect(collectImageFiles({})).toEqual([]);
    expect(collectImageFiles({ files: [new File(["x"], "noext")] })).toEqual([]);
  });
});

describe("declaredTypes / declaresImageOrFile — 「声明了却没取到」要说得出来", () => {
  it("reads the declared types off the carrier", () => {
    expect(declaredTypes({ types: ["Files", "text/plain"] })).toEqual(["Files", "text/plain"]);
    expect(declaredTypes(null)).toEqual([]);
    expect(declaredTypes({})).toEqual([]);
  });

  it("treats Files and image/* as an image-or-file declaration, text as none", () => {
    expect(declaresImageOrFile(["Files"])).toBe(true);
    expect(declaresImageOrFile(["image/tiff"])).toBe(true);
    expect(declaresImageOrFile(["text/plain", "text/html"])).toBe(false);
    expect(declaresImageOrFile([])).toBe(false);
  });
});

/**
 * 撤掉**一条**排队消息（issue #3204）：客户端不再记队列，这一条出口只做两件事 ——
 * 本地立刻撤掉那一行的标记（不等一个往返），再请 daemon 用 `withdraw_message` 撤。
 */
describe("withdrawQueued", () => {
  it("先撤本地标记，再请 daemon 撤（sessionId + requestId）", async () => {
    const calls: Array<{ rid: string; position: number | null; sid?: string | null }> = [];
    const sent: Array<{ sessionId: string | null; requestId: string }> = [];
    await withdrawQueued(
      { setQueuedPosition: (rid, position, sid) => { calls.push({ rid, position, sid }); } },
      "s1",
      "r2",
      async (payload) => { sent.push(payload); },
    );
    expect(calls).toEqual([{ rid: "r2", position: null, sid: "s1" }]);
    expect(sent).toEqual([{ sessionId: "s1", requestId: "r2" }]);
  });

  it("daemon 没撤成（IPC 抛错）时本地标记照样已撤，不把错抛给调用方", async () => {
    const calls: Array<{ rid: string; position: number | null }> = [];
    await expect(withdrawQueued(
      { setQueuedPosition: (rid, position) => { calls.push({ rid, position }); } },
      "s1",
      "r2",
      async () => { throw new Error("disconnected"); },
    )).resolves.toBeUndefined();
    expect(calls).toEqual([{ rid: "r2", position: null }]);
  });
});
