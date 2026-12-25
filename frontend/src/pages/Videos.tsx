import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { App, Button, Collapse, Form, Input, InputNumber, Modal, Popconfirm, Select, Switch, Tag } from "antd";
import { useEffect, useState } from "react";
import { useNavigate, useSearchParams } from "react-router-dom";
import { api, del, getToken, patch, post } from "../api/client";
import type { Project } from "../api/types";
import { MarkdownView } from "../components/Deliverables";
import { busyVideo, englishPara, hms, onePara, quickOnly, timesText, videoState, type Video, type VideoDetail } from "../components/VideoLinks";
import { useMe } from "../features/useRole";
import { useI18n } from "../locales/i18n";
import "../components/videoLinks.css";

/** 视频 (ADR-209): paste a video link; the platform reads it (subtitles, or a transcript of the audio) and an agent
 * says what it is about and what it wants to say. Then: discuss it, make a project of it, put it into a project's
 * material or the 点子池. The same link pasted anywhere else (头脑风暴, 指令与回答, a task) is read the same way. */
type T = ReturnType<typeof useI18n>["t"];
const fill = (s: string, vars: Record<string, string | number>) => s.replace(/\{(\w+)\}/g, (_, k: string) => String(vars[k] ?? ""));

interface VideoSettings {
  settings: { video_enabled: boolean; video_transcribe: boolean; video_whisper_model: string; video_max_minutes: number; video_proxy: string;
    video_frames: number; video_vision_machine: number; video_vision_model: string; video_vision_mac_model?: string;
    video_gen_prompt?: boolean; video_quick_summary?: boolean };
  cookies_set: boolean; cookie_domains: string[]; whisper_models: string[];
  vision_machines?: { id: number; name: string; gpu: string; kind?: string }[]; vision_auto?: string;
}

/** A keyframe, fetched with the token (an <img src> cannot send it). */
function Frame({ id, file, t, text }: { id: number; file: string; t: number; text: string }) {
  const [src, setSrc] = useState("");
  useEffect(() => {
    let url = "";
    let live = true;
    fetch(`/api/v1/videos/${id}/frames/${file}`, { headers: { Authorization: `Bearer ${getToken()}` } })
      .then((r) => (r.ok ? r.blob() : null))
      .then((b) => { if (b && live) { url = URL.createObjectURL(b); setSrc(url); } })
      .catch(() => undefined);
    return () => { live = false; if (url) URL.revokeObjectURL(url); };
  }, [id, file]);
  return (
    <figure className="vp-frame" title={text || undefined} data-testid="vp-frame">
      {src ? <img src={src} alt={hms(t)} /> : <div className="vp-frame-ph" />}
      <figcaption><b>{hms(t)}</b>{text ? ` ${text}` : ""}</figcaption>
    </figure>
  );
}

function Picture({ data, t }: { data: VideoDetail; t: T }) {
  const frames = data.frames ?? [];
  const seen = new Map((data.vision?.items ?? []).map((x) => [Math.round(x.t), x.text]));
  if (!frames.length) return data.frames_error ? <div className="vid-dim">{t("vid.noFrames")}：{data.frames_error}</div> : null;
  return (
    <div className="vp-picture" data-testid="vp-picture">
      <div className="vid-dim">
        {data.vision ? fill(t("vid.visionBy"), { n: frames.length, machine: data.vision.machine, model: data.vision.model.split("/").pop() ?? "", s: data.vision.seconds })
          : fill(t("vid.framesOnly"), { n: frames.length })}
        {data.vision_error ? <span className="vp-verr">　{t("vid.visionSkipped")}：{data.vision_error}</span> : null}
      </div>
      {data.vision?.overview ? <div className="vp-overview">{data.vision.overview}</div> : null}
      <div className="vp-frames">
        {frames.map((f) => <Frame key={f.file} id={data.id} file={f.file} t={f.t} text={seen.get(Math.round(f.t)) ?? ""} />)}
      </div>
    </div>
  );
}

/** Copy that also works on a plain-http LAN address, where navigator.clipboard is missing. */
function copyText(text: string): Promise<void> {
  if (window.isSecureContext && navigator.clipboard?.writeText) return navigator.clipboard.writeText(text);
  return new Promise((resolve, reject) => {
    const el = document.createElement("textarea");
    el.value = text;
    el.setAttribute("readonly", "");
    el.style.position = "fixed";
    el.style.opacity = "0";
    document.body.appendChild(el);
    el.select();
    const ok = document.execCommand?.("copy");
    document.body.removeChild(el);
    if (ok) resolve(); else reject(new Error("copy"));
  });
}

