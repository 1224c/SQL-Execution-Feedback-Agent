import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from app.agent.llm_client import LLMReply, MockLLM
from app.auto_dag.analyzer import SQLDependencyAnalyzer
from app.auto_dag.coordinator import AutoDAGCoordinator, initial_mock
from app.auto_dag.runtime import log_planning, make_coordinator, mermaid
from app.auto_dag.schemas import PlanningRequest, Proposal
from app.config import LLMConfig, Settings, DatabaseConfig, RunConfig
from app.evaluation.auto_dag_experiment import plan_quality, read_cases, verify_evidence
from app.multi_agent.schemas import Limits
from app.utils.logger import ExperimentLogger
from app.workflow.parameter_resolver import BindingError, resolve_parameters
from app.schemas import ExecutionResult


def demo():
    return PlanningRequest.model_validate_json(Path("data/auto_dag_demo.json").read_text(encoding="utf-8"))


def coordinator(client=None, **kwargs):
    return AutoDAGCoordinator("mock", "sql_agent_db", Limits(), client=client, **kwargs)


def test_sql_analysis_reuses_mysql_ast_and_distinct_placeholders():
    request = PlanningRequest.model_validate({"workflow_id":"test", "goal":"Read cached values", "external_inputs":{"p":1},
        "tasks":[{"task_id":"A", "description":"Analyse aliases", "sql":"SELECT :p + :p AS total, ':fake' AS label /* :other */",
                  "inputs":{"p":{"type":"integer"}}, "outputs":{"total":{"type":"integer"}}},
                 {"task_id":"B", "description":"Unknown wildcard output", "sql":"SELECT * FROM employee"}]})
    result = SQLDependencyAnalyzer().analyze(request, "sql_agent_db")
    a, b = result.shapes.values()
    assert not result.issues and a.placeholders == ["p", "p"] and a.aliases == ["total", "label"]
    assert ":fake" not in a.template and ":other" not in a.template
    assert b.tables == ["employee"] and not b.output_types and "unnamed_or_wildcard_projection" in b.unknown


@pytest.mark.parametrize("sql", ["DELETE FROM employee", "SELECT * FROM mysql.user", "SELECT (", "SELECT id FROM :p"])
def test_preflight_safety_precedes_any_model_or_sql(sql):
    request = demo()
    request.tasks[0].sql = sql
    run = coordinator(MockLLM(lambda *_: pytest.fail("unsafe input reached the model"))).plan(request)
    assert run.commit is None and run.session is None and run.findings[0].code == "unsafe_or_unverifiable_sql"


@pytest.mark.parametrize(("case", "status"), [("E6-08", "COMMITTED"), ("E6-10", "COMMITTED"),
                        ("E6-11", "NEED_CLARIFICATION"), ("E6-12", "UNPLANNABLE"),
                        ("E6-13", "UNPLANNABLE"), ("E6-14", "INVALID_PLAN"), ("E6-17", "COMMITTED")])
def test_generic_planner_distinguishes_candidate_evidence(case, status):
    request, expected = next((r, e) for r, e in read_cases() if e.case_id == case)
    result = coordinator().plan(request)
    assert result.status == status and plan_quality(result, expected, "mock")["plan_pass"]


@pytest.mark.parametrize("tamper", ["unknown_task", "unknown_output", "missing_binding", "duplicate_binding", "missing_edge",
    "self_edge", "duplicate_edge", "unknown_external", "wrong_type", "inject_value", "replace_sql", "drop_task", "add_task",
    "invalid_json", "extra_parameter", "cross_workflow"])
def test_plan_validation_and_schema_fail_closed(tamper):
    real = initial_mock()

    def malformed(system, user, timeout):
        data = json.loads(real.complete(system, user, timeout).content)
        edges, bindings = data["dependencies"], data["parameter_bindings"]
        target = next(b for b in bindings if b["target_task_id"] == "T7")
        external = next(b for b in bindings if b["target_task_id"] == "T2")
        if tamper == "unknown_task":
            target["source_task_id"] = "missing"
        elif tamper == "unknown_output":
            target["source_column"] = "missing"
        elif tamper == "missing_binding":
            bindings.remove(target)
        elif tamper == "duplicate_binding":
            bindings.append(target)
        elif tamper == "missing_edge":
            edges.pop()
        elif tamper == "self_edge":
            edges[0]["target_task_id"] = edges[0]["source_task_id"]
        elif tamper == "duplicate_edge":
            edges.append(edges[0])
        elif tamper == "unknown_external":
            external["source_key"] = "foreign_key"
        elif tamper == "wrong_type":
            target.update(source_task_id="T9", source_column="avg_salary")
        elif tamper == "inject_value":
            external["value"] = 3
        elif tamper == "replace_sql":
            data["sql"] = "SELECT 4"
        elif tamper == "drop_task":
            data["drop_tasks"] = ["T2"]
        elif tamper == "add_task":
            data["tasks"] = [{"task_id": "intruder"}]
        elif tamper == "invalid_json":
            return LLMReply("not JSON")
        elif tamper == "extra_parameter":
            target["parameter_name"] = "missing"
        else:
            target["workflow_id"] = "other"
        return LLMReply(json.dumps(data))

    service = coordinator(MockLLM(malformed))
    result = service.plan(demo())
    assert not result.commit and result.findings
    assert service.execute(result, None) == (None, "plan_not_committed")


