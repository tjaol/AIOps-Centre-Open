import type { CSSProperties, ReactNode } from "react";
import { colorPlain, TERM_THEME } from "./termColors";

/** Logs on the pages (本机 CI, run output, upgrades, rebuilds) in the same colours as the terminals (ADR-208): a log's
 * own ANSI colours are shown instead of raw "\x1b[31m" bytes, other escape sequences are dropped, and plain lines get
 * the terminal's syntax colour (paths, URLs, IPs, error / warning / success words). The text itself is unchanged. */
const BASE = [TERM_THEME.black, TERM_THEME.red, TERM_THEME.green, TERM_THEME.yellow, TERM_THEME.blue, TERM_THEME.magenta,
  TERM_THEME.cyan, TERM_THEME.white];
const BRIGHT = [TERM_THEME.brightBlack, TERM_THEME.brightRed, TERM_THEME.brightGreen, TERM_THEME.brightYellow,
  TERM_THEME.brightBlue, TERM_THEME.brightMagenta, TERM_THEME.brightCyan, TERM_THEME.brightWhite];
const SGR = /\x1b\[([0-9;]*)m/g;
const OTHER_ESC = /\x1b\[[0-9;?]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[()][0-9A-Za-z]|\x1b[=>78]/g;

interface Style { color?: string; bold?: boolean; underline?: boolean; dim?: boolean }

function applySgr(cur: Style, params: string): Style {
  const codes = params === "" ? [0] : params.split(";").map((n) => Number(n) || 0);
  let s = { ...cur };
  for (let i = 0; i < codes.length; i++) {
    const c = codes[i];
    if (c === 0) s = {};
    else if (c === 1) s.bold = true;
    else if (c === 2) s.dim = true;
    else if (c === 4) s.underline = true;
    else if (c === 22) { s.bold = false; s.dim = false; }
    else if (c === 24) s.underline = false;
    else if (c >= 30 && c <= 37) s.color = BASE[c - 30];
    else if (c >= 90 && c <= 97) s.color = BRIGHT[c - 90];
    else if (c === 39) s.color = undefined;
    else if (c === 38 || c === 48) i += codes[i + 1] === 5 ? 2 : 4;   // 256 / true colour: keep it readable, skip
  }
  return s;
}

/** Turn text with ANSI colour codes into spans. */
export function ansiToNodes(text: string, syntax = true): ReactNode[] {
  const clean = text.replace(OTHER_ESC, "").replace(/\r(?!\n)/g, "");
  const painted = syntax
    ? clean.split("\n").map((line) => (/\x1b\[/.test(line) ? line : colorPlain(line, true))).join("\n")
    : clean;
  const nodes: ReactNode[] = [];
  let style: Style = {};
  let last = 0;
  const push = (chunk: string) => {
    if (!chunk) return;
    const css: CSSProperties = {};
    if (style.color) css.color = style.color;
    if (style.bold) css.fontWeight = 600;
    if (style.underline) css.textDecoration = "underline";
    if (style.dim) css.opacity = 0.7;
    nodes.push(Object.keys(css).length ? <span key={nodes.length} style={css}>{chunk}</span> : chunk);
  };
  for (const m of painted.matchAll(SGR)) {
    push(painted.slice(last, m.index));
    style = applySgr(style, m[1]);
    last = (m.index ?? 0) + m[0].length;
  }
  push(painted.slice(last));
  return nodes;
}

export function LogView({ text, maxHeight, fontSize = 11.5, style, testId }:
  { text: string; maxHeight?: number; fontSize?: number; style?: CSSProperties; testId?: string }) {
  return (
    <pre className="aiops-log" data-testid={testId} style={{ maxHeight, fontSize, ...style }}>{ansiToNodes(text)}</pre>
  );
}
