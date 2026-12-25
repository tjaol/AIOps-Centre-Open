import { dayTime } from "../features/time";
import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { App, Button, Card, Collapse, InputNumber, Select, Space, Switch, Table, Tag, Tooltip, Typography } from "antd";
import { Link } from "react-router-dom";
import { api, patch } from "../api/client";
import { roleLabel, runStatusLabel } from "../features/labels";
import { useI18n } from "../locales/i18n";
import { labeled } from "./common";
import { MarkdownView } from "./Deliverables";
import { useAgentModels } from "./AgentModels";
import { AUTO, PICK_TEXT, type AccountModel } from "./ModelPicker";
import "./modelAuto.css";

/** ADR-215: the platform picks the model ("auto"): who uses it, the rules, each model's correctness, what the
 *  platform concluded from its own picks, and the latest picks with the owner's feedback. */
type Step = { why: string; to?: number; model?: string; rate?: number; judged?: number; cycle?: number; votes?: number; run_id?: number;
  pct?: number; by?: string; files?: number; lines?: number; word?: string };
type Reason = { profile?: string; role?: string; base?: number; steps?: Step[]; explore?: boolean; note?: string;
  effort?: string; effort_auto?: { why: string[] } };
interface Metric {
  provider_id: string; model: string; role: string; runs: number; judged: number; right: number; rate: number | null;
  avg_tokens: number; cost: number; auto_runs: number; good: number; too_weak: number; too_strong: number; enough: boolean;
}
interface Conclusion {
  provider_id: string; role: string; base_model: string; model: string; kind: "up" | "down" | "keep" | "learning";
  why: string; rate: number | null; judged: number;
}
interface Recent {
  run_id: number; task_id: number; task_title: string; agent_id: string; provider_id: string; role: string;
  model: string; source: string; auto: boolean; level: number; reason: Reason; status: string; right: boolean | null;
  tokens: number; feedback: string; feedback_note: string; at: string; effort?: string;
}
export interface ModelAutoView {
  days: number;
  config: { profile: string; role_levels: Record<string, number>; role_levels_own: Record<string, number>;
    model_levels: Record<string, number>; threshold: number; min_samples: number; explore_pct: number; learn: boolean;
    /** ADR-216 */
    difficulty?: boolean; quota_pct?: number; try_new?: boolean; weekly_report?: boolean };
  profiles: Record<string, Record<string, number>>; roles: string[];
  agents: { id: string; display_name: string; provider_id: string; enabled: boolean; auto: boolean;
    effort_auto?: boolean; quota_pct?: number | null }[];
  models: Record<string, AccountModel[]>; metrics: Metric[];
  reflection: { auto_runs: number; judged: number; right: number; rate: number | null; explored: number;
    explored_right: number; explored_judged: number; feedback: Record<string, number>;
    saving: { runs: number; spent_usd: number | null; at_default_usd: number | null; saved_usd: number | null; saved_pct: number | null };
    conclusions: Conclusion[] };
  recent: Recent[];
  weekly?: { week: string; generated_at: string; report: ModelReport } | null;
}
export interface ModelReport { days: number; from: string; to: string; markdown: string; rows: unknown[]; best: Record<string, unknown> }

