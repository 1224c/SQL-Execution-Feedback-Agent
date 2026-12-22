from time import monotonic, monotonic_ns

from app.agent.llm_client import LLMClient
from app.multi_agent.llm_client import ModelIssue, ModelSession, feedback_mock
from app.multi_agent.roles import PlannerAgent, VerifierAgent
from app.multi_agent.schemas import (
    Action, AgentRun, AgentStatus, AgentWorkflow, DecisionRecord, Limits, Mode, ProposedAction, Verification,
)
from app.multi_agent.shared_state import SharedWorkflowState
from app.multi_agent.tools import ExecutorAgent, action_allowed
from app.workflow.dependency_graph import InvalidWorkflow
from app.workflow.schedulers.base import SchedulingError
from app.workflow.schemas import WorkflowStatus
from app.workflow.workflow_executor import WorkflowExecutor


class OrchestratorAgent:
    def __init__(self, executor: WorkflowExecutor, *, mode: Mode = "mock", model: LLMClient | None = None,
                 limits: Limits | None = None):
        if mode not in ("static", "mock", "real") or (mode == "real" and model is None):
            raise ValueError("Provide an explicit client for real mode")
        self.executor = executor
        self.mode = mode
        self.client = model if model is not None else feedback_mock() if mode == "mock" else None
        self.limits = limits or Limits()

    def run(self, request: AgentWorkflow) -> AgentRun:
        return _Coordination(self, request).run()


