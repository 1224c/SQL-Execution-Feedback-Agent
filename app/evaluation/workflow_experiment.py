"""实验三：验证依赖合规、标量绑定、状态转换与失败传播。"""
import argparse
import hashlib
import platform
import subprocess
import sys
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from statistics import fmean
from typing import Any, Literal
from uuid import uuid4

from pydantic import BaseModel, Field, TypeAdapter, field_validator

from app.config import DatabaseConfig, RunConfig
from app.database.connection import check_database
from app.database.sql_executor import SQLExecutor
from app.database.sql_validator import validate_sql
from app.evaluation.binding_expectations import expected_scalar, same_scalar
from app.evaluation.experiment_setup import experiment_executors, isolated_mysql
from app.evaluation.result_comparator import ResultComparator
from app.evaluation.workflow_audit import audit_timeline
from app.schemas import ErrorType, ExecutionResult, FeedbackSource, FeedbackStage
from app.utils.logger import ExperimentLogger
from app.utils.serializer import json_text
from app.workflow.schemas import TaskState, Workflow, WorkflowRunResult, WorkflowStatus
from app.workflow.workflow_executor import WorkflowExecutor

TASK_FIELDS = (
    "experiment_id", "case_id", "workflow_id", "run_id", "repetition", "task_id", "state", "expected_state",
    "depends_on", "bound_parameters", "submitted", "execution_time_ms", "blocked_by", "failure_reason",
    "error_code", "error_type", "feedback_stage", "feedback_source", "rows", "truncated",
    "result_correct", "evaluation_reason",
)


class ExpectedFeedback(BaseModel):
    error_type: ErrorType
    error_code: int | None
    stage: FeedbackStage
    source: FeedbackSource


class ExpectedWorkflow(BaseModel):
    status: WorkflowStatus
    states: dict[str, TaskState]
    planned_order: list[str]
    actual_order: list[str]
    submitted_sql_count: int
    bindings: dict[str, dict[str, Any]] = Field(default_factory=dict)
    failure_reasons: dict[str, str] = Field(default_factory=dict)
    feedback: dict[str, ExpectedFeedback] = Field(default_factory=dict)
    references: dict[str, str] = Field(default_factory=dict)

    @field_validator("bindings")
    @classmethod
    def validate_bindings(cls, values):
        for parameters in values.values():
            for value in parameters.values():
                expected_scalar(value)
        return values


class WorkflowCase(BaseModel):
    case_id: str
    description: str
    workflow: Workflow
    executor_overrides: dict[str, Literal["connection", "permission", "timeout", "truncate"]] = Field(default_factory=dict)
    expected: ExpectedWorkflow


def dependency_compliance(workflow: Workflow, run: WorkflowRunResult) -> bool | None:
    return audit_timeline(workflow, run)


def check_serial_schedule(case: WorkflowCase, run: WorkflowRunResult) -> tuple[bool | None, bool]:
    return dependency_compliance(case.workflow, run), all(
        order == case.expected.actual_order for order in (run.actual_order, run.submission_order, run.completion_order)
    )


