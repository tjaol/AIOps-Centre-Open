import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Alert, App, AutoComplete, Button, Card, Form, Input, List, Modal, Select, Space, Table, Tag, Tooltip, Typography, Upload } from "antd";
import { Link, useNavigate } from "react-router-dom";
import { api, del, patch, post } from "../api/client";
import type { Agent, FolderSync, Kickoff, Project } from "../api/types";
import { modelOptions, ShareInput } from "../components/MainDeveloper";
import { useAgentModels } from "../components/AgentModels";
import { FolderBrowser } from "../components/FolderBrowser";
import { fmtTime, labeled } from "../components/common";
import { TaskDag } from "../components/TaskDag";
import { useI18n } from "../locales/i18n";
import { LogView } from "../components/LogView";

type FormValues = { name: string; description: string; repo_url: string; default_branch: string; test_command: string; delivery: string; local_folder?: string;
  target_env?: string; smoke_command?: string; preferred_developer?: string; preferred_developer_model?: string; preferred_developer_share?: number };

function toBody(v: FormValues, base: Record<string, unknown> = {}) {
  const settings: Record<string, unknown> = { ...base };
  delete settings.test_command;
  delete settings.delivery;
  delete settings.local_folder;
  delete settings.target_env;
  delete settings.smoke_command;
  delete settings.preferred_developer;
  delete settings.preferred_developer_model;
  delete settings.preferred_developer_share;
  return {
    name: v.name, description: v.description ?? "", repo_url: v.repo_url ?? "", default_branch: v.default_branch || "main",
    settings_json: {
      ...settings,
      ...(v.test_command ? { test_command: v.test_command.split(" ").filter(Boolean) } : {}),
      ...(v.delivery && v.delivery !== "local" ? { delivery: v.delivery } : {}),
      ...(v.local_folder ? { local_folder: v.local_folder } : {}),
      // ADR-153: where the owner runs it, and the command that proves it installs and starts.
      ...(v.target_env?.trim() ? { target_env: v.target_env.trim() } : {}),
      ...(v.smoke_command?.trim() ? { smoke_command: v.smoke_command.split(" ").filter(Boolean) } : {}),
      // ADR-164: this project's own main developer and its model.
      ...(v.preferred_developer ? { preferred_developer: v.preferred_developer } : {}),
      ...(v.preferred_developer && v.preferred_developer_model?.trim() ? { preferred_developer_model: v.preferred_developer_model.trim() } : {}),
      ...(v.preferred_developer && v.preferred_developer_share && v.preferred_developer_share < 100 ? { preferred_developer_share: v.preferred_developer_share } : {}),
    },
  };
}