def test_snapshot_and_external_values_are_isolated_and_not_sent_to_model(tmp_path):
    source = demo()
    source.external_inputs["target_department"] = "secret-external-input"
    seen = []

    def mock(system, user, timeout):
        seen.append(user)
        return initial_mock().complete(system, user, timeout)

    result = coordinator(MockLLM(mock)).plan(source)
    assert result.commit and "secret-external-input" not in seen[0]
    snapshot = result.commit.workflow()
    snapshot.workflow.tasks[0].sql = "SELECT 404"
    snapshot.workflow.external_inputs.clear()
    assert result.commit.workflow().workflow.tasks[0].sql == source.tasks[0].sql
    assert result.commit.workflow().workflow.external_inputs == source.external_inputs
    source.tasks[0].sql = "SELECT 123"
    assert result.commit.workflow().workflow.tasks[0].sql != source.tasks[0].sql
    log_planning(ExperimentLogger(tmp_path), demo(), result, {})
    assert all("secret-external-input" not in f.read_text(encoding="utf-8") for f in tmp_path.iterdir())


def test_task_order_does_not_choose_sources_and_mermaid_uses_commit():
    source = demo()
    a = coordinator().plan(source).commit.record
    source.tasks.reverse()
    b = coordinator().plan(source).commit.record
    assert a.edges == b.edges and a.bindings == b.bindings and a.input_sha256 != b.input_sha256
    assert 'N0["T2"]' in mermaid(a) and "N0 -->|DATA| N1" in mermaid(a)


def test_runtime_type_check_before_parameter_binding():
    compiled = coordinator().plan(demo()).commit.workflow().workflow
    task = next(t for t in compiled.tasks if t.task_id == "T7")
    with pytest.raises(BindingError, match="binding_type_mismatch"):
        resolve_parameters(task, {"T2": ExecutionResult(success=True, columns=["department_id"], rows=[("1",)])})


@pytest.mark.parametrize("calls", [0, 1])
def test_budget_exhaustion_prevents_plan_commit(calls):
    result = coordinator(review_plan=True, planning_calls=calls).plan(demo())
    assert result.commit is None and result.findings[0].code.endswith("budget_exhausted")
    assert (len(result.session.calls) if result.session else 0) == calls


def test_budget_is_shared_with_runtime_and_real_entry_does_not_fall_back():
    result_service = AutoDAGCoordinator("real", "sql_agent_db", Limits(max_calls=1), client=initial_mock())
    result = result_service.plan(demo())
    assert result.commit.record.source == "real" and len(result.session.calls) == 1
    assert result_service.execute(result, None) == (None, "execution_model_budget_exhausted")
    with pytest.raises(ValueError, match="LLM_API_KEY"):
        make_coordinator(Settings(db=DatabaseConfig(), llm=LLMConfig(), run=RunConfig()), "real", Limits())


def test_runtime_bad_initial_review_prevents_admission():
    def mock(system, user, timeout):
        if json.loads(user)["operation"] == "initial_review":
            return LLMReply('{"status":"REJECTED","reason":"business evidence is inadequate"}')
        return initial_mock().complete(system, user, timeout)
    result = coordinator(MockLLM(mock), review_plan=True).plan(demo())
    assert result.commit is None and result.review.status == "REJECTED"


def test_fixed_dag_or_expected_fields_are_rejected_at_auto_input_boundary():
    request = demo().model_dump()
    request["tasks"][0]["depends_on"] = ["T2"]
    with pytest.raises(ValidationError):
        PlanningRequest.model_validate(request)
    with pytest.raises(ValidationError):
        Proposal.model_validate({"status":"PROPOSED", "reason":"example", "expected_result": [1]})


@pytest.mark.parametrize("missing", ["rule_analysis.json", "planner_proposal.json", "plan_validation.json",
                                    "committed_plan.json", "model_calls.jsonl", "agent_messages.jsonl"])
def test_evidence_audit_rejects_deleted_planning_records(tmp_path, missing):
    request = demo()
    result = coordinator().plan(request)
    log_planning(ExperimentLogger(tmp_path), request, result, {})
    assert verify_evidence(request, result, None, tmp_path) == []
    (tmp_path / missing).unlink()
    assert verify_evidence(request, result, None, tmp_path)
