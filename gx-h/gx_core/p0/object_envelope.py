"""Read-only Unified Object Envelope, shared cursor-exact historical facts, and Hypothesis Projection.

Design invariants:
- ZERO new SQLite tables: projects strictly over existing immutable GX tables and event logs
  (`events`, `artifacts`, `jobs`, `v6_nodes`, `v6_job_attempts`, `v6_decisions`, `v6_branches`,
  `p0_execution_manifests`, `p0_sci_verification_receipts`, `hypotheses`, `hypothesis_revisions`).
- Cursor exactness: `as_of_seq=None` means latest; any integer (including `0`) is an inclusive
  event watermark (`event_id <= as_of_seq`). Re-reading any historical cursor `H` after later
  settlement, branch stop, recipe reuse, or hypothesis revision yields the exact same projection.
- Content digest (`sha256`) is NEVER conflated with object identity (`object_id = artifact_ref`):
  two distinct artifacts holding identical bytes remain two distinct `ObjectEnvelope` instances,
  with `same_content_siblings` surfacing their shared digest explicitly.
- Physical producer vs reuse: `producer.node_id` always identifies the physical producing node
  (never overwritten by later recipe-reuse nodes sharing the same `job_id`), while reuse nodes
  appear separately under `reused_by_nodes`.
"""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
import json
import sqlite3
from typing import Any, Iterable, Mapping

from ..errors import ArtifactNotFound, SchemaInvalid

OBJECT_ENVELOPE_SCHEMA = "gx.object_envelope/1"
HYPOTHESIS_PROJECTION_SCHEMA = "gx.hypothesis_projection/1"
_TERMINAL_JOB_STATES = frozenset({"SUCCEEDED", "FAILED", "CANCELLED"})


def _has_table(conn: sqlite3.Connection, name: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (name,),
    ).fetchone() is not None


def _loads(raw: Any, default: Any):
    if raw is None or raw == "":
        return default
    if isinstance(raw, (dict, list)):
        return raw
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return default


def _published_refs_at(conn: sqlite3.Connection, run_id: str, as_of_seq: int) -> set[str]:
    rows = conn.execute(
        """SELECT subject_id FROM events
           WHERE run_id=? AND kind='artifact.published' AND event_id<=?""",
        (run_id, int(as_of_seq)),
    ).fetchall()
    return {r[0] for r in rows if r[0]}


def _allowed_decisions_at(conn: sqlite3.Connection, run_id: str, as_of_seq: int) -> set[str]:
    if not _has_table(conn, "v6_decisions"):
        return set()
    return {
        r[0]
        for r in conn.execute(
            """SELECT decision_ref FROM v6_decisions
               WHERE run_id=? AND CAST(json_extract(receipt_json, '$.event_id') AS INTEGER)<=?""",
            (run_id, int(as_of_seq)),
        )
    }


def _node_states_at(
    conn: sqlite3.Connection,
    run_id: str,
    *,
    as_of_seq: int | None = None,
    job_first_event: dict[str, int] | None = None,
) -> dict[str, dict[str, Any]]:
    """Reconstruct each v6_node's exact state at `as_of_seq` from immutable events.

    Returns `{node_id: {status, job_id, result_ref, reused_from, active_attempt, branch_id,
    decision_ref, capability, spec}}`.
    """
    if not _has_table(conn, "v6_nodes"):
        return {}
    allowed_decisions = _allowed_decisions_at(conn, run_id, as_of_seq) if as_of_seq is not None else None

    # Physical owner mapping from immutable admission manifests (`owner.node_id` -> `job_id`).
    admitted_job_by_node: dict[str, str] = {}
    if _has_table(conn, "p0_execution_manifests"):
        for mrow in conn.execute(
            """SELECT m.job_id, m.admission_json
               FROM p0_execution_manifests m JOIN jobs j ON j.job_id=m.job_id
               WHERE j.run_id=?""",
            (run_id,),
        ):
            adm = _loads(mrow["admission_json"], {})
            owner = adm.get("owner") if isinstance(adm, dict) else None
            if isinstance(owner, dict) and owner.get("kind") == "graph_node" and owner.get("node_id"):
                admitted_job_by_node[str(owner["node_id"])] = str(mrow["job_id"])

    attempt_reused: dict[str, str | None] = {}
    if _has_table(conn, "v6_job_attempts"):
        for arow in conn.execute("SELECT node_id, reused_from FROM v6_job_attempts WHERE run_id=?", (run_id,)):
            attempt_reused[arow["node_id"]] = arow["reused_from"]

    # Replay node events strictly <= as_of_seq.
    events_by_node: dict[str, list[dict[str, Any]]] = {}
    if as_of_seq is not None:
        for erow in conn.execute(
            """SELECT event_id, kind, subject_id, new_state, payload_json
               FROM events
               WHERE run_id=? AND event_id<=?
                 AND kind IN ('v6.node.settled', 'v6.node.subscribed', 'v6.node.waiting', 'v6.node.cancel_requested')
               ORDER BY event_id ASC""",
            (run_id, int(as_of_seq)),
        ):
            events_by_node.setdefault(erow["subject_id"], []).append({
                "event_id": erow["event_id"],
                "kind": erow["kind"],
                "new_state": erow["new_state"],
                "payload": _loads(erow["payload_json"], {}),
            })

    nodes: dict[str, dict[str, Any]] = {}
    for nrow in conn.execute(
        """SELECT node_id, branch_id, decision_ref, status, job_id, result_ref, spec_json
           FROM v6_nodes WHERE run_id=? ORDER BY rowid ASC""",
        (run_id,),
    ):
        nid = nrow["node_id"]
        if allowed_decisions is not None and nrow["decision_ref"] not in allowed_decisions:
            continue
        spec = _loads(nrow["spec_json"], {})
        if as_of_seq is None:
            reused_from = attempt_reused.get(nid)
            active_attempt = bool(nrow["job_id"] or nrow["status"] != "PENDING")
            nodes[nid] = {
                "node_id": nid,
                "branch_id": nrow["branch_id"],
                "decision_ref": nrow["decision_ref"],
                "status": nrow["status"],
                "job_id": nrow["job_id"],
                "result_ref": nrow["result_ref"],
                "reused_from": reused_from,
                "active_attempt": active_attempt,
                "capability": spec.get("capability"),
                "spec": spec,
            }
            continue

        # Historical replay at cursor H = as_of_seq.
        status = "PENDING"
        job_id: str | None = None
        result_ref: str | None = None
        reused_from: str | None = None
        active_attempt = False

        # If this node's own physical job had an event <= H, the node launched by H.
        phys_jid = admitted_job_by_node.get(nid)
        if phys_jid and job_first_event is not None and phys_jid in job_first_event:
            status = "RUNNING"
            job_id = phys_jid
            active_attempt = True

        for ev in events_by_node.get(nid, ()):
            kind = ev["kind"]
            payload = ev["payload"] if isinstance(ev["payload"], dict) else {}
            if kind == "v6.node.subscribed":
                status = "RUNNING"
                job_id = payload.get("job_id") or job_id
                reused_from = payload.get("physical_owner") or payload.get("reused_from")
                active_attempt = True
            elif kind == "v6.node.cancel_requested":
                if status not in ("SUCCEEDED", "REUSED", "FAILED", "CANCELLED"):
                    status = "CANCEL_REQUESTED"
            elif kind == "v6.node.settled":
                status = str(ev["new_state"] or payload.get("status") or status)
                job_id = payload.get("job_id") or job_id
                result_ref = payload.get("result_ref")
                reused_from = payload.get("reused_from")
                active_attempt = True

        nodes[nid] = {
            "node_id": nid,
            "branch_id": nrow["branch_id"],
            "decision_ref": nrow["decision_ref"],
            "status": status,
            "job_id": job_id,
            "result_ref": result_ref,
            "reused_from": reused_from,
            "active_attempt": active_attempt,
            "capability": spec.get("capability"),
            "spec": spec,
        }
    return nodes


@dataclass(frozen=True)
class RunFactPack:
    """Single per-request (run_id, as_of_seq) fact pack shared across envelope, hypotheses, and report."""

    run_id: str
    as_of_seq: int | None
    jobs_by_id: dict[str, dict[str, Any]]
    receipts_by_job: dict[str, dict[str, Any]]
    nodes_by_id: dict[str, dict[str, Any]]
    verification_states: dict[str, Any]


def load_run_fact_pack(
    conn: sqlite3.Connection,
    run_id: str,
    *,
    as_of_seq: int | None = None,
) -> RunFactPack:
    """Load cursor-exact jobs, nodes, and verification states in one pass (zero duplicate queries)."""
    from ..jobs import verification
    from . import v62_sources

    published_refs = _published_refs_at(conn, run_id, as_of_seq) if as_of_seq is not None else None

    # 1. Replay job presence and exact state from immutable job events when as_of_seq is set.
    job_first_event: dict[str, int] = {}
    job_state_at_cursor: dict[str, str] = {}
    job_terminal_at_cursor: dict[str, bool] = {}

    if as_of_seq is not None and _has_table(conn, "events"):
        for erow in conn.execute(
            """SELECT event_id, kind, subject_id, new_state
               FROM events
               WHERE run_id=? AND subject_kind='job' AND event_id<=?
               ORDER BY event_id ASC""",
            (run_id, int(as_of_seq)),
        ):
            jid = erow["subject_id"]
            if not jid:
                continue
            if jid not in job_first_event:
                job_first_event[jid] = int(erow["event_id"])
                job_state_at_cursor[jid] = "CREATED"
                job_terminal_at_cursor[jid] = False
            if erow["kind"] == "job.transition" and erow["new_state"]:
                st = str(erow["new_state"])
                job_state_at_cursor[jid] = st
                if st in _TERMINAL_JOB_STATES:
                    job_terminal_at_cursor[jid] = True

    nodes_by_id = _node_states_at(
        conn,
        run_id,
        as_of_seq=as_of_seq,
        job_first_event=job_first_event if as_of_seq is not None else None,
    )

    # Physical producer mapping: ONLY non-reuse nodes own a physical job_id.
    physical_node_by_job: dict[str, str] = {}
    reused_nodes_by_job: dict[str, list[str]] = {}
    for nid, ninfo in nodes_by_id.items():
        jid = ninfo.get("job_id")
        if not jid:
            continue
        if ninfo.get("reused_from"):
            reused_nodes_by_job.setdefault(jid, []).append(nid)
        elif jid not in physical_node_by_job:
            physical_node_by_job[jid] = nid

    # Also consult immutable admission manifest owner.node_id so a reused node never claims physical ownership.
    if _has_table(conn, "p0_execution_manifests") and _has_table(conn, "jobs"):
        for mrow in conn.execute(
            """SELECT m.job_id, m.admission_json
               FROM p0_execution_manifests m JOIN jobs j ON j.job_id=m.job_id
               WHERE j.run_id=?""",
            (run_id,),
        ):
            adm = _loads(mrow["admission_json"], {})
            owner = adm.get("owner") if isinstance(adm, dict) else None
            if isinstance(owner, dict) and owner.get("kind") == "graph_node" and owner.get("node_id"):
                owner_nid = str(owner["node_id"])
                if owner_nid in nodes_by_id:
                    physical_node_by_job[str(mrow["job_id"])] = owner_nid

    jobs_by_id: dict[str, dict[str, Any]] = {}
    settled_outcomes: dict[str, tuple[str, Mapping[str, Any]]] = {}

    if _has_table(conn, "jobs"):
        for jrow in conn.execute(
            "SELECT job_id, capability_id, capability_version, status, outcome_json FROM jobs WHERE run_id=? ORDER BY rowid ASC",
            (run_id,),
        ):
            jid = jrow["job_id"]
            if as_of_seq is not None and jid not in job_first_event:
                continue
            cap = f"{jrow['capability_id']}@{jrow['capability_version']}"
            if as_of_seq is not None:
                status = job_state_at_cursor.get(jid, "CREATED")
                settled = job_terminal_at_cursor.get(jid, False)
            else:
                status = str(jrow["status"])
                settled = status in _TERMINAL_JOB_STATES
            outcome = _loads(jrow["outcome_json"], {}) if settled else {}
            if not isinstance(outcome, dict):
                outcome = {}
            out_refs = [
                str(o["artifact_ref"])
                for o in (outcome.get("outputs") or ())
                if isinstance(o, dict)
                and o.get("artifact_ref")
                and (published_refs is None or str(o["artifact_ref"]) in published_refs)
            ]
            jobs_by_id[jid] = {
                "job_id": jid,
                "capability": cap,
                "status": status,
                "settled": settled,
                "node_id": physical_node_by_job.get(jid),
                "reused_by_nodes": list(reused_nodes_by_job.get(jid, ())),
                "output_refs": out_refs,
            }
            if settled:
                settled_outcomes[jid] = (cap, outcome)

    # 2. Single shared verification-state projection with upper-layer EvidenceQuery injected.
    ev_query = (
        v62_sources.default_evidence_query(conn, run_id, through_event=as_of_seq)
        if _has_table(conn, "events")
        else None
    )
    verification_states = verification.project_run_verification_states(
        conn,
        run_id,
        jobs_by_id=jobs_by_id,
        settled_outcomes=settled_outcomes,
        published_refs=published_refs,
        as_of_seq=as_of_seq,
        check_retraction=(ev_query is not None),
        evidence_query=ev_query,
    )
    receipts_by_job = {jid: state.to_envelope_dict() for jid, state in verification_states.items()}
    return RunFactPack(
        run_id=run_id,
        as_of_seq=as_of_seq,
        jobs_by_id=jobs_by_id,
        receipts_by_job=receipts_by_job,
        nodes_by_id=nodes_by_id,
        verification_states=verification_states,
    )