export default function Projects() {
  const { t } = useI18n();
  const { message } = App.useApp();
  const qc = useQueryClient();
  // null = closed, "new" = create, a project = edit it
  const [editing, setEditing] = useState<Project | "new" | null>(null);
  const [deleting, setDeleting] = useState<Project | null>(null);
  const [confirmName, setConfirmName] = useState("");
  const [browsing, setBrowsing] = useState(false);
  const [folderHost, setFolderHost] = useState("");
  const [form] = Form.useForm<FormValues>();
  const { data = [] } = useQuery({ queryKey: ["projects"], queryFn: () => api<Project[]>("/projects") });
  const refresh = () => qc.invalidateQueries({ queryKey: ["projects"] });
  const navigate = useNavigate();
  // Quick start (ADR-126): one handoff .md file, nothing to fill in.
  const quick = useMutation({
    mutationFn: async (file: File) =>
      post<{ project: Project; goal_task_id: number | null; folder: string }>("/projects/quick-start",
        { filename: file.name, content: await file.text() }),
    onSuccess: (r) => {
      refresh();
      Modal.success({
        title: t("project.quickDone").replace("{name}", r.project.name),
        content: (
          <div>
            <Typography.Paragraph copyable={{ text: r.folder }} style={{ fontFamily: "monospace", fontSize: 12 }}>{r.folder}</Typography.Paragraph>
            <Typography.Paragraph>{t("project.quickNext")}</Typography.Paragraph>
            {r.project.kickoff_missing.length > 0 && <Typography.Paragraph type="secondary">{t("project.quickMissing")}</Typography.Paragraph>}
          </div>),
        okText: t("project.quickOpen"),
        onOk: () => navigate(`/board?project=${r.project.id}`),
      });
    },
    onError: (e: Error) => message.error(e.message),
  });
  const onError = (e: Error) => message.error(e.message);
  const localLabel = (state: string) => t(`project.local.${state}` as "project.local.ok");
  const kindLabel = (kind: string) => t(`project.kind.${kind}` as "project.kind.handoff");

  const save = useMutation({
    mutationFn: (v: FormValues) => editing && editing !== "new"
      ? patch<Project>(`/projects/${editing.id}`, toBody(v, editing.settings_json))
      : post<Project>("/projects", toBody(v)),
    onSuccess: () => { setEditing(null); form.resetFields(); refresh(); },
    onError,
  });
  const setDelivery = useMutation({
    mutationFn: ({ p, delivery }: { p: Project; delivery: string }) =>
      patch<Project>(`/projects/${p.id}`, { settings_json: { ...p.settings_json, delivery } }),
    onSuccess: refresh, onError,
  });
  const sync = useMutation({
    mutationFn: (p: Project) => post<FolderSync>(`/projects/${p.id}/local-folder/sync`),
    onSuccess: (r) => {
      if (r.state === "ok" || r.state === "no_code") message.success(`${t("project.localSynced")} (${t("project.kickoffDocs").replace("{n}", String(r.kickoff_docs))})`);
      else message.warning(`${localLabel(r.state)}${r.detail ? `: ${r.detail}` : ""}`);
      refresh();
    },
    onError,
  });
  const remove = useMutation({
    mutationFn: (p: Project) => del(`/projects/${p.id}?confirm=${encodeURIComponent(confirmName)}`),
    onSuccess: () => { setDeleting(null); setConfirmName(""); message.success(t("project.deleted")); refresh(); },
    onError,
  });

  const openEdit = (p: Project | "new") => {
    form.resetFields();
    setFolderHost(p === "new" ? "" : p.local_path);
    if (p !== "new") {
      form.setFieldsValue({
        name: p.name, description: p.description, repo_url: p.repo_url, default_branch: p.default_branch,
        test_command: (p.settings_json.test_command as string[] | undefined)?.join(" ") ?? "",
        delivery: String(p.settings_json.delivery ?? "local"),
        local_folder: String(p.settings_json.local_folder ?? ""),
        target_env: String(p.settings_json.target_env ?? ""),
        smoke_command: (p.settings_json.smoke_command as string[] | undefined)?.join(" ") ?? "",
        preferred_developer: String(p.settings_json.preferred_developer ?? ""),
        preferred_developer_model: String(p.settings_json.preferred_developer_model ?? ""),
        preferred_developer_share: Number(p.settings_json.preferred_developer_share ?? 100),
      });
    }
    setEditing(p);
  };
  const deliveryOpts = [
    { value: "local", label: t("project.deliveryLocal") },
    { value: "pull_request", label: t("project.deliveryPr") },
  ];
  const repoUrl = Form.useWatch("repo_url", form);
  const mainDev = Form.useWatch("preferred_developer", form);
  const agentList = useQuery({ queryKey: ["agents"], queryFn: () => api<Agent[]>("/agents"), enabled: editing !== null });
  const agentModels = useAgentModels();
  return (
    <Card className="aiops-flat" title={t("nav.projects")} extra={
      <Space>
        <Tooltip title={t("project.quickHint")}>
          <Upload accept=".md,.markdown,.txt" showUploadList={false} maxCount={1}
                  beforeUpload={(file) => { quick.mutate(file); return false; }}>
            <Button type="primary" loading={quick.isPending} data-testid="quick-start">{t("project.quickStart")}</Button>
          </Upload>
        </Tooltip>
        <Button onClick={() => openEdit("new")}>{t("project.new")}</Button>
      </Space>}>
      <Table rowKey="id" dataSource={data} className="rt" locale={{ emptyText: t("empty") }}
             expandable={{ expandedRowRender: (p) => (
               <div>
                 <ProofPanel project={p} />
                 {p.local_path && <KickoffList projectId={p.id} />}
                 <div style={{ marginBottom: 8, fontWeight: 600 }}>{t("project.dag")}</div><TaskDag projectId={p.id} />
               </div>
             ) }}
             columns={labeled<Project>([
        { title: "#", dataIndex: "id", width: 48 },
        { title: t("project.name"), dataIndex: "name", width: 170, render: (n: string, p) => <Link to={`/board?project=${p.id}`}>{n}</Link> },
        { title: t("project.actions"), render: (_, p) => (
          <Space size={4}>
            <Button size="small" data-testid={`edit-project-${p.id}`} onClick={() => openEdit(p)}>{t("project.edit")}</Button>
            <Button size="small" danger data-testid={`delete-project-${p.id}`} onClick={() => { setConfirmName(""); setDeleting(p); }}>{t("project.delete")}</Button>
          </Space>) },
        { title: t("project.localFolder"), render: (_, p) => !p.local_path ? (
          <Button size="small" onClick={() => openEdit(p)}>{t("project.chooseFolder")}</Button>) : (
          <Space size={4} wrap style={{ maxWidth: 420 }}>
            <Typography.Text copyable={{ text: p.local_path, tooltips: [t("project.copyPath"), t("project.copied")] }}
                             style={{ fontFamily: "monospace", fontSize: 12 }}>{p.local_path}</Typography.Text>
            {p.local_state !== "ok" && <Tag>{localLabel(p.local_state)}</Tag>}
            <Tag color={p.kickoff_docs ? "blue" : "default"}>{t("project.kickoffDocs").replace("{n}", String(p.kickoff_docs))}</Tag>
            {p.kickoff_missing.map((k) => <Tag key={k}>{t("project.kickoffMissing")}{kindLabel(k)}</Tag>)}
            <Tooltip title={t("project.syncHint")}>
              <Button size="small" loading={sync.isPending && sync.variables?.id === p.id} onClick={() => sync.mutate(p)}>{t("project.sync")}</Button>
            </Tooltip>
          </Space>) },
        { title: t("proof.col"), width: 90, render: (_, p) => <ProofTag project={p} /> },
        { title: t("task.description"), dataIndex: "description", width: 240, render: (d: string) => <span className="aiops-clamp2" title={d}>{d}</span> },
        { title: t("project.repoCol"), dataIndex: "repo_url", render: (r: string) => r || "demo" },
        { title: t("project.branch"), dataIndex: "default_branch" },
        { title: t("project.testCommand"), render: (_, p) => <code style={{ whiteSpace: "nowrap", fontSize: 12 }}>{String((p.settings_json.test_command as string[] | undefined)?.join(" ") ?? "python -m pytest -q")}</code> },
        { title: t("project.delivery"), render: (_, p) => (
          <Select size="small" style={{ width: "100%", minWidth: 140 }} value={String(p.settings_json.delivery ?? "local")} disabled={!p.repo_url}
                  data-testid={`delivery-${p.id}`} options={deliveryOpts} onChange={(d) => setDelivery.mutate({ p, delivery: d })} />) },
        { title: t("project.created"), dataIndex: "created_at", width: 110, render: fmtTime },
      ])} />
      <Modal open={editing !== null} title={editing === "new" ? t("project.new") : t("project.edit")}
             onCancel={() => setEditing(null)} onOk={() => form.submit()} confirmLoading={save.isPending}>
        <Form form={form} layout="vertical" onFinish={(v) => save.mutate(v)} initialValues={{ default_branch: "main", delivery: "local" }}>
          <Form.Item name="name" label={t("project.name")} rules={[{ required: true }]}><Input /></Form.Item>
          <Form.Item name="description" label={t("task.description")}><Input.TextArea rows={2} /></Form.Item>
          <Form.Item name="local_folder" hidden><Input /></Form.Item>
          <Form.Item label={t("project.localFolder")} extra={t("project.folderHint")}>
            <Space.Compact style={{ width: "100%" }}>
              <Input readOnly value={folderHost} placeholder={t("project.folderPlaceholder")} data-testid="project-folder" />
              <Button onClick={() => setBrowsing(true)} data-testid="browse-folder">{t("project.browse")}</Button>
              {folderHost && <Button onClick={() => { form.setFieldValue("local_folder", ""); setFolderHost(""); }}>×</Button>}
            </Space.Compact>
          </Form.Item>
          <Form.Item name="repo_url" label={t("project.repo")}
                     extra={editing !== "new" ? t("project.repoLockedHint") : undefined}>
            <Input placeholder="/path/to/local/repo or https://…" />
          </Form.Item>
          <Form.Item name="default_branch" label={t("project.branch")}><Input /></Form.Item>
          <Form.Item name="test_command" label={t("project.testCommand")}><Input placeholder="python -m pytest -q" /></Form.Item>
          <Form.Item name="target_env" label={t("project.targetEnv")}>
            <Input.TextArea autoSize={{ minRows: 1, maxRows: 3 }} maxLength={1000} placeholder={t("project.targetEnvPh")} />
          </Form.Item>
          <Form.Item name="smoke_command" label={t("project.smokeCommand")}><Input placeholder={t("project.smokeCommandPh")} /></Form.Item>
          <div style={{ display: "flex", flexWrap: "wrap", gap: "0 12px" }}>
            <Form.Item name="preferred_developer" label={t("main.project")} style={{ flex: "1 1 180px" }}>
              <Select data-testid="project-main-dev"
                      options={[{ label: t("main.projectNone"), value: "" }, ...(agentList.data ?? [])
                        .filter((a) => a.capabilities.includes("develop") && (a.enabled || a.id === mainDev))
                        .map((a) => ({ label: a.id, value: a.id }))]} />
            </Form.Item>
            {mainDev && <Form.Item name="preferred_developer_share" label={t("main.projectShare")} style={{ flex: "0 0 140px" }} initialValue={100}>
              <ShareInput testid="project-main-share" />
            </Form.Item>}
            {mainDev && <Form.Item name="preferred_developer_model" label={t("main.projectModel")} style={{ flex: "1 1 160px" }}>
              <AutoComplete options={modelOptions(agentList.data?.find((a) => a.id === mainDev)?.provider_id, agentModels.data?.catalog)} placeholder={t("main.modelOwn")} allowClear />
            </Form.Item>}
          </div>
          <Form.Item name="delivery" label={t("project.delivery")}>
            <Select options={deliveryOpts} disabled={!repoUrl} />
          </Form.Item>
          <Alert type="info" showIcon message={t("project.deliveryHint")} />
        </Form>
      </Modal>
      {browsing && (
        <FolderBrowser open={browsing} start={String(form.getFieldValue("local_folder") ?? "")} onClose={() => setBrowsing(false)}
                       onPick={(path, hostPath) => {
                         form.setFieldValue("local_folder", path); setFolderHost(hostPath); setBrowsing(false);
                         if (!form.getFieldValue("name")) form.setFieldValue("name", path.split("/").pop());
                       }} />
      )}
      <Modal open={deleting !== null} title={`${t("project.delete")}: ${deleting?.name ?? ""}`}
             onCancel={() => setDeleting(null)} onOk={() => deleting && remove.mutate(deleting)}
             okText={t("project.deleteConfirm")} okButtonProps={{ danger: true, disabled: confirmName !== deleting?.name }}
             confirmLoading={remove.isPending}>
        <Alert type="warning" showIcon style={{ marginBottom: 12 }} message={t("project.deleteWarning")}
               description={deleting?.local_path ? `${t("project.deleteKeepsFolder")} ${deleting.local_path}` : undefined} />
        <Typography.Paragraph>{t("project.deleteType")}</Typography.Paragraph>
        <Input value={confirmName} onChange={(e) => setConfirmName(e.target.value)} placeholder={deleting?.name}
               data-testid="delete-project-confirm" />
      </Modal>
    </Card>
  );
}

