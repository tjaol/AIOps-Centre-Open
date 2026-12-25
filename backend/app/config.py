from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    database_url: str = "postgresql+psycopg://aiops:aiops@localhost:5432/aiops"
    admin_token: str = "change-me"
    # Optional read-only observer (ADR-026): may call GET endpoints and watch live events, nothing else.
    # Empty = no observer login.
    observer_token: str = ""
    # Optional named accounts (ADR-039). Off = the single admin token (and observer token) as before.
    # On = users log in with a username and password; the admin token still works as a break-glass login.
    multi_user_enabled: bool = False
    session_ttl_hours: int = 12
    # GitHub delivery (ADR-033): a fine-grained token with Contents + Pull requests write on the project
    # repositories. Used by the platform only (clone, fetch, push a task branch, open a PR); never passed
    # to agents. Empty = private GitHub repos cannot be cloned and "pull_request" delivery fails visibly.
    github_token: str = ""
    github_api_url: str = "https://api.github.com"
    # Where the platform keeps project repositories and per-run git worktrees.
    workspace_root: str = "/tmp/aiops-workspaces"
    # The user's own folders (ADR-125): docker-compose.yml binds HOST_BROWSE_DIR here in the api container
    # only; projects pick their folder under it with "Browse". Empty = off. The host path is for display.
    local_projects_root: str = ""
    local_projects_host_path: str = ""
    # "Quick start" (ADR-126): folders the platform makes itself, in the install folder's projects/
    # (docker-compose.yml binds ./projects here, api only). Stored as local_folder "projects:<name>".
    quick_projects_root: str = ""
    quick_projects_host_path: str = ""
    # ADR-201: where the platform's SSH key for the owner's machines lives ("" = projects/.aiops-machines next to
    # the quick-start folders, which only the api container mounts)
    machine_key_dir: str = ""
    # Worker tuning
    worker_poll_seconds: float = 1.0
    # The api's timed background loops: the machine booking monitor (ADR-202) and the video vision loop (ADR-209).
    # Tests turn them off (conftest): they call monitor_once / run_once themselves, and a loop waking up during a
    # slow test took the test's own video from under it (PR 133, run 49567867995, lessons 10j).
    background_loops: bool = True
    # ADR-254: how deeply the platform sleeps while nobody uses it: off / light / standard / deep (settings page).
    idle_sleep: str = "standard"
    job_lease_seconds: int = 60
    job_max_attempts: int = 3
    run_timeout_seconds: int = 1800
    # How long a tool approval waits for a human before it expires and the tool call is denied.
    tool_approval_timeout_seconds: int = 900
    # What to do when an agent is set to a real adapter (claude_code / codex) that is not usable:
    #   mock  run the Mock instead, mark the run "degraded" everywhere in the UI (never silent)
    #   block fail the run with adapter_unavailable
    real_agent_fallback: str = "mock"
    # Rolling 24h caps per real provider; 0 = no cap. When reached, new runs are not started and the
    # task is blocked with the reason (retry later). Mock usage never counts.
    # Spec §10.1(1) plan approval, simplified (ADR-023): when on, starting a task first asks the human
    # to approve who develops / reviews it and against which criteria. A task's metadata
    # `require_plan_approval` overrides this default.
    require_plan_approval: bool = False
    # ADR-130: which plan / breakdown / final approvals wait for a human.
    #   major_only  only "major versions" (rules below); the rest is approved by the platform and goes on
    #   all         every one waits in the approval inbox (the behaviour before ADR-130)
    #   none        ADR-134 "默认全过": everything passes; only a truly dangerous command waits for a person
    approval_policy: str = "none"
    major_breakdown: bool = True        # a goal's breakdown into a batch of tasks counts as major
    major_changed_files: int = 30       # a change touching at least this many files is major (0 = off)
    major_changed_lines: int = 1500     # ... or at least this many added + removed lines (0 = off)
    major_deleted_files: int = 5        # ... or deleting at least this many files (0 = off)
    # ADR-131: an agent id (e.g. claude-code-02) that approves / sends back in the human's place; "" = the human.
    # ADR-132: default "auto" = the agents settle it among themselves (one that did not write the code decides).
    approval_delegate_agent: str = "auto"
    # ADR-132: review rounds the platform adds by itself when a task runs out of them (0 = ask a person at once),
    # and rounds one "try again" from a person grants.
    auto_extra_review_cycles: int = 3
    escalation_extra_cycles: int = 3
    # ADR-140: result evaluation and self-improvement. Every finished task gets a retrospective; blocking review
    # findings become lessons that later tasks' developer / reviewer / planner are told to check first.
    learning_enabled: bool = True
    # ... an agent (the task's reviewer) also writes a short self-review and general rules from it (costs a reply)
    ai_reflection: bool = True
    # ADR-166: once a day an agent merges lessons that say the same thing and rewrites them as general rules
    # (the documents are written without it too)
    distill_ai: bool = True
    # ... and the platform's own mistakes of Dec 7, 2026 are written once as platform-wide lessons
    lesson_seed: bool = True
    # ... new tasks go to the developer with the best results on that kind of task (while it has room)
    dispatch_by_results: bool = True
    # ADR-164: the main developer (主力开发 Agent): an agent id that gets development work before the automatic
    # pick ("" = none), and the model it uses for that work ("" = the agent's own model). Projects may override.
    preferred_developer: str = ""
    preferred_developer_model: str = ""
    # ADR-171: percent of the automatic development picks that go to the main developer (100 = all of them).
    preferred_developer_share: int = 100
    # Push notifications when the human is needed (Bark / Slack / Discord / generic JSON webhook).
    notify_webhook_url: str = ""
    notify_base_url: str = "http://127.0.0.1:8080"
    # ADR-075: push the "while you were away" digest to the webhook once a day at this local time ("08:00").
    # Empty = off. DIGEST_TIMEZONE is an IANA name such as Asia/Shanghai or Europe/Paris.
    digest_push_at: str = ""
    # ADR-101: on Mondays the pushed digest covers the whole past week instead of 24 hours.
    digest_weekly_monday: bool = False
    # ADR-117: no task pushes in this window (e.g. 23:00-07:30); the morning digest tells what happened.
    push_quiet_hours: str = ""
    digest_timezone: str = "UTC"
    daily_token_limit_claude_code: int = 0
    daily_token_limit_codex: int = 0
    # Applies to reported cost only (Claude Code reports an estimate; Codex reports none).
    daily_cost_limit_usd: float = 0.0
    test_timeout_seconds: int = 300
    # ADR-135: before the platform's tests, install the project's declared Python dependencies (wheels only)
    # into a shared cache and put it on the tests' PYTHONPATH. Off = tests see only the worker's packages.
    test_install_dependencies: bool = True
    # Run the project's tests (agent-written code) inside bubblewrap:
    #   auto = when available (warns in the report otherwise); required = refuse to run without; off
    test_sandbox: str = "auto"
    # Per test run: address-space limit (0 = none) and largest file it may write.
    test_memory_mb: int = 4096
    test_max_file_mb: int = 512
    # ADR-153: delivery must work for the owner, not only in the platform's test sandbox.
    # Where the owner runs what the agents build; told to developers, reviewers and planners.
    default_target_env: str = (
        "Windows 11 with WSL2 Ubuntu 24.04 and Docker Desktop. The owner runs things as a normal (non-root) user, "
        "often from a double-click script or a scheduled task with no terminal attached. Assume nothing is "
        "installed beyond what the kickoff documents say (e.g. python3-venv, pip, build tools may be missing)."
    )
    # On: the delivery rules are in every prompt, a smoke script (scripts/smoke.sh or the project's
    # smoke_command) runs from a clean copy after the tests, and "not executed" deliveries are flagged.
    delivery_gate: bool = True
    smoke_timeout_seconds: int = 900
    # The smoke run installs from scratch like a user would, so it may reach the network (pip, apt mirrors).
    smoke_network: bool = True
    # ADR-154: a new project proves it works: own GitHub repository + CI green on the owner's machine + smoke.
    proof_ci: bool = True
    # ADR-162: a task's commit must pass the local CI agent before it is merged (projects with proof on).
    proof_gate_merge: bool = True
    # ADR-163: the second time the same platform error happens, the platform's own project gets a fix task with
    # the traceback (started by itself when that project delivers by pull request). 0 = find the project whose
    # GitHub repository is AIOps_Centre.
    self_repair: bool = True
    self_repair_project_id: int = 0
    self_repair_daily_max: int = 3   # ADR-253: fix tasks the platform makes for itself in 24 hours
    self_repair_token_budget: int = 2_000_000   # each of them; 0 = the platform's task budget only
    # Where new repositories go: a GitHub organisation, or empty for the token's own account.
    proof_github_owner: str = ""
    # How long the local CI agent may take for one run before it is handed out again.
    proof_run_timeout_minutes: int = 60
    # ADR-161: only the local CI agent decides. True also accepts a finished GitHub Actions run of the commit
    # (e.g. a self-hosted runner); off by default, because GitHub-hosted CI is what the local agent replaces.
    proof_accept_github_actions: bool = False
    # ADR-256: a GitHub repository whose workflow says it covers scripts/ci.sh is tested once, by GitHub Actions;
    # the local CI agent then only adds the Windows check. False = the agent runs everything, as before.
    proof_use_github_actions: bool = True
    # ADR-156: a red CI on the default branch starts a fix task by itself, at most this many rounds in a row
    # (reset by a green run); then the fix task waits as a draft for the owner. 0 = drafts only.
    ci_autofix_rounds: int = 3
    # Token budget of each automatic CI fix task (0 = the platform's default task budget).
    ci_autofix_token_budget: int = 1_000_000
    # ADR-180: a blocked task with nothing to deliver that nobody touched for this many hours is cancelled by the
    # periodic sweep (services/stale.py). 0 = never by age (the fact-based rules still apply).
    stale_task_hours: int = 24
    # ADR-209: video links the agents understand. Off = links stay plain text (agents may still open the page).
    video_enabled: bool = True
    # Transcribe the audio (faster-whisper on the CPU) when a video has no subtitles; model size and longest video.
    video_transcribe: bool = True
    video_whisper_model: str = "small"
    video_max_minutes: int = 90
    # yt-dlp proxy, e.g. http://host.docker.internal:7890 for a proxy on the Windows host; empty = HTTPS_PROXY
    # from .env or none.
    video_proxy: str = ""
    # Seeing the picture: keyframes per video (0 = none); which machine runs the vision model (0 = the first
    # Linux GPU machine reached over SSH, -1 = none: agents look at the keyframes themselves) and which model.
    video_frames: int = 32
    video_vision_machine: int = 0
    video_vision_model: str = "Qwen/Qwen3-VL-8B-Instruct"   # vLLM on a Linux GPU machine (Hugging Face id)
    video_vision_mac_model: str = "qwen3-vl:8b-instruct-q8_0"   # Ollama on an Apple Silicon Mac (Ollama tag)
    # ADR-219: the summarizing agent also writes a 生成提示词: a structured prompt (整体设定 → 分镜 → 一段式 →
    # 负面) for making a video like this one with a text-to-video tool.
    video_gen_prompt: bool = True
    # ADR-236: a first summary from the words alone while the picture is still being looked at; answers use it
    # instead of waiting for the picture (tasks still wait for the full one).
    video_quick_summary: bool = True
    # HF 中转 (ADR-211): the port the relay opens on the machine's loopback, and the only domains it forwards to
    # ("x.com" exactly, "*.x.com" its subdomains).
    hf_relay_port: int = 18899
    hf_relay_hosts: str = "huggingface.co,*.huggingface.co,hf.co,*.hf.co"
    # Output caps for logs/artifacts stored in the DB
    max_artifact_bytes: int = 200_000
    max_event_text_bytes: int = 8_000
    # Defaults for the settings an admin can change on the Settings page (ADR-025). The page's value,
    # once saved, wins over these.
    # Days to keep verbose run logs of finished tasks (ADR-025); 0 = keep forever.
    log_retention_days: int = 30
    # Domains a developer agent's sandboxed shell may reach (ADR-027). "*.example.com" covers subdomains.
    agent_network_allowlist: str = (
        "github.com,api.github.com,codeload.github.com,*.githubusercontent.com,"
        "api.anthropic.com,api.openai.com"
    )
    # Spec §7.2 concurrency caps on real work, on top of each agent's own max_concurrency (ADR-028).
    # Settings page can change them. 0 = no cap (the number of workers is then the only limit).
    project_max_active_runs: int = 4
    global_max_active_runs: int = 6
    # Spec §7.2 cumulative budget per task (ADR-050): real-agent tokens / reported cost over all of a
    # task's runs. A task can set its own in metadata_json.token_budget / cost_budget_usd. 0 = no budget.
    task_token_budget: int = 0
    # ADR-148 incubator: projects the platform hatches itself. 0 = no cap / no budget.
    # ADR-176: master switch, off by default. Off = no nightly idea round and no trial / iteration tasks
    # started by the loop, so the incubator spends no model usage until the owner turns it on.
    incubator_enabled: bool = False
    # ADR-186: after a merge the PC's upgrade program pulls, rebuilds and rolls back on failure. Off by default.
    auto_upgrade_enabled: bool = False
    incubator_max_active: int = 3
    incubator_project_token_budget: int = 2_000_000
    incubator_graduate_score: int = 80
    incubator_freeze_days: int = 30
    # ADR-149 daily ideas: when the nightly round starts ("" = off), the bar and the daily quota.
    incubator_ideas_at: str = "23:00"
    incubator_min_idea_score: int = 70
    incubator_daily_new: int = 1
    # ADR-150 trial loop: tasks it creates wait for the night window; rounds before a project is frozen.
    incubator_night_only: bool = True
    incubator_max_rounds: int = 6
    # The owner (6 Dec): another iteration round waits for his OK unless this is on.
    incubator_auto_iterate: bool = False
    # ADR-190: all incubated projects together may use at most this share (%) of the platform's 24-hour quota
    # (the providers' daily token limits, else the accounts' own). incubator_daily_token_cap > 0 sets the cap in
    # tokens instead; with neither, INCUBATOR_FALLBACK_TOKEN_CAP holds. 0 share and 0 cap = no total cap.
    incubator_quota_share: int = 30
    incubator_daily_token_cap: int = 0
    # ADR-182 graduation: the evidence a graduation proposal must show (plan, 毕业标准 2 and 4).
    incubator_shadow_hit_pct: int = 30
    incubator_extra_cost_pct: int = 10
    # ADR-183: 开工前预演 (the Rehearsal Desk method on the platform's own tasks). off / shadow (record only).
    rehearsal_mode: str = "off"
    # ADR-265: 先对齐，再开工: a sketch or sample and at most three questions before a bigger or unclear piece of work.
    # Nobody answered after this many minutes: the recommended answers are taken (0 = wait for the owner).
    align_first: bool = True
    align_wait_minutes: int = 30
    # ADR-266: the agent shows its first version while it goes on working, and what the result looks like.
    midway_preview: bool = True
    # A chat answer that took longer than this many seconds is pushed to the phone when it is done (0 = never).
    push_answer_after_seconds: int = 60
    # A failed agent run is retried this many times by itself before the task stays failed (ADR-072; 3 since ADR-136).
    task_auto_retries: int = 3
    # ADR-077: when an agent reports its plan or API limit, wait this long and retry (doubling each time).
    provider_limit_wait_minutes: int = 30
    provider_limit_max_tries: int = 8
    # ADR-210: when an agent hits a limit (its plan / API limit mid-run, or the platform's 24h cap at start), hand the
    # step to another agent and carry on. any = any provider (Claude <-> Codex, with that agent's own model / effort),
    # same_provider = only the other account of the same provider (ADR-078), off = wait for the limit to clear.
    limit_failover: str = "any"
    # ... and the agents the owner picked to take over, tried in this order ([] = the platform picks).
    limit_failover_agents: str = ""
    # ADR-220: hand out work by each Claude account's real plan quota (5-hour / 7-day windows), and keep this
    # percent in reserve: an account with less left takes no heavy work (development, planning) while others can.
    quota_dispatch: bool = True
    quota_reserve_pct: int = 10
    # ADR-215: the platform picks the model where a model is set to "auto".
    model_auto_profile: str = "balanced"       # saver / balanced / quality: the level each role starts from
    model_auto_role_levels: str = ""           # JSON {role: 1..4}; a role not named follows the profile
    model_auto_model_levels: str = ""          # JSON {"provider:model": 0..4}; 0 = never picked automatically
    model_auto_threshold: int = 80             # correctness (%) a model needs on a role to be trusted with it
    model_auto_min_samples: int = 5            # judged runs before a model's correctness counts
    model_auto_explore_pct: int = 10           # share of first-round runs that try the next cheaper model
    model_auto_learn: bool = True              # let the results move the pick up or down
    # ADR-216: more signals for the automatic choice, all off until the owner turns them on.
    model_auto_difficulty: bool = False        # estimate the task's difficulty before the run: hard -> one level up
    model_auto_quota_pct: int = 0              # at this share (%) of the 24h token cap, pick one level down; 0 = off
    model_auto_try_new: bool = False           # a model new to the account is tried on a few runs before it is trusted
    model_auto_weekly_report: bool = False     # every Monday: last week's models compared (and pushed, if push is on)
    task_cost_budget_usd: float = 300.0
    # Spec §12 rate limits (ADR-029). Requests per minute per client address (0 = off), and how many
    # failed logins from one address within 10 minutes lock that address out for 10 minutes.
    rate_limit_per_minute: int = 600
    auth_failure_limit: int = 20
    # Allow the demo seed endpoint
    enable_demo: bool = True
    cors_origins: str = "http://localhost:5173,http://127.0.0.1:5173"


@lru_cache
def get_settings() -> Settings:
    return Settings()
