"""Cross-check Experiment 5 evidence without importing the agent or its evaluator."""
import argparse
import csv
import json
from collections import Counter
from pathlib import Path

from reconcile_static_scheduling import read_jsonl


def by_run(path):
    result = {}
    if path.exists():
        for entry in read_jsonl(path):
            result.setdefault(entry["run_id"], []).append(entry)
    return result


def check_log(terminal):
    lines = terminal.read_text(encoding="utf-8-sig").splitlines()
    folder = Path(lines[0])
    with (folder / "experiment_results.csv").open(encoding="utf-8", newline="") as stream:
        rows = list(csv.DictReader(stream))
    traces = by_run(folder / "workflow_traces.jsonl")
    agents = by_run(folder / "agent_runs.jsonl")
    facts = by_run(folder / "task_facts.jsonl")
    decisions = by_run(folder / "agent_decisions.jsonl")
    messages = by_run(folder / "agent_messages.jsonl")
    artifacts = by_run(folder / "artifacts.jsonl")
    model_calls = by_run(folder / "model_calls.jsonl")
    groups = {}
    seen_ids = set()
    for row in rows:
        run_id = row["run_id"]
        (trace,), (agent,) = traces[run_id], agents[run_id]
        assert row["passed"] == "True" and row["status"] == agent["status"]
        assert agent["node_states"] == {key: item["state"] for key, item in trace["task_results"].items()}
        evidence_ids = {fact["evidence_id"] for fact in facts[run_id]} | {a["artifact_id"] for a in artifacts.get(run_id, [])}
        assert not seen_ids & evidence_ids
        seen_ids.update(evidence_ids)
        for decision in decisions.get(run_id, []):
            assert set(decision["evidence_refs"]) <= evidence_ids
        if messages[run_id] and "message_sequence" in messages[run_id][0]:
            assert [message["message_sequence"] for message in messages[run_id]] == list(range(1, len(messages[run_id]) + 1))
            calls = model_calls.get(run_id, [])
            indexed_messages = {message["message_id"]: message for message in messages[run_id]}
            assert len(calls) == int(row["model_calls"])
            for call in calls:
                started = indexed_messages[call["request_id"]]
                finished = indexed_messages[call["response_id"]]
                assert started["context_version"] == finished["context_version"] == call["context_version"]
                assert started["model_call_id"] == finished["model_call_id"] == call["model_call_id"]
                assert started["monotonic_ns"] <= finished["monotonic_ns"]
        else:
            versions = [message["context_version"] for message in messages[run_id]]
            assert versions == sorted(set(versions))
        phase = {message["task_id"]: message for message in messages[run_id] if message["message_type"] == "ACTION_APPLIED"}
        observed = trace["concurrency_events"]
        active, peak, starts = set(), 0, []
        for event in observed:
            key = event["task_id"]
            if event["phase"] == "started":
                assert key not in starts
                starts.append(key)
                active.add(key)
            else:
                active.remove(key)
            assert event["active_tasks"] == len(active)
            peak = max(peak, len(active))
        assert not active and peak == int(row["peak"]) == trace["peak_concurrency"] <= trace["max_workers"]
        assert len(starts) == int(row["executor_calls"]) == trace["executor_calls"] and starts == trace["actual_order"]
        assert int(row["submitted_sql_count"]) == sum(fact["sql_submitted"] for fact in facts[run_id])
        terminal_events = {event["task_id"]: event for event in trace["state_transitions"]
                           if event["current"] in ("SUCCESS", "FAILED", "BLOCKED")}
        for key in starts:
            task = trace["task_results"][key]
            for parent in task["depends_on"]:
                assert terminal_events[parent]["current"] == "SUCCESS"
                assert terminal_events[parent]["monotonic_ns"] <= task["submitted_ns"] <= task["started_ns"]
                if parent in phase:
                    assert phase[parent]["payload"]["applied"] == "CONTINUE_EXECUTION"
                    assert phase[parent]["payload"]["accepted"]
                    assert phase[parent]["monotonic_ns"] <= task["submitted_ns"]
        if agent["mode"] == "mock" and row["case_id"] == "E5-08":
            upstream = next(fact for fact in facts[run_id] if fact["task_id"] == "A")
            groups[row["repetition"], row["variant"]] = (row["request_sha256"], starts, upstream["row_count"], agent["status"])
    for repetition in {key[0] for key in groups}:
        base, changed = (groups[repetition, variant] for variant in ("base", "changed"))
        assert base[0] == changed[0] and base[1:] == (["A", "B"], 1, "COMPLETED")
        assert changed[1:] == (["A"], 2, "PAUSED_FOR_REPLAN")
    summary = json.loads((folder / "experiment_summary.json").read_text(encoding="utf-8"))
    assert len(traces) == len(agents) == len(rows) == summary["cases_passed"] == summary["cases_run"]
    assert Counter((row["repetition"], row["case_id"], row["variant"], row["status"]) for row in rows) == Counter(
        tuple(line.split()[:4]) for line in lines if line.endswith(" PASS"))
    print(terminal.name, len(rows), "verified; distinct evidence identifiers", len(seen_ids), "paired mutations", len(groups) // 2)


def check_mysql(terminal):
    evidence = {}
    for line in terminal.read_text(encoding="utf-8-sig").splitlines():
        for marker in ("AGENT_MYSQL_EVIDENCE", "AGENT_MYSQL_OVERLAP"):
            if marker + " " in line:
                evidence[marker] = json.loads(line.split(marker + " ", 1)[1])
    change = evidence["AGENT_MYSQL_EVIDENCE"]
    assert change["upstream_rows"] == [1, 2] and change["calls"] == [["A", "B"], ["A"]]
    assert [name for _, name in change["server_receipts"]] == ["agent_gate_A", "agent_gate_B", "agent_gate_A"]
    overlap = evidence["AGENT_MYSQL_OVERLAP"]
    assert overlap["observed_peak"] == overlap["executor_peak"] == len({key for key, _ in overlap["server_receipts"]}) == 2
    print("MySQL mutation and parallel overlap independently reconciled")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("evidence", type=Path)
    args = parser.parse_args()
    for name in ("mock", "static"):
        check_log(args.evidence / f"e5_verified_{name}.txt")
    check_mysql(args.evidence / "full_pytest_verified.txt")


if __name__ == "__main__":
    main()
