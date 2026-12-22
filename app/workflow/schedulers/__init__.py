from app.workflow.schedulers.base import Scheduler
from app.workflow.schedulers.dag_parallel import DAGParallelScheduler
from app.workflow.schedulers.serial import SerialScheduler

SCHEDULER_NAMES = ("serial", "dag_parallel")


def make_scheduler(name: str, max_workers: int | None = None) -> Scheduler:
    if name == "dag_parallel":
        return DAGParallelScheduler(4 if max_workers is None else max_workers)
    if name == "serial":
        if max_workers is not None and (type(max_workers) is not int or max_workers != 1):
            raise ValueError("serial scheduler requires max_workers=1")
        return SerialScheduler()
    raise ValueError(f"unknown scheduler: {name}")
