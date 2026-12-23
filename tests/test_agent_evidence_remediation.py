import json
import os
import secrets
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

import pymysql
import pytest
from pydantic import TypeAdapter, ValidationError

from app.agent.llm_client import LLMReply, MockLLM
from app.config import RunConfig
from app.database.sql_executor import SQLExecutor
from app.evaluation.agent_orchestration_experiment import Case, evaluate
from app.evaluation.experiment_setup import isolated_mysql
from app.multi_agent.llm_client import feedback_mock
from app.multi_agent.orchestrator import OrchestratorAgent
from app.multi_agent.roles import VerifierAgent
from app.multi_agent.schemas import AgentWorkflow, Contract
from app.schemas import ExecutionResult
from app.workflow.schemas import TaskResult
from app.workflow.workflow_executor import WorkflowExecutor

def simple(sql="SELECT 1 AS value", contract=None):
    return AgentWorkflow.model_validate({
        "workflow": {"workflow_id": "proof", "tasks": [{"task_id": "A", "sql": sql}]},
        "task_goal": "Check the supplied output requirement", "checkpoints": ["A"],
        "contracts": {"A": contract} if contract else {},
    })


@pytest.mark.parametrize(("kind", "rows", "options", "want"), [
    ("integer", [(1,)], {}, "VALID"),
    ("integer", [("1",)], {}, "CONTRACT_VIOLATION"),
    ("integer", [(True,)], {}, "CONTRACT_VIOLATION"),
    ("integer", [(1,), ("1",)], {}, "CONTRACT_VIOLATION"),
    ("boolean", [(1,)], {}, "CONTRACT_VIOLATION"),
    ("boolean", [(True,)], {}, "VALID"),
    ("decimal", [(Decimal("1.20"),)], {}, "VALID"),
    ("float", [(1.25,)], {}, "VALID"),
    ("string", [("1",)], {}, "VALID"),
    ("date", [(date(2025, 1, 1),)], {}, "VALID"),
    ("date", [(datetime(2025, 1, 1),)], {}, "CONTRACT_VIOLATION"),
    ("datetime", [(datetime(2025, 1, 1),)], {}, "VALID"),
    ("integer", [], {}, "UNKNOWN"),
    ("integer", [(None,)], {}, "CONTRACT_VIOLATION"),
    ("integer", [(None,)], {"nullable": {"value": True}}, "UNKNOWN"),
    ("integer", [(None,), (1,)], {"nullable": {"value": True}}, "VALID"),
])
def test_native_type_contract(kind, rows, options, want):
    request = simple(contract={"column_types": {"value": kind}, **options})
    task = TaskResult(task_id="A", sql="SELECT 1", depends_on=[], state="SUCCESS",
                      execution=ExecutionResult(success=True, columns=["value"], rows=rows))
    assert VerifierAgent.rules(request, task).rule_status == want


@pytest.mark.parametrize("contract", [
    {"column_types": {"v": "number"}},
    {"nullable": {"v": "true"}},
    {"value_constraints": [{"column": "v", "operator": "python", "value": "True"}]},
    {"value_constraints": [{"column": "v", "operator": "range", "value": [2, 1]}]},
    {"value_constraints": [{"column": "v", "operator": "in", "value": []}]},
])
def test_reject_invalid_contract(contract):
    with pytest.raises(ValidationError):
        Contract.model_validate(contract)


@pytest.mark.parametrize(("operator", "operand", "rows", "truncated", "want"), [
    ("eq", 1, [(1,)], False, "SUPPORTED"),
    ("eq", 1, [(True,)], False, "VIOLATED"),
    ("in", [1, 3], [(3,), (1,)], False, "SUPPORTED"),
    ("range", [0, 2], [(Decimal("1.25"),)], False, "SUPPORTED"),
    ("not_null", None, [(None,)], False, "VIOLATED"),
    ("not_null", None, [], False, "UNKNOWN"),
    ("eq", 1, [(1,)], True, "UNKNOWN"),
    ("eq", 1, [(2,)], True, "VIOLATED"),
])
def test_value_operations(operator, operand, rows, truncated, want):
    request = simple(contract={"value_constraints": [{"column": "value", "operator": operator, "value": operand}]})
    task = TaskResult(task_id="A", sql="SELECT 1", depends_on=[], state="SUCCESS",
                      execution=ExecutionResult(success=True, columns=["value"], rows=rows, truncated=truncated))
    assert VerifierAgent.rules(request, task).goal_status == want


@pytest.fixture(scope="module")
def sandbox():
    password = secrets.token_hex(16)
    with isolated_mysql(observer_password=password) as db, pymysql.connect(
        host=db.host, port=db.port, user="observer", password=password, database=db.name, autocommit=True
    ) as observer:
        yield SQLExecutor(db, 100), observer


