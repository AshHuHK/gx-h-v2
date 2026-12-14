"""Multi-round pre-submission cross-brain guidance (needs_guidance <-> gx_reply_module).

Allows an OPEN delegated research module (on any pool, e.g. OAuth Codex or Kimi) to pause
before calling gx_submit_module_report and ask the Run Lead for guidance, direction updates,
or additional materials across arbitrarily many rounds (N >= 1, no hard-coded round cap).

Lifecycle invariants:
- ``gx_request_guidance`` keeps ``v62_modules.status = 'OPEN'``, does NOT close or settle the
  module's budget, releases the active task lease cleanly so the module stops burning turns,
  and emits ``v625.module.needs_guidance`` to wake the Run Lead.
- ``gx_reply_module`` validates Run Lead authority and visibility/Holdout boundaries for any
  ``attachment_refs``, refuses finalized (COMPLETE/PARTIAL/CANCELLED/STALE) modules with an
  explicit hint to open a successor via ``gx_open_module`` citing ``report_ref``, updates
  ``p0_module_guidance`` to ``REPLIED``, emits ``v625.module.guidance_replied``, and creates
  the module's continuation task carrying ``resume_thread_id`` and ``resume_pool_id``.
- When dispatching the continuation task, ``roots.py`` attempts ``thread/resume`` on the
  original ``pool_id`` + ``thread_id`` and records ``continuation_mode = 'resumed_same_thread'``;
  only if the host cannot resume that thread does it fall back on the same ``pool_id`` with
  prior context + reply and explicitly record ``continuation_mode = 'fallback_successor_thread'``
  plus ``fallback_reason``.
- For finalized modules followed up via ``gx_open_module``, ``predecessor_handoff`` extracts
  verified report + guidance summaries and preserves same-pool affinity for zero-amnesia follow-up.
"""
from __future__ import annotations

import json
import sqlite3
from typing import Any

from .. import schema
from ..artifacts import ArtifactService
from ..domain import clock, ids
from ..errors import IdempotencyConflict, SchemaInvalid, ScopeDenied
from ..persistence import store

REQUEST_TOOL = "gx_request_guidance"
REPLY_TOOL = "gx_reply_module"

EVENT_NEEDS_GUIDANCE = "v625.module.needs_guidance"
EVENT_REPLIED = "v625.module.guidance_replied"
EVENT_RESUMED = "v625.module.guidance_resumed"


def _table_exists(conn: sqlite3.Connection) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='p0_module_guidance'"
        ).fetchone()
        is not None
    )


def request_tool_spec() -> dict[str, Any]:
    return {
        "type": "function",
        "name": REQUEST_TOOL,
        "description": (
            "Pause this OPEN module before submitting a final report to ask the Run Lead for guidance, "
            "clarification, route decisions, or additional materials. Keeps the module OPEN with its "
            "budget and conversation intact; supports unlimited guidance rounds before calling "
            "gx_submit_module_report. After calling gx_request_guidance, end this turn so GX can "
            "resume this conversation with Lead's reply."
        ),
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["reason"],
            "properties": {
                "reason": {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": 4000,
                    "description": "Clear description of the blocker, question, or decision needed from Run Lead.",
                },
                "options": {
                    "type": "array",
                    "maxItems": 8,
                    "items": {"type": "string", "minLength": 1, "maxLength": 500},
                    "description": "Optional concrete options for the Run Lead to choose among.",
                },
                "artifact_refs": {
                    "type": "array",
                    "uniqueItems": True,
                    "maxItems": 16,
                    "items": {"type": "string", "minLength": 1},
                    "description": "Optional visible artifact_refs relevant to this guidance request.",
                },
                "operation_key": {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": 128,
                    "description": "Optional idempotency key for this guidance round.",
                },
            },
        },
    }


