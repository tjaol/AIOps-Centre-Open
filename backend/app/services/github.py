"""Open pull requests on GitHub for "pull_request" delivery (ADR-033). Standard library only."""

import json
import re
import urllib.error
import urllib.request
from typing import Any

from app.config import get_settings

_GITHUB_URL = re.compile(r"^(?:https://github\.com/|git@github\.com:)([\w.-]+)/([\w.-]+?)(?:\.git)?/?$")


class GitHubError(RuntimeError):
    pass


def parse_repo(url: str) -> tuple[str, str] | None:
    m = _GITHUB_URL.match(url.strip())
    if not m or {m.group(1), m.group(2)} & {".", ".."}:
        return None
    return m.group(1), m.group(2)


def _request(method: str, path: str, body: dict[str, Any] | None = None) -> tuple[int, Any]:
    s = get_settings()
    if not s.github_token:
        raise GitHubError("GITHUB_TOKEN is not set; cannot open a pull request")
    req = urllib.request.Request(
        s.github_api_url.rstrip("/") + path, method=method,
        data=json.dumps(body).encode() if body is not None else None,
        headers={"Authorization": f"Bearer {s.github_token}", "Accept": "application/vnd.github+json",
                 "X-GitHub-Api-Version": "2022-11-28", "Content-Type": "application/json",
                 "User-Agent": "ai-ops-centre"},
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:  # noqa: S310 - fixed API base from settings
            return resp.status, json.loads(resp.read() or b"null")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode(errors="ignore")[:500]
        return exc.code, {"error": detail}
    except (urllib.error.URLError, TimeoutError) as exc:
        raise GitHubError(f"GitHub API unreachable: {exc}") from exc


def open_pull_request(owner: str, repo: str, *, head: str, base: str, title: str, body: str) -> str:
    """Create the PR, or return the open one for the same branch (retries are idempotent). Returns its URL."""
    status, data = _request("POST", f"/repos/{owner}/{repo}/pulls",
                            {"title": title, "head": head, "base": base, "body": body, "draft": False})
    if status == 201:
        return str(data["html_url"])
    if status == 422:
        status2, existing = _request("GET", f"/repos/{owner}/{repo}/pulls?state=open&head={owner}:{head}")
        if status2 == 200 and existing:
            return str(existing[0]["html_url"])
    raise GitHubError(f"GitHub refused the pull request (HTTP {status}): {data}")


def pull_state(url: str) -> str:
    """open / merged / closed (ADR-253)."""
    m = re.match(r"^https://github\.com/([\w.-]+)/([\w.-]+)/pull/(\d+)$", url)
    if m is None:
        raise GitHubError(f"not a pull request: {url}")
    status, data = _request("GET", f"/repos/{m.group(1)}/{m.group(2)}/pulls/{m.group(3)}")
    if status != 200 or not isinstance(data, dict):
        raise GitHubError(f"GitHub did not answer about the pull request (HTTP {status})")
    return "merged" if data.get("merged_at") else str(data.get("state") or "open")


# --------------------------------------------------------------------------- proof of work (ADR-154)

def login() -> str:
    """The account the token belongs to."""
    status, data = _request("GET", "/user")
    if status != 200 or not isinstance(data, dict) or not data.get("login"):
        raise GitHubError(f"GitHub did not accept the token (HTTP {status}): {data}")
    return str(data["login"])


def create_repo(owner: str, name: str, *, description: str, org: bool) -> dict[str, str]:
    """Create a private, empty repository. On a name clash raises GitHubError with code 422 in the text."""
    path = f"/orgs/{owner}/repos" if org else "/user/repos"
    status, data = _request("POST", path, {"name": name, "private": True, "description": description[:300],
                                          "auto_init": False, "has_wiki": False})
    if status == 201 and isinstance(data, dict):
        return {"owner": str(data["owner"]["login"]), "name": str(data["name"]),
                "html_url": str(data["html_url"]), "clone_url": str(data["clone_url"])}
    raise GitHubError(f"GitHub refused to create {owner}/{name} (HTTP {status}): {data}")


def repo_exists(owner: str, name: str) -> bool:
    status, _ = _request("GET", f"/repos/{owner}/{name}")
    return status == 200


def set_commit_status(owner: str, repo: str, sha: str, *, state: str, description: str, context: str,
                      target_url: str = "") -> None:
    body = {"state": state, "description": description[:140], "context": context}
    if target_url:
        body["target_url"] = target_url
    status, data = _request("POST", f"/repos/{owner}/{repo}/statuses/{sha}", body)
    if status != 201:
        raise GitHubError(f"GitHub refused the commit status (HTTP {status}): {data}")


def workflow_runs(owner: str, repo: str, sha: str) -> list[dict[str, Any]]:
    """Actions runs for one commit: name, status, conclusion, html_url, and whether any step ran."""
    status, data = _request("GET", f"/repos/{owner}/{repo}/actions/runs?head_sha={sha}&per_page=20")
    if status != 200 or not isinstance(data, dict):
        return []
    out = []
    for run in data.get("workflow_runs") or []:
        started = False
        if run.get("status") == "completed" and run.get("conclusion") not in ("success", None):
            # A job that never started (billing lock, no runner) is not a test failure.
            s2, jobs = _request("GET", f"/repos/{owner}/{repo}/actions/runs/{run['id']}/jobs")
            started = s2 == 200 and any(j.get("steps") for j in (jobs or {}).get("jobs") or [])
        out.append({"name": run.get("name"), "path": run.get("path"), "event": run.get("event"),
                    "status": run.get("status"), "conclusion": run.get("conclusion"),
                    "html_url": run.get("html_url"), "started": started or run.get("conclusion") == "success"})
    return out


def self_hosted_busy(owner: str, repo: str) -> list[str]:
    """Titles of the Actions runs a self-hosted runner is working on now (ADR-256). A run between two of its jobs
    counts: the next one starts within a minute. One that no runner has picked up yet does not."""
    out = []
    for state in ("in_progress", "queued"):
        status, data = _request("GET", f"/repos/{owner}/{repo}/actions/runs?status={state}&per_page=20")
        if status != 200 or not isinstance(data, dict):
            continue
        for run in data.get("workflow_runs") or []:
            s2, jobs = _request("GET", f"/repos/{owner}/{repo}/actions/runs/{run['id']}/jobs")
            mine = [j for j in ((jobs or {}).get("jobs") or [] if s2 == 200 else [])
                    if "self-hosted" in (j.get("labels") or [])]
            begun = any(j.get("status") == "in_progress" or (j.get("status") == "completed" and j.get("steps"))
                        for j in mine)
            if begun and any(j.get("status") != "completed" for j in mine):
                out.append(str(run.get("display_title") or run.get("name") or run["id"]))
    return out


def open_pulls(owner: str, repo: str) -> list[dict[str, Any]]:
    """Open pull requests whose branch lives in this repository: number and head sha (ADR-155)."""
    status, data = _request("GET", f"/repos/{owner}/{repo}/pulls?state=open&per_page=50")
    if status != 200 or not isinstance(data, list):
        raise GitHubError(f"GitHub did not list pull requests (HTTP {status}): {data}")
    full = f"{owner}/{repo}".lower()
    return [{"number": int(p["number"]), "sha": str(p["head"]["sha"])} for p in data
            if str(((p.get("head") or {}).get("repo") or {}).get("full_name", "")).lower() == full]
