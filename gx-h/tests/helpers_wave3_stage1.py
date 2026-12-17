"""Wave 3 Stage-1 layered fixed-receptor verification test helpers.

Moved out of `gx_core/p0/version_routing.py` in Step 10 Batch 2 Stage 2C (`2C.0a`)
so synthetic test fixtures and subprocess verification harnesses live under `tests/`
rather than inside core runtime modules.
"""
from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path
import subprocess
import sys
import tempfile
from typing import Any

from gx_core import config
from gx_core.p0 import catalog_index, method_selection_guard
from gx_core.p0.version_routing import check_receptor_chain_integrity


def _build_synthetic_fixed_receptor_fixture(work_dir: Path) -> dict[str, Any]:
    """Create a deterministic fixed-receptor cyclic-peptide positive complex + receptor-rewritten negative."""
    # Receptor chain A: 6-residue backbone MET-ALA-GLY-SER-THR-VAL far from binder
    # Binder chain P: 6-residue head-to-tail closed cyclic peptide GLY-ALA-PRO-GLY-ALA-PRO
    # with valid C_last-N_first amide geometry (1.33 A, no OXT, native _struct_conn).
    def _make_cif(receptor_res: list[str]) -> str:
        lines = [
            "data_stage1_verify",
            "loop_",
            "_atom_site.group_PDB",
            "_atom_site.id",
            "_atom_site.type_symbol",
            "_atom_site.label_atom_id",
            "_atom_site.label_alt_id",
            "_atom_site.label_comp_id",
            "_atom_site.label_asym_id",
            "_atom_site.label_entity_id",
            "_atom_site.label_seq_id",
            "_atom_site.pdbx_PDB_ins_code",
            "_atom_site.Cartn_x",
            "_atom_site.Cartn_y",
            "_atom_site.Cartn_z",
            "_atom_site.occupancy",
            "_atom_site.B_iso_or_equiv",
            "_atom_site.auth_seq_id",
            "_atom_site.auth_comp_id",
            "_atom_site.auth_asym_id",
            "_atom_site.auth_atom_id",
            "_atom_site.pdbx_PDB_model_num",
        ]
        aid = 1
        # Chain A (fixed receptor) placed at x = 20..40, well clear of binder at origin
        for r_idx, comp in enumerate(receptor_res, start=1):
            base_x = 20.0 + (r_idx - 1) * 3.8
            for aname, el, dx, dy, dz in (
                ("N", "N", 0.0, 0.0, 0.0),
                ("CA", "C", 1.46, 0.0, 0.0),
                ("C", "C", 2.40, 1.20, 0.0),
                ("O", "O", 2.40, 2.42, 0.0),
            ):
                lines.append(
                    f"ATOM {aid} {el} {aname} . {comp} A 1 {r_idx} ? "
                    f"{base_x + dx:.3f} {dy:.3f} {dz:.3f} 1.00 10.00 {r_idx} {comp} A {aname} 1"
                )
                aid += 1
        # Chain P (6-residue closed ring on circle of radius 3.4 A so all non-adjacent atoms > 2.4 A
        # and C_6 -> N_1 = 1.33 A with valid peptide angles and CA_6 -> CA_1 >= 3.8 A)
        binder_res = ["GLY", "ALA", "PRO", "GLY", "ALA", "PRO"]
        n_res = len(binder_res)
        radius = 4.2
        cas = [
            (radius * math.cos(2.0 * math.pi * k / n_res), radius * math.sin(2.0 * math.pi * k / n_res), 0.0)
            for k in range(n_res)
        ]
        # Precompute peptide C_k and N_{k+1} on each chord with a 0.85 A radial bulge so:
        # |C_k - N_{k+1}| = 1.330 A, CA-C-N ~ 149 deg in [85,155], C-N-CA ~ 149 deg in [85,180], O-C-N = 90 deg.
        c_pos: list[tuple[float, float, float]] = [(0.0, 0.0, 0.0)] * n_res
        n_pos: list[tuple[float, float, float]] = [(0.0, 0.0, 0.0)] * n_res
        for k in range(n_res):
            a = cas[k]
            b = cas[(k + 1) % n_res]
            mx, my = 0.5 * (a[0] + b[0]), 0.5 * (a[1] + b[1])
            mnorm = math.hypot(mx, my) or 1.0
            rx, ry = mx / mnorm, my / mnorm
            dx, dy = b[0] - a[0], b[1] - a[1]
            dnorm = math.hypot(dx, dy) or 1.0
            tx, ty = dx / dnorm, dy / dnorm
            bulge = 0.85
            c_pos[k] = (mx - 0.665 * tx + bulge * rx, my - 0.665 * ty + bulge * ry, 0.0)
            n_pos[(k + 1) % n_res] = (mx + 0.665 * tx + bulge * rx, my + 0.665 * ty + bulge * ry, 0.0)
        for k, comp in enumerate(binder_res):
            nx, ny, nz = n_pos[k]
            ca_cur = cas[k]
            cx, cy, cz = c_pos[k]
            ox, oy, oz = cx, cy, 1.23
            r_idx = k + 1
            for aname, el, x, y, z in (
                ("N", "N", nx, ny, nz),
                ("CA", "C", ca_cur[0], ca_cur[1], ca_cur[2]),
                ("C", "C", cx, cy, cz),
                ("O", "O", ox, oy, oz),
            ):
                lines.append(
                    f"ATOM {aid} {el} {aname} . {comp} P 2 {r_idx} ? "
                    f"{x:.3f} {y:.3f} {z:.3f} 1.00 10.00 {r_idx} {comp} P {aname} 1"
                )
                aid += 1
        lines.extend([
            "#",
            "loop_",
            "_struct_conn.id",
            "_struct_conn.conn_type_id",
            "_struct_conn.ptnr1_label_asym_id",
            "_struct_conn.ptnr1_label_comp_id",
            "_struct_conn.ptnr1_label_seq_id",
            "_struct_conn.ptnr1_label_atom_id",
            "_struct_conn.ptnr1_auth_asym_id",
            "_struct_conn.ptnr1_auth_comp_id",
            "_struct_conn.ptnr1_auth_seq_id",
            "_struct_conn.ptnr1_auth_atom_id",
            "_struct_conn.ptnr2_label_asym_id",
            "_struct_conn.ptnr2_label_comp_id",
            "_struct_conn.ptnr2_label_seq_id",
            "_struct_conn.ptnr2_label_atom_id",
            "_struct_conn.ptnr2_auth_asym_id",
            "_struct_conn.ptnr2_auth_comp_id",
            "_struct_conn.ptnr2_auth_seq_id",
            "_struct_conn.ptnr2_auth_atom_id",
            "_struct_conn.details",
            "covale1 covale P PRO 6 C P PRO 6 C P GLY 1 N P GLY 1 N native_head_tail_amide",
            "#",
        ])
        return "\n".join(lines) + "\n"

    pos_text = _make_cif(["MET", "ALA", "GLY", "SER", "THR", "VAL"])
    # Negative control: rewrite receptor chain A residues 1-3 (MET-ALA-GLY -> TRP-TYR-PHE) while keeping forbidden res 6 (VAL) intact
    neg_text = _make_cif(["TRP", "TYR", "PHE", "SER", "THR", "VAL"])

    pos_path = work_dir / "positive_fixed_receptor.cif"
    neg_path = work_dir / "negative_rewritten_receptor.cif"
    pos_path.write_text(pos_text, encoding="utf-8")
    neg_path.write_text(neg_text, encoding="utf-8")

    spec = {
        "schema": "gx.target_spec/2",
        "target_id": "verify_fixed_receptor_ref",
        "screening": {"decision": "permitted", "reason": "Offline verification fixture"},
        "entities": [
            {"chain": "A", "role": "receptor", "sequence": "MAGSTV"},
        ],
        "hotspot_origin": "literature",
        "hotspot_residues": [{"chain": "A", "number": 4, "scheme": "auth", "expected_residue": "SER"}],
        "forbidden_residues": [{"chain": "A", "number": 6, "scheme": "auth", "expected_residue": "VAL"}],
        "forbidden_clearance_angstrom": 4.0,
        "design_constraints": {
            "chemistry": "head_to_tail_amide",
            "length_min": 6,
            "length_max": 14,
            "fixed_receptor": True,
        },
    }
    spec_path = work_dir / "target_spec.json"
    spec_path.write_text(json.dumps(spec, indent=2) + "\n", encoding="utf-8")
    return {
        "target_spec": spec,
        "target_spec_path": spec_path,
        "target_spec_sha256": hashlib.sha256(spec_path.read_bytes()).hexdigest(),
        "positive_path": pos_path,
        "positive_text": pos_text,
        "positive_sha256": hashlib.sha256(pos_path.read_bytes()).hexdigest(),
        "negative_path": neg_path,
        "negative_text": neg_text,
        "negative_sha256": hashlib.sha256(neg_path.read_bytes()).hexdigest(),
    }


