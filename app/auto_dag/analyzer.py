from collections import Counter
from dataclasses import dataclass
import re

from pydantic import BaseModel, Field
from sqlglot import exp

from app.auto_dag.schemas import Finding, PlanningRequest, Source
from app.database.parameters import NATIVE_TYPES, is_bindable_scalar
from app.database.sql_validator import validate_sql


class QueryShape(BaseModel):
    task_id: str
    sql_type: str
    tables: list[str] = Field(default_factory=list)
    columns: list[str] = Field(default_factory=list)
    output_columns: list[str] = Field(default_factory=list)
    aliases: list[str] = Field(default_factory=list)
    placeholders: list[str] = Field(default_factory=list)
    output_types: dict[str, str] = Field(default_factory=dict)
    output_type_sources: dict[str, str] = Field(default_factory=dict)
    template: str | None = Field(default=None, exclude=True)
    aggregate: bool = False
    unknown: list[str] = Field(default_factory=list)


class Candidate(BaseModel):
    source: Source
    basis: list[str]
    strength: int


@dataclass(frozen=True)
class Analysis:
    shapes: dict[str, QueryShape]
    candidates: dict[tuple[str, str], list[Candidate]]
    issues: list[Finding]

    def summary(self) -> dict:
        return {"queries": {key: shape.model_dump() for key, shape in self.shapes.items()},
                "parameters": [{"task_id": task, "parameter": name, "status":
                                "UNKNOWN" if not choices else "MULTIPLE" if len(choices) > 1 else "CANDIDATE",
                                "candidates": [candidate.model_dump() for candidate in choices]}
                               for (task, name), choices in self.candidates.items()],
                "issues": [item.model_dump() for item in self.issues], "metadata_accesses": 0}


def shape(task, database, metadata) -> tuple[QueryShape, list[Finding]]:
    validated = validate_sql(task.sql, database, parameter_names=set(task.inputs))
    if validated.error:
        return QueryShape(task_id=task.task_id, sql_type="UNKNOWN", unknown=["unsafe_or_unverifiable_sql"]), [
            Finding(code="unsafe_or_unverifiable_sql", task_id=task.task_id)]
    query = validated.expression
    ctes = {cte.alias for cte in query.find_all(exp.CTE)}
    table_nodes = [table for table in query.find_all(exp.Table) if table.db or table.name not in ctes]
    tables = sorted({table.name for table in table_nodes})
    columns = sorted({column.sql(dialect="mysql") for column in query.find_all(exp.Column)})
    projections = query.selects
    names = [node.alias if node.alias else node.name if isinstance(node, exp.Column) and not node.is_star else ""
             for node in projections]
    counts = Counter(name for name in names if name)
    output_types = {name: port.type for name, port in task.outputs.items() if counts[name] == 1}
    type_sources = dict.fromkeys(output_types, "declared")
    if isinstance(query, exp.Select) and not tuple(query.find_all(exp.Subquery, exp.CTE)):
        for name, node in zip(names, projections, strict=True):
            if not name or counts[name] != 1 or name in output_types:
                continue
            value = node.this if isinstance(node, exp.Alias) else node
            if isinstance(value, exp.Count):
                output_types[name] = "integer"
                type_sources[name] = "count"
            elif (isinstance(value, exp.Column) and len(table_nodes) == 1
                  and (not value.table or value.table == table_nodes[0].alias_or_name)
                  and value.name in metadata.get(tables[0], {})):
                output_types[name] = metadata[tables[0]][value.name]
                type_sources[name] = "supplied_schema"
    unknown = ["unnamed_or_wildcard_projection"] if not all(names) else []
    unknown.extend(f"output_type:{name}" for name in counts if name not in output_types)
    issues = [Finding(code="unverified_output_column", task_id=task.task_id, parameter=name)
              for name in task.outputs if counts[name] != 1]
    required = (set(task.contract.required_columns) | task.contract.column_types.keys() | task.contract.nullable.keys()
                | {condition.column for condition in task.contract.value_constraints})
    issues.extend(Finding(code="unverified_contract_column", task_id=task.task_id, parameter=name)
                  for name in sorted(required - task.outputs.keys()) if counts[name] != 1)
    masked = query.transform(lambda node: exp.Placeholder() if isinstance(node, (exp.Literal, exp.HexString, exp.BitString)) else node)
    return QueryShape(task_id=task.task_id, sql_type=query.key.upper(), tables=tables, columns=columns,
                      output_columns=list(counts.elements()), aliases=[node.alias for node in projections if node.alias],
                      placeholders=[name for _, _, name in validated.markers], output_types=output_types,
                      output_type_sources=type_sources, template=masked.sql(dialect="mysql", comments=False),
                      aggregate=query.find(exp.AggFunc) is not None, unknown=unknown), issues


def name_parts(name: str) -> set[str]:
    synonyms = {"dept": "department", "key": "id", "identifier": "id"}
    return {synonyms.get(piece, piece) for piece in re.findall(r"[a-z0-9]+", name.casefold())}


def matching_basis(name, port, column, output, from_schema):
    basis = ["compatible_type"]
    strength = 0
    if port.description and output and output.description and port.description.strip().casefold() == output.description.strip().casefold():
        basis.append("matching_port_descriptions")
        strength += 12
    if name.casefold() == column.casefold():
        basis.append("same_identifier")
        strength += 8
    elif len(name_parts(name)) >= 2 and name_parts(name) == name_parts(column):
        basis.append("normalized_identifier")
        strength += 5
    if from_schema:
        basis.append("supplied_schema_type")
    return basis, strength


class SQLDependencyAnalyzer:
    def analyze(self, request: PlanningRequest, database: str) -> Analysis:
        shapes, issues = {}, []
        for task in request.tasks:
            shapes[task.task_id], task_issues = shape(task, database, request.schema_metadata)
            issues.extend(task_issues)
        candidates = {}
        for task in request.tasks:
            for name, port in task.inputs.items():
                sources = []
                for key, value in request.external_inputs.items():
                    if type(value) is NATIVE_TYPES[port.type] and is_bindable_scalar(value):
                        sources.append(Candidate(source=Source(target_task_id=task.task_id, parameter_name=name,
                            source_type="EXTERNAL_INPUT", source_key=key),
                            basis=["compatible_external_type"] + (["same_identifier"] if name == key else []),
                            strength=15 if name == key else 0))
                for producer in request.tasks:
                    if producer.task_id == task.task_id:
                        continue
                    for column, kind in shapes[producer.task_id].output_types.items():
                        if kind != port.type or producer.contract.max_rows == 0 or (producer.contract.min_rows or 0) > 1:
                            continue
                        basis, strength = matching_basis(name, port, column, producer.outputs.get(column),
                                                        shapes[producer.task_id].output_type_sources[column] == "supplied_schema")
                        sources.append(Candidate(source=Source(target_task_id=task.task_id, parameter_name=name,
                            source_type="TASK_OUTPUT", source_task_id=producer.task_id, source_column=column),
                            basis=basis, strength=strength))
                candidates[task.task_id, name] = sorted(sources, key=lambda item: (
                    -item.strength, item.source.source_task_id or "", item.source.source_column or "", item.source.source_key or ""))
        return Analysis(shapes, candidates, issues)
