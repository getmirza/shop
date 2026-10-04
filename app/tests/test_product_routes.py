# ruff: file-ignore[ambiguous-unicode-character-string] - Persian digits are the test data
import logging
from decimal import Decimal
from types import SimpleNamespace

import pytest
from fastapi_mongo_base.errors.status import UnauthorizedError
from starlette.requests import Request
from usso.exceptions import USSOException

from apps.product import routes
from apps.product.schemas import ItemType


class _ProductQuery:
    def __init__(self, items: list[SimpleNamespace]) -> None:
        self.items = items

    def skip(self, _offset: int) -> "_ProductQuery":
        return self

    def limit(self, _limit: int) -> "_ProductQuery":
        return self

    def sort(self, _field: str) -> "_ProductQuery":
        return self

    async def to_list(self) -> list[SimpleNamespace]:
        return self.items

    async def count(self) -> int:
        return len(self.items)


def _anonymous_request() -> Request:
    return Request(
        {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "GET",
            "scheme": "https",
            "path": "/api/shop/v1/products",
            "raw_path": b"/api/shop/v1/products",
            "query_string": b"",
            "headers": [],
            "client": ("127.0.0.1", 12345),
            "server": ("test.uln.me", 443),
        }
    )


@pytest.mark.asyncio
async def test_products_get_user_rejects_missing_auth_without_error_log(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Unauthenticated product routes must 401, not log ERROR + return None."""
    router = routes.ProductsRouter()

    with (
        caplog.at_level(logging.ERROR, logger="usso"),
        pytest.raises((UnauthorizedError, USSOException)),
    ):
        await router.get_user(_anonymous_request())

    assert not any(
        "No token provided" in record.getMessage() for record in caplog.records
    )


@pytest.mark.asyncio
async def test_public_products_keep_catalogs_scoped_by_tenant_and_type(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen_queries: list[dict[str, str | bool | dict[str, bool]]] = []
    product = SimpleNamespace(
        uid="coin-pack",
        name="۱۰۰ سکه",
        description=None,
        unit_price=Decimal("2000000"),
        currency="IRR",
        item_type=ItemType.saas_package,
        plan_duration=None,
        bundles=[{"asset": "coin", "quota": 100}],
        variant=None,
        meta_data={"catalog": True},
    )

    def fake_find(
        query: dict[str, str | bool | dict[str, bool]],
    ) -> _ProductQuery:
        seen_queries.append(query)
        return _ProductQuery([product])

    monkeypatch.setattr(routes.Product, "find", staticmethod(fake_find))
    monkeypatch.setattr(
        routes,
        "Product",
        routes.Product,
    )

    result = await routes.list_public_products(
        tenant_id="saas-tenant",
        item_type=ItemType.saas_package,
    )

    assert result["items"][0].item_type == ItemType.saas_package
    assert [
        (bundle.asset, bundle.quota) for bundle in result["items"][0].bundles
    ] == [("coin", Decimal("100"))]
    assert seen_queries == [
        {
            "status": "active",
            "is_deleted": False,
            "tenant_id": "saas-tenant",
            "item_type": "saas_package",
            "meta_data.catalog": True,
            "meta_data.hidden": {"$ne": True},
            "meta_data.test": {"$ne": True},
            "meta_data.test_pack": {"$ne": True},
        },
        {
            "status": "active",
            "is_deleted": False,
            "tenant_id": "saas-tenant",
            "item_type": "saas_package",
            "meta_data.catalog": True,
            "meta_data.hidden": {"$ne": True},
            "meta_data.test": {"$ne": True},
            "meta_data.test_pack": {"$ne": True},
        },
    ]