def run_jobs_and_receipts_at(
    conn: sqlite3.Connection,
    run_id: str,
    *,
    as_of_seq: int | None = None,
) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    """Single shared cursor-exact facts reader used by both ReportView and ObjectEnvelope.

    Returns ``(jobs_by_id, receipts_by_job, nodes_by_id)`` strictly valid at ``as_of_seq``.
    When ``as_of_seq`` is an integer (including ``0``), never leaks future job states, future
    outputs, future receipts, or future skips from ``jobs.status`` / ``jobs.outcome_json``.
    """
    pack = load_run_fact_pack(conn, run_id, as_of_seq=as_of_seq)
    return pack.jobs_by_id, pack.receipts_by_job, pack.nodes_by_id


@dataclass(frozen=True)
class ObjectEnvelope:
    """Unified read-only object envelope preserving exact instance identity and domain provenance."""

    object_id: str
    run_id: str | None
    kind: str
    sha256: str
    bytes: int
    media_type: str | None
    namespace: str
    rel_path: str
    origin: str | None
    put_by: str | None
    published: bool
    created_at: str
    same_content_siblings: tuple[str, ...]
    producer: dict[str, Any] | None
    reused_by_nodes: tuple[str, ...]
    input_edges: tuple[dict[str, Any], ...]
    consumers: tuple[dict[str, Any], ...]
    verification: dict[str, Any] | None
    provenance: dict[str, Any]
    schema: str = OBJECT_ENVELOPE_SCHEMA
    object_type: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """Serialize the envelope; ``object_type`` is the single optional top-level key (omitted when None)."""
        data = {
            "schema": self.schema,
            "object_id": self.object_id,
            "run_id": self.run_id,
            "kind": self.kind,
            "sha256": self.sha256,
            "bytes": self.bytes,
            "media_type": self.media_type,
            "namespace": self.namespace,
            "rel_path": self.rel_path,
            "origin": self.origin,
            "put_by": self.put_by,
            "published": self.published,
            "created_at": self.created_at,
            "same_content_siblings": list(self.same_content_siblings),
            "producer": self.producer,
            "reused_by_nodes": list(self.reused_by_nodes),
            "input_edges": list(self.input_edges),
            "consumers": list(self.consumers),
            "verification": self.verification,
            "provenance": self.provenance,
        }
        if self.object_type is not None:
            data["object_type"] = self.object_type
        return data


def _normalize_input_edge(edge: dict[str, Any], idx: int) -> dict[str, Any] | None:
    ref = edge.get("artifact_ref") or edge.get("ref")
    if not ref:
        return None
    src_ref = edge.get("source_artifact_ref") or edge.get("source_ref")
    out_name = edge.get("upstream_output_name") if edge.get("upstream_output_name") is not None else edge.get("output")
    purpose = edge.get("port_purpose") or edge.get("downstream_purpose")
    item: dict[str, Any] = {
        "role": edge.get("role"),
        "ref": ref,
        "seq": edge.get("seq", edge.get("input_index", idx)),
        "origin": edge.get("origin") or "explicit",
    }
    if src_ref and src_ref != ref:
        item["source_ref"] = src_ref
    if edge.get("upstream_node_id") is not None:
        item["upstream_node_id"] = edge["upstream_node_id"]
    if out_name is not None:
        item["upstream_output_name"] = out_name
        item["output"] = out_name
    if purpose is not None:
        item["port_purpose"] = purpose
    if edge.get("consumption_path") is not None:
        item["consumption_path"] = edge["consumption_path"]
    if "governed_port" in edge and edge["governed_port"] is not None:
        item["governed_port"] = bool(edge["governed_port"])
    return item


def _run_lineage_index(conn: sqlite3.Connection, run_id: str, *, as_of_seq: int | None = None):
    """Build cursor-exact producer/consumer/edge/verification maps from existing tables."""
    jobs_by_id, verif_by_job, nodes_by_id = run_jobs_and_receipts_at(conn, run_id, as_of_seq=as_of_seq)
    node_edges_by_node: dict[str, list[dict[str, Any]]] = {}
    consumers_by_ref: dict[str, list[dict[str, Any]]] = {}

    if _has_table(conn, "v6_job_attempts"):
        for row in conn.execute(
            """SELECT a.node_id, a.request_json, a.reused_from
               FROM v6_job_attempts a
               WHERE a.run_id=? ORDER BY a.rowid ASC""",
            (run_id,),
        ):
            nid = row["node_id"]
            ninfo = nodes_by_id.get(nid)
            # Only include attempts for nodes that actually launched/subscribed/settled by as_of_seq!
            if ninfo is None or not ninfo.get("active_attempt"):
                continue
            req = _loads(row["request_json"], {})
            binding = req.get("binding") if isinstance(req, dict) else None
            raw_edges = (binding or {}).get("input_edges") if isinstance(binding, dict) else None
            if not isinstance(raw_edges, list) or not raw_edges:
                raw_edges = (ninfo.get("spec") or {}).get("input_edges")
            if not isinstance(raw_edges, list):
                raw_edges = []
            normalized: list[dict[str, Any]] = []
            cap = (
                req.get("capability_version")
                or ninfo.get("capability")
                or (req.get("capability_id", "") + "@" + str(req.get("version", ""))).strip("@")
            )
            for idx, edge in enumerate(raw_edges):
                if not isinstance(edge, dict):
                    continue
                item = _normalize_input_edge(edge, idx)
                if item is None:
                    continue
                normalized.append(item)
                consumer_entry = {
                    "node_id": nid,
                    "job_id": ninfo.get("job_id"),
                    "capability": cap or None,
                    "role": item["role"],
                    "origin": item["origin"],
                    **({"reused_from": ninfo["reused_from"]} if ninfo.get("reused_from") else {}),
                    **({"upstream_output_name": item["upstream_output_name"]} if "upstream_output_name" in item else {}),
                    **({"port_purpose": item["port_purpose"]} if "port_purpose" in item else {}),
                }
                consumers_by_ref.setdefault(item["ref"], []).append(consumer_entry)
                if "source_ref" in item:
                    consumers_by_ref.setdefault(item["source_ref"], []).append(
                        {**consumer_entry, "delivered_ref": item["ref"]}
                    )
            if normalized:
                node_edges_by_node[nid] = normalized

    manifests_by_job: dict[str, tuple[dict[str, Any], dict[str, Any]]] = {}
    if _has_table(conn, "p0_execution_manifests"):
        for row in conn.execute(
            """SELECT m.job_id, m.admission_json, m.completion_json
               FROM p0_execution_manifests m
               JOIN jobs j ON j.job_id=m.job_id
               WHERE j.run_id=?""",
            (run_id,),
        ):
            jid = row["job_id"]
            if jid not in jobs_by_id:
                continue
            adm = _loads(row["admission_json"], {})
            comp = _loads(row["completion_json"], {}) if jobs_by_id[jid]["settled"] else {}
            manifests_by_job[jid] = (adm, comp)
            if jobs_by_id[jid].get("node_id") is None:
                for inp in adm.get("inputs") or ():
                    if isinstance(inp, dict) and inp.get("artifact_ref"):
                        consumers_by_ref.setdefault(inp["artifact_ref"], []).append({
                            "node_id": None,
                            "job_id": jid,
                            "capability": adm.get("capability_version"),
                            "role": inp.get("role"),
                            "origin": "explicit",
                        })

    transforms_by_ref: dict[str, tuple[dict[str, Any], list[dict[str, Any]]]] = {}
    if _has_table(conn, "events"):
        ev_sql = (
            "SELECT subject_id, payload_json FROM events WHERE run_id=? AND kind='v625.transform.completed'"
            + (" AND event_id<=?" if as_of_seq is not None else "")
            + " ORDER BY event_id ASC"
        )
        ev_params = (run_id, int(as_of_seq)) if as_of_seq is not None else (run_id,)
        for erow in conn.execute(ev_sql, ev_params):
            pl = _loads(erow["payload_json"], {})
            tref = str(pl.get("artifact_ref") or erow["subject_id"] or "") if isinstance(pl, dict) else ""
            if not tref:
                continue
            prod = {
                "kind": "derived_transform",
                **{k: pl[k] for k in ("transform_id", "scope", "script_sha256", "output_filename", "reuse_code_from", "draft_ref", "draft_sha256") if pl.get(k) is not None},
            }
            parents = [p for p in (pl.get("parent_artifact_refs") or ()) if isinstance(p, str) and p]
            roles_by_idx: dict[int, list[str]] = {}
            if isinstance(pl.get("input_roles"), dict):
                for rname, meta in pl["input_roles"].items():
                    if isinstance(meta, dict) and isinstance(meta.get("index"), int):
                        roles_by_idx.setdefault(meta["index"], []).append(str(rname))
            t_edges: list[dict[str, Any]] = []
            for idx, pref in enumerate(parents):
                for role in roles_by_idx.get(idx) or [None]:
                    t_edges.append({"role": role, "ref": pref, "seq": idx, "origin": "derived_transform"})
                    consumers_by_ref.setdefault(pref, []).append({
                        "kind": "derived_transform",
                        "transform_id": pl.get("transform_id"),
                        "artifact_ref": tref,
                        "scope": pl.get("scope"),
                        "role": role,
                        "origin": "derived_transform",
                    })
            transforms_by_ref[tref] = (prod, t_edges)

    return jobs_by_id, verif_by_job, node_edges_by_node, consumers_by_ref, manifests_by_job, transforms_by_ref


