import json
import os
import secrets
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from decimal import Decimal
from threading import Event
from time import monotonic, sleep

import pymysql
import pytest
from pymysql.cursors import SSCursor

from app.agent.orchestrator import Orchestrator
from app.config import RunConfig
from app.database import sql_executor
from app.database.sql_executor import SQLExecutor
from app.evaluation.experiment_setup import experiment_executors, isolated_mysql
from app.evaluation.workflow_experiment import WorkflowCase, evaluate_case
from app.evaluation.scheduling_experiment import check_schedule
from app.evaluation.workflow_audit import audit_timeline
from app.workflow.schemas import Workflow
from app.workflow.schedulers import DAGParallelScheduler
from app.workflow.workflow_executor import WorkflowExecutor

pytestmark = [pytest.mark.mysql, pytest.mark.skipif(os.getenv("RUN_MYSQL_TESTS") != "1", reason="set RUN_MYSQL_TESTS=1")]


class ObserverConnectionArgs(dict):
    def __repr__(self):
        return repr({**self, "password": "[REDACTED]"})


@pytest.fixture(scope="module")
def laboratory():
    password = secrets.token_hex(16)
    with isolated_mysql(observer_password=password) as db:
        yield db, ObserverConnectionArgs(host=db.host, port=db.port, user="observer", password=password,
                                         database=db.name, connect_timeout=3, read_timeout=3, write_timeout=3,
                                         autocommit=True)


def query(connection, sql, args=None):
    with connection.cursor() as cursor:
        cursor.execute(sql, args)
        return cursor.fetchall()


def live(connection, marker):
    return query(connection, "SELECT ID, STATE, INFO FROM information_schema.PROCESSLIST WHERE INFO LIKE %s",
                 (f"SELECT /* {marker}_%",))


def receipts(connection, marker):
    rows = query(connection, "SELECT thread_id, argument FROM mysql.general_log WHERE command_type='Query' "
                 "AND argument LIKE %s ORDER BY event_time", (f"SELECT /* {marker}_%",))
    return [(thread, sql.decode().split()[2]) for thread, sql in rows]


def evidence(marker, run, hits, samples):
    print("MYSQL_EVIDENCE", json.dumps(dict(
        marker=marker, calls=run.executor_calls, driver_calls=run.driver_calls, sent=run.submitted_sql_count,
        driver_server_confirmed=run.server_confirmed_count, unknown=run.unknown_send_count,
        executor_peak=run.peak_concurrency, mysql_samples=samples, general_log=hits,
        states={task_id: task.state for task_id, task in run.task_results.items()},
        io={key: task.execution.io.model_dump() for key, task in run.task_results.items() if task.execution},
    )), flush=True)


def graph(marker, specs):
    return Workflow.model_validate(dict(workflow_id=marker, tasks=[dict(
        task_id=key, sql=f"SELECT /* {marker}_{key} */ {sql}" if sql is not None else "DELETE FROM department",
        depends_on=parents, bindings={name: dict(source_task=parent, column=column)
                                     for name, (parent, column) in bindings.items()},
    ) for key, parents, sql, bindings in specs]))


