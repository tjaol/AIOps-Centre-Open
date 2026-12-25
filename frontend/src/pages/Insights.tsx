import { dayTime } from "../features/time";
import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Alert, App, Button, Card, Col, Empty, Input, List, Popconfirm, Row, Segmented, Select, Space, Switch, Table, Tag, Tooltip, Typography } from "antd";
import { Link } from "react-router-dom";
import { api, del, patch, post } from "../api/client";
import type { Lesson, LearningOverview, LessonDocs, Project } from "../api/types";
import { MarkdownView } from "../components/Deliverables";
import { AgentTag, labeled } from "../components/common";
import { catLabel, RetroView } from "../components/RetroView";
import { SelfRepair } from "../components/SelfRepair";
import { PhoneFold } from "../components/PhoneFold";
import { useI18n } from "../locales/i18n";

type T = ReturnType<typeof useI18n>["t"];
const pct = (v: number | null | undefined) => (v === null || v === undefined ? "—" : `${Math.round(v * 100)}%`);
const fill = (s: string, vars: Record<string, string | number>) => Object.entries(vars).reduce((x, [k, v]) => x.replace(`{${k}}`, String(v)), s);
function Kpi({ label, value, hint }: { label: string; value: string; hint?: string }) {
  return (
    <Card size="small" className="ins-kpi">
      <Typography.Text type="secondary" style={{ fontSize: 12 }}>{label}</Typography.Text>
      <div style={{ fontSize: 26, fontWeight: 700, lineHeight: 1.3 }}>{value}</div>
      {hint && <Typography.Text type="secondary" style={{ fontSize: 12 }}>{hint}</Typography.Text>}
    </Card>
  );
}

function Trend({ data, t }: { data: LearningOverview["trend"]; t: T }) {
  return (
    <Card size="small" title={t("ins.trend")} extra={<Typography.Text type="secondary" style={{ fontSize: 12 }}>{t("ins.trendHint")}</Typography.Text>}>
      <div style={{ display: "flex", alignItems: "flex-end", gap: 6, height: 110 }} data-testid="ins-trend">
        {data.map((p) => (
          <Tooltip key={p.start} title={`${p.start} · ${p.tasks} · ${pct(p.first_pass_rate)} · ${p.avg_score ?? "—"}`}>
            <div style={{ flex: 1, display: "flex", flexDirection: "column", alignItems: "center", gap: 2 }}>
              <span style={{ fontSize: 11, opacity: 0.8 }}>{p.avg_score ?? ""}</span>
              <div style={{ width: "100%", height: 70, display: "flex", alignItems: "flex-end", background: "rgba(86,196,255,0.06)", borderRadius: 3 }}>
                <div style={{ width: "100%", height: `${Math.max(p.tasks ? 4 : 0, (p.first_pass_rate ?? 0) * 100)}%`, background: "#1fb6d9", borderRadius: 3 }} />
              </div>
              <span style={{ fontSize: 10, opacity: 0.6 }}>{p.start.slice(5)}</span>
            </div>
          </Tooltip>
        ))}
      </div>
    </Card>
  );
}