def _build_envelope(
    row: sqlite3.Row,
    siblings_by_sha: dict[str, list[str]],
    lineage: tuple[Any, ...],
) -> ObjectEnvelope:
    jobs_by_id, verif_by_job, node_edges_by_node, consumers_by_ref, manifests_by_job, transforms_by_ref = lineage
    ref = row["artifact_ref"]
    sha = row["sha256"]
    siblings = tuple(sorted(r for r in siblings_by_sha.get(sha, ()) if r != ref))
    provenance = _loads(row["provenance_json"], {})
    if not isinstance(provenance, dict):
        provenance = {}

    job_id = row["job_id"]
    producer: dict[str, Any] | None = None
    reused_by: tuple[str, ...] = ()
    input_edges: list[dict[str, Any]] = []
    verification: dict[str, Any] | None = None

    if job_id and job_id in jobs_by_id:
        jinfo = jobs_by_id[job_id]
        adm, _comp = manifests_by_job.get(job_id, ({}, {}))
        output_name = provenance.get("output_name")
        nature = None
        if output_name and isinstance(adm.get("output_declarations"), list):
            for decl in adm["output_declarations"]:
                if isinstance(decl, dict) and (
                    decl.get("name") == output_name
                    or (isinstance(output_name, str) and output_name.startswith(str(decl.get("name") or "") + "/"))
                ):
                    nature = decl.get("nature")
                    break
        phys_node_id = jinfo.get("node_id")
        producer = {
            "job_id": job_id,
            "node_id": phys_node_id,
            "capability": jinfo.get("capability") or provenance.get("capability_version"),
            "job_status": jinfo.get("status"),
            "output_name": output_name,
            **({"nature": nature} if nature is not None else {}),
        }
        reused_by = tuple(jinfo.get("reused_by_nodes") or ())
        if phys_node_id and phys_node_id in node_edges_by_node:
            input_edges = list(node_edges_by_node[phys_node_id])
        elif isinstance(adm.get("inputs"), list):
            input_edges = [
                {
                    "role": inp.get("role"),
                    "ref": inp["artifact_ref"],
                    "seq": idx,
                    "origin": "explicit",
                }
                for idx, inp in enumerate(adm["inputs"])
                if isinstance(inp, dict) and inp.get("artifact_ref")
            ]
        verification = verif_by_job.get(job_id)
    elif ref in transforms_by_ref:
        tprod, tedges = transforms_by_ref[ref]
        producer, input_edges = dict(tprod), list(tedges)

    from ..capabilities import contract as capability_contract
    raw_ot = provenance.get("object_type")
    object_type = raw_ot if isinstance(raw_ot, str) and capability_contract.OBJECT_TYPE_RE.fullmatch(raw_ot) else None

    return ObjectEnvelope(
        object_id=ref,
        run_id=row["run_id"],
        kind=row["kind"],
        sha256=sha,
        bytes=int(row["bytes"]),
        media_type=row["media_type"],
        namespace=row["namespace"],
        rel_path=row["rel_path"],
        origin=row["origin"],
        put_by=row["put_by"],
        published=bool(row["published"]),
        created_at=row["created_at"],
        same_content_siblings=siblings,
        producer=producer,
        reused_by_nodes=reused_by,
        input_edges=tuple(input_edges),
        consumers=tuple(consumers_by_ref.get(ref, ())),
        verification=verification,
        provenance=provenance,
        object_type=object_type,
    )


def project_run_objects(
    conn: sqlite3.Connection,
    run_id: str,
    *,
    kind: str | None = None,
    as_of_seq: int | None = None,
) -> list[ObjectEnvelope]:
    """Project all artifacts of a Run at `as_of_seq` as distinct ObjectEnvelopes (same sha256 != same instance)."""
    allowed = _published_refs_at(conn, run_id, as_of_seq) if as_of_seq is not None else None
    rows = conn.execute(
        "SELECT * FROM artifacts WHERE run_id=? ORDER BY rowid ASC",
        (run_id,),
    ).fetchall()
    visible_rows = [
        r for r in rows
        if (allowed is None or r["artifact_ref"] in allowed)
    ]
    siblings_by_sha: dict[str, list[str]] = {}
    for r in visible_rows:
        siblings_by_sha.setdefault(r["sha256"], []).append(r["artifact_ref"])
    lineage = _run_lineage_index(conn, run_id, as_of_seq=as_of_seq)
    result = []
    for r in visible_rows:
        if kind is not None and r["kind"] != kind:
            continue
        result.append(_build_envelope(r, siblings_by_sha, lineage))
    return result


def project_object(
    conn: sqlite3.Connection,
    run_id: str,
    artifact_ref: str,
    *,
    as_of_seq: int | None = None,
) -> ObjectEnvelope:
    """Project one exact artifact instance as an ObjectEnvelope at `as_of_seq`."""
    for env in project_run_objects(conn, run_id, as_of_seq=as_of_seq):
        if env.object_id == artifact_ref:
            return env
    raise ArtifactNotFound(f"Artifact {artifact_ref!r} not found in run {run_id!r}")


def branch_statuses_at(conn: sqlite3.Connection, run_id: str, as_of_seq: int | None) -> dict[str, str]:
    """Single O(1)-SQL batch reader for branch lifecycle state at inclusive cursor as_of_seq."""
    if as_of_seq is None:
        return {}
    return {
        ev["subject_id"]: str(ev["new_state"] or ("STOPPED" if ev["kind"] == "v6.branch.stopped" else "STOPPING"))
        for ev in conn.execute(
            "SELECT subject_id, kind, new_state FROM events WHERE run_id=? AND event_id<=? "
            "AND kind IN ('v6.branch.stop_requested','v6.branch.stopping','v6.branch.stopped') ORDER BY event_id ASC",
            (run_id, int(as_of_seq)))
        if ev["subject_id"]
    }


def _hypothesis_doc_authorized(
    conn: sqlite3.Connection, run_id: str, doc: Any, proposal_id: str | None,
    visible_refs: set[str] | frozenset[str] | None, *, scope: str | None = None,
) -> bool:
    if visible_refs is None:
        return True
    if isinstance(proposal_id, str) and proposal_id in visible_refs:
        return True
    if not isinstance(doc, Mapping):
        return False
    if any(isinstance(doc.get(k), str) and doc[k] in visible_refs for k in ("claim_revision_id", "claim_ref", "decision_ref", "decision_id")):
        return True
    ev_refs = doc.get("evidence_refs") or doc.get("source_refs")
    if isinstance(ev_refs, (list, tuple)) and ev_refs and all(isinstance(r, str) and r in visible_refs for r in ev_refs):
        return True
    if scope == "run" and doc.get("schema") == "gx.v6.branch_hypothesis/1" and isinstance(proposal_id, str):
        row = conn.execute("SELECT t.scope FROM v6_decisions d JOIN v6_decision_tasks t USING(run_id,task_id) WHERE d.run_id=? AND d.decision_ref=?", (run_id, proposal_id)).fetchone()
        return bool(row and row["scope"] == "run")
    return False


def _summary_only_hypothesis_doc(doc: Any) -> dict[str, Any]:
    out = {k: doc[k] for k in ("schema", "hypothesis_id", "revision", "statement", "hypothesis", "status", "stage", "scope") if isinstance(doc, Mapping) and k in doc}
    out["summary_only"] = True
    return out


def check_hypothesis_revision_visibility(
    conn: sqlite3.Connection, run_id: str, hid: str, rev: int, *,
    as_of_seq: int | None = None, visible_refs: set[str] | frozenset[str] | None = None, scope: str | None = None,
) -> tuple[str, dict[str, Any] | None]:
    """Single canonical cursor + seat visibility predicate shared by adoption and projection."""
    row = conn.execute(
        "SELECT r.document_json, r.proposal_id, MIN(e.event_id) AS first_ev "
        "FROM hypotheses h JOIN hypothesis_revisions r ON r.hypothesis_id=h.hypothesis_id "
        "LEFT JOIN events e ON e.run_id=h.run_id AND e.subject_id=h.hypothesis_id AND e.new_revision=r.revision "
        "WHERE h.run_id=? AND h.hypothesis_id=? AND r.revision=? GROUP BY h.hypothesis_id, r.revision",
        (run_id, hid, int(rev))).fetchone()
    if row is None:
        return "unknown", None
    doc = _loads(row["document_json"], {})
    if as_of_seq is not None:
        first_ev = row["first_ev"]
        if first_ev is None and row["proposal_id"] and _has_table(conn, "v6_decisions"):
            drow = conn.execute("SELECT json_extract(receipt_json,'$.event_id') FROM v6_decisions WHERE run_id=? AND decision_ref=?", (run_id, row["proposal_id"])).fetchone()
            first_ev = drow[0] if drow and drow[0] is not None else None
        if first_ev is None or int(first_ev) > int(as_of_seq):
            return "not_visible_at_cursor", None
    return ("ok" if _hypothesis_doc_authorized(conn, run_id, doc, row["proposal_id"], visible_refs, scope=scope) else "scope_denied"), (doc if isinstance(doc, dict) else {})


def project_claim_overview(brief: Mapping[str, Any]) -> tuple[dict[str, Any] | None, list[tuple[dict[str, Any], Mapping[str, Any]]]]:
    """Index frozen claim registrations without deriving a joint verdict or new citations."""
    from . import harness_policy
    if brief.get("scope") != "run" or brief.get("harness_policy") != harness_policy.VERSION:
        return None, []
    rows: list[tuple[dict[str, Any], Mapping[str, Any]]] = []
    for claim in brief.get("claims", ()):
        mat = claim.get("maturity") or {}
        pred = (mat.get("registration") or {}).get("prediction")
        if not pred:
            continue
        row = {"claim_revision_id": claim["claim_revision_id"], "metric_id": (pred.get("method") or {}).get("metric_id") or pred["observable"],
               "direction": mat["direction"], "stage": mat["stage"],
               **({"preexisting_result": True} if mat.get("preexisting_result") else {}),
               **({"disputed": True} if mat.get("disputed_extractions") else {}),
               **({"decision_scope": claim["decision_scope"]} if claim.get("decision_scope") else {})}
        if pred.get("external_endpoint"):
            from .report_view import external_qualifiers
            row["external_endpoint"] = external_qualifiers(pred)
            if pred.get("measurement_schema"):
                row["measurement_schema"] = pred["measurement_schema"]
        rows.append((row, claim))
    if not rows:
        return None, []
    prio = {"opposed": 0, "mixed": 1, "undetermined": 2, "supported": 3}
    rows.sort(key=lambda pair: (prio.get(pair[0]["direction"], 2), pair[0]["metric_id"], pair[0]["claim_revision_id"]))
    return {"total": len(brief["claims"]), "registered": len(rows), "shown": 0, "directions": Counter(r["direction"] for r, _ in rows),
            "with_gaps": sum(bool(c["maturity"].get("gaps")) for _, c in rows),
            "without_result": sum(not c["maturity"].get("results") for _, c in rows), "checks": []}, rows


