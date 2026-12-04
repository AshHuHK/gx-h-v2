"""Durable research modules use many ordinary, immutable Goal decision tasks."""

from collections import Counter
import json
import re
from dataclasses import dataclass

from .. import budgets
from ..artifacts import ArtifactService
from ..domain import ids
from ..errors import (
    ArtifactHashMismatch,
    BudgetExceeded,
    GxError,
    IdempotencyConflict,
    SchemaInvalid,
    ScopeDenied,
    StaleRevision,
)
from ..orchestration import seams
from ..persistence import store
from . import research_dialogue, v6_decisions, v6_goal, v6_jobs, v62b_handoff

OWNER = "ResearchModule"


def _module(conn, run_id, scope):
    row = conn.execute("SELECT * FROM v62_modules WHERE run_id=? AND scope=?", (run_id, scope)).fetchone()
    if row is None:
        raise ScopeDenied("This Run has no such delegated module")
    return row


def _list(value, name):
    if (
        not isinstance(value, list)
        or any(not isinstance(v, str) or not v.strip() for v in value)
        or len(set(value)) != len(value)
    ):
        raise SchemaInvalid(f"{name} must be a list of distinct strings")
    return value


def _strings(payload, keys):
    if any(not isinstance(payload.get(k), str) or not payload[k].strip() for k in keys):
        raise SchemaInvalid("Required module fields are nonempty strings: " + ", ".join(keys))


def _goal(conn, rid):
    return conn.execute("SELECT * FROM v6_goals WHERE run_id=?", (rid,)).fetchone()


def _assert_sources(conn, run_id, goal_version, grant, snapshot, *, for_projection=False, opening=False):
    from .manifest import check_capability

    goal = _goal(conn, run_id)
    objective = conn.execute(
        "SELECT version,status FROM p0_intent_versions "
        "WHERE run_id=? AND item_id='objective' ORDER BY version DESC LIMIT 1",
        (run_id,),
    ).fetchone()
    if (
        not goal
        or (not for_projection and goal["status"] != "OPEN")
        or goal["goal_version"] != goal_version
        or not objective
        or tuple(objective) != (goal_version, "active")
    ):
        raise StaleRevision("The objective or version of the module delegation changed")
    inputs = json.loads(
        conn.execute("SELECT inputs_json FROM runs WHERE run_id=?", (run_id,)).fetchone()[0]
    )["inputs"]
    catalog = inputs.get("research_catalog") or {}
    from . import v62_catalog
    if not any(
        r["module_id"] == snapshot["module_id"]
        and r["version"] == snapshot["module_version"]
        and r["plugin"] == grant["plugin"]
        and r["declaration_sha256"] == grant["declaration_sha256"]
        for r in v62_catalog.module_choices(catalog)
    ):
        raise StaleRevision("The research module declaration is no longer in this Run's grant")
    live_inputs = set(json.loads(goal["materials_json"]))
    live_methods = json.loads(goal["capabilities_json"])
    v62b_handoff.require_materials(conn, run_id, live_inputs, snapshot["materials"])
    v62b_handoff.require_claims(conn, run_id, snapshot.get("target_claims", ()))
    from . import capability_views
    for cap, pin in snapshot["method_pins"].items():
        if not opening and cap not in live_methods and capability_views.latest(conn, run_id):
            # A disabled method closes future admission. The module can still read
            # an already admitted result, report it, or use its other granted methods.
            continue
        if live_methods.get(cap) != pin:
            raise StaleRevision("A delegated method pin changed")
        try:
            check_capability(conn, run_id, cap)
        except GxError as exc:
            raise StaleRevision("A delegated method is no longer authorized") from exc
    if v6_decisions._capability_pins(conn, grant["capabilities"]) != {
        k: tuple(v) if v is not None else None for k, v in snapshot["asset_pins"].items()
    }:
        raise StaleRevision("A delegated method's registered version or approval changed")


def require_active(conn, run_id, scope):
    row = _module(conn, run_id, scope)
    if row["status"] != "OPEN":
        raise ScopeDenied(
            "This module is no longer open", details={"scope": scope, "status": row["status"]}
        )
    _assert_sources(
        conn, run_id, row["goal_version"], json.loads(row["grant_json"]), json.loads(row["snapshot_json"])
    )
    return row


def _nodes(conn, row):
    return [
        dict(n)
        for n in conn.execute(
            """SELECT n.node_id,n.branch_id,n.version,n.status,n.job_id,n.result_ref,n.exec_key,a.reused_from
           FROM v6_nodes n LEFT JOIN v6_job_attempts a USING(node_id)
           WHERE n.run_id=? AND n.branch_id=? ORDER BY n.rowid""",
            (row["run_id"], row["branch_id"]),
        )
    ]


def _operations(conn, row):
    from .v62_native import operation_receipts

    return operation_receipts(conn, row["run_id"], row["module_instance_id"])


def visible_refs(conn, row, *, verified_jobs=None):
    from . import module_hierarchy, python_transform, v621_assignment
    grant = json.loads(row["grant_json"])
    refs = list(grant["input_refs"])
    refs.extend(grant.get("guidance_attachment_refs", ()))
    refs.extend(m["artifact_ref"] for m in v621_assignment.for_module(conn, row))
    refs.extend(python_transform.scope_refs(conn, row["run_id"], row["scope"]))
    refs.extend(module_hierarchy.delivered_child_refs(conn, row["run_id"], row["module_instance_id"]))
    from . import v62_reports
    refs.extend(v62_reports.flagged_counterevidence_refs(conn, row["run_id"], scope=row["scope"]))
    refs.extend(n["result_ref"] for n in _nodes(conn, row) if n["result_ref"])
    if verified_jobs is None:
        # Authority is attached to the collector's frozen task, including after a cold claim.
        # The grant and the current short task/lease are checked by the native tool owner.
        context = conn.execute(
            "SELECT c.snapshot_json FROM v6_decision_tasks d JOIN research_contexts c USING(context_ref) "
            "WHERE d.run_id=? AND d.scope=? ORDER BY d.rowid DESC LIMIT 1", (row["run_id"], row["scope"])
        ).fetchone()
        verified_jobs = json.loads(context[0]).get("verified_jobs", ()) if context else ()
    for job in verified_jobs:
        refs.extend(item["artifact_ref"] for item in job.get("outputs", ()))
    for operation in _operations(conn, row):
        refs.extend(operation.get("artifact_refs", []))
    return list(dict.fromkeys(refs))


def recovery_context(conn, run_id, packet):
    """Rebuild confirmed local tool receipts for a replacement lease without rewriting its original context."""
    module = require_active(conn, run_id, packet["scope"])
    return {**packet, "operations": _operations(conn, module), "evidence_refs": visible_refs(conn, module)}


def job_outputs(conn, run_id, node, execution):
    """Select only the actual, bound scientific publications of this node's sealed Job."""
    from . import v621_policy, v62_outputs

    if v621_policy.enabled(conn, run_id):
        actual, _logs = v62_outputs.recorded_outputs(
            conn, run_id, node["job_id"], record=execution, check_publications=True
        )
        if any(item.get("runner_sha256", item["sha256"]) != item["sha256"] for item in actual):
            raise ArtifactHashMismatch("A published Job output differs from its runner receipt")
        cards = [{k: item[k] for k in ("output_name", "artifact_ref", "sha256", "kind", "nature")} for item in actual]
        declarations = {d["name"]: d for d in execution["admission"].get("output_declarations", ())}
        for item, card in zip(actual, cards):
            declared = declarations.get(item.get("declaration_name", item["output_name"]), {})
            if declared.get("metric_specs"):
                card["metric_ids"] = sorted(declared["metric_specs"])
    else:
        cards = [{"artifact_ref": item["artifact_ref"], "sha256": item["sha256"]}
                 for item in execution["completion"]["outputs"] if item["artifact_ref"] == node["result_ref"]]
    if not any(item["artifact_ref"] == node["result_ref"] for item in cards):
        raise StaleRevision("The completed module Job has no bound primary result")
    return cards


def _verified_jobs(conn, module, nodes):
    """Validate previous Job identities, recorded environment, inputs and completed bytes outside the writer."""
    from . import evidence_statistics, manifest, v621_metrics, v62_catalog

    artifacts = ArtifactService(conn)
    proofs = []
    for node in nodes:
        if node["status"] not in ("SUCCEEDED", "REUSED"):
            continue
        job_id, ref = node["job_id"], node["result_ref"]
        evidence = manifest.read_manifest(conn, job_id)
        identity = v6_jobs.confirmed_result_identity(conn, node["node_id"], evidence, verify_inputs=True)
        outputs = job_outputs(conn, module["run_id"], node, evidence)
        for output in outputs:
            checked = artifacts.verify(output["artifact_ref"])
            if not checked["ok"] or checked["observed_sha256"] != output["sha256"]:
                raise StaleRevision("An artifact in a confirmed module Job changed")
            if output.get("metric_ids") or output.get("output_name", "").endswith(".json"):
                stats = []
                v621_metrics.from_output(conn, module["run_id"], output["artifact_ref"], evidence_summary=stats)
                if stats:
                    room = v62_catalog.policy(conn, module["run_id"])["report_bytes"]
                    evidence_statistics.fit(output, stats, lambda: len(ids.canonical_json(output).encode()) <= room)
        primary = next(item for item in outputs if item["artifact_ref"] == ref)
        manifest.require_current(conn, job_id)
        proofs.append(
            dict(
                node_id=node["node_id"],
                job_id=job_id,
                **identity,
                artifact_ref=ref,
                output_sha256=primary["sha256"],
                **({"outputs": outputs} if "output_name" in primary else {}),
                admission_sha256=evidence["admission_hash"],
                completion_sha256=evidence["manifest_hash"],
            )
        )
    return proofs


def _task(conn, row):
    return conn.execute(
        """SELECT t.task_id,t.status,t.attempt,t.lease_id,d.context_ref
        FROM v6_decision_tasks d JOIN tasks t USING(task_id)
        WHERE d.run_id=? AND d.scope=? ORDER BY d.rowid DESC LIMIT 1""",
        (row["run_id"], row["scope"]),
    ).fetchone()


