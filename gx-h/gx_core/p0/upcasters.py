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
# The lineage of an output: reading 2 follows the inputs its job sealed for it, and the completion records that
# version. A completion that recorded none keeps reading 1, the inputs admitted under five port names.
LINEAGE_READING, UNRECORDED_LINEAGE_READING = 2, 1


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


def edge_by_value(source, occurrences):
    """Where an input came from among the inputs of its node, when only the artifact it names is known.

    This is how a request was read before requests recorded their input edges, and how a binding is read whose
    method names its inputs without their positions. One input of the node with that artifact is the edge. Several
    leave the edge unknown, with each of them listed. None means the artifact was referred to directly.
    """
    candidates = [edge for edge in occurrences if edge["source_artifact_ref"] == source]
    if len(candidates) == 1:
        return candidates[0]
    if candidates:
        return {"source_artifact_ref": source, "consumption_path": "unknown",
                "candidate_input_indices": [item["input_index"] for item in candidates],
                "candidate_input_edges": candidates}
    return {"source_artifact_ref": source, "consumption_path": "direct_artifact_ref"}


def unrecorded_input_edges(entries, occurrences):
    """A request compiled before requests recorded their input edges: one edge for each entry of its input manifest."""
    return [dict(edge_by_value(entry["artifact_ref"], occurrences), role=entry["role"],
                 artifact_ref=entry["artifact_ref"]) for entry in entries]


def recorded_input_edges(binding):
    """The input edges a request recorded.

    A subscriber to an earlier acquisition that was compiled before requests kept the manifest they had asked for
    recorded the page of the original execution as the artifact of its edge. The acquisition receipt pins both
    pages, and the edge is read with the page that was asked for.
    """
    paper = binding.get("publication_receipt")
    if not paper or "requested_input_manifest_ref" in binding:
        return binding["input_edges"]
    return [dict(edge, artifact_ref=paper["requested_candidates_ref"])
            if edge.get("artifact_ref") == paper["candidates_ref"]
            and edge.get("source_artifact_ref") == paper["requested_candidates_ref"] else edge
            for edge in binding["input_edges"]]


def unrecorded_port_uses(edges, resolve):
    """Edges recorded before the use of their port was recorded with them: `resolve` answers for the port's role."""
    read = []
    for edge in edges:
        if "port_purpose" not in edge:
            purpose, governed = resolve(edge["role"])
            edge = dict(edge, port_purpose=purpose, governed_port=governed)
        read.append(edge)
    return read


def handed_in_role(observation):
    """The role of an observation handed to the table builder, and the origin of its object.

    One that states neither is read as the evaluation of a de novo candidate, which is how the builder has always
    taken it. An observation of a published row does not come this way: its role is decided when its job settles.
    """
    return {"eval_role": str(observation.get("eval_role") or "candidate_eval"),
            "origin_kind": str(observation.get("origin_kind") or "de_novo")}


def unrecorded_lineage_inputs(inputs_by_role):
    """Lineage reading 1: the inputs a job admitted under five port names, whatever its outputs were made from."""
    return [inputs_by_role[role] for role in ("parent_cohort", "sequence_cohort", "structure", "backbone", "input_structure")
            if role in inputs_by_role]


def unrecorded_lineage_parent(capability):
    """Lineage reading 1: whether the producer of an input is followed. A target preparation is not."""
    return not str(capability).startswith("macrocycle-target-prep")


def unrecorded_forwarding(output, record):
    """What settlement sealed about a coordinate output's forwarding, or, for one settled before that was sealed and
    for one without a completion, what `record()` decides now: the same function settlement runs."""
    sealed = (output or {}).get("forwarding")
    return sealed if sealed is not None else record()


def unrecorded_score_units(port):
    """An output published before it recorded its metric scales: the unit declared at exactly that pointer."""
    return {(metric, spec["pointer"]): spec.get("source_unit", spec["unit"])
            for metric, spec in (port.get("metric_specs") or {}).items() if "pointer" in spec}


