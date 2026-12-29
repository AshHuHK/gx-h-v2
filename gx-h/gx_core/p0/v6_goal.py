"""Question-first project admission, frozen Lead briefs and event-driven decisions."""

import json
import os
from pathlib import Path
import uuid

from ..artifacts.tabular import parsed_content_type
from .. import budgets
from ..artifacts import ArtifactService
from ..domain import clock, ids, machines
from ..errors import (
    ArtifactHashMismatch, ArtifactNotFound, CapabilityNotApproved, ContentHashMismatch,
    SchemaInvalid, StaleRevision, VersionImmutable,
)
from ..persistence import records, store
from . import capability_wait, catalog_survey, harness_policy, intent, module_methods, research_dialogue, research_window

INSTANCE_ID = "gx.v6.instance"
ACTOR = "gx-v6"
ACTIVE_TASKS = ("PENDING", "READY", "CLAIMED", "RUNNING", "BLOCKED", "RETRYABLE", "SUBMITTED", "VALIDATING")

def effort_guidance_for(effort_level: str | None) -> str:
    return harness_policy.effort_guidance_for(effort_level)


def effort_targets_for(effort_level: str | None) -> dict[str, int | bool | str | None]:
    return harness_policy.effort_targets_for(effort_level)


def short_consultation_guidance(*, use_native_subagent: bool, can_open_module: bool, role: str = "lead") -> str:
    """Shared commitment-based delegation guidance for Lead and L1 module seats (Experiment B)."""
    base = (
        "Complete routine short checks, format inspections, original lookups, and familiar steps directly "
        "in the current thread without any waiver reason. Delegate only when independent judgment, "
        "context isolation, heavy parallel reading, or parallel deliverables genuinely add value; "
        "prefer continuing an existing owner when one already covers the thread. "
        "Invoke gx_flag_counterevidence only if inspecting originals or calibration tables reveals "
        "substantive counterevidence such as a sample/label swap or measurement error."
    )
    if use_native_subagent and can_open_module:
        return (
            base
            + " When delegation is warranted, use a Codex native subagent for lightweight same-pool checks "
            "or gx_open_module for stage Leads (L1), independent compute/parallel routes, cross-pool "
            "specialists, or context-independent blind review."
        )
    if use_native_subagent:
        return (
            base
            + " When delegation is warranted, use a Codex native subagent with authorized refs for "
            "independent or parallel same-pool checks."
        )
    if can_open_module:
        return (
            base
            + " When delegation is warranted, use gx_open_module (or consultation_kind='consultation' "
            "for isolated short lookups with zero GPU quota and no six-field report)."
        )
    return ""


MATERIAL_INPUT_FIELDS = frozenset({"path", "role", "sha256", "acquisition", "media_type", "object_type"})
_DISCOVERY_RANKING_MODES = frozenset({"legacy", "a2"})
_DISCOVERY_LAYOUT_MODES = frozenset({"legacy", "a3"})


def _validate_discovery_modes(spec):
    if "discovery_ranking_mode" in spec:
        val = spec["discovery_ranking_mode"]
        if type(val) is not str or val not in _DISCOVERY_RANKING_MODES:
            raise SchemaInvalid("discovery_ranking_mode must be 'legacy' or 'a2'")
    if "discovery_layout_mode" in spec:
        val = spec["discovery_layout_mode"]
        if type(val) is not str or val not in _DISCOVERY_LAYOUT_MODES:
            raise SchemaInvalid("discovery_layout_mode must be 'legacy' or 'a3'")


def cli_spec(args):
    raw = json.loads(args.goal_config.read_text()) if args.goal_config else {}
    allowed = {
        "project",
        "run_budget",
        "workspace_budget",
        "budget_profile",
        "turn_token_budget",
        "initial_job_limit",
        "closing_terms",
        "research_window",
        "research_effort",
        "research_modules",
        "prospective_opening",
        "branch_delegation",
        "evidence_policy",
        "historical_replay",
        "module_policy",
        "max_parallel_roots",
        "input_files",
        "capabilities",
        "capability_options",
        "capability_collections",
        "plugins",
        "workspace",
        "intent_items",
        "budget_pool_policy",
        "method_scope_policy",
        "report_export_policy",
        "disabled_capabilities",
        "paused_capabilities",
        "feature_flags",
        "discovery_ranking_mode",
        "discovery_layout_mode",
        "project_drafts",
        "project_draft_sharing",
        "workspace_api",
    }
    if not isinstance(raw, dict) or set(raw) - allowed:
        raise SchemaInvalid("Goal config accepts only " + ", ".join(sorted(allowed)))
    spec = {"project": "gx-research", **raw, "mode": "goal", "objective": args.goal}
    _validate_discovery_modes(spec)
    if getattr(args, "historical_replay", False):
        spec["historical_replay"] = True
    if getattr(args, "workspace_api", False) and not spec.get("historical_replay"):
        spec["workspace_api"] = 1
    files = raw.get("input_files", [])
    if not isinstance(files, list):
        raise SchemaInvalid("input_files must be an array")
    base = args.goal_config.resolve().parent if args.goal_config else Path.cwd()
    if "project_drafts" in raw or "project_draft_sharing" in raw:
        from . import project_drafts
        if "project_draft_sharing" in raw:
            spec["project_draft_sharing"] = project_drafts.validate_sharing_config(raw["project_draft_sharing"])
        if "project_drafts" in raw:
            spec["project_drafts"] = project_drafts.admit_grants(None, spec, base=base, verify_live=False)
    prepared = []
    acquisition_files = {}
    for entry in files:
        if (
            not isinstance(entry, dict)
            or not isinstance(entry.get("path"), str)
            or set(entry) - MATERIAL_INPUT_FIELDS
        ):
            raise SchemaInvalid("A material is {path, role?, sha256?, acquisition?, media_type?, object_type?}")
        material = dict(entry)
        if material.get("object_type") is not None:
            from ..capabilities import contract as capability_contract
            material["object_type"] = capability_contract.validate_object_type(
                material["object_type"], where=f"input_files[{len(prepared)}].object_type"
            )
        elif "object_type" in material:
            material.pop("object_type")
        if "acquisition" in material:
            descriptor = material.pop("acquisition")
            if getattr(args, "command", None) != "research" or not isinstance(descriptor, str) or not descriptor:
                raise SchemaInvalid("Supply an acquisition descriptor path to research")
            acquisition_files[str(len(prepared))] = str((base / descriptor).resolve())
        prepared.append({**material, "path": str((base / entry["path"]).resolve())})
    if acquisition_files:
        spec["material_acquisitions"] = acquisition_files
    prepared.extend({"path": str(p.resolve())} for p in args.input or ())
    spec["input_files"] = prepared
    effort = getattr(args, "research_effort", None)
    if effort is not None:
        if "research_effort" in raw and raw["research_effort"] != effort:
            raise SchemaInvalid("Conflicting research efforts in Goal config and command line")
        spec["research_effort"] = effort
    if args.capability:
        if "capabilities" in raw:
            raise SchemaInvalid("Select capabilities in the config or on the command line")
        spec["capabilities"] = args.capability
    if getattr(args, "command", None) == "research" and not spec.get("historical_replay"):
        from .capability_views import DISCOVERY_POLICY
        from . import pi_method_scope
        spec["discovery_policy"] = DISCOVERY_POLICY
        spec["harness_policy"] = harness_policy.VERSION
        spec.setdefault("method_scope_policy", pi_method_scope.POLICY_WORKING_PLAN)
    return spec


def start(conn, spec, *, run_key, current):
    from ..capabilities import registry
    from ..plugins import goal as goal_plugins
    from ..plugins.runtime import Bound
    from ..orchestration import service
    from ..orchestration.hooks import DEFAULT_HOOKS, basic_research_start
    from . import operator, workspace
    from .cli import initial_action
    from .driver import context, snapshot

    if "research_window" in spec:
        research_window.validate(spec["research_window"])
    _validate_discovery_modes(spec)
    if "workspace_api" in spec:
        wapi = spec["workspace_api"]
        if type(wapi) is not int or wapi not in (0, 1):
            raise SchemaInvalid("workspace_api must be integer 0 or 1")
    if "closing_terms" in spec:
        from . import research_closeout
        if not harness_policy.enabled(spec):
            raise SchemaInvalid("closing_terms requires the current research Goal")
        research_closeout.validate_terms(spec["closing_terms"], spec.get("input_files", []))
    if "initial_job_limit" in spec:
        limit = spec["initial_job_limit"]
        if type(limit) is not int or limit < 0:
            raise SchemaInvalid("initial_job_limit must be a nonnegative integer")
    if "workflow" in spec:
        raise SchemaInvalid("A goal-only run selects capabilities; its scientific recipe starts empty")
    ctx = context(conn)
    files = []
    for item in spec.get("input_files", []):
        path = Path(item["path"]).resolve()
        if service._forbidden(path) is not None:
            raise SchemaInvalid("Input material is outside the allowed input scope")
        observed = ids.sha256_of_file(path)
        if "sha256" in item and item["sha256"] != observed:
            raise VersionImmutable("Authorized material differs from its configured SHA-256")
        files.append({**item, "path": str(path), "sha256": observed})
    from . import project_drafts
    draft_grants = project_drafts.admit_grants(conn, spec, verify_live=not bool(current))
    if current:
        prior = store.loads(current, "inputs_json")
        if "prospective_opening" in spec and spec["prospective_opening"] != prior["inputs"]["p0_spec"].get("prospective_opening"):
            raise VersionImmutable("This run key already fixed its prospective opening")
        if "research_window" in spec and spec["research_window"] != prior["inputs"]["p0_spec"].get("research_window"):
            raise VersionImmutable("This run key already fixed its research window")
        if "evidence_policy" in spec:
            from . import v621_policy
            if v621_policy.for_start(spec) != prior["inputs"].get("evidence_policy", v621_policy.LEGACY):
                raise VersionImmutable("This run key already fixed its evidence policy")
        prior_spec = prior["inputs"].get("p0_spec") or {}
        if ("project_draft_sharing" in spec) != ("project_draft_sharing" in prior_spec) or (
            spec.get("project_draft_sharing") != prior_spec.get("project_draft_sharing")
        ):
            raise VersionImmutable("This run key already fixed its project draft sharing policy")
        if "project_draft_sharing" not in spec and (
            ("project_drafts" in spec) != ("project_drafts" in prior_spec)
            or (draft_grants is not None and draft_grants != prior["inputs"].get("project_drafts"))
        ):
            raise VersionImmutable("This run key already fixed its project drafts")
        for mode_key, mode_label in (
            ("discovery_ranking_mode", "discovery ranking mode"),
            ("discovery_layout_mode", "discovery layout mode"),
        ):
            if (mode_key in spec) != (mode_key in prior_spec):
                raise VersionImmutable(f"This run key already fixed its {mode_label}")
            if mode_key in spec and spec[mode_key] != prior["inputs"].get(mode_key, "legacy"):
                raise VersionImmutable(f"This run key already fixed its {mode_label}")
        if len(files) != len(prior["files"]) or any(a["sha256"] != b["sha256"] for a, b in zip(files, prior["files"])):
            raise VersionImmutable("This run key granted different material bytes; supply a new run key")
        if any(a.get("object_type") != b.get("object_type") for a, b in zip(files, prior["files"])):
            raise VersionImmutable("This run key already fixed its material object_type declarations")
        if "workspace_api" in spec and int(spec["workspace_api"]) != int(prior["inputs"].get("workspace_api", 0)):
            raise VersionImmutable("This run key already fixed its workspace_api version")
        return snapshot(conn, current["run_id"])

    if spec.get("predecessor"):
        from . import successor
        successor.verify_admission(conn, run_key, spec)
    requested = spec.get("capabilities")
    if requested is not None and (
        not isinstance(requested, list)
        or any(not isinstance(k, str) for k in requested)
        or len(requested) != len(set(requested))
    ):
        raise SchemaInvalid("capabilities must be a list of distinct, versioned methods")
    from . import v62_catalog, v621_policy

    from . import capability_views
    resolved_site = capability_views.resolve_site_collections()
    method_scope, group_collections = capability_views._expand_scope_with_groups(spec, resolved_site=resolved_site)
    policy = v621_policy.admit(spec)
    catalog_spec = ({**spec, **method_scope, "discovery_policy": capability_views.DISCOVERY_POLICY}
                    if method_scope is not None else spec)
    research_catalog = v62_catalog.for_start(catalog_spec)
    public, composition = goal_plugins.for_start(ctx, requested or [], spec.get("plugins", []),
                                                 module_catalog=research_catalog)
    if "prospective_opening" in spec:
        from . import v6_prospective
        v6_prospective.validate_opening(spec, public)
    draft_extra = {"project_drafts": draft_grants} if draft_grants is not None else {}
    inputs = {"p0": True, "mode": "goal", "p0_spec": {**spec, **draft_extra}, "capability_catalog": public, **draft_extra}
    has_explicit_budget = "budget_profile" in spec or bool(spec.get("historical_replay")) or bool(spec.get("predecessor"))
    explicit_budget_profile = spec["budget_profile"] if "budget_profile" in spec else "p0"
    if "budget_profile" in spec:
        inputs["budget_profile"] = explicit_budget_profile
    if harness_policy.enabled(spec):
        inputs["harness_policy"] = spec["harness_policy"]
        if not spec.get("historical_replay"):
            inputs["read_view_version"] = spec.get("read_view_version", "2")
    raw_wapi = spec.get("workspace_api")
    if raw_wapi is None and isinstance(spec.get("feature_flags"), dict):
        ff_wapi = spec["feature_flags"].get("workspace_api")
        if type(ff_wapi) is int and ff_wapi in (0, 1):
            raw_wapi = ff_wapi
        elif ff_wapi is True:
            raw_wapi = 1
    if raw_wapi == 1 and not spec.get("historical_replay"):
        inputs["workspace_api"] = 1
    if spec.get("harness_policy") == harness_policy.VERSION and method_scope is not None:
        from . import pi_method_scope
        inputs["pi_method_groups"] = pi_method_scope.freeze_groups(
            method_scope["capability_options"],
            public,
            collections=group_collections if group_collections is not None else resolved_site[1],
        )
        inputs["method_scope_policy"] = pi_method_scope.for_start(spec)
        if spec.get("disabled_capabilities") or spec.get("paused_capabilities"):
            inputs["pi_disabled_capabilities"] = pi_method_scope.freeze_disabled(
                spec.get("disabled_capabilities"), spec.get("paused_capabilities"), inputs["pi_method_groups"]
            )
    elif "method_scope_policy" in spec or spec.get("disabled_capabilities") or spec.get("paused_capabilities"):
        from . import pi_method_scope
        if "method_scope_policy" in spec:
            inputs["method_scope_policy"] = pi_method_scope.for_start(spec)
        if spec.get("disabled_capabilities") or spec.get("paused_capabilities"):
            inputs["pi_disabled_capabilities"] = pi_method_scope.freeze_disabled(
                spec.get("disabled_capabilities"), spec.get("paused_capabilities"), {"*": []}
            )
    if spec.get("harness_policy") == harness_policy.VERSION and spec.get("discovery_policy") == catalog_survey.POLICY:
        from . import pi_quantities
        inputs["pi_quantity_policy"] = pi_quantities.POLICY
    if method_scope is not None:
        inputs.update(method_scope=method_scope, discovery_policy=capability_views.DISCOVERY_POLICY)
    inputs["evidence_policy"] = policy
    from . import budget_pool
    pool_policy = budget_pool.for_start(spec)
    if pool_policy == budget_pool.POLICY or "budget_pool_policy" in spec:
        inputs["budget_pool_policy"] = pool_policy
    if "report_export_policy" in spec:
        export_policy = spec["report_export_policy"]
        if export_policy not in (None, "gx.report_export/1", "gx.report_export/2"):
            raise SchemaInvalid("report_export_policy must be gx.report_export/1 or gx.report_export/2")
        if export_policy:
            inputs["report_export_policy"] = export_policy
    elif not spec.get("historical_replay"):
        inputs["report_export_policy"] = "gx.report_export/2"
    if spec.get("historical_replay"):
        inputs["study_class"] = "historical_replay"
    from . import capability_summary as _cap_summary
    if "discovery_ranking_mode" in spec:
        inputs["discovery_ranking_mode"] = spec["discovery_ranking_mode"]
    elif not spec.get("historical_replay"):
        inputs["discovery_ranking_mode"] = _cap_summary.DEFAULT_RANKING_MODE
    if "discovery_layout_mode" in spec:
        inputs["discovery_layout_mode"] = spec["discovery_layout_mode"]
    elif not spec.get("historical_replay"):
        inputs["discovery_layout_mode"] = _cap_summary.DEFAULT_LAYOUT_MODE
    if research_catalog is not None:
        inputs["research_catalog"] = research_catalog
        inputs["research_evidence_version"] = "gx.research.v6.2b.1"
    action = initial_action(spec, basic_research_start(spec))

    def bootstrap(rid):
        first = workspace.bootstrap_action(conn, rid, action)
        if first["items"]:
            mid = str(uuid.uuid5(uuid.NAMESPACE_URL, "gx-p0-bootstrap/" + rid))
            if operator.apply_bootstrap(conn, rid, first, mid).get("status") != "committed":
                raise SchemaInvalid("Initial Goal did not commit")
        # Package-owned methods require an exact saved composition in the Job owner;
        # a workspace registration on its own does not grant them to this Run.
        from .manifest import check_capability

        for entry in public:
            cap = entry["capability_version"]
            check_capability(conn, rid, cap)
            registry.resolve(conn, cap, run_id=rid)
        run = conn.execute("SELECT * FROM runs WHERE run_id=?", (rid,)).fetchone()
        objective = intent.read_item(conn, rid, "objective")
        if objective["value"] != spec["objective"]:
            raise SchemaInvalid("This workspace already has a different project Goal; use its Intent editor")
        refs = [f["artifact_ref"] for f in store.loads(run, "inputs_json")["files"]]
        if None in refs:
            raise SchemaInvalid("Goal inputs must fit the immutable input artifact size bound")
        limits = budgets.state(conn, run["budget_ref"])["limits"]
        conn.execute(
            "INSERT INTO v6_goals(run_id,goal,goal_version,capabilities_json,materials_json,limits_json) "
            "VALUES(?,?,?,?,?,?)",
            (
                rid,
                objective["value"],
                objective["version"],
                store._j({k["capability_version"]: k["portable_sha256"] for k in public}),
                store._j(refs),
                store._j(limits),
            ),
        )
        from . import pi_materials
        pi_materials.publish_specification(conn, rid, objective["version"], objective["value"])
        if spec.get("predecessor"):
            from . import research_handoff
            research_handoff.record_transfer(conn, rid, spec["predecessor"], store.loads(run, "inputs_json")["files"])
        for state in ("PLANNING", "ACTIVE"):
            store.transition(
                conn,
                machine="run",
                subject_id=rid,
                to_state=state,
                actor=ACTOR,
                reason="Human Goal authorized; a Lead decision is required",
                evidence_level="EXECUTION_OBSERVED",
            )
        # The opening Lead brief must already contain each granted original's source.
        if spec.get("material_acquisitions"):
            from .v62_outputs import ingest_measurement
            materials = store.loads(run, "inputs_json")["files"]
            for index, descriptor in spec["material_acquisitions"].items():
                material = materials[int(index)]
                ingest_measurement(conn, rid, source=None, scope="run", path=None, metadata_path=Path(descriptor),
                                   actor=operator.local_context(conn).actor, artifact_ref=material["artifact_ref"],
                                   expected_sha256=material["sha256"])
        ensure_task(conn, rid)

    start_args = {
        "objective": spec["objective"],
        "project_ref": spec["project"],
        "inputs": inputs,
        "input_files": files,
        "idempotency_key": workspace.start_key(spec["project"], run_key),
    }
    if has_explicit_budget:
        start_args["budget_profile"] = explicit_budget_profile
    outcome = service.run_start(
        ctx,
        start_args,
        prepare_p0=bootstrap,
        plugin_binding=Bound(DEFAULT_HOOKS, composition),
        workspace_key=run_key,
    )
    return snapshot(conn, outcome["run_id"])


