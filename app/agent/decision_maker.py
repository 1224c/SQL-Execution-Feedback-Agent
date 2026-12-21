from collections.abc import Collection
from dataclasses import dataclass

from app.config import RunConfig
from app.schemas import Action, ErrorType, Feedback, Strategy

REPAIRABLE = frozenset({
    ErrorType.SYNTAX_ERROR, ErrorType.UNKNOWN_COLUMN, ErrorType.UNKNOWN_TABLE, ErrorType.TYPE_ERROR,
})


@dataclass(frozen=True)
class Decision:
    action: Action
    reason: str


class DecisionMaker:
    def __init__(self, repairable: Collection[ErrorType] = REPAIRABLE):
        self.repairable = frozenset(repairable)

    def decide(
        self, feedback: Feedback, strategy: Strategy, config: RunConfig,
        repair_count: int, retry_count: int, remaining: float,
        timeout_retries: int = 0,
    ) -> Decision:
        if remaining <= 0:
            return Decision(Action.TERMINATE, "task_budget_exhausted")
        if feedback.status == "success":
            return Decision(Action.ACCEPT, "empty_result" if feedback.row_count == 0 else "execution_succeeded")
        if strategy == Strategy.DIRECT:
            return Decision(Action.TERMINATE, f"direct_{feedback.error_type.value.lower()}")
        if feedback.error_type == ErrorType.TIMEOUT:
            # 仅对服务端明确中断的查询允许有限重试，避免客户端超时后重复提交。
            if feedback.source != "mysql" or feedback.error_code != 3024 or feedback.stage != "execution":
                return Decision(Action.TERMINATE, "timeout_unconfirmed")
            if timeout_retries >= config.max_timeout_retries or retry_count >= config.max_retries:
                return Decision(Action.TERMINATE, "timeout_retry_limit")
            if remaining < config.sql_timeout:
                return Decision(Action.TERMINATE, "insufficient_time_for_retry")
            return Decision(Action.RETRY, "timeout_retry_budget_available")
        if feedback.stage == "execution" and feedback.error_type in self.repairable:
            if repair_count >= config.max_repairs:
                return Decision(Action.TERMINATE, "repair_limit_reached")
            return Decision(Action.REPAIR, "repairable_execution_error")
        if feedback.is_transient:
            if retry_count >= config.max_retries:
                return Decision(Action.TERMINATE, "retry_limit_reached")
            return Decision(Action.RETRY, "transient_execution_error")
        return Decision(Action.TERMINATE, feedback.error_type.value.lower())
