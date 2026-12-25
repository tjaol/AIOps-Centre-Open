import { useQuery } from "@tanstack/react-query";
import { useEffect, useState } from "react";
import { Link } from "react-router-dom";
import { post } from "../api/client";
import { MarkdownView } from "./Deliverables";
import { useI18n } from "../locales/i18n";
import "./videoLinks.css";

/** ADR-209: video links the agents understand. A video the platform read once (details, subtitles or a transcript,
 * an agent's summary) is reused wherever the link appears. */
export interface Video {
  id: number; url: string; site: string; site_name: string; title: string; uploader: string; duration_seconds: number;
  status: "pending" | "running" | "ready" | "failed" | string; stage: string; source: string; source_name: string;
  language: string; gist: string; summary: string; error: string; note: string; thumbnail: string;
  transcript_chars: number; created_at: string; updated_at: string; finished_at: string | null;
  usage?: { input_tokens?: number; output_tokens?: number };
  frames?: { file: string; t: number }[]; frames_error?: string;
  vision?: { machine: string; model: string; overview: string; items: { t: number; text: string }[]; seconds: number } | null;
  vision_error?: string;
  gen_prompt?: string;
  /** ADR-236: "quick" while only the first summary (from the words) is there; seconds from the start per step */
  summary_level?: string; times?: Record<string, number>;
}
export interface VideoDetail extends Video { transcript: string; description: string; chapters: { start: number; title: string }[] }
export interface VideoLink { url: string; site: string; site_name: string; video: Video | null }

type T = ReturnType<typeof useI18n>["t"];
export const busyVideo = (v: Video | null | undefined) => !!v && ["pending", "running", "vision", "summarize"].includes(v.status);
export const hms = (s: number) => {
  const n = Math.max(0, Math.floor(s || 0));
  const h = Math.floor(n / 3600), m = Math.floor((n % 3600) / 60), sec = n % 60;
  return h ? `${h}:${String(m).padStart(2, "0")}:${String(sec).padStart(2, "0")}` : `${m}:${String(sec).padStart(2, "0")}`;
};

/** ADR-236: a first summary from the words is shown while the picture is still being looked at. */
export const quickOnly = (v: Video | null | undefined) => !!v && busyVideo(v) && v.summary_level === "quick" && !!v.summary;

const TIME_STEPS = ["words", "quick", "frames", "vision", "ready"] as const;
const dur = (s: number) => (s < 60 ? `${s} 秒` : `${Math.floor(s / 60)} 分${s % 60 ? ` ${s % 60} 秒` : ""}`);

/** "字幕 8 秒 · 初版 40 秒 · …": when each step was done, from the start (where the time went). */
export function timesText(v: Video, t: T): string {
  const times = v.times ?? {};
  return TIME_STEPS.filter((k) => typeof times[k] === "number").map((k) => `${t(`vid.time.${k}`)} ${dur(times[k])}`).join(" · ");
}

export function videoState(v: Video, t: T): string {
  if (v.status === "saved") return t("vid.st.saved");
  if (v.status === "pending") return t("vid.st.pending");
  if (v.status === "running" || v.status === "vision" || v.status === "summarize") return v.stage || t("vid.st.running");
  if (v.status === "failed") return t("vid.st.failed");
  const pic = v.frames?.length ? ` + ${t("vid.st.picture")}` : "";
  return v.source === "metadata" ? t("vid.st.metaOnly") + pic : `${t("vid.st.ready")} · ${v.source_name}${pic}`;
}

/** The "### 一段式提示词" part of a 生成提示词 (ADR-219), or "". */
export function onePara(prompt: string): string {
  const m = prompt.match(/^###\s*一段式提示词[^\n]*\n([\s\S]*?)(?=^###?\s|(?![\s\S]))/m);
  return m ? m[1].trim() : "";
}

/** The English line ("EN: ...") of the 一段式提示词, or "". */
export function englishPara(prompt: string): string {
  const m = onePara(prompt).match(/^EN[:：]\s*([\s\S]+)$/m);
  return m ? m[1].trim() : "";
}

const shortUrl = (u: string) => u.replace(/^https?:\/\/(www\.)?/, "").slice(0, 48);

/** One video as a compact chip; click shows what the platform understood. */
export function VideoChip({ link, draft }: { link: VideoLink; draft?: boolean }) {
  const { t } = useI18n();
  const [open, setOpen] = useState(false);
  const v = link.video;
  const state = v ? videoState(v, t) : draft ? t("vid.willRead") : t("vid.st.pending");
  const cls = !v || v.status === "saved" ? "new" : v.status === "failed" ? "bad" : v.status === "ready" ? (v.source === "metadata" ? "meta" : "ok") : "busy";
  return (
    <div className={`vid-chip-wrap ${open ? "open" : ""}`}>
      <button type="button" className={`vid-chip ${cls}`} onClick={() => setOpen(!open)} aria-expanded={open}
              data-testid="vid-chip" title={link.url}>
        <span className="vid-ico" aria-hidden>▶</span>
        <span className="vid-site">{link.site_name}</span>
        <span className="vid-title">{v?.title || shortUrl(link.url)}</span>
        <span className="vid-state">{busyVideo(v) ? <i className="vid-spin" /> : null}{state}</span>
      </button>
      {open && (
        <div className="vid-pop" data-testid="vid-pop">
          {v?.gist && !v.summary ? <div className="vid-gist">{v.gist}</div> : null}
          {v?.status === "failed" ? <div className="vid-err">{v.error}</div> : null}
          {v?.note && v.source === "metadata" ? <div className="vid-dim">{v.note}</div> : null}
          {quickOnly(v) ? <div className="vid-dim" data-testid="vid-quick">{t("vid.quick")}</div> : null}
          {v?.summary ? <div className="vid-sum"><MarkdownView text={v.summary} /></div>
            : !v ? <div className="vid-dim">{t("vid.willReadLong")}</div>
            : busyVideo(v) ? <div className="vid-dim">{t("vid.reading")}</div> : null}
          <div className="vid-links">
            <a href={link.url} target="_blank" rel="noreferrer">{t("vid.open")}</a>
            {v ? <Link to={`/videos?id=${v.id}`}>{t("vid.more")}</Link> : null}
          </div>
        </div>
      )}
    </div>
  );
}

/** The video links in a text (the owner's message, a task, or what is being typed) and what the agents will read.
 * Nothing is shown when the text has no video link. */
export function VideoLinks({ text, draft }: { text: string; draft?: boolean }) {
  const [q, setQ] = useState(text);
  useEffect(() => { const h = setTimeout(() => setQ(text), draft ? 600 : 0); return () => clearTimeout(h); }, [text, draft]);
  const has = /https?:\/\//i.test(q);
  const { data } = useQuery({
    queryKey: ["video-lookup", q], enabled: has, staleTime: 3000,
    queryFn: () => post<VideoLink[]>("/videos/lookup", { text: q }).catch(() => [] as VideoLink[]),
    refetchInterval: (query) => {
      const links = query.state.data;
      return Array.isArray(links) && links.some((l) => busyVideo(l.video) || (!draft && !l.video)) ? 4000 : false;
    },
  });
  const links = Array.isArray(data) ? data : [];
  if (!has || links.length === 0) return null;
  return <div className="vid-links-row" data-testid="vid-links">{links.map((l) => <VideoChip key={l.url} link={l} draft={draft} />)}</div>;
}

/** What a waiting answer is doing: reading the video first (ADR-209). */
export function videoWait(data: Record<string, unknown> | undefined): string {
  return data?.video_waiting ? String(data.video_stage || "") : "";
}