def _is_json_artifact(meta):
    # The first MIME parameter is the declared type. get_content_type() invents
    # a default for an empty header, hiding the filename fallback of older records.
    raw = meta["media_type"]
    media = parsed_content_type(raw).get_params()[0][0].lower() if raw else ""
    return media == "application/json" or media.endswith("+json") or (
        not media and Path(meta["rel_path"]).suffix.lower() == ".json"
    )


def record_observation(conn, run_id, artifact_ref, *, source, scope="run", observation=None, acquisition=None, prepared_identity=None, acquired_receipt=None):
    """Record a citation to verified, run-local material in its original media type."""
    assets = ArtifactService(conn)
    meta = assets.describe(artifact_ref)
    if meta["run_id"] != run_id or not source or not isinstance(source, str):
        raise SchemaInvalid("The observation needs a run-local artifact and a source ID")
    if (
        scope != "run"
        and not conn.execute(
            "SELECT 1 FROM v6_branches WHERE run_id=? AND branch_id=?", (run_id, scope)
        ).fetchone()
    ):
        raise SchemaInvalid("The observation scope is unknown in this run")
    if _is_json_artifact(meta):
        content = assets.read_json(artifact_ref)
        if observation is not None and ids.canonical_json(observation) != ids.canonical_json(content):
            raise SchemaInvalid("The proposed observation differs from its artifact")
    elif observation is not None:
        raise SchemaInvalid("A non-JSON observation is registered by its immutable artifact reference")
    else:
        verified = assets.verify(artifact_ref)
        if not verified["ok"]:
            raise SchemaInvalid("Observation bytes differ from the registered artifact", details=verified)
    payload = {"source": source, "artifact_ref": artifact_ref, "scope": scope, "sha256": meta["sha256"]}
    if acquired_receipt is not None:
        provenance = acquired_receipt.get("archive_job") or {}
        if (meta["job_id"] != provenance.get("job_id") or acquired_receipt.get("artifact_ref") != artifact_ref
                or acquired_receipt.get("sha256") != meta["sha256"]):
            raise SchemaInvalid("The acquisition receipt belongs to a different Job output")
        payload["acquisition"] = acquired_receipt
    elif acquisition is not None:
        from . import v62_outputs
        payload["acquisition"] = v62_outputs.acquisition_receipt(conn, run_id, artifact_ref, acquisition, scope=scope,
                                                                      source_id=source, prepared_identity=prepared_identity)

    def save(tx):
        eid = store.append_event(
            tx,
            run_id=run_id,
            actor=ACTOR,
            kind="v6.observation.added",
            subject_kind="source",
            subject_id=source,
            evidence_level="EXECUTION_OBSERVED",
            payload=payload,
        )
        return {"event_id": eid, **payload}

    from .v62_outputs import acquisition_activity, observation_identity
    activity = acquisition_activity(payload.get("acquisition", {}).get("dependencies", {}))
    key, _ = observation_identity(conn, run_id, scope, source, activity)
    return store.run_idempotent(conn, key, "v6.observation", payload, save)[0]


def supplement(conn, run_id, source_id):
    from .science_inputs import _document

    document = _document(conn, run_id, source_id)
    source = conn.execute("SELECT kind,origin,blob_artifact_ref,blob_sha256 FROM sources WHERE namespace=? AND source_id=?",
                          (run_id, source_id)).fetchone()
    cited = document["provenance"].get("source_ref")
    original = source["blob_artifact_ref"]
    if isinstance(cited, str) and cited:
        parent = conn.execute("""SELECT artifact_ref FROM artifacts WHERE run_id=? AND artifact_ref=? AND published=1
            UNION SELECT coalesce(blob_artifact_ref,json_extract(provenance_json,'$.review_artifact_ref'))
            FROM sources WHERE namespace=? AND source_id=?""", (run_id, cited, run_id, cited)).fetchone()
        original = parent[0] if parent else None
    from ..artifacts.service import document_origin
    if original:
        origin = document_origin([original], activity_id=source_id)
    elif source["origin"] == "human_input" and source["kind"] == "operator_note" and not cited:
        origin = document_origin([], activity_id=source_id)
    else:
        origin = {"kind": "UNKNOWN", "reason_code": "ORIGIN_UNPROVEN", "history_complete": False}
    assets = ArtifactService(conn)
    with store.transaction(conn):
        out = assets.publish_bytes(
            namespace=run_id + "/sources",
            rel_path=source_id + ".json",
            kind="operator_source",
            data=ids.canonical_json(document),
            run_id=run_id,
            actor="operator",
            media_type="application/json",
            provenance={"source_id": source_id},
            evidence_origin=origin,
            origin="INGEST",
        )
        assets.discard_on_rollback(out)
        record_observation(conn, run_id, out.artifact_ref, source=source_id)
        conn.execute(
            "UPDATE sources SET provenance_json=json_set(provenance_json,'$.review_artifact_ref',?), "
            "blob_artifact_ref=CASE WHEN blob_sha256 IS NULL THEN coalesce(blob_artifact_ref,?) ELSE blob_artifact_ref END, "
            "blob_sha256=CASE WHEN blob_artifact_ref IS NULL THEN coalesce(blob_sha256,?) ELSE blob_sha256 END "
            "WHERE source_id=?",
            (out.artifact_ref, out.artifact_ref, out.sha256, source_id),
        )
    return {"artifact_ref": out.artifact_ref, "review_status": "pending"}


def instance(conn, rid, checkpoint):
    """Resolve the execution checkpoint against this Run's exact immutable graph revision."""
    if checkpoint.workflow_id != INSTANCE_ID:
        raise VersionImmutable("Goal execution checkpoint has an unknown representation")
    row = conn.execute(
        "SELECT version,sha256,graph_json FROM v6_graph_versions WHERE run_id=? AND version=?",
        (rid, checkpoint.workflow_version),
    ).fetchone()
    if row is None or checkpoint.state.get("head") != {"version": row["version"], "sha256": row["sha256"]}:
        raise VersionImmutable("Goal checkpoint has no matching version and digest")
    graph = store.loads(row, "graph_json")
    if ids.sha256_of_obj(graph) != row["sha256"]:
        raise VersionImmutable("Goal execution graph bytes differ from its pinned digest")
    return graph


def _private_claim(scope, module_branches):
    return scope.startswith("module:") or scope.removeprefix("branch:") in module_branches


def _claim_versions(conn, rid, module_branches, before=None):
    """Index aliases by their first signed revision and canonical ID, per hypothesis."""
    from . import v6_claims

    source, bound, params = "hypotheses h", "", ()
    if before is not None:
        # Start with the changed hypotheses so SQLite seeks each bounded revision range.
        source = "json_each(?) stop CROSS JOIN hypotheses h ON h.hypothesis_id=stop.key"
        bound = "AND r.revision<stop.value"
        params = (store._j(before),)
    versions = {}
    for row in conn.execute(f"""
        SELECT r.hypothesis_id, r.revision, r.proposal_id,
               json_extract(r.document_json,'$.decision_scope') AS scope,
               json_extract(r.document_json,'$.claim_revision_id') AS revision_id,
               json_extract(r.document_json,'$.claim_ref') AS claim_ref,
               json_extract(r.document_json,'$.originating_claim_ref') AS origin
        FROM {source} JOIN hypothesis_revisions r ON r.hypothesis_id=h.hypothesis_id {bound}
        WHERE h.run_id=? AND json_extract(r.document_json,'$.schema')=?
    """, (*params, rid, v6_claims.SCHEMA)):
        if not row["revision_id"] or not row["scope"] or _private_claim(row["scope"], module_branches):
            continue
        refs = versions.setdefault(row["hypothesis_id"], {})
        version = row["revision"], row["revision_id"]
        for ref in (row["revision_id"], row["proposal_id"], row["claim_ref"], row["origin"]):
            if ref:
                refs[ref] = min(version, refs.get(ref, version))
    return versions


def visible_claim_successors(conn, rid, visible_refs):
    """Follow a previously accepted watch only as far as this task's frozen grants."""
    from . import v62_lead

    successors = {}
    for refs in _claim_versions(conn, rid, v62_lead.branch_ids(conn, rid)).values():
        latest = max((version for version in refs.values() if version[1] in visible_refs), default=None)
        if latest:
            successors.update((ref, latest[1]) for ref, (rev, _) in refs.items() if rev < latest[0])
    return successors


