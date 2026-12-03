#!/usr/bin/env python3
"""Executable Eval Card #5 (@3): Multi-member globular protein binder quality gate.

Phase 1C-2 upgrades over @2:
1. Evaluates EVERY member in an input `gx.candidate_cohort/*` (abolishes `candidates[0]` truncation)
   and emits per-member verdicts alongside exact cohort-level denominators.
2. Preserves strict anti-proxy rules: NEVER substitutes `max_pae` for `iPAE` and NEVER returns PASS
   on `receptor_mutation_count == 0` alone when core interface metrics are missing.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path
from typing import Any, Mapping

CAPABILITY = "eval-protein-binder-standard@3"
EVAL_CARD_ID = "eval-protein-binder-standard@3"


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _evaluate_one(
    *,
    member_id: str,
    sequence: str | None,
    binder_len: int | None,
    plddt: Any,
    iptm: Any,
    ipae_a: Any,
    receptor_muts: Any,
    max_pae_ignored: bool,
    args: argparse.Namespace,
) -> dict[str, Any]:
    checks: list[dict[str, Any]] = []
    failures: list[str] = []
    missing_core: list[str] = []

    def check(name: str, meas: Any, thr: str, ok: bool) -> None:
        checks.append({"metric": name, "measured": meas, "threshold": thr, "passed": ok})
        if not ok:
            failures.append(f"{name}: {meas} fails {thr}")

    if binder_len is not None and int(binder_len) < args.min_length:
        failures.append(f"binder_length: {binder_len} < {args.min_length}")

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

    has_core_interface = (iptm is not None or ipae_a is not None) and (plddt is not None)
    if failures:
        disposition = "REJECTED"
    elif not has_core_interface or missing_core:
        disposition = "INSUFFICIENT_EVIDENCE"
    else:
        disposition = "PASS"

    return {
        "member_id": member_id,
        "sequence": sequence,
        "binder_length": binder_len,
        "disposition": disposition,
        "passed": 1 if disposition == "PASS" else 0,
        "checks": checks,
        "failures": failures,
        "missing_core_interface_metrics": missing_core,
        "max_pae_ignored_not_ipae": max_pae_ignored,
    }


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
    members: list[dict[str, Any]] = []

    if schema.startswith("gx.candidate_cohort/"):
        cands = doc.get("candidates") or []
        for idx, c in enumerate(cands):
            if not isinstance(c, Mapping):
                continue
            chem = c.get("chemistry")
            chem_kind = chem.get("kind") if isinstance(chem, Mapping) else chem
            if chem_kind not in (None, "linear", "complex"):
                print(
                    f"REFUSED: {EVAL_CARD_ID} is for linear globular protein binders only; "
                    f"got chemistry={chem!r} on candidate {c.get('candidate_id') or idx}.",
                    file=sys.stderr,
                )
                return 2
            raw = c.get("raw_measurements") if isinstance(c.get("raw_measurements"), Mapping) else {}
            plddt = raw.get("binder_mean_plddt") if raw.get("binder_mean_plddt") is not None else raw.get("plddt")
            iptm = raw.get("iptm") if raw.get("iptm") is not None else raw.get("i_ptm")
            ipae_a = (
                raw.get("mean_ipae_angstrom")
                if raw.get("mean_ipae_angstrom") is not None
                else (raw.get("ipae_angstrom") if raw.get("ipae_angstrom") is not None else raw.get("i_pae_angstrom"))
            )
            max_pae_ignored = bool(ipae_a is None and raw.get("max_pae") is not None)
            seq = c.get("sequence")
            blen = c.get("length") or (len(seq) if isinstance(seq, str) and seq else None)
            rmut = raw.get("receptor_mutation_count")
            mid = str(c.get("member_id") or c.get("candidate_id") or f"cand-{idx:03d}")
            members.append(_evaluate_one(
                member_id=mid,
                sequence=str(seq) if isinstance(seq, str) else None,
                binder_len=blen,
                plddt=plddt,
                iptm=iptm,
                ipae_a=ipae_a,
                receptor_muts=rmut,
                max_pae_ignored=max_pae_ignored,
                args=args,
            ))
    elif schema.startswith("gx.colabdesign_protein_design/"):
        best = doc.get("best") or {}
        seqs = doc.get("designed_sequences") or []
        seq0 = seqs[0] if seqs else None
        blen = len(seq0) if seq0 else (doc.get("settings") or {}).get("binder_len")
        ipae_a = best.get("i_pae_angstrom") if best.get("i_pae_angstrom") is not None else best.get("ipae_angstrom")
        members.append(_evaluate_one(
            member_id="best-000",
            sequence=seq0,
            binder_len=blen,
            plddt=best.get("plddt"),
            iptm=best.get("i_ptm") if best.get("i_ptm") is not None else best.get("iptm"),
            ipae_a=ipae_a,
            receptor_muts=doc.get("receptor_mutation_count"),
            max_pae_ignored=bool(ipae_a is None and best.get("max_pae") is not None),
            args=args,
        ))
    else:
        best = doc.get("best") or doc
        ipae_a = (
            best.get("i_pae_angstrom")
            if best.get("i_pae_angstrom") is not None
            else (best.get("mean_ipae_angstrom") if best.get("mean_ipae_angstrom") is not None else best.get("ipae_angstrom"))
        )
        members.append(_evaluate_one(
            member_id=str(best.get("member_id") or best.get("candidate_id") or "cand-000"),
            sequence=best.get("sequence"),
            binder_len=best.get("binder_len") or best.get("length"),
            plddt=best.get("plddt"),
            iptm=best.get("iptm") if best.get("iptm") is not None else best.get("i_ptm"),
            ipae_a=ipae_a,
            receptor_muts=best.get("receptor_mutation_count") if best.get("receptor_mutation_count") is not None else doc.get("receptor_mutation_count"),
            max_pae_ignored=bool(ipae_a is None and best.get("max_pae") is not None),
            args=args,
        ))

    passed_members = [m for m in members if m["disposition"] == "PASS"]
    rejected_members = [m for m in members if m["disposition"] == "REJECTED"]
    insuff_members = [m for m in members if m["disposition"] == "INSUFFICIENT_EVIDENCE"]

    if not members:
        top_disp = "INSUFFICIENT_EVIDENCE"
    elif passed_members:
        top_disp = "PASS"
    elif rejected_members:
        top_disp = "REJECTED"
    else:
        top_disp = "INSUFFICIENT_EVIDENCE"

    primary = passed_members[0] if passed_members else (members[0] if members else {})
    report = {
        "schema": "gx.eval_card_verdict/3",
        "eval_card": EVAL_CARD_ID,
        "capability": CAPABILITY,
        "source_report_sha256": sha256_file(args.report_json),
        "source_schema": schema,
        "evaluated_count": len(members),
        "passed_count": len(passed_members),
        "rejected_count": len(rejected_members),
        "insufficient_count": len(insuff_members),
        "member_ids": [m["member_id"] for m in members],
        "passing_member_ids": [m["member_id"] for m in passed_members],
        "disposition": top_disp,
        "passed": len(passed_members),
        "binder_length": primary.get("binder_length"),
        "checks": primary.get("checks", []),
        "failures": primary.get("failures", []),
        "missing_core_interface_metrics": primary.get("missing_core_interface_metrics", []),
        "max_pae_ignored_not_ipae": any(m["max_pae_ignored_not_ipae"] for m in members),
        "members": members,
    }
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "eval-verdict.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({
        "eval_card": EVAL_CARD_ID,
        "disposition": top_disp,
        "evaluated_count": len(members),
        "passed": len(passed_members),
        "member_ids": report["member_ids"],
        "passing_member_ids": report["passing_member_ids"],
    }, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
