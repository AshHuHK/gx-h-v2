"""Retrospective distinct-member accounting from this Run's immutable Job publications."""
from collections import defaultdict
import json

from adapters.scientific.cohort_identity import canonical_member
from adapters.scientific.cohort_records import INPUT_SCHEMA, OUTPUT_SCHEMA, normalize_batch, SCIENTIFIC, TECHNICAL
from ..artifacts import ArtifactService
from ..errors import GxError, SchemaInvalid
from . import manifest, v621_metrics, v62_outputs
from .cohort_outcomes import CohortOutcomes
from . import molecule_adjudication


BATCH_KINDS = ("candidate_cohort", "generated_cohort", "cohort_disposition")


def _job_batches(conn, run_id, job, assets, *, kinds=BATCH_KINDS, visible=None):
    receipt = manifest.read_manifest(conn, job)
    outputs = v62_outputs.recorded_outputs(conn, run_id, job, check_publications=True, record=receipt)
    for output in outputs[0] if outputs else ():
        if output["kind"] not in kinds or (visible is not None and output["artifact_ref"] not in visible):
            continue
        if output.get("runner_sha256") != output["sha256"]:
            raise SchemaInvalid("A cohort batch requires a named Job output with a matching runner digest")
        raw = assets.read_bytes(output["artifact_ref"], expected_sha256=output["sha256"])
        try:
            batch = normalize_batch(json.loads(raw), canonical_member, published=True)
        except ValueError as exc:
            raise SchemaInvalid(f"Invalid candidate cohort batch {output['artifact_ref']}: {exc}") from exc
        pin = {name: output[name] for name in ("artifact_ref", "output_name", "nature", "sha256", "source_inputs")}
        if output["kind"] != "candidate_cohort":
            pin["kind"] = output["kind"]
        pin.update(job_id=job, route=batch["route"], stage=batch["stage"],
                   capability=receipt["admission"]["capability"], owner=receipt["admission"]["owner"])
        yield pin, batch["records"]


def _batches(conn, run_id, *, publication_order):
    # Discover only typed Job artifacts; membership comes from the sealed scientific outputs.
    if publication_order:
        # A downstream Job can consume only an already published batch.
        query = """SELECT a.job_id FROM artifacts a LEFT JOIN events e ON e.run_id=a.run_id
            AND e.subject_kind='artifact' AND e.subject_id=a.artifact_ref AND e.kind='artifact.published'
            WHERE a.run_id=? AND a.kind IN (?,?,?) AND a.origin='JOB_OUTPUT' AND a.published=1
            GROUP BY a.job_id ORDER BY MIN(e.event_id),a.job_id"""
    else:
        query = """SELECT DISTINCT job_id FROM artifacts WHERE run_id=? AND kind IN (?,?,?)
            AND origin='JOB_OUTPUT' AND published=1 ORDER BY job_id"""
    assets = ArtifactService(conn)
    for (job,) in conn.execute(query, (run_id, *BATCH_KINDS)):
        yield from _job_batches(conn, run_id, job, assets)


def generated_progress(conn, run_id, visible):
    """Count verified members from generating batches visible in this Lead's delivered context."""
    jobs = conn.execute("""SELECT DISTINCT job_id FROM artifacts WHERE run_id=? AND kind='generated_cohort'
        AND origin='JOB_OUTPUT' AND published=1 AND artifact_ref IN (SELECT value FROM json_each(?))
        ORDER BY job_id""", (run_id, json.dumps(sorted(visible))))
    outcomes = CohortOutcomes(None, (), False)
    assets = ArtifactService(conn)
    refs, unreadable = [], []
    for (job,) in jobs:
        try:
            for pin, rows in _job_batches(conn, run_id, job, assets, kinds=("generated_cohort",), visible=visible):
                if pin["nature"] in ("analysis", "model_prediction"):
                    outcomes.record_batch(pin, rows)
                    refs.append(pin["artifact_ref"])
        except (GxError, OSError, ValueError):
            unreadable.append(job)
    return len(outcomes.generated), refs, unreadable


def _scoped_metrics(admission):
    scope_fields = {"input_sha256", "record_id", "member_key", "cohort_stage"}
    ports = {}
    for output in admission.get("output_declarations", ()):
        if output.get("nature") in ("analysis", "observed"):
            selected = {name for name, spec in output.get("metric_specs", {}).items()
                        if scope_fields <= spec.get("scope", {}).keys()}
            if selected:
                ports[output["name"]] = selected
    return ports


