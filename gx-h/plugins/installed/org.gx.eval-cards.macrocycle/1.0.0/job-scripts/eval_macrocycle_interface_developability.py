#!/usr/bin/env python3
"""Executable Eval Card #4: PyRosetta cyclic-aware interface physics & SPPS/bRo5 developability evaluator.

Runs inside ``gx-rosetta-mcp`` (PyRosetta 2025.33 on CPU).
Critical scientific safeguard: applies ``PeptideCyclizeMover`` (head-to-tail amide) or
``DeclareBond`` (disulfide) to the cyclic peptide binder BEFORE ``InterfaceAnalyzerMover`` and
``ref2015`` scoring so linear terminal charges (-NH3+ / -COO-) NEVER corrupt ddG / BUNs!
Computes:
- Interface physics: ddG (dG_separated), dSASA_int, dG_separated / dSASA * 100, hbonds_int,
  delta_unsatHbonds (BUNs), packstat, ShapeComplementarity (Sc), binder & complex SAP score.
- Macrocycle SPPS & bRo5 developability: cyclic MW (Da, -H2O), estimated TPSA, HBD/HBA,
  net charge at pH 7.4, GRAVY hydrophobicity, aromatic fraction, Gly/Pro turn count,
  beta-branched termini cyclization warning, C-terminal epimerization warning, unpaired Cys,
  Met oxidation, and NG/NS/DG deamidation motifs.
"""
from __future__ import annotations

import argparse
import collections
import gzip
import hashlib
import json
import math
import os
import re
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

os.environ.setdefault("NUMPY_MADVISE_HUGEPAGE", "0")

CAPABILITY = "eval-macrocycle-interface-developability@1"
EVAL_CARD_ID = "eval-macrocycle-interface-developability@1"

# Residue physicochemical tables (free amino acid MW minus H2O = residue mass in cyclic ring!)
RES_MW = {
    "A": 71.0788, "R": 156.1875, "N": 114.1038, "D": 115.0886, "C": 103.1388,
    "E": 129.1155, "Q": 128.1307, "G": 57.0519, "H": 137.1411, "I": 113.1594,
    "L": 113.1594, "K": 128.1741, "M": 131.1926, "F": 147.1766, "P": 97.1167,
    "S": 87.0782, "T": 101.1051, "W": 186.2132, "Y": 163.1760, "V": 99.1326,
}
# Approximate backbone amide + sidechain TPSA (A^2) per cyclic residue
RES_TPSA = {
    "A": 29.1, "R": 91.0, "N": 72.2, "D": 66.4, "C": 29.1,
    "E": 66.4, "Q": 72.2, "G": 29.1, "H": 57.8, "I": 29.1,
    "L": 29.1, "K": 55.1, "M": 29.1, "F": 29.1, "P": 20.3,
    "S": 49.3, "T": 49.3, "W": 44.9, "Y": 49.3, "V": 29.1,
}
RES_HBD = {
    "A": 1, "R": 5, "N": 3, "D": 1, "C": 1, "E": 1, "Q": 3, "G": 1, "H": 2, "I": 1,
    "L": 1, "K": 3, "M": 1, "F": 1, "P": 0, "S": 2, "T": 2, "W": 2, "Y": 2, "V": 1,
}
RES_HBA = {
    "A": 1, "R": 3, "N": 2, "D": 3, "C": 1, "E": 3, "Q": 2, "G": 1, "H": 2, "I": 1,
    "L": 1, "K": 2, "M": 1, "F": 1, "P": 1, "S": 2, "T": 2, "W": 1, "Y": 2, "V": 1,
}
KD_HYDRO = {
    "A": 1.8, "R": -4.5, "N": -3.5, "D": -3.5, "C": 2.5, "E": -3.5, "Q": -3.5, "G": -0.4,
    "H": -3.2, "I": 4.5, "L": 3.8, "K": -3.9, "M": 1.9, "F": 2.8, "P": -1.6, "S": -0.8,
    "T": -0.7, "W": -0.9, "Y": -1.3, "V": 4.2,
}
CHARGE_74 = {"K": 1.0, "R": 1.0, "H": 0.1, "D": -1.0, "E": -1.0}
L_AA3 = {
    "ALA": "A", "ARG": "R", "ASN": "N", "ASP": "D", "CYS": "C",
    "GLN": "Q", "GLU": "E", "GLY": "G", "HIS": "H", "ILE": "I",
    "LEU": "L", "LYS": "K", "MET": "M", "PHE": "F", "PRO": "P",
    "SER": "S", "THR": "T", "TRP": "W", "TYR": "Y", "VAL": "V",
}
AA1_TO_3 = {v: k for k, v in L_AA3.items()}
WATER_RES = frozenset({"HOH", "DOD", "WAT", "H2O"})
PRIMARY_ALTLOCS = frozenset({"", ".", "?", "A", "1"})


