"""Observation of production LLM calls for evaluation runs (#518, stage S6).

``install()`` wraps ``LlmApiClient.chat_prompt`` once per process. The wrapper
only observes: the request body, the raw reply or the exception, the duration,
the *purpose* of the call (which production stage made it) and the
*transport class* of a failure are recorded; the request, the reply and the
exception are passed on unchanged. The authorisation header is never seen by
the wrapper (it is added inside ``chat_prompt``), so no credential can reach
an evaluation artifact through the trace.

Transport classes (used by the retry policy of ``eval_runner``):

- ``unsent``: the connection could not be established (DNS failure,
  connection refused, TLS failure, connect timeout). The request was
  demonstrably not sent; the model cannot have processed it.
- ``timeout``: the request may have been sent but no reply arrived in time.
  Ambiguous: the model may have processed it.
- ``interrupted``: the connection broke after sending (server disconnect,
  OS error mid-request). Ambiguous.
- ``received``: an HTTP reply was received (an error status, or a reply that
  could not be read as JSON).
- ``unknown``: any other exception.

``classify_exception`` is pure and tested with simulated exceptions only.
"""

from __future__ import annotations

import asyncio
import sys
import time
from collections.abc import Callable
from datetime import UTC, datetime

TRANSPORT_CLASSES = ("unsent", "timeout", "interrupted", "received", "unknown")
# Module of a production frame -> purpose of the LLM call (first match wins,
# walking from the caller outwards).
PURPOSES = (
    ("integreat_chat.bescheidcheck.services.classification", "classification"),
    ("integreat_chat.bescheidcheck.services.extraction", "extraction"),
    ("integreat_chat.bescheidcheck.services.page_order", "page_ordering"),
    ("integreat_chat.bescheidcheck.services.translation", "translation"),
    ("integreat_chat.bescheidcheck.services.counselor", "counseling"),
    ("integreat_chat.bescheidcheck.services.explanation", "explanation"),
)
_MARK = "_eval_llm_trace_take"


def now() -> str:
    return datetime.now(UTC).isoformat()


def classify_exception(exc: BaseException) -> str:
    """Transport class of an exception raised by ``chat_prompt``."""
    import aiohttp

    from integreat_chat.chatanswers.services.llmapi import LlmClientError

    if isinstance(exc, LlmClientError):
        return "received" if exc.status is not None else "unknown"
    connect_timeout = getattr(aiohttp, "ConnectionTimeoutError", None)
    if connect_timeout is not None and isinstance(exc, connect_timeout):
        return "unsent"
    if isinstance(exc, aiohttp.ClientConnectorError):  # DNS, refused, TLS
        return "unsent"
    if isinstance(exc, (asyncio.TimeoutError, TimeoutError)):
        return "timeout"
    if isinstance(exc, aiohttp.ContentTypeError):
        return "received"
    if isinstance(exc, (aiohttp.ServerDisconnectedError, aiohttp.ClientPayloadError,
                        aiohttp.ClientOSError, ConnectionError)):
        return "interrupted"
    return "unknown"


def purpose_of(frame) -> str:
    """Production stage that made the call (walks the coroutine call chain)."""
    while frame is not None:
        name = frame.f_globals.get("__name__", "")
        for module, purpose in PURPOSES:
            if name == module:
                return purpose
        frame = frame.f_back
    return "other"


def install() -> Callable[[], list[dict]]:
    """Wrap ``LlmApiClient.chat_prompt``; return ``take()`` (returns and clears)."""
    from integreat_chat.chatanswers.services import llmapi

    current = llmapi.LlmApiClient.chat_prompt
    installed = getattr(current, _MARK, None)
    if installed is not None:
        return installed
    calls: list[dict] = []
    original = current

    async def observed(self, session, prompt):
        entry = {"purpose": purpose_of(sys._getframe(1)), "request": prompt.as_dict(),
                 "started_at": now()}
        start = time.monotonic()
        try:
            raw = await original(self, session, prompt)
        except BaseException as exc:  # recorded, then re-raised unchanged
            entry.update({"duration_s": round(time.monotonic() - start, 3),
                          "transport": classify_exception(exc),
                          "error": {"type": type(exc).__name__, "message": str(exc)[:500],
                                    "status": getattr(exc, "status", None)}})
            calls.append(entry)
            raise
        entry.update({"duration_s": round(time.monotonic() - start, 3),
                      "transport": "received", "response": raw})
        calls.append(entry)
        return raw

    def take() -> list[dict]:
        out = list(calls)
        calls.clear()
        return out

    setattr(observed, _MARK, take)
    llmapi.LlmApiClient.chat_prompt = observed
    return take


def failure_class(calls: list[dict]) -> str | None:
    """Combined transport class of the failed calls of one attempt.

    ``unsent`` only if every failed call was unsent *and* no call of the
    attempt reached the server; otherwise the most ambiguous class wins.
    """
    failed = [c for c in calls if "error" in c]
    if not failed:
        return None
    if all(c["transport"] == "unsent" for c in failed) and \
            all("error" in c for c in calls):
        return "unsent"
    for kind in ("timeout", "interrupted", "unknown", "received"):
        if any(c["transport"] == kind for c in failed):
            return kind
    # Only unsent failures, but another call of the attempt was answered:
    # repeating the attempt repeats an answered request.
    return "partially_sent"
