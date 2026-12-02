#!/usr/bin/env python3
"""Executable Eval Card #5: Standard globular protein binder (60-180 aa) evaluator (eval-protein-binder-standard@1).

Explicitly isolated from macrocycle Eval Cards (BindCraft default_filters.json / Bennett et al. 2023):
refuses short cyclic peptides (< 40 aa) so globular binder thresholds (i_ptm >= 0.80, i_pae <= 10.85 A,
pLDDT >= 80, dSASA >= 1000 A^2, ddG <= -25 REU) never contaminate macrocycle pipelines.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path
from typing import Any

CAPABILITY = "eval-protein-binder-standard@1"
EVAL_CARD_ID = "eval-protein-binder-standard@1"


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--report-json", required=True, type=Path)
    ap.add_argument("--min-length", required=True, type=int)
    ap.add_argument("--min-plddt", required=True, type=float)
    ap.add_argument("--min-iptm", required=True, type=float)
    ap.add_argument("--max-ipae-angstrom", required=True, type=float)
    ap.add_argument("--out", required=True, type=Path)
    args = ap.parse_args()

    doc = json.loads(args.report_json.read_text(encoding="utf-8"))
    schema = str(doc.get("schema") or "")

    # Extract standard metrics from ColabDesign v2, ColabFold v2, BindCraft, or CandidateCohort
    plddt = iptm = ipae_a = binder_len = None
    receptor_muts = None
    if schema.startswith("gx.colabdesign_protein_design/"):
        best = doc.get("best") or {}
        plddt = best.get("plddt")
        iptm = best.get("i_ptm")
        ipae_a = best.get("i_pae_angstrom")
        seqs = doc.get("designed_sequences") or []
        binder_len = len(seqs[0]) if seqs else (doc.get("settings") or {}).get("binder_len")
        receptor_muts = doc.get("receptor_mutation_count")
    elif schema.startswith("gx.candidate_cohort/"):
        cands = doc.get("candidates") or []
        if cands:
            c = cands[0]
            if c.get("chemistry") not in (None, "linear"):
                print(
                    f"REFUSED: {EVAL_CARD_ID} is for linear globular protein binders only; "
                    f"got cyclic chemistry={c.get('chemistry')!r} (use macrocycle Eval Cards instead).",
                    file=sys.stderr,
                )
                return 2
            raw = c.get("raw_measurements") or {}
            plddt = raw.get("binder_mean_plddt")
            iptm = raw.get("iptm")
            ipae_a = raw.get("mean_ipae_angstrom")
            binder_len = c.get("length")
    else:
        best = doc.get("best") or doc
        plddt = best.get("plddt")
        iptm = best.get("iptm") if best.get("iptm") is not None else best.get("i_ptm")
        ipae_a = best.get("i_pae_angstrom") if best.get("i_pae_angstrom") is not None else best.get("max_pae")
        binder_len = best.get("binder_len") or best.get("length")

    if binder_len is not None and int(binder_len) < args.min_length:
        print(
            f"REFUSED: binder length {binder_len} aa < {args.min_length} aa minimum for {EVAL_CARD_ID}; "
            f"short peptides/macrocycles must use eval-macrocycle-* cards instead.",
            file=sys.stderr,
        )
        return 2

    checks: list[dict[str, Any]] = []
    failures: list[str] = []

    def check(name, meas, thr, ok):
        checks.append({"metric": name, "measured": meas, "threshold": thr, "passed": ok})
        if not ok:
            failures.append(f"{name}: {meas} fails {thr}")

    if plddt is not None:
        check("plddt", plddt, f">= {args.min_plddt}", float(plddt) >= args.min_plddt)
    if iptm is not None:
        check("iptm", iptm, f">= {args.min_iptm}", float(iptm) >= args.min_iptm)
    if ipae_a is not None:
        check("ipae_angstrom", ipae_a, f"<= {args.max_ipae_angstrom}", float(ipae_a) <= args.max_ipae_angstrom)
    if receptor_muts is not None:
        check("receptor_mutation_count", receptor_muts, "== 0", int(receptor_muts) == 0)

    disposition = "INSUFFICIENT_EVIDENCE" if not checks else ("PASS" if not failures else "REJECTED")
    report = {
        "schema": "gx.eval_card_verdict/1",
        "eval_card": EVAL_CARD_ID,
        "capability": CAPABILITY,
        "source_report_sha256": sha256_file(args.report_json),
        "source_schema": schema,
        "binder_length": binder_len,
        "disposition": disposition,
        "passed": 1 if disposition == "PASS" else 0,
        "checks": checks,
        "failures": failures,
    }
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "eval-verdict.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"eval_card": EVAL_CARD_ID, "disposition": disposition, "checks": len(checks)}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
