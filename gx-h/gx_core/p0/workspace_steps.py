"""Non-terminating compute step submission sharing GX's graph, scheduler, and JobService (Phase 24)."""
from __future__ import annotations

import json
import os
from pathlib import Path
import sqlite3
import time
from typing import Any, Mapping, Sequence
import uuid

from ..artifacts import ArtifactService
from ..capabilities import manifest as cap_manifest, registry, shipped
from ..domain import clock, ids
from ..errors import SchemaInvalid, ScopeDenied
from ..persistence import store
from . import workspace_objects

INSTANCE = "gx.v6.instance"
TERMINAL_NODE_STATES = frozenset({"SUCCEEDED", "REUSED", "FAILED", "CANCELLED", "BLOCKED", "SKIPPED_UPSTREAM_EMPTY"})


def _workspace_routing_scope(
    conn: sqlite3.Connection,
    run_id: str,
    active_by_cv: Mapping[str, list[dict[str, Any]]],
    *,
    ws_enabled: bool,
) -> dict[str, Any]:
    """Single source of truth for workspace Run-level capability routing & discovery eligibility.

    Reuses `atomic_select.explicitly_disabled_run`, `pi_method_scope.pi_disabled_capabilities`,
    `intent`, and frozen `pi_method_groups` from `runs.inputs_json` so `gx methods` and
    `gx_run_step` never drift.
    """
    from . import atomic_select, intent, pi_method_scope

    disabled_set = set(pi_method_scope.pi_disabled_capabilities(conn, run_id))
    run_row = conn.execute("SELECT inputs_json FROM runs WHERE run_id=?", (run_id,)).fetchone()
    inputs_doc = json.loads(run_row["inputs_json"]) if (run_row and run_row["inputs_json"]) else {}
    run_inputs = inputs_doc.get("inputs") if isinstance(inputs_doc, dict) and isinstance(inputs_doc.get("inputs"), dict) else {}
    p0_spec = run_inputs.get("p0_spec") if isinstance(run_inputs.get("p0_spec"), dict) else {}
    for k in ("disabled_capabilities", "paused_capabilities"):
        vals = p0_spec.get(k)
        if isinstance(vals, list):
            disabled_set.update(str(v) for v in vals if isinstance(v, str))

    goal_row = conn.execute("SELECT capabilities_json FROM v6_goals WHERE run_id=?", (run_id,)).fetchone()
    if goal_row is None:
        raise ScopeDenied(f"Run {run_id} has no initialized v6_goals record")
    granted = json.loads(goal_row["capabilities_json"] or "{}")
    withdrawn_set = atomic_select.explicitly_disabled_run(conn, run_id)
    bans = intent.active_items(conn, run_id, intent.BAN_TYPES)

    def _is_banned(cap_s: str) -> bool:
        if "@" not in cap_s:
            return any(cap_s in (r["value"].get("forbidden_capabilities") or ()) for r in bans.values())
        name, _, ver = cap_s.partition("@")
        return bool(intent.forbidden_capability(name, ver or None, bans))

    def _is_pi_disabled(cap_s: str) -> bool:
        return cap_s in disabled_set or cap_s.split("@", 1)[0] in disabled_set

    all_known_cvs = set(granted) | (set(active_by_cv) if ws_enabled else set())
    expanded_disabled = set(disabled_set) | set(withdrawn_set)
    for cv in all_known_cvs:
        if _is_pi_disabled(cv):
            expanded_disabled.add(cv)

    allowed_ceiling = pi_method_scope.ceiling(conn, run_id)
    enabled_caps = {cv for cv in granted if cv not in expanded_disabled and not _is_banned(cv)}
    selectable_caps = (
        {
            cv: rows[0]
            for cv, rows in active_by_cv.items()
            if cv not in enabled_caps
            and cv not in expanded_disabled
            and not _is_banned(cv)
            and (allowed_ceiling is None or cv in allowed_ceiling)
        }
        if ws_enabled
        else {}
    )
    scope_info: dict[str, Any] = {
        "enabled": enabled_caps,
        "selectable": selectable_caps,
        "disabled": expanded_disabled,
        "is_banned": _is_banned,
        "pi_method_groups": run_inputs.get("pi_method_groups"),
    }
    return {
        "scope_info": scope_info,
        "granted": granted,
        "allowed_ceiling": allowed_ceiling,
        "run_inputs": run_inputs,
        "disabled_set": disabled_set,
        "withdrawn_set": withdrawn_set,
        "expanded_disabled": expanded_disabled,
        "all_known_cvs": all_known_cvs,
        "is_banned": _is_banned,
        "is_pi_disabled": _is_pi_disabled,
    }


def run_bound_providers(
    conn: sqlite3.Connection,
    run_id: str,
    run_inputs: Mapping[str, Any] | None = None,
) -> dict[str, str]:
    """Return `{capability_version: 'provider_id@version'}` for active or Goal-pinned providers in this Run."""
    from . import capability_views
    from ..plugins import goal as goal_plugins

    out: dict[str, str] = {}
    if run_inputs is None:
        run_row = conn.execute("SELECT inputs_json FROM runs WHERE run_id=?", (run_id,)).fetchone()
        inputs_doc = json.loads(run_row["inputs_json"]) if (run_row and run_row["inputs_json"]) else {}
        run_inputs = inputs_doc.get("inputs") if isinstance(inputs_doc, dict) and isinstance(inputs_doc.get("inputs"), dict) else {}
    for opt_map in (capability_views.goal_options(run_inputs), capability_views.bound_options(conn, run_id, run_inputs)):
        for cap, opt in (opt_map or {}).items():
            if isinstance(opt, Mapping) and isinstance(opt.get("provider"), str) and opt["provider"]:
                out[str(cap)] = opt["provider"]
    try:
        for row in goal_plugins.catalog(conn, run_id):
            cv = row.get("capability_version")
            pl = row.get("plugin")
            if isinstance(cv, str) and isinstance(pl, Mapping) and pl.get("id") and pl.get("version"):
                out[cv] = f"{pl['id']}@{pl['version']}"
    except Exception:
        pass
    return out


