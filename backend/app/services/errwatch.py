"""Every unexpected exception of the api and the workers reaches self-repair (ADR-253).

Until now only a failing task job was counted. A timed check, a conversation, a video or an api call that broke wrote a
traceback into a log nobody reads. The code already logs these with `log.exception`, so a logging handler sees them all,
also the ones written later. It only puts them in a queue: a thread of its own writes them down, never the transaction
that has just failed."""

from __future__ import annotations

import contextlib
import logging
import queue
import threading
import time
import traceback
from collections.abc import Iterator
from dataclasses import dataclass

from starlette.websockets import WebSocketDisconnect

from app.services.errors import DomainError

log = logging.getLogger(__name__)

EVERY = 5.0            # seconds between two writes
QUIET = 300.0          # an error seen twice is then written down at most this often, with its count


@dataclass
class _Seen:
    source: str
    step: str
    error: str
    trace: str


_queue: queue.Queue[_Seen] = queue.Queue(maxsize=200)
_mine = threading.local()   # set while this module writes: its own trouble is not reported again
_written: dict[str, tuple[int, float, int]] = {}   # signature -> times written, when last, occurrences since


def note(source: str, step: str, exc: BaseException) -> None:
    """Remember this exception once, however many places log it on its way up."""
    if getattr(_mine, "busy", False) or getattr(exc, "_aiops_noted", False) or \
            isinstance(exc, DomainError | WebSocketDisconnect):   # a refusal in words; somebody closed the page
        return
    with contextlib.suppress(Exception):   # a class without a __dict__
        exc._aiops_noted = True  # type: ignore[attr-defined]
    trace = "".join(traceback.format_exception(exc))
    with contextlib.suppress(queue.Full):
        _queue.put_nowait(_Seen(source, step, f"{type(exc).__name__}: {exc}", trace))


class _Handler(logging.Handler):
    def __init__(self, source: str) -> None:
        super().__init__(logging.ERROR)
        self.source = source

    def emit(self, record: logging.LogRecord) -> None:
        exc = record.exc_info[1] if record.exc_info else None
        if isinstance(exc, Exception):
            # The message's template, not the message: that may hold a title or a path.
            note(self.source, str(record.msg)[:100], exc)


@contextlib.contextmanager
def watching(source: str) -> Iterator[None]:
    """Listen to the log of this process. uvicorn keeps its own log apart from the rest (websocket errors)."""
    handler = _Handler(source)
    root = logging.getLogger()
    # Python prints warnings and errors by itself only while nobody handles them. The handler above counts as one, so
    # since ADR-253 the api's container log had neither its warnings nor its tracebacks. (The worker sets up its own.)
    printer = logging.StreamHandler() if not root.handlers else None
    if printer is not None:
        printer.setLevel(logging.WARNING)
        printer.setFormatter(logging.Formatter("%(asctime)s %(name)s %(levelname)s %(message)s"))
        root.addHandler(printer)
    loggers = [root, logging.getLogger("uvicorn.error")]
    for logger in loggers:
        logger.addHandler(handler)
    try:
        yield
    finally:
        for logger in loggers:
            logger.removeHandler(handler)
        if printer is not None:
            root.removeHandler(printer)


def flush() -> int:
    """Write down what is in the queue. Returns how many were written."""
    from app.db import session_scope
    from app.services import selfrepair

    n = 0
    _mine.busy = True
    try:
        while True:
            try:
                item = _queue.get_nowait()
            except queue.Empty:
                return n
            sig = selfrepair.signature(selfrepair.clean(item.error), item.trace)[0]
            times, last, more = _written.get(sig, (0, 0.0, 0))
            if times >= selfrepair.REPEATS and time.monotonic() - last < QUIET:
                _written[sig] = (times, last, more + 1)
                continue
            try:
                with session_scope() as s:
                    selfrepair.report(s, task=None, job_kind=item.step, error=item.error, trace=item.trace,
                                      source=item.source, count=1 + more)
            except Exception as exc:  # noqa: BLE001 - the database may be what is broken
                log.warning("could not write down an error: %s", type(exc).__name__)
                continue
            _written[sig] = (times + 1, time.monotonic(), 0)
            n += 1
    finally:
        _mine.busy = False


def reset() -> None:
    """For tests: nothing seen yet."""
    while not _queue.empty():
        _queue.get_nowait()
    _written.clear()


def start(stopping: threading.Event) -> threading.Thread:
    def run() -> None:
        while not stopping.wait(EVERY):
            flush()

    thread = threading.Thread(target=run, daemon=True, name="error-watch")
    thread.start()
    return thread
