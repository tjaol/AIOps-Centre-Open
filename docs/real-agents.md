# 接入真实 Claude Code 和 Codex（Phase 3）

平台默认用 Mock。下面的步骤让 `claude-01` 用真实 Claude Code、`codex-01` 用真实 Codex。全程不要把任何 Token 或 API Key 发到聊天里：脚本用隐藏输入，直接写进本机的 `.env` 或 Docker 卷。

## 0. 先确认平台在跑

```bash
cd aiops_centre
git pull
./scripts/first-run.sh      # 启动 + 自检 + Mock 回归；第一次构建 worker 会下载 Codex CLI 和 Claude Code，几分钟
```

前四步都 ✓ 再往下走。

## 1. Claude Code 登录

推荐用 Claude 订阅（Pro / Max）的长期 Token：

```bash
./scripts/agent-login.sh claude
```

脚本会：

1. 如果你的 Mac 上装了 Claude Code，就运行 `claude setup-token`（会打开浏览器让你确认）；没装就在 worker 容器里运行同一个命令，你按提示打开网址、确认、把验证码贴回去。
2. 最后打印一个 `sk-ant-oat...` 开头的 Token。复制它。
3. 脚本提示 `CLAUDE_CODE_OAUTH_TOKEN:` 时粘贴（输入不显示），回车。它只写进 `.env`，然后重启 api 和 worker。

用 API Key 计费的话改成 `./scripts/agent-login.sh claude-api-key`。

## 1b. 第二个 Claude 账号：“B 窗口”（可选，ADR-061）

有两个 Claude 订阅（A 窗口、B 窗口）时，平台把它们当成两个独立的 Agent：`claude-01` = Claude A (Ultra)，`claude-02` = Claude B (Pro)。各自的登录、并发上限和统计分开，可以同时干活；Codex 负责审核它们（审核者必须来自另一家，A 和 B 不互审）。

1. 运行 `./scripts/agent-login.sh claude-b`，浏览器里用 **B 账号** 确认（先退出 A 账号，或用无痕窗口），把打印的 Token 粘贴进去（隐藏输入）。脚本只写 `.env` 的 `CLAUDE_CODE_OAUTH_TOKEN_B` 并重启 api 和 worker（ADR-055）。
2. **Agent 中心** → `claude-02`：适配器选 **真实 · claude_code**，点 **检查**，详情里应有 `auth via env CLAUDE_CODE_OAUTH_TOKEN_B`；然后打开“启用”。
3. `claude-02` 的“凭据变量”一栏默认是 `CLAUDE_CODE_OAUTH_TOKEN_B`。B 窗口只会拿到这个变量，拿不到 A 的 Token，反过来也一样；B 的变量没设时健康检查报 `unhealthy`，不会偷偷用 A 的账号。
4. 想要第三个账号：在 `.env` 加 `CLAUDE_CODE_OAUTH_TOKEN_C`，把某个 Claude Agent 的“凭据变量”改成它即可。

注意：24 小时用量上限（`DAILY_TOKEN_LIMIT_CLAUDE_CODE`）按提供方算，A 和 B 共用一个额度；每个 Agent 的用量在 Agent 中心的“Agent 表现”里分开显示。

### 三个 Agent 怎么配合：正反方评审（ADR-062）

总览页“下达指令”里的 **正反方评审** 默认打开（单个任务可在 `metadata_json.challenge` 设置，整个项目可在项目设置里设 `"challenge": true`）。每个任务的步骤：

1. **开发**：调度挑一个最空闲的 Agent（A、B 或 Codex）。
2. **正方审核**：另一家的 Agent 独立审核（Claude 写的由 Codex 审，Codex 写的由 A 或 B 审）。
3. **反方挑刺**：正方通过后，由第三个 Agent（既没写也没审过这份代码的那个）专门找漏洞：逐条核对验收标准、边界、错误处理、测试缺口、安全。它提出必须修的问题，任务就返工，下一轮正方、反方再审一遍；反方会拿到“查漏清单”逐条复核。
4. **人工审批**：审批卡片上显示正反方结论和查漏清单（每条“已关闭 / 仍开放”）。

