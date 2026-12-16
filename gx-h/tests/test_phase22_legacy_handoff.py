"""Port metadata is an exact historical fallback, independent of producer classification."""
from contextlib import closing
from hashlib import sha256
import json
import sqlite3
import unittest
from unittest.mock import patch

from adapters.scientific import legacy_handoff as legacy
from gx_core.capabilities.input_domain import HANDOFF, PortPurpose
from gx_core.p0 import consumption_gate as gate, sci_verification
from gx_core.p0.cross_run_rsi import SiteRsiStore


def signed(**ports):
    return {"applicable_domain": {HANDOFF: {"port_purposes": ports}}}


class LegacyHandoff(unittest.TestCase):
    def test_public_lookup_preserves_the_historical_snapshot(self):
        table = gate.VERSIONED_PORT_METADATA
        self.assertIs(table, legacy.VERSIONED_PORT_METADATA)
        self.assertEqual(len(table), 48)
        for row in table.values():
            self.assertIsInstance(row["default_purpose"], PortPurpose)
            self.assertIs(type(row["governed_structural"]), bool)
        encoded = json.dumps(table, separators=(",", ":")).encode()
        self.assertEqual(sha256(encoded).hexdigest(),
                         "06eff0ceeeebd87d683baffb26181683edc4f0c90b7e8edd5b0306086ebab868")

    def test_consumer_metadata_does_not_classify_producers(self):
        self.assertFalse(gate.governed_structural_method(None, "macrocycle-target-prep@1", {}))
        self.assertNotIn("macrocycle-target-prep", legacy.NON_STRUCTURAL_PRODUCERS)
        self.assertEqual(gate.resolve_port_purpose("macrocycle-stage1-filter@4"),
                         (PortPurpose.BACKBONE, True))
        self.assertNotIn("macrocycle-stage1-filter", legacy.SEQUENCE_ONLY_PRODUCERS)

    def test_legacy_queries_keep_their_distinct_normalization(self):
        key = "  macrocycle-target-prep@1  "
        self.assertIsNone(gate.governed_structural_method(None, key, {}))
        self.assertEqual(gate.resolve_port_purpose(key), (PortPurpose.AUDIT_READONLY, False))
        self.assertIsNone(gate.governed_structural_method(None, "macrocycle-target-prep@999", {}))
        self.assertIsNone(gate.governed_structural_method(None, "meter@1", {"port_purposes": {
            "sensor": PortPurpose.GENERAL}}))

    def test_declared_ports_and_reserved_names_precede_a_signed_default(self):
        doc = dict(method_card=signed(controls="audit_readonly"), **signed(
            controls="general_downstream", default="diagnostic_readonly"))
        key = "meter@1"
        self.assertNotIn(key, legacy.VERSIONED_PORT_METADATA)
        for role, expected in (("controls", (PortPurpose.GENERAL, True)),
                               ("target_spec", (PortPurpose.AUDIT_READONLY, False)),
                               ("CONTROLS", (PortPurpose.DIAGNOSTIC, False)),
                               ("unlisted", (PortPurpose.DIAGNOSTIC, False))):
            with self.subTest(role=role):
                self.assertEqual(gate.resolve_port_purpose(key, port_role=role, manifest_doc=doc), expected)
        self.assertEqual(gate.resolve_port_purpose(key, port_role="CONTROLS"), (PortPurpose.AUDIT_READONLY, False))
        self.assertEqual(gate.resolve_port_purpose(key, port_role="controls", manifest_doc=doc,
                                                   explicit_purpose=PortPurpose.DIAGNOSTIC),
                         (PortPurpose.DIAGNOSTIC, False))

    def test_only_unknown_governance_uses_the_fallback(self):
        evaluate = SiteRsiStore._evaluate_node_scientific_acceptance
        with closing(sqlite3.connect(":memory:")) as db:
            for key, expected_app, expected_status in (
                ("macrocycle-target-prep@1", False, "NOT_APPLICABLE"),
                ("macrocycle-stage1-filter@4", True, "UNKNOWN"),
                ("meter@1", True, "UNKNOWN"),
            ):
                with self.subTest(key=key), patch.object(
                        sci_verification, "should_run_scientific_verification") as decide:
                    record = evaluate(db, "run", capability=key, job_id=None, result_ref=None)
                    self.assertIs(record["applicable"], expected_app)
                    self.assertEqual(record["status"], expected_status)
                    self.assertIsNone(record["accepted"])
                    self.assertEqual(decide.call_count, 0)
