"""Read only e2e_grid.py's synthetic --output evidence. Any failed gate exits nonzero.

Run with python -B acceptance/check_grid_recovery.py --output DIR [--output DIR ...].
The loopback peer withholds one response during the single injected crash. Its
per-response tokens are fixture units. Reservation coverage cannot prove a bill.
"""
import argparse
from collections import Counter, defaultdict
from datetime import datetime
import json
from pathlib import Path
import sys

_GX_H = Path(__file__).resolve().parents[1] / "gx-h"
if str(_GX_H) not in sys.path:
    sys.path.insert(0, str(_GX_H))
from gx_core.hostobs import codex_pin
from e2e_audit import GRID_RECEIPTS, check_native_charges

ACCEPTED_CODEX = frozenset(("codex-cli 0.177.3", f"codex-cli {codex_pin.VERSION}"))


def _group(rows, *keys):
    """Keep the multiplicity of both evidence sources, including identical rows."""
    groups = defaultdict(list)
    for row in rows:
        key = tuple(row.get(k) for k in keys)
        if not all(isinstance(value, str) and value.strip() for value in key):
            raise ValueError("missing identity")
        groups[key].append(row)
    return groups


def _injection(row, turn, fault):
    # No exception based solely on the writer's held flag or a successful socket write.
    if not fault or turn["terminal_status"] != "interrupted":
        return False
    prior = fault["before"]
    run, = prior["runs"]
    return (run["run_id"] == turn["run_id"] and row.get("release_seen") is True
            and datetime.fromisoformat(row["at_utc"]) <= datetime.fromisoformat(fault["injected_at"])
            and row.get("tool") == "gx_submit_product" and row.get("output_kind") == "science_assessment"
            and type(row.get("round")) is int and row["round"] == 0 and bool(row.get("task_id"))
            and sum(b["thread_id"] == row["thread_id"] and b["task_id"] == row["task_id"]
                    for b in prior["bindings"]) == 1
            and sum(d["thread_id"] == row["thread_id"] and d["turn_id"] == row["turn_id"]
                    and d["method"] == "turn/start" and d["state"] == "acknowledged"
                    for d in prior["deliveries"]) == 1)


def compare_receipts(meter, requests, before, fault, *, codex):
    """Strict audit of this single-run, no-child, fixed-cost loopback fixture only."""
    result = dict(version=GRID_RECEIPTS, status="unknown", matched_tokens=None, by_sequence={})
    if not isinstance(meter, dict) or meter.get("schema") != GRID_RECEIPTS or "native_receipts" not in meter:
        return result
    result["matched_tokens"] = 0
    issues = Counter()
    try:
        _compare(meter, requests, before, fault, codex, result, issues)
    except (KeyError, TypeError, ValueError, AttributeError):
        issues["invalid_evidence"] += 1
    result.update(status="fail" if issues else "pass", issues=dict(sorted(issues.items())))
    return result