/** ADR-219: a structured prompt for making a video like this one, with copy buttons. */
function GenPrompt({ text, t, title }: { text: string; t: T; title: string }) {
  const { message } = App.useApp();
  const one = onePara(text);
  const en = englishPara(text);
  const download = () => {
    const url = URL.createObjectURL(new Blob([`# ${t("vid.gen.title")}：${title}\n\n${text}\n`], { type: "text/markdown;charset=utf-8" }));
    const a = document.createElement("a");
    a.href = url;
    a.download = `${t("vid.gen.title")}-${title.replace(/[\\/:*?"<>|\s]+/g, " ").trim().slice(0, 40) || "video"}.md`;
    a.click();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  };
  const copy = (s: string) => copyText(s).then(() => message.success(t("vid.gen.copied")), () => message.error(t("vid.gen.copyFailed")));
  return (
    <div className="vp-gen" data-testid="vp-gen">
      <div className="vp-gen-head">
        <b>{t("vid.gen.title")}</b>
        <Button size="small" onClick={() => void copy(text)} data-testid="vp-gen-copy">{t("vid.gen.copyAll")}</Button>
        {one ? <Button size="small" onClick={() => void copy(one)} data-testid="vp-gen-copy-one">{t("vid.gen.copyOne")}</Button> : null}
        {en ? <Button size="small" onClick={() => void copy(en)} data-testid="vp-gen-copy-en">{t("vid.gen.copyEn")}</Button> : null}
        <Button size="small" onClick={download} data-testid="vp-gen-download">{t("vid.gen.download")}</Button>
      </div>
      <div className="vid-dim">{t("vid.gen.hint")}</div>
      <MarkdownView text={text} />
    </div>
  );
}

function Detail({ id, t }: { id: number; t: T }) {
  const { data } = useQuery({ queryKey: ["video", id], queryFn: () => api<VideoDetail>(`/videos/${id}`),
    refetchInterval: (q) => (busyVideo(q.state.data) ? 5000 : false) });
  if (!data) return null;
  return (
    <div className="vp-body" data-testid="vp-detail">
      {quickOnly(data) ? <div className="vid-dim" data-testid="vp-quick">{t("vid.quick")}</div> : null}
      {data.summary ? <MarkdownView text={data.summary} /> : null}
      {timesText(data, t) ? <div className="vid-dim" data-testid="vp-times">{t("vid.time.title")}：{timesText(data, t)}</div> : null}
      {data.gen_prompt ? <GenPrompt text={data.gen_prompt} t={t} title={data.title || `video-${data.id}`} />
        : data.summary ? <div className="vid-dim" data-testid="vp-gen-missing">{t("vid.gen.missing")}</div> : null}
      <Picture data={data} t={t} />
      {data.chapters.length > 0 && <div className="vid-dim">{t("vid.chapters")}：{data.chapters.map((c) => `${hms(c.start)} ${c.title}`).join("；")}</div>}
      {data.transcript ? (
        <details><summary>{fill(t("vid.transcript"), { src: data.source_name, n: data.transcript.length })}</summary>
          <div className="vp-transcript">{data.transcript}</div></details>
      ) : data.description ? <details><summary>{t("vid.description")}</summary><div className="vp-transcript">{data.description}</div></details> : null}
    </div>
  );
}

