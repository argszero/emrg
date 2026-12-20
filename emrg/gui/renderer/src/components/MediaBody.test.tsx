import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import type { ReactNode } from "react";
import { I18nProvider } from "../lib/i18n";
import { MediaBody } from "./MediaBody";

function wrap(node: ReactNode) {
  return <I18nProvider lang="en">{node}</I18nProvider>;
}

/** jsdom has no blob store: one URL string is enough to see it handed over and revoked. */
const createObjectURL = vi.fn(() => "blob:fake-media");
const revokeObjectURL = vi.fn();

beforeEach(() => {
  createObjectURL.mockClear();
  revokeObjectURL.mockClear();
  (URL as unknown as { createObjectURL: unknown }).createObjectURL = createObjectURL;
  (URL as unknown as { revokeObjectURL: unknown }).revokeObjectURL = revokeObjectURL;
});

afterEach(() => cleanup());

const bytes = () => new TextEncoder().encode("fake media bytes");

/** A picture 100 × 200, so a pixel maps to a percentage that is easy to read back. */
function sized() {
  const frame = screen.getByTestId("doc-image-frame");
  frame.getBoundingClientRect = () =>
    ({ left: 0, top: 0, width: 100, height: 200, right: 100, bottom: 200, x: 0, y: 0, toJSON: () => ({}) }) as DOMRect;
  return frame;
}

describe("MediaBody — a picture", () => {
  it("hands the bytes to <img> as one object URL, and revokes it on the way out", () => {
    const view = render(
      wrap(<MediaBody path="/shots/header.png" kind="image" bytes={bytes()} />),
    );
    const img = screen.getByTestId("doc-image-el") as HTMLImageElement;
    expect(img.getAttribute("src")).toBe("blob:fake-media");
    expect(img.getAttribute("alt")).toBe("header.png");
    expect(createObjectURL).toHaveBeenCalledTimes(1);
    expect(revokeObjectURL).not.toHaveBeenCalled();
    view.unmount();
    expect(revokeObjectURL).toHaveBeenCalledWith("blob:fake-media");
  });

  it("a drag across the picture reports the box as percentages of the picture itself", () => {
    const onPickAnno = vi.fn();
    render(
      wrap(
        <MediaBody
          path="/shots/header.png"
          kind="image"
          bytes={bytes()}
          annoOn
          onPickAnno={onPickAnno}
        />,
      ),
    );
    const frame = sized();
    fireEvent.pointerDown(frame, { clientX: 10, clientY: 20 });
    fireEvent.pointerMove(frame, { clientX: 30, clientY: 60 });
    fireEvent.pointerUp(frame, { clientX: 30, clientY: 60 });
    expect(onPickAnno).toHaveBeenCalledWith({
      region: { l: 10, t: 10, w: 20, h: 20 },
    });
  });

  it("a drag that covers no area picks nothing, and nothing is reported while annotation is off", () => {
    const onPickAnno = vi.fn();
    const view = render(
      wrap(<MediaBody path="/shots/a.png" kind="image" bytes={bytes()} onPickAnno={onPickAnno} />),
    );
    const frame = sized();
    expect(frame.getAttribute("data-pickable")).toBeNull();
    fireEvent.pointerDown(frame, { clientX: 10, clientY: 20 });
    fireEvent.pointerUp(frame, { clientX: 30, clientY: 60 });
    expect(onPickAnno).not.toHaveBeenCalled();

    view.unmount();
    render(
      wrap(
        <MediaBody
          path="/shots/a.png"
          kind="image"
          bytes={bytes()}
          annoOn
          onPickAnno={onPickAnno}
        />,
      ),
    );
    const again = sized();
    fireEvent.pointerDown(again, { clientX: 10, clientY: 20 });
    fireEvent.pointerUp(again, { clientX: 10, clientY: 20 });
    expect(onPickAnno).not.toHaveBeenCalled();
  });

  it("a box already kept is drawn on the picture at its own percentages", () => {
    render(
      wrap(
        <MediaBody
          path="/shots/a.png"
          kind="image"
          bytes={bytes()}
          annoOn
          onPickAnno={() => {}}
          annoMarks={[{ region: { l: 12.5, t: 30, w: 20, h: 8 } }]}
        />,
      ),
    );
    const mark = screen.getByTestId("doc-image-mark");
    expect(mark.style.left).toBe("12.5%");
    expect(mark.style.top).toBe("30%");
    expect(mark.style.width).toBe("20%");
    expect(mark.style.height).toBe("8%");
  });
});

describe("MediaBody — a video", () => {
  it("is a player with controls, at one object URL", () => {
    render(wrap(<MediaBody path="/clips/demo.mp4" kind="video" bytes={bytes()} />));
    const video = screen.getByTestId("doc-video-el");
    expect(video.tagName).toBe("VIDEO");
    expect(video.hasAttribute("controls")).toBe(true);
    expect(video.getAttribute("src")).toBe("blob:fake-media");
    expect(screen.queryByTestId("doc-video-mark")).toBeNull();
  });

  it("marking a moment reports the second the video is at, to one decimal", () => {
    const onPickAnno = vi.fn();
    render(
      wrap(
        <MediaBody
          path="/clips/demo.mp4"
          kind="video"
          bytes={bytes()}
          annoOn
          onPickAnno={onPickAnno}
        />,
      ),
    );
    const video = screen.getByTestId("doc-video-el") as HTMLVideoElement;
    Object.defineProperty(video, "currentTime", { value: 12.34, configurable: true });
    fireEvent.click(screen.getByTestId("doc-video-mark"));
    expect(onPickAnno).toHaveBeenCalledWith({ at: 12.3 });
  });
});