def reply_tool_spec() -> dict[str, Any]:
    return {
        "type": "function",
        "name": REPLY_TOOL,
        "description": (
            "Reply to an OPEN module that paused with needs_guidance, sending guidance text and optional "
            "visible attachment_refs so GX resumes that module on its existing conversation thread (or a "
            "same-pool fallback thread if unrecoverable). Only replies to OPEN modules awaiting guidance; "
            "for a finalized (COMPLETE/PARTIAL) module, open a successor via gx_open_module citing its report_ref."
        ),
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "required": ["module_instance_id", "message"],
            "properties": {
                "module_instance_id": {
                    "type": "string",
                    "minLength": 1,
                    "description": "The module_instance_id of the OPEN module awaiting guidance.",
                },
                "message": {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": 8000,
                    "description": "Guidance, updated direction, or answer for the waiting module.",
                },
                "attachment_refs": {
                    "type": "array",
                    "uniqueItems": True,
                    "maxItems": 16,
                    "items": {"type": "string", "minLength": 1},
                    "description": "Optional visible artifact_refs to grant and deliver to the waiting module.",
                },
                "operation_key": {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": 128,
                    "description": "Optional idempotency key for this reply.",
                },
            },
        },
    }


def has_open_request(conn: sqlite3.Connection, module_instance_id: str) -> bool:
    if not _table_exists(conn):
        return False
    return (
        conn.execute(
            "SELECT 1 FROM p0_module_guidance WHERE module_instance_id=? AND status='OPEN' LIMIT 1",
            (module_instance_id,),
        ).fetchone()
        is not None
    )


def open_requests(
    conn: sqlite3.Connection,
    run_id: str,
    *,
    through_event: int | None = None,
) -> list[dict[str, Any]]:
    if not _table_exists(conn):
        return []
    sql = (
        "SELECT g.*, m.module_id, m.module_version, m.round, m.focus "
        "FROM p0_module_guidance g JOIN v62_modules m USING(module_instance_id) "
        "WHERE g.run_id=? AND g.status='OPEN' AND m.status='OPEN'"
    )
    params: list[Any] = [run_id]
    if through_event is not None:
        sql += " AND (g.request_event_id IS NULL OR g.request_event_id<=?)"
        params.append(through_event)
    sql += " ORDER BY g.rowid"
    rows = conn.execute(sql, params).fetchall()
    out = []
    for row in rows:
        out.append({
            "guidance_id": row["guidance_id"],
            "module_instance_id": row["module_instance_id"],
            "module_id": row["module_id"],
            "module_version": row["module_version"],
            "scope": row["scope"],
            "round": row["round"],
            "round_index": row["round_index"],
            "focus": row["focus"],
            "reason": row["reason"],
            "options": json.loads(row["options_json"] or "[]"),
            "artifact_refs": json.loads(row["artifact_refs_json"] or "[]"),
            "requester_thread_id": row["requester_thread_id"],
            "requester_pool_id": row["requester_pool_id"],
            "request_event_id": row["request_event_id"],
            "created_at": row["created_at"],
            "reply_tool": REPLY_TOOL,
        })
    return out


def history_for_module(
    conn: sqlite3.Connection,
    run_id: str,
    module_instance_id: str,
) -> list[dict[str, Any]]:
    if not _table_exists(conn):
        return []
    rows = conn.execute(
        "SELECT * FROM p0_module_guidance WHERE run_id=? AND module_instance_id=? ORDER BY round_index, rowid",
        (run_id, module_instance_id),
    ).fetchall()
    history = []
    for row in rows:
        item = {
            "guidance_id": row["guidance_id"],
            "round_index": row["round_index"],
            "status": row["status"],
            "reason": row["reason"],
            "options": json.loads(row["options_json"] or "[]"),
            "artifact_refs": json.loads(row["artifact_refs_json"] or "[]"),
            "requester_thread_id": row["requester_thread_id"],
            "requester_pool_id": row["requester_pool_id"],
            "created_at": row["created_at"],
        }
        if row["status"] == "REPLIED":
            item["reply"] = {
                "message": row["reply_message"],
                "attachment_refs": json.loads(row["reply_attachments_json"] or "[]"),
                "reply_event_id": row["reply_event_id"],
                "replied_at": row["replied_at"],
            }
            if row["continuation_mode"]:
                item["continuation_mode"] = row["continuation_mode"]
                item["resumed_thread_id"] = row["resumed_thread_id"]
                if row["fallback_reason"]:
                    item["fallback_reason"] = row["fallback_reason"]
        history.append(item)
    return history


