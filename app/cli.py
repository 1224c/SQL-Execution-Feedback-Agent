import argparse
import hashlib
import sys
from pathlib import Path
from platform import python_version

from pydantic import ValidationError

from app.agent.llm_client import OpenAIClient
from app.agent.orchestrator import Orchestrator
from app.agent.sql_repairer import SQLRepairer
from app.config import RunConfig, Settings
from app.auto_dag.runtime import add_commands as add_auto_dag_commands, run_cli as run_auto_dag
from app.database.connection import check_database, describe_error
from app.database.schema_reader import SchemaReader
from app.database.sql_executor import SQLExecutor
from app.evaluation.benchmark_runner import BenchmarkRunner, load_cases
from app.evaluation.workflow_experiment import git_value, invocation_metadata
from app.multi_agent.runtime import load_agent_workflow, log_agent_run, make_agent, model_metadata
from app.multi_agent.schemas import AgentStatus, Limits
from app.schemas import Strategy
from app.utils.logger import ExperimentLogger
from app.utils.serializer import json_text, json_value
from app.workflow.input import load_workflow
from app.workflow.schedulers import SCHEDULER_NAMES, make_scheduler
from app.workflow.schedulers.base import SchedulingError
from app.workflow.schemas import WorkflowStatus
from app.workflow.workflow_executor import WorkflowExecutor


def nonnegative(value: str) -> int:
    number = int(value)
    if number < 0:
        raise argparse.ArgumentTypeError("expected a nonnegative integer")
    return number


def positive(value: str) -> int:
    number = nonnegative(value)
    if number == 0:
        raise argparse.ArgumentTypeError("expected a positive integer")
    return number


def parse_strategies(value: str) -> list[Strategy]:
    try:
        strategies = [Strategy(item.strip()) for item in value.split(",")]
    except ValueError:
        raise argparse.ArgumentTypeError("choose direct, feedback_repair, or both separated by a comma") from None
    if len(set(strategies)) != len(strategies):
        raise argparse.ArgumentTypeError("strategies must be unique")
    return strategies


def parser() -> argparse.ArgumentParser:
    command = argparse.ArgumentParser(description="执行外部提供的 MySQL SQL，支持单条查询和静态 DAG 工作流")
    subcommands = command.add_subparsers(dest="command", required=True)
    subcommands.add_parser("check-db", help="检查 MySQL 连接")
    run = subcommands.add_parser("run", help="执行单条已有 SQL")
    run.add_argument("--sql", required=True)
    run.add_argument("--task-description")
    run.add_argument("--strategy", type=Strategy, choices=list(Strategy), default=Strategy.FEEDBACK_REPAIR)
    benchmark = subcommands.add_parser("benchmark", help="运行基准实验")
    benchmark.add_argument("--file", type=Path, default=Path("data/benchmark.json"))
    benchmark.add_argument("--case-id", action="append", help="选择指定案例，此选项可重复")
    benchmark.add_argument("--strategies", type=parse_strategies, default=list(Strategy))
    benchmark.add_argument("--repetitions", type=positive, default=1)
    workflow = subcommands.add_parser("workflow-run", help="按依赖顺序执行一个 SQL 工作流")
    workflow.add_argument("--file", type=Path, default=Path("data/workflow_benchmark.json"))
    workflow.add_argument("--workflow-id", help="文件包含多个工作流时指定一个 ID")
    workflow.add_argument("--scheduler", choices=SCHEDULER_NAMES, default="serial")
    workflow.add_argument("--max-workers", type=positive, help="串行模式为 1，并行模式默认 4")
    agent = subcommands.add_parser("agent-workflow-run", help="执行带反馈检查点的实验五工作流")
    agent.add_argument("--file", type=Path, default=Path("data/agent_workflow_benchmark.json"))
    agent.add_argument("--workflow-id")
    agent.add_argument("--agent-mode", choices=("static", "mock", "real"), default="mock")
    agent.add_argument("--scheduler", choices=SCHEDULER_NAMES, default="serial")
    agent.add_argument("--max-workers", type=positive)
    agent.add_argument("--max-model-calls", type=positive, default=24)
    agent.add_argument("--max-agent-rounds", type=positive, default=12)
    add_auto_dag_commands(subcommands, positive, nonnegative)
    for experiment in (run, benchmark):
        experiment.add_argument("--max-repairs", type=nonnegative)
        experiment.add_argument("--no-repair", action="store_true", help="保留修正决策，但关闭修正调用")
    return command