def _auto_filled_branch_fields_map(
    conn: sqlite3.Connection,
    run_id: str,
    decision_refs: set[str],
) -> dict[str, list[str]]:
    """Read non-op system auto-filled open_branch field provenance from v6_decisions receipts (O(1) SQL)."""
    out: dict[str, list[str]] = {}
    if not decision_refs or not _has_table(conn, "v6_decisions"):
        return out
    rows = conn.execute(
        "SELECT json_extract(receipt_json, '$.auto_filled_branch_fields') AS af "
        "FROM v6_decisions WHERE run_id=? AND decision_ref IN (SELECT value FROM json_each(?))",
        (run_id, json.dumps(sorted(decision_refs))),
    ).fetchall()
    for row in rows:
        af = _loads(row["af"], None)
        if not isinstance(af, dict):
            continue
        for bid, meta in af.items():
            if isinstance(meta, dict) and isinstance(meta.get("fields"), list):
                out[str(bid)] = [str(f) for f in meta["fields"] if isinstance(f, str)]
            elif isinstance(meta, list):
                out[str(bid)] = [str(f) for f in meta if isinstance(f, str)]
    return out


def project_hypotheses(
    conn: sqlite3.Connection, run_id: str, *, as_of_seq: int | None = None,
    visible_refs: set[str] | frozenset[str] | None = None, include_shared_branches: bool = False,
    run_facts: RunFactPack | None = None,
) -> dict[str, Any]:
    """Single canonical O(1)-SQL cursor-exact hypothesis view over existing tables (zero new tables)."""
    allowed_decisions = _allowed_decisions_at(conn, run_id, as_of_seq) if as_of_seq is not None else None
    if run_facts is not None and run_facts.run_id == run_id and run_facts.as_of_seq == as_of_seq:
        nodes_by_id = run_facts.nodes_by_id
    else:
        job_first_event: dict[str, int] | None = None
        if as_of_seq is not None and _has_table(conn, "events"):
            job_first_event = {}
            for erow in conn.execute(
                """SELECT event_id, subject_id FROM events
                   WHERE run_id=? AND subject_kind='job' AND event_id<=?
                   ORDER BY event_id ASC""",
                (run_id, int(as_of_seq)),
            ):
                jid = erow["subject_id"]
                if jid and jid not in job_first_event:
                    job_first_event[jid] = int(erow["event_id"])
        nodes_by_id = _node_states_at(conn, run_id, as_of_seq=as_of_seq, job_first_event=job_first_event)
    nodes_by_branch: dict[str, list[dict[str, Any]]] = {}
    for nid, ninfo in nodes_by_id.items():
        spec = ninfo.get("spec") or {}
        nodes_by_branch.setdefault(ninfo["branch_id"], []).append({
            "node_id": nid, "capability": ninfo.get("capability"), "status": ninfo["status"],
            "job_id": ninfo.get("job_id"), "result_ref": ninfo.get("result_ref"),
            **({"reused_from": ninfo["reused_from"]} if ninfo.get("reused_from") else {}),
            "question": spec.get("question"), "depends_on": list(spec.get("depends_on") or ()),
            **({"evidence_gate": spec["evidence_gate"]} if isinstance(spec.get("evidence_gate"), dict) else {}),
        })
    bstatus_map = branch_statuses_at(conn, run_id, as_of_seq)
    _vis = lambda ref: True if visible_refs is None else (isinstance(ref, str) and ref in visible_refs)
    pinned_hyp_revs: set[tuple[str, int]] = set()
    branches: list[dict[str, Any]] = []
    if _has_table(conn, "v6_branches"):
        brows = conn.execute(
            "SELECT branch_id, decision_ref, spec_json, status, stop_decision_ref FROM v6_branches WHERE run_id=? ORDER BY rowid ASC",
            (run_id,),
        ).fetchall()
        dec_refs = {str(r["decision_ref"]) for r in brows if r["decision_ref"] and (allowed_decisions is None or r["decision_ref"] in allowed_decisions)}
        auto_filled_by_branch = _auto_filled_branch_fields_map(conn, run_id, dec_refs)
        for brow in brows:
            if allowed_decisions is not None and brow["decision_ref"] not in allowed_decisions:
                continue
            spec, bnodes = _loads(brow["spec_json"], {}), nodes_by_branch.get(brow["branch_id"], [])
            bstatus = bstatus_map.get(brow["branch_id"], "OPEN") if as_of_seq is not None else brow["status"]
            shared_open = include_shared_branches and not spec.get("module_instance_id") and bstatus == "OPEN"
            if visible_refs is not None and not (_vis(brow["decision_ref"]) or any(_vis(n.get("result_ref")) for n in bnodes) or shared_open):
                continue
            hrefs = _extract_branch_hypothesis_refs(spec)
            pinned_hyp_revs.update((h["hypothesis_id"], h["revision"]) for h in hrefs)
            stop_ref = (brow["stop_decision_ref"] if brow["stop_decision_ref"] in (allowed_decisions or ()) else None) if as_of_seq is not None else brow["stop_decision_ref"]
            hide_nodes = shared_open and not _vis(brow["decision_ref"])
            auto_fields = auto_filled_by_branch.get(brow["branch_id"], [])
            hyp_origin = "system_default" if ("hypothesis" in auto_fields and not hrefs) else None
            branches.append({
                "branch_id": brow["branch_id"], "status": bstatus, "decision_ref": brow["decision_ref"], "stop_decision_ref": stop_ref,
                "hypothesis": spec.get("hypothesis") or spec.get("question") or spec.get("rationale") or "",
                **({"hypothesis_origin": hyp_origin} if hyp_origin else {}),
                **({"auto_filled_fields": auto_fields} if auto_fields else {}),
                **({"hypothesis_refs": hrefs} if hrefs else {}), "module_instance_id": spec.get("module_instance_id"),
                "node_count": 0 if hide_nodes else len(bnodes), "nodes": [] if hide_nodes else bnodes,
                "evidence_gates": [] if hide_nodes else [{"node_id": n["node_id"], **n["evidence_gate"]} for n in bnodes if isinstance(n.get("evidence_gate"), dict)],
            })
    claims: list[dict[str, Any]] = []
    for erow in conn.execute("SELECT event_id, subject_id, payload_json FROM events WHERE run_id=? AND kind='v6.claim.adopted' AND (? IS NULL OR event_id<=?) ORDER BY event_id ASC", (run_id, as_of_seq, as_of_seq)):
        payload = _loads(erow["payload_json"], {})
        if not isinstance(payload, dict):
            continue
        ev_refs, cref = list(payload.get("evidence_refs") or ()), payload.get("claim_ref") or payload.get("claim_revision_id")
        if visible_refs is not None and not (_vis(cref) or _vis(payload.get("decision_ref")) or (ev_refs and all(_vis(r) for r in ev_refs))):
            continue
        claims.append({"event_id": erow["event_id"], "claim_ref": cref or erow["subject_id"], "claim_id": payload.get("claim_id") or erow["subject_id"],
                       "level": payload.get("level"), "statement": payload.get("statement") or payload.get("claim"), "evidence_refs": ev_refs, "decision_ref": payload.get("decision_ref")})
    structured, pinned_revisions = [], []
    if _has_table(conn, "hypotheses") and _has_table(conn, "hypothesis_revisions"):
        rev_rows = conn.execute(
            ("SELECT h.hypothesis_id, h.head_revision, h.created_by, h.created_at, r.revision, r.parent_revision, r.document_json, r.sha256, r.proposal_id, NULL AS rev_event_id "
             "FROM hypotheses h JOIN hypothesis_revisions r ON r.hypothesis_id=h.hypothesis_id WHERE h.run_id=? ORDER BY h.rowid ASC, r.revision DESC")
            if as_of_seq is None else
            ("SELECT h.hypothesis_id, h.head_revision, h.created_by, h.created_at, r.revision, r.parent_revision, r.document_json, r.sha256, r.proposal_id, MAX(e.event_id) AS rev_event_id "
             "FROM hypotheses h JOIN hypothesis_revisions r ON r.hypothesis_id=h.hypothesis_id "
             "JOIN events e ON e.run_id=h.run_id AND e.subject_id=h.hypothesis_id AND e.new_revision=r.revision AND e.event_id<=? "
             "WHERE h.run_id=? GROUP BY h.hypothesis_id, r.revision ORDER BY h.rowid ASC, r.revision DESC"),
            (run_id,) if as_of_seq is None else (int(as_of_seq), run_id)).fetchall()
        seen_h, seen_pinned = set(), set()
        for hrow in rev_rows:
            hid, rev, doc = hrow["hypothesis_id"], int(hrow["revision"]), _loads(hrow["document_json"], {})
            authorized = _hypothesis_doc_authorized(conn, run_id, doc, hrow["proposal_id"], visible_refs)
            if not authorized and (hid, rev) not in pinned_hyp_revs:
                continue
            base = {"hypothesis_id": hid, "head_revision": rev, "parent_revision": hrow["parent_revision"], "sha256": hrow["sha256"],
                    "created_by": hrow["created_by"], "created_at": hrow["created_at"],
                    **({"event_id": hrow["rev_event_id"]} if hrow["rev_event_id"] is not None else {})}
            if (hid, rev) in pinned_hyp_revs and (hid, rev) not in seen_pinned:
                seen_pinned.add((hid, rev))
                pinned_revisions.append({**base, **({"summary_only": True, "document": _summary_only_hypothesis_doc(doc)} if not authorized else {"document": doc})})
            if authorized and hid not in seen_h:
                seen_h.add(hid)
                structured.append({**base, "document": doc})
    return {"schema": HYPOTHESIS_PROJECTION_SCHEMA, "run_id": run_id, "as_of_seq": as_of_seq, "branches": branches,
            "adopted_claims": claims, "structured_hypotheses": structured, **({"pinned_revisions": pinned_revisions} if pinned_revisions else {})}


