"""Run Experiment 5 against a project-owned temporary MySQL instance."""
import argparse
import hashlib
import json
import platform
import secrets
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Literal
from uuid import uuid4

import pymysql
from pydantic import BaseModel, Field, TypeAdapter

from app.agent.llm_client import LLMReply, MockLLM, OpenAIClient
from app.config import LLMConfig, RunConfig, Settings
from app.database.connection import check_database
from app.database.sql_executor import SQLExecutor
from app.evaluation.binding_expectations import expected_scalar, same_scalar
from app.evaluation.experiment_setup import isolated_mysql
from app.evaluation.result_comparator import ResultComparator
from app.evaluation.workflow_audit import audit_timeline
from app.evaluation.workflow_experiment import git_value, invocation_metadata
from app.multi_agent.llm_client import feedback_mock
from app.multi_agent.runtime import log_agent_run, make_agent, model_metadata
from app.multi_agent.schemas import Action, AgentRun, AgentStatus, AgentWorkflow, Limits
from app.utils.logger import ExperimentLogger
from app.utils.serializer import json_text
from app.workflow.schedulers import SCHEDULER_NAMES, make_scheduler
from app.workflow.schemas import WorkflowStatus
from app.workflow.workflow_executor import WorkflowExecutor


class Expectation(BaseModel):
    status: AgentStatus
    action: Action | None = None
    called: list[str]
    static_called: list[str] | None = None
    static_status: AgentStatus | None = None
    binding: dict[str, dict[str, Any]] = Field(default_factory=dict)
    reference: dict[str, str] = Field(default_factory=dict)


class Case(BaseModel):
    case_id: str
    request: AgentWorkflow
    expected: Expectation
    changed: Expectation | None = None
    injected_fault: Literal["premature_finish", "invalid_json"] | None = None


def checkpoint_audit(request: AgentWorkflow, run: AgentRun) -> tuple[bool | None, int]:
    if run.mode == "static" or not request.checkpoints or run.workflow is None:
        return None, 0
    trace = run.workflow
    gates = {decision.task_id: decision for decision in run.decisions if decision.task_id is not None}
    feedback = {msg.task_id: msg for msg in run.messages if msg.message_type == "EXECUTION_FEEDBACK"}
    stop = min((gate.monotonic_ns for gate in gates.values() if gate.applied != Action.CONTINUE_EXECUTION), default=None)
    valid = len(gates) == sum(decision.task_id is not None for decision in run.decisions)
    for key in request.checkpoints:
        terminal = feedback.get(key)
        gate = gates.get(key)
        if terminal is not None and (stop is None or terminal.monotonic_ns < stop):
            valid &= bool(gate and terminal.monotonic_ns <= gate.monotonic_ns
                          and set(terminal.evidence_refs) & set(gate.evidence_refs))
        elif gate is not None:
            valid = False
    forbidden = set()
    calls = [record for record in trace.task_results.values() if record.submitted_ns is not None]
    for task in calls:
        for parent in task.depends_on:
            if parent in request.checkpoints:
                gate = gates.get(parent)
                if gate is None or gate.applied != Action.CONTINUE_EXECUTION or gate.monotonic_ns > task.submitted_ns:
                    forbidden.add(task.task_id)
    if stop is not None:
        forbidden.update(task.task_id for task in calls if task.submitted_ns > stop)
    return valid and not forbidden, len(forbidden)


