"""将已校验的 MySQL 命名占位符转换为驱动参数。"""
import re
from collections.abc import Mapping, Sequence
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from math import isfinite
from typing import Any, Literal

import sqlglot
from sqlglot.tokens import TokenType

PARAMETER_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
SCALAR_TYPES = (str, bool, int, float, Decimal, date, datetime, time, timedelta)
ColumnType = Literal["integer", "decimal", "float", "boolean", "string", "date", "datetime"]
NATIVE_TYPES = {"integer": int, "decimal": Decimal, "float": float, "boolean": bool,
                "string": str, "date": date, "datetime": datetime}


def parameter_markers(sql: str) -> list[tuple[int, int, str]]:
    tokens = sqlglot.tokenize(sql, read="mysql")
    markers = []
    for colon, name in zip(tokens, tokens[1:]):
        if colon.token_type == TokenType.COLON and name.start == colon.end + 1:
            text = sql[name.start:name.end + 1]
            if PARAMETER_NAME.fullmatch(text):
                markers.append((colon.start, name.end + 1, text))
    return markers


def is_bindable_scalar(value: Any) -> bool:
    if type(value) not in SCALAR_TYPES:
        return False
    if isinstance(value, Decimal):
        return value.is_finite()
    if isinstance(value, float):
        return isfinite(value)
    return True


def driver_query(
    sql: str, markers: Sequence[tuple[int, int, str]], params: Mapping[str, Any],
) -> tuple[str, tuple[Any, ...]]:
    parts = []
    end = 0
    for start, stop, _ in markers:
        # PyMySQL 对参数化查询会解释 %，包括 SQL 字符串与注释中的百分号。
        parts.extend((sql[end:start].replace("%", "%%"), "%s"))
        end = stop
    parts.append(sql[end:].replace("%", "%%"))
    return "".join(parts), tuple(params[name] for _, _, name in markers)
