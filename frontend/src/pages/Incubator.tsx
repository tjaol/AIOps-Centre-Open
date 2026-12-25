import { useEffect, useState } from "react";
import { Link, useSearchParams } from "react-router-dom";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Alert, App, Button, Card, Collapse, Dropdown, Empty, Form, Input, InputNumber, Modal, Progress, Select, Space, Switch, Tabs, Tag, Tooltip, Typography } from "antd";
import { api, patch, post } from "../api/client";
import type { IdeaBrief, IncubatedProject, Ideas, Incubator as IncubatorData } from "../api/types";
import { useRole } from "../features/useRole";
import { useI18n } from "../locales/i18n";
import { MarkdownView } from "../components/Deliverables";
import { CostBoardView, GraduationPanel, MonthlyView, QuotaLine, RehearsalView, ReviveButton } from "../components/IncubatorOps";

// ADR-148: the order the stages are shown in, and their colours (stopped ones are grey).
export const STAGES = ["founded", "building", "trial", "evaluating", "iterating", "graduating", "graduated", "frozen", "archived"] as const;
const COLOR: Record<string, string> = {
  founded: "blue", building: "geekblue", trial: "cyan", evaluating: "purple", iterating: "orange",
  graduating: "gold", graduated: "green", frozen: "default", archived: "default",
};

function fmt(n: number) {
  return n >= 1_000_000 ? `${(n / 1_000_000).toFixed(n % 1_000_000 ? 1 : 0)}M` : n >= 1000 ? `${Math.round(n / 1000)}k` : String(n);
}

/** ADR-177: 启动项目 (which file to double-click on his computer) and 使用方法 (the project's own usage doc). */
function LaunchLinks({ p }: { p: IncubatedProject }) {
  const { t } = useI18n();
  const [open, setOpen] = useState<"" | "start" | "usage">("");
  const l = p.launch ?? { start_file: "", start_path: "", code_path: "", usage_file: "" };
  const doc = useQuery({ queryKey: ["inc-usage", p.project_id], enabled: open === "usage",
    queryFn: () => api<{ file: string; content: string }>(`/incubator/projects/${p.project_id}/usage`) });
  const link = (key: "start" | "usage", label: string, has: boolean, why: string) => has
    ? <Typography.Link style={{ fontSize: 12 }} onClick={() => setOpen(key)} data-testid={`inc-${key}-${p.project_id}`}>{label}</Typography.Link>
    : <Tooltip title={why}><Typography.Text type="secondary" style={{ fontSize: 12, cursor: "help" }} data-testid={`inc-${key}-${p.project_id}`}>{label}</Typography.Text></Tooltip>;
  return (
    <span className="aiops-inc-launch">
      {link("start", t("inc.start"), !!l.start_file, t("inc.noStart"))}
      {link("usage", t("inc.help"), !!l.usage_file, t("inc.noUsage"))}
      <Modal open={open === "start"} title={`${t("inc.start")} · ${p.name}`} footer={null} onCancel={() => setOpen("")}>
        {l.start_path ? <>
          <Typography.Paragraph>{t("inc.startHow")}</Typography.Paragraph>
          <Typography.Paragraph code copyable data-testid="inc-start-path">{l.start_path}</Typography.Paragraph>
          <Typography.Paragraph type="secondary" style={{ fontSize: 12 }}>{t("inc.startFolder").replace("{path}", l.code_path)}</Typography.Paragraph>
        </> : <Typography.Paragraph>{t("inc.startNoFolder").replace("{file}", l.start_file)}</Typography.Paragraph>}
      </Modal>
      <Modal open={open === "usage"} title={`${t("inc.help")} · ${p.name}`} footer={null} width={760} onCancel={() => setOpen("")}>
        {doc.data ? <>
          <Typography.Text type="secondary" style={{ fontSize: 12 }}>{doc.data.file}</Typography.Text>
          <div style={{ maxHeight: "65vh", overflow: "auto" }} data-testid="inc-usage-doc"><MarkdownView text={doc.data.content} /></div>
        </> : doc.error ? <Typography.Text type="danger">{(doc.error as Error).message}</Typography.Text> : <Typography.Text>…</Typography.Text>}
      </Modal>
    </span>
  );
}

