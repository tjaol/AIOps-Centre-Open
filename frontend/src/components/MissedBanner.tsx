import { useState } from "react";
import { Link } from "react-router-dom";
import { useMissed } from "../features/missed";
import { day, dayTime, hhmm } from "../features/time";
import { useI18n } from "../locales/i18n";

const FIRST = 3;
const ICON = { problem: "▲", approval: "●", done: "✓" } as const;

/** ADR-259: the pop-ups nobody looked at, first thing on the overview (inside .cc, so the big screen has it too). */
export function MissedBanner() {
  const { t } = useI18n();
  const { items, close } = useMissed(t);
  const [all, setAll] = useState(false);
  if (!items.length) return null;
  const shown = all ? items : items.slice(0, FIRST);
  return (
    <section className={`cc-missed ${items.some((m) => m.kind === "problem") ? "bad" : items.some((m) => m.kind === "approval") ? "" : "calm"}`}
             role="alert" data-testid="missed-banner">
      <div className="cc-missed-h"><b>🔔 {t("missed.title").replace("{n}", String(items.length))}</b>
        <button type="button" onClick={() => close(items)} data-testid="missed-close-all">{t("missed.closeAll")}</button></div>
      {shown.map((m) => (
        <div key={m.key} className={`cc-missed-row ${m.kind}`} data-testid="missed-item">
          <Link to={m.url} onClick={() => close([m])}>
            <span className="cc-missed-k">{ICON[m.kind]} {m.title}</span>
            <span className="cc-missed-b" title={m.body}>{m.body}</span>
            <time title={dayTime(m.at)}>{day(m.at) === day(Date.now()) ? hhmm(m.at) : dayTime(m.at)}</time>
            <span className="cc-missed-go">{t("missed.go")} ›</span>
          </Link>
          <button type="button" aria-label={t("missed.close")} title={t("missed.close")} onClick={() => close([m])} data-testid="missed-close">×</button>
        </div>))}
      {items.length > FIRST && <button type="button" className="cc-missed-more" onClick={() => setAll(!all)} data-testid="missed-more">
        {all ? t("missed.less") : t("missed.more").replace("{n}", String(items.length - FIRST))}</button>}
    </section>
  );
}
