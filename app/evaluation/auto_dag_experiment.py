"""Evaluate initial plans separately from SQL outcomes and final Agent goals."""
import argparse
from collections import Counter
from contextlib import nullcontext
from hashlib import sha256
import json
from pathlib import Path
from platform import python_version
import secrets
from time import monotonic
from typing import Literal
from uuid import uuid4

import pymysql
from pydantic import BaseModel, Field, TypeAdapter

from app.agent.llm_client import LLMReply, MockLLM
from app.auto_dag.coordinator import AutoDAGCoordinator
from app.auto_dag.runtime import execute_and_log, log_planning
from app.auto_dag.schemas import PlanningRequest, Source
from app.auto_dag.validation import digest, reachable
from app.config import DatabaseConfig, RunConfig
from app.database.connection import check_database
from app.database.sql_executor import SQLExecutor
from app.evaluation.agent_audit import audit_evidence
from app.evaluation.experiment_setup import isolated_mysql
from app.evaluation.result_comparator import ResultComparator
from app.evaluation.workflow_audit import audit_timeline
from app.evaluation.workflow_experiment import git_value, invocation_metadata
from app.multi_agent.schemas import Limits
from app.schemas import ExecutionResult
from app.utils.logger import ExperimentLogger
from app.utils.serializer import json_text, json_value
from app.workflow.parameter_resolver import BindingError, resolve_parameters
from app.workflow.schedulers import make_scheduler
from app.workflow.workflow_executor import WorkflowExecutor


class Expected(BaseModel):
    case_id: str
    status: str
    required_edges: list[tuple[str, str, str]] = Field(default_factory=list)
    allowed_redundant: list[tuple[str, str]] = Field(default_factory=list)
    bindings: list[Source] = Field(default_factory=list)
    references: dict[str, str] = Field(default_factory=dict)
    holdout: bool = False
    rule_status: str | None = None
    fault: Literal["invalid_json", "cycle"] | None = None


def read_cases(input_path=Path("data/auto_dag_benchmark.json"), expected_path=Path("data/auto_dag_expectations.json")):
    requests = TypeAdapter(list[PlanningRequest]).validate_json(input_path.read_bytes())
    answers = TypeAdapter(dict[str, Expected]).validate_json(expected_path.read_bytes())
    if {request.workflow_id for request in requests} != set(answers) or len(requests) != len(answers):
        raise ValueError("Every benchmark request needs a distinct evaluator-side record")
    return [(request, answers[request.workflow_id]) for request in requests]


