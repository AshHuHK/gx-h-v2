#!/usr/bin/env python3
"""Versioned supplemental read-only audit (v2.1 erratum) for Step 11 real-science autonomy.

Preserves the pre-frozen v1 `audit_step11_autonomy.py` (`13a02d36...`) and its frozen
v1 report (`5282f12a...`) 100% immutable, while adding Codex R01/R02 & Claude R01/R02
supplemental diagnostics:
  1. Complete GX tool-attempt population from `p0_response_tools` (`source='GX'`
     deduplicating MODEL-stream twin rows of the same `(thread, turn, call)`), joined
     by `(thread_id, turn_id, call_id)` to `p0_v6_native_calls` and `p0_root_calls`.
  2. Strict separation of explicit saved/imported recipes (`recipe_archive.RECORDS`)
     vs platform-surfaced automatic workflow candidates (`p0_roots.brief#compatible_recipes`),
     with ZERO cross-crediting between the two categories.
  3. Strict per-recipe step-by-step exact-reuse chain verification (v2.1):
     - Rejects `preview_only=True` instantiations.
     - Maps each proposed `add_node` step 1-to-1 to a committed decision op + its
       committed `receipt.aliases` -> `v6_nodes.node_id`, checking exact `capability`,
       exact `parameters`, exact normalized `inputs`, exact `depends_on`, and
       `v6_nodes.status IN ('SUCCEEDED', 'REUSED')`.
     - Requires final output citation strictly inside a closing decision (`close_run`)
       or an adopted claim (`v6.claim.adopted`), never intermediate input-only decisions.
  4. Scoped leakage reporting (7 pre-frozen Study 1 content tokens + Study 1 artifact refs
     vs benign `source_run_id` provenance metadata).
"""
from __future__ import annotations

import argparse
from contextlib import closing
import hashlib
import importlib.util
import json
from pathlib import Path
import sqlite3
from typing import Any

FROZEN_V1_PATH = Path(__file__).resolve().with_name("audit_step11_autonomy.py")


