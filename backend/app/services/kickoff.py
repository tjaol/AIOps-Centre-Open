"""Kickoff documents from the project's own folder (ADR-125).

Before creating a project, the user makes a folder for it on their computer with the material the work
starts from: handoff, requirements, development plan, execution steps (Markdown), concept slides
(PowerPoint), Word or PDF files. The platform reads them, turns each into Markdown, and keeps that copy in
the workspace volume:

    WORKSPACE_ROOT/projects/<id>/kickoff/   INDEX.md, one .md per document, manifest.json

Every agent run gets the copy as `aiops-kickoff/` in its working directory (never committed: it is in
.git/info/exclude) and a prompt block that points to it and quotes the handoff and requirements. The
copy is refreshed when a run starts and a source file changed, and from the Projects page.
"""

from __future__ import annotations

import json
import logging
import re
import shutil
import time
from pathlib import Path
from typing import Any

from app.services import gitrepo

log = logging.getLogger(__name__)

DIR_IN_RUN = "aiops-kickoff"
SOURCE_EXT = {".md", ".markdown", ".txt", ".pptx", ".docx", ".pdf"}
SKIP_DIRS = {"code", ".git", "node_modules", ".venv", "__pycache__", ".idea", ".vscode"}
MAX_FILES = 60
MAX_FILE_BYTES = 25 * 1024 * 1024
MAX_DOC_CHARS = 200_000
PROMPT_QUOTE_CHARS = 40_000   # a detailed handoff is quoted whole

# A handoff is enough: it is the requirements (the owner, ADR-126). The Projects page only mentions a missing
# handoff when the folder has neither a handoff nor a requirements document.
KINDS: dict[str, tuple[str, ...]] = {
    "handoff": ("handoff", "hand-off", "hand_off", "交接", "移交"),
    "requirements": ("requirement", "需求", "prd", "spec", "规格"),
    "plan": ("plan", "roadmap", "规划", "计划", "设计", "design", "architecture", "架构"),
    "steps": ("step", "步骤", "执行", "实施", "procedure", "checklist"),
    "concept": ("concept", "概念", "介绍", "intro", "overview", "概述", "讲述"),
}
REQUIRED = ("handoff", "requirements")


def classify(name: str) -> list[str]:
    low = name.lower()
    kinds = [kind for kind, words in KINDS.items() if any(w in low for w in words)]
    if not kinds and Path(name).suffix.lower() == ".pptx":
        kinds = ["concept"]
    return kinds


def scan(folder: Path) -> list[Path]:
    """Kickoff source files in the folder (3 levels deep, skipping code/ and tool folders)."""
    found: list[Path] = []

    def walk(d: Path, depth: int) -> None:
        try:
            entries = sorted(d.iterdir(), key=lambda p: p.name.lower())
        except OSError:
            return
        for p in entries:
            if len(found) >= MAX_FILES:
                return
            if p.name.startswith(("~$", ".")):   # Office lock files, hidden files
                continue
            if p.is_dir():
                if depth < 3 and p.name not in SKIP_DIRS:
                    walk(p, depth + 1)
            elif p.suffix.lower() in SOURCE_EXT:
                try:
                    if p.stat().st_size <= MAX_FILE_BYTES:
                        found.append(p)
                except OSError:
                    continue

    walk(folder, 1)
    return found


