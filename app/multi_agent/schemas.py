from datetime import datetime
from enum import StrEnum
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.database.parameters import ColumnType
from app.workflow.schemas import TaskState, Workflow, WorkflowRunResult

Mode = Literal["static", "mock", "real"]
ShortText = Annotated[str, Field(min_length=1, max_length=600)]
GoalStatus = Literal["SUPPORTED", "VIOLATED", "UNKNOWN"]
Scalar = bool | int | float | str


class ValueConstraint(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)

    column: ShortText
    operator: Literal["eq", "in", "range", "not_null"]
    value: Scalar | list[Scalar] | None = None

    @field_validator("value")
    @classmethod
    def bounded_values(cls, value):
        values = value if isinstance(value, list) else [value]
        if len(values) > 32 or any(isinstance(item, str) and len(item) > 256 for item in values):
            raise ValueError("constraint operands exceed the supported size")
        return value

    @model_validator(mode="after")
    def validate_operand(self):
        value = self.value
        if self.operator == "not_null":
            valid = value is None
        elif self.operator == "eq":
            valid = value is not None and not isinstance(value, list)
        elif self.operator == "in":
            valid = isinstance(value, list) and bool(value)
        else:
            valid = (isinstance(value, list) and len(value) == 2
                     and all(type(item) in (int, float) for item in value) and value[0] <= value[1])
        if not valid:
            raise ValueError("invalid operand for the selected constraint operator")
        return self


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    expected_artifact: ShortText | None = None
    required_columns: list[str] = Field(default_factory=list)
    min_rows: int | None = Field(default=None, ge=0)
    max_rows: int | None = Field(default=None, ge=0)
    require_complete: bool = False
    column_types: dict[str, ColumnType] = Field(default_factory=dict)
    nullable: dict[str, bool] = Field(default_factory=dict)
    value_constraints: list[ValueConstraint] = Field(default_factory=list, max_length=16)
    disclose_numeric_scalar: bool = False
    disclose_text_columns: list[Annotated[str, Field(min_length=1, max_length=64)]] = Field(
        default_factory=list, max_length=3,
    )

    @model_validator(mode="after")
    def check_rows(self):
        if self.min_rows is not None and self.max_rows is not None and self.min_rows > self.max_rows:
            raise ValueError("min_rows exceeds max_rows")
        if len(set(self.disclose_text_columns)) != len(self.disclose_text_columns) or any(
            self.column_types.get(column) != "string" for column in self.disclose_text_columns
        ):
            raise ValueError("disclosed text columns must be unique and explicitly typed as strings")
        return self


class AgentWorkflow(BaseModel):
    model_config = ConfigDict(extra="forbid")
    workflow: Workflow
    task_goal: ShortText
    checkpoints: list[str] = Field(default_factory=list)
    contracts: dict[str, Contract] = Field(default_factory=dict)

    @model_validator(mode="after")
    def check_task_references(self):
        identifiers = {task.task_id for task in self.workflow.tasks}
        if (set(self.checkpoints) | self.contracts.keys()) - identifiers:
            raise ValueError("checkpoints and contracts must refer to workflow tasks")
        if len(set(self.checkpoints)) != len(self.checkpoints):
            raise ValueError("checkpoints must be unique")
        return self


