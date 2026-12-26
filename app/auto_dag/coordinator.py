from dataclasses import dataclass, field
import json
from time import monotonic

from app.agent.llm_client import LLMClient, LLMReply, MockLLM
from app.auto_dag.analyzer import Analysis, SQLDependencyAnalyzer
from app.auto_dag.schemas import Edge, Finding, InitialReview, PlanningMode, PlanningRequest, Proposal, Source
from app.auto_dag.validation import DAGBuilder, PlanCommit, PlanValidator, reachable
from app.multi_agent.llm_client import ModelIssue, ModelSession
from app.multi_agent.orchestrator import OrchestratorAgent
from app.multi_agent.roles import PlannerAgent, VerifierAgent
from app.multi_agent.schemas import AgentRun, AgentWorkflow, Limits
from app.multi_agent.shared_state import SharedWorkflowState
from app.workflow.schemas import Workflow
from app.workflow.workflow_executor import WorkflowExecutor


def propose_from_candidates(parameters: list[dict], required_order: list[dict], *, exact_only: bool) -> Proposal:
    bindings, issues = [], []
    missing = False
    for item in parameters:
        choices = item["candidates"]
        eligible = [candidate for candidate in choices if "same_identifier" in candidate["basis"]] if exact_only else (
            [candidate for candidate in choices if candidate["strength"] > 0 and candidate["strength"] == choices[0]["strength"]]
            if choices else [])
        if len(eligible) != 1:
            issues.append((item["task_id"], item["parameter"]))
            missing |= not choices
            continue
        bindings.append(Source.model_validate(eligible[0]["source"]))
    if issues:
        return Proposal(status="UNPLANNABLE" if missing else "NEED_CLARIFICATION", unresolved_issues=tuple(issues),
                        reason="No unique well-supported source for each parameter")
    edges = {(source.source_task_id, source.target_task_id): Edge(source_task_id=source.source_task_id,
             target_task_id=source.target_task_id, dependency_type="DATA", reason="Bind the selected upstream output")
             for source in bindings if source.source_type == "TASK_OUTPUT"}
    for edge in required_order:
        pair = edge["source_task_id"], edge["target_task_id"]
        if pair[1] not in reachable(edges, pair[0]):
            edges[pair] = Edge(source_task_id=pair[0], target_task_id=pair[1], dependency_type="BUSINESS",
                               reason="Preserve externally required business order")
    return Proposal(status="PROPOSED", dependencies=tuple(edges[key] for key in sorted(edges)),
                    parameter_bindings=tuple(bindings), reason="Constructed from candidate evidence")


def initial_mock() -> MockLLM:
    def answer(system: str, user: str, timeout: float) -> LLMReply:
        data = json.loads(user)
        if data["operation"] == "initial_review":
            return LLMReply(InitialReview(status="APPROVED", reason="Test-double review").model_dump_json())
        return LLMReply(propose_from_candidates(data["analysis"]["parameters"], data["required_order"],
                                               exact_only=False).model_dump_json())
    return MockLLM(answer)


@dataclass
class PlanningResult:
    status: str
    state: SharedWorkflowState
    analysis: Analysis
    proposal: Proposal | None = None
    findings: list[Finding] = field(default_factory=list)
    review: InitialReview | None = None
    commit: PlanCommit | None = None
    session: ModelSession | None = None
    timings_ms: dict[str, float] = field(default_factory=dict)