def main(argv: list[str] | None = None) -> int:
    command = parser()
    args = command.parse_args(argv)
    output_filter = ExperimentLogger(Path("."))
    try:
        settings = Settings.load()
        logger = ExperimentLogger(
            settings.log_dir, (settings.db.password.get_secret_value(), settings.llm.api_key.get_secret_value()),
        )
        output_filter = logger
        if args.command == "check-db":
            print(json_text({"connected": True, "mysql_version": check_database(settings.db)}))
            return 0

        config = settings.run
        if args.command in ("auto-dag-plan", "auto-dag-run"):
            return run_auto_dag(args, settings, logger)
        if args.command == "agent-workflow-run":
            request = load_agent_workflow(args.file, args.workflow_id)
            scheduler = make_scheduler(args.scheduler, args.max_workers)
            limits = Limits(max_calls=args.max_model_calls, max_rounds=args.max_agent_rounds, model_timeout=settings.llm.timeout)
            executor = WorkflowExecutor(SQLExecutor(settings.db, config.max_rows), config, scheduler=scheduler)
            result = make_agent(executor, args.agent_mode, settings.llm, limits).run(request)
            agent_logger = ExperimentLogger(settings.log_dir / "agent_workflow_runs" / result.run_id, tuple(logger.secrets))
            metadata = {**model_metadata(args.agent_mode, settings.llm, limits), "scheduler": scheduler.name,
                        "max_workers": scheduler.max_workers, "repair_enabled": False, "retry_enabled": False,
                        "input_sha256": hashlib.sha256(args.file.read_bytes()).hexdigest(),
                        **invocation_metadata(), "git_commit": git_value("rev-parse", "HEAD"),
                        "python_version": python_version()}
            if result.workflow and result.workflow.driver_calls:
                try:
                    metadata["mysql_version"] = check_database(settings.db)
                except Exception:
                    metadata["mysql_version"] = None
            agent_logger.write_json("run_metadata.json", metadata)
            log_agent_run(agent_logger, result, {})
            output = result.model_dump(exclude={"workflow", "messages", "plan"})
            output["log_directory"] = str(agent_logger.directory)
            print(json_text(logger.redact(json_value(output)), indent=2))
            return 0 if result.status == AgentStatus.COMPLETED else 1
        if args.command == "workflow-run":
            try:
                workflow = load_workflow(args.file, args.workflow_id)
                scheduler = make_scheduler(args.scheduler, args.max_workers)
                executor = WorkflowExecutor(SQLExecutor(settings.db, config.max_rows), config, scheduler=scheduler)
                result = executor.run(workflow)
            except (OSError, ValueError, AttributeError, SchedulingError) as exc:
                event = {"event": "scheduling_error" if isinstance(exc, SchedulingError) else "workflow_input_error",
                         "error_type": type(exc).__name__, "scheduler": args.scheduler}
                if isinstance(exc, SchedulingError):
                    for key in ("state_transitions", "submission_order", "concurrency_events"):
                        event[key] = getattr(exc, key, [])
                    event["state_transitions"] = [item.model_dump() for item in event["state_transitions"]]
                    event["concurrency_events"] = [item.model_dump() for item in event["concurrency_events"]]
                try:
                    event["input_sha256"] = hashlib.sha256(args.file.read_bytes()).hexdigest()
                except OSError:
                    pass
                logger.append_trace("workflow_error_events.jsonl", event)
                print(json_text({"error": event["event"], "trace_path": str(logger.directory / "workflow_error_events.jsonl")}))
                return 2
            workflow_logger = ExperimentLogger(settings.log_dir / "workflow_runs" / result.run_id, tuple(logger.secrets))
            workflow_logger.log_workflow(result, {"repair_enabled": False, "retry_enabled": False,
                                                  "input_sha256": hashlib.sha256(args.file.read_bytes()).hexdigest()})
            output = {**result.model_dump(), "trace_path": str(workflow_logger.directory / "workflow_traces.jsonl")}
            print(json_text(logger.redact(json_value(output)), indent=2))
            return 0 if result.final_status == WorkflowStatus.SUCCESS else 1

        overrides = {}
        if args.max_repairs is not None:
            overrides["max_repairs"] = args.max_repairs
        if args.no_repair:
            overrides["repair_enabled"] = False
        if overrides:
            config = RunConfig.model_validate({**config.model_dump(), **overrides})
        strategies = [args.strategy] if args.command == "run" else args.strategies
        repairer = None
        if config.repair_enabled and config.max_repairs and Strategy.FEEDBACK_REPAIR in strategies:
            client = OpenAIClient(settings.llm)
            if client.available:
                repairer = SQLRepairer(client, settings.llm.timeout)
        executor = SQLExecutor(settings.db, config.max_rows)
        agent = Orchestrator(
            executor.execute, config, database_name=settings.db.name,
            read_schema=SchemaReader(settings.db).read if repairer else None, repairer=repairer,
        )
        context = {
            "database": settings.db.name, "db_connect_timeout": settings.db.connect_timeout,
            "llm_model": settings.llm.model or None, "llm_temperature": settings.llm.temperature,
            "llm_timeout": settings.llm.timeout, "run_config": config.model_dump(),
            "repair_backend": "openai_compatible" if repairer else None,
        }
        if args.command == "run":
            if not args.sql.strip():
                command.error("--sql must contain a query")
            run = agent.run(args.sql, args.task_description, args.strategy)
            logger.log_run(run, context)
            output = run.model_dump()
            if run.result is not None:
                output["result"]["row_count"] = run.result.row_count
            print(json_text(logger.redact(json_value(output)), indent=2))
            return 0 if run.final_status == "success" else 1

        cases = load_cases(args.file)
        if args.case_id:
            requested = set(args.case_id)
            unknown = requested - {case.case_id for case in cases}
            if unknown:
                command.error(f"unknown case IDs: {', '.join(sorted(unknown))}")
            cases = [case for case in cases if case.case_id in requested]
        context["benchmark_sha256"] = hashlib.sha256(args.file.read_bytes()).hexdigest()
        runner = BenchmarkRunner(agent, executor.execute, logger, context)
        print(json_text(runner.run(cases, args.strategies, args.repetitions), indent=2))
        return 0
    except ValidationError as exc:
        locations = ["/".join(map(str, error["loc"])) or "(root)" for error in exc.errors(include_input=False)]
        print(f"配置或案例校验失败：{', '.join(locations)}", file=sys.stderr)
    except Exception as exc:
        issue = describe_error(exc)
        print(json_text(output_filter.redact({"error_code": issue.code, "error": issue.message})), file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