def _ensure_capability_granted(
    conn: sqlite3.Connection,
    run_id: str,
    raw_capability: str,
    *,
    provider: str | None = None,
) -> str:
    """Resolve `raw_capability` (exact `cap@ver` or unversioned `cap`) via GX's canonical version routing
    (`atomic_select.resolve_capability_ref` / `version_routing`) and canonical provider selection
    (`goal.select_providers_from_index`, Goal `bound_options`, or explicit `provider`), pinning into Run capabilities."""
    from . import atomic_select, capability_views
    from ..errors import VersionImmutable
    from ..plugins import goal as goal_plugins, static_catalog_index

    if not isinstance(raw_capability, str) or not raw_capability.strip():
        raise SchemaInvalid(
            "capability must be a nonempty string",
            details={"reason": "workspace_step_invalid", "field": "capability"},
        )
    req_provider: str | None = None
    if provider is not None:
        if not isinstance(provider, str) or not provider.strip():
            raise SchemaInvalid(
                "provider must be a nonempty string when specified",
                details={"reason": "workspace_step_invalid", "field": "provider"},
            )
        req_provider = provider.strip()
    cap_req = raw_capability.strip()
    ws_enabled = workspace_objects.workspace_api_version(conn, run_id) >= 1

    idx = static_catalog_index.build_index() if ws_enabled else {"active_methods": []}
    active = idx.get("active_methods") or []
    active_by_cv: dict[str, list[dict[str, Any]]] = {}
    for row in active:
        cv = str(row.get("capability_version") or "")
        if cv:
            active_by_cv.setdefault(cv, []).append(row)

    ctx = _workspace_routing_scope(conn, run_id, active_by_cv, ws_enabled=ws_enabled)
    scope_info = ctx["scope_info"]
    granted = ctx["granted"]
    run_inputs = ctx["run_inputs"]
    withdrawn_set = ctx["withdrawn_set"]
    all_known_cvs = ctx["all_known_cvs"]
    _is_banned = ctx["is_banned"]
    _is_pi_disabled = ctx["is_pi_disabled"]

    if _is_pi_disabled(cap_req):
        raise ScopeDenied(
            f"Capability {cap_req!r} is explicitly disabled for this Run",
            details={"reason": "pi_capability_restricted", "capability": cap_req},
        )
    if cap_req in withdrawn_set:
        raise ScopeDenied(
            f"Capability {cap_req!r} was explicitly disabled in this Run; refusing automatic re-enable",
            details={"reason": "capability_explicitly_disabled", "capability": cap_req},
        )
    if _is_banned(cap_req):
        raise ScopeDenied(
            f"Capability {cap_req!r} is forbidden by active human intent",
            details={"reason": "capability_banned", "capability": cap_req},
        )

    def _verify_granted_provider(cap_s: str) -> str:
        if req_provider is not None:
            active_provs = run_bound_providers(conn, run_id, run_inputs)
            act_prov = active_provs.get(cap_s)
            if act_prov and act_prov != req_provider:
                raise VersionImmutable(
                    f"Capability {cap_s!r} is already bound to provider {act_prov!r} in this Run, not {req_provider!r}"
                )
        return cap_s

    # Fast path for exact pinned capability already granted in this Run.
    if "@" in cap_req and cap_req in granted:
        return _verify_granted_provider(cap_req)

    receipt_out: dict[str, Any] = {}
    chosen, choices, refusal = atomic_select.resolve_capability_ref(
        cap_req, scope_info, conn=conn, run_id=run_id, receipt_out=receipt_out,
    )
    if chosen is None:
        if refusal == "banned":
            raise ScopeDenied(
                f"Capability {cap_req!r} is forbidden by active human intent",
                details={"reason": "capability_banned", "capability": cap_req},
            )
        if refusal == "explicitly_disabled":
            is_pi = _is_pi_disabled(cap_req) or any(
                _is_pi_disabled(cv) for cv in all_known_cvs if cv.split("@", 1)[0] == cap_req.split("@", 1)[0]
            )
            raise ScopeDenied(
                f"Capability {cap_req!r} is explicitly disabled for this Run",
                details={"reason": "pi_capability_restricted" if is_pi else "capability_explicitly_disabled", "capability": cap_req},
            )
        if refusal == "no_verified_default_version":
            raise SchemaInvalid(
                f"Capability {cap_req!r} has no verified non-quarantined default version; specify an explicit cap@version if intended",
                details={
                    "reason": "no_verified_default_version",
                    "capability": cap_req,
                    **({"routing_receipt": receipt_out} if receipt_out else {}),
                },
            )
        if refusal == "selection_required":
            raise SchemaInvalid(
                f"Capability {cap_req!r} matches multiple versions ({', '.join(choices)}); specify an explicit cap@version",
                details={"reason": "capability_selection_required", "capability": cap_req, "choices": choices},
            )
        if not ws_enabled:
            raise ScopeDenied(
                f"Capability {cap_req!r} is not granted to this Run",
                details={"reason": "capability_not_in_catalog", "capability": cap_req},
            )
        allowed_ceiling = ctx.get("allowed_ceiling")
        if allowed_ceiling is not None and (
            cap_req in active_by_cv
            or ("@" not in cap_req and any(cv.split("@", 1)[0] == cap_req for cv in active_by_cv))
        ):
            from . import pi_method_scope as _pms_req
            _pms_req.require(conn, run_id, cap_req)
        raise SchemaInvalid(
            f"Unknown site capability {cap_req!r}",
            details={"reason": "capability_not_in_catalog", "capability": cap_req},
        )

    if chosen in granted:
        return _verify_granted_provider(chosen)
    if _is_pi_disabled(chosen):
        raise ScopeDenied(
            f"Capability {chosen!r} is explicitly disabled for this Run",
            details={"reason": "pi_capability_restricted", "capability": chosen},
        )
    if chosen in withdrawn_set:
        raise ScopeDenied(
            f"Capability {chosen!r} was explicitly disabled in this Run; refusing automatic re-enable",
            details={"reason": "capability_explicitly_disabled", "capability": chosen},
        )
    if _is_banned(chosen):
        raise ScopeDenied(
            f"Capability {chosen!r} is forbidden by active human intent",
            details={"reason": "capability_banned", "capability": chosen},
        )

    # Never reverse an explicit Run-level capability withdrawal recorded via research.capabilities.changed!
    # Re-verified atomically INSIDE capability_views.change's SQLite write transaction via `authority=`.
    def _reject_if_withdrawn() -> None:
        if chosen in atomic_select.explicitly_disabled_run(conn, run_id):
            raise ScopeDenied(
                f"Capability {chosen!r} was explicitly disabled in this Run; refusing automatic re-enable",
                details={"reason": "capability_explicitly_disabled", "capability": chosen},
            )

    _reject_if_withdrawn()

    # Register & pin via GX's append-only capability_views.change.
    # Provider resolution order:
    # 1) Goal's bound/saved options and historical bindings (immutable once pinned in Goal).
    # 2) Caller's explicit `provider` argument (disambiguates multi-provider methods directly in gx_run_step).
    # 3) GX's canonical `goal.select_providers_from_index([chosen], [])` (applies legacy supersession & workflow filtering).
    # 4) Single-provider fast path; refuse with actionable `needs_exact_provider` only on genuine ambiguity.
    from ..errors import StaleRevision

    cand_rows = active_by_cv.get(chosen) or []
    distinct_providers = sorted({str(r.get("provider") or "") for r in cand_rows if r.get("provider")})
    bound_opt = (
        capability_views.bound_options(conn, run_id, run_inputs).get(chosen)
        or capability_views.goal_options(run_inputs).get(chosen)
        or {}
    )
    hist = capability_views.historical_method(conn, run_id, chosen)
    hist_plugin = hist.get("plugin") if isinstance(hist, dict) and isinstance(hist.get("plugin"), dict) else None
    hist_provider = (
        f"{hist_plugin['id']}@{hist_plugin['version']}"
        if hist_plugin and hist_plugin.get("id") and hist_plugin.get("version")
        else None
    )
    bound_provider = bound_opt.get("provider") or hist_provider
    bound_prov_sha = bound_opt.get("provider_digest") or (hist_plugin.get("sha256") if hist_plugin else None)
    preferred_digest = bound_opt.get("digest") or (hist.get("portable_sha256") if isinstance(hist, dict) else None)

    if req_provider and bound_provider and req_provider != bound_provider:
        raise VersionImmutable(
            f"Capability {chosen!r} is already bound to provider {bound_provider!r} in this Goal, not {req_provider!r}"
        )

    explicit_provider = req_provider or bound_provider
    chosen_provider: str | None = None
    chosen_prov_sha: str | None = None

    if explicit_provider:
        matched_rows = [r for r in cand_rows if r.get("provider") == explicit_provider]
        if req_provider and cand_rows and not matched_rows:
            raise SchemaInvalid(
                f"Provider {req_provider!r} does not supply {chosen!r} in this installation",
                details={
                    "reason": "unknown_capability_provider",
                    "capability": chosen,
                    "provider": req_provider,
                    "providers": distinct_providers,
                },
            )
        if bound_prov_sha and len(matched_rows) > 1:
            matched_rows = [r for r in matched_rows if r.get("provider_sha256") == bound_prov_sha] or matched_rows
        chosen_provider = explicit_provider
        chosen_prov_sha = bound_prov_sha or (matched_rows[0].get("provider_sha256") if matched_rows else None)
        if not preferred_digest and matched_rows and matched_rows[0].get("portable_sha256"):
            preferred_digest = matched_rows[0].get("portable_sha256")
    else:
        canonical_resolved = False
        if len(distinct_providers) > 1:
            try:
                canon = goal_plugins.select_providers_from_index([chosen], [])
            except SchemaInvalid as exc:
                if "Multiple installed providers" in str(exc):
                    raise SchemaInvalid(
                        f"Capability {chosen!r} is provided by multiple installed packages ({', '.join(distinct_providers)}); "
                        f"pass provider='<id>@<version>' directly in gx_run_step",
                        details={
                            "reason": "needs_exact_provider",
                            "capability": chosen,
                            "providers": distinct_providers,
                            "hint": "Pass provider='<id>@<version>' directly in gx_run_step.",
                        },
                    ) from exc
                canon = None
            except Exception:
                canon = None
            if isinstance(canon, Mapping) and chosen in canon:
                pin_obj, _ = canon[chosen]
                canon_prov = f"{pin_obj.id}@{pin_obj.version}"
                if not cand_rows or any(r.get("provider") == canon_prov for r in cand_rows):
                    chosen_provider = canon_prov
                    chosen_prov_sha = pin_obj.digest
                    canonical_resolved = True
        if not canonical_resolved:
            if len(distinct_providers) > 1:
                raise SchemaInvalid(
                    f"Capability {chosen!r} is provided by multiple installed packages ({', '.join(distinct_providers)}); "
                    f"pass provider='<id>@<version>' directly in gx_run_step",
                    details={
                        "reason": "needs_exact_provider",
                        "capability": chosen,
                        "providers": distinct_providers,
                        "hint": "Pass provider='<id>@<version>' directly in gx_run_step.",
                    },
                )
            if not cand_rows and not hist:
                raise SchemaInvalid(
                    f"Unknown site capability {chosen!r}",
                    details={"reason": "capability_not_in_catalog", "capability": chosen},
                )
            chosen_row = cand_rows[0] if cand_rows else {}
            chosen_provider = chosen_row.get("provider")
            chosen_prov_sha = chosen_row.get("provider_sha256")
    for _attempt in range(4):
        cur = capability_views.current(conn, run_id)
        if chosen in cur["active"]:
            return _verify_granted_provider(chosen)
        _reject_if_withdrawn()
        try:
            capability_views.change(
                conn,
                run_id,
                enable=chosen,
                provider=chosen_provider if isinstance(chosen_provider, str) and chosen_provider else None,
                expected_digest=preferred_digest if isinstance(preferred_digest, str) and preferred_digest else None,
                expected_provider_digest=chosen_prov_sha if isinstance(chosen_prov_sha, str) and chosen_prov_sha else None,
                expected_revision=cur["revision"],
                request_id=f"ws-pin:{chosen}:{cur['revision']}",
                actor="workstation",
                authority=_reject_if_withdrawn,
            )
            return chosen
        except StaleRevision:
            continue
    raise ScopeDenied(
        f"Capability {chosen!r} could not be pinned due to concurrent capability revisions",
        details={"reason": "capability_not_in_catalog", "capability": chosen},
    )