def evaluate(case: Case, expected: Expectation, run: AgentRun, executor: SQLExecutor, timeout: float) -> dict:
    workflow = run.workflow
    called = workflow.actual_order if workflow else []
    observed_actions = [decision.applied for decision in run.decisions]
    wanted_status = (expected.static_status or expected.status) if run.mode == "static" else expected.status
    wanted_calls = (expected.static_called if expected.static_called is not None else expected.called) if run.mode == "static" else expected.called
    states = workflow.task_results if workflow else {}
    dependency = audit_timeline(case.request.workflow, workflow, allow_paused=run.mode != "static") if workflow else None
    gate_ok, forbidden = checkpoint_audit(case.request, run)
    binding_checks = []
    for task_id, values in expected.binding.items():
        task = states.get(task_id)
        for name, value in values.items():
            binding_checks.append(bool(task and name in task.params and same_scalar(task.params[name], expected_scalar(value))))
    lineage_ok = all(
        set(task.params) == set(run.facts[key].binding_sources) and all(
            source["artifact_id"] in run.artifacts and run.artifacts[source["artifact_id"]].run_id == run.run_id
            and run.artifacts[source["artifact_id"]].source_task_id == source["source_task_id"]
            for source in run.facts[key].binding_sources.values()
        ) for key, task in states.items() if key in run.facts
    )
    comparison = {}
    sql_success = bool(workflow and workflow.final_status == WorkflowStatus.SUCCESS)
    if sql_success:
        for task_id, query in expected.reference.items():
            reference = executor.execute(query, timeout)
            match = ResultComparator().compare(states[task_id].execution, reference, ordered=False)
            comparison[task_id] = {"correct": match.correct, "reason": match.reason,
                                   "reference_sha256": hashlib.sha256(query.encode()).hexdigest()}
    goal_correct = sql_success and bool(comparison) and all(result["correct"] is True for result in comparison.values())
    expected_goal = wanted_status == AgentStatus.COMPLETED and bool(expected.reference)
    action_match = None if run.mode == "static" or not expected.action else expected.action in observed_actions
    issues = []
    if run.status != wanted_status:
        issues.append("status")
    if sorted(called) != sorted(wanted_calls):
        issues.append("executor_calls")
    if dependency is False or gate_ok is False or not lineage_ok or not all(binding_checks):
        issues.append("timeline_or_binding")
    if workflow and (workflow.run_id != run.run_id or run.node_states != {key: task.state for key, task in states.items()}):
        issues.append("workflow_state_mismatch")
    if goal_correct != expected_goal:
        issues.append("reference_comparison")
    if action_match is False:
        issues.append("action")
    if run.mode != "static" and run.status == AgentStatus.COMPLETED and run.goal_status != "SUPPORTED":
        issues.append("goal_not_supported")
    if run.status == AgentStatus.PAUSED_FOR_REPLAN and run.replan is None:
        issues.append("missing_replan_proposal")
    if run.mode == "mock" and case.injected_fault == "premature_finish" and not any(
        decision.proposed == Action.FINISH and not decision.accepted for decision in run.decisions
    ):
        issues.append("invalid_decision_not_rejected")
    if run.mode == "mock" and case.injected_fault == "invalid_json" and not any(
        call.outcome == "invalid_model_output" for call in run.model_calls
    ):
        issues.append("invalid_model_output_not_detected")

    expected_pause = wanted_status in (AgentStatus.PAUSED_FOR_REPLAN, AgentStatus.NEED_CLARIFICATION)
    paused = run.status in (AgentStatus.PAUSED_FOR_REPLAN, AgentStatus.NEED_CLARIFICATION)
    continued = Action.CONTINUE_EXECUTION in observed_actions
    tokens = [call.tokens for call in run.model_calls if call.tokens is not None]
    return dict(
        run_id=run.run_id, expected_status=wanted_status, status=run.status, passed=not issues, failed_checks=issues,
        request_sha256=hashlib.sha256(case.request.model_dump_json().encode()).hexdigest(),
        workflow_sql_success=sql_success, goal_correct=goal_correct, model_goal_status=run.goal_status,
        dependency_compliance=dependency, checkpoint_compliance=gate_ok, invalid_sql_calls=forbidden,
        actions_accepted=sum(d.accepted for d in run.decisions), actions_attempted=len(run.decisions), action_match=action_match,
        correct_continue=continued if run.mode != "static" and expected.action == Action.CONTINUE_EXECUTION else None,
        correct_pause=paused if expected_pause else None, false_pause=paused if not expected_pause else None,
        missed_pause=not paused if expected_pause else None, binding_matches=sum(binding_checks), binding_total=len(binding_checks),
        reference_comparisons=comparison, executor_calls=len(called), submitted_sql_count=workflow.submitted_sql_count if workflow else 0,
        peak=workflow.peak_concurrency if workflow else 0, model_calls=len(run.model_calls), rounds=run.rounds,
        workflow_elapsed_ms=workflow.total_time_ms if workflow else None, agent_elapsed_ms=run.elapsed_ms,
        model_elapsed_ms=sum(call.elapsed_ms for call in run.model_calls), tokens=sum(tokens) if tokens else None,
        token_reported_calls=len(tokens), stop_reason=run.stop_reason,
    )


def summarize(rows: list[dict]) -> dict:
    rates = {}
    for name in ("workflow_sql_success", "goal_correct", "dependency_compliance", "checkpoint_compliance", "action_match",
                 "correct_continue", "correct_pause", "false_pause", "missed_pause"):
        values = [row[name] for row in rows if row[name] is not None]
        rates[name] = {"matches": sum(values), "total": len(values), "rate": sum(values) / len(values) if values else None}
    for name, matches, total in (("bindings", "binding_matches", "binding_total"),
                                 ("action_legality", "actions_accepted", "actions_attempted")):
        numerator, denominator = sum(row[matches] for row in rows), sum(row[total] for row in rows)
        rates[name] = {"matches": numerator, "total": denominator, "rate": numerator / denominator if denominator else None}
    fields = ("executor_calls", "submitted_sql_count", "invalid_sql_calls", "model_calls", "rounds", "model_elapsed_ms",
              "agent_elapsed_ms", "token_reported_calls")
    return {"cases_run": len(rows), "cases_passed": sum(row["passed"] for row in rows), "rates": rates,
            "totals": {key: sum(row[key] for row in rows) for key in fields},
            "tokens": sum(row["tokens"] or 0 for row in rows) if any(row["tokens"] is not None for row in rows) else None,
            "peak_concurrency": max(row["peak"] for row in rows)}


def faulty_mock(fault: str):
    delegate = feedback_mock()

    def complete(system: str, user: str, timeout: float) -> LLMReply:
        context = json.loads(user)
        if context["operation"] == "decide" and context["phase"] == "checkpoint":
            if fault == "invalid_json":
                return LLMReply("invalid JSON")
            return LLMReply(json.dumps({"action": "FINISH", "evidence_refs": context["required_evidence"],
                                       "reason": "Injected premature completion"}))
        return delegate.complete(system, user, timeout)

    return MockLLM(complete)


