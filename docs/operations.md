# Operations (macOS first)

## Start / stop
- First run on a new Mac: `./scripts/first-run.sh` (start + self-check + Mock regression, then the real-agent smoke test once both agents are logged in; stops with the reason and next step in Chinese; log in `logs/`, without the token).
- Start: double-click `启动 AI Ops Centre.command` in Finder, or `./scripts/start.sh` (creates `.env` with a random token and free ports on first run, builds only what changed, starts, waits until healthy, opens the browser and copies the token to the clipboard on the Mac). ADR-055.
- Speed check: `./scripts/bench.sh` (API p50/p95, Start -> worker running, Mock task end to end; Mock only).
- Stop: `./scripts/stop.sh` (data kept in the Docker volumes, see "数据安全").
- Status: `docker compose ps`; logs: `docker compose logs -f api worker`.
- All containers use `restart: unless-stopped`, so after the Mac reboots they come back as soon as Docker Desktop / OrbStack starts. Enable "Start Docker Desktop when you sign in" (or OrbStack "Start at login").

## 数据安全（重建不丢数据）

所有数据都在 4 个 Docker 卷里，跟镜像和容器无关，所以 `docker compose up -d --build`、`./scripts/start.sh`、
重启电脑、`docker compose down` 都**不会**丢数据：

| 数据 | 放在哪里 |
|---|---|
| 数据库（项目、任务、运行记录、审批…） | 卷 `aiops-centre_pgdata` |
| 项目仓库克隆和工作区 | 卷 `aiops-centre_workspaces` |
| Codex 登录（设备码登录后的 `auth.json`） | 卷 `aiops-centre_codex-home` |
| Claude Code 会话文件 | 卷 `aiops-centre_claude-home` |
| 登录口令、Claude Token、API Key | 仓库目录里的 `.env`（构建不会改它） |

保护措施：
- **卷是外部卷**（`docker-compose.yml` 里 `external: true`）：compose 不会创建也不会删除它们，
  连 `docker compose down -v` 也删不掉。新装时 `./scripts/start.sh` / `scripts\rebuild.ps1` 会先创建
  （`./scripts/volumes.sh ensure`），卷名和以前 compose 自动起的名字一样，老安装不用迁移。
- **每天自动备份数据库**：`db-backup` 容器每 `BACKUP_INTERVAL_HOURS`（默认 24）小时 `pg_dump` 一次到
  `backups/auto/db-<UTC 时间>-auto.dump`，保留最新 `BACKUP_AUTO_KEEP`（默认 14）份。电脑睡眠错过了，
  醒来 10 分钟内补做。Windows / Mac / Linux 一样，不需要计划任务。
- **重建前自动备份**：`./scripts/start.sh`（Git Bash / Mac）和 `.\scripts\rebuild.ps1`（PowerShell）
  在构建前先做一份 `…-pre-rebuild.dump`（保留 `BACKUP_PRE_REBUILD_KEEP`，默认 10 份）；备份失败就不构建。
  所以更新时请用这两个脚本，不要直接敲 `docker compose up -d --build`（直接敲也不丢数据，只是少一份备份）。
- 完整备份（数据库 + 工作区，可选登录）：`./scripts/backup.sh [--with-logins]` → `backups/<时间>/`。

恢复：
- 只恢复数据库：`./scripts/restore.sh backups/auto/<文件>.dump --yes`，
  PowerShell：`.\scripts\restore-db.ps1`（列出备份）→ `.\scripts\restore-db.ps1 <文件名> -Yes`。
- 完整恢复：`./scripts/restore.sh backups/<时间> --yes`。

**会删数据的操作（不要用）**：`make reset`（会让你输入 DELETE 确认）、`docker volume rm aiops-centre_…`、
`docker volume prune -a` / `docker system prune --volumes`，以及 Docker Desktop 里的
“Troubleshoot → Clean / Purge data” 和 “Reset to factory defaults”、卸载 Docker Desktop。
`backups/` 在仓库目录里（已在 `.gitignore`），不受这些操作影响；想更保险就把它定期复制到网盘。
查看卷：`./scripts/volumes.sh status`。

## 安全重建：不打断正在跑的业务（ADR-206）

平台在用的时候更新，双击安装文件夹里的 `安全重建.cmd`（`scripts\safe-rebuild.ps1`）：

