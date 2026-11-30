"""A real GPU Job for AP.Novo, driven by the station rather than by hand.

Measured gap this closes. AP.Novo was proven to run on this host's H800 and to scaffold a
protein around upstream's kemp eliminase active site, but that run called the upstream
entrypoint directly. Before this case the suite held no Job receipt for it at all, and the
reason was not that nobody wrote one: the manifest declares
``resources.gpu.memory_mib = 16384`` and the station's ``gpu.max_self_memory_mib`` was 8192,
so ``jobs/limits.py`` refused it at admission on the declared number alone. The operator
removed that ceiling on 2026-11-30, which makes this case reachable.

The input is upstream's own benchmark, not one invented here:
``examples/kemp_eliminase/set1_tsa_top20_E_S_X_tsa-310.cif`` is 27 atoms and three residues --
a Glu/Ser dyad on chain A and the transition-state analogue 6NT on chain B -- and
``kemp_manifest.json`` supplies the motif string and the motif atoms, which are passed through
verbatim rather than derived here.

On the numbering, which is the one thing that fails silently. ``is_author_naming`` decides
whether the motif indices are author numbering or internal positions, and the plugin hardcodes
true. Upstream's own manifest for this input sets it **false**. That disagreement does not bite
on this material and the reason is checkable rather than hopeful: in this CIF ``auth_seq_id``
and ``label_seq_id`` are equal for both catalytic residues (GLU 1 and SER 2), so both readings
resolve to the same A1/A2. On an input where the two schemes diverge the hardcoded true would
place the catalytic residues elsewhere and the run would still succeed, so this case asserts
the motif landed rather than assuming it.
"""
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest

from acceptance.science_plugins import gpu_job_harness as H

PLUGIN = "org.gx.model-apnovo"
VERSION = "1.1.0"
METHOD = "apnovo-motif-scaffold@2"
ENV_ID = "alphaprotein_novo"
SCOPE = "generative_protein_design"

UPSTREAM = Path(H.SITE_ROOT or "/nonexistent") / \
    "GX-harness/external/scientific/alphaprotein-novo/examples/kemp_eliminase"
MATERIAL = UPSTREAM / "set1_tsa_top20_E_S_X_tsa-310.cif"
UPSTREAM_MANIFEST = UPSTREAM / "kemp_manifest.json"


def target_spec(path):
    """Upstream's kemp eliminase active site, with upstream's own motif declaration."""
    design = json.loads(UPSTREAM_MANIFEST.read_text(encoding="utf-8"))["designs"][0]
    path.write_text(json.dumps({
        "schema": "gx.target_spec/1", "target_id": "kemp-eliminase-upstream",
        "entities": [{"chain": "A", "role": "scaffold", "molecule": "protein"},
                     {"chain": "B", "role": "ligand", "molecule": "6NT"}],
        "design_constraints": {
            "chemistry": "linear",
            # The catalytic residues as they appear in the input file. Both numbering schemes
            # agree here, which is asserted separately below rather than trusted.
            "catalytic_site": [
                {"chain": "A", "residue_name": "GLU", "residue_number": 1},
                {"chain": "A", "residue_name": "SER", "residue_number": 2},
            ],
            # Verbatim from upstream's manifest, so the motif this case conditions on is the
            # one upstream benchmarks and not a restatement of it.
            "motif_str": design["motif_str"],
            "motif_atoms": design["motif_atoms"],
        },
        "screening": {"decision": "permitted", "owner": "acceptance-operator",
                      "basis": "upstream's published kemp eliminase benchmark site; a "
                               "model enzyme for a non-natural elimination, no controlled "
                               "agent and no pathogen-derived sequence"}}))
    return path


def numbering_schemes_agree(cif):
    """auth_seq_id == label_seq_id for the catalytic residues, read from the file itself."""
    lines = cif.read_text(encoding="utf-8").splitlines()
    fields, rows, inloop = [], [], False
    for line in lines:
        if line.startswith("_atom_site."):
            fields.append(line.strip().split(".", 1)[1])
            inloop = True
            continue
        if inloop:
            if not line.strip() or line.startswith(("#", "_", "loop_")):
                break
            rows.append(line.split())
    index = {name: position for position, name in enumerate(fields)}
    for needed in ("label_seq_id", "auth_seq_id", "label_comp_id", "auth_asym_id"):
        if needed not in index:
            return False, f"{cif.name} has no _atom_site.{needed}"
    disagreements = []
    for row in rows:
        label, auth = row[index["label_seq_id"]], row[index["auth_seq_id"]]
        if label == "." or auth == ".":       # the ligand carries no label_seq_id
            continue
        if label != auth:
            disagreements.append((row[index["auth_asym_id"]], row[index["label_comp_id"]],
                                  label, auth))
    return not disagreements, disagreements or "every polymer residue agrees"


