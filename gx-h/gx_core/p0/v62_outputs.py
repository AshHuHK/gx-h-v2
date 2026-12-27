"""Bind scientific output semantics to admitted declarations and the original publications."""
from __future__ import annotations

import hashlib
import json
import math

from .. import contracts
from ..artifacts import ArtifactService
from ..capabilities import manifest as capabilities
from ..domain import ids
from ..errors import GxError, SchemaInvalid, ScopeDenied
from ..persistence import store
from . import manifest, upcasters


OUTPUT_NATURES = frozenset(contracts.label_values("output_nature"))
PREDICTION_TARGET_NATURE = {"experimental_observation": "observed", "analysis": "analysis",
                            "model_prediction": "model_prediction"}
AXES = ("data", "acquisition", "sample", "source", "publication", "processing", "sampling")
FIXTURES = {"synthetic_observation", "test_fixture"}
UNKNOWN = {"unknown", "unspecified", "n/a", "not available", "not recorded"}


def freeze_declarations(declarations, inputs, *, optional_roles=()):
    """Freeze the exact OutputDecl values, checking dynamic roles against this Job."""
    roles = {item["role"] for item in inputs}
    frozen = []
    for item in declarations:
        item = dict(item)
        if "source_roles" in item:
            item["source_roles"] = [r for r in item["source_roles"] if r in roles or r not in optional_roles]
        if not set(item.get("source_roles", ())) <= roles:
            raise SchemaInvalid(f"{item['name']} cites an input role absent from this Job")
        frozen.append(item)
    return frozen


def _binding(admission, output):
    """Identify one declaration, including the children of a declared directory."""
    name = output.get("output_name") if isinstance(output, dict) else None
    out_kind = output.get("kind") if isinstance(output, dict) else None
    if not isinstance(name, str) or not name or not isinstance(out_kind, str) or not out_kind:
        raise SchemaInvalid("Published output does not match the name and kind of an admitted OutputDecl")
    for item in admission.get("output_declarations") or ():
        if not isinstance(item, dict) or not isinstance(item.get("name"), str) or not isinstance(item.get("kind"), str):
            continue
        directory = capabilities.is_dir_output(item)
        if not (name.startswith(item["name"] + "/") if directory else name == item["name"]):
            continue
        kind = item["kind"]
        if directory or capabilities.is_raw_output(item):
            kind = kind.partition(":")[2] or "job_output_file"
        if kind != out_kind:
            break
        roles = item.get("source_roles")
        return {"declaration_name": item["name"], "nature": item.get("nature", "unclassified"),
                "source_inputs": [dict(i) for i in admission["inputs"] if roles is None or i["role"] in roles]}
    raise SchemaInvalid("Published output does not match the name and kind of an admitted OutputDecl")


def declared_claim_jobs(conn, run_id, job_ids=None):
    """Find jobs with required output slots, including terminal attempts without any outputs."""
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='p0_execution_manifests'").fetchone():
        return []
    sql = """SELECT m.job_id FROM jobs j JOIN p0_execution_manifests m ON j.job_id=m.job_id WHERE j.run_id=?
             AND EXISTS (SELECT 1 FROM json_each(
                 CASE WHEN json_valid(m.admission_json)
                       AND json_type(m.admission_json,'$.science_contract.required_claims') IN ('object','array')
                      THEN m.admission_json ELSE '{"science_contract":{"required_claims":{}}}' END,
                 '$.science_contract.required_claims'
             ) c WHERE c.type='object')"""
    args = [run_id]
    if job_ids is not None:
        sql += " AND j.job_id IN (SELECT value FROM json_each(?))"
        args.append(json.dumps(list(job_ids)))
    return [r[0] for r in conn.execute(sql, args)]


COHORT_KINDS = frozenset({"gx_candidate_cohort", "candidate_cohort"})
COORDINATE_MEDIA = frozenset({"chemical/x-cif", "chemical/x-mmcif", "chemical/x-pdb"})
COORDINATE_KINDS = frozenset({"cif_structure", "pdb_structure", "mmcif_structure", "predicted_structure", "refolded_complex", "designed_structure", "predicted_mmcif", "pdb", "structure"})
IN_FLIGHT_JOB_STATES = frozenset({"SUBMITTING", "SUBMITTED", "QUEUED", "RUNNING", "CANCEL_REQUESTED", "OUTCOME_UNKNOWN"})
SUBJECT_FIELDS = frozenset({"candidate", "evaluation_id", "canonical_entity_key", "conformer_structure_sha256"})
SITE_METRICS = ("effective_hotspot_hits", "hotspot_contacts_count", "hotspot_hits", "site_contact_hits")
POSE_METRIC = "complex_binder_pose_rmsd_angstrom"
CONSENSUS_METRIC = "direct_inter_model_ligand_rmsd_angstrom"
CONSENSUS_REPORTS = ("gx.eval_card_consensus/2", "gx.eval_card_consensus/3")
OPERATORS = {"ge": ">=", "gt": ">", "le": "<=", "lt": "<", "eq": "==", "=": "=="}
# The version of the host's assessment of one reading against one frozen rule. Every recorded row names it.
ASSESSOR = "gx.reading_assessment/1"
# The version of the host's assessment of a job's required claims. Each claim row names it; a row recorded before
# rows named it names none.
CLAIM_ASSESSOR = "gx.required_claim_assessment/1"


def _claim_reader(contract, name, rule, molecular):
    """The registered output endpoint takes precedence over an adapter's implicit measurement."""
    if not molecular or rule.get("output_name") or rule.get("output") or rule.get("pointer"):
        return "output"
    from adapters.scientific.method_contracts import CLOSURE, CLOSURE_OBSERVATION
    if name == "frozen_closure_geometry" and rule.get("metric_id") == "frozen_closure_bond_angstrom":
        return CLOSURE_OBSERVATION
    if contract.get("version") == CLOSURE and rule.get("metric_id") == "independent_evaluator_families":
        return "gx.independent_evaluator_families/1"
    return "output"


def _cohort_subjects(cohort, output, chemistry, *, structures=None):
    """Address the immutable cohort row. Display spellings are not object identifiers."""
    from adapters.scientific.method_contracts import entity_key
    from .sci_verification import _candidate_declared_shas
    if not isinstance(cohort, dict) or not isinstance(cohort.get("candidates"), list):
        return []
    subjects = []
    for index, candidate in enumerate(cohort["candidates"]):
        if not isinstance(candidate, dict):
            continue
        name = candidate.get("sequence") or candidate.get("candidate_id")
        if not isinstance(name, str) or not name:
            continue
        lineage = candidate.get("evaluation_lineage")
        lineage = lineage if isinstance(lineage, dict) else {}
        declared = candidate.get("canonical_entity_key") or lineage.get("canonical_entity_key")
        sha, _ = _candidate_declared_shas(candidate)
        coordinate = candidate.get("structure")
        if structures is not None and (not isinstance(coordinate, dict) or
                (coordinate.get("artifact_ref") or coordinate.get("path"), sha) not in structures):
            continue
        subjects.append(dict(candidate=name, canonical_entity_key=entity_key(candidate, chemistry, name, declared),
            **{k: candidate[k] for k in ("member", "binder_chain", "chain_mapping", "chemical_identity") if k in candidate},
            evaluation_id=candidate.get("evaluation_id") or lineage.get("evaluation_id"),
            criteria_sha256=(lineage.get("evaluation_criteria_sha256") or candidate.get("criteria_sha256")
                             or cohort.get("evaluation_criteria_sha256")),
            target_spec_sha256=lineage.get("target_spec_sha256") or cohort.get("target_spec_sha256"),
            conformer_structure_sha256=sha, cohort_ref=output.get("artifact_ref"),
            cohort_output=output["output_name"], cohort_sha256=output["sha256"], cohort_pointer=f"/candidates/{index}"))
    return subjects


def _scope_matches(selector, instance, chemistry):
    from adapters.scientific.method_contracts import entity_key
    from .scientific_units import same_value
    for key, value in selector.items():
        actual = instance.get(key)
        if key in instance and same_value(value, actual):
            continue
        if key != "candidate" or not isinstance(value, str) or not isinstance(actual, str):
            return False
        expected = entity_key({"sequence": value}, chemistry, value)
        observed = entity_key({"sequence": actual}, chemistry, actual)
        if expected != observed or instance.get("canonical_entity_key", observed) != observed:
            return False
    return True


def _is_coordinate_item(item):
    from ..artifacts.tabular import parsed_content_type
    media = parsed_content_type(item.get("media_type") or "").get_content_type()
    return media in COORDINATE_MEDIA or item.get("kind") in COORDINATE_KINDS


def _settled_coordinate_row(assets, completion, output):
    """The sealed measurement row of this output: {} where its job measured none, None where it cannot be read."""
    receipt = completion.get("sci_verification_receipt") or {}
    if not receipt.get("artifact_ref") or not output:
        return {}
    try:
        doc = json.loads(assets.read_bytes(receipt["artifact_ref"], expected_sha256=receipt["sha256"]))
    except (GxError, OSError, ValueError):
        return None
    from .sci_verification import evaluated_coordinate_row
    return evaluated_coordinate_row(doc, output["sha256"], output["output_name"])


def _settled_coordinate_selection(assets, completion, output):
    """Recover the same selected model and chain instances that were measured at settlement."""
    from .sci_verification import evaluated_selection
    row = _settled_coordinate_row(assets, completion, output)
    return evaluated_selection(row) if row else row


def _coordinate_handoff(conn, assets, item, producer=None):
    """Return the published output and its actual input instances, including plain transfers."""
    output, completion, pins = None, {}, ()
    if item.get("job_id"):
        producer = producer or manifest.read_manifest(conn, item["job_id"], missing_ok=True) or {}
        completion = producer.get("completion") or {}
        output = next((o for o in completion.get("outputs", ()) if o["artifact_ref"] == item["artifact_ref"]), None)
        if output:
            pins = output.get("source_inputs", producer["admission"].get("inputs", ()))
    elif item.get("kind") == "derived_transform":
        from .python_transform import transform_record
        transform = transform_record(conn, item["run_id"], item["artifact_ref"]) or {}
        pins = [dict(artifact_ref=ref, sha256=sha) for ref, sha in transform.get("parent_sha256s", {}).items()]
    return completion, output, _coordinate_inputs(assets, pins)


def _coordinate_inputs(assets, pins):
    """The coordinate and cohort artifacts these pins name, each once and as pinned, as (pin, artifact record)."""
    inputs = {}
    for pin in pins:
        ref = pin.get("artifact_ref")
        if not ref or ref in inputs:
            continue
        try:
            parent = assets.describe(ref)
        except (GxError, OSError, ValueError):
            continue
        if pin.get("sha256", parent["sha256"]) == parent["sha256"] and (_is_coordinate_item(parent) or parent["kind"] in COHORT_KINDS):
            inputs[ref] = (pin, parent)
    return tuple(inputs.values())


def _coordinate_scope(conn, assets, item, handoff=None, *, seen=frozenset()):
    """The selection a coordinate output was measured under, or the one its settlement recorded that it inherits."""
    if item["artifact_ref"] in seen:
        return None
    handoff = handoff or _coordinate_handoff(conn, assets, item)
    scope = _settled_coordinate_selection(assets, *handoff[:2])
    if scope != {}:
        return scope
    forwarding = upcasters.unrecorded_forwarding(
        handoff[1], lambda: {"selection": _inherited_scope(conn, assets, item, handoff, seen=seen)})
    selection = forwarding["selection"] if forwarding else {}
    # Sealed as JSON, the chains are read back as the tuple they were decided as.
    return dict(selection, chains=tuple(selection["chains"])) if selection and "chains" in selection else selection