@pytest.mark.parametrize("pause_before_send", [True, False])
def test_timeout_slot_uses_confirmed_server_cleanup(laboratory, monkeypatch, pause_before_send):
    db, access = laboratory
    marker = "late" if pause_before_send else "sent"
    entered_a, resume_a, retired_a, reached_b = Event(), Event(), Event(), Event()
    original = SSCursor.execute
    executor = SQLExecutor(db, 10)
    config = RunConfig(sql_timeout=0.7)
    flow = graph(marker, [("A", [], "id FROM department", {}), ("B", [], "id FROM department", {}),
                          ("D", ["A"], "4", {})])

    def tracked(cursor, sql, args=None):
        if pause_before_send and f"/* {marker}_A */" in sql:
            entered_a.set()
            try:
                assert resume_a.wait(5), "the workflow did not release its driver-boundary test gate"
                return original(cursor, sql, args)
            finally:
                retired_a.set()
        if f"/* {marker}_B */" in sql:
            reached_b.set()
        return original(cursor, sql, args)

    monkeypatch.setattr(SSCursor, "execute", tracked)
    samples = []
    with pymysql.connect(**access) as monitor, pymysql.connect(**access) as locker, ThreadPoolExecutor(1) as pool:
        query(locker, "LOCK TABLES department WRITE")
        pending = pool.submit(WorkflowExecutor(executor, config, scheduler=DAGParallelScheduler(1)).run, flow)
        try:
            if pause_before_send:
                assert entered_a.wait(3)
            deadline = monotonic() + 5
            while monotonic() < deadline:
                sample = live(monitor, marker)
                if sample:
                    samples.append([(thread, state, sql.split()[2]) for thread, state, sql in sample])
                if reached_b.is_set():
                    resume_a.set()
                if any(f"/* {marker}_B */" in sql for _, _, sql in sample):
                    if pause_before_send:
                        assert retired_a.wait(2)
                    # 锁仍持有，若 A 迟发，此时它应当与 B 同时停在服务器上。
                    for _ in range(4):
                        samples.append([(thread, state, sql.split()[2]) for thread, state, sql in live(monitor, marker)])
                        sleep(0.01)
                    break
                sleep(0.01)
        finally:
            resume_a.set()
            query(locker, "UNLOCK TABLES")
        run = pending.result(timeout=7)
        hits = receipts(monitor, marker)
        assert live(monitor, marker) == ()
    evidence(marker, run, hits, samples)
    assert audit_timeline(flow, run) and max(map(len, samples)) == 1
    assert [tag for _, tag in hits] == ([f"{marker}_B"] if pause_before_send else [f"{marker}_A", f"{marker}_B"])
    a, b, d = (run.task_results[key] for key in "ABD")
    assert a.feedback.error_type == "TIMEOUT" and a.execution.io.client_timeout
    assert a.execution.io.cleanup == "session_gone" and a.execution.io.cleanup_time_ms < 2100
    assert a.execution.io.worker_pending if pause_before_send else a.execution.io.submitted
    assert b.state == "SUCCESS" and d.state == "BLOCKED" and d.blocked_by == ["A"]
    assert run.executor_calls == run.driver_calls == 2 and run.submitted_sql_count == len(hits)


def test_real_mysql_overlap_and_session_cleanup(laboratory):
    db, access = laboratory
    marker = "overlap"
    flow = graph(marker, [(key, [], "id FROM department", {}) for key in "AB"])
    engine = WorkflowExecutor(SQLExecutor(db, 20), RunConfig(sql_timeout=4), scheduler=DAGParallelScheduler(2))
    with pymysql.connect(**access) as monitor, pymysql.connect(**access) as locker, ThreadPoolExecutor(1) as pool:
        query(locker, "LOCK TABLES department WRITE")
        pending = pool.submit(engine.run, flow)
        sample = ()
        try:
            deadline = monotonic() + 3
            while monotonic() < deadline:
                sample = live(monitor, marker)
                if len(sample) == 2:
                    break
                sleep(0.01)
        finally:
            query(locker, "UNLOCK TABLES")
        run = pending.result(timeout=7)
        hits = receipts(monitor, marker)
        session_ids = [task.execution.io.session_id for task in run.task_results.values()]
        assert not set(session_ids) & {row[0] for row in query(monitor, "SELECT ID FROM information_schema.PROCESSLIST")}
    evidence(marker, run, hits, [[(thread, state, sql.split()[2]) for thread, state, sql in sample]])
    assert len(sample) == len(hits) == run.peak_concurrency == 2
    assert run.final_status == "SUCCESS" and audit_timeline(flow, run)


