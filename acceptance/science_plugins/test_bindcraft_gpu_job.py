"""A real GPU Job for BindCraft, driven by the station rather than by hand.

Measured gap this closes. BindCraft was proven to run on this host, but through the upstream
entrypoint, and the suite held no Job receipt for it. The reason it held none is specific: the
manifest declares ``resources.gpu.memory_mib = 16384`` and the station's
``gpu.max_self_memory_mib`` was 8192, so ``jobs/limits.py`` refused it at admission on the
declared number alone -- a refusal no test caught, because there was no Job-level test. The
operator removed that ceiling on 2026-11-30, which makes this case reachable.

The target is upstream's own example: ``example/PDL1.pdb``, chain A, hotspot residue 56, binder
length 65-150, with upstream's ``default_4stage_multimer`` preset and ``default_filters.json``
unmodified. Residue 56 is present in chain A's author numbering (18-132), checked below, so
unlike upstream's RFpeptides example this input needs no renumbering.

**This case does not require an accepted design, and that is deliberate.** A BindCraft campaign
draws a fresh seed and a fresh binder length per trajectory and reports
``randomness: {seed: null, pinned: false}`` itself, so its yield is a sample, not a property.
Measured on this host with identical settings: one run reached a terminal state in 853 s with
``accepted: 0`` stopping at the relaxed-trajectory cap, and another reached ``accepted: 2`` in
1264 s stopping at the accepted-design target. A case that demanded acceptance would be red on
the first outcome and green on the second for the same code, which is a flaky test dressed up
as a scientific result. What is asserted instead is that the station drives the campaign to a
terminal state and that the report it produces is internally consistent -- and where designs
were accepted, that they exist with their digests. The receipt carries whichever outcome
occurred, including ``bounded_by``.

The method's own words, kept because they bound what the receipt may be read to mean: "An
accepted design here is BindCraft's own verdict under its own filters, not an orthogonal
check."
"""
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest

from acceptance.science_plugins import gpu_job_harness as H

PLUGIN = "org.gx.model-bindcraft"
VERSION = "1.1.0"
METHOD = "bindcraft-binder-campaign@2"
ENV_ID = "BindCraft"
SCOPE = "generative_protein_design"

UPSTREAM = Path(H.SITE_ROOT or "/nonexistent") / "code/BindCraft"
MATERIAL = UPSTREAM / "example/PDL1.pdb"
UPSTREAM_TARGET = UPSTREAM / "settings_target/PDL1.json"
HOTSPOT = 56
TARGET_CHAIN = "A"

JOB_SCRIPT = (H.ROOT / "gx-h/plugins/installed" / PLUGIN / VERSION
              / "job-scripts/bindcraft_campaign.py")

# The one switch whose re-enabling is not a matter of taste. save_design_animations defaults
# to true upstream and renders the trajectory to MP4 through ffmpeg inside
# binder_hallucination; a failure there propagates and ends an otherwise healthy campaign
# after the structure has already been produced. Named explicitly so that shrinking the
# method's forced-off set cannot make this assertion weaker along with it.
MUST_BE_OFF = "save_design_animations"

BOUNDS = {"accepted-design target", "relaxed-trajectory cap", "the Job's wall clock"}


