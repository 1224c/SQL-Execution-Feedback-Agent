from collections.abc import Callable, Mapping
from math import ceil
from time import monotonic
from typing import Any

from pymysql import MySQLError
from pymysql.cursors import SSCursor
from sqlalchemy.exc import DBAPIError

from app.config import DatabaseConfig
from app.database.connection import describe_error, make_engine
from app.database.parameters import driver_query, is_bindable_scalar
from app.database.sql_validator import validate_sql
from app.schemas import ErrorType, ExecutionResult, FeedbackStage
from app.utils.deadline import run_bounded


class SQLExecutor:
    def __init__(self, config: DatabaseConfig, max_rows: int, *, server_timeout_ms: int | None = None):
        if server_timeout_ms is not None and server_timeout_ms < 1:
            raise ValueError("server_timeout_ms must be positive")
        self.server_timeout_ms = server_timeout_ms
        self.config = config
        self.max_rows = max_rows

    def execute(self, sql: str, timeout: float, *, params: Mapping[str, Any] | None = None) -> ExecutionResult:
        started = monotonic()
        parameters = dict(params or {})
        validation = validate_sql(sql, self.config.name, parameter_names=set(parameters) if parameters else None)
        error = validation.error
        if not error and any(not is_bindable_scalar(value) for value in parameters.values()):
            error = "Parameters must be finite, non-null scalar values"
        if error:
            return ExecutionResult(
                success=False, stage="validation", source="validator", error_message=error,
                error_type=ErrorType.SAFETY_ERROR, execution_time_ms=(monotonic() - started) * 1000,
            )

        query, values = (driver_query(sql, validation.markers, parameters) if parameters else (sql, None))
        deadline = started + timeout
        # 每次调用独立跟踪阶段，客户端等待超时也能保留最后到达的位置。
        stage: FeedbackStage = "connection"

        def enter(value: FeedbackStage) -> None:
            nonlocal stage
            stage = value

        try:
            result = run_bounded(lambda: self._execute(query, values, deadline, enter), deadline - monotonic())
        except TimeoutError:
            result = ExecutionResult(
                success=False, stage=stage, source="client", error_type=ErrorType.TIMEOUT,
                error_message="SQL wall-clock budget exhausted",
            )
        except ValueError as exc:
            result = ExecutionResult(success=False, stage=stage, source="client", error_message=str(exc),
                                     error_type=ErrorType.CONNECTION_ERROR if stage == "connection" else ErrorType.UNKNOWN_ERROR)
        except (MySQLError, DBAPIError) as exc:
            issue = describe_error(exc)
            source = "driver" if issue.code is None or 2000 <= issue.code < 3000 else "mysql"
            result = ExecutionResult(success=False, stage=stage, source=source,
                                     error_code=issue.code, error_message=issue.message)
        return result.model_copy(update={"execution_time_ms": (monotonic() - started) * 1000})

    def _execute(
        self, sql: str, values: tuple[Any, ...] | None, deadline: float, enter: Callable[[FeedbackStage], None],
    ) -> ExecutionResult:
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise TimeoutError
        with make_engine(self.config, remaining).connect() as connection:
            enter("session")
            # sqlglot 使用标准 MySQL 引号与转义规则。遇到不匹配的会话模式时终止。
            mode = connection.exec_driver_sql("SELECT @@SESSION.sql_mode").scalar_one()
            if {"ANSI_QUOTES", "NO_BACKSLASH_ESCAPES"} & set(mode.split(",")):
                return ExecutionResult(
                    success=False, stage="session", source="validator", error_type=ErrorType.SAFETY_ERROR,
                    error_message="Unsupported MySQL SQL mode for validation",
                )
            remaining = deadline - monotonic()
            if remaining <= 0:
                raise TimeoutError
            milliseconds = max(1, ceil(remaining * 1000))
            if self.server_timeout_ms is not None:
                milliseconds = min(milliseconds, self.server_timeout_ms)
            try:
                connection.exec_driver_sql(f"SET SESSION max_execution_time = {milliseconds}")
            except Exception as exc:
                issue = describe_error(exc)
                if issue.code != 1193:
                    raise
                return ExecutionResult(
                    success=False, stage="session", source="mysql", error_code=issue.code, error_message=issue.message,
                    error_type=ErrorType.RESOURCE_ERROR,
                )
            connection.exec_driver_sql(f"SET SESSION lock_wait_timeout = {max(1, ceil(remaining))}")
            connection.exec_driver_sql("START TRANSACTION READ ONLY")
            driver = connection.connection.driver_connection
            cursor = driver.cursor(SSCursor)
            if monotonic() >= deadline:
                cursor.close()
                raise TimeoutError
            complete = False
            try:
                enter("execution")
                cursor.execute(sql, values)
                columns = [column[0] for column in cursor.description]
                rows = cursor.fetchmany(self.max_rows + 1)
                complete = len(rows) <= self.max_rows
                return ExecutionResult(
                    success=True, source="mysql", columns=columns, rows=rows[: self.max_rows], truncated=not complete,
                )
            finally:
                if not complete:
                    # PyMySQL 在关闭游标和析构结果时都会排空流。放弃结果时先禁用该清理路径。
                    if cursor._result is not None:
                        cursor._result.unbuffered_active = False
                    connection.invalidate()
                cursor.close()
