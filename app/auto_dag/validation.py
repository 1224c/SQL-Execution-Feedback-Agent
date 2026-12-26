from dataclasses import dataclass
from hashlib import sha256
import json
from time import monotonic_ns
from uuid import uuid4

from pydantic import BaseModel, ConfigDict

from app.auto_dag.analyzer import Analysis
from app.auto_dag.schemas import Edge, Finding, PlanningMode, PlanningRequest, Proposal, Source
from app.multi_agent.schemas import AgentWorkflow
from app.workflow.dependency_graph import InvalidWorkflow, topological_order
from app.workflow.schemas import ParameterBinding, SQLTask, Workflow


def digest(value) -> str:
    return sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


class CommittedPlan(BaseModel):
    model_config = ConfigDict(frozen=True)
    plan_id: str
    plan_version: int = 1
    source: PlanningMode
    input_sha256: str
    plan_sha256: str
    proposal_sha256: str
    committed_ns: int
    nodes: tuple[tuple[str, str], ...]
    edges: tuple[tuple[str, str, str], ...]
    bindings: tuple[Source, ...]
    checkpoints: tuple[str, ...]
    topological_order: tuple[str, ...]


@dataclass(frozen=True)
class PlanCommit:
    record: CommittedPlan
    _workflow_json: str

    def workflow(self) -> AgentWorkflow:
        return AgentWorkflow.model_validate_json(self._workflow_json)


def reachable(edges, root):
    found, pending = {root}, [root]
    children = {}
    for parent, child in edges:
        children.setdefault(parent, []).append(child)
    while pending:
        for child in children.get(pending.pop(), ()):
            if child not in found:
                pending.append(child)
                found.add(child)
    return found


class DAGBuilder:
    """Compilation only consumes the caller's tasks and the validated relation records."""

    def build(self, request: PlanningRequest, analysis: Analysis, proposal: Proposal) -> AgentWorkflow:
        tasks, contracts = [], {}
        for task in request.tasks:
            key = task.task_id
            bindings = {name.parameter_name: ParameterBinding(source_task=name.source_task_id, column=name.source_column,
                        value_type=task.inputs[name.parameter_name].type) for name in proposal.parameter_bindings
                        if name.target_task_id == key and name.source_type == "TASK_OUTPUT"}
            external = {name.parameter_name: name.source_key for name in proposal.parameter_bindings
                        if name.target_task_id == key and name.source_type == "EXTERNAL_INPUT"}
            parents = sorted(edge.source_task_id for edge in proposal.dependencies if edge.target_task_id == key)
            tasks.append(SQLTask(task_id=key, description=task.description, sql=task.sql, depends_on=parents,
                                 bindings=bindings, external_bindings=external))
            types = {**analysis.shapes[key].output_types, **task.contract.column_types}
            contracts[key] = task.contract.model_copy(update={"column_types": types})
        producers = {edge.source_task_id for edge in proposal.dependencies if edge.dependency_type == "DATA"}
        checkpoints = [task.task_id for task in request.tasks if task.checkpoint or task.task_id in producers]
        return AgentWorkflow(workflow=Workflow(workflow_id=request.workflow_id, tasks=tasks, external_inputs=request.external_inputs),
                             task_goal=request.goal, contracts=contracts, checkpoints=checkpoints)

    def commit(self, request: PlanningRequest, workflow: AgentWorkflow, proposal: Proposal,
               source: PlanningMode, order: list[str]) -> PlanCommit:
        nodes = tuple(sorted((task.task_id, sha256(task.sql.encode()).hexdigest()) for task in request.tasks))
        edges = tuple(sorted((edge.source_task_id, edge.target_task_id, edge.dependency_type) for edge in proposal.dependencies))
        bindings = tuple(sorted(proposal.parameter_bindings, key=lambda item: (item.target_task_id, item.parameter_name)))
        payload = {"nodes": nodes, "edges": edges, "bindings": [item.model_dump() for item in bindings],
                   "checkpoints": sorted(workflow.checkpoints), "input_sha256": digest(request.model_dump(mode="json")),
                   "plan_version": 1}
        record = CommittedPlan(plan_id=str(uuid4()), source=source, nodes=nodes, edges=edges, bindings=bindings,
                               checkpoints=tuple(payload["checkpoints"]), topological_order=tuple(order),
                               input_sha256=payload["input_sha256"], plan_sha256=digest(payload),
                               proposal_sha256=digest(proposal.model_dump(mode="json")), committed_ns=monotonic_ns())
        return PlanCommit(record, workflow.model_dump_json())


class PlanValidator:
    def check(self, request: PlanningRequest, analysis: Analysis, proposal: Proposal) -> list[Finding]:
        issues = list(analysis.issues)
        ids = {task.task_id for task in request.tasks}
        if proposal.status != "PROPOSED" or proposal.unresolved_issues:
            issues.append(Finding(code="proposal_incomplete"))
        all_edges: dict[tuple[str, str], Edge] = {}
        for edge in proposal.dependencies:
            pair = edge.source_task_id, edge.target_task_id
            if not set(pair) <= ids or pair[0] == pair[1] or pair in all_edges:
                issues.append(Finding(code="invalid_dependency", task_id=pair[1] if pair[1] in ids else None))
                continue
            all_edges[pair] = edge
        claimed = set()
        used_data = set()
        for source in proposal.parameter_bindings:
            key = source.target_task_id, source.parameter_name
            options = analysis.candidates.get(key)
            if key in claimed or options is None or not any(item.source == source for item in options):
                issues.append(Finding(code="invalid_parameter_source", task_id=key[0] if key[0] in ids else None,
                                      parameter=key[1] if options is not None else None))
                continue
            claimed.add(key)
            if source.source_type == "TASK_OUTPUT":
                used_data.add((source.source_task_id, source.target_task_id))
        for task, parameter in sorted(analysis.candidates.keys() - claimed):
            issues.append(Finding(code="missing_parameter_binding", task_id=task, parameter=parameter))
        data = {pair for pair, edge in all_edges.items() if edge.dependency_type == "DATA"}
        if data != used_data:
            issues.append(Finding(code="data_edges_do_not_match_bindings"))
        for edge in request.required_order:
            if edge.target_task_id not in reachable(all_edges, edge.source_task_id):
                issues.append(Finding(code="required_order_missing", task_id=edge.target_task_id))
        for task in request.tasks:
            for name in task.contract.column_types.keys() & analysis.shapes[task.task_id].output_types.keys():
                if task.contract.column_types[name] != analysis.shapes[task.task_id].output_types[name]:
                    issues.append(Finding(code="output_contract_type_conflict", task_id=task.task_id, parameter=name))
        return issues

    @staticmethod
    def topological_check(workflow: AgentWorkflow) -> tuple[list[str], list[Finding]]:
        try:
            return topological_order(workflow.workflow), []
        except InvalidWorkflow as exc:
            return [], [Finding(code="dependency_cycle" if str(exc) == "dependency cycle" else "invalid_compiled_workflow")]
