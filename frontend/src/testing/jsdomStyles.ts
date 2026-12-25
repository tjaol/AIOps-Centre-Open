/**
 * ADR-192: keep antd's CSS-in-JS small inside jsdom, for test speed only (never imported by the app).
 *
 * antd writes about 2,300 CSS rules into <style> tags. jsdom's getComputedStyle matches an element and every
 * ancestor against every rule, and drops its cache on any DOM change, so one new element costs 75-800 ms.
 * Testing Library's *ByRole queries ask for the computed style of every candidate and of the nodes inside it
 * (hidden or not, accessible name): `getByRole("button", { name })` in a form with seven InputNumbers took
 * 11 s of a 13 s test. On a busy CI machine that became 30-45 s and sometimes the 60 s limit.
 *
 * jsdom does no layout, so the only CSS that changes what a test can see or do is `display`, `visibility`
 * (hidden or not, for queries and toBeVisible) and `pointer-events` (user-event refuses to click). Rules that
 * set none of them are dropped before jsdom parses the sheet; every rule that sets one is kept, in its order,
 * so the computed display / visibility / pointer-events of every element stay exactly what they were.
 */

const BEHAVIOUR = /(?:^|[;{\s])(?:display|visibility|pointer-events)\s*:/i;
const QUOTED = /"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|\/\*[\s\S]*?\*\//g;

/** Index just past the string or comment starting at i, or i when there is none there. */
function skipQuoted(css: string, i: number): number {
  const c = css[i];
  if (c === '"' || c === "'") {
    let j = i + 1;
    while (j < css.length && css[j] !== c) j += css[j] === "\\" ? 2 : 1;
    return j + 1;
  }
  if (c === "/" && css[i + 1] === "*") {
    const end = css.indexOf("*/", i + 2);
    return end < 0 ? css.length : end + 2;
  }
  return i;
}

/** Index of the next `ch` at nesting depth 0 from i ("{" to find a block, "}" to find its end), or -1. */
function findAtDepth(css: string, from: number, ch: "{" | "}"): number {
  let depth = 0;
  for (let i = from; i < css.length; i++) {
    const skip = skipQuoted(css, i);
    if (skip !== i) { i = skip - 1; continue; }
    const c = css[i];
    if (c === ch && depth === 0) return i;
    if (c === "{") depth++;
    else if (c === "}") depth--;
  }
  return -1;
}

/** The rules of `css` that set display, visibility or pointer-events, inside the @media / @supports / @layer
 * blocks they were in. Keyframes, font faces and every other rule are left out. */
export function keepBehaviourRules(css: string): string {
  let out = "";
  let i = 0;
  while (i < css.length) {
    const open = findAtDepth(css, i, "{");
    if (open < 0) break;
    const close = findAtDepth(css, open + 1, "}");
    if (close < 0) break;
    let prelude = css.slice(i, open);
    prelude = prelude.slice(prelude.lastIndexOf(";") + 1).trim();   // after statements such as `@layer a, b;`
    const body = css.slice(open + 1, close);
    if (prelude.startsWith("@")) {
      if (/^@(media|supports|layer)\b/i.test(prelude)) {
        const inner = keepBehaviourRules(body);
        if (inner) out += `${prelude}{${inner}}`;
      }
    } else if (BEHAVIOUR.test(`;${body.replace(QUOTED, '""')}`)) {
      out += `${prelude}{${body}}`;
    }
    i = close + 1;
  }
  return out;
}

/** antd (rc-util's updateCSS) fills its <style> tags through innerHTML: filter what jsdom parses there. Reading
 * innerHTML gives back the full text, so antd still sees its own CSS and does not rewrite the tag. */
export function installJsdomStyleFilter(): void {
  const inner = Object.getOwnPropertyDescriptor(Element.prototype, "innerHTML");
  if (!inner?.get || !inner.set) return;
  const { get, set } = inner;
  const full = new WeakMap<HTMLStyleElement, string>();
  Object.defineProperty(HTMLStyleElement.prototype, "innerHTML", {
    configurable: true,
    get(this: HTMLStyleElement) { return full.get(this) ?? get.call(this); },
    set(this: HTMLStyleElement, css: string) {
      const text = String(css);
      full.set(this, text);
      set.call(this, keepBehaviourRules(text));
    },
  });
}
