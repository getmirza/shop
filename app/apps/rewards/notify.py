"""Tell users, and the bot, about gifts they received."""

import logging
from decimal import Decimal

import httpx
from ufaas.services import AccountingClient

from server.config import Settings

logger = logging.getLogger(__name__)

_PERSIAN_DIGITS = str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹")
_NOTIFICATION_SCOPE = "create:notification/notification/notification"

_MESSAGES = {
    "signup": (
        "هدیه‌ی ورود به میرزا",
        "{coins} سکه هدیه به حساب شما اضافه شد. این هدیه تا {days} روز اعتبار دارد.",
    ),
    "referral_invitee": (
        "هدیه‌ی دعوت",
        "{coins} سکه هدیه‌ی دعوت به حساب شما اضافه شد. "
        "این هدیه تا {days} روز اعتبار دارد.",
    ),
    "referral_referrer": (
        "هدیه‌ی دعوت از دوستان",
        "یکی از دوستان شما با دعوت شما ثبت‌نام کرد و {coins} سکه هدیه گرفتید. "
        "این هدیه تا {days} روز اعتبار دارد.",
    ),
}


def _fa(value: Decimal | int) -> str:
    text = format(value, "f") if isinstance(value, Decimal) else str(value)
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text.translate(_PERSIAN_DIGITS)


def gift_message(*, source: str, coins: Decimal, days: int) -> tuple[str, str]:
    """Return the Persian (title, message) for a gift of ``coins`` for ``days``."""
    title, template = _MESSAGES[source]
    return title, template.format(coins=_fa(coins), days=_fa(days))


async def _post_notification(tenant_id: str, payload: dict[str, object]) -> None:
    async with AccountingClient(tenant_id) as client:
        await client.get_token(_NOTIFICATION_SCOPE)
        response = await client.post(
            url=f"{Settings.notification_url.rstrip('/')}/notifications",
            json=payload,
        )
        response.raise_for_status()


# The referrer is announced by the bot's dedicated referral-reward message.
_BOT_GIFT_SOURCES = frozenset({"signup", "referral_invitee"})


async def _post_bot_gift(payload: dict[str, object]) -> None:
    async with httpx.AsyncClient(
        base_url=Settings.bot_base_url.rstrip("/"),
        headers={"x-api-key": Settings.bot_webhook_api_key},
        timeout=10,
    ) as client:
        response = await client.post("/billing/gift-notice", json=payload)
        response.raise_for_status()


async def _notify_bot_gift(
    *, user_id: str, source: str, coins: Decimal, days: int
) -> None:
    if not Settings.bot_webhook_api_key:
        logger.warning("BOT_WEBHOOK_API_KEY is not set; bot not notified")
        return
    try:
        await _post_bot_gift(
            {
                "user_id": user_id,
                "source": source,
                "coins": format(coins, "f"),
                "days": days,
            }
        )
    except Exception:
        logger.exception("Could not notify the bot about the %s gift", source)


async def notify_user_gift(
    *,
    tenant_id: str,
    user_id: str,
    source: str,
    coins: Decimal,
    days: int,
    tell_bot: bool = True,
) -> None:
    """Best effort: the coins are already granted, so a failure is only logged."""
    if tell_bot and source in _BOT_GIFT_SOURCES:
        await _notify_bot_gift(user_id=user_id, source=source, coins=coins, days=days)
    title, message = gift_message(source=source, coins=coins, days=days)
    payload = {
        "title": title,
        "message": message,
        "delivery_type": "user",
        "user_id": user_id,
        "category": "reward",
        "priority": "medium",
        "meta_data": {"source": source, "coins": format(coins, "f"), "days": days},
    }
    try:
        await _post_notification(tenant_id, payload)
    except Exception:
        logger.exception("Could not notify %s about the %s gift", user_id, source)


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
