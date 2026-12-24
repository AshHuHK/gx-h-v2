"""Workspace-scoped project transform drafts (`gx.project_transform_draft/1`) & zero-table revocation."""
from __future__ import annotations
from contextlib import closing
import ast, hashlib, json, mimetypes, re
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
_PROJECT_SHARED_SUMMARY_KEYS = ("draft_id", "draft_sha256", "source_identity_sha256", "declared_input_slots", "media_type", "output_object_type")
_SHARING_MODES = frozenset({"closed_project_runs"})
_SHARING_FIELDS = frozenset({"mode", "source_run_ids", "max_drafts", "allow_source_inspection"})
_GRANT_SHARING_MODE = "project_authorized"
_PRIOR_REF_RE = re.compile(r"\bgxa_[0-9a-z]{8,}\b")
_RUNTIME_INPUT_NAMES = frozenset({"INPUTS", "INPUT_BY_ROLE", "INPUT_PATH", "INPUT_MANIFEST", "INPUT_DIR"})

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

def export_draft(
    conn, source_run_id: str, artifact_ref: str, *, draft_id: str | None = None, pin_input_object_types: bool = True,
) -> dict[str, Any]:
    run, gver, cev, rec, _ = _verified_source(conn, source_run_id, artifact_ref)
    art = conn.execute("SELECT provenance_json FROM artifacts WHERE run_id=? AND artifact_ref=?", (source_run_id, artifact_ref)).fetchone()
    prov, parents = (json.loads(art[0]) if (art and art[0]) else {}), list(rec["parent_artifact_refs"])
    from ..artifacts.service import object_types_for_refs
    ots = object_types_for_refs(conn, source_run_id, parents) if pin_input_object_types else {}
    body = {"schema": SCHEMA, "draft_id": draft_id or rec["transform_id"], "source_project": run["project_ref"], "source_run_id": source_run_id, "source_goal_version": gver, "source_closed_event": cev, "source_transform_id": rec["transform_id"], "source_artifact_ref": artifact_ref, "script_sha256": rec["script_sha256"], "declared_input_slots": [{"roles": sorted(role for role, rs in (prov.get("input_roles") or {}).items() if isinstance(rs, dict) and rs.get("index") == i), "object_type": ots.get(r)} for i, r in enumerate(parents)], "output_filename": rec["output_filename"], "media_type": rec["media_type"], **{k: prov[pk] for k, pk in (("output_object_type", "object_type"), ("description", "description")) if prov.get(pk)}}
    body["source_identity_sha256"] = source_identity(body)
    return validate_draft({**body, "draft_sha256": ids.sha256_of_obj(body)})

def revoke(conn, source_identity_sha256: str, *, target_run_id: str | None = None, reason: str = "") -> dict[str, Any]:
    if not isinstance(source_identity_sha256, str) or not _HEX64.fullmatch(source_identity_sha256) or (target_run_id is not None and (not isinstance(target_run_id, str) or not target_run_id.strip())):
        raise SchemaInvalid("revoke requires a 64-char source_identity_sha256 and optional target_run_id")
    with store.transaction(conn, transaction_owner="GXOperator", operation="revoke_project_draft"):
        eid = store.append_event(conn, run_id=None, kind=REVOKE_EVENT, actor="gx-p0-operator", subject_kind="project_draft", subject_id=source_identity_sha256, payload={"source_identity_sha256": source_identity_sha256, "target_run_id": target_run_id, "reason": str(reason or "")})
    return {"event_id": eid, "source_identity_sha256": source_identity_sha256, "target_run_id": target_run_id, "revoked": True}

def _extract_grant_options(raw: Any) -> tuple[Any, bool, str | None]:
    """Strip optional grant-level allow_source_inspection and sharing_mode before /1 validation."""
    if not isinstance(raw, dict):
        return raw, False, None
    allow_inspect = False
    sharing_mode: str | None = None
    cleaned = dict(raw)
    if "allow_source_inspection" in cleaned:
        val = cleaned.pop("allow_source_inspection")
        if type(val) is not bool:
            raise SchemaInvalid("allow_source_inspection must be a boolean")
        allow_inspect = val
    if "sharing_mode" in cleaned:
        sm = cleaned.pop("sharing_mode")
        if sm is not None and sm != _GRANT_SHARING_MODE:
            raise SchemaInvalid(f"Unsupported project draft sharing_mode {sm!r}")
        sharing_mode = sm
    return cleaned, allow_inspect, sharing_mode