只有两个 Agent 可用时反方评审会跳过，审批卡片上会写明“没有做反方评审”。

### 让它自己跑一夜（ADR-068 ~ 105）

- **依次执行**：指令框选“每行一个任务（依次）”，上一行合并后下一行自动开始。“作为目标”加“立即开始”时，你批准拆分后，拆出的任务按依赖自动依次开工。每个任务的最终审批仍然要你批。
- **失败自动重试**：开发、审核、规划的 Run 崩溃、超时或输出看不懂时自动重做一次（设置页“Agent 失败后自动重试次数”，0 = 关）。用量上限、预算和审核不通过不重试。
- **额度用完自动等**：Agent 报订阅或 API 上限（例如 Claude 5 小时窗口）时，任务进入“阻塞”并写明多久后再试（30 分钟起，每次翻倍），到点自动继续；平台自己的 24 小时上限放开后也会自动继续（ADR-077）。
- **A / B 互相顶班**：Claude A 报额度用完时，如果 Claude B 启用且没到上限，这一步直接改派给 B 继续，反之亦然；新任务也会先避开刚到上限的账号（ADR-078）。
- **开工前换空闲账号**：排队的任务开工前，如果分配的 Claude 账号停用、不健康或者已满而另一个空着，就换过去（手动指定的只在停用 / 不健康时换，ADR-081）。
- **按真实额度派活（ADR-220）**：两个账号都启用后，平台读每个账号 5 小时和 7 天的真实剩余额度（运行时 Claude 报的，加上每 15 分钟一次 `claude -p /usage`，不发提示给模型），新活给剩得多的账号；剩的低于“留底”（默认 10%）只做评审、回答这类轻活；撞过上限的账号到刷新时间就又能用。总览和 Agent 中心每个 Claude 账号显示“额度剩 62% · 14:30 重置”，旁边的 ↻ 马上重新读一次（ADR-246，Codex 也有）。如果显示“额度未读到”且悬停写着 user:profile：这个 token 读不到用量，平台用运行时的读数和估算代替；设置页“Agent 模型与思考强度”顶部可以关掉。
- **Codex 的额度（ADR-235）**：用 ChatGPT 账号登录的 Codex 也显示“额度剩 …”，每 15 分钟向 `codex app-server` 查一次（不发提示给模型）；只显示，不影响派活。用 API key 登录的没有套餐额度（按量计费），显示“额度未读到”，悬停有说明。
- **总开关**：总览页右上角“全部暂停”停下所有进行中的任务和一切自动动作，“全部继续”恢复（ADR-083）。
- **卡住提醒**：前一个任务失败、取消或阻塞时，“需要注意”会列出后面等着它的任务。
- **桌面通知**：顶栏 🔔 选“需要我时”，有审批、失败、阻塞时弹系统通知；页面在后台时标签页标题显示未读数。
- **你不在时**：总览页右栏看过去 12 / 24 / 72 小时或 7 天合并了什么、什么还卡着、平台自己处理了几次（额度恢复后继续、换 Agent、定时开始）、接下来定时跑什么，“⤓ MD”下载 Markdown。配了 `NOTIFY_WEBHOOK_URL` 后，在设置页填“每天推送晨报的时间”（如 08:00）和时区，每天早上推到手机；可选“周一推送一周汇总”（ADR-100、101）。
- **定时开始**：指令框“立即开始”旁选 1 小时后、3 小时后、今晚 23:00 或明早 08:00，任务先建好，到点自动派出；“依次”模式只给第一条定时。总览页右上角显示定时任务数，任务页可“取消定时”（ADR-087、089）。
- **下班前检查**：走之前点总览页右上角“🌙 下班前检查”，一眼看今晚能不能自己跑：是否全部暂停、有没有可用的跨厂商组合、哪些还是 Mock、谁在等额度、有多少排队的活、审批和失败任务、推送有没有配（ADR-099）。
- **早上回来**：右上角“↻ 重试失败 N”一键重试所有失败任务；事件流切到“平台自动”看夜里平台替你做了什么；看板可以搜索、整列开始 / 重试（ADR-088、092、098、105）。等额度造成的阻塞不会半夜推送，只有真等不下去变失败才推（ADR-093）。
- **指定谁来做**：并行或依次模式下，行首写 `@A`、`@B`、`@codex` 就把这一行交给它（ADR-076）；`!!` 加急、`!` 优先，加急的先跑（ADR-084）。
- **指令历史和常用指令**：“历史指令”一键填回以前下过的指令，点 ☆ 收藏为常用指令（置顶）；空输入框按 ↑ 取回上一条。
- **总览页直接处理**：“任务进度”每行可以暂停、继续、重试、取消。

