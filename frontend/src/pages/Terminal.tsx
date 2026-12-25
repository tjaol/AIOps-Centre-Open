import { hhmm } from "../features/time";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Alert, App, Button, Grid, Input, InputNumber, Popconfirm, Select, Space, Switch, Tag, Tooltip } from "antd";
import { useCallback, useEffect, useRef, useState } from "react";
import { Link, useParams } from "react-router-dom";
import { api, download, getToken, post, wsUrl } from "../api/client";
import type { BrainstormSetup, ConversationMessage, TerminalDetail } from "../api/types";
import { useFillHeight } from "../components/CommandBar";
import { IdleTag, NudgeButton, idleMinutes, useNow } from "../components/Nudge";
import { MarkdownView } from "../components/Deliverables";
import { XTerm, type XTermHandle } from "../components/XTerm";
import { useI18n } from "../locales/i18n";
import { stateLabel } from "./Machines";
import "./machines.css";

/** A shared terminal (ADR-201): the owner and an agent see the same screen. The agent types one command at a time
 * (shown here as it goes), the owner can take the keyboard back at any moment, quote part of the screen and ask
 * about it, and must allow commands that look dangerous. */
type T = ReturnType<typeof useI18n>["t"];
const fill = (s: string, vars: Record<string, string | number>) => s.replace(/\{(\w+)\}/g, (_, k: string) => String(vars[k] ?? ""));

