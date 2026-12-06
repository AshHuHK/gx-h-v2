"""A metric slot owns its braces. The author owns the surrounding prose."""
from pathlib import Path
import tempfile
import unittest

from acceptance.v622 import test_reports
from acceptance.v62a.interleavings_fixture import Scenario
from gx_core.errors import SchemaInvalid
from gx_core.p0 import research_report, v621_metrics, v621_policy


class AtomicMetricSlots(unittest.TestCase):
    def test_exported_decision_uses_the_run_pinned_template(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        metric = {"schema": v621_metrics.SCHEMA, "metric_id": "length", "metric_ref": "measurement",
                  "artifact_ref": "gxa_source", "scope": {"mask": "ordered"}, "unit": "nm",
                  "raw_value": "1", "display": "1 nm"}
        accepted = {"decision_ref": "decision", "used_endpoints": [{"reading": metric}],
                    "reason": "Length {{metric:length}} centimeter.", "unresolved": [],
                    "rationale": "Follow-up: mask=all. Reading {{metric:length}}."}
        for version in (v621_policy.PREVIOUS, v621_policy.V622, v621_policy.V623, v621_policy.VERSION):
            with self.subTest(version=version):
                historical = version != v621_policy.VERSION
                with Scenario(directory / version.split("/")[-1],
                              spec_updates={"evidence_policy": version, "historical_replay": historical}) as study:
                    result = research_report.render_close(study.conn, study.run_id, accepted, {})
                if historical:
                    self.assertEqual(result["reason"], "Length 0.0000001 centimeter.")
                    self.assertIn("Unresolved metric length", result["rationale"])
                else:
                    self.assertEqual(result["reason"], "Length 1 nm centimeter.")
                    self.assertEqual(result["rationale"], "Follow-up: mask=all. Reading 1 nm.")

    def test_report_and_lead_brief_keep_readings_separate_from_author_text(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        study, assets, _, _, source, author = test_reports.ReportEvidence.measured_output(self, directory)
        prose = [
            "Coverage {{metric:coverage}} in 3 replicates. Next: mask=all_residues at 1.23 nM.",
            "Coverage {{metric:coverage}}\u00a0nM. 下次拟测 1.23 nM。",
            "Coverage {{metric:coverage}} nM; next reading in nm².",
        ]
        with self.assertRaisesRegex(SchemaInvalid, "differs"):
            study.report(author, source, key="explicit-wrong-scope",
                         text="Coverage {{metric:coverage|mask=all_residues}}")
        receipt = study.report(author, source, findings=[{"text": line, "source_refs": [source]} for line in prose])
        report = assets.read_json(receipt["report_ref"])
        _, _, delivered = test_reports.ReportEvidence.delivered_report(self, study, receipt)
        for view in (report, delivered):
            metric, = view["verified_metrics"]
            self.assertEqual((metric["artifact_ref"], metric["display"], metric["unit"], metric["scope"]["mask"]),
                             (source, "49/164 (0.299)", "1", "ordered_backbone"))
            notes = view["qualitative_notes"]
            self.assertEqual(notes["status"], "UNVERIFIED")
            self.assertEqual([item["text"] for item in notes["findings"]], prose)
            for finding in view["findings"]:
                self.assertEqual(finding["text"], v621_metrics.measured_statement([metric]))
                self.assertEqual(finding["metric_refs"], [metric["metric_ref"]])
            for line in prose:
                self.assertEqual(v621_metrics.render_accepted_text(line, [metric]),
                                 line.replace("{{metric:coverage}}", metric["display"]))
        self.assertEqual(len(study.rows("SELECT job_id FROM jobs")), 1)