def verify_stage1_v5_layered(
    *,
    enforce_upstream_receptor_guard: bool = False,
) -> dict[str, Any]:
    """Run honest layered verification of `macrocycle-stage1-filter@5` from formal entry to plugin body.

    Never forces green: explicitly documents who checked using what reference and whether
    upstream entry, plugin body, or neither blocked the receptor-rewritten negative control.
    """
    plugin_dir = config.HARNESS_ROOT / "plugins" / "installed" / "org.gx.macrocycle-stage1-filter" / "1.3.0"
    script_path = plugin_dir / "job-scripts" / "macrocycle_stage1_filter.py"
    manifest_path = plugin_dir / "methods" / "macrocycle-stage1-filter.json"
    manifest_v4_path = (
        config.HARNESS_ROOT / "plugins" / "installed" / "org.gx.macrocycle-stage1-filter" / "1.2.1"
        / "methods" / "macrocycle-stage1-filter.json"
    )
    m5 = json.loads(manifest_path.read_text(encoding="utf-8"))["manifest"]
    m4 = json.loads(manifest_v4_path.read_text(encoding="utf-8"))["manifest"]
    cards_by_cap = {c["capability_version"]: c for c in catalog_index.installed_methods()}
    card5 = cards_by_cap.get("macrocycle-stage1-filter@5", {})
    card4 = cards_by_cap.get("macrocycle-stage1-filter@4", {})

    with tempfile.TemporaryDirectory(prefix="gx-stage1-verify-") as td:
        work = Path(td)
        fx = _build_synthetic_fixed_receptor_fixture(work)

        # Layer 1: Formal dispatch entry checks
        guard_res = method_selection_guard.assess_node_selection(
            capability="macrocycle-stage1-filter@5",
            card_meta=card5,
            question="Validate fixed-receptor cyclic peptide complex closure and clearance.",
            target_spec_doc=fx["target_spec"],
            installed_cards=list(cards_by_cap.values()),
        )
        upstream_coord_check = None
        upstream_blocked = False
        if enforce_upstream_receptor_guard:
            upstream_coord_check = check_receptor_chain_integrity(fx["negative_text"], fx["target_spec"])
            upstream_blocked = not upstream_coord_check["intact"]
        else:
            # Current formal dispatch entry checks method metadata (produces/acts_on), not coordinate receptor sequence
            upstream_blocked = guard_res.get("verdict") == "conflict"

        upstream_receipt = {
            "layer": "formal_dispatch_entry",
            "checked_by": (
                "gx_core.p0.version_routing.check_receptor_chain_integrity + method_selection_guard"
                if enforce_upstream_receptor_guard
                else "gx_core.p0.method_selection_guard.assess_node_selection"
            ),
            "reference_used": {
                "target_spec_sha256": fx["target_spec_sha256"],
                "receptor_chain": "A",
                "expected_sequence": "MAGSTV",
                "negative_structure_sha256": fx["negative_sha256"],
            },
            "selection_guard_verdict": guard_res.get("verdict"),
            "coordinate_integrity_check": upstream_coord_check,
            "blocked_negative": upstream_blocked,
        }

        # Layer 2: Plugin body (`macrocycle-stage1-filter@5`) executed directly on positive & negative fixtures
        def _run_v5(struct_path: Path, out_subdir: Path) -> dict[str, Any]:
            out_subdir.mkdir(parents=True, exist_ok=True)
            cmd = [
                sys.executable, "-I", "-B", str(script_path),
                "--structure", str(struct_path),
                "--target-spec", str(fx["target_spec_path"]),
                "--parent-cohort", str(fx["target_spec_path"]),
                "--binder-chain=",
                "--parent-member-id=",
                f"--bond-min-angstrom={m5['parameter_defaults']['bond_min_angstrom']}",
                f"--bond-max-angstrom={m5['parameter_defaults']['bond_max_angstrom']}",
                "--require-struct-conn", str(m5["parameter_defaults"]["require_struct_conn"]),
                "--min-clash-angstrom", str(m5["parameter_defaults"]["min_clash_angstrom"]),
                f"--forbidden-clearance-angstrom={m5['parameter_defaults']['forbidden_clearance_angstrom']}",
                "--out", str(out_subdir),
            ]
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
            cohort_file = out_subdir / "candidate-cohort.json"
            verdict = None
            if cohort_file.is_file():
                doc = json.loads(cohort_file.read_text(encoding="utf-8"))
                cands = doc.get("candidates") or []
                if cands:
                    verdict = (cands[0].get("verdicts") or {}).get("overall_verdict")
            return {
                "exit_code": proc.returncode,
                "overall_verdict": verdict,
                "passing_cif_written": (out_subdir / "passing-candidate.cif").is_file(),
                "stderr_excerpt": (proc.stderr or "").strip()[:240],
            }

        pos_run = _run_v5(fx["positive_path"], work / "out_pos")
        neg_run = _run_v5(fx["negative_path"], work / "out_neg")
        plugin_blocked_neg = (neg_run["exit_code"] != 0) or (neg_run["overall_verdict"] != "PROMOTABLE")

        plugin_receipt = {
            "layer": "plugin_body",
            "checked_by": "macrocycle-stage1-filter@5 (org.gx.macrocycle-stage1-filter@1.3.0)",
            "reference_used": {
                "target_spec_sha256": fx["target_spec_sha256"],
                "positive_structure_sha256": fx["positive_sha256"],
                "negative_structure_sha256": fx["negative_sha256"],
            },
            "positive_result": pos_run,
            "negative_result": neg_run,
            "blocked_negative": plugin_blocked_neg,
        }

        if upstream_blocked and plugin_blocked_neg:
            actual_blocker = "both_upstream_and_plugin_body"
        elif upstream_blocked:
            actual_blocker = "upstream_entry"
        elif plugin_blocked_neg:
            actual_blocker = "plugin_body"
        else:
            actual_blocker = "neither"

        gaps: list[str] = []
        if not plugin_blocked_neg:
            if upstream_blocked:
                gaps.append(
                    "plugin_body_lacks_receptor_rewrite_check: negative control was blocked ONLY by "
                    "upstream_entry, NOT by macrocycle-stage1-filter@5 body (which returned "
                    f"exit_code={neg_run['exit_code']}, overall_verdict={neg_run['overall_verdict']!r})."
                )
            else:
                gaps.append(
                    "receptor_rewrite_not_blocked_by_upstream_or_plugin_body: mutated receptor chain A "
                    f"(MAGSTV -> WYFSTV) passed macrocycle-stage1-filter@5 with overall_verdict={neg_run['overall_verdict']!r}."
                )
        if m4["parameter_defaults"].get("require_struct_conn") == "true" and m5["parameter_defaults"].get("require_struct_conn") != "true":
            gaps.append(
                f"require_struct_conn_default_weakened: @4 defaults 'true' while @5 defaults "
                f"{m5['parameter_defaults'].get('require_struct_conn')!r}."
            )
        if not m5.get("required_data"):
            gaps.append("self_calibration_controls_absent: @5 omits @4's 3-control (4DJS/7BOB/6RLV) calibration gate.")
        if (card4.get("acts_on") or {}).get("fixed_receptor") is True and (card5.get("acts_on") or {}).get("fixed_receptor") is not True:
            gaps.append(
                f"acts_on_semantic_narrowing: @4 declares acts_on={card4.get('acts_on')} while @5 declares acts_on={card5.get('acts_on')}."
            )

        positive_ok = (pos_run["exit_code"] == 0 and pos_run["overall_verdict"] == "PROMOTABLE")
        # Compatibility requires positive pass, negative blocked, AND zero parity regressions (and never credits plugin body if only upstream blocked)
        compatibility_confirmed = bool(positive_ok and plugin_blocked_neg and not gaps)
        recommended_default = "macrocycle-stage1-filter@5" if compatibility_confirmed else "macrocycle-stage1-filter@4"

        return {
            "schema": "gx.capability_compatibility_verification/1",
            "capability_family": "macrocycle-stage1-filter",
            "candidate_version": "macrocycle-stage1-filter@5",
            "existing_verified_binding": "macrocycle-stage1-filter@4",
            "positive_case_passed": positive_ok,
            "upstream_entry_check": upstream_receipt,
            "plugin_body_check": plugin_receipt,
            "actual_blocker": actual_blocker,
            "plugin_body_proved_fixed_receptor_check": plugin_blocked_neg,
            "compatibility_confirmed": compatibility_confirmed,
            "recommended_default_route": recommended_default,
            "gaps": gaps,
        }


