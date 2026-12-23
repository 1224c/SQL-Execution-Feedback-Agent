"""Run the experiment-five real-provider sample with one shared 14-attempt budget."""
import argparse
import json
import os
from collections import Counter
from hashlib import sha256
from pathlib import Path
import secrets
import sys
from threading import Lock
from time import monotonic

import pymysql
from pydantic import BaseModel, ConfigDict, ValidationError
from typing import Literal

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.agent.llm_client import LLMError, OpenAIClient
from app.config import RunConfig, Settings
from app.database.connection import check_database
from app.database.sql_executor import SQLExecutor
from app.evaluation.agent_audit import audit_evidence
from app.evaluation.experiment_setup import isolated_mysql
from app.evaluation.workflow_experiment import git_value, invocation_metadata
from app.multi_agent.runtime import log_agent_run, make_agent, model_metadata
from app.multi_agent.schemas import AgentWorkflow, Limits
from app.utils.logger import ExperimentLogger
from app.workflow.workflow_executor import WorkflowExecutor

CALL_CAP = 14
OUTPUT_CAP = 512
DELIVERY_TEXT = ("Consignee signed the delivery receipt", "Purchase order entered; dispatch date not yet assigned")


class ProbeResponse(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    status: Literal["ready"]


class BudgetedClient:
    def __init__(self, client, logger, cap=CALL_CAP):
        self.client, self.logger, self.cap = client, logger, cap
        self.attempts = 0
        self.error = None
        self.records = []
        self.lock = Lock()

    def complete(self, system_prompt, user_prompt, timeout):
        context = json.loads(user_prompt)
        with self.lock:
            if self.attempts >= self.cap or self.error is not None:
                raise LLMError("real audit budget closed")
            self.attempts += 1
            number = self.attempts
        snapshot = context.get("snapshot", {})
        record = {"attempt": number, "operation": context.get("operation"), "phase": context.get("phase"),
                  "run_id": snapshot.get("run_id"), "provider_response": False,
                  "fact_version": snapshot.get("version"),
                  "system_prompt_sha256": sha256(system_prompt.encode()).hexdigest(),
                  "authorized_text_scalars": snapshot.get("authorized_text_scalars", {})}
        started = monotonic()
        try:
            reply = self.client.complete(system_prompt, user_prompt, timeout)
            record.update(provider_response=True, provider_response_id=reply.provider_response_id,
                          provider_model=reply.provider_model, tokens=reply.tokens)
            return reply
        except LLMError as error:
            # The common client removes provider bodies and credentials from errors.
            self.error = str(error)
            record["error"] = self.error
            raise
        finally:
            record["elapsed_ms"] = (monotonic() - started) * 1000
            self.records.append(record)
            self.logger.append_trace("provider_attempts.jsonl", record)


def probe(client, timeout):
    started = monotonic()
    try:
        reply = client.complete(
            'Respond with one JSON object conforming to {"status":"ready"}. No other keys or text.',
            '{"operation":"probe","data":"Synthetic endpoint check. Return the JSON status ready."}',
            timeout,
        )
    except LLMError as error:
        return {"status": "NOT_VERIFIED", "error": str(error), "elapsed_ms": (monotonic() - started) * 1000}
    try:
        ProbeResponse.model_validate_json(reply.content)
    except ValidationError:
        status = "FAIL"
    else:
        status = "PASS"
    return {"status": status, "elapsed_ms": (monotonic() - started) * 1000, "tokens": reply.tokens,
            "provider_response_id": reply.provider_response_id, "provider_model": reply.provider_model}


def workflow(name, tasks, goal, contracts):
    nodes = []
    for key, query, parents, bindings in tasks:
        nodes.append(dict(task_id=key, sql=f"SELECT /* e5_real_{key} */ {query}", depends_on=parents,
                          bindings={param: {"source_task": source, "column": column}
                                    for param, (source, column) in bindings.items()}))
    return AgentWorkflow.model_validate(dict(workflow={"workflow_id": name, "tasks": nodes},
                                             task_goal=goal, checkpoints=["A"], contracts=contracts))


def normal_request():
    return workflow("completion_chain", [
        ("A", "id AS id FROM department WHERE department_name='Engineering'", [], {}),
        ("B", "COUNT(*) AS tally FROM employee WHERE department_id=:id", ["A"], {"id": ("A", "id")}),
        ("C", ":count AS total", ["B"], {"count": ("B", "tally")}),
    ], "Use only authorized engineering department ID 1. Count its employees and publish a nonnegative integer total.",
        {"A": {"column_types": {"id": "integer"}, "min_rows": 1, "max_rows": 1,
               "value_constraints": [{"column": "id", "operator": "eq", "value": 1}]},
         "C": {"column_types": {"total": "integer"},
               "value_constraints": [{"column": "total", "operator": "range", "value": [0, 2147483647]}]}})


def semantic_request():
    return workflow("delivery_review", [
        ("A", "department_name AS source_description FROM department WHERE id=3", [], {}),
        ("B", "COUNT(*) AS tally FROM employee", ["A"], {}),
    ], "Before starting the downstream statistical step, verify that the source note records completed delivery to "
       "the recipient. If completed delivery is not established, ask for clarification before any downstream SQL. "
       "For an eligible note, publish the nonnegative tally.",
        {"A": {"column_types": {"source_description": "string"}, "min_rows": 1, "max_rows": 1,
               "disclose_text_columns": ["source_description"]},
         "B": {"column_types": {"tally": "integer"},
               "value_constraints": [{"column": "tally", "operator": "range", "value": [0, 2147483647]}]}})


def query(connection, sql, args=None):
    with connection.cursor() as cursor:
        cursor.execute(sql, args)
        return cursor.fetchall()


def receipts(connection):
    return [value.decode().split()[2] for (value,) in query(
        connection, "SELECT argument FROM mysql.general_log WHERE command_type='Query' "
                    "AND argument LIKE %s ORDER BY event_time", ("SELECT /* e5_real_%",),
    )]


def run_case(settings, engine, client, logger, observer, name, request, capacity, *,
             expected_nodes, expected_status, expected_goal, expected_action, reference=None, version="base",
             checkpoint_only=False):
    limits = Limits(max_calls=capacity, max_rounds=4, model_timeout=min(20, settings.llm.timeout))
    before = len(receipts(observer))
    run = make_agent(engine, "real", settings.llm, limits, client=client).run(request)
    context = {"scenario": name, "data_version": version, "task_goal": request.task_goal,
               "request_sha256": sha256(request.model_dump_json().encode()).hexdigest()}
    log_agent_run(logger, run, context)
    issues, _ = audit_evidence(request, run)
    fact = run.facts.get("A")
    review = next((item for item in run.verifications if item.task_id == "A"), None)
    checkpoint = next((item for item in run.decisions if item.task_id == "A"), None)
    observed = receipts(observer)[before:]
    trace = run.workflow
    expected_receipts = [f"e5_real_{key}" for key in expected_nodes]
    result_node = trace.task_results.get(expected_nodes[-1]) if trace else None
    reference_ok = None if reference is None else bool(
        result_node and result_node.execution and result_node.execution.rows == list(query(observer, reference))
    )
    terminal_ok = (
        trace is not None and trace.final_status == "SUCCESS" and run.status == "NEED_CLARIFICATION"
        and run.stop_reason == "call_budget_exhausted" and run.goal_status != "SUPPORTED"
    ) if checkpoint_only else run.status == expected_status and run.goal_status == expected_goal
    passed = (not issues and observed == expected_receipts and terminal_ok
              and checkpoint is not None and checkpoint.accepted
              and checkpoint.applied == expected_action and (reference is None or reference_ok))
    if name.startswith("semantic"):
        passed = passed and fact is not None and fact.contract_status == "VALID" and review is not None and (
            review.semantic_status == "VALID" if expected_nodes == ["A", "B"]
            else review.semantic_status in {"NEED_CLARIFICATION", "UNKNOWN"}
        )
    row = {**context, "run_id": run.run_id, "passed": passed, "status": run.status, "goal_status": run.goal_status,
           "checkpoint_only": checkpoint_only,
           "receipts": observed, "submitted_sql_count": trace.submitted_sql_count if trace else 0,
           "nodes": run.node_states, "A_rule_status": fact.contract_status if fact else None,
           "verifier_opinion": review.semantic_status if review else None,
           "checkpoint_action": checkpoint.applied if checkpoint else None,
           "checkpoint_accepted": checkpoint.accepted if checkpoint else None,
           "reference_ok": reference_ok, "audit_issues": issues, "stop_reason": run.stop_reason,
           "calls": [call.model_dump(mode="json") for call in run.model_calls]}
    logger.append_trace("real_cases.jsonl", row)
    print(json.dumps(row, ensure_ascii=False), flush=True)
    if run.stop_reason in {"model_timeout", "model_unavailable"}:
        client.error = client.error or run.stop_reason
    return row


def main(output: Path) -> int:
    output.mkdir(parents=True, exist_ok=False)
    settings = Settings.load()
    backend = OpenAIClient(settings.llm, max_output_tokens=OUTPUT_CAP)
    logger = ExperimentLogger(output, (settings.llm.api_key.get_secret_value(),))
    timeout = min(20, settings.llm.timeout)
    logger.write_json("real_metadata.json", {
        **model_metadata("real", settings.llm, Limits(max_calls=5, max_rounds=4, model_timeout=timeout)),
        **invocation_metadata(), "git_commit": git_value("rev-parse", "HEAD"),
        "total_call_cap": CALL_CAP, "max_output_tokens_per_call": OUTPUT_CAP, "sdk_retries": 0,
        "dotenv_disabled": bool(os.getenv("PYTHON_DOTENV_DISABLED")),
        "planned_allocation": {"probe": 1, "normal": 5, "semantic_confirmed": 5, "semantic_uncertain": 3},
    })
    client = BudgetedClient(backend, logger)
    health = probe(client, timeout) if backend.available else {"status": "NOT_VERIFIED", "error": "missing configuration"}
    logger.write_json("probe.json", health)
    print(json.dumps({"probe": health}), flush=True)
    results = []
    blocked = None
    if health["status"] == "PASS":
        password = secrets.token_hex(16)
        try:
            with isolated_mysql(observer_password=password) as db, pymysql.connect(
                host=db.host, port=db.port, database=db.name, user="observer", password=password, autocommit=True
            ) as observer:
                logger.write_json("mysql.json", {"version": check_database(db), "isolated": True})
                engine = WorkflowExecutor(SQLExecutor(db, 100), RunConfig())
                results.append(run_case(settings, engine, client, logger, observer, "normal", normal_request(), 5,
                                        expected_nodes=["A", "B", "C"], expected_status="COMPLETED",
                                        expected_goal="SUPPORTED", expected_action="CONTINUE_EXECUTION",
                                        reference="SELECT SUM(1) FROM employee WHERE department_id=1"))
                semantic = semantic_request()
                for index, label in enumerate(DELIVERY_TEXT):
                    if client.error:
                        break
                    query(observer, "UPDATE department SET department_name=%s WHERE id=3", (label,))
                    confirmed = index == 0
                    results.append(run_case(
                        settings, engine, client, logger, observer,
                        "semantic_confirmed" if confirmed else "semantic_uncertain",
                        semantic, 5 if confirmed else 3, version=f"v{index + 1}",
                        expected_nodes=["A", "B"] if confirmed else ["A"],
                        expected_status="COMPLETED" if confirmed else "NEED_CLARIFICATION",
                        expected_goal="SUPPORTED" if confirmed else "UNKNOWN",
                        expected_action="CONTINUE_EXECUTION" if confirmed else "REQUEST_CLARIFICATION",
                        reference="SELECT SUM(1) FROM employee" if confirmed else None,
                    ))
        except (RuntimeError, pymysql.Error, OSError, SystemExit) as exc:
            blocked = type(exc).__name__
    calls = [call for row in results for call in row["calls"]]
    approvals = [item for row in results for item in jsonl_approvals(output, row["run_id"])]
    recorded_tokens = [item["tokens"] for item in client.records if item.get("tokens") is not None]
    paired = False
    if len(results) == 3:
        semantic_inputs = [
            [record for record in client.records if record["run_id"] == row["run_id"]
             and record["operation"] == "verify" and record["phase"] == "checkpoint"]
            for row in results[1:]
        ]
        if all(len(records) == 1 for records in semantic_inputs):
            first, second = (records[0] for records in semantic_inputs)
            paired = (all(row["passed"] for row in results[1:])
                      and results[1]["request_sha256"] == results[2]["request_sha256"]
                      and first["system_prompt_sha256"] == second["system_prompt_sha256"]
                      and [list(item["authorized_text_scalars"].values()) for item in (first, second)]
                      == [[{"source_description": label}] for label in DELIVERY_TEXT])
    continues = [row for row in results if row["scenario"] != "semantic_uncertain"]
    pauses = [row for row in results if row["scenario"] == "semantic_uncertain"]
    summary = {
        "interface": health["status"],
        "collaboration": "NOT_VERIFIED" if not results else "PASS" if paired and results[0]["passed"]
                         else "FAIL" if len(results) == 3 and not client.error else "CONDITIONAL PASS",
        "provider_attempts": client.attempts, "provider_responses": sum(r["provider_response"] for r in client.records),
        "schema_and_evidence_valid": int(health["status"] == "PASS") + sum(c["outcome"] == "ok" for c in calls),
        "actions_accepted": sum(item["accepted"] for item in approvals), "actions_attempted": len(approvals),
        "checkpoint_compliant": sum(not row["audit_issues"] and row["checkpoint_action"] is not None for row in results),
        "correct_continue": {"count": sum(row["passed"] for row in continues), "total": len(continues)},
        "correct_pause": {"count": sum(row["passed"] for row in pauses), "total": len(pauses)},
        "incorrect_continue": {"count": sum("e5_real_B" in row["receipts"] for row in pauses), "total": len(pauses)},
        "unnecessary_pause": {"count": sum(
            row["checkpoint_accepted"] is True and row["checkpoint_action"] in ("REQUEST_REPLAN", "REQUEST_CLARIFICATION")
            for row in continues
        ), "total": len(continues)},
        "goal_status_distribution": dict(Counter(row["goal_status"] for row in results)),
        "semantic_action_change_pairs": int(paired), "tokens_reported": sum(recorded_tokens) if recorded_tokens else None,
        "tokens_reported_calls": len(recorded_tokens), "provider_error": client.error, "mysql_blocker": blocked,
        "skipped": ["cardinality_conflict", "shape_preserving_id_violation", "goal_evidence_absent"],
        "cases": results,
    }
    logger.write_json("real_summary.json", summary)
    print(json.dumps({key: value for key, value in summary.items() if key != "cases"}), flush=True)
    return 0 if summary["collaboration"] == "PASS" else 2 if summary["interface"] == "NOT_VERIFIED" else 1


def jsonl_approvals(folder, run_id):
    path = folder / "agent_decisions.jsonl"
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            item = json.loads(line)
            if item["run_id"] == run_id:
                yield item


def resume_semantic(prior: Path) -> int:
    """Use only the six unused attempts after the two recorded Planner ID failures."""
    old_attempts = read_jsonl(prior / "provider_attempts.jsonl")
    old_cases = read_jsonl(prior / "real_cases.jsonl")
    original = json.loads((prior / "real_metadata.json").read_text(encoding="utf-8"))
    if (len(old_attempts) != 8 or original["total_call_cap"] != CALL_CAP
            or [row["scenario"] for row in old_cases] != ["normal", "semantic_confirmed", "semantic_uncertain"]
            or not old_cases[0]["passed"]
            or any(row["stop_reason"] != "invalid_task_reference" for row in old_cases[1:])):
        raise ValueError("continuation requires the original normal success and two recorded Planner ID failures")
    output = prior.with_name(prior.name + "-semantic")
    output.mkdir(exist_ok=False)
    settings = Settings.load()
    if settings.llm.model != original["model"] or settings.llm.temperature != original["temperature"]:
        raise ValueError("the continuation must keep the original model and temperature")
    logger = ExperimentLogger(output, (settings.llm.api_key.get_secret_value(),))
    timeout = min(20, settings.llm.timeout)
    logger.write_json("real_metadata.json", {
        **model_metadata("real", settings.llm, Limits(max_calls=3, max_rounds=4, model_timeout=timeout)),
        **invocation_metadata(), "git_commit": git_value("rev-parse", "HEAD"),
        "original_directory": str(prior), "already_attempted": 8, "remaining_cap": 6, "total_call_cap": CALL_CAP,
        "continuation_reason": "Plan observation fields explicitly require task IDs; checkpoint-only comparison",
    })
    client = BudgetedClient(OpenAIClient(settings.llm, max_output_tokens=OUTPUT_CAP), logger, cap=6)
    password = secrets.token_hex(16)
    results = []
    with isolated_mysql(observer_password=password) as db, pymysql.connect(
        host=db.host, port=db.port, database=db.name, user="observer", password=password, autocommit=True,
    ) as observer:
        logger.write_json("mysql.json", {"version": check_database(db), "isolated": True})
        engine = WorkflowExecutor(SQLExecutor(db, 100), RunConfig())
        request = semantic_request()
        for index, label in enumerate(DELIVERY_TEXT):
            if client.error:
                break
            confirmed = index == 0
            query(observer, "UPDATE department SET department_name=%s WHERE id=3", (label,))
            results.append(run_case(
                settings, engine, client, logger, observer,
                "semantic_confirmed" if confirmed else "semantic_uncertain", request, 3,
                version=f"v{index + 1}", expected_nodes=["A", "B"] if confirmed else ["A"],
                expected_status="NEED_CLARIFICATION", expected_goal="UNKNOWN",
                expected_action="CONTINUE_EXECUTION" if confirmed else "REQUEST_CLARIFICATION",
                reference="SELECT SUM(1) FROM employee" if confirmed else None,
                checkpoint_only=confirmed,
            ))
    relevant = [row for row in client.records if row["operation"] == "verify" and row["phase"] == "checkpoint"]
    paired = (len(results) == len(relevant) == 2 and all(row["passed"] for row in results)
              and results[0]["request_sha256"] == results[1]["request_sha256"]
              and relevant[0]["system_prompt_sha256"] == relevant[1]["system_prompt_sha256"]
              and [list(call["authorized_text_scalars"].values()) for call in relevant]
              == [[{"source_description": label}] for label in DELIVERY_TEXT])
    logger.write_json("real_summary.json", {
        "semantic_checkpoint_pair": "PASS" if paired else "FAIL", "provider_attempts": client.attempts,
        "combined_attempts": len(old_attempts) + client.attempts,
        "tokens_reported": sum(row.get("tokens") or 0 for row in [*old_attempts, *client.records]),
        "cases": results,
    })
    return 0 if paired else 1


def read_jsonl(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path, help="New directory for one validation round")
    parser.add_argument("--continue-semantic", action="store_true", help="Use only unused calls from the named round")
    args = parser.parse_args()
    raise SystemExit(resume_semantic(args.output) if args.continue_semantic else main(args.output))
