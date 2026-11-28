"""Retrospective distinct-member accounting from this Run's immutable Job publications."""
from collections import defaultdict
import json

from adapters.scientific.cohort_identity import canonical_member
from adapters.scientific.cohort_records import normalize_batch, SCIENTIFIC, TECHNICAL
from ..artifacts import ArtifactService
from ..errors import SchemaInvalid
from . import manifest, v62_outputs


def _batches(conn, run_id):
    # Discover only typed Job artifacts; membership comes from the sealed scientific outputs.
    jobs = conn.execute("""SELECT DISTINCT job_id FROM artifacts WHERE run_id=?
        AND kind='candidate_cohort' AND origin='JOB_OUTPUT' AND published=1 ORDER BY job_id""", (run_id,))
    assets = ArtifactService(conn)
    for (job,) in jobs:
        receipt = manifest.read_manifest(conn, job)
        outputs = v62_outputs.recorded_outputs(conn, run_id, job, check_publications=True, record=receipt)
        if not outputs:
            continue
        for output in outputs[0]:
            if output["kind"] != "candidate_cohort":
                continue
            if output["nature"] != "analysis" or output.get("runner_sha256") != output["sha256"]:
                raise SchemaInvalid("A cohort batch requires a named analysis output with matching runner digest")
            raw = assets.read_bytes(output["artifact_ref"], expected_sha256=output["sha256"])
            try:
                batch = normalize_batch(json.loads(raw), canonical_member, published=True)
            except ValueError as exc:
                raise SchemaInvalid(f"Invalid candidate cohort batch {output['artifact_ref']}: {exc}") from exc
            pin = {name: output[name] for name in ("artifact_ref", "output_name", "sha256", "source_inputs")}
            pin.update(job_id=job, route=batch["route"], stage=batch["stage"],
                       capability=receipt["admission"]["capability"], owner=receipt["admission"]["owner"])
            yield pin, batch["records"]


def _failed_jobs(conn, run_id):
    rows = conn.execute("""SELECT j.job_id FROM jobs j JOIN p0_execution_manifests m USING(job_id)
        WHERE j.run_id=? AND j.status IN ('FAILED','CANCELLED') AND EXISTS (
            SELECT 1 FROM json_each(m.admission_json,'$.output_declarations') d
            WHERE json_extract(d.value,'$.kind')='file:candidate_cohort') ORDER BY j.job_id""", (run_id,))
    failures = []
    for (job,) in rows:
        receipt = manifest.read_manifest(conn, job)
        completed = receipt["completion"]
        if completed:
            failures.append({"job_id": job, "status": completed["status"], "failure": completed["failure"],
                             "source_inputs": receipt["admission"]["inputs"], "logs": completed["logs"]})
    return failures


def _memberships():
    return {"keys": set(), "technical_status": {label: set() for label in TECHNICAL},
            "scientific_status": {label: set() for label in SCIENTIFIC}}


def _counts(group):
    return {"distinct_members": len(group["keys"]),
            **{field: {label: len(keys) for label, keys in group[field].items()}
               for field in ("technical_status", "scientific_status")}}


def report(conn, run_id, *, stages=(), include_members=True):
    """Count each identity once per reported status. Conflicting observations retain both memberships."""
    requested = list(dict.fromkeys(stages))
    stage_sets = defaultdict(_memberships)
    route_sets = defaultdict(_memberships)
    total = _memberships()
    members = {}
    batches = []
    for pin, records in _batches(conn, run_id):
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
    selected = [stage_sets[name]["keys"] if name in stage_sets else set() for name in requested]
    intersection = set.intersection(*selected) if selected else total["keys"]
    result = {"schema": "gx.candidate-cohort-report/1", "run_id": run_id, "batches": batches,
              "failed_jobs": _failed_jobs(conn, run_id),
              **_counts(total), "stages": {name: _counts(group) for name, group in sorted(stage_sets.items())},
              "routes": {name: _counts(group) for name, group in sorted(route_sets.items())},
              "intersection": {"stages": requested, "distinct_members": len(intersection)}}
    if include_members:
        result["members"] = [members[key] for key in sorted(members)]
    return result
