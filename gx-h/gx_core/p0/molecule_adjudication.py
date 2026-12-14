"""Read-only, run-local adjudication of repeated evaluations from sealed GX Jobs."""
from collections import Counter, defaultdict
import hashlib
import json
import re

from adapters.scientific.cohort_identity import _least_rotation
from ..artifacts import ArtifactService
from ..errors import SchemaInvalid
from . import manifest
from .lineage_orthogonality import is_non_orthogonal_status as _is_non_orthogonal_status

BUCKETS = ("promotable", "divergent", "rejected", "insufficient_evidence", "unselected", "unexecuted")
STAGES = {
    "macrocycle-boltzgen-generate": "generation",
    "rfpeptides-macrocycle-design": "generation",
    "rfd4-macrocycle-design": "generation",
    "colabdesign-macrocycle-design": "generation",
    "macrocycle-stage1-filter": "stage1",
    "eval-macrocycle-topology-chem": "stage1",
    "macrocycle-boltz2-cofold-eval": "stage2",
    "af2-macrocycle-cofold-eval": "stage2",
    "protenix-20250630-macrocycle-cofold-eval": "stage2",
    "protenix-macrocycle-cofold-eval": "stage2",
    "af3-macrocycle-cofold-eval": "stage2",
}
SCOPED = "conformer_scoped_unanimous"
SHA256 = re.compile("[0-9a-f]{64}")


def _scope(rows):
    """Grant an exception only for unanimous results on a proven conformer within one target/criteria."""
    pins = {(r.get("evaluation_criteria_artifact_ref"), r.get("evaluation_criteria_sha256")) for r in rows}
    if len(pins) != 1 or not all(next(iter(pins))):
        return []
    target_pins = {r.get("target_spec_sha256") for r in rows if r.get("target_spec_sha256")}
    if len(target_pins) > 1:
        return []
    by_structure = defaultdict(set)
    by_member = defaultdict(set)
    for row in rows:
        member, digest = row.get("member_id"), row.get("conformer_structure_sha256")
        if not (row.get("pre_frozen_policy") == SCOPED and row.get("parent_identity_verified")
                and member and isinstance(digest, str) and SHA256.fullmatch(digest)):
            return []
        by_structure[digest].add(row["disposition"])
        by_member[(member, digest)].add(row["disposition"])
    # A coordinate digest under two aliases still identifies the same conformation.
    if any(len(values) != 1 for values in by_structure.values()):
        return []
    return [{"member_id": member, "conformer_structure_sha256": digest}
            for (member, digest), values in sorted(by_member.items()) if values == {"PROMOTABLE"}]


