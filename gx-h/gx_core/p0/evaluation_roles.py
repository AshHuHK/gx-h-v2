"""Reconcile declarations about one cohort evaluation against its published execution or original row."""
from collections import defaultdict
from enum import StrEnum
import json

from ..domain import ids
from ..errors import GxError


class EvalRole(StrEnum):
    """What one evaluation is of, in the comparison it is filed under. A cohort or one of its rows may state one."""
    CANDIDATE_EVAL = "candidate_eval"
    PARENT_BASELINE = "parent_baseline"
    REFERENCE_CREATION = "reference_creation"
    POSITIVE_CONTROL = "positive_control"


class OriginKind(StrEnum):
    """Where the object an evaluation measures came from. A cohort or one of its rows may state one."""
    DE_NOVO = "de_novo"
    LITERATURE_PARENT = "literature_parent"
    EXTERNAL_CONTROL = "external_control"
    CARRIER_SEQUENCE = "carrier_sequence"
    PARENT_SKELETON = "parent_skeleton"


EVAL_ROLES = tuple(EvalRole)
ORIGIN_KINDS = tuple(OriginKind)


def _mapping(value):
    return value if isinstance(value, dict) else {}


def identify_readings(record, readings, *, activity, binding):
    """A readout belongs to a particular activity, object binding and local metric."""
    record["measurement_activity_id"] = activity
    record["object_binding"] = binding
    for row in readings:
        key = [row["dimension"], row["metric_id"], row.get("source_pointer", "").split("/", 3)[-1]]
        row.update(measurement_activity_id=activity, object_binding=binding, measurement_row_key=key,
                   measurement_key=ids.sha256_of_obj([activity, binding, key]))


def _stated_role(candidate, cohort, allowed):
    """The role a row states where it is an allowed one, else whatever its cohort states; and whether the row stated it."""
    role = candidate.get("eval_role")
    return (role, True) if role in allowed else (cohort.get("eval_role"), False)


def declarations(candidate, cohort, ref, index, allowed):
    """Each role that a row, its lineage or its cohort states for the row, with the place where it is stated."""
    pointer = f"/candidates/{index}"
    role, by_row = _stated_role(candidate, cohort, allowed)
    declared_at = pointer + "/eval_role" if by_row else "/eval_role"
    lineage = _mapping(candidate.get("evaluation_lineage"))
    fields = [(role, declared_at), (candidate.get("control_role"), pointer + "/control_role"),
              (lineage.get("control_role"), pointer + "/evaluation_lineage/control_role"),
              ("positive_control" if candidate.get("is_positive_control") is True else None, pointer + "/is_positive_control")]
    return [{"role": value, "source_ref": ref, "pointer": path} for value, path in fields if value in allowed]


def subject_inputs(conn, admission):
    """Enrich the admitted instances with their sealed types, independently of slot spelling."""
    raw_pins = admission.get("inputs") if isinstance(admission, dict) else None
    if not isinstance(raw_pins, list):
        return {}
    pins = [
        p for p in raw_pins
        if isinstance(p, dict)
        and (p.get("role") is None or isinstance(p.get("role"), str))
        and (p.get("artifact_ref") is None or isinstance(p.get("artifact_ref"), str))
        and (p.get("sha256") is None or isinstance(p.get("sha256"), str))
    ]
    if not pins:
        return {}
    rows = conn.execute("""SELECT a.artifact_ref,a.sha256,a.media_type,a.kind,a.origin FROM artifacts a
        JOIN json_each(?) p ON p.type='object' AND a.artifact_ref=json_extract(p.value,'$.artifact_ref')
        WHERE a.sha256=coalesce(json_extract(p.value,'$.sha256'),a.sha256)""", (json.dumps(pins),))
    types = {r["artifact_ref"]: dict(r) for r in rows}
    return {p["role"]: {**p, **types.get(p.get("artifact_ref"), {})} for p in pins if isinstance(p.get("role"), str) and p["role"]}


