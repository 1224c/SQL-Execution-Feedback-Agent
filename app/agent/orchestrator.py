from collections.abc import Callable
from time import monotonic

from app.agent.decision_maker import DecisionMaker
from app.agent.feedback_analyzer import analyze
from app.agent.sql_repairer import SQLRepairer
from app.config import RunConfig
from app.database.connection import describe_error
from app.database.sql_validator import validate_sql
from app.schemas import Action, AttemptRecord, ErrorType, ExecutionIO, ExecutionResult, RunResult, Strategy


class Orchestrator:
    def __init__(
        self, execute: Callable[[str, float], ExecutionResult], config: RunConfig, *,
        database_name: str | None = None, read_schema: Callable[[float], str] | None = None,
        repairer: SQLRepairer | None = None, decision_maker: DecisionMaker | None = None,
    ):
        self.execute = execute
        self.config = config
        self.database_name = database_name
        self.read_schema = read_schema
        self.repairer = repairer
        self.decision_maker = decision_maker or DecisionMaker()

    def run(
        self, initial_sql: str, task_description: str | None = None,
        strategy: Strategy = Strategy.FEEDBACK_REPAIR,
    ) -> RunResult:
        started = monotonic()
        deadline = started + self.config.task_timeout
        current_sql = initial_sql
        result = None
        schema = None
        reason = "task_budget_exhausted"
        attempts: list[AttemptRecord] = []
        seen: set[str] = set()
        repair_count = retry_count = timeout_retries = executor_calls = 0
        track_repair_sql = (
            strategy == Strategy.FEEDBACK_REPAIR and self.config.repair_enabled and self.repairer is not None
        )
        # 先校验可注入的执行回调；SQLExecutor 自身也为独立调用保留校验。
        validation = validate_sql(current_sql, self.database_name)
        while (remaining := deadline - monotonic()) > 0:
            if validation.expression is not None:
                retrying = bool(attempts and attempts[-1].action == Action.RETRY)
                if not retrying and track_repair_sql:
                    seen.add(validation.expression.sql(dialect="mysql", comments=False))
                remaining = deadline - monotonic()
                if remaining <= 0:
                    break
                if retrying:
                    retry_count += 1
                    if attempts[-1].feedback.error_type == ErrorType.TIMEOUT:
                        timeout_retries += 1
                executor_calls += 1
                try:
                    result = self.execute(current_sql, min(self.config.sql_timeout, remaining))
                except Exception as exc:
                    result = ExecutionResult(
                        success=False, source="client", error_type=ErrorType.UNKNOWN_ERROR,
                        io=ExecutionIO(internal_error_type=type(exc).__name__),
                    )
            else:
                result = ExecutionResult(
                    stage="validation", source="validator",
                    success=False, error_type=ErrorType.SAFETY_ERROR, error_message=validation.error,
                )
            feedback = analyze(result)
            decision = self.decision_maker.decide(
                feedback, strategy, self.config, repair_count, retry_count, deadline - monotonic(),
                timeout_retries=timeout_retries,
            )
            record = AttemptRecord(
                attempt_number=len(attempts) + 1, sql=current_sql, submitted=result.io.submitted,
                feedback=feedback, action=decision.action, decision_reason=decision.reason,
            )
            attempts.append(record)
            if result.io.cleanup == "unconfirmed":
                record.action = Action.TERMINATE
                record.decision_reason = reason = "database_capacity_unconfirmed"
                break
            if decision.action == Action.ACCEPT:
                reason = None
                break
            if decision.action == Action.TERMINATE:
                reason = decision.reason
                break
            if decision.action == Action.RETRY:
                continue

            if not self.config.repair_enabled:
                record.repair_error = reason = "repair_disabled"
                break
            if self.repairer is None or self.read_schema is None:
                record.repair_error = reason = "repair_unavailable"
                break
            # 仅在修正需要时读取一次 Schema，Direct 与成功查询不会增加元数据请求。
            if schema is None:
                schema_started = monotonic()
                remaining = deadline - schema_started
                if remaining <= 0:
                    break
                try:
                    schema = self.read_schema(min(self.config.sql_timeout, remaining))
                except TimeoutError:
                    record.repair_error = reason = "schema_timeout"
                    break
                except Exception as exc:
                    error = describe_error(exc)
                    record.repair_error = f"Schema read failed ({error.code}): {error.message}"
                    reason = "schema_read_failed"
                    break
                finally:
                    record.schema_time_ms = (monotonic() - schema_started) * 1000
            remaining = deadline - monotonic()
            if remaining <= 0:
                break

            repair_count += 1
            llm_started = monotonic()
            outcome = self.repairer.propose(
                task=task_description, initial_sql=initial_sql, current_sql=current_sql,
                schema=schema, feedback=feedback, attempts=attempts[:-1],
                repair_number=repair_count, remaining=remaining,
            )
            record.llm_time_ms = (monotonic() - llm_started) * 1000
            record.llm_tokens = outcome.tokens
            record.repair_proposal = proposal = outcome.proposal
            record.repair_error = outcome.error
            if monotonic() >= deadline:
                break
            if proposal is None:
                reason = outcome.error or "invalid_llm_response"
                break
            if proposal.action == Action.TERMINATE or proposal.needs_clarification:
                reason = "clarification_needed" if proposal.needs_clarification else "model_terminated"
                break
            if proposal.confidence < self.config.min_repair_confidence:
                reason = "low_repair_confidence"
                break
            candidate = proposal.repaired_sql
            validation = validate_sql(candidate, self.database_name)
            if validation.expression is None:
                record.repair_error = validation.error
                reason = "unsafe_repair"
                break
            if validation.expression.sql(dialect="mysql", comments=False) in seen:
                record.repair_error = reason = "duplicate_repair"
                break
            current_sql = candidate

        return RunResult(
            strategy=strategy, task_description=task_description, initial_sql=initial_sql,
            final_sql=attempts[-1].sql if attempts else initial_sql,
            final_status="success" if reason is None else "terminated", termination_reason=reason,
            total_attempts=sum(attempt.submitted for attempt in attempts), repair_count=repair_count,
            executor_calls=executor_calls, driver_calls=sum(a.feedback.io.driver_entered for a in attempts),
            server_confirmed_count=sum(a.feedback.io.send_status == "server_confirmed" for a in attempts),
            unknown_send_count=sum(a.feedback.io.send_status == "unknown" for a in attempts),
            retry_count=retry_count, total_execution_time_ms=(monotonic() - started) * 1000,
            total_db_time_ms=sum(attempt.feedback.execution_time_ms for attempt in attempts),
            total_llm_tokens=sum(attempt.llm_tokens or 0 for attempt in attempts),
            result=result, attempts=attempts,
        )
