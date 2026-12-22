import csv
from collections.abc import Sequence
from datetime import datetime, timezone
from pathlib import Path

from app.schemas import RunResult
from app.utils.serializer import json_text, json_value
from app.workflow.schemas import WorkflowRunResult


class ExperimentLogger:
    def __init__(self, directory: Path, secrets: tuple[str, ...] = ()):
        self.directory = directory
        self.secrets = sorted((secret for secret in secrets if secret), key=len, reverse=True)

    def redact(self, value):
        if isinstance(value, dict):
            return {key: self.redact(item) for key, item in value.items()}
        if isinstance(value, list):
            return [self.redact(item) for item in value]
        if isinstance(value, str):
            for secret in self.secrets:
                value = value.replace(secret, "[REDACTED]")
        return value

    def log_run(self, run: RunResult, context: dict) -> None:
        trace = run.model_dump(exclude={
            "result": True, "initial_sql": True, "final_sql": True, "task_description": True,
            "attempts": {"__all__": {"sql": True, "repair_proposal": True, "repair_error": True,
                                     "feedback": {"error_message"}}},
        })
        if run.result is not None:
            trace["result_summary"] = {
                "columns": run.result.columns, "row_count": run.result.row_count,
                "truncated": run.result.truncated, "success": run.result.success,
            }
        trace["recorded_at"] = datetime.now(timezone.utc).isoformat()
        trace["context"] = context
        self.append_trace("execution_traces.jsonl", trace)

    def log_workflow(self, run: WorkflowRunResult, context: dict) -> None:
        trace = run.model_dump(exclude={"task_results": {"__all__": {
            "sql": True, "params": True, "execution": {"rows", "error_message"}, "feedback": {"error_message"},
        }}})
        for task_id, task in run.task_results.items():
            entry = trace["task_results"][task_id]
            entry["parameter_types"] = {name: type(value).__name__ for name, value in task.params.items()}
            if task.execution is not None:
                entry["execution"]["row_count"] = task.execution.row_count
                entry["execution"]["column_value_types"] = [
                    sorted({type(row[index]).__name__ for row in task.execution.rows})
                    for index in range(len(task.execution.columns))
                ]
        trace["context"] = context
        self.append_trace("workflow_traces.jsonl", trace)

    def append_trace(self, filename: str, trace: dict) -> None:
        self.directory.mkdir(parents=True, exist_ok=True)
        with (self.directory / filename).open("a", encoding="utf-8") as file:
            file.write(json_text(self.redact(json_value(trace))) + "\n")

    def write_json(self, filename: str, value: dict) -> None:
        self.directory.mkdir(parents=True, exist_ok=True)
        (self.directory / filename).write_text(
            json_text(self.redact(json_value(value)), indent=2) + "\n", encoding="utf-8",
        )

    def log_summary(
        self, rows: list[dict], *, filename: str = "experiment_results.csv", fields: Sequence[str] | None = None,
    ) -> None:
        if not rows and fields is None:
            return
        self.directory.mkdir(parents=True, exist_ok=True)
        path = self.directory / filename
        with path.open("a", encoding="utf-8", newline="") as file:
            writer = csv.DictWriter(file, fieldnames=fields if fields is not None else list(rows[0]))
            if file.tell() == 0:
                writer.writeheader()
            writer.writerows({
                key: json_text(value) if isinstance(value, (dict, list)) else value
                for key, value in row.items()
            } for row in self.redact(json_value(rows)))