0. **拉取最新代码**（ADR-237）：不用先 `git pull`。只快进到 GitHub 的 main，窗口里列出新提交。断网、不在 main 分支、main 上有自己的提交、
   本地改动和新代码冲突时，说明原因和怎么办，然后停下：不用旧代码重建，平台照常运行。
   不想拉取、就用电脑上现有的代码重建：`安全重建.cmd -NoPull`。
   **先等测试**（ADR-256）：电脑上正在跑 CI 就先等它跑完，平台这时照常工作。最多等 40 分钟（`-WaitCiMinutes`），到时间照常重建。
1. **等空闲**：平台进入“等待重建”，每个页面顶部有黄色横幅。新的任务、提问、头脑风暴发言、算力机器上的任务阶段都先排队；
   正在做的做完。等的是：在跑的 Agent 任务、正在写的回答 / 发言、终端里在做事的 Agent、有人开着的终端、机器的预约时间。
   窗口里会列出在等什么。默认最多等 60 分钟（`安全重建.cmd -WaitMinutes 180` 等更久），到时间还没空就不重建，什么都不动。
   横幅上的“取消等待”（管理员）立即恢复，脚本看到后放弃这次重建。脚本被关掉也没关系：等待会自己过期（最长 90 分钟）。
2. **备份数据库**到 `backups\auto\db-<时间>-pre-rebuild.dump`，失败就不重建。
3. **先构建新镜像**，旧版本照常服务；构建失败就停在这里，旧版本不受影响。原来的镜像另存为 `aiops-centre-backend:rollback` / `aiops-centre-web:rollback`。
4. **切换**（`docker compose up -d --no-build`），只有这一步会停机，通常不到一分钟。
5. **自查**：接口、数据库迁移是否到最新、切换后有没有 worker 报到、网页能不能打开、几个服务是否都在运行。
6. **没通过就退回**上一版镜像。只有这次跑了数据库迁移，才恢复重建前的备份，恢复前先把当时的数据库另存为 `…-rollback-saved.dump`，切换后写进去的东西不会丢。

结果在设置页“安全重建”卡片和手机推送里；日志 `%LOCALAPPDATA%\AIOps\safe-rebuild.log`。退出码：0 完成，1 构建 / 备份失败（没切换），2 没等到空闲（没重建），3 自查没过已退回，4 退回也没成功，5 没拉到最新代码（没重建）。
`rebuild.ps1` / `start.sh` 照常能用（不等、不退回），平台没在运行时 `安全重建.cmd` 也直接用它。
第一次用时，正在运行的旧版本还不认识“等待重建”：脚本只能查数据库里有没有任务 / 回答在跑，挡不住新开始的活；从第二次起完整生效。

## 合并后自动升级（ADR-186，默认关）

- **装一次**：在安装文件夹双击 `自动升级.cmd`。它建一个 Windows 计划任务 `AIOps-auto-upgrade`，每 10 分钟在后台（不开窗口）运行 `scripts\auto-upgrade.ps1 -Once`。
- **打开**：面板“设置”页的“自动升级”开关（`auto_upgrade_enabled`，默认关）。关着时程序只上报看到的版本，什么都不改。
- **什么时候升级**：电脑上的代码落后 main、没有本地改动（不在 main 分支或有自己的提交也算）、这个版本没失败过、没有 Agent 任务在运行（一直忙超过 6 小时就照升，被打断的任务自动重做）。
- **怎么升级**：`git merge --ff-only origin/main` → `rebuild.ps1`（先备份数据库）→ 检查 `/api/v1/health`。没通过就 `git reset --keep` 回原版本、`rebuild.ps1 -SkipBackup`、`restore-db.ps1` 恢复这次的重建前备份。结果推送到手机，设置页能看到记录和日志。
- **日志**：`自动升级.cmd -Log`（`%LOCALAPPDATA%\AIOps\auto-upgrade.log`）；卸载：`自动升级.cmd -Uninstall`。
- 程序用自己的令牌 `projects\.aiops-upgrader.json`（平台启动时写），只能问“能不能升级”和交结果。

## 快速开始：只上传一个 handoff（ADR-126）

