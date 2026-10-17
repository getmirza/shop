"""Agent tokens are reused instead of re-minted on every accounting call."""

import asyncio
import base64
import json
import time

import pytest

from utils import accounting


def _token(exp: float | None) -> str:
    payload = {} if exp is None else {"exp": int(exp)}
    body = base64.urlsafe_b64encode(json.dumps(payload).encode()).rstrip(b"=")
    return f"h.{body.decode()}.s"


@pytest.fixture
def exchanges(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    calls: list[list[str]] = []

    async def fake_exchange(self: object, scopes: list[str]) -> str:
        del self
        calls.append(scopes)
        await asyncio.sleep(0)
        return _token(time.time() + 600)

    accounting.clear_token_cache()
    monkeypatch.setenv("AGENT_ID", "agent-1")
    monkeypatch.setenv("AGENT_PRIVATE_KEY", "unused-in-tests")
    monkeypatch.setattr(accounting.AccountingClient, "_exchange", fake_exchange)
    yield calls
    accounting.clear_token_cache()


@pytest.mark.asyncio
async def test_same_scopes_reuse_one_token(exchanges: list[list[str]]) -> None:
    for _ in range(5):
        async with accounting.AccountingClient("tenant-1") as client:
            token = await client.get_token("create:finance/saas/enrollment")
            assert client.headers["Authorization"] == f"Bearer {token}"

    assert exchanges == [["create:finance/saas/enrollment"]]


@pytest.mark.asyncio
async def test_concurrent_requests_exchange_once(exchanges: list[list[str]]) -> None:
    async def one() -> str:
        async with accounting.AccountingClient("tenant-1") as client:
            return await client.get_token("read:finance/ipg/payment")

    tokens = await asyncio.gather(*[one() for _ in range(20)])

    assert len(set(tokens)) == 1
    assert len(exchanges) == 1


@pytest.mark.asyncio
async def test_scope_order_does_not_matter(exchanges: list[list[str]]) -> None:
    async with accounting.AccountingClient("tenant-1") as client:
        await client.get_token(["b:scope", "a:scope"])
        await client.get_token(["a:scope", "b:scope"])

    assert len(exchanges) == 1


@pytest.mark.asyncio
async def test_tenants_and_scopes_are_isolated(exchanges: list[list[str]]) -> None:
    async with accounting.AccountingClient("tenant-1") as client:
        await client.get_token("read:x")
        await client.get_token("create:y")
    async with accounting.AccountingClient("tenant-2") as client:
        await client.get_token("read:x")

    assert len(exchanges) == 3


@pytest.mark.asyncio
async def test_token_near_expiry_is_refreshed(
    exchanges: list[list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    async with accounting.AccountingClient("tenant-1") as client:
        await client.get_token("read:x")

    # Move past exp - margin: the cached token must not be reused.
    real_time = time.time
    monkeypatch.setattr(accounting.time, "time", lambda: real_time() + 560)
    async with accounting.AccountingClient("tenant-1") as client:
        await client.get_token("read:x")

    assert len(exchanges) == 2


@pytest.mark.asyncio
async def test_failed_exchange_is_not_cached(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = 0

    async def flaky_exchange(self: object, scopes: list[str]) -> str:
        nonlocal calls
        del self, scopes
        await asyncio.sleep(0)
        calls += 1
        if calls == 1:
            raise RuntimeError("429")
        return _token(time.time() + 600)

    accounting.clear_token_cache()
    monkeypatch.setenv("AGENT_ID", "agent-1")
    monkeypatch.setenv("AGENT_PRIVATE_KEY", "unused-in-tests")
    monkeypatch.setattr(accounting.AccountingClient, "_exchange", flaky_exchange)

    async with accounting.AccountingClient("tenant-1") as client:
        with pytest.raises(RuntimeError):
            await client.get_token("read:x")
        await client.get_token("read:x")

    assert calls == 2
    accounting.clear_token_cache()


def test_expiry_falls_back_for_unreadable_tokens() -> None:
    now = 1_000.0
    assert accounting._token_expiry("not-a-jwt", now) == now + 120
    assert accounting._token_expiry(_token(None), now) == now + 120
    assert accounting._token_expiry(_token(now + 600), now) == now + 540
