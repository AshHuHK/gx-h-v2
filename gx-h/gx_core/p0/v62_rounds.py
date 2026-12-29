"""Settle Goal research rounds from published work and record the Lead's convergence decision."""

import json
from collections import defaultdict
from typing import NamedTuple

from ..artifacts import ArtifactService
from ..domain import clock, ids
from ..errors import GxError, SchemaInvalid, ScopeDenied, StaleRevision
from ..persistence import store
from . import v621_goal_scope

VERSION = "gx.research.v6.2b.1"
OWNER = "v62.rounds"
FORMAL_ROUNDS = "gx.formal-rounds/1"


class _RoundPolicy(NamedTuple):
    threshold: int
    advisory: bool
    formal: bool


def _policy(conn, rid):
    row = conn.execute(
        """SELECT json_extract(inputs_json,'$.inputs.research_evidence_version'),
                  json_extract(inputs_json,'$.inputs.research_catalog.policy.effort'),
                  json_extract(inputs_json,'$.inputs.research_catalog.policy.no_progress_rounds'),
                  json_extract(inputs_json,'$.inputs.research_catalog.policy.stagnation_policy'),
                  json_extract(inputs_json,'$.inputs.research_catalog.policy.round_policy')
           FROM runs WHERE run_id=?""", (rid,)
    ).fetchone()
    if row and row[0] == VERSION and row[1] in ("medium", "deep"):
        return _RoundPolicy(row[2] or 2, row[3] == "advisory", row[4] == FORMAL_ROUNDS)
    return None


def _normalize(text):
    return " ".join(text.casefold().split())


def _key(kind, basis):
    return kind + ":" + ids.sha256_of_obj(basis)


def _round_id(rid, version, number):
    return _key("round", [rid, number] if version is None else [rid, version, number])


def _sealed(conn, rid, version, number):
    return conn.execute("SELECT 1 FROM research_rounds WHERE round_id=? AND run_id=? AND created_by=?",
                        (_round_id(rid, version, number), rid, OWNER)).fetchone() is not None


def _formal_member(grant):
    # The host froze the hierarchy role on admission. Counterevidence can change closeout
    # and wake the Lead, never retroactively change membership or the round limit.
    from . import module_hierarchy
    return not (grant.get("diagnostic_readonly") or grant.get("closeout_audit")
                or (grant.get("module_role") == module_hierarchy.ROLE_CONSULTATION_WORKER
                    and grant.get("consultation_kind") == module_hierarchy.CONSULTATION_ORDINARY))


def opening_number(conn, rid, *, recipe=False):
    """A recipe starts a fresh wave. An ordinary commission may join the latest unsealed one."""
    version = v621_goal_scope.active(conn, rid)
    candidates = conn.execute(
        """SELECT round,grant_json FROM v62_modules
           WHERE run_id=? AND (? IS NULL OR goal_version=?) ORDER BY round DESC""", (rid, version, version))
    for member in candidates:
        if _formal_member(json.loads(member["grant_json"])):
            number = member["round"]
            return number + 1 if recipe or _sealed(conn, rid, version, number) else number
    return 1


def require_open_round(conn, rid, policy, number, parent, grant):
    """Check a new commission after idempotency lookup, including in the admission transaction."""
    if policy.get("round_policy") != FORMAL_ROUNDS:
        return
    if parent is not None and number != parent["round"]:
        raise ScopeDenied("A consultation must inherit its parent's round",
                          details={"reason": "parent_round_mismatch", "round": parent["round"]})
    if not _formal_member(grant):
        return
    if policy.get("explicit_round_limit") and number > policy["max_rounds"]:
        raise ScopeDenied("This research effort does not grant this module round")
    if _sealed(conn, rid, v621_goal_scope.active(conn, rid), number):
        raise StaleRevision("The research round was sealed. Retry without a round or choose an unsealed round.",
                            details={"reason": "research_round_sealed", "round": number})


def _waiting(conn, rid):
    from . import module_hierarchy, v62_reports
    version = v621_goal_scope.active(conn, rid)
    # A private module is represented by its delegated identity, even when it has internal Jobs.
    # Pure read-only diagnostic seats and ordinary L2 consultation workers without counterevidence
    # do not stall Run convergence or closeout.
    items = [
        dict(kind="module", module_instance_id=m["module_instance_id"], round=m["round"])
        for m in conn.execute(
            "SELECT * FROM v62_modules WHERE run_id=? AND status='OPEN' "
            "AND (? IS NULL OR goal_version=?) ORDER BY rowid", (rid, version, version)
        )
        if not module_hierarchy.exempt_from_run_closeout(conn, rid, m)
    ]
    released = v62_reports._released(conn, rid)
    items.extend(
        dict(kind="report_release", module_instance_id=m["module_instance_id"], round=m["round"])
        for m in conn.execute(
            """SELECT m.*, r.report_ref FROM v62_modules m JOIN v62_module_reports r
               USING(module_instance_id,run_id) WHERE m.run_id=? AND (? IS NULL OR m.goal_version=?)
               ORDER BY m.rowid""", (rid, version, version)
        )
        if m["module_instance_id"] not in released
        and not module_hierarchy.exempt_from_run_closeout(conn, rid, m, report_ref=m["report_ref"])
    )
    items.extend(dict(kind="node", node_id=n[0], status=n[1]) for n in conn.execute(
        """SELECT n.node_id,n.status FROM v6_nodes n WHERE n.run_id=?
           AND n.status IN ('PENDING','RUNNING','CANCEL_REQUESTED')
           AND NOT EXISTS (SELECT 1 FROM v62_modules m WHERE m.branch_id=n.branch_id)
           AND (? IS NULL OR EXISTS(SELECT 1 FROM v6_decisions d JOIN v6_decision_tasks t USING(task_id)
               WHERE d.decision_ref=n.decision_ref AND t.goal_version=?))
           ORDER BY n.rowid""", (rid, version, version)
    ))
    items.extend(dict(kind="operator", approval_id=a[0]) for a in conn.execute(
        """SELECT a.approval_id FROM approvals a WHERE a.run_id=? AND a.status='PENDING'
           AND NOT EXISTS(SELECT 1 FROM submissions s JOIN v6_decision_tasks t USING(task_id)
               WHERE a.subject_kind='submission' AND a.subject_id=s.submission_id AND t.goal_version!=?)
           ORDER BY a.rowid""", (rid, version)
    ))
    return items


def _members(conn, rid, policy=None):
    policy = policy or _policy(conn, rid)
    version = v621_goal_scope.active(conn, rid)
    rows = conn.execute(
        """SELECT m.round,m.module_instance_id,m.module_id,m.module_version,m.focus,m.expected_delivery,
                  m.parent_context_ref,m.status,m.snapshot_json,m.grant_json,r.report_ref,t.status AS parent_status
           FROM v62_modules m JOIN tasks t ON t.task_id=m.parent_task_id
           LEFT JOIN v62_module_reports r ON r.run_id=m.run_id AND r.module_instance_id=m.module_instance_id
           WHERE m.run_id=? AND (? IS NULL OR m.goal_version=?) AND NOT EXISTS
           (SELECT 1 FROM research_rounds rr WHERE rr.run_id=m.run_id AND rr.created_by=?
            AND json_extract(rr.sealed_json,'$.round')=m.round AND
            (? IS NULL OR json_extract(rr.sealed_json,'$.goal_version')=m.goal_version))
           ORDER BY m.round,m.rowid""", (rid, version, version, OWNER, version)
    )
    grouped = defaultdict(list)
    for row in rows:
        if policy and policy.formal and not _formal_member(json.loads(row["grant_json"])):
            continue
        grouped[row["round"]].append(row)
    return grouped


def _history(conn, rid, cursor=None, *, goal_version=None):
    version = v621_goal_scope.active(conn, rid) if goal_version is None else goal_version
    return [json.loads(row[0]) for row in conn.execute(
        """SELECT r.sealed_json FROM research_rounds r JOIN events e
           ON e.run_id=r.run_id AND e.kind='v62.round.settled' AND e.subject_id=r.round_id
           WHERE r.run_id=? AND r.created_by=? AND (? IS NULL OR e.event_id<=?)
           AND (? IS NULL OR json_extract(r.sealed_json,'$.goal_version')=?) ORDER BY r.round_index""",
        (rid, OWNER, cursor, cursor, version, version),
    )]


def _cursor(conn, rid):
    return conn.execute("SELECT coalesce(max(event_id),0) FROM events WHERE run_id=?", (rid,)).fetchone()[0]


def _reference(conn, rid, ref, scope, cursor):
    """Only evidence and output owners determine the scientific nature of a source."""
    from . import v62_outputs, v62_sources

    row = conn.execute("SELECT kind,sha256,origin,job_id FROM artifacts WHERE run_id=? AND artifact_ref=? "
                       "AND published=1", (rid, ref)).fetchone()
    if not row:
        return None
    if row["kind"] in ("v62_evidence_review", "v62_source_extraction"):
        fact = v62_sources.claim_ground(conn, rid, ref, scope, cursor)
        if (fact and fact.get("source_class") == "reviewed_source_evidence"
                and fact.get("record_nature") == "formal_evidence" and fact.get("verdict") == "SUPPORTED"):
            kind = {"supports": "reviewed_evidence", "opposes": "counterevidence",
                    "unresolved": "reviewed_uncertainty"}.get(fact["direction"])
            if kind:
                basis = [fact.get(field) for field in ("source_sha256", "segment_id", "quote_sha256",
                                                       "applicability", "target_claim_ref")]
                return kind, _key(kind, basis)
        return None
    if not row["job_id"] and (row["origin"] != "INGEST" or not conn.execute(
        """SELECT 1 FROM events WHERE run_id=? AND kind='v6.observation.added' AND event_id<=?
           AND json_extract(payload_json,'$.artifact_ref')=? AND json_type(payload_json,'$.acquisition')='object'
           LIMIT 1""", (rid, cursor, ref)
    ).fetchone()):
        return None  # A raw material or module suggestion has no acquired-measurement record.
    fact = v62_outputs.classify(conn, rid, ref, scope=scope, through_event=cursor)
    nature = fact.get("nature")
    if nature == "community_lead" or "community_lead" in fact.get("upstream_natures", ()):
        return None
    if fact.get("record_kind") in ("job_output", "supplied_observation"):
        if "model_prediction" in fact.get("upstream_natures", []):
            nature = "model_prediction"
        if nature == "observed" or (nature == "analysis" and fact.get("original_observations")):
            lineage = fact["dependencies"]
            basis = [row["sha256"], sorted(p["sha256"] for p in fact["data_refs"]),
                     lineage["acquisition"], lineage["source"]]
            return nature, _key(nature, basis)
        if nature == "model_prediction":
            return nature, _key(nature, row["sha256"])
    return None


def early_reason(conn, module, bundle):
    """Contribute an optional early reason to A's single, idempotent release owner."""
    rid = module["run_id"]
    if not _policy(conn, rid):
        return None
    version = v621_goal_scope.active(conn, rid)
    subjects = {"run", rid, module["scope"], module["module_instance_id"], module["branch_id"]}
    prior = conn.execute(
        """SELECT d.receipt_json FROM v6_decisions d JOIN v6_decision_tasks t USING(task_id)
           WHERE d.run_id=? AND t.scope='run' AND (? IS NULL OR t.goal_version=?)
           ORDER BY d.rowid DESC LIMIT 1""", (rid, version, version)
    ).fetchone()
    watches = json.loads(prior[0])["reconsider_when"] if prior else []
    if any(w["event"] == "module_report" and w["subject_ref"] in subjects for w in watches):
        return "reconsider_when"
    # The finding can flag an adverse result for inspection. GX's evidence owners decide
    # whether an original qualifies as scientific counterevidence for round/claim assessment.
    for finding in bundle["findings"]:
        if finding.get("kind") != "counterevidence":
            continue
        for ref in finding["source_refs"]:
            fact = _reference(conn, rid, ref, module["scope"], _cursor(conn, rid))
            if fact and fact[0] in ("observed", "analysis", "counterevidence"):
                return "critical_counterevidence"
    return None


def _source_versions(conn, rid, sources, cursor):
    """Use original pins even when a later inquiry cites a new wrapper for the same material."""
    from . import v62_sources

    queue, visited, versions = list(sources), set(), set()
    while queue:
        ref = queue.pop()
        if ref in visited:
            continue
        visited.add(ref)
        meta = conn.execute("SELECT kind,sha256 FROM artifacts WHERE run_id=? AND artifact_ref=?",
                            (rid, ref)).fetchone()
        if not meta:
            continue
        if meta["kind"] == "module_report_bundle":
            receipt = conn.execute("SELECT receipt_json FROM v62_module_reports WHERE run_id=? AND report_ref=?",
                                   (rid, ref)).fetchone()
            if receipt:
                queue.extend(json.loads(receipt[0])["source_refs"])
            continue
        if meta["kind"] in ("v62_evidence_review", "v62_source_extraction"):
            doc = v62_sources.claim_ground(conn, rid, ref, "run", cursor)
            if doc:
                versions.add(_key("span", [doc["source_sha256"], doc["segment_id"], doc["quote_sha256"]]))
            continue
        versions.add(meta["sha256"])
    return sorted(versions)


