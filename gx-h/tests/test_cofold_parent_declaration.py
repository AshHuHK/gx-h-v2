"""Independent parent sequence, physical conformer and standalone request controls."""
import hashlib
import importlib.util
import json
from pathlib import Path
import sys
import unittest

HARNESS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HARNESS / "gx_libs"))
from gx_struct_math.parent_request import assess_parent_request

FIX = HARNESS / "tests/fixtures/phase1_portable/6eqe/rfd4"
ROUTES = (("org.gx.model-protenix", "1.3.2"), ("org.gx.model-af2-macrocycle", "1.0.1"))


class ParentRequestIdentity(unittest.TestCase):
    def setUp(self):
        original = (FIX / "candidate-cohort.json").read_bytes()
        self.cohort = json.loads(original)
        self.sha = hashlib.sha256(original).hexdigest()
        self.candidate = next(c for c in self.cohort["candidates"] if c["length"] == 12)
        self.file = FIX / self.candidate["structure"]["artifact_ref"]
        self.coordinate = hashlib.sha256(self.file.read_bytes()).hexdigest()
        self.submitted = self.candidate["sequence"]
        self.mid = self.candidate["member_id"]
        self.key = self.candidate["canonical_entity_key"]

    def assess(self, parent=None, member=None):
        return assess_parent_request(self.cohort if parent is None else parent, "parent.json",
                                     self.sha if parent != {} else None, self.coordinate,
                                     self.mid if member is None else member, "standalone",
                                     self.key, self.submitted, cyclic=True)

    def test_explicit_declaration_and_cyclic_rotation_are_independent_of_key(self):
        lineage, audit = self.assess()
        self.assertEqual(lineage["parent_match_type"], "exact_structure_sha256")
        self.assertEqual(audit["status"], "MATCH")
        self.candidate["sequence"] = self.submitted[1:] + self.submitted[0]
        self.assertEqual(self.assess()[1]["status"], "MATCH_CYCLIC_ROTATION")
        self.candidate["sequence"] = "A" * len(self.submitted)
        lineage, audit = self.assess()
        self.assertEqual(audit["status"], "MISMATCH")
        self.assertEqual(audit["declarations"][0]["declared_sequences"], [self.candidate["sequence"]])
        self.assertEqual(lineage["parent_match_type"], "standalone")
        self.assertNotEqual(lineage["member_id"], self.mid)

    def test_shared_backbone_order_and_optional_parent(self):
        other = json.loads(json.dumps(self.candidate))
        other["sequence"] = "A" * len(self.submitted)
        other["member_id"] = other["conformer_members"][0]["member_id"] = "different-candidate"
        self.cohort["candidates"] = [self.candidate, other]
        for _ in range(2):
            self.assertEqual(self.assess()[1]["status"], "MATCH")
            self.assertEqual(self.assess(member="different-candidate")[1]["status"], "MISMATCH")
            self.assertEqual(self.assess(member="")[1]["status"], "UNASSESSED")
            self.cohort["candidates"].reverse()
        lineage, audit = self.assess(parent={})
        self.assertEqual((lineage["parent_match_type"], audit["scope"]), ("standalone", "request_only"))
        self.assertEqual(audit["status"], "UNASSESSED")

    def test_optional_protenix_port_preserves_msa_and_binds_explicit_cohorts(self):
        from unittest.mock import Mock

        path = HARNESS / "plugins/installed/org.gx.model-protenix/1.3.2"
        spec = importlib.util.spec_from_file_location("protenix_binder", path / "plugin.py")
        provider = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(provider)
        params = json.loads(next((path / "methods").glob("*.json")).read_bytes())["manifest"]["parameter_defaults"]
        inputs = ["structure", "target", "criteria"]
        for ref, kind, mime, raw, expected in (
            ("cohort", "gx_candidate_cohort", "application/json", None, "parent_cohort"),
            ("unnamed", "material", "application/octet-stream", self.cohort, "parent_cohort"),
            ("msa", "material", "application/json", {"schema": "gx.target_msa/1"}, "target_msa"),
            ("a3m", "material", "text/plain", None, "target_msa"),
            ("unknown", "material", "application/octet-stream", ValueError(), "target_msa"),
        ):
            with self.subTest(ref=ref):
                ctx = Mock()
                ctx.describe.return_value = {"kind": kind, "media_type": mime}
                ctx.read_json.side_effect = raw if isinstance(raw, Exception) else None
                ctx.read_json.return_value = raw
                ports, _ = provider.bind(ctx, provider.METHOD, inputs + [ref], params)
                self.assertEqual(ports[expected], ref)
                self.assertEqual(ports["parent_cohort" if expected == "target_msa" else "target_msa"], "target")
        for refs, expected in ((inputs[:2], ("target", "target")), (inputs + ["msa", "parent"], ("msa", "parent"))):
            ports, _ = provider.bind(None, provider.METHOD, refs, params)
            self.assertEqual((ports["target_msa"], ports["parent_cohort"]), expected)

    def test_model_entries_read_all_independently_declared_residues(self):
        for plugin, version in ROUTES:
            folder = HARNESS / "plugins/installed" / plugin / version
            method = json.loads(next((folder / "methods").glob("*.json")).read_bytes())
            entry = folder / method["entry_script"]
            spec = importlib.util.spec_from_file_location("gx_identity_test_module", entry)
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            for candidate in self.cohort["candidates"]:
                with self.subTest(plugin=plugin, length=candidate["length"]):
                    structure = FIX / candidate["structure"]["artifact_ref"]
                    chains, _, _ = module.parse_structure(structure)
                    self.assertEqual("".join(r["aa1"] for r in chains["P"]), candidate["sequence"])
                    self.assertEqual(sum("CA" in r["atoms"] for r in chains["P"]), candidate["length"])


