"""Freeze the execution inputs at Job admission and attach the detached runner's outcome."""
import json
import platform
import re
import sqlite3
from pathlib import Path

from ..artifacts import ArtifactService
from ..capabilities import manifest as cap_manifest, shipped
from ..domain import ids
from ..errors import GxError, SchemaInvalid
from ..persistence import store
from . import intent, method_health, upcasters


def _refuse(reason, message, **facts):
    raise SchemaInvalid(message, details={"reason": reason, **facts})


def check_capability(conn, run_id, capability, *, review_probe=False, module_binding=None):
    """GX checks the concrete capability, including hard constraints added after planning."""
    from . import design_screen, pi_method_scope
    pi_method_scope.require(conn,run_id,capability)
    if not review_probe and not shipped.participates(conn, run_id, capability, module_binding=module_binding):
        _refuse("run_composition", f"{capability} is outside this Run composition", capability=capability)
    cap_id, version = capability.rsplit("@", 1)
    if intent.forbidden_capability(cap_id, version, intent.active_items(conn, run_id, intent.BAN_TYPES)):
        _refuse("current_intent", f"the active Intent forbids {capability}", capability=capability)
    # A generative design family may not run under an objective the station's screen stopped.
    # The screen itself is the planning owner's; this only enforces what it already recorded.
    # Ordered after the composition check so a capability this store cannot resolve is
    # refused by its own owner first, rather than reaching a gate that cannot read its family.
    design_screen.require(conn, run_id, capability)


def _owner(conn, row, binding):
    if binding.get("v6_node_id"):
        # JobService has just adopted this exact operation in this writer.
        node = conn.execute(
            "SELECT n.node_id,n.version,n.branch_id,n.decision_ref,n.operation_key,a.plan_key,a.exec_key "
            "FROM v6_nodes n JOIN v6_job_attempts a USING(node_id) WHERE n.run_id=? AND n.job_id=? AND n.node_id=?",
            (row["run_id"],row["job_id"],binding["v6_node_id"])).fetchone()
        if node is None:
            _refuse("invalid_binding", "The dynamic node has no Job admission")
        return {"kind":"graph_node","workflow_id":"gx.v6.instance","workflow_version":str(node["version"]),
                "task_id":None,"attempt_id":node["operation_key"],"node_id":node["node_id"],
                "branch_id":node["branch_id"],"decision_ref":node["decision_ref"],
                "operation_key":node["operation_key"],"plan_key":node["plan_key"],"exec_key":node["exec_key"]}
    run = conn.execute("SELECT workflow_id, workflow_version FROM runs WHERE run_id=?",
                       (row["run_id"],)).fetchone()
    if binding.get("workflow_id") and binding["workflow_id"] != run["workflow_id"]:
        _refuse("invalid_binding", "the requested workflow does not own this run")
    if binding.get("task_id") or binding.get("attempt_id"):
        root = conn.execute(
            "SELECT task_id,attempt,lease_id,thread_id FROM p0_roots WHERE run_id=? AND root_key=?",
            (row["run_id"], binding.get("attempt_id"))).fetchone()
        if (root is None or root["task_id"] != binding.get("task_id")
                or (row["task_id"] is not None and row["task_id"] != root["task_id"])):
            _refuse("invalid_binding", "the attempt does not own the requested task")
        from .roots import require_binding
        require_binding(conn, row["run_id"], root["thread_id"])
        return {"kind": "durable_task", "task_id": root["task_id"], "attempt_id": binding["attempt_id"],
                "attempt": root["attempt"], "lease_id": root["lease_id"], "thread_id": root["thread_id"],
                "workflow_id": run["workflow_id"]}
    if row["task_id"]:
        lease = store.validate_lease(conn, row["lease_ref"], task_id=row["task_id"])
        return {"kind": "task", "task_id": row["task_id"], "attempt": lease["attempt"],
                "attempt_id": row["lease_ref"], "workflow_id": run["workflow_id"]}
    return {"kind": "workflow_node" if run["workflow_id"] and binding.get("node_id") else "run_job",
            "workflow_id": run["workflow_id"], "workflow_version": run["workflow_version"],
            "node_id": binding.get("node_id"), "path_id": binding.get("path_id") or row["path_id"],
            "task_id": None, "attempt_id": None}


def _evaluation(conn, binding):
    evaluator = binding.get("evaluator")
    if evaluator is None:
        return None
    if (not isinstance(evaluator, dict) or set(evaluator) != {"id", "version", "spec_hash"}
            or not isinstance(evaluator["id"], str) or not evaluator["id"]
            or not isinstance(evaluator["spec_hash"], str)
            or not re.fullmatch(r"[0-9a-f]{64}", evaluator["spec_hash"])):
        _refuse("invalid_binding", "an evaluator must identify its frozen specification")
    version = str(evaluator["version"])
    frozen = conn.execute("SELECT status,frozen_sha,spec_json FROM eval_specs WHERE eval_spec_id=? AND version=?",
                          (evaluator["id"], version)).fetchone()
    if (frozen is None or frozen["status"] != "FROZEN" or frozen["frozen_sha"] != evaluator["spec_hash"]
            or ids.sha256_of_obj(store.loads(frozen, "spec_json")) != evaluator["spec_hash"]):
        _refuse("invalid_binding", "the evaluator pin differs from its frozen GX specification")
    return {**evaluator, "version": version}


def _source(intent_doc, bundle):
    files = {"runner": intent_doc["runner_sha256"], **intent_doc["platform"]["files"]}
    for name in ("entry_script", "parser"):
        if script := bundle.get(name):
            files[name] = script["sha256"]
    source = bundle["manifest"]["source"]
    if source.get("sha256"):
        files["method_source"] = source["sha256"]
    job_source = Path(__file__).resolve().parents[1] / "jobs"
    for name in ("resource_guard.py", "executor.py", "service.py"):
        files["gx_core/jobs/" + name] = ids.sha256_of_file(job_source / name)
    files["gx_core/p0/manifest.py"] = ids.sha256_of_file(__file__)
    if any(item.get("nature") for item in bundle["manifest"]["outputs"]):
        files["gx_core/p0/v62_outputs.py"] = ids.sha256_of_file(Path(__file__).with_name("v62_outputs.py"))
    return {"scope": "method, GX Job runner, publication and adapter sources", "files": files,
            "tree_sha256": ids.sha256_of_obj(files), "method_source": source}


def _runtime(env, resources, preflight):
    spec = env["spec"]
    interpreter = (env["probe"].get("interpreter") or {}).get("reported") or {}
    python_path = env["python_executable"]
    dependencies = {"python": interpreter.get("python"), "distributions": interpreter.get("dists", {}),
                    "requirements": env["probe"].get("requirements", {}),
                    "interpreter_sha256": ids.sha256_of_file(python_path) if python_path else None}
    return {"env_id": env["env_id"], "kind": env["kind"], "os": platform.system(),
            "machine": platform.machine(), "execution_host": env["probe"].get("probe_host"),
            "container_digest": spec.get("container_digest"), "lockfile_ref": spec.get("lockfile_ref"),
            "observed_dependencies": dependencies, "dependency_lock_scope": "interpreter and declared distributions",
            "observed_dependencies_sha256": ids.sha256_of_obj(dependencies),
            "gpu": {"requested": resources["gpu"], "preflight": preflight} if resources["gpu"] else None}


def prepare_runtime(launch, bundle, env, resources, preflight):
    """Freeze filesystem-backed source and interpreter observations before the Job writer."""
    capability = launch["capability_version"]
    return {"source": _source(launch, bundle), "runtime": _runtime(env, resources, preflight),
            "deployment_environment": method_health.deployment_environment(env),
            "pinned_method": capability in shipped.MANIFESTS and shipped.portable_digest(bundle) == shipped.pin(capability)}


