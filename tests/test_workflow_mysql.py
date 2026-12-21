import os
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from app.config import Settings
from app.database.sql_executor import SQLExecutor
from app.evaluation.result_comparator import ResultComparator
from app.workflow.input import load_workflow
from app.workflow.schemas import Workflow
from app.workflow.workflow_executor import WorkflowExecutor

pytestmark = [
    pytest.mark.mysql,
    pytest.mark.skipif(os.getenv("RUN_MYSQL_TESTS") != "1", reason="set RUN_MYSQL_TESTS=1"),
]


@pytest.fixture(scope="module")
def environment():
    settings = Settings.load()
    return settings.run, SQLExecutor(settings.db, settings.run.max_rows)


def test_driver_parameter_types_and_special_characters(environment):
    _, executor = environment
    label = "O'Reilly \\ 50% 中文 :unused"
    result = executor.execute(
        "SELECT CAST(:day AS DATE), CAST(:money AS DECIMAL(10,2)), :label, :n, :label, '100%'",
        5, params={"day": date(2025, 1, 2), "money": Decimal("12.50"), "label": label, "n": 9},
    )
    assert result.success and result.source == "mysql", result
    assert result.rows == [(date(2025, 1, 2), Decimal("12.50"), label, 9, label, "100%")]


def test_real_fanout_and_independent_reference(environment):
    config, sql = environment
    graph = load_workflow(Path("data/workflow_benchmark.json"), "workflow_001")
    run = WorkflowExecutor(sql, config).run(graph)
    assert run.final_status == "SUCCESS", run
    assert run.actual_order == ["sql_1", "sql_2", "sql_3", "sql_4"]
    upstream = run.task_results["sql_1"].execution.rows[0][0]
    assert run.task_results["sql_2"].params == run.task_results["sql_3"].params == {"department_id": upstream}
    reference = sql.execute(
        "SELECT COUNT(*) FROM employee e JOIN department d ON d.id=e.department_id WHERE d.department_name='Engineering'",
        5,
    )
    assert ResultComparator().compare(run.task_results["sql_2"].execution, reference, ordered=False).correct is True


def test_real_sql_errors_and_blocked_node(environment):
    config, sql = environment
    graph = Workflow.model_validate({"workflow_id": "errors", "tasks": [
        {"task_id": "A", "sql": "SELECT missing_column FROM employee"},
        {"task_id": "B", "sql": "SELECT 1", "depends_on": ["A"]},
        {"task_id": "C", "sql": "SELECT name FROM employee ORDER BY id LIMIT -1"},
        {"task_id": "D", "sql": "SELECT COUNT(*) FROM employee"},
    ]})
    run = WorkflowExecutor(sql, config).run(graph)
    assert run.actual_order == ["A", "C", "D"] and run.executor_calls == run.submitted_sql_count == 3
    assert run.task_results["A"].feedback.error_code == 1054
    assert run.task_results["C"].feedback.error_code == 1064
    assert run.task_results["B"].state == "BLOCKED" and run.task_results["B"].execution is None
    assert run.task_results["D"].state == "SUCCESS"
