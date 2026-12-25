import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Alert, App, Button, Collapse, Input, InputNumber, Modal, Popconfirm, Segmented, Space, Switch, Tag, Tooltip, Typography } from "antd";
import { useState } from "react";
import { Link, useNavigate } from "react-router-dom";
import { api, del, post } from "../api/client";
import type { EnrollCode, HfRelay, Machine, MachineFinding, MachineOs, TerminalSummary } from "../api/types";
import { useI18n } from "../locales/i18n";
import "./machines.css";
import { dayTime } from "./Schedule";

/** 算力 (ADR-201): the owner's own computers (a GPU box, a Mac). Each joins with one pasted line, over SSH or the
 * small machine agent; then a terminal opens in the browser that the owner and an agent share. */
type T = ReturnType<typeof useI18n>["t"];
const fill = (s: string, vars: Record<string, string | number>) => s.replace(/\{(\w+)\}/g, (_, k: string) => String(vars[k] ?? ""));
const when = (s: string | null) => (s ? dayTime(s) : "");
const osLabel = (os: string, t: T) => t(`mc.os.${os}` as never) || os;

export function stateLabel(term: Pick<TerminalSummary, "status" | "controller" | "agent">, t: T): { text: string; color: string } {
  if (term.status !== "open") return { text: t("mc.closed"), color: "default" };
  const s = term.agent?.state;
  if (term.controller === "agent" && s === "running") return { text: t("mc.agentWorking"), color: "processing" };
  if (s === "paused") return { text: t("mc.agentPaused"), color: "warning" };
  return { text: t("mc.youControl"), color: "success" };
}

function useBaseUrl(): string {
  const { data } = useQuery({ queryKey: ["phone-access"], queryFn: () => api<{ url: string | null }>("/phone-access") });
  return data?.url || window.location.origin;
}

function AddMachine({ open, onClose }: { open: boolean; onClose: () => void }) {
  const { t } = useI18n();
  const { message } = App.useApp();
  const qc = useQueryClient();
  const defaultBase = useBaseUrl();
  const [os, setOs] = useState<MachineOs>("linux");
  const [connection, setConnection] = useState<"ssh" | "agent">("ssh");
  const [name, setName] = useState("");
  const [base, setBase] = useState<string | null>(null);
  const [code, setCode] = useState<EnrollCode | null>(null);
  const baseUrl = base ?? defaultBase;
  const local = /\/\/(127\.0\.0\.1|localhost)(:|\/|$)/.test(baseUrl);
  const conn = os === "windows" ? "ssh" : connection;
  const make = useMutation({
    mutationFn: () => post<EnrollCode>("/machines/enroll-codes", { os, connection: conn, base_url: baseUrl, name: name.trim() }),
    onSuccess: setCode,
    onError: (e: Error) => message.error(e.message, 6),
  });
  // while the dialog is open, the new machine appears as soon as its script reports
  useQuery({ queryKey: ["machines"], queryFn: () => api<Machine[]>("/machines"), enabled: open && !!code, refetchInterval: 3000 });
  const close = () => { setCode(null); onClose(); void qc.invalidateQueries({ queryKey: ["machines"] }); };
  const how = os === "windows" ? t("mc.howWindows") : os === "macos" ? t("mc.howMac") : t("mc.howLinux");
  return (
    <Modal open={open} onCancel={close} footer={null} title={t("mc.add")} width={720} destroyOnHidden>
      <div className="mc-add">
        <div className="mc-row"><span className="mc-label">{t("mc.system")}</span>
          <Segmented value={os} onChange={(v) => { setOs(v as MachineOs); setCode(null); }} data-testid="mc-os"
            options={[{ label: "Windows", value: "windows" }, { label: "macOS", value: "macos" }, { label: "Linux", value: "linux" }]} /></div>
        <div className="mc-row"><span className="mc-label">{t("mc.connection")}</span>
          <Segmented value={conn} onChange={(v) => { setConnection(v as "ssh" | "agent"); setCode(null); }} data-testid="mc-conn"
            options={[{ label: "SSH", value: "ssh" }, { label: t("mc.agentConn"), value: "agent", disabled: os === "windows" }]} /></div>
        <div className="mc-hint">{conn === "ssh" ? t("mc.sshHint") : t("mc.agentHint")}{os === "windows" ? " " + t("mc.windowsSshOnly") : ""}</div>
        <div className="mc-row"><span className="mc-label">{t("mc.name")}</span>
          <Input value={name} onChange={(e) => setName(e.target.value)} placeholder={t("mc.namePh")} maxLength={100} style={{ maxWidth: 320 }} data-testid="mc-name" /></div>
        <div className="mc-row"><span className="mc-label">{t("mc.platformUrl")}</span>
          <Input value={baseUrl} onChange={(e) => { setBase(e.target.value); setCode(null); }} style={{ maxWidth: 420 }} data-testid="mc-base" /></div>
        {local && <Alert type="warning" showIcon message={t("mc.localUrl")} description={<Link to="/phone">{t("mc.toPhone")}</Link>} />}
        <Button type="primary" onClick={() => make.mutate()} loading={make.isPending} data-testid="mc-make">{t("mc.makeCommand")}</Button>
        {code && (
          <div className="mc-cmd" data-testid="mc-command">
            <div className="mc-hint">{how}</div>
            <Typography.Paragraph code copyable={{ text: code.command }} className="mc-code">{code.command}</Typography.Paragraph>
            <div className="mc-hint">{fill(t("mc.codeExpires"), { at: when(code.expires_at) })}</div>
          </div>
        )}
      </div>
    </Modal>
  );
}

