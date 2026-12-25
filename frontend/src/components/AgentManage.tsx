import { useEffect, useState } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { Alert, App, Button, Checkbox, Form, Input, InputNumber, Modal, Popconfirm, Select, Space, Switch, Typography } from "antd";
import { del, patch, post } from "../api/client";
import type { Agent } from "../api/types";
import { useI18n } from "../locales/i18n";
import { handOverBody, useMainDeveloper } from "./MainDeveloper";

/** What an agent may be asked to do (same list as the server's CAPABILITIES). */
export const CAPS = ["plan", "develop", "test", "review", "fix"] as const;
const PROVIDERS = [
  { value: "claude_code", label: "Claude Code" }, { value: "codex", label: "OpenAI Codex" },
  { value: "local", label: "Local model (Ollama / LM Studio)" }, { value: "acp", label: "ACP agent" },
];

/** ADR-129: add another account, e.g. a third Claude login. It starts disabled on the Mock. */
export function AddAgentButton({ disabled }: { disabled?: boolean }) {
  const { t } = useI18n();
  const { message } = App.useApp();
  const qc = useQueryClient();
  const [open, setOpen] = useState(false);
  const [form] = Form.useForm();
  const create = useMutation({
    mutationFn: (v: { id: string; provider_id: string; display_name: string; capabilities: string[]; max_concurrency: number }) => post<Agent>("/agents", v),
    onSuccess: () => { message.success(t("agent.added")); setOpen(false); form.resetFields(); qc.invalidateQueries({ queryKey: ["agents"] }); },
    onError: (e: Error) => message.error(e.message),
  });
  return (
    <>
      <Button type="primary" size="small" disabled={disabled} onClick={() => setOpen(true)} data-testid="add-agent">{t("agent.add")}</Button>
      <Modal open={open} title={t("agent.add")} onCancel={() => setOpen(false)} onOk={() => form.submit()} confirmLoading={create.isPending} destroyOnClose>
        <Alert type="info" showIcon style={{ marginBottom: 12 }} message={t("agent.addHint")} />
        <Form form={form} layout="vertical" preserve={false} onFinish={(v) => create.mutate({ ...v, display_name: v.display_name.trim() })}
              initialValues={{ provider_id: "claude_code", capabilities: [...CAPS], max_concurrency: 1 }}>
          <Form.Item name="provider_id" label={t("agent.provider")} rules={[{ required: true }]}><Select options={PROVIDERS} /></Form.Item>
          <Form.Item name="id" label={t("agent.id")} extra={t("agent.idRule")}
                     rules={[{ required: true, pattern: /^[a-z0-9][a-z0-9-]{1,63}$/, message: t("agent.idRule") }]}>
            <Input placeholder="claude-03" autoComplete="off" data-testid="agent-id" />
          </Form.Item>
          <Form.Item name="display_name" label={t("agent.name")} rules={[{ required: true, whitespace: true }, { max: 200 }]}>
            <Input placeholder="Claude C (Max)" data-testid="agent-name" />
          </Form.Item>
          <Form.Item name="capabilities" label={t("agent.capabilities")} rules={[{ required: true, type: "array", min: 1 }]}>
            <Checkbox.Group options={CAPS.map((c) => ({ label: c, value: c }))} />
          </Form.Item>
          <Form.Item name="max_concurrency" label={t("agent.concurrency")}><InputNumber min={1} max={20} /></Form.Item>
        </Form>
      </Modal>
    </>
  );
}

/** ADR-129: rename an agent, choose what it may do, or delete one that never ran.
 *  ADR-212: also make it the platform's main developer (主力开发), or stop it being one, from the same dialog. */
