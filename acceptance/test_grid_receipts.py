"""Synthetic grid evidence only. Run python -B -m unittest discover -s acceptance -p test_grid_receipts.py."""
from copy import deepcopy
import unittest

from check_grid_recovery import compare_receipts


def fixture(crash=False):
    turns, requests, raw, details = [], [], [], []
    before = dict(run_id="run", deliveries=[], usage=[], native_turn_reservations=[])
    fault = dict(injected_at="2026-12-13T00:00:01+00:00", before=dict(runs=[dict(run_id="run")],
                 bindings=[dict(thread_id="t", task_id="job")], deliveries=[])) if crash else None
    for n, count in enumerate((2, 1), 1):
        identity = dict(thread_id="t", turn_id=f"u{n}")
        delivery = dict(**identity, method="turn/start", state="acknowledged", event_id=f"e{n}")
        before["deliveries"].append(delivery)
        before["native_turn_reservations"].append(dict(subject_id=f"e{n}", status="SETTLED",
                                                       reservation_ref=f"r{n}", sequence=n))
        status = "interrupted" if crash and n == 1 else "completed"
        before["usage"].append(dict(**identity, terminal_status=status, total_tokens=n*35+35))
        turns.append(dict(**before["usage"][-1], sequence=n, reservation_ref=f"r{n}", event_id=f"e{n}",
                          state="acknowledged", budget_status="SETTLED", attribution="TURN",
                          run_id="run", measured_tokens=35*count, settled_tokens=35*count))
        details.append(dict(**identity, disputed=False, conflicting_response_count=0,
                            response_count=count, receipts_with_usage=count, provider_confirmed_tokens=35*count))
        for i in range(count):
            rid = f"fixture-{len(requests)+1}"
            requests.append(dict(**identity, id=rid, response_id=rid, sse_write_complete=True,
                                 written_provider_tokens=35, scripted_provider_tokens=35))
            raw.append(dict(**identity, response_id=rid, tokens=35, conflicting=0))
    if crash:
        fault["before"]["deliveries"].append(before["deliveries"][0].copy())
        requests.append(dict(requests[0], id="fixture-4", response_id="fixture-4", task_id="job",
                             at_utc="2026-12-13T00:00:00+00:00", release_seen=True,
                             held_for_disconnect=True, round=0, output_kind="science_assessment",
                             tool="gx_submit_product"))
    meter = dict(schema="gx.grid-receipts/2", run_id="run", codex="codex-cli 0.177.3",
                 withheld_response_id="fixture-4" if crash else None, turns=turns, native_receipts=raw,
                 unreserved_native_turns=[], cost_report={"PROVIDER_CONFIRMED":{"tokens":105},
                 "UNRESOLVED":{"reservation_refs":[]}, "UNATTRIBUTED_DELTA":{"tokens":0}, "turn_receipts":details})
    return meter, requests, before, fault


