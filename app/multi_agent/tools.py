from collections.abc import Callable

from app.multi_agent.roles import VerifierAgent
from app.multi_agent.schemas import Action, ProposedAction, Verification
from app.multi_agent.shared_state import SharedWorkflowState
from app.workflow.dependency_graph import topological_order
from app.workflow.schemas import StateTransition, TaskResult, WorkflowRunResult
from app.workflow.workflow_executor import WorkflowExecutor


class ExecutorAgent:
    """一次性执行入口。许可绑定当前运行，执行目标只取自原始图。"""

    def __init__(self, executor: WorkflowExecutor, state: SharedWorkflowState,
                 checkpoint: Callable[[Verification], bool] | None):
        self.executor = executor
        self.state = state
        self.checkpoint = checkpoint
        self._permit: object | None = None
        self._used = False

    def validate_workflow(self) -> list[str]:
        return topological_order(self.state.request.workflow)

    def authorize(self, role: str) -> object:
        if role != "controller" or self._permit is not None or self._used:
            raise PermissionError("execution authorization denied")
        self.validate_workflow()
        self._permit = object()
        return self._permit

    def execute(self, permit: object) -> WorkflowRunResult:
        if self._permit is None or permit is not self._permit or self._used:
            raise PermissionError("execution permit invalid or already consumed")
        self._used = True
        self.state.emit("EXECUTION_REQUEST", "controller", "executor",
                        payload={"scheduler": self.executor.scheduler.name, "max_workers": self.executor.scheduler.max_workers})
        return self.executor.run(self.state.request.workflow, observer=self, run_id=self.state.run_id)

    def transition(self, event: StateTransition) -> None:
        self.state.transition(event)

    def terminal(self, task: TaskResult) -> bool:
        rule = VerifierAgent.rules(self.state.request, task)
        fact = self.state.publish(task, rule)
        self.state.emit("EXECUTION_FEEDBACK", "executor", "controller", task_id=task.task_id,
                        evidence=rule.evidence_refs, payload=fact.model_dump(mode="json"))
        if self.checkpoint is not None and task.task_id in self.state.request.checkpoints:
            return self.checkpoint(rule)
        return True


def action_allowed(proposal: ProposedAction, verification: Verification, *, complete: bool, eligible: list[str]) -> bool:
    if proposal.action == Action.REQUEST_CLARIFICATION:
        return True
    if proposal.action == Action.REPORT_FAILURE:
        return verification.rule_status == "EXECUTION_FAILED"
    if proposal.action == Action.REQUEST_REPLAN:
        return bool(eligible) and (verification.rule_status == "CONTRACT_VIOLATION" or
                                   verification.semantic_status == "NEED_REPLAN")
    if verification.rule_status != "VALID" or verification.semantic_status != "VALID":
        return False
    if complete and verification.goal_status != "SUPPORTED":
        return False
    return proposal.action == (Action.FINISH if complete else Action.CONTINUE_EXECUTION)
