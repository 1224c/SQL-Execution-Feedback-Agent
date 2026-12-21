import json
import os
from pathlib import Path

import pytest

from app.agent.feedback_analyzer import analyze
from app.agent.llm_client import LLMReply, MockLLM
from app.agent.orchestrator import Orchestrator
from app.agent.sql_repairer import SQLRepairer
from app.config import Settings
from app.database.connection import check_database
from app.database.schema_reader import SchemaReader
from app.database.sql_executor import SQLExecutor
from app.evaluation.benchmark_runner import BenchmarkRunner, load_cases
from app.schemas import ErrorType, Strategy
from app.utils.logger import ExperimentLogger

pytestmark = [
    pytest.mark.mysql,
    pytest.mark.skipif(os.getenv("RUN_MYSQL_TESTS") != "1", reason="set RUN_MYSQL_TESTS=1"),
]


@pytest.fixture(scope="module")
def settings():
    return Settings.load()


def test_database_connection_and_schema(settings):
    assert tuple(map(int, check_database(settings.db).split("-", 1)[0].split(".")[:2])) >= (8, 0)
    schema = SchemaReader(settings.db).read(5)
    assert "Table: employee" in schema
    assert "PRIMARY KEY" in schema
    assert "Alice" not in schema


def test_real_mysql_feedback_for_benchmark(settings):
    executor = SQLExecutor(settings.db, 1000)
    outcomes = [analyze(executor.execute(case.initial_sql, 5)) for case in load_cases(Path("data/benchmark.json"))]
    assert [feedback.error_type for feedback in outcomes] == [
        ErrorType.SUCCESS, ErrorType.UNKNOWN_COLUMN, ErrorType.UNKNOWN_TABLE,
        ErrorType.SYNTAX_ERROR, ErrorType.SUCCESS, ErrorType.SUCCESS,
    ], outcomes
    assert [feedback.error_code for feedback in outcomes[1:4]] == [1054, 1146, 1064]
    assert outcomes[4].row_count == 0


def test_truncation_streams_without_changing_sql(settings):
    executor = SQLExecutor(settings.db, 2)
    result = executor.execute("SELECT id, '100%' AS label FROM employee ORDER BY id", 5)
    assert result.success, result
    assert result.truncated and result.row_count == 2
    assert result.rows == [(1, "100%"), (2, "100%")]
    assert executor.execute("SELECT id FROM employee ORDER BY id LIMIT 2", 5).truncated is False
    assert executor.execute("SELECT id FROM employee LIMIT 1", 5).success


def test_feedback_repair_runs_fixed_sql_on_mysql(settings):
    executor = SQLExecutor(settings.db, 100)

    def model(system, user, timeout):
        prompt = json.loads(user)
        assert prompt["latest_feedback"]["error_code"] == 1054
        assert "Table: employee" in prompt["database_schema"]
        return LLMReply(json.dumps({
            "action": "REPAIR", "repaired_sql": "SELECT age FROM employee WHERE id = 1",
            "reason": "使用真实字段 age", "needs_clarification": False, "assumptions": [], "confidence": 0.99,
        }), 23)

    initial = "SELECT wrong_age FROM employee WHERE id = 1"
    agent = Orchestrator(
        executor.execute, settings.run, database_name=settings.db.name,
        read_schema=SchemaReader(settings.db).read, repairer=SQLRepairer(MockLLM(model), 2),
    )
    run = agent.run(initial, "查询 ID 为 1 的员工年龄")
    assert run.initial_sql == initial
    assert run.final_status == "success", run
    assert run.total_attempts == 2 and run.result.rows == [(24,)]


def test_full_benchmark_on_mysql_with_mock_model(settings, tmp_path):
    executor = SQLExecutor(settings.db, 100)

    def model(system, user, timeout):
        prompt = json.loads(user)
        feedback = prompt["latest_feedback"]
        substitutions = {1054: ("employee_age", "age"), 1146: ("FROM sale ", "FROM sales "), 1064: (" LIMIT -1", "")}
        assert feedback["error_code"] in substitutions
        old, new = substitutions[feedback["error_code"]]
        fixed = prompt["current_sql"].replace(old, new)
        return LLMReply(json.dumps({
            "action": "REPAIR", "repaired_sql": fixed, "reason": "根据 MySQL 反馈修正",
            "needs_clarification": False, "assumptions": [], "confidence": 0.99,
        }), 23)

    agent = Orchestrator(
        executor.execute, settings.run, database_name=settings.db.name,
        read_schema=SchemaReader(settings.db).read, repairer=SQLRepairer(MockLLM(model), 2),
    )
    runner = BenchmarkRunner(agent, executor.execute, ExperimentLogger(tmp_path), {})
    direct, repair = runner.run(load_cases(Path("data/benchmark.json")), list(Strategy), 1)
    assert direct["execution_success_rate"] == 3 / 6, direct
    assert direct["result_correctness"] == 2 / 6
    assert repair["execution_success_rate"] == 1, repair
    assert repair["result_correctness"] == 5 / 6
    assert repair["repair_success_rate"] == 1