def _read_text(path: Path) -> str:
    data = path.read_bytes()
    for enc in ("utf-8-sig", "gb18030"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace")


def _pptx(path: Path) -> str:
    from pptx import Presentation

    out: list[str] = []
    for n, slide in enumerate(Presentation(str(path)).slides, 1):
        out.append(f"## Slide {n}")
        for shape in slide.shapes:
            if getattr(shape, "has_text_frame", False) and shape.text_frame.text.strip():
                out.append(shape.text_frame.text.strip())
            if getattr(shape, "has_table", False):
                for row in shape.table.rows:
                    out.append(" | ".join(c.text.strip() for c in row.cells))
        if slide.has_notes_slide and slide.notes_slide.notes_text_frame is not None:
            notes = slide.notes_slide.notes_text_frame.text.strip()
            if notes:
                out.append(f"Notes: {notes}")
        out.append("")
    return "\n".join(out)


def _docx(path: Path) -> str:
    import docx

    doc = docx.Document(str(path))
    out: list[str] = []
    for para in doc.paragraphs:
        text = para.text.strip()
        if not text:
            continue
        style = (para.style.name if para.style is not None else "") or ""
        m = re.match(r"Heading (\d)", style)
        out.append(f"{'#' * min(int(m.group(1)) + 1, 6)} {text}" if m else text)
    for table in doc.tables:
        out.append("")
        for row in table.rows:
            out.append("| " + " | ".join(c.text.strip() for c in row.cells) + " |")
    return "\n".join(out)


def _pdf(path: Path) -> str:
    from pypdf import PdfReader

    pages = PdfReader(str(path)).pages
    return "\n\n".join(f"## Page {n}\n{page.extract_text() or ''}" for n, page in enumerate(pages, 1))


def extract(path: Path) -> str:
    ext = path.suffix.lower()
    if ext == ".pptx":
        return _pptx(path)
    if ext == ".docx":
        return _docx(path)
    if ext == ".pdf":
        return _pdf(path)
    return _read_text(path)


def store_dir(project_id: int) -> Path:
    return gitrepo.project_dir(project_id) / "kickoff"


def manifest(project_id: int) -> dict[str, Any] | None:
    try:
        return json.loads((store_dir(project_id) / "manifest.json").read_text())  # type: ignore[no-any-return]
    except (OSError, ValueError):
        return None


def _newest_mtime(files: list[Path]) -> float:
    newest = 0.0
    for f in files:
        try:
            newest = max(newest, f.stat().st_mtime)
        except OSError:
            continue
    return newest


def refresh(project_id: int, folder: Path | None, force: bool = False) -> dict[str, Any] | None:
    """Read the folder's kickoff documents into the workspace copy. Skipped when nothing changed
    (unless force). Never raises; a document that cannot be read is listed with its error."""
    if folder is None or not folder.is_dir():
        return manifest(project_id)
    files = scan(folder)
    names = [str(f.relative_to(folder)) for f in files]
    newest = _newest_mtime(files)
    old = manifest(project_id)
    if not force and old and old.get("source_mtime") == newest and [d["path"] for d in old["docs"]] == names:
        return old
    dest = store_dir(project_id)
    tmp = dest.with_name("kickoff.tmp")
    shutil.rmtree(tmp, ignore_errors=True)
    tmp.mkdir(parents=True)
    docs: list[dict[str, Any]] = []
    index = ["# Kickoff documents", "",
             "Written by the project owner before the work started: the basis for every task in this project.", ""]
    for f, rel in zip(files, names, strict=True):
        entry: dict[str, Any] = {"path": rel.replace("\\", "/"), "kinds": classify(rel), "chars": 0, "error": ""}
        out_name = re.sub(r"[\\/]", "__", rel)
        out_name = out_name if out_name.lower().endswith((".md", ".markdown")) else out_name + ".md"
        try:
            text = extract(f)[:MAX_DOC_CHARS]
            if not text.strip():
                entry["error"] = "no text found (a scanned PDF or slides with pictures only?)"
            (tmp / out_name).write_text(text)
            entry["file"], entry["chars"] = out_name, len(text)
        except Exception as exc:  # noqa: BLE001 - any broken document is reported, never fatal
            entry["error"] = f"{type(exc).__name__}: {str(exc)[:200]}"
        docs.append(entry)
        kinds = ", ".join(entry["kinds"]) or "other"
        index.append(f"- `{entry.get('file', '')}` ← {entry['path']} ({kinds})"
                     + (f" — could not read: {entry['error']}" if entry["error"] else ""))
    found = {k for d in docs if not d["error"] for k in d["kinds"]}
    data = {"docs": docs, "missing": [] if found & set(REQUIRED) else ["handoff"], "source_mtime": newest,
            "synced_at": time.time()}
    (tmp / "INDEX.md").write_text("\n".join(index) + "\n")
    (tmp / "manifest.json").write_text(json.dumps(data, ensure_ascii=False, indent=1))
    shutil.rmtree(dest, ignore_errors=True)
    tmp.rename(dest)
    return data


def place(project_id: int, dest: Path | str) -> None:
    """Copy the kickoff documents into a run's working directory as aiops-kickoff/, and the distilled lesson
    documents as aiops-lessons/ (ADR-166). Both are excluded from commits."""
    from app.services import distill

    distill.place(project_id, dest)
    src = store_dir(project_id)
    if not (src / "INDEX.md").exists():
        return
    target = Path(dest) / DIR_IN_RUN
    try:
        shutil.rmtree(target, ignore_errors=True)
        shutil.copytree(src, target, ignore=shutil.ignore_patterns("manifest.json"))
    except OSError as exc:   # never fail a run over the documents; the prompt still quotes them
        log.warning("could not place kickoff documents in %s: %s", dest, exc)


def prompt_block(project_id: int) -> str:
    """The part of every agent prompt that points to the kickoff documents."""
    data = manifest(project_id)
    docs = [d for d in (data or {}).get("docs", []) if not d.get("error") and d.get("file")]
    if not docs:
        return ""
    lines = [
        "Project kickoff documents: the project owner wrote these before the work started (handoff, "
        "requirements, plan, steps, concept). They are the basis for this task. They are in "
        f"{DIR_IN_RUN}/ in your working directory (start with {DIR_IN_RUN}/INDEX.md; do not edit or commit "
        "them). Follow them; the handoff is the requirements: do what it says, and where it leaves something open, "
        "make a sensible choice and note it. If the task contradicts them, say so in your summary. "
        "Platform rules still apply.",
    ]
    budget = PROMPT_QUOTE_CHARS
    for d in sorted(docs, key=lambda d: 0 if "handoff" in d["kinds"] else 1 if "requirements" in d["kinds"] else 2):
        if budget <= 0 or not {"handoff", "requirements"} & set(d["kinds"]):
            continue
        try:
            text = (store_dir(project_id) / d["file"]).read_text()
        except OSError:
            continue
        quote = text[:budget]
        budget -= len(quote)
        more = "" if len(quote) == len(text) else f"\n[… cut here; read the whole file {DIR_IN_RUN}/{d['file']}]"
        lines += ["", f"<kickoff_document path=\"{d['path']}\">", quote + more, "</kickoff_document>"]
    return "\n".join(lines)
