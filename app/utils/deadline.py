from collections.abc import Callable
from concurrent.futures import Future
from threading import Thread
from typing import TypeVar

T = TypeVar("T")


def start_background(operation: Callable[[], T]) -> Future[T]:
    future: Future[T] = Future()

    def invoke() -> None:
        try:
            future.set_result(operation())
        except BaseException as exc:
            future.set_exception(exc)

    Thread(target=invoke, daemon=True).start()
    return future


def run_bounded(operation: Callable[[], T], timeout: float) -> T:
    """仅限制等待。会产生数据库查询的调用须另外管理取消与容量。"""
    if timeout <= 0:
        raise TimeoutError("Operation budget exhausted")
    return start_background(operation).result(timeout=timeout)
