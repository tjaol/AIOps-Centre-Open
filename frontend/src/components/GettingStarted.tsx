import { Typography } from "antd";
import { useState } from "react";
import { Link } from "react-router-dom";
import type { Dashboard } from "../api/types";
import { useI18n } from "../locales/i18n";
import { openSelfCheck, SELFCHECK_DONE } from "./SelfCheck";

type T = ReturnType<typeof useI18n>["t"];
const HIDDEN = "aiops.gettingStarted.hidden";
const FOLDED = "aiops.gettingStarted.folded";
const save = (key: string, on: boolean) => { try { localStorage.setItem(key, on ? "1" : "0"); } catch { /* ignore */ } };
const LOGIN: Record<string, string> = { claude_code: "claude", codex: "codex" };

const read = (key: string) => { try { return localStorage.getItem(key); } catch { return null; } };

export interface Step { key: string; done: boolean }

/** The first-use steps (ADR-128), each done or not, from what the overview already knows. */
export function gettingStartedSteps(data: Pick<Dashboard, "agents" | "projects" | "task_states">, checked: boolean): Step[] {
  const real = data.agents.filter((a) => a.enabled && a.adapter !== "mock" && a.health === "healthy");
  const providers = new Set(real.map((a) => a.provider_id));
  const tasks = Object.values(data.task_states ?? {}).reduce((s, v) => s + (Number(v) || 0), 0);
  return [
    { key: "agents", done: providers.has("claude_code") && providers.has("codex") },
    { key: "project", done: Number(data.projects) > 0 },
    { key: "command", done: tasks > 0 },
    { key: "selfcheck", done: checked },
  ];
}

function Cmd({ text }: { text: string }) {
  return <Typography.Text code copyable={{ text }} className="cc-gs-cmd">{text}</Typography.Text>;
}

/** Shown on the overview until the platform is set up: what to do next, in order, one click away. */
export function GettingStarted({ data }: { data: Dashboard }) {
  const { t } = useI18n();
  const [hidden, setHidden] = useState(() => read(HIDDEN) === "1");
  // Folded for now (the owner, 6 Dec): only the title line stays, with the next step; one click opens it again.
  const [folded, setFolded] = useState(() => (read(FOLDED) ?? (window.innerWidth < 768 ? "1" : "0")) === "1");
  const fold = (on: boolean) => { save(FOLDED, on); setFolded(on); };
  const steps = gettingStartedSteps(data, !!read(SELFCHECK_DONE));
  if (hidden || steps.every((s) => s.done)) return null;
  const next = steps.find((s) => !s.done)?.key;
  const enabled = data.agents.filter((a) => a.enabled && LOGIN[a.provider_id]);
  const hide = () => { save(HIDDEN, true); setHidden(true); };
  const body: Record<string, React.ReactNode> = {
    agents: (
      <>
        <div>{t("gs.agents.hint1")}</div>
        <div className="cc-gs-cmds">
          <Cmd text="./scripts/agent-login.sh claude" /><Cmd text="./scripts/agent-login.sh codex" />
        </div>
        <div>{t("gs.agents.hint2")} <Link to="/agents">{t("nav.agents")} ›</Link></div>
        <div className="cc-gs-agents" data-testid="gs-agent-chips">
          {enabled.map((a) => {
            const st = a.adapter === "mock" ? "mock" : a.health === "healthy" ? "ok" : "bad";
            return <span key={a.id} className={`cc-gs-chip ${st}`}>{a.id} · {t(`gs.agent.${st}` as Parameters<T>[0])}</span>;
          })}
        </div>
      </>
    ),
    project: <>{t("gs.project.hint")} <Link to="/projects">{t("nav.projects")} ›</Link></>,
    command: <>{t("gs.command.hint")}</>,
    selfcheck: <>{t("gs.selfcheck.hint")} <a onClick={() => openSelfCheck()} data-testid="gs-open-selfcheck">{t("sc.button")} ›</a></>,
  };
  return (
    <section className={`cc-gs ${folded ? "folded" : ""}`} data-testid="getting-started">
      <div className="cc-gs-head">
        <b>{t("gs.title")}</b>
        <span className="cc-gs-count">{steps.filter((s) => s.done).length}/{steps.length}</span>
        {folded && next && <button type="button" className="cc-gs-nextline" onClick={() => fold(false)} data-testid="gs-next">
          {t("gs.nextStep")}{t(`gs.${next}` as Parameters<T>[0])}</button>}
        <span className="cc-gs-actions">
          <button type="button" className="cc-gs-hide" onClick={() => fold(!folded)} aria-expanded={!folded} data-testid="gs-fold">
            {folded ? `${t("gs.unfold")} ▾` : `${t("gs.fold")} ▴`}</button>
          <button type="button" className="cc-gs-hide" onClick={hide} data-testid="gs-hide">{t("gs.hide")}</button>
        </span>
      </div>
      {!folded && <ol className="cc-gs-steps">
        {steps.map((s, i) => (
          <li key={s.key} data-testid={`gs-${s.key}`} className={s.done ? "done" : s.key === next ? "next" : ""}>
            <span className="cc-gs-mark">{s.done ? "✓" : i + 1}</span>
            <div>
              <div className="cc-gs-title">{t(`gs.${s.key}` as Parameters<T>[0])}{s.done && <small> · {t("gs.done")}</small>}</div>
              {s.key === next && <div className="cc-gs-body">{body[s.key]}</div>}
            </div>
          </li>))}
      </ol>}
    </section>
  );
}