def _inherited_scope(conn, assets, item, handoff, *, seen=frozenset()):
    """An unevaluated transfer inherits a selection only along its unique bound coordinate edge."""
    ref = item["artifact_ref"]
    inputs = handoff[2]
    parents = [parent for _, parent in inputs if _is_coordinate_item(parent)]
    # Among several inputs, the one holding the same whole file is the transferred instance.
    # Agreeing with a smaller selection of another input does not make that input the source.
    whole = [parent for parent in parents if _same_coordinate_instance(assets, item, parent, {}, {})] if len(parents) > 1 else []
    selections = []
    for parent in whole or parents:
        selected = _coordinate_scope(conn, assets, parent, seen=seen | {ref})
        if selected is None:
            continue
        inherited = dict(selected, inherited_selection=True) if selected else {}
        if len(parents) == 1 or whole or _same_coordinate_instance(assets, item, parent, inherited, selected):
            selections.append(inherited)
    if selections and all(selected == selections[0] for selected in selections):
        return selections[0]
    return None if selections else {}


def _same_coordinate_instance(assets, child, parent, child_scope, parent_scope, *, parent_digest=None):
    """Compare only the two instances joined by a known handoff; a digest is never a source locator.

    With parent_digest, the digest the parent's own job recorded under parent_scope, the parent is not read again.
    """
    from gx_struct_math.conformer import conformer_digest, coordinate_facts
    if child_scope is None or parent_scope is None:
        return None
    selection = [{key: value for key, value in scope.items() if key != "inherited_selection"}
                 for scope in (child_scope, parent_scope)]
    if child["sha256"] == parent["sha256"] and selection[0] == selection[1]:
        return True
    def facts(obj, scope):
        return coordinate_facts(assets.read_bytes(obj["artifact_ref"], expected_sha256=obj["sha256"]), **scope)
    try:
        if parent_digest is not None:
            return conformer_digest(facts(child, child_scope)) == parent_digest
        return facts(child, child_scope) == facts(parent, parent_scope)
    except (GxError, OSError, ValueError, RuntimeError, UnicodeError):
        return None


def forwarding_record(conn, assets, item, handoff, *, seen=frozenset()):
    """What the readers of a coordinate output would decide by reading coordinate files, decided at its settlement.

    For each bound coordinate parent, whether this output carries the atoms the parent was evaluated on, the parent's
    side taken from the digest its own job recorded where there is one. For an output its own job did not measure,
    also the selection it inherits; unknown where its own measurement could not be read. None for an output with no
    coordinate parent. _bound_coordinate_rows, _trace_coordinate_subjects and _coordinate_scope read the sealed
    record, and this function for an output settled before it was sealed (upcasters.unrecorded_forwarding).
    """
    completion, output, inputs = handoff
    parents = [parent for _, parent in inputs if _is_coordinate_item(parent)]
    if not parents:
        return None
    measured = _settled_coordinate_selection(assets, completion, output)
    selected = measured if measured != {} else _inherited_scope(conn, assets, item, handoff, seen=seen)
    from gx_struct_math.conformer import DIGEST_VERSION
    record = {"parents": []}
    for parent in parents:
        upstream = _coordinate_handoff(conn, assets, parent)
        row = _settled_coordinate_row(assets, *upstream[:2]) or {}
        parent_digest = (
            row.get("conformer_digest")
            if row.get("conformer_digest_version") == DIGEST_VERSION
            else None
        )
        record["parents"].append({
            "artifact_ref": parent["artifact_ref"], "sha256": parent["sha256"],
            "same_instance": _same_coordinate_instance(
                assets, item, parent, selected, _coordinate_scope(conn, assets, parent, upstream),
                parent_digest=parent_digest)})
    if not measured:
        record["selection"] = selected
    return record


def recorded_same_instances(conn, assets, item, handoff):
    """{parent artifact: whether this coordinate output carries the atoms the parent was evaluated on}, as recorded."""
    forwarding = upcasters.unrecorded_forwarding(handoff[1], lambda: forwarding_record(conn, assets, item, handoff))
    return {parent["artifact_ref"]: parent["same_instance"] for parent in (forwarding or {}).get("parents", ())}


class _UnreadAtSettlement(Exception):
    """A file the forwarding recorder could not read while the job settled."""


class _SettlementReads:
    """The artifact service as the forwarding recorder reads it while a job settles.

    The steps the recorder shares with the readers turn a file that cannot be read into an unknown answer, which a
    reader gives for one read. Sealed, it would stand for good. Here such a read raises past them instead.
    """

    def __init__(self, assets):
        self._assets = assets

    def __getattr__(self, name):
        return getattr(self._assets, name)

    def read_bytes(self, *args, **kwargs):
        try:
            return self._assets.read_bytes(*args, **kwargs)
        except (GxError, OSError) as error:
            raise _UnreadAtSettlement(str(error)) from error


def settled_forwarding(conn, assets, admission, completion, output):
    """The forwarding record of an output its settlement has just installed, from the values the settlement holds.

    A file that cannot be read meanwhile raises, so the output keeps no record and is decided where it is read, by the
    same function, as before the record: a file unreadable for a moment is not sealed as a fact about the output.
    """
    item = assets.describe(output["artifact_ref"])
    if not _is_coordinate_item(item):
        return None
    pins = output.get("source_inputs", (admission or {}).get("inputs", ()))
    return forwarding_record(conn, _SettlementReads(assets), item, (completion, output, _coordinate_inputs(assets, pins)))


def _trace_coordinate_subjects(conn, assets, ref, chemistry, *, visited=frozenset(), producer=None):
    """Follow the actual coordinate handoff to its bound cohort row or its new conformer."""
    if ref in visited:
        return False, []
    try:
        item = assets.describe(ref)
    except (GxError, OSError, ValueError):
        return False, []
    if not item.get("job_id") or not _is_coordinate_item(item):
        return False, []
    producer = producer or manifest.read_manifest(conn, item["job_id"], missing_ok=True)
    handoff = _coordinate_handoff(conn, assets, item, producer)
    completion, structure, source_inputs = handoff
    produced = completion.get("outputs", ())
    if not structure:
        return False, []
    if structure.get("runner_sha256", structure["sha256"]) != structure["sha256"]:
        return False, []

    # 1. Direct accompanying cohort emitted by the same producer job.
    cohort_entries = {}
    pins_by_cohort = {}
    for cohort in produced:
        if cohort["kind"] in COHORT_KINDS:
            cohort_ref = cohort["artifact_ref"]
            cohort_entries.setdefault(cohort_ref, cohort)
            pins = pins_by_cohort.setdefault(cohort_ref, set())
            pins.update(((structure["output_name"], structure["sha256"]), (ref, structure["sha256"])))
    if cohort_entries:
        subjects = []
        for cohort_ref, c_item in cohort_entries.items():
            try:
                doc = assets.read_json(cohort_ref)
            except (GxError, OSError, ValueError):
                continue
            output = dict(c_item, output_name=c_item.get("output_name") or cohort_ref)
            subjects.extend(_cohort_subjects(doc, output, chemistry, structures=pins_by_cohort.get(cohort_ref)))
        if subjects:
            return True, subjects

    # No matching accompanying cohort: inspect the producer's sealed source inputs.
    admission = (producer or {}).get("admission") or {}
    coord_pins = [(pin, parent) for pin, parent in source_inputs if _is_coordinate_item(parent)]
    cohort_pins = [(pin, parent) for pin, parent in source_inputs if parent["kind"] in COHORT_KINDS]

    out_sha = structure["sha256"]
    next_visited = visited | {ref}
    cap = admission.get("capability") or {}
    cap_label = f"{cap['id']}@{cap['version']}" if cap.get("id") and cap.get("version") else cap.get("id")
    current_step = {
        "job_id": item["job_id"],
        **({"capability": cap_label} if cap_label else {}),
        "artifact_ref": ref,
        "conformer_structure_sha256": out_sha,
    }

    # Each admitted coordinate points to its own producer and exact cohort row. Compare
    # structural facts only on that already established handoff, never across global SHA matches.
    inherited, parents, parent_pin_ref = {}, {}, {}
    unresolved_same = False
    unresolved_parent = False
    recorded = recorded_same_instances(conn, assets, item, handoff) if coord_pins else {}
    for pin, pitem in coord_pins:
        pref, parent_sha = pin["artifact_ref"], pitem["sha256"]
        same = recorded.get(pref)
        if same is None:
            return False, []
        _, candidates = _trace_coordinate_subjects(conn, assets, pref, chemistry, visited=next_visited)
        if not candidates:
            for cpin, citem in cohort_pins:
                try:
                    doc = assets.read_json(cpin["artifact_ref"])
                except (GxError, OSError, ValueError):
                    continue
                obj = dict(citem, output_name=citem.get("output_name") or cpin["artifact_ref"])
                candidates.extend(s for s in _cohort_subjects(doc, obj, chemistry)
                                  if s.get("conformer_structure_sha256") == parent_sha)
        if not candidates:
            unresolved_parent = True
            unresolved_same |= same
        for subj in candidates:
            key = (subj.get("cohort_ref"), subj.get("cohort_pointer"), subj.get("conformer_structure_sha256"),
                   subj.get("conformer_artifact_ref"))
            parents.setdefault(key, subj)
            parent_pin_ref.setdefault(key, pref)
            if same:
                inherited[key] = subj
    if inherited or unresolved_same:
        if len(inherited) == 1 and not unresolved_same:
            return True, list(inherited.values())
        return False, []
    if coord_pins:
        if len(parents) == 1 and not unresolved_parent:
            skey, parent = next(iter(parents.items()))
            parent_ref = parent.get("conformer_artifact_ref") or parent_pin_ref[skey]
            parent_chain = list(parent.get("lineage_chain") or ())
            if not parent_chain:
                parent_chain.append({
                    "cohort_ref": parent.get("cohort_ref"),
                    "cohort_pointer": parent.get("cohort_pointer"),
                    "artifact_ref": parent_ref,
                    "conformer_structure_sha256": parent.get("conformer_structure_sha256"),
                })
            derived = {
                "candidate": parent["candidate"],
                "canonical_entity_key": parent["canonical_entity_key"],
                **{k: parent[k] for k in ("member", "binder_chain", "chain_mapping", "chemical_identity") if k in parent},
                "evaluation_id": None,
                "criteria_sha256": parent.get("criteria_sha256"),
                "target_spec_sha256": parent.get("target_spec_sha256"),
                "conformer_structure_sha256": out_sha,
                "conformer_artifact_ref": ref,
                "conformer_relation": "new_conformer",
                "cohort_ref": None,
                "cohort_output": None,
                "cohort_sha256": None,
                "cohort_pointer": None,
                "parent_candidate_ref": {
                    "candidate": parent["candidate"],
                    "canonical_entity_key": parent["canonical_entity_key"],
                    "cohort_ref": parent.get("cohort_ref"),
                    "cohort_pointer": parent.get("cohort_pointer"),
                    "evaluation_id": parent.get("evaluation_id"),
                    "conformer_structure_sha256": parent.get("conformer_structure_sha256"),
                    "conformer_artifact_ref": parent_ref,
                },
                "lineage_chain": [*parent_chain, current_step],
            }
            return True, [derived]
    return False, []


