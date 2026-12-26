from collections.abc import Mapping
from datetime import datetime, timezone
from functools import partial
from time import monotonic_ns
from typing import Protocol
from uuid import uuid4

from app.agent.feedback_analyzer import analyze
from app.config import RunConfig
from app.database.sql_executor import SQLExecutor
from app.schemas import ExecutionResult
from app.workflow.dependency_graph import InvalidWorkflow, topological_order
from app.workflow.parameter_resolver import BindingError, resolve_parameters
from app.workflow.schedulers import SerialScheduler
from app.workflow.schedulers.base import Invocation, Query, Scheduler, SchedulingError
from app.workflow.schemas import ConcurrencyEvent, StateTransition, TaskResult, TaskState, Workflow, WorkflowRunResult, WorkflowStatus
from app.workflow.state_manager import StateManager

TERMINAL = frozenset({TaskState.SUCCESS, TaskState.FAILED, TaskState.BLOCKED})


class WorkflowObserver(Protocol):
    """协调线程上的同步回调。终态回调返回 False 后停止接纳新任务。"""

    def transition(self, event: StateTransition) -> None: ...
    def terminal(self, task: TaskResult) -> bool: ...


class WorkflowExecutor:
    def __init__(
        self, executor: SQLExecutor, config: RunConfig, *, task_executors: Mapping[str, SQLExecutor] | None = None,
        scheduler: Scheduler | None = None,
    ):
        self.executor = executor
        self.config = config
        self.task_executors = dict(task_executors or {})
        self.scheduler = scheduler if scheduler is not None else SerialScheduler()

    def run(self, workflow: Workflow, *, observer: WorkflowObserver | None = None,
            run_id: str | None = None) -> WorkflowRunResult:
        started = monotonic_ns()
        run_id = run_id or str(uuid4())
        input_tasks = [(task.task_id, task.depends_on) for task in workflow.tasks]
        graph = {task.task_id: task.depends_on for task in workflow.tasks}
        try:
            order = topological_order(workflow)
        except InvalidWorkflow as exc:
            return WorkflowRunResult(
                workflow_id=workflow.workflow_id, run_id=run_id, final_status=WorkflowStatus.INVALID,
                total_tasks=len(workflow.tasks), dependency_graph=graph, input_tasks=input_tasks, origin_ns=started,
                total_time_ms=(monotonic_ns() - started) / 1e6, validation_error=str(exc),
                scheduling_strategy=self.scheduler.name, max_workers=self.scheduler.max_workers,
            )

        context = _RunContext(workflow, order, self.executor, self.task_executors, self.config.sql_timeout, observer)
        try:
            self.scheduler.schedule(graph, order, context)
            unfinished = set(context.states.states.values()) - TERMINAL
            if TaskState.RUNNING in unfinished or (unfinished and not context.paused):
                raise SchedulingError("Scheduler returned with unfinished tasks")
            if set(context.submission_order) != context.invocations.keys():
                raise SchedulingError("Scheduler returned with unaccounted executor calls")
            events = context.concurrency_events(started)
            peak = max((event.active_tasks for event in events), default=0)
            if peak > self.scheduler.max_workers:
                raise SchedulingError("Scheduler exceeded its concurrency limit")
        except Exception as exc:
            error = exc if isinstance(exc, SchedulingError) else SchedulingError(f"Scheduling failed ({type(exc).__name__})")
            error.state_transitions = context.states.history
            error.submission_order = context.submission_order
            error.concurrency_events = context.concurrency_events(started)
            if error is exc:
                raise
            raise error from exc
        states = context.states.states.values()
        successful = sum(state == TaskState.SUCCESS for state in states)
        status = WorkflowStatus.FAILED
        if successful:
            status = WorkflowStatus.SUCCESS if successful == len(order) else WorkflowStatus.PARTIAL_FAILURE
        if unfinished:
            status = WorkflowStatus.PAUSED

        io = [task.execution.io for task in context.records.values() if task.execution is not None]
        return WorkflowRunResult(
            workflow_id=workflow.workflow_id, run_id=run_id, final_status=status, total_tasks=len(order),
            successful_tasks=successful, failed_tasks=sum(state == TaskState.FAILED for state in states),
            blocked_tasks=sum(state == TaskState.BLOCKED for state in states),
            executor_calls=len(context.invocations),
            driver_calls=sum(item.driver_entered for item in io),
            server_confirmed_count=sum(item.send_status == "server_confirmed" for item in io),
            unknown_send_count=sum(item.send_status == "unknown" for item in io),
            cleanup_time_ms=sum(item.cleanup_time_ms for item in io),
            origin_ns=started, roots_ready_ns=context.roots_ready_ns, input_tasks=input_tasks,
            submitted_sql_count=sum(item.submitted for item in context.records.values()),
            total_time_ms=(monotonic_ns() - started) / 1e6,
            scheduling_strategy=self.scheduler.name, max_workers=self.scheduler.max_workers, peak_concurrency=peak,
            planned_order=order, submission_order=context.submission_order,
            actual_order=[event.task_id for event in events if event.phase == "started"],
            completion_order=[event.task_id for event in events if event.phase == "finished"],
            dependency_graph=graph, task_results=context.records,
            state_transitions=context.states.history, concurrency_events=events,
        )


