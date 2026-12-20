"""Step 9 Stage 2 comprehensive acceptance suite (`org.gx.bio-verifier@3.0.0` + unified bio migration):

  1. Non-bio platform checks:
     - 3-view `_method_rows` visibility of signed `method_card.mechanism` / `limitations` parameter syntax
       (Lead first-selectable, Lead granted, Module granted) across all 6 migrated bio capabilities.
     - Domain-agnostic `observations_summary` passthrough on non-bio (`meter-energy-balance@1`) multi-rep
       control (1 obs / 2 formats, 2 IDs / identical bytes -> collision, format discrepancy, unproven independence).
  2. Static red-line & boundary gates:
     - AST/source gate proving Stage B normalized core in `verify_v3.py` has ZERO tool/modality/doc-type branching.
     - `org.gx.bio-verifier@3.0.0/plugin.py` imports ONLY stdlib & carries zero duplicate schema copy.
     - Frozen `@1.0.0` & `@2.0.0` package digests untouched; 4 canonical core contract/policy files unchanged;
       `catalog_invariants.release_catalog_problems() == []`; `PYC_PLUGINS == 0`.
  3. Bio v3 invariants:
     - Downstream normalization invariance under file rename & input permutation.
     - Monomer / apo RNA / apo protein completely OMIT `binder_chain` key (`roles_declared=False`).
     - Multi-rep `ATP` (`.cif`) vs `LIG` (`.pdb`) under same `evaluation_id` -> 1 obs, 2 artifacts, zero clash
       double-counting, explicit `representation_discrepancies`.
     - Distinct declared IDs with identical file bytes -> 2 obs + `identical_byte_collisions`.
     - Unlinked bare structure files -> `independence_unproven=True`.
     - Negative controls: ligand contradiction (`ADP` vs requested `ATP`) & polymer sequence mutation -> `CONTRADICTED`.
  4. Real Run 1 staged NACraft + AF3 (single & 3-sample) + Protenix (3-entry ATP/ADP/shuffle) offline replay
     through bootstrapped `org.gx.bio-verifier@3.0.0` + `OutputVerifier.assess(sandboxed=True)` +
     `consumption_gate.record_receipt_and_eligibility` + `verification.project_job_verification_state`.
  5. Codex R03 case-by-case baseline parity across ALL 6 active undeclared `gx.method_contract/1` methods
     compared against pinned baseline `61ba99ef` (preserving exact `NotApplicable` vs `Receipt` behavior).
  6. Honest G2 check: `@1.0.0` content-independence and `@2.0.0` semantic/eligibility/layer1-3 invariance vs
     pinned `61ba99ef` while `verifier_library_sha256` honestly tracks Stage 2 `gx_bio_entity` additions.
"""
from __future__ import annotations

import ast
from contextlib import closing
import hashlib
import inspect
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest

_GX_H = Path(__file__).resolve().parents[1]
if str(_GX_H) not in sys.path:
    sys.path.insert(0, str(_GX_H))

from gx_core import config as gx_config
from gx_core.artifacts import ArtifactService
from gx_core.capabilities.contract import manifest_verifier_decl
from gx_core.jobs import verification as job_verification
from gx_core.native_release import native_state
from gx_core.p0 import (
    capability_views,
    catalog_index,
    consumption_gate,
    harness_policy,
    manifest as exec_manifest,
    v6_decisions,
    v6_delegation,
    v6_goal,
)
from gx_core.persistence import store
from gx_core.plugins import catalog as plugin_catalog, catalog_invariants, loader as plugin_loader
from tests.test_v6_decisions import bind_native_fixture, branch, draft

_STAGE1_BASELINE = "61ba99ef9b4e369b2d3684767aa06b7831233e89"
_RUN1_DB = Path(
    "/inspire/ssd/project/sais-lifescience/public/linzq_hzh/gx/results/"
    "step8c-bio-rna-aptamer-dual-20261216/state_shared/gx.db"
)
_RUN1_ID = "gxr_01m9ztk45d2efr61x9"
_EXPECTED_V1_PKG_DIGEST = "ae595a7fe3bcdc7f1d0b2a3fb7d9a64396d7238cf69aa7fd6bfea001c634b607"
_EXPECTED_V2_PKG_DIGEST = "5ba25ac6f9f8627b4d348237715987cb2d77d82929eff55420600f2afe6cce42"
_EXPECTED_CONTRACT_SHAS = {
    "gx-h/contracts/mcp_tools.json": "a0509e2705914b322c13f3ea8a0abed74a48dd979dbda51eadb08961f9c04fb8",
    "gx-h/contracts/v6_revision.schema.json": "08f99bc574ed3f7addd6ff660f137df7b8c0bac15edc662d570021f40505dba4",
    "gx-h/contracts/db_schema.sql": "303e1ccd6438d045b280254647157aabb212e800fa4dca3c532acf20335ddd97",
    "gx-h/gx_core/p0/harness_policy.py": "a5b701794863bc9e9eb80a2c13086857e7f6f98e53bd15ddf940669cc86520d8",
}

