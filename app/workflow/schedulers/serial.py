from collections.abc import Mapping

from app.workflow.schedulers.base import TaskHooks, invoke


class SerialScheduler:
    name = "serial"
    max_workers = 1

    def schedule(self, graph: Mapping[str, list[str]], order: list[str], hooks: TaskHooks) -> None:
        for task_id in order:
            if hooks.paused:
                break
            if hooks.ready(task_id) and (query := hooks.prepare(task_id)) is not None:
                hooks.submitted(task_id)
                hooks.finished(task_id, invoke(query))