def _resolve_job_branch(conn, run_id, owner, binding):
    if owner.get("branch_id"):
        return owner["branch_id"]
    if owner.get("node_id") and conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='v6_nodes'"
    ).fetchone():
        row = conn.execute(
            "SELECT branch_id FROM v6_nodes WHERE run_id=? AND node_id=?",
            (run_id, owner["node_id"]),
        ).fetchone()
        if row and row["branch_id"]:
            return row["branch_id"]
    if owner.get("task_id") and conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='v6_decision_tasks'"
    ).fetchone():
        trow = conn.execute(
            "SELECT scope FROM v6_decision_tasks WHERE run_id=? AND task_id=?",
            (run_id, owner["task_id"]),
        ).fetchone()
        if trow and trow["scope"]:
            scope = trow["scope"]
            if scope.startswith("module:") and conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='v62_modules'"
            ).fetchone():
                mrow = conn.execute(
                    "SELECT branch_id FROM v62_modules WHERE run_id=? AND scope=?",
                    (run_id, scope),
                ).fetchone()
                if mrow and mrow["branch_id"]:
                    return mrow["branch_id"]
            if scope.startswith("branch:") or scope == "run":
                return scope
    if isinstance(binding, dict) and binding.get("branch_id"):
        return binding["branch_id"]
    return "run"


_BUILTIN_REQUIRED_GOVERNED_ROLES = {
    "macrocycle-target-prep@2": (),
    "macrocycle-target-prep@3": (),
    "macrocycle-target-prep@4": (),
    "macrocycle-target-prep@5": (),
    "macrocycle-boltzgen-generate@2": ("target_spec",),
    "macrocycle-boltzgen-generate@3": ("target_spec",),
    "macrocycle-boltzgen-generate@4": ("target_spec",),
    "macrocycle-stage1-filter@2": ("target_spec",),
    "macrocycle-stage1-filter@3": ("target_spec",),
    "macrocycle-stage1-filter@4": ("target_spec",),
    "macrocycle-boltz2-cofold-eval@2": ("target_spec", "evaluation_criteria"),
    "macrocycle-boltz2-cofold-eval@3": ("target_spec", "evaluation_criteria"),
    "macrocycle-boltz2-cofold-eval@4": ("target_spec", "evaluation_criteria"),
}
_VALID_COHORT_RUN_ORIGINS = frozenset({"INGEST", "RUN_INPUT", "USER_INPUT", "PI_ORIGINAL", "UPLOAD"})


def _parse_required_governed_roles(raw):
    if raw is None:
        return None
    if isinstance(raw, str):
        items = [part.strip() for part in raw.split(",") if part.strip()]
        return tuple(dict.fromkeys(items))
    if isinstance(raw, (list, tuple, set)):
        items = [str(part).strip() for part in raw if isinstance(part, str) and part.strip()]
        return tuple(dict.fromkeys(items))
    return None


def _resolve_required_governed_roles(conn, run_id, cap, *, local=None, bundle=None):
    """Resolve required_governed_roles strictly for `cap`'s own declared input roles.

    Never bleeds a package-level ``gx_required_governed_roles`` label onto sibling
    capabilities in a multi-capability package that do not declare those input roles
    or omitted ``describe()`` while another sibling explicitly declared governed roles.
    """
    from . import capability_views
    from ..capabilities import registry
    from ..plugins import goal

    manifest_doc = bundle.get("manifest") if isinstance(bundle, dict) else None
    if not isinstance(manifest_doc, dict):
        try:
            manifest_doc = registry.candidate(conn, cap)["manifest"]
        except Exception:
            manifest_doc = None
    cap_input_roles = (
        set(cap_manifest.input_roles(manifest_doc))
        if isinstance(manifest_doc, dict)
        and isinstance(manifest_doc.get("entry"), dict)
        and "argv_template" in manifest_doc["entry"]
        else None
    )

    def _converge(roles_tuple):
        if roles_tuple is None:
            return None
        if cap_input_roles is None:
            return roles_tuple
        return tuple(r for r in roles_tuple if r in cap_input_roles)

    entry = None
    if isinstance(local, dict) and isinstance(local.get("descriptor"), dict):
        entry = local["descriptor"]
    if entry is None:
        try:
            revision = capability_views.latest(conn, run_id)
        except Exception:
            revision = None
        if revision:
            entry = next(
                (record for record in revision.get("catalog", ()) if record.get("capability_version") == cap),
                None,
            )
    if entry is None:
        try:
            entry = next(
                (item for item in goal.catalog(conn, run_id) if item.get("capability_version") == cap),
                None,
            )
        except Exception:
            entry = None

    if isinstance(entry, dict):
        if "required_governed_roles" in entry and entry["required_governed_roles"] is not None:
            parsed = _parse_required_governed_roles(entry["required_governed_roles"])
            if parsed is not None:
                return _converge(parsed)
        if entry.get("plugin"):
            try:
                pkg = goal._provider(entry)
            except Exception:
                pkg = None
            if pkg is not None and "gx_required_governed_roles" in pkg.manifest.labels:
                # Guard multi-capability packages: if this package registers multiple methods
                # and sibling method(s) explicitly declare describe()->required_governed_roles
                # while `cap` does not, NEVER bleed the package label onto `cap`!
                pkg_methods = goal._methods(pkg)
                allow_pkg_label = True
                if len(pkg_methods) > 1:
                    cap_hook = pkg.contributions.goal_methods.get(cap)
                    if cap_hook is None or cap_hook.describe is None:
                        other_has_describe = any(
                            other_cap != cap and other_hook.describe is not None
                            for other_cap, other_hook in pkg.contributions.goal_methods.items()
                        )
                        if other_has_describe:
                            allow_pkg_label = False
                if allow_pkg_label:
                    parsed = _parse_required_governed_roles(pkg.manifest.labels["gx_required_governed_roles"])
                    if parsed is not None:
                        return _converge(parsed)

    if isinstance(manifest_doc, dict):
        if "required_governed_roles" in manifest_doc and manifest_doc["required_governed_roles"] is not None:
            parsed = _parse_required_governed_roles(manifest_doc["required_governed_roles"])
            if parsed is not None:
                return _converge(parsed)
        labels = manifest_doc.get("labels")
        if isinstance(labels, dict) and "gx_required_governed_roles" in labels:
            parsed = _parse_required_governed_roles(labels["gx_required_governed_roles"])
            if parsed is not None:
                return _converge(parsed)

    if cap in _BUILTIN_REQUIRED_GOVERNED_ROLES:
        return _converge(_BUILTIN_REQUIRED_GOVERNED_ROLES[cap])
    return None


def _is_workspace_step_owner(conn, run_id, owner) -> bool:
    """Return True iff `owner` is a graph_node persisted in `workspace_steps` on a `workspace_api >= 1` Run."""
    if not isinstance(owner, dict) or owner.get("kind") != "graph_node":
        return False
    node_id = owner.get("node_id")
    if not isinstance(node_id, str) or not node_id:
        return False
    from . import workspace_objects
    if workspace_objects.workspace_api_version(conn, run_id) < 1:
        return False
    if not workspace_objects._table_exists(conn, "workspace_steps"):
        return False
    return (
        conn.execute(
            "SELECT 1 FROM workspace_steps WHERE run_id=? AND node_id=? LIMIT 1",
            (run_id, node_id),
        ).fetchone()
        is not None
    )


