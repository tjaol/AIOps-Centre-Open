import { hhmmss } from "../features/time";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Alert, Button, Modal, Spin, Tabs, Typography } from "antd";
import { useEffect, useRef, useState } from "react";
import { Link } from "react-router-dom";
import { api } from "../api/client";
import { useI18n } from "../locales/i18n";

type T = ReturnType<typeof useI18n>["t"];
type Key = Parameters<T>[0];
type Level = "ok" | "warn" | "bad";
export interface Check { key: string; level: Level; values: Record<string, string | number> }
interface Result { level: Level; checks: Check[]; checked_at?: string }

const ICON = { ok: "✓", warn: "!", bad: "✗" } as const;
const COLOR = { ok: "#0aac23", warn: "#d48806", bad: "#dc3c3d" } as const;
const ORDER = { bad: 0, warn: 1, ok: 2 } as const;
// Where each item is fixed, one click away (ADR-112 / ADR-128).
const SC_LINK: Record<string, string> = { agent: "/agents", agent_mock: "/agents", cross_review: "/agents", no_agents: "/agents",
  usage_limits: "/settings", push: "/phone#push", disk: "/settings" };
const PF_LINK: Record<string, string> = { approvals: "/approvals", failed: "/board", agents: "/agents", mock_agents: "/agents",
  limited: "/agents", work_hours: "/agents", auto_retries: "/settings", digest: "/settings", push: "/phone#push" };
export const SELFCHECK_DONE = "aiops.selfcheck.lastOk";

const fill = (s: string, v: Record<string, string | number>) => s.replace(/\{(\w+)\}/g, (_, k: string) => String(v[k] ?? ""));
/** A translation, or "" when the dictionary has no such key (t returns the key itself then). */
const opt = (t: T, key: string) => { const s = t(key as Key); return s === key ? "" : s; };

/** The fix for one check: the level-specific text first, then the general one. */
export function fixFor(t: T, c: Check): string {
  if (c.level === "ok") return "";
  const text = opt(t, `sc.${c.key}.fix.${c.level}`) || opt(t, `sc.${c.key}.fix`);
  const extra = c.key === "agent" && c.values.fallback ? ` ${t("sc.agent.fallback")}` : "";
  return text ? fill(text, c.values) + extra : "";
}

