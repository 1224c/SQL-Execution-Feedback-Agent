from datetime import date, datetime
from decimal import Decimal
from math import isfinite

from app.multi_agent.schemas import Contract, GoalStatus, ValueCheck, ValueConstraint
from app.schemas import ExecutionResult

NATIVE_TYPES = {
    "integer": int, "decimal": Decimal, "float": float, "boolean": bool,
    "string": str, "date": date, "datetime": datetime,
}


def matches(value, constraint: ValueConstraint) -> bool:
    operand = constraint.value
    if constraint.operator == "not_null":
        return value is not None
    if constraint.operator == "eq":
        return type(value) is type(operand) and value == operand
    if constraint.operator == "in":
        return any(type(value) is type(item) and value == item for item in operand)
    if type(value) not in (int, float, Decimal):
        return False
    number = Decimal(str(value))
    return number.is_finite() and Decimal(str(operand[0])) <= number <= Decimal(str(operand[1]))


def check_contract(contract: Contract, result: ExecutionResult) -> tuple[list[str], list[ValueCheck], bool]:
    issues = []
    unknown = False
    columns = result.columns
    typed = contract.column_types.keys() | contract.nullable.keys()
    if not (set(contract.required_columns) | typed) <= set(columns):
        issues.append("required_columns_missing")
    if result.truncated and (contract.require_complete or contract.max_rows is not None):
        issues.append("result_truncated")
    if contract.min_rows is not None and len(result.rows) < contract.min_rows and not result.truncated:
        issues.append("too_few_rows")
    if contract.max_rows is not None and len(result.rows) > contract.max_rows:
        issues.append("too_many_rows")

    def values_for(column):
        if columns.count(column) != 1:
            return None
        position = columns.index(column)
        return [row[position] for row in result.rows]

    for column in sorted(typed):
        values = values_for(column)
        if values is None:
            issues.append(f"non_unique_typed_column:{column}")
            continue
        native = NATIVE_TYPES.get(contract.column_types.get(column))
        nullable = contract.nullable.get(column, False)
        if any(value is None and not nullable for value in values):
            issues.append(f"null_not_allowed:{column}")
        if native and any(value is not None and type(value) is not native for value in values):
            issues.append(f"column_type_mismatch:{column}")
        if native and not any(value is not None for value in values):
            unknown = True
        if result.truncated:
            unknown = True

    checks = []
    for index, constraint in enumerate(contract.value_constraints):
        values = values_for(constraint.column)
        complete = bool(values) and not result.truncated
        if values is None or any(not matches(value, constraint) for value in values):
            status = "VIOLATED"
            issues.append(f"value_constraint_failed:{index}:{constraint.column}")
        else:
            status = "SUPPORTED" if complete else "UNKNOWN"
        if status == "UNKNOWN":
            unknown = True
        checks.append(ValueCheck(index=index, column=constraint.column, operator=constraint.operator,
                                 status=status, complete=complete, source=result.source))
    return issues, checks, unknown


def goal_from_checks(checks: list[ValueCheck], *, prerequisites_met: bool) -> GoalStatus:
    if any(check.status == "VIOLATED" for check in checks):
        return "VIOLATED"
    if prerequisites_met and checks and all(check.status == "SUPPORTED" and check.complete for check in checks):
        return "SUPPORTED"
    return "UNKNOWN"


def numeric_scalar(value):
    """Only finite numeric evidence may be disclosed by an explicit contract opt-in."""
    if type(value) is int and value.bit_length() <= 64:
        return value
    if type(value) is float and isfinite(value):
        return value
    if type(value) is Decimal and value.is_finite() and len(str(value)) <= 80:
        return {"type": "decimal", "value": str(value)}
    return None