def parse_hypothesis_ref(raw: Any, *, field: str = "hypothesis_ref") -> tuple[str, int]:
    """Parse 'hid@rev' or {'hypothesis_id': str, 'revision': int} into (hid, rev)."""
    if isinstance(raw, str):
        hid, sep, rev_s = raw.strip().rpartition("@")
        if sep and hid.strip() and rev_s.isdigit() and int(rev_s) >= 1:
            return hid.strip(), int(rev_s)
    elif isinstance(raw, dict):
        hid, rev = raw.get("hypothesis_id"), raw.get("revision")
        if not (set(raw) - {"hypothesis_id", "revision"}) and isinstance(hid, str) and hid.strip() and type(rev) is int and rev >= 1:
            return hid.strip(), rev
    raise SchemaInvalid(
        "Hypothesis reference must be '<hypothesis_id>@<revision>' or {'hypothesis_id', 'revision'}",
        details={"field": field, "reason": "invalid_hypothesis_ref"},
    )


def _branch_spec(br: Mapping[str, Any]) -> Mapping[str, Any]:
    spec = br.get("spec")
    return spec if isinstance(spec, Mapping) else br


def _extract_branch_hypothesis_refs(br: Mapping[str, Any]) -> list[dict[str, Any]]:
    refs, seen = [], set()
    sources = (br, _branch_spec(br)) if isinstance(br.get("spec"), Mapping) else (br,)
    for src in sources:
        for item in ([src["hypothesis_ref"]] if src.get("hypothesis_ref") is not None else []) + list(src.get("hypothesis_refs") or ()):
            try:
                hid, rev = parse_hypothesis_ref(item)
            except Exception:
                continue
            if (hid, rev) not in seen:
                seen.add((hid, rev))
                refs.append({"hypothesis_id": hid, "revision": rev})
    return refs


def _is_adverse_hypothesis(item: Mapping[str, Any], affected: set[str]) -> bool:
    st = str(item.get("status") or "").upper()
    dr = str(item.get("direction") or "").lower()
    if (
        item.get("id") in affected
        or item.get("hypothesis_ref") in affected
        or item.get("branch_id") in affected
        or any(b in affected for b in (item.get("branch_ids") or ()))
        or st in {"REFUTED", "CONTRADICTED", "COUNTEREVIDENCE", "DISPROVED"}
        or dr in {"contradicts", "refutes", "adverse", "opposed"}
    ):
        return True
    for hr in item.get("hypothesis_refs") or ():
        if isinstance(hr, Mapping) and hr.get("hypothesis_id") and type(hr.get("revision")) is int:
            if f"{hr['hypothesis_id']}@{hr['revision']}" in affected:
                return True
        elif isinstance(hr, str) and hr in affected:
            return True
    return False


def _is_open_competing_hypothesis(item: Mapping[str, Any]) -> bool:
    st = str(item.get("status") or "").upper()
    bst = str(item.get("branch_status") or "").upper()
    if item.get("kind") in {"hypothesis", "branch_hypothesis"}:
        return st not in {"STOPPED", "CLOSED", "CANCELLED", "WITHDRAWN"} and bst not in {"STOPPED", "CLOSED", "CANCELLED"}
    return bool(item.get("branch_id") or item.get("branch_ids") or item.get("has_branch_binding")) and bst not in {"STOPPED", "CLOSED", "CANCELLED"}


def rank_hypothesis_section(
    entries: Iterable[Mapping[str, Any]],
    *,
    priority_ids: Iterable[str] = (),
    max_hypotheses: int | None = 8,
    intents: Iterable[Mapping[str, Any]] = (),
    max_intents: int | None = 8,
) -> dict[str, Any]:
    """Single shared rank + truncate + 2-tier trace step for full brief, delta, and pinned handoff."""
    affected = {str(x) for x in (priority_ids or ()) if isinstance(x, str) and x}
    items = [dict(item) for item in entries if isinstance(item, Mapping)]

    def _key(pair: tuple[int, dict[str, Any]]) -> tuple[int, int]:
        idx, item = pair
        if _is_adverse_hypothesis(item, affected):
            tier = 0
        elif _is_open_competing_hypothesis(item):
            tier = 1
        else:
            tier = 2
        return (tier, idx)

    ordered = [item for _, item in sorted(enumerate(items), key=_key)]
    for item in ordered:
        item.pop("has_branch_binding", None)
    kept_hyp = ordered if max_hypotheses is None else ordered[:max_hypotheses]
    omitted_hyp = [] if max_hypotheses is None else ordered[max_hypotheses:]

    intent_list = [dict(it) for it in intents if isinstance(it, Mapping)]
    kept_intents = intent_list if max_intents is None else intent_list[:max_intents]
    omitted_intents_count = max(0, len(intent_list) - len(kept_intents))
    out: dict[str, Any] = {"active_hypotheses": kept_hyp, "active_intents": kept_intents}
    if omitted_hyp:
        out["omitted_hypotheses_count"] = len(omitted_hyp)
        adverse_omitted = [h["id"] for h in omitted_hyp if _is_adverse_hypothesis(h, affected) and h.get("id")]
        if adverse_omitted:
            out["omitted_counterevidence_hypothesis_ids"] = adverse_omitted[:8]
    if omitted_intents_count:
        out["omitted_intents_count"] = omitted_intents_count
    return out


def _excerpt_text(text: Any, limit: int = 140) -> str:
    s = " ".join(str(text or "").split())
    return s if len(s) <= limit else s[: max(0, limit - 1)].rstrip() + "…"


def project_hypothesis_brief_section(
    conn: sqlite3.Connection | None, run_id: str | None, *, as_of_seq: int | None = None,
    visible_refs: set[str] | frozenset[str] | None = None, brief: Mapping[str, Any] | None = None,
    include_shared_branches: bool = False, max_hypotheses: int | None = 8, max_intents: int | None = 8,
    priority_ids: Iterable[str] = (),
) -> dict[str, Any]:
    """Single canonical projection separating competing hypotheses from ordinary research_intents.

    Enforces the universal bounded-slot order:
      1) Filter by visibility and merge claim/hypothesis/branch facts by (hypothesis_id, revision);
      2) Prioritize counterevidence/affected items and open competing explanations ahead of routine claims;
      3) Truncate to max_hypotheses / max_intents and record visible omitted counts (and bounded IDs for adverse items).
    """
    entries: list[dict[str, Any]] = []
    by_hid: dict[str, int] = {}
    by_rev: dict[tuple[str, int], int] = {}
    covered_branches: set[str] = set()
    brief_map = brief if isinstance(brief, Mapping) else {}
    affected: set[str] = set()
    for x in (priority_ids or ()):
        if not isinstance(x, str) or not x.strip():
            continue
        sx = x.strip()
        try:
            hid, rev = parse_hypothesis_ref(sx)
            affected.add(f"{hid}@{rev}")
        except Exception:
            affected.add(sx)
    # Only extract structured hypothesis/branch links from counterevidence — NEVER free-text affected_object!
    for ce in brief_map.get("substantive_counterevidence") or ():
        if not isinstance(ce, Mapping):
            continue
        for raw_hr in (
            ([ce["hypothesis_ref"]] if ce.get("hypothesis_ref") is not None else [])
            + list(ce.get("hypothesis_refs") or ())
        ):
            try:
                hid, rev = parse_hypothesis_ref(raw_hr)
                affected.add(f"{hid}@{rev}")
            except Exception:
                pass
        if isinstance(ce.get("branch_id"), str) and ce["branch_id"].strip():
            affected.add(ce["branch_id"].strip())

    def _upsert(hid: str, status: str, excerpt: str, *, rk: tuple[str, int] | None = None, **extra: Any) -> None:
        if not excerpt or not str(excerpt).strip():
            return
        idx = by_rev.get(rk) if rk is not None else None
        if idx is None and hid:
            idx = by_hid.get(hid)
        clean_extra = {k: v for k, v in extra.items() if v not in (None, [], {})}
        if rk is not None:
            clean_extra.setdefault("hypothesis_ref", f"{rk[0]}@{rk[1]}")
        if idx is not None:
            existing = entries[idx]
            for k, v in clean_extra.items():
                if k == "kind":
                    # Preserve structured/branch hypothesis link when merging claim + branch revision.
                    if existing.get("kind") == "claim" and v in {"hypothesis", "branch_hypothesis"}:
                        existing["has_branch_binding"] = True
                elif k not in existing:
                    existing[k] = v
            if hid and hid not in by_hid:
                by_hid[hid] = idx
            if rk is not None and rk not in by_rev:
                by_rev[rk] = idx
            return
        row = {"id": hid, "status": status, "excerpt": _excerpt_text(excerpt, 140), **clean_extra}
        pos = len(entries)
        entries.append(row)
        if hid:
            by_hid[hid] = pos
        if rk is not None:
            by_rev[rk] = pos

    for claim in brief_map.get("claims", ()):
        if not isinstance(claim, Mapping):
            continue
        mat = claim.get("maturity") if isinstance(claim.get("maturity"), Mapping) else {}
        pred = (mat.get("registration") or {}).get("prediction") if isinstance(mat.get("registration"), Mapping) else None
        cid, crev = claim.get("hypothesis_id"), claim.get("revision")
        if (not isinstance(cid, str) or type(crev) is not int) and isinstance(claim.get("hypothesis_ref"), str):
            try:
                cid, crev = parse_hypothesis_ref(claim["hypothesis_ref"])
            except Exception:
                cid, crev = None, None
        rk = (str(cid), int(crev)) if isinstance(cid, str) and type(crev) is int else None
        _upsert(
            str(claim.get("claim_revision_id") or claim.get("claim_ref") or cid or ""),
            str(mat.get("stage") or claim.get("level") or "active"),
            str(claim.get("statement") or ""),
            rk=rk,
            kind="claim",
            direction=mat.get("direction"),
            observable=(pred.get("observable") if isinstance(pred, Mapping) else None),
        )

    if conn is not None and run_id:
        proj = project_hypotheses(
            conn, run_id, as_of_seq=as_of_seq, visible_refs=visible_refs,
            include_shared_branches=include_shared_branches,
        )
        br_by_rev: dict[tuple[str, int], list[dict[str, Any]]] = {}
        for br in proj.get("branches", ()):
            for href in br.get("hypothesis_refs") or ():
                br_by_rev.setdefault((href["hypothesis_id"], int(href["revision"])), []).append(br)
        for sh in [*proj.get("structured_hypotheses", ()), *proj.get("pinned_revisions", ())]:
            rk = (str(sh["hypothesis_id"]), int(sh["head_revision"]))
            doc = sh.get("document") if isinstance(sh.get("document"), Mapping) else {}
            stmt = doc.get("statement") or doc.get("hypothesis") or ""
            if not (isinstance(stmt, str) and stmt.strip()):
                continue
            pinned_by = br_by_rev.get(rk, ())
            covered_branches.update(str(b["branch_id"]) for b in pinned_by if b.get("branch_id"))
            bstat = pinned_by[0].get("status") if pinned_by else None
            is_br = doc.get("schema") == "gx.v6.branch_hypothesis/1"
            _upsert(
                f"{rk[0]}@{rk[1]}",
                str(bstat) if (is_br and bstat) else str(doc.get("stage") or doc.get("status") or bstat or "open"),
                stmt,
                rk=rk,
                kind="branch_hypothesis" if is_br else "hypothesis",
                branch_id=(pinned_by[0].get("branch_id") if len(pinned_by) == 1 else None),
                branch_ids=([b["branch_id"] for b in pinned_by if b.get("branch_id")] if len(pinned_by) > 1 else None),
                branch_status=(bstat if not is_br else None),
            )
        for br in proj.get("branches", ()):
            bid = str(br.get("branch_id") or "")
            if br.get("hypothesis_origin") == "system_default" and not br.get("hypothesis_refs"):
                if bid:
                    covered_branches.add(bid)
                continue
            if bid not in covered_branches and isinstance(br.get("hypothesis"), str) and br["hypothesis"].strip():
                _upsert(
                    bid,
                    str(br.get("status") or "OPEN"),
                    br["hypothesis"],
                    kind="branch_hypothesis",
                    hypothesis_refs=br.get("hypothesis_refs"),
                )

    for br in brief_map.get("branches", ()):
        if not isinstance(br, Mapping) or (bid := str(br.get("branch_id") or br.get("branch") or "")) in covered_branches:
            continue
        spec = _branch_spec(br)
        hrefs = _extract_branch_hypothesis_refs(br)
        origin = br.get("hypothesis_origin") or spec.get("hypothesis_origin")
        if origin == "system_default" and not hrefs:
            continue
        hyp_text = br.get("hypothesis") if isinstance(br.get("hypothesis"), str) and br["hypothesis"].strip() else spec.get("hypothesis")
        if (not hrefs or not all((h["hypothesis_id"], int(h["revision"])) in by_rev for h in hrefs)) and isinstance(hyp_text, str) and hyp_text.strip():
            _upsert(
                bid,
                str(br.get("status") or "OPEN"),
                hyp_text,
                kind="branch_hypothesis",
                branch_id=bid or None,
                hypothesis_refs=hrefs,
            )

    # When custody conn is provided, validate cursor-visible versioned hypothesis refs in `affected`
    # so uncreated/future hypothesis refs never leak priority, and resolve versioned refs to merged IDs.
    if conn is not None and run_id:
        valid_revs = set(by_rev.keys())
        filtered_affected: set[str] = set()
        for tok in affected:
            if "@" in tok:
                try:
                    hid, rev = parse_hypothesis_ref(tok)
                except Exception:
                    filtered_affected.add(tok)
                    continue
                if (hid, rev) in valid_revs:
                    filtered_affected.add(f"{hid}@{rev}")
                    pos = by_rev[(hid, rev)]
                    if entries[pos].get("id"):
                        filtered_affected.add(str(entries[pos]["id"]))
            else:
                filtered_affected.add(tok)
        affected = filtered_affected
    else:
        for tok in list(affected):
            if "@" in tok:
                try:
                    hid, rev = parse_hypothesis_ref(tok)
                except Exception:
                    continue
                if (hid, rev) in by_rev and entries[by_rev[(hid, rev)]].get("id"):
                    affected.add(str(entries[by_rev[(hid, rev)]]["id"]))

    all_intents, seen_intents = [], set()
    for route in brief_map.get("research_intents", ()):
        if isinstance(route, Mapping) and not ((rid_i := str(route.get("intent") or route.get("route_intent") or "")) and rid_i in seen_intents):
            if rid_i:
                seen_intents.add(rid_i)
            all_intents.append({
                "id": rid_i,
                "status": route.get("binding_state") or route.get("phase") or "open",
                "excerpt": _excerpt_text(route.get("question") or "", 140),
            })
    return rank_hypothesis_section(
        entries, priority_ids=affected, max_hypotheses=max_hypotheses,
        intents=all_intents, max_intents=max_intents,
    )


