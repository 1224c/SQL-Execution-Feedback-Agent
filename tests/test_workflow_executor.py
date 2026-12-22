import json

from app.config import RunConfig
from app.cli import main
from app.evaluation.workflow_experiment import dependency_compliance, evaluate_case, summarize, WorkflowCase
from app.schemas import ExecutionIO, ExecutionResult
from app.utils.logger import ExperimentLogger
from app.workflow.schemas import Workflow, WorkflowStatus
from app.workflow.workflow_executor import WorkflowExecutor


class StubExecutor:
    def __init__(self, results):
        self.results = results
        self.calls = []

    def execute(self, sql, timeout, *, params=None):
        self.calls.append((sql, params))
        return self.results[sql]


def workflow(tasks):
    return Workflow.model_validate({"workflow_id": "unit", "tasks": tasks})


RECEIVED = ExecutionIO(driver_entered=True, send_status="server_confirmed")


def success(value=1):
    return ExecutionResult(success=True, columns=["value"], rows=[(value,)], io=RECEIVED)


def test_cli_audits_invalid_input_without_recording_raw_payload(tmp_path, monkeypatch):
    monkeypatch.setenv("LOG_DIR", str(tmp_path))
    input_path = tmp_path / "workflow.json"
    input_path.write_text('{"workflow_id":"x","tasks":[{"task_id":"unsafe-payload"}]}', encoding="utf-8")
    assert main(["workflow-run", "--file", str(input_path)]) == 2
    raw = (tmp_path / "workflow_error_events.jsonl").read_text(encoding="utf-8")
    event = json.loads(raw)
    assert event["event"] == "workflow_input_error" and event["error_type"] == "ValidationError"
    assert len(event["input_sha256"]) == 64 and "unsafe-payload" not in raw


def test_shared_trace_retains_types_and_omits_sensitive_values(tmp_path):
    secret = "unknown-sensitive-text"
    flow = workflow([{"task_id": "A", "sql": "SELECT 'unknown-sensitive-text'"},
                     {"task_id": "B", "sql": "SELECT :x", "depends_on": ["A"],
                      "bindings": {"x": {"source_task": "A", "column": "value"}}}])
    backend = StubExecutor({flow.tasks[0].sql: success(secret), "SELECT :x": ExecutionResult(
        success=False, source="mysql", error_code=1064, error_message=secret, io=RECEIVED,
    )})
    result = WorkflowExecutor(backend, RunConfig()).run(flow)
    ExperimentLogger(tmp_path).log_workflow(result, {})
    raw = (tmp_path / "workflow_traces.jsonl").read_text(encoding="utf-8")
    assert secret not in raw
    tasks = json.loads(raw)["task_results"]
    assert tasks["B"]["parameter_types"] == {"x": "str"} and tasks["B"]["feedback"]["error_code"] == 1064


def test_fanout_with_bound_values_and_per_run_state():
    graph = workflow([
        {"task_id": "B", "sql": "SELECT :x", "depends_on": ["A"], "bindings": {
            "x": {"source_task": "A", "column": "value"},
        }},
        {"task_id": "A", "sql": "SELECT 7"},
        {"task_id": "C", "sql": "SELECT 3", "depends_on": ["A"]},
    ])
    backend = StubExecutor({"SELECT 7": success(7), "SELECT :x": success(7), "SELECT 3": success(3)})
    executor = WorkflowExecutor(backend, RunConfig())
    first = executor.run(graph)
    assert first.final_status == WorkflowStatus.SUCCESS
    assert first.actual_order == first.planned_order == ["A", "B", "C"]
    assert backend.calls == [("SELECT 7", None), ("SELECT :x", {"x": 7}), ("SELECT 3", None)]
    assert dependency_compliance(graph, first)
    backend.results["SELECT 7"] = success(9)
    second = executor.run(graph)
    assert first.run_id != second.run_id
    assert first.task_results["B"].params == {"x": 7}
    assert second.task_results["B"].params == {"x": 9}
    assert len(backend.calls) == 6


