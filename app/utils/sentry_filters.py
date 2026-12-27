"""
Keep expected conditions out of Sentry: shutdown noise and anonymous visits.

When the process is stopped after startup finished, a cancelled ASGI lifespan
task makes uvicorn log the CancelledError traceback at ERROR, and Sentry's
logging integration turns it into an event. That is shutdown noise; the log
line still reaches stdout/Loki. A cancellation before lifespan startup has
finished is a real startup failure and is always reported, and so is any
shutdown failure whose raised exception is not the CancelledError itself.
"""

from __future__ import annotations

import asyncio
import re
from pathlib import PurePath
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from sentry_sdk.types import Event, Hint

# uvicorn logs lifespan.startup.failed / lifespan.shutdown.failed and
# "Exception in 'lifespan' protocol" from this module only.
_UVICORN_LIFESPAN_MODULE = ("uvicorn", "lifespan", "on.py")

# Last line of a formatted traceback whose raised exception is a
# CancelledError, with or without a message (anyio cancel scopes add one).
_CANCELLED_LINE = re.compile(r"(?:asyncio\.(?:exceptions\.)?)?CancelledError(?::.*)?")

_INSTALLED = False
_startup_complete = False


def mark_lifespan_startup_complete() -> None:
    """Record that lifespan startup finished; later lifespan cancels are shutdown."""
    global _startup_complete
    _startup_complete = True


def _logged_by_uvicorn_lifespan(hint: Hint | None) -> bool:
    record = hint.get("log_record") if isinstance(hint, dict) else None
    pathname = getattr(record, "pathname", None)
    if not isinstance(pathname, str):
        return False
    return PurePath(pathname).parts[-3:] == _UVICORN_LIFESPAN_MODULE


def _message_texts(event: Event) -> list[str]:
    texts: list[str] = []
    message = event.get("message")
    if isinstance(message, str):
        texts.append(message)
    logentry = event.get("logentry")
    if isinstance(logentry, dict):
        texts.extend(
            logentry[key]
            for key in ("message", "formatted")
            if isinstance(logentry.get(key), str)
        )
    return texts


def _ends_in_cancellation(text: str) -> bool:
    """Return True if the last line of a traceback text is a CancelledError."""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return bool(lines) and _CANCELLED_LINE.fullmatch(lines[-1]) is not None


def _is_cancellation(event: Event, hint: Hint | None) -> bool:
    """
    Return True only if the exception that ended the lifespan is a CancelledError.

    A CancelledError earlier in the chain does not count: asyncio.timeout()
    raises TimeoutError from one, and that is a real shutdown failure.
    """
    exc_info = hint.get("exc_info") if isinstance(hint, dict) else None
    exc = exc_info[1] if isinstance(exc_info, tuple) and len(exc_info) == 3 else None
    if exc is not None:
        return isinstance(exc, asyncio.CancelledError)
    exception = event.get("exception")
    values = exception.get("values") if isinstance(exception, dict) else None
    if values:
        # Sentry lists chained exceptions oldest first; the raised one is last.
        raised = values[-1]
        return isinstance(raised, dict) and raised.get("type") == "CancelledError"
    # starlette sends the formatted traceback as the lifespan failure message.
    return any(_ends_in_cancellation(text) for text in _message_texts(event))


def event_is_lifespan_shutdown_cancel(event: Event, hint: Hint | None) -> bool:
    """Return True for a lifespan CancelledError logged after startup finished."""
    return (
        _startup_complete
        and _logged_by_uvicorn_lifespan(hint)
        and _is_cancellation(event, hint)
    )


def event_is_anonymous_request(hint: Hint | None) -> bool:
    """
    Return True for usso's log line about a request without valid credentials.

    usso logs it at ERROR only when the caller passed raise_exception=False,
    so anonymous is allowed there (the public pay link). Matched by function,
    not by the "usso" logger, so its real errors are still reported.
    """
    record = hint.get("log_record") if isinstance(hint, dict) else None
    return (
        getattr(record, "name", None) == "usso"
        and getattr(record, "funcName", None) == "_handle_exception"
    )


def drop_anonymous_request_event(event: Event, hint: Hint) -> Event | None:
    """Drop usso's anonymous-request log line; keep every other event."""
    return None if event_is_anonymous_request(hint) else event


def drop_lifespan_shutdown_event(event: Event, hint: Hint) -> Event | None:
    """Drop lifespan shutdown cancellation; keep every other event."""
    if event_is_lifespan_shutdown_cancel(event, hint):
        return None
    return event


def install_sentry_filters() -> bool:
    """Attach the filters to the process-wide Sentry scope if Sentry is active."""
    global _INSTALLED
    if _INSTALLED:
        return True
    try:
        import sentry_sdk
    except ImportError:
        return False
    if not sentry_sdk.get_client().is_active():
        return False
    scope = sentry_sdk.get_global_scope()
    scope.add_event_processor(drop_lifespan_shutdown_event)
    scope.add_event_processor(drop_anonymous_request_event)
    _INSTALLED = True
    return True
