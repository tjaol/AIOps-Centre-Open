import { useEffect, useState } from "react";
import { Button, Modal, Space, Typography } from "antd";
import { useI18n } from "../locales/i18n";
import { appWindow, browserKind, siteSettingsUrl, systemKind } from "../features/browserKind";
import "../notifyGuide.css";

interface Props { open: boolean; onClose: () => void; permission: string; ask: () => void; test: () => void }

/** ADR-248: from "blocked" to a pop-up the owner has seen, one step at a time. A page can neither lift the block
 * nor open the browser's settings; it can say where to click, notice the change by itself and send a test. */
export function NotifyGuide({ open, onClose, permission, ask, test }: Props) {
  const { t } = useI18n();
  const [missing, setMissing] = useState(false);   // the test went out but nothing appeared: the system's turn
  useEffect(() => { if (!open || permission !== "granted") setMissing(false); }, [open, permission]);
  const kind = browserKind();
  const sys = systemKind();
  const app = appWindow() && (kind === "chrome" || kind === "edge");
  const at = permission !== "granted" ? 0 : missing ? 2 : 1;
  const name = kind === "edge" ? "Microsoft Edge" : kind === "firefox" ? "Firefox" : kind === "safari" ? "Safari" : "Google Chrome";
  const host = window.location.host;

  const bar = (
    <div className="ng-bar" aria-hidden="true"><i>←</i><i>⟳</i><span><b className="ng-hit">ⓘ</b>{host}</span></div>);
  const panel = (
    <div className="ng-panel" aria-hidden="true"><b>{host}</b><div className="ng-hit"><span>🔔 {t("ng.notifications")}</span><em /></div></div>);
  const select = (
    <div className="ng-panel" aria-hidden="true"><div><span>🔔 {t("ng.notifications")}</span><u className="ng-hit">{t("ng.allow")} ▾</u></div></div>);
  const steps: [string, React.ReactNode?][] =
    kind === "ios" ? [[t("ng.ios1")], [t("ng.ios2")]]
      : kind === "android" ? [[t("ng.android1")], [t("ng.android2")]]
      : kind === "firefox" ? [[t("ng.firefox1")], [t("ng.firefox2")]]
      : kind === "safari" ? [[t("ng.safari1")], [t("ng.safari2")]]
      : app ? [[t("ng.app1")], [t("ng.app2"), select]]
      : kind === "edge" ? [[t("ng.bar"), bar], [t("ng.edge2"), select]]
      : [[t("ng.bar"), bar], [t("ng.chrome2"), panel]];
  const list = (rows: [string, React.ReactNode?][]) => (
    <ol className="ng-steps">{rows.map(([text, pic]) => <li key={text}><div>{text}</div>{pic}</li>)}</ol>);

  return (
    <Modal open={open} onCancel={onClose} footer={null} title={t("ng.title")} width={560} data-testid="notify-guide">
      <div className="ng-prog">{[t("ng.s1"), t("ng.s2"), t("ng.s3")].slice(0, at === 2 ? 3 : 2).map((s, i) =>
        <span key={s} className={i < at ? "done" : i === at ? "on" : ""}>{i < at ? "✓" : i + 1} {s}</span>)}</div>
      {permission === "denied" && <div data-testid="guide-denied">
        {list([...steps, [t("ng.back")]])}
        {(kind === "chrome" || kind === "edge") && <div className="ng-else">
          {t("ng.else")}<br /><Typography.Text code copyable data-testid="guide-url">{siteSettingsUrl(kind)}</Typography.Text></div>}
        <div className="ng-wait"><i /> {t("ng.waiting")}</div>
      </div>}
      {permission === "default" && <div data-testid="guide-ask">
        <p>{t("ng.ask")}</p><Button type="primary" onClick={ask} data-testid="guide-allow">{t("ng.askBtn")}</Button></div>}
      {at === 1 && <div data-testid="guide-test">
        <p>{t(sys === "windows" ? "ng.sentWin" : "ng.sent")}</p>
        <Space wrap><Button type="primary" onClick={onClose} data-testid="guide-seen">{t("ng.seen")}</Button>
          <Button onClick={() => setMissing(true)} data-testid="guide-missing">{t("ng.missing")}</Button></Space></div>}
      {at === 2 && <div data-testid="guide-system">
        <p>{t("ng.sysIntro")}</p>
        {list(sys === "windows" ? [[t("ng.win1")], [t("ng.win2")], [t("ng.win3").replace("{name}", name)]]
          : sys === "mac" ? [[t("ng.mac1").replace("{name}", name)], [t("ng.mac2")]] : [[t("ng.other").replace("{name}", name)]])}
        <Space wrap><Button type="primary" onClick={test} data-testid="guide-again">{t("ng.again")}</Button>
          <Button onClick={onClose}>{t("ng.seen")}</Button></Space></div>}
    </Modal>
  );
}
