"""Signed module limitations and Lead delivery keep the author's words and bound readings distinct."""
from pathlib import Path
import tempfile
import unittest

from acceptance.v622 import test_reports


class ModuleGapAttribution(unittest.TestCase):
    def test_gaps_in_signed_report_and_actual_lead_brief(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        study, assets, _, _, source, author = test_reports.ReportEvidence.measured_output(self, directory)
        gaps = ["Repeat in 3 replicates using mask=all_residues.",
                "下次拟测 1.23\u00a0nM；该浓度仍属计划。"]
        receipt = study.report(author, source, text="Observed {{metric:coverage}} in 3 replicates.", gaps=gaps)
        signed = assets.read_json(receipt["report_ref"])
        _, _, brief = test_reports.ReportEvidence.delivered_report(self, study, receipt)
        for view in (signed, brief):
            with self.subTest(view="signed" if view is signed else "lead"):
                metric, = view["verified_metrics"]
                self.assertEqual((metric["artifact_ref"], metric["display"], metric["scope"]["mask"]),
                                 (source, "49/164 (0.299)", "ordered_backbone"))
                self.assertEqual(view["qualitative_notes"]["gaps"], gaps)
                self.assertEqual(view["qualitative_notes"].get("evidence_status"), "AUTHOR_INTERPRETATION")
                self.assertIn("作者解读", view["qualitative_notes"]["label"])
                for finding in view["findings"]:
                    self.assertNotIn("1.23", finding["text"])
                    self.assertNotIn("replicates", finding["text"])
        self.assertEqual(signed["gaps"], gaps)
        self.assertEqual(signed.get("gaps_attribution"), "AUTHOR_INTERPRETATION")
        self.assertNotIn("gaps", brief)