def _brief(conn, row, nodes, proofs):
    from ..jobs import diagnostics
    from . import v621_assignment
    nodes = [dict(n) for n in nodes]
    for node in nodes:
        diagnostics.attach_to_node(conn, row["run_id"], node)
    grant, snapshot = (json.loads(row[k]) for k in ("grant_json", "snapshot_json"))
    fields = (
        "module_instance_id",
        "module_id",
        "module_version",
        "round",
        "scope",
        "branch_id",
        "focus",
        "expected_delivery",
        "goal_version",
    )
    module = {k: row[k] for k in fields}
    for field in ("researcher", "route_intent", "communication", "deliverable_stage"):
        if field in grant:
            module[field] = grant[field]
    from . import module_hierarchy
    hinfo = module_hierarchy.get_hierarchy(conn, row["module_instance_id"])
    mod_depth = int(hinfo["depth"]) if hinfo else int(grant.get("depth", 1))
    mod_role = (hinfo["module_role"] if hinfo else grant.get("module_role")) or module_hierarchy.ROLE_STAGE_LEAD
    module["depth"] = mod_depth
    module["module_role"] = mod_role
    parent_mid = (hinfo["parent_module_instance_id"] if hinfo else grant.get("parent_module_instance_id"))
    if parent_mid:
        module["parent_module_instance_id"] = parent_mid
        module["parent_scope"] = (hinfo["parent_scope"] if hinfo else grant.get("parent_scope")) or f"module:{parent_mid}"
    else:
        module["parent_scope"] = "run"
    if hinfo and hinfo.get("deliverable_stage") and "deliverable_stage" not in module:
        module["deliverable_stage"] = hinfo["deliverable_stage"]
    from . import budget_pool, prerequisites, v62_budget
    if budget_pool.enabled(conn, row["run_id"]):
        funds = v62_budget.view_for_scope(conn, row["run_id"], row["scope"])
        budget_view = {
            k: funds[k]
            for k in ("limits", "spent", "reserved", "available", "budget_pool_policy", "root_pooled_lines", "budget_estimates")
            if k in funds
        }
    else:
        funds = budgets.state(conn, row["budget_ref"])
        budget_view = {k: funds[k] for k in ("limits", "spent", "reserved", "available")}
    prereq_receipts = prerequisites.active_receipts(conn, row["run_id"], scope=row["scope"])
    operations = _operations(conn, row)
    # A new decision receives confirmed references and field summaries, never another scope's materials.
    from . import v621_policy
    policy = v621_policy.pinned(conn, row["run_id"])
    from . import capability_views
    revision = capability_views.latest(conn, row["run_id"])
    methods = [c for c in grant["capabilities"] if revision is None or c in revision["active"]]
    summaries = [c for c in snapshot["capabilities"] if c["capability_version"] in methods]
    binding = {}
    if "method_options" in grant:
        from . import module_methods, v62_catalog
        methods = list(module_methods.pins(conn, row["run_id"], row["scope"]))
        summaries = [v62_catalog._method_summary(item) for item in module_methods.catalog(conn, row["run_id"], row["scope"])]
        binding = {"module_method_revision": module_methods.revision(conn, row["run_id"], row["scope"])}
    dialogue = research_dialogue.packet(conn, row["run_id"], row["scope"], row["goal_version"])
    from . import harness_policy, research_handoff, research_topics
    handoff = research_handoff.active(conn, row["run_id"]) and grant.get("communication") != "isolated"
    marker = harness_policy.version(conn, row["run_id"])
    modern = marker in (harness_policy.LEGACY_VERSION, harness_policy.VERSION)
    from . import pi_method_scope
    if guidance := pi_method_scope.guidance(conn, row["run_id"]):
        module["pi_method_guidance"] = guidance
    subscriptions = research_topics.subscribed_topics(conn,row) if modern and handoff else []
    raw_materials = [
        *snapshot["materials"],
        *v621_assignment.for_module(conn, row),
        *(grant.get("guidance_attachments_meta") or ()),
    ]
    from . import fault_triage, module_guidance
    guidance_history = module_guidance.history_for_module(conn, row["run_id"], row["module_instance_id"])
    triage_ctx = fault_triage.triage_context_for_module(conn, row["run_id"], grant)
    latest_guidance_reply = (
        guidance_history[-1]["reply"]
        if guidance_history and guidance_history[-1].get("status") == "REPLIED"
        else None
    )
    predecessor_handoff = grant.get("predecessor_handoff") or snapshot.get("predecessor_handoff")
    from . import intent as p0_intent
    is_isolated = grant.get("communication") == "isolated"
    merged_intent = dict(snapshot["intent"]) if isinstance(snapshot.get("intent"), dict) else {}
    for item_id, item in p0_intent.active_items(conn, row["run_id"]).items():
        merged_intent[item_id] = {
            "item_type": item["item_type"],
            "version": item["version"],
            "value": item["value"],
        }
    live_intent = v6_goal.filter_intent_for_scope(
        conn,
        row["run_id"],
        merged_intent,
        scope=row["scope"],
        branch_id=row["branch_id"],
        module_instance_id=row["module_instance_id"],
        isolated=is_isolated,
    )
    child_reports = module_hierarchy.child_report_summaries(conn, row["run_id"], row["module_instance_id"])
    from . import v62_reports
    sub_ce = v62_reports.substantive_counterevidence(
        conn, row["run_id"], scope=row["scope"], goal_version=row["goal_version"]
    )
    open_child_mods = [
        {
            "module_instance_id": c["module_instance_id"],
            "scope": c["scope"],
            "focus": c["focus"],
            "status": c["status"],
            "consultation_kind": c.get("consultation_kind"),
        }
        for c in module_hierarchy.open_children(conn, row["run_id"], row["module_instance_id"])
    ]
    brief_dict = {
        **({"harness_policy": marker} if modern else {}),
        **({"subscribed_topics": subscriptions} if subscriptions else {}),
        **({"pi_dialogue": dialogue} if dialogue else {}),
        **({"guidance_history": guidance_history} if guidance_history else {}),
        **({"latest_guidance_reply": latest_guidance_reply} if latest_guidance_reply else {}),
        **({"predecessor_handoff": predecessor_handoff} if predecessor_handoff else {}),
        **({"fault_triage_context": triage_ctx} if triage_ctx else {}),
        **({"child_module_reports": child_reports} if child_reports else {}),
        **({"substantive_counterevidence": sub_ce} if sub_ce else {}),
        **({"open_child_modules": open_child_mods} if open_child_mods else {}),
        **({"researcher_handoff": True, "peer_hints": research_handoff.inbox(conn, row["run_id"], row["scope"])}
           if handoff else {}),
        "run_id": row["run_id"],
        **({"evidence_policy": policy} if policy in v621_policy.GOVERNED else {}),
        "scope": row["scope"],
        "goal": snapshot["goal"],
        "module": module,
        "module_id": row["module_id"],
        "module_version": row["module_version"],
        "goal_version": row["goal_version"],
        "head": v6_decisions.head(conn, row["run_id"]),
        "intent": live_intent,
        "module_instructions": snapshot["instructions"],
        "expected_delivery": row["expected_delivery"],
        "allowed_tools": grant["tools"],
        "allowed_method_ids": methods,
        "materials": [{k: v for k, v in item.items() if k != "publication"} for item in raw_materials],
        **({"catalog_access": grant["catalog_access"]} if "catalog_access" in grant else {}),
        "capabilities": summaries,
        **binding,
        **({"capability_view":{"revision":revision["revision"], "digest":revision["digest"]}} if revision else {}),
        "budget": budget_view,
        **({"prerequisite_receipts": prereq_receipts} if prereq_receipts else {}),
        "branches": [{"branch_id": row["branch_id"], "status": "OPEN", "budget_limits": funds["limits"]}],
        "nodes": nodes,
        "claims": [{k: target[k] for k in ("claim_revision_id", "statement", "scope")}
                   for target in snapshot.get("target_claims", ())],
        **({"target_claim_refs": grant["target_claim_refs"]} if grant.get("target_claim_refs") else {}),
        "operations": operations,
        "observations": [n for n in nodes if n["result_ref"]],
        "evidence_refs": visible_refs(conn, row, verified_jobs=proofs),
    }
    from . import seat_routing

    upstream_report_refs = [
        m["publication"]["report_ref"]
        for m in raw_materials
        if isinstance(m, dict)
        and isinstance(m.get("publication"), dict)
        and isinstance(m["publication"].get("report_ref"), str)
    ]
    extra_context = {}
    if handoff:
        if brief_dict["head"] is not None:
            from . import v6_routes

            routes = v6_routes.projection(
                conn, row["run_id"], brief_dict["head"], version=row["goal_version"]
            )
            if routes:
                extra_context["research_intents"] = routes
        topic_findings = research_topics.lead_preview(
            conn, row["run_id"], row["goal_version"], brief_dict["evidence_refs"]
        )
        if topic_findings:
            extra_context["research_topic_findings"] = topic_findings
        from . import intent

        q_items = intent.active_items(conn, row["run_id"], "quantitative_commitment")
        if q_items:
            extra_context["quantitative_commitments"] = [
                {
                    "id": item_id,
                    "text": item["value"] if isinstance(item["value"], str) else ids.canonical_json(item["value"]),
                }
                for item_id, item in q_items.items()
            ]
        active_branches = []
        for brow in conn.execute(
            "SELECT branch_id,status,spec_json FROM v6_branches WHERE run_id=? AND status='OPEN' ORDER BY rowid DESC LIMIT 8",
            (row["run_id"],),
        ):
            try:
                bspec = json.loads(brow["spec_json"] or "{}")
            except ValueError:
                bspec = {}
            hyp = bspec.get("hypothesis") if isinstance(bspec, dict) else None
            if isinstance(hyp, str) and hyp.strip():
                active_branches.append(
                    {"branch_id": brow["branch_id"], "status": brow["status"], "hypothesis": hyp}
                )
        if active_branches:
            extra_context["branches"] = active_branches

    brief_dict["pinned_handoff_header"] = seat_routing.build_pinned_handoff_header(
        conn,
        row["run_id"],
        row["scope"],
        brief_dict,
        upstream_report_refs=upstream_report_refs,
        extra_context=extra_context or None,
    )
    if (
        pi_method_scope.is_working_plan_policy(conn, row["run_id"])
        and "gx_query_catalog" in brief_dict.get("allowed_tools", ())
    ):
        from . import capability_summary
        run_row = conn.execute("SELECT inputs_json FROM runs WHERE run_id=?", (row["run_id"],)).fetchone()
        run_inputs = json.loads(run_row[0])["inputs"] if run_row else {}
        brief_dict["capability_summary"] = capability_summary.build_summary(
            conn, row["run_id"], brief_dict, run_inputs, scope=row["scope"]
        )
    return brief_dict


def _pending_input(conn, row, task):
    from . import harness_policy, module_hierarchy, research_topics
    if not task:
        return False
    cursor = conn.execute("SELECT event_cursor FROM research_contexts WHERE context_ref=?",
                          (task["context_ref"],)).fetchone()
    if not cursor:
        return False
    if module_hierarchy.has_unseen_child_wake(
        conn, row["run_id"], row["module_instance_id"], after_event_id=cursor[0]
    ):
        return True
    if conn.execute(
        "SELECT 1 FROM events WHERE run_id=? AND event_id>? AND kind=? "
        "AND (json_extract(payload_json,'$.parent_scope')=? OR json_extract(payload_json,'$.parent_module_instance_id')=?) LIMIT 1",
        (row["run_id"], cursor[0], module_hierarchy.EVENT_COUNTEREVIDENCE_FLAGGED, row["scope"], row["module_instance_id"]),
    ).fetchone():
        return True
    if conn.execute(
        "SELECT 1 FROM events WHERE run_id=? AND event_id>? AND kind='v6.node.settled' "
        "AND json_extract(payload_json,'$.branch_id')=? LIMIT 1",
        (row["run_id"], cursor[0], row["branch_id"]),
    ).fetchone():
        return True
    if not harness_policy.active(conn, row["run_id"]):
        return False
    if research_topics.pending(conn, row, after=cursor[0]):
        return True
    from . import v621_assignment
    if conn.execute("""SELECT 1 FROM events WHERE subject_kind='module' AND subject_id=?
            AND run_id=? AND kind=? AND event_id>? AND json_extract(payload_json,'$.previous_task_id')=? LIMIT 1""",
            (row["module_instance_id"], row["run_id"], v621_assignment.GRANTED, cursor[0], task["task_id"])).fetchone():
        return True
    grant = json.loads(row["grant_json"] or "{}")
    if grant.get("fault_triage_incident_id"):
        from . import fault_triage
        if conn.execute(
            "SELECT 1 FROM events WHERE run_id=? AND event_id>? AND kind=? AND subject_id=? LIMIT 1",
            (row["run_id"], cursor[0], fault_triage.EVENT_TRIAGE_RECOVERED, grant["fault_triage_incident_id"]),
        ).fetchone():
            return True
    return conn.execute("SELECT 1 FROM events WHERE run_id=? AND event_id>? AND kind='v6.node.waiting' "
                        "AND json_extract(payload_json,'$.funding_scope')=? LIMIT 1",
                        (row["run_id"], cursor[0], row["scope"])).fetchone() is not None


def _material_handoff(conn, module, task):
    """Find the PI grant that interrupted this unfinished assignment under the same Goal."""
    if not task or task["status"] != "CANCELLED":
        return None
    from . import pi_materials, v621_assignment
    return conn.execute(
        """SELECT g.event_id FROM events stop JOIN events g ON g.run_id=stop.run_id
           WHERE stop.subject_kind='task' AND stop.subject_id=? AND stop.run_id=?
             AND stop.kind='task.transition' AND stop.new_state='CANCELLED' AND stop.reason=? AND stop.actor=?
             AND g.subject_kind='module' AND g.subject_id=? AND g.kind=? AND g.actor='PI'
             AND json_extract(g.payload_json,'$.goal_version')=?
             AND json_extract(g.payload_json,'$.previous_task_id')=stop.subject_id AND g.event_id<stop.event_id
           ORDER BY g.event_id DESC LIMIT 1""",
        (task["task_id"], module["run_id"], pi_materials.ASSIGNMENT_REFRESH, v6_goal.ACTOR,
         module["module_instance_id"], v621_assignment.GRANTED, module["goal_version"]),
    ).fetchone()


def _intent_refresh_handoff(conn, module, task):
    """Find a local PI intent refresh that interrupted this module's task under the same Goal."""
    if not task or task["status"] != "CANCELLED":
        return None
    return conn.execute(
        """SELECT stop.event_id FROM events stop
           WHERE stop.subject_kind='task' AND stop.subject_id=? AND stop.run_id=?
             AND stop.kind='task.transition' AND stop.new_state='CANCELLED'
             AND stop.reason='Formal Intent superseded the decision brief' AND stop.actor=?
           ORDER BY stop.event_id DESC LIMIT 1""",
        (task["task_id"], module["run_id"], v6_goal.ACTOR),
    ).fetchone()


def worker_slot_exhausted(conn, module, task):
    from . import v62_budget
    return (v62_budget.remaining(conn, module["budget_ref"]).get("worker_tasks", 0) < 1
            and not _material_handoff(conn, module, task)
            and not _intent_refresh_handoff(conn, module, task))


