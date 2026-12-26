import { describe, expect, it } from "vitest";
import {
  extractImagePaths,
  imageAttachmentPaths,
  isHostAbsolutePath,
  isRemoteSessionId,
  rewriteImagePaths,
} from "./remoteImage";

/**
 * remoteImage.ts — 远程会话实时答复里那张图（宿主 2026-12-26）。
 *
 * 宿主的原话：要显示远程图片，当然包含历史和实时，只改历史就是理解偏差（记过一次）。
 * 这一份钉住「从正文里认出哪些路径要取」与「按主进程答回的映射怎么改」——取字节那半边
 * 在 main（`emrg/gui/test/remote-image.test.js`），接线那半边在 daemonBridge 的测试里。
 */

describe("remoteImage", () => {
  it("isRemoteSessionId：只有 remote| 前缀的会话 id 是远程会话", () => {
    expect(isRemoteSessionId("remote|m|s1")).toBe(true);
    expect(isRemoteSessionId("s1")).toBe(false);
    expect(isRemoteSessionId(null)).toBe(false);
    expect(isRemoteSessionId("")).toBe(false);
  });

  it("isHostAbsolutePath：根绝对与盘符是那台机器上的路径，相对/http/data: 不是", () => {
    expect(isHostAbsolutePath("/Users/x/tmp/a.png")).toBe(true);
    expect(isHostAbsolutePath("C:\\Users\\x\\a.png")).toBe(true);
    expect(isHostAbsolutePath("D:/work/a.png")).toBe(true);
    expect(isHostAbsolutePath("tmp/a.png")).toBe(false);
    expect(isHostAbsolutePath("https://x/a.png")).toBe(false);
    expect(isHostAbsolutePath("data:image/png;base64,AAA")).toBe(false);
  });

  it("extractImagePaths：只取 Markdown 图片里的绝对路径，去重且保持出现顺序", () => {
    const text = [
      "![a](/Users/x/sessions/s1/tmp/pc-top.jpg)",
      "![b](C:\\Users\\x\\tmp\\shot.png)",
      "![c](https://x/y.png) ![d](rel/z.png) ![e](data:image/png;base64,AA)",
      "![again](/Users/x/sessions/s1/tmp/pc-top.jpg)",
    ].join("\n");
    expect(extractImagePaths(text)).toEqual([
      "/Users/x/sessions/s1/tmp/pc-top.jpg",
      "C:\\Users\\x\\tmp\\shot.png",
    ]);
    expect(extractImagePaths("没有图")).toEqual([]);
    expect(extractImagePaths(undefined)).toEqual([]);
  });

  it("rewriteImagePaths：映射到的换成本机副本，没映射到的原样（alt 与 title 都不动）", () => {
    const text =
      '![PC 顶部](/remote/tmp/a.jpg "标题") 和 ![取不回的](/remote/tmp/gone.png) 还有 ![外链](https://x/y.png)';
    const out = rewriteImagePaths(text, { "/remote/tmp/a.jpg": "/cache/aaaa.jpg" });
    expect(out).toBe(
      '![PC 顶部](/cache/aaaa.jpg "标题") 和 ![取不回的](/remote/tmp/gone.png) 还有 ![外链](https://x/y.png)',
    );
    // 空映射、没有图：一个字不改
    expect(rewriteImagePaths(text, {})).toBe(text);
    expect(rewriteImagePaths("纯文字", { "/a.png": "/b.png" })).toBe("纯文字");
  });

  it("rewriteImagePaths：原型上的键不算映射（路径叫 constructor 也不改）", () => {
    const text = "![x](constructor)";
    expect(rewriteImagePaths(text, {})).toBe(text);
  });

  it("imageAttachmentPaths：用户那一行带的图路径同样只挑绝对路径", () => {
    expect(
      imageAttachmentPaths([
        { path: "/Users/x/images/a.png", label: "a" },
        { path: "https://x/y.png", label: "b" },
        { label: "no path" },
      ]),
    ).toEqual(["/Users/x/images/a.png"]);
    expect(imageAttachmentPaths(undefined)).toEqual([]);
  });
});
