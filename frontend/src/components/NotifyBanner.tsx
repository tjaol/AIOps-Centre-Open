import { useState } from "react";
import { Alert, Button } from "antd";
import { useI18n } from "../locales/i18n";
import type { Level } from "../features/popup";

const KEY = "aiops.notify.asked";

/** ADR-232: pop-ups are wanted but this browser does not allow them (yet). One line, until it is closed. */
export function NotifyBanner({ level, permission, enable, guide }: { level: Level; permission: string; enable: () => void; guide: () => void }) {
  const { t } = useI18n();
  const [closed, setClosed] = useState(() => { try { return localStorage.getItem(KEY); } catch { return null; } });
  if (level === "off" || (permission !== "default" && permission !== "denied") || closed === permission) return null;
  const close = () => { try { localStorage.setItem(KEY, permission); } catch { /* private mode */ } setClosed(permission); };
  return (
    <Alert type="info" showIcon banner closable onClose={close} style={{ marginBottom: 12 }} data-testid="notify-banner"
           message={permission === "denied" ? t("ng.blocked") : t("notify.ask")}
           action={permission === "default" ? <Button size="small" type="primary" onClick={enable} data-testid="notify-enable">{t("notify.enable")}</Button>
             : <Button size="small" type="primary" onClick={guide} data-testid="notify-guide-open">{t("ng.open")}</Button>} />
  );
}