def _normalize_step_inputs(
    conn: sqlite3.Connection,
    run_id: str,
    capability: str,
    raw_inputs: Mapping[str, Any] | Sequence[Any] | None,
    *,
    actor: str,
    root_dir: Path | None,
    blind: bool,
    blind_refs: Sequence[str],
    allowed_private_branch: str | None = None,
    authorized_refs: Sequence[str] = (),
) -> tuple[list[str], list[str] | None, list[dict[str, Any]] | None, list[dict[str, Any]]]:
    """Resolve paths/refs and normalize into `(inputs_list, role_order, input_edges, resolutions)`."""
    view = registry.candidate(conn, capability)
    method = view["manifest"]
    ordered_roles = list(cap_manifest.ordered_input_roles(method))
    resolutions: list[dict[str, Any]] = []

    if raw_inputs is None:
        return [], None, None, resolutions

    if isinstance(raw_inputs, Mapping):
        role_map: list[tuple[str, str]] = []
        for role, val in raw_inputs.items():
            if not isinstance(role, str) or not role.strip():
                raise SchemaInvalid("Input role name must be a nonempty string")
            if isinstance(val, (list, tuple)):
                for idx_i, item in enumerate(val):
                    sub_role = f"{role}[{idx_i}]" if len(val) > 1 or role not in ordered_roles else role
                    ref, info = workspace_objects.resolve_ref_or_path(
                        conn,
                        run_id,
                        str(item),
                        actor=actor,
                        root_dir=root_dir,
                        blind=blind,
                        blind_refs=blind_refs,
                        allowed_private_branch=allowed_private_branch,
                        authorized_refs=authorized_refs,
                    )
                    role_map.append((sub_role, ref))
                    resolutions.append({"role": sub_role, "artifact_ref": ref, **info})
            else:
                ref, info = workspace_objects.resolve_ref_or_path(
                    conn,
                    run_id,
                    str(val),
                    actor=actor,
                    root_dir=root_dir,
                    blind=blind,
                    blind_refs=blind_refs,
                    allowed_private_branch=allowed_private_branch,
                    authorized_refs=authorized_refs,
                )
                role_map.append((role, ref))
                resolutions.append({"role": role, "artifact_ref": ref, **info})
        # Order fixed manifest roles first in manifest order, then any extra/grouped roles cleanly.
        order_idx = {r: i for i, r in enumerate(ordered_roles)}
        role_map.sort(key=lambda pair: (order_idx.get(pair[0], len(ordered_roles)), pair[0]))
        refs_list = [ref for _, ref in role_map]
        roles_list = [role for role, _ in role_map]
        edges_list = [
            {"role": role, "ref": ref, "seq": idx, "origin": "explicit"}
            for idx, (role, ref) in enumerate(role_map)
        ]
        return refs_list, roles_list, edges_list, resolutions

    if isinstance(raw_inputs, Sequence) and not isinstance(raw_inputs, (str, bytes)):
        refs_list = []
        for idx, item in enumerate(raw_inputs):
            ref, info = workspace_objects.resolve_ref_or_path(
                conn,
                run_id,
                str(item),
                actor=actor,
                root_dir=root_dir,
                blind=blind,
                blind_refs=blind_refs,
                allowed_private_branch=allowed_private_branch,
                authorized_refs=authorized_refs,
            )
            refs_list.append(ref)
            resolutions.append({"index": idx, "artifact_ref": ref, **info})
        return refs_list, None, None, resolutions

    raise SchemaInvalid("inputs must be a mapping {role: path_or_ref} or a list of paths/refs")