const TEXT = {
  zh: {
    title: "自动选模型",
    intro: "模型选成“自动选择”的 Agent，每次运行由平台从它账号的模型里挑：先按工作类型定一个档位，返工或失败了就升一档，某个更省的模型在这类工作上已经证明够用就用它。目的是少花 token 又不掉正确率。任何地方选了固定的模型，都以固定的为准。",
    who: "谁在用自动选择", on: "自动", none: "还没有 Agent 开启。打开下面的开关，或在上面 Agent 卡片的“模型”里选“自动选择”。",
    mockNote: "（Mock，不会真的调用）",
    rules: "规则（都可以自己改）", profile: "方案",
    profiles: { saver: "省：尽量用便宜的", balanced: "均衡：开发和规划用强的，其余用标准的", quality: "质量：都用强的" } as Record<string, string>,
    roleLevels: "每种工作从哪一档开始", follow: "跟方案（{n}）",
    levels: { 0: "不自动使用", 1: "1 省", 2: "2 标准", 3: "3 强", 4: "4 最强" } as Record<string, string>,
    threshold: "正确率达到多少才算够用（%）", minSamples: "至少看多少次才下结论", explore: "拿多少比例的首轮运行试更省的模型（%）",
    learn: "按结果自动升降档",
    learnHint: "关掉后只按上面的档位表选，不看正确率，也不试更省的模型。",
    more: "更多信号（默认都关）",
    difficulty: "开始前先估难度", difficultyHint: "按任务的描述（开发、规划）或改动的大小（评审、测试、修复）估：难的直接升一档，不用先失败一轮；简单的降一档。",
    quota: "24 小时额度用到多少就降一档（%，0 = 不管）", quotaHint: "要先在 Agent 卡片或设置里填了 24h Token 上限才知道用了多少。额度真用完时仍按“额度满时”的设置换 Agent 接着做。",
    tryNew: "新模型先试用", tryNewHint: "账号里新出现的模型先拿少量首轮运行试，结果够好才当正式候选；不够好就不自动用。",
    weekly: "每周一出模型对比", weeklyHint: "每周一写一份上周的对比（正确率、返工、花费、谁最划算），放在下面；开了手机推送会推一句结论。",
    effortAuto: "思考强度也自动", effortAutoHint: "默认 medium；简单的工作、测试和回答降一档；难的工作和每轮返工升一档；最高到 xhigh，不会自己用 max。",
    used: "额度已用 {p}%",
    trials: { trying: "试用中", passed: "试用通过", failed: "试用没通过" } as Record<string, string>,
    report: "模型对比", reportNow: "现在出一份（近 7 天）", reportDownload: "下载 .md", reportWeek: "{w} 的周报，{t} 生成",
    reportNone: "还没有周报。打开“每周一出模型对比”后每周一自动出，也可以点右边现在出一份。",
    effort: "思考强度",
    modelLevels: "每个模型算哪一档", guessed: "平台猜的", legacy: "旧模型", price: "价格 $/百万 token（输入 / 输出）",
    noPrice: "账号没给价格", model: "模型", level: "档位", says: "账号的说明",
    metrics: "指标：每个模型做每种工作的正确率（近 {d} 天）",
    metricsHint: "正确 = 开发 / 修复的改动第一次评审就通过；其他工作 = 运行成功。你的回馈优先于平台的判断。额度用完导致的失败不算。Mock 运行不计入。",
    role: "工作", runs: "运行", rate: "正确率", judged: "可判断", avgTokens: "平均 token", fb: "回馈（合适 / 太弱 / 太强）",
    few: "样本还不够", noData: "还没有真实运行的数据。",
    reflect: "自省：平台从自己的选择里得出的结论",
    summary: "近 {d} 天自动选了 {n} 次，其中能判断的 {j} 次里 {r} 次一次做对（{p}）。",
    explored: "试用更省的模型 {n} 次，已有结果的 {j} 次里 {r} 次做对。",
    saving: "按账号标的价格粗算：这些运行花了约 ${s}，同样的 token 用账号默认模型约 ${d}，省了约 ${v}（{p}%）。只是估算，换模型后实际用的 token 数会不同。",
    noSaving: "账号的模型列表没有标价格（Codex 不标），所以算不出省了多少钱。",
    kinds: { down: "降到更省的", up: "升到更强的", keep: "保持", learning: "还在积累数据" } as Record<string, string>,
    conclusion: "{role}：{kind} {model}",
    from: "（方案里是 {m}）",
    whys: {
      rework: "第 {cycle} 轮返工，升档", earlier_failed: "这个任务上一次运行失败，升档",
      owner_too_weak: "你对这个任务说过“太弱”，升档", owner_too_strong: "你对这个任务说过“太强”，降档",
      low_rate: "{model} 做这类工作正确率只有 {rate}（{judged} 次），升档",
      proven_cheaper: "{model} 做这类工作正确率 {rate}（{judged} 次），够用且更省",
      owner_says_strong: "你 {votes} 次反馈 {model} 用在这里太强，降一档",
      explore: "试用更省的 {model}，看它够不够用",
      difficulty_hard: "估计这个任务比较难，直接升档", difficulty_easy: "估计这个任务比较简单，降一档",
      quota: "账号 24 小时额度已用 {pct}%，降一档", trial_new: "试用账号里新出现的 {model}",
    } as Record<string, string>,
    base: "按方案从第 {n} 档开始",
    recent: "最近的选择，和你的回馈",
    recentHint: "点“合适 / 太弱 / 太强”告诉平台这次选得怎么样：它会计入正确率，也会改变这个任务下一次的选择。再点一次取消。",
    when: "时间", task: "任务", why: "为什么", result: "结果", feedback: "你的回馈",
    right: "做对了", wrong: "没做对", pending: "还没结果",
    fbs: { good: "合适", too_weak: "太弱", too_strong: "太强" } as Record<string, string>,
    fixed: "固定：", sources: { task: "任务指定", main: "主力开发的模型", agent: "Agent 的设置", default: "账号默认" } as Record<string, string>,
    defaultModel: "账号默认", saved: "已保存",
  },
  en: {
    title: "Automatic model choice",
    intro: "For an agent whose model is \"auto\", the platform picks one of its account's models for every run: a level for the kind of work first, one level up after a rework round or a failure, and a cheaper model once it has proven itself on that work. The aim is fewer tokens without losing correctness. A fixed model anywhere always wins.",
    who: "Agents on auto", on: "auto", none: "No agent uses it yet. Turn a switch on below, or pick \"Auto\" as the model on an agent's card above.",
    mockNote: "(Mock: nothing is really called)",
    rules: "Rules (all yours to change)", profile: "Profile",
    profiles: { saver: "Saver: cheap wherever possible", balanced: "Balanced: strong for development and planning", quality: "Quality: strong everywhere" } as Record<string, string>,
    roleLevels: "Starting level per kind of work", follow: "Profile ({n})",
    levels: { 0: "Never automatic", 1: "1 cheap", 2: "2 standard", 3: "3 strong", 4: "4 strongest" } as Record<string, string>,
    threshold: "Correctness needed to count as enough (%)", minSamples: "Judged runs before concluding", explore: "First-round runs that try the cheaper model (%)",
    learn: "Move levels by results",
    learnHint: "Off: only the table above is used; correctness is ignored and cheaper models are not tried.",
    more: "More signals (all off by default)",
    difficulty: "Estimate difficulty first", difficultyHint: "From the task's text (development, planning) or the size of the change (review, test, fix): hard work starts one level up instead of failing a round first; easy work one level down.",
    quota: "One level down at this share of the 24h cap (%, 0 = never)", quotaHint: "Needs a 24h token cap on the agent or in the settings. When the cap is really reached, the limit failover setting still applies.",
    tryNew: "Try new models first", tryNewHint: "A model that newly appears in the account gets a few first-round runs; it becomes a candidate only if they go well.",
    weekly: "Weekly comparison on Mondays", weeklyHint: "Every Monday last week's comparison (correctness, rework, cost, best value) is written below; one line is pushed if push is on.",
    effortAuto: "effort too", effortAutoHint: "medium by default; one step down for easy work, tests and answers; one step up for hard work and each rework round; never above xhigh.",
    used: "{p}% of the cap used",
    trials: { trying: "on trial", passed: "passed its trial", failed: "failed its trial" } as Record<string, string>,
    report: "Model comparison", reportNow: "Make one now (last 7 days)", reportDownload: "Download .md", reportWeek: "Week {w}, written {t}",
    reportNone: "No weekly report yet. Turn on the weekly comparison, or make one now.",
    effort: "Effort",
    modelLevels: "Each model's level", guessed: "guessed", legacy: "legacy", price: "Price $/Mtok (in / out)",
    noPrice: "not listed", model: "Model", level: "Level", says: "The account says",
    metrics: "Numbers: each model's correctness per kind of work (last {d} days)",
    metricsHint: "Right = a development / fix change passed its first review; other work = the run succeeded. Your feedback wins over the platform's judgement. Failures caused by a usage limit do not count. Mock runs are left out.",
    role: "Work", runs: "Runs", rate: "Correct", judged: "Judged", avgTokens: "Avg tokens", fb: "Feedback (good / weak / strong)",
    few: "too few yet", noData: "No real runs yet.",
    reflect: "Reflection: what the platform concluded from its own picks",
    summary: "{n} automatic picks in {d} days; of the {j} that can be judged, {r} were right the first time ({p}).",
    explored: "Tried the cheaper model {n} times; {r} of the {j} with a result were right.",
    saving: "Rough, at the account's listed prices: these runs cost about ${s}; the same tokens on the account's default model about ${d}; saved about ${v} ({p}%). An estimate: another model would have used a different number of tokens.",
    noSaving: "The account's list states no prices (Codex does not), so the saving cannot be estimated.",
    kinds: { down: "moved down to", up: "moved up to", keep: "stays on", learning: "still learning on" } as Record<string, string>,
    conclusion: "{role}: {kind} {model}",
    from: " (the profile says {m})",
    whys: {
      rework: "rework round {cycle}: one level up", earlier_failed: "this task's previous run failed: one level up",
      owner_too_weak: "you called it too weak on this task: up", owner_too_strong: "you called it too strong on this task: down",
      low_rate: "{model} is right only {rate} of the time on this work ({judged} runs): up",
      proven_cheaper: "{model} is right {rate} of the time on this work ({judged} runs): enough, and cheaper",
      owner_says_strong: "you said {votes} times that {model} is too strong here: one level down",
      explore: "trying the cheaper {model} to see whether it is enough",
      difficulty_hard: "the task looks hard: one level up from the start", difficulty_easy: "the task looks easy: one level down",
      quota: "{pct}% of the account's 24h cap is used: one level down", trial_new: "trying {model}, new to the account",
    } as Record<string, string>,
    base: "starts at level {n} by the profile",
    recent: "Latest picks, and your feedback",
    recentHint: "Tell the platform how a pick went: it counts in the correctness numbers and changes this task's next pick. Click again to take it back.",
    when: "When", task: "Task", why: "Why", result: "Result", feedback: "Your feedback",
    right: "right", wrong: "wrong", pending: "no result yet",
    fbs: { good: "Good", too_weak: "Too weak", too_strong: "Too strong" } as Record<string, string>,
    fixed: "Fixed: ", sources: { task: "set on the task", main: "the main developer's model", agent: "the agent's setting", default: "account default" } as Record<string, string>,
    defaultModel: "account default", saved: "Saved",
  },
};
type L = typeof TEXT.zh;
export const MODEL_AUTO_TEXT = TEXT;

