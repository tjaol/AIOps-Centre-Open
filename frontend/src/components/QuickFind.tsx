import { useQuery } from "@tanstack/react-query";
import { Modal } from "antd";
import { useEffect, useMemo, useRef, useState, type KeyboardEvent, type ReactNode } from "react";
import { useNavigate } from "react-router-dom";
import { api } from "../api/client";
import type { components } from "../api/schema.gen";
import { stateLabel } from "../features/labels";
import { useI18n } from "../locales/i18n";
import { useDebounced } from "./ChatParts";

type T = ReturnType<typeof useI18n>["t"];
type Hit = components["schemas"]["HitOut"];
export interface Place { url: string; label: string; icon?: ReactNode; words?: string }
interface Row { key: string; kind: string; title: string; detail: string; url: string; state?: string; icon?: ReactNode }

const RECENT_KEY = "aiops.find.recent";
const RECENT_MAX = 6;
export function recentFinds(): Row[] {
  try {
    const v = JSON.parse(localStorage.getItem(RECENT_KEY) ?? "[]");
    return Array.isArray(v) ? v.filter((r) => typeof r?.url === "string" && typeof r?.title === "string").slice(0, RECENT_MAX) : [];
  } catch { return []; }
}
function rememberFind(r: Row) {
  const { icon: _icon, state: _state, ...plain } = r;   // a state would be out of date the next time
  try { localStorage.setItem(RECENT_KEY, JSON.stringify([plain, ...recentFinds().filter((x) => x.url !== r.url)].slice(0, RECENT_MAX))); } catch { /* private mode */ }
}

/** The pages whose name has every word; all of them while nothing is typed. */
export function matchPlaces(places: Place[], query: string): Place[] {
  const words = query.toLowerCase().split(/\s+/).filter(Boolean);
  return places.filter((p) => words.every((w) => `${p.label} ${p.words ?? ""} ${p.url}`.toLowerCase().includes(w)));
}

/** Ctrl+K opens it from anywhere, except inside a terminal, where the shell uses Ctrl+K itself. */
export function useFindKey(open: () => void) {
  const latest = useRef(open);
  latest.current = open;
  useEffect(() => {
    const on = (e: globalThis.KeyboardEvent) => {
      if (!(e.ctrlKey || e.metaKey) || e.altKey || e.shiftKey || e.key.toLowerCase() !== "k") return;
      if ((e.target as HTMLElement | null)?.closest?.(".xterm")) return;
      e.preventDefault();
      latest.current();
    };
    window.addEventListener("keydown", on);
    return () => window.removeEventListener("keydown", on);
  }, []);
}

/** ADR-226: one box that finds a task, a conversation (by what was said in it, too), a project, a page… and opens
 * it with Enter. */
export function QuickFind({ open, onClose, places, icon }: { open: boolean; onClose: () => void; places: Place[]; icon?: ReactNode }) {
  return (
    <Modal open={open} onCancel={onClose} footer={null} closable={false} destroyOnHidden width={640} className="aiops-find" style={{ top: 72 }}
           styles={{ content: { padding: 0 }, body: { padding: 0 } }}>
      {open && <Finder onClose={onClose} places={places} icon={icon} />}
    </Modal>
  );
}

