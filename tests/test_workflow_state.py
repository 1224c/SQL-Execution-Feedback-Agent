import pytest

from app.workflow.schemas import TaskState as State
from app.workflow.state_manager import StateManager


@pytest.mark.parametrize("terminal", [State.SUCCESS, State.FAILED])
def test_full_state_history(terminal):
    manager = StateManager(["A"])
    for target in (State.READY, State.RUNNING, terminal):
        manager.transition("A", target, "test")
    assert manager.states["A"] == terminal
    assert [event.current for event in manager.history] == [State.PENDING, State.READY, State.RUNNING, terminal]
    assert [event.previous for event in manager.history] == [None, State.PENDING, State.READY, State.RUNNING]
    assert all(event.timestamp.tzinfo and event.reason for event in manager.history)
    with pytest.raises(ValueError, match="illegal transition"):
        manager.transition("A", State.READY, "duplicate")


def test_blocked_is_terminal_and_cannot_run():
    manager = StateManager(["A"])
    with pytest.raises(ValueError, match="illegal transition"):
        manager.transition("A", State.RUNNING, "skips ready")
    manager.transition("A", State.BLOCKED, "upstream_failed")
    with pytest.raises(ValueError, match="illegal transition"):
        manager.transition("A", State.READY, "terminal")
    assert manager.states["A"] == State.BLOCKED
