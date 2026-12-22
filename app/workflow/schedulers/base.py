from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from time import monotonic_ns
from typing import Protocol

from app.schemas import ExecutionResult
from app.workflow.schemas import ConcurrencyEvent, StateTransition

Query = Callable[[], ExecutionResult]


class SchedulingError(RuntimeError):
    """固定 DAG 的调度状态无法继续推进。"""

    def __init__(self, message: str):
        super().__init__(message)
        self.state_transitions: list[StateTransition] = []
        self.submission_order: list[str] = []
        self.concurrency_events: list[ConcurrencyEvent] = []


@dataclass(frozen=True)
class Invocation:
    started_ns: int
    finished_ns: int
    started_at: datetime
    finished_at: datetime
    result: ExecutionResult | None
    error_type: str | None


def invoke(query: Query) -> Invocation:
    started_at = datetime.now(timezone.utc)
    started_ns = monotonic_ns()
    result = None
    error_type = None
    try:
        value = query()
        if not isinstance(value, ExecutionResult):
            raise TypeError("SQL executor returned an invalid result")
        result = value
    except Exception as exc:
        # 异常消息可能携带凭据。节点保留异常类型和独立失败原因。
        error_type = type(exc).__name__
    finished_ns = max(monotonic_ns(), started_ns + 1)
    return Invocation(started_ns, finished_ns, started_at, datetime.now(timezone.utc), result, error_type)


class TaskHooks(Protocol):
    """由协调线程调用。工作线程只接收 prepare 返回的独立查询。"""

    @property
    def paused(self) -> bool: ...

    def ready(self, task_id: str) -> bool: ...
    def prepare(self, task_id: str) -> Query | None: ...
    def submitted(self, task_id: str) -> None: ...
    def finished(self, task_id: str, invocation: Invocation) -> None: ...


class Scheduler(Protocol):
    @property
    def name(self) -> str: ...

    @property
    def max_workers(self) -> int: ...

    def schedule(self, graph: Mapping[str, list[str]], order: list[str], hooks: TaskHooks) -> None: ...