def unrecorded_claim_assessments(recorded, replay, outputs_readable):
    """The claim rows of a job that settled before its settlement recorded rows bound to their claims.

    `replay` assesses the job's sealed outputs with the present evaluator. Its rows stay in memory and are never
    written. A settlement that recorded no rows is replayed; one whose rows lack their claim binding is replayed when
    `outputs_readable` says its outputs can be read. Rows recorded with their binding stand as recorded.
    """
    if recorded is None or (outputs_readable() and any("claim_binding_id" not in row for row in recorded)):
        return replay()
    return recorded


def unrecorded_claim_bindings(admission, bind):
    """An admission frozen before admissions recorded which input owns each claim: `bind` freezes that now."""
    contract = admission.get("science_contract") or {}
    if "claim_bindings" in contract or not contract.get("required_claims"):
        return admission
    return bind(admission)


def unrecorded_evidence_origin(ref, job, origin, provenance, *, transferred_from, gate_parent_published, admitted,
                               history_complete):
    """The evidence origin of a publication recorded before publications recorded one.

    Asked in the order the host has always asked, each lookup only when the ones before it did not answer: a recorded
    transfer of these bytes (`transferred_from` gives the parents it names), a parent cohort the consumption gate
    sliced, a transform's parents, the job that produced it, and admission among the run's inputs. When none answers,
    the origin stays unrecorded.
    """
    if parents := transferred_from():
        return {"kind": "DERIVED_SAME_SOURCE", "parents": parents, "activity_id": ref}
    parent = provenance.get("parent_cohort_artifact_ref")
    if parent and gate_parent_published(parent):
        return {"kind": "DERIVED_SAME_SOURCE", "parents": [parent], "activity_id": ref}
    if provenance.get("transform_id") and provenance.get("parent_artifact_refs"):
        return {"kind": "DERIVED_SAME_SOURCE", "parents": provenance["parent_artifact_refs"],
                "activity_id": provenance["transform_id"]}
    if job and origin == "JOB_OUTPUT":
        return {"kind": "DERIVED_NEW_EVALUATION", "activity_id": job, "history_complete": True}
    if admitted():
        return {"kind": "PRIMARY_ACQUIRED", "activity_id": ref, "history_complete": history_complete}
    return {}


def unrecorded_slice_members(fact, publisher, provenance, rebuild):
    """The origin of a slice the consumption gate published before slices recorded the members it selected.

    Such an origin names no selected members, and no receipt groups or an empty one: projections of that time looked
    the groups up under the derived purpose. When the slice's parent cohort is among its parents, `rebuild` reads the
    members from the receipts the gate held when it published the slice. `provenance` is read only then.
    """
    if publisher != "gx_consumption_gate" or "selected_members" in fact or (
            "member_source_groups" in fact and [] not in fact["member_source_groups"]):
        return fact
    details = provenance()
    if details.get("parent_cohort_artifact_ref") not in fact.get("parents", ()):
        return fact
    return {**fact, **rebuild(details)}


def unsplit_stage_cohorts(review):
    """Stage cohorts written by glycosidase-activity-review @3 to @5, before observed and paired counts were split.

    Those workers counted every observed variant as paired, and kept a log2 ratio for each, None without a WT value.
    Each cohort is read with the counts @6 writes, from what it recorded: the old count is the observed count, and
    the observed variants are paired only when the cohort has a WT value.
    """
    cohorts = review.get("stage_cohorts")
    if not isinstance(cohorts, list):
        return review
    read = []
    for cohort in cohorts:
        if isinstance(cohort, dict) and "n_paired" in cohort and "n_observed" not in cohort:
            ratios = (cohort.get("observed_log2_ratio_to_wt") or {}) if cohort.get("wt") is not None else {}
            cohort = dict(cohort, n_observed=cohort["n_paired"], n_paired=len(ratios),
                          n_log2_effects=sum(v is not None for v in ratios.values()),
                          observed_log2_ratio_to_wt=ratios)
        read.append(cohort)
    return dict(review, stage_cohorts=read)