def cancel_open_for_module(conn: sqlite3.Connection, module_instance_id: str) -> None:
    if not _table_exists(conn):
        return
    conn.execute(
        "UPDATE p0_module_guidance SET status='CANCELLED' WHERE module_instance_id=? AND status='OPEN'",
        (module_instance_id,),
    )


def _pause_task_for_guidance(conn: sqlite3.Connection, root_row: sqlite3.Row, guidance_id: str, round_index: int) -> None:
    """Cleanly retire only this turn's task lease so the module pauses OPEN without burning turns."""
    task_id = root_row["task_id"]
    task = conn.execute("SELECT status FROM tasks WHERE task_id=?", (task_id,)).fetchone()
    if task is None:
        return
    states = ["SUBMITTED", "VALIDATING", "ACCEPTED"]
    if task["status"] == "CLAIMED":
        states.insert(0, "RUNNING")
    for state in states:
        store.transition(
            conn,
            machine="task",
            subject_id=task_id,
            to_state=state,
            actor="v625.guidance",
            bump=False,
            reason=f"Module paused awaiting Lead guidance (round {round_index})",
            extra_updates={"owner": None, "lease_id": None} if state == "ACCEPTED" else None,
            payload={"guidance_id": guidance_id, "round_index": round_index, "paused_for_guidance": True},
        )
    if root_row["lease_id"]:
        store.release_lease(conn, root_row["lease_id"])


