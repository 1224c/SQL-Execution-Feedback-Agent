import json
import os
import sys
from types import SimpleNamespace

import pytest

from app.agent.llm_client import LLMError, LLMReply, MockLLM, OpenAIClient
from app.config import LLMConfig, RunConfig, Settings
from app.database.sql_executor import SQLExecutor
from app.multi_agent.llm_client import feedback_mock
from app.multi_agent.roles import VerifierAgent
from app.multi_agent.shared_state import SharedWorkflowState
from app.schemas import ExecutionResult
from app.utils.logger import ExperimentLogger
from app.workflow.schemas import TaskResult
from app.workflow.workflow_executor import WorkflowExecutor
from scripts.validate_agent_real import BudgetedClient, DELIVERY_TEXT, normal_request, probe, semantic_request


@pytest.mark.parametrize(("rows", "truncated", "wanted"), [
    ([("Consignee signed", "private note")], False, {"source_description": "Consignee signed"}),
    ([("one", "private note"), ("two", "another")], False, None),
    ([("Consignee signed", "private note")], True, None),
    ([("x" * 97, "private note")], False, None),
    ([("first\nsecond", "private note")], False, None),
])
def test_semantic_text_disclosure_is_limited(rows, truncated, wanted):
    request = semantic_request()
    state = SharedWorkflowState(request)
    result = ExecutionResult(success=True, columns=["source_description", "internal_note"], rows=rows, truncated=truncated)
    task = TaskResult(task_id="A", sql="SELECT 1", depends_on=[], state="SUCCESS", execution=result)
    fact = state.publish(task, VerifierAgent.rules(request, task))
    assert state.snapshot()["authorized_text_scalars"].get(fact.artifact_id) == wanted
    assert "private note" not in json.dumps(state.snapshot())


def test_shared_budget_counts_probe_before_agent_requests(tmp_path):
    client = BudgetedClient(MockLLM(lambda *_: LLMReply('{"status":"ready"}', 7, "id", "provider-model")),
                            ExperimentLogger(tmp_path), cap=2)
    assert probe(client, 1)["tokens"] == 7
    client.complete("agent", '{"operation":"plan"}', 1)
    with pytest.raises(LLMError, match="budget closed"):
        client.complete("agent", '{"operation":"verify"}', 1)
    assert [row["operation"] for row in client.records] == ["probe", "plan"]
    assert client.attempts == 2


def test_provider_metadata_collected_using_same_sdk(monkeypatch):
    sent = {}

    def create(**kwargs):
        sent["request"] = kwargs
        return SimpleNamespace(id="response-1", model="provider-model", usage=SimpleNamespace(total_tokens=19),
                               choices=[SimpleNamespace(message=SimpleNamespace(content='{"status":"ready"}'))])

    class StubSDK:
        def __init__(self, **kwargs):
            sent["client"] = kwargs
            self.chat = SimpleNamespace(completions=SimpleNamespace(create=create))

        def __enter__(self):
            return self

        def __exit__(self, *_):
            return None

    monkeypatch.setitem(sys.modules, "openai", SimpleNamespace(OpenAI=StubSDK, OpenAIError=RuntimeError))
    config = LLMConfig(api_key="test-key", model="deepseek-flash", base_url="https://api.deepseek.com")
    reply = OpenAIClient(config, max_output_tokens=512).complete("Return JSON", "synthetic", 1)
    assert (reply.provider_response_id, reply.provider_model, reply.tokens) == ("response-1", "provider-model", 19)
    assert sent["client"]["max_retries"] == 0
    assert sent["request"]["max_tokens"] == 512
    assert sent["request"]["extra_body"] == {"thinking": {"type": "disabled"}}


@pytest.mark.mysql
@pytest.mark.skipif(os.getenv("RUN_MYSQL_TESTS") != "1", reason="set RUN_MYSQL_TESTS=1")
def test_real_sample_fixtures_rehearsed_in_mysql(tmp_path):
    # A fake SDK response exercises the acceptance harness without service calls.
    import secrets

    import pymysql

    from app.evaluation.experiment_setup import isolated_mysql
    from scripts.validate_agent_real import query, run_case

    config = Settings(db=Settings.load().db, run=RunConfig(), llm=LLMConfig())
    mock = feedback_mock()

    def scripted(system, user, timeout):
        data = json.loads(user)
        labels = list(data.get("snapshot", {}).get("authorized_text_scalars", {}).values())
        if data["operation"] == "verify" and labels == [{"source_description": DELIVERY_TEXT[1]}]:
            return LLMReply(json.dumps({"status": "NEED_CLARIFICATION", "reason": "Test reply",
                                        "evidence_refs": data["required_evidence"]}))
        return mock.complete(system, user, timeout)

    logger = ExperimentLogger(tmp_path)
    client = BudgetedClient(MockLLM(scripted), logger, cap=13)
    password = secrets.token_hex(16)
    with isolated_mysql(observer_password=password) as db, pymysql.connect(
        host=db.host, port=db.port, user="observer", password=password, database=db.name, autocommit=True,
    ) as observe:
        engine = WorkflowExecutor(SQLExecutor(db, 100), RunConfig())
        normal = run_case(config, engine, client, logger, observe, "normal", normal_request(), 5,
                          expected_nodes=["A", "B", "C"], expected_status="COMPLETED", expected_goal="SUPPORTED",
                          expected_action="CONTINUE_EXECUTION", reference="SELECT SUM(1) FROM employee WHERE department_id=1")
        req = semantic_request()
        query(observe, "UPDATE department SET department_name=%s WHERE id=3", (DELIVERY_TEXT[0],))
        yes = run_case(config, engine, client, logger, observe, "semantic_confirmed", req, 5, expected_nodes=["A", "B"],
                       expected_status="COMPLETED", expected_goal="SUPPORTED", expected_action="CONTINUE_EXECUTION")
        query(observe, "UPDATE department SET department_name=%s WHERE id=3", (DELIVERY_TEXT[1],))
        no = run_case(config, engine, client, logger, observe, "semantic_uncertain", req, 3, expected_nodes=["A"],
                      expected_status="NEED_CLARIFICATION", expected_goal="UNKNOWN", expected_action="REQUEST_CLARIFICATION")
    assert all(case["passed"] for case in (normal, yes, no))
    assert yes["request_sha256"] == no["request_sha256"]
    assert yes["A_rule_status"] == no["A_rule_status"] == "VALID"
    assert client.attempts == 13