class Refused(Exception):
    pass


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def open_text(path: Path):
    if path.suffix.lower() == ".gz":
        return gzip.open(path, "rt", encoding="utf-8", errors="replace")
    return path.open("rt", encoding="utf-8", errors="replace")


def _cl(v: str | None, d: str = "") -> str:
    return d if v is None or v in (".", "?") else v


def _to_int(v: str | None) -> int | None:
    if v is None or v in ("", ".", "?"):
        return None
    try:
        return int(v)
    except ValueError:
        return None


def is_hydrogen(el: str, atom_name: str) -> bool:
    e = el.strip().upper()
    if e in ("H", "D"):
        return True
    if e:
        return False
    return atom_name.strip().upper().lstrip("0123456789").startswith("H")


def tokenize_mmcif(text: str) -> list[str]:
    tokens: list[str] = []
    lines = text.splitlines()
    n, i = len(lines), 0
    while i < n:
        line = lines[i]
        if line.startswith(";"):
            buf = [line[1:]]
            i += 1
            while i < n and not lines[i].startswith(";"):
                buf.append(lines[i])
                i += 1
            tokens.append("\n".join(buf))
            i += 1
            continue
        length, pos = len(line), 0
        while pos < length:
            while pos < length and line[pos] in " \t\r":
                pos += 1
            if pos >= length or line[pos] == "#":
                break
            ch = line[pos]
            if ch in ("'", '"'):
                quote = ch
                pos += 1
                start = pos
                while pos < length:
                    if line[pos] == quote and (pos + 1 == length or line[pos + 1] in " \t\r"):
                        break
                    pos += 1
                tokens.append(line[start:pos])
                pos += 1
            else:
                start = pos
                while pos < length and line[pos] not in " \t\r":
                    pos += 1
                tokens.append(line[start:pos])
        i += 1
    return tokens