## 2. Codex 登录

用 ChatGPT 账号（Plus / Pro / Team 等）：

```bash
./scripts/agent-login.sh codex
```

它在 worker 容器里运行 `codex login --device-auth`：终端会给出一个网址和一个一次性代码，在浏览器打开网址、登录 ChatGPT、输入代码即可。登录信息存在 Docker 卷 `codex-home` 里，不在 `.env` 里。

用 OpenAI API Key 的话改成 `./scripts/agent-login.sh codex-api-key`。

## 3. 在网页上切换到真实适配器

（用第 4 步的冒烟测试的话可以跳过这一步，它会自动切换。）

1. 打开 <http://127.0.0.1:8080> → **Agent 中心**。
2. `claude-01` 的“适配器”选 **真实 · claude_code**，点 **检查**，应显示 `healthy`，详情里有 `auth via env CLAUDE_CODE_OAUTH_TOKEN`。
3. `codex-01` 选 **真实 · codex**，点 **检查**，应显示 `healthy`，详情里有 `auth: chatgpt`（或 `apiKey`）。
4. “模型”一栏可以留空（用各自默认模型），也可以填具体模型名。

终端里也可以查：`./scripts/agent-login.sh status`。

## 4. 验证（大约 5–10 分钟，会消耗少量额度）

**最快的方法**：一条命令重新检查一遍，再跑两个方向的真实小任务，最后打印 PASS / FAIL：

```bash
./scripts/first-run.sh --smoke            # 最终审批留给你在网页上点
./scripts/first-run.sh --smoke --approve  # 或者让脚本自动批准并检查合并
```

（只跑冒烟、跳过前面的检查：`./scripts/smoke-real-agents.sh [--approve]`。）

它会新建一个 `smoke-日期` 示例项目（不碰你的项目），任务 A：claude-01 开发、codex-01 审核；任务 B：codex-01 开发、claude-01 审核。中途如果 Agent 申请工具审批，脚本会提示你去网页审批箱处理（它不会替你批工具调用）。PASS 的条件：两个任务都走到最终审批，所有 Run 都是真实适配器（没有降级为 Mock），每个任务都被另一方审核过。

**手动验证**（想在网页上一步步看的话）：

1. **项目** 页新建一个项目，仓库地址留空（平台会生成一个示例 Python 仓库），测试命令保持默认。
2. 新建任务 A：开发者选 `claude-01`、审核者选 `codex-01`，描述例如：
   - 标题：Add sub() to calc
   - 描述：Add sub(a, b) to calc.py returning a - b; raise TypeError for non-numbers; add tests in tests/test_calc.py.
   - 验收标准：`sub(3, 1) == 2` / `sub("a", 1) raises TypeError` / `tests pass`
3. 新建任务 B：开发者 `codex-01`、审核者 `claude-01`，内容可以类似（比如加 `mul()`）。
4. 两个任务点 **开始**。看点：
   - 任务详情 → **运行历史** 的“适配器”列应是 `claude_code` / `codex`，**不能**出现红色的 “MOCK · 降级”。如果出现，鼠标移上去能看到原因（通常是没登录）。
   - Agent 想执行需要联网或沙箱外的命令时，任务会变成 `awaiting_tool_approval`，**审批箱** 里出现“工具审批”卡片，显示完整命令。点“允许这一次”或“拒绝（告诉 Agent）”。不处理的话 15 分钟后按拒绝算。
   - **审核意见** 里是真实 Reviewer 的结论和问题列表；不通过会自动退回原开发者返工。
