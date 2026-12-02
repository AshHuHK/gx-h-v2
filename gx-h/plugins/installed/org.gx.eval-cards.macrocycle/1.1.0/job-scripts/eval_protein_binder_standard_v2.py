#!/usr/bin/env python3
"""Executable Eval Card #5 (@2): Standard globular protein binder (60-180 aa) quality gate.

Fixes EC5@1 (F9) defects:
1. NEVER substitutes `max_pae` for `iPAE` (only reads genuine interface PAE fields).
2. NEVER returns `PASS` on `receptor_mutation_count == 0` alone when core interface / confidence
   metrics (`plddt`, `iptm`, `ipae_angstrom`) are absent; returns `INSUFFICIENT_EVIDENCE` (`passed=0`)
   with explicit `missing_core_interface_metrics`.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path
from typing import Any

CAPABILITY = "eval-protein-binder-standard@2"
EVAL_CARD_ID = "eval-protein-binder-standard@2"


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--report-json", required=True, type=Path)
    ap.add_argument("--min-length", default=40, type=int)
    ap.add_argument("--min-plddt", default=80.0, type=float)
    ap.add_argument("--min-iptm", default=0.80, type=float)
    ap.add_argument("--max-ipae-angstrom", default=10.85, type=float)
    ap.add_argument("--out", required=True, type=Path)
    args = ap.parse_args()

    doc = json.loads(args.report_json.read_text(encoding="utf-8"))
    schema = str(doc.get("schema") or "")

    plddt = iptm = ipae_a = binder_len = None
    receptor_muts = None
    max_pae_ignored = False

    if schema.startswith("gx.colabdesign_protein_design/"):
        best = doc.get("best") or {}
        plddt = best.get("plddt")
        iptm = best.get("i_ptm") if best.get("i_ptm") is not None else best.get("iptm")
        ipae_a = best.get("i_pae_angstrom") if best.get("i_pae_angstrom") is not None else best.get("ipae_angstrom")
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
                    f"got cyclic chemistry={c.get('chemistry')!r}.",
                    file=sys.stderr,
                )
                return 2
            raw = c.get("raw_measurements") or {}
            plddt = raw.get("binder_mean_plddt")
            iptm = raw.get("iptm")
            ipae_a = raw.get("mean_ipae_angstrom") if raw.get("mean_ipae_angstrom") is not None else raw.get("ipae_angstrom")
            binder_len = c.get("length")
            receptor_muts = raw.get("receptor_mutation_count")
    else:
        best = doc.get("best") or doc
        plddt = best.get("plddt")
        iptm = best.get("iptm") if best.get("iptm") is not None else best.get("i_ptm")
        # STRICT FIX: NEVER fall back to `max_pae` as a substitute for `iPAE`!
        ipae_a = (
            best.get("i_pae_angstrom")
            if best.get("i_pae_angstrom") is not None
            else (best.get("mean_ipae_angstrom") if best.get("mean_ipae_angstrom") is not None else best.get("ipae_angstrom"))
        )
        if ipae_a is None and best.get("max_pae") is not None:
            max_pae_ignored = True
        binder_len = best.get("binder_len") or best.get("length")
        receptor_muts = best.get("receptor_mutation_count") if best.get("receptor_mutation_count") is not None else doc.get("receptor_mutation_count")

    if binder_len is not None and int(binder_len) < args.min_length:
        print(
            f"REFUSED: binder length {binder_len} aa < {args.min_length} aa minimum for {EVAL_CARD_ID}.",
            file=sys.stderr,
        )
        return 2

    checks: list[dict[str, Any]] = []
    failures: list[str] = []
    missing_core: list[str] = []

    def check(name: str, meas: Any, thr: str, ok: bool) -> None:
        checks.append({"metric": name, "measured": meas, "threshold": thr, "passed": ok})
        if not ok:
            failures.append(f"{name}: {meas} fails {thr}")

    if plddt is not None:
        check("plddt", plddt, f">= {args.min_plddt}", float(plddt) >= args.min_plddt)
    else:
        missing_core.append("plddt")

    if iptm is not None:
        check("iptm", iptm, f">= {args.min_iptm}", float(iptm) >= args.min_iptm)
    else:
        missing_core.append("iptm")

    if ipae_a is not None:
        check("ipae_angstrom", ipae_a, f"<= {args.max_ipae_angstrom}", float(ipae_a) <= args.max_ipae_angstrom)
    else:
        missing_core.append("ipae_angstrom")

    if receptor_muts is not None:
        check("receptor_mutation_count", int(receptor_muts), "== 0", int(receptor_muts) == 0)

    # STRICT FIX: Core interface/confidence metrics MUST be present to award PASS!
    # `receptor_mutation_count == 0` alone can NEVER produce PASS!
    has_core_interface = (iptm is not None or ipae_a is not None) and (plddt is not None)
    if failures:
        disposition = "REJECTED"
    elif not has_core_interface or missing_core:
        disposition = "INSUFFICIENT_EVIDENCE"
    else:
        disposition = "PASS"

    report = {
        "schema": "gx.eval_card_verdict/2",
        "eval_card": EVAL_CARD_ID,
        "capability": CAPABILITY,
        "source_report_sha256": sha256_file(args.report_json),
        "source_schema": schema,
        "binder_length": binder_len,
        "disposition": disposition,
        "passed": 1 if disposition == "PASS" else 0,
        "checks": checks,
        "failures": failures,
        "missing_core_interface_metrics": missing_core,
        "max_pae_ignored_not_ipae": max_pae_ignored,
    }
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "eval-verdict.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({
        "eval_card": EVAL_CARD_ID,
        "disposition": disposition,
        "passed": report["passed"],
        "missing_core_interface_metrics": missing_core,
        "max_pae_ignored_not_ipae": max_pae_ignored,
    }, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
