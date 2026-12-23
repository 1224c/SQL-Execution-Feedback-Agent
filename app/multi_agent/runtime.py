import json
from pathlib import Path
from urllib.parse import urlsplit

from app.agent.llm_client import LLMClient, OpenAIClient
from app.config import LLMConfig
from app.multi_agent.llm_client import PROMPT_VERSION
from app.multi_agent.orchestrator import OrchestratorAgent
from app.multi_agent.schemas import AgentRun, AgentWorkflow, Limits, Mode
from app.utils.logger import ExperimentLogger
from app.workflow.workflow_executor import WorkflowExecutor


def load_agent_workflow(path: Path, workflow_id: str | None = None) -> AgentWorkflow:
    payload = json.loads(path.read_text(encoding="utf-8-sig"))
    entries = payload if isinstance(payload, list) else [payload]
    definitions = [item.get("request", item) for item in entries if isinstance(item, dict)]
    matches = [item for item in definitions if isinstance(item, dict) and (workflow_id is None or
               isinstance(item.get("workflow"), dict) and item["workflow"].get("workflow_id") == workflow_id)]
    if len(matches) != 1:
        raise ValueError("Select exactly one agent workflow using --workflow-id")
    return AgentWorkflow.model_validate(matches[0])


def make_agent(executor: WorkflowExecutor, mode: Mode, config: LLMConfig, limits: Limits, *,
               client: LLMClient | None = None) -> OrchestratorAgent:
    if mode == "real" and client is None:
        client = OpenAIClient(config, max_output_tokens=512)
        if not client.available:
            raise ValueError("Real mode requires LLM_API_KEY, LLM_MODEL, and the repair extra")
    return OrchestratorAgent(executor, mode=mode, model=client, limits=limits)


def model_metadata(mode: Mode, config: LLMConfig, limits: Limits) -> dict:
    provider = urlsplit(config.base_url or "").hostname if mode == "real" else None
    return {"mode": mode, "model": config.model if mode == "real" else None, "provider_host": provider,
            "temperature": config.temperature if mode == "real" else None, "limits": limits.model_dump(),
            "prompt_version": PROMPT_VERSION, "model_roles": [] if mode == "static" else ["planner", "verifier", "orchestrator"],
            "max_output_tokens_per_call": 512 if mode == "real" else None,
            "deterministic_execution_role": "executor"}


def log_agent_run(logger: ExperimentLogger, run: AgentRun, context: dict) -> None:
    base = {"run_id": run.run_id, "workflow_id": run.workflow_id, "mode": run.mode, "context": context}
    for collection, filename in ((run.messages, "agent_messages"), (run.decisions, "agent_decisions"),
                                 (run.verifications, "verification_results"), (run.model_calls, "model_calls"),
                                 (run.facts.values(), "task_facts"), (run.artifacts.values(), "artifacts")):
        for item in collection:
            logger.append_trace(filename + ".jsonl", {**base, **item.model_dump()})
    if run.replan is not None:
        logger.append_trace("replan_proposals.jsonl", {**base, **run.replan.model_dump(exclude={"reason", "required_followup"})})
    if run.workflow is not None:
        logger.log_workflow(run.workflow, {**context, "agent_status": run.status, "agent_mode": run.mode})
    logger.append_trace("agent_runs.jsonl", {**base, "status": run.status, "goal_status": run.goal_status,
                                           "node_states": run.node_states, "stop_reason": run.stop_reason,
                                           "rounds": run.rounds, "elapsed_ms": run.elapsed_ms, "pause": run.pause})
