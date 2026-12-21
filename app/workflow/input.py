import json
from pathlib import Path

from app.workflow.schemas import Workflow


def load_workflow(path: Path, workflow_id: str | None) -> Workflow:
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    if isinstance(data, list):
        # Benchmark 的预期结果留在评价侧，只把 workflow 对象交给执行器。
        definitions = [entry.get("workflow", entry) for entry in data]
    else:
        definitions = [data]
    matches = [entry for entry in definitions if workflow_id is None or entry.get("workflow_id") == workflow_id]
    if len(matches) != 1:
        raise ValueError("Select exactly one workflow using --workflow-id")
    return Workflow.model_validate(matches[0])
