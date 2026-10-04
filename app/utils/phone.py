"""Phone numbers in the form the payment gateways expect."""

import re

_DIGITS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")


def gateway_mobile(phone: str | None) -> str | None:
    """Iranian mobile as ``09xxxxxxxxx``, or None when it is not one."""
    digits = re.sub(r"\D", "", (phone or "").translate(_DIGITS))
    if digits.startswith("0098"):
        digits = digits[4:]
    elif digits.startswith("98") and len(digits) == 12:
        digits = digits[2:]
    elif digits.startswith("0") and len(digits) == 11:
        digits = digits[1:]
    if len(digits) == 10 and digits.startswith("9"):
        return f"0{digits}"
    return None
