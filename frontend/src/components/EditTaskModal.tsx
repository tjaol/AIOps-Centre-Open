import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Alert, App, Form, Input, InputNumber, Modal, Select, Space } from "antd";
import { api, patch } from "../api/client";
import type { Task } from "../api/types";
import { useI18n } from "../locales/i18n";

/** The task's own budget (ADR-050): an empty field removes it, so the platform default applies. */
export function withBudget(meta: Record<string, unknown>, tokens: unknown, cost: unknown): Record<string, unknown> {
  const out = Object.fromEntries(Object.entries(meta).filter(([k]) => k !== "token_budget" && k !== "cost_budget_usd"));
  if (typeof tokens === "number") out.token_budget = tokens;
  if (typeof cost === "number") out.cost_budget_usd = cost;
  return out;
}

/** Edit a draft/ready/blocked/failed task. Sends expected_version, so a concurrent change is refused (409). */
export function EditTaskModal({ task, open, onClose }: { task: Task; open: boolean; onClose: () => void }) {
  const { t } = useI18n();
  const { message } = App.useApp();
  const qc = useQueryClient();
  const [form] = Form.useForm();
  const { data: tasks = [] } = useQuery({ queryKey: ["tasks", task.project_id], queryFn: () => api<Task[]>(`/tasks?project_id=${task.project_id}`) });
  // ADR-129: while paused only the words change; the server refuses anything else.
  const paused = task.state === "paused";
  const words = (v: Record<string, unknown>) => ({
    title: v.title,
    description: v.description ?? "",
    acceptance_criteria: String(v.acceptance ?? "").split("\n").map((s) => s.trim()).filter(Boolean),
  });
  const save = useMutation({
    mutationFn: (v: Record<string, unknown>) => patch<Task>(`/tasks/${task.id}`, paused ? { expected_version: task.version, ...words(v) } : {
      expected_version: task.version,
      ...words(v),
      priority: v.priority,
      max_review_cycles: v.max_review_cycles,
      depends_on: v.depends_on ?? [],
      metadata_json: withBudget(task.metadata_json, v.token_budget, v.cost_budget_usd),
    }),
    onSuccess: () => { message.success(t("task.saved")); onClose(); qc.invalidateQueries(); },
    onError: (e: Error) => message.error(e.message),
  });
  return (
    <Modal open={open} title={`${t("task.edit")} #${task.id}`} onCancel={onClose} onOk={() => form.submit()} confirmLoading={save.isPending} width={640} destroyOnClose>
      <Form form={form} layout="vertical" onFinish={(v) => save.mutate(v)} preserve={false} initialValues={{
        title: task.title, description: task.description, acceptance: task.acceptance_criteria.join("\n"),
        priority: task.priority, max_review_cycles: task.max_review_cycles, depends_on: task.depends_on,
        token_budget: task.metadata_json.token_budget, cost_budget_usd: task.metadata_json.cost_budget_usd,
      }}>
        {paused && <Alert type="info" showIcon style={{ marginBottom: 12 }} message={t("task.pausedEditHint")} data-testid="paused-edit-hint" />}
        <Form.Item name="title" label={t("task.title")} rules={[{ required: true, whitespace: true }, { max: 300 }]}><Input /></Form.Item>
        <Form.Item name="description" label={t("task.description")}><Input.TextArea rows={4} /></Form.Item>
        <Form.Item name="acceptance" label={t("task.acceptance")}><Input.TextArea rows={3} /></Form.Item>
        {!paused && <>
        <Form.Item label={t("task.priority")} name="priority"><InputNumber min={1} max={5} /></Form.Item>
        <Form.Item label={t("task.maxCycles")} name="max_review_cycles"><InputNumber min={1} max={10} /></Form.Item>
        <Form.Item label={t("task.budget")} extra={t("task.budgetHelp")}>
          <Space wrap>
            <Form.Item name="token_budget" noStyle>
              <InputNumber min={0} max={1_000_000_000} step={100_000} placeholder={t("task.tokenBudget")} style={{ width: 220 }} data-testid="edit-token-budget" />
            </Form.Item>
            <Form.Item name="cost_budget_usd" noStyle>
              <InputNumber min={0} max={100000} placeholder={t("task.costBudget")} style={{ width: 200 }} data-testid="edit-cost-budget" />
            </Form.Item>
          </Space>
        </Form.Item>
        <Form.Item label={t("task.dependsOn")} name="depends_on">
          <Select mode="multiple" options={tasks.filter((x) => x.id !== task.id).map((x) => ({ label: `#${x.id} ${x.title}`, value: x.id }))} />
        </Form.Item>
        </>}
      </Form>
    </Modal>
  );
}
