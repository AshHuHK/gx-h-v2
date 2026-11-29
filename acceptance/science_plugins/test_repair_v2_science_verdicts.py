"""Offline counterexample test suite for Repair 1 (Versioned Macrocycle Suite 1.1.0 / @2 & Scientific Verdicts).

Tests every scientific invariant offline (zero GPU, zero network) by running the real
1.1.0 job scripts against deterministic synthetic mmCIF structures and mock BoltzGen /
Boltz-2 entrypoints, plus verifying catalog discovery, ranking, schema compliance, and
legacy 1.0.0/@1 compatibility.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

try:
    import jsonschema  # type: ignore
except ImportError:  # pragma: no cover - .venv is stdlib+numpy without jsonschema
    jsonschema = None
import numpy as np

ROOT = Path(__file__).resolve().parents[2]
GX_H = ROOT / "gx-h"
sys.path.insert(0, str(GX_H))

from gx_core import contracts  # noqa: E402
from gx_core.p0 import capability_views, catalog_index, harness_policy, v621_metrics  # noqa: E402
from gx_core.plugins import loader  # noqa: E402

SCHEMA_PATH = GX_H / "contracts/science_io.schema.json"
PLUGINS = GX_H / "plugins/installed"

TARGET_PREP_V2 = PLUGINS / "org.gx.macrocycle-target-prep/1.1.0/job-scripts/target_prep.py"
BOLTZGEN_V2 = PLUGINS / "org.gx.macrocycle-boltzgen/1.1.0/job-scripts/boltzgen_macrocycle.py"
STAGE1_V2 = PLUGINS / "org.gx.macrocycle-stage1-filter/1.1.0/job-scripts/stage1_filter.py"
COFOLD_V2 = PLUGINS / "org.gx.macrocycle-cofold-eval/1.1.0/job-scripts/boltz2_cofold_eval.py"

EXPECTED_CONTRACT_SHA = "67e45fda1fe869ed9e1b128e4849896ff6536069503b7b44e228059816811450"


class _StdlibSchemaValidator:
    """Minimal Draft-2020-12 JSON Schema validator used when jsonschema is not installed in .venv."""

    def __init__(self, root_schema: dict[str, Any]):
        self._root = root_schema

    def _resolve(self, ref: str) -> dict[str, Any]:
        node: Any = self._root
        for part in ref.lstrip("#/").split("/"):
            node = node[part]
        return node

    def _type_ok(self, val: Any, expected: str) -> bool:
        if expected == "object":
            return isinstance(val, dict)
        if expected == "array":
            return isinstance(val, list)
        if expected == "string":
            return isinstance(val, str)
        if expected == "boolean":
            return isinstance(val, bool)
        if expected == "integer":
            return isinstance(val, int) and not isinstance(val, bool)
        if expected == "number":
            return isinstance(val, (int, float)) and not isinstance(val, bool)
        if expected == "null":
            return val is None
        return True

    def _errors(self, val: Any, schema: dict[str, Any], path: list[Any]) -> list[str]:
        if "$ref" in schema:
            return self._errors(val, self._resolve(schema["$ref"]), path)
        errs: list[str] = []
        if "oneOf" in schema:
            matches = [self._errors(val, sub, path) for sub in schema["oneOf"]]
            valid_count = sum(1 for m in matches if not m)
            if valid_count != 1:
                best = min(matches, key=len) if matches else ["no matching oneOf branch"]
                errs.append(f"{path}: matched {valid_count} oneOf branches (expected 1); closest: {best[:3]}")
            return errs
        if "const" in schema and val != schema["const"]:
            errs.append(f"{path}: expected const {schema['const']!r}, got {val!r}")
        if "enum" in schema and val not in schema["enum"]:
            errs.append(f"{path}: {val!r} not in enum {schema['enum']!r}")
        if "type" in schema:
            types = schema["type"] if isinstance(schema["type"], list) else [schema["type"]]
            if not any(self._type_ok(val, t) for t in types):
                errs.append(f"{path}: expected type {types}, got {type(val).__name__}")
                return errs
        if isinstance(val, str):
            if "minLength" in schema and len(val) < schema["minLength"]:
                errs.append(f"{path}: string length {len(val)} < {schema['minLength']}")
            if "maxLength" in schema and len(val) > schema["maxLength"]:
                errs.append(f"{path}: string length {len(val)} > {schema['maxLength']}")
            if "pattern" in schema and not re.search(schema["pattern"], val):
                errs.append(f"{path}: {val!r} does not match pattern {schema['pattern']!r}")
        if isinstance(val, (int, float)) and not isinstance(val, bool):
            if "minimum" in schema and val < schema["minimum"]:
                errs.append(f"{path}: {val} < minimum {schema['minimum']}")
            if "exclusiveMinimum" in schema and val <= schema["exclusiveMinimum"]:
                errs.append(f"{path}: {val} <= exclusiveMinimum {schema['exclusiveMinimum']}")
        if isinstance(val, list):
            if "minItems" in schema and len(val) < schema["minItems"]:
                errs.append(f"{path}: array len {len(val)} < {schema['minItems']}")
            if "maxItems" in schema and len(val) > schema["maxItems"]:
                errs.append(f"{path}: array len {len(val)} > {schema['maxItems']}")
            if "items" in schema and isinstance(schema["items"], dict):
                for idx, item in enumerate(val):
                    errs.extend(self._errors(item, schema["items"], [*path, idx]))
        if isinstance(val, dict):
            for req in schema.get("required", ()):
                if req not in val:
                    errs.append(f"{path}: missing required key {req!r}")
            props = schema.get("properties") or {}
            addl = schema.get("additionalProperties", True)
            for k, v in val.items():
                if k in props:
                    errs.extend(self._errors(v, props[k], [*path, k]))
                elif addl is False:
                    errs.append(f"{path}: unexpected additional property {k!r}")
                elif isinstance(addl, dict):
                    errs.extend(self._errors(v, addl, [*path, k]))
        return errs

    def iter_errors(self, doc: dict[str, Any]):
        for msg in self._errors(doc, self._root, []):
            yield type("_Err", (), {"absolute_path": [], "message": msg})()


def _load_validator():
    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    if jsonschema is not None:
        return jsonschema.Draft202012Validator(schema)
    return _StdlibSchemaValidator(schema)


def _assert_schema_valid(validator, doc: dict[str, Any]) -> None:
    errors = list(validator.iter_errors(doc))
    if errors:
        msg = "; ".join(f"{list(e.absolute_path)}: {e.message}" for e in errors[:5])
        raise AssertionError(f"Document {doc.get('schema')!r} failed science_io.schema.json: {msg}")


def _make_ring_atoms(
    chain: str,
    n_res: int = 8,
    *,
    center: tuple[float, float, float] = (0.0, 0.0, 0.0),
    radius: float = 5.0,
    closing_bond: float = 1.33,
    comp_ids: list[str] | None = None,
    group_pdbs: list[str] | None = None,
    add_clash: bool = False,
) -> list[dict[str, Any]]:
    """Generate a geometrically clean cyclic peptide ring with exact C_last-N_first = closing_bond."""
    cx, cy, cz = center
    comps = comp_ids or ["ALA"] * n_res
    groups = group_pdbs or ["ATOM"] * n_res
    atoms: list[dict[str, Any]] = []

    # Place residue centers around a circle of radius >= 5 A so non-adjacent heavy atoms are > 3.5 A apart.
    angles = [2.0 * math.pi * i / n_res for i in range(n_res)]
    for i in range(n_res):
        th = angles[i]
        # Base CA position on ring
        ca_x = cx + radius * math.cos(th)
        ca_y = cy + radius * math.sin(th)
        ca_z = cz
        # Tangent direction around ring
        tx, ty = -math.sin(th), math.cos(th)
        # Outward radial direction
        rx, ry = math.cos(th), math.sin(th)

        n_pt = (ca_x - 0.6 * tx, ca_y - 0.6 * ty, ca_z)
        c_pt = (ca_x + 0.6 * tx, ca_y + 0.6 * ty, ca_z)
        o_pt = (c_pt[0] + 0.8 * rx, c_pt[1] + 0.8 * ry, ca_z + 0.5)
        cb_pt = (ca_x + 1.2 * rx, ca_y + 1.2 * ry, ca_z - 0.8)

        if i == 0:
            # Place residue 1 N at a known exact reference point near midpoint between res N and res 1
            n_pt = (cx + radius, cy - 0.6, cz)
        if i == n_res - 1:
            # Place residue N C at exact distance = closing_bond from residue 1 N along -y
            c_pt = (cx + radius, cy - 0.6 - closing_bond, cz)
            o_pt = (c_pt[0] + 1.0, c_pt[1], cz + 0.6)
        if add_clash and i == n_res // 2:
            # Deliberately place CB within 1.2 A of residue 0 CA (non-adjacent steric clash!)
            cb_pt = (cx + radius + 0.5, cy, cz)

        for aname, el, pt in (
            ("N", "N", n_pt),
            ("CA", "C", (ca_x, ca_y, ca_z)),
            ("C", "C", c_pt),
            ("O", "O", o_pt),
            ("CB", "C", cb_pt),
        ):
            atoms.append({
                "group_PDB": groups[i],
                "element": el,
                "atom_name": aname,
                "comp_id": comps[i],
                "chain": chain,
                "seq_idx": i + 1,
                "auth_seq_id": i + 1,
                "x": pt[0],
                "y": pt[1],
                "z": pt[2],
            })
    return atoms


def _make_target_atoms(
    chain: str = "A",
    n_res: int = 20,
    *,
    auth_start: int = 1,
    origin: tuple[float, float, float] = (0.0, 0.0, 0.0),
    comp_ids: list[str] | None = None,
) -> list[dict[str, Any]]:
    """Build a non-collinear target chain spanning x in [0, 76], y/z curving for well-conditioned Kabsch."""
    ox, oy, oz = origin
    comps = comp_ids or ["GLY", "ALA", "LEU", "VAL", "SER", "THR", "ASP", "GLU", "LYS", "ARG"] * ((n_res // 10) + 1)
    atoms: list[dict[str, Any]] = []
    for i in range(n_res):
        x = ox + 4.0 * i
        y = oy + 3.0 * math.sin(0.7 * i)
        z = oz + 2.5 * math.cos(0.5 * i)
        comp = comps[i]
        for aname, el, dx, dy, dz in (
            ("N", "N", -0.7, 0.0, 0.0),
            ("CA", "C", 0.0, 0.0, 0.0),
            ("C", "C", 0.7, 0.0, 0.0),
            ("O", "O", 0.7, 0.8, 0.0),
        ):
            atoms.append({
                "group_PDB": "ATOM",
                "element": el,
                "atom_name": aname,
                "comp_id": comp,
                "chain": chain,
                "seq_idx": i + 1,
                "auth_seq_id": auth_start + i,
                "x": x + dx,
                "y": y + dy,
                "z": z + dz,
            })
    return atoms


def _write_mmcif(
    path: Path,
    atoms: list[dict[str, Any]],
    *,
    struct_conns: list[tuple[str, str, str, str, int, str, str, str, int, str]] | None = None,
    block_name: str = "test_model",
) -> Path:
    lines = [
        f"data_{block_name}",
        "#",
    ]
    if struct_conns:
        lines.extend([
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
            "_struct_conn.ptnr1_symmetry",
            "_struct_conn.ptnr2_label_asym_id",
            "_struct_conn.ptnr2_label_comp_id",
            "_struct_conn.ptnr2_label_seq_id",
            "_struct_conn.ptnr2_label_atom_id",
            "_struct_conn.ptnr2_auth_asym_id",
            "_struct_conn.ptnr2_auth_comp_id",
            "_struct_conn.ptnr2_auth_seq_id",
            "_struct_conn.ptnr2_symmetry",
        ])
        for cid, ctype, ch1, comp1, seq1, a1, ch2, comp2, seq2, a2 in struct_conns:
            lines.append(
                f"{cid} {ctype} {ch1} {comp1} {seq1} {a1} {ch1} {comp1} {seq1} 1_555 "
                f"{ch2} {comp2} {seq2} {a2} {ch2} {comp2} {seq2} 1_555"
            )
        lines.append("#")

    lines.extend([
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
        "_atom_site.pdbx_formal_charge",
        "_atom_site.auth_seq_id",
        "_atom_site.auth_comp_id",
        "_atom_site.auth_asym_id",
        "_atom_site.auth_atom_id",
        "_atom_site.pdbx_PDB_model_num",
    ])
    chain_entity: dict[str, int] = {}
    for serial, a in enumerate(atoms, start=1):
        ch = a["chain"]
        if ch not in chain_entity:
            chain_entity[ch] = len(chain_entity) + 1
        ent = chain_entity[ch]
        lines.append(
            f"{a['group_PDB']} {serial} {a['element']} {a['atom_name']} . "
            f"{a['comp_id']} {ch} {ent} {a['seq_idx']} ? "
            f"{a['x']:.6f} {a['y']:.6f} {a['z']:.6f} "
            f"1.00 20.00 ? {a['auth_seq_id']} {a['comp_id']} {ch} {a['atom_name']} 1"
        )
    lines.append("#")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _make_synthetic_controls(ctrl_dir: Path) -> Path:
    """Create minimal valid 4DJS, 7BOB, 6RLV controls so stage1_filter self-calibration runs offline."""
    ctrl_dir.mkdir(parents=True, exist_ok=True)
    # 4DJS: THR 183 C -> ASN 179 N = 1.33 A
    _write_mmcif(
        ctrl_dir / "cpsea_head_tail_4djs.cif",
        [
            {"group_PDB": "ATOM", "element": "N", "atom_name": "N", "comp_id": "ASN", "chain": "A", "seq_idx": 1, "auth_seq_id": 179, "x": 0.0, "y": 0.0, "z": 0.0},
            {"group_PDB": "ATOM", "element": "C", "atom_name": "CA", "comp_id": "ASN", "chain": "A", "seq_idx": 1, "auth_seq_id": 179, "x": 1.4, "y": 0.0, "z": 0.0},
            {"group_PDB": "ATOM", "element": "C", "atom_name": "C", "comp_id": "THR", "chain": "A", "seq_idx": 2, "auth_seq_id": 183, "x": 0.0, "y": 1.33, "z": 0.0},
            {"group_PDB": "ATOM", "element": "C", "atom_name": "CA", "comp_id": "THR", "chain": "A", "seq_idx": 2, "auth_seq_id": 183, "x": 1.4, "y": 1.33, "z": 0.0},
        ],
    )
    # 7BOB: CYS 118 SG -> CYS 123 SG = 2.03 A
    _write_mmcif(
        ctrl_dir / "cpsea_disulfide_7bob.cif",
        [
            {"group_PDB": "ATOM", "element": "S", "atom_name": "SG", "comp_id": "CYS", "chain": "A", "seq_idx": 1, "auth_seq_id": 118, "x": 0.0, "y": 0.0, "z": 0.0},
            {"group_PDB": "ATOM", "element": "S", "atom_name": "SG", "comp_id": "CYS", "chain": "A", "seq_idx": 2, "auth_seq_id": 123, "x": 2.03, "y": 0.0, "z": 0.0},
        ],
    )
    # 6RLV: LYS 899 NZ -> ASP 903 CG = 1.33 A
    _write_mmcif(
        ctrl_dir / "cpsea_isopeptide_6rlv.cif",
        [
            {"group_PDB": "ATOM", "element": "N", "atom_name": "NZ", "comp_id": "LYS", "chain": "A", "seq_idx": 1, "auth_seq_id": 899, "x": 0.0, "y": 0.0, "z": 0.0},
            {"group_PDB": "ATOM", "element": "C", "atom_name": "CG", "comp_id": "ASP", "chain": "A", "seq_idx": 2, "auth_seq_id": 903, "x": 1.33, "y": 0.0, "z": 0.0},
        ],
    )
    return ctrl_dir


def _make_fake_boltz_cache(cache_dir: Path) -> Path:
    (cache_dir / "mols").mkdir(parents=True, exist_ok=True)
    for name in ("mols.tar", "boltz2_conf.ckpt", "boltz2_aff.ckpt"):
        (cache_dir / name).write_bytes(b"stub")
    return cache_dir


def _make_mock_boltz2_bin(
    script_path: Path,
    refolded_cif_src: Path,
    *,
    confidence: dict[str, Any] | None = None,
    plddt_len: int = 28,
    plddt_val: float = 0.85,
    pae_val: float = 4.5,
) -> Path:
    conf_json = json.dumps(confidence or {"iptm": 0.82, "ptm": 0.88, "complex_plddt": 0.86})
    code = f"""#!/usr/bin/env python3
