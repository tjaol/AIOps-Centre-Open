import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Alert, App, Button, Input, Modal, Popconfirm, Space, Tag, Typography } from "antd";
import { useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { Link, useParams } from "react-router-dom";
import { api, del, post } from "../api/client";
import type { Booking, MachineShareLink, MachineStatus, Schedule } from "../api/types";
import { useI18n } from "../locales/i18n";
import "./machines.css";
import "./schedule.css";

/** 机器时刻表 (ADR-202): book time on a machine in advance and share the timetable with someone else. The owner's
 * page is /machines/:id/schedule; the person a link is shared with opens /share/m/:token without logging in. */
type T = ReturnType<typeof useI18n>["t"];
const fill = (s: string, vars: Record<string, string | number>) => s.replace(/\{(\w+)\}/g, (_, k: string) => String(vars[k] ?? ""));
const HOUR_PX = 22;
const DAY_MS = 86_400_000;
const pad = (n: number) => String(n).padStart(2, "0");
const hm = (d: Date) => `${pad(d.getHours())}:${pad(d.getMinutes())}`;
export const dayTime = (s: string) => {
  const d = new Date(s);
  const today = new Date();
  const same = d.toDateString() === today.toDateString();
  return same ? hm(d) : `${d.getMonth() + 1}/${d.getDate()} ${hm(d)}`;
};
const localInput = (d: Date) => `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}T${hm(d)}`;
const startOfDay = (d: Date) => new Date(d.getFullYear(), d.getMonth(), d.getDate());
const WEEKDAYS = ["日", "一", "二", "三", "四", "五", "六"];

function useNarrow(): boolean {
  const q = "(max-width: 700px)";
  const [narrow, setNarrow] = useState(() => window.matchMedia?.(q).matches ?? false);
  useEffect(() => {
    const m = window.matchMedia?.(q);
    if (!m) return;
    const h = () => setNarrow(m.matches);
    m.addEventListener?.("change", h);
    return () => m.removeEventListener?.("change", h);
  }, []);
  return narrow;
}

export interface BookingBody { who: string; purpose: string; start_at: string; end_at: string }

function BookDialog({ open, start, onClose, onSubmit, busy }: {
  open: boolean; start: Date | null; onClose: () => void; onSubmit: (b: BookingBody) => void; busy: boolean;
}) {
  const { t } = useI18n();
  const [who, setWho] = useState(() => { try { return localStorage.getItem("aiops.bookWho") ?? ""; } catch { return ""; } });
  const [purpose, setPurpose] = useState("");
  const [from, setFrom] = useState("");
  const [to, setTo] = useState("");
  useEffect(() => {
    if (!open) return;
    const s = start ?? new Date(Math.ceil(Date.now() / 1_800_000) * 1_800_000);
    setFrom(localInput(s));
    setTo(localInput(new Date(s.getTime() + 2 * 3_600_000)));
    setPurpose("");
  }, [open, start]);
  const ok = who.trim() && from && to;
  const submit = () => {
    try { localStorage.setItem("aiops.bookWho", who.trim()); } catch { /* private mode */ }
    onSubmit({ who: who.trim(), purpose: purpose.trim(), start_at: new Date(from).toISOString(), end_at: new Date(to).toISOString() });
  };
  return (
    <Modal open={open} onCancel={onClose} title={t("bk.book")} okText={t("bk.book")} onOk={submit} confirmLoading={busy}
      okButtonProps={{ disabled: !ok, "data-testid": "sc-submit" } as never} destroyOnHidden width={420}>
      <div className="sc-form">
        <label>{t("bk.who")}<Input value={who} onChange={(e) => setWho(e.target.value)} placeholder={t("bk.whoPh")} maxLength={60} data-testid="sc-who" /></label>
        <label>{t("bk.purpose")}<Input value={purpose} onChange={(e) => setPurpose(e.target.value)} placeholder={t("bk.purposePh")} maxLength={500} data-testid="sc-purpose" /></label>
        <label>{t("bk.start")}<Input type="datetime-local" step={900} value={from} onChange={(e) => setFrom(e.target.value)} data-testid="sc-from" /></label>
        <label>{t("bk.end")}<Input type="datetime-local" step={900} value={to} onChange={(e) => setTo(e.target.value)} data-testid="sc-to" /></label>
        <div className="sc-dim">{t("bk.tz")}</div>
      </div>
    </Modal>
  );
}

function StatusBar({ st, t, onRefresh, refreshing }: { st: MachineStatus; t: T; onRefresh: () => void; refreshing: boolean }) {
  const color = st.state === "idle" ? "success" : st.state === "booked" ? "processing" : "warning";
  const g = st.gpu;
  const gb = (mb: number | null | undefined) => (mb == null ? "?" : (mb / 1024).toFixed(1));
  return (
    <div className="sc-status" data-testid="sc-status">
      <div className="sc-status-row">
        <Tag color={color} className="sc-state">{t(`bk.state.${st.state}` as never) || st.state}</Tag>
        {st.now ? <span>{fill(t("bk.nowBy"), { who: st.now.who, end: dayTime(st.now.end_at) })}{st.now.purpose ? ` · ${st.now.purpose}` : ""}</span> : null}
        <span className="sc-dim">{st.next ? fill(t("bk.nextBy"), { who: st.next.who, start: dayTime(st.next.start_at) }) : t("bk.noNext")}</span>
        <Button size="small" onClick={onRefresh} loading={refreshing} className="sc-refresh">{t("bk.refresh")}</Button>
      </div>
      {g?.ok && g.gpus.map((x) => (
        <div key={x.index} className="sc-gpu" data-testid="sc-gpu">
          <span className="sc-gpu-name">{x.name}</span>
          <span>{fill(t("bk.gpu"), { util: x.util ?? "?", used: gb(x.mem_used), total: gb(x.mem_total), temp: x.temp ?? "?" })}</span>
          <span className="sc-bar"><span style={{ width: `${Math.min(100, x.util ?? 0)}%` }} /></span>
        </div>
      ))}
      {g?.ok && (g.processes.length === 0 ? <div className="sc-dim">{t("bk.noProcs")}</div> : (
        <div className="sc-procs">
          {g.processes.map((p) => (
            <div key={p.pid} className="sc-proc" title={p.args || ""}>
              <b>{p.user || "?"}</b><span>{p.name}</span><span className="sc-dim">{p.mem != null ? `${gb(p.mem)} GB` : ""}</span>
              <span className="sc-dim">{p.elapsed}</span>{p.args ? <span className="sc-dim sc-args">{p.args}</span> : null}
            </div>
          ))}
        </div>
      ))}
      {g && !g.ok && <div className="sc-dim">{fill(t("bk.gpuError"), { error: g.error })}</div>}
      {!g && <div className="sc-dim">{t("bk.gpuNone")}</div>}
      {st.agent_working && <div className="sc-dim">{t("bk.agentWorking")}</div>}
      {st.warnings.map((w, i) => (
        <Alert key={i} type={w.level === "warn" ? "warning" : "info"} showIcon message={w.text} className="sc-warn" data-testid="sc-warning" />
      ))}
    </div>
  );
}

function WeekGrid({ bookings, from, days, onPick }: { bookings: Booking[]; from: Date; days: number; onPick: (d: Date) => void }) {
  const now = new Date();
  const cols = Array.from({ length: days }, (_, i) => new Date(from.getTime() + i * DAY_MS));
  return (
    <div className="sc-grid" style={{ gridTemplateColumns: `34px repeat(${days}, minmax(0, 1fr))` }} data-testid="sc-grid">
      <div />
      {cols.map((d) => (
        <div key={d.toISOString()} className={`sc-dayhead ${d.toDateString() === now.toDateString() ? "today" : ""}`}>
          {d.getMonth() + 1}/{d.getDate()} 周{WEEKDAYS[d.getDay()]}
        </div>
      ))}
      <div className="sc-hours" style={{ height: 24 * HOUR_PX }}>
        {Array.from({ length: 12 }, (_, i) => <span key={i} style={{ top: i * 2 * HOUR_PX }}>{pad(i * 2)}</span>)}
      </div>
      {cols.map((d) => {
        const start = d.getTime();
        const end = start + DAY_MS;
        const mine = bookings.filter((b) => new Date(b.end_at).getTime() > start && new Date(b.start_at).getTime() < end);
        return (
          <div key={d.toISOString()} className="sc-col" style={{ height: 24 * HOUR_PX }}
            onClick={(e) => {
              if ((e.target as HTMLElement).closest(".sc-block")) return;
              const y = e.clientY - (e.currentTarget as HTMLElement).getBoundingClientRect().top;
              const half = Math.max(0, Math.min(47, Math.floor(y / (HOUR_PX / 2))));
              onPick(new Date(start + half * 1_800_000));
            }}>
            {now.getTime() > start && now.getTime() < end && (
              <div className="sc-now" style={{ top: ((now.getTime() - start) / 3_600_000) * HOUR_PX }} />
            )}
            {mine.map((b) => {
              const s = Math.max(new Date(b.start_at).getTime(), start);
              const e = Math.min(new Date(b.end_at).getTime(), end);
              const top = ((s - start) / 3_600_000) * HOUR_PX;
              const h = Math.max(((e - s) / 3_600_000) * HOUR_PX, 10);
              return (
                <div key={b.id} className={`sc-block ${b.mine ? "mine" : "other"} ${b.source}`} style={{ top, height: h }}
                  title={`${b.who} ${dayTime(b.start_at)}–${dayTime(b.end_at)}${b.purpose ? ` · ${b.purpose}` : ""}`} data-testid={`sc-block-${b.id}`}>
                  <b>{b.who}</b>{h > 24 && <span>{hm(new Date(b.start_at))}–{hm(new Date(b.end_at))}</span>}
                  {h > 36 && b.purpose && <span className="sc-block-purpose">{b.purpose}</span>}
                </div>
              );
            })}
          </div>
        );
      })}
    </div>
  );
}

export function ScheduleView({ data, onBook, onCancel, booking, onRefresh, refreshing, from, setFrom, days, children }: {
  data: Schedule; onBook: (b: BookingBody) => Promise<unknown>; onCancel: (id: number) => void; booking: boolean;
  onRefresh: () => void; refreshing: boolean; from: Date; setFrom: (d: Date) => void; days: number; children?: ReactNode;
}) {
  const { t } = useI18n();
  const [pick, setPick] = useState<Date | null>(null);
  const [open, setOpen] = useState(false);
  const now = Date.now();
  const upcoming = data.bookings.filter((b) => new Date(b.end_at).getTime() > now);
  return (
    <>
      <StatusBar st={data.status} t={t} onRefresh={onRefresh} refreshing={refreshing} />
      <div className="sc-nav">
        <Button size="small" onClick={() => setFrom(new Date(from.getTime() - days * DAY_MS))}>{t("bk.prev")}</Button>
        <Button size="small" onClick={() => setFrom(startOfDay(new Date()))}>{t("bk.today")}</Button>
        <Button size="small" onClick={() => setFrom(new Date(from.getTime() + days * DAY_MS))}>{t("bk.next")}</Button>
        <Button type="primary" size="small" onClick={() => { setPick(null); setOpen(true); }} data-testid="sc-book">{t("bk.book")}</Button>
      </div>
      <WeekGrid bookings={data.bookings} from={from} days={days} onPick={(d) => { setPick(d); setOpen(true); }} />
      <section>
        <h3 className="mc-h3">{t("bk.upcoming")}</h3>
        {upcoming.length === 0 ? <div className="sc-dim">{t("bk.none")}</div> : (
          <div className="sc-list">
            {upcoming.map((b) => (
              <div key={b.id} className="sc-item" data-testid={`sc-item-${b.id}`}>
                <span className="sc-item-time">{dayTime(b.start_at)}–{dayTime(b.end_at)}</span>
                <b>{b.who}</b>
                {b.on_now && <Tag color="processing">{t("bk.onNow")}</Tag>}
                {b.source === "share" && <Tag color="purple">{t("bk.viaLink")}</Tag>}
                <span className="sc-dim sc-item-purpose">{b.purpose}</span>
                {b.can_cancel && (
                  <Popconfirm title={t("bk.cancelConfirm")} onConfirm={() => onCancel(b.id)}>
                    <Button size="small" type="link" danger data-testid={`sc-cancel-${b.id}`}>{b.on_now ? t("bk.endNow") : t("bk.cancel")}</Button>
                  </Popconfirm>
                )}
              </div>
            ))}
          </div>
        )}
      </section>
      {children}
      <BookDialog open={open} start={pick} onClose={() => setOpen(false)} busy={booking}
        onSubmit={(b) => { void onBook(b).then(() => setOpen(false), () => undefined); }} />
    </>
  );
}

function useRange(): { from: Date; setFrom: (d: Date) => void; days: number } {
  const narrow = useNarrow();
  const [from, setFrom] = useState(() => startOfDay(new Date()));
  return { from, setFrom, days: narrow ? 3 : 7 };
}

function Shares({ machineId }: { machineId: number }) {
  const { t } = useI18n();
  const { message } = App.useApp();
  const qc = useQueryClient();
  const [label, setLabel] = useState("");
  const [user, setUser] = useState("");
  const shares = useQuery({ queryKey: ["shares", machineId], queryFn: () => api<MachineShareLink[]>(`/machines/${machineId}/shares`) });
  const phone = useQuery({ queryKey: ["phone-access"], queryFn: () => api<{ url: string | null }>("/phone-access") });
  const base = (phone.data?.url || window.location.origin).replace(/\/$/, "");
  const make = useMutation({
    mutationFn: () => post<MachineShareLink>(`/machines/${machineId}/shares`, { label: label.trim(), machine_user: user.trim() }),
    onSuccess: () => { setLabel(""); setUser(""); void qc.invalidateQueries({ queryKey: ["shares", machineId] }); },
    onError: (e: Error) => message.error(e.message, 6),
  });
  const stop = useMutation({
    mutationFn: (id: number) => del(`/machines/${machineId}/shares/${id}`),
    onSuccess: () => void qc.invalidateQueries({ queryKey: ["shares", machineId] }),
  });
  return (
    <section className="sc-share" data-testid="sc-share">
      <h3 className="mc-h3">{t("bk.share")}</h3>
      <div className="sc-dim">{t("bk.shareHint")}</div>
      <Space wrap>
        <Input placeholder={t("bk.shareLabel")} value={label} onChange={(e) => setLabel(e.target.value)} maxLength={60} style={{ width: 140 }} data-testid="sc-share-label" />
        <Input placeholder={t("bk.shareUser")} title={t("bk.shareUserHint")} value={user} onChange={(e) => setUser(e.target.value.replace(/[^A-Za-z0-9._-]/g, ""))} maxLength={64} style={{ width: 230 }} />
        <Button onClick={() => make.mutate()} loading={make.isPending} data-testid="sc-make-link">{t("bk.makeLink")}</Button>
      </Space>
      {(shares.data ?? []).map((s) => {
        const url = `${base}/share/m/${s.token}`;
        return (
          <div key={s.id} className="sc-link" data-testid={`sc-link-${s.id}`}>
            <b>{s.label || "—"}</b>{s.machine_user && <Tag>{s.machine_user}</Tag>}
            <Typography.Text copyable={{ text: url }} className="sc-link-url">{url}</Typography.Text>
            <span className="sc-dim">{s.last_used_at ? fill(t("bk.lastUsed"), { at: dayTime(s.last_used_at) }) : t("bk.neverUsed")}</span>
            <Popconfirm title={t("bk.stopConfirm")} onConfirm={() => stop.mutate(s.id)}>
              <Button size="small" type="link" danger>{t("bk.stopLink")}</Button>
            </Popconfirm>
          </div>
        );
      })}
    </section>
  );
}

/** The owner's page: /machines/:id/schedule. */
export default function MachineSchedulePage() {
  const { t } = useI18n();
  const { message } = App.useApp();
  const qc = useQueryClient();
  const id = Number(useParams().id);
  const { from, setFrom, days } = useRange();
  const fresh = useRef(false);
  const key = ["schedule", id, from.toISOString(), days];
  const q = useQuery({
    queryKey: key, refetchInterval: 30_000,
    queryFn: async () => {
      const r = await api<Schedule>(`/machines/${id}/schedule?start=${encodeURIComponent(from.toISOString())}&days=${days}${fresh.current ? "&fresh=true" : ""}`);
      fresh.current = false;
      return r;
    },
  });
  const book = useMutation({
    mutationFn: (b: BookingBody) => post<Booking>(`/machines/${id}/bookings`, b),
    onSuccess: () => { message.success(t("bk.booked")); void qc.invalidateQueries({ queryKey: ["schedule", id] }); },
    onError: (e: Error) => message.error(e.message, 6),
  });
  const cancel = useMutation({
    mutationFn: (bid: number) => del(`/machines/${id}/bookings/${bid}`),
    onSuccess: () => { message.success(t("bk.cancelled")); void qc.invalidateQueries({ queryKey: ["schedule", id] }); },
    onError: (e: Error) => message.error(e.message, 6),
  });
  return (
    <div className="mc-page sc-page" data-testid="schedule-page">
      <div className="sc-top">
        <Link to="/machines" className="tm-back">{t("bk.back")}</Link>
        <h2 className="mc-title">{t("bk.title").split(/(\{name\})/).map((part, i) => part === "{name}"
          ? <span key={i} className="aiops-machine-name">{q.data?.machine.name ?? ""}</span> : part)}</h2>
      </div>
      <div className="mc-intro">{t("bk.intro")} {t("bk.agentRule")}</div>
      {q.isError && <Alert type="error" message={(q.error as Error).message} />}
      {q.data && (
        <ScheduleView data={q.data} from={from} setFrom={setFrom} days={days} booking={book.isPending}
          onBook={(b) => book.mutateAsync(b)} onCancel={(bid) => cancel.mutate(bid)}
          refreshing={q.isFetching} onRefresh={() => { fresh.current = true; void q.refetch(); }}>
          <div className="sc-dim">{t("bk.watch")}：{t("bk.watchHint")}</div>
          <Shares machineId={id} />
        </ScheduleView>
      )}
    </div>
  );
}

async function shareCall<T>(path: string, init: RequestInit & { json?: unknown } = {}): Promise<T> {
  const res = await fetch(`/api/v1/shared-machines/${path}`, {
    ...init, headers: init.json !== undefined ? { "Content-Type": "application/json" } : undefined,
    body: init.json !== undefined ? JSON.stringify(init.json) : undefined,
  });
  if (!res.ok) {
    let detail = res.statusText;
    try { detail = (await res.json()).detail ?? detail; } catch { /* not json */ }
    throw new Error(String(detail));
  }
  return (await res.json()) as T;
}

/** The page someone opens from a share link: /share/m/:token. No login; only this machine's timetable. */
export function SharedSchedulePage({ token }: { token: string }) {
  const { t } = useI18n();
  const { message } = App.useApp();
  const qc = useQueryClient();
  const { from, setFrom, days } = useRange();
  const fresh = useRef(false);
  const enc = encodeURIComponent(token);
  const q = useQuery({
    queryKey: ["shared", token, from.toISOString(), days], refetchInterval: 30_000, retry: false,
    queryFn: async () => {
      const r = await shareCall<Schedule>(`${enc}?start=${encodeURIComponent(from.toISOString())}&days=${days}${fresh.current ? "&fresh=true" : ""}`);
      fresh.current = false;
      return r;
    },
  });
  useEffect(() => { if (q.data) document.title = fill(t("bk.shareTitle"), { name: q.data.machine.name }); }, [q.data, t]);
  const book = useMutation({
    mutationFn: (b: BookingBody) => shareCall<Booking>(`${enc}/bookings`, { method: "POST", json: b }),
    onSuccess: () => { message.success(t("bk.booked")); void qc.invalidateQueries({ queryKey: ["shared", token] }); },
    onError: (e: Error) => message.error(e.message, 6),
  });
  const cancel = useMutation({
    mutationFn: (bid: number) => shareCall<Booking>(`${enc}/bookings/${bid}`, { method: "DELETE" }),
    onSuccess: () => { message.success(t("bk.cancelled")); void qc.invalidateQueries({ queryKey: ["shared", token] }); },
    onError: (e: Error) => message.error(e.message, 6),
  });
  const title = useMemo(() => q.data ? fill(t("bk.shareTitle"), { name: q.data.machine.name }) : "", [q.data, t]);
  return (
    <div className="mc-page sc-page sc-shared" data-testid="shared-schedule">
      <h2 className="mc-title">{title}</h2>
      {q.data?.share_label && <div className="sc-dim">{fill(t("bk.shareFor"), { label: q.data.share_label })} · {t("bk.intro")}</div>}
      {q.isError && <Alert type="error" showIcon message={t("bk.badLink")} />}
      {q.data && (
        <ScheduleView data={q.data} from={from} setFrom={setFrom} days={days} booking={book.isPending}
          onBook={(b) => book.mutateAsync(b)} onCancel={(bid) => cancel.mutate(bid)}
          refreshing={q.isFetching} onRefresh={() => { fresh.current = true; void q.refetch(); }} />
      )}
    </div>
  );
}
