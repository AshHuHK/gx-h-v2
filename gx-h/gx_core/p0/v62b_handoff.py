"""Select published scientific inputs without changing the delegator's frozen evidence."""
from dataclasses import dataclass
import json

from ..artifacts import ArtifactService
from ..domain import ids
from ..errors import GxError, ScopeDenied, StaleRevision


_PUBLISHED_ROLES = {
    "module_report_bundle": "module_report",
    "v62_source_extraction": "source_evidence",
    "v62_evidence_review": "source_review",
    "v62_public_method_spec": "method_spec",
}
_GX_RESULT_ROLES = {"module_report", "source_evidence", "source_review", "job_output", "analysis", "model_prediction", "observation"}


def select_claims(conn, task, frozen, requested):
    """Assign exact adopted claim versions as questions, without granting their underlying artifact trees."""
    if not requested:
        return []
    from . import v62_lead
    private = v62_lead.branch_ids(conn, task["run_id"])
    visible = set(json.loads(task["visible_refs_json"]))
    candidates = {key: claim for claim in frozen["claims"]
                  if not claim["decision_scope"].startswith("module:")
                  and claim["decision_scope"].removeprefix("branch:") not in private
                  for key in (claim["claim_revision_id"], claim["claim_ref"]) if key in visible}
    targets = {}
    for ref in requested:
        claim = candidates.get(ref)
        if claim is None:
            raise ScopeDenied("The target claim is outside the delegating Lead's frozen, adopted claims")
        version = claim["claim_revision_id"]
        pin = conn.execute("""
            SELECT r.sha256 FROM hypothesis_revisions r JOIN hypotheses h USING(hypothesis_id)
            JOIN events e ON e.run_id=h.run_id AND e.subject_id=h.hypothesis_id AND e.new_revision=r.revision
            WHERE h.run_id=? AND h.hypothesis_id=? AND r.revision=? AND e.event_id<=?
              AND e.kind IN ('v6.claim.adopted','v62.claim.reassessed')
              AND json_extract(e.payload_json,'$.claim_revision_id')=?
        """, (task["run_id"], claim["hypothesis_id"], claim["revision"], task["event_cursor"], version)).fetchone()
        if not pin or pin[0] != ids.sha256_of_obj(claim):
            raise StaleRevision("The target claim differs from its immutable adoption or reappraisal")
        targets[version] = {"claim_revision_id": version, "statement": claim["statement"], "scope": claim["scope"],
                            "hypothesis_id": claim["hypothesis_id"], "revision": claim["revision"], "sha256": pin[0]}
    return list(targets.values())


def require_claims(conn, run_id, targets):
    for target in targets:
        pin = conn.execute("SELECT r.sha256 FROM hypothesis_revisions r JOIN hypotheses h USING(hypothesis_id) "
                           "WHERE h.run_id=? AND h.hypothesis_id=? AND r.revision=?",
                           (run_id, target["hypothesis_id"], target["revision"])).fetchone()
        if not pin or pin[0] != target["sha256"]:
            raise StaleRevision("The delegated target claim version changed")


def _publications(
    conn,
    run_id,
    cursor,
    visible,
    *,
    parent_module_instance_id=None,
    workspace_publication_head=None,
    requested_refs=None,
    allow_live_reports=True,
):
    """A's immutable receipts enumerate the selected originals, including contrary findings."""
    from . import module_hierarchy, v62_reports, workspace_objects

    anchors = {}
    reports = {}
    for row in v62_reports._released_rows(conn, run_id, cursor):
        report_ref = row["report_ref"]
        if report_ref not in visible:
            continue
        receipt = json.loads(row["receipt_json"])
        reports[report_ref] = receipt
        for ref in receipt["source_refs"]:
            if ref in visible:
                anchors.setdefault(ref, report_ref)
        anchors[report_ref] = report_ref
    if workspace_publication_head is not None and allow_live_reports and requested_refs:
        req_set = set(requested_refs)
        for row in v62_reports._released_rows(conn, run_id, workspace_publication_head):
            report_ref = row["report_ref"]
            if report_ref not in req_set or report_ref not in visible or report_ref in reports:
                continue
            receipt = json.loads(row["receipt_json"])
            reports[report_ref] = receipt
            for ref in receipt["source_refs"]:
                if ref in visible or workspace_objects.is_shareable_scientific_artifact(
                    conn, run_id, ref, src_run_id=run_id
                ) is not None:
                    anchors.setdefault(ref, report_ref)
            anchors[report_ref] = report_ref
    if parent_module_instance_id and module_hierarchy.has_tables(conn):
        for wake in module_hierarchy.child_wakes_for_parent(conn, run_id, parent_module_instance_id):
            report_ref = wake.get("report_ref")
            if not report_ref or report_ref not in visible or report_ref in reports:
                continue
            rrow = conn.execute(
                "SELECT receipt_json FROM v62_module_reports WHERE run_id=? AND report_ref=?",
                (run_id, report_ref),
            ).fetchone()
            if rrow is None:
                continue
            receipt = json.loads(rrow["receipt_json"])
            reports[report_ref] = receipt
            for ref in receipt.get("source_refs", ()):
                if ref in visible:
                    anchors.setdefault(ref, report_ref)
            anchors[report_ref] = report_ref
    return reports, anchors


