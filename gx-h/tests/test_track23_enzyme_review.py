"""Reproduce duplicate observations and verify the default Job-to-report path."""
import json
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from test_enzyme_pipeline_v3 import _admit_study, _run_review_node, lead, native_state
from test_track22_batch1 import _write_epistasis_inputs
from gx_core.p0 import research_report, v6_goal, v6_jobs
from gx_core.persistence import store


class DuplicateReview(unittest.TestCase):
    def test_earlier_authorization_keeps_its_verified_review_version(self):
        from gx_core.p0.version_routing import resolve_with_receipt

        family = "enzyme-epistasis-review"
        scope = dict(enabled={family + "@1", family + "@2"}, selectable=set(), disabled=set(), is_banned=lambda _: False)
        self.assertEqual(resolve_with_receipt(family, scope)[0], family + "@2")

    def test_default_review_job_exports_both_observations_in_either_order(self):
        conditions = {"substrate_id": "trehalose", "ph": 7.0, "temperature_c": 60, "duration_minutes": 30}
        observed = [{"variant_id": ident, "stage": "initial_rate_kinetics", "endpoint": "kcat",
                     "value": value, "unit": "s^-1", "condition_key": "one", "source_ref": source, "source": source, "conditions": conditions}
                    for ident, value, source in (("WT", 1, "wt-a"), ("A", 2, "single-a"),
                                                 ("B", 2, "single-b"), ("AB", 1, "plate-low"),
                                                 ("AB", 8, "plate-high"))]
        summaries = []
        for with_optional, records in enumerate((observed, observed[::-1])):
            with tempfile.TemporaryDirectory() as temp:
                work = Path(temp)
                paths = _write_epistasis_inputs(work / "inputs", {"records": records})
                paths["coupled_stability"] = paths.pop("coupled")
                paths["assay"] = work / "assay.json"
                paths["assay"].write_text(json.dumps({"schema": "gx.enzyme_assay/2", "parent_id": "TEST_ENZ",
                    **conditions, "substrate_smiles": "CO", "target_endpoint": {"measurement_stage": "initial_rate_kinetics",
                     "endpoint": "kcat", "unit": "s^-1", "conditions": conditions, "source": "PI conditions"}}))
                path = paths["temperature_model"]
                doc = json.loads(path.read_bytes())
                doc["conditioned_on"] = ["temperature_c"]
                path.write_text(json.dumps(doc))
                if with_optional:
                    single = json.loads(paths["coupled_stability"].read_bytes())
                    single.update(schema="gx.enzyme_stability_scores/2", method="single-site-control")
                    paths["single_site_b"] = work / "single-site.json"
                    paths["single_site_b"].write_text(json.dumps(single))
                inputs = [{"role": k, "path": str(p)} for k, p in paths.items()]
                state, rid = _admit_study(work, run_key="replicates", goal="Review the supplied control observations",
                                          input_files=inputs, extra_spec={"capability_collections": ["enzyme_activity"]})
                with native_state(state), closing(store.open_store(state / "gx.db")) as db:
                    files = json.loads(db.execute("SELECT inputs_json FROM runs WHERE run_id=?", (rid,)).fetchone()[0])["files"]
                    refs = {entry["role"]: entry["artifact_ref"] for entry in files}
                    node = _run_review_node(db, rid, state, capability="enzyme-epistasis-review",
                                            inputs={k: refs[k] for k in paths}, branch_name="review", node_name="review_node")
                    self.assertEqual(node["status"], "SUCCEEDED", [tuple(r) for r in db.execute(
                        "SELECT payload_json FROM events WHERE subject_id=? ORDER BY event_id DESC LIMIT 2",
                        (node["node_id"],))])
                    job = db.execute("SELECT status,capability_version FROM jobs WHERE run_id=? AND job_id=?",
                                     (rid, node["job_id"])).fetchone()
                    self.assertEqual(tuple(job), ("SUCCEEDED", "6"))
                    admission = json.loads(db.execute("SELECT admission_json FROM p0_execution_manifests WHERE job_id=?",
                                                      (node["job_id"],)).fetchone()[0])
                    self.assertEqual({i["role"]: i["artifact_ref"] for i in admission["inputs"]}, refs)
                    v6_goal.ensure_task(db, rid)
                    call = lead(db, rid, state)
                    call("gx_read_artifact", {"ref": node["result_ref"], "endpoint_offset": 0})
                    call("gx_decide_revision", {"decision": {"rationale": "Finish reviewing the supplied observations.",
                         "ops": [{"op": "close_run", "reason": "The paired data include two distinct observations.",
                                  "claim_refs": [], "unresolved": []}]}})
                    v6_jobs.advance(db, rid)
                    out = work / "export"
                    research_report.export(db, rid, out, {"command": "gx-p0 research"})
                    out = out / "research" / rid
                    md = (out / "REPORT.md").read_text()
                    for marker in ("enzyme-epistasis-review@6", "plate-low", "plate-high", "temperature_c", "unknown"):
                        self.assertIn(marker, md)
                    summary = json.loads((out / "result.json").read_bytes())
                    formal = summary["enzyme_formal_summary"]
                    quad = formal["epistasis_reviews"][0]["quads"][0]
                    entry, = quad["experimental_measurements"]
                    self.assertEqual(entry["operands"]["ab"], 4.5)
                    self.assertEqual({r["source_ref"] for r in entry["observations_by_variant"]["AB"]},
                                     {"plate-high", "plate-low"})
                    summaries.append((entry, quad["summary"]))
        self.assertEqual(summaries[0], summaries[1])