def _verify_cohort_lineage(
    conn,
    run_id,
    branch_id,
    entry,
    *,
    explicitly_adopted=False,
    workspace_step=False,
    _seen=frozenset(),
):
    """Verify upstream lineage for candidate_cohort / parent_cohort inputs within this Run."""
    from . import seat_routing

    art_ref = entry["artifact_ref"]
    supplied_sha = entry["sha256"]
    art_row = conn.execute(
        "SELECT run_id, job_id, sha256, origin, namespace, kind, provenance_json FROM artifacts WHERE artifact_ref=? AND run_id=?",
        (art_ref, run_id),
    ).fetchone()
    if art_row is None or art_row["sha256"] != supplied_sha:
        _refuse(
            "invalid_upstream_cohort_lineage",
            f"Cohort input {art_ref} is absent or digest-mismatched in run {run_id}",
            role="candidate_cohort",
            input_role=entry.get("role"),
            artifact_ref=art_ref,
            supplied_sha256=supplied_sha,
            branch_id=branch_id,
        )
    origin = (art_row["origin"] or "").strip().upper()
    job_id = art_row["job_id"]
    view_status = {
        (f"{run_id}/filtered_views", "gx_candidate_cohort"): "verified_filtered_cohort_view",
        (f"{run_id}/science/worker-inputs", "consensus_input_view"): "verified_reader_representation",
    }.get((art_row["namespace"], art_row["kind"]))
    if origin == "BACKEND" and view_status and (run_id, art_ref) not in _seen:
        try:
            prov = json.loads(art_row["provenance_json"] or "{}")
        except ValueError:
            prov = {}
        parent_ref = prov.get("parent_cohort_artifact_ref") if isinstance(prov, dict) else None
        parent_sha = prov.get("parent_cohort_sha256") if isinstance(prov, dict) else None
        if isinstance(parent_ref, str) and parent_ref and isinstance(parent_sha, str) and parent_sha:
            parent_lineage = _verify_cohort_lineage(
                conn,
                run_id,
                branch_id,
                {"artifact_ref": parent_ref, "sha256": parent_sha, "role": entry.get("role")},
                explicitly_adopted=explicitly_adopted,
                workspace_step=workspace_step,
                _seen=_seen | {(run_id, art_ref)},
            )
            return {
                "role": "candidate_cohort",
                "input_role": entry.get("role"),
                "artifact_ref": art_ref,
                "sha256": supplied_sha,
                "origin": origin,
                "parent_cohort_artifact_ref": parent_ref,
                "parent_cohort_sha256": parent_sha,
                "parent_lineage": parent_lineage,
                "lineage_status": view_status,
            }
    if origin == "JOB_OUTPUT":
        if not job_id:
            _refuse(
                "invalid_upstream_cohort_lineage",
                f"Cohort input {art_ref} claims JOB_OUTPUT origin without a producing job_id",
                role="candidate_cohort",
                input_role=entry.get("role"),
                artifact_ref=art_ref,
                branch_id=branch_id,
            )
        job_row = conn.execute(
            "SELECT run_id, status FROM jobs WHERE job_id=?",
            (job_id,),
        ).fetchone()
        if job_row is None or job_row["run_id"] != run_id or job_row["status"] != "SUCCEEDED":
            _refuse(
                "invalid_upstream_cohort_lineage",
                f"Cohort input {art_ref} comes from job {job_id} which is missing, outside run {run_id}, or not SUCCEEDED",
                role="candidate_cohort",
                input_role=entry.get("role"),
                artifact_ref=art_ref,
                producer_job_id=job_id,
                producer_status=job_row["status"] if job_row else None,
                branch_id=branch_id,
            )
        sealed = read_manifest(conn, job_id, missing_ok=True)
        completion = sealed.get("completion") if sealed else None
        outputs = (completion.get("outputs") or ()) if isinstance(completion, dict) else ()
        matched_out = any(
            isinstance(o, dict) and o.get("artifact_ref") == art_ref and o.get("sha256") == supplied_sha
            for o in outputs
        )
        if not sealed or not completion or completion.get("status") != "SUCCEEDED" or not matched_out:
            _refuse(
                "invalid_upstream_cohort_lineage",
                f"Cohort input {art_ref} is not confirmed in a sealed SUCCEEDED execution manifest for job {job_id}",
                role="candidate_cohort",
                input_role=entry.get("role"),
                artifact_ref=art_ref,
                producer_job_id=job_id,
                branch_id=branch_id,
            )
        if seat_routing._has_table(conn, "v6_nodes"):
            node_rows = conn.execute(
                "SELECT node_id, branch_id, status FROM v6_nodes WHERE run_id=? AND job_id=?",
                (run_id, job_id),
            ).fetchall()
            if node_rows and not any(r["status"] in ("SUCCEEDED", "REUSED") for r in node_rows):
                _refuse(
                    "invalid_upstream_cohort_lineage",
                    f"Cohort input {art_ref} comes from graph node(s) for job {job_id} with non-succeeded status",
                    role="candidate_cohort",
                    input_role=entry.get("role"),
                    artifact_ref=art_ref,
                    producer_job_id=job_id,
                    branch_id=branch_id,
                )
        return {
            "role": "candidate_cohort",
            "input_role": entry.get("role"),
            "artifact_ref": art_ref,
            "sha256": supplied_sha,
            "origin": origin,
            "producer_job_id": job_id,
            "lineage_status": "verified_upstream_job_output",
        }
    if origin in _VALID_COHORT_RUN_ORIGINS:
        return {
            "role": "candidate_cohort",
            "input_role": entry.get("role"),
            "artifact_ref": art_ref,
            "sha256": supplied_sha,
            "origin": origin,
            "lineage_status": "verified_run_input",
        }
    if explicitly_adopted:
        return {
            "role": "candidate_cohort",
            "input_role": entry.get("role"),
            "artifact_ref": art_ref,
            "sha256": supplied_sha,
            "origin": origin or None,
            "lineage_status": "verified_adopted_cohort",
        }
    if workspace_step:
        from . import workspace_objects
        if workspace_objects._table_exists(conn, "workspace_edges"):
            imp_row = conn.execute(
                "SELECT src_run, src_ref, src_sha FROM workspace_edges "
                "WHERE dst_run=? AND dst_ref=? AND relation='cross_run_import' LIMIT 1",
                (run_id, art_ref),
            ).fetchone()
            if imp_row is not None:
                src_run = imp_row["src_run"]
                src_ref = imp_row["src_ref"]
                src_sha = imp_row["src_sha"] or supplied_sha
                if (
                    not isinstance(src_run, str)
                    or not src_run
                    or not isinstance(src_ref, str)
                    or not src_ref
                    or (src_run, src_ref) in _seen
                    or src_sha != supplied_sha
                ):
                    _refuse(
                        "invalid_upstream_cohort_lineage",
                        f"Cross-run imported cohort {art_ref} has cyclic, missing, or digest-mismatched source edge",
                        role="candidate_cohort",
                        input_role=entry.get("role"),
                        artifact_ref=art_ref,
                        src_run=src_run,
                        src_ref=src_ref,
                        branch_id=branch_id,
                    )
                src_lineage = _verify_cohort_lineage(
                    conn,
                    src_run,
                    None,
                    {"artifact_ref": src_ref, "sha256": src_sha, "role": entry.get("role")},
                    explicitly_adopted=False,
                    workspace_step=True,
                    _seen=_seen | {(run_id, art_ref)},
                )
                return {
                    "role": "candidate_cohort",
                    "input_role": entry.get("role"),
                    "artifact_ref": art_ref,
                    "sha256": supplied_sha,
                    "origin": origin or None,
                    "kind": art_row["kind"],
                    "src_run": src_run,
                    "src_ref": src_ref,
                    "source_lineage": src_lineage,
                    "lineage_status": "cross_run_imported_cohort",
                }
        if origin == "HOST_PUT":
            return {
                "role": "candidate_cohort",
                "input_role": entry.get("role"),
                "artifact_ref": art_ref,
                "sha256": supplied_sha,
                "origin": origin,
                "kind": art_row["kind"],
                "lineage_status": "workspace_authored_cohort",
            }
        if origin == "BACKEND" and (art_row["kind"] or "") == "derived_transform":
            return {
                "role": "candidate_cohort",
                "input_role": entry.get("role"),
                "artifact_ref": art_ref,
                "sha256": supplied_sha,
                "origin": origin,
                "kind": art_row["kind"],
                "lineage_status": "derived_transform_cohort",
            }
    _refuse(
        "invalid_upstream_cohort_lineage",
        f"Cohort input {art_ref} lacks verified upstream job or run-input lineage (origin={origin or None!r})",
        role="candidate_cohort",
        input_role=entry.get("role"),
        artifact_ref=art_ref,
        origin=origin or None,
        branch_id=branch_id,
    )


