"""Coordinate, linkage and model identity at the public structural and settlement boundaries."""
import hashlib
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import gemmi

from gx_core.p0 import sci_verification as verify
from gx_struct_math import check_specified_closure, parse_mmcif_text
from tests import test_resolved_project_closure as archive


def fixture(*, atoms=None, links=None, crystal=False):
    doc = gemmi.cif.read_string(archive.pair_coordinates().replace("1.346 3 1", "1.33 3 1"))
    block = doc.sole_block()
    for cat, edit in [("_atom_site.", atoms), ("_struct_conn.", links)]:
        if edit:
            columns = block.get_mmcif_category(cat, raw=True)
            edit(columns)
            block.set_mmcif_category(cat, columns, raw=True)
    if crystal:
        block.set_pair("_symmetry.space_group_name_H-M", "'P 1'")
        for name in "abc":
            block.set_pair("_cell.length_"+name, "22")
        for name in ("alpha", "beta", "gamma"):
            block.set_pair("_cell.angle_"+name, "90")
    return doc.as_string()


def report(text, **kwargs):
    return check_specified_closure(parse_mmcif_text(text), "P", **kwargs)


def idx(a, seq, atom):
    return next(i for i, name in enumerate(a["label_atom_id"])
                if name == atom and a["label_seq_id"][i] == str(seq) and a["label_asym_id"][i] == "P")