export function EditAgentButton({ agent, disabled }: { agent: Agent; disabled?: boolean }) {
  const { t } = useI18n();
  const { message } = App.useApp();
  const qc = useQueryClient();
  const [open, setOpen] = useState(false);
  const [form] = Form.useForm();
  const mainDev = useMainDeveloper().data;
  const platformMain = mainDev?.source === "platform" ? mainDev.agent : "";
  const isMain = !!platformMain && platformMain === agent.id;
  // The main developer can arrive after the dialog opened: show it unless the owner already flipped the switch.
  useEffect(() => { if (open && !form.isFieldTouched("main")) form.setFieldValue("main", isMain); }, [open, isMain, form]);
  const caps: string[] | undefined = Form.useWatch("capabilities", form);
  const wantMain: boolean | undefined = Form.useWatch("main", form);
  const canDevelop = (caps ?? agent.capabilities).includes("develop");
  const done = (text: string) => {
    message.success(text); setOpen(false);
    for (const key of ["agents", "dashboard", "main-developer", "settings", "agent-models"]) qc.invalidateQueries({ queryKey: [key] });
  };
  const save = useMutation({
    mutationFn: async (v: { display_name: string; capabilities: string[]; main?: boolean }) => {
      await patch<Agent>(`/agents/${agent.id}`, { display_name: v.display_name.trim(), capabilities: v.capabilities });
      const main = !!v.main && v.capabilities.includes("develop");
      if (main !== isMain) await patch("/settings", handOverBody(main ? agent : null, mainDev, qc.getQueryData<Agent[]>(["agents"]) ?? []));
    },
    onSuccess: () => done(t("agent.saved")),
    onError: (e: Error) => message.error(e.message),
  });
  const remove = useMutation({
    mutationFn: () => del(`/agents/${agent.id}`),
    onSuccess: () => done(t("agent.deleted")),
    onError: (e: Error) => message.error(e.message),
  });
  const mainHint = !canDevelop ? (isMain ? t("agent.mainNoDevelopWas") : t("agent.mainNoDevelop"))
    : wantMain && !isMain ? (platformMain ? t("agent.mainReplace").replace("{old}", platformMain) : t("agent.mainNew"))
    : !wantMain && isMain ? t("agent.mainClear") : "";
  return (
    <>
      <Button size="small" disabled={disabled} onClick={() => setOpen(true)} data-testid={`edit-agent-${agent.id}`}>{t("agent.edit")}</Button>
      <Modal open={open} title={`${t("agent.edit")} · ${agent.id}`} onCancel={() => setOpen(false)} destroyOnClose
             footer={<Space style={{ width: "100%", justifyContent: "space-between" }}>
               <Popconfirm title={t("agent.deleteConfirm").replace("{id}", agent.id)} description={<div style={{ maxWidth: 300 }}>{t("agent.deleteHint")}</div>}
                           okButtonProps={{ danger: true }} onConfirm={() => remove.mutate()}>
                 <Button danger loading={remove.isPending} data-testid={`delete-agent-${agent.id}`}>{t("agent.delete")}</Button>
               </Popconfirm>
               <Space><Button onClick={() => setOpen(false)}>{t("task.cancel")}</Button>
                 <Button type="primary" loading={save.isPending} onClick={() => form.submit()} data-testid="save-agent">{t("save")}</Button></Space>
             </Space>}>
        <Form form={form} layout="vertical" preserve={false} onFinish={(v) => save.mutate(v)}
              initialValues={{ display_name: agent.display_name, capabilities: agent.capabilities, main: isMain }}>
          <Form.Item name="display_name" label={t("agent.name")} rules={[{ required: true, whitespace: true }, { max: 200 }]}>
            <Input data-testid="edit-agent-name" />
          </Form.Item>
          <Form.Item name="capabilities" label={t("agent.capabilities")} rules={[{ required: true, type: "array", min: 1 }]}>
            <Checkbox.Group options={CAPS.map((c) => ({ label: c, value: c }))} />
          </Form.Item>
          <Form.Item label={t("main.title")} style={{ marginBottom: 0 }}>
            <Space align="center" wrap>
              <Form.Item name="main" valuePropName="checked" noStyle>
                <Switch disabled={!canDevelop} data-testid="edit-agent-main" />
              </Form.Item>
              <Typography.Text type="secondary" style={{ fontSize: 12 }}>{t("agent.mainSwitch")}</Typography.Text>
            </Space>
            {mainHint && <Typography.Paragraph type={!canDevelop && isMain ? "warning" : "secondary"} style={{ fontSize: 12, margin: "6px 0 0" }}
                                                data-testid="edit-agent-main-hint">{mainHint}</Typography.Paragraph>}
          </Form.Item>
        </Form>
      </Modal>
    </>
  );
}
