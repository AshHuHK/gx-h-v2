"""Binding, CPU settlement and both exported verdicts for registered scientific requirements."""
import hashlib
import json
from pathlib import Path
import shutil
import tempfile
import unittest
from contextlib import closing, ExitStack
from unittest.mock import patch

from adapters.scientific.method_contracts import simple_monomers
from gx_core.domain import ids
from gx_core.jobs.service import JobService
from gx_core.p0 import manifest, sci_verification, v6_decisions, v6_jobs
from gx_core.persistence import store
from . import test_scoped_closure_claims as scoped
from . import test_v62_outputs as series
from .test_declared_consumer_preflight import TWO_CHAINS
from .test_hotfix_1c1 import _settle_raw_job
from .test_publication_custody import ProductionStudy
from .test_track25_consensus_families import cohort
from .test_v6_decisions import bind_native_fixture, branch, draft
from . import test_v6_named_ports as named_ports


class ContractSettlement(ProductionStudy):
    pin = scoped.ScopedClosureTests.pin
    conditions = scoped.ScopedClosureTests.conditions
    inputs = scoped.ScopedClosureTests.inputs
    report = scoped.ScopedClosureTests.report

    def settle_pair(self, *, contract, chemistry="linear", lengths=(1.50, 1.33), missing=False, typed=False,
                    malformed=False, archived=False, target_only_topology=False):
        pins = self.inputs("target", 2)
        if target_only_topology:
            criteria = self.assets.read_json(pins[1]["artifact_ref"])
            geometry = criteria["dimensions"]["geometry"]
            del geometry["closure_required"], geometry["chemistry"]
            pins = pins[0], self.pin("evaluation_criteria", criteria, "target-defines-topology")
        real_settle = JobService._settle
        for index, (cap, version) in enumerate((("af2-macrocycle-cofold-eval", "4"),
                                                ("macrocycle-boltz2-cofold-eval", "7"))):
            fingerprint = {}
            if contract:
                declaration = {"manifest": {"entry": {"argv_template": ["read", "{in.target_spec}",
                                  "{in.evaluation_criteria}"]}, "method_card": {}}}
                v6_jobs.bind_inputs(self.conn, self.rid, cap + "@" + version, declaration,
                    [p["artifact_ref"] for p in pins], {}, writable=True, science_contract=fingerprint)

            def sealed_settle(service, row, result):
                # The raw-job fixture supplies sealed inputs and simulated worker exits. Insert
                # the production binder's actual contract before passing through JobService.
                job = row["job_id"]
                raw = self.conn.execute("SELECT admission_json FROM p0_execution_manifests WHERE job_id=?", (job,))
                admission = json.loads(raw.fetchone()[0])
                admission["science_contract"] = fingerprint
                self.conn.execute("UPDATE p0_execution_manifests SET admission_json=?, admission_sha256=? WHERE job_id=?",
                                  (json.dumps(admission), ids.sha256_of_obj(admission), job))
                return real_settle(service, row, result)

            sequence = "GA" if typed and index else "AG"
            doc = cohort(sequence, 1, pins[1]["sha256"], "MET")
            cand = doc["candidates"][0]
            coords = self.directory / f"model-{index}.cif"
            coords.write_text(TWO_CHAINS.replace("1.346 3 1", f"{lengths[index]} 3 1"))
            sha = hashlib.sha256(coords.read_bytes()).hexdigest()
            cand.update(sequence=sequence, chemistry=chemistry, structure={"artifact_ref": "model.cif",
                                                                         "sha256": sha, "format": "mmcif"})
            cand["evaluation_lineage"]["target_spec_sha256"] = pins[0]["sha256"]
            if typed and index:
                cand["member"] = {"monomers": simple_monomers(sequence),
                                  "closure": {"kind": "head_tail", "bond_class": "amide"}}
                if malformed:
                    del cand["member"]["monomers"][0]["stereochemistry"]
                    cand["canonical_entity_key"] = "head_tail:AG"
            elif typed:
                cand["canonical_entity_key"] = "head_tail:AG"
            source = self.directory / f"cohort-{index}.json"
            source.write_text(json.dumps(doc))
            outputs = {"candidate-cohort.json": (source, "gx_candidate_cohort", "application/json")}
            if not missing:
                outputs["model.cif"] = (coords, "cif_structure", "chemical/x-cif")
            with ExitStack() as stack:
                if contract:
                    stack.enter_context(patch.object(JobService, "_settle", sealed_settle))
                if archived:
                    original_verify = sci_verification.verify_staged_job_outputs

                    def v2_receipt(*args, **kwargs):
                        # V2 skipped the candidate declared linear, leaving measured coordinates unbound.
                        receipt = original_verify(*args, **kwargs)
                        receipt.pop("frozen_closure_version", None)
                        receipt["frozen_closure_observations"] = [dict(item, evaluator="gx.head_tail_distance/2",
                            bound_candidates=[]) for item in receipt["frozen_closure_observations"]] if archived != "empty" else []
                        return receipt

                    stack.enter_context(patch.object(sci_verification, "verify_staged_job_outputs", v2_receipt))
                _settle_raw_job(self.conn, self.assets, run_id=self.rid, tag=f"mixed{index}", capability_id=cap,
                                capability_version=version, input_pins=list(pins), outputs_files=outputs)
        result, markdown = self.report()
        rows = [row for row in result["evidence_table"]["rows"] if row["dimension"] == "frozen_closure_geometry"]
        verdicts = [(m["candidate"], m["molecule_verdict"]) for m in result["molecule_adjudications"]]
        print(f"{self.id()}: {verdicts=} promoted={result['promotable_candidates']} "
              f"closure={[(r['value'],r['status'],r['affects_promotion']) for r in rows]}", flush=True)
        return result, markdown, rows

    def assert_conflict(self, contract, **kwargs):
        result, md, rows = self.settle_pair(contract=contract, **kwargs)
        self.assertEqual([m["molecule_verdict"] for m in result["molecule_adjudications"]], ["UNMET"])
        self.assertEqual(result["promotable_candidates"], [])
        self.assertCountEqual([(r["value"], r["status"], r["affects_promotion"]) for r in rows],
                              [(1.50, "UNMET", True), (1.33, "MET", True)])
        self.assertIn("UNMET", md)

    def test_frozen_admission_linear_cannot_waive_measurement(self):
        self.assert_conflict(True)

    def test_historical_releases_linear_cannot_waive_measurement(self):
        self.assert_conflict(False)

    def test_historical_unbound_coordinates_recover_from_sealed_objects(self):
        self.assert_conflict(False, archived=True)

    def test_historical_empty_arrays_recover_from_sealed_objects(self):
        self.assert_conflict(False, archived="empty")

    def test_target_defines_topology_for_frozen_geometry_window(self):
        self.assert_conflict(True, target_only_topology=True)

    def test_unavailable_coordinates_keep_frozen_threshold(self):
        result, md, rows = self.settle_pair(contract=True, missing=True)
        self.assertEqual(result["promotable_candidates"], [])
        self.assertEqual([m["molecule_verdict"] for m in result["molecule_adjudications"]], ["UNASSESSED"])
        self.assertEqual(len(rows), 2)
        self.assertTrue(all(r["value"] is None and r["threshold"] == [1.28, 1.38] and r["affects_promotion"]
                            and r["missing_reasons"] for r in rows))
        self.assertIn("UNASSESSED", md)

    def test_typed_and_legacy_simple_ring_pass_together(self):
        result, md, rows = self.settle_pair(contract=True, chemistry="head_to_tail_amide", lengths=(1.33, 1.33), typed=True)
        self.assertEqual([m["molecule_verdict"] for m in result["molecule_adjudications"]], ["PROMOTABLE"])
        self.assertEqual(result["promotable_candidates"], ["AG"])
        self.assertEqual(len({r["job_id"] for r in rows if r["affects_promotion"]}), 2)
        self.assertTrue(all(r["endpoints"]["endpoint_a"]["atom"] == "C" for r in rows))
        self.assertCountEqual([(b["candidate"], b["residue_offset"]) for r in rows for b in r["bound_candidates"]],
                              [("AG", 0), ("GA", 1)])
        originals = {r["candidate"]: self.assets.read_json(r["source_artifact_ref"])["candidates"][0]
                     for r in result["evidence_table"]["evaluation_records"]}
        self.assertEqual(originals["AG"]["canonical_entity_key"], "head_tail:AG")
        self.assertEqual(originals["GA"]["member"]["closure"], {"kind": "head_tail", "bond_class": "amide"})
        self.assertIn("PROMOTABLE", md)

    def test_malformed_typed_member_cannot_alias_good_legacy_member(self):
        result, md, rows = self.settle_pair(contract=True, chemistry="head_to_tail_amide",
                                            lengths=(1.33, 1.33), typed=True, malformed=True)
        self.assertEqual(result["promotable_candidates"], [])
        molecules = result["molecule_adjudications"]
        self.assertEqual(len({m["canonical_entity_key"] for m in molecules}), 2)
        self.assertEqual([m["molecule_verdict"] for m in molecules], ["UNASSESSED", "UNASSESSED"])
        self.assertTrue(any(r["status"] == "UNASSESSED" and r["affects_promotion"] for r in rows))

    def test_candidate_declared_binder_chain_and_mapping_must_identify_same_coordinates(self):
        original = cohort
        def declared(*args, **kwargs):
            doc = original(*args, **kwargs)
            member = doc["candidates"][0]
            member["binder_chain"] = "Z"
            if args[0] == "GA":
                member["chain_mapping"] = {"binder_chain": "P"}
            return doc
        with patch(__name__ + ".cohort", side_effect=declared):
            result, _, rows = self.settle_pair(contract=True, chemistry="head_to_tail_amide",
                                              lengths=(1.33, 1.33), typed=True)
        self.assertEqual(result["promotable_candidates"], [])
        self.assertEqual([m["molecule_verdict"] for m in result["molecule_adjudications"]], ["UNASSESSED"])
        self.assertEqual(len([r for r in rows if r["status"] == "UNASSESSED" and r["affects_promotion"]]), 2)