def verify_stage1_v6_layered() -> dict[str, Any]:
    """Run layered fixed-receptor & parity verification of `macrocycle-stage1-filter@6` (`1.4.0`)."""
    plugin_dir = config.HARNESS_ROOT / "plugins" / "installed" / "org.gx.macrocycle-stage1-filter" / "1.4.0"
    script_path = plugin_dir / "job-scripts" / "stage1_filter_v6.py"
    manifest_path = plugin_dir / "methods" / "macrocycle-stage1-filter.json"
    controls_dir = config.HARNESS_ROOT / "var" / "science-data" / "cyclic-closure-controls"
    m6 = json.loads(manifest_path.read_text(encoding="utf-8"))["manifest"]
    cards_by_cap = {c["capability_version"]: c for c in catalog_index.installed_methods()}
    card6 = cards_by_cap.get("macrocycle-stage1-filter@6", {})

    with tempfile.TemporaryDirectory(prefix="gx-stage1-v6-verify-") as td:
        work = Path(td)
        fx = _build_synthetic_fixed_receptor_fixture(work)

        def _run_v6(struct_path: Path, out_subdir: Path) -> dict[str, Any]:
            out_subdir.mkdir(parents=True, exist_ok=True)
            cmd = [
                sys.executable, "-I", "-B", str(script_path),
                "--structure", str(struct_path),
                "--target-spec", str(fx["target_spec_path"]),
                "--parent-cohort", str(fx["target_spec_path"]),
                "--controls", str(controls_dir),
                "--binder-chain=",
                "--parent-member-id=",
                f"--bond-min-angstrom={m6['parameter_defaults']['bond_min_angstrom']}",
                f"--bond-max-angstrom={m6['parameter_defaults']['bond_max_angstrom']}",
                "--require-struct-conn", str(m6["parameter_defaults"]["require_struct_conn"]),
                "--min-clash-angstrom", str(m6["parameter_defaults"]["min_clash_angstrom"]),
                f"--forbidden-clearance-angstrom={m6['parameter_defaults']['forbidden_clearance_angstrom']}",
                "--out", str(out_subdir),
            ]
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
            cohort_file = out_subdir / "candidate-cohort.json"
            verdict = None
            mut_count = None
            if cohort_file.is_file():
                doc = json.loads(cohort_file.read_text(encoding="utf-8"))
                cands = doc.get("candidates") or []
                if cands:
                    verdict = (cands[0].get("verdicts") or {}).get("overall_verdict")
                    mut_count = (cands[0].get("raw_measurements") or {}).get("receptor_mutation_count")
            return {
                "exit_code": proc.returncode,
                "overall_verdict": verdict,
                "receptor_mutation_count": mut_count,
                "passing_cif_written": (out_subdir / "passing-candidate.cif").is_file(),
                "stderr_excerpt": (proc.stderr or "").strip()[:240],
            }

        pos_run = _run_v6(fx["positive_path"], work / "out_pos")
        neg_run = _run_v6(fx["negative_path"], work / "out_neg")
        positive_ok = (
            pos_run["exit_code"] == 0
            and pos_run["overall_verdict"] == "PROMOTABLE"
            and pos_run["passing_cif_written"] is True
        )
        plugin_blocked_neg = (
            neg_run["overall_verdict"] in ("CONTRADICTED", "REJECTED")
            and neg_run["passing_cif_written"] is False
            and (neg_run["receptor_mutation_count"] or 0) > 0
        )

        gaps: list[str] = []
        if not positive_ok:
            gaps.append(f"positive_case_failed: {pos_run}")
        if not plugin_blocked_neg:
            gaps.append(f"plugin_body_did_not_block_receptor_rewrite: {neg_run}")
        if m6["parameter_defaults"].get("require_struct_conn") != "true":
            gaps.append("require_struct_conn_default_not_true")
        if not m6.get("required_data"):
            gaps.append("self_calibration_controls_absent")
        if (card6.get("acts_on") or {}).get("fixed_receptor") is not True:
            gaps.append(f"acts_on_missing_fixed_receptor_true: {card6.get('acts_on')}")

        compatibility_confirmed = bool(positive_ok and plugin_blocked_neg and not gaps)
        return {
            "schema": "gx.capability_compatibility_verification/1",
            "capability_family": "macrocycle-stage1-filter",
            "candidate_version": "macrocycle-stage1-filter@6",
            "existing_verified_binding": "macrocycle-stage1-filter@4",
            "positive_case_passed": positive_ok,
            "plugin_body_check": {
                "positive_result": pos_run,
                "negative_result": neg_run,
                "blocked_negative": plugin_blocked_neg,
            },
            "actual_blocker": "plugin_body" if plugin_blocked_neg else "neither",
            "plugin_body_proved_fixed_receptor_check": plugin_blocked_neg,
            "compatibility_confirmed": compatibility_confirmed,
            "recommended_default_route": (
                "macrocycle-stage1-filter@6" if compatibility_confirmed else "macrocycle-stage1-filter@4"
            ),
            "gaps": gaps,
        }