function ProjectCard({ p: raw, admin, onChanged }: { p: IncubatedProject; admin: boolean; onChanged: () => void }) {
  const p = { ...raw, loop: raw.loop ?? {} };   // an older server sends no loop (ADR-150)
  const { t } = useI18n();
  const { message } = App.useApp();
  const [scoring, setScoring] = useState(false);
  const [form] = Form.useForm();
  const stage = (s: string) => t(`inc.stage.${s}` as never);
  const move = async (to: string) => {
    let reason = "";
    Modal.confirm({
      title: t("inc.moveTo").replace("{stage}", stage(to)),
      content: <Input placeholder={t("inc.reason")} onChange={(e) => { reason = e.target.value; }} data-testid="move-reason" />,
      onOk: async () => {
        try {
          await post(`/incubator/projects/${p.project_id}/stage`, { stage: to, reason });
        } catch (e) {
          // A gate said no: offer to go ahead anyway (a person may override the evidence gates).
          const why = (e as Error).message;
          if (to === "graduated") { message.error(why, 6); return; }
          await new Promise<void>((done) => Modal.confirm({
            title: t("inc.gateFailed"), content: why, okText: t("inc.force"),
            onOk: async () => { await post(`/incubator/projects/${p.project_id}/stage`, { stage: to, reason, force: true }); done(); },
            onCancel: () => done(),
          }));
        }
        onChanged();
      },
    });
  };
  const pct = p.token_budget ? Math.min(100, Math.round((p.tokens_used / p.token_budget) * 100)) : 0;
  return (
    <Card size="small" className="aiops-inc-card" data-testid={`inc-${p.project_id}`}
      title={<Space size={6} wrap>
        <Link to="/projects">{p.name}</Link>
        <Tag color={COLOR[p.stage]} data-testid="inc-stage">{stage(p.stage)}</Tag>
        <Typography.Text type="secondary" style={{ fontSize: 12 }}>{t("inc.days").replace("{n}", String(p.days_in_stage))}</Typography.Text>
        <LaunchLinks p={p} />
      </Space>}
      extra={admin && <Space size={4}>
        {p.next_stages.length > 0 && <Dropdown trigger={["click"]} menu={{
          items: p.next_stages.map((s) => ({ key: s, label: stage(s) })), onClick: ({ key }) => void move(key) }}>
          <Button size="small" data-testid="inc-move">{t("inc.move")}</Button>
        </Dropdown>}
        {(p.stage === "frozen" || p.stage === "archived") && <ReviveButton p={p} onChanged={onChanged} />}
        <Button size="small" onClick={() => setScoring(true)} data-testid="inc-score">{t("inc.score")}</Button>
      </Space>}>
      {p.idea.problem && <Typography.Paragraph ellipsis={{ rows: 2 }} style={{ marginBottom: 6 }}>{p.idea.problem}</Typography.Paragraph>}
      <Space size={12} wrap style={{ fontSize: 12 }}>
        <span>{t("inc.tasks")} {p.tasks.done}/{p.tasks.total}{p.tasks.open ? ` · ${t("inc.open")} ${p.tasks.open}` : ""}{p.tasks.failed ? ` · ${t("inc.failed")} ${p.tasks.failed}` : ""}</span>
        <span>{t("inc.latest")} <b>{p.latest_score ?? "—"}</b></span>
        {p.loop.round ? <span>{t("inc.round").replace("{n}", String(p.loop.round))}</span> : null}
        {p.stage === "trial" && p.loop.trial_task ? <Link to={`/tasks/${p.loop.trial_task}`} data-testid="inc-trial-task">{t("inc.trialTask")} #{p.loop.trial_task}</Link> : null}
        {p.stage === "iterating" && p.loop.iteration_task ? <Link to={`/tasks/${p.loop.iteration_task}`}>{t("inc.iterTask")} #{p.loop.iteration_task}</Link> : null}
        {p.suggestion && p.suggestion !== p.stage && <Tag color={COLOR[p.suggestion]} data-testid="inc-suggest">{t("inc.suggest")}{stage(p.suggestion)}</Tag>}
        {p.stage === "evaluating" && p.suggestion === "iterating" && admin && <Button size="small" type="primary" data-testid="inc-iterate"
          onClick={() => void move("iterating")}>{t("inc.iterateNow")}</Button>}
      </Space>
      <GraduationPanel p={p} admin={admin} onChanged={onChanged} />
      {p.loop.last_issue && <Typography.Text type="warning" style={{ fontSize: 12, display: "block" }}>⚠ {p.loop.last_issue}</Typography.Text>}
      <div style={{ display: "flex", alignItems: "center", gap: 8, fontSize: 12, marginTop: 4 }}>
        <span style={{ whiteSpace: "nowrap" }}>Token {fmt(p.tokens_used)} / {p.token_budget ? fmt(p.token_budget) : t("inc.noBudget")}</span>
        {p.token_budget > 0 && <Progress percent={pct} size="small" showInfo={false} status={p.over_budget ? "exception" : "normal"} style={{ flex: 1, margin: 0 }} />}
      </div>
      {(p.history.length > 0 || p.evaluations.length > 0) && (
        <Collapse ghost size="small" items={[{ key: "h", label: t("inc.history"), children: (
          <div style={{ fontSize: 12 }}>
            {p.evaluations.slice().reverse().map((e, i) => (
              <div key={`e${i}`}>⭐ {e.score} · {e.at.slice(0, 10)} · {e.by}{e.notes ? ` · ${e.notes}` : ""}</div>))}
            {p.history.slice().reverse().map((h, i) => (
              <div key={`h${i}`}>→ {stage(h.to)} · {h.at.slice(0, 16).replace("T", " ")} · {h.by}{h.reason ? ` · ${h.reason}` : ""}</div>))}
          </div>) }]} />
      )}
      <Modal open={scoring} title={t("inc.scoreTitle").replace("{name}", p.name)} onCancel={() => setScoring(false)}
        onOk={() => form.validateFields().then(async (v) => {
          await post(`/incubator/projects/${p.project_id}/evaluations`, { score: v.score, notes: v.notes ?? "" });
          setScoring(false); form.resetFields(); onChanged();
        })}>
        <Form form={form} layout="vertical">
          <Form.Item name="score" label={t("inc.scoreLabel")} rules={[{ required: true }]}>
            <InputNumber min={0} max={100} style={{ width: 120 }} data-testid="score-input" />
          </Form.Item>
          <Form.Item name="notes" label={t("inc.notes")}><Input.TextArea rows={3} /></Form.Item>
        </Form>
      </Modal>
    </Card>
  );
}

const SCORE_COLOR = (n: number | null, bar: number) => n == null ? "default" : n >= bar ? "green" : n >= bar - 15 ? "gold" : "default";

/** ADR-149: the idea pool and the nightly round. */
function IdeaPool({ admin }: { admin: boolean }) {
  const { t } = useI18n();
  const { message } = App.useApp();
  const qc = useQueryClient();
  const [title, setTitle] = useState("");
  const [problem, setProblem] = useState("");
  const [category, setCategory] = useState("work");
  const [brief, setBrief] = useState<string | null>(null);
  const briefQ = useQuery({ queryKey: ["ideas-brief"], queryFn: () => api<IdeaBrief>("/incubator/brief") });
  useEffect(() => { if (brief === null && briefQ.data) setBrief(briefQ.data.brief); }, [briefQ.data, brief]);
  const { data } = useQuery({ queryKey: ["ideas"], queryFn: () => api<Ideas>("/incubator/ideas"), refetchInterval: 30_000 });
  const refresh = () => { void qc.invalidateQueries({ queryKey: ["ideas"] }); void qc.invalidateQueries({ queryKey: ["incubator"] }); };
  const act = async (fn: () => Promise<unknown>, ok: string) => {
    try { await fn(); message.success(ok); refresh(); } catch (e) { message.error((e as Error).message, 6); }
  };
  const bar = data?.min_score ?? 70;
  // Ideas still in the pool first, best score first; then the founded / dropped / sunk ones, newest first.
  // Waiting for the owner first, then the pool by score, then founded / dropped / sunk, newest first.
  const rank = (st: string) => ({ proposed: 0, pool: 1, founded: 2 } as Record<string, number>)[st] ?? 3;
  const list = [...(data?.ideas ?? [])].sort((a, b) => rank(a.status) - rank(b.status)
    || (rank(a.status) <= 1 ? (b.score ?? -1) - (a.score ?? -1) : 0) || b.id - a.id);
  const waiting = list.filter((i) => i.status === "proposed").length;
  return (
    <div data-testid="idea-pool">
      <Typography.Paragraph type="secondary" style={{ fontSize: 12, marginBottom: 6 }}>
        {data?.ideas_at ? t("idea.rule").replace("{at}", data.ideas_at).replace("{min}", String(bar)).replace("{n}", String(data.daily_new)) : t("idea.off")}
        {data?.last_round ? ` ${t("idea.last").replace("{d}", data.last_round)}` : ""}
      </Typography.Paragraph>
      {waiting > 0 && <Typography.Text strong style={{ display: "block", marginBottom: 6 }} data-testid="idea-waiting">
        {t("idea.waiting").replace("{n}", String(waiting))}</Typography.Text>}
      {admin && <Space.Compact style={{ width: "100%", marginBottom: 8 }} className="aiops-idea-add">
        <Select value={category} onChange={setCategory} style={{ width: 110 }} data-testid="idea-category"
          options={[{ value: "work", label: t("idea.cat.work") }, { value: "platform", label: t("idea.cat.platform") }]} />
        <Input value={title} onChange={(e) => setTitle(e.target.value)} placeholder={t("idea.addTitle")} data-testid="idea-title" style={{ flex: 1 }} />
        <Input value={problem} onChange={(e) => setProblem(e.target.value)} placeholder={t("idea.addProblem")} style={{ flex: 2 }} />
        <Button disabled={!title.trim()} data-testid="idea-add" onClick={() => void act(async () => {
          await post("/incubator/ideas", { title: title.trim(), problem: problem.trim(), category }); setTitle(""); setProblem("");
        }, t("idea.added"))}>{t("idea.add")}</Button>
      </Space.Compact>}
      {admin && <Collapse size="small" style={{ marginBottom: 8 }} items={[{ key: "b", label: t("idea.brief"), children: <>
        <Typography.Paragraph type="secondary" style={{ fontSize: 12, marginBottom: 6 }}>{t("idea.briefHint")}</Typography.Paragraph>
        <Input.TextArea rows={4} value={brief ?? ""} onChange={(e) => setBrief(e.target.value)} data-testid="idea-brief" />
        <Button size="small" style={{ marginTop: 6 }} data-testid="idea-brief-save" onClick={() => void act(async () => {
          await api("/incubator/brief", { method: "PUT", json: { brief: brief ?? "" } }); void qc.invalidateQueries({ queryKey: ["ideas-brief"] });
        }, t("idea.briefSaved"))}>{t("idea.briefSave")}</Button>
        {briefQ.data?.recent_orders.length ? <div style={{ fontSize: 12, marginTop: 8 }}>
          <Typography.Text type="secondary">{t("idea.orders")}</Typography.Text>
          {briefQ.data.recent_orders.slice(0, 8).map((o, k) => <div key={k}>· {o}</div>)}</div> : null}
      </> }]} />}
      {admin && <Button size="small" style={{ marginBottom: 8 }} data-testid="idea-round"
        onClick={() => void act(() => post("/incubator/ideas/round"), t("idea.roundStarted"))}>{t("idea.roundNow")}</Button>}
      {list.length ? list.map((i) => (
        <div key={i.id} className={`aiops-idea ${i.status}`} data-testid={`idea-${i.id}`}>
          <Tag color={SCORE_COLOR(i.score, bar)} className="aiops-idea-score">{i.score ?? "—"}</Tag>
          <div className="aiops-idea-main">
            <div><b>{i.title}</b> <Tag color={i.category === "work" ? "cyan" : "purple"}>{t(`idea.cat.${i.category || "platform"}` as never)}</Tag>
              <Tag>{t(`idea.src.${i.source}` as never) || i.source}</Tag>
              <Tag color={i.status === "founded" ? "green" : i.status === "proposed" ? "gold" : undefined}>{t(`idea.st.${i.status}` as never)}</Tag>
              {i.status === "founded" && i.project_id ? <Link to="/projects">#{i.project_id}</Link> : null}</div>
            {(i.problem || i.notes.length > 0) && <Typography.Text type="secondary" style={{ fontSize: 12 }}>
              {i.problem}{i.notes.length ? ` · ${i.notes.join(" · ")}` : ""}</Typography.Text>}
          </div>
          {admin && i.status !== "founded" && <Space size={4} className="aiops-idea-acts">
            <Button size="small" type={i.status === "proposed" ? "primary" : "default"} data-testid={`idea-found-${i.id}`}
              onClick={() => void act(() => post(`/incubator/ideas/${i.id}/found`), t("idea.foundDone"))}>{t("idea.found")}</Button>
            <Button size="small" type="text" onClick={() => void act(() => post(`/incubator/ideas/${i.id}/status`,
              { status: i.status === "dropped" || i.status === "sunk" ? "pool" : "dropped" }), "OK")}>
              {i.status === "dropped" || i.status === "sunk" ? t("idea.restore") : t("idea.drop")}</Button>
          </Space>}
        </div>)) : <Empty description={t("idea.empty")} />}
    </div>
  );
}

export default function Incubator() {
  const { t } = useI18n();
  const qc = useQueryClient();
  const role = useRole();
  const admin = role === "admin";
  const [filter, setFilter] = useState<string>("");
  const [adding, setAdding] = useState(false);
  const [params] = useSearchParams();
  const [tab, setTab] = useState(params.get("tab") || "projects");
  const [form] = Form.useForm();
  const { data } = useQuery({ queryKey: ["incubator"], queryFn: () => api<IncubatorData>("/incubator"), refetchInterval: 30_000 });
  const refresh = () => void qc.invalidateQueries({ queryKey: ["incubator"] });
  const { message } = App.useApp();
  const [switching, setSwitching] = useState(false);
  // ADR-176: the master switch (off by default): off = no idea rounds, no trial / iteration tasks.
  const on = data?.enabled === true;
  const toggle = async (v: boolean) => {
    setSwitching(true);
    try {
      await patch("/settings", { incubator_enabled: v });
      message.success(t(v ? "inc.switchOnDone" : "inc.switchOffDone"));
      void qc.invalidateQueries({ queryKey: ["incubator"] }); void qc.invalidateQueries({ queryKey: ["ideas"] });
      void qc.invalidateQueries({ queryKey: ["settings"] });
    } catch (e) { message.error((e as Error).message, 6); } finally { setSwitching(false); }
  };
  const stage = (s: string) => t(`inc.stage.${s}` as never);
  const shown = (data?.projects ?? []).filter((p) => !filter || p.stage === filter);
  return (
    <Card className="aiops-flat" title={t("nav.incubator")} data-testid="incubator" extra={
      <Space size={8} wrap>
        {data && <Tooltip title={t(on ? "inc.switchOn" : "inc.switchOffHint")}><Space size={4}>
          <Switch size="small" checked={on} loading={switching} disabled={!admin} onChange={(v) => void toggle(v)} data-testid="inc-switch" />
          <span>{t("inc.switch")}</span></Space></Tooltip>}
        <QuotaLine q={data?.quota} />
        {data && <Typography.Text type="secondary" data-testid="inc-active">
          {t("inc.active").replace("{n}", String(data.active)).replace("{max}", data.max_active ? String(data.max_active) : "∞")}</Typography.Text>}
        {admin && <Button size="small" type="primary" onClick={() => setAdding(true)} disabled={!data?.others.length} data-testid="inc-add">{t("inc.add")}</Button>}
      </Space>}>
      {data && !on && <Alert type="info" showIcon style={{ marginBottom: 8, fontSize: 12, padding: "4px 10px" }}
        message={t("inc.switchOffHint")} data-testid="inc-off" />}
      <Tabs size="small" activeKey={tab} onChange={setTab}
        items={[
        { key: "projects", label: `${t("inc.tabProjects")} ${data?.projects.length ?? 0}`, children: <>
      <Typography.Paragraph type="secondary" style={{ fontSize: 12, marginBottom: 8 }}>{t("inc.intro")}</Typography.Paragraph>
      <Space size={[4, 4]} wrap style={{ marginBottom: 10 }}>
        <Tag.CheckableTag checked={!filter} onChange={() => setFilter("")}>{t("inc.all")} {data?.projects.length ?? 0}</Tag.CheckableTag>
        {STAGES.map((s) => (
          <Tag.CheckableTag key={s} checked={filter === s} onChange={() => setFilter(filter === s ? "" : s)} data-testid={`inc-filter-${s}`}>
            {stage(s)} {data?.counts[s] ?? 0}
          </Tag.CheckableTag>))}
      </Space>
      {shown.length ? (
        <div className="aiops-inc-grid">
          {shown.map((p) => <ProjectCard key={p.project_id} p={p} admin={admin} onChanged={refresh} />)}
        </div>
      ) : <Empty description={t("inc.empty")} />}
        </> },
        { key: "ideas", label: <span data-testid="tab-ideas">{t("inc.tabIdeas")}</span>, children: <IdeaPool admin={admin} /> },
        { key: "costs", label: <span data-testid="tab-costs">{t("inc.tabCosts")}</span>, children: tab === "costs" ? <CostBoardView /> : null },
        { key: "monthly", label: <span data-testid="tab-monthly">{t("inc.tabMonthly")}</span>, children: tab === "monthly" ? <MonthlyView initial={params.get("month")} /> : null },
        { key: "rehearsal", label: <span data-testid="tab-rehearsal">{t("reh.name")}</span>, children: tab === "rehearsal" ? <RehearsalView admin={admin} /> : null },
      ]} />
      <Modal open={adding} title={t("inc.add")} onCancel={() => setAdding(false)} okButtonProps={{ "data-testid": "inc-add-ok" } as never}
        onOk={() => form.validateFields().then(async (v) => {
          await post(`/incubator/projects/${v.project_id}`, {
            stage: v.stage, reason: v.reason ?? "", idea: v.problem ? { problem: v.problem } : undefined,
            ...(v.token_budget != null ? { token_budget: v.token_budget } : {}) });
          setAdding(false); form.resetFields(); refresh();
        })}>
        <Form form={form} layout="vertical" initialValues={{ stage: "founded" }}>
          <Form.Item name="project_id" label={t("nav.projects")} rules={[{ required: true }]}>
            <Select data-testid="inc-add-project" options={(data?.others ?? []).map((o) => ({ value: o.id, label: o.name }))} />
          </Form.Item>
          <Form.Item name="stage" label={t("inc.joinAt")}>
            <Select options={STAGES.filter((s) => s !== "graduated").map((s) => ({ value: s, label: stage(s) }))} />
          </Form.Item>
          <Form.Item name="problem" label={t("inc.problem")}><Input.TextArea rows={2} /></Form.Item>
          <Form.Item name="token_budget" label={t("inc.budget")} extra={t("inc.budgetHint")}>
            <InputNumber min={0} step={100_000} style={{ width: 200 }} />
          </Form.Item>
          <Form.Item name="reason" label={t("inc.reason")}><Input /></Form.Item>
        </Form>
      </Modal>
    </Card>
  );
}

