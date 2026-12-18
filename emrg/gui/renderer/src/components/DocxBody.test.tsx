import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { I18nProvider } from "../lib/i18n";
import { DocxBody } from "./DocxBody";

const { renderAsync } = vi.hoisted(() => ({ renderAsync: vi.fn() }));
vi.mock("docx-preview", () => ({ renderAsync }));

function wrap(node: ReactNode) {
  return <I18nProvider lang="en">{node}</I18nProvider>;
}

afterEach(() => {
  cleanup();
  renderAsync.mockReset();
});

describe("DocxBody", () => {
  it("hands the bytes over as a blob and lays the document out in the container", async () => {
    renderAsync.mockImplementation(async (_blob: Blob, body: HTMLElement) => {
      const p = document.createElement("p");
      p.textContent = "论文正文";
      body.appendChild(p);
      return [];
    });
    const data = new TextEncoder().encode("PK fake docx");
    render(wrap(<DocxBody bytes={data} />));
    await waitFor(() =>
      expect(screen.getByTestId("doc-docx").textContent).toContain("论文正文"),
    );
    const call = renderAsync.mock.calls[0];
    expect(call[0]).toBeInstanceOf(Blob);
    expect((call[0] as Blob).size).toBe(data.length);
    expect(call[1]).toBeInstanceOf(HTMLElement);
    expect((call[3] as { className: string }).className).toBe("doc-docx-page");
  });

  it("reports why a document could not be laid out", async () => {
    renderAsync.mockRejectedValueOnce(new Error("not a zip"));
    render(wrap(<DocxBody bytes={new Uint8Array([1, 2, 3])} />));
    await waitFor(() => expect(screen.getByTestId("doc-docx-failed")).toBeTruthy());
    expect(screen.getByTestId("doc-docx-failed").textContent).toContain("not a zip");
  });
});
