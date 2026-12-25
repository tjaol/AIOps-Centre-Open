import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { App, Modal, Select } from "antd";
import { useState, type ReactNode } from "react";
import { getToken, post } from "../api/client";
import type { Agent, Conversation, ConversationMessage } from "../api/types";
import { hhmm } from "../features/time";
import { useI18n } from "../locales/i18n";
import { MarkdownView } from "./Deliverables";
import "../chatCards.css";

/** The cards an agent or the platform puts into a chat: 开工前确认 (ADR-265), 第一版 and 你中途说的话 (ADR-266), 接力 and
 * 做好了 (ADR-267). Every click is one address: POST /conversations/{id}/cards/{message} {action, text, answers}. */

type T = ReturnType<typeof useI18n>["t"];
export interface View { type: "html" | "markdown" | "image"; token: string; name: string }
interface Question { q: string; options: string[]; recommended: number; irreversible?: boolean }
interface Answered { q: string; a: string; by: "owner" | "platform" }
interface WordsItem { task_id: number; title: string; agent_name: string; state: string }
interface RelayStep { kind: "make" | "check"; agent_name: string; state: string; note: string }
interface RelayFinding { severity: string; file: string; summary: string; state: string; round: number }
export interface Card {
  type: "align" | "preview" | "words" | "relay" | "result"; state: string; task_id?: number | null; agent_name?: string;
  understanding?: string; view?: View | null; not_doing?: string[]; questions?: Question[]; answers?: Answered[]; until?: string | null; note?: string;
  ready?: string[]; doing?: string[]; differs?: string[];
  text?: string; items?: WordsItem[];
  steps?: RelayStep[]; findings?: RelayFinding[]; round?: number; max?: number; merge?: boolean; maker?: string; checker?: string; maker_name?: string; checker_name?: string;
  lines?: string[]; warn?: string; agreed_view?: View | null; delivered?: boolean;
}
export const cardOf = (m: ConversationMessage): Card | null => (m.kind === "card" && m.data?.card ? m.data.card as Card : null);

// --------------------------------------------------------------------------- the picture

/** An agent's page is shown as a picture of a page: no script runs, nothing is loaded from anywhere. */
export const sealed = (html: string) =>
  `<!doctype html><meta charset="utf-8"><meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; img-src data:"><meta name="viewport" content="width=device-width"><style>body{margin:12px;font-family:system-ui,sans-serif}</style>${html}`;

const fileText = async (token: string) => {
  const r = await fetch(`/api/v1/conversations/uploads/${token}`, { headers: { Authorization: `Bearer ${getToken()}` } });
  if (!r.ok) throw new Error(String(r.status));
  return r;
};

function ViewBody({ v, small }: { v: View; small?: boolean }) {
  const { t } = useI18n();
  const { data, isError } = useQuery({
    queryKey: ["card-view", v.token], staleTime: Infinity, retry: 1,
    queryFn: async () => {
      const r = await fileText(v.token);
      if (v.type !== "image") return r.text();
      const blob = await r.blob();
      return new Promise<string>((ok, no) => { const f = new FileReader(); f.onload = () => ok(String(f.result)); f.onerror = no; f.readAsDataURL(blob); });
    },
  });
  if (isError) return <div className="cd-none">{t("card.viewGone")}</div>;
  if (data == null) return <div className="cd-none">…</div>;
  if (v.type === "image") return <img src={data} alt={v.name} />;
  if (v.type === "markdown") return <div className="cd-md"><MarkdownView text={data} /></div>;
  return <iframe sandbox="" srcDoc={sealed(data)} title={v.name} tabIndex={small ? -1 : 0} data-testid="card-frame" />;
}

