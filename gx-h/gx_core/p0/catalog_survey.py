"""Link the Run Lead's lightweight catalog survey to the scientific state it considered."""
from functools import lru_cache
import hashlib
import json

from .. import config
from ..domain import ids
from ..errors import SchemaInvalid
from ..persistence import store
from . import catalog_resources, harness_policy
from .capability_views import DISCOVERY_POLICY as POLICY

INVENTORY = "research.catalog.updated"
UPDATES = frozenset({
    INVENTORY, "v6.intent.changed", "v6.observation.added", "v6.node.settled",
    "v621.material.assigned", "research.pi.feedback", "research.pi.answered",
    "v62.module.wake", "v62.module.invalidated", "v62.round.settled", "v62.source.extracted",
    "v62.source.reviewed", "v62.claim.reassessed", "research.capabilities.changed",
})
INSTRUCTION = ("Before deciding, survey this research state with gx_query_catalog(kind=all), unless catalog_discovery already includes a survey_event. "
               "Use the current scientific question, available inputs and outputs you need. "
               "You may investigate background in the same turn and search again whenever useful. "
               "An empty survey permits any authorized next action, including investigating a gap.")

OPENING_INSTRUCTION = ("Take one overview with gx_query_catalog(kind=all) before your first decision. "
                       "An empty overview is sufficient. After opening_survey_event, choose freely whether "
                       "to search again or act directly on new evidence. Use the question, available inputs "
                       "and outputs needed for any subsequent searches. When a new question calls for a "
                       "method, search for applicable Skills, databases, methods and recipes before designing "
                       "an equivalent procedure. Inspect the exact card's scope, inputs, output_names, limitations "
                       "and available prior results. Bind an existing recipe or method when it fits. A knowledge_only "
                       "Skill guides interpretation. Cite its exact card's source_ref when it informs a decision. "
                       "A reference_only entry supplies background. If a needed output "
                       "is missing, identify the gap, then adapt a supported method or request the specific capability.")


def _opening_event(conn, rid):
    row = conn.execute("SELECT event_id FROM events WHERE run_id=? AND kind='research.catalog.surveyed' "
                       "AND subject_kind='catalog_survey' ORDER BY event_id LIMIT 1", (rid,)).fetchone()
    return row[0] if row else None


@lru_cache(maxsize=16)
def _digest(path, stat_key):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def inventory(conn):
    pins = []
    for name in ("workflow_packages.json", "shipped.json"):
        path = config.CONFIG_DIR / name
        stat = path.stat()
        pins.append(_digest(path, (stat.st_dev, stat.st_ino, stat.st_mtime_ns, stat.st_size)))
    for name in catalog_resources.REFERENCE_FILES:
        digest, _, _ = catalog_resources.reference_index(name)
        # Preserve the earlier survey identity in deployments without the optional inventory.
        if digest is not None or name == "research_asset_cards.json":
            pins.append(digest)
    # Recipes are immutable and append-only; new publications change the available choices.
    recipe = conn.execute("SELECT rowid,digest FROM v6_saved_recipes ORDER BY rowid DESC LIMIT 1").fetchone()
    from . import recipe_archive
    incoming = recipe_archive.last_import(conn)
    if incoming:
        pins.append(["imported_recipe", incoming[0]])
    return ids.sha256_of_obj([*pins, list(recipe) if recipe else None])


def _last_inventory(conn, rid):
    row = conn.execute("SELECT json_extract(payload_json,'$.digest') FROM events "
                       "WHERE subject_kind='research_catalog_inventory' AND subject_id=? "
                       "ORDER BY event_id DESC LIMIT 1", (rid,)).fetchone()
    return row[0] if row else None


def inventory_changed(conn, rid):
    return inventory(conn) != _last_inventory(conn, rid)


def sync_inventory(conn, rid, *, refresh_waits=False):
    from . import capability_views, capability_wait
    current = inventory(conn)
    previous = _last_inventory(conn, rid)
    if current == previous and not refresh_waits:
        return None
    pins = capability_views.new_pins(conn, rid)
    # Prepare deployment bytes outside the writer. Record the inventory and its associated
    # wake atomically so a cold driver cannot mistake a partial refresh for a completed one.
    if capability_wait.pending(conn, rid):
        from . import catalog_index
        catalog_index.installed_methods()
    with store.transaction(conn, transaction_owner="ScientificLead", operation="catalog_update", run_id=rid):
        if not conn.execute("SELECT 1 FROM v6_goals WHERE run_id=? AND status='OPEN'", (rid,)).fetchone():
            return {"run_id": rid, "woken": []}
        capability_views.save_pins(conn, rid, pins)
        if current != previous and _last_inventory(conn, rid) == previous:
            store.append_event(conn, kind=INVENTORY, actor="GX", run_id=rid,
                               subject_kind="research_catalog_inventory", subject_id=rid,
                               payload={"digest": current, "previous_digest": previous})
        return capability_wait.refresh(conn, rid)