def _input_subjects(conn, bound, chemistry):
    """Only a bound cohort or the sealed cohort (or verbatim handoff) accompanying the bound coordinate supplies subjects."""
    assets = ArtifactService(conn)
    cohort_entries = {}
    coord_subjects = []
    coord_found = False
    direct_cohort_pins = {}

    for ref in bound.values():
        item = assets.describe(ref)
        if item["kind"] in COHORT_KINDS:
            cohort_entries[ref] = item
            continue
        if not item.get("job_id") or not _is_coordinate_item(item):
            continue
        found, traced = _trace_coordinate_subjects(conn, assets, ref, chemistry)
        if found:
            coord_found = True
            for subj in traced:
                if subj.get("cohort_ref") and subj["cohort_ref"] in cohort_entries:
                    direct_cohort_pins.setdefault(subj["cohort_ref"], set()).add(
                        (subj.get("cohort_pointer"), subj.get("conformer_structure_sha256"))
                    )
                coord_subjects.append(subj)

    subjects = []
    seen = set()

    def _add(subj):
        key = (subj.get("cohort_ref"), subj.get("cohort_pointer"),
               subj.get("conformer_structure_sha256"), subj.get("conformer_artifact_ref"))
        if key not in seen:
            seen.add(key)
            subjects.append(subj)

    if coord_subjects:
        # When both a cohort and a specific coordinate are bound, narrow the cohort to the bound coordinate(s).
        for subj in coord_subjects:
            _add(subj)
        for cref, citem in cohort_entries.items():
            if any(s.get("cohort_ref") == cref for s in coord_subjects):
                continue
            coord_shas = {s.get("conformer_structure_sha256") for s in coord_subjects if s.get("conformer_structure_sha256")}
            try:
                doc = assets.read_json(cref)
            except (GxError, OSError, ValueError):
                continue
            output = dict(citem, output_name=citem.get("output_name") or cref)
            for subj in _cohort_subjects(doc, output, chemistry):
                if not coord_shas or subj.get("conformer_structure_sha256") in coord_shas:
                    _add(subj)
    else:
        for cref, citem in cohort_entries.items():
            try:
                doc = assets.read_json(cref)
            except (GxError, OSError, ValueError):
                continue
            output = dict(citem, output_name=citem.get("output_name") or cref)
            for subj in _cohort_subjects(doc, output, chemistry):
                _add(subj)
    return bool(cohort_entries or coord_found), subjects


def _bind_rule(contract, name, rule, *, cohort_outputs, upstream, subjects, chemistry, inputs):
    from adapters.scientific.method_contracts import CLOSURE, CLOSURE_OBSERVATION
    selector = rule.get("scope") or {}
    kind = rule.get("scope_type")
    if kind is None:
        # Legacy untyped rules on a molecular port can address cohort rows by their schema.
        # The same selector on an ordinary dataset remains local to that benchmark.
        implicit_coordinates = contract.get("version") == CLOSURE and not rule.get("output_name", rule.get("output"))
        kind = ("conformer" if (upstream or cohort_outputs or implicit_coordinates) and selector.keys() <= SUBJECT_FIELDS
                else "port" if "port" in selector else "benchmark")
    binding = dict(scope_type=kind, scope=selector, reader=_claim_reader(contract, name, rule, kind == "conformer"))
    if kind == "conformer":
        binding["chemistry"] = chemistry
        if upstream and not (binding["reader"] == CLOSURE_OBSERVATION and cohort_outputs):
            project = {k: contract[k] for k in ("criteria_sha256", "target_spec_sha256") if contract.get(k)}
            subject_selector = {k: v for k, v in selector.items() if k in SUBJECT_FIELDS}
            binding["subjects"] = [s for s in subjects if _scope_matches(subject_selector, s, chemistry)
                                   and all(not s.get(k) or s[k] == v for k, v in project.items())]
        else:
            binding["cohort_outputs"] = cohort_outputs
    binding["binding_id"] = ids.sha256_of_obj([contract.get("version"), name, rule, inputs, binding])
    return binding


def endpoint_dependencies(output, inputs, claims):
    """Bind the declared data inputs of scalar endpoints not covered by a finer claim."""
    covered = {metric for clause in claims.values() for metric in clause.get("metrics", ())}
    missing = set(output.get("metric_specs", ())) - covered
    roles = output.get("source_roles")
    if roles is None:
        # A legacy output with just one actual data instance has unambiguous custody.
        roles = [pin["role"] for pin in inputs] if len({pin["artifact_ref"] for pin in inputs}) == 1 else []
    return bind_claim_dependencies({metric: {"metrics": [metric], "required_roles": roles}
                                    for metric in sorted(missing)}, inputs)


def frozen_confidence_gates(criteria, reading):
    """Freeze a cutoff in the criteria's scale before any method reports its reading."""
    return upcasters.confidence_gates(criteria, reading)


def criteria_rules(criteria, gates):
    """Compile criteria into rules: the readings they require, and the rule each published reading is read against.

    Only an explicitly binding, numerically comparable rule requires a measurement. A candidate's scores are read
    by metric name against `scores`. Its reported pose and the direct inter-model RMSD of a consensus report are
    read against the cutoffs the criteria state, as is a reported hit count, whether or not the cutoff binds.
    """
    dims = {name: dim for name, dim in (criteria.get("raw_dimensions") or {}).items() if isinstance(dim, dict)}
    required = {}
    for name, metrics, operator, key, unit in (
        ("site_contact", SITE_METRICS, ">=", "min_hotspot_hits", "1"),
        ("pose_preservation", (POSE_METRIC,), "<=", "max_pose_rmsd_angstrom", "angstrom"),
    ):
        dim = dims.get(name) or {}
        threshold = dim.get(key)
        valid = type(threshold) in (int, float) and math.isfinite(threshold)
        if valid:
            valid = (threshold >= 0 and threshold == int(threshold)) if name == "site_contact" else threshold > 0
        if dim.get("required") is True and valid:
            required[name] = dict(metrics=metrics, operator=operator, threshold=threshold, unit=unit)
    site = dims.get("site_contact") or {}
    coverage = site.get("min_hotspot_coverage")
    # Zero is the schema-required neutral coverage floor in historical hit-count-only profiles.
    if site.get("required") is True and type(coverage) in (int, float) and coverage > 0:
        required["site_coverage"] = dict(metrics=("hotspot_coverage", "hotspot_coverage_fraction"),
                                         operator=">=", threshold=coverage, unit="1")
    mode = str(criteria.get("applicable_scope") or "").partition("_")[0]
    for i, gate in enumerate(gates):
        if (isinstance(gate, dict) and gate.get("required") and gate.get("scope") in ("all", mode)
                and gate.get("operator") in OPERATORS and isinstance(gate.get("metric"), str)
                and type(gate.get("threshold")) in (int, float)):
            required[f"confidence_gates/{i}"] = dict(metrics=(gate["metric"],), operator=OPERATORS[gate["operator"]],
                                                     threshold=gate["threshold"], scope=gate["scope"], unit=gate["unit"])
    if criteria.get("direct_rmsd_required"):
        required["inter_model_consensus"] = dict(metrics=(CONSENSUS_METRIC,), operator="<=",
                                                 threshold=criteria["max_inter_model_rmsd_angstrom"], unit="angstrom")
    scores = {name: rule for name, rule in required.items()
              if name not in ("site_contact", "pose_preservation", "inter_model_consensus")}
    if criteria.get("min_hotspot_hits") is not None:
        scores["site_contact"] = dict(metrics=SITE_METRICS, operator=">=", threshold=criteria["min_hotspot_hits"], unit="1")
    rules = {"required": required, "scores": scores}
    for name, metric, key in (("pose", POSE_METRIC, "pose_rmsd_max_angstrom"),
                              ("consensus", CONSENSUS_METRIC, "max_inter_model_rmsd_angstrom")):
        if valid_nonnegative_number(criteria.get(key)):
            rules[name] = dict(metrics=(metric,), operator="<=", threshold=criteria[key], unit="angstrom")
    return rules


def frozen_rules(criteria, *, contract=None, criteria_sha=None, reading=None):
    """The rules frozen for these criteria: the ones a job's admission recorded for them, else compiled now.

    Criteria are compiled where they are read for an admission from before rules were recorded, for criteria
    other than the job's own and for criteria no job froze. Their gates are then the ones the admission recorded
    for these criteria, else the criteria's own under a reading version, which the caller may name.
    """
    contract = contract or {}
    own = contract.get("criteria_sha256") == criteria_sha
    if own and "criteria_rules" in contract:
        return contract["criteria_rules"]
    gates = contract.get("confidence_gates") if own else None
    if gates is None:
        gates = frozen_confidence_gates(criteria, reading or contract.get(
            "confidence_gate_reading", upcasters.UNRECORDED_GATE_READING))
    return criteria_rules(criteria, gates)


def score_scale(score, metric, pointer, scales, schema, clause=None):
    """The scale of a cohort score: what it states, else what its method declared, else what its schema defines.

    A site clause reads a score that has none of these as the plain count or fraction it reports.
    """
    from .scientific_readings import Scale, cohort_score_scale
    declared = scales(metric, pointer)
    scale = cohort_score_scale(score, metric, declared, schema)
    if declared is None and scale.written is None and clause in ("site_contact", "site_coverage"):
        return Scale.stated("1", scale.kind)
    return scale


def valid_nonnegative_number(value) -> bool:
    """True for finite real int/float values >= 0; rejects booleans, strings, NaN/Inf and negatives."""
    return type(value) in (int, float) and math.isfinite(value) and value >= 0


def pose_reading(candidate, index, scales, schema):
    """(pointer, reading) of the pose RMSD a cohort candidate reports: its raw field, else its first such score."""
    from .scientific_readings import Reading, Scale, cohort_score_scale
    raw = candidate.get("raw_measurements") if isinstance(candidate.get("raw_measurements"), dict) else {}
    value, pointer = raw.get(POSE_METRIC), f"/candidates/{index}/raw_measurements/{POSE_METRIC}"
    scale = Scale.stated("angstrom", "length")  # The raw measurement field has a schema-defined unit.
    if value is None:
        for j, score in enumerate(candidate.get("scores") or ()):
            if isinstance(score, dict) and score.get("metric") == POSE_METRIC:
                value, pointer = score.get("value"), f"/candidates/{index}/scores/{j}/value"
                scale = cohort_score_scale(score, POSE_METRIC, scales(POSE_METRIC, pointer) or scale, schema)
                break
    return pointer, Reading(value if valid_nonnegative_number(value) else None, scale)


def _consensus_sides(index, value, threshold):
    """(pointer, reading, rule) for the direct inter-model RMSD of one molecule of a consensus report.

    The report names the value in angstrom, and so do the criteria and the report for the cutoff.
    """
    from .scientific_readings import Reading, Scale
    return (f"/molecules/{index}/{CONSENSUS_METRIC}", Reading(float(value), Scale.stated("angstrom", "length")),
            dict(operator="<=", threshold=float(threshold), unit="angstrom"))


def _both_sides(clause, metric, reading, rule):
    """One comparison as it is recorded: the clause, then the observation and the frozen cutoff, each with its
    value, unit and quantity kind."""
    return dict(frozen_clause=clause, metric_id=metric, value=reading.value, unit=reading.scale.written,
                comparison_unit=reading.scale.unit, quantity_kind=reading.scale.kind, operator=rule.get("operator"),
                threshold=rule.get("threshold"), threshold_unit=rule.get("unit"),
                threshold_quantity_kind=rule.get("quantity_kind"))


def _assess(reading, rule):
    """MET, UNMET or UNASSESSED against a cutoff; a value the criteria give no cutoff is observed and no more."""
    from .scientific_readings import Criterion, assess
    if rule.get("threshold") is None:
        return "OBSERVED_NO_THRESHOLD" if reading.value is not None else "UNASSESSED"
    if rule.get("unit") is None:
        return "UNASSESSED"
    return assess(reading, Criterion.frozen(rule))