/** Small in the card; a click shows it in full. */
export function Picture({ v, label }: { v: View; label?: string }) {
  const { t } = useI18n();
  const [open, setOpen] = useState(false);
  return (
    <figure className={`cd-pic ${v.type}`}>
      {label && <figcaption>{label}</figcaption>}
      <div className="cd-pic-in"><ViewBody v={v} small />
        <button type="button" className="cd-zoom" onClick={() => setOpen(true)} aria-label={t("card.zoom")} title={t("card.zoom")} data-testid="card-zoom"><span>⤢ {t("card.zoom")}</span></button></div>
      <Modal open={open} onCancel={() => setOpen(false)} footer={null} width="min(1100px, 96vw)" title={label || t("card.picture")} destroyOnHidden>
        <div className={`cd-full ${v.type}`}><ViewBody v={v} /></div></Modal>
    </figure>
  );
}

// --------------------------------------------------------------------------- the cards

type Act = (body: { action: string; text?: string; answers?: string[] }) => void;

/** A button that first asks for one sentence. */
function Say({ label, hint, busy, tone, onSay, id }: { label: string; hint: string; busy: boolean; tone?: string; onSay: (text: string) => void; id: string }) {
  const { t } = useI18n();
  const [text, setText] = useState<string | null>(null);
  if (text == null) return <button type="button" className={`chat-btn ${tone ?? ""}`} disabled={busy} onClick={() => setText("")} data-testid={`card-${id}`}>{label}</button>;
  const send = () => { if (text.trim()) onSay(text.trim()); };
  return (
    <span className="cd-say">
      <input autoFocus value={text} placeholder={hint} onChange={(e) => setText(e.target.value)} data-testid={`card-${id}-text`} aria-label={hint}
        onKeyDown={(e) => { if (e.key === "Enter" && !e.nativeEvent.isComposing) send(); if (e.key === "Escape") setText(null); }} />
      <button type="button" className="chat-send" disabled={busy || !text.trim()} onClick={send} data-testid={`card-${id}-send`}>{t("chat.send")}</button>
      <button type="button" className="chat-btn" onClick={() => setText(null)}>{t("card.back")}</button>
    </span>
  );
}

const lines = (label: string, items: string[] | undefined, cls = "") => items?.length
  ? <div className={`cd-part ${cls}`}><b>{label}</b>{items.map((x) => <div key={x}>{x}</div>)}</div> : null;

function AlignCard({ c, act, busy, t }: { c: Card; act: Act; busy: boolean; t: T }) {
  const qs = c.questions ?? [];
  const [picked, setPicked] = useState<Record<number, string>>({});
  const open = c.state === "open";
  const pick = (i: number) => picked[i] ?? qs[i].options[qs[i].recommended];
  const head = open ? t("card.align.title") : t(`card.align.${c.state}` as Parameters<T>[0]);
  if (!open) return (
    <details className="cd-done" data-testid="card-align" data-state={c.state}>
      <summary>{c.state === "confirmed" ? "✓ " : ""}{head}{c.state === "redraft" && c.note ? `：${c.note}` : ""}</summary>
      {c.view && <Picture v={c.view} />}
      {c.understanding && <div>{c.understanding}</div>}
      {(c.answers ?? []).map((a) => <div key={a.q} className="cd-dim">{a.q} <b>{a.a}</b>{a.by === "platform" ? ` · ${t("card.align.byPlatform")}` : ""}</div>)}
      {c.state !== "redraft" && c.note ? <div className="cd-dim">{t("card.align.note")}{c.note}</div> : null}
      {c.state === "auto" && <div className="cd-dim">{t("card.align.autoHint")}</div>}
    </details>
  );
  return (
    <div className="cd wait" data-testid="card-align" data-state={c.state}>
      <div className="cd-h">{head}</div>
      <div className={`cd-cols ${c.view ? "" : "one"}`}>
        {c.view && <Picture v={c.view} />}
        <div className="cd-side">
          {c.understanding && <div>{c.understanding}</div>}
          {!!c.not_doing?.length && <div className="cd-dim">{t("card.align.notDoing")}{c.not_doing.join("、")}</div>}
          {qs.map((q, i) => (
            <div key={q.q} className="cd-q" role="radiogroup" aria-label={q.q}><div>{q.q}{q.irreversible ? <em> {t("card.align.irreversible")}</em> : null}</div>
              <div className="cd-chips">{q.options.map((o, n) => (
                <button key={o} type="button" role="radio" aria-checked={pick(i) === o} className={pick(i) === o ? "on" : ""} disabled={busy}
                  onClick={() => setPicked({ ...picked, [i]: o })} data-testid={`card-opt-${i}-${n}`}>{o}{n === q.recommended ? t("card.align.recommended") : ""}</button>))}</div>
            </div>))}
        </div>
      </div>
      <div className="cd-acts">
        <button type="button" className="chat-send" disabled={busy} onClick={() => act({ action: "go", answers: qs.map((_, i) => pick(i)) })} data-testid="card-go">{t("card.align.go")}</button>
        <Say id="change" label={t("card.align.change")} hint={t("card.align.changeHint")} busy={busy} onSay={(text) => act({ action: "change", text })} />
        <button type="button" className="chat-btn" disabled={busy} onClick={() => act({ action: "skip" })} data-testid="card-skip">{t("card.align.skip")}</button>
        <small>{c.until ? t("card.align.until").replace("{time}", hhmm(c.until)) : t("card.align.waits")}</small>
      </div>
    </div>
  );
}

