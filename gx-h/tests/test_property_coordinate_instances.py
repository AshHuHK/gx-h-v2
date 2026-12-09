"""A coordinate file handed on unchanged stays the evaluated instance; a changed one is a new conformer.

Every case dispatches registered CPU methods, settles them, closes the run and reads the same claim
back through the Lead, the PI, the evidence table and the exported report.
"""
import hashlib
import json
import unittest
from pathlib import Path
from unittest.mock import patch

import gemmi
from hypothesis import given, settings, strategies as st

from gx_core.artifacts import ArtifactService
from gx_core.p0 import (consumption_gate as gate, manifest, research_report, sci_verification, v6_goal, v62_outputs,
                        v62_sources)
from gx_core.persistence import store
from gx_core.web import research
from gx_struct_math import conformer
from tests import test_coordinate_handoff_instances as coordinates
from tests import test_forwarded_coordinate_evidence as forwarded
from tests import test_handoff_and_inflight_claims as cpu
from tests import test_scientific_handoff_readers as readers

CRITERIA = "test-frozen-criteria"


def atom_table(text):
    doc = gemmi.cif.read_string(text)
    block = doc.sole_block()
    columns = block.get_mmcif_category("_atom_site.", raw=True)
    return doc, block, [dict(zip(columns, values)) for values in zip(*columns.values())]


def with_atoms(doc, block, rows):
    block.set_mmcif_category("_atom_site.", {key: [row[key] for row in rows] for key in rows[0]}, raw=True)
    return doc.as_string()


def shuffled(text, random):
    doc, block, rows = atom_table(text)
    random.shuffle(rows)
    return with_atoms(doc, block, rows)


def renumbered(text, random):
    doc, block, rows = atom_table(text)
    for number, row in zip(random.sample(range(100, 999), len(rows)), rows):
        row["id"] = str(number)
    return with_atoms(doc, block, rows)


def reformatted(text, random):
    doc, block, rows = atom_table(text)
    for row in rows:
        for axis in ("Cartn_x", "Cartn_y", "Cartn_z"):
            row[axis] = f"{float(row[axis]):.{random.choice((3, 4, 6))}f}"
    return with_atoms(doc, block, rows)


# Rewrites that leave every evaluated atom and bond as it was.
SAME = {
    "atom rows in another order": shuffled,
    "other atom serial numbers": renumbered,
    "other number formatting": reformatted,
    "a comment": lambda text, random: text + "\n# deposited comment\n",
    "another connection id": lambda text, random: text.replace("edge_p ", "same_link "),
    "a bystander chain": lambda text, random: coordinates.add_chain_q(text),
}
# Edits of an evaluated atom or bond. Each leaves a complete structure, so the copy is still admitted downstream.
CHANGED = {
    "a ligand atom moved": lambda text: text.replace("2.4 4.3 1", "2.6 4.3 1"),
    "a receptor atom moved": lambda text: text.replace("1 23.000 5 1", "1 23.500 5 1"),
    "another bond type": lambda text: text.replace("covale ", "hydrog "),
}


def rewritten(names, random, change=None):
    """Python for the forwarding worker: publish the selected structure after these rewrites."""
    text, _ = cpu._build_two_candidate_cif()
    if change:
        text = CHANGED[change](text)
        assert text != cpu._build_two_candidate_cif()[0], change
    for name in names:
        text = SAME[name](text, random)
    return f"p.write_text({text!r})"


def read_back(case, tmp, db, rid, src, dimension="independent_check"):
    """Close the run and return one claim as the table, the Lead and the PI read it at the closing cursor."""
    result = case._close_and_export(tmp, db, rid, src)
    formal = [r for r in result["evidence_table"]["rows"] if r["dimension"] == dimension]
    cursor = result["report_view"]["as_of_seq"]
    run = db.execute("SELECT * FROM runs WHERE run_id=?", (rid,)).fetchone()
    goal = db.execute("SELECT * FROM v6_goals WHERE run_id=?", (rid,)).fetchone()
    packet = json.loads(db.execute("SELECT snapshot_json FROM research_contexts WHERE run_id=? "
                                   "ORDER BY event_cursor DESC LIMIT 1", (rid,)).fetchone()[0])
    lead = v6_goal._brief(db, run, goal, packet["head"], [], cursor, None)
    pi = research.basis(tmp, run["project_ref"], rid, {"before_event": [str(cursor)]})
    report = Path(research_report.export(db, rid, tmp, {}, as_of_seq=cursor)["report"]).read_text()
    ids = {r["claim_binding_id"] for r in formal}
    return dict(result=result, formal=formal, report=report, cursor=cursor,
                lead=[r for job in lead["scientific_settlements"] for r in job.get("required_claim_assessments", [])
                      if r.get("claim_binding_id") in ids],
                pi=[r for r in pi["evidence_table"]["rows"] if r.get("claim_binding_id") in ids])


