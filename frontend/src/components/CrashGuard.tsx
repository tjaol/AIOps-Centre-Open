import { Component, type ErrorInfo, type ReactNode } from "react";
import { useQueryClient } from "@tanstack/react-query";
import { Button, Result } from "antd";
import { build, isStale, reportError } from "../features/errors";
import { useI18n } from "../locales/i18n";

const RELOADED = "aiops.reloadedFrom";

function Broken({ retry }: { retry: () => void }) {
  const { t } = useI18n();
  const qc = useQueryClient();
  // The answer that broke it is still kept in the page: ask again, or it breaks the same way.
  const again = () => { qc.removeQueries({ type: "inactive" }); retry(); };
  return (
    <div data-testid="crashed"><Result status="warning" title={t("crash.title")} subTitle={t("crash.sub")}
            extra={[<Button key="r" type="primary" onClick={() => window.location.reload()}>{t("crash.reload")}</Button>,
                    <Button key="a" onClick={again}>{t("crash.retry")}</Button>]} /></div>
  );
}

/** ADR-253: a page that breaks used to leave the whole window empty. Now the menu stays, the page says so and the error
 *  is reported. A page from before an update (its files are gone) is loaded again by itself, once. */
export class CrashGuard extends Component<{ at: string; children: ReactNode }, { broken: boolean }> {
  state = { broken: false };

  static getDerivedStateFromError() { return { broken: true }; }

  componentDidCatch(error: Error, info: ErrorInfo) {
    void reportError(error, info.componentStack ?? "").then(async () => {
      const mine = build();
      let again = true;
      try { again = sessionStorage.getItem(RELOADED) === mine; } catch { /* then it is not reloaded */ }
      if (again || !(await isStale())) return;
      sessionStorage.setItem(RELOADED, mine);
      window.location.reload();
    });
  }

  componentDidUpdate(before: { at: string }) {
    if (this.state.broken && before.at !== this.props.at) this.setState({ broken: false });   // another page may be fine
  }

  render() { return this.state.broken ? <Broken retry={() => this.setState({ broken: false })} /> : this.props.children; }
}