def _collect_node_outputs(
    conn: sqlite3.Connection,
    run_id: str,
    node_id: str,
    *,
    root_dir: Path | None = None,
) -> dict[str, Any]:
    """Return status, job_id, and named outputs (with workspace paths if projected) for `node_id`."""
    node = conn.execute(
        "SELECT node_id, branch_id, version, status, job_id, result_ref, spec_json FROM v6_nodes WHERE run_id=? AND node_id=?",
        (run_id, node_id),
    ).fetchone()
    if node is None:
        raise SchemaInvalid(f"Unknown workspace step node {node_id!r}")
    outputs: dict[str, dict[str, Any]] = {}
    job_id = node["job_id"]
    if job_id:
        art_rows = conn.execute(
            """SELECT artifact_ref, kind, media_type, bytes, sha256, rel_path, provenance_json, published
               FROM artifacts
               WHERE run_id=? AND job_id=? AND published=1
               ORDER BY rowid ASC""",
            (run_id, job_id),
        ).fetchall()
        for r in art_rows:
            if not workspace_objects._is_scientific_artifact_row(r):
                continue
            rel = str(r["rel_path"] or "")
            name = Path(rel).name or r["artifact_ref"]
            try:
                prov = json.loads(r["provenance_json"] or "{}")
            except Exception:
                prov = {}
            rel_key = rel.removeprefix("files/") if rel.startswith("files/") else (name or r["artifact_ref"])
            out_name = prov.get("output_name") if isinstance(prov, dict) and isinstance(prov.get("output_name"), str) else rel_key
            entry: dict[str, Any] = {
                "artifact_ref": r["artifact_ref"],
                "name": name,
                "rel_path": rel,
                "kind": r["kind"],
                "media_type": r["media_type"],
                "bytes": int(r["bytes"]),
                "sha256": r["sha256"],
            }
            if root_dir is not None:
                safe = workspace_objects.projected_payload_filename(rel or f"{r['artifact_ref']}.bin")
                entry["path"] = str(root_dir / "objects" / r["artifact_ref"] / safe)
            outputs[out_name] = entry
    elif node["result_ref"]:
        r = conn.execute(
            "SELECT artifact_ref, kind, media_type, bytes, sha256, rel_path FROM artifacts WHERE run_id=? AND artifact_ref=?",
            (run_id, node["result_ref"]),
        ).fetchone()
        if r is not None:
            rel = str(r["rel_path"] or "")
            name = Path(rel).name or r["artifact_ref"]
            entry = {
                "artifact_ref": r["artifact_ref"],
                "name": name,
                "rel_path": rel,
                "kind": r["kind"],
                "media_type": r["media_type"],
                "bytes": int(r["bytes"]),
                "sha256": r["sha256"],
            }
            if root_dir is not None:
                safe = workspace_objects.projected_payload_filename(rel or f"{r['artifact_ref']}.bin")
                entry["path"] = str(root_dir / "objects" / r["artifact_ref"] / safe)
            outputs[name] = entry
    res_doc: dict[str, Any] = {
        "node_id": node["node_id"],
        "branch_id": node["branch_id"],
        "status": node["status"],
        "job_id": job_id,
        "result_ref": node["result_ref"],
        "outputs": outputs,
    }
    if node["status"] in ("FAILED", "BLOCKED", "CANCELLED", "SKIPPED_UPSTREAM_EMPTY"):
        ev = conn.execute(
            """SELECT event_id, reason, payload_json FROM events
               WHERE run_id=? AND kind='v6.node.settled' AND subject_id=?
                 AND json_extract(payload_json, '$.status')=?
               ORDER BY event_id DESC LIMIT 1""",
            (run_id, node_id, node["status"]),
        ).fetchone()
        if ev is not None:
            res_doc["settlement_event_id"] = int(ev["event_id"])
            if ev["reason"]:
                res_doc["reason"] = ev["reason"]
            try:
                pl = json.loads(ev["payload_json"] or "{}")
            except Exception:
                pl = {}
            for k in ("failure", "dependency", "condition"):
                if pl.get(k):
                    res_doc[k] = pl[k]
    return res_doc


def list_site_methods(
    query: str | None = None,
    *,
    limit: int = 50,
    offset: int = 0,
    all_versions: bool = False,
    conn: sqlite3.Connection | None = None,
    run_id: str | None = None,
) -> list[dict[str, Any]]:
    """Canonical site method browser for workstation CLI/SDK (`gx methods`).

    Collapses to canonical family representatives via `catalog_index.select_family_representatives`
    + `version_routing` (and Run-aware `_workspace_routing_scope` + `atomic_select.resolve_capability_ref`
    when `conn` and `run_id` are supplied) BEFORE pagination (unless `all_versions=True` or an exact
    `@version` query is requested), preserving distinct multi-provider cards and honest readiness metadata.
    """
    from ..plugins import static_catalog_index
    from . import atomic_select, catalog_index, catalog_taxonomy, version_routing

    idx = static_catalog_index.build_index()
    active = idx.get("active_methods") or []
    active_by_cv: dict[str, list[dict[str, Any]]] = {}
    for row in active:
        cv = str(row.get("capability_version") or "")
        if cv:
            active_by_cv.setdefault(cv, []).append(row)

    run_ctx: dict[str, Any] | None = None
    if conn is not None and run_id:
        try:
            ws_en = workspace_objects.workspace_api_version(conn, run_id) >= 1
            run_ctx = _workspace_routing_scope(conn, run_id, active_by_cv, ws_enabled=ws_en)
        except Exception:
            run_ctx = None

    q = (query or "").strip().lower()
    matched: list[dict[str, Any]] = []
    fam_counts: dict[str, int] = {}
    for row in active:
        cv = str(row.get("capability_version") or "")
        cat = str(row.get("plugin_category") or "")
        tags = " ".join(str(t) for t in (row.get("capability_tags") or ()))
        method_doc = row.get("method") if isinstance(row.get("method"), Mapping) else {}
        objective = str(method_doc.get("objective") or "")
        if q and q not in f"{cv} {cat} {tags} {objective}".lower():
            continue
        matched.append(row)
        fam = cv.split("@", 1)[0]
        fam_counts[fam] = fam_counts.get(fam, 0) + 1

    if not all_versions and "@" not in q:
        vr_families = version_routing.routing_config().get("families") or {}
        if run_ctx is not None:
            scope_info = run_ctx["scope_info"]
            expanded_disabled = run_ctx["expanded_disabled"]
            is_banned = run_ctx["is_banned"]
            granted = run_ctx["granted"]
            eligible = [
                r for r in matched
                if str(r.get("capability_version") or "") not in expanded_disabled
                and not is_banned(str(r.get("capability_version") or ""))
            ]
            fam_chosen: dict[str, str | None] = {}
            for r in eligible:
                fam = str(r.get("capability_version") or "").split("@", 1)[0]
                if fam not in fam_chosen:
                    ch, _, _ = atomic_select.resolve_capability_ref(
                        fam, scope_info, conn=conn, run_id=run_id,
                    )
                    fam_chosen[fam] = ch

            def _run_row_status(r: Mapping[str, Any]) -> str:
                cv_s = str(r.get("capability_version") or "")
                fam_s = cv_s.split("@", 1)[0]
                ch_s = fam_chosen.get(fam_s)
                if ch_s is not None:
                    return "available" if cv_s == ch_s else "catalog_only"
                return "available" if cv_s in granted else "selectable"

            selected = catalog_index.select_family_representatives(
                eligible,
                routing_families=vr_families,
                row_of=lambda r: {**r, "reference": r.get("capability_version"), "kind": "method", "status": _run_row_status(r)},
            )
        else:
            selected = catalog_index.select_family_representatives(
                matched,
                routing_families=vr_families,
                row_of=lambda r: {**r, "reference": r.get("capability_version"), "kind": "method", "status": "available"},
            )
    else:
        selected = matched

    start = max(0, int(offset or 0))
    lim = max(0, int(limit))
    page = selected[start : start + lim] if lim else []
    env_cache: dict[str, Any] = {}
    out: list[dict[str, Any]] = []
    for row in page:
        cv = str(row.get("capability_version") or "")
        fam = cv.split("@", 1)[0]
        method_doc = row.get("method") if isinstance(row.get("method"), Mapping) else {}
        objective = str(method_doc.get("objective") or "").strip() or None
        app_dom = method_doc.get("applicable_domain") if isinstance(method_doc.get("applicable_domain"), Mapping) else {}
        slots: list[dict[str, Any]] = []
        for s in (row.get("input_slot_specs") or ()):
            if not isinstance(s, dict):
                continue
            item = {k: s[k] for k in ("role", "required", "optional", "object_type") if k in s and s[k] is not None}
            role_name = item.get("role")
            if isinstance(role_name, str) and isinstance(app_dom.get(role_name), Mapping):
                acc = app_dom[role_name].get("accepts")
                if isinstance(acc, str) and acc.strip():
                    item["accepts"] = acc.strip()
            slots.append(item)
        outs = [
            {k: o[k] for k in ("name", "kind", "object_type") if k in o and o[k] is not None}
            for o in (row.get("outputs") or ())
            if isinstance(o, dict)
        ]
        if conn is not None:
            env_ready = catalog_taxonomy.environment_readiness(
                conn,
                row.get("_dependencies"),
                env_cache,
                installed=True,
                reference_only=False,
                status="available",
            )
            readiness = catalog_index._compact_env_readiness(env_ready)
        else:
            readiness = {"state": "unknown"}
        run_status: str | None = None
        if run_ctx is not None:
            allowed_ceil = run_ctx.get("allowed_ceiling")
            if run_ctx["is_banned"](cv):
                run_status = "banned"
            elif cv in run_ctx["expanded_disabled"]:
                run_status = "disabled"
            elif cv in run_ctx["granted"]:
                run_status = "available"
            elif allowed_ceil is not None and cv not in allowed_ceil:
                run_status = "outside_run_scope"
            else:
                run_status = "selectable"
        out.append({
            "capability_version": cv,
            **({"provider": row["provider"]} if row.get("provider") else {}),
            "plugin_category": str(row.get("plugin_category") or ""),
            "cost_class": row.get("cost_class"),
            **({"objective": objective} if objective else {}),
            **({"run_status": run_status} if run_status else {}),
            "family_versions_count": fam_counts.get(fam, 1),
            "environment_readiness": readiness,
            "inputs": slots,
            "outputs": outs,
        })
    return out


