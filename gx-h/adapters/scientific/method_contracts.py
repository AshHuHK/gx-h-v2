"""Versioned scientific contributions for already sealed worker packages."""
from __future__ import annotations

import hashlib
import json
import math
from typing import Any

from . import enzyme_claims
from .cohort_identity import _least_rotation, canonical_member

CLOSURE = "gx.head_tail_distance/2"
MEMBER_ENTITY = "gx.member_entity/1"
CLOSURE_OBSERVATION = "gx.head_tail_distance/4"
CONSENSUS_READER = "eval-macrocycle-orthogonal-consensus@3"
CONSENSUS_VIEW = "gx.consensus_cohort_input/1"
COFOLD_RELEASES = {
    f"{method}@{version}"
    for method, versions in (
        ("af2-macrocycle-cofold-eval", range(1, 5)),
        ("macrocycle-boltz2-cofold-eval", range(1, 8)),
        ("protenix-20250630-macrocycle-cofold-eval", range(1, 6)),
    ) for version in versions
}


def compatible_contract(capability):
    if capability in {f"macrocycle-closure-check@{v}" for v in (1, 2, 3, 4)}:
        # These released workers calibrate the fixed deposited controls separately
        # from the assessment of the submitted structure and its declared target.
        return {"version": "gx.closure.control-inputs/1", "claim_dependencies": {"candidate-cohort.json": {
            "calibration": {"activity_output": True, "metrics": ["controls_passed"]},
            "assessment": {"required_roles": ["structure", "target_spec"], "metrics": ["closed_candidates"]},
        }}}
    if capability == CONSENSUS_READER:
        return {"version": CONSENSUS_VIEW, "input_views": {"primary_cohort": CONSENSUS_VIEW,
                                                           "secondary_cohort": CONSENSUS_VIEW}}
    if capability in COFOLD_RELEASES:
        return {"version": CLOSURE, "criteria_role": "evaluation_criteria", "target_role": "target_spec",
                "coordinate_metric": "frozen_closure_bond_angstrom"}
    return enzyme_claims.science_contract(capability)


def bound_compatible_contract(capability, manifest, roles, read_input):
    """A static contract can be bound from a partial manifest without output declarations."""
    return compatible_contract(capability) or enzyme_claims.bound_epistasis_contract(
        manifest["outputs"], roles, read_input)


def historical_claim_declarations(admission, contract, output_name, existing_keys, read_input):
    """Return only declarations to bind after the original sealed claims have been checked."""
    version = contract.get("version")
    if version == "gx.glycosidase.review-claims/1":
        # With no recorded contract the caller already used this exact static lookup.
        if admission.get("science_contract") is None:
            return {}
        cap = admission["capability"]
        current = compatible_contract(f"{cap['id']}@{cap['version']}")
        additions = current.get("claim_dependencies", {}).get(output_name, {})
        return {key: value for key, value in additions.items() if key not in existing_keys}
    if version == "gx.epistasis.review-claims/1" or (not contract and "science_contract" not in admission):
        # A more precise declaration derived from sealed inputs may replace a coarse one.
        pins = {item["role"]: item for item in admission["inputs"]}
        recovered = enzyme_claims.bound_epistasis_contract(
            admission.get("output_declarations", ()), pins, lambda role: read_input(pins[role]))
        return recovered.get("claim_dependencies", {}).get(output_name, {})
    return {}


def metric_scope_sources(admission, output_name):
    """Old admissions can recover this projection from the exact version of the bound worker."""
    contract = admission.get("science_contract")
    if contract == {}:
        return {}
    scopes = contract.get("metric_scopes") if isinstance(contract, dict) else None
    if scopes is None:
        cap = admission.get("capability")
        if not isinstance(cap, dict) or not cap.get("id") or not cap.get("version"):
            return {}
        scopes = compatible_contract(f"{cap['id']}@{cap['version']}").get("metric_scopes", {})
    if not isinstance(scopes, dict):
        return {}
    found = scopes.get(output_name)
    return found if isinstance(found, dict) else {}


