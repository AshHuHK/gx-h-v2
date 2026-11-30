"""Offline regressions for molecular promotion and exact conformer inheritance."""
from __future__ import annotations

import copy
import hashlib
import runpy
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from types import SimpleNamespace

from acceptance.science_plugins import test_repair_v21_gate11_and_bundle as fixture
from acceptance.science_plugins import test_repair_v21_plugins_v3 as v3
from acceptance.science_plugins import test_repair_v2_science_verdicts as plugin_fixture


ROOT = Path(__file__).resolve().parents[2]
PLUGINS = ROOT / "gx-h" / "plugins" / "installed"
SEQ = "TVTVNGVTVRTPTG"
RUN = "gxr_v211_divergent"
KEY = fixture.auditor.canonical_entity_key_for(SEQ)
DEFAULT = "unanimous_pass"
SCOPED = "conformer_scoped_unanimous"
STAGES = (
    ("org.gx.macrocycle-stage1-filter", "stage1_filter.py"),
    ("org.gx.macrocycle-cofold-eval", "boltz2_cofold_eval.py"),
)


def load_plugin(name, script):
    path = PLUGINS / name / "1.2.1" / "job-scripts" / script
    # Direct source execution avoids writing bytecode into the immutable plugin directory.
    return SimpleNamespace(**runpy.run_path(str(path)))


class AdjudicationRun(fixture.V21RunBuilder):
    """Build signed fixture inputs before the existing builder seals their manifests."""

    def __init__(self, state, policy, reported_policy, predeclare=True):
        super().__init__(state)
        self.policy = policy
        self.reported_policy = reported_policy
        self.predeclare = predeclare
        self.criteria = None
        self.revised_criteria = None
        self.parent_member = None
        self.parent_sha = None
        self.member_inputs = {}
        self.generation_cohort = None

    def write_artifact(self, run_id, **fields):
        kind = fields["kind"]
        job = str(fields.get("job_id") or "")
        if job.startswith("gxj_gen") and kind == "gx_candidate_cohort":
            doc = json.loads(fields["content"])
            candidate = doc["candidates"][0]
            candidate["conformer_members"] = [
                {"member_id": member_id, "canonical_entity_key": KEY,
                 "evaluation_id": f"gen-{member_id}",
                 "raw_structure_sha256": member["sha256"],
                 "structure": {"artifact_ref": member["output_name"], "sha256": member["sha256"]},
                 "conformer_structure_sha256": member["sha256"],
                 "topology_evidence": candidate["topology_evidence"]}
                for member_id, member in self.member_inputs.items()
            ]
            fields["content"] = json.dumps(doc)
        if kind in ("gx_evaluation_criteria", "gx_target_spec") and self.policy:
            doc = json.loads(fields["content"])
            authority = doc["evaluation_criteria"] if kind == "gx_target_spec" else doc
            if kind == "gx_evaluation_criteria":
                doc["schema"] = "gx.evaluation_criteria/2"
            authority["divergence_adjudication_policy"] = self.policy if self.predeclare else DEFAULT
            fields["content"] = json.dumps(doc)
        if kind == "gx_candidate_cohort" and self.parent_member is not None:
            doc = json.loads(fields["content"])
            candidate = doc["candidates"][0]
            candidate["evaluation_lineage"] = {
                "member_id": self.parent_member,
                "conformer_structure_sha256": self.parent_sha,
                "input_structure_sha256": self.parent_sha,
                "parent_cohort_artifact_ref": self.generation_cohort["artifact_ref"],
                "parent_cohort_sha256": self.generation_cohort["sha256"],
                "parent_match_type": "exact_structure_sha256",
                "parent_match_evidence": {
                    "member_id": self.parent_member, "canonical_entity_key": KEY,
                    "matched_sha256": self.parent_sha,
                    "parent_evaluation_id": f"gen-{self.parent_member}",
                },
            }
            if self.reported_policy:
                candidate["divergence_adjudication_policy"] = self.reported_policy
            fields["content"] = json.dumps(doc)
        artifact = super().write_artifact(run_id, **fields)
        if job.startswith("gxj_gen") and kind == "mmcif_structure":
            self.member_inputs["member_A"] = artifact
            self.member_inputs["member_B"] = super().write_artifact(
                run_id, job_id=job, rel_path="files/structures/conformer_B.cif",
                kind=kind, content=fixture._make_complex_mmcif(SEQ, binder_rot_z_deg=30.0),
            )
        elif job.startswith("gxj_gen") and kind == "gx_candidate_cohort":
            self.generation_cohort = artifact
        elif kind == "gx_evaluation_criteria":
            self.criteria = artifact
        return artifact

    def add_job(self, run_id, **fields):
        if fields["capability_id"] == "macrocycle-boltzgen-generate":
            fields["outputs"] = [*fields["outputs"], self.member_inputs["member_B"]]
        elif fields["capability_id"] == "macrocycle-boltz2-cofold-eval":
            fields["inputs"] = [*fields["inputs"], {"role": "parent_cohort", **self.generation_cohort}]
        return super().add_job(run_id, **fields)

    def add_stage2_job(self, run_id, **fields):
        if self.policy and not self.predeclare:
            if self.revised_criteria is None:
                doc = json.loads(self.criteria["path"].read_text())
                doc["divergence_adjudication_policy"] = self.policy
                self.revised_criteria = super().write_artifact(
                    run_id, rel_path="revisions/late-evaluation-criteria.json",
                    kind="gx_evaluation_criteria", origin="HOST_PUT", content=json.dumps(doc),
                )
                self.conn.execute("UPDATE artifacts SET created_at=? WHERE artifact_ref=?",
                                  ("2026-11-30T00:05:00Z", self.revised_criteria["artifact_ref"]))
            fields["ec_art"] = self.revised_criteria
        self.parent_member = "member_B" if fields.get("candidate_id", "").startswith("B") else "member_A"
        self.parent_sha = fields["input_cif_art"]["sha256"]
        try:
            return super().add_stage2_job(run_id, **fields)
        finally:
            self.parent_member = None
            self.parent_sha = None


