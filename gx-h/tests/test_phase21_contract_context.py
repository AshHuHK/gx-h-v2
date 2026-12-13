"""Contract admission and sealed replay keep distinct read policies."""
from contextlib import closing
from copy import deepcopy
from types import SimpleNamespace
import sqlite3
import unittest
from unittest.mock import Mock, call, patch

from adapters.scientific import method_contracts
from gx_core.errors import GxError, SchemaInvalid
from gx_core.p0 import v6_jobs as jobs, v62_outputs as outputs, v62_sources


class AdmissionContext(unittest.TestCase):
    def setUp(self):
        self.rules = {"dimensions": {"geometry": {"bond_range_angstrom": [1, 2]}}}
        self.target = {"design_constraints": {"chemistry": "head_to_tail_amide"}}

    def bind(self, target, *, hook=None, criteria=True, rules=None, legacy=None):
        rules = {"unit": "meter"} if rules is None else rules
        argv = ["meter", "{in.target}"] + (["{in.evaluation_criteria}"] if criteria else [])
        method = {"manifest": dict(entry={"argv_template": argv}, method_card={}, outputs=[])}
        provider = SimpleNamespace(bind=None, science_contract=None if hook is None else lambda cap: hook)
        contract = legacy if legacy is not None else dict(version="meter/1", target_role="target")
        self.assets = Mock()
        self.assets.describe.side_effect = lambda ref: {"sha256": ref * 64}
        self.assets.read_json.side_effect = [rules, target]
        recorded = {}
        with patch.object(jobs.goal_plugins, "method", return_value=provider), \
             patch.object(jobs.storage, "artifact_service", return_value=self.assets), \
             patch.object(jobs, "_effective_bound_ports", return_value=([], [])), \
             patch("gx_core.p0.v62_outputs.freeze_claim_bindings") as freeze, \
             patch.object(method_contracts, "bound_compatible_contract", return_value=contract):
            jobs.bind_inputs(None, "run", "meter@1", method, ["T", "C"] if criteria else ["T"], {},
                             writable=True, admission_binding=recorded)
        if hook == {}:
            freeze.assert_not_called()
        else:
            freeze.assert_called_once()
            self.chemistry = freeze.call_args.kwargs["chemistry"]
            expected = rules if criteria and isinstance(rules, dict) else {}
            self.assertEqual(freeze.call_args.kwargs["criteria"], expected)
        return recorded["science_contract"]

    def test_non_object_criteria_are_normalized_before_interpretation(self):
        self.assertEqual(self.bind({}, rules=[])["required_claims"], {})
        self.assertEqual(self.assets.read_json.call_args_list, [call("C"), call("T")])

    def test_legacy_admission_materializes_the_original_clause(self):
        legacy = dict(version=method_contracts.CLOSURE, target_role="target", coordinate_metric="test")
        captured = self.bind(self.target, rules=self.rules, legacy=legacy)
        self.assertEqual(self.chemistry, "head_to_tail_amide")
        self.assertEqual(captured["required_claims"], {
            "frozen_closure_geometry": dict(metric_id="test", threshold=[1, 2], operator="in", unit="angstrom")})

    def test_declared_clause_wins_while_context_still_reaches_the_binder(self):
        supplied = {"peak": {"metric_id": "peak"}}
        hook = dict(version=method_contracts.CLOSURE, target_role="target", required_claims=deepcopy(supplied))
        with patch.object(method_contracts, "frozen_requirements") as infer:
            captured = self.bind(self.target, rules=self.rules, hook=hook)
        infer.assert_not_called()
        self.assertEqual(self.chemistry, "head_to_tail_amide")
        self.assertEqual(captured["required_claims"], supplied)

    def test_missing_and_empty_requirements_stay_distinct(self):
        valid = self.bind({})
        self.assertEqual(self.assets.read_json.call_args_list, [call("C"), call("T")])
        self.assertEqual(valid, self.bind(SchemaInvalid("wrong shape")))
        self.assertEqual(valid["required_claims"], {})
        other = self.bind([])
        self.assertNotIn("required_claims", other)
        self.assertEqual(valid, dict(other, required_claims={}))

    def test_declared_requirements_are_not_replaced(self):
        for supplied in ({}, {"required_claims": {}}, {"required_claims": {"peak": {"metric_id": "peak"}}}):
            with self.subTest(supplied=supplied):
                hook = dict(version="meter/1", target_role="target", **supplied)
                with patch.object(method_contracts, "frozen_requirements") as infer:
                    captured = self.bind({}, hook=hook)
                infer.assert_not_called()
                self.assertEqual(captured.get("required_claims"), hook.get("required_claims"))
                expected = [call("C"), call("T")] if supplied.get("required_claims") else [call("C")]
                self.assertEqual(self.assets.read_json.call_args_list, expected)

    def test_unneeded_target_is_not_opened_and_unexpected_io_errors_propagate(self):
        self.assertEqual(self.bind(OSError(), hook={}), {})
        self.assets.describe.assert_not_called()
        self.assets.read_json.assert_not_called()
        self.bind(OSError(), criteria=False)
        self.assets.read_json.assert_not_called()
        with self.assertRaises(OSError):
            self.bind(OSError("missing"))