def _verify_branch_adopted_versions(
    conn,
    run_id,
    owner,
    binding,
    frozen_inputs,
    *,
    capability=None,
    required_governed_roles=None,
):
    """Single-point per-role branch-adopted version and cohort lineage verification at Job admission."""
    from . import seat_routing

    branch_id = seat_routing.normalize_branch_id(_resolve_job_branch(conn, run_id, owner, binding))
    adopted = seat_routing.adopted_branch_versions(conn, run_id, branch_id)
    if owner.get("kind") == "graph_node" and (binding.get("research_condition_slice") or {}).get("versions"):
        # A commissioned node keeps its governing versions even if its Job reaches
        # admission after a later branch amendment.
        pins = binding["research_condition_slice"]["versions"]
        adopted = {**{role: pin for role, pin in adopted.items() if role not in seat_routing.RESEARCH_ROLES},
                   **{role: {"artifact_ref": pin["artifact_ref"], "artifact_sha256": pin["sha256"],
                             "decision_ref": pin["decision_ref"], "branch_id": pin["branch"]}
                      for role, pin in pins.items()}}
    assets = ArtifactService(conn)
    required_roles = _parse_required_governed_roles(required_governed_roles)
    required_roles_set = set(required_roles) if required_roles is not None else set()

    checked_roles = []
    checked_lineage_inputs = []
    governing_refs = []
    verified_roles_seen = set()
    supplied_roles_seen = set()
    is_ws_step = _is_workspace_step_owner(conn, run_id, owner)

    cohort_entries = []
    spec_entries = []
    supplied_target_spec = None

    for entry in frozen_inputs:
        gov_role = seat_routing.classify_governing_artifact_role(
            conn,
            run_id,
            entry["artifact_ref"],
            input_role=entry.get("role"),
            assets=assets,
        )
        if gov_role is None or gov_role == "research_conditions":
            continue
        if gov_role == "candidate_cohort":
            cohort_entries.append(entry)
        else:
            spec_entries.append((gov_role, entry))
            if gov_role == "target_spec" and supplied_target_spec is None:
                supplied_target_spec = entry

    # 1. Verify candidate_cohort / parent_cohort inputs via upstream lineage (no per-stage Lead re-adoption required).
    #    If the branch explicitly adopted a candidate_cohort in p0_branch_adopted_versions, still enforce exact match.
    for entry in cohort_entries:
        expected_coh = adopted.get("candidate_cohort")
        if expected_coh is not None:
            lineage_rec = _verify_cohort_lineage(conn, run_id, branch_id, entry, explicitly_adopted=True)
            supplied = (entry["artifact_ref"], entry["sha256"])
            if lineage_rec["lineage_status"] == "verified_reader_representation":
                supplied = (lineage_rec["parent_cohort_artifact_ref"], lineage_rec["parent_cohort_sha256"])
            if supplied != (expected_coh["artifact_ref"], expected_coh["artifact_sha256"]):
                _refuse(
                    "branch_adopted_version_mismatch",
                    f"Job input {entry['artifact_ref']} for role candidate_cohort does not match "
                    f"branch {branch_id}'s governing adopted version {expected_coh['artifact_ref']}",
                    role="candidate_cohort",
                    input_role=entry.get("role"),
                    supplied_artifact_ref=entry["artifact_ref"],
                    supplied_sha256=entry["sha256"],
                    expected_artifact_ref=expected_coh["artifact_ref"],
                    expected_sha256=expected_coh["artifact_sha256"],
                    branch_id=branch_id,
                    adopted_scope=expected_coh["branch_id"],
                    governing_decision_ref=expected_coh["decision_ref"],
                )
            checked_lineage_inputs.append(lineage_rec)
            governing_refs.append(expected_coh["decision_ref"])
            verified_roles_seen.add("candidate_cohort")
            checked_roles.append({
                "role": "candidate_cohort",
                "input_role": entry.get("role"),
                "artifact_ref": entry["artifact_ref"],
                "sha256": entry["sha256"],
                "expected_artifact_ref": expected_coh["artifact_ref"],
                "expected_sha256": expected_coh["artifact_sha256"],
                "governing_decision_ref": expected_coh["decision_ref"],
                "adopted_scope": expected_coh["branch_id"],
                "required": "candidate_cohort" in required_roles_set,
                "status": "verified",
            })
        else:
            lineage_rec = _verify_cohort_lineage(
                conn, run_id, branch_id, entry, explicitly_adopted=False, workspace_step=is_ws_step,
            )
            checked_lineage_inputs.append(lineage_rec)

    # 2. Per-role verification for governing spec roles (target_spec, evaluation_criteria).
    for gov_role, entry in spec_entries:
        is_required = gov_role in required_roles_set
        expected = adopted.get(gov_role)
        # Support 2-input boltz2-cofold-eval fallback: when no standalone evaluation_criteria is adopted on the
        # branch, an evaluation_criteria input pointing to the exact adopted gx.target_spec/2 containing embedded
        # evaluation_criteria is satisfied via that adopted target_spec.
        if (
            gov_role == "evaluation_criteria"
            and expected is None
            and "target_spec" in adopted
            and supplied_target_spec is not None
            and (entry["artifact_ref"], entry["sha256"]) == (supplied_target_spec["artifact_ref"], supplied_target_spec["sha256"])
            and (entry["artifact_ref"], entry["sha256"]) == (adopted["target_spec"]["artifact_ref"], adopted["target_spec"]["artifact_sha256"])
            and seat_routing.has_embedded_evaluation_criteria(conn, run_id, entry["artifact_ref"], assets=assets)
        ):
            ts_exp = adopted["target_spec"]
            governing_refs.append(ts_exp["decision_ref"])
            verified_roles_seen.add("evaluation_criteria")
            checked_roles.append({
                "role": "evaluation_criteria",
                "input_role": entry.get("role"),
                "artifact_ref": entry["artifact_ref"],
                "sha256": entry["sha256"],
                "expected_artifact_ref": ts_exp["artifact_ref"],
                "expected_sha256": ts_exp["artifact_sha256"],
                "governing_decision_ref": ts_exp["decision_ref"],
                "adopted_scope": ts_exp["branch_id"],
                "adopted_via": "embedded_in_target_spec",
                "required": is_required,
                "status": "verified",
            })
            continue

        if expected is None:
            if is_ws_step:
                same_as_target = (
                    gov_role == "evaluation_criteria"
                    and supplied_target_spec is not None
                    and (entry["artifact_ref"], entry["sha256"]) == (supplied_target_spec["artifact_ref"], supplied_target_spec["sha256"])
                )
                if same_as_target:
                    if seat_routing.has_embedded_evaluation_criteria(conn, run_id, entry["artifact_ref"], assets=assets):
                        supplied_roles_seen.add("evaluation_criteria")
                        checked_roles.append({
                            "role": "evaluation_criteria",
                            "input_role": entry.get("role"),
                            "artifact_ref": entry["artifact_ref"],
                            "sha256": entry["sha256"],
                            "supplied_via": "embedded_in_target_spec",
                            "required": is_required,
                            "status": "workspace_supplied_unadopted",
                        })
                        continue
                    checked_roles.append({
                        "role": "evaluation_criteria",
                        "input_role": entry.get("role"),
                        "artifact_ref": entry["artifact_ref"],
                        "sha256": entry["sha256"],
                        "required": is_required,
                        "status": "missing_embedded_evaluation_criteria",
                    })
                    if is_required:
                        _refuse(
                            "missing_required_governing_input",
                            f"Job {capability or 'unknown'} supplied target_spec {entry['artifact_ref']} as evaluation_criteria, "
                            f"but it contains no embedded evaluation_criteria",
                            role="evaluation_criteria",
                            input_role=entry.get("role"),
                            supplied_artifact_ref=entry["artifact_ref"],
                            supplied_sha256=entry["sha256"],
                            branch_id=branch_id,
                            capability=capability,
                            required_governed_roles=list(required_roles or ()),
                            checked_roles=checked_roles,
                        )
                    continue
                supplied_roles_seen.add(gov_role)
                checked_roles.append({
                    "role": gov_role,
                    "input_role": entry.get("role"),
                    "artifact_ref": entry["artifact_ref"],
                    "sha256": entry["sha256"],
                    "required": is_required,
                    "status": "workspace_supplied_unadopted",
                })
                continue
            role_entry = {
                "role": gov_role,
                "input_role": entry.get("role"),
                "artifact_ref": entry["artifact_ref"],
                "sha256": entry["sha256"],
                "required": is_required,
                "status": "no_governing_adoption",
            }
            checked_roles.append(role_entry)
            if is_required:
                _refuse(
                    "missing_required_governing_adoption",
                    f"Job {capability or 'unknown'} requires formally adopted governing version for role {gov_role} on branch {branch_id}",
                    role=gov_role,
                    input_role=entry.get("role"),
                    supplied_artifact_ref=entry["artifact_ref"],
                    supplied_sha256=entry["sha256"],
                    branch_id=branch_id,
                    capability=capability,
                    required_governed_roles=list(required_roles or ()),
                    checked_roles=checked_roles,
                )
            continue

        if (entry["artifact_ref"], entry["sha256"]) != (expected["artifact_ref"], expected["artifact_sha256"]):
            _refuse(
                "branch_adopted_version_mismatch",
                f"Job input {entry['artifact_ref']} for role {gov_role} does not match "
                f"branch {branch_id}'s governing adopted version {expected['artifact_ref']}",
                role=gov_role,
                input_role=entry.get("role"),
                supplied_artifact_ref=entry["artifact_ref"],
                supplied_sha256=entry["sha256"],
                expected_artifact_ref=expected["artifact_ref"],
                expected_sha256=expected["artifact_sha256"],
                branch_id=branch_id,
                adopted_scope=expected["branch_id"],
                governing_decision_ref=expected["decision_ref"],
            )
        governing_refs.append(expected["decision_ref"])
        verified_roles_seen.add(gov_role)
        checked_roles.append({
            "role": gov_role,
            "input_role": entry.get("role"),
            "artifact_ref": entry["artifact_ref"],
            "sha256": entry["sha256"],
            "expected_artifact_ref": expected["artifact_ref"],
            "expected_sha256": expected["artifact_sha256"],
            "governing_decision_ref": expected["decision_ref"],
            "adopted_scope": expected["branch_id"],
            "required": is_required,
            "status": "verified",
        })

    # 3. Fail-closed if any declared required role was missing altogether from frozen_inputs or adoptions.
    for req_role in (required_roles or ()):
        if req_role in verified_roles_seen:
            continue
        if is_ws_step and req_role not in adopted:
            if req_role in supplied_roles_seen:
                continue
            if (
                req_role == "evaluation_criteria"
                and supplied_target_spec is not None
                and seat_routing.has_embedded_evaluation_criteria(
                    conn, run_id, supplied_target_spec["artifact_ref"], assets=assets,
                )
            ):
                supplied_roles_seen.add("evaluation_criteria")
                checked_roles.append({
                    "role": "evaluation_criteria",
                    "input_role": supplied_target_spec.get("role"),
                    "artifact_ref": supplied_target_spec["artifact_ref"],
                    "sha256": supplied_target_spec["sha256"],
                    "supplied_via": "embedded_in_target_spec",
                    "required": True,
                    "status": "workspace_supplied_unadopted",
                })
                continue
        if req_role not in adopted:
            _refuse(
                "missing_required_governing_adoption",
                f"Job {capability or 'unknown'} requires formally adopted governing version for role {req_role} on branch {branch_id}",
                role=req_role,
                branch_id=branch_id,
                capability=capability,
                required_governed_roles=list(required_roles),
                checked_roles=checked_roles,
            )
        _refuse(
            "missing_required_governing_input",
            f"Job {capability or 'unknown'} is missing required governed input for role {req_role} on branch {branch_id}",
            role=req_role,
            branch_id=branch_id,
            capability=capability,
            required_governed_roles=list(required_roles),
            expected_artifact_ref=adopted[req_role]["artifact_ref"],
            expected_sha256=adopted[req_role]["artifact_sha256"],
            checked_roles=checked_roles,
        )

    # 4. Never allow mixed partial adoption (some governing roles verified, others missing) to pass as verified.
    role_statuses = {c["status"] for c in checked_roles}
    if "verified" in role_statuses and "no_governing_adoption" in role_statuses:
        missing_roles = [c["role"] for c in checked_roles if c["status"] != "verified"]
        _refuse(
            "incomplete_governing_adoption",
            f"Job {capability or 'unknown'} supplied governed inputs where role(s) {', '.join(missing_roles)} "
            f"lack formal adoption on branch {branch_id}",
            missing_roles=missing_roles,
            branch_id=branch_id,
            capability=capability,
            checked_roles=checked_roles,
        )

    unique_gov = list(dict.fromkeys(governing_refs))
    if (
        checked_roles
        and all(c["status"] == "verified" for c in checked_roles)
        and all(r in verified_roles_seen for r in (required_roles or ()))
    ):
        overall_status = "verified"
    elif "verified" in role_statuses and "workspace_supplied_unadopted" in role_statuses:
        overall_status = "mixed_adopted_and_workspace_supplied"
    elif "workspace_supplied_unadopted" in role_statuses:
        overall_status = "workspace_supplied_unadopted"
    elif required_roles is not None and len(required_roles) == 0 and not checked_roles:
        overall_status = "not_applicable"
    else:
        overall_status = "no_governing_adoption"

    receipt = {
        "status": overall_status,
        "branch_id": branch_id,
        "governing_decision_ref": unique_gov[0] if unique_gov else None,
        "required_governed_roles": list(required_roles) if required_roles is not None else [],
        "checked_roles": checked_roles,
        "checked_lineage_inputs": checked_lineage_inputs,
    }
    if overall_status == "not_applicable":
        receipt["ok"] = True
    if len(unique_gov) > 1:
        receipt["governing_decision_refs"] = unique_gov
    return receipt


