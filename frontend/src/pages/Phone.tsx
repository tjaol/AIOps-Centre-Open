import { useEffect, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Alert, App, Button, Card, Collapse, Grid, Input, Space, Steps, Tag, Typography } from "antd";
import qrcode from "qrcode-generator";
import { api, getToken } from "../api/client";
import { useI18n } from "../locales/i18n";
import { useRole } from "../features/useRole";

interface PhoneAccess { url: string | null; updated_at: string | null; token: "default" | "short" | "ok"; multi_user: boolean }

const TAILSCALE_DOWNLOAD = "https://tailscale.com/download";
const LOGIN_QR_SECONDS = 60;

/** A QR code as an <img> (data: URL, allowed by the page's CSP). Drawn locally, nothing leaves the browser. */
export function Qr({ text, size = 200, testId }: { text: string; size?: number; testId?: string }) {
  const q = qrcode(0, "M");
  q.addData(text);
  q.make();
  const cell = Math.max(2, Math.floor(size / (q.getModuleCount() + 8)));
  return <img src={q.createDataURL(cell, cell * 4)} width={size} height={size} alt={text.split("#")[0]} data-testid={testId}
              style={{ background: "#fff", borderRadius: 8, imageRendering: "pixelated" }} />;
}

export const isIOS = () => /iPhone|iPad|iPod/.test(navigator.userAgent)
  || (navigator.platform === "MacIntel" && navigator.maxTouchPoints > 1);
export const isStandalone = () => window.matchMedia?.("(display-mode: standalone)").matches
  || (navigator as Navigator & { standalone?: boolean }).standalone === true;

/** Android/Chrome "install app" prompt, kept by main.tsx when the browser offers it. */
type InstallEvent = Event & { prompt: () => Promise<void> };
const installEvent = () => (window as Window & { __aiopsInstall?: InstallEvent }).__aiopsInstall;

interface AppRelease { version_code: number; version_name: string; sha256: string; notes?: string }

/** The Android app (ADR-265): served by this platform itself, so there is no store and no outside account. */
export function AndroidAppCard({ base }: { base: string | null }) {
  const { t } = useI18n();
  const { data } = useQuery({ queryKey: ["android-app"], retry: false, staleTime: 60_000, queryFn: async () => {
    const res = await fetch("/app/version.json");
    // the development server answers a missing file with the web page
    if (!res.ok || !(res.headers.get("content-type") ?? "").includes("json")) return null;
    return (await res.json()) as AppRelease;
  } });
  if (!data || isIOS()) return null;
  const onAndroid = /Android/.test(navigator.userAgent);
  return (
    <Card size="small" title={t("app.title")} id="app" data-testid="android-app"
          extra={<Typography.Text type="secondary">{data.version_name}</Typography.Text>}>
      <Space align="start" size={16} wrap>
        {!onAndroid && base && <Qr text={`${base}/app/aiops.apk`} size={150} testId="android-app-qr" />}
        <Space direction="vertical" size={6} style={{ maxWidth: 460 }}>
          <span>{t("app.intro")}</span>
          {onAndroid ? <Button type="primary" href="/app/aiops.apk">{t("app.download")}</Button>
            : <span>{t(base ? "app.scan" : "app.first")}</span>}
          <Typography.Text type="secondary">{t("app.install")}</Typography.Text>
          <Typography.Text type="secondary">{t("app.login")}</Typography.Text>
        </Space>
      </Space>
    </Card>
  );
}