def evaluate_case(
    case: WorkflowCase, run: WorkflowRunResult, reference_executor: SQLExecutor, timeout: float, *,
    check_schedule: Callable[[WorkflowCase, WorkflowRunResult], tuple[bool | None, bool]] = check_serial_schedule,
):
    expected = case.expected
    actual = {task_id: task.state for task_id, task in run.task_results.items()}
    validation_correct = (expected.status == WorkflowStatus.INVALID) == (run.final_status == WorkflowStatus.INVALID)
    expected_blocked = {task_id for task_id, state in expected.states.items() if state == TaskState.BLOCKED}
    actual_blocked = {task_id for task_id, state in actual.items() if state == TaskState.BLOCKED}
    propagation_correct = expected_blocked == actual_blocked if expected_blocked or actual_blocked else None
    state_matches = sum(actual.get(task_id) == state for task_id, state in expected.states.items())
    state_total = len(expected.states.keys() | actual.keys())
    observed_params = {task_id: task.params for task_id, task in run.task_results.items() if task.params}
    binding_matches = binding_total = 0
    for task_id in observed_params.keys() | expected.bindings.keys():
        received = observed_params.get(task_id, {})
        predicted = expected.bindings.get(task_id, {})
        binding_matches += sum(name in received and same_scalar(received[name], expected_scalar(value))
                               for name, value in predicted.items())
        binding_total += len(received.keys() | predicted.keys())

    references = {}
    comparison_evidence = {}
    comparator = ResultComparator()
    for task_id, sql in expected.references.items():
        parsed = validate_sql(sql, reference_executor.config.name)
        if parsed.expression is None:
            raise ValueError(f"{case.case_id}: invalid reference for {task_id}")
        reference = reference_executor.execute(sql, timeout)
        task = run.task_results.get(task_id)
        result = task.execution if task and task.execution is not None else ExecutionResult(success=False)
        ordered = bool(parsed.expression.args.get("order"))
        evaluation = comparator.compare(result, reference, ordered=ordered)
        references[task_id] = evaluation
        comparison_evidence[task_id] = dict(
            correct=evaluation.correct, reason=evaluation.reason, ordered=ordered,
            actual_rows=result.row_count, reference_rows=reference.row_count,
            actual_columns=len(result.columns), reference_columns=len(reference.columns),
            reference_sha256=hashlib.sha256(sql.encode()).hexdigest(),
        )

    comparison = [value.correct for value in references.values() if value.correct is not None]
    reference_correct = all(comparison) if comparison else None
    compliant, order_correct = check_schedule(case, run)
    reasons_correct = all(
        reason in (run.validation_error or "") if task_id == "$workflow"
        else task_id in run.task_results and run.task_results[task_id].failure_reason == reason
        for task_id, reason in expected.failure_reasons.items()
    )
    feedback_correct = True
    for task_id, wanted in expected.feedback.items():
        task = run.task_results.get(task_id)
        observed = task.feedback if task is not None else None
        prediction = wanted.model_dump()
        feedback_correct &= observed is not None and observed.model_dump(include=set(prediction)) == prediction

    checks = dict(validation=validation_correct, status=run.final_status == expected.status,
                  states=actual == expected.states, dependency=compliant is not False,
                  propagation=propagation_correct is not False, bindings=binding_matches == binding_total,
                  references=len(comparison) == len(references) and all(comparison),
                  failure_reasons=reasons_correct, feedback=feedback_correct,
                  planned_order=run.planned_order == expected.planned_order, actual_order=order_correct,
                  submitted_sql_count=run.submitted_sql_count == expected.submitted_sql_count)
    failed_checks = [name for name, valid in checks.items() if not valid]
    row = dict(
        case_id=case.case_id, workflow_id=run.workflow_id, run_id=run.run_id,
        expected_status=expected.status, actual_status=run.final_status,
        expected_planned_order=expected.planned_order, expected_actual_order=expected.actual_order,
        expected_submitted_sql_count=expected.submitted_sql_count,
        expected_task_states=expected.states, actual_task_states=actual,
        expected_blocked_tasks=sorted(expected_blocked), actual_blocked_tasks=sorted(actual_blocked),
        dependency_compliance=compliant, binding_correct=binding_matches == binding_total if binding_total else None,
        result_correct=reference_correct, validation_correct=validation_correct,
        propagation_correct=propagation_correct, state_matches=state_matches, state_total=state_total,
        binding_matches=binding_matches, binding_total=binding_total,
        correct_results=sum(comparison), evaluable_results=len(comparison),
        total_tasks=run.total_tasks, successful_tasks=run.successful_tasks, failed_tasks=run.failed_tasks,
        blocked_tasks=run.blocked_tasks, submitted_sql_count=run.submitted_sql_count, executor_calls=run.executor_calls,
        driver_calls=run.driver_calls, server_confirmed_count=run.server_confirmed_count,
        unknown_send_count=run.unknown_send_count, cleanup_time_ms=run.cleanup_time_ms,
        reference_count=len(references), comparison_evidence=comparison_evidence, failed_checks=failed_checks,
        total_time_ms=run.total_time_ms, passed=not failed_checks,
    )
    return row, references


