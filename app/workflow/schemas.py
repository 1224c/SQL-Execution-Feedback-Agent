from datetime import datetime
from enum import StrEnum
from typing import Any, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field

from app.schemas import ExecutionResult, Feedback


class ParameterBinding(BaseModel):
    model_config = ConfigDict(extra="forbid", str_min_length=1)

    source_task: str
    column: str
    mode: Literal["scalar"] = "scalar"


class SQLTask(BaseModel):
    model_config = ConfigDict(extra="forbid")

    task_id: str = Field(min_length=1)
    sql: str
    depends_on: list[str] = Field(default_factory=list)
    description: str | None = None
    bindings: dict[str, ParameterBinding] = Field(default_factory=dict)


class Workflow(BaseModel):
    model_config = ConfigDict(extra="forbid")

    workflow_id: str = Field(min_length=1)
    tasks: list[SQLTask]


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


class StateTransition(BaseModel):
    task_id: str
    previous: TaskState | None
    current: TaskState
    timestamp: datetime
    reason: str


class TaskResult(BaseModel):
    task_id: str
    sql: str
    depends_on: list[str]
    params: dict[str, Any] = Field(default_factory=dict)
    state: TaskState = TaskState.PENDING
    execution: ExecutionResult | None = None
    feedback: Feedback | None = None
    submitted: bool = False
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
    submitted_sql_count: int = 0
    total_time_ms: float
    validation_error: str | None = None
    planned_order: list[str] = Field(default_factory=list)
    actual_order: list[str] = Field(default_factory=list)
    dependency_graph: dict[str, list[str]]
    task_results: dict[str, TaskResult] = Field(default_factory=dict)
    state_transitions: list[StateTransition] = Field(default_factory=list)
