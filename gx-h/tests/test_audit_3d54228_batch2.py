"""Targeted regression tests for Audit 3d54228 Batch 2 (#3 conformer v2 and #6 enzyme review @7)."""
from contextlib import closing
import json
from pathlib import Path
import tempfile
import unittest

from acceptance.v622.test_close import close_decision
from gx_core.artifacts import ArtifactService
from gx_core.domain import ids
from gx_core.p0 import manifest, v6_goal, v6_jobs
from gx_core.persistence import store
from gx_struct_math.conformer import DIGEST_VERSION, conformer_digest, coordinate_facts
from tests import test_review_claim_dependencies as fixture
from tests.test_endpoints_enzyme_and_sources import export
from tests.frozen_method_fixture import frozen_options
from tests.test_enzyme_pipeline_v3 import _admit_study, _run_review_node, lead, native_state
from tests.test_phase1_commit1c import _publish_file
from tests.test_recorded_conformer_digests import STRUCTURE, Settled
from tests.test_topology_endpoint_consistency import _14mer_mmcif


class AuditBatch2ConformerV2(unittest.TestCase):
    def test_conformer_digest_v2_distinguishes_declared_construct_and_handles_mixed_v1(self):
        self.assertEqual(DIGEST_VERSION, "gx.conformer_digest/3")
        extended = _14mer_mmcif(present_range=(1, 13))
        short = extended.replace("2 14 GLY\n", "")
        self.assertNotEqual(short, extended)

        # Equivalent rewrite: comments/blank lines and an unevaluated bystander chain Q
        commented = "# audit comment header\n" + short + "\n# trailing note\n"
        bystander = short.replace(
            "2 13 PRO\n",
            "2 13 PRO\n3 1 ALA\n",
        ).replace(
            "P 2\n",
            "P 2\nQ 3\n",
        ).replace(
            "2 polymer\n",
            "2 polymer\n3 polymer\n",
        )
        # Digest comparison on ligand chain P
        d_short = conformer_digest(coordinate_facts(short.encode(), chains=("P",)))
        d_ext = conformer_digest(coordinate_facts(extended.encode(), chains=("P",)))
        d_comment = conformer_digest(coordinate_facts(commented.encode(), chains=("P",)))
        d_bystander = conformer_digest(coordinate_facts(bystander.encode(), chains=("P",)))
        self.assertNotEqual(d_short, d_ext)
        self.assertEqual(d_short, d_comment)
        self.assertEqual(d_short, d_bystander)

        work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        target_path = work / "target.json"
        target_path.write_text(json.dumps({
            "schema": "gx.target_spec/1",
            "target_id": "audit-batch2",
            "entities": [
                {"role": "target", "chain": "A"},
                {"role": "binder", "chain": "P"},
            ],
        }))

        case = Settled()
        case.setUp()
        self.addCleanup(case.doCleanups)

        def deposit(name, data, inputs=(), outputs=None):
            case.settle(name, files={"model.cif": data}, outputs=outputs or [STRUCTURE], inputs=inputs)
            sealed = manifest.read_manifest(case.conn, name)["completion"]
            item = next(o for o in sealed["outputs"] if o["output_name"] == "model.cif")
            pin = sealed.get("sci_verification_receipt")
            receipt = (
                json.loads(case.assets.read_bytes(pin["artifact_ref"], expected_sha256=pin["sha256"]))
                if pin else None
            )
            return item, receipt

        target = _publish_file(
            case.conn, case.assets, run_id=case.run_id, namespace=case.run_id + "/in",
            rel_path="target.json", src=target_path, kind="gx_target_spec", origin="INGEST",
        )
        binding = {"role": "target_spec", "artifact_ref": target["artifact_ref"], "sha256": target["sha256"]}

        # Parent settled under current digest version (/3) (target.json binds both target chain A and binder chain P)
        d_short_all = conformer_digest(coordinate_facts(short.encode(), chains=("A", "P")))
        parent, parent_receipt = deposit("gxj_b2_short", short.encode(), [binding])
        p_struct = parent_receipt["layer3_coordinate_recomputation"]["structures"][0]
        self.assertEqual(p_struct["conformer_digest_version"], "gx.conformer_digest/3")
        self.assertEqual(p_struct["conformer_digest"], d_short_all)

        parent_edge = {"role": "structure", "artifact_ref": parent["artifact_ref"], "sha256": parent["sha256"]}

        # Extended 14-res construct child -> same_instance MUST be False
        child_ext, _ = deposit("gxj_b2_ext", extended.encode(), [binding, parent_edge])
        self.assertEqual([p["same_instance"] for p in child_ext["forwarding"]["parents"]], [False])

        # Commented rewrite child -> same_instance MUST be True
        child_comment, _ = deposit("gxj_b2_comment", commented.encode(), [binding, parent_edge])
        self.assertEqual([p["same_instance"] for p in child_comment["forwarding"]["parents"]], [True])

        # Pure-transfer (no target_spec -> unmeasured child) of extended construct -> same_instance MUST be False
        child_pure_ext, _ = deposit("gxj_b2_pure_ext", extended.encode(), [parent_edge])
        self.assertEqual([p["same_instance"] for p in child_pure_ext["forwarding"]["parents"]], [False])

        # Pure-transfer of commented rewrite -> same_instance MUST be True
        child_pure_same, _ = deposit("gxj_b2_pure_same", commented.encode(), [parent_edge])
        self.assertEqual([p["same_instance"] for p in child_pure_same["forwarding"]["parents"]], [True])

        # Mixed /1 parent -> /2 child fallback: simulate a historical /1 receipt without conformer_digest_version
        legacy_parent, legacy_receipt = deposit("gxj_b2_legacy_v1", short.encode(), [binding])
        legacy_struct = legacy_receipt["layer3_coordinate_recomputation"]["structures"][0]
        legacy_struct.pop("conformer_digest_version", None)
        legacy_struct["conformer_digest"] = "0" * 64  # deliberate v1 digest mismatch
        legacy_path = work / "legacy_receipt.json"
        legacy_path.write_text(json.dumps(legacy_receipt))
        new_pin = _publish_file(
            case.conn, case.assets, run_id=case.run_id, namespace=case.run_id + "/legacy",
            rel_path="legacy_receipt.json", src=legacy_path, kind="sci_verification_receipt", origin="INGEST",
        )
        comp_row = json.loads(
            case.conn.execute(
                "SELECT completion_json FROM p0_execution_manifests WHERE job_id=?",
                ("gxj_b2_legacy_v1",),
            ).fetchone()[0]
        )
        comp_row["sci_verification_receipt"] = {"artifact_ref": new_pin["artifact_ref"], "sha256": new_pin["sha256"]}
        case.conn.execute(
            "UPDATE p0_execution_manifests SET completion_json=?, completion_sha256=? WHERE job_id=?",
            (json.dumps(comp_row), ids.sha256_of_obj(comp_row), "gxj_b2_legacy_v1"),
        )
        legacy_edge = {
            "role": "structure",
            "artifact_ref": legacy_parent["artifact_ref"],
            "sha256": legacy_parent["sha256"],
        }
        mixed_same, _ = deposit("gxj_b2_mixed_same", commented.encode(), [binding, legacy_edge])
        self.assertEqual([p["same_instance"] for p in mixed_same["forwarding"]["parents"]], [True])
        mixed_ext, _ = deposit("gxj_b2_mixed_ext", extended.encode(), [binding, legacy_edge])
        self.assertEqual([p["same_instance"] for p in mixed_ext["forwarding"]["parents"]], [False])

        # Mixed /2 parent -> /3 child fallback: simulate a historical /2 receipt
        legacy_v2_parent, legacy_v2_receipt = deposit("gxj_b2_legacy_v2", short.encode(), [binding])
        legacy_v2_struct = legacy_v2_receipt["layer3_coordinate_recomputation"]["structures"][0]
        legacy_v2_struct["conformer_digest_version"] = "gx.conformer_digest/2"
        legacy_v2_struct["conformer_digest"] = "1" * 64  # deliberate v2 digest differing from v3
        legacy_v2_path = work / "legacy_v2_receipt.json"
        legacy_v2_path.write_text(json.dumps(legacy_v2_receipt))
        v2_pin = _publish_file(
            case.conn, case.assets, run_id=case.run_id, namespace=case.run_id + "/legacy_v2",
            rel_path="legacy_v2_receipt.json", src=legacy_v2_path, kind="sci_verification_receipt", origin="INGEST",
        )
        comp_v2 = json.loads(
            case.conn.execute(
                "SELECT completion_json FROM p0_execution_manifests WHERE job_id=?",
                ("gxj_b2_legacy_v2",),
            ).fetchone()[0]
        )
        comp_v2["sci_verification_receipt"] = {"artifact_ref": v2_pin["artifact_ref"], "sha256": v2_pin["sha256"]}
        case.conn.execute(
            "UPDATE p0_execution_manifests SET completion_json=?, completion_sha256=? WHERE job_id=?",
            (json.dumps(comp_v2), ids.sha256_of_obj(comp_v2), "gxj_b2_legacy_v2"),
        )
        v2_edge = {
            "role": "structure",
            "artifact_ref": legacy_v2_parent["artifact_ref"],
            "sha256": legacy_v2_parent["sha256"],
        }
        mixed_v2_same, _ = deposit("gxj_b2_mixed_v2_same", commented.encode(), [binding, v2_edge])
        self.assertEqual([p["same_instance"] for p in mixed_v2_same["forwarding"]["parents"]], [True])
        mixed_v2_ext, _ = deposit("gxj_b2_mixed_v2_ext", extended.encode(), [binding, v2_edge])
        self.assertEqual([p["same_instance"] for p in mixed_v2_ext["forwarding"]["parents"]], [False])


