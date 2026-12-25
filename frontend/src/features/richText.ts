/** Colour for the agents' Markdown (ADR-247): plugins for react-markdown that only add classes to the page tree, so
 * the text itself, copying and what the agents read stay the same.
 *
 * - `remarkCjkLinks`: a bare address stops at Chinese punctuation ("https://a.com。然后" links only the address).
 * - `rehypeRich`: ==highlight==, GitHub's `> [!NOTE]` boxes, lead-in labels ("**结论：** …"), task numbers,
 *   quantities, and words that say good / careful / bad.
 * - `rehypeCode`: syntax colours for fenced code that names its language.
 *
 * A wrong colour is worse than none: a status word in a clause that negates or only supposes it ("没有报错",
 * "是否通过", "没有证据表明测试已通过") stays plain. */
import type { Element, ElementContent, Root, RootContent } from "hast";
import type { Link, Nodes, Root as MdRoot } from "mdast";
import { createLowlight } from "lowlight";
import bash from "highlight.js/lib/languages/bash";
import css from "highlight.js/lib/languages/css";
import diff from "highlight.js/lib/languages/diff";
import dockerfile from "highlight.js/lib/languages/dockerfile";
import dos from "highlight.js/lib/languages/dos";
import ini from "highlight.js/lib/languages/ini";
import javascript from "highlight.js/lib/languages/javascript";
import json from "highlight.js/lib/languages/json";
import powershell from "highlight.js/lib/languages/powershell";
import python from "highlight.js/lib/languages/python";
import shell from "highlight.js/lib/languages/shell";
import sql from "highlight.js/lib/languages/sql";
import typescript from "highlight.js/lib/languages/typescript";
import xml from "highlight.js/lib/languages/xml";
import yaml from "highlight.js/lib/languages/yaml";

type Node = RootContent | ElementContent;
const el = (tagName: string, className: string, children: ElementContent[]): Element =>
  ({ type: "element", tagName, properties: { className: [className] }, children });
const textOf = (n: Node): string => n.type === "text" ? n.value : n.type === "element" ? n.children.map(textOf).join("") : "";
const isEl = (n: Node | undefined, ...tags: string[]): n is Element => n?.type === "element" && tags.includes(n.tagName);

// ---------------------------------------------------------------- bare links

const CJK_STOP = /[，。；：！？、（）【】《》「」『』“”‘’]/;

export function remarkCjkLinks() {
  const walk = (node: Nodes) => {
    if (!("children" in node)) return;
    const kids = node.children as Nodes[];
    for (let i = 0; i < kids.length; i++) {
      const link = kids[i] as Link;
      const label = link.type === "link" && link.children.length === 1 && link.children[0].type === "text" ? link.children[0] : null;
      if (!label) { walk(kids[i]); continue; }
      const cut = label.value.search(CJK_STOP);
      if (cut <= 0 || !link.url.endsWith(label.value)) continue;
      const rest = label.value.slice(cut);
      link.url = link.url.slice(0, -rest.length);
      label.value = label.value.slice(0, cut);
      kids.splice(i + 1, 0, { type: "text", value: rest });
      i++;
    }
  };
  return (tree: MdRoot) => walk(tree);
}

// ---------------------------------------------------------------- words

