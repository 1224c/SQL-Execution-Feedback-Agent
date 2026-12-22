from collections import Counter
from threading import Barrier, Event, Lock, current_thread

import pytest

from app.config import DatabaseConfig, RunConfig
from app.database.sql_executor import SQLExecutor
from app.schemas import ErrorType, ExecutionResult
from app.utils.deadline import run_bounded
from app.workflow.schedulers import DAGParallelScheduler, SerialScheduler, make_scheduler
from app.workflow.schedulers.base import SchedulingError
from app.workflow.schemas import Workflow
from app.workflow.workflow_executor import WorkflowExecutor


def workflow(edges, bindings=None):
    tasks = []
    for key, parents in edges:
        inputs = (bindings or {}).get(key, {})
        selection = ", ".join(f":{name}" for name in inputs) or "1"
        tasks.append({
            "task_id": key, "depends_on": parents, "sql": f"SELECT {selection} /* {key} */",
            "bindings": {name: {"source_task": source, "column": "value"} for name, source in inputs.items()},
        })
    return Workflow.model_validate({"workflow_id": "static-test", "tasks": tasks})


def success(value=1):
    return ExecutionResult(success=True, columns=["value"], rows=[(value,)])


class ControlledExecutor:
    def __init__(self, operations=None):
        self.operations = operations or {}
        self.calls = []
        self.active = 0
        self.peak = 0
        self.lock = Lock()

    def execute(self, sql, timeout, *, params=None):
        key = sql.rsplit("/* ", 1)[1].split(" ", 1)[0]
        with self.lock:
            self.calls.append((key, params))
            self.active += 1
            self.peak = max(self.active, self.peak)
        try:
            return self.operations[key](params) if key in self.operations else success()
        finally:
            with self.lock:
                self.active -= 1


def run(graph, backend, scheduler):
    return WorkflowExecutor(backend, RunConfig(), scheduler=scheduler).run(graph)


def overlap(run, first, second):
    event_order = [(event.task_id, event.phase) for event in run.concurrency_events]
    return all(
        event_order.index((task, "started")) < event_order.index((other, "finished"))
        for task, other in ((first, second), (second, first))
    )


@pytest.mark.parametrize("scheduler", [SerialScheduler(), DAGParallelScheduler(8)])
def test_single_node_uses_observed_concurrency(scheduler):
    result = run(workflow([("A", [])]), ControlledExecutor(), scheduler)
    assert result.final_status == "SUCCESS"
    assert result.peak_concurrency == 1
    assert result.submission_order == result.actual_order == result.completion_order == ["A"]
    task = result.task_results["A"]
    assert task.ready_time <= task.submitted_time <= task.started_time <= task.finished_time
    assert task.waiting_time_ms >= 0


def test_parallel_chain_has_peak_one_and_preserves_order():
    chain = workflow([("D", ["C"]), ("B", ["A"]), ("A", []), ("C", ["B"])])
    backend = ControlledExecutor()
    result = run(chain, backend, DAGParallelScheduler(8))
    assert result.final_status == "SUCCESS"
    assert result.planned_order == result.submission_order == result.actual_order == result.completion_order == ["A", "B", "C", "D"]
    assert list(result.task_results) == result.planned_order
    assert result.peak_concurrency == backend.peak == 1


@pytest.mark.parametrize("workers", [1, 2, 4, 8])
def test_independent_nodes_overlap_up_to_limit_and_run_once(workers):
    ids = [f"task{i}" for i in range(2 * workers)]
    barrier = Barrier(workers, timeout=4)

    def execute(params):
        barrier.wait()
        return success()

    backend = ControlledExecutor({key: execute for key in ids})
    result = run(workflow([(key, []) for key in ids]), backend, DAGParallelScheduler(workers))
    assert result.final_status == "SUCCESS"
    assert result.peak_concurrency == backend.peak == workers
    assert result.submission_order == ids
    assert Counter(key for key, _ in backend.calls) == Counter(ids)
    assert result.concurrency_events[-1].active_tasks == backend.active == 0