class _Coordination:
    def __init__(self, agent: OrchestratorAgent, request: AgentWorkflow):
        self.agent = agent
        self.state = SharedWorkflowState(request)
        self.model = ModelSession(agent.client, agent.limits, self.state) if agent.mode != "static" else None
        self.tool = ExecutorAgent(agent.executor, self.state, self.checkpoint if self.model is not None else None)
        self.decisions: list[DecisionRecord] = []
        self.plan = self.replan = self.workflow = None
        self.stop_reason = None
        self.goal_status = "UNKNOWN"

    def run(self) -> AgentRun:
        started = monotonic()
        try:
            self.tool.validate_workflow()
            if self.model is not None:
                self.model.begin_round()
                self.plan = PlannerAgent(self.model).plan(self.state.snapshot(), self.state.request.checkpoints)
                if self.plan.status == "NEED_CLARIFICATION":
                    self.stop(AgentStatus.NEED_CLARIFICATION, "planner_requested_clarification")
            if self.state.status == AgentStatus.RUNNING:
                self.workflow = self.tool.execute(self.tool.authorize("controller"))
                if self.state.status == AgentStatus.RUNNING:
                    self.finish()
                elif self.state.status == AgentStatus.FAILED and self.workflow.successful_tasks:
                    self.state.status = AgentStatus.PARTIAL_FAILURE
        except InvalidWorkflow:
            self.stop(AgentStatus.INVALID, "invalid_workflow")
        except ModelIssue as exc:
            self.stop(AgentStatus.NEED_CLARIFICATION, str(exc))
        except SchedulingError:
            self.stop(AgentStatus.FAILED, "scheduler_error")

        self.state.emit("FINAL_REPORT", "controller", "caller", payload={
            "status": self.state.status.value, "goal_status": self.goal_status, "stop_reason": self.stop_reason,
        })
        return AgentRun(
            run_id=self.state.run_id, workflow_id=self.state.request.workflow.workflow_id, mode=self.agent.mode,
            status=self.state.status, goal_status=self.goal_status, stop_reason=self.stop_reason,
            elapsed_ms=(monotonic() - started) * 1000, rounds=self.model.rounds if self.model else 0,
            workflow=self.workflow, node_states=self.state.states, facts=self.state.facts, artifacts=self.state.artifacts,
            verifications=self.state.verifications, decisions=self.decisions, messages=self.state.messages,
            model_calls=self.model.calls if self.model else [], plan=self.plan, replan=self.replan,
        )

    def checkpoint(self, review: Verification) -> bool:
        if self.state.status != AgentStatus.RUNNING:
            return False
        self.state.status = AgentStatus.WAITING_FOR_VERIFICATION
        self.advise(review, complete=False)
        return self.state.status == AgentStatus.RUNNING

    def finish(self) -> None:
        success = self.workflow.final_status == WorkflowStatus.SUCCESS
        if self.model is None:
            self.state.status = AgentStatus(self.workflow.final_status.value.replace("SUCCESS", "COMPLETED"))
            return
        violations = [issue for check in self.state.verifications for issue in check.rule_issues]
        evidence = [fact.evidence_id for fact in self.state.facts.values()]
        review = Verification(
            task_id=None, execution_status=None, evidence_refs=evidence, rule_issues=sorted(set(violations)),
            rule_status="EXECUTION_FAILED" if not success else "CONTRACT_VIOLATION" if violations else "VALID",
        )
        self.state.verifications.append(review)
        self.advise(review, complete=True)

    def advise(self, review: Verification, *, complete: bool) -> None:
        task_id = review.task_id
        eligible = self.state.pending_descendants(task_id) if task_id is not None else []
        reusable = [key for key, artifact in self.state.artifacts.items() if artifact.validity_status == "VALID"]
        context = {"snapshot": self.state.snapshot(), "phase": "finish" if complete else "checkpoint",
                   "evidence_ids": [fact.evidence_id for fact in self.state.facts.values()] + list(self.state.artifacts),
                   "required_evidence": review.evidence_refs, "eligible_tasks": eligible, "eligible_artifacts": reusable}
        if review.rule_status in ("CONTRACT_VIOLATION", "EXECUTION_FAILED"):
            self.goal_status = "NOT_MET"
        proposal = None
        fallback = Action.REPORT_FAILURE if review.rule_status == "EXECUTION_FAILED" else Action.REQUEST_CLARIFICATION
        try:
            self.model.begin_round()
            self.state.emit("VERIFICATION_DISPATCH", "controller", "verifier", task_id=task_id,
                            evidence=review.evidence_refs, payload={"applied": Action.REQUEST_VERIFICATION})
            VerifierAgent().review(self.model, review, context)
            proposal = self.model.ask("orchestrator", "decide", ProposedAction, {
                **context, "verification": review.model_dump(mode="json"),
            }, task_id=task_id)
            if not action_allowed(proposal, review, complete=complete, eligible=eligible):
                raise ModelIssue("action_not_allowed")
        except ModelIssue as exc:
            self.record(review, proposal, fallback, False, str(exc))
            self.apply_terminal(fallback, str(exc))
            return

        action = proposal.action
        self.record(review, proposal, action, True, "accepted")
        if action == Action.CONTINUE_EXECUTION:
            self.state.status = AgentStatus.RUNNING
        elif action == Action.FINISH:
            self.goal_status = "SUPPORTED"
            self.state.status = AgentStatus.COMPLETED
        elif action == Action.REQUEST_REPLAN:
            self.stop(AgentStatus.PAUSED_FOR_REPLAN, "replan_requested")
            try:
                self.model.begin_round()
                self.replan = PlannerAgent(self.model).replan(context, task_id)
            except ModelIssue as exc:
                self.stop(AgentStatus.PAUSED_FOR_REPLAN, str(exc))
                self.state.emit("REPLAN_REJECTED", "controller", "planner", task_id=task_id,
                                evidence=review.evidence_refs, payload={"outcome": str(exc)})
        else:
            self.apply_terminal(action, "execution_failed" if action == Action.REPORT_FAILURE else "clarification_requested")

    def record(self, review: Verification, proposal: ProposedAction | None, applied: Action,
               accepted: bool, reason: str) -> None:
        decision = DecisionRecord(
            task_id=review.task_id, proposed=proposal.action if proposal else None, accepted=accepted, applied=applied,
            reason=reason, monotonic_ns=monotonic_ns(), evidence_refs=proposal.evidence_refs if proposal else review.evidence_refs,
        )
        self.decisions.append(decision)
        self.state.emit("ACTION_APPLIED", "controller", "executor", task_id=review.task_id,
                        evidence=decision.evidence_refs, payload=decision.model_dump(mode="json"))

    def apply_terminal(self, action: Action, reason: str) -> None:
        if action == Action.REPORT_FAILURE:
            status = AgentStatus.PARTIAL_FAILURE if self.workflow and self.workflow.successful_tasks else AgentStatus.FAILED
            self.goal_status = "NOT_MET"
        else:
            status = AgentStatus.NEED_CLARIFICATION
        self.stop(status, reason)

    def stop(self, status: AgentStatus, reason: str) -> None:
        self.state.status = status
        self.stop_reason = reason
