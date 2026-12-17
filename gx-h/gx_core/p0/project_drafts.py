"""Workspace-scoped project transform drafts (`gx.project_transform_draft/1`) & zero-table revocation."""
from __future__ import annotations
from contextlib import closing
import hashlib, json, re
from pathlib import Path
from typing import Any
from ..capabilities import contract as capability_contract
from ..domain import ids
from ..errors import SchemaInvalid, ScopeDenied
from ..persistence import store

SCHEMA, REVOKE_EVENT = "gx.project_transform_draft/1", "gx.project_draft.revoked"
_ID_RE, _HEX64 = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$"), re.compile(r"^[0-9a-f]{64}$")
_FIELDS = frozenset({"schema", "draft_id", "source_project", "source_run_id", "source_goal_version", "source_closed_event", "source_transform_id", "source_artifact_ref", "script_sha256", "source_identity_sha256", "declared_input_slots", "output_filename", "media_type", "output_object_type", "description", "draft_sha256"})
_SUMMARY_KEYS = ("draft_id", "draft_sha256", "source_identity_sha256", "declared_input_slots", "output_filename", "output_object_type", "description")

def source_identity(doc: dict[str, Any]) -> str:
    return ids.sha256_of_obj([doc[k] for k in ("source_project", "source_run_id", "source_goal_version", "source_transform_id", "source_artifact_ref", "script_sha256")])

def validate_draft(raw: Any, *, expected_sha256: str | None = None) -> dict[str, Any]:
    from . import python_transform
    try:
        if not isinstance(raw, dict) or raw.get("schema") != SCHEMA or (set(raw) - _FIELDS):
            raise ValueError("unsupported manifest")
        body, sha = {k: v for k, v in raw.items() if k != "draft_sha256"}, raw["draft_sha256"]
        if (not _HEX64.fullmatch(sha) or (expected_sha256 and sha != expected_sha256) or ids.sha256_of_obj(body) != sha
                or not _ID_RE.fullmatch(body["draft_id"]) or not body["source_transform_id"].startswith("xform_")
                or not _HEX64.fullmatch(body["script_sha256"]) or body["source_identity_sha256"] != source_identity(body)
                or any(not isinstance(body[k], str) or not body[k].strip() for k in ("source_project", "source_run_id", "source_artifact_ref", "media_type"))
                or any(type(body[k]) is not int or body[k] < 1 for k in ("source_goal_version", "source_closed_event"))
                or ("description" in body and not isinstance(body["description"], str))):
            raise ValueError("invalid digest or identity")
        python_transform._validate_output_filename(body["output_filename"])
        if body.get("output_object_type") is not None:
            capability_contract.validate_object_type(body["output_object_type"], where="output_object_type")
        slots, seen = body["declared_input_slots"], set()
        if not isinstance(slots, list) or not slots:
            raise ValueError("declared_input_slots required")
        for s in slots:
            if not isinstance(s, dict) or set(s) != {"roles", "object_type"} or not isinstance(s["roles"], list) or not all(isinstance(r, str) and python_transform._ROLE_NAME_RE.fullmatch(r) for r in s["roles"]) or s["roles"] != sorted(set(s["roles"])) or seen.intersection(s["roles"]):
                raise ValueError("invalid declared_input_slots")
            seen.update(s["roles"])
            if s["object_type"] is not None:
                capability_contract.validate_object_type(s["object_type"], where="declared_input_slots.object_type")
        return {**body, "draft_sha256": sha}
    except (AttributeError, KeyError, TypeError, ValueError) as exc:
        raise SchemaInvalid(f"Invalid project draft: {exc}") from exc

def is_revoked(conn, sid: str, target_run_id: str | None = None, *, as_of: int | None = None) -> bool:
    return bool(conn.execute("SELECT 1 FROM events WHERE run_id IS NULL AND subject_kind='project_draft' AND kind=? AND subject_id=? AND (? IS NULL OR event_id<=?) AND (json_extract(payload_json,'$.target_run_id') IS NULL OR (? IS NOT NULL AND json_extract(payload_json,'$.target_run_id')=?)) LIMIT 1", (REVOKE_EVENT, sid, as_of, as_of, target_run_id, target_run_id)).fetchone())

