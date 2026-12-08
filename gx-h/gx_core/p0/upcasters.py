"""Readings of older documents and records, applied once where they are read. Nothing is written back.

Each reading is fixed under its version and a published version is never edited. A changed reading is added as
the next version, so that both can be asked for and compared.
"""

_CRITERIA = ("gx.evaluation_criteria/1", "gx.evaluation_criteria/2", "gx.evaluation_criteria/3")
_COHORTS = ("gx.candidate_cohort/1", "gx.candidate_cohort/2", "gx.candidate_cohort/3", "gx.candidate_cohort/4")
_UNITS_1 = {"iptm": "1", "ptm": "1", "pae": "angstrom", "ipae": "angstrom", "mean_ipae_angstrom": "angstrom"}
_UNITS_2 = {**_UNITS_1, "binder_mean_plddt": "1", "binder_backbone_rmsd_angstrom": "angstrom"}
# The unit of a confidence-gate threshold or of a cohort score that states none: reading -> schema -> metric -> unit.
# Reading 1 is the one table that answered for both until 2026-12-08. Reading 2 adds two gate names for criteria
# /1 and /2, whose gates have no unit field. A /3 gate states its own unit, so its reading is unchanged.
DEFAULT_UNITS = {1: dict.fromkeys((*_CRITERIA, *_COHORTS), _UNITS_1)}
DEFAULT_UNITS[2] = {**DEFAULT_UNITS[1], "gx.evaluation_criteria/1": _UNITS_2, "gx.evaluation_criteria/2": _UNITS_2}
# Criteria frozen today are read with GATE_READING, and the admission records that version beside the gates.
# Gates that no admission recorded keep the reading they have always been answered with.
GATE_READING, UNRECORDED_GATE_READING = 2, 1


def confidence_gates(criteria, reading):
    """The criteria's confidence gates, each with the unit of its threshold under one reading version."""
    schema = criteria.get("schema")
    gates = []
    for gate in criteria.get("confidence_gates") or ():
        if isinstance(gate, dict) and isinstance(gate.get("metric"), str):
            stated = gate.get("unit") if schema == "gx.evaluation_criteria/3" else None
            gate = dict(gate, unit=stated or DEFAULT_UNITS[reading].get(schema, {}).get(gate["metric"].casefold()))
        gates.append(gate)
    return gates


def cohort_score_unit(schema, metric):
    """The unit of a cohort score that neither states one nor has one declared by its method."""
    return DEFAULT_UNITS[1].get(schema, {}).get(metric.casefold())


def unrecorded_score_units(port):
    """An output published before it recorded its metric scales: the unit declared at exactly that pointer."""
    return {(metric, spec["pointer"]): spec.get("source_unit", spec["unit"])
            for metric, spec in (port.get("metric_specs") or {}).items() if "pointer" in spec}