项目页点“上传 handoff 快速开始”，选一个 handoff 的 .md 文件就行，什么都不用填：
- 项目名取自 handoff 的第一个标题（去掉开头的“Handoff：”），没有标题就用文件名；重名时自动加 (2)。
- 在安装目录的 `projects\<项目名>` 下建项目文件夹（例如 `C:\Users\你\Desktop\AIOpsCentre\projects\预演台`），放入 handoff，
  代码同步到其中 `code\`。之后放进这个文件夹的需求、规划、ppt 会自动读进来。
- 立刻开始一个“目标”：规划 Agent 读 handoff，拆出第一批任务，出现在审批箱，你批准后开工。
- 缺需求文档只提示，不阻止开始。仓库是自动生成的本地仓库，之后可在“编辑”里改成 GitHub 仓库（还没有任务时）。

## 项目文件夹和 kickoff 资料（ADR-125）

先在电脑上为项目建一个文件夹，放好 kickoff 资料：handoff（交接说明）、需求、开发规划、执行步骤（md / txt），
概念讲述（pptx），也可以放 docx 或 pdf。然后新建项目时点“项目文件夹 → 浏览…”，选中这个文件夹。

- **浏览范围**：`.env` 里的 `HOST_BROWSE_DIR`，`start.sh` / `rebuild.ps1` 会自动设成你的用户目录（如 `C:\Users\你`）。
  想选 D 盘等其他位置，就改成 `HOST_BROWSE_DIR=D:\`，再运行 `.\scripts\rebuild.ps1`。`.ssh`、`AppData` 等隐藏和系统文件夹不显示。
- **只有面板后台（api 容器）能看到这些文件夹**；跑 Agent 的 worker 看不到你的用户目录，Agent 只拿到资料的副本。
- **资料**：平台把每份资料转成文字，Agent 每次运行时都能在工作目录的 `aiops-kickoff/` 下看到（不会提交进代码），
  提示词里也会直接引用 handoff 和需求。资料改了以后，后台大约 15 秒内会重新读取；也可以在项目页点“同步”。
  项目页展开一行能看到读到的资料清单。缺 handoff 或需求时会提醒（按文件名识别：handoff/交接、需求/requirements）。
- **代码**：平台把默认分支同步到这个文件夹下的 `code\` 子目录，每次合并后会自动更新。你在 `code\` 里改过的文件、
  切换过的分支或自己的提交都不会被覆盖，同步会跳过并说明原因。要让 Agent 改代码，还是新建任务。
- 已有项目可以在“编辑”里补选文件夹。删除项目不会删除这个文件夹。

## 交付开箱即用（ADR-153）

- 开关在“成效与经验”页：**交付必须开箱即用**（默认开），下面一行是**目标环境**（默认 Windows 11 + WSL2 Ubuntu 24.04，普通用户，无终端）。项目“编辑”里可以给单个项目写自己的目标环境和冒烟命令。
- 项目代码里有 `scripts/smoke.sh` 时（规划会让最后一个子任务写它），平台在测试通过后用干净副本、无终端地跑一遍：从零安装、跑第一步。失败就当测试失败，自动返工。结果在任务的测试报告最后一段。
- 交付文档写着“未执行/未联调/NOT EXECUTED”时，最终审批卡会标红，并且一定要人来批。

## Windows 实机验收（ADR-187）

- 项目里有 `scripts/smoke-windows.ps1` 时，本机 CI 代理在 `scripts/ci.sh` 通过后，用 Windows PowerShell 在 `%TEMP%` 的干净副本里运行它；没通过就算 CI 失败（exit 5），不合并，日志里有 Windows 的输出。
- 平台自己的 `scripts/smoke-windows.ps1` 用 5.1 的解析器检查所有 `scripts\*.ps1` 和 .cmd 入口，不运行它们。手动跑：`powershell -ExecutionPolicy Bypass -File scripts\smoke-windows.ps1`。

## 新项目自证能用（ADR-154）

- 规则：新项目要有自己的 GitHub 仓库、CI 在你电脑上跑绿、smoke 跑通，才算“自证能用”；没自证的项目孵化器不让进“试用”和“毕业候选”。项目页“自证”一列和展开后的面板显示进度和原因。
- 一次性准备：
  1. GitHub → Settings → Developer settings → Fine-grained tokens → Generate new token。Repository access 选 **All repositories**；权限 **Administration、Contents、Workflows、Commit statuses** 设 Read and write，**Actions** 设 Read。
  2. 把它写进安装目录 `.env` 的 `GITHUB_TOKEN=`，然后用 `rebuild.ps1` 重启平台（数据不受影响）。
  3. 双击安装目录里的 **本机CI.cmd**。它先检查 WSL 里的 git / python3-venv（缺了用 root 自动装，不用密码），然后在后台启动本机 CI（不开窗口，ADR-174），以后每次登录 Windows 也自动在后台启动；每 20 秒看一次有没有排队的 CI，用普通用户跑。看日志 `本机CI.cmd --log`（日志在 `%LOCALAPPDATA%\AIOps\local-ci.log`），停止 `本机CI.cmd --stop`，想像以前一样开着窗口跑用 `本机CI.cmd --foreground`，取消自启 `本机CI.cmd --no-autostart`，只检查连接 `本机CI.cmd --check`。
- 老项目默认不参加；在项目页展开后点“开启自证”才会给它建仓库、加 `scripts/ci.sh`。
- CI 挂了：项目里会多一个“修复 CI”草稿任务（带日志），手机会收到推送；装好缺的东西后可以点“重跑 CI”。
- 已有 self-hosted runner（或 其他 runner 工具）跑通仓库里的 `aiops-ci` workflow 也算数；没开跑的 Actions（计费问题）不算失败。

## 孵化：毕业、额度、月报、开工前预演（ADR-182/183/190）

- **孵化总额度**：孵化页右上角“孵化额度 24h 已用 / 上限”。上限 = 平台 24 小时额度 × `incubator_quota_share`（默认 30%）；平台额度取设置里的用量上限，没设就取 Agent 账号自己的每日上限，都没设按 300 万 Token 算。`incubator_daily_token_cap` > 0 时用这个固定数。到上限时孵化项目的任务先停（卡片写“孵化总额度到上限，晚点自动继续”），24 小时内用量回落后自动继续；主平台自己的任务不受影响。
- **毕业**：项目进“毕业候选”时手机收到推送。卡片里有四条毕业标准（稳定、有用、合得进去、划算），每条写着查了什么。“写毕业提案”开一个文档任务，Agent 按 `docs/templates/graduation-proposal.md` 写，评审扮反方；自动孵化开着时平台自己开。四条都满足再推送一次。点“批准并入主平台”才会在平台自己的项目里开任务：做成默认关闭的开关，交付是 PR，合并还是你点。那个任务完成后才能标“已毕业”。
- **成本看板 / 月度回顾**：孵化页的两个标签。月报每月 1 号上午推送上个月的，也可以随时选月份看、下载 Markdown。
- **归档与复活**：冻结 / 归档的卡片上有“复活”，可以同时调高预算。归档不删任何数据。
- **开工前预演**（预演台的方法）：孵化页“开工前预演”标签，默认“关”。切到“影子模式”后，每个新开始的任务先按三问和经验库预演一次，只记录、不影响任务、不花 Token；任务结束后算命中率。预演台项目卡片的“对应平台模块”选“开工前预演”，毕业标准就用这里的命中率和成本。

## 算力：接入自己的电脑，网页终端（ADR-201）

1. 先打开手机访问（Tailscale），这样别的机器能通过 `https://<电脑>.<tailnet>.ts.net` 找到平台。
2. 「算力」页 →「添加机器」→ 选系统和接法（SSH 或小代理；Windows 只有 SSH）→「生成接入命令」。
3. 在那台机器上粘贴运行（Windows：以管理员身份运行的 PowerShell；Mac / Linux：终端里用平时的用户，不要 sudo）。接好后机器自动出现在页面上。
4. 「打开终端」：你可以直接用；写目标点「让 Agent 做」，它一条一条敲命令；随时「接管」/「交还给 Agent」；选中输出点「引用选中，问 Agent」。
- 小代理状态：`~/.aiops-machine-agent/status.sh`；卸载（Mac）：`launchctl bootout gui/$(id -u)/com.aiops.machine-agent` 后删 `~/.aiops-machine-agent`。
- 平台的 SSH 私钥在安装目录 `projects/.aiops-machines/`，别提交、别外发；删掉它平台会生成新的，之后要在每台 SSH 机器上重新跑一次接入命令。
- Mac 睡眠时连不上：系统设置里设成接电源时不睡眠。