const pct = (x: number | null | undefined) => (x === null || x === undefined ? "—" : `${Math.round(x * 100)}%`);
const fill = (s: string, v: Record<string, unknown>) => s.replace(/\{(\w+)\}/g, (_, k) => String(v[k] ?? ""));

/** The reason of one pick, in words. */
export function whyText(L: L, r: Recent | { auto: boolean; source: string; reason: Reason }): string {
  if (!r.auto) return L.fixed + (L.sources[r.source] ?? r.source);
  const reason = r.reason ?? {};
  if (reason.note) return reason.note;
  const parts = [fill(L.base, { n: reason.base ?? "?" })];
  for (const s of reason.steps ?? []) {
    parts.push(fill(L.whys[s.why] ?? s.why, { ...s, rate: pct(s.rate) }));
  }
  return parts.join("；");
}

export const useModelAuto = () => useQuery({
  queryKey: ["model-auto"], queryFn: () => api<ModelAutoView>("/agents/model-auto"), refetchInterval: 60_000,
});

export function ModelAuto({ readOnly }: { readOnly: boolean }) {
  const { lang, t } = useI18n();
  const L = TEXT[lang];
  const { message } = App.useApp();
  const qc = useQueryClient();
  const { data } = useModelAuto();
  const rows = useAgentModels().data?.agents ?? [];
  const refresh = () => {
    qc.invalidateQueries({ queryKey: ["model-auto"] });
    qc.invalidateQueries({ queryKey: ["agent-models"] });
    qc.invalidateQueries({ queryKey: ["agents"] });
  };
  const save = useMutation({
    mutationFn: (json: Record<string, unknown>) => patch("/settings", json),
    onSuccess: () => { message.success(L.saved); refresh(); },
    onError: (e: Error) => message.error(e.message),
  });
  const setAuto = useMutation({
    // which: the model or the thinking effort; the other one is kept as it is
    mutationFn: ({ id, on, which }: { id: string; on: boolean; which?: "effort" }) => {
      const row = rows.find((a) => a.id === id);
      return api(`/agents/${id}/model`, { method: "PUT", json: which === "effort"
        ? { model: row?.model ?? "", effort: on ? AUTO : "" }
        : { model: on ? AUTO : "", effort: row?.effort ?? "" } });
    },
    onSuccess: refresh,
    onError: (e: Error) => message.error(e.message),
  });
  const [live, setLive] = useState<ModelReport | null>(null);
  const makeReport = useMutation({
    mutationFn: () => api<ModelReport>("/agents/model-auto/report?days=7"),
    onSuccess: setLive,
    onError: (e: Error) => message.error(e.message),
  });
  const feedback = useMutation({
    mutationFn: ({ run, value }: { run: number; value: string }) =>
      api(`/agents/model-auto/feedback/${run}`, { method: "POST", json: { feedback: value } }),
    onSuccess: refresh,
    onError: (e: Error) => message.error(e.message),
  });
  if (!data) return null;
  const cfg = data.config;
  const ref = data.reflection;
  const levelOptions = (from: number) => [0, 1, 2, 3, 4].filter((n) => n >= from).map((n) => ({ value: n, label: L.levels[n] }));
  const agents = data.agents.filter((a) => a.enabled || a.auto);
  const shown = live ?? data.weekly?.report ?? null;

  const rules = (
    <div className="ma-rules" data-testid="ma-rules">
      <div className="ma-line">
        <b>{L.profile}</b>
        <Select size="small" value={cfg.profile} disabled={readOnly} popupMatchSelectWidth={false}
          onChange={(v) => save.mutate({ model_auto_profile: v })} data-testid="ma-profile" aria-label={L.profile}
          options={Object.keys(data.profiles).map((p) => ({ value: p, label: L.profiles[p] ?? p }))} />
        <Space size={4}><Switch size="small" checked={cfg.learn} disabled={readOnly} data-testid="ma-learn"
          onChange={(v) => save.mutate({ model_auto_learn: v })} aria-label={L.learn} /><span title={L.learnHint}>{L.learn}</span></Space>
      </div>
      <div className="ma-line"><b>{L.roleLevels}</b>
        {data.roles.map((role) => (
          <span key={role} className="ma-role">
            <span className="ma-role-name">{roleLabel(t, role)}</span>
            <Select size="small" disabled={readOnly} popupMatchSelectWidth={false} data-testid={`ma-role-${role}`}
              aria-label={roleLabel(t, role)} value={cfg.role_levels_own[role] ?? -1}
              onChange={(v) => {
                const next = { ...cfg.role_levels_own };
                if (v === -1) delete next[role]; else next[role] = v;
                save.mutate({ model_auto_role_levels: next });
              }}
              options={[{ value: -1, label: fill(L.follow, { n: data.profiles[cfg.profile]?.[role] ?? "?" }) }, ...levelOptions(1)]} />
          </span>))}
      </div>
      <div className="ma-line">
        {([["model_auto_threshold", L.threshold, cfg.threshold, 50, 100], ["model_auto_min_samples", L.minSamples, cfg.min_samples, 1, 50],
          ["model_auto_explore_pct", L.explore, cfg.explore_pct, 0, 50]] as const).map(([key, label, value, min, max]) => (
          <span key={key} className="ma-num">{label}
            <InputNumber size="small" min={min} max={max} defaultValue={value} key={`${key}-${value}`} disabled={readOnly}
              data-testid={`ma-${key}`} aria-label={label}
              onBlur={(e) => {
                const n = Math.round(Number(e.target.value));
                if (Number.isFinite(n) && n !== value && n >= min && n <= max) save.mutate({ [key]: n });
              }} /></span>))}
      </div>
      <div className="ma-line" data-testid="ma-more"><b>{L.more}</b>
        {([["model_auto_difficulty", L.difficulty, L.difficultyHint, cfg.difficulty], ["model_auto_try_new", L.tryNew, L.tryNewHint, cfg.try_new],
          ["model_auto_weekly_report", L.weekly, L.weeklyHint, cfg.weekly_report]] as const).map(([key, label, hint, on]) => (
          <Space key={key} size={4}><Switch size="small" checked={!!on} disabled={readOnly} data-testid={`ma-${key}`}
            onChange={(v) => save.mutate({ [key]: v })} aria-label={label} />
            <Tooltip title={hint}><span className="ma-tip">{label}</span></Tooltip></Space>))}
        <span className="ma-num"><Tooltip title={L.quotaHint}><span className="ma-tip">{L.quota}</span></Tooltip>
          <InputNumber size="small" min={0} max={99} defaultValue={cfg.quota_pct ?? 0} key={`q-${cfg.quota_pct}`} disabled={readOnly}
            data-testid="ma-model_auto_quota_pct" aria-label={L.quota}
            onBlur={(e) => {
              const n = Math.round(Number(e.target.value));
              if (Number.isFinite(n) && n !== (cfg.quota_pct ?? 0) && n >= 0 && n <= 99) save.mutate({ model_auto_quota_pct: n });
            }} /></span>
      </div>
      <b>{L.modelLevels}</b>
      {Object.entries(data.models).map(([provider, models]) => (
        <Table key={provider} size="small" pagination={false} rowKey="value" className="rt ma-models" dataSource={models}
          title={() => provider} data-testid={`ma-models-${provider}`} columns={labeled<AccountModel>([
            { title: L.model, render: (_, m) => <span><b>{m.value}</b>{m.legacy ? <Tag style={{ marginInlineStart: 6 }}>{L.legacy}</Tag> : null}
              {m.blocked ? <Tag color="red" style={{ marginInlineStart: 6 }} data-testid={`ma-blocked-${m.value}`}>{PICK_TEXT[lang].blocked[m.blocked]}</Tag> : null}
              {m.trial ? <Tag color={m.trial === "failed" ? "red" : m.trial === "passed" ? "green" : "gold"} style={{ marginInlineStart: 6 }}
                data-testid={`ma-trial-${m.value}`}>{L.trials[m.trial] ?? m.trial}</Tag> : null}</span> },
            { title: L.level, render: (_, m) => (
              <Space size={4}>
                <Select size="small" value={m.level} disabled={readOnly || Boolean(m.blocked)} popupMatchSelectWidth={false} options={levelOptions(0)}
                  data-testid={`ma-level-${provider}-${m.value}`} aria-label={`${L.level} ${m.value}`}
                  onChange={(v) => save.mutate({ model_auto_model_levels: { ...cfg.model_levels, [`${provider}:${m.value}`]: v } })} />
                {!m.level_set && m.level > 0 ? <Typography.Text type="secondary" style={{ fontSize: 12 }}>{L.guessed}</Typography.Text> : null}
              </Space>) },
            { title: L.price, render: (_, m) => m.price_in === null ? <Typography.Text type="secondary">{L.noPrice}</Typography.Text> : `$${m.price_in} / $${m.price_out}` },
            { title: L.says, dataIndex: "description" },
          ])} />))}
    </div>);

  return (
    <Card title={L.title} style={{ marginTop: 16 }} data-testid="model-auto">
      <Typography.Paragraph type="secondary">{L.intro}</Typography.Paragraph>
      <div className="ma-line" data-testid="ma-who">
        <b>{L.who}</b>
        {agents.map((a) => (
          <Space key={a.id} size={4} className="ma-agent">
            <Switch size="small" checked={a.auto} disabled={readOnly} loading={setAuto.isPending && setAuto.variables?.id === a.id}
              onChange={(on) => setAuto.mutate({ id: a.id, on })} data-testid={`ma-auto-${a.id}`} aria-label={`${L.on} ${a.id}`} />
            <span>{a.display_name}</span>
            <Tooltip title={L.effortAutoHint}>
              <Space size={4}>
                <Switch size="small" checked={!!a.effort_auto} disabled={readOnly} data-testid={`ma-effort-${a.id}`}
                  loading={setAuto.isPending && setAuto.variables?.id === a.id && setAuto.variables?.which === "effort"}
                  onChange={(on) => setAuto.mutate({ id: a.id, on, which: "effort" })} aria-label={`${L.effortAuto} ${a.id}`} />
                <Typography.Text type="secondary" style={{ fontSize: 12 }}>{L.effortAuto}</Typography.Text>
              </Space>
            </Tooltip>
            {typeof a.quota_pct === "number"
              ? <Tag color={cfg.quota_pct && a.quota_pct >= cfg.quota_pct ? "orange" : undefined} style={{ marginInlineEnd: 0 }}
                  data-testid={`ma-quota-${a.id}`}>{fill(L.used, { p: a.quota_pct })}</Tag> : null}
            {a.auto && rows.find((r) => r.id === a.id)?.adapter === "mock"
              ? <Typography.Text type="secondary" style={{ fontSize: 12 }}>{L.mockNote}</Typography.Text> : null}
          </Space>))}
      </div>
      {!agents.some((a) => a.auto) && <Typography.Paragraph type="secondary" style={{ marginTop: 4 }}>{L.none}</Typography.Paragraph>}

      <Collapse ghost size="small" className="ma-collapse" items={[{ key: "rules", label: L.rules, children: rules, forceRender: true }]} />

      <Typography.Title level={5} className="ma-h">{fill(L.metrics, { d: data.days })}</Typography.Title>
      <Typography.Paragraph type="secondary" className="ma-hint">{L.metricsHint}</Typography.Paragraph>
      <Table size="small" pagination={false} className="rt" dataSource={data.metrics} data-testid="ma-metrics"
        rowKey={(m) => `${m.provider_id}/${m.model}/${m.role}`} locale={{ emptyText: L.noData }} columns={labeled<Metric>([
          { title: L.model, render: (_, m) => <span><b>{m.model === "(default)" ? L.defaultModel : m.model}</b> <Typography.Text type="secondary" style={{ fontSize: 12 }}>{m.provider_id}</Typography.Text></span> },
          { title: L.role, render: (_, m) => roleLabel(t, m.role) },
          { title: L.runs, dataIndex: "runs" },
          { title: L.rate, render: (_, m) => (
            <span data-testid={`ma-rate-${m.model}-${m.role}`}>{pct(m.rate)}
              <Typography.Text type="secondary" style={{ fontSize: 12 }}> {m.right}/{m.judged}{m.enough ? "" : ` · ${L.few}`}</Typography.Text></span>) },
          { title: L.avgTokens, render: (_, m) => m.avg_tokens ? m.avg_tokens.toLocaleString() : "—" },
          { title: L.fb, render: (_, m) => `${m.good} / ${m.too_weak} / ${m.too_strong}` },
        ])} />

      <Typography.Title level={5} className="ma-h">{L.reflect}</Typography.Title>
      <div data-testid="ma-reflect" className="ma-reflect">
        <div>{fill(L.summary, { d: data.days, n: ref.auto_runs, j: ref.judged, r: ref.right, p: pct(ref.rate) })}</div>
        {ref.explored > 0 && <div>{fill(L.explored, { n: ref.explored, j: ref.explored_judged, r: ref.explored_right })}</div>}
        {ref.auto_runs > 0 && (ref.saving.saved_usd !== null
          ? <div data-testid="ma-saving">{fill(L.saving, { s: ref.saving.spent_usd, d: ref.saving.at_default_usd, v: ref.saving.saved_usd, p: ref.saving.saved_pct })}</div>
          : <Typography.Text type="secondary">{L.noSaving}</Typography.Text>)}
        <ul className="ma-conclusions">
          {ref.conclusions.map((c) => (
            <li key={`${c.provider_id}/${c.role}`} data-kind={c.kind} data-testid={`ma-conclusion-${c.provider_id}-${c.role}`}>
              <Typography.Text type="secondary" style={{ fontSize: 12 }}>{c.provider_id}</Typography.Text>{" "}
              {fill(L.conclusion, { role: roleLabel(t, c.role), kind: L.kinds[c.kind], model: c.model })}
              {c.model !== c.base_model ? fill(L.from, { m: c.base_model }) : ""}
              {c.judged ? <Typography.Text type="secondary"> · {L.rate} {pct(c.rate)}（{c.judged}）</Typography.Text> : null}
            </li>))}
        </ul>
      </div>

      <Typography.Title level={5} className="ma-h">{L.report}</Typography.Title>
      <div data-testid="ma-report">
        <Space size={8} wrap style={{ marginBottom: 6 }}>
          <Typography.Text type="secondary" style={{ fontSize: 12 }}>
            {live ? "" : data.weekly ? fill(L.reportWeek, { w: data.weekly.week, t: dayTime(data.weekly.generated_at) }) : L.reportNone}
          </Typography.Text>
          <Button size="small" loading={makeReport.isPending} onClick={() => makeReport.mutate()} data-testid="ma-report-now">{L.reportNow}</Button>
          {shown && <Button size="small" data-testid="ma-report-download" onClick={() => {
            const a = document.createElement("a");
            a.href = URL.createObjectURL(new Blob([shown.markdown], { type: "text/markdown" }));
            a.download = `model-report-${shown.to.slice(0, 10)}.md`;
            a.click();
            URL.revokeObjectURL(a.href);
          }}>{L.reportDownload}</Button>}
        </Space>
        {shown && <div className="ma-report-body" data-testid="ma-report-body"><MarkdownView text={shown.markdown} /></div>}
      </div>

      <Typography.Title level={5} className="ma-h">{L.recent}</Typography.Title>
      <Typography.Paragraph type="secondary" className="ma-hint">{L.recentHint}</Typography.Paragraph>
      <Table size="small" pagination={{ pageSize: 10, hideOnSinglePage: true }} className="rt" dataSource={data.recent} rowKey="run_id"
        data-testid="ma-recent" locale={{ emptyText: L.noData }} columns={labeled<Recent>([
          { title: L.when, render: (_, r) => dayTime(r.at) },
          { title: L.task, render: (_, r) => <Link to={`/runs/${r.run_id}`}>#{r.task_id} {r.task_title}</Link> },
          { title: L.role, render: (_, r) => <span>{roleLabel(t, r.role)} <Typography.Text type="secondary" style={{ fontSize: 12 }}>{r.agent_id}</Typography.Text></span> },
          { title: L.model, render: (_, r) => <span><b>{r.model || L.defaultModel}</b>{r.auto ? <Tag color="blue" style={{ marginInlineStart: 6 }}>{L.on}</Tag> : null}
            {r.effort ? <Typography.Text type="secondary" style={{ fontSize: 12 }} title={L.effort} data-testid={`ma-effort-of-${r.run_id}`}> · {r.effort}{r.reason?.effort_auto ? ` (${L.on})` : ""}</Typography.Text> : null}</span> },
          { title: L.why, render: (_, r) => <span data-testid={`ma-why-${r.run_id}`}>{whyText(L, r)}</span> },
          { title: L.result, render: (_, r) => (
            <span title={r.status} data-status={r.status}>
              {r.right === null ? (r.status === "succeeded" ? L.pending : runStatusLabel(t, r.status))
                : <Tag color={r.right ? "green" : "red"} style={{ marginInlineEnd: 0 }}>{r.right ? L.right : L.wrong}</Tag>}
            </span>) },
          { title: L.feedback, render: (_, r) => (
            <Space size={2} wrap>
              {(["good", "too_weak", "too_strong"] as const).map((f) => (
                <Button key={f} size="small" type={r.feedback === f ? "primary" : "default"} disabled={readOnly}
                  data-testid={`ma-fb-${r.run_id}-${f}`} aria-pressed={r.feedback === f}
                  onClick={() => feedback.mutate({ run: r.run_id, value: r.feedback === f ? "" : f })}>{L.fbs[f]}</Button>))}
            </Space>) },
        ])} />
    </Card>);
}