function PreviewCard({ c, act, busy, t }: { c: Card; act: Act; busy: boolean; t: T }) {
  const open = c.state === "open", stopped = c.state === "stopped";
  return (
    <div className="cd" data-testid="card-preview" data-state={c.state}>
      <div className="cd-h">{t("card.preview.title")}{!open && <span className={`cd-tag ${stopped ? "warn" : ""}`}>{t(`card.preview.${c.state}` as Parameters<T>[0])}</span>}</div>
      <div className={`cd-cols ${c.view ? "" : "one"}`}>
        {c.view && <Picture v={c.view} />}
        <div className="cd-side">{lines(t("card.preview.ready"), c.ready)}{lines(t("card.preview.doing"), c.doing)}{lines(t("card.preview.differs"), c.differs, "warn")}</div>
      </div>
      {(open || stopped) && <div className="cd-acts">
        {open && <button type="button" className="chat-btn" disabled={busy} onClick={() => act({ action: "ok" })} data-testid="card-ok">{t("card.preview.ok")}</button>}
        {open && <button type="button" className="chat-btn warn" disabled={busy} onClick={() => act({ action: "stop" })} data-testid="card-stop">{t("card.preview.stop")}</button>}
        {stopped && <Say id="fix" label={t("card.preview.fix")} hint={t("card.preview.fixHint")} busy={busy} onSay={(text) => act({ action: "fix", text })} />}
        <small>{t(open ? "card.preview.hint" : "card.preview.stoppedHint")}</small>
      </div>}
    </div>
  );
}

function WordsCard({ c, act, busy, t }: { c: Card; act: Act; busy: boolean; t: T }) {
  const who = [...new Set((c.items ?? []).map((i) => i.agent_name).filter(Boolean))].join("、") || "Agent";
  const text = t(`card.words.${c.state}` as Parameters<T>[0]).replace("{agent}", who);
  return (
    <div className="cd-words" data-testid="card-words" data-state={c.state}>
      <i className={`cd-dot ${c.state}`} />{text}
      {c.state === "waiting" && <button type="button" className="cd-link" disabled={busy} onClick={() => act({ action: "separate" })} data-testid="card-separate">{t("card.words.separate")}</button>}
    </div>
  );
}

