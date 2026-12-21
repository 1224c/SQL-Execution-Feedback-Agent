from collections import Counter
from dataclasses import dataclass
import re

import sqlglot
from sqlglot import ErrorLevel, exp
from sqlglot.errors import SqlglotError

from app.database.parameters import parameter_markers

QUERY = (exp.Select, exp.SetOperation)
FORBIDDEN = (
    exp.DDL, exp.DML, exp.Command, exp.Into, exp.Lock,
    exp.Parameter, exp.SessionParameter, exp.PropertyEQ, exp.Hint,
)
READ_FUNCTIONS = frozenset("""
    ABS ADDDATE ANY_VALUE AVG CASE CAST CEIL CEILING CHAR_LENGTH COALESCE CONCAT
    CONCAT_WS CONVERT COUNT CUME_DIST CURRENT_DATE CURRENT_TIME CURRENT_TIMESTAMP
    DATE DATE_ADD DATE_DIFF DATE_FORMAT DATE_SUB DATEDIFF DAY DAYOFMONTH DENSE_RANK
    EXTRACT FIRST_VALUE FLOOR FORMAT GREATEST GROUP_CONCAT IF IFNULL JSON_EXTRACT
    JSON_UNQUOTE LAG LAST_VALUE LEAD LEAST LEFT LENGTH LOWER LTRIM MAX MIN MOD
    MONTH NOW NTH_VALUE NTILE NULLIF PERCENT_RANK RANK REGEXP_LIKE REPLACE RIGHT
    ROUND ROW_NUMBER RTRIM STDDEV STDDEV_POP STDDEV_SAMP STR_TO_DATE SUBDATE
    SUBSTRING SUM TIME TIMESTAMP TRIM UPPER VARIANCE VAR_POP VAR_SAMP YEAR
""".split())
# MySQL 会执行条件注释，也允许优化器提示覆盖会话级超时。
EXECUTABLE_COMMENT = re.compile(r"/\*(?:!|\+|M!)", flags=re.I)
AMBIGUOUS_COMMENT = re.compile(r"--(?=[^ \t\r\n\f\v])")


@dataclass(frozen=True)
class Validation:
    expression: exp.Expression | None = None
    error: str | None = None
    markers: tuple[tuple[int, int, str], ...] = ()


def validate_sql(
    sql: str, database: str | None = None, *, parameter_names: set[str] | None = None,
) -> Validation:
    if EXECUTABLE_COMMENT.search(sql):
        return Validation(error="MySQL executable comments and optimizer hints are disallowed")
    if AMBIGUOUS_COMMENT.search(sql):
        return Validation(error="MySQL requires whitespace after a double-dash comment marker")
    try:
        parsed = sqlglot.parse(sql, read="mysql", error_level=ErrorLevel.RAISE)
    except (SqlglotError, RecursionError):
        return Validation(error="Unable to verify SQL with the MySQL parser")
    if len(parsed) == 2 and isinstance(parsed[-1], exp.Semicolon):
        parsed.pop()  # SQLGlot 单独保存分号后方的注释。
    if len(parsed) != 1 or not isinstance(parsed[0], QUERY):
        return Validation(error="Exactly one SELECT query is required")

    statement = parsed[0]
    placeholders = []
    for node in statement.walk():
        if isinstance(node, FORBIDDEN):
            return Validation(error=f"Disallowed SQL construct: {type(node).__name__}")
        if isinstance(node, (exp.CTE, exp.Subquery)):
            if not isinstance(node.this.unnest(), QUERY):
                return Validation(error="Nested query must use SELECT")
        if isinstance(node, exp.Table):
            if not isinstance(node.this, exp.Identifier):
                return Validation(error="Table functions are disallowed")
            if node.catalog or (database and node.db and node.db != database):
                return Validation(error="Cross-database queries are disallowed")
        if isinstance(node, exp.Placeholder):
            if parameter_names is None or not node.name or not scalar_position(node):
                return Validation(error="Named parameters are only allowed in scalar value positions")
            placeholders.append(node.name)
        if isinstance(node, exp.Func):
            if isinstance(node, (exp.And, exp.Or, exp.Exists, exp.Case)):
                continue
            name = node.name.upper() if isinstance(node, exp.Anonymous) else node.sql_name()
            if isinstance(node.parent, exp.Dot) or name not in READ_FUNCTIONS:
                return Validation(error=f"Function is outside the read-only allowlist: {name}")
    if any(
        not isinstance(side.unnest(), QUERY)
        for operation in statement.find_all(exp.SetOperation)
        for side in (operation.this, operation.expression)
    ):
        return Validation(error="Set operations must combine SELECT queries")
    if parameter_names is None:
        return Validation(expression=statement)
    try:
        markers = parameter_markers(sql)
    except (SqlglotError, RecursionError):
        return Validation(error="Unable to locate SQL placeholders")
    if Counter(placeholders) != Counter(name for _, _, name in markers) or set(placeholders) != parameter_names:
        return Validation(error="Named placeholders must exactly match the supplied parameters")
    return Validation(expression=statement, markers=tuple(markers))


def scalar_position(node: exp.Placeholder) -> bool:
    # 只接受已知的值表达式槽位。标识符、别名、分区名和类型由模板本身指定。
    if node.find_ancestor(
        exp.Column, exp.Table, exp.Dot, exp.Identifier, exp.TableAlias, exp.DataType, exp.Group, exp.Order,
    ):
        return False
    parent = node.parent
    if isinstance(parent, exp.Join):
        return node.arg_key == "on"
    if isinstance(parent, exp.Select):
        return node.arg_key == "expressions"
    return isinstance(parent, (
        exp.Alias, exp.Binary, exp.Func, exp.Paren, exp.Neg, exp.Not, exp.Between, exp.In,
        exp.Where, exp.Having,
    )) and node.arg_key in {"this", "expression", "expressions", "low", "high", "true", "false", "default"}