function KickoffList({ projectId }: { projectId: number }) {
  const { t } = useI18n();
  const kindLabel = (kind: string) => t(`project.kind.${kind}` as "project.kind.handoff");
  const { data } = useQuery({ queryKey: ["kickoff", projectId], queryFn: () => api<Kickoff>(`/projects/${projectId}/kickoff`) });
  return (
    <div style={{ marginBottom: 16 }}>
      <div style={{ marginBottom: 8, fontWeight: 600 }}>{t("project.kickoffTitle")}</div>
      {data && data.missing.length > 0 && (
        <Alert type="info" showIcon style={{ marginBottom: 8 }}
               message={`${t("project.kickoffMissing")}${data.missing.map(kindLabel).join(" / ")}`}
               description={t("project.kickoffMissingHint")} />
      )}
      <List size="small" bordered dataSource={data?.docs ?? []} locale={{ emptyText: t("project.kickoffNone") }}
            renderItem={(d) => (
              <List.Item>
                <Space wrap>
                  <Typography.Text>{d.path}</Typography.Text>
                  {d.kinds.map((k) => <Tag key={k}>{kindLabel(k)}</Tag>)}
                  {d.error ? <Tag color="red">{t("project.kickoffError")}: {d.error}</Tag>
                           : <Typography.Text type="secondary">{d.chars.toLocaleString()} {t("project.chars")}</Typography.Text>}
                </Space>
              </List.Item>)} />
    </div>
  );
}