def _record_job_admitted_action(conn, run_id, job_id, cap, owner, frozen_inputs, branch_verification):
    from . import seat_routing

    report_refs = []
    decision_ref = owner.get("decision_ref") or branch_verification.get("governing_decision_ref")
    if decision_ref:
        if seat_routing._has_table(conn, "p0_report_handoff_facts"):
            for (r_ref,) in conn.execute(
                "SELECT DISTINCT report_ref FROM p0_report_handoff_facts "
                "WHERE run_id=? AND fact_kind='decision_cited' AND decision_ref=?",
                (run_id, decision_ref),
            ):
                report_refs.append(r_ref)
        if seat_routing._has_table(conn, "v6_decisions"):
            drow = conn.execute(
                "SELECT request_json FROM v6_decisions WHERE run_id=? AND decision_ref=?",
                (run_id, decision_ref),
            ).fetchone()
            if drow and drow["request_json"]:
                req = store.loads(drow, "request_json", {})
                ev_refs = (req.get("decision") or {}).get("evidence_refs") or ()
                if ev_refs:
                    matched, _ = seat_routing.match_reports_for_citations(conn, run_id, ev_refs)
                    report_refs.extend(matched.keys())

    input_refs = [entry["artifact_ref"] for entry in frozen_inputs if entry.get("artifact_ref")]
    if input_refs:
        matched_inputs, _ = seat_routing.match_reports_for_citations(conn, run_id, input_refs)
        report_refs.extend(matched_inputs.keys())

    branch_id = owner.get("branch_id") or branch_verification.get("branch_id")
    if branch_id and branch_id != "run" and seat_routing._has_table(conn, "v62_modules"):
        mrow = conn.execute(
            "SELECT grant_json FROM v62_modules WHERE run_id=? AND branch_id=?",
            (run_id, branch_id),
        ).fetchone()
        if mrow and mrow["grant_json"]:
            grant = store.loads(mrow, "grant_json", {})
            grant_refs = [
                *(grant.get("commission_inputs") or ()),
                *(grant.get("input_refs") or ()),
            ]
            if grant_refs:
                matched_grant, _ = seat_routing.match_reports_for_citations(conn, run_id, grant_refs)
                report_refs.extend(matched_grant.keys())

    unique_reports = list(dict.fromkeys(report_refs))
    if not unique_reports:
        return
    seat_routing.record_action_materialized(
        conn,
        run_id,
        unique_reports,
        decision_ref=decision_ref,
        action_kind="job_admitted",
        action_ref=job_id,
        task_id=owner.get("task_id"),
        thread_id=owner.get("thread_id"),
        actor_kind="module" if owner.get("kind") == "durable_task" else "lead",
        detail={
            "capability": cap,
            "branch_id": branch_verification["branch_id"],
            "node_id": owner.get("node_id"),
        },
    )


