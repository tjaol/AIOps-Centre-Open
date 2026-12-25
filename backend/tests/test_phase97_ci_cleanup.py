"""ADR-242: a local CI run first removes what interrupted runs left in Docker, and nothing else: not a run that is
still going, not the installed platform."""

import fcntl
import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
NOW, OLD, NEW = "2026-12-22T20:30:00.123456789Z", "2026-12-22T16:20:00.5Z", "2026-12-22T20:00:00Z"
KINDS = ("pgdata", "workspaces", "codex-home", "claude-home")

# Plays docker from a JSON state file; removals change the state.
FAKE = r"""#!{python}
import json, os, sys
path = os.environ["FAKE_DOCKER"]; st = json.load(open(path)); a = sys.argv[1:]
def out(lines): print("\n".join(lines))
names = [x for x in a if not x.startswith("-")]
if a[0] == "info": out([st["now"]])
elif a[:2] == ["image", "ls"]: out(st["images"])
elif a[:2] == ["volume", "ls"]: out(st["volumes"])
elif a[:2] == ["network", "ls"]:
    out([n for n, p in st["networks"].items() if a[-1].endswith("=" + p)])
elif a[0] == "ps" and any("label=" in x for x in a):
    out([f"{{c}} {{v['project']}}" for c, v in st["containers"].items() if v["project"]])
elif a[0] == "ps":
    out([c for c in st["containers"] if "aiops-ci-pg-" in c])
elif a[1] == "inspect":
    kind = {{"container": "containers", "volume": "volumes"}}[a[0]]
    out([(st[kind][n]["created"] if kind == "containers" else st[kind][n]) for n in a[4:]])
else:
    kind = "containers" if a[0] == "rm" else a[0] + "s"
    for n in names[1:] if a[0] == "rm" else names[2:]:
        st[kind].remove(n) if isinstance(st[kind], list) else st[kind].pop(n)
    json.dump(st, open(path, "w"))
"""


def _stack(st, name, born):
    st["containers"] |= {f"{name}-{svc}-1": {"project": name, "created": born} for svc in ("db", "api", "worker")}
    st["volumes"] |= {f"{name}_{v}": born for v in KINDS}
    st["networks"][f"{name}_default"] = name
    st["images"].append(f"{name}-backend:ci")


def _run(tmp_path, st, *args):
    state = tmp_path / "state.json"
    state.write_text(json.dumps(st))
    bin_ = tmp_path / "bin"
    bin_.mkdir(exist_ok=True)
    (bin_ / "docker").write_text(FAKE.format(python=sys.executable))
    (bin_ / "docker").chmod(0o755)
    r = subprocess.run([sys.executable, str(ROOT / "scripts" / "ci-cleanup.py"), *args], capture_output=True, text=True,
                       env={**os.environ, "PATH": f"{bin_}:{os.environ['PATH']}", "FAKE_DOCKER": str(state),
                            "XDG_CACHE_HOME": str(tmp_path / "cache")})
    assert r.returncode == 0, r.stdout + r.stderr
    return r.stdout, json.loads(state.read_text())


def _state():
    st = {"now": NOW, "containers": {}, "volumes": {}, "networks": {}, "images": ["postgres:16-alpine"]}
    _stack(st, "aiops-centre", OLD)                       # the installed platform, older than anything
    st["images"].append("aiops-centre-backend:local")
    return st


def _left(st):
    parts = [*st["containers"], *st["volumes"], *st["networks"], *st["images"]]
    return {n for n in ("aiops-centre", "aiops-ci-stack-1-1", "aiops-ci-stack-2-2", "aiops-ci-stack-3-3")
            if any(p.startswith(n) for p in parts)}


def test_removes_an_old_leftover_and_leaves_the_platform_and_a_young_run_alone(tmp_path):
    st = _state()
    _stack(st, "aiops-ci-stack-1-1", OLD)
    _stack(st, "aiops-ci-stack-2-2", NEW)                 # no lock file known here: another user's run
    st["containers"]["aiops-ci-pg-7-7"] = {"project": "", "created": OLD}
    st["containers"]["aiops-ci-pg-8-8"] = {"project": "", "created": NEW}
    out, dry = _run(tmp_path, st, "--dry-run")
    assert dry == st and "aiops-ci-stack-1-1" in out      # only says so
    _, after = _run(tmp_path, st)
    assert _left(after) == {"aiops-centre", "aiops-ci-stack-2-2"}
    assert "aiops-ci-pg-7-7" not in after["containers"] and "aiops-ci-pg-8-8" in after["containers"]
    want = _state()
    for kind in ("containers", "volumes", "networks"):    # every part of the platform is still there
        assert want[kind].items() <= after[kind].items()
    assert set(want["images"]) <= set(after["images"])


def test_a_held_lock_protects_a_run_however_old_and_a_free_one_means_it_is_gone(tmp_path):
    locks = tmp_path / "cache" / "aiops-ci-stacks"
    locks.mkdir(parents=True)
    st = _state()
    _stack(st, "aiops-ci-stack-1-1", OLD)                 # the PC slept in the middle of it
    _stack(st, "aiops-ci-stack-3-3", NEW)                 # WSL was stopped minutes ago
    (locks / "aiops-ci-stack-3-3").touch()
    with open(locks / "aiops-ci-stack-1-1", "w") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        _, after = _run(tmp_path, st)
    assert _left(after) == {"aiops-centre", "aiops-ci-stack-1-1"}
    assert not (locks / "aiops-ci-stack-3-3").exists()


def test_volumes_left_after_the_containers_were_deleted_by_hand_go_too(tmp_path):
    st = _state()
    _stack(st, "aiops-ci-stack-1-1", OLD)
    st["containers"] = {c: v for c, v in st["containers"].items() if v["project"] == "aiops-centre"}
    _, after = _run(tmp_path, st)
    assert _left(after) == {"aiops-centre"}


def test_a_name_that_only_looks_similar_is_never_touched(tmp_path):
    st = _state()
    for name in ("aiops-ci-stack-mine", "my-aiops-ci-stack-1-1", "aiops-ci-stack-1-1-keep"):
        _stack(st, name, OLD)
    _, after = _run(tmp_path, st)
    assert after == st


def test_the_stack_holds_its_lock_and_ci_cleans_up_first():
    stack = (ROOT / "scripts" / "ci-stack.sh").read_text(encoding="utf-8")
    assert stack.index("flock 5") < stack.index("docker volume create")
    ci = (ROOT / "scripts" / "ci.sh").read_text(encoding="utf-8")
    assert "python3 scripts/ci-cleanup.py || true" in ci