def read_jsonl(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []


def verify_evidence(request, result, run, directory) -> list[str]:
    issues = []
    files = {"experiment_metadata.json", "input_tasks.json", "rule_analysis.json", "plan_validation.json"}
    if result.proposal:
        files.add("planner_proposal.json")
    if result.commit:
        files.update(("committed_plan.json", "generated_dag.mmd", "agent_messages.jsonl"))
    if any(not (directory / name).is_file() for name in files):
        return ["missing_planning_evidence"]
    validation = json.loads((directory / "plan_validation.json").read_text(encoding="utf-8"))
    if validation["status"] != result.status or validation["findings"] != [item.model_dump() for item in result.findings]:
        issues.append("validation_evidence_mismatch")
    events = read_jsonl(directory / "agent_messages.jsonl")
    if result.session and result.session.calls:
        calls = read_jsonl(directory / "model_calls.jsonl")
        lookup = {row["message_id"]: row for row in events}
        if len(calls) != len(result.session.calls) or any(
            lookup.get(row["request_id"], {}).get("model_call_id") != row["model_call_id"]
            or lookup.get(row["response_id"], {}).get("model_call_id") != row["model_call_id"] for row in calls
        ):
            issues.append("model_evidence_mismatch")
    if not result.commit:
        return issues + (["execution_without_committed_plan"] if run or (directory / "committed_plan.json").exists() else [])
    record = result.commit.record
    proposal = json.loads((directory / "planner_proposal.json").read_text(encoding="utf-8"))
    saved = json.loads((directory / "committed_plan.json").read_text(encoding="utf-8"))
    commit_events = [event for event in events if event["message_type"] == "PLAN_COMMITTED"]
    validations = [event for event in events if event["message_type"] == "PLAN_VALIDATION" and event["payload"].get("accepted")]
    if (saved != record.model_dump(mode="json") or not result.proposal
            or proposal["sha256"] != record.proposal_sha256 or record.proposal_sha256 != digest(result.proposal.model_dump(mode="json"))
            or {(edge["source_task_id"], edge["target_task_id"], edge["dependency_type"]) for edge in proposal["dependencies"]} != set(record.edges)
            or proposal["parameter_bindings"] != [binding.model_dump() for binding in result.proposal.parameter_bindings]
            or record.input_sha256 != digest(request.model_dump(mode="json"))
            or len(commit_events) != 1 or len(validations) != 1
            or validations[0]["monotonic_ns"] > record.committed_ns
            or commit_events[0]["monotonic_ns"] < record.committed_ns
            or commit_events[0]["payload"].get("plan_sha256") != record.plan_sha256):
        issues.append("commit_evidence_mismatch")
    if run is None:
        return issues
    traces = read_jsonl(directory / "execution" / "workflow_traces.jsonl")
    link_path = directory / "execution_link.json"
    if not link_path.exists() or len(traces) != 1 or run.workflow is None:
        return issues + ["missing_execution_evidence"]
    link = json.loads(link_path.read_text(encoding="utf-8"))
    trace = traces[0]
    if (link.get("plan_id") != record.plan_id or link.get("execution_run_id") != run.run_id
            or trace.get("context", {}).get("plan_sha256") != record.plan_sha256
            or trace.get("run_id") != run.run_id or trace.get("actual_order") != run.workflow.actual_order
            or trace.get("origin_ns") != run.workflow.origin_ns or run.workflow.origin_ns < record.committed_ns
            or trace.get("state_transitions") != json_value(run.workflow.state_transitions)
            or trace.get("concurrency_events") != json_value(run.workflow.concurrency_events)
            or not commit_events or commit_events[0]["monotonic_ns"] > run.workflow.origin_ns):
        issues.append("execution_plan_link_mismatch")
    for name, expected in (("agent_messages", run.messages), ("agent_decisions", run.decisions),
                           ("verification_results", run.verifications), ("task_facts", run.facts.values()),
                           ("artifacts", run.artifacts.values()), ("model_calls", run.model_calls)):
        entries = read_jsonl(directory / "execution" / (name + ".jsonl"))
        if len(entries) != len(expected) or any(
            any(saved.get(key) != value for key, value in json_value(item.model_dump()).items())
            for saved, item in zip(entries, expected)
        ):
            issues.append(f"execution_{name}_mismatch")
    return issues


def plan_quality(result, expected, mode):
    record = result.commit.record if result.commit else None
    edges = set(record.edges) if record else set()
    pairs = {(a, b) for a, b, _ in edges}
    required = set(expected.required_edges)
    matched = {(a, b, kind) for a, b, kind in required if (a, b, kind) in edges
               or kind == "BUSINESS" and b in reachable(pairs, a)}
    extra = {(a, b, kind) for a, b, kind in edges - required if kind == "BUSINESS" and (a, b) in expected.allowed_redundant}
    wrong = edges - required - extra
    # Equivalent business order is assessed by reachability. Data edges must be explicit.
    wanted = expected.rule_status if mode == "rule" and expected.rule_status else expected.status
    actual_bindings = set(tuple(item.model_dump().items()) for item in record.bindings) if record else set()
    correct = set(tuple(item.model_dump().items()) for item in expected.bindings)
    assess = wanted == "COMMITTED"
    semantic = not (required - matched or wrong or actual_bindings != correct) if assess else None
    return dict(expected_status=wanted, status=result.status, structure_legal=record is not None, semantic_plan_correct=semantic,
                plan_pass=result.status == wanted and semantic is not False,
                required_edges=len(required) if assess else 0, matched_edges=len(matched) if assess else 0,
                predicted_edges=len(edges) if assess else 0, correct_direct_edges=len(edges & required) if assess else 0,
                wrong_edges=len(wrong), missing_edges=len(required - matched) if assess else 0, redundant_edges=len(extra),
                binding_correct=len(actual_bindings & correct) if assess else 0, binding_total=len(correct) if assess else 0,
                covered_tasks=len(record.nodes) if record else 0,
                expected_clarification=wanted == "NEED_CLARIFICATION", asked_clarification=result.status == "NEED_CLARIFICATION")


def execution_quality(result, run, request, references, executor, timeout):
    if run is None or run.workflow is None:
        return dict(sql_success=None, dependency_compliance=None, agent_goal=None, reference_correct=None,
                    comparisons={}, actual_bindings_matched=0, actual_bindings_total=0, executor_calls=0,
                    driver_written=0, server_responses=0, sql_elapsed_ms=None, runtime_evidence=[])
    compiled = result.commit.workflow()
    trace = run.workflow
    runtime, invalid_calls = audit_evidence(compiled, run)
    if invalid_calls:
        runtime.append("illegal_sql_admission")
    compared = {}
    names = {task.task_id: task for task in compiled.workflow.tasks}
    originals = {item.task_id: item.sql for item in request.tasks}
    available = {task_id: task.execution for task_id, task in trace.task_results.items() if task.execution is not None}
    matched = count = 0
    for task in trace.task_results.values():
        if task.sql != originals[task.task_id]:
            runtime.append("source_sql_changed")
        if task.started_ns is None:
            continue
        expected_count = len(names[task.task_id].bindings) + len(names[task.task_id].external_bindings)
        count += expected_count
        if len(task.params) != expected_count:
            runtime.append("actual_binding_coverage")
        try:
            resolved = resolve_parameters(names[task.task_id], available, external_inputs=request.external_inputs)
        except BindingError:
            runtime.append("binding_source_unavailable")
            continue
        matched += sum(type(task.params.get(k)) is type(v) and task.params[k] == v for k, v in resolved.items())
    for task_id, sql in references.items():
        actual = available.get(task_id, ExecutionResult(success=False))
        answer = executor.execute(sql, timeout)
        compared[task_id] = ResultComparator().compare(actual, answer, ordered=False).correct
    return dict(sql_success=trace.final_status == "SUCCESS", dependency_compliance=audit_timeline(compiled.workflow, trace, allow_paused=True),
                agent_goal=run.goal_status, agent_status=run.status, reference_correct=all(compared.values()) if compared else None,
                comparisons=compared, actual_bindings_matched=matched, actual_bindings_total=count,
                executor_calls=trace.executor_calls, driver_written=trace.submitted_sql_count, server_responses=trace.server_confirmed_count,
                sql_elapsed_ms=sum(task.execution_time_ms for task in trace.task_results.values()), runtime_evidence=runtime)


def target_receipts(observer, mark):
    with observer.cursor() as cursor:
        cursor.execute("SELECT thread_id, argument FROM mysql.general_log WHERE command_type='Query' AND "
                       "argument LIKE %s ORDER BY event_time", (mark,))
        return [(thread, sql.decode() if isinstance(sql, bytes) else sql) for thread, sql in cursor.fetchall()]


def summarize(rows):
    def rate(numerator, denominator):
        return {"matched": numerator, "total": denominator, "rate": numerator / denominator if denominator else None}
    def sum_field(name):
        return sum(row[name] for row in rows if row.get(name) is not None)
    def binary(name):
        return rate(sum_field(name), sum(row.get(name) is not None for row in rows))
    token_fields = ("input_tokens", "output_tokens", "total_tokens")
    return {"cases_run": len(rows), "cases_passed": sum_field("passed"), "statuses": dict(Counter(row["status"] for row in rows)),
            "structure_legal": binary("structure_legal"), "semantic_plan_correct": binary("semantic_plan_correct"),
            "dependency_precision": rate(sum_field("correct_direct_edges"), sum_field("predicted_edges")),
            "dependency_recall": rate(sum_field("matched_edges"), sum_field("required_edges")),
            "planned_bindings": rate(sum_field("binding_correct"), sum_field("binding_total")),
            "actual_bindings": rate(sum_field("actual_bindings_matched"), sum_field("actual_bindings_total")),
            "task_coverage": rate(sum_field("covered_tasks"), sum_field("requested_tasks")),
            "committed_task_coverage": rate(sum_field("covered_tasks"), sum(row["requested_tasks"] for row in rows if row["structure_legal"])),
            "correct_clarification": rate(sum(row["expected_clarification"] and row["asked_clarification"] for row in rows), sum_field("expected_clarification")),
            "unnecessary_clarification": rate(sum(not row["expected_clarification"] and row["asked_clarification"] for row in rows), len(rows)-sum_field("expected_clarification")),
            "sql_success": binary("sql_success"), "dependency_compliance": binary("dependency_compliance"),
            "reference_correct": binary("reference_correct"), "goal_correct": binary("goal_correct"),
            "token_reporting": {key: sum(row.get(key) is not None for row in rows) for key in token_fields},
            "totals": {key: sum_field(key) if key not in token_fields or any(row.get(key) is not None for row in rows) else None
                       for key in ("model_calls", *token_fields, "target_receipts",
                       "violation_sql_submissions", "wrong_edges", "missing_edges", "redundant_edges", "elapsed_ms", "sql_elapsed_ms",
                       "analysis_ms", "planning_ms", "validation_ms", "build_ms")}}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("mock", "rule"), default="mock")
    parser.add_argument("--case-id", action="append")
    parser.add_argument("--repetitions", type=int, default=1)
    parser.add_argument("--plan-only", action="store_true")
    args = parser.parse_args(argv)
    cases = read_cases()
    if args.case_id:
        cases = [(request, expected) for request, expected in cases if expected.case_id in args.case_id]
    if not cases or args.repetitions < 1:
        parser.error("Use known case IDs and positive repetitions")
    password = secrets.token_hex(16)
    directory = Path("logs/experiment_6_stage_1") / str(uuid4())
    observer_context = nullcontext(None)
    rows = []
    with (nullcontext(DatabaseConfig()) if args.plan_only else isolated_mysql(observer_password=password)) as db:
        if not args.plan_only:
            observer_context = pymysql.connect(host=db.host, port=db.port, user="observer", password=password, autocommit=True,
                                               connect_timeout=3, read_timeout=4, write_timeout=4)
        config = RunConfig(repair_enabled=False)
        sql_executor = SQLExecutor(db, config.max_rows)
        engine = WorkflowExecutor(sql_executor, config, scheduler=make_scheduler("dag_parallel", 4))
        metadata = {**invocation_metadata(), "git_commit": git_value("rev-parse", "HEAD"), "mode": args.mode,
                    "python_version": python_version(), "mysql_version": None if args.plan_only else check_database(db),
                    "seed_sha256": sha256(Path("data/init_demo.sql").read_bytes()).hexdigest(),
                    "benchmark_sha256": sha256(Path("data/auto_dag_benchmark.json").read_bytes()).hexdigest(),
                    "expectations_sha256": sha256(Path("data/auto_dag_expectations.json").read_bytes()).hexdigest(),
                    "target_sql_enabled": not args.plan_only, "max_workers": 4}
        root = ExperimentLogger(directory, (db.password.get_secret_value(), password))
        root.write_json("experiment_metadata.json", metadata)
        print(directory, flush=True)
        with observer_context as observer:
            for repetition in range(1, args.repetitions + 1):
                for request, expected in cases:
                    started = monotonic()
                    fault = MockLLM(lambda *_: LLMReply("invalid json")) if args.mode == "mock" and expected.fault == "invalid_json" else None
                    coordinator = AutoDAGCoordinator(args.mode, db.name, Limits(), client=fault)
                    before = len(target_receipts(observer, "SELECT /* auto6\\_%")) if observer else 0
                    result = coordinator.plan(request)
                    logger = ExperimentLogger(directory / result.state.run_id, tuple(root.secrets))
                    log_planning(logger, request, result, metadata)
                    run, _ = execute_and_log(coordinator, result, engine, logger) if observer else (None, None)
                    observed = target_receipts(observer, "SELECT /* auto6\\_%")[before:] if observer else []
                    evidence = verify_evidence(request, result, run, logger.directory)
                    known_receipts = [task.execution.io.session_id for task in run.workflow.task_results.values()
                                      if task.execution and task.execution.io.submitted] if run and run.workflow else []
                    if observer and Counter(thread for thread, _ in observed) != Counter(known_receipts):
                        evidence.append("server_receipts_mismatch")
                    if observer:
                        logger.write_json("server_receipts.json", {"target_receipts": [{"session_id": thread,
                            "tag": sql.split("*/", 1)[0].split()[-1], "sql_sha256": sha256(sql.encode()).hexdigest()}
                            for thread, sql in observed]})
                    quality = plan_quality(result, expected, args.mode)
                    execution = execution_quality(result, run, request, expected.references, sql_executor, config.sql_timeout)
                    goal = (run.status == "COMPLETED" and run.goal_status == "SUPPORTED" and execution["reference_correct"] is True) if run else None
                    passed = (quality["plan_pass"] and not evidence and not execution["runtime_evidence"]
                              and execution["dependency_compliance"] is not False and execution["actual_bindings_matched"] == execution["actual_bindings_total"]
                              and (args.plan_only or quality["expected_status"] != "COMMITTED" or goal is True))
                    calls = (result.session.calls if result.session else []) + (run.model_calls if run else [])
                    row = {"case_id": expected.case_id, "run_id": result.state.run_id, "repetition": repetition, "passed": passed,
                           "holdout": expected.holdout, "fault": expected.fault, **quality, **execution, "goal_correct": goal,
                           "evidence_issues": evidence, "requested_tasks": len(request.tasks), "model_calls": len(calls),
                           **{name: sum(getattr(call, attr) or 0 for call in calls) if any(getattr(call, attr) is not None for call in calls) else None
                              for name, attr in (("input_tokens", "input_tokens"), ("output_tokens", "output_tokens"), ("total_tokens", "tokens"))},
                           "target_receipts": len(observed) if observer else None,
                           "violation_sql_submissions": len(observed) if not result.commit else 0,
                           "elapsed_ms": (monotonic() - started) * 1000,
                           **{phase + "_ms": result.timings_ms.get(phase) for phase in ("analysis", "planning", "validation", "build", "review")}}
                    rows.append(row)
                    print(repetition, expected.case_id, result.status, "PASS" if passed else "FAIL", flush=True)
        root.log_summary(rows)
        summary = summarize(rows)
        summary["natural_cases"] = summarize([row for row in rows if not row["fault"]])
        summary["fault_cases"] = summarize([row for row in rows if row["fault"]])
        summary["holdout_cases"] = summarize([row for row in rows if row["holdout"]])
        root.write_json("experiment_summary.json", summary)
        print(json_text(summary, indent=2))
    return int(summary["cases_run"] != summary["cases_passed"])


if __name__ == "__main__":
    raise SystemExit(main())