/** The live screen over the WebSocket: output in, keystrokes and size out; reconnects while the session is open. */
function useTerminalSocket(id: number, term: React.RefObject<XTermHandle | null>, onState: () => void) {
  const sock = useRef<WebSocket | null>(null);
  const [connected, setConnected] = useState(false);
  const [ended, setEnded] = useState(false);
  const endedRef = useRef(false);
  useEffect(() => {
    let stop = false;
    let retry = 1000;
    let timer: ReturnType<typeof setTimeout> | undefined;
    const connect = () => {
      const ws = new WebSocket(wsUrl(`/ws/terminals/${id}`));
      sock.current = ws;
      let first = true;
      ws.onopen = () => {
        ws.send(JSON.stringify({ token: getToken() }));
        setConnected(true);
        retry = 1000;
        const size = term.current?.size();
        if (size) ws.send(JSON.stringify({ t: "r", ...size }));
      };
      ws.onmessage = (ev) => {
        let msg: { t: string; d?: string };
        try { msg = JSON.parse(String(ev.data)); } catch { return; }
        if (msg.t === "o" && msg.d) {
          if (first) { term.current?.reset(); first = false; }   // a reconnect starts again from the screen so far
          term.current?.write(msg.d);
        } else if (msg.t === "s") onState();
        else if (msg.t === "closed") { endedRef.current = true; setEnded(true); onState(); }
      };
      ws.onclose = () => {
        setConnected(false);
        if (!stop && !endedRef.current) timer = setTimeout(connect, retry);
        retry = Math.min(retry * 2, 15000);
      };
    };
    connect();
    return () => { stop = true; clearTimeout(timer); sock.current?.close(); };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [id]);
  const send = useCallback((msg: object) => {
    if (sock.current?.readyState === WebSocket.OPEN) sock.current.send(JSON.stringify(msg));
  }, []);
  return { connected, ended, send };
}

function Message({ m, t }: { m: ConversationMessage; t: T }) {
  if (m.author === "owner") {
    const quote = String(m.data?.quote ?? "");
    const words = quote ? m.text.split("\n\n").slice(-1)[0] : m.text;
    return (
      <div className="tm-msg owner" data-testid="tm-owner">
        <div className="tm-who"><span className="tm-role owner">{m.data?.goal ? t("tm.goal") : t("ans.you")}</span><time>{hhmm(m.created_at)}</time></div>
        {quote && <pre className="tm-quote">{quote}</pre>}
        <div className="tm-text">{words}</div>
      </div>
    );
  }
  if (m.author === "platform") {
    return <div className={`tm-note ${m.kind === "error" ? "bad" : ""}`} data-testid="tm-note"><time>{hhmm(m.created_at)}</time> {m.text}</div>;
  }
  const busy = m.status === "pending" || m.status === "running";
  const d = m.data ?? {};
  const command = String(d.command ?? "");
  return (
    <div className={`tm-msg agent ${m.role === "operator" ? "step" : ""}`} data-testid={m.role === "operator" ? "tm-step" : "tm-answer"}>
      <div className="tm-who">
        <b className="tm-agent">{m.agent_name || m.agent_id}</b>
        {m.role === "operator" && <span className="tm-dim">{fill(t("tm.step"), { n: Number(d.step) || 0 })}</span>}
        <time>{hhmm(m.created_at)}</time>
      </div>
      {busy ? <div className="tm-dim">{m.role === "operator" ? t("tm.reading") : t("tm.thinking")}</div>
        : m.status === "failed" ? <div className="tm-bad">{m.text}</div>
        : m.status === "skipped" ? <div className="tm-dim">{t("tm.skipped")}</div>
        : m.role === "operator" ? <div className="tm-text">{m.text}</div> : <MarkdownView text={m.text} />}
      {command && (
        <div className="tm-cmdline">
          <code className="tm-cmd aiops-cmd"><span className="aiops-cmd-sym">$</span> {command}</code>
          {d.dropped ? <Tag>{fill(t("tm.notTyped"), { why: String(d.dropped) })}</Tag>
            : d.confirm === "pending" ? <Tag color="warning">{t("tm.waitConfirm")}</Tag>
            : d.sent_at ? <Tag color="success">{t("tm.typed")}</Tag> : null}
          {d.danger ? <Tag color="error">{String(d.danger)}</Tag> : null}
        </div>
      )}
      {d.status === "done" && <Tag color="success">{t("tm.saidDone")}</Tag>}
      {d.status === "need_owner" && <Tag color="warning">{t("tm.needsYou")}</Tag>}
    </div>
  );
}

export const PHONE_KEYS: [string, string][] = [["Esc", "\x1b"], ["Tab", "\t"], ["^C", "\x03"], ["^D", "\x04"], ["↑", "\x1b[A"], ["↓", "\x1b[B"],
  ["←", "\x1b[D"], ["→", "\x1b[C"], ["|", "|"], ["/", "/"], ["-", "-"], ["~", "~"]];

export default function TerminalPage() {
  const { t } = useI18n();
  const { message } = App.useApp();
  const qc = useQueryClient();
  const id = Number(useParams().id);
  const narrow = Grid.useBreakpoint().md === false;
  const term = useRef<XTermHandle | null>(null);
  const key = ["terminal", id];
  const { data: s, refetch } = useQuery({ queryKey: key, queryFn: () => api<TerminalDetail>(`/terminals/${id}`), refetchInterval: 5000 });
  const { data: setup } = useQuery({ queryKey: ["brainstorm-setup"], queryFn: () => api<BrainstormSetup>("/brainstorms/setup") });
  const onState = useCallback(() => { void refetch(); }, [refetch]);
  const { connected, send } = useTerminalSocket(id, term, onState);
  const [text, setText] = useState("");
  const [quote, setQuote] = useState("");
  const [selection, setSelection] = useState("");
  const [agentId, setAgentId] = useState<string | undefined>(undefined);
  const [maxSteps, setMaxSteps] = useState(30);
  const [colors, setColors] = useState(() => localStorage.getItem("aiops.termColors") !== "off");
  const toggleColors = (v: boolean) => { setColors(v); localStorage.setItem("aiops.termColors", v ? "on" : "off"); };
  const thread = useRef<HTMLDivElement | null>(null);
  const bodyRef = useFillHeight(!narrow);   // as tall as the window below the bar, like 指令与回答

  const open = s?.status === "open";
  const agent = s?.agent ?? {};
  const running = agent.state === "running" && s?.controller === "agent";
  const ownerTypes = open && s?.controller === "owner";
  const canHandBack = open && s?.controller === "owner" && !!agent.goal && ["paused", "stopped", "done", "failed"].includes(String(agent.state));
  const msgs = s?.messages ?? [];
  useEffect(() => {
    const el = thread.current;
    if (el) el.scrollTop = el.scrollHeight;   // newest at the bottom, like a chat
  }, [msgs.length, msgs[msgs.length - 1]?.status]);

  const act = useMutation({
    mutationFn: ({ path, body }: { path: string; body?: unknown }) => post<TerminalDetail>(`/terminals/${id}/${path}`, body ?? {}),
    onSuccess: (d) => { qc.setQueryData(key, d); },
    onError: (e: Error) => message.error(e.message, 6),
  });
  const startAgent = () => {
    if (!text.trim()) return;
    act.mutate({ path: running ? "instruct" : "agent", body: running ? { text } : { goal: text, agent_id: agentId, max_steps: maxSteps } },
      { onSuccess: () => setText("") });
  };
  const ask = () => {
    if (!text.trim()) return;
    act.mutate({ path: "ask", body: { question: text, quote, agent_id: agentId } }, { onSuccess: () => { setText(""); setQuote(""); } });
  };
  const takeQuote = () => {
    const sel = (term.current?.selection() || selection).trim();
    if (sel) setQuote(sel.slice(0, 4000));
    else message.info(t("tm.selectFirst"));
  };
  const st = s ? stateLabel(s, t) : null;
  const waiting = s?.waiting_confirm ? msgs.find((m) => m.id === s.waiting_confirm) : undefined;
  // ADR-221: how long since the agent's last step (not while it is reading the screen); 催一下 makes it report
  const now = useNow();
  const lastStep = [...msgs].reverse().find((m) => m.role === "operator");
  const thinking = lastStep?.status === "pending" || lastStep?.status === "running";
  const idle = running && !thinking && !waiting ? idleMinutes(agent.last_step_at, now) : 0;
  const canNudge = open && !!agent.goal && (agent.state === "running" || agent.state === "paused") && !waiting;

  const confirmCard = waiting ? (
            <div className="tm-confirm" data-testid="tm-confirm">
              <div><b>{t("tm.confirmTitle")}</b> <Tag color="error">{String(waiting.data?.danger ?? "")}</Tag></div>
              <code className="tm-cmd aiops-cmd"><span className="aiops-cmd-sym">$</span> {String(waiting.data?.command ?? "")}</code>
              <Space>
                <Button type="primary" danger size="small" onClick={() => act.mutate({ path: `steps/${waiting.id}/allow` })} data-testid="tm-allow">{t("tm.allow")}</Button>
                <Button size="small" onClick={() => act.mutate({ path: `steps/${waiting.id}/deny` })} data-testid="tm-deny">{t("tm.deny")}</Button>
                <Button size="small" type="link" onClick={() => act.mutate({ path: "takeover" })}>{t("tm.takeOver")}</Button>
              </Space>
            </div>
  ) : null;

  return (
    <div className={`tm-page ${narrow ? "narrow" : ""}`} data-testid="terminal-page">
      <div className="tm-bar">
        <Link to="/machines" className="tm-back"><span className="tm-back-arrow">‹</span>{t("nav.machines")}</Link>
        <b className="tm-name" data-testid="tm-name"><svg className="tm-name-icon" viewBox="0 0 16 16" width="15" height="15" aria-hidden="true"><rect x="1.5" y="2.5" width="13" height="9" rx="1.5" fill="none" stroke="currentColor" strokeWidth="1.4" /><path d="M4.5 6l2 1.5-2 1.5M8 9h3" fill="none" stroke="currentColor" strokeWidth="1.3" strokeLinecap="round" strokeLinejoin="round" /><path d="M5.5 14h5" stroke="currentColor" strokeWidth="1.4" strokeLinecap="round" /></svg><span className="aiops-machine-name">{s?.machine_name ?? "…"}</span></b>
        {s?.machine_os && <Tag color="geekblue">{t(`mc.os.${s.machine_os}` as never) || s.machine_os}</Tag>}
        {st && <Tag color={st.color} data-testid="tm-state">{st.text}</Tag>}
        {open && !connected && <Tag color="warning">{t("tm.reconnecting")}</Tag>}
        <IdleTag minutes={idle} />
        <span className="tm-grow" />
        {canNudge && <NudgeButton sid={id} onDone={(d) => qc.setQueryData(key, d)} />}
        {open && running && <Button type="primary" danger size="small" onClick={() => act.mutate({ path: "takeover" })} data-testid="tm-takeover">{t("tm.takeOver")}</Button>}
        {canHandBack && <Button type="primary" size="small" onClick={() => act.mutate({ path: "handback" })} data-testid="tm-handback">{t("tm.handBack")}</Button>}
        {open && (agent.state === "running" || agent.state === "paused") && <Button size="small" onClick={() => act.mutate({ path: "stop-agent" })} data-testid="tm-stop">{t("tm.stopAgent")}</Button>}
        <Tooltip title={t("tm.colorsHint")}>
          <span className="tm-switch"><Switch size="small" checked={colors} onChange={toggleColors} data-testid="tm-colors" /> {t("tm.colors")}</span>
        </Tooltip>
        {open && (
          <Tooltip title={t("tm.confirmDangerHint")}>
            <span className="tm-switch"><Switch size="small" checked={agent.confirm_danger !== false} data-testid="tm-confirm-danger"
              onChange={(v) => act.mutate({ path: "settings", body: { confirm_danger: v } })} /> {t("tm.confirmDanger")}</span>
          </Tooltip>
        )}
        <Button size="small" onClick={() => void download(`terminal-${id}.txt`, { path: `/terminals/${id}/log` })}>{t("tm.downloadLog")}</Button>
        {open && <Popconfirm title={t("tm.closeConfirm")} onConfirm={() => act.mutate({ path: "close" })}><Button size="small" danger>{t("tm.close")}</Button></Popconfirm>}
      </div>
      {s && !open && <Alert type="info" showIcon className="tm-closed" message={fill(t("tm.closedBecause"), { why: s.closed_reason || "—" })} />}
      {narrow && confirmCard}
      <div className="tm-body" ref={bodyRef}>
        <div className={`tm-screen ${ownerTypes ? "" : "locked"}`}>
          <XTerm ref={term} readOnly={!ownerTypes} colorize={colors} fontSize={narrow ? 11 : 13}
            onData={(d) => send({ t: "i", d })} onResize={(cols, rows) => send({ t: "r", cols, rows })} onSelection={setSelection} />
          {open && !ownerTypes && (
            <div className="tm-lock" data-testid="tm-locked">{t("tm.agentHasKeyboard")}
              <Button size="small" type="link" onClick={() => act.mutate({ path: "takeover" })}>{t("tm.takeOver")}</Button></div>
          )}
          {narrow && ownerTypes && (   // ADR-230: the keys a phone's keyboard does not have
            <div className="tm-keys" data-testid="tm-keys">
              {PHONE_KEYS.map(([label, seq]) => <button type="button" key={label} onPointerDown={(e) => e.preventDefault()}
                onClick={() => send({ t: "i", d: seq })}>{label}</button>)}
            </div>
          )}
          {selection.trim() && (
            <Button size="small" className="tm-quote-btn" onClick={takeQuote} data-testid="tm-quote">{t("tm.quoteAsk")}</Button>
          )}
        </div>
        <aside className="tm-side">
          {!narrow && confirmCard}
          {agent.brainstorm && (
            <div className="tm-goalbar" data-testid="tm-from-bs"><span className="tm-dim">{t("tm.fromBrainstorm")}</span>{" "}
              <Link to="/brainstorm">#{agent.brainstorm.id}「{agent.brainstorm.title}」</Link>
              {agent.look_only && <span className="tm-dim"> · {t("tm.lookOnly")}</span>}</div>
          )}
          {agent.goal && (
            <div className="tm-goalbar"><span className="tm-dim">{t("tm.goal")}</span> {agent.goal}
              <span className="tm-dim"> · {agent.agent_name} · {fill(t("tm.steps"), { n: agent.steps ?? 0, max: agent.max_steps ?? 30 })}</span></div>
          )}
          <div className="tm-thread" ref={thread} data-testid="tm-thread">
            {msgs.length === 0 && <div className="tm-dim tm-empty">{t("tm.emptyChat")}</div>}
            {msgs.map((m) => <Message key={m.id} m={m} t={t} />)}
          </div>
          {open && (
            <div className="tm-composer">
              {quote && (
                <div className="tm-quoted" data-testid="tm-quoted"><pre>{quote}</pre>
                  <Button size="small" type="text" onClick={() => setQuote("")}>×</Button></div>
              )}
              <Input.TextArea value={text} onChange={(e) => setText(e.target.value)} autoSize={{ minRows: 2, maxRows: 8 }} className="tm-input"
                placeholder={running ? t("tm.instructPh") : t("tm.inputPh")} data-testid="tm-input"
                onKeyDown={(e) => { if (e.key === "Enter" && (e.ctrlKey || e.metaKey)) { e.preventDefault(); if (quote) ask(); else startAgent(); } }} />
              <div className="tm-actions">
                <Button type="primary" size="small" onClick={startAgent} disabled={!text.trim() || !!quote} loading={act.isPending} data-testid="tm-do">
                  {running ? t("tm.instruct") : t("tm.letAgentDo")}</Button>
                <Button size="small" onClick={ask} disabled={!text.trim()} data-testid="tm-ask">{t("tm.ask")}</Button>
                <Select size="small" allowClear placeholder={t("tm.autoAgent")} value={agentId} onChange={setAgentId} style={{ minWidth: 120 }}
                  options={(setup?.agents ?? []).map((a) => ({ value: a.id, label: a.name }))} popupMatchSelectWidth={false} />
                {!running && <span className="tm-dim">{t("tm.maxSteps")} <InputNumber size="small" min={1} max={200} value={maxSteps}
                  onChange={(v) => setMaxSteps(Number(v) || 30)} style={{ width: 64 }} /></span>}
              </div>
            </div>
          )}
        </aside>
      </div>
    </div>
  );
}
