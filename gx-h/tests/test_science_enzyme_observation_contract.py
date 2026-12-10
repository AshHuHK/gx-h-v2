"""Measure enzyme evidence through the isolated worker argv published by each signed package."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from gx_core.p0 import enzyme_report_projection
from tests.test_enzyme_pipeline_v3 import _nth1_archived_files, _nth1_context_doc
from tests.test_track22_batch1 import _write_epistasis_inputs


ROOT = Path(__file__).resolve().parents[1]
PLUGINS = ROOT / "plugins/installed"
INITIAL = "initial_rate_kinetics"
CONTINUOUS = "continuous_reaction_timepoint_rate"
RESIDUAL = "post_preheat_residual_activity"


def worker(name, inputs, work):
    directory = PLUGINS / f"org.gx.{name}/1.7.0"
    recipe, = (directory / "methods").glob("*.json")
    method = json.loads(recipe.read_bytes())
    manifest = method["manifest"]
    out = work / "out"
    out.mkdir(exist_ok=True)
    bindings = {
        "{env.python}": sys.executable,
        "{entry_script}": str(directory / method["entry_script"]),
        "{out.dir}": str(out),
        **{"{in." + k + "}": str(path) for k, path in inputs.items()},
        **{"{data." + str(i) + "}": p.replace("{harness}", str(ROOT))
           for i, p in enumerate(manifest["required_data"])},
    }
    argv = [bindings.get(arg, arg) for arg in manifest["entry"]["argv_template"]]
    run = subprocess.run(argv, cwd=out, capture_output=True, text=True)
    if run.returncode:
        raise AssertionError(run.stderr)
    return json.loads((out / "report.json").read_bytes())


def measurements(ids, *, unit="s^-1", endpoint="kcat"):
    readings = {"WT": 1, "A": 2, "B": 2, "AB": 4.5}
    return [{"variant_id": vid, "value": readings[vid], "row_id": vid, "source_ref": "assay",
             "stage": INITIAL, "condition_key": "one", "endpoint": endpoint, "unit": unit}
            for vid in ids]


class SignedEnzymeObservations(unittest.TestCase):
    def setUp(self):
        self.work = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def epistasis(self, records):
        paths = _write_epistasis_inputs(self.work, {"records": records})
        return worker("enzyme-epistasis", dict(paths, coupled_stability=paths["coupled"],
                      single_site_a=paths["measurements"], single_site_b=paths["measurements"]), self.work)

    def activity(self, target, row, *, container="cohorts"):
        paths = _nth1_archived_files(self.work)
        context = _nth1_context_doc(include_95_exploratory=False)
        context["target_endpoint"] = dict(target, provenance={"source": "assay study"})
        paths["review_context"] = self.work / "context.json"
        paths["review_context"].write_text(json.dumps(context))
        base = dict(json.loads(paths["measurements"].read_bytes()), cohorts=[], stage_cohorts=[])
        base[container].append(dict(row, source="instrument", selection="recorded"))
        paths["measurements"] = self.work / "measurements.json"
        paths["measurements"].write_text(json.dumps(base))
        return worker("glycosidase-activity", paths, self.work)

    def test_four_operands_pair_and_convert_equivalent_rates(self):
        rows = measurements(("WT", "A", "B", "AB"))
        baseline = self.epistasis(rows)
        rows[-1].update(unit="min-1", value=270)
        converted = self.epistasis(list(reversed(rows)))
        for doc in (baseline, converted):
            counts = doc["target_endpoint_evaluation"]
            self.assertEqual((counts["n_target_paired_variants"], counts["n_target_log2_effect_variants"],
                              counts["n_target_complete_quads"]), (3, 3, 1))
            quad, = doc["epistasis_quads"]
            self.assertEqual(quad["summary"]["adjudication"], "EXPERIMENTALLY_SUPPORTED_POSITIVE_EPISTASIS")
            self.assertEqual(quad["experimental_epistasis"][0]["epsilon"], 1.5)
            formal = enzyme_report_projection._summarize_epistasis_artifact("input", "sha", doc)
            self.assertEqual(formal["target_counts"], {"absolute": 3, "paired": 3, "log2_effect": 3, "complete_quads": 1})

    def test_wrong_dimension_missing_and_invalid_measurements_do_not_support_quads(self):
        for unit in ("mM", None):
            rows = measurements(("WT", "A", "B", "AB"), unit=unit)
            if unit is None:
                for row in rows:
                    del row["unit"]
            doc = self.epistasis(rows)
            self.assertEqual(doc["target_endpoint_evaluation"]["status"], "UNASSESSED")
            self.assertEqual(doc["n_target_observed_variants"], 0)
            self.assertEqual(len(doc["observation_issues"]), 4)
            self.assertIsNone(doc["epistasis_quads"][0]["summary"]["experimental_beats_best_single"])
        kin = measurements(("WT", "A", "B", "AB"), endpoint="Km", unit="mM")
        kin[1:3] = [dict(kin[1], value={"status": "below_loq"}), dict(kin[2], value={"status": "fit_failed"})]
        kin[-1]["value"] = 0
        doc = self.epistasis(kin)
        self.assertEqual(doc["target_endpoint_evaluation"]["status"], "UNASSESSED")
        self.assertEqual({r["status"] for r in doc["observation_issues"]}, {"below_loq", "invalid"})
        self.assertIsNone(doc["epistasis_quads"][0]["experimental_epistasis"][0]["epsilon"])

    def test_absolute_paired_and_zero_have_distinct_denominators(self):
        rows = measurements(("A", "WT"))
        cases = [
            (rows[:1], "UNASSESSED", 0, 0),
            ([rows[0], dict(rows[1], condition_key="other")], "UNASSESSED", 0, 0),
            (rows, "ASSESSED", 1, 1),
            ([dict(rows[0], value=0), rows[1]], "ASSESSED", 1, 0),
        ]
        for partial, status, paired, effects in cases:
            doc = self.epistasis(partial)
            counts = doc["target_endpoint_evaluation"]
            self.assertEqual(doc["n_target_observed_variants"], 1)
            self.assertEqual((counts["status"], counts["n_target_paired_variants"], counts["n_target_log2_effect_variants"],
                              counts["n_target_complete_quads"]), (status, paired, effects, 0))
            self.assertEqual(doc["epistasis_quads"][0]["summary"]["experimental_target_stage_status"], "UNASSESSED")

    def test_activity_nested_stage_and_container_use_same_model_scope(self):
        assay = json.loads(_nth1_archived_files(self.work)["assay"].read_bytes())
        conditions = {k: assay[k] for k in ("substrate_id", "temperature_c", "ph", "duration_minutes")}
        conditions["timepoint_minutes"] = conditions["duration_minutes"]
        target = {"endpoint": "kcat", "unit": "s^-1", "measurement_stage": CONTINUOUS, "conditions": conditions}
        row = dict(target, wt=1, variants={"F388M": 2})
        nested = dict(row)
        del nested["measurement_stage"]
        nested["conditions"] = dict(conditions, measurement_stage=CONTINUOUS)
        direct = self.activity(target, row)
        other = self.activity(target, nested, container="stage_cohorts")
        for doc, container in ((direct, "cohorts"), (other, "stage_cohorts")):
            cohort, = doc[container]
            self.assertEqual(cohort["stage_classification"]["measurement_stage"], CONTINUOUS)
            self.assertTrue(cohort["stage_classification"]["stage_verified"])
            self.assertTrue(cohort["by_method"]["not_modeled_by_predictors"])
            self.assertEqual(doc["target_endpoint_evaluation"]["status"], "ASSESSED")
        initial = dict(target, measurement_stage=INITIAL)
        cohort = self.activity(initial, dict(row, measurement_stage=INITIAL))["cohorts"][0]
        self.assertIn("catapro-activity@2", cohort["by_method"])

    def test_shared_conditions_validate_preheat_duration_and_concentration(self):
        conditions = {"preheat_temperature_c": 60, "preheat_ph": 7, "preheat_duration_minutes": 30,
                      "assay_temperature_c": 30, "assay_ph": 7, "assay_substrate_id": "CHEBI:16551",
                      "substrate_concentration": "1 mM"}
        for duration, measured_concentration, status in ((30, "1000 uM", "ASSESSED"),
                                                       (-5, "1000 uM", "UNASSESSED"),
                                                       (30, "-1 mM", "UNASSESSED")):
            scope = dict(conditions, preheat_duration_minutes=duration)
            target = {"endpoint": "residual_activity_pct", "unit": "%", "measurement_stage": RESIDUAL,
                      "conditions": scope, "residual_reference": "unheated control"}
            row = dict(target, wt=100, variants={"F388M": 80}, conditions=dict(scope, substrate_concentration=measured_concentration))
            doc = self.activity(target, row)
            self.assertEqual(doc["target_endpoint_evaluation"]["status"], status)


class EnzymeSettlementObservationContract(unittest.TestCase):
    def test_activity_measurement_populations_survive_settlement_export(self):
        from tests.test_audit_3d54228_batch2 import AuditBatch2EnzymeReviewV7

        work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        conditions = {"substrate_id": "CHEBI:16551", "temperature_c": 60, "ph": 7, "timepoint_minutes": 30}
        target = {"endpoint": "kcat", "unit": "s^-1", "measurement_stage": CONTINUOUS, "conditions": conditions}
        measured = dict(target, variants={"F388M": 2}, wt=1, source="instrument", selection="recorded")
        nested = dict(measured, conditions=dict(conditions, measurement_stage=CONTINUOUS))
        del nested["measurement_stage"]
        bad = dict(nested, conditions=dict(nested["conditions"], timepoint_minutes=-5))
        cases = [("direct", [measured], []), ("nested", [], [nested]), ("invalid", [bad], [])]
        result = AuditBatch2EnzymeReviewV7()._run_cases(work, target, cases, capability="glycosidase-activity-review@8")
        for label, (raw, formal) in result.items():
            assessed = label != "invalid"
            self.assertEqual(formal["target_endpoint_status"], "ASSESSED" if assessed else "UNASSESSED")
            self.assertEqual(formal["target_counts"]["paired"], int(assessed))
            self.assertEqual(formal["target_endpoint_status"], raw["target_endpoint_evaluation"]["status"])

    def test_epistasis_single_observation_does_not_become_experimental_support_on_export(self):
        from contextlib import closing
        from gx_core.artifacts import ArtifactService
        from gx_core.p0 import v6_goal, v6_jobs
        from gx_core.persistence import store
        from tests.test_endpoints_enzyme_and_sources import export
        from tests.test_enzyme_pipeline_v3 import _admit_study, _run_review_node, lead, native_state
        from tests.test_audit_3d54228_batch2 import close_decision

        work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        observations = measurements(("WT", "A", "B", "AB"))
        files = _write_epistasis_inputs(work / "inputs", {"records": observations})
        roles = list(files)
        for label, records in (("single", observations[1:2]), ("wrong", [dict(r, unit="mM") for r in observations])):
            path = work / f"{label}.json"
            doc = dict(json.loads(files["measurements"].read_bytes()), records=records)
            path.write_text(json.dumps(doc))
            files[label] = path
        state, run = _admit_study(work, run_key="signed-observations", goal="Review the supplied enzyme measurements.",
                                  frozen_method="enzyme-epistasis-review@5", input_files=[{"role": k, "path": str(p)} for k, p in files.items()],
                                  extra_spec={"capability_collections": ["enzyme_activity"]})
        with native_state(state), closing(store.open_store(state / "gx.db")) as db:
            pins = json.loads(db.execute("SELECT inputs_json FROM runs WHERE run_id=?", (run,)).fetchone()[0])
            refs = {p["role"]: p["artifact_ref"] for p in pins["files"]}
            results = {}
            for label in ("measurements", "single", "wrong"):
                inputs = [refs[label if k == "measurements" else k] for k in roles]
                job = _run_review_node(db, run, state, capability="enzyme-epistasis-review@5", inputs=inputs,
                                       branch_name=label, node_name="review_" + label)
                self.assertEqual(job["status"], "SUCCEEDED", job)
                results[label] = job["result_ref"]
            v6_goal.ensure_task(db, run)
            call = lead(db, run, state)
            decision = close_decision(list(results.values()))
            decision["metric_refs"] = []
            for ref in results.values():
                page = call("gx_read_artifact", {"ref": ref, "endpoint_offset": 0})
                decision["metric_refs"].append(ref + "#" + page["endpoint_rows"][0]["key"])
            call("gx_decide_revision", {"decision": decision})
            v6_jobs.advance(db, run)
            exported, _ = export(db, run, work)
            summaries = {r["artifact_ref"]: r for r in exported["enzyme_formal_summary"]["epistasis_reviews"]}
            for label, ref in results.items():
                raw = ArtifactService(db).read_json(ref)
                counts = summaries[ref]["target_counts"]
                self.assertEqual(counts["paired"], raw["target_endpoint_evaluation"]["n_target_paired_variants"])
                expected = {"measurements": (3, 3, 1), "single": (1, 0, 0), "wrong": (0, 0, 0)}[label]
                self.assertEqual((counts["absolute"], counts["paired"], counts["complete_quads"]), expected)
                self.assertEqual(summaries[ref]["target_endpoint_status"], "ASSESSED" if label == "measurements" else "UNASSESSED")
                self.assertFalse(summaries[ref]["has_unverified_legacy_units"])