function RelayCard({ c, act, busy, t, agents }: { c: Card; act: Act; busy: boolean; t: T; agents: Agent[] }) {
  const running = c.state === "running", asks = c.state === "need_owner";
  const steps = c.steps ?? [];
  let made = 0;
  const others = agents.filter((a) => a.enabled && a.capabilities.includes("review") && a.id !== c.maker && a.id !== c.checker);
  const now = steps[steps.length - 1];
  const doing = running && now ? t(now.kind === "check" ? "card.relay.checking" : "card.relay.making").replace("{agent}", now.agent_name)
    .replace("{n}", String(c.round ?? 1)) : t(`card.relay.${c.state}` as Parameters<T>[0]);
  const found = c.findings ?? [];
  return (
    <div className={`cd ${asks ? "wait" : ""}`} data-testid="card-relay" data-state={c.state}>
      <div className="cd-h">{doing}</div>
      <ol className="cd-steps">
        {steps.map((s, i) => {
          const again = s.kind === "make" && made > 0;
          if (s.kind === "make") made += 1;
          return <li key={i} className={s.state}><i className={`cd-dot ${s.state === "running" ? "sent" : s.state === "done" ? "done" : "bad"}`} />
            <b>{s.agent_name} {t(s.kind === "check" ? "card.relay.check" : again ? "card.relay.fix" : "card.relay.make")}</b>
            <span>{s.note || t(`card.relay.step.${s.state}` as Parameters<T>[0])}</span></li>;
        })}
        {running && <li className="todo"><i className="cd-dot" /><b>{t(c.merge ? "card.relay.merge" : "card.relay.call")}</b><span>{t(c.merge ? "card.relay.mergeHint" : "card.relay.callHint")}</span></li>}
      </ol>
      {found.length > 0 && <ul className="cd-found">{found.map((f, i) => (
        <li key={i} className={f.state}><span>{f.summary}</span><em>{t(`card.relay.f.${f.state}` as Parameters<T>[0])}</em></li>))}</ul>}
      {c.note && <div className="cd-dim">{c.note}</div>}
      {(running || asks) && <div className="cd-acts">
        {asks && <button type="button" className="chat-send" disabled={busy} onClick={() => act({ action: "more" })} data-testid="card-more">{t("card.relay.more")}</button>}
        {others.length > 0 && <Select size="small" className="cd-switch" disabled={busy} value={null} placeholder={t("card.relay.switch")} popupMatchSelectWidth={false}
          onChange={(v: string | null) => { if (v) act({ action: "switch", text: v }); }} options={others.map((a) => ({ value: a.id, label: a.display_name || a.id }))} data-testid="card-switch" />}
        <button type="button" className="chat-btn" disabled={busy} onClick={() => act({ action: "show" })} data-testid="card-show">{t("card.relay.show")}</button>
        <button type="button" className="chat-btn warn" disabled={busy} onClick={() => act({ action: "stop" })} data-testid="card-stop">{t("card.relay.stop")}</button>
        {running && <small>{t("card.relay.max").replace("{n}", String(c.max ?? 3))}</small>}
      </div>}
    </div>
  );
}

function ResultCard({ c, act, busy, t }: { c: Card; act: Act; busy: boolean; t: T }) {
  const open = c.state === "open";
  const pics = (c.view ? 1 : 0) + (c.agreed_view ? 1 : 0);
  return (
    <div className={`cd ${open ? "good" : ""}`} data-testid="card-result" data-state={c.state}>
      <div className="cd-h">{t("card.result.title")}{!open && <span className="cd-tag">{t(`card.result.${c.state}` as Parameters<T>[0])}</span>}</div>
      {pics > 0 && <div className={`cd-pics n${pics}`}>
        {c.agreed_view && <Picture v={c.agreed_view} label={t("card.result.agreed")} />}
        {c.view && <Picture v={c.view} label={t("card.result.made")} />}</div>}
      <div className="cd-facts">{(c.lines ?? []).map((x) => <div key={x}>{x}</div>)}</div>
      {c.warn && <div className="cd-warn">{c.warn}</div>}
      {open && <div className="cd-acts">
        <button type="button" className="chat-send" disabled={busy} onClick={() => act({ action: "accept" })} data-testid="card-accept">{t("card.result.accept")}</button>
        <Say id="almost" label={t("card.result.almost")} hint={t("card.result.almostHint")} busy={busy} onSay={(text) => act({ action: "almost", text })} />
        <Say id="no" label={t("card.result.no")} hint={t("card.result.noHint")} busy={busy} tone="warn" onSay={(text) => act({ action: "no", text })} />
        <small>{t(c.delivered ? "card.result.isDelivered" : "card.result.willDeliver")}</small>
      </div>}
    </div>
  );
}

