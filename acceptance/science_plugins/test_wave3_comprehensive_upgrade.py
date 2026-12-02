"""Unified 6-Dimension Behavioral Acceptance Suite for the GX Comprehensive Upgrade.

Covers every row of Section VI (统一行为验收矩阵):
  1. Unified visible base set, 6 quick views, readiness separation, strict multi-path taxonomy & CJK/EN search.
  2. Cross-domain selection guard (match / conflict / uncertain) & exploration freedom (AP.Novo pos/neg).
  3. Fixed receptor protection, MPNN B-internal fixed positions & actual JSONL mask, bridge-exit 3D quarantine.
  4. Bridge derivation & parent-scaffold impersonation guard vs explicit baseline_control.
  5. Boltz-2 (@5) chemical identity, real parse-graph verification, anti-same-seq-merge, specified endpoints,
     chirality, missing-receptor complex guard, positive + true-negative anti-gaming, & pure-stdlib Gate 11.
  6. Zero-overhead deterministic isolation, minimal read-only diagnostic sub-seat, & incremental exec_key reuse.
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
GX_H = ROOT / "gx-h"
for _p in (str(ROOT), str(GX_H), str(Path(__file__).resolve().parent), str(GX_H / "tests")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from gx_core.artifacts import ArtifactService  # noqa: E402
from gx_core.capabilities import environments  # noqa: E402
from gx_core.errors import SchemaInvalid  # noqa: E402
from gx_core.p0 import (  # noqa: E402
    capability_views,
    catalog_index,
    catalog_taxonomy,
    fault_triage,
    harness_policy,
    method_selection_guard,
    molecule_adjudication,
    v6_goal,
    v6_jobs,
    v6_native,
    v62_native,
)

import audit_macrocycle_capstone as gate11  # noqa: E402
import test_wave2_brain_autonomy as w2  # noqa: E402

PLUGINS = GX_H / "plugins/installed"
REAL_6BEN = ROOT / "acceptance/science_capabilities/structure_controls/materials/6BEN.cif"
BOLTZ_MOLS = GX_H / "var/science-data/boltz-cache/mols"
_ASH_ROOT = os.environ.get("GX_ASH_PROJ_ROOT", "/inspire/ssd/tenant_predefaa-9a1b-4522-bb10-8850f313be13/global_public/ash_proj")
_CONDA_ROOT = os.environ.get("GX_CONDA_ROOT", f"{_ASH_ROOT}/conda/envs")
BOLTZ_PY = next(
    (
        p for p in (
            Path(_CONDA_ROOT) / "boltz2_latest/bin/python",
            Path("/opt/conda/envs/boltz2_latest/bin/python"),
        )
        if p.is_file()
    ),
    Path(_CONDA_ROOT) / "boltz2_latest/bin/python",
)


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, str(path))
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _write_simple_mmcif(
    path: Path,
    chains: dict[str, list[str]],
    *,
    coords: dict[tuple[str, int, str], tuple[float, float, float]] | None = None,
    struct_conn: list[tuple[str, int, str, str, int, str, str]] | None = None,
    include_cb_d_correct: bool = True,
) -> Path:
    """Write a minimal valid mmCIF complex with authentic backbone + tetrahedral CB coordinates."""
    lines = [
        "data_WAVE3_TEST",
        "loop_",
        "_atom_site.group_PDB",
        "_atom_site.id",
        "_atom_site.type_symbol",
        "_atom_site.label_atom_id",
        "_atom_site.label_comp_id",
        "_atom_site.label_asym_id",
        "_atom_site.label_seq_id",
        "_atom_site.Cartn_x",
        "_atom_site.Cartn_y",
        "_atom_site.Cartn_z",
        "_atom_site.auth_seq_id",
        "_atom_site.auth_asym_id",
    ]
    aid = 1
    coords = coords or {}
    d_set = {
        "DAL", "DAR", "DAS", "DCY", "DGL", "DGN", "DHI", "DIL", "DLE",
        "DLY", "DME", "DPN", "DPR", "DSG", "DSN", "DTH", "DTR", "DTY", "DVA",
    }
    chain_idx = 0
    for cid, comps in chains.items():
        base_y = chain_idx * 10.0
        for seq_idx, comp in enumerate(comps, 1):
            bx = seq_idx * 3.8
            # N=(0, 1.46, 0), CA=(0,0,0), C=(1.46, 0, 0), CB=(0, 0, -1.52) -> dot(cross(N-CA, C-CA), CB-CA) = +3.24 > 0 (L)
            # Invert CB to +1.52 -> dot = -3.24 < 0 (D)
            is_d = comp in d_set
            cb_z = 1.52 if (is_d and include_cb_d_correct) else -1.52
            defaults = [
                ("N", "N", (bx, base_y + 1.46, 0.0)),
                ("C", "CA", (bx, base_y, 0.0)),
                ("C", "C", (bx + 1.46, base_y, 0.0)),
                ("O", "O", (bx + 1.46, base_y - 1.23, 0.0)),
            ]
            if comp != "GLY":
                defaults.append(("C", "CB", (bx, base_y, cb_z)))
            if comp in ("CYS", "DCY"):
                defaults.append(("S", "SG", (bx, base_y - 1.0, cb_z + (1.0 if cb_z > 0 else -1.0))))
            if comp in ("LYS", "DLY"):
                defaults.append(("N", "NZ", (bx, base_y - 2.0, cb_z)))
            if comp in ("ASP", "DAS"):
                defaults.append(("C", "CG", (bx, base_y - 2.0, cb_z)))
            for elem, aname, dxyz in defaults:
                x, y, z = coords.get((cid, seq_idx, aname), dxyz)
                lines.append(
                    f"ATOM {aid} {elem} {aname} {comp} {cid} {seq_idx} {x:.3f} {y:.3f} {z:.3f} {seq_idx} {cid}"
                )
                aid += 1
        chain_idx += 1

    if struct_conn:
        lines.extend([
            "loop_",
            "_struct_conn.id",
            "_struct_conn.conn_type_id",
            "_struct_conn.ptnr1_label_asym_id",
            "_struct_conn.ptnr1_label_seq_id",
            "_struct_conn.ptnr1_label_atom_id",
            "_struct_conn.ptnr2_label_asym_id",
            "_struct_conn.ptnr2_label_seq_id",
            "_struct_conn.ptnr2_label_atom_id",
        ])
        for idx, (c1, s1, a1, c2, s2, a2, ctype) in enumerate(struct_conn, 1):
            lines.append(f"cov{idx} {ctype} {c1} {s1} {a1} {c2} {s2} {a2}")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


class Wave3ComprehensiveUpgradeTests(unittest.TestCase):
    """All 6 behavioral acceptance dimensions of the finalized GX Comprehensive Upgrade."""

    # ------------------------------------------------------------------
    # Dimension 1: Unified base set, 6 views, readiness separation, multi-path & bilingual
    # ------------------------------------------------------------------
    def test_01_dim1_unified_base_set_six_views_readiness_multipath_and_bilingual(self) -> None:
        study = w2._open_wave25_study(self)
        conn, rid = study.conn, study.run_id
        brief = study.brief(study.lead)
        inputs = json.loads(conn.execute("SELECT inputs_json FROM runs WHERE run_id=?", (rid,)).fetchone()[0])["inputs"]

        # 1a) Unified visible base set across default_site vs explicit capability_collections drops 0 methods
        default_scope = capability_views.freeze_scope({
            "discovery_policy": capability_views.DISCOVERY_POLICY,
            "harness_policy": harness_policy.VERSION,
        })
        default_methods = {opt["method"] for opt in default_scope["capability_options"]}
        for expected_cap in (
            "macrocycle-boltzgen-generate@4",
            "rfpeptides-macrocycle-design@1",
            "rfd4-macrocycle-design@1",
            "macrocycle-boltz2-cofold-eval@5",
            "rosetta-interface-filter@2",
            "mpnn-sequence-design@2",
            "apnovo-motif-scaffold@2",
        ):
            self.assertIn(expected_cap, default_methods, f"Missing from unified visible base set: {expected_cap}")

        # 1b) Bilingual CJK (Simplified + Traditional) & English recall consistency
        q_simp = catalog_index.query(conn, rid, brief, {"kind": "method", "query": "环肽设计", "limit": 20}, inputs)
        q_trad = catalog_index.query(conn, rid, brief, {"kind": "method", "query": "環肽設計", "limit": 20}, inputs)
        q_en = catalog_index.query(conn, rid, brief, {"kind": "method", "query": "cyclic peptide design", "limit": 20}, inputs)
        core_gens = {
            "macrocycle-boltzgen-generate@4",
            "rfpeptides-macrocycle-design@1",
            "rfd4-macrocycle-design@1",
        }
        for label, res in (("简体", q_simp), ("繁体", q_trad), ("English", q_en)):
            refs = {item["reference"] for item in res["items"]}
            self.assertTrue(core_gens <= refs, f"{label} search missing core generators: {core_gens - refs}")

        # 1c) Six quick views narrow the SAME visible base set without dropping cards; dual-view dedup!
        all_res = catalog_index.query(conn, rid, brief, {"kind": "all", "view": "all", "limit": 40}, inputs)
        all_refs = [it["reference"] for it in all_res["items"]]
        self.assertEqual(len(all_refs), len(set(all_refs)), "Duplicate references in 'all' view!")
        self.assertIn("matched_by_view", all_res)
        for v in ("model", "workflow", "evaluation", "data_processing", "feature", "data_retrieval"):
            self.assertIn(v, all_res["matched_by_view"])

        view_model = catalog_index.query(conn, rid, brief, {"kind": "method", "view": "模型", "limit": 40}, inputs)
        view_eval = catalog_index.query(conn, rid, brief, {"kind": "method", "view": "评测", "limit": 40}, inputs)
        self.assertEqual(view_model["view"], "model")
        self.assertEqual(view_eval["view"], "evaluation")
        model_refs = {it["reference"] for it in view_model["items"]}
        eval_refs = {it["reference"] for it in view_eval["items"]}
        # Dual-view card macrocycle-boltz2-cofold-eval@5 appears in BOTH model and evaluation!
        self.assertIn("macrocycle-boltz2-cofold-eval@5", model_refs)
        self.assertIn("macrocycle-boltz2-cofold-eval@5", eval_refs)
        b5_item = next(it for it in view_eval["items"] if it["reference"] == "macrocycle-boltz2-cofold-eval@5")
        self.assertIn("model", b5_item.get("views", []))
        self.assertIn("evaluation", b5_item.get("views", []))

        # Workflow view distinguishes runnable recipes from Playbook/blueprint knowledge
        view_wf = catalog_index.query(conn, rid, brief, {"kind": "all", "view": "工作流", "limit": 40}, inputs)
        wf_by_ref = {it["reference"]: it for it in view_wf["items"]}
        if "workflow-blueprint-read@1" in wf_by_ref:
            self.assertFalse(wf_by_ref["workflow-blueprint-read@1"].get("executable_workflow"))
            self.assertTrue(wf_by_ref["workflow-blueprint-read@1"].get("linked_knowledge"))
        for it in view_wf["items"]:
            if it["kind"] == "skill":
                self.assertFalse(it.get("executable_workflow"))
                self.assertTrue(it.get("linked_knowledge"))

        # 1d) Environment temporarily offline/unprobed: card stays visible with separate environment_readiness!
        with patch.object(
            environments,
            "readiness_view",
            return_value={"registered": True, "fresh": True, "ready": False},
        ), patch.object(environments, "view", return_value=None):
            off_res = catalog_index.query(
                conn, rid, brief, {"kind": "method", "reference": "macrocycle-boltz2-cofold-eval@5"}, inputs
            )
            self.assertEqual(off_res["reference"], "macrocycle-boltz2-cofold-eval@5")
            er = off_res.get("environment_readiness")
            self.assertIsNotNone(er)
            self.assertEqual(er.get("status"), "offline")
            self.assertIs(er.get("dependency_ready"), False)

        # 1e) Strict multi-path taxonomy: AP.Novo matches its real path, NOT a false cross-product!
        ap_match = catalog_index.query(
            conn,
            rid,
            brief,
            {
                "kind": "method",
                "taxonomy_domain": "protein_engineering",
                "taxonomy_activity": "de_novo_design",
                "taxonomy_task": "motif_scaffolding",
                "limit": 40,
            },
            inputs,
        )
        self.assertIn("apnovo-motif-scaffold@2", {it["reference"] for it in ap_match["items"]})
        # Cross-product test: domain from AP.Novo path 1 + activity from AP.Novo path 2 MUST NOT match!
        ap_cross_prod = catalog_index.query(
            conn,
            rid,
            brief,
            {
                "kind": "method",
                "taxonomy_domain": "protein_engineering",
                "taxonomy_activity": "de_novo_scaffold",
                "limit": 40,
            },
            inputs,
        )
        self.assertNotIn("apnovo-motif-scaffold@2", {it["reference"] for it in ap_cross_prod["items"]})
        # Cyclic peptide binder task matches BoltzGen, NOT AP.Novo!
        ap_cyclic = catalog_index.query(
            conn,
            rid,
            brief,
            {
                "kind": "method",
                "taxonomy_domain": "protein_engineering",
                "taxonomy_activity": "de_novo_design",
                "taxonomy_task": "cyclic_peptide_binder_generation",
                "limit": 40,
            },
            inputs,
        )
        self.assertNotIn("apnovo-motif-scaffold@2", {it["reference"] for it in ap_cyclic["items"]})
        self.assertIn("macrocycle-boltzgen-generate@4", {it["reference"] for it in ap_cyclic["items"]})

        # 1f) Legacy unannotated card does NOT block authorized selection (verdict == "uncertain")
        snap = catalog_index._snapshot()
        legacy_row = next(m for m in snap.methods if not m.get("taxonomy_paths"))
        self.assertFalse(legacy_row.get("taxonomy_paths"))
        legacy_chk = method_selection_guard.assess_node_selection(
            capability=legacy_row["capability_version"],
            card_meta=legacy_row,
            question="Run legacy utility check.",
        )
        self.assertEqual(legacy_chk["verdict"], "uncertain")

    # ------------------------------------------------------------------
    # Dimension 2: Cross-domain guard & exploration freedom (AP.Novo positive & negative)
    # ------------------------------------------------------------------
    def test_02_dim2_cross_domain_guard_and_exploration_freedom_apnovo(self) -> None:
        study = w2._open_wave25_study(self)
        conn, rid = study.conn, study.run_id
        assets = ArtifactService(conn)

        # 2a) In a cyclic-peptide binder study, Lead CAN inspect AP.Novo method card freely via gx_query_catalog!
        card_out = study.call(
            study.lead,
            v62_native.QUERY,
            {"kind": "method", "reference": "apnovo-motif-scaffold@2"},
            "inspect-apnovo-card",
        )
        self.assertEqual(card_out["reference"], "apnovo-motif-scaffold@2")
        self.assertIn("spec", card_out)

        ts_doc = {
            "schema": "gx.target_spec/2",
            "target_id": "6EQE_ISPETASE",
            "target_chains": ["A"],
            "forbidden_residues": [
                {"chain": "A", "number": 160, "expected_residue": "SER"},
                {"chain": "A", "number": 206, "expected_residue": "ASP"},
                {"chain": "A", "number": 237, "expected_residue": "HIS"},
            ],
            "design_constraints": {"chemistry": "head_to_tail_amide", "cyclization": "head_to_tail"},
        }
        ts_ref = assets.put(
            run_id=rid,
            content=json.dumps(ts_doc),
            kind="gx_target_spec",
            media_type="application/json",
            put_by="test",
            origin="INGEST",
        ).artifact_ref
        v6_goal.record_observation(conn, rid, ts_ref, source="ts_6eqe")

        snap = catalog_index._snapshot()
        ap_meta = next(m for m in snap.methods if m["capability_version"] == "apnovo-motif-scaffold@2")
        all_cards = list(snap.methods)

        # 2b) Dispatching AP.Novo on a cyclic-peptide binder node -> explicitly BLOCKED (conflict)!
        conflict_eval = method_selection_guard.assess_node_selection(
            capability="apnovo-motif-scaffold@2",
            card_meta=ap_meta,
            question="给固定受体设计结合环肽并避开催化区 (cyclic peptide binder).",
            target_spec_doc=ts_doc,
            installed_cards=all_cards,
        )
        self.assertEqual(conflict_eval["verdict"], "conflict")
        rec_caps = {a["capability"] for a in conflict_eval.get("suggested_alternatives", ())}
        self.assertTrue(
            {"macrocycle-boltzgen-generate@4", "rfpeptides-macrocycle-design@1", "rfd4-macrocycle-design@1"}
            & rec_caps
        )

        # Also verify end-to-end through v6_decisions.prepare via native gx_decide_revision!
        study.call(study.lead, v6_native.DECIDE, {"decision": w2.draft()}, "seal-dim2")
        lead1 = study.next_actor("run")
        with self.assertRaises(SchemaInvalid) as ap_err:
            study.call(
                lead1,
                v6_native.DECIDE,
                {
                    "decision": {
                        "rationale": "Attempt AP.Novo on cyclic-peptide binder generation node.",
                        "evidence_refs": [study.materials[0], ts_ref],
                        "ops": [{
                            "op": "add_node",
                            "node": "local:bad_apnovo",
                            "capability": "apnovo-motif-scaffold@2",
                            "inputs": [study.materials[0]],
                            "question": "为固定受体生成环肽结合剂并避开催化区。",
                        }],
                    }
                },
                "apnovo-cyclic-conflict",
            )
        self.assertEqual(ap_err.exception.details.get("reason"), "method_product_conflict")

        # 2c) In the SAME Run, dispatching AP.Novo on a motif-scaffolding node -> MATCH (allowed)!
        motif_eval = method_selection_guard.assess_node_selection(
            capability="apnovo-motif-scaffold@2",
            card_meta=ap_meta,
            question="围绕催化基序设计蛋白支架 (design protein scaffold around catalytic motif).",
            installed_cards=all_cards,
        )
        self.assertEqual(motif_eval["verdict"], "match")

        # Register offline test stub for alphaprotein_novo so the positive motif-scaffolding branch exercises full validation
        environments.register(
            conn,
            {"env_id": "alphaprotein_novo", "kind": "SYSTEM_BINARY", "python_executable": sys.executable, "requirements": {}},
            actor="wave3-ut",
        )
        try:
            study.call(
                lead1,
                v6_native.DECIDE,
                {
                    "decision": {
                        "rationale": "Explore motif scaffolding with AP.Novo on an explicit scaffold node.",
                        "evidence_refs": [study.materials[0]],
                        "ops": [{
                            "op": "add_node",
                            "node": "local:ok_apnovo_motif",
                            "capability": "apnovo-motif-scaffold@2",
                            "inputs": [study.materials[0]],
                            "question": "围绕催化基序设计蛋白支架 (motif scaffolding).",
                        }],
                    }
                },
                "apnovo-motif-allowed",
            )
        except SchemaInvalid as exc:
            self.assertNotEqual(exc.details.get("reason"), "method_product_conflict")

    # ------------------------------------------------------------------
    # Dimension 3: Fixed receptor, B-internal fixed positions & bridge-exit 3D quarantine
    # ------------------------------------------------------------------
    def test_03_dim3_fixed_receptor_mpnn_effective_mask_and_bridge_exit_quarantine(self) -> None:
        mpnn = _load_module("mpnn_v2_test", PLUGINS / "org.gx.seq-mpnn/1.1.0/job-scripts/mpnn_design_v2.py")
        bridge = _load_module("bridge_v1_test", PLUGINS / "org.gx.macrocycle-rosetta-bridge/1.0.0/job-scripts/rosetta_macrocycle_bridge.py")

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            # 3-chain complex A (receptor) + B (binder) + C (extra chain) -> ambiguous!
            ambig_chains = {
                "A": [(1, "ALA", "A"), (2, "GLY", "G"), (3, "SER", "S"), (4, "THR", "T"), (5, "VAL", "V"), (6, "LEU", "L")],
                "B": [(1, "CYS", "C"), (2, "ALA", "A"), (3, "GLY", "G"), (4, "PHE", "F"), (5, "CYS", "C")],
                "C": [(1, "GLY", "G"), (2, "ALA", "A")],
            }
            spec_a_only = {"entities": [{"chain": "A", "role": "target", "sequence": "AGSTVL"}]}

            # 3a) Multi-chain declaring only A: target without binder_chain -> refused pre-compute!
            with self.assertRaises(Exception):
                mpnn.resolve_chain_design_plan(
                    spec_a_only,
                    ambig_chains,
                    binder_chain_param="",
                    lock_receptor=True,
                    allow_single_chain_redesign=False,
                )

            # 3b) Conflicting binder_chain == receptor chain A -> refused pre-compute!
            with self.assertRaises(Exception):
                mpnn.resolve_chain_design_plan(
                    spec_a_only,
                    ambig_chains,
                    binder_chain_param="A",
                    lock_receptor=True,
                    allow_single_chain_redesign=False,
                )

            # 3c) lock_receptor=False without allow_single_chain_redesign=True -> refused pre-compute!
            with self.assertRaises(Exception):
                mpnn.resolve_chain_design_plan(
                    spec_a_only,
                    {"A": ambig_chains["A"], "B": ambig_chains["B"]},
                    binder_chain_param="B",
                    lock_receptor=False,
                    allow_single_chain_redesign=False,
                )

            # 3d) Explicit A fixed / B designable WITH 1 B-internal fixed position (B:3 = GLY)
            ab_chains = {"A": ambig_chains["A"], "B": ambig_chains["B"]}
            designed, locked, meta = mpnn.resolve_chain_design_plan(
                spec_a_only,
                ab_chains,
                binder_chain_param="B",
                lock_receptor=True,
                allow_single_chain_redesign=False,
            )
            self.assertEqual(designed, ["B"])
            self.assertEqual(locked, ["A"])
            fixed_by_chain = mpnn._parse_fixed_positions(
                spec_a_only, "B:3", designed, {"A": 6, "B": 5}
            )
            self.assertEqual(fixed_by_chain, {"B": [3]})

            # Verify effective design mask directly from actual ProteinMPNN JSONL files
            parsed_jsonl = tmp / "parsed.jsonl"
            assigned_jsonl = tmp / "assigned.jsonl"
            fixed_jsonl = tmp / "fixed.jsonl"
            parsed_jsonl.write_text(json.dumps({"name": "complex_ab", "seq_chain_A": "AGSTVL", "seq_chain_B": "CAGFC"}) + "\n")
            assigned_jsonl.write_text(json.dumps({"complex_ab": [["B"], ["A"]]}) + "\n")
            fixed_jsonl.write_text(json.dumps({"complex_ab": {"B": [3]}}) + "\n")
            mask_audit = mpnn.verify_effective_design_mask(
                parsed_jsonl_path=parsed_jsonl,
                assigned_jsonl_path=assigned_jsonl,
                fixed_jsonl_path=fixed_jsonl,
                expected_designed=designed,
                expected_locked=locked,
                expected_fixed_by_chain=fixed_by_chain,
            )
            self.assertEqual(mask_audit["per_chain"]["A"]["designable_count"], 0)
            self.assertEqual(mask_audit["per_chain"]["B"]["fixed_positions_1idx"], [3])
            self.assertEqual(mask_audit["per_chain"]["B"]["designable_positions_1idx"], [1, 2, 4, 5])

            # 3e) B-only FASTA passes when B:3 (G) is preserved; FAILS if B:3 mutated OR receptor A mutated!
            input_seqs = {"A": "AGSTVL", "B": "CAGFC"}
            ok_seqs = mpnn.verify_mpnn_fasta_output(
                native_hdr={"designed_chains": "['B']", "fixed_chains": "['A']"},
                native_seq="CAGFC",
                samples=[{"header": {"sample": "1"}, "sequence": "CYGWC"}],
                designed_chains=designed,
                locked_chains=locked,
                input_chain_seqs=input_seqs,
                fixed_by_chain=fixed_by_chain,
            )
            self.assertEqual(ok_seqs, ["CYGWC"])

            with self.assertRaises(mpnn.Refused) as b_fix_err:
                mpnn.verify_mpnn_fasta_output(
                    native_hdr={"designed_chains": "['B']", "fixed_chains": "['A']"},
                    native_seq="CAGFC",
                    samples=[{"header": {"sample": "1"}, "sequence": "CYAWC"}],  # pos 3 G -> A mutated!
                    designed_chains=designed,
                    locked_chains=locked,
                    input_chain_seqs=input_seqs,
                    fixed_by_chain=fixed_by_chain,
                )
            self.assertIn("Fixed-position violation", str(b_fix_err.exception))

            with self.assertRaises(mpnn.Refused) as a_mut_err:
                mpnn.verify_mpnn_fasta_output(
                    native_hdr={"designed_chains": "['B']", "fixed_chains": "['A']"},
                    native_seq="AGSTVL/CAGFC",
                    samples=[{"header": {"sample": "1"}, "sequence": "AGSTVA/CYGWC"}],  # chain A pos 6 mutated!
                    designed_chains=designed,
                    locked_chains=locked,
                    input_chain_seqs=input_seqs,
                    fixed_by_chain=fixed_by_chain,
                )
            self.assertIn("Receptor immutability violation", str(a_mut_err.exception))

            # 3f) Bridge exit 3D coordinate verification + per-candidate quarantine!
            frozen_rec = {"A": "AGSTVL"}
            good_cif = _write_simple_mmcif(
                tmp / "good_bridged.cif",
                {"A": ["ALA", "GLY", "SER", "THR", "VAL", "LEU"], "B": ["CYS", "TYR", "GLY", "TRP", "CYS"]},
            )
            del_a_cif = _write_simple_mmcif(
                tmp / "del_a.cif",
                {"B": ["CYS", "TYR", "GLY", "TRP", "CYS"]},
            )
            mut_a_cif = _write_simple_mmcif(
                tmp / "mut_a.cif",
                {"A": ["ALA", "GLY", "SER", "ALA", "VAL", "LEU"], "B": ["CYS", "TYR", "GLY", "TRP", "CYS"]},
            )
            wrong_b_cif = _write_simple_mmcif(
                tmp / "wrong_b.cif",
                {"A": ["ALA", "GLY", "SER", "THR", "VAL", "LEU"], "B": ["CYS", "ALA", "GLY", "PHE", "CYS"]},
            )

            v_good = bridge.verify_bridged_complex_coordinates(
                good_cif, frozen_receptor_seqs=frozen_rec, binder_chain="B", expected_binder_seq="CYGWC",
                fixed_binder_positions=[3], native_binder_seq="CAGFC",
            )
            self.assertTrue(v_good["verified"], v_good)

            v_del_a = bridge.verify_bridged_complex_coordinates(
                del_a_cif, frozen_receptor_seqs=frozen_rec, binder_chain="B", expected_binder_seq="CYGWC",
            )
            self.assertFalse(v_del_a["verified"])
            self.assertTrue(any(d.get("chain") == "A" for d in v_del_a.get("issues", ())), v_del_a)

            v_mut_a = bridge.verify_bridged_complex_coordinates(
                mut_a_cif, frozen_receptor_seqs=frozen_rec, binder_chain="B", expected_binder_seq="CYGWC",
            )
            self.assertFalse(v_mut_a["verified"])
            self.assertTrue(
                any(d.get("chain") == "A" and d.get("first_diff_position") == 4 for d in v_mut_a.get("issues", ())),
                v_mut_a,
            )

            v_wrong_b = bridge.verify_bridged_complex_coordinates(
                wrong_b_cif, frozen_receptor_seqs=frozen_rec, binder_chain="B", expected_binder_seq="CYGWC",
            )
            self.assertFalse(v_wrong_b["verified"])
            self.assertTrue(
                any(d.get("chain") == "B" and d.get("first_diff_position") == 2 for d in v_wrong_b.get("issues", ())),
                v_wrong_b,
            )

    # ------------------------------------------------------------------
    # Dimension 4: Bridge derivation & parent-scaffold impersonation guard
    # ------------------------------------------------------------------
    def test_04_dim4_bridge_derivation_and_parent_scaffold_impersonation_guard(self) -> None:
        ros = _load_module("rosetta_v2_test", PLUGINS / "org.gx.biophys-filter/1.2.0/job-scripts/rosetta_interface_v2.py")

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            parent_cif = _write_simple_mmcif(
                tmp / "parent_scaffold.cif",
                {"A": ["ALA", "GLY", "SER", "THR", "VAL", "LEU"], "B": ["CYS", "ALA", "GLY", "PHE", "CYS"]},
            )
            derived_cif = _write_simple_mmcif(
                tmp / "derived_bridged.cif",
                {"A": ["ALA", "GLY", "SER", "THR", "VAL", "LEU"], "B": ["CYS", "TYR", "GLY", "TRP", "CYS"]},
            )
            parent_sha = _sha256_file(parent_cif)
            derived_sha = _sha256_file(derived_cif)
            spec = {"entities": [{"chain": "A", "role": "target", "sequence": "AGSTVL"}]}
            cohort_path = tmp / "candidate-cohort.json"
            cohort_path.write_text(json.dumps({
                "schema": "gx.candidate_cohort/3",
                "candidates": [{
                    "candidate_id": "cand-001",
                    "member_id": "mem-001",
                    "sequence": "CYGWC",
                    "binder_chain": "B",
                    "threaded": True,
                    "structure": {
                        "artifact_ref": "gxa_derived_001",
                        "sha256": derived_sha,
                        "post_relax_structure_sha256": derived_sha,
                        "parent_structure_sha256": parent_sha,
                    },
                    "chain_mapping": {"receptor_chains": ["A"], "binder_chain": "B"},
                }],
            }), encoding="utf-8")

            # 4a) Parent scaffold impersonating redesigned candidate -> BLOCKED (0 score attributed!)
            imp = ros.verify_scoring_coordinate_provenance(
                parent_cif,
                spec,
                candidate_cohort_path=cohort_path,
                candidate_id="cand-001",
                scoring_role="derived_candidate",
            )
            self.assertFalse(imp["verified"], imp)
            self.assertTrue(
                any(i.get("reason") == "parent_scaffold_impersonation_blocked" for i in imp.get("issues", ())),
                imp,
            )

            # 4b) Genuine derived bridged complex -> VERIFIED with full SHA & candidate linkage!
            ok = ros.verify_scoring_coordinate_provenance(
                derived_cif,
                spec,
                candidate_cohort_path=cohort_path,
                candidate_id="cand-001",
                scoring_role="derived_candidate",
            )
            self.assertTrue(ok["verified"], ok)
            self.assertTrue(ok["attributed_to_redesigned_candidate"])
            self.assertEqual(ok["candidate_id"], "cand-001")
            self.assertEqual(ok["member_id"], "mem-001")
            self.assertEqual(ok["actual_read_structure_sha256"], derived_sha)
            self.assertEqual(ok["parent_structure_sha256"], parent_sha)
            self.assertEqual(ok["derived_artifact_ref"], "gxa_derived_001")

            # 4c) Explicit scoring_role="baseline_control" on parent scaffold -> ALLOWED & isolated!
            base = ros.verify_scoring_coordinate_provenance(
                parent_cif,
                spec,
                candidate_cohort_path=cohort_path,
                candidate_id="cand-001",
                scoring_role="baseline_control",
            )
            self.assertTrue(base["verified"], base)
            self.assertFalse(base["attributed_to_redesigned_candidate"])
            self.assertEqual(base["scoring_role"], "baseline_control")
            self.assertEqual(base["actual_read_structure_sha256"], parent_sha)

    # ------------------------------------------------------------------
    # Dimension 5: Boltz-2 (@5) chemical identity, anti-gaming positive/negative & Gate 11
    # ------------------------------------------------------------------
    def test_05_dim5_boltz2_chemical_identity_parse_graph_anti_gaming_and_gate11(self) -> None:
        b5_path = PLUGINS / "org.gx.macrocycle-cofold-eval/1.3.0/job-scripts/boltz2_cofold_eval.py"
        b5 = _load_module("boltz2_v5_test", b5_path)

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            # 5a) Real 6BEN.cif (D-amino acids DAR, DPR, DGN, DGL) -> native CCD mods, 0 proxy, 3D chirality confirmed!
            self.assertTrue(REAL_6BEN.is_file())
            chains_6ben, _conns_6ben = b5.parse_structure(REAL_6BEN)
            binder_ch_6ben = next(
                ch for ch, rlist in chains_6ben.items() if any(r["comp_id"] in ("DAR", "DPR", "DGN", "DGL") for r in rlist)
            )
            target_chs_6ben = [ch for ch in chains_6ben if ch != binder_ch_6ben]
            yaml_doc_6ben, _yaml_txt_6ben, exp_chains_6ben, proxies_6ben = b5.plan_boltz2_request_and_modifications(
                fold_mode="complex" if target_chs_6ben else "monomer",
                target_chains=target_chs_6ben,
                input_chains=chains_6ben,
                binder_chain=binder_ch_6ben,
                chemistry="head_to_tail_amide",
                explicit_bonds=[],
                mols_dir=BOLTZ_MOLS,
            )
            self.assertEqual(proxies_6ben, [])
            self.assertGreaterEqual(len(exp_chains_6ben[binder_ch_6ben]["modifications"]), 3)

            # Verify output 3D chirality directly on real experimental 6BEN.cif
            chir_6ben = b5.verify_output_3d_chirality(
                chains_6ben[binder_ch_6ben],
                [r["comp_id"] for r in chains_6ben[binder_ch_6ben]],
            )
            self.assertTrue(chir_6ben["matches_expected"], chir_6ben)
            self.assertTrue(chir_6ben["decidable"], chir_6ben)
            self.assertGreater(chir_6ben["checked_chiral_residues"], 0)

            # 5a-2) Verify verify_boltz_input_parse_graph():
            # First run deterministic in-process verification replicating exact upstream parse_boltz_schema() behavior
            # (both L->D and D->L same-sequence entity-merge collision, parser SHA pin mismatch, AND clean 6BEN pass!)
            def _make_fake_boltz_modules(schema_file: Path, *, merge_same_seq: bool = True):
                import types
                boltz_pkg = types.ModuleType("boltz")
                data_pkg = types.ModuleType("boltz.data")
                parse_pkg = types.ModuleType("boltz.data.parse")
                mol_mod = types.ModuleType("boltz.data.mol")
                schema_mod = types.ModuleType("boltz.data.parse.schema")
                schema_mod.__file__ = str(schema_file)
                mol_mod.load_canonicals = lambda _mols_dir: {}

                def _fake_parse(_name, yaml_doc, _ccd, mol_dir=None, boltz_2=True):
                    chains_out = []
                    residues_out = []
                    atoms_out = []
                    bonds_out = []
                    entity_by_seq: dict[str, tuple[int, list[str], int]] = {}
                    res_offset = 0
                    atom_offset = 0
                    # Map residue (chain_name, 1-idx, atom_name) -> (chain_idx, res_global, atom_global)
                    atom_loc: dict[tuple[str, int, str], tuple[int, int, int]] = {}
                    aa1_to_3 = {
                        "A": "ALA", "C": "CYS", "D": "ASP", "E": "GLU", "F": "PHE",
                        "G": "GLY", "H": "HIS", "I": "ILE", "K": "LYS", "L": "LEU",
                        "M": "MET", "N": "ASN", "P": "PRO", "Q": "GLN", "R": "ARG",
                        "S": "SER", "T": "THR", "V": "VAL", "W": "TRP", "Y": "TYR",
                    }
                    for c_idx, item in enumerate(yaml_doc.get("sequences") or ()):
                        p = item["protein"]
                        cid = str(p["id"])
                        seq = str(p["sequence"])
                        mods = {int(m["position"]): str(m["ccd"]) for m in (p.get("modifications") or ())}
                        cyc = len(seq) if p.get("cyclic") else 0
                        res_names = [mods.get(i + 1, aa1_to_3.get(aa, "ALA")) for i, aa in enumerate(seq)]
                        if merge_same_seq and seq in entity_by_seq:
                            ent_id, first_res, first_cyc = entity_by_seq[seq]
                            res_names = list(first_res)
                            cyc = first_cyc
                        else:
                            ent_id = len(entity_by_seq)
                            entity_by_seq[seq] = (ent_id, list(res_names), cyc)
                        chains_out.append({
                            "name": cid, "entity_id": ent_id, "cyclic_period": cyc,
                            "res_idx": res_offset, "res_num": len(res_names),
                        })
                        for r_local, rname in enumerate(res_names):
                            r_global = res_offset + r_local
                            residues_out.append({"name": rname, "res_idx": r_local})
                            for aname in ("N", "CA", "C", "O", "SG", "NZ", "CG"):
                                atoms_out.append({"name": aname})
                                atom_loc[(cid, r_local + 1, aname)] = (c_idx, r_global, atom_offset)
                                atom_offset += 1
                        res_offset += len(res_names)
                    for c in yaml_doc.get("constraints") or ():
                        if "bond" in c:
                            a1 = c["bond"]["atom1"]
                            a2 = c["bond"]["atom2"]
                            loc1 = atom_loc.get((str(a1[0]), int(a1[1]), str(a1[2])))
                            loc2 = atom_loc.get((str(a2[0]), int(a2[1]), str(a2[2])))
                            if loc1 and loc2:
                                bonds_out.append({
                                    "chain_1": loc1[0], "res_1": loc1[1], "atom_1": loc1[2],
                                    "chain_2": loc2[0], "res_2": loc2[1], "atom_2": loc2[2],
                                })
                    struct = types.SimpleNamespace(chains=chains_out, residues=residues_out, atoms=atoms_out, bonds=bonds_out)
                    return types.SimpleNamespace(structure=struct)

                schema_mod.parse_boltz_schema = _fake_parse
                parse_pkg.schema = schema_mod
                data_pkg.parse = parse_pkg
                data_pkg.mol = mol_mod
                boltz_pkg.data = data_pkg
                return {
                    "boltz": boltz_pkg,
                    "boltz.data": data_pkg,
                    "boltz.data.parse": parse_pkg,
                    "boltz.data.parse.schema": schema_mod,
                    "boltz.data.mol": mol_mod,
                }

            fake_schema_file = tmp / "fake_boltz_schema.py"
            fake_schema_file.write_text("# mock pinned schema\n", encoding="utf-8")
            fake_schema_sha = _sha256_file(fake_schema_file)
            fake_mods = _make_fake_boltz_modules(fake_schema_file, merge_same_seq=True)
            with patch.dict(sys.modules, fake_mods):
                # Clean 6BEN D-AA parse graph confirmed when parser pin matches!
                pv_6ben_ok = b5.verify_boltz_input_parse_graph(
                    yaml_doc_6ben, exp_chains_6ben, [], BOLTZ_MOLS, expected_schema_sha=fake_schema_sha
                )
                self.assertTrue(pv_6ben_ok["parse_graph_confirmed"], pv_6ben_ok)
                self.assertTrue(pv_6ben_ok["parser_pin_matched"])
                self.assertFalse(pv_6ben_ok["same_sequence_entity_collision"])

                # Parser SHA pin mismatch -> parse_graph_confirmed=False!
                pv_bad_pin = b5.verify_boltz_input_parse_graph(
                    yaml_doc_6ben, exp_chains_6ben, [], BOLTZ_MOLS, expected_schema_sha="0" * 64
                )
                self.assertFalse(pv_bad_pin["parser_pin_matched"])
                self.assertFalse(pv_bad_pin["parse_graph_confirmed"])

                # Same-sequence different-chemistry collision in BOTH entity orderings (L-then-D AND D-then-L)!
                exp_col = {
                    "A": {"sequence": "AGAA", "cyclic": False, "cyclic_period": 0, "modifications": [], "expected_residues": ["ALA", "GLY", "ALA", "ALA"]},
                    "B": {"sequence": "AGAA", "cyclic": False, "cyclic_period": 0, "modifications": [{"position": 1, "ccd": "DAL"}], "expected_residues": ["DAL", "GLY", "ALA", "ALA"]},
                }
                for order_name, seqs in (
                    ("L_then_D", [
                        {"protein": {"id": "A", "sequence": "AGAA", "msa": "empty"}},
                        {"protein": {"id": "B", "sequence": "AGAA", "msa": "empty", "modifications": [{"position": 1, "ccd": "DAL"}]}},
                    ]),
                    ("D_then_L", [
                        {"protein": {"id": "B", "sequence": "AGAA", "msa": "empty", "modifications": [{"position": 1, "ccd": "DAL"}]}},
                        {"protein": {"id": "A", "sequence": "AGAA", "msa": "empty"}},
                    ]),
                ):
                    pv_col = b5.verify_boltz_input_parse_graph(
                        {"version": 1, "sequences": seqs}, exp_col, [], BOLTZ_MOLS, expected_schema_sha=fake_schema_sha
                    )
                    self.assertTrue(pv_col["same_sequence_entity_collision"], f"{order_name}: {pv_col}")
                    self.assertFalse(pv_col["parse_graph_confirmed"], f"{order_name}: {pv_col}")

            # Also run live boltz2_latest parse_boltz_schema() subprocess whenever local boltz package is importable
            if BOLTZ_PY.is_file() and BOLTZ_MOLS.is_dir():
                chk = subprocess.run(
                    [str(BOLTZ_PY), "-B", "-c", "import boltz.data.parse.schema"],
                    capture_output=True, text=True, check=False,
                )
                if chk.returncode == 0:
                    probe_payload = {
                        "b5_path": str(b5_path),
                        "mols_dir": str(BOLTZ_MOLS),
                        "yaml_6ben": yaml_doc_6ben,
                        "exp_6ben": exp_chains_6ben,
                    }
                    probe_code = (
                        "import importlib.util, json, sys\n"
                        "from pathlib import Path\n"
                        "cfg = json.loads(sys.stdin.read())\n"
                        "spec = importlib.util.spec_from_file_location('b5', cfg['b5_path'])\n"
                        "b5 = importlib.util.module_from_spec(spec); spec.loader.exec_module(b5)\n"
                        "mols = Path(cfg['mols_dir'])\n"
                        "out = {}\n"
                        "out['pv_6ben'] = b5.verify_boltz_input_parse_graph(cfg['yaml_6ben'], cfg['exp_6ben'], [], mols)\n"
                        "exp_col = {\n"
                        "  'A': {'sequence': 'AGAA', 'cyclic': False, 'cyclic_period': 0, 'modifications': [], 'expected_residues': ['ALA','GLY','ALA','ALA']},\n"
                        "  'B': {'sequence': 'AGAA', 'cyclic': False, 'cyclic_period': 0, 'modifications': [{'position': 1, 'ccd': 'DAL'}], 'expected_residues': ['DAL','GLY','ALA','ALA']},\n"
                        "}\n"
                        "for name, seqs in [\n"
                        "  ('L_then_D', [{'protein': {'id': 'A', 'sequence': 'AGAA', 'msa': 'empty'}}, {'protein': {'id': 'B', 'sequence': 'AGAA', 'msa': 'empty', 'modifications': [{'position': 1, 'ccd': 'DAL'}]}}]),\n"
                        "  ('D_then_L', [{'protein': {'id': 'B', 'sequence': 'AGAA', 'msa': 'empty', 'modifications': [{'position': 1, 'ccd': 'DAL'}]}}, {'protein': {'id': 'A', 'sequence': 'AGAA', 'msa': 'empty'}}]),\n"
                        "]:\n"
                        "  out[name] = b5.verify_boltz_input_parse_graph({'version': 1, 'sequences': seqs}, exp_col, [], mols)\n"
                        "print(json.dumps(out))\n"
                    )
                    proc = subprocess.run(
                        [str(BOLTZ_PY), "-B", "-c", probe_code],
                        input=json.dumps(probe_payload),
                        capture_output=True,
                        text=True,
                        check=True,
                    )
                    pv_all = json.loads(proc.stdout)
                    self.assertTrue(pv_all["pv_6ben"]["parse_graph_confirmed"], pv_all["pv_6ben"])
                    self.assertTrue(pv_all["pv_6ben"]["parser_pin_matched"], pv_all["pv_6ben"])
                    self.assertFalse(pv_all["pv_6ben"]["same_sequence_entity_collision"])
                    for order_name in ("L_then_D", "D_then_L"):
                        self.assertTrue(pv_all[order_name]["same_sequence_entity_collision"], pv_all[order_name])
                        self.assertFalse(pv_all[order_name]["parse_graph_confirmed"], pv_all[order_name])

            # 5b) Missing CCD .pkl -> D->L proxy substitution recorded!
            empty_mols = tmp / "empty_mols"
            empty_mols.mkdir()
            d_cif = _write_simple_mmcif(
                tmp / "d_test.cif",
                {"A": ["ALA", "GLY", "SER"], "B": ["ALA", "DAL", "GLY", "DPR", "ALA"]},
            )
            d_chains, _ = b5.parse_structure(d_cif)
            _, _, _, d_proxies = b5.plan_boltz2_request_and_modifications(
                fold_mode="complex",
                target_chains=["A"],
                input_chains=d_chains,
                binder_chain="B",
                chemistry="head_to_tail_amide",
                explicit_bonds=[],
                mols_dir=empty_mols,
            )
            self.assertEqual(len(d_proxies), 2)

            # 5c) Specified disulfide endpoints (2, 7) broken (SG-SG = 6.5 A) while decoy pair (4, 6) is 2.05 A!
            decoy_cif = _write_simple_mmcif(
                tmp / "decoy_disulfide.cif",
                {"A": ["ALA", "GLY", "SER", "THR"], "B": ["ALA", "CYS", "GLY", "CYS", "ALA", "CYS", "CYS", "GLY"]},
                coords={
                    ("B", 2, "SG"): (0.0, 20.0, 0.0),
                    ("B", 7, "SG"): (6.5, 20.0, 0.0),   # Specified (2, 7) is BROKEN (6.5 A > 2.35 A)
                    ("B", 4, "SG"): (10.0, 20.0, 0.0),
                    ("B", 6, "SG"): (12.05, 20.0, 0.0), # Closer DECOY (4, 6) is 2.05 A!
                },
            )
            decoy_chains, _ = b5.parse_structure(decoy_cif)
            dist_spec, rng_spec, _pair, _lbl = b5.measure_specified_closure_bond(
                decoy_chains["B"],
                "disulfide",
                [{"kind": "disulfide", "atom1": ["B", 2, "SG"], "atom2": ["B", 7, "SG"]}],
            )
            self.assertIsNotNone(dist_spec)
            self.assertAlmostEqual(dist_spec, 6.5, places=2)
            self.assertFalse(rng_spec[0] <= dist_spec <= rng_spec[1])

            # Missing explicit disulfide endpoints -> returns None (NEVER falls back to closest decoy pair!)
            dist_none, _, _, lbl_none = b5.measure_specified_closure_bond(decoy_chains["B"], "disulfide", [])
            self.assertIsNone(dist_none)
            self.assertIn("unspecified", str(lbl_none))

            # 5d) Inverted D->L chirality in output 3D coordinates -> caught by verify_output_3d_chirality!
            inv_cif = _write_simple_mmcif(
                tmp / "inverted_d.cif",
                {"A": ["ALA", "GLY"], "B": ["ALA", "DAL", "GLY", "ALA"]},
                include_cb_d_correct=False,  # Deliberately writes L-CB on DAL!
            )
            inv_chains, _ = b5.parse_structure(inv_cif)
            chir_inv = b5.verify_output_3d_chirality(inv_chains["B"], ["ALA", "DAL", "GLY", "ALA"])
            self.assertFalse(chir_inv["matches_expected"])
            self.assertEqual(len(chir_inv["inverted_residues"]), 1)

            # 5e) Pure-stdlib Gate 11 catches tampered chemical_identity AND missing receptor in complex mode!
            no_rec_cif = _write_simple_mmcif(
                tmp / "no_receptor.cif",
                {"B": ["ALA", "GLY", "SER", "THR", "VAL", "LEU"]},
            )
            no_rec_chains, _ = b5.parse_structure(no_rec_cif)
            g11_tamper = gate11.recompute_stage2_chemical_identity(
                cap_ver="5",
                chemistry="head_to_tail_amide",
                spec_doc={"entities": [{"chain": "A", "role": "target", "sequence": "AGSTVL"}]},
                params={"mode": "complex"},
                refolded_chains=no_rec_chains,
                binder_chain="B",
                input_binder_residues=no_rec_chains["B"],
                parse_doc={"parse_graph_confirmed": False, "same_sequence_entity_collision": False},
                parse_disk_sha="deadbeef" * 8,
                reported_chem_id={
                    "confirmed": True,         # TAMPERED!
                    "receptor_present": True,  # TAMPERED!
                    "proxy_substitution_count": 0,
                    "required_endpoints_present": True,
                },
            )
            self.assertFalse(g11_tamper["confirmed"])
            self.assertFalse(g11_tamper["receptor_present"])
            self.assertTrue(len(g11_tamper["issues"]) >= 1, g11_tamper)

            # 5f) Anti-"reject-all" positive + true-negative adjudication proof via molecule_adjudication.adjudicate():
            # Same confirmed L-macrocycle chemistry:
            # - Passing criteria sample -> bucket == "promotable"
            # - Failing criteria sample -> bucket == "rejected" (true negative, NOT insufficient_evidence!)
            # - Unconfirmed identity / missing receptor -> bucket == "insufficient_evidence"
            key_pass = "head_tail:ACDEFGHIK"
            key_neg = "head_tail:ACDEFGHIL"
            key_unconf = "head_tail:ACDEFGHIM"
            adj = molecule_adjudication.adjudicate(
                evaluation_records=[
                    {
                        "canonical_entity_key": key_pass,
                        "evaluation_id": "eval_pass_1",
                        "stage": "stage2",
                        "disposition": "PROMOTABLE",
                        "overall_verdict": "PROMOTABLE",
                        "member_id": "m1",
                        "input_structure_sha256": "a" * 64,
                        "criteria_digest": "c" * 64,
                    },
                    {
                        "canonical_entity_key": key_neg,
                        "evaluation_id": "eval_neg_1",
                        "stage": "stage2",
                        "disposition": "REJECTED",
                        "overall_verdict": "REJECTED",
                        "member_id": "m2",
                        "input_structure_sha256": "b" * 64,
                        "criteria_digest": "c" * 64,
                    },
                    {
                        "canonical_entity_key": key_unconf,
                        "evaluation_id": "eval_unconf_1",
                        "stage": "stage2",
                        "disposition": "INSUFFICIENT_EVIDENCE",
                        "overall_verdict": "INSUFFICIENT_EVIDENCE",
                        "member_id": "m3",
                        "input_structure_sha256": "d" * 64,
                        "criteria_digest": "c" * 64,
                    },
                ],
                generated_keys={key_pass, key_neg, key_unconf},
            )
            by_key = {m["canonical_entity_key"]: m["bucket"] for m in adj["unique_molecules"]}
            self.assertEqual(by_key[key_pass], "promotable")
            self.assertEqual(by_key[key_neg], "rejected")
            self.assertEqual(by_key[key_unconf], "insufficient_evidence")

    # ------------------------------------------------------------------
    # Dimension 6: Zero-overhead scheduling, read-only diagnostic & incremental exec_key
    # ------------------------------------------------------------------
    def test_06_dim6_zero_overhead_isolation_readonly_diagnostic_and_incremental_exec_key(self) -> None:
        study = w2._open_wave25_study(self)
        conn, rid = study.conn, study.run_id
        assets = ArtifactService(conn)

        # 6a) Normal run & scientific zero-pass SUCCEEDED node -> 0 incidents, 0 diagnostic wakes, 0 pre-search turns!
        self.assertEqual(fault_triage.brief_incidents(conn, rid), [])
        zero_pass_cohort = assets.put(
            run_id=rid,
            content=json.dumps({
                "schema": "gx.candidate_cohort/3",
                "candidates": [{"candidate_id": "c0", "verdicts": {"overall_verdict": "REJECTED"}}],
                "summary": {"total": 1, "promotable": 0, "rejected": 1},
            }),
            kind="gx_candidate_cohort",
            media_type="application/json",
            put_by="test",
            origin="INGEST",
        ).artifact_ref
        ts_ref = assets.put(
            run_id=rid,
            content=json.dumps({"schema": "gx.target_spec/2", "target_id": "T6", "target_chains": ["A"]}),
            kind="gx_target_spec",
            media_type="application/json",
            put_by="test",
            origin="INGEST",
        ).artifact_ref
        alt_struct = assets.put(
            run_id=rid,
            content="data_ALT6\n_atom_site.id 1\n",
            kind="mmcif_structure",
            media_type="chemical/x-mmcif",
            put_by="test",
            origin="INGEST",
        ).artifact_ref
        v6_goal.record_observation(conn, rid, zero_pass_cohort, source="zp")
        v6_goal.record_observation(conn, rid, ts_ref, source="ts6")
        v6_goal.record_observation(conn, rid, alt_struct, source="alt6")
        # Seal initial turn so observations enter Lead's visible context (NO catalog pre-search!)
        study.call(study.lead, v6_native.DECIDE, {"decision": w2.draft()}, "seal-dim6")
        lead1 = study.next_actor("run")

        # Direct dispatch without any mandatory catalog pre-search or approval ceremony!
        d1 = study.call(
            lead1,
            v6_native.DECIDE,
            {
                "decision": {
                    "rationale": "Dispatch Stage-1 directly without pre-search ceremony.",
                    "evidence_refs": [study.materials[0], ts_ref],
                    "ops": [{
                        "op": "add_node",
                        "node": "local:s1_zero_pass",
                        "capability": "macrocycle-stage1-filter@4",
                        "inputs": {"structure": study.materials[0], "target_spec": ts_ref},
                        "parameters": {},
                        "question": "Screen candidate.",
                    }],
                }
            },
            "dim6-direct-dispatch",
        )
        n1_id = d1["aliases"]["local:s1_zero_pass"]
        n1 = conn.execute("SELECT * FROM v6_nodes WHERE node_id=?", (n1_id,)).fetchone()
        # Settle SUCCEEDED with 0-pass scientific negative cohort -> 0 incidents, 0 diagnostic wakes!
        v6_jobs._finish(conn, n1, "SUCCEEDED", result=zero_pass_cohort, job_id=None, job_status="SUCCEEDED")
        self.assertEqual(fault_triage.brief_incidents(conn, rid), [])
        self.assertEqual(
            conn.execute(
                "SELECT COUNT(*) FROM v62_modules WHERE run_id=? AND json_extract(grant_json,'$.diagnostic_readonly')=1",
                (rid,),
            ).fetchone()[0],
            0,
        )

        # 6b) Incremental exec_key verification on an active branch (using deterministic pinned capability macrocycle-target-prep@4):
        # Identical execution identity -> identical exec_key (reattach / +0 new GPU Jobs);
        # Changed input / parameter / plugin version -> distinct exec_key ONLY for affected node!
        lead2 = study.next_actor("run")
        d2 = study.call(
            lead2,
            v6_native.DECIDE,
            {
                "decision": {
                    "rationale": "Compare identical vs modified downstream node exec_key on the same branch.",
                    "evidence_refs": [study.materials[0], alt_struct],
                    "ops": [
                        {
                            "op": "open_branch",
                            "branch": "local:ek_branch",
                            "hypothesis": "Verify incremental exec_key reuse vs invalidation.",
                        },
                        {
                            "op": "add_node",
                            "branch": "local:ek_branch",
                            "node": "local:tp_same_a",
                            "capability": "macrocycle-target-prep@4",
                            "inputs": [study.materials[0]],
                            "parameters": {},
                            "question": "Identical execution identity A.",
                        },
                        {
                            "op": "add_node",
                            "branch": "local:ek_branch",
                            "node": "local:tp_same_b",
                            "capability": "macrocycle-target-prep@4",
                            "inputs": [study.materials[0]],
                            "parameters": {},
                            "question": "Identical execution identity B (must share exec_key!).",
                        },
                        {
                            "op": "add_node",
                            "branch": "local:ek_branch",
                            "node": "local:tp_changed_in",
                            "capability": "macrocycle-target-prep@4",
                            "inputs": [alt_struct],
                            "parameters": {},
                            "question": "Modified downstream input (must get new exec_key!).",
                        },
                        {
                            "op": "add_node",
                            "branch": "local:ek_branch",
                            "node": "local:tp_changed_param",
                            "capability": "macrocycle-target-prep@4",
                            "inputs": [study.materials[0]],
                            "parameters": {"chemistry": "disulfide"},
                            "question": "Modified parameter (must get new exec_key!).",
                        },
                    ],
                }
            },
            "dim6-exec-key-check",
        )
        na = conn.execute("SELECT * FROM v6_nodes WHERE node_id=?", (d2["aliases"]["local:tp_same_a"],)).fetchone()
        nb = conn.execute("SELECT * FROM v6_nodes WHERE node_id=?", (d2["aliases"]["local:tp_same_b"],)).fetchone()
        nc = conn.execute("SELECT * FROM v6_nodes WHERE node_id=?", (d2["aliases"]["local:tp_changed_in"],)).fetchone()
        nd = conn.execute("SELECT * FROM v6_nodes WHERE node_id=?", (d2["aliases"]["local:tp_changed_param"],)).fetchone()
        v6_jobs._compile(conn, na, [study.materials[0]])
        v6_jobs._compile(conn, nb, [study.materials[0]])
        v6_jobs._compile(conn, nc, [alt_struct])
        v6_jobs._compile(conn, nd, [study.materials[0]])
        ek_a = conn.execute("SELECT exec_key FROM v6_nodes WHERE node_id=?", (na["node_id"],)).fetchone()[0]
        ek_b = conn.execute("SELECT exec_key FROM v6_nodes WHERE node_id=?", (nb["node_id"],)).fetchone()[0]
        ek_c = conn.execute("SELECT exec_key FROM v6_nodes WHERE node_id=?", (nc["node_id"],)).fetchone()[0]
        ek_d = conn.execute("SELECT exec_key FROM v6_nodes WHERE node_id=?", (nd["node_id"],)).fetchone()[0]
        self.assertIsNotNone(ek_a)
        self.assertEqual(ek_a, ek_b, "Identical execution identity MUST produce identical exec_key for zero-cost reuse!")
        self.assertNotEqual(ek_a, ek_c, "Changed input digest MUST compute a new incremental exec_key!")
        self.assertNotEqual(ek_a, ek_d, "Changed parameter MUST compute a new incremental exec_key!")

        # 6c) Adjudication-only offline re-evaluation creates +0 new Jobs!
        jobs_before = conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
        re_adj = molecule_adjudication.adjudicate(
            evaluation_records=[{
                "canonical_entity_key": "head_tail:ACDEFG",
                "evaluation_id": "eval_offline_1",
                "stage": "stage2",
                "disposition": "REJECTED",
                "overall_verdict": "REJECTED",
                "member_id": "m1",
                "input_structure_sha256": "e" * 64,
                "criteria_digest": "f" * 64,
            }],
            generated_keys={"head_tail:ACDEFG"},
        )
        self.assertEqual(re_adj["summary"]["rejected"], 1)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0], jobs_before)


if __name__ == "__main__":
    unittest.main()