def _failed_jobs(conn, run_id):
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='p0_execution_manifests'").fetchone():
        return []
    rows = conn.execute("""SELECT j.job_id FROM jobs j JOIN p0_execution_manifests m USING(job_id)
        WHERE j.run_id=? AND j.status IN ('FAILED','CANCELLED') AND json_valid(m.admission_json) AND (
          json_type(
            CASE WHEN json_valid(m.admission_json) THEN m.admission_json ELSE '{}' END,
            '$.parameters.cohort_stage'
          )='text' OR EXISTS (
            SELECT 1 FROM json_each(
              CASE WHEN json_valid(m.admission_json) AND json_type(m.admission_json,'$.output_declarations')='array'
                   THEN m.admission_json ELSE '{"output_declarations":[]}' END,
              '$.output_declarations'
            ) d
            WHERE d.type='object'
              AND substr(
                json_extract(CASE WHEN d.type='object' THEN d.value ELSE '{}' END,'$.kind'),
                instr(json_extract(CASE WHEN d.type='object' THEN d.value ELSE '{}' END,'$.kind'), ':') + 1
              ) IN (?,?,?)))
            ORDER BY j.job_id""", (run_id, *BATCH_KINDS))
    failures = []
    for (job,) in rows:
        try:
            receipt = manifest.read_manifest(conn, job)
        except Exception:
            continue
        admission, completed = receipt["admission"], receipt["completion"]
        typed_batch = any(d["kind"].split(":")[-1] in BATCH_KINDS for d in admission.get("output_declarations", ()))
        if completed and (typed_batch or _scoped_metrics(admission)):
            failures.append({"job_id": job, "status": completed["status"], "failure": completed["failure"],
                             "stage": admission["parameters"].get("cohort_stage"),
                             "source_inputs": admission["inputs"], "logs": completed["logs"]})
    return failures


def _memberships():
    return {"keys": set(), "technical_status": {label: set() for label in TECHNICAL},
            "scientific_status": {label: set() for label in SCIENTIFIC}}


def _counts(group):
    return {"distinct_members": len(group["keys"]),
            **{field: {label: len(keys) for label, keys in group[field].items()}
               for field in ("technical_status", "scientific_status")}}


def _intersection(groups, requested, all_keys):
    if not requested:
        return {"stages": requested, "distinct_members": len(all_keys)}
    keys = [groups.get(name, set()) for name in requested]
    return {"stages": requested, "distinct_members": len(set.intersection(*keys))}


def _input_records(assets, pin):
    raw = assets.read_bytes(pin["artifact_ref"], expected_sha256=pin["sha256"])
    try:
        source = json.loads(raw)
        if not isinstance(source, dict) or source.get("schema") not in (INPUT_SCHEMA, OUTPUT_SCHEMA):
            return {}
        batch = normalize_batch(source, canonical_member, published=source["schema"] == OUTPUT_SCHEMA)
    except ValueError:
        return {}
    return {row["record_id"]: row["member_key"] for row in batch["records"]}


def _completed_metrics(conn, run_id):
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='p0_execution_manifests'").fetchone():
        return
    jobs = conn.execute("""SELECT j.job_id FROM jobs j JOIN p0_execution_manifests m USING(job_id)
        WHERE j.run_id=? AND j.status='SUCCEEDED' AND json_valid(m.admission_json)
          AND json_type(
            CASE WHEN json_valid(m.admission_json) THEN m.admission_json ELSE '{}' END,
            '$.parameters.cohort_stage'
          )='text'
        ORDER BY j.job_id""", (run_id,))
    for (job,) in jobs:
        try:
            receipt = manifest.read_manifest(conn, job)
        except Exception:
            continue
        admission = receipt["admission"]
        ports = _scoped_metrics(admission)
        if not ports:
            continue
        outputs = v62_outputs.recorded_outputs(conn, run_id, job, check_publications=True, record=receipt)
        for output in outputs[0] if outputs else ():
            names = ports.get(output["output_name"])
            if names:
                for metric in v621_metrics.from_output(conn, run_id, output["artifact_ref"]):
                    if metric["metric_id"] in names:
                        yield admission["parameters"]["cohort_stage"], output, metric


def _matched_input(assets, records, metric):
    scope = metric["scope"]
    key, record_id = scope.get("member_key"), scope.get("record_id")
    if not isinstance(key, str) or not isinstance(record_id, str):
        return None
    for pin in metric["inputs"]:
        if pin["sha256"] == scope.get("input_sha256"):
            ref = pin["artifact_ref"]
            if ref not in records:
                records[ref] = _input_records(assets, pin)
            if records[ref].get(record_id) == key:
                return pin
    return None


