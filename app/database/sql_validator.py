from dataclasses import dataclass
import re

import sqlglot
from sqlglot import ErrorLevel, exp
from sqlglot.errors import SqlglotError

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
    parse_error: bool = False


def validate_sql(sql: str, database: str | None = None) -> Validation:
    if EXECUTABLE_COMMENT.search(sql):
        return Validation(error="MySQL executable comments and optimizer hints are disallowed")
    if AMBIGUOUS_COMMENT.search(sql):
        return Validation(error="MySQL requires whitespace after a double-dash comment marker")
    try:
        parsed = sqlglot.parse(sql, read="mysql", error_level=ErrorLevel.RAISE)
    except (SqlglotError, RecursionError):
        return Validation(error="Unable to verify SQL with the MySQL parser", parse_error=True)
    if len(parsed) == 2 and isinstance(parsed[-1], exp.Semicolon):
        parsed.pop()  # SQLGlot 单独保存分号后方的注释。
    if len(parsed) != 1 or not isinstance(parsed[0], QUERY):
        return Validation(error="Exactly one SELECT query is required")

    statement = parsed[0]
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
    return Validation(expression=statement)
