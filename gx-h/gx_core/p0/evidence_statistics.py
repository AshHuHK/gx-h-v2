"""Present optional plugin statistics with a pointer into the visible, published report."""
from decimal import Decimal
import math


def _scalar(value):
    if isinstance(value, Decimal):
        value = float(value)
    return value if type(value) in (str, bool, int) or type(value) is float and math.isfinite(value) else None


def project(document, ref):
    if not isinstance(document, dict) or not isinstance(document.get("evidence_summary"), list):
        return []
    rows = []
    fields = ("statistic", "subject", "metric", "condition_key", "unit", "n_received", "n_located", "n_used",
              "value", "min", "max", "numerator", "denominator", "counting_unit", "independence",
              "evaluation_id", "conformer", "seed", "model")
    for index, original in enumerate(document["evidence_summary"]):
        if not isinstance(original, dict) or not isinstance(original.get("statistic"), str):
            continue
        row = {k: _scalar(original[k]) for k in fields if k in original}
        directions = original.get("directions")
        if isinstance(directions, dict):
            row["directions"] = {k: _scalar(v) for k, v in directions.items() if _scalar(v) is not None}
        elif isinstance(directions, list):
            row["directions"] = [v for v in map(_scalar, directions) if v is not None]
        reference = original.get("reference")
        if isinstance(reference, dict):
            row["reference"] = {k: _scalar(reference[k]) for k in ("subject", "value", "unit") if k in reference}
        rep = original.get("representative")
        if isinstance(rep, dict):
            row["representative"] = {k: _scalar(rep[k]) for k in (
                "member_id", "evaluation_id", "conformer", "conformer_sha256", "model", "seed", "selection_basis"
            ) if k in rep}
        rows.append({**row, "artifact_ref": ref, "pointer": f"/evidence_summary/{index}"})
    return rows


def fit(owner, rows, fits):
    if not rows:
        return
    owner["evidence_summary"] = []
    for row in rows:
        owner["evidence_summary"].append(row)
        if not fits():
            owner["evidence_summary"].pop()
            break
    if not owner["evidence_summary"]:
        del owner["evidence_summary"]


def describe(row, zh):
    subject = " · ".join(str(row[k]) for k in ("subject", "metric", "condition_key") if row.get(k))
    ratio = (f"{row['numerator']}/{row['denominator']} {row.get('counting_unit') or ''}".strip()
             if row.get("denominator") is not None and row.get("numerator") is not None else "")
    parts = [p for p in (subject, row["statistic"], ratio or str(row.get("value") if row.get("value") is not None
                                                               else ("未知" if zh else "unknown"))) if p]
    if row.get("unit") and not ratio:
        parts.append(str(row["unit"]))
    for field, label in (("n_received", "收到" if zh else "received"), ("n_located", "可定位" if zh else "located"),
                         ("n_used", "采用" if zh else "used")):
        if row.get(field) is not None:
            parts.append(f"{label} {row[field]}")
    if row.get("min") is not None and row.get("max") is not None:
        parts.append(f"{row['min']}–{row['max']}")
    if reference := row.get("reference"):
        parts.append(("参照 " if zh else "reference ") + " ".join(str(reference[k]) for k in ("subject", "value", "unit")
                                                               if reference.get(k) is not None))
    if row.get("directions"):
        parts.append(str(row["directions"]))
    if isinstance(row.get("independence"), str) and row["independence"]:
        parts.append(row["independence"])
    rep = row.get("representative")
    ident = rep or row
    if rep:
        parts.append("代表项" if zh else "representative")
    parts.extend(str(ident[k]) for k in ("member_id", "evaluation_id", "conformer", "model") if ident.get(k))
    if ident.get("seed") is not None:
        parts.append(f"seed {ident['seed']}")
    if rep and isinstance(rep.get("selection_basis"), str) and rep["selection_basis"]:
        parts.append(rep["selection_basis"])
    parts.append(f"`{row['artifact_ref']}#{row['pointer']}`")
    return " · ".join(parts)
