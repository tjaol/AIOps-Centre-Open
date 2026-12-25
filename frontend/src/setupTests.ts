import "@testing-library/jest-dom/vitest";
import { configure } from "@testing-library/react";
import { installJsdomStyleFilter } from "./testing/jsdomStyles";

// ADR-192: antd's ~2,300 CSS-in-JS rules made each getComputedStyle in jsdom cost up to 800 ms, so *ByRole queries
// took 10+ s; keep only the rules that set display / visibility / pointer-events (see testing/jsdomStyles.ts).
installJsdomStyleFilter();

// antd modals and forms render slowly in jsdom on shared CI runners: give findBy / waitFor more room.
// 15 s (was 5 s): on the owner's PC the local CI agent runs two full CI runs at once, and with the other slot's
// pytest -n 8 busy the vitest step took 2-3x longer; antd form validation before a PATCH missed 5 s (Dec 7,
// main 27e5797 and PR 85, "renames an agent"). Each test has 60 s (vite.config.ts testTimeout).
configure({ asyncUtilTimeout: 15_000 });

// antd uses matchMedia for responsive helpers
if (!window.matchMedia) {
  window.matchMedia = (query: string) =>
    ({
      matches: false, media: query, onchange: null,
      addListener: () => {}, removeListener: () => {},
      addEventListener: () => {}, removeEventListener: () => {}, dispatchEvent: () => false,
    }) as MediaQueryList;
}