5. 审核通过后在 **审批箱** 批准，任务合并进项目仓库的 `main`。

如果某一步不对，把 **Agent 中心** 的“详情”文字和任务详情 → **事件时间线** 的截图发给我（截图里不会有密钥）。

## 设置说明

| `.env` 变量 | 作用 |
|---|---|
| `CLAUDE_CODE_OAUTH_TOKEN` / `ANTHROPIC_API_KEY` | Claude Code 登录。只传给 worker 里的 Claude Code，平台日志会脱敏。 |
| `OPENAI_API_KEY` | 可选；一般用 `agent-login.sh codex` 登录即可。 |
| `REAL_AGENT_FALLBACK` | 真实 Agent 不可用时：`mock`（默认，用 Mock 代跑并在界面标红“降级”）或 `block`（直接失败）。**真实项目建议改成 `block`。** |
| `TOOL_APPROVAL_TIMEOUT_SECONDS` | 工具审批等待多久（默认 900 秒），超时按拒绝。 |
| `RUN_TIMEOUT_SECONDS` | 单个 Run 最长时间（默认 1800 秒，包括等待工具审批的时间）。 |
| `DAILY_TOKEN_LIMIT_CLAUDE_CODE` / `DAILY_TOKEN_LIMIT_CODEX` | 过去 24 小时的 token 上限（输入+输出，0 = 不限）。到上限后不再开新的真实 Run，任务变成 `blocked` 并写明原因；在任务页点“重试”即可接着跑。总览页能看到当前用量。 |
| `NOTIFY_WEBHOOK_URL` | 需要你审批、任务失败/阻塞/合并时推送一条消息。iPhone 推荐 Bark：装 Bark App，复制它给的 `https://api.day.app/你的key` 填进来；Slack、Discord 的 Incoming Webhook 地址也可以。留空 = 不推送。这个地址当作密钥处理，不会显示在界面和日志里。 |
| `REQUIRE_PLAN_APPROVAL` | `true` 时每个任务开始前先在审批箱确认计划（ADR-023）。也可以建任务时单独勾选。 |
| `LOG_RETENTION_DAYS` | Agent 过程日志保留多少天（默认 30，0 = 永久）。**也可以在设置页直接改**，页面上的值优先（ADR-025）。 |
| `AGENT_NETWORK_ALLOWLIST` | Claude Code 开发者沙箱能访问的域名（默认 GitHub、Anthropic、OpenAI）。**也可以在设置页直接改**（ADR-027）。需要装依赖就加 `pypi.org`、`files.pythonhosted.org`、`registry.npmjs.org`。Codex 不支持按域名过滤，始终不联网。 |
| `PROJECT_MAX_ACTIVE_RUNS` / `GLOBAL_MAX_ACTIVE_RUNS` | 每个项目、全平台同时运行的 Agent 上限（默认 4 / 6，0 = 不限）。到上限的步骤排队等待。也可以在设置页改（ADR-028）。 |
| `RATE_LIMIT_PER_MINUTE` / `AUTH_FAILURE_LIMIT` | 每个地址每分钟请求上限（默认 600）；10 分钟内 Token 错多少次锁这个地址 10 分钟（默认 20）（ADR-029）。 |
| `OBSERVER_TOKEN` | 可选的只读登录（至少 16 个字符，例如 `openssl rand -hex 24` 生成）。用它登录只能看，不能改（ADR-026）。 |
| `DAILY_COST_LIMIT_USD` | 过去 24 小时的费用上限（0 = 不限）。只对报费用的 Claude Code 生效（它的估算值），Codex 不报费用。 |

Agent 中心的“模型”写在 Agent 配置里（`config_json.model`）。还可以通过 API 设置 `max_turns`、`max_budget_usd`（仅 Claude）、`effort`（仅 Codex）。配置里不允许放密钥，API 会拒绝。

## Agent 能做什么、不能做什么