def adjudicate(
    evaluation_records,
    generated_keys,
    unexecuted_keys=(),
    *,
    rejected_generation=(),
    non_orthogonal_eval_ids=(),
):
    records = list(evaluation_records)
    non_ortho = set(non_orthogonal_eval_ids)
    groups = defaultdict(list)
    for key in generated_keys:
        groups[key]
    for record in records:
        groups[record["canonical_entity_key"]].append(record)
    pending = set(unexecuted_keys)
    for key in pending:
        groups[key]
    summary = dict.fromkeys(BUCKETS, 0)
    molecules = []
    for key, rows in sorted(groups.items()):
        final = [r for r in rows if r["stage"] == "stage2"]
        first = [r for r in rows if r["stage"] == "stage1"]
        verdicts = {r["disposition"] for r in final}
        first_verdicts = {r["disposition"] for r in first}
        by_coordinate = defaultdict(set)
        for record in final:
            digest = record.get("conformer_structure_sha256")
            if digest:
                by_coordinate[digest].add(record["disposition"])
        first_rejected_digests = {
            r.get("conformer_structure_sha256")
            for r in first
            if r["disposition"] == "REJECTED" and r.get("conformer_structure_sha256")
        }
        cross_conformer = (len(by_coordinate) > 1
                           and len({frozenset(v) for v in by_coordinate.values()}) > 1)
        distinct_targets = {r.get("target_spec_sha256") for r in final if r.get("target_spec_sha256")}
        cross_target_collision = len(distinct_targets) > 1
        stage1_conflict = bool(
            "PROMOTABLE" in verdicts
            and (
                ("REJECTED" in first_verdicts and "STAGE1_PASSED" not in first_verdicts)
                or any(
                    r["disposition"] == "PROMOTABLE"
                    and r.get("conformer_structure_sha256") in first_rejected_digests
                    for r in final
                )
            )
        )
        promotable_finals = [r for r in final if r["disposition"] == "PROMOTABLE"]
        lacks_independent_orthogonal = bool(
            promotable_finals
            and all(r["evaluation_id"] in non_ortho for r in promotable_finals)
        )
        promoted = []
        basis = "unanimous_pass"
        divergent = len(verdicts) > 1 or cross_target_collision or stage1_conflict
        if divergent:
            promoted = [] if (cross_target_collision or stage1_conflict or lacks_independent_orthogonal) else _scope(final)
            bucket = "promotable" if promoted else "divergent"
            if promoted:
                basis = "pre_frozen:" + SCOPED
        elif verdicts == {"PROMOTABLE"}:
            bucket = "insufficient_evidence" if lacks_independent_orthogonal else "promotable"
        elif verdicts == {"REJECTED"}:
            bucket = "rejected"
        elif verdicts:
            bucket = "insufficient_evidence"
        elif key in pending:
            bucket = "unexecuted"
        elif len(first_verdicts) > 1:
            bucket = "divergent"
        elif first_verdicts == {"REJECTED"}:
            bucket = "rejected"
        elif "INSUFFICIENT_EVIDENCE" in first_verdicts:
            bucket = "insufficient_evidence"
        elif key in rejected_generation:
            bucket = "rejected"
        else:
            bucket = "unselected"
        summary[bucket] += 1
        molecules.append({"canonical_entity_key": key, "bucket": bucket,
                          "disposition": "adjudicated_conformer_promotable" if promoted else bucket,
                          "adjudicated_conformer_promotable": bool(promoted), "adjudication_basis": basis,
                          "promoted_conformers": promoted, "has_conformer_divergence": cross_conformer,
                          "has_within_conformer_conflict": any(len(v) > 1 for v in by_coordinate.values()),
                          "has_divergent_evaluations": divergent or len(first_verdicts) > 1,
                          "evaluation_ids": [r["evaluation_id"] for r in rows],
                          "evaluations": rows,
                          "distinct_stage2_verdicts": sorted(verdicts)})
    counts = Counter((r["stage"], r["disposition"]) for r in records)
    summary["total_unique"] = len(molecules)
    summary["evaluation_counts"] = {"total": len(records), "stage1_total": sum(n for (stage, _), n in counts.items() if stage == "stage1"),
                                    "stage2_total": sum(n for (stage, _), n in counts.items() if stage == "stage2"),
                                    **{"stage2_" + v.lower(): counts[("stage2", v)] for v in
                                       ("PROMOTABLE", "REJECTED", "INSUFFICIENT_EVIDENCE")}}
    return {"schema": "gx.molecule_adjudication/1", "summary": summary,
            "unique_molecules": molecules, "evaluation_records": records}


def _candidates(document):
    for candidate in document.get("candidates", ()):
        key = candidate.get("canonical_entity_key")
        sequence = candidate.get("sequence")
        if sequence:
            chemistry = candidate.get("chemistry") or "head_to_tail_amide"
            expected = ("head_tail:" + _least_rotation(sequence) if chemistry == "head_to_tail_amide"
                        else chemistry + ":" + sequence)
            if key and key != expected:
                raise SchemaInvalid("Published candidate identity differs from its declared sequence and chemistry")
            key = expected
        if not key:
            raise SchemaInvalid("A published candidate has no verifiable molecule identity")
        yield key, candidate


def _member_pairs(key, candidate):
    for member in candidate.get("conformer_members", [candidate]):
        lineage = member.get("evaluation_lineage") or {}
        identity = member.get("member_id") or lineage.get("member_id") or member.get("candidate_id")
        if (not identity or member.get("canonical_entity_key", key) != key
                or lineage.get("canonical_entity_key", key) != key
                or lineage.get("member_id", identity) != identity):
            continue
        topology = (member.get("topology_evidence") or {}).get("raw_model_connectivity") or {}
        hashes = {part.get(name) for part in (member, lineage, topology)
                  for name in ("raw_structure_sha256", "annotated_structure_sha256")}
        for digest in hashes:
            if isinstance(digest, str) and SHA256.fullmatch(digest):
                yield identity, digest, member.get("evaluation_id") or lineage.get("evaluation_id")


