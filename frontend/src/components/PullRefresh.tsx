import { useQueryClient } from "@tanstack/react-query";
import { useEffect, useRef, useState } from "react";
import { useI18n } from "../locales/i18n";

const PULL = 64;

/** Pulling belongs to the page only when nothing under the finger can still scroll up, and never to a chat, a
 * terminal, a dialog or a field. */
export function canPull(target: Element | null): boolean {
  if (window.scrollY > 0 || !target || target.closest(".chat:not(.chat-only), .xterm, .ant-modal-root, .ant-drawer, .aiops-tabbar, input, textarea")) return false;
  for (let el: Element | null = target; el && el !== document.body; el = el.parentElement) if (el.scrollTop > 0) return false;
  return true;
}

/** ADR-230: pull down at the top to read everything again. An app opened from the home screen has no reload button. */
export function PullRefresh() {
  const { t } = useI18n();
  const qc = useQueryClient();
  const [pull, setPull] = useState(0);
  const [busy, setBusy] = useState(false);
  const now = useRef({ pull: 0, busy: false });
  useEffect(() => {
    let from: { x: number; y: number } | null = null;
    const set = (v: number) => { now.current.pull = v; setPull(v); };
    const down = (e: TouchEvent) => {
      from = e.touches.length === 1 && !now.current.busy && canPull(e.target as Element) ? { x: e.touches[0].clientX, y: e.touches[0].clientY } : null;
    };
    const move = (e: TouchEvent) => {
      if (!from) return;
      const dy = e.touches[0].clientY - from.y;
      if (now.current.pull === 0 && (dy < -4 || Math.abs(e.touches[0].clientX - from.x) > Math.abs(dy) + 8)) { from = null; return; }
      set(dy <= 8 || window.scrollY > 0 ? 0 : Math.min(96, (dy - 8) * 0.5));
    };
    const up = () => {
      if (!from) return;
      from = null;
      if (now.current.pull < PULL) { set(0); return; }
      now.current.busy = true; setBusy(true); set(44);
      const least = new Promise((r) => setTimeout(r, 500));
      void Promise.allSettled([qc.invalidateQueries(), least]).then(() => { now.current.busy = false; setBusy(false); set(0); });
    };
    const drop = () => { from = null; if (!now.current.busy) set(0); };
    window.addEventListener("touchstart", down, { passive: true });
    window.addEventListener("touchmove", move, { passive: true });
    window.addEventListener("touchend", up);
    window.addEventListener("touchcancel", drop);
    return () => {
      window.removeEventListener("touchstart", down); window.removeEventListener("touchmove", move);
      window.removeEventListener("touchend", up); window.removeEventListener("touchcancel", drop);
    };
  }, [qc]);
  if (!pull && !busy) return null;
  return <div className="aiops-pull" style={{ height: pull }} role="status" data-testid="pull-refresh">
    {busy ? t("ph.refreshing") : pull >= PULL ? t("ph.release") : t("ph.pull")}</div>;
}
