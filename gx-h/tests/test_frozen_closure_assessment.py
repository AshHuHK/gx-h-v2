"""Small real settlements, independent coordinates, and event-bounded closure readers."""
import hashlib
import json

import gx_struct_math as sm
from unittest.mock import patch

from gx_core.artifacts.service import document_origin
from gx_core.p0 import evidence_audit_closeout, macrocycle_assessment as closure, sci_verification, v621_policy, v62_sources
from tests.test_declared_consumer_preflight import TWO_CHAINS
from tests.test_hotfix_1c1 import _settle_raw_job
from tests.test_publication_custody import ProductionStudy
from tests.test_track25_consensus_families import cohort, criteria


class FrozenClosureTests(ProductionStudy):
    def pin(self, role, doc, tag):
        published = self.assets.publish_bytes(namespace=self.rid + "/fixtures", rel_path=tag + ".json",
            media_type="application/json", kind="gx_" + role, data=json.dumps(doc).encode(),
            evidence_origin=document_origin([]), run_id=self.rid)
        return dict(role=role, artifact_ref=published.artifact_ref, sha256=published.sha256)

    def conditions(self, tag):
        target = self.pin("target_spec", {"schema": "gx.target_spec/1", "target_id": tag,
                          "entities": [{"role": "target", "chain": "A"}, {"role": "binder", "chain": "P"}],
                          "design_constraints": {"chemistry": "head_to_tail_amide"}}, tag)
        rule = criteria(1, True, direct=False)
        rule.update(target_spec_sha256=target["sha256"])
        rule["dimensions"]["geometry"].update(required=True, closure_required=True,
                                             chemistry="head_to_tail_amide", bond_range_angstrom=[1.28, 1.38])
        return target, self.pin("evaluation_criteria", rule, "rule-" + tag)

    def settle(self, pins, method, length, *, tag, before_commit=None, sequence="AG", publish_coordinates=True):
        target, rule = pins
        coords = self.directory / (tag + ".cif")
        coords.write_text(TWO_CHAINS.replace("1.346 3 1", f"{length} 3 1") + "#\n")
        sha = hashlib.sha256(coords.read_bytes()).hexdigest()
        doc = cohort(sequence, 1, rule["sha256"], "MET")
        candidate = doc["candidates"][0]
        candidate.update(sequence=sequence, chemistry="head_to_tail_amide",
                         structure={"artifact_ref": "model.cif", "sha256": sha, "format": "mmcif"})
        candidate["evaluation_lineage"]["target_spec_sha256"] = target["sha256"]
        path = self.directory / (tag + ".json")
        path.write_text(json.dumps(doc))
        real_verify = sci_verification.verify_staged_job_outputs

        def verify(*args, **kwargs):
            receipt = real_verify(*args, **kwargs)
            if before_commit:
                before_commit()
            return receipt

        with patch.object(sci_verification, "verify_staged_job_outputs", side_effect=verify):
            job, _, receipt = _settle_raw_job(self.conn, self.assets, run_id=self.rid, tag=tag,
                capability_id=method, capability_version="1", input_pins=list(pins),
                outputs_files={"candidate-cohort.json": (path, "gx_candidate_cohort", "application/json"),
                               **({"model.cif": (coords, "cif_structure", "chemical/x-cif")} if publish_coordinates else {})})
        self.assertEqual(len(receipt["frozen_closure_observations"]), int(publish_coordinates))
        self.last_publication = receipt, job
        return job

    def claims(self, cursor=None, jobs=None):
        cursor = self.cursor() if cursor is None else cursor
        query = v62_sources.EvidenceQuery(self.conn, self.rid, cursor, v621_policy.pinned(self.conn, self.rid), "LEAD")
        return closure.projections(query, job_ids=jobs)

    def withdraw(self, ref):
        data = self.assets.read_bytes(ref)
        sid = v62_sources.persist_index(self.conn, self.rid, ref, self.assets.describe(ref)["sha256"], ref, "text",
                                         len(data), {}, v62_sources.document_index(data, "text"))
        self.conn.execute("UPDATE sources SET status='RETRACTED' WHERE source_id=?", (sid,))

    def test_mixed_targets_keep_independent_frozen_dispositions(self):
        target_a, target_b = self.conditions("left"), self.conditions("right")
        self.settle(target_a, "af2-macrocycle-cofold-eval", 1.50, tag="af2")
        self.settle(target_b, "macrocycle-boltz2-cofold-eval", 1.33, tag="boltz")
        table = evidence_audit_closeout.build_evidence_table(self.conn, self.rid, through_event=self.cursor())
        verdicts = {m["target_spec_sha256"]: m["molecule_verdict"] for m in table["molecule_adjudications"] if m["candidate"] == "AG"}
        self.assertEqual(verdicts, {target_a[0]["sha256"]: "UNMET", target_b[0]["sha256"]: "PROMOTABLE"})
        self.assertEqual(table["summary_facts"]["promotable_candidates"], [])
        self.assertTrue(table["summary_facts"]["promotable_candidates_scope_required"])
        self.assertIn(target_b[0]["sha256"], table["summary_facts"]["promotable_scope_labels"][0])
        self.assertEqual(table["closure_assessments"], self.claims())

    def order(self, methods):
        pins = self.conditions("same-target")
        earlier = self.cursor()
        increment = []
        names = []
        for name, value in methods:
            job = self.settle(pins, name, value, tag=name)
            names.append(job)
            increment.extend(self.claims(jobs=[job]))
        first, second = names
        full = self.claims()
        self.assertEqual(set(x["assessment_revision"] for x in increment), set(x["assessment_revision"] for x in full))
        from gx_core.persistence import store
        from gx_core.p0.consumption_gate import record_receipt_and_eligibility
        receipt, job = self.last_publication
        receipt_ref, receipt_sha = self.conn.execute(
            "SELECT receipt_artifact_ref,receipt_sha256 FROM p0_sci_verification_receipts WHERE job_id=?", (job,)).fetchone()
        outputs = {name: {"artifact_ref": ref, "sha256": sha} for name, ref, sha in self.conn.execute(
            "SELECT json_extract(provenance_json,'$.output_name'), artifact_ref, sha256 FROM artifacts WHERE job_id=?", (job,))}
        with store.transaction(self.conn):
            record_receipt_and_eligibility(self.conn, run_id=self.rid, job_id=job, capability=receipt["capability"],
                receipt_artifact_ref=receipt_ref, receipt_sha256=receipt_sha, receipt_doc=receipt, published_by_name=outputs)
        self.assertEqual(self.claims(jobs=[first, second]), full)
        self.assertEqual(self.claims(earlier), [])
        self.assertEqual({(x["capability"], x["status"]) for x in full},
                         {("af2-macrocycle-cofold-eval@1", "UNMET"), ("macrocycle-boltz2-cofold-eval@1", "MET")})

    def test_af2_then_boltz(self):
        self.order([("af2-macrocycle-cofold-eval", 1.5), ("macrocycle-boltz2-cofold-eval", 1.33)])

    def test_boltz_then_af2(self):
        self.order([("macrocycle-boltz2-cofold-eval", 1.33), ("af2-macrocycle-cofold-eval", 1.5)])

    def test_withdrawal_between_verification_and_terminal(self):
        pins = self.conditions("withdrawn")
        job = self.settle(pins, "af2-macrocycle-cofold-eval", 1.33, tag="withdraw",
                          before_commit=lambda: self.withdraw(pins[1]["artifact_ref"]))
        row, = self.claims(jobs=[job])
        self.assertEqual((row["measured_state"], row["status"], row["missing_reasons"]),
                         ("MET", "UNASSESSED", ["SOURCE_RETRACTED"]))
        self.assertEqual(self.conn.execute("SELECT status FROM jobs WHERE job_id=?", (job,)).fetchone()[0], "SUCCEEDED")

    def test_sidechain_disulfide_free_termini_outside_head_tail_rule(self):
        pins = self.conditions("sidechain")
        intent = {"chemistry": "disulfide", "input_pins": {p["role"]: p for p in pins},
                  "evaluation_criteria_sha256": pins[1]["sha256"], "target_spec_sha256": pins[0]["sha256"]}
        coordinates = (TWO_CHAINS.replace("ALA P", "CYS P").replace("GLY P", "CYS P")
                       .replace("1.346 3 1", "7.2 3 1")
                       .replace("#\nloop_\n_struct_conn", "ATOM 9 S SG CYS P 1 P 1 2.05 3 1\n"
                                "ATOM 10 S SG CYS P 2 P 2 0 3 1\nATOM 11 O OXT CYS P 2 P 2 0 3 2\n"
                                "#\nloop_\n_struct_conn")
                       .replace("edge_p covale P 2 GLY C P 1 ALA N", "bridge disulf P 2 CYS SG P 1 CYS SG"))
        structure = sm.parse_mmcif_text(coordinates)
        self.assertTrue(structure.chain("P").residues[-1].has_oxt)
        observation = sm.check_specified_closure(structure, "P", chemistry="disulfide")
        self.assertEqual((observation["bond_length_angstrom"], observation["verdict"]), (2.05, "PASS"))
        subject = {"evaluated_role": "candidate", "cyclic_required": True, "resolved_chemistry": "disulfide",
                   "ligand_chain": "P", "ligand_summary": {"sequence": "CC"}, "closure": observation}
        self.assertEqual(closure.observations(intent, [subject], self.assets.read_json(pins[1]["artifact_ref"])), [])

    def test_legacy_brief_uses_archived_receipt_only_outside_write_lock(self):
        from gx_core.artifacts import ArtifactService
        from gx_core.persistence import store
        pins = self.conditions("legacy")
        public_job = self.settle(pins, "af2-macrocycle-cofold-eval", 1.5, tag="public")
        private_job = self.settle(pins, "macrocycle-boltz2-cofold-eval", 1.33, tag="private")
        receipt_id, = self.conn.execute("SELECT receipt_artifact_ref FROM p0_sci_verification_receipts WHERE job_id=?",
                                        (public_job,)).fetchone()
        cursor = self.cursor()
        def packet():
            return {"run_id": self.rid, "trigger": {"through_cursor": cursor}, "evidence_refs": [],
                    "nodes": [{"job_id": public_job, "result_ref": receipt_id}, {"job_id": private_job, "result_ref": None}]}

        current = packet()
        closure.attach_brief(self.conn, current)
        self.conn.execute("""UPDATE p0_sci_verification_receipts SET summary_json=json_remove(summary_json,
            '$.frozen_closure_observations') WHERE job_id=?""", (public_job,))
        archived = packet()
        closure.attach_brief(self.conn, archived)
        self.assertEqual(archived, current)
        self.assertEqual([x["job_id"] for x in archived["closure_assessments"]], [public_job])
        self.assertIn(receipt_id, archived["evidence_refs"])
        locked = packet()
        with store.transaction(self.conn), patch.object(ArtifactService, "read_bytes", side_effect=AssertionError("write lock I/O")):
            closure.attach_brief(self.conn, locked)
        self.assertNotIn("closure_assessments", locked)
        self.assertEqual([(x["job_id"], x["source_artifact_ref"], x["status"]) for x in locked["pending_closure_receipts"]],
                         [(public_job, receipt_id, "PENDING")])

    def test_incremental_brief_reads_new_settlement_and_invalidates_dated_dependency(self):
        from gx_core.p0 import v6_goal, v6_decisions
        from gx_core.persistence import store
        pins = self.conditions("increment")
        a = self.settle(pins, "af2-macrocycle-cofold-eval", 1.33, tag="a")
        def packet(jobs, cursor):
            return {"scope": "run", "goal_version": 1, "run_id": self.rid, "trigger": {"through_cursor": cursor},
                    "evidence_refs": [], "nodes": [{"job_id": j, "result_ref": j} for j in jobs]}
        def freeze(doc, key):
            with store.transaction(self.conn) as tx:
                budget = tx.execute("SELECT budget_ref FROM runs WHERE run_id=?", (self.rid,)).fetchone()[0]
                task = v6_goal.persist_brief(tx, self.rid, "run", doc, v6_decisions.head(tx, self.rid),
                                             1, key, doc["trigger"]["through_cursor"], budget)
                return tx.execute("SELECT context_ref FROM v6_decision_tasks WHERE task_id=?", (task,)).fetchone()[0]
        first = packet([a], self.cursor())
        closure.attach_brief(self.conn, first)
        context_a = freeze(first, "science-a")
        b = self.settle(pins, "macrocycle-boltz2-cofold-eval", 1.5, tag="b")
        update = packet([a, b], self.cursor())
        full = packet([a, b], self.cursor())
        with patch.object(closure, "projections", wraps=closure.projections) as read:
            closure.attach_brief(self.conn, update, context_a)
            self.assertEqual(read.call_args.kwargs["job_ids"], {b})
        closure.attach_brief(self.conn, full)
        self.assertEqual(update, full)
        context_b = freeze(update, "science-b")
        repeat = packet([a,b], self.cursor())
        with patch.object(closure, "projections", side_effect=AssertionError("unrelated event reread receipts")):
            closure.attach_brief(self.conn, repeat, context_b)
        self.assertEqual(repeat["closure_assessments"], full["closure_assessments"])
        self.withdraw(self.parent)  # unrelated initial document
        prior_cursor = update["trigger"]["through_cursor"]
        self.assertEqual(closure.withdrawal_changes(self.conn,self.rid,prior_cursor,context_b), [])
        self.withdraw(pins[0]["artifact_ref"])
        events = v6_goal._events(self.conn,self.rid,prior_cursor,prior_context=context_b)
        changes = [e for e in events if e["kind"] == "evidence.withdrawal.observed"]
        self.assertEqual(len(changes), 1)
        self.assertTrue(v6_goal._run_wakes(self.conn,self.rid,{"receipt_json":'{"reconsider_when":[]}'},changes))
        updated = packet([a,b], self.cursor())
        rebuilt = packet([a,b], self.cursor())
        closure.attach_brief(self.conn, updated, context_b)
        closure.attach_brief(self.conn, rebuilt)
        self.assertEqual(updated, rebuilt)
        self.assertEqual({c["status"] for c in updated["closure_assessments"]}, {"UNASSESSED"})
        self.assertEqual({c["status"] for c in self.claims(prior_cursor)}, {"MET","UNMET"})

    def test_closing_review_notices_withdrawal_of_unmentioned_structure(self):
        from gx_core.p0 import research_report, upgrade_flags
        from tests.test_wave3_integrated_upgrade import _attach_run_flags
        from pathlib import Path
        _attach_run_flags(self.conn,self.rid,{upgrade_flags.FLAG_EVIDENCE_TABLE_AND_ASYNC_AUDIT: True})
        self.settle(self.conditions("after-close"), "af2-macrocycle-cofold-eval", 1.33, tag="final")
        self.close()
        def export():
            p = Path(research_report.export(self.conn,self.rid,self.directory,{},as_of_seq=None)["result"])
            return p,json.loads(p.read_bytes())
        initial, sealed = export()
        before = initial.read_bytes()
        claim, = sealed["evidence_table"]["closure_assessments"]
        self.assertNotIn(claim["structure_ref"],sealed["final_decision"]["evidence_refs"])
        self.withdraw(claim["structure_ref"])
        revision, revised = export()
        self.assertEqual(initial.read_bytes(), before)
        self.assertIn("source-review", revision.parts)
        fresh, = revised["evidence_table"]["closure_assessments"]
        self.assertEqual((claim["status"], fresh["status"], fresh["missing_reasons"]), ("MET","UNASSESSED",["SOURCE_RETRACTED"]))
