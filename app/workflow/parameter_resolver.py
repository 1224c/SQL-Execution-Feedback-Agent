from collections.abc import Mapping
from typing import Any

from app.database.parameters import is_bindable_scalar
from app.schemas import ExecutionResult
from app.workflow.schemas import SQLTask


class BindingError(ValueError):
    def __init__(self, reason: str, parameter: str):
        super().__init__(f"{parameter}: {reason}")
        self.reason = reason


def resolve_parameters(task: SQLTask, results: Mapping[str, ExecutionResult]) -> dict[str, Any]:
    params = {}
    for name, binding in task.bindings.items():
        result = results.get(binding.source_task)
        if result is None or not result.success:
            raise BindingError("binding_source_unavailable", name)
        if result.truncated:
            raise BindingError("binding_truncated_result", name)
        if not result.rows:
            raise BindingError("binding_empty_result", name)
        if len(result.rows) != 1:
            raise BindingError("binding_multiple_rows", name)
        if binding.column not in result.columns:
            raise BindingError("binding_missing_column", name)
        if result.columns.count(binding.column) != 1:
            raise BindingError("binding_ambiguous_column", name)
        value = result.rows[0][result.columns.index(binding.column)]
        if value is None:
            raise BindingError("binding_null_value", name)
        if not is_bindable_scalar(value):
            raise BindingError("binding_unsupported_value", name)
        params[name] = value
    return params