def receipt(conn, state_key):
    row = conn.execute("SELECT event_id,payload_json FROM events WHERE subject_kind='catalog_survey' "
                       "AND subject_id=? ORDER BY event_id LIMIT 1", (state_key,)).fetchone()
    return {**json.loads(row[1]), "event_id": row[0]} if row else None


def _native_answer(conn, pointer):
    row = conn.execute("SELECT result_json FROM p0_root_calls WHERE thread_id=? AND call_id=?",
                       (pointer["thread_id"], pointer["call_id"])).fetchone()
    return json.loads(row[0]) if row else None


def _candidates(answer):
    return [{key: item[key] for key in ("reference", "kind", "provider", "status") if key in item}
            for item in answer.get("items", ())[:5]]


def describe(conn, brief, prior, observed_inputs, *, catalog_sources=None):
    changed = [row for row in brief["trigger"]["changes"] if row["event"] in UPDATES]
    cursor = changed[-1]["event_id"] if changed else (prior["survey_cursor"] if prior else 0)
    key = ids.sha256_of_obj([POLICY, brief["run_id"], brief["goal_version"], cursor])
    question = brief["goal"]
    feedback = [item for item in brief.get("pi_dialogue", ()) if item["kind"] in ("feedback", "answer")]
    available = {}
    for material in brief["materials"]:
        if ref := material.get("artifact_ref"):
            available[ref] = {k: material[k] for k in ("name", "role", "artifact_ref", "object_type") if k in material}
    for node in brief["nodes"]:
        if ref := node.get("result_ref"):
            available[ref] = {"artifact_ref": ref, "node_id": node["node_id"]}
            for port in node.get("outputs", ()):
                ref = port["artifact_ref"]
                available[ref] = {"artifact_ref": ref, "node_id": node["node_id"], "name": port["output_name"]}
    for ref, source in observed_inputs.items():
        available.setdefault(ref, {"artifact_ref": ref, "role": "observation", "source_id": source})
    for obs in brief["observations"]:
        if ref := obs.get("artifact_ref"):
            available.setdefault(ref, {"artifact_ref": ref, "role": obs["event"]})
    for ref, role in (catalog_sources or {}).items():
        available.setdefault(ref, {"artifact_ref": ref, "role": role})
    vis_refs = set(brief.get("evidence_refs") or ())
    if vis_refs and conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='p0_derived_transforms'").fetchone():
        for trow in conn.execute(
            "SELECT artifact_ref, output_filename, media_type FROM p0_derived_transforms WHERE run_id=? ORDER BY rowid ASC",
            (brief["run_id"],),
        ):
            tref = trow["artifact_ref"]
            if tref in vis_refs and tref not in available:
                available[tref] = {"artifact_ref": tref, "role": "derived_transform",
                                   "name": trow["output_filename"], "kind": "derived_transform",
                                   "media_type": trow["media_type"]}
    messages = {}
    for report in brief.get("module_report_index", ()):
        if ref := report.get("report_ref"):
            available[ref] = {"artifact_ref": ref, "role": "released_module_report"}
            message = report.get("researcher_message")
            if message and message["author_kind"] == "MODULE":
                messages[ref] = {"report_ref": ref, **message}
    from ..artifacts.service import attach_authorized_object_types
    available_inputs = attach_authorized_object_types(conn, brief["run_id"], list(available.values()))
    gaps = brief.get("research_progress", {}).get("open_gaps", ())
    requirements = list(dict.fromkeys(value for gap in gaps
                        for value in ((gap.get("criterion") or {}).get("output_name"), gap["question"])
                        if value))
    if not requirements:
        requirements = [question]
    result = {"state_key": key, "through_event": cursor, "trigger_events": [r["event_id"] for r in changed],
              "question": question, "available_inputs": available_inputs, "required_outputs": requirements}
    states = {o["event_id"]: o for o in brief.get("observations", ()) if "event_id" in o}
    result["updates"] = [{k: value for k, value in {
        "event": row["event"], "subject_ref": row["subject_ref"],
        "status": states.get(row["event_id"], {}).get("status"),
        "report_refs": row.get("report_refs"),
        "researcher_messages": [messages[ref] for ref in row.get("report_refs", ()) if ref in messages],
    }.items() if value} for row in changed]
    if feedback:
        latest = max(feedback, key=lambda i: i.get("answer_event_id") or i.get("event_id", 0))
        result["pi_update"] = latest.get("answer") or latest.get("text")
    if harness_policy.enabled(brief) and (opening := _opening_event(conn, brief["run_id"])):
        result["opening_survey_event"] = opening
    existing = receipt(conn, key)
    if existing:
        result.update(survey_event=existing["event_id"], surveyed_query=existing["arguments"],
                      surveyed_total=existing["total"])
        if "first_candidates" in existing:
            result["surveyed_candidates"] = existing["first_candidates"]
        else:
            # Early survey receipts pointed to the native answer without embedding a card preview.
            original = _native_answer(conn, existing)
            if original is None:
                result["surveyed_details_unavailable"] = True
            else:
                result["surveyed_candidates"] = _candidates(original)
    return result


