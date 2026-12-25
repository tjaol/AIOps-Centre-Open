# API

Base path `/api/v1`. Every endpoint except `GET /health` needs `Authorization: Bearer <ADMIN_TOKEN>`.
Interactive OpenAPI docs: `http://127.0.0.1:8000/api/v1/docs` (schema at `/api/v1/openapi.json`).
Errors return `{"detail": "...", "code": "..."}`; business-rule conflicts use HTTP 409.

| Method | Path | Notes |
|---|---|---|
| GET | `/health` | no auth; checks the DB |
| POST/GET | `/projects` | create / list |
| PATCH | `/projects/{id}` | `description`, `settings_json` (`test_command`, `delivery`: `local` or `pull_request`) |
| GET | `/projects/{id}` | |
| POST | `/tasks` | `developer_agent_id` / `reviewer_agent_id` optional (manual assignment); `depends_on`; `submit=false` keeps it a draft; `metadata_json.mock_scenario` |
| GET | `/tasks?project_id=&state=a,b` | |
| GET | `/tasks/{id}` | includes current developer/reviewer (from assignments) and dependencies |
| PATCH | `/tasks/{id}` | requires `expected_version`; only in draft/ready/blocked/failed |
| POST | `/tasks/{id}/assign` | validates different agent and different provider |
| POST | `/tasks/{id}/start` | idempotent; fills missing roles dynamically; `blocked` if no independent reviewer |
| POST | `/tasks/{id}/pause` · `/resume` | queued, rework, running, awaiting_tool_approval, reviewing. A running agent is stopped at its next safe point; resume redoes that step (409 `still_stopping` while the run is still winding down) |
| POST | `/tasks/{id}/cancel` | running runs are cancelled at the next event |
| POST | `/tasks/{id}/retry` | failed/blocked → queued |
| GET | `/tasks/{id}/runs` · `/tasks/{id}/events?after_seq=` | |
| GET | `/agents` · `/agents/{id}/health` · PATCH `/agents/{id}` | enable, capabilities, max_concurrency, allowed_projects, `adapter` (`mock` or the provider's real adapter), `config_json` (`model`, `max_turns`, `max_budget_usd`, `effort`, `base_url` (local model), `command` and `pass_env` (ACP agent), …; no secrets) |
| GET | `/runs?task_id=&status=` · `/runs/{id}` | |
| GET | `/runs/{id}/events?after_seq=` | ordered by per-task `seq` |
| GET | `/runs/{id}/artifacts` | `diff`, `test_report` |
| GET | `/reviews?task_id=&project_id=&verdict=&reviewer_agent_id=` · `/reviews/{id}` | with findings, task title and project |
| GET | `/tasks/{id}/deliverables` | files a document task wrote under `deliverables/task-<id>/` at its latest commit |
| GET | `/tasks/{id}/deliverables.zip` | all deliverable files in one zip, untruncated (≤ 50 files, ≤ 20 MB); 404 before the first development commit (ADR-044) |
| GET | `/tasks/{id}/export` | the task's whole record as one JSON file (events, runs + artifacts, reviews, approvals, usage, audit), secrets masked (ADR-046) |
| GET | `/tasks/{id}/usage` | real-agent tokens / cost over all the task's runs, and its budget (ADR-050) |
| GET | `/events/export.jsonl?project_id=&task_id=&since=&until=` | the event log as JSONL, streamed, secrets masked (ADR-051) |
| GET | `/audit/export.jsonl?since=&until=` | the audit log as JSONL; admin only (ADR-051) |
| GET | `/reviews/{id}/changes` | diff from the previous reviewed commit (or the task's base) to this one |
| GET | `/approvals?status=&task_id=` | |
| POST | `/approvals/{id}/approve` | body `{target_hash, reason}`; mismatch → 409 `target_mismatch`; changed diff → 409 `approval_superseded`; repeat → 200 |
| POST | `/approvals/{id}/reject` | body `{reason, rework}`; final+rework → new develop cycle; `tool` → only that tool call is denied (the agent gets the reason, the task continues); otherwise task cancelled |

Approval categories: `final`, `escalation`, `tool`. A `tool` approval's `snapshot` holds `tool`, `input`, `cwd`, `reason`, `risk`, `run_id`, `agent_id`; its `target_hash` covers that exact call. It expires after `TOOL_APPROVAL_TIMEOUT_SECONDS` (= denied). While it is pending the task is in `awaiting_tool_approval`.

Runs (`/tasks/{id}/runs`, `/runs/{id}`) include `adapter` (what actually executed the run), `degraded_reason` (non-empty when a real adapter was unavailable and the Mock ran instead) and `model`. Events: `run.degraded`, `run.permission_request`, `run.permission_decided`, `run.tool_decision`, `approval.expired`.
| GET | `/events?project_id=&after_id=` · `/events/cursor` | global cursor for reconnect/backfill |
| GET | `/usage?project_id=` | null tokens/cost = unknown |
| — | plan approval | `approvals.category=plan`; approving starts the task, rejecting sends it back to draft (ADR-023) |
| GET | `/settings` | non-secret settings; credentials only as set / not set; `editable` = the two values changeable in the browser |
| PATCH | `/settings` | admin: `{"log_retention_days": 45, "agent_network_allowlist": ["github.com"]}`; `null` resets to the `.env` default; 422 on bad values |
| POST | `/maintenance/log-cleanup?dry_run=true` | admin: count (or with `dry_run=false` delete) expired agent chatter (ADR-025) |
| GET | `/me` | `{"role": "admin" \| "observer"}`; observers get 403 on every non-GET request (ADR-026) |
| GET | `/usage/daily?days=14` | reported tokens/cost per UTC day and provider (Mock excluded), zero-filled |
| GET | `/attention` | what needs a person now: stale runs, failed/blocked tasks, approvals waiting > 12 h, failed jobs, unhealthy agents, degraded runs, usage ≥ 80 % of a limit (ADR-045) |
| GET | `/stats/agents?days=30` | per-agent runs, success rate, first-review pass rate, changes requested, median run seconds, reported tokens (ADR-042); days 1–365 |
| GET | `/dashboard` | counts, agents, usage, `limits_24h` (rolling 24h tokens/cost and limits per provider) |
| POST | `/demo/seed` | demo project + Task A/B (disable with `ENABLE_DEMO=false`) |
| WS | `/ws/projects/{id}?token=&after_id=` · `/ws/all` | notifications only; durable log is the DB |

Event envelope (spec §6.1): `{event_id, project_id, task_id, run_id, seq, provider, actor_role, event_type, timestamp, payload}`.

## Idempotency and rate limits (ADR-029)

- Send `Idempotency-Key: <any unique string>` with a POST / PATCH / PUT / DELETE to make it safe to
  repeat: the same key with the same body returns the first response (`Idempotent-Replay: true`),
  a different body gets 422 `idempotency_mismatch`, and while the first is still running 409
  `idempotency_in_progress`. 5xx and auth failures are not stored. Keys are kept 24 hours.
- 429 `rate_limited` with `Retry-After` when an address sends more than `RATE_LIMIT_PER_MINUTE`
  requests a minute, or after `AUTH_FAILURE_LIMIT` failed logins in 10 minutes (locked out 10 minutes).

## Goals (ADR-030)

- `POST /tasks` with `metadata_json: {"kind": "goal"}` creates a goal. `POST /tasks/{id}/start` queues a
  planner run (role `planner`, read-only); the goal then waits in `awaiting_approval` with one approval of
  category `breakdown` whose `snapshot.subtasks` lists the proposed tasks (`depends_on` = 0-based
  positions of earlier subtasks).
- Approve → the subtasks are created (`ready`, with dependencies, `metadata_json.parent_goal_id`) and the
  goal is `completed` with `metadata_json.subtask_ids`. Reject with `rework: true` and a reason → the
  planner runs again with all feedback so far. Reject without rework → the goal is cancelled.
- `TaskOut.planner_agent_id` shows who planned it.

## Accounts (ADR-039, only with `MULTI_USER_ENABLED=true`)

| Method | Path | Notes |
|---|---|---|
| GET | `/auth/config` | no token needed; `{"multi_user": bool}` |
| POST | `/auth/login` | no token needed; `{username, password}` → `{token, expires_at, user}` |
| GET | `/auth/me` · POST `/auth/logout` | who you are (role, actor); end this session |
| POST | `/auth/password` | `{current_password, new_password}` → 204; any signed-in user, own account; other sessions are signed out (ADR-043) |
| GET · POST | `/users` · PATCH `/users/{id}` | admin only: list, create (`username`, `password` ≥ 12, `role` admin/operator/observer), change role / enabled / password |

Operators may do everything except: PATCH `/agents/*`, POST `/projects`, PATCH `/projects/*`, PATCH `/settings`, POST `/maintenance/*`, POST `/demo/*`, and `/users`.

