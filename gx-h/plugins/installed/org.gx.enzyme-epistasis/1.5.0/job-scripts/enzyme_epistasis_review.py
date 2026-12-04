"""Unit-normalized and condition-order-invariant stage-aware CPU epistasis joint review (@2).

Upgrades enzyme-epistasis-review@1 without altering @1 or historical replays:
1. Canonicalizes convertible experimental units before computing {WT, A, B, AB} differences,
   epsilon, and beats_best_single (e.g., s^-1 vs min^-1 -> s^-1 so 60 min^-1 == 1 s^-1), and
   refuses silent mixing of incompatible units.
2. Evaluates ALL paired target-stage experimental condition groups order-invariantly, reporting
   CONFLICTING_EXPERIMENTAL_CONDITIONS (synergistic_claim_blocked=True) whenever opposite
   outcomes occur across same-stage conditions regardless of condition_key alphabetical order.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
from pathlib import Path
from typing import Any, Mapping

VALID_STAGES = frozenset({
    "initial_rate_kinetics",
    "post_preheat_residual_activity",
    "continuous_reaction_timepoint_rate",
    "cumulative_yield_through_timepoint",
})

ENDPOINT_DIRECTION = {
    "kcat": "higher_is_better",
    "Km": "lower_is_better",
    "kcat_over_Km": "higher_is_better",
    "residual_activity_fraction": "higher_is_better",
    "continuous_rate": "higher_is_better",
    "cumulative_yield": "higher_is_better",
    "tm_c": "higher_is_better",
    "ddg": "lower_is_better",
    "delta_joint_nll": "lower_is_better",
}

# (dimension_family, canonical_unit, multiplier, offset_after_mult)
# Canonical value = value * multiplier + offset_after_mult
_UNIT_SPECS: dict[str, tuple[str, str, float, float]] = {
    # First-order rate constants (canonical: s^-1)
    "s^-1": ("rate", "s^-1", 1.0, 0.0),
    "s-1": ("rate", "s^-1", 1.0, 0.0),
    "1/s": ("rate", "s^-1", 1.0, 0.0),
    "/s": ("rate", "s^-1", 1.0, 0.0),
    "sec^-1": ("rate", "s^-1", 1.0, 0.0),
    "sec-1": ("rate", "s^-1", 1.0, 0.0),
    "1/sec": ("rate", "s^-1", 1.0, 0.0),
    "min^-1": ("rate", "s^-1", 1.0 / 60.0, 0.0),
    "min-1": ("rate", "s^-1", 1.0 / 60.0, 0.0),
    "1/min": ("rate", "s^-1", 1.0 / 60.0, 0.0),
    "/min": ("rate", "s^-1", 1.0 / 60.0, 0.0),
    "h^-1": ("rate", "s^-1", 1.0 / 3600.0, 0.0),
    "h-1": ("rate", "s^-1", 1.0 / 3600.0, 0.0),
    "hr^-1": ("rate", "s^-1", 1.0 / 3600.0, 0.0),
    "hr-1": ("rate", "s^-1", 1.0 / 3600.0, 0.0),
    "1/h": ("rate", "s^-1", 1.0 / 3600.0, 0.0),
    "1/hr": ("rate", "s^-1", 1.0 / 3600.0, 0.0),
    "ms^-1": ("rate", "s^-1", 1000.0, 0.0),
    "ms-1": ("rate", "s^-1", 1000.0, 0.0),
    "1/ms": ("rate", "s^-1", 1000.0, 0.0),
    # Catalytic efficiency (canonical: M^-1 s^-1)
    "m^-1s^-1": ("cat_eff", "M^-1 s^-1", 1.0, 0.0),
    "m-1s-1": ("cat_eff", "M^-1 s^-1", 1.0, 0.0),
    "l/mol/s": ("cat_eff", "M^-1 s^-1", 1.0, 0.0),
    "mm^-1s^-1": ("cat_eff", "M^-1 s^-1", 1e3, 0.0),
    "mm-1s-1": ("cat_eff", "M^-1 s^-1", 1e3, 0.0),
    "um^-1s^-1": ("cat_eff", "M^-1 s^-1", 1e6, 0.0),
    "um-1s-1": ("cat_eff", "M^-1 s^-1", 1e6, 0.0),
    "m^-1min^-1": ("cat_eff", "M^-1 s^-1", 1.0 / 60.0, 0.0),
    "m-1min-1": ("cat_eff", "M^-1 s^-1", 1.0 / 60.0, 0.0),
    "mm^-1min^-1": ("cat_eff", "M^-1 s^-1", 1e3 / 60.0, 0.0),
    "mm-1min-1": ("cat_eff", "M^-1 s^-1", 1e3 / 60.0, 0.0),
    "um^-1min^-1": ("cat_eff", "M^-1 s^-1", 1e6 / 60.0, 0.0),
    "um-1min-1": ("cat_eff", "M^-1 s^-1", 1e6 / 60.0, 0.0),
    # Molar concentration (canonical: mM)
    "mm": ("conc", "mM", 1.0, 0.0),
    "m": ("conc", "mM", 1e3, 0.0),
    "um": ("conc", "mM", 1e-3, 0.0),
    "nm": ("conc", "mM", 1e-6, 0.0),
    # Dimensionless fraction / percent
    "fraction": ("fraction", "fraction", 1.0, 0.0),
    "ratio": ("fraction", "fraction", 1.0, 0.0),
    "1": ("fraction", "fraction", 1.0, 0.0),
    "%": ("fraction", "fraction", 0.01, 0.0),
    "percent": ("fraction", "fraction", 0.01, 0.0),
    # Free energy (canonical: kcal/mol)
    "kcal/mol": ("energy", "kcal/mol", 1.0, 0.0),
    "kcalmol^-1": ("energy", "kcal/mol", 1.0, 0.0),
    "kcalmol-1": ("energy", "kcal/mol", 1.0, 0.0),
    "kj/mol": ("energy", "kcal/mol", 1.0 / 4.184, 0.0),
    "kjmol^-1": ("energy", "kcal/mol", 1.0 / 4.184, 0.0),
    "kjmol-1": ("energy", "kcal/mol", 1.0 / 4.184, 0.0),
    # Temperature (canonical: °C)
    "c": ("temp", "°C", 1.0, 0.0),
    "°c": ("temp", "°C", 1.0, 0.0),
    "degc": ("temp", "°C", 1.0, 0.0),
    "k": ("temp", "°C", 1.0, -273.15),
}


def _normalize_unit_key(raw_unit: str | None) -> str | None:
    if raw_unit is None:
        return None
    s = str(raw_unit).strip()
    if not s:
        return None
    s = (
        s.replace("⁻¹", "^-1")
        .replace("−", "-")
        .replace("µ", "u")
        .replace("μ", "u")
        .replace("·", "")
        .replace("*", "")
    )
    s = re.sub(r"\s+", "", s).lower()
    return s or None


def _unit_spec(raw_unit: str | None) -> tuple[str, str, float, float] | None:
    key = _normalize_unit_key(raw_unit)
    if key is None:
        return None
    return _UNIT_SPECS.get(key)


def _harmonize_quad_units(
    endpoint: str,
    raw_entries: Mapping[str, tuple[float, str | None]],
) -> tuple[dict[str, float] | None, str, bool, dict[str, str | None], str | None]:
    """Convert {WT, A, B, AB} values to a common canonical unit or flag incompatible units.

    Returns `(converted_values_or_None, canonical_unit_label, unit_verified, raw_units_by_variant, error_reason)`.
    """
    raw_units = {vid: u for vid, (_, u) in raw_entries.items()}
    non_empty = {vid: u for vid, u in raw_units.items() if isinstance(u, str) and u.strip()}
    if not non_empty:
        return (
            {vid: float(val) for vid, (val, _) in raw_entries.items()},
            f"measured({endpoint})",
            False,
            raw_units,
            None,
        )
    if len(non_empty) != len(raw_entries):
        return (
            None,
            "incompatible_units",
            False,
            raw_units,
            "Some variants carry explicit units while companion variants in the same quad omit unit.",
        )

    specs = {vid: _unit_spec(u) for vid, u in non_empty.items()}
    if all(sp is not None for sp in specs.values()):
        dims = {sp[0] for sp in specs.values() if sp is not None}
        if len(dims) != 1:
            return (
                None,
                "incompatible_units",
                False,
                raw_units,
                f"Incompatible unit dimensions across quad variants: {raw_units}.",
            )
        canonical_unit = next(iter(specs.values()))[1]
        converted = {}
        for vid, (val, _) in raw_entries.items():
            _, _, mult, offset = specs[vid]
            converted[vid] = float(val) * mult + offset
        return converted, canonical_unit, True, raw_units, None

    # Unrecognized custom unit strings: allow ONLY if every variant uses the exact same normalized unit string.
    norm_keys = {_normalize_unit_key(u) for u in non_empty.values()}
    if len(norm_keys) == 1:
        canonical_unit = next(iter(non_empty.values())).strip()
        return (
            {vid: float(val) for vid, (val, _) in raw_entries.items()},
            canonical_unit,
            True,
            raw_units,
            None,
        )
    return (
        None,
        "incompatible_units",
        False,
        raw_units,
        f"Unconvertible mixed units across quad variants: {raw_units}.",
    )


def _load_optional_json(path: Path | None) -> dict[str, Any] | None:
    if path is None or str(path) in ("", "NONE", "none", "null", "/dev/null"):
        return None
    if not path.is_file():
        return None
    raw = path.read_text(encoding="utf-8").strip()
    if not raw or raw == "{}":
        return None
    doc = json.loads(raw)
    if not isinstance(doc, dict) or not doc:
        return None
    if doc.get("sentinel") is True or doc.get("empty") is True:
        return None
    return doc


def _classify_epistasis(eps: float, direction: str, tol: float = 0.05) -> str:
    if direction == "higher_is_better":
        if eps > tol:
            return "positive_epistasis"
        if eps < -tol:
            return "negative_epistasis"
        return "additive"
    if eps < -tol:
        return "positive_epistasis"
    if eps > tol:
        return "negative_epistasis"
    return "additive"


def _beats_best_single(m_a: float, m_b: float, m_ab: float, direction: str) -> tuple[bool, float]:
    if direction == "higher_is_better":
        best = max(m_a, m_b)
        return (m_ab > best), (m_ab - best)
    best = min(m_a, m_b)
    return (m_ab < best), (best - m_ab)


def _verify_identity_binding(
    panel: Mapping[str, Any],
    report: Mapping[str, Any],
    *,
    label: str,
    require_all_variants: bool = True,
) -> dict[str, Mapping[str, Any]]:
    if report.get("parent_id") != panel["parent_id"]:
        raise ValueError(
            f"{label}: parent_id conflict ({report.get('parent_id')!r} vs panel {panel['parent_id']!r})."
        )
    rep_pseq = report.get("parent_sequence_sha256") or report.get("sequence_sha256")
    if rep_pseq != panel["parent_sequence_sha256"]:
        raise ValueError(
            f"{label}: parent_sequence_sha256 conflict ({rep_pseq!r} vs panel {panel['parent_sequence_sha256']!r})."
        )
    if report.get("panel_sha256") and report["panel_sha256"] != panel["panel_sha256"]:
        raise ValueError(
            f"{label}: panel_sha256 conflict ({report['panel_sha256']!r} vs panel {panel['panel_sha256']!r})."
        )

    expected_by_id = {v["id"]: v for v in panel["variants"]}
    rows_by_id: dict[str, Mapping[str, Any]] = {}
    for r in report.get("rows") or ():
        vid = r.get("id")
        if vid == "WT":
            if r.get("sequence_sha256") and r["sequence_sha256"] != panel["parent_sequence_sha256"]:
                raise ValueError(f"{label}: WT sequence_sha256 mismatch.")
            rows_by_id["WT"] = r
            continue
        if vid not in expected_by_id:
            continue
        pv = expected_by_id[vid]
        if r.get("canonical_variant_id") and r["canonical_variant_id"] != pv["canonical_variant_id"]:
            raise ValueError(
                f"{label}: canonical_variant_id mismatch for {vid}: {r['canonical_variant_id']} vs {pv['canonical_variant_id']}."
            )
        if r.get("sequence_sha256") and r["sequence_sha256"] != pv["sequence_sha256"]:
            raise ValueError(
                f"{label}: sequence_sha256 mismatch for {vid}: {r['sequence_sha256']} vs {pv['sequence_sha256']}."
            )
        rows_by_id[vid] = r

    if require_all_variants:
        missing = sorted(set(expected_by_id) - set(rows_by_id))
        if missing:
            raise ValueError(f"{label}: missing variant rows {missing}.")
    return rows_by_id


def _eval_quad_metric(
    m_wt: float,
    m_a: float,
    m_b: float,
    m_ab: float,
    *,
    direction: str,
    unit: str,
    tol: float = 0.05,
) -> dict[str, Any]:
    d_a = m_a - m_wt
    d_b = m_b - m_wt
    d_ab = m_ab - m_wt
    expected_add = m_a + m_b - m_wt
    eps = m_ab - expected_add
    beats, margin = _beats_best_single(m_a, m_b, m_ab, direction)
    epi_cls = _classify_epistasis(eps, direction, tol=tol)
    a_fav = (d_a > 0) if direction == "higher_is_better" else (d_a < 0)
    b_fav = (d_b > 0) if direction == "higher_is_better" else (d_b < 0)
    return {
        "direction": direction,
        "unit": unit,
        "wt": round(m_wt, 6),
        "a": round(m_a, 6),
        "b": round(m_b, 6),
        "ab": round(m_ab, 6),
        "delta_a": round(d_a, 6),
        "delta_b": round(d_b, 6),
        "delta_ab": round(d_ab, 6),
        "additive_expectation": round(expected_add, 6),
        "epsilon": round(eps, 6),
        "epistasis_class": epi_cls,
        "beats_best_single": bool(beats),
        "margin_vs_best_single": round(margin, 6),
        "both_singles_favorable_but_ab_degraded": bool(a_fav and b_fav and not beats),
    }


def source_row(record, *, paired=False):
    """Resolve an original row or assay measurement ID, never a document or a numeric value alone."""
    source = record.get("source_ref") or record.get("source")
    loc = next((record.get(k) for k in ("source_row_id", "row_id", "source_row", "locator")
                if record.get(k) is not None and record.get(k) != ""), None)
    key = record.get("measurement_id") or record.get("replicate_id")
    if paired:
        source = record.get("wt_source_ref") or source
        loc = record.get("wt_row_id", loc)
        key = record.get("wt_measurement_id") or key
    if isinstance(source, str) and "#" in source and loc is None:
        source, loc = source.split("#", 1)
    return {k: v for k, v in (("source_ref", source), ("row_id", loc), ("measurement_id", key))
            if v is not None and v != ""}


def summarize_operand(records, values, *, subject, metric, stage, condition, unit):
    sources = set()
    seen = {}
    used = []
    unlocated = 0
    conflict = False
    for record, value in zip(records, values):
        where = record["source_row"]
        source = where.get("source_ref")
        located = where.get("measurement_id") is not None or (source and where.get("row_id") is not None)
        if located:
            identity = json.dumps(where, sort_keys=True)
            previous = seen.setdefault(identity, set())
            if value in previous:
                continue
            conflict |= bool(previous)
            previous.add(value)
        else:
            unlocated += 1
        if where:
            sources.add(json.dumps(where, sort_keys=True))
        used.append(value)
    mean = math.fsum(used) / len(used)
    summary = {
        "statistic": "mean", "subject": subject, "metric": metric, "stage": stage,
        "condition_key": condition, "unit": unit, "n_received": len(records), "n_located": len(seen),
        "n_used": len(used), "value": mean, "min": min(used), "max": max(used),
        "independence": "unknown", "source_rows": [json.loads(s) for s in sorted(sources)],
        "n_unlocated": unlocated,
    }
    if conflict:
        summary["judgment_note"] = "Conflicting values claim the same original measurement row."
    elif unlocated and len(used) > 1:
        summary["judgment_note"] = "Missing row identities leave the weights in this descriptive mean uncertain."
    return summary


def _aggregate_target_experimental(
    target_entries: list[dict[str, Any]],
    *,
    coupled_neg_clash: bool,
    coupled_beats: bool,
) -> tuple[str, bool | None, str | None, bool, str]:
    """Order-invariant aggregation over ALL target-stage paired experimental entries.

    Swapping condition_key names across opposite same-stage condition groups ALWAYS produces
    the exact same adjudication, experimental_epistasis_class, experimental_beats_best_single,
    and synergistic_claim_blocked result.
    """
    valid = [e for e in target_entries if e.get("unit_status") != "incompatible_units"]
    incompatible = [e for e in target_entries if e.get("unit_status") == "incompatible_units"]
    if not valid:
        if incompatible:
            return (
                "UNASSESSED_INCOMPATIBLE_UNITS",
                None,
                "incompatible_units",
                True,
                "EXPERIMENTAL_UNITS_INCOMPATIBLE",
            )
        if coupled_neg_clash or not coupled_beats:
            return ("UNASSESSED", None, None, True, "COUPLED_MODEL_ANTAGONISTIC_OR_NON_SUPERIOR")
        return ("UNASSESSED", None, None, False, "MODEL_PREDICTED_CANDIDATE_UNVERIFIED_EXPERIMENTALLY")

    beats_set = {bool(e["beats_best_single"]) for e in valid}
    class_set = {str(e["epistasis_class"]) for e in valid}

    if len(beats_set) > 1 or ("positive_epistasis" in class_set and "negative_epistasis" in class_set):
        return (
            "ASSESSED_CONFLICTING",
            None,
            "mixed_across_conditions",
            True,
            "CONFLICTING_EXPERIMENTAL_CONDITIONS",
        )
    if False in beats_set or "negative_epistasis" in class_set:
        cls = "negative_epistasis" if "negative_epistasis" in class_set else sorted(class_set)[0]
        return (
            "ASSESSED",
            False,
            cls,
            True,
            "NEGATIVE_EPISTASIS_OR_SUBOPTIMAL_EXPERIMENTAL",
        )
    # Every valid target-stage condition group beat best single and none was negative_epistasis.
    if coupled_neg_clash or not coupled_beats:
        cls = "positive_epistasis" if class_set == {"positive_epistasis"} else (
            "additive" if class_set == {"additive"} else "mixed_across_conditions"
        )
        return ("ASSESSED", True, cls, True, "COUPLED_MODEL_ANTAGONISTIC_OR_NON_SUPERIOR")
    if class_set == {"positive_epistasis"}:
        return ("ASSESSED", True, "positive_epistasis", False, "EXPERIMENTALLY_SUPPORTED_POSITIVE_EPISTASIS")
    if class_set == {"additive"}:
        return ("ASSESSED", True, "additive", True, "EXPERIMENTALLY_SUPERIOR_NON_SYNERGISTIC")
    return ("ASSESSED_CONFLICTING", True, "mixed_across_conditions", True, "CONFLICTING_EXPERIMENTAL_CONDITIONS")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--panel", required=True, type=Path)
    parser.add_argument("--activity-a", required=True, type=Path)
    parser.add_argument("--activity-b", required=True, type=Path)
    parser.add_argument("--temperature-model", required=True, type=Path)
    parser.add_argument("--coupled-stability", required=True, type=Path)
    parser.add_argument("--measurements", required=True, type=Path)
    parser.add_argument("--single-site-a", default=None, type=Path)
    parser.add_argument("--single-site-b", default=None, type=Path)
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args()

    panel_raw = args.panel.read_bytes()
    panel = json.loads(panel_raw)
    if panel.get("schema") != "gx.enzyme_variant_panel/2":
        raise ValueError(f"Expected gx.enzyme_variant_panel/2 panel, got {panel.get('schema')!r}.")
    panel["panel_sha256"] = hashlib.sha256(panel_raw).hexdigest()

    act_docs = [
        ("activity_a", json.loads(args.activity_a.read_bytes())),
        ("activity_b", json.loads(args.activity_b.read_bytes())),
        ("temperature_model", json.loads(args.temperature_model.read_bytes())),
    ]
    coupled_doc = json.loads(args.coupled_stability.read_bytes())
    if not coupled_doc.get("multi_mutation_coupled", False):
        raise ValueError(
            f"coupled_stability input ({coupled_doc.get('method')!r}) is NOT a multi-mutation coupled model; "
            f"single-site models must be passed via single_site_a / single_site_b."
        )

    meas_doc = json.loads(args.measurements.read_bytes())
    single_a_doc = _load_optional_json(args.single_site_a)
    single_b_doc = _load_optional_json(args.single_site_b)

    act_maps: dict[str, tuple[dict[str, Any], dict[str, Mapping[str, Any]]]] = {}
    for slot, doc in act_docs:
        if doc.get("schema") != "gx.enzyme_activity_scores/2":
            raise ValueError(f"{slot}: expected gx.enzyme_activity_scores/2, got {doc.get('schema')!r}.")
        mname = str(doc["method"])
        act_maps[mname] = (doc, _verify_identity_binding(panel, doc, label=mname))

    coupled_name = str(coupled_doc["method"])
    coupled_rows = _verify_identity_binding(panel, coupled_doc, label=coupled_name)

    single_site_models: list[tuple[str, dict[str, Any], dict[str, Mapping[str, Any]]]] = []
    seen_single_methods: set[str] = set()
    for _, sdoc in (("single_site_a", single_a_doc), ("single_site_b", single_b_doc)):
        if sdoc is None or sdoc.get("schema") != "gx.enzyme_stability_scores/2":
            continue
        sname = str(sdoc["method"])
        if sname in seen_single_methods:
            continue
        seen_single_methods.add(sname)
        srows = _verify_identity_binding(panel, sdoc, label=sname)
        single_site_models.append((sname, sdoc, srows))

    target_stage = meas_doc.get("target_stage") or "initial_rate_kinetics"
    if target_stage not in VALID_STAGES:
        raise ValueError(f"Unsupported target_stage {target_stage!r}; valid stages: {sorted(VALID_STAGES)}.")

    exp_parent = meas_doc.get("parent_id")
    if exp_parent and exp_parent != panel["parent_id"]:
        raise ValueError(f"measurements.parent_id ({exp_parent!r}) disagrees with panel ({panel['parent_id']!r}).")
    if meas_doc.get("parent_sequence_sha256") and meas_doc["parent_sequence_sha256"] != panel["parent_sequence_sha256"]:
        raise ValueError("measurements.parent_sequence_sha256 disagrees with panel.")

    variant_by_id = {v["id"]: v for v in panel["variants"]}
    variant_by_canon = {v["canonical_variant_id"]: v for v in panel["variants"]}
    exp_records: list[dict[str, Any]] = []
    observed_any_ids: set[str] = set()
    observed_target_ids: set[str] = set()
    observed_zero_ids: set[str] = set()
    stage_buckets: dict[str, list[dict[str, Any]]] = {s: [] for s in sorted(VALID_STAGES)}

    for raw_rec in meas_doc.get("records") or meas_doc.get("measurements") or ():
        stage = str(raw_rec.get("stage") or "initial_rate_kinetics")
        if stage not in VALID_STAGES:
            raise ValueError(f"Unknown experimental stage {stage!r} in measurements.")
        ep = str(raw_rec.get("endpoint") or "kcat")
        vid_raw = str(raw_rec.get("variant_id") or raw_rec.get("id") or "")
        if vid_raw == "WT":
            vid = "WT"
        elif vid_raw in variant_by_id:
            vid = vid_raw
        elif vid_raw in variant_by_canon:
            vid = variant_by_canon[vid_raw]["id"]
        else:
            continue
        if vid != "WT" and raw_rec.get("sequence_sha256"):
            if raw_rec["sequence_sha256"] != variant_by_id[vid]["sequence_sha256"]:
                raise ValueError(f"Measurement sequence_sha256 mismatch for {vid}.")
        val = raw_rec.get("value")
        if val is None:
            continue
        if type(val) not in (int, float) or not math.isfinite(val) or val < 0:
            raise ValueError(f"Invalid experimental measurement value {val!r} for {vid}/{ep}.")
        raw_unit = raw_rec.get("unit")
        wt_unit = raw_rec.get("wt_unit") if raw_rec.get("wt_unit") is not None else raw_unit
        norm_rec = {
            "variant_id": vid,
            "stage": stage,
            "endpoint": ep,
            "value": float(val),
            "unit": str(raw_unit).strip() if isinstance(raw_unit, str) and raw_unit.strip() else None,
            "wt_value": raw_rec.get("wt_value"),
            "wt_unit": str(wt_unit).strip() if isinstance(wt_unit, str) and wt_unit.strip() else None,
            "condition_key": str(raw_rec.get("condition_key") or "default"),
            "source_ref": raw_rec.get("source_ref") or raw_rec.get("source"),
            "source_row": source_row(raw_rec),
            "wt_source_row": source_row(raw_rec, paired=True),
        }
        exp_records.append(norm_rec)
        stage_buckets[stage].append(norm_rec)
        if vid != "WT":
            observed_any_ids.add(vid)
            if stage == target_stage:
                observed_target_ids.add(vid)
            if float(val) == 0.0:
                observed_zero_ids.add(vid)

    # Keep all observed operands and explicit source identities. Paired WT values supplied
    # alongside an observation are retained separately from primary WT observations.
    exp_grid = {}
    for rec in exp_records:
        group = exp_grid.setdefault((rec["stage"], rec["condition_key"], rec["endpoint"]), {})
        source = rec["source_ref"]
        group.setdefault(rec["variant_id"], []).append(
            {"value": rec["value"], "unit": rec["unit"], "source_ref": source, "source_row": rec["source_row"], "paired_wt": False})
        if rec["wt_value"] is not None:
            group.setdefault("WT", []).append(
                {"value": float(rec["wt_value"]), "unit": rec["wt_unit"], "source_ref": source, "source_row": rec["wt_source_row"], "paired_wt": True})

    evidence_summary = {}
    quad_analyses: list[dict[str, Any]] = []
    for g in panel.get("epistasis_groups") or ():
        if not g.get("complete_quad"):
            continue
        a_id, b_id = g["component_single_ids"][0], g["component_single_ids"][1]
        ab_id = g["combined_id"]

        model_activity_epi: dict[str, dict[str, Any]] = {}
        for mname, (mdoc, mrows) in act_maps.items():
            ep_out: dict[str, Any] = {}
            for ep in mdoc["units"]:
                direction = ENDPOINT_DIRECTION.get(ep, "higher_is_better")
                m_wt = 0.0
                m_a = float(mrows[a_id]["log2_ratio_to_wt"][ep])
                m_b = float(mrows[b_id]["log2_ratio_to_wt"][ep])
                m_ab = float(mrows[ab_id]["log2_ratio_to_wt"][ep])
                ep_out[ep] = _eval_quad_metric(
                    m_wt, m_a, m_b, m_ab,
                    direction=direction,
                    unit=f"log2_ratio_to_wt({mdoc['units'][ep]})",
                    tol=0.05,
                )
            model_activity_epi[mname] = ep_out

        c_dir = "lower_is_better" if coupled_doc.get("direction") == "lower_is_more_stable" else "higher_is_better"
        coupled_epi = {
            coupled_name: _eval_quad_metric(
                0.0,
                float(coupled_rows[a_id]["score"]),
                float(coupled_rows[b_id]["score"]),
                float(coupled_rows[ab_id]["score"]),
                direction=c_dir,
                unit=str(coupled_doc.get("unit") or "nats"),
                tol=0.05,
            )
        }

        single_site_refs: dict[str, dict[str, Any]] = {}
        for sname, sdoc, srows in single_site_models:
            ab_row = srows[ab_id]
            single_site_refs[sname] = {
                "model_scope_status": "UNASSESSED (single_site_model_scope)",
                "is_coupled_prediction": False,
                "single_a_score": srows[a_id].get("score"),
                "single_b_score": srows[b_id].get("score"),
                "ab_coupled_score": None,
                "additive_reference_only": ab_row.get("additive_reference_only"),
                "epsilon": None,
                "beats_best_single": None,
                "unit": sdoc.get("unit"),
                "direction": sdoc.get("direction"),
                "note": "Single-site predictor cannot estimate AB epistasis; additive_reference_only is excluded from coupled synergy & beats_best_single gates.",
            }

        # Paired same-stage experimental epistasis with strict unit harmonization & order-invariant aggregation
        exp_epi_by_stage: list[dict[str, Any]] = []
        target_entries: list[dict[str, Any]] = []
        for (st, ckey, ep), raw_vals in sorted(exp_grid.items()):
            if {"WT", a_id, b_id, ab_id} <= set(raw_vals):
                observations = {k: sorted(raw_vals[k], key=lambda r: json.dumps(r, sort_keys=True))
                                for k in ("WT", a_id, b_id, ab_id)}
                # Convert every repeat on the same scale before taking its per-object mean.
                # All underlying observations remain in the output, including incompatible units.
                flat = {f"{k}:{i}": (r["value"], r["unit"]) for k, group in observations.items()
                        for i, r in enumerate(group)}
                values, canon_unit, unit_verified, raw_units_map, unit_err = _harmonize_quad_units(ep, flat)
                summaries = {}
                if values is not None:
                    for k, group in observations.items():
                        measured = [values[f"{k}:{i}"] for i in range(len(group))]
                        summary = summarize_operand(group, measured, subject=k, metric=ep, stage=st,
                                                    condition=ckey, unit=canon_unit)
                        summaries[k] = summary
                        evidence_summary[(st, ckey, ep, k)] = summary
                converted = {k: summary["value"] for k, summary in summaries.items()} if summaries else None
                if converted:
                    for k, summary in summaries.items():
                        if k != "WT":
                            summary["reference"] = {"subject": "WT", "value": converted["WT"], "unit": canon_unit}
                            summary["directions"] = sorted({
                                "above" if v > converted["WT"] else "below" if v < converted["WT"] else "equal"
                                for i in range(len(observations[k])) for v in [values[f"{k}:{i}"]]
                            })
                raw_units_map = {k: group[0]["unit"] if len(group) == 1 else [r["unit"] for r in group]
                                 for k, group in observations.items()}
                if converted is None:
                    entry = {
                        "stage": st,
                        "condition_key": ckey,
                        "endpoint": ep,
                        "matches_target_stage": st == target_stage,
                        "unit": canon_unit,
                        "unit_verified": False,
                        "unit_status": "incompatible_units",
                        "unit_error": unit_err,
                        "raw_units_by_variant": raw_units_map,
                        "epsilon": None,
                        "epistasis_class": "incompatible_units",
                        "beats_best_single": None,
                    }
                else:
                    direction = ENDPOINT_DIRECTION.get(ep, "higher_is_better")
                    res = _eval_quad_metric(
                        converted["WT"], converted[a_id], converted[b_id], converted[ab_id],
                        direction=direction,
                        unit=canon_unit,
                        tol=0.05 * max(abs(converted["WT"]), 1e-6),
                    )
                    entry = {
                        "stage": st,
                        "condition_key": ckey,
                        "endpoint": ep,
                        "matches_target_stage": st == target_stage,
                        "unit_verified": unit_verified,
                        "unit_status": "canonicalized" if unit_verified else "unverified_missing_unit",
                        "raw_units_by_variant": raw_units_map,
                        **res,
                    }
                entry["observations_by_variant"] = observations
                entry["replicate_aggregation"] = "arithmetic_mean_of_distinct_located_rows_and_unlocated_records"
                entry["operand_statistics"] = summaries
                exp_epi_by_stage.append(entry)
                if st == target_stage:
                    target_entries.append(entry)

        coupled_beats = coupled_epi[coupled_name]["beats_best_single"]
        coupled_neg_clash = (
            coupled_epi[coupled_name]["epistasis_class"] == "negative_epistasis"
            or coupled_epi[coupled_name]["both_singles_favorable_but_ab_degraded"]
        )
        act_kcat_beats = [
            ep_d["kcat"]["beats_best_single"]
            for ep_d in model_activity_epi.values()
            if "kcat" in ep_d
        ]
        act_kcat_neg = any(
            ep_d["kcat"]["epistasis_class"] == "negative_epistasis"
            for ep_d in model_activity_epi.values()
            if "kcat" in ep_d
        )

        target_exp_status, target_exp_beats, target_exp_class, synergy_blocked, adjudication = _aggregate_target_experimental(
            target_entries,
            coupled_neg_clash=coupled_neg_clash,
            coupled_beats=coupled_beats,
        )

        weighting_notes = sorted({(subject, stats["judgment_note"]) for entry in target_entries
                                for subject, stats in entry.get("operand_statistics", {}).items()
                                if stats.get("judgment_note")})
        quad_analyses.append({
            "group_id": g["group_id"],
            "wt_id": "WT",
            "single_a_id": a_id,
            "single_b_id": b_id,
            "combined_id": ab_id,
            "combined_canonical_id": g["combined_canonical_id"],
            "min_pair_distance_angstrom": g.get("min_pair_distance_angstrom"),
            "spatial_proximity_class": g.get("spatial_proximity_class"),
            "coupled_stability_epistasis": coupled_epi,
            "activity_models_epistasis": model_activity_epi,
            "single_site_stability_references": single_site_refs,
            "experimental_epistasis": exp_epi_by_stage,
            "summary": {
                **({"measurement_identity_notes": dict(weighting_notes)} if weighting_notes else {}),
                "coupled_stability_beats_best_single": coupled_beats,
                "coupled_stability_epistasis_class": coupled_epi[coupled_name]["epistasis_class"],
                "activity_kcat_beats_best_single_votes": f"{sum(act_kcat_beats)}/{len(act_kcat_beats)}",
                "any_activity_kcat_negative_epistasis": act_kcat_neg,
                "experimental_target_stage_status": target_exp_status,
                "experimental_beats_best_single": target_exp_beats,
                "experimental_epistasis_class": target_exp_class,
                "experimental_target_condition_count": len(target_entries),
                "experimental_outcomes_by_condition": {
                    f"{e['condition_key']}:{e['endpoint']}": {
                        "epistasis_class": e["epistasis_class"],
                        "beats_best_single": e["beats_best_single"],
                        "epsilon": e["epsilon"],
                        "unit": e["unit"],
                    }
                    for e in target_entries
                },
                "synergistic_claim_blocked": synergy_blocked,
                "adjudication": adjudication,
            },
        })

    variant_rows: list[dict[str, Any]] = []
    for v in panel["variants"]:
        vid = v["id"]
        variant_rows.append({
            "id": vid,
            "canonical_variant_id": v["canonical_variant_id"],
            "n_mutations": v["n_mutations"],
            "sequence_sha256": v["sequence_sha256"],
            "coupled_stability": {
                "method": coupled_name,
                "score": coupled_rows[vid]["score"],
                "rank": coupled_rows[vid]["rank"],
                "is_coupled_prediction": True,
            },
            "single_site_stability_references": {
                sname: {
                    "score": srows[vid].get("score"),
                    "model_scope_status": srows[vid].get("model_scope_status"),
                    "additive_reference_only": srows[vid].get("additive_reference_only"),
                }
                for sname, _, srows in single_site_models
            },
            "activity_log2_ratio_to_wt": {
                mname: mrows[vid]["log2_ratio_to_wt"]
                for mname, (_, mrows) in act_maps.items()
            },
            "observed_any_stage": vid in observed_any_ids,
            "observed_target_stage": vid in observed_target_ids,
        })

    first_act = act_docs[0][1]
    report = {
        "schema": "gx.enzyme_epistasis_review/4",
        "capability_version": "enzyme-epistasis-review@4",
        "parent_id": panel["parent_id"],
        "parent_sequence_sha256": panel["parent_sequence_sha256"],
        "panel_sha256": panel["panel_sha256"],
        "assay_sha256": first_act.get("assay_sha256"),
        "substrate_id": first_act.get("substrate_id"),
        "substrate_name": first_act.get("substrate_name"),
        "substrate_smiles": first_act.get("substrate_smiles"),
        "temperature_c": first_act.get("temperature_c"),
        "ph": first_act.get("ph"),
        "duration_minutes": first_act.get("duration_minutes"),
        "target_stage": target_stage,
        "n_variants": len(panel["variants"]),
        "n_single_variants": panel["n_single_variants"],
        "n_multi_variants": panel["n_multi_variants"],
        "n_epistasis_quads": len(quad_analyses),
        "n_observed_variants": len(observed_any_ids),
        "n_target_observed_variants": len(observed_target_ids),
        "n_observed_zero_variants": len(observed_zero_ids),
        "observed_zero_ids": sorted(observed_zero_ids),
        "target_endpoint_evaluation": {
            "target_stage": target_stage,
            "n_target_paired_variants": len(observed_target_ids),
            "status": "ASSESSED" if observed_target_ids else "UNASSESSED",
            "reason_code": "paired_target_stage_observed" if observed_target_ids else "time_stage_unverified",
        },
        "stage_record_counts": {st: len(recs) for st, recs in stage_buckets.items()},
        "conditioned_on_by_method": {
            mname: mdoc["conditioned_on"] if isinstance(mdoc.get("conditioned_on"), list) else "unknown"
            for mname, (mdoc, _) in act_maps.items()
        },
        "training_overlap_by_method": {
            mname: {
                "status": "unaudited_arbitrary_parent",
                "recorded_note": (mdoc.get("metadata") or {}).get("training_overlap"),
                "supports_prospective_holdout": False,
            }
            for mname, (mdoc, _) in act_maps.items()
        },
        "evidence_summary": [evidence_summary[k] for k in sorted(evidence_summary)],
        "epistasis_quads": quad_analyses,
        "rows": variant_rows,
    }
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "report.json").write_text(json.dumps(report, indent=2, allow_nan=False) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
