"""Reconcile the Experiment 6 evidence files without rerunning SQL or the model."""
import argparse
from collections import Counter
import csv
import hashlib
import json
from pathlib import Path


def load(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def lines(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8-sig").splitlines() if line]


def verify(terminal):
    console = terminal.read_text(encoding="utf-8-sig").splitlines()
    root = Path(console[0])
    with (root / "experiment_results.csv").open(encoding="utf-8", newline="") as stream:
        rows = list(csv.DictReader(stream))
    summary = load(root / "experiment_summary.json")
    assert len(rows) == len({row["run_id"] for row in rows}) == summary["cases_run"] == summary["cases_passed"]
    assert Counter(line for line in console if line.endswith(" PASS")) == Counter(
        f"{row['repetition']} {row['case_id']} {row['status']} PASS" for row in rows if row["passed"] == "True")
    pairs = {}
    received = 0
    for row in rows:
        folder = root / row["run_id"]
        validation = load(folder / "plan_validation.json")
        assert validation["status"] == row["status"] and row["evidence_issues"] == "[]"
        if row["status"] != "COMMITTED":
            assert not (folder / "committed_plan.json").exists() and not (folder / "execution").exists()
            assert row["target_receipts"] in ("", "0")
            continue
        plan = load(folder / "committed_plan.json")
        proposal = load(folder / "planner_proposal.json")
        raw = load(folder / "input_tasks.json")
        assert plan["nodes"] == sorted([task["task_id"], task["sql_sha256"]] for task in raw["tasks"])
        assert plan["proposal_sha256"] == proposal["sha256"] and not validation["findings"]
        keys = ("nodes", "edges", "bindings", "checkpoints", "input_sha256", "plan_version")
        encoded = json.dumps({key: plan[key] for key in keys}, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()
        assert hashlib.sha256(encoded).hexdigest() == plan["plan_sha256"]
        assert (folder / "generated_dag.mmd").is_file()
        if row["case_id"] in {"E6-04", "E6-16"}:
            pairs[row["repetition"], row["case_id"]] = (plan["edges"], plan["bindings"])
        if not (folder / "execution").exists():
            continue
        (trace,) = lines(folder / "execution" / "workflow_traces.jsonl")
        link = load(folder / "execution_link.json")
        assert trace["run_id"] == link["execution_run_id"] and link["plan_id"] == plan["plan_id"]
        assert trace["origin_ns"] > plan["committed_ns"]
        positions = {event["task_id"]: event["monotonic_ns"] for event in trace["state_transitions"] if event["current"] == "SUCCESS"}
        for parent, child, _ in plan["edges"]:
            assert positions[parent] <= trace["task_results"][child]["submitted_ns"]
        observed = load(folder / "server_receipts.json")["target_receipts"]
        sessions = [task["execution"]["io"]["session_id"] for task in trace["task_results"].values() if task["submitted"]]
        assert Counter(sessions) == Counter(item["session_id"] for item in observed)
        count = len(observed)
        assert count == int(row["driver_written"]) == int(row["target_receipts"])
        received += count
    for repetition in {key[0] for key in pairs}:
        assert pairs[repetition, "E6-04"] == pairs[repetition, "E6-16"]
    assert received == summary["totals"]["target_receipts"]
    print(terminal.name, f"{len(rows)}/{len(rows)}", "MySQL target receipts", received, "same-plan permutations", len(pairs) // 2)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("terminal", nargs="+", type=Path)
    for path in parser.parse_args().terminal:
        verify(path)


if __name__ == "__main__":
    main()
