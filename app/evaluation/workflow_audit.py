from math import isclose

from app.workflow.schemas import TaskState as S, Workflow, WorkflowRunResult, WorkflowStatus


def audit_timeline(workflow: Workflow, run: WorkflowRunResult, *, allow_paused: bool = False) -> bool | None:
    """使用同源单调时钟，将调度事件、调用区间和结果发布逐节点关联。"""
    inputs = [(task.task_id, task.depends_on) for task in workflow.tasks]
    graph = dict(inputs)
    if run.dependency_graph != graph or run.input_tasks != inputs or run.total_tasks != len(inputs):
        return False
    if run.final_status == WorkflowStatus.INVALID:
        return False if any((run.executor_calls, run.driver_calls, run.submitted_sql_count,
                            run.server_confirmed_count, run.unknown_send_count, run.state_transitions,
                            run.concurrency_events, run.peak_concurrency, run.task_results, run.planned_order,
                            run.actual_order, run.completion_order, run.submission_order,
                            run.successful_tasks, run.failed_tasks, run.blocked_tasks)) else None
    if run.origin_ns is None or run.roots_ready_ns is None or run.task_results.keys() != graph.keys():
        return False
    paused = run.final_status == WorkflowStatus.PAUSED
    pending = (S.PENDING, S.READY)
    if paused and (not allow_paused or all(task.state not in pending for task in run.task_results.values())):
        return False

    transitions = {key: [] for key in graph}
    last = run.origin_ns
    for event in run.state_transitions:
        if event.task_id not in transitions or event.monotonic_ns is None or event.monotonic_ns < last:
            return False
        history = transitions[event.task_id]
        if event.previous != (history[-1].current if history else None):
            return False
        history.append(event)
        last = event.monotonic_ns

    called = {}
    ios = []
    for key, task in run.task_results.items():
        if task.task_id != key or task.depends_on != graph[key]:
            return False
        history = transitions[key]
        if task.state in pending:
            path = [S.PENDING] if task.state == S.PENDING else [S.PENDING, S.READY]
            if not paused or [event.current for event in history] != path or task.blocked_by or task.submitted or any(
                value is not None for value in (task.execution, task.feedback, task.submitted_ns, task.started_ns,
                                                 task.finished_ns, task.submitted_time, task.started_time, task.finished_time)
            ):
                return False
            if task.state == S.READY and any(
                not transitions.get(parent) or transitions[parent][-1].current != S.SUCCESS
                or transitions[parent][-1].monotonic_ns > history[-1].monotonic_ns for parent in graph[key]
            ):
                return False
            continue
        if task.state not in (S.SUCCESS, S.FAILED, S.BLOCKED):
            return False
        path = [S.PENDING, S.BLOCKED] if task.state == S.BLOCKED else [S.PENDING, S.READY, S.RUNNING, task.state]
        if [event.current for event in history] != path:
            return False
        parents = [transitions[parent] for parent in graph[key] if parent in transitions]
        if len(parents) != len(graph[key]) or any(
            not parent or parent[-1].current not in (S.SUCCESS, S.FAILED, S.BLOCKED)
            or parent[-1].monotonic_ns > history[1].monotonic_ns for parent in parents
        ):
            return False
        blockers = [parent[-1].task_id for parent in parents if parent[-1].current != S.SUCCESS]
        if task.blocked_by != blockers or bool(blockers) != (task.state == S.BLOCKED):
            return False
        io = task.execution.io if task.execution is not None else None
        if task.submitted != (io.submitted if io else False):
            return False
        if io:
            ios.append(io)
        if blockers:
            if task.failure_reason != "upstream_not_successful" or task.dependency_ready_ns is not None:
                return False
        else:
            ready = max((parent[-1].monotonic_ns for parent in parents), default=run.roots_ready_ns)
            if not run.origin_ns <= ready == task.dependency_ready_ns <= history[1].monotonic_ns:
                return False
        if task.submitted_ns is None:
            if task.state == S.SUCCESS or io or any(value is not None for value in (
                task.started_ns, task.finished_ns, task.submitted_time, task.started_time, task.waiting_time_ms,
            )):
                return False
            continue
        if blockers or None in (task.started_ns, task.finished_ns, task.waiting_time_ms, task.submitted_time):
            return False
        if not history[2].monotonic_ns <= task.submitted_ns <= task.started_ns < task.finished_ns <= history[-1].monotonic_ns:
            return False
        if not isclose(task.waiting_time_ms, (task.started_ns - task.dependency_ready_ns) / 1e6, abs_tol=1e-9):
            return False
        if task.state == S.SUCCESS and (task.execution is None or not task.execution.success):
            return False
        called[key] = task

    boundaries = sorted(boundary for key, task in called.items() for boundary in (
        (task.started_ns, 1, key, task.started_time), (task.finished_ns, -1, key, task.finished_time),
    ))
    if len(boundaries) != len(run.concurrency_events):
        return False
    active = peak = 0
    starts, finishes = [], []
    for (instant, delta, key, timestamp), event in zip(boundaries, run.concurrency_events):
        active += delta
        peak = max(peak, active)
        phase = "started" if delta == 1 else "finished"
        if (event.monotonic_ns, event.task_id, event.phase, event.timestamp, event.active_tasks) != (
            instant, key, phase, timestamp, active,
        ) or not isclose(event.elapsed_time_ms, (instant - run.origin_ns) / 1e6, abs_tol=1e-9):
            return False
        (starts if delta == 1 else finishes).append(key)
    submitted = sorted(called, key=lambda key: called[key].submitted_ns)
    states = [task.state for task in run.task_results.values()]
    return (
        starts == run.actual_order and finishes == run.completion_order and submitted == run.submission_order
        and run.peak_concurrency == peak <= run.max_workers and (run.scheduling_strategy != "serial" or peak <= 1)
        and run.executor_calls == len(called) and run.submitted_sql_count == sum(io.submitted for io in ios)
        and run.driver_calls == sum(io.driver_entered for io in ios)
        and run.server_confirmed_count == sum(io.send_status == "server_confirmed" for io in ios)
        and run.unknown_send_count == sum(io.send_status == "unknown" for io in ios)
        and run.successful_tasks == states.count(S.SUCCESS) and run.failed_tasks == states.count(S.FAILED)
        and run.blocked_tasks == states.count(S.BLOCKED)
    )