def _inspect_input_readonly(
    conn: sqlite3.Connection,
    run_id: str,
    ref_or_path: str,
    *,
    root_dir: Path | None,
    blind: bool,
    blind_refs: Sequence[str],
) -> dict[str, Any]:
    """Read-only mirror of `workspace_objects.resolve_ref_or_path` for side-effect-free replay validation."""
    import hashlib as _hl

    if not isinstance(ref_or_path, str) or not ref_or_path.strip():
        raise SchemaInvalid("Input reference or workspace path must be a nonempty string")
    raw = ref_or_path.strip()

    if ":" in raw and not raw.startswith("/") and not raw.startswith("gxa_"):
        left, right = raw.split(":", 1)
        if right.startswith("gxa_") and left:
            if left == run_id:
                if blind and right not in set(blind_refs):
                    raise ScopeDenied("Artifact outside blind seat refs", details={"reason": "blind_isolation_violation"})
                return {"kind": "local_ref", "artifact_ref": right}
            if blind:
                raise ScopeDenied("Blind seat cannot reference cross-run objects", details={"reason": "blind_isolation_violation"})
            return {"kind": "cross_run", "src_run": left, "src_ref": right}

    if raw.startswith("gxa_") and "/" not in raw:
        if blind and raw not in set(blind_refs):
            raise ScopeDenied("Artifact outside blind seat refs", details={"reason": "blind_isolation_violation"})
        return {"kind": "local_ref", "artifact_ref": raw}

    if root_dir is None:
        return {"kind": "raw_path", "raw": raw}

    cand = Path(raw)
    if not cand.is_absolute():
        if (root_dir / cand).exists():
            cand = root_dir / cand
        else:
            cand = root_dir / "work" / cand
    resolved_root = root_dir.resolve()
    resolved = workspace_objects._ensure_within(cand, resolved_root, label="workspace")
    parts = resolved.relative_to(resolved_root).parts

    if len(parts) >= 2 and parts[0] == "objects" and parts[1].startswith("gxa_"):
        ref = parts[1]
        if blind and ref not in set(blind_refs):
            raise ScopeDenied("Artifact outside blind seat refs", details={"reason": "blind_isolation_violation"})
        return {"kind": "local_ref", "artifact_ref": ref}

    if len(parts) >= 4 and parts[0] == "runs" and parts[2] == "objects" and parts[3].startswith("gxa_"):
        if parts[1] == run_id:
            if blind and parts[3] not in set(blind_refs):
                raise ScopeDenied("Artifact outside blind seat refs", details={"reason": "blind_isolation_violation"})
            return {"kind": "local_ref", "artifact_ref": parts[3]}
        if blind:
            raise ScopeDenied("Blind seat cannot reference cross-run objects", details={"reason": "blind_isolation_violation"})
        return {"kind": "cross_run", "src_run": parts[1], "src_ref": parts[3]}

    if parts and parts[0] == "work" and resolved.is_file():
        fd = workspace_objects._open_confined_nofollow(root_dir / "work", resolved, os.O_RDONLY)
        with os.fdopen(fd, "rb") as _fh:
            sha = _hl.sha256(_fh.read()).hexdigest()
        return {"kind": "work_file", "path": str(resolved), "sha256": sha}

    return {"kind": "raw_path", "path": str(resolved)}


def _matches_saved_resolution(obs: dict[str, Any], saved: Mapping[str, Any]) -> bool:
    kind = obs.get("kind")
    if kind == "local_ref":
        return obs.get("artifact_ref") == saved.get("artifact_ref")
    if kind == "cross_run":
        return obs.get("src_run") == saved.get("src_run") and obs.get("src_ref") == saved.get("src_ref")
    if kind == "work_file":
        return (
            bool(saved.get("path"))
            and obs.get("path") == str(Path(saved["path"]).resolve())
            and obs.get("sha256") == saved.get("sha256")
        )
    return False


def _validate_replay_inputs(
    conn: sqlite3.Connection,
    run_id: str,
    raw_inputs: Mapping[str, Any] | Sequence[Any] | None,
    saved_res: Sequence[Mapping[str, Any]],
    *,
    root_dir: Path | None,
    blind: bool,
    blind_refs: Sequence[str],
    op_id: str,
) -> None:
    """Verify incoming replay inputs (Mapping, Sequence, or None) match persisted step resolutions with zero writes."""
    def _conflict() -> None:
        raise SchemaInvalid(
            f"Conflicting workspace step replay for op_id={op_id!r}",
            details={"reason": "workspace_step_invalid", "op_id": op_id},
        )

    if raw_inputs is None:
        if len(saved_res) != 0:
            _conflict()
        return

    if isinstance(raw_inputs, Mapping):
        saved_by_role: dict[str, Mapping[str, Any]] = {}
        for item in saved_res:
            role = item.get("role")
            if not isinstance(role, str):
                _conflict()
            saved_by_role[role] = item
        incoming_pairs: list[tuple[str, str]] = []
        for role, val in raw_inputs.items():
            if isinstance(val, (list, tuple)):
                for i, v in enumerate(val):
                    sub = f"{role}[{i}]" if len(val) > 1 or role not in saved_by_role else role
                    incoming_pairs.append((sub, str(v)))
            else:
                incoming_pairs.append((role, str(val)))
        if len(incoming_pairs) != len(saved_by_role) or {k for k, _ in incoming_pairs} != set(saved_by_role):
            _conflict()
        for role, val_s in incoming_pairs:
            obs = _inspect_input_readonly(conn, run_id, val_s, root_dir=root_dir, blind=blind, blind_refs=blind_refs)
            if not _matches_saved_resolution(obs, saved_by_role[role]):
                _conflict()
        return

    if isinstance(raw_inputs, Sequence) and not isinstance(raw_inputs, (str, bytes)):
        if len(raw_inputs) != len(saved_res):
            _conflict()
        for idx, val in enumerate(raw_inputs):
            sr = saved_res[idx]
            if "role" in sr and "index" not in sr:
                _conflict()
            obs = _inspect_input_readonly(conn, run_id, str(val), root_dir=root_dir, blind=blind, blind_refs=blind_refs)
            if not _matches_saved_resolution(obs, sr):
                _conflict()
        return

    _conflict()