def project_hypotheses_for_export(
    conn: sqlite3.Connection,
    run_id: str,
    *,
    as_of_seq: int | None = None,
    run_facts: RunFactPack | None = None,
) -> list[dict[str, Any]]:
    """Read-only export projection of registered hypotheses, factual links, and directional assessments.

    Preserves immutable revision status (`PROPOSED` etc.), branch execution/verification counts,
    contextual decision co-citations (`decision_context_refs`), direct targeted counterevidence
    (`targeted_counterevidence_refs`), and directional assessments (`directional_assessments`)
    strictly separately. Never upgrades decision co-citation or unoriented job verdicts into
    support or refutation.
    """
    from ..jobs import verification as _verif
    from . import module_hierarchy, v6_claims

    facts = (
        run_facts
        if (run_facts is not None and run_facts.run_id == run_id and run_facts.as_of_seq == as_of_seq)
        else load_run_fact_pack(conn, run_id, as_of_seq=as_of_seq)
    )
    proj = project_hypotheses(
        conn, run_id, as_of_seq=as_of_seq, include_shared_branches=True, run_facts=facts,
    )
    jobs_at, receipts_at, nodes_at = facts.jobs_by_id, facts.receipts_by_job, facts.nodes_by_id

    # Map branch_id -> jobs executed on that branch strictly as of cursor (reusing fact pack, no current-state bypass).
    branch_jobs: dict[str, list[str]] = {}
    for _nid, ninfo in nodes_at.items():
        bid = ninfo.get("branch_id")
        jid = ninfo.get("job_id")
        if bid and jid and str(jid) in jobs_at:
            branch_jobs.setdefault(str(bid), []).append(str(jid))

    # 1. Explicit counterevidence flags pointing directly at a specific (hypothesis_id, revision).
    flag_refs_all: set[str] = set()
    direct_ce_by_rev: dict[tuple[str, int], list[str]] = {}
    ce_sql = "SELECT event_id, subject_id, payload_json FROM events WHERE run_id=? AND kind=?"
    ce_params: list[Any] = [run_id, module_hierarchy.EVENT_COUNTEREVIDENCE_FLAGGED]
    if as_of_seq is not None:
        ce_sql += " AND event_id<=?"
        ce_params.append(int(as_of_seq))
    ce_sql += " ORDER BY event_id"
    for row in conn.execute(ce_sql, ce_params):
        p = json.loads(row["payload_json"] or "{}")
        fref = str(p.get("flag_ref") or row["subject_id"] or "")
        if not fref:
            continue
        flag_refs_all.add(fref)
        for hr in p.get("hypothesis_refs") or ():
            if isinstance(hr, Mapping) and hr.get("hypothesis_id") and type(hr.get("revision")) is int:
                direct_ce_by_rev.setdefault((str(hr["hypothesis_id"]), int(hr["revision"])), []).append(fref)

    # 2. Contextual decision co-citations (strictly background context, NEVER refutation).
    #    Op-level evidence_refs bind to that op's target; decision-level evidence_refs bind only
    #    when the decision touches a single target branch/hypothesis (never sprayed across sibling branches).
    context_flags_by_rev: dict[tuple[str, int], list[str]] = {}
    context_flags_by_branch: dict[str, list[str]] = {}
    if flag_refs_all:
        from ..artifacts import ArtifactService
        assets = ArtifactService(conn)
        for drow in conn.execute("SELECT decision_ref, receipt_json FROM v6_decisions WHERE run_id=? ORDER BY rowid", (run_id,)):
            rec = json.loads(drow["receipt_json"] or "{}")
            ev_id = rec.get("event_id")
            if as_of_seq is not None and type(ev_id) is int and ev_id > int(as_of_seq):
                continue
            try:
                dec_doc = assets.read_json(drow["decision_ref"])
            except Exception:
                continue
            top_flags = [
                str(r) for r in (dec_doc.get("evidence_refs") or ())
                if isinstance(r, str) and r in flag_refs_all
            ]
            aliases = rec.get("aliases") if isinstance(rec.get("aliases"), Mapping) else {}
            touched_branches: set[str] = set()
            touched_revs: set[tuple[str, int]] = set()
            for op in dec_doc.get("ops") or ():
                if not isinstance(op, Mapping):
                    continue
                br_raw = op.get("branch")
                br_id = aliases.get(br_raw, br_raw) if isinstance(br_raw, str) else None
                op_revs: list[tuple[str, int]] = []
                for raw_hr in (
                    ([op["hypothesis_ref"]] if op.get("hypothesis_ref") is not None else [])
                    + list(op.get("hypothesis_refs") or ())
                ):
                    try:
                        op_revs.append(parse_hypothesis_ref(raw_hr))
                    except Exception:
                        pass
                if isinstance(br_id, str) and br_id:
                    touched_branches.add(br_id)
                touched_revs.update(op_revs)
                op_flags = [
                    str(r) for r in (op.get("evidence_refs") or ())
                    if isinstance(r, str) and r in flag_refs_all
                ]
                if op_flags:
                    if isinstance(br_id, str) and br_id:
                        context_flags_by_branch.setdefault(br_id, []).extend(op_flags)
                    for rk_op in op_revs:
                        context_flags_by_rev.setdefault(rk_op, []).extend(op_flags)
            if top_flags and len(touched_branches) <= 1 and len(touched_revs) <= 1:
                for br_id in touched_branches:
                    context_flags_by_branch.setdefault(br_id, []).extend(top_flags)
                for rk_op in touched_revs:
                    context_flags_by_rev.setdefault(rk_op, []).extend(top_flags)

    # 3. Directional assessments targeting a specific (hypothesis_id, revision) with explicit
    #    direction and scope (from existing GX v6_claims / hypothesis_revisions maturity records).
    assessments_by_rev: dict[tuple[str, int], list[dict[str, Any]]] = {}
    _VALID_DIRECTIONS = frozenset({"supported", "supports", "opposed", "contradicted", "refuted", "mixed", "undetermined"})

    def _collect_directional(rk_target: tuple[str, int], claim_doc: Mapping[str, Any], *, ev_id: int | None = None) -> None:
        mat = claim_doc.get("maturity") if isinstance(claim_doc.get("maturity"), Mapping) else {}
        direction = str(mat.get("direction") or "").strip().lower()
        if direction not in _VALID_DIRECTIONS:
            return
        reg = mat.get("registration") if isinstance(mat.get("registration"), Mapping) else {}
        scope_val = claim_doc.get("scope") or claim_doc.get("decision_scope") or reg.get("prediction")
        if not scope_val:
            return
        entry = {
            "source": "v6_claim",
            "claim_revision_id": claim_doc.get("claim_revision_id") or f"{rk_target[0]}@{rk_target[1]}",
            "direction": direction,
            "stage": mat.get("stage"),
            "scope": scope_val,
            "supporting_refs": list(mat.get("supporting_refs") or ()),
            "opposing_refs": list(mat.get("opposing_refs") or ()),
            **({"event_id": ev_id} if ev_id is not None else {}),
        }
        assessments_by_rev.setdefault(rk_target, []).append(entry)

    # Also collect explicit exploratory directional relations recorded on adopted/maintained decisions <= as_of_seq.
    explicit_relation_revs: set[tuple[str, int]] = set()
    if _has_table(conn, "v6_decisions"):
        _REL_DIR_MAP = {"supports": "supported", "challenges": "opposed", "inconclusive": "undetermined"}
        for drow in conn.execute(
            "SELECT decision_ref, request_json, receipt_json FROM v6_decisions WHERE run_id=? ORDER BY rowid",
            (run_id,),
        ):
            rec = _loads(drow["receipt_json"], {})
            ev_id = rec.get("event_id") if isinstance(rec, Mapping) else None
            if as_of_seq is not None and (type(ev_id) is not int or ev_id > int(as_of_seq)):
                continue
            if str((rec or {}).get("outcome") or "").lower() not in ("adopted", "maintained"):
                continue
            req = _loads(drow["request_json"], {})
            dec = req.get("decision") if isinstance(req, Mapping) and isinstance(req.get("decision"), Mapping) else req
            if not isinstance(dec, Mapping):
                continue
            for rel in dec.get("hypothesis_relations") or ():
                if not isinstance(rel, Mapping):
                    continue
                direction = _REL_DIR_MAP.get(str(rel.get("relation") or "").strip().lower())
                scope_val = rel.get("scope")
                if not direction or not isinstance(scope_val, str) or not scope_val.strip():
                    continue
                try:
                    rk_rel = parse_hypothesis_ref(rel.get("hypothesis_ref"))
                except Exception:
                    continue
                ev_list = [str(r) for r in (rel.get("evidence_refs") or ()) if isinstance(r, str) and r]
                explicit_relation_revs.add(rk_rel)
                assessments_by_rev.setdefault(rk_rel, []).append({
                    "source": "lead_decision_relation",
                    "decision_ref": str(drow["decision_ref"]),
                    "direction": direction,
                    "stage": "exploratory_relation",
                    "scope": scope_val.strip(),
                    "evidence_refs": ev_list,
                    "supporting_refs": ev_list if direction == "supported" else [],
                    "opposing_refs": ev_list if direction == "opposed" else [],
                    **({"note": rel["note"]} if isinstance(rel.get("note"), str) and rel["note"].strip() else {}),
                    **({"event_id": int(ev_id)} if type(ev_id) is int else {}),
                })

    if _has_table(conn, "hypotheses") and _has_table(conn, "hypothesis_revisions"):
        if as_of_seq is None:
            claim_rows = conn.execute(
                """SELECT h.hypothesis_id, r.revision, r.document_json, NULL AS ev_id
                   FROM hypotheses h JOIN hypothesis_revisions r ON r.hypothesis_id=h.hypothesis_id
                   WHERE h.run_id=? AND json_extract(r.document_json,'$.schema')=?
                   ORDER BY r.rowid""",
                (run_id, v6_claims.SCHEMA),
            ).fetchall()
        else:
            claim_rows = conn.execute(
                """SELECT h.hypothesis_id, r.revision, r.document_json, MAX(e.event_id) AS ev_id
                   FROM hypotheses h JOIN hypothesis_revisions r ON r.hypothesis_id=h.hypothesis_id
                   JOIN events e ON e.run_id=h.run_id AND e.subject_id=h.hypothesis_id
                     AND e.new_revision=r.revision AND e.event_id<=?
                   WHERE h.run_id=? AND json_extract(r.document_json,'$.schema')=?
                   GROUP BY h.hypothesis_id, r.revision ORDER BY r.rowid""",
                (int(as_of_seq), run_id, v6_claims.SCHEMA),
            ).fetchall()
        for crow in claim_rows:
            cdoc = _loads(crow["document_json"], {})
            if not isinstance(cdoc, Mapping):
                continue
            ev_id = int(crow["ev_id"]) if crow["ev_id"] is not None else None
            self_rk = (str(crow["hypothesis_id"]), int(crow["revision"]))
            targets: list[tuple[str, int]] = [self_rk]
            for raw_ref in (
                cdoc.get("hypothesis_ref"),
                cdoc.get("target_hypothesis_ref"),
                *(cdoc.get("hypothesis_refs") or ()),
            ):
                if raw_ref is None:
                    continue
                try:
                    trk = parse_hypothesis_ref(raw_ref)
                    if trk not in targets:
                        targets.append(trk)
                except Exception:
                    pass
            for trk in targets:
                if trk != self_rk:
                    explicit_relation_revs.add(trk)
                _collect_directional(trk, cdoc, ev_id=ev_id)

    br_by_rev: dict[tuple[str, int], list[dict[str, Any]]] = {}
    for br in proj.get("branches", ()):
        for href in br.get("hypothesis_refs") or ():
            br_by_rev.setdefault((str(href["hypothesis_id"]), int(href["revision"])), []).append(br)

    # Preserve historical hypothesis revisions named by cursor-visible explicit relations or
    # direct counterevidence flags even after the hypothesis bumps to a newer revision without
    # an open branch pinning the older revision (never silently transfer old relations to head).
    export_entries: list[dict[str, Any]] = [*proj.get("structured_hypotheses", ()), *proj.get("pinned_revisions", ())]
    present_revs = {(str(sh["hypothesis_id"]), int(sh["head_revision"])) for sh in export_entries}
    missing_rel_revs = sorted((explicit_relation_revs | set(direct_ce_by_rev.keys())) - present_revs)
    if missing_rel_revs and _has_table(conn, "hypotheses") and _has_table(conn, "hypothesis_revisions"):
        for hid, rev in missing_rel_revs:
            if as_of_seq is None:
                hrow = conn.execute(
                    """SELECT r.document_json FROM hypotheses h
                       JOIN hypothesis_revisions r ON r.hypothesis_id=h.hypothesis_id
                       WHERE h.run_id=? AND h.hypothesis_id=? AND r.revision=? LIMIT 1""",
                    (run_id, hid, rev),
                ).fetchone()
            else:
                hrow = conn.execute(
                    """SELECT r.document_json FROM hypotheses h
                       JOIN hypothesis_revisions r ON r.hypothesis_id=h.hypothesis_id
                       JOIN events e ON e.run_id=h.run_id AND e.subject_id=h.hypothesis_id
                         AND e.new_revision=r.revision AND e.event_id<=?
                       WHERE h.run_id=? AND h.hypothesis_id=? AND r.revision=? LIMIT 1""",
                    (int(as_of_seq), run_id, hid, rev),
                ).fetchone()
            if hrow is not None:
                export_entries.append({
                    "hypothesis_id": hid,
                    "head_revision": rev,
                    "document": _loads(hrow["document_json"], {}),
                })

    out: list[dict[str, Any]] = []
    seen_revs: set[tuple[str, int]] = set()
    for sh in export_entries:
        rk = (str(sh["hypothesis_id"]), int(sh["head_revision"]))
        if rk in seen_revs:
            continue
        seen_revs.add(rk)
        doc = sh.get("document") if isinstance(sh.get("document"), Mapping) else {}
        branches = br_by_rev.get(rk, ())
        branch_ids = [str(b["branch_id"]) for b in branches if b.get("branch_id")]
        branch_statuses = {str(b["branch_id"]): str(b.get("status") or "OPEN") for b in branches if b.get("branch_id")}

        targeted_ce = list(dict.fromkeys(direct_ce_by_rev.get(rk, ())))
        ctx_flags: list[str] = list(context_flags_by_rev.get(rk, ()))
        for bid in branch_ids:
            ctx_flags.extend(context_flags_by_branch.get(bid, ()))
        decision_ctx_refs = list(dict.fromkeys(ctx_flags))

        ver_counts = {"VERIFIED": 0, "CONTRADICTED": 0, "UNASSESSED": 0, "NOT_APPLICABLE": 0, "RETRACTED": 0}
        bucket_to_key = {
            "verified": "VERIFIED",
            "contradicted": "CONTRADICTED",
            "unassessed": "UNASSESSED",
            "not_applicable": "NOT_APPLICABLE",
            "retracted": "RETRACTED",
        }
        linked_job_ids: list[str] = []
        for bid in branch_ids:
            for jid in branch_jobs.get(bid, ()):
                if jid in linked_job_ids:
                    continue
                linked_job_ids.append(jid)
                rinfo = receipts_at.get(jid)
                if not rinfo:
                    continue
                bkey = bucket_to_key[_verif.verdict_bucket(
                    str(rinfo.get("overall_scientific_verdict") or ""),
                    retracted=bool(rinfo.get("retracted")),
                )]
                ver_counts[bkey] += 1

        dir_assessments = list(assessments_by_rev.get(rk, ()))
        if dir_assessments:
            dirs = {a["direction"] for a in dir_assessments}
            has_pos = bool(dirs & {"supported", "supports"})
            has_neg = bool(dirs & {"opposed", "contradicted", "refuted"})
            if "mixed" in dirs or (has_pos and has_neg):
                standing = "mixed"
            elif has_neg:
                standing = "contradicted"
            elif has_pos:
                standing = "supported"
            else:
                standing = "undetermined"
        elif targeted_ce:
            standing = "pending_review"
        elif linked_job_ids or decision_ctx_refs:
            standing = "unassessed"
        else:
            standing = "no_linked_evidence"

        out.append({
            "hypothesis_id": rk[0],
            "revision": rk[1],
            "hypothesis_ref": f"{rk[0]}@{rk[1]}",
            "recorded_status": str(doc.get("status") or doc.get("stage") or "PROPOSED"),
            "statement": str(doc.get("statement") or doc.get("hypothesis") or ""),
            "branch_ids": branch_ids,
            "branch_statuses": branch_statuses,
            "linked_job_ids": linked_job_ids,
            "targeted_counterevidence_refs": targeted_ce,
            "decision_context_refs": decision_ctx_refs,
            "directional_assessments": dir_assessments,
            "verification_counts": ver_counts,
            "derived_evidence_standing": standing,
        })
    return out