def _verified_source(conn, run_id: str, ref: str, *, expect: dict[str, Any] | None = None, as_of: int | None = None):
    from . import derived_handoff, operator, python_transform, research_report
    run = operator.authorized(operator.local_context(conn), run_id)
    goal = conn.execute("SELECT status FROM v6_goals WHERE run_id=?", (run_id,)).fetchone()
    close = research_report.completed_close(conn, run_id, as_of_seq=as_of) if (goal and goal["status"] == "CLOSED") else None
    if not close:
        raise ScopeDenied("Project draft source run is not sealed with v6.run.closed", details={"reason": "draft_source_not_closed"})
    gver, cev = int(close["goal_version"]), int(close["closed_event"])
    rec, row = python_transform.transform_record(conn, run_id, ref), python_transform._authored(conn, run_id, gver, ref).fetchone()
    if not rec or not str(rec["transform_id"]).startswith("xform_") or not rec["parent_artifact_refs"] or not row or hashlib.sha256(row["script"].encode()).hexdigest() != row["script_sha256"] or row["script_sha256"] != rec["script_sha256"]:
        raise ScopeDenied("Project draft requires direct Lead-authored xform_ transform with non-empty parents")
    if expect and ((gver, cev) != (expect["source_goal_version"], expect["source_closed_event"]) or rec["transform_id"] != expect["source_transform_id"] or rec["script_sha256"] != expect["script_sha256"] or len(rec["parent_artifact_refs"]) != len(expect["declared_input_slots"])):
        raise ScopeDenied("Project draft does not match sealed source transform", details={"reason": "draft_source_mismatch"})
    if as_of is None:
        derived_handoff.require_origins(conn, run_id, [ref], recipient="LEAD")
    return run, gver, cev, rec, row["script"]

def export_draft(conn, source_run_id: str, artifact_ref: str, *, draft_id: str | None = None) -> dict[str, Any]:
    run, gver, cev, rec, _ = _verified_source(conn, source_run_id, artifact_ref)
    art = conn.execute("SELECT provenance_json FROM artifacts WHERE run_id=? AND artifact_ref=?", (source_run_id, artifact_ref)).fetchone()
    prov, parents = (json.loads(art[0]) if (art and art[0]) else {}), list(rec["parent_artifact_refs"])
    ots = {r[0]: r[1] for r in conn.execute(f"SELECT artifact_ref, json_extract(provenance_json,'$.object_type') FROM artifacts WHERE run_id=? AND artifact_ref IN ({','.join('?' for _ in parents)})", (source_run_id, *parents)) if isinstance(r[1], str) and r[1]}
    body = {"schema": SCHEMA, "draft_id": draft_id or rec["transform_id"], "source_project": run["project_ref"], "source_run_id": source_run_id, "source_goal_version": gver, "source_closed_event": cev, "source_transform_id": rec["transform_id"], "source_artifact_ref": artifact_ref, "script_sha256": rec["script_sha256"], "declared_input_slots": [{"roles": sorted(role for role, rs in (prov.get("input_roles") or {}).items() if isinstance(rs, dict) and rs.get("index") == i), "object_type": ots.get(r)} for i, r in enumerate(parents)], "output_filename": rec["output_filename"], "media_type": rec["media_type"], **{k: prov[pk] for k, pk in (("output_object_type", "object_type"), ("description", "description")) if prov.get(pk)}}
    body["source_identity_sha256"] = source_identity(body)
    return validate_draft({**body, "draft_sha256": ids.sha256_of_obj(body)})

