import json
from threading import Event

import pytest

from app.agent.decision_maker import DecisionMaker
from app.agent.feedback_analyzer import analyze
from app.agent.llm_client import LLMReply, MockLLM
from app.agent.orchestrator import Orchestrator
from app.agent.sql_repairer import SQLRepairer
from app.config import RunConfig
from app.schemas import Action, ExecutionIO, ExecutionResult, Strategy

INITIAL = "SELECT employee_age FROM employee"
FIXED = "SELECT age FROM employee"
RECEIVED = ExecutionIO(driver_entered=True, send_status="server_confirmed")
MISSING = ExecutionResult(success=False, error_code=1054, error_message="Unknown column employee_age", io=RECEIVED)
SUCCESS = ExecutionResult(success=True, columns=["age"], rows=[(28,)], io=RECEIVED)


def test_single_sql_adapter_exception_is_structured_and_sanitized():
    def broken(sql, timeout):
        raise RuntimeError("secret-adapter-diagnostic")

    outcome = Orchestrator(broken, RunConfig()).run("SELECT 1")
    assert outcome.final_status == "terminated" and outcome.executor_calls == 1 and outcome.total_attempts == 0
    assert outcome.attempts[0].feedback.io.internal_error_type == "RuntimeError"
    assert outcome.attempts[0].feedback.source == "client"
    assert "secret-adapter-diagnostic" not in outcome.model_dump_json()


def reply(sql=FIXED, *, action="REPAIR", confidence=0.95, clarify=False):
    return LLMReply(json.dumps({
        "action": action, "repaired_sql": sql, "reason": "年龄字段是 age",
        "confidence": confidence, "assumptions": [], "needs_clarification": clarify,
    }), tokens=42)


@pytest.mark.parametrize(("success", "code", "repairs", "retries", "expected"), [
    (True, None, 0, 0, Action.ACCEPT),
    (False, 1054, 0, 0, Action.REPAIR),
    (False, 2003, 0, 0, Action.RETRY),
    (False, 2003, 0, 1, Action.TERMINATE),
    (False, 1142, 0, 0, Action.TERMINATE),
    (False, 3024, 0, 0, Action.TERMINATE),
    (False, 1054, 3, 0, Action.TERMINATE),
])
def test_decisions(success, code, repairs, retries, expected):
    feedback = analyze(ExecutionResult(success=success, error_code=code))
    decision = DecisionMaker().decide(feedback, Strategy.FEEDBACK_REPAIR, RunConfig(), repairs, retries, 1)
    assert decision.action == expected


@pytest.fixture
def make_agent():
    def build(model_reply, *, responses=None, config=None, llm_timeout=1):
        calls = {"sql": [], "prompts": [], "schema": []}
        iterator = iter(responses or [MISSING, SUCCESS])

        def execute(sql, timeout):
            assert timeout > 0
            calls["sql"].append(sql)
            return next(iterator)

        def schema(timeout):
            assert timeout > 0
            calls["schema"].append(timeout)
            return "Table: employee\nColumns:\n- age: INT"

        def model(system, user, timeout):
            calls["prompts"].append(json.loads(user))
            return model_reply(system, user, timeout) if callable(model_reply) else model_reply

        return Orchestrator(
            execute, config or RunConfig(), read_schema=schema,
            repairer=SQLRepairer(MockLLM(model), llm_timeout),
        ), calls
    return build


def test_happy_path_and_initial_sql(make_agent):
    agent, calls = make_agent(reply())
    result = agent.run(INITIAL, "查询年龄")
    assert result.final_status == "success"
    assert result.initial_sql == INITIAL and result.final_sql == FIXED
    assert calls["sql"] == [INITIAL, FIXED]
    assert [attempt.action for attempt in result.attempts] == [Action.REPAIR, Action.ACCEPT]
    assert calls["prompts"][0]["initial_sql"] == INITIAL
    assert calls["prompts"][0]["repair_number"] == 1
    assert "Table: employee" in calls["prompts"][0]["database_schema"]
    assert result.total_llm_tokens == 42


@pytest.mark.parametrize(("model_reply", "reason"), [
    (LLMReply("not JSON", 5), "invalid_llm_response"),
    (reply("DELETE FROM employee"), "unsafe_repair"),
    (reply(None, action="TERMINATE", clarify=True), "clarification_needed"),
    (reply(confidence=0.2), "low_repair_confidence"),
    (reply(INITIAL + " -- same query"), "duplicate_repair"),
])
def test_stops_without_executing_bad_candidate(make_agent, model_reply, reason):
    agent, calls = make_agent(model_reply)
    result = agent.run(INITIAL)
    assert result.final_status == "terminated"
    assert result.termination_reason == reason
    assert result.repair_count == 1
    assert calls["sql"] == [INITIAL]
    assert result.final_sql == INITIAL


def test_direct_never_reads_schema_or_calls_llm(make_agent):
    agent, calls = make_agent(reply())
    result = agent.run(INITIAL, strategy=Strategy.DIRECT)
    assert not calls["schema"] and not calls["prompts"]
    assert result.total_attempts == 1
    assert result.attempts[0].action == Action.TERMINATE