def _report(conn, rid, member, cursor):
    ref = member["report_ref"]
    bundle = ArtifactService(conn).read_json(ref)
    # The report owner has checked each referenced artifact and its read or Job receipt.
    sources = {s["artifact_ref"]: s for s in bundle["sources"] if s["receipts"]}
    source_hashes = _source_versions(conn, rid, sources, cursor)
    facts = {}
    for source in sources:
        value = _reference(conn, rid, source, "run", cursor)
        if value:
            kind, key = value
            facts[key] = dict(kind=kind, reference=source)
    gaps = {}
    if bundle["author"]["kind"] == "MODULE" and source_hashes and (bundle["status"] == "COMPLETE" or bundle["findings"]):
        from . import v621_gaps, v621_policy
        current = v621_policy.enabled(conn, rid)
        report_event = None
        if current and bundle["gaps"]:
            report_event = conn.execute("SELECT json_extract(receipt_json,'$.event_id') FROM v62_module_reports "
                                        "WHERE run_id=? AND report_ref=?", (rid, ref)).fetchone()[0]
        for question in bundle["gaps"]:
            if current:
                gap = v621_gaps.declaration(bundle, question, source_hashes, ref, report_event)
                key = gap["gap_ref"]
            else:
                key = _key("gap", [rid, _normalize(question), source_hashes])
                gap = dict(gap_ref=key, question=question, report_ref=ref)
            gaps[key] = {**gap, "source_refs": sorted(sources)}
            facts[key] = dict(kind="new_gap", reference=key, **gaps[key])
    # A new, completed inquiry can confirm an existing answer. The inquiry and its
    # underlying source versions are stable across new module IDs, prose and report refs.
    snap, grant = (json.loads(member[k]) for k in ("snapshot_json", "grant_json"))
    inquiry = [member["module_id"], member["module_version"], _normalize(member["focus"]),
               _normalize(member["expected_delivery"]), _source_versions(conn, rid,
                   [m["artifact_ref"] for m in snap["materials"]], cursor),
               sorted(grant["capabilities"]), source_hashes]
    ready = bool(gaps or any(f["source_refs"] and all(s in sources for s in f["source_refs"])
                            for f in bundle["findings"]))
    return facts, gaps, _key("inquiry", inquiry) if ready else None


def _event_facts(conn, rid, after, through):
    from . import v62_lead

    facts, failures = {}, []
    private = v62_lead.branch_ids(conn, rid)
    version = v621_goal_scope.active(conn, rid)
    after = max(after, v621_goal_scope.start_cursor(conn, rid, version) - 1)
    for row in conn.execute(
        """SELECT event_id,kind,subject_id,reason,payload_json FROM events WHERE run_id=? AND event_id>? AND event_id<=?
           AND kind IN ('v6.node.settled','v6.observation.added','v6.claim.adopted','v62.claim.reassessed',
                        'v6.branch.stop_requested','v62.gap.resolved','v62.source.reviewed') ORDER BY event_id""", (rid, after, through)
    ):
        p = store.loads(row, "payload_json")
        if not v621_goal_scope.applies(conn, rid, row, p, version):
            continue
        if v62_lead.internal_event(row, private) or str(p.get("scope", "")).startswith("module:"):
            continue
        kind, ref = row["kind"], None
        value = None
        if kind == "v6.node.settled":
            condition = p.get("condition", {})
            if condition.get("reason") == "evidence_condition_false":
                gate = condition["gate"]
                key = _key("candidate_excluded", [condition["source_sha256"], condition["result_sha256"],
                                                  gate["pointer"], gate["equals"]])
                facts[key] = dict(kind="candidate_excluded", reference=condition["result_ref"],
                                  node_id=row["subject_id"], event_id=row["event_id"])
                continue
            if p.get("dependency", {}).get("reason") == "evidence_route_blocked":
                continue
            if p.get("status") in ("FAILED", "BLOCKED", "CANCELLED"):
                failures.append(dict(node_id=row["subject_id"], event_id=row["event_id"], status=p["status"],
                                     job_id=p.get("job_id"), reason=row["reason"]))
            elif p.get("job_id") and p["status"] in ("SUCCEEDED", "REUSED"):
                from . import v62_outputs
                for output in v62_outputs.published_outputs(conn, rid, p["job_id"]):
                    ref = output["artifact_ref"]
                    result = _reference(conn, rid, ref, "run", through)
                    if result:
                        label, key = result
                        facts[key] = dict(kind=label, reference=ref, event_id=row["event_id"])
            continue
        if kind == "v6.observation.added" or (kind == "v62.source.reviewed" and p.get("scope") == "run"):
            ref = p["artifact_ref"]
            value = _reference(conn, rid, ref, "run", through)
        elif kind == "v62.claim.reassessed":
            ref = p["claim_ref"]
            value = "claim_changed", _key("claim", [row["subject_id"], p["before"], p["after"],
                                                    p["direction"], p["evidence_refs"]])
        elif kind == "v6.claim.adopted":
            from . import v6_claims
            ref = p["claim_revision_id"]
            claim = v6_claims.read_revision(conn, rid, ref)
            if claim and not str(claim["decision_scope"]).startswith("module:"):
                maturity = claim.get("maturity", {})
                value = "claim_changed", _key("claim", [claim["statement"], claim["scope"], claim["level"],
                                                       maturity.get("stage"), maturity.get("direction")])
        elif kind == "v62.gap.resolved":
            ref = p["gap_ref"]
            value = "resolved_gap", _key("resolved_gap", ref)
        elif kind == "v6.branch.stop_requested" and row["subject_id"] not in private:
            ref = p["decision_id"]
            decision = conn.execute("SELECT request_json FROM v6_decisions WHERE run_id=? AND decision_ref=?",
                                    (rid, ref)).fetchone()
            if decision and json.loads(decision[0])["decision"]["evidence_refs"]:
                value = "candidate_excluded", _key("candidate_excluded", row["subject_id"])
        if value:
            name, key = value
            facts[key] = dict(kind=name, reference=ref, event_id=row["event_id"])
    return facts, failures


def _present(member):
    return {k: member[k] for k in ("module_instance_id", "module_id", "focus", "expected_delivery")}


def _calculate(conn, rid, rounds, policy, cursor):
    version = v621_goal_scope.active(conn, rid)
    history = _history(conn, rid)
    seen = {key for entry in history for key in (*entry["new_facts"], *entry.get("initial_known_facts", []))}
    inquiries = {k for entry in history for k in entry["inquiries"]}
    streak = history[-1]["consecutive_no_progress"] if history else 0
    indexes = list(rounds)
    initial = {}
    if history:
        after = history[-1]["through_cursor"]
    else:
        first_context = rounds[indexes[0]][0]["parent_context_ref"]
        after = conn.execute("SELECT event_cursor FROM research_contexts WHERE context_ref=?", (first_context,)).fetchone()[0]
        initial, _ = _event_facts(conn, rid, 0, after)
        seen.update(initial)
    plans = []
    for index, number in enumerate(indexes):
        members = rounds[number]
        # If several rounds drained between ticks, attribute public events through each
        # round's own release; the last includes any observation we were waiting for.
        through = cursor
        if index + 1 < len(indexes):
            eligible = json.dumps([m["module_instance_id"] for m in members]) if policy.formal else None
            released = conn.execute("""SELECT max(w.event_id) FROM v62_module_wakes w JOIN events e USING(event_id)
                WHERE w.run_id=? AND w.round=? AND (? IS NULL OR json_extract(e.payload_json,'$.goal_version')=?)
                AND (? IS NULL OR EXISTS (SELECT 1 FROM json_each(e.payload_json,'$.module_instance_ids') m
                     WHERE m.value IN (SELECT value FROM json_each(?))))""",
                (rid, number, version, version, eligible, eligible)).fetchone()[0]
            through = max(after, released or after)
        facts, failures = _event_facts(conn, rid, after, through)
        gaps, asked, deliveries = {}, set(), []
        for m in members:
            result = dict(module_instance_id=m["module_instance_id"], status=m["status"], report_ref=m["report_ref"])
            if m["report_ref"]:
                added, missing, inquiry = _report(conn, rid, m, through)
                facts.update(added)
                gaps.update(missing)
                if inquiry:
                    asked.add(inquiry)
            deliveries.append(result)
        novel = {k: v for k, v in facts.items() if k not in seen}
        fresh = sorted(asked - inquiries)
        outcome = "progress" if novel else "no_progress" if fresh else "uncounted"
        previous = streak
        if novel:
            streak = 0
        elif fresh:
            streak += 1
        result = dict(round=number, through_cursor=through, outcomes=deliveries, outcome=outcome,
                      new_facts=novel, inquiries=fresh, execution_failures=failures, consecutive_no_progress=streak,
                      no_progress_rounds=policy.threshold, reconsider=previous < policy.threshold <= streak)
        if policy.advisory:
            result["repeated_measurement_refs"] = sorted({fact["reference"] for key, fact in facts.items()
                if key in seen and fact["kind"] in ("analysis", "observed")})
        if version is not None:
            result["goal_version"] = version
        if index == 0 and initial:
            result["initial_known_facts"] = sorted(initial)
        plans.append((members[0]["parent_context_ref"], [_present(m) for m in members], result, gaps))
        seen.update(novel)
        inquiries.update(fresh)
        after = through
    return plans


def reconcile(conn, rid):
    """Seal once the expected work has drained. Prepare original reads outside the writer."""
    policy = _policy(conn, rid)
    if not policy:
        return
    rounds = _members(conn, rid, policy)
    if not rounds or _waiting(conn, rid):
        return
    conn.execute("SAVEPOINT v62_round_capture")
    try:
        cutoff = _cursor(conn, rid)
        rounds = _members(conn, rid, policy)
        if not rounds or _waiting(conn, rid):
            return
        from . import v6_goal
        # A permits the opening Lead to add another member to its current round, even
        # after an early release or withdrawal of all the existing members.
        if any(m["parent_status"] in v6_goal.ACTIVE_TASKS for group in rounds.values() for m in group):
            return
        plans = _calculate(conn, rid, rounds, policy, cutoff)
    finally:
        conn.execute("RELEASE v62_round_capture")
    with store.transaction(conn, transaction_owner=OWNER, operation="settle", run_id=rid):
        if _cursor(conn, rid) != cutoff or _waiting(conn, rid):
            return
        for context, expected, result, gaps in plans:
            number = result["round"]
            physical = number
            if "goal_version" in result:
                # The shared history uses a Run-wide sequence; its signed content
                # records the per-objective number shown to the researcher.
                physical = conn.execute("SELECT coalesce(max(round_index),0)+1 FROM research_rounds WHERE run_id=?",
                                        (rid,)).fetchone()[0]
            key = _round_id(rid, result.get("goal_version"), number)
            now = clock.now_iso()
            conn.execute(
                """INSERT INTO research_rounds(round_id,run_id,round_index,context_ref,expected_json,
                   expected_sha256,status,sealed_json,sealed_sha256,created_by,created_at,sealed_at,closed_at)
                   VALUES(?,?,?,?,?,?,'COMMITTED',?,?,?,?,?,?)""",
                (key, rid, physical, context, store._j(expected), ids.sha256_of_obj(expected), store._j(result),
                 ids.sha256_of_obj(result), OWNER, now, now, now),
            )
            for gap in gaps.values():
                conn.execute(
                    """INSERT INTO gaps(gap_id,run_id,namespace,status,gap_kind,question,missing,origin,
                       created_at,updated_at) VALUES(?,?,?,'OPEN','missing_information',?,?,?,?,?)
                       ON CONFLICT(gap_id) DO NOTHING""",
                    (gap["gap_ref"], rid, rid, gap["question"], gap["question"], OWNER, now, now),
                )
            store.append_event(conn, kind="v62.round.settled", run_id=rid, actor=OWNER,
                               subject_kind="round", subject_id=key, payload={
                                   k: result[k] for k in ("round", "through_cursor", "outcome",
                                                          "consecutive_no_progress", "reconsider", "goal_version") if k in result})


def _convergence(conn, rid, cursor=None):
    version = v621_goal_scope.active(conn, rid)
    row = conn.execute(
        """SELECT payload_json FROM events WHERE run_id=? AND kind='v62.convergence.entered'
           AND (? IS NULL OR event_id<=?) AND (? IS NULL OR json_extract(payload_json,'$.goal_version')=?)
           ORDER BY event_id LIMIT 1""", (rid, cursor, cursor, version, version)
    ).fetchone()
    return json.loads(row[0]) if row else None


def _streak(conn, rid, threshold):
    version = v621_goal_scope.active(conn, rid)
    entry = conn.execute(
        """SELECT json_extract(sealed_json,'$.consecutive_no_progress') FROM research_rounds
           WHERE run_id=? AND created_by=? AND (? IS NULL OR json_extract(sealed_json,'$.goal_version')=?)
           ORDER BY round_index DESC LIMIT 1""", (rid, OWNER, version, version)
    ).fetchone()
    return bool(entry and entry[0] >= threshold)


