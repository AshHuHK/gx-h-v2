"""Exercise forwarded structures and their measured atom/connection instances."""
import json
import math
import shutil
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import gemmi
from gx_struct_math import check_clashes_and_hotspots, parse_mmcif_text
from tests import test_faithful_structure_readings as structural
from tests import test_handoff_and_inflight_claims as pipeline
from tests import test_scientific_handoff_readers as readers


def two_models(cif):
    doc = gemmi.cif.read_string(cif)
    block = doc.sole_block()
    atoms = block.get_mmcif_category("_atom_site.", raw=True)
    length = len(atoms["id"])
    atoms = {k: v + v[:] for k, v in atoms.items()}
    atoms["pdbx_PDB_model_num"] = ["1"] * length + ["2"] * length
    atoms["id"] = [str(i + 1) for i in range(length * 2)]
    # Change one internal C–CA distance while retaining the measured terminal bond.
    i = structural.idx(atoms, 1, "C") + length
    atoms["Cartn_z"][i] = str(float(atoms["Cartn_z"][i]) + 1)
    block.set_mmcif_category("_atom_site.", atoms, raw=True)
    block.set_pair("_pdbx_nmr_representative.conformer_id", "1")
    return doc.as_string()


def reversed_bond(cif):
    doc = gemmi.cif.read_string(cif)
    block = doc.sole_block()
    cols = block.get_mmcif_category("_struct_conn.", raw=True)
    cols = {key: cols[key.replace("ptnr1", "ptnr2") if "ptnr1" in key else key.replace("ptnr2", "ptnr1")]
            for key in cols}
    block.set_mmcif_category("_struct_conn.", cols, raw=True)
    return doc.as_string()


class ForwardedStructureFacts(unittest.TestCase):
    def exercise(self, original, changed):
        case = readers.ScientificHandoffReaders()
        self.addCleanup(case.doCleanups)
        control = pipeline._build_two_candidate_cif()[1]
        with patch.object(pipeline, "_build_two_candidate_cif", return_value=(original, control)):
            return case.exercise(edit=f"p.write_text({changed!r})")

    def test_undirected_bond_on_forwarded_candidate(self):
        original, _ = pipeline._build_two_candidate_cif()
        result = self.exercise(original, reversed_bond(original))
        binding_id = result["binding"]["binding_id"]
        pi_row, = [r for r in result["pi"]["evidence_table"]["rows"] if r.get("claim_binding_id") == binding_id]
        self.assertIn(binding_id, result["report"])
        for row in [result["saved"], result["lead"], result["formal"], pi_row]:
            self.assertEqual((row["status"], row["affects_promotion"]), ("UNMET", True))
        self.assertEqual(result["promoted"], ["AS"])

    def test_unassessed_chain_in_same_file_does_not_rebind_subject(self):
        doc = gemmi.cif.read_string(pipeline._build_two_candidate_cif()[0])
        block = doc.sole_block()
        atoms = block.get_mmcif_category("_atom_site.", raw=True)
        i = next(i for i, name in enumerate(atoms["label_atom_id"]) if name == "CA")
        for values in atoms.values():
            values.append(values[i])
        for key in ("label_asym_id", "auth_asym_id"):
            atoms[key][-1] = "Q"
        atoms["id"][-1] = str(len(atoms["id"]))
        atoms["Cartn_z"][-1] = "50"
        block.set_mmcif_category("_atom_site.", atoms, raw=True)
        original = doc.as_string()
        atoms["Cartn_z"][-1] = "60"
        block.set_mmcif_category("_atom_site.", atoms, raw=True)
        result = self.exercise(original, doc.as_string())
        self.assertEqual((result["formal"]["affects_promotion"], result["promoted"]), (True, ["AS"]))

    def test_bound_representative_and_unselected_observations(self):
        original = two_models(pipeline._build_two_candidate_cif()[0])
        measured = []
        for model in (1, 2):
            first = parse_mmcif_text(original, model_id=model).chain("P").residues[0]
            measured.append(math.dist(first.atoms["CA"].coord, first.atoms["C"].coord))
        self.assertGreater(measured[1], measured[0])
        for selection, affects in [(1, True), (2, False)]:
            with self.subTest(selection=selection):
                doc = gemmi.cif.read_string(original)
                block = doc.sole_block()
                block.set_pair("_pdbx_nmr_representative.conformer_id", str(selection))
                atoms = block.get_mmcif_category("_atom_site.", raw=True)
                for i, model in enumerate(atoms["pdbx_PDB_model_num"]):
                    if model == "2":
                        atoms["Cartn_z"][i] = str(float(atoms["Cartn_z"][i])+3)
                block.set_mmcif_category("_atom_site.", atoms, raw=True)
                result = self.exercise(original, doc.as_string())
                self.assertEqual(result["formal"]["affects_promotion"], affects)
                self.assertEqual(result["promoted"], ["AS"] if affects else ["AG", "AS"])
        changed = original.replace("_pdbx_nmr_representative.conformer_id 1",
                                   "_pdbx_nmr_representative.conformer_id 2")
        self.assertNotEqual(original, changed)
        result = self.exercise(original, changed)
        self.assertFalse(result["formal"]["affects_promotion"])
        self.assertEqual(result["formal"]["conformer_relation"], "new_conformer")