def _new_task(tx, row, *, previous=None, verified_nodes=None, proofs=()):
    rid, scope = row["run_id"], row["scope"]
    if research_dialogue.blocked(tx, rid, scope=scope):
        return None
    current = _task(tx, row)
    if current and (current["status"] in v6_goal.ACTIVE_TASKS or current["task_id"] != previous):
        return None
    nodes = _nodes(tx, row)
    from . import module_hierarchy
    has_inflight_work = (
        any(n["status"] not in v6_jobs.NODE_TERMINAL for n in nodes)
        or bool(module_hierarchy.open_children(tx, rid, row["module_instance_id"]))
    )
    if has_inflight_work and not _pending_input(tx, row, current):
        return None
    if verified_nodes is not None and verified_nodes != nodes:
        return None
    brief = _brief(tx, row, nodes, proofs)
    gaps = tx.execute("SELECT w.node_id,w.wait_json FROM v6_node_waits w JOIN v6_nodes n USING(node_id) "
                      "WHERE n.run_id=? AND n.branch_id=? AND n.status='PENDING' "
                      "AND json_extract(w.wait_json,'$.code')='BUDGET_EXCEEDED' ORDER BY w.node_id",
                      (rid, row["branch_id"])).fetchall()
    if gaps and brief.get("harness_policy"):
        brief["funding_shortfalls"] = [{"node_id": gap["node_id"], **json.loads(gap["wait_json"])}
                                      for gap in gaps]
    brief["verified_jobs"] = list(proofs)
    cursor = tx.execute("SELECT coalesce(max(event_id),0) FROM events WHERE run_id=?", (rid,)).fetchone()[0]
    from . import harness_policy
    if previous is not None and harness_policy.active(tx, rid):
        cc = module_hierarchy.reconstruct_continuity_context(
            tx, rid, scope, goal_version=row["goal_version"], through_cursor=cursor
        )
        if cc.get("prior_decisions") or cc.get("newly_arrived_answers") or cc.get("open_questions_to_verify"):
            brief["continuity_context"] = cc
    key = "v62.task:" + ids.sha256_of_obj([row["module_instance_id"], previous])
    from . import seat_routing

    seat_spec = seat_routing.load_scope_seat(tx, rid, scope)
    if seat_spec is None:
        grant = json.loads(row["grant_json"])
        snapshot = json.loads(row["snapshot_json"])
        legacy_cards = [
            ({**card, "family": card["category"]} if "family" not in card and card.get("category") else card)
            for card in snapshot.get("capabilities", ())
            if isinstance(card, dict)
        ]
        seat_spec = seat_routing.resolve_and_persist_scope_seat(
            tx,
            rid,
            scope,
            module_id=row["module_id"],
            capabilities=grant.get("capabilities", ()),
            capability_cards=legacy_cards,
            tools=grant.get("tools", ()),
        )
    tid = v6_goal.persist_brief(
        tx,
        rid,
        scope,
        brief,
        brief["head"],
        row["goal_version"],
        key,
        cursor,
        row["budget_ref"],
        seat_spec=seat_spec,
    )
    from . import harness_policy, module_hierarchy
    if previous is not None and harness_policy.active(tx, rid):
        resumable = module_hierarchy.last_resumable_thread(
            tx,
            rid,
            row["module_instance_id"],
            expected_pool_id=seat_spec.get("pool_id") if seat_spec else None,
            exclude_task_id=tid,
        )
        if resumable is not None:
            t_row = tx.execute("SELECT input_json FROM tasks WHERE task_id=?", (tid,)).fetchone()
            if t_row is not None:
                t_in = json.loads(t_row["input_json"])
                t_in["module_continuation"] = {
                    "module_instance_id": row["module_instance_id"],
                    "previous_task_id": previous,
                    "resume_thread_id": resumable["thread_id"],
                    "resume_pool_id": resumable["pool_id"] or (seat_spec.get("pool_id") if seat_spec else None),
                }
                tx.execute("UPDATE tasks SET input_json=? WHERE task_id=?", (store._j(t_in), tid))
    handoff = _material_handoff(tx, row, current) or _intent_refresh_handoff(tx, row, current)
    if handoff:
        store.append_event(tx, run_id=rid, kind="v62.module.worker_task_continued", actor=OWNER,
                           subject_kind="task", subject_id=tid, payload={"previous_task_id": previous,
                           "module_instance_id": row["module_instance_id"], "grant_event_id": handoff[0]})
    else:
        seams.charge_worker_task(tx, budget_ref=row["budget_ref"], task_id=tid, actor=OWNER)
    return _task(tx, row)


def prepare_guidance_continuation(conn, run_id, module_instance_id):
    """Validate completed module Jobs outside the write transaction before gx_reply_module commits."""
    if conn.in_transaction:
        raise RuntimeError("Verify original input files outside the graph writer")
    row = conn.execute(
        "SELECT * FROM v62_modules WHERE run_id=? AND module_instance_id=?",
        (run_id, module_instance_id),
    ).fetchone()
    if row is None or row["status"] != "OPEN":
        return None
    nodes = _nodes(conn, row)
    proofs = _verified_jobs(conn, row, nodes)
    return {"module_instance_id": module_instance_id, "nodes": nodes, "proofs": proofs}


def create_guidance_continuation_task(tx, row, guidance_row, *, verified_nodes=None, proofs=None):
    """Create the READY continuation task after Run Lead replies via gx_reply_module."""
    rid, scope = row["run_id"], row["scope"]
    nodes = _nodes(tx, row)
    if proofs is None:
        if any(n["status"] in ("SUCCEEDED", "REUSED") for n in nodes):
            raise RuntimeError("create_guidance_continuation_task requires pre-verified proofs for modules with completed jobs")
        proofs = []
    elif verified_nodes is not None and verified_nodes != nodes:
        raise StaleRevision("Module job state changed while verifying guidance continuation; retry gx_reply_module")
    brief = _brief(tx, row, nodes, proofs)
    brief["verified_jobs"] = list(proofs)
    cursor = tx.execute("SELECT coalesce(max(event_id),0) FROM events WHERE run_id=?", (rid,)).fetchone()[0]
    key = "v625.guidance:" + ids.sha256_of_obj([row["module_instance_id"], guidance_row["guidance_id"]])
    from . import seat_routing
    seat_spec = seat_routing.load_scope_seat(tx, rid, scope)
    if seat_spec is None:
        grant = json.loads(row["grant_json"])
        seat_spec = seat_routing.resolve_and_persist_scope_seat(
            tx, rid, scope, module_id=row["module_id"],
            capabilities=grant.get("capabilities", ()), tools=grant.get("tools", ()),
        )
    tid = v6_goal.persist_brief(
        tx, rid, scope, brief, brief["head"], row["goal_version"], key, cursor,
        row["budget_ref"], seat_spec=seat_spec,
    )
    prev_root = json.loads(guidance_row["previous_root_json"]) if guidance_row["previous_root_json"] else {}
    task_row = tx.execute("SELECT input_json FROM tasks WHERE task_id=?", (tid,)).fetchone()
    task_input = json.loads(task_row["input_json"])
    task_input["guidance_continuation"] = {
        "guidance_id": guidance_row["guidance_id"],
        "module_instance_id": row["module_instance_id"],
        "round_index": guidance_row["round_index"],
        "resume_thread_id": guidance_row["requester_thread_id"],
        "resume_pool_id": guidance_row["requester_pool_id"] or seat_spec.get("pool_id"),
        "previous_root": prev_root,
        "reply_message": guidance_row["reply_message"],
        "attachment_refs": json.loads(guidance_row["reply_attachments_json"] or "[]"),
    }
    tx.execute("UPDATE tasks SET input_json=? WHERE task_id=?", (store._j(task_input), tid))
    store.append_event(
        tx, run_id=rid, kind="v625.module.guidance_task_continued", actor=OWNER,
        subject_kind="task", subject_id=tid,
        payload={
            "module_instance_id": row["module_instance_id"],
            "guidance_id": guidance_row["guidance_id"],
            "round_index": guidance_row["round_index"],
            "previous_task_id": guidance_row["requester_task_id"],
            "resume_thread_id": guidance_row["requester_thread_id"],
            "resume_pool_id": guidance_row["requester_pool_id"],
        },
    )
    return _task(tx, row)


@dataclass(frozen=True)
class Opening:
    identity: dict
    payload: dict
    request_sha: str
    grant: dict
    snapshot: dict
    policy: dict
    context_ref: str
    goal_version: int
    depth: int = 1
    parent_module_instance_id: str | None = None
    parent_budget_ref: str | None = None
    parent_closeout_reserve: dict | None = None
    minimal_caller_sha: str | None = None
    minimal_caller_shas: tuple[str, ...] = ()
    capabilities_inherited: bool = False


def _delegation_parent(conn, identity, *, allow_l1=True):
    """Authorize Run Lead (L0, depth 0) or Stage Lead (L1, depth 1) for module delegation; block depth >= 2."""
    from . import module_hierarchy

    _, task, goal, _ = v6_decisions.authority(conn, **identity)
    if task["scope"] == "run":
        return task, goal, None, 0
    if allow_l1 and str(task["scope"]).startswith("module:"):
        parent_mod = require_active(conn, identity["run_id"], task["scope"])
        mid = parent_mod["module_instance_id"]
        parent_depth = module_hierarchy.depth_of(conn, mid)
        if parent_depth >= module_hierarchy.MAX_DELEGATION_DEPTH or module_hierarchy.is_consultation_worker(conn, mid):
            raise ScopeDenied(
                "Delegation depth ceiling reached; consultation workers cannot open child modules.",
                details={
                    "reason": "max_delegation_depth_exceeded",
                    "depth": parent_depth,
                    "max_depth": module_hierarchy.MAX_DELEGATION_DEPTH,
                    "scope": task["scope"],
                },
            )
        parent_grant = json.loads(parent_mod["grant_json"] or "{}")
        if parent_grant.get("diagnostic_readonly"):
            raise ScopeDenied(
                "Read-only diagnostic modules cannot delegate child modules",
                details={"reason": "diagnostic_readonly_no_delegation", "scope": task["scope"]},
            )
        if "gx_open_module" not in parent_grant.get("tools", ()):
            raise ScopeDenied(
                "This module's grant does not authorize child delegation",
                details={"reason": "delegation_not_granted", "scope": task["scope"]},
            )
        return task, goal, parent_mod, parent_depth
    raise ScopeDenied("A Run Lead or Stage Lead (L1) decision is required to manage delegated modules")


def _lead(conn, identity):
    _, task, goal, _ = v6_decisions.authority(conn, **identity)
    if task["scope"] != "run":
        raise ScopeDenied("A Run Lead decision is required to manage delegated modules")
    return task, goal


def _is_gpu_capability(conn, cap_version):
    from ..capabilities import manifest as cap_manifest, registry as cap_registry
    from ..jobs.service import JobService
    try:
        view = cap_registry.candidate(conn, cap_version)
        method = view["manifest"]
    except Exception:
        return False
    res = cap_manifest.effective_resources(method, {})
    amounts = JobService._budget_amounts(res)
    if amounts.get("gpu_jobs", 0) > 0 or amounts.get("gpu_minutes", 0) > 0:
        return True
    if res.get("gpu") or str(res.get("cost_class") or "").lower() == "gpu":
        return True
    return False


def _open_authority(conn, identity, key, digest, *, minimal_caller_sha=None, minimal_caller_shas=None):
    """Only the acknowledged parent may replay its call after its assignment ends."""
    row = conn.execute(
        "SELECT request_sha256,receipt_json FROM v62_modules WHERE run_id=? AND open_key=?",
        (identity["run_id"], key),
    ).fetchone()
    receipt = json.loads(row["receipt_json"]) if row else None
    original = receipt is not None and all(
        receipt.get(field) == identity[name] for field, name in (
            ("parent_task_id", "task_id"), ("parent_lease_id", "lease_id"),
            ("thread_id", "thread_id"), ("turn_id", "turn_id")
        )
    )
    if original:
        task, goal, parent_mod, parent_depth = None, None, None, 0
    else:
        task, goal, parent_mod, parent_depth = _delegation_parent(conn, identity)
    if row is not None:
        accepted_shas = set(minimal_caller_shas or ())
        if minimal_caller_sha is not None:
            accepted_shas.add(minimal_caller_sha)
        minimal_match = (
            bool(accepted_shas)
            and receipt is not None
            and receipt.get("auto_minimal_caller_sha256") in accepted_shas
        )
        if not minimal_match and row["request_sha256"] != digest:
            raise IdempotencyConflict("Module operation key was already used with different content")
    return receipt, task, goal, parent_mod, parent_depth


_L2_ALLOWED_TOOLS = frozenset({
    "gx_task_context",
    "gx_query_catalog",
    "gx_read_artifact",
    "gx_read_source",
    "gx_extract_evidence",
    "gx_review_evidence",
    "gx_python_transform",
    "gx_submit_module_report",
})


