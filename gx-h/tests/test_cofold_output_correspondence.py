"""CPU release controls at the Protenix CLI and AF2 predictor output boundaries."""
import contextlib
import hashlib
import importlib.util
import io
import json
import shutil
import subprocess
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import Mock, patch


HARNESS = Path(__file__).resolve().parents[1]
PLUGINS = HARNESS / "plugins/installed"
TARGET = [(10., 0., 0.), (4., 6., 0.), (4., 0., 6.), (1., 2., 3.)]
SEQUENCE = "AGSTAGST"
COMPONENT = dict(A="ALA", G="GLY", S="SER", T="THR")
ATOMS = ["N", "CA", "C", "O"]


def structure(path, *, missing=(), substitution=False, reverse=False):
    """Write an eight-residue neutral test polymer and four target anchors."""
    fields = ("group_PDB id type_symbol label_atom_id label_comp_id label_asym_id "
              "label_entity_id label_seq_id auth_asym_id auth_seq_id Cartn_x Cartn_y Cartn_z "
              "occupancy B_iso_or_equiv")
    lines = ["data_control", "loop_"] + ["_atom_site." + f for f in fields.split()]
    chains = ["P", "A"] if reverse else ["A", "P"]
    for chain in chains:
        sequence = ("AAAA" if chain == "A" else "ASSTAGST" if substitution else SEQUENCE)
        for i, aa in enumerate(sequence, 1):
            xyz = TARGET[i-1] if chain == "A" else (3.785*i, 10., 5.)
            for j, atom in enumerate(ATOMS):
                if chain == "P" and atom == "CA" and i in missing:
                    continue
                x, y, z = xyz
                row = ("ATOM", len(lines), atom[0], atom, COMPONENT[aa], chain, 1 if chain == "A" else 2,
                       i, chain, i, x + .2*j, y + .1*j, z, 1., 80.)
                lines.append(" ".join(map(str, row)))
    path.write_text("\n".join(lines) + "\n")


