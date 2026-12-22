from collections import deque
from collections.abc import Mapping
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass
from heapq import heappop, heappush

from app.workflow.schedulers.base import Invocation, SchedulingError, TaskHooks, invoke


@dataclass(frozen=True)
class DAGParallelScheduler:
    max_workers: int = 4
    name = "dag_parallel"

    def __post_init__(self):
        if type(self.max_workers) is not int or self.max_workers < 1:
            raise ValueError("max_workers must be a positive integer")

    def schedule(self, graph: Mapping[str, list[str]], order: list[str], hooks: TaskHooks) -> None:
        positions = {task_id: index for index, task_id in enumerate(graph)}
        successors: dict[str, list[str]] = {task_id: [] for task_id in graph}
        unresolved = {task_id: len(dependencies) for task_id, dependencies in graph.items()}
        ready: list[tuple[int, str]] = []
        terminal: set[str] = set()
        for task_id, dependencies in graph.items():
            for upstream in dependencies:
                successors[upstream].append(task_id)
            if not dependencies:
                if not hooks.ready(task_id):
                    raise SchedulingError(f"Root task unexpectedly blocked: {task_id}")
                heappush(ready, (positions[task_id], task_id))

        def release(task_id: str) -> None:
            # 等所有直接前置进入终态再判断阻塞，以便完整记录多条失败边。
            pending = deque([task_id])
            while pending:
                parent = pending.popleft()
                if parent in terminal:
                    raise SchedulingError(f"Task completed twice: {parent}")
                terminal.add(parent)
                for child in successors[parent]:
                    unresolved[child] -= 1
                    if unresolved[child] == 0:
                        if hooks.ready(child):
                            heappush(ready, (positions[child], child))
                        else:
                            pending.append(child)

        running: dict[Future[Invocation], str] = {}
        with ThreadPoolExecutor(max_workers=self.max_workers, thread_name_prefix="sql-dag") as pool:
            while running or (ready and not hooks.paused):
                while ready and not hooks.paused and len(running) < self.max_workers:
                    _, task_id = heappop(ready)
                    query = hooks.prepare(task_id)
                    if query is None:
                        release(task_id)
                        continue
                    hooks.submitted(task_id)
                    running[pool.submit(invoke, query)] = task_id
                if not running:
                    continue
                done, _ = wait(running, return_when=FIRST_COMPLETED)
                finished = []
                for future in done:
                    task_id = running.pop(future)
                    try:
                        invocation = future.result()
                    except Exception as exc:
                        raise SchedulingError(f"Worker outcome unavailable for {task_id}: {type(exc).__name__}") from exc
                    finished.append((task_id, invocation))
                for task_id, result in sorted(finished, key=lambda item: (item[1].finished_ns, positions[item[0]])):
                    hooks.finished(task_id, result)
                    release(task_id)

        if not hooks.paused and len(terminal) != len(order):
            raise SchedulingError("DAG scheduling stopped with unfinished tasks")
