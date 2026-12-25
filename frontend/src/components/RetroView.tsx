import { Progress, Space, Tag, Typography } from "antd";
import { Link } from "react-router-dom";
import type { Retro } from "../api/types";
import { AgentTag } from "./common";
import { useI18n } from "../locales/i18n";

type T = ReturnType<typeof useI18n>["t"];
export const catLabel = (t: T, c: string) => t(`ins.cat.${c}` as Parameters<T>[0]) || c;

/** A 0-100 goal score as a coloured ring: green when the goal was reached first time, amber with detours. */
export function ScoreRing({ score, size = 54 }: { score: number; size?: number }) {
  const color = score >= 90 ? "#3fb950" : score >= 60 ? "#d29922" : "#f85149";
  return <Progress type="circle" size={size} percent={score} strokeColor={color} format={(p) => <span style={{ fontSize: size / 3.6 }}>{p}</span>} />;
}

/** One finished task: the score, what fell short and what the platform learned. Used here and on the task page. */
export function RetroView({ retro: r, showTitle = false }: { retro: Retro; showTitle?: boolean }) {
  const { t } = useI18n();
  return (
    <Space align="start" size={12} style={{ width: "100%" }} data-testid={`retro-${r.task_id}`}>
      <ScoreRing score={r.score} />
      <div style={{ flex: 1, minWidth: 0 }}>
        {showTitle && <div><Link to={`/tasks/${r.task_id}`}>#{r.task_id} {r.title}</Link> <Tag>{catLabel(t, r.category)}</Tag>
          <AgentTag id={r.developer_agent_id} />{r.simulated && <Tag color="purple">MOCK</Tag>}</div>}
        {r.went_well.length > 0 && <div style={{ color: "#3fb950" }}>✓ {r.went_well.join(" · ")}</div>}
        {r.shortfalls.map((s) => <div key={s} style={{ color: "#d29922" }}>△ {s}</div>)}
        {r.lessons.length > 0 && <div style={{ marginTop: 4 }}><Typography.Text type="secondary">{t("ins.learned")}：</Typography.Text>
          {r.lessons.map((l) => <div key={l} style={{ paddingLeft: 12 }}>💡 {l}</div>)}</div>}
        {r.reflection_status === "pending" && <Typography.Text type="secondary">{t("ins.reflectionPending")}</Typography.Text>}
        {r.reflection && <details style={{ marginTop: 4 }}><summary style={{ cursor: "pointer", opacity: 0.8 }}>{t("ins.reflection")}</summary>
          <div style={{ whiteSpace: "pre-wrap", paddingLeft: 12 }}>{r.reflection}</div></details>}
      </div>
    </Space>
  );
}

