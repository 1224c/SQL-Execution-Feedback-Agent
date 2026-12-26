from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
from time import monotonic, sleep

import pymysql
import pytest

from app.auto_dag.coordinator import AutoDAGCoordinator
from app.auto_dag.runtime import execute_and_log, log_planning
from app.auto_dag.schemas import PlanningRequest
from app.config import LLMConfig, RunConfig, Settings
from app.database.sql_executor import SQLExecutor
from app.evaluation.auto_dag_experiment import execution_quality, target_receipts, verify_evidence
from app.multi_agent.schemas import Limits
from app.utils.logger import ExperimentLogger
from app.workflow.schedulers import DAGParallelScheduler
from app.workflow.workflow_executor import WorkflowExecutor
from test_mysql_remediation import laboratory, query


pytestmark = [pytest.mark.mysql, pytest.mark.skipif(os.getenv("RUN_MYSQL_TESTS") != "1", reason="requires isolated MySQL")]


def test_auto_workflow_mysql_parallel_release_and_zero_submission_for_invalid_plan(laboratory, tmp_path):
    db, access = laboratory
    request = PlanningRequest.model_validate_json(Path("data/auto_dag_demo.json").read_bytes())
    service = AutoDAGCoordinator("mock", db.name, Limits())
    backend = SQLExecutor(db, 1000)
    engine = WorkflowExecutor(backend, RunConfig(), scheduler=DAGParallelScheduler(2))
    mark = "SELECT /* auto6\\_%"
    directory = tmp_path.parent / "e6-evidence"
    logger = ExperimentLogger(directory)
    with pymysql.connect(**access) as observer, pymysql.connect(**access) as locker, ThreadPoolExecutor(1) as pool:
        start = len(target_receipts(observer, mark))
        result = service.plan(request)
        assert result.commit and len(target_receipts(observer, mark)) == start
        log_planning(logger, request, result, {})
        query(locker, "LOCK TABLES employee WRITE")
        pending = pool.submit(execute_and_log, service, result, engine, logger)
        current = []
        try:
            deadline = monotonic() + 3
            while monotonic() < deadline:
                current = query(observer, "SELECT ID, INFO FROM information_schema.PROCESSLIST WHERE INFO LIKE %s", (mark,))
                if len(current) == 2:
                    break
                sleep(0.01)
        finally:
            query(locker, "UNLOCK TABLES")
        run, stop = pending.result(timeout=8)
        hits = target_receipts(observer, mark)[start:]
        assert stop is None and run.status == "COMPLETED" and run.goal_status == "SUPPORTED"
        assert len(current) == 2 and len({thread for thread, _ in current}) == 2
        assert run.workflow.executor_calls == run.workflow.submitted_sql_count == len(hits) == 3
        assert "auto6_T2" in hits[0][1] and {"T7", "T9"} == {sql.split("auto6_")[1].split()[0] for _, sql in hits[1:]}
        assert run.workflow.task_results["T7"].params == {"dept_id": 1}
        assert run.workflow.task_results["T9"].params == {"department_key": 1}
        assert all(task.sql == run.workflow.task_results[task.task_id].sql for task in request.tasks)
        assert verify_evidence(request, result, run, directory) == []
        reference = {"T7": "SELECT COUNT(e.id) FROM employee e JOIN department d ON e.department_id=d.id WHERE d.department_name='Engineering'"}
        assert execution_quality(result, run, request, reference, backend, 5)["reference_correct"] is True
        (directory / "execution" / "workflow_traces.jsonl").unlink()
        assert "missing_execution_evidence" in verify_evidence(request, result, run, directory)
        bad = request.model_copy(deep=True)
        bad.external_inputs.clear()
        rejected = service.plan(bad)
        assert rejected.commit is None and service.execute(rejected, engine)[0] is None
        assert target_receipts(observer, mark)[start:] == hits
    print("AUTO_DAG_MYSQL_EVIDENCE", json.dumps({"overlap": len(current), "driver_written": 3,
          "server_receipts": [sql.split("auto6_")[1].split()[0] for _, sql in hits], "invalid_plan_new_receipts": 0}), flush=True)


def test_checkpoint_still_vetoes_changed_same_shape_database_value(laboratory):
    db, access = laboratory
    request = PlanningRequest.model_validate_json(Path("data/auto_dag_demo.json").read_bytes())
    service = AutoDAGCoordinator("mock", db.name, Limits())
    engine = WorkflowExecutor(SQLExecutor(db, 100), RunConfig(), scheduler=DAGParallelScheduler(2))
    result = service.plan(request)
    with pymysql.connect(**access) as observer:
        mark = "SELECT /* auto6\\_%"
        start = len(target_receipts(observer, mark))
        query(observer, "UPDATE department SET department_name=CASE id WHEN 1 THEN 'Operations' WHEN 2 THEN 'Engineering' END WHERE id IN (1,2)")
        try:
            run, _ = service.execute(result, engine)
        finally:
            query(observer, "UPDATE department SET department_name=CASE id WHEN 1 THEN 'Engineering' WHEN 2 THEN 'Operations' END WHERE id IN (1,2)")
        observed = target_receipts(observer, mark)[start:]
    assert run.status == "PAUSED_FOR_REPLAN" and run.goal_status == "VIOLATED"
    assert run.workflow.task_results["T2"].execution.rows == [(2,)]
    assert len(observed) == 1 and "auto6_T2" in observed[0][1] and run.workflow.executor_calls == 1
    assert service.plan(request).commit.record.plan_sha256 == result.commit.record.plan_sha256
    print("AUTO_DAG_MYSQL_PAUSE", json.dumps({"root_rows": 1, "root_value": 2, "actual": run.workflow.actual_order,
                                             "server_receipts": 1, "goal_status": run.goal_status}), flush=True)


def test_auto_dag_cli_plan_and_run_use_existing_isolated_mysql(laboratory, monkeypatch, tmp_path, capsys):
    from app.cli import main

    db, _ = laboratory
    root = tmp_path.parent / "e6-cli"
    monkeypatch.setattr(Settings, "load", lambda: Settings(db=db, llm=LLMConfig(), run=RunConfig(), log_dir=root))
    for operation in ("auto-dag-plan", "auto-dag-run"):
        code = main([operation, "--agent-mode", "mock"])
        stream = capsys.readouterr()
        assert code == 0, stream.err
        output = json.loads(stream.out)
        assert output["status"] == "COMMITTED"
        assert (Path(output["log_directory"]) / "generated_dag.mmd").exists()
        if operation == "auto-dag-plan":
            assert output["execution"] is None
        else:
            assert output["execution"]["goal_status"] == "SUPPORTED"
