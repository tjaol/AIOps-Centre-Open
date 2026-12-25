import { Grid } from "antd";
import { useEffect } from "react";

/** ADR-230: below 768 px the app behaves like a phone app. Wide screens never take these paths. */
export const usePhone = () => Grid.useBreakpoint().md === false;

/** A finger, not a mouse: the on-screen keyboard has no Shift+Enter, so Enter makes a new line there. */
export const touchFirst = () => typeof window.matchMedia === "function" && window.matchMedia("(pointer: coarse)").matches;

const TYPES = "input:not([type=checkbox]):not([type=radio]):not([type=file]), textarea, [contenteditable=true]";

/** What the on-screen keyboard leaves visible, or null while it is closed. Pinch zoom also shrinks the visual
 * viewport, so a zoomed page never counts. */
export function visiblePart(vv: { height: number; offsetTop: number; scale: number }, full: number, typing: boolean) {
  return typing && Math.abs(vv.scale - 1) < 0.05 && full - vv.height > 140 ? { top: Math.round(vv.offsetTop), height: Math.round(vv.height) } : null;
}

/** While the keyboard is open: `aiops-kb` on <html> (the tab bar steps aside) and the visible part as --vv-top /
 * --vv-h, which the chat and the bottom sheets fit themselves into (mobile.css). */
export function useKeyboardFit(on: boolean) {
  useEffect(() => {
    const vv = window.visualViewport;
    if (!on || !vv) return;
    const root = document.documentElement;
    let full = Math.max(window.innerHeight, vv.height);
    let width = window.innerWidth;
    const fit = () => {
      // Android may shrink the window itself: remember the tallest height seen at this width
      if (window.innerWidth !== width) { width = window.innerWidth; full = 0; }
      full = Math.max(full, window.innerHeight, vv.height);
      const part = visiblePart(vv, full, !!document.activeElement?.matches(TYPES));
      root.classList.toggle("aiops-kb", !!part);
      if (part) { root.style.setProperty("--vv-top", `${part.top}px`); root.style.setProperty("--vv-h", `${part.height}px`); }
    };
    const later = () => setTimeout(fit, 60);   // focus moves before the viewport does
    vv.addEventListener("resize", fit);
    vv.addEventListener("scroll", fit);
    document.addEventListener("focusin", later);
    document.addEventListener("focusout", later);
    fit();
    return () => {
      vv.removeEventListener("resize", fit); vv.removeEventListener("scroll", fit);
      document.removeEventListener("focusin", later); document.removeEventListener("focusout", later);
      root.classList.remove("aiops-kb");
    };
  }, [on]);
}

/** A mostly horizontal swipe: -1 to the left (next), 1 to the right (previous), 0 for anything else. */
export function swipeOf(dx: number, dy: number): -1 | 0 | 1 {
  return Math.abs(dx) < 70 || Math.abs(dy) > Math.abs(dx) * 0.5 ? 0 : dx < 0 ? -1 : 1;
}
