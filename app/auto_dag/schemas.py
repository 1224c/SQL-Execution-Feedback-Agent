from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.database.parameters import ColumnType
from app.multi_agent.schemas import Contract, Output, ShortText

PlanningMode = Literal["rule", "mock", "real"]
Identifier = Annotated[str, Field(min_length=1, max_length=96)]
Scalar = str | int | float | bool


class InputModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)


class Port(InputModel):
    type: ColumnType
    description: ShortText | None = None


class SourceTask(InputModel):
    task_id: Identifier
    description: ShortText
    sql: Annotated[str, Field(min_length=1, max_length=16000)]
    inputs: dict[Identifier, Port] = Field(default_factory=dict)
    outputs: dict[Identifier, Port] = Field(default_factory=dict)
    contract: Contract = Field(default_factory=Contract)
    checkpoint: bool = False


class OrderConstraint(InputModel):
    source_task_id: Identifier
    target_task_id: Identifier
    reason: ShortText


class PlanningRequest(InputModel):
    workflow_id: Identifier
    goal: ShortText
    tasks: list[SourceTask] = Field(min_length=1, max_length=40)
    external_inputs: dict[Identifier, Scalar] = Field(default_factory=dict, repr=False)
    schema_metadata: dict[Identifier, dict[Identifier, ColumnType]] = Field(default_factory=dict)
    required_order: list[OrderConstraint] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_ids(self):
        ids = {task.task_id for task in self.tasks}
        if len(ids) != len(self.tasks) or any(not key.strip() for key in ids):
            raise ValueError("task IDs must be unique and nonblank")
        pairs = {(edge.source_task_id, edge.target_task_id) for edge in self.required_order}
        if len(pairs) != len(self.required_order) or any(a not in ids or b not in ids or a == b for a, b in pairs):
            raise ValueError("required order must refer to distinct tasks without duplicate edges")
        return self


class Edge(Output):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    source_task_id: Identifier
    target_task_id: Identifier
    dependency_type: Literal["DATA", "BUSINESS"]
    reason: ShortText


class Source(Output):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    target_task_id: Identifier
    parameter_name: Identifier
    source_type: Literal["EXTERNAL_INPUT", "TASK_OUTPUT"]
    source_key: Identifier | None = None
    source_task_id: Identifier | None = None
    source_column: Identifier | None = None

    @model_validator(mode="after")
    def validate_source(self):
        if self.source_type == "EXTERNAL_INPUT":
            valid = self.source_key is not None and self.source_task_id is None and self.source_column is None
        else:
            valid = self.source_key is None and self.source_task_id is not None and self.source_column is not None
        if not valid:
            raise ValueError("source fields do not match source_type")
        return self


class Proposal(Output):
    status: Literal["PROPOSED", "NEED_CLARIFICATION", "UNPLANNABLE"]
    dependencies: tuple[Edge, ...] = ()
    parameter_bindings: tuple[Source, ...] = ()
    unresolved_issues: tuple[tuple[Identifier, Identifier], ...] = Field(default=(), description="Task ID and input parameter pairs")
    reason: ShortText


class InitialReview(Output):
    status: Literal["APPROVED", "NEED_CLARIFICATION", "REJECTED"]
    reason: ShortText


class Finding(BaseModel):
    code: str
    task_id: str | None = None
    parameter: str | None = None