def worker(package, version):
    entry, = (PLUGINS / package / version / "job-scripts").glob("*.py")
    spec = importlib.util.spec_from_file_location("gx_cpu_cofold_control", entry)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class OutputCorrespondence(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.work = Path(tmp.name)
        self.source = self.work / "submitted.cif"
        self.model = self.work / "observed.cif"
        structure(self.source, missing=(2,))
        self.target = self.work / "target.json"
        spec = json.loads((HARNESS / "tests/fixtures/phase1_portable/6eqe/target-spec.json").read_bytes())
        spec.update(hotspot_residues=[], forbidden_residues=[], numbering=[])
        spec["entities"][0]["sequence"] = "AAAA"
        spec["design_constraints"]["chemistry"] = "linear"
        self.target.write_text(json.dumps(spec))
        self.parent = self.work / "parent-cohort.json"
        item = dict(candidate_id="neutral-reference", member_id="neutral-reference", sequence=SEQUENCE,
                    length=len(SEQUENCE), chemistry="linear", canonical_entity_key="linear:" + SEQUENCE,
                    structure={"artifact_ref": self.source.name, "format": "mmcif",
                               "sha256": hashlib.sha256(self.source.read_bytes()).hexdigest()})
        parent = dict(schema="gx.candidate_cohort/4", cohort_id="neutral-parent", target_id="target", candidates=[item])
        self.parent.write_text(json.dumps(parent))

    def common(self, out):
        return ["worker", "--target-spec", str(self.target), "--structure", str(self.source),
                "--evaluation-criteria", str(self.target), "--parent-cohort", str(self.parent),
                "--parent-member-id", "neutral-reference", "--mode", "complex", "--binder-chain", "P",
                "--cyclic", "false", "--hotspot-contact-cutoff", "4", "--forbidden-clearance-angstrom",
                "-1", "--out", str(out)]

    def run_worker(self, module, predictor, out, mismatch):
        if mismatch:
            with self.assertRaises(module.ParentRequestMismatch) as failure:
                module.main()
            predictor.assert_not_called()
            receipt = json.loads((out / "parent-request-preflight.json").read_bytes())
            self.assertEqual(receipt["reason"], str(failure.exception))
            return receipt
        self.assertEqual(module.main(), 0)
        predictor.assert_called_once()
        return self.documents(out)

    def protenix(self, version="1.3.3", *, mismatch=False):
        module = worker("org.gx.model-protenix", version)
        out = self.work / getattr(self, "case", "") / "ptx-output"
        weights = self.work / "weights.pt"
        weights.touch()
        (self.work / "protenix").touch()
        for cache in module.CACHES:
            file = self.work / cache
            file.parent.mkdir(parents=True, exist_ok=True)
            file.touch()

        def replay(command, **kwargs):
            request, = json.loads(Path(command[command.index("-i")+1]).read_bytes())
            self.assertEqual(request["sequences"][-1]["proteinChain"]["sequence"], SEQUENCE)
            directory = Path(command[command.index("-o")+1])
            directory.mkdir()
            name = request["name"]
            shutil.copyfile(self.model, directory / f"{name}_sample_0.cif")
            (directory / f"{name}_summary_confidence_sample_0.json").write_text('{"iptm":0.81,"ptm":0.82}')
            return subprocess.CompletedProcess(command, 0)

        argv = self.common(out) + ["--target-msa", str(self.target), "--weights", str(weights),
                                   "--common", str(self.work), "--seeds", "1", "--cycle", "1",
                                   "--step", "1", "--samples", "1"]
        with (patch.object(sys, "argv", argv), patch.object(sys, "executable", str(self.work/"python")),
              patch.object(module, "WEIGHTS_BYTES", 0), patch.object(module, "WEIGHTS_SHA256", hashlib.sha256(b"").hexdigest()),
              patch.object(module.subprocess, "run", side_effect=replay) as predictor, contextlib.redirect_stdout(io.StringIO())):
            return self.run_worker(module, predictor, out, mismatch)

    def af2(self, version="1.0.2", *, mismatch=False):
        import numpy as np

        module = worker("org.gx.model-af2-macrocycle", version)
        observed, _, _ = module.parse_structure(self.model)
        rows = observed["A"] + observed["P"]
        length = len(rows)
        coords = np.array([[r["atoms"].get(a, (0,0,0)) for a in ATOMS] for r in rows])
        mask = np.array([[int(a in r["atoms"]) for a in ATOMS] for r in rows])
        aa = list(COMPONENT)
        aux = dict(atom_positions=[coords], atom_mask=[mask], aatype=[[aa.index(r["aa1"]) for r in rows]],
                   plddt=[[.80]*length], pae=[np.ones((length,length))], ptm=[.82], i_ptm=[.81])
        aux = {k: np.asarray(v) for k,v in aux.items()}
        model = types.SimpleNamespace(_target_len=len(TARGET), _inputs={"residue_index":np.arange(length)},
                                      _model_names=["model_1_multimer_v3"], prep_inputs=lambda **kw: None,
                                      predict=Mock(return_value={"all":aux}))
        fake = {"jax": types.SimpleNamespace(__version__="cpu-fixture", devices=lambda: []),
                "colabdesign": types.SimpleNamespace(mk_af_model=lambda **kw:model),
                "colabdesign.af.alphafold.common": types.SimpleNamespace(residue_constants=types.SimpleNamespace(
                    restypes=aa, restype_1to3=COMPONENT, atom_types=ATOMS))}
        out = self.work / getattr(self, "case", "") / "af2-output"
        (self.work/"params").mkdir(exist_ok=True)
        argv = self.common(out) + ["--data-dir", str(self.work), "--weight-profile", "auto", "--num-models", "1",
                                   "--num-recycles", "1", "--seed", "1", "--strict-holdout", "false",
                                   "--circular-shift-check", "false"]
        with (patch.object(sys, "argv", argv), patch.dict(sys.modules, fake), patch.object(module, "install_jax_wraps_shim"),
              patch.object(module, "verify_af2_weights", return_value=[]), contextlib.redirect_stdout(io.StringIO())):
            result = self.run_worker(module, model.predict, out, mismatch)
            if not mismatch:
                self.assertEqual(model.predict.call_args.kwargs["seq"], SEQUENCE)
            return result

    def documents(self, out):
        candidate, = json.loads((out/"candidate-cohort.json").read_bytes())["candidates"]
        report = json.loads((out/"interface-metrics.json").read_bytes())
        self.assertEqual(candidate["raw_measurements"], report["raw_measurements"])
        return candidate, report

    def assert_parent_preflight(self, run, version, request_source):
        # V1 cohort binds the same member by candidate_id and the original structure SHA.
        # Keep that structure and the method inputs fixed for the positive/negative pair.
        structure(self.model, missing=(7,))
        parent = json.loads(self.parent.read_bytes())
        parent["schema"] = "gx.candidate_cohort/1"
        candidate, = parent["candidates"]
        candidate.pop("member_id")
        self.parent.write_text(json.dumps(parent))
        self.case = "match"
        _, matched = run(version)
        self.assertEqual(matched["chemical_identity"]["parent_request_identity"]["status"], "MATCH")
        candidate["sequence"] = "ASSTAGST"
        candidate["canonical_entity_key"] = "linear:ASSTAGST"
        self.parent.write_text(json.dumps(parent))
        self.case = "mismatch"
        receipt = run(version, mismatch=True)
        self.assertEqual(receipt["status"], "MISMATCH")
        self.assertEqual(receipt["parent_cohort_artifact_ref"], self.parent.name)
        self.assertEqual(receipt["parent_cohort_sha256"], hashlib.sha256(self.parent.read_bytes()).hexdigest())
        self.assertEqual(receipt["coordinate_sha256"], hashlib.sha256(self.source.read_bytes()).hexdigest())
        self.assertEqual(receipt["request_source"], request_source)
        declared, = receipt["declarations"]
        self.assertEqual(declared["member_id"], candidate["candidate_id"])
        self.assertEqual(declared["declared_sequences"], [candidate["sequence"]])
        self.assertEqual(receipt["submitted_sequence"], SEQUENCE)

        # A different original object can be evaluated as a derived candidate. The parent
        # fixture from the other molecule cannot turn it into a failed identity recheck.
        alt = self.work / "other.cif"
        structure(alt, substitution=True)
        candidate["structure"].update(sha256=hashlib.sha256(alt.read_bytes()).hexdigest(), artifact_ref=alt.name)
        self.parent.write_text(json.dumps(parent))
        self.case = "derived"
        evaluated, derived = run(version)
        self.assertEqual(derived["chemical_identity"]["parent_request_identity"]["scope"], "request_only")
        self.assertEqual(evaluated["evaluation_lineage"]["parent_match_type"], "standalone")

        candidate["structure"].update(sha256=receipt["coordinate_sha256"], artifact_ref=self.source.name)
        del candidate["sequence"], candidate["canonical_entity_key"]
        self.parent.write_text(json.dumps(parent))
        self.case = "uncertain"
        _, uncertain = run(version)
        self.assertEqual(uncertain["chemical_identity"]["parent_request_identity"]["status"], "UNASSESSED")
        self.parent = self.target  # Ordinary two-input plugin calls bind TargetSpec as this placeholder.
        self.case = "standalone"
        _, standalone = run(version)
        self.assertIsNone(standalone["chemical_identity"]["parent_request_identity"]["parent_cohort_sha256"])
        return receipt

    def test_protenix_parent_preflight_at_prediction_subprocess(self):
        receipt = self.assert_parent_preflight(self.protenix, "1.3.4", "request.json#/0/sequences/1/proteinChain/sequence")
        submitted = (self.work / "mismatch/ptx-output/request.json").read_bytes()
        self.assertEqual(hashlib.sha256(submitted).hexdigest(), receipt["serialized_request_sha256"])
        self.assertEqual(json.loads(submitted)[0]["sequences"][1]["proteinChain"]["sequence"], SEQUENCE)

    @unittest.skipUnless(importlib.util.find_spec("biotite"), "Run in the AF2 CPU environment")
    def test_af2_parent_preflight_at_predict(self):
        self.assert_parent_preflight(self.af2, "1.0.3", f"af.predict(seq), {self.source.name} chain P")

    def assert_paired_metrics(self, run):
        structure(self.model, missing=(7,))
        cand, _ = run()
        raw = cand["raw_measurements"]
        self.assertEqual(raw["binder_ca_paired_count"], 6)
        self.assertEqual(raw["target_ca_paired_count"], 4)
        self.assertAlmostEqual(raw["complex_binder_pose_rmsd_angstrom"], 0., places=5)
        self.assertAlmostEqual(raw["binder_backbone_rmsd_angstrom"], 0., places=5)
        structure(self.model, missing=range(3,9))
        cand, _ = run()
        raw = cand["raw_measurements"]
        self.assertEqual(raw["binder_ca_paired_count"], 1)
        self.assertIsNone(raw["complex_binder_pose_rmsd_angstrom"])
        self.assertIsNone(raw["binder_backbone_rmsd_angstrom"])
        self.assertIn(.81, raw.values())

    def test_ambiguous_entity_and_unknown_author_numbers_are_not_paired(self):
        # Import through the actual worker, as in the isolated scientific environment.
        module = worker("org.gx.model-protenix", "1.3.3")
        requested = {"A": "A", "P": "G"}
        observed = {"P": [{"label_entity_id": "1", "aa1": "A"}],
                    "X": [{"label_entity_id": None, "aa1": "G"}]}
        self.assertEqual(module.protenix_output_chains(observed, requested), {"A": "P", "P": "X"})
        observed["A"] = [{"label_entity_id": "1", "aa1": "A"}]
        self.assertEqual(module.protenix_output_chains(observed, requested), {})
        unnumbered = [{"auth_seq_id": None, "comp_id": "GLY", "atoms": {"CA": (1., 2., 3.)}}]
        self.assertEqual(module.paired_ca(unnumbered, unnumbered, numbering="author"), ([], []))
        unnumbered[0].update(auth_seq_id=3, atoms={"CA": (1., float("nan"), 3.)})
        self.assertEqual(module.paired_ca(unnumbered, unnumbered, numbering="author"), ([], []))

    def assert_observed_identity(self, run):
        structure(self.model, substitution=True, reverse=True)
        candidate, report = run()
        identity = report["chemical_identity"]
        self.assertEqual(identity["parent_request_identity"]["status"], "MATCH")
        self.assertFalse(identity["confirmed"])
        self.assertEqual(identity["model_output_identity"]["status"], "MISMATCH")
        self.assertEqual(identity["model_output_identity"]["structure_sha256"], candidate["evaluation_lineage"]["raw_structure_sha256"])
        self.assertEqual(candidate["sequence"], "ASSTAGST")
        self.assertEqual(candidate["canonical_entity_key"], "linear:ASSTAGST")
        self.assertEqual(candidate["evaluation_lineage"]["parent_match_type"], "standalone")
        self.assertIsNone(candidate["raw_measurements"]["complex_binder_pose_rmsd_angstrom"])

        lineage = candidate["evaluation_lineage"]
        self.assertEqual(candidate["member_id"], lineage["member_id"])
        self.assertEqual(candidate["canonical_entity_key"], lineage["canonical_entity_key"])
        self.assertEqual(lineage["conformer_structure_sha256"], lineage["raw_structure_sha256"])
        self.assertEqual(lineage["input_structure_sha256"], hashlib.sha256(self.source.read_bytes()).hexdigest())
        self.assertEqual(candidate["verdicts"]["overall_verdict"], "INSUFFICIENT_EVIDENCE")
        self.assertFalse(candidate["verdicts"]["passed_all"])
        self.assertEqual(candidate["raw_measurements"]["chemical_identity_confirmed_flag"], 0.)
        self.assertIn(.81, candidate["raw_measurements"].values())

    def test_protenix_reports_observed_identity_and_scope(self):
        self.assert_observed_identity(self.protenix)

    @unittest.skipUnless(importlib.util.find_spec("biotite"), "Run in the AF2 CPU environment")
    def test_af2_reports_observed_identity_and_scope(self):
        self.assert_observed_identity(self.af2)

    def test_protenix_pose_uses_common_positions(self):
        self.assert_paired_metrics(self.protenix)

    @unittest.skipUnless(importlib.util.find_spec("biotite"), "Run in the AF2 CPU environment")
    def test_af2_pose_uses_common_positions(self):
        self.assert_paired_metrics(self.af2)


if __name__ == "__main__":
    unittest.main()
