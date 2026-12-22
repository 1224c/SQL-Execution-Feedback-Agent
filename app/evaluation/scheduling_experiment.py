"""实验四第一阶段：验证固定 DAG 的串行与并行调度。"""
import argparse
import hashlib
import platform
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from pydantic import TypeAdapter

from app.config import DatabaseConfig, RunConfig
from app.database.connection import check_database
from app.database.sql_executor import SQLExecutor
from app.database.sql_validator import validate_sql
from app.evaluation.binding_expectations import same_scalar
from app.evaluation.experiment_setup import experiment_executors, isolated_mysql
from app.evaluation.result_comparator import ResultComparator
from app.evaluation.workflow_experiment import WorkflowCase, evaluate_case, git_value, invocation_metadata, summarize
from app.utils.logger import ExperimentLogger
from app.utils.serializer import json_text
from app.workflow.schedulers import SCHEDULER_NAMES, SerialScheduler, make_scheduler
from app.workflow.schedulers.base import Scheduler
from app.workflow.schemas import TaskState, WorkflowRunResult, WorkflowStatus
from app.evaluation.workflow_audit import audit_timeline
from app.workflow.workflow_executor import WorkflowExecutor


def check_schedule(case: WorkflowCase, run: WorkflowRunResult) -> tuple[bool | None, bool]:
    expected = case.expected.actual_order
    orders = (run.submission_order, run.actual_order, run.completion_order)
    matching = all(len(order) == len(expected) and set(order) == set(expected) for order in orders)
    if run.final_status == WorkflowStatus.INVALID:
        return None, matching and audit_timeline(case.workflow, run) is None

    if run.scheduling_strategy == "serial":
        matching &= all(order == expected for order in orders)
    return audit_timeline(case.workflow, run), matching


def compare_runs(serial: WorkflowRunResult, parallel: WorkflowRunResult) -> list[str]:
    """比较语义和结果前缀。不同调度策略的时间与执行顺序可不同。"""
    if (serial.final_status, serial.validation_error, serial.task_results.keys()) != (
        parallel.final_status, parallel.validation_error, parallel.task_results.keys(),
    ):
        return ["workflow_outcome"]
    differences = []
    comparator = ResultComparator()
    for task_id, left in serial.task_results.items():
        right = parallel.task_results[task_id]
        same_params = left.params.keys() == right.params.keys() and all(
            same_scalar(value, right.params[name]) for name, value in left.params.items()
        )
        if not same_params or (left.state, left.blocked_by, left.failure_reason, left.submitted) != (
            right.state, right.blocked_by, right.failure_reason, right.submitted,
        ):
            differences.append(task_id + ":state_or_binding")
            continue
        keys = {"error_type", "error_code", "stage", "source", "truncated"}
        left_feedback = left.feedback.model_dump(include=keys) if left.feedback else None
        right_feedback = right.feedback.model_dump(include=keys) if right.feedback else None
        if left_feedback != right_feedback:
            differences.append(task_id + ":feedback")
            continue
        if left.execution is not None and right.execution is not None and left.state == TaskState.SUCCESS:
            parsed = validate_sql(left.sql, parameter_names=set(left.params) if left.params else None)
            ordered = bool(parsed.expression is not None and parsed.expression.args.get("order"))
            outcomes = comparator.compare(
                left.execution.model_copy(update={"truncated": False}),
                right.execution.model_copy(update={"truncated": False}), ordered=ordered,
            )
            if left.execution.columns != right.execution.columns or outcomes.correct is not True:
                differences.append(task_id + ":query_result")
    return differences