def forced_off_switches():
    """The switches the method forces off, read from the method rather than restated here.

    Restating them is how this assertion was first written and it was wrong: two of the four
    names came from the upstream preset's keys rather than from the method, so the test failed
    against a correct run. Reading the constant means the expectation tracks the method, and
    the separate MUST_BE_OFF assertion means it cannot track it all the way down to empty.
    """
    import ast

    tree = ast.parse(JOB_SCRIPT.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if not isinstance(node, ast.Assign):
            continue
        names = [t.id for t in node.targets if isinstance(t, ast.Name)]
        if "PLOTTING_OFF" not in names or not isinstance(node.value, ast.Dict):
            continue
        return {key.value for key in node.value.keys if isinstance(key, ast.Constant)}
    raise AssertionError(f"{JOB_SCRIPT.name} declares no PLOTTING_OFF dict to read")


def target_spec(path):
    """Upstream's PD-L1 example, with upstream's chain and hotspot."""
    path.write_text(json.dumps({
        "schema": "gx.target_spec/1", "target_id": "PDL1-upstream-example",
        "entities": [{"chain": TARGET_CHAIN, "role": "target", "molecule": "protein",
                      "description": "PD-L1, the only chain in upstream's example/PDL1.pdb"}],
        "hotspot_residues": [{"chain": TARGET_CHAIN, "residue_number": HOTSPOT,
                              "origin": "researcher_explicit",
                              "source": "upstream settings_target/PDL1.json "
                                        "target_hotspot_residues"}],
        "design_constraints": {"chemistry": "linear"},
        "screening": {"decision": "permitted", "owner": "acceptance-operator",
                      "basis": "PD-L1 is a published human immune checkpoint target and "
                               "upstream's own worked example; no controlled agent"}}))
    return path


def chain_residues(pdb, chain):
    """The residue numbers present in one chain, read from the file rather than assumed."""
    numbers = set()
    for line in pdb.read_text(encoding="utf-8", errors="replace").splitlines():
        if line.startswith("ATOM") and len(line) > 26 and line[21] == chain:
            try:
                numbers.add(int(line[22:26]))
            except ValueError:
                continue
    return numbers


class BindCraftGpuJob(unittest.TestCase):
    def test_the_station_leases_a_gpu_and_drives_bindcraft(self):
        if not H.SITE_ROOT:
            self.skipTest("set GX_ASH_PROJ_ROOT so the station's scientific mounts resolve")
        for needed in (MATERIAL, UPSTREAM_TARGET):
            if not needed.is_file():
                self.skipTest(f"upstream example material is absent: {needed}")

        # The hotspot is in the chain this case names, in the numbering BindCraft reads.
        # BindCraft's hotspot string carries no chain, so a number that is not in the target
        # chain would be applied to it silently.
        residues = chain_residues(MATERIAL, TARGET_CHAIN)
        self.assertIn(HOTSPOT, residues,
                      f"hotspot {HOTSPOT} is not in chain {TARGET_CHAIN} of {MATERIAL.name} "
                      f"(it holds {min(residues)}-{max(residues)})" if residues
                      else f"chain {TARGET_CHAIN} has no ATOM records")
        # And it is the hotspot upstream names for this target, not one chosen here.
        upstream_hotspots = json.loads(UPSTREAM_TARGET.read_text(encoding="utf-8")) \
            .get("target_hotspot_residues", "")
        self.assertIn(str(HOTSPOT), [part.strip() for part in str(upstream_hotspots).split(",")],
                      f"upstream names hotspots {upstream_hotspots!r}")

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
                parameters={"preset": "default_4stage_multimer", "filter_set": "default",
                            "binder_length_min": 65, "binder_length_max": 150,
                            "number_of_final_designs": 1, "max_trajectories": 1},
                goal="What binder backbones engage the named hotspot of this published "
                     "checkpoint target?",
                hypothesis="A binder can be hallucinated against this interface and survive "
                           "the published filters.",
                alternative="The interface admits no binder that passes those filters.",
                method_family="AF2 hallucination with MPNN redesign",
                discriminating_observation="How many trajectories relax, are redesigned, and "
                                           "pass upstream's own filter set.")
            funded = H.drive(deployment, work, "funded",
                             target_spec_path=target_spec(work / "funded-target.json"),
                             gpu_minutes=40, gpu_jobs=2, **common)
            unfunded = H.drive(deployment, work, "unfunded",
                               target_spec_path=target_spec(work / "unfunded-target.json"),
                               gpu_minutes=0, gpu_jobs=0, **common)

        written = H.write_receipt("GX_BINDCRAFT_GPU_RECEIPT",
                                  {"switch": why_switch, "device": why_gpu.strip(),
                                   "hotspot_in_chain": {
                                       "hotspot": HOTSPOT, "chain": TARGET_CHAIN,
                                       "chain_range": [min(residues), max(residues)],
                                       "upstream_declares": upstream_hotspots},
                                   "funded": funded, "unfunded": unfunded})
        if written:
            print(f"receipt: {written}")

        # Funded: the station admitted it, leased the GPU, and the Job reached a terminal state.
        self.assertIsNone(funded.get("refused_at"), funded)
        self.assertEqual(funded.get("status"), "SUCCEEDED", funded)
        self.assertTrue(funded.get("job_id"), funded)
        self.assertEqual(funded.get("capability_id"), METHOD.split("@")[0], funded)
        self.assertEqual(funded.get("env_id"), ENV_ID, funded)
        self.assertEqual((funded.get("gpu_reserved") or {}).get("scope"), SCOPE, funded)
        self.assertTrue(funded.get("input_digests_match"), funded)
        self.assertEqual(funded.get("completion_exit_code"), 0, funded)
        self.assertTrue(funded.get("cohort_files"), funded)

        measured = funded.get("measured") or {}
        self.assertIn("gpu", measured, funded)
        peak = (measured.get("gpu") or {}).get("peak_delta_mib")
        if peak is not None:
            self.assertLessEqual(int(peak), 63488, funded)
        self.assertGreater(measured.get("cpu_seconds") or 0, 0, funded)

        cohort = funded.get("cohort") or {}
        counts = cohort.get("denominators") or {}
        outcome = cohort.get("campaign_outcome") or {}

        # A campaign that never produced a trajectory structure is refused by the method
        # before any cohort is written, so reaching here means at least one was attempted.
        self.assertGreaterEqual(counts.get("trajectories_attempted", 0), 1, cohort)

        # Which bound stopped it is recorded, and it is one of the three the method defines.
        # An unrecognised value means the method's own accounting changed under this case.
        self.assertIn(outcome.get("bounded_by"), BOUNDS, cohort)

        # The counts are stages of one pipeline, so they cannot cross. These catch a class of
        # miscount that a single total would hide: a campaign cannot relax more trajectories
        # than it attempted, nor accept more designs than it redesigned.
        self.assertLessEqual(counts.get("trajectories_relaxed", 0),
                             counts.get("trajectories_attempted", 0), cohort)
        self.assertLessEqual(counts.get("accepted", 0), counts.get("mpnn_designs", 0), cohort)
        self.assertEqual(counts.get("accepted", 0), cohort.get("candidates"), cohort)

        # The conditioning that was applied is the conditioning that was asked for.
        conditioning = cohort.get("conditioning_applied") or {}
        self.assertEqual(conditioning.get("target_chain"), TARGET_CHAIN, cohort)
        self.assertEqual(conditioning.get("hotspot_residues"), [HOTSPOT], cohort)
        self.assertEqual(conditioning.get("binder_length_range"), [65, 150], cohort)

        # Video rendering stays off whatever the preset says, and what the method reports it
        # disabled is what the method actually forces off. Two assertions because one of them
        # alone can be satisfied trivially: the equality tracks the method's own set, and the
        # membership holds even if that set is shrunk.
        disabled = set(conditioning.get("plotting_disabled") or [])
        self.assertEqual(disabled, forced_off_switches(), cohort)
        self.assertIn(MUST_BE_OFF, disabled, cohort)

        # Upstream's settings were used unmodified, pinned by digest in the cohort rather than
        # by name, so a preset edited in place is visible.
        identity = (cohort.get("produced_by") or {}).get("model_identity") or {}
        self.assertEqual(identity.get("preset"), "default_4stage_multimer.json", cohort)
        self.assertEqual(identity.get("filter_set"), "default_filters.json", cohort)
        for key in ("preset_sha256", "filter_set_sha256"):
            self.assertRegex(str(identity.get(key)), r"^[0-9a-f]{64}$", cohort)

        # Where designs were accepted, they are real files with digests. Where none were, the
        # campaign says which bound stopped it and that is not a failure of this case.
        # Whatever the cohort names, the Job must have published. This bites only when the
        # campaign accepted something, so it is not the assertion that proves the rule --
        # test_apnovo_gpu_job always has a candidate and carries the load-bearing version.
        # Kept here because an accepted design nobody can open is the worse failure.
        self.assertEqual(funded.get("cohort_paths_unpublished"), [],
                         {"published": funded.get("published_output_names"),
                          "accepted": counts.get("accepted"),
                          "note": "the cohort names structures the Job did not publish"})

        if counts.get("accepted", 0):
            for fact in cohort.get("candidate_facts") or []:
                structure = fact.get("structure") or {}
                self.assertRegex(str(structure.get("sha256")), r"^[0-9a-f]{64}$", fact)
                self.assertTrue(str(structure.get("path", "")).endswith(".pdb"), fact)
        else:
            self.assertIn(outcome.get("bounded_by"),
                          {"relaxed-trajectory cap", "the Job's wall clock"}, cohort)

        # Unfunded: the other direction. A Run with no GPU grant does not get a GPU Job.
        self.assertNotEqual(unfunded.get("status"), "SUCCEEDED", unfunded)


if __name__ == "__main__":
    unittest.main()