def summarize(rows: list[dict]) -> dict:
    def ratio(numerator, denominator):
        return numerator / denominator if denominator else None

    def boolean_rate(field):
        values = [row[field] for row in rows if row[field] is not None]
        return ratio(sum(values), len(values))

    def counts_rate(matches, total):
        return ratio(sum(row[matches] for row in rows), sum(row[total] for row in rows))

    valid = [row for row in rows if row["expected_status"] != WorkflowStatus.INVALID]
    passed = sum(row["passed"] for row in rows)
    return {
        "cases_run": len(rows), "cases_passed": passed, "case_pass_rate": ratio(passed, len(rows)),
        "workflow_validation_accuracy": boolean_rate("validation_correct"),
        "dependency_compliance_rate": boolean_rate("dependency_compliance"),
        "state_match_rate": counts_rate("state_matches", "state_total"),
        "parameter_binding_accuracy": counts_rate("binding_matches", "binding_total"),
        "failure_propagation_accuracy": boolean_rate("propagation_correct"),
        "node_execution_success_rate": ratio(sum(row["successful_tasks"] for row in valid),
                                             sum(row["total_tasks"] for row in valid)),
        "workflow_success_rate": ratio(sum(row["actual_status"] == WorkflowStatus.SUCCESS for row in valid), len(valid)),
        "result_correctness": counts_rate("correct_results", "evaluable_results"),
        "average_workflow_latency_ms": fmean(row["total_time_ms"] for row in valid) if valid else None,
        "blocked_task_count": sum(row["blocked_tasks"] for row in rows),
        "submitted_sql_count": sum(row["submitted_sql_count"] for row in rows),
        **{key: sum(row[key] for row in rows) for key in (
            "executor_calls", "driver_calls", "server_confirmed_count", "unknown_send_count",
            "reference_count", "evaluable_results", "binding_total", "state_total",
        )},
        "dependency_cases": sum(row["dependency_compliance"] is not None for row in rows),
        "propagation_cases": sum(row["propagation_correct"] is not None for row in rows),
    }