def parent_comparison_role(candidate, lineage, inputs, contract, coordinate_outputs=()):
    """Determine the relation to the parent of a comparison from its sealed subject or match."""
    subject_ids = {s for s in (candidate.get("canonical_entity_key"), candidate.get("candidate_id"),
                               candidate.get("sequence")) if s}
    from .v62_outputs import COHORT_KINDS, _is_coordinate_item
    coordinates = {pin.get("sha256") for pin in inputs.values() if _is_coordinate_item(pin)} - {None}
    cohorts = {pin.get("sha256") for pin in inputs.values() if pin.get("kind") in COHORT_KINDS} - {None}
    for binding in (contract.get("claim_bindings") or {}).values():
        for subject in binding.get("subjects", ()):
            pinned = subject.get("conformer_structure_sha256")
            if (subject_ids.intersection((subject.get("canonical_entity_key"), subject.get("candidate")))
                    and (not pinned or pinned in coordinates)):
                return "candidate_eval"
    parent = lineage.get("parent_cohort_sha256")
    proof = _mapping(lineage.get("parent_match_evidence"))
    if parent or proof or cohorts or lineage.get("parent_match_type") == "standalone":
        if parent in cohorts and proof.get("matched_sha256") in coordinates:
            return "candidate_eval"
        return "UNKNOWN"
    if coordinates:
        # A coordinate input identifies an activity input. Its use by the worker
        # alone does not identify the object measured by each of its rows.
        from .sci_verification import _candidate_declared_shas
        measured, _ = _candidate_declared_shas(candidate)
        if measured:
            return "candidate_eval" if measured in coordinates or measured in coordinate_outputs else "UNKNOWN"
        activity = candidate.get("evaluation_id") or lineage.get("evaluation_id")
        if not (activity and subject_ids):
            return "UNKNOWN"
    return "candidate_eval"


def origin_and_role(candidate, cohort, inputs, contract, coordinate_outputs=()):
    """Where the object of one row of a cohort came from (`origin_kind`), and what the evaluation in that row is of
    in the comparison it is filed under (`eval_role`).

    `inputs` are the admitted inputs of the job that published the cohort, with their sealed types
    (`subject_inputs`). `contract` is the science contract of the job, and `coordinate_outputs` are the digests of
    the coordinate files it published. A publication that belongs to no job has none of the three.
    """
    from .v62_outputs import _is_coordinate_item
    lineage = _mapping(candidate.get("evaluation_lineage"))
    stated_origin = candidate.get("origin_kind") or cohort.get("origin_kind")
    stated_role, _ = _stated_role(candidate, cohort, EVAL_ROLES)
    origin = stated_origin if stated_origin in ORIGIN_KINDS else None
    eval_role = stated_role if stated_role in EVAL_ROLES else None
    if origin and eval_role:
        return origin, eval_role

    matched = (lineage.get("parent_match_evidence") or {}).get("matched_sha256")
    structures = [pin for pin in inputs.values()
                  if (_is_coordinate_item(pin) or pin.get("kind") == "sequence_carrier")
                  and (not matched or matched == pin.get("sha256"))]
    if eval_role is None and (origin == "carrier_sequence" or (structures and all(
            pin.get("kind") == "sequence_carrier" or pin.get("origin") == "carrier_sequence" for pin in structures))):
        if lineage.get("parent_match_type") in (None, "", "standalone", "none"):
            eval_role = "reference_creation"
            origin = origin or "carrier_sequence"

    if eval_role is None and (origin == "parent_skeleton" or lineage.get("attribution_status") == "parent_baseline"):
        eval_role = "parent_baseline"

    is_explicit_control = (
        origin == "external_control"
        or candidate.get("is_positive_control") is True
        or str(candidate.get("control_role") or "").strip().lower() == "positive_control"
        or str(cohort.get("control_role") or "").strip().lower() == "positive_control"
        or str(lineage.get("control_role") or "").strip().lower() == "positive_control"
    )
    if eval_role is None and is_explicit_control:
        eval_role = "positive_control"
        origin = origin or "external_control"

    if eval_role is None:
        eval_role = parent_comparison_role(candidate, lineage, inputs, contract, coordinate_outputs)
    return origin or ("UNKNOWN" if eval_role == "UNKNOWN" else "de_novo"), eval_role


