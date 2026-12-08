"""Projection of the frozen head-to-tail distance rule on an individual verified structure."""
from __future__ import annotations

import json
from functools import lru_cache

from ..artifacts import ArtifactService
from ..domain import ids
from adapters.scientific.method_contracts import CLOSURE_OBSERVATION, observations, coordinate_binding

VERSION = CLOSURE_OBSERVATION
METRIC = "frozen_closure_bond_angstrom"


def projections(query, *, job_ids=None, pending=None):
    """Use one evidence snapshot, including the validity of the prepared observation's dependencies."""
    from .v62_sources import evidence_read
    with evidence_read(query.conn):
        return _projections(query, job_ids, pending)


def _projections(query, job_ids, pending):
    conn, rid, cursor = query.conn, query.scope_id, query.as_of_seq
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='p0_sci_verification_receipts'").fetchone():
        return []
    from .consumption_gate import receipts_at
    receipts, at = receipts_at(conn, cursor)
    sql = f"""SELECT r.job_id,r.capability,r.receipt_artifact_ref,r.receipt_sha256,r.summary_json
        FROM {receipts} r WHERE r.run_id=? AND EXISTS (
          SELECT 1 FROM events e WHERE e.run_id=r.run_id AND e.kind='job.transition'
          AND e.subject_id=r.job_id AND e.new_state='SUCCEEDED' AND e.event_id<=?)
        AND EXISTS (SELECT 1 FROM events e WHERE e.run_id=r.run_id AND e.kind='artifact.published'
          AND e.subject_id=r.receipt_artifact_ref AND e.event_id<=?)"""
    args = [*at, rid, cursor, cursor]
    if job_ids is not None:
        sql += " AND r.job_id IN (SELECT value FROM json_each(?))"
        args.append(json.dumps(sorted(set(job_ids))))
    from . import molecule_adjudication
    from .v62_sources import permits_evidence_io

    load_legacy = permits_evidence_io(conn)
    if load_legacy:
        from .evidence_audit_closeout import _load_published_json
        assets = ArtifactService(conn)
        load_json = lru_cache(None)(lambda ref, sha: _load_published_json(conn, assets, rid, ref, sha))
    states = {}
    claims = []
    for job, method, ref, sha, summary in conn.execute(sql, args):
        cached = json.loads(summary)
        facts = _prepared_observations(cached)
        if facts is None and not load_legacy and pending is not None and method.split("@")[0] in molecule_adjudication.STAGES:
            pending.append({"job_id": job, "source_artifact_ref": ref, "source_sha256": sha,
                            "status": "PENDING", "reason": "legacy_receipt_requires_read_snapshot"})
        if facts == [] and "frozen_closure_missing" in cached:
            continue
        outputs = {(name, digest): instance for name, digest, instance in conn.execute(
            """SELECT json_extract(a.provenance_json,'$.output_name'),a.sha256,a.artifact_ref FROM artifacts a
               WHERE a.run_id=? AND a.job_id=? AND a.published=1 AND EXISTS (SELECT 1 FROM events e
               WHERE e.run_id=a.run_id AND e.kind='artifact.published' AND e.subject_id=a.artifact_ref AND e.event_id<=?)""",
            (rid, job, cursor))}
        if not facts and load_legacy:
            receipt = load_json(ref, sha) or {}
            facts = _prepared_observations(receipt)
            if facts is None:
                intent = receipt.get("layer1_frozen_intent") or {}
                rule = (intent.get("input_pins") or {}).get("evaluation_criteria") or {}
                if rule.get("artifact_ref") and (intent.get("bond_range_angstrom") or intent.get("science_contract")):
                    cohort = next((load_json(inst, digest) for (name, digest), inst in outputs.items()
                                   if name == intent.get("cohort_output_name")), None) or {}
                    from .sci_verification import _coordinate_members
                    facts = observations(intent, (receipt.get("layer3_coordinate_recomputation") or {}).get("structures", []),
                                         load_json(rule["artifact_ref"], rule.get("sha256")), list(_coordinate_members(cohort.get("candidates", ()))))
        if not facts:
            continue
        for observation in facts:
            instance = outputs.get((observation["structure_output"], observation["conformer_structure_sha256"]))
            missing = set(observation.get("missing_reasons", ()))
            if instance is None and observation.get("measured_coordinate", True):
                missing.add("structure_publication_unresolved")
            deps = sorted({r for r in (ref, instance, *observation["dependency_refs"]) if r})
            if "bound_evaluations" in observation:
                subjects = [dict(s, cohort_ref=s.get("cohort_ref") or outputs.get((s["cohort_output"], s["cohort_sha256"])))
                            for s in observation["bound_evaluations"]]
                observation = dict(observation, bound_evaluations=subjects)
                deps = sorted(set(deps) | {s["cohort_ref"] for s in subjects if s["cohort_ref"]})
                if any(not s["cohort_ref"] for s in subjects):
                    missing.add("cohort_publication_unresolved")
            for dep in deps:
                if dep not in states:
                    states[dep] = query.source(dep)
                if states[dep].status != "ELIGIBLE":
                    missing.add(states[dep].reason_code)
            row = dict(observation, job_id=job, capability=method, structure_ref=instance, source_artifact_ref=ref,
                       source_sha256=sha, dependency_refs=deps, status="UNASSESSED" if missing else observation["measured_state"],
                       missing_reasons=sorted(missing))
            row["assessment_revision"] = ids.sha256_of_obj(row)
            claims.append(row)
    return sorted(claims, key=scope_order)