## Auto-start with launchd (optional)
All containers already use `restart: unless-stopped`, so they come back whenever Docker starts. To also
start Docker (Docker Desktop or OrbStack) and the stack at every login, even after `docker compose down`:

```bash
./scripts/install-autostart.sh install     # writes ~/Library/LaunchAgents/com.aiops.centre.plist and loads it
./scripts/install-autostart.sh status
./scripts/install-autostart.sh uninstall
```
Log: `~/Library/Logs/aiops-centre.log`. Not yet tested on a real Mac.

## Scheduled backup and watchdog (optional, ADR-047)

```bash
./scripts/install-schedule.sh install            # backup daily 03:30 + watchdog every 10 min
./scripts/install-schedule.sh install --backup-at 02:00 --every 5
./scripts/install-schedule.sh install --no-backup # watchdog only
./scripts/install-schedule.sh status | uninstall
./scripts/watchdog.sh                            # one pass by hand
```

The watchdog runs on the Mac, outside the containers, so it can still report when Docker, the api or all
workers are down. When the platform is up it pushes the problems from the dashboard's "needs attention"
(stuck runs, failed tasks, failed jobs, unhealthy agents, usage at the limit). Pushes go to
`NOTIFY_WEBHOOK_URL`; a problem that stays is pushed again after 6 hours. Logs:
`~/Library/Logs/aiops-backup.log`, `~/Library/Logs/aiops-watchdog.log`. The Mac must be awake: launchd
runs a missed calendar job once when the Mac wakes.

