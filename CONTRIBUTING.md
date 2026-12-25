# 贡献指南 / Contributing

欢迎个人开发者，也欢迎不写代码的人。中文、英文都可以。
*Individual developers are welcome, and so are people who don't code. Chinese and English are both fine; an English summary is at the end.*

## 1. 提一个点子（最欢迎）

[用点子模板开一个 issue](https://github.com/tjaol/AIOps-Centre-Open/issues/new?template=idea.yml)。只有一个必填项：你想要什么。不用想清楚怎么实现，也不用担心太小或太离谱。

提之前可以[搜一下](https://github.com/tjaol/AIOps-Centre-Open/issues?q=is%3Aissue+label%3Aidea)有没有类似的，有的话在那里留言或点 👍，大家的想法放在一起更容易长成新功能。

## 2. 报告问题

[用问题模板](https://github.com/tjaol/AIOps-Centre-Open/issues/new?template=bug.yml)。贴日志前请删掉口令、token、个人路径和内网地址。安全漏洞不要公开发，按 [SECURITY.md](SECURITY.md) 报告。

## 3. 写代码

- **小改动**（修 bug、改文案、补测试、翻译）：直接开 PR。
- **新功能**：先在对应的点子 issue 里说一声你打算怎么做，免得白费力气或和别人重复。

步骤：

1. Fork 仓库，从 `main` 开一个分支。
2. 改代码，并加上能证明它有效的测试。
3. 跑测试（见下）。
4. 开 PR，写清楚改了什么、为什么、怎么验证的。界面改动附截图，注意不要截到个人信息。

用 AI 写的代码也欢迎，但请自己看懂、跑过再提交。

### 本地开发

需要 Python 3.12、Node 22 和一个 Postgres 16。

```bash
# 数据库（一次性的开发库）
docker run -d --name aiops-dev-pg -p 127.0.0.1:5432:5432 -e POSTGRES_USER=aiops -e POSTGRES_PASSWORD=aiops postgres:16-alpine
docker exec aiops-dev-pg createdb -U aiops aiops_test

# 后端
cd backend
python3.12 -m venv .venv && . .venv/bin/activate
pip install --require-hashes -r requirements.lock && pip install --no-deps -e .
export DATABASE_URL=postgresql+psycopg://aiops:aiops@localhost:5432/aiops ADMIN_TOKEN=dev-token
alembic upgrade head
uvicorn app.main:app --reload --port 8000     # 接口
python -m app.workers.worker                  # 另开一个终端（同样的环境变量）

# 前端
cd frontend && npm ci && npm run dev          # http://127.0.0.1:5173
```

### 测试

```bash
cd backend && TEST_DATABASE_URL=postgresql+psycopg://aiops:aiops@localhost:5432/aiops_test pytest
cd backend && ruff check app tests && mypy app
cd frontend && npm test && npm run build
bash scripts/ci.sh      # 全部（需要 Docker，时间较长）
```

PR 会在 GitHub Actions 上自动跑同样的检查。

### 约定

- 改了接口，运行 `make openapi`，把 `docs/openapi.json` 和 `frontend/src/api/schema.gen.ts` 一起提交。
- 界面文字同时加进 `frontend/src/locales/zh.ts` 和 `en.ts`。
- 影响架构的决定，在 [ARCHITECTURE_DECISIONS.md](ARCHITECTURE_DECISIONS.md) 最上面加一条。
- 踩过的坑记在 [docs/lessons/README.md](docs/lessons/README.md)，动到相关代码前看一眼。
- 不要提交 `.env`、token、密钥、数据库备份。
- **不要把 CI 改成 self-hosted runner**：公开仓库里，陌生人的 PR 会在那台机器上执行代码。

## 许可证

提交贡献即表示你有权提交这些内容，并同意它们以本项目的 [AGPL-3.0](LICENSE) 许可证发布。

---

## In English

- **Ideas are the most wanted contribution.** Open one with the [idea template](https://github.com/tjaol/AIOps-Centre-Open/issues/new?template=idea.yml); only "what would you like" is required.
- **Bugs**: use the [bug template](https://github.com/tjaol/AIOps-Centre-Open/issues/new?template=bug.yml) and remove tokens and personal data from logs. Report vulnerabilities privately, see [SECURITY.md](SECURITY.md).
- **Code**: small fixes can go straight to a pull request. For a new feature, first say on its idea issue how you plan to build it. Fork, branch from `main`, add tests, run the commands above, and describe what changed and how you checked it. AI-written code is fine if you understand it and ran it.
- Put interface text in both `zh.ts` and `en.ts`, run `make openapi` after API changes, and never commit secrets.
- By contributing you confirm you have the right to do so and agree that your work is released under [AGPL-3.0](LICENSE).
- Be kind: see the [code of conduct](CODE_OF_CONDUCT.md).