def recorded_readings(completion, output_name, criteria_sha):
    """{pointer: rows}: what a sealed completion recorded for one of its outputs, for the criteria of this digest."""
    recorded = (completion or {}).get("reading_assessments") or {}
    return recorded.get("outputs", {}).get(output_name, {}) if recorded.get("criteria_sha256") == criteria_sha else {}


def recorded_roles(completion, output_name):
    """{pointer: role}: what a sealed completion recorded for the rows of one of its outputs."""
    recorded = (completion or {}).get("reading_assessments") or {}
    return recorded.get("roles", {}).get(output_name, {})


def reading_assessment(recorded, pointer, clause, metric, reading, rule):
    """One reading beside one frozen rule, with its status.

    The status is the one recorded for exactly these two sides when the job settled. Where no record
    answers (an output settled before assessments were recorded, a rule its job did not freeze, a reading other
    than the published one) the same assessment is made now, and nothing is written back.
    """
    sides = _both_sides(clause, metric, reading, rule)
    # A sealed assessment has no ordering or supersession rule among rows
    # for exactly the same reading and clause. Preserve all rows for review.
    statuses = {r.get("status") for r in recorded.get(pointer, ())
                if all(r.get(k) == v for k, v in sides.items())}
    result = dict(metric_id=metric, value=reading.value, unit=reading.scale.written, operator=rule.get("operator"),
                  threshold=rule.get("threshold"), threshold_unit=rule.get("unit"))
    if len(statuses) > 1:
        return dict(result, status="UNASSESSED", reason_code="recorded_status_conflict")
    return dict(result, status=(statuses.pop() or "UNASSESSED") if statuses else _assess(reading, rule))


def consensus_assessment(recorded, index, value, threshold):
    """The direct inter-model RMSD of one molecule of a consensus report beside a cutoff, with its status."""
    if not valid_nonnegative_number(value) or not valid_nonnegative_number(threshold):
        return dict(metric_id=CONSENSUS_METRIC,
                    value=float(value) if valid_nonnegative_number(value) else None,
                    unit="angstrom", operator="<=",
                    threshold=float(threshold) if valid_nonnegative_number(threshold) else None,
                    threshold_unit="angstrom", status="UNASSESSED")
    pointer, reading, rule = _consensus_sides(index, value, threshold)
    return reading_assessment(recorded, pointer, "inter_model_consensus", CONSENSUS_METRIC, reading, rule)


def stated_assessment(observation):
    """The status of an observation handed in beside the cutoff it states for itself.

    An observation with no value is unassessed, and one with no cutoff is observed and no more. A cutoff without
    a unit is on the observation's own scale.
    """
    from .scientific_readings import Criterion, Reading, Scale, assess
    value, operator, threshold = (observation.get(key) for key in ("value", "operator", "threshold"))
    if value is None:
        return "UNASSESSED"
    if threshold is None or not operator:
        return "OBSERVED_NO_THRESHOLD"
    stated = Scale.stated(observation.get("threshold_unit"))
    return assess(Reading(float(value), Scale.stated(observation.get("unit")) if stated.unit is not None else Scale()),
                  Criterion(OPERATORS.get(str(operator), str(operator)), float(threshold), stated))


def reassessed_readings(completion):
    """(output name, pointer, row, assessor, status) for each reading a sealed completion recorded.

    `assessor` is the version that recorded the row. `status` is what the present assessor gives the two sides
    the row holds. The record holds both sides, so no output is read again.
    """
    from .scientific_readings import Reading, Scale
    recorded = (completion or {}).get("reading_assessments") or {}
    for output_name, readings in recorded.get("outputs", {}).items():
        for pointer, rows in readings.items():
            for row in rows:
                reading = Reading(row["value"], Scale(row["unit"], row["comparison_unit"], row["quantity_kind"]))
                rule = dict(operator=row["operator"], threshold=row["threshold"], unit=row["threshold_unit"],
                            quantity_kind=row["threshold_quantity_kind"])
                yield output_name, pointer, row, recorded.get("assessor"), _assess(reading, rule)


def _row(clause, metric, reading, rule):
    return dict(_both_sides(clause, metric, reading, rule), status=_assess(reading, rule))


def _consensus_rows(report, cutoff):
    """{pointer: rows}: the direct inter-model RMSD of each molecule of a consensus report beside the frozen cutoff."""
    rows = {}
    threshold = cutoff.get("threshold") if isinstance(cutoff, dict) else None
    if not valid_nonnegative_number(threshold):
        return rows
    for index, molecule in enumerate(report.get("molecules") or ()):
        value = molecule.get(CONSENSUS_METRIC) if isinstance(molecule, dict) else None
        if valid_nonnegative_number(value):
            pointer, reading, rule = _consensus_sides(index, value, threshold)
            rows[pointer] = [_row("inter_model_consensus", CONSENSUS_METRIC, reading, rule)]
    return rows


def _cohort_rows(document, rules, scales, unassessed):
    """{pointer: rows}: each reading of a cohort document that a frozen rule names, beside that rule."""
    from .scientific_readings import Reading
    rows = {}

    def record(pointer, clause, metric, reading, rule):
        rows.setdefault(pointer, []).append(_row(clause, metric, reading, rule))

    for index, candidate in enumerate(document["candidates"]):
        if not isinstance(candidate, dict):
            continue
        if "pose" in rules:
            pointer, reading = pose_reading(candidate, index, scales, document.get("schema"))
            if reading.value is not None and pointer not in unassessed:
                record(pointer, "pose_preservation", POSE_METRIC, reading, rules["pose"])
        raw = candidate.get("raw_measurements") if isinstance(candidate.get("raw_measurements"), dict) else {}
        stated = [(score, f"/candidates/{index}/scores/{j}/value")
                  for j, score in enumerate(candidate.get("scores") or ()) if isinstance(score, dict)]
        stated += [({"metric": metric, "value": raw[metric]}, f"/candidates/{index}/raw_measurements/{metric}")
                   for metric in sorted(raw)]
        for score, pointer in stated:
            metric, value = str(score.get("metric") or "").strip(), score.get("value")
            if (metric == POSE_METRIC or pointer in unassessed
                    or type(value) not in (int, float) or not math.isfinite(float(value))):
                continue
            for clause, rule in rules["scores"].items():
                if metric in rule["metrics"]:
                    record(pointer, clause, metric, Reading(value, score_scale(
                        score, metric, pointer, scales, document.get("schema"), clause)), rule)
    return rows


def _json_output(media_type, name):
    from ..artifacts.tabular import parsed_content_type
    media = parsed_content_type(media_type).get_content_type()
    return media == "application/json" or media.endswith("+json") or name.endswith(".json")


def assess_output_readings(admission, outputs, *, scientific_receipt=None, roles=None):
    """Assess each reading of the job's outputs that a frozen rule names, once, before the job settles.

    The readings are the scores and the pose of each candidate of a cohort, and the direct inter-model RMSD of
    each molecule of a consensus report. The answer is what the completion seals: the version of the assessor, the
    digest of the criteria, and for each output its rows by pointer, each row holding both sides of the comparison
    and the status. It is kept apart from the entries that describe the outputs, because those are returned to
    whoever asks for the job's status. A reading that the job's verification receipt declares unassessed is left
    out, and so is an output that cannot be read this way: such readings are assessed where they are read.

    `roles` are the roles decided for the rows of the job's cohorts (`evaluation_roles.published_roles`). They are
    sealed in the same record, whether or not a rule is frozen.
    """
    contract = (admission or {}).get("science_contract") or {}
    rules = contract.get("criteria_rules")
    from .scientific_readings import document_scales
    unassessed = (scientific_receipt or {}).get("unassessed_measurements") or {}
    assessed = {}
    for output, media_type, read_bytes in (outputs if rules else ()):
        cohort = output["kind"] in COHORT_KINDS
        if not cohort and not ("consensus" in rules and _json_output(media_type, output["output_name"])):
            continue
        try:
            document = json.loads(read_bytes())
            if cohort:
                rows = _cohort_rows(document, rules, document_scales(admission, output),
                                    unassessed.get(output["sha256"], {}))
            elif document.get("schema") in CONSENSUS_REPORTS:
                rows = _consensus_rows(document, rules["consensus"])
            else:
                continue
        except (GxError, AttributeError, KeyError, IndexError, TypeError, ValueError, ArithmeticError, OSError):
            continue
        if rows:
            assessed[output["output_name"]] = rows
    if not assessed and not roles:
        return None
    return {"assessor": ASSESSOR, "criteria_sha256": contract.get("criteria_sha256"), "outputs": assessed,
            **({"roles": roles} if roles else {})}


def freeze_claim_bindings(conn, contract, bound, declarations, *, chemistry, criteria=None):
    """Freeze the endpoint's owner before dispatch, including the output slots of a generator."""
    if criteria and criteria.get("confidence_gates"):
        contract["confidence_gates"] = frozen_confidence_gates(criteria, upcasters.GATE_READING)
        contract["confidence_gate_reading"] = upcasters.GATE_READING
    if criteria:
        from .scientific_readings import frozen_criteria
        try:
            contract["criteria_rules"] = criteria_rules(frozen_criteria(criteria), contract.get("confidence_gates", ()))
        except (ArithmeticError, ValueError):
            pass  # Criteria that do not compile are admitted as before, and compiled where they are read.
    rules = contract.get("required_claims") or {}
    if not rules:
        return
    declared_roles = {d["name"]: d["source_roles"] for d in declarations if d.get("source_roles") is not None}
    port_roles = {d["name"]: set(bound if d.get("source_roles") is None else d["source_roles"]) for d in declarations}
    cohort_ports = {d["name"]: port_roles[d["name"]] for d in declarations if d["kind"].removeprefix("file:") in COHORT_KINDS}
    dependencies = {port: dict(clauses) for port, clauses in (contract.get("claim_dependencies") or {}).items()}
    observations = {}
    bindings = {}
    for name, rule in rules.items():
        if not isinstance(rule, dict):
            continue
        endpoint = rule.get("output_name", rule.get("output"))
        roles = port_roles.get(endpoint, bound)
        metric = rule.get("metric_id", name)
        declared_claims = (contract.get("claim_dependencies") or {}).get(endpoint, {})
        owners = [clause for clause in declared_claims.values() if metric in clause.get("metrics", ())]
        if not owners and name in declared_claims and not declared_claims[name].get("metrics"):
            owners = [declared_claims[name]]
        if owners:
            roles = {role for clause in owners for field in ("required_roles", "optional_roles")
                     for role in clause.get(field, ())}
        consumed = {role: bound[role] for role in roles if role in bound}
        key = tuple(sorted(consumed.items()))
        if key not in observations:
            observations[key] = _input_subjects(conn, consumed, chemistry)
        upstream, subjects = observations[key]
        # A separately published reading can address a generated cohort when it shares
        # the inputs that produced that cohort. Other output ports keep their own scope.
        generated = [port for port, source_roles in cohort_ports.items()
                     if port == endpoint or rule.get("scope_type") == "conformer"
                     or (not owners and source_roles <= consumed.keys())]
        binding = _bind_rule(contract, name, rule, cohort_outputs=generated, upstream=upstream,
                             subjects=subjects, chemistry=chemistry, inputs=consumed)
        if owners or endpoint in declared_roles:
            binding["support_refs"] = sorted(set(consumed.values()))
            if name in declared_claims and not declared_claims[name].get("metrics"):
                dependencies[endpoint][name] = dict(declared_claims[name], metrics=[metric])
        bindings[name] = binding
    contract["claim_bindings"] = bindings
    if dependencies:
        contract["claim_dependencies"] = dependencies


