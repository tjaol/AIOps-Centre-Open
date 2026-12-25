import { fireEvent, render, screen } from "@testing-library/react";
import { Button, Tabs } from "antd";
import { keepBehaviourRules } from "../testing/jsdomStyles";

/** ADR-192: the test-only filter that keeps antd's CSS small inside jsdom. */

describe("antd CSS kept for jsdom", () => {
  it("keeps only rules that set display, visibility or pointer-events, in order and inside their @media", () => {
    const css = [
      ".a{color:red;padding:4px}",
      ".b{display:none}",
      ".c{margin:0;visibility:hidden}",
      "@keyframes spin{from{transform:rotate(0)}to{transform:rotate(360deg)}}",
      "@media (max-width: 575px){.d{display:block}.e{font-size:12px}}",
      "@media screen{.f{color:blue}}",
      ".g{pointer-events:none}",
      ".h{--ant-display:none;content-visibility:auto;content:\"}{display:none\"}",
      "@layer antd;.i:where(.css-x){display:inline-flex}",
    ].join("");
    expect(keepBehaviourRules(css)).toBe(
      ".b{display:none}.c{margin:0;visibility:hidden}@media (max-width: 575px){.d{display:block}}"
      + ".g{pointer-events:none}.i:where(.css-x){display:inline-flex}",
    );
  });

  it("antd's own <style> tags shrink and read back whole, and a pane antd hides with CSS stays hidden", () => {
    render(<><Button>ok</Button><Tabs items={[{ key: "1", label: "one", children: "first pane" },
      { key: "2", label: "two", children: "second pane" }]} /></>);
    fireEvent.click(screen.getByRole("tab", { name: "two" }));
    const first = screen.getByText("first pane");
    expect(first.closest(".ant-tabs-tabpane-hidden")).not.toBeNull();   // hidden by antd's class, not inline
    expect(first).not.toBeVisible();
    expect(screen.getByText("second pane")).toBeVisible();
    const tags = [...document.querySelectorAll("style")];
    const parsed = tags.reduce((n, t) => n + (t.sheet?.cssRules.length ?? 0), 0);
    const full = tags.map((t) => t.innerHTML).join("");
    expect(full).toContain(".ant-btn");               // antd still reads its full CSS back
    expect(full).toContain("font-size");
    expect(parsed).toBeLessThan(full.split("}").length / 3);
  });
});