def _measured(conn, run_id, stages, details, outcomes):
    """A row counts only when the numeric endpoint and its exact input record can both be read."""
    assets = ArtifactService(conn)
    inputs = {}
    by_stage = defaultdict(set)
    all_keys = set()
    observations, excluded = [], []
    metric_count = 0
    for stage, output, metric in _completed_metrics(conn, run_id):
        source = {"job_id": metric["job_id"], "stage": stage, "artifact_ref": output["artifact_ref"],
                  "metric_ref": metric["metric_ref"]}
        if (metric["schema"] != v621_metrics.SCHEMA or output.get("runner_sha256") != output["sha256"]
                or not stage.strip() or metric["scope"].get("cohort_stage") != stage):
            excluded.append({**source, "reason": metric.get("reason", "unverified numeric endpoint or stage")})
            continue
        pin = _matched_input(assets, inputs, metric)
        if not pin:
            excluded.append({**source, "reason": "record and member key do not match the pinned cohort input"})
            continue
        scope = metric["scope"]
        if outcomes is not None:
            outcomes.record_measurement(stage, scope["member_key"], pin["artifact_ref"])
        all_keys.add(scope["member_key"])
        by_stage[stage].add(scope["member_key"])
        metric_count += 1
        if details:
            observations.append({**source, "record_id": scope["record_id"], "member_key": scope["member_key"],
                                 "source_input": pin, "output_name": output["output_name"], "sha256": output["sha256"],
                                 "method": metric["method"], "metric_id": metric["metric_id"],
                                 "value": metric["value"], "unit": metric["unit"]})
    result = {"distinct_members": len(all_keys), "metric_count": metric_count, "excluded_count": len(excluded),
              "stages": {name: {"distinct_members": len(keys)} for name, keys in sorted(by_stage.items())},
              "intersection": _intersection(by_stage, stages, all_keys)}
    if details:
        result.update(observations=observations, excluded=excluded)
    return result


def report(conn, run_id, *, stages=(), include_members=True, filter_stage=None):
    """Read the reported and measured sets at the same database snapshot."""
    if conn.in_transaction:
        return _report(conn, run_id, stages, include_members, filter_stage)
    conn.execute("BEGIN")
    try:
        return _report(conn, run_id, stages, include_members, filter_stage)
    finally:
        conn.rollback()


def _report(conn, run_id, stages, include_members, filter_stage):
    if filter_stage is not None and (not isinstance(filter_stage, str) or not filter_stage.strip()):
        raise SchemaInvalid("Name the cohort filter stage to project")
    requested = list(dict.fromkeys(stages))
    stage_sets = defaultdict(_memberships)
    route_sets = defaultdict(_memberships)
    total = _memberships()
    members = {}
    batches = []
    outcomes = CohortOutcomes(filter_stage, requested, include_members) if filter_stage is not None else None
    for pin, records in _batches(conn, run_id, publication_order=outcomes is not None):
        if outcomes is not None:
            outcomes.record_batch(pin, records)
        stage, route = stage_sets[pin["stage"]], route_sets[pin["route"]]
        batches.append({**pin, "record_count": len(records)})
        for row in records:
            key = row["member_key"]
            for group in (stage, route, total):
                group["keys"].add(key)
                for field in ("technical_status", "scientific_status"):
                    group[field][row[field]].add(key)
            if include_members:
                member = members.setdefault(key, {"member_key": key, "member": row["member"], "provenance": []})
                member["provenance"].append({**pin, **{name: row[name] for name in
                                             ("record_id", "technical_status", "scientific_status")}})
    reported = {**_counts(total), "stages": {name: _counts(group) for name, group in sorted(stage_sets.items())},
                "routes": {name: _counts(group) for name, group in sorted(route_sets.items())},
                "intersection": _intersection({name: group["keys"] for name, group in stage_sets.items()},
                                               requested, total["keys"])}
    if include_members:
        reported["members"] = [members[key] for key in sorted(members)]
    result = {"schema": "gx.candidate-cohort-report/2", "run_id": run_id, "batches": batches,
              "failed_jobs": _failed_jobs(conn, run_id), "reported": reported,
              "measured": _measured(conn, run_id, requested, include_members, outcomes)}
    adjudication = molecule_adjudication.report(conn, run_id, include_members=include_members)
    if adjudication is not None:
        result["molecule_adjudication"] = adjudication
    if outcomes is not None:
        result["outcomes"] = outcomes.result()
    return result
