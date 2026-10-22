import asyncio
import contextlib
import logging
import math
import os
import signal
import sys
from collections.abc import Awaitable, Callable
from pathlib import Path
from types import FrameType

import uvicorn

from server.server import app

__all__ = ["app"]

DEFAULT_GRACEFUL_SHUTDOWN_SECONDS = 25.0


def graceful_shutdown_seconds() -> float:
    """Return how long uvicorn may drain in-flight requests after a stop signal."""
    raw = os.getenv("GRACEFUL_SHUTDOWN_SECONDS", "").strip()
    if not raw:
        return DEFAULT_GRACEFUL_SHUTDOWN_SECONDS
    try:
        seconds = float(raw)
    except ValueError:
        seconds = math.nan
    if not math.isfinite(seconds) or seconds <= 0:
        logging.warning(
            "Invalid GRACEFUL_SHUTDOWN_SECONDS=%r; using %s",
            raw,
            DEFAULT_GRACEFUL_SHUTDOWN_SECONDS,
        )
        return DEFAULT_GRACEFUL_SHUTDOWN_SECONDS
    return seconds


class GracefulServer(uvicorn.Server):
    """Uvicorn server that logs the stop signal before it starts draining."""

    def handle_exit(self, sig: int, frame: FrameType | None) -> None:
        if not self.should_exit:
            # This runs as a signal handler: log from the event loop instead of
            # writing to the log stream here (re-entrant write on stderr).
            # Without a running loop there is nothing left to drain or log.
            with contextlib.suppress(RuntimeError):
                asyncio.get_running_loop().call_soon_threadsafe(
                    logging.info,
                    "Received stop signal %d. Initiating graceful shutdown...",
                    sig,
                )
        super().handle_exit(sig, frame)


def build_config(
    app_target: str | Callable[..., Awaitable[None]],
    *,
    host: str = "0.0.0.0",  # ruff: ignore[hardcoded-bind-all-interfaces]
    port: int = 8000,
) -> uvicorn.Config:
    return uvicorn.Config(
        app_target,
        host=host,
        port=port,
        access_log=True,
        workers=1,
        timeout_graceful_shutdown=graceful_shutdown_seconds(),
    )


async def serve(config: uvicorn.Config) -> None:
    """Serve until SIGTERM/SIGINT, then drain requests and run lifespan shutdown."""
    server = GracefulServer(config)
    # uvicorn owns SIGINT/SIGTERM while serve() runs. Once its graceful
    # shutdown is done it re-raises the signal to the handler that was set
    # before serve(). Pre-registering the server's own handler covers a signal
    # that arrives before uvicorn takes over and absorbs that replay, which
    # would otherwise kill the process (SIGTERM default action) or raise
    # KeyboardInterrupt (SIGINT) before "Shutdown complete." is logged.
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, server.handle_exit)
    await server.serve()
    logging.info("Shutdown complete.")


async def main() -> None:
    module = Path(__file__).stem
    await serve(build_config(f"{module}:app"))


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except Exception:
        logging.exception("Unexpected exception occurred")
        sys.exit(1)
