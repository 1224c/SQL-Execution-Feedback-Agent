from collections.abc import Mapping
from time import monotonic

from app.agent.feedback_analyzer import analyze
from app.config import RunConfig
from app.database.sql_executor import SQLExecutor
from app.schemas import ExecutionResult
from app.workflow.dependency_graph import InvalidWorkflow, topological_order
from app.workflow.parameter_resolver import BindingError, resolve_parameters
from app.workflow.schemas import TaskResult, TaskState, Workflow, WorkflowRunResult, WorkflowStatus
from app.workflow.state_manager import StateManager


class WorkflowExecutor:
    def __init__(
        self, executor: SQLExecutor, config: RunConfig, *, task_executors: Mapping[str, SQLExecutor] | None = None,
    ):
        self.executor = executor
        self.config = config
        self.task_executors = dict(task_executors or {})

    def run(self, workflow: Workflow) -> WorkflowRunResult:
        started = monotonic()
        graph = {task.task_id: task.depends_on for task in workflow.tasks}
        try:
            order = topological_order(workflow)
        except InvalidWorkflow as exc:
            return WorkflowRunResult(
                workflow_id=workflow.workflow_id, final_status=WorkflowStatus.INVALID,
                total_tasks=len(workflow.tasks), dependency_graph=graph,
                total_time_ms=(monotonic() - started) * 1000, validation_error=str(exc),
            )

        tasks = {task.task_id: task for task in workflow.tasks}
        states = StateManager(tasks)
        task_results = {}
        # 每次运行使用自己的结果存储，仅保存可供后续绑定的成功结果。
        upstream: dict[str, ExecutionResult] = {}
        actual_order = []
        for task_id in order:
            task = tasks[task_id]
            record = TaskResult(task_id=task_id, sql=task.sql, depends_on=task.depends_on)
            task_results[task_id] = record
            blockers = [dependency for dependency in task.depends_on if states.states[dependency] != TaskState.SUCCESS]
            if blockers:
                record.blocked_by = blockers
                record.failure_reason = "upstream_not_successful"
                record.state = TaskState.BLOCKED
                states.transition(task_id, record.state, record.failure_reason)
                continue

            states.transition(task_id, TaskState.READY, "dependencies_satisfied")
            states.transition(task_id, TaskState.RUNNING, "preparing_query")
            try:
                record.params = resolve_parameters(task, upstream)
            except BindingError as exc:
                record.state = TaskState.FAILED
                record.failure_reason = exc.reason
                record.failure_detail = str(exc)
                states.transition(task_id, record.state, exc.reason)
                continue

            executor = self.task_executors.get(task_id, self.executor)
            actual_order.append(task_id)
            result = executor.execute(task.sql, self.config.sql_timeout, params=record.params or None)
            record.execution = result
            record.feedback = analyze(result)
            record.submitted = result.stage == "execution"
            record.execution_time_ms = result.execution_time_ms
            if result.success:
                upstream[task_id] = result
                record.state = TaskState.SUCCESS
                states.transition(task_id, record.state, "sql_succeeded")
            else:
                record.state = TaskState.FAILED
                record.failure_reason = record.feedback.error_type.value.lower()
                states.transition(task_id, record.state, record.failure_reason)

        successful = sum(state == TaskState.SUCCESS for state in states.states.values())
        status = WorkflowStatus.FAILED
        if successful:
            status = WorkflowStatus.SUCCESS if successful == len(tasks) else WorkflowStatus.PARTIAL_FAILURE
        return WorkflowRunResult(
            workflow_id=workflow.workflow_id, final_status=status, total_tasks=len(tasks),
            successful_tasks=successful, failed_tasks=sum(state == TaskState.FAILED for state in states.states.values()),
            blocked_tasks=sum(state == TaskState.BLOCKED for state in states.states.values()),
            executor_calls=len(actual_order), submitted_sql_count=sum(item.submitted for item in task_results.values()),
            total_time_ms=(monotonic() - started) * 1000,
            planned_order=order, actual_order=actual_order, dependency_graph=graph,
            task_results=task_results, state_transitions=states.history,
        )