function ManualSsh() {
  const { t } = useI18n();
  const { message } = App.useApp();
  const qc = useQueryClient();
  const key = useQuery({ queryKey: ["machines", "public-key"], queryFn: () => api<{ public_key: string }>("/machines/public-key") });
  const [form, setForm] = useState({ name: "", os: "linux", address: "", port: 22, username: "" });
  const add = useMutation({
    mutationFn: () => post<Machine>("/machines", form),
    onSuccess: () => { message.success(t("mc.added")); void qc.invalidateQueries({ queryKey: ["machines"] }); },
    onError: (e: Error) => message.error(e.message, 6),
  });
  return (
    <div className="mc-add">
      <div className="mc-hint">{t("mc.manualHint")}</div>
      <Typography.Paragraph code copyable className="mc-code">{key.data?.public_key ?? "…"}</Typography.Paragraph>
      <Space wrap>
        <Input placeholder={t("mc.name")} value={form.name} onChange={(e) => setForm({ ...form, name: e.target.value })} style={{ width: 150 }} />
        <Segmented size="small" value={form.os} onChange={(v) => setForm({ ...form, os: String(v) })}
          options={[{ label: "Windows", value: "windows" }, { label: "macOS", value: "macos" }, { label: "Linux", value: "linux" }]} />
        <Input placeholder={t("mc.addressPh")} value={form.address} onChange={(e) => setForm({ ...form, address: e.target.value })} style={{ width: 200 }} />
        <InputNumber min={1} max={65535} value={form.port} onChange={(v) => setForm({ ...form, port: Number(v) || 22 })} style={{ width: 90 }} />
        <Input placeholder={t("mc.user")} value={form.username} onChange={(e) => setForm({ ...form, username: e.target.value })} style={{ width: 130 }} />
        <Button onClick={() => add.mutate()} loading={add.isPending} disabled={!form.name || !form.address || !form.username}>{t("mc.addManual")}</Button>
      </Space>
    </div>
  );
}

function gb(n?: number): string {
  const v = n ?? 0;
  return v >= 1e9 ? `${(v / 1e9).toFixed(1)} GB` : v >= 1e6 ? `${(v / 1e6).toFixed(0)} MB` : `${Math.round(v / 1e3)} KB`;
}