// ADR-154: a project proves it works: own GitHub repo + CI green on the owner's machine + smoke.
type ProofRun = { id: string; sha: string; status: string; runner: string; source: string; smoke: string; windows?: string; url: string;
  requested_at: string; finished_at: string | null; fix_task_id?: number; log_tail: string; superseded_by?: string;
  merge_note?: string; load?: { cpus?: number; peak_slots?: number; load1_max?: number; solo_rerun?: boolean; first_exit_code?: number } | null };
type ProofView = { enabled: boolean; proved: boolean; missing: string; repo: { owner: string; name: string; html_url: string } | null;
  repo_error: string; push_error: string; head: string; runs: ProofRun[];
  agent?: { online: boolean; runner: string; last_seen: string | null; minutes_away: number | null } };

const runColor: Record<string, string> = { passed: "green", failed: "red", error: "red", running: "blue", queued: "default",
  stale: "default", skipped: "default" };
// "skipped" and "stale" (ADR-167: replaced by a newer commit) count nowhere, not even in the status tag.
const counted = (r: { status: string }) => r.status !== "skipped" && r.status !== "stale";

function ProofTag({ project }: { project: Project }) {
  const { t } = useI18n();
  const rec = project.settings_json.proof as { enabled?: boolean; runs?: { status: string; smoke?: string }[] } | undefined;
  if (!rec?.enabled) return <Tag>{t("proof.off")}</Tag>;
  const last = rec.runs?.find(counted);
  const ok = last?.status === "passed" && last.smoke === "passed";
  return <Tag color={ok ? "green" : last?.status === "failed" ? "red" : "gold"} data-testid={`proof-${project.id}`}>
    {ok ? t("proof.ok") : last ? t(`proof.s.${last.status}` as "proof.s.queued") : t("proof.no")}</Tag>;
}