def audit_evaluations(state, *, policy=None, different_inputs=False, extra_pass=False,
                     reported_policy=None, predeclare=True):
    """A passes; either the same conformer or a distinct frozen input B fails."""
    b = AdjudicationRun(state, policy, reported_policy, predeclare)
    try:
        info = b.build_production_v2_run(
            RUN, binder_seq=SEQ, pose_required=True, site_required=True,
            stage2_rot_z_deg=0.0, stage1_version="3",
        )
        a = info["s1_pass_cif"]
        second = a
        if different_inputs or extra_pass:
            b_input = b.member_inputs["member_B"]
            if different_inputs:
                second = b_input
        b.add_stage2_job(
            RUN, input_cif_art=second, ts_art=info["ts_art"], ec_art=info["ec_art"],
            binder_seq=SEQ, rot_z_deg=180.0, pose_required=True, site_required=True,
            candidate_id="B-reject" if different_inputs else "A-reject",
        )
        if extra_pass:
            b.add_stage2_job(
                RUN, input_cif_art=b_input, ts_art=info["ts_art"], ec_art=info["ec_art"],
                binder_seq=SEQ, rot_z_deg=30.0, pose_required=True, site_required=True,
                candidate_id="B-pass",
            )
        b.conn.commit()
    finally:
        b.close()
    result = fixture.auditor.audit_state(state, require_complete=True, require_v2=True, strict_bundle=True)
    return result, a["sha256"]


def parent_member(member_id, *, native, rotation):
    structure = fixture._make_complex_mmcif(SEQ, include_struct_conn=native, binder_rot_z_deg=rotation)
    digest = hashlib.sha256(structure.encode()).hexdigest()
    return {
        "candidate_id": member_id, "member_id": member_id, "canonical_entity_key": KEY,
        "evaluation_id": f"evaluation-{member_id}",
        "structure": {"sha256": digest}, "conformer_structure_sha256": digest,
        "raw_structure_sha256": digest, "annotated_structure_sha256": digest,
        "topology_evidence": {"raw_model_connectivity": {"present": native}},
    }


