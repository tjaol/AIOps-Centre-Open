#!/usr/bin/env bash
# Build the signed Android app and put it where the platform offers it: frontend/public/app/.
#   scripts/android-release.sh "这一版改了什么"
# Raise versionCode / versionName in android/app/build.gradle.kts first. Needs the Android SDK (ANDROID_HOME), a JDK 17+
# and android/keystore.properties (docs/安卓应用.md): a phone only takes an update signed with the same key.
set -euo pipefail
cd "$(dirname "$0")/.."
[ -f android/keystore.properties ] || { echo "缺少 android/keystore.properties（签名密钥），见 docs/安卓应用.md"; exit 1; }
(cd android && ./gradlew --console=plain :core:test :app:testDebugUnitTest :app:lintRelease :app:assembleRelease)
OUT=frontend/public/app
mkdir -p "$OUT"
cp android/app/build/outputs/apk/release/app-release.apk "$OUT/aiops.apk"
NOTES="${1:-}" python3 - "$OUT" <<'PY'
import hashlib, json, os, pathlib, sys
out = pathlib.Path(sys.argv[1])
built = json.loads(pathlib.Path("android/app/build/outputs/apk/release/output-metadata.json").read_text())["elements"][0]
info = {"version_code": built["versionCode"], "version_name": built["versionName"],
        "sha256": hashlib.sha256((out / "aiops.apk").read_bytes()).hexdigest(), "notes": os.environ["NOTES"]}
(out / "version.json").write_text(json.dumps(info, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
print(info)
PY
