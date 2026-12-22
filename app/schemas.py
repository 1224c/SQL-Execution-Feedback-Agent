from enum import StrEnum
from typing import Any, Literal
from uuid import uuid4

from pydantic import BaseModel, Field, model_validator


class Strategy(StrEnum):
    DIRECT = "direct"
    FEEDBACK_REPAIR = "feedback_repair"


class Action(StrEnum):
    ACCEPT = "ACCEPT"
    REPAIR = "REPAIR"
    RETRY = "RETRY"
    TERMINATE = "TERMINATE"


class ErrorType(StrEnum):
    SUCCESS = "SUCCESS"
    SYNTAX_ERROR = "SYNTAX_ERROR"
    UNKNOWN_COLUMN = "UNKNOWN_COLUMN"
    UNKNOWN_TABLE = "UNKNOWN_TABLE"
    TYPE_ERROR = "TYPE_ERROR"
    TIMEOUT = "TIMEOUT"
    CONNECTION_ERROR = "CONNECTION_ERROR"
    PERMISSION_ERROR = "PERMISSION_ERROR"
    RESOURCE_ERROR = "RESOURCE_ERROR"
    SAFETY_ERROR = "SAFETY_ERROR"
    UNKNOWN_ERROR = "UNKNOWN_ERROR"


FeedbackStage = Literal["validation", "connection", "session", "execution"]
FeedbackSource = Literal["validator", "driver", "mysql", "client", "unknown"]


class ExecutionIO(BaseModel):
    driver_entered: bool = False
    send_status: Literal["not_sent", "unknown", "sent", "server_confirmed"] = "not_sent"
    session_id: int | None = None
    cleanup: Literal["not_needed", "completed", "session_gone", "unconfirmed"] = "not_needed"
    cleanup_time_ms: float = 0
    client_timeout: bool = False
    worker_pending: bool = False
    cleanup_worker_pending: bool = False
    internal_error_type: str | None = None

    @property
    def submitted(self) -> bool:
        return self.send_status in {"sent", "server_confirmed"}


class ExecutionResult(BaseModel):
    stage: FeedbackStage = "execution"
    source: FeedbackSource = "unknown"
    success: bool
    rows: list[tuple[Any, ...]] = Field(default_factory=list)
    columns: list[str] = Field(default_factory=list)
    execution_time_ms: float = 0
    error_message: str | None = None
    error_code: int | None = None
    error_type: ErrorType | None = None
    truncated: bool = False
    io: ExecutionIO = Field(default_factory=ExecutionIO)

    @property
    def row_count(self) -> int | None:
        return len(self.rows) if self.success else None


class Feedback(BaseModel):
    stage: FeedbackStage = "execution"
    source: FeedbackSource = "unknown"
    status: Literal["success", "failed"]
    error_type: ErrorType
    error_code: int | None = None
    error_message: str | None = None
    execution_time_ms: float = 0
    row_count: int | None = None
    truncated: bool = False
    is_transient: bool = False
    io: ExecutionIO = Field(default_factory=ExecutionIO)


class RepairProposal(BaseModel):
    model_config = {"extra": "forbid", "strict": True}

    action: Literal["REPAIR", "TERMINATE"]
    repaired_sql: str | None
    reason: str = Field(min_length=1)
    confidence: float = Field(ge=0, le=1)
    assumptions: list[str]
    needs_clarification: bool

    @model_validator(mode="after")
    def check_action(self) -> "RepairProposal":
        if self.action == Action.REPAIR and not (self.repaired_sql or "").strip():
            raise ValueError("REPAIR requires a SQL candidate")
        if self.action == Action.TERMINATE and self.repaired_sql is not None:
            raise ValueError("TERMINATE requires null repaired_sql")
        return self


class AttemptRecord(BaseModel):
    attempt_number: int
    sql: str
    submitted: bool
    feedback: Feedback
    action: Action
    decision_reason: str
    schema_time_ms: float | None = None
    llm_time_ms: float | None = None
    llm_tokens: int | None = None
    repair_proposal: RepairProposal | None = None
    repair_error: str | None = None


class RunResult(BaseModel):
    run_id: str = Field(default_factory=lambda: str(uuid4()))
    experiment_id: str | None = None
    case_id: str | None = None
    repetition: int | None = None
    strategy: Strategy
    task_description: str | None = None
    initial_sql: str
    final_sql: str
    final_status: Literal["success", "terminated"]
    termination_reason: str | None = None
    total_attempts: int
    executor_calls: int = 0
    driver_calls: int = 0
    server_confirmed_count: int = 0
    unknown_send_count: int = 0
    repair_count: int
    retry_count: int
    total_execution_time_ms: float
    total_db_time_ms: float
    total_llm_tokens: int
    result: ExecutionResult | None = None
    attempts: list[AttemptRecord]
    result_correct: bool | None = None
    evaluation_reason: str | None = None


class BenchmarkCase(BaseModel):
    case_id: str = Field(min_length=1)
    task_description: str = Field(min_length=1)
    initial_sql: str = Field(min_length=1)
    reference_sql: str = Field(min_length=1)
    error_category: str = Field(min_length=1)
