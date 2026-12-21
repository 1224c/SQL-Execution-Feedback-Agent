import csv
import json
from datetime import date, timedelta
from decimal import Decimal

from app.agent.llm_client import LLMReply, MockLLM
from app.agent.orchestrator import Orchestrator
from app.agent.sql_repairer import SQLRepairer
from app.config import RunConfig
from app.evaluation.benchmark_runner import BenchmarkRunner, load_cases
from app.evaluation.result_comparator import ResultComparator
from app.schemas import BenchmarkCase, ExecutionResult, Strategy
from app.utils.logger import ExperimentLogger
from app.utils.serializer import json_text


def sample(rows, *, truncated=False):
    return ExecutionResult(success=True, rows=rows, columns=["value"], truncated=truncated)


def test_result_comparator_preserves_duplicates_and_explicit_order():
    a = (None, Decimal("2.00"), date(2025, 6, 1), timedelta(hours=-1))
    b = (Decimal("1.0"), None, date(2025, 6, 2), timedelta())
    left = ExecutionResult(success=True, rows=[a, a, b], columns=list("abcd"))
    right = ExecutionResult(success=True, rows=[b, a, a], columns=list("abcd"))
    compare = ResultComparator().compare
    assert compare(left, right, ordered=False).correct is True
    assert compare(left, right, ordered=True).correct is False
    assert compare(left, right.model_copy(update={"rows": [a, b, b]}), ordered=False).correct is False
    assert "2.00" in json_text(left)


def test_float_matching_does_not_depend_on_greedy_order():
    comparator = ResultComparator(relative_tolerance=0, absolute_tolerance=0.6)
    assert comparator.compare(sample([(1.0,), (0.2,)]), sample([(0.5,), (1.5,)]), ordered=False).correct
    assert not comparator.compare(sample([(1.0,), (0.2,)]), sample([(0.5,), (1.5,)]), ordered=True).correct
    assert not comparator.compare(sample([("1.0",)]), sample([(1.0,)]), ordered=False).correct


def test_reference_truncation_is_not_evaluable():
    assert ResultComparator().compare(sample([(1,)]), sample([(1,)], truncated=True), ordered=False).correct is None
    assert ResultComparator().compare(sample([(1,)], truncated=True), sample([(1,)]), ordered=False).correct is False


def test_benchmark_metrics_logs_and_reference_isolation(tmp_path):
    case = BenchmarkCase(
        case_id="test", task_description="查询值", initial_sql="SELECT missing FROM employee",
        reference_sql="SELECT 7 AS reference_should_stay_private", error_category="UNKNOWN_COLUMN",
    )
    mismatch = BenchmarkCase(
        case_id="mismatch", task_description="查询值", initial_sql="SELECT 8",
        reference_sql=case.reference_sql, error_category="SEMANTIC_MISMATCH",
    )
    prompts = []

    def model(system, user, timeout):
        prompts.append(system + user)
        return LLMReply(json.dumps({
            "action": "REPAIR", "repaired_sql": "SELECT 7",
            "reason": "fixed test-secret", "confidence": .9, "assumptions": [], "needs_clarification": False,
        }), 11)

    def execute(sql, timeout):
        assert "reference_should_stay_private" not in sql
        if sql == case.initial_sql:
            return ExecutionResult(success=False, error_code=1054)
        return sample([(8 if sql == "SELECT 8" else 7,)])

    def reference(sql, timeout):
        assert sql == case.reference_sql
        return sample([(7,)])

    agent = Orchestrator(
        execute, RunConfig(), read_schema=lambda timeout: "employee: value INT",
        repairer=SQLRepairer(MockLLM(model), 1),
    )
    runner = BenchmarkRunner(agent, reference, ExperimentLogger(tmp_path, ("test-secret",)), {})
    direct, repair = runner.run([case, mismatch], list(Strategy), 2)
    assert len(prompts) == 2
    assert all("reference_should_stay_private" not in prompt for prompt in prompts)
    assert direct["execution_success_rate"] == .5 and direct["result_correctness"] == 0
    assert direct["termination_rate"] == .5 and direct["repair_success_rate"] is None
    assert direct["average_llm_tokens"] == direct["average_retry_count"] == 0
    assert repair["execution_success_rate"] == 1 and repair["result_correctness"] == .5
    assert repair["repair_success_rate"] == 1 and repair["average_llm_tokens"] == 5.5
    assert repair["average_repair_count"] == .5
    trace_path = tmp_path / "execution_traces.jsonl"
    text = trace_path.read_text(encoding="utf-8")
    assert "test-secret" not in text
    assert "reference_should_stay_private" not in text
    traces = [json.loads(line) for line in text.splitlines()]
    assert len(traces) == 8 and len({trace["run_id"] for trace in traces}) == 8
    assert all("result" not in trace for trace in traces)
    with (tmp_path / "experiment_results.csv").open(encoding="utf-8") as stream:
        assert len(list(csv.DictReader(stream))) == 2


def test_unsafe_reference_never_reaches_executor(tmp_path):
    case = BenchmarkCase(
        case_id="bad-reference", task_description="查询值", initial_sql="SELECT 1",
        reference_sql="SELECT 1; SELECT 2", error_category="SUCCESS",
    )
    agent = Orchestrator(lambda sql, timeout: sample([(1,)]), RunConfig())

    def reference(sql, timeout):
        raise AssertionError("Unsafe reference reached execution callback")

    runner = BenchmarkRunner(agent, reference, ExperimentLogger(tmp_path), {})
    result, = runner.run([case], [Strategy.DIRECT], 1)
    assert result["execution_success_rate"] == 1
    assert result["evaluable_tasks"] == 0
    assert result["result_correctness"] is None


def test_supplied_benchmark_contains_required_cases():
    from pathlib import Path

    cases = load_cases(Path("data/benchmark.json"))
    assert {case.error_category for case in cases} >= {
        "SUCCESS", "UNKNOWN_COLUMN", "UNKNOWN_TABLE", "SYNTAX_ERROR", "EMPTY_RESULT", "SEMANTIC_MISMATCH",
    }