function VideoCard({ v, selected, admin }: { v: Video; selected: boolean; admin: boolean }) {
  const { t } = useI18n();
  const { message } = App.useApp();
  const nav = useNavigate();
  const qc = useQueryClient();
  const [open, setOpen] = useState(selected);
  const [projOpen, setProjOpen] = useState(false);
  const [attachOpen, setAttachOpen] = useState(false);
  const [wish, setWish] = useState("");
  const [pid, setPid] = useState<number | null>(null);
  const projects = useQuery({ queryKey: ["projects"], enabled: attachOpen, queryFn: () => api<Project[]>("/projects") });
  const refresh = () => void qc.invalidateQueries({ queryKey: ["videos"] });
  const onError = (e: Error) => message.error(e.message, 6);
  const retry = useMutation({ mutationFn: () => post(`/videos/${v.id}/retry`), onSuccess: refresh, onError });
  const remove = useMutation({ mutationFn: () => del(`/videos/${v.id}`), onSuccess: refresh, onError });
  const rewrite = useMutation({ mutationFn: () => post(`/videos/${v.id}/rewrite`), onError,
    onSuccess: () => { message.success(t("vid.rewriteDone")); refresh(); void qc.invalidateQueries({ queryKey: ["video", v.id] }); } });
  const idea = useMutation({ mutationFn: () => post<{ idea_id: number }>(`/videos/${v.id}/to-idea`, {}), onError,
    onSuccess: (r) => message.success(fill(t("vid.ideaDone"), { id: r.idea_id })) });
  const toProject = useMutation({ mutationFn: () => post<{ project_id: number; goal_task_id: number | null }>(`/videos/${v.id}/to-project`, { wish }),
    onError, onSuccess: (r) => { setProjOpen(false); message.success(t("vid.projectDone")); nav(r.goal_task_id ? `/tasks/${r.goal_task_id}` : "/projects"); } });
  const attach = useMutation({ mutationFn: () => post<{ file: string }>(`/videos/${v.id}/attach`, { project_id: pid }), onError,
    onSuccess: (r) => { setAttachOpen(false); message.success(fill(t("vid.attachDone"), { file: r.file })); } });
  const done = v.status === "ready";
  const seeable = done || quickOnly(v);   // ADR-236: the first version can be read (and discussed) early
  const discuss = () => nav(`/brainstorm?topic=${encodeURIComponent(fill(t("vid.discussTopic"), { title: v.title || v.url }) + "\n" + v.url)}`);
  return (
    <div className={`vp-card ${selected ? "sel" : ""}`} data-testid="vp-card" id={`video-${v.id}`}>
      <div className="vp-head">
        {v.thumbnail ? <img className="vp-thumb" src={v.thumbnail} alt="" referrerPolicy="no-referrer" loading="lazy" /> : null}
        <div className="vp-main">
          <div className="vp-title">{v.title || v.url}</div>
          <div className="vp-meta">
            <span>{v.site_name}</span>{v.uploader ? <span>{v.uploader}</span> : null}
            {v.duration_seconds ? <span>{hms(v.duration_seconds)}</span> : null}
            <Tag className="vp-state" color={v.status === "failed" ? "error" : v.status === "saved" ? "default" : v.status === "ready" ? (v.source === "metadata" ? "warning" : "success") : "processing"}
                 data-testid="vp-state">{videoState(v, t)}</Tag>
            <a href={v.url} target="_blank" rel="noreferrer">{t("vid.open")}</a>
          </div>
          {v.gist ? <div className="vp-gist" data-testid="vp-gist">{v.gist}</div> : null}
          {v.status === "failed" ? <div className="vid-err" data-testid="vp-error">{v.error}</div> : null}
          {done && v.source === "metadata" && v.note ? <div className="vid-dim">{v.note}</div> : null}
        </div>
      </div>
      <div className="vp-actions">
        {seeable && <Button size="small" onClick={() => setOpen(!open)} data-testid="vp-toggle">{open ? t("vid.hide") : t("vid.show")}</Button>}
        {seeable && <Button size="small" type="primary" onClick={discuss} data-testid="vp-discuss">{t("vid.discuss")}</Button>}
        {done && admin && <Button size="small" onClick={() => setProjOpen(true)} data-testid="vp-project">{t("vid.toProject")}</Button>}
        {done && admin && <Button size="small" onClick={() => setAttachOpen(true)}>{t("vid.attach")}</Button>}
        {done && <Button size="small" onClick={() => idea.mutate()} loading={idea.isPending}>{t("vid.toIdea")}</Button>}
        {done && <Button size="small" onClick={() => rewrite.mutate()} loading={rewrite.isPending} data-testid="vp-rewrite">{t("vid.rewrite")}</Button>}
        {!busyVideo(v) && <Button size="small" type={v.status === "saved" ? "primary" : "default"} onClick={() => retry.mutate()} loading={retry.isPending} data-testid="vp-retry">{t(v.status === "saved" ? "vid.understand" : "vid.retry")}</Button>}
        <Popconfirm title={t("vid.deleteQ")} onConfirm={() => remove.mutate()}><Button size="small" danger type="text">{t("vid.delete")}</Button></Popconfirm>
      </div>
      {open && seeable ? <Detail id={v.id} t={t} /> : null}
      <Modal open={projOpen} title={t("vid.toProject")} onCancel={() => setProjOpen(false)} onOk={() => toProject.mutate()}
             okText={t("vid.toProjectGo")} confirmLoading={toProject.isPending} destroyOnClose>
        <p className="vid-dim">{t("vid.toProjectHint")}</p>
        <Input.TextArea value={wish} onChange={(e) => setWish(e.target.value)} autoSize={{ minRows: 3, maxRows: 8 }}
                        placeholder={t("vid.wishPh")} data-testid="vp-wish" />
      </Modal>
      <Modal open={attachOpen} title={t("vid.attach")} onCancel={() => setAttachOpen(false)} onOk={() => attach.mutate()}
             okButtonProps={{ disabled: pid === null }} confirmLoading={attach.isPending} destroyOnClose>
        <p className="vid-dim">{t("vid.attachHint")}</p>
        <Select style={{ width: "100%" }} value={pid ?? undefined} onChange={setPid} placeholder={t("vid.pickProject")}
                options={(projects.data ?? []).map((p) => ({ value: p.id, label: p.name }))} />
      </Modal>
    </div>
  );
}