class DivergenceAndConformerTests(unittest.TestCase):
    def audit(self, **kwargs):
        with tempfile.TemporaryDirectory() as tmp:
            return audit_evaluations(Path(tmp) / "study", **kwargs)

    def test_rl_d1_mixed_stage2_is_not_a_promotable_molecule(self):
        result, _ = self.audit()
        self.assertTrue(result["passed"], result["errors"])
        summary = result["candidate_summary"]
        self.assertEqual(summary["evaluation_counts"]["stage2_promotable"], 1)
        self.assertEqual(summary["evaluation_counts"]["stage2_rejected"], 1)
        self.assertEqual(summary["promotable"], 0)
        self.assertEqual(summary["divergent"], 1)

    def test_different_conformers_require_explicit_scoped_policy(self):
        for policy in (None, DEFAULT, SCOPED):
            with self.subTest(policy=policy):
                result, hash_a = self.audit(policy=policy, different_inputs=True)
                self.assertTrue(result["passed"], result["errors"])
                summary = result["candidate_summary"]
                self.assertEqual(summary["evaluation_counts"]["stage2_promotable"], 1)
                self.assertEqual(summary["evaluation_counts"]["stage2_rejected"], 1)
                molecule, = summary["unique_molecules"]
                self.assertTrue(molecule["has_conformer_divergence"])
                promoted = molecule["promoted_conformers"]
                if policy == SCOPED:
                    self.assertTrue(molecule["adjudicated_conformer_promotable"])
                    self.assertEqual([entry["conformer_structure_sha256"] for entry in promoted], [hash_a])
                    self.assertEqual([entry["member_id"] for entry in promoted], ["member_A"])
                else:
                    self.assertEqual(promoted, [])
                    self.assertEqual(summary["divergent"], 1)
                    self.assertEqual(summary["promotable"], 0)

    def test_one_conflicted_input_blocks_promotion_even_with_a_clean_alternate(self):
        for policy in (DEFAULT, SCOPED):
            with self.subTest(policy=policy):
                result, _ = self.audit(policy=policy, extra_pass=True)
                self.assertTrue(result["passed"], result["errors"])
                summary = result["candidate_summary"]
                self.assertEqual(summary["evaluation_counts"]["stage2_promotable"], 2)
                self.assertEqual(summary["evaluation_counts"]["stage2_rejected"], 1)
                self.assertEqual(summary["divergent"], 1)
                self.assertEqual(summary["promotable"], 0)
                molecule, = summary["unique_molecules"]
                self.assertEqual(molecule["promoted_conformers"], [])

    def test_downstream_policy_cannot_replace_frozen_default(self):
        result, _ = self.audit(policy=DEFAULT, reported_policy=SCOPED, different_inputs=True)
        self.assertFalse(result["passed"])
        self.assertTrue(any("adjudication" in str(error).lower() for error in result["errors"]),
                        result["errors"])
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "study"
            baseline, _ = audit_evaluations(state, policy=DEFAULT, different_inputs=True)
            self.assertTrue(baseline["passed"], baseline["errors"])
            source = baseline["candidate_summary"]
            counts = {bucket: source[bucket] for bucket in (
                "promotable", "divergent", "rejected", "unexecuted", "unselected", "insufficient_evidence")}
            counts.update(promotable=1, divergent=0)
            export = state / "research" / RUN / "result.json"
            export.parent.mkdir(parents=True, exist_ok=True)
            export.write_text(json.dumps({"run_id": RUN, "molecule_adjudication": {
                "schema": "gx.molecule_adjudication/1", "summary": counts,
                "unique_molecules": source["unique_molecules"],
            }}))
            tampered = fixture.auditor.audit_state(state, require_complete=True, require_v2=True, strict_bundle=True)
            self.assertFalse(tampered["passed"])
            reasons = {row["reason"] for row in tampered["checks"]["candidate_breakdown"]["mismatched"]}
            self.assertIn("downstream_promotable_count_mismatch", reasons)
            self.assertIn("downstream_divergent_count_mismatch", reasons)
            self.assertEqual(tampered["candidate_summary"]["promotable"], 0)

    def test_scoped_policy_without_pre_generation_evidence_cannot_promote(self):
        result, _ = self.audit(policy=SCOPED, predeclare=False, different_inputs=True)
        self.assertEqual(result["candidate_summary"]["promotable"], 0)
        self.assertFalse(result["candidate_summary"]["unique_molecules"][0]["promoted_conformers"])

    def test_production_cohort_matches_independent_replay(self):
        from gx_core.p0 import candidate_cohort

        for policy in (DEFAULT, SCOPED):
            with self.subTest(policy=policy), tempfile.TemporaryDirectory() as tmp:
                state = Path(tmp) / "study"
                replay, _ = audit_evaluations(state, policy=policy, different_inputs=True)
                self.assertTrue(replay["passed"], replay["errors"])
                with sqlite3.connect(f"file:{state / 'gx.db'}?mode=ro", uri=True) as conn:
                    conn.row_factory = sqlite3.Row
                    producer = candidate_cohort.report(conn, RUN)["molecule_adjudication"]
                audited = replay["candidate_summary"]
                for bucket in ("promotable", "rejected", "divergent", "insufficient_evidence", "unselected", "unexecuted"):
                    self.assertEqual(producer["summary"][bucket], audited[bucket], bucket)
                for field in ("adjudication_basis", "promoted_conformers", "has_conformer_divergence", "disposition"):
                    self.assertEqual(producer["unique_molecules"][0][field], audited["unique_molecules"][0][field])
                production_rows = {row["job_id"]: row for row in producer["evaluation_records"]}
                audit_rows = {row["job_id"]: row for row in audited["evaluation_records"]}
                self.assertEqual(set(production_rows), set(audit_rows))
                self.assertEqual(len(production_rows), 3)
                for job_id, reported in production_rows.items():
                    independent = audit_rows[job_id]
                    for field in ("evaluation_id", "capability", "capability_version", "conformer_structure_sha256", "disposition"):
                        self.assertEqual(reported[field], independent[field], field)
                    for verdict in ("geometry_verdict", "pose_preservation_verdict", "site_contact_verdict"):
                        self.assertEqual(reported[verdict], independent["verdicts"][verdict], verdict)

    def test_generator_preserves_two_structures_for_one_molecule(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            target_atoms = plugin_fixture._make_target_atoms("A", n_res=20)
            target = plugin_fixture._write_mmcif(work / "target.cif", target_atoms)
            prep = work / "prep"
            prep_script = PLUGINS / "org.gx.macrocycle-target-prep/1.2.1/job-scripts/target_prep.py"
            proc = plugin_fixture._run_py(prep_script, [
                "--structure", str(target), "--target-id", "registry-fixture", "--target-chains", "A",
                "--hotspots", "A:3,A:4", "--forbidden-residues", "A:18", "--forbidden-clearance-angstrom", "4",
                "--chemistry", "head_to_tail_amide", "--length-min", "8", "--length-max", "10",
                "--excluded-amino-acids", "C", "--target-sequence", "", "--numbering-scheme", "author",
                "--hotspot-origin", "pi_specified", "--require-site-contact", "auto", "--out", str(prep),
            ])
            self.assertEqual(proc.returncode, 0, proc.stderr)
            inputs = []
            native_by_digest = {}
            for n, native in enumerate((True, False)):
                atoms = v3._make_realistic_ring_atoms("B", n_res=8, center=(8.0, -3.5 + n, 1.35))
                connections = [("covale1", "covale", "B", "ALA", 8, "C", "B", "ALA", 1, "N")] if native else []
                raw = plugin_fixture._write_mmcif(work / f"conformer-{n}.cif", target_atoms + atoms,
                                                   struct_conns=connections)
                inputs.append(raw)
                native_by_digest[hashlib.sha256(raw.read_bytes()).hexdigest()] = native
            stub = plugin_fixture._make_mock_boltzgen_bin(work / "model.py", inputs)
            moldir = work / "mols"
            moldir.mkdir()
            checkpoints = []
            for name in ("design", "ifold", "folding", "affinity"):
                ckpt = work / f"{name}.ckpt"
                ckpt.write_bytes(b"fixture")
                checkpoints.extend([f"--{name}-ckpt", str(ckpt)])
            out = work / "generation"
            script = PLUGINS / "org.gx.macrocycle-boltzgen/1.2.1/job-scripts/boltzgen_macrocycle.py"
            proc = plugin_fixture._run_py(script, [
                "--structure", str(prep / "prepared-target.cif"), "--target-spec", str(prep / "target-spec.json"),
                "--moldir", str(moldir), *checkpoints, "--boltzgen-bin", str(stub), "--num-designs", "2",
                "--length-min", "0", "--length-max", "0", "--seed", "42", "--inverse-fold-avoid", "CYS",
                "--step-scale", "2.0", "--noise-scale", "0.88", "--forbidden-clearance-angstrom=-1.0",
                "--out", str(out),
            ])
            self.assertEqual(proc.returncode, 0, proc.stderr)
            cohort = json.loads((out / "candidate-cohort.json").read_text())
            self.assertEqual(cohort["schema"], "gx.candidate_cohort/4")
            self.assertEqual(cohort["denominators"]["generated"], 2)
            self.assertEqual(cohort["denominators"]["distinct_entities"], 1)
            candidate, = cohort["candidates"]
            members = candidate["conformer_members"]
            self.assertEqual(len(members), 2)
            self.assertEqual(len({m["member_id"] for m in members}), 2)
            self.assertEqual(len({m["evaluation_id"] for m in members}), 2)
            raw_hashes = set()
            published_hashes = set()
            for member in members:
                key = candidate["canonical_entity_key"]
                self.assertEqual(member["canonical_entity_key"], key)
                line = member["evaluation_lineage"]
                raw_hash = line["raw_structure_sha256"]
                raw_hashes.add(raw_hash)
                native = native_by_digest[raw_hash]
                frozen = out / member["structure"]["artifact_ref"]
                digest = hashlib.sha256(frozen.read_bytes()).hexdigest()
                published_hashes.add(digest)
                self.assertEqual(line["annotated_structure_sha256"], digest)
                self.assertEqual(member["structure"]["sha256"], digest)
                self.assertEqual(member["conformer_structure_sha256"], digest)
                self.assertEqual(member["topology_evidence"]["raw_model_connectivity"]["present"], native)
                for plugin, entry in STAGES:
                    parent = load_plugin(plugin, entry).match_upstream_candidate(cohort, digest, key)
                    self.assertEqual(parent["member_id"], member["member_id"])
                    self.assertEqual(parent["evaluation_id"], member["evaluation_id"])
                    self.assertEqual(parent["topology_evidence"]["raw_model_connectivity"]["present"], native)
            self.assertEqual(raw_hashes, set(native_by_digest))
            self.assertEqual(len(published_hashes), 2)

    def test_two_parent_members_bind_independently_in_stage1_and_stage2(self):
        # Run both entry points on two synthetic files. Only the external model executable is stubbed.
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp)
            b = fixture.V21RunBuilder(work / "state")
            try:
                info = b.build_production_v2_run(RUN, binder_seq=SEQ, stage1_version="3")
            finally:
                b.close()
            members = [parent_member("member_A", native=True, rotation=0),
                       parent_member("member_B", native=False, rotation=90)]
            cohort = work / "parent-cohort.json"
            cohort.write_text(json.dumps({"schema": "gx.candidate_cohort/3",
                                         "candidates": [{**members[0], "conformer_members": members}]}))
            controls = plugin_fixture._make_synthetic_controls(work / "controls")
            cache = plugin_fixture._make_fake_boltz_cache(work / "cache")
            for (name, script) in STAGES:
                for member, native, rotation in zip(members, (True, False), (0, 90)):
                    mid = member["member_id"]
                    with self.subTest(stage=name, member=mid):
                        raw = work / f"{mid}.cif"
                        raw.write_text(fixture._make_complex_mmcif(SEQ, include_struct_conn=native,
                                                                  binder_rot_z_deg=rotation))
                        out = work / f"{script}-{mid}"
                        argv = ["--structure", str(raw), "--target-spec", str(info["ts_art"]["path"]),
                                "--parent-cohort", str(cohort), "--parent-member-id", mid,
                                "--binder-chain", "B", "--out", str(out)]
                        if script == "stage1_filter.py":
                            argv.extend(["--controls", str(controls), "--bond-min-angstrom", "1.28",
                                         "--bond-max-angstrom", "1.38", "--require-struct-conn", "true",
                                         "--min-clash-angstrom", "2.0"])
                        else:
                            mock = plugin_fixture._make_mock_boltz2_bin(
                                work / f"model-{mid}.py", raw, confidence={"iptm": 0.6}, plddt_len=64)
                            argv.extend(["--evaluation-criteria", str(info["ec_art"]["path"]),
                                         "--boltz-cache", str(cache), "--boltz-bin", str(mock),
                                         "--mode", "complex", "--seed", "1", "--recycling-steps", "1",
                                         "--sampling-steps", "1", "--diffusion-samples", "1"])
                        proc = plugin_fixture._run_py(PLUGINS / name / "1.2.1" / "job-scripts" / script, argv)
                        self.assertEqual(proc.returncode, 0, proc.stderr)
                        output, = json.loads((out / "candidate-cohort.json").read_text())["candidates"]
                        lineage = output["evaluation_lineage"]
                        self.assertEqual(lineage["parent_match_type"], "exact_structure_sha256")
                        match = lineage["parent_match_evidence"]
                        self.assertEqual(match["matched_sha256"], member["structure"]["sha256"])
                        self.assertEqual(match["member_id"], mid)
                        self.assertEqual(match["parent_evaluation_id"], member["evaluation_id"])
                        if script == "stage1_filter.py":
                            self.assertEqual(output["topology_evidence"]["raw_model_connectivity"]["present"], native)

    def test_rl_d2_mismatched_structure_cannot_inherit_native_connection(self):
        a = parent_member("member_A", native=True, rotation=0)
        b = parent_member("member_B", native=False, rotation=90)
        a_sha, b_sha = (member["structure"]["sha256"] for member in (a, b))
        self.assertNotEqual(a_sha, b_sha)
        single = {"candidates": [a]}
        multi = {"candidates": [{**a, "conformer_members": [a, b]}]}
        for name, script in STAGES:
            with self.subTest(name=name):
                plugin = load_plugin(name, script)
                match = plugin.match_upstream_candidate
                with self.assertRaisesRegex(plugin.Refused, "conformer_structure_hash_mismatch"):
                    match(single, b_sha, KEY)
                generic_only = copy.deepcopy(a)
                generic_only["structure"]["sha256"] = b_sha
                with self.assertRaisesRegex(plugin.Refused, "conformer_structure_hash_mismatch"):
                    match({"candidates": [generic_only]}, b_sha, KEY)
                duplicate = copy.deepcopy(a)
                duplicate["member_id"] = duplicate["candidate_id"] = "duplicate_A"
                ambiguous = {"candidates": [{**a, "conformer_members": [a, duplicate]}]}
                with self.assertRaisesRegex(plugin.Refused, "conformer_structure_hash_mismatch"):
                    match(ambiguous, a_sha, KEY)
                self.assertEqual(match(ambiguous, a_sha, KEY, "duplicate_A")["member_id"], "duplicate_A")
                with self.assertRaisesRegex(plugin.Refused, "conformer_member_id_mismatch"):
                    match(multi, b_sha, KEY, "member_A")
                for member in (a, b):
                    selected = match(multi, member["structure"]["sha256"], KEY, member["member_id"])
                    self.assertEqual(selected["member_id"], member["member_id"])
                    self.assertEqual(selected["topology_evidence"], member["topology_evidence"])


if __name__ == "__main__":
    unittest.main()