@contextmanager
def changed_seed(db, observer_password: str, changed: bool):
    if not changed:
        yield
        return
    with pymysql.connect(host=db.host, port=db.port, user="observer", password=observer_password, database=db.name,
                         autocommit=False, connect_timeout=3, read_timeout=3, write_timeout=3) as connection:
        with connection.cursor() as cursor:
            cursor.execute("UPDATE department SET department_name='Engineering' WHERE id=2")
            connection.commit()
            try:
                yield
            finally:
                cursor.execute("UPDATE department SET department_name='Operations' WHERE id=2")
                connection.commit()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--file", type=Path, default=Path("data/agent_workflow_benchmark.json"))
    parser.add_argument("--mode", choices=("static", "mock", "real"), default="mock")
    parser.add_argument("--case-id", action="append")
    parser.add_argument("--repetitions", type=int, default=1)
    parser.add_argument("--scheduler", choices=SCHEDULER_NAMES, default="dag_parallel")
    parser.add_argument("--max-workers", type=int)
    parser.add_argument("--max-model-calls", type=int, default=24)
    parser.add_argument("--max-agent-rounds", type=int, default=12)
    args = parser.parse_args(argv)
    config = Settings.load().llm if args.mode == "real" else LLMConfig()
    if args.mode == "real" and not OpenAIClient(config).available:
        parser.error("real mode unavailable: configure LLM_API_KEY, LLM_MODEL and install the repair extra")
    data = args.file.read_bytes()
    cases = TypeAdapter(list[Case]).validate_json(data)
    ids = {case.case_id for case in cases}
    if not cases or len(cases) != len(ids) or args.repetitions < 1 or set(args.case_id or ()) - ids:
        parser.error("provide unique known cases and at least one repetition")
    cases = [case for case in cases if not args.case_id or case.case_id in args.case_id]
    if args.mode == "real" and any(case.injected_fault for case in cases):
        parser.error("select only cases without injected model faults for real mode")
    limits = Limits(max_calls=args.max_model_calls, max_rounds=args.max_agent_rounds, model_timeout=config.timeout)
    scheduler = make_scheduler(args.scheduler, args.max_workers)
    run_config = RunConfig(repair_enabled=False, max_repairs=0, max_retries=0)
    password = secrets.token_hex(16)
    rows = []
    with isolated_mysql(observer_password=password if any(case.changed for case in cases) else None) as db:
        logger = ExperimentLogger(Path("logs/experiment_5") / str(uuid4()),
                                  (db.password.get_secret_value(), password, config.api_key.get_secret_value()))
        logger.write_json("experiment_metadata.json", {
            **invocation_metadata(), **model_metadata(args.mode, config, limits), "git_commit": git_value("rev-parse", "HEAD"),
            "python_version": platform.python_version(), "mysql_version": check_database(db),
            "scheduler": scheduler.name, "max_workers": scheduler.max_workers, "run_config": run_config.model_dump(),
            "repetitions": args.repetitions, "case_ids": [case.case_id for case in cases],
            "benchmark_sha256": hashlib.sha256(data).hexdigest(),
            "database_init_sha256": hashlib.sha256(Path("data/init_demo.sql").read_bytes()).hexdigest(),
        })
        print(logger.directory, flush=True)
        regular = SQLExecutor(db, run_config.max_rows)
        engine = WorkflowExecutor(regular, run_config, scheduler=scheduler)
        for repetition in range(1, args.repetitions + 1):
            for case in cases:
                variants = [("base", case.expected)] + ([("changed", case.changed)] if case.changed else [])
                client = faulty_mock(case.injected_fault) if args.mode == "mock" and case.injected_fault else None
                agent = make_agent(engine, args.mode, config, limits, client=client)
                for variant, expected in variants:
                    with changed_seed(db, password, variant == "changed"):
                        run = agent.run(case.request)
                        row = evaluate(case, expected, run, regular, run_config.sql_timeout)
                    context = {"case_id": case.case_id, "variant": variant, "repetition": repetition}
                    rows.append({**context, **row})
                    log_agent_run(logger, run, {**context, "passed": row["passed"], "failed_checks": row["failed_checks"]})
                    logger.log_summary([
                        {**context, "run_id": run.run_id, "task_id": key, "state": state.value,
                         "fact": run.facts[key].model_dump(mode="json") if key in run.facts else None}
                        for key, state in run.node_states.items()
                    ], filename="task_results.csv")
                    print(repetition, case.case_id, variant, run.status, "PASS" if row["passed"] else "FAIL", flush=True)
        logger.log_summary(rows)
        assert len({row["run_id"] for row in rows}) == len(rows)
        summary = summarize(rows)
        logger.write_json("experiment_summary.json", summary)
        print(json_text(summary, indent=2))
    return int(summary["cases_passed"] != summary["cases_run"])


if __name__ == "__main__":
    raise SystemExit(main())
