import type { Dict } from "../locales/zh";

/** What to do about a failed / blocked task, from its reason (ADR-124). First match wins; null = no advice. */
const RULES: [RegExp, keyof Dict][] = [
  [/^provider_limit|^usage_limit: (?!task #)/i, "hint.limitWait"],
  [/^usage_limit: task #/i, "hint.budget"],
  [/no developer available|independent reviewer unavailable|no planner available/i, "hint.noAgent"],
  [/no credentials|not logged in|unauthori[sz]ed|\b401\b|invalid api key|oauth/i, "hint.login"],
  [/cli not found|not installed|command not found/i, "hint.cli"],
  [/merge conflict/i, "hint.conflict"],
  [/push|pull request|delivery|github/i, "hint.delivery"],
  [/escalated to human|max_review_cycles|reviewer reported blocked/i, "hint.escalated"],
  [/tests? failed|test_report|pytest|npm test/i, "hint.tests"],
  [/timed? ?out|timeout/i, "hint.timeout"],
  [/platform error/i, "hint.platform"],
];

export function failureHint(reason: string | null | undefined): keyof Dict | null {
  if (!reason) return null;
  for (const [re, key] of RULES) if (re.test(reason)) return key;
  return null;
}