function Settings() {
  const { t } = useI18n();
  const { message } = App.useApp();
  const qc = useQueryClient();
  const { data } = useQuery({ queryKey: ["video-settings"], queryFn: () => api<VideoSettings>("/videos/settings") });
  const [cookies, setCookies] = useState("");
  const [proxy, setProxy] = useState<string | null>(null);
  const onError = (e: Error) => message.error(e.message, 6);
  const save = useMutation({ mutationFn: (changes: Record<string, unknown>) => patch("/settings", changes), onError,
    onSuccess: () => { message.success(t("vid.saved")); void qc.invalidateQueries({ queryKey: ["video-settings"] }); } });
  const putCookies = useMutation({ mutationFn: () => api<VideoSettings>("/videos/cookies", { method: "PUT", json: { text: cookies } }), onError,
    onSuccess: (d) => { setCookies(""); qc.setQueryData(["video-settings"], d); message.success(t("vid.saved")); } });
  const delCookies = useMutation({ mutationFn: () => api<VideoSettings>("/videos/cookies", { method: "DELETE" }), onError,
    onSuccess: (d) => qc.setQueryData(["video-settings"], d) });
  if (!data) return null;
  const s = data.settings;
  return (
    <Form layout="vertical" size="small" data-testid="vp-settings">
      <Form.Item label={t("vid.set.enabled")} extra={t("vid.set.enabledHint")}>
        <Switch checked={s.video_enabled} onChange={(v) => save.mutate({ video_enabled: v })} data-testid="vp-enabled" />
      </Form.Item>
      <Form.Item label={t("vid.set.transcribe")} extra={t("vid.set.transcribeHint")}>
        <Switch checked={s.video_transcribe} onChange={(v) => save.mutate({ video_transcribe: v })} />
        <Select size="small" style={{ width: 150, marginLeft: 10 }} value={s.video_whisper_model}
                onChange={(v) => save.mutate({ video_whisper_model: v })} options={data.whisper_models.map((m) => ({ value: m, label: m }))} />
        <span className="vid-dim" style={{ marginLeft: 10 }}>{t("vid.set.max")}</span>
        <InputNumber size="small" min={1} max={600} style={{ width: 80, marginLeft: 6 }} defaultValue={s.video_max_minutes}
                     onBlur={(e) => { const n = Number(e.target.value); if (n && n !== s.video_max_minutes) save.mutate({ video_max_minutes: n }); }} />
      </Form.Item>
      <Form.Item label={t("vid.set.vision")} extra={fill(t("vid.set.visionHint"), { auto: data.vision_auto || t("vid.set.none") })}>
        <span className="vid-dim">{t("vid.set.frames")}</span>
        <InputNumber size="small" min={0} max={80} style={{ width: 70, marginLeft: 6 }} defaultValue={s.video_frames} data-testid="vp-frames"
                     onBlur={(e) => { const n = Number(e.target.value); if (Number.isFinite(n) && n !== s.video_frames) save.mutate({ video_frames: n }); }} />
        <Select size="small" style={{ width: 210, marginLeft: 10 }} value={s.video_vision_machine} data-testid="vp-vision-machine"
                onChange={(v) => save.mutate({ video_vision_machine: v })}
                options={[{ value: 0, label: fill(t("vid.set.auto"), { name: data.vision_auto || t("vid.set.none") }) },
                          { value: -1, label: t("vid.set.noVision") },
                          ...(data.vision_machines ?? []).map((m) => ({ value: m.id, label: `${m.name}（${m.kind === "mac" ? "Mac · Ollama" : "显卡 · vLLM"}）` }))]} />
        <div className="vp-models">
          <span className="vid-dim">{t("vid.set.macModel")}</span>
          <Input size="small" style={{ width: 230 }} defaultValue={s.video_vision_mac_model} data-testid="vp-mac-model"
                 onBlur={(e) => { const m = e.target.value.trim(); if (m && m !== s.video_vision_mac_model) save.mutate({ video_vision_mac_model: m }); }} />
          <span className="vid-dim">{t("vid.set.gpuModel")}</span>
          <Input size="small" style={{ width: 240 }} defaultValue={s.video_vision_model}
                 onBlur={(e) => { const m = e.target.value.trim(); if (m && m !== s.video_vision_model) save.mutate({ video_vision_model: m }); }} />
        </div>
      </Form.Item>
      <Form.Item label={t("vid.set.quick")} extra={t("vid.set.quickHint")}>
        <Switch checked={s.video_quick_summary ?? true} onChange={(v) => save.mutate({ video_quick_summary: v })} data-testid="vp-quick-summary" />
      </Form.Item>
      <Form.Item label={t("vid.set.genPrompt")} extra={t("vid.set.genPromptHint")}>
        <Switch checked={s.video_gen_prompt ?? true} onChange={(v) => save.mutate({ video_gen_prompt: v })} data-testid="vp-gen-prompt" />
      </Form.Item>
      <Form.Item label={t("vid.set.proxy")} extra={t("vid.set.proxyHint")}>
        <Input value={proxy ?? s.video_proxy} onChange={(e) => setProxy(e.target.value)} placeholder="http://host.docker.internal:7890"
               onPressEnter={() => save.mutate({ video_proxy: proxy ?? s.video_proxy })}
               onBlur={() => { if (proxy !== null && proxy !== s.video_proxy) save.mutate({ video_proxy: proxy }); }} data-testid="vp-proxy" />
      </Form.Item>
      <Form.Item label={t("vid.set.cookies")} extra={data.cookies_set ? fill(t("vid.set.cookiesSet"), { sites: data.cookie_domains.join("、") }) : t("vid.set.cookiesHint")}>
        <Input.TextArea value={cookies} onChange={(e) => setCookies(e.target.value)} autoSize={{ minRows: 2, maxRows: 6 }} placeholder={t("vid.set.cookiesPh")} />
        <div className="vp-actions">
          <Button size="small" disabled={!cookies.trim()} onClick={() => putCookies.mutate()} loading={putCookies.isPending}>{t("vid.set.cookiesSave")}</Button>
          {data.cookies_set && <Button size="small" danger onClick={() => delCookies.mutate()}>{t("vid.set.cookiesDelete")}</Button>}
        </div>
      </Form.Item>
    </Form>
  );
}