def require_exploration(conn, rid, *, route_intent=None):
    """The ordinary module admission owner calls this after its duplicate-operation lookup."""
    if route_intent is not None:
        from . import harness_policy, v6_routes
        if not harness_policy.active(conn, rid):
            raise ScopeDenied("This Goal does not support route-scoped delegation")
        v6_routes.require_open(conn, rid, route_intent)
        return
    policy = _policy(conn, rid)
    if policy and (_convergence(conn, rid) or (not policy.advisory and _streak(conn, rid, policy.threshold))):
        raise ScopeDenied("Exploration is closed to new modules; use the Lead's convergence or closing decision")


def brief(conn, rid, cursor):
    policy = _policy(conn, rid)
    if not policy:
        return {}
    history = _history(conn, rid, cursor)
    streak = history[-1]["consecutive_no_progress"] if history else 0
    entered, waiting = _convergence(conn, rid, cursor), _waiting(conn, rid)
    if entered:
        phase, options = "converging", ["assess_candidates", "close_run"]
        from . import harness_policy
        if harness_policy.active(conn, rid):
            options.append("reopen_intent")
    elif streak >= policy.threshold and policy.advisory:
        phase, options = "reconsider", ["explore", "wait"]
        if not waiting:
            options.extend(["enter_convergence", "close_run"])
    elif streak >= policy.threshold:
        phase, options = "convergence_due", ["wait"] if waiting else ["enter_convergence", "close_run"]
    else:
        phase, options = "exploring", ["explore", "enter_convergence", "close_run"]
    resolution_events = conn.execute(
        """SELECT subject_id,event_id,payload_json FROM events WHERE run_id=? AND kind='v62.gap.resolved'
           AND (? IS NULL OR event_id<=?) ORDER BY event_id""", (rid, cursor, cursor))
    resolved = {r["subject_id"]: {**json.loads(r["payload_json"]), "event_id": r["event_id"]} for r in resolution_events}
    active_goal = v621_goal_scope.active(conn, rid)
    closed = [r for r in resolved.values() if active_goal is not None and r.get("goal_version") == active_goal]
    gaps = [{k: fact[k] for k in ("gap_ref", "question", "report_ref", "goal_version", "criterion",
                                   "registered_event_id", "closure") if k in fact}
            for entry in history for fact in entry["new_facts"].values()
            if fact["kind"] == "new_gap" and fact["gap_ref"] not in resolved]
    rounds = [{k: entry[k] for k in ("round", "outcome", "outcomes", "execution_failures",
                                     "consecutive_no_progress", "through_cursor", "repeated_measurement_refs") if k in entry}
              for entry in history]
    # Unreleased work contributes only its assignment to the Lead's brief.
    from . import v62_reports
    released = set(v62_reports.released_report_refs(conn, rid, through_cursor=cursor))
    pending = []
    for n, members in _members(conn, rid, policy).items():
        for m in members:
            item = dict(_present(m), round=n)
            if m["report_ref"] in released:
                item.update(status=m["status"], report_ref=m["report_ref"])
            elif m["status"] in ("STALE", "CANCELLED"):
                item["status"] = m["status"]
            else:
                item["status"] = "AWAITING_REPORT"
            pending.append(item)
    advice = {}
    if phase == "reconsider":
        advice["last_round_repeated_measurements"] = len(rounds[-1].get("repeated_measurement_refs", []))
        advice["guidance"] = ("Use known evidence, repeated measurements, outstanding work and remaining resources "
                              "to decide whether to wait, converge, or explore. For another measurement, explain "
                              "which competing explanations it separates and what result would change your action.")
    return {"research_progress": dict(phase=phase, no_progress_rounds=policy.threshold, consecutive_no_progress=streak,
                                     decision_options=options, rounds=rounds, expected=pending, waiting_for=waiting,
                                     open_gaps=gaps, convergence=entered, **advice,
                                     **({"resolved_gaps": closed} if closed else {}))}


_OWN_TERMINAL_NON_SUCCESS = frozenset({"FAILED", "BLOCKED", "CANCELLED", "SKIPPED_UPSTREAM_EMPTY"})


def _delivered_own_workspace_statuses(
    conn,
    rid,
    cursor,
    *,
    closing_actor,
    closing_task_id=None,
    closing_lease_id=None,
    closing_turn_id=None,
    closing_pool_id=None,
):
    """Return confirmed delivered `(event_id, node_id, status)` tuples for `closing_actor` on this assignment."""
    from . import v623_exposure, v6_native
    # Callers lacking deciding assignment identity (including lease) remain strictly conservative.
    if not closing_actor or not closing_task_id or not closing_lease_id or not closing_turn_id:
        return set()
    valid_turns, min_call_rowid, min_event_id = v6_native._confirmed_context_lineage(
        conn, rid, closing_actor, closing_turn_id
    )
    if min_event_id is None or not valid_turns:
        return set()
    delivered: set[tuple[int, str, str]] = set()
    rows = conn.execute(
        """SELECT event_id, payload_json FROM events
           WHERE run_id=? AND kind=? AND actor=? AND event_id>?
           ORDER BY event_id""",
        (rid, v623_exposure.EVENT_WS_STATUS_DELIVERED, closing_actor, max(int(cursor or 0), int(min_event_id or 0))),
    ).fetchall()
    for row in rows:
        pl = store.loads(row, "payload_json")
        if not isinstance(pl, dict):
            continue
        if pl.get("thread_id") != closing_actor:
            continue
        if pl.get("task_id") != closing_task_id:
            continue
        if pl.get("lease_id") != closing_lease_id:
            continue
        if closing_pool_id is not None and pl.get("pool_id") != closing_pool_id:
            continue
        if pl.get("turn_id") not in valid_turns:
            continue
        call_rowid = pl.get("call_rowid")
        if min_call_rowid and type(call_rowid) is int and call_rowid <= min_call_rowid:
            continue
        for ent in pl.get("delivered") or ():
            if (isinstance(ent, dict) and type(ent.get("event_id")) is int
                    and isinstance(ent.get("node_id"), str) and ent.get("status") in _OWN_TERMINAL_NON_SUCCESS):
                delivered.add((ent["event_id"], ent["node_id"], ent["status"]))
    return delivered


def _confirmed_full_body_read(
    conn,
    rid,
    closing_actor,
    rref,
    *,
    closing_turn_id=None,
    closing_pool_id=None,
    closing_task_id=None,
    closing_lease_id=None,
    require_assignment_lease=False,
):
    """Canonical confirmed DOCUMENT/RAW_SPAN full-body receipt check for `rref`."""
    from . import derived_handoff, evidence_delivery, v62_sources, v6_native
    if require_assignment_lease and (
        not closing_actor or not closing_task_id or not closing_lease_id or not closing_turn_id
    ):
        return False
    art_row = conn.execute(
        "SELECT sha256 FROM artifacts WHERE run_id=? AND artifact_ref=?",
        (rid, rref),
    ).fetchone()
    if art_row is None:
        return False
    valid_turns = None
    min_call_rowid = 0
    min_event_id = 0
    if closing_turn_id is not None:
        valid_turns, min_call_rowid, min_event_id = v6_native._confirmed_context_lineage(
            conn, rid, closing_actor, closing_turn_id
        )
        if min_event_id is None or not valid_turns:
            return False
    pool = closing_pool_id or evidence_delivery.receipt_pool(conn, rid, closing_actor)
    receipts = evidence_delivery.receipt_metadata(
        conn,
        rid,
        v62_sources.head_seq(conn),
        closing_actor,
        rref,
        kinds=("DOCUMENT", "RAW_SPAN"),
        pool_id=pool,
    )
    matched = []
    for f in receipts:
        if (
            f.get("reader_id") != closing_actor
            or f.get("recipient_id") != closing_actor
            or f.get("sha256") != art_row["sha256"]
            or f.get("observed_stage") != "TOOL_OUTPUT_CONFIRMED"
        ):
            continue
        if valid_turns is not None and f.get("turn_id") not in valid_turns:
            continue
        if min_event_id and int(f.get("event_seq") or 0) <= min_event_id:
            continue
        if require_assignment_lease:
            if f.get("task_id") != closing_task_id:
                continue
            call_row = conn.execute(
                """SELECT c.rowid AS call_rowid, n.request_json
                   FROM p0_root_calls c
                   JOIN p0_v6_native_calls n USING(thread_id, turn_id, call_id)
                   WHERE c.thread_id=? AND c.turn_id=? AND c.call_id=?
                   LIMIT 1""",
                (closing_actor, f.get("turn_id"), f.get("call_id")),
            ).fetchone()
            if call_row is None:
                continue
            if min_call_rowid and int(call_row["call_rowid"]) <= min_call_rowid:
                continue
            try:
                req = json.loads(call_row["request_json"])
            except Exception:
                continue
            if (
                not isinstance(req, dict)
                or req.get("task_id") != closing_task_id
                or req.get("lease_id") != closing_lease_id
            ):
                continue
            if req.get("child_id") or (
                isinstance(req.get("arguments"), dict) and "_child_thread_id" in req["arguments"]
            ):
                continue
        elif min_call_rowid:
            call_row = conn.execute(
                "SELECT rowid FROM p0_root_calls WHERE thread_id=? AND turn_id=? AND call_id=? LIMIT 1",
                (closing_actor, f.get("turn_id"), f.get("call_id")),
            ).fetchone()
            if call_row is None or int(call_row["rowid"]) <= min_call_rowid:
                continue
        matched.append(f)
    if not matched:
        return False
    covered, _, _ = derived_handoff.missing_full_body_offset(conn, rref, matched)
    return bool(covered)


def _compact_own_failure_item(conn, rid, row, pl):
    jid = pl.get("job_id")
    cap = (pl.get("slot_reconciliation") or {}).get("capability") if isinstance(pl.get("slot_reconciliation"), dict) else None
    reason = pl.get("reason")
    if not (isinstance(reason, str) and reason.strip()):
        ev_r = conn.execute(
            "SELECT reason FROM events WHERE run_id=? AND event_id=? LIMIT 1",
            (rid, int(row["event_id"])),
        ).fetchone()
        if ev_r and isinstance(ev_r["reason"], str) and ev_r["reason"].strip():
            reason = ev_r["reason"]
    if not (isinstance(reason, str) and reason.strip()):
        pl_fail = pl.get("failure")
        if isinstance(pl_fail, dict) and isinstance(pl_fail.get("summary"), str) and pl_fail["summary"].strip():
            reason = pl_fail["summary"]
    if jid and (not cap or not (isinstance(reason, str) and reason.strip())):
        jrow = conn.execute("SELECT capability_id, outcome_json FROM jobs WHERE job_id=?", (jid,)).fetchone()
        if jrow:
            if not cap:
                cap = jrow["capability_id"]
            if not (isinstance(reason, str) and reason.strip()):
                oc = store.loads(jrow, "outcome_json", {})
                if isinstance(oc, dict):
                    fail_obj = oc.get("failure")
                    fail_sum = fail_obj.get("summary") if isinstance(fail_obj, dict) else None
                    reason = fail_sum or oc.get("reason") or oc.get("error") or oc.get("result")
    item = {
        "event_id": int(row["event_id"]),
        "node_id": str(row["subject_id"]),
        "status": str(pl.get("status")),
    }
    if jid:
        item["job_id"] = str(jid)
    if cap:
        item["capability"] = str(cap)
    if isinstance(reason, str) and reason.strip():
        item["reason"] = reason.strip()[:160]
    return item


def own_terminal_workspace_failures(
    conn,
    rid,
    cursor,
    *,
    closing_actor,
    closing_task_id=None,
    closing_lease_id=None,
    closing_turn_id=None,
    closing_pool_id=None,
    limit=50,
):
    """Return compact unseen own terminal non-success workspace step events after `cursor`."""
    from . import v6_goal, workspace_objects
    if not closing_actor or not workspace_objects._table_exists(conn, "workspace_steps"):
        return []
    delivered = _delivered_own_workspace_statuses(
        conn, rid, cursor,
        closing_actor=closing_actor,
        closing_task_id=closing_task_id,
        closing_lease_id=closing_lease_id,
        closing_turn_id=closing_turn_id,
        closing_pool_id=closing_pool_id,
    )
    out = []
    for row in v6_goal._events(conn, rid, cursor):
        if row["kind"] != "v6.node.settled":
            continue
        pl = store.loads(row, "payload_json")
        st = pl.get("status")
        if st not in _OWN_TERMINAL_NON_SUCCESS:
            continue
        ws_row = conn.execute(
            """SELECT a.put_by FROM workspace_steps s
               JOIN artifacts a ON a.run_id=s.run_id AND a.artifact_ref=s.activity_ref
               WHERE s.run_id=? AND s.node_id=? LIMIT 1""",
            (rid, row["subject_id"]),
        ).fetchone()
        if ws_row is None or ws_row["put_by"] != closing_actor:
            continue
        key = (int(row["event_id"]), str(row["subject_id"]), str(st))
        if key in delivered:
            continue
        out.append(_compact_own_failure_item(conn, rid, row, pl))
        if len(out) >= limit:
            break
    return out