def test_ascii_encoding_failure_does_not_count_as_submission(laboratory):
    db, access = laboratory
    ascii_executor = SQLExecutor(db.model_copy(update={"charset": "ascii"}), 10)
    flow = graph("encoding", [("A", [], "'中文' AS value", {}), ("B", ["A"], ":x", {"x": ("A", "value")})])
    config = RunConfig()
    run = WorkflowExecutor(SQLExecutor(db, 10), config, task_executors={"B": ascii_executor}).run(flow)
    solo = Orchestrator(ascii_executor.execute, config).run("SELECT /* encoding_single */ '中文'")
    with pymysql.connect(**access) as monitor:
        hits = receipts(monitor, "encoding")
    evidence("encoding", run, hits, [])
    assert [tag for _, tag in hits] == ["encoding_A"]
    assert run.executor_calls == run.driver_calls == 2 and run.submitted_sql_count == run.server_confirmed_count == 1
    b = run.task_results["B"]
    assert b.params == {"x": "中文"} and b.feedback.error_type == "TYPE_ERROR" and b.execution.io.send_status == "not_sent"
    assert solo.executor_calls == solo.driver_calls == 1 and solo.total_attempts == solo.unknown_send_count == 0
    assert solo.attempts[0].feedback.error_type == "TYPE_ERROR" and audit_timeline(flow, run)


def test_unconfirmed_cleanup_closes_workflow_admission(laboratory, monkeypatch):
    db, access = laboratory
    marker = "unconfirmed"
    monkeypatch.setattr(sql_executor, "terminate_and_confirm", lambda *args: False)
    executor = SQLExecutor(db, 5)
    flow = graph(marker, [("A", [], "id FROM department", {}), ("B", [], "1", {}), ("C", ["A"], "2", {})])
    engine = WorkflowExecutor(executor, RunConfig(sql_timeout=0.5), scheduler=DAGParallelScheduler(1))
    with pymysql.connect(**access) as monitor, pymysql.connect(**access) as locker:
        query(locker, "LOCK TABLES department WRITE")
        try:
            run = engine.run(flow)
        finally:
            query(locker, "UNLOCK TABLES")
        hits = receipts(monitor, marker)
    evidence(marker, run, hits, [])
    assert [tag for _, tag in hits] == ["unconfirmed_A"]
    assert run.task_results["A"].execution.io.cleanup == "unconfirmed"
    assert run.task_results["B"].failure_reason == "database_capacity_unconfirmed"
    assert run.task_results["C"].blocked_by == ["A"] and run.actual_order == ["A"] and audit_timeline(flow, run)


def test_data_mutation_changes_bound_fanout_and_join(laboratory):
    db, access = laboratory
    flow = graph("mutation", [
        ("A", [], "id AS value FROM department WHERE department_name='Engineering'", {}),
        ("B", ["A"], "COUNT(*) AS value FROM employee WHERE department_id=:dept", {"dept": ("A", "value")}),
        ("C", ["A"], ":dept + 5 AS value", {"dept": ("A", "value")}),
        ("J", ["B", "C"], ":count AS employees, :offset AS shifted", {"count": ("B", "value"), "offset": ("C", "value")}),
    ])
    engine = WorkflowExecutor(SQLExecutor(db, 20), RunConfig(), scheduler=DAGParallelScheduler(2))
    with pymysql.connect(**access) as admin:
        before = engine.run(flow)
        query(admin, "UPDATE department SET department_name=CASE id WHEN 1 THEN 'Research' WHEN 3 THEN 'Engineering' END WHERE id IN (1,3)")
        try:
            after = engine.run(flow)
            reference = query(admin, "SELECT (SELECT COUNT(*) FROM employee e WHERE e.department_id=d.id), d.id+5 "
                              "FROM department d WHERE d.department_name='Engineering'")
        finally:
            query(admin, "UPDATE department SET department_name=CASE id WHEN 1 THEN 'Engineering' WHEN 3 THEN 'Research' END WHERE id IN (1,3)")
        hits = receipts(admin, "mutation")
    assert both_audited(flow, before, after)
    assert before.task_results["B"].params == before.task_results["C"].params == {"dept": 1}
    assert after.task_results["B"].params == after.task_results["C"].params == {"dept": 3}
    left, right = [item.task_results["J"].execution.rows[0] for item in (before, after)]
    assert left == (2, 6) and right == reference[0] and left != right
    for run, group in zip((before, after), (hits[:4], hits[4:])):
        evidence("mutation", run, group, [])
        tags = [tag for _, tag in group]
        assert tags[0] == "mutation_A" and tags[-1] == "mutation_J" and set(tags[1:3]) == {"mutation_B", "mutation_C"}
    print("MUTATION_EVIDENCE", json.dumps({"before": left, "after": right, "reference": reference[0]}))