import json, shutil, sys
from pathlib import Path
import numpy as np

args = sys.argv[1:]
out_dir = Path(args[args.index("--out_dir") + 1])
yaml_path = Path(args[1])
stem = yaml_path.stem
pred = out_dir / f"boltz_results_{{stem}}" / "predictions" / stem
pred.mkdir(parents=True, exist_ok=True)
shutil.copyfile({str(refolded_cif_src)!r}, pred / f"{{stem}}_model_0.cif")
(pred / f"confidence_{{stem}}_model_0.json").write_text({conf_json!r}, encoding="utf-8")
np.savez(pred / f"plddt_{{stem}}_model_0.npz", plddt=np.full(({plddt_len},), {plddt_val}, dtype=np.float64))
np.savez(pred / f"pae_{{stem}}_model_0.npz", pae=np.full(({plddt_len}, {plddt_len}), {pae_val}, dtype=np.float64))
"""
    script_path.write_text(code, encoding="utf-8")
    script_path.chmod(script_path.stat().st_mode | stat.S_IEXEC)
    return script_path


def _make_mock_boltzgen_bin(script_path: Path, design_cifs: list[Path]) -> Path:
    cif_list_repr = repr([str(p) for p in design_cifs])
    code = f"""#!/usr/bin/env python3
import shutil, sys
from pathlib import Path

args = sys.argv[1:]
if "--help" in args:
    print("--seed --step_scale --noise_scale --inverse_fold_avoid")
    sys.exit(0)
out_dir = Path(args[args.index("--output") + 1])
ifold = out_dir / "intermediate_designs_inverse_folded"
ifold.mkdir(parents=True, exist_ok=True)
for idx, src in enumerate({cif_list_repr}):
    shutil.copyfile(src, ifold / f"design_{{idx:03d}}.cif")