class CofoldStructureWriting(unittest.TestCase):
    @staticmethod
    def entry(plugin, version):
        folder = HARNESS / "plugins/installed" / plugin / version
        p = next((folder / "job-scripts").glob("*.py"))
        spec = importlib.util.spec_from_file_location("gx_cofold_writer_test", p)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod

    @unittest.skipUnless(importlib.util.find_spec("biotite"), "Installed in the ColabDesign science environment")
    def test_receptor_pdb_round_trip_and_model_numbering(self):
        import tempfile
        import types
        from unittest.mock import patch
        import numpy as np
        from gx_struct_math import parse_structure_file, parse_structure_text

        module = self.entry("org.gx.model-af2-macrocycle", "1.0.1")
        with tempfile.TemporaryDirectory() as tmp:
            c = json.loads((FIX / "candidate-cohort.json").read_bytes())["candidates"][0]
            chains, _, _ = module.parse_structure(FIX / c["structure"]["artifact_ref"])
            source = chains["A"][:3]
            target = Path(tmp) / "target.pdb"
            mapping, indices = module.write_target_pdb_for_colabdesign(
                ["REC", "A"], {"REC": source, "A": chains["A"][3:4]}, target)
            reread = parse_structure_file(target).chain(mapping["REC"])
            self.assertNotEqual(mapping["REC"], mapping["A"])
            self.assertEqual(indices, [("REC", i) for i in range(3)] + [("A", 0)])
            self.assertEqual(reread.sequence, "".join(r["aa1"] for r in source))
            for residue, original in zip(reread.residues, source):
                np.testing.assert_allclose(residue.atoms["CA"].coord, original["atoms"]["CA"], atol=0.00051)

        mock_rc = types.SimpleNamespace(restypes="AG", restype_1to3={"A": "ALA", "G": "GLY"}, atom_types=["N", "CA"])
        af_common = types.ModuleType("colabdesign.af.alphafold.common")
        af_common.residue_constants = mock_rc
        positions = np.arange(12, dtype=float).reshape(2, 2, 3) + 0.125
        with patch.dict(sys.modules, {"colabdesign.af.alphafold.common": af_common}):
            text, chains = module.atom37_to_mmcif(
                positions, np.array([[1, 1], [0, 1]]), [0, 1], [0.8, 0.9],
                [("REC", 0, 1, [{"auth_seq_id": -1, "ins_code": "B"}]), ("P", 1, 2, None)], "bound_complex")
        returned = parse_structure_text(text)
        self.assertEqual((returned.chain("REC").sequence, returned.chain("P").sequence), ("A", "G"))
        receptor, = returned.chain("REC").residues
        self.assertEqual((receptor.auth_seq_id, receptor.label_seq_id, receptor.ins_code), (-1, 1, "B"))
        ligand, = returned.chain("P").residues
        self.assertEqual(set(ligand.atoms), {"CA"})
        self.assertEqual(ligand.atoms["CA"].bfactor, 90)
        self.assertEqual(ligand.atoms["CA"].coord, chains["P"][0]["atoms"]["CA"])
        self.assertFalse(returned.struct_conns)

    @unittest.skipUnless(importlib.util.find_spec("gemmi"), "Installed in the Protenix science environment")
    def test_one_derived_connection_preserves_raw_rows_and_source(self):
        import gemmi

        module = self.entry("org.gx.model-protenix", "1.3.2")
        c = json.loads((FIX / "candidate-cohort.json").read_bytes())["candidates"][0]
        source = FIX / c["structure"]["artifact_ref"]
        original = source.read_text()
        chains, _, _ = module.parse_structure(source)
        ring = chains["P"]
        annotated = module.append_closure_struct_conn(original, ring[-1], "C", ring[0], "N", "covale", 1.331)
        raw = gemmi.cif.read_string(original).sole_block().get_mmcif_category("_struct_conn.")
        rows = gemmi.cif.read_string(annotated).sole_block().get_mmcif_category("_struct_conn.")
        self.assertTrue(raw["id"])
        for name, values in raw.items():
            self.assertEqual(rows[name][:-1], values)
        self.assertEqual(rows["id"][-1], module.GX_ANNOTATION_CONN_ID)
        self.assertEqual(rows["details"][-1], module.GX_ANNOTATION_MARKER)
        self.assertEqual(rows["ptnr1_auth_asym_id"][-1], "P")
        self.assertEqual(rows["ptnr2_auth_seq_id"][-1], str(ring[0]["auth_seq_id"]))
        self.assertIn(module.GX_ANNOTATION_COMMENT, annotated)
        self.assertEqual(source.read_text(), original)
