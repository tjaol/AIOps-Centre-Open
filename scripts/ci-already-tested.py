#!/usr/bin/env python3
"""Did this very code already pass CI in its pull request (ADR-256)? Writes same=true or same=false to
$GITHUB_OUTPUT for the `tested` job of .github/workflows/ci.yml. Standard library only.

same=true needs all of: the pushed commit came from a merged pull request; that pull request's head has exactly the
same files (git tree); and the CI run of that head finished with every job green. Anything else, also GitHub not
answering, is same=false: everything runs. The head's own tree is compared, not the merge GitHub tested: main can
only end up with the head's tree when the branch contained all of main, and then the two are the same.
"""

from __future__ import annotations

import json
import os
import sys
import urllib.request
from collections.abc import Callable
from typing import Any

NEEDED = {"backend", "frontend", "scripts", "stack"}


def _get(path: str) -> Any:
    base = os.environ.get("GITHUB_API_URL", "https://api.github.com")
    req = urllib.request.Request(f"{base}/repos/{os.environ['GITHUB_REPOSITORY']}{path}", headers={
        "Authorization": f"Bearer {os.environ['GITHUB_TOKEN']}", "Accept": "application/vnd.github+json"})
    with urllib.request.urlopen(req, timeout=30) as resp:  # noqa: S310 - GitHub's API
        return json.load(resp)


def already_tested(sha: str, get: Callable[[str], Any] = _get) -> tuple[bool, str]:
    tree = get(f"/git/commits/{sha}")["tree"]["sha"]
    for pull in get(f"/commits/{sha}/pulls"):
        head = pull["head"]["sha"]
        if not pull.get("merged_at") or get(f"/git/commits/{head}")["tree"]["sha"] != tree:
            continue
        runs = get(f"/actions/workflows/ci.yml/runs?head_sha={head}&event=pull_request&status=success&per_page=10")
        for run in runs["workflow_runs"]:
            jobs = get(f"/actions/runs/{run['id']}/jobs?per_page=50")["jobs"]
            if {j["name"] for j in jobs if j["conclusion"] == "success"} >= NEEDED:
                return True, f"same files as pull request #{pull['number']} ({head[:8]}), which passed: {run['html_url']}"
    return False, "no pull request with exactly these files has passed: everything runs"


def main() -> int:
    try:
        same, why = already_tested(os.environ["GITHUB_SHA"])
    except Exception as exc:  # noqa: BLE001 - never a reason to skip tests, never a red run
        same, why = False, f"could not tell ({type(exc).__name__}: {exc}): everything runs"
    print(why)
    for name, line in (("GITHUB_OUTPUT", f"same={'true' if same else 'false'}"), ("GITHUB_STEP_SUMMARY", why)):
        if os.environ.get(name):
            with open(os.environ[name], "a", encoding="utf-8") as fh:
                fh.write(line + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