def _scan_late_evidence(
    conn,
    rid,
    cursor,
    *,
    closing_actor=None,
    visible_refs=None,
    closing_task_id=None,
    closing_lease_id=None,
    closing_turn_id=None,
    closing_pool_id=None,
    collect_own_failures=False,
):
    from . import harness_policy, module_hierarchy, research_dialogue, v6_goal, v62_lead, v621_policy, workspace_objects
    private = v62_lead.branch_ids(conn, rid)
    has_ws = bool(closing_actor) and workspace_objects._table_exists(conn, "workspace_steps")
    vis_set = set(visible_refs) if visible_refs is not None else None
    delivered_failures = (
        _delivered_own_workspace_statuses(
            conn, rid, cursor,
            closing_actor=closing_actor,
            closing_task_id=closing_task_id,
            closing_lease_id=closing_lease_id,
            closing_turn_id=closing_turn_id,
            closing_pool_id=closing_pool_id,
        )
        if has_ws
        else set()
    )
    own_failures = []
    for row in v6_goal._events(conn, rid, cursor):
        kind = row["kind"]
        if kind in ("v62.module.wake", "v6.node.settled", "v6.observation.added", "v62.claim.reassessed",
                    "v62.source.reviewed", "v6.claim.adopted", "v6.intent.changed"):
            if kind == "v6.node.settled" and has_ws:
                ws_row = conn.execute(
                    """SELECT s.activity_ref, a.put_by
                       FROM workspace_steps s
                       JOIN artifacts a ON a.run_id=s.run_id AND a.artifact_ref=s.activity_ref
                       WHERE s.run_id=? AND s.node_id=? LIMIT 1""",
                    (rid, row["subject_id"]),
                ).fetchone()
                if ws_row is not None:
                    pl = store.loads(row, "payload_json")
                    st = pl.get("status")
                    rref = pl.get("result_ref")
                    is_own = ws_row["put_by"] == closing_actor
                    if is_own:
                        if st in ("SUCCEEDED", "REUSED") and rref is not None:
                            if vis_set is not None and rref in vis_set:
                                continue
                            if _confirmed_full_body_read(
                                conn, rid, closing_actor, rref,
                                closing_turn_id=closing_turn_id,
                                closing_pool_id=closing_pool_id,
                                closing_task_id=closing_task_id,
                                closing_lease_id=closing_lease_id,
                                require_assignment_lease=True,
                            ):
                                continue
                        if st in _OWN_TERMINAL_NON_SUCCESS:
                            key = (int(row["event_id"]), str(row["subject_id"]), str(st))
                            if key in delivered_failures:
                                continue
                            if collect_own_failures:
                                own_failures.append(_compact_own_failure_item(conn, rid, row, pl))
                                continue
                    elif st in ("SUCCEEDED", "REUSED") and rref is not None:
                        if _confirmed_full_body_read(
                            conn, rid, closing_actor, rref,
                            closing_turn_id=closing_turn_id, closing_pool_id=closing_pool_id,
                        ):
                            continue
            if kind == "v62.module.wake":
                w_payload = store.loads(row, "payload_json")
                w_mids = list(w_payload.get("module_instance_ids") or ())
                w_refs = list(w_payload.get("report_refs") or ())
                if w_mids:
                    all_exempt = True
                    for idx, w_mid in enumerate(w_mids):
                        mrow = conn.execute(
                            "SELECT * FROM v62_modules WHERE run_id=? AND module_instance_id=?",
                            (rid, w_mid),
                        ).fetchone()
                        rref = w_refs[idx] if idx < len(w_refs) else None
                        if mrow is None or not module_hierarchy.exempt_from_run_closeout(
                            conn, rid, mrow, report_ref=rref
                        ):
                            all_exempt = False
                            break
                    if all_exempt:
                        continue
            if not v62_lead.internal_event(row, private):
                if collect_own_failures:
                    return row["event_id"], None
                return row["event_id"], []
        if kind == "v621.material.assigned" and v621_policy.current(conn, rid):
            if collect_own_failures:
                return row["event_id"], None
            return row["event_id"], []
        if kind in (research_dialogue.FEEDBACK, research_dialogue.ANSWER) and harness_policy.current(conn, rid):
            pi = store.loads(row, "payload_json")
            # Main's receipt is independent of the deciding Lead's acknowledged
            # brief. Only an input routed to this recipient can refresh it.
            if pi["scope"] == "run" and (kind == research_dialogue.ANSWER or not conn.execute(
                    "SELECT 1 FROM events WHERE run_id=? AND subject_id=? AND kind=? LIMIT 1",
                    (rid, row["subject_id"], research_dialogue.DISPOSE)).fetchone()):
                if collect_own_failures:
                    return row["event_id"], None
                return row["event_id"], []
    return None, own_failures


def late_evidence(
    conn,
    rid,
    cursor,
    *,
    closing_actor=None,
    visible_refs=None,
    closing_task_id=None,
    closing_lease_id=None,
    closing_turn_id=None,
    closing_pool_id=None,
):
    """The normal Lead event view excludes historical Goals, private workers and accounting."""
    ev_id, _ = _scan_late_evidence(
        conn, rid, cursor,
        closing_actor=closing_actor,
        visible_refs=visible_refs,
        closing_task_id=closing_task_id,
        closing_lease_id=closing_lease_id,
        closing_turn_id=closing_turn_id,
        closing_pool_id=closing_pool_id,
        collect_own_failures=False,
    )
    return ev_id


def unseen_own_workspace_failure_only(
    conn,
    rid,
    cursor,
    *,
    closing_actor,
    visible_refs=None,
    closing_task_id=None,
    closing_lease_id=None,
    closing_turn_id=None,
    closing_pool_id=None,
):
    """Return compact unseen own workspace failures ONLY when no other late evidence exists."""
    other_ev, own_failures = _scan_late_evidence(
        conn, rid, cursor,
        closing_actor=closing_actor,
        visible_refs=visible_refs,
        closing_task_id=closing_task_id,
        closing_lease_id=closing_lease_id,
        closing_turn_id=closing_turn_id,
        closing_pool_id=closing_pool_id,
        collect_own_failures=True,
    )
    if other_ev is not None or not own_failures:
        return None
    return own_failures[:50]


def adopt(conn, request, decision_ref, task):
    """Validate and persist the choice in the ordinary decision owner's write transaction."""
    decision, rid = request["decision"], request["run_id"]
    entered, resolved = decision.get("convergence"), decision.get("resolved_gaps", [])
    policy = _policy(conn, rid)
    if not policy or task["scope"] != "run":
        if entered is not None or resolved:
            raise ScopeDenied("Research convergence and gap decisions require this version's Run Lead")
        return None
    if not conn.in_transaction:
        raise RuntimeError("Record research choices in the adopting decision's transaction")
    converged = _convergence(conn, rid)
    if policy.advisory and converged and any(op["op"] == "open_branch" for op in decision["ops"]):
        from . import harness_policy, v6_routes
        if not harness_policy.active(conn, rid) or not v6_routes.locally_bound_openings(conn, rid, decision["ops"]):
            raise ScopeDenied("This Run has entered convergence; assess its candidates or reopen an affected route")
    due = not converged and _streak(conn, rid, policy.threshold)
    closes = any(op["op"] == "close_run" for op in decision["ops"])
    if not (due or entered is not None or resolved):
        return None
    frozen = json.loads(task["snapshot_json"])
    # A task already underway can finish a plain wait if the threshold has just been
    # crossed. The successor will actually receive the evidence and the available choices.
    due = due and frozen.get("research_progress", {}).get("phase") in ("convergence_due", "reconsider")
    waiting = _waiting(conn, rid)
    if entered is not None:
        if converged:
            raise ScopeDenied("This Run already has its immutable convergence decision")
        if decision["ops"] and not closes:
            raise SchemaInvalid("Entering convergence requires resolve or a closing decision")
        if not decision["evidence_refs"]:
            raise SchemaInvalid("Convergence requires cited evidence from the frozen brief")
        if waiting:
            raise ScopeDenied("Wait for the outstanding commissioned work before entering convergence",
                              details={"waiting_for": waiting})
    if due and not policy.advisory and entered is None and not closes:
        if not waiting or decision["ops"]:
            raise ScopeDenied("The no-progress limit calls for convergence or closure",
                              details={"waiting_for": waiting})
    if due and closes and waiting:
        raise ScopeDenied("The closing decision must await outstanding work", details={"waiting_for": waiting})
    from . import v621_policy
    if (entered is not None or closes or resolved) and not (closes and v621_policy.current(conn, rid)):
        late = late_evidence(conn, rid, task["event_cursor"])
        if late:
            raise StaleRevision("New information arrived after the frozen brief; consider it before settling",
                                details={"reason": "convergence_context_changed", "event_id": late})
    if resolved and "gap_resolutions" in request:
        for result in request["gap_resolutions"]:
            key = result["gap_ref"]
            changed = conn.execute("UPDATE gaps SET status='RESOLVED',updated_at=? WHERE run_id=? AND gap_id=? "
                                   "AND status='OPEN'", (clock.now_iso(), rid, key)).rowcount
            if changed != 1:
                raise StaleRevision("The gap has already been resolved")
            store.append_event(conn, run_id=rid, kind="v62.gap.resolved", actor=OWNER,
                               subject_kind="gap", subject_id=key,
                               payload={**result, "scope": "run", "decision_ref": decision_ref,
                                        "evidence_refs": [m["artifact_ref"] for m in result["matches"]],
                                        "rationale": decision["rationale"]})
    elif resolved:
        visible = {g["gap_ref"]: g for g in frozen.get("research_progress", {}).get("open_gaps", [])}
        if not set(resolved) <= set(visible):
            raise ScopeDenied("A resolved gap must be open in this frozen Lead brief")
        grounds = {}
        for ref in decision["evidence_refs"]:
            value = _reference(conn, rid, ref, "run", task["event_cursor"])
            if value and value[0] not in ("reviewed_uncertainty", "model_prediction"):
                grounds[ref] = value
        if not grounds:
            raise SchemaInvalid("Resolving a gap requires a cited, admitted observation, analysis or reviewed source")
        for gap in resolved:
            existing = conn.execute("SELECT 1 FROM gaps WHERE run_id=? AND gap_id=? AND status='OPEN'",
                                    (rid, gap)).fetchone()
            if not existing:
                raise StaleRevision("The gap has already been resolved")
            original = conn.execute("SELECT receipt_json FROM v62_module_reports WHERE run_id=? AND report_ref=?",
                                    (rid, visible[gap]["report_ref"])).fetchone()
            prior_keys = {_reference(conn, rid, ref, "run", task["event_cursor"])
                          for ref in json.loads(original[0])["source_refs"]} if original else set()
            if not original or set(grounds.values()) <= prior_keys:
                raise SchemaInvalid("Gap resolution must add grounds beyond the sources that established the gap")
            conn.execute("UPDATE gaps SET status='RESOLVED',updated_at=? WHERE gap_id=?", (clock.now_iso(), gap))
            store.append_event(conn, run_id=rid, kind="v62.gap.resolved", actor=OWNER,
                               subject_kind="gap", subject_id=gap, payload=dict(
                                   scope="run", gap_ref=gap, decision_ref=decision_ref,
                                   evidence_refs=sorted(grounds), rationale=decision["rationale"]))
    if entered is None:
        return None
    record = dict(scope="run", candidates=entered["candidates"], spec_version=entered["spec_version"],
                  rationale=decision["rationale"], evidence_refs=decision["evidence_refs"],
                  goal_version=request["goal_version"], context_ref=request["context_ref"],
                  through_cursor=task["event_cursor"], decision_ref=decision_ref)
    store.append_event(conn, run_id=rid, kind="v62.convergence.entered", actor=OWNER,
                       subject_kind="run", subject_id=rid, payload=record)
    return record


def refresh(conn, identity, error):
    """Release a stale terminal choice so the normal Lead scheduler can freeze the new information."""
    from . import v6_decisions, v6_goal

    rid = identity["run_id"]
    with store.transaction(conn, transaction_owner=OWNER, operation=error.details["reason"], run_id=rid):
        try:
            native = {k: identity[k] for k in ("run_id", "thread_id", "turn_id", "task_id", "lease_id")}
            _, task, _, _ = v6_decisions.authority(conn, **native)
        except GxError:
            return
        if task["scope"] != "run":
            return
        is_counterevidence = error.details.get("reason") == "new_counterevidence_arrived"
        if not is_counterevidence and not late_evidence(conn, rid, task["event_cursor"]):
            return
        v6_goal.cancel_decision(conn, rid, task["task_id"], reason=error.message)
        if is_counterevidence:
            from . import v62_reports
            v62_reports.release_parent_rounds(conn, rid, task["task_id"])
        store.append_event(conn, run_id=rid, kind="v6.decision.superseded", actor=OWNER,
                           subject_kind="task", subject_id=task["task_id"],
                           payload={"scope": "run", **error.details})


_ADVERSE_DIRECTIONS = frozenset({"opposed", "refuted", "contradicted", "contradicts", "refutes", "adverse"})


