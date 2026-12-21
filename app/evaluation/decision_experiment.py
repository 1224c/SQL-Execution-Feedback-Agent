"""实验二：用真实反馈核对规则决策和实际行动序列。"""
import argparse
import json
import socket
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from app.agent.llm_client import LLMReply, MockLLM
from app.agent.orchestrator import Orchestrator
from app.agent.sql_repairer import SQLRepairer
from app.config import DatabaseConfig, RunConfig
from app.database.connection import check_database
from app.database.schema_reader import SchemaReader
from app.database.sql_executor import SQLExecutor
from app.evaluation.feedback_experiment import Scenario, isolated_mysql, scenarios
from app.schemas import Action, Strategy
from app.utils.logger import ExperimentLogger


@dataclass(frozen=True)
class Trial:
    name: str
    case: Scenario
    actions: tuple[Action, ...]
    final_reason: str
    config: RunConfig


def trials():
    cases = {case.name: case for case in scenarios()}
    default = RunConfig(max_retries=1, max_repairs=1)
    retry_timeout = RunConfig(max_retries=1, max_timeout_retries=1)
    # 子查询返回多行，MySQL 1242 在当前错误分类表中没有专属类别。
    unknown = Scenario("unknown", "SELECT (SELECT id FROM employee)", "UNKNOWN_ERROR", 1242)
    accept = (Action.ACCEPT,)
    stop = (Action.TERMINATE,)
    repair = (Action.REPAIR, Action.ACCEPT)
    yield Trial("normal", cases["normal"], accept, "execution_succeeded", default)
    yield Trial("empty", cases["empty"], accept, "empty_result", default)
    for name in ("syntax", "column", "table"):
        yield Trial(name, cases[name], repair, "execution_succeeded", default)
    yield Trial("repair_disabled", cases["column"], stop, "repair_limit_reached", RunConfig(max_repairs=0))
    yield Trial("recovered", cases["connection"], (Action.RETRY, Action.ACCEPT), "execution_succeeded", default)
    yield Trial("disconnected", cases["connection"], (Action.RETRY, Action.TERMINATE), "retry_limit_reached", default)
    yield Trial("timeout_default", cases["timeout"], stop, "timeout_retry_limit", default)
    yield Trial("timeout_short", cases["timeout"], stop, "insufficient_time_for_retry",
                RunConfig(max_timeout_retries=1, task_timeout=3, sql_timeout=5))
    yield Trial("timeout_retry", cases["timeout"], (Action.RETRY, Action.TERMINATE),
                "timeout_retry_limit", retry_timeout)
    yield Trial("permission", cases["permission"], stop, "permission_error", default)
    yield Trial("unknown", unknown, stop, "unknown_error", default)
    yield Trial("validation", cases["validation"], stop, "safety_error", default)


def mock_repair(system: str, user: str, timeout: float) -> LLMReply:
    # 决策已经完成。固定回复只用于检验修正请求发出后是否重新执行。
    payload = json.loads(user)
    substitutions = {1054: ("employee_age", "age"), 1146: ("FROM sale ", "FROM sales "), 1064: (" LIMIT -1", "")}
    old, new = substitutions[payload["latest_feedback"]["error_code"]]
    return LLMReply(json.dumps({
        "action": "REPAIR", "repaired_sql": payload["current_sql"].replace(old, new),
        "confidence": 1.0, "reason": "实验二预设修正", "assumptions": [], "needs_clarification": False,
    }), tokens=0)