def _prepared_observations(receipt):
    rows = receipt.get("frozen_closure_observations")
    if rows is not None:
        facts = [*rows, *receipt.get("frozen_closure_missing", ())]
        if (facts or receipt.get("frozen_closure_version") == VERSION) and all(row.get("evaluator") == VERSION for row in facts):
            return facts
    return None


def scope_order(row):
    return tuple(row[k] for k in ("criteria_sha256", "target_spec_sha256", "candidate",
                                  "conformer_structure_sha256", "job_id", "source_pointer"))


def revision(claims, decision_ref):
    return {"evaluator": VERSION,
            "assessment_revision": ids.sha256_of_obj(sorted({c["assessment_revision"] for c in claims})),
            "decision_ref": decision_ref, "conformer_assessments": len(claims),
            "direct_rmsd_without_frozen_cutoff": sorted({c["criteria_sha256"] for c in claims
                                                        if c.get("direct_rmsd_threshold") is None}),
            "review_option": "Inspect the scoped coordinate and its verification receipt before choosing follow-up."}


def brief(claims):
    """Show adverse/unassessed scopes first. The full snapshot retains every assessment revision."""
    return sorted(claims, key=lambda row: row["status"] == "MET")


def _prior(conn, rid, context):
    if not context:
        return None
    row = conn.execute("""SELECT event_cursor,json_extract(snapshot_json,'$.goal_version'),
        json_extract(snapshot_json,'$.closure_assessments'),json_extract(snapshot_json,'$.pending_closure_receipts'),
        (SELECT json_group_object(json_extract(n.value,'$.job_id'),json_extract(n.value,'$.result_ref'))
         FROM json_each(c.snapshot_json,'$.nodes') n WHERE json_extract(n.value,'$.job_id') IS NOT NULL
         AND json_extract(n.value,'$.result_ref') IS NOT NULL)
        FROM research_contexts c WHERE run_id=? AND context_ref=? AND json_extract(snapshot_json,'$.scope')='run'
        AND json_extract(snapshot_json,'$.frozen_closure_revision.evaluator')=?""", (rid, context, VERSION)).fetchone()
    if row:
        return row[0], row[1], json.loads(row[2]), json.loads(row[3] or "[]"), json.loads(row[4])


def withdrawal_changes(conn, rid, after, context):
    """Only a change of support of a previously visible claim can notify this Lead."""
    from .v62_sources import EvidenceQuery
    from . import v621_policy
    withdrawals = conn.execute("""SELECT event_id,kind,subject_id,payload_json FROM events
        WHERE kind='evidence.withdrawal.observed' AND event_id>? ORDER BY event_id""", (after,)).fetchall()
    if not withdrawals or not (prior := _prior(conn, rid, context)):
        return []
    deps = sorted({dep for row in prior[2] for dep in row["dependency_refs"]})
    rule = v621_policy.pinned(conn, rid)
    changes = []
    for row in withdrawals:
        cursor = row["event_id"]
        before = EvidenceQuery(conn, rid, cursor-1, rule, "LEAD")
        at = EvidenceQuery(conn, rid, cursor, rule, "LEAD")
        for dep in deps:
            if before.source(dep).reason_code != at.source(dep).reason_code:
                # Expose the affected local instance; a parent Run may own the withdrawing source.
                changes.append(dict(row, subject_id=dep, payload_json=json.dumps({"affected_artifact_ref": dep})))
                break
    return changes


