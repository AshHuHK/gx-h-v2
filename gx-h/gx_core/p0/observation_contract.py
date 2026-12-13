"""Resolve a pinned method's observation definition. Authorization and source binding belong to the graph."""
from collections.abc import Mapping
from copy import deepcopy

from ..capabilities import manifest as capabilities
from . import scientific_units, v621_metrics, v621_policy
from .scientific_readings import Scale


SCOPE_RULE = "gx.observation-scope/1"


def scope_pin(conn, run_id):
    """The consumer pins its admissibility rule separately from the observable's identity."""
    if v621_policy.science_execution(conn, run_id):
        return {"scope_rule": SCOPE_RULE}
    return {}


def scope_issue(spec, parameters, observed, *supplements):
    """Compare independently sourced values before any display-oriented merging."""
    if not spec.get("conditions"):
        return None
    issue = None
    for key, expected in condition_values(spec, parameters).items():
        if not v621_metrics.valid_condition_value(expected):
            issue = "observation_unverified"
            continue
        # A sealed parameter can define the measurement without an output selector.
        # A supplement cannot substitute for a declared but absent measurement.
        if key in spec.get("scope", {}) and key not in observed:
            issue = "observation_unverified"
        for source in (observed, *supplements):
            if key in source:
                if source[key] is None:
                    issue = "observation_unverified"
                elif not scientific_units.same_value(expected, source[key]):
                    return "observation_scope_conflict"
    return issue


def _missing(descriptor):
    if not isinstance(descriptor, Mapping):
        return "contract"
    for key in ("observable", "kind", "unit"):
        value = descriptor.get(key)
        if not isinstance(value, str) or not value.strip():
            return key
    if not v621_metrics.OBSERVABLE.fullmatch(descriptor["observable"]):
        return "observable"
    if scientific_units.unit_spec(descriptor["unit"], descriptor["kind"]) is None:
        return "unit"
    conditions = descriptor.get("conditions")
    if not isinstance(conditions, dict) or any(
            not isinstance(k, str) or not v621_metrics.NAME.fullmatch(k)
            or not v621_metrics.valid_condition_value(v) for k, v in conditions.items()):
        return "conditions"
    return None


def condition_values(spec, effective):
    return {key: (source["const"] if "const" in source else effective.get(source["param"]))
            for key, source in spec["conditions"].items()}


def describe(manifest, parameters, *, plugin=None):
    """Return the unique metric's resolved definition, never infer a selector or a missing condition."""
    if not isinstance(manifest, Mapping) or not isinstance(parameters, Mapping):
        return None
    outputs = manifest.get("outputs")
    if not isinstance(outputs, list) or any(not isinstance(o, dict) for o in outputs):
        return None
    endpoints = [o for o in outputs if "metric_specs" in o]
    if len(endpoints) != 1:
        return None
    output, = endpoints
    specs = output["metric_specs"]
    name, roles = output.get("name"), output.get("source_roles")
    if (not isinstance(name, str) or not capabilities.OUTPUT_NAME.fullmatch(name)
            or sum(o.get("name") == name for o in outputs) != 1
            or not isinstance(roles, list) or not roles
            or any(not isinstance(role, str) or not role.strip() for role in roles)
            or len(set(roles)) != len(roles) or not isinstance(specs, dict) or len(specs) != 1):
        return None
    metric, = specs
    spec = specs[metric]
    if not isinstance(spec, dict) or "conditions" not in spec or "observable" not in spec:
        return None
    try:
        names = capabilities.parameter_names(manifest)
        if v621_metrics.definition_errors(specs, parameter_names=names):
            return None
        effective = capabilities.effective_parameters(manifest, parameters)
        scale = Scale.declared(spec["unit"], plugin=plugin, metric=metric, kind=spec.get("quantity_kind"))
    except (KeyError, TypeError):
        return None
    conditions = condition_values(spec, effective)
    descriptor = dict(output_name=name, metric_id=metric, observable=spec["observable"],
                      unit=scale.unit, kind=scale.kind, conditions=conditions,
                      scope=spec.get("scope", {}), source_roles=roles)
    return None if _missing(descriptor) else deepcopy(descriptor)


def compare(left, right):
    """Compare definitions only. Local metric names, field selectors and solver options may differ."""
    if missing := _missing(left) or _missing(right):
        return "unknown", missing
    for key in ("observable", "kind", "unit", "conditions"):
        if not scientific_units.same_value(left[key], right[key]):
            return "incompatible", key
    return "equivalent", None
