# 安全 / Security

**请不要在公开的 issue 里写安全漏洞。** 在仓库的 Security 页点 “Report a vulnerability” 私下报告。如果看不到这个按钮，开一个只写“有安全问题要私下报告”的 issue，不要写细节，维护者会联系你。

**Please do not describe vulnerabilities in public issues.** Use "Report a vulnerability" on the repository's Security tab. If the button is missing, open an issue that only says you have a security report, without details, and the maintainer will get in touch.

只有 `main` 的最新版本会得到修复。/ Only the latest `main` receives fixes.

这个平台会在你的电脑上运行 AI Agent 和它们写的代码，设计成只供本机或自己的 Tailscale 网络访问。隔离方式和已知限制见 [docs/security.md](docs/security.md)。
This platform runs AI agents and the code they write on your computer, and is meant to be reached only from that computer or your own Tailscale network. See [docs/security.md](docs/security.md) for the isolation and its known limits.