def _events(conn, rid, after, budget_ref=None, *, prior_context=None):
    # A workspace-level change can have no run_id. Include only this account's
    # actual ancestry. Debits for ordinary model turns must not wake another turn.
    events = conn.execute(
        """
        WITH RECURSIVE accounts(ref) AS (
            SELECT coalesce(?, budget_ref) FROM runs WHERE run_id=?
            UNION SELECT b.parent_ref FROM budgets b JOIN accounts a ON b.budget_ref=a.ref
                  WHERE b.parent_ref IS NOT NULL
        )
        SELECT event_id,kind,subject_id,payload_json,new_revision,
            CASE WHEN kind='v6.claim.adopted' THEN (
                SELECT t.scope FROM v6_decisions d JOIN v6_decision_tasks t USING(task_id)
                WHERE d.run_id=events.run_id AND d.decision_ref=json_extract(events.payload_json,'$.decision_ref')
            ) END AS decision_scope FROM events
        WHERE event_id>? AND (
          (run_id=? AND (kind IN ('v6.node.settled','v6.observation.added','v6.intent.changed',
                                  'v6.claim.adopted','v6.route.revised','v6.decision.superseded','v6.prospective.opening_wait','v6.governing_version.adopted','v62.round.settled',
                                  'v62.claim.reassessed','v62.module.wake','v62.module.invalidated','v62.counterevidence.flagged','v621.material.assigned',
                                  'research.pi.feedback','research.pi.answered','research.capabilities.changed','research.catalog.updated','research.capability.ready','research.join.ready',
                                  'v625.prerequisite.missing','v625.prerequisite.blocked','v625.module.needs_guidance') OR
          (kind='pi.specification.published' AND json_extract(payload_json,'$.scope')='run') OR
          (kind='v6.node.waiting' AND (json_extract(payload_json,'$.funding_scope') IS NOT NULL
                                       OR json_extract(payload_json,'$.env_missing_scope') IS NOT NULL)) OR
          (kind IN ('v62.source.extracted','v62.source.reviewed') AND json_extract(payload_json,'$.scope')='run') OR
          (kind='run.transition' AND prev_state='PAUSED' AND json_extract(payload_json,'$.action')='continue')))
          OR (kind IN ('budget.tightened','budget.raised','budget.allotment_changed') AND
              subject_kind='budget' AND subject_id IN (SELECT ref FROM accounts))
        ) ORDER BY event_id""",
        (budget_ref, rid, after, rid),
    ).fetchall()

    from . import v62_lead, v621_goal_scope

    version = v621_goal_scope.active(conn, rid)
    first = v621_goal_scope.start_cursor(conn, rid, version)
    module_branches = v62_lead.branch_ids(conn, rid) if events else set()
    if prior_context:
        from .macrocycle_assessment import withdrawal_changes
        events = sorted([*events, *withdrawal_changes(conn, rid, after, prior_context)], key=lambda e: e["event_id"])
    captured, before = [], {}
    for row in events:
        if row["event_id"] < first or not v621_goal_scope.applies(conn, rid, row, store.loads(row, "payload_json"), version):
            continue
        if row["kind"] in (research_dialogue.FEEDBACK, research_dialogue.ANSWER):
            item = store.loads(row, "payload_json")
            if item["scope"].startswith("module:") and item.get("asking_scope") != "run":
                continue
        if row["kind"] in {"v6.claim.adopted", "v62.claim.reassessed"}:
            payload = store.loads(row, "payload_json")
            # A legacy adoption can identify its task without identifying its scope.
            # Recover ownership *before* testing visibility or indexing any ancestors.
            scope = payload.get("scope") or row["decision_scope"]
            if not scope or _private_claim(scope, module_branches) or payload.get("branch_id") in module_branches:
                continue
            payload["scope"] = scope
            if scope.startswith("branch:"):
                payload.setdefault("branch_id", scope.removeprefix("branch:"))
            row = {**dict(row), "payload_json": store._j(payload)}
            if (row["new_revision"] or 0) > 1:
                hid = row["subject_id"]
                before[hid] = max(before.get(hid, 0), row["new_revision"])
        elif module_branches and v62_lead.internal_event(row, module_branches):
            continue
        captured.append(row)
    if before:
        versions = _claim_versions(conn, rid, module_branches, before)
        for row in captured:
            if row["kind"] in {"v6.claim.adopted", "v62.claim.reassessed"}:
                # Never add historical aliases to the event payload or evidence grants.
                row["_claim_versions"] = versions.get(row["subject_id"], {})
    return captured


def _matches(row, watches, rid):
    payload = store.loads(row, "payload_json")
    kind = row["kind"]
    events = {
        "research.join.ready": set(),
        "v625.prerequisite.missing": set(),
        "v625.prerequisite.blocked": set(),
        "v625.module.needs_guidance": {"module_report"},
        capability_wait.READY: set(),
        catalog_survey.INVENTORY: set(),
        "research.capabilities.changed": set(),
        research_dialogue.ANSWER: set(),
        research_dialogue.FEEDBACK: set(),
        "v6.decision.superseded": set(),
        "v6.route.revised": set(),
        "v6.prospective.opening_wait": set(),
        "v6.governing_version.adopted": set(),
        "v62.module.invalidated": set(),
        "v6.intent.changed": {"goal_changed"},
        "v6.node.settled": {"evidence_added", "job_settled"},
        "v6.observation.added": {"evidence_added"},
        "v621.material.assigned": {"evidence_added"},
        "pi.specification.published": set(),
        "v6.claim.adopted": {"claim_changed"},
        "v62.claim.reassessed": {"claim_changed"},
        "v62.round.settled": set(),
        "v62.module.wake": {"module_report"},
        "v62.counterevidence.flagged": {"evidence_added"},
        "v62.source.extracted": {"evidence_added"},
        "v62.source.reviewed": {"evidence_added"},
        "run.transition": {"operator_reopened"},
    }.get(kind, {"budget_changed"})
    subjects = {
        "run",
        rid,
        row["subject_id"],
        payload.get("node_id"),
        payload.get("branch_id"),
        payload.get("scope"),
        payload.get("result_ref"),
        payload.get("artifact_ref"),
        payload.get("claim_revision_id"),
        payload.get("claim_ref"),
        payload.get("key"),
    }
    if kind == "v6.intent.changed":
        subjects.update(item["item_id"] for item in payload["items"])
    if kind == "v62.module.wake":
        modules = payload.get("module_instance_ids", ())
        subjects.update(modules)
        subjects.update("module:" + instance for instance in modules)
    if "claim_changed" in events and isinstance(row, dict) and row.get("_claim_versions"):
        # Adoption and reassessment both advance the same linear, CAS-guarded head.
        # Different events in one batch can have different revision cutoffs.
        revision = row["new_revision"] or 0
        return any(w["event"] == "claim_changed" and (
            w["subject_ref"] in subjects or row["_claim_versions"].get(w["subject_ref"], (revision,))[0] < revision
        ) for w in watches)
    return any(w["event"] in events and w["subject_ref"] in subjects for w in watches)


def _branch_watch_hits(conn, rid, goal_version, events):
    """An active branch's last adopted watch can request one Run Lead judgment."""
    hits = {}
    if not events:
        return hits
    decisions = conn.execute(
        "SELECT d.decision_ref,d.receipt_json,t.scope,c.event_cursor,b.branch_id,"
        "json_extract(d.request_json,'$.decision.rationale') AS rationale FROM v6_decisions d "
        "JOIN v6_decision_tasks t USING(task_id) JOIN research_contexts c ON c.context_ref=t.context_ref "
        "JOIN v6_branches b ON b.run_id=d.run_id "
        "AND t.scope='branch:'||b.branch_id WHERE b.status='OPEN' AND d.rowid IN ("
        "SELECT max(x.rowid) FROM v6_decisions x JOIN v6_decision_tasks s USING(task_id) "
        "WHERE x.run_id=? AND s.goal_version=? AND s.scope LIKE 'branch:%' GROUP BY s.scope) "
        "ORDER BY b.branch_id", (rid, goal_version)
    )
    for decision in decisions:
        watches = store.loads(decision, "receipt_json")["reconsider_when"]
        for event in events:
            payload = store.loads(event, "payload_json")
            event_scope = payload.get("branch_id") or payload.get("scope") or "run"
            if (event["event_id"] <= decision["event_cursor"]
                    or event_scope not in ("run", decision["scope"], decision["branch_id"])
                    or payload.get("decision_ref") == decision["decision_ref"] and event["kind"] == "v6.claim.adopted"):
                continue
            matched = [w for w in watches if _matches(event, [w], rid)]
            if matched:
                hits.setdefault(event["event_id"], []).append({
                    "scope": decision["scope"], "branch_id": decision["branch_id"],
                    "decision_ref": decision["decision_ref"], "previous_rationale": decision["rationale"],
                    "matched_watches": matched,
                })
    return hits


def _operator_evidence(conn, rid, row):
    if row["kind"] != "v6.observation.added":
        return False
    return conn.execute(
        "SELECT 1 FROM sources WHERE namespace=? AND source_id=? AND origin='human_input' "
        "AND kind='operator_note' AND json_extract(provenance_json,'$.review_artifact_ref')=?",
        (rid, row["subject_id"], store.loads(row, "payload_json")["artifact_ref"]),
    ).fetchone() is not None


def _own_committed_run_counterevidence(conn, rid, row, payload):
    """Deduplicate a wake after the deciding seat acknowledged this correction version."""
    if row["kind"] != "v62.counterevidence.flagged":
        return False
    if payload.get("parent_scope") != "run":
        return False
    p_thread = payload.get("parent_thread_id")
    p_turn = payload.get("parent_turn_id")
    if not p_thread or not p_turn:
        return False
    dec = conn.execute(
        "SELECT d.request_json, d.receipt_json, c.event_cursor "
        "FROM v6_decisions d "
        "JOIN v6_decision_tasks t USING(task_id) "
        "JOIN research_contexts c ON c.context_ref=d.context_ref "
        "WHERE d.run_id=? AND t.scope='run' AND d.thread_id=? AND d.turn_id=? "
        "ORDER BY d.rowid DESC LIMIT 1",
        (rid, p_thread, p_turn),
    ).fetchone()
    if dec is None:
        return False
    dec_ev = json.loads(dec["receipt_json"] or "{}").get("event_id")
    if not (isinstance(dec_ev, int) and int(row["event_id"]) < dec_ev):
        return False
    from . import v62_reports
    return v62_reports.counterevidence_reached_decision_seat(
        conn, rid, event_id=row["event_id"], flag_ref=payload.get("flag_ref") or row["subject_id"], thread_id=p_thread)



def _run_wakes(conn, rid, prior, events):
    watches = store.loads(prior, "receipt_json")["reconsider_when"]
    for row in events:
        if row["kind"] == "evidence.withdrawal.observed":
            return True
        if row["kind"] == "v6.prospective.opening_wait":
            from . import v6_prospective
            if v6_prospective.opening_pending(conn, rid):
                return True
            continue
        payload = store.loads(row, "payload_json")
        if _own_committed_run_counterevidence(conn, rid, row, payload):
            continue
        if row["kind"] == "v6.node.waiting" and (payload.get("funding_scope") or payload.get("env_missing_scope")):
            return True
        if row["kind"] == "v6.route.revised":
            # An unbound question without a specific wait, or a reopened route, needs a fresh decision.
            if payload.get("needs_decision"):
                return True
            continue
        if row["kind"] == "v6.governing_version.adopted":
            has_inflight = (
                conn.execute(
                    "SELECT 1 FROM v6_nodes WHERE run_id=? AND status IN ('PENDING','RUNNING','CANCEL_REQUESTED') LIMIT 1",
                    (rid,),
                ).fetchone()
                is not None
                or conn.execute(
                    "SELECT 1 FROM v62_modules WHERE run_id=? AND status='OPEN' LIMIT 1",
                    (rid,),
                ).fetchone()
                is not None
            )
            if not has_inflight:
                return True
            continue
        if row["kind"] == capability_wait.READY:
            return True
        if row["kind"] in (catalog_survey.INVENTORY, "research.capabilities.changed") and capability_wait.all_parked(conn, rid):
            continue
        if row["kind"] == "v6.claim.adopted" and payload.get("decision_ref") == prior["decision_ref"]:
            continue
        if (
            row["kind"] == "research.capabilities.changed"
            and payload.get("atomic_selection")
            and payload.get("decision_ref") == prior["decision_ref"]
        ):
            continue
        if prior["survey_cursor"] is not None and row["kind"] in catalog_survey.UPDATES:
            return True
        if (row["kind"] in {"research.join.ready", research_dialogue.FEEDBACK, research_dialogue.ANSWER, "research.capabilities.changed", "v62.module.wake", "v62.module.invalidated", "v62.counterevidence.flagged", "v621.material.assigned", "v625.prerequisite.missing", "v625.prerequisite.blocked", "v625.module.needs_guidance"} or _operator_evidence(conn, rid, row)
                or (row["kind"] == "v6.intent.changed" and (
                    "affected_scopes" not in payload or "run" in (payload.get("affected_scopes") or ())
                ))
                or row["kind"] == "v6.decision.superseded" and payload.get("scope") == "run"
                or row["kind"] == "v62.round.settled" and payload.get("reconsider")
                or row["kind"] == "v62.claim.reassessed" and payload.get("critical_counterevidence")
                or _matches(row, watches, rid)):
            return True
    return bool(_pending_brief_corrections(conn, rid, prior))


def _empty_branch_opening_wake_event(conn, rid, prior):
    """Wake the Lead once after an open_branch-only decision with omitted reconsider_when and zero in-flight work."""
    if not prior:
        return None
    receipt = store.loads(prior, "receipt_json")
    if receipt.get("outcome") != "adopted":
        return None
    dec_ev = receipt.get("event_id")
    if type(dec_ev) is not int:
        return None
    from . import v624_operations

    request = store.loads(prior, "request_json")
    orig = request.get("original_decision")
    if not isinstance(orig, dict):
        return None
    try:
        norm_orig = v624_operations.normalize_unambiguous_aliases(orig)
    except Exception:
        norm_orig = orig
    if "reconsider_when" in norm_orig:
        return None
    ops = [
        item.get("spec")
        for item in (receipt.get("resolved_ops") or ())
        if isinstance(item, dict) and isinstance(item.get("spec"), dict)
    ]
    opened_branches = [op.get("branch") for op in ops if op.get("op") == "open_branch" and op.get("branch")]
    if not opened_branches:
        return None
    if any(op.get("op") in ("add_node", "close_run") for op in ops):
        return None
    if any(op.get("op") == "open_intent" and op.get("wake_condition") for op in ops):
        return None
    marks = ",".join("?" for _ in opened_branches)
    if (
        conn.execute(
            f"SELECT 1 FROM v6_branches WHERE run_id=? AND status='OPEN' AND branch_id IN ({marks}) LIMIT 1",
            (rid, *opened_branches),
        ).fetchone()
        is None
    ):
        return None
    has_inflight = (
        conn.execute(
            "SELECT 1 FROM v6_nodes WHERE run_id=? AND status IN ('PENDING','RUNNING','CANCEL_REQUESTED') LIMIT 1",
            (rid,),
        ).fetchone()
        is not None
        or conn.execute(
            "SELECT 1 FROM v62_modules WHERE run_id=? AND status='OPEN' LIMIT 1",
            (rid,),
        ).fetchone()
        is not None
    )
    if has_inflight:
        return None
    if capability_wait.pending(conn, rid):
        return None
    from . import v6_prospective
    if v6_prospective.opening_pending(conn, rid):
        return None
    return dec_ev


def _pending_brief_corrections(conn, rid, prior):
    """Find corrections omitted by the most recent adopted brief at this decision seat."""
    snapshot = conn.execute("""SELECT json_extract(snapshot_json,'$.substantive_counterevidence') AS contents,
        json_extract(snapshot_json,'$.goal_version') AS goal_version,
        (EXISTS(SELECT 1 FROM json_each(snapshot_json,'$.module_reports')
                WHERE json_array_length(value,'$.counterevidence')>0) OR
         EXISTS(SELECT 1 FROM json_each(snapshot_json,'$.module_report_index')
                WHERE json_array_length(value,'$.counterevidence')>0)) AS has_report_corrections
        FROM research_contexts WHERE context_ref=?""", (prior["context_ref"],)).fetchone()
    if not snapshot:
        return []
    from . import v62_reports
    version = snapshot["goal_version"]
    if snapshot["contents"]:
        items = json.loads(snapshot["contents"])
    elif snapshot["has_report_corrections"]:
        items = v62_reports.substantive_counterevidence(conn, rid, scope="run", goal_version=version,
                                                       through_cursor=prior["event_cursor"])
    else:
        return []
    return v62_reports.undelivered_corrections(conn, rid, "run", version, items)



