"""
Keep lifespan shutdown cancellation out of Sentry.

When the process is stopped after startup finished, a cancelled ASGI lifespan
task makes uvicorn log the CancelledError traceback at ERROR, and Sentry's
logging integration turns it into an event. That is shutdown noise; the log
line still reaches stdout/Loki. A cancellation before lifespan startup has
finished is a real startup failure and is always reported.
"""

from __future__ import annotations

import asyncio
from pathlib import PurePath
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from sentry_sdk.types import Event, Hint

# uvicorn logs lifespan.startup.failed / lifespan.shutdown.failed and
# "Exception in 'lifespan' protocol" from this module only.
_UVICORN_LIFESPAN_MODULE = ("uvicorn", "lifespan", "on.py")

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


def _event_text(event: Event) -> str:
    parts: list[str] = []
    message = event.get("message")
    if isinstance(message, str):
        parts.append(message)
    logentry = event.get("logentry")
    if isinstance(logentry, dict):
        parts.extend(
            logentry[key]
            for key in ("message", "formatted")
            if isinstance(logentry.get(key), str)
        )
    exception = event.get("exception")
    values = exception.get("values") if isinstance(exception, dict) else None
    parts.extend(
        str(value.get("type") or "")
        for value in values or []
        if isinstance(value, dict)
    )
    return "\n".join(parts)


def _is_cancellation(event: Event, hint: Hint | None) -> bool:
    exc_info = hint.get("exc_info") if isinstance(hint, dict) else None
    exc = exc_info[1] if isinstance(exc_info, tuple) and len(exc_info) == 3 else None
    if isinstance(exc, asyncio.CancelledError):
        return True
    return "CancelledError" in _event_text(event)


def event_is_lifespan_shutdown_cancel(event: Event, hint: Hint | None) -> bool:
    """Return True for a lifespan CancelledError logged after startup finished."""
    return (
        _startup_complete
        and _logged_by_uvicorn_lifespan(hint)
        and _is_cancellation(event, hint)
    )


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
    sentry_sdk.get_global_scope().add_event_processor(drop_lifespan_shutdown_event)
    _INSTALLED = True
    return True