def _resolve_authorized_branch(
    conn: sqlite3.Connection,
    run_id: str,
    *,
    scope: str,
    branch_id: str | None,
) -> tuple[str, str | None]:
    """Resolve and validate the authorized `(eff_branch, canonical_module_instance_id)` for `(run_id, scope)`.

    - Module seats (`scope.startswith("module:")`) MUST use their canonical `v62_modules.branch_id` when registered
      (and active via `v62_modules.require_active`), rejecting explicit overrides to any foreign branch.
    - Non-module seats (`scope == "run"`) cannot target a branch owned by a `v62_modules` module or another Run.
    """
    has_mods = workspace_objects._table_exists(conn, "v62_modules")
    if isinstance(scope, str) and scope.startswith("module:"):
        mod_id = scope.split(":", 1)[1].strip()
        if not mod_id:
            raise ScopeDenied("Empty module scope is not authorized", details={"reason": "module_branch_mismatch"})
        mrow = (
            conn.execute(
                "SELECT module_instance_id, scope, branch_id FROM v62_modules WHERE run_id=? AND (scope=? OR module_instance_id=?) LIMIT 1",
                (run_id, scope, mod_id),
            ).fetchone()
            if has_mods
            else None
        )
        if mrow is not None:
            from . import v62_modules
            v62_modules.require_active(conn, run_id, mrow["scope"])
            canon_branch = str(mrow["branch_id"])
            if isinstance(branch_id, str) and branch_id.strip() and branch_id.strip() != canon_branch:
                raise ScopeDenied(
                    f"Module seat {scope!r} cannot target non-canonical branch {branch_id!r}",
                    details={"reason": "module_branch_mismatch", "branch_id": branch_id, "expected_branch_id": canon_branch},
                )
            return canon_branch, str(mrow["module_instance_id"])
        raise ScopeDenied(
            f"Unregistered module scope {scope!r} is not authorized to submit workspace steps",
            details={"reason": "module_not_registered", "scope": scope},
        )

    if isinstance(branch_id, str) and branch_id.strip():
        raw_b = branch_id.strip()
        if has_mods:
            mod_owner = conn.execute(
                "SELECT scope FROM v62_modules WHERE run_id=? AND branch_id=? LIMIT 1",
                (run_id, raw_b),
            ).fetchone()
            if mod_owner is not None:
                raise ScopeDenied(
                    f"Branch {raw_b!r} is owned by module {mod_owner['scope']!r}",
                    details={"reason": "module_branch_mismatch", "branch_id": raw_b},
                )
        owner_row = conn.execute("SELECT run_id, spec_json FROM v6_branches WHERE branch_id=?", (raw_b,)).fetchone()
        if owner_row is not None:
            if owner_row["run_id"] != run_id:
                raise ScopeDenied(
                    f"Branch {raw_b!r} belongs to another Run",
                    details={"reason": "branch_owned_by_other_run", "branch_id": raw_b},
                )
            try:
                bspec = json.loads(owner_row["spec_json"] or "{}")
            except Exception:
                bspec = {}
            if isinstance(bspec, dict) and bspec.get("module_instance_id"):
                raise ScopeDenied(
                    f"Branch {raw_b!r} is owned by module {bspec['module_instance_id']!r}",
                    details={"reason": "module_branch_mismatch", "branch_id": raw_b},
                )
            return raw_b, None
        return (raw_b if raw_b.startswith(f"ws_{run_id}") else f"ws_{run_id}_{raw_b}"), None
    return f"ws_{run_id}", None


def _recorded_step_provider_readonly(
    conn: sqlite3.Connection,
    run_id: str,
    saved_doc: Mapping[str, Any],
) -> str | None:
    """Resolve the effective provider bound to an earlier workspace step strictly read-only.

    1) `saved_doc["provider"]` (recorded on every R4+ submission regardless of whether caller omitted `provider`).
    2) GX's canonical `goal._frozen_admission_binding(admission)` over the original node's sealed
       `p0_execution_manifests` record (handles revision-0 `execution_provider.provider` as well as
       `module_capability.plugin` and `goal_capability.plugin`).
    3) Actual historical/active binding via `capability_views.historical_method` / `goal.catalog`
       (never falls back to unexecuted prospective `goal_options` after withdrawal).
    """
    from . import capability_views
    from ..plugins import goal as goal_plugins

    saved_prov = saved_doc.get("provider")
    if isinstance(saved_prov, str) and saved_prov.strip():
        return saved_prov.strip()
    nid = saved_doc.get("node_id")
    if isinstance(nid, str) and nid:
        nrow = conn.execute(
            "SELECT job_id FROM v6_nodes WHERE run_id=? AND node_id=? LIMIT 1",
            (run_id, nid),
        ).fetchone()
        if nrow is not None and nrow["job_id"] and workspace_objects._table_exists(conn, "p0_execution_manifests"):
            mrow = conn.execute(
                "SELECT admission_json FROM p0_execution_manifests WHERE job_id=? LIMIT 1",
                (nrow["job_id"],),
            ).fetchone()
            if mrow is not None and mrow["admission_json"]:
                try:
                    adm = json.loads(mrow["admission_json"])
                    frozen = goal_plugins._frozen_admission_binding(adm)
                    if frozen is not None:
                        owner, _ = frozen
                        return f"{owner.id}@{owner.version}"
                except Exception:
                    pass
    saved_cap = saved_doc.get("capability")
    if isinstance(saved_cap, str) and saved_cap:
        hist = capability_views.historical_method(conn, run_id, saved_cap)
        h_plug = hist.get("plugin") if isinstance(hist, Mapping) and isinstance(hist.get("plugin"), Mapping) else None
        if h_plug and h_plug.get("id") and h_plug.get("version"):
            return f"{h_plug['id']}@{h_plug['version']}"
        try:
            for row in goal_plugins.catalog(conn, run_id):
                if row.get("capability_version") == saved_cap:
                    pl = row.get("plugin")
                    if isinstance(pl, Mapping) and pl.get("id") and pl.get("version"):
                        return f"{pl['id']}@{pl['version']}"
        except Exception:
            pass
    return None


def _verify_replay_match(
    conn: sqlite3.Connection,
    run_id: str,
    *,
    saved_doc: Mapping[str, Any],
    capability: str,
    provider: str | None = None,
    params_dict: Mapping[str, Any],
    branch_id: str | None,
    eff_branch: str,
    scope: str,
    actor: str,
    blind: bool,
    blind_refs: Sequence[str],
    inputs: Mapping[str, Any] | Sequence[Any] | None,
    root_dir: Path | None,
    op_id: str,
    saved_actor_fallback: str | None = None,
) -> tuple[str, list[dict[str, Any]], str | None]:
    """Validate ownership, scope/branch authorization, and read-only input/param/provider equivalence on replay."""
    owner_actor = saved_doc.get("actor") or saved_actor_fallback
    if blind and owner_actor != actor:
        raise ScopeDenied(
            f"Blind seat cannot replay foreign workspace step op_id={op_id!r}",
            details={"reason": "blind_isolation_violation", "op_id": op_id},
        )
    saved_scope = saved_doc.get("scope")
    saved_eff_branch = saved_doc.get("branch_id")
    if (saved_scope is not None and saved_scope != scope) or (saved_eff_branch is not None and saved_eff_branch != eff_branch):
        raise ScopeDenied(
            f"Scope {scope!r} cannot replay workspace step op_id={op_id!r} owned by scope {saved_scope!r}",
            details={"reason": "blind_isolation_violation" if blind else "scope_branch_mismatch", "op_id": op_id},
        )
    saved_cap = saved_doc.get("capability")
    saved_params = saved_doc.get("parameters")
    saved_branch = saved_doc.get("requested_branch_id")
    if saved_cap and (capability.strip() not in (saved_cap, saved_cap.split("@", 1)[0])):
        raise SchemaInvalid(
            f"Conflicting workspace step replay for op_id={op_id!r}",
            details={"reason": "workspace_step_invalid", "op_id": op_id},
        )
    if saved_params is not None and saved_params != params_dict:
        raise SchemaInvalid(
            f"Conflicting workspace step replay for op_id={op_id!r}",
            details={"reason": "workspace_step_invalid", "op_id": op_id},
        )
    if saved_branch != branch_id:
        raise SchemaInvalid(
            f"Conflicting workspace step replay for op_id={op_id!r}",
            details={"reason": "workspace_step_invalid", "op_id": op_id},
        )
    actual_prov = _recorded_step_provider_readonly(conn, run_id, saved_doc)
    if isinstance(provider, str) and provider.strip():
        req_prov = provider.strip()
        if not actual_prov or req_prov != actual_prov:
            raise SchemaInvalid(
                f"Conflicting workspace step provider replay for op_id={op_id!r}: "
                f"originally bound to {actual_prov!r}, requested {req_prov!r}",
                details={
                    "reason": "workspace_step_provider_conflict",
                    "op_id": op_id,
                    "provider": req_prov,
                    "bound_provider": actual_prov,
                },
            )
    saved_res = [r for r in (saved_doc.get("resolutions") or ()) if isinstance(r, Mapping)]
    _validate_replay_inputs(
        conn,
        run_id,
        inputs,
        saved_res,
        root_dir=root_dir,
        blind=blind,
        blind_refs=blind_refs,
        op_id=op_id,
    )
    return str(saved_cap or capability), [dict(r) for r in saved_res], actual_prov