def admit(conn, job_id, *, launch, bundle, inputs, resources, prepared):
    """Called under the same write lock as the new Job and its budget reservation."""
    row = conn.execute("SELECT * FROM jobs WHERE job_id=?", (job_id,)).fetchone()
    cap = launch["capability_version"]
    run_id = row["run_id"]
    from . import module_methods
    local = module_methods.for_request(conn, launch["request"])
    check_capability(conn, run_id, cap, review_probe=launch.get("purpose") == "probe", module_binding=local)
    binding = launch["request"].get("binding") or {}
    owner = _owner(conn, row, binding)
    if owner["kind"] == "durable_task":
        conn.execute("UPDATE jobs SET task_id=?,lease_ref=? WHERE job_id=?",
                     (owner["task_id"], owner["lease_id"], job_id))
    roles = {}
    for kind, owner_id in (("task", owner["task_id"]), ("workflow", run_id if owner.get("workflow_id") else None)):
        if owner_id:
            for item_id, dep in intent.snapshot(conn, run_id, kind, owner_id).items():
                if dep["role"] == "execution":
                    current = intent.read_item(conn, run_id, item_id)
                    if (dep["item_type"] not in intent.BAN_TYPES | {"resource_limit"} and
                            (current["status"] != "active" or current["sha256"] != dep["sha256"])):
                        _refuse("current_intent", "the execution assignment has a superseded dependency",
                                item_id=item_id)
                    if current["status"] == "active":
                        roles[item_id] = "execution"
    deps = intent.bind_dependencies(conn, run_id, "job", job_id, roles)
    checked_constraints = intent.active_items(conn, run_id, intent.BAN_TYPES | {"resource_limit"})
    frozen_inputs = [{key: entry[key] for key in ("role", "artifact_ref", "sha256", "bytes")}
                     for entry in inputs]
    required_governed_roles = (
        _resolve_required_governed_roles(conn, run_id, cap, local=local, bundle=bundle)
        if owner["kind"] in ("graph_node", "durable_task")
        else None
    )
    branch_verification = _verify_branch_adopted_versions(
        conn,
        run_id,
        owner,
        binding,
        frozen_inputs,
        capability=cap,
        required_governed_roles=required_governed_roles,
    )
    method = bundle["manifest"]
    params = launch["parameters"]
    levels = {"level": "provenance", "replay": "requires original runtime and data",
              "known_variation": ["host runtime and external inputs may vary"]}
    pinned_method = prepared["pinned_method"]
    if pinned_method and cap == shipped.GRID:
        levels = {"level": "deterministic_synthetic_cpu", "replay": "numeric observations on frozen inputs",
                  "known_variation": ["process identifiers, wall time and resource measurements"]}
    elif pinned_method and cap == shipped.ARTIFACT_ANALYSIS:
        levels = {"level": "deterministic_restricted_json_analysis", "replay": "frozen program, inputs, parameters and seed",
                  "known_variation": ["interpreter float roundoff, wall time and resource measurements"]}
    elif pinned_method:
        levels = {"level": "deterministic_coordinate_analysis", "replay": "deposited coordinates and frozen inputs",
                  "known_variation": ["floating-point roundoff, wall time and resource measurements"]}
    doc = {
        "schema": "gx.execution-manifest.admission/1", "job_id": job_id, "run_id": run_id, "owner": owner,
        "task_id": owner["task_id"], "attempt_id": owner["attempt_id"], "job_attempt": row["job_attempt"],
        "admitted_at": row["created_at"], "backend": row["scheduler_kind"],
        "request_sha256": launch["request_sha256"], "operation_key": row["idempotency_key"],
        "intent_dependencies": {key: {field: item[field] for field in ("version", "sha256", "item_type", "role")}
                                for key, item in deps.items()},
        "hard_constraints_at_admission": {k: {"version": v["version"], "sha256": v["sha256"]}
                                         for k, v in checked_constraints.items()},
        "inputs": frozen_inputs, "input_manifest": {"artifact_ref": launch["input_manifest_ref"],
                                                    "sha256": launch["input_manifest_sha256"]},
        "branch_version_verification": branch_verification,
        "datasets": [{"id": e["artifact_ref"], "version": e["sha256"], "sha256": e["sha256"]}
                     for e in frozen_inputs], "external_data_paths": method["required_data"],
        "source": prepared["source"], "capability": {"id": row["capability_id"],
                    "version": row["capability_version"], "sha256": launch["manifest_sha256"]},
        "model": {"id": None, "provider": None, "weights": launch["weights"],
                  "applicability": "no learned model" if pinned_method else "as declared by capability"},
        "parameters": params, "seeds": {k: v for k, v in params.items() if "seed" in k.lower()},
        "argv": launch["argv"], "limits": resources, "budget_reservation_ref": row["reservation_ref"],
        "runtime": prepared["runtime"], "evaluator": _evaluation(conn, binding),
        "reproducibility": levels,
    }
    if "input_edges" in binding and owner["kind"] == "graph_node":
        doc["input_edges"] = binding["input_edges"]
    if "science_contract" in binding and owner["kind"] == "graph_node":
        doc["science_contract"] = binding["science_contract"]
    if "research_condition_slice" in binding and owner["kind"] == "graph_node":
        doc["research_condition_slice"] = binding["research_condition_slice"]
    if any(item.get("nature") for item in method["outputs"]):
        from .v62_outputs import freeze_declarations
        doc.update(schema="gx.execution-manifest.admission/2",
                   output_declarations=freeze_declarations(method["outputs"], frozen_inputs,
                       optional_roles=cap_manifest.optional_input_roles(method)),
                   provenance_cursor=conn.execute("SELECT COALESCE(MAX(event_id),0) FROM events").fetchone()[0])
    if owner["kind"] == "graph_node":
        from . import capability_views, recipe_holdout
        if grade := recipe_holdout.at_admission(conn, run_id, owner["node_id"]):
            doc["recipe_evaluation"] = grade
        revision = capability_views.latest(conn, run_id)
        if local:
            entry = local["descriptor"]
            doc["module_capability"] = {key: local[key] for key in ("scope", "event_id", "revision")}
            doc["module_capability"].update({key: entry[key] for key in ("portable_sha256", "plugin", "provider_closure") if key in entry})
        elif revision:
            entry = next(record for record in revision["catalog"] if record["capability_version"] == cap)
            doc["goal_capability"] = {"revision":revision["revision"], "view_sha256":revision["digest"],
                                      **{key:entry[key] for key in ("portable_sha256","plugin","provider_closure")
                                         if key in entry}}
        else:
            from ..plugins import goal
            entry = next((item for item in goal.catalog(conn, run_id) if item["capability_version"] == cap), {})
        if "execution_provider" in prepared:
            doc["execution_provider"] = prepared["execution_provider"]
            doc["program_sha256"] = prepared["program_sha256"]
            if "external_data_sha256" in prepared:
                doc["external_data_sha256"] = prepared["external_data_sha256"]
        if context := prepared.get("deployment_environment"):
            doc["execution_observation"] = {"deployment_environment": context,
                                            "provider_sha256": (entry.get("plugin") or {}).get("sha256")}
    if prepared.get("method_dependencies"):
        doc["method_dependencies"] = dict(prepared["method_dependencies"])
    conn.execute("INSERT INTO p0_execution_manifests(job_id,admission_json,admission_sha256) VALUES(?,?,?)",
                 (job_id, ids.canonical_json(doc), ids.sha256_of_obj(doc)))
    _record_job_admitted_action(conn, run_id, job_id, cap, owner, frozen_inputs, branch_verification)


def require_current(conn, job_id):
    if not intent.job_current(conn, job_id):
        _refuse("current_intent", "current Intent excludes this Job's execution", job_id=job_id)


def acquires_material(conn, job_id):
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='p0_execution_manifests'").fetchone():
        return False
    return conn.execute("""SELECT 1 FROM p0_execution_manifests m,
        json_each(
            CASE WHEN json_valid(m.admission_json) AND json_type(m.admission_json,'$.output_declarations')='array'
                 THEN m.admission_json ELSE '{"output_declarations":[]}' END,
            '$.output_declarations'
        ) d
        WHERE m.job_id=? AND d.type='object'
          AND json_type(CASE WHEN d.type='object' THEN d.value ELSE '{}' END,'$.acquired_material')='object'
        LIMIT 1""", (job_id,)).fetchone() is not None


def prepare_launch(conn, job_id):
    """Verify any frozen external data outside the Job writer, including on a cold launch."""
    saved = conn.execute("SELECT admission_json FROM p0_execution_manifests WHERE job_id=?",
                         (job_id,)).fetchone()
    if not saved:
        return None
    admission = store.loads(saved, "admission_json")
    if expected := admission.get("external_data_sha256"):
        from .v6_jobs import required_data_pins
        try:
            observed = required_data_pins(expected, site_snapshots=True)
        except SchemaInvalid as exc:
            raise SchemaInvalid(exc.message, details={**exc.details, "reason": "external_data_changed"}) from exc
        if observed != expected:
            _refuse("external_data_changed", "The external data differ from the Job's admission", job_id=job_id)
    return admission


