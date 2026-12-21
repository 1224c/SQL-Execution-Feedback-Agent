import pytest

from app.workflow.dependency_graph import InvalidWorkflow, topological_order
from app.workflow.schemas import ParameterBinding, SQLTask, Workflow


def workflow(*edges):
    return Workflow(workflow_id="test", tasks=[
        SQLTask(task_id=task_id, sql="SELECT 1", depends_on=dependencies) for task_id, dependencies in edges
    ])


@pytest.mark.parametrize(("edges", "expected"), [
    ([("B", []), ("A", []), ("C", [])], ["B", "A", "C"]),
    ([("C", ["B"]), ("B", ["A"]), ("A", [])], ["A", "B", "C"]),
    ([("B", ["A"]), ("C", ["A"]), ("A", []), ("D", [])], ["A", "B", "C", "D"]),
    ([("C", ["A", "B"]), ("B", []), ("D", []), ("A", [])], ["B", "D", "A", "C"]),
])
def test_stable_topological_order(edges, expected):
    assert topological_order(workflow(*edges)) == expected


@pytest.mark.parametrize(("edges", "error"), [
    ([], "no tasks"),
    ([("A", []), ("A", [])], "duplicate task ID"),
    ([("A", ["X"])], "unknown dependency"),
    ([("A", ["A"])], "self dependency"),
    ([("A", ["B"]), ("B", ["A"]), ("I", [])], "dependency cycle"),
    ([("C", ["A", "A"]), ("A", [])], "duplicate dependency"),
])
def test_invalid_graph(edges, error):
    with pytest.raises(InvalidWorkflow, match=error):
        topological_order(workflow(*edges))


def test_require_explicit_upstream_and_matching_parameter_name():
    graph = workflow(("A", []), ("B", ["A"]), ("C", ["B"]))
    downstream = graph.tasks[-1]
    downstream.sql = "SELECT :item"
    downstream.bindings = {"item": ParameterBinding(source_task="A", column="value")}
    with pytest.raises(InvalidWorkflow, match="declared dependency"):
        topological_order(graph)
    downstream.bindings["item"].source_task = "B"
    assert topological_order(graph) == ["A", "B", "C"]
    downstream.sql = "SELECT :other"
    with pytest.raises(InvalidWorkflow, match="placeholders"):
        topological_order(graph)
