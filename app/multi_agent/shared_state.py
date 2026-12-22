from datetime import datetime, timezone
from time import monotonic_ns
from uuid import uuid4

from app.multi_agent.schemas import AgentMessage, AgentStatus, AgentWorkflow, Artifact, TaskFact, Verification
from app.workflow.schemas import StateTransition, TaskResult, TaskState


class SharedWorkflowState:
    """由协调线程写入。角色只收到新建的 JSON 快照。"""

    def __init__(self, request: AgentWorkflow):
        self.request = request.model_copy(deep=True)
        self.run_id = str(uuid4())
        self.version = 0
        self.states = {task.task_id: TaskState.PENDING for task in request.workflow.tasks}
        self.tasks = {task.task_id: task for task in self.request.workflow.tasks}
        self.facts: dict[str, TaskFact] = {}
        self.artifacts: dict[str, Artifact] = {}
        self.verifications: list[Verification] = []
        self.messages: list[AgentMessage] = []
        self.status = AgentStatus.RUNNING

    def transition(self, event: StateTransition) -> None:
        self.states[event.task_id] = event.current
        self.version += 1

    def publish(self, task: TaskResult, verification: Verification) -> TaskFact:
        self.version += 1
        self.states[task.task_id] = task.state
        evidence = f"feedback-{self.run_id}-{self.version}"
        artifact_id = None
        result = task.execution
        workflow_id = self.request.workflow.workflow_id
        if task.state == TaskState.SUCCESS and result is not None:
            artifact_id = f"artifact-{self.run_id}-{self.version}"
            self.artifacts[artifact_id] = Artifact(
                artifact_id=artifact_id, workflow_id=workflow_id, run_id=self.run_id, source_task_id=task.task_id,
                columns=result.columns, column_types=[
                    sorted({type(row[index]).__name__ for row in result.rows}) for index in range(len(result.columns))
                ], row_count=len(result.rows), result_truncated=result.truncated, created_at=datetime.now(timezone.utc),
                validity_status="VALID" if verification.rule_status == "VALID" else "CONTRACT_VIOLATION",
            )
        lineage = {}
        for name, binding in self.tasks[task.task_id].bindings.items():
            upstream = self.facts.get(binding.source_task)
            if name in task.params and upstream and upstream.artifact_id:
                lineage[name] = {"source_task_id": binding.source_task, "column": binding.column,
                                 "artifact_id": upstream.artifact_id}
        feedback = None
        if task.feedback is not None:
            feedback = task.feedback.model_dump(mode="json", include={"stage", "source", "error_type", "error_code"})
        if result is not None:
            feedback = {**(feedback or {}), "io": result.io.model_dump(mode="json", exclude={"session_id"})}
        fact = TaskFact(
            evidence_id=evidence, task_id=task.task_id, execution_status=task.state, feedback=feedback,
            failure_reason=task.failure_reason, execution_time_ms=task.execution_time_ms,
            executor_calls=int(task.started_ns is not None), sql_submitted=task.submitted,
            source=result.source if result else None, binding_sources=lineage, artifact_id=artifact_id,
            row_count=result.row_count if result else None, result_truncated=result.truncated if result else None,
        )
        self.facts[task.task_id] = fact
        verification.evidence_refs = [evidence] + ([artifact_id] if artifact_id else [])
        self.verifications.append(verification)
        return fact

    def pending_descendants(self, task_id: str) -> list[str]:
        reachable = {task_id}
        remaining = list(self.tasks.values())
        while additions := [task for task in remaining if set(task.depends_on) & reachable]:
            reachable.update(task.task_id for task in additions)
            remaining = [task for task in remaining if task.task_id not in reachable]
        return [key for key in self.tasks if key != task_id and key in reachable
                and self.states[key] in (TaskState.PENDING, TaskState.READY)]

    def snapshot(self) -> dict:
        return {
            "workflow_id": self.request.workflow.workflow_id, "run_id": self.run_id, "version": self.version,
            "plan_version": 1, "task_goal": self.request.task_goal, "status": self.status.value,
            "tasks": [{"task_id": task.task_id, "depends_on": list(task.depends_on), "description": task.description,
                       "checkpoint": task.task_id in self.request.checkpoints,
                       "bindings": {key: value.model_dump() for key, value in task.bindings.items()},
                       "contract": self.request.contracts[task.task_id].model_dump()
                       if task.task_id in self.request.contracts else None} for task in self.tasks.values()],
            "states": {key: value.value for key, value in self.states.items()},
            "facts": [fact.model_dump(mode="json") for fact in self.facts.values()],
            "artifacts": [artifact.model_dump(mode="json") for artifact in self.artifacts.values()],
        }

    def emit(self, kind: str, sender: str, receiver: str, *, task_id: str | None = None,
             evidence: list[str] | None = None, payload: dict | None = None) -> None:
        self.version += 1
        self.messages.append(AgentMessage(
            message_id=f"message-{self.run_id}-{self.version}", run_id=self.run_id, sender=sender, receiver=receiver,
            message_type=kind, task_id=task_id, context_version=self.version, evidence_refs=evidence or [],
            payload=payload or {}, timestamp=datetime.now(timezone.utc), monotonic_ns=monotonic_ns(),
        ))
