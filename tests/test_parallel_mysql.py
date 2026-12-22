import os
from pathlib import Path
from threading import Barrier, Lock

import pytest
from sqlalchemy import event

from app.config import Settings
from app.database import sql_executor
from app.database.sql_executor import SQLExecutor
from app.workflow.input import load_workflow
from app.workflow.schedulers import DAGParallelScheduler
from app.workflow.schemas import Workflow
from app.workflow.workflow_executor import WorkflowExecutor

pytestmark = [
    pytest.mark.mysql,
    pytest.mark.skipif(os.getenv("RUN_MYSQL_TESTS") != "1", reason="set RUN_MYSQL_TESTS=1"),
]


def test_parallel_workers_checkout_independent_mysql_connections(monkeypatch):
    settings = Settings.load()
    create_real_engine = sql_executor.make_engine
    gate = Barrier(2, timeout=3)
    lock = Lock()
    checkouts = []
    checkins = []

    def checkout(connection, record, proxy):
        with lock:
            checkouts.append(connection.thread_id())
            simultaneous_roots = len(checkouts) <= 2
        if simultaneous_roots:
            gate.wait()

    def checkin(connection, record):
        with lock:
            checkins.append(connection.thread_id())

    def traced_engine(config, timeout):
        engine = create_real_engine(config, timeout)
        event.listen(engine, "checkout", checkout)
        event.listen(engine, "checkin", checkin)
        return engine

    monkeypatch.setattr(sql_executor, "make_engine", traced_engine)
    executor = SQLExecutor(settings.db, settings.run.max_rows)
    graph = load_workflow(Path("data/workflow_benchmark.json"), "workflow_001")
    result = WorkflowExecutor(executor, settings.run, scheduler=DAGParallelScheduler(2)).run(graph)

    assert result.final_status == "SUCCESS", result
    assert result.peak_concurrency == 2 and result.submitted_sql_count == 4
    assert len(set(checkouts)) == len(checkouts) == 4 and sorted(checkins) == sorted(checkouts)
    tasks = result.task_results
    assert tasks["sql_2"].params == tasks["sql_3"].params == {"department_id": tasks["sql_1"].execution.rows[0][0]}
    reference = executor.execute(
        "SELECT COUNT(*) FROM employee e JOIN department d ON e.department_id=d.id "
        "WHERE d.department_name='Engineering'", 5,
    )
    assert reference.success and tasks["sql_2"].execution.rows == reference.rows


def test_parallel_mysql_feedback_and_failure_propagation():
    settings = Settings.load()
    graph = Workflow.model_validate({"workflow_id": "parallel-errors", "tasks": [
        {"task_id": "A", "sql": "SELECT missing_column FROM employee"},
        {"task_id": "B", "sql": "SELECT name FROM employee ORDER BY id LIMIT -1"},
        {"task_id": "C", "sql": "SELECT 1", "depends_on": ["A", "B"]},
        {"task_id": "D", "sql": "SELECT COUNT(*) FROM employee"},
    ]})
    result = WorkflowExecutor(SQLExecutor(settings.db, 100), settings.run, scheduler=DAGParallelScheduler(4)).run(graph)
    assert result.final_status == "PARTIAL_FAILURE"
    a, b, c, d = (result.task_results[key] for key in ("A", "B", "C", "D"))
    assert a.feedback.error_code == 1054 and b.feedback.error_code == 1064
    assert a.feedback.source == b.feedback.source == "mysql"
    assert c.blocked_by == ["A", "B"] and c.execution is None
    assert d.state == "SUCCESS"
    assert result.executor_calls == result.submitted_sql_count == 3 and set(result.actual_order) == {"A", "B", "D"}