function Finder({ onClose, places, icon }: { onClose: () => void; places: Place[]; icon?: ReactNode }) {
  const { t } = useI18n();
  const navigate = useNavigate();
  const [text, setText] = useState("");
  const [at, setAt] = useState(0);
  const q = text.trim();
  const asked = useDebounced(q, 180);
  const { data, isFetching, isError } = useQuery({
    queryKey: ["find", asked], enabled: asked.length > 0, staleTime: 10_000, placeholderData: (old) => old,
    queryFn: () => api<Hit[]>(`/search?q=${encodeURIComponent(asked)}`),
  });
  const input = useRef<HTMLInputElement>(null);
  useEffect(() => { const id = setTimeout(() => input.current?.focus(), 30); return () => clearTimeout(id); }, []);   // after the dialog's own focus
  const [recent] = useState(recentFinds);

  const groups = useMemo(() => {
    const pages: Row[] = matchPlaces(places, q).map((p) => ({ key: `page${p.url}`, kind: "page", title: p.label, detail: "", url: p.url, icon: p.icon }));
    if (!q) return [{ kind: "recent", rows: recent.map((r) => ({ ...r, key: `recent${r.url}` })) }, { kind: "page", rows: pages }].filter((g) => g.rows.length);
    const hits: Row[] = (Array.isArray(data) ? data : []).map((h) => ({ ...h, key: `${h.kind}${h.id}` }));
    const order = ["task", "chat", "brainstorm", "project", "video", "machine"];
    const found = order.map((kind) => ({ kind, rows: hits.filter((h) => h.kind === kind) }));
    return [{ kind: "page", rows: pages.slice(0, 4) }, ...found].filter((g) => g.rows.length);
  }, [q, data, places, recent]);
  const rows = groups.flatMap((g) => g.rows);
  const now = rows.length ? Math.min(at, rows.length - 1) : -1;
  const go = (r: Row) => { rememberFind(r); onClose(); navigate(r.url); };
  const list = useRef<HTMLDivElement>(null);
  useEffect(() => { list.current?.querySelector('[aria-selected="true"]')?.scrollIntoView?.({ block: "nearest" }); }, [now]);
  const waiting = q !== "" && (asked !== q || isFetching);
  const [eager, setEager] = useState(false);   // Enter pressed before the answer was there: open the first hit then
  useEffect(() => {
    if (!eager || waiting) return;
    setEager(false);
    if (rows[0]) go(rows[0]);
  }, [eager, waiting]);   // eslint-disable-line react-hooks/exhaustive-deps
  const onKey = (e: KeyboardEvent) => {
    if (e.nativeEvent.isComposing) return;
    if (e.key === "ArrowDown" || e.key === "ArrowUp") {
      e.preventDefault();
      if (rows.length) setAt((now + (e.key === "ArrowDown" ? 1 : -1) + rows.length) % rows.length);
    } else if (e.key === "Enter") {
      e.preventDefault();
      if (waiting && at === 0) setEager(true); else if (now >= 0) go(rows[now]);
    }
  };
  let i = -1;
  return (
    <div onKeyDown={onKey} data-testid="find">
      <div className="aiops-find-box">{icon}
        <input ref={input} value={text} onChange={(e) => { setText(e.target.value); setAt(0); setEager(false); }} placeholder={t("find.placeholder")}
               role="combobox" aria-expanded="true" aria-controls="aiops-find-list" aria-activedescendant={now >= 0 ? `find-${now}` : undefined} data-testid="find-input" />
        <button type="button" onClick={onClose} aria-label={t("find.close")}><span className="pc">Esc</span><span className="ph">✕</span></button></div>
      <div className="aiops-find-list" id="aiops-find-list" role="listbox" ref={list}>
        {groups.map((g) => (
          <div key={g.kind} role="group" aria-label={t(`find.${g.kind}` as Parameters<T>[0])}>
            <div className="aiops-find-g">{t(`find.${g.kind}` as Parameters<T>[0])}</div>
            {g.rows.map((r) => {
              i += 1;
              const n = i;
              return (
                <div key={r.key} id={`find-${n}`} role="option" aria-selected={n === now} className="aiops-find-row" data-testid={`find-${r.kind}-${r.url}`}
                     onMouseMove={() => { if (n !== now) setAt(n); }} onClick={() => go(r)}>
                  {r.icon}<span className="aiops-find-t">{r.title}</span>
                  {r.detail && <span className="aiops-find-d">{r.detail}</span>}
                  {r.state && <span className="aiops-find-s" title={r.state}>{stateLabel(t, r.state)}</span>}
                </div>);
            })}
          </div>))}
        {q && !rows.length && <div className="aiops-find-none" data-testid="find-none">{waiting ? t("find.looking") : isError ? t("find.failed") : t("find.nothing").replace("{q}", q)}</div>}
      </div>
      <div className="aiops-find-foot">{t("find.keys")}</div>
    </div>
  );
}
