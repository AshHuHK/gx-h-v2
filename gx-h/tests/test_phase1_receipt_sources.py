"""An output's digest proves bytes. It cannot distinguish two publications."""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import unittest

from gx_core.jobs.verification import LegacyAssessment, OutputVerifier
from gx_core.p0 import consumption_gate as gate
from tests.test_phase1_verifier import instrument_receipt


class ReceiptSources(unittest.TestCase):
    def setUp(self):
        self.db = self.enterContext(closing(sqlite3.connect(":memory:")))
        self.db.row_factory = sqlite3.Row
        self.db.execute("CREATE TABLE artifacts(run_id, artifact_ref, sha256, published)")
        self.sha = "a" * 64
        self.outputs = {f"{ref}.csv": dict(artifact_ref=ref, sha256=self.sha) for ref in "AB"}
        self.db.executemany("INSERT INTO artifacts VALUES(?,?,?,1)",
                            [("r", ref, self.sha) for ref in "ABC"] + [("another", "F", self.sha)])
        self.good = dict(member_id="good", structure_sha256=self.sha, output_name="A.csv",
                         eligibility_status="ELIGIBLE", downstream_purpose=gate.PURPOSE_GENERAL)

    def assess(self, *entries, bindings=None, verdict="VERIFIED", **intent):
        def meter(**job):
            return dict(instrument_receipt(**job), operator_version="1", layer1_frozen_intent=intent,
                        overall_scientific_verdict=verdict, consumption_eligibility=list(entries))

        files = {name: (Path(name), item["sha256"]) for name, item in self.outputs.items()}
        return OutputVerifier("1", meter).assess(job_id="j", run_id="r", capability="meter@1",
                                                 staged_files=files, bound_outputs=bindings).document

    def record(self, receipt):
        saved = json.dumps(receipt)
        gate.record_receipt_and_eligibility(
            self.db, run_id="r", job_id="j", capability="meter@1", receipt_artifact_ref=None,
            receipt_sha256="e" * 64, receipt_doc=receipt, published_by_name=self.outputs, settlement_event_id=1)
        self.assertEqual(saved, json.dumps(receipt))
        summary = json.loads(self.db.execute("SELECT summary_json FROM p0_sci_verification_receipts").fetchone()[0])
        rows = {row["member_id"]: dict(row) for row in self.db.execute("SELECT * FROM p0_consumption_eligibility_log")}
        return summary, {item["member_id"]: item["refs"] for item in summary["member_sources"]}, rows

    def test_name_and_ref_must_identify_one_publication_even_for_identical_bytes(self):
        wrong = dict(self.good, member_id="bad", artifact_ref="B")
        good = dict(self.good, artifact_ref="A")
        # Reassessment can enter the ledger directly with an already sealed receipt.
        receipt = dict(self.assess(), consumption_eligibility=[wrong, good])
        summary, sources, rows = self.record(receipt)
        self.assertEqual((sources["bad"], rows["bad"]["artifact_ref"]), ([], None))
        self.assertEqual(rows["bad"]["eligibility_status"], "INELIGIBLE_UNASSESSED")
        self.assertEqual(rows["bad"]["reason"], "member_source_conflict")
        self.assertEqual((sources["good"], rows["good"]["artifact_ref"]), (["A"], "A"))
        self.assertEqual(rows["good"]["eligibility_status"], "ELIGIBLE")
        self.assertEqual((summary["eligible_member_count"], summary["blocked_member_count"]), (1, 1))
        self.assertEqual(summary["overall_scientific_verdict"], "UNASSESSED")

    def test_staged_explicit_ref_requires_an_authoritative_binding(self):
        row = dict(self.good, artifact_ref="A")
        self.assertEqual(self.assess(row)["overall_scientific_verdict"], "UNASSESSED")
        self.assertEqual(self.assess(row, bindings=self.outputs)["overall_scientific_verdict"], "VERIFIED")
        other = dict(row, artifact_ref="B")
        self.assertEqual(self.assess(other, bindings=self.outputs)["overall_scientific_verdict"], "UNASSESSED")

    def test_staging_quarantines_only_invalid_file_selectors(self):
        for change in (dict(output_name="missing"), dict(structure_sha256="b"*64), dict(output_sha256="b"*64)):
            with self.subTest(change=change):
                wrong = dict(self.good, member_id="bad", **change)
                receipt = self.assess(wrong, self.good)
                self.assertEqual(receipt["overall_scientific_verdict"], "UNASSESSED")
                bad, good = receipt["consumption_eligibility"]
                self.assertEqual(bad["eligibility_status"], "INELIGIBLE_UNASSESSED")
                self.assertEqual(bad["source_conflict"], wrong)
                self.assertEqual(good, self.good)

    def test_versioned_digest_must_identify_one_publication_before_and_after_staging(self):
        unnamed = {k: v for k, v in self.good.items() if k != "output_name"}
        unnamed["member_id"] = "ambiguous"
        staged = self.assess(unnamed, self.good)
        bad, good = staged["consumption_eligibility"]
        self.assertEqual(staged["overall_scientific_verdict"], "UNASSESSED")
        self.assertEqual((bad["reason"], bad["source_conflict"]), ("ambiguous_output_source", unnamed))
        self.assertEqual(good, self.good)
        summary, sources, rows = self.record(staged)
        self.assertEqual(rows["ambiguous"]["reason"], "ambiguous_output_source")
        self.assertEqual((sources["ambiguous"], sources["good"]), ([], ["A"]))
        self.assertEqual(summary["eligible_member_count"], 1)

    def test_sealed_reassessment_does_not_bypass_ambiguity_check(self):
        unnamed = {k: v for k, v in self.good.items() if k != "output_name"}
        explicit = dict(unnamed, member_id="explicit", artifact_ref="B")
        receipt = dict(self.assess(), consumption_eligibility=[unnamed, explicit])
        summary, sources, rows = self.record(receipt)
        self.assertEqual(summary["overall_scientific_verdict"], "UNASSESSED")
        self.assertEqual(rows["good"]["eligibility_status"], "INELIGIBLE_UNASSESSED")
        self.assertEqual(rows["good"]["reason"], "ambiguous_output_source")
        self.assertEqual((sources["good"], sources["explicit"]), ([], ["B"]))
        self.assertEqual(rows["explicit"]["eligibility_status"], "ELIGIBLE")

    def test_ambiguity_cannot_weaken_a_refutation_or_hide_an_explicit_conflict(self):
        blocked = dict(self.good, output_name=None, eligibility_status="INELIGIBLE_REJECTED")
        wrong = dict(self.good, output_name="absent.csv", member_id="bad")
        receipt = self.assess(blocked, wrong)
        _, sources, rows = self.record(receipt)
        self.assertEqual(rows["good"]["eligibility_status"], "INELIGIBLE_REJECTED")
        self.assertEqual(rows["bad"]["reason"], "member_source_conflict")
        self.assertEqual(sources, {"good": [], "bad": []})

    def test_unique_digest_remains_unambiguous(self):
        self.outputs["B.csv"]["sha256"] = "b" * 64
        receipt = self.assess({k: v for k, v in self.good.items() if k != "output_name"})
        self.assertEqual(receipt["overall_scientific_verdict"], "VERIFIED")
        _, sources, rows = self.record(receipt)
        self.assertEqual((sources["good"], rows["good"]["artifact_ref"]), (["A"], "A"))

    def test_only_unversioned_member_assessments_can_use_legacy_adapter(self):
        unnamed = {k: v for k, v in self.good.items() if k != "output_name"}
        old = dict(overall_scientific_verdict="VERIFIED", consumption_eligibility=[unnamed])
        def settle(result):
            return OutputVerifier("1", lambda **job: result).assess(
                job_id="j", run_id="r", capability="meter@1",
                staged_files={name: (Path(name), self.sha) for name in self.outputs})

        for supplied in (old, LegacyAssessment(dict(old, schema=None)),
                         LegacyAssessment(dict(old, job_id="foreign")), LegacyAssessment(self.assess(unnamed))):
            result = settle(supplied).document
            self.assertIn("evaluation_error", result)
            self.assertEqual(result["consumption_eligibility"], [])
        restored = json.loads(settle(LegacyAssessment(old)).data)
        self.assertNotIn("schema", restored)
        self.assertEqual(restored["job_id"], "j")
        _, sources, rows = self.record(restored)
        self.assertEqual((sources["good"], rows["good"]["artifact_ref"]), (["A", "B"], None))

    def test_reassessment_and_digest_only_history_do_not_invent_a_file(self):
        row = {k: v for k, v in self.good.items() if k != "output_name"}
        receipt = {"consumption_eligibility": [row, dict(row, member_id="prior", artifact_ref="C"),
                                              dict(row, member_id="foreign", artifact_ref="F")]}
        _, sources, rows = self.record(receipt)
        self.assertEqual(sources["good"], ["A", "B"])
        self.assertIsNone(rows["good"]["artifact_ref"])
        self.assertEqual((sources["prior"], rows["prior"]["artifact_ref"]), (["C"], "C"))
        self.assertEqual((sources["foreign"], rows["foreign"]["artifact_ref"]), ([], None))
        self.assertEqual(rows["foreign"]["eligibility_status"], "INELIGIBLE_UNASSESSED")

    def test_member_digest_is_not_the_container_digest(self):
        member = dict(self.good, structure_sha256="b"*64, output_sha256=self.sha)
        receipt = self.assess(member, cohort_output_name="A.csv")
        summary, sources, rows = self.record(receipt)
        self.assertEqual(summary["overall_scientific_verdict"], "VERIFIED")
        self.assertEqual(rows["good"]["structure_sha256"], member["structure_sha256"])
        self.assertEqual(rows["good"]["eligibility_status"], "ELIGIBLE")
        self.assertEqual((sources["good"], rows["good"]["artifact_ref"]), (["A"], "A"))

    def test_unversioned_container_member_label_is_not_a_new_file_selection(self):
        # Older reviews of a single container identified the member by its internal
        # path. Only a container reference is provable for these assessments.
        self.outputs = {"candidate-cohort.json": self.outputs["A.csv"]}
        legacy = dict(self.good, output_name="items/part.txt", structure_sha256="b"*64, artifact_ref="A")
        _, sources, rows = self.record({"consumption_eligibility": [legacy]})
        self.assertEqual(rows["good"]["eligibility_status"], "ELIGIBLE")
        self.assertEqual((sources["good"], rows["good"]["artifact_ref"]), (["A"], "A"))
        typed = self.assess(legacy, cohort_output_name="candidate-cohort.json")
        self.assertEqual(typed["overall_scientific_verdict"], "UNASSESSED")

    def test_bad_member_never_inherits_a_valid_siblings_source(self):
        self.outputs["B.csv"]["sha256"] = "b" * 64
        unnamed = dict(self.good, member_id="other")
        del unnamed["output_name"]
        cases = {
            "opposed": dict(unnamed, output_sha256="b" * 64),
            "opposed_sha": dict(unnamed, sha256="b" * 64),
            "unmatched": dict(unnamed, structure_sha256="c" * 64),
            "missing_id": {k: v for k, v in self.good.items() if k != "member_id"},
            "empty_id": dict(self.good, member_id="  "),
            "numeric_id": dict(self.good, member_id=42),
        }
        for case, wrong in cases.items():
            for i in (0, 1):
                entries = [self.good]
                entries.insert(i, wrong)
                with self.subTest(case=case, index=i, path="staged"):
                    receipt = self.assess(*entries)
                    self.assertEqual(receipt["overall_scientific_verdict"], "UNASSESSED")
                    members = receipt["consumption_eligibility"]
                    self.assertEqual(members[i]["source_conflict"], wrong)
                    self.assertEqual(members[i]["eligibility_status"], "INELIGIBLE_UNASSESSED")
                    self.assertEqual(members[1 - i], self.good)
                with self.subTest(case=case, index=i, path="sealed"):
                    summary, sources, rows = self.record(dict(self.assess(), consumption_eligibility=entries))
                    self.assertEqual(summary["overall_scientific_verdict"], "UNASSESSED")
                    self.assertEqual(summary["member_source_conflicts"], [i])
                    self.assertEqual(summary["eligible_member_count"], 1)
                    self.assertEqual((sources["good"], rows["good"]["artifact_ref"]), (["A"], "A"))
                    self.assertFalse(any(k != "good" and v for k, v in sources.items()))

    def test_historical_aliases_identify_publications_in_either_order(self):
        a = dict(self.outputs["A.csv"], name="A.csv", rel_path="dir/A.csv")
        b = dict(self.outputs["B.csv"], name="B.csv", rel_path="dir/A.csv")
        unnamed = {k: v for k, v in self.good.items() if k != "output_name"}
        cases = (
            ("same_ref_aliased", [a], unnamed, "A"),
            ("unique_alias", [a], dict(self.good, output_name="dir/A.csv"), "A"),
            ("name_wins", [a, dict(b, rel_path="A.csv")], self.good, "A"),
            ("alias_collision", [a, b], dict(self.good, output_name="dir/A.csv"), None),
            ("separate_publications", [a, b], unnamed, None),
        )
        for case, items, member, expected in cases:
            for order in ([items, items[::-1]] if len(items) > 1 else [items]):
                with self.subTest(case=case, first=order[0]["name"]):
                    receipt = dict(self.assess(), consumption_eligibility=[member])
                    rows, sources = gate._resolve_receipt_members(
                        self.db, "r", receipt, gate._settled_outputs(order), None)
                    self.assertEqual(sources[0]["refs"], [expected] if expected else [])
                    self.assertEqual(rows[0]["artifact_ref"], expected)
                    self.assertEqual(rows[0]["eligibility_status"],
                                     "ELIGIBLE" if expected else "INELIGIBLE_UNASSESSED")

    def test_container_blocked_row_does_not_require_an_internal_digest(self):
        member = dict(self.good, structure_sha256="c" * 64)
        blocked = dict(self.good, member_id="absent", structure_sha256="",
                       eligibility_status="INELIGIBLE_UNASSESSED", reason="missing_sample")
        for entries in ([], [blocked, member], [member, blocked]):
            with self.subTest(order=[e["member_id"] for e in entries]):
                receipt = self.assess(*entries, cohort_output_name="A.csv")
                self.assertEqual(receipt["consumption_eligibility"], entries)
                summary, sources, rows = self.record(receipt)
                self.assertEqual(summary["overall_scientific_verdict"], "VERIFIED")
                self.assertEqual(summary["eligible_member_count"], int(bool(entries)))
                self.assertEqual(summary["blocked_member_count"], int(bool(entries)))
                self.assertEqual(sources, {"good": ["A"]} if entries else {})
                if entries:
                    self.assertEqual(rows["absent"]["reason"], "missing_sample")
                    self.assertEqual(rows["absent"]["artifact_ref"], "A")

    def test_empty_container_remains_a_recorded_negative_result(self):
        row = dict(self.good, structure_sha256="c" * 64, eligibility_status=gate.NATIVE_EMPTY_STATUS)
        receipt = self.assess(row, cohort_output_name="A.csv", verdict=gate.NATIVE_EMPTY_STATUS)
        self.assertEqual(receipt["consumption_eligibility"], [row])
        summary, sources, rows = self.record(receipt)
        self.assertEqual(summary["overall_scientific_verdict"], gate.NATIVE_EMPTY_STATUS)
        self.assertEqual((summary["eligible_member_count"], summary["blocked_member_count"]), (0, 1))
        self.assertEqual((sources["good"], rows["good"]["eligibility_status"]), (["A"], gate.NATIVE_EMPTY_STATUS))

    def test_unnamed_container_member_requires_unambiguous_evidence(self):
        unnamed = dict(self.good, structure_sha256="c" * 64)
        del unnamed["output_name"]
        selected = dict(unnamed, output_sha256=self.sha)
        for case, row, accepted in (
                ("output_digest", selected, True),
                ("no_selector", unnamed, False),
                ("opposed", dict(selected, sha256="b" * 64), False),
                ("also_standalone", dict(selected, structure_sha256=self.sha), False)):
            with self.subTest(case=case):
                receipt = self.assess(row, cohort_output_name="A.csv")
                verdict = "VERIFIED" if accepted else "UNASSESSED"
                self.assertEqual(receipt["overall_scientific_verdict"], verdict)
                sealed = dict(self.assess(cohort_output_name="A.csv"), consumption_eligibility=[row])
                for doc in (receipt, sealed):
                    summary, sources, _ = self.record(doc)
                    self.assertEqual(summary["overall_scientific_verdict"], verdict)
                    self.assertEqual(summary["eligible_member_count"], int(accepted))
                    self.assertEqual(sources["good"], ["A"] if accepted else [])

    def test_empty_digest_exception_cannot_authorize_a_member_or_hide_a_conflict(self):
        blocked = dict(self.good, member_id="absent", structure_sha256="",
                       eligibility_status="INELIGIBLE_UNASSESSED")
        for wrong in (dict(blocked, eligibility_status="ELIGIBLE"), dict(blocked, output_name="B.csv"),
                      dict(blocked, output_sha256="b" * 64), dict(blocked, member_id=" "),
                      dict(blocked, structure_sha256=None), dict(blocked, output_name=None)):
            with self.subTest(wrong=wrong):
                receipt = self.assess(wrong, cohort_output_name="A.csv")
                self.assertEqual(receipt["consumption_eligibility"][0].get("source_conflict"), wrong)
                sealed = dict(self.assess(cohort_output_name="A.csv"), consumption_eligibility=[wrong])
                summary, _, _ = self.record(sealed)
                self.assertEqual(summary["overall_scientific_verdict"], "UNASSESSED")
                self.assertEqual(summary["eligible_member_count"], 0)
