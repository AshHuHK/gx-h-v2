"""Read only e2e_grid.py's synthetic --output evidence. Any failed gate exits nonzero.

Run with python -B acceptance/check_grid_recovery.py --output DIR [--output DIR ...].
The loopback peer withholds one response during the single injected crash. Its
per-response tokens are fixture units. Reservation coverage cannot prove a bill.
"""
import argparse
import json
from pathlib import Path

from e2e_audit import check_native_charges


def check(directory):
    def read(name):
        return json.loads((directory / name).read_bytes())

    summary = read("summary.json")
    before, after = read("04-before-replay.json"), read("06-after-replay.json")
    requests = [json.loads(line) for line in (directory / "requests.jsonl").read_text().splitlines()]
    commands = {r["name"]: r for r in summary["commands"]}
    replay = commands["05-resume-stopped"]
    fault = summary.get("fault")
    original = fault["before"] if fault else read("01-start-state.json")

    def identities(rows, *keys):
        return {tuple(r[k] for k in keys) for r in rows}

    jobs, submitted = before["jobs"], before["submissions"]
    backend = ("job_id", "scheduler_ref")
    complete = (before["stop_reason"] == "round_budget" and before["report_ref"] in before["artifact_hashes"]
                and len(before["rounds"]) == 3 and len(jobs) == len(before["settlements"]) == 4
                and len(identities(jobs, "job_id")) == 4 and all(j["status"] == "SUCCEEDED" for j in jobs)
                and len(submitted) == len(identities(submitted, "task_id")) == 6
                and identities(original["jobs"], *backend) <= identities(jobs, *backend)
                and all(cmd["exit_code"] == 0 for cmd in commands.values()))
    if fault:
        owner = ("thread_id", "task_id", "attempt")
        stopped = fault["after_cli_exit"]
        recovered = (fault["cli_returncode"] == 0 and bool(original["bindings"])
                     and identities(original["bindings"], *owner) <= identities(before["roots"], *owner)
                     and stopped["runs"] == [{"run_id": before["run_id"], "status": "COMPLETED"}]
                     and identities(stopped["submissions"], "submission_id") == identities(submitted, "submission_id"))
    else:
        paused = commands["02-pause"]
        recovered = (read("02-paused-state.json")["runs"][0]["status"] == "PAUSED"
                     and paused["response_count_before"] == paused["response_count_after"])

    charges = [json.loads(row["spent_json"]) for row in before["budgets"]]
    held = [json.loads(row["reserved_json"]) for row in before["budgets"]]
    tokens = sum(row["tokens"] for row in charges)
    calls = sum(row["api_calls"] for row in charges)
    reservations = before["native_turn_reservations"]
    usage = before["usage"]
    cumulative = {}
    for row in usage:
        thread = row["thread_id"]
        cumulative[thread] = max(cumulative.get(thread, 0), row["total_tokens"] or 0)
    observed = sum(cumulative.values())
    expected = (len(requests) - int(bool(fault))) * 35
    exact_error = None
    try:
        check_native_charges(before, expected)  # Same strict gate as e2e_grid, never waived.
    except AssertionError as exc:
        exact_error = str(exc)
    gates = {
        "recovery": bool(complete and recovered),
        "stop_replay": before == after and replay["response_count_before"] == replay["response_count_after"] == len(requests),
        "reservations_settled": (bool(held) and all(not any(row.values()) for row in held)
                                 and len(identities(reservations, "subject_id")) == len(reservations) == calls > 0
                                 and all(r["status"] == "SETTLED" for r in reservations)),
        "observed_token_floor": (tokens >= observed == expected > 0
                                 and all(r["scripted_provider_tokens"] == 35 for r in requests)),
        "exact_metering": exact_error is None,
        "original_grid": summary["result"] == "PASS",
    }
    result = dict(output=str(directory), codex=summary["codex"], interrupted=bool(fault), gates=gates,
                  jobs=len(jobs), submissions=len(submitted), responses_delivered=expected // 35,
                  observed_tokens=observed, ledger_tokens=tokens, ledger_calls=calls, observed_turns=len(usage),
                  reservations=len(reservations), exact_error=exact_error, original_error=summary.get("error"))
    if fault:
        meter = read("metering.json")
        report = meter["cost_report"]
        result.update(recovery_seconds=fault["seconds_from_injection_to_cli_exit"],
                      confirmed_tokens=report["PROVIDER_CONFIRMED"]["tokens"],
                      unattributed_delta=report["UNATTRIBUTED_DELTA"]["tokens"],
                      estimated_tokens=report["ESTIMATED"]["tokens"],
                      provisional_tokens=report["ESTIMATED"]["provisional_budget_tokens"],
                      unreserved_turns=len(meter["unreserved_native_turns"]))
        gates["settlements_sum_to_ledger"] = (len(meter["turns"]) == calls
                                              and sum(r["settled_tokens"] for r in meter["turns"]) == tokens)
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, action="append", required=True)
    results = [check(directory) for directory in parser.parse_args().output]
    print(json.dumps(results, indent=2))
    raise SystemExit(0 if all(all(item["gates"].values()) for item in results) else 1)