def run_experiment(
    db: DatabaseConfig, cases: list[WorkflowCase], scheduler: Scheduler, repetitions: int, benchmark_bytes: bytes,
    *, output_dir: Path = Path("logs/experiment_4_stage_1"),
) -> dict:
    config = RunConfig(repair_enabled=False, max_repairs=0, max_retries=0)
    experiment_id = str(uuid4())
    logger = ExperimentLogger(output_dir / experiment_id, (db.password.get_secret_value(),))
    git_status = git_value("status", "--porcelain", "-uno")
    logger.write_json("experiment_metadata.json", {
        **invocation_metadata(),
        "experiment_id": experiment_id, "started_at": datetime.now(timezone.utc),
        "python_version": platform.python_version(), "mysql_version": check_database(db),
        "git_commit": git_value("rev-parse", "HEAD"), "git_tracked_dirty": bool(git_status) if git_status is not None else None,
        "benchmark_sha256": hashlib.sha256(benchmark_bytes).hexdigest(),
        "database_init_sha256": hashlib.sha256(Path("data/init_demo.sql").read_bytes()).hexdigest(),
        "scheduler": scheduler.name, "max_workers": scheduler.max_workers, "repetitions": repetitions,
        "case_ids": [case.case_id for case in cases], "sql_timeout": config.sql_timeout, "max_rows": config.max_rows,
        "repair_enabled": False, "retry_enabled": False,
    })
    print(logger.directory, flush=True)
    rows = []
    pairs = []
    strategies = [scheduler] if scheduler.name == "serial" else [SerialScheduler(), scheduler]
    with experiment_executors(db, config.max_rows) as (regular, special):
        special["truncate"] = SQLExecutor(db, 1)
        for repetition in range(1, repetitions + 1):
            for index, case in enumerate(cases):
                by_strategy = {}
                # 交替两种策略的先后，记录只用于功能验证的耗时。
                order = strategies if (index + repetition) % 2 else list(reversed(strategies))
                for strategy in order:
                    executor = WorkflowExecutor(regular, config, scheduler=strategy, task_executors={
                        task_id: special[name] for task_id, name in case.executor_overrides.items()
                    })
                    by_strategy[strategy.name] = executor.run(case.workflow)
                different = None
                if len(strategies) == 2:
                    different = compare_runs(by_strategy["serial"], by_strategy[scheduler.name])
                    pairs.append(not different)
                for run in by_strategy.values():
                    row, _ = evaluate_case(case, run, regular, config.sql_timeout, check_schedule=check_schedule)
                    row["passed"] &= not different
                    if different:
                        row["failed_checks"].append("paired_equivalence")
                    row.update(
                        experiment_id=experiment_id, repetition=repetition,
                        scheduling_strategy=run.scheduling_strategy, max_workers=run.max_workers,
                        peak_concurrency=run.peak_concurrency, submission_order=run.submission_order,
                        actual_order=run.actual_order, completion_order=run.completion_order,
                        paired_equivalent=None if different is None else not different,
                        paired_differences=different,
                    )
                    rows.append(row)
                    logger.log_workflow(run, {
                        "experiment_id": experiment_id, "case_id": case.case_id, "repetition": repetition,
                        "passed": row["passed"], "paired_differences": different,
                        "failed_checks": row["failed_checks"], "comparison_evidence": row["comparison_evidence"],
                        "expected_actual_order": case.expected.actual_order, "expected_planned_order": case.expected.planned_order,
                    })
                    print(repetition, case.case_id, run.scheduling_strategy,
                          f"peak={run.peak_concurrency}", "PASS" if row["passed"] else "FAIL", flush=True)
    logger.log_summary(rows)
    summaries = {}
    for strategy in strategies:
        group = [row for row in rows if row["scheduling_strategy"] == strategy.name]
        summaries[strategy.name] = {**summarize(group), "observed_peak_concurrency": max(
            (row["peak_concurrency"] for row in group), default=0,
        )}
    summary = {
        "strategy_summaries": summaries,
        "pairs_run": len(pairs), "pairs_equivalent": sum(pairs),
        "total_runs": len(rows), "passed_runs": sum(row["passed"] for row in rows),
    }
    logger.write_json("experiment_summary.json", summary)
    return summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--file", type=Path, default=Path("data/workflow_benchmark.json"))
    parser.add_argument("--case-id", action="append")
    parser.add_argument("--repetitions", type=int, default=1)
    parser.add_argument("--scheduler", choices=SCHEDULER_NAMES, default="serial")
    parser.add_argument("--max-workers", type=int)
    args = parser.parse_args(argv)
    if args.repetitions < 1:
        parser.error("--repetitions must be positive")
    try:
        scheduler = make_scheduler(args.scheduler, args.max_workers)
    except ValueError as exc:
        parser.error(str(exc))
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
        summary = run_experiment(db, cases, scheduler, args.repetitions, content)
    print(json_text(summary, indent=2))
    return 0 if summary["passed_runs"] == summary["total_runs"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
