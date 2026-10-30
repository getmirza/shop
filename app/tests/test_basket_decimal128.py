"""Stored baskets carry Decimal128 inside bundles; the API must still return them."""

from decimal import Decimal
from types import SimpleNamespace

from bson.decimal128 import Decimal128
from pydantic import TypeAdapter

from apps.basket.notify import charged_coins
from apps.basket.schemas import BasketItemSchema
from utils.decimals import plain_decimals


def _stored_item() -> dict:
    # Shape of an item as MongoDB returns it (GlitchTip SHOP-F, 2026-10-30).
    return {
        "uid": "pack-1",
        "name": "pack",
        "unit_price": Decimal128("270000"),
        "quantity": Decimal128("1"),
        "bundles": [{"asset": "coin", "quota": Decimal128("100"), "order": 1}],
        "meta_data": {"rate": Decimal128("2700000"), "tags": [Decimal128("1.5")]},
    }


def test_item_from_db_serializes_to_json() -> None:
    item = BasketItemSchema.model_validate(_stored_item())

    body = TypeAdapter(BasketItemSchema).dump_json(item)

    assert b'"quota":"100"' in body
    assert item.bundles[0]["quota"] == Decimal("100")
    assert item.meta_data["tags"] == [Decimal("1.5")]


def test_charged_coins_unchanged() -> None:
    item = BasketItemSchema.model_validate(_stored_item())

    basket = SimpleNamespace(items={"pack-1": item})

    assert charged_coins(basket) == Decimal("100")


def test_plain_decimals_leaves_other_values() -> None:
    assert plain_decimals({"a": "x", "b": [1, None]}) == {"a": "x", "b": [1, None]}
    assert plain_decimals(None) is None
