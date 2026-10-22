"""
A stop signal lets in-flight requests finish before the server exits.

The server runs in a subprocess through main.serve()/main.build_config(), the
same path as `python main.py`, with a small app that has one slow endpoint.
"""

from __future__ import annotations

import os
import signal
import socket
import subprocess  # ruff: ignore[suspicious-subprocess-import]
import sys
import textwrap
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx
import pytest

import main

APP_DIR = Path(__file__).resolve().parent.parent

SERVER_SCRIPT = textwrap.dedent(
    """
    import asyncio
    import logging
    import sys
    from contextlib import asynccontextmanager
    from pathlib import Path

    from fastapi import FastAPI

    import main

    port = int(sys.argv[1])
    started_marker = Path(sys.argv[2])


    @asynccontextmanager
    async def lifespan(_app):
        yield
        logging.warning("test app lifespan shutdown")


    app = FastAPI(lifespan=lifespan)


    @app.get("/ping")
    async def ping():
        return {"ok": True}


    @app.get("/slow")
    async def slow():
        started_marker.write_text("started")
        await asyncio.sleep(1.5)
        logging.warning("slow request finished")
        return {"done": True}


    asyncio.run(main.serve(main.build_config(app, host="127.0.0.1", port=port)))
    """
)


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _wait_until_serving(proc: subprocess.Popen[str], base_url: str) -> None:
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            pytest.fail(f"server exited early:\n{proc.communicate()[0]}")
        try:
            if httpx.get(f"{base_url}/ping", timeout=1).status_code == 200:
                return
        except httpx.TransportError:
            pass
        time.sleep(0.1)
    proc.kill()
    pytest.fail(f"server did not start:\n{proc.communicate()[0]}")


def _wait_for_file(path: Path) -> None:
    deadline = time.monotonic() + 10
    while not path.exists():
        if time.monotonic() > deadline:
            pytest.fail("slow request never reached the app")
        time.sleep(0.05)


@pytest.mark.parametrize("stop_signal", [signal.SIGTERM, signal.SIGINT])
def test_stop_signal_drains_in_flight_request(
    tmp_path: Path, stop_signal: signal.Signals
) -> None:
    script = tmp_path / "graceful_server.py"
    script.write_text(SERVER_SCRIPT)
    marker = tmp_path / "slow-started"
    port = _free_port()
    base_url = f"http://127.0.0.1:{port}"
    env = {
        **os.environ,
        "PYTHONPATH": str(APP_DIR),
        "GRACEFUL_SHUTDOWN_SECONDS": "10",
    }
    env.pop("SENTRY_DSN", None)

    proc = subprocess.Popen(  # ruff: ignore[subprocess-without-shell-equals-true]
        [sys.executable, str(script), str(port), str(marker)],
        cwd=APP_DIR,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        _wait_until_serving(proc, base_url)
        with ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(httpx.get, f"{base_url}/slow", timeout=30)
            _wait_for_file(marker)
            proc.send_signal(stop_signal)
            response = pending.result(timeout=30)
        output, _ = proc.communicate(timeout=30)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.communicate()

    assert response.status_code == 200, output
    assert response.json() == {"done": True}
    assert proc.returncode == 0, output
    assert "CancelledError" not in output, output
    assert "Traceback" not in output, output
    assert f"Received stop signal {int(stop_signal)}" in output, output
    assert "Application shutdown complete." in output, output
    # The request finished before lifespan shutdown, which ran before the
    # final log line.
    assert (
        output.index("slow request finished")
        < output.index("test app lifespan shutdown")
        < output.index("Shutdown complete.")
    ), output


def test_build_config_sets_graceful_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GRACEFUL_SHUTDOWN_SECONDS", "12.5")

    config = main.build_config("main:app")

    assert config.timeout_graceful_shutdown == pytest.approx(12.5)
    assert config.port == 8000
    assert config.host == "0.0.0.0"  # ruff: ignore[hardcoded-bind-all-interfaces]


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, main.DEFAULT_GRACEFUL_SHUTDOWN_SECONDS),
        ("", main.DEFAULT_GRACEFUL_SHUTDOWN_SECONDS),
        ("40", 40.0),
        ("abc", main.DEFAULT_GRACEFUL_SHUTDOWN_SECONDS),
        ("0", main.DEFAULT_GRACEFUL_SHUTDOWN_SECONDS),
        ("-5", main.DEFAULT_GRACEFUL_SHUTDOWN_SECONDS),
        ("inf", main.DEFAULT_GRACEFUL_SHUTDOWN_SECONDS),
    ],
)
def test_graceful_shutdown_seconds(
    monkeypatch: pytest.MonkeyPatch, raw: str | None, expected: float
) -> None:
    if raw is None:
        monkeypatch.delenv("GRACEFUL_SHUTDOWN_SECONDS", raising=False)
    else:
        monkeypatch.setenv("GRACEFUL_SHUTDOWN_SECONDS", raw)

    assert main.graceful_shutdown_seconds() == expected