export default function Videos() {
  const { t } = useI18n();
  const { message } = App.useApp();
  const qc = useQueryClient();
  const me = useMe();
  const admin = (me?.role ?? "admin") === "admin";
  const [params, setParams] = useSearchParams();
  const selected = Number(params.get("id")) || null;
  const [url, setUrl] = useState("");
  const list = useQuery({ queryKey: ["videos"], queryFn: () => api<Video[]>("/videos"),
    refetchInterval: (q) => (Array.isArray(q.state.data) && q.state.data.some(busyVideo) ? 3000 : 20_000) });
  const add = useMutation({ mutationFn: () => post<Video>("/videos", { url }), onError: (e: Error) => message.error(e.message, 6),
    onSuccess: (v) => { setUrl(""); setParams({ id: String(v.id) }); void qc.invalidateQueries({ queryKey: ["videos"] }); } });
  useEffect(() => {
    const el = selected ? document.getElementById(`video-${selected}`) : null;
    if (el && typeof el.scrollIntoView === "function") el.scrollIntoView({ block: "nearest" });
  }, [selected, list.data]);
  const videos = Array.isArray(list.data) ? list.data : [];
  return (
    <div className="vp-wrap" data-testid="videos-page">
      <div className="vp-add">
        <Input value={url} onChange={(e) => setUrl(e.target.value)} placeholder={t("vid.addPh")} allowClear data-testid="vp-url"
               onPressEnter={() => { if (url.trim()) add.mutate(); }} />
        <Button type="primary" onClick={() => add.mutate()} disabled={!url.trim()} loading={add.isPending} data-testid="vp-add">{t("vid.add")}</Button>
      </div>
      <p className="vp-intro">{t("vid.intro")}</p>
      <div className="vp-list">
        {videos.length === 0 && list.isSuccess ? <div className="vid-dim">{t("vid.empty")}</div> : null}
        {videos.map((v) => <VideoCard key={v.id} v={v} selected={v.id === selected} admin={admin} />)}
      </div>
      {admin && <Collapse className="vp-settings" size="small" items={[{ key: "s", label: t("vid.settings"), children: <Settings /> }]} />}
    </div>
  );
}
