# Spec §14.2 acceptance cases → automated tests

Every case in §14.2 of the spec, with the tests that check it. All of them run in CI on every push
(`backend` job: pytest against Postgres; `stack` job: the real containers plus `./scripts/regression.sh`).
`tests/test_unit.py::test_test_matrix_references_exist` fails if a test named here is renamed or removed.

"Mock" means the test uses the Mock agent or a protocol-accurate fake; cases marked **real** were also run
against the real service at least once (see the morning report for which).

| # | Case (§14.2) | Tests |
|---|---|---|
| 1 | Create, edit, assign a task; state survives a browser refresh | `tests/test_api.py::test_project_and_task_crud_persists`, `tests/test_workflow.py::test_plan_approval_is_superseded_by_an_edit_and_reject_returns_to_draft` |
| 2 | Scheduler assigns dynamically when no developer is given; both directions complete | `tests/test_workflow.py::test_both_directions_with_dynamic_assignment_rework_and_approval`, `tests/test_phase14_regression.py::test_all_scenarios_pass` |
| 3 | An agent never reviews its own version | `tests/test_api.py::test_cannot_assign_self_or_same_provider_review`, `tests/test_api.py::test_only_one_agent_online_blocks_instead_of_self_review` |
| 4 | `changes_requested` → the original developer fixes it → a new review run | `tests/test_workflow.py::test_both_directions_with_dynamic_assignment_rework_and_approval`, `tests/test_phase6.py::test_review_changes_show_what_changed_since_the_previous_round` |
| 5 | The reviewer has no write access to the development workspace | `tests/test_phase3_pipeline.py::test_reviewer_snapshot_is_read_only_and_has_no_git`, `tests/test_adapters.py::test_claude_reviewer_structured_output_and_read_only` (**real** Claude), `tests/test_adapters.py::test_codex_reviewer_is_read_only_and_structured`, `tests/test_phase11_acp.py::test_acp_agent_reviews_read_only` |
| 6 | A task with unfinished dependencies does not run; cycles are rejected | `tests/test_api.py::test_dependency_cycle_rejected_and_unmet_dependency_blocks_start`, `tests/test_unit.py::test_cycle_detection` |
| 7 | A killed worker is recovered or fails clearly, without repeating side effects | `tests/test_workflow.py::test_worker_crash_recovery_starts_new_run`, `tests/test_workflow.py::test_agent_crash_fails_task_visibly_and_retry_works`, `tests/test_phase19_attention.py::test_lists_what_needs_a_person` |
| 8 | Duplicate queue messages and duplicate approval POSTs do not run or deliver twice | `tests/test_workflow.py::test_duplicate_queue_message_is_ignored`, `tests/test_phase20_export.py::test_double_approve_delivers_once`, `tests/test_phase5_reliability.py::test_idempotency_key_runs_a_request_once` |
| 9 | A command does not run before its tool approval; a changed payload needs a new approval | `tests/test_phase3_pipeline.py::test_tool_approval_is_bridged_to_inbox_and_approved`, `tests/test_phase3_pipeline.py::test_denied_tool_goes_back_to_agent_and_task_continues`, `tests/test_workflow.py::test_approval_superseded_when_change_differs` |
| 10 | Cancelling in the UI reaches the runner and is recorded | `tests/test_workflow.py::test_cancel_during_run_reaches_the_agent`, `tests/test_adapters.py::test_claude_cancel_interrupts`, `tests/test_adapters.py::test_codex_cancel_interrupts_turn`, `tests/test_phase11_acp.py::test_cancel_sends_session_cancel`, `tests/test_phase12_hardening.py::test_cancel_interrupts_a_slow_model_call` |
| 11 | After a WebSocket reconnect, history is filled in by seq | `tests/test_workflow.py::test_websocket_streams_and_resumes_from_cursor`, `tests/test_workflow.py::test_events_backfill_after_seq_and_secrets_redacted` |
| 12 | Secrets never appear in the UI, ordinary logs or exports | `tests/test_unit.py::test_redaction`, `tests/test_unit.py::test_provider_credentials_from_env_are_always_redacted`, `tests/test_api.py::test_settings_view_never_returns_secrets`, `tests/test_phase20_export.py::test_export_has_the_whole_history_and_no_secrets`, `tests/test_phase11_acp.py::test_secrets_never_reach_the_agent`, `tests/test_phase7_github.py::test_token_only_for_github_https_and_never_for_agents` |
| 13 | Review keeps failing past the maximum rounds → hand over to a person, stop looping | `tests/test_workflow.py::test_max_cycles_escalates_to_human` |
| 14 | Cost / tokens shown as unknown when the provider does not report them | `tests/test_workflow.py::test_usage_reports_simulated_not_fabricated`, `tests/test_phase3_pipeline.py::test_daily_usage_trend_counts_reported_usage_only` |
| 15 | An unavailable provider falls back to Mock visibly (demo only), never silently | `tests/test_phase3_pipeline.py::test_unavailable_real_adapter_falls_back_to_mock_visibly`, `tests/test_phase3_pipeline.py::test_unavailable_real_adapter_fails_when_fallback_blocked`, `tests/test_api.py::test_real_adapters_report_unavailable_not_mock` |
| 16 | `docker compose up --build` starts the core services; README covers migrate, init, start, test, stop | CI `stack` job (`.github/workflows/ci.yml`): builds and starts the compose stack, runs `doctor.sh`, a backup/restore round trip and `./scripts/regression.sh` |

## Not covered by automated tests

- Real Codex end to end, real Claude inside the worker container, launchd autostart: need the owner's Mac and logins
  (`./scripts/smoke-real-agents.sh --approve`).
- Real GitHub push / PR, real Ollama, a real ACP agent: tested only against fakes.
