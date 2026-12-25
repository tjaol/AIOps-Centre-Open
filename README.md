# AI Ops Centre

**中文** · [English](README.en.md)

在自己电脑上跑的 AI 开发指挥中心：你说要做什么，Claude Code 和 Codex 一个写代码、另一个独立审核，不通过就退回重做，测试跑绿、你点头之后才合并。

![指挥中心总览（演示数据）](docs/screenshots/overview.png)

## 💡 最想要的是你的点子

这个项目现在最缺的不是代码，是**奇思妙想**：你希望一个 AI 指挥中心还能帮你做什么？

- **有点子就行，不用会写代码。** [点这里提一个点子](https://github.com/tjaol/AIOps-Centre-Open/issues/new?template=idea.yml)，几句话就够，一个小问题、一个大胆的想法都可以。
- **看看别人的点子**：[点子列表](https://github.com/tjaol/AIOps-Centre-Open/issues?q=is%3Aissue+label%3Aidea)，喜欢就点 👍，有补充就留言。
- **想自己动手**：在点子下面说一声“我来做”，然后看[贡献指南](CONTRIBUTING.md)。

没有头绪的话，可以从这些问题想起：

- 你每天和 AI 一起干活时，哪一步最烦、最想让它自己做掉？
- 除了写代码，几个 Agent 互相讨论、互相审核，还能用在什么事情上？
- 你想接进来哪个模型、哪个工具、哪种设备？
- 手机、浏览器插件、大屏上，还缺哪个一点就有用的东西？

## 现在能做什么

- **双向开发和审核**：Claude Code 和 Codex 动态互换开发者 / 审核者，对每个新 commit 重新审核，平台自己跑测试。
- **说一句话就派活**：指令可以拆成多个任务并行或依次做，开工前先对齐，中途能看能改。
- **聊天和头脑风暴**：直接问 Agent，或让几个 Agent 分正反方讨论，最后给你一份总结，还能一键变成项目。
- **点子孵化**：每天自动想点子、打分，你拍板才开工（默认关）。
- **浏览器插件**：看到有意思的网页、图片、视频，在侧边栏直接问，拿去头脑风暴（[说明](browser-extension/README.md)）。
- **接入自己的机器**：通过 SSH 或小代理把 GPU 机器、Mac 接进来，人和 Agent 共用网页终端。
- **手机**：手机网页和[安卓应用](docs/安卓应用.md)，通过 Tailscale 连自己的电脑。
- **额度和预算**：按剩余额度派活，用完自动换 Agent 接着做，任务和项目都能设预算。

没有账号也能试：默认用 **Mock（模拟）Agent**，不花钱，走完整个流程。

## 快速开始

需要 [Docker Desktop](https://www.docker.com/products/docker-desktop/) 或 [OrbStack](https://orbstack.dev/)，并且正在运行。

```bash
git clone https://github.com/tjaol/AIOps-Centre-Open.git
cd AIOps-Centre-Open
./scripts/first-run.sh
```

- **Mac**：也可以双击 `启动 AI Ops Centre.command`。
- **Windows**：在 Git Bash 里运行上面的命令；之后更新重建用 PowerShell 的 `.\scripts\rebuild.ps1`。

脚本会检查环境、生成随机口令和数据库密码、构建并启动，再用 Mock 跑一遍主流程。然后打开 <http://127.0.0.1:8080>，粘贴登录口令（忘了就运行 `./scripts/show-token.sh`），点“导入 Demo 数据”看一遍完整流程。

所有端口只绑定 `127.0.0.1`。请不要直接暴露到公网，先看[安全说明](docs/security.md)。

### 接上真实的 Claude Code / Codex

```bash
./scripts/agent-login.sh claude    # 你自己的 Claude 账号
./scripts/agent-login.sh codex     # 你自己的 ChatGPT 账号
```

再到“Agent 中心”把适配器切到真实的，或运行 `./scripts/first-run.sh --smoke`，用真实 Agent 跑两个小任务。会消耗你自己账号的额度，详见 [docs/real-agents.md](docs/real-agents.md)。

## 常用命令

| 做什么 | 命令 |
|---|---|
| 启动 / 重新构建 | `./scripts/start.sh` |
| 停止（保留数据） | `./scripts/stop.sh` |
| 自检 | `./scripts/doctor.sh` |
| 用 Mock 跑一遍主流程 | `./scripts/regression.sh` |
| 备份 / 恢复 | `./scripts/backup.sh`、`./scripts/restore.sh` |
| 完整测试 | `bash scripts/ci.sh` |

不要用 `docker compose down -v`。数据在哪、怎么备份见 [docs/operations.md](docs/operations.md)。

## 代码在哪

```text
backend/            FastAPI + SQLAlchemy + Postgres 队列 + Worker
  app/adapters/     接各种 Agent：claude、codex、本地模型、ACP、mock
  app/services/     状态机、派活、审批、git 工作区、测试执行……
  app/workflows/    开发 → 测试 → 审核 → 审批 → 合并
frontend/           React + TypeScript + Vite + Ant Design（中英文界面）
browser-extension/  Chrome / Edge 插件，没有构建步骤
android/            安卓应用（Kotlin + Jetpack Compose）
scripts/            启动、备份、测试等脚本
docs/               接口、运维、安全等文档
```

## 许可证

[AGPL-3.0](LICENSE)。可以自由使用、修改、分发；如果你改了代码并把它作为网络服务给别人用，也要把改过的代码以同样的许可证提供给他们。第三方组件见 [THIRD_PARTY.md](THIRD_PARTY.md)。

本项目与 Anthropic、OpenAI 没有关联。Claude 和 Codex 是各自公司的产品，使用时遵守它们的条款。
