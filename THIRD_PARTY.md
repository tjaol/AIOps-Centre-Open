# 第三方组件 / Third-party components

除 `android/` 里的 Gradle Wrapper（Apache-2.0）外，这个仓库不包含第三方源代码；依赖在安装或构建时下载，各自保留自己的许可证。完整清单见 `backend/requirements.lock`、`frontend/package-lock.json` 和 `android/app/build.gradle.kts`。

Apart from the Gradle Wrapper in `android/` (Apache-2.0), this repository contains no third-party source code. Dependencies are downloaded at install or build time under their own licences.

- 大多数 / Most: MIT, BSD, ISC, Apache-2.0
- `psycopg`: LGPL-3.0-only
- `mutagen` (through `yt-dlp`): GPL-2.0-or-later
- `asyncssh`: EPL-2.0 OR GPL-2.0-or-later
- `certifi`, `pathspec`, `tqdm`: MPL-2.0 (in part)
- `caniuse-lite` (development only): CC-BY-4.0
- `frontend/public/app/aiops.apk` 由 `android/` 的代码构建，内含 AndroidX、Kotlin、OkHttp、ZXing 等 Apache-2.0 组件。/ is built from `android/` and includes Apache-2.0 components such as AndroidX, Kotlin, OkHttp and ZXing.

单独安装、按各自条款使用的程序 / Separate programs used under their own terms: Claude Code（随 `claude-agent-sdk` 安装 / installed with `claude-agent-sdk`）, OpenAI Codex CLI。
