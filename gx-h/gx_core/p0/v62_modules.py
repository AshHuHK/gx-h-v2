"""Durable research modules use many ordinary, immutable Goal decision tasks."""

import json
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
    from . import python_transform, v621_assignment
    grant = json.loads(row["grant_json"])
    refs = list(grant["input_refs"])
    refs.extend(grant.get("guidance_attachment_refs", ()))
    refs.extend(m["artifact_ref"] for m in v621_assignment.for_module(conn, row))
    refs.extend(python_transform.scope_refs(conn, row["run_id"], row["scope"]))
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
    from . import manifest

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
    live_intent = dict(snapshot["intent"]) if isinstance(snapshot.get("intent"), dict) else {}
    for item_id, item in p0_intent.active_items(conn, row["run_id"]).items():
        live_intent[item_id] = {
            "item_type": item["item_type"],
            "version": item["version"],
            "value": item["value"],
        }
    brief_dict = {
        **({"harness_policy": marker} if modern else {}),
        **({"subscribed_topics": subscriptions} if subscriptions else {}),
        **({"pi_dialogue": dialogue} if dialogue else {}),
        **({"guidance_history": guidance_history} if guidance_history else {}),
        **({"latest_guidance_reply": latest_guidance_reply} if latest_guidance_reply else {}),
        **({"predecessor_handoff": predecessor_handoff} if predecessor_handoff else {}),
        **({"fault_triage_context": triage_ctx} if triage_ctx else {}),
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
    from . import harness_policy, research_topics
    if not task or not harness_policy.active(conn,row["run_id"]):
        return False
    cursor = conn.execute("SELECT event_cursor FROM research_contexts WHERE context_ref=?",
                          (task["context_ref"],)).fetchone()
    if not cursor:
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
    if any(n["status"] not in v6_jobs.NODE_TERMINAL for n in nodes) and not _pending_input(tx, row, current):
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
            tx, rid, row["module_instance_id"], expected_pool_id=seat_spec.get("pool_id") if seat_spec else None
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


def _lead(conn, identity):
    _, task, goal, _ = v6_decisions.authority(conn, **identity)
    if task["scope"] != "run":
        raise ScopeDenied("A Run Lead decision is required to manage delegated modules")
    return task, goal


def _open_authority(conn, identity, key, digest):
    """Only the acknowledged parent may replay its call after its assignment ends."""
    row = conn.execute(
        "SELECT request_sha256,receipt_json FROM v62_modules WHERE run_id=? AND open_key=?",
        (identity["run_id"], key),
    ).fetchone()
    receipt = json.loads(row["receipt_json"]) if row else None
    original = receipt is not None and all(
        receipt[field] == identity[name] for field, name in (
            ("parent_task_id", "task_id"), ("parent_lease_id", "lease_id"),
            ("thread_id", "thread_id"), ("turn_id", "turn_id")
        )
    )
    task, goal = (None, None) if original else _lead(conn, identity)
    if row and row["request_sha256"] != digest:
        raise IdempotencyConflict("Module operation key was already used with different content")
    return receipt, task, goal


def delegation_options(conn, run_id, declaration):
    """Intersect the template's research methods with frozen site/PI choices and current bans."""
    from . import capability_views, catalog_index, harness_policy, intent, python_transform, v62_catalog, v62_native

    tools = list(declaration["tools"])
    if "gx_read_artifact" in tools and "gx_read_source" not in tools:
        tools.append("gx_read_source")
    if (v62_native.SKILL_READERS.issubset(tools) and v62_native.PROPOSE_SKILL not in tools
            and harness_policy.current(conn, run_id)):
        tools.append(v62_native.PROPOSE_SKILL)
    if (harness_policy.active(conn, run_id) and "gx_decide_revision" in tools
            and python_transform.TOOL_NAME not in tools):
        tools.append(python_transform.TOOL_NAME)
    if harness_policy.active(conn, run_id) and "gx_submit_module_report" in tools:
        from . import module_guidance
        if module_guidance.REQUEST_TOOL not in tools:
            tools.append(module_guidance.REQUEST_TOOL)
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
    if choices and "gx_select_capability" not in tools:
        tools.append("gx_select_capability")
    return tools, choices


_RESERVE_LEAD_API_CALLS = 2
_RESERVE_LEAD_WORKER_TASKS = 1
_DEFAULT_MINIMAL_MAX_API_CALLS = 6
_DEFAULT_MINIMAL_MAX_WORKER_TASKS = 4


def _derive_minimal_open_fields(conn, run_id, ident, raw_payload, *, autonomous):
    """Expand minimalist 3-field `{question, expected_output, input_refs}` (with optional overrides)
    while preserving full legacy 9-field calls, explicit zero quotas, and PI restrictions."""
    from . import budget_pool, v62_budget, v62_catalog, v621_goal_scope

    is_minimal = "question" in raw_payload or "expected_output" in raw_payload
    if not is_minimal:
        return dict(raw_payload), None, None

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

    # Verify Run Lead authority first so we have goal_version and task_id for deterministic key & budget derivation.
    task, goal = _lead(conn, ident)
    inputs_doc = v62_catalog._inputs(conn, run_id)
    catalog = inputs_doc.get("research_catalog") or {}
    policy = v62_catalog.policy(conn, run_id)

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

    if "round" not in payload:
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

    if "capabilities" not in payload:
        payload["capabilities"] = []
    caps = _list(payload["capabilities"], "capabilities")

    # Build deterministic caller fingerprint STRICTLY from caller-supplied fields (excluding mutable budget headroom)
    # so retrying the exact same 3-field call NEVER conflicts after the first call reserves budget!
    explicit_sub_budget = payload.get("sub_budget")
    caller_static = {
        "module_id": payload["module_id"],
        "module_version": payload["module_version"],
        "focus": payload["focus"],
        "expected_delivery": payload["expected_delivery"],
        "round": payload["round"],
        "input_refs": sorted(refs),
        "capabilities": sorted(caps),
        **({k: payload[k] for k in ("seat_category", "researcher", "communication", "route_intent",
                                    "predecessor_module_instance_id", "method_choices", "tools",
                                    "wake_on", "target_claim_refs", "budget_estimates") if k in payload}),
        **({"explicit_sub_budget": explicit_sub_budget} if explicit_sub_budget is not None else {}),
    }
    caller_sha = ids.sha256_of_obj(caller_static)
    if "operation_key" not in payload:
        payload["operation_key"] = "auto-mod-" + ids.sha256_of_obj(
            [run_id, goal["goal_version"], task["task_id"], caller_sha]
        )[:24]

    # Check idempotent replay BEFORE inspecting mutable root budget headroom!
    existing = conn.execute(
        "SELECT request_sha256, receipt_json FROM v62_modules WHERE run_id=? AND open_key=?",
        (run_id, payload["operation_key"]),
    ).fetchone()
    if existing is not None:
        prior_receipt = json.loads(existing["receipt_json"])
        if prior_receipt.get("auto_minimal_caller_sha256") == caller_sha:
            return payload, prior_receipt, caller_sha

    # Check parallel limit early with actionable guidance
    version = v621_goal_scope.active(conn, run_id)
    open_count = int(
        conn.execute(
            "SELECT count(*) FROM v62_modules WHERE run_id=? AND status='OPEN' AND (? IS NULL OR goal_version=?)",
            (run_id, version, version),
        ).fetchone()[0]
    )
    if not policy["max_parallel"] or open_count >= policy["max_parallel"]:
        raise BudgetExceeded(
            f"Maximum concurrent delegated module limit reached ({open_count}/{policy['max_parallel']}). "
            "Wait for an open module to report, cancel an unneeded module, or run simple work directly via add_node.",
            details={
                "reason": "insufficient_delegation_parallel_slots",
                "open_modules": open_count,
                "max_parallel": policy["max_parallel"],
                "suggested_actions": [
                    "Run simple computation directly via add_node on the Run Lead.",
                    "Wait for an open module report or close with current evidence.",
                ],
            },
        )

    # Derive working sub_budget from remaining unallocated root headroom while reserving Lead closeout headroom.
    if explicit_sub_budget is None:
        parent = budgets.budget_for(conn, run_id=run_id)
        promises = v62_budget._branch_promises(conn, run_id)
        probe = {"api_calls": 1, "worker_tasks": 1}
        room, _ = v62_budget._unallocated(conn, run_id, parent, probe)
        avail_api = max(0, int(room.get("api_calls", 0) - promises.get("api_calls", 0)))
        avail_tasks = max(0, int(room.get("worker_tasks", 0) - promises.get("worker_tasks", 0)))
        usable_api = avail_api - _RESERVE_LEAD_API_CALLS
        usable_tasks = avail_tasks - _RESERVE_LEAD_WORKER_TASKS
        if usable_api < 1 or usable_tasks < 1:
            raise BudgetExceeded(
                f"Insufficient unallocated Run budget to open a working delegated module while preserving "
                f"Run Lead closeout headroom (available api_calls={avail_api}, reserve={_RESERVE_LEAD_API_CALLS}; "
                f"available worker_tasks={avail_tasks}, reserve={_RESERVE_LEAD_WORKER_TASKS}). "
                "Run simple work directly via add_node as Run Lead, close with current evidence, "
                "or pass an explicit sub_budget.",
                details={
                    "reason": "insufficient_delegation_budget",
                    "available": {"api_calls": avail_api, "worker_tasks": avail_tasks},
                    "reserved_for_lead_closeout": {
                        "api_calls": _RESERVE_LEAD_API_CALLS,
                        "worker_tasks": _RESERVE_LEAD_WORKER_TASKS,
                    },
                    "usable_for_module": {
                        "api_calls": max(0, usable_api),
                        "worker_tasks": max(0, usable_tasks),
                    },
                    "suggested_actions": [
                        "Execute directly via add_node or read sources on the Run Lead without opening a module.",
                        "Close the run with gx_close_run if existing evidence is sufficient.",
                        "Request additional api_calls/worker_tasks from the PI or specify an explicit sub_budget.",
                    ],
                },
            )
        alloc_api = min(_DEFAULT_MINIMAL_MAX_API_CALLS, usable_api // 2 if usable_api >= 4 else usable_api)
        alloc_api = max(1, alloc_api)
        alloc_tasks = min(
            _DEFAULT_MINIMAL_MAX_WORKER_TASKS,
            usable_tasks // 2 if usable_tasks >= 4 else usable_tasks,
            alloc_api,
        )
        alloc_tasks = max(1, alloc_tasks)
        derived_budget = {"api_calls": alloc_api, "worker_tasks": alloc_tasks}
        # In runs without root budget_pool, also share bounded CPU/job headroom when non-zero & safe
        if not budget_pool.enabled(conn, run_id):
            avail_jobs = max(0, int(room.get("job_submissions", 0) - promises.get("job_submissions", 0)))
            avail_cpu = max(0, int(room.get("cpu_seconds", 0) - promises.get("cpu_seconds", 0)))
            if avail_jobs >= 2:
                derived_budget["job_submissions"] = min(4, max(1, (avail_jobs - 1) // 2 or 1))
            if avail_cpu >= 120:
                derived_budget["cpu_seconds"] = min(300, max(60, (avail_cpu - 60) // 2 or 60))
        payload["sub_budget"] = derived_budget

    return payload, None, caller_sha


def prepare_open(conn, *, run_id, task_id, lease_id, thread_id, turn_id, call_id, payload):
    from . import v62_catalog, v62_rounds

    if conn.in_transaction:
        raise RuntimeError("Prepare module inputs and provider declaration before acquiring the writer")
    from . import harness_policy
    autonomous = harness_policy.active(conn, run_id)
    extra = (
        {"researcher", "method_choices", "communication", "route_intent", "budget_estimates",
         "predecessor_module_instance_id", "deliverable_stage"}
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
    payload, minimal_replay, minimal_caller_sha = _derive_minimal_open_fields(
        conn, run_id, ident, payload, autonomous=autonomous
    )
    if minimal_replay is not None:
        return minimal_replay
    if not required <= payload.keys():
        raise SchemaInvalid("Invalid fields for a module delegation")
    _strings(payload, ["module_id", "module_version", "focus", "expected_delivery", "operation_key"])
    _strings(payload, [k for k in ("researcher", "route_intent", "seat_category", "predecessor_module_instance_id", "deliverable_stage") if k in payload])
    if payload.get("communication", "shared") not in ("shared", "isolated"):
        raise SchemaInvalid("communication must be shared or isolated")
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
    prior, task, goal = _open_authority(conn, ident, payload["operation_key"], sha)
    if prior is not None:
        return prior
    exploration = {"route_intent": payload["route_intent"]} if "route_intent" in payload else {}
    v62_rounds.require_exploration(conn, run_id, **exploration)
    policy = v62_catalog.policy(conn, run_id)
    if policy.get("explicit_module_calls") and "api_calls" not in payload["sub_budget"]:
        raise SchemaInvalid(
            "Set sub_budget.api_calls to a positive number of native researcher turns, or explicitly zero "
            "for a GX handback with no researcher turn. Retry gx_open_module in this same turn with the "
            "same operation_key. The module has not opened.",
            details={"reason": "module_call_budget_missing", "field": "sub_budget.api_calls"},
        )
    round_limited = not autonomous or policy.get("explicit_round_limit")
    if not policy["max_parallel"] or (round_limited and payload["round"] > policy["max_rounds"]):
        raise ScopeDenied("This research effort does not grant this module round")
    decl = v62_catalog.resolve(conn, run_id, payload["module_id"], payload["module_version"])
    available_tools = list(decl["tools"])
    local_choices = {}
    if autonomous:
        available_tools, eligible = delegation_options(conn, run_id, decl)
        selected = _list(payload["method_choices"], "method_choices") if "method_choices" in payload else eligible
        if set(selected) - eligible.keys():
            raise ScopeDenied("Requested method choices exceed the site, PI or local role grant")
        local_choices = {cap: eligible[cap] for cap in sorted(selected)}
        if not local_choices and "gx_select_capability" in available_tools:
            available_tools.remove("gx_select_capability")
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
        if autonomous
        else []
    )
    if handoffs:
        lead_visible = set(json.loads(task["visible_refs_json"]))
        for h in handoffs:
            rep = h.get("report_ref")
            if rep and rep in lead_visible and rep not in refs:
                refs.append(rep)
    materials = v62b_handoff.select_materials(conn, task, frozen, refs, decl["input_roles"],
                                             published_only=decl.get("published_inputs_only", False))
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
    grant.update({k: payload[k] for k in ("researcher", "communication", "route_intent", "budget_estimates", "predecessor_module_instance_id", "deliverable_stage") if k in payload})
    grant.setdefault("depth", 1)
    grant.setdefault("module_role", "stage_lead")
    grant.setdefault("parent_scope", "run")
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
    return Opening(
        dict(ident, call_id=call_id),
        json.loads(store._j(payload)),
        sha,
        grant,
        snapshot,
        policy,
        task["context_ref"],
        task["goal_version"],
    )


def commit_open(conn, plan):
    from . import v62_budget, v62_rounds, v621_goal_scope

    if isinstance(plan, dict):
        return plan
    ident = dict(plan.identity)
    call_id = ident.pop("call_id")
    p, rid = plan.payload, ident["run_id"]
    with store.transaction(conn, transaction_owner=OWNER, operation="open_module", run_id=rid) as tx:
        prior, parent, goal = _open_authority(tx, ident, p["operation_key"], plan.request_sha)
        if prior is not None:
            return prior
        exploration = {"route_intent": p["route_intent"]} if "route_intent" in p else {}
        v62_rounds.require_exploration(tx, rid, **exploration)
        if parent["context_ref"] != plan.context_ref:
            raise StaleRevision("The delegating context changed")
        _assert_sources(tx, rid, plan.goal_version, plan.grant, plan.snapshot, opening=True)
        version = v621_goal_scope.active(tx, rid)
        if (
            tx.execute(
                "SELECT count(*) FROM v62_modules WHERE run_id=? AND status='OPEN' "
                "AND (? IS NULL OR goal_version=?)", (rid, version, version)
            ).fetchone()[0]
            >= plan.policy["max_parallel"]
        ):
            raise BudgetExceeded("The maximum concurrent module count was reached")
        from . import harness_policy
        if not harness_policy.active(tx, rid):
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
        account = v62_budget.open_child(tx, rid, instance, p["sub_budget"], ident["thread_id"])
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
            tx, rid, action_keys=("gx_open_module",), event_id=open_event_id
        )
        return answer


def open_module(conn, **native):
    return commit_open(conn, prepare_open(conn, **native))


def _end(tx, row, status, reason):
    from . import v62_budget, v62_reports, v621_policy

    if row["status"] != "OPEN":
        return False
    instance, rid = row["module_instance_id"], row["run_id"]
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
    store.append_event(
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
            "scope": "run",
            "module_scope": row["scope"],
            **({"goal_version": row["goal_version"]} if v621_policy.enabled(tx, rid) else {}),
            "reason": reason,
        },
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
    if not isinstance(payload, dict) or set(payload) != {"module_instance_id", "operation_key", "reason"}:
        raise SchemaInvalid("Module cancellation needs its instance, reason and operation key")
    _strings(payload, list(payload))
    ident = dict(run_id=run_id, task_id=task_id, lease_id=lease_id, thread_id=thread_id, turn_id=turn_id)
    key = "v62.cancel:" + ids.sha256_of_obj([run_id, payload["operation_key"]])
    with store.transaction(conn, transaction_owner=OWNER, operation="cancel_module", run_id=run_id) as tx:
        _lead(tx, ident)
        record = store.begin_idempotent(tx, key, run_id, payload)
        if record.replay:
            return record.response
        row = _module(tx, run_id, "module:" + payload["module_instance_id"])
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
    if (not reason and any(n["status"] not in v6_jobs.NODE_TERMINAL for n in _nodes(conn, row))
            and not _pending_input(conn, row, task)):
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
