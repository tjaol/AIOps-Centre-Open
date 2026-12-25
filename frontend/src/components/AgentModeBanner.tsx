import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { Alert } from "antd";
import { Link } from "react-router-dom";
import { api } from "../api/client";
import type { Agent } from "../api/types";
import { useI18n } from "../locales/i18n";

export type AgentMode = "all_mock" | "degraded" | "mixed" | "real";

/** What the banner says about how agents run right now. Mock is never hidden. */
export function agentMode(agents: Pick<Agent, "adapter" | "health" | "enabled">[]): AgentMode {
  const enabled = agents.filter((a) => a.enabled);
  if (enabled.length === 0 || enabled.every((a) => a.adapter === "mock")) return "all_mock";
  if (enabled.some((a) => a.adapter !== "mock" && (a.health === "degraded" || a.health === "unhealthy"))) return "degraded";
  if (enabled.some((a) => a.adapter === "mock")) return "mixed";
  return "real";
}

export function AgentModeBanner() {
  const { t } = useI18n();
  const { data } = useQuery({ queryKey: ["agents"], queryFn: () => api<Agent[]>("/agents") });
  // On phones the notice is cut to two lines (it sits on top of every page); a tap shows all of it.
  const [open, setOpen] = useState(false);
  if (!data) return null;
  const mode = agentMode(data);
  if (mode === "real") return null;
  const type = mode === "degraded" ? "warning" : "info";
  return (
    <Alert type={type} showIcon banner className={`aiops-modebar${open ? " open" : ""}`} onClick={() => setOpen(true)}
           data-testid="agent-mode-banner"
           message={<>{t(`mode.${mode}` as const)} <Link to="/agents">{t("nav.agents")}</Link></>} />
  );
}