/** Commands in a fix (written `like this`) are shown as code that can be copied. */
function FixText({ text }: { text: string }) {
  return <>{text.split(/(`[^`]+`)/).map((part, i) => part.startsWith("`") && part.endsWith("`")
    ? <Typography.Text key={i} code copyable={{ text: part.slice(1, -1) }}>{part.slice(1, -1)}</Typography.Text>
    : <span key={i}>{part}</span>)}</>;
}

function Row({ c, label, link, close, testId, t }: { c: Check; label: string; link?: string; close: () => void; testId: string; t: T }) {
  const fix = fixFor(t, c);
  return (
    <div data-testid={testId} className={`cc-pf cc-pf-${c.level}`} style={{ marginBottom: 6 }}>
      <b style={{ color: COLOR[c.level], display: "inline-block", width: 18 }}>{ICON[c.level]}</b>{label}
      {c.level !== "ok" && link && <Link to={link} onClick={close} style={{ marginLeft: 8 }} data-testid={`${testId}-go`}>{t("pf.go")} ›</Link>}
      {fix && <div className="cc-sc-fix" style={{ marginLeft: 18, fontSize: 12, color: "#8c8c8c" }}>{t("sc.fix")}<FixText text={fix} /></div>}
    </div>
  );
}

function Health({ online, close, t }: { online: boolean; close: () => void; t: T }) {
  const qc = useQueryClient();
  const again = useRef(false);   // the button asks the agents' programs anew; opening the window may share an answer
  const { data, error, isFetching, refetch } = useQuery({
    queryKey: ["selfcheck"], queryFn: () => api<Result>(again.current ? "/selfcheck?fresh=true" : "/selfcheck"), staleTime: 0, gcTime: 0, retry: false });
  useEffect(() => {
    if (!data) return;
    qc.invalidateQueries({ queryKey: ["agents"] });
    qc.invalidateQueries({ queryKey: ["dashboard"] });
    try { if (data.level !== "bad") localStorage.setItem(SELFCHECK_DONE, new Date().toISOString()); } catch { /* ignore */ }
  }, [data, qc]);
  if (isFetching) return <div style={{ padding: 24, textAlign: "center" }}><Spin /><div style={{ marginTop: 8 }}>{t("sc.running")}</div></div>;
  if (error || !data) {
    return <Alert type="error" showIcon data-testid="sc-failed" message={t("sc.failed")}
                  description={<FixText text={fill(t("sc.failedFix"), { error: (error as Error | null)?.message ?? "" })} />} />;
  }
  // The live link is checked in the browser: it is this page's own connection.
  const checks: Check[] = [...data.checks, { key: "realtime", level: online ? "ok" : "warn", values: {} }];
  const level: Level = checks.some((c) => c.level === "bad") ? "bad" : checks.some((c) => c.level === "warn") ? "warn" : "ok";
  const sorted = [...checks].sort((a, b) => ORDER[a.level] - ORDER[b.level]);
  return (
    <div data-testid="selfcheck">
      <Alert type={level === "ok" ? "success" : level === "warn" ? "warning" : "error"} showIcon style={{ marginBottom: 12 }}
             message={t(`sc.level.${level}` as Key)} data-testid="sc-level" />
      {sorted.map((c, i) => (
        <Row key={`${c.key}-${c.values.id ?? i}`} c={c} t={t} close={close} link={SC_LINK[c.key]}
             testId={`sc-${c.key}${c.values.id ? `-${c.values.id}` : ""}`}
             label={fill(t(`sc.${c.key}.${c.level}` as Key), c.values)} />))}
      <div style={{ marginTop: 12, display: "flex", gap: 12, alignItems: "center" }}>
        <Button size="small" onClick={() => { again.current = true; void refetch(); }} data-testid="sc-rerun">↻ {t("sc.run")}</Button>
        {data.checked_at && <span style={{ fontSize: 12, color: "#8c8c8c" }}>{fill(t("sc.checkedAt"), { time: hhmmss(data.checked_at) })}</span>}
      </div>
    </div>
  );
}

function Overnight({ close, toHealth, t }: { close: () => void; toHealth: () => void; t: T }) {
  const { data, isFetching } = useQuery({ queryKey: ["preflight"], queryFn: () => api<Result>("/preflight"), staleTime: 0 });
  if (!data || isFetching) return <Spin />;
  return (
    <div data-testid="preflight">
      <Alert type={data.level === "ok" ? "success" : data.level === "warn" ? "warning" : "error"} showIcon
             message={t(`pf.level.${data.level}` as Key)} style={{ marginBottom: 12 }} />
      {data.checks.map((c) => (
        <div key={c.key} data-testid={`pf-${c.key}`} className={`cc-pf cc-pf-${c.level}`}>
          <b style={{ color: COLOR[c.level], display: "inline-block", width: 18 }}>{ICON[c.level]}</b>{fill(t(`pf.${c.key}.${c.level}` as Key), c.values)}
          {c.level !== "ok" && PF_LINK[c.key] && <Link to={PF_LINK[c.key]} onClick={close} style={{ marginLeft: 8 }} data-testid={`pf-go-${c.key}`}>{t("pf.go")} ›</Link>}
        </div>))}
      <div style={{ marginTop: 12 }}>
        <Button size="small" onClick={toHealth} data-testid="pf-check-agents">{t("pf.checkAgents")}</Button>
      </div>
    </div>
  );
}

/** One entry for both checks (ADR-128): is the platform healthy, and will tonight's work run by itself. */
export function SelfCheckButton({ online, t }: { online: boolean; t: T }) {
  const [open, setOpen] = useState(false);
  const [tab, setTab] = useState("health");
  useEffect(() => {
    const show = (e: Event) => { setTab((e as CustomEvent<string>).detail || "health"); setOpen(true); };
    window.addEventListener("aiops:selfcheck", show);
    return () => window.removeEventListener("aiops:selfcheck", show);
  }, []);
  const close = () => setOpen(false);
  return (
    <>
      <button type="button" className="cc-status cc-fs" data-testid="cc-selfcheck" title={t("sc.hint")}
              onClick={() => { setTab("health"); setOpen(true); }}>{t("sc.button")}</button>
      <Modal open={open} onCancel={close} footer={null} title={t("sc.title")} destroyOnHidden width={680}>
        <Typography.Paragraph type="secondary" style={{ fontSize: 12 }}>{t(tab === "health" ? "sc.intro" : "pf.title")}</Typography.Paragraph>
        <Tabs activeKey={tab} onChange={setTab} destroyOnHidden items={[
          { key: "health", label: <span data-testid="sc-tab-health">{t("sc.tabHealth")}</span>,
            children: <Health online={online} close={close} t={t} /> },
          { key: "overnight", label: <span data-testid="sc-tab-overnight">{t("pf.button")}</span>,
            children: <Overnight close={close} toHealth={() => setTab("health")} t={t} /> },
        ]} />
      </Modal>
    </>
  );
}

/** Open the self-check window from anywhere on the page (the getting-started card uses it). */
export const openSelfCheck = (tab: "health" | "overnight" = "health") =>
  window.dispatchEvent(new CustomEvent("aiops:selfcheck", { detail: tab }));
