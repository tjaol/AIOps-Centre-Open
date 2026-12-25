# AI Ops Centre

[中文](README.md) · **English**

An AI development command centre that runs on your own computer. You say what you want; Claude Code and Codex take turns, one writing the code and the other reviewing it independently. Failed reviews go back for rework, and nothing is merged until the tests are green and you approve.

![Overview (demo data)](docs/screenshots/overview.png)

## 💡 Your ideas are what we want most

What this project needs most right now is not code, it is **wild ideas**: what else should an AI command centre do for you?

- **An idea is enough, no coding needed.** [Share one here](https://github.com/tjaol/AIOps-Centre-Open/issues/new?template=idea.yml). A few sentences will do, whether it is a small annoyance or a bold plan. English and Chinese are both fine.
- **See what others came up with** in the [idea list](https://github.com/tjaol/AIOps-Centre-Open/issues?q=is%3Aissue+label%3Aidea): 👍 the ones you like and add your thoughts.
- **Want to build one?** Say "I'll take this" on the idea and read the [contributing guide](CONTRIBUTING.md).

Some questions to get you started:

- When you work with AI every day, which step annoys you most and should simply happen by itself?
- Agents that discuss and review each other's work: what could that be good for besides code?
- Which model, tool or device would you like to connect?
- What is missing on the phone, in the browser extension or on the big screen?

## What it does today

- **Two-way development and review**: Claude Code and Codex swap the developer and reviewer roles; every new commit is reviewed again, and the platform runs the tests itself.
- **One sentence starts work**: split it into tasks that run in parallel or in order, align before the start, look in and change course midway.
- **Chat and brainstorming**: ask agents directly, or let several argue for and against and give you a summary that can become a project.
- **Idea incubator**: thinks up and scores ideas daily; nothing starts without your approval (off by default).
- **Browser extension**: ask about the page, picture or video you are looking at ([details, in Chinese](browser-extension/README.md)).
- **Your own machines**: connect a GPU box or a Mac over SSH or a small agent, with a web terminal that you and the agents share.
- **Phone**: a mobile web page and an [Android app](docs/安卓应用.md) that reach your computer over Tailscale.
- **Quotas and budgets**: work goes to the account with quota left, another agent takes over when one runs out, and tasks and projects can have budgets.

You can try it without any account: by default it uses **Mock agents**, which cost nothing and walk through the whole flow.

## Quick start

You need [Docker Desktop](https://www.docker.com/products/docker-desktop/) or [OrbStack](https://orbstack.dev/), running.

```bash
git clone https://github.com/tjaol/AIOps-Centre-Open.git
cd AIOps-Centre-Open
./scripts/first-run.sh
```

On Windows, run this in Git Bash. The script checks your setup, generates a random login token and database password, builds and starts everything, then runs the main flows with Mock agents. Open <http://127.0.0.1:8080>, paste the token (`./scripts/show-token.sh` shows it again) and import the demo data. The interface has a 中 / EN switch; the scripts and most documents are in Chinese for now, and translations are welcome.

All ports are bound to `127.0.0.1`. Do not expose them to the internet; read the [security notes](docs/security.md) first.

To use real agents with your own accounts (this spends your own quota), see [docs/real-agents.md](docs/real-agents.md):

```bash
./scripts/agent-login.sh claude
./scripts/agent-login.sh codex
```

## Licence

[AGPL-3.0](LICENSE). You may use, change and share it. If you change it and offer it to others as a network service, you must offer them your changed source under the same licence. Third-party components are listed in [THIRD_PARTY.md](THIRD_PARTY.md).

This project is not affiliated with Anthropic or OpenAI. Claude and Codex are products of their respective companies and are used under their terms.