def _other_publication(conn, task, frozen, ref, *, parent_module=None, workspace_publication_head=None):
    """A frozen artifact can also be a Run/branch observation, completed Job, or parent-owned derived artifact."""
    from . import manifest

    candidate_nodes = list(frozen.get("nodes") or ())
    if parent_module is not None:
        existing_completed = {
            (n.get("node_id"), n.get("job_id"))
            for n in candidate_nodes
            if isinstance(n, dict) and n.get("status") in ("SUCCEEDED", "REUSED") and n.get("job_id")
        }
        for nrow in conn.execute(
            "SELECT node_id, status, job_id, result_ref FROM v6_nodes WHERE run_id=? AND branch_id=? "
            "AND status IN ('SUCCEEDED','REUSED') AND job_id IS NOT NULL",
            (task["run_id"], parent_module["branch_id"]),
        ).fetchall():
            if (nrow["node_id"], nrow["job_id"]) not in existing_completed:
                candidate_nodes.append(dict(nrow))
    elif workspace_publication_head is not None:
        from . import v62_lead
        private_branches = v62_lead.branch_ids(conn, task["run_id"])
        existing_completed = {
            (n.get("node_id"), n.get("job_id"))
            for n in candidate_nodes
            if isinstance(n, dict) and n.get("status") in ("SUCCEEDED", "REUSED") and n.get("job_id")
        }
        for nrow in conn.execute(
            """SELECT n.node_id, n.status, n.job_id, n.result_ref, n.branch_id
               FROM v6_nodes n
               WHERE n.run_id=?
                 AND n.status IN ('SUCCEEDED','REUSED')
                 AND n.job_id IS NOT NULL
                 AND EXISTS (
                     SELECT 1 FROM events e
                     WHERE e.run_id=n.run_id AND e.kind='v6.node.settled'
                       AND e.subject_id=n.node_id
                       AND json_extract(e.payload_json,'$.job_id')=n.job_id
                       AND json_extract(e.payload_json,'$.status') IN ('SUCCEEDED','REUSED')
                       AND e.event_id<=?
                 )""",
            (task["run_id"], int(workspace_publication_head)),
        ).fetchall():
            if nrow["branch_id"] and nrow["branch_id"] in private_branches:
                continue
            if (nrow["node_id"], nrow["job_id"]) not in existing_completed:
                candidate_nodes.append(dict(nrow))

    for node in candidate_nodes:
        if node["status"] not in ("SUCCEEDED", "REUSED") or not node.get("job_id"):
            continue
        matched = node.get("result_ref") == ref or any(r["artifact_ref"] == ref for r in node.get("outputs", ()))
        if not matched and (parent_module is not None or workspace_publication_head is not None):
            record = manifest.read_manifest(conn, node["job_id"])
            end = record["completion"]
            if (
                record["admission"]["run_id"] == task["run_id"]
                and end
                and end["status"] == "SUCCEEDED"
                and any(o["artifact_ref"] == ref for o in end["outputs"])
            ):
                return {"node_id": node["node_id"], "job_id": node["job_id"], "completion_sha256": record["manifest_hash"]}
            continue
        if not matched:
            continue
        record = manifest.read_manifest(conn, node["job_id"])
        end = record["completion"]
        if (record["admission"]["run_id"] != task["run_id"] or not end or end["status"] != "SUCCEEDED"
                or not any(o["artifact_ref"] == ref for o in end["outputs"])):
            raise StaleRevision("The frozen Job result differs from its completion receipt")
        return {"node_id": node["node_id"], "job_id": node["job_id"], "completion_sha256": record["manifest_hash"]}
    # Check derived_transform artifacts created by this delegating scope (e.g. L1 python_transform output).
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='p0_derived_transforms'").fetchone():
        xform = conn.execute(
            "SELECT transform_id, artifact_sha256 FROM p0_derived_transforms "
            "WHERE run_id=? AND scope=? AND artifact_ref=? LIMIT 1",
            (task["run_id"], task["scope"], ref),
        ).fetchone()
        if xform is not None:
            return {
                "derived_transform": xform["transform_id"],
                "scope": task["scope"],
                "sha256": xform["artifact_sha256"],
            }
    observation = conn.execute(
        """SELECT event_id FROM events e WHERE e.run_id=? AND e.kind='v6.observation.added'
           AND e.event_id<=? AND json_extract(e.payload_json,'$.artifact_ref')=?
           AND NOT EXISTS (SELECT 1 FROM v62_modules m WHERE m.run_id=e.run_id
               AND json_extract(e.payload_json,'$.scope') IN (m.scope,m.branch_id))
           ORDER BY e.event_id LIMIT 1""", (task["run_id"], task["event_cursor"], ref)).fetchone()
    if observation:
        return {"observation_event": observation[0]}
    from . import v62_sources
    owned = v62_sources._owned(conn, task["run_id"], ref, cursor=task["event_cursor"] if parent_module is None else None)
    if owned:
        owned_scope = json.loads(owned["payload_json"]).get("scope")
        if owned_scope in ("run", task["scope"]):
            return {"source_event": owned["event_id"], "source_scope": owned_scope}
    if parent_module is not None:
        tool_ev = conn.execute(
            "SELECT event_id FROM events WHERE run_id=? AND subject_kind='module' AND subject_id=? "
            "AND kind='v62.module.tool_completed' AND EXISTS ("
            "SELECT 1 FROM json_each(payload_json, '$.artifact_refs') WHERE value=?) "
            "ORDER BY event_id DESC LIMIT 1",
            (task["run_id"], parent_module["module_instance_id"], ref),
        ).fetchone()
        if tool_ev is not None:
            return {"tool_event": tool_ev["event_id"], "module_instance_id": parent_module["module_instance_id"]}
    if workspace_publication_head is not None:
        # Final fallback ONLY for ordinary published same-run workspace_output (HOST_PUT) or
        # fetched_material (INGEST) without a stronger job/report/transform record.
        art = conn.execute(
            "SELECT artifact_ref, kind, origin, sha256, published FROM artifacts WHERE run_id=? AND artifact_ref=?",
            (task["run_id"], ref),
        ).fetchone()
        if (
            art is not None
            and art["published"] == 1
            and ((art["kind"] == "workspace_output" and art["origin"] == "HOST_PUT")
                 or (art["kind"] == "fetched_material" and art["origin"] == "INGEST"))
        ):
            pub_ev = conn.execute(
                """SELECT event_id FROM events
                   WHERE run_id=? AND kind='artifact.published' AND subject_id=? AND event_id<=?
                   ORDER BY event_id DESC LIMIT 1""",
                (task["run_id"], ref, int(workspace_publication_head)),
            ).fetchone()
            if pub_ev is not None:
                return {
                    "workspace_artifact_event": int(pub_ev["event_id"]),
                    "kind": art["kind"],
                    "origin": art["origin"],
                    "sha256": art["sha256"],
                }
    raise ScopeDenied("The selected input is outside the Lead's published scientific results")


