from datetime import datetime
from enum import StrEnum
from typing import Any, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field

from app.database.parameters import ColumnType
from app.schemas import ExecutionResult, Feedback


class ParameterBinding(BaseModel):
    model_config = ConfigDict(extra="forbid", str_min_length=1)

    source_task: str
    column: str
    mode: Literal["scalar"] = "scalar"
    value_type: ColumnType | None = None


class SQLTask(BaseModel):
    model_config = ConfigDict(extra="forbid")

    task_id: str = Field(min_length=1)
    sql: str
    depends_on: list[str] = Field(default_factory=list)
    description: str | None = None
    bindings: dict[str, ParameterBinding] = Field(default_factory=dict)
    external_bindings: dict[str, str] = Field(default_factory=dict)


class Workflow(BaseModel):
    model_config = ConfigDict(extra="forbid")

    workflow_id: str = Field(min_length=1)
    tasks: list[SQLTask]
    external_inputs: dict[str, Any] = Field(default_factory=dict, repr=False)


class TaskState(StrEnum):
    PENDING = "PENDING"
    READY = "READY"
    RUNNING = "RUNNING"
    SUCCESS = "SUCCESS"
    FAILED = "FAILED"
    BLOCKED = "BLOCKED"


class WorkflowStatus(StrEnum):
    SUCCESS = "SUCCESS"
    PARTIAL_FAILURE = "PARTIAL_FAILURE"
    FAILED = "FAILED"
    INVALID = "INVALID"
    PAUSED = "PAUSED"


class StateTransition(BaseModel):
    task_id: str
    previous: TaskState | None
    current: TaskState
    timestamp: datetime
    reason: str
    monotonic_ns: int | None = None


class ConcurrencyEvent(BaseModel):
    task_id: str
    phase: Literal["started", "finished"]
    timestamp: datetime
    elapsed_time_ms: float
    active_tasks: int
    monotonic_ns: int | None = None


class TaskResult(BaseModel):
    task_id: str
    sql: str
    depends_on: list[str]
    params: dict[str, Any] = Field(default_factory=dict)
    state: TaskState = TaskState.PENDING
    execution: ExecutionResult | None = None
    feedback: Feedback | None = None
    submitted: bool = False
    ready_time: datetime | None = None
    dependency_ready_ns: int | None = None
    submitted_ns: int | None = None
    started_ns: int | None = None
    finished_ns: int | None = None
    submitted_time: datetime | None = None
    started_time: datetime | None = None
    finished_time: datetime | None = None
    waiting_time_ms: float | None = None
    execution_time_ms: float = 0
    failure_reason: str | None = None
    failure_detail: str | None = None
    blocked_by: list[str] = Field(default_factory=list)


class WorkflowRunResult(BaseModel):
    workflow_id: str
    run_id: str = Field(default_factory=lambda: str(uuid4()))
    final_status: WorkflowStatus
    total_tasks: int
    successful_tasks: int = 0
    failed_tasks: int = 0
    blocked_tasks: int = 0
    executor_calls: int = 0
    driver_calls: int = 0
    server_confirmed_count: int = 0
    unknown_send_count: int = 0
    cleanup_time_ms: float = 0
    origin_ns: int | None = None
    roots_ready_ns: int | None = None
    submitted_sql_count: int = 0
    total_time_ms: float
    scheduling_strategy: str = "serial"
    max_workers: int = 1
    peak_concurrency: int = 0
    validation_error: str | None = None
    planned_order: list[str] = Field(default_factory=list)
    submission_order: list[str] = Field(default_factory=list)
    actual_order: list[str] = Field(default_factory=list)
    completion_order: list[str] = Field(default_factory=list)
    dependency_graph: dict[str, list[str]]
    input_tasks: list[tuple[str, list[str]]] = Field(default_factory=list)
    task_results: dict[str, TaskResult] = Field(default_factory=dict)
    state_transitions: list[StateTransition] = Field(default_factory=list)
    concurrency_events: list[ConcurrencyEvent] = Field(default_factory=list)