def project_evidence_layers(
    conn: sqlite3.Connection,
    run_id: str,
    *,
    as_of_seq: int | None = None,
    view: Any = None,
    renderer_version: str | None = None,
    run_facts: RunFactPack | None = None,
):
    """Custody-side cursor-exact four-way EvidenceLayers projection (Execution/Verification/Observation/Judgment).

    Strictly replays immutable custody events ``<= as_of_seq`` (including ``as_of_seq=0``)
    via ``load_run_fact_pack()``. Keeps ``report_view`` a pure offline renderer with
    zero custody queries.
    """
    from . import report_view

    cursor = (
        int(as_of_seq)
        if as_of_seq is not None
        else (
            int(view.sections.as_of_seq)
            if view is not None
            else int(conn.execute("SELECT COALESCE(MAX(event_id), 0) FROM events WHERE run_id=?", (run_id,)).fetchone()[0])
        )
    )
    if view is not None:
        sec = view.sections
        if sec.scope_id != run_id or int(sec.as_of_seq) != cursor:
            raise ValueError(
                f"ReportView snapshot ({sec.scope_id!r}, {sec.as_of_seq}) does not match "
                f"requested custody snapshot ({run_id!r}, {cursor})"
            )
    facts = (
        run_facts
        if (run_facts is not None and run_facts.run_id == run_id and run_facts.as_of_seq == cursor)
        else load_run_fact_pack(conn, run_id, as_of_seq=cursor)
    )
    jobs_at, receipts_at = facts.jobs_by_id, facts.receipts_by_job
    exec_by_job = {
        jid: report_view.ExecutionRecord(
            job_id=jid,
            capability=jinfo["capability"],
            status=jinfo["status"],
            node_id=jinfo.get("node_id"),
            output_refs=list(jinfo.get("output_refs") or ()),
        )
        for jid, jinfo in jobs_at.items()
    }
    verif_by_job = {
        jid: report_view.VerificationRecord(
            job_id=jid,
            capability=rinfo["capability"],
            overall_verdict=rinfo["overall_scientific_verdict"],
            verifier_id=rinfo.get("verifier_id"),
            verifier_digest=rinfo.get("verifier_digest"),
            verifier_scope=rinfo.get("verifier_scope"),
            operator_version=rinfo.get("operator_version"),
            receipt_ref=rinfo.get("receipt_artifact_ref"),
            receipt_sha256=rinfo.get("receipt_sha256"),
            schema_valid=rinfo.get("schema_valid"),
            evaluation_error=rinfo.get("evaluation_error"),
            eligible_member_count=int(rinfo.get("eligible_member_count") or 0),
            blocked_member_count=int(rinfo.get("blocked_member_count") or 0),
            retracted=bool(rinfo.get("retracted")),
            observations_summary=(
                rinfo.get("observations_summary")
                if isinstance(rinfo.get("observations_summary"), Mapping)
                else None
            ),
        )
        for jid, rinfo in receipts_at.items()
    }
    if view is not None:
        # Reuse ReportView.evidence_layers() directly for Observation, Judgment, and sealed corrections.
        view_layers = view.evidence_layers(renderer_version=renderer_version or report_view.RENDERER_VERSION)
        execution, verification = report_view.build_execution_and_verification_layers(
            exec_by_job,
            verif_by_job,
            scope_corrections=list(view_layers.verification.scope_corrections),
            sealed_in_document=False,
        )
        observation = view_layers.observation
        judgment = view_layers.judgment
        rule_version = view.sections.rule_version
    else:
        execution, verification = report_view.build_execution_and_verification_layers(
            exec_by_job, verif_by_job, sealed_in_document=False
        )
        observation = report_view.ObservationLayer()
        judgment = report_view.JudgmentLayer(
            interpretation=report_view.Interpretation(
                decision_ref="", conclusion="", rationale="", limitations=[]
            ),
            claims=[],
            quarantined=False,
            overclaim_detected=False,
            decision_ref="",
        )
        rule_version = "custody_cursor"
    return report_view.EvidenceLayers(
        renderer_version=renderer_version or report_view.RENDERER_VERSION,
        scope_id=run_id,
        as_of_seq=cursor,
        rule_version=rule_version,
        execution=execution,
        verification=verification,
        observation=observation,
        judgment=judgment,
    )


