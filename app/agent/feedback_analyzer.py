import re

from app.schemas import ErrorType as E, ExecutionResult, Feedback

CODE_GROUPS = {
    E.SYNTAX_ERROR: {1064, 1149},
    E.UNKNOWN_COLUMN: {1054},
    E.UNKNOWN_TABLE: {1051, 1109, 1146},
    E.TYPE_ERROR: {1264, 1265, 1292, 1366, 1411, 1690},
    E.TIMEOUT: {3024},
    E.CONNECTION_ERROR: {1042, 1049, 2002, 2003, 2005, 2006, 2013, 2055},
    E.PERMISSION_ERROR: {1044, 1045, 1142, 1143, 1227, 1370},
    E.RESOURCE_ERROR: {1037, 1038, 1040, 1114, 1203, 1205, 1213, 1317},
}
ERROR_CODES = {code: category for category, codes in CODE_GROUPS.items() for code in codes}
TRANSIENT_CODES = {1040, 1205, 1213, 2002, 2003, 2006, 2013, 2055}
MESSAGE_GROUPS = {
    E.UNKNOWN_COLUMN: ("unknown column",),
    E.UNKNOWN_TABLE: ("unknown table",),
    E.SYNTAX_ERROR: ("sql syntax", "syntax error"),
    E.TYPE_ERROR: ("incorrect integer value", "incorrect datetime value", "out of range"),
    E.TIMEOUT: ("timed out", "timeout", "time limit"),
    E.CONNECTION_ERROR: ("lost connection", "can't connect", "connection refused", "server has gone away"),
    E.PERMISSION_ERROR: ("access denied", "permission denied", "command denied"),
    E.RESOURCE_ERROR: ("lock wait", "deadlock", "out of memory", "too many connections"),
}


def analyze(result: ExecutionResult) -> Feedback:
    message = (result.error_message or "").casefold()
    category = E.SUCCESS if result.success else result.error_type or ERROR_CODES.get(result.error_code)
    if category is None:
        if re.search(r"\btable\b.*\bdoesn't exist\b", message):
            category = E.UNKNOWN_TABLE
    if category is None:
        category = next(
            (group for group, terms in MESSAGE_GROUPS.items() if any(term in message for term in terms)),
            E.UNKNOWN_ERROR,
        )
    transient = category in {E.CONNECTION_ERROR, E.RESOURCE_ERROR} and (
        result.error_code in TRANSIENT_CODES
        or (result.error_code is None and (
            "deadlock" in message or any(term in message for term in MESSAGE_GROUPS[E.CONNECTION_ERROR])
        ))
    )
    return Feedback(
        stage=result.stage, source=result.source,
        status="success" if result.success else "failed", error_type=category,
        error_code=result.error_code, error_message=result.error_message,
        execution_time_ms=result.execution_time_ms, row_count=result.row_count,
        truncated=result.truncated, is_transient=transient,
    )
