from datetime import datetime
from enum import StrEnum
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.workflow.schemas import TaskState, Workflow, WorkflowRunResult

Mode = Literal["static", "mock", "real"]
ShortText = Annotated[str, Field(min_length=1, max_length=600)]


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_artifact: ShortText | None = None
    required_columns: list[str] = Field(default_factory=list)
    min_rows: int | None = Field(default=None, ge=0)
    max_rows: int | None = Field(default=None, ge=0)
    require_complete: bool = False

    @model_validator(mode="after")
    def check_rows(self):
        if self.min_rows is not None and self.max_rows is not None and self.min_rows > self.max_rows:
            raise ValueError("min_rows exceeds max_rows")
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
    uncertain_tasks: list[str] = Field(default_factory=list)
    observations_required: list[str] = Field(default_factory=list)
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
    validity_status: Literal["VALID", "CONTRACT_VIOLATION"]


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


class Verification(BaseModel):
    task_id: str | None
    execution_status: TaskState | None
    rule_status: Literal["VALID", "CONTRACT_VIOLATION", "EXECUTION_FAILED", "UNKNOWN"]
    rule_issues: list[str]
    semantic_status: Literal["VALID", "NEED_REPLAN", "NEED_CLARIFICATION", "UNKNOWN"] | None = None
    affected_task_ids: list[str] = Field(default_factory=list)
    evidence_refs: list[str]


class AgentMessage(BaseModel):
    message_id: str
    run_id: str
    sender: str
    receiver: str
    message_type: str
    task_id: str | None
    context_version: int
    evidence_refs: list[str]
    payload: dict[str, Any]
    timestamp: datetime
    monotonic_ns: int


class ModelCall(BaseModel):
    role: str
    phase: str
    outcome: str
    elapsed_ms: float
    tokens: int | None


class DecisionRecord(BaseModel):
    task_id: str | None
    proposed: Action | None
    accepted: bool
    applied: Action
    reason: str
    evidence_refs: list[str]
    monotonic_ns: int


class AgentRun(BaseModel):
    run_id: str
    workflow_id: str
    mode: Mode
    status: AgentStatus
    goal_status: Literal["SUPPORTED", "NOT_MET", "UNKNOWN"]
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