def _open(conn, rid):
    marks = ",".join("?" for _ in ACTIVE_TASKS)
    return conn.execute(
        "SELECT t.task_id,t.status,t.attempt,t.lease_id,d.scope,d.goal_version,d.base_json,c.event_cursor,c.context_ref "
        "FROM v6_decision_tasks d JOIN tasks t USING(task_id) "
        "JOIN research_contexts c USING(context_ref) "
        f"WHERE d.run_id=? AND d.scope='run' AND t.status IN ({marks}) LIMIT 1",
        (rid, *ACTIVE_TASKS),
    ).fetchone()


def _unclaimed(conn, task):
    return (task["status"] == "READY" and not task["attempt"] and task["lease_id"] is None
            and not conn.execute("SELECT 1 FROM leases WHERE task_id=? LIMIT 1", (task["task_id"],)).fetchone())


def _refresh_due(prior, task, events):
    """Only new, visible observations can refresh a never-claimed Run task."""
    watches = {w.get("subject_ref") for w in store.loads(prior, "receipt_json")["reconsider_when"]
               if w["event"] == "job_settled"}
    for row in events:
        if row["event_id"] <= task["event_cursor"]:
            continue
        kind = row["kind"]
        if kind in {"budget.tightened", "budget.raised", "budget.allotment_changed",
                    "evidence.withdrawal.observed", "v62.counterevidence.flagged"}:
            return True
        if kind == "v62.claim.reassessed" and store.loads(row, "payload_json").get("critical_counterevidence"):
            return True
        if kind == "v6.node.settled" and row["subject_id"] in watches:
            if store.loads(row, "payload_json").get("decision_ref") == prior["decision_ref"]:
                return True
    return False


def _ready_task_stale_for_pi(conn, run_id, task):
    if task["status"] != "READY":
        return False
    rows = conn.execute(
        "SELECT kind, payload_json FROM events WHERE run_id=? AND event_id>? "
        "AND kind IN ('research.pi.feedback','research.pi.answered','v6.intent.changed','v625.module.needs_guidance') "
        "ORDER BY event_id",
        (run_id, task["event_cursor"]),
    ).fetchall()
    for row in rows:
        if row["kind"] != "v6.intent.changed":
            return True
        payload = store.loads(row, "payload_json")
        if "affected_scopes" not in payload or task["scope"] in (payload.get("affected_scopes") or ()):
            return True
    return False


def _latest(conn, rid):
    return conn.execute(
        "SELECT d.decision_ref,d.request_json,d.receipt_json,c.context_ref,c.event_cursor,c.version, "
        "t.goal_version, "
        "json_extract(c.snapshot_json,'$.catalog_discovery.through_event') AS survey_cursor FROM v6_decisions d "
        "JOIN research_contexts c USING(context_ref) JOIN v6_decision_tasks t USING(task_id) "
        "WHERE d.run_id=? AND t.scope='run' ORDER BY d.rowid DESC LIMIT 1",
        (rid,),
    ).fetchone()