def request_guidance(
    conn: sqlite3.Connection,
    *,
    run_id: str,
    task_id: str,
    lease_id: str,
    thread_id: str,
    turn_id: str,
    call_id: str,
    payload: dict[str, Any],
    root_row: sqlite3.Row | dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Pause an OPEN module and notify Run Lead; runs inside the native receipt transaction."""
    if not conn.in_transaction:
        raise RuntimeError("gx_request_guidance requires the native receipt transaction")
    failures = schema.validate(payload, request_tool_spec()["inputSchema"])
    if failures:
        raise SchemaInvalid("Invalid arguments to gx_request_guidance: " + ", ".join(failures))
    reason = payload["reason"].strip()
    if not reason:
        raise SchemaInvalid("gx_request_guidance reason must be nonempty text")
    options = [opt.strip() for opt in (payload.get("options") or [])]
    if any(not opt for opt in options):
        raise SchemaInvalid("Each option in gx_request_guidance must be nonempty text")
    artifact_refs = list(payload.get("artifact_refs") or [])
    op_key = payload.get("operation_key")
    if op_key is not None and not op_key.strip():
        raise SchemaInvalid("operation_key must be nonempty text")

    from . import pi_materials, recipe_holdout, v6_decisions, v62_modules
    task, module = v6_decisions.module_authority(
        conn, run_id=run_id, task_id=task_id, lease_id=lease_id, thread_id=thread_id, turn_id=turn_id
    )
    mid = module["module_instance_id"]
    grant = json.loads(module["grant_json"])
    if REQUEST_TOOL not in grant.get("tools", ()):
        raise ScopeDenied("This module's grant does not include gx_request_guidance")

    if op_key:
        existing = conn.execute(
            "SELECT * FROM p0_module_guidance WHERE run_id=? AND module_instance_id=? AND operation_key=? LIMIT 1",
            (run_id, mid, op_key),
        ).fetchone()
        if existing is not None:
            if (
                existing["reason"] != reason
                or json.loads(existing["options_json"] or "[]") != options
                or json.loads(existing["artifact_refs_json"] or "[]") != artifact_refs
            ):
                raise IdempotencyConflict("operation_key was already used for a different gx_request_guidance call")
            return {
                "guidance_id": existing["guidance_id"],
                "module_instance_id": mid,
                "scope": module["scope"],
                "status": "needs_guidance",
                "round_index": existing["round_index"],
                "request_event_id": existing["request_event_id"],
                "requester_thread_id": existing["requester_thread_id"],
                "requester_pool_id": existing["requester_pool_id"],
                "replayed": True,
                "message": "Guidance request sent to Run Lead. End this turn now; GX will resume this conversation when Lead replies.",
            }

    if has_open_request(conn, mid):
        raise SchemaInvalid(
            "This module already has an open guidance request awaiting Lead reply",
            details={"reason": "guidance_already_open", "module_instance_id": mid},
        )

    if artifact_refs:
        visible = set(v62_modules.visible_refs(conn, module))
        denied = [r for r in artifact_refs if r not in visible]
        if denied:
            raise ScopeDenied(
                f"gx_request_guidance artifact_refs outside module visibility: {', '.join(denied)}",
                details={"field": "artifact_refs", "denied_refs": denied},
            )
        recipe_holdout.check_adopted_module(conn, run_id, module["open_key"], mid, artifact_refs)
        private = pi_materials.private_originals(conn, run_id)
        if private.intersection(artifact_refs):
            raise ScopeDenied(
                "Branch-private PI originals cannot be attached to a Run-visible guidance request.",
                details={"reason": "branch_private_guidance_attachment", "artifact_refs": sorted(private.intersection(artifact_refs))},
            )

    if root_row is None:
        root_row = conn.execute(
            "SELECT * FROM p0_roots WHERE run_id=? AND thread_id=?", (run_id, thread_id)
        ).fetchone()
    if root_row is None:
        raise ScopeDenied("No bound root found for gx_request_guidance")

    pool_id = root_row["pool_id"] if "pool_id" in root_row.keys() else None
    prev_root_snapshot = {
        "root_key": root_row["root_key"],
        "task_id": root_row["task_id"],
        "attempt": root_row["attempt"],
        "lease_id": root_row["lease_id"],
        "brief": root_row["brief"],
        "tool_names_json": root_row["tool_names_json"] if "tool_names_json" in root_row.keys() else None,
        "cwd": root_row["cwd"],
        "pool_id": pool_id,
    }
    round_index = 1 + conn.execute(
        "SELECT COUNT(*) FROM p0_module_guidance WHERE run_id=? AND module_instance_id=?",
        (run_id, mid),
    ).fetchone()[0]
    guidance_id = "guid_" + ids.sha256_of_obj([run_id, mid, round_index, thread_id, turn_id, call_id])[:24]
    now = clock.now_iso()

    event_payload = {
        "guidance_id": guidance_id,
        "scope": "run",
        "module_scope": module["scope"],
        "module_instance_id": mid,
        "module_id": module["module_id"],
        "goal_version": module["goal_version"],
        "round": module["round"],
        "round_index": round_index,
        "reason": reason,
        "options": options,
        "artifact_refs": artifact_refs,
        "requester_task_id": task_id,
        "requester_thread_id": thread_id,
        "requester_turn_id": turn_id,
        "requester_pool_id": pool_id,
    }
    event_id = store.append_event(
        conn,
        run_id=run_id,
        kind=EVENT_NEEDS_GUIDANCE,
        actor=thread_id,
        subject_kind="module",
        subject_id=mid,
        evidence_level="EXECUTION_OBSERVED",
        payload=event_payload,
    )
    conn.execute(
        """INSERT INTO p0_module_guidance(
            guidance_id, run_id, module_instance_id, scope, round_index, status,
            requester_task_id, requester_thread_id, requester_turn_id, requester_call_id,
            requester_pool_id, previous_root_json, reason, options_json, artifact_refs_json,
            operation_key, request_event_id, created_at
        ) VALUES(?,?,?,?,?,'OPEN',?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            guidance_id,
            run_id,
            mid,
            module["scope"],
            round_index,
            task_id,
            thread_id,
            turn_id,
            call_id,
            pool_id,
            ids.canonical_json(prev_root_snapshot),
            reason,
            ids.canonical_json(options),
            ids.canonical_json(artifact_refs),
            op_key,
            event_id,
            now,
        ),
    )
    _pause_task_for_guidance(conn, root_row, guidance_id, round_index)
    return {
        "guidance_id": guidance_id,
        "module_instance_id": mid,
        "scope": module["scope"],
        "status": "needs_guidance",
        "round_index": round_index,
        "request_event_id": event_id,
        "requester_thread_id": thread_id,
        "requester_pool_id": pool_id,
        "message": (
            "Guidance request sent to Run Lead. End this turn now; GX keeps this module OPEN "
            "and will resume this conversation when Lead replies."
        ),
    }