| | 开发者 Run | 审核者 Run |
|---|---|---|
| 工作目录 | 本次 Run 自己的 git worktree（分支 `agents/task-N/run-M`） | 被审 commit 的只读快照（没有 `.git`） |
| 读文件 | 工作目录内 | 工作目录内 |
| 写文件 | 工作目录内（不能改 `.git`）；目录外一律拒绝 | 不能 |
| Shell 命令 | 在官方沙箱里跑：只能写工作目录；Claude Code 只能访问设置页白名单里的域名，Codex 不联网。需要出沙箱的，进审批箱问你 | 不能 |
| 联网工具（WebFetch 等） | 进审批箱问你 | 不能 |
| commit / 合并 | 不能；平台 commit，你批准后平台合并 | 不能 |
| 会话 | 每个 Run 独立会话；用户级和仓库里的 Claude/Codex 设置都不加载 | 独立进程、独立会话 |

用量：两边上报的 token 数会记在“用量”里。Codex 不报费用，显示“未知”；Claude Code 报的费用是它按标价估算的，用订阅登录时不是实际扣费。

## 已知限制

- 工具审批期间 Worker 一直保持这个 Agent 会话（ADR-015），占一个 Worker。需要并行时用 `docker compose up -d --scale worker=2`。
- worker 容器为了让 Agent 沙箱生效，放开了 seccomp 和 /proc 屏蔽（ADR-014），仍是非 root、无 capabilities。
- 在云端开发环境里，真实 Claude Code 已经跑通；真实 Codex 只验证到“启动 app-server、检查登录、建 thread、发起 turn”，因为云端没有 OpenAI 登录。完整 Codex turn 需要在你的 Mac 上按第 4 步验证。


## Local model (optional, ADR-035)

1. On the Mac: install Ollama, then `ollama pull qwen2.5-coder:14b` (or any model with tool calling).
2. Agent centre → `local-01`: adapter `local_llm`, model `qwen2.5-coder:14b`, endpoint left empty for
   `http://host.docker.internal:11434/v1` (LM Studio: `http://host.docker.internal:1234/v1`), then turn it on.
3. Press "check": it should say healthy. Create a task with developer `local-01` and see it through review.

## Any ACP agent (optional, ADR-037)

Any agent that speaks the [Agent Client Protocol](https://agentclientprotocol.com) (version 1) over stdio.

1. Make sure the agent's command runs inside the worker container (`docker compose exec worker <command> --help`).
   If it needs an API key, put it in `.env` under a name of your choice and list that name in the agent's
   `pass_env` config (`PATCH /agents/acp-01 {"config_json": {"command": "...", "pass_env": ["MY_KEY"]}}`).
2. Agent centre → `acp-01`: adapter `acp`, command e.g. `npx -y some-agent --acp`, then turn it on.
3. Press "check": it starts the agent, runs `initialize` and shows the agent's name and version.

The agent's own tools run inside its process; the platform only controls its working directory, its
environment and the file / permission requests it sends. Only enable agents you trust.

## Before the real agents: Mock regression (ADR-040)

`./scripts/first-run.sh` runs it as step 4; on its own: `./scripts/regression.sh`. It drives six Mock scenarios (goal breakdown,
rework, merge queue, document task, tester, cancel) through the running stack and prints PASS / FAIL for
each. If it passes, the platform itself works on your Mac and any later problem is with an agent login.

## Backups and upgrades (ADR-041)

- `./scripts/backup.sh` (add `--with-logins` to include agent logins): database + workspaces into `backups/`.
- `./scripts/restore.sh backups/<dir> --yes`: replaces the current data with that backup.
- `./scripts/upgrade.sh`: backup, `git pull --ff-only`, rebuild, migrate, self-check; prints the rollback
  command if anything fails. `.env` is never in a backup: keep your own copy.
- Scheduled (ADR-047, off until you install it): `./scripts/install-schedule.sh install` runs the backup every
  day at 03:30 and a watchdog every 10 minutes (`--backup-at HH:MM`, `--every MIN`, `--no-backup`). The
  watchdog pushes to `NOTIFY_WEBHOOK_URL` when the platform is down or "needs attention" shows a problem;
  the same problem is pushed again only after 6 hours. `./scripts/install-schedule.sh uninstall` removes both.