def _description(conn, run_id, ref, meta, pin, cursor):
    if meta["origin"] == "JOB_OUTPUT" or "observation_event" in pin:
        from .v62_outputs import classify
        classification = classify(conn, run_id, ref, through_event=cursor)
        kind, nature = classification["record_kind"], classification["nature"]
        role = "supplied_information" if "observation_event" in pin else "job_output"
        if kind in ("test_fixture", "execution_failure"):
            role = kind
        elif nature != "unclassified":
            role = "observation" if nature == "observed" else nature
        return {"role": role, "record_kind": kind, "nature": nature}
    return {"role": _PUBLISHED_ROLES.get(meta["kind"], meta["kind"])}


def select_materials(
    conn,
    task,
    frozen,
    requested,
    roles,
    *,
    published_only=False,
    extra_visible=None,
    parent_module=None,
    parent_materials=None,
    predecessor_report_refs=None,
    workspace_publication_head=None,
    allow_live_reports=True,
):
    """Expand a selected report only to its released sources allowed by the recipient's role grant."""
    originals = {m["artifact_ref"]: m for m in frozen["materials"]}
    if parent_materials:
        for pm in parent_materials:
            if isinstance(pm, dict) and pm.get("artifact_ref"):
                originals[pm["artifact_ref"]] = pm
    visible = set(json.loads(task["visible_refs_json"]))
    if extra_visible:
        visible |= set(extra_visible)
    explicit = set(requested)
    if not explicit <= visible:
        raise ScopeDenied(
            "The selected input is outside the delegating Lead's frozen evidence",
            details={"reason": "input_outside_parent_visibility", "missing_refs": sorted(explicit - visible)},
        )
    reports, anchors = ({}, {})
    if (
        published_only
        or predecessor_report_refs
        or workspace_publication_head is not None
        or explicit - originals.keys()
        or any(originals.get(ref, {}).get("role") in _GX_RESULT_ROLES for ref in explicit)
    ):
        reports, anchors = _publications(
            conn,
            task["run_id"],
            task["event_cursor"],
            visible,
            parent_module_instance_id=parent_module["module_instance_id"] if parent_module is not None else None,
            workspace_publication_head=workspace_publication_head,
            requested_refs=explicit if workspace_publication_head is not None else None,
            allow_live_reports=allow_live_reports,
        )
    selected = dict.fromkeys(requested)
    from . import v62_sources
    _rep_mcache: dict = {}
    _rep_lcache: dict = {}
    for ref in requested:
        if ref in reports:
            if v62_sources.instance_retracted(
                conn, task["run_id"], ref, scope="run",
                _manifest_cache=_rep_mcache, _local_retracted_cache=_rep_lcache,
            ):
                raise ScopeDenied(
                    f"Cannot delegate retracted report {ref}",
                    details={"reason": "source_retracted", "artifact_ref": ref},
                )
            for source in reports[ref]["source_refs"]:
                if source in visible or (workspace_publication_head is not None and source in anchors):
                    if v62_sources.instance_retracted(
                        conn, task["run_id"], source, scope="run",
                        _manifest_cache=_rep_mcache, _local_retracted_cache=_rep_lcache,
                    ):
                        raise ScopeDenied(
                            f"Cannot delegate report {ref} citing retracted source {source}",
                            details={"reason": "source_retracted", "artifact_ref": ref},
                        )
                    selected.setdefault(source, None)
                    if source not in reports:
                        anchors[source] = ref
    if predecessor_report_refs:
        for report_ref, chosen_refs in predecessor_report_refs.items():
            if report_ref not in reports:
                continue
            verified_set = set(reports[report_ref]["source_refs"])
            for source in chosen_refs:
                if source in visible and source in verified_set:
                    selected.setdefault(source, None)
                    if source not in reports:
                        anchors[source] = report_ref

    from . import pi_materials
    # Common specifications already travel to each recipient on their own channel.
    if "goal_version" not in task.keys():
        raise ScopeDenied("Delegated inputs require a frozen Goal version")
    for spec in pi_materials.specifications(conn, task["run_id"], task["goal_version"], "run"):
        selected.pop(spec["artifact_ref"], None)
    service = ArtifactService(conn)
    proofs = {}
    partials = {}
    for report_ref in {anchors[ref] for ref in selected if ref in anchors}:
        receipt = reports[report_ref]
        original = service.read_json(report_ref)
        sources = {source["artifact_ref"]: source["sha256"] for source in original["sources"]}
        if (original["run_id"] != task["run_id"] or original["module_instance_id"] != receipt["module_instance_id"]
                or set(sources) != set(receipt["source_refs"])
                or service.describe(report_ref)["sha256"] != receipt["report_sha256"]):
            raise StaleRevision("The released report differs from its publication receipt")
        if "partial_handoff" in original:
            partials[report_ref] = original
        proofs[report_ref] = {**sources, report_ref: receipt["report_sha256"]}

    materials = []
    for ref in selected:
        supplied = originals.get(ref)
        if supplied and supplied.get("publication") is not None and not published_only:
            # Inherit exact verified publication pin from parent module's snapshot.
            material = dict(supplied)
        elif supplied and not published_only and supplied["role"] not in _GX_RESULT_ROLES:
            material = supplied
        elif supplied and supplied["role"] in _GX_RESULT_ROLES and not published_only and "*" in roles:
            material = {**supplied, "role": "material", "record_kind": "operator_input"}
        else:
            pin = (
                {"report_ref": anchors[ref]}
                if ref in anchors
                else _other_publication(
                    conn, task, frozen, ref,
                    parent_module=parent_module,
                    workspace_publication_head=workspace_publication_head,
                )
            )
            meta = service.describe(ref)
            if meta["run_id"] != task["run_id"]:
                raise ScopeDenied("The selected publication belongs to another Run")
            classify_cursor = (
                workspace_publication_head
                if (workspace_publication_head is not None and ("node_id" in pin or "report_ref" in pin))
                else task["event_cursor"]
            )
            description = _description(conn, task["run_id"], ref, meta, pin, classify_cursor)
            if supplied and supplied["role"] not in _GX_RESULT_ROLES and "report_ref" in pin:
                description["role"] = supplied["role"]
            material = dict(artifact_ref=ref, sha256=meta["sha256"], name=meta["kind"], publication=pin, **description)
            if supplied:
                material.update(name=supplied["name"], original_input=True)
        if "*" not in roles and material["role"] not in roles:
            if ref in explicit:
                raise ScopeDenied("This module is not authorized for a delegated input role")
            continue
        verified = service.verify(ref)
        if (not verified["ok"] or verified["observed_sha256"] != material["sha256"]
                or ref in anchors and proofs[anchors[ref]][ref] != material["sha256"]):
            raise StaleRevision("The bytes behind a delegated material changed")
        materials.append(material)
    from ..artifacts.service import attach_authorized_object_types
    materials = attach_authorized_object_types(conn, task["run_id"], materials)
    if partials:
        from . import v62_reports
        granted = {item["artifact_ref"] for item in materials}
        for item in materials:
            partial = partials.get(item["artifact_ref"])
            if partial and (progress := v62_reports.scoped_partial_progress(conn, partial, granted)):
                item["partial_progress"] = progress
    return materials