_MIGRATED_CAPS_AND_TOKENS = {
    "nacraft-aptamer-design@2": ("aptamer_length", "target_entities"),
    "nacraft-protein-design@2": ("target_entities", "early_stopping"),
    "rfdpoly-rna-aptamer-design@3": ("rna_length", "deterministic"),
    "nampnn-rna-sequence-design@3": ("design_na_only", "checkpoint"),
    "af3-fold@3": ("diffusion_samples", "buckets"),
    "protenix-v2-fold@2": ("CCD_ATP", "seeds"),
}


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _write_cif_rna_and_ligand(
    path: Path,
    *,
    rna_seq: str = "AGCU",
    ligand_comp: str | None = "ATP",
    ligand_offset_x: float = 4.5,
) -> tuple[Path, str]:
    """Write a minimal valid Gemmi-parseable mmCIF with 1 RNA chain A and optional ligand chain B."""
    rows: list[str] = []
    aid = 1
    for i, base in enumerate(rna_seq, start=1):
        x = float(i * 4.0)
        for aname, el, dx, dy, dz in (
            ("P", "P", 0.0, 0.0, 0.0),
            ("O5'", "O", 0.8, 0.5, 0.0),
            ("C5'", "C", 1.5, 0.2, 0.0),
            ("C4'", "C", 2.0, 1.0, 0.0),
            ("C3'", "C", 2.6, 0.4, 0.0),
            ("O3'", "O", 3.1, 0.9, 0.0),
            ("O2'", "O", 2.4, -0.7, 0.5),
            ("C1'", "C", 1.8, 1.9, 0.7),
        ):
            rows.append(
                f"ATOM {aid} {el} {aname} . {base} A 1 {i} ? {x + dx:.3f} {dy:.3f} {dz:.3f} 1.00 80.00 ? {i} {base} A {aname} 1"
            )
            aid += 1
    if ligand_comp:
        # Place ligand heavy atoms at configurable distance from RNA atom 1 (x=4.0, y=0.0, z=0.0)
        lx = 4.0 + ligand_offset_x
        for aname, el, dx, dy, dz in (
            ("PG", "P", 0.0, 0.0, 0.0),
            ("O1G", "O", 1.4, 0.0, 0.0),
            ("O2G", "O", 0.0, 1.4, 0.0),
            ("C1", "C", 0.0, 0.0, 1.4),
        ):
            rows.append(
                f"HETATM {aid} {el} {aname} . {ligand_comp} B 2 . ? {lx + dx:.3f} {dy:.3f} {dz:.3f} 1.00 80.00 ? 1 {ligand_comp} B {aname} 1"
            )
            aid += 1
    cif_text = (
        "data_synth\n"
        "_entry.id synth\n"
        "loop_\n"
        "_atom_site.group_PDB\n"
        "_atom_site.id\n"
        "_atom_site.type_symbol\n"
        "_atom_site.label_atom_id\n"
        "_atom_site.label_alt_id\n"
        "_atom_site.label_comp_id\n"
        "_atom_site.label_asym_id\n"
        "_atom_site.label_entity_id\n"
        "_atom_site.label_seq_id\n"
        "_atom_site.pdbx_PDB_ins_code\n"
        "_atom_site.Cartn_x\n"
        "_atom_site.Cartn_y\n"
        "_atom_site.Cartn_z\n"
        "_atom_site.occupancy\n"
        "_atom_site.B_iso_or_equiv\n"
        "_atom_site.pdbx_formal_charge\n"
        "_atom_site.auth_seq_id\n"
        "_atom_site.auth_comp_id\n"
        "_atom_site.auth_asym_id\n"
        "_atom_site.auth_atom_id\n"
        "_atom_site.pdbx_PDB_model_num\n"
        + "\n".join(rows)
        + "\n"
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(cif_text, encoding="utf-8")
    return path, _sha256_bytes(path.read_bytes())


def _write_pdb_rna_and_ligand(
    path: Path,
    *,
    rna_seq: str = "AGCU",
    ligand_comp: str = "LIG",
    ligand_offset_x: float = 4.5,
) -> tuple[Path, str]:
    """Write a minimal PDB companion (e.g. Boltz-1 lossy export where ATP became LIG)."""
    lines: list[str] = []
    aid = 1
    for i, base in enumerate(rna_seq, start=1):
        x = float(i * 4.0)
        for aname, el, dx, dy, dz in (
            ("P", "P", 0.0, 0.0, 0.0),
            ("O5'", "O", 0.8, 0.5, 0.0),
            ("C5'", "C", 1.5, 0.2, 0.0),
            ("C4'", "C", 2.0, 1.0, 0.0),
            ("C3'", "C", 2.6, 0.4, 0.0),
            ("O3'", "O", 3.1, 0.9, 0.0),
            ("O2'", "O", 2.4, -0.7, 0.5),
            ("C1'", "C", 1.8, 1.9, 0.7),
        ):
            lines.append(
                f"ATOM  {aid:5d} {aname:<4s} {base:>3s} A{i:4d}    {x + dx:8.3f}{dy:8.3f}{dz:8.3f}  1.00 80.00          {el:>2s}"
            )
            aid += 1
    lx = 4.0 + ligand_offset_x
    for aname, el, dx, dy, dz in (
        ("PG", "P", 0.0, 0.0, 0.0),
        ("O1G", "O", 1.4, 0.0, 0.0),
        ("O2G", "O", 0.0, 1.4, 0.0),
        ("C1", "C", 0.0, 0.0, 1.4),
    ):
        lines.append(
            f"HETATM{aid:5d} {aname:<4s} {ligand_comp:>3s} B   1    {lx + dx:8.3f}{dy:8.3f}{dz:8.3f}  1.00 80.00          {el:>2s}"
        )
        aid += 1
    lines.append("END")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path, _sha256_bytes(path.read_bytes())


def _make_v3_verifier() -> job_verification.OutputVerifier:
    v3_dir = gx_config.HARNESS_ROOT / "plugins" / "installed" / "org.gx.bio-verifier" / "3.0.0"
    v3_dig = plugin_catalog.package_digest(v3_dir)
    reg = plugin_loader.bootstrap(selected=[("org.gx.bio-verifier", "3.0.0")])
    if reg.failures:
        raise AssertionError(f"org.gx.bio-verifier@3.0.0 bootstrap failed: {reg.failures}")
    lp = reg.get("org.gx.bio-verifier", "3.0.0", v3_dig)
    vc = lp.contributions.verifiers["org.gx.bio.structure_verifier/3"]
    return job_verification.OutputVerifier(
        operator_version=vc.operator_version,
        evaluate=vc.evaluate,
        verifier_id=vc.verifier_id,
        verifier_digest=v3_dig,
        verifier_scope="independent_package",
        sandboxed=True,
    )


class TestStep9Stage2UnifiedBioVerifierV3(unittest.TestCase):
    def test_01_nonbio_three_view_method_card_visibility_and_meter_multi_rep_summary(self):
        """Codex R03 §1 + Claude R03 §2: 3-view visibility of parameter guidance + domain-neutral observations_summary."""
        stage = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(native_state(stage))
        conn = self.enterContext(closing(store.open_store(stage / "gx.db")))

        # Start a run where ALL 6 migrated bio capabilities are first-selectable via collections (not yet granted)
        snap = v6_goal.start(
            conn,
            {
                "mode": "goal",
                "harness_policy": harness_policy.VERSION,
                "discovery_policy": capability_views.DISCOVERY_POLICY,
                "project": "stage2-three-view-visibility",
                "workspace": {"objective_scope": "run"},
                "research_effort": "quick",
                "objective": "Verify three-view method_card visibility across Lead selectable, Lead granted, and Module granted.",
                "capabilities": ["meter-telemetry-ingest@1"],
                "capability_collections": ["rna_aptamer_design", "protein_design", "fold_orthogonal"],
            },
            run_key="stage2-three-view",
            current=None,
        )
        run_id = snap["run_id"]
        inputs_env = json.loads(conn.execute("SELECT inputs_json FROM runs WHERE run_id=?", (run_id,)).fetchone()[0])["inputs"]
        brief_run = {"run_id": run_id, "scope": "run", "materials": []}

        def _signed_card_text(detail: dict) -> str:
            spec = detail.get("spec") if isinstance(detail.get("spec"), dict) else {}
            method = spec.get("method") if isinstance(spec.get("method"), dict) else {}
            mech = str(method.get("mechanism") or "")
            lim = str(spec.get("limitations") or "")
            self.assertTrue(mech or lim, f"Expected signed method_card mechanism/limitations in detail.spec: {detail}")
            return mech + "\n" + lim

        # View 1: Lead first-selectable (NOT granted yet -> status == 'selectable')
        for cap, tokens in _MIGRATED_CAPS_AND_TOKENS.items():
            detail = catalog_index.query(conn, run_id, brief_run, {"kind": "method", "reference": cap}, inputs_env)
            self.assertEqual(detail.get("status"), "selectable", (cap, detail.get("status")))
            card_text = _signed_card_text(detail)
            for tok in tokens:
                self.assertIn(tok, card_text, f"View 1 (first-selectable) missing {tok!r} in signed method_card of {cap}")

        # View 2: Lead granted (scope == 'run' -> status == 'available', hits active[key] branch)
        from gx_core.capabilities import environments as cap_envs

        for env_id in ("gx-nacraft", "gx-rfdpoly", "gx-protenix"):
            cap_envs.register(
                conn,
                {"env_id": env_id, "kind": "SYSTEM_BINARY", "python_executable": sys.executable},
                actor="test",
            )

        in_mat = stage / "seed_note.json"
        in_mat.write_text('{"note":"module_input"}\n', encoding="utf-8")
        snap2 = v6_goal.start(
            conn,
            {
                "mode": "goal",
                "harness_policy": harness_policy.VERSION,
                "discovery_policy": capability_views.DISCOVERY_POLICY,
                "project": "stage2-three-view-visibility",
                "workspace": {"objective_scope": "run"},
                "research_effort": "quick",
                "objective": "Verify granted run and module views expose signed method_card syntax.",
                "capabilities": list(_MIGRATED_CAPS_AND_TOKENS.keys()),
                "input_files": [{"role": "study_note", "path": str(in_mat)}],
            },
            run_key="stage2-three-view-granted",
            current=None,
        )
        run2_id = snap2["run_id"]
        run2_inputs_row = json.loads(conn.execute("SELECT inputs_json FROM runs WHERE run_id=?", (run2_id,)).fetchone()[0])
        inputs_env2 = run2_inputs_row["inputs"]
        mat_ref = run2_inputs_row["files"][0]["artifact_ref"]
        brief_run2 = {"run_id": run2_id, "scope": "run", "materials": []}
        for cap, tokens in _MIGRATED_CAPS_AND_TOKENS.items():
            detail = catalog_index.query(conn, run2_id, brief_run2, {"kind": "method", "reference": cap}, inputs_env2)
            self.assertEqual(detail.get("status"), "available", (cap, detail.get("status")))
            card_text = _signed_card_text(detail)
            for tok in tokens:
                self.assertIn(tok, card_text, f"View 2 (Lead granted) missing {tok!r} in signed method_card of {cap}")

        # View 3: Real opened Research Module (granted == True and scope == 'module:...' -> hits static card branch!)
        from gx_core.p0 import v62_modules

        call = bind_native_fixture(conn, run2_id, stage)
        plan = v62_modules.prepare_open(
            conn,
            **dict(call, call_id="open-mod-stage2"),
            payload={
                "module_id": "ad_hoc",
                "module_version": "1",
                "researcher": "bio_verifier_stage2_check",
                "input_refs": [mat_ref],
                "question": "Check method_card parameter syntax inside real granted module scope.",
                "expected_output": "Verification notes",
                "capabilities": list(_MIGRATED_CAPS_AND_TOKENS.keys()),
                "operation_key": "ut-stage2-3view",
            },
        )
        opened = v62_modules.commit_open(conn, plan)
        mod_scope = opened["scope"]
        self.assertTrue(mod_scope.startswith("module:"), mod_scope)
        brief_sub = {"run_id": run2_id, "scope": mod_scope, "materials": []}
        for cap, tokens in _MIGRATED_CAPS_AND_TOKENS.items():
            detail = catalog_index.query(conn, run2_id, brief_sub, {"kind": "method", "reference": cap}, inputs_env2)
            self.assertEqual(detail.get("status"), "available", (cap, detail.get("status")))
            card_text = _signed_card_text(detail)
            for tok in tokens:
                self.assertIn(tok, card_text, f"View 3 (Module granted) missing {tok!r} in signed method_card of {cap}")

        # Non-bio domain-neutral multi-representation observations_summary:
        # 1) Data-driven meter verifier callback (strictly provider-side, zero host grouping rules)
        #    recomputes unit counts, cross-format discrepancies, identical-byte collisions, and
        #    unproven independence directly from actual staged files + optional provenance manifest.
        import csv
        from gx_core.p0 import object_envelope, report_view

        def _parse_meter_delta(path: Path) -> float:
            if path.suffix.lower() == ".json":
                return float(json.loads(path.read_text(encoding="utf-8"))["delta_kwh"])
            with path.open("r", encoding="utf-8", newline="") as fh:
                rows = list(csv.DictReader(fh))
            return float(rows[0]["delta_kwh"])

        def _nonbio_eval(**kw):
            staged_files = kw["staged_files"]
            manifest_entry = staged_files.get("series_manifest.json")
            groups: list[tuple[str, list[str], bool]] = []
            if manifest_entry is not None:
                mdoc = json.loads(Path(manifest_entry[0]).read_text(encoding="utf-8"))
                for item in mdoc["readings"]:
                    groups.append((str(item["reading_id"]), list(item["outputs"]), False))
            else:
                for nm in sorted(staged_files.keys()):
                    groups.append((nm, [nm], True))

            discrepancies = []
            sha_groups: dict[str, list[tuple[str, str]]] = {}
            unproven_groups = []
            artifact_count = 0
            for gkey, outs, is_unproven in groups:
                if is_unproven:
                    unproven_groups.append(gkey)
                deltas: dict[str, float] = {}
                for nm in outs:
                    fpath, fsha = staged_files[nm]
                    artifact_count += 1
                    deltas[nm] = _parse_meter_delta(Path(fpath))
                    sha_groups.setdefault(fsha, []).append((gkey, nm))
                if len(set(deltas.values())) > 1:
                    discrepancies.append({"group_key": gkey, "field": "delta_kwh", "values_by_output": deltas})

            collisions = []
            for fsha, entries in sorted(sha_groups.items()):
                distinct_gkeys = sorted({gk for gk, _ in entries})
                if len(distinct_gkeys) > 1:
                    collisions.append({
                        "sha256": fsha,
                        "group_keys": distinct_gkeys,
                        "output_names": sorted({nm for _, nm in entries}),
                    })

            summary = {
                "observed_unit_count": len(groups),
                "artifact_count": artifact_count,
                "representation_discrepancy_count": len(discrepancies),
                "representation_discrepancies": discrepancies,
                "identical_byte_collision_count": len(collisions),
                "identical_byte_collisions": collisions,
                "independence_unproven": bool(unproven_groups),
                "independence_unproven_count": len(unproven_groups),
                "independence_unproven_groups": unproven_groups,
            }
            return {
                "schema": "gx.sci_verification_receipt/1",
                "job_id": kw["job_id"],
                "run_id": kw["run_id"],
                "capability": kw["capability"],
                "operator_version": "org.gx.meter-energy-audit/test",
                "overall_scientific_verdict": "VERIFIED",
                "published_outputs": [{"output_name": k, "sha256": v[1]} for k, v in sorted(staged_files.items())],
                "observations_summary": summary,
                "layer1_frozen_intent": {"verifier": "org.gx.meter_energy.test/1"},
                "layer2_model_actual_read": {},
                "layer3_coordinate_recomputation": {},
                "schema_validation": {"valid": True, "checked": True, "checked_count": 1, "errors": []},
                "consumption_eligibility": [
                    {
                        "member_id": nm.replace(".", "_"),
                        "output_name": nm,
                        "sha256": sha,
                        "output_sha256": sha,
                        "structure_sha256": sha,
                        "criteria_sha256": "",
                        "downstream_purpose": "general_downstream",
                        "eligibility_status": "ELIGIBLE",
                        "reason": "verified",
                    }
                    for nm, (_, sha) in sorted(staged_files.items())
                ],
            }

        ov_nb = job_verification.OutputVerifier(
            operator_version="org.gx.meter-energy-audit/test",
            evaluate=_nonbio_eval,
            verifier_id="org.gx.meter_energy.test/1",
            verifier_digest="1" * 64,
            verifier_scope="independent_package",
            sandboxed=True,
        )

        def _make_meter_staged(
            subdir: str,
            *,
            csv_delta: float = 0.5,
            beta_b_delta: float = 0.0,
            include_manifest: bool = True,
        ) -> dict[str, tuple[Path, str]]:
            mdir = stage / subdir
            mdir.mkdir(parents=True, exist_ok=True)
            f_json = mdir / "feeder_alpha.json"
            f_csv = mdir / "feeder_alpha.csv"
            f_dup1 = mdir / "feeder_beta_a.json"
            f_dup2 = mdir / "feeder_beta_b.json"
            f_json.write_text('{"feeder":"alpha","delta_kwh":0.0}\n', encoding="utf-8")
            f_csv.write_text(f"feeder,delta_kwh\nalpha,{csv_delta}\n", encoding="utf-8")
            f_dup1.write_text('{"feeder":"beta","delta_kwh":0.0}\n', encoding="utf-8")
            f_dup2.write_text(f'{{"feeder":"beta","delta_kwh":{beta_b_delta}}}\n', encoding="utf-8")
            staged = {
                "feeder_alpha.json": (f_json, _sha256_bytes(f_json.read_bytes())),
                "feeder_alpha.csv": (f_csv, _sha256_bytes(f_csv.read_bytes())),
                "feeder_beta_a.json": (f_dup1, _sha256_bytes(f_dup1.read_bytes())),
                "feeder_beta_b.json": (f_dup2, _sha256_bytes(f_dup2.read_bytes())),
            }
            if include_manifest:
                mf = mdir / "series_manifest.json"
                mf.write_text(json.dumps({
                    "readings": [
                        {"reading_id": "feeder_alpha", "outputs": ["feeder_alpha.json", "feeder_alpha.csv"]},
                        {"reading_id": "feeder_beta_a", "outputs": ["feeder_beta_a.json"]},
                        {"reading_id": "feeder_beta_b", "outputs": ["feeder_beta_b.json"]},
                    ]
                }), encoding="utf-8")
                staged["series_manifest.json"] = (mf, _sha256_bytes(mf.read_bytes()))
            return staged

        # Case A (baseline with provenance): 1 obs across 2 formats (discrepancy=1), 2 distinct IDs same bytes (collision=1), provenance proven (unproven=False)
        staged_base = _make_meter_staged("meter_base", csv_delta=0.5, beta_b_delta=0.0, include_manifest=True)
        rec_nb = ov_nb.assess(
            conn=conn, run_id=run_id, job_id="gxj_nonbio_multirep", capability="meter-energy-balance@1",
            admission={"inputs": []}, manifest_doc=None, staged_files=staged_base,
        )
        obs_base = rec_nb.document["observations_summary"]
        self.assertEqual(obs_base["observed_unit_count"], 3)
        self.assertEqual(obs_base["artifact_count"], 4)
        self.assertEqual(obs_base["representation_discrepancy_count"], 1)
        self.assertEqual(obs_base["identical_byte_collision_count"], 1)
        self.assertFalse(obs_base["independence_unproven"])

        # Case B (factual mutation 1): change ONLY CSV 0.5 -> 0.0 -> discrepancy drops 1 -> 0 while collision stays 1!
        staged_csv_ok = _make_meter_staged("meter_csv_ok", csv_delta=0.0, beta_b_delta=0.0, include_manifest=True)
        obs_csv_ok = ov_nb.assess(
            conn=conn, run_id=run_id, job_id="gxj_nonbio_csv_ok", capability="meter-energy-balance@1",
            admission={"inputs": []}, manifest_doc=None, staged_files=staged_csv_ok,
        ).document["observations_summary"]
        self.assertEqual(obs_csv_ok["representation_discrepancy_count"], 0)
        self.assertEqual(obs_csv_ok["identical_byte_collision_count"], 1)
        self.assertFalse(obs_csv_ok["independence_unproven"])

        # Case C (factual mutation 2): change ONLY beta_b content + real SHA -> collision drops 1 -> 0 while discrepancy stays 1!
        staged_beta_diff = _make_meter_staged("meter_beta_diff", csv_delta=0.5, beta_b_delta=1.25, include_manifest=True)
        obs_beta_diff = ov_nb.assess(
            conn=conn, run_id=run_id, job_id="gxj_nonbio_beta_diff", capability="meter-energy-balance@1",
            admission={"inputs": []}, manifest_doc=None, staged_files=staged_beta_diff,
        ).document["observations_summary"]
        self.assertEqual(obs_beta_diff["representation_discrepancy_count"], 1)
        self.assertEqual(obs_beta_diff["identical_byte_collision_count"], 0)
        self.assertFalse(obs_beta_diff["independence_unproven"])

        # Case D (factual mutation 3): omit provenance manifest (bare unlinked files) -> independence_unproven flips False -> True!
        staged_unlinked = _make_meter_staged("meter_unlinked", csv_delta=0.5, beta_b_delta=0.0, include_manifest=False)
        obs_unlinked = ov_nb.assess(
            conn=conn, run_id=run_id, job_id="gxj_nonbio_unlinked", capability="meter-energy-balance@1",
            admission={"inputs": []}, manifest_doc=None, staged_files=staged_unlinked,
        ).document["observations_summary"]
        self.assertTrue(obs_unlinked["independence_unproven"])
        self.assertEqual(obs_unlinked["independence_unproven_count"], 4)

        # 2) Full host persistence + sealed decode + re-envelope + re-sealed + ReportView/live VerificationRecord round-trip
        pub_map = {
            nm: {"artifact_ref": f"gxa_nb_{i}", "sha256": sha, "run_id": run_id}
            for i, (nm, (_, sha)) in enumerate(sorted(staged_base.items()))
        }
        arts = ArtifactService(conn)
        in_ref = arts.put(
            run_id=run_id, content='{}', kind="json_data",
            media_type="application/json", put_by="test", origin="INGEST",
        ).artifact_ref
        rec_nb_art = arts.put(
            run_id=run_id, content=json.dumps(rec_nb.document, sort_keys=True), kind="json_data",
            media_type="application/json", put_by="test", origin="INGEST",
        )
        settle_ev1 = int(conn.execute("SELECT COALESCE(MAX(event_id), 0) FROM events WHERE run_id=?", (run_id,)).fetchone()[0])
        with store.transaction(conn):
            conn.execute(
                "INSERT INTO jobs(job_id,run_id,capability_id,capability_version,status,idempotency_key,"
                "submit_intent_json,input_manifest_ref,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
                ("gxj_nonbio_multirep", run_id, "meter-energy-balance", "1", "SUCCEEDED",
                 "job:nb:multirep", "{}", in_ref, "2026-12-17T00:00:00Z"),
            )
            consumption_gate.record_receipt_and_eligibility(
                conn, run_id=run_id, job_id="gxj_nonbio_multirep", capability="meter-energy-balance@1",
                receipt_artifact_ref=rec_nb_art.artifact_ref, receipt_sha256=rec_nb_art.sha256,
                receipt_doc=rec_nb.document, published_by_name=pub_map, settlement_event_id=settle_ev1,
            )
        st = job_verification.project_job_verification_state(conn, run_id, "gxj_nonbio_multirep")
        env1 = st.to_envelope_dict()
        sealed1 = st.to_sealed_job_fields()["sci_verification_receipt"]
        self.assertEqual(env1["observations_summary"], obs_base)
        self.assertEqual(sealed1["observations_summary"], obs_base)

        # Codex R01 Finding #1 round-trip: feed sealed sci_verification_receipt back into standard decoder!
        st_decoded = job_verification.project_recorded_verification(
            job_id="gxj_nonbio_multirep", capability="meter-energy-balance@1", receipt=sealed1,
        )
        self.assertIsNotNone(st_decoded)
        self.assertEqual(st_decoded.to_envelope_dict()["observations_summary"], obs_base)
        self.assertEqual(st_decoded.to_sealed_job_fields()["sci_verification_receipt"]["observations_summary"], obs_base)
        vr_sealed = report_view.VerificationRecord(**st_decoded.to_report_record_kwargs())
        self.assertEqual(vr_sealed.observations_summary, obs_base)

        # Negative control: a receipt WITHOUT observations_summary omits the key cleanly across BOTH initial AND sealed-decoded round-trip
        plain_doc = dict(rec_nb.document)
        plain_doc.pop("observations_summary", None)
        plain_doc["job_id"] = "gxj_nonbio_plain"
        rec_plain_art = arts.put(
            run_id=run_id, content=json.dumps(plain_doc, sort_keys=True), kind="json_data",
            media_type="application/json", put_by="test", origin="INGEST",
        )
        settle_ev2 = int(conn.execute("SELECT COALESCE(MAX(event_id), 0) FROM events WHERE run_id=?", (run_id,)).fetchone()[0])
        with store.transaction(conn):
            conn.execute(
                "INSERT INTO jobs(job_id,run_id,capability_id,capability_version,status,idempotency_key,"
                "submit_intent_json,input_manifest_ref,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
                ("gxj_nonbio_plain", run_id, "meter-energy-balance", "1", "SUCCEEDED",
                 "job:nb:plain", "{}", in_ref, "2026-12-17T00:00:00Z"),
            )
            consumption_gate.record_receipt_and_eligibility(
                conn, run_id=run_id, job_id="gxj_nonbio_plain", capability="meter-energy-balance@1",
                receipt_artifact_ref=rec_plain_art.artifact_ref, receipt_sha256=rec_plain_art.sha256,
                receipt_doc=plain_doc, published_by_name=pub_map, settlement_event_id=settle_ev2,
            )
        st_plain = job_verification.project_job_verification_state(conn, run_id, "gxj_nonbio_plain")
        sealed_plain = st_plain.to_sealed_job_fields()["sci_verification_receipt"]
        self.assertNotIn("observations_summary", st_plain.to_envelope_dict())
        self.assertNotIn("observations_summary", sealed_plain)
        st_plain_decoded = job_verification.project_recorded_verification(
            job_id="gxj_nonbio_plain", capability="meter-energy-balance@1", receipt=sealed_plain,
        )
        self.assertNotIn("observations_summary", st_plain_decoded.to_envelope_dict())
        self.assertNotIn("observations_summary", st_plain_decoded.to_sealed_job_fields()["sci_verification_receipt"])
        self.assertIsNone(report_view.VerificationRecord(**st_plain_decoded.to_report_record_kwargs()).observations_summary)

        # Live object_envelope.project_evidence_layers() matches sealed report_view projection bit-for-bit on BOTH jobs!
        _, sealed_vlayer = report_view._project_execution_and_verification({
            "jobs": [
                {"job_id": "gxj_nonbio_multirep", "capability": "meter-energy-balance@1", "status": "SUCCEEDED", **st.to_sealed_job_fields()},
                {"job_id": "gxj_nonbio_plain", "capability": "meter-energy-balance@1", "status": "SUCCEEDED", **st_plain.to_sealed_job_fields()},
            ]
        })
        sealed_by_job = {r.job_id: r for r in sealed_vlayer.receipts}
        live_layers = object_envelope.project_evidence_layers(conn, run_id)
        live_by_job = {r.job_id: r for r in live_layers.verification.receipts}
        self.assertEqual(sealed_by_job["gxj_nonbio_multirep"].observations_summary, obs_base)
        self.assertIsNone(sealed_by_job["gxj_nonbio_plain"].observations_summary)
        self.assertEqual(live_by_job["gxj_nonbio_multirep"], sealed_by_job["gxj_nonbio_multirep"])
        self.assertEqual(live_by_job["gxj_nonbio_plain"], sealed_by_job["gxj_nonbio_plain"])

    def test_02_static_redline_gate_zero_downstream_branching_and_frozen_invariants(self):
        """Lexical/name-level AST call-closure gate on Stage B core + frozen package & contract invariants.

        Scope note (Claude R01): This gate mechanically checks the lexical/name layer across the
        complete module-local call transitive closure reachable from `_evaluate_representation` and
        `verify_observation_groups` (eliminating any helper-function blind spot). Structural and
        document-type independence is enforced behaviorally by `test_03`'s invariance checks.
        """
        from gx_bio_entity import verify_v3

        mod_path = Path(inspect.getsourcefile(verify_v3))
        mod_src = mod_path.read_text(encoding="utf-8")
        mod_tree = ast.parse(mod_src)
        func_nodes = {
            node.name: node
            for node in mod_tree.body
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        }
        # Compute full module-local call transitive closure starting from Stage B entry functions
        closure_names: set[str] = set()
        queue = ["_evaluate_representation", "verify_observation_groups"]
        while queue:
            fn = queue.pop()
            if fn in closure_names or fn not in func_nodes:
                continue
            closure_names.add(fn)
            for sub in ast.walk(func_nodes[fn]):
                if isinstance(sub, ast.Call) and isinstance(sub.func, ast.Name) and sub.func.id in func_nodes:
                    queue.append(sub.func.id)
                elif isinstance(sub, ast.Name) and sub.id in func_nodes:
                    queue.append(sub.id)
        # Confirm closure really reaches Stage B's module-local helpers (non-vacuous)
        self.assertTrue(
            {"_evaluate_representation", "verify_observation_groups", "_match_expected_instance", "_resolve_reference_instance", "_rep_sort_key"}.issubset(closure_names),
            closure_names,
        )
        lines = mod_src.splitlines()
        stage_b_src = "\n".join(
            "\n".join(lines[func_nodes[fn].lineno - 1 : func_nodes[fn].end_lineno])
            for fn in sorted(closure_names)
        )
        low = stage_b_src.lower()
        for forbidden in (
            "nacraft", "rfdpoly", "nampnn", "af3", "alphafold", "protenix", "boltz",
            "colabfold", "rosetta", "rfpeptides", "candidate-cohort", "inference.json", "input_mode",
        ):
            self.assertNotIn(forbidden, low, f"Red-line #3 violation: forbidden token {forbidden!r} found in Stage B call closure {sorted(closure_names)}")

        # org.gx.bio-verifier@3.0.0/plugin.py imports ONLY Python stdlib and carries no duplicate schema files
        v3_dir = gx_config.HARNESS_ROOT / "plugins" / "installed" / "org.gx.bio-verifier" / "3.0.0"
        self.assertEqual(sorted(p.name for p in v3_dir.iterdir()), ["gx_plugin.json", "plugin.py"])
        tree = ast.parse((v3_dir / "plugin.py").read_text(encoding="utf-8"))
        stdlib_names = set(sys.stdlib_module_names) | {"__future__"}
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    self.assertIn(alias.name.split(".")[0], stdlib_names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                self.assertIn(node.module.split(".")[0], stdlib_names)

        # Frozen @1.0.0 and @2.0.0 package digests strictly untouched
        self.assertEqual(
            plugin_catalog.package_digest(gx_config.HARNESS_ROOT / "plugins/installed/org.gx.bio-verifier/1.0.0"),
            _EXPECTED_V1_PKG_DIGEST,
        )
        self.assertEqual(
            plugin_catalog.package_digest(gx_config.HARNESS_ROOT / "plugins/installed/org.gx.bio-verifier/2.0.0"),
            _EXPECTED_V2_PKG_DIGEST,
        )

        # 4 canonical core contract & policy files unchanged
        repo_root = _GX_H.parent
        for rel, exp_sha in _EXPECTED_CONTRACT_SHAS.items():
            self.assertEqual(_sha256_bytes((repo_root / rel).read_bytes()), exp_sha, rel)

        # Zero release catalog invariant problems & zero .pyc under plugins
        self.assertEqual(catalog_invariants.release_catalog_problems(), [])
        pyc_files = list((gx_config.HARNESS_ROOT / "plugins").rglob("*.pyc"))
        self.assertEqual(pyc_files, [])

    def test_03_bio_v3_invariance_dedup_collisions_discrepancies_and_omitted_binder_chain(self):
        """Option 2B core invariants: rename/permutation invariance, omitted binder_chain, ATP/LIG discrepancy, byte collision, unproven independence, and negative controls."""
        from gx_bio_entity import verify_v3

        schema_path = gx_config.HARNESS_ROOT / "contracts" / "science_io.schema.json"
        contract_schemas = {"science_io": {"path": str(schema_path), "sha256": _sha256_bytes(schema_path.read_bytes())}}
        pkg_digest_path = gx_config.HARNESS_ROOT / "gx_core" / "capabilities" / "pkg_digest.py"
        pkg_helper = {"module_path": str(pkg_digest_path), "sha256": _sha256_bytes(pkg_digest_path.read_bytes())}

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)

            # 1) Monomer / apo RNA (no declared roles): MUST OMIT binder_chain completely!
            apo_cif, apo_sha = _write_cif_rna_and_ligand(root / "apo.cif", rna_seq="AGCU", ligand_comp=None)
            apo_inf = root / "apo_inference.json"
            apo_inf.write_text(json.dumps({
                "schema": "gx.protenix_fold/1",
                "predictions": [{"entry": "apo_rna", "seed": "101", "rank": 0, "cif": "structures/apo.cif", "cif_sha256": apo_sha}],
            }), encoding="utf-8")
            apo_req = [{"name": "apo_rna", "sequences": [{"rnaSequence": {"id": ["A"], "sequence": "AGCU"}}]}]
            r_apo = verify_v3.verify_staged_job_v3(
                job_id="gxj_apo", run_id="gxr_test", capability="protenix-v2-fold@2",
                staged_files={"inference.json": (apo_inf, _sha256_bytes(apo_inf.read_bytes())), "structures/apo.cif": (apo_cif, apo_sha)},
                request_doc=apo_req, contract_schemas=contract_schemas, pkg_digest_helper=pkg_helper,
            )
            self.assertEqual(r_apo["overall_scientific_verdict"], "VERIFIED")
            self.assertFalse(r_apo["observations_summary"]["roles_declared"])
            self.assertIsNone(r_apo["observations_summary"]["min_heavy_atom_dist_A"])
            self.assertIsNone(r_apo["observations_summary"]["severe_clash_count"])
            for rec in list(r_apo["layer3_coordinate_recomputation"]["per_observation"].values()) + list(r_apo["layer3_coordinate_recomputation"]["per_file"].values()):
                self.assertNotIn("binder_chain", rec)
                self.assertEqual(rec["role_checks_status"], "NOT_APPLICABLE")

            # 2) ATP (.cif) vs LIG (.pdb) under SAME evaluation_id + steric clash (1.5 A) -> 1 obs, 2 artifacts, zero double-count, discrepancy logged, NOT blocked!
            cif_cl, cif_cl_sha = _write_cif_rna_and_ligand(root / "clash.cif", rna_seq="AGCU", ligand_comp="ATP", ligand_offset_x=1.5)
            pdb_cl, pdb_cl_sha = _write_pdb_rna_and_ligand(root / "clash.pdb", rna_seq="AGCU", ligand_comp="LIG", ligand_offset_x=1.5)
            cohort_p = root / "candidate-cohort.json"
            cohort_doc = {
                "schema": "gx.candidate_cohort/4",
                "cohort_id": "synth-atp-lig",
                "target_id": "atp-target",
                "eval_role": "generation",
                "conditioning_applied": {"polymer_type": "rna"},
                "produced_by": {
                    "capability": "nacraft-aptamer-design@2",
                    "env_id": "gx-nacraft",
                    "model_identity": {"model": "nacraft", "architecture_family": "boltz1", "stage_role": "generation"},
                    "randomness": {"mode": "seeded", "seed": 7},
                },
                "denominators": {"generated": 1, "evaluated": 1, "passed": 1},
                "candidates": [{
                    "candidate_id": "c0",
                    "member_id": "c0",
                    "evaluation_id": "eval_c0",
                    "sequence": "AGCU",
                    "chemistry": "linear",
                    "chain_mapping": {"binder_chain": "A", "receptor_chains": ["B"]},
                    "structure": {"artifact_ref": "structures/c0.cif", "format": "mmcif", "sha256": cif_cl_sha},
                    "conformer_members": [{
                        "member_id": "c0",
                        "evaluation_id": "eval_c0",
                        "canonical_entity_key": "AGCU",
                        "conformer_structure_sha256": pdb_cl_sha,
                        "evaluation_lineage": {
                            "evaluation_id": "eval_c0",
                            "stage": "generation",
                            "canonical_entity_key": "AGCU",
                            "member_id": "c0",
                            "conformer_structure_sha256": pdb_cl_sha,
                        },
                        "topology_evidence": {
                            "input_closure_requirement": {"chemistry": "linear", "cyclic_requested": False, "source": "nacraft-aptamer-design@2"},
                            "raw_model_connectivity": {
                                "present": False,
                                "declared_connections": 0,
                                "connection_ids": [],
                                "inspected_before_gx_annotation": True,
                                "source_artifact": "structures/c0.pdb",
                                "raw_structure_sha256": pdb_cl_sha,
                                "annotated_structure_sha256": pdb_cl_sha,
                            },
                            "gx_added_annotation": {"appended": False, "counts_as_independent_evidence": False, "reason": "linear_polymer"},
                            "coordinate_measured_closure": {"atom_pair": None, "raw_bond_length_angstrom": None, "accepted_range_angstrom": None, "in_range": False},
                        },
                        "structure": {"artifact_ref": "structures/c0.pdb", "format": "pdb", "sha256": pdb_cl_sha},
                    }],
                }],
            }
            cohort_p.write_text(json.dumps(cohort_doc), encoding="utf-8")
            target_spec = {"schema": "gx.target_spec/1", "target_entities": [{"type": "ligand", "id": "L", "ccd": "ATP"}]}
            r_multirep = verify_v3.verify_staged_job_v3(
                job_id="gxj_mr", run_id="gxr_test", capability="nacraft-aptamer-design@2",
                staged_files={
                    "candidate-cohort.json": (cohort_p, _sha256_bytes(cohort_p.read_bytes())),
                    "structures/c0.cif": (cif_cl, cif_cl_sha),
                    "structures/c0.pdb": (pdb_cl, pdb_cl_sha),
                },
                target_spec=target_spec, contract_schemas=contract_schemas, pkg_digest_helper=pkg_helper,
            )
            obs_mr = r_multirep["observations_summary"]
            self.assertEqual(r_multirep["overall_scientific_verdict"], "VERIFIED")
            self.assertEqual(obs_mr["observed_unit_count"], 1)
            self.assertEqual(obs_mr["artifact_count"], 2)
            # Single-rep clash count (NOT 2x!)
            single_cif_clashes = r_multirep["layer3_coordinate_recomputation"]["per_file"]["structures/c0.cif"]["all_atom_geometry"]["severe_clash_count"]
            self.assertGreater(single_cif_clashes, 0)
            self.assertEqual(obs_mr["severe_clash_count"], single_cif_clashes)
            self.assertEqual(r_multirep["layer3_coordinate_recomputation"]["total_cross_interface_severe_clashes"], single_cif_clashes)
            self.assertLess(obs_mr["min_heavy_atom_dist_A"], 2.0)
            disc_fields = {d["field"] for d in obs_mr["representation_discrepancies"]}
            self.assertIn("ligand_comp_ids", disc_fields)
            elig_by_out = {e["output_name"]: e["eligibility_status"] for e in r_multirep["consumption_eligibility"]}
            self.assertEqual(elig_by_out["structures/c0.cif"], "ELIGIBLE")
            self.assertEqual(elig_by_out["structures/c0.pdb"], "INELIGIBLE_UNASSESSED")

            # 3) Downstream invariance: renaming files & reversing staged order yields identical observations
            r_perm = verify_v3.verify_staged_job_v3(
                job_id="gxj_mr", run_id="gxr_test", capability="nacraft-aptamer-design@2",
                staged_files={
                    "structures/c0.pdb": (pdb_cl, pdb_cl_sha),
                    "structures/c0.cif": (cif_cl, cif_cl_sha),
                    "candidate-cohort.json": (cohort_p, _sha256_bytes(cohort_p.read_bytes())),
                },
                target_spec=target_spec, contract_schemas=contract_schemas, pkg_digest_helper=pkg_helper,
            )
            self.assertEqual(r_perm["observations_summary"], obs_mr)
            self.assertEqual(r_perm["overall_scientific_verdict"], r_multirep["overall_scientific_verdict"])

            # 4) Two distinct declared sample IDs with IDENTICAL file bytes -> 2 obs + identical_byte_collisions!
            dup_cif, dup_sha = _write_cif_rna_and_ligand(root / "dup.cif", rna_seq="AGCU", ligand_comp="ATP", ligand_offset_x=4.5)
            dup_cif2 = root / "dup_copy.cif"
            shutil.copy2(dup_cif, dup_cif2)
            dup_inf = root / "dup_inf.json"
            dup_inf.write_text(json.dumps({
                "schema": "gx.protenix_fold/1",
                "predictions": [
                    {"entry": "s1", "seed": "101", "rank": 0, "cif": "structures/s1_sample_0.cif", "cif_sha256": dup_sha},
                    {"entry": "s1", "seed": "102", "rank": 0, "cif": "structures/s1_sample_1.cif", "cif_sha256": dup_sha},
                ],
            }), encoding="utf-8")
            dup_req = [{"name": "s1", "sequences": [{"rnaSequence": {"id": ["A"], "sequence": "AGCU"}}, {"ligand": {"id": ["B"], "ligand": "CCD_ATP"}}]}]
            r_dup = verify_v3.verify_staged_job_v3(
                job_id="gxj_dup", run_id="gxr_test", capability="protenix-v2-fold@2",
                staged_files={
                    "inference.json": (dup_inf, _sha256_bytes(dup_inf.read_bytes())),
                    "structures/s1_sample_0.cif": (dup_cif, dup_sha),
                    "structures/s1_sample_1.cif": (dup_cif2, dup_sha),
                },
                request_doc=dup_req, contract_schemas=contract_schemas, pkg_digest_helper=pkg_helper,
            )
            self.assertEqual(r_dup["observations_summary"]["observed_unit_count"], 2)
            self.assertEqual(r_dup["observations_summary"]["identical_byte_collision_count"], 1)
            self.assertEqual(r_dup["observations_summary"]["identical_byte_collisions"][0]["sha256"], dup_sha)

            # 5) Bare unlinked staged files -> independence_unproven=True!
            r_bare = verify_v3.verify_staged_job_v3(
                job_id="gxj_bare", run_id="gxr_test", capability="protenix-v2-fold@2",
                staged_files={"alpha.cif": (dup_cif, dup_sha), "beta.cif": (apo_cif, apo_sha)},
                request_doc=None, contract_schemas=contract_schemas, pkg_digest_helper=pkg_helper,
            )
            self.assertTrue(r_bare["observations_summary"]["independence_unproven"])
            self.assertEqual(r_bare["observations_summary"]["independence_unproven_count"], 2)

            # 6) Negative controls: ligand mismatch (ADP when ATP requested) & sequence mutation -> CONTRADICTED!
            adp_cif, adp_sha = _write_cif_rna_and_ligand(root / "adp.cif", rna_seq="AGCU", ligand_comp="ADP", ligand_offset_x=4.5)
            bad_inf = root / "bad_inf.json"
            bad_inf.write_text(json.dumps({
                "schema": "gx.protenix_fold/1",
                "predictions": [{"entry": "s1", "seed": "101", "rank": 0, "cif": "structures/adp.cif", "cif_sha256": adp_sha}],
            }), encoding="utf-8")
            r_bad_lig = verify_v3.verify_staged_job_v3(
                job_id="gxj_badlig", run_id="gxr_test", capability="protenix-v2-fold@2",
                staged_files={"inference.json": (bad_inf, _sha256_bytes(bad_inf.read_bytes())), "structures/adp.cif": (adp_cif, adp_sha)},
                request_doc=dup_req, contract_schemas=contract_schemas, pkg_digest_helper=pkg_helper,
            )
            self.assertEqual(r_bad_lig["overall_scientific_verdict"], "CONTRADICTED")
            self.assertEqual(r_bad_lig["consumption_eligibility"][0]["eligibility_status"], "INELIGIBLE_CONTRADICTED")

            mut_cif, mut_sha = _write_cif_rna_and_ligand(root / "mut.cif", rna_seq="GGCU", ligand_comp="ATP", ligand_offset_x=4.5)
            mut_inf = root / "mut_inf.json"
            mut_inf.write_text(json.dumps({
                "schema": "gx.protenix_fold/1",
                "predictions": [{"entry": "s1", "seed": "101", "rank": 0, "cif": "structures/mut.cif", "cif_sha256": mut_sha}],
            }), encoding="utf-8")
            r_bad_seq = verify_v3.verify_staged_job_v3(
                job_id="gxj_badseq", run_id="gxr_test", capability="protenix-v2-fold@2",
                staged_files={"inference.json": (mut_inf, _sha256_bytes(mut_inf.read_bytes())), "structures/mut.cif": (mut_cif, mut_sha)},
                request_doc=dup_req, contract_schemas=contract_schemas, pkg_digest_helper=pkg_helper,
            )
            self.assertEqual(r_bad_seq["overall_scientific_verdict"], "CONTRADICTED")
            self.assertEqual(r_bad_seq["consumption_eligibility"][0]["eligibility_status"], "INELIGIBLE_CONTRADICTED")

            # 7) All-modality proof: real 6BEN head-to-tail cyclic + D-AA macrocycle (positive + mirrored + broken ring)
            import gemmi
            import gx_bio_entity as gbe

            fix_6ben = gx_config.HARNESS_ROOT / "tests/fixtures/phase1_portable/6ben"
            cif_6ben = fix_6ben / "6BEN.cif"
            tspec_6ben = json.loads((fix_6ben / "target-6ben.json").read_text(encoding="utf-8"))
            b6 = gbe.parse_structure(cif_6ben)
            p_inst = b6.polymers()[0]

            def _mc_cohort(job_id: str, rel: str, sha: str) -> dict:
                return gbe.build_cohort_v4(
                    job_id=job_id,
                    capability="rfpeptides-macrocycle@1",
                    stage="evaluation",
                    architecture_family="af3",
                    stage_role="evaluation",
                    candidates=[{
                        "candidate_id": "mc_6ben",
                        "sequence": p_inst.sequence,
                        "polymer_type": "protein",
                        "rank": 1,
                        "states": [{
                            "state_index": 0,
                            "evaluation_id": "mc_6ben:s0",
                            "member_id": "mc_6ben",
                            "files": [{"format": "cif", "path": rel, "sha256": sha}],
                            "scores": [{"metric": "iptm", "value": 0.9, "unit": "probability", "scope": {"self_assessment": False}}],
                            "raw_measurements": {"iptm": 0.9},
                            "chain_mapping": {"binder_chain": p_inst.auth_asym_id, "receptor_chains": []},
                            "chemical_identity": {"confirmed": True, "polymer_type": "protein", "comp_ids": list(p_inst.comp_ids)},
                        }],
                    }],
                )

            st_m1 = gemmi.read_structure(str(cif_6ben))
            while len(st_m1) > 1:
                del st_m1[1]
            mc_ok = root / "6ben_m1.cif"
            st_m1.make_mmcif_document().write_file(str(mc_ok))
            mc_ok_sha = _sha256_bytes(mc_ok.read_bytes())
            cp_ok = root / "mc_coh_ok.json"
            cp_ok.write_text(json.dumps(_mc_cohort("gxj_mc_ok", "structures/6ben_m1.cif", mc_ok_sha)), encoding="utf-8")
            r_mc_ok = verify_v3.verify_staged_job_v3(
                job_id="gxj_mc_ok", run_id="gxr_test", capability="rfpeptides-macrocycle@1",
                staged_files={
                    "candidate-cohort.json": (cp_ok, _sha256_bytes(cp_ok.read_bytes())),
                    "structures/6ben_m1.cif": (mc_ok, mc_ok_sha),
                },
                target_spec=tspec_6ben, contract_schemas=contract_schemas, pkg_digest_helper=pkg_helper,
            )
            rec_mc_ok = r_mc_ok["layer3_coordinate_recomputation"]["per_file"]["structures/6ben_m1.cif"]
            self.assertEqual(r_mc_ok["overall_scientific_verdict"], "VERIFIED")
            self.assertEqual(rec_mc_ok["closure"]["verdict"], "PASS")
            self.assertEqual(rec_mc_ok["chirality"]["verdict"], "PASS")

            st_mir = gemmi.read_structure(str(mc_ok))
            for res in st_mir[0][p_inst.auth_asym_id]:
                for atom in res:
                    atom.pos = gemmi.Position(-atom.pos.x, atom.pos.y, atom.pos.z)
            mc_mir = root / "6ben_mirrored.cif"
            st_mir.make_mmcif_document().write_file(str(mc_mir))
            mc_mir_sha = _sha256_bytes(mc_mir.read_bytes())
            cp_mir = root / "mc_coh_mir.json"
            cp_mir.write_text(json.dumps(_mc_cohort("gxj_mc_mir", "structures/6ben_mirrored.cif", mc_mir_sha)), encoding="utf-8")
            r_mc_mir = verify_v3.verify_staged_job_v3(
                job_id="gxj_mc_mir", run_id="gxr_test", capability="rfpeptides-macrocycle@1",
                staged_files={
                    "candidate-cohort.json": (cp_mir, _sha256_bytes(cp_mir.read_bytes())),
                    "structures/6ben_mirrored.cif": (mc_mir, mc_mir_sha),
                },
                target_spec=tspec_6ben, contract_schemas=contract_schemas, pkg_digest_helper=pkg_helper,
            )
            self.assertEqual(r_mc_mir["overall_scientific_verdict"], "CONTRADICTED")
            self.assertEqual(
                r_mc_mir["layer3_coordinate_recomputation"]["per_file"]["structures/6ben_mirrored.cif"]["chirality"]["verdict"],
                "FAIL",
            )

            st_brk = gemmi.read_structure(str(mc_ok))
            poly_res = [r for r in st_brk[0][p_inst.auth_asym_id] if r.name in set(p_inst.comp_ids)]
            for atom in poly_res[-1]:
                atom.pos = gemmi.Position(atom.pos.x + 8.0, atom.pos.y, atom.pos.z)
            mc_brk = root / "6ben_broken.cif"
            st_brk.make_mmcif_document().write_file(str(mc_brk))
            mc_brk_sha = _sha256_bytes(mc_brk.read_bytes())
            cp_brk = root / "mc_coh_brk.json"
            cp_brk.write_text(json.dumps(_mc_cohort("gxj_mc_brk", "structures/6ben_broken.cif", mc_brk_sha)), encoding="utf-8")
            r_mc_brk = verify_v3.verify_staged_job_v3(
                job_id="gxj_mc_brk", run_id="gxr_test", capability="rfpeptides-macrocycle@1",
                staged_files={
                    "candidate-cohort.json": (cp_brk, _sha256_bytes(cp_brk.read_bytes())),
                    "structures/6ben_broken.cif": (mc_brk, mc_brk_sha),
                },
                target_spec=tspec_6ben, contract_schemas=contract_schemas, pkg_digest_helper=pkg_helper,
            )
            self.assertEqual(r_mc_brk["overall_scientific_verdict"], "CONTRADICTED")
            self.assertEqual(
                r_mc_brk["layer3_coordinate_recomputation"]["per_file"]["structures/6ben_broken.cif"]["closure"]["verdict"],
                "FAIL",
            )

    def test_04_run1_real_staged_nacraft_af3_protenix_offline_replay_under_v3(self):
        """End-to-end offline replay of Run 1's actual staged NACraft, AF3 (1- & 3-sample), and Protenix (3-entry) jobs through org.gx.bio-verifier@3.0.0."""
        self.assertTrue(_RUN1_DB.is_file(), f"Run 1 archive DB required for real replay: {_RUN1_DB}")
        ov = _make_v3_verifier()

        stage = Path(self.enterContext(tempfile.TemporaryDirectory()))
        old_env = os.environ.get("GX_STATE_DIR")
        os.environ["GX_STATE_DIR"] = str(_RUN1_DB.parent)
        try:
            ro_conn = self.enterContext(closing(sqlite3.connect(f"file:{_RUN1_DB}?mode=ro&immutable=1", uri=True)))
            ro_conn.row_factory = sqlite3.Row
            arts = ArtifactService(ro_conn)

            # Copy Run 1's gx.db into temp scratch so real runs/jobs rows satisfy FK constraints cleanly!
            replay_db = stage / "replay.db"
            shutil.copy2(_RUN1_DB, replay_db)
            mem_conn = self.enterContext(closing(store.open_store(replay_db)))

            cases = [
                ("nacraft", "nacraft-aptamer-design@2", "gxj_01m9ztsfn1v891d5tp", 1, 2, True, 1.413, 12),
                ("af3_single", "af3-fold@3", "gxj_01m9zvh8nvfrt8p6gp", 1, 2, False, 2.5739, 0),
                ("af3_3sample", "af3-fold@3", "gxj_01m9zx9frrmmgkmw75", 3, 4, False, 1.9239, 2),
                ("protenix_3entry", "protenix-v2-fold@2", "gxj_01m9zw31pwkrw8sq35", 3, 3, False, 1.7854, 1),
            ]
            for label, cap, jid, exp_obs, exp_arts, exp_roles, exp_dist, exp_clashes in cases:
                with self.subTest(job=label):
                    man = exec_manifest.read_manifest(ro_conn, jid)
                    adm = man["admission"]
                    jdir = stage / label
                    staged: dict[str, tuple[Path, str]] = {}
                    for r in ro_conn.execute(
                        "SELECT artifact_ref, rel_path, sha256 FROM artifacts WHERE job_id=? AND rel_path LIKE 'files/%'",
                        (jid,),
                    ).fetchall():
                        out_name = r["rel_path"][len("files/"):]
                        dst = jdir / out_name
                        dst.parent.mkdir(parents=True, exist_ok=True)
                        dst.write_bytes(arts.read_bytes(r["artifact_ref"]))
                        staged[out_name] = (dst, r["sha256"])

                    rec = ov.assess(
                        conn=ro_conn, run_id=_RUN1_ID, job_id=jid, capability=cap,
                        admission=adm, manifest_doc=None, staged_files=staged,
                    )
                    doc = rec.document
                    self.assertEqual(doc["overall_scientific_verdict"], "VERIFIED")
                    self.assertEqual(doc["operator_version"], "org.gx.bio-verifier/3.0.0")
                    self.assertNotIn("head_tail_distance", json.dumps(doc))
                    obs = doc["observations_summary"]
                    self.assertEqual(obs["observed_unit_count"], exp_obs)
                    self.assertEqual(obs["artifact_count"], exp_arts)
                    self.assertEqual(obs["roles_declared"], exp_roles)
                    self.assertAlmostEqual(obs["min_heavy_atom_dist_A"], exp_dist, places=3)
                    self.assertEqual(obs["severe_clash_count"], exp_clashes)

                    if not exp_roles:
                        for v in doc["layer3_coordinate_recomputation"]["per_observation"].values():
                            self.assertNotIn("binder_chain", v)
                    else:
                        self.assertIn("ligand_comp_ids", {d["field"] for d in obs["representation_discrepancies"]})

                    # Round-trip into consumption_gate + projection
                    pub_map = {
                        nm: {"artifact_ref": f"gxa_{label}_{i}", "sha256": sha, "run_id": _RUN1_ID}
                        for i, (nm, (_, sha)) in enumerate(sorted(staged.items()))
                    }
                    with store.transaction(mem_conn):
                        consumption_gate.record_receipt_and_eligibility(
                            mem_conn, run_id=_RUN1_ID, job_id=jid, capability=cap,
                            receipt_artifact_ref=f"gxa_rec_{label}", receipt_sha256="3" * 64,
                            receipt_doc=doc, published_by_name=pub_map, settlement_event_id=10,
                        )
                    proj = job_verification.project_job_verification_state(mem_conn, _RUN1_ID, jid)
                    self.assertEqual(proj.overall_verdict, "VERIFIED")
                    self.assertEqual(proj.to_envelope_dict()["observations_summary"]["severe_clash_count"], exp_clashes)
        finally:
            if old_env is None:
                os.environ.pop("GX_STATE_DIR", None)
            else:
                os.environ["GX_STATE_DIR"] = old_env

    def test_05_six_undeclared_fallback_methods_case_by_case_baseline_parity(self):
        """Codex R03 BLOCK requirement: compare ALL 6 active undeclared gx.method_contract/1 methods case-by-case against pinned baseline 61ba99ef."""
        wp = json.loads((gx_config.HARNESS_ROOT / "config/workflow_packages.json").read_text(encoding="utf-8"))
        undeclared: list[tuple[str, dict]] = []
        for row in wp["plugins"]:
            pdir = gx_config.HARNESS_ROOT / "plugins/installed" / row["path"]
            for mf in sorted((pdir / "methods").glob("*.json")) if (pdir / "methods").is_dir() else ():
                m = json.loads(mf.read_text(encoding="utf-8")).get("manifest") or {}
                if "gx.method_contract/1" in (m.get("applicable_domain") or {}) and manifest_verifier_decl(m) is None:
                    undeclared.append((f"{m['capability_id']}@{m['version']}", m))
        undeclared.sort(key=lambda x: x[0])
        self.assertEqual(len(undeclared), 22, [c for c, _ in undeclared])

        # Build representative staged inputs per undeclared method using EACH method's actual declared outputs
        probe_script = r"""
import json, sys
from pathlib import Path
sys.path.insert(0, str(Path(sys.argv[1]) / "gx-h"))
from gx_core.jobs import verification as job_verification
from gx_core.persistence import store

cases = json.loads(Path(sys.argv[2]).read_text(encoding="utf-8"))
db_path = Path(sys.argv[3])
conn = store.open_store(db_path)
out = {}
try:
    for item in cases:
        cap = item["capability"]
        staged = {k: (Path(v[0]), v[1]) for k, v in item["staged_files"].items()}
        docs_out = {k: (v[0], v[1]) for k, v in item["documents_out"].items()}
        ver, early = job_verification.resolve_for_job(
            conn, run_id="gxr_parity", job_id=item["job_id"], capability=cap,
            manifest_doc=item["manifest"], staged_files=staged, admission={"inputs": []},
        )
        res = early if early is not None else ver.assess(
            conn=conn, run_id="gxr_parity", job_id=item["job_id"], capability=cap,
            admission={"inputs": []}, manifest_doc=item["manifest"],
            raw_outputs=item["raw_outputs"], documents_out=docs_out,
            staged_files=staged, staged_docs={}, bound_outputs={},
        )
        if isinstance(res, job_verification.NotApplicable):
            out[cap] = {"kind": "NotApplicable", "reason": res.reason, "operator_version": ver.operator_version if ver else None}
        else:
            doc = res.document
            out[cap] = {
                "kind": "Receipt",
                "verdict": doc.get("overall_scientific_verdict"),
                "operator_version": doc.get("operator_version"),
                "eligibility_count": len(doc.get("consumption_eligibility") or ()),
                "evaluation_error": bool(doc.get("evaluation_error")),
            }
finally:
    conn.close()
print(json.dumps(out, sort_keys=True))
"""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            sample_json = root / "report.json"
            sample_json.write_text('{"ok": true}\n', encoding="utf-8")
            jsha = _sha256_bytes(sample_json.read_bytes())
            cif_p = gx_config.HARNESS_ROOT / "tests/fixtures/phase1_portable/6ben/af3_refolded.cif"
            csha = _sha256_bytes(cif_p.read_bytes())
            coh_doc = {
                "schema": "gx.candidate_cohort/4",
                "cohort_id": "u-mpnn",
                "target_id": "t1",
                "eval_role": "sequence_design",
                "produced_by": {
                    "capability": "mpnn-sequence-design@4",
                    "env_id": "gx-mpnn",
                    "model_identity": {"model": "mpnn", "architecture_family": "proteinmpnn", "stage_role": "sequence_design"},
                    "randomness": {"mode": "seeded", "seed": 1},
                },
                "denominators": {"generated": 1, "evaluated": 1, "passed": 1},
                "candidates": [{
                    "candidate_id": "c1",
                    "member_id": "c1",
                    "sequence": "ACDEF",
                    "chemistry": "linear",
                    "chain_mapping": {"binder_chain": "A", "receptor_chains": []},
                    "structure": {"artifact_ref": "structures/c1.cif", "format": "mmcif", "sha256": csha},
                }],
            }
            coh_p = root / "candidate-cohort.json"
            coh_p.write_text(json.dumps(coh_doc), encoding="utf-8")
            coh_sha = _sha256_bytes(coh_p.read_bytes())

            case_payload = []
            for idx, (cap, mdoc) in enumerate(undeclared):
                raw_outputs = []
                staged_files: dict[str, list[str]] = {}
                documents_out: dict[str, list] = {}
                for o in mdoc.get("outputs") or ():
                    if not isinstance(o, dict) or not o.get("name"):
                        continue
                    nm = o["name"]
                    ak = str(o.get("artifact_kind") or o.get("kind") or "")
                    raw_outputs.append({"name": nm, "artifact_kind": ak, "kind": ak, "role": str(o.get("role") or "")})
                    if nm == "candidate-cohort.json":
                        staged_files[nm] = [str(coh_p), coh_sha]
                        staged_files["structures/c1.cif"] = [str(cif_p), csha]
                        documents_out[nm] = [ak, coh_doc]
                    elif nm.endswith(".cif"):
                        staged_files[nm] = [str(cif_p), csha]
                    else:
                        staged_files[nm] = [str(sample_json), jsha]
                        if nm.endswith(".json"):
                            documents_out[nm] = [ak, {"ok": True}]
                case_payload.append({
                    "capability": cap,
                    "job_id": f"gxj_u_{idx}",
                    "manifest": mdoc,
                    "raw_outputs": raw_outputs,
                    "documents_out": documents_out,
                    "staged_files": staged_files,
                })
            cases_file = root / "cases.json"
            cases_file.write_text(json.dumps(case_payload), encoding="utf-8")

            # Run on candidate tree
            cand_proc = subprocess.run(
                [sys.executable, "-B", "-c", probe_script, str(_GX_H.parent), str(cases_file), str(root / "cand.db")],
                capture_output=True, text=True, timeout=60, check=True,
            )
            cand_res = json.loads(cand_proc.stdout.strip().splitlines()[-1])

            # Extract baseline 61ba99ef gx_core + config read-only via git archive (never depends on mutable prod checkout!)
            base_tree = root / "baseline_repo"
            base_tree.mkdir()
            arc = subprocess.run(
                ["git", "-C", str(_GX_H.parent), "archive", _STAGE1_BASELINE, "gx-h/gx_core", "gx-h/config"],
                capture_output=True, check=True,
            )
            subprocess.run(["tar", "-x", "-C", str(base_tree)], input=arc.stdout, check=True)
            for sub in ("adapters", "contracts", "gx_libs", "plugins"):
                os.symlink(_GX_H / sub, base_tree / "gx-h" / sub)

            base_proc = subprocess.run(
                [sys.executable, "-B", "-c", probe_script, str(base_tree), str(cases_file), str(root / "base.db")],
                capture_output=True, text=True, timeout=60, check=True,
            )
            base_res = json.loads(base_proc.stdout.strip().splitlines()[-1])

            self.assertEqual(cand_res, base_res, f"Case-by-case fallback drift:\ncand={cand_res}\nbase={base_res}")
            # Non-vacuous check: BOTH NotApplicable AND Receipt outcomes are actively exercised across the 6 methods!
            observed_kinds = {row["kind"] for row in cand_res.values()}
            self.assertEqual(observed_kinds, {"NotApplicable", "Receipt"}, cand_res)
            self.assertEqual(cand_res["macrocycle-target-prep@6"]["kind"], "Receipt")
            self.assertEqual(cand_res["macrocycle-target-prep@6"]["verdict"], "VERIFIED")
            self.assertEqual(cand_res["mpnn-sequence-design@4"]["kind"], "Receipt")
            for cap, row in cand_res.items():
                if row["kind"] == "Receipt":
                    self.assertFalse(row["evaluation_error"], (cap, row))

    def test_06_v2_semantic_invariance_and_v1_content_independence_vs_stage1_baseline(self):
        """Honest G2 separation: v1 opver remains constant and v2 verdicts/eligibility/layer1-3 stay identical vs 61ba99ef while lib_sha updates."""
        schema_path = gx_config.HARNESS_ROOT / "contracts" / "science_io.schema.json"
        pkg_digest_path = gx_config.HARNESS_ROOT / "gx_core" / "capabilities" / "pkg_digest.py"
        pkg_helper = {"module_path": str(pkg_digest_path), "sha256": _sha256_bytes(pkg_digest_path.read_bytes())}

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            # Extract pinned 61ba99ef gx_bio_entity package via git archive
            base_src = root / "base_stage1"
            base_src.mkdir()
            arc = subprocess.run(
                ["git", "-C", str(_GX_H.parent), "archive", _STAGE1_BASELINE, "gx-h/gx_libs/gx_bio_entity_pkg/src/gx_bio_entity"],
                capture_output=True, check=True,
            )
            subprocess.run(["tar", "-x", "-C", str(base_src)], input=arc.stdout, check=True)
            base_py_src = base_src / "gx-h/gx_libs/gx_bio_entity_pkg/src"

            cif_p, csha = _write_cif_rna_and_ligand(root / "c0.cif", rna_seq="AGCU", ligand_comp="ATP")
            cohort_p = root / "candidate-cohort.json"
            cohort_p.write_text(json.dumps({
                "schema": "gx.candidate_cohort/4",
                "cohort_id": "v2-inv",
                "target_id": "t0",
                "eval_role": "generation",
                "produced_by": {
                    "capability": "nacraft-aptamer-design@1",
                    "env_id": "gx-nacraft",
                    "model_identity": {"model": "nacraft", "architecture_family": "boltz1", "stage_role": "generation"},
                    "randomness": {"mode": "seeded", "seed": 1},
                },
                "denominators": {"generated": 1, "evaluated": 1, "passed": 1},
                "candidates": [{
                    "candidate_id": "c0",
                    "member_id": "c0",
                    "polymer_type": "rna",
                    "sequence": "AGCU",
                    "chemistry": "linear",
                    "chain_mapping": {"binder_chain": "A", "receptor_chains": ["B"]},
                    "structure": {"artifact_ref": "structures/c0.cif", "format": "mmcif", "sha256": csha},
                }],
            }), encoding="utf-8")
            staged = {
                "candidate-cohort.json": [str(cohort_p), _sha256_bytes(cohort_p.read_bytes())],
                "structures/c0.cif": [str(cif_p), csha],
            }
            payload_v2 = {
                "verifier_mode": "v2",
                "verifier_id": "org.gx.bio.structure_verifier/2",
                "operator_version": "org.gx.bio-verifier/2.0.0",
                "job_id": "gxj_v2_inv",
                "run_id": "gxr_v2_inv",
                "capability": "nacraft-aptamer-design@1",
                "staged_files": staged,
                "target_spec": None,
                "evaluation_criteria": None,
                "criteria_sha256": "",
                "reference_structure_path": None,
                "contract_schemas": {"science_io": {"path": str(schema_path), "sha256": _sha256_bytes(schema_path.read_bytes())}},
                "pkg_digest_helper": pkg_helper,
            }
            cand_v2 = json.loads(subprocess.run(
                [sys.executable, "-I", "-B", "-m", "gx_bio_entity.verify_cli"],
                input=json.dumps(payload_v2), capture_output=True, text=True, timeout=60, check=True,
            ).stdout)
            base_v2 = json.loads(subprocess.run(
                [sys.executable, "-B", "-m", "gx_bio_entity.verify_cli"],
                input=json.dumps(payload_v2),
                env={**os.environ, "PYTHONPATH": str(base_py_src), "PYTHONDONTWRITEBYTECODE": "1"},
                capture_output=True, text=True, timeout=60, check=True,
            ).stdout)

            def _strip_sha(d: dict) -> dict:
                c = json.loads(json.dumps(d))
                c.pop("verifier_library_sha256", None)
                if isinstance(c.get("layer1_frozen_intent"), dict):
                    c["layer1_frozen_intent"].pop("verifier_library_sha256", None)
                return c

            self.assertEqual(_strip_sha(cand_v2), _strip_sha(base_v2))
            self.assertNotEqual(cand_v2["verifier_library_sha256"], base_v2["verifier_library_sha256"])

            # v1 opver stays strictly content-independent
            payload_v1 = {**payload_v2, "verifier_mode": "v1", "verifier_id": "org.gx.bio.structure_verifier/1", "operator_version": None}
            cand_v1 = json.loads(subprocess.run(
                [sys.executable, "-I", "-B", "-m", "gx_bio_entity.verify_cli"],
                input=json.dumps(payload_v1), capture_output=True, text=True, timeout=60, check=True,
            ).stdout)
            self.assertEqual(cand_v1["operator_version"], "org.gx.bio-verifier/1.0.0+gx.bio_entity/1.0.0")


if __name__ == "__main__":
    unittest.main()
