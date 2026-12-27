"""
The lifespan Sentry filter drops shutdown cancellation only.

The lifespan runs through uvicorn's real LifespanOn and starlette's lifespan
handler, so the events have the same shape as SHOP-3.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncGenerator, Awaitable, Callable, Generator
from contextlib import asynccontextmanager

import pytest
import sentry_sdk
import uvicorn
from fastapi import FastAPI
from sentry_sdk.envelope import Envelope
from sentry_sdk.integrations.logging import LoggingIntegration
from sentry_sdk.transport import Transport
from uvicorn.lifespan.on import LifespanOn

from utils import sentry_filters


class _CaptureTransport(Transport):
    def __init__(self, events: list[dict]) -> None:
        super().__init__()
        self.events = events

    def capture_envelope(self, envelope: Envelope) -> None:
        event = envelope.get_event()
        if event is not None:
            self.events.append(event)


@pytest.fixture
def sentry_events(monkeypatch: pytest.MonkeyPatch) -> Generator[list[dict]]:
    """Run a real Sentry client whose events are captured in a list."""
    events: list[dict] = []
    monkeypatch.setattr(sentry_filters, "_INSTALLED", False)
    monkeypatch.setattr(sentry_filters, "_startup_complete", False)
    scope = sentry_sdk.get_global_scope()
    previous_client = scope.client
    # install_sentry_filters() adds to the process-wide scope: give each test
    # its own processor list so the filter does not pile up across tests.
    monkeypatch.setattr(scope, "_event_processors", list(scope._event_processors))
    sentry_sdk.init(
        dsn="https://public@sentry.invalid/1",
        transport=_CaptureTransport(events),
        default_integrations=False,
        auto_enabling_integrations=False,
        integrations=[LoggingIntegration(level=None, event_level=logging.ERROR)],
    )
    assert sentry_filters.install_sentry_filters()
    yield events
    sentry_sdk.get_client().close()
    scope.set_client(previous_client)


def _event_text(event: dict) -> str:
    logentry = event.get("logentry") or {}
    values = (event.get("exception") or {}).get("values") or []
    return " ".join([
        str(logentry.get("message") or ""),
        *(str(value.get("type")) for value in values),
    ])


def _app(
    *,
    startup_gate: asyncio.Event | None = None,
    shutdown_error: Exception | None = None,
    on_shutdown: Callable[[], Awaitable[None]] | None = None,
) -> FastAPI:
    """App whose lifespan marks startup the same way server.server does."""

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncGenerator[None]:
        if startup_gate is not None:
            await startup_gate.wait()
        sentry_filters.mark_lifespan_startup_complete()
        yield  # ruff: ignore[fallible-context-manager]
        if on_shutdown is not None:
            await on_shutdown()
        if shutdown_error is not None:
            raise shutdown_error

    return FastAPI(lifespan=lifespan)


async def _close_with_timeout() -> None:
    # A datasource close bounded by asyncio.timeout(): the TimeoutError it
    # raises is chained to the CancelledError the timeout used internally.
    async with asyncio.timeout(0.01):
        await asyncio.sleep(5)


def _lifespan(app: FastAPI) -> LifespanOn:
    return LifespanOn(uvicorn.Config(app, lifespan="on", log_config=None))


@pytest.fixture(autouse=True)
def uvicorn_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> Generator[list[logging.LogRecord]]:
    """
    Collect uvicorn.error records.

    Settings.config_logger() disables loggers that already exist and uvicorn's
    own log config re-enables them; main.py runs both, so do the same here.
    """
    records: list[logging.LogRecord] = []
    handler = logging.Handler(level=logging.ERROR)
    handler.emit = records.append
    logger = logging.getLogger("uvicorn.error")
    monkeypatch.setattr(logger, "disabled", False)
    logger.addHandler(handler)
    yield records
    logger.removeHandler(handler)


async def _cancel_lifespan_task() -> None:
    for _ in range(200):
        tasks = [
            task
            for task in asyncio.all_tasks()
            if task.get_coro().__qualname__ == "LifespanOn.main"
        ]
        if tasks:
            break
        await asyncio.sleep(0.01)
    assert len(tasks) == 1
    await asyncio.sleep(0.05)  # let it reach its await point
    tasks[0].cancel()
    await asyncio.gather(tasks[0], return_exceptions=True)


async def test_shutdown_cancel_is_dropped_but_still_logged(
    sentry_events: list[dict], uvicorn_errors: list[logging.LogRecord]
) -> None:
    lifespan = _lifespan(_app())
    await lifespan.startup()
    assert not lifespan.should_exit

    # What the old main.py did on SIGTERM: cancel while lifespan waits.
    await _cancel_lifespan_task()

    assert lifespan.shutdown_failed
    assert any("CancelledError" in r.getMessage() for r in uvicorn_errors)
    assert sentry_events == []


async def test_startup_cancel_is_reported(sentry_events: list[dict]) -> None:
    lifespan = _lifespan(_app(startup_gate=asyncio.Event()))
    startup = asyncio.create_task(lifespan.startup())

    await _cancel_lifespan_task()
    await asyncio.wait_for(startup, timeout=5)

    assert lifespan.startup_failed
    assert any("CancelledError" in _event_text(event) for event in sentry_events)


async def test_lifespan_shutdown_error_is_reported(sentry_events: list[dict]) -> None:
    lifespan = _lifespan(_app(shutdown_error=RuntimeError("datasource close failed")))
    await lifespan.startup()

    await lifespan.shutdown()

    assert lifespan.shutdown_failed
    assert any("datasource close failed" in _event_text(e) for e in sentry_events)


async def test_lifespan_shutdown_timeout_chained_to_cancel_is_reported(
    sentry_events: list[dict], uvicorn_errors: list[logging.LogRecord]
) -> None:
    lifespan = _lifespan(_app(on_shutdown=_close_with_timeout))
    await lifespan.startup()

    await lifespan.shutdown()

    assert lifespan.shutdown_failed
    traceback_text = "\n".join(r.getMessage() for r in uvicorn_errors)
    assert "CancelledError" in traceback_text
    assert "TimeoutError" in traceback_text
    assert any("TimeoutError" in _event_text(e) for e in sentry_events)


@pytest.mark.parametrize(
    ("last_line", "dropped"),
    [
        ("asyncio.exceptions.CancelledError", True),
        ("asyncio.exceptions.CancelledError: Cancelled by cancel scope 7f3a", True),
        ("TimeoutError", False),
        ("RuntimeError: CancelledError while closing", False),
    ],
)
def test_only_a_raised_cancel_counts_as_shutdown_noise(
    monkeypatch: pytest.MonkeyPatch, last_line: str, dropped: bool
) -> None:
    monkeypatch.setattr(sentry_filters, "_startup_complete", True)
    text = (
        "Traceback (most recent call last):\n"
        '  File "/app/server/server.py", line 1, in lifespan\n'
        "asyncio.exceptions.CancelledError\n\n"
        "During handling of the above exception, another exception occurred:\n\n"
        f"Traceback (most recent call last):\n{last_line}\n"
    )
    record = logging.LogRecord(
        "uvicorn.error",
        logging.ERROR,
        "/venv/lib/python3.13/site-packages/uvicorn/lifespan/on.py",
        1,
        text,
        None,
        None,
    )
    event = {"logentry": {"message": text, "formatted": text}}

    kept = sentry_filters.drop_lifespan_shutdown_event(event, {"log_record": record})

    assert (kept is None) is dropped


def test_request_cancel_after_startup_is_reported(
    sentry_events: list[dict],
) -> None:
    sentry_filters.mark_lifespan_startup_complete()

    # uvicorn logs this when the graceful timeout cancels a running request.
    logging.getLogger("uvicorn.error").error(
        "Exception in ASGI application\n", exc_info=asyncio.CancelledError()
    )

    assert len(sentry_events) == 1
    assert "CancelledError" in _event_text(sentry_events[0])


def test_install_needs_an_active_client(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sentry_filters, "_INSTALLED", False)
    scope = sentry_sdk.get_global_scope()
    previous_client = scope.client
    scope.set_client(None)
    try:
        assert sentry_filters.install_sentry_filters() is False
    finally:
        scope.set_client(previous_client)


async def test_service_lifespan_marks_startup_after_base_startup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server import server

    seen: list[bool] = []
    monkeypatch.setattr(sentry_filters, "_startup_complete", False)

    @asynccontextmanager
    async def base_lifespan(**_kwargs: object) -> AsyncGenerator[None]:
        seen.append(sentry_filters._startup_complete)
        yield

    monkeypatch.setattr(server.app_factory, "lifespan", base_lifespan)

    async with server.lifespan(server.app):
        assert seen == [False]
        assert sentry_filters._startup_complete


def test_anonymous_request_is_not_reported_as_a_code_error(
    sentry_events: list[dict], monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    Regression (SHOP, issue 157): a buyer opening the public pay link has no
    token. usso logs that at ERROR when the caller allows anonymous users,
    which filed a Sentry event although the payment went through.
    """
    from usso.exceptions import _handle_exception

    # Enabled in production; disabled here when an earlier import configured logging.
    monkeypatch.setattr(logging.getLogger("usso"), "disabled", False)
    _handle_exception(
        "Unauthorized", message="No token provided", raise_exception=False
    )
    assert sentry_events == []

    logging.getLogger("usso").error("usso server is unreachable")
    assert len(sentry_events) == 1