def both_audited(flow, *runs):
    return all(run.final_status == "SUCCESS" and audit_timeline(flow, run) for run in runs)


def test_mysql_native_types_and_reverse_time_attack(laboratory):
    db, _ = laboratory
    text = "O'Reilly\\中文 % :x"
    hexadecimal = text.encode().hex()
    bindings = {name: ("A", name) for name in ("n", "amount", "day", "message")}
    flow = graph("native", [
        ("A", [], "17 AS n, CAST('1234567890123456.7890' AS DECIMAL(20,4)) AS amount, "
         f"CAST('2020-02-29' AS DATE) AS day, CONVERT(X'{hexadecimal}' USING utf8mb4) AS message", {}),
        ("B", ["A"], ":n, CAST(:amount AS DECIMAL(20,4)), CAST(:day AS DATE), :message", bindings),
        ("C", ["B"], "1", {}),
    ])
    executor = SQLExecutor(db, 20)
    run = WorkflowExecutor(executor, RunConfig(), scheduler=DAGParallelScheduler(4)).run(flow)
    case = WorkflowCase.model_validate(dict(case_id="native", description="native round trip", workflow=flow, expected=dict(
        status="SUCCESS", states=dict.fromkeys("ABC", "SUCCESS"), planned_order=list("ABC"), actual_order=list("ABC"),
        submitted_sql_count=3, bindings={"B": dict(n=17, amount={"type": "decimal", "value": "1234567890123456.7890"},
                                                   day={"type": "date", "value": "2020-02-29"}, message=text)},
    )))
    row, _ = evaluate_case(case, run, executor, 5, check_schedule=check_schedule)
    assert row["passed"] and row["binding_matches"] == row["binding_total"] == 4
    assert run.task_results["B"].execution.rows == [(17, Decimal("1234567890123456.7890"), date(2020, 2, 29), text)]
    altered = run.model_copy(deep=True)
    altered.actual_order = altered.completion_order = list("CBA")
    swap = dict(zip("ABC", "CBA"))
    for event in altered.concurrency_events:
        event.task_id = swap[event.task_id]
    assert altered.state_transitions == run.state_transitions
    assert check_schedule(case, altered) == (False, True)


def test_unknown_write_outcome_has_separate_count(laboratory, monkeypatch):
    db, access = laboratory
    original = pymysql.connections.Connection._write_bytes

    def unobserved(connection, data):
        if getattr(connection, "target_writing", False):
            raise pymysql.OperationalError(2006, "injected socket outcome")
        return original(connection, data)

    monkeypatch.setattr(pymysql.connections.Connection, "_write_bytes", unobserved)
    flow = graph("uncertain", [("A", [], "1", {})])
    run = WorkflowExecutor(SQLExecutor(db, 5), RunConfig()).run(flow)
    with pymysql.connect(**access) as monitor:
        hits = receipts(monitor, "uncertain")
    evidence("uncertain", run, hits, [])
    assert audit_timeline(flow, run) and not hits
    assert run.executor_calls == run.driver_calls == run.unknown_send_count == 1
    assert run.submitted_sql_count == run.server_confirmed_count == 0
    assert run.task_results["A"].execution.io.cleanup == "session_gone"


