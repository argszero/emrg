// Types for `dom-anchor-text-quote` (MIT, v4.0.2), which ships none of its own.
//
// Only the two entry points this renderer calls are declared, and their shapes are read off the
// package's `lib/index.js` rather than from memory: `fromRange` answers the three quote fields,
// `toRange` answers a Range or `null` when no slice of the quote can be found.

declare module "dom-anchor-text-quote" {
  export interface TextQuoteSelector {
    exact: string;
    prefix?: string;
    suffix?: string;
  }

  export interface TextPositionSelector {
    start: number;
    end: number;
  }

  export interface ToRangeOptions {
    /** Where the fuzzy search starts looking. A hint, never the identity. */
    hint?: number;
  }

  export function fromRange(root: HTMLElement, range: Range): TextQuoteSelector;
  export function fromTextPosition(root: HTMLElement, selector: TextPositionSelector): TextQuoteSelector;
  export function toRange(
    root: HTMLElement,
    selector: TextQuoteSelector,
    options?: ToRangeOptions,
  ): Range | null;
  export function toTextPosition(
    root: HTMLElement,
    selector: TextQuoteSelector,
    options?: ToRangeOptions,
  ): TextPositionSelector | null;
}
