/** Colours for the shared terminals and for logs shown on the pages.
 *
 * Remote shells often print no colour at all: Ubuntu's root .bashrc and macOS zsh keep a plain prompt, `ls` is
 * uncoloured, and we must not change anything on the owner's machines. So the browser adds the colour itself: a full
 * 16-colour palette for programs that do colour their output, and a light "syntax" layer for plain text — the prompt
 * (conda env, user@host, path), URLs, IP addresses, absolute paths and error / warning / success words.
 *
 * The layer only touches plain text: never inside an escape sequence, never on a line the program coloured itself, and
 * never in full-screen programs (vim, htop, less). It only adds SGR colour codes, so the text, the selection, the log
 * download and what the agent reads are all unchanged. */
import type { ITheme } from "@xterm/xterm";

export const TERM_THEME: ITheme = {
  background: "#050a12", foreground: "#d7e3f4", cursor: "#3ee0ff", cursorAccent: "#050a12",
  selectionBackground: "rgba(62,224,255,0.35)",
  black: "#1b2433", red: "#ff6b6b", green: "#5fd38d", yellow: "#f4c95d", blue: "#5aa9ff", magenta: "#c792ea",
  cyan: "#3ee0ff", white: "#d7e3f4",
  brightBlack: "#5c6b80", brightRed: "#ff8f8f", brightGreen: "#86efac", brightYellow: "#ffe08a", brightBlue: "#8cc4ff",
  brightMagenta: "#ddb6ff", brightCyan: "#8af0ff", brightWhite: "#ffffff",
};

const ESC = "\x1b";
const RESET = `${ESC}[0m`;
const C = {
  env: `${ESC}[35m`, userRoot: `${ESC}[1;31m`, user: `${ESC}[1;32m`, path: `${ESC}[1;34m`, sym: `${ESC}[1;33m`,
  url: `${ESC}[4;36m`, ip: `${ESC}[35m`, file: `${ESC}[34m`, bad: `${ESC}[1;31m`, warn: `${ESC}[33m`, good: `${ESC}[32m`,
  dim: `${ESC}[90m`,
};

// (base) root@gpu-server:~#   ·   user@Mac-mini ~ %   ·   alex@pc:/srv/app$
const PROMPT = /^(\([\w.-]+\)\s+)?([\w.-]+)@([\w.-]+)([: ])([^\s#$%>]*)(\s?)([#$%>])(?=\s|$)/;
const TOKENS = new RegExp([
  String.raw`(https?:\/\/[^\s'"<>)\]]+)`,                                        // 1 url
  String.raw`(?<![\w.:/-])((?:\d{1,3}\.){3}\d{1,3}(?::\d+)?)(?![\w.])`,         // 2 ip[:port]
  String.raw`(?<![\w~.-])((?:\/[\w.@+-]+){2,}\/?)`,                             // 3 absolute path, two parts or more
  String.raw`\b(errors?|failed|failure|fatal|denied|refused|not found|no such file or directory|cannot|unable|panic|traceback|exception|killed|错误|失败)\b`, // 4
  String.raw`\b(warn(?:ing)?s?|deprecated|警告)\b`,                              // 5
  String.raw`\b(ok|success(?:ful(?:ly)?)?|succeeded|passed|done|complete(?:d)?|成功|通过|完成)\b`, // 6
].join("|"), "gi");

/** Colour one run of plain text (no escape sequences). `lineStart` says whether it begins a new line. */
export function colorPlain(text: string, lineStart: boolean): string {
  let out = "";
  let rest = text;
  if (lineStart) {
    const m = PROMPT.exec(rest);
    if (m) {
      const [all, env = "", user, host, sep, path, gap, sym] = m;
      const who = user === "root" ? C.userRoot : C.user;
      out += (env ? `${C.env}${env}${RESET}` : "") + `${who}${user}@${host}${RESET}${sep}`
        + (path ? `${C.path}${path}${RESET}` : "") + gap + `${C.sym}${sym}${RESET}`;
      rest = rest.slice(all.length);
    }
  }
  return out + rest.replace(TOKENS, (all, url, ip, file, bad, warn, good) => {
    const code = url ? C.url : ip ? C.ip : file ? C.file : bad ? C.bad : warn ? C.warn : good ? C.good : "";
    return code ? `${code}${all}${RESET}` : all;
  });
}

const ALT_SCREEN = /^\?(1049|1047|47)$/;

/** Streams terminal output and adds colour to its plain text. Keeps its state between chunks (escape sequences and
 * lines can be split anywhere); call reset() when the screen is replayed from the start. */
export class TermColorizer {
  private mode: "text" | "esc" | "csi" | "str" | "strEsc" | "escInter" = "text";
  private seq = "";
  private alt = false;          // a full-screen program is drawing: leave it alone
  private lineColored = false;  // the program coloured this line itself
  private atLineStart = true;

  reset() {
    this.mode = "text"; this.seq = ""; this.alt = false; this.lineColored = false; this.atLineStart = true;
  }

  push(chunk: string): string {
    let out = "";
    let plain = "";
    for (const ch of chunk) {
      if (this.mode === "text") {
        if (ch !== ESC) { plain += ch; continue; }
        if (plain) { out += this.colorRun(plain); plain = ""; }
        this.mode = "esc"; this.seq = "";
        out += ch;
        continue;
      }
      out += ch;                          // escape sequences pass through untouched
      this.seq += ch;
      switch (this.mode) {
        case "esc":
          if (ch === "[") this.mode = "csi";
          else if (ch === "]" || ch === "P" || ch === "_" || ch === "^") this.mode = "str";
          else if (ch >= " " && ch <= "/") this.mode = "escInter";
          else this.mode = "text";
          break;
        case "escInter":
          if (!(ch >= " " && ch <= "/")) this.mode = "text";
          break;
        case "csi":
          if (ch >= "@" && ch <= "~") { this.onCsi(this.seq.slice(1, -1), ch); this.mode = "text"; }
          break;
        case "str":                       // OSC / DCS: ends with BEL or ESC \
          if (ch === "\x07") this.mode = "text";
          else if (ch === ESC) this.mode = "strEsc";
          break;
        case "strEsc":
          this.mode = ch === "\\" ? "text" : "str";
          break;
      }
    }
    if (plain) out += this.colorRun(plain);
    return out;
  }

  private onCsi(params: string, final: string) {
    if (final === "m") {
      const p = params.replace(/^0*$/, "");
      if (p && !/^(0;?)+$/.test(p) && !/^(39|49|22|23|24|27)$/.test(p)) this.lineColored = true;
    } else if ((final === "h" || final === "l") && ALT_SCREEN.test(params)) {
      this.alt = final === "h";
    }
  }

  private colorRun(text: string): string {
    if (this.alt) { this.track(text); return text; }
    const parts = text.split(/(\r\n|\r|\n)/);
    let out = "";
    for (const part of parts) {
      if (part === "") continue;
      if (part === "\r\n" || part === "\n" || part === "\r") {
        out += part;
        this.atLineStart = true;
        this.lineColored = false;
        continue;
      }
      out += this.lineColored ? part : colorPlain(part, this.atLineStart);
      this.atLineStart = false;
    }
    return out;
  }

  private track(text: string) {
    const last = Math.max(text.lastIndexOf("\n"), text.lastIndexOf("\r"));
    if (last >= 0) { this.lineColored = false; this.atLineStart = last === text.length - 1; }
    else if (text) this.atLineStart = false;
  }
}