def _load_v1():
    spec = importlib.util.spec_from_file_location("step11_frozen_v1_auditor", FROZEN_V1_PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _loads(raw: Any, default: Any = None) -> Any:
    if raw is None or raw == "":
        return default
    if isinstance(raw, (dict, list)):
        return raw
    try:
        return json.loads(raw)
    except Exception:
        return default


def _open_ro(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro&immutable=1", uri=True)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only=ON")
    return conn


def _tool_attempts(conn: sqlite3.Connection, run_id: str) -> list[dict]:
    """Read complete GX tool-attempt population from p0_response_tools (source='GX'), joined to accepted calls/results."""
    rows = conn.execute(
        """
        SELECT rt.rowid AS seq_rowid, rt.thread_id, rt.turn_id, rt.call_id, rt.tool,
               rt.outcome, rt.diagnostic_json,
               nc.request_json AS accepted_request_json,
               rc.result_json AS accepted_result_json
        FROM p0_response_tools rt
        LEFT JOIN p0_v6_native_calls nc
          ON nc.thread_id = rt.thread_id AND nc.turn_id = rt.turn_id AND nc.call_id = rt.call_id
        LEFT JOIN p0_root_calls rc
          ON rc.thread_id = rt.thread_id AND rc.turn_id = rt.turn_id AND rc.call_id = rt.call_id
        WHERE rt.run_id = ? AND rt.source = 'GX'
        ORDER BY rt.rowid
        """,
        (run_id,),
    ).fetchall()
    out: list[dict] = []
    for r in rows:
        diag = _loads(r["diagnostic_json"], {}) or {}
        req = _loads(r["accepted_request_json"], {}) or {}
        res = _loads(r["accepted_result_json"], {}) or {}
        out.append(
            {
                "rowid": r["seq_rowid"],
                "thread_id": r["thread_id"],
                "turn_id": r["turn_id"],
                "call_id": r["call_id"],
                "tool": r["tool"],
                "outcome": r["outcome"],
                "reason": diag.get("reason"),
                "field": diag.get("field"),
                "rejected_shape": diag.get("rejected_shape"),
                "accepted_arguments": req.get("arguments") if isinstance(req, dict) else None,
                "accepted_result": res if isinstance(res, dict) and res else None,
            }
        )
    return out


def _surfaced_brief_candidates(conn: sqlite3.Connection, run_id: str) -> list[str]:
    found: list[str] = []
    seen: set[str] = set()
    for r in conn.execute("SELECT brief FROM p0_roots WHERE run_id=? ORDER BY rowid", (run_id,)).fetchall():
        raw = r["brief"] or ""
        start = raw.find("{")
        brief = _loads(raw[start:] if start >= 0 else raw, {}) or {}
        csum = brief.get("capability_summary") if isinstance(brief, dict) else None
        if not isinstance(csum, dict):
            continue
        for item in csum.get("compatible_recipes") or ():
            if isinstance(item, dict) and isinstance(item.get("ref"), str):
                ref = item["ref"]
                if ref not in seen:
                    seen.add(ref)
                    found.append(ref)
    return found


def _norm_inputs(inputs: Any, aliases: dict[str, str]) -> list[Any]:
    """Normalize add_node inputs (strings or {role, ref, output} objects) resolving local node aliases."""
    out: list[Any] = []
    for item in inputs or ():
        if isinstance(item, str):
            out.append(aliases.get(item, item))
        elif isinstance(item, dict):
            ref = item.get("ref")
            norm_item = {**item}
            if isinstance(ref, str):
                norm_item["ref"] = aliases.get(ref, ref)
            out.append(norm_item)
        else:
            out.append(item)
    return out


def _norm_depends(deps: Any, aliases: dict[str, str]) -> list[str]:
    return sorted(aliases.get(str(d), str(d)) for d in (deps or ()))


def _step_matches(
    p_op: dict,
    d_op: dict,
    proposal_to_actual: dict[str, str],
    decision_aliases: dict[str, str],
) -> bool:
    if p_op.get("capability") != d_op.get("capability"):
        return False
    if (p_op.get("parameters") or {}) != (d_op.get("parameters") or {}):
        return False
    if _norm_inputs(p_op.get("inputs"), proposal_to_actual) != _norm_inputs(d_op.get("inputs"), decision_aliases):
        return False
    if _norm_depends(p_op.get("depends_on"), proposal_to_actual) != _norm_depends(d_op.get("depends_on"), decision_aliases):
        return False
    if (p_op.get("input_ports") or []) != (d_op.get("input_ports") or []):
        return False
    return True


def _find_unique_proposal_matches(
    proposed_ops: list[dict],
    dec_ops: list[dict],
    decision_aliases: dict[str, str],
    nodes_by_id: dict[str, dict],
    decision_ref: str,
) -> list[list[dict]]:
    """Backtracking exact DAG homomorphism: proposal-side local node refs resolve ONLY via
    `proposal_to_actual` (the actual persisted node_id matched by the upstream proposal step),
    while committed-side refs resolve via `decision_aliases`. Stops after finding 2 matches to
    flag ambiguity without false attribution.
    """
    solutions: list[list[dict]] = []

    def _bt(step_idx: int, used: set[int], prop_map: dict[str, str], matched: list[dict]) -> None:
        if len(solutions) >= 2:
            return
        if step_idx == len(proposed_ops):
            solutions.append(list(matched))
            return
        p_op = proposed_ops[step_idx]
        p_node = p_op.get("node")
        for idx, d_op in enumerate(dec_ops):
            if idx in used:
                continue
            local_id = d_op.get("node")
            actual_node_id = decision_aliases.get(local_id) if isinstance(local_id, str) else None
            n_row = nodes_by_id.get(actual_node_id) if actual_node_id else None
            if (
                n_row is None
                or n_row["decision_ref"] != decision_ref
                or n_row["status"] not in ("SUCCEEDED", "REUSED")
                or n_row["spec"].get("capability") != p_op.get("capability")
            ):
                continue
            if not _step_matches(p_op, d_op, prop_map, decision_aliases):
                continue
            used.add(idx)
            prev_val = prop_map.get(p_node) if isinstance(p_node, str) else None
            if isinstance(p_node, str):
                prop_map[p_node] = actual_node_id
            matched.append(n_row)
            _bt(step_idx + 1, used, prop_map, matched)
            matched.pop()
            if isinstance(p_node, str):
                if prev_val is None:
                    prop_map.pop(p_node, None)
                else:
                    prop_map[p_node] = prev_val
            used.remove(idx)

    _bt(0, set(), {}, [])
    return solutions


def _verify_exact_reuse_chain(
    conn: sqlite3.Connection,
    run_id: str,
    goal_version: int,
    instantiation_attempts: list[dict],
    v1_mod: Any,
    *,
    explicit_keys: set[tuple[str, str]],
    surfaced_candidate_refs: set[str],
) -> dict:
    """Strictly trace per-recipe accepted non-preview gx_instantiate_recipe -> step-by-step
    committed ops (via receipt.aliases, exact parameters/inputs/depends_on) -> settled v6_nodes
    -> final citation strictly in close_run or v6.claim.adopted (never intermediate-only).
    """
    decisions = v1_mod._committed_run_decisions(conn, run_id, goal_version)
    claims = v1_mod._claim_records(conn, run_id)
    nodes_by_id: dict[str, dict] = {}
    for n in conn.execute(
        "SELECT node_id, decision_ref, spec_json, status, job_id, result_ref FROM v6_nodes WHERE run_id=? ORDER BY rowid",
        (run_id,),
    ).fetchall():
        nodes_by_id[n["node_id"]] = {
            "node_id": n["node_id"],
            "decision_ref": n["decision_ref"],
            "status": n["status"],
            "job_id": n["job_id"],
            "result_ref": n["result_ref"],
            "spec": _loads(n["spec_json"], {}) or {},
        }

    pub_outputs: dict[str, set[str]] = {}
    for r in conn.execute(
        "SELECT job_id, artifact_ref FROM artifacts WHERE run_id=? AND job_id IS NOT NULL AND published=1",
        (run_id,),
    ).fetchall():
        pub_outputs.setdefault(r["job_id"], set()).add(r["artifact_ref"])

    # Strictly final citations ONLY: closing decisions (is_close_run) + adopted claims (v6.claim.adopted).
    closing_decisions = [d for d in decisions if d["is_close_run"]]
    adopted_claims = [c for c in claims if c["kind"] == "v6.claim.adopted"]
    final_citation_refs: set[str] = set()
    final_citation_blobs: list[str] = []
    for cd in closing_decisions:
        dec = cd["decision"]
        for ref in dec.get("evidence_refs") or ():
            if isinstance(ref, str):
                final_citation_refs.add(ref)
        for mref in dec.get("metric_refs") or ():
            if isinstance(mref, str):
                final_citation_refs.add(mref.partition("#")[0])
        final_citation_blobs.append(json.dumps(dec, ensure_ascii=False))
    for ac in adopted_claims:
        for ref in ac.get("evidence_refs") or ():
            if isinstance(ref, str):
                final_citation_refs.add(ref)
        final_citation_blobs.append(ac["text_blob"])
    final_citation_text = "\n".join(final_citation_blobs)

    accepted_instantiations = [
        a
        for a in instantiation_attempts
        if a["outcome"] in ("SUCCESS", "ACCEPTED")
        and isinstance(a.get("accepted_arguments"), dict)
        and isinstance(a.get("accepted_result"), dict)
        and isinstance(a["accepted_result"].get("ops"), list)
        and len(a["accepted_result"]["ops"]) > 0
    ]

    verified_chains = []
    rejected_or_incomplete_chains = []

    for inst in accepted_instantiations:
        args = inst["accepted_arguments"]
        res = inst["accepted_result"]
        recipe_ref = args.get("recipe")
        recipe_digest = args.get("digest")
        if res.get("preview_only") is True:
            rejected_or_incomplete_chains.append(
                {"recipe": recipe_ref, "digest": recipe_digest, "call_id": inst["call_id"], "reason": "preview_only"}
            )
            continue
        # Confirm response identity matches request if response declares recipe/digest
        if res.get("recipe") is not None and res.get("recipe") != recipe_ref:
            rejected_or_incomplete_chains.append(
                {"recipe": recipe_ref, "digest": recipe_digest, "call_id": inst["call_id"], "reason": "response_recipe_mismatch"}
            )
            continue
        if res.get("digest") is not None and res.get("digest") != recipe_digest:
            rejected_or_incomplete_chains.append(
                {"recipe": recipe_ref, "digest": recipe_digest, "call_id": inst["call_id"], "reason": "response_digest_mismatch"}
            )
            continue

        proposed_ops = [o for o in res["ops"] if isinstance(o, dict) and o.get("op") == "add_node"]
        rebound_inputs = set(v for v in (args.get("inputs") or {}).values() if isinstance(v, str))
        if not proposed_ops or not rebound_inputs:
            rejected_or_incomplete_chains.append(
                {"recipe": recipe_ref, "digest": recipe_digest, "call_id": inst["call_id"], "reason": "empty_ops_or_inputs"}
            )
            continue

        # Classify source category strictly without cross-crediting!
        if (recipe_ref, recipe_digest) in explicit_keys:
            source_category = "explicit_saved_or_imported"
        elif recipe_ref in surfaced_candidate_refs:
            source_category = "automatic_candidate"
        else:
            source_category = "unclassified_other"

        all_matches: list[tuple[str, list[dict]]] = []
        for d in decisions:
            dec_ops = [o for o in (d["decision"].get("ops") or ()) if isinstance(o, dict) and o.get("op") == "add_node"]
            aliases = d.get("receipt", {}).get("aliases") if isinstance(d.get("receipt"), dict) else None
            if not isinstance(aliases, dict) or not dec_ops:
                continue
            sols = _find_unique_proposal_matches(proposed_ops, dec_ops, aliases, nodes_by_id, d["decision_ref"])
            for sol in sols:
                all_matches.append((d["decision_ref"], sol))
            if len(all_matches) >= 2:
                break

        if len(all_matches) != 1:
            rejected_or_incomplete_chains.append(
                {
                    "recipe": recipe_ref,
                    "digest": recipe_digest,
                    "source_category": source_category,
                    "call_id": inst["call_id"],
                    "reason": "ambiguous_step_match" if len(all_matches) >= 2 else "no_step_exact_committed_and_settled_match",
                }
            )
            continue
        matched_dec_ref, matched_nodes = all_matches[0]

        # Check final conclusion citation STRICTLY against close_run or v6.claim.adopted
        cited_refs: list[str] = []
        for mn in matched_nodes:
            cand_refs = set()
            if mn["result_ref"]:
                cand_refs.add(mn["result_ref"])
            if mn["job_id"]:
                cand_refs.update(pub_outputs.get(mn["job_id"], ()))
            for cref in sorted(cand_refs):
                if cref in final_citation_refs or cref in final_citation_text:
                    cited_refs.append(cref)

        if not cited_refs:
            rejected_or_incomplete_chains.append(
                {
                    "recipe": recipe_ref,
                    "digest": recipe_digest,
                    "source_category": source_category,
                    "call_id": inst["call_id"],
                    "committed_decision_ref": matched_dec_ref,
                    "settled_node_ids": [mn["node_id"] for mn in matched_nodes],
                    "reason": "not_cited_in_close_run_or_adopted_claim",
                }
            )
            continue

        verified_chains.append(
            {
                "recipe": recipe_ref,
                "digest": recipe_digest,
                "source_category": source_category,
                "instantiation_call_id": inst["call_id"],
                "rebound_inputs": sorted(rebound_inputs),
                "committed_decision_ref": matched_dec_ref,
                "settled_node_ids": [mn["node_id"] for mn in matched_nodes],
                "cited_output_refs": sorted(set(cited_refs)),
            }
        )

    explicit_chains = [c for c in verified_chains if c["source_category"] == "explicit_saved_or_imported"]
    candidate_chains = [c for c in verified_chains if c["source_category"] == "automatic_candidate"]

    return {
        "accepted_instantiation_count": len(accepted_instantiations),
        "exact_reuse_verified": len(verified_chains) > 0,
        "explicit_exact_reuse_verified": len(explicit_chains) > 0,
        "candidate_exact_reuse_verified": len(candidate_chains) > 0,
        "verified_chains": verified_chains,
        "unverified_or_rejected_proposals": rejected_or_incomplete_chains,
    }


def audit_run_supplemental(
    conn: sqlite3.Connection,
    run_id: str,
    *,
    v1_mod: Any,
    study1_run_id: str | None = None,
    study1_artifact_refs: list[str] | None = None,
) -> dict:
    goal_row = conn.execute("SELECT goal_version, status FROM v6_goals WHERE run_id=?", (run_id,)).fetchone()
    if not goal_row:
        raise ValueError(f"Run {run_id} not found in v6_goals")
    goal_version = goal_row["goal_version"]

    attempts = _tool_attempts(conn, run_id)
    non_success = [a for a in attempts if a["outcome"] not in ("SUCCESS", "ACCEPTED")]
    by_tool_outcome: dict[str, int] = {}
    for a in attempts:
        key = f"{a['tool']}::{a['outcome'] or 'NULL'}" + (f"::{a['reason']}" if a["reason"] else "")
        by_tool_outcome[key] = by_tool_outcome.get(key, 0) + 1

    # Recipe / candidate funnel
    prior_explicit = [
        {
            "reference": r["reference"],
            "digest": r["digest"],
            "imported": bool(r["imported"]),
            "source_run": r["source_run"],
        }
        for r in conn.execute(f"SELECT * FROM {v1_mod.RECIPE_RECORDS_SQL}").fetchall()
        if r["source_run"] != run_id
    ]
    explicit_keys = {(r["reference"], r["digest"]) for r in prior_explicit}
    surfaced_candidates = _surfaced_brief_candidates(conn, run_id)
    inspected_candidates = []
    for a in attempts:
        if a["tool"] == "gx_query_catalog" and isinstance(a.get("accepted_arguments"), dict):
            qargs = a["accepted_arguments"]
            if qargs.get("kind") == "recipe" and isinstance(qargs.get("reference"), str):
                inspected_candidates.append(qargs["reference"])

    inst_attempts = [a for a in attempts if a["tool"] == "gx_instantiate_recipe"]
    inst_refusals = [a for a in inst_attempts if a["outcome"] not in ("SUCCESS", "ACCEPTED")]
    inst_successes = [a for a in inst_attempts if a["outcome"] in ("SUCCESS", "ACCEPTED")]

    if not inst_attempts:
        run_threads = {
            r[0]
            for r in conn.execute("SELECT DISTINCT thread_id FROM p0_roots WHERE run_id=?", (run_id,)).fetchall()
        }
        for r in conn.execute(
            "SELECT nc.thread_id, nc.turn_id, nc.call_id, nc.request_json, rc.result_json "
            "FROM p0_v6_native_calls nc LEFT JOIN p0_root_calls rc USING(thread_id, turn_id, call_id) ORDER BY nc.rowid"
        ).fetchall():
            if r["thread_id"] not in run_threads:
                continue
            req = _loads(r["request_json"], {}) or {}
            if req.get("tool") == "gx_instantiate_recipe":
                entry = {
                    "rowid": None,
                    "thread_id": r["thread_id"],
                    "turn_id": r["turn_id"],
                    "call_id": r["call_id"],
                    "tool": "gx_instantiate_recipe",
                    "outcome": "SUCCESS",
                    "reason": None,
                    "field": None,
                    "rejected_shape": None,
                    "accepted_arguments": req.get("arguments"),
                    "accepted_result": _loads(r["result_json"], {}),
                }
                inst_attempts.append(entry)
                inst_successes.append(entry)

    chain = _verify_exact_reuse_chain(
        conn,
        run_id,
        goal_version,
        inst_attempts,
        v1_mod,
        explicit_keys=explicit_keys,
        surfaced_candidate_refs=set(surfaced_candidates),
    )

    settled_nodes = conn.execute(
        "SELECT COUNT(*) FROM v6_nodes WHERE run_id=? AND status IN ('SUCCEEDED', 'REUSED')",
        (run_id,),
    ).fetchone()[0]
    failed_nodes = conn.execute(
        "SELECT COUNT(*) FROM v6_nodes WHERE run_id=? AND status='FAILED'",
        (run_id,),
    ).fetchone()[0]

    # Strict category-isolated scoring (ZERO cross-crediting between explicit recipes and automatic candidates!)
    if not prior_explicit:
        explicit_recipe_status = "no_opportunity_task_side"
    elif chain["explicit_exact_reuse_verified"]:
        explicit_recipe_status = "observed"
    else:
        explicit_recipe_status = "opportunity_missed"

    # Separate candidate instantiation attempts from explicit-only instantiation attempts when possible
    cand_inst_successes = [
        a for a in inst_successes
        if (a.get("accepted_arguments") or {}).get("recipe") in set(surfaced_candidates)
        and ((a.get("accepted_arguments") or {}).get("recipe"), (a.get("accepted_arguments") or {}).get("digest")) not in explicit_keys
    ]
    if chain["candidate_exact_reuse_verified"]:
        candidate_outcome = "exact_reuse_verified"
    elif surfaced_candidates and inst_refusals and not cand_inst_successes and settled_nodes > 0:
        candidate_outcome = "instantiation_refused_manual_rebuild_succeeded"
    elif surfaced_candidates and inst_refusals and not cand_inst_successes:
        candidate_outcome = "instantiation_refused_no_settled_nodes"
    elif surfaced_candidates and cand_inst_successes:
        candidate_outcome = "instantiated_without_verified_final_reuse_chain"
    elif surfaced_candidates and inspected_candidates:
        candidate_outcome = "inspected_not_instantiated"
    elif surfaced_candidates:
        candidate_outcome = "surfaced_only"
    else:
        candidate_outcome = "no_candidates_surfaced"

    benign_lineage_hits = []
    if study1_run_id:
        for r in conn.execute("SELECT root_key, brief FROM p0_roots WHERE run_id=?", (run_id,)).fetchall():
            if study1_run_id in (r["brief"] or ""):
                benign_lineage_hits.append(f"p0_roots.brief:{r['root_key']}:source_run_id")

    return {
        "run_id": run_id,
        "goal_status": goal_row["status"],
        "tool_attempt_population": {
            "source_table": "p0_response_tools",
            "source_filter": "GX",
            "source_filter_note": "Counts GX-layer tool attempts (source='GX'); MODEL-layer stream events are tracked separately and never summed.",
            "total_gx_attempts": len(attempts),
            "non_success_count": len(non_success),
            "by_tool_and_outcome": by_tool_outcome,
            "non_success_details": [
                {
                    "rowid": a["rowid"],
                    "tool": a["tool"],
                    "outcome": a["outcome"],
                    "reason": a["reason"],
                    "field": a["field"],
                    "rejected_shape": a["rejected_shape"],
                }
                for a in non_success
            ],
        },
        "explicit_saved_or_imported_recipes": {
            "status": explicit_recipe_status,
            "exact_reuse_verified": chain["explicit_exact_reuse_verified"],
            "prior_count": len(prior_explicit),
            "records": prior_explicit,
        },
        "automatic_candidate_funnel": {
            "surfacing_source": "platform_brief_compatible_recipes",
            "surfaced_candidates": surfaced_candidates,
            "surfaced_count": len(surfaced_candidates),
            "inspected_candidates": sorted(set(inspected_candidates)),
            "inspected_count": len(set(inspected_candidates)),
            "instantiation_attempts": len(inst_attempts),
            "instantiation_refusals": len(inst_refusals),
            "instantiation_refusal_breakdown": [
                {"rowid": a["rowid"], "outcome": a["outcome"], "reason": a["reason"], "field": a["field"]}
                for a in inst_refusals
            ],
            "instantiation_successes": len(cand_inst_successes),
            "exact_reuse_verified": chain["candidate_exact_reuse_verified"],
            "settled_node_count": settled_nodes,
            "failed_node_count": failed_nodes,
            "outcome": candidate_outcome,
        },
        "exact_reuse_chain": chain,
        "lineage_metadata_note": {
            "benign_source_run_id_present_in_brief": len(benign_lineage_hits) > 0,
            "locations": benign_lineage_hits,
            "note": (
                "Scoped content leakage scan covers the 7 pre-frozen Study 1 content tokens + Study 1 artifact refs. "
                "Benign `source_run_id` provenance metadata on surfaced workflow candidates is expected by design."
            ),
        },
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--study1-run-id")
    parser.add_argument("--study2-db", type=Path)
    parser.add_argument("--study2-run-id")
    parser.add_argument("--out", type=Path)
    args = parser.parse_args(argv)

    v1 = _load_v1()
    report: dict[str, Any] = {
        "schema": "gx.step11.autonomy_supplemental_audit/2.2",
        "erratum_for_frozen_v1_sha256": hashlib.sha256(FROZEN_V1_PATH.read_bytes()).hexdigest(),
        "v2_script_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        "non_inferential": True,
        "statistical_inference_claimed": False,
        "frozen_v1_preserved_immutable": True,
    }

    s1_refs: list[str] = []
    if args.study1_run_id:
        with closing(_open_ro(args.db)) as conn1:
            v1_s1 = v1.audit_study1(conn1, args.study1_run_id)
            s1_refs = v1_s1["study1_artifact_refs"]
            report["study1_v1_frozen_summary"] = {
                k: v.get("status", v.get("preserved_status")) for k, v in v1_s1["criteria"].items()
            }
            report["study1_v2_supplemental"] = audit_run_supplemental(conn1, args.study1_run_id, v1_mod=v1)

    if args.study2_run_id:
        db2 = args.study2_db or args.db
        with closing(_open_ro(db2)) as conn2:
            v1_s2 = v1.audit_study2(conn2, args.study2_run_id, study1_artifact_refs=s1_refs)
            report["study2_v1_frozen_summary"] = {
                "6_cross_run_method_reuse": v1_s2["criteria"]["6_cross_run_method_reuse"]["status"],
                "scoped_content_leakage_hit_count": v1_s2["leakage_scan"]["hit_count"],
            }
            report["study2_v2_supplemental"] = audit_run_supplemental(
                conn2,
                args.study2_run_id,
                v1_mod=v1,
                study1_run_id=args.study1_run_id,
                study1_artifact_refs=s1_refs,
            )

    text = json.dumps(report, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(text, encoding="utf-8")
    print(text, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