def record(db, rid, step, *, member, criteria, status, corrects=None):
    """Record a later review of one published file; return its event and the review's source id.

    With `corrects`, the receipt names the review recorded at that event as corrected, the way the structure
    verifier does when it settles the same job again.
    """
    assets = ArtifactService(db)
    row = dict(member_id=member, downstream_purpose=gate.PURPOSE_BACKBONE, structure_sha256=step["sha256"],
               output_name=step["output_name"], eligibility_status=status, reason=status)
    doc = dict(consumption_eligibility=[dict(row, criteria_sha256=criteria) if criteria is not None else row])
    if corrects is not None:
        prior = db.execute("SELECT receipt_sha256, receipt_artifact_ref, reason FROM p0_consumption_eligibility_log "
                           "WHERE run_id=? AND settlement_event_id=?", (rid, corrects)).fetchone()
        doc["scope_verifier_version"] = "gx.scoped_structure/1"
        doc["consumption_eligibility"][0]["scope_correction"] = dict(
            prior_receipt_sha256=prior["receipt_sha256"], prior_receipt_ref=prior["receipt_artifact_ref"],
            prior_reason=prior["reason"])
    data = json.dumps(doc).encode()
    name = hashlib.sha256(data + step["artifact_ref"].encode()).hexdigest()[:12]
    pub = assets.publish_bytes(namespace=rid + "/review", rel_path=name + ".json", kind="measurement",
                               media_type="application/json", run_id=rid, data=data,
                               evidence_origin={"kind": "PRIMARY_ACQUIRED", "history_complete": True, "activity_id": name})
    with store.transaction(db):
        sid = v62_sources.persist_index(db, rid, pub.artifact_ref, pub.sha256, name, "json", len(data), {},
                                        v62_sources.document_index(data, "json"))
        event = store.append_event(db, run_id=rid, kind="fixture.review", actor="test")
        gate.record_receipt_and_eligibility(
            db, run_id=rid, job_id=assets.describe(step["artifact_ref"])["job_id"], capability="review@1",
            receipt_artifact_ref=pub.artifact_ref, receipt_sha256=pub.sha256, receipt_doc=doc,
            published_by_name={step["output_name"]: step}, settlement_event_id=event)
    return event, sid


def consumable(db, rid, ref, **scope):
    try:
        answer = gate.check_artifact_consumable(db, rid, ref, consumer_capability="collector@1",
                                                consumption_path="direct_artifact_ref",
                                                explicit_purpose=gate.PURPOSE_BACKBONE, **scope)
    except gate.ConsumptionEligibilityBlocked as blocked:
        return blocked.details["eligibility_status"]
    return "ELIGIBLE" if answer["eligible"] and answer["checked"] else answer