def published_roles(conn, admission, outputs):
    """Decide `origin_and_role` of each row of the cohorts a job publishes, once, before the job settles.

    `outputs` are the entry, the media type and the reader of each output of the job, as its settlement holds
    them. The answer is {output name: {pointer of the row: {"origin_kind", "eval_role"}}}, for the completion to
    seal. A cohort that cannot be read this way is left out, and so is every output of a job that has no
    admission record: the role of such a row is decided where the row is read.

    What is sealed is the answer of the role function. The roles declared for one evaluation can come from any
    publication of the run, so the table applies them to that answer when it is built (`Publications.resolve`), as
    it did before roles were recorded: one declared role replaces the answer, several are a conflict.
    """
    if not admission:
        return {}
    from .v62_outputs import COHORT_KINDS, _is_coordinate_item
    inputs, contract = subject_inputs(conn, admission), admission.get("science_contract") or {}
    coordinates = {entry["sha256"] for entry, _, _ in outputs if _is_coordinate_item(entry)}
    roles = {}
    for entry, _, read_bytes in outputs:
        if entry["kind"] not in COHORT_KINDS:
            continue
        try:
            cohort = json.loads(read_bytes())
            rows = {}
            for index, candidate in enumerate(cohort["candidates"]):
                if isinstance(candidate, dict):
                    origin, role = origin_and_role(candidate, cohort, inputs, contract, coordinates)
                    rows[f"/candidates/{index}"] = {"origin_kind": origin, "eval_role": role}
        except (GxError, AttributeError, KeyError, IndexError, TypeError, ValueError, ArithmeticError, OSError):
            continue
        if rows:
            roles[entry["output_name"]] = rows
    return roles


def row_role(recorded, index, candidate, cohort, inputs, contract, coordinate_outputs=()):
    """`origin_and_role` of one row of a published cohort.

    It is the pair recorded for the row when its job settled; `recorded` is what the sealed completion holds for
    the cohort. Where no record answers (a job that settled before roles were recorded, a publication that belongs
    to no job, a cohort its settlement could not read) the same decision is made now, and nothing is written back.
    Either way, the roles declared for the evaluation are applied to the answer afterwards (`Publications.resolve`).
    """
    row = recorded.get(f"/candidates/{index}")
    if row:
        return row["origin_kind"], row["eval_role"]
    return origin_and_role(candidate, cohort, inputs, contract, coordinate_outputs)


def _record_key(cand):
    lineage = _mapping(cand.get("evaluation_lineage"))
    return (cand.get("canonical_entity_key") or lineage.get("canonical_entity_key") or cand.get("sequence") or cand.get("candidate_id"),
            cand.get("evaluation_id") or lineage.get("evaluation_id"))


def _conditions(cand, doc):
    lineage = _mapping(cand.get("evaluation_lineage"))
    structure = _mapping(cand.get("structure"))
    producer = _mapping(doc.get("produced_by"))
    model = _mapping(producer.get("model_identity"))
    randomness = _mapping(producer.get("randomness"))
    # An extra description or a second filename for the same coordinates does not identify a new evaluation.
    values = {"target":doc.get("target_id"), "member":cand.get("member_id") or lineage.get("member_id"),
              "measurement":lineage.get("measurement_id"),
              "conformer":cand.get("conformer_id") or lineage.get("conformer_id"),
              "structure_sha256":structure.get("sha256") or lineage.get("conformer_structure_sha256"),
              "seed":lineage.get("seed", cand.get("seed", randomness.get("seed", model.get("seed")))),
              "model":model.get("model_id") or model.get("model_name") or model.get("name"),
              "stage":lineage.get("stage"), "target_spec_sha256":lineage.get("target_spec_sha256") or doc.get("target_spec_sha256"),
              "criteria_sha256":cand.get("criteria_sha256") or lineage.get("evaluation_criteria_sha256")
                               or doc.get("evaluation_criteria_sha256")}
    return {k:v for k,v in values.items() if v is not None}