def attach_brief(conn, packet, prior_context=None):
    """Preserve the seat's actual node visibility, frozen event cursor and prior selection."""
    from .v62_sources import EvidenceQuery
    from . import v621_policy
    visible_jobs = {n["job_id"]: n["result_ref"] for n in packet["nodes"] if n.get("result_ref") and n.get("job_id")}
    if not visible_jobs:
        return
    rid, cursor = packet["run_id"], packet["trigger"]["through_cursor"]
    query = EvidenceQuery(conn, rid, cursor, v621_policy.pinned(conn, rid), "LEAD")
    pending = []
    refresh = set(visible_jobs)
    retained = []
    prior = _prior(conn, rid, prior_context)
    if prior and prior[0] <= cursor and prior[1] == packet.get("goal_version"):
        start, _, old, incomplete, covered = prior
        changed = {job for job in visible_jobs if visible_jobs[job] != covered.get(job)}
        changed.update(item["job_id"] for item in incomplete)
        # A withdrawal can invalidate transitive ancestry across Runs. Check the full visible set
        # for that relatively rare event; ordinary settlement adds only the newly visible Jobs.
        withdrawal = conn.execute("""SELECT 1 FROM events WHERE event_id>? AND event_id<=?
            AND kind='evidence.withdrawal.observed' LIMIT 1""", (start, cursor)).fetchone()
        if not withdrawal:
            changed.update(r["job_id"] for r in old if r["missing_reasons"])
            changed.update(row[0] for row in conn.execute("""SELECT a.job_id FROM events e JOIN artifacts a
                ON a.artifact_ref=e.subject_id WHERE e.run_id=? AND e.kind='artifact.published'
                AND e.event_id>? AND e.event_id<=? AND a.kind='sci_verification_receipt'""", (rid, start, cursor)))
            refresh &= changed
            retained = [r for r in old if r["job_id"] in visible_jobs and r["job_id"] not in refresh]
    assessed = sorted([*retained, *(projections(query, job_ids=refresh, pending=pending) if refresh else [])], key=scope_order)
    if pending or assessed:
        packet["evidence_refs"] = list(dict.fromkeys([*packet["evidence_refs"],
            *(claim["source_artifact_ref"] for claim in (*pending, *assessed))]))
    if pending:
        packet["pending_closure_receipts"] = pending
    if assessed:
        packet["closure_assessments"] = brief(assessed)
        decision = (packet.get("previous_decision") or {}).get("decision_ref")
        packet["frozen_closure_revision"] = revision(assessed, decision)


def apply_to_ledger(claims, records, rows):
    """Only the cohort's evaluated coordinate can affect that evaluation's frozen verdict."""
    from collections import defaultdict
    legacy = defaultdict(list)
    cohort_rows = {}
    needed = {}
    for rec in records:
        if not rec.get("role_assessment") and not rec.get("adjudication_exclusion"):
            key = tuple(rec.get(k) or None for k in ("job_id", "criteria_sha256", "target_spec_sha256",
                                                     "conformer_structure_sha256"))
            legacy[key].append(rec)
            cohort_rows[rec["source_artifact_ref"], rec.get("cohort_pointer")] = rec
            if rec.get("closure_rule") and rec.get("eval_role") == "candidate_eval":
                needed[id(rec)] = rec
    for claim in claims:
        if "bound_evaluations" in claim:
            matches = [cohort_rows[key] for subject in claim["bound_evaluations"]
                       if (key := (subject["cohort_ref"], subject["cohort_pointer"])) in cohort_rows]
        else:
            # Pre-binding receipts attest an original job, coordinate and evaluated spelling.
            key = tuple(claim[k] or None for k in ("job_id", "criteria_sha256", "target_spec_sha256",
                                                   "conformer_structure_sha256"))
            records_in_scope = legacy.get(key, ())
            bindings = claim.get("bound_candidates")
            if bindings is None:
                matches = [rec for rec in records_in_scope if coordinate_binding({"sequence": rec["candidate"]}, claim) is not None]
            else:
                matches = [rec for rec in records_in_scope if any(b["candidate"] == rec["candidate"] and
                           (not b["evaluation_id"] or b["evaluation_id"] == rec["evaluation_id"]) for b in bindings)]
        for rec in matches:
            needed.pop(id(rec), None)
            rec["metrics"].append(dict(required_claim=True, **{k: claim[k] for k in (
                "metric_id", "status", "value", "threshold", "assessment_revision", "conformer_structure_sha256")}))
        participant = any(r.get("eval_role") == "candidate_eval" for r in matches)
        display = f"{claim['value']:g} {claim['unit']}" if claim["value"] is not None else "UNASSESSED"
        if variants := claim.get("bond_length_candidates_angstrom"):
            display = " / ".join("?" if d is None else f"{d:g}" for d in variants) + " " + claim["unit"]
        if reasons := claim.get("topology_refutations"):
            display += " (" + ", ".join(reasons) + ")"
        rows.append(dict(claim, raw_display=display, canonical_entity_key=next((r["canonical_entity_key"] for r in matches), None),
                         dimension="frozen_closure_geometry", eval_role="candidate_eval" if participant else "observation",
                         affects_promotion=participant, reference_pose_ref=claim.get("structure_ref"),
                         note=", ".join(claim["missing_reasons"])))

    # A failed coordinate verifier may have produced no usable observation at all.
    # Keep the admitted requirement on just the candidate whose output was published.
    for rec in needed.values():
        rule = rec["closure_rule"]
        fields = ("job_id", "candidate", "evaluation_id", "canonical_entity_key",
                  "target_spec_sha256", "criteria_sha256", "conformer_structure_sha256",
                  "capability", "eval_role", "source_artifact_ref")
        row = dict(rule, **{k: rec[k] for k in fields}, dimension="frozen_closure_geometry",
                   value=None, status="UNASSESSED", raw_display="UNASSESSED", required_claim=True,
                   threshold_unit=rule.get("unit"), affects_promotion=True, missing_reasons=["closure_coordinate_missing"])
        rec["metrics"].append(row)
        rows.append(row)
