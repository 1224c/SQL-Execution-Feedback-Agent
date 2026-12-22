from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any


def expected_scalar(value: Any) -> Any:
    if type(value) in (int, bool, str, float):
        return value
    if isinstance(value, dict) and set(value) == {"type", "value"} and isinstance(value["value"], str):
        try:
            if value["type"] == "date":
                return date.fromisoformat(value["value"])
            if value["type"] == "decimal":
                number = Decimal(value["value"])
                if number.is_finite():
                    return number
        except (InvalidOperation, ValueError):
            pass
    raise ValueError("Expected a JSON scalar or a typed date/decimal string")


def same_scalar(left: Any, right: Any) -> bool:
    return type(left) is type(right) and left == right