export function ChatCard({ m, conv, agents }: { m: ConversationMessage; conv: Pick<Conversation, "id">; agents: Agent[] }): ReactNode {
  const { t } = useI18n();
  const { message } = App.useApp();
  const qc = useQueryClient();
  const send = useMutation({
    mutationFn: (body: { action: string; text?: string; answers?: string[] }) => post<Conversation>(`/conversations/${conv.id}/cards/${m.id}`, body),
    onSuccess: (r) => { qc.setQueryData(["conversation", r.id], r); void qc.invalidateQueries({ queryKey: ["chat-list"] }); },
    onError: (e: Error) => { message.error(e.message, 6); void qc.invalidateQueries({ queryKey: ["conversation", conv.id] }); },
    onSettled: () => qc.invalidateQueries({ queryKey: ["waiting"] }),
  });
  const c = cardOf(m);
  if (!c) return null;
  const p = { c, t, busy: send.isPending, act: (b: Parameters<Act>[0]) => send.mutate(b) };
  return c.type === "align" ? <AlignCard {...p} /> : c.type === "preview" ? <PreviewCard {...p} /> : c.type === "words" ? <WordsCard {...p} />
    : c.type === "relay" ? <RelayCard {...p} agents={agents} /> : c.type === "result" ? <ResultCard {...p} /> : <div className="chat-note">{m.text}</div>;
}

// --------------------------------------------------------------------------- arranging a relay

export interface RelayPlan { maker: string; checker: string; merge: boolean }
const short = (a: Agent) => ({ claude_code: "Claude", codex: "Codex" } as Record<string, string>)[a.provider_id] ?? (a.display_name || a.id);

/** One agent makes, one of another maker checks: a pair per direction, with and without asking at the end. */
export function relayPlans(agents: Agent[]): { key: string; plan: RelayPlan; maker: string; checker: string }[] {
  const on = agents.filter((a) => a.enabled);
  const first = (cap: string) => on.filter((a) => a.capabilities.includes(cap)).filter((a, i, all) => all.findIndex((b) => b.provider_id === a.provider_id) === i);
  return [false, true].flatMap((merge) => first("develop").flatMap((d) => first("review").filter((r) => r.provider_id !== d.provider_id)
    .map((r) => ({ key: `${d.id}>${r.id}${merge ? "!" : ""}`, plan: { maker: d.id, checker: r.id, merge }, maker: short(d), checker: short(r) }))));
}

export function RelayPicker({ agents, value, onChange, disabled, compact }: { compact?: boolean; agents: Agent[]; value: RelayPlan | null; onChange: (p: RelayPlan | null) => void; disabled?: boolean }) {
  const { t } = useI18n();
  const plans = relayPlans(agents);
  if (!plans.length) return null;
  const name = (p: (typeof plans)[number]) => t(p.plan.merge ? "card.relay.planMerge" : "card.relay.plan").replace("{maker}", p.maker).replace("{checker}", p.checker);
  const on = plans.find((p) => value && p.plan.maker === value.maker && p.plan.checker === value.checker && p.plan.merge === value.merge);
  return (
    <span className={`chat-relay ${on ? "on" : ""}`} title={t("card.relay.pickHint")}>
      <Select size="small" variant="borderless" popupMatchSelectWidth={false} className="chat-model-sel" disabled={disabled} value={on?.key ?? ""} data-testid="chat-relay"
        onChange={(k: string) => onChange(plans.find((p) => p.key === k)?.plan ?? null)}
        labelRender={() => <span>{on ? (compact ? `${t("card.relay.pick")} ✓` : name(on)) : t("card.relay.pick")}</span>}
        options={[{ value: "", label: t("card.relay.off") }, ...plans.map((p) => ({ value: p.key, label: name(p) }))]} />
    </span>
  );
}
