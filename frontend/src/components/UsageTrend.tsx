import { useQuery } from "@tanstack/react-query";
import { Space, Typography } from "antd";
import { useCallback, useRef, useState } from "react";
import { api } from "../api/client";
import { useI18n } from "../locales/i18n";
import { fmtNum } from "./common";

export interface DailyUsage {
  days: number; providers: string[];
  rows: { date: string; provider: string; tokens: number; cost: number | null; records: number; talk_tokens?: number }[];
}

// Categorical slots 1 and 2 of the dataviz reference palette, dark steps (validated on #1f1f1f).
export const SERIES_COLORS: Record<string, string> = { claude_code: "#3987e5", codex: "#d95926" };
const H = 180, PAD_L = 44, PAD_B = 22, PAD_T = 8;

const compact = (n: number) => (n >= 1e6 ? `${(n / 1e6).toFixed(1)}M` : n >= 1e3 ? `${Math.round(n / 1e3)}k` : String(n));

/** Reported tokens per day and provider (Mock usage excluded), as grouped bars with a hover readout. */
export function UsageTrendChart({ data }: { data: DailyUsage }) {
  const { t } = useI18n();
  const [hover, setHover] = useState<string | null>(null);
  // Draw at the real pixel width so text and bar sizes stay constant (no viewBox scaling).
  const [W, setW] = useState(560);
  const ro = useRef<ResizeObserver | null>(null);
  const box = useCallback((el: HTMLDivElement | null) => {
    ro.current?.disconnect();
    if (!el || typeof ResizeObserver === "undefined") return;
    ro.current = new ResizeObserver(([e]) => setW(Math.max(280, Math.round(e.contentRect.width))));
    ro.current.observe(el);
  }, []);
  const dates = [...new Set(data.rows.map((r) => r.date))];
  const max = Math.max(0, ...data.rows.map((r) => r.tokens));
  if (max === 0) return <Typography.Text type="secondary" data-testid="usage-trend-empty">{t("dash.trendEmpty")}</Typography.Text>;
  const plotW = W - PAD_L, plotH = H - PAD_B - PAD_T;
  const slot = plotW / dates.length;
  const barW = Math.max(3, Math.min(14, (slot - 6) / data.providers.length - 2));
  const y = (v: number) => PAD_T + plotH - (v / max) * plotH;
  const hovered = hover ? data.rows.filter((r) => r.date === hover) : [];
  return (
    <div data-testid="usage-trend" ref={box}>
      <Space size={16} style={{ marginBottom: 4, fontSize: 12 }}>
        {data.providers.map((p) => (
          <span key={p}><span style={{ display: "inline-block", width: 10, height: 10, borderRadius: 2, background: SERIES_COLORS[p], marginRight: 6 }} />{p}</span>
        ))}
        <span style={{ color: "rgba(255,255,255,0.65)" }}>
          {hover ? `${hover}: ` + hovered.map((r) => `${r.provider} ${fmtNum(r.tokens, "0")}${r.cost != null ? ` ($${r.cost.toFixed(2)})` : ""}${r.talk_tokens ? t("dash.trendTalk").replace("{n}", fmtNum(r.talk_tokens, "0")) : ""}`).join(" · ")
                 : t("dash.trendHint")}
        </span>
      </Space>
      <svg width={W} height={H} style={{ display: "block" }} role="img" aria-label={t("dash.trend")} onMouseLeave={() => setHover(null)}>
        {[0, 0.5, 1].map((f) => (
          <g key={f}>
            <line x1={PAD_L} x2={W} y1={y(max * f)} y2={y(max * f)} stroke="rgba(255,255,255,0.08)" />
            <text x={PAD_L - 6} y={y(max * f) + 4} textAnchor="end" fontSize={10} fill="rgba(255,255,255,0.45)">{compact(Math.round(max * f))}</text>
          </g>
        ))}
        {dates.map((d, i) => {
          const x0 = PAD_L + i * slot + (slot - data.providers.length * (barW + 2)) / 2;
          return (
            <g key={d} onMouseEnter={() => setHover(d)}>
              <rect x={PAD_L + i * slot} y={PAD_T} width={slot} height={plotH} fill={hover === d ? "rgba(255,255,255,0.04)" : "transparent"} />
              {data.providers.map((p, j) => {
                const v = data.rows.find((r) => r.date === d && r.provider === p)?.tokens ?? 0;
                if (v === 0) return null;
                const top = y(v), h = Math.max(1, PAD_T + plotH - top);
                return <path key={p} fill={SERIES_COLORS[p]}
                  d={`M${x0 + j * (barW + 2)},${top + h} v${-(h - Math.min(4, h))} q0,-${Math.min(4, h)} ${Math.min(4, barW / 2)},-${Math.min(4, h)} h${barW - 2 * Math.min(4, barW / 2)} q${Math.min(4, barW / 2)},0 ${Math.min(4, barW / 2)},${Math.min(4, h)} v${h - Math.min(4, h)} z`} />;
              })}
              {(i % Math.ceil(dates.length / 7) === 0 || i === dates.length - 1) && (
                <text x={PAD_L + i * slot + slot / 2} y={H - 6} textAnchor="middle" fontSize={10} fill="rgba(255,255,255,0.45)">{d.slice(5)}</text>
              )}
            </g>
          );
        })}
        <line x1={PAD_L} x2={W} y1={PAD_T + plotH} y2={PAD_T + plotH} stroke="rgba(255,255,255,0.25)" />
      </svg>
    </div>
  );
}

export function UsageTrend() {
  const { data } = useQuery({ queryKey: ["usage-daily"], queryFn: () => api<DailyUsage>("/usage/daily?days=14") });
  return data?.rows ? <UsageTrendChart data={data} /> : null;   // an answer without rows must not take the whole overview down
}