def git_value(*args: str) -> str | None:
    try:
        result = subprocess.run(["git", *args], capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return result.stdout.strip() if result.returncode == 0 else None


def invocation_metadata() -> dict:
    status = git_value("status", "--porcelain")
    lock = Path("uv.lock")
    return {"argv": sys.orig_argv, "python_executable": sys.executable,
            "git_branch": git_value("branch", "--show-current"),
            "git_worktree_dirty": bool(status) if status is not None else None,
            "dependency_lock_sha256": hashlib.sha256(lock.read_bytes()).hexdigest() if lock.exists() else None}


def run_experiment(
    db: DatabaseConfig, cases: list[WorkflowCase], repetitions: int, benchmark_bytes: bytes,
    *, output_dir: Path = Path("logs/experiment_3"),
) -> dict:
    config = RunConfig(max_repairs=0, max_retries=0, repair_enabled=False)
    experiment_id = str(uuid4())
    logger = ExperimentLogger(output_dir / experiment_id, (db.password.get_secret_value(),))
    git_status = git_value("status", "--porcelain")
    logger.write_json("experiment_metadata.json", {
        **invocation_metadata(),
        "experiment_id": experiment_id, "started_at": datetime.now(timezone.utc),
        "python_version": platform.python_version(), "mysql_version": check_database(db),
        "git_commit": git_value("rev-parse", "HEAD"), "git_dirty": bool(git_status) if git_status is not None else None,
        "benchmark_sha256": hashlib.sha256(benchmark_bytes).hexdigest(),
        "database_init_sha256": hashlib.sha256(Path("data/init_demo.sql").read_bytes()).hexdigest(),
        "config": {"sql_timeout": config.sql_timeout, "max_rows": config.max_rows,
                   "execution_order": "topological_input_order"},
        "repetitions": repetitions, "case_ids": [case.case_id for case in cases],
        "repair_enabled": False, "retry_enabled": False, "executor_overrides": {
            "timeout": {"server_timeout_ms": 50}, "truncate": {"max_rows": 1},
            "permission": "limited demo account", "connection": "unused loopback port",
        },
    })
    rows = []
    task_rows = []
    print(logger.directory, flush=True)
    with experiment_executors(db, config.max_rows) as (regular, special):
        special["truncate"] = SQLExecutor(db, 1)
        for repetition in range(1, repetitions + 1):
            for case in cases:
                executor = WorkflowExecutor(regular, config, task_executors={
                    task_id: special[name] for task_id, name in case.executor_overrides.items()
                })
                run = executor.run(case.workflow)
                row, comparisons = evaluate_case(case, run, regular, config.sql_timeout)
                rows.append({**row, "experiment_id": experiment_id, "repetition": repetition})
                logger.log_workflow(run, {
                    "experiment_id": experiment_id, "case_id": case.case_id, "repetition": repetition,
                    "executor_overrides": case.executor_overrides, "passed": row["passed"],
                    "comparison_evidence": row["comparison_evidence"], "failed_checks": row["failed_checks"],
                    "expected_actual_order": case.expected.actual_order, "expected_planned_order": case.expected.planned_order,
                })
                for task_id, task in run.task_results.items():
                    feedback = task.feedback
                    evaluation = comparisons.get(task_id)
                    task_rows.append(dict(
                        experiment_id=experiment_id, case_id=case.case_id, workflow_id=run.workflow_id,
                        run_id=run.run_id, repetition=repetition, task_id=task_id, state=task.state,
                        expected_state=case.expected.states.get(task_id), depends_on=task.depends_on,
                        bound_parameters={name: type(value).__name__ for name, value in task.params.items()},
                        submitted=task.submitted,
                        execution_time_ms=task.execution_time_ms, blocked_by=task.blocked_by,
                        failure_reason=task.failure_reason, error_code=feedback.error_code if feedback else None,
                        error_type=feedback.error_type if feedback else None,
                        feedback_stage=feedback.stage if feedback else None,
                        feedback_source=feedback.source if feedback else None,
                        rows=feedback.row_count if feedback else None, truncated=feedback.truncated if feedback else None,
                        result_correct=evaluation.correct if evaluation else None,
                        evaluation_reason=evaluation.reason if evaluation else None,
                    ))
                print(repetition, case.case_id, run.final_status, "PASS" if row["passed"] else "FAIL", flush=True)
    logger.log_summary(rows)
    logger.log_summary(task_rows, filename="task_results.csv", fields=TASK_FIELDS)
    summary = summarize(rows)
    logger.write_json("experiment_summary.json", summary)
    return summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--file", type=Path, default=Path("data/workflow_benchmark.json"))
    parser.add_argument("--case-id", action="append")
    parser.add_argument("--repetitions", type=int, default=1)
    args = parser.parse_args(argv)
    if args.repetitions < 1:
        parser.error("--repetitions must be positive")
    content = args.file.read_bytes()
    cases = TypeAdapter(list[WorkflowCase]).validate_json(content)
    case_ids = {case.case_id for case in cases}
    if not cases or len(case_ids) != len(cases):
        parser.error("Benchmark requires nonempty and unique case IDs")
    if args.case_id:
        requested = set(args.case_id)
        if missing := requested - case_ids:
            parser.error(f"unknown case IDs: {', '.join(sorted(missing))}")
        cases = [case for case in cases if case.case_id in requested]
    with isolated_mysql() as db:
        summary = run_experiment(db, cases, args.repetitions, content)
    print(json_text(summary, indent=2))
    return 0 if summary["cases_passed"] == summary["cases_run"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