def revoke(conn, source_identity_sha256: str, *, target_run_id: str | None = None, reason: str = "") -> dict[str, Any]:
    if not isinstance(source_identity_sha256, str) or not _HEX64.fullmatch(source_identity_sha256) or (target_run_id is not None and (not isinstance(target_run_id, str) or not target_run_id.strip())):
        raise SchemaInvalid("revoke requires a 64-char source_identity_sha256 and optional target_run_id")
    with store.transaction(conn, transaction_owner="GXOperator", operation="revoke_project_draft"):
        eid = store.append_event(conn, run_id=None, kind=REVOKE_EVENT, actor="gx-p0-operator", subject_kind="project_draft", subject_id=source_identity_sha256, payload={"source_identity_sha256": source_identity_sha256, "target_run_id": target_run_id, "reason": str(reason or "")})
    return {"event_id": eid, "source_identity_sha256": source_identity_sha256, "target_run_id": target_run_id, "revoked": True}

def verify_grant(conn, draft_doc: dict[str, Any], *, target_project: str, target_run_id: str | None = None, as_of: int | None = None) -> tuple[dict[str, Any], str]:
    doc = validate_draft(draft_doc)
    if doc["source_project"] != target_project:
        raise ScopeDenied("Project draft belongs to a different project", details={"reason": "draft_project_mismatch"})
    if is_revoked(conn, doc["source_identity_sha256"], target_run_id, as_of=as_of):
        raise ScopeDenied("Project draft has been revoked", details={"reason": "project_draft_revoked", "source_identity_sha256": doc["source_identity_sha256"]})
    if target_run_id and (first := conn.execute("SELECT min(event_id) FROM events WHERE run_id=?", (target_run_id,)).fetchone()[0]) is not None and doc["source_closed_event"] >= int(first):
        raise ScopeDenied("Project draft source must close before target run admission", details={"reason": "draft_source_not_prior"})
    return doc, _verified_source(conn, doc["source_run_id"], doc["source_artifact_ref"], expect=doc, as_of=as_of)[4]

def admit_grants(conn, spec: dict[str, Any], *, base: Path | None = None, verify_live: bool = True) -> list[dict[str, Any]] | None:
    from ..orchestration import service
    from . import harness_policy
    if "project_drafts" not in spec:
        return None
    if verify_live and (spec.get("historical_replay") or spec.get("study_class") == "historical_replay" or not harness_policy.enabled(spec)):
        raise SchemaInvalid("project_drafts requires a current-policy non-historical Goal")
    if not isinstance(entries := spec["project_drafts"], list):
        raise SchemaInvalid("project_drafts must be a list")
    out, seen = [], set()
    for e in entries:
        if isinstance(e, dict) and e.get("schema") == SCHEMA:
            raw_doc, exp_sha = e, e.get("draft_sha256")
        elif isinstance(e, dict) and set(e) == {"path", "sha256"} and isinstance(e["path"], str) and isinstance(e["sha256"], str) and _HEX64.fullmatch(e["sha256"]):
            p = ((base / e["path"]) if base is not None else Path(e["path"])).resolve()
            if service._forbidden(p) is not None or not p.is_file():
                raise SchemaInvalid("Project draft path is outside allowed scope or missing")
            try:
                raw_doc, exp_sha = json.loads(p.read_text(encoding="utf-8")), e["sha256"]
            except ValueError as exc:
                raise SchemaInvalid(f"Invalid project draft JSON: {exc}") from exc
        else:
            raise SchemaInvalid("project_drafts entries must be {path, sha256} or canonical draft manifests")
        doc = validate_draft(raw_doc, expected_sha256=exp_sha)
        if doc["draft_id"] in seen:
            raise SchemaInvalid(f"Duplicate draft_id {doc['draft_id']!r} in project_drafts")
        seen.add(doc["draft_id"])
        if verify_live:
            verify_grant(conn, doc, target_project=str(spec.get("project") or ""))
        out.append(doc)
    return out