def test_graph_rejection_and_local_prechecks_have_zero_target_receipts(laboratory):
    db, access = laboratory
    executor = SQLExecutor(db, 20)
    config = RunConfig()
    flow = graph("precheck", [("A", ["A"], "1", {})])
    run = WorkflowExecutor(executor, config).run(flow)
    parameter = executor.execute("SELECT /* precheck_param */ :missing", 2, params={"other": 1})
    unsafe = Orchestrator(executor.execute, config).run("SELECT /* precheck_unsafe */ 1; SELECT 2")
    with pymysql.connect(**access) as monitor:
        hits = receipts(monitor, "precheck")
    evidence("precheck", run, hits, [])
    assert audit_timeline(flow, run) is None and run.final_status == "INVALID"
    assert run.executor_calls == run.driver_calls == run.submitted_sql_count == 0 and not hits
    assert parameter.source == "validator" and parameter.stage == "validation" and not parameter.io.driver_entered
    assert unsafe.executor_calls == unsafe.driver_calls == unsafe.total_attempts == 0
    assert unsafe.attempts[0].feedback.stage == "validation"


def test_real_connection_and_query_failures_block_only_their_graph_branches(laboratory):
    db, access = laboratory
    flow = graph("multifail", [
        ("A", [], "wrong_column FROM department", {}), ("B", [], "1", {}), ("V", [], None, {}),
        ("J", ["A", "B", "V"], "1", {}), ("G", [], "COUNT(*) FROM department", {}),
    ])
    with experiment_executors(db, 10) as (regular, special):
        run = WorkflowExecutor(regular, RunConfig(), scheduler=DAGParallelScheduler(4),
                               task_executors={"B": special["connection"]}).run(flow)
    with pymysql.connect(**access) as monitor:
        hits = receipts(monitor, "multifail")
    evidence("multifail", run, hits, [])
    a, b, v, j, g = (run.task_results[key] for key in "ABVJG")
    assert (a.feedback.source, a.feedback.error_code) == ("mysql", 1054)
    assert (b.feedback.source, b.feedback.stage, b.feedback.error_code) == ("driver", "connection", 2003)
    assert v.feedback.stage == "validation" and v.feedback.source == "validator"
    assert j.blocked_by == ["A", "B", "V"] and g.state == "SUCCESS"
    assert set(tag for _, tag in hits) == {"multifail_A", "multifail_G"}
    assert audit_timeline(flow, run) and run.executor_calls == 4 and run.driver_calls == run.submitted_sql_count == 2


def test_agent_same_mysql_workflow_changes_decision_only_after_observed_data_changes(laboratory):
    from app.evaluation.agent_orchestration_experiment import checkpoint_audit
    from app.multi_agent.orchestrator import OrchestratorAgent
    from app.multi_agent.schemas import AgentWorkflow

    db, access = laboratory
    flow = graph("agent_gate", [
        ("A", [], "id AS value FROM department WHERE department_name='Engineering' ORDER BY id", {}),
        ("B", ["A"], "COUNT(*) FROM employee WHERE department_id=:x", {"x": ("A", "value")}),
    ])
    source = AgentWorkflow.model_validate(dict(workflow=flow, task_goal="统计唯一工程部门员工，输出必须为非负",
        checkpoints=["A"], contracts={"B": {"value_constraints": [{"column": "COUNT(*)", "operator": "range",
                                                                    "value": [0, 2147483647]}]}}))
    engine = WorkflowExecutor(SQLExecutor(db, 100), RunConfig(), scheduler=DAGParallelScheduler(2))
    agent = OrchestratorAgent(engine)
    with pymysql.connect(**access) as monitor:
        before = agent.run(source)
        query(monitor, "UPDATE department SET department_name='Engineering' WHERE id=2")
        try:
            after = agent.run(source)
        finally:
            query(monitor, "UPDATE department SET department_name='Operations' WHERE id=2")
        hits = receipts(monitor, "agent_gate")
    assert before.status == "COMPLETED" and before.workflow.task_results["B"].execution.rows == [(2,)]
    assert after.status == "PAUSED_FOR_REPLAN" and after.node_states["B"] in ("PENDING", "READY")
    assert before.facts["A"].row_count == 1 and after.facts["A"].row_count == 2
    assert after.facts["A"].execution_status == "SUCCESS" and after.replan.affected_task_ids == ["B"]
    assert [tag for _, tag in hits] == ["agent_gate_A", "agent_gate_B", "agent_gate_A"]
    assert checkpoint_audit(source, before) == checkpoint_audit(source, after) == (True, 0)
    assert audit_timeline(flow, before.workflow) and audit_timeline(flow, after.workflow, allow_paused=True)
    print("AGENT_MYSQL_EVIDENCE", json.dumps({"calls": [before.workflow.actual_order, after.workflow.actual_order],
          "upstream_rows": [1, 2], "status": [before.status, after.status], "server_receipts": hits}), flush=True)


