"""Audit Agent evidence independently of the runtime controller."""
from collections import Counter

from app.evaluation.workflow_audit import audit_timeline
from app.multi_agent.contracts import goal_from_checks
from app.multi_agent.roles import VerifierAgent
from app.multi_agent.schemas import Action, AgentRun, AgentStatus, AgentWorkflow
from app.workflow.schemas import TaskState, WorkflowStatus

PHASES = {
    "plan": ("planner", "PLAN_REQUEST", "PLAN_RESPONSE"),
    "verify": ("verifier", "VERIFICATION_REQUEST", "VERIFICATION_RESPONSE"),
    "decide": ("orchestrator", "DECISION_REQUEST", "DECISION_RESPONSE"),
    "replan": ("planner", "REPLAN_REQUEST", "REPLAN_PROPOSAL"),
}
TERMINAL = {TaskState.SUCCESS, TaskState.FAILED, TaskState.BLOCKED}


def audit_evidence(request: AgentWorkflow, run: AgentRun) -> tuple[list[str], int]:
    issues = set()
    messages = {message.message_id: message for message in run.messages}
    for sequence, message in enumerate(run.messages, 1):
        if (message.run_id != run.run_id or message.message_sequence != sequence
                or message.message_id != f"message-{run.run_id}-{sequence}"
                or sequence > 1 and run.messages[sequence - 2].monotonic_ns > message.monotonic_ns):
            issues.add("message_identity_or_order")

    trace = run.workflow
    if run.workflow_id != request.workflow.workflow_id or (trace and trace.run_id != run.run_id):
        issues.add("run_identity")
    if (not run.messages or run.messages[-1].message_type != "FINAL_REPORT"
            or run.messages[-1].payload != {"status": run.status, "goal_status": run.goal_status,
                                             "stop_reason": run.stop_reason}):
        issues.add("final_report_mismatch")
    if trace and audit_timeline(request.workflow, trace, allow_paused=run.mode != "static") is False:
        issues.add("execution_timeline")
    tasks = trace.task_results if trace else {}
    terminal = {key for key, task in tasks.items() if task.state in TERMINAL}
    if trace and run.node_states != {key: task.state for key, task in tasks.items()}:
        issues.add("node_state_mismatch")
    if set(run.facts) != terminal:
        issues.add("missing_or_extra_facts")
    successes = {key for key in terminal if tasks[key].state == TaskState.SUCCESS}
    if Counter(artifact.source_task_id for artifact in run.artifacts.values()) != Counter(successes):
        issues.add("missing_or_extra_artifacts")
    fact_ids = {fact.evidence_id for fact in run.facts.values()}
    evidence = fact_ids | set(run.artifacts)
    if len(evidence) != len(run.facts) + len(run.artifacts):
        issues.add("duplicate_evidence")
    feedback = {}
    for message in run.messages:
        if not set(message.evidence_refs) <= evidence:
            issues.add("unknown_message_evidence")
        if message.message_type == "EXECUTION_FEEDBACK":
            if message.task_id in feedback:
                issues.add("duplicate_feedback")
            feedback[message.task_id] = message
    if set(feedback) != terminal:
        issues.add("missing_or_extra_feedback")
    recorded_reviews = {review.task_id: review for review in run.verifications}
    if len(recorded_reviews) != len(run.verifications) or set(recorded_reviews) - {None} != terminal:
        issues.add("missing_or_duplicate_verification")
    states = {event.task_id: event for event in trace.state_transitions if event.current in TERMINAL} if trace else {}
    for key in terminal:
        task, fact, event = tasks[key], run.facts.get(key), feedback.get(key)
        rule = VerifierAgent.rules(request, task)
        if fact is None or event is None:
            continue
        execution = task.execution
        expected_io = execution.io.model_dump(mode="json", exclude={"session_id"}) if execution else None
        expected_feedback = task.feedback.model_dump(mode="json", include={"stage", "source", "error_type", "error_code"}) if task.feedback else None
        if expected_io is not None:
            expected_feedback = {**(expected_feedback or {}), "io": expected_io}
        refs = [fact.evidence_id] + ([fact.artifact_id] if fact.artifact_id else [])
        if (fact.task_id != key or fact.execution_status != task.state or fact.contract_status != rule.rule_status
                or fact.goal_status != rule.goal_status
                or fact.feedback != expected_feedback or fact.failure_reason != task.failure_reason
                or fact.row_count != (execution.row_count if execution else None)
                or fact.result_truncated != (execution.truncated if execution else None)
                or fact.executor_calls != int(task.started_ns is not None) or fact.sql_submitted != task.submitted
                or not fact.evidence_id.startswith(f"feedback-{run.run_id}-")
                or event.payload != fact.model_dump(mode="json") or event.evidence_refs != refs
                or (event.sender, event.receiver) != ("executor", "controller")
                or states.get(key) is None or event.monotonic_ns < states[key].monotonic_ns):
            issues.add("feedback_mismatch")
        artifact = run.artifacts.get(fact.artifact_id)
        if key in successes:
            result = execution
            if (artifact is None or artifact.artifact_id != fact.artifact_id
                    or not artifact.artifact_id.startswith(f"artifact-{run.run_id}-")
                    or artifact.run_id != run.run_id or artifact.workflow_id != run.workflow_id
                    or artifact.source_task_id != key or result is None or artifact.columns != result.columns
                    or artifact.row_count != result.row_count or artifact.result_truncated != result.truncated
                    or artifact.validity_status != rule.rule_status
                    or artifact.column_types != [
                        sorted({type(row[index]).__name__ for row in result.rows})
                        for index in range(len(result.columns))
                    ]):
                issues.add("artifact_provenance")
        elif fact.artifact_id is not None:
            issues.add("unexpected_artifact")
        saved = recorded_reviews.get(key)
        for check in rule.value_checks:
            check.artifact_id = fact.artifact_id
        if (saved is None or saved.evidence_refs != refs or saved.rule_status != rule.rule_status
                or saved.rule_issues != rule.rule_issues or saved.value_checks != rule.value_checks
                or saved.goal_status != rule.goal_status):
            issues.add("verification_evidence_mismatch")
        node = next(node for node in request.workflow.tasks if node.task_id == key)
        declared = node.bindings
        if set(fact.binding_sources) != set(task.params):
            issues.add("binding_lineage")
        for name, source in fact.binding_sources.items():
            if name in node.external_bindings:
                external_key = node.external_bindings[name]
                value = request.workflow.external_inputs[external_key]
                if (source != {"source_type": "EXTERNAL_INPUT", "source_key": external_key}
                        or type(task.params.get(name)) is not type(value) or task.params[name] != value):
                    issues.add("binding_lineage")
                continue
            binding = declared.get(name)
            parent = run.facts.get(binding.source_task) if binding else None
            if (parent is None or parent.artifact_id not in run.artifacts or source != {
                "source_task_id": binding.source_task, "column": binding.column, "artifact_id": parent.artifact_id,
            }):
                issues.add("binding_lineage")

    if run.mode == "static":
        if run.model_calls or run.decisions:
            issues.add("unexpected_static_model_activity")
        return sorted(issues), 0

    calls = {}
    by_gate = {}
    for index, call in enumerate(run.model_calls, 1):
        begin, end = messages.get(call.request_id), messages.get(call.response_id)
        expected = PHASES.get(call.phase)
        group = (call.task_id, call.phase)
        if (call.model_call_id != f"call-{run.run_id}-{index}" or group in by_gate or not begin or not end
                or expected != (call.role, begin.message_type, end.message_type)
                or begin.receiver != call.role or end.sender != call.role
                or begin.sender != "controller" or end.receiver != "controller"
                or begin.task_id != call.task_id or end.task_id != call.task_id
                or begin.context_version != call.context_version or end.context_version != call.context_version
                or begin.model_call_id != call.model_call_id or end.model_call_id != call.model_call_id
                or begin.message_sequence >= end.message_sequence
                or end.payload.get("outcome", "ok") != call.outcome):
            issues.add("model_call_chain")
            continue
        calls[call.model_call_id] = call
        by_gate[group] = (call, begin, end)
    if any(message.message_type in {kind for _, begin, end in PHASES.values() for kind in (begin, end)}
           and message.model_call_id not in calls
           and not (message.model_call_id is None and (
               message.payload.get("outcome") == "call_budget_exhausted"
               or any(follow.message_sequence == message.message_sequence + 1
                      and follow.payload.get("outcome") == "call_budget_exhausted" for follow in run.messages)
           )) for message in run.messages):
        issues.add("missing_model_call")
    if trace and (None, "plan") not in by_gate:
        issues.add("missing_initial_plan")

    approvals = [message for message in run.messages if message.message_type == "ACTION_APPLIED"]
    dispatches = [message for message in run.messages if message.message_type == "VERIFICATION_DISPATCH"]
    decisions = {}
    confirmed_at = {}
    stop = None
    for index, decision in enumerate(run.decisions, 1):
        key = decision.task_id
        verify = by_gate.get((key, "verify"))
        decide = by_gate.get((key, "decide"))
        review = recorded_reviews.get(key)
        applied = [event for event in approvals if event.payload.get("decision_id") == decision.decision_id]
        dispatch = [event for event in dispatches if event.task_id == key]
        if key in decisions or decision.decision_id != f"decision-{run.run_id}-{index}":
            issues.add("duplicate_or_wrong_decision")
        decisions[key] = decision
        if (len(applied) != 1 or applied[0].payload != decision.model_dump(mode="json")
                or applied[0].task_id != key or applied[0].model_call_id != decision.model_call_id
                or applied[0].context_version != decision.context_version
                or (applied[0].sender, applied[0].receiver) != ("controller", "executor")
                or applied[0].monotonic_ns < decision.monotonic_ns):
            issues.add("missing_or_wrong_controller_action")
        else:
            confirmed_at[key] = applied[0].monotonic_ns
        if (review is None or not set(decision.evidence_refs) <= evidence
                or not set(decision.evidence_refs) & set(review.evidence_refs)):
            issues.add("decision_evidence")
        if decision.model_call_id != (decide[0].model_call_id if decide else None):
            issues.add("decision_call_mismatch")
        if verify:
            call, begin, end = verify
            if (len(dispatch) != 1 or dispatch[0].monotonic_ns > begin.monotonic_ns
                    or call.context_version != decision.context_version
                    or key is not None and (key not in feedback or feedback[key].monotonic_ns > begin.monotonic_ns
                                            or feedback[key].context_version != decision.context_version)
                    or call.outcome == "ok" and (review is None or end.payload.get("status") != review.semantic_status)
                    or decide and end.monotonic_ns > decide[1].monotonic_ns):
                issues.add("verification_order_or_content")
        if decide:
            call, _, end = decide
            if (end.monotonic_ns > decision.monotonic_ns or call.context_version != decision.context_version
                    or call.outcome == "ok" and end.payload.get("action") != decision.proposed):
                issues.add("decision_order_or_content")
        if decision.accepted:
            if (not verify or not decide or verify[0].outcome != "ok" or decide[0].outcome != "ok"
                    or decision.proposed != decision.applied or decision.reason != "accepted"):
                issues.add("unsubstantiated_approval")
            if decision.applied in (Action.CONTINUE_EXECUTION, Action.FINISH) and (
                review is None or review.rule_status != "VALID" or review.semantic_status != "VALID"
                or (key is None) != (decision.applied == Action.FINISH)
            ):
                issues.add("unsafe_approval")
        else:
            fallback = Action.REPORT_FAILURE if review and review.rule_status == "EXECUTION_FAILED" else Action.REQUEST_CLARIFICATION
            denied = any(call.outcome == decision.reason for call in (entry[0] for entry in (verify, decide) if entry))
            budget = (decision.reason == "round_budget_exhausted" and not verify and not decide
                      or decision.reason == "call_budget_exhausted" and any(
                          m.task_id == key and m.payload.get("outcome") == decision.reason for m in run.messages))
            if (decision.applied != fallback or not (
                denied or budget or (decision.reason == "action_not_allowed" and decide and decide[0].outcome == "ok")
            )):
                issues.add("invalid_rejected_action")
        if decision.applied == Action.REQUEST_REPLAN:
            replan = by_gate.get((key, "replan"))
            rejected = any(m.message_type == "REPLAN_REJECTED" and m.task_id == key for m in run.messages)
            if (not replan and not rejected or replan and replan[1].monotonic_ns < decision.monotonic_ns
                    or run.replan is None and not rejected
                    or run.replan is not None and (not replan or replan[0].outcome != "ok"
                       or replan[2].evidence_refs != run.replan.evidence_refs
                       or replan[2].payload.get("affected_task_ids") != run.replan.affected_task_ids
                       or replan[2].payload.get("reusable_artifact_ids") != run.replan.reusable_artifact_ids)):
                issues.add("replan_evidence")
        if key is not None and decision.applied != Action.CONTINUE_EXECUTION:
            stop = decision.monotonic_ns if stop is None else min(stop, decision.monotonic_ns)
    if len(approvals) != len(run.decisions):
        issues.add("extra_controller_actions")

    ancestors = {}
    for task_id in trace.planned_order if trace else ():
        if task_id not in tasks or any(parent not in ancestors for parent in tasks[task_id].depends_on):
            issues.add("invalid_reference_order")
            continue
        parents = tasks[task_id].depends_on
        ancestors[task_id] = set(parents).union(*(ancestors[parent] for parent in parents))
    gates = set(request.checkpoints)
    for key in gates & terminal:
        publication = feedback.get(key)
        if publication and (stop is None or publication.monotonic_ns <= stop) and key not in decisions:
            issues.add("missing_checkpoint_decision")
    forbidden = set()
    for key, task in tasks.items():
        if task.submitted_ns is None:
            continue
        if stop is not None and task.submitted_ns > stop:
            forbidden.add(key)
        for gate in ancestors.get(key, set()) & gates:
            decision = decisions.get(gate)
            if (not decision or not decision.accepted or decision.applied != Action.CONTINUE_EXECUTION
                    or confirmed_at.get(gate, float("inf")) > task.submitted_ns):
                forbidden.add(key)
    if forbidden:
        issues.add("unauthorized_sql_admission")
    if run.replan is not None:
        owners = [key for key, d in decisions.items() if d.accepted and d.applied == Action.REQUEST_REPLAN]
        if (len(owners) != 1 or not set(run.replan.evidence_refs) <= evidence
                or any(owners[0] not in ancestors.get(task_id, set())
                       or tasks[task_id].state not in (TaskState.PENDING, TaskState.READY)
                       for task_id in run.replan.affected_task_ids)
                or any(key not in run.artifacts or run.artifacts[key].validity_status != "VALID"
                       for key in run.replan.reusable_artifact_ids)):
            issues.add("invalid_replan_provenance")

    checks = [check for key in terminal for check in VerifierAgent.rules(request, tasks[key]).value_checks]
    count = sum(len(contract.value_constraints) for contract in request.contracts.values())
    supported = goal_from_checks(checks, prerequisites_met=(
        bool(trace and trace.final_status == WorkflowStatus.SUCCESS)
        and all(VerifierAgent.rules(request, tasks[key]).rule_status == "VALID" for key in terminal)
        and len(checks) == count
        and all(key in decisions and decisions[key].accepted and decisions[key].applied == Action.CONTINUE_EXECUTION
                for key in gates)
    ))
    if (run.status == AgentStatus.COMPLETED or run.goal_status == "SUPPORTED") and (
        run.status != AgentStatus.COMPLETED or run.goal_status != "SUPPORTED" or supported != "SUPPORTED"
        or None not in decisions or not decisions[None].accepted or decisions[None].applied != Action.FINISH
    ):
        issues.add("unsupported_completion")
    if trace and trace.final_status != WorkflowStatus.PAUSED and stop is None and None not in decisions:
        issues.add("missing_final_decision")
    return sorted(issues), len(forbidden)
