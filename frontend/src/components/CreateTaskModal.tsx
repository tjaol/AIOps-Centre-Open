import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { App, Form, Input, InputNumber, Modal, Select, Switch } from "antd";
import { api, post } from "../api/client";
import type { Agent, Machine, Task } from "../api/types";
import { useRole } from "../features/useRole";
import { useI18n } from "../locales/i18n";

const SCENARIOS = ["reject_once", "pass", "always_reject", "break_tests", "dev_crash", "dev_timeout", "tool_approval"];

export function CreateTaskModal({ projectId, open, onClose }: { projectId: number; open: boolean; onClose: () => void }) {
  const { t } = useI18n();
  const { message } = App.useApp();
  const qc = useQueryClient();
  const [form] = Form.useForm();
  const { data: agents = [] } = useQuery({ queryKey: ["agents"], queryFn: () => api<Agent[]>("/agents") });
  const { data: tasks = [] } = useQuery({ queryKey: ["tasks", projectId], queryFn: () => api<Task[]>(`/tasks?project_id=${projectId}`) });
  const admin = useRole() === "admin";
  // ADR-204: the owner's machines (算力 page) the code runs on after development
  const { data: machines = [] } = useQuery({ queryKey: ["machines"], queryFn: () => api<Machine[]>("/machines"), enabled: admin && open });
  const create = useMutation({
    mutationFn: (v: Record<string, unknown>) => post<Task>("/tasks", {
      project_id: projectId,
      title: v.title,
      description: v.description ?? "",
      acceptance_criteria: String(v.acceptance ?? "").split("\n").map((s) => s.trim()).filter(Boolean),
      priority: v.priority ?? 3,
      max_review_cycles: v.max_review_cycles ?? 3,
      depends_on: v.depends_on ?? [],
      developer_agent_id: v.developer || null,
      reviewer_agent_id: v.reviewer || null,
      metadata_json: {
        mock_scenario: v.scenario ?? "reject_once",
        ...(v.plan_approval ? { require_plan_approval: true } : {}),
        ...(v.major ? { major: true } : {}),
        ...(v.goal ? { kind: "goal" } : v.document ? { kind: "document" } : {}),
        ...(v.tester ? { tester: true } : {}),
        ...(v.fixer ? { fixer: true } : {}),
        ...(!v.goal && Array.isArray(v.machines) && v.machines.length ? { machines: v.machines } : {}),
        ...(!v.goal && Array.isArray(v.machines) && v.machines.length && String(v.machine_goal ?? "").trim() ? { machine_goal: String(v.machine_goal).trim() } : {}),
      },
      submit: v.submit ?? true,
    }),
    onSuccess: () => { form.resetFields(); onClose(); qc.invalidateQueries(); },
    onError: (e: Error) => message.error(e.message),
  });
  const goal = Form.useWatch("goal", form);
  const machinesPicked = Form.useWatch("machines", form) as number[] | undefined;
  const agentOptions = [{ label: t("task.auto"), value: "" }, ...agents.map((a) => ({ label: `${a.id} (${a.provider_id})`, value: a.id }))];
  return (
    <Modal open={open} title={t("task.new")} onCancel={onClose} onOk={() => form.submit()} confirmLoading={create.isPending} width={640}>
      <Form form={form} layout="vertical" onFinish={(v) => create.mutate(v)}
            initialValues={{ priority: 3, max_review_cycles: 3, developer: "", reviewer: "", scenario: "reject_once", submit: true }}>
        <Form.Item label={t("goal.switch")} name="goal" valuePropName="checked" extra={t("goal.switchHint")}>
          <Switch data-testid="goal-switch" />
        </Form.Item>
        <Form.Item name="title" label={t("task.title")} rules={[{ required: true }]}><Input /></Form.Item>
        <Form.Item name="description" label={t("task.description")}><Input.TextArea rows={3} /></Form.Item>
        <Form.Item name="acceptance" label={t("task.acceptance")}><Input.TextArea rows={3} /></Form.Item>
        <Form.Item label={t("task.priority")} name="priority"><InputNumber min={1} max={5} /></Form.Item>
        <Form.Item label={t("task.maxCycles")} name="max_review_cycles"><InputNumber min={1} max={10} /></Form.Item>
        {!goal && <Form.Item label={t("task.developer")} name="developer"><Select options={agentOptions} /></Form.Item>}
        {!goal && <Form.Item label={t("task.reviewer")} name="reviewer"><Select options={agentOptions} /></Form.Item>}
        {!goal && admin && machines.length > 0 && <Form.Item label={t("tmr.machines")} name="machines" extra={t("tmr.createHint")}>
          <Select mode="multiple" allowClear data-testid="create-machines" options={machines.map((m) => ({ value: m.id, label: `${m.name}${m.info?.gpu ? ` · ${m.info.gpu}` : ""}` }))} />
        </Form.Item>}
        {!goal && admin && (machinesPicked?.length ?? 0) > 0 && <Form.Item label={t("tmr.goal")} name="machine_goal"><Input.TextArea rows={2} maxLength={2000} placeholder={t("tmr.goalPh")} /></Form.Item>}
        <Form.Item label={t("task.dependsOn")} name="depends_on">
          <Select mode="multiple" options={tasks.map((x) => ({ label: `#${x.id} ${x.title}`, value: x.id }))} />
        </Form.Item>
        <Form.Item label={t("task.scenario")} name="scenario"><Select options={SCENARIOS.map((s) => ({ label: s, value: s }))} /></Form.Item>
        <Form.Item label={t("task.submit")} name="submit" valuePropName="checked"><Switch /></Form.Item>
        {!goal && <Form.Item label={t("task.document")} name="document" valuePropName="checked" extra={t("task.documentHint")}><Switch data-testid="document-switch" /></Form.Item>}
        {!goal && <Form.Item label={t("task.tester")} name="tester" valuePropName="checked" extra={t("task.testerHint")}><Switch data-testid="tester-switch" /></Form.Item>}
        {!goal && <Form.Item label={t("task.fixer")} name="fixer" valuePropName="checked" extra={t("task.fixerHint")}><Switch /></Form.Item>}
        {!goal && <Form.Item label={t("task.major")} name="major" valuePropName="checked" extra={t("task.majorHint")}><Switch data-testid="task-major" /></Form.Item>}
        {!goal && <Form.Item label={t("task.planApproval")} name="plan_approval" valuePropName="checked" extra={t("task.planApprovalHint")}><Switch /></Form.Item>}
      </Form>
    </Modal>
  );
}