"""
    script_path.write_text(code, encoding="utf-8")
    script_path.chmod(script_path.stat().st_mode | stat.S_IEXEC)
    return script_path


def _run_py(script: Path, argv: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-B", str(script), *argv],
        capture_output=True,
        text=True,
        check=False,
    )


def _build_complex_with_exact_forb_dist(
    path: Path,
    *,
    forb_dist: float,
    closing_bond: float = 1.33,
    include_struct_conn: bool = True,
    binder_center: tuple[float, float, float] | None = None,
) -> Path:
    """Build a complex where chain A residue 18 is forbidden and min heavy dist from B to A:18 is EXACTLY forb_dist."""
    # Place target chain A along x: res 1..17 at x=0..64, res 18 at (0, 20, 0) as forbidden, res 19..20 at x=72..76.
    target = _make_target_atoms("A", n_res=20)
    # Put res 18 (index 17) isolated at (50.0, 20.0, 0.0) with single heavy atom positions around x=50..50.7
    # Better: make res 18 atoms at y >= 20.0 with lowest atom N at (50.0, 20.0, 0.0), CA at (50.0, 21.4, 0.0), C at (50.0, 22.8, 0.0), O at (50.0, 23.6, 0.0)
    for a in target:
        if a["auth_seq_id"] == 18:
            offsets = {"N": (0.0, 0.0, 0.0), "CA": (0.0, 1.4, 0.0), "C": (0.0, 2.8, 0.0), "O": (0.0, 3.6, 0.0)}
            dx, dy, dz = offsets[a["atom_name"]]
            a["x"], a["y"], a["z"] = 50.0 + dx, 20.0 + dy, 0.0 + dz

    # Place binder ring B centered at (50.0, cy_b, 0.0) such that the highest-y atom of B is EXACTLY at y = 20.0 - forb_dist!
    # First create ring around (50.0, 0.0, 0.0), find max-y atom, then shift entire ring in y so max-y == 20.0 - forb_dist and nearest atom x == 50.0!
    if binder_center is None:
        raw_ring = _make_ring_atoms("B", n_res=8, center=(50.0, 0.0, 0.0), radius=5.0, closing_bond=closing_bond)
        # Find atom with maximum y; shift it to (50.0, 20.0 - forb_dist, 0.0) keeping exact distance!
        top_atom = max(raw_ring, key=lambda a: a["y"])
        dx_shift = 50.0 - top_atom["x"]
        dy_shift = (20.0 - forb_dist) - top_atom["y"]
        dz_shift = 0.0 - top_atom["z"]
        for a in raw_ring:
            a["x"] += dx_shift
            a["y"] += dy_shift
            a["z"] += dz_shift
        ring = raw_ring
    else:
        ring = _make_ring_atoms("B", n_res=8, center=binder_center, radius=5.0, closing_bond=closing_bond)

    conns = [("covale1", "covale", "B", "ALA", 8, "C", "B", "ALA", 1, "N")] if include_struct_conn else None
    return _write_mmcif(path, target + ring, struct_conns=conns)


class RepairV2ScienceVerdictsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.validator = _load_validator()

    def test_01_contract_sha_untouched_and_schema_v2_valid(self) -> None:
        self.assertEqual(contracts.contract_digest()["__combined__"], EXPECTED_CONTRACT_SHA)
        schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
        for def_name in ("TargetSpec", "CandidateCohort", "TargetSpecV2", "CandidateCohortV2", "EvaluationCriteria"):
            self.assertIn(def_name, schema["$defs"])
        # Confirm legacy v1 TargetSpec still validates
        _assert_schema_valid(self.validator, {
            "schema": "gx.target_spec/1",
            "target_id": "legacy-target",
            "entities": [{"chain": "A", "role": "target", "molecule": "protein"}],
        })

    def test_02_target_prep_v2_frozen_criteria_and_contradiction_refusals(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            target_cif = _write_mmcif(t / "target.cif", _make_target_atoms("A", n_res=20))

            # 1) Explicit pi_specified hotspots -> site_contact required, evaluation-criteria.json matches target-spec sha256
            out_pi = t / "prep_pi"
            res = _run_py(TARGET_PREP_V2, [
                "--structure", str(target_cif),
                "--target-id", "t_pi",
                "--target-chains", "A",
                "--hotspots", "A:3,A:4,A:5",
                "--forbidden-residues", "A:18",
                "--forbidden-clearance-angstrom", "4.0",
                "--chemistry", "head_to_tail_amide",
                "--length-min", "8",
                "--length-max", "12",
                "--excluded-amino-acids", "C",
                "--target-sequence", "",
                "--numbering-scheme", "author",
                "--hotspot-origin", "pi_specified",
                "--require-site-contact", "auto",
                "--min-hotspot-hits", "1",
                "--min-hotspot-coverage", "0.25",
                "--require-pose-preservation", "false",
                "--max-pose-rmsd-angstrom", "5.0",
                "--goal-version", "2",
                "--branch-revision", "rev-abc",
                "--out", str(out_pi),
            ])
            self.assertEqual(res.returncode, 0, res.stderr)
            ts = json.loads((out_pi / "target-spec.json").read_text())
            ec = json.loads((out_pi / "evaluation-criteria.json").read_text())
            _assert_schema_valid(self.validator, ts)
            _assert_schema_valid(self.validator, ec)
            self.assertEqual(ts["schema"], "gx.target_spec/2")
            self.assertEqual(ts["hotspot_origin"], "pi_specified")
            self.assertEqual(ec["schema"], "gx.evaluation_criteria/1")
            self.assertEqual(
                ec["target_spec_sha256"],
                hashlib.sha256((out_pi / "target-spec.json").read_bytes()).hexdigest(),
            )
            self.assertTrue(ec["dimensions"]["site_contact"]["required"])
            self.assertFalse(ec["dimensions"]["pose_preservation"]["required"])
            self.assertEqual(ec["frozen_at_goal_version"], 2)
            self.assertEqual(ec["frozen_at_branch_revision"], "rev-abc")
            self.assertEqual(ec["applicable_scope"], "complex_site_targeted")

            # 2) Empty hotspots -> auto_surface_heuristic, site_contact NOT required
            out_auto = t / "prep_auto"
            res_auto = _run_py(TARGET_PREP_V2, [
                "--structure", str(target_cif),
                "--target-id", "t_auto",
                "--target-chains", "A",
                "--hotspots", "",
                "--forbidden-residues", "A:18",
                "--forbidden-clearance-angstrom", "4.0",
                "--chemistry", "head_to_tail_amide",
                "--length-min", "8",
                "--length-max", "12",
                "--excluded-amino-acids", "C",
                "--target-sequence", "",
                "--numbering-scheme", "author",
                "--out", str(out_auto),
            ])
            self.assertEqual(res_auto.returncode, 0, res_auto.stderr)
            ts_auto = json.loads((out_auto / "target-spec.json").read_text())
            ec_auto = json.loads((out_auto / "evaluation-criteria.json").read_text())
            _assert_schema_valid(self.validator, ts_auto)
            _assert_schema_valid(self.validator, ec_auto)
            self.assertEqual(ts_auto["hotspot_origin"], "auto_surface_heuristic")
            self.assertFalse(ec_auto["dimensions"]["site_contact"]["required"])
            self.assertEqual(ec_auto["applicable_scope"], "complex_geometry_only")

            # 3) Contradictory combos MUST be refused fail-closed!
            bad_combos = [
                ("", "pi_specified", "auto"),
                ("", "researcher_explicit", "auto"),
                ("A:3,A:4", "auto_surface_heuristic", "auto"),
                ("", "auto_surface_heuristic", "true"),
                ("", "", "true"),
            ]
            for idx, (hots, orig, req_sc) in enumerate(bad_combos):
                r_bad = _run_py(TARGET_PREP_V2, [
                    "--structure", str(target_cif),
                    "--target-id", f"bad_{idx}",
                    "--target-chains", "A",
                    "--hotspots", hots,
                    "--forbidden-residues", "",
                    "--forbidden-clearance-angstrom", "4.0",
                    "--chemistry", "head_to_tail_amide",
                    "--length-min", "8",
                    "--length-max", "12",
                    "--excluded-amino-acids", "C",
                    "--target-sequence", "",
                    "--numbering-scheme", "author",
                    "--hotspot-origin", orig,
                    "--require-site-contact", req_sc,
                    "--out", str(t / f"bad_{idx}"),
                ])
                self.assertNotEqual(r_bad.returncode, 0, f"Expected refusal for combo {(hots, orig, req_sc)}")

    def test_03_monomer_closure_only_6ben_style(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            # 6BEN-style monomer with D-amino acids (DAR, DPR, DGN) and closed ring
            comps = ["GLY", "DAR", "ALA", "DPR", "LEU", "DGN", "VAL", "SER"]
            groups = ["ATOM", "HETATM", "ATOM", "HETATM", "ATOM", "HETATM", "ATOM", "ATOM"]
            mono_atoms = _make_ring_atoms("A", n_res=8, closing_bond=1.33, comp_ids=comps, group_pdbs=groups)
            mono_cif = _write_mmcif(
                t / "6ben_style.cif",
                mono_atoms,
                struct_conns=[("covale1", "covale", "A", "SER", 8, "C", "A", "GLY", 1, "N")],
            )
            # Raw Boltz-2 refolded monomer WITHOUT _struct_conn (tests 4-source topology provenance too!)
            raw_refold = _write_mmcif(
                t / "raw_6ben_refold.cif",
                _make_ring_atoms("A", n_res=8, closing_bond=1.33, comp_ids=["GLY", "ARG", "ALA", "PRO", "LEU", "GLN", "VAL", "SER"]),
            )
            ts = {
                "schema": "gx.target_spec/2",
                "target_id": "6ben-monomer",
                "entities": [{"chain": "A", "role": "binder", "molecule": "peptide", "sequence": "GRALQLVS"}],
                "hotspot_origin": "auto_surface_heuristic",
                "hotspot_residues": [],
                "forbidden_residues": [],
                "design_constraints": {"chemistry": "head_to_tail_amide"},
            }
            ts_path = t / "target_spec.json"
            ts_path.write_text(json.dumps(ts, indent=2), encoding="utf-8")
            _assert_schema_valid(self.validator, ts)

            cache_dir = _make_fake_boltz_cache(t / "cache")
            mock_bin = _make_mock_boltz2_bin(t / "mock_boltz.py", raw_refold, plddt_len=8)
            out_dir = t / "cofold_mono"
            res = _run_py(COFOLD_V2, [
                "--structure", str(mono_cif),
                "--target-spec", str(ts_path),
                "--boltz-cache", str(cache_dir),
                "--boltz-bin", str(mock_bin),
                "--mode", "auto",
                "--binder-chain", "",
                "--seed", "42",
                "--recycling-steps", "3",
                "--sampling-steps", "50",
                "--diffusion-samples", "1",
                "--out", str(out_dir),
            ])
            self.assertEqual(res.returncode, 0, res.stderr)
            cohort = json.loads((out_dir / "candidate-cohort.json").read_text())
            _assert_schema_valid(self.validator, cohort)
            cand = cohort["candidates"][0]
            v = cand["verdicts"]
            self.assertEqual(v["geometry_verdict"], "PASS")
            self.assertEqual(v["site_contact_verdict"], "N/A")
            self.assertEqual(v["pose_preservation_verdict"], "N/A")
            self.assertEqual(v["overall_verdict"], "PROMOTABLE")
            self.assertTrue(v["passed_all"])
            self.assertEqual(v["applicable_scope"], "monomer_geometry")
            self.assertEqual(cohort["denominators"]["passed"], 1)
            self.assertEqual(cohort["denominators"]["promotable"], 1)
            self.assertEqual(cohort["denominators"]["interface_passed"], 0)
            # 4-source topology evidence check
            te = cand["topology_evidence"]
            self.assertFalse(te["raw_model_connectivity"]["present"])
            self.assertEqual(te["raw_model_connectivity"]["declared_connections"], 0)
            self.assertTrue(te["raw_model_connectivity"]["inspected_before_gx_annotation"])
            self.assertTrue(te["gx_added_annotation"]["appended"])
            self.assertFalse(te["gx_added_annotation"]["counts_as_independent_evidence"])
            self.assertTrue(te["coordinate_measured_closure"]["in_range"])

    def test_04_mis_site_rejection_red_light_1_to_green(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            target_cif = _write_mmcif(t / "target.cif", _make_target_atoms("A", n_res=20))
            out_prep = t / "prep"
            r_prep = _run_py(TARGET_PREP_V2, [
                "--structure", str(target_cif),
                "--target-id", "targeted_missite",
                "--target-chains", "A",
                "--hotspots", "A:2,A:3,A:4",
                "--forbidden-residues", "A:18",
                "--forbidden-clearance-angstrom", "4.0",
                "--chemistry", "head_to_tail_amide",
                "--length-min", "8",
                "--length-max", "10",
                "--excluded-amino-acids", "C",
                "--target-sequence", "",
                "--numbering-scheme", "author",
                "--hotspot-origin", "pi_specified",
                "--require-site-contact", "auto",
                "--out", str(out_prep),
            ])
            self.assertEqual(r_prep.returncode, 0, r_prep.stderr)

            # Binder closed ring at decoy site (x=40, y=-15, z=0) -> > 15 A from hotspots (x=4..12) AND > 15 A from forbidden (x=68)!
            target_atoms = _make_target_atoms("A", n_res=20)
            binder_decoy = _make_ring_atoms("B", n_res=8, center=(40.0, -20.0, 0.0), radius=5.0, closing_bond=1.33)
            complex_cif = _write_mmcif(
                t / "decoy_complex.cif",
                target_atoms + binder_decoy,
                struct_conns=[("covale1", "covale", "B", "ALA", 8, "C", "B", "ALA", 1, "N")],
            )
            raw_refold = _write_mmcif(t / "raw_decoy_refold.cif", target_atoms + binder_decoy)

            cache_dir = _make_fake_boltz_cache(t / "cache")
            mock_bin = _make_mock_boltz2_bin(t / "mock_boltz.py", raw_refold, plddt_len=28)
            out_co = t / "cofold_missite"
            res = _run_py(COFOLD_V2, [
                "--structure", str(complex_cif),
                "--target-spec", str(out_prep / "target-spec.json"),
                "--evaluation-criteria", str(out_prep / "evaluation-criteria.json"),
                "--boltz-cache", str(cache_dir),
                "--boltz-bin", str(mock_bin),
                "--mode", "auto",
                "--binder-chain", "",
                "--seed", "42",
                "--recycling-steps", "3",
                "--sampling-steps", "50",
                "--diffusion-samples", "1",
                "--out", str(out_co),
            ])
            self.assertEqual(res.returncode, 0, res.stderr)
            cohort = json.loads((out_co / "candidate-cohort.json").read_text())
            _assert_schema_valid(self.validator, cohort)
            cand = cohort["candidates"][0]
            v = cand["verdicts"]
            self.assertEqual(v["geometry_verdict"], "PASS")
            self.assertEqual(v["site_contact_verdict"], "FAIL")
            self.assertEqual(v["overall_verdict"], "REJECTED")
            self.assertFalse(v["passed_all"])
            self.assertEqual(cand["mapping_denominators"]["site_contact"]["requested_count"], 3)
            self.assertEqual(cand["mapping_denominators"]["site_contact"]["mapped_count"], 3)
            self.assertEqual(cand["mapping_denominators"]["site_contact"]["hit_count"], 0)
            self.assertEqual(cohort["denominators"]["promotable"], 0)
            self.assertEqual(cohort["denominators"]["rejected"], 1)
            self.assertEqual(cohort["denominators"]["interface_passed"], 0)

    def test_05_missing_receptor_and_unmapped_required_hotspot(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            target_cif = _write_mmcif(t / "target.cif", _make_target_atoms("A", n_res=20))
            out_prep = t / "prep"
            _run_py(TARGET_PREP_V2, [
                "--structure", str(target_cif),
                "--target-id", "targeted_missing",
                "--target-chains", "A",
                "--hotspots", "A:2,A:3,A:4",
                "--forbidden-residues", "",
                "--forbidden-clearance-angstrom", "4.0",
                "--chemistry", "head_to_tail_amide",
                "--length-min", "8",
                "--length-max", "10",
                "--excluded-amino-acids", "C",
                "--target-sequence", "",
                "--numbering-scheme", "author",
                "--hotspot-origin", "pi_specified",
                "--require-site-contact", "auto",
                "--out", str(out_prep),
            ])

            # Subcase 5a: Missing receptor (1-chain binder only!) -> MUST NOT downgrade to monomer_geometry!
            binder_only = _write_mmcif(
                t / "binder_only.cif",
                _make_ring_atoms("B", n_res=8, closing_bond=1.33),
                struct_conns=[("covale1", "covale", "B", "ALA", 8, "C", "B", "ALA", 1, "N")],
            )
            raw_refold_b = _write_mmcif(t / "raw_b.cif", _make_ring_atoms("B", n_res=8, closing_bond=1.33))
            cache_dir = _make_fake_boltz_cache(t / "cache")
            mock_bin_a = _make_mock_boltz2_bin(t / "mock_a.py", raw_refold_b, plddt_len=8)
            out_a = t / "cofold_missing_rec"
            res_a = _run_py(COFOLD_V2, [
                "--structure", str(binder_only),
                "--target-spec", str(out_prep / "target-spec.json"),
                "--evaluation-criteria", str(out_prep / "evaluation-criteria.json"),
                "--boltz-cache", str(cache_dir),
                "--boltz-bin", str(mock_bin_a),
                "--mode", "auto",
                "--binder-chain", "",
                "--seed", "42",
                "--recycling-steps", "3",
                "--sampling-steps", "50",
                "--diffusion-samples", "1",
                "--out", str(out_a),
            ])
            self.assertEqual(res_a.returncode, 0, res_a.stderr)
            cohort_a = json.loads((out_a / "candidate-cohort.json").read_text())
            _assert_schema_valid(self.validator, cohort_a)
            va = cohort_a["candidates"][0]["verdicts"]
            self.assertEqual(va["site_contact_verdict"], "UNKNOWN")
            self.assertEqual(va["overall_verdict"], "INSUFFICIENT_EVIDENCE")
            self.assertFalse(va["passed_all"])
            self.assertEqual(va["applicable_scope"], "complex_site_targeted")
            self.assertNotEqual(va["applicable_scope"], "monomer_geometry")
            self.assertEqual(cohort_a["denominators"]["promotable"], 0)
            self.assertEqual(cohort_a["denominators"]["insufficient_evidence"], 1)

            # Subcase 5b: Complex input, but refolded model truncates target chain A to 2 residues so hotspot A:4 is unmapped!
            target_atoms = _make_target_atoms("A", n_res=20)
            binder_near = _make_ring_atoms("B", n_res=8, center=(8.0, 2.0, 0.0), radius=5.0, closing_bond=1.33)
            complex_in = _write_mmcif(t / "complex_in.cif", target_atoms + binder_near)
            trunc_refold = _write_mmcif(t / "trunc_refold.cif", _make_target_atoms("A", n_res=2) + binder_near)
            mock_bin_b = _make_mock_boltz2_bin(t / "mock_b.py", trunc_refold, plddt_len=10)
            out_b = t / "cofold_unmapped_hot"
            res_b = _run_py(COFOLD_V2, [
                "--structure", str(complex_in),
                "--target-spec", str(out_prep / "target-spec.json"),
                "--evaluation-criteria", str(out_prep / "evaluation-criteria.json"),
                "--boltz-cache", str(cache_dir),
                "--boltz-bin", str(mock_bin_b),
                "--mode", "auto",
                "--binder-chain", "",
                "--seed", "42",
                "--recycling-steps", "3",
                "--sampling-steps", "50",
                "--diffusion-samples", "1",
                "--out", str(out_b),
            ])
            self.assertEqual(res_b.returncode, 0, res_b.stderr)
            cohort_b = json.loads((out_b / "candidate-cohort.json").read_text())
            _assert_schema_valid(self.validator, cohort_b)
            cand_b = cohort_b["candidates"][0]
            self.assertEqual(cand_b["verdicts"]["site_contact_verdict"], "UNKNOWN")
            self.assertEqual(cand_b["verdicts"]["overall_verdict"], "INSUFFICIENT_EVIDENCE")
            self.assertFalse(cand_b["verdicts"]["passed_all"])
            self.assertLess(
                cand_b["mapping_denominators"]["site_contact"]["mapped_count"],
                cand_b["mapping_denominators"]["site_contact"]["requested_count"],
            )

    def test_06_site_hit_with_large_pose_rmsd_required_vs_optional(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            target_atoms = _make_target_atoms("A", n_res=20)
            target_cif = _write_mmcif(t / "target.cif", target_atoms)

            # Input complex: binder sits near hotspot A:3 (x=8, y=2.96, z=1.35) centered at (8, 8, 0)
            # Refolded complex: binder STILL hits hotspot A:3/A:4 (within 4 A!), but flipped/translated to (12, -3, 6) -> pose RMSD > 10 A!
            # Let's verify hotspot distance <= 4.0 A and pose RMSD > 5.0 A explicitly.
            binder_in = _make_ring_atoms("B", n_res=8, center=(8.0, 8.0, 0.0), radius=5.0, closing_bond=1.33)
            # Hotspot A:3 CA is at (8.0, 3*sin(1.4)=2.956, 2.5*cos(1.0)=1.351).
            # Place refolded binder centered at (8.0, -3.0, 1.351) so its top (+y radius=5 -> y=+2.0, CB at +3.2) is ~1 A from A:3,
            # while binder center moved by 11 A in y -> complex pose RMSD ~ 11 A > 5.0 A!
            binder_ref = _make_ring_atoms("B", n_res=8, center=(8.0, -3.5, 1.35), radius=5.0, closing_bond=1.33)
            complex_in = _write_mmcif(t / "complex_in.cif", target_atoms + binder_in)
            raw_refold = _write_mmcif(t / "complex_refold.cif", target_atoms + binder_ref)
            cache_dir = _make_fake_boltz_cache(t / "cache")
            # Also deliberately pass LOW confidence metrics to verify confidence metrics are diagnostic-only when confidence_gates=[]!
            mock_bin = _make_mock_boltz2_bin(
                t / "mock_boltz.py",
                raw_refold,
                confidence={"iptm": 0.12, "ptm": 0.25, "complex_plddt": 0.35},
                plddt_len=28,
                plddt_val=0.30,
                pae_val=24.0,
            )

            # Subcase 6a: pose_preservation NOT pre-required -> PROMOTABLE (despite pose=FAIL and low diagnostic ipTM!)
            prep_nopose = t / "prep_nopose"
            _run_py(TARGET_PREP_V2, [
                "--structure", str(target_cif),
                "--target-id", "pose_opt",
                "--target-chains", "A",
                "--hotspots", "A:3",
                "--forbidden-residues", "A:19",
                "--forbidden-clearance-angstrom", "4.0",
                "--chemistry", "head_to_tail_amide",
                "--length-min", "8",
                "--length-max", "10",
                "--excluded-amino-acids", "C",
                "--target-sequence", "",
                "--numbering-scheme", "author",
                "--hotspot-origin", "pi_specified",
                "--require-site-contact", "auto",
                "--require-pose-preservation", "false",
                "--max-pose-rmsd-angstrom", "5.0",
                "--out", str(prep_nopose),
            ])
            out_nopose = t / "co_nopose"
            r1 = _run_py(COFOLD_V2, [
                "--structure", str(complex_in),
                "--target-spec", str(prep_nopose / "target-spec.json"),
                "--evaluation-criteria", str(prep_nopose / "evaluation-criteria.json"),
                "--boltz-cache", str(cache_dir),
                "--boltz-bin", str(mock_bin),
                "--mode", "auto",
                "--binder-chain", "",
                "--seed", "42",
                "--recycling-steps", "3",
                "--sampling-steps", "50",
                "--diffusion-samples", "1",
                "--out", str(out_nopose),
            ])
            self.assertEqual(r1.returncode, 0, r1.stderr)
            c1 = json.loads((out_nopose / "candidate-cohort.json").read_text())
            _assert_schema_valid(self.validator, c1)
            v1 = c1["candidates"][0]["verdicts"]
            self.assertEqual(v1["geometry_verdict"], "PASS")
            self.assertEqual(v1["site_contact_verdict"], "PASS")
            self.assertEqual(v1["pose_preservation_verdict"], "FAIL")
            self.assertGreater(c1["candidates"][0]["raw_measurements"]["complex_binder_pose_rmsd_angstrom"], 5.0)
            self.assertEqual(v1["overall_verdict"], "PROMOTABLE")
            self.assertTrue(v1["passed_all"])
            self.assertEqual(c1["denominators"]["interface_passed"], 1)

            # Subcase 6b: pose_preservation IS pre-required -> REJECTED!
            prep_pose = t / "prep_pose"
            _run_py(TARGET_PREP_V2, [
                "--structure", str(target_cif),
                "--target-id", "pose_req",
                "--target-chains", "A",
                "--hotspots", "A:3",
                "--forbidden-residues", "A:19",
                "--forbidden-clearance-angstrom", "4.0",
                "--chemistry", "head_to_tail_amide",
                "--length-min", "8",
                "--length-max", "10",
                "--excluded-amino-acids", "C",
                "--target-sequence", "",
                "--numbering-scheme", "author",
                "--hotspot-origin", "pi_specified",
                "--require-site-contact", "auto",
                "--require-pose-preservation", "true",
                "--max-pose-rmsd-angstrom", "5.0",
                "--out", str(prep_pose),
            ])
            out_pose = t / "co_pose"
            r2 = _run_py(COFOLD_V2, [
                "--structure", str(complex_in),
                "--target-spec", str(prep_pose / "target-spec.json"),
                "--evaluation-criteria", str(prep_pose / "evaluation-criteria.json"),
                "--boltz-cache", str(cache_dir),
                "--boltz-bin", str(mock_bin),
                "--mode", "auto",
                "--binder-chain", "",
                "--seed", "42",
                "--recycling-steps", "3",
                "--sampling-steps", "50",
                "--diffusion-samples", "1",
                "--out", str(out_pose),
            ])
            self.assertEqual(r2.returncode, 0, r2.stderr)
            c2 = json.loads((out_pose / "candidate-cohort.json").read_text())
            _assert_schema_valid(self.validator, c2)
            v2 = c2["candidates"][0]["verdicts"]
            self.assertEqual(v2["geometry_verdict"], "PASS")
            self.assertEqual(v2["site_contact_verdict"], "PASS")
            self.assertEqual(v2["pose_preservation_verdict"], "FAIL")
            self.assertEqual(v2["overall_verdict"], "REJECTED")
            self.assertFalse(v2["passed_all"])
            self.assertEqual(c2["denominators"]["interface_passed"], 0)

    def test_07_auto_surface_heuristic_never_hard_gate_and_refuses_promotion(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            target_atoms = _make_target_atoms("A", n_res=20)
            target_cif = _write_mmcif(t / "target.cif", target_atoms)
            prep_auto = t / "prep_auto"
            r_prep = _run_py(TARGET_PREP_V2, [
                "--structure", str(target_cif),
                "--target-id", "auto_heur",
                "--target-chains", "A",
                "--hotspots", "",
                "--forbidden-residues", "A:19",
                "--forbidden-clearance-angstrom", "4.0",
                "--chemistry", "head_to_tail_amide",
                "--length-min", "8",
                "--length-max", "10",
                "--excluded-amino-acids", "C",
                "--target-sequence", "",
                "--numbering-scheme", "author",
                "--out", str(prep_auto),
            ])
            self.assertEqual(r_prep.returncode, 0, r_prep.stderr)

            # Binder far away from auto hotspots (0 hits) and far from forbidden
            binder_far = _make_ring_atoms("B", n_res=8, center=(40.0, -40.0, 0.0), radius=5.0, closing_bond=1.33)
            complex_cif = _write_mmcif(t / "complex.cif", target_atoms + binder_far)
            raw_refold = _write_mmcif(t / "raw_refold.cif", target_atoms + binder_far)
            cache_dir = _make_fake_boltz_cache(t / "cache")
            mock_bin = _make_mock_boltz2_bin(t / "mock_boltz.py", raw_refold, plddt_len=28)

            out_auto = t / "co_auto"
            res = _run_py(COFOLD_V2, [
                "--structure", str(complex_cif),
                "--target-spec", str(prep_auto / "target-spec.json"),
                "--evaluation-criteria", str(prep_auto / "evaluation-criteria.json"),
                "--boltz-cache", str(cache_dir),
                "--boltz-bin", str(mock_bin),
                "--mode", "auto",
                "--binder-chain", "",
                "--seed", "42",
                "--recycling-steps", "3",
                "--sampling-steps", "50",
                "--diffusion-samples", "1",
                "--out", str(out_auto),
            ])
            self.assertEqual(res.returncode, 0, res.stderr)
            cohort = json.loads((out_auto / "candidate-cohort.json").read_text())
            _assert_schema_valid(self.validator, cohort)
            cand = cohort["candidates"][0]
            self.assertEqual(cand["verdicts"]["site_contact_verdict"], "N/A")
            self.assertEqual(cand["verdicts"]["overall_verdict"], "PROMOTABLE")
            self.assertTrue(cand["verdicts"]["passed_all"])
            # Exploratory contact metrics still reported!
            self.assertEqual(cand["raw_measurements"]["hotspot_coverage_fraction"], 0.0)
            self.assertGreater(cand["mapping_denominators"]["site_contact"]["requested_count"], 0)
            # interface_passed is 0 because site_contact_verdict == "N/A", not "PASS"
            self.assertEqual(cohort["denominators"]["interface_passed"], 0)

            # Refused fail-closed when attempting require_site_contact=true on auto_surface_heuristic!
            r_refuse = _run_py(COFOLD_V2, [
                "--structure", str(complex_cif),
                "--target-spec", str(prep_auto / "target-spec.json"),
                "--boltz-cache", str(cache_dir),
                "--boltz-bin", str(mock_bin),
                "--mode", "auto",
                "--binder-chain", "",
                "--seed", "42",
                "--recycling-steps", "3",
                "--sampling-steps", "50",
                "--diffusion-samples", "1",
                "--require-site-contact", "true",
                "--out", str(t / "co_auto_bad"),
            ])
            self.assertNotEqual(r_refuse.returncode, 0)
            self.assertIn("auto_surface_heuristic", r_refuse.stderr)

            # Legacy gx.target_spec/1 with non-empty hotspots (no hotspot_origin, no evaluation_criteria) -> site_contact_verdict == N/A!
            v1_spec = {
                "schema": "gx.target_spec/1",
                "target_id": "legacy_v1_hots",
                "entities": [{"chain": "A", "role": "target", "molecule": "protein"}],
                "hotspot_residues": [{"chain": "A", "number": 3, "scheme": "author"}],
                "forbidden_residues": [],
                "design_constraints": {"chemistry": "head_to_tail_amide"},
            }
            v1_path = t / "v1_spec.json"
            v1_path.write_text(json.dumps(v1_spec), encoding="utf-8")
            out_v1 = t / "co_v1"
            r_v1 = _run_py(COFOLD_V2, [
                "--structure", str(complex_cif),
                "--target-spec", str(v1_path),
                "--boltz-cache", str(cache_dir),
                "--boltz-bin", str(mock_bin),
                "--mode", "auto",
                "--binder-chain", "",
                "--seed", "42",
                "--recycling-steps", "3",
                "--sampling-steps", "50",
                "--diffusion-samples", "1",
                "--out", str(out_v1),
            ])
            self.assertEqual(r_v1.returncode, 0, r_v1.stderr)
            c_v1 = json.loads((out_v1 / "candidate-cohort.json").read_text())
            self.assertEqual(c_v1["candidates"][0]["verdicts"]["site_contact_verdict"], "N/A")
            self.assertEqual(c_v1["candidates"][0]["verdicts"]["overall_verdict"], "PROMOTABLE")

    def test_08_raw_float_precision_boundaries_stage1_and_cofold(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            ctrl_dir = _make_synthetic_controls(t / "controls")
            cache_dir = _make_fake_boltz_cache(t / "cache")

            spec = {
                "schema": "gx.target_spec/2",
                "target_id": "boundary_test",
                "entities": [{"chain": "A", "role": "target", "molecule": "protein"}],
                "hotspot_origin": "auto_surface_heuristic",
                "hotspot_residues": [],
                "forbidden_residues": [{"chain": "A", "number": 18, "scheme": "author"}],
                "forbidden_clearance_angstrom": 4.0,
                "design_constraints": {"chemistry": "head_to_tail_amide", "length_range": {"min": 8, "max": 10}},
            }
            spec_path = t / "spec.json"
            spec_path.write_text(json.dumps(spec), encoding="utf-8")
            _assert_schema_valid(self.validator, spec)

            cases = [
                ("forb_3_99996_fail", 3.99996, 1.33, "FAIL", "REJECTED", False),
                ("forb_4_0_pass", 4.0, 1.33, "PASS", "PROMOTABLE", True),
                ("bond_1_38004_fail", 6.0, 1.38004, "FAIL", "REJECTED", False),
                ("bond_1_38_pass", 6.0, 1.38, "PASS", "PROMOTABLE", True),
                ("bond_1_28_pass", 6.0, 1.28, "PASS", "PROMOTABLE", True),
            ]
            for name, f_dist, b_len, exp_geom, exp_ov, exp_pass in cases:
                cif_in = _build_complex_with_exact_forb_dist(
                    t / f"{name}_in.cif", forb_dist=f_dist, closing_bond=b_len, include_struct_conn=True
                )
                cif_raw = _build_complex_with_exact_forb_dist(
                    t / f"{name}_raw.cif", forb_dist=f_dist, closing_bond=b_len, include_struct_conn=False
                )

                # Test stage1_filter@2
                s1_out = t / f"s1_{name}"
                r_s1 = _run_py(STAGE1_V2, [
                    "--structure", str(cif_in),
                    "--target-spec", str(spec_path),
                    "--controls", str(ctrl_dir),
                    "--binder-chain", "B",
                    "--bond-min-angstrom", "1.28",
                    "--bond-max-angstrom", "1.38",
                    "--require-struct-conn", "true",
                    "--min-clash-angstrom", "2.0",
                    "--forbidden-clearance-angstrom=-1.0",
                    "--out", str(s1_out),
                ])
                self.assertEqual(r_s1.returncode, 0, f"{name} stage1 failed: {r_s1.stderr}")
                c_s1 = json.loads((s1_out / "candidate-cohort.json").read_text())
                _assert_schema_valid(self.validator, c_s1)
                cand_s1 = c_s1["candidates"][0]
                self.assertEqual(cand_s1["verdicts"]["geometry_verdict"], exp_geom, f"stage1 {name}")
                self.assertEqual(cand_s1["verdicts"]["overall_verdict"], exp_ov, f"stage1 {name}")
                self.assertEqual(cand_s1["verdicts"]["passed_all"], exp_pass, f"stage1 {name}")
                self.assertEqual((s1_out / "passing-candidate.cif").exists(), exp_pass, f"stage1 {name}")
                if name == "forb_3_99996_fail":
                    self.assertLess(cand_s1["raw_measurements"]["min_forbidden_clearance_angstrom"], 4.0)
                if name == "bond_1_38004_fail":
                    self.assertGreater(cand_s1["raw_measurements"]["closure_bond_length_angstrom"], 1.38)

                # Test boltz2_cofold_eval@2
                co_out = t / f"co_{name}"
                mock_bin = _make_mock_boltz2_bin(t / f"mock_{name}.py", cif_raw, plddt_len=28)
                r_co = _run_py(COFOLD_V2, [
                    "--structure", str(cif_in),
                    "--target-spec", str(spec_path),
                    "--boltz-cache", str(cache_dir),
                    "--boltz-bin", str(mock_bin),
                    "--mode", "auto",
                    "--binder-chain", "B",
                    "--seed", "42",
                    "--recycling-steps", "3",
                    "--sampling-steps", "50",
                    "--diffusion-samples", "1",
                    "--out", str(co_out),
                ])
                self.assertEqual(r_co.returncode, 0, f"{name} cofold failed: {r_co.stderr}")
                c_co = json.loads((co_out / "candidate-cohort.json").read_text())
                _assert_schema_valid(self.validator, c_co)
                cand_co = c_co["candidates"][0]
                self.assertEqual(cand_co["verdicts"]["geometry_verdict"], exp_geom, f"cofold {name}")
                self.assertEqual(cand_co["verdicts"]["overall_verdict"], exp_ov, f"cofold {name}")
                self.assertEqual(cand_co["verdicts"]["passed_all"], exp_pass, f"cofold {name}")
                if name == "forb_3_99996_fail":
                    self.assertLess(cand_co["raw_measurements"]["min_forbidden_clearance_angstrom"], 4.0)
                if name == "bond_1_38004_fail":
                    self.assertGreater(cand_co["raw_measurements"]["closure_bond_length_angstrom"], 1.38)

    def test_09_four_source_topology_provenance_boltzgen_and_cofold(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            target_atoms = _make_target_atoms("A", n_res=20)
            target_cif = _write_mmcif(t / "target.cif", target_atoms)
            # Design 0: raw model WITHOUT _struct_conn, closed 1.33 A -> GX appends annotation (counts_as_independent_evidence=False)
            d0_raw = _build_complex_with_exact_forb_dist(t / "d0_raw.cif", forb_dist=8.0, closing_bond=1.33, include_struct_conn=False)
            # Design 1: raw model WITH _struct_conn, closed 1.33 A -> raw_model_connectivity.present=True, gx_appended=False
            d1_raw = _write_mmcif(
                t / "d1_raw.cif",
                target_atoms + _make_ring_atoms("B", n_res=8, center=(20.0, -20.0, 0.0), closing_bond=1.33, comp_ids=["GLY", "ALA", "LEU", "VAL", "SER", "THR", "PHE", "PRO"]),
                struct_conns=[("raw_cov1", "covale", "B", "PRO", 8, "C", "B", "GLY", 1, "N")],
            )

            spec = {
                "schema": "gx.target_spec/2",
                "target_id": "topo_test",
                "entities": [{"chain": "A", "role": "target", "molecule": "protein"}],
                "hotspot_origin": "auto_surface_heuristic",
                "hotspot_residues": [],
                "forbidden_residues": [{"chain": "A", "number": 18, "scheme": "author"}],
                "forbidden_clearance_angstrom": 4.0,
                "design_constraints": {"chemistry": "head_to_tail_amide", "length_range": {"min": 8, "max": 12}},
                "screening": {"decision": "permitted", "owner": "test"},
            }
            spec_path = t / "spec.json"
            spec_path.write_text(json.dumps(spec), encoding="utf-8")

            # Dummy BoltzGen assets + mock CLI
            moldir = t / "mols"
            moldir.mkdir()
            ckpts = []
            for name in ("d.ckpt", "i.ckpt", "f.ckpt", "a.ckpt"):
                p = t / name
                p.write_bytes(b"stub")
                ckpts.append(p)
            mock_bg = _make_mock_boltzgen_bin(t / "mock_bg.py", [d0_raw, d1_raw])

            out_bg = t / "bg_out"
            res = _run_py(BOLTZGEN_V2, [
                "--structure", str(target_cif),
                "--target-spec", str(spec_path),
                "--moldir", str(moldir),
                "--design-ckpt", str(ckpts[0]),
                "--ifold-ckpt", str(ckpts[1]),
                "--folding-ckpt", str(ckpts[2]),
                "--affinity-ckpt", str(ckpts[3]),
                "--boltzgen-bin", str(mock_bg),
                "--num-designs", "2",
                "--length-min", "0",
                "--length-max", "0",
                "--seed", "42",
                "--inverse-fold-avoid", "CYS",
                "--step-scale", "2.0",
                "--noise-scale", "0.88",
                "--forbidden-clearance-angstrom=-1.0",
                "--out", str(out_bg),
            ])
            self.assertEqual(res.returncode, 0, res.stderr)
            cohort = json.loads((out_bg / "candidate-cohort.json").read_text())
            _assert_schema_valid(self.validator, cohort)
            by_id = {c["candidate_id"]: c for c in cohort["candidates"]}

            # boltzgen-000 had NO raw _struct_conn -> GX appended, counts_as_independent_evidence=False
            te0 = by_id["boltzgen-000"]["topology_evidence"]
            self.assertTrue(te0["input_closure_requirement"]["cyclic_requested"])
            self.assertFalse(te0["raw_model_connectivity"]["present"])
            self.assertEqual(te0["raw_model_connectivity"]["declared_connections"], 0)
            self.assertTrue(te0["raw_model_connectivity"]["inspected_before_gx_annotation"])
            self.assertTrue(te0["gx_added_annotation"]["appended"])
            self.assertFalse(te0["gx_added_annotation"]["counts_as_independent_evidence"])
            self.assertTrue(te0["coordinate_measured_closure"]["in_range"])

            # boltzgen-001 ALREADY had raw _struct_conn -> raw present=True, gx_appended=False
            te1 = by_id["boltzgen-001"]["topology_evidence"]
            self.assertTrue(te1["raw_model_connectivity"]["present"])
            self.assertEqual(te1["raw_model_connectivity"]["declared_connections"], 1)
            self.assertEqual(te1["raw_model_connectivity"]["connection_ids"], ["raw_cov1"])
            self.assertFalse(te1["gx_added_annotation"]["appended"])
            self.assertFalse(te1["gx_added_annotation"]["counts_as_independent_evidence"])

    def test_10_bare_parameter_conflict_refusals(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            ctrl_dir = _make_synthetic_controls(t / "controls")
            cache_dir = _make_fake_boltz_cache(t / "cache")
            target_atoms = _make_target_atoms("A", n_res=20)
            target_cif = _write_mmcif(t / "target.cif", target_atoms)
            prep_out = t / "prep"
            r_prep = _run_py(TARGET_PREP_V2, [
                "--structure", str(target_cif),
                "--target-id", "conflict_test",
                "--target-chains", "A",
                "--hotspots", "A:3,A:4",
                "--forbidden-residues", "A:18",
                "--forbidden-clearance-angstrom", "4.5",
                "--chemistry", "head_to_tail_amide",
                "--length-min", "8",
                "--length-max", "12",
                "--excluded-amino-acids", "C",
                "--target-sequence", "",
                "--numbering-scheme", "author",
                "--hotspot-origin", "pi_specified",
                "--require-site-contact", "auto",
                "--require-pose-preservation", "false",
                "--max-pose-rmsd-angstrom", "5.0",
                "--out", str(prep_out),
            ])
            self.assertEqual(r_prep.returncode, 0, r_prep.stderr)

            complex_cif = _build_complex_with_exact_forb_dist(t / "complex.cif", forb_dist=6.0, closing_bond=1.33)
            moldir = t / "mols"
            moldir.mkdir()
            ckpts = []
            for name in ("d.ckpt", "i.ckpt", "f.ckpt", "a.ckpt"):
                p = t / name
                p.write_bytes(b"stub")
                ckpts.append(p)
            mock_bg = _make_mock_boltzgen_bin(t / "mock_bg.py", [complex_cif])
            mock_b2 = _make_mock_boltz2_bin(t / "mock_b2.py", complex_cif, plddt_len=28)

            # 1) boltzgen@2 refuses conflicting length_min / forbidden_clearance_angstrom
            for bad_args in (
                ["--length-min", "6", "--length-max", "0", "--forbidden-clearance-angstrom=-1.0"],
                ["--length-min", "0", "--length-max", "16", "--forbidden-clearance-angstrom=-1.0"],
                ["--length-min", "0", "--length-max", "0", "--forbidden-clearance-angstrom=3.0"],
            ):
                r = _run_py(BOLTZGEN_V2, [
                    "--structure", str(target_cif),
                    "--target-spec", str(prep_out / "target-spec.json"),
                    "--moldir", str(moldir),
                    "--design-ckpt", str(ckpts[0]),
                    "--ifold-ckpt", str(ckpts[1]),
                    "--folding-ckpt", str(ckpts[2]),
                    "--affinity-ckpt", str(ckpts[3]),
                    "--boltzgen-bin", str(mock_bg),
                    "--num-designs", "1",
                    *bad_args,
                    "--seed", "42",
                    "--inverse-fold-avoid", "CYS",
                    "--step-scale", "2.0",
                    "--noise-scale", "0.88",
                    "--out", str(t / "bg_conflict"),
                ])
                self.assertNotEqual(r.returncode, 0, f"Expected boltzgen refusal for {bad_args}")
                self.assertIn("conflicts with frozen", r.stderr)

            # 2) stage1_filter@2 refuses conflicting forbidden_clearance_angstrom
            r_s1_bad = _run_py(STAGE1_V2, [
                "--structure", str(complex_cif),
                "--target-spec", str(prep_out / "target-spec.json"),
                "--controls", str(ctrl_dir),
                "--binder-chain", "B",
                "--bond-min-angstrom", "1.28",
                "--bond-max-angstrom", "1.38",
                "--require-struct-conn", "true",
                "--min-clash-angstrom", "2.0",
                "--forbidden-clearance-angstrom=3.0",
                "--out", str(t / "s1_conflict"),
            ])
            self.assertNotEqual(r_s1_bad.returncode, 0)
            self.assertIn("conflicts with frozen", r_s1_bad.stderr)

            # 3) boltz2_cofold_eval@2 refuses conflicting forbidden_clearance / require_site_contact / require_pose_preservation / max_pose_rmsd
            for bad_args in (
                ["--forbidden-clearance-angstrom=3.0"],
                ["--require-site-contact", "false"],
                ["--require-pose-preservation", "true"],
                ["--max-pose-rmsd-angstrom=2.0"],
            ):
                r_co_bad = _run_py(COFOLD_V2, [
                    "--structure", str(complex_cif),
                    "--target-spec", str(prep_out / "target-spec.json"),
                    "--evaluation-criteria", str(prep_out / "evaluation-criteria.json"),
                    "--boltz-cache", str(cache_dir),
                    "--boltz-bin", str(mock_b2),
                    "--mode", "auto",
                    "--binder-chain", "B",
                    "--seed", "42",
                    "--recycling-steps", "3",
                    "--sampling-steps", "50",
                    "--diffusion-samples", "1",
                    *bad_args,
                    "--out", str(t / "co_conflict"),
                ])
                self.assertNotEqual(r_co_bad.returncode, 0, f"Expected cofold refusal for {bad_args}")
                self.assertIn("conflicts with frozen", r_co_bad.stderr)

            # 4) boltz2_cofold_eval@2 refuses tampered evaluation-criteria.json target_spec_sha256 mismatch
            tampered_ec = json.loads((prep_out / "evaluation-criteria.json").read_text())
            tampered_ec["target_spec_sha256"] = "0" * 64
            tampered_path = t / "tampered_ec.json"
            tampered_path.write_text(json.dumps(tampered_ec), encoding="utf-8")
            r_tamper = _run_py(COFOLD_V2, [
                "--structure", str(complex_cif),
                "--target-spec", str(prep_out / "target-spec.json"),
                "--evaluation-criteria", str(tampered_path),
                "--boltz-cache", str(cache_dir),
                "--boltz-bin", str(mock_b2),
                "--mode", "auto",
                "--binder-chain", "B",
                "--seed", "42",
                "--recycling-steps", "3",
                "--sampling-steps", "50",
                "--diffusion-samples", "1",
                "--out", str(t / "co_tamper"),
            ])
            self.assertNotEqual(r_tamper.returncode, 0)
            self.assertIn("target_spec_sha256", r_tamper.stderr)

    def test_11_default_discovery_version_ranking_and_legacy_v1_coexistence(self) -> None:
        snap = catalog_index._snapshot()
        self.assertEqual(snap.unavailable, ())

        # Higher versions sort first within the same family!
        method_refs = [m["capability_version"] for m in snap.methods]
        for family in (
            "macrocycle-target-prep",
            "macrocycle-boltzgen-generate",
            "macrocycle-stage1-filter",
            "macrocycle-boltz2-cofold-eval",
        ):
            self.assertIn(f"{family}@2", method_refs)
            self.assertIn(f"{family}@1", method_refs)
            self.assertLess(method_refs.index(f"{family}@2"), method_refs.index(f"{family}@1"))

        skill_refs = [s["reference"] for s in snap.skills]
        self.assertIn("macrocycle-design-playbook@1.1.0", skill_refs)
        self.assertIn("macrocycle-design-playbook@1.0.0", skill_refs)
        self.assertLess(
            skill_refs.index("macrocycle-design-playbook@1.1.0"),
            skill_refs.index("macrocycle-design-playbook@1.0.0"),
        )

        # Default Goal discovery binds 1.1.0 / @2 (plus macrocycle-closure@1.0.0)
        frozen = capability_views.freeze_scope({
            "discovery_policy": capability_views.DISCOVERY_POLICY,
            "harness_policy": harness_policy.VERSION,
        })
        by_method = {opt["method"]: opt["provider"] for opt in frozen["capability_options"]}
        self.assertEqual(by_method["macrocycle-target-prep@2"], "org.gx.macrocycle-target-prep@1.1.0")
        self.assertEqual(by_method["macrocycle-boltzgen-generate@2"], "org.gx.macrocycle-boltzgen@1.1.0")
        self.assertEqual(by_method["macrocycle-stage1-filter@2"], "org.gx.macrocycle-stage1-filter@1.1.0")
        self.assertEqual(by_method["macrocycle-boltz2-cofold-eval@2"], "org.gx.macrocycle-cofold-eval@1.1.0")
        self.assertEqual(by_method["macrocycle-closure-check@1"], "org.gx.macrocycle-closure@1.0.0")
        self.assertNotIn("macrocycle-target-prep@1", by_method)

        # Explicit legacy 1.0.0 / @1 still resolves identically!
        reg = loader.bootstrap(selected=[
            ("org.gx.macrocycle-target-prep", "1.0.0"),
            ("org.gx.macrocycle-boltzgen", "1.0.0"),
            ("org.gx.macrocycle-stage1-filter", "1.0.0"),
            ("org.gx.macrocycle-cofold-eval", "1.0.0"),
            ("org.gx.knowledge.macrocycle-design-playbook", "1.0.0"),
            ("org.gx.macrocycle-target-prep", "1.1.0"),
            ("org.gx.macrocycle-boltzgen", "1.1.0"),
            ("org.gx.macrocycle-stage1-filter", "1.1.0"),
            ("org.gx.macrocycle-cofold-eval", "1.1.0"),
            ("org.gx.knowledge.macrocycle-design-playbook", "1.1.0"),
        ])
        self.assertEqual(dict(reg.failures), {})

        # Verify cofold-eval@2 plugin.py supports both 2-input and 3-input bind()
        cofold_v2_pkg = reg.get("org.gx.macrocycle-cofold-eval", "1.1.0")
        gm = cofold_v2_pkg.contributions.goal_methods["macrocycle-boltz2-cofold-eval@2"]
        defaults = json.loads(cofold_v2_pkg.read_file("methods/macrocycle-boltz2-cofold-eval.json"))["manifest"]["parameter_defaults"]
        bound2, _ = gm.bind(None, "macrocycle-boltz2-cofold-eval@2", ["art_s", "art_ts"], defaults)
        self.assertEqual(bound2, {"structure": "art_s", "target_spec": "art_ts", "evaluation_criteria": "art_ts"})
        bound3, _ = gm.bind(None, "macrocycle-boltz2-cofold-eval@2", ["art_s", "art_ts", "art_ec"], defaults)
        self.assertEqual(bound3, {"structure": "art_s", "target_spec": "art_ts", "evaluation_criteria": "art_ec"})

    def test_12_metric_specs_post_refold_clash_and_confidence_gates(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            ctrl_dir = _make_synthetic_controls(t / "controls")
            cache_dir = _make_fake_boltz_cache(t / "cache")
            target_atoms = _make_target_atoms("A", n_res=20)
            target_cif = _write_mmcif(t / "target.cif", target_atoms)

            # 1) target_prep@2 metric_specs
            prep_out = t / "prep"
            r_prep = _run_py(TARGET_PREP_V2, [
                "--structure", str(target_cif),
                "--target-id", "metrics_target",
                "--target-chains", "A",
                "--hotspots", "A:3",
                "--forbidden-residues", "A:18",
                "--forbidden-clearance-angstrom", "4.0",
                "--chemistry", "head_to_tail_amide",
                "--length-min", "8",
                "--length-max", "10",
                "--excluded-amino-acids", "C",
                "--target-sequence", "",
                "--numbering-scheme", "author",
                "--hotspot-origin", "pi_specified",
                "--require-site-contact", "auto",
                "--out", str(prep_out),
            ])
            self.assertEqual(r_prep.returncode, 0, r_prep.stderr)
            prep_manifest = json.loads(
                (PLUGINS / "org.gx.macrocycle-target-prep/1.1.0/methods/macrocycle-target-prep.json").read_text()
            )["manifest"]
            cw_doc = json.loads((prep_out / "residue-crosswalk.json").read_text())
            cw_specs = next(o["metric_specs"] for o in prep_manifest["outputs"] if o["name"] == "residue-crosswalk.json")
            for m_name, m_spec in cw_specs.items():
                calc = v621_metrics.calculate(m_spec, cw_doc)
                self.assertIsNotNone(calc["value"], m_name)

            # 2) Post-refold intra-ring clash -> geometry_verdict=FAIL, overall_verdict=REJECTED
            binder_clean = _make_ring_atoms("B", n_res=8, center=(8.0, 8.0, 0.0), radius=5.0, closing_bond=1.33, add_clash=False)
            binder_clash = _make_ring_atoms("B", n_res=8, center=(8.0, 8.0, 0.0), radius=5.0, closing_bond=1.33, add_clash=True)
            complex_clean = _write_mmcif(
                t / "clean.cif",
                target_atoms + binder_clean,
                struct_conns=[("covale1", "covale", "B", "ALA", 8, "C", "B", "ALA", 1, "N")],
            )
            complex_clash = _write_mmcif(t / "clash.cif", target_atoms + binder_clash)
            mock_clash = _make_mock_boltz2_bin(t / "mock_clash.py", complex_clash, plddt_len=28)
            co_clash = t / "co_clash"
            r_cl = _run_py(COFOLD_V2, [
                "--structure", str(complex_clean),
                "--target-spec", str(prep_out / "target-spec.json"),
                "--evaluation-criteria", str(prep_out / "evaluation-criteria.json"),
                "--boltz-cache", str(cache_dir),
                "--boltz-bin", str(mock_clash),
                "--mode", "auto",
                "--binder-chain", "B",
                "--seed", "42",
                "--recycling-steps", "3",
                "--sampling-steps", "50",
                "--diffusion-samples", "1",
                "--out", str(co_clash),
            ])
            self.assertEqual(r_cl.returncode, 0, r_cl.stderr)
            c_cl = json.loads((co_clash / "candidate-cohort.json").read_text())
            _assert_schema_valid(self.validator, c_cl)
            self.assertEqual(c_cl["candidates"][0]["verdicts"]["geometry_verdict"], "FAIL")
            self.assertEqual(c_cl["candidates"][0]["verdicts"]["overall_verdict"], "REJECTED")
            self.assertFalse(c_cl["candidates"][0]["verdicts"]["passed_all"])

            # 3) Verify EVERY metric_spec in cofold-eval@2 and stage1-filter@2 manifests extracts cleanly!
            s1_out = t / "s1_ok"
            r_s1 = _run_py(STAGE1_V2, [
                "--structure", str(complex_clean),
                "--target-spec", str(prep_out / "target-spec.json"),
                "--controls", str(ctrl_dir),
                "--binder-chain", "B",
                "--bond-min-angstrom", "1.28",
                "--bond-max-angstrom", "1.38",
                "--require-struct-conn", "true",
                "--min-clash-angstrom", "2.0",
                "--forbidden-clearance-angstrom=-1.0",
                "--out", str(s1_out),
            ])
            self.assertEqual(r_s1.returncode, 0, r_s1.stderr)
            s1_manifest = json.loads(
                (PLUGINS / "org.gx.macrocycle-stage1-filter/1.1.0/methods/macrocycle-stage1-filter.json").read_text()
            )["manifest"]
            s1_cohort = json.loads((s1_out / "candidate-cohort.json").read_text())
            for m_name, m_spec in s1_manifest["outputs"][0]["metric_specs"].items():
                calc = v621_metrics.calculate(m_spec, s1_cohort)
                self.assertIsNotNone(calc["value"], f"stage1 metric {m_name}")

            co_manifest = json.loads(
                (PLUGINS / "org.gx.macrocycle-cofold-eval/1.1.0/methods/macrocycle-boltz2-cofold-eval.json").read_text()
            )["manifest"]
            for m_name, m_spec in co_manifest["outputs"][0]["metric_specs"].items():
                calc = v621_metrics.calculate(m_spec, c_cl)
                self.assertIsNotNone(calc["value"], f"cofold metric {m_name}")

            # 4) Explicit pre-observation confidence_gate rejects when violated and passes when satisfied
            ec_gated = json.loads((prep_out / "evaluation-criteria.json").read_text())
            ec_gated["confidence_gates"] = [{
                "metric": "iptm",
                "operator": "ge",
                "threshold": 0.7,
                "scope": "complex",
                "origin": "pi_specified",
                "required": True,
            }]
            _assert_schema_valid(self.validator, ec_gated)
            ec_gated_path = t / "ec_gated.json"
            ec_gated_path.write_text(json.dumps(ec_gated), encoding="utf-8")

            # Clean refold hitting hotspot A:3 with low ipTM=0.40 -> confidence_gate FAIL -> REJECTED!
            binder_hit = _make_ring_atoms("B", n_res=8, center=(8.0, -3.5, 1.35), radius=5.0, closing_bond=1.33)
            refold_hit = _write_mmcif(t / "refold_hit.cif", target_atoms + binder_hit)
            mock_low_iptm = _make_mock_boltz2_bin(
                t / "mock_low_iptm.py", refold_hit, confidence={"iptm": 0.40, "ptm": 0.80, "complex_plddt": 0.85}, plddt_len=28
            )
            co_low = t / "co_low_iptm"
            r_low = _run_py(COFOLD_V2, [
                "--structure", str(complex_clean),
                "--target-spec", str(prep_out / "target-spec.json"),
                "--evaluation-criteria", str(ec_gated_path),
                "--boltz-cache", str(cache_dir),
                "--boltz-bin", str(mock_low_iptm),
                "--mode", "auto",
                "--binder-chain", "B",
                "--seed", "42",
                "--recycling-steps", "3",
                "--sampling-steps", "50",
                "--diffusion-samples", "1",
                "--out", str(co_low),
            ])
            self.assertEqual(r_low.returncode, 0, r_low.stderr)
            c_low = json.loads((co_low / "candidate-cohort.json").read_text())
            _assert_schema_valid(self.validator, c_low)
            self.assertEqual(c_low["candidates"][0]["verdicts"]["geometry_verdict"], "PASS")
            self.assertEqual(c_low["candidates"][0]["verdicts"]["site_contact_verdict"], "PASS")
            self.assertEqual(c_low["candidates"][0]["verdicts"]["confidence_gate_verdict"], "FAIL")
            self.assertEqual(c_low["candidates"][0]["verdicts"]["overall_verdict"], "REJECTED")
            self.assertFalse(c_low["candidates"][0]["verdicts"]["passed_all"])

            # Same refold with high ipTM=0.80 -> confidence_gate PASS -> PROMOTABLE!
            mock_hi_iptm = _make_mock_boltz2_bin(
                t / "mock_hi_iptm.py", refold_hit, confidence={"iptm": 0.80, "ptm": 0.85, "complex_plddt": 0.90}, plddt_len=28
            )
            co_hi = t / "co_hi_iptm"
            r_hi = _run_py(COFOLD_V2, [
                "--structure", str(complex_clean),
                "--target-spec", str(prep_out / "target-spec.json"),
                "--evaluation-criteria", str(ec_gated_path),
                "--boltz-cache", str(cache_dir),
                "--boltz-bin", str(mock_hi_iptm),
                "--mode", "auto",
                "--binder-chain", "B",
                "--seed", "42",
                "--recycling-steps", "3",
                "--sampling-steps", "50",
                "--diffusion-samples", "1",
                "--out", str(co_hi),
            ])
            self.assertEqual(r_hi.returncode, 0, r_hi.stderr)
            c_hi = json.loads((co_hi / "candidate-cohort.json").read_text())
            _assert_schema_valid(self.validator, c_hi)
            self.assertEqual(c_hi["candidates"][0]["verdicts"]["confidence_gate_verdict"], "PASS")
            self.assertEqual(c_hi["candidates"][0]["verdicts"]["overall_verdict"], "PROMOTABLE")
            self.assertTrue(c_hi["candidates"][0]["verdicts"]["passed_all"])


if __name__ == "__main__":
    unittest.main()