def test_middle_failure_blocks_only_descendants():
    graph = workflow([
        {"task_id": "A", "sql": "SELECT 1"},
        {"task_id": "B", "sql": "SELECT broken", "depends_on": ["A"]},
        {"task_id": "C", "sql": "SELECT 2", "depends_on": ["A"]},
        {"task_id": "D", "sql": "SELECT 3", "depends_on": ["B"]},
        {"task_id": "E", "sql": "SELECT 4", "depends_on": ["C", "D"]},
    ])
    backend = StubExecutor({
        "SELECT 1": success(), "SELECT 2": success(),
        "SELECT broken": ExecutionResult(success=False, source="mysql", error_code=1054,
                                         error_message="Unknown column", io=RECEIVED),
    })
    outcome = WorkflowExecutor(backend, RunConfig()).run(graph)
    assert outcome.final_status == WorkflowStatus.PARTIAL_FAILURE
    assert outcome.actual_order == ["A", "B", "C"] and outcome.submitted_sql_count == 3
    assert outcome.task_results["B"].feedback.error_type == "UNKNOWN_COLUMN"
    assert outcome.task_results["D"].blocked_by == ["B"]
    assert outcome.task_results["E"].blocked_by == ["D"]
    assert all(not outcome.task_results[key].submitted for key in ("D", "E"))


def test_empty_results_are_successful_and_binding_failure_is_local(tmp_path):
    graph = workflow([
        {"task_id": "A", "sql": "SELECT 1"},
        {"task_id": "B", "sql": "SELECT :x", "depends_on": ["A"], "bindings": {
            "x": {"source_task": "A", "column": "value"},
        }},
        {"task_id": "C", "sql": "SELECT 2", "depends_on": ["B"]},
    ])
    backend = StubExecutor({"SELECT 1": ExecutionResult(success=True, columns=["value"], rows=[])})
    outcome = WorkflowExecutor(backend, RunConfig()).run(graph)
    assert outcome.task_results["A"].feedback.row_count == 0
    assert outcome.task_results["B"].failure_reason == "binding_empty_result"
    assert outcome.task_results["B"].execution is outcome.task_results["B"].feedback is None
    assert outcome.task_results["C"].state == "BLOCKED"
    assert backend.calls == [("SELECT 1", None)]
    ExperimentLogger(tmp_path).log_workflow(outcome, {"case_id": "empty"})
    record = json.loads((tmp_path / "workflow_traces.jsonl").read_text(encoding="utf-8"))
    assert record["actual_order"] == ["A"] and record["context"]["case_id"] == "empty"
    assert record["task_results"]["A"]["execution"]["row_count"] == 0
    assert "rows" not in record["task_results"]["A"]["execution"]
    assert record["task_results"]["C"]["blocked_by"] == ["B"]
    assert record["state_transitions"][-1]["current"] == "BLOCKED"


def test_invalid_workflow_does_not_call_executor_or_inflate_rates():
    graph = workflow([
        {"task_id": "A", "sql": "SELECT 1", "depends_on": ["B"]},
        {"task_id": "B", "sql": "SELECT 1", "depends_on": ["A"]},
    ])
    backend = StubExecutor({})
    outcome = WorkflowExecutor(backend, RunConfig()).run(graph)
    assert outcome.final_status == WorkflowStatus.INVALID
    assert outcome.validation_error == "dependency cycle"
    assert outcome.actual_order == [] and backend.calls == []
    case = WorkflowCase.model_validate({
        "case_id": "cycle", "description": "cycle", "workflow": graph,
        "expected": {"status": "INVALID", "states": {}, "planned_order": [], "actual_order": [],
                     "submitted_sql_count": 0},
    })
    row, _ = evaluate_case(case, outcome, backend, 1)
    summary = summarize([row])
    assert summary["workflow_validation_accuracy"] == summary["case_pass_rate"] == 1
    for key in ("node_execution_success_rate", "workflow_success_rate", "parameter_binding_accuracy",
                "state_match_rate", "failure_propagation_accuracy", "result_correctness", "dependency_compliance_rate"):
        assert summary[key] is None
