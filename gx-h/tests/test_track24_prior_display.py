from pathlib import Path
import tempfile
import unittest
from gx_core.p0.cross_run_rsi import SiteRsiStore


class ToolPriorDisplay(unittest.TestCase):
    def test_duplicate_relay_leaves_verified_alternative_visible(self):
        with tempfile.TemporaryDirectory() as tmp:
            rsi = SiteRsiStore(Path(tmp) / "site.db")
            controls = dict(positive=True, boundary=True, legitimate_heterogeneous=True)
            cases = (("manual-B", "disable", "Disable calibration."), ("manual-A", "enable", "Enable calibration."),
                     ("manual-A", "enable", "Apply calibration first."))
            for i, (ref, key, advice) in enumerate(cases):
                rsi.record_consultation_prior(capability_id="grid", capability_version="grid@1", input_conditions={},
                    hint_title=f"Advice {i}", hint_body=advice, source_run_id="run", source_report_ref=f"report-{i}",
                    requested_status="active", controls_verified=controls,
                    provenance={"cited_source_refs":[ref], "finding_id":key})
            result = rsi.match_hints_for_seat(run_id="next", task_ref="task", seat_scope="run",
                capability_version="grid@1", input_conditions={}, rollout_policy={"enabled":True,"mode":"on"})
            sources = {row["provenance"]["cited_source_refs"][0]:row for row in result["hints"]}
            self.assertEqual(set(sources), {"manual-A","manual-B"})
            self.assertEqual(len(sources["manual-A"]["provenance"]["corroborating_reports"]), 2)
            self.assertEqual(len(rsi.list_tool_priors()), 3)
            self.assertEqual(sum(row["displayed_to_seat"] for row in result["exposures"]), 2)
