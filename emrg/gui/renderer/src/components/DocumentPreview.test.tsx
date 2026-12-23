import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { I18nProvider } from "../lib/i18n";
import { DocumentPreview } from "./DocumentPreview";

/** The pdf body is replaced: jsdom has no canvas, and this file is about the dispatcher. */
vi.mock("./PdfBody", () => ({
  PdfBody: ({ bytes }: { bytes: Uint8Array }) => (
    <div data-testid="doc-pdf" data-size={bytes.length} />
  ),
}));

/** docx-preview needs a real layout engine; the dispatcher only has to hand the bytes over. */
vi.mock("./DocxBody", () => ({
  DocxBody: ({ bytes }: { bytes: Uint8Array }) => (
    <div data-testid="doc-docx" data-size={bytes.length} />
  ),
}));

function wrap(node: ReactNode) {
  return <I18nProvider lang="en">{node}</I18nProvider>;
}

const bytes = (text: string) => new TextEncoder().encode(text);

afterEach(() => cleanup());

describe("DocumentPreview", () => {
  it("a build with no byte channel says so instead of hanging on a spinner", () => {
    render(wrap(<DocumentPreview path="/docs/paper.pdf" loadBytes={undefined} />));
    expect(screen.getByTestId("doc-preview-unavailable")).toBeTruthy();
  });

  it("PowerPoint without a converter states the missing conversion rather than pretending to open", () => {
    const loadBytes = vi.fn();
    render(wrap(<DocumentPreview path="/docs/slides.pptx" loadBytes={loadBytes} />));
    expect(screen.getByTestId("doc-preview-office")).toBeTruthy();
    expect(loadBytes).not.toHaveBeenCalled();
  });

  it("a .docx is laid out in the browser, without asking for a LibreOffice conversion", async () => {
    const docx = bytes("PK fake docx");
    const loadBytes = vi.fn().mockResolvedValue({ bytes: docx, size: docx.length });
    const loadPdf = vi.fn();
    render(
      wrap(<DocumentPreview path="/docs/spec.docx" loadBytes={loadBytes} loadPdf={loadPdf} />),
    );
    await waitFor(() => expect(screen.getByTestId("doc-docx")).toBeTruthy());
    expect(screen.getByTestId("doc-docx").getAttribute("data-size")).toBe(String(docx.length));
    expect(loadBytes).toHaveBeenCalledWith("/docs/spec.docx", null);
    expect(loadPdf).not.toHaveBeenCalled();
  });

  it("PowerPoint is converted to PDF on the owning machine and shown by the PDF body", async () => {
    const pdf = bytes("%PDF-1.4 converted");
    const loadPdf = vi.fn().mockResolvedValue({ bytes: pdf, size: pdf.length });
    const loadBytes = vi.fn();
    render(
      wrap(<DocumentPreview path="/docs/slides.pptx" loadBytes={loadBytes} loadPdf={loadPdf} />),
    );
    await waitFor(() => expect(screen.getByTestId("doc-pdf")).toBeTruthy());
    expect(loadPdf).toHaveBeenCalledWith("/docs/slides.pptx", null);
    expect(loadBytes).not.toHaveBeenCalled();
  });

  it("a machine with no LibreOffice says so instead of failing on a broken document", async () => {
    const err = Object.assign(new Error("no LibreOffice on this machine"), {
      errorCode: "no_libreoffice",
    });
    const loadPdf = vi.fn().mockRejectedValue(err);
    render(
      wrap(<DocumentPreview path="/docs/slides.pptx" loadBytes={vi.fn()} loadPdf={loadPdf} />),
    );
    await waitFor(() => expect(screen.getByTestId("doc-preview-office")).toBeTruthy());
  });

  it("reports why a document could not be read", async () => {
    const loadBytes = vi.fn().mockRejectedValue(new Error("too large: 9 MiB"));
    render(wrap(<DocumentPreview path="/docs/paper.pdf" loadBytes={loadBytes} />));
    await waitFor(() => expect(screen.getByTestId("doc-preview-failed")).toBeTruthy());
    expect(screen.getByTestId("doc-preview-failed").textContent).toContain("too large");
  });

  it("hands a pdf's whole bytes to the pdf body", async () => {
    const pdf = bytes("%PDF-1.4 fake");
    const loadBytes = vi.fn().mockResolvedValue({ bytes: pdf, size: pdf.length });
    render(wrap(<DocumentPreview path="/docs/paper.pdf" loadBytes={loadBytes} />));
    await waitFor(() => expect(screen.getByTestId("doc-pdf")).toBeTruthy());
    expect(screen.getByTestId("doc-pdf").getAttribute("data-size")).toBe(String(pdf.length));
    expect(loadBytes).toHaveBeenCalledWith("/docs/paper.pdf", null);
  });

  it("parses a spreadsheet's bytes into a table", async () => {
    const csv = bytes("name,qty\nalpha,2\nbeta,3\n");
    const loadBytes = vi.fn().mockResolvedValue({ bytes: csv, size: csv.length });
    render(wrap(<DocumentPreview path="/data/orders.csv" loadBytes={loadBytes} />));
    await waitFor(() => expect(screen.getByTestId("doc-sheet-table")).toBeTruthy());
    const text = screen.getByTestId("doc-sheet-table").textContent;
    expect(text).toContain("alpha");
    expect(text).toContain("beta");
  });
  it("hands a picture's whole bytes to the picture body, not to a document parser", async () => {
    (URL as unknown as { createObjectURL: unknown; revokeObjectURL: unknown }).createObjectURL = () =>
      "blob:doc-preview-image";
    (URL as unknown as { createObjectURL: unknown; revokeObjectURL: unknown }).revokeObjectURL = () => {};
    const png = bytes("fake png");
    const loadBytes = vi.fn().mockResolvedValue({ bytes: png, size: png.length });
    render(wrap(<DocumentPreview path="/shots/a.png" loadBytes={loadBytes} />));
    await waitFor(() => expect(screen.getByTestId("doc-image")).toBeTruthy());
    expect(screen.getByTestId("doc-image-el").getAttribute("src")).toBe("blob:doc-preview-image");
    expect(loadBytes).toHaveBeenCalledWith("/shots/a.png", null);
  });

  it("a video lands in the media body with its controls, and annotation reaches it", async () => {
    (URL as unknown as { createObjectURL: unknown; revokeObjectURL: unknown }).createObjectURL = () =>
      "blob:doc-preview-video";
    (URL as unknown as { createObjectURL: unknown; revokeObjectURL: unknown }).revokeObjectURL = () => {};
    const mp4 = bytes("fake mp4");
    const loadBytes = vi.fn().mockResolvedValue({ bytes: mp4, size: mp4.length });
    const onPickMedia = vi.fn();
    render(
      wrap(
        <DocumentPreview
          path="/clips/demo.mp4"
          loadBytes={loadBytes}
          annoOn
          onPickMedia={onPickMedia}
        />,
      ),
    );
    await waitFor(() => expect(screen.getByTestId("doc-video")).toBeTruthy());
    expect(screen.getByTestId("doc-video-el").getAttribute("src")).toBe("blob:doc-preview-video");
    fireEvent.click(screen.getByTestId("doc-video-mark"));
    expect(onPickMedia).toHaveBeenCalledWith({ at: 0 });
  });
});