class StructuralOperators(unittest.TestCase):
    def test_crystal_operator_bind_worker_settle_export_and_consume(self):
        from tests import test_resolved_project_closure as archive
        old = archive.fixture.criteria
        def with_connection(*args, **kwargs):
            criteria = old(*args, **kwargs)
            criteria["dimensions"]["geometry"]["require_struct_conn"] = True
            return criteria

        for code, state in [("1_555", "MET"), ("1", "MET"), ("2_555", "UNASSESSED")]:
            with self.subTest(code=code):
                def link(c):
                    c["ptnr1_symmetry"], c["ptnr2_symmetry"] = [code], [code]
                text = structural.fixture(links=link, crystal=True)
                text += "\nloop_\n_space_group_symop.id\n_space_group_symop.operation_xyz\n1 x,y,z\n"
                with patch.object(archive.fixture, "criteria", with_connection), \
                     patch.object(archive, "pair_coordinates", return_value=text):
                    receipt = archive.experiment()
                self.assertEqual((receipt["physical"]["bond_length_angstrom"], receipt["brief"]["status"],
                                  receipt["row"]["status"], bool(receipt["promotable"]), receipt["consume"]["eligible"]),
                                 (1.33, state, state, state=="MET", state=="MET"))

    def test_symmetry_operations_determine_instance(self):
        for first, second, expected in [
            ("8_555","3_655","PASS"), ("8_555","3_555","FAIL"), ("99_555","99_555","UNASSESSED"),
        ]:
            with self.subTest(first=first, second=second):
                def link(c):
                    c["ptnr1_symmetry"], c["ptnr2_symmetry"] = [first], [second]
                doc = gemmi.cif.read_string(structural.fixture(links=link, crystal=True))
                block = doc.sole_block()
                block.set_mmcif_category("_space_group_symop.", {"id":["8","3"], "operation_xyz":["x+1,y,z","x,y,z"]})
                hit = structural.report(doc.as_string())
                self.assertEqual((hit["verdict"],hit["bond_length_angstrom"]), (expected,1.33))
                self.assertEqual(structural.report(doc.as_string(), require_struct_conn=False)["verdict"], "PASS")

    def test_shared_sites_and_selected_altloc_chemistry(self):
        for oxt_alt, expected in [("A","PASS"), ("B","FAIL"), (".","FAIL")]:
            with self.subTest(oxt_alt=oxt_alt):
                def atoms(a):
                    end = structural.idx(a,2,"C")
                    for key in a:
                        a[key].append(a[key][end])
                    a["label_atom_id"][-1] = "OXT"
                    a["type_symbol"][-1] = "O"
                    a["id"][-1] = "501"
                    a["label_alt_id"] = ["."]*(len(a["id"])-1)+[oxt_alt]
                def links(c):
                    c["pdbx_ptnr1_label_alt_id"] = ["B"]
                    c["pdbx_ptnr2_label_alt_id"] = ["B"]
                text = structural.fixture(atoms=atoms, links=links)
                with patch.object(structural.archive, "pair_coordinates", return_value=text):
                    observed = structural.archive.experiment()
                hit = observed["physical"]
                self.assertEqual((hit["bond_length_angstrom"], hit["verdict"]), (1.33, expected))
                self.assertEqual(hit["deposited_terminal_oxt_altlocs"], ["" if oxt_alt == "." else oxt_alt])
                self.assertEqual((observed["row"]["status"], bool(observed["promotable"])),
                                 ("MET", True) if expected == "PASS" else ("UNMET", False))

    def test_linear_termini_reach_the_settlement_receipt(self):
        from gx_core.artifacts import ArtifactService
        from gx_core.p0 import research_report, v6_decisions, v6_goal, v6_jobs, v6_native
        from gx_core.persistence import store
        from tests import test_v62_outputs as series
        from tests import test_v6_named_ports as ports
        from tests.test_v6_decisions import bind_native_fixture, branch, draft

        work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        db = self.enterContext(closing(store.open_store(work / "gx.db")))
        pkg = shutil.copytree(series.FIXTURE, work / "package")
        rules = pkg / "series.json"
        manifest = json.loads(rules.read_bytes())
        quantity = {"kind": "file:cif_structure", "required": True, "media_type": "chemical/x-cif",
                    "nature": "model_prediction", "source_roles": ["readings"]}
        outputs = ["three.cif", "four.cif"]
        manifest["manifest"]["outputs"] = [dict(quantity, name=item) for item in outputs]
        rules.write_text(json.dumps(manifest))

        def linear(length):
            doc = gemmi.cif.read_string(structural.fixture())
            block = doc.sole_block()
            block.find_mmcif_category("_struct_conn.").erase()
            source = block.get_mmcif_category("_atom_site.", raw=True)
            # Model a linear Gly chain; first and third residues superpose. An
            # optional distant fourth residue cannot change the collision.
            first = [i for i, ch in enumerate(source["label_asym_id"])
                     if ch == "P" and source["label_seq_id"][i] == "1"]
            atoms = {key: [] for key in source}
            for residue in range(1, length+1):
                for i in first:
                    for key, values in source.items():
                        atoms[key].append(values[i])
                    for key in ("label_seq_id", "auth_seq_id"):
                        atoms[key][-1] = str(residue)
                    atoms["id"][-1] = str(len(atoms["id"]))
                    if residue in (2, 4):
                        atoms["Cartn_x"][-1] = str(float(atoms["Cartn_x"][-1])+10*residue)
            block.set_mmcif_category("_atom_site.", atoms, raw=True)
            return doc.as_string()

        payloads = {name: linear(n) for name, n in zip(outputs, [3, 4])}
        (pkg / "measure.py").write_text(
            "from pathlib import Path\nimport sys\n" +
            "\n".join(f"(Path(sys.argv[-1])/{name!r}).write_text({data!r})" for name, data in payloads.items()))
        self.enterContext(patch.object(series, "FIXTURE", pkg))
        self.run, ref = series.start_series_goal(self, db, work)
        node = dict(op="add_node", node="local:probe", branch="local:sample", capability=series.METHOD,
                    inputs=[ref], parameters={}, depends_on=[], question="Inspect the deposited linear chains.")
        call = v6_decisions.adopt(db, **bind_native_fixture(db,self.run,work), decision=draft({**branch(), "budget_limits": {"cpu_seconds": 60, "job_submissions": 1}},node))
        nid = call["aliases"]["local:probe"]
        settled = ports.NamedOutputs.settle(self, [nid], db)[nid]
        self.assertEqual(settled["status"], "SUCCEEDED")
        receipt, = db.execute("SELECT receipt_artifact_ref FROM p0_sci_verification_receipts WHERE job_id=?",
                              (settled["job_id"],)).fetchone()
        rows = ArtifactService(db).read_json(receipt)["layer3_coordinate_recomputation"]["structures"]
        self.assertEqual(len(rows), 2)
        values = []
        for item in rows:
            self.assertEqual((item["resolved_chemistry"], item["cyclic_required"]), ("linear",False))
            clashes = item["clashes_and_hotspots"]
            self.assertEqual((clashes["backbone_clash_status"],clashes["all_atom_clash_status"]), ("FAIL","FAIL"))
            values.append(clashes["intra_ring_backbone_clash_count"])
        self.assertGreater(values[0], 0)
        self.assertEqual(values[0], values[1])
        v6_goal.ensure_task(db, self.run)
        close = v6_native._close_decision({"conclusion":"Report the observed collisions.", "evidence_refs":[ref],
                                           "stop_reason":"SCIENTIFIC_COMPLETION"})
        v6_decisions.adopt(db, **bind_native_fixture(db,self.run,work), decision=close)
        v6_jobs.advance(db,self.run)
        path = Path(research_report.export(db,self.run,work,{})["result"])
        self.assertEqual(json.loads(path.read_bytes())["goal_status"], "CLOSED")

    def test_terminal_clash_requires_a_covalent_neighbour(self):
        from tests.test_resolved_project_closure import pair_coordinates
        text = pair_coordinates(triplet=True)
        linear = text.split("loop_\n_struct_conn")[0]
        for cif, include in [(linear,True),(text,False)]:
            with self.subTest(linked=not include):
                hit = check_clashes_and_hotspots(parse_mmcif_text(cif),ligand_chain_id="P")
                self.assertEqual(any(p["res_a"].startswith("P:1:") and p["res_b"].startswith("P:3:")
                                     for p in hit["intra_ring_clashes"]), include)
