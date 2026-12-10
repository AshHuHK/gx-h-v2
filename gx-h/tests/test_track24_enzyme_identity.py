"""Read immutable measurement rows through an admitted review job and its formal export."""
from contextlib import closing
import json
from pathlib import Path
import tempfile
import unittest

from gx_core.p0 import research_report, v6_goal, v6_jobs, version_routing
from gx_core.persistence import store
from test_enzyme_pipeline_v3 import _admit_study, _run_review_node, lead, native_state
from test_track22_batch1 import _write_epistasis_inputs


class EnzymeMeasurementIdentity(unittest.TestCase):
    def review(self, last_row, reverse=False):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        work = Path(tmp)
        values = [("WT", 1, "ctrl"), ("A", 2, "single-A"), ("B", 2, "single-B"),
                  ("AB", 1, "rep-1"), ("AB", 6, "rep-2"), ("AB", 1, last_row)]
        conditions = {"substrate_id": "trehalose", "temperature_c": 50, "ph": 7, "duration_minutes": 30}
        rows = [{"variant_id": subject, "stage": "initial_rate_kinetics", "endpoint": "kcat",
                 "condition_key": "instrument", "value": value, "unit": "s^-1",
                 "source_ref": "source-table", "source": "instrument", "conditions": conditions, "row_id": loc} for subject, value, loc in values]
        paths = _write_epistasis_inputs(work / "inputs", {"records": rows[::-1] if reverse else rows})
        paths["assay"] = work / "assay.json"
        paths["assay"].write_text(json.dumps({"schema": "gx.enzyme_assay/2", "parent_id": "TEST_ENZ",
            **conditions, "substrate_smiles": "CO", "target_endpoint": {"measurement_stage": "initial_rate_kinetics",
            "endpoint": "kcat", "unit": "s^-1", "conditions": conditions, "source": "PI conditions"}}))
        state, rid = _admit_study(work, run_key="identity", goal="Report the supplied paired readings.",
                                  input_files=[{"path": str(v), "role": k} for k, v in paths.items()],
                                  extra_spec={"capability_collections": ["enzyme_activity"]})
        with native_state(state), closing(store.open_store(state / "gx.db")) as db:
            source = db.execute("SELECT inputs_json FROM runs WHERE run_id=?", (rid,)).fetchone()[0]
            refs = {item["role"]: item["artifact_ref"] for item in json.loads(source)["files"]}
            node = _run_review_node(db, rid, state, capability="enzyme-epistasis-review",
                                    inputs=[refs[k] for k in paths], branch_name="review", node_name="measure")
            self.assertEqual(node["status"], "SUCCEEDED")
            v6_goal.ensure_task(db, rid)
            call = lead(db, rid, state)
            call("gx_read_artifact", {"ref": node["result_ref"], "endpoint_offset": 0})
            call("gx_decide_revision", {"decision": {"rationale": "Finish the measurement audit.", "ops": [
                {"op": "close_run", "reason": "Preserve each identified reading.", "claim_refs": [], "unresolved": []}]}})
            v6_jobs.advance(db, rid)
            research_report.export(db, rid, work / "export", {"command": "gx-p0 research"})
            out = work / "export/research" / rid
            formal = json.loads((out / "result.json").read_text())["enzyme_formal_summary"]
            doc = formal["epistasis_reviews"][0]
            measured = doc["quads"][0]["experimental_measurements"][0]
            stats = next((s for s in doc.get("evidence_summary", []) if s["subject"] == "AB"), {})
            return measured, stats, formal["grounded_summary"], (out / "REPORT.md").read_text()

    def test_duplicate_row_independent_repeat_unlocated_and_permuted_import(self):
        duplicate, summary, opening, page = self.review("rep-1")
        self.assertEqual(duplicate["epsilon"], 0.5)
        self.assertEqual([summary[k] for k in ("n_received", "n_located", "n_used", "value", "min", "max")],
                         [3, 2, 2, 3.5, 1, 6])
        for marker in ("received 3, located 2, used 2", "mean 3.5", "range 1–6"):
            self.assertIn(marker, opening)
            self.assertIn(marker, page.split("## Formal Enzyme Facts")[0])
        self.assertIn("source-table#rep-2", page)
        self.assertEqual(self.review("rep-1", reverse=True)[:2], (duplicate, summary))
        repeated, summary, *_ = self.review("rep-3")
        self.assertEqual(summary["n_used"], 3)
        self.assertAlmostEqual(summary["value"], 8 / 3)
        self.assertAlmostEqual(repeated["epsilon"], -1 / 3, places=5)
        _, unknown, *_ = self.review(None)
        self.assertEqual(unknown["n_unlocated"], 1)
        self.assertEqual(unknown["n_used"], 3)
        self.assertIn("uncertain", unknown["judgment_note"])

    def test_explicit_prior_method_version_is_preserved(self):
        family = "enzyme-epistasis-review"
        scope = dict(enabled={family + "@3", family + "@4"}, selectable=set(), disabled=set(), is_banned=lambda _: False)
        self.assertEqual(version_routing.resolve_with_receipt(family + "@3", scope)[0], family + "@3")