def delegation_options(conn, run_id, declaration, *, depth=1):
    """Intersect the template's research methods with frozen site/PI choices and current bans."""
    from . import capability_views, catalog_index, harness_policy, intent, python_transform, v62_catalog, v62_native

    tools = list(declaration["tools"])
    if "gx_read_artifact" in tools and "gx_read_source" not in tools:
        tools.append("gx_read_source")
    if (v62_native.SKILL_READERS.issubset(tools) and v62_native.PROPOSE_SKILL not in tools
            and harness_policy.current(conn, run_id) and depth < 2):
        tools.append(v62_native.PROPOSE_SKILL)
    if (harness_policy.active(conn, run_id) and "gx_decide_revision" in tools
            and python_transform.TOOL_NAME not in tools):
        tools.append(python_transform.TOOL_NAME)
    if harness_policy.active(conn, run_id) and "gx_submit_module_report" in tools and depth < 2:
        from . import module_guidance
        if module_guidance.REQUEST_TOOL not in tools:
            tools.append(module_guidance.REQUEST_TOOL)
        if v62_native.OPEN not in tools:
            tools.append(v62_native.OPEN)
        if v62_native.CANCEL not in tools:
            tools.append(v62_native.CANCEL)
    if depth >= 2:
        tools = [t for t in tools if t not in (v62_native.OPEN, v62_native.CANCEL, v62_native.PROPOSE_SKILL, "gx_request_guidance")]
    if "gx_decide_revision" not in tools:
        return tools, {}
    choices = capability_views.active_options(conn, run_id, v62_catalog._inputs(conn, run_id))
    bans = intent.active_items(conn, run_id, intent.BAN_TYPES)
    choices = {cap: pin for cap, pin in choices.items()
               if not intent.forbidden_capability(*cap.rsplit("@", 1), bans)}
    if declaration["module_id"] != "ad_hoc":
        profiles = declaration.get("method_profiles")
        if profiles:
            eligible = {m["capability_version"] for m in catalog_index.installed_methods()
                        if (choice := choices.get(m["capability_version"]))
                        and m["portable_sha256"] == choice["digest"]
                        and (not choice.get("provider_digest") or m.get("provider_sha256") == choice["provider_digest"])
                        and v62_catalog._fits_profile(m, profiles)}
        else:
            eligible = set(declaration.get("declared_capabilities", declaration["capabilities"]))
        choices = {cap: pin for cap, pin in choices.items() if cap in eligible}
    if choices and "gx_select_capability" not in tools and depth < 2:
        tools.append("gx_select_capability")
    return tools, choices


_RESERVE_LEAD_API_CALLS = 2
_RESERVE_LEAD_WORKER_TASKS = 1
_RESERVE_L1_API_CALLS = 1
_RESERVE_L1_WORKER_TASKS = 1
_DEFAULT_MINIMAL_MAX_API_CALLS = 6
_DEFAULT_MINIMAL_MAX_WORKER_TASKS = 4
_DEFAULT_L2_MAX_API_CALLS = 3
_DEFAULT_L2_MAX_WORKER_TASKS = 2


def _parallel_slot_error(open_count, max_parallel, *, caller_scope="run"):
    if caller_scope == "run":
        msg = (
            f"Maximum concurrent delegated module limit reached ({open_count}/{max_parallel}). "
            "Wait for an open module to report, cancel an unneeded module, or run simple work directly via add_node."
        )
        actions = [
            "Run simple computation directly via add_node on the Run Lead.",
            "Wait for an open module report or close with current evidence.",
        ]
    else:
        msg = (
            f"Maximum concurrent delegated module limit reached ({open_count}/{max_parallel}). "
            "Do not stall waiting for a consultation worker slot: inspect catalog/materials directly "
            "or advance independent jobs on your own stage branch via gx_decide_revision."
        )
        actions = [
            "Inspect authorized catalog cards and materials directly in this stage sub-Lead.",
            "Advance independent jobs on this stage branch via gx_decide_revision.",
            "Retry opening a consultation worker once another module finishes and frees a slot.",
        ]
    return BudgetExceeded(
        msg,
        details={
            "reason": "insufficient_delegation_parallel_slots",
            "open_modules": open_count,
            "max_parallel": max_parallel,
            "caller_scope": caller_scope,
            "suggested_actions": actions,
        },
    )


NATIVE_COMMISSION = "v62.native.consultation.commission"


def _commission_question(text):
    return ids.sha256_of_obj(" ".join(text.strip(" .!?;。！？；\n").casefold().split()))


def _commission_prompt(text):
    # Retain question and material identities, without logging a native assistant's prompt.
    refs = set(re.findall(r"gxa_[0-9a-z]+", text))
    for ref in refs:
        text = text.replace(ref, "")
    # Delivery instructions shared by different commissions are not research questions.
    principal = next((part.strip() for part in re.split(r"[。！？；\n]|(?<=[.!?;])\s+", text) if part.strip()), "")
    words = re.findall(r"[\w-]+", principal.casefold())
    subjects = [(len(words) - 1, _commission_question(" ".join(words[1:])))] if len(words) >= 3 else []
    return dict(subjects=subjects,
                questions=sorted({_commission_question(part) for part in (text, principal) if part.strip()}),
                material_refs=sorted(refs))


def observe_native_commission(conn, run_id, method, params):
    """Join the official spawn request and child activity by parent, turn and child task name."""
    item = params.get("item") or {}
    parent, turn = params.get("threadId"), params.get("turnId")
    if not parent or not turn:
        return
    facts = []
    if (method == "rawResponseItem/completed" and item.get("type") == "function_call"
            and item.get("name") == "spawn_agent" and item.get("namespace") in (None, "collaboration", "multi_agent")):
        try:
            args = json.loads(item.get("arguments") or "{}")
        except (ValueError, TypeError):
            return
        if isinstance(args, dict) and args.get("task_name") and isinstance(args.get("message"), str):
            facts.append(dict(task_name=args["task_name"], spawn_call_id=item.get("call_id"),
                              **_commission_prompt(args["message"])))
    elif method == "rawResponseItem/completed" and item.get("call_id"):
        call_id = item["call_id"]
        if (item.get("type") == "function_call" and item.get("name") == "wait_agent"
                and item.get("namespace") in (None, "collaboration", "multi_agent", "multi_agent_v1")):
            try:
                args = json.loads(item.get("arguments") or "{}")
            except (ValueError, TypeError):
                return
            namespace = item.get("namespace")
            if not isinstance(args, dict) or (namespace == "collaboration" and "targets" in args):
                return
            targets = args.get("targets")
            if namespace == "multi_agent_v1" and not (isinstance(targets, list) and targets):
                return
            facts.append(dict(wait_request=call_id, targets=targets if isinstance(targets, list) else []))
        elif item.get("type") == "function_call_output":
            req = conn.execute("""SELECT payload_json FROM events WHERE run_id=? AND actor=? AND kind=?
                AND json_extract(payload_json,'$.turn')=? AND json_extract(payload_json,'$.wait_request')=?
                LIMIT 1""", (run_id, parent, NATIVE_COMMISSION, turn, call_id)).fetchone()
            if req is None:
                return
            output = item.get("output")
            if isinstance(output, list) and len(output) == 1 and isinstance(output[0], dict):
                output = output[0].get("text")
            try:
                result = json.loads(output) if isinstance(output, str) else output
            except ValueError:
                return
            if not isinstance(result, dict) or result.get("timed_out") is not True:
                return
            targets = store.loads(req, "payload_json").get("targets", [])
            # V2 waits on the entire mailbox. Attribute its timeout only to a unique live child.
            children = check_existing_delegation_status(conn, run_id, parent_thread_id=parent)["active_native_children"]
            children = [child for child in children if not targets or child["child_id"] in targets]
            if targets or len(children) == 1:
                facts.extend(dict(wait_call_id=call_id, child=child["child_id"], commission_turn=child["owner_turn"])
                             for child in children)
    elif method in ("item/started", "item/completed"):
        if item.get("type") == "subAgentActivity" and item.get("kind") == "started":
            path = item.get("agentPath") or ""
            if path and item.get("agentThreadId"):
                facts.append(dict(task_name=path.rsplit("/", 1)[-1], child=item["agentThreadId"],
                                  activity_call_id=item.get("id")))
        elif (item.get("type") == "collabAgentToolCall" and item.get("tool") in ("spawnAgent","spawn_agent")
              and isinstance(item.get("prompt"), str)):
            facts.extend(dict(child=child, spawn_call_id=item.get("id"), **_commission_prompt(item["prompt"]))
                         for child in item.get("receiverThreadIds", ()))
    for fact in facts:
        if not conn.execute("SELECT 1 FROM p0_roots WHERE run_id=? AND thread_id=?", (run_id, parent)).fetchone():
            return
        key = ids.sha256_of_obj([parent,turn,fact])
        if not conn.execute("SELECT 1 FROM events WHERE run_id=? AND kind=? AND subject_id=?",
                            (run_id,NATIVE_COMMISSION,key)).fetchone():
            store.append_event(conn, run_id=run_id, kind=NATIVE_COMMISSION, actor=parent,
                               subject_kind="native_delegation", subject_id=key, payload=dict(turn=turn, **fact))


def _same_native_commission(conn, run_id, parent, child, turn, question, refs):
    rows = conn.execute("""SELECT payload_json FROM events WHERE run_id=? AND actor=? AND kind=?
        AND (json_extract(payload_json,'$.turn')=? OR json_extract(payload_json,'$.commission_turn')=?)
        ORDER BY event_id""", (run_id,parent,NATIVE_COMMISSION,turn,turn))
    facts = [store.loads(row, "payload_json") for row in rows]
    links = [f for f in facts if f.get("child") == child]
    if not links:
        # Earlier host versions kept only the active native-child meter.
        return {}
    names = {f["task_name"] for f in links if f.get("task_name")}
    # Current V2 activity uses the raw spawn call ID. Older archives only kept the child name.
    known_spawns = {f["spawn_call_id"] for f in facts if f.get("spawn_call_id")}
    linked_calls = {f.get("activity_call_id") for f in links} & known_spawns
    wait_call = next((f["wait_call_id"] for f in reversed(links) if f.get("wait_call_id")), None)
    question_key = _commission_question(question)
    words = re.findall(r"[\w-]+", question.casefold())
    for fact in facts:
        if not fact.get("questions"):
            continue
        if fact.get("child") != child:
            if linked_calls and fact.get("spawn_call_id") not in linked_calls:
                continue
            if not linked_calls and fact.get("task_name") not in names:
                continue
        named_refs = set(fact.get("material_refs", ()))
        if named_refs and named_refs != set(refs):
            continue
        spawn_call = fact.get("spawn_call_id")
        identity = {k:v for k,v in (("spawn_call_id", spawn_call), ("wait_call_id", wait_call)) if v}
        if question_key in fact["questions"]:
            return identity
        if named_refs and any(
                re.search(r"(?:\b(?:continue|resume|retry|follow[ -]?up(?: on)?)\s+|继续\s*|重试\s*)"
                          + re.escape(handle) + r"(?![\w-])", question, re.IGNORECASE)
                for handle in (child, spawn_call, *names) if handle):
            return identity
        subjects = fact.get("subjects") or ()
        if named_refs and wait_call and len(subjects) == 1:
            size, digest = subjects[0]
            if len(words) > size and _commission_question(" ".join(words[1:1 + size])) == digest:
                return identity
    return None


def check_existing_delegation_status(
    conn,
    run_id,
    *,
    parent_thread_id=None,
    parent_scope=None,
    parent_context_ref=None,
    goal_version=None,
    caller_sha=None,
    accepted_caller_shas=None,
    question=None,
    input_refs=(),
):
    """Inspect existing delegated module records and live native subagents before opening a fallback or retry."""
    existing_module = None
    caller_sha_set = set(accepted_caller_shas or ())
    if caller_sha:
        caller_sha_set.add(caller_sha)
    if caller_sha_set and parent_context_ref:
        rows = conn.execute(
            "SELECT module_instance_id, status, receipt_json FROM v62_modules "
            "WHERE run_id=? AND parent_context_ref=? AND (? IS NULL OR goal_version=?) ORDER BY rowid DESC",
            (run_id, parent_context_ref, goal_version, goal_version),
        ).fetchall()
        for r in rows:
            try:
                rec = json.loads(r["receipt_json"] or "{}")
            except ValueError:
                continue
            if (
                rec.get("auto_minimal_caller_sha256") in caller_sha_set
                and (parent_scope is None or rec.get("parent_scope") == parent_scope)
            ):
                existing_module = rec
                break
    active_native_children = []
    completed_native_children = 0
    if parent_thread_id and conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='p0_native_child_meters'"
    ).fetchone():
        crows = conn.execute(
            "SELECT m.child_id, m.owner_turn, m.awaiting_turn, m.metadata_verified, "
            "COALESCE(MIN(u.terminal), 0) AS all_terminal, "
            "COALESCE(MAX(u.terminal), 0) AS any_terminal, COUNT(u.turn_id) AS turn_count "
            "FROM p0_native_child_meters m "
            "LEFT JOIN p0_native_child_usage u ON u.child_id=m.child_id "
            "WHERE m.run_id=? AND m.parent_id=? GROUP BY m.child_id",
            (run_id, parent_thread_id),
        ).fetchall()
        for cr in crows:
            is_active = bool(cr["awaiting_turn"]) or (cr["turn_count"] > 0 and not cr["all_terminal"])
            is_done = bool(cr["turn_count"] > 0 and cr["all_terminal"] and not cr["awaiting_turn"])
            if is_done:
                completed_native_children += 1
            elif is_active:
                identity = {} if question is None else _same_native_commission(
                    conn, run_id, parent_thread_id, cr["child_id"], cr["owner_turn"], question, input_refs)
                if identity is None:
                    continue
                active_native_children.append({
                    **identity,
                    "child_id": cr["child_id"],
                    "owner_turn": cr["owner_turn"],
                    "awaiting_turn": bool(cr["awaiting_turn"]),
                    "metadata_verified": bool(cr["metadata_verified"]),
                })
    return {
        "existing_module": existing_module,
        "active_native_children": active_native_children,
        "completed_native_children": completed_native_children,
    }


