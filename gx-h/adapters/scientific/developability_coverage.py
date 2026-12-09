"""Independent interface and developability (EC4) evidence, recognised by what a report declares."""

DIMENSION = "interface_developability_ec4"
REPORT_SCHEMAS = ("gx.eval_card_developability/1", "gx.eval_card_developability/2")
REPORT_KIND = "ec4_developability_report"


def report(kind, doc):
    """An artifact is EC4 evidence when its kind or its document's schema says so, whoever produced it."""
    return kind == REPORT_KIND or doc.get("schema") in REPORT_SCHEMAS


def coverage_row():
    """The run-level row that states EC4 coverage is missing, for a run without a versioned criteria document."""
    return {
        "candidate": "", "scope_type": "run", "affects_promotion": False, "required": False,
        "dimension": DIMENSION, "capability": "eval-macrocycle-interface-developability@1",
        "metric_id": "pyrosetta_cyclic_interface_and_spps_developability", "value": None,
        "unit": "", "operator": None, "threshold": None, "status": "UNASSESSED",
        "raw_display": "UNASSESSED", "note": "Independent EC4 evidence coverage for this run.",
    }