def admission_claim_bindings(conn, admission):
    """The admission as its claims are read. One that did not record its claim bindings is bound from its inputs."""
    from functools import partial
    return upcasters.unrecorded_claim_bindings(admission, partial(_bind_sealed_inputs, conn))


def _bind_sealed_inputs(conn, admission):
    """Replay old receipts from their sealed input instances, without editing historical admissions."""
    contract = admission["science_contract"]
    from .v62_sources import permits_evidence_io
    if not permits_evidence_io(conn):
        return admission
    bound = {i["role"]: i["artifact_ref"] for i in admission["inputs"]}
    target = bound.get(contract.get("target_role"))
    criteria = bound.get(contract.get("criteria_role"))
    chemistry = None
    if criteria and target:
        from adapters.scientific.method_contracts import binding_context
        assets = ArtifactService(conn)
        try:
            spec, rule = assets.read_json(target), assets.read_json(criteria)
            chemistry, _ = binding_context(rule, spec)
        except (GxError, OSError, ValueError):
            pass
    contract = dict(contract)
    freeze_claim_bindings(conn, contract, bound, admission.get("output_declarations", ()), chemistry=chemistry)
    return dict(admission, science_contract=contract)


def _output_subjects(outputs, read, binding):
    subjects = []
    for output, media, load in outputs:
        if output["output_name"] not in binding.get("cohort_outputs", ()):
            continue
        try:
            cohort = read(output["output_name"], "json/1", media, load)
        except (GxError, OSError, ValueError, RecursionError):
            continue
        subjects.extend(_cohort_subjects(cohort, output, binding.get("chemistry")))
    return subjects


def assess_required_claims(admission, outputs, *, worker_state=None, scientific_receipt=None):
    """Measure registered output endpoints once, before sealing the Job's scientific settlement."""
    contract = (admission or {}).get("science_contract") or {}
    rules = {name: rule for name, rule in (contract.get("required_claims") or {}).items()
             if isinstance(rule, dict)}
    if not rules:
        return []
    from dataclasses import replace
    from decimal import Decimal
    from . import scientific_units, v621_metrics
    from .scientific_readings import Criterion, Reading, Scale, assess
    from .v62_evidence import _fact

    declarations = {d["name"]: d for d in admission.get("output_declarations", ())}
    pins = {item["role"]: item["artifact_ref"] for item in admission["inputs"]}
    decision_inputs = {pins[role] for role in (contract.get("criteria_role"), contract.get("target_role")) if role in pins}
    capability = admission["capability"]
    outputs = list(outputs)
    documents = {}

    def read(name, reader, media, load):
        key = (name, reader)
        if key not in documents:
            documents[key] = v621_metrics._read(load(), reader, name, media)
        return documents[key]

    bindings = contract.get("claim_bindings") or {}
    rows = []
    for name, rule in rules.items():
        binding = bindings.get(name)
        if binding is None:
            # Pre-binding admissions retain only their declared ports. Do not invent an input owner.
            cohort_outputs = [n for n, d in declarations.items() if d["kind"].removeprefix("file:") in COHORT_KINDS]
            binding = _bind_rule(contract, name, rule, cohort_outputs=cohort_outputs, upstream=False,
                subjects=(), chemistry=(scientific_receipt or {}).get("layer1_frozen_intent", {}).get("chemistry"), inputs=pins)
        verifier_failed = bool((scientific_receipt or {}).get("evaluation_error"))
        if binding["reader"] != "output" and not worker_state and not verifier_failed:
            continue
        metric = rule.get("metric_id", name)
        output_name = rule.get("output_name", rule.get("output"))
        scope = binding["scope"]
        expected = rule.get("expected", rule.get("threshold"))
        support = binding.get("support_refs", sorted(decision_inputs))
        criteria_ref = pins.get(contract.get("criteria_role"))
        row = dict(dimension=name, required_claim=True, metric_id=metric, scope=scope, operator=rule.get("operator", "=="),
                   threshold=expected, threshold_unit=rule.get("unit"), threshold_quantity_kind=rule.get("quantity_kind"),
                   status="UNASSESSED", value=None, criteria_sha256=contract.get("criteria_sha256"),
                   target_spec_sha256=contract.get("target_spec_sha256"), capability=f"{capability['id']}@{capability['version']}",
                   eval_role="observation", job_id=admission["job_id"], dependency_refs=support,
                   criteria_source_ref=criteria_ref if criteria_ref in support else None)
        row.update(adapter_version=contract.get("version"), claim_binding_id=binding["binding_id"],
                   scope_type=binding["scope_type"], assessor=CLAIM_ASSESSOR)
        if "reason" in rule:
            row["reason"] = rule["reason"]
        if output_name:
            row["output_name"] = output_name
        if worker_state:
            in_flight = worker_state in IN_FLIGHT_JOB_STATES
            row.update(worker_state=worker_state,
                       **({"in_flight": True} if in_flight else {}),
                       missing_reasons=["worker_in_flight" if in_flight else "worker_produced_no_reading"])
        matches = []
        for output, media_type, read_bytes in outputs:
            actual_name = output["output_name"]
            if output_name is not None and actual_name != output_name:
                continue
            decl = declarations.get(output.get("declaration_name"))
            if not decl or output.get("runner_sha256", output["sha256"]) != output["sha256"]:
                continue
            specifications = decl.get("metric_specs") or {}
            declared, spec = metric, specifications.get(metric, {})
            selector = rule.get("pointer")
            if selector is not None and not spec:
                candidates = [(n, d) for n, d in specifications.items() if selector in (d.get("pointer"), d.get("result_pointer"))]
                declared, spec = candidates[0] if len(candidates) == 1 else (metric, {})
            registered = bool(spec) and (selector is None or selector in (spec.get("pointer"), spec.get("result_pointer")))
            reader = spec.get("reader", "json/1")
            pointer = rule.get("pointer", spec.get("pointer", "/" + str(metric).replace("~", "~0").replace("/", "~1")))
            if not isinstance(pointer, str) or not pointer.startswith("/") or not isinstance(scope, dict):
                continue
            if reader == "json/1" and not _json_output(media_type, actual_name):
                continue
            try:
                document = read(actual_name, reader, media_type, read_bytes)
                if registered:
                    endpoint = v621_metrics.bound_reading(
                        spec, document, admission.get("parameters", {}), output.get("source_inputs", ()))
                    observed_scope = {k: _fact(document, path) for k, path in spec.get("scope", {}).items()}
                else:
                    endpoint = _fact(document, pointer)
                    endpoint = endpoint if isinstance(endpoint, dict) else {"value": endpoint}
                    observed_scope = endpoint.get("scope", document.get("scope", {}) if isinstance(document, dict) else {})
                if not isinstance(observed_scope, dict):
                    continue
                pinned_subjects = binding.get("subjects", ())
                if len(pinned_subjects) == 1:
                    # A single bound input owns this output even when the worker omits a redundant label.
                    observable = {k: v for k, v in observed_scope.items() if k in SUBJECT_FIELDS}
                    if not _scope_matches(observable, pinned_subjects[0], binding.get("chemistry")):
                        continue
                    observed_scope = {**pinned_subjects[0], **observed_scope}
                if not scope.keys() <= observed_scope.keys() or not _scope_matches(
                        scope, observed_scope, binding.get("chemistry")):
                    continue
                bound_scope = scope or ({k: v for k, v in observed_scope.items() if k in SUBJECT_FIELDS}
                                        if binding["scope_type"] == "conformer" else scope)
                value = endpoint.get("value")
                observed_value = v621_metrics.comparison_value(endpoint) if registered else value
                if isinstance(value, Decimal):
                    value = scientific_units.worker_scalar(value)
                # A registered endpoint is read on the scale its output recorded when it was published.
                # Any other reading, and an output published before that record, states its own unit.
                scales = (output.get("metric_scales") or {}).get("metrics", {})
                scale = (Scale.recorded(scales[declared]) if registered and declared in scales else
                         Scale.stated(endpoint.get("unit", rule.get("source_unit")), endpoint.get("quantity_kind")))
                unit = scale.written
                kind = scale.kind or scientific_units.intrinsic_kind(scale.unit)
                display = endpoint["display"] if registered else (
                    f"{value} {unit}" if value is not None and unit else None)
                matches.append(dict(value=value, unit=unit, quantity_kind=kind, output_name=actual_name,
                    scope=bound_scope, raw_display=display, comparison_value=(str(observed_value) if registered else value),
                    comparison_unit=scale.unit,
                    **({"reported_raw_value": json.loads(json.dumps(endpoint["raw_value"], default=scientific_units.worker_scalar)),
                        "reported_raw_pointer": pointer + "/raw_value"}
                       if not registered and "raw_value" in endpoint else {}),
                    **({"operation": endpoint["op"], "source_selectors": endpoint["selectors"]} if registered else {}),
                    source_artifact_ref=output.get("artifact_ref"), source_pointer=pointer, source_sha256=output["sha256"],
                    status=assess(Reading(observed_value, replace(scale, kind=kind)), Criterion.frozen(rule)),
                    **({"missing_reasons": ["QUANTITY_KIND_UNKNOWN"]} if rule.get("quantity_kind") and not kind else {})))
            # An output its reader cannot decode, malformed or nested deeper than the reader reads, is unavailable.
            except (GxError, KeyError, IndexError, TypeError, ValueError, ArithmeticError, OSError, RecursionError):
                continue
        if len(matches) == 1:
            row.update(matches[0])
        elif not worker_state:
            row["missing_reasons"] = ["endpoint_ambiguous" if matches else "scoped_endpoint_unavailable"]
        row["measured_state"] = row["status"]
        if binding["scope_type"] == "conformer":
            subjects = binding.get("subjects")
            if subjects is None:
                if worker_state in IN_FLIGHT_JOB_STATES:
                    continue
                subjects = _output_subjects(outputs, read, binding)
            selector = {k: v for k, v in row["scope"].items() if k in SUBJECT_FIELDS}
            hits = [s for s in subjects if _scope_matches(selector, s, binding.get("chemistry"))]
            row["bound_evaluations"] = hits
            row["binding_outputs"] = {s["cohort_output"]: s["cohort_sha256"] for s in hits
                                      if not s.get("cohort_ref") and s.get("cohort_output")}
            row["dependency_refs"] = sorted(
                set(row["dependency_refs"])
                | {s["cohort_ref"] for s in hits if s.get("cohort_ref")}
                | {s["conformer_artifact_ref"] for s in hits if s.get("conformer_artifact_ref")}
            )
            if len(hits) == 1 and hits[0].get("conformer_relation") == "new_conformer":
                derived = hits[0]
                row.update(
                    candidate=derived["candidate"],
                    canonical_entity_key=derived["canonical_entity_key"],
                    conformer_structure_sha256=derived["conformer_structure_sha256"],
                    conformer_artifact_ref=derived["conformer_artifact_ref"],
                    conformer_relation="new_conformer",
                    parent_candidate_ref=derived["parent_candidate_ref"],
                    lineage_chain=derived["lineage_chain"],
                )
            if len(hits) != 1:
                row.update(measured_state=row["status"], status="UNASSESSED", note="candidate_scope_unresolved",
                           missing_reasons=[*row.get("missing_reasons", ()), "candidate_scope_unresolved"])
        rows.append(row)
    return rows


