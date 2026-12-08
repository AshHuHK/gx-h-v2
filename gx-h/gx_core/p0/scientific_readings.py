"""The two typed sides of a comparison, a reading and a criterion, each with its own scale.

JSON becomes these types where it enters: when an output is published, when criteria are frozen and when an
external measurement is read. The comparison itself is `scientific_units.assess_reading`.
"""
from __future__ import annotations

from dataclasses import dataclass, replace

from . import scientific_units, unit_vocabulary, upcasters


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
    if not output:
        declared = {metric for port in admission.get("output_declarations", ())
                    for metric in port.get("metric_specs") or ()}
        return lambda metric, pointer: Scale() if metric in declared else None
    recorded = output.get("metric_scales")
    if recorded is None:
        port = next((p for p in admission.get("output_declarations", ())
                     if p["name"] == output.get("declaration_name")), {})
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
