import { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState } from "react";

/** Sizes the person dragged command-centre panels to (ADR-127), kept in this browser.
 * Desktop only: under 768 px the stylesheet ignores them, so the phone layout never changes. */
export interface PanelSize { w?: number; h?: number }
type Sizes = Record<string, PanelSize>;

export const SIZES_KEY = "aiops.cc.sizes";
const MIN_W = 220;
const MIN_H = 90;

function load(): Sizes {
  try {
    const v = JSON.parse(localStorage.getItem(SIZES_KEY) ?? "{}");
    return v && typeof v === "object" ? (v as Sizes) : {};
  } catch { return {}; }
}

interface Ctx { editing: boolean; setEditing: (v: boolean) => void; sizes: Sizes; setSize: (id: string, s: PanelSize | null) => void; reset: () => void }
const PanelSizeCtx = createContext<Ctx | null>(null);

export function PanelSizeProvider({ children }: { children: React.ReactNode }) {
  const [editing, setEditing] = useState(false);
  const [sizes, setSizes] = useState<Sizes>(load);
  useEffect(() => {
    try {
      if (Object.keys(sizes).length) localStorage.setItem(SIZES_KEY, JSON.stringify(sizes));
      else localStorage.removeItem(SIZES_KEY);
    } catch { /* private mode: sizes last for this visit only */ }
  }, [sizes]);
  const setSize = useCallback((id: string, s: PanelSize | null) => setSizes((all) => {
    const next = { ...all };
    if (s) next[id] = s; else delete next[id];
    return next;
  }), []);
  const reset = useCallback(() => setSizes({}), []);
  const value = useMemo(() => ({ editing, setEditing, sizes, setSize, reset }), [editing, sizes, setSize, reset]);
  return <PanelSizeCtx.Provider value={value}>{children}</PanelSizeCtx.Provider>;
}

export function usePanelSizes() {
  return useContext(PanelSizeCtx);
}

/** Props for a resizable block plus the handle to put inside it.
 * `always`: the handle shows even outside "resize mode" (the command input). */
export function useResizable(id: string | undefined, opts: { always?: boolean; label?: string } = {}) {
  const ctx = useContext(PanelSizeCtx);
  const node = useRef<HTMLElement | null>(null);
  const ref = useCallback((el: HTMLElement | null) => { node.current = el; }, []);
  const [live, setLive] = useState<PanelSize | null>(null);
  const saved = id && ctx ? ctx.sizes[id] : undefined;
  const size = live ?? saved;
  const active = !!ctx && !!id && (opts.always || ctx.editing);

  const onPointerDown = (e: React.PointerEvent<HTMLElement>) => {
    const el = node.current;
    if (!el || !ctx || !id || e.button !== 0) return;
    e.preventDefault();
    e.stopPropagation();
    const handle = e.currentTarget;
    handle.setPointerCapture?.(e.pointerId);
    const x0 = e.clientX, y0 = e.clientY, w0 = el.offsetWidth, h0 = el.offsetHeight;
    const maxW = el.parentElement?.clientWidth ?? Infinity;
    let cur: PanelSize = { w: w0, h: h0 };
    const sel = document.body.style.userSelect;
    document.body.style.userSelect = "none";
    const move = (ev: PointerEvent) => {
      cur = {
        w: Math.round(Math.min(maxW, Math.max(MIN_W, w0 + ev.clientX - x0))),
        h: Math.round(Math.max(MIN_H, h0 + ev.clientY - y0)),
      };
      setLive(cur);
    };
    const up = () => {
      document.body.style.userSelect = sel;
      handle.removeEventListener("pointermove", move);
      handle.removeEventListener("pointerup", up);
      handle.removeEventListener("pointercancel", up);
      // A width that still fills the column is kept as "fill", so it follows the window.
      ctx.setSize(id, { h: cur.h, ...(cur.w !== undefined && cur.w < maxW - 2 ? { w: cur.w } : {}) });
      setLive(null);
    };
    handle.addEventListener("pointermove", move);
    handle.addEventListener("pointerup", up);
    handle.addEventListener("pointercancel", up);
  };

  const style = size ? {
    ...(size.w ? { ["--cc-w" as string]: `${size.w}px` } : {}),
    ...(size.h ? { ["--cc-h" as string]: `${size.h}px` } : {}),
  } : undefined;
  const className = [size?.w ? "cc-sized-w" : "", size?.h ? "cc-sized-h" : "", active ? "cc-resizable" : ""].filter(Boolean).join(" ");
  const handle = active ? (
    <span className="cc-rz" role="separator" aria-label={opts.label} title={opts.label} data-testid={`cc-rz-${id}`}
          onPointerDown={onPointerDown} onDoubleClick={() => { ctx!.setSize(id!, null); setLive(null); }} />
  ) : null;
  return { ref, style, className, handle };
}
