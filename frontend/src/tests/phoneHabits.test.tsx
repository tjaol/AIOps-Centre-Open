import { readFileSync } from "node:fs";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { App as AntApp } from "antd";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it } from "vitest";
import type { Approval } from "../api/types";
import { ApprovalCard, diffTotals } from "../components/ApprovalCard";
import { PhoneFold } from "../components/PhoneFold";
import { canPull } from "../components/PullRefresh";
import { swipeOf, visiblePart } from "../features/phone";
import { I18nProvider } from "../locales/i18n";

// ADR-230: the phone behaves like a phone. In these tests matchMedia matches nothing, which is a phone.
const narrow = window.matchMedia;
const original = globalThis.fetch;
let posts: { path: string; body: Record<string, unknown> }[] = [];
beforeEach(() => {
  localStorage.clear();
  posts = [];
  globalThis.fetch = (async (url: string, init?: RequestInit) => {
    if (init?.method === "POST") posts.push({ path: String(url), body: JSON.parse(String(init.body)) });
    return new Response("[]", { status: 200, headers: { "Content-Type": "application/json" } });
  }) as typeof fetch;
});
afterEach(() => { globalThis.fetch = original; window.matchMedia = narrow; });

const approval = (category: string, snapshot: Record<string, unknown>) => ({ id: 5, task_id: 3, task_title: "登录页", category, status: "pending", target_hash: "abcdef0123456789",
  snapshot, created_at: "2026-12-21T23:41:00Z", decided_at: null, decided_by: null, decision_reason: "" }) as unknown as Approval;
const show = (a: Approval) => render(<I18nProvider><QueryClientProvider client={new QueryClient()}><MemoryRouter><AntApp><ApprovalCard approval={a} /></AntApp></MemoryRouter></QueryClientProvider></I18nProvider>);
const FINAL = approval("final", { tests_passed: true, commit_sha: "123", diff_stat: " a.py | 7 ++\n 2 files changed, 19 insertions(+), 3 deletions(-)" });

describe("phone habits (ADR-230)", () => {
  it("rejecting asks first: one slip of the thumb rejects nothing", async () => {
    show(FINAL);
    expect(screen.getByTestId("approval-facts")).toHaveTextContent("+19 −3");
    expect(screen.queryByTestId("approval-reason")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: /拒\s*绝/ }));
    expect(posts).toHaveLength(0);
    fireEvent.change(screen.getByTestId("approval-reason"), { target: { value: "太大了" } });
    fireEvent.click(screen.getByTestId("approval-sure"));
    await waitFor(() => expect(posts).toHaveLength(1));
    expect(posts[0].path).toContain("/approvals/5/reject");
    expect(posts[0].body).toEqual({ reason: "太大了", rework: false });
  });
  it("on a wide screen rejecting is one click, as before", async () => {
    window.matchMedia = ((q: string) => ({ ...narrow(q), matches: q.includes("min-width") })) as typeof window.matchMedia;
    show(FINAL);
    await screen.findByTestId("approval-reason");
    fireEvent.click(screen.getByRole("button", { name: /拒\s*绝/ }));
    await waitFor(() => expect(posts).toHaveLength(1));
  });
  it("a command waiting for a yes is never folded away", () => {
    show(approval("tool", { tool: "Bash", risk: "high", input: { command: "rm -rf build" } }));
    expect(screen.getByTestId("tool-input")).toHaveTextContent("rm -rf build");
    expect(screen.getByTestId("tool-input").closest(".ap-more")).toBeNull();
    expect(screen.queryByTestId("approval-details")).toBeNull();
  });
  it("a fold remembers whether it was open", () => {
    const one = render(<PhoneFold id="x" label="规则">内容</PhoneFold>);
    fireEvent.click(screen.getByRole("button", { name: /规则/ }));
    one.unmount();
    render(<PhoneFold id="x" label="规则">内容</PhoneFold>);
    expect(screen.getByRole("button", { name: /规则/ })).toHaveAttribute("aria-expanded", "true");
  });
  it("tells the keyboard from a pinch zoom or a browser bar", () => {
    expect(visiblePart({ height: 420, offsetTop: 0, scale: 1 }, 750, true)).toEqual({ top: 0, height: 420 });
    expect(visiblePart({ height: 420, offsetTop: 0, scale: 1.8 }, 750, true)).toBeNull();
    expect(visiblePart({ height: 690, offsetTop: 0, scale: 1 }, 750, true)).toBeNull();
    expect(visiblePart({ height: 420, offsetTop: 0, scale: 1 }, 750, false)).toBeNull();
  });
  it("swipes only when mostly sideways; pulling never starts in a chat or a scrolled list", () => {
    expect([swipeOf(-120, 10), swipeOf(120, 10), swipeOf(40, 0), swipeOf(120, 100)]).toEqual([-1, 1, 0, 0]);
    document.body.innerHTML = '<div id="l"><p id="p"></p></div><div class="chat"><p id="c"></p></div>';
    expect(canPull(document.getElementById("p"))).toBe(true);
    expect(canPull(document.getElementById("c"))).toBe(false);
    document.getElementById("l")!.scrollTop = 20;
    expect(canPull(document.getElementById("p"))).toBe(false);
    document.body.innerHTML = "";
  });
  it("reads the totals of a diff", () => {
    expect(diffTotals("1 file changed, 2 deletions(-)")).toEqual({ files: 1, add: 0, del: 2 });
    expect(diffTotals("")).toBeNull();
  });
  it("every phone rule is inside the phone's media query, so wide screens keep their look", () => {
    const css = readFileSync("src/mobile.css", "utf8").replace(/\/\*[\s\S]*?\*\//g, "");
    const outside = css.replace(/@media \(max-width: 767px\) \{[\s\S]*?\n\}/g, "").trim().split("\n").filter(Boolean);
    expect(outside).toEqual([".pf-row, .cc-fold-btn, .ap-facts, .ap-toggle { display: none; }", ".pf, .pf-body { display: contents; }"]);
  });
});