class TransferredFiles(unittest.TestCase):
    def transfer(self, edit, **options):
        """Run the transfer; the result also holds the digest each evaluated structure recorded, by output name."""
        study = readers.ScientificHandoffReaders()
        receipts, verify = [], sci_verification.verify_staged_job_outputs

        def verified(*args, **kwargs):
            receipts.append(verify(*args, **kwargs))
            return receipts[-1]
        try:
            with patch.object(sci_verification, "verify_staged_job_outputs", verified):
                result = study.verify_original(edit=edit, **options) if options.pop("same") else study.exercise(edit=edit)
        finally:
            study.doCleanups()
        return dict(result, digests={row["output_name"]: row.get("conformer_digest") for receipt in receipts
                                     for row in (receipt.get("layer3_coordinate_recomputation") or {}).get("structures", ())})

    @settings(max_examples=6, deadline=None, derandomize=True, database=None)
    @given(names=st.lists(st.sampled_from(sorted(SAME)), min_size=1, max_size=4, unique=True), random=st.randoms())
    def test_rewritten_file_with_the_same_atoms_and_bonds_keeps_the_original_evaluation(self, names, random):
        # verify_original compares the saved packet, the Lead, the PI, the table and the report.
        result = self.transfer(rewritten(names, random), same=True)
        self.assertNotEqual(result["original_sha"], result["input"]["sha256"], names)
        # The copy's job evaluated it too, and recorded the digest the original's job recorded.
        self.assertIsNotNone(result["digests"]["selected.cif"], names)
        self.assertEqual(result["digests"]["remeasured.cif"], result["digests"]["selected.cif"], names)

    @settings(max_examples=5, deadline=None, derandomize=True, database=None)
    @given(change=st.sampled_from(sorted(CHANGED)), random=st.randoms(),
           names=st.lists(st.sampled_from(sorted(SAME)), max_size=2, unique=True))
    def test_changed_atom_or_bond_is_a_new_conformer_and_leaves_the_original_refutation_behind(self, change, names, random):
        result = self.transfer(rewritten(names, random, change), same=False)
        binding = result["binding"]["binding_id"]
        pi, = [r for r in result["pi"]["evidence_table"]["rows"] if r.get("claim_binding_id") == binding]
        for row in (result["saved"], result["lead"], result["formal"], pi):
            self.assertEqual((row["conformer_relation"], row["affects_promotion"]), ("new_conformer", False), (change, names))
        self.assertEqual(set(result["promoted"]), {"AG", "AS"}, (change, names))
        self.assertNotIn(result["digests"]["remeasured.cif"], (None, result["digests"]["selected.cif"]), (change, names))


class ConformerDigests(unittest.TestCase):
    """The digest of the evaluated atoms and bonds is equal exactly when they are."""

    def evaluated(self, text):
        # The chains measured in the original complex, as a forwarded copy inherits them.
        facts = conformer.coordinate_facts(text.encode(), chains=("A", "P"))
        return facts, conformer.conformer_digest(facts)

    @settings(max_examples=30, deadline=None, derandomize=True, database=None)
    @given(names=st.lists(st.sampled_from(sorted(SAME)), min_size=1, max_size=4, unique=True), random=st.randoms(),
           change=st.sampled_from((None, *sorted(CHANGED))))
    def test_rewrites_keep_the_digest_and_edits_change_it(self, names, random, change):
        original = cpu._build_two_candidate_cif()[0]
        text = CHANGED[change](original) if change else original
        for name in names:
            text = SAME[name](text, random)
        (before, digest), (after, rewritten) = self.evaluated(original), self.evaluated(text)
        self.assertEqual(after == before, change is None, (change, names))
        self.assertEqual(rewritten == digest, change is None, (change, names))

    def test_a_coordinate_written_as_negative_zero_is_the_fact_written_as_zero(self):
        doc, block, rows = atom_table(cpu._build_two_candidate_cif()[0])
        files = [with_atoms(doc, block, [dict(row, Cartn_z=sign + "0.000") if row is rows[0] else row for row in rows])
                 for sign in ("", "-")]
        facts = [conformer.coordinate_facts(text.encode(), chains=("A", "P")) for text in files]
        self.assertNotEqual(*files)
        self.assertEqual(*facts)
        self.assertEqual(*map(conformer.conformer_digest, facts))

    def test_an_occupancy_that_is_not_a_number_reads_as_one_fact(self):
        doc, block, rows = atom_table(cpu._build_two_candidate_cif()[0])
        text = with_atoms(doc, block, [dict(row, occupancy="nan" if row is rows[0] else "1.0") for row in rows])
        files = (text, text, SAME["a comment"](text, None))
        facts = [conformer.coordinate_facts(found.encode(), chains=("A", "P")) for found in files]
        # The same bytes read twice, and the same atoms rewritten.
        self.assertEqual(facts[0], facts[1])
        self.assertEqual(facts[0], facts[2])
        self.assertEqual(len(set(map(conformer.conformer_digest, facts))), 1)

    def test_an_ensemble_is_digested_model_by_model(self):
        doc, block, rows = atom_table(cpu._build_two_candidate_cif()[0])
        models = [dict(row, pdbx_PDB_model_num=str(number)) for number in (1, 2) for row in rows]
        moved = [dict(row, Cartn_x="9.5") if row is models[-1] else row for row in models]
        files = [with_atoms(doc, block, rows) for rows in (models, list(reversed(models)), moved)]
        facts = [conformer.coordinate_facts(text.encode()) for text in files]
        self.assertEqual([sorted(found) for found in facts], [["1", "2"]] * 3)
        digests = [conformer.conformer_digest(found) for found in facts]
        self.assertEqual((digests[0] == digests[1], digests[0] == digests[2]), (True, False))


