"""Tell the bot a referrer earned a reward so it can congratulate them."""

import logging
from decimal import Decimal

import httpx

from server.config import Settings

logger = logging.getLogger(__name__)


async def notify_bot_referral_reward(
    *, referrer_user_id: str, invitee_user_id: str, coins: Decimal
) -> None:
    """Best effort: the coins are already granted, so a failure is only logged."""
    if not Settings.bot_webhook_api_key:
        logger.warning("BOT_WEBHOOK_API_KEY is not set; bot not notified")
        return
    payload = {
        "referrer_user_id": referrer_user_id,
        "invitee_user_id": invitee_user_id,
        "coins": format(coins, "f"),
    }
    try:
        async with httpx.AsyncClient(
            base_url=Settings.bot_base_url.rstrip("/"),
            headers={"x-api-key": Settings.bot_webhook_api_key},
            timeout=10,
        ) as client:
            response = await client.post("/billing/referral-reward", json=payload)
            response.raise_for_status()
    except httpx.HTTPError:
        logger.exception(
            "Could not notify the bot about the referral reward for %s",
            referrer_user_id,
        )
