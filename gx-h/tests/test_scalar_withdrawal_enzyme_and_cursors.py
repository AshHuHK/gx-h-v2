"""Provable single-scalar withdrawal, unified enzyme holdout/metric projections, and historical cursors."""
import json
import os
import tempfile
import unittest
from contextlib import ExitStack, closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from gx_core.artifacts import ArtifactService
from gx_core.p0 import (
    conversation_science,
    enzyme_report_projection,
    manifest,
    operator,
    research_closeout,
    research_report,
    v6_decisions,
    v6_goal,
    v6_jobs,
    v62_sources,
)
from gx_core.persistence import store
from tests import test_conjunctive_claim_support as compare
from tests import test_endpoint_lineage_branches as multi_ep
from tests import test_review_claim_dependencies as activity
from tests import test_v62_outputs as series
from tests import test_v6_named_ports as named_ports
from tests import test_v6_operator_recovery as op_mod
from tests.test_enzyme_pipeline_v3 import lead, native_state
from tests.test_v6_decisions import bind_native_fixture, branch, draft


class ScalarWithdrawalEnzymeAndCursors(unittest.TestCase):
    def test_single_scalar_two_hop_without_input_endpoints_propagates_withdrawal_and_keeps_sibling(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            d = Path(tmpdir)
            with ExitStack() as resources:
                resources.enter_context(native_state(d))
                db = resources.enter_context(closing(store.open_store(d / "gx.db")))
                pkg = compare.comparison_package(d)
                mpath = pkg / "series.json"
                spec = json.loads(mpath.read_bytes())
                output, = spec["manifest"]["outputs"]
                output["metric_specs"] = {
                    "difference": {
                        "reader": "json/1",
                        "op": "decimal/1",
                        "pointer": "/difference",
                        "unit": "1",
                        "places": 0,
                    }
                }
                mpath.write_text(json.dumps(spec))
                # No input_endpoints declared — single provable formal scalar endpoint ("difference").
                contract = {
                    "version": "scalar-sub/1",
                    "claim_dependencies": {
                        "mean.json": {
                            "difference_claim": {"required_roles": ["readings", "reference"], "metrics": ["difference"]},
                        }
                    },
                }
                (pkg / "plugin.py").write_text(
                    f"def contract(capability):\n    return {contract!r}\n"
                    'def register(ctx):\n    ctx.capabilities.add_manifest("series.json")\n'
                    '    ctx.goal_methods.register("instrument-series@1", science_contract=contract)\n'
                )
                (pkg / "measure.py").write_text(
                    "import json, sys\nfrom pathlib import Path\na, b, out = map(Path, sys.argv[1:])\n"
                    "va = json.loads(a.read_bytes())\n"
                    "x = va.get('difference', va.get('value'))\n"
                    "y = json.loads(b.read_bytes())['value']\n"
                    "(out / 'mean.json').write_text(json.dumps({'difference': x - y}))\n"
                )
                resources.enter_context(patch.object(series, "FIXTURE", pkg))
                (d / "release").mkdir()
                (d / "release/contracts").symlink_to(Path(series.__file__).resolve().parents[1] / "contracts")
                extra = []
                for nm, val in (("ref_b", 7), ("sub_d", 2), ("alt_a", 10), ("alt_b", 1)):
                    fp = d / f"{nm}.json"
                    fp.write_text(json.dumps({"value": val}))
                    extra.append({"role": nm, "path": str(fp)})
                run, first = series.start_series_goal(
                    SimpleNamespace(enterContext=resources.enter_context),
                    db,
                    d,
                    readings={"value": 4},
                    extra_files=extra,
                )
                files = json.loads(db.execute("SELECT inputs_json FROM runs WHERE run_id=?", (run,)).fetchone()[0])["files"]
                refs = {f["role"]: f["artifact_ref"] for f in files}
                assets = ArtifactService(db)
                raw = assets.read_bytes(refs["ref_b"])
                sid = v62_sources.persist_index(
                    db, run, refs["ref_b"], assets.describe(refs["ref_b"])["sha256"],
                    "ref_b.json", "json", len(raw), {}, v62_sources.document_index(raw, "json"),
                )
                # Dependent 2-hop chain: 4 - 7 = -3 -> -3 - 2 = -5
                n1 = dict(op="add_node", node="local:h1", branch="local:b", capability=series.METHOD,
                          inputs=[first, refs["ref_b"]], parameters={}, depends_on=[], question="hop1")
                n2 = dict(op="add_node", node="local:h2", branch="local:b", capability=series.METHOD,
                          inputs=["local:h1", refs["sub_d"]], input_ports=[{"index": 0, "output": "mean.json"}],
                          parameters={}, depends_on=["local:h1"], question="hop2")
                # Independent 2-hop sibling: 10 - 1 = 9 -> 9 - 2 = 7
                s1 = dict(op="add_node", node="local:s1", branch="local:b", capability=series.METHOD,
                          inputs=[refs["alt_a"], refs["alt_b"]], parameters={}, depends_on=[], question="sib1")
                s2 = dict(op="add_node", node="local:s2", branch="local:b", capability=series.METHOD,
                          inputs=["local:s1", refs["sub_d"]], input_ports=[{"index": 0, "output": "mean.json"}],
                          parameters={}, depends_on=["local:s1"], question="sib2")
                aliases = v6_decisions.adopt(
                    db,
                    **bind_native_fixture(db, run, d),
                    decision=draft({**branch("b"), "budget_limits": {"cpu_seconds": 60, "job_submissions": 4}}, n1, n2, s1, s2),
                )["aliases"]
                ns = SimpleNamespace(run=run, assertEqual=self.assertEqual)
                settled = named_ports.NamedOutputs.settle(ns, [aliases[k] for k in ("local:h1", "local:h2", "local:s1", "local:s2")], db)
                pubs = {
                    k: manifest.read_manifest(db, settled[aliases[k]]["job_id"])["completion"]["outputs"][0]
                    for k in ("local:h1", "local:h2", "local:s1", "local:s2")
                }
                v6_goal.ensure_task(db, run)
                call = lead(db, run, d)
                selected = []
                # Cite ONLY final outputs (h2=-5 and s2=7) plus h1=-3 to verify both direct & ancestor propagation.
                cited_keys = ("local:h1", "local:h2", "local:s2")
                for k in cited_keys:
                    pub = pubs[k]
                    for ep in call("gx_read_artifact", {"ref": pub["artifact_ref"], "endpoint_offset": 0})["endpoint_rows"]:
                        selected.append(f"{pub['artifact_ref']}#{ep['key']}")
                call("gx_decide_revision", {"decision": {
                    "rationale": "2-hop scalar with independent sibling.",
                    "evidence_refs": [pubs[k]["artifact_ref"] for k in cited_keys],
                    "metric_refs": selected,
                    "ops": [{"op": "close_run", "reason": "Retain calibrated results.", "claim_refs": [], "unresolved": []}],
                }})
                v6_jobs.advance(db, run)
                before = json.loads(Path(research_report.export(db, run, d / "exp", {})["result"]).read_bytes())
                self.assertEqual(sorted(r["value"] for r in before["formal_readings"]), [-5, -3, 7])

                with store.transaction(db):
                    store.transition(db, machine="source", subject_id=sid, to_state="RETRACTED", actor="auditor")
                after = json.loads(Path(research_report.export(db, run, d / "exp", {})["result"]).read_bytes())
                self.assertEqual([r["value"] for r in after["formal_readings"]], [7])
                withheld = after["final_decision"].get("withheld_readings", ())
                self.assertEqual(len(withheld), 2)
                self.assertEqual({w["reason_code"] for w in withheld}, {"SOURCE_RETRACTED"})
                # Job outputs also unify with EvidenceQuery: h1 and h2 no longer report verified difference.
                by_ref = {o["artifact_ref"]: o for j in after["jobs"] for o in j["outputs"]}
                for k in ("local:h1", "local:h2"):
                    out_doc = by_ref[pubs[k]["artifact_ref"]]
                    self.assertEqual(out_doc["metrics"], [])
                    self.assertEqual(out_doc["withheld_metrics"][0]["reason_code"], "SOURCE_RETRACTED")
                for k in ("local:s1", "local:s2"):
                    out_doc = by_ref[pubs[k]["artifact_ref"]]
                    self.assertEqual(len(out_doc["metrics"]), 1)
                    self.assertNotIn("withheld_metrics", out_doc)

    def test_multi_endpoint_upstream_without_input_endpoints_marks_only_ambiguous_conclusion_unassessed(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            d = Path(tmpdir)
            with ExitStack() as resources:
                resources.enter_context(native_state(d))
                db = resources.enter_context(closing(store.open_store(d / "gx.db")))
                pkg = multi_ep.package_at(d, left_endpoint="left", require_rows=False)
                # Drop input_endpoints from left claim while keeping right independent of upstream readings.
                claims = {
                    "left": {"required_roles": ["readings", "reference"], "metrics": ["left"]},
                    "right": {"required_roles": ["sibling"], "metrics": ["right"]},
                }
                contract = {"version": "two-subtractions-ambig/1", "claim_dependencies": {"mean.json": claims}}
                (pkg / "plugin.py").write_text(
                    f"def contract(capability):\n    return {contract!r}\n"
                    'def validate(ctx, capability, refs, parameters, *, producers):\n'
                    '    if len(refs) not in (2,3): raise ValueError("Expected 2 or 3 refs")\n'
                    'def bind(ctx, capability, refs, parameters):\n'
                    '    return dict(readings=refs[0], reference=refs[1], sibling=refs[-1]), parameters\n'
                    'def register(ctx):\n    ctx.capabilities.add_manifest("series.json")\n'
                    '    ctx.goal_methods.register("instrument-series@1", validate=validate, bind=bind, science_contract=contract)\n'
                )
                resources.enter_context(patch.object(series, "FIXTURE", pkg))
                (d / "release").mkdir()
                (d / "release/contracts").symlink_to(Path(series.__file__).resolve().parents[1] / "contracts")
                extra = []
                for nm, val in (("ref_b", 7), ("ref_c", 1), ("subtract_d", 2)):
                    fp = d / f"{nm}.json"
                    fp.write_text(json.dumps({"value": val}))
                    extra.append({"role": nm, "path": str(fp)})
                run, first = series.start_series_goal(
                    SimpleNamespace(enterContext=resources.enter_context),
                    db,
                    d,
                    readings={"left": 4, "right": 4},
                    extra_files=extra,
                )
                files = json.loads(db.execute("SELECT inputs_json FROM runs WHERE run_id=?", (run,)).fetchone()[0])["files"]
                refs = {f["role"]: f["artifact_ref"] for f in files}
                n0 = dict(op="add_node", node="local:s0", branch="local:b", capability=series.METHOD,
                          inputs=[first, refs["ref_b"], refs["ref_c"]], parameters={}, depends_on=[], question="step0")
                n1 = dict(op="add_node", node="local:s1", branch="local:b", capability=series.METHOD,
                          inputs=["local:s0", refs["subtract_d"], refs["ref_c"]],
                          input_ports=[{"index": 0, "output": "mean.json"}],
                          parameters={}, depends_on=["local:s0"], question="step1")
                aliases = v6_decisions.adopt(
                    db,
                    **bind_native_fixture(db, run, d),
                    decision=draft({**branch("b"), "budget_limits": {"cpu_seconds": 60, "job_submissions": 2}}, n0, n1),
                )["aliases"]
                ns = SimpleNamespace(run=run, assertEqual=self.assertEqual)
                settled = named_ports.NamedOutputs.settle(ns, [aliases["local:s0"], aliases["local:s1"]], db)
                pub1, = manifest.read_manifest(db, settled[aliases["local:s1"]]["job_id"])["completion"]["outputs"]
                v6_goal.ensure_task(db, run)
                call = lead(db, run, d)
                selected = [
                    f"{pub1['artifact_ref']}#{ep['key']}"
                    for ep in call("gx_read_artifact", {"ref": pub1["artifact_ref"], "endpoint_offset": 0})["endpoint_rows"]
                ]
                call("gx_decide_revision", {"decision": {
                    "rationale": "Downstream consumes multi-endpoint file without input_endpoints.",
                    "evidence_refs": [pub1["artifact_ref"]],
                    "metric_refs": selected,
                    "ops": [{"op": "close_run", "reason": "Close normally.", "claim_refs": [], "unresolved": []}],
                }})
                v6_jobs.advance(db, run)
                doc = json.loads(Path(research_report.export(db, run, d / "exp", {})["result"]).read_bytes())
                # Independent right claim remains ELIGIBLE; ambiguous left claim is UNASSESSED / UPSTREAM_ENDPOINT_AMBIGUOUS.
                self.assertEqual([r["metric_id"] for r in doc["formal_readings"]], ["right"])
                withheld, = doc["final_decision"]["withheld_readings"]
                self.assertEqual((withheld["metric_id"], withheld["status"], withheld["reason_code"]),
                                 ("left", "UNASSESSED", "UPSTREAM_ENDPOINT_AMBIGUOUS"))
                self.assertEqual(doc["goal_status"], "CLOSED")

    def test_catapro_withdrawal_downgrades_prospective_holdout_consistently_while_preserving_observations(self):
        after_holdouts = {}
        for label, overlap_status in (("disjoint", "verified_disjoint"), ("overlap", "confirmed_overlap")):
            case = activity.ReviewClaimDependencies()
            try:
                ctx = activity._nth1_context_doc()
                ctx["evaluation_purpose"] = "prospective_holdout"
                ctx["prospective_holdout"] = {
                    "require_target_endpoint_match": True,
                    "provenance": "prospective_test",
                    "variant_evidence": {
                        "K461E": {"holdout_verified": True, "evidence_source": "blinded_log_1"},
                        "F388M": {"holdout_verified": True, "evidence_source": "blinded_log_2"},
                    },
                }
                orig_files = activity._nth1_archived_files

                def patched_files(directory, status=overlap_status):
                    files = orig_files(directory)
                    cat = json.loads(files["activity_a"].read_bytes())
                    cat.setdefault("metadata", {})["training_overlap_evidence"] = {
                        "status": status,
                        "evidence_sources": ["split_audit_1"],
                    }
                    p = directory / f"catapro_{status}.json"
                    p.write_text(json.dumps(cat))
                    files["activity_a"] = p
                    return files

                with patch.object(activity, "_nth1_context_doc", return_value=ctx), patch.object(
                    activity, "_nth1_archived_files", side_effect=patched_files
                ):
                    case.study(target_temperatures=(60,), measured_temperature=60)
                cat_ref = case.refs["activity_a"]
                assets = ArtifactService(case.db)
                blob = assets.read_bytes(cat_ref)
                cat_sid = v62_sources.persist_index(
                    case.db, case.run, cat_ref, assets.describe(cat_ref)["sha256"],
                    "catapro.json", "json", len(blob), {}, v62_sources.document_index(blob, "json"),
                )
                before, _ = case.close()
                before_phe = before["enzyme_formal_summary"]["reviews"][0]["prospective_holdout_evaluation"]
                expected_before = "VERIFIED_HOLDOUT" if label == "disjoint" else "OVERLAP_CONTAMINATED"
                self.assertEqual(before_phe["status"], expected_before)

                with store.transaction(case.db):
                    store.transition(case.db, machine="source", subject_id=cat_sid, to_state="RETRACTED", actor="auditor")
                after, md_path = case.export()
                brief_cards = enzyme_report_projection.endpoint_brief(
                    case.db, case.run, v62_sources.head_seq(case.db), case.visible
                )
                rev = after["enzyme_formal_summary"]["reviews"][0]
                after_phe = rev["prospective_holdout_evaluation"]
                self.assertEqual(after_phe["status"], "UNASSESSED")
                self.assertEqual(after_phe["reason_code"], "SOURCE_RETRACTED")
                self.assertIsNone(after_phe["n_verifiable_holdout_variants"])
                self.assertEqual(after_phe["verifiable_holdout_ids"], [])
                self.assertEqual(after_phe["affected_methods"], ["catapro-activity@2"])
                # Lead brief matches report projection identically.
                self.assertEqual(brief_cards[0]["prospective_holdout_evaluation"], after_phe)
                # Experimental observations remain completely intact.
                before_rev = before["enzyme_formal_summary"]["reviews"][0]
                self.assertEqual(rev["n_target_observed_variants"], 2)
                self.assertEqual(rev["target_endpoint_status"], "ASSESSED")
                self.assertEqual(rev["n_observed_variants"], before_rev["n_observed_variants"])
                self.assertEqual(rev["evidence_summary"], before_rev["evidence_summary"])
                self.assertTrue(rev["evidence_summary"])
                self.assertIn("prospective_holdout_evaluation · UNASSESSED (SOURCE_RETRACTED)", md_path.read_text())
                after_holdouts[label] = {
                    k: after_phe[k]
                    for k in ("status", "reason_code", "n_verifiable_holdout_variants", "verifiable_holdout_ids", "affected_methods")
                }
            finally:
                case.doCleanups()
        self.assertEqual(after_holdouts["disjoint"], after_holdouts["overlap"])

    def test_withdrawing_sole_20c_measurement_clears_job_metrics_evidence_summary_and_markdown_residues(self):
        case = activity.ReviewClaimDependencies()
        try:
            case.study(target_temperatures=(20, 60), measured_temperature=20)
            before, before_md = case.close()
            self.assertIn("4.2", before_md.read_text())
            case.withdraw()
            after, after_md = case.export()
            md_text = after_md.read_text()
            for job in after["jobs"]:
                for out in job["outputs"]:
                    metric_ids = {m["metric_id"] for m in out.get("metrics", ())}
                    self.assertNotIn("n_observed_variants", metric_ids)
                    self.assertNotIn("n_target_observed_variants", metric_ids)
                    self.assertIn("n_variants", metric_ids)
                    self.assertEqual(out.get("evidence_summary", []), [])
                    withheld_ids = {m["metric_id"] for m in out.get("withheld_metrics", ())}
                    self.assertIn("n_target_observed_variants", withheld_ids)
            for rev in after["enzyme_formal_summary"]["reviews"]:
                self.assertEqual(rev.get("unmatched_cohorts", []), [])
                self.assertEqual(rev.get("evidence_summary", []), [])
            self.assertNotIn("Published evidence statistics", md_text)
            self.assertNotIn("已发布的证据统计", md_text)
            self.assertNotIn("4.2", md_text)
        finally:
            case.doCleanups()

    def test_historical_cursors_preserve_v1_goal_branch_status_and_pre_signoff_state(self):
        # Part 1: v1 cursor after goal revision to v2 and branch stop.
        study = op_mod.OperatorRecovery()
        try:
            study.setUp()
            with closing(store.open_store(study.db_path)) as db:
                receipt = v6_decisions.adopt(db, **study.claim(db), decision=op_mod.decision(op_mod.branch("local:counts")))
                branch_id = receipt["resolved_ops"][0]["spec"]["branch"]
                ev_v1 = db.execute("SELECT MAX(event_id) FROM events WHERE run_id=?", (study.run_id,)).fetchone()[0]
                before = conversation_science.project(db, study.run_id, before_event=ev_v1)
                self.assertEqual(before["goal_version"], 1)
                self.assertEqual([b["status"] for b in before["branches"]], ["OPEN"])
            preview = study.action("revise", {"kind": "change", "items": [
                {"item_type": "objective", "item_id": "objective", "expected_version": 1, "value": "Revised v2 goal"}
            ]})["result"]
            confirm = {"kind": "confirm", "change_id": preview["change_id"], "preview_sha256": preview["preview_sha256"]}
            if preview.get("required_confirmation"):
                confirm["acknowledge_consequences"] = preview["required_confirmation"]["acknowledge_consequences"]
            self.assertEqual(study.action("confirm", confirm)["result"]["status"], "committed")
            with closing(store.open_store(study.db_path)) as db:
                # Historical query without decision_ref or goal_version still resolves v1 + OPEN branch!
                after_hist = conversation_science.project(db, study.run_id, before_event=ev_v1)
                self.assertEqual(after_hist["goal_version"], 1)
                self.assertEqual(after_hist["goal"], before["goal"])
                self.assertEqual(len(after_hist["lead_decisions"]), 1)
                self.assertEqual(after_hist["lead_decisions"][0]["decision_ref"], receipt["decision_ref"])
                self.assertEqual([b["status"] for b in after_hist["branches"]], ["OPEN"])
                self.assertEqual(after_hist["branches"][0]["branch_id"], branch_id)
                # Head query reflects v2.
                head = conversation_science.project(db, study.run_id)
                self.assertEqual((head["goal_version"], head["goal"]), (2, "Revised v2 goal"))
        finally:
            study.doCleanups()

        # Part 2: PI signoff cursor boundary (AWAITING_PI at close_ev even after SIGNED later).
        from acceptance.harness_refactor.closing.test_closeout import Study, close_decision

        with tempfile.TemporaryDirectory() as tmpdir:
            work = Path(tmpdir)
            terms = {"signoff": "PI must endorse", "signer": os.environ.get("GX_SUBJECT") or "gx-p0-operator"}
            with Study(work, spec_updates={"closing_terms": terms}) as s:
                receipt = s.call(s.lead, "gx_decide_revision", {"decision": close_decision()}, "close")
                s.advance()
                close_ev = research_report.completed_close(s.conn, s.run_id)["closed_event"]
                exp_before = research_report.export(s.conn, s.run_id, work / "exp_before", {}, as_of_seq=close_ev)
                self.assertEqual(json.loads(Path(exp_before["result"]).read_text())["pi_signoff"]["status"], "AWAITING_PI")
                self.assertEqual(research_closeout.signoff_status(s.conn, s.run_id, as_of_seq=close_ev)["status"], "AWAITING_PI")

                signer = operator.local_context(s.conn)
                signed = operator.submit(signer, s.run_id, {"kind": "sign_off", "decision_ref": receipt["decision_ref"]})["result"]
                self.assertEqual(signed["status"], "SIGNED")
                sign_ev = v62_sources.head_seq(s.conn)

                # Historical export at close_ev remains AWAITING_PI (zero post-hoc signer leak).
                exp_hist = research_report.export(s.conn, s.run_id, work / "exp_hist", {}, as_of_seq=close_ev)
                self.assertEqual(json.loads(Path(exp_hist["result"]).read_text())["pi_signoff"]["status"], "AWAITING_PI")
                # Export at sign_ev and default latest export show SIGNED.
                exp_signed = research_report.export(s.conn, s.run_id, work / "exp_signed", {}, as_of_seq=sign_ev)
                self.assertEqual(json.loads(Path(exp_signed["result"]).read_text())["pi_signoff"]["status"], "SIGNED")
                exp_default = research_report.export(s.conn, s.run_id, work / "exp_default", {})
                self.assertEqual(json.loads(Path(exp_default["result"]).read_text())["pi_signoff"]["status"], "SIGNED")


if __name__ == "__main__":
    unittest.main()