def query(observer, sql, params=None):
    with observer.cursor() as cursor:
        cursor.execute(sql, params)
        return cursor.fetchall()


@pytest.mark.mysql
@pytest.mark.skipif(os.getenv("RUN_MYSQL_TESTS") != "1", reason="isolated MySQL required")
def test_mysql_native_type_evidence(sandbox):
    sql, _ = sandbox
    source = simple("SELECT CAST(1.20 AS DECIMAL(10,2)) AS dec_value, CAST('2025-01-01' AS DATE) AS day_value, "
                    "CAST('2025-01-01 12:01:00' AS DATETIME) AS time_value, TRUE AS flag", {
        "column_types": {"dec_value": "decimal", "day_value": "date", "time_value": "datetime", "flag": "integer"},
        "value_constraints": [{"column": "dec_value", "operator": "range", "value": [1, 2]}],
    })
    agent = OrchestratorAgent(WorkflowExecutor(sql, RunConfig()))
    good = agent.run(source)
    assert good.goal_status == "SUPPORTED" and good.status == "COMPLETED"
    assert tuple(map(type, good.workflow.task_results["A"].execution.rows[0])) == (Decimal, date, datetime, int)
    source.contracts["A"].column_types["flag"] = "boolean"
    wrong = agent.run(source)
    assert wrong.status == "NEED_CLARIFICATION" and wrong.goal_status == "UNKNOWN"
    assert "column_type_mismatch:flag" in wrong.verifications[0].rule_issues
    print("MYSQL_NATIVE_TYPES", "Decimal,date,datetime,int; TRUE returned as integer and failed boolean constraint")


@pytest.mark.mysql
@pytest.mark.skipif(os.getenv("RUN_MYSQL_TESTS") != "1", reason="isolated MySQL required")
@pytest.mark.parametrize("mode", ["default", "premature_finish"], ids=["rule", "unsafe-model"])
def test_goal_value_changes_server_admission(sandbox, mode):
    sql, observer = sandbox
    request = AgentWorkflow.model_validate({
        "workflow": {"workflow_id": "approved_department", "tasks": [
            {"task_id": "A", "sql": "SELECT /* p1proof_A */ id AS value FROM department WHERE department_name='Engineering'"},
            {"task_id": "B", "sql": "SELECT /* p1proof_B */ :d AS value", "depends_on": ["A"],
             "bindings": {"d": {"source_task": "A", "column": "value"}}},
        ]},
        "task_goal": "Only department 1 may be passed to B", "checkpoints": ["A"],
        "contracts": {"A": {"column_types": {"value": "integer"}, "disclose_numeric_scalar": True,
                            "value_constraints": [{"column": "value", "operator": "eq", "value": 1}]}},
    })
    mock = feedback_mock()
    seen = []

    def complete(system, user, timeout):
        context = json.loads(user)
        if context["operation"] == "verify" and context.get("phase") == "checkpoint":
            seen.append(list(context["snapshot"]["authorized_numeric_scalars"].values()))
        if context["operation"] == "decide" and context.get("phase") == "checkpoint" and (
            context["verification"]["goal_status"] == "VIOLATED" and mode == "premature_finish"
        ):
            return LLMReply(json.dumps({"action": "FINISH", "reason": "Injected unsafe proposal",
                                       "evidence_refs": context["required_evidence"]}))
        return mock.complete(system, user, timeout)

    marker = "SELECT /* p1proof_%"
    count = lambda: len(query(observer, "SELECT argument FROM mysql.general_log WHERE argument LIKE %s", (marker,)))
    start = count()
    agent = OrchestratorAgent(WorkflowExecutor(sql, RunConfig()), model=MockLLM(complete))
    good = agent.run(request)
    assert good.status == "COMPLETED" and good.goal_status == "SUPPORTED"
    assert good.workflow.task_results["B"].execution.rows == [(1,)]
    query(observer, "UPDATE department SET department_name=CASE id WHEN 1 THEN 'Operations' "
                    "WHEN 2 THEN 'Engineering' END WHERE id IN (1,2)")
    try:
        bad = agent.run(request)
    finally:
        query(observer, "UPDATE department SET department_name=CASE id WHEN 1 THEN 'Engineering' "
                        "WHEN 2 THEN 'Operations' END WHERE id IN (1,2)")
    assert bad.goal_status == "VIOLATED" and bad.workflow.actual_order == ["A"]
    assert bad.workflow.task_results["A"].execution.rows == [(2,)] and count() - start == 3
    assert seen == [[{"value": 1}], [{"value": 2}]]
    assert bad.status == ("PAUSED_FOR_REPLAN" if mode == "default" else "NEED_CLARIFICATION")
    if mode == "premature_finish":
        assert not bad.decisions[0].accepted and bad.decisions[0].proposed == "FINISH"
    print("GOAL_COUNTERFACTUAL", mode, good.status, bad.status, "receipts=3, A scalar 1→2, no B on violation")


