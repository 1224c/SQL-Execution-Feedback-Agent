from datetime import date
from decimal import Decimal

import pytest

from app.database.parameters import driver_query
from app.database.sql_validator import validate_sql
from app.schemas import ExecutionResult
from app.workflow.parameter_resolver import BindingError, resolve_parameters
from app.workflow.schemas import ParameterBinding, SQLTask


def bind_task(**sources):
    return SQLTask(task_id="B", sql="SELECT 1", depends_on=list(sources.values()), bindings={
        parameter: ParameterBinding(source_task=task_id, column="value") for parameter, task_id in sources.items()
    })


def test_resolve_native_scalar_values_from_multiple_sources():
    expected = {"employee": 1, "price": Decimal("12.50"), "day": date(2025, 1, 2), "label": "O'Reilly"}
    inputs = {key: ExecutionResult(success=True, columns=["value"], rows=[(value,)]) for key, value in expected.items()}
    assert resolve_parameters(bind_task(**{key: key for key in inputs}), inputs) == expected


@pytest.mark.parametrize(("columns", "rows", "truncated", "reason"), [
    (["else"], [(1,)], False, "binding_missing_column"),
    (["value", "value"], [(1, 2)], False, "binding_ambiguous_column"),
    (["value"], [], False, "binding_empty_result"),
    (["value"], [(1,), (2,)], False, "binding_multiple_rows"),
    (["value"], [(1,)], True, "binding_truncated_result"),
    (["value"], [(None,)], False, "binding_null_value"),
    (["value"], [(float("inf"),)], False, "binding_unsupported_value"),
])
def test_invalid_upstream_results(columns, rows, truncated, reason):
    with pytest.raises(BindingError, match=reason):
        resolve_parameters(bind_task(x="A"), {"A": ExecutionResult(
            success=True, columns=columns, rows=rows, truncated=truncated,
        )})


def test_bound_values_remain_separate_from_template():
    sql = "SELECT ':x 50%' AS literal, :x, :x /* :x 10% */"
    values = {"x": "O'Reilly \\ 中文 50%"}
    validation = validate_sql(sql, parameter_names=set(values))
    assert validation.error is None
    rendered, ordered = driver_query(sql, validation.markers, values)
    assert rendered == "SELECT ':x 50%%' AS literal, %s, %s /* :x 10%% */"
    assert ordered == (values["x"], values["x"])


@pytest.mark.parametrize("sql", [
    "SELECT id FROM :x",
    "SELECT 1 AS :x",
    "SELECT e.:x FROM employee e",
    "SELECT 1 FROM employee PARTITION (:x)",
    "SELECT 1 FROM employee ORDER BY :x",
    "SELECT 1 FROM employee GROUP BY (:x)",
    "SELECT id FROM employee WHERE id=:x; SELECT 2",
    "SELECT id FROM employee WHERE id=?",
    "SELECT :other",
    "SELECT : x",
])
def test_placeholder_can_only_supply_a_scalar_value(sql):
    assert validate_sql(sql, parameter_names={"x"}).error is not None