function Lessons({ t, projects }: { t: T; projects: Project[] }) {
  const { message } = App.useApp();
  const qc = useQueryClient();
  const [text, setText] = useState("");
  const [proj, setProj] = useState<number | null>(null);
  const q = useQuery({ queryKey: ["lessons"], queryFn: () => api<Lesson[]>("/learning/lessons") });
  const done = () => qc.invalidateQueries({ queryKey: ["lessons"] });
  const add = useMutation({ mutationFn: () => post("/learning/lessons", { text, project_id: proj }),
    onSuccess: () => { setText(""); done(); }, onError: (e: Error) => message.error(e.message) });
  const set = useMutation({ mutationFn: (x: { id: number; status: string }) => patch(`/learning/lessons/${x.id}`, { status: x.status }),
    onSuccess: done, onError: (e: Error) => message.error(e.message) });
  const remove = useMutation({ mutationFn: (id: number) => del(`/learning/lessons/${id}`), onSuccess: done });
  const pname = (id: number | null) => (id === null ? t("ins.allProjects") : projects.find((p) => p.id === id)?.name ?? `#${id}`);
  return (
    <>
      <Space.Compact style={{ width: "100%", marginBottom: 12 }}>
        <Select style={{ width: 160 }} value={proj ?? 0} onChange={(v) => setProj(v || null)}
                options={[{ value: 0, label: t("ins.allProjects") }, ...projects.map((p) => ({ value: p.id, label: p.name }))]} />
        <Input data-testid="lesson-input" value={text} maxLength={600} placeholder={t("ins.addPlaceholder")}
               onChange={(e) => setText(e.target.value)} onPressEnter={() => text.trim().length >= 4 && add.mutate()} />
        <Button data-testid="lesson-add" disabled={text.trim().length < 4} loading={add.isPending} onClick={() => add.mutate()}>{t("ins.addLesson")}</Button>
      </Space.Compact>
      <List size="small" dataSource={q.data ?? []} locale={{ emptyText: t("empty") }} data-testid="lesson-list"
        renderItem={(x) => (
          <List.Item style={{ opacity: x.status === "off" ? 0.5 : 1 }} actions={[
            <Switch key="s" size="small" checked={x.status === "active"} onChange={(on) => set.mutate({ id: x.id, status: on ? "active" : "off" })} />,
            <Popconfirm key="d" title={t("ins.deleteConfirm")} onConfirm={() => remove.mutate(x.id)}><Button size="small" type="text" danger>{t("ins.delete")}</Button></Popconfirm>]}>
            <div style={{ minWidth: 0 }}>
              {x.title && <div style={{ fontWeight: 600 }}>{x.title}</div>}
              <div>{x.text}</div>
              {x.check_hint && <Typography.Text type="secondary" style={{ fontSize: 12 }}>{t("ins.check")}{x.check_hint}</Typography.Text>}
              <Space size={4} wrap style={{ fontSize: 12 }}>
                <Tag>{t(`ins.origin.${x.origin}` as Parameters<T>[0])}</Tag>
                <Tag>{pname(x.project_id)}</Tag>
                {x.category && <Tag>{catLabel(t, x.category)}</Tag>}
                <Typography.Text type="secondary">{t("ins.hits")} {x.hits} · {t("ins.applied")} {x.applied} · {t("ins.effect")} {pct(x.effectiveness)}</Typography.Text>
                {x.source_task_ids.slice(-3).map((id) => <Link key={id} to={`/tasks/${id}`}>#{id}</Link>)}
              </Space>
            </div>
          </List.Item>
        )} />
    </>
  );
}

// ADR-166: the mistakes made so far, distilled into Markdown documents every agent run reads first.
function Docs({ t, projects }: { t: T; projects: Project[] }) {
  const { message } = App.useApp();
  const qc = useQueryClient();
  const [proj, setProj] = useState<number>(0);
  const [file, setFile] = useState("README.md");
  const [showInc, setShowInc] = useState(false);
  const key = ["lesson-docs", proj];
  const q = useQuery({ queryKey: key, queryFn: () => api<LessonDocs>(`/learning/docs${proj ? `?project_id=${proj}` : ""}`),
                       refetchInterval: (x) => (x.state.data?.running || x.state.data?.requested ? 10_000 : 60_000) });
  const run = useMutation({ mutationFn: () => post<LessonDocs>(`/learning/distill${proj ? `?project_id=${proj}` : ""}`, {}),
    onSuccess: (d) => { qc.setQueryData(key, d); qc.invalidateQueries({ queryKey: ["lessons"] }); message.success(t("ins.distillStarted")); },
    onError: (e: Error) => message.error(e.message) });
  const d = q.data;
  const cur = d?.files.find((f) => f.name === file) ?? d?.files[0];
  const when = (v: string | null) => (v ? dayTime(v) : t("ins.never"));
  const download = () => {
    if (!cur) return;
    const url = URL.createObjectURL(new Blob([cur.content], { type: "text/markdown;charset=utf-8" }));
    const a = document.createElement("a");
    a.href = url; a.download = cur.name; a.click(); URL.revokeObjectURL(url);
  };
  const errs = d?.last_result?.errors ?? [];
  return (
    <Card size="small" title={t("ins.docs")} data-testid="lesson-docs"
          extra={<Space size={6} wrap>
            <Select size="small" style={{ width: 150 }} value={proj} onChange={(v) => { setProj(v); setFile("README.md"); }}
                    options={[{ value: 0, label: t("ins.allProjects") }, ...projects.map((p) => ({ value: p.id, label: p.name }))]} />
            <Button size="small" type="primary" loading={run.isPending || d?.running} onClick={() => run.mutate()} data-testid="distill-now">{t("ins.distillNow")}</Button>
          </Space>}>
      <Typography.Paragraph type="secondary" style={{ fontSize: 12, marginBottom: 8 }}>
        {fill(t("ins.docsHint"), { dir: d?.dir_in_run ?? "aiops-lessons", local: d?.local_dir ?? "经验文档" })}
        {" "}{fill(t("ins.docsState"), { last: when(d?.last_run ?? null), ai: when(d?.last_ai_run ?? null) })}
        {d?.last_result && d.last_ai_run && <> · {fill(t("ins.docsMerged"), { n: d.last_result.merged ?? 0 })}</>}
        {d?.running && <> · <Tag color="processing">{t("ins.distilling")}</Tag></>}
      </Typography.Paragraph>
      {errs.length > 0 && <Alert type="warning" showIcon style={{ marginBottom: 8 }} message={`${t("ins.distillErr")}${errs.join("；")}`} />}
      {d && d.files.length === 0 ? <Empty description={t("ins.docsEmpty")} /> : (
        <>
          <Space size={6} wrap style={{ marginBottom: 8 }}>
            <Segmented size="small" value={cur?.name} onChange={(v) => setFile(String(v))}
                       options={(d?.files ?? []).map((f) => ({ value: f.name, label: f.name.replace(/\.md$/, "") }))} />
            <Button size="small" onClick={download} disabled={!cur}>{t("ins.download")}</Button>
          </Space>
          <div className="lesson-doc" style={{ maxHeight: 520, overflow: "auto" }}>{cur && <MarkdownView text={cur.content} />}</div>
        </>
      )}
      {d && d.incidents.length > 0 && (
        <div style={{ marginTop: 8 }}>
          <Button size="small" type="link" style={{ padding: 0 }} onClick={() => setShowInc(!showInc)} data-testid="incidents-toggle">
            {fill(t("ins.incidents"), { n: d.incidents.length })}
          </Button>
          {showInc && (
            <List size="small" dataSource={d.incidents} renderItem={(i) => (
              <List.Item style={{ padding: "4px 0" }}>
                <Space size={4} wrap style={{ fontSize: 12 }}>
                  <Tag>{i.kind}</Tag><span>×{i.count}</span><span style={{ minWidth: 0 }}>{i.summary}</span>
                  {i.task_ids.slice(-3).map((id) => <Link key={id} to={`/tasks/${id}`}>#{id}</Link>)}
                  {i.lesson_id === null && <Typography.Text type="secondary">{t("ins.incidentWatch")}</Typography.Text>}
                </Space>
              </List.Item>)} />
          )}
        </div>
      )}
    </Card>
  );
}

function Switches({ t }: { t: T }) {
  const qc = useQueryClient();
  const { message } = App.useApp();
  type Ed = { editable: Record<string, { value: unknown }> };
  const q = useQuery({ queryKey: ["settings"], queryFn: () => api<Ed>("/settings") });
  const save = useMutation({ mutationFn: (c: Record<string, boolean | string>) => patch("/settings", c),
    onSuccess: () => qc.invalidateQueries({ queryKey: ["settings"] }), onError: (e: Error) => message.error(e.message) });
  const ed = q.data?.editable ?? {};
  const env = String(ed.default_target_env?.value ?? "");
  const [draft, setDraft] = useState<string | null>(null);
  const saveEnv = () => { if (draft !== null && draft.trim() && draft.trim() !== env) save.mutate({ default_target_env: draft.trim() }); setDraft(null); };
  return (
    <Space direction="vertical" size={8} style={{ width: "100%" }}>
      <Space wrap size={16} data-testid="ins-switches">
        {([["learning_enabled", "ins.learningOn"], ["ai_reflection", "ins.reflectOn"], ["distill_ai", "ins.distillOn"], ["dispatch_by_results", "ins.dispatchOn"],
           ["delivery_gate", "ins.deliveryOn"], ["proof_ci", "ins.proofOn"], ["proof_gate_merge", "ins.proofGate"], ["self_repair", "ins.selfRepair"]] as const).map(([k, label]) => (
          <Space key={k} size={6}><Switch size="small" checked={Boolean(ed[k]?.value ?? true)} disabled={!q.data}
            onChange={(v) => save.mutate({ [k]: v })} data-testid={`switch-${k}`} /><span>{t(label)}</span></Space>))}
      </Space>
      {/* ADR-153: where the owner runs what the agents build; every prompt is written for it. */}
      {Boolean(ed.delivery_gate?.value) && (
        <Space.Compact style={{ width: "100%" }}>
          <Tooltip title={t("ins.targetEnvHint")}><Button disabled>{t("ins.targetEnv")}</Button></Tooltip>
          <Input data-testid="target-env" value={draft ?? env} maxLength={1000} disabled={!q.data}
                 onChange={(e) => setDraft(e.target.value)} onBlur={saveEnv} onPressEnter={saveEnv} />
        </Space.Compact>
      )}
    </Space>
  );
}

export default function Insights() {
  const { t } = useI18n();
  const [days, setDays] = useState(30);
  const q = useQuery({ queryKey: ["learning", days], queryFn: () => api<LearningOverview>(`/learning/overview?days=${days}`), refetchInterval: 60_000 });
  const projects = useQuery({ queryKey: ["projects"], queryFn: () => api<Project[]>("/projects") });
  if (q.error) return <Alert type="error" message={(q.error as Error).message} />;
  const d = q.data;
  const s = d?.summary;
  return (
    <Space direction="vertical" style={{ width: "100%" }} size="middle" data-testid="insights">
      <Space wrap style={{ justifyContent: "space-between", width: "100%" }}>
        <div>
          <Typography.Title level={4} className="aiops-ptitle" style={{ margin: 0 }}>{t("ins.title")}</Typography.Title>
          <Typography.Text type="secondary">{t("ins.sub")}</Typography.Text>
        </div>
        <Segmented value={days} onChange={(v) => setDays(Number(v))}
                   options={[7, 30, 90].map((n) => ({ value: n, label: fill(t("ins.daysN"), { n }) }))} />
      </Space>
      {d && d.simulated_tasks > 0 && <Alert type="warning" showIcon message={fill(t("ins.simulated"), { n: d.simulated_tasks })} />}
      {s && (
        <Row gutter={[12, 12]}>
          <Col xs={12} md={6} xl={3}><Kpi label={t("ins.tasks")} value={String(s.tasks)} /></Col>
          <Col xs={12} md={6} xl={3}><Kpi label={t("ins.completion")} value={pct(s.completion_rate)} /></Col>
          <Col xs={12} md={6} xl={3}><Kpi label={t("ins.firstPass")} value={pct(s.first_pass_rate)} /></Col>
          <Col xs={12} md={6} xl={3}><Kpi label={t("ins.avgScore")} value={s.avg_score === null ? "—" : String(s.avg_score)} /></Col>
          <Col xs={12} md={6} xl={3}><Kpi label={t("ins.avgRounds")} value={s.avg_rounds === null ? "—" : String(s.avg_rounds)} /></Col>
          <Col xs={12} md={6} xl={3}><Kpi label={t("ins.arbitration")} value={pct(s.arbitration_rate)} /></Col>
          <Col xs={12} md={6} xl={3}><Kpi label={t("ins.avgMinutes")} value={s.avg_minutes === null ? "—" : `${s.avg_minutes} ${t("ins.minutes")}`} /></Col>
          <Col xs={12} md={6} xl={3}><Kpi label={t("ins.cost")} value={`$${s.cost_usd.toFixed(2)}`} hint={`${s.tokens.toLocaleString("en-US")} tokens`} /></Col>
        </Row>
      )}
      {d && (
        <Row gutter={[12, 12]}>
          <Col xs={24} xl={14}><Trend data={d.trend} t={t} /></Col>
          <Col xs={24} xl={10}>
            <Card size="small" title={t("ins.recs")} style={{ height: "100%" }} data-testid="ins-recs">
              {d.recommendations.length === 0 ? <Typography.Text type="secondary">{t("ins.noRecs")}</Typography.Text>
                : d.recommendations.map((r) => <div key={r.category}>{fill(t("ins.recLine"), { cat: catLabel(t, r.category), agent: r.agent_id, rate: pct(r.first_pass_rate), n: r.tasks })}</div>)}
              <div style={{ marginTop: 12 }}><Switches t={t} /></div>
            </Card>
          </Col>
        </Row>
      )}
      {d && (
        <PhoneFold id="ins-agents" label={t("ins.agents")}><Card size="small" title={t("ins.agents")}>
          <Table size="small" rowKey="agent_id" pagination={false} dataSource={d.agents} className="rt" data-testid="ins-agents" columns={labeled<LearningOverview["agents"][number]>([
            { title: t("ins.agent"), dataIndex: "agent_id", render: (a: string) => <AgentTag id={a} /> },
            { title: `${t("ins.asDev")} · ${t("ins.tasks")}`, render: (_, a) => a.as_developer.tasks },
            { title: t("ins.firstPass"), render: (_, a) => pct(a.as_developer.first_pass_rate) },
            { title: t("ins.avgScore"), render: (_, a) => a.as_developer.avg_score ?? "—" },
            { title: t("ins.avgRounds"), render: (_, a) => a.as_developer.avg_rounds ?? "—" },
            { title: t("ins.followUps"), dataIndex: "follow_ups" },
            { title: t("ins.byCat"), render: (_, a) => <Space size={2} wrap>{Object.entries(a.by_category).map(([c, v]) =>
                <Tag key={c}>{catLabel(t, c)} {pct(v.first_pass_rate)} · {v.tasks}</Tag>)}</Space> },
            { title: <Tooltip title={t("ins.missHint")}>{`${t("ins.asRev")} · ${t("ins.missRate")}`}</Tooltip> as unknown as string,
              render: (_, a) => a.as_reviewer.reviews ? `${pct(a.as_reviewer.miss_rate)} / ${a.as_reviewer.reviews}` : "—" },
            { title: t("ins.cost"), render: (_, a) => `$${a.as_developer.cost_usd.toFixed(2)}` },
          ])} />
          {d.models.length > 0 && (
            <Table size="small" rowKey="model" pagination={false} dataSource={d.models} className="rt" style={{ marginTop: 12 }} columns={labeled<LearningOverview["models"][number]>([
              { title: t("ins.model"), dataIndex: "model" },
              { title: t("ins.tasks"), dataIndex: "tasks" },
              { title: t("ins.completion"), render: (_, m) => pct(m.completion_rate) },
              { title: t("ins.firstPass"), render: (_, m) => pct(m.first_pass_rate) },
              { title: t("ins.avgScore"), render: (_, m) => m.avg_score ?? "—" },
              { title: t("ins.avgMinutes"), render: (_, m) => m.avg_minutes ?? "—" },
              { title: t("ins.cost"), render: (_, m) => `$${m.cost_usd.toFixed(2)}` },
            ])} />)}
        </Card></PhoneFold>
      )}
      <PhoneFold id="ins-self" label={t("sr.title")}><SelfRepair /></PhoneFold>
      <PhoneFold id="ins-docs" label={t("ins.docs")}><Docs t={t} projects={projects.data ?? []} /></PhoneFold>
      <Row gutter={[12, 12]}>
        <Col xs={24} xl={12}>
          <PhoneFold id="ins-lessons" label={t("ins.lessons")}><Card size="small" title={t("ins.lessons")} extra={d && <Typography.Text type="secondary" style={{ fontSize: 12 }}>{fill(t("ins.lessonsStat"), d.lessons)}</Typography.Text>}>
            <Typography.Paragraph type="secondary" style={{ fontSize: 12 }}>{t("ins.lessonsHint")}</Typography.Paragraph>
            <Lessons t={t} projects={projects.data ?? []} />
          </Card></PhoneFold>
        </Col>
        <Col xs={24} xl={12}>
          <PhoneFold id="ins-recent" label={t("ins.recent")} open><Card size="small" title={t("ins.recent")}>
            {d && d.recent.length === 0 && <Empty description={t("ins.empty")} />}
            <Space direction="vertical" style={{ width: "100%" }} size={14}>
              {(d?.recent ?? []).map((r) => <RetroView key={r.task_id} retro={r} showTitle />)}
            </Space>
          </Card></PhoneFold>
        </Col>
      </Row>
    </Space>
  );
}
