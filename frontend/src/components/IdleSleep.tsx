import { useMutation, useQueryClient } from "@tanstack/react-query";
import { App, Card, Segmented, Space, Tag, Typography } from "antd";
import { patch } from "../api/client";
import { useAsleep } from "../features/idle";
import { useI18n } from "../locales/i18n";
import type { EditableValue } from "./EditableSettings";

export type SleepLevel = "off" | "light" | "standard" | "deep";
const LEVELS: SleepLevel[] = ["off", "light", "standard", "deep"];

const TEXT = {
  zh: {
    title: "闲置休眠", awake: "清醒", asleep: "休眠中",
    how: "没人操作、也没有任务或回答在进行时，平台放慢自己的定时检查，少占 CPU。动一下页面、提问或有新任务，马上醒来。",
    names: { off: "关闭", light: "浅", standard: "标准", deep: "深" },
    what: {
      off: "从不休眠，一直每秒检查有没有新工作。",
      light: "闲置 15 分钟后：每 5 秒检查一次新工作，开着的页面最多晚 5 秒更新。",
      standard: "闲置 10 分钟后：每 30 秒检查一次新工作，开着的页面最多晚 15 秒更新。",
      deep: "闲置 5 分钟后：每 2 分钟检查一次新工作，开着的页面最多晚 30 秒更新；账号额度、孵化等后台检查最多晚 15 分钟。",
    },
    kept: "定时任务、每日汇报、额度恢复后续跑和 CI 结果，在每一档都照常每分钟检查。", saved: "已保存",
  },
  en: {
    title: "Sleep when idle", awake: "awake", asleep: "asleep",
    how: "When nobody is using the platform and no task or answer is in progress, it runs its own timed checks less often and uses less CPU. Moving on a page, asking something or a new task wakes it at once.",
    names: { off: "Off", light: "Light", standard: "Standard", deep: "Deep" },
    what: {
      off: "Never sleeps: looks for new work every second.",
      light: "After 15 idle minutes: looks for new work every 5 s; open pages update at most 5 s late.",
      standard: "After 10 idle minutes: looks for new work every 30 s; open pages update at most 15 s late.",
      deep: "After 5 idle minutes: looks for new work every 2 min; open pages update at most 30 s late; background checks such as account quota and the incubator run up to 15 min late.",
    },
    kept: "Scheduled tasks, the daily report, resuming after a usage limit and CI results keep their check every minute at every level.", saved: "Saved",
  },
};

/** ADR-254: how deeply the platform sleeps while nobody uses it. */
export function IdleSleepCard({ value, readOnly }: { value?: EditableValue<string>; readOnly: boolean }) {
  const { lang } = useI18n();
  const L = TEXT[lang];
  const { message } = App.useApp();
  const qc = useQueryClient();
  const asleep = useAsleep();
  const save = useMutation({
    mutationFn: (level: SleepLevel) => patch("/settings", { idle_sleep: level }),
    onSuccess: async () => { await qc.invalidateQueries({ queryKey: ["settings"] }); message.success(L.saved); },
    onError: (e: Error) => message.error(e.message),
  });
  if (!value) return null;   // a server from before ADR-254
  const level = (save.isPending ? save.variables : value.value) as SleepLevel;
  return (
    <Card size="small" title={L.title} data-testid="idle-sleep"
          extra={<Tag color={asleep ? "blue" : "green"} data-testid="idle-state">{asleep ? L.asleep : L.awake}</Tag>}>
      <Space direction="vertical" size={6} style={{ width: "100%" }}>
        <Typography.Text type="secondary" style={{ fontSize: 12 }}>{L.how}</Typography.Text>
        <Segmented value={level} disabled={readOnly || save.isPending} onChange={(v) => save.mutate(v as SleepLevel)}
                   options={LEVELS.map((k) => ({ value: k, label: <span data-testid={`idle-${k}`}>{L.names[k]}</span> }))} />
        <div data-testid="idle-what">{L.what[level] ?? ""}</div>
        <Typography.Text type="secondary" style={{ fontSize: 12 }}>{L.kept}</Typography.Text>
      </Space>
    </Card>
  );
}
