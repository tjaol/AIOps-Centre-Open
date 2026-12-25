"""Errors in the owner's browser: the platform's pages and the browser extension send them here (ADR-253).

Each sends only the error, its stack and its version, never an address, a question or page text; what a message quotes
is cut out again by selfrepair.clean. The place is found here: the first frame in our own code."""

from __future__ import annotations

import re

from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.services import browser_ext, selfrepair

# "at setPage (chrome-extension://id/panel.js:154:21)", "at https://host/assets/Insights-Ab3_x.js:1:200",
# Firefox / Safari: "setPage@https://host/assets/index-Ab3.js:1:200"
_FRAME = re.compile(r"(?:at (?:async )?(?P<fn>[^\s()]+) \(|(?P<fn2>[^\s@()]*)@|at (?:async )?)"
                    r"(?P<origin>(?:https?|chrome-extension)://[^/\s]+)/(?P<file>[^\s():?#]+)(?::\d+)*")
_OWN = {"web": re.compile(r"^assets/(.+?)(?:-[\w-]{8})?\.js$"), "extension": re.compile(r"^([\w-]+\.js)$")}


class ClientError(BaseModel):
    message: str = Field(min_length=1, max_length=2000)
    stack: str = Field(default="", max_length=8000)
    page: str = Field(default="", max_length=200)   # which page of ours, ids taken out
    components: str = Field(default="", max_length=4000)   # React's own trace


class ClientErrorsIn(BaseModel):
    version: str = Field(default="", max_length=60)
    stale: bool = False   # the web page is older than what the server hands out now
    errors: list[ClientError] = Field(max_length=10)


def place(source: str, stack: str) -> str:
    """"panel.js:setPage", or "" when no frame is ours (another extension working in our page)."""
    scheme = "chrome-extension://" if source == "extension" else "http"
    for m in _FRAME.finditer(stack):
        own = _OWN[source].match(m["file"]) if m["origin"].startswith(scheme) else None
        if own:
            fn = (m["fn"] or m["fn2"] or "").removeprefix("Object.").removeprefix("Module.")
            return f"{own[1]}:{fn}" if fn else own[1]
    return ""


def _older(version: str, than: str) -> bool:
    try:
        return tuple(map(int, version.split("."))) < tuple(map(int, than.split(".")))
    except ValueError:
        return False


def _short_frames(stack: str) -> str:
    """The addresses of our own files without the host, so they survive `clean`."""
    return re.sub(r"(?:https?|chrome-extension)://[^/\s]+/((?:assets/)?[\w.-]+\.js)", r"\1", stack)


def take(session: Session, source: str, body: ClientErrorsIn) -> int:
    """Returns how many were ours and written down."""
    n = 0
    stale = body.stale or (source == "extension" and _older(body.version, browser_ext.EXTENSION_VERSION))
    for e in body.errors:
        where = place(source, e.stack)
        if not where:
            continue
        trace = _short_frames(e.stack) + (f"\n\nComponents:\n{_short_frames(e.components)}" if e.components else "")
        selfrepair.report(session, task=None, job_kind=e.page, error=e.message, trace=trace, source=source,
                          where=where, version=body.version, stale=stale)
        n += 1
    return n