class AutoDAGCoordinator:
    def __init__(self, mode: PlanningMode, database: str, limits: Limits, *, client: LLMClient | None = None,
                 review_plan: bool = False, planning_calls: int = 2):
        if mode == "real" and client is None:
            raise ValueError("Real planning requires an available configured LLM client")
        if planning_calls < 0:
            raise ValueError("Planning call allowance cannot be negative")
        self.mode, self.database, self.limits, self.client = mode, database, limits, client
        self.review_plan, self.planning_calls = review_plan, planning_calls

    def plan(self, request: PlanningRequest) -> PlanningResult:
        request = request.model_copy(deep=True)
        start = monotonic()
        state = SharedWorkflowState(AgentWorkflow(workflow=Workflow(workflow_id=request.workflow_id, tasks=[]), task_goal=request.goal))
        analysis = SQLDependencyAnalyzer().analyze(request, self.database)
        result = PlanningResult(status="UNPLANNABLE", state=state, analysis=analysis,
                                timings_ms={"analysis": (monotonic() - start) * 1000})
        state.emit("RULE_ANALYSIS", "analyzer", "controller", payload={"tasks": len(request.tasks), "metadata_accesses": 0})
        if analysis.issues:
            result.findings = analysis.issues
            return result
        summary = analysis.summary()
        hard_order = [order.model_dump() for order in request.required_order]
        context = {"snapshot": {"version": state.fact_version, "workflow_id": request.workflow_id, "goal": request.goal},
                   "tasks": [{**task.model_dump(exclude={"sql", "contract"}),
                              "sql_template": analysis.shapes[task.task_id].template,
                              "result_contract": task.contract.model_dump(exclude={"value_constraints"})}
                             for task in sorted(request.tasks, key=lambda item: item.task_id)],
                   "analysis": {**summary, "parameters": sorted(summary["parameters"], key=lambda row: (row["task_id"], row["parameter"]))},
                   "schema_metadata": request.schema_metadata, "required_order": hard_order}
        model_started = monotonic()
        try:
            if self.mode == "rule":
                result.proposal = propose_from_candidates(summary["parameters"], hard_order, exact_only=True)
            else:
                if not self.planning_calls:
                    raise ModelIssue("planning_call_budget_exhausted")
                allowances = self.limits.model_copy(update={"max_calls": min(self.limits.max_calls, self.planning_calls)})
                result.session = ModelSession(self.client or initial_mock(), allowances, state)
                result.session.begin_round()
                result.proposal = PlannerAgent(result.session).generate_initial_plan(context)
        except ModelIssue as exc:
            result.findings = [Finding(code=str(exc))]
            return result
        finally:
            result.timings_ms["planning"] = (monotonic() - model_started) * 1000
        proposal = result.proposal
        if proposal.status != "PROPOSED":
            if not set(proposal.unresolved_issues) <= analysis.candidates.keys() or proposal.dependencies or proposal.parameter_bindings:
                result.status = "INVALID_PLAN"
                result.findings = [Finding(code="invalid_unresolved_proposal")]
            else:
                result.status = proposal.status
                result.findings = [Finding(code="unresolved_source", task_id=task, parameter=name)
                                   for task, name in proposal.unresolved_issues] or [Finding(code="planner_declined")]
            return result
        started = monotonic()
        validator = PlanValidator()
        result.findings = validator.check(request, analysis, proposal)
        result.timings_ms["validation"] = (monotonic() - started) * 1000
        if result.findings:
            result.status = "INVALID_PLAN"
            state.emit("PLAN_VALIDATION", "validator", "controller", payload={"accepted": False})
            return result
        builder = DAGBuilder()
        started = monotonic()
        compiled = builder.build(request, analysis, proposal)
        result.timings_ms["build"] = (monotonic() - started) * 1000
        started = monotonic()
        order, result.findings = validator.topological_check(compiled)
        result.timings_ms["validation"] += (monotonic() - started) * 1000
        state.emit("PLAN_VALIDATION", "validator", "controller", payload={"accepted": not result.findings})
        if result.findings:
            result.status = "INVALID_PLAN"
            return result

        mandated = {(item.source_task_id, item.target_task_id) for item in request.required_order}
        speculative = any(edge.dependency_type == "BUSINESS" and (edge.source_task_id, edge.target_task_id) not in mandated
                          for edge in proposal.dependencies)
        if self.review_plan or speculative:
            result.status = "NEED_CLARIFICATION"
            if result.session is None:
                result.findings = [Finding(code="semantic_review_unavailable")]
                return result
            started = monotonic()
            try:
                result.session.begin_round()
                result.review = VerifierAgent.review_initial_plan(result.session, {**context, "proposal": proposal.model_dump(mode="json")})
            except ModelIssue as exc:
                result.findings = [Finding(code=str(exc))]
                return result
            finally:
                result.timings_ms["review"] = (monotonic() - started) * 1000
            if result.review.status != "APPROVED":
                result.findings = [Finding(code="semantic_review_declined")]
                return result
        result.commit = builder.commit(request, compiled, proposal, self.mode, order)
        result.status = "COMMITTED"
        state.emit("PLAN_COMMITTED", "controller", "executor", payload={"plan_id": result.commit.record.plan_id,
                   "plan_sha256": result.commit.record.plan_sha256, "version": 1})
        return result

    def execute(self, plan: PlanningResult, executor: WorkflowExecutor) -> tuple[AgentRun | None, str | None]:
        if plan.status != "COMMITTED" or plan.commit is None or plan.findings:
            return None, "plan_not_committed"
        if plan.commit.record.source != self.mode:
            return None, "planning_mode_mismatch"
        calls = len(plan.session.calls) if plan.session else 0
        rounds = plan.session.rounds if plan.session else 0
        # Rule-only refers to planning. The existing feedback controller still runs in Mock mode.
        available = self.limits.max_calls - calls
        remaining_rounds = self.limits.max_rounds - rounds
        if available <= 0 or remaining_rounds <= 0:
            return None, "execution_model_budget_exhausted"
        limits = self.limits.model_copy(update={"max_calls": available, "max_rounds": remaining_rounds})
        mode = "real" if self.mode == "real" else "mock"
        return OrchestratorAgent(executor, mode=mode, model=self.client if mode == "real" else None,
                                 limits=limits).run(plan.commit.workflow()), None
