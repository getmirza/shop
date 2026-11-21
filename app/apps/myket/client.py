"""
Myket product purchase verification.

Myket treats HTTP 200 with ``purchaseState == 0`` as purchased;
``consumptionState`` is informational only. Any other purchase state is an
invalid purchase. Other 4xx answers mean the purchase was not found, except
401, 403, and 429, which are temporary service failures. Network errors,
timeouts, 5xx responses, unreadable answers, and answers missing a usable
``purchaseState`` or ``purchaseTime`` are temporary service failures too.
"""

from dataclasses import dataclass
from datetime import UTC, datetime
from urllib.parse import quote

import httpx

from server.config import Settings

TIMEOUT_SECONDS = 10.0
type JsonValue = (
    str | int | float | bool | list["JsonValue"] | dict[str, "JsonValue"] | None
)


class NotConfiguredError(Exception):
    """The Myket access token is unavailable."""


class PurchaseNotFoundError(Exception):
    """Myket does not know the purchase."""


class PurchaseNotValidError(Exception):
    """Myket knows the purchase but did not confirm it."""


class MyketUnavailableError(Exception):
    """Myket did not provide a trustworthy answer."""


@dataclass(frozen=True, slots=True)
class PurchaseResult:
    purchase_time: datetime
    consumed: bool


def _http() -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=TIMEOUT_SECONDS)


def _purchase_time(value: JsonValue) -> datetime | None:
    if isinstance(value, bool) or not isinstance(value, int | float) or value <= 0:
        return None
    try:
        return datetime.fromtimestamp(value / 1000, tz=UTC)
    except (OSError, OverflowError, ValueError):
        return None


def _result(response: httpx.Response) -> PurchaseResult:
    if response.status_code in {
        httpx.codes.UNAUTHORIZED,
        httpx.codes.FORBIDDEN,
        httpx.codes.TOO_MANY_REQUESTS,
    }:
        raise MyketUnavailableError(f"HTTP {response.status_code}")
    if 400 <= response.status_code < 500:
        raise PurchaseNotFoundError
    if response.status_code != httpx.codes.OK:
        raise MyketUnavailableError(f"HTTP {response.status_code}")

    try:
        body = response.json()
    except ValueError as error:
        raise MyketUnavailableError("unreadable answer") from error
    if not isinstance(body, dict):
        raise MyketUnavailableError("answer is not an object")
    state = body.get("purchaseState")
    if isinstance(state, bool) or not isinstance(state, int):
        raise MyketUnavailableError("missing purchaseState")
    purchased_at = _purchase_time(body.get("purchaseTime"))
    if purchased_at is None:
        raise MyketUnavailableError("missing purchaseTime")
    if state != 0:
        raise PurchaseNotValidError
    return PurchaseResult(
        purchase_time=purchased_at,
        consumed=body.get("consumptionState") == 1,
    )


async def purchase(sku: str, token: str) -> PurchaseResult:
    """Ask Myket to verify one in-app product purchase."""
    if not Settings.myket_access_token:
        raise NotConfiguredError
    url = (
        f"{Settings.myket_api_base.rstrip('/')}/applications/"
        f"{quote(Settings.myket_package_name, safe='')}/purchases/products/"
        f"{quote(sku, safe='')}/verify"
    )
    try:
        async with _http() as http:
            response = await http.post(
                url,
                headers={"X-Access-Token": Settings.myket_access_token},
                json={"tokenId": token},
            )
    except httpx.HTTPError as error:
        raise MyketUnavailableError(type(error).__name__) from error
    return _result(response)