def replay_required_claims(conn, run_id, job_id, *, sealed=None, through_cursor=None):
    """Old successful Jobs may have frozen declarations and original outputs but no prepared verdict."""
    from functools import partial
    from .v62_sources import permits_evidence_io
    sealed = sealed or manifest.read_manifest(conn, job_id)
    rules = (sealed["admission"].get("science_contract") or {}).get("required_claims") or {}
    if not rules:
        return []
    outputs = []
    coordinate_receipt = None
    if permits_evidence_io(conn):
        assets = ArtifactService(conn)
        entries, _ = recorded_outputs(conn, run_id, job_id, check_publications=True, record=sealed)
        for item in entries:
            ref = item["artifact_ref"]
            outputs.append((item, assets.describe(ref)["media_type"],
                            partial(assets.read_bytes, ref, expected_sha256=item["sha256"])))
        coordinate = (sealed.get("completion") or {}).get("sci_verification_receipt")
        if coordinate and any(item["kind"] in {"gx_candidate_cohort", "candidate_cohort"} for item in entries):
            from .evidence_audit_closeout import _load_published_json
            ref = coordinate["artifact_ref"]
            if through_cursor is None or conn.execute("""SELECT 1 FROM events WHERE run_id=? AND subject_id=?
                    AND kind='artifact.published' AND event_id<=?""", (run_id, ref, through_cursor)).fetchone():
                coordinate_receipt = _load_published_json(conn, assets, run_id, ref, coordinate.get("sha256"))
    return assess_required_claims(sealed["admission"], outputs, scientific_receipt=coordinate_receipt)


def bind_claim_dependencies(declarations, inputs, *, resolve_endpoints=None):
    """Pin each claim's input roles and any producer metric IDs named by input_endpoints.

    When `resolve_endpoints` is provided and an input role omits `input_endpoints`, a
    single provable upstream endpoint is attached automatically while multi-endpoint
    ambiguity remains explicit for EvidenceQuery.
    """
    by_role = {item["role"]: item for item in inputs}
    claims = {}
    for name, item in declarations.items():
        required = item.get("required_roles", ())
        roles = [*required, *item.get("optional_roles", ())]
        inputs_bound = []
        for role in roles:
            if role not in by_role:
                continue
            pin = {key: by_role[role][key] for key in ("role", "artifact_ref", "sha256")}
            if purpose := item.get("input_purposes", {}).get(role):
                pin["purpose"] = purpose
            endpoints = item.get("input_endpoints", {}).get(role, [])
            if isinstance(endpoints, str):
                endpoints = [endpoints]
            if not endpoints and resolve_endpoints is not None:
                inferred = list(resolve_endpoints(pin["artifact_ref"]) or ())
                if len(inferred) == 1:
                    endpoints = inferred
            inputs_bound.extend([dict(pin, endpoint=endpoint) for endpoint in endpoints] or [pin])
        claims[name] = {
            "inputs": inputs_bound,
            "missing_roles": [role for role in required if role not in by_role],
            "metrics": item.get("metrics", []),
            **({"activity_output": True} if item.get("activity_output") else {}),
            **({"empty_population": item["empty_population"]} if item.get("empty_population") else {}),
        }
    return claims


def bind_published(admission, outputs):
    """Bind finalized Job outputs to their admitted declarations before sealing completion."""
    if admission and "output_declarations" in admission:
        from . import scientific_readings
        plugin = scientific_readings.provider(admission)
        for item in outputs:
            item.update(_binding(admission, item))
            port = next(d for d in admission["output_declarations"] if d["name"] == item["declaration_name"])
            if port.get("metric_specs"):
                item["metric_scales"] = scientific_readings.published_scales(port, plugin)
            declared = (admission.get("science_contract", {}).get("claim_dependencies") or {}).get(port["name"], {})
            if declared:
                item["claim_dependencies"] = bind_claim_dependencies(declared, admission["inputs"])
            endpoints = endpoint_dependencies(port, admission["inputs"], declared)
            if endpoints:
                item["endpoint_dependencies"] = endpoints


def _frozen_nature(admission, output):
    if "output_declarations" not in admission:
        return "unclassified"
    binding = _binding(admission, output)
    if any(output.get(k) != value for k, value in binding.items()):
        raise SchemaInvalid("Completed output binding differs from its admitted declaration and input pins")
    return binding["nature"]


def _publication(conn, run_id, ref):
    row = conn.execute(
        "SELECT e.event_id,e.payload_json,json_extract(e.payload_json,'$.source_role') AS source_role,"
        "a.sha256,a.origin,a.kind,a.task_id,a.job_id,a.bytes,a.media_type,a.rel_path FROM events e "
        "JOIN artifacts a ON a.artifact_ref=e.subject_id AND a.run_id=e.run_id "
        "WHERE e.subject_kind='artifact' AND e.subject_id=? AND e.kind='artifact.published' "
        "AND e.run_id=? AND a.published=1 ORDER BY e.event_id LIMIT 1", (ref, run_id)).fetchone()
    if not row:
        raise ScopeDenied("Cited artifact has no publication in the selected run")
    published = json.loads(row["payload_json"])
    fields = ("sha256", "kind", "origin", "bytes", "task_id", "media_type", "rel_path")
    if published.get("artifact_ref") != ref or any(published.get(k) != row[k] for k in fields):
        raise SchemaInvalid("Artifact record differs from the original publication")
    return row


def recorded_outputs(conn, run_id, job_id, *, check_publications=False, record=None):
    """Read the terminal scientific publications and logs from the sealed execution receipt."""
    if record is None:
        record = manifest.read_manifest(conn, job_id, missing_ok=True)
    if not record:
        return None
    admission, completed = record["admission"], record["completion"]
    if admission["run_id"] != run_id or record["job_id"] != job_id:
        raise ScopeDenied("Output inventory is outside the selected run")
    if not completed or completed["status"] != "SUCCEEDED":
        return None
    scientific = []
    for output in completed["outputs"]:
        if check_publications:
            pub = _publication(conn, run_id, output["artifact_ref"])
            if (pub["origin"] != "JOB_OUTPUT" or pub["job_id"] != job_id or pub["kind"] != output["kind"]
                    or pub["sha256"] != output["sha256"] or pub["bytes"] != output["bytes"]):
                raise SchemaInvalid("Published artifact differs from the completed Job output")
        entry = dict(output, nature=_frozen_nature(admission, output))
        if "recipe_evaluation" in admission:
            entry["recipe_evaluation"] = admission["recipe_evaluation"]
        if output.get("runner_sha256", output["sha256"]) != output["sha256"]:
            entry.update(nature="unclassified", reason="Output lacks a matching detached runner file receipt")
        scientific.append(entry)
    return scientific, completed["logs"]


def published_outputs(conn, run_id, job_id):
    """Short cards for an authorized settled Job. Byte verification occurs on scientific use."""
    receipt = recorded_outputs(conn, run_id, job_id, check_publications=True)
    return [{k: item[k] for k in ("artifact_ref", "sha256", "output_name", "kind", "nature", "recipe_evaluation") if k in item}
            for item in receipt[0]] if receipt else []


def first_publication(conn, sha256):
    """Earliest availability of any copy of these bytes, even before disclosure to the Lead."""
    return conn.execute("SELECT MIN(event_id) FROM events WHERE kind='artifact.published' "
                        "AND json_extract(payload_json,'$.sha256')=?", (sha256,)).fetchone()[0]


def _verify(assets, ref, digest):
    manifest.verify_artifact_pin(assets, _pin(ref, digest))


def _pin(ref, digest):
    return {"artifact_ref": ref, "sha256": digest}


def _unique_pins(pins):
    return [_pin(ref, sha) for ref, sha in sorted({(p["artifact_ref"], p["sha256"]) for p in pins})]


def _known_derivative_or_fixture(conn, digest, cursor):
    return conn.execute(
        "SELECT 1 FROM events WHERE kind='artifact.published' AND event_id<=? "
        "AND json_extract(payload_json,'$.sha256')=? AND (json_extract(payload_json,'$.origin') "
        "IN ('JOB_OUTPUT','HOST_PUT') OR json_extract(payload_json,'$.kind') IN ('synthetic_observation','test_fixture') "
        "OR json_extract(payload_json,'$.source_role') IN ('fixture','test_fixture','synthetic_fixture',"
        "'model_prediction','prediction','engineering_failure','execution_failure','module_suggestion')) "
        "LIMIT 1", (cursor, digest)).fetchone() is not None


def _dependency_axes(acquisition):
    deps, unknown = {}, []
    for axis in AXES:
        item = acquisition.get(axis)
        if item is None:
            deps[axis] = []
            unknown.append(axis)
        elif item == [] and axis in {"publication", "processing"}:
            deps[axis] = []  # The source owner expressly records none for this dependency.
        else:
            values = [item] if isinstance(item, str) else item
            if (not isinstance(values, list) or not values
                    or any(not isinstance(s, str) or not s.strip() or s != s.strip() for s in values)
                    or len(values) != len(set(values))):
                raise SchemaInvalid(f"Acquisition {axis} requires distinct stable identifiers or null for unknown")
            deps[axis] = sorted(s for s in values if s.casefold() not in UNKNOWN)
            if len(deps[axis]) < len(values):
                unknown.append(axis)
    if not (deps["acquisition"] or deps["source"]):
        raise SchemaInvalid("An acquisition requires an identified acquisition or versioned source")
    return deps, unknown


def acquisition_activity(dependencies):
    identifiers = dependencies.get("acquisition")
    if identifiers:
        return "acquisition:" + ids.sha256_of_obj([dependencies.get("source", []), identifiers])
    return None


def observation_identity(conn, run_id, scope, source, activity):
    """New activities may share a source and bytes. Replay a previously bound legacy activity in place."""
    components = [run_id, scope, source]
    legacy_key = "v6-observation:" + ids.sha256_of_obj(components)
    previous = store.stored_response(conn, legacy_key)
    if activity and (not previous or activity != acquisition_activity(
            previous.get("acquisition", {}).get("dependencies", {}))):
        key = "v6-observation:" + ids.sha256_of_obj([*components, activity])
        return key, store.stored_response(conn, key)
    return legacy_key, previous


