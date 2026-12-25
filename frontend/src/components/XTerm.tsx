import { forwardRef, useEffect, useImperativeHandle, useRef } from "react";
import { Terminal } from "@xterm/xterm";
import { FitAddon } from "@xterm/addon-fit";
import "@xterm/xterm/css/xterm.css";
import { TERM_THEME, TermColorizer } from "./termColors";

/** A browser terminal (xterm.js) for the shared terminals (ADR-201). The page feeds it screen output and gets the
 * owner's keystrokes; input is off while the agent has the keyboard. */
export interface XTermHandle {
  write: (text: string) => void;
  reset: () => void;
  selection: () => string;
  focus: () => void;
  size: () => { cols: number; rows: number };
}

interface Props {
  readOnly: boolean;
  fontSize?: number;
  /** add syntax colour to plain output (prompt, paths, URLs, errors…); programs' own colours always show */
  colorize?: boolean;
  onData: (data: string) => void;
  onResize: (cols: number, rows: number) => void;
  onSelection?: (text: string) => void;
}

export const XTerm = forwardRef<XTermHandle, Props>(function XTerm({ readOnly, fontSize = 13, colorize = true, onData, onResize, onSelection }, ref) {
  const box = useRef<HTMLDivElement | null>(null);
  const term = useRef<Terminal | null>(null);
  const painter = useRef(new TermColorizer());
  const colorOn = useRef(colorize);
  colorOn.current = colorize;
  const handlers = useRef({ onData, onResize, onSelection });
  handlers.current = { onData, onResize, onSelection };

  useEffect(() => {
    const t = new Terminal({
      fontSize, cursorBlink: true, convertEol: false, scrollback: 10000, allowProposedApi: false,
      fontFamily: "Menlo, Consolas, 'DejaVu Sans Mono', 'Courier New', monospace",
      theme: TERM_THEME,
    });
    const fit = new FitAddon();
    t.loadAddon(fit);
    if (box.current) t.open(box.current);
    term.current = t;
    const doFit = () => {
      try {
        fit.fit();
        handlers.current.onResize(t.cols, t.rows);
      } catch { /* not visible yet */ }
    };
    doFit();
    const d1 = t.onData((d) => handlers.current.onData(d));
    const d2 = t.onSelectionChange(() => handlers.current.onSelection?.(t.getSelection()));
    const ro = typeof ResizeObserver !== "undefined" ? new ResizeObserver(() => doFit()) : null;
    if (ro && box.current) ro.observe(box.current);
    return () => { d1.dispose(); d2.dispose(); ro?.disconnect(); t.dispose(); term.current = null; };
  }, [fontSize]);

  useEffect(() => {
    if (term.current) term.current.options.disableStdin = readOnly;
  }, [readOnly]);

  useImperativeHandle(ref, () => ({
    write: (text: string) => {
      const painted = painter.current.push(text);   // keep its state in step even while colour is off
      term.current?.write(colorOn.current ? painted : text);
    },
    reset: () => { painter.current.reset(); term.current?.reset(); },
    selection: () => term.current?.getSelection() ?? "",
    focus: () => term.current?.focus(),
    size: () => ({ cols: term.current?.cols ?? 120, rows: term.current?.rows ?? 32 }),
  }), []);

  return <div ref={box} className="tm-xterm" data-testid="xterm" />;
});