def required(conn, brief):
    survey = brief.get("catalog_discovery")
    if not survey:
        return
    from . import pi_method_scope
    if pi_method_scope.is_working_plan_policy(conn, brief["run_id"]):
        return
    opening_only = harness_policy.enabled(brief)
    done = _opening_event(conn, brief["run_id"]) if opening_only else receipt(conn, survey["state_key"])
    if not done:
        raise SchemaInvalid(OPENING_INSTRUCTION if opening_only else INSTRUCTION,
                            details={"reason": "CATALOG_SURVEY_REQUIRED", "field": "catalog_discovery",
                                     "state_key": survey["state_key"]})


def _query_includes_dynamic_recipes(raw_kind):
    if raw_kind in ("all", "recipe"):
        return True
    if raw_kind in ("method", "skill", "module", "research", "database"):
        return False
    from . import catalog_taxonomy
    return catalog_taxonomy.normalize_view(raw_kind) is not None


def lead_query(conn, packet, arguments, identity, query):
    survey = packet.get("catalog_discovery")
    if not survey or arguments.get("reference"):
        return query(arguments)
    # A method selected during this turn immediately changes the choice shown to the same caller.
    revision, = conn.execute("SELECT max(event_id) FROM events WHERE run_id=? AND kind IN ('research.capabilities.changed','research.capability.option_pinned','research.pi.method_scope','research.working_plan.updated','research.skill.proposed')",
                             (identity["run_id"],)).fetchone()
    task_row = conn.execute("SELECT context_ref FROM v6_decision_tasks WHERE task_id=?",
                            (identity["task_id"],)).fetchone()
    context_ref = task_row["context_ref"] if task_row else None
    request = {"kind": "all", "offset": 0, "limit": 15, **arguments}
    current_inv = inventory(conn)
    dynamic_recipes = _query_includes_dynamic_recipes(request.get("kind", "all"))
    key_parts = [survey["state_key"], current_inv, revision, request]
    if dynamic_recipes:
        from . import v6_recipes
        snap_seq = packet.get("snapshot_head_seq")
        if type(snap_seq) is not int and context_ref:
            snap_row = conn.execute(
                "SELECT json_extract(snapshot_json,'$.snapshot_head_seq') "
                "FROM research_contexts WHERE context_ref=?",
                (context_ref,),
            ).fetchone()
            if snap_row and type(snap_row[0]) is int:
                snap_seq = snap_row[0]
        # Same-context reuse within one frozen Lead decision turn is intentional (matches
        # research_contexts' frozen-turn invariant). Across contexts, snapshot watermarks, or
        # candidate projection versions, cache_key changes so dynamic recipes recompute cleanly.
        key_parts.extend([context_ref, snap_seq, v6_recipes.CANDIDATE_PROJECTION_VERSION])
    cache_key = "catalog.query:" + ids.sha256_of_obj(key_parts)
    record = store.begin_idempotent(conn, cache_key, "catalog.query", request)
    if record.replay and (original := _native_answer(conn, record.response)) is not None:
        return original
    overview = request["kind"] == "all" and request["offset"] == 0
    saved = receipt(conn, survey["state_key"]) if overview else None
    if saved and "semantic_key" not in saved and saved["event_id"] >= (revision or 0):
        latest_change, = conn.execute("SELECT max(event_id) FROM events WHERE "
                                      "subject_kind='research_catalog_inventory' AND subject_id=?",
                                      (identity["run_id"],)).fetchone()
        previous = {"kind": "all", "offset": 0, "limit": 15, **saved["arguments"]}
        same_context = not dynamic_recipes or (context_ref is not None and saved.get("context_ref") == context_ref)
        synced_inv = _last_inventory(conn, identity["run_id"])
        inventory_current = synced_inv is None or synced_inv == current_inv
        if same_context and inventory_current and previous == request and saved["event_id"] >= (latest_change or 0):
            original = _native_answer(conn, saved)
            if original is not None:
                store.complete_idempotent(conn, cache_key, {k: saved[k] for k in ("thread_id", "call_id")})
                return original

    result = query(arguments)
    if overview and not saved:
        # The context event, semantic query key and exact native response share the same GX transaction.
        event = store.append_event(conn, kind="research.catalog.surveyed", actor=identity["thread_id"],
                                   run_id=identity["run_id"], subject_kind="catalog_survey", subject_id=survey["state_key"],
                                   payload={"context_ref": context_ref, "through_event": survey["through_event"],
                                            "trigger_events": survey["trigger_events"], "arguments": arguments,
                                            "thread_id": identity["thread_id"], "turn_id": identity["turn_id"],
                                            "call_id": identity["call_id"], "total": result.get("total", 0),
                                            "first_candidates": _candidates(result), "semantic_key": cache_key})
        result = {**result, "survey_event": event}
    store.complete_idempotent(conn, cache_key, {"thread_id": identity["thread_id"], "call_id": identity["call_id"]})
    return result
