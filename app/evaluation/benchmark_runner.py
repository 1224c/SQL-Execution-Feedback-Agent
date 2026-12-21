from collections.abc import Callable
from pathlib import Path
from uuid import uuid4

from pydantic import TypeAdapter

from app.agent.orchestrator import Orchestrator
from app.database.sql_validator import validate_sql
from app.evaluation.metrics import summarize
from app.evaluation.result_comparator import ResultComparator
from app.schemas import BenchmarkCase, ErrorType, ExecutionResult, RunResult, Strategy
from app.utils.logger import ExperimentLogger


def load_cases(path: Path) -> list[BenchmarkCase]:
    cases = TypeAdapter(list[BenchmarkCase]).validate_json(path.read_text(encoding="utf-8-sig"))
    if not cases or len({case.case_id for case in cases}) != len(cases):
        raise ValueError("Benchmark requires nonempty and unique case identifiers")
    return cases


class BenchmarkRunner:
    def __init__(
        self, orchestrator: Orchestrator, execute_reference: Callable[[str, float], ExecutionResult],
        logger: ExperimentLogger, context: dict,
    ):
        self.orchestrator = orchestrator
        self.execute_reference = execute_reference
        self.logger = logger
        self.context = context
        self.comparator = ResultComparator()

    def run(
        self, cases: list[BenchmarkCase], strategies: list[Strategy], repetitions: int,
    ) -> list[dict]:
        if not cases or not strategies or repetitions < 1 or len(set(strategies)) != len(strategies):
            raise ValueError("Benchmark requires cases, unique strategies and at least one repetition")
        experiment_id = str(uuid4())
        by_strategy: dict[Strategy, list[RunResult]] = {strategy: [] for strategy in strategies}
        for repetition in range(1, repetitions + 1):
            for index, case in enumerate(cases):
                # 交替策略顺序以减小固定先后顺序的缓存偏差。评价过程不进入 Agent 计时。
                offset = (index + repetition - 1) % len(strategies)
                order = strategies[offset:] + strategies[:offset]
                batch = [
                    self.orchestrator.run(case.initial_sql, case.task_description, strategy) for strategy in order
                ]
                validation = validate_sql(case.reference_sql, self.orchestrator.database_name)
                if validation.expression is None:
                    ordered = False
                    reference = ExecutionResult(
                        success=False, stage="validation", source="validator",
                        error_type=ErrorType.SAFETY_ERROR, error_message=validation.error,
                    )
                else:
                    ordered = bool(validation.expression.args.get("order"))
                    reference = self.execute_reference(case.reference_sql, self.orchestrator.config.sql_timeout)
                for result in batch:
                    result.experiment_id = experiment_id
                    result.case_id = case.case_id
                    result.repetition = repetition
                    actual = result.result if result.final_status == "success" else ExecutionResult(success=False)
                    comparison = self.comparator.compare(actual, reference, ordered=ordered)
                    result.result_correct = comparison.correct
                    result.evaluation_reason = comparison.reason
                    context = {
                        **self.context,
                        "error_category": case.error_category,
                        "reference_ordered": ordered,
                        "reference_error_code": reference.error_code,
                        "reference_error_message": reference.error_message,
                        "reference_rows_read": reference.row_count,
                    }
                    self.logger.log_run(result, context)
                    by_strategy[result.strategy].append(result)
        rows = [
            {"experiment_id": experiment_id, "strategy": strategy.value, **summarize(runs)}
            for strategy, runs in by_strategy.items()
        ]
        self.logger.log_summary(rows)
        return rows