class RegisteredMethod(unittest.TestCase):
    def test_split_identity_survives_registration_dispatch_and_settlement(self):
        work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        conn = self.enterContext(closing(store.open_store(work / "gx.db")))
        package = shutil.copytree(series.FIXTURE, work / "package")
        plugin = package / "gx_plugin.json"
        decl = json.loads(plugin.read_bytes())
        decl["extensions"].append({"id": "split-rule", "contract": "goal_method", "version": "1.0"})
        plugin.write_text(json.dumps(decl))
        claims = {"split_identity": {"metric_id": "dataset_split", "expected": "holdout"}}
        contract = dict(version="instrument.split/1", criteria_role="split", target_role="readings", required_claims=claims)
        (package / "plugin.py").write_text(
            f"def contract(capability):\n    return {contract!r}\n"
            'def register(ctx):\n    ctx.capabilities.add_manifest("series.json")\n'
            '    ctx.goal_methods.register("instrument-series@1", science_contract=contract)\n')
        path = package / "series.json"
        spec = json.loads(path.read_bytes())
        spec["manifest"]["entry"]["argv_template"].append("{in.split}")
        path.write_text(json.dumps(spec))
        script = package / "measure.py"
        script.write_text(script.read_text().replace("main(*sys.argv[1:])", 'assert json.loads(Path(sys.argv[3]).read_bytes()) == {"split": "holdout"}\n    main(*sys.argv[1:3])'))
        self.enterContext(patch.object(series, "FIXTURE", package))
        rule = work / "split.json"
        rule.write_text('{"split":"holdout"}')
        self.run, source = series.start_series_goal(self, conn, work, extra_files=[{"role": "split", "path": str(rule)}])
        files = json.loads(conn.execute("SELECT inputs_json FROM runs WHERE run_id=?", (self.run,)).fetchone()[0])["files"]
        node = dict(op="add_node", node="local:stat", branch="local:b", capability=series.METHOD, inputs=[source, files[1]["artifact_ref"]],
                    parameters={}, depends_on=[], question="Measure the held-out sample.")
        adopted = v6_decisions.adopt(conn, **bind_native_fixture(conn, self.run, work), decision=draft({**branch("b"), "budget_limits": {"cpu_seconds": 60, "job_submissions": 1}}, node))
        nid = adopted["aliases"]["local:stat"]
        state = named_ports.NamedOutputs.settle(self, [nid], conn)[nid]
        self.assertEqual(state["status"], "SUCCEEDED", dict(state))
        request = json.loads(conn.execute("SELECT request_json FROM v6_job_attempts WHERE node_id=?", (nid,)).fetchone()[0])
        admission = manifest.read_manifest(conn, state["job_id"])["admission"]
        saved = [host["science_contract"]["required_claims"] for host in (request["binding"], admission)]
        print(f"{self.id()}: required_claims(binding, admission) = {saved}", flush=True)
        self.assertEqual(saved, [claims, claims])

    def test_cpu_coordinate_worker_adopt_dispatch_settle_and_close(self):
        from gx_core.p0 import research_report, upgrade_flags, v6_goal, v6_native
        from .test_track25_consensus_families import criteria
        from .test_wave3_integrated_upgrade import _attach_run_flags

        work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        conn = self.enterContext(closing(store.open_store(work / "gx.db")))
        package = shutil.copytree(series.FIXTURE, work / "package")
        method = "fixture-macrocycle-closure@1"
        plugin = package / "gx_plugin.json"
        decl = json.loads(plugin.read_bytes())
        decl["extensions"].append({"id": "geometry-rule", "contract": "goal_method", "version": "1.0"})
        plugin.write_text(json.dumps(decl))
        claims = {"frozen_closure_geometry": {"metric_id": "frozen_closure_bond_angstrom",
                  "operator": "in", "threshold": [1.28, 1.38], "unit": "angstrom"}}
        descriptor = dict(version="fixture.geometry/1", criteria_role="evaluation_criteria", target_role="target_spec",
                          required_claims=claims)
        (package / "plugin.py").write_text(
            f"def contract(capability):\n    return {descriptor!r}\n"
            'def register(ctx):\n    ctx.capabilities.add_manifest("series.json")\n'
            f'    ctx.goal_methods.register("{method}", science_contract=contract)\n')
        path = package / "series.json"
        spec = json.loads(path.read_bytes())
        spec["manifest"].update(capability_id=method.split("@")[0], outputs=[
            {"name": name, "kind": f"file:{kind}", "media_type": media, "required": True,
             "nature": "model_prediction", "source_roles": ["target_spec", "evaluation_criteria"]}
            for name, kind, media in (("model.cif", "cif_structure", "chemical/x-cif"),
                                      ("candidate-cohort.json", "gx_candidate_cohort", "application/json"))])
        spec["manifest"]["entry"]["argv_template"][-2:] = ["{in.target_spec}", "{in.evaluation_criteria}", "{out.dir}"]
        path.write_text(json.dumps(spec))
        doc = cohort("AG", 1, None, "MET")
        template = TWO_CHAINS.replace("1.346 3 1", "1.5 3 1")
        (package / "measure.py").write_text(
            'import hashlib, json, sys\nfrom pathlib import Path\n'
            'target, rule, out = map(Path,sys.argv[1:])\n'
            'def sha(path): return hashlib.sha256(path.read_bytes()).hexdigest()\n'
            f'coords = out / "model.cif"\ncoords.write_text({template!r})\n'
            f'doc = {doc!r}\nc = doc["candidates"][0]\n'
            'c.update(sequence="AG",structure={"artifact_ref":"model.cif","sha256":sha(coords),"format":"mmcif"})\n'
            'doc["evaluation_criteria_sha256"] = sha(rule)\n'
            'c["evaluation_lineage"].update(evaluation_criteria_sha256=sha(rule),target_spec_sha256=sha(target))\n'
            '(out / "candidate-cohort.json").write_text(json.dumps(doc))\n')
        self.enterContext(patch.object(series, "METHOD", method))
        self.enterContext(patch.object(series, "FIXTURE", package))
        target = {"schema": "gx.target_spec/1", "target_id": "audit-fixture",
                  "entities": [{"role": "target", "chain": "A"}, {"role": "binder", "chain": "P"}],
                  "design_constraints": {"chemistry": "head_to_tail_amide"}}
        criteria_doc = criteria(1, False, direct=False)
        criteria_doc["target_spec_sha256"] = hashlib.sha256(json.dumps(target).encode()).hexdigest()
        criteria_doc["dimensions"]["geometry"].update(required=True, closure_required=True, chemistry="head_to_tail_amide",
                                                     bond_range_angstrom=[1.28, 1.38])
        rule = work / "rule.json"
        rule.write_text(json.dumps(criteria_doc))
        (work / "release").mkdir()
        (work / "release/contracts").symlink_to(Path(__file__).resolve().parents[1] / "contracts", target_is_directory=True)
        self.run, target_ref = series.start_series_goal(self, conn, work, readings=target,
                                                        extra_files=[{"role": "evaluation_criteria", "path": str(rule)}])
        files = json.loads(conn.execute("SELECT inputs_json FROM runs WHERE run_id=?", (self.run,)).fetchone()[0])["files"]
        node = dict(op="add_node", node="local:measure", branch="local:geometry", capability=method,
                    inputs=[target_ref, files[1]["artifact_ref"]], parameters={}, depends_on=[],
                    question="Evaluate the admitted conformation.")
        decision = draft({**branch("geometry"), "budget_limits": {"cpu_seconds": 60, "job_submissions": 1}}, node)
        adopted = v6_decisions.adopt(conn, **bind_native_fixture(conn, self.run, work), decision=decision)
        nid = adopted["aliases"]["local:measure"]
        state = named_ports.NamedOutputs.settle(self, [nid], conn)[nid]
        self.assertEqual(state["status"], "SUCCEEDED", dict(state))
        proof = manifest.read_manifest(conn, state["job_id"])
        self.assertEqual(proof["admission"]["science_contract"]["required_claims"], claims)
        request = json.loads(conn.execute("SELECT request_json FROM v6_job_attempts WHERE node_id=?", (nid,)).fetchone()[0])
        self.assertEqual(request["binding"]["science_contract"], proof["admission"]["science_contract"])
        _attach_run_flags(conn, self.run, {upgrade_flags.FLAG_EVIDENCE_TABLE_AND_ASYNC_AUDIT: True})
        close = v6_native._close_decision({"conclusion": "Recorded the coordinate measurement.",
                                          "evidence_refs": [target_ref], "stop_reason": "SCIENTIFIC_COMPLETION"})
        self.assertIsNotNone(v6_goal.ensure_task(conn, self.run))
        v6_decisions.adopt(conn, **bind_native_fixture(conn, self.run, work), decision=close)
        v6_jobs.advance(conn, self.run)
        files = research_report.export(conn, self.run, work, {})
        result = json.loads(Path(files["result"]).read_bytes())
        observed, = [r for r in result["evidence_table"]["rows"] if r["dimension"] == "frozen_closure_geometry"]
        self.assertEqual((observed["value"], observed["status"], observed.get("affects_promotion")), (1.5, "UNMET", True), observed)
        self.assertEqual(result["molecule_adjudications"][0]["molecule_verdict"], "UNMET")
        self.assertEqual(result["promotable_candidates"], [])
        self.assertIn("UNMET", Path(files["result"]).with_name("REPORT.md").read_text())