def acquisition_receipt(conn, run_id, artifact_ref, acquisition, *, scope="run", source_id="", prepared_identity=None, acquired_job=None):
    """The trusted observation ingress binds source-owner metadata to exact ingested bytes."""
    from . import v621_policy, v622_sources
    governed = v621_policy.current(conn, run_id)
    allowed = {*AXES, "data_refs", "applicability", "derived_from"}
    if governed:
        allowed.update(("sha256", "transformation"))
    if not isinstance(acquisition, dict) or acquisition.keys() - allowed:
        raise SchemaInvalid("Acquisition describes data, acquisition, sample, source, publication, processing, "
                            "sampling, applicability and data_refs")
    pub = _publication(conn, run_id, artifact_ref)
    if acquired_job is not None:
        if (pub["origin"] != "JOB_OUTPUT" or pub["job_id"] != acquired_job["job_id"] or
                artifact_ref != acquired_job["artifact_ref"] or pub["sha256"] != acquired_job["sha256"]):
            raise SchemaInvalid("The original must be the verified original output of its acquisition Job")
    elif pub["origin"] != "INGEST" or pub["job_id"] or pub["task_id"] or pub["kind"] in FIXTURES:
        raise SchemaInvalid("Only original ingested measurements may receive an acquisition receipt")
    elif _known_derivative_or_fixture(conn, pub["sha256"], pub["event_id"]):
        raise SchemaInvalid("The same bytes were already published as a Job, host output or fixture; cite that original")
    assets = ArtifactService(conn)
    from .v6_goal import _is_json_artifact
    if _is_json_artifact(pub):
        document = assets.read_json(artifact_ref)
    else:
        _verify(assets, artifact_ref, pub["sha256"])
        document = None
    measurement_schema = document.get("schema") if isinstance(document, dict) else None
    if not isinstance(measurement_schema, str) or not measurement_schema.strip():
        measurement_schema = None
    deps, unknown = _dependency_axes(acquisition)
    applicability = acquisition.get("applicability")
    if applicability is not None and (not isinstance(applicability, str) or not applicability.strip()):
        raise SchemaInvalid("Acquisition applicability must identify the scientific scope")
    derived = acquisition.get("derived_from", [])
    if not isinstance(derived, list) or ("derived_from" in acquisition and not derived):
        raise SchemaInvalid("derived_from must identify immutable parent data")
    if derived and not deps["processing"]:
        raise SchemaInvalid("A derived material requires a processing or transformation identifier")
    pinned_parents = []
    for parent in derived:
        if (not isinstance(parent, dict) or set(parent) != {"artifact_ref", "sha256"}
                or not isinstance(parent["artifact_ref"], str) or not isinstance(parent["sha256"], str)):
            raise SchemaInvalid("Each derived parent requires an artifact_ref and SHA-256")
        parent_info = classify(conn, run_id, parent["artifact_ref"], scope=scope)
        if (parent_info["sha256"] != parent["sha256"] or parent["sha256"] == pub["sha256"]
                or parent_info["record_kind"] not in {"supplied_observation", "derived_input"}
                or not parent_info["original_observations"]):
            raise SchemaInvalid("A derived parent must identify a distinct acquired input in the same scope")
        pinned_parents.append(_pin(parent["artifact_ref"], parent["sha256"]))
    if not derived and conn.execute(
        "SELECT 1 FROM events WHERE kind='v6.observation.added' AND json_extract(payload_json,'$.sha256')=? "
        "AND json_type(payload_json,'$.acquisition.derived_from')='array' LIMIT 1", (pub["sha256"],)
    ).fetchone():
        raise SchemaInvalid("Previously registered derived bytes cannot become a new original observation")
    if len(_unique_pins(pinned_parents)) != len(pinned_parents):
        raise SchemaInvalid("Derived source pins must be distinct")
    refs = acquisition.get("data_refs", [])
    if (not isinstance(refs, list) or not all(isinstance(r, str) and r for r in refs)
            or len(refs) != len(set(refs)) or artifact_ref in refs):
        raise SchemaInvalid("Applicable data_refs must be distinct original input artifact references")
    inputs = []
    for ref in refs:
        source = _publication(conn, run_id, ref)
        if source["origin"] != "INGEST" or source["task_id"] or source["job_id"] or source["kind"] in FIXTURES:
            raise ScopeDenied("Applicable input must be an ingested source in this run")
        if _known_derivative_or_fixture(conn, source["sha256"], source["event_id"]):
            raise SchemaInvalid("An output or fixture alias cannot identify an original experimental sample")
        prior_scopes = {r[0] for r in conn.execute(
            "SELECT DISTINCT json_extract(payload_json,'$.scope') FROM events WHERE run_id=? "
            "AND kind='v6.observation.added' AND json_extract(payload_json,'$.artifact_ref')=?", (run_id, ref))}
        if prior_scopes and not prior_scopes.intersection({"run", scope.removeprefix("branch:")}):
            raise ScopeDenied("Applicable input was supplied outside the observation's scope")
        _verify(assets, ref, source["sha256"])
        inputs.append(_pin(ref, source["sha256"]))
    identity = prepared_identity
    if governed:
        if identity is None:
            identity = v622_sources.prepare(conn, run_id, source_id, acquisition, pub["sha256"], pub["media_type"], ref=artifact_ref)
        elif identity["artifact_sha256"] != pub["sha256"]:
            raise SchemaInvalid("Source identity proof refers to another artifact")
    return {"schema": "gx.acquisition/1", **_pin(artifact_ref, pub["sha256"]), "dependencies": deps,
            **({"archive_job": {k: acquired_job[k] for k in ("job_id", "descriptor_ref", "completion_sha256")}}
               if acquired_job is not None else {}),
            **({"source_identity": identity} if identity is not None else {}),
            "unknown_dependencies": unknown, "applicability": applicability, "measurement_schema": measurement_schema,
            "data_refs": _unique_pins(inputs),
            **({"schema": "gx.acquisition/2", "derived_from": _unique_pins(pinned_parents)} if derived else {})}


def _base(conn, ref, pub):
    return {**_pin(ref, pub["sha256"]), "nature": "unclassified", "record_kind": "unclassified",
            "job_id": pub["job_id"], "first_event_id": first_publication(conn, pub["sha256"]),
            "dependencies": {k: [] for k in AXES}, "unknown_dependencies": list(AXES),
            "data_refs": [], "original_observations": [], "upstream_natures": [], "applicability_scopes": [],
            "independence_complete": False, "reason": "No pinned declaration or original acquisition receipt"}


def _observation(conn, run, ref, pub, scope, cursor, result, read, *, archive_job=None):
    if pub["kind"] in FIXTURES or pub["source_role"] in {"fixture", "test_fixture", "synthetic_fixture"}:
        result.update(record_kind="test_fixture", reason="Original publication identifies a test fixture")
        return
    if archive_job is None and (pub["origin"] != "INGEST" or pub["task_id"]):
        return
    records = conn.execute(
        "SELECT event_id,payload_json FROM events WHERE run_id=? AND kind='v6.observation.added' AND event_id<=? "
        "AND json_extract(payload_json,'$.artifact_ref')=? AND json_extract(payload_json,'$.scope') IN ('run',?) "
        "AND json_type(payload_json,'$.acquisition')='object' ORDER BY event_id",
        (run, cursor, ref, scope.removeprefix("branch:")))
    versions = {}
    for row in records:
        event = json.loads(row["payload_json"])
        receipt = event["acquisition"]
        if (receipt.get("schema") not in {"gx.acquisition/1", "gx.acquisition/2"} or receipt.get("artifact_ref") != ref
                or event["sha256"] != pub["sha256"] or receipt.get("sha256") != pub["sha256"]):
            raise SchemaInvalid("Acquisition receipt identifies different measurement bytes")
        if archive_job is not None and (receipt.get("archive_job") or {}).get("completion_sha256") != archive_job:
            continue
        versions.setdefault(ids.sha256_of_obj(receipt), (row["event_id"], receipt))
    if len(versions) != 1:
        if versions:
            result.update(record_kind="conflicting_acquisition",
                          reason="Conflicting acquisition receipts for the same original publication")
        return
    (event_id, receipt), = versions.values()
    identity = receipt.get("source_identity") or {}
    if "revision" in identity or "external_source" in identity:
        # Preserve the distinction between matching bytes, the accession and the archive revision.
        result["source_identity"] = identity
    deps = {k: set(v) for k, v in receipt["dependencies"].items()}
    deps["data"].add("sha256:" + pub["sha256"])
    derived = receipt.get("derived_from", [])
    sources = [] if derived else [_pin(ref, pub["sha256"])]
    upstream, scopes = set(), set()
    unknown = set(receipt["unknown_dependencies"])
    complete = not unknown and bool(receipt["applicability"])
    if receipt["applicability"]:
        scopes.add(receipt["applicability"])
    parents = _unique_pins([*receipt["data_refs"], *derived])
    derived_refs = {pin["artifact_ref"] for pin in derived}
    originals_grounded = True
    data_refs = list(parents)
    for pin in parents:
        # An acquisition can reference an earlier sampled material, e.g. an
        # aliquot of the same specimen. Keep that lineage as recorded at supply.
        source = read(pin["artifact_ref"], event_id - 1)
        if pin["artifact_ref"] in derived_refs:
            originals_grounded = originals_grounded and source.get("original_inputs_grounded", False)
        if source["sha256"] != pin["sha256"]:
            raise SchemaInvalid("Applicable data differ from the acquisition receipt")
        deps["data"].add("sha256:" + pin["sha256"])
        if source["record_kind"] in {"supplied_observation", "derived_input"}:
            for axis in AXES:
                deps[axis].update(source["dependencies"][axis])
            sources.extend(source["original_observations"])
            data_refs.extend(source["data_refs"])
            scopes.update(source["applicability_scopes"])
            upstream.update([source["nature"], *source["upstream_natures"]])
            unknown.update(source["unknown_dependencies"])
            complete = complete and source["independence_complete"]
        elif source["record_kind"] in {"test_fixture", "conflicting_acquisition"}:
            complete = False
            unknown.update(AXES)
    if "original_inputs_grounded" in result:
        result["original_inputs_grounded"] = originals_grounded
    result.update(nature="analysis" if derived else "observed",
                  record_kind="derived_input" if derived else "supplied_observation",
                  dependencies={k: sorted(v) for k, v in deps.items()},
                  measurement_schema=receipt.get("measurement_schema"),
                  unknown_dependencies=sorted(unknown), data_refs=_unique_pins(data_refs),
                  applicability_scopes=sorted(scopes), upstream_natures=sorted(upstream),
                  original_observations=_unique_pins(sources),
                  independence_complete=complete and len(scopes) == 1,
                  reason=("Versioned transformation of acquired input bytes" if derived else
                          "Verified archive Job and acquisition receipt on the original bytes" if archive_job else
                          "Verified operator acquisition receipt on the original ingested bytes"))


def classify(conn, run_id, artifact_ref, *, scope="run", through_event=None):
    """Replay output and original-source provenance as of the supplied monotonic cursor."""
    assets = ArtifactService(conn)
    latest = conn.execute("SELECT COALESCE(MAX(event_id),0) FROM events").fetchone()[0]
    cache = {}

    from . import v621_policy
    frozen_scope = v621_policy.enabled(conn, run_id)

    def read(ref, cursor, source_scope=scope):
        key = (ref, cursor, source_scope)
        if key in cache:
            return cache[key]
        pub = _publication(conn, run_id, ref)
        if pub["event_id"] > cursor:
            raise ScopeDenied("Artifact publication falls after the frozen context")
        _verify(assets, ref, pub["sha256"])
        result = _base(conn, ref, pub)
        if frozen_scope:
            result["original_inputs_grounded"] = False
        from . import successor
        if (pub["origin"] == "INGEST" and
                (origin := successor.transferred_output(conn, run_id, ref, cursor))):
            result.update(nature=origin["nature"], source_output=origin,
                          record_kind=(origin["record_kind"] if origin["record_kind"] in {"test_fixture", "ambiguous_transfer"}
                                       else "transferred_output"),
                          reason=("Historical successor slots with different origins share this artifact reference"
                                  if origin["record_kind"] == "ambiguous_transfer" else
                                  "Previously published named output selected at successor admission"))
            result["dependencies"]["data"].append("sha256:" + pub["sha256"])
        elif pub["kind"] == "derived_transform":
            from . import python_transform, v62_sources
            rec = python_transform.transform_record(conn, run_id, ref)
            parent_pins = []
            upstream_natures = set()
            if rec:
                for pref in rec.get("parent_artifact_refs", ()):
                    psha = (rec.get("parent_sha256s") or {}).get(pref)
                    if psha:
                        parent_pins.append(_pin(pref, psha))
                    try:
                        pinfo = read(pref, cursor, source_scope)
                        if pinfo.get("nature") and pinfo["nature"] != "unclassified":
                            upstream_natures.add(pinfo["nature"])
                        upstream_natures.update(pinfo.get("upstream_natures") or ())
                    except Exception:
                        if v62_sources.is_community_lead_artifact(conn, run_id, pref):
                            upstream_natures.add("community_lead")
            result.update(
                nature="analysis",
                record_kind="derived_transform",
                data_refs=_unique_pins(parent_pins),
                upstream_natures=sorted(upstream_natures),
                reason="Derived data transformation via gx_python_transform; not a scientific model prediction or experimental observation",
            )
            if "community_lead" in upstream_natures:
                result["original_inputs_grounded"] = False
                result["independence_complete"] = False
            result["dependencies"]["data"].append("sha256:" + pub["sha256"])
        elif not pub["job_id"]:
            from . import v62_sources
            _observation(conn, run_id, ref, pub, source_scope, cursor, result,
                         lambda parent, at: read(parent, at, source_scope))
            if (
                v62_sources.is_community_lead_artifact(conn, run_id, ref, kind=pub["kind"], media_type=pub["media_type"])
                or "community_lead" in result.get("upstream_natures", ())
            ):
                result["nature"] = "community_lead"
                result["original_inputs_grounded"] = False
                result["independence_complete"] = False
                result["upstream_natures"] = sorted(set(result.get("upstream_natures") or ()) | {"community_lead"})
        elif record := manifest.read_manifest(conn, pub["job_id"], missing_ok=True):
            # Consumption of a report in another scope cannot add a sibling's acquisition
            # to the Job. Rebuild its input provenance using its actual admission owner.
            producer_scope = source_scope
            if frozen_scope:
                producer_scope = record["admission"]["owner"].get("branch_id") or "run"
            def read_input(parent, at):
                return read(parent, at, producer_scope)
            _classify_job(conn, run_id, pub, ref, record, result, read_input)
            from . import acquired_material
            declaration = acquired_material.declared(record)
            if declaration and result.get("output_name") == declaration["name"]:
                _observation(conn, run_id, ref, pub, source_scope, cursor, result, read_input,
                             archive_job=record["manifest_hash"])
        cache[key] = result
        return result

    return read(artifact_ref, latest if through_event is None else min(through_event, latest))