function ProofPanel({ project }: { project: Project }) {
  const { t } = useI18n();
  const { message, modal } = App.useApp();
  const qc = useQueryClient();
  const key = ["proof", project.id];
  const { data } = useQuery({ queryKey: key, queryFn: () => api<ProofView>(`/projects/${project.id}/proof`), refetchInterval: 15000 });
  const done = () => { qc.invalidateQueries({ queryKey: key }); qc.invalidateQueries({ queryKey: ["projects"] }); };
  const onError = (e: Error) => message.error(e.message);
  const toggle = useMutation({ mutationFn: (enabled: boolean) => post<ProofView>(`/projects/${project.id}/proof`, { enabled }),
                               onSuccess: done, onError });
  const rerun = useMutation({ mutationFn: () => post<ProofView>(`/projects/${project.id}/proof/rerun`), onSuccess: done, onError });
  if (!data) return null;
  const turnOn = () => modal.confirm({ title: t("proof.enable"), content: t("proof.enableConfirm"), onOk: () => toggle.mutate(true) });
  return (
    <div style={{ marginBottom: 16 }} data-testid={`proof-panel-${project.id}`}>
      <Space wrap style={{ marginBottom: 8 }}>
        <span style={{ fontWeight: 600 }}>{t("proof.title")}</span>
        {!data.enabled ? <Tag>{t("proof.off")}</Tag> : <Tag color={data.proved ? "green" : "gold"}>{data.proved ? t("proof.ok") : t("proof.no")}</Tag>}
        {data.enabled && data.missing && <Typography.Text type="secondary">{data.missing}</Typography.Text>}
        {data.enabled && data.agent && (
          <Tag color={data.agent.online ? "green" : "red"} data-testid="proof-agent">
            {data.agent.online ? t("proof.agentOn").replace("{runner}", data.agent.runner)
              : data.agent.last_seen ? t("proof.agentAway").replace("{minutes}", String(data.agent.minutes_away ?? 0)) : t("proof.agentNever")}
          </Tag>)}
        {data.enabled
          ? <><Button size="small" loading={rerun.isPending} onClick={() => rerun.mutate()}>{t("proof.rerun")}</Button>
              <Button size="small" type="text" onClick={() => toggle.mutate(false)}>{t("proof.disable")}</Button></>
          : <Button size="small" type="primary" onClick={turnOn} data-testid={`proof-enable-${project.id}`}>{t("proof.enable")}</Button>}
      </Space>
      {data.enabled && (
        <>
          <div style={{ marginBottom: 6 }}>
            {t("proof.repo")}：{data.repo ? <a href={data.repo.html_url} target="_blank" rel="noreferrer">{data.repo.owner}/{data.repo.name}</a>
                                       : <Typography.Text type="secondary">{t("proof.noRepo")}{data.repo_error ? ` · ${data.repo_error}` : ""}</Typography.Text>}
            {data.push_error && <Tag color="red" style={{ marginLeft: 8 }}>{data.push_error}</Tag>}
          </div>
          <List size="small" bordered dataSource={data.runs.slice(0, 5)} locale={{ emptyText: t("empty") }}
                renderItem={(r) => (
                  <List.Item style={{ flexWrap: "wrap" }}>
                    <Space wrap size={6}>
                      <Tag color={runColor[r.status]}>{t(`proof.s.${r.status}` as "proof.s.queued")}</Tag>
                      <Typography.Text code>{r.sha.slice(0, 8)}</Typography.Text>
                      {r.smoke && <Tag color={r.smoke === "passed" ? "green" : "red"}>{t("proof.smoke")} {r.smoke}</Tag>}
                      {(r.windows === "passed" || r.windows === "failed") && (   /* ADR-187: real Windows check */
                        <Tag color={r.windows === "passed" ? "green" : "red"} data-testid="proof-windows">Windows {r.windows === "passed" ? "✓" : "✗"}</Tag>
                      )}
                      {r.runner && <Typography.Text type="secondary">{r.runner}</Typography.Text>}
                      <Typography.Text type="secondary">{fmtTime(r.finished_at ?? r.requested_at)}</Typography.Text>
                      {r.url && <a href={r.url} target="_blank" rel="noreferrer">Actions</a>}
                      {r.fix_task_id && <Link to={`/tasks/${r.fix_task_id}`}>{t("proof.fixTask")} #{r.fix_task_id}</Link>}
                      {r.superseded_by && <Typography.Text type="secondary">{t("proof.supersededBy")} {r.superseded_by.slice(0, 8)}</Typography.Text>}
                      {r.load?.peak_slots != null && (
                        <Typography.Text type="secondary" data-testid="proof-load">
                          {t("proof.load").replace("{slots}", String(r.load.peak_slots)).replace("{load}", String(r.load.load1_max ?? "?"))
                            .replace("{cpus}", String(r.load.cpus ?? "?"))}</Typography.Text>)}
                      {r.load?.solo_rerun && <Tag color="gold">{t("proof.soloRerun")}</Tag>}
                    </Space>
                    {r.merge_note && <Typography.Text type="secondary" style={{ width: "100%", fontSize: 12 }}>{r.merge_note}</Typography.Text>}
                    {r.status === "failed" && r.log_tail && (
                      <LogView text={r.log_tail.slice(-1500)} maxHeight={160} fontSize={11} style={{ margin: "6px 0 0", width: "100%" }} testId="proof-log" />)}
                  </List.Item>)} />
          <Typography.Paragraph type="secondary" style={{ marginTop: 6, marginBottom: 0, fontSize: 12 }}>{t("proof.agentHint")}</Typography.Paragraph>
        </>
      )}
    </div>
  );
}