def receptor_complexes():
    """Both candidate complexes on one complete receptor chain, and that prepared receptor alone."""
    selected, control = cpu._build_two_candidate_cif()
    receptor = [dict(row, label_asym_id="A", auth_asym_id="A", Cartn_x=str(float(row["Cartn_x"]) + 30))
                for row in atom_table(selected)[2] if row["auth_asym_id"] == "P"]
    files = []
    for text in (selected, control):
        doc, block, rows = atom_table(text)
        files.append(with_atoms(doc, block, [*receptor, *(row for row in rows if row["auth_asym_id"] != "A")]))
    doc, block, _ = atom_table(selected)
    block.find_mmcif_category("_struct_conn.").erase()
    return (*files, with_atoms(doc, block, receptor))


class AccompanyingInputs(unittest.TestCase):
    """A document archive forwards the selected complex while a second coordinate file is also bound."""

    def forward(self, second, *, comment=False):
        case = cpu.HandoffAndInflightClaims()
        self.addCleanup(case.doCleanups)
        start = cpu.series.start_series_goal
        selected, control, receptor = receptor_complexes()
        prepared = dict(schema="gx.target_spec/1", target_id="receptor", entities=[dict(role="target", chain="A")],
                        structure=dict(format="mmcif", artifact_ref="receptor.cif",
                                       sha256=hashlib.sha256(receptor.encode()).hexdigest()))

        def install(*args, **kwargs):
            pkg = cpu.series.FIXTURE
            # The generator also publishes the prepared receptor with the target specification that names it.
            method = json.loads((pkg / "series.json").read_bytes())
            outputs = method["manifest"]["outputs"]
            outputs.extend(dict(outputs[0], name=name, kind="file:" + kind, media_type=media)
                           for name, kind, media in (("receptor.cif", "cif_structure", "chemical/x-cif"),
                                                     ("receptor-spec.json", "gx_target_spec", "application/json")))
            (pkg / "series.json").write_text(json.dumps(method))
            with (pkg / "measure.py").open("a") as worker:
                worker.write(f"(out / 'receptor.cif').write_text({receptor!r})\n"
                             f"(out / 'receptor-spec.json').write_text({json.dumps(prepared)!r})\n")
            # The archive takes a second coordinate input and still publishes the first.
            method = json.loads((pkg / "handoff.json").read_bytes())
            method["manifest"]["entry"]["argv_template"].insert(-1, "{in.control_coordinates}")
            method["manifest"]["outputs"][0]["source_roles"].append("control_coordinates")
            (pkg / "handoff.json").write_text(json.dumps(method))
            worker = pkg / "handoff.py"
            worker.write_text(worker.read_text().replace("sys.argv[-2]", "sys.argv[-3]") + (
                "with (Path(sys.argv[-1]) / 'remeasured.cif').open('a') as f: f.write('\\n# archival copy\\n')\n"
                if comment else ""))
            return start(*args, **kwargs)

        draft = cpu.draft

        def both_ports(*ops):
            ops[-1]["input_ports"].append({"index": 3, "output": second})
            return draft(*ops)

        with (patch.object(cpu, "HANDOFF_CAP", "document-archive@1"),
              patch.object(cpu.series, "start_series_goal", install),
              patch.object(cpu, "_build_two_candidate_cif", return_value=(selected, control))):
            tmp, db, rid, src, refs, _ = case._setup_workspace()
            gen, branch = case._dispatch(tmp, db, rid, cpu.GENERATOR, refs, local_name="gen")
            self.assertEqual(gen["status"], "SUCCEEDED", dict(gen))
            outputs = {o["output_name"]: o for o in manifest.read_manifest(db, gen["job_id"])["completion"]["outputs"]}
            with patch.object(cpu, "draft", both_ports):
                sent, _ = case._dispatch(tmp, db, rid, cpu.HANDOFF_CAP, [*refs, gen["node_id"], gen["node_id"]],
                                         local_name="copy", branch_id=branch, parent=gen["node_id"],
                                         output_port="selected.cif")
            self.assertEqual(sent["status"], "SUCCEEDED", dict(sent))
            receipt = manifest.read_manifest(db, sent["job_id"])
            self.assertEqual({pin["artifact_ref"] for pin in receipt["admission"]["inputs"][-2:]},
                             {outputs["selected.cif"]["artifact_ref"], outputs[second]["artifact_ref"]})
            copy, = receipt["completion"]["outputs"]
            self.assertEqual(copy["sha256"] == outputs["selected.cif"]["sha256"], not comment)
            review, _ = case._dispatch(tmp, db, rid, cpu.DOWNSTREAM_CAP, [*refs, sent["node_id"]], local_name="review",
                                       branch_id=branch, parent=sent["node_id"], output_port="remeasured.cif")
        return dict(case=case, tmp=tmp, db=db, rid=rid, src=src, outputs=outputs, copy=copy, review=review)

    def assert_original_evaluation(self, second, comment):
        run = self.forward(second, comment=comment)
        self.assertEqual(run["review"]["status"], "SUCCEEDED", dict(run["review"]))
        view = read_back(run["case"], run["tmp"], run["db"], run["rid"], run["src"])
        formal, = view["formal"]
        subject, = formal["bound_evaluations"]
        self.assertEqual((subject["candidate"], subject["cohort_pointer"], subject["conformer_structure_sha256"]),
                         ("AG", "/candidates/0", run["outputs"]["selected.cif"]["sha256"]))
        for rows in (view["formal"], view["lead"], view["pi"]):
            row, = rows
            self.assertEqual((row["status"], row["affects_promotion"], row["bound_evaluations"]), ("UNMET", True, [subject]))
        self.assertIn(formal["claim_binding_id"], view["report"])
        self.assertEqual(view["result"]["promotable_candidates"], ["AS"])

    def test_another_complex_beside_the_forwarded_complex_changes_nothing(self):
        for comment in (False, True):
            with self.subTest(comment=comment):
                self.assert_original_evaluation("control.cif", comment)

    def test_its_own_prepared_receptor_beside_the_forwarded_complex_changes_nothing(self):
        for comment in (False, True):
            with self.subTest(comment=comment):
                self.assert_original_evaluation("receptor.cif", comment)

    def test_refuting_the_receptor_file_leaves_the_complex_and_refuting_the_complex_follows_its_copy(self):
        run = self.forward("receptor.cif")
        db, rid, copy = run["db"], run["rid"], run["copy"]["artifact_ref"]
        self.assertEqual(consumable(db, rid, copy), "ELIGIBLE")
        record(db, rid, run["outputs"]["receptor.cif"], member="receptor", criteria=CRITERIA, status="INELIGIBLE_REJECTED")
        self.assertEqual(consumable(db, rid, copy), "ELIGIBLE")
        record(db, rid, run["outputs"]["selected.cif"], member="AG", criteria=CRITERIA, status="INELIGIBLE_REJECTED")
        self.assertEqual(consumable(db, rid, copy), "INELIGIBLE_REJECTED")

    def test_identical_bytes_are_recognised_without_reading_the_structure_again(self):
        case = cpu.HandoffAndInflightClaims()
        self.addCleanup(case.doCleanups)
        with patch.object(cpu, "HANDOFF_CAP", "document-archive@1"):
            tmp, db, rid, src, refs, branch, gen, review, sha = case._run_pipeline()
        pin, = [i for i in manifest.read_manifest(db, review["job_id"])["admission"]["inputs"] if i["role"] == "structure"]
        self.assertEqual(pin["sha256"], sha)
        with patch.object(conformer, "coordinate_facts", wraps=conformer.coordinate_facts) as parsed:
            found, subjects = v62_outputs._trace_coordinate_subjects(db, ArtifactService(db), pin["artifact_ref"],
                                                                     "head_to_tail_amide")
        self.assertEqual((found, [s["candidate"] for s in subjects], parsed.call_count), (True, ["AG"], 0))