class ReceiptTests(unittest.TestCase):
    def compare(self, case, status="fail"):
        result = compare_receipts(*case, codex="codex-cli 0.177.3")
        self.assertEqual(result["status"], status, result)
        return result

    def test_multi_response_does_not_add_cumulative_usage(self):
        for crash in (False, True):
            case = fixture(crash)
            self.assertEqual(self.compare(case, "pass")["matched_tokens"], 105)
            case[1].reverse()
            case[0]["native_receipts"].reverse()
            self.compare(case, "pass")

    def test_conflicts_and_duplicates_are_order_independent(self):
        for modify in ({}, {"conflicting":1}, {"tokens":36}, {"turn_id":"u2"}):
            case = fixture()
            raw = case[0]["native_receipts"]
            raw.append(dict(raw[0], **modify))
            result = self.compare(case)
            raw.reverse()
            self.assertEqual(result, self.compare(case))
        case = fixture()
        case[1].append(case[1][0].copy())
        self.compare(case)

    def test_missing_orphan_and_equal_cost_swap(self):
        case = fixture()
        raw = case[0]["native_receipts"]
        raw.append(dict(raw[0], response_id="extra"))
        self.compare(case)
        raw.pop()
        raw[0]["turn_id"], raw[-1]["turn_id"] = raw[-1]["turn_id"], raw[0]["turn_id"]
        self.compare(case)
        case = fixture(True)
        case[0]["native_receipts"].pop()
        self.assertEqual(self.compare(case)["by_sequence"]["2"]["written_without_receipt"], 35)

    def test_bad_keys_values_or_binding(self):
        m, req, before, _ = fixture()
        for row, changes in (
            (m, {"run_id":"other", "codex":"other", "withheld_response_id":"fixture-1",
                 "unreserved_native_turns":["u3"]}),
            (req[0], {"held_for_disconnect":True, "sse_write_complete":1, "id":"extra",
                      "written_provider_tokens":34, "scripted_provider_tokens":36}),
            (m["native_receipts"][0], {"conflicting":1, "tokens":35.0}),
            (m["turns"][0], {"sequence":2, "reservation_ref":"r2", "event_id":"e2",
                              "measured_tokens":34, "run_id":"other", "total_tokens":105, "budget_status":"HELD",
                              "attribution":"UNATTRIBUTED_THREAD_USAGE", "settled_tokens":1}),
            (before["native_turn_reservations"][0], {"reservation_ref":"rX", "sequence":3}),
            (m["cost_report"]["turn_receipts"][0], {"disputed":True, "receipts_with_usage":3}),
            (m["cost_report"]["UNRESOLVED"], {"reservation_refs":["r1"]}),
            (before["deliveries"][0], {"turn_id":"u2"}),
            (m["cost_report"]["PROVIDER_CONFIRMED"], {"tokens":104}),
        ):
            for key, invalid in changes.items():
                original = row.copy()
                row[key] = invalid
                with self.subTest(key=key):
                    self.compare((m, req, before, None))
                row.clear()
                row.update(original)
        for index in (0, 1):
            for key in ("turn_id", "thread_id", "response_id"):
                case = fixture()
                (case[1] if index else case[0]["native_receipts"])[0][key] = None
                self.compare(case)

    def test_injected_request_has_independent_identity_and_no_receipt(self):
        case = fixture(True)
        held = case[1][-1]
        held.update(sse_write_complete=False, written_provider_tokens=None)
        self.compare(case, "pass")
        for change in ("absent", "second", "wrong_turn", "swap", "received", "wrong_task", "other_event",
                       "wrong_run", "timed_out", "after_injection"):
            m, req, before, fault = deepcopy(case)
            if change == "absent": req[-1].pop("held_for_disconnect")
            if change == "second": req[0]["held_for_disconnect"] = True
            if change == "wrong_turn": req[-1]["turn_id"] = "u2"
            if change == "swap":
                req[0]["id"], req[-1]["id"] = req[-1]["id"], req[0]["id"]
                req[0]["response_id"], req[-1]["response_id"] = req[0]["id"], req[-1]["id"]
                m["native_receipts"][0]["response_id"] = req[0]["id"]
            if change == "received":
                m["native_receipts"].append(dict(m["native_receipts"][0], response_id="fixture-4"))
            if change == "wrong_task": fault["before"]["bindings"][0]["task_id"] = "wrong"
            if change == "other_event": fault["before"]["deliveries"].clear()
            if change == "wrong_run": fault["before"]["runs"][0]["run_id"] = "other"
            if change == "timed_out": req[-1]["release_seen"] = False
            if change == "after_injection": req[-1]["at_utc"] = "2026-12-13T00:00:02+00:00"
            with self.subTest(change=change):
                self.compare((m, req, before, fault))

    def test_missing_snapshot_or_version_is_unknown(self):
        case = fixture()
        self.compare((None, *case[1:]), "unknown")
        case[0].pop("schema")
        self.compare(case, "unknown")

    def test_current_pinned_codex_version_accepted_and_unverified_rejected(self):
        import sys
        from pathlib import Path
        gx_h = str(Path(__file__).resolve().parents[1] / "gx-h")
        if gx_h not in sys.path:
            sys.path.insert(0, gx_h)
        from gx_core.hostobs import codex_pin
        pinned = f"codex-cli {codex_pin.VERSION}"
        case = fixture()
        case[0]["codex"] = pinned
        self.assertEqual(compare_receipts(*case, codex=pinned)["status"], "pass")
        case[0]["codex"] = "codex-cli 0.999.0"
        self.assertEqual(compare_receipts(*case, codex="codex-cli 0.999.0")["status"], "fail")