def structure_to_clean_pdb(path: Path, pdb_out: Path) -> dict[str, str]:
    """Parse mmCIF or PDB -> clean single-model PDB for PyRosetta, returning {chain_id: sequence}."""
    with open_text(path) as fh:
        text = fh.read()
    is_cif = path.name.lower().endswith((".cif", ".mmcif", ".cif.gz", ".mmcif.gz")) or "_atom_site." in text
    raw_atoms: list[dict[str, Any]] = []
    if is_cif:
        tokens = tokenize_mmcif(text)
        n, i = len(tokens), 0
        rows: list[dict[str, str]] = []
        while i < n:
            if tokens[i] == "loop_":
                i += 1
                tags = []
                while i < n and tokens[i].startswith("_"):
                    tags.append(tokens[i])
                    i += 1
                if tags and tags[0].startswith("_atom_site."):
                    cols = [t.split(".", 1)[1] for t in tags]
                    ncols = len(cols)
                    while i < n:
                        nxt = tokens[i]
                        if nxt == "loop_" or nxt.startswith("_") or nxt.startswith("data_") or nxt in ("stop_", "global_"):
                            break
                        if i + ncols > n:
                            break
                        rows.append({cols[k]: tokens[i + k] for k in range(ncols)})
                        i += ncols
                continue
            i += 1
        models = sorted({_to_int(r.get("pdbx_PDB_model_num")) or 1 for r in rows}) if rows else [1]
        m_keep = 1 if 1 in models else models[0]
        for idx, row in enumerate(rows):
            if (_to_int(row.get("pdbx_PDB_model_num")) or 1) != m_keep:
                continue
            if _cl(row.get("label_alt_id"), "") not in PRIMARY_ALTLOCS:
                continue
            grp = (row.get("group_PDB") or "ATOM").strip().upper()
            comp = (_cl(row.get("auth_comp_id")) or _cl(row.get("label_comp_id")) or "UNK").upper()
            if grp != "ATOM" or comp not in L_AA3:
                continue
            ch = (_cl(row.get("auth_asym_id")) or _cl(row.get("label_asym_id")) or "A")[0]
            aseq = _to_int(row.get("auth_seq_id")) or _to_int(row.get("label_seq_id"))
            if aseq is None:
                continue
            ins = _cl(row.get("pdbx_PDB_ins_code"), "")
            aname = _cl(row.get("label_atom_id")) or _cl(row.get("auth_atom_id")) or ""
            el = (_cl(row.get("type_symbol")) or aname[:1] or "C").upper()
            if is_hydrogen(el, aname) or aname == "OXT":
                continue
            try:
                x, y, z = float(row["Cartn_x"]), float(row["Cartn_y"]), float(row["Cartn_z"])
            except (KeyError, ValueError):
                continue
            raw_atoms.append({"order": idx, "chain": ch, "aseq": aseq, "ins": ins, "comp": comp, "aname": aname, "el": el, "xyz": (x, y, z)})
    else:
        for idx, line in enumerate(text.splitlines()):
            rec = line[:6].strip()
            if rec == "ENDMDL":
                break
            if rec != "ATOM" or len(line) < 54:
                continue
            if line[16:17].strip() not in PRIMARY_ALTLOCS:
                continue
            comp = line[17:20].strip().upper()
            if comp not in L_AA3:
                continue
            ch = line[21:22].strip() or "A"
            try:
                aseq = int(line[22:26])
                x, y, z = float(line[30:38]), float(line[38:46]), float(line[46:54])
            except ValueError:
                continue
            ins = line[26:27].strip()
            aname = line[12:16].strip()
            el = (line[76:78].strip() if len(line) >= 78 else "").upper() or aname[:1].upper()
            if is_hydrogen(el, aname) or aname == "OXT":
                continue
            raw_atoms.append({"order": idx, "chain": ch, "aseq": aseq, "ins": ins, "comp": comp, "aname": aname, "el": el, "xyz": (x, y, z)})

    by_res: dict[tuple[str, int, str], dict[str, Any]] = {}
    for a in raw_atoms:
        k = (a["chain"], a["aseq"], a["ins"])
        b = by_res.get(k)
        if b is None:
            b = {"order": a["order"], "chain": a["chain"], "comp": a["comp"], "atoms": {}}
            by_res[k] = b
        if a["aname"] not in b["atoms"]:
            b["atoms"][a["aname"]] = (a["xyz"], a["el"])

    chains: dict[str, list[dict[str, Any]]] = collections.defaultdict(list)
    for b in sorted(by_res.values(), key=lambda x: (x["chain"], x["order"])):
        if "CA" in b["atoms"]:
            chains[b["chain"]].append(b)
    if not chains:
        raise Refused(f"No canonical L-AA polymer chains found in {path.name}")

    lines: list[str] = []
    seqs: dict[str, str] = {}
    serial = 1
    for ch, rlist in chains.items():
        seqs[ch] = "".join(L_AA3[r["comp"]] for r in rlist)
        for ridx, r in enumerate(rlist, start=1):
            for aname, ((x, y, z), el) in r["atoms"].items():
                af = f"{aname:<4s}" if len(aname) == 4 else f" {aname:<3s}"
                lines.append(
                    f"ATOM  {serial:5d} {af} {r['comp']:>3s} {ch:1s}{ridx:4d}    "
                    f"{x:8.3f}{y:8.3f}{z:8.3f}  1.00  0.00          {el:>2s}\n"
                )
                serial += 1
        lines.append("TER\n")
    lines.append("END\n")
    pdb_out.write_text("".join(lines), encoding="utf-8")
    return seqs


