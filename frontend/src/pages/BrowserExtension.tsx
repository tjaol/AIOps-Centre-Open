import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Alert, App, Button, Card, Popconfirm, Space, Typography } from "antd";
import { useState } from "react";
import { useSearchParams } from "react-router-dom";
import { api, del, post } from "../api/client";
import type { components } from "../api/schema.gen";
import { usePhone } from "../features/phone";
import { dayTime } from "../features/time";
import { useI18n } from "../locales/i18n";

type Overview = components["schemas"]["ExtOverview"];

/** ADR-231: connect the browser extension (it opens this page with its code), install it, disconnect a browser. */
export default function BrowserExtension() {
  const { t } = useI18n();
  const { message } = App.useApp();
  const qc = useQueryClient();
  const phone = usePhone();
  const [params, setParams] = useSearchParams();
  const code = (params.get("code") ?? "").toUpperCase();
  const [allowed, setAllowed] = useState(false);
  const { data, error } = useQuery({ queryKey: ["browser-extension"], queryFn: () => api<Overview>("/browser-extension"), refetchInterval: 3000 });
  const refresh = () => void qc.invalidateQueries({ queryKey: ["browser-extension"] });
  const onError = (e: Error) => message.error(e.message, 6);
  const allow = useMutation({ mutationFn: (c: string) => post("/browser-extension/approve", { code: c }), onError,
    onSuccess: () => { setAllowed(true); setParams({}, { replace: true }); refresh(); } });
  const remove = useMutation({ mutationFn: (id: string) => del(`/browser-extension/browsers/${id}`), onSuccess: refresh, onError });
  if (error) return <Alert type="error" message={(error as Error).message} />;
  if (!data) return null;
  // Opened by the extension: only its own request, so a code on the screen always means "the one I just asked for".
  const waiting = code ? data.waiting.filter((w) => w.code === code) : data.waiting;
  return (
    <Space direction="vertical" style={{ width: "100%" }} data-testid="extension-page">
      <Typography.Title level={4} className="aiops-ptitle" style={{ margin: 0 }}>{t("ext.title")}</Typography.Title>
      <Typography.Text type="secondary">{t("ext.intro")}</Typography.Text>
      {waiting.map((w) => (
        <Alert key={w.code} type="warning" showIcon data-testid="ext-waiting" message={t("ext.askTitle")} description={
          <Space direction="vertical" size={4}>
            <span>{t("ext.askText").replace("{name}", () => w.name)}</span>
            <Typography.Text strong style={{ fontSize: 28, letterSpacing: "0.2em", fontFamily: "ui-monospace, Consolas, monospace" }}>{w.code}</Typography.Text>
            <Button type="primary" loading={allow.isPending} onClick={() => allow.mutate(w.code)} data-testid="ext-allow">{t("ext.allow")}</Button>
          </Space>} />
      ))}
      {allowed && <Alert type="success" showIcon message={t("ext.allowed")} data-testid="ext-allowed" />}
      {code && waiting.length === 0 && !allowed && <Alert type="info" showIcon message={t("ext.gone").replace("{code}", () => code)} />}
      {phone && <Alert type="info" showIcon message={t("ext.onPc")} />}
      <Card size="small" title={t("ext.connected")}>
        {data.browsers.length === 0 ? <Typography.Text type="secondary">{t("ext.none")}</Typography.Text>
          : data.browsers.map((b) => (
            <Space key={b.id} wrap style={{ display: "flex" }} data-testid="ext-browser">
              <b>{b.name}</b><Typography.Text type="secondary">{t("ext.used").replace("{t}", dayTime(b.last_used_at))}</Typography.Text>
              <Popconfirm title={t("ext.disconnectSure")} onConfirm={() => remove.mutate(b.id)}><Button size="small" danger>{t("ext.disconnect")}</Button></Popconfirm>
            </Space>))}
      </Card>
      <Card size="small" title={t("ext.install")}>
        <ol style={{ margin: 0, paddingInlineStart: 20 }}>
          <li>{t("ext.i1")}</li>
          <li>{t("ext.i2")} <Typography.Text code copyable data-testid="ext-folder">{data.folder}</Typography.Text></li>
          <li>{t("ext.i3")}</li>
          <li>{t("ext.i4")}</li>
        </ol>
      </Card>
      <Card size="small" title={t("ext.use")}>
        <ol style={{ margin: 0, paddingInlineStart: 20 }}><li>{t("ext.u1")}</li><li>{t("ext.u2")}</li><li>{t("ext.u3")}</li></ol>
        <Typography.Paragraph type="secondary" style={{ margin: "8px 0 0" }}>{t("ext.safe")}</Typography.Paragraph>
      </Card>
    </Space>
  );
}