def _compatible(left, right):
    return all(left[k] == right[k] for k in left.keys() & right.keys())


class Publications:
    def __init__(self, conn, run_id, through_event, load_document, allowed_roles):
        self.conn = conn
        self.rid = run_id
        self.cutoff = through_event
        self.load = load_document
        self.roles = allowed_roles
        self.originals = {}
        self.groups = {}
        self.uncertain = defaultdict(list)
        self.job_parts = defaultdict(set)
        self.source_rows = {}
        self.granted = set()
        self.ambiguous_sources = {}
        self.changed_bindings = {}
        latest = conn.execute("""SELECT d.visible_refs_json FROM v6_decision_tasks d
            JOIN research_contexts c USING(context_ref) WHERE d.run_id=? AND d.scope='run'
            AND (? IS NULL OR c.event_cursor<=?) ORDER BY c.event_cursor DESC,d.rowid DESC LIMIT 1""",
            (run_id, through_event, through_event)).fetchone() if conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='v6_decision_tasks'").fetchone() else None
        if latest:
            self.granted.update(json.loads(latest[0]))

    def _original(self, ref, sha):
        pair = (ref, sha)
        if pair not in self.originals:
            published = self.conn.execute("""SELECT a.job_id FROM artifacts a JOIN events e ON e.run_id=a.run_id
                AND e.subject_id=a.artifact_ref AND e.kind='artifact.published'
                WHERE a.run_id=? AND a.artifact_ref=? AND a.sha256=? AND a.published=1
                AND json_extract(a.provenance_json,'$.pi_private_branch') IS NULL
                AND (? IS NULL OR e.event_id<=?) LIMIT 1""", (self.rid, ref, sha, self.cutoff, self.cutoff)).fetchone()
            doc = self.load(ref, sha) if published else None
            indexed = defaultdict(list)
            if doc and isinstance(doc.get("candidates"), list):
                for index, row in enumerate(doc["candidates"]):
                    if isinstance(row, dict):
                        indexed[_record_key(row)].append((index, row))
            self.originals[pair] = doc, published[0] if published else None, indexed
        return self.originals[pair]

    def collect(self, cand, doc, ref, index, job, parents):
        key = _record_key(cand)
        lineage = _mapping(cand.get("evaluation_lineage"))
        eid = cand.get("evaluation_id") or lineage.get("evaluation_id")
        conditions = _conditions(cand, doc)
        execution = job if job and eid else None
        owner = ("record", ref, index)
        confirmed = bool(execution)
        claims = declarations(cand, doc, ref, index, self.roles)
        same_record = None
        if not job:
            pins = dict(parents)
            if lineage.get("parent_cohort_artifact_ref") in self.granted and lineage.get("parent_cohort_sha256"):
                pins[lineage["parent_cohort_artifact_ref"]] = lineage["parent_cohort_sha256"]
            matches, changed = [], []
            for parent_ref, parent_sha in pins.items():
                original, parent_job, indexed = self._original(parent_ref, parent_sha)
                for i, row in indexed.get(key, ()):
                    if (_compatible(conditions, _conditions(row, original))
                            and (eid or row.get("raw_measurements") == cand.get("raw_measurements"))):
                        matches.append((parent_ref, i, parent_job, row, original))
                    else:
                        changed.append((parent_ref, i))
            if not matches and len(changed) == 1:
                # The supplied object/reading changed on a copy of this evaluation.
                # Retain its original row identity; there was no new execution.
                same_record, = changed
                self.changed_bindings[(ref, index)] = same_record
            if len(matches) > 1:
                self.ambiguous_sources[owner] = [{"source_ref": m[0], "pointer": f"/candidates/{m[1]}"} for m in matches]
            if len(matches) == 1:
                parent_ref, i, parent_job, row, original = matches[0]
                # A transformation has no new evaluation activity. Its published
                # narrative may change, but the measured rows belong to this binding.
                if conditions == _conditions(row, original):
                    same_record = (parent_ref, i)
                # The immutable input and a unique matching original record jointly locate the measurement.
                owner = self.source_rows.get((parent_ref, i), ("record", parent_ref, i))
                execution = parent_job if parent_job and eid else None
                if owner[0] == "job":
                    execution = owner[1]
                conditions = {**_conditions(row, original), **conditions}
                confirmed = True
                parent_claims = declarations(row, original, parent_ref, i, self.roles)
                claims.extend(parent_claims)
        if execution:
            owner = ("job", execution, key, ids.sha256_of_obj(conditions))
            self.job_parts[(execution,key)].add(owner)
        self.source_rows[(ref, index)] = owner
        group = self.groups.setdefault(owner, {"candidate": cand.get("sequence") or cand.get("candidate_id"),
                                                "evaluation_id": eid, "job_id": execution, "conditions": conditions, "sources": [], "records": [], "confirmed": False})
        group["confirmed"] |= confirmed
        if not confirmed:
            possible = ids.sha256_of_obj([job, key, conditions])
            self.uncertain[possible].append(owner)
        for claim in claims:
            if claim not in group["sources"]:
                group["sources"].append(claim)
        return group, same_record

    def resolve(self):
        conflicts, unknown = [], []
        # Missing metadata may refine a single known execution. If it fits two genuinely
        # different seeds/conformers, do not let the sparse row bridge those evaluations.
        for owners in self.job_parts.values():
            if len(owners) < 2 or len({frozenset(self.groups[o]["conditions"]) for o in owners}) == 1:
                # Equal sets of populated fields already partition exact profiles by value.
                continue
            choices = {owner:{other for other in owners if _compatible(self.groups[owner]["conditions"],
                                                                       self.groups[other]["conditions"])} for owner in owners}
            ambiguous = {o for o, neighbors in choices.items() if any(not neighbors <= choices[n] for n in neighbors)}
            for owner in ambiguous:
                g = self.groups[owner]
                unknown.append({"candidate":g["candidate"], "evaluation_id":g["evaluation_id"],
                                "source_refs":[r["source_artifact_ref"] for r,_ in g["records"]], "independent_measurements":None})
                for rec, records in g["records"]:
                    for item in (rec, *records):
                        item["role_assessment"] = "UNRESOLVED_IDENTITY"
            while remaining := owners - ambiguous:
                owner = min(remaining, key=str)
                group = self.groups[owner]
                linked = choices[owner] & remaining
                for alias in sorted(linked - {owner}, key=str):
                    other = self.groups.pop(alias)
                    group["records"].extend(other["records"])
                    group["sources"].extend(d for d in other["sources"] if d not in group["sources"])
                owners = owners - linked
        for owner, originals in self.ambiguous_sources.items():
            group = self.groups[owner]
            unknown.append({"candidate":group["candidate"], "evaluation_id":group["evaluation_id"],
                            "source_refs":list(dict.fromkeys([owner[1], *(r["source_ref"] for r in originals)])),
                            "possible_original_rows":originals, "independent_measurements":None})
            for rec, rows in group["records"]:
                for r in (rec,*rows):
                    r["role_assessment"] = "UNRESOLVED_IDENTITY"
        for owner, group in self.groups.items():
            roles = {d["role"] for d in group["sources"]}
            if len(roles) > 1:
                conflict = {"candidate": group["candidate"], "evaluation_id": group["evaluation_id"],
                            "job_id":group["job_id"], "declarations": group["sources"]}
                conflicts.append(conflict)
                for rec, rows in group["records"]:
                    rec["eval_role_conflict"] = group["sources"]
                    for item in (rec, *rows):
                        item["role_assessment"] = "CONFLICT"
            elif roles:
                role, = roles
                for rec, rows in group["records"]:
                    for item in (rec, *rows):
                        item["eval_role"] = role
            # One execution or original row can be published more than once with the same role.
            seen = {}
            if group["confirmed"] and len(roles) <= 1:
                source_id = ids.sha256_of_obj(owner) if len(group["records"]) > 1 else None
                for rec, rows in group["records"]:
                    if source_id:
                        for item in (rec, *rows):
                            item["evaluation_source_id"] = source_id
                    readings = ids.sha256_of_obj([rec["eval_role"], rec["metrics"], rec["criteria_sha256"], rec["target_spec_sha256"]])
                    if readings not in seen:
                        seen[readings] = (rec, rows)
                        continue
                    original, original_rows = seen[readings]
                    refs = original.setdefault("source_artifact_refs", [original["source_artifact_ref"]])
                    if rec["source_artifact_ref"] not in refs:
                        refs.append(rec["source_artifact_ref"])
                    for original_row in original_rows:
                        original_row["source_artifact_refs"] = refs
                    for item in (rec, *rows):
                        item["role_assessment"] = "REPEATED_PUBLICATION"
        for owners in self.uncertain.values():
            groups = [self.groups[k] for k in dict.fromkeys(owners) if not self.groups[k]["confirmed"]]
            if len(groups) <= 1:
                continue
            entries = [(r, rows) for g in groups for r, rows in g["records"]]
            if len(entries) < 2:
                continue
            refs = list(dict.fromkeys(r["source_artifact_ref"] for r, _ in entries))
            unknown.append({"candidate": groups[0]["candidate"], "evaluation_id": groups[0]["evaluation_id"],
                            "source_refs": refs, "declarations":[d for g in groups for d in g["sources"]],
                            "independent_measurements": None})
            # If roles disagree and the sources cannot be distinguished, neither role is established.
            # For concordant roles one recorded observation remains; the raw possible copies remain visible.
            identical = len({ids.sha256_of_obj([r["eval_role"],r["metrics"],r["criteria_sha256"],r["target_spec_sha256"]])
                             for r,_ in entries}) == 1
            start = 1 if identical else 0
            for rec, rows in entries[start:]:
                for item in (rec, *rows):
                    item.setdefault("role_assessment", "UNRESOLVED_IDENTITY")
        return conflicts, unknown


