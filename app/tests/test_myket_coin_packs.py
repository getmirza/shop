"""Myket coin packs: one store purchase grants its coins once, at saas."""

from datetime import UTC, datetime

import pytest
from server.config import Settings

from tests.test_myket_purchases import (  # noqa: F401  (fixtures)
    FakeMyket,
    FakeSaas,
    myket,
    record_of,
    token,
    verify,
)

COINS = "coins_1200"
TENANT = "tenant-coins"


@pytest.fixture
def coin_sku_map(monkeypatch: pytest.MonkeyPatch, myket: FakeMyket) -> None:
    monkeypatch.setattr(
        Settings,
        "myket_sku_map",
        {COINS: COINS, "coins_100": "coins_100"},
        raising=False,
    )


@pytest.mark.asyncio
async def test_a_coin_pack_grants_its_coins_once(
    myket: FakeMyket, coin_sku_map: None
) -> None:
    purchase = token()
    myket.sell(purchase, datetime.now(UTC))

    await verify(TENANT, "buyer", purchase, sku=COINS)
    await verify(TENANT, "buyer", purchase, sku=COINS)

    [enrollment] = FakeSaas.enrollments.values()
    [bundle] = enrollment["bundles"]
    assert bundle["asset"] == "coin"
    assert float(bundle["quota"]) == 1200
    assert enrollment["duration"] is None
    assert len(FakeSaas.posts) == 1


@pytest.mark.asyncio
async def test_a_coin_pack_grant_takes_no_price_from_code(
    myket: FakeMyket, coin_sku_map: None
) -> None:
    # Myket's answer has no price and the store sets it, so the shop writes
    # none from code: the grant is at price 0, reconciled with the store's
    # sales report by finance.
    purchase = token()
    myket.sell(purchase, datetime.now(UTC))

    await verify(TENANT, "buyer", purchase, sku="coins_100")

    [enrollment] = FakeSaas.enrollments.values()
    assert float(enrollment["price"]) == 0
    assert enrollment["meta_data"]["sku"] == "coins_100"
    assert enrollment["meta_data"]["source"] == "myket_purchase"


@pytest.mark.asyncio
async def test_a_coin_pack_purchase_is_recorded_as_granted(
    myket: FakeMyket, coin_sku_map: None
) -> None:
    purchase = token()
    myket.sell(purchase, datetime.now(UTC))

    record = await verify(TENANT, "buyer", purchase, sku=COINS)

    assert record.sku == COINS
    stored = await record_of(TENANT, purchase)
    assert stored is not None
    assert stored.enrollment_id is not None