const TOKENS = new RegExp([
  String.raw`(?<![\w&/#])((?:PR\s?)?#\d{1,6}\b|PR\s?\d{1,6}\b)`,                                                        // 1 task / PR
  String.raw`((?:不|未|没有?)(?:能)?(?:通过|成功|跑通)|失败|出错|报错|错误|崩溃|超时|冲突|\b(?:fail(?:ed|ure|s)?|errors?|crash(?:ed)?|rejected|denied|blocked|timed out|timeout)\b)`,  // 2 bad
  String.raw`(没有证据|(?:没有|没|未|尚未)(?:验证|确认|完成|解决)|无法确认|待确认|待审批|警告|注意|风险|危险|中断|\b(?:warnings?|risks?|unverified|changes_requested)\b)`,              // 3 careful
  String.raw`(已(?:经)?(?:全部)?(?:完成|通过|修复|修好|解决|合并|生效|成功|上线|跑通)|(?:全部|测试|检查|评审|审核|CI)\s?(?:都|全部|全)?(?:已|已经)?通过(?:了)?|成功|\b(?:passed|succeeded|success(?:ful(?:ly)?)?|completed|fixed|merged)\b)`, // 4 good
  String.raw`(?<![\w.#:/-])(\d[\d,]*(?:\.\d+)?\s?(?:%|(?:[KMGT]i?B|ms|tokens?|fps|tok\/s|px)\b|小时|分钟|秒|毫秒|行|个文件|万|倍|元|美元|轮|次))`,                                   // 5 quantity
].join("|"), "gi");
const KINDS = ["", "ref", "bad", "warn", "good", "num"];
const CLAUSE_END = /[，。；：！？,;:!?\n]|\.(?=\s|$)/;
/** Something before the word, in the same clause, that takes its meaning back. ("不过" only means "but".) */
const UNSURE = /没|未|无|别|不(?!过)|是否|如果|若|假如|万一|除非|直到|避免|防止|以免|\b(?:not?|never|without|if|unless|until|whether|avoid|prevent)\b|n't\b/i;

const lastClause = (s: string) => { const parts = s.split(CLAUSE_END); return parts[parts.length - 1]; };

/** Split plain text into coloured pieces. `before` is what stands before it in the same paragraph. */
export function colorWords(text: string, before = "", words = true): ElementContent[] {
  const out: ElementContent[] = [];
  let at = 0;
  for (const m of text.matchAll(TOKENS)) {
    const kind = KINDS[m.findIndex((g, i) => i > 0 && g !== undefined)];
    const status = kind === "bad" || kind === "warn" || kind === "good";
    if (status && (!words || UNSURE.test(lastClause(before + text.slice(0, m.index))))) continue;
    if (m.index > at) out.push({ type: "text", value: text.slice(at, m.index) });
    out.push(el("span", `md-${kind}`, [{ type: "text", value: m[0] }]));
    at = m.index + m[0].length;
  }
  if (at < text.length) out.push({ type: "text", value: text.slice(at) });
  return out;
}

// ---------------------------------------------------------------- ==highlight==

const OPEN = /(?<![\w=])==(?=[^\s=])/;
const CLOSE = /(?<=[^\s=])==(?![\w=])/;

function marks(children: Node[]): Node[] {
  for (let i = 0; i < children.length; i++) {
    const a = children[i];
    const start = a.type === "text" ? a.value.search(OPEN) : -1;
    if (a.type !== "text" || start < 0) continue;
    for (let j = i; j < children.length; j++) {
      const b = children[j];
      if (b.type !== "text") continue;
      // `from` keeps one character of context when the mark opens in this very text
      const from = j === i ? start + 2 : 0;
      let end = b.value.slice(from).search(CLOSE);
      if (end < 0 && j > i && /^==(?![\w=])/.test(b.value)) end = 0;   // closes right after **bold** or `code`
      if (end < 0) continue;
      const inner: Node[] = j === i ? [{ type: "text", value: a.value.slice(from, from + end) }]
        : [{ type: "text", value: a.value.slice(start + 2) }, ...children.slice(i + 1, j), { type: "text", value: b.value.slice(0, end) }];
      const kept = inner.filter((n) => n.type !== "text" || n.value) as ElementContent[];
      const rest = marks([{ type: "text", value: b.value.slice(from + end + 2) }, ...children.slice(j + 1)]);
      return [...children.slice(0, i), { type: "text", value: a.value.slice(0, start) },
              { type: "element", tagName: "mark", properties: {}, children: kept }, ...rest];
    }
  }
  return children;
}

// ---------------------------------------------------------------- the tree