def _extract_allow_source_inspection(raw: Any) -> tuple[Any, bool]:
    """Strip optional grant-level allow_source_inspection bool before /1 manifest validation."""
    cleaned, allow_inspect, _ = _extract_grant_options(raw)
    return cleaned, allow_inspect


def _fold_const_str(node: ast.AST) -> str | None:
    """Fold constant string expressions (literals, '+' concatenation, f-string literal pieces)."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left, right = _fold_const_str(node.left), _fold_const_str(node.right)
        if left is not None and right is not None:
            return left + right
    if isinstance(node, ast.JoinedStr):
        parts: list[str] = []
        for v in node.values:
            if isinstance(v, ast.Constant) and isinstance(v.value, str):
                parts.append(v.value)
            elif isinstance(v, ast.FormattedValue):
                inner = _fold_const_str(v.value)
                if inner is not None:
                    parts.append(inner)
        if parts:
            return "".join(parts)
    return None


def audit_script_portability(script: str, doc: dict[str, Any]) -> tuple[bool, str]:
    """Layer 2 static AST pre-screen: require runtime input/output Name loads and zero hardcoded prior refs.

    This is a fast static pre-screen only; it does NOT claim proof of semantic input dependence.
    """
    if not isinstance(script, str) or not script.strip():
        return False, "empty_script"
    try:
        tree = ast.parse(script)
    except SyntaxError:
        return False, "invalid_python_syntax"
    bare_expr_names = {
        id(stmt.value)
        for stmt in ast.walk(tree)
        if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Name)
    }
    reads_runtime_input = False
    writes_runtime_output = False
    source_run_id = str(doc.get("source_run_id") or "").strip()
    source_art_ref = str(doc.get("source_artifact_ref") or "").strip()
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
            if id(node) not in bare_expr_names and node.id in _RUNTIME_INPUT_NAMES:
                reads_runtime_input = True
            if id(node) not in bare_expr_names and node.id == "OUTPUT_PATH":
                writes_runtime_output = True
        folded = _fold_const_str(node)
        if folded is not None:
            if _PRIOR_REF_RE.search(folded):
                return False, "hardcoded_prior_artifact_ref"
            if source_run_id and len(source_run_id) >= 6 and source_run_id in folded:
                return False, "hardcoded_source_run_id"
            if source_art_ref and source_art_ref in folded:
                return False, "hardcoded_source_artifact_ref"
            if "/gx.db" in folded or folded.endswith("gx.db") or "/runs/" in folded:
                return False, "hardcoded_workspace_path"
    if not reads_runtime_input or not writes_runtime_output:
        return False, "non_portable_constant_output"
    for slot in doc.get("declared_input_slots") or ():
        for role in slot.get("roles") or ():
            if not isinstance(role, str) or len(role) > 48:
                return False, "suspicious_slot_role_name"
    return True, "ast_prescreen_passed"


def validate_sharing_config(raw: Any) -> dict[str, Any]:
    """Validate explicit start-time project_draft_sharing authorization."""
    if not isinstance(raw, dict):
        raise SchemaInvalid("project_draft_sharing must be an object with mode='closed_project_runs'")
    extra = set(raw) - _SHARING_FIELDS
    if extra:
        raise SchemaInvalid("Unsupported project_draft_sharing fields: " + ", ".join(sorted(extra)))
    mode = raw.get("mode")
    if mode not in _SHARING_MODES:
        raise SchemaInvalid("project_draft_sharing.mode must be 'closed_project_runs'")
    source_run_ids = None
    if "source_run_ids" in raw and raw["source_run_ids"] is not None:
        sids = raw["source_run_ids"]
        if not isinstance(sids, list) or any(not isinstance(r, str) or not r.strip() for r in sids):
            raise SchemaInvalid("project_draft_sharing.source_run_ids must be a list of non-empty run IDs")
        source_run_ids = list(dict.fromkeys(r.strip() for r in sids))
    max_drafts = raw.get("max_drafts", 16)
    if type(max_drafts) is not int or not (1 <= max_drafts <= 64):
        raise SchemaInvalid("project_draft_sharing.max_drafts must be an integer between 1 and 64")
    allow_inspect = raw.get("allow_source_inspection", False)
    if type(allow_inspect) is not bool:
        raise SchemaInvalid("project_draft_sharing.allow_source_inspection must be a boolean")
    return {
        "mode": mode,
        **({"source_run_ids": source_run_ids} if source_run_ids is not None else {}),
        "max_drafts": max_drafts,
        "allow_source_inspection": allow_inspect,
    }


def _parent_slot_metadata(conn, doc: dict[str, Any]) -> tuple[list[str], list[dict[str, Any]]]:
    """Derive ordered slot_media_types (default) and input_slot_hints (opt-in) from verified parents."""
    from ..artifacts.service import ArtifactService
    from . import python_transform
    rec = python_transform.transform_record(conn, doc["source_run_id"], doc["source_artifact_ref"])
    parents = list(rec["parent_artifact_refs"]) if rec else []
    if len(parents) != len(doc.get("declared_input_slots") or ()):
        return [], []
    assets = ArtifactService(conn)
    slot_media_types: list[str] = []
    hints: list[dict[str, Any]] = []
    for idx, ref in enumerate(parents):
        dmeta = assets.display_metadata(ref)
        guessed = mimetypes.guess_type(dmeta["logical_name"])[0] if dmeta.get("logical_name") else None
        mt = dmeta.get("media_type") or guessed or dmeta.get("kind") or "application/octet-stream"
        slot_media_types.append(mt)
        hint: dict[str, Any] = {
            "index": idx,
            "kind": dmeta["kind"],
            "media_type": mt,
            **({"example_filename": dmeta["logical_name"]} if dmeta.get("logical_name") else {}),
            **({"source_role": dmeta["source_role"]} if dmeta.get("source_role") else {}),
            **({"object_type": dmeta["object_type"]} if dmeta.get("object_type") else {}),
        }
        hints.append(hint)
    return slot_media_types, hints


def verify_grant(conn, draft_doc: dict[str, Any], *, target_project: str, target_run_id: str | None = None, as_of: int | None = None) -> tuple[dict[str, Any], str]:
    clean_doc, allow_inspect, sharing_mode = _extract_grant_options(draft_doc)
    doc = validate_draft(clean_doc)
    if doc["source_project"] != target_project:
        raise ScopeDenied("Project draft belongs to a different project", details={"reason": "draft_project_mismatch"})
    if is_revoked(conn, doc["source_identity_sha256"], target_run_id, as_of=as_of):
        raise ScopeDenied("Project draft has been revoked", details={"reason": "project_draft_revoked", "source_identity_sha256": doc["source_identity_sha256"]})
    if target_run_id and (first := conn.execute("SELECT min(event_id) FROM events WHERE run_id=?", (target_run_id,)).fetchone()[0]) is not None and doc["source_closed_event"] >= int(first):
        raise ScopeDenied("Project draft source must close before target run admission", details={"reason": "draft_source_not_prior"})
    run, _gver, _cev, rec, script = _verified_source(conn, doc["source_run_id"], doc["source_artifact_ref"], expect=doc, as_of=as_of)
    if run["project_ref"] != target_project:
        raise ScopeDenied("Project draft source run belongs to a different project", details={"reason": "draft_project_mismatch"})
    if sharing_mode == _GRANT_SHARING_MODE:
        # Layer 2 canonical slot re-verification & portability gate against sealed source!
        from ..artifacts.service import object_types_for_refs
        parents = list(rec["parent_artifact_refs"])
        ots = object_types_for_refs(conn, doc["source_run_id"], parents)
        art = conn.execute("SELECT provenance_json FROM artifacts WHERE run_id=? AND artifact_ref=?", (doc["source_run_id"], doc["source_artifact_ref"])).fetchone()
        prov = json.loads(art[0]) if (art and art[0]) else {}
        expected_slots = [
            {"roles": sorted(role for role, rs in (prov.get("input_roles") or {}).items() if isinstance(rs, dict) and rs.get("index") == i), "object_type": ots.get(r)}
            for i, r in enumerate(parents)
        ]
        if doc["declared_input_slots"] != expected_slots:
            raise ScopeDenied("Auto-shared project draft slots disagree with sealed source", details={"reason": "draft_slot_reverification_failed"})
        ok_port, port_reason = audit_script_portability(script, doc)
        if not ok_port:
            raise ScopeDenied(f"Auto-shared project draft failed portability audit ({port_reason})", details={"reason": port_reason})
    out = dict(doc)
    if allow_inspect:
        out["allow_source_inspection"] = True
    if sharing_mode is not None:
        out["sharing_mode"] = sharing_mode
    return out, script

def admit_grants(conn, spec: dict[str, Any], *, base: Path | None = None, verify_live: bool = True) -> list[dict[str, Any]] | None:
    from ..orchestration import service
    from . import harness_policy
    has_explicit = "project_drafts" in spec
    has_sharing = "project_draft_sharing" in spec
    if not has_explicit and not has_sharing:
        return None
    if verify_live and (spec.get("historical_replay") or spec.get("study_class") == "historical_replay" or not harness_policy.enabled(spec)):
        raise SchemaInvalid("project_drafts requires a current-policy non-historical Goal")
    sharing_cfg = validate_sharing_config(spec["project_draft_sharing"]) if has_sharing else None
    out, seen, seen_identities = [], set(), set()
    if has_explicit:
        if not isinstance(entries := spec["project_drafts"], list):
            raise SchemaInvalid("project_drafts must be a list")
        for raw_entry in entries:
            e, allow_inspect, sharing_mode = _extract_grant_options(raw_entry)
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
                raise SchemaInvalid("project_drafts entries must be {path, sha256, allow_source_inspection?} or canonical draft manifests")
            doc = validate_draft(raw_doc, expected_sha256=exp_sha)
            if doc["draft_id"] in seen:
                raise SchemaInvalid(f"Duplicate draft_id {doc['draft_id']!r} in project_drafts")
            seen.add(doc["draft_id"])
            seen_identities.add(doc["source_identity_sha256"])
            record = dict(doc)
            if allow_inspect:
                record["allow_source_inspection"] = True
            if sharing_mode is not None:
                record["sharing_mode"] = sharing_mode
            if verify_live:
                verify_grant(conn, record, target_project=str(spec.get("project") or ""))
            out.append(record)
    if sharing_cfg is not None and verify_live and conn is not None:
        from . import operator, python_transform, research_report
        target_project = str(spec.get("project") or "")
        ctx = operator.local_context(conn)
        operator.authorize_project(ctx, target_project)
        if not ctx.principal.may_access_project(target_project):
            raise ScopeDenied("Caller is not authorized to share drafts from this project", details={"reason": "draft_project_mismatch"})
        allow_rids = set(sharing_cfg["source_run_ids"]) if "source_run_ids" in sharing_cfg else None
        run_rows = conn.execute(
            "SELECT run_id FROM runs WHERE project_ref=? ORDER BY rowid DESC", (target_project,)
        ).fetchall()
        dedup_sigs: set[str] = {
            ids.sha256_of_obj([g["script_sha256"], g["declared_input_slots"]]) for g in out
        }
        added = 0
        for rr in run_rows:
            if added >= sharing_cfg["max_drafts"]:
                break
            rid = rr["run_id"]
            if allow_rids is not None and rid not in allow_rids:
                continue
            goal = conn.execute("SELECT status FROM v6_goals WHERE run_id=?", (rid,)).fetchone()
            close = research_report.completed_close(conn, rid) if (goal and goal["status"] == "CLOSED") else None
            if not close:
                continue
            for row in python_transform._authored(conn, rid, int(close["goal_version"]), ref=None):
                if added >= sharing_cfg["max_drafts"]:
                    break
                try:
                    raw_doc = export_draft(conn, rid, row["artifact_ref"])
                except (ScopeDenied, SchemaInvalid):
                    continue
                sid = raw_doc["source_identity_sha256"]
                if sid in seen_identities or is_revoked(conn, sid, None):
                    continue
                sig = ids.sha256_of_obj([raw_doc["script_sha256"], raw_doc["declared_input_slots"]])
                if sig in dedup_sigs:
                    continue
                # Opaque neutral draft_id prevents smuggling prior task/file hints via draft_id.
                base_did = f"proj_draft_{sid[:12]}"
                did, suffix = base_did, 2
                while did in seen:
                    did = f"{base_did}_{suffix}"
                    suffix += 1
                try:
                    doc = export_draft(conn, rid, row["artifact_ref"], draft_id=did)
                    record = {
                        **doc,
                        "sharing_mode": _GRANT_SHARING_MODE,
                        **({"allow_source_inspection": True} if sharing_cfg["allow_source_inspection"] else {}),
                    }
                    verify_grant(conn, record, target_project=target_project)
                except (ScopeDenied, SchemaInvalid):
                    continue
                seen.add(did)
                seen_identities.add(sid)
                dedup_sigs.add(sig)
                out.append(record)
                added += 1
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

_FAILURE_HINT_MAX_BYTES = 300


def _latest_applicable_failure(
    conn,
    run_id: str,
    draft_id: str,
    draft_sha256: str,
    visible_refs: set[str] | frozenset[str],
) -> dict[str, Any] | None:
    """Return a single bounded typed failure hint for direct Run Lead, auto-cleared on same-binding success."""
    try:
        rows = conn.execute(
            "SELECT event_id, payload_json FROM events WHERE run_id=? AND kind='v6.project_draft.execution_failed' "
            "AND subject_id=? ORDER BY event_id DESC",
            (run_id, draft_id),
        ).fetchall()
    except Exception:
        return None
    for row in rows:
        try:
            payload = json.loads(row["payload_json"]) if isinstance(row["payload_json"], str) else {}
        except Exception:
            continue
        if not isinstance(payload, dict) or payload.get("draft_sha256") != draft_sha256:
            continue
        input_refs = payload.get("input_refs")
        if not isinstance(input_refs, list) or not all(isinstance(r, str) and r in visible_refs for r in input_refs):
            continue
        norm_roles = payload.get("input_roles") if isinstance(payload.get("input_roles"), dict) else {}
        reason = payload.get("reason")
        if reason not in ("transform_script_failed", "transform_timeout"):
            continue
        returncode = payload.get("returncode")
        # Auto-clear when a later v625.transform.completed succeeded for the exact same draft + ordered inputs + roles.
        try:
            later_ok = conn.execute(
                "SELECT payload_json FROM events WHERE run_id=? AND kind='v625.transform.completed' AND event_id>? ORDER BY event_id DESC",
                (run_id, int(row["event_id"])),
            ).fetchall()
        except Exception:
            later_ok = ()
        cleared = False
        for ok_row in later_ok:
            try:
                ok_p = json.loads(ok_row["payload_json"]) if isinstance(ok_row["payload_json"], str) else {}
            except Exception:
                continue
            if (
                isinstance(ok_p, dict)
                and ok_p.get("draft_ref") == draft_id
                and ok_p.get("draft_sha256") == draft_sha256
                and list(ok_p.get("parent_artifact_refs") or ()) == input_refs
                and (ok_p.get("input_roles") if isinstance(ok_p.get("input_roles"), dict) else {}) == norm_roles
            ):
                cleared = True
                break
        if cleared:
            return None
        hint: dict[str, Any] = {
            "reason": reason,
            "returncode": returncode,
            "input_refs": list(input_refs),
            **({"input_roles": norm_roles} if norm_roles else {}),
        }
        if len(ids.canonical_json(hint).encode("utf-8")) > _FAILURE_HINT_MAX_BYTES:
            # Drop input_refs + input_roles together rather than showing a truncated partial binding.
            hint = {"reason": reason, "returncode": returncode}
        return hint
    return None


def live_summaries(
    conn,
    run_id: str,
    *,
    visible_refs: set[str] | frozenset[str] | None = None,
) -> list[dict[str, Any]]:
    summaries = []
    for g in run_grants(conn, run_id)[1]:
        if is_revoked(conn, g["source_identity_sha256"], run_id):
            continue
        is_shared = g.get("sharing_mode") == _GRANT_SHARING_MODE
        keys = _PROJECT_SHARED_SUMMARY_KEYS if is_shared else _SUMMARY_KEYS
        item = {k: g[k] for k in keys if k in g}
        if is_shared:
            # Layer 1 anti-smuggling: never leak output_filename, description, source_run_id, or example filenames.
            # Label static AST screening honestly (not semantic portability verification).
            item["sharing_mode"] = _GRANT_SHARING_MODE
            item["ast_prescreen"] = "passed"
        try:
            slot_media_types, _ = _parent_slot_metadata(conn, g)
        except Exception:
            slot_media_types = []
        if slot_media_types:
            item["slot_media_types"] = slot_media_types
        if visible_refs is not None:
            if failure := _latest_applicable_failure(conn, run_id, g["draft_id"], g["draft_sha256"], visible_refs):
                item["latest_failure"] = failure
        summaries.append(item)
    return summaries


def draft_detail(
    conn,
    run_id: str,
    draft_id: str,
    *,
    visible_refs: set[str] | frozenset[str] | None = None,
) -> dict[str, Any]:
    """Return single-draft on-demand detail for direct Run Lead; source/hints require allow_source_inspection."""
    if not isinstance(draft_id, str) or not draft_id.strip():
        raise SchemaInvalid("draft_ref must be a non-empty draft_id", details={"field": "draft_ref"})
    grant, script = verify_run_draft(conn, run_id, draft_id)
    is_shared = grant.get("sharing_mode") == _GRANT_SHARING_MODE
    keys = _PROJECT_SHARED_SUMMARY_KEYS if is_shared else _SUMMARY_KEYS
    detail: dict[str, Any] = {k: grant[k] for k in keys if k in grant}
    if is_shared:
        detail["sharing_mode"] = _GRANT_SHARING_MODE
        detail["ast_prescreen"] = "passed"
    slot_media_types, hints = _parent_slot_metadata(conn, grant)
    if slot_media_types:
        detail["slot_media_types"] = slot_media_types
    if visible_refs is not None:
        if failure := _latest_applicable_failure(conn, run_id, grant["draft_id"], grant["draft_sha256"], visible_refs):
            detail["latest_failure"] = failure
    if grant.get("allow_source_inspection") is True:
        detail["source_inspection_authorized"] = True
        if hints:
            if is_shared:
                # Layer 1 anti-smuggling: strip example_filename and source_role even on authorized inspection!
                detail["input_slot_hints"] = [
                    {k: h[k] for k in ("index", "kind", "media_type", "object_type") if k in h}
                    for h in hints
                ]
            else:
                detail["input_slot_hints"] = hints
        detail["script"] = script
    return {"project_draft_detail": detail}

def check_live_receipt(conn, run_id: str, tool: str | None, result: Any, *, artifact_ref: str | None = None, call_key: tuple[str, str, str] | None = None) -> None:
    if not run_grants(conn, run_id)[1]:
        return
    if tool is None and call_key is not None and (nc := conn.execute("SELECT json_extract(request_json,'$.tool'), json_extract(request_json,'$.arguments.ref') FROM p0_v6_native_calls WHERE thread_id=? AND turn_id=? AND call_id=?", call_key).fetchone()):
        tool, artifact_ref = nc[0], artifact_ref or nc[1]
    if tool == "gx_python_transform" and isinstance(result, dict) and result.get("draft_ref"):
        verify_run_draft(conn, run_id, result["draft_ref"], expected_sha256=result.get("draft_sha256"))
    elif tool == "gx_query_catalog" and isinstance(result, dict):
        hv = result.get("hybrid_workflow_view")
        if isinstance(hv, dict) and isinstance(hv.get("matching_project_drafts"), list):
            if any(isinstance(i, dict) and i.get("source_identity_sha256") and is_revoked(conn, i["source_identity_sha256"], run_id) for i in hv["matching_project_drafts"]):
                raise ScopeDenied("Cached catalog view references a revoked project draft", details={"reason": "project_draft_revoked"})
    elif tool == "gx_task_context" and isinstance(result, dict):
        if isinstance(result.get("project_drafts"), list):
            if any(isinstance(i, dict) and i.get("source_identity_sha256") and is_revoked(conn, i["source_identity_sha256"], run_id) for i in result["project_drafts"]):
                raise ScopeDenied("Cached context references a revoked project draft", details={"reason": "project_draft_revoked"})
        if isinstance(detail := result.get("project_draft_detail"), dict) and detail.get("draft_id"):
            grant, _ = verify_run_draft(conn, run_id, detail["draft_id"], expected_sha256=detail.get("draft_sha256"))
            if ("script" in detail or "input_slot_hints" in detail) and grant.get("allow_source_inspection") is not True:
                raise ScopeDenied("Cached draft detail exceeds current source-inspection authorization", details={"reason": "project_draft_unauthorized"})
    elif tool == "gx_read_artifact" and isinstance(artifact_ref, str) and artifact_ref:
        if (row := conn.execute("SELECT json_extract(provenance_json,'$.source_identity_sha256') FROM artifacts WHERE run_id=? AND artifact_ref=?", (run_id, artifact_ref)).fetchone()) and row[0] and is_revoked(conn, row[0], run_id):
            raise ScopeDenied("Read belongs to a revoked project draft", details={"reason": "project_draft_revoked"})

def list_exportable(conn, *, run_id: str | None = None) -> dict[str, Any]:
    """Enumerate exportable Lead-authored transforms across authorized closed runs (no script bodies)."""
    from . import operator, python_transform, research_report, workspace
    ctx = operator.local_context(conn)
    if run_id is not None:
        rids = [operator.authorized(ctx, run_id)["run_id"]]
    else:
        operator.authorize_project(ctx, None)
        rids = [r["run_id"] for r in workspace.list_runs(conn) if ctx.principal.may_access_project(r["project_ref"])]
    drafts: list[dict[str, Any]] = []
    for rid in rids:
        goal = conn.execute("SELECT status FROM v6_goals WHERE run_id=?", (rid,)).fetchone()
        close = research_report.completed_close(conn, rid) if (goal and goal["status"] == "CLOSED") else None
        if not close:
            continue
        for row in python_transform._authored(conn, rid, int(close["goal_version"]), ref=None):
            try:
                doc = export_draft(conn, rid, row["artifact_ref"])
            except (ScopeDenied, SchemaInvalid):
                continue
            drafts.append({"run_id": doc["source_run_id"], "artifact_ref": doc["source_artifact_ref"],
                           "transform_id": doc["source_transform_id"], "output_filename": doc["output_filename"],
                           "declared_input_slots": doc["declared_input_slots"],
                           "source_identity_sha256": doc["source_identity_sha256"],
                           "revoked": is_revoked(conn, doc["source_identity_sha256"], None)})
    return {"drafts": drafts}


def write_draft_file(draft: dict[str, Any], out_path: Path, state_dir: Path) -> dict[str, Any]:
    """Atomically write canonical manifest JSON to out_path and return a ready-to-paste grant_entry."""
    from ..native_release import STATE_MARKER, write_native_bytes
    from ..orchestration import service
    target = out_path.expanduser().resolve()
    if target.is_dir() or (target.parent == state_dir and target.name in {"gx.db", "gx.db-wal", "gx.db-shm", ".native.lock", STATE_MARKER}) or service._forbidden(target) is not None:
        raise SchemaInvalid("Draft output path must be a writable non-forbidden file distinct from workspace state files")
    target.parent.mkdir(parents=True, exist_ok=True)
    write_native_bytes(target, (json.dumps(draft, indent=2, ensure_ascii=False) + "\n").encode("utf-8"))
    validate_draft(json.loads(target.read_text(encoding="utf-8")), expected_sha256=draft["draft_sha256"])
    return {**draft, "grant_entry": {"path": str(target), "sha256": draft["draft_sha256"]}}


def add_command(commands) -> None:
    actions = commands.add_parser("draft", help="List, export, or revoke workspace project transform drafts").add_subparsers(dest="action", required=True)
    for name, req, opt in (("list", ("--state",), ("--run-id",)), ("export", ("--state", "--run-id", "--artifact-ref"), ("--draft-id", "--out"))):
        p = actions.add_parser(name)
        for fl in req: p.add_argument(fl, required=True, **({"type": Path} if fl == "--state" else {}))
        for fl in opt: p.add_argument(fl, default=None, **({"type": Path} if fl == "--out" else {}))
    p_rev = actions.add_parser("revoke")
    p_rev.add_argument("--state", required=True, type=Path)
    grp = p_rev.add_mutually_exclusive_group(required=True)
    grp.add_argument("--source-identity", default=None)
    grp.add_argument("--draft-file", type=Path, default=None)
    p_rev.add_argument("--target-run-id", default=None)
    p_rev.add_argument("--reason", default="")


def command(args, directory: Path, authorize_workspace) -> dict[str, Any]:
    from .cli import existing_db
    with closing(existing_db(directory, readonly=args.action in ("list", "export"))) as conn:
        if args.action == "list":
            return list_exportable(conn, run_id=args.run_id)
        if args.action == "export":
            draft = export_draft(conn, args.run_id, args.artifact_ref, draft_id=args.draft_id)
            return write_draft_file(draft, args.out, directory) if args.out is not None else draft
        authorize_workspace(conn)
        if args.source_identity is not None:
            sid = args.source_identity
        else:
            try:
                sid = validate_draft(json.loads(args.draft_file.expanduser().resolve().read_text(encoding="utf-8")))["source_identity_sha256"]
            except (OSError, ValueError) as exc:
                raise SchemaInvalid(f"Invalid project draft file: {exc}") from exc
        return revoke(conn, sid, target_run_id=args.target_run_id, reason=args.reason)