/** Phone access wizard (ADR-145): what the owner does on the PC once, what on the phone, with QR codes. */
export default function Phone() {
  const { t } = useI18n();
  const { message } = App.useApp();
  const narrow = Grid.useBreakpoint().md === false;
  const onPhone = window.location.hostname.endsWith(".ts.net") || narrow;
  const { data, error } = useQuery({ queryKey: ["phone-access"], refetchInterval: 5000,
                                     queryFn: () => api<PhoneAccess>("/phone-access") });
  const [loginQrLeft, setLoginQrLeft] = useState(0);
  const [canInstall, setCanInstall] = useState(Boolean(installEvent()));
  useEffect(() => {
    if (loginQrLeft <= 0) return;
    const id = setTimeout(() => setLoginQrLeft((n) => n - 1), 1000);
    return () => clearTimeout(id);
  }, [loginQrLeft]);
  useEffect(() => {
    const h = () => setCanInstall(true);
    window.addEventListener("aiops:installable", h);
    return () => window.removeEventListener("aiops:installable", h);
  }, []);
  if (error) return <Alert type="error" message={(error as Error).message} />;
  if (!data) return null;

  const on = Boolean(data.url);
  const weak = data.token !== "ok";
  const copy = (text: string, done: string) =>
    navigator.clipboard?.writeText(text).then(() => message.success(done), () => message.error(t("phone.copyFailed")));

  const homeScreen = (
    <div data-testid="phone-homescreen">
      {isStandalone() ? <Tag color="green">{t("phone.standalone")}</Tag> : (
        <Space direction="vertical" size={6}>
          {canInstall && <Button type="primary" onClick={() => void installEvent()?.prompt()}>{t("phone.install")}</Button>}
          <span>{t("phone.homeIOS")}</span>
          <span>{t("phone.homeAndroid")}</span>
          {isIOS() && onPhone && (
            <Space direction="vertical" size={4}>
              <Typography.Text type="secondary">{t("phone.iosTokenHint")}</Typography.Text>
              <Button onClick={() => copy(getToken(), t("phone.tokenCopied"))} data-testid="phone-copy-token">{t("phone.copyToken")}</Button>
            </Space>
          )}
        </Space>
      )}
    </div>
  );

  // Opened on the phone itself: it already works; only the home-screen step is left.
  if (onPhone) {
    return (
      <Space direction="vertical" style={{ width: "100%" }} data-testid="phone-page">
        <Typography.Title level={4} className="aiops-ptitle" style={{ margin: 0 }}>📱 {t("phone.title")}</Typography.Title>
        <Alert type="success" showIcon message={t("phone.connected")} />
        <AndroidAppCard base={data.url} />
        <Card size="small" title={t("phone.s4")}>{homeScreen}</Card>
        <PushCard />
        <Typography.Text type="secondary">{t("phone.offHint")}</Typography.Text>
      </Space>
    );
  }

  const loginUrl = data.url ? `${data.url}/phone#login=${encodeURIComponent(getToken())}` : "";
  const current = !on ? 0 : 2;
  return (
    <Space direction="vertical" style={{ width: "100%" }} data-testid="phone-page">
      <Space align="center" wrap>
        <Typography.Title level={4} className="aiops-ptitle" style={{ margin: 0 }}>📱 {t("phone.title")}</Typography.Title>
        <Tag color={on ? "green" : "default"} data-testid="phone-state">{on ? t("phone.on") : t("phone.off")}</Tag>
      </Space>
      <Typography.Text type="secondary">{t("phone.intro")}</Typography.Text>
      {weak && <Alert type="warning" showIcon data-testid="phone-weak" message={t("phone.weak")} description={t("phone.weakHow")} />}
      <Card size="small">
        <Steps direction="vertical" current={current} items={[
          {
            title: t("phone.s1"),
            status: on ? "finish" : "process",
            description: (
              <Space direction="vertical" size={4} style={{ paddingBottom: 12 }}>
                <span>{t("phone.s1How")}</span>
                <Typography.Text type="secondary">{t("phone.s1Does")}</Typography.Text>
                {on && <span>{t("phone.address")} <Typography.Text code copyable data-testid="phone-url">{data.url}</Typography.Text></span>}
                <Typography.Text type="secondary" style={{ fontSize: 12 }}>
                  {t("phone.s1Cmd")} <Typography.Text code copyable>{".\\scripts\\phone-access.ps1 on"}</Typography.Text>
                </Typography.Text>
              </Space>
            ),
          },
          {
            title: t("phone.s2"),
            status: on ? "process" : "wait",
            description: (
              <Space align="start" size={16} wrap style={{ paddingBottom: 12 }}>
                <Qr text={TAILSCALE_DOWNLOAD} size={120} />
                <Space direction="vertical" size={4} style={{ maxWidth: 460 }}>
                  <span>{t("phone.s2How")}</span>
                  <Typography.Text type="secondary">{t("phone.s2Same")}</Typography.Text>
                </Space>
              </Space>
            ),
          },
          {
            title: t("phone.s3"),
            status: on ? "process" : "wait",
            description: on ? (
              <Space align="start" size={16} wrap style={{ paddingBottom: 12 }}>
                {loginQrLeft > 0
                  ? <Qr text={loginUrl} testId="phone-qr-login" />
                  : <Qr text={`${data.url}/phone`} testId="phone-qr" />}
                <Space direction="vertical" size={6} style={{ maxWidth: 460 }}>
                  {loginQrLeft > 0 ? (
                    <>
                      <Tag color="gold">{t("phone.loginQrOn").replace("{n}", String(loginQrLeft))}</Tag>
                      <Typography.Text type="secondary">{t("phone.loginQrWarn")}</Typography.Text>
                      <Button size="small" onClick={() => setLoginQrLeft(0)}>{t("phone.hide")}</Button>
                    </>
                  ) : (
                    <>
                      <span>{t("phone.s3How")}</span>
                      <Button type="primary" onClick={() => setLoginQrLeft(LOGIN_QR_SECONDS)} data-testid="phone-show-login">
                        {t("phone.showLogin")}
                      </Button>
                      <Typography.Text type="secondary">{t("phone.showLoginHint")}</Typography.Text>
                    </>
                  )}
                </Space>
              </Space>
            ) : <Typography.Text type="secondary">{t("phone.s3Wait")}</Typography.Text>,
          },
          { title: t("phone.s4"), status: on ? "process" : "wait", description: homeScreen },
        ]} />
      </Card>
      <AndroidAppCard base={data.url} />
      <PushCard />
      <Alert type="info" showIcon message={t("phone.offHint")} description={t("phone.awake")} />
    </Space>
  );
}