const BLOCKS = new Set(["p", "li", "td", "th", "h1", "h2", "h3", "h4", "h5", "h6", "blockquote", "dd", "dt"]);
const PLAIN = new Set(["pre", "code", "a"]);   // these have their own colour
const ALERT = /^\s*\[!(NOTE|TIP|IMPORTANT|WARNING|CAUTION)\][ \t]*\n?/i;
export type AlertLabels = Partial<Record<"note" | "tip" | "important" | "warning" | "caution", string>>;

/** "**结论：** …", "**结论**：…", "**结论** …" at the start of a paragraph or list item is a label, not stressed text. */
function isLabel(children: Node[], i: number): boolean {
  const text = textOf(children[i]).trim();
  if (!text || children.slice(0, i).some((n) => textOf(n).trim())) return false;
  const next = children[i + 1];
  const colon = /[:：]$/.test(text) || (next?.type === "text" && /^\s*[:：]/.test(next.value));
  return text.length <= (colon ? 24 : 12);
}

export function rehypeRich({ alerts = {} }: { alerts?: AlertLabels } = {}) {
  const walk = (parent: Root | Element, said: { text: string }, words: boolean) => {
    const kids = marks(parent.children as Node[]);
    const block = parent.type === "element" && (parent.tagName === "p" || parent.tagName === "li");
    const out: Node[] = [];
    kids.forEach((n, i) => {
      if (n.type === "text") {
        out.push(...colorWords(n.value, said.text, words));
        said.text += n.value;
        return;
      }
      if (n.type === "element" && !PLAIN.has(n.tagName)) {
        if (n.tagName === "blockquote") alertBox(n, alerts);
        const label = block && n.tagName === "strong" && isLabel(kids, i);
        if (label) n.properties.className = ["md-label"];
        // whole stressed sentences and labels keep one colour; a short **失败** takes the colour of what it says
        const inner = words && !label && !(n.tagName === "strong" && textOf(n).length > 8) && !/^h\d$/.test(n.tagName);
        walk(n, BLOCKS.has(n.tagName) ? { text: "" } : said, inner);
      } else {
        said.text += textOf(n);
      }
      out.push(n);
    });
    parent.children = out as typeof parent.children;
  };
  return (tree: Root) => walk(tree, { text: "" }, true);
}

function alertBox(quote: Element, labels: AlertLabels) {
  const p = quote.children.find((n) => isEl(n, "p")) as Element | undefined;
  const first = p?.children[0];
  const m = first?.type === "text" ? ALERT.exec(first.value) : null;
  if (!p || first?.type !== "text" || !m) return;
  const kind = m[1].toLowerCase() as keyof AlertLabels;
  first.value = first.value.slice(m[0].length);
  quote.properties.className = ["md-alert", `md-alert-${kind}`];
  quote.children.unshift(el("div", "md-alert-title", [{ type: "text", value: labels[kind] ?? kind.toUpperCase() }]));
}

// ---------------------------------------------------------------- code

const low = createLowlight({ bash, css, diff, dockerfile, dos, ini, javascript, json, powershell, python, shell, sql, typescript, xml, yaml });
const MAX_CODE = 40_000;   // a huge file stays plain rather than slow

export function rehypeCode() {
  const walk = (parent: Root | Element) => {
    for (const n of parent.children) {
      if (n.type !== "element") continue;
      const code = n.tagName === "pre" ? n.children[0] : undefined;
      if (!isEl(code, "code")) { walk(n); continue; }
      const names = Array.isArray(code.properties.className) ? code.properties.className.map(String) : [];
      const lang = names.find((c) => c.startsWith("language-"))?.slice(9).toLowerCase() ?? "";
      const source = textOf(code);
      if (lang && low.registered(lang) && source.length <= MAX_CODE) code.children = low.highlight(lang, source).children as ElementContent[];
    }
  };
  return (tree: Root) => walk(tree);
}
