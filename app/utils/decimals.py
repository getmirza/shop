"""Decimal fields that also accept BSON Decimal128 straight from MongoDB."""

from decimal import Decimal
from typing import Annotated

from bson.decimal128 import Decimal128
from fastapi_mongo_base.utils.bsontools import decimal_amount
from pydantic import BeforeValidator

# Raw documents (pymongo cursors, nested models like Purchase.tries) carry
# Decimal128, which pydantic's Decimal rejects. Use this for every Decimal
# field a stored document can hold.
BsonDecimal = Annotated[Decimal, BeforeValidator(decimal_amount)]


def plain_decimals(value: object) -> object:
    """
    Turn every Decimal128 inside lists and dicts into a plain Decimal.

    Loosely typed fields (``bundles: list``) keep the raw Decimal128 from
    MongoDB, and FastAPI cannot serialize it, so GET /baskets failed with
    PydanticSerializationError (GlitchTip SHOP-F, 2026-10-30).
    """
    if isinstance(value, Decimal128):
        return value.to_decimal()
    if isinstance(value, list):
        return [plain_decimals(item) for item in value]
    if isinstance(value, dict):
        return {key: plain_decimals(item) for key, item in value.items()}
    return value
