import type { Dict } from "../locales/zh";

/**
 * The words a person sees for the codes the platform stores (task state, review verdict, run status ...).
 * Every page used to print the code itself ("awaiting_approval", "changes_requested") next to Chinese text.
 * A code without a word falls back to the code, so a new state is never hidden; the code stays in the
 * element's `title` so it can still be found when talking to an agent or searching the logs.
 */
type T = (key: keyof Dict) => string;
const word = (t: T, group: string, code: string | null | undefined): string => {
  if (!code) return "—";
  const key = `${group}.${code}`;
  const text = t(key as keyof Dict);
  return text === key || text === undefined ? code : text;
};

export const stateLabel = (t: T, code?: string | null) => word(t, "st", code);
export const verdictLabel = (t: T, code?: string | null) => word(t, "vd", code);
export const severityLabel = (t: T, code?: string | null) => word(t, "sev", code);
export const runStatusLabel = (t: T, code?: string | null) => word(t, "rs", code);
export const approvalStatusLabel = (t: T, code?: string | null) => word(t, "ap", code);
export const healthLabel = (t: T, code?: string | null) => word(t, "hl", code);
export const eventLabel = (t: T, code?: string | null) => word(t, "ev", code);
export const categoryLabel = (t: T, code?: string | null) => word(t, "ap.category", code);
export const roleLabel = (t: T, code?: string | null) => word(t, "rl", code);

/**
 * Why a task is in its state, in the reader's language. The platform's older reasons are English sentences
 * written by the workflow; the ones a person meets every day are put into Chinese here, the rest are shown
 * as written (newer reasons are Chinese already). Only for display: failureHint() and search use the raw text.
 */
const REASONS: [RegExp, string][] = [
  [/^merged into (.+)$/, "已合并进 $1"],
  [/^cancelled by user$/, "你取消了这个任务"],
  [/^broken down into (\d+) tasks$/, "已拆成 $1 个任务"],
  [/^breakdown ready for review$/, "拆分方案已写好，等确认"],
  [/^review passed; waiting for human final approval$/, "评审已通过，等最终批准"],
  [/^(.+) requested changes \(cycle (\d+)\)$/, "$1 要求修改（第 $2 轮）"],
  [/^review asked for changes \(cycle (\d+)\); platform adds a round$/, "评审要求修改（第 $1 轮），平台自动加一轮"],
  [/^developer (.+) cycle (\d+)$/, "$1 开发中（第 $2 轮）"],
  [/^independent review of (.+)$/, "正在独立评审提交 $1"],
  [/^planner (.+)$/, "$1 规划中"],
  [/^planning \((.+)\)$/, "规划中（$1）"],
  [/^pull request opened: (.+)$/, "已开 Pull Request：$1"],
  [/^human requested rework: (.*)$/, "你要求返工：$1"],
  [/^approval rejected: (.*)$/, "审批没通过：$1"],
  [/^plan rejected: (.*)$/, "计划没通过：$1"],
  [/^breakdown rejected: (.*)$/, "拆分方案没通过：$1"],
  [/^escalated to human: (.*)$/, "需要你决定：$1"],
  [/^(.+) needs a human decision$/, "$1 需要你决定"],
  [/^no planner available$/, "没有能做规划的 Agent"],
  [/^independent reviewer unavailable$/, "没有能独立评审的 Agent"],
  [/^started$/, "已开始"],
  [/^resumed(?: \((.+)\))?$/, "已继续"],
  [/^retry \((.+)\)$/, "重试（$1）"],
  [/^(?:resume|retry) review$/, "继续评审"],
  [/^paused by user$/, "你暂停了这个任务"],
];
export function reasonText(reason: string | null | undefined, lang: "zh" | "en"): string {
  if (!reason) return "";
  if (lang !== "zh") return reason;
  for (const [re, to] of REASONS) if (re.test(reason)) return reason.replace(re, to);
  return reason;
}
