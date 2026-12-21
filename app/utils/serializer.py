import json
from base64 import b64encode
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from enum import Enum
from math import isfinite

from pydantic import BaseModel


def json_value(value):
    if isinstance(value, BaseModel):
        return json_value(value.model_dump())
    if isinstance(value, dict):
        return {key: json_value(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [json_value(item) for item in value]
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, (datetime, date, time)):
        return value.isoformat()
    if isinstance(value, timedelta):
        return str(value)
    if isinstance(value, bytes):
        return {"base64": b64encode(value).decode("ascii")}
    if isinstance(value, float) and not isfinite(value):
        return str(value)
    return value


def json_text(value, *, indent: int | None = None) -> str:
    return json.dumps(json_value(value), ensure_ascii=False, allow_nan=False, indent=indent)