def report(conn, run_id, *, include_members=True):
    placeholders = ",".join("?" for _ in STAGES)
    jobs = conn.execute(
        f"""SELECT job_id, capability_id, status, created_at FROM jobs
            WHERE run_id=? AND capability_id IN ({placeholders}) ORDER BY created_at,job_id""",
        (run_id, *STAGES)).fetchall()
    if not jobs:
        return None
    assets = ArtifactService(conn)
    published = {a["artifact_ref"]: a for a in conn.execute(
        """SELECT artifact_ref,job_id,sha256,bytes,kind,created_at FROM artifacts
           WHERE run_id=? AND published=1""", (run_id,))}
    docs, receipts = {}, {}

    def document(pin):
        ref = pin.get("artifact_ref")
        row = published.get(ref)
        if not row or row["sha256"] != pin.get("sha256") or row["bytes"] != pin.get("bytes"):
            raise SchemaInvalid("Molecule adjudication requires an exact published Run artifact")
        if ref not in docs:
            docs[ref] = json.loads(assets.read_bytes(ref, expected_sha256=row["sha256"]))
        return docs[ref]

    def receipt(job):
        if job not in receipts:
            receipts[job] = manifest.read_manifest(conn, job)
        return receipts[job]

    def certified_output(pin, job):
        record = receipt(job)
        completion = record["completion"] or {}
        return (record["admission"]["run_id"] == run_id and completion.get("status") == "SUCCEEDED"
                and any(all(o.get(k) == pin.get(k) for k in ("artifact_ref", "sha256", "bytes"))
                        and o.get("runner_sha256") == pin["sha256"] for o in completion.get("outputs", ())))

    def inputs(job):
        return {i["role"]: i for i in receipt(job)["admission"]["inputs"]}

    def frozen_before_generation(criterion, generator, spec):
        gen_id, admitted_at = generator
        gen_inputs = inputs(gen_id)
        when = published[criterion["artifact_ref"]]["created_at"]
        if not when or not admitted_at or when > admitted_at or gen_inputs.get("target_spec") != spec:
            return False
        if gen_inputs.get("evaluation_criteria") == criterion:
            return True
        ec_job = published[criterion["artifact_ref"]]["job_id"]
        ts_job = published[spec["artifact_ref"]]["job_id"]
        if (ec_job and ec_job == ts_job
                and receipt(ec_job)["admission"]["capability"]["id"] == "macrocycle-target-prep"
                and certified_output(criterion, ec_job) and certified_output(spec, ec_job)):
            return True
        if (ec_job and receipt(ec_job)["admission"]["capability"]["id"] == "eval-macrocycle-profile-freeze"
                and inputs(ec_job).get("target_spec") == spec
                and certified_output(criterion, ec_job)):
            return True
        return False

    generated, structures, parents = defaultdict(list), defaultdict(set), {}
    generation_passes = defaultdict(list)
    rows, pending_jobs = [], []
    seen_evaluations = set()
    non_orthogonal_eval_ids = set()
    for job, capability, status, created in jobs:
        if status != "SUCCEEDED" and not manifest.read_manifest(conn, job, missing_ok=True):
            pending_jobs.append((job, "unbound"))
            continue
        record = receipt(job)
        admitted = record["admission"]
        if admitted["run_id"] != run_id or admitted["capability"]["id"] != capability:
            raise SchemaInvalid("Molecule adjudication found a mismatched Job admission")
        stage = STAGES[capability]
        if status != "SUCCEEDED":
            pending_jobs.append((job, stage))
            continue
        for output in (record["completion"] or {}).get("outputs", ()):
            if output.get("kind") != "gx_candidate_cohort":
                continue
            if not certified_output(output, job):
                raise SchemaInvalid("Molecule adjudication requires a sealed, successful Job publication")
            doc = document(output)
            parent_members = defaultdict(list)
            parents[output["artifact_ref"]] = parent_members
            for index, (key, cand) in enumerate(_candidates(doc)):
                for member, digest, eid in _member_pairs(key, cand):
                    parent_members[key].append((member, digest, eid))
                    structures[digest].add(key)
                if stage == "generation":
                    generated[key].append((job, created))
                    closure = cand.get("closure") or {}
                    if "bond_length_in_range" in closure:
                        generation_passes[key].append(bool(closure["bond_length_in_range"] and (
                            cand.get("chemistry") == "linear" or closure.get("declared_connections", 0) > 0)))
                    continue
                line = cand.get("evaluation_lineage") or {}
                bound = inputs(job)
                struct = bound.get("structure") or {}
                cohort = bound.get("parent_cohort") or bound.get("candidate_cohort") or {}
                criterion = bound.get("evaluation_criteria") or {}
                spec = bound.get("target_spec") or {}
                verdict = (cand.get("verdicts") or {}).get("overall_verdict")
                if verdict not in ("REJECTED", "INSUFFICIENT_EVIDENCE", "PROMOTABLE"):
                    verdict = "INSUFFICIENT_EVIDENCE"
                # Enforce chemical identity & complex receptor presence in Stage-2 adjudication
                # Support both legacy candidate.chemical_identity (boltz2@5) and strict CandidateCohortV4 raw_measurements
                chem_id = cand.get("chemical_identity")
                raw_m = cand.get("raw_measurements") if isinstance(cand.get("raw_measurements"), dict) else {}
                if stage == "stage2":
                    chem_failed = False
                    if isinstance(chem_id, dict):
                        if (
                            chem_id.get("confirmed") is False
                            or int(chem_id.get("proxy_substitution_count") or 0) > 0
                            or chem_id.get("required_endpoints_present") is False
                            or chem_id.get("receptor_present") is False
                            or chem_id.get("same_sequence_entity_collision") is True
                        ):
                            chem_failed = True
                    if raw_m:
                        if (
                            raw_m.get("chemical_identity_confirmed_flag") == 0
                            or float(raw_m.get("proxy_substitution_count") or 0) > 0
                            or raw_m.get("required_endpoints_present_flag") == 0
                            or raw_m.get("receptor_present_flag") == 0
                            or float(raw_m.get("same_sequence_entity_collision_flag") or 0) > 0
                        ):
                            chem_failed = True
                    if chem_failed:
                        verdict = "INSUFFICIENT_EVIDENCE"
                overall = verdict
                if stage == "stage1" and verdict == "PROMOTABLE":
                    verdict = "STAGE1_PASSED"
                verdicts = cand.get("verdicts") or {}
                member_id = line.get("member_id") or cand.get("member_id") or cand.get("candidate_id") or f"cand-{index:03d}"
                evaluation_id = cand.get("evaluation_id") or line.get("evaluation_id")
                if isinstance(evaluation_id, str) and evaluation_id.strip():
                    evaluation_id = evaluation_id.strip()
                else:
                    identity = [job, key, member_id, struct.get("sha256") or "",
                                spec.get("sha256") or "", criterion.get("sha256") or ""]
                    encoded = json.dumps(identity, separators=(",", ":")).encode("utf-8")
                    evaluation_id = "eval_" + hashlib.sha256(encoded).hexdigest()[:20]
                if evaluation_id in seen_evaluations:
                    if str(admitted["capability"]["version"]) in ("4", "5") or doc.get("schema") == "gx.candidate_cohort/4":
                        raise SchemaInvalid("Duplicate evaluation ID in a version 4/5 Job")
                    evaluation_id = f"{evaluation_id}:{job}:{index}"
                seen_evaluations.add(evaluation_id)
                model_id = (doc.get("produced_by") or {}).get("model_identity") or {}
                if stage == "stage2" and (
                    float(raw_m.get("orthogonality_non_af2_required_flag") or 0) > 0
                    or _is_non_orthogonal_status(model_id)
                ):
                    non_orthogonal_eval_ids.add(evaluation_id)
                rows.append({"canonical_entity_key": key, "evaluation_id": evaluation_id,
                             "job_id": job, "stage": stage, "disposition": verdict,
                             "overall_verdict": overall, "capability": capability,
                             "capability_version": str(admitted["capability"]["version"]),
                             "input_structure_artifact_ref": struct.get("artifact_ref"),
                             "input_structure_sha256": struct.get("sha256"),
                             "target_spec_artifact_ref": spec.get("artifact_ref"),
                             "parent_cohort_artifact_ref": cohort.get("artifact_ref"),
                             "geometry_verdict": verdicts.get("geometry_verdict"),
                             "site_contact_verdict": verdicts.get("site_contact_verdict"),
                             "pose_preservation_verdict": verdicts.get("pose_preservation_verdict"),
                             "member_id": member_id, "conformer_structure_sha256": struct.get("sha256"),
                             "evaluation_criteria_artifact_ref": criterion.get("artifact_ref"),
                             "evaluation_criteria_sha256": criterion.get("sha256"),
                             "target_spec_sha256": spec.get("sha256"), "parent_cohort_sha256": cohort.get("sha256"),
                             "verdicts": cand.get("verdicts"), "_binding": (line, struct, cohort, criterion, spec)})
    for row in rows:
        line, struct, parent, criterion, spec = row.pop("_binding")
        key = row["canonical_entity_key"]
        match = line.get("parent_match_evidence") or {}
        members = parents.get(parent.get("artifact_ref"), {}).get(key, set())
        expected = (row["member_id"], struct.get("sha256"), match.get("parent_evaluation_id"))
        hint = receipt(row["job_id"])["admission"].get("parameters", {}).get("parent_member_id")
        matches = [pair for pair in members if pair[1] == struct.get("sha256") and (not hint or pair[0] == hint)]
        source = published.get(struct.get("artifact_ref"))
        parent_source = published.get(parent.get("artifact_ref"))
        row["parent_identity_verified"] = bool(
            source and source["sha256"] == struct.get("sha256") and parent_source
            and parent_source["sha256"] == parent.get("sha256") == line.get("parent_cohort_sha256")
            and line.get("parent_match_type") == "exact_structure_sha256"
            and line.get("input_structure_sha256") == struct.get("sha256") == line.get("conformer_structure_sha256")
            and match.get("matched_sha256") == struct.get("sha256") and match.get("canonical_entity_key") == key
            and match.get("member_id") == row["member_id"] and matches == [expected])
        row["pre_frozen_policy"] = "unanimous_pass"
        if not (row["stage"] == "stage2" and criterion and spec and generated.get(key)):
            continue
        criteria_doc = document(criterion)
        if (criteria_doc.get("schema") in {"gx.evaluation_criteria/2", "gx.evaluation_criteria/3"}
                and criteria_doc.get("divergence_adjudication_policy") == SCOPED
                and criteria_doc.get("target_spec_sha256") == spec.get("sha256")
                and all(frozen_before_generation(criterion, g, spec) for g in generated[key])):
            row["pre_frozen_policy"] = SCOPED
    pending, unmapped = set(), []
    for job, stage in pending_jobs:
        if stage in ("stage1", "stage2"):
            digest = (inputs(job).get("structure") or {}).get("sha256")
            keys = structures.get(digest, ())
            if len(keys) == 1:
                pending.update(keys)
                continue
        unmapped.append(job)
    for node in conn.execute("""SELECT node_id,spec_json FROM v6_nodes
                                WHERE run_id=? AND job_id IS NULL""", (run_id,)):
        spec = json.loads(node["spec_json"])
        if str(spec.get("capability", "")).split("@", 1)[0] not in STAGES:
            continue
        raw_inputs = spec.get("inputs")
        if isinstance(raw_inputs, dict):
            ref = raw_inputs.get("structure")
        elif isinstance(raw_inputs, list) and raw_inputs:
            ref = raw_inputs[0] if isinstance(raw_inputs[0], str) else None
        else:
            ref = None
        source = published.get(ref) if isinstance(ref, str) else None
        keys = structures.get(source["sha256"], ()) if source else ()
        if len(keys) == 1:
            pending.update(keys)
        else:
            unmapped.append(node["node_id"])
    result = adjudicate(
        rows,
        generated,
        pending,
        rejected_generation={key for key, passed in generation_passes.items() if not any(passed)},
        non_orthogonal_eval_ids=non_orthogonal_eval_ids,
    )
    if not include_members:
        result.pop("evaluation_records")
        result.pop("unique_molecules")
    result["unmapped_unexecuted_jobs"] = unmapped
    return result