class ApNovoGpuJob(unittest.TestCase):
    def test_the_station_leases_a_gpu_and_drives_apnovo(self):
        if not H.SITE_ROOT:
            self.skipTest("set GX_ASH_PROJ_ROOT so the station's scientific mounts resolve")
        for needed in (MATERIAL, UPSTREAM_MANIFEST):
            if not needed.is_file():
                self.skipTest(f"upstream benchmark material is absent: {needed}")

        # Asserted before the Job, because it is the premise under which the plugin's
        # hardcoded is_author_naming=True is safe for this input. If upstream ever ships a
        # version of this file whose schemes diverge, this fails here rather than producing a
        # scaffold with its catalytic residues in the wrong place.
        agree, why = numbering_schemes_agree(MATERIAL)
        self.assertTrue(agree, f"author and label numbering diverge in {MATERIAL.name}: {why}")

        with tempfile.TemporaryDirectory(dir=os.environ.get("GX_MPNN_JOB_WORK")) as scratch:
            work = Path(scratch)
            deployment = H.release(work)
            sys.path.insert(0, str(deployment))
            sys.path.insert(0, str(deployment / "gx-h"))

            granted, why_switch = H.switch_granted(deployment, SCOPE)
            if not granted:
                self.skipTest(f"no GPU grant to exercise: {why_switch}")
            # JAX, not torch: this environment has no torch at all, so the torch probe would
            # report no device and skip this case while the suite still said PASS.
            present, why_gpu = H.gpu_present(ENV_ID, H.JAX_PROBE)
            if not present:
                self.skipTest(f"no CUDA device the {ENV_ID} environment can see: {why_gpu}")

            common = dict(
                plugin=PLUGIN, version=VERSION, method=METHOD, env_id=ENV_ID,
                structure=MATERIAL,
                parameters={"num_designs": 1, "num_sampling_steps": 200, "seed_start": 0,
                            "seq_length_min": 120, "seq_length_max": 160},
                goal="Can a protein be scaffolded around this catalytic dyad with the dyad "
                     "still in place?",
                hypothesis="A scaffold of the requested length can carry this catalytic dyad.",
                alternative="The dyad cannot be scaffolded within the declared segments.",
                method_family="Motif-conditioned generative scaffolding",
                discriminating_observation="Whether the declared catalytic identities appear "
                                           "in the motif output with their own sidechains.")
            funded = H.drive(deployment, work, "funded",
                             target_spec_path=target_spec(work / "funded-target.json"),
                             gpu_minutes=30, gpu_jobs=2, **common)
            unfunded = H.drive(deployment, work, "unfunded",
                               target_spec_path=target_spec(work / "unfunded-target.json"),
                               gpu_minutes=0, gpu_jobs=0, **common)

        written = H.write_receipt("GX_APNOVO_GPU_RECEIPT",
                                  {"switch": why_switch, "device": why_gpu.strip(),
                                   "numbering_schemes_agree": {"agree": agree, "why": why},
                                   "funded": funded, "unfunded": unfunded})
        if written:
            print(f"receipt: {written}")

        # Funded: the station admitted it, leased the GPU, and the Job reached a terminal state.
        self.assertIsNone(funded.get("refused_at"), funded)
        self.assertEqual(funded.get("status"), "SUCCEEDED", funded)
        self.assertTrue(funded.get("job_id"), funded)
        self.assertEqual(funded.get("capability_id"), METHOD.split("@")[0], funded)
        self.assertEqual(funded.get("env_id"), ENV_ID, funded)

        # The reservation names the scope the manifest declares, so the switch was consulted
        # against something rather than merely being on.
        self.assertEqual((funded.get("gpu_reserved") or {}).get("scope"), SCOPE, funded)

        # The completion manifest ties the cohort back to the supplied structure by digest,
        # and the cohort is on disk where the method declared it.
        self.assertTrue(funded.get("input_digests_match"), funded)
        self.assertEqual(funded.get("completion_exit_code"), 0, funded)
        self.assertTrue(funded.get("cohort_files"), funded)

        # The station measured the GPU it leased rather than only promising it.
        measured = funded.get("measured") or {}
        self.assertIn("gpu", measured, funded)
        peak = (measured.get("gpu") or {}).get("peak_delta_mib")
        if peak is not None:
            self.assertLessEqual(int(peak), 63488, funded)
        self.assertGreater(measured.get("cpu_seconds") or 0, 0, funded)

        cohort = funded.get("cohort") or {}
        denominators = cohort.get("denominators") or {}
        self.assertGreaterEqual(denominators.get("generated", 0), 1, cohort)

        # The motif the spec declared is the motif that was conditioned on, taken from
        # upstream's manifest rather than restated here.
        upstream_design = json.loads(UPSTREAM_MANIFEST.read_text(encoding="utf-8"))["designs"][0]
        conditioning = cohort.get("conditioning_applied") or {}
        self.assertEqual(conditioning.get("motif_str"), upstream_design["motif_str"], cohort)
        self.assertEqual(conditioning.get("motif_atoms"), upstream_design["motif_atoms"], cohort)

        # And the result itself: at least one scaffold carries the declared catalytic
        # identities. A design whose motif did not land is counted in `rejected` by the
        # method, so asserting `passed` rather than `generated` is what makes this a result
        # and not a report that a process exited.
        self.assertGreaterEqual(denominators.get("passed", 0), 1,
                                {"cohort": cohort, "note": "a scaffold was written but no "
                                 "candidate carried the declared catalytic identities"})
        landed = [fact for fact in cohort.get("candidate_facts") or []
                  if (fact.get("motif_verification") or {}).get("motif_landed")]
        self.assertTrue(landed, cohort)
        self.assertEqual((landed[0]["motif_verification"] or {}).get("missing_identities") or {},
                         {}, landed[0])

        # And the scaffold is a file a consumer can open. Every other assertion above reads
        # the cohort, which is the method's own account of itself, so none of them can tell a
        # published structure from a path into a directory that was never declared as an
        # output. This case reliably exercises that -- it requires a candidate -- which is
        # why the equivalent assertion in the BindCraft case is only sometimes load bearing.
        self.assertEqual(funded.get("cohort_paths_unpublished"), [],
                         {"published": funded.get("published_output_names"),
                          "note": "the cohort names structures the Job did not publish, so "
                                  "mpnn-sequence-design and rosetta-interface-filter cannot "
                                  "consume them"})

        # Unfunded: the other direction. A Run with no GPU grant does not get a GPU Job, so
        # the reservation is enforced and not merely recorded.
        self.assertNotEqual(unfunded.get("status"), "SUCCEEDED", unfunded)


if __name__ == "__main__":
    unittest.main()