## Health check
`./scripts/doctor.sh` checks Docker, `.env`, services, the worker sandboxes and both agent logins, and says
what to do for anything that fails. `./scripts/smoke-real-agents.sh` runs two small real tasks
(Claude→Codex and Codex→Claude) in a new demo project and prints PASS/FAIL.

## Database
- Migrations run automatically when the `api` container starts (`alembic upgrade head`). Manually: `docker compose run --rm api migrate`.
- Backup / restore: see "数据安全" above (automatic daily and pre-rebuild dumps in `backups/auto`).
- Reset everything (irreversible): `make reset` (asks you to type DELETE; removes the DB, workspace and login volumes together; they must stay in sync).

## Failure drills (ADR-059)
`./scripts/drill.sh` (about 3 minutes, Mock agents only) kills every worker in the middle of a run, restarts
Postgres while a task runs, and stops and starts the whole stack while a task waits for approval, then checks
that each task recovers and is merged. Run one with `./scripts/drill.sh worker_kill` (or `db_restart`, `reboot`).
CI runs all three on every change.

## Dependency versions
- Python libraries are pinned with hashes in `backend/requirements.lock` (generated from `backend/pyproject.toml`).
  The Docker image and CI install exactly that file, so the Mac builds the versions CI tested.
  After changing `pyproject.toml`, run `make lock` (needs [uv](https://docs.astral.sh/uv/)); CI fails if the lock is stale.
- Agent versions: Claude Code comes with `claude-agent-sdk` (pinned in `pyproject.toml`); Codex is `CODEX_VERSION`
  in `backend/Dockerfile` and the same version in `.github/workflows/ci.yml`.
- Upgrading Codex: install the new CLI, run `python tests/fixtures/gen_codex_schema.py $(which codex)` in `backend/`,
  delete the old `tests/fixtures/codex_app_server_*.schema.json.gz`, update the version in `tests/fake_codex_app_server.py`,
  and run the tests: the fake app-server checks every message the adapter sends against the new schema.

## Scaling and recovery
- Workers: `WORKER_REPLICAS` in `.env` (default 4; a run waiting for a tool approval keeps one busy). Ad hoc: `docker compose up -d --scale worker=3`. Jobs are claimed with `FOR UPDATE SKIP LOCKED`.
- If a worker dies, its job lease (`JOB_LEASE_SECONDS`, default 60s) expires; another worker marks the old run `failed (worker_lost)` and starts a new run from the last good commit. After `JOB_MAX_ATTEMPTS` the task becomes `failed` and can be retried from the UI.

## Workspaces
`/workspaces/projects/<id>/repo` is the platform's checkout of each project (demo repos are generated here). Per-run worktrees live under `worktrees/` and are removed after each run; the branches `agents/task-<id>/run-<id>` are kept for audit. Inspect with:
`docker compose exec worker git -C /workspaces/projects/1/repo log --oneline --all --graph`.
