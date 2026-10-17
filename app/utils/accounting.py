"""
AccountingClient that reuses agent access tokens.

ufaas' AccountingClient exchanges a fresh agent JWT at USSO ``/agents/auth`` on
every ``get_token`` call. One purchase makes several such calls, and USSO rate
limits ``/agents/auth`` per client IP, which every service on the host shares.
On 2026-10-05 this returned 429 during basket validation and left paid
purchases without their SaaS enrollment. Tokens are now cached per
(tenant, scopes) until shortly before they expire.
"""

import asyncio
import base64
import json
import time

from ufaas.services import AccountingClient as _UfaasAccountingClient
from usso.utils import agent

# Refresh this many seconds before ``exp`` so a token never expires mid-request.
_EXPIRY_MARGIN_SECONDS = 60
# Used when the access token carries no readable ``exp`` claim.
_FALLBACK_TTL_SECONDS = 120

_CacheKey = tuple[str, str, tuple[str, ...]]
_token_cache: dict[_CacheKey, tuple[str, float]] = {}
_locks: dict[_CacheKey, asyncio.Lock] = {}


def _token_expiry(token: str, now: float) -> float:
    """Return the epoch second when ``token`` must stop being reused."""
    try:
        payload_b64 = token.split(".")[1]
        payload_b64 += "=" * (-len(payload_b64) % 4)
        exp = float(json.loads(base64.urlsafe_b64decode(payload_b64))["exp"])
    except (IndexError, KeyError, TypeError, ValueError):
        return now + _FALLBACK_TTL_SECONDS
    return exp - _EXPIRY_MARGIN_SECONDS


def clear_token_cache() -> None:
    """Drop all cached tokens (tests and credential rotation)."""
    _token_cache.clear()
    _locks.clear()


class AccountingClient(_UfaasAccountingClient):
    """ufaas AccountingClient with a shared, expiry-aware agent token cache."""

    async def get_token(self, scopes: str | list[str]) -> str:
        """Set and return a valid agent access token for ``scopes``."""
        scope_list = [scopes] if isinstance(scopes, str) else list(scopes)
        key: _CacheKey = (self.agent_id, self.tenant_id, tuple(sorted(scope_list)))

        token = self._cached(key)
        if token is None:
            lock = _locks.setdefault(key, asyncio.Lock())
            async with lock:
                # Another task may have filled the cache while we waited.
                token = self._cached(key)
                if token is None:
                    token = await self._exchange(scope_list)
                    _token_cache[key] = (token, _token_expiry(token, time.time()))

        self.headers["Authorization"] = f"Bearer {token}"
        return token

    @staticmethod
    def _cached(key: _CacheKey) -> str | None:
        entry = _token_cache.get(key)
        if entry is None:
            return None
        token, valid_until = entry
        if time.time() >= valid_until:
            _token_cache.pop(key, None)
            return None
        return token

    async def _exchange(self, scopes: list[str]) -> str:
        jwt = agent.generate_agent_jwt(
            scopes=scopes,
            aud="accounting",
            tenant_id=self.tenant_id,
            agent_id=self.agent_id,
            private_key=self.agent_private_key,
        )
        return await agent.get_agent_token_async(jwt)
