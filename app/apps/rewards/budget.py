"""Per-campaign spending cap for coin rewards.

Every reward is a cost. ``reserve`` takes coins from a campaign budget before
anything is granted; ``release`` returns them when the grant fails. A budget
without a ``cap`` is unlimited but still tracks ``spent`` for accounting.
"""

from decimal import Decimal

from bson import Decimal128
from pymongo.errors import DuplicateKeyError

from .models import RewardBudget

REFERRAL_CAMPAIGN = "referral"

_MAX_ATTEMPTS = 10


async def _change(tenant_id: str, campaign_id: str, delta: Decimal) -> bool:
    """Compare-and-swap ``spent`` by ``delta``; refuse to exceed ``cap``."""
    collection = RewardBudget.get_pymongo_collection()
    query = {"tenant_id": tenant_id, "campaign_id": campaign_id}
    for _ in range(_MAX_ATTEMPTS):
        doc = await collection.find_one(query)
        if doc is None:
            try:
                await RewardBudget(**query).save()
            except DuplicateKeyError:
                pass
            continue
        spent = Decimal(str(doc["spent"]))
        cap = doc.get("cap")
        new_spent = max(Decimal(0), spent + delta)
        if delta > 0 and cap is not None and new_spent > Decimal(str(cap)):
            return False
        result = await collection.update_one(
            {"_id": doc["_id"], "spent": doc["spent"]},
            {"$set": {"spent": Decimal128(str(new_spent))}},
        )
        if result.matched_count == 1:
            return True
    msg = f"Budget {campaign_id} is too contended to update"
    raise RuntimeError(msg)


async def reserve(tenant_id: str, campaign_id: str, amount: Decimal) -> bool:
    """Reserve ``amount`` coins; return False when the cap would be exceeded."""
    return await _change(tenant_id, campaign_id, amount)


async def release(tenant_id: str, campaign_id: str, amount: Decimal) -> None:
    """Return coins reserved for a grant that did not happen."""
    await _change(tenant_id, campaign_id, -amount)


async def set_cap(tenant_id: str, campaign_id: str, cap: Decimal | None) -> None:
    """Set or clear (``None``) a campaign cap; keeps the spend already counted."""
    query = {"tenant_id": tenant_id, "campaign_id": campaign_id}
    if await RewardBudget.find_one(query) is None:
        try:
            await RewardBudget(**query).save()
        except DuplicateKeyError:
            pass
    update = (
        {"$set": {"cap": Decimal128(str(cap))}}
        if cap is not None
        else {"$unset": {"cap": ""}}
    )
    await RewardBudget.get_pymongo_collection().update_one(query, update)