def decision_delta(visible_snapshot, since_cursor=None, *, hypothesis_section=None):
    """Single shared read-only projection of what changed since the last ADOPTED Run decision.

    Pure function of ``visible_snapshot`` (ZERO DB queries -> strictly as-of cold-read safe).
    Enforces strict visibility (``evidence_refs``), strict inclusive upper bound ``<= through_cursor``
    even when ``since_cursor == 0``, direction-accurate claim reassessment handling, and unified
    counterevidence deduplication. Never emits forced round gates or blocks ``gx_close_run``.
    """
    from . import object_envelope, research_questions

    snap = visible_snapshot if isinstance(visible_snapshot, dict) else {}
    trigger = snap.get("trigger") if isinstance(snap.get("trigger"), dict) else {}
    through_cursor = int(trigger.get("through_cursor") or 0)
    base_cursor = int(trigger.get("since_cursor") or 0) if since_cursor is None else int(since_cursor)
    if base_cursor < 0 or base_cursor > through_cursor:
        base_cursor = 0
    gv = snap.get("goal_version")
    has_vis_field = "evidence_refs" in snap
    visible = {r for r in (snap.get("evidence_refs") or ()) if isinstance(r, str) and r}

    def _vis_refs(raw):
        return list(dict.fromkeys(r for r in (raw or ()) if isinstance(r, str) and r and r in visible))

    q_index = None
    if snap.get("run_id") is not None and gv is not None and "goal" in snap:
        try:
            q_index = research_questions.Questions(snap)
        except Exception:
            q_index = None

    changes = [
        c for c in (trigger.get("changes") or ())
        if isinstance(c, dict)
        and base_cursor < int(c.get("event_id") or 0) <= through_cursor
        and c.get("event") != "v6.decision.superseded"
        and (gv is None or c.get("goal_version") is None or c.get("goal_version") == gv)
    ]

    changed_items, affected_hids, affected_descriptions, affected_qids = [], [], [], []
    known_branch_ids = {
        str(br.get("branch_id") or br.get("branch"))
        for br in (snap.get("branches") or ())
        if isinstance(br, dict) and (br.get("branch_id") or br.get("branch"))
    }

    def _note(target, val):
        if isinstance(val, str) and val and val not in target:
            target.append(val)

    def _note_structured_hyp_refs(record):
        if not isinstance(record, dict):
            return
        for raw_hr in (
            ([record["hypothesis_ref"]] if record.get("hypothesis_ref") is not None else [])
            + list(record.get("hypothesis_refs") or ())
        ):
            try:
                hid, rev = object_envelope.parse_hypothesis_ref(raw_hr)
                _note(affected_hids, f"{hid}@{rev}")
            except Exception:
                pass
        _note(affected_hids, record.get("branch_id"))
        for candidate_key in ("subject_ref", "affected_object"):
            val = record.get(candidate_key)
            if isinstance(val, str) and val in known_branch_ids:
                _note(affected_hids, val)

    for ch in changes:
        for hit in ch.get("branch_watches") or ():
            if isinstance(hit, dict):
                _note(affected_hids, hit.get("branch_id"))

    # Tier 0: Counterevidence findings/flags, critical reassessments, withdrawals, refuted observation equivalences.
    # Deduplicate substantive_counterevidence by upstream finding identity (fingerprint), keeping multiple
    # distinct findings that share the same report_ref; deduplicate v62.counterevidence.flagged events strictly
    # by explicit flag identity (flag_ref / fingerprint).
    seen_ce_ids, seen_flag_ids, new_counterevidence, critical_reassessment = set(), set(), False, False
    for ce in snap.get("substantive_counterevidence") or ():
        if not isinstance(ce, dict):
            continue
        ev_id = next((ce[k] for k in ("latest_event_id", "version", "event_id") if type(ce.get(k)) is int), None)
        if ev_id is None or not (base_cursor < ev_id <= through_cursor):
            continue
        raw_refs = [*(ce.get("source_refs") or ()), ce.get("report_ref"), ce.get("flag_ref")]
        vis_ce_refs = _vis_refs(raw_refs)
        if has_vis_field and any(isinstance(r, str) and r for r in raw_refs) and not vis_ce_refs:
            continue
        finding_key = (
            ce["fingerprint"] if isinstance(ce.get("fingerprint"), str) and ce["fingerprint"]
            else (
                ce["flag_ref"] if isinstance(ce.get("flag_ref"), str) and ce["flag_ref"]
                else (ce.get("report_ref"), ce.get("affected_object"), ce.get("summary"))
            )
        )
        if finding_key in seen_ce_ids:
            continue
        seen_ce_ids.add(finding_key)
        for fk in ("flag_ref", "fingerprint"):
            if isinstance(ce.get(fk), str) and ce[fk]:
                seen_flag_ids.add(ce[fk])
        new_counterevidence = True
        _note_structured_hyp_refs(ce)
        _note(affected_descriptions, ce.get("affected_object"))
        changed_items.append({
            "priority": 0, "kind": "counterevidence", "event_id": ev_id,
            **{k: ce[k] for k in ("flag_ref", "report_ref", "fingerprint", "affected_object", "hypothesis_refs") if ce.get(k)},
            "evidence_refs": vis_ce_refs,
            "reason": str(ce.get("summary") or "Substantive counterevidence arrived")[:180],
        })

    from ..jobs import verification as _verif
    redacted_module_branches = {
        str(br.get("branch_id"))
        for br in (snap.get("branches") or ())
        if isinstance(br, dict)
        and isinstance(br.get("spec"), dict)
        and set(br["spec"].keys()) == {"module_instance_id"}
        and br.get("branch_id")
    }
    changed_node_ids = set()
    all_nodes = [n for n in (snap.get("nodes") or ()) if isinstance(n, dict)]
    nodes_by_id = {n["node_id"]: n for n in all_nodes if n.get("node_id")}
    new_failed_nodes, new_succeeded_nodes, new_observations = [], [], []
    new_adverse_verifications = []
    explicit_adverse_candidates = []
    fallback_adverse_candidates = []
    seen_adverse_jobs: set[str] = set()
    changed_report_refs, changed_mids = set(), set()

    def _record_adverse_verification(*, ev_id, jid, nid, bid, verdict, rref, ev_refs):
        if bid and bid in redacted_module_branches:
            return
        raw_refs = [r for r in (ev_refs or ()) if isinstance(r, str) and r]
        vis_ev_refs = _vis_refs(raw_refs)
        if has_vis_field and raw_refs and not vis_ev_refs:
            return
        dedup_key = f"job:{jid}" if jid else (f"node:{nid}" if nid else None)
        if dedup_key and dedup_key in seen_adverse_jobs:
            return
        if dedup_key:
            seen_adverse_jobs.add(dedup_key)
        _note(affected_hids, bid)
        from . import v62_sources as _v62s_adv
        item = {
            "priority": 0,
            "kind": "adverse_verification",
            "event_id": ev_id,
            **({"job_id": jid} if jid else {}),
            **({"node_id": nid} if nid else {}),
            **({"branch_id": bid} if bid else {}),
            **({"receipt_ref": rref, **_v62s_adv.read_descriptor(None, kind="sci_verification_receipt", proof_only=True)} if rref else {}),
            "overall_verdict": verdict,
            "evidence_refs": vis_ev_refs,
            "reason": f"Independent verification reported {verdict}; unaffected verified work remains reusable.",
        }
        changed_items.append(item)
        new_adverse_verifications.append(item)

    for ch in changes:
        ev = ch.get("event")
        ev_id = ch.get("event_id")
        if ev == "v62.counterevidence.flagged":
            flag_aliases = {ch.get(k) for k in ("fingerprint", "flag_ref", "subject_ref") if isinstance(ch.get(k), str) and ch[k]}
            if flag_aliases and (flag_aliases & seen_flag_ids):
                continue
            seen_flag_ids.update(flag_aliases)
            new_counterevidence = True
            _note_structured_hyp_refs(ch)
            _note(affected_descriptions, ch.get("affected_object"))
            changed_items.append({
                "priority": 0, "kind": "counterevidence", "event_id": ev_id,
                **{k: ch[k] for k in ("flag_ref", "fingerprint", "subject_ref", "affected_object", "hypothesis_refs") if ch.get(k)},
                "evidence_refs": _vis_refs([ch.get("flag_ref"), ch.get("subject_ref")]),
                "reason": str(ch.get("summary") or ch.get("reason") or ev)[:180],
            })
        elif ev in {"evidence.withdrawal.observed", "v62.module.invalidated"}:
            new_counterevidence = True
            _note_structured_hyp_refs(ch)
            _note(affected_descriptions, ch.get("affected_object"))
            changed_items.append({
                "priority": 0, "kind": "withdrawal" if ev == "evidence.withdrawal.observed" else "counterevidence",
                "event_id": ev_id,
                **{k: ch[k] for k in ("subject_ref", "affected_object", "module_instance_id") if ch.get(k)},
                "evidence_refs": _vis_refs([ch.get("subject_ref")]),
                "reason": str(ch.get("reason") or ev),
            })
        elif ev == "v62.claim.reassessed":
            crit = ch.get("critical_counterevidence")
            direction = str(ch.get("direction") or "").lower()
            is_adverse = (crit is True) or (crit is not False and direction in _ADVERSE_DIRECTIONS)
            target_hid = ch.get("claim_revision_id") or ch.get("claim_ref")
            if is_adverse:
                critical_reassessment = True
                new_counterevidence = True
                _note_structured_hyp_refs(ch)
                _note(affected_hids, target_hid)
                _note(affected_descriptions, ch.get("affected_object"))
                changed_items.append({
                    "priority": 0, "kind": "counterevidence", "event_id": ev_id,
                    **{k: ch[k] for k in ("claim_ref", "claim_revision_id", "subject_ref", "affected_object", "direction") if ch.get(k)},
                    "evidence_refs": _vis_refs([*(ch.get("evidence_refs") or ()), ch.get("claim_revision_id"), ch.get("subject_ref")]),
                    "reason": str(ch.get("reason") or "Claim reassessed with critical counterevidence")[:180],
                })
            else:
                changed_items.append({
                    "priority": 2 if crit is False else 1, "kind": "claim_reassessed", "event_id": ev_id,
                    **{k: ch[k] for k in ("claim_ref", "claim_revision_id", "subject_ref", "affected_object", "before", "after") if ch.get(k)},
                    "direction": ch.get("direction") if isinstance(ch.get("direction"), str) and ch["direction"] else "unknown",
                    "evidence_refs": _vis_refs([*(ch.get("evidence_refs") or ()), ch.get("claim_revision_id")]),
                    "reason": str(ch.get("reason") or "Claim maturity reassessed"),
                })
        elif ev == "v6.verification.adverse":
            verdict = str(ch.get("overall_verdict") or "")
            if _verif.verdict_bucket(verdict, retracted=bool(ch.get("retracted"))) == "contradicted":
                nid = ch.get("node_id")
                node_row = nodes_by_id.get(nid, {}) if nid else {}
                explicit_adverse_candidates.append({
                    "ev_id": ev_id,
                    "jid": ch.get("job_id") or node_row.get("job_id"),
                    "nid": nid,
                    "bid": ch.get("branch_id") or node_row.get("branch_id"),
                    "verdict": verdict,
                    "rref": ch.get("receipt_ref"),
                    "ev_refs": list(ch.get("evidence_refs") or ()),
                })
        elif ev == "v6.node.settled":
            nid = ch.get("node_id") or ch.get("subject_ref") or ch.get("subject_id")
            if nid:
                changed_node_ids.add(nid)
            node_row = nodes_by_id.get(nid, {})
            status = ch.get("status") or node_row.get("status")
            bid = ch.get("branch_id") or node_row.get("branch_id")
            ref = ch.get("result_ref") or node_row.get("result_ref")
            if status == "FAILED":
                _note(affected_hids, bid)
                item = {
                    "priority": 1, "kind": "node_failed", "event_id": ev_id,
                    **({"node_id": nid} if nid else {}), **({"branch_id": bid} if bid else {}),
                    "evidence_refs": _vis_refs([ref]),
                    "reason": "Computation failed; unrelated succeeded work remains reusable",
                }
                changed_items.append(item)
                new_failed_nodes.append(item)
            elif status in ("SUCCEEDED", "REUSED"):
                item = {
                    "priority": 2, "kind": "node_succeeded", "event_id": ev_id,
                    **({"node_id": nid} if nid else {}), **({"branch_id": bid} if bid else {}),
                    "evidence_refs": _vis_refs([ref]),
                    "reason": "Computation succeeded",
                }
                changed_items.append(item)
                new_succeeded_nodes.append(item)
                # Cold-read fallback for settled SUCCEEDED (never REUSED) nodes carrying active CONTRADICTED verdict.
                if status == "SUCCEEDED" and bid not in redacted_module_branches:
                    ver = node_row.get("verification") if isinstance(node_row.get("verification"), dict) else (
                        node_row.get("sci_verification_receipt") if isinstance(node_row.get("sci_verification_receipt"), dict) else None
                    )
                    verdict = str(ver.get("overall_scientific_verdict") or ver.get("overall_verdict") or "") if ver else ""
                    if verdict and _verif.verdict_bucket(verdict, retracted=bool(ver.get("retracted"))) == "contradicted":
                        fallback_adverse_candidates.append({
                            "ev_id": ev_id,
                            "jid": ch.get("source_job_id") or ch.get("job_id") or node_row.get("job_id"),
                            "nid": nid,
                            "bid": bid,
                            "verdict": verdict,
                            "rref": ver.get("receipt_ref") or ver.get("artifact_ref"),
                            "ev_refs": [ref] if ref else [],
                        })
        elif ev == "v6.observation.added":
            item = {
                "priority": 2, "kind": "observation_added", "event_id": ev_id,
                "evidence_refs": _vis_refs([ch.get("subject_ref"), ch.get("artifact_ref")]),
                "reason": "New observation recorded",
            }
            changed_items.append(item)
            new_observations.append(item)
        elif ev in {"v62.module.wake", "v62.report.released", "v62.module.report_submitted"}:
            changed_report_refs.update(r for r in (ch.get("report_refs") or ()) if isinstance(r, str))
            if isinstance(ch.get("subject_ref"), str):
                changed_report_refs.add(ch["subject_ref"])
            changed_mids.update(m for m in (ch.get("module_instance_ids") or ()) if isinstance(m, str))
            if isinstance(ch.get("module_instance_id"), str):
                changed_mids.add(ch["module_instance_id"])

    # Order-independent adverse verification resolution: valid, visible, non-retracted explicit
    # `v6.verification.adverse` events always take precedence over `v6.node.settled` cold-read fallbacks
    # for the same physical job/node (even when `v6.node.settled` precedes `v6.verification.adverse`).
    for cand in sorted(
        explicit_adverse_candidates,
        key=lambda c: (-int(c["ev_id"] or 0), str(c["jid"] or ""), str(c["nid"] or "")),
    ):
        _record_adverse_verification(**cand)
    for cand in sorted(
        fallback_adverse_candidates,
        key=lambda c: (-int(c["ev_id"] or 0), str(c["jid"] or ""), str(c["nid"] or "")),
    ):
        _record_adverse_verification(**cand)

    if through_cursor > base_cursor:
        # Evaluate each observation equivalence pair independently of loop order, then aggregate global flag.
        eq_refutations = []
        for eq in snap.get("observation_equivalences") or ():
            if not isinstance(eq, dict) or eq.get("current_status") == "confirmed":
                continue
            eq_nodes = {eq.get("node_id"), eq.get("equivalent_to")} - {None}
            if base_cursor and eq_nodes and not (eq_nodes & changed_node_ids):
                continue
            eq_refutations.append(eq)
        for eq in eq_refutations:
            new_counterevidence = True
            _note_structured_hyp_refs(eq)
            eq_node = eq.get("node_id")
            if eq_node and eq_node in nodes_by_id:
                _note(affected_hids, nodes_by_id[eq_node].get("branch_id"))
            _note(affected_descriptions, eq.get("affected_object"))
            changed_items.append({
                "priority": 0, "kind": "observation_refutation",
                **{k: eq[k] for k in ("node_id", "equivalent_to", "current_status") if eq.get(k)},
                "evidence_refs": _vis_refs(eq.get("evidence_refs") or ()),
                "reason": str(eq.get("reason") or "Observation equivalence no longer confirmed"),
            })

    # Tier 1: Newly resolved Joins (real terminal states: SATISFIED / UNREACHABLE / DEADLINE, plus legacy READY),
    # newly released module reports (with explicit gaps), and peer topic findings.
    new_resolved_joins, join_unresolved_reasons = [], []
    for join in snap.get("research_joins") or ():
        if not isinstance(join, dict):
            continue
        out_ev, reg_ev = join.get("outcome_event"), join.get("registration_event")
        is_resolved = type(out_ev) is int and base_cursor < out_ev <= through_cursor
        is_reg = type(reg_ev) is int and base_cursor < reg_ev <= through_cursor
        if not (is_resolved or is_reg):
            continue
        qid = (q_index.joins.get(join["key"]) if q_index is not None else None) or join.get("question_id")
        _note(affected_qids, qid)
        outcome = join.get("outcome") if isinstance(join.get("outcome"), dict) else {}
        join_state = outcome.get("state") or join.get("state") or ("SATISFIED" if is_resolved else "WAITING")
        port_refs, port_summaries, missing_reasons = [], [], []
        for port in outcome.get("ports") or ():
            if not isinstance(port, dict):
                continue
            port_refs.append(port.get("counted_artifact_ref"))
            for ev_r in port.get("evidence") or ():
                if isinstance(ev_r, dict):
                    port_refs.append(ev_r.get("artifact_ref"))
            if port.get("slot"):
                port_summaries.append({
                    k: port[k] for k in ("slot", "required", "state", "counted_artifact_ref") if k in port and port[k] is not None
                })
            if port.get("state") in {"MISSING", "FAILED", "UNREACHABLE", "DAMAGED"} or (port.get("required") and not port.get("counted_artifact_ref") and not port.get("evidence")):
                for src in port.get("sources") or ():
                    if isinstance(src, dict) and src.get("reason"):
                        missing_reasons.append(f"{port.get('slot', 'port')}: {src['reason']}")
                if not any(m.startswith(f"{port.get('slot', 'port')}:") for m in missing_reasons):
                    missing_reasons.append(f"{port.get('slot', 'port')}: {port.get('reason') or port.get('state') or 'missing'}")
        if is_resolved and join_state in {"UNREACHABLE", "DEADLINE"}:
            missing_reasons = missing_reasons or [f"join:{join['key']} ended with state {join_state}"]
            join_unresolved_reasons.extend(missing_reasons)
        q_label = join.get("question_display") or join.get("question")
        item = {
            "priority": 1,
            "kind": "join_ready" if is_resolved else "join_registered",
            "event_id": out_ev if is_resolved else reg_ev,
            "join_key": join["key"],
            "join_state": join_state,
            **({"question_id": qid} if qid else {}),
            **({"question": q_label} if isinstance(q_label, str) and q_label else {}),
            **({"ports": port_summaries} if port_summaries else {}),
            **({"missing_reasons": missing_reasons[:4]} if missing_reasons else {}),
            "evidence_refs": _vis_refs(port_refs),
            "reason": (
                f"Evidence join ended ({join_state})"
                if is_resolved else "Evidence join registered"
            ),
        }
        changed_items.append(item)
        if is_resolved:
            new_resolved_joins.append(item)

    report_index = {r["report_ref"]: r for r in (snap.get("module_report_index") or ()) if isinstance(r, dict) and r.get("report_ref")}
    explicit_gaps: list[str] = []
    seen_gap_keys: set[str] = set()

    def _add_gap(text):
        if not isinstance(text, str):
            return
        cleaned = " ".join(text.split())
        if not cleaned:
            return
        key = cleaned.casefold()
        if key not in seen_gap_keys:
            seen_gap_keys.add(key)
            explicit_gaps.append(cleaned)

    for gap in ((snap.get("research_progress") or {}).get("open_gaps") or ()):
        if isinstance(gap, dict):
            _add_gap(gap.get("question") or gap.get("text") or gap.get("gap_ref"))
    new_reports = []
    for rep in snap.get("module_reports") or ():
        if not isinstance(rep, dict):
            continue
        rref, mid = rep.get("report_ref"), rep.get("module_instance_id")
        if rref not in changed_report_refs and mid not in changed_mids:
            continue
        idx_row = report_index.get(rref, {})
        qid = ((idx_row.get("gx_facts") or {}).get("commission") or {}).get("question_id")
        _note(affected_qids, qid)
        preview = idx_row.get("researcher_message") or rep.get("researcher_message") or {}
        rep_gaps = [g.strip() for g in (preview.get("gaps") or ()) if isinstance(g, str) and g.strip()] if isinstance(preview, dict) else []
        for g in rep_gaps:
            _add_gap(g)
        item = {
            "priority": 1, "kind": "module_report", "module_instance_id": mid,
            **({"report_ref": rref} if rref else {}), **({"question_id": qid} if qid else {}),
            "evidence_refs": _vis_refs([rref]), **({"explicit_gaps": rep_gaps[:3]} if rep_gaps else {}),
            "reason": "Module report delivered with explicit gaps" if rep_gaps else "Module report delivered",
        }
        changed_items.append(item)
        new_reports.append(item)

    new_topic_findings = []
    for tf in snap.get("research_topic_findings") or ():
        if isinstance(tf, dict) and type(ev_id := tf.get("event_id")) is int and base_cursor < ev_id <= through_cursor:
            item = {
                "priority": 1, "kind": "topic_finding", "event_id": ev_id,
                **{k: tf[k] for k in ("topic", "hint_id") if tf.get(k)},
                "evidence_refs": _vis_refs(tf.get("source_refs") or ()),
                "reason": "New peer research topic finding",
            }
            changed_items.append(item)
            new_topic_findings.append(item)

    # Overall node status summary & competing hypotheses (reusing single merged projection when provided).
    settled_nodes = [n for n in all_nodes if n.get("status") in ("SUCCEEDED", "FAILED", "REUSED")]
    unexecuted_nodes = [
        {"node_id": n.get("node_id"), "capability": (n.get("commission") or {}).get("capability"), "status": n.get("status")}
        for n in all_nodes if n.get("status") == "PENDING" or (n.get("status") == "FAILED" and not n.get("job_id"))
    ]
    by_cap = defaultdict(set)
    for n in settled_nodes:
        if cap := (n.get("commission") or {}).get("capability"):
            by_cap[cap].add(n.get("status"))
    conflicting_caps = sorted(c for c, sts in by_cap.items() if "SUCCEEDED" in sts and "FAILED" in sts)

    hyp_sec = (
        hypothesis_section if isinstance(hypothesis_section, dict)
        else object_envelope.project_hypothesis_brief_section(None, None, brief=snap, priority_ids=affected_hids, max_hypotheses=None)
    )
    open_competing = [
        h for h in hyp_sec.get("active_hypotheses") or ()
        if object_envelope._is_open_competing_hypothesis(h)
    ]
    # Distinguish genuinely competing explanations (opposing predictions/directions or shared question_id
    # with explicit discriminating relation) from merely coexisting open hypotheses/branches.
    open_branch_specs = {}
    for br in snap.get("branches") or ():
        if isinstance(br, dict) and (bid := br.get("branch_id") or br.get("branch")):
            open_branch_specs[str(bid)] = br.get("spec") if isinstance(br.get("spec"), dict) else br
    has_explicit_discrimination = False
    if len(open_competing) >= 2:
        obs_by_open = [h.get("observable") for h in open_competing if isinstance(h.get("observable"), str) and h.get("observable")]
        dirs_by_open = {str(h.get("direction") or "").lower() for h in open_competing if h.get("direction")}
        if (obs_by_open and len(obs_by_open) >= 2 and len(set(obs_by_open)) < len(obs_by_open)) or (
            dirs_by_open & {"supported", "supports"} and dirs_by_open & _ADVERSE_DIRECTIONS
        ):
            has_explicit_discrimination = True
        elif affected_qids and any(
            isinstance(open_branch_specs.get(str(h.get("branch_id") or h.get("id") or "")), dict)
            and open_branch_specs[str(h.get("branch_id") or h.get("id") or "")].get("discriminating_observation")
            for h in open_competing
        ):
            has_explicit_discrimination = True
    distinguishable_competing_count = len(open_competing) if has_explicit_discrimination else 0
    changed_items.sort(key=lambda r: (int(r.get("priority", 2)), int(r.get("event_id") or 0)))

    # Restrained, factual, strictly non-blocking generative offers (never nag on sufficient all-success).
    generative_offers = []
    has_new_evidence = bool(
        new_counterevidence or new_adverse_verifications or new_resolved_joins or new_reports
        or new_topic_findings or new_failed_nodes or new_succeeded_nodes or new_observations
    )
    allowed_tools = snap.get("allowed_tools")
    scope_str = str(snap.get("scope") or "run")
    has_explicit_tools = isinstance(allowed_tools, (list, tuple, set, frozenset))
    can_open_module = (
        "gx_open_module" in allowed_tools
        if has_explicit_tools
        else bool(snap.get("module_catalog") or snap.get("module_catalog_available"))
    )
    can_decide = (
        "gx_decide_revision" in allowed_tools
        if has_explicit_tools
        else (scope_str == "run")
    )
    can_close = (
        "gx_close_run" in allowed_tools
        if has_explicit_tools
        else (scope_str == "run")
    )
    can_report = (
        "gx_submit_module_report" in allowed_tools
        if has_explicit_tools
        else scope_str.startswith("module:")
    )
    succeeded_count = sum(1 for n in settled_nodes if n.get("status") in ("SUCCEEDED", "REUSED"))
    failed_count = sum(1 for n in settled_nodes if n.get("status") == "FAILED")
    failed_only = bool(settled_nodes) and failed_count == len(settled_nodes)
    # Separate technical execution success from cursor-exact independent verification verdicts.
    # Deduplicate by job_id (so REUSED nodes never double-count) and exclude unreleased redacted module nodes.
    verified_verdict_count = 0
    contradicted_verdict_count = 0
    unassessed_verdict_count = 0
    not_applicable_verdict_count = 0
    retracted_verdict_count = 0
    unrecorded_verification_count = 0
    seen_verif_jobs = set()
    for idx_n, n in enumerate(settled_nodes):
        if n.get("status") not in ("SUCCEEDED", "REUSED"):
            continue
        if n.get("branch_id") in redacted_module_branches:
            continue
        jkey = f"job:{n['job_id']}" if n.get("job_id") else f"node:{n.get('node_id') or idx_n}"
        if jkey in seen_verif_jobs:
            continue
        seen_verif_jobs.add(jkey)
        ver = n.get("verification") if isinstance(n.get("verification"), dict) else (
            n.get("sci_verification_receipt") if isinstance(n.get("sci_verification_receipt"), dict) else None
        )
        verdict = str(ver.get("overall_scientific_verdict") or ver.get("overall_verdict") or "") if ver else ""
        if not verdict:
            unrecorded_verification_count += 1
            continue
        bucket = _verif.verdict_bucket(verdict, retracted=bool(ver.get("retracted")))
        if bucket == "verified":
            verified_verdict_count += 1
        elif bucket == "contradicted":
            contradicted_verdict_count += 1
        elif bucket == "unassessed":
            unassessed_verdict_count += 1
        elif bucket == "not_applicable":
            not_applicable_verdict_count += 1
        elif bucket == "retracted":
            retracted_verdict_count += 1
    for j_reason in join_unresolved_reasons:
        _add_gap(j_reason)

    if new_counterevidence or new_adverse_verifications or new_failed_nodes or (failed_only and has_new_evidence):
        # Strictly bind offer_refs ONLY to the triggering adverse/failure items (never spray unrelated succeeded refs).
        trigger_items = [
            item for item in changed_items
            if item.get("priority") == 0 or item.get("kind") == "node_failed"
        ]
        if not trigger_items and failed_only:
            trigger_items = [
                item for item in changed_items
                if item.get("kind") in ("node_failed", "observation_added", "module_report", "join_ready")
            ]
        offer_refs = _vis_refs([r for item in trigger_items for r in item.get("evidence_refs", ())])
        options = []
        if can_decide:
            options.append("revise_branch_or_method_via_gx_decide_revision")
        if can_open_module:
            options.append("delegate_targeted_check_via_gx_open_module")
        if can_close:
            options.append("close_with_evidence_backed_conclusion_via_gx_close_run")
        if not options and can_report:
            options.append("report_findings_and_gaps_via_gx_submit_module_report")
        remaining_budget_dims = {}
        if failed_only:
            budget = snap.get("budget") if isinstance(snap.get("budget"), dict) else {}
            lim = budget.get("limits") if isinstance(budget.get("limits"), dict) else {}
            avail = budget.get("available") if isinstance(budget.get("available"), dict) else {}
            for k in ("gpu_jobs", "job_submissions", "cpu_seconds"):
                if (
                    isinstance(lim.get(k), (int, float))
                    and lim[k] > 0
                    and isinstance(avail.get(k), (int, float))
                    and (avail[k] / lim[k]) > 0.30
                ):
                    remaining_budget_dims[k] = {
                        "available": avail[k],
                        "limit": lim[k],
                        "remaining_ratio": round(avail[k] / lim[k], 4),
                    }
        generative_offers.append({
            "kind": "reassess_after_adverse_or_failure", "non_blocking": True,
            "affected_hypothesis_ids": affected_hids[:6],
            **({"affected_descriptions": affected_descriptions[:6]} if affected_descriptions else {}),
            "evidence_refs": offer_refs[:6],
            "settled_succeeded_count": succeeded_count,
            "verified_verdict_count": verified_verdict_count,
            "contradicted_verdict_count": contradicted_verdict_count,
            "unassessed_verdict_count": unassessed_verdict_count,
            "not_applicable_verdict_count": not_applicable_verdict_count,
            "retracted_verdict_count": retracted_verdict_count,
            "unrecorded_verification_count": unrecorded_verification_count,
            **({"remaining_budget_dimensions": remaining_budget_dims, "ample_remaining_budget": True} if remaining_budget_dims else {}),
            "options": options,
            "reason": (
                "Adverse independent verification, counterevidence, or execution failure arrived; unaffected verified work remains reusable (check independent verdicts and purpose eligibility before relying on outputs)."
                if succeeded_count else (
                    "Settled work failed or adverse evidence arrived; revise strategy or close with bounded conclusion."
                    if (can_decide or can_close) else
                    "Settled work failed or adverse evidence arrived; document findings and gaps."
                )
            ),
        })
    elif has_new_evidence and (explicit_gaps or len(open_competing) >= 2):
        disc_trigger = [item for item in changed_items if int(item.get("priority", 2)) <= 1] or changed_items
        offer_refs = _vis_refs([r for item in disc_trigger for r in item.get("evidence_refs", ())])
        reasons = []
        if distinguishable_competing_count >= 2:
            reasons.append(f"{distinguishable_competing_count} open competing explanations remain distinguishable")
        elif len(open_competing) >= 2:
            reasons.append(f"{len(open_competing)} open hypotheses/branches remain active (no explicit discriminating relation recorded)")
        if explicit_gaps:
            reasons.append(f"{len(explicit_gaps)} explicit open gap(s) recorded")
        if new_resolved_joins:
            reasons.append(f"{len(new_resolved_joins)} evidence join(s) resolved")
        options = []
        if can_decide:
            options.append("discriminate_or_refine_via_gx_decide_revision")
        if can_open_module:
            options.append("open_comparison_or_hypothesis_module_via_gx_open_module")
        if can_close:
            options.append("close_preserving_uncertainty_via_gx_close_run")
        if not options and can_report:
            options.append("report_open_gaps_and_competing_explanations_via_gx_submit_module_report")
        comp_ids = list(dict.fromkeys([*affected_hids, *(h["id"] for h in open_competing if h.get("id"))]))[:6]
        generative_offers.append({
            "kind": "discriminate_or_expand", "non_blocking": True,
            "question_ids": affected_qids[:4], "affected_hypothesis_ids": comp_ids,
            **({"affected_descriptions": affected_descriptions[:6]} if affected_descriptions else {}),
            "evidence_refs": offer_refs[:6], "why_unresolved": "; ".join(reasons), "options": options,
        })

    priority_zero_count = sum(1 for item in changed_items if item.get("priority") == 0)
    adverse_verification_count = sum(1 for item in changed_items if item.get("kind") == "adverse_verification")
    manual_counterevidence_count = priority_zero_count - adverse_verification_count

    return {
        "since_cursor": base_cursor, "through_cursor": through_cursor, "goal_version": gv,
        "changed_items": changed_items, "affected_hypothesis_ids": affected_hids,
        **({"affected_descriptions": affected_descriptions} if affected_descriptions else {}),
        "affected_question_ids": affected_qids, "generative_offers": generative_offers,
        "summary": {
            "changed_count": len(changed_items),
            "priority_zero_count": priority_zero_count,
            "counterevidence_count": manual_counterevidence_count,
            "manual_counterevidence_count": manual_counterevidence_count,
            "adverse_verification_count": adverse_verification_count,
            "critical_counterevidence_observed": bool(critical_reassessment or new_counterevidence),
            "adverse_verification_observed": bool(new_adverse_verifications),
            "open_competing_hypotheses": len(open_competing),
            "open_hypotheses": len(open_competing),
            "distinguishable_competing_hypotheses": distinguishable_competing_count,
            "settled_succeeded": succeeded_count, "settled_failed": failed_count, "failed_only": failed_only,
            "verified_verdict_count": verified_verdict_count,
            "contradicted_verdict_count": contradicted_verdict_count,
            "unassessed_verdict_count": unassessed_verdict_count,
            "not_applicable_verdict_count": not_applicable_verdict_count,
            "retracted_verdict_count": retracted_verdict_count,
            "unrecorded_verification_count": unrecorded_verification_count,
            "unexecuted_nodes": unexecuted_nodes[:6], "unexecuted_node_count": len(unexecuted_nodes),
            "conflicting_capabilities": conflicting_caps[:6],
            "has_actionable_delta": bool(changed_items or generative_offers),
        },
    }