@pytest.mark.parametrize("repair_enabled", [True, False])
def test_transient_retry_does_not_call_model(make_agent, repair_enabled):
    agent, calls = make_agent(
        reply(), responses=[ExecutionResult(success=False, error_code=2003), SUCCESS],
        config=RunConfig(repair_enabled=repair_enabled),
    )
    result = agent.run(FIXED)
    assert result.final_status == "success"
    assert result.retry_count == 1
    assert calls["sql"] == [FIXED, FIXED]
    assert not calls["prompts"]


@pytest.mark.parametrize("enabled", [False, True])
def test_repair_requested_without_repair_call(make_agent, enabled):
    agent, calls = make_agent(reply(), config=RunConfig(repair_enabled=enabled))
    if enabled:
        agent.repairer = None
    result = agent.run(INITIAL)
    reason = "repair_unavailable" if enabled else "repair_disabled"
    assert result.final_status == "terminated"
    assert result.termination_reason == reason
    assert result.repair_count == 0
    assert result.attempts[0].action == Action.REPAIR
    assert result.attempts[0].repair_error == reason
    assert result.attempts[0].feedback.error_code == 1054
    assert calls == {"sql": [INITIAL], "prompts": [], "schema": []}


def test_session_failure_does_not_request_query_repair():
    feedback = analyze(ExecutionResult(success=False, stage="session", source="mysql", error_code=1054))
    decision = DecisionMaker().decide(feedback, Strategy.FEEDBACK_REPAIR, RunConfig(), 0, 0, 5)
    assert decision.action == Action.TERMINATE


@pytest.mark.parametrize(("source", "code", "remaining", "used", "reason"), [
    ("mysql", 3024, 6, 0, "timeout_retry_budget_available"),
    ("mysql", 3024, 4, 0, "insufficient_time_for_retry"),
    ("mysql", 3024, 6, 1, "timeout_retry_limit"),
    ("client", None, 6, 0, "timeout_unconfirmed"),
    ("mysql", 3024, 0, 0, "task_budget_exhausted"),
])
def test_timeout_budget(source, code, remaining, used, reason):
    feedback = analyze(ExecutionResult(success=False, source=source, error_code=code, error_type="TIMEOUT"))
    config = RunConfig(max_timeout_retries=1, max_retries=2, sql_timeout=5)
    decision = DecisionMaker().decide(feedback, Strategy.FEEDBACK_REPAIR, config, 0, used, remaining, used)
    assert decision.reason == reason
    assert decision.action == (Action.RETRY if reason == "timeout_retry_budget_available" else Action.TERMINATE)


def test_empty_result_accepted_and_identified(make_agent):
    agent, calls = make_agent(reply(), responses=[ExecutionResult(success=True)])
    run = agent.run(FIXED)
    assert run.attempts[0].action == Action.ACCEPT
    assert run.attempts[0].decision_reason == "empty_result"
    assert not calls["prompts"]


def test_unsafe_initial_never_reaches_backend(make_agent):
    agent, calls = make_agent(reply())
    result = agent.run("DROP TABLE employee")
    assert not calls["sql"] and not calls["prompts"]
    assert not result.attempts[0].submitted
    assert result.attempts[0].feedback.stage == "validation"
    assert result.attempts[0].feedback.source == "validator"
    assert result.attempts[0].feedback.error_code is None
    assert result.total_attempts == 0


def test_connect_failure_is_not_query_submission(make_agent):
    failure = ExecutionResult(success=False, stage="connection", source="driver", error_code=2003)
    agent, calls = make_agent(reply(), responses=[failure])
    run = agent.run("SELECT 1", strategy=Strategy.DIRECT)
    assert calls["sql"] == ["SELECT 1"]
    assert run.total_attempts == 0
    assert not run.attempts[0].submitted
    assert run.attempts[0].feedback.stage == "connection"
    assert run.attempts[0].feedback.source == "driver"


def test_repair_history_and_budget(make_agent):
    second = "SELECT id FROM employee"
    responses = iter([reply(), reply(second)])
    agent, calls = make_agent(
        lambda *_: next(responses), responses=[MISSING, MISSING, MISSING],
        config=RunConfig(max_repairs=2),
    )
    result = agent.run(INITIAL)
    assert result.termination_reason == "repair_limit_reached"
    assert calls["sql"] == [INITIAL, FIXED, second]
    assert len(calls["schema"]) == 1
    assert calls["prompts"][1]["attempt_history"][0]["repair_proposal"]["repaired_sql"] == FIXED
    assert result.repair_count == 2


def test_wall_clock_budget_caps_model_wait(make_agent):
    unblock = Event()
    entered = Event()

    def slow_model(system, user, timeout):
        entered.set()
        assert timeout <= 0.2
        unblock.wait(3)
        return reply()

    agent, calls = make_agent(slow_model, config=RunConfig(task_timeout=0.2))
    try:
        result = agent.run(INITIAL)
    finally:
        unblock.set()
    assert entered.is_set()
    assert result.termination_reason in {"task_budget_exhausted", "llm_timeout"}
    assert result.total_execution_time_ms < 1000
    assert calls["sql"] == [INITIAL]
