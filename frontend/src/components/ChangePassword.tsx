import { App, Button, Form, Input, Modal } from "antd";
import { useState } from "react";
import { api } from "../api/client";
import { useI18n } from "../locales/i18n";

/** A signed-in user changes their own password (ADR-043). Their other sessions are signed out. */
export function ChangePassword() {
  const { t } = useI18n();
  const { message } = App.useApp();
  const [open, setOpen] = useState(false);
  const [busy, setBusy] = useState(false);
  const [form] = Form.useForm();
  const submit = async (v: { current_password: string; new_password: string }) => {
    setBusy(true);
    try {
      await api("/auth/password", { method: "POST", json: { current_password: v.current_password, new_password: v.new_password } });
      message.success(t("account.passwordChanged"));
      form.resetFields();
      setOpen(false);
    } catch (e) {
      message.error((e as Error).message);
    } finally {
      setBusy(false);
    }
  };
  return (
    <>
      <Button size="small" onClick={() => setOpen(true)} data-testid="change-password">{t("account.changePassword")}</Button>
      <Modal open={open} title={t("account.changePassword")} onCancel={() => setOpen(false)} footer={null} destroyOnHidden>
        <Form form={form} layout="vertical" onFinish={submit}>
          <Form.Item name="current_password" label={t("account.current")} rules={[{ required: true }]}>
            <Input.Password autoComplete="current-password" />
          </Form.Item>
          <Form.Item name="new_password" label={t("account.new")} extra={t("account.newHint")}
                     rules={[{ required: true, min: 12, message: t("account.newHint") }]}>
            <Input.Password autoComplete="new-password" />
          </Form.Item>
          <Form.Item name="confirm" label={t("account.confirm")} dependencies={["new_password"]}
                     rules={[{ required: true }, ({ getFieldValue }) => ({
                       validator: (_, value) => value === getFieldValue("new_password") ? Promise.resolve() : Promise.reject(new Error(t("account.mismatch"))),
                     })]}>
            <Input.Password autoComplete="new-password" />
          </Form.Item>
          <Button type="primary" htmlType="submit" loading={busy}>{t("account.save")}</Button>
        </Form>
      </Modal>
    </>
  );
}
