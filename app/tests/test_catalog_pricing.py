import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest

from apps.product.models import Product
from apps.product.payment_test_pack import PAYMENT_TEST_PACK
from apps.product.pricing import (
    has_material_fx_change,
    parse_usd_toman_rate,
    persist_repriced_product,
    refresh_public_coin_catalog,
    reprice_catalog_product,
    round_to_significant_digits,
    scale_irr_price,
)


def test_usd_rate_uses_two_significant_digits() -> None:
    assert round_to_significant_digits(Decimal("258700"), 2) == Decimal("2.6E+5")
    assert round_to_significant_digits(Decimal("258465"), 2) == Decimal("2.6E+5")


def test_rate_change_must_be_strictly_greater_than_five_percent() -> None:
    baseline = Decimal("200000")

    assert not has_material_fx_change(baseline, Decimal("210000"))
    assert has_material_fx_change(baseline, Decimal("210001"))
    assert has_material_fx_change(baseline, Decimal("189999"))


def test_repricing_scales_existing_price_and_preserves_bulk_discount() -> None:
    assert scale_irr_price(
        Decimal("2000000"), Decimal("200000"), Decimal("260000")
    ) == Decimal("2600000")
    assert scale_irr_price(
        Decimal("20000000"), Decimal("200000"), Decimal("260000")
    ) == Decimal("26000000")
    assert scale_irr_price(
        Decimal("1234567"), Decimal("200000"), Decimal("200000")
    ) == Decimal("1235000")


def test_rate_parser_requires_live_fiat_source_and_fresh_timestamp() -> None:
    now = datetime(2026, 10, 2, 1, 0, tzinfo=UTC)
    payload = {
        "updatedAt": int((now - timedelta(minutes=5)).timestamp() * 1000),
        "toman": {"usd": 258700},
        "sources": {"fiat_gold_coins": "ok via bonbast"},
    }

    rate, as_of = parse_usd_toman_rate(payload, now=now)

    assert rate == Decimal("2.6E+5")
    assert as_of == datetime(2026, 10, 2, 0, 55, tzinfo=UTC)

    payload["sources"]["fiat_gold_coins"] = "unavailable"
    with pytest.raises(ValueError, match="fiat source"):
        parse_usd_toman_rate(payload, now=now)


def test_rate_parser_rejects_stale_or_future_data() -> None:
    now = datetime(2026, 10, 2, 1, 0, tzinfo=UTC)
    payload = {
        "updatedAt": int((now - timedelta(hours=37)).timestamp() * 1000),
        "toman": {"usd": 258700},
        "sources": {"fiat_gold_coins": "ok via bonbast"},
    }

    with pytest.raises(ValueError, match="stale"):
        parse_usd_toman_rate(payload, now=now)

    payload["updatedAt"] = int((now + timedelta(minutes=6)).timestamp() * 1000)
    with pytest.raises(ValueError, match="future"):
        parse_usd_toman_rate(payload, now=now)


def test_reprice_product_updates_only_live_catalog_with_fx_baseline() -> None:
    class Product:
        def __init__(self, meta_data: dict[str, object]) -> None:
            self.unit_price = Decimal("2000000")
            self.meta_data = meta_data

    product = Product({"catalog": True, "usd_irt": "200000"})
    assert reprice_catalog_product(
        product,
        rate=Decimal("260000"),
        as_of=datetime(2026, 10, 2, 1, 0, tzinfo=UTC),
    )
    assert product.unit_price == Decimal("2600000")
    assert product.meta_data["usd_irt"] == "260000"

    test_pack = Product(
        {"catalog": True, "public_test_pack": True, "usd_irt": "200000"}
    )
    assert not reprice_catalog_product(
        test_pack,
        rate=Decimal("260000"),
        as_of=datetime(2026, 10, 2, 1, 0, tzinfo=UTC),
    )
    assert test_pack.unit_price == Decimal("2000000")

    unchanged = SimpleNamespace(
        unit_price=Decimal("2000000"),
        meta_data={"catalog": True, "usd_irt": "200000"},
    )
    assert not reprice_catalog_product(
        unchanged,
        rate=Decimal("210000"),
        as_of=datetime(2026, 10, 2, 1, 0, tzinfo=UTC),
    )
    assert unchanged.meta_data["usd_irt"] == "200000"


def test_reprice_product_ignores_older_rate_snapshot() -> None:
    product = SimpleNamespace(
        unit_price=Decimal("2600000"),
        meta_data={
            "catalog": True,
            "usd_irt": "260000",
            "usd_irt_updated_at": "2026-10-02T01:00:00+00:00",
        },
    )

    assert not reprice_catalog_product(
        product,
        rate=Decimal("200000"),
        as_of=datetime(2026, 10, 2, 0, 0, tzinfo=UTC),
    )


@pytest.mark.asyncio
async def test_persistence_is_conditional_and_changes_only_price_fields(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[dict[str, object], dict[str, object]]] = []

    class Collection:
        async def update_one(
            self, query: dict[str, object], update: dict[str, object]
        ) -> SimpleNamespace:
            calls.append((query, update))
            return SimpleNamespace(modified_count=1)

    collection = Collection()
    monkeypatch.setattr(
        Product, "get_pymongo_collection", classmethod(lambda cls: collection)
    )
    product = SimpleNamespace(
        id="product-id",
        unit_price=Decimal("2600000"),
        meta_data={"usd_irt": "260000", "usd_irt_source": "muchtoman"},
    )
    assert await persist_repriced_product(
        product,
        previous_price=Decimal("2000000"),
        previous_rate="200000",
        previous_timestamp=None,
        as_of=datetime(2026, 10, 2, 1, 0, tzinfo=UTC),
    )

    query, update = calls[0]
    assert query["unit_price"] == "2000000"
    assert query["meta_data.usd_irt"] == "200000"
    assert update["$set"]["unit_price"] == "2600000"
    assert "name" not in update["$set"]


@pytest.mark.asyncio
async def test_failed_rate_fetch_does_not_query_or_change_catalog(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fetch() -> tuple[Decimal, datetime]:
        await asyncio.sleep(0)
        raise RuntimeError("rate feed unavailable")

    def find(*args: object, **kwargs: object) -> None:
        raise AssertionError("catalog should not be queried after a fetch failure")

    monkeypatch.setattr("apps.product.pricing.fetch_usd_toman_rate", fetch)
    monkeypatch.setattr("apps.product.pricing.SHOP_CATALOG_TENANT", "tenant")
    monkeypatch.setattr(Product, "find", find)

    with pytest.raises(RuntimeError, match="unavailable"):
        await refresh_public_coin_catalog()


def test_payment_test_pack_is_public_fixed_price_and_has_ten_coins() -> None:
    assert PAYMENT_TEST_PACK["unit_price"] == "50000"
    assert PAYMENT_TEST_PACK["currency"] == "IRR"
    assert PAYMENT_TEST_PACK["status"] == "active"
    assert PAYMENT_TEST_PACK["bundles"] == [
        {"asset": "coin", "quota": "10", "order": 1}
    ]
    assert PAYMENT_TEST_PACK["meta_data"]["catalog"] is True
    assert PAYMENT_TEST_PACK["meta_data"]["public_test_pack"] is True
