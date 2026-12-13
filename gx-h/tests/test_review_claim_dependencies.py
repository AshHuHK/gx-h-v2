"""Settlement, custody and export of experimental and prediction claims from one CPU job."""
from contextlib import closing, nullcontext
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from adapters.scientific import method_contracts
from gx_core.artifacts import ArtifactService
from gx_core.p0 import enzyme_report_projection, manifest, research_report, v6_goal, v6_jobs, v62_sources, v623_endpoints
from gx_core.persistence import store
from tests.test_enzyme_pipeline_v3 import _admit_study, _nth1_archived_files, _nth1_context_doc, _run_review_node, lead, native_state


class ReviewClaimDependencies(unittest.TestCase):
    order = ("activity_a", "activity_b", "temperature_model", "stability", "measurements", "review_context", "assay")

    def study(self, *, historical=False, target_temperatures=(60,), measured_temperature=60, withdraw_before_job=False, with_stage=True, target_declared=True):
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        inputs = _nth1_archived_files(self.directory)
        measured = json.loads(inputs["measurements"].read_bytes())
        context = _nth1_context_doc()
        endpoint = context["target_endpoint"]
        stage = {k: endpoint[k] for k in ("measurement_stage", "endpoint", "unit")}
        measured["stage_cohorts"] = [{**stage, "conditions": dict(endpoint["conditions"], temperature_c=measured_temperature),
            "source": "synthetic:paired-control", "selection": "control", "wt": 2.5,
            "variants": {"K461E": 4.2, "F388M": 0.0}}]
        if not with_stage:
            measured["stage_cohorts"] = []
        inputs["measurements"] = self.directory / "synthetic.json"
        inputs["measurements"].write_text(json.dumps(measured))
        for temp in target_temperatures:
            context["target_endpoint"]["conditions"]["temperature_c"] = temp
            path = self.directory / f"context-{temp}.json"
            path.write_text(json.dumps(context if target_declared else {k:v for k,v in context.items() if k != "target_endpoint"}))
            inputs[f"context_{temp}"] = path
        self.state, self.run = _admit_study(self.directory, run_key="paired-source",
            frozen_method="glycosidase-activity-review@4",
            goal="Compare the available measured evidence and predictions.",
            input_files=[{"role": role, "path": str(path)} for role, path in inputs.items()],
            extra_spec={"capability_collections": ["enzyme_activity"]})
        self.enterContext(native_state(self.state))
        self.db = self.enterContext(closing(store.open_store(self.state / "gx.db")))
        inputs = json.loads(self.db.execute("SELECT inputs_json FROM runs WHERE run_id=?", (self.run,)).fetchone()[0])
        self.refs = {f["role"]: f["artifact_ref"] for f in inputs["files"]}
        assets = ArtifactService(self.db)
        ref = self.refs["measurements"]
        measured_bytes = assets.read_bytes(ref)
        self.sid = v62_sources.persist_index(self.db, self.run, ref, assets.describe(ref)["sha256"],
            "synthetic.json", "json", len(measured_bytes), {}, v62_sources.document_index(measured_bytes, "json"))
        if withdraw_before_job:
            self.withdraw()
        self.nodes = []
        for temp in target_temperatures:
            self.refs["review_context"] = self.refs[f"context_{temp}"]
            with patch.object(method_contracts, "bound_compatible_contract", return_value={}) if historical else nullcontext():
                node = _run_review_node(self.db, self.run, self.state, capability="glycosidase-activity-review@4",
                    inputs=[self.refs[r] for r in self.order], branch_name=f"review{temp}", node_name=f"paired{temp}")
            self.assertEqual(node["status"], "SUCCEEDED")
            if historical:
                self.assertNotIn("science_contract", manifest.read_manifest(self.db, node["job_id"])["admission"])
            self.nodes.append(node)
        self.visible = [*self.refs.values(), *(n["result_ref"] for n in self.nodes)]

    def cards(self, cursor):
        return enzyme_report_projection.endpoint_brief(self.db, self.run, cursor, self.visible)

    def withdraw(self):
        with store.transaction(self.db):
            store.transition(self.db, machine="source", subject_id=self.sid, to_state="RETRACTED", actor="instrument")

    def close(self, *, legacy_delivery=False):
        v6_goal.ensure_task(self.db, self.run)
        call = lead(self.db, self.run, self.state)
        refs = []
        self.delivered_pages = {}
        old_reader = patch("adapters.scientific.method_contracts.metric_scope_sources", return_value={})
        with old_reader if legacy_delivery else nullcontext():
            for node in self.nodes:
                ref = node["result_ref"]
                offset = 0
                while offset is not None:
                    read = call("gx_read_artifact", {"ref": ref, "endpoint_offset": offset})
                    self.delivered_pages.setdefault(ref, []).extend(read["endpoint_rows"])
                    refs += [f"{ref}#{r['key']}" for r in read["endpoint_rows"]]
                    offset = read["next_endpoint_offset"]
        call("gx_decide_revision", {"decision": {"rationale": "Review finished.", "metric_refs": refs,
            "evidence_refs": [n["result_ref"] for n in self.nodes],
            "ops": [{"op": "close_run", "reason": "The 60°C assay confirms the result.",
                     "claim_refs": [], "unresolved": []}]}})
        v6_jobs.advance(self.db, self.run)
        self.assertEqual(self.db.execute("SELECT status FROM v6_goals WHERE run_id=?", (self.run,)).fetchone()[0], "CLOSED")
        return self.export()

    def export(self):
        paths = research_report.export(self.db, self.run, self.directory / "export", {"command": "gx-p0 research"})
        return json.loads(Path(paths["result"]).read_bytes()), Path(paths["report"])

    def test_withdraw_only_the_experimental_claim_replay_and_export(self):
        self.study()
        review, = self.nodes
        receipt = manifest.read_manifest(self.db, review["job_id"])
        claims = receipt["completion"]["outputs"][0]["claim_dependencies"]
        self.assertEqual({i["role"] for i in claims["target_endpoint"]["inputs"]},
                         {"stability", "measurements", "review_context", "assay"})
        self.assertIn("model_ranking", receipt["admission"]["science_contract"]["claim_dependencies"]["report.json"])
        before = v62_sources.head_seq(self.db)
        old, = self.cards(before)
        self.assertEqual((old["target_endpoint_status"], old["n_target_observed_variants"], old["n_variants"]),
                         ("ASSESSED", 2, 6))
        self.withdraw()
        v6_jobs.advance(self.db, self.run)
        current, = self.cards(v62_sources.head_seq(self.db))
        self.assertEqual(current["claim_support"]["target_endpoint"]["status"], "INELIGIBLE")
        self.assertEqual(current["claim_support"]["model_ranking"]["status"], "ELIGIBLE")
        self.assertEqual(self.cards(before), [old])
        doc, md = self.close()
        r, = doc["enzyme_formal_summary"]["reviews"]
        self.assertEqual((r["target_endpoint_status"], r["target_endpoint_reason_code"], r["n_target_observed_variants"]),
                         ("UNASSESSED", "SOURCE_RETRACTED", None))
        self.assertEqual(r["claim_support"], current["claim_support"])
        self.assertIn("SOURCE_RETRACTED", md.read_text())
        self.assertNotIn("2/6 (ASSESSED", md.read_text())
        formal = {m["metric_id"] for m in doc["formal_readings"]}
        self.assertIn("n_variants", formal, doc["final_decision"]["used_endpoints"])
        self.assertNotIn("n_target_observed_variants", formal)
        self.assertFalse(any(r["metric_id"] == "n_target_observed_variants" for r in doc["report_view"]["metrics"]))
        self.assertFalse(any(line.startswith("| n_target_observed_variants |") for line in md.read_text().splitlines()))
        self.assertEqual(doc["enzyme_formal_summary"], self.export()[0]["enzyme_formal_summary"])

    def test_legacy_sealed_bindings_and_postclose_review(self):
        self.study(historical=True)
        old, old_path = self.close()
        old_bytes = old_path.read_bytes()
        self.assertEqual(old["enzyme_formal_summary"]["reviews"][0]["n_target_observed_variants"], 2)
        self.withdraw()
        current, new_path = self.export()
        self.assertNotEqual(new_path, old_path)
        self.assertEqual(old_path.read_bytes(), old_bytes)
        rev, = current["enzyme_formal_summary"]["reviews"]
        self.assertEqual(rev["target_endpoint_reason_code"], "SOURCE_RETRACTED")
        self.assertEqual(rev["claim_support"]["model_ranking"]["status"], "ELIGIBLE")

    def test_settlement_after_withdrawal_and_repeated_reconciliation(self):
        self.study(withdraw_before_job=True)
        job = self.nodes[0]["job_id"]
        pins = manifest.read_manifest(self.db, job)["completion"]
        for _ in range(2):
            v6_jobs.advance(self.db, self.run)
            self.assertEqual(manifest.read_manifest(self.db, job)["completion"], pins)
        cursor = v62_sources.head_seq(self.db)
        before, = self.cards(cursor)
        self.assertEqual(before["target_endpoint_reason_code"], "SOURCE_RETRACTED")
        self.assertIsNone(before["n_target_observed_variants"])
        result, _ = self.close()
        final, = result["enzyme_formal_summary"]["reviews"]
        self.assertEqual(final["target_endpoint_reason_code"], before["target_endpoint_reason_code"])
        self.assertEqual(final["claim_support"]["model_ranking"]["status"], "ELIGIBLE")
        self.assertEqual(self.cards(cursor), [before])

    def check_empty_proof(self, *, with_stage):
        self.study(measured_temperature=20, target_temperatures=(60,), with_stage=with_stage)
        ref = self.refs["context_60"]
        assets = ArtifactService(self.db)
        data = assets.read_bytes(ref)
        sid = v62_sources.persist_index(self.db, self.run, ref, assets.describe(ref)["sha256"], "context.json", "json",
                                        len(data), {}, v62_sources.document_index(data, "json"))
        with store.transaction(self.db):
            store.transition(self.db, machine="source", subject_id=sid, to_state="RETRACTED", actor="author")
        result, _ = self.close()
        review, = result["enzyme_formal_summary"]["reviews"]
        self.assertEqual(review["n_observed_variants"], 0)
        self.assertEqual(review["target_endpoint_status"], "UNASSESSED")
        if with_stage:
            self.assertIsNone(review["n_target_observed_variants"])
            self.assertEqual(review["claim_support"]["paired_count"]["reason_code"], "SOURCE_RETRACTED")
        else:
            self.assertEqual(review["n_target_observed_variants"], 0)
            self.assertEqual(review["claim_support"]["paired_count"]["reason_code"], "PROVEN_EMPTY_POPULATION")
            self.assertEqual(review["claim_support"]["paired_count"]["empty_counts"], {
                "n_cohorts": 0, "n_stage_cohorts": 0, "n_target_observed_variants": 0})

    def test_real_zero_requires_all_sample_populations_empty(self):
        self.check_empty_proof(with_stage=False)

    def test_unbound_target_and_unpaired_original_assays_do_not_hide_observed_stage_data(self):
        self.check_empty_proof(with_stage=True)

    def test_condition_scope_survives_combined_close(self):
        self.study(target_temperatures=(20, 60), measured_temperature=20)
        doc, md = self.close()
        by_temp = {r["target_endpoint"]["conditions"]["temperature_c"]: r for r in doc["enzyme_formal_summary"]["reviews"]}
        self.assertEqual((by_temp[20]["target_endpoint_status"], by_temp[20]["n_target_observed_variants"]), ("ASSESSED", 2))
        self.assertEqual((by_temp[60]["target_endpoint_status"], by_temp[60]["n_target_observed_variants"]), ("UNASSESSED", 0))
        self.assertEqual(doc["report_view"]["interpretation"]["conclusion"], "The 60°C assay confirms the result.")
        for temp, count in ((20, 2), (60, 0)):
            row = by_temp[temp]
            self.assertEqual(row["conditions"]["temperature_c"], 60)  # original prediction input
            line, = [line for line in md.read_text().splitlines() if line.startswith(f"| {row['parent_id']} |") and row["artifact_ref"] in line]
            self.assertIn(f"temperature_c={temp}", line)
            self.assertIn(f"| {count}/6 | {row['target_endpoint_status']}", line)
            snippet = f"target-endpoint paired observations {count}/6 ({row['target_endpoint_status']} / {row['target_endpoint_reason_code']})"
            segment = doc["enzyme_formal_summary"]["grounded_summary"].split(snippet, 1)[1].split("]", 1)[0]
            self.assertIn(f"temperature_c={temp}", segment)
            self.assertIn(snippet + segment, md.read_text())
            self.check_metric_scope(row["artifact_ref"], temp, count, doc, md)

    def check_metric_scope(self, ref, temp, count, result, md, *, legacy_delivery=False):
        target = "n_target_observed_variants"
        registered, = [m for m in v623_endpoints.registered(self.db, self.run, ref) if m["metric_id"] == target]
        delivered, = [m for m in self.delivered_pages[ref] if m["id"] == target]
        conditions = registered["conditions"]
        self.assertEqual(conditions["temperature_c"], temp)
        self.assertEqual(conditions["measurement_stage"], "continuous_reaction_timepoint_rate")
        self.assertEqual(conditions["timepoint_minutes"], 30)
        self.assertEqual(conditions["endpoint"], "rate_at_timepoint")
        self.assertNotIn("duration_minutes", conditions)
        self.assertEqual(registered["scope"]["temperature_c"], temp)
        if legacy_delivery:
            self.assertNotIn("conditions", delivered)
            self.assertTrue(v623_endpoints.row_matches(v623_endpoints.compact_rows([registered])[0], delivered))
        else:
            self.assertEqual(delivered["conditions"], conditions)
        for rows in [result["formal_readings"], result["report_view"]["metrics"]]:
            item, = [m for m in rows if m["metric_id"] == target and m["source_ref"] == ref]
            for k, v in conditions.items():
                self.assertEqual(item["conditions"][k], v)
            self.assertNotIn("duration_minutes", item["conditions"])
            self.assertEqual((item["value"], item["metric_ref"]), (count, registered["metric_ref"]))
            self.assertEqual(item["cite"], delivered["cite"])
            legacy = [m for m in rows if m["source_ref"] == ref and m["metric_id"] != target]
            self.assertEqual({m["metric_id"] for m in legacy}, {"n_observed_variants", "n_variants"})
            self.assertTrue(all(m["conditions"]["temperature_c"] == 60 for m in legacy))
        line, = [line for line in md.read_text().splitlines() if line.startswith(f"| {target} |") and ref in line]
        self.assertIn(f"| {count} variants |", line)
        for k, v in conditions.items():
            self.assertIn(f"{k}={v}", line)

    def test_historical_scoped_metric_still_matches_its_preexisting_citation(self):
        self.study(historical=True, target_temperatures=(20,), measured_temperature=20)
        ref = self.nodes[0]["result_ref"]
        # This reproduces the identifier signed before reporting target scope separately.
        with patch("adapters.scientific.method_contracts.metric_scope_sources", return_value={}):
            before, = [m for m in v623_endpoints.registered(self.db, self.run, ref)
                       if m["metric_id"] == "n_target_observed_variants"]
        result, md = self.close(legacy_delivery=True)
        after, = [m for m in result["formal_readings"] if m["metric_id"] == before["metric_id"]]
        self.assertEqual(after["metric_ref"], before["metric_ref"])
        self.check_metric_scope(ref, 20, 2, result, md, legacy_delivery=True)

    def test_missing_target_conditions_do_not_borrow_the_original_assay(self):
        self.study(target_declared=False)
        ref = self.nodes[0]["result_ref"]
        result, md = self.close()
        target = "n_target_observed_variants"
        registered, = [m for m in v623_endpoints.registered(self.db, self.run, ref) if m["metric_id"] == target]
        self.assertEqual(registered["conditions"], {})
        delivered, = [m for m in self.delivered_pages[ref] if m["id"] == target]
        self.assertEqual(delivered["conditions"], {})
        for rows in (result["formal_readings"], result["report_view"]["metrics"]):
            row, = [m for m in rows if m["metric_id"] == target and m["source_ref"] == ref]
            self.assertNotIn("temperature_c", row["conditions"])
            self.assertNotIn("duration_minutes", row["conditions"])
        line, = [ln for ln in md.read_text().splitlines() if ln.startswith(f"| {target} |") and ref in ln]
        self.assertNotIn("temperature_c=", line)