def test_ready_descendant_starts_while_slow_sibling_still_runs():
    sibling_started = Event()
    descendant_started = Event()

    def short_sibling(params):
        assert sibling_started.wait(4)
        assert params == {"x": 7}
        return success(8)

    def slow_sibling(params):
        assert params == {"x": 7}
        sibling_started.set()
        assert descendant_started.wait(4), "descendant did not start while sibling was in flight"
        return success(9)

    def descendant(params):
        assert params == {"x": 8}
        descendant_started.set()
        return success(10)

    graph = workflow([("A", []), ("C", ["A"]), ("B", ["A"]), ("D", ["B"])],
                     {"B": {"x": "A"}, "C": {"x": "A"}, "D": {"x": "B"}})
    backend = ControlledExecutor({"A": lambda _: success(7), "B": short_sibling, "C": slow_sibling, "D": descendant})
    result = run(graph, backend, DAGParallelScheduler(2))
    assert result.final_status == "SUCCESS"
    assert overlap(result, "B", "C") and overlap(result, "C", "D")
    assert result.submission_order == ["A", "C", "B", "D"]
    assert result.completion_order.index("B") < result.completion_order.index("C")
    assert result.peak_concurrency == 2


def test_join_waits_for_both_parent_results():
    barrier = Barrier(2, timeout=4)

    def first(_):
        barrier.wait()
        return success(3)

    def second(_):
        barrier.wait()
        return success(9)

    graph = workflow([("C", ["A", "B"]), ("A", []), ("B", [])], {"C": {"x": "A", "y": "B"}})
    backend = ControlledExecutor({"A": first, "B": second})
    result = run(graph, backend, DAGParallelScheduler(2))
    assert result.final_status == "SUCCESS"
    assert result.submission_order == ["A", "B", "C"]
    assert dict(backend.calls)["C"] == {"x": 3, "y": 9}
    events = [(entry.task_id, entry.phase) for entry in result.concurrency_events]
    assert all(events.index((parent, "finished")) < events.index(("C", "started")) for parent in ("A", "B"))


def test_multiple_failures_block_only_dependents_and_keep_all_blockers():
    failed_together = Barrier(2, timeout=4)

    def middle(_):
        failed_together.wait()
        return ExecutionResult(success=False, source="mysql", error_code=1054)

    def independent(_):
        failed_together.wait()
        return ExecutionResult(success=False, stage="connection", source="driver", error_code=2003)

    backend = ControlledExecutor({
        "B": middle, "X": independent,
        "L": lambda _: ExecutionResult(success=False, source="mysql", error_code=1064),
        "R": lambda _: ExecutionResult(success=False, stage="validation", source="validator",
                                       error_type=ErrorType.SAFETY_ERROR),
    })
    graph = workflow([
        ("A", []), ("B", ["A"]), ("C", ["A"]), ("D", ["B"]), ("E", ["D", "C"]), ("X", []),
        ("Y", ["B", "X", "C"]), ("L", ["C"]), ("R", []), ("S", ["R"]), ("I", []),
    ])
    result = run(graph, backend, DAGParallelScheduler(4))
    assert result.final_status == "PARTIAL_FAILURE"
    assert result.task_results["D"].blocked_by == ["B"]
    assert result.task_results["E"].blocked_by == ["D"]
    assert result.task_results["Y"].blocked_by == ["B", "X"]
    assert result.task_results["S"].blocked_by == ["R"]
    assert result.task_results["L"].feedback.error_code == 1064
    assert result.task_results["X"].feedback.stage == "connection"
    assert result.task_results["R"].feedback.stage == "validation"
    assert result.task_results["C"].state == result.task_results["I"].state == "SUCCESS"
    assert set(result.actual_order) == {"A", "B", "C", "I", "L", "R", "X"}
    assert result.executor_calls == 7 and result.submitted_sql_count == 5


