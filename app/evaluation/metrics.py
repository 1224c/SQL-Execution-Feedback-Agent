from statistics import fmean

from app.schemas import RunResult


def summarize(runs: list[RunResult]) -> dict[str, int | float | None]:
    count = len(runs)
    successes = sum(run.final_status == "success" for run in runs)
    repairs = sum(run.repair_count for run in runs)
    repaired_successes = sum(run.repair_count > 0 and run.final_status == "success" for run in runs)
    evaluated = [run.result_correct for run in runs if run.result_correct is not None]
    known_token_runs = [
        run for run in runs if all(
            attempt.llm_tokens is not None for attempt in run.attempts if attempt.llm_time_ms is not None
        )
    ]
    return {
        "tasks": count,
        "execution_successes": successes,
        "execution_success_rate": successes / count if count else None,
        "repair_attempts": repairs,
        "successful_repairs": repaired_successes,
        "repair_success_rate": repaired_successes / repairs if repairs else None,
        "correct_results": sum(evaluated),
        "evaluable_tasks": len(evaluated),
        "result_correctness": sum(evaluated) / len(evaluated) if evaluated else None,
        "average_retry_count": fmean(run.retry_count for run in runs) if count else None,
        "average_repair_count": fmean(run.repair_count for run in runs) if count else None,
        "average_execution_latency_ms": fmean(run.total_execution_time_ms for run in runs) if count else None,
        "token_evaluable_tasks": len(known_token_runs),
        "average_llm_tokens": fmean(run.total_llm_tokens for run in known_token_runs) if known_token_runs else None,
        "termination_rate": (count - successes) / count if count else None,
    }
