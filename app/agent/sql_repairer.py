import json
from dataclasses import dataclass
from time import monotonic

from pydantic import ValidationError

from app.agent.llm_client import LLMClient, LLMError
from app.agent.prompts import REPAIR_SYSTEM_PROMPT
from app.schemas import AttemptRecord, Feedback, RepairProposal
from app.utils.deadline import run_bounded


@dataclass(frozen=True)
class RepairOutcome:
    proposal: RepairProposal | None = None
    tokens: int | None = None
    error: str | None = None


class SQLRepairer:
    def __init__(self, client: LLMClient, timeout: float):
        self.client = client
        self.timeout = timeout

    def propose(
        self, *, task: str | None, initial_sql: str, current_sql: str,
        schema: str, feedback: Feedback, attempts: list[AttemptRecord],
        repair_number: int, remaining: float,
    ) -> RepairOutcome:
        deadline = monotonic() + remaining
        prompt = json.dumps({
            "task_description": task,
            "initial_sql": initial_sql,
            "current_sql": current_sql,
            "database_schema": schema,
            "latest_feedback": feedback.model_dump(mode="json"),
            "attempt_history": [attempt.model_dump(mode="json") for attempt in attempts],
            "repair_number": repair_number,
        }, ensure_ascii=False)
        timeout = min(deadline - monotonic(), self.timeout)
        try:
            reply = run_bounded(lambda: self.client.complete(REPAIR_SYSTEM_PROMPT, prompt, timeout), timeout)
        except TimeoutError:
            return RepairOutcome(error="llm_timeout")
        except LLMError as exc:
            return RepairOutcome(error=str(exc))
        except Exception as exc:
            return RepairOutcome(error=f"llm_error: {type(exc).__name__}")
        try:
            return RepairOutcome(RepairProposal.model_validate_json(reply.content), reply.tokens)
        except ValidationError:
            return RepairOutcome(tokens=reply.tokens, error="invalid_llm_response")
