// DOM typing for the web app (TKT-133, ADR-0011). Type-only: nothing here is served or changes what runs.
// Everything the app queries is an HTML element (no SVG or MathML is queried), so selector queries return
// HTMLElement instead of the lib's bare Element; code moved out of app.js then type-checks without casts at every
// `.onclick`, `.dataset` or `.hidden`. Step 6 (TKT-134, strict) narrows these per call site where it matters.
export {};

declare global {
  interface ParentNode {
    querySelector<E extends Element = HTMLElement>(selectors: string): E | null;
    querySelectorAll<E extends Element = HTMLElement>(selectors: string): NodeListOf<E>;
  }
  interface Element {
    closest<E extends Element = HTMLElement>(selectors: string): E | null;
  }
}
