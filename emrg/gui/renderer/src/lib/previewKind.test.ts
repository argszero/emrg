import { describe, expect, it } from "vitest";
import { extensionOf, mediaMimeOf, needsBytes, previewKindOf } from "./previewKind";

describe("extensionOf", () => {
  it("takes the last segment after the dot, lowercased", () => {
    expect(extensionOf("/a/b/Report.PDF")).toBe("pdf");
    expect(extensionOf("C:\\Users\\me\\Sheet.XLSX")).toBe("xlsx");
    expect(extensionOf("plain")).toBe("");
  });

  it("a leading dot is a name, not an extension", () => {
    expect(extensionOf("/home/me/.gitignore")).toBe("");
    expect(extensionOf("/home/me/.env.local")).toBe("local");
  });

  it("a trailing dot is not an extension", () => {
    expect(extensionOf("/home/me/file.")).toBe("");
  });
});

describe("previewKindOf", () => {
  it("pdf is its own kind", () => {
    expect(previewKindOf("/docs/paper.pdf")).toBe("pdf");
    expect(previewKindOf("/docs/paper.PDF")).toBe("pdf");
  });

  it("spreadsheets and delimited text are sheets", () => {
    for (const name of ["a.xlsx", "a.xls", "a.csv", "a.tsv"]) {
      expect(previewKindOf(`/data/${name}`)).toBe("sheet");
    }
  });

  it("Word and PowerPoint are the office kind (converted on the owning machine)", () => {
    for (const name of ["a.doc", "a.pptx", "a.ppt"]) {
      expect(previewKindOf(`/docs/${name}`)).toBe("office");
    }
  });

  it("everything else stays text", () => {
    for (const name of ["a.ts", "a.py", "a.md", "a.json", "README", ".gitignore"]) {
      expect(previewKindOf(`/src/${name}`)).toBe("text");
    }
  });

  it("pictures and videos are kinds of their own", () => {
    for (const name of ["a.png", "a.JPG", "a.jpeg", "a.gif", "a.webp", "a.bmp", "a.ico", "a.avif"]) {
      expect(previewKindOf(`/pics/${name}`)).toBe("image");
    }
    for (const name of ["a.mp4", "a.webm", "a.mov", "a.m4v", "a.ogv", "a.mkv"]) {
      expect(previewKindOf(`/clips/${name}`)).toBe("video");
    }
  });

  it("svg stays text: it is a picture written in words, and the words are what gets edited", () => {
    expect(previewKindOf("/pics/icon.svg")).toBe("text");
  });

  it("every media extension carries the MIME <img> / <video> needs to decode it", () => {
    expect(mediaMimeOf("/pics/Shot.PNG")).toBe("image/png");
    expect(mediaMimeOf("/pics/a.jpeg")).toBe("image/jpeg");
    expect(mediaMimeOf("/clips/a.mov")).toBe("video/quicktime");
    expect(mediaMimeOf("/clips/a.mp4")).toBe("video/mp4");
    expect(mediaMimeOf("/src/a.ts")).toBe("application/octet-stream");
  });

  it("only the text kind is read through the paged reader", () => {
    expect(needsBytes("pdf")).toBe(true);
    expect(needsBytes("sheet")).toBe(true);
    expect(needsBytes("office")).toBe(true);
    expect(needsBytes("image")).toBe(true);
    expect(needsBytes("video")).toBe(true);
    expect(needsBytes("text")).toBe(false);
  });
});