def prepare_reply(
    conn: sqlite3.Connection,
    *,
    run_id: str,
    payload: dict[str, Any],
) -> dict[str, Any] | None:
    """Pre-verify completed module Jobs outside the write transaction for gx_reply_module."""
    if not isinstance(payload, dict):
        return None
    raw_mid = payload.get("module_instance_id")
    if not isinstance(raw_mid, str) or not raw_mid.strip():
        return None
    from . import v62_modules
    return v62_modules.prepare_guidance_continuation(conn, run_id, raw_mid.strip())


def reply_module(
    conn: sqlite3.Connection,
    *,
    run_id: str,
    task_id: str,
    lease_id: str,
    thread_id: str,
    turn_id: str,
    call_id: str,
    payload: dict[str, Any],
    prepared: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Deliver Run Lead's reply to an OPEN module awaiting guidance and enqueue continuation."""
    if not conn.in_transaction:
        raise RuntimeError("gx_reply_module requires the native receipt transaction")
    failures = schema.validate(payload, reply_tool_spec()["inputSchema"])
    if failures:
        raise SchemaInvalid("Invalid arguments to gx_reply_module: " + ", ".join(failures))
    mid = payload["module_instance_id"].strip()
    message = payload["message"].strip()
    if not mid or not message:
        raise SchemaInvalid("gx_reply_module requires nonempty module_instance_id and message")
    attachment_refs = list(payload.get("attachment_refs") or [])
    op_key = payload.get("operation_key")
    if op_key is not None and not op_key.strip():
        raise SchemaInvalid("operation_key must be nonempty text")

    from . import pi_materials, python_transform, recipe_holdout, v6_decisions, v62_modules, v62_sources
    _, task, _, _ = v6_decisions.authority(
        conn, run_id=run_id, task_id=task_id, lease_id=lease_id, thread_id=thread_id, turn_id=turn_id
    )
    if task["scope"] != "run":
        raise ScopeDenied("Only the Run Lead may reply to a module via gx_reply_module")

    module = conn.execute(
        "SELECT * FROM v62_modules WHERE run_id=? AND module_instance_id=?",
        (run_id, mid),
    ).fetchone()
    if module is None:
        raise ScopeDenied(f"Unknown module_instance_id {mid} in run {run_id}")

    # Replay check by operation_key on this module
    if op_key:
        prior_reply = conn.execute(
            "SELECT * FROM p0_module_guidance WHERE run_id=? AND module_instance_id=? AND status='REPLIED' "
            "AND reply_call_id IS NOT NULL ORDER BY rowid DESC",
            (run_id, mid),
        ).fetchall()
        for row in prior_reply:
            ev = conn.execute(
                "SELECT payload_json FROM events WHERE event_id=?", (row["reply_event_id"],)
            ).fetchone() if row["reply_event_id"] else None
            ev_payload = json.loads(ev[0]) if ev else {}
            if ev_payload.get("operation_key") == op_key:
                if (
                    row["reply_message"] != message
                    or json.loads(row["reply_attachments_json"] or "[]") != attachment_refs
                ):
                    raise IdempotencyConflict("operation_key was already used for a different gx_reply_module call")
                return {
                    "guidance_id": row["guidance_id"],
                    "module_instance_id": mid,
                    "scope": module["scope"],
                    "status": "REPLIED",
                    "round_index": row["round_index"],
                    "reply_event_id": row["reply_event_id"],
                    "continuation_task_id": row["continuation_task_id"],
                    "resume_thread_id": row["requester_thread_id"],
                    "resume_pool_id": row["requester_pool_id"],
                    "attachment_refs": attachment_refs,
                    "replayed": True,
                }

    if module["status"] != "OPEN":
        rep = conn.execute(
            "SELECT report_ref FROM v62_module_reports WHERE module_instance_id=?",
            (mid,),
        ).fetchone()
        report_ref = rep["report_ref"] if rep else None
        raise ScopeDenied(
            f"Module {mid} is already finalized ({module['status']}); gx_reply_module only applies to an OPEN "
            f"module awaiting guidance. Open a successor module via gx_open_module citing report_ref={report_ref or 'N/A'} "
            "to continue with prior report context.",
            details={
                "reason": "module_already_finalized",
                "module_instance_id": mid,
                "module_status": module["status"],
                "report_ref": report_ref,
                "suggested_tool": "gx_open_module",
            },
        )

    req = conn.execute(
        "SELECT * FROM p0_module_guidance WHERE run_id=? AND module_instance_id=? AND status='OPEN' "
        "ORDER BY rowid DESC LIMIT 1",
        (run_id, mid),
    ).fetchone()
    if req is None:
        raise SchemaInvalid(
            f"Module {mid} is OPEN but has no pending needs_guidance request awaiting Lead reply.",
            details={"reason": "no_open_guidance_request", "module_instance_id": mid},
        )

    if attachment_refs:
        lead_visible = set(json.loads(task["visible_refs_json"]))
        lead_visible.update(python_transform.scope_refs(conn, run_id, "run"))
        missing = [r for r in attachment_refs if r not in lead_visible]
        if missing:
            cited = v62_sources.decision_citations(conn, task, lease_id, thread_id, turn_id, set(missing))
            still_missing = [r for r in missing if r not in cited]
            if still_missing:
                raise ScopeDenied(
                    f"gx_reply_module attachment_refs outside Run Lead visibility: {', '.join(still_missing)}",
                    details={"field": "attachment_refs", "denied_refs": still_missing},
                )
        recipe_holdout.check_adopted_module(conn, run_id, module["open_key"], mid, attachment_refs)
        private = pi_materials.private_originals(conn, run_id)
        if private.intersection(attachment_refs):
            # Enforce branch-private PI restriction on attachments unless already granted to this module
            existing_mod_refs = set(v62_modules.visible_refs(conn, module))
            disallowed = private.intersection(attachment_refs) - existing_mod_refs
            if disallowed:
                raise ScopeDenied(
                    "Branch-private PI materials cannot be forwarded via gx_reply_module.",
                    details={"reason": "branch_private_attachment", "artifact_refs": sorted(disallowed)},
                )
        # Verify each attachment exists in this Run and grant it into module grant_json
        assets = ArtifactService(conn)
        grant = json.loads(module["grant_json"])
        attached = list(grant.get("guidance_attachment_refs") or [])
        attached_meta = list(grant.get("guidance_attachments_meta") or [])
        existing_meta_refs = {m["artifact_ref"] for m in attached_meta if isinstance(m, dict) and m.get("artifact_ref")}
        for ref in attachment_refs:
            meta = assets.describe(ref)
            if meta["run_id"] != run_id:
                raise ScopeDenied(f"Attachment {ref} belongs to another Run")
            if ref not in attached:
                attached.append(ref)
            if ref not in existing_meta_refs:
                attached_meta.append({
                    "artifact_ref": ref,
                    "sha256": meta["sha256"],
                    "kind": meta["kind"],
                    "media_type": meta["media_type"],
                    "name": meta["rel_path"].rsplit("/", 1)[-1] if meta.get("rel_path") else ref,
                    "role": "lead_guidance_attachment",
                })
                existing_meta_refs.add(ref)
        grant["guidance_attachment_refs"] = attached
        grant["guidance_attachments_meta"] = attached_meta
        conn.execute(
            "UPDATE v62_modules SET grant_json=? WHERE module_instance_id=?",
            (store._j(grant), mid),
        )
        module = conn.execute("SELECT * FROM v62_modules WHERE module_instance_id=?", (mid,)).fetchone()

    now = clock.now_iso()
    reply_event_id = store.append_event(
        conn,
        run_id=run_id,
        kind=EVENT_REPLIED,
        actor=thread_id,
        subject_kind="module",
        subject_id=mid,
        evidence_level="EXECUTION_OBSERVED",
        payload={
            "guidance_id": req["guidance_id"],
            "module_instance_id": mid,
            "module_scope": module["scope"],
            "round_index": req["round_index"],
            "message": message,
            "attachment_refs": attachment_refs,
            "reply_thread_id": thread_id,
            "reply_turn_id": turn_id,
            "reply_call_id": call_id,
            "requester_thread_id": req["requester_thread_id"],
            "requester_pool_id": req["requester_pool_id"],
            **({"operation_key": op_key} if op_key else {}),
        },
    )
    conn.execute(
        """UPDATE p0_module_guidance
           SET status='REPLIED', reply_message=?, reply_attachments_json=?,
               reply_thread_id=?, reply_turn_id=?, reply_call_id=?, reply_event_id=?, replied_at=?
           WHERE guidance_id=?""",
        (
            message,
            ids.canonical_json(attachment_refs),
            thread_id,
            turn_id,
            call_id,
            reply_event_id,
            now,
            req["guidance_id"],
        ),
    )
    updated_req = conn.execute(
        "SELECT * FROM p0_module_guidance WHERE guidance_id=?", (req["guidance_id"],)
    ).fetchone()
    prepared_ok = isinstance(prepared, dict) and prepared.get("module_instance_id") == mid
    cont_task = v62_modules.create_guidance_continuation_task(
        conn,
        module,
        updated_req,
        verified_nodes=prepared["nodes"] if prepared_ok else None,
        proofs=prepared["proofs"] if prepared_ok else None,
        observation_review=prepared.get("observation_review") if prepared_ok else None,
    )
    conn.execute(
        "UPDATE p0_module_guidance SET continuation_task_id=? WHERE guidance_id=?",
        (cont_task["task_id"], req["guidance_id"]),
    )
    return {
        "guidance_id": req["guidance_id"],
        "module_instance_id": mid,
        "scope": module["scope"],
        "status": "REPLIED",
        "round_index": req["round_index"],
        "reply_event_id": reply_event_id,
        "continuation_task_id": cont_task["task_id"],
        "resume_thread_id": req["requester_thread_id"],
        "resume_pool_id": req["requester_pool_id"],
        "attachment_refs": attachment_refs,
    }


def record_resumed(
    conn: sqlite3.Connection,
    *,
    run_id: str,
    guidance_id: str,
    continuation_mode: str,
    resumed_thread_id: str,
    pool_id: str | None = None,
    fallback_reason: str | None = None,
) -> int | None:
    """Persist whether continuation succeeded via resumed_same_thread or fallback_successor_thread."""
    if not _table_exists(conn):
        return None
    row = conn.execute(
        "SELECT * FROM p0_module_guidance WHERE run_id=? AND guidance_id=?",
        (run_id, guidance_id),
    ).fetchone()
    if row is None:
        return None
    now = clock.now_iso()
    payload = {
        "guidance_id": guidance_id,
        "module_instance_id": row["module_instance_id"],
        "module_scope": row["scope"],
        "round_index": row["round_index"],
        "continuation_mode": continuation_mode,
        "original_thread_id": row["requester_thread_id"],
        "resumed_thread_id": resumed_thread_id,
        "pool_id": pool_id or row["requester_pool_id"],
        **({"fallback_reason": fallback_reason} if fallback_reason else {}),
    }

    def _write(tx):
        existing_ev = tx.execute(
            "SELECT event_id FROM events WHERE run_id=? AND kind=? AND subject_id=? "
            "AND json_extract(payload_json,'$.guidance_id')=? "
            "AND json_extract(payload_json,'$.resumed_thread_id')=? "
            "AND json_extract(payload_json,'$.continuation_mode')=? "
            "ORDER BY event_id DESC LIMIT 1",
            (run_id, EVENT_RESUMED, row["module_instance_id"], guidance_id, resumed_thread_id, continuation_mode),
        ).fetchone()
        if existing_ev is not None:
            return int(existing_ev["event_id"])
        cur = tx.execute(
            "SELECT resumed_event_id FROM p0_module_guidance WHERE guidance_id=?", (guidance_id,)
        ).fetchone()
        eid = store.append_event(
            tx,
            run_id=run_id,
            kind=EVENT_RESUMED,
            actor="gx-native",
            subject_kind="module",
            subject_id=row["module_instance_id"],
            evidence_level="EXECUTION_OBSERVED",
            payload=payload,
        )
        # Preserve the initial resumed_event_id receipt; only fill it on the first binding.
        if cur is None or cur["resumed_event_id"] is None:
            tx.execute(
                """UPDATE p0_module_guidance
                   SET continuation_mode=?, fallback_reason=?, resumed_thread_id=?, resumed_event_id=?, resumed_at=?
                   WHERE guidance_id=?""",
                (continuation_mode, fallback_reason, resumed_thread_id, eid, now, guidance_id),
            )
        return eid

    if conn.in_transaction:
        return _write(conn)
    with store.transaction(conn, transaction_owner="ModuleGuidance", operation="record_resumed", run_id=run_id) as tx:
        return _write(tx)


def predecessor_handoff(
    conn: sqlite3.Connection,
    run_id: str,
    *,
    predecessor_module_instance_id: str | None = None,
    input_refs: list[str] | tuple[str, ...] = (),
) -> list[dict[str, Any]]:
    """Build concise verified context summaries for finalized predecessor modules cited in gx_open_module."""
    matched_rows = []
    seen_ids: set[str] = set()
    if predecessor_module_instance_id:
        row = conn.execute(
            """SELECT m.*, r.report_ref, r.receipt_json AS report_receipt_json
               FROM v62_modules m LEFT JOIN v62_module_reports r USING(module_instance_id)
               WHERE m.run_id=? AND m.module_instance_id=?""",
            (run_id, predecessor_module_instance_id),
        ).fetchone()
        if row is None:
            raise ScopeDenied(f"Unknown predecessor_module_instance_id {predecessor_module_instance_id}")
        if row["status"] == "OPEN":
            raise SchemaInvalid(
                f"Module {predecessor_module_instance_id} is still OPEN; use gx_reply_module if it is awaiting guidance."
            )
        matched_rows.append(row)
        seen_ids.add(row["module_instance_id"])

    if input_refs:
        placeholders = ",".join("?" for _ in input_refs)
        for row in conn.execute(
            f"""SELECT m.*, r.report_ref, r.receipt_json AS report_receipt_json
                FROM v62_module_reports r JOIN v62_modules m USING(module_instance_id)
                WHERE m.run_id=? AND r.report_ref IN ({placeholders}) ORDER BY m.rowid""",
            (run_id, *input_refs),
        ).fetchall():
            if row["module_instance_id"] not in seen_ids:
                matched_rows.append(row)
                seen_ids.add(row["module_instance_id"])

    if not matched_rows:
        return []

    assets = ArtifactService(conn)
    from . import seat_routing
    handoffs = []
    for row in matched_rows:
        mid = row["module_instance_id"]
        seat = seat_routing.load_scope_seat(conn, run_id, row["scope"])
        root_row = conn.execute(
            "SELECT thread_id, pool_id, seat_category FROM p0_roots r "
            "JOIN v6_decision_tasks d ON d.task_id=r.task_id AND d.run_id=r.run_id "
            "WHERE d.run_id=? AND d.scope=? AND r.thread_id IS NOT NULL ORDER BY r.rowid DESC LIMIT 1",
            (run_id, row["scope"]),
        ).fetchone()
        bundle = {}
        if row["report_ref"]:
            try:
                bundle = assets.read_json(row["report_ref"])
            except Exception:
                bundle = {}
        findings = [
            f.get("text", "")[:300]
            for f in (bundle.get("findings") or [])[:8]
            if isinstance(f, dict) and f.get("text")
        ]
        statement = bundle.get("researcher_statement") if isinstance(bundle.get("researcher_statement"), dict) else {}
        prior_rounds = history_for_module(conn, run_id, mid)
        handoffs.append({
            "predecessor_module_instance_id": mid,
            "predecessor_scope": row["scope"],
            "predecessor_module_id": row["module_id"],
            "predecessor_status": row["status"],
            "report_ref": row["report_ref"],
            "predecessor_pool_id": (seat or {}).get("pool_id") or (root_row["pool_id"] if root_row else None),
            "predecessor_seat_category": (seat or {}).get("seat_category") or (root_row["seat_category"] if root_row else None),
            "predecessor_thread_id": root_row["thread_id"] if root_row else None,
            "focus": row["focus"],
            "findings_summary": findings,
            "gaps": list(bundle.get("gaps") or [])[:8],
            **({"gaps_attribution": bundle["gaps_attribution"]} if "gaps_attribution" in bundle else {}),
            "next_steps": list(bundle.get("next_steps") or [])[:8],
            "artifact_refs": list(bundle.get("artifact_refs") or [])[:16],
            **({"researcher_statement": statement} if statement else {}),
            "prior_guidance_rounds": len(prior_rounds),
            **({"prior_guidance_summary": [
                {"round_index": g["round_index"], "reason": g["reason"][:200],
                 "reply": (g.get("reply") or {}).get("message", "")[:200]}
                for g in prior_rounds[-4:]
            ]} if prior_rounds else {}),
        })
    return handoffs