def test_agent_preserves_real_mysql_parallel_overlap(laboratory):
    from app.multi_agent.orchestrator import OrchestratorAgent
    from app.multi_agent.schemas import AgentWorkflow

    db, access = laboratory
    marker = "agent_overlap"
    flow = graph(marker, [(key, [], "id FROM department", {}) for key in "AB"])
    source = AgentWorkflow.model_validate(dict(workflow=flow, task_goal="读取两个独立只读产物，ID 必须非空",
        checkpoints=["A"], contracts={key: {"value_constraints": [{"column": "id", "operator": "not_null"}]}
                                      for key in "AB"}))
    engine = WorkflowExecutor(SQLExecutor(db, 100), RunConfig(sql_timeout=4), scheduler=DAGParallelScheduler(2))
    with pymysql.connect(**access) as monitor, pymysql.connect(**access) as locker, ThreadPoolExecutor(1) as pool:
        query(locker, "LOCK TABLES department WRITE")
        pending = pool.submit(OrchestratorAgent(engine).run, source)
        try:
            deadline = monotonic() + 3
            while monotonic() < deadline:
                sample = live(monitor, marker)
                if len(sample) == 2:
                    break
                sleep(0.01)
        finally:
            query(locker, "UNLOCK TABLES")
        run = pending.result(timeout=7)
        hits = receipts(monitor, marker)
    assert run.status == "COMPLETED" and run.workflow.peak_concurrency == len(sample) == len(hits) == 2
    assert len({thread for thread, *_ in sample}) == 2 and audit_timeline(flow, run.workflow)
    print("AGENT_MYSQL_OVERLAP", json.dumps({"observed_peak": len(sample), "executor_peak": run.workflow.peak_concurrency,
                                            "server_receipts": hits}), flush=True)


def test_agent_cli_uses_mysql_and_writes_auditable_output(laboratory, monkeypatch, tmp_path, capsys):
    from app.cli import main
    from app.config import LLMConfig, Settings

    db, _ = laboratory
    log_root = tmp_path.parent / "e5-cli"
    monkeypatch.setattr(Settings, "load", lambda: Settings(db=db, run=RunConfig(), llm=LLMConfig(), log_dir=log_root))
    exit_code = main(["agent-workflow-run", "--workflow-id", "agent_008", "--agent-mode", "mock"])
    capture = capsys.readouterr()
    assert exit_code == 0, capture.err
    output = json.loads(capture.out)
    assert output["status"] == "COMPLETED" and output["facts"]["A"]["row_count"] == 1
    log_dir = log_root / "agent_workflow_runs" / output["run_id"]
    assert json.loads((log_dir / "run_metadata.json").read_text(encoding="utf-8"))["mode"] == "mock"
    assert (log_dir / "agent_messages.jsonl").exists() and (log_dir / "workflow_traces.jsonl").exists()