def test_binding_failure_is_local_and_run_data_is_isolated():
    graph = workflow([("A", []), ("B", ["A"]), ("C", ["B"]), ("I", [])], {"B": {"x": "A"}})
    backend = ControlledExecutor({"A": lambda _: ExecutionResult(success=True, columns=["value"])})
    executor = WorkflowExecutor(backend, RunConfig(), scheduler=DAGParallelScheduler(4))
    first = executor.run(graph)
    assert first.task_results["A"].state == "SUCCESS"
    assert first.task_results["B"].failure_reason == "binding_empty_result"
    assert first.task_results["B"].feedback is None and not first.task_results["B"].submitted
    assert first.task_results["C"].state == "BLOCKED"
    assert set(first.actual_order) == {"A", "I"}
    backend.operations["A"] = lambda _: success(12)
    second = executor.run(graph)
    assert second.final_status == "SUCCESS" and second.run_id != first.run_id
    assert second.task_results["B"].params == {"x": 12}
    assert first.task_results["B"].params == {}


@pytest.mark.parametrize("edges", [
    [], [("A", ["B"]), ("B", ["A"])], [("A", ["UNKNOWN"])], [("A", []), ("A", [])],
])
def test_invalid_graph_never_starts_workers(edges):
    backend = ControlledExecutor()
    result = run(workflow(edges), backend, DAGParallelScheduler(4))
    assert result.final_status == "INVALID"
    assert not result.actual_order and not result.concurrency_events and not backend.calls


@pytest.mark.parametrize("limit", [0, -1, 1.5, True])
def test_worker_limit_rejects_invalid_values(limit):
    with pytest.raises(ValueError, match="positive integer"):
        DAGParallelScheduler(limit)


def test_serial_requires_one_worker():
    with pytest.raises(ValueError, match="requires max_workers=1"):
        make_scheduler("serial", 2)


def test_worker_exception_produces_local_failure_and_pool_joins():
    threads = []

    def broken(_):
        threads.append(current_thread())
        raise RuntimeError("private details omitted")

    graph = workflow([("A", []), ("B", ["A"]), ("I", [])])
    result = run(graph, ControlledExecutor({"A": broken}), DAGParallelScheduler(2))
    failed = result.task_results["A"]
    assert failed.failure_reason == "executor_internal_error" and failed.failure_detail == "RuntimeError"
    assert failed.feedback is None and failed.execution is None and not failed.submitted
    assert result.task_results["B"].state == "BLOCKED" and result.task_results["I"].state == "SUCCESS"
    assert not threads[0].is_alive()


def test_inconsistent_scheduler_reports_error():
    class IncompleteScheduler(SerialScheduler):
        def schedule(self, graph, order, hooks):
            pass

    with pytest.raises(SchedulingError, match="unfinished tasks"):
        run(workflow([("A", [])]), ControlledExecutor(), IncompleteScheduler())


def test_unexpected_sql_backend_error_is_not_database_feedback(monkeypatch):
    def broken(*args):
        raise RuntimeError("database adapter bug")

    monkeypatch.setattr(SQLExecutor, "_execute", broken)
    result = run(workflow([("A", []), ("B", ["A"])]), SQLExecutor(DatabaseConfig(), 1), DAGParallelScheduler(2))
    assert result.task_results["A"].failure_reason == "executor_internal_error"
    assert result.task_results["A"].feedback is None
    assert result.task_results["A"].failure_detail == "RuntimeError"
    assert result.task_results["B"].state == "BLOCKED"
    assert result.submitted_sql_count == 0


def test_client_timeout_can_leave_a_background_thread_after_slot_is_released():
    started = Event()
    release = Event()
    retired = Event()

    def background():
        started.set()
        release.wait(4)
        retired.set()

    def timed_out(_):
        try:
            run_bounded(background, 0.1)
        except TimeoutError:
            return ExecutionResult(success=False, source="client", error_type=ErrorType.TIMEOUT)
        raise AssertionError("expected the caller to stop waiting")

    def next_query(_):
        assert started.wait(2) and not retired.is_set()
        return success()

    try:
        backend = ControlledExecutor({"A": timed_out, "B": next_query})
        result = run(workflow([("A", []), ("B", [])]), backend, DAGParallelScheduler(1))
        assert result.peak_concurrency == 1 and result.actual_order == ["A", "B"]
        assert result.task_results["A"].feedback.error_type == ErrorType.TIMEOUT
        assert result.task_results["B"].state == "SUCCESS"
    finally:
        release.set()
    assert retired.wait(2)