@dataclass(frozen=True)
class TransformCheck:
    """Temporary preconditions for opening only. Never put ancestors in the recipient's grant."""
    owner: dict | None
    visible: frozenset
    immediate: tuple
    leaves: tuple


def check_transforms(conn, task, frozen, materials, decl, original_refs, *, owner, immediate,
                     parent_module, parent_materials, extra_visible, workspace_publication_head=None,
                     allow_live_reports=True):
    from . import derived_handoff
    imm_set = frozenset(immediate or ())
    non_imm_extra = frozenset(extra_visible or ()) - imm_set
    visible = frozenset(json.loads(task["visible_refs_json"])) | non_imm_extra
    run_id = task["run_id"]
    refs = [m["artifact_ref"] for m in materials]
    pins = derived_handoff.require_origins(conn, run_id, refs, owner=owner, visible=visible)
    if not pins:
        return None
    # Use the very same role/publication policy for every original in a mixed or multi-hop
    # transformation. Report expansion here is evidence for admission only.
    try:
        selected = select_materials(conn, task, frozen, list(pins), decl["input_roles"],
            published_only=decl.get("published_inputs_only", False), parent_module=parent_module,
            parent_materials=parent_materials, extra_visible=extra_visible,
            workspace_publication_head=workspace_publication_head,
            allow_live_reports=allow_live_reports)
        leaves = tuple(m for m in selected if m["artifact_ref"] in pins)
        require_materials(conn, run_id, original_refs, leaves)
    except GxError as exc:
        raise ScopeDenied("A transform input cannot be delegated to this module.") from exc
    if {m["artifact_ref"]: m["sha256"] for m in leaves} != pins:
        raise ScopeDenied("A transform input is outside this module's material grant.")
    return TransformCheck(owner, visible, tuple(immediate), leaves)


