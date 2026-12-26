import json
from hashlib import sha256
from html import escape
from pathlib import Path

from app.agent.llm_client import OpenAIClient
from app.auto_dag.coordinator import AutoDAGCoordinator, PlanningResult
from app.auto_dag.schemas import PlanningRequest
from app.auto_dag.validation import CommittedPlan, digest
from app.config import Settings
from app.database.sql_executor import SQLExecutor
from app.evaluation.workflow_experiment import git_value, invocation_metadata
from app.multi_agent.llm_client import PLANNING_PROMPT_VERSION
from app.multi_agent.runtime import log_agent_run
from app.multi_agent.schemas import Limits
from app.utils.logger import ExperimentLogger
from app.utils.serializer import json_text, json_value
from app.workflow.schedulers import SCHEDULER_NAMES, make_scheduler
from app.workflow.workflow_executor import WorkflowExecutor


def mermaid(plan: CommittedPlan) -> str:
    ids = {key: f"N{index}" for index, (key, _) in enumerate(plan.nodes)}
    lines = ["flowchart TD", *(f'    {node}["{escape(key)}"]' for key, node in ids.items())]
    lines.extend(f"    {ids[a]} {'-->' if kind == 'DATA' else '-.->'}|{kind}| {ids[b]}" for a, b, kind in plan.edges)
    return "\n".join(lines) + "\n"


def log_planning(logger: ExperimentLogger, request: PlanningRequest, result: PlanningResult, metadata: dict) -> None:
    logger.write_json("experiment_metadata.json", {**metadata, "run_id": result.state.run_id,
                      "prompt_version": PLANNING_PROMPT_VERSION, "input_sha256": digest(request.model_dump(mode="json"))})
    logger.write_json("input_tasks.json", {"workflow_id": request.workflow_id, "tasks": [
        {"task_id": task.task_id, "sql_sha256": sha256(task.sql.encode()).hexdigest(), "inputs": sorted(task.inputs),
         "outputs": sorted(task.outputs)} for task in request.tasks], "external_keys": sorted(request.external_inputs)})
    logger.write_json("rule_analysis.json", result.analysis.summary())
    if result.proposal:
        item = result.proposal
        ids = {task.task_id for task in request.tasks}
        safe_bindings = []
        for binding in item.parameter_bindings:
            key = binding.target_task_id, binding.parameter_name
            if any(candidate.source == binding for candidate in result.analysis.candidates.get(key, ())):
                safe_bindings.append(binding.model_dump())
        logger.write_json("planner_proposal.json", {
            "status": item.status, "sha256": digest(item.model_dump(mode="json")),
            "dependencies": [edge.model_dump(exclude={"reason"}) for edge in item.dependencies
                             if {edge.source_task_id, edge.target_task_id} <= ids],
            "parameter_bindings": safe_bindings, "rejected_binding_records": len(item.parameter_bindings) - len(safe_bindings),
            "unresolved_issues": [key for key in item.unresolved_issues if key in result.analysis.candidates],
        })
    logger.write_json("plan_validation.json", {"status": result.status, "findings": [f.model_dump() for f in result.findings],
                      "review": result.review.status if result.review else None, "timings_ms": result.timings_ms})
    for message in result.state.messages:
        logger.append_trace("agent_messages.jsonl", message.model_dump())
    if result.session:
        for call in result.session.calls:
            logger.append_trace("model_calls.jsonl", {"stage": "planning", **call.model_dump()})
    if result.commit:
        logger.write_json("committed_plan.json", result.commit.record.model_dump())
        (logger.directory / "generated_dag.mmd").write_text(mermaid(result.commit.record), encoding="utf-8")


def add_commands(subcommands, positive, nonnegative) -> None:
    for name in ("auto-dag-plan", "auto-dag-run"):
        command = subcommands.add_parser(name, help="从外部 SQL 集合构建并校验初始 DAG")
        command.add_argument("--file", type=Path, default=Path("data/auto_dag_demo.json"))
        command.add_argument("--agent-mode", choices=("rule", "mock", "real"), default="mock")
        command.add_argument("--review-plan", action="store_true")
        command.add_argument("--max-planning-calls", type=nonnegative, default=2)
        command.add_argument("--max-model-calls", type=positive, default=24)
        command.add_argument("--max-agent-rounds", type=positive, default=12)
        if name == "auto-dag-run":
            command.add_argument("--scheduler", choices=SCHEDULER_NAMES, default="serial")
            command.add_argument("--max-workers", type=positive)


def make_coordinator(settings: Settings, mode, limits: Limits, *, review_plan=False, planning_calls=2, output_tokens=2048):
    client = None
    if mode == "real":
        client = OpenAIClient(settings.llm, max_output_tokens=output_tokens)
        if not client.available:
            raise ValueError("Real mode requires LLM_API_KEY, LLM_MODEL, and the repair extra")
    return AutoDAGCoordinator(mode, settings.db.name, limits, client=client,
                              review_plan=review_plan, planning_calls=planning_calls)


def execute_and_log(coordinator, result, executor, logger):
    run, stop = coordinator.execute(result, executor)
    logger.write_json("execution_link.json", {"plan_id": result.commit.record.plan_id if result.commit else None,
                      "execution_run_id": run.run_id if run else None, "stop_reason": stop})
    if run:
        log_agent_run(ExperimentLogger(logger.directory / "execution", tuple(logger.secrets)), run,
                      {"plan_id": result.commit.record.plan_id, "plan_sha256": result.commit.record.plan_sha256})
    return run, stop


def run_cli(args, settings, root_logger) -> int:
    request = PlanningRequest.model_validate_json(args.file.read_bytes().decode("utf-8-sig"))
    limits = Limits(max_calls=args.max_model_calls, max_rounds=args.max_agent_rounds, model_timeout=settings.llm.timeout)
    coordinator = make_coordinator(settings, args.agent_mode, limits, review_plan=args.review_plan,
                                   planning_calls=args.max_planning_calls)
    scheduler = make_scheduler(args.scheduler, args.max_workers) if args.command == "auto-dag-run" else None
    result = coordinator.plan(request)
    logger = ExperimentLogger(root_logger.directory / "experiment_6_stage_1" / result.state.run_id, tuple(root_logger.secrets))
    log_planning(logger, request, result, {**invocation_metadata(), "git_commit": git_value("rev-parse", "HEAD"),
                "mode": args.agent_mode, "model": settings.llm.model if args.agent_mode == "real" else None,
                "target_sql_enabled": scheduler is not None, "scheduler": scheduler.name if scheduler else None,
                "max_workers": scheduler.max_workers if scheduler else None, "limits": limits.model_dump(),
                "max_planning_calls": args.max_planning_calls})
    run = stop = None
    if scheduler is not None:
        engine = WorkflowExecutor(SQLExecutor(settings.db, settings.run.max_rows), settings.run, scheduler=scheduler)
        run, stop = execute_and_log(coordinator, result, engine, logger)
    output = {"status": result.status, "plan": result.commit.record if result.commit else None, "findings": result.findings,
              "execution": {"run_id": run.run_id, "status": run.status, "goal_status": run.goal_status,
                            "sql_status": run.workflow.final_status if run.workflow else None} if run else None,
              "stop_reason": stop, "log_directory": str(logger.directory)}
    print(json_text(logger.redact(json_value(output)), indent=2))
    return int(result.commit is None or (scheduler is not None and (run is None or run.status != "COMPLETED")))