interface PushView {
  public_key: string | null;
  devices: { endpoint: string; label: string; created_at: string | null; service: string }[];
  webhook: { set: boolean; source: "saved" | "env" | null; host: string | null };
}

const pushSupported = () => typeof window !== "undefined" && window.isSecureContext
  && "serviceWorker" in navigator && "PushManager" in window && "Notification" in window;

function deviceLabel(): string {
  const ua = navigator.userAgent;
  const os = /iPhone/.test(ua) ? "iPhone" : /iPad/.test(ua) ? "iPad" : /Android/.test(ua) ? "Android"
    : /Windows/.test(ua) ? "Windows" : /Mac/.test(ua) ? "Mac" : "";
  const br = /Edg\//.test(ua) ? "Edge" : /Firefox\//.test(ua) ? "Firefox" : /Chrome\//.test(ua) ? "Chrome" : /Safari\//.test(ua) ? "Safari" : "";
  return [os, br].filter(Boolean).join(" · ") || "browser";
}

function keyBytes(b64url: string): Uint8Array {
  const raw = atob((b64url + "=".repeat((4 - (b64url.length % 4)) % 4)).replace(/-/g, "+").replace(/_/g, "/"));
  return Uint8Array.from(raw, (c) => c.charCodeAt(0));
}

/** Push notifications (ADR-146): one tap per device, no account or key; Bark as an option. */
export function PushCard() {
  const { t } = useI18n();
  const { message } = App.useApp();
  const qc = useQueryClient();
  const admin = useRole() === "admin";
  const { data } = useQuery({ queryKey: ["push"], queryFn: () => api<PushView>("/push") });
  const [mine, setMine] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [bark, setBark] = useState("");
  useEffect(() => {
    if (!pushSupported()) return;
    navigator.serviceWorker.getRegistration("/").then((r) => r?.pushManager.getSubscription())
      .then((sub) => setMine(sub?.endpoint ?? null)).catch(() => undefined);
  }, []);
  useEffect(() => {
    // The self-check's "去处理" links to /phone#push: bring this card into view once it is drawn.
    if (data && window.location.hash === "#push") document.getElementById("push")?.scrollIntoView({ block: "start" });
  }, [data]);
  if (!data) return null;
  const set = (v: PushView) => qc.setQueryData(["push"], v);
  const subscribed = Boolean(mine && data.devices.some((d) => d.endpoint === mine));
  const channelNames = (c: Record<string, boolean>, ok: boolean) =>
    Object.entries(c).filter(([, v]) => v === ok).map(([k]) => (k === "webpush" ? t("push.title") : "Bark")).join("、");

  const test = async () => {
    const { channels } = await api<{ channels: Record<string, boolean> }>("/push/test", { method: "POST" });
    if (!Object.keys(channels).length) message.warning(t("push.testNone"));
    else if (Object.values(channels).every(Boolean)) message.success(t("push.testOk").replace("{channels}", channelNames(channels, true)));
    else message.error(t("push.testFail").replace("{channels}", channelNames(channels, false)));
  };
  const enable = async () => {
    setBusy(true);
    try {
      if (await Notification.requestPermission() !== "granted") { message.error(t("push.denied")); return; }
      const reg = await navigator.serviceWorker.register("/sw.js", { scope: "/" });
      await navigator.serviceWorker.ready;
      const sub = await reg.pushManager.getSubscription() ?? await reg.pushManager.subscribe({
        userVisibleOnly: true, applicationServerKey: keyBytes(data.public_key ?? ""),
      });
      set(await api<PushView>("/push/devices", { method: "POST", json: { ...sub.toJSON(), label: deviceLabel() } }));
      setMine(sub.endpoint);
      await test();
    } catch (e) {
      message.error(`${t("push.failed")}${(e as Error).message}`);
    } finally { setBusy(false); }
  };
  const disable = async () => {
    setBusy(true);
    try {
      const sub = await (await navigator.serviceWorker.getRegistration("/"))?.pushManager.getSubscription();
      await sub?.unsubscribe();
      set(await api<PushView>("/push/devices/remove", { method: "POST", json: { endpoint: mine } }));
      setMine(null);
    } finally { setBusy(false); }
  };
  const saveBark = async (url: string | null) => {
    try {
      set(await api<PushView>("/push/webhook", { method: "PUT", json: { url } }));
      setBark("");
      message.success(t("push.saved"));
      if (url) await test();
    } catch (e) { message.error((e as Error).message); }
  };

  let action: React.ReactNode;
  if (!pushSupported()) action = <Alert type="warning" showIcon message={isIOS() && !isStandalone() ? t("push.iosHome") : t("push.unsupported")} />;
  else if (subscribed) action = <Space wrap><Tag color="green">{t("push.enabled")}</Tag><Button size="small" onClick={() => void disable()} loading={busy}>{t("push.disable")}</Button></Space>;
  else action = <Button type="primary" onClick={() => void enable()} loading={busy} data-testid="push-enable">{t("push.enable")}</Button>;

  return (
    <Card size="small" title={`🔔 ${t("push.title")}`} id="push" data-testid="push-card">
      <Space direction="vertical" size={8} style={{ width: "100%" }}>
        <Typography.Text type="secondary">{t("push.intro")}</Typography.Text>
        {action}
        <div data-testid="push-devices">
          {data.devices.length ? (
            <Space wrap size={4}>
              <span>{t("push.devices")}</span>
              {data.devices.map((d) => <Tag key={d.endpoint} color={d.endpoint === mine ? "cyan" : undefined}>{d.label || d.service}</Tag>)}
            </Space>
          ) : <Typography.Text type="secondary">{t("push.none")} {t("push.pcHint")}</Typography.Text>}
        </div>
        {data.webhook.set && (
          <Typography.Text type="secondary">
            Bark / Webhook · {t("push.barkSet").replace("{host}", data.webhook.host ?? "").replace("{source}", t(data.webhook.source === "env" ? "push.src.env" : "push.src.saved"))}
          </Typography.Text>
        )}
        {(data.devices.length > 0 || data.webhook.set) && <Button size="small" onClick={() => void test()} style={{ alignSelf: "flex-start" }} data-testid="push-test">{t("push.test")}</Button>}
        {admin && (
          <Collapse ghost size="small" items={[{
            key: "bark", label: t("push.bark"),
            children: (
              <Space direction="vertical" size={6} style={{ width: "100%", maxWidth: 520 }}>
                <Typography.Text type="secondary">{t("push.barkHint")}</Typography.Text>
                <Space.Compact style={{ width: "100%" }}>
                  <Input.Password value={bark} onChange={(e) => setBark(e.target.value)} placeholder="Bark key / https://..." data-testid="push-bark" />
                  <Button type="primary" disabled={!bark.trim()} onClick={() => void saveBark(bark.trim())}>{t("push.barkSave")}</Button>
                </Space.Compact>
                {data.webhook.source === "saved" && <Button size="small" onClick={() => void saveBark(null)}>{t("push.barkClear")}</Button>}
              </Space>
            ),
          }]} />
        )}
      </Space>
    </Card>
  );
}