def require_materials(conn, run_id, original_refs, materials, *, transform_check=None):
    """Fence chosen publications and original inputs under the same writer as the module grant."""
    if transform_check:
        from . import derived_handoff
        check = transform_check
        if check.immediate:
            admitted_imm, _ = derived_handoff.owned_handoff_refs(conn, check.owner, check.immediate)
            if set(admitted_imm) != set(check.immediate):
                raise StaleRevision("A transform is no longer available to the delegating Lead")
        pins = derived_handoff.require_origins(conn, run_id, [m["artifact_ref"] for m in materials],
                                               owner=check.owner, visible=check.visible)
        if pins != {m["artifact_ref"]: m["sha256"] for m in check.leaves}:
            raise StaleRevision("The sources behind a delegated transform changed")
        require_materials(conn, run_id, original_refs, check.leaves)
    for material in materials:
        ref = material["artifact_ref"]
        meta = conn.execute("SELECT sha256 FROM artifacts WHERE run_id=? AND artifact_ref=?", (run_id, ref)).fetchone()
        if not meta or meta[0] != material["sha256"]:
            raise StaleRevision("A delegated material or its content pin changed")
        pin = material.get("publication")
        if pin is None and material.get("assignment_event_id") is not None:
            from . import v621_assignment
            if not v621_assignment.matches(conn, run_id, material):
                raise StaleRevision("The assigned original belongs to another material or Goal version")
            continue
        if material.get("original_input") and ref not in original_refs:
            raise StaleRevision("A published original is no longer an input of this Goal")
        if pin is None:
            current = ref in original_refs
        elif "report_ref" in pin:
            receipt = conn.execute("SELECT receipt_json FROM v62_module_reports WHERE run_id=? AND report_ref=?",
                                   (run_id, pin["report_ref"])).fetchone()
            current = receipt and (ref == pin["report_ref"] or ref in json.loads(receipt[0])["source_refs"])
        elif "node_id" in pin:
            current = conn.execute("SELECT 1 FROM v6_nodes n JOIN p0_execution_manifests m USING(job_id) "
                                   "WHERE n.run_id=? AND n.node_id=? AND n.job_id=? AND m.completion_sha256=? "
                                   "AND n.status IN ('SUCCEEDED','REUSED')",
                                   (run_id, pin["node_id"], pin["job_id"], pin["completion_sha256"])).fetchone()
        elif "derived_transform" in pin:
            current = conn.execute(
                "SELECT 1 FROM p0_derived_transforms WHERE run_id=? AND transform_id=? AND artifact_ref=? "
                "AND artifact_sha256=?",
                (run_id, pin["derived_transform"], ref, pin["sha256"]),
            ).fetchone()
        elif "tool_event" in pin:
            current = conn.execute(
                "SELECT 1 FROM events WHERE run_id=? AND event_id=? AND subject_kind='module' "
                "AND subject_id=? AND kind='v62.module.tool_completed'",
                (run_id, pin["tool_event"], pin["module_instance_id"]),
            ).fetchone()
        elif "source_event" in pin:
            expected_scope = pin.get("source_scope", "run")
            current = conn.execute("SELECT 1 FROM events WHERE run_id=? AND event_id=? AND subject_id=? "
                                   "AND kind IN ('v62.source.extracted','v62.source.reviewed') "
                                   "AND json_extract(payload_json,'$.scope')=?",
                                   (run_id, pin["source_event"], ref, expected_scope)).fetchone()
        elif "workspace_artifact_event" in pin:
            from . import workspace_objects
            current = (
                workspace_objects.is_shareable_scientific_artifact(conn, run_id, ref, src_run_id=run_id) is not None
                and conn.execute(
                    """SELECT 1 FROM events e
                       JOIN artifacts a ON a.run_id=e.run_id AND a.artifact_ref=e.subject_id
                       WHERE e.run_id=? AND e.event_id=? AND e.kind='artifact.published' AND e.subject_id=?
                         AND a.published=1 AND a.kind=? AND a.origin=? AND a.sha256=?""",
                    (run_id, pin["workspace_artifact_event"], ref, pin["kind"], pin["origin"], pin["sha256"]),
                ).fetchone()
            )
        else:
            current = conn.execute("SELECT 1 FROM events WHERE run_id=? AND event_id=? AND kind='v6.observation.added' "
                                   "AND json_extract(payload_json,'$.artifact_ref')=?", (run_id, pin["observation_event"], ref)).fetchone()
        if not current:
            raise StaleRevision("The publication or original input behind a delegated material changed")