_OFFER_OPTION_REQUIRED_TOOL: dict[str, str] = {
    "revise_branch_or_method_via_gx_decide_revision": "gx_decide_revision",
    "delegate_targeted_check_via_gx_open_module": "gx_open_module",
    "close_with_evidence_backed_conclusion_via_gx_close_run": "gx_close_run",
    "report_findings_and_gaps_via_gx_submit_module_report": "gx_submit_module_report",
    "discriminate_or_refine_via_gx_decide_revision": "gx_decide_revision",
    "open_comparison_or_hypothesis_module_via_gx_open_module": "gx_open_module",
    "close_preserving_uncertainty_via_gx_close_run": "gx_close_run",
    "report_open_gaps_and_competing_explanations_via_gx_submit_module_report": "gx_submit_module_report",
}


def filter_decision_delta_for_tools(delta, available_tools):
    """Return a copy of decision_delta with generative_offers options filtered to bound tools."""
    from copy import deepcopy
    if not isinstance(delta, dict):
        return delta
    out = deepcopy(delta)
    offers = out.get("generative_offers")
    if not isinstance(offers, list):
        return out
    tools = frozenset(available_tools) if available_tools is not None else frozenset()
    for offer in offers:
        if not isinstance(offer, dict) or not isinstance(offer.get("options"), list):
            continue
        filtered = []
        for opt in offer["options"]:
            req = _OFFER_OPTION_REQUIRED_TOOL.get(str(opt))
            if req is None or req in tools:
                filtered.append(opt)
        offer["options"] = filtered
    return out


