"""
The lifespan Sentry filter drops shutdown cancellation only.

The lifespan runs through uvicorn's real LifespanOn and starlette's lifespan
handler, so the events have the same shape as SHOP-3.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncGenerator, Generator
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
    sentry_sdk.get_global_scope().set_client(None)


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
) -> FastAPI:
    """App whose lifespan marks startup the same way server.server does."""

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncGenerator[None]:
        if startup_gate is not None:
            await startup_gate.wait()
        sentry_filters.mark_lifespan_startup_complete()
        yield  # ruff: ignore[fallible-context-manager]
        if shutdown_error is not None:
            raise shutdown_error

    return FastAPI(lifespan=lifespan)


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
    sentry_sdk.get_global_scope().set_client(None)

    assert sentry_filters.install_sentry_filters() is False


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