class Output(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Plan(Output):
    status: Literal["PLAN_ACCEPTED", "NEED_CLARIFICATION"]
    summary: ShortText
    uncertain_tasks: list[str] = Field(default_factory=list, description="Exact existing task IDs only.")
    observations_required: list[str] = Field(
        default_factory=list,
        description="Exact existing task IDs requiring observation. Put prose or observation criteria in reason.",
    )
    reason: ShortText


class SemanticReview(Output):
    status: Literal["VALID", "NEED_REPLAN", "NEED_CLARIFICATION", "UNKNOWN"]
    evidence_refs: list[str] = Field(min_length=1)
    reason: ShortText


class Action(StrEnum):
    CONTINUE_EXECUTION = "CONTINUE_EXECUTION"
    REQUEST_VERIFICATION = "REQUEST_VERIFICATION"
    REQUEST_REPLAN = "REQUEST_REPLAN"
    REQUEST_CLARIFICATION = "REQUEST_CLARIFICATION"
    FINISH = "FINISH"
    REPORT_FAILURE = "REPORT_FAILURE"


class ProposedAction(Output):
    action: Action
    evidence_refs: list[str] = Field(min_length=1)
    reason: ShortText


class ReplanProposal(Output):
    status: Literal["REPLAN_PROPOSED"]
    affected_task_ids: list[str] = Field(min_length=1)
    reusable_artifact_ids: list[str] = Field(default_factory=list)
    followup_kind: Literal["CLARIFY_SOURCE", "REVIEW_CONTRACT", "REVIEW_DEPENDENCIES", "REVIEW_ARTIFACT"]
    required_followup: ShortText
    evidence_refs: list[str] = Field(min_length=1)
    reason: ShortText


class AgentStatus(StrEnum):
    RUNNING = "RUNNING"
    WAITING_FOR_VERIFICATION = "WAITING_FOR_VERIFICATION"
    COMPLETED = "COMPLETED"
    PAUSED_FOR_REPLAN = "PAUSED_FOR_REPLAN"
    NEED_CLARIFICATION = "NEED_CLARIFICATION"
    FAILED = "FAILED"
    PARTIAL_FAILURE = "PARTIAL_FAILURE"
    INVALID = "INVALID"


class Limits(BaseModel):
    max_calls: int = Field(default=24, gt=0, le=200)
    max_rounds: int = Field(default=12, gt=0, le=100)
    model_timeout: float = Field(default=60, gt=0, le=3600)


class Artifact(BaseModel):
    artifact_id: str
    workflow_id: str
    run_id: str
    source_task_id: str
    columns: list[str]
    column_types: list[list[str]]
    row_count: int
    result_truncated: bool
    created_at: datetime
    validity_status: Literal["VALID", "CONTRACT_VIOLATION", "UNKNOWN"]


class TaskFact(BaseModel):
    evidence_id: str
    task_id: str
    execution_status: TaskState
    feedback: dict[str, Any] | None
    failure_reason: str | None
    execution_time_ms: float
    executor_calls: int
    sql_submitted: bool
    source: str | None
    binding_sources: dict[str, dict[str, str]]
    artifact_id: str | None
    row_count: int | None
    result_truncated: bool | None
    contract_status: Literal["VALID", "CONTRACT_VIOLATION", "EXECUTION_FAILED", "UNKNOWN"]
    goal_status: GoalStatus


class Verification(BaseModel):
    task_id: str | None
    execution_status: TaskState | None
    rule_status: Literal["VALID", "CONTRACT_VIOLATION", "EXECUTION_FAILED", "UNKNOWN"]
    rule_issues: list[str]
    semantic_status: Literal["VALID", "NEED_REPLAN", "NEED_CLARIFICATION", "UNKNOWN"] | None = None
    affected_task_ids: list[str] = Field(default_factory=list)
    evidence_refs: list[str]
    value_checks: list["ValueCheck"] = Field(default_factory=list)
    goal_status: GoalStatus = "UNKNOWN"


class ValueCheck(BaseModel):
    index: int
    column: str
    operator: Literal["eq", "in", "range", "not_null"]
    status: GoalStatus
    complete: bool
    artifact_id: str | None = None
    source: str | None = None


class AgentMessage(BaseModel):
    message_id: str
    run_id: str
    sender: str
    receiver: str
    message_type: str
    task_id: str | None
    context_version: int
    message_sequence: int = 0
    model_call_id: str | None = None
    evidence_refs: list[str]
    payload: dict[str, Any]
    timestamp: datetime
    monotonic_ns: int


class ModelCall(BaseModel):
    input_tokens: int | None = None
    output_tokens: int | None = None
    role: str
    phase: str
    outcome: str
    elapsed_ms: float
    tokens: int | None
    model_call_id: str
    task_id: str | None
    context_version: int
    request_id: str
    response_id: str
    provider_response_id: str | None = None
    provider_model: str | None = None


class DecisionRecord(BaseModel):
    task_id: str | None
    proposed: Action | None
    accepted: bool
    applied: Action
    reason: str
    evidence_refs: list[str]
    monotonic_ns: int
    decision_id: str
    context_version: int
    model_call_id: str | None = None


class AgentRun(BaseModel):
    run_id: str
    workflow_id: str
    mode: Mode
    status: AgentStatus
    goal_status: GoalStatus
    stop_reason: str | None
    elapsed_ms: float
    rounds: int
    workflow: WorkflowRunResult | None
    node_states: dict[str, TaskState]
    facts: dict[str, TaskFact]
    artifacts: dict[str, Artifact]
    verifications: list[Verification]
    decisions: list[DecisionRecord]
    messages: list[AgentMessage]
    model_calls: list[ModelCall]
    plan: Plan | None
    replan: ReplanProposal | None
    pause: dict[str, Any] | None = None