def _inherit_parent_capabilities(conn, run_id, goal, decl):
    """When 3-field formal delegation omits capabilities, inherit parent's authorized, role-permitted, non-banned methods."""
    from . import capability_views, intent, v62_catalog

    if "gx_decide_revision" not in (decl.get("tools") or ()):
        return []
    goal_caps = set(json.loads(goal["capabilities_json"] or "{}").keys())
    if not goal_caps:
        return []
    decl_caps = set(decl.get("capabilities") or ())
    eligible = goal_caps & decl_caps
    if not eligible:
        return []
    revision = capability_views.latest(conn, run_id)
    if revision is not None:
        eligible &= set(revision.get("active") or ())
    bans = intent.active_items(conn, run_id, intent.BAN_TYPES)
    if bans:
        eligible = {
            cap for cap in eligible
            if "@" not in cap or not intent.forbidden_capability(*cap.rsplit("@", 1), bans)
        }
    disabled = set(v62_catalog._inputs(conn, run_id).get("pi_disabled_capabilities") or ())
    if disabled:
        eligible -= disabled
    return sorted(eligible)


def _derive_minimal_open_fields(conn, run_id, ident, raw_payload, *, autonomous):
    """Expand minimalist 3-field `{question, expected_output, input_refs}` (with optional overrides)
    for L0 -> L1, L0 -> consultation_worker (zero-nesting), and L1 -> L2, normalizing the canonical
    idempotency key BEFORE mutable checks."""
    from . import budget_pool, module_hierarchy, v62_budget, v62_catalog, v621_goal_scope

    is_minimal = "question" in raw_payload or "expected_output" in raw_payload
    if not is_minimal:
        return dict(raw_payload), None, None, (), False, False

    payload = dict(raw_payload)
    question = payload.pop("question", None)
    expected_output = payload.pop("expected_output", None)
    if question is not None:
        if not isinstance(question, str) or not question.strip():
            raise SchemaInvalid("question must be a nonempty string", details={"field": "question"})
        if "focus" in payload and str(payload["focus"]).strip() != question.strip():
            raise SchemaInvalid("Conflicting question and focus fields in gx_open_module", details={"field": "question"})
        payload["focus"] = question.strip()
    if expected_output is not None:
        if not isinstance(expected_output, str) or not expected_output.strip():
            raise SchemaInvalid("expected_output must be a nonempty string", details={"field": "expected_output"})
        if "expected_delivery" in payload and str(payload["expected_delivery"]).strip() != expected_output.strip():
            raise SchemaInvalid(
                "Conflicting expected_output and expected_delivery fields in gx_open_module",
                details={"field": "expected_output"},
            )
        payload["expected_delivery"] = expected_output.strip()

    if "input_refs" not in payload or not payload.get("focus") or not payload.get("expected_delivery"):
        raise SchemaInvalid(
            "Minimal gx_open_module requires question, expected_output, and input_refs",
            details={"reason": "minimal_open_fields_missing"},
        )
    refs = _list(payload["input_refs"], "input_refs")

    # Resolve module_id / module_version and task metadata purely from immutable records FIRST
    # so retries remain idempotent across the full child lifecycle (OPEN, COMPLETE, PARTIAL, CANCELLED)
    # and even after the parent's decision turn ends.
    inputs_doc = v62_catalog._inputs(conn, run_id)
    catalog = inputs_doc.get("research_catalog") or {}
    if "module_id" not in payload or "module_version" not in payload:
        if catalog.get("ad_hoc_delegation"):
            payload.setdefault("module_id", "ad_hoc")
            payload.setdefault("module_version", "1")
        elif catalog.get("modules"):
            chosen_mod = next(
                (m for m in catalog["modules"] if "*" in (m.get("input_roles") or ())),
                catalog["modules"][0],
            )
            payload.setdefault("module_id", chosen_mod["module_id"])
            payload.setdefault("module_version", chosen_mod["version"])
        else:
            raise ScopeDenied("No delegated research module is enabled in this Run's grant")

    capabilities_omitted = "capabilities" not in payload
    if capabilities_omitted:
        payload["capabilities"] = []
    caps = _list(payload["capabilities"], "capabilities")

    explicit_operation_key = "operation_key" in payload
    explicit_round = payload.get("round")
    explicit_sub_budget = payload.get("sub_budget")
    caller_static = {
        "module_id": payload["module_id"],
        "module_version": payload["module_version"],
        "focus": payload["focus"],
        "expected_delivery": payload["expected_delivery"],
        "input_refs": sorted(refs),
        **({"capabilities_omitted": True} if capabilities_omitted else {"capabilities": sorted(caps)}),
        **({"explicit_round": explicit_round} if explicit_round is not None else {}),
        **({k: payload[k] for k in ("seat_category", "researcher", "communication", "route_intent",
                                    "predecessor_module_instance_id", "method_choices", "tools",
                                    "wake_on", "target_claim_refs", "budget_estimates",
                                    "deliverable_stage", "consultation_kind") if k in payload}),
        **({"explicit_sub_budget": explicit_sub_budget} if explicit_sub_budget is not None else {}),
    }
    caller_sha = ids.sha256_of_obj(caller_static)
    accepted_caller_shas = [caller_sha]
    legacy_caller_sha = None
    if capabilities_omitted:
        # Minimal two-generation fallback: pre-Track-2.1 minimal opens hashed `"capabilities": []`.
        legacy_static = dict(caller_static)
        legacy_static.pop("capabilities_omitted", None)
        legacy_static["capabilities"] = []
        legacy_caller_sha = ids.sha256_of_obj(legacy_static)
        if legacy_caller_sha != caller_sha:
            accepted_caller_shas.append(legacy_caller_sha)
    accepted_caller_sha_tuple = tuple(accepted_caller_shas)
    accepted_caller_sha_set = set(accepted_caller_sha_tuple)

    task_meta = conn.execute(
        "SELECT goal_version, scope, context_ref FROM v6_decision_tasks WHERE run_id=? AND task_id=?",
        (run_id, ident["task_id"]),
    ).fetchone()
    legacy_operation_key = None
    if not explicit_operation_key:
        gv = task_meta["goal_version"] if task_meta is not None else 0
        payload["operation_key"] = "auto-mod-" + ids.sha256_of_obj(
            [run_id, gv, ident["task_id"], caller_sha]
        )[:24]
        if legacy_caller_sha is not None:
            legacy_operation_key = "auto-mod-" + ids.sha256_of_obj(
                [run_id, gv, ident["task_id"], legacy_caller_sha]
            )[:24]

    # Check idempotent replay BEFORE live authority, mutable slots, or budget checks!
    existing = conn.execute(
        "SELECT open_key, request_sha256, receipt_json FROM v62_modules WHERE run_id=? AND open_key=?",
        (run_id, payload["operation_key"]),
    ).fetchone()
    if existing is None and legacy_operation_key is not None:
        existing = conn.execute(
            "SELECT open_key, request_sha256, receipt_json FROM v62_modules WHERE run_id=? AND open_key=?",
            (run_id, legacy_operation_key),
        ).fetchone()
        if existing is not None:
            payload["operation_key"] = existing["open_key"]
    if existing is not None:
        prior_receipt = json.loads(existing["receipt_json"])
        is_original = all(
            prior_receipt.get(field) == ident[name] for field, name in (
                ("parent_task_id", "task_id"), ("parent_lease_id", "lease_id"),
                ("thread_id", "thread_id"), ("turn_id", "turn_id")
            )
        )
        if not is_original:
            _delegation_parent(conn, ident)
        if prior_receipt.get("auto_minimal_caller_sha256") in accepted_caller_sha_set:
            return payload, prior_receipt, caller_sha, accepted_caller_sha_tuple, False, False
        raise IdempotencyConflict("Module operation key was already used with different content")

    # Before switching to a fallback or retrying after timeout on the exact same frozen context_ref
    # without an explicit distinct operation_key, verify whether an identical delegation or active
    # native subagent for this same delegation already exists.
    if (
        not explicit_operation_key
        and task_meta is not None
        and payload.get("communication", "shared") != "isolated"
        and "researcher" not in payload
    ):
        status_check = check_existing_delegation_status(
            conn,
            run_id,
            parent_thread_id=ident.get("thread_id"),
            parent_scope=task_meta["scope"],
            parent_context_ref=task_meta["context_ref"],
            goal_version=task_meta["goal_version"],
            caller_sha=caller_sha,
            accepted_caller_shas=accepted_caller_sha_tuple,
            question=payload["focus"], input_refs=refs,
        )
        if status_check["existing_module"] is not None:
            _delegation_parent(conn, ident)
            return payload, status_check["existing_module"], caller_sha, accepted_caller_sha_tuple, False, False
        is_l1_scope = str(task_meta["scope"]).startswith("module:")
        is_critical = payload.get("consultation_kind") == module_hierarchy.CONSULTATION_CRITICAL
        is_explicit_formal_module = (
            not is_l1_scope
            and payload.get("consultation_kind") != module_hierarchy.CONSULTATION_ORDINARY
            and (
                "module_id" in raw_payload
                or "capabilities" in raw_payload
                or "method_choices" in raw_payload
                or payload.get("seat_category") == "compute_design"
                or bool(payload.get("deliverable_stage"))
            )
        )
        if (
            status_check["active_native_children"]
            and not is_critical
            and not is_explicit_formal_module
        ):
            _delegation_parent(conn, ident)
            raise ScopeDenied(
                "A native subagent for this delegation is still active; wait for it to finish before "
                "opening a duplicate paid GX fallback seat. To intentionally launch a separate "
                "independent review of the same question, set communication='isolated' or supply "
                "a distinct operation_key.",
                details={
                    "reason": "native_subagent_still_active",
                    "active_native_children": status_check["active_native_children"],
                    "parent_thread_id": ident.get("thread_id"),
                    "parent_turn_id": ident.get("turn_id"),
                    "suggested_actions": [
                        "Wait for the active native subagent to finish and deliver its inline answer.",
                        "To request an independent second review explicitly, set communication='isolated' or a distinct operation_key.",
                    ],
                },
            )

    # Brand new open: verify live parent authority (L0 or L1; rejects consultation workers / depth >= 2!).
    task, goal, parent_mod, parent_depth = _delegation_parent(conn, ident)
    policy = v62_catalog.policy(conn, run_id)
    is_l2 = parent_mod is not None
    is_l0_consultation = (not is_l2) and (payload.get("consultation_kind") == module_hierarchy.CONSULTATION_ORDINARY)
    is_consultation = is_l2 or is_l0_consultation

    # Formal Stage Lead (L1) 3-field delegation omitting capabilities inherits parent-authorized, role-permitted methods
    # as its permission ceiling, while seat routing separately reflects the task's actual work purpose.
    capabilities_inherited = False
    if capabilities_omitted and not is_consultation:
        decl = v62_catalog.resolve(conn, run_id, payload["module_id"], payload["module_version"])
        payload["capabilities"] = _inherit_parent_capabilities(conn, run_id, goal, decl)
        capabilities_inherited = "method_choices" not in raw_payload

    if "round" not in payload:
        if parent_mod is not None:
            payload["round"] = int(parent_mod["round"])
        else:
            version = v621_goal_scope.active(conn, run_id)
            latest = conn.execute(
                "SELECT round, parent_task_id FROM v62_modules WHERE run_id=? AND (? IS NULL OR goal_version=?) "
                "ORDER BY round DESC LIMIT 1",
                (run_id, version, version),
            ).fetchone()
            if autonomous:
                payload["round"] = int(latest["round"]) if latest and int(latest["round"]) >= 1 else 1
            elif latest is None:
                payload["round"] = 1
            elif latest["parent_task_id"] == ident["task_id"]:
                payload["round"] = int(latest["round"])
            else:
                payload["round"] = int(latest["round"]) + 1

    # Check parallel limit early with actionable guidance (re-checked atomically in commit_open).
    version = v621_goal_scope.active(conn, run_id)
    open_count = int(
        conn.execute(
            "SELECT count(*) FROM v62_modules WHERE run_id=? AND status='OPEN' AND (? IS NULL OR goal_version=?)",
            (run_id, version, version),
        ).fetchone()[0]
    )
    if not policy["max_parallel"] or open_count >= policy["max_parallel"]:
        raise _parallel_slot_error(open_count, policy["max_parallel"], caller_scope=task["scope"])

    auto_budget = explicit_sub_budget is None
    # Derive working sub_budget from the TRUE parent's remaining unallocated headroom while preserving closeout headroom.
    if auto_budget:
        parent_ref = parent_mod["budget_ref"] if is_l2 else budgets.budget_for(conn, run_id=run_id)
        promises = Counter() if is_l2 else v62_budget._branch_promises(conn, run_id)
        probe = {"api_calls": 1, "worker_tasks": 1}
        room, _ = v62_budget._unallocated(conn, run_id, parent_ref, probe)
        avail_api = max(0, int(room.get("api_calls", 0) - promises.get("api_calls", 0)))
        avail_tasks = max(0, int(room.get("worker_tasks", 0) - promises.get("worker_tasks", 0)))
        reserve_api = _RESERVE_L1_API_CALLS if is_l2 else _RESERVE_LEAD_API_CALLS
        reserve_tasks = _RESERVE_L1_WORKER_TASKS if is_l2 else _RESERVE_LEAD_WORKER_TASKS
        usable_api = avail_api - reserve_api
        usable_tasks = avail_tasks - reserve_tasks
        if usable_api < 1 or usable_tasks < 1:
            reserve_key = "reserved_for_parent_closeout" if is_l2 else "reserved_for_lead_closeout"
            owner_label = "parent module" if is_l2 else "Run"
            lead_label = "parent sub-Lead" if is_l2 else "Run Lead"
            raise BudgetExceeded(
                f"Insufficient unallocated {owner_label} budget to open a working delegated module while preserving "
                f"{lead_label} closeout headroom (available api_calls={avail_api}, reserve={reserve_api}; "
                f"available worker_tasks={avail_tasks}, reserve={reserve_tasks}).",
                details={
                    "reason": "insufficient_delegation_budget",
                    "budget_ref": parent_ref,
                    "available": {"api_calls": avail_api, "worker_tasks": avail_tasks},
                    reserve_key: {"api_calls": reserve_api, "worker_tasks": reserve_tasks},
                    "usable_for_module": {
                        "api_calls": max(0, usable_api),
                        "worker_tasks": max(0, usable_tasks),
                    },
                    "suggested_actions": (
                        [
                            "Inspect authorized catalog cards and materials directly in this stage sub-Lead.",
                            "Advance independent jobs on this stage branch via gx_decide_revision.",
                            "Submit your stage report with current evidence or specify an explicit bounded sub_budget.",
                        ]
                        if is_l2
                        else [
                            "Execute directly via add_node or read sources on the Run Lead without opening a module.",
                            "Close the run with gx_close_run if existing evidence is sufficient.",
                            "Request additional api_calls/worker_tasks from the PI or specify an explicit sub_budget.",
                        ]
                    ),
                },
            )
        max_api = _DEFAULT_L2_MAX_API_CALLS if is_consultation else _DEFAULT_MINIMAL_MAX_API_CALLS
        max_tasks = _DEFAULT_L2_MAX_WORKER_TASKS if is_consultation else _DEFAULT_MINIMAL_MAX_WORKER_TASKS
        alloc_api = min(max_api, usable_api // 2 if usable_api >= (2 if is_consultation else 4) else usable_api)
        alloc_api = max(1, alloc_api)
        alloc_tasks = min(
            max_tasks,
            usable_tasks // 2 if usable_tasks >= (2 if is_consultation else 4) else usable_tasks,
            alloc_api,
        )
        alloc_tasks = max(1, alloc_tasks)
        derived_budget = {"api_calls": alloc_api, "worker_tasks": alloc_tasks}
        if is_consultation:
            # Consultation workers (both L1->L2 and zero-nesting L0->consultation) strictly have zero GPU quota.
            derived_budget["gpu_jobs"] = 0
            derived_budget["gpu_minutes"] = 0
        elif not budget_pool.enabled(conn, run_id):
            avail_jobs = max(0, int(room.get("job_submissions", 0) - promises.get("job_submissions", 0)))
            avail_cpu = max(0, int(room.get("cpu_seconds", 0) - promises.get("cpu_seconds", 0)))
            if avail_jobs >= 2:
                derived_budget["job_submissions"] = min(4, max(1, (avail_jobs - 1) // 2 or 1))
            if avail_cpu >= 120:
                derived_budget["cpu_seconds"] = min(300, max(60, (avail_cpu - 60) // 2 or 60))
        payload["sub_budget"] = derived_budget

    return payload, None, caller_sha, accepted_caller_sha_tuple, auto_budget, capabilities_inherited


def prepare_open(conn, *, run_id, task_id, lease_id, thread_id, turn_id, call_id, payload):
    from . import module_hierarchy, v62_catalog, v62_rounds

    if conn.in_transaction:
        raise RuntimeError("Prepare module inputs and provider declaration before acquiring the writer")
    from . import harness_policy
    autonomous = harness_policy.active(conn, run_id)
    extra = (
        {"researcher", "method_choices", "communication", "route_intent", "budget_estimates",
         "predecessor_module_instance_id", "deliverable_stage", "consultation_kind"}
        if autonomous else set()
    )
    required = {
        "module_id",
        "module_version",
        "focus",
        "expected_delivery",
        "round",
        "input_refs",
        "capabilities",
        "sub_budget",
        "operation_key",
    }
    allowed_keys = required | {"wake_on", "tools", "target_claim_refs", "seat_category", "question", "expected_output"} | extra
    if not isinstance(payload, dict) or (payload.keys() - allowed_keys):
        raise SchemaInvalid("Invalid fields for a module delegation")
    ident = dict(run_id=run_id, task_id=task_id, lease_id=lease_id, thread_id=thread_id, turn_id=turn_id)
    payload, minimal_replay, minimal_caller_sha, minimal_caller_shas, auto_budget, capabilities_inherited = (
        _derive_minimal_open_fields(conn, run_id, ident, payload, autonomous=autonomous)
    )
    if minimal_replay is not None:
        return minimal_replay
    if not required <= payload.keys():
        raise SchemaInvalid("Invalid fields for a module delegation")
    _strings(payload, ["module_id", "module_version", "focus", "expected_delivery", "operation_key"])
    _strings(payload, [k for k in ("researcher", "route_intent", "seat_category", "predecessor_module_instance_id",
                                   "deliverable_stage", "consultation_kind") if k in payload])
    if payload.get("communication", "shared") not in ("shared", "isolated"):
        raise SchemaInvalid("communication must be shared or isolated")
    if "consultation_kind" in payload and payload["consultation_kind"] not in (
        module_hierarchy.CONSULTATION_ORDINARY, module_hierarchy.CONSULTATION_CRITICAL
    ):
        raise SchemaInvalid("consultation_kind must be consultation or critical_dependency")
    refs = _list(payload["input_refs"], "input_refs")
    caps = _list(payload["capabilities"], "capabilities")
    target_refs = _list(payload.get("target_claim_refs", []), "target_claim_refs")
    watches = _list(payload.get("wake_on", []), "wake_on")
    if set(watches) - {"counterevidence", "gap", "partial"}:
        raise SchemaInvalid("Unknown module early-wake condition")
    if type(payload["round"]) is not int or payload["round"] < 1:
        raise SchemaInvalid("A research round must be a positive integer")
    budgets.check_amounts(payload["sub_budget"], what="module sub_budget")
    if "budget_estimates" in payload:
        budgets.check_amounts(payload["budget_estimates"], what="module budget_estimates")
    sha = ids.sha256_of_obj(payload)
    prior, task, goal, parent_mod, parent_depth = _open_authority(
        conn,
        ident,
        payload["operation_key"],
        sha,
        minimal_caller_sha=minimal_caller_sha,
        minimal_caller_shas=minimal_caller_shas,
    )
    if prior is not None:
        return prior
    child_depth = parent_depth + 1
    is_l2 = parent_mod is not None
    is_l0_consultation = (not is_l2) and (payload.get("consultation_kind") == module_hierarchy.CONSULTATION_ORDINARY)
    is_consultation = is_l2 or is_l0_consultation
    parent_grant = json.loads(parent_mod["grant_json"] or "{}") if is_l2 else {}
    parent_snapshot = json.loads(parent_mod["snapshot_json"] or "{}") if is_l2 else {}

    # Enforce consultation worker boundaries (both L1->L2 and zero-nesting L0->consultation) BEFORE further preparation.
    if is_consultation:
        sub_budget = dict(payload["sub_budget"])
        if sub_budget.get("gpu_jobs", 0) > 0 or sub_budget.get("gpu_minutes", 0) > 0:
            raise ScopeDenied(
                "Consultation workers have zero GPU dispatch quota (gpu_jobs=0, gpu_minutes=0).",
                details={"reason": "consultation_gpu_forbidden", "requested_sub_budget": sub_budget},
            )
        sub_budget["gpu_jobs"] = 0
        sub_budget["gpu_minutes"] = 0
        payload = {**payload, "sub_budget": sub_budget}
        # Blind isolation inheritance: an isolated parent cannot open a shared child.
        if is_l2 and parent_grant.get("communication") == "isolated":
            if payload.get("communication") == "shared":
                raise ScopeDenied(
                    "An isolated (blind) parent module cannot open a shared consultation worker",
                    details={"reason": "blind_isolation_violation"},
                )
            payload["communication"] = "isolated"
        sha = ids.sha256_of_obj(payload)

    exploration = {"route_intent": payload["route_intent"]} if "route_intent" in payload else {}
    if not is_consultation:
        v62_rounds.require_exploration(conn, run_id, **exploration)
    policy = v62_catalog.policy(conn, run_id)
    if policy.get("explicit_module_calls") and "api_calls" not in payload["sub_budget"]:
        raise SchemaInvalid(
            "Set sub_budget.api_calls to a positive number of native researcher turns, or explicitly zero "
            "for a GX handback with no researcher turn. Retry gx_open_module in this same turn with the "
            "same operation_key. The module has not opened.",
            details={"reason": "module_call_budget_missing", "field": "sub_budget.api_calls"},
        )
    round_limited = (not autonomous or policy.get("explicit_round_limit")) and not is_consultation
    if not policy["max_parallel"] or (round_limited and payload["round"] > policy["max_rounds"]):
        raise ScopeDenied("This research effort does not grant this module round")
    decl = v62_catalog.resolve(conn, run_id, payload["module_id"], payload["module_version"])
    available_tools = list(decl["tools"])
    local_choices = {}
    if autonomous:
        opt_depth = 2 if is_consultation else child_depth
        available_tools, eligible = delegation_options(conn, run_id, decl, depth=opt_depth)
        if is_consultation:
            if is_l2:
                # Restrict L2 eligible methods to non-GPU subset of parent L1's grant.
                from .v62_catalog import effective_methods
                parent_eff = effective_methods(conn, run_id, parent_grant)
                parent_opts = set(parent_grant.get("method_options", {}).keys()) | set(parent_eff)
                allowed_choice_pool = set(eligible) & parent_opts
            else:
                allowed_choice_pool = set(eligible)
            if "method_choices" in payload:
                req_choices = _list(payload["method_choices"], "method_choices")
                gpu_choices = [c for c in req_choices if _is_gpu_capability(conn, c)]
                if gpu_choices:
                    raise ScopeDenied(
                        "Consultation workers cannot be granted GPU capabilities.",
                        details={"reason": "consultation_gpu_forbidden", "gpu_capabilities": gpu_choices},
                    )
                if set(req_choices) - allowed_choice_pool:
                    raise ScopeDenied(
                        "Consultation worker method choices exceed the parent's authorized grant",
                        details={"reason": "capability_exceeds_parent_grant"},
                    )
                selected = req_choices
            else:
                selected = []
            local_choices = {cap: eligible[cap] for cap in sorted(selected)}
        else:
            selected = _list(payload["method_choices"], "method_choices") if "method_choices" in payload else eligible
            if set(selected) - eligible.keys():
                raise ScopeDenied("Requested method choices exceed the site, PI or local role grant")
            local_choices = {cap: eligible[cap] for cap in sorted(selected)}
        if not local_choices and "gx_select_capability" in available_tools:
            available_tools.remove("gx_select_capability")

    if is_consultation:
        # Validate consultation capabilities strictly against parent grant and GPU=0 prohibition.
        if caps:
            gpu_caps = [c for c in caps if _is_gpu_capability(conn, c)]
            if gpu_caps:
                raise ScopeDenied(
                    "Consultation workers cannot be granted GPU capabilities.",
                    details={"reason": "consultation_gpu_forbidden", "gpu_capabilities": gpu_caps},
                )
            if is_l2:
                from .v62_catalog import effective_methods
                parent_allowed_caps = effective_methods(conn, run_id, parent_grant) | set(
                    parent_grant.get("method_options", {}).keys()
                )
                if set(caps) - parent_allowed_caps:
                    raise ScopeDenied(
                        "Consultation worker capabilities exceed the parent L1 module's authorized grant",
                        details={"reason": "capability_exceeds_parent_grant", "unauthorized": sorted(set(caps) - parent_allowed_caps)},
                    )
        parent_tools = set(parent_grant.get("tools", ())) if is_l2 else (set(available_tools) | _L2_ALLOWED_TOOLS | {"gx_decide_revision", "gx_select_capability"})
        # Consultation worker may only receive gx_decide_revision when parent explicitly authorizes CPU probe capabilities
        # (and parent itself holds gx_decide_revision). Otherwise stays read-only + optional python_transform.
        cpu_probe_requested = bool(caps or local_choices or ("tools" in payload and "gx_decide_revision" in (payload.get("tools") or ())))
        if cpu_probe_requested and "gx_decide_revision" not in parent_tools:
            raise ScopeDenied(
                "Parent module lacks gx_decide_revision authority to grant a CPU probe to its consultation worker",
                details={"reason": "tool_exceeds_parent_grant"},
            )
        if cpu_probe_requested and not (caps or local_choices):
            raise ScopeDenied(
                "A CPU probe on a consultation worker requires explicit non-GPU CPU capability grant",
                details={"reason": "cpu_probe_capability_required"},
            )
        l2_tool_ceiling = (parent_tools & _L2_ALLOWED_TOOLS) | {"gx_submit_module_report"}
        if cpu_probe_requested:
            l2_tool_ceiling = l2_tool_ceiling | {"gx_decide_revision"}
            if local_choices:
                l2_tool_ceiling = l2_tool_ceiling | {"gx_select_capability"}
        if "tools" in payload:
            req_tools = _list(payload["tools"], "tools")
            forbidden = set(req_tools) - (l2_tool_ceiling & set(available_tools))
            if forbidden:
                raise ScopeDenied(
                    "Requested consultation worker tool(s) exceed parent grant or consultation boundaries",
                    details={"reason": "tool_exceeds_parent_grant", "forbidden_tools": sorted(forbidden)},
                )
            tools = req_tools
        else:
            tools = [t for t in available_tools if t in l2_tool_ceiling]
    else:
        tools = _list(payload["tools"], "tools") if "tools" in payload else available_tools

    from . import v62_native
    if v62_native.PROPOSE_SKILL in tools and not v62_native.SKILL_READERS.issubset(tools):
        raise ScopeDenied("Delegate gx_read_source and gx_query_catalog with a knowledge Skill proposal")
    if set(tools) - set(available_tools):
        raise ScopeDenied("The delegated module requests a tool outside its declaration")
    if "gx_submit_module_report" not in tools:
        raise SchemaInvalid("A delegated research worker requires its report submission route")
    frozen = json.loads(task["snapshot_json"])
    if set(caps) - set(decl["capabilities"]):
        raise ScopeDenied("Requested module methods exceed the parent and declaration grants")
    from . import module_guidance
    handoffs = (
        module_guidance.predecessor_handoff(
            conn,
            run_id,
            predecessor_module_instance_id=payload.get("predecessor_module_instance_id"),
            input_refs=refs,
        )
        if autonomous and not is_l2
        else []
    )
    if handoffs:
        lead_visible = set(json.loads(task["visible_refs_json"]))
        for h in handoffs:
            rep = h.get("report_ref")
            if rep and rep in lead_visible and rep not in refs:
                refs.append(rep)
    extra_visible = visible_refs(conn, parent_mod) if is_l2 else None
    materials = v62b_handoff.select_materials(
        conn,
        task,
        frozen,
        refs,
        decl["input_roles"],
        published_only=decl.get("published_inputs_only", False),
        extra_visible=extra_visible,
        parent_module=parent_mod,
        parent_materials=parent_snapshot.get("materials") if is_l2 else None,
    )
    if "gx_review_evidence" in tools and frozen.get("catalog_discovery"):
        from . import research_handoff
        research_handoff.review_materials(conn, run_id, materials)
    targets = v62b_handoff.select_claims(conn, task, frozen, target_refs)
    from ..plugins import goal as providers

    methods = {
        m["capability_version"]: v62_catalog._method_summary(m) for m in providers.catalog(conn, run_id)
    }
    if set(caps) - set(methods):
        raise ScopeDenied("Some delegated methods are absent from the frozen Lead brief")
    grant = dict(
        input_refs=[material["artifact_ref"] for material in materials],
        capabilities=caps,
        tools=tools,
        plugin=decl["plugin"],
        declaration_sha256=decl["declaration_sha256"],
    )
    if autonomous and refs != grant["input_refs"]:
        grant["commission_inputs"] = refs  # Preserve explicit ports when a released report expands to its sources.
    if local_choices and "gx_select_capability" in tools:
        grant["method_options"] = local_choices
        if "method_choices" in payload:
            grant["explicit_method_choices"] = True
    grant.update({k: payload[k] for k in ("researcher", "communication", "route_intent", "budget_estimates",
                                          "predecessor_module_instance_id", "deliverable_stage") if k in payload})
    grant["depth"] = child_depth
    if is_l2:
        grant["module_role"] = module_hierarchy.ROLE_CONSULTATION_WORKER
        grant["parent_module_instance_id"] = parent_mod["module_instance_id"]
        grant["parent_scope"] = parent_mod["scope"]
        grant["consultation_kind"] = payload.get("consultation_kind", module_hierarchy.CONSULTATION_ORDINARY)
        if parent_grant.get("deliverable_stage") and "deliverable_stage" not in grant:
            grant["deliverable_stage"] = parent_grant["deliverable_stage"]
    elif is_l0_consultation:
        grant["module_role"] = module_hierarchy.ROLE_CONSULTATION_WORKER
        grant["parent_scope"] = "run"
        grant["consultation_kind"] = module_hierarchy.CONSULTATION_ORDINARY
    else:
        grant["module_role"] = module_hierarchy.ROLE_STAGE_LEAD
        grant["parent_scope"] = "run"
    if handoffs:
        grant["predecessor_handoff"] = handoffs
    if decl.get("method_profiles"):
        grant["method_profiles"] = decl["method_profiles"]
    if decl.get("catalog_access") == "public_methods" and "gx_query_catalog" in tools:
        grant["catalog_access"] = "public_methods"
    if targets:
        grant["target_claim_refs"] = [target["claim_revision_id"] for target in targets]
    snapshot = dict(
        module_id=payload["module_id"],
        module_version=payload["module_version"],
        materials=materials,
        capabilities=[methods[c] for c in caps],
        method_pins={k: json.loads(goal["capabilities_json"])[k] for k in caps},
        asset_pins=v6_decisions._capability_pins(conn, caps),
        goal=frozen["goal"],
        intent={k: v for k, v in frozen["intent"].items() if k == "objective"},
        instructions=decl["instructions"],
        opened_base=frozen["head"],
    )
    if targets:
        snapshot["target_claims"] = targets
    if handoffs:
        snapshot["predecessor_handoff"] = handoffs
    if minimal_caller_sha:
        snapshot["auto_minimal_caller_sha256"] = minimal_caller_sha
    closeout_reserve = None
    if is_l2:
        closeout_reserve = {"api_calls": _RESERVE_L1_API_CALLS, "worker_tasks": _RESERVE_L1_WORKER_TASKS}
    elif autonomous:
        # Both explicit and auto-derived sub_budgets enforce the same atomic parent closeout headroom inside commit_open.
        closeout_reserve = {"api_calls": _RESERVE_LEAD_API_CALLS, "worker_tasks": _RESERVE_LEAD_WORKER_TASKS}
    return Opening(
        dict(ident, call_id=call_id),
        json.loads(store._j(payload)),
        sha,
        grant,
        snapshot,
        policy,
        task["context_ref"],
        task["goal_version"],
        depth=child_depth,
        parent_module_instance_id=parent_mod["module_instance_id"] if is_l2 else None,
        parent_budget_ref=parent_mod["budget_ref"] if is_l2 else None,
        parent_closeout_reserve=closeout_reserve,
        minimal_caller_sha=minimal_caller_sha,
        minimal_caller_shas=tuple(minimal_caller_shas),
        capabilities_inherited=capabilities_inherited,
    )


def commit_open(conn, plan):
    from . import module_hierarchy, v62_budget, v62_rounds, v621_goal_scope

    if isinstance(plan, dict):
        return plan
    ident = dict(plan.identity)
    call_id = ident.pop("call_id")
    p, rid = plan.payload, ident["run_id"]
    with store.transaction(conn, transaction_owner=OWNER, operation="open_module", run_id=rid) as tx:
        prior, parent, goal, parent_mod, _ = _open_authority(
            tx,
            ident,
            p["operation_key"],
            plan.request_sha,
            minimal_caller_sha=plan.minimal_caller_sha,
            minimal_caller_shas=plan.minimal_caller_shas,
        )
        if prior is not None:
            return prior
        exploration = {"route_intent": p["route_intent"]} if "route_intent" in p else {}
        if parent_mod is None and plan.grant.get("module_role") != module_hierarchy.ROLE_CONSULTATION_WORKER:
            v62_rounds.require_exploration(tx, rid, **exploration)
        if parent["context_ref"] != plan.context_ref:
            raise StaleRevision("The delegating context changed")
        _assert_sources(tx, rid, plan.goal_version, plan.grant, plan.snapshot, opening=True)
        version = v621_goal_scope.active(tx, rid)
        open_count = int(
            tx.execute(
                "SELECT count(*) FROM v62_modules WHERE run_id=? AND status='OPEN' "
                "AND (? IS NULL OR goal_version=?)", (rid, version, version)
            ).fetchone()[0]
        )
        if open_count >= plan.policy["max_parallel"]:
            raise _parallel_slot_error(open_count, plan.policy["max_parallel"], caller_scope=parent["scope"])
        from . import harness_policy
        if not harness_policy.active(tx, rid) and parent_mod is None:
            latest = tx.execute(
                "SELECT round,parent_task_id FROM v62_modules WHERE run_id=? AND (? IS NULL OR goal_version=?) "
                "ORDER BY round DESC LIMIT 1", (rid, version, version)
            ).fetchone()
            if latest and (p["round"] < latest["round"] or
                           (p["round"] == latest["round"] and ident["task_id"] != latest["parent_task_id"])):
                raise StaleRevision("This module round has already been sealed")
        instance = "module_" + ids.sha256_of_obj([rid, p["operation_key"]])[:32]
        if p["operation_key"].startswith("recipe-"):
            from . import recipe_holdout
            recipe_holdout.check_adopted_module(tx, rid, p["operation_key"], instance, plan.grant["input_refs"])
        scope, branch = "module:" + instance, "branch_" + ids.sha256_of_obj([rid, instance])[:32]
        account = v62_budget.open_child(
            tx,
            rid,
            instance,
            p["sub_budget"],
            ident["thread_id"],
            parent_budget_ref=plan.parent_budget_ref,
            reserve_parent_closeout=plan.parent_closeout_reserve,
        )
        tx.execute(
            """INSERT INTO v62_modules(module_instance_id,run_id,scope,branch_id,module_id,module_version,
            goal_version,round,focus,expected_delivery,status,parent_task_id,parent_context_ref,open_key,
            request_sha256,receipt_json,grant_json,budget_ref,budget_json,snapshot_json,wake_json)
            VALUES(?,?,?,?,?,?,?,?,?,?,'OPEN',?,?,?,?,?,?,?,?,?,?)""",
            (
                instance,
                rid,
                scope,
                branch,
                p["module_id"],
                p["module_version"],
                plan.goal_version,
                p["round"],
                p["focus"],
                p["expected_delivery"],
                ident["task_id"],
                plan.context_ref,
                p["operation_key"],
                plan.request_sha,
                "{}",
                store._j(plan.grant),
                account,
                store._j(p["sub_budget"]),
                store._j(plan.snapshot),
                store._j(p.get("wake_on", [])),
            ),
        )
        from . import module_hierarchy
        module_hierarchy.record_hierarchy(
            tx,
            module_instance_id=instance,
            run_id=rid,
            parent_module_instance_id=plan.grant.get("parent_module_instance_id"),
            parent_scope=plan.grant.get("parent_scope", "run"),
            depth=int(plan.grant.get("depth", 1)),
            module_role=str(plan.grant.get("module_role", module_hierarchy.ROLE_STAGE_LEAD)),
            deliverable_stage=plan.grant.get("deliverable_stage"),
            consultation_kind=plan.grant.get("consultation_kind"),
        )
        from . import seat_routing
        from ..plugins import goal as providers

        full_cards = {
            m["capability_version"]: m
            for m in providers.catalog(tx, rid)
            if m.get("capability_version") in plan.grant["capabilities"]
        }
        cards_for_seat = [
            {
                **card,
                **full_cards.get(card.get("capability_version"), {}),
                **(
                    {"family": card["category"]}
                    if "family" not in full_cards.get(card.get("capability_version"), {})
                    and card.get("category")
                    else {}
                ),
            }
            for card in plan.snapshot["capabilities"]
        ]
        handoff_seat_category = None
        if plan.grant.get("predecessor_handoff"):
            first_pred = plan.grant["predecessor_handoff"][0]
            handoff_seat_category = first_pred.get("predecessor_seat_category")
        seat_spec = seat_routing.resolve_and_persist_scope_seat(
            tx,
            rid,
            scope,
            module_id=p["module_id"],
            capabilities=plan.grant["capabilities"],
            capability_cards=cards_for_seat,
            tools=plan.grant["tools"],
            requested_seat_category=p.get("seat_category") or handoff_seat_category,
            capabilities_inherited=plan.capabilities_inherited,
            focus=p.get("focus"),
            expected_delivery=p.get("expected_delivery"),
            deliverable_stage=p.get("deliverable_stage"),
            route_intent=p.get("route_intent"),
        )
        task = _new_task(tx, _module(tx, rid, scope))
        answer = dict(
            module_instance_id=instance,
            module_id=p["module_id"],
            module_version=p["module_version"],
            scope=scope,
            run_id=rid,
            round=p["round"],
            goal_version=goal["goal_version"],
            branch_id=branch,
            operation_key=p["operation_key"],
            task_id=task["task_id"],
            context_ref=task["context_ref"],
            parent_task_id=ident["task_id"],
            parent_context_ref=plan.context_ref,
            parent_lease_id=ident["lease_id"],
            thread_id=ident["thread_id"],
            turn_id=ident["turn_id"],
            call_id=call_id,
            budget_ref=account,
            effective_grant=plan.grant,
            seat_spec=seat_spec,
            depth=plan.depth,
            module_role=plan.grant.get("module_role", module_hierarchy.ROLE_STAGE_LEAD),
            parent_scope=plan.grant.get("parent_scope", "run"),
            **({"parent_module_instance_id": plan.parent_module_instance_id} if plan.parent_module_instance_id else {}),
            **({"parent_budget_ref": plan.parent_budget_ref} if plan.parent_budget_ref else {}),
            **({"consultation_kind": plan.grant["consultation_kind"]} if plan.grant.get("consultation_kind") else {}),
            **({"deliverable_stage": plan.grant["deliverable_stage"]} if plan.grant.get("deliverable_stage") else {}),
            **exploration,
            request_sha256=plan.request_sha,
        )
        if plan.snapshot.get("auto_minimal_caller_sha256"):
            answer["auto_minimal_caller_sha256"] = plan.snapshot["auto_minimal_caller_sha256"]
            answer["allocated_sub_budget"] = dict(p["sub_budget"])
        if p["sub_budget"].get("api_calls", 0) == 0 and harness_policy.current(tx, rid):
            qualifier = "omitted" if "api_calls" not in p["sub_budget"] else "explicitly zero"
            answer["api_calls_notice"] = (
                f"api_calls is {qualifier}. This module has no native Codex turn and GX returns a PARTIAL report. "
                "If a new child investigation is needed, open it with a new operation_key and allocate api_calls "
                "from the remaining budget."
            )
        tx.execute(
            "UPDATE v62_modules SET receipt_json=? WHERE module_instance_id=?", (store._j(answer), instance)
        )
        open_event_id = store.append_event(
            tx,
            run_id=rid,
            kind="v62.module.opened",
            actor=ident["thread_id"],
            subject_kind="module",
            subject_id=instance,
            payload=answer,
            evidence_level="EXECUTION_OBSERVED",
        )
        from . import fault_triage
        fault_triage.resolve_incidents_on_success(
            tx,
            rid,
            action_keys=("gx_open_module",),
            event_id=open_event_id,
            scope=parent["scope"],
            branch_id=parent_mod["branch_id"] if parent_mod is not None else None,
        )
        return answer


def open_module(conn, **native):
    return commit_open(conn, prepare_open(conn, **native))


def _end(tx, row, status, reason):
    from . import module_hierarchy, v62_budget, v62_reports, v621_policy

    if row["status"] != "OPEN":
        return False
    instance, rid = row["module_instance_id"], row["run_id"]
    # Cascade to open descendants FIRST (bottom-up) so child budgets release back into this module cleanly.
    for child in module_hierarchy.all_descendants(tx, rid, instance):
        if child["status"] == "OPEN":
            _end(tx, child, status, f"Parent module {instance} ended ({status}): {reason}")
    tx.execute("UPDATE v62_modules SET status=? WHERE module_instance_id=?", (status, instance))
    from . import module_guidance
    module_guidance.cancel_open_for_module(tx, instance)
    task = _task(tx, row)
    if task and task["status"] in v6_goal.ACTIVE_TASKS:
        v6_goal.cancel_decision(tx, rid, task["task_id"], reason=reason)
    # The original Job owner reconciles any accepted external execution and its cost.
    tx.execute(
        "UPDATE v6_nodes SET status='CANCEL_REQUESTED' WHERE run_id=? AND branch_id=? "
        "AND status IN ('PENDING','RUNNING')",
        (rid, row["branch_id"]),
    )
    parent_mid = module_hierarchy.parent_of(tx, instance)
    is_l2 = parent_mid is not None
    ev_id = store.append_event(
        tx,
        run_id=rid,
        kind="v62.module.invalidated" if status == "STALE" else "v62.module.cancelled",
        actor=OWNER,
        subject_kind="module",
        subject_id=instance,
        prev_state="OPEN",
        new_state=status,
        reason=reason,
        payload={
            "module_instance_id": instance,
            "scope": f"module:{parent_mid}" if is_l2 else "run",
            "module_scope": row["scope"],
            **({"parent_module_instance_id": parent_mid} if is_l2 else {}),
            **({"goal_version": row["goal_version"]} if v621_policy.enabled(tx, rid) else {}),
            "reason": reason,
        },
    )
    if is_l2:
        module_hierarchy.record_child_wake(
            tx,
            run_id=rid,
            parent_module_instance_id=parent_mid,
            child_module_instance_id=instance,
            child_status=status,
            report_ref=None,
            event_id=ev_id,
            has_counterevidence=False,
        )
        store.append_event(
            tx,
            run_id=rid,
            kind=module_hierarchy.EVENT_CHILD_ENDED,
            actor=OWNER,
            subject_kind="module",
            subject_id=parent_mid,
            payload={
                "parent_module_instance_id": parent_mid,
                "child_module_instance_id": instance,
                "child_status": status,
                "reason": reason,
            },
            evidence_level="EXECUTION_OBSERVED",
        )
    else:
        for cwake in module_hierarchy.child_wakes_for_parent(tx, rid, instance):
            if (
                int(cwake.get("has_counterevidence") or 0) == 1
                and int(cwake.get("counterevidence_escalated_to_run") or 0) == 0
                and cwake.get("report_ref")
            ):
                cmid = cwake["child_module_instance_id"]
                cmod = tx.execute(
                    "SELECT * FROM v62_modules WHERE run_id=? AND module_instance_id=?",
                    (rid, cmid),
                ).fetchone()
                crep = tx.execute(
                    "SELECT receipt_json FROM v62_module_reports WHERE run_id=? AND module_instance_id=?",
                    (rid, cmid),
                ).fetchone()
                if cmod is not None and crep is not None:
                    v62_reports._wake(
                        tx, cmod, "module:" + cmid, "counterevidence_from_consultation", [json.loads(crep["receipt_json"])]
                    )
                    tx.execute(
                        "UPDATE p0_module_child_wakes SET counterevidence_escalated_to_run=1 "
                        "WHERE run_id=? AND parent_module_instance_id=? AND child_module_instance_id=?",
                        (rid, instance, cmid),
                    )
        v62_reports.release_round(tx, row)
    v62_budget.close_if_settled(tx, row["budget_ref"])
    return True


def cancel_for_graph(conn, run_id, branch_id=None, *, reason):
    if not conn.in_transaction:
        raise RuntimeError("Graph withdrawal and module withdrawal share a transaction")
    rows = conn.execute(
        "SELECT * FROM v62_modules WHERE run_id=? AND status='OPEN' " "AND (? IS NULL OR branch_id=?)",
        (run_id, branch_id, branch_id),
    ).fetchall()
    for row in rows:
        _end(conn, row, "CANCELLED", reason)


def cancel_module(conn, *, run_id, task_id, lease_id, thread_id, turn_id, call_id, payload):
    from . import module_hierarchy

    if not isinstance(payload, dict) or set(payload) != {"module_instance_id", "operation_key", "reason"}:
        raise SchemaInvalid("Module cancellation needs its instance, reason and operation key")
    _strings(payload, list(payload))
    ident = dict(run_id=run_id, task_id=task_id, lease_id=lease_id, thread_id=thread_id, turn_id=turn_id)
    key = "v62.cancel:" + ids.sha256_of_obj([run_id, payload["operation_key"]])
    with store.transaction(conn, transaction_owner=OWNER, operation="cancel_module", run_id=run_id) as tx:
        _, _, caller_mod, _ = _delegation_parent(tx, ident, allow_l1=True)
        record = store.begin_idempotent(tx, key, run_id, payload)
        if record.replay:
            return record.response
        row = _module(tx, run_id, "module:" + payload["module_instance_id"])
        if caller_mod is not None:
            target_parent = module_hierarchy.parent_of(tx, row["module_instance_id"])
            if target_parent != caller_mod["module_instance_id"]:
                raise ScopeDenied(
                    "A stage sub-Lead (L1) may only cancel its own direct consultation workers",
                    details={
                        "reason": "cancel_out_of_scope",
                        "caller_module_instance_id": caller_mod["module_instance_id"],
                        "target_module_instance_id": row["module_instance_id"],
                    },
                )
        if not _end(tx, row, "CANCELLED", payload["reason"]):
            raise ScopeDenied("Only an open module can be cancelled")
        receipt = {
            **payload,
            "scope": row["scope"],
            "run_id": run_id,
            "status": "CANCELLED",
            "thread_id": thread_id,
            "turn_id": turn_id,
            "call_id": call_id,
            "task_id": task_id,
            "lease_id": lease_id,
        }
        store.complete_idempotent(tx, key, receipt)
        return receipt


def _progress(conn, row):
    from . import v62_budget, v62_reports

    rid, scope = row["run_id"], row["scope"]
    try:
        require_active(conn, rid, scope)
    except (StaleRevision, ScopeDenied):
        with store.transaction(
            conn, transaction_owner=OWNER, operation="reconcile_module_grant", run_id=rid
        ) as tx:
            try:
                require_active(tx, rid, scope)
            except StaleRevision as confirmed:
                return _end(tx, _module(tx, rid, scope), "STALE", str(confirmed))
            except ScopeDenied:
                return False
    if research_dialogue.blocked(conn, rid, scope=scope):
        return False
    from . import module_guidance
    if module_guidance.has_open_request(conn, row["module_instance_id"]):
        return False
    task = _task(conn, row)
    reason = v62_budget.exhausted(conn, row) or v62_reports.exhausted_report_repairs(conn, task)
    if not reason and task and task["status"] in v6_goal.ACTIVE_TASKS:
        return False
    from . import module_hierarchy
    has_inflight_work = (
        any(n["status"] not in v6_jobs.NODE_TERMINAL for n in _nodes(conn, row))
        or bool(module_hierarchy.open_children(conn, rid, row["module_instance_id"]))
    )
    if not reason and has_inflight_work and not _pending_input(conn, row, task):
        return False
    if not reason and worker_slot_exhausted(conn, row, task):
        reason = "module worker task allowance exhausted"
    nodes = _nodes(conn, row)
    try:
        if reason:
            return bool(v62_reports.partial(conn, row, reason))
        proofs = _verified_jobs(conn, row, nodes)
    except (StaleRevision, SchemaInvalid, ArtifactHashMismatch) as exc:
        with store.transaction(
            conn, transaction_owner=OWNER, operation="mark_module_evidence_stale", run_id=rid
        ) as tx:
            return _end(tx, _module(tx, rid, scope), "STALE", str(exc))
    with store.transaction(conn, transaction_owner=OWNER, operation="continue_module", run_id=rid) as tx:
        current = _module(tx, rid, scope)
        if current["status"] != "OPEN":
            return False
        try:
            require_active(tx, rid, scope)
        except StaleRevision as exc:
            return _end(tx, current, "STALE", str(exc))
        return bool(
            _new_task(
                tx, current, previous=task["task_id"] if task else None, verified_nodes=nodes, proofs=proofs
            )
        )


def advance(conn, run_id):
    """Reconcile admitted work before funding a fresh short decision or a model-free handback."""
    from . import v62_budget, v62_reports

    changed = False
    rows = conn.execute(
        """SELECT m.* FROM v62_modules m JOIN runs r USING(run_id)
                           WHERE m.run_id=? AND m.status='OPEN' AND r.status='ACTIVE' ORDER BY m.rowid""",
        (run_id,),
    ).fetchall()
    for row in rows:
        changed = _progress(conn, row) or changed
    changed = v62_reports.reconcile_rounds(conn, run_id) or changed
    return v62_budget.release_finished(conn, run_id) or changed


def submit_report(conn, **native):
    from .v62_reports import submit_report

    return submit_report(conn, **native)


def report_projection(conn, run_id, **limits):
    from .v62_reports import report_projection

    return report_projection(conn, run_id, **limits)
