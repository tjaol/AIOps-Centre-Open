"""Regenerate tests/fixtures/codex_app_server_<version>.schema.json.gz from the installed codex CLI.

Usage: python tests/fixtures/gen_codex_schema.py [path-to-codex]
"""
import gzip
import json
import subprocess
import sys
import tempfile
from pathlib import Path

NAMES = ["ClientRequest", "ClientNotification", "ServerNotification", "ServerRequest",
         "CommandExecutionRequestApprovalResponse", "FileChangeRequestApprovalResponse",
         "PermissionsRequestApprovalResponse", "ToolRequestUserInputResponse",
         "McpServerElicitationRequestResponse", "ApplyPatchApprovalResponse", "ExecCommandApprovalResponse",
         "v2/GetAccountRateLimitsResponse"]


def main() -> None:
    codex = sys.argv[1] if len(sys.argv) > 1 else "codex"
    version_line = subprocess.run([codex, "--version"], check=True, capture_output=True, text=True).stdout.strip()
    version = version_line.split()[-1]
    with tempfile.TemporaryDirectory() as out:
        subprocess.run([codex, "app-server", "generate-json-schema", "--out", out], check=True,
                       capture_output=True)
        schemas = {n.split("/")[-1]: json.loads((Path(out) / f"{n}.json").read_text()) for n in NAMES}
    bundle = {"generated_by": f"codex app-server generate-json-schema ({version_line})", "schemas": schemas}
    dest = Path(__file__).parent / f"codex_app_server_{version}.schema.json.gz"
    with gzip.open(dest, "wt") as f:
        json.dump(bundle, f, separators=(",", ":"))
    print(dest)


if __name__ == "__main__":
    main()