def _classify_job(conn, run_id, pub, ref, record, result, read):
    admission, completion = record["admission"], record["completion"]
    if admission["run_id"] != run_id:
        raise ScopeDenied("Scientific output belongs to another Job run")
    if not completion or completion["status"] != "SUCCEEDED":
        if completion and completion["status"] in {"FAILED", "CANCELLED"}:
            result["record_kind"] = "execution_failure"
        result["reason"] = "Job has no successful scientific completion"
        return
    item = next((o for o in completion["outputs"] if o["artifact_ref"] == ref), None)
    if not item:
        result["reason"] = "Artifact is absent from the completed scientific outputs"
        return
    if (pub["origin"] != "JOB_OUTPUT" or item["sha256"] != pub["sha256"]
            or item["kind"] != pub["kind"] or item["bytes"] != pub["bytes"]
            or item.get("runner_sha256", item["sha256"]) != item["sha256"]):
        raise SchemaInvalid("Actual output does not match its completed Job and runner receipts")
    from . import v62_sources
    nature = _frozen_nature(admission, item)
    cap_id = (admission.get("capability") or {}).get("capability_id")
    is_community = v62_sources.is_community_lead_metadata(kind=pub["kind"], capability_id=cap_id) or v62_sources.is_community_lead_artifact(
        conn, run_id, ref, kind=pub["kind"], job_id=pub["job_id"], media_type=pub["media_type"]
    )
    if is_community:
        nature = "community_lead"
    fixture = admission["reproducibility"]["level"] == "deterministic_synthetic_cpu"
    result.update(record_kind="test_fixture" if fixture else "job_output", nature=nature,
                  admission_sha256=record["admission_hash"], completion_sha256=record["manifest_hash"],
                  capability=admission["capability"], output_name=item["output_name"])
    if nature == "unclassified":
        result["reason"] = "This Job has no verified output nature declaration"
        result["data_refs"] = _unique_pins(admission["inputs"])
        result["dependencies"]["data"] = sorted({"sha256:" + p["sha256"] for p in admission["inputs"]})
        return
    # Every parent predates this admission. New source labels cannot change an old Job's lineage.
    original_inputs = item["source_inputs"]
    parents = []
    for entry in original_inputs:
        p = read(entry["artifact_ref"], admission["provenance_cursor"])
        if p["sha256"] != entry["sha256"]:
            raise SchemaInvalid("Scientific source differs from its original Job admission pin")
        parents.append(p)
    deps = {axis: {v for p in parents for v in p["dependencies"][axis]} for axis in AXES}
    deps["data"].update("sha256:" + row["sha256"] for row in original_inputs)
    deps["processing"].add("capability:" + admission["capability"]["sha256"])
    files = admission["source"]["files"]
    if source := (files.get("method_source") or files.get("entry_script")):
        deps["processing"].add("method_source:" + source)
    if files.get("parser"):
        deps["processing"].add("parser:" + files["parser"])
    deps["processing"].update("weights:" + weight["sha256"] for weight in admission["model"]["weights"])
    roles = {v["role"] for v in original_inputs}
    assets = ArtifactService(conn)
    manifest.verify_artifact_pin(assets, admission["input_manifest"])
    for processing_input in admission["inputs"]:
        if processing_input["role"] not in roles:
            manifest.verify_artifact_pin(assets, processing_input)
            deps["processing"].add("input_sha256:" + processing_input["sha256"])
    sources = [s for p in parents for s in p["original_observations"]]
    if nature == "observed":
        sources.append(_pin(ref, pub["sha256"]))
        deps["data"].add("sha256:" + pub["sha256"])
    upstream = {v for p in parents for v in [p["nature"], *p["upstream_natures"]]}
    if nature == "community_lead":
        upstream.add("community_lead")
    unknown = {v for p in parents for v in p["unknown_dependencies"]} if parents else set(AXES)
    if admission.get("external_data_paths"):
        unknown.add("source")
    if fixture or any(p["record_kind"] == "test_fixture" for p in parents):
        result["record_kind"] = "test_fixture"
    if "original_inputs_grounded" in result:
        result["original_inputs_grounded"] = (
            bool(parents) and all(p["original_inputs_grounded"] for p in parents)
            and result["record_kind"] != "test_fixture"
            and nature in {"analysis", "observed"}
            and "model_prediction" not in upstream
            and "community_lead" not in upstream
        )
    scopes = {s for p in parents for s in p["applicability_scopes"]}
    result.update(dependencies={k: sorted(v) for k, v in deps.items()}, unknown_dependencies=sorted(unknown),
                  original_observations=_unique_pins(sources), upstream_natures=sorted(upstream),
                  data_refs=_unique_pins([*original_inputs, *(r for p in parents for r in p["data_refs"])]),
                  applicability_scopes=sorted(scopes), declaration_name=item["declaration_name"],
                  independence_complete=bool(sources) and not unknown and len(scopes) == 1
                      and all(p["independence_complete"] for p in parents)
                      and nature not in {"model_prediction", "community_lead"}
                      and "model_prediction" not in upstream
                      and "community_lead" not in upstream
                      and result["record_kind"] != "test_fixture",
                  reason="Verified output bytes, prospective OutputDecl and admitted source inputs")


def acquired_cohort_pins(conn, run_id, cursor):
    """Previously observed candidate-cohort samples, by original instance and sealed digest."""
    events = conn.execute("""SELECT DISTINCT json_extract(payload_json,'$.artifact_ref'),
            json_extract(payload_json,'$.sha256') FROM events WHERE run_id=? AND event_id<=?
            AND kind='v6.observation.added' AND json_extract(payload_json,'$.scope')='run'
            AND json_extract(payload_json,'$.acquisition.measurement_schema') GLOB 'gx.candidate_cohort/*'
            ORDER BY 1""", (run_id, cursor))
    for ref, digest in events:
        acquisition = classify(conn, run_id, ref, through_event=cursor)
        if acquisition["record_kind"] == "supplied_observation" and acquisition["sha256"] == digest:
            yield ref, digest


def ingest_measurement(conn, run_id, *, source, scope, path, metadata_path, actor, artifact_ref=None,
                       expected_sha256=None, media_type="application/json"):
    """Local operator ingress used by gx-p0 observe, including after prospective registration."""
    from ..orchestration import service
    from . import v6_goal

    def supplied(path):
        path = path.expanduser().resolve()
        if service._forbidden(path) or not path.is_file():
            raise SchemaInvalid("Observation input must be a readable authorized local file")
        with path.open("rb") as stream:
            raw = stream.read(service.MAX_COPIED_INPUT_BYTES + 1)
        if len(raw) > service.MAX_COPIED_INPUT_BYTES:
            raise SchemaInvalid("Observation exceeds the Goal immutable input size bound")
        return raw

    if not conn.execute("SELECT 1 FROM v6_goals WHERE run_id=? AND status='OPEN'", (run_id,)).fetchone():
        raise SchemaInvalid("Observations require an open research Goal")
    acquisition = json.loads(supplied(metadata_path))
    if source is None:
        source = acquisition.get("source") if isinstance(acquisition, dict) else None
        if not isinstance(source, str) or not source.strip():
            raise SchemaInvalid("The acquisition descriptor requires a source identifier")
    scope = scope.removeprefix("branch:")
    if artifact_ref:
        if path or not expected_sha256:
            raise SchemaInvalid("Register existing bytes using their artifact reference and expected SHA-256")
        if ArtifactService(conn).describe(artifact_ref)["sha256"] != expected_sha256:
            raise SchemaInvalid("Expected SHA-256 differs from the supplied artifact pin")
        return v6_goal.record_observation(conn, run_id, artifact_ref, source=source, scope=scope, acquisition=acquisition)
    from ..artifacts.tabular import parsed_content_type
    media_suffix = {"application/json": "json", "chemical/x-mmcif": "cif", "text/plain": "txt",
                    "text/csv": "csv", "text/tab-separated-values": "tsv"}
    suffix = media_suffix.get(parsed_content_type(media_type).get_content_type())
    if suffix is None:
        raise SchemaInvalid("Unsupported observation media type")
    raw = supplied(path)
    digest = hashlib.sha256(raw).hexdigest()
    if expected_sha256 is not None and expected_sha256 != digest:
        raise SchemaInvalid("Supplied bytes differ from the expected SHA-256")
    from . import v622_sources
    identity = v622_sources.prepare(conn, run_id, source, acquisition, digest, media_type, raw=raw)
    if not isinstance(acquisition, dict):
        raise SchemaInvalid("The acquisition descriptor must be an object")
    dependencies, _ = _dependency_axes(acquisition)
    activity = acquisition_activity(dependencies)
    _, previous = observation_identity(conn, run_id, scope, source, activity)
    if previous and previous["sha256"] == digest:
        return v6_goal.record_observation(conn, run_id, previous["artifact_ref"], source=source, scope=scope,
                                          acquisition=acquisition, prepared_identity=identity)
    original_key = ids.sha256_of_obj([scope, source, digest, activity])
    origin = {"kind": "PRIMARY_ACQUIRED", "history_complete": True}
    if activity:
        origin["activity_id"] = activity
    if parents := acquisition.get("derived_from"):
        origin = {"kind": "DERIVED_SAME_SOURCE", "parents": [pin["artifact_ref"] for pin in parents
                  if isinstance(pin, dict) and isinstance(pin.get("artifact_ref"), str)]}
    assets = ArtifactService(conn)
    prepared = assets.stage_bytes(namespace=f"{run_id}/acquisitions", rel_path=f"{original_key}.{suffix}",
                                  kind="instrument_measurement", run_id=run_id, data=raw, evidence_origin=origin,
                                  expected_sha256=digest, media_type=media_type, origin="INGEST", actor=actor)
    try:
        with store.transaction(conn, transaction_owner="GoalObservation", operation="ingest", run_id=run_id):
            original = assets.install_prepared(prepared)
            return v6_goal.record_observation(conn, run_id, original.artifact_ref, source=source, scope=scope,
                                              acquisition=acquisition, prepared_identity=identity)
    finally:
        assets.cleanup_prepared([prepared])