def republished_reading(reading, source_index, ref, sha, index):
    """Retain the original adjudication with the location and bytes of this publication."""
    result = dict(reading, source_artifact_ref=ref, source_sha256=sha,
                  original_measurement_ref=reading.get("original_measurement_ref", reading["source_artifact_ref"]))
    result.pop("source_artifact_refs", None)
    if pointer := reading.get("source_pointer"):
        source = f"/candidates/{source_index}"
        if pointer == source or pointer.startswith(source + "/"):
            result["source_pointer"] = f"/candidates/{index}" + pointer[len(source):]
    return result


def grouped_evaluations(records):
    """Group only readings with a verified shared physical source. Unmarked records stay distinct."""
    groups = {}
    for index, record in enumerate(records):
        key = record.get("evaluation_source_id") or index
        groups.setdefault(key, []).append(record)
    return groups.values()


def control_results(records):
    eligible = (r for r in records if not (r.get("role_assessment") or r.get("adjudication_exclusion"))
                and r["eval_role"] in ("positive_control", "parent_baseline"))
    controls = []
    for group in grouped_evaluations(eligible):
        first = group[0]
        control = {k:first[k] for k in ("candidate", "eval_role", "evaluation_id", "source_artifact_ref", "metrics")}
        refs = list(dict.fromkeys(ref for r in group for ref in (r.get("source_artifact_refs") or [r["source_artifact_ref"]])))
        if len(refs) > 1:
            control["source_artifact_refs"] = refs
        if len(group) > 1:
            control["published_readings"] = [{"source_artifact_refs":r.get("source_artifact_refs") or [r["source_artifact_ref"]],
                                              "metrics":r["metrics"]} for r in group]
            control["metrics"] = [metric for r in group for metric in r["metrics"]]
        controls.append(control)
    return controls
