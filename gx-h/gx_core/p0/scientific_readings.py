"""The two typed sides of a comparison, a reading and a criterion, each with its own scale.

JSON becomes these types where it enters: when an output is published, when criteria are frozen and when an
external measurement is read. The comparison itself is `scientific_units.assess_reading`.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, replace
from enum import StrEnum

from . import scientific_units, unit_vocabulary, upcasters


class MetricState(StrEnum):
    """The status a reading, a claim or a count is given against its criterion.

    The names are the vocabulary. The functions that decide a status return the plain strings, and statuses are
    compared as strings.
    """
    MET = "MET"
    UNMET = "UNMET"
    CONTRADICTED = "CONTRADICTED"
    UNASSESSED = "UNASSESSED"
    OBSERVED_NO_THRESHOLD = "OBSERVED_NO_THRESHOLD"


@dataclass(frozen=True)
class Scale:
    """How a quantity is expressed: the unit as written, the unit to compute with, and the quantity kind."""
    written: str | None = None
    unit: str | None = None
    kind: str | None = None

    @classmethod
    def stated(cls, unit, kind=None):
        """A unit that a document states for its own value is computed with as written."""
        return cls(unit, unit, kind)

    @classmethod
    def declared(cls, text, *, plugin=None, metric=None, kind=None, vocabulary=unit_vocabulary.VERSION):
        """A unit that a method declares for a metric is read through the unit vocabulary."""
        unit, known = unit_vocabulary.declared_scale(text, plugin=plugin, metric=metric, version=vocabulary)
        return cls(text, unit, kind or known)

    @classmethod
    def recorded(cls, record):
        return cls(record["unit"], record["comparison_unit"], record.get("quantity_kind"))

    def record(self):
        return {"unit": self.written, "comparison_unit": self.unit,
                **({"quantity_kind": self.kind} if self.kind else {})}


@dataclass(frozen=True)
class Reading:
    value: object
    scale: Scale = Scale()


@dataclass(frozen=True)
class Criterion:
    operator: str | None
    expected: object
    scale: Scale = Scale()

    @classmethod
    def frozen(cls, rule):
        """A frozen rule: an expected value or a threshold, in the unit and kind the rule states."""
        return cls(rule.get("operator", "==" if "expected" in rule else None),
                   rule.get("expected", rule.get("threshold")),
                   Scale.stated(rule.get("unit"), rule.get("quantity_kind")))


def frozen_criteria(doc, *, ref=None, sha=None):
    """A criteria document as the host reads it, each threshold under any of the spellings it has been given."""
    from .molecule_adjudication import SCOPED
    dims = doc.get("dimensions") if isinstance(doc.get("dimensions"), dict) else {}
    pose = dims.get("pose_preservation") or dims.get("pose") or {}
    pose_max = None
    if isinstance(pose, dict):
        for key in ("max_pose_rmsd_angstrom", "max_rmsd_angstrom", "max_ligand_rmsd_angstrom", "rmsd_max_angstrom"):
            if isinstance(pose.get(key), (int, float)):
                pose_max = float(pose[key])
                break
    site = dims.get("site_contact") or dims.get("site") or {}
    min_hs = None
    contact_cutoff = 4.0
    if isinstance(site, dict):
        for key in ("min_hotspot_hits", "min_hotspot_contacts", "min_hotspots_hit", "min_contacts"):
            if isinstance(site.get(key), (int, float)):
                min_hs = int(site[key])
                break
        if isinstance(site.get("contact_cutoff_angstrom"), (int, float)):
            contact_cutoff = float(site["contact_cutoff_angstrom"])
    geom = dims.get("geometry") or {}
    bond_range = None
    min_clash = 2.0
    if isinstance(geom, dict):
        br = geom.get("bond_range_angstrom")
        if isinstance(br, list) and len(br) == 2 and all(isinstance(x, (int, float)) for x in br):
            bond_range = [float(br[0]), float(br[1])]
        if isinstance(geom.get("min_clash_angstrom"), (int, float)):
            min_clash = float(geom["min_clash_angstrom"])
    cons = dims.get("inter_model_consensus") or {}
    max_inter_model = None
    raw_im = cons.get("max_inter_model_rmsd_angstrom") if isinstance(cons, dict) else None
    if type(raw_im) in (int, float) and math.isfinite(raw_im) and raw_im >= 0:
        max_inter_model = float(raw_im)
    direct_required = (isinstance(cons, dict) and cons.get("required") is True
                       and max_inter_model is not None and max_inter_model > 0)
    min_indep = None
    formal_consensus = isinstance(cons, dict) and ("min_independent_families" in cons or "required" in cons)
    for raw_mi in (
        cons.get("min_independent_families") if isinstance(cons, dict) else None,
        doc.get("min_independent_architectures"),
        doc.get("required_independent_models"),
        cons.get("min_independent_architectures") if isinstance(cons, dict) else None,
        (dims.get("orthogonality") or {}).get("min_independent_architectures") if isinstance(dims.get("orthogonality"), dict) else None,
    ):
        if isinstance(raw_mi, int) and not isinstance(raw_mi, bool) and raw_mi >= 1:
            min_indep = raw_mi
            break
    task_mode = str(doc.get("task_mode") or "").strip().lower() or None
    if min_indep is None and task_mode in ("single_model", "single_model_exploratory", "exploratory_single_model"):
        min_indep = 1
    if formal_consensus and min_indep is None:
        min_indep = 2
    return {
        "schema": doc.get("schema"),
        "source_ref": ref,
        "criteria_sha256": sha,
        "target_spec_sha256": doc.get("target_spec_sha256"),
        "pose_rmsd_max_angstrom": pose_max,
        **({"pose_required": False} if isinstance(dims.get("pose_preservation"), dict)
           and dims["pose_preservation"].get("required") is False else {}),
        "min_hotspot_hits": min_hs,
        "min_hotspot_contacts": min_hs,
        "contact_cutoff_angstrom": contact_cutoff,
        "bond_range_angstrom": bond_range,
        "min_clash_angstrom": min_clash,
        "max_inter_model_rmsd_angstrom": max_inter_model,
        **({"direct_rmsd_required": True} if direct_required else {}),
        "min_independent_architectures": min_indep,
        **({"min_independent_families": min_indep, "consensus_required": cons.get("required", True)}
           if formal_consensus else {}),
        "task_mode": task_mode,
        "applicable_scope": doc.get("applicable_scope"),
        "criteria_unresolved": False,
        "confidence_gates": doc.get("confidence_gates") or [],
        "raw_dimensions": dims,
        **({"divergence_adjudication_policy": SCOPED}
           if doc.get("divergence_adjudication_policy") == SCOPED else {}),
    }


def assess(reading, criterion):
    """MET, UNMET or UNASSESSED for one reading against one criterion, each side with its unit and kind."""
    return scientific_units.assess_reading(
        reading.value, {"operator": criterion.operator, "threshold": criterion.expected,
                        "unit": criterion.scale.unit, "quantity_kind": criterion.scale.kind},
        unit=reading.scale.unit, quantity_kind=reading.scale.kind)


def provider(admission):
    """(id, version) of the plugin whose method the job ran, where the admission records that grant."""
    grant = admission.get("module_capability") or admission.get("goal_capability") or {}
    plugin = grant.get("plugin")
    return (plugin["id"], plugin["version"]) if plugin else None


def published_scales(port, plugin, vocabulary=unit_vocabulary.VERSION):
    """What an output records when it is published: the scale its method declared for each metric."""
    def record(metric, spec, field):
        return Scale.declared(spec[field], plugin=plugin, metric=metric, kind=spec.get("quantity_kind"),
                              vocabulary=vocabulary).record()

    return {"vocabulary": vocabulary,
            "metrics": {metric: {**record(metric, spec, "unit"),
                                 **({"source": record(metric, spec, "source_unit")} if "source_unit" in spec else {})}
                        for metric, spec in port["metric_specs"].items()}}


def document_scales(admission, output, vocabulary=None):
    """(metric, pointer) -> Scale or None, for values read directly from one published output document.

    The recorded scale of a metric holds for every reading of that metric in the document. An output published
    before it recorded its scales is read as it was then, unless the caller names a unit vocabulary version.
    A document with no record of its publication has an unknown scale for each metric its job's method declared.
    """
    raw_ports = admission.get("output_declarations") if isinstance(admission, dict) else ()
    ports = [p for p in (raw_ports if isinstance(raw_ports, (list, tuple)) else ()) if isinstance(p, dict)]
    if not output:
        declared = {metric for port in ports
                    for metric in (port.get("metric_specs") if isinstance(port.get("metric_specs"), dict) else ())}
        return lambda metric, pointer: Scale() if metric in declared else None
    recorded = output.get("metric_scales")
    if recorded is None:
        port = next((p for p in ports
                     if p.get("name") == output.get("declaration_name")), {})
        if vocabulary is None or not port.get("metric_specs"):
            units = upcasters.unrecorded_score_units(port)
            return lambda metric, pointer: Scale.stated(units[metric, pointer]) if (metric, pointer) in units else None
        recorded = published_scales(port, provider(admission), vocabulary)
    scales = {metric: Scale.recorded(entry.get("source", entry)) for metric, entry in recorded["metrics"].items()}
    return lambda metric, pointer: scales.get(metric)


def cohort_score_scale(score, metric, declared, schema):
    """What the score states for itself, else what its method declared, else the cohort schema's own scale.

    A score that states the very string its method declared is that declared reading, with its unit and kind.
    """
    kind = score.get("quantity_kind")
    if score.get("unit") and not (declared and declared.written == score["unit"]):
        return Scale.stated(score["unit"], kind)
    if declared:
        return replace(declared, kind=kind or declared.kind)
    return Scale.stated(upcasters.cohort_score_unit(schema, metric), kind)
