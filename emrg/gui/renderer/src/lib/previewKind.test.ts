import { describe, expect, it } from "vitest";
import { extensionOf, needsBytes, previewKindOf } from "./previewKind";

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
    for (const name of ["a.docx", "a.doc", "a.pptx", "a.ppt"]) {
      expect(previewKindOf(`/docs/${name}`)).toBe("office");
    }
  });

  it("everything else stays text", () => {
    for (const name of ["a.ts", "a.py", "a.md", "a.json", "README", ".gitignore"]) {
      expect(previewKindOf(`/src/${name}`)).toBe("text");
    }
  });

  it("only the text kind is read through the paged reader", () => {
    expect(needsBytes("pdf")).toBe(true);
    expect(needsBytes("sheet")).toBe(true);
    expect(needsBytes("office")).toBe(true);
    expect(needsBytes("text")).toBe(false);
  });
});
