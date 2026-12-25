import { dayTime, hhmm as clock } from "../features/time";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { App, Tooltip } from "antd";
import { api } from "../api/client";
import { useRole } from "../features/useRole";
import { useI18n } from "../locales/i18n";
import "./quotaBadge.css";

/** ADR-220: a Claude (or, ADR-235, Codex) account's plan quota as the platform last read it (GET /dashboard, /agents/models). */
export interface QuotaView {
  left_pct: number | null; window: string; resets_at: string | null; source: "real" | "estimate" | "";
  windows: Record<string, { used_pct: number | null; resets_at: string | null; source: string }>;
  probe_at?: string | null; probe_error?: string;
}

const TEXT = {
  zh: {
    left: "额度剩 {p}%", reset: "{t} 重置", est: "估", none: "额度未读到",
    win: { five_hour: "5 小时", seven_day: "7 天", seven_day_opus: "7 天 Opus", seven_day_sonnet: "7 天 Sonnet" } as Record<string, string>,
    used: "{w}：已用 {p}%", src: { run: "运行时 Claude 报的", probe: "定时向账号查询", estimate: "按平台记的用量估算" } as Record<string, string>,
    noneHint: "还没有这个账号的额度读数：跑过一次任务、或下一次定时查询（每 15 分钟）后就有，也可以点 ↻ 现在读。",
    read: "上次查询：{t}", refresh: "现在重新读额度", ok: "已读到最新额度：剩 {p}%", fail: "没读到最新额度：{e}",
  },
  en: {
    left: "{p}% quota left", reset: "resets {t}", est: "est.", none: "quota not read yet",
    win: { five_hour: "5-hour", seven_day: "7-day", seven_day_opus: "7-day Opus", seven_day_sonnet: "7-day Sonnet" } as Record<string, string>,
    used: "{w}: {p}% used", src: { run: "reported by Claude in a run", probe: "read from the account", estimate: "estimated from the platform's own usage" } as Record<string, string>,
    noneHint: "No reading for this account yet: it comes with its next run or the next check (every 15 minutes), or press ↻ to read it now.",
    read: "last checked: {t}", refresh: "Read the quota now", ok: "Latest quota read: {p}% left", fail: "Could not read the latest quota: {e}",
  },
};

/** A window without a name of its own comes as its length: "30d", "3h" (ADR-235). */
const winName = (w: string, lang: "zh" | "en") => TEXT[lang].win[w]
  ?? w.replace(/^(\d+)([dh])$/, (_, n: string, u: string) => lang === "zh" ? `${n} ${u === "d" ? "天" : "小时"}` : `${n}-${u === "d" ? "day" : "hour"}`);

const hhmm = (iso: string) => {
  const d = new Date(iso);
  const sameDay = d.toDateString() === new Date().toDateString();
  return sameDay ? clock(d)
    : dayTime(d);
};

/** "额度剩 62% · 14:30 重置": red under 10 %, amber under 25 %; the windows and where the number came from on hover.
 * With `agentId`, an admin also gets ↻ to read the account now (ADR-246). */
export function QuotaBadge({ q, testId, agentId }: { q?: QuotaView | null; testId?: string; agentId?: string }) {
  const admin = useRole() === "admin";
  if (!q) return null;
  return (
    <span className="quota-wrap">
      <QuotaText q={q} testId={testId} />
      {agentId && admin ? <QuotaRefresh agentId={agentId} /> : null}
    </span>);
}

function QuotaRefresh({ agentId }: { agentId: string }) {
  const { lang } = useI18n();
  const L = TEXT[lang];
  const { message } = App.useApp();
  const qc = useQueryClient();
  const read = useMutation({
    mutationFn: () => api<QuotaView>(`/agents/${agentId}/quota/refresh`, { method: "POST" }),
    onSuccess: (r) => {
      if (r.probe_error || r.left_pct == null) message.warning(L.fail.replace("{e}", r.probe_error || L.none), 8);
      else message.success(L.ok.replace("{p}", String(r.left_pct)));
      qc.invalidateQueries({ queryKey: ["dashboard"] });
      qc.invalidateQueries({ queryKey: ["agent-models"] });
    },
    onError: (e: Error) => message.error(e.message),
  });
  // On the overview the whole card is a link: the button must not open it.
  return (
    <button type="button" className={`quota-refresh ${read.isPending ? "busy" : ""}`} title={L.refresh} aria-label={L.refresh}
      disabled={read.isPending} data-testid={`quota-refresh-${agentId}`}
      onClick={(e) => { e.preventDefault(); e.stopPropagation(); read.mutate(); }}>
      <svg viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" strokeWidth="2.4" strokeLinecap="round" strokeLinejoin="round" aria-hidden>
        <path d="M20 11a8 8 0 1 0-2.3 6.3" /><path d="M20 4v7h-7" /></svg>
    </button>);
}

function QuotaText({ q, testId }: { q: QuotaView; testId?: string }) {
  const { lang } = useI18n();
  const L = TEXT[lang];
  if (q.left_pct == null) {
    return <Tooltip title={q.probe_error || L.noneHint}>
      <span className="quota-badge none" data-testid={testId}>{L.none}</span></Tooltip>;
  }
  const level = q.left_pct < 10 ? "low" : q.left_pct < 25 ? "warn" : "ok";
  const tip = (
    <div>
      {Object.entries(q.windows).map(([w, v]) => (
        <div key={w}>{L.used.replace("{w}", winName(w, lang)).replace("{p}", String(Math.round(v.used_pct ?? 0)))}
          {v.resets_at ? ` · ${L.reset.replace("{t}", hhmm(v.resets_at))}` : ""} · {L.src[v.source] ?? v.source}</div>))}
      {q.probe_at ? <div>{L.read.replace("{t}", hhmm(q.probe_at))}</div> : null}
      {q.probe_error ? <div>{q.probe_error}</div> : null}
    </div>);
  return (
    <Tooltip title={tip}>
      <span className={`quota-badge ${level}`} data-testid={testId}>
        <span>{L.left.replace("{p}", String(q.left_pct))}{q.source === "estimate" ? ` (${L.est})` : ""}</span>
        {q.resets_at ? <>{" "}<span>· {L.reset.replace("{t}", hhmm(q.resets_at))}</span></> : ""}
      </span>
    </Tooltip>);
}
