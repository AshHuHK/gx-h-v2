"""A replay certifies the named incident and its scoped claim rows, including a measured zero."""
import hashlib
import sqlite3
import tempfile
import unittest
from pathlib import Path

from science_incident_archive import incident, verify_archive, verify_claims


class ReplayIdentity(unittest.TestCase):
    def test_empty_and_wrong_ledger_cannot_certify_incident(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            case = incident("macrocycle")
            with self.assertRaisesRegex(FileNotFoundError, "MISSING_SEALED_ARCHIVE"):
                verify_archive(root, case)
            export = root / "research" / case["run_id"]
            export.mkdir(parents=True)
            (export / "result.json").write_bytes(b"{}")
            (export / "REPORT.md").touch()
            case["original_result_sha256"] = hashlib.sha256(b"{}").hexdigest()
            with sqlite3.connect(root / "gx.db") as db:
                db.execute("CREATE TABLE events(run_id, event_id, kind)")
                db.execute("INSERT INTO events VALUES ('different',?,'v6.run.closed')", (case["close_cursor"],))
            with self.assertRaisesRegex(ValueError, "INCIDENT_MISMATCH"):
                verify_archive(root, case)

    def test_zero_paired_observations_needs_a_real_scoped_claim(self):
        case = incident("enzyme")
        expected = case["claims"][0]["fields"]
        for rows in ([], [{**expected, "parent_id": "other"}], [{**expected, "n_target_observed_variants": None}]):
            with self.subTest(rows=rows), self.assertRaisesRegex(ValueError, "INCIDENT_CLAIM_MISSING"):
                verify_claims({"enzyme_formal_summary": {"reviews": rows}}, case)
        self.assertEqual(verify_claims({"enzyme_formal_summary": {"reviews": [expected]}}, case), [expected])