def _compare(meter, requests, before, fault, codex, result, issues):
    if (not isinstance(meter["run_id"], str) or not meter["run_id"].strip()
            or meter["run_id"] != before["run_id"] or meter["codex"] != codex
            or codex not in ACCEPTED_CODEX):
        issues["snapshot_scope"] += 1
    turns = meter["turns"]
    report = meter["cost_report"]
    if (meter["unreserved_native_turns"] or report["UNRESOLVED"]["reservation_refs"]
            or report["UNATTRIBUTED_DELTA"]["tokens"] != 0):
        issues["unresolved_cost"] += 1
    index = _group(turns, "thread_id", "turn_id")
    reported = _group(report["turn_receipts"], "thread_id", "turn_id")
    usage = _group(before["usage"], "thread_id", "turn_id")
    starts = _group([d for d in before["deliveries"] if d["method"] == "turn/start"],
                    "thread_id", "turn_id")
    holds = _group(before["native_turn_reservations"], "subject_id")
    seqs = [t["sequence"] for t in turns]
    if (not turns or len(set(seqs)) != len(turns) or any(type(s) is not int or s <= 0 for s in seqs)
            or len(_group(turns, "reservation_ref")) != len(turns)
            or set(_group(turns, "event_id")) != set(holds) or len(holds) != len(turns)
            or set(index) != set(usage) or set(index) != set(starts) or set(index) != set(reported)):
        issues["turn_coverage"] += 1
    for key, (turn,) in index.items():
        source, = usage[key]
        start, = starts[key]
        hold, = holds[(turn["event_id"],)]
        if (turn["run_id"] != before["run_id"] or hold["status"] != "SETTLED"
                or hold["reservation_ref"] != turn["reservation_ref"] or hold["sequence"] != turn["sequence"]
                or turn["state"] != "acknowledged" or turn["budget_status"] != "SETTLED"
                or start["event_id"] != turn["event_id"] or start["state"] != "acknowledged"
                or source["terminal_status"] != turn["terminal_status"]
                or source["total_tokens"] != turn["total_tokens"]):
            issues["turn_binding"] += 1
        result["by_sequence"][str(turn["sequence"])] = dict(
            requests=0, held=0, matched=0, matched_tokens=0, written_without_receipt=0,
            unmatched_ids=[], disputed=0)

    sent = _group(requests, "thread_id", "response_id")
    seen = _group(meter["native_receipts"], "thread_id", "response_id")
    if not requests or {r["id"] for r in requests} != {f"fixture-{i+1}" for i in range(len(requests))}:
        issues["fixture_ids"] += 1
    withheld = meter["withheld_response_id"]
    if ([r["response_id"] for r in requests if r.get("held_for_disconnect") is True]
            != ([withheld] if fault else []) or (not fault and withheld is not None)):
        issues["injection_count"] += 1
    for key in sorted(sent.keys() | seen.keys()):
        if len(sent[key]) != 1 or len(seen[key]) > 1:
            issues["duplicate_or_orphan"] += 1
            continue
        row, = sent[key]
        turn, = index[key[0], row["turn_id"]]
        stats = result["by_sequence"][str(turn["sequence"])]
        stats["requests"] += 1
        held = row.get("held_for_disconnect", False)
        if (row["id"] != key[1] or type(held) is not bool
                or type(row["scripted_provider_tokens"]) is not int or row["scripted_provider_tokens"] != 35):
            issues["fixture_row"] += 1
        if held:
            stats["held"] += 1
            if seen[key] or not _injection(row, turn, fault):
                issues["invalid_injection"] += 1
                stats["disputed"] += 1
            continue
        amount = row["written_provider_tokens"]
        if row["sse_write_complete"] is not True or type(amount) is not int or amount != 35:
            issues["incomplete_write"] += 1
            stats["disputed"] += 1
        elif not seen[key]:
            issues["missing_receipt"] += 1
            stats["unmatched_ids"].append(key[1])
            stats["written_without_receipt"] += amount
        else:
            receipt, = seen[key]
            if (receipt["turn_id"] != row["turn_id"] or type(receipt["conflicting"]) is not int
                    or receipt["conflicting"] != 0 or type(receipt["tokens"]) is not int
                    or receipt["tokens"] != amount):
                issues["disputed_receipt"] += 1
                stats["disputed"] += 1
            else:
                stats["matched"] += 1
                stats["matched_tokens"] += amount
                result["matched_tokens"] += amount
    for turn in turns:
        stats = result["by_sequence"][str(turn["sequence"])]
        detail, = reported[turn["thread_id"], turn["turn_id"]]
        if (detail["disputed"] is not False or detail["conflicting_response_count"] != 0
                or detail["response_count"] != stats["matched"] or detail["receipts_with_usage"] != stats["matched"]
                or detail["provider_confirmed_tokens"] != stats["matched_tokens"]):
            issues["turn_report"] += 1
        if (not stats["requests"] or type(turn["measured_tokens"]) is not int or turn["attribution"] != "TURN"
                or turn["measured_tokens"] != stats["matched_tokens"] or turn["settled_tokens"] != stats["matched_tokens"]):
            issues["turn_measurement"] += 1
    # Repeated cumulative snapshots are not individual response costs.
    confirmed = report["PROVIDER_CONFIRMED"]["tokens"]
    if type(confirmed) is not int or result["matched_tokens"] != confirmed:
        issues["confirmed_total"] += 1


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
        "original_run": [r["run_id"] for r in original["runs"]] == [before["run_id"]],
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
    meter = read("metering.json") if (directory / "metering.json").is_file() else None
    coverage = compare_receipts(meter, requests, before, fault, codex=summary["codex"])
    result["loopback_only_by_sequence"] = coverage.pop("by_sequence")
    result["receipt_coverage"] = coverage
    gates["receipt_coverage_v2"] = coverage["status"] == "pass"
    if fault and not meter:
        gates["turn_attribution"] = False
    if fault and meter:
        if fault.get("injected_at"):
            # Independent UTC offsets. Estimation may overlap unrelated work.
            start = datetime.fromisoformat(fault["injected_at"])
            def offset(ts):
                return round((datetime.fromisoformat(ts.replace("Z", "+00:00")) - start).total_seconds(), 3)

            result["seconds_from_injection"] = {
                "transport": [{e["kind"]: offset(e["ts"])} for e in meter["transport"]],
                "first_new_response_request": min((offset(r["at_utc"]) for r in requests
                                                    if datetime.fromisoformat(r["at_utc"]) > start), default=None),
                "last_new_response_request": max(offset(r["at_utc"]) for r in requests),
                "estimation_windows": [dict(sequence=t["sequence"], terminal=offset(t["terminal_at"]),
                                            estimate=offset(t["estimated_at"])) for t in meter["turns"]
                                       if t["terminal_at"] and t["estimated_at"]],
            }
        report = meter["cost_report"]
        result.update(recovery_seconds=fault["seconds_from_injection_to_cli_exit"],
                      confirmed_tokens=report["PROVIDER_CONFIRMED"]["tokens"],
                      unattributed_delta=report["UNATTRIBUTED_DELTA"]["tokens"],
                      estimated_tokens=report["ESTIMATED"]["tokens"],
                      provisional_tokens=report["ESTIMATED"]["provisional_budget_tokens"],
                      unreserved_turns=len(meter["unreserved_native_turns"]))
        gates["settlements_sum_to_ledger"] = (len(meter["turns"]) == calls
                                              and sum(r["settled_tokens"] for r in meter["turns"]) == tokens)
        # Preserve the original raw-sum gate. Report the append-only adjustments
        # separately: a balanced thread budget cannot prove individual turn cost.
        turns = {r["reservation_ref"]: r for r in meter["turns"]}
        changes = meter["adjustments"]
        gross = sum(r["settled_tokens"] for r in meter["turns"])
        delta = sum(a["delta"] for a in changes)
        result.update(original_settlements=gross, adjustment_count=len(changes),
                      adjustment_delta=delta, net_settlements=gross + delta)
        gates["adjusted_settlements_sum_to_ledger"] = (
            len(turns) == len(meter["turns"]) == calls
            and len(identities(changes, "adjustment_id")) == len(changes)
            and all(a["reservation_ref"] in turns and a["through_reservation"] in turns
                    and turns[a["reservation_ref"]]["thread_id"] == a["root_id"]
                    == turns[a["through_reservation"]]["thread_id"]
                    and turns[a["reservation_ref"]]["budget_ref"] == turns[a["through_reservation"]]["budget_ref"]
                    for a in changes)
            and gross + delta == tokens)
        gates["turn_attribution"] = (
            result["unreserved_turns"] == 0 and result["unattributed_delta"] == 0
            and len(turns) == len(usage) == len(meter["turns"])
            and identities(usage, "thread_id", "turn_id") == identities(meter["turns"], "thread_id", "turn_id")
            and all(t["attribution"] == "TURN" for t in meter["turns"]))
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, action="append", required=True)
    results = [check(directory) for directory in parser.parse_args().output]
    print(json.dumps(results, indent=2))
    raise SystemExit(0 if all(all(item["gates"].values()) for item in results) else 1)