def submit_step(
    conn: sqlite3.Connection,
    run_id: str,
    *,
    capability: str,
    provider: str | None = None,
    inputs: Mapping[str, Any] | Sequence[Any] | None = None,
    parameters: Mapping[str, Any] | None = None,
    op_id: str | None = None,
    question: str | None = None,
    branch_id: str | None = None,
    actor: str = "workstation",
    scope: str = "run",
    root_dir: Path | None = None,
    blind: bool = False,
    blind_refs: Sequence[str] = (),
    authorized_refs: Sequence[str] = (),
    wait: bool = False,
    timeout_s: float = 3600.0,
    poll_interval_s: float = 0.25,
) -> dict[str, Any]:
    """Commit one non-terminating compute node on GX's shared graph & advance through JobService.

    Does NOT create a fake `v6_decisions` row and does NOT call `accept_product`, so the caller's
    session turn stays open while inheriting full GX GPU/CPU scheduling, idempotency, budget
    reservation, read-only input snapshots, and crash recovery.
    """
    from . import v6_jobs

    params_dict = dict(parameters or {})
    if not isinstance(params_dict, dict):
        raise SchemaInvalid("parameters must be an object")
    eff_op_id = (op_id.strip() if isinstance(op_id, str) and op_id.strip() else "wsop_" + uuid.uuid4().hex[:16])
    eff_branch, canon_mod_id = _resolve_authorized_branch(conn, run_id, scope=scope, branch_id=branch_id)

    # 1. Pre-check idempotency by (run_id, op_id) BEFORE sealing mutable files or mutating Run state!
    has_ws_table = workspace_objects._table_exists(conn, "workspace_steps")
    existing = (
        conn.execute(
            "SELECT op_id, request_sha, activity_ref, node_id, generation FROM workspace_steps WHERE run_id=? AND op_id=?",
            (run_id, eff_op_id),
        ).fetchone()
        if has_ws_table
        else None
    )

    if existing is not None:
        # Inspect persisted step record without sealing new files or mutating capabilities (fail-closed if unreadable!).
        try:
            saved_doc = json.loads(ArtifactService(conn).read_bytes(existing["activity_ref"]).decode("utf-8"))
        except Exception as exc:
            raise ScopeDenied(
                f"Workspace step receipt unreadable for op_id={eff_op_id!r}",
                details={"reason": "workspace_step_corrupt", "op_id": eff_op_id},
            ) from exc
        if not isinstance(saved_doc, dict) or not saved_doc.get("scope") or not saved_doc.get("branch_id"):
            raise ScopeDenied(
                f"Workspace step receipt missing scope/branch provenance for op_id={eff_op_id!r}",
                details={"reason": "workspace_step_corrupt", "op_id": eff_op_id},
            )
        resolved_cap, resolutions, resolved_provider = _verify_replay_match(
            conn,
            run_id,
            saved_doc=saved_doc,
            capability=capability,
            provider=provider,
            params_dict=params_dict,
            branch_id=branch_id,
            eff_branch=eff_branch,
            scope=scope,
            actor=actor,
            blind=blind,
            blind_refs=blind_refs,
            inputs=inputs,
            root_dir=root_dir,
            op_id=eff_op_id,
        )
        node_id = str(existing["node_id"])
    else:
        resolved_cap = _ensure_capability_granted(conn, run_id, capability, provider=provider)
        resolved_provider = run_bound_providers(conn, run_id).get(resolved_cap) or (
            provider.strip() if isinstance(provider, str) and provider.strip() else None
        )
        allowed_priv_branch = workspace_objects.private_branch_for_scope(conn, run_id, scope)
        refs_list, role_order, input_edges, resolutions = _normalize_step_inputs(
            conn,
            run_id,
            resolved_cap,
            inputs,
            actor=actor,
            root_dir=root_dir,
            blind=blind,
            blind_refs=blind_refs,
            allowed_private_branch=allowed_priv_branch,
            authorized_refs=authorized_refs,
        )
        req_sig = {
            "capability": resolved_cap,
            **({"provider": resolved_provider} if resolved_provider else {}),
            "inputs": refs_list,
            "input_role_order": role_order,
            "parameters": params_dict,
            "branch_id": branch_id,
            "scope": scope,
            "eff_branch": eff_branch,
        }
        req_sha = ids.sha256_of_obj(req_sig)

        node_id = "wsn_" + ids.sha256_of_obj([run_id, eff_op_id])[:16]
        node_spec: dict[str, Any] = {
            "op": "add_node",
            "branch": eff_branch,
            "node": node_id,
            "capability": resolved_cap,
            "inputs": refs_list,
            "parameters": params_dict,
            "depends_on": [],
            "question": question or f"Workspace step {eff_op_id}: {resolved_cap}",
        }
        if role_order is not None:
            node_spec["input_role_order"] = role_order
        if input_edges is not None:
            node_spec["input_edges"] = input_edges

        # Validate against GX's canonical node/contract validator before touching graph state.
        v6_jobs.validate_node(
            conn,
            run_id,
            node_spec,
            node_ids=(),
            visible_refs=set(refs_list),
        )

        # Short atomic transaction: commit workspace_step artifact, graph version, node, outbox & checkpoint.
        with store.transaction(conn, transaction_owner="WorkspaceStep", operation="commit_step", run_id=run_id):
            # Re-check idempotency inside transaction against concurrent callers.
            if has_ws_table:
                again = conn.execute(
                    """SELECT s.request_sha, s.node_id, s.activity_ref, a.put_by
                       FROM workspace_steps s
                       JOIN artifacts a ON a.run_id=s.run_id AND a.artifact_ref=s.activity_ref
                       WHERE s.run_id=? AND s.op_id=?""",
                    (run_id, eff_op_id),
                ).fetchone()
                if again is not None:
                    # Enforce blind actor ownership BEFORE reading activity payload or returning any details!
                    if blind and again["put_by"] != actor:
                        raise ScopeDenied(
                            f"Blind seat cannot replay foreign workspace step op_id={eff_op_id!r}",
                            details={"reason": "blind_isolation_violation", "op_id": eff_op_id},
                        )
                    try:
                        again_doc = json.loads(ArtifactService(conn).read_bytes(again["activity_ref"]).decode("utf-8"))
                    except Exception as exc:
                        raise ScopeDenied(
                            f"Workspace step receipt unreadable for op_id={eff_op_id!r}",
                            details={"reason": "workspace_step_corrupt", "op_id": eff_op_id},
                        ) from exc
                    if not isinstance(again_doc, dict) or not again_doc.get("scope") or not again_doc.get("branch_id"):
                        raise ScopeDenied(
                            f"Workspace step receipt missing scope/branch provenance for op_id={eff_op_id!r}",
                            details={"reason": "workspace_step_corrupt", "op_id": eff_op_id},
                        )
                    # Always enforce blind actor ownership + scope/branch match + content-equivalent replay
                    # AND adopt the committed winner's canonical `resolutions` provenance!
                    resolved_cap, resolutions, resolved_provider = _verify_replay_match(
                        conn,
                        run_id,
                        saved_doc=again_doc,
                        capability=capability,
                        provider=provider,
                        params_dict=params_dict,
                        branch_id=branch_id,
                        eff_branch=eff_branch,
                        scope=scope,
                        actor=actor,
                        blind=blind,
                        blind_refs=blind_refs,
                        inputs=inputs,
                        root_dir=root_dir,
                        op_id=eff_op_id,
                        saved_actor_fallback=again["put_by"],
                    )
                    node_id = str(again["node_id"])
                else:
                    again = None
            else:
                again = None

            if again is None:
                goal = conn.execute("SELECT status, limits_json FROM v6_goals WHERE run_id=?", (run_id,)).fetchone()
                if goal is None or goal["status"] != "OPEN":
                    raise ScopeDenied(f"Run {run_id} Goal is not OPEN for workspace step submission")

                step_payload = {
                    "schema": "gx.workspace.step/1",
                    "op_id": eff_op_id,
                    "run_id": run_id,
                    "scope": scope,
                    "actor": actor,
                    "branch_id": eff_branch,
                    "requested_branch_id": branch_id,
                    "node_id": node_id,
                    "capability": resolved_cap,
                    **({"provider": resolved_provider} if resolved_provider else {}),
                    "bound_refs": list(refs_list),
                    "input_role_order": role_order,
                    "input_edges": input_edges,
                    "parameters": params_dict,
                    "resolutions": resolutions,
                    "request_sha": req_sha,
                    "created_at": clock.now_iso(),
                }
                step_art = ArtifactService(conn).publish_bytes(
                    namespace=f"{run_id}/workspace_steps",
                    rel_path=f"{eff_op_id}.json",
                    kind="workspace_step",
                    media_type="application/json",
                    data=ids.canonical_json(step_payload).encode("utf-8"),
                    run_id=run_id,
                    actor=actor,
                    origin="BACKEND",
                )
                decision_ref = step_art.artifact_ref

                head_row = conn.execute(
                    "SELECT version, sha256, graph_json FROM v6_graph_versions WHERE run_id=? ORDER BY version DESC LIMIT 1",
                    (run_id,),
                ).fetchone()
                graph = json.loads(head_row["graph_json"]) if head_row else {"branches": {}, "nodes": {}, "closed": False}
                next_version = int(head_row["version"]) + 1 if head_row else 1
                parent_sha = head_row["sha256"] if head_row else None

                branches = graph.setdefault("branches", {})
                nodes = graph.setdefault("nodes", {})
                existing_b = conn.execute("SELECT run_id, spec_json FROM v6_branches WHERE branch_id=?", (eff_branch,)).fetchone()
                if existing_b is not None:
                    if existing_b["run_id"] != run_id:
                        raise ScopeDenied(
                            f"Branch {eff_branch!r} belongs to another Run",
                            details={"reason": "branch_owned_by_other_run", "branch_id": eff_branch},
                        )
                    existing_spec = json.loads(existing_b["spec_json"] or "{}")
                    if canon_mod_id and existing_spec.get("module_instance_id") != canon_mod_id:
                        raise ScopeDenied(
                            f"Canonical module branch {eff_branch!r} is missing module_instance_id={canon_mod_id!r}",
                            details={"reason": "module_branch_mismatch", "branch_id": eff_branch},
                        )
                    if eff_branch not in branches:
                        branches[eff_branch] = existing_spec
                elif eff_branch not in branches:
                    b_spec = {
                        "op": "open_branch",
                        "branch": eff_branch,
                        "question": f"Workspace shared branch {eff_branch}",
                        "budget_limits": json.loads(goal["limits_json"] or "{}"),
                        "state": "OPEN",
                    }
                    if canon_mod_id:
                        b_spec["module_instance_id"] = canon_mod_id
                    branches[eff_branch] = b_spec
                    conn.execute(
                        """INSERT INTO v6_branches(branch_id, run_id, status, decision_ref, spec_json)
                           VALUES(?, ?, 'OPEN', ?, ?)""",
                        (eff_branch, run_id, decision_ref, ids.canonical_json(b_spec)),
                    )
                nodes[node_id] = dict(node_spec, state="ACTIVE")
                graph["version"] = next_version
                graph_json = ids.canonical_json(graph)
                graph_sha = ids.sha256_of_obj(graph)
                result_head = {"version": next_version, "sha256": graph_sha}

                conn.execute(
                    """INSERT INTO v6_graph_versions(run_id, version, sha256, parent_sha, graph_json, decision_ref)
                       VALUES(?, ?, ?, ?, ?, ?)""",
                    (run_id, next_version, graph_sha, parent_sha, graph_json, decision_ref),
                )
                op_key = "v6.node:" + ids.sha256_of_obj([run_id, node_id, graph_sha])
                conn.execute(
                    """INSERT INTO v6_nodes(node_id, run_id, branch_id, version, decision_ref, spec_json, operation_key)
                       VALUES(?, ?, ?, ?, ?, ?, ?)""",
                    (node_id, run_id, eff_branch, next_version, decision_ref, ids.canonical_json(node_spec), op_key),
                )
                dispatch = {
                    "run_id": run_id,
                    "node_id": node_id,
                    "branch": eff_branch,
                    "operation_key": op_key,
                    "decision_ref": decision_ref,
                    "op_digest": req_sha,
                }
                store.enqueue_outbox(conn, topic="v6.node", idempotency_key=op_key, payload=dispatch)
                store.save_checkpoint(
                    conn,
                    run_id=run_id,
                    workflow_id=INSTANCE,
                    workflow_version=str(next_version),
                    node="workspace_step",
                    state={"head": result_head, "decision_ref": decision_ref},
                )
                if has_ws_table:
                    conn.execute(
                        """INSERT INTO workspace_steps(run_id, op_id, request_sha, activity_ref, node_id, generation, created_at)
                           VALUES(?, ?, ?, ?, ?, 1, ?)""",
                        (run_id, eff_op_id, req_sha, decision_ref, node_id, clock.now_iso()),
                    )

    # 2. Outside the SQLite write transaction: advance GX's real JobService scheduler!
    v6_jobs.advance(conn, run_id)

    deadline = time.monotonic() + float(timeout_s)
    state = _collect_node_outputs(conn, run_id, node_id, root_dir=root_dir)
    if wait:
        while state["status"] not in TERMINAL_NODE_STATES and time.monotonic() < deadline:
            time.sleep(max(0.05, float(poll_interval_s)))
            v6_jobs.advance(conn, run_id)
            state = _collect_node_outputs(conn, run_id, node_id, root_dir=root_dir)
    if root_dir is not None:
        workspace_objects.project_workspace_views(
            conn, run_id, root_dir, blind=blind, blind_refs=blind_refs,
        )
        state = _collect_node_outputs(conn, run_id, node_id, root_dir=root_dir)

    return {
        "op_id": eff_op_id,
        "capability": resolved_cap,
        **({"provider": resolved_provider} if resolved_provider else {}),
        "resolutions": resolutions,
        **state,
    }