def project_affected_branches(
    conn: sqlite3.Connection,
    run_id: str,
    changed_refs: Iterable[str],
    *,
    visible_refs: set[str] | frozenset[str] | None = None,
    as_of_seq: int | None = None,
) -> dict[str, Any]:
    """Read-only M4 affected-branch projection along visible lineage, pure-wait depends_on, gates, and retractions.

    Strictly intersects with `visible_refs` when provided so module-private nodes/artifacts are never exposed.
    """
    vis = set(visible_refs) if visible_refs is not None else None
    jobs_by_id, _verif_by_job, node_edges_by_node, consumers_by_ref, _manifests_by_job, transforms_by_ref = _run_lineage_index(
        conn, run_id, as_of_seq=as_of_seq
    )
    _, _, nodes_by_id = run_jobs_and_receipts_at(conn, run_id, as_of_seq=as_of_seq)

    # Map each node_id -> published artifact refs visible in this scope (strictly published=1)
    node_outputs: dict[str, list[str]] = {}
    job_to_nodes: dict[str, list[str]] = {}
    for nid, ninfo in nodes_by_id.items():
        jid = ninfo.get("job_id")
        if isinstance(jid, str) and jid:
            job_to_nodes.setdefault(jid, []).append(nid)
    if _has_table(conn, "artifacts"):
        for arow in conn.execute("SELECT artifact_ref, job_id FROM artifacts WHERE run_id=? AND published=1", (run_id,)):
            aref = arow["artifact_ref"]
            if vis is not None and aref not in vis:
                continue
            for nid in job_to_nodes.get(arow["job_id"], ()):
                node_outputs.setdefault(nid, []).append(aref)

    # Identify module-owned branches in one query so module-private nodes are never exposed to outer scopes.
    module_branch_ids: set[str] = set()
    if _has_table(conn, "v62_modules"):
        module_branch_ids = {
            r[0]
            for r in conn.execute(
                "SELECT branch_id FROM v62_modules WHERE run_id=? AND branch_id IS NOT NULL",
                (run_id,),
            )
            if isinstance(r[0], str) and r[0]
        }

    # Filter nodes to strictly visible/public nodes when vis is bounded:
    # a node is visible if at least one of its outputs is in vis, or all its explicit inputs are in vis and its branch is run-scoped.
    visible_node_ids: set[str] = set()
    node_wait_children: dict[str, list[tuple[str, str]]] = {}
    for nid, ninfo in nodes_by_id.items():
        if vis is not None:
            outs = node_outputs.get(nid) or []
            edge_refs = [e["ref"] for e in (node_edges_by_node.get(nid) or ()) if isinstance(e.get("ref"), str)]
            # Exclude nodes belonging to private module branches unless outputs are explicitly visible
            if ninfo.get("branch_id") in module_branch_ids and not outs:
                continue
            if not outs and edge_refs and not all(r in vis for r in edge_refs):
                continue
        visible_node_ids.add(nid)
        spec = ninfo.get("spec") if isinstance(ninfo.get("spec"), dict) else {}
        for dep in spec.get("depends_on") or ():
            if isinstance(dep, str) and dep in nodes_by_id:
                node_wait_children.setdefault(dep, []).append((nid, "pure_wait_depends_on"))
        gate = spec.get("evidence_gate")
        if isinstance(gate, dict) and isinstance(gate.get("producer_node"), str):
            node_wait_children.setdefault(gate["producer_node"], []).append((nid, "evidence_gate"))

    visible_transforms: dict[str, tuple[dict[str, Any], list[dict[str, Any]]]] = {
        tref: tup for tref, tup in transforms_by_ref.items() if vis is None or tref in vis
    }

    # Live retraction check (strictly within visible refs)
    changed_list = tuple(changed_refs or ())
    retracted_refs: set[str] = set()
    try:
        from . import v62_sources
        eq = v62_sources.EvidenceQuery.current(conn, run_id, "LEAD")
        probe_refs = set(changed_list) | set(visible_transforms) | {r for rs in node_outputs.values() for r in rs}
        if vis is not None:
            probe_refs &= vis
        for pref in probe_refs:
            if eq.source(pref).reason_code == "SOURCE_RETRACTED":
                retracted_refs.add(pref)
    except Exception:
        pass

    seed_refs = sorted({r for r in changed_list if isinstance(r, str) and r and (vis is None or r in vis)} | retracted_refs)
    output_to_nodes: dict[str, list[str]] = {}
    for nid, outs in node_outputs.items():
        for oref in outs:
            output_to_nodes.setdefault(oref, []).append(nid)
    affected_nodes: dict[str, str] = {}
    affected_transforms: dict[str, str] = {}
    visited_refs: set[str] = set()
    ref_queue: list[tuple[str, str]] = [(r, "retracted_origin" if r in retracted_refs else "data_dependency") for r in seed_refs]
    node_queue: list[tuple[str, str]] = []
    # Directly changed/retracted job outputs also invalidate their producer node and its gate/wait dependents.
    for r in seed_refs:
        prod_reason = "retracted_origin" if r in retracted_refs else "output_changed"
        for prod_nid in output_to_nodes.get(r, ()):
            if prod_nid in visible_node_ids and prod_nid not in affected_nodes:
                affected_nodes[prod_nid] = prod_reason
                node_queue.append((prod_nid, prod_reason))

    while ref_queue or node_queue:
        while ref_queue:
            cur_ref, reason = ref_queue.pop(0)
            if cur_ref in visited_refs:
                continue
            visited_refs.add(cur_ref)
            if cur_ref in visible_transforms and cur_ref not in affected_transforms:
                affected_transforms[cur_ref] = reason
            for c in consumers_by_ref.get(cur_ref, ()):
                if c.get("kind") == "derived_transform":
                    tref = c.get("artifact_ref")
                    if isinstance(tref, str) and tref in visible_transforms and tref not in affected_transforms:
                        affected_transforms[tref] = reason
                        ref_queue.append((tref, reason))
                else:
                    nid = c.get("node_id")
                    if isinstance(nid, str) and nid in visible_node_ids and nid not in affected_nodes:
                        affected_nodes[nid] = reason
                        node_queue.append((nid, reason))
        while node_queue:
            cur_nid, reason = node_queue.pop(0)
            for out_ref in node_outputs.get(cur_nid, ()):
                if out_ref not in visited_refs:
                    ref_queue.append((out_ref, reason))
            for child_nid, edge_reason in node_wait_children.get(cur_nid, ()):
                if child_nid in visible_node_ids and child_nid not in affected_nodes:
                    eff_reason = edge_reason if reason == "data_dependency" else reason
                    affected_nodes[child_nid] = eff_reason
                    node_queue.append((child_nid, eff_reason))

    unaffected_nodes = []
    for nid in sorted(visible_node_ids):
        if nid in affected_nodes:
            continue
        ninfo = nodes_by_id[nid]
        jinfo = jobs_by_id.get(ninfo.get("job_id")) if ninfo.get("job_id") else None
        outs = node_outputs.get(nid) or ()
        node_ok = ninfo.get("status") in ("SUCCEEDED", "REUSED")
        job_ok = (jinfo is None) or (jinfo.get("status") == "SUCCEEDED")
        if node_ok and job_ok and outs and not any(r in retracted_refs for r in outs):
            unaffected_nodes.append({
                "node_id": nid,
                "job_id": ninfo.get("job_id"),
                "capability": ninfo.get("capability"),
                "outputs": sorted(outs),
            })
    unaffected_transforms = [
        {"artifact_ref": tref, "transform_id": prod.get("transform_id"), "script_sha256": prod.get("script_sha256")}
        for tref, (prod, _) in sorted(visible_transforms.items())
        if tref not in affected_transforms and tref not in retracted_refs
    ]
    return {
        "changed_refs": seed_refs,
        "retracted_refs": sorted(retracted_refs),
        "affected_nodes": [
            {
                "node_id": nid,
                "job_id": nodes_by_id[nid].get("job_id"),
                "capability": nodes_by_id[nid].get("capability"),
                "reason": affected_nodes[nid],
            }
            for nid in sorted(affected_nodes)
        ],
        "affected_transforms": [
            {
                "artifact_ref": tref,
                "transform_id": visible_transforms[tref][0].get("transform_id"),
                "reason": affected_transforms[tref],
            }
            for tref in sorted(affected_transforms)
        ],
        "unaffected_valid_nodes": unaffected_nodes,
        "unaffected_valid_transforms": unaffected_transforms,
    }