def check_launch(conn, job_id, admission):
    require_current(conn, job_id)
    if admission:
        owner = admission["owner"]
        if owner["kind"] == "durable_task":
            from .roots import require_binding
            try:
                require_binding(conn, admission["run_id"], owner["thread_id"])
            except GxError as exc:
                _refuse("superseded_attempt", "the attempt no longer owns this launch",
                        task_id=owner["task_id"], cause=exc.code)


def complete(conn, job_id):
    """The historical completion is immutable even if current scientific eligibility changes."""
    head = conn.execute("SELECT admission_sha256,admission_json FROM p0_execution_manifests WHERE job_id=?",
                        (job_id,)).fetchone()
    if head is None:
        return  # Historical Jobs have no prospective P0 manifest.
    row = conn.execute("SELECT * FROM jobs WHERE job_id=?", (job_id,)).fetchone()
    out = store.loads(row, "outcome_json", {})
    runner = out.get("runner") or {}
    outputs = out.get("outputs") or []
    logs = [entry for entry in outputs if entry["kind"] in ("job_stdout", "job_stderr")]
    admission_doc = store.loads(head, "admission_json")
    doc = {"schema": "gx.execution-manifest.completion/1", "admission_sha256": head["admission_sha256"],
           "job_id": job_id, "status": row["status"], "backend": row["scheduler_kind"],
           "backend_job_id": row["scheduler_ref"], "submitted_at": row["submitted_at"],
           "started_at": runner.get("started_at"), "finished_at": runner.get("finished_at") or row["finished_at"],
           "settled_at": row["finished_at"], "exit_code": row["exit_code"], "runner": runner,
           "measured": store.loads(row, "measured_json", {}), "gpu": out.get("gpu"),
           "outputs": [e for e in outputs if e["kind"] not in ("job_stdout", "job_stderr")],
           "logs": logs, "failure": out.get("failure"), "recovery_artifact": out.get("kept"),
           **{key: out[key] for key in ("sci_verification_receipt", "reading_assessments", "runtime_dependencies") if out.get(key)},
           "lineage_reading": upcasters.LINEAGE_READING,
           "current_at_completion": intent.job_current(conn, job_id)}
    conflict = runtime_dependency_conflict(admission_doc, doc)
    if conflict is not None:
        doc["runtime_dependency_conflict"] = conflict
    if "output_declarations" in admission_doc:
        doc["schema"] = "gx.execution-manifest.completion/2"
    conn.execute("UPDATE p0_execution_manifests SET completion_json=?,completion_sha256=?"
                 " WHERE job_id=? AND completion_json IS NULL",
                 (ids.canonical_json(doc), ids.sha256_of_obj(doc), job_id))


def runtime_dependency_conflict(admission, completion):
    """Compare worker runtime dependency digests against admission under the same digest spec."""
    from ..capabilities import pkg_digest
    return pkg_digest.runtime_dependency_conflict(admission, completion)


def has_runtime_dependency_conflict(conn, job_id) -> bool:
    """True iff the settled physical Job recorded an explicit runtime dependency conflict."""
    if not job_id:
        return False
    row = conn.execute(
        "SELECT admission_json, completion_json FROM p0_execution_manifests WHERE job_id=?",
        (job_id,),
    ).fetchone()
    if row is None or not row["completion_json"]:
        return False
    completion = store.loads(row, "completion_json")
    if isinstance(completion, dict) and completion.get("runtime_dependency_conflict"):
        return True
    if not isinstance(completion, dict) or not completion.get("runtime_dependencies"):
        return False
    admission = store.loads(row, "admission_json")
    return runtime_dependency_conflict(admission, completion) is not None


def runtime_dependencies_verified_for_reuse(conn, job_id, *, record=None) -> bool:
    """True iff a completed physical Job satisfies the comparable-observation reuse gate.

    - Jobs whose admission declares no runtime dependencies return True (when no conflict exists).
    - Jobs whose admission declares ``package_content_sha256:*``, ``python_pkg:*``, or ``python``
      under ``method_dependencies`` MUST have verified non-conflicting comparable launch and
      finish observations under the exact matching ``digest_spec``.
    - Missing manifest rows for historical pre-manifest jobs fall back to inspecting
      ``v6_job_attempts.identity_json``: if any declared runtime dependencies exist without
      a verifiable manifest, return False (fail-closed for reuse, never blocking fresh runs).
    """
    from ..capabilities import pkg_digest
    if not job_id:
        return False
    proof = record
    if proof is None:
        row = conn.execute(
            "SELECT admission_json, completion_json FROM p0_execution_manifests WHERE job_id=?",
            (job_id,),
        ).fetchone()
        if row is None:
            # Historical pre-manifest job: allow reuse ONLY if no runtime dependencies were declared.
            att = conn.execute(
                "SELECT a.identity_json FROM v6_nodes n JOIN v6_job_attempts a USING(node_id) "
                "WHERE n.job_id=? AND a.reused_from IS NULL ORDER BY n.rowid LIMIT 1",
                (job_id,),
            ).fetchone()
            if att is None:
                return True
            ident = json.loads(att["identity_json"])
            return pkg_digest.runtime_dependencies_verified_for_reuse(
                {"method_dependencies": ident.get("method_dependencies") or {}},
                None,
            )
        if not row["completion_json"]:
            return False
        admission = store.loads(row, "admission_json")
        completion = store.loads(row, "completion_json")
    else:
        admission = proof.get("admission")
        completion = proof.get("completion")
        if completion is None:
            return False
    return pkg_digest.runtime_dependencies_verified_for_reuse(admission, completion)


def _valid_manifest_pin(pin, *, require_full=True):
    """Validate a manifest input/operand pin without hashing unverified JSON types."""
    if not isinstance(pin, dict):
        return None
    role = pin.get("role")
    aref = pin.get("artifact_ref")
    sha = pin.get("sha256")
    if not isinstance(aref, str) or not aref:
        return None
    if require_full:
        if not isinstance(role, str) or not role or not isinstance(sha, str) or not sha:
            return None
    else:
        if role is not None and (not isinstance(role, str) or not role):
            return None
        if sha is not None and (not isinstance(sha, str) or not sha):
            return None
    return (role, aref, sha)


