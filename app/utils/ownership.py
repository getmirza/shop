"""Load a buyer's own basket or purchase, whatever the base library filters."""

from typing import Protocol, TypeVar

from fastapi_mongo_base.errors.status import NotFoundError
from usso import UserData, authorization


class _HasResourcePath(Protocol):
    @property
    def resource_path(self) -> str: ...


Owned = TypeVar("Owned")


async def find_owned(
    router: _HasResourcePath,
    model: type[Owned],
    user: UserData,
    uid: str,
    action: str,
) -> Owned:
    """
    Load the basket or purchase ``uid`` that ``user`` may ``action``, or 404.

    Its owner may; anyone else needs a shop scope for that action (support,
    admin, internal services). The check is written out here rather than
    left to the base library's lookup filters: a library upgrade once dropped
    the owner filter and let any user change any basket. A stranger gets
    404, not 403, so the ids of other people's baskets are not confirmed.
    """
    item = await model.find_one({  # type: ignore[attr-defined]
        "uid": uid,
        "tenant_id": user.tenant_id,
        "is_deleted": False,
    })
    if item is None:
        raise NotFoundError()
    if item.user_id == user.user_id:
        return item
    if authorization.check_access(
        user_scopes=user.scopes or [],
        resource_path=router.resource_path,
        action=action,
        filters=item.model_dump(),
    ):
        return item
    raise NotFoundError()
