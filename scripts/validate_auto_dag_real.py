"""Pre-registered Experiment 6 plan-only sample. Dry run is the default."""
import argparse
from pathlib import Path
import sys
from threading import Lock
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.agent.llm_client import LLMError, OpenAIClient
from app.auto_dag.coordinator import AutoDAGCoordinator
from app.auto_dag.runtime import execute_and_log, log_planning
from app.config import RunConfig, Settings
from app.database.sql_executor import SQLExecutor
from app.evaluation.auto_dag_experiment import execution_quality, plan_quality, read_cases, verify_evidence
from app.evaluation.experiment_setup import isolated_mysql
from app.multi_agent.schemas import Limits
from app.utils.logger import ExperimentLogger
from app.workflow.workflow_executor import WorkflowExecutor


CASES = ("E6-03", "E6-05", "E6-16", "E6-08", "E6-10", "E6-11")
OUTPUT_CAP = 1536


class BoundedProvider:
    def __init__(self, client, budget):
        self.client, self.remaining, self.attempts = client, budget, 0
        self.lock = Lock()

    def complete(self, system_prompt, user_prompt, timeout):
        with self.lock:
            if self.remaining <= 0:
                raise LLMError("experiment_request_budget_exhausted")
            self.remaining -= 1
            self.attempts += 1
        return self.client.complete(system_prompt, user_prompt, timeout)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=Path("logs/experiment_6_stage_1/real"))
    parser.add_argument("--budget", type=int, default=0, help="Explicitly authorized maximum number of paid attempts")
    parser.add_argument("--allow-paid-requests", action="store_true")
    parser.add_argument("--execute-case", choices=("E6-08", "E6-16"), help="Optional isolated workflow after the plan-only sample")
    args = parser.parse_args()
    if not 0 <= args.budget <= 12 or (args.budget > 0) != args.allow_paid_requests or (args.execute_case and not args.budget):
        parser.error("Paid mode requires explicit authorization and a 1–12 attempt budget")
    settings = Settings.load()
    provider = OpenAIClient(settings.llm, max_output_tokens=OUTPUT_CAP)
    if args.allow_paid_requests and not provider.available:
        parser.error("Real LLM is not configured")
    mode = "real" if args.allow_paid_requests else "mock"
    client = BoundedProvider(provider, args.budget) if args.allow_paid_requests else None
    logger = ExperimentLogger(args.output / str(uuid4()), (settings.llm.api_key.get_secret_value(),))
    logger.write_json("sample_metadata.json", {"mode": mode if client else "DRY_RUN_MOCK", "cases": CASES,
                      "provider_configured": provider.available, "attempt_budget": args.budget,
                      "per_request_output_cap": OUTPUT_CAP, "total_output_cap": args.budget * OUTPUT_CAP,
                      "optional_execution": args.execute_case, "sdk_retries": 0})
    cases = {expected.case_id: (request, expected) for request, expected in read_cases()}
    print(logger.directory, flush=True)
    saved = {}
    for case in CASES:
        if client and not client.remaining:
            break
        request, expected = cases[case]
        limits = Limits(max_calls=client.remaining if client else 12, max_rounds=12, model_timeout=settings.llm.timeout)
        coordinator = AutoDAGCoordinator(mode, settings.db.name, limits, client=client, planning_calls=1)
        result = coordinator.plan(request)
        child = ExperimentLogger(logger.directory / case, tuple(logger.secrets))
        log_planning(child, request, result, {"mode": mode if client else "DRY_RUN_MOCK", "phase": "plan_only"})
        quality = plan_quality(result, expected, mode)
        evidence = verify_evidence(request, result, None, child.directory)
        logger.append_trace("sample_cases.jsonl", {"case_id": case, **quality, "evidence_issues": evidence})
        saved[case] = request, expected, coordinator, result, child, quality["plan_pass"] and not evidence
        if any(issue.code in ("model_timeout", "model_unavailable") for issue in result.findings):
            break
    execution_passed = None
    if args.execute_case and len(saved) == len(CASES) and client.remaining >= 5 and saved[args.execute_case][-1]:
        request, expected, coordinator, plan, child, _ = saved[args.execute_case]
        with isolated_mysql() as db:
            config = RunConfig(repair_enabled=False)
            executor = SQLExecutor(db, config.max_rows)
            run, stop = execute_and_log(coordinator, plan, WorkflowExecutor(executor, config), child)
            quality = execution_quality(plan, run, request, expected.references, executor, config.sql_timeout)
            evidence = verify_evidence(request, plan, run, child.directory)
            execution_passed = bool(run and run.status == "COMPLETED" and run.goal_status == "SUPPORTED"
                                    and quality["reference_correct"] and not quality["runtime_evidence"] and not evidence)
            logger.write_json("sample_execution.json", {"case_id": args.execute_case, "stop_reason": stop,
                              **quality, "evidence_issues": evidence, "passed": execution_passed})
    results = [entry[-1] for entry in saved.values()]
    logger.write_json("sample_summary.json", {"mode": mode if client else "DRY_RUN_MOCK", "cases_run": len(results),
                      "cases_passed": sum(results), "paid_attempts": client.attempts if client else 0,
                      "optional_execution_passed": execution_passed,
                      "real_planning_status": "NOT_VERIFIED" if client is None or len(results) != len(CASES)
                      else "PASS" if all(results) else "CONDITIONAL PASS" if any(results) else "FAIL"})
    print(f"Cases {sum(results)}/{len(results)}; paid attempts {client.attempts if client else 0}")
    return int(len(results) != len(CASES) or not all(results) or (args.execute_case is not None and execution_passed is not True))


if __name__ == "__main__":
    raise SystemExit(main())