def _brief(conn, run, goal, head, events, cursor, prior, *, branch_hits=None):
    from ..jobs import diagnostics
    from ..plugins import goal as goal_plugins
    from . import v6_claims, v6_jobs

    rid = run["run_id"]
    data = store.loads(run, "inputs_json")
    from . import pi_materials, v621_assignment, v621_policy, v62_sources
    files = [
        {
            "name": Path(f["path"]).name,
            **{k: f.get(k) for k in ("artifact_ref", "sha256", "role")},
            "read_with": v62_sources.material_read_tool(Path(f["path"]).name, origin=f.get("origin")),
        }
        for f in data["files"]
    ]
    current_policy = data["inputs"].get("evidence_policy") in v621_policy.GOVERNED
    if current_policy:
        for assigned in v621_assignment.for_lead(conn, rid, goal["goal_version"], cursor):
            if isinstance(assigned, dict) and "read_with" not in assigned:
                assigned = {
                    **assigned,
                    "read_with": v62_sources.material_read_tool(assigned.get("name"), origin=assigned.get("origin")),
                }
            files.append(assigned)
    from ..artifacts.service import attach_authorized_object_types
    files = attach_authorized_object_types(conn, rid, files)
    _file_refs = [m["artifact_ref"] for m in files if isinstance(m, dict) and isinstance(m.get("artifact_ref"), str)]
    if _file_refs:
        _marks = ",".join("?" for _ in _file_refs)
        _meta_by_ref = {
            r["artifact_ref"]: r
            for r in conn.execute(
                f"SELECT artifact_ref, media_type, rel_path FROM artifacts WHERE run_id=? AND artifact_ref IN ({_marks})",
                (rid, *_file_refs),
            )
        }
        for _item in files:
            _m = _meta_by_ref.get(_item.get("artifact_ref")) if isinstance(_item, dict) else None
            if _m is not None:
                _item.setdefault("media_type", _m["media_type"])
                if _item.get("read_with") == "gx_read_artifact":
                    _item.setdefault(
                        "read_views",
                        ["raw", "json_index", "json_pointer"] if _is_json_artifact(_m) else ["raw"],
                    )
    observations = []
    specs = pi_materials.specifications(conn, rid, goal["goal_version"], "run", cursor=cursor)
    refs = [item["artifact_ref"] for item in (*files, *specs)]
    for row in events:
        if row["kind"] in {"v6.route.revised", "research.join.ready", research_dialogue.ANSWER, research_dialogue.FEEDBACK, pi_materials.SPECIFICATION, "v621.material.assigned", "v6.prospective.opening_wait", "v6.governing_version.adopted", catalog_survey.INVENTORY, capability_wait.READY, "v625.prerequisite.missing", "v625.prerequisite.blocked", "v625.module.needs_guidance", "v62.counterevidence.flagged"}:
            continue  # Assignment already has an acquisition. An opening wait supplies no evidence.
        p = store.loads(row, "payload_json")
        ref = p.get("result_ref") or p.get("artifact_ref")
        facts = {
            "id": p.get("source", row["subject_id"]),
            "subject_ref": row["subject_id"],
            "event": row["kind"],
            "event_id": row["event_id"],
            "source_job_id": p.get("job_id"),
            "node_id": p.get("node_id"),
            "branch_id": p.get("branch_id"),
            "status": p.get("status"),
            "artifact_ref": ref,
        }
        if p.get("condition") and row["kind"] == "v6.node.settled":
            facts["condition"] = p["condition"]
        if p.get("dependency") and row["kind"] == "v6.node.settled":
            facts["dependency"] = p["dependency"]
        if p.get("failure") and row["kind"] == "v6.node.settled":
            facts["failure"] = p["failure"]
        if ref:
            meta = ArtifactService(conn).describe(ref)
            if meta["run_id"] != rid:
                raise SchemaInvalid("Observation artifact belongs to another run")
            facts["sha256"] = meta["sha256"]
            refs.append(ref)
            if row["kind"] == "v6.observation.added":
                refs.append(facts["id"])
            slim_on = os.environ.get("GX_STAGE62_CONTEXT_SLIM", "1").strip().lower() not in ("0", "false", "no")
            fallback = (
                {**v62_sources.read_descriptor(None, kind="sci_verification_receipt", proof_only=True),
                 "media_type": meta["media_type"], "bytes": meta["bytes"]}
                if meta.get("kind") == "sci_verification_receipt"
                else {
                    "read_with": "gx_read_artifact",
                    "media_type": meta["media_type"],
                    "bytes": meta["bytes"],
                    "read_views": ["raw", "json_index", "json_pointer"] if _is_json_artifact(meta) else ["raw"],
                }
            )
            is_large = meta["bytes"] > 32_768
            if ((not is_large) or (slim_on and meta["bytes"] <= 262_144 and row["kind"] == "v6.node.settled")) and _is_json_artifact(meta):
                try:
                    content = ArtifactService(conn).read_json(ref, expected_sha256=p.get("sha256") or meta["sha256"])
                    job = (
                        conn.execute(
                            """SELECT j.capability_id,j.capability_version,n.spec_json,j.submit_intent_json FROM jobs j
                               LEFT JOIN v6_nodes n ON n.run_id=j.run_id AND n.node_id=?
                               WHERE j.job_id=? AND j.run_id=?""",
                            (p.get("node_id",row["subject_id"]), p.get("job_id"), rid),
                        ).fetchone()
                        if row["kind"] == "v6.node.settled"
                        else None
                    )
                    projected_ok = False
                    if job:
                        binding = module_methods.for_spec(conn, rid, json.loads(job[2])) if job[2] else None
                        provider = None
                        provider_err = None
                        try:
                            provider = goal_plugins.method(
                                conn, rid, f"{job[0]}@{job[1]}", historical=True, module_binding=binding,
                            )
                        except VersionImmutable as exc:
                            provider_err = exc
                        if provider and provider.project:
                            proj_val = provider.project(content)
                            proj_b = len(json.dumps(proj_val, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
                            if (not is_large) or (proj_b < meta["bytes"] and proj_b <= 8_192):
                                content, projected_ok = proj_val, True
                        else:
                            intent_doc = json.loads(job[3]) if job[3] else {}
                            manifest_sha = intent_doc.get("manifest_sha256") if isinstance(intent_doc, dict) else None
                            if isinstance(manifest_sha, str) and manifest_sha:
                                from ..capabilities import contract as capability_contract, registry as cap_registry
                                bundle = cap_registry.load_bundle(conn, job[0], job[1], expected_sha256=manifest_sha)
                                if capability_contract.manifest_summary_projection(bundle["manifest"]) is not None:
                                    if slim_on:
                                        ok, proj_val = capability_contract.apply_bounded_display_summary(bundle["manifest"], content)
                                        if ok:
                                            content, projected_ok = proj_val, True
                                    else:
                                        content, projected_ok = capability_contract.apply_summary_projection(bundle["manifest"], content), True
                                    provider_err = None
                            if provider_err is not None:
                                raise provider_err
                    if is_large and not projected_ok:
                        facts.update(fallback)
                    else:
                        facts["observation"] = content
                except (
                    ArtifactHashMismatch, ArtifactNotFound, CapabilityNotApproved, ContentHashMismatch,
                    OSError, SchemaInvalid, VersionImmutable,
                ) as exc:
                    if not current_policy:
                        raise
                    facts["unavailable"] = {"reason": getattr(exc, "code", "IO_ERROR"),
                                            "recovery": "Restore the cited bytes and verify their digest"}
            else:
                facts.update(fallback)
            from . import v621_metrics
            if current_policy:
                if row["kind"] == "v6.node.settled":
                    stats = []
                    metrics = v621_metrics.from_output(conn, rid, ref, evidence_summary=stats)
                    if stats:
                        facts["evidence_summary"] = stats
                    if metrics:
                        if data["inputs"].get("evidence_policy") in v621_policy.TYPED:
                            facts["verified_metrics"] = [m for m in metrics if m["schema"] == v621_metrics.SCHEMA]
                        if data["inputs"].get("evidence_policy") in v621_policy.LIVE_SCIENCE:
                            from . import v623_endpoints
                            valid = facts["verified_metrics"]
                            facts.update(endpoint_rows=v623_endpoints.compact_rows(valid, source_ref=ref),
                                         endpoint_total=len(valid), pending_endpoints=False)
                        facts["metrics"] = metrics
                elif not _is_json_artifact(meta):
                    facts["metric_availability"] = {"schema": v621_metrics.MISSING,
                        "artifact_ref": ref, "sha256": meta["sha256"],
                        "reason": "A raw source requires an authorized measurement reader or derived named output"}
        observations.append(facts)
    nodes = [
        dict(r)
        for r in conn.execute(
            "SELECT n.node_id,branch_id,version,status,job_id,result_ref,spec_json,exec_key,w.wait_json "
            "FROM v6_nodes n LEFT JOIN v6_node_waits w USING(node_id) WHERE run_id=? ORDER BY n.rowid",
            (rid,),
        )
    ]
    from . import v62_catalog, v62_lead
    research = data["inputs"].get("research_catalog")
    module_branches = v62_lead.branch_ids(conn, rid)
    recipe_decisions = []
    claimed_nodes = []
    for node in nodes:
        spec = json.loads(node.pop("spec_json"))
        wait = node.pop("wait_json")
        if node["branch_id"] in module_branches:
            # Even the module-authored question or parameters can describe a new
            # observation. Until a report is released the Lead sees only GX identities.
            node.pop("exec_key")
            node["result_ref"] = None
        else:
            node["wait"] = json.loads(wait or "null")
            if "equivalent_to" in spec:
                claimed_nodes.append(node["node_id"])
            node["commission"] = {
                k: spec[k] for k in ("capability", "inputs", "input_ports", "depends_on", "parameters", "question",
                                     "research_versions") if k in spec
            }
            if spec.get("recipe_decision") and node["status"] in v6_jobs.NODE_TERMINAL:
                from . import v6_recipes
                point = v6_recipes.settled_decision(conn, rid, node, spec)
                if point:
                    recipe_decisions.append(point)
                    if point["evidence"]:
                        refs.append(point["evidence"]["artifact_ref"])
            diagnostics.attach_to_node(conn, rid, node)
            if node["result_ref"]:
                refs.append(node["result_ref"])
    branches = [
        dict(r)
        for r in conn.execute(
            "SELECT branch_id,spec_json,status FROM v6_branches WHERE run_id=? ORDER BY rowid", (rid,)
        )
    ]
    for branch in branches:
        spec = json.loads(branch.pop("spec_json"))
        branch["spec"] = ({"module_instance_id": spec["module_instance_id"]}
                          if branch["branch_id"] in module_branches else spec)
    # Previous observations stay available for citation and scoped reads on continuation.
    observed_inputs = {}
    for older in conn.execute(
        "SELECT subject_id,json_extract(payload_json,'$.artifact_ref') AS ref, "
        "json_extract(payload_json,'$.scope') AS scope "
        "FROM events WHERE run_id=? AND kind='v6.observation.added' AND event_id<=?",
        (rid, cursor),
    ):
        if older["scope"] not in module_branches and not str(older["scope"]).startswith("module:"):
            refs.extend([older["subject_id"], older["ref"]])
            if older["ref"]:
                observed_inputs[older["ref"]] = older["subject_id"]
    catalog = []
    from ..capabilities import manifest as _cap_manifest, registry as _cap_registry
    for row in goal_plugins.catalog(conn, rid):
        entry = {k: v for k, v in row.items() if k != "content_artifact_ref"}
        cap_id = entry.get("capability_version")
        raw_inputs = entry.get("inputs")
        if cap_id and isinstance(raw_inputs, list) and len(raw_inputs) > 1:
            try:
                ordered = _cap_manifest.ordered_input_roles(_cap_registry.candidate(conn, cap_id)["manifest"])
                if len(ordered) == len(raw_inputs) and set(ordered) == set(raw_inputs):
                    entry["inputs"] = ordered
            except Exception:
                pass
        catalog.append(entry)
    account = budgets.state(conn, run["budget_ref"])
    claims = v6_claims.current(conn, rid)
    for claim in claims:
        refs.extend(x for x in (claim.get("claim_ref"), claim.get("claim_revision_id")) if x)
    previous = None
    watches = []
    from . import v621_goal_scope
    current_version = v621_goal_scope.active(conn, rid)
    if prior and (current_version is None or store.loads(prior, "receipt_json")["goal_version"] == current_version):
        body = store.loads(prior, "request_json")["decision"]
        receipt = store.loads(prior, "receipt_json")
        watches = receipt["reconsider_when"]
        previous = {
            "decision_ref": prior["decision_ref"],
            "scope": receipt["scope"],
            "outcome": receipt["outcome"],
            "rationale": body["rationale"],
            "evidence_refs": body["evidence_refs"],
            "head": receipt["result_head"],
            "reconsider_when": watches,
            "consumed_cursor": prior["event_cursor"],
        }
    deltas = [
        {
            "event_id": row["event_id"],
            "event": row["kind"],
            "subject_ref": row["subject_id"],
            "scope": store.loads(row, "payload_json").get("scope")
            or store.loads(row, "payload_json").get("branch_id")
            or "run",
            "matched_watches": [w for w in watches if _matches(row, [w], rid)],
        }
        for row in events
    ]
    for change, event in zip(deltas, events):
        if event["kind"] == capability_wait.READY:
            change["capability_ready"] = store.loads(event, "payload_json")
        if event["kind"] == "v6.node.waiting":
            payload = store.loads(event, "payload_json")
            scope = payload.get("funding_scope") or payload.get("env_missing_scope") or "run"
            detail = payload.get("details") or {}
            change["scope"] = scope
            if scope != "run":
                # The Lead may reassign a module's funding. Its unpublished
                # scientific subjects continue to belong to the module.
                change["subject_ref"] = scope
            if "shortfalls" in detail:
                change["shortfalls"] = detail.get("shortfalls", [])
            if "held_reservations" in detail:
                change["held_reservations"] = [
                    {"reservation_ref": hold["reservation_ref"], "amounts": hold["amounts"]}
                    for hold in detail.get("held_reservations", [])]
            if payload.get("env_missing_guidance"):
                change["env_missing_guidance"] = payload["env_missing_guidance"]
        if event["kind"] in {"v62.module.wake", "v62.module.invalidated"}:
            payload = store.loads(event, "payload_json")
            change.update({k: payload[k] for k in ("round", "reason", "module_instance_ids", "module_instance_id", "report_refs", "goal_version") if k in payload})
        if event["kind"] == "v62.claim.reassessed":
            payload = store.loads(event, "payload_json")
            change.update({
                k: payload[k]
                for k in ("claim_ref", "claim_revision_id", "before", "after", "direction",
                          "critical_counterevidence", "affected_object", "reason")
                if k in payload
            })
        if event["kind"] == "v62.counterevidence.flagged":
            payload = store.loads(event, "payload_json")
            change.update({
                k: payload[k]
                for k in ("flag_ref", "fingerprint", "affected_object", "summary")
                if k in payload
            })
        if event["kind"] in {"v625.prerequisite.missing", "v625.prerequisite.blocked"}:
            payload = store.loads(event, "payload_json")
            change.update({
                k: payload[k]
                for k in ("source_scope", "module_instance_id", "capability", "input_port", "blocked", "retries_used", "max_retries", "receipt")
                if k in payload
            })
        if event["kind"] == "v625.module.needs_guidance":
            payload = store.loads(event, "payload_json")
            change.update({
                k: payload[k]
                for k in ("guidance_id", "module_instance_id", "module_scope", "round_index", "reason", "options", "artifact_refs", "requester_thread_id", "requester_pool_id")
                if k in payload
            })
    budget = {k: account[k] for k in ("limits", "spent", "reserved", "available")}
    grant = data.get("inputs", {}).get("p0_spec", {})
    if head is None and "initial_job_limit" in grant:
        budget["initial_job_limit"] = grant["initial_job_limit"]
    brief = {
        "run_id": rid,
        "scope": "run",
        "previous_decision": previous,
        "trigger": {
            "since_cursor": prior["event_cursor"] if prior else 0,
            "through_cursor": cursor,
            "changes": deltas,
        },
        "goal": goal["goal"],
        "goal_version": goal["goal_version"],
        "head": head,
        "intent": {
            k: {"value": i["value"], "version": i["version"]}
            for k, i in intent.active_items(conn, rid).items()
        },
        "materials": files,
        **({"specifications": specs} if specs else {}),
        "capabilities": catalog,
        "branches": branches,
        "nodes": nodes,
        "claims": claims,
        "observations": observations,
        "evidence_refs": list(dict.fromkeys(refs)),
        "budget": budget,
    }
    from . import capability_views, design_charter
    public_nodes = [node for node in nodes if node["job_id"] and node["branch_id"] not in module_branches]
    if claimed_nodes:
        from . import observation_equivalence
        if rows := observation_equivalence.relations(conn, rid, claimed_nodes, cursor=cursor,
                                                     goal_version=goal["goal_version"]):
            brief["observation_equivalences"] = rows
    settlements = design_charter.settlement_view(conn, rid, cursor, job_ids=[n["job_id"] for n in public_nodes])
    if settlements:
        brief["scientific_settlements"] = settlements
    scoped_nodes = [n["node_id"] for n in public_nodes if "research_conditions" in n["commission"].get("research_versions", {})]
    uses = design_charter.settled_condition_uses(conn, rid, cursor, scoped_nodes, settlements)
    if uses:
        brief["condition_uses"] = uses
    if harness_policy.enabled(data["inputs"]):
        brief["harness_policy"] = data["inputs"]["harness_policy"]
        if rv := data["inputs"].get("read_view_version"):
            brief["read_view_version"] = rv
        from . import research_joins
        research_joins.attach(conn, rid, cursor, brief)
    if data["inputs"].get("workspace_api") == 1:
        brief["workspace_api"] = 1
        from . import workspace_objects, workstation
        if not workspace_objects.is_blind_seat(
            conn=conn, run_id=rid, scope=str(brief.get("scope") or "run"), packet=brief,
        ):
            ws_objs = workspace_objects.shared_run_objects(conn, rid, include_retracted=False)
            seen_ev = set(brief.get("evidence_refs") or ())
            for obj in ws_objs:
                aref = obj.get("artifact_ref")
                if isinstance(aref, str) and aref not in seen_ev:
                    brief.setdefault("evidence_refs", []).append(aref)
                    seen_ev.add(aref)
            ws_dir = workstation.workstation_dir_for_run(conn, rid, blind=False)
            ws_summary = workspace_objects.workstation_brief_summary(
                conn, rid, ws_dir=ws_dir, blind=False, own_objects=ws_objs,
            )
            if ws_summary is not None:
                brief["workstation"] = ws_summary
    if harness_policy.enabled(data["inputs"]) and head:
        from . import v6_routes
        routes = v6_routes.projection(conn, rid, head, version=goal["goal_version"], through=cursor)
        if routes:
            brief["research_intents"] = routes
    revision = capability_views.latest(conn, rid)
    method_options = capability_views.active_options(conn, rid, data.get("inputs", {}))
    if "pi_method_groups" in data["inputs"]:
        from . import pi_method_scope
        brief["pi_method_scope"] = pi_method_scope.description(conn, rid)
        if brief["pi_method_scope"].get("policy") == pi_method_scope.POLICY_WORKING_PLAN:
            brief["working_plan"] = brief["pi_method_scope"]["working_plan"]
    pending_choices = (brief.get("pi_method_scope", {}).get("status") == "pending"
                       and capability_views.goal_options(data["inputs"]))
    if revision or method_options or pending_choices:
        view = {"revision": revision["revision"] if revision else 0}
        if data["inputs"].get("discovery_policy") == capability_views.DISCOVERY_POLICY:
            # The first survey ranks these options against the question. Listing every
            # unselected method twice also crowds the researcher's evidence out of the brief.
            view["option_count"] = len(method_options)
            if pending_choices:
                view["options_after_pi_interpretation"] = True
        else:
            view["available_options"] = list(method_options)
        brief["capability_view"] = view
        if revision:
            brief["capability_view"].update(digest=revision["digest"], enabled=revision["enabled"],
                                            disabled=revision["disabled"])
    from . import report_language
    if preference := report_language.current(conn, rid):
        brief["report_presentation"] = {**preference, "instruction": "Write the closing rationale, reason and each "
                                         "limitation in " + report_language.LANGUAGES[preference["language"]] + "."}
    if grant.get("predecessor"):
        predecessor = grant["predecessor"]
        brief["prior_research"] = {k: predecessor[k] for k in (
            "parent_run_id", "parent_decision_ref", "parent_goal_version", "closed_event",
            "request_message_id", "selected_materials", "prior_conclusion")}
        brief["prior_research"]["evidence_status"] = "Previously known at entry. Use as historical context."
    if "prospective_opening" in grant:
        from . import v6_prospective
        if v6_prospective.opening_pending(conn, rid):
            brief["prospective_opening"] = {
                **grant["prospective_opening"],
                "instructions": ("Before measuring an eligible endpoint or a table from which it can be computed, "
                                 "stage your chosen prediction and cite its claim_ref in an adopted decision. "
                                 "Other investigations can proceed independently."),
            }
    if data["inputs"].get("study_class"):
        brief["study_class"] = data["inputs"]["study_class"]
    if data["inputs"].get("evidence_policy") in v621_policy.TYPED:
        brief["evidence_policy"] = data["inputs"]["evidence_policy"]
    catalog_sources = {}
    if research:
        brief = v62_catalog.project(conn, rid, brief)
        released = v62_lead.attach_reports(conn, brief, cursor, research["policy"])
        catalog_sources.update(dict.fromkeys(released, "released_module_source"))
    if data["inputs"].get("research_evidence_version"):
        from . import v62_outputs, v62_rounds
        brief["research_evidence_version"] = data["inputs"]["research_evidence_version"]
        if data["inputs"].get("evidence_policy"):
            brief["evidence_policy"] = data["inputs"]["evidence_policy"]
        brief.update(v62_rounds.brief(conn, rid, cursor))
        # A released node exposes all its named outputs. The primary result
        # remains the graph dependency, including on cold continuation.
        visible = dict.fromkeys(brief["evidence_refs"])
        # Module reads and drafts become shared only through A's report owner.
        # Direct Lead reviews may be cited again on later frozen turns.
        source_evidence = dict(conn.execute(
            "SELECT subject_id,kind FROM events WHERE run_id=? AND event_id<=? "
            "AND kind IN ('v62.source.extracted','v62.source.reviewed') "
            "AND json_extract(payload_json,'$.scope')='run' ORDER BY event_id", (rid, cursor)
        ))
        visible.update(dict.fromkeys(source_evidence))
        catalog_sources.update(source_evidence)
        for node in brief["nodes"]:
            if node["result_ref"] and node["status"] in ("SUCCEEDED", "REUSED"):
                node["outputs"] = v62_outputs.published_outputs(conn, rid, node["job_id"])
                visible.update(dict.fromkeys(item["artifact_ref"] for item in node["outputs"]))
                if data["inputs"].get("evidence_policy") in v621_policy.LIVE_SCIENCE:
                    from . import v623_endpoints
                    settled = next((o for o in observations if o.get("event") == "v6.node.settled"
                                    and o.get("node_id") == node["node_id"] and o.get("artifact_ref") == node["result_ref"]), None)
                    if settled:
                        for output in node["outputs"]:
                            extra = output["artifact_ref"]
                            if extra != node["result_ref"] and (valid := v623_endpoints.registered(conn,rid,extra)):
                                observations.append({**{k:settled[k] for k in ("event","event_id","node_id","source_job_id","branch_id","status")},
                                                     "artifact_ref":extra, "sha256":valid[0]["sha256"], "output_name":valid[0]["output_name"],
                                                     "verified_metrics":valid, "endpoint_rows":v623_endpoints.compact_rows(valid, source_ref=extra),
                                                     "endpoint_total":len(valid), "pending_endpoints":False})
        brief["evidence_refs"] = list(visible)
    if data["inputs"].get("evidence_policy") in v621_policy.LIVE_SCIENCE:
        from . import v623_comparison
        comparisons = v623_comparison.bindings(conn,rid,goal["goal_version"],cursor)
        if comparisons:
            brief["comparisons"] = comparisons
    from .macrocycle_assessment import attach_brief
    attach_brief(conn, brief, prior["context_ref"] if prior else None)
    dialogue = research_dialogue.packet(conn, rid, "run", goal["goal_version"], through=cursor)
    if dialogue:
        brief["pi_dialogue"] = dialogue
    if recipe_decisions:
        brief["recipe_decisions"] = recipe_decisions
    if "module_reports" in brief or harness_policy.enabled(brief):
        from . import v62_reports
        sub_ce = v62_reports.substantive_counterevidence(
            conn, rid, scope="run", goal_version=goal["goal_version"], through_cursor=cursor
        )
        if sub_ce:
            brief["substantive_counterevidence"] = sub_ce
            ce_refs = v62_reports.flagged_counterevidence_refs(
                conn, rid, scope="run", goal_version=goal["goal_version"], through_cursor=cursor
            )
            if ce_refs:
                brief["evidence_refs"] = list(dict.fromkeys([*brief["evidence_refs"], *ce_refs]))
    if harness_policy.enabled(brief):
        from . import fault_triage, module_guidance, module_hierarchy, prerequisites, python_transform, research_topics, v62_sources
        snapshot_head = v62_sources.head_seq(conn, rid)
        brief["snapshot_head_seq"] = snapshot_head
        topic_page = research_topics.lead_preview_page(
            conn, rid, goal["goal_version"], brief["evidence_refs"], snapshot_head_seq=snapshot_head, require_open=True
        )
        if topic_page["findings"]:
            brief["research_topic_findings"] = topic_page["findings"]
            brief["research_topic_page"] = {
                k: topic_page[k] for k in ("snapshot_head_seq", "before_topic_event", "has_more", "topic")
            }
        if prior is not None:
            cc = module_hierarchy.reconstruct_continuity_context(
                conn,
                rid,
                "run",
                goal_version=goal["goal_version"],
                through_cursor=cursor,
                excluded_branch_ids=module_branches,
            )
            if cc.get("prior_decisions") or cc.get("newly_arrived_answers") or cc.get("open_questions_to_verify"):
                brief["continuity_context"] = cc
        prereq_receipts = prerequisites.active_receipts(conn, rid)
        if prereq_receipts:
            brief["prerequisite_receipts"] = prereq_receipts
        incidents = fault_triage.brief_incidents(conn, rid)
        if incidents:
            brief["fault_incidents"] = incidents
        xform_refs = python_transform.scope_refs(conn, rid, "run", through_event=cursor)
        if xform_refs:
            brief["evidence_refs"] = list(dict.fromkeys([*brief["evidence_refs"], *xform_refs]))
            if harness_policy.named_method_inputs(brief):
                methods, omitted_methods = python_transform.analysis_methods_with_omitted(
                    conn, rid, goal["goal_version"], brief["evidence_refs"]
                )
                if methods:
                    brief["analysis_methods"] = methods
                if omitted_methods:
                    brief["analysis_methods_omitted_count"] = omitted_methods
        guidance_reqs = module_guidance.open_requests(conn, rid, through_event=cursor)
        if guidance_reqs:
            brief["pending_guidance_requests"] = guidance_reqs
            shared_refs = [r for req in guidance_reqs for r in req.get("artifact_refs", ())]
            if shared_refs:
                brief["evidence_refs"] = list(dict.fromkeys([*brief["evidence_refs"], *shared_refs]))
        if isinstance(brief.get("continuity_context"), dict):
            brief["continuity_context"] = module_hierarchy.project_continuity_readability(
                conn,
                rid,
                brief["continuity_context"],
                authorized_refs={r for r in brief["evidence_refs"] if isinstance(r, str) and ids.kind_of(r) == "artifact"},
            )
    if harness_policy.enabled(brief):
        from . import research_closeout
        research_closeout.attach(conn, brief, data["files"], grant, cursor)
        if data["inputs"].get("pi_quantity_policy"):
            from . import pi_quantities
            brief["pi_quantity_scope"] = pi_quantities.description(conn, rid)
    if branch_hits:
        for change in brief["trigger"]["changes"]:
            hits = branch_hits.get(change["event_id"], [])
            if hits:
                change["branch_watches"] = hits
                brief["evidence_refs"].extend(hit["decision_ref"] for hit in hits)
        brief["evidence_refs"] = list(dict.fromkeys(brief["evidence_refs"]))
    v62_lead.describe_refresh(conn, brief, events)
    prev_brief = None
    has_working_plan_discovery = False
    if data["inputs"].get("discovery_policy") == catalog_survey.POLICY:
        brief.setdefault("research_effort", "quick")
        brief["catalog_discovery_available"] = True
        brief["catalog_discovery"] = catalog_survey.describe(conn, brief, prior, observed_inputs,
                                                            catalog_sources=catalog_sources)
        from . import pi_method_scope
        has_working_plan_discovery = pi_method_scope.is_working_plan_policy(conn, rid)
        if has_working_plan_discovery:
            prior_ctx = prior["context_ref"] if prior is not None and "context_ref" in prior.keys() else None
            if prior_ctx:
                prev_row = conn.execute(
                    "SELECT snapshot_json FROM research_contexts WHERE context_ref=?",
                    (prior_ctx,),
                ).fetchone()
                if prev_row:
                    try:
                        prev_brief = json.loads(prev_row[0])
                    except ValueError:
                        prev_brief = None
    try:
        from . import design_charter
        archive_path = design_charter.default_site_archive_path(conn)
        if archive_path is not None and archive_path.is_file():
            archived_refs = design_charter.retrieve_archived_charters(
                archive_path,
                exclude_run_id=rid,
                limit=3,
            )
            if archived_refs:
                brief["archived_charter_references"] = archived_refs
    except Exception:
        pass
    from . import enzyme_report_projection
    endpoint_reviews = enzyme_report_projection.endpoint_brief(
        conn, rid, cursor, brief["evidence_refs"], after_event=prior["event_cursor"] if prior else 0)
    if endpoint_reviews:
        brief["enzyme_endpoint_reviews"] = endpoint_reviews
        enzyme_report_projection.project_publications(endpoint_reviews, brief["observations"])
    if public_nodes:
        from .evidence_audit_closeout import read_scientific_table
        from .v62_sources import permits_evidence_io
        if permits_evidence_io(conn):
            public_jobs = {n["job_id"] for n in public_nodes}
            table = read_scientific_table(conn, rid, cursor)
            granted_refs = set(brief["evidence_refs"])

            def visible_row(row):
                if sources := row.get("evaluation_sources"):
                    return all(item.get("job_id") in public_jobs or item.get("artifact_ref") in granted_refs
                               for item in sources)
                return row.get("job_id") in public_jobs

            visible = [row for row in table.get("rows", ()) if visible_row(row)]
            bound = {(r["job_id"], r["claim_binding_id"]): r for r in visible if r.get("claim_binding_id")}
            for entry in settlements:
                if "required_claim_assessments" in entry:
                    entry["required_claim_assessments"] = [
                        bound.get((entry["job_id"], r.get("claim_binding_id")), r)
                        for r in entry["required_claim_assessments"]]
            if visible:
                brief["scientific_assessments"] = visible
    # Attach visible evidence_refs onto claim.reassessed changes using the finalized brief evidence_refs.
    final_visible = set(brief["evidence_refs"])
    for change, event in zip(deltas, events):
        if event["kind"] == "v62.claim.reassessed":
            raw_refs = store.loads(event, "payload_json").get("evidence_refs")
            if isinstance(raw_refs, list):
                vis_ev = [r for r in raw_refs if isinstance(r, str) and r in final_visible]
                if vis_ev:
                    change["evidence_refs"] = vis_ev
    delta_since = (
        prior["event_cursor"]
        if (prior is not None and prior["goal_version"] == goal["goal_version"])
        else max(0, v621_goal_scope.start_cursor(conn, rid, goal["goal_version"]) - 1)
    )
    # Attach cursor-exact minimal verification facts strictly onto visible non-module settled nodes
    # (preserving module handoff visibility isolation and pure cold-read decision_delta semantics).
    visible_settled_job_ids = sorted({
        str(n["job_id"]) for n in nodes
        if isinstance(n, dict) and n.get("job_id")
        and n.get("branch_id") not in module_branches
        and n.get("status") in ("SUCCEEDED", "REUSED")
    })
    if visible_settled_job_ids:
        from ..jobs import verification as _verif
        cur_eq = v62_sources.default_evidence_query(conn, rid, through_event=cursor)
        v_states = _verif.project_run_verification_states(
            conn, rid, as_of_seq=cursor, check_retraction=True, evidence_query=cur_eq,
            job_ids=visible_settled_job_ids,
        )
        primary_node_by_job = {}
        for node in nodes:
            if not isinstance(node, dict) or node.get("branch_id") in module_branches:
                continue
            jid = node.get("job_id")
            if not jid or node.get("status") not in ("SUCCEEDED", "REUSED"):
                continue
            jstr = str(jid)
            if jstr not in primary_node_by_job or (
                primary_node_by_job[jstr].get("status") == "REUSED" and node.get("status") == "SUCCEEDED"
            ):
                primary_node_by_job[jstr] = node
            st = v_states.get(jstr)
            if st is not None:
                v_entry = {
                    "overall_verdict": st.overall_verdict,
                    "retracted": bool(st.retracted),
                    "applicable": bool(st.applicable),
                }
                if st.receipt_artifact_ref:
                    v_entry["receipt_ref"] = st.receipt_artifact_ref
                    v_entry.update(v62_sources.read_descriptor(None, kind="sci_verification_receipt", proof_only=True))
                node["verification"] = v_entry
        # Detect newly effective (in (delta_since, cursor]) non-retracted CONTRADICTED/REJECTED verdicts
        # (including late-arriving superseded receipts) so decision_delta remains strictly zero-SQL.
        active_adverse_jids = sorted(
            jid for jid, st in v_states.items()
            if st.applicable and not st.retracted
            and _verif.verdict_bucket(st.overall_verdict, retracted=st.retracted) == "contradicted"
        )
        if active_adverse_jids:
            prev_v_states = {}
            if delta_since > 0:
                prev_eq = v62_sources.default_evidence_query(conn, rid, through_event=delta_since)
                prev_v_states = _verif.project_run_verification_states(
                    conn, rid, as_of_seq=delta_since, check_retraction=True, evidence_query=prev_eq,
                    job_ids=active_adverse_jids,
                )
            for jid in active_adverse_jids:
                prev_st = prev_v_states.get(jid)
                if (
                    prev_st is not None
                    and prev_st.applicable
                    and not prev_st.retracted
                    and _verif.verdict_bucket(prev_st.overall_verdict, retracted=prev_st.retracted) == "contradicted"
                ):
                    continue  # Already active CONTRADICTED at delta_since (no repeat / no REUSED re-fire).
                st = v_states[jid]
                pnode = primary_node_by_job.get(jid) or {}
                ev_refs = [
                    r for r in (
                        pnode.get("result_ref"),
                        *(o.get("artifact_ref") for o in (pnode.get("outputs") or ()) if isinstance(o, dict)),
                    )
                    if isinstance(r, str) and r in final_visible
                ]
                settle_ev = st.settlement_event_id if type(st.settlement_event_id) is int and st.settlement_event_id > delta_since else cursor
                deltas.append({
                    "event": "v6.verification.adverse",
                    "event_id": settle_ev,
                    "job_id": jid,
                    **({"node_id": pnode["node_id"]} if pnode.get("node_id") else {}),
                    **({"branch_id": pnode["branch_id"]} if pnode.get("branch_id") else {}),
                    "capability": st.capability,
                    "overall_verdict": st.overall_verdict,
                    **({"receipt_ref": st.receipt_artifact_ref,
                        **v62_sources.read_descriptor(None, kind="sci_verification_receipt", proof_only=True)}
                       if st.receipt_artifact_ref else {}),
                    **({"receipt_sha256": st.receipt_sha256} if st.receipt_sha256 else {}),
                    "evidence_refs": list(dict.fromkeys(ev_refs)),
                })
    if harness_policy.enabled(data["inputs"]) and brief.get("scientific_settlements"):
        from . import v6_native as _v6n_brief
        annotated = _v6n_brief.annotate_settlement_receipts_for_delivery(conn, rid, brief)
        if annotated is not brief:
            brief["scientific_settlements"] = annotated["scientific_settlements"]
    # Single merged visible hypothesis projection shared across decision_delta, pinned_handoff_header,
    # full brief, and compact brief (computed ONCE at cursor, zero duplicate DB queries).
    from . import object_envelope as _oe, v62_rounds as _rounds
    raw_hyp = _oe.project_hypothesis_brief_section(
        conn, rid, as_of_seq=cursor, brief=brief, max_hypotheses=None, max_intents=None,
    )
    delta = _rounds.decision_delta(brief, since_cursor=delta_since, hypothesis_section=raw_hyp)
    if (
        delta["changed_items"]
        or delta["generative_offers"]
        or delta["summary"]["unexecuted_node_count"]
        or delta["summary"]["priority_zero_count"]
    ):
        brief["decision_delta"] = delta
    ranked_hyp = _oe.rank_hypothesis_section(
        raw_hyp["active_hypotheses"],
        priority_ids=delta["affected_hypothesis_ids"],
        max_hypotheses=8,
        intents=raw_hyp["active_intents"],
        max_intents=8,
    )
    # Build pinned_handoff_header ONCE at the end reusing the exact ranked hypothesis projection.
    v62_lead.attach_pinned_handoff_header(conn, brief, cursor, hypothesis_section=ranked_hyp)
    # Build capability_summary at the end of _brief so A2 reads same-snapshot scientific_assessments,
    # verification verdicts, untruncated raw_hyp, decision_delta, and open_gaps with zero extra SQL
    # and strictly unchanged through_cursor / snapshot_head_seq semantics.
    if has_working_plan_discovery:
        from . import capability_summary, v6_native
        lead_bound_tools = v6_native.lead_tool_names(brief, conn=conn, run_id=rid)
        open_gaps = (
            (brief.get("research_progress") or {}).get("open_gaps")
            if isinstance(brief.get("research_progress"), dict)
            else ()
        )
        brief["capability_summary"] = capability_summary.build_summary(
            conn, rid, brief, data["inputs"], scope="run", previous_brief=prev_brief,
            available_tools=lead_bound_tools,
            raw_hypotheses=raw_hyp,
            decision_delta=delta,
            open_gaps=open_gaps,
        )
        ledger = capability_summary.visibility_ledger(conn, rid)
        brief["catalog_discovery"]["shown_in_brief"] = True
        brief["catalog_discovery"]["queried_explicitly"] = ledger["queried_explicitly"]
        brief["effort_guidance"] = effort_guidance_for(brief.get("research_effort"))
    return brief


def ensure_task(conn, run_id):
    """Coalesce eligible evidence; cursors advance only when its exact decision is adopted."""
    from . import v6_decisions

    run = conn.execute("SELECT * FROM runs WHERE run_id=?", (run_id,)).fetchone()
    goal = conn.execute("SELECT * FROM v6_goals WHERE run_id=?", (run_id,)).fetchone()
    if not goal or goal["status"] != "OPEN" or run["status"] != "ACTIVE":
        return None
    from . import research_joins
    research_joins.tick(conn, run_id)
    if research_dialogue.blocked(conn, run_id, scope="run"):
        return None
    inputs = store.loads(run, "inputs_json")["inputs"]
    if inputs.get("discovery_policy") == catalog_survey.POLICY:
        catalog_survey.sync_inventory(conn, run_id)
    if inputs.get("research_evidence_version"):
        from . import v62_maturity, v62_rounds
        v62_maturity.reassess(conn, run_id)
        v62_rounds.reconcile(conn, run_id)
    open_task = _open(conn, run_id)
    if open_task:
        head_ok = v6_decisions.compatible_head(conn, run_id, open_task, v6_decisions.head(conn, run_id))
        pi_stale = _ready_task_stale_for_pi(conn, run_id, open_task)
        if head_ok and not pi_stale:
            if (not conn.in_transaction and open_task["goal_version"] == goal["goal_version"]
                    and _unclaimed(conn, open_task) and harness_policy.current(conn, run_id)):
                return _freeze_next(conn, run_id, replacing=open_task)
            return None
        with store.transaction(
            conn, transaction_owner="ScientificLead", operation="supersede_base", run_id=run_id
        ):
            task = _open(conn, run_id)
            if task and (
                not v6_decisions.compatible_head(conn, run_id, task, v6_decisions.head(conn, run_id))
                or _ready_task_stale_for_pi(conn, run_id, task)
            ):
                reason = (
                    "New PI dialogue or module guidance arrived before unclaimed READY brief was dispatched"
                    if _ready_task_stale_for_pi(conn, run_id, task)
                    else "Another scope committed a new graph head"
                )
                cancel_decision(conn, run_id, task["task_id"], reason=reason)
                store.append_event(
                    conn,
                    kind="v6.decision.superseded",
                    run_id=run_id,
                    subject_kind="task",
                    subject_id=task["task_id"],
                    actor=ACTOR,
                    evidence_level="EXECUTION_OBSERVED",
                    payload={"scope": "run"},
                )
            else:
                return None
    return _freeze_next(conn, run_id)


def _freeze_next(conn, run_id, *, replacing=None):
    # Use one WAL read snapshot for goal, graph, events, budget and artifact references.
    # A later observation gets a greater cursor and survives this capture for its next decision.
    from .v62_sources import evidence_read
    with evidence_read(conn):
        planned = _prepare_brief(conn, run_id, replacing=replacing)
    if planned is None:
        return None
    staged = [] if replacing else None
    try:
        return _commit_brief(conn, run_id, planned, replacing, staged)
    finally:
        if staged:
            ArtifactService.cleanup_prepared(staged)


def _commit_brief(conn, run_id, planned, replacing, staged):
    from . import v6_decisions

    run, goal, prior, head, cursor, key, brief = planned
    delivery = brief
    if "research_effort" in brief:
        from . import v62_catalog, v62_lead
        limit = v62_catalog.policy(conn, run_id)["brief_bytes"]
        if replacing:
            brief, delivery = v62_lead.deliver(conn, brief, limit, staged=staged)
        else:
            brief, delivery = v62_lead.deliver(conn, brief, limit)
    with store.transaction(
        conn, transaction_owner="ScientificLead", operation="freeze_brief", run_id=run_id
    ) as tx:
        current = tx.execute(
            "SELECT g.goal_version,g.status,r.status AS run_status FROM v6_goals g JOIN runs r "
            "USING(run_id) WHERE g.run_id=?",
            (run_id,),
        ).fetchone()
        latest = _latest(tx, run_id)
        if (
            (latest["decision_ref"] if latest else None) != (prior["decision_ref"] if prior else None)
            or current["goal_version"] != goal["goal_version"]
            or current["status"] != "OPEN"
            or current["run_status"] != "ACTIVE"
            or v6_decisions.head(tx, run_id) != head
            or _open(tx, run_id) != replacing
            or research_dialogue.blocked(tx, run_id, scope="run")
            or tx.execute(
                "SELECT 1 FROM events WHERE run_id=? "
                "AND (kind IN ('v6.intent.changed','v621.material.assigned','research.capabilities.changed') "
                "OR (kind='pi.specification.published' AND json_extract(payload_json,'$.scope')='run')) "
                "AND event_id>? LIMIT 1",
                (run_id, cursor),
            ).fetchone()
        ):
            return None
        if replacing:
            if (not _unclaimed(tx, replacing) or replacing["goal_version"] != goal["goal_version"]
                    or cursor <= replacing["event_cursor"] or not harness_policy.current(tx, run_id)
                    or _ready_task_stale_for_pi(tx, run_id, replacing)
                    or tx.execute("SELECT 1 FROM v6_decision_tasks WHERE run_id=? AND scope='run' AND event_key=?",
                                  (run_id, key)).fetchone()):
                return None
            if staged:
                v62_lead.install_refresh(tx, staged[0], brief, delivery, limit)
            # The cancellation is already audited. A superseded event here would wake us again.
            cancel_decision(tx, run_id, replacing["task_id"],
                            reason=f"Updated unclaimed Lead brief with visible events through {cursor}")
        from . import v6_native
        delivery_for_persist = v6_native.slim_delivery_brief(delivery)
        return persist_brief(
            tx, run_id, "run", brief, head, goal["goal_version"], key, cursor, run["budget_ref"], delivery_brief=delivery_for_persist
        )


def _goal_version_changed(conn, rid, goal_version):
    return (
        conn.execute(
            "SELECT 1 FROM v6_decision_tasks WHERE run_id=? AND scope='run' AND goal_version=? LIMIT 1",
            (rid, goal_version),
        ).fetchone()
        is None
    )


def _resolve_lead_wake(conn, rid, goal, prior, events, *, changed=None):
    """Single read-only Lead wake and task identity resolver shared by _prepare_brief and waiting_for.

    Normal wakes and branch watch hits always take precedence over the empty-branch-opening
    fallback. Reuses the exact existing event_key composition (including pending brief
    corrections when non-empty, with no empty-list suffix) so both call sites agree byte-for-byte.
    """
    from . import v6_decisions

    goal_version = goal["goal_version"]
    if changed is None:
        changed = _goal_version_changed(conn, rid, goal_version)
    last = prior["event_cursor"] if prior else 0
    cursor = events[-1]["event_id"] if events else last
    branch_hits = _branch_watch_hits(conn, rid, goal_version, events)
    open_branch_wake = None
    if prior and not changed and not branch_hits and not _run_wakes(conn, rid, prior, events):
        open_branch_wake = _empty_branch_opening_wake_event(conn, rid, prior)
        if not open_branch_wake:
            return False, cursor, None, branch_hits
    if open_branch_wake is not None and open_branch_wake > cursor:
        cursor = open_branch_wake
    head = v6_decisions.head(conn, rid)
    identity = [goal_version, head, cursor]
    if prior and not changed and (missing := _pending_brief_corrections(conn, rid, prior)):
        identity.append([(item["fingerprint"], item["version"]) for item in missing])
    event_key = ids.sha256_of_obj(identity)
    already_queued = (
        conn.execute(
            "SELECT 1 FROM v6_decision_tasks WHERE run_id=? AND scope='run' AND event_key=?",
            (rid, event_key),
        ).fetchone()
        is not None
    )
    return (not already_queued), cursor, event_key, branch_hits


def _prepare_brief(conn, run_id, *, replacing=None):
    from . import v6_decisions

    # On idle dispatch ticks avoid rescanning the entire previous decision window.
    if replacing and not conn.execute(
        "SELECT 1 FROM events WHERE event_id>? AND ("
        "(run_id=? AND kind IN ('v6.node.settled','v62.counterevidence.flagged','v62.claim.reassessed')) "
        "OR kind IN ('evidence.withdrawal.observed','budget.tightened','budget.raised','budget.allotment_changed')) LIMIT 1",
        (replacing["event_cursor"], run_id),
    ).fetchone():
        return None
    run = conn.execute("SELECT * FROM runs WHERE run_id=?", (run_id,)).fetchone()
    goal = conn.execute("SELECT * FROM v6_goals WHERE run_id=?", (run_id,)).fetchone()
    prior = _latest(conn, run_id)
    last = prior["event_cursor"] if prior else 0
    if replacing and not prior:
        return None
    events = _events(conn, run_id, last, prior_context=prior["context_ref"] if prior else None)
    if replacing:
        # Support first shown on the pending task can also be withdrawn.
        if conn.execute("SELECT 1 FROM events WHERE event_id>? AND kind='evidence.withdrawal.observed' LIMIT 1",
                        (replacing["event_cursor"],)).fetchone():
            fresh = _events(conn, run_id, replacing["event_cursor"], prior_context=replacing["context_ref"])
            by_id = {r["event_id"]: r for r in fresh if r["kind"] == "evidence.withdrawal.observed"}
            by_id.update((r["event_id"], r) for r in events)
            events = [by_id[i] for i in sorted(by_id)]
        if not _refresh_due(prior, replacing, events):
            return None
    changed = _goal_version_changed(conn, run_id, goal["goal_version"])
    if not prior and not changed and not events and conn.execute(
        "SELECT 1 FROM v62_modules WHERE run_id=? AND status='OPEN' LIMIT 1", (run_id,)
    ).fetchone():
        return None
    should_wake, cursor, key, branch_hits = _resolve_lead_wake(
        conn, run_id, goal, prior, events, changed=changed
    )
    if not should_wake:
        return None
    head = v6_decisions.head(conn, run_id)
    brief = _brief(conn, run, goal, head, events, cursor, prior, branch_hits=branch_hits)
    return run, goal, prior, head, cursor, key, brief


def persist_brief(
    tx,
    run_id,
    scope,
    brief,
    head,
    goal_version,
    event_key,
    cursor,
    budget_ref,
    *,
    delivery_brief=None,
    seat_spec=None,
    role=None,
):
    """Save one scoped delegation and its frozen context under its caller's CAS transaction."""
    if not tx.in_transaction:
        raise RuntimeError("Freezing a decision task requires its owning transaction")
    from . import seat_routing

    if seat_spec is None:
        seat_spec = seat_routing.resolve_and_persist_scope_seat(tx, run_id, scope, role=role)
    task_role = role or seat_spec["role"]
    previous = tx.execute("SELECT * FROM research_context_heads WHERE run_id=?", (run_id,)).fetchone()
    ref = ids.new_id("research_context")
    version = previous["version"] + 1 if previous else 1
    tx.execute(
        "INSERT INTO research_contexts(context_ref,run_id,version,previous_context_ref,snapshot_json,"
        "sha256,event_cursor,created_by,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
        (
            ref,
            run_id,
            version,
            previous["context_ref"] if previous else None,
            store._j(brief),
            ids.sha256_of_obj(brief),
            cursor,
            ACTOR,
            clock.now_iso(),
        ),
    )
    tx.execute(
        "INSERT INTO research_context_heads(run_id,context_ref,version) VALUES(?,?,?) "
        "ON CONFLICT(run_id) DO UPDATE SET context_ref=excluded.context_ref,version=excluded.version",
        (run_id, ref, version),
    )
    tid = records.create_task(
        tx,
        run_id=run_id,
        kind="decide_revision",
        role=task_role,
        actor=ACTOR,
        budget_ref=budget_ref,
        task_input={
            "context_ref": ref,
            "scope": scope,
            "brief": brief if delivery_brief is None else delivery_brief,
            "seat_spec": seat_spec,
        },
    )
    seat_routing.persist_task_seat(tx, tid, run_id, scope, seat_spec)
    tx.execute(
        "INSERT INTO v6_decision_tasks(task_id,run_id,scope,context_ref,goal_version,base_json,"
        "visible_refs_json,event_key) VALUES(?,?,?,?,?,?,?,?)",
        (tid, run_id, scope, ref, goal_version, store._j(head), store._j(brief["evidence_refs"]), event_key),
    )
    store.transition(
        tx,
        machine="task",
        subject_id=tid,
        to_state="READY",
        actor=ACTOR,
        run_id=run_id,
        reason="Frozen Lead brief is ready",
        evidence_level="EXECUTION_OBSERVED",
    )
    return tid


def cancel_decision(conn, rid, tid, *, reason):
    for lease in conn.execute("SELECT lease_id FROM leases WHERE task_id=? AND released_at IS NULL", (tid,)):
        store.release_lease(conn, lease[0])
    store.transition(
        conn,
        machine="task",
        subject_id=tid,
        to_state="CANCELLED",
        actor=ACTOR,
        run_id=rid,
        reason=reason,
        evidence_level="EXECUTION_OBSERVED",
    )


def _cap_overlap(caps, changed):
    for cap in caps:
        if not isinstance(cap, str) or not cap:
            continue
        fam = cap.partition("@")[0]
        if cap in changed or fam in changed:
            return True
        for ch in changed:
            if "@" not in cap and ch.partition("@")[0] == cap:
                return True
    return False


def _local_condition_scopes(edit, modules_by_branch, modules_by_id, known_branches):
    raw_targets = []
    for val in (edit.get("new_value"), edit.get("old_value")):
        if isinstance(val, dict):
            for key in ("scope", "branch_id", "branch", "module_instance_id", "module", "target_scope", "target_branch"):
                v = val.get(key)
                if isinstance(v, str) and v.strip():
                    raw_targets.append(v.strip())
            for key in ("scopes", "branches", "target_branches", "target_scopes"):
                vs = val.get(key)
                if isinstance(vs, list):
                    raw_targets.extend(x.strip() for x in vs if isinstance(x, str) and x.strip())
    item_id = str(edit.get("item_id") or "")
    if item_id.startswith("branch:"):
        seg = item_id.split(":", 2)[1]
        if seg:
            raw_targets.append("branch:" + seg)
    elif item_id.startswith("module:"):
        seg = item_id.split(":", 2)[1]
        if seg:
            raw_targets.append("module:" + seg)
    elif ":" in item_id:
        prefix = item_id.split(":", 1)[0]
        if prefix in known_branches or prefix in modules_by_branch:
            raw_targets.append(prefix)
        elif prefix in modules_by_id:
            raw_targets.append("module:" + prefix)

    scopes = set()
    for target in raw_targets:
        if target == "run":
            scopes.add("run")
            continue
        if target.startswith("module:"):
            mid = target.removeprefix("module:")
            scopes.add("module:" + mid)
            mod = modules_by_id.get(mid)
            if mod and mod["branch_id"]:
                scopes.add("branch:" + mod["branch_id"])
            continue
        bid = target.removeprefix("branch:")
        if bid in modules_by_id:
            scopes.add("module:" + bid)
            mod = modules_by_id[bid]
            if mod["branch_id"]:
                scopes.add("branch:" + mod["branch_id"])
            continue
        scopes.add("branch:" + bid)
        for mod in modules_by_branch.get(bid, ()):
            scopes.add(mod["scope"])
    return scopes


def filter_intent_for_scope(
    conn,
    rid,
    items,
    *,
    scope,
    branch_id=None,
    module_instance_id=None,
    isolated=False,
):
    """Filter active PI intent items by authorized branch/module scope and isolated blind-review boundary.

    Guarantees:
    - Any PI hint/priority/preference explicitly scoped to another branch/module is NEVER delivered
      to a different branch or module seat.
    - Isolated blind-review seats (`communication='isolated'`) receive zero cross-branch PI
      ranking/priority hints, even if embedded in free-text values naming another branch/module.
    """
    if scope == "run":
        return dict(items)
    modules = conn.execute(
        "SELECT module_instance_id, scope, branch_id FROM v62_modules WHERE run_id=?",
        (rid,),
    ).fetchall()
    modules_by_id = {m["module_instance_id"]: m for m in modules}
    modules_by_branch = {}
    for m in modules:
        modules_by_branch.setdefault(m["branch_id"], []).append(m)
    known_branches = {
        r[0] for r in conn.execute("SELECT branch_id FROM v6_branches WHERE run_id=?", (rid,))
    } | set(modules_by_branch.keys())
    own_scopes = {scope}
    own_tokens = {scope}
    if branch_id:
        own_scopes.add("branch:" + branch_id)
        own_tokens.add(branch_id)
    if module_instance_id:
        own_scopes.add("module:" + module_instance_id)
        own_tokens.add(module_instance_id)
    foreign_tokens = (
        (known_branches | set(modules_by_id) | {f"branch:{b}" for b in known_branches} | {f"module:{m}" for m in modules_by_id})
        - own_tokens
        - own_scopes
    )
    from . import workspace as _workspace
    # _GLOBAL_SAFE_TYPES governs ONLY foreign branch/module token filtering (it includes
    # objective and goal_withdrawal) and MUST NOT be conflated with cross-run workspace sharing
    # (workspace.HARD_GOVERNANCE_INTENT_TYPES). Ranking-hint isolation shares the single
    # workspace.RANKING_HINT_INTENT_TYPES definition.
    _GLOBAL_SAFE_TYPES = {"objective", "method_ban", "hard_constraint", "resource_limit", "goal_withdrawal"}
    _RANKING_HINT_TYPES = _workspace.RANKING_HINT_INTENT_TYPES

    filtered = {}
    for item_id, item in items.items():
        if not isinstance(item, dict):
            continue
        item_type = item.get("item_type")
        val = item.get("value")
        edit_like = {"item_id": item_id, "item_type": item_type, "new_value": val}
        target_scopes = _local_condition_scopes(edit_like, modules_by_branch, modules_by_id, known_branches)
        if target_scopes:
            if not (target_scopes & own_scopes):
                continue
            filtered[item_id] = item
            continue
        # No explicit dict/prefix target scope. Check foreign branch/module mentions inside key or serialized text.
        if foreign_tokens and item_type not in _GLOBAL_SAFE_TYPES:
            serialized = f"{item_id}\n{json.dumps(val, ensure_ascii=False)}"
            if any(tok and tok in serialized for tok in foreign_tokens):
                continue
        if isolated:
            # Isolated blind-review seats must NOT inherit unscoped cross-branch ranking/priority hints.
            if item_type in _RANKING_HINT_TYPES:
                continue
        filtered[item_id] = item
    return filtered


def _impacted_open_tasks(conn, rid, edits, open_tasks):
    """Determine which open decision tasks and scopes are actually impacted by PI Intent edits."""
    from . import intent

    modules = conn.execute(
        "SELECT module_instance_id, scope, branch_id, budget_ref, grant_json FROM v62_modules "
        "WHERE run_id=? AND status='OPEN'",
        (rid,),
    ).fetchall()
    modules_by_scope = {m["scope"]: m for m in modules}
    modules_by_id = {m["module_instance_id"]: m for m in modules}
    modules_by_branch = {}
    for m in modules:
        modules_by_branch.setdefault(m["branch_id"], []).append(m)

    branches = {
        b["branch_id"]: store.loads(b, "spec_json", {})
        for b in conn.execute("SELECT branch_id, spec_json FROM v6_branches WHERE run_id=? AND status='OPEN'", (rid,))
    }
    branch_caps = {}
    for nrow in conn.execute(
        "SELECT branch_id, spec_json FROM v6_nodes WHERE run_id=? AND status NOT IN ('CANCELLED')", (rid,)
    ):
        spec = store.loads(nrow, "spec_json", {})
        cap = spec.get("capability") if isinstance(spec, dict) else None
        if isinstance(cap, str) and cap:
            branch_caps.setdefault(nrow["branch_id"], set()).add(cap)

    impacted_ids = set()
    affected_scopes = set()
    all_task_ids = {t["task_id"] for t in open_tasks}

    for edit in edits:
        kind = edit["item_type"]
        if kind == "soft_preference":
            continue
        if kind in {"objective", "goal_withdrawal"} or edit["item_id"] == "objective":
            impacted_ids.update(all_task_ids)
            affected_scopes.add("run")
            affected_scopes.update(t["scope"] for t in open_tasks)
            continue

        dep_tasks = {
            r[0]
            for r in conn.execute(
                "SELECT object_id FROM p0_intent_dependencies WHERE run_id=? AND object_type='task' AND item_id=?",
                (rid, edit["item_id"]),
            )
        }

        if kind in intent.BAN_TYPES:
            before = set((edit.get("old_value") or {}).get("forbidden_capabilities", ()))
            after = set((edit.get("new_value") or {}).get("forbidden_capabilities", ()))
            changed_caps = before ^ after
            if not changed_caps:
                continue
            affected_scopes.add("run")
            for t in open_tasks:
                scope = t["scope"]
                if scope == "run" or t["task_id"] in dep_tasks:
                    impacted_ids.add(t["task_id"])
                    affected_scopes.add(scope)
                elif scope in modules_by_scope:
                    mod = modules_by_scope[scope]
                    grant = store.loads(mod, "grant_json", {})
                    caps = set(grant.get("capabilities") or ())
                    opts = grant.get("method_options")
                    if isinstance(opts, dict):
                        caps.update(opts.keys())
                    elif isinstance(opts, list):
                        caps.update(opts)
                    caps.update(branch_caps.get(mod["branch_id"], ()))
                    if _cap_overlap(caps, changed_caps):
                        impacted_ids.add(t["task_id"])
                        affected_scopes.add(scope)
                elif scope.startswith("branch:"):
                    bid = scope.removeprefix("branch:")
                    caps = set(branch_caps.get(bid, ()))
                    bspec = branches.get(bid) or {}
                    mf = bspec.get("method_family")
                    if isinstance(mf, str) and mf:
                        caps.add(mf)
                    if _cap_overlap(caps, changed_caps):
                        impacted_ids.add(t["task_id"])
                        affected_scopes.add(scope)
            continue

        if kind == "resource_limit":
            old_val, new_val = edit.get("old_value"), edit.get("new_value")
            changed_resources = {
                v["resource"] for v in (old_val, new_val) if isinstance(v, dict) and v.get("resource")
            }
            if not changed_resources:
                continue
            affected_scopes.add("run")
            for t in open_tasks:
                scope = t["scope"]
                if scope == "run" or t["task_id"] in dep_tasks:
                    impacted_ids.add(t["task_id"])
                    affected_scopes.add(scope)
                elif scope in modules_by_scope:
                    mod = modules_by_scope[scope]
                    m_limits = budgets.state(conn, mod["budget_ref"])["limits"]
                    has_wait = conn.execute(
                        "SELECT 1 FROM v6_node_waits w JOIN v6_nodes n USING(node_id) "
                        "WHERE n.run_id=? AND n.branch_id=? AND json_extract(w.wait_json,'$.code')='BUDGET_EXCEEDED' LIMIT 1",
                        (rid, mod["branch_id"]),
                    ).fetchone() is not None
                    if has_wait or any(m_limits.get(res, 0) > 0 for res in changed_resources):
                        impacted_ids.add(t["task_id"])
                        affected_scopes.add(scope)
                elif scope.startswith("branch:"):
                    bid = scope.removeprefix("branch:")
                    b_limits = (branches.get(bid) or {}).get("budget_limits") or {}
                    has_wait = conn.execute(
                        "SELECT 1 FROM v6_node_waits w JOIN v6_nodes n USING(node_id) "
                        "WHERE n.run_id=? AND n.branch_id=? AND json_extract(w.wait_json,'$.code')='BUDGET_EXCEEDED' LIMIT 1",
                        (rid, bid),
                    ).fetchone() is not None
                    if has_wait or any(b_limits.get(res, 0) > 0 for res in changed_resources):
                        impacted_ids.add(t["task_id"])
                        affected_scopes.add(scope)
            continue

        # Local condition edits (evaluation_spec, data_source, optimization_target, priority, quantitative_commitment)
        local_scopes = _local_condition_scopes(edit, modules_by_branch, modules_by_id, set(branches))
        if local_scopes or dep_tasks:
            affected_scopes.update(local_scopes)
            for t in open_tasks:
                if t["scope"] in local_scopes or t["task_id"] in dep_tasks:
                    impacted_ids.add(t["task_id"])
                    affected_scopes.add(t["scope"])
        else:
            affected_scopes.add("run")
            for t in open_tasks:
                if t["scope"] == "run":
                    impacted_ids.add(t["task_id"])

    return [t for t in open_tasks if t["task_id"] in impacted_ids], sorted(affected_scopes)


def impact(conn, rid, edits, *, commit):
    """Fence the previous brief and unaccepted delegations in the PI's Intent transaction."""
    goal = conn.execute("SELECT * FROM v6_goals WHERE run_id=?", (rid,)).fetchone()
    withdrawals = [e for e in edits if e["item_type"] == "goal_withdrawal"]
    if goal is None:  # initial operator bootstrap inside run creation
        if withdrawals:
            raise SchemaInvalid("A PI withdrawal must identify an earlier Goal requirement.")
        return []
    if edits and goal["status"] in ("CLOSING", "CLOSED"):
        raise StaleRevision(f"Goal {rid} is {goal['status']}. Its scientific Intent is sealed. "
                            "Start a successor study for a new question.")
    if withdrawals:
        from . import research_closeout
        research_closeout.validate_withdrawals(conn, rid, withdrawals)
    if all(edit["item_type"] == "soft_preference" for edit in edits):
        return []
    objective = next((e for e in edits if e["item_id"] == "objective"), None)
    nodes = []
    if objective:
        nodes = conn.execute(
            "SELECT node_id,status FROM v6_nodes WHERE run_id=? AND job_id IS NULL "
            "AND status='PENDING' ORDER BY node_id",
            (rid,),
        ).fetchall()
    report = [
        {
            "object_type": "node",
            "object_id": n["node_id"],
            "status": n["status"],
            "action": "withdraw",
            "consequence": "This unsubmitted delegation will be withdrawn.",
        }
        for n in nodes
    ]
    all_open_tasks = conn.execute(
        "SELECT t.task_id, d.scope, t.status FROM v6_decision_tasks d JOIN tasks t USING(task_id) "
        "WHERE d.run_id=? AND t.status NOT IN ('CANCELLED','ACCEPTED') ORDER BY t.task_id",
        (rid,),
    ).fetchall()
    open_tasks, affected_scopes = _impacted_open_tasks(conn, rid, edits, all_open_tasks)
    report.extend(
        {
            "object_type": "task",
            "object_id": t["task_id"],
            "scope": t["scope"],
            "action": "interrupt",
            "consequence": "The previous Scientific Lead brief will be superseded.",
        }
        for t in open_tasks
    )
    if not commit:
        return report
    if objective:
        if not isinstance(objective["new_value"], str) or not objective["new_value"].strip():
            raise SchemaInvalid("An active research Goal needs a nonempty objective")
        conn.execute(
            "UPDATE v6_goals SET goal=?,goal_version=? WHERE run_id=?",
            (objective["new_value"], objective["new_version"], rid),
        )
        from . import pi_materials
        pi_materials.publish_specification(conn, rid, objective["new_version"], objective["new_value"])
        conn.executemany(
            "UPDATE v6_nodes SET status='CANCEL_REQUESTED' WHERE node_id=? AND status='PENDING' "
            "AND job_id IS NULL",
            [(n["node_id"],) for n in nodes],
        )
    for task in open_tasks:
        cancel_decision(conn, rid, task["task_id"], reason="Formal Intent superseded the decision brief")
    store.append_event(
        conn,
        run_id=rid,
        kind="v6.intent.changed",
        subject_kind="run",
        subject_id=rid,
        actor="operator",
        evidence_level="EXECUTION_OBSERVED",
        payload={
            "items": [{"item_id": e["item_id"], "version": e["new_version"]} for e in edits],
            "affected_scopes": affected_scopes,
        },
    )
    return report


def waiting_for(conn, rid):
    marks = ",".join("?" for _ in ACTIVE_TASKS)
    open_tasks = [
        dict(row)
        for row in conn.execute(
            "SELECT d.task_id, d.scope, d.context_ref, t.status FROM v6_decision_tasks d JOIN tasks t "
            f"USING(task_id) WHERE d.run_id=? AND t.status IN ({marks}) ORDER BY t.rowid",
            (rid, *ACTIVE_TASKS),
        )
    ]
    pending = [q for q in research_dialogue.questions(conn, rid) if q["blocking"] and q["status"] == "OPEN"]
    visible = {"pi_questions": pending} if pending else {}
    if open_tasks:
        return {**visible, "kind": "decision", "tasks": open_tasks, "continue_with": "gx-p0 run"}
    nodes = [
        dict(row)
        for row in conn.execute(
            "SELECT n.node_id,n.branch_id,n.status,n.job_id,w.wait_json "
            "FROM v6_nodes n LEFT JOIN v6_node_waits w USING(node_id) WHERE n.run_id=? "
            "AND n.status IN ('PENDING','RUNNING','CANCEL_REQUESTED') ORDER BY n.rowid",
            (rid,),
        )
    ]
    if nodes:
        for node in nodes:
            reason = node.pop("wait_json")
            if reason:
                node["wait"] = json.loads(reason)
        return {**visible, "kind": "nodes", "nodes": nodes, "continue_with": "gx-p0 run"}
    modules = [dict(row) for row in conn.execute(
        "SELECT module_instance_id,round,scope FROM v62_modules WHERE run_id=? AND status='OPEN' ORDER BY rowid", (rid,)
    )]
    blocked_scopes = {q["scope"] for q in pending}
    if pending and all(module["scope"] in blocked_scopes for module in modules):
        return {**visible, "kind": "pi_answer", "continue_with": "gx-p0 message --question-id ID --text ANSWER"}
    if modules:
        return {**visible, "kind": "module_reports", "modules": modules, "continue_with": "gx-p0 run"}
    from . import research_joins
    watches_pending = [r for r in research_joins.view(conn, rid) if r["state"] == "WAITING"]
    if watches_pending:
        return {**visible, "kind": "research_join", "joins": [{k: r[k] for k in ("key", "revision", "deadline")}
                for r in watches_pending], "continue_with": "gx-p0 run"}
    prior = _latest(conn, rid)
    if prior:
        goal = conn.execute("SELECT * FROM v6_goals WHERE run_id=?", (rid,)).fetchone()
        events = _events(conn, rid, prior["event_cursor"], prior_context=prior["context_ref"])
        watches = store.loads(prior, "receipt_json")["reconsider_when"]
        should_wake, cursor, _, _ = _resolve_lead_wake(conn, rid, goal, prior, events)
        inventory_wake = (
            prior["survey_cursor"] is not None
            and catalog_survey.inventory_changed(conn, rid)
            and not capability_wait.all_parked(conn, rid)
        )
        if should_wake or inventory_wake:
            return {"kind": "research_event", "through_cursor": cursor,
                    "decision_ref": prior["decision_ref"], "watches": watches, "continue_with": "gx-p0 run"}
        if waits := capability_wait.pending(conn, rid):
            return {"kind": capability_wait.WAITING, "intents": waits, "decision_ref": prior["decision_ref"],
                    "continue_with": "gx-p0 capabilities --refresh after installing the requested method"}
        return {
            "kind": "operator",
            "reason": "No runnable research node or decision remains. The persisted watches await new input.",
            "decision_ref": prior["decision_ref"],
            "watches": watches,
            "continue_with": "gx-p0 message --supplement <new evidence>, or revise the formal Goal",
        }
    return None


def projection(conn, run, meter):
    from . import v6_claims, v6_costs, v6_decisions

    rid = run["run_id"]
    g = conn.execute("SELECT * FROM v6_goals WHERE run_id=?", (rid,)).fetchone()
    result = {
        "mode": "goal",
        "goal": g["goal"],
        "goal_version": g["goal_version"],
        "graph_head": v6_decisions.head(conn, rid),
        "goal_status": g["status"],
        "waiting_for": waiting_for(conn, rid) if run["status"] == "ACTIVE" else None,
        "capabilities": store.loads(g, "capabilities_json"),
        "materials": store.loads(g, "materials_json"),
        "resources": v6_costs.resource_report(conn, rid, meter=meter),
        "claims": v6_claims.current(conn, rid),
        "decisions": [
            {
                **store.loads(r, "receipt_json"),
                "rationale": r["rationale"],
                "evidence_refs": json.loads(r["refs"]),
            }
            for r in conn.execute(
                "SELECT receipt_json,json_extract(request_json,'$.decision.rationale') AS rationale,"
                "json_extract(request_json,'$.decision.evidence_refs') AS refs "
                "FROM v6_decisions WHERE run_id=? ORDER BY rowid",
                (rid,),
            )
        ],
        "node_attempts": [
            dict(r)
            for r in conn.execute(
                "SELECT node_id,branch_id,version,status,operation_key,job_id,result_ref,exec_key FROM "
                "v6_nodes WHERE run_id=? ORDER BY rowid",
                (rid,),
            )
        ],
    }
    inputs = store.loads(run, "inputs_json")["inputs"]
    if harness_policy.enabled(inputs) and result["graph_head"]:
        from . import v6_routes
        result["research_intents"] = v6_routes.projection(conn, rid, result["graph_head"], version=g["goal_version"])
    if window := inputs.get("p0_spec", {}).get("research_window"):
        result.update(research_window=window, research_window_phase=research_window.phase(window))
    if inputs.get("study_class"):
        result["study_class"] = inputs["study_class"]
    if inputs.get("evidence_policy"):
        result["evidence_policy"] = inputs["evidence_policy"]
    if inputs.get("research_evidence_version"):
        from . import v62_rounds
        result.update(v62_rounds.brief(conn, rid, None))
    if inputs.get("research_catalog"):
        result["research_modules"] = [dict(row) for row in conn.execute(
            "SELECT m.module_instance_id,m.module_id,m.module_version,m.scope,m.round,m.status,m.budget_ref,r.report_ref "
            "FROM v62_modules m LEFT JOIN v62_module_reports r USING(module_instance_id) WHERE m.run_id=? ORDER BY m.rowid",
            (rid,),
        )]
    return result