class SealedInputs(unittest.TestCase):
    def setUp(self):
        self.db = self.enterContext(closing(sqlite3.connect(":memory:")))
        self.contract = dict(target_role="sensor", criteria_role="limit",
                             required_claims={"peak": {"output_name": "meter.csv"}},
                             criteria_rules={"old": 5}, confidence_gates=["sealed"])
        self.bound = {"limit": "L", "sensor": "S", "evaluation_criteria": "decoy"}
        self.admission = dict(science_contract=self.contract, exec_key="original",
                              inputs=[dict(role=k, artifact_ref=v) for k, v in self.bound.items()],
                              output_declarations=[{"name": "meter.csv"}])
        self.assets = self.enterContext(patch.object(outputs, "ArtifactService"))
        self.read = self.assets.return_value.read_json
        self.read.side_effect = [{"design_constraints": {"chemistry": "meter"}}, {"value": 7}]
        self.window = self.enterContext(patch.object(method_contracts, "closure_window", return_value=True))
        self.infer = self.enterContext(patch.object(method_contracts, "frozen_requirements"))
        self.freeze = self.enterContext(patch.object(outputs, "freeze_claim_bindings", side_effect=self.bind))

    @staticmethod
    def bind(conn, contract, bound, declarations, *, chemistry):
        # No criteria argument on old receipts, even when its input was read.
        contract["claim_bindings"] = {"peak": bound["sensor"]}

    def replay(self, reads=(), *, skip=False, chemistry=None):
        before = deepcopy(self.admission)
        try:
            result = outputs.admission_claim_bindings(self.db, self.admission)
        finally:
            self.assertEqual(self.admission, before)
            self.assertEqual(self.read.call_args_list, [call(ref) for ref in reads])
            self.infer.assert_not_called()
        if not reads:
            self.assets.assert_not_called()
        if skip:
            self.assertIs(result, self.admission)
            self.freeze.assert_not_called()
            self.window.assert_not_called()
            return
        expected = dict(self.contract, claim_bindings={"peak": "S"})
        self.assertEqual(result, dict(before, science_contract=expected))
        self.freeze.assert_called_once_with(self.db, expected, self.bound,
                                            self.admission.get("output_declarations", ()), chemistry=chemistry)

    def test_upcaster_skips_absent_empty_no_requirements_and_already_bound(self):
        for contract in (None, {}, {"required_claims": {}}, dict(self.contract, claim_bindings={})):
            with self.subTest(contract=contract):
                if contract is None:
                    self.admission.pop("science_contract")
                else:
                    self.admission["science_contract"] = contract
                self.replay(skip=True)

    def test_unowned_transaction_cannot_read_or_rebind_even_if_query_only(self):
        for mode in ("OFF", "ON"):
            self.db.execute("PRAGMA query_only=" + mode)
            self.db.execute("BEGIN")
            self.replay(skip=True)
            self.db.rollback()

    def test_host_snapshot_reads_target_before_criteria_and_leaves_old_fields_intact(self):
        with v62_sources.evidence_read(self.db):
            self.replay(("S", "L"), chemistry="head_to_tail_amide")
        self.window.assert_called_once_with({"value": 7}, "meter")

    def test_no_default_role_or_output_declaration_on_cold_read(self):
        self.contract.pop("criteria_role")
        self.admission.pop("output_declarations")
        self.replay()
        self.window.assert_not_called()

    def test_missing_pin_does_not_start_a_partial_read(self):
        self.contract["target_role"] = "unavailable"
        self.replay()
        self.window.assert_not_called()

    def test_non_objects_still_read_both_pins_and_omit_interpretation(self):
        for pair in (([], {}), ({}, [])):
            self.read.side_effect = pair
            self.replay(("S", "L"))
            self.read.reset_mock()
            self.freeze.reset_mock()
        self.window.assert_not_called()

    def test_read_failures_preserve_order_and_fallback(self):
        for error in (GxError("unavailable"), OSError("missing"), ValueError("malformed")):
            for prefix in ([], [{}]):
                with self.subTest(error=type(error).__name__, position=len(prefix)):
                    self.read.side_effect = [*prefix, error]
                    self.replay(("S", "L") if prefix else ("S",))
                    self.read.reset_mock()
                    self.freeze.reset_mock()
        self.window.assert_not_called()

    def test_interpretation_value_error_keeps_original_replay_fallback(self):
        self.window.side_effect = ValueError("malformed")
        self.replay(("S", "L"))
        self.window.assert_called_once()

    def test_unexpected_reader_error_propagates(self):
        self.read.side_effect = RuntimeError("unexpected")
        with self.assertRaisesRegex(RuntimeError, "unexpected"):
            self.replay(("S",))
        self.freeze.assert_not_called()
