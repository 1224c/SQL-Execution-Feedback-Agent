"""实验一。逐项核对 MySQL 执行反馈发生的位置、类别与原始代码。"""
from pathlib import Path
from hashlib import sha256
from platform import python_version
from uuid import uuid4

from app.agent.orchestrator import Orchestrator
from app.config import DatabaseConfig, RunConfig
from app.database.connection import check_database
from app.evaluation.experiment_setup import experiment_executors, matches_feedback, run_cli, scenarios
from app.evaluation.result_comparator import ResultComparator
from app.evaluation.workflow_experiment import git_value, invocation_metadata
from app.schemas import Strategy
from app.utils.logger import ExperimentLogger


def run_experiment(db: DatabaseConfig, repetitions: int) -> bool:
    version = check_database(db)
    experiment_id = str(uuid4())
    logger = ExperimentLogger(Path("logs/experiment_1") / experiment_id, (db.password.get_secret_value(),))
    config = RunConfig(sql_timeout=5, max_retries=0, max_repairs=0)
    logger.write_json("experiment_metadata.json", {
        **invocation_metadata(), "experiment_id": experiment_id, "git_commit": git_value("rev-parse", "HEAD"),
        "mysql_version": version, "python_version": python_version(), "repetitions": repetitions,
        "benchmark_sha256": sha256(Path("data/benchmark.json").read_bytes()).hexdigest(),
        "database_init_sha256": sha256(Path("data/init_demo.sql").read_bytes()).hexdigest(), "run_config": config.model_dump(),
    })
    rows = []
    print(f"MySQL {version}   {logger.directory}")
    cases = scenarios()
    with experiment_executors(db, config.max_rows) as (regular, special):
        for repetition in range(1, repetitions + 1):
            for case in cases:
                executor = special.get(case.name, regular)
                agent = Orchestrator(executor.execute, config, database_name=db.name)
                run = agent.run(case.sql, strategy=Strategy.DIRECT)
                run.case_id, run.repetition, run.experiment_id = case.name, repetition, experiment_id
                attempt = run.attempts[0]
                feedback = attempt.feedback
                if case.reference:
                    reference = regular.execute(case.reference, config.sql_timeout)
                    comparison = ResultComparator().compare(run.result, reference, ordered=False)
                    run.result_correct, run.evaluation_reason = comparison.correct, comparison.reason
                passed = (
                    matches_feedback(attempt, case) and feedback.row_count == case.rows
                    and (case.reference is None or run.result_correct is False)
                    and (run.final_status == "success") == (case.expected == "SUCCESS")
                )
                logger.log_run(run, {"mysql_version": version, "expected": case.expected, "passed": passed,
                                     "server_timeout_ms": executor.server_timeout_ms, "sql_timeout": config.sql_timeout})
                row = dict(repetition=repetition, case_id=case.name, expected=case.expected,
                           stage=feedback.stage, source=feedback.source, submitted=attempt.submitted,
                           actual=feedback.error_type.value, code=feedback.error_code, rows=feedback.row_count,
                           correct=run.result_correct, passed=passed, run_id=run.run_id,
                           executor_calls=run.executor_calls, driver_calls=run.driver_calls,
                           server_confirmed_count=run.server_confirmed_count, unknown_send_count=run.unknown_send_count)
                rows.append(row)
                print(repetition, case.name, feedback.stage, feedback.source, feedback.error_type,
                      feedback.error_code, feedback.row_count, "PASS" if passed else "FAIL")
    logger.log_summary(rows)
    logger.write_json("experiment_summary.json", {"cases_run": len(rows), "cases_passed": sum(row["passed"] for row in rows)})
    print(f"{sum(row['passed'] for row in rows)}/{len(rows)} passed")
    return all(row["passed"] for row in rows)


if __name__ == "__main__":
    raise SystemExit(run_cli(__doc__, run_experiment))
