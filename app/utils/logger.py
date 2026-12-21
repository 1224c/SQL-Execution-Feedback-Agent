import csv
from datetime import datetime, timezone
from pathlib import Path

from app.schemas import RunResult
from app.utils.serializer import json_text, json_value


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
        self.directory.mkdir(parents=True, exist_ok=True)
        trace = run.model_dump(exclude={"result"})
        if run.result is not None:
            trace["result_summary"] = {
                "columns": run.result.columns, "row_count": run.result.row_count,
                "truncated": run.result.truncated, "success": run.result.success,
            }
        trace["recorded_at"] = datetime.now(timezone.utc).isoformat()
        trace["context"] = context
        with (self.directory / "execution_traces.jsonl").open("a", encoding="utf-8") as file:
            file.write(json_text(self.redact(json_value(trace))) + "\n")

    def log_summary(self, rows: list[dict]) -> None:
        if not rows:
            return
        self.directory.mkdir(parents=True, exist_ok=True)
        path = self.directory / "experiment_results.csv"
        with path.open("a", encoding="utf-8", newline="") as file:
            writer = csv.DictWriter(file, fieldnames=list(rows[0]))
            if file.tell() == 0:
                writer.writeheader()
            writer.writerows(self.redact(rows))