/** HF 中转 (ADR-211): the machine downloads from Hugging Face through this PC. SSH Linux / Mac machines only. */
function HfRelayRow({ m }: { m: Machine }) {
  const { t } = useI18n();
  const { message } = App.useApp();
  const qc = useQueryClient();
  const set = useMutation({
    mutationFn: (enabled: boolean) => post<Machine>(`/machines/${m.id}/hf-relay`, { enabled }),
    onSuccess: () => void qc.invalidateQueries({ queryKey: ["machines"] }),
    onError: (e: Error) => message.error(e.message, 6),
  });
  if (m.connection !== "ssh" || m.os === "windows") return null;
  const r: HfRelay | null | undefined = m.hf_relay;
  const tag = !r ? null
    : r.state === "on" ? <Tag color="success">{t("mc.hfOn")}</Tag>
    : r.state === "connecting" ? <Tag color="processing">{t("mc.hfConnecting")}</Tag>
    : <Tag color="error">{t("mc.hfRetrying")}</Tag>;
  return (
    <div className="mc-card-info" data-testid={`mc-hf-${m.id}`}>
      <Space size={6} wrap>
        <Tooltip title={t("mc.hfHelp")}>
          <span>{t("mc.hfRelay")}</span>
        </Tooltip>
        <Switch size="small" checked={!!r} loading={set.isPending} onChange={(v) => set.mutate(v)} data-testid={`mc-hf-switch-${m.id}`} />
        {tag}
        {r?.state === "on" && <code>hf-via-pc hf download …</code>}
      </Space>
      {r && r.state !== "on" && r.detail && <div className="mc-card-err">{r.detail}</div>}
      {r?.state === "on" && (r.connections ?? 0) + (r.refused ?? 0) > 0 && (
        <div className="mc-dim">{fill(t("mc.hfStats"), { n: r.connections ?? 0, down: gb(r.bytes_down), refused: r.refused ?? 0 })}
          {r.last_refused ? ` · ${fill(t("mc.hfLastRefused"), { host: r.last_refused })}` : ""}</div>
      )}
    </div>
  );
}

function MachineCard({ m }: { m: Machine }) {
  const { t } = useI18n();
  const { message, modal } = App.useApp();
  const qc = useQueryClient();
  const nav = useNavigate();
  const open = useMutation({
    mutationFn: () => post<TerminalSummary>("/terminals", { machine_id: m.id, cols: 120, rows: 32 }),
    onSuccess: (term) => nav(`/terminals/${term.id}`),
    onError: (e: Error) => modal.error({ title: t("mc.openFailed"), content: e.message }),
  });
  const check = useMutation({
    mutationFn: () => post<{ ok: boolean; detail: string }>(`/machines/${m.id}/check`),
    onSuccess: (r) => { (r.ok ? message.success : message.error)(r.detail, 6); void qc.invalidateQueries({ queryKey: ["machines"] }); },
    onError: (e: Error) => message.error(e.message, 6),
  });
  const remove = useMutation({
    mutationFn: () => del(`/machines/${m.id}`),
    onSuccess: () => { message.success(t("mc.removed")); void qc.invalidateQueries({ queryKey: ["machines"] }); },
  });
  const status = m.connection === "agent"
    ? (m.online ? <Tag color="success">{t("mc.online")}</Tag> : <Tag color="error">{t("mc.offline")}</Tag>)
    : m.last_error ? <Tooltip title={m.last_error}><Tag color="error">{t("mc.lastFailed")}</Tag></Tooltip>
    : m.last_ok_at ? <Tag color="success">{fill(t("mc.lastOk"), { at: when(m.last_ok_at) })}</Tag>
    : <Tag>{t("mc.notChecked")}</Tag>;
  const findings = ((m.info as unknown as { findings?: MachineFinding[] }).findings ?? []).slice(0, 6);
  const info = [m.info.gpu && `GPU ${m.info.gpu}`, m.info.cpu, m.info.memory, m.info.os_version].filter(Boolean);
  return (
    <div className="mc-card" data-testid={`mc-machine-${m.id}`}>
      <div className="mc-card-head">
        <b className="mc-card-name aiops-machine-name">{m.name}</b>
        <Tag color="geekblue">{osLabel(m.os, t)}</Tag>
        <Tag color={m.connection === "agent" ? "purple" : "blue"}>{m.connection === "agent" ? t("mc.agentConn") : "SSH"}</Tag>
        {status}
        {m.open_terminals > 0 && <Tag color="processing">{fill(t("mc.openCount"), { n: m.open_terminals })}</Tag>}
      </div>
      {info.length > 0 && <div className="mc-card-info">{info.join(" · ")}</div>}
      <div className="mc-card-info mc-dim">
        {m.connection === "ssh" ? `${m.username}@${m.addresses[0] ?? "?"}${m.port !== 22 ? `:${m.port}` : ""}` : m.info.hostname || ""}
        {m.connection === "ssh" && !m.host_key_pinned && <span> · {t("mc.notPinned")}</span>}
      </div>
      {m.booking_now ? <div className="mc-card-info mc-book-now">{fill(t("mc.bookNow"), { who: m.booking_now.who, end: dayTime(m.booking_now.end_at) })}{m.booking_now.purpose ? ` · ${m.booking_now.purpose}` : ""}</div>
        : m.booking_next ? <div className="mc-card-info mc-dim">{fill(t("mc.bookNext"), { who: m.booking_next.who, start: dayTime(m.booking_next.start_at) })}</div> : null}
      {m.last_error && <div className="mc-card-err">{m.last_error}</div>}
      <HfRelayRow m={m} />
      {findings.length > 0 && (
        <details className="mc-findings" data-testid={`mc-findings-${m.id}`}>
          <summary>{t("mc.findings")} · {findings.length}</summary>
          {findings.map((f, i) => (
            <div key={i} className="mc-finding">
              <span className="mc-dim">{when(f.at)} · {f.agent}{f.brainstorm ? ` · ${fill(t("mc.fromBs"), { id: f.brainstorm.id })}` : ""}</span>
              <div>{f.summary || f.goal}</div>
            </div>
          ))}
        </details>
      )}
      <Space wrap size={6}>
        <Button type="primary" size="small" onClick={() => open.mutate()} loading={open.isPending} data-testid={`mc-open-${m.id}`}>{t("mc.openTerminal")}</Button>
        <Button size="small" onClick={() => nav(`/machines/${m.id}/schedule`)} data-testid={`mc-schedule-${m.id}`}>{t("bk.button")}</Button>
        <Button size="small" onClick={() => check.mutate()} loading={check.isPending}>{t("mc.check")}</Button>
        <Popconfirm title={t("mc.removeConfirm")} description={<div style={{ maxWidth: 320 }}>{m.connection === "agent" ? t("mc.removeAgentNote") : t("mc.removeSshNote")}</div>}
          onConfirm={() => remove.mutate()}>
          <Button size="small" danger>{t("mc.remove")}</Button>
        </Popconfirm>
      </Space>
    </div>
  );
}