def compute_spps_and_bro5(seq: str, chemistry: str) -> dict[str, Any]:
    n = len(seq)
    mw = sum(RES_MW.get(aa, 110.0) for aa in seq) + (18.015 if chemistry == "linear" else 0.0)
    if chemistry == "disulfide":
        mw -= 2.016
    tpsa = sum(RES_TPSA.get(aa, 29.1) for aa in seq)
    hbd = sum(RES_HBD.get(aa, 1) for aa in seq)
    hba = sum(RES_HBA.get(aa, 1) for aa in seq)
    net_charge = round(sum(CHARGE_74.get(aa, 0.0) for aa in seq), 2)
    gravy = round(sum(KD_HYDRO.get(aa, 0.0) for aa in seq) / max(n, 1), 3)
    arom_frac = round(sum(1 for aa in seq if aa in ("F", "W", "Y")) / max(n, 1), 3)
    gp_count = sum(1 for aa in seq if aa in ("G", "P"))
    cys_count = seq.count("C")
    unpaired_cys = (cys_count % 2) if chemistry == "disulfide" else cys_count
    met_count = seq.count("M")
    cyc_seq = seq + (seq[0] if chemistry == "head_to_tail_amide" else "")
    deamidation = sum(cyc_seq.count(m) for m in ("NG", "NS", "DG"))

    warnings: list[str] = []
    if chemistry == "head_to_tail_amide":
        if seq[0] in ("V", "I", "T") or seq[-1] in ("V", "I", "T"):
            warnings.append(f"Beta-branched residue at closure junction ({seq[-1]}-{seq[0]})")
        if seq[-1] not in ("G", "P"):
            warnings.append(f"C-terminal {seq[-1]} epimerization risk in solution cyclization (choose Gly/Pro disconnection)")
        if gp_count == 0 and n <= 10:
            warnings.append("Zero Gly/Pro turn inducers in short <=10 aa ring")
    if unpaired_cys > 0:
        warnings.append(f"{unpaired_cys} unpaired Cys residue(s) (oxidative dimerization risk)")
    if met_count > 0:
        warnings.append(f"{met_count} Met residue(s) (oxidation liability)")
    if deamidation > 0:
        warnings.append(f"{deamidation} deamidation/isomerization motif(s) (NG/NS/DG)")
    if abs(net_charge) < 0.5 and gravy > 0.5:
        warnings.append("Neutral & hydrophobic (GRAVY > 0.5): low aqueous solubility / aggregation risk")

    bro5_oral_friendly = bool(mw <= 1000.0 and hbd <= 12 and tpsa <= 350.0)
    return {
        "sequence": seq,
        "length": n,
        "chemistry": chemistry,
        "molecular_weight_da": round(mw, 2),
        "estimated_tpsa_a2": round(tpsa, 1),
        "estimated_hbd": hbd,
        "estimated_hba": hba,
        "net_charge_ph7_4": net_charge,
        "gravy_hydrophobicity": gravy,
        "aromatic_fraction": arom_frac,
        "gly_pro_turn_count": gp_count,
        "unpaired_cys_count": unpaired_cys,
        "met_oxidation_count": met_count,
        "deamidation_motif_count": deamidation,
        "bro5_macrocycle_envelope_ok": bro5_oral_friendly,
        "spps_warnings": warnings,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--structure", required=True, type=Path)
    ap.add_argument("--target-spec", required=True, type=Path)
    ap.add_argument("--binder-chain", default="")
    ap.add_argument("--max-ddg-reu", required=True, type=float)
    ap.add_argument("--min-dsasa-a2", required=True, type=float)
    ap.add_argument("--min-sc", required=True, type=float)
    ap.add_argument("--max-sap", required=True, type=float)
    ap.add_argument("--max-buns", required=True, type=int)
    ap.add_argument("--out", required=True, type=Path)
    args = ap.parse_args()

    t0 = time.monotonic()
    spec = json.loads(args.target_spec.read_text(encoding="utf-8"))
    if spec.get("schema") not in ("gx.target_spec/1", "gx.target_spec/2"):
        raise Refused(f"Unsupported target_spec schema {spec.get('schema')!r}")
    if (spec.get("screening") or {}).get("decision") != "permitted":
        raise Refused("Target screening decision is not 'permitted'")
    chemistry = str((spec.get("design_constraints") or {}).get("chemistry") or "head_to_tail_amide")

    with tempfile.TemporaryDirectory() as tmp:
        pdb_clean = Path(tmp) / "clean.pdb"
        chain_seqs = structure_to_clean_pdb(args.structure, pdb_clean)

        spec_target_chains = [
            str(e["chain"])[0] for e in (spec.get("entities") or [])
            if isinstance(e, dict) and e.get("role") in ("target", "receptor") and str(e.get("chain") or "")[:1] in chain_seqs
        ]
        if len(chain_seqs) == 1:
            binder_chain = next(iter(chain_seqs))
            target_chains: list[str] = []
        else:
            target_chains = spec_target_chains or [max(chain_seqs, key=lambda c: len(chain_seqs[c]))]
            non_t = [c for c in chain_seqs if c not in target_chains]
            if args.binder_chain.strip() and args.binder_chain.strip()[0] in chain_seqs:
                binder_chain = args.binder_chain.strip()[0]
                target_chains = [c for c in target_chains if c != binder_chain]
            elif non_t:
                binder_chain = min(non_t, key=lambda c: len(chain_seqs[c]))
            else:
                raise Refused(f"Cannot identify binder chain among {sorted(chain_seqs)}")

        binder_seq = chain_seqs[binder_chain]
        dev_metrics = compute_spps_and_bro5(binder_seq, chemistry)

        import pyrosetta
        pyrosetta.init("-mute all -ignore_unrecognized_res true -detect_disulf false")
        from pyrosetta.rosetta.protocols.cyclic_peptide import PeptideCyclizeMover
        from pyrosetta.rosetta.protocols.analysis import InterfaceAnalyzerMover
        from pyrosetta.rosetta.core.pack.guidance_scoreterms.sap import calculate_sap
        from pyrosetta.rosetta.core.select.residue_selector import ChainSelector, TrueResidueSelector
        from pyrosetta.rosetta.protocols.simple_filters import ShapeComplementarityFilter
        from pyrosetta.rosetta.protocols.simple_moves import DeclareBond

        pose = pyrosetta.pose_from_pdb(str(pdb_clean))
        sfxn = pyrosetta.get_fa_scorefxn()

        # Apply cyclic topology BEFORE scoring so fake linear terminal charges never corrupt ddG/BUNs!
        cyclized_in_rosetta = False
        b_sel = ChainSelector(binder_chain)
        b_vec = b_sel.apply(pose)
        b_indices = [i for i in range(1, pose.total_residue() + 1) if b_vec[i]]
        if chemistry == "head_to_tail_amide" and len(b_indices) >= 3:
            pcm = PeptideCyclizeMover()
            pcm.set_selector(b_sel)
            pcm.apply(pose)
            cyclized_in_rosetta = True
        elif chemistry == "disulfide":
            cys_pose_idx = [i for i in b_indices if pose.residue(i).name1() == "C"]
            if len(cys_pose_idx) >= 2:
                db = DeclareBond()
                db.set(cys_pose_idx[0], "SG", cys_pose_idx[-1], "SG", False)
                db.apply(pose)
                cyclized_in_rosetta = True

        # Binder & complex SAP
        all_sel = TrueResidueSelector()
        binder_sap = float(calculate_sap(pose, b_sel, b_sel, b_sel))
        complex_sap = float(calculate_sap(pose, all_sel, all_sel, all_sel))

        interface_metrics: dict[str, Any] = {
            "mode": "complex" if target_chains else "monomer",
            "cyclized_in_pyrosetta": cyclized_in_rosetta,
            "binder_sap": round(binder_sap, 3),
            "complex_sap": round(complex_sap, 3),
        }

        checks: list[dict[str, Any]] = []
        failures: list[str] = []

        if target_chains:
            t_str = "".join(target_chains)
            iface_str = f"{t_str}_{binder_chain}"
            iam = InterfaceAnalyzerMover(iface_str)
            iam.set_scorefunction(sfxn)
            iam.set_pack_separated(True)
            iam.set_compute_interface_sc(True)
            iam.set_compute_packstat(True)
            iam.apply(pose)

            ddg = float(iam.get_separated_interface_energy())
            dsasa = float(iam.get_interface_delta_sasa())
            dg_per_dsasa = float(iam.get_separated_interface_energy_ratio()) * 100.0 if dsasa > 1e-6 else None
            hbonds = int(iam.get_interface_delta_hbond_unsat())
            # Note: get_interface_delta_hbond_unsat is BUNs; interface hbonds from get_all_data()
            idata = iam.get_all_data()
            iface_hbonds = int(idata.interface_hbonds)
            buns = int(idata.delta_unsat_hbonds)
            packstat = float(iam.get_interface_packstat())

            sc_filter = ShapeComplementarityFilter()
            sc_filter.use_rosetta_radii(True)
            sc_filter.selector1(ChainSelector(target_chains[0]))
            sc_filter.selector2(ChainSelector(binder_chain))
            sc_val = float(sc_filter.score(pose))

            interface_metrics.update({
                "interface_chains": iface_str,
                "ddg_reu": round(ddg, 3),
                "dsasa_a2": round(dsasa, 2),
                "dg_per_dsasa_x100": round(dg_per_dsasa, 3) if dg_per_dsasa is not None else None,
                "interface_hbonds": iface_hbonds,
                "buried_unsat_hbonds": buns,
                "packstat": round(packstat, 4),
                "shape_complementarity_sc": round(sc_val, 4),
            })

            for name, meas, thr, ok in (
                ("ddg_reu", round(ddg, 3), f"<= {args.max_ddg_reu}", ddg <= args.max_ddg_reu),
                ("dsasa_a2", round(dsasa, 2), f">= {args.min_dsasa_a2}", dsasa >= args.min_dsasa_a2),
                ("shape_complementarity_sc", round(sc_val, 4), f">= {args.min_sc}", sc_val >= args.min_sc),
                ("binder_sap", round(binder_sap, 3), f"<= {args.max_sap}", binder_sap <= args.max_sap),
                ("buried_unsat_hbonds", buns, f"<= {args.max_buns}", buns <= args.max_buns),
            ):
                checks.append({"metric": name, "measured": meas, "threshold": thr, "passed": ok})
                if not ok:
                    failures.append(f"{name}: {meas} fails {thr}")
            if failures:
                disposition = "FAIL"
            elif dev_metrics["spps_warnings"]:
                disposition = "PASS_WITH_SYNTHESIS_WARNINGS"
            else:
                disposition = "PASS"
        else:
            checks.append({"metric": "binder_sap", "measured": round(binder_sap, 3), "threshold": f"<= {args.max_sap}", "passed": binder_sap <= args.max_sap})
            disposition = "MONOMER_DEVELOPABILITY_ONLY"

    report = {
        "schema": "gx.eval_card_developability/1",
        "eval_card": EVAL_CARD_ID,
        "capability": CAPABILITY,
        "structure_sha256": sha256_file(args.structure),
        "target_spec_sha256": sha256_file(args.target_spec),
        "binder_chain": binder_chain,
        "target_chains": target_chains,
        "interface_physics": interface_metrics,
        "developability_spps_bro5": dev_metrics,
        "checks": checks,
        "failures": failures,
        "disposition": disposition,
        "passed": 1 if disposition in ("PASS", "PASS_WITH_SYNTHESIS_WARNINGS", "MONOMER_DEVELOPABILITY_ONLY") else 0,
        "elapsed_seconds": round(time.monotonic() - t0, 2),
        "limitations": (
            "PyRosetta cyclic-aware interface scoring (PeptideCyclizeMover/DeclareBond applied before ref2015 "
            "InterfaceAnalyzerMover) + sequence-based SPPS/bRo5 heuristics. Does not replace wet-lab SPR/ITC "
            "affinity, PAMPA/Caco-2 permeability, or solid-phase synthesis validation."
        ),
    }
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "developability-report.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({
        "eval_card": EVAL_CARD_ID,
        "disposition": disposition,
        "interface_physics": interface_metrics,
        "spps_warning_count": len(dev_metrics["spps_warnings"]),
    }, indent=2))
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Refused as err:
        print(f"REFUSED: {err}", file=sys.stderr)
        raise SystemExit(2)