def closure_window(criteria, chemistry=None):
    geometry = (criteria.get("dimensions") or {}).get("geometry") or {}
    topology = geometry.get("chemistry") or chemistry
    if isinstance(topology, dict):
        topology = topology.get("kind")
    bounds = geometry.get("bond_range_angstrom")
    if (geometry.get("required") is False or geometry.get("closure_required") is False
            or topology != "head_to_tail_amide" or not isinstance(bounds, (list, tuple)) or len(bounds) != 2
            or not all(type(x) in (int, float) and math.isfinite(x) for x in bounds) or not 0 < bounds[0] <= bounds[1]):
        return None
    return list(bounds)


def model_diagnostic_window(capability: str, frozen_bond_range: list[float] | None) -> dict[str, Any]:
    cap_low = (capability or "").lower()
    diag: dict[str, Any] = {"diagnostic_only": True, "cannot_override_frozen_criteria": True}
    if "af2-macrocycle" in cap_low or "colabdesign" in cap_low:
        diag["closure_bond_diagnostic_angstrom"] = [1.15, 1.80]
        diag["note"] = "AF2 cyclic-offset raw closure bond tolerance is diagnostic only; formal pass obeys frozen criteria."
    elif "boltz2" in cap_low or "protenix" in cap_low or "af3" in cap_low:
        diag["closure_bond_diagnostic_angstrom"] = [1.20, 1.60]
        diag["note"] = "Co-folder relaxation diagnostic tolerance; formal pass obeys frozen criteria."
    return {
        "frozen_criteria_window": {
            "bond_range_angstrom": frozen_bond_range,
        },
        "model_diagnostic_window": diag,
    }


def simple_monomers(sequence):
    return [{"symbol": symbol, "stereochemistry": "achiral" if symbol == "G" else "L"} for symbol in sequence]


def entity_key(candidate, chemistry, fallback, declared=None):
    """Map the v2 simple amide ring onto its released head_tail key only for identical typed members."""
    member = candidate.get("member")
    sequence = candidate.get("sequence") or ""
    typed_key = None
    if member is not None:
        try:
            digest, normalized = canonical_member(member)
        except ValueError:
            return None
        if sequence and [m["symbol"] for m in member["monomers"]] != list(sequence):
            return None
        typed_key = "typed_ring:" + digest
    if chemistry != "head_to_tail_amide" or not sequence or not set(sequence) <= set("ACDEFGHIKLMNPQRSTVWY"):
        return typed_key or declared or fallback
    descriptor = {"monomers": simple_monomers(sequence), "closure": {"kind": "head_tail", "bond_class": "amide"}}
    simple_digest, canonical = canonical_member(descriptor)
    legacy = "head_tail:" + "".join(m["symbol"] for m in canonical["monomers"])
    if typed_key and normalized != canonical:
        return typed_key
    if declared in (None, legacy, "typed_ring:" + simple_digest):
        return legacy
    if str(declared).startswith(("head_tail:", "typed_ring:")):
        return None
    return typed_key or declared


_NUCLEIC_ALPHABETS = {
    "rna": frozenset("ACGU"),
    "dna": frozenset("ACGT"),
    "dna_rna_hybrid": frozenset("ACGTU"),
}


