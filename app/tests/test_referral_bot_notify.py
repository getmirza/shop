from decimal import Decimal
from unittest.mock import patch

import httpx
import pytest

from apps.rewards import notify
from server.config import Settings


@pytest.mark.asyncio
async def test_posts_reward_to_bot_with_key() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"status": "sent"})

    real = httpx.AsyncClient
    with (
        patch.object(Settings, "bot_webhook_api_key", "k"),
        patch.object(Settings, "bot_base_url", "http://bot/api/bot/v1"),
        patch.object(
            notify.httpx,
            "AsyncClient",
            lambda **kw: real(transport=httpx.MockTransport(handler), **kw),
        ),
    ):
        await notify.notify_bot_referral_reward(
            referrer_user_id="r", invitee_user_id="i", coins=Decimal("30")
        )

    (request,) = seen
    assert str(request.url) == "http://bot/api/bot/v1/billing/referral-reward"
    assert request.headers["x-api-key"] == "k"
    assert (
        request.read() == b'{"referrer_user_id":"r","invitee_user_id":"i","coins":"30"}'
    )


@pytest.mark.asyncio
async def test_bot_failure_is_swallowed() -> None:
    real = httpx.AsyncClient
    with (
        patch.object(Settings, "bot_webhook_api_key", "k"),
        patch.object(
            notify.httpx,
            "AsyncClient",
            lambda **kw: real(
                transport=httpx.MockTransport(lambda _r: httpx.Response(500)), **kw
            ),
        ),
    ):
        await notify.notify_bot_referral_reward(
            referrer_user_id="r", invitee_user_id="i", coins=Decimal(30)
        )


@pytest.mark.asyncio
async def test_missing_key_skips_call() -> None:
    with (
        patch.object(Settings, "bot_webhook_api_key", ""),
        patch.object(notify.httpx, "AsyncClient") as cls,
    ):
        await notify.notify_bot_referral_reward(
            referrer_user_id="r", invitee_user_id="i", coins=Decimal(30)
        )
    cls.assert_not_called()