class _RunContext:
    """每轮独立，只有协调线程修改图状态、绑定结果及事件。"""

    def __init__(
        self, workflow: Workflow, order: list[str], executor: SQLExecutor,
        task_executors: Mapping[str, SQLExecutor], timeout: float, observer: WorkflowObserver | None,
    ):
        self.tasks = {task.task_id: task for task in workflow.tasks}
        self.external_inputs = dict(workflow.external_inputs)
        self.states = StateManager(self.tasks)
        self.records = {
            key: TaskResult(task_id=key, sql=self.tasks[key].sql, depends_on=self.tasks[key].depends_on)
            for key in order
        }
        self.executor = executor
        self.task_executors = task_executors
        self.timeout = timeout
        self.observer = observer
        self.paused = False
        self.upstream: dict[str, ExecutionResult] = {}
        self.roots_ready_ns = monotonic_ns()
        self.published_ns: dict[str, int] = {}
        self.capacity_unconfirmed = False
        self.submission_order: list[str] = []
        self.invocations: dict[str, Invocation] = {}

    def _transition(self, task_id: str, state: TaskState, reason: str) -> datetime:
        event = self.states.transition(task_id, state, reason)
        self.records[task_id].state = state
        if state == TaskState.SUCCESS:
            self.published_ns[task_id] = event.monotonic_ns
        if self.observer is not None:
            self.observer.transition(event.model_copy())
        return event.timestamp

    def _finish(self, task_id: str, state: TaskState, reason: str) -> None:
        record = self.records[task_id]
        finished_at = self._transition(task_id, state, reason)
        if record.finished_time is None:
            record.finished_time = finished_at
        if self.observer is not None and not self.observer.terminal(record.model_copy(deep=True)):
            self.paused = True

    def ready(self, task_id: str) -> bool:
        task = self.tasks[task_id]
        record = self.records[task_id]
        if any(self.states.states[dependency] not in TERMINAL for dependency in task.depends_on):
            raise SchedulingError(f"Task considered before dependencies completed: {task_id}")
        blockers = [dependency for dependency in task.depends_on if self.states.states[dependency] != TaskState.SUCCESS]
        if blockers:
            record.blocked_by = blockers
            record.failure_reason = "upstream_not_successful"
            self._finish(task_id, TaskState.BLOCKED, record.failure_reason)
            return False
        record.dependency_ready_ns = max(
            (self.published_ns[parent] for parent in task.depends_on), default=self.roots_ready_ns,
        )
        record.ready_time = self._transition(task_id, TaskState.READY, "dependencies_satisfied")
        return True

    def prepare(self, task_id: str) -> Query | None:
        task = self.tasks[task_id]
        record = self.records[task_id]
        self._transition(task_id, TaskState.RUNNING, "preparing_query")
        if self.capacity_unconfirmed:
            record.failure_reason = "database_capacity_unconfirmed"
            self._finish(task_id, TaskState.FAILED, record.failure_reason)
            return None
        try:
            record.params = resolve_parameters(task, self.upstream, external_inputs=self.external_inputs)
        except BindingError as exc:
            record.failure_reason = exc.reason
            record.failure_detail = str(exc)
        except Exception as exc:
            record.failure_reason = "binding_internal_error"
            record.failure_detail = type(exc).__name__
        else:
            executor = self.task_executors.get(task_id, self.executor)
            # 传给工作线程的是独立参数副本，它不持有工作流记录。
            return partial(executor.execute, task.sql, self.timeout, params=dict(record.params) or None)

        self._finish(task_id, TaskState.FAILED, record.failure_reason)
        return None

    def submitted(self, task_id: str) -> None:
        record = self.records[task_id]
        if record.state != TaskState.RUNNING or record.submitted_time is not None:
            raise SchedulingError(f"Invalid executor submission: {task_id}")
        record.submitted_time = datetime.now(timezone.utc)
        record.submitted_ns = monotonic_ns()
        self.submission_order.append(task_id)

    def finished(self, task_id: str, invocation: Invocation) -> None:
        record = self.records[task_id]
        if record.submitted_time is None or task_id in self.invocations:
            raise SchedulingError(f"Invalid executor completion: {task_id}")
        self.invocations[task_id] = invocation
        record.started_time = invocation.started_at
        record.finished_time = invocation.finished_at
        record.started_ns = invocation.started_ns
        record.finished_ns = invocation.finished_ns
        record.waiting_time_ms = (invocation.started_ns - record.dependency_ready_ns) / 1e6
        result = invocation.result
        if result is None:
            record.failure_reason = "executor_internal_error"
            record.failure_detail = invocation.error_type
            record.execution_time_ms = (invocation.finished_ns - invocation.started_ns) / 1e6
            self._finish(task_id, TaskState.FAILED, record.failure_reason)
            return

        record.execution = result
        record.submitted = result.io.submitted
        record.execution_time_ms = result.execution_time_ms
        if result.io.cleanup == "unconfirmed":
            self.capacity_unconfirmed = True
        if result.io.internal_error_type:
            record.failure_reason = "executor_internal_error"
            record.failure_detail = result.io.internal_error_type
            self._finish(task_id, TaskState.FAILED, record.failure_reason)
            return
        record.feedback = analyze(result)
        if result.success:
            self.upstream[task_id] = result
            self._finish(task_id, TaskState.SUCCESS, "sql_succeeded")
        else:
            record.failure_reason = record.feedback.error_type.value.lower()
            self._finish(task_id, TaskState.FAILED, record.failure_reason)

    def concurrency_events(self, origin_ns: int) -> list[ConcurrencyEvent]:
        # 回放工作线程记录的执行器区间。相同单调时刻先处理结束事件。
        boundaries = [
            boundary
            for key, invocation in self.invocations.items()
            for boundary in (
                (invocation.started_ns, 1, key, invocation.started_at),
                (invocation.finished_ns, -1, key, invocation.finished_at),
            )
        ]
        active = 0
        events = []
        for instant, delta, key, timestamp in sorted(boundaries):
            active += delta
            events.append(ConcurrencyEvent(
                task_id=key, phase="started" if delta > 0 else "finished",
                timestamp=timestamp, elapsed_time_ms=(instant - origin_ns) / 1e6, active_tasks=active,
                monotonic_ns=instant,
            ))
        return events
