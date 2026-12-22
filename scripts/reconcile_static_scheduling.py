"""Independently reconcile raw acceptance artifacts. No runtime/evaluator imports."""
import argparse
from collections import Counter
import csv
import json
from pathlib import Path


def read_jsonl(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8-sig").splitlines() if line]


def review_workflow(trace):
    tasks = trace["task_results"]
    history = trace["state_transitions"]
    events = trace["concurrency_events"]
    if trace["final_status"] == "INVALID":
        assert not (tasks or history or events or trace["executor_calls"] or trace["submitted_sql_count"])
        return
    by_node = {key: [event for event in history if event["task_id"] == key] for key in tasks}
    assert len(history) == sum(map(len, by_node.values()))
    assert set(tasks) == set(trace["dependency_graph"])
    live, starts, stops = set(), {}, {}
    peak = 0
    for event in events:
        key, instant = event["task_id"], event["monotonic_ns"]
        if event["phase"] == "started":
            assert key not in starts
            starts[key] = instant
            live.add(key)
        else:
            assert key in live and instant > starts[key]
            stops[key] = instant
            live.remove(key)
        assert len(live) == event["active_tasks"]
        peak = max(peak, len(live))
    assert not live and peak == trace["peak_concurrency"] <= trace["max_workers"]
    assert len(starts) == len(stops) == trace["executor_calls"]
    assert list(starts) == trace["actual_order"] and list(stops) == trace["completion_order"]
    submissions = sorted(starts, key=lambda key: tasks[key]["submitted_ns"])
    assert submissions == trace["submission_order"]

    for key, task in tasks.items():
        terminal = task["state"]
        path = [event["current"] for event in by_node[key]]
        blockers = [parent for parent in task["depends_on"] if tasks[parent]["state"] != "SUCCESS"]
        assert blockers == task["blocked_by"]
        if terminal == "BLOCKED":
            assert key not in starts and blockers and path == ["PENDING", "BLOCKED"]
        else:
            assert not blockers and path == ["PENDING", "READY", "RUNNING", terminal]
        if key not in starts:
            assert task["started_ns"] is None and task["submitted_ns"] is None
            continue
        assert task["submitted_ns"] <= starts[key] == task["started_ns"] < stops[key] == task["finished_ns"]
        assert stops[key] <= by_node[key][-1]["monotonic_ns"]
        for parent in task["depends_on"]:
            published = by_node[parent][-1]
            assert published["current"] == "SUCCESS"
            assert stops[parent] <= published["monotonic_ns"] <= task["submitted_ns"] <= starts[key]
    io = [task["execution"]["io"] for task in tasks.values() if task["execution"]]
    reconcile_io(trace, io, "submitted_sql_count")


def reconcile_io(trace, io, sent_field):
    sends = Counter(entry["send_status"] for entry in io)
    assert trace[sent_field] == sends["sent"] + sends["server_confirmed"]
    assert trace["driver_calls"] == sum(entry["driver_entered"] for entry in io)
    assert trace["server_confirmed_count"] == sends["server_confirmed"]
    assert trace["unknown_send_count"] == sends["unknown"]


def review_benchmark(terminal):
    lines = terminal.read_text(encoding="utf-8-sig").splitlines()
    directory = Path(next(line[line.index("logs"):].strip() for line in lines if "logs" in line and not line.startswith("Traceback")))
    workflow = (directory / "workflow_traces.jsonl").exists()
    trace_file = "workflow_traces.jsonl" if workflow else "execution_traces.jsonl"
    traces = {item["run_id"]: item for item in read_jsonl(directory / trace_file)}
    with (directory / "experiment_results.csv").open(encoding="utf-8", newline="") as file:
        rows = list(csv.DictReader(file))
    assert len(rows) == len(traces) and {row["run_id"] for row in rows} == traces.keys()
    assert sum(line.endswith(" PASS") for line in lines) == sum(row["passed"] == "True" for row in rows)
    assert not any(line.endswith(" FAIL") for line in lines) and all(row["passed"] == "True" for row in rows)
    terminal_rows = [line.split() for line in lines if line.endswith(" PASS")]
    if terminal.name.startswith("scheduling_"):
        assert Counter((row[0], row[1], row[2], int(row[3].split("=")[1])) for row in terminal_rows) == Counter(
            (row["repetition"], row["case_id"], row["scheduling_strategy"], int(row["peak_concurrency"])) for row in rows)
    else:
        assert Counter((row[0], row[1]) for row in terminal_rows) == Counter((row["repetition"], row["case_id"]) for row in rows)
    counts = Counter()
    for row in rows:
        trace = traces[row["run_id"]]
        assert trace["context"]["passed"] and int(row["repetition"]) == trace["context"].get("repetition", trace.get("repetition"))
        for key in ("executor_calls", "driver_calls", "server_confirmed_count", "unknown_send_count"):
            assert int(row[key]) == trace[key]
            counts[key] += trace[key]
        if workflow:
            review_workflow(trace)
            assert row["case_id"] == trace["context"]["case_id"]
            assert int(row["submitted_sql_count"]) == trace["submitted_sql_count"]
            counts["submitted"] += trace["submitted_sql_count"]
            counts["peak"] = max(counts["peak"], trace["peak_concurrency"])
            assert json.loads(row["failed_checks"]) == trace["context"]["failed_checks"] == []
            comparison = json.loads(row["comparison_evidence"])
            assert comparison == trace["context"]["comparison_evidence"]
            assert len(comparison) == int(row["reference_count"])
            counts["references"] += len(comparison)
            assert all(result["correct"] for result in comparison.values())
            if trace["scheduling_strategy"] == "serial":
                for field in ("actual_order", "submission_order", "completion_order"):
                    assert trace[field] == trace["context"]["expected_actual_order"]
        else:
            io = [item["feedback"]["io"] for item in trace["attempts"]]
            assert all(item["submitted"] == (item["feedback"]["io"]["send_status"] in ("sent", "server_confirmed"))
                       for item in trace["attempts"])
            reconcile_io(trace, io, "total_attempts")
            counts["submitted"] += trace["total_attempts"]
    summary = json.loads((directory / "experiment_summary.json").read_text(encoding="utf-8"))
    if "strategy_summaries" in summary:
        assert summary["total_runs"] == summary["passed_runs"] == len(rows)
        for name, group in summary["strategy_summaries"].items():
            paired_rows = [row for row in rows if row["scheduling_strategy"] == name]
            assert len(paired_rows) == group["cases_run"] == group["cases_passed"]
            assert max(int(row["peak_concurrency"]) for row in paired_rows) == group["observed_peak_concurrency"]
        assert summary["pairs_equivalent"] == summary["pairs_run"] == sum(row.get("scheduling_strategy") == "dag_parallel" for row in rows)
        if summary["pairs_run"]:
            assert all(row["paired_equivalent"] == "True" and json.loads(row["paired_differences"]) == [] for row in rows)
    else:
        assert summary["cases_run"] == summary["cases_passed"] == len(rows)
    if "dependency_compliance_rate" in summary:
        assert summary["dependency_compliance_rate"] == 1.0
        assert int(summary["reference_count"]) == counts["references"]
        for row in rows:
            assert row["dependency_compliance"] == ("" if row["expected_status"] == "INVALID" else "True")
        with (directory / "task_results.csv").open(encoding="utf-8", newline="") as file:
            tasks = list(csv.DictReader(file))
        nodes = {(item["run_id"], key): task for item in traces.values() for key, task in item["task_results"].items()}
        assert len(tasks) == len(nodes)
        for row in tasks:
            task = nodes[row["run_id"], row["task_id"]]
            assert row["state"] == task["state"] and json.loads(row["blocked_by"]) == task["blocked_by"]
            assert json.loads(row["bound_parameters"]) == task["parameter_types"]
        stable_fields = ("case_id", "actual_status", "actual_task_states", "binding_matches", "binding_total",
                         "dependency_compliance", "propagation_correct", "submitted_sql_count", "correct_results")
        by_round = [Counter(tuple(row[field] for field in stable_fields) for row in rows if row["repetition"] == str(index))
                    for index in (1, 2, 3)]
        assert by_round[0] == by_round[1] == by_round[2]
    print(terminal.name, directory, f"{len(rows)}/{len(rows)}", dict(counts))


def review_mysql(terminal):
    verified = []
    for line in terminal.read_text(encoding="utf-8-sig").splitlines():
        if not line.startswith("MYSQL_EVIDENCE ") and " MYSQL_EVIDENCE " not in line:
            continue
        sample = json.loads(line.split("MYSQL_EVIDENCE ", 1)[1])
        receipts = sample["general_log"]
        assert sample["calls"] == len(sample["io"])
        reconcile_io(dict(sample, server_confirmed_count=sample["driver_server_confirmed"],
                          unknown_send_count=sample["unknown"]), sample["io"].values(), "sent")
        assert len(receipts) == sample["sent"]
        assert {thread for thread, _ in receipts} == {item["session_id"] for item in sample["io"].values()
                                                     if item["send_status"] in ("sent", "server_confirmed")}
        peak = max((len(snapshot) for snapshot in sample["mysql_samples"]), default=None)
        expected = {"late": 1, "sent": 1, "overlap": 2}.get(sample["marker"])
        assert peak == expected
        verified.append(sample["marker"])
        print("mysql", sample["marker"], "calls", sample["calls"], "receipts", len(receipts), "sampled_peak", peak)
    assert set(verified) >= {"late", "sent", "overlap", "encoding", "unconfirmed", "mutation", "uncertain"}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("evidence", type=Path)
    parser.add_argument("--pytest-log", default="full_pytest.txt")
    args = parser.parse_args()
    names = ("feedback_experiment", "decision_experiment", "workflow_experiment", "scheduling_serial",
             "scheduling_1", "scheduling_2", "scheduling_4", "scheduling_8")
    for name in names:
        review_benchmark(args.evidence / (name + ".txt"))
    review_mysql(args.evidence / args.pytest_log)
    print("Independent reconciliation PASS")


if __name__ == "__main__":
    main()
