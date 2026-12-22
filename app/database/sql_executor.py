from collections.abc import Callable, Mapping
from concurrent.futures import Future, wait
from math import ceil
from time import monotonic
from typing import Any

from pymysql import MySQLError
from pymysql.cursors import SSCursor
from sqlalchemy import event
from sqlalchemy.exc import DBAPIError

from app.config import DatabaseConfig
from app.database.connection import describe_error, make_engine
from app.database.parameters import driver_query, is_bindable_scalar
from app.database.query_lifecycle import QueryLifecycle, SERVER_CLEANUP_SECONDS, terminate_and_confirm
from app.database.sql_validator import validate_sql
from app.schemas import ErrorType, ExecutionIO, ExecutionResult, FeedbackStage
from app.utils.deadline import start_background


class SQLExecutor:
    def __init__(self, config: DatabaseConfig, max_rows: int, *, server_timeout_ms: int | None = None):
        if server_timeout_ms is not None and server_timeout_ms < 1:
            raise ValueError("server_timeout_ms must be positive")
        self.server_timeout_ms = server_timeout_ms
        self.config = config
        self.max_rows = max_rows

    def execute(self, sql: str, timeout: float, *, params: Mapping[str, Any] | None = None) -> ExecutionResult:
        started = monotonic()
        try:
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
            query, values = driver_query(sql, validation.markers, parameters) if parameters else (sql, None)
        except Exception as exc:
            result = ExecutionResult(success=False, stage="validation", source="client", error_type=ErrorType.UNKNOWN_ERROR,
                                     execution_time_ms=(monotonic() - started) * 1000)
            result.io.internal_error_type = type(exc).__name__
            return result

        deadline = started + timeout
        lifecycle = QueryLifecycle(deadline)
        stage: FeedbackStage = "connection"

        def enter(value: FeedbackStage) -> None:
            nonlocal stage
            stage = value

        future = start_background(lambda: self._execute(query, values, lifecycle, enter))
        try:
            result = future.result(timeout=max(0, deadline - monotonic()))
        except TimeoutError:
            lifecycle.io.client_timeout = True
            result = ExecutionResult(
                success=False, stage=stage, source="client", error_type=ErrorType.TIMEOUT,
                error_message="SQL wall-clock budget exhausted",
            )
        except UnicodeEncodeError:
            result = ExecutionResult(success=False, stage=stage, source="client", error_type=ErrorType.TYPE_ERROR,
                                     error_message="Query cannot be encoded in the connection charset")
        except (MySQLError, DBAPIError) as exc:
            issue = describe_error(exc)
            source = "driver" if issue.code is None or 2000 <= issue.code < 3000 else "mysql"
            result = ExecutionResult(success=False, stage=stage, source=source,
                                     error_code=issue.code, error_message=issue.message)
        except Exception as exc:
            lifecycle.io.internal_error_type = type(exc).__name__
            result = ExecutionResult(success=False, stage=stage, source="client", error_type=ErrorType.UNKNOWN_ERROR,
                                     error_message=f"SQL adapter failed ({type(exc).__name__})")
        execution_ms = (monotonic() - started) * 1000
        io = self._settle(lifecycle, future)
        if io.cleanup == "unconfirmed" and result.success:
            result = ExecutionResult(success=False, stage=stage, source="client", error_type=ErrorType.RESOURCE_ERROR,
                                     error_message="MySQL session cleanup was not confirmed")
        return result.model_copy(update={"execution_time_ms": execution_ms, "io": io})

    def _settle(self, lifecycle: QueryLifecycle, future: Future[ExecutionResult]) -> ExecutionIO:
        started = monotonic()
        deadline = started + SERVER_CLEANUP_SECONDS
        opening, session_id, server_uuid = lifecycle.cancel()
        control = None
        if future.done() and (lifecycle.io.send_status == "not_sent" or lifecycle.statement_done):
            cleanup = "completed"
        elif not opening:
            # 已封闭连接入口，延迟启动的工作线程无法占用数据库会话。
            cleanup = "completed"
        elif session_id is not None and server_uuid is not None:
            control = start_background(lambda: terminate_and_confirm(self.config, session_id, server_uuid, deadline))
            try:
                cleanup = "session_gone" if control.result(timeout=max(0, deadline - monotonic())) else "unconfirmed"
            except Exception:
                cleanup = "unconfirmed"
        else:
            # 握手未完成，无法安全寻址会话。等待期限内自行退出，否则封存容量。
            wait([future], timeout=max(0, deadline - monotonic()))
            cleanup = "completed" if future.done() and lifecycle.io.send_status == "not_sent" else "unconfirmed"
        with lifecycle.lock:
            lifecycle.io.cleanup = cleanup
            lifecycle.io.worker_pending = not future.done()
            lifecycle.io.cleanup_worker_pending = control is not None and not control.done()
            lifecycle.io.cleanup_time_ms = (monotonic() - started) * 1000
            return lifecycle.io.model_copy()

    def _execute(
        self, sql: str, values: tuple[Any, ...] | None, lifecycle: QueryLifecycle, enter: Callable[[FeedbackStage], None],
    ) -> ExecutionResult:
        deadline = lifecycle.deadline
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise TimeoutError
        engine = make_engine(self.config, remaining)
        event.listen(engine, "do_connect", lambda dialect, record, args, kwargs: lifecycle.connect(*args, **kwargs))
        with engine.connect() as connection:
            enter("session")
            # sqlglot 使用标准 MySQL 引号与转义规则。遇到不匹配的会话模式时终止。
            mode, server_uuid = connection.exec_driver_sql("SELECT @@SESSION.sql_mode, @@server_uuid").one()
            with lifecycle.lock:
                lifecycle.server_uuid = server_uuid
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
                with lifecycle.lock:
                    lifecycle.check()
                    lifecycle.io.driver_entered = True
                driver.target_query = True
                try:
                    cursor.execute(sql, values)
                except MySQLError as exc:
                    code = exc.args[0] if exc.args else None
                    if lifecycle.io.send_status == "sent" and isinstance(code, int) and code >= 1000 and not 2000 <= code < 3000:
                        lifecycle.confirm_response(finished=True)
                    raise
                lifecycle.confirm_response()
                columns = [column[0] for column in cursor.description]
                rows = cursor.fetchmany(self.max_rows + 1)
                complete = len(rows) <= self.max_rows
                if complete:
                    lifecycle.confirm_response(finished=True)
                return ExecutionResult(
                    success=True, source="mysql", columns=columns, rows=rows[: self.max_rows], truncated=not complete,
                )
            finally:
                driver.target_query = False
                if not complete:
                    # PyMySQL 在关闭游标和析构结果时都会排空流。放弃结果时先禁用该清理路径。
                    if cursor._result is not None:
                        cursor._result.unbuffered_active = False
                    connection.invalidate()
                cursor.close()