def admission_structure_valid(admission, *, completion=None):
    """Verify minimum structural shape of a sealed admission (and optional completion) manifest."""
    if not isinstance(admission, dict):
        return False
    adm_schema = admission.get("schema")
    comp_schema = completion.get("schema") if isinstance(completion, dict) else None
    is_adm_v1 = adm_schema == "gx.execution-manifest.admission/1"
    is_adm_v2 = adm_schema == "gx.execution-manifest.admission/2"
    is_comp_v1 = comp_schema == "gx.execution-manifest.completion/1"
    is_comp_v2 = comp_schema == "gx.execution-manifest.completion/2"
    is_versioned = bool(is_adm_v1 or is_adm_v2 or is_comp_v1 or is_comp_v2)

    # 1. `output_declarations`: explicit null/non-list is always invalid; key is required on v2 manifests.
    if is_adm_v2 or is_comp_v2:
        if not isinstance(admission.get("run_id"), str) or not admission["run_id"]:
            return False
        cap = admission.get("capability")
        if (
            not isinstance(cap, dict)
            or not isinstance(cap.get("id"), str) or not cap["id"]
            or not isinstance(cap.get("version"), str) or not cap["version"]
        ):
            return False
        if is_adm_v2:
            if not isinstance(admission.get("parameters"), dict):
                return False
        elif "parameters" in admission and not isinstance(admission["parameters"], dict):
            return False
    else:
        if "run_id" in admission and (not isinstance(admission["run_id"], str) or not admission["run_id"]):
            return False
        if "capability" in admission and not isinstance(admission["capability"], (dict, str)):
            return False
        if "parameters" in admission and not isinstance(admission["parameters"], dict):
            return False
    if "output_declarations" in admission:
        decls = admission["output_declarations"]
        if not isinstance(decls, list):
            return False
        for d in decls:
            if not isinstance(d, dict):
                return False
            if not isinstance(d.get("name"), str) or not d["name"]:
                return False
            if (is_adm_v2 or is_comp_v2) and (not isinstance(d.get("kind"), str) or not d["kind"]):
                return False
            if "source_roles" in d and d["source_roles"] is not None:
                if not isinstance(d["source_roles"], list) or not all(isinstance(r, str) for r in d["source_roles"]):
                    return False
            if "metric_specs" in d and d["metric_specs"] is not None:
                if not isinstance(d["metric_specs"], dict):
                    return False
                if (is_adm_v2 or is_comp_v2) and d["metric_specs"]:
                    if not all(
                        isinstance(spec, dict) and isinstance(spec.get("reader"), str) and bool(spec["reader"])
                        for spec in d["metric_specs"].values()
                    ):
                        return False
    else:
        if is_adm_v2 or is_comp_v2:
            return False
        decls = None

    if "science_contract" in admission and admission["science_contract"] is not None:
        sc = admission["science_contract"]
        if not isinstance(sc, dict):
            return False
        if "claim_dependencies" in sc:
            if sc["claim_dependencies"] is None:
                if is_versioned:
                    return False
            elif not isinstance(sc["claim_dependencies"], dict):
                return False
        if "metric_scopes" in sc and sc["metric_scopes"] is not None:
            ms = sc["metric_scopes"]
            if not isinstance(ms, dict) or not all(
                isinstance(v, dict) and all(isinstance(p, str) and p.startswith("/") for p in v.values())
                for v in ms.values()
            ):
                return False

    # 2. `inputs`: explicit null/non-list is always invalid; key & full string pins required on versioned/declared manifests.
    require_inputs = bool(is_versioned or decls or admission.get("science_contract"))
    if "inputs" in admission:
        inputs = admission["inputs"]
        if not isinstance(inputs, list):
            return False
    else:
        if require_inputs:
            return False
        inputs = None

    admitted_pins = set()
    if inputs is not None:
        for pin in inputs:
            key = _valid_manifest_pin(pin, require_full=require_inputs)
            if key is None:
                return False
            admitted_pins.add(key)

    # 3. `completion.outputs`: explicit null/non-list is always invalid; key is required on versioned/declared manifests.
    if completion is not None:
        if not isinstance(completion, dict):
            return False
        if is_versioned and (not isinstance(completion.get("status"), str) or not completion["status"]):
            return False
        if "outputs" in completion:
            outs = completion["outputs"]
            if not isinstance(outs, list) or not all(isinstance(o, dict) for o in outs):
                return False
        else:
            if is_versioned or ("output_declarations" in admission):
                return False
            outs = None
        # 4. Validate output names, binding shapes, scalar pin types (never hash unverified JSON values),
        #    and on versioned manifests enforce operand membership in admitted inputs.
        if outs is not None:
            for out in outs:
                if is_versioned:
                    if not isinstance(out.get("output_name"), str) or not out["output_name"]:
                        return False
                    if not isinstance(out.get("artifact_ref"), str) or not out["artifact_ref"]:
                        return False
                    if not isinstance(out.get("sha256"), str) or not out["sha256"]:
                        return False
                elif "output_name" in out and (not isinstance(out["output_name"], str) or not out["output_name"]):
                    return False
                if "source_inputs" in out:
                    s_in = out["source_inputs"]
                    if not isinstance(s_in, list):
                        return False
                    for p in s_in:
                        pkey = _valid_manifest_pin(p, require_full=True)
                        if pkey is None or (is_versioned and pkey not in admitted_pins):
                            return False
                for dep_key in ("claim_dependencies", "endpoint_dependencies"):
                    if dep_key not in out:
                        continue
                    deps = out[dep_key]
                    if not isinstance(deps, dict):
                        return False
                    for binding in deps.values():
                        if not isinstance(binding, dict):
                            return False
                        if "inputs" not in binding or not isinstance(binding["inputs"], list):
                            return False
                        for p in binding["inputs"]:
                            pkey = _valid_manifest_pin(p, require_full=True)
                            if pkey is None or (is_versioned and pkey not in admitted_pins):
                                return False
                        if "metrics" in binding and (
                            not isinstance(binding["metrics"], list)
                            or not all(isinstance(m, str) for m in binding["metrics"])
                        ):
                            return False
                        if "missing_roles" in binding and (
                            not isinstance(binding["missing_roles"], list)
                            or not all(isinstance(r, str) for r in binding["missing_roles"])
                        ):
                            return False
    return True


def read_manifest(conn, job_id, *, missing_ok=False):
    try:
        row = conn.execute("SELECT * FROM p0_execution_manifests WHERE job_id=?", (job_id,)).fetchone()
    except sqlite3.OperationalError as exc:
        if "no such table" in str(exc).lower():
            row = None
        else:
            raise
    if row is None:
        if missing_ok:
            return None
        _refuse("missing_manifest", "no prospective execution manifest for this Job", job_id=job_id)
    try:
        admission = store.loads(row, "admission_json")
        completion = store.loads(row, "completion_json")
    except (ValueError, TypeError):
        _refuse("integrity_mismatch", "malformed execution manifest JSON", job_id=job_id)
    if (not isinstance(admission, dict) or (completion is not None and not isinstance(completion, dict))
            or ids.sha256_of_obj(admission) != row["admission_sha256"] or admission.get("job_id") != job_id
            or (completion is not None and (ids.sha256_of_obj(completion) != row["completion_sha256"]
                or completion.get("admission_sha256") != row["admission_sha256"]
                or completion.get("job_id") != job_id))):
        _refuse("integrity_mismatch", "execution manifest digest mismatch", job_id=job_id)
    if not admission_structure_valid(admission, completion=completion):
        _refuse("integrity_mismatch", "malformed execution manifest structure", job_id=job_id)
    return {"job_id": job_id, "admission": admission, "completion": completion,
            "admission_hash": row["admission_sha256"], "manifest_hash": row["completion_sha256"]}


def verify_artifact_pin(artifacts, pinned):
    verified = artifacts.verify(pinned["artifact_ref"])
    if not verified["ok"] or verified["observed_sha256"] != pinned["sha256"]:
        _refuse("integrity_mismatch", "artifact bytes differ from their recorded digest",
                artifact_ref=pinned["artifact_ref"])


def validate_evidence(conn, *, run_id, job_id, artifact_ref):
    """Validate the exact scientific output and original inputs against current GX authority."""
    with store.transaction(conn):
        manifest = read_manifest(conn, job_id)
        admission, result = manifest["admission"], manifest["completion"]
        if admission["run_id"] != run_id:
            _refuse("artifact_mismatch", "the Job belongs to another research run")
        if not result or result["status"] != "SUCCEEDED":
            _refuse("incomplete_job", "the Job has no successful execution receipt")
        output = next((e for e in result["outputs"] if e["artifact_ref"] == artifact_ref), None)
        if output is None:
            _refuse("artifact_mismatch", "this artifact is absent from the job's scientific outputs",
                    artifact_ref=artifact_ref, job_id=job_id)
        if "runner_sha256" in output and output["runner_sha256"] != output["sha256"]:
            _refuse("integrity_mismatch", "the published output does not match the detached runner's file receipt",
                    artifact_ref=artifact_ref, runner_sha256=output["runner_sha256"], published_sha256=output["sha256"])
        require_current(conn, job_id)
        artifacts = ArtifactService(conn)
        try:
            actual = artifacts.describe(artifact_ref)
            if actual["job_id"] != job_id or actual["run_id"] != run_id or actual["origin"] != "JOB_OUTPUT":
                _refuse("artifact_mismatch", "artifact ownership differs from the Job receipt")
            for pinned in [admission["input_manifest"], *admission["inputs"], output]:
                verify_artifact_pin(artifacts, pinned)
        except GxError as exc:
            if isinstance(exc, SchemaInvalid):
                raise
            _refuse("integrity_mismatch", "unable to verify the frozen execution artifact",
                    artifact_ref=artifact_ref, cause=exc.code)
        return {"job_id": job_id, "manifest_hash": manifest["manifest_hash"],
                "admission_hash": manifest["admission_hash"], "artifact_ref": artifact_ref, "sha256": output["sha256"]}