class AuditBatch2EnzymeReviewV7(unittest.TestCase):
    def _run_cases(self, work, target, measurement_cases, capability="glycosidase-activity-review@7"):
        files = fixture._nth1_archived_files(work)
        context = fixture._nth1_context_doc(include_95_exploratory=False)
        context["target_endpoint"] = dict(target, provenance={"source": "audit batch2 plan"})
        files["review_context"] = work / "context.json"
        files["review_context"].write_text(json.dumps(context))
        base_meas = json.loads(files["measurements"].read_bytes())
        for label, cohorts_list, stage_cohorts_list in measurement_cases:
            doc = dict(base_meas, cohorts=cohorts_list, stage_cohorts=stage_cohorts_list)
            p = work / f"{label}.json"
            p.write_text(json.dumps(doc))
            files[label] = p

        study = work / "run"
        study.mkdir()
        state, run = _admit_study(
            study,
            run_key="audit-b2-enz",
            goal="Verify unified enzyme endpoint validation across cohorts and stage_cohorts.",
            input_files=[{"role": k, "path": str(v)} for k, v in files.items()],
            extra_spec={
                "capability_collections": ["enzyme_activity"],
                "capability_options": frozen_options(capability),
                "run_budget": {
                    "job_submissions": 20,
                    "cpu_seconds": 7200,
                    "worker_tasks": 40,
                    "api_calls": 60,
                    "tokens": 600000,
                    "gpu_jobs": 0,
                    "gpu_minutes": 0,
                },
            },
        )
        with native_state(state), closing(store.open_store(state / "gx.db")) as db:
            assets = ArtifactService(db)
            raw = json.loads(db.execute("SELECT inputs_json FROM runs WHERE run_id=?", (run,)).fetchone()[0])
            refs = {r["role"]: r["artifact_ref"] for r in raw["files"]}
            outputs = {}
            docs = {}
            for label, _, _ in measurement_cases:
                ins = [refs[label if k == "measurements" else k] for k in fixture.ReviewClaimDependencies.order]
                job = _run_review_node(
                    db, run, state, capability=capability,
                    inputs=ins, branch_name=label, node_name="rev_" + label,
                )
                self.assertEqual(job["status"], "SUCCEEDED", f"Job failed for {label}")
                outputs[label] = job["result_ref"]
                docs[label] = assets.read_json(job["result_ref"])

            v6_goal.ensure_task(db, run)
            call = lead(db, run, state)
            decision = close_decision(list(outputs.values()))
            decision["metric_refs"] = []
            for ref in outputs.values():
                page = call("gx_read_artifact", {"ref": ref, "endpoint_offset": 0})
                decision["metric_refs"].append(ref + "#" + page["endpoint_rows"][0]["key"])
            call("gx_decide_revision", {"decision": decision})
            v6_jobs.advance(db, run)
            exported, _ = export(db, run, work)
            projected = {row["artifact_ref"]: row for row in exported["enzyme_formal_summary"]["reviews"]}
            return {label: (docs[label], projected[outputs[label]]) for label, _, _ in measurement_cases}

    def test_km_cohorts_and_stage_cohorts_are_identical_and_exclude_invalid_km(self):
        routed = json.loads((Path(__file__).resolve().parents[1] / "config/version_routing.json").read_text())
        default_cap = next(
            t["glycosidase-activity-review"]["verified_default_version"]
            for t in routed.values()
            if isinstance(t, dict) and "glycosidase-activity-review" in t
        )
        self.assertEqual(default_cap, "glycosidase-activity-review@8")

        work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        assay = json.loads(fixture._nth1_archived_files(work / "probe")["assay"].read_bytes())
        conditions = {k: assay[k] for k in ("substrate_id", "temperature_c", "ph", "duration_minutes")}
        target = {
            "endpoint": "Km",
            "unit": "mM",
            "measurement_stage": "initial_rate_kinetics",
            "conditions": conditions,
        }
        base = dict(target, source="synthetic instrument row", selection="observed", wt=1)
        cases = [
            ("zero_cohorts", [dict(base, variants={"F388M": 0})], []),
            ("zero_stage", [], [dict(base, variants={"F388M": 0})]),
            ("pos_cohorts", [dict(base, variants={"F388M": 0.5})], []),
            ("pos_stage", [], [dict(base, variants={"F388M": 0.5})]),
            ("mixed_cohorts", [dict(base, variants={"F388M": 0, "K461E": 0.5})], []),
            ("mixed_stage", [], [dict(base, variants={"F388M": 0, "K461E": 0.5})]),
            ("wt_zero_km", [dict(base, wt=0, variants={"F388M": 0.5})], []),
            ("fit_failed_km", [dict(base, variants={"F388M": {"status": "fit_failed", "reason": "no_saturation"}})], []),
        ]
        res = self._run_cases(work, target, cases, capability=default_cap)

        # 1. Invalid Km = 0: cohorts and stage_cohorts produce identical UNASSESSED & 0/0/0 denominators
        for label in ("zero_cohorts", "zero_stage"):
            doc, proj = res[label]
            te = doc["target_endpoint_evaluation"]
            self.assertEqual((te["status"], te["reason_code"]), ("UNASSESSED", "invalid_target_observations"))
            self.assertEqual(
                (te["n_target_absolute_variants"], te["n_target_paired_variants"], te["n_target_log2_effect_variants"]),
                (0, 0, 0),
            )
            self.assertEqual(doc["n_observed_variants"], 0)
            self.assertEqual(doc["n_target_observed_variants"], 0)
            self.assertEqual(doc["evidence_summary"], [])
            cohort = (doc["cohorts"] or doc["stage_cohorts"])[0]
            self.assertEqual(cohort["variants"]["F388M"], 0)
            self.assertEqual(cohort["invalid_observations"]["F388M"]["status"], "invalid_km")
            self.assertEqual(proj["target_counts"], {"absolute": 0, "paired": 0, "log2_effect": 0})
            self.assertEqual(proj["target_endpoint_status"], "UNASSESSED")

        # 2. Valid Km = 0.5: cohorts and stage_cohorts produce identical ASSESSED & 1/1/1 denominators
        for label in ("pos_cohorts", "pos_stage"):
            doc, proj = res[label]
            te = doc["target_endpoint_evaluation"]
            self.assertEqual((te["status"], te["reason_code"]), ("ASSESSED", "matched"))
            self.assertEqual(
                (te["n_target_absolute_variants"], te["n_target_paired_variants"], te["n_target_log2_effect_variants"]),
                (1, 1, 1),
            )
            self.assertEqual(doc["n_observed_variants"], 1)
            self.assertEqual(proj["target_counts"], {"absolute": 1, "paired": 1, "log2_effect": 1})
        self.assertEqual(res["pos_cohorts"][0]["evidence_summary"], res["pos_stage"][0]["evidence_summary"])

        # 3. Mixed cohort (one invalid Km=0 + one valid Km=0.5): job succeeds and valid sibling survives
        for label in ("mixed_cohorts", "mixed_stage"):
            doc, proj = res[label]
            te = doc["target_endpoint_evaluation"]
            self.assertEqual((te["status"], te["reason_code"]), ("ASSESSED", "matched"))
            self.assertEqual(
                (te["n_target_absolute_variants"], te["n_target_paired_variants"], te["n_target_log2_effect_variants"]),
                (1, 1, 1),
            )
            self.assertEqual(te["target_invalid_ids"], ["F388M"])
            self.assertEqual(proj["target_counts"], {"absolute": 1, "paired": 1, "log2_effect": 1})
        self.assertEqual(res["mixed_cohorts"][0]["evidence_summary"], res["mixed_stage"][0]["evidence_summary"])

        # 4. Invalid Km WT = 0: variant observed (1), unpaired (0), log2 (0)
        doc_wt, proj_wt = res["wt_zero_km"]
        self.assertEqual(doc_wt["target_endpoint_evaluation"]["status"], "UNASSESSED")
        self.assertEqual(doc_wt["target_endpoint_evaluation"]["reason_code"], "no_paired_observations")
        self.assertEqual(proj_wt["target_counts"], {"absolute": 1, "paired": 0, "log2_effect": 0})
        self.assertIn("wt_observation_issue", doc_wt["cohorts"][0])

        # 5. Explicit fit_failed Km: distinct invalid record, 0/0/0
        doc_ff, _ = res["fit_failed_km"]
        self.assertEqual(doc_ff["target_endpoint_evaluation"]["reason_code"], "invalid_target_observations")
        self.assertEqual(doc_ff["cohorts"][0]["invalid_observations"]["F388M"]["status"], "fit_failed")

    def test_residual_zero_activity_vs_below_loq_across_both_inputs(self):
        work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        conditions = {
            "preheat_temperature_c": 60,
            "preheat_ph": 7,
            "preheat_duration_minutes": 30,
            "assay_temperature_c": 30,
            "assay_ph": 7,
            "assay_substrate_id": "CHEBI:16551",
        }
        target = {
            "endpoint": "residual_activity_pct",
            "unit": "%",
            "measurement_stage": "post_preheat_residual_activity",
            "conditions": conditions,
            "residual_reference": "unheated control",
        }
        base = dict(target, source="plate reader", selection="observed", wt=100)
        cases = [
            ("zero_in_cohorts", [dict(base, variants={"F388M": 0})], []),
            ("zero_in_stage", [], [dict(base, variants={"F388M": 0})]),
            ("below_loq_stage", [], [dict(base, variants={"F388M": {"status": "below_loq", "loq": 1.0}})]),
        ]
        res = self._run_cases(work, target, cases, capability="glycosidase-activity-review@7")

        # Valid measured zero residual activity: 1 / 1 / 0 across both cohorts and stage_cohorts
        for label in ("zero_in_cohorts", "zero_in_stage"):
            doc, proj = res[label]
            te = doc["target_endpoint_evaluation"]
            self.assertEqual((te["status"], te["reason_code"]), ("ASSESSED", "matched"))
            self.assertEqual(te["target_observed_zero_ids"], ["F388M"])
            self.assertEqual(proj["target_counts"], {"absolute": 1, "paired": 1, "log2_effect": 0})

        # Below-LOQ stays distinct from measured zero and invalid fit failure
        doc_loq, proj_loq = res["below_loq_stage"]
        te_loq = doc_loq["target_endpoint_evaluation"]
        self.assertEqual((te_loq["status"], te_loq["reason_code"]), ("UNASSESSED", "below_loq_only"))
        self.assertEqual(te_loq["target_observed_zero_ids"], [])
        self.assertEqual(te_loq["target_below_loq_ids"], ["F388M"])
        self.assertEqual(proj_loq["target_counts"], {"absolute": 0, "paired": 0, "log2_effect": 0})


if __name__ == "__main__":
    unittest.main()