class InheritedRefutations(unittest.TestCase):
    """A measured refutation of a file stays with its unchanged copies until the review is withdrawn or corrected."""

    def copies(self):
        study = forwarded.ForwardedCoordinateEvidence()
        self.addCleanup(study.doCleanups)
        case, tmp, db, rid, src, steps = study.pipeline()
        self.assertEqual(len({step["sha256"] for step in steps}), 3)
        return db, rid, steps

    @settings(max_examples=6, deadline=None, derandomize=True, database=None)
    @given(member=st.sampled_from(("AG", "remeasured", "remeasured.cif")), criteria=st.sampled_from((CRITERIA, "", None)),
           hop=st.sampled_from((1, 2)))
    def test_a_copys_own_row_under_any_name_does_not_hide_the_refutation(self, member, criteria, hop):
        db, rid, steps = self.copies()
        record(db, rid, steps[0], member="AG", criteria=CRITERIA, status="INELIGIBLE_REJECTED")
        record(db, rid, steps[hop], member=member, criteria=criteria, status="ELIGIBLE")
        for scope in ({}, dict(member_id="AG"), dict(member_id="AG", criteria_sha256=CRITERIA)):
            self.assertEqual([consumable(db, rid, step["artifact_ref"], **scope) for step in steps[hop:]],
                             ["INELIGIBLE_REJECTED"] * len(steps[hop:]), (member, criteria, hop, scope))

    def afterwards(self, act, then):
        """Refute a file and grant its last copy, then `act`: the copy answers `then` from that point, not before."""
        db, rid, steps = self.copies()
        refuted, review = record(db, rid, steps[0], member="AG", criteria=CRITERIA, status="INELIGIBLE_REJECTED")
        granted, _ = record(db, rid, steps[2], member="AG", criteria=CRITERIA, status="ELIGIBLE")
        scope = dict(member_id="AG", criteria_sha256=CRITERIA)
        copy = steps[2]["artifact_ref"]
        self.assertEqual(consumable(db, rid, copy, **scope), "INELIGIBLE_REJECTED")
        act(db, rid, steps[0], refuted, review)
        self.assertEqual(consumable(db, rid, copy, **scope), then)
        self.assertEqual(consumable(db, rid, copy, through_event=granted, **scope), "INELIGIBLE_REJECTED")
        return db, rid, steps

    @staticmethod
    def withdraw(db, source):
        with store.transaction(db):
            store.transition(db, machine="source", subject_id=source, to_state="RETRACTED", actor="operator")

    def test_withdrawing_the_review_lifts_the_refutation_from_then_on(self):
        self.afterwards(lambda db, rid, step, refuted, review: self.withdraw(db, review), then="ELIGIBLE")

    def test_a_receipt_correcting_the_review_lifts_the_refutation_from_then_on(self):
        self.afterwards(lambda db, rid, step, refuted, review: record(
            db, rid, step, member="AG", criteria=CRITERIA, status="ELIGIBLE", corrects=refuted), then="ELIGIBLE")

    def test_withdrawing_the_reviewed_structure_leaves_its_copies_refuted(self):
        # The review still stands. Its refutation is lifted by withdrawing or correcting the review, as above.
        def structure(db, rid, step, refuted, review):
            data = ArtifactService(db).read_bytes(step["artifact_ref"])
            with store.transaction(db):
                source = v62_sources.persist_index(db, rid, step["artifact_ref"], step["sha256"], step["output_name"],
                                                   "text", len(data), {}, v62_sources.document_index(data, "text"))
            self.withdraw(db, source)
        db, rid, steps = self.afterwards(structure, then="INELIGIBLE_REJECTED")
        for scope in ({}, dict(member_id="AG"), dict(member_id="AG", criteria_sha256=CRITERIA)):
            self.assertEqual([consumable(db, rid, step["artifact_ref"], **scope) for step in steps[1:]],
                             ["INELIGIBLE_REJECTED"] * 2, scope)


if __name__ == "__main__":
    unittest.main()
