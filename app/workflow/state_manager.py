from collections.abc import Iterable
from datetime import datetime, timezone
from time import monotonic_ns

from app.workflow.schemas import StateTransition, TaskState

ALLOWED_TRANSITIONS = {
    TaskState.PENDING: {TaskState.READY, TaskState.BLOCKED},
    TaskState.READY: {TaskState.RUNNING},
    TaskState.RUNNING: {TaskState.SUCCESS, TaskState.FAILED},
}


class StateManager:
    def __init__(self, task_ids: Iterable[str]):
        self.states: dict[str, TaskState] = {}
        self.history: list[StateTransition] = []
        for task_id in task_ids:
            self.states[task_id] = TaskState.PENDING
            self.history.append(StateTransition(
                task_id=task_id, previous=None, current=TaskState.PENDING,
                timestamp=datetime.now(timezone.utc), reason="workflow_initialized", monotonic_ns=monotonic_ns(),
            ))

    def transition(self, task_id: str, target: TaskState, reason: str) -> StateTransition:
        previous = self.states[task_id]
        if target not in ALLOWED_TRANSITIONS.get(previous, ()):
            raise ValueError(f"{task_id}: illegal transition {previous} → {target}")
        self.states[task_id] = target
        event = StateTransition(
            task_id=task_id, previous=previous, current=target,
            timestamp=datetime.now(timezone.utc), reason=reason, monotonic_ns=monotonic_ns(),
        )
        self.history.append(event)
        return event