def run_grants(conn, run_id: str) -> tuple[str, list[dict[str, Any]]]:
    row = conn.execute("SELECT project_ref, inputs_json FROM runs WHERE run_id=?", (run_id,)).fetchone()
    inputs = (json.loads(row["inputs_json"]).get("inputs") or {}) if row else {}
    return (row["project_ref"], ([] if ((inputs.get("p0_spec") or {}).get("historical_replay") or inputs.get("study_class") == "historical_replay") else list(inputs.get("project_drafts") or ()))) if row else ("", [])

def verify_run_draft(conn, run_id: str, draft_id: str, *, expected_sha256: str | None = None, as_of: int | None = None) -> tuple[dict[str, Any], str]:
    proj, grants = run_grants(conn, run_id)
    if not (grant := next((g for g in grants if g["draft_id"] == draft_id and (expected_sha256 is None or g["draft_sha256"] == expected_sha256)), None)):
        raise ScopeDenied(f"Unknown or unauthorized draft_ref {draft_id!r}", details={"field": "draft_ref", "reason": "project_draft_unauthorized"})
    return verify_grant(conn, grant, target_project=proj, target_run_id=run_id, as_of=as_of)

def live_summaries(conn, run_id: str) -> list[dict[str, Any]]:
    return [{k: g[k] for k in _SUMMARY_KEYS if k in g} for g in run_grants(conn, run_id)[1] if not is_revoked(conn, g["source_identity_sha256"], run_id)]

def check_live_receipt(conn, run_id: str, tool: str | None, result: Any, *, artifact_ref: str | None = None, call_key: tuple[str, str, str] | None = None) -> None:
    if not run_grants(conn, run_id)[1]:
        return
    if tool is None and call_key is not None and (nc := conn.execute("SELECT json_extract(request_json,'$.tool'), json_extract(request_json,'$.arguments.ref') FROM p0_v6_native_calls WHERE thread_id=? AND turn_id=? AND call_id=?", call_key).fetchone()):
        tool, artifact_ref = nc[0], artifact_ref or nc[1]
    if tool == "gx_python_transform" and isinstance(result, dict) and result.get("draft_ref"):
        verify_run_draft(conn, run_id, result["draft_ref"], expected_sha256=result.get("draft_sha256"))
    elif tool == "gx_task_context" and isinstance(result, dict) and isinstance(result.get("project_drafts"), list):
        if any(isinstance(i, dict) and i.get("source_identity_sha256") and is_revoked(conn, i["source_identity_sha256"], run_id) for i in result["project_drafts"]):
            raise ScopeDenied("Cached context references a revoked project draft", details={"reason": "project_draft_revoked"})
    elif tool == "gx_read_artifact" and isinstance(artifact_ref, str) and artifact_ref:
        if (row := conn.execute("SELECT json_extract(provenance_json,'$.source_identity_sha256') FROM artifacts WHERE run_id=? AND artifact_ref=?", (run_id, artifact_ref)).fetchone()) and row[0] and is_revoked(conn, row[0], run_id):
            raise ScopeDenied("Read belongs to a revoked project draft", details={"reason": "project_draft_revoked"})

def add_command(commands) -> None:
    actions = commands.add_parser("draft", help="Export or revoke workspace project transform drafts").add_subparsers(dest="action", required=True)
    for name, req, opt in (("export", ("--state", "--run-id", "--artifact-ref"), ("--draft-id",)), ("revoke", ("--state", "--source-identity"), ("--target-run-id", "--reason"))):
        p = actions.add_parser(name)
        for fl in req: p.add_argument(fl, required=True, **({"type": Path} if fl == "--state" else {}))
        for fl in opt: p.add_argument(fl, default="" if fl == "--reason" else None)

def command(args, directory: Path, authorize_workspace) -> dict[str, Any]:
    from .cli import existing_db
    with closing(existing_db(directory, readonly=args.action == "export")) as conn:
        if args.action == "export":
            return export_draft(conn, args.run_id, args.artifact_ref, draft_id=args.draft_id)
        authorize_workspace(conn)
        return revoke(conn, args.source_identity, target_run_id=args.target_run_id, reason=args.reason)
