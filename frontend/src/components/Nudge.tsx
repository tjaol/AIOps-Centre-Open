import { useEffect, useState } from "react";
import { App, Button, Input, Popover, Space, Tag } from "antd";
import { post } from "../api/client";
import type { TerminalDetail } from "../api/types";
import { useI18n } from "../locales/i18n";

/** ADR-221: minutes since the agent last took a step (ISO time or seconds since 1970), or 0 while it is thinking. */
export function idleMinutes(lastStepAt: string | number | null | undefined, now = Date.now()): number {
  if (lastStepAt === null || lastStepAt === undefined || lastStepAt === "") return 0;
  const ms = typeof lastStepAt === "number" ? lastStepAt * 1000 : new Date(lastStepAt).getTime();
  return Number.isFinite(ms) ? Math.max(0, Math.floor((now - ms) / 60000)) : 0;
}

/** The clock, ticking every `ms` (so "N 分钟没动" grows while the data stays the same). */
export function useNow(ms = 30000): number {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => { const id = setInterval(() => setNow(Date.now()), ms); return () => clearInterval(id); }, [ms]);
  return now;
}

/** Shown once the agent has not moved for this long. */
export const IDLE_SHOW_MINUTES = 3;

export function IdleTag({ minutes }: { minutes: number }) {
  const { t } = useI18n();
  if (minutes < IDLE_SHOW_MINUTES) return null;
  return <Tag color="gold" data-testid="nudge-idle">{t("nudge.idle").replace("{n}", String(minutes))}</Tag>;
}

/** 催一下: the agent looks at the screen again now, says what it is doing and waiting for, then goes on.
 * An optional short note goes with it ("curl 已经返回了"). */
export function NudgeButton({ sid, onDone, type = "default" }: { sid: number; onDone?: (d: TerminalDetail) => void; type?: "default" | "link" }) {
  const { t } = useI18n();
  const { message } = App.useApp();
  const [open, setOpen] = useState(false);
  const [text, setText] = useState("");
  const [busy, setBusy] = useState(false);
  const send = async () => {
    setBusy(true);
    try {
      const d = await post<TerminalDetail>(`/terminals/${sid}/nudge`, { text: text.trim() });
      message.success(t("nudge.sent"));
      setOpen(false);
      setText("");
      onDone?.(d);
    } catch (e) {
      message.error((e as Error).message, 6);
    } finally {
      setBusy(false);
    }
  };
  const body = (
    <Space direction="vertical" size={6} style={{ width: 260, maxWidth: "80vw" }}>
      <span style={{ fontSize: 12, opacity: 0.75 }}>{t("nudge.hint")}</span>
      <Input.TextArea value={text} onChange={(e) => setText(e.target.value)} autoSize={{ minRows: 1, maxRows: 4 }} maxLength={2000}
        placeholder={t("nudge.notePh")} data-testid="nudge-note"
        onKeyDown={(e) => { if (e.key === "Enter" && (e.ctrlKey || e.metaKey)) { e.preventDefault(); void send(); } }} />
      <Button type="primary" size="small" block loading={busy} onClick={() => void send()} data-testid="nudge-send">{t("nudge.send")}</Button>
    </Space>
  );
  return (
    <Popover content={body} trigger="click" open={open} onOpenChange={setOpen} placement="bottomRight">
      <Button size="small" type={type} data-testid="nudge">{t("nudge.button")}</Button>
    </Popover>
  );
}
