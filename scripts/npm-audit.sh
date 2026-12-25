#!/usr/bin/env bash
# npm audit for CI: retries only when npm's audit service did not answer (docs/lessons/README.md 10i).
#
# npm asks its bulk advisory endpoint first and, when that does not answer, falls back to the old "quick"
# endpoint, which npm is retiring and which answered 400 "Invalid package tree" for a lockfile that passed six
# minutes later (main, frontend, run 49543397739, 2026-12-15). A vulnerability report, or any other error,
# fails at once; only "audit endpoint returned an error" and network errors are tried again, after 20 s and 60 s.
#
# Usage (in frontend/): bash ../scripts/npm-audit.sh --omit=dev --audit-level=high
# AIOPS_AUDIT_DELAYS="20 60" sets the waits; the number of tries is one more than the number of waits.
set -u

delays=${AIOPS_AUDIT_DELAYS-20 60}
try=1
for wait in $delays ""; do
  out=$(npm audit ${1+"$@"} 2>&1)
  rc=$?
  printf '%s\n' "$out"
  [ "$rc" -eq 0 ] && exit 0
  case "$out" in
    *"audit endpoint returned an error"*|*"code ETIMEDOUT"*|*"code ECONNRESET"*|*"code EAI_AGAIN"*) ;;
    *) exit "$rc" ;;
  esac
  if [ -z "$wait" ]; then
    echo "npm audit: npm's audit service still did not answer after ${try} tries; this is not a finding in our packages." >&2
    exit "$rc"
  fi
  echo "npm audit: npm's audit service did not answer (try ${try}); trying again in ${wait} s." >&2
  sleep "$wait"
  try=$((try + 1))
done
