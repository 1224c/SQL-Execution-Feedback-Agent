from heapq import heapify, heappop, heappush

from sqlglot.errors import SqlglotError

from app.database.parameters import PARAMETER_NAME, is_bindable_scalar, parameter_markers
from app.workflow.schemas import Workflow


class InvalidWorkflow(ValueError):
    pass


def topological_order(workflow: Workflow) -> list[str]:
    tasks = workflow.tasks
    positions = {task.task_id: index for index, task in enumerate(tasks)}
    if not tasks:
        raise InvalidWorkflow("workflow has no tasks")
    if len(positions) != len(tasks):
        raise InvalidWorkflow("duplicate task ID")

    successors: list[list[int]] = [[] for _ in tasks]
    indegrees = [len(task.depends_on) for task in tasks]
    for index, task in enumerate(tasks):
        dependencies = set(task.depends_on)
        if not task.task_id.strip() or len(dependencies) != indegrees[index]:
            raise InvalidWorkflow(f"{task.task_id}: invalid ID or duplicate dependency")
        if task.task_id in dependencies:
            raise InvalidWorkflow(f"{task.task_id}: self dependency")
        for upstream in task.depends_on:
            if upstream not in positions:
                raise InvalidWorkflow(f"{task.task_id}: unknown dependency {upstream}")
            successors[positions[upstream]].append(index)
        for name, binding in task.bindings.items():
            if PARAMETER_NAME.fullmatch(name) is None or not binding.column.strip():
                raise InvalidWorkflow(f"{task.task_id}: invalid binding {name}")
            if binding.source_task not in dependencies:
                raise InvalidWorkflow(f"{task.task_id}: binding {name} requires a declared dependency")
        if task.bindings.keys() & task.external_bindings.keys() or any(
            not PARAMETER_NAME.fullmatch(name) or key not in workflow.external_inputs
            or not is_bindable_scalar(workflow.external_inputs[key]) for name, key in task.external_bindings.items()
        ):
            raise InvalidWorkflow(f"{task.task_id}: invalid external binding")
        try:
            markers = parameter_markers(task.sql)
        except (SqlglotError, RecursionError):
            # 无法解析的 SQL 由节点校验记录，合法工作流中的独立节点仍可执行。
            continue
        if {name for _, _, name in markers} != task.bindings.keys() | task.external_bindings.keys():
            raise InvalidWorkflow(f"{task.task_id}: named placeholders and bindings differ")

    ready = [index for index, degree in enumerate(indegrees) if degree == 0]
    heapify(ready)
    order = []
    while ready:
        index = heappop(ready)
        order.append(tasks[index].task_id)
        for downstream in successors[index]:
            indegrees[downstream] -= 1
            if indegrees[downstream] == 0:
                heappush(ready, downstream)
    if len(order) != len(tasks):
        raise InvalidWorkflow("dependency cycle")
    return order