class StructuralReading(unittest.TestCase):
    def test_case_and_unknown_coordinates(self):
        for placeholder in ("?", "."):
            def unknown(a):
                a["Cartn_x"][idx(a, 2, "C")] = placeholder
            hit = report(fixture(atoms=unknown))
            self.assertEqual((hit["bond_length_angstrom"], hit["verdict"]), (None, "UNASSESSED"))
        self.assertEqual(report(fixture().replace(".Cartn_x", ".cartn_x")), report(fixture()))

    def test_connection_name_and_details_have_no_scientific_weight(self):
        def rename(c):
            c["id"] = ["covale_gx1"]
            c["details"] = ["GX_DERIVED_CLOSURE_ANNOTATION"]
        for cif in (fixture(), fixture(links=rename)):
            self.assertEqual(report(cif)["matching_original_struct_conn_count"], 1)

    def test_mixed_namespaces_resolve_each_partner_independently(self):
        def mixed(c):
            c.pop("ptnr1_auth_asym_id")
            c.pop("ptnr1_auth_seq_id")
            c["ptnr1_label_asym_id"] = ["P"]
            c.pop("ptnr2_label_seq_id")
        self.assertEqual(report(fixture(links=mixed))["verdict"], "PASS")
        def wrong(c):
            mixed(c)
            c["ptnr1_label_asym_id"] = ["X"]
        self.assertEqual(report(fixture(links=wrong))["matching_struct_conn_count"], 0)

        def authored(a):
            a["auth_atom_id"] = a["label_atom_id"][:]
            a["auth_atom_id"][idx(a, 2, "C")] = "CTER"

        def author_only(c):
            mixed(c)
            c.pop("ptnr1_label_atom_id")
            c["ptnr1_auth_atom_id"] = ["CTER"]

        self.assertEqual(report(fixture(atoms=authored, links=author_only))["verdict"], "PASS")
        def conflict(c):
            author_only(c)
            c["ptnr1_label_atom_id"] = ["CA"]
        self.assertEqual(report(fixture(atoms=authored, links=conflict))["matching_struct_conn_count"], 0)

    def test_connected_alternate_coordinates(self):
        def two(a):
            end = idx(a, 2, "C")
            old = {k:v[end] for k,v in a.items()}
            for k,v in a.items():
                v.append(old[k])
            a["label_alt_id"] = ["."] * len(a["id"])
            a["label_alt_id"][end] = "A"
            a["label_alt_id"][-1] = "B"
            a["id"][-1] = "99"
            a["Cartn_x"][end] = "5"
        def select(c):
            c["pdbx_ptnr1_label_alt_id"] = ["B"]
        b = report(fixture(atoms=two, links=select))
        self.assertEqual((b["verdict"],b["bond_length_angstrom"]), ("PASS",1.33))

    def test_symmetry_and_distance_have_distinct_scopes(self):
        for crystal, code1, code2, verdict, count in [
            (True,"1_555","1_555","PASS",1), (True,"1_555","1_655","FAIL",0),
            (True,"1_555","?","UNASSESSED",0), (True,".",".","UNASSESSED",0),
            (False,".",".","PASS",1)]:
            with self.subTest(crystal=crystal, code1=code1, code2=code2):
                def images(c):
                    c["ptnr1_symmetry"], c["ptnr2_symmetry"] = [code1], [code2]
                text = fixture(links=images, crystal=crystal)
                r = report(text)
                self.assertEqual((r["verdict"],r["matching_struct_conn_count"],r["bond_length_angstrom"]),
                                 (verdict,count,1.33))
                self.assertEqual(report(text, require_struct_conn=False)["verdict"],"PASS")

    def test_disulfide_rigid_translation_and_retained_coincident_atoms(self):
        def disulfide(a, shift):
            for i,ch in enumerate(a["label_asym_id"]):
                if ch != "P":
                    continue
                a["label_comp_id"][i] = "CYS"
            for seq,x in [(1,0),(2,2.05)]:
                j = idx(a,seq,"CA")
                for k,v in a.items():
                    v.append(v[j])
                a["label_atom_id"][-1]="SG"
                a["type_symbol"][-1]="S"
                a["id"][-1]=str(len(a["id"]))
                for k,coord in zip(("Cartn_x","Cartn_y","Cartn_z"),(x,0,0)):
                    a[k][-1]=str(coord)
            a["Cartn_x"][:] = [str(float(x)+shift) for x in a["Cartn_x"]]
        for shift in (0,10):
            text = fixture(atoms=lambda a: disulfide(a,shift))
            res = report(text, chemistry="disulfide",require_struct_conn=False)
            self.assertEqual((res["verdict"],res["bond_length_angstrom"]),("PASS",2.05))
            self.assertIn("SG", parse_mmcif_text(text).chain("P").residues[0].atoms)

    def test_model_ensemble_is_invariant_under_block_order(self):
        for first, second in [(1,2),(2,1)]:
            def models(a):
                row = idx(a,2,"C")
                n = len(a["id"])
                for v in a.values():
                    v.extend(v[:])
                a["pdbx_PDB_model_num"] = [str(first)] * n + [str(second)] * n
                a["Cartn_x"][row if first==2 else n+row] = "4.0"
            text = fixture(atoms=models)
            observed = report(text)
            self.assertEqual(observed["verdict"], "UNASSESSED")
            self.assertEqual({m:r["verdict"] for m,r in observed["model_readings"].items()},
                             {"1":"PASS","2":"FAIL"})
            self.assertEqual(report(text, model_id="1")["bond_length_angstrom"], 1.33)
            self.assertEqual(report(text, model_id="2")["bond_length_angstrom"], 2.67)

    def test_pdb_models_include_conect_and_author_insertions(self):
        from gx_struct_math import parse_pdb_text
        atoms = ("ATOM      1  N   GLY P   1       1.330   3.000   1.000  1.00 20.00           N\n"
                 "ATOM      2  C   GLY P   1A      0.000   3.000   1.000  1.00 20.00           C\n")
        source = ("MODEL       2\n" + atoms.replace("1.330","4.000") + "ENDMDL\nMODEL       1\n"
                  + atoms + "ENDMDL\nCONECT    1    2\n")
        original = parse_pdb_text(source)
        options = dict(endpoint_a={"auth_seq_id":"1A", "atom":"C"}, endpoint_b={"auth_seq_id":1, "atom":"N"})
        all_models = check_specified_closure(original, "P", **options)
        self.assertEqual(all_models["verdict"], "UNASSESSED")
        for model, length, status in [("1", 1.33, "PASS"), ("2", 4.0, "FAIL")]:
            chosen = check_specified_closure(original, "P", model_id=model, **options)
            self.assertEqual((chosen["bond_length_angstrom"], chosen["matching_struct_conn_count"], chosen["verdict"]),
                             (length, 1, status))

    def test_annotation_provenance_uses_the_sealed_raw_pair(self):
        # Both published copies have exactly one intra-model edge. Only the sealed
        # pre-annotation coordinates prove whether that edge was deposited there.
        def rename(columns):
            columns["id"] = ["unmarked_bond"]

        annotated = fixture(links=rename)
        target = {"schema": "gx.target_spec/1", "target_id": "audit-fixture",
                  "entities": [{"role": "target", "chain": "A"}, {"role": "binder", "chain": "P"}],
                  "design_constraints": {"chemistry": "head_to_tail_amide"}}
        criteria = archive.fixture.criteria(1, False, direct=False)
        criteria["dimensions"]["geometry"].update(required=True, closure_required=True, require_struct_conn=True,
                                                   chemistry="head_to_tail_amide", bond_range_angstrom=[1.28, 1.38])
        for deposited in (False, True):
            with self.subTest(deposited=deposited), tempfile.TemporaryDirectory() as directory:
                raw = fixture() if deposited else fixture().split("loop_\n_struct_conn")[0]
                files = {}
                for name, body in (("original.cif", raw), ("published.cif", annotated)):
                    path = Path(directory) / name
                    path.write_text(body)
                    files[name] = path, hashlib.sha256(path.read_bytes()).hexdigest()
                raw_sha = files["original.cif"][1]
                published_sha = files["published.cif"][1]
                cohort = archive.fixture.cohort("GG", 1, None, "MET")
                candidate, = cohort["candidates"]
                candidate.update(sequence="GG", chemistry="head_to_tail_amide", structure={
                    "artifact_ref": "published.cif", "sha256": published_sha, "format": "mmcif"})
                candidate["evaluation_lineage"].update(raw_structure_sha256=raw_sha, annotated_structure_sha256=published_sha)
                candidate["topology_evidence"] = {"gx_added_annotation": {"appended": True},
                    "raw_model_connectivity": {"raw_structure_sha256": raw_sha, "annotated_structure_sha256": published_sha}}
                receipt = verify.verify_staged_job_outputs(conn=None, run_id="r", job_id="j", capability="fixture@1",
                    admission=None, staged_files=files, staged_docs={"cohort.json":cohort}, explicit_target_spec=target,
                    explicit_criteria=criteria)
                rows = receipt["layer3_coordinate_recomputation"]["structures"]
                reading = next(s["closure"] for s in rows if s["sha256"] == published_sha)
                self.assertEqual(reading["original_structure_sha256"], raw_sha)
                self.assertEqual((reading["matching_struct_conn_count"],reading["matching_original_struct_conn_count"]),
                                 (1,int(deposited)))
                self.assertEqual((reading["bond_length_angstrom"], reading["verdict"]),
                                 (1.33, "PASS" if deposited else "FAIL"))

    def test_unresolved_models_survive_formal_settlement(self):
        original = archive.pair_coordinates
        def ensemble(*args, **kwargs):
            doc = gemmi.cif.read_string(original(*args, **kwargs))
            block = doc.sole_block()
            atoms = block.get_mmcif_category("_atom_site.", raw=True)
            row = idx(atoms, 2, "C")
            n = len(atoms["id"])
            for col in atoms.values():
                col.extend(col[:])
            atoms["pdbx_PDB_model_num"] = ["1"]*n + ["2"]*n
            atoms["Cartn_x"][row+n] = "4.0"
            block.set_mmcif_category("_atom_site.", atoms, raw=True)
            return doc.as_string()
        with patch.object(archive, "pair_coordinates", ensemble):
            output = archive.experiment()
        self.assertEqual((output["brief"]["measured_state"], output["row"]["status"]), ("UNASSESSED","UNASSESSED"))
        self.assertFalse(output["promotable"])
        self.assertEqual({k:v["verdict"] for k,v in output["physical"]["model_readings"].items()},
                         {"1":"PASS","2":"FAIL"})

        # The frozen TargetSpec calls the model selector "structure.model". Both
        # runs bind the same original bytes and use the same actual worker contract.
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "models.cif"
            path.write_text(ensemble().replace("1.346 3 1", "1.33 3 1"))
            sha = hashlib.sha256(path.read_bytes()).hexdigest()
            cohort = archive.fixture.cohort("GG", 1, None, "MET")
            candidate, = cohort["candidates"]
            candidate.update(sequence="GG", chemistry="head_to_tail_amide",
                             structure={"artifact_ref": path.name, "sha256": sha, "format": "mmcif"})
            criteria = archive.fixture.criteria(1, False, direct=False)
            criteria["dimensions"]["geometry"].update(required=True, closure_required=True,
                                                       bond_range_angstrom=[1.28, 1.38])
            for model, length, state in [(1, 1.33, "PASS"), (2, 2.67, "FAIL")]:
                target = {"schema":"gx.target_spec/1", "target_id":"audit-fixture",
                          "entities":[{"role":"target", "chain":"A"}, {"role":"binder", "chain":"P"}],
                          "design_constraints":{"chemistry":"head_to_tail_amide"},
                          "structure":{"artifact_ref": path.name, "sha256":sha, "format":"mmcif", "model":model}}
                self.assertTrue(verify.validate_science_io_document(target)["valid"])
                receipt = verify.verify_staged_job_outputs(conn=None, run_id="r", job_id="j", capability="fixture@1",
                    admission=None, staged_files={path.name:(path, sha)}, staged_docs={"cohort.json":cohort},
                    explicit_target_spec=target, explicit_criteria=criteria)
                item, = receipt["layer3_coordinate_recomputation"]["structures"]
                self.assertEqual(item["model_selection"], {"source":"TargetSpec.structure.model", "model":model})
                self.assertEqual((item["closure"]["bond_length_angstrom"], item["closure"]["verdict"]), (length, state))

    def test_targetspec_binder_survives_short_unrelated_chain_and_reordering(self):
        original = archive.pair_coordinates

        def with_decoy(first, same_length):
            def add_q(*args, **kwargs):
                doc = gemmi.cif.read_string(original(*args, **kwargs))
                block = doc.sole_block()
                atoms = block.get_mmcif_category("_atom_site.", raw=True)
                indices = [i for i, chain in enumerate(atoms["label_asym_id"])
                           if chain == "P" and (same_length or atoms["label_seq_id"][i] == "1")]
                count = len(atoms["id"])
                for key, values in atoms.items():
                    decoy = [values[i] for i in indices]
                    if key in ("label_asym_id", "auth_asym_id"):
                        decoy = ["Q"] * len(decoy)
                    elif key == "id":
                        decoy = [str(count + i + 1) for i in range(len(decoy))]
                    elif key == "Cartn_z":
                        decoy = [str(10 + float(value)) for value in decoy]
                    atoms[key] = decoy + values if first else values + decoy
                block.set_mmcif_category("_atom_site.", atoms, raw=True)
                return doc.as_string()
            return add_q

        for first in (True, False):
            for same_length in (True, False):
                with self.subTest(Q_first=first, same_length=same_length):
                    with patch.object(archive, "pair_coordinates", with_decoy(first, same_length)):
                        output = archive.experiment()
                    self.assertEqual((output["physical"]["endpoint_a"]["auth_asym_id"],
                                      output["physical"]["verdict"], output["row"]["status"], output["verdict"]),
                                     ("P", "PASS", "MET", "PROMOTABLE"))