def step_status(
    conn: sqlite3.Connection,
    run_id: str,
    *,
    op_id: str | None = None,
    node_id: str | None = None,
    advance: bool = True,
    root_dir: Path | None = None,
    actor: str | None = None,
    blind: bool = False,
    blind_refs: Sequence[str] = (),
) -> dict[str, Any]:
    """Query (and optionally advance) a submitted workspace step with blind-seat isolation enforcement."""
    from . import v6_jobs

    target_node = node_id
    eff_op_id = op_id
    has_ws = workspace_objects._table_exists(conn, "workspace_steps")
    if target_node is None and op_id is not None and has_ws:
        row = conn.execute(
            "SELECT node_id FROM workspace_steps WHERE run_id=? AND op_id=?",
            (run_id, op_id),
        ).fetchone()
        if row is not None:
            target_node = row["node_id"]
    if not target_node:
        raise SchemaInvalid(f"Unknown workspace step (op_id={op_id!r}, node_id={node_id!r})")
    if blind:
        # Strict blind isolation: blind seat may ONLY inspect steps it submitted itself!
        owner = (
            conn.execute(
                """SELECT a.put_by FROM workspace_steps s
                   JOIN artifacts a ON a.run_id=s.run_id AND a.artifact_ref=s.activity_ref
                   WHERE s.run_id=? AND s.node_id=? LIMIT 1""",
                (run_id, target_node),
            ).fetchone()
            if has_ws
            else None
        )
        if owner is None or not actor or owner["put_by"] != actor:
            raise ScopeDenied(
                f"Blind seat cannot query foreign workspace step {target_node!r}",
                details={"reason": "blind_isolation_violation", "node_id": target_node},
            )
    if advance:
        v6_jobs.advance(conn, run_id)
    if root_dir is not None:
        workspace_objects.project_workspace_views(
            conn, run_id, root_dir, blind=blind, blind_refs=blind_refs,
        )
    return {"op_id": eff_op_id, **_collect_node_outputs(conn, run_id, target_node, root_dir=root_dir)}
