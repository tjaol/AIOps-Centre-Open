import { dayTime } from "../features/time";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Alert, App, Button, Card, Form, Input, Popconfirm, Select, Space, Switch, Table, Typography } from "antd";
import { api, del, patch, post } from "../api/client";
import { useMe, type Role, type UserAccount } from "../features/useRole";
import { useI18n } from "../locales/i18n";
import { labeled } from "../components/common";

/** Admin-only account management for multi-user mode (ADR-039, ADR-043). */
export default function Users() {
  const { t } = useI18n();
  const { message, modal } = App.useApp();
  const qc = useQueryClient();
  const me = useMe();
  const [form] = Form.useForm();
  const { data = [], error } = useQuery({ queryKey: ["users"], queryFn: () => api<UserAccount[]>("/users") });
  const done = () => qc.invalidateQueries({ queryKey: ["users"] });
  const update = useMutation({
    mutationFn: ({ id, body }: { id: number; body: Partial<UserAccount> & { password?: string } }) => patch(`/users/${id}`, body),
    onSuccess: done,
    onError: (e: Error) => message.error(e.message),
  });
  const create = useMutation({
    mutationFn: (body: { username: string; display_name: string; role: Role; password: string }) => post("/users", body),
    onSuccess: () => { form.resetFields(); done(); message.success(t("users.created")); },
    onError: (e: Error) => message.error(e.message),
  });
  // ADR-129: remove an account for good (disabling stays the gentle option).
  const remove = useMutation({
    mutationFn: (id: number) => del(`/users/${id}`),
    onSuccess: () => { done(); message.success(t("users.deleted")); },
    onError: (e: Error) => message.error(e.message),
  });
  const roleOptions = (["admin", "operator", "observer"] as const).map((r) => ({ value: r, label: t(`users.role.${r}`) }));
  const resetPassword = (u: UserAccount) => {
    let value = "";
    modal.confirm({
      title: t("users.resetFor").replace("{name}", u.username),
      content: <><Typography.Paragraph type="secondary">{t("users.resetConfirm")}</Typography.Paragraph><Input.Password autoFocus placeholder={t("account.newHint")} onChange={(e) => { value = e.target.value; }} /></>,
      onOk: () => {
        if (value.length < 12) { message.error(t("account.newHint")); return Promise.reject(); }
        return update.mutateAsync({ id: u.id, body: { password: value } }).then(() => message.success(t("users.resetDone")));
      },
    });
  };
  return (
    <Card title={t("nav.users")}>
      {error && <Alert type="error" showIcon style={{ marginBottom: 12 }} message={(error as Error).message} />}
      {!me?.multi_user && <Alert type="info" showIcon style={{ marginBottom: 12 }} message={t("users.off")} />}
      <Typography.Paragraph type="secondary">{t("users.hint")}</Typography.Paragraph>
      <Table rowKey="id" dataSource={data} pagination={false} className="rt" size="small" columns={labeled<UserAccount>([
        { title: t("login.username"), dataIndex: "username" },
        { title: t("users.displayName"), dataIndex: "display_name", render: (n: string, u) => (
          <Typography.Text data-testid={`display-name-${u.username}`} editable={{
            onChange: (v) => { const name = v.trim(); if (name !== n) update.mutate({ id: u.id, body: { display_name: name } }, { onSuccess: () => message.success(t("users.saved")) }); },
            maxLength: 200 }}>{n}</Typography.Text>) },
        { title: t("users.roleCol"), dataIndex: "role", render: (r: Role, u) => (
          <Select size="small" value={r} options={roleOptions} style={{ minWidth: 120 }} data-testid={`role-${u.username}`}
                  onChange={(v) => update.mutate({ id: u.id, body: { role: v } })} />) },
        { title: t("agent.enabled"), dataIndex: "enabled", render: (v: boolean, u) => (
          <Switch checked={v} onChange={(c) => update.mutate({ id: u.id, body: { enabled: c } })} />) },
        { title: t("users.lastLogin"), dataIndex: "last_login_at", render: (x: string | null) => x ? dayTime(x) : "—" },
        { title: "", render: (_, u) => (
          <Space size={4}>
            <Button size="small" onClick={() => resetPassword(u)}>{t("users.reset")}</Button>
            {me?.user?.id !== u.id && <Popconfirm title={t("users.deleteConfirm").replace("{name}", u.username)}
                        description={<div style={{ maxWidth: 300 }}>{t("users.deleteHint")}</div>} okButtonProps={{ danger: true }}
                        onConfirm={() => remove.mutate(u.id)}>
              <Button size="small" danger type="text" data-testid={`delete-user-${u.username}`}>{t("users.delete")}</Button>
            </Popconfirm>}
          </Space>) },
      ])} />
      <Typography.Title level={5} style={{ marginTop: 24 }}>{t("users.new")}</Typography.Title>
      <Form form={form} layout="inline" onFinish={(v) => create.mutate({ role: "observer", display_name: "", ...v })}
            initialValues={{ role: "observer" }}>
        <Form.Item name="username" rules={[{ required: true, pattern: /^[a-z0-9][a-z0-9._-]{1,63}$/, message: t("users.usernameRule") }]}>
          <Input placeholder={t("login.username")} autoComplete="off" />
        </Form.Item>
        <Form.Item name="display_name"><Input placeholder={t("users.displayName")} /></Form.Item>
        <Form.Item name="role"><Select options={roleOptions} style={{ width: 130 }} /></Form.Item>
        <Form.Item name="password" rules={[{ required: true, min: 12, message: t("account.newHint") }]}>
          <Input.Password placeholder={t("login.password")} autoComplete="new-password" />
        </Form.Item>
        <Space><Button type="primary" htmlType="submit" loading={create.isPending}>{t("users.create")}</Button></Space>
      </Form>
    </Card>
  );
}