def _extract_delivered_delta(brief_text):
    """Parse delivered `decision_delta` from a root's prompt text without mutating any records."""
    if not isinstance(brief_text, str) or not brief_text:
        return None
    brace = brief_text.find("{")
    if brace < 0:
        return None
    try:
        doc = json.loads(brief_text[brace:])
    except Exception:
        return None
    dd = doc.get("decision_delta") if isinstance(doc, dict) else None
    return dd if isinstance(dd, dict) else None


def summarize_delta_telemetry(conn, run_id, *, as_of_seq=None):
    """Read-only cursor-exact telemetry summary for decision_delta opportunities, delivery, and adoption.

    Enforces `as_of_seq` across context creation, task dispatch (`gx.native_input.assigned`),
    committed decisions (`v6_decisions`), and opened modules (`v62_modules`). Never infers
    delivery before task dispatch or adoption from raw tool names, rejected drafts, or
    unrelated closeouts; never mutates `research_contexts.snapshot_json`.
    """
    from . import object_envelope

    def _has(name):
        return bool(conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone())

    ctx_cols = {r[1] for r in conn.execute("PRAGMA table_info(research_contexts)")}
    cursor_expr = "c.event_cursor" if "event_cursor" in ctx_cols else "NULL AS event_cursor"
    rows = conn.execute(
        f"""SELECT c.context_ref, c.snapshot_json, {cursor_expr}, t.task_id
            FROM research_contexts c
            LEFT JOIN v6_decision_tasks t ON t.run_id=c.run_id AND t.context_ref=c.context_ref
            WHERE c.run_id=? ORDER BY c.rowid""",
        (run_id,),
    ).fetchall()

    has_events = _has("events")
    has_deliveries = _has("p0_root_deliveries")
    has_tasks = _has("tasks")
    has_decisions = _has("v6_decisions")
    has_modules = _has("v62_modules")

    # Immutable delivery history strictly `<= as_of_seq`: join `events(gx.native_input.assigned)`
    # with `p0_root_deliveries` and frozen `tasks.input_json.brief` (NEVER relies on overwritten `p0_roots`).
    from . import root_delivery as _rd, v6_native as _v6n
    deliveries_by_task = defaultdict(list)
    acked_receipts_at_cursor: dict[str, set[str]] = defaultdict(set)
    acked_tasks_at_cursor: dict[tuple[str, str], list[int]] = defaultdict(list)
    acked_turns_at_cursor: dict[tuple[str, str], list[int]] = defaultdict(list)

    if has_events:
        ev_cols = {r[1] for r in conn.execute("PRAGMA table_info(events)")}
        subj_expr = "subject_id" if "subject_id" in ev_cols else "NULL AS subject_id"
        ev_sql = (
            f"SELECT event_id, actor, {subj_expr}, payload_json FROM events "
            "WHERE run_id=? AND kind='gx.native_input.assigned'"
        )
        ev_params = [run_id]
        if as_of_seq is not None:
            ev_sql += " AND event_id<=?"
            ev_params.append(int(as_of_seq))
        ev_sql += " ORDER BY event_id ASC"
        assigned_rows = conn.execute(ev_sql, ev_params).fetchall()

        # Immutable acknowledgment evidence strictly `<= as_of_seq`, bound strictly by delivery
        # receipt, task identity, or turn identity (never attributing another task's ACK on the
        # same thread to an unacknowledged earlier delivery).
        if as_of_seq is not None:
            ack_rows = conn.execute(
                """SELECT event_id, kind, actor, payload_json FROM events
                   WHERE run_id=? AND event_id<=?
                     AND kind IN ('v623.endpoints.received', 'gx.evidence.delivered',
                                  'v6.decision.committed', 'v62.module.opened')""",
                (run_id, int(as_of_seq)),
            ).fetchall()
            for arow in ack_rows:
                try:
                    ap = json.loads(arow["payload_json"] or "{}")
                except Exception:
                    ap = {}
                if not isinstance(ap, dict):
                    continue
                aev = int(arow["event_id"])
                aactor = str(arow["actor"] or "").strip()
                kind = arow["kind"]
                if kind == "v623.endpoints.received":
                    if ap.get("observed_stage") != "TURN_ACKNOWLEDGED":
                        continue
                    if isinstance(ap.get("receipt"), str) and ap["receipt"]:
                        acked_receipts_at_cursor[ap["receipt"]].add(aactor)
                    if isinstance(ap.get("task_id"), str) and ap["task_id"]:
                        acked_tasks_at_cursor[(aactor, ap["task_id"])].append(aev)
                    if aactor and isinstance(ap.get("turn_id"), str) and ap["turn_id"]:
                        acked_turns_at_cursor[(aactor, ap["turn_id"])].append(aev)
                elif kind in ("gx.evidence.delivered", "v6.decision.committed"):
                    if isinstance(ap.get("task_id"), str) and ap["task_id"]:
                        acked_tasks_at_cursor[(aactor, ap["task_id"])].append(aev)
                    if aactor and isinstance(ap.get("turn_id"), str) and ap["turn_id"]:
                        acked_turns_at_cursor[(aactor, ap["turn_id"])].append(aev)
                elif kind == "v62.module.opened":
                    ptid = ap.get("parent_task_id")
                    if isinstance(ptid, str) and ptid:
                        acked_tasks_at_cursor[(aactor, ptid)].append(aev)
                    if aactor and isinstance(ap.get("turn_id"), str) and ap["turn_id"]:
                        acked_turns_at_cursor[(aactor, ap["turn_id"])].append(aev)

        delivery_map = {}
        if has_deliveries:
            for drow in conn.execute(
                "SELECT event_id, thread_id, text_sha256, state, turn_id FROM p0_root_deliveries WHERE run_id=?",
                (run_id,),
            ):
                delivery_map[(str(drow["event_id"]), str(drow["thread_id"]))] = dict(drow)

        task_briefs = {}
        if has_tasks:
            for trow in conn.execute("SELECT task_id, input_json FROM tasks WHERE run_id=?", (run_id,)):
                try:
                    ij = json.loads(trow["input_json"] or "{}")
                except Exception:
                    ij = {}
                if isinstance(ij, dict) and "brief" in ij:
                    task_briefs[str(trow["task_id"])] = ij["brief"]

        for erow in assigned_rows:
            try:
                p = json.loads(erow["payload_json"] or "{}")
            except Exception:
                continue
            tid = p.get("task_id")
            if not (isinstance(tid, str) and tid):
                continue
            actor = str(erow["actor"] or "").strip()
            deliv_key = str(erow["subject_id"] or "").strip()
            ev_id = int(erow["event_id"])
            drow = delivery_map.get((deliv_key, actor)) if deliv_key else None
            brief_obj = task_briefs.get(tid)
            if brief_obj is None:
                continue
            if isinstance(brief_obj, dict):
                prompt_text = _v6n.PREFIX + ids.canonical_json(brief_obj)
                dd = brief_obj.get("decision_delta") if isinstance(brief_obj.get("decision_delta"), dict) else None
            elif isinstance(brief_obj, str):
                prompt_text = brief_obj
                dd = _extract_delivered_delta(brief_obj)
            else:
                continue
            if drow is not None and drow.get("text_sha256"):
                if _rd._digest(prompt_text) != drow["text_sha256"]:
                    # Delivery text differs from stored tasks.input_json (e.g., trimmed retry brief):
                    # record dispatch without falsely attributing an unmatched attempt's offers.
                    dd = None
            if as_of_seq is None:
                is_acked = bool(drow is not None and drow.get("state") == "acknowledged")
            else:
                rec_actors = acked_receipts_at_cursor.get(deliv_key, ()) if deliv_key else ()
                receipt_acked = bool(rec_actors and (not actor or actor in rec_actors or "" in rec_actors))
                task_acked = any(
                    a_ev >= ev_id
                    for a_ev in (
                        *acked_tasks_at_cursor.get((actor, tid), ()),
                        *(acked_tasks_at_cursor.get(("", tid), ()) if actor else ()),
                    )
                )
                d_turn = str(drow.get("turn_id") or "").strip() if drow is not None else ""
                turn_acked = bool(
                    actor and d_turn and any(a_ev >= ev_id for a_ev in acked_turns_at_cursor.get((actor, d_turn), ()))
                )
                is_acked = bool(receipt_acked or task_acked or turn_acked)
            deliveries_by_task[tid].append({
                "event_id": ev_id,
                "delivery_event_id": deliv_key,
                "thread_id": actor,
                "decision_delta": dd,
                "acknowledged": is_acked,
            })

    # Committed decisions per task strictly `<= as_of_seq` (adopted / maintained only; never rejected).
    actions_by_task = defaultdict(list)
    if has_decisions:
        for drow in conn.execute(
            "SELECT task_id, decision_ref, request_json, receipt_json FROM v6_decisions WHERE run_id=? ORDER BY rowid",
            (run_id,),
        ):
            try:
                rec = json.loads(drow["receipt_json"] or "{}")
                req = json.loads(drow["request_json"] or "{}")
            except Exception:
                continue
            ev_id = rec.get("event_id")
            if as_of_seq is not None and (type(ev_id) is not int or ev_id > int(as_of_seq)):
                continue
            if str(rec.get("outcome") or "").lower() not in ("adopted", "maintained"):
                continue
            dec = req.get("decision") if isinstance(req.get("decision"), dict) else req
            if not isinstance(dec, dict):
                continue
            ops = [op for op in (dec.get("ops") or ()) if isinstance(op, dict)]
            is_close = (
                str(dec.get("mode") or "").lower() == "close"
                or str(rec.get("mode") or "").lower() == "close"
                or any(op.get("op") in ("close_goal", "close_run") for op in ops)
            )
            refs = {str(r) for r in (dec.get("evidence_refs") or ()) if isinstance(r, str) and r}
            aliases = rec.get("aliases") if isinstance(rec.get("aliases"), dict) else {}
            targets = set()
            for rel in dec.get("hypothesis_relations") or ():
                if not isinstance(rel, dict):
                    continue
                for r in (rel.get("evidence_refs") or ()):
                    if isinstance(r, str) and r:
                        refs.add(r)
                if rel.get("hypothesis_ref") is not None:
                    try:
                        hid, rev = object_envelope.parse_hypothesis_ref(rel["hypothesis_ref"])
                        targets.add(f"{hid}@{rev}")
                    except Exception:
                        pass
            for op in ops:
                for r in (op.get("evidence_refs") or ()):
                    if isinstance(r, str) and r:
                        refs.add(r)
                for key in ("branch", "branch_id", "intent", "question_id"):
                    val = op.get(key)
                    if isinstance(val, str) and val:
                        targets.add(aliases.get(val, val))
                for raw_hr in (
                    ([op["hypothesis_ref"]] if op.get("hypothesis_ref") is not None else [])
                    + list(op.get("hypothesis_refs") or ())
                ):
                    try:
                        hid, rev = object_envelope.parse_hypothesis_ref(raw_hr)
                        targets.add(f"{hid}@{rev}")
                    except Exception:
                        pass
            actions_by_task[drow["task_id"]].append({
                "kind": "close" if is_close else "decision",
                "refs": refs,
                "targets": targets,
            })

    # Opened modules per parent_task_id strictly `<= as_of_seq`.
    if has_modules:
        mod_opened_ev = {}
        if has_events:
            msql = "SELECT subject_id, MIN(event_id) AS ev_id FROM events WHERE run_id=? AND kind='v62.module.opened'"
            mparams = [run_id]
            if as_of_seq is not None:
                msql += " AND event_id<=?"
                mparams.append(int(as_of_seq))
            msql += " GROUP BY subject_id"
            for mrow in conn.execute(msql, mparams):
                mod_opened_ev[str(mrow["subject_id"])] = int(mrow["ev_id"])
        for mrow in conn.execute(
            "SELECT module_instance_id, parent_task_id, grant_json, snapshot_json FROM v62_modules WHERE run_id=? ORDER BY rowid",
            (run_id,),
        ):
            mid = str(mrow["module_instance_id"])
            if has_events and mid not in mod_opened_ev:
                continue
            try:
                grant = json.loads(mrow["grant_json"] or "{}")
                msnap = json.loads(mrow["snapshot_json"] or "{}")
            except Exception:
                grant, msnap = {}, {}
            mrefs = {str(r) for r in (grant.get("input_refs") or ()) if isinstance(r, str) and r}
            mtargets = set()
            qid = (msnap.get("commission") or {}).get("question_id") if isinstance(msnap, dict) else None
            if isinstance(qid, str) and qid:
                mtargets.add(qid)
            actions_by_task[mrow["parent_task_id"]].append({
                "kind": "module",
                "refs": mrefs,
                "targets": mtargets,
            })

    contexts_total = 0
    contexts_with_delta = 0
    opportunity_count = 0
    offers_generated = 0
    offers_dispatched = 0
    offers_acknowledged = 0
    offers_trimmed = 0
    traceable_adopted = 0
    unresponded_offers = 0
    unknown_attribution = 0
    gen_by_kind = defaultdict(int)
    deliv_by_kind = defaultdict(int)
    seen_contexts = set()

    for row in rows:
        cref = str(row["context_ref"])
        if cref in seen_contexts:
            continue
        try:
            snap = json.loads(row["snapshot_json"] or "{}")
        except Exception:
            continue
        snap_seq = snap.get("snapshot_head_seq")
        ev_cur = row["event_cursor"]
        if as_of_seq is not None:
            if type(snap_seq) is int and snap_seq > int(as_of_seq):
                continue
            if type(ev_cur) is int and ev_cur > int(as_of_seq):
                continue
        seen_contexts.add(cref)
        contexts_total += 1
        dd = snap.get("decision_delta")
        if not isinstance(dd, dict):
            continue
        contexts_with_delta += 1
        summary = dd.get("summary") if isinstance(dd.get("summary"), dict) else {}
        gen_offers = [o for o in (dd.get("generative_offers") or ()) if isinstance(o, dict)]
        if summary.get("has_actionable_delta") or gen_offers:
            opportunity_count += 1
        for o in gen_offers:
            offers_generated += 1
            gen_by_kind[str(o.get("kind") or "unknown")] += 1

        tid = row["task_id"]
        dispatched_entries = deliveries_by_task.get(tid, ()) if tid else ()
        if not gen_offers or not dispatched_entries:
            # Context has no offers, or task has not yet been dispatched at `as_of_seq`.
            continue

        # Dedup retries on the same (context_ref, task_id) using the latest dispatch `<= as_of_seq`.
        latest_entry = dispatched_entries[-1]
        deliv_dd = latest_entry.get("decision_delta")
        delivered_here = [o for o in ((deliv_dd or {}).get("generative_offers") or ()) if isinstance(o, dict)]
        task_actions = actions_by_task.get(tid, ())
        acked_here = bool(latest_entry.get("acknowledged") or task_actions)

        for o in delivered_here:
            offers_dispatched += 1
            deliv_by_kind[str(o.get("kind") or "unknown")] += 1
            if acked_here:
                offers_acknowledged += 1
        offers_trimmed += max(0, len(gen_offers) - len(delivered_here))

        if not delivered_here:
            continue

        if not task_actions:
            unresponded_offers += len(delivered_here)
            continue

        for o in delivered_here:
            okind = str(o.get("kind") or "")
            orefs = {str(r) for r in (o.get("evidence_refs") or ()) if isinstance(r, str) and r}
            otargets = {
                str(x)
                for x in [*(o.get("affected_hypothesis_ids") or ()), *(o.get("question_ids") or ())]
                if isinstance(x, str) and x
            }
            matched = False
            for act in task_actions:
                if act["kind"] == "close":
                    # Closing the run NEVER counts as adopting discriminate_or_expand; for adverse
                    # reassessment, closeout counts ONLY when citing the offer's evidence_refs.
                    if okind == "reassess_after_adverse_or_failure" and orefs and (act["refs"] & orefs):
                        matched = True
                        break
                else:
                    if (orefs and (act["refs"] & orefs)) or (otargets and (act["targets"] & otargets)):
                        matched = True
                        break
            if matched:
                traceable_adopted += 1
            else:
                unknown_attribution += 1

    return {
        "contexts_total": contexts_total,
        "contexts_with_delta": contexts_with_delta,
        "opportunity_count": opportunity_count,
        "offers_generated": offers_generated,
        "offers_generated_by_kind": dict(sorted(gen_by_kind.items())),
        "offers_dispatched": offers_dispatched,
        "offers_delivered": offers_dispatched,
        "offers_acknowledged": offers_acknowledged,
        "offers_delivered_by_kind": dict(sorted(deliv_by_kind.items())),
        "offers_trimmed_out": offers_trimmed,
        "traceable_adopted": traceable_adopted,
        "unresponded_offers": unresponded_offers,
        "unknown_attribution": unknown_attribution,
    }