export default function MachinesPage() {
  const { t } = useI18n();
  const [adding, setAdding] = useState(false);
  const machines = useQuery({ queryKey: ["machines"], queryFn: () => api<Machine[]>("/machines"), refetchInterval: 15_000 });
  const terms = useQuery({ queryKey: ["terminals"], queryFn: () => api<TerminalSummary[]>("/terminals?limit=20"), refetchInterval: 10_000 });
  const list = machines.data ?? [];
  return (
    <div className="mc-page" data-testid="machines-page">
      <div className="mc-top">
        <div>
          <h2 className="mc-title aiops-ptitle">{t("mc.title")}</h2>
          <p className="mc-intro">{t("mc.intro")}</p>
        </div>
        <Button type="primary" onClick={() => setAdding(true)} data-testid="mc-add">{t("mc.add")}</Button>
      </div>
      {machines.isSuccess && list.length === 0 && <div className="mc-empty">{t("mc.empty")}</div>}
      <div className="mc-grid">{list.map((m) => <MachineCard key={m.id} m={m} />)}</div>
      {(terms.data ?? []).length > 0 && (
        <section className="mc-section">
          <h3 className="mc-h3">{t("mc.terminals")}</h3>
          <div className="mc-terms">
            {(terms.data ?? []).map((x) => {
              const st = stateLabel(x, t);
              return (
                <Link key={x.id} to={`/terminals/${x.id}`} className={`mc-term ${x.status}`} data-testid={`mc-term-${x.id}`}>
                  <span className="mc-term-id">#{x.id}</span><b className="aiops-machine-name">{x.machine_name}</b>
                  <Tag color={st.color}>{st.text}</Tag>
                  {x.agent?.goal && <span className="mc-dim mc-term-goal">{x.agent.goal}</span>}
                  <span className="mc-dim mc-term-time">{when(x.created_at)}</span>
                </Link>
              );
            })}
          </div>
        </section>
      )}
      <Collapse ghost size="small" className="mc-section"
        items={[{ key: "manual", label: t("mc.manual"), children: <ManualSsh /> }]} />
      <AddMachine open={adding} onClose={() => setAdding(false)} />
    </div>
  );
}
