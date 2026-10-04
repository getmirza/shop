import logging
import os

import httpx
from usso import APIHeaderConfig, AuthConfig
from usso.integrations.fastapi import USSOAuthentication

logger = logging.getLogger(__name__)


def _usso_base_url() -> str:
    return os.getenv("USSO_BASE_URL") or "https://sso.getmirza.ir"


def get_usso(raise_exception: bool = False) -> USSOAuthentication:
    usso_base_url = _usso_base_url()

    usso = USSOAuthentication(
        jwt_config=AuthConfig(
            jwks_url=(f"{usso_base_url}/.well-known/jwks.json"),
            api_key_header=APIHeaderConfig(
                header_name="x-api-key",
                verify_endpoint=(f"{usso_base_url}/api/sso/v1/apikeys/verify"),
            ),
        ),
        from_usso_base_url=usso_base_url,
        raise_exception=raise_exception,
    )
    return usso


def request_access_token(request: object) -> str | None:
    """The caller's own USSO token (header or cookie), if the request has one."""
    try:
        return get_usso().get_request_jwt(request)
    except Exception:
        return None


async def fetch_user_phone(request: object, user_id: str | None) -> str | None:
    """
    Phone identifier of ``user_id``, read with the caller's own USSO token.

    The token can only read the caller's own identifiers, so this never widens
    access. Any failure means "no phone": the payment must not depend on it.
    """
    token = request_access_token(request)
    if not token or not user_id:
        return None
    try:
        async with httpx.AsyncClient(timeout=5) as client:
            response = await client.get(
                f"{_usso_base_url()}/api/sso/v1/users/{user_id}/identifiers",
                params={"limit": 50},
                headers={"Authorization": f"Bearer {token}"},
            )
            response.raise_for_status()
        items = response.json().get("items", [])
    except (httpx.HTTPError, ValueError, AttributeError):
        logger.warning("Could not read the phone of user %s from USSO", user_id)
        return None
    phones = [
        item
        for item in items
        if isinstance(item, dict)
        and item.get("type") == "phone"
        and item.get("identifier")
    ]
    phones.sort(key=lambda item: not item.get("verified_at"))
    return str(phones[0]["identifier"]) if phones else None
