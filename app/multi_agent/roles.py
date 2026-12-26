from app.multi_agent.contracts import check_contract, goal_from_checks
from app.auto_dag.schemas import InitialReview, Proposal
from app.multi_agent.llm_client import ModelIssue, ModelSession
from app.multi_agent.schemas import AgentWorkflow, Plan, ReplanProposal, SemanticReview, Verification
from app.workflow.parameter_resolver import BindingError, resolve_parameters
from app.workflow.schemas import TaskResult, TaskState


class PlannerAgent:
    def __init__(self, model: ModelSession):
        self.model = model

    def generate_initial_plan(self, context: dict) -> Proposal:
        return self.model.ask("planner", "initial_plan", Proposal, context)

    def plan(self, context: dict, checkpoints: list[str]) -> Plan:
        plan = self.model.ask("planner", "plan", Plan, {"snapshot": context, "checkpoints": checkpoints})
        tasks = set(context["states"])
        if not (set(plan.uncertain_tasks) | set(plan.observations_required)) <= tasks:
            raise ModelIssue("invalid_task_reference")
        return plan

    def replan(self, context: dict, task_id: str) -> ReplanProposal:
        proposal = self.model.ask("planner", "replan", ReplanProposal, context, task_id=task_id)
        if not set(proposal.affected_task_ids) <= set(context["eligible_tasks"]):
            raise ModelIssue("invalid_task_reference")
        if not set(proposal.reusable_artifact_ids) <= set(context["eligible_artifacts"]):
            raise ModelIssue("invalid_artifact_reference")
        return proposal


class VerifierAgent:
    @staticmethod
    def review_initial_plan(model: ModelSession, context: dict) -> InitialReview:
        return model.ask("verifier", "initial_review", InitialReview, context)

    @staticmethod
    def rules(request: AgentWorkflow, task: TaskResult) -> Verification:
        result = task.execution
        if task.state != TaskState.SUCCESS or result is None or not result.success:
            return Verification(task_id=task.task_id, execution_status=task.state, rule_status="EXECUTION_FAILED",
                                rule_issues=[task.failure_reason or "output_unavailable"], evidence_refs=[])
        contract = request.contracts.get(task.task_id)
        issues, checks, unknown = check_contract(contract, result) if contract is not None else ([], [], False)
        affected = []
        for downstream in request.workflow.tasks:
            bindings = {name: binding for name, binding in downstream.bindings.items() if binding.source_task == task.task_id}
            if bindings:
                try:
                    resolve_parameters(downstream.model_copy(update={"bindings": bindings, "external_bindings": {}}),
                                       {task.task_id: result})
                except BindingError as exc:
                    issues.append(exc.reason)
                    affected.append(downstream.task_id)
        return Verification(task_id=task.task_id, execution_status=task.state, evidence_refs=[],
                            rule_status="CONTRACT_VIOLATION" if issues else "UNKNOWN" if unknown else "VALID",
                            rule_issues=list(dict.fromkeys(issues)), affected_task_ids=affected,
                            value_checks=checks, goal_status=goal_from_checks(checks, prerequisites_met=not issues and not unknown))

    def review(self, model: ModelSession, verification: Verification, context: dict) -> None:
        response = model.ask("verifier", "verify", SemanticReview, {
            **context, "verification": verification.model_dump(mode="json"),
        }, task_id=verification.task_id)
        verification.semantic_status = response.status