def member_entity_digest(candidate, *, polymer_type: str | None = None, cyclic: bool | None = None):
    """The SHA-256 of what a cohort member is made of, or None where that cannot be resolved from the member.

    `entity_key` resolves peptide identity, and is given no fallback and no declared key, so it can only answer
    with a form it canonicalised itself: a typed ring, or a head-to-tail ring under its least rotation, so a copy
    that rotates the ring keeps this digest. Whatever it cannot canonicalise has no digest at all — a sequence
    outside the twenty symbols, a member that disagrees with its sequence, a value that is not a sequence.
    A row without a digest is read together with every record of its key, so a rewrite can cost a member its
    isolation but never its refutation. The sequence is read as the verifier reads it, stripped and upper-cased.

    When settlement establishes a nucleic-acid polymer type from bound coordinates or a parent structure, identity
    uses the nucleic alphabet and the settled topology (directed linear when ``cyclic is False``, linear-time least
    rotation from ``cohort_identity._least_rotation`` when ``cyclic is True``, and ``None`` if topology evidence
    is insufficient — nucleic acid alone never implies linear).
    """
    raw_seq = candidate.get("sequence")
    if raw_seq is not None and not isinstance(raw_seq, str):
        return None
    sequence = str(raw_seq or "").strip().upper()
    ptype = (polymer_type or "").strip().lower()
    if ptype in _NUCLEIC_ALPHABETS:
        if not sequence or not set(sequence) <= _NUCLEIC_ALPHABETS[ptype] or cyclic is None:
            return None
        key = f"cyclic_{ptype}:{_least_rotation(sequence)}" if cyclic else f"linear_{ptype}:{sequence}"
        payload = json.dumps([MEMBER_ENTITY, key], ensure_ascii=False, separators=(",", ":"))
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()
    key = entity_key(dict(candidate, sequence=sequence), "head_to_tail_amide", None)
    if not key:
        return None
    payload = json.dumps([MEMBER_ENTITY, str(key)], ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def coordinate_binding(candidate, observed):
    """Bind the *measured* bond on the original chain; rotation changes its residue ordinals only."""
    source = observed["candidate"]
    target = candidate.get("sequence") or candidate.get("candidate_id")
    if not target or not source or len(source) != len(target):
        return None
    mapping = candidate.get("chain_mapping") or {}
    chains = (candidate.get("binder_chain"), mapping.get("binder_chain"), mapping.get("ligand_chain"))
    if any(chain and chain != observed.get("chain") for chain in chains):
        return None
    member = candidate.get("member")
    declared = candidate.get("canonical_entity_key") or (candidate.get("evaluation_lineage") or {}).get("canonical_entity_key")
    if entity_key(candidate, "head_to_tail_amide", target, declared) is None:
        return None
    if member is not None:
        # Compare the declared directed topology, bond class, modifications and stereochemistry
        # to the typed coordinate representation. An unsupported residue cannot prove a match.
        if not observed.get("simple_ring_endpoints"):
            return None
        observed_member = {"monomers": simple_monomers(source), "closure": {"kind": "head_tail"}}
        if isinstance(member, dict) and "bond_class" in (member.get("closure") or {}):
            observed_member["closure"]["bond_class"] = "amide"
        try:
            if canonical_member(member)[0] != canonical_member(observed_member)[0]:
                return None
            if [m["symbol"] for m in member["monomers"]] != list(target):
                return None
        except (TypeError, ValueError):
            return None
    if (candidate.get("chemical_identity") or {}).get("same_sequence_entity_collision"):
        return None
    if target == source:
        return 0
    if not observed.get("simple_ring_endpoints"):
        return None
    first = (target + target[:-1]).find(source)
    if first < 0 or (target + target[:-1]).find(source, first + 1) >= 0:
        return None
    return first


def closure_rule(intent, criteria):
    if "science_contract" in intent:
        contract = intent["science_contract"]
        binding = contract.get("claim_bindings", {}).get("frozen_closure_geometry")
        if binding and binding["reader"] != CLOSURE_OBSERVATION:
            return {}
        claims = contract.get("required_claims") or {}
        return claims.get("frozen_closure_geometry") or {}
    bounds = closure_window(criteria or {}, intent.get("chemistry"))
    return {"threshold": bounds, "operator": "in", "unit": "angstrom"} if bounds else {}


def apply_project_bond(closure, rule, window_angstrom):
    """Conjoin evidence about the resolved closing bond with its frozen physical window."""
    from gx_core.p0.scientific_readings import Criterion, Reading, Scale, assess
    values = closure.get("bond_length_candidates_angstrom", [closure.get("bond_length_angstrom")])
    measured, frozen = Scale.stated("angstrom", "length"), Criterion.frozen(rule)
    states = {assess(Reading(value, measured), frozen) for value in values}
    distance_status = states.pop() if len(states) == 1 else "UNASSESSED"
    refutations = [reason for reason, observed in (
        ("residual_oxt_present", closure.get("residual_oxt_present")),
        ("missing_required_struct_conn", closure.get("struct_conn_required") and closure.get("struct_conn_ok") is False),
    ) if observed]
    status = "UNMET" if refutations else distance_status
    if status == "MET" and closure.get("struct_conn_required") and closure.get("struct_conn_ok") is None:
        status = "UNASSESSED"
    if closure.get("model_readings"):
        for reading in closure["model_readings"].values():
            apply_project_bond(reading, rule, window_angstrom)
        states = {reading["project_bond_status"] for reading in closure["model_readings"].values()}
        status = states.pop() if len(states) == 1 else "UNASSESSED"
    in_range = None if distance_status == "UNASSESSED" and "bond_length_candidates_angstrom" in closure else distance_status == "MET"
    closure.update(project_bond_status=status, bond_length_in_range=in_range,
                   accepted_range_angstrom=window_angstrom, topology_refutations=refutations,
                   verdict={"MET": "PASS", "UNMET": "FAIL", "UNASSESSED": "UNASSESSED"}[status])


def observations(intent, structures, criteria, candidates=(), *, subjects=None):
    """Prepare using the rule actually supplied to the worker; diagnostic defaults are irrelevant."""
    consensus = ((criteria or {}).get("dimensions") or {}).get("inter_model_consensus") or {}
    direct_cutoff = consensus.get("max_inter_model_rmsd_angstrom")
    predicate = closure_rule(intent, criteria)
    if not predicate:
        return []
    pins = intent.get("input_pins") or {}
    rule, target = pins.get("evaluation_criteria") or {}, pins.get("target_spec") or {}
    if (not rule.get("artifact_ref") or not target.get("artifact_ref") or not rule.get("sha256")
            or rule.get("sha256") != intent.get("evaluation_criteria_sha256")
            or target.get("sha256") != intent.get("target_spec_sha256")):
        return []
    from gx_struct_math.parser import L_AA_3TO1
    fields = dict(evaluator=CLOSURE_OBSERVATION, metric_id="frozen_closure_bond_angstrom", chemistry="head_to_tail_amide",
        target_spec_sha256=target["sha256"], criteria_sha256=rule["sha256"],
        dependency_refs=sorted({rule["artifact_ref"], target["artifact_ref"]}),
        criteria_ref=rule["artifact_ref"], target_ref=target["artifact_ref"],
        direct_rmsd_threshold=(direct_cutoff if type(direct_cutoff) in (int, float)
                               and math.isfinite(direct_cutoff) and direct_cutoff > 0 else None),
        threshold=predicate.get("threshold"), threshold_unit=predicate.get("unit"),
        threshold_quantity_kind=predicate.get("quantity_kind"), operator=predicate.get("operator"),
        unit="angstrom", quantity_kind="length")
    if subjects is not None:
        binding = intent["science_contract"]["claim_bindings"]["frozen_closure_geometry"]
        fields.update(claim_binding_id=binding["binding_id"], scope_type=binding["scope_type"])
        candidates = [dict(subject, sequence=subject["candidate"], _binding_subject=subject,
                           _primary_declared_sha=subject["conformer_structure_sha256"]) for subject in subjects]
    items = []
    for index, structure in enumerate(structures):
        closure = structure.get("closure") or {}
        ligand = structure.get("ligand_summary") or {}
        if (structure.get("evaluated_role") != "candidate" or not structure.get("cyclic_required")
                or closure.get("chemistry") != "head_to_tail_amide" or structure.get("resolved_chemistry") != "head_to_tail_amide"
                or not structure.get("ligand_chain") or structure.get("structure_sha_mismatch")
                or not ligand.get("sequence")):
            continue
        if subjects is not None and "project_bond_status" not in closure:
            continue
        if "project_bond_status" not in closure:
            # Older receipts can contain an original measurement without the project assessment.
            closure = dict(closure)
            apply_project_bond(closure, predicate, closure.get("accepted_range_angstrom"))
        value = closure.get("bond_length_angstrom")
        if type(value) not in (int, float) or not math.isfinite(value):
            value = None
        endpoints = {key: closure.get(key) for key in ("endpoint_a", "endpoint_b")}
        components = ligand.get("comp_ids") or ()
        terminals = ligand.get("terminal_auth_seq_ids")
        ordered_endpoints = (all(endpoints.values()) and
                             (terminals is None or terminals == [v["auth_seq_id"] for v in endpoints.values()]))
        if all(v is not None and "index" in v for v in endpoints.values()):
            ordered_endpoints = [v["index"] for v in endpoints.values()] == [len(components) - 1, 0]
        simple = (ordered_endpoints and components and all(c in L_AA_3TO1 and c not in ("MSE", "SEC", "PYL") for c in components)
                  and endpoints["endpoint_a"].get("atom") == "C" and endpoints["endpoint_b"].get("atom") == "N"
                  and not (structure.get("chirality") or {}).get("inverted_centers"))
        items.append(dict(fields, candidate=ligand["sequence"], structure_output=structure["output_name"],
            conformer_structure_sha256=structure["sha256"], chain=structure["ligand_chain"],
            simple_ring_endpoints=bool(simple), endpoints=endpoints, topology_refutations=closure.get("topology_refutations", []),
            source_pointer=f"/layer3_coordinate_recomputation/structures/{index}/closure/bond_length_angstrom",
            **({"bond_length_candidates_angstrom": closure["bond_length_candidates_angstrom"]}
               if "bond_length_candidates_angstrom" in closure else {}),
            value=value, measured_state=closure["project_bond_status"]))
    # A required slot belongs to the admitted candidate and conformer even when no coordinates arrived.
    for index, candidate in enumerate(candidates):
        name = candidate.get("sequence") or candidate.get("candidate_id")
        if not name:
            continue
        sha = candidate.get("_primary_declared_sha") or (candidate.get("structure") or {}).get("sha256")
        cohort_id = candidate.get("evaluation_id") or (candidate.get("evaluation_lineage") or {}).get("evaluation_id")
        matches = [(o, coordinate_binding(candidate, o)) for o in items
                   if o["conformer_structure_sha256"] == sha and o.get("measured_coordinate", True)]
        bound = [(o, offset) for o, offset in matches if offset is not None]
        locator = {"candidate": name, "evaluation_id": cohort_id}
        subject = candidate.get("_binding_subject")
        if len(bound) == 1:
            row, offset = bound[0]
            size = len(name)
            pair = {"endpoint_a": (size - 1 + offset) % size + 1, "endpoint_b": offset + 1}
            row.setdefault("bound_candidates", []).append(dict(locator, residue_offset=offset, candidate_positions=pair))
            if subject:
                row.setdefault("bound_evaluations", []).append(subject)
        else:
            items.append(dict(fields, candidate=name, conformer_structure_sha256=sha or "", measured_coordinate=False,
                structure_output=(candidate.get("structure") or {}).get("artifact_ref"), chain=None,
                source_pointer=subject["cohort_pointer"] if subject else f"/candidates/{index}", value=None, measured_state="UNASSESSED",
                **({"bound_evaluations": [subject]} if subject else {}),
                bound_candidates=[locator], missing_reasons=["coordinate_correspondence_unresolved" if matches
                                                             else "closure_coordinate_missing"]))
    if candidates or subjects is not None:
        for row in items:
            row.setdefault("bound_candidates", [])
            if subjects is not None:
                row.setdefault("bound_evaluations", [])
    return items



def binding_context(criteria, target, *, legacy_contract=None):
    """Interpret the two inputs. Only legacy admission may infer missing requirements."""
    if not isinstance(criteria, dict) or not isinstance(target, dict):
        return None, {}
    declared = (target.get("design_constraints") or {}).get("chemistry")
    chemistry = "head_to_tail_amide" if closure_window(criteria, declared) else None
    updates = {}
    if legacy_contract is not None:
        updates["required_claims"] = frozen_requirements(legacy_contract, criteria, target)
    return chemistry, updates


def frozen_requirements(contract, criteria, target):
    """Materialize clauses before evaluation, even when no candidate exists yet."""
    if contract.get("version") != CLOSURE:
        return {}
    geometry = ((target or {}).get("design_constraints") or {}).get("chemistry")
    window = closure_window(criteria, geometry)
    consensus = (criteria.get("dimensions") or {}).get("inter_model_consensus") or {}
    required = {}
    if window:
        required["frozen_closure_geometry"] = {"metric_id": contract["coordinate_metric"], "threshold": window,
                                              "operator": "in", "unit": "angstrom"}
    families = consensus.get("min_independent_families")
    if consensus.get("required") is True and type(families) is int and families > 0:
        required["inter_model_consensus"] = {"metric_id": "independent_evaluator_families", "threshold": families,
                                            "operator": ">=", "unit": "families"}
    return required


def cohort_score_mode(scope, fallback):
    """Resolve the scoring mode from a score's scope or the enclosing evaluated model."""
    scope = scope if isinstance(scope, dict) else {}
    declared = scope.get("mode") or scope.get("applicable_scope") or fallback
    return str(declared or "").partition("_")[0]
