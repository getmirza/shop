"""Decimal fields that also accept BSON Decimal128 straight from MongoDB."""

from decimal import Decimal
from typing import Annotated

from fastapi_mongo_base.utils.bsontools import decimal_amount
from pydantic import BeforeValidator

# Raw documents (pymongo cursors, nested models like Purchase.tries) carry
# Decimal128, which pydantic's Decimal rejects. Use this for every Decimal
# field a stored document can hold.
BsonDecimal = Annotated[Decimal, BeforeValidator(decimal_amount)]