def run_trial(trial: Trial, regular: SQLExecutor, special: dict[str, SQLExecutor]):
    first = special.get(trial.case.name, regular)
    executions = 0

    def execute(sql: str, timeout: float):
        nonlocal executions
        executions += 1
        # 通过切换连接端口控制故障何时恢复，两次调用均经过真实驱动。
        executor = regular if trial.name == "recovered" and executions > 1 else first
        return executor.execute(sql, timeout)

    agent = Orchestrator(
        execute, trial.config, database_name=regular.config.name, read_schema=SchemaReader(regular.config).read,
        repairer=SQLRepairer(MockLLM(mock_repair), timeout=2),
    )
    run = agent.run(trial.case.sql, strategy=Strategy.FEEDBACK_REPAIR)
    actions = tuple(item.action for item in run.attempts)
    case = trial.case
    # 同时核对反馈来源、整个动作序列、预算和副作用，避免只看最终状态。
    passed = (
        actions == trial.actions
        and run.attempts[-1].decision_reason == trial.final_reason
        and run.repair_count == trial.actions.count(Action.REPAIR)
        and run.retry_count == trial.actions.count(Action.RETRY)
        and executions == (0 if case.stage == "validation" else len(trial.actions))
        and run.final_status == ("success" if trial.actions[-1] == Action.ACCEPT else "terminated")
    )
    for i, item in enumerate(run.attempts):
        feedback = item.feedback
        expected = case
        if i and item.action == Action.ACCEPT:
            expected = Scenario("success", item.sql, "SUCCESS")
        passed &= (
            feedback.error_type == expected.expected and feedback.error_code == expected.code
            and feedback.stage == expected.stage and feedback.source == expected.source
            and item.submitted == (expected.stage == "execution")
            and (i > 0 or feedback.row_count == case.rows)
            and (item.action != Action.REPAIR or item.repair_proposal is not None)
        )
        if i and run.attempts[i - 1].action == Action.RETRY:
            passed &= item.sql == run.attempts[i - 1].sql
    return run, passed


def run_experiment(db: DatabaseConfig, repetitions: int) -> bool:
    version = check_database(db)
    experiment_id = str(uuid4())
    logger = ExperimentLogger(Path("logs/experiment_2") / experiment_id, (db.password.get_secret_value(),))
    print(f"MySQL {version}   {logger.directory}", flush=True)
    rows = []
    with socket.socket() as offline:
        offline.bind(("127.0.0.1", 0))
        limit = RunConfig().max_rows
        regular = SQLExecutor(db, limit)
        special = {
            "timeout": SQLExecutor(db, limit, server_timeout_ms=50),
            "connection": SQLExecutor(db.model_copy(update={"port": offline.getsockname()[1]}), limit),
            "permission": SQLExecutor(db.model_copy(update={"user": "limited"}), limit),
        }
        for repetition in range(1, repetitions + 1):
            for trial in trials():
                run, passed = run_trial(trial, regular, special)
                run.case_id, run.experiment_id, run.repetition = trial.name, experiment_id, repetition
                expected = " -> ".join(trial.actions)
                actual = " -> ".join(item.action for item in run.attempts)
                logger.log_run(run, {
                    "mysql_version": version, "repair_backend": "mock", "run_config": trial.config.model_dump(),
                    "expected_feedback": trial.case.expected, "expected_actions": expected,
                    "server_timeout_ms": special.get(trial.case.name, regular).server_timeout_ms, "passed": passed,
                })
                rows.append(dict(
                    repetition=repetition, case_id=trial.name, expected=expected, actual=actual,
                    feedback=" -> ".join(item.feedback.error_type for item in run.attempts),
                    reasons=" -> ".join(item.decision_reason for item in run.attempts),
                    retries=run.retry_count, repairs=run.repair_count, submitted_count=run.total_attempts,
                    final_status=run.final_status, passed=passed, run_id=run.run_id,
                ))
                print(repetition, trial.name, actual, "PASS" if passed else "FAIL", flush=True)
    logger.log_summary(rows)
    print(f"{sum(row['passed'] for row in rows)}/{len(rows)} passed")
    return all(row["passed"] for row in rows)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repetitions", type=int, default=1)
    args = parser.parse_args()
    if args.repetitions < 1:
        parser.error("--repetitions must be positive")
    with isolated_mysql() as database:
        success = run_experiment(database, args.repetitions)
    raise SystemExit(0 if success else 1)