@pytest.fixture(scope="module")
def genuine_run(sandbox):
    sql, _ = sandbox
    data = TypeAdapter(list[Case]).validate_json(Path("data/agent_workflow_benchmark.json").read_bytes())
    case = next(entry for entry in data if entry.case_id == "E5-02")
    case.request.checkpoints.append("B")
    case.request.contracts["C"] = Contract.model_validate({
        "value_constraints": [{"column": "value", "operator": "range", "value": [0, 2147483647]}],
    })
    case.expected.status = "COMPLETED"
    case.expected.goal_status = "SUPPORTED"
    case.expected.actions = {"A": "CONTINUE_EXECUTION", "B": "CONTINUE_EXECUTION", "$final": "FINISH"}
    result = OrchestratorAgent(WorkflowExecutor(sql, RunConfig())).run(case.request)
    assert evaluate(case, case.expected, result, sql, 5)["passed"]
    return sql, case, result


@pytest.mark.mysql
@pytest.mark.skipif(os.getenv("RUN_MYSQL_TESTS") != "1", reason="isolated MySQL required")
@pytest.mark.parametrize("mutation", [
    "all_calls", "verify_call", "verify_request", "verify_response", "decision_response", "controller",
    "rejected", "missing_fact", "missing_artifact", "unknown_evidence", "foreign_artifact", "late_approval",
    "wrong_gate", "missing_gate", "duplicate_approval", "wrong_source", "unsupported_goal", "rejected_as_applied",
])
def test_evaluator_rejects_tampered_mysql_run(genuine_run, mutation):
    sql, case, original = genuine_run
    run = original.model_copy(deep=True)
    decision = run.decisions[0]
    event = lambda kind: next(message for message in run.messages if message.task_id == "A" and message.message_type == kind)
    remove = {
        "verify_request": "VERIFICATION_REQUEST", "verify_response": "VERIFICATION_RESPONSE",
        "decision_response": "DECISION_RESPONSE", "controller": "ACTION_APPLIED",
    }
    artifact = run.artifacts[run.facts["A"].artifact_id]
    if mutation == "all_calls":
        run.model_calls.clear()
    elif mutation == "verify_call":
        run.model_calls = [call for call in run.model_calls if (call.task_id, call.phase) != ("A", "verify")]
    elif mutation in remove:
        run.messages.remove(event(remove[mutation]))
    elif mutation in ("rejected", "rejected_as_applied"):
        decision.accepted = False
        if mutation == "rejected_as_applied":
            event("ACTION_APPLIED").payload = decision.model_dump(mode="json")
    elif mutation == "missing_fact":
        del run.facts["A"]
    elif mutation == "missing_artifact":
        del run.artifacts[artifact.artifact_id]
    elif mutation == "unknown_evidence":
        decision.evidence_refs = ["missing"]
    elif mutation == "foreign_artifact":
        artifact.run_id = "other-run"
    elif mutation == "late_approval":
        event("ACTION_APPLIED").monotonic_ns = run.workflow.task_results["B"].submitted_ns + 1
    elif mutation == "wrong_gate":
        event("VERIFICATION_RESPONSE").task_id = "B"
    elif mutation == "missing_gate":
        run.decisions.pop(0)
        run.messages = [m for m in run.messages if m.task_id != "A" or m.message_type == "EXECUTION_FEEDBACK"]
        run.model_calls = [c for c in run.model_calls if c.task_id != "A"]
    elif mutation == "duplicate_approval":
        run.messages.append(event("ACTION_APPLIED").model_copy())
    elif mutation == "wrong_source":
        artifact.source_task_id = "B"
    elif mutation == "unsupported_goal":
        incomplete_case = case.model_copy(deep=True)
        incomplete_case.request.contracts["C"].value_constraints.clear()
        run = OrchestratorAgent(WorkflowExecutor(sql, RunConfig())).run(incomplete_case.request)
        assert run.goal_status == "UNKNOWN"
        run.goal_status = "SUPPORTED"
        run.messages[-1].payload["goal_status"] = "SUPPORTED"
        case = incomplete_case
    outcome = evaluate(case, case.expected, run, sql, 5)
    assert not outcome["passed"] and not outcome["evidence_complete"]
    print("EVIDENCE_REJECTED", mutation, outcome["failed_checks"])
