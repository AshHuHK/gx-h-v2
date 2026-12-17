"""Bind trusted, in-process verification results to an actual staged Job.

The backend supplies the callable and pins its version. A Job's own documents
are inputs to the verifier, never a source of verifier code or authority.
"""
from __future__ import annotations

from dataclasses import dataclass
import json
import sqlite3
from typing import Any, Callable, Collection, Iterable, Mapping

from ..domain import ids, machines

RECEIPT_SCHEMA = "gx.sci_verification_receipt/1"
REFUTATION_STATUSES = frozenset({"INELIGIBLE_CONTRADICTED", "INELIGIBLE_REJECTED"})
NATIVE_EMPTY_STATUS = "NATIVE_EMPTY_COHORT"
BLOCKED_STATUSES = REFUTATION_STATUSES | {"INELIGIBLE_UNASSESSED", NATIVE_EMPTY_STATUS}

# Canonical receipt storage schema & cursor-aware read primitives (single source of truth;
# no imports from gx_core.p0).
_RECEIPT_COLUMNS = {
    "job_id": "TEXT", "run_id": "TEXT NOT NULL", "capability": "TEXT NOT NULL",
    "receipt_artifact_ref": "TEXT", "receipt_sha256": "TEXT NOT NULL", "overall_scientific_verdict": "TEXT NOT NULL",
    "schema_valid": "INTEGER NOT NULL DEFAULT 1", "chiral_inversion_count": "INTEGER NOT NULL DEFAULT 0",
    "receptor_mutation_count": "INTEGER NOT NULL DEFAULT 0", "operator_version": "TEXT NOT NULL",
    "summary_json": "TEXT NOT NULL", "recorded_at": "TEXT NOT NULL",
}
_RECEIPT_EVENT = (
    "CASE WHEN json_valid(summary_json) AND json_type(summary_json)='object' "
    "THEN CASE WHEN json_type(summary_json, '$.settlement_event_id') IS NULL "
    "OR json_type(summary_json, '$.settlement_event_id')='null' THEN 0 "
    "WHEN json_type(summary_json, '$.settlement_event_id')='integer' "
    "THEN json_extract(summary_json, '$.settlement_event_id') "
    "ELSE NULL END "
    "ELSE NULL END"
)

_RETRACTION_QUERY_FACTORY: Callable[[sqlite3.Connection, str, int | None], Any] | None = None


def set_retraction_query_factory(factory: Callable[[sqlite3.Connection, str, int | None], Any] | None) -> None:
    """Register upper-layer EvidenceQuery factory without importing gx_core.p0 from gx_core.jobs."""
    global _RETRACTION_QUERY_FACTORY
    _RETRACTION_QUERY_FACTORY = factory


def _has_table(conn: sqlite3.Connection, name: str) -> bool:
    return bool(conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone())


def receipts_at(conn: sqlite3.Connection, cursor: int | None):
    """(relation, parameters): each job's verification receipt as it stood at an event cursor.

    The table holds the latest receipt of each job. Where that one was recorded after the cursor, the reader is
    given the last one recorded at or before it, from the receipts that were kept when a later one replaced them.
    """
    if cursor is None:
        return "p0_sci_verification_receipts", ()
    columns = ", ".join(_RECEIPT_COLUMNS)
    latest = f"SELECT {columns} FROM p0_sci_verification_receipts WHERE {_RECEIPT_EVENT}<=?"
    if not _has_table(conn, "p0_sci_verification_receipts_superseded"):
        return f"({latest})", (cursor,)
    return f"""({latest} UNION ALL SELECT {columns} FROM p0_sci_verification_receipts_superseded kept
        WHERE superseded_id=(SELECT superseded_id FROM p0_sci_verification_receipts_superseded
                             WHERE job_id=kept.job_id AND {_RECEIPT_EVENT}<=?
                             ORDER BY {_RECEIPT_EVENT} DESC, superseded_id DESC LIMIT 1)
          AND NOT EXISTS (SELECT 1 FROM p0_sci_verification_receipts
                          WHERE job_id=kept.job_id AND {_RECEIPT_EVENT}<=?))""", (cursor, cursor, cursor)


def _stored_object(raw: Any):
    try:
        value = json.loads(raw)
    except (ValueError, TypeError):
        return None
    return value if isinstance(value, dict) else None


def read_receipt_summary(raw: Any):
    """An unreadable summary cannot establish the absence of member-level restrictions."""
    summary = {} if raw is None else _stored_object(raw)
    if summary is not None and "member_sources" in summary:
        sources = summary["member_sources"]
        if not isinstance(sources, list) or not all(isinstance(item, dict) for item in sources):
            return None
    return summary


def job_settled_through_event(
    conn: sqlite3.Connection,
    run_id: str,
    job_id: str | None,
    through_event: int | None,
) -> bool:
    """Return True if `job_id` has reached terminal SUCCEEDED by `through_event` (or has no job-transition events)."""
    if through_event is None or not job_id:
        return True
    try:
        has_terminal = conn.execute(
            """SELECT 1 FROM events
               WHERE run_id=? AND subject_id=? AND kind='job.transition'
                 AND new_state IN ('SUCCEEDED', 'FAILED', 'CANCELLED')
               LIMIT 1""",
            (run_id, job_id),
        ).fetchone()
        if has_terminal is None:
            has_node_settled = conn.execute(
                """SELECT 1 FROM events e
                   LEFT JOIN v6_nodes n ON n.run_id=e.run_id AND n.node_id=e.subject_id
                   WHERE e.run_id=? AND e.kind='v6.node.settled'
                     AND (e.subject_id=? OR n.job_id=? OR json_extract(e.payload_json, '$.job_id')=?)
                   LIMIT 1""",
                (run_id, job_id, job_id, job_id),
            ).fetchone()
            if has_node_settled is None:
                return True
        ok_job = conn.execute(
            """SELECT 1 FROM events
               WHERE run_id=? AND subject_id=? AND kind='job.transition'
                 AND new_state='SUCCEEDED' AND event_id<=?
               LIMIT 1""",
            (run_id, job_id, int(through_event)),
        ).fetchone()
        if ok_job is not None:
            return True
        ok_node = conn.execute(
            """SELECT 1 FROM events e
               LEFT JOIN v6_nodes n ON n.run_id=e.run_id AND n.node_id=e.subject_id
               WHERE e.run_id=? AND e.kind='v6.node.settled'
                 AND e.new_state IN ('SUCCEEDED', 'REUSED')
                 AND (e.subject_id=? OR n.job_id=? OR json_extract(e.payload_json, '$.job_id')=?)
                 AND e.event_id<=?
               LIMIT 1""",
            (run_id, job_id, job_id, job_id, int(through_event)),
        ).fetchone()
        return ok_node is not None
    except sqlite3.Error:
        return True


def _batch_settled_jobs_at(
    conn: sqlite3.Connection,
    run_id: str,
    as_of_seq: int,
) -> tuple[set[str], set[str]]:
    """Return (jobs_with_any_settlement_event, jobs_settled_succeeded_through_cursor) in O(1) SQL."""
    any_events: set[str] = set()
    ok_at_cursor: set[str] = set()
    if not _has_table(conn, "events"):
        return any_events, ok_at_cursor
    for ev_id, subj, state in conn.execute(
        """SELECT event_id, subject_id, new_state FROM events
           WHERE run_id=? AND kind='job.transition' AND new_state IN ('SUCCEEDED', 'FAILED', 'CANCELLED')""",
        (run_id,),
    ):
        if not subj:
            continue
        jid = str(subj)
        any_events.add(jid)
        if state == "SUCCEEDED" and int(ev_id) <= int(as_of_seq):
            ok_at_cursor.add(jid)
    has_nodes = _has_table(conn, "v6_nodes")
    if has_nodes:
        rows = conn.execute(
            """SELECT e.event_id, e.subject_id, e.new_state, n.job_id, json_extract(e.payload_json, '$.job_id')
               FROM events e
               LEFT JOIN v6_nodes n ON n.run_id=e.run_id AND n.node_id=e.subject_id
               WHERE e.run_id=? AND e.kind='v6.node.settled'""",
            (run_id,),
        )
    else:
        rows = conn.execute(
            """SELECT e.event_id, e.subject_id, e.new_state, NULL, json_extract(e.payload_json, '$.job_id')
               FROM events e WHERE e.run_id=? AND e.kind='v6.node.settled'""",
            (run_id,),
        )
    for ev_id, subj, state, node_jid, payload_jid in rows:
        refs = [str(x) for x in (subj, node_jid, payload_jid) if x]
        any_events.update(refs)
        if state in ("SUCCEEDED", "REUSED") and int(ev_id) <= int(as_of_seq):
            ok_at_cursor.update(refs)
    return any_events, ok_at_cursor


def measured_count(value):
    return value if type(value) is int and 0 <= value < 2**63 else None


def _valid_declaration(receipt):
    validation = receipt.get("schema_validation", {})
    if not isinstance(validation, Mapping):
        return False
    valid = validation.get("valid", receipt.get("schema_valid"))
    count = validation.get("checked_count")
    return (valid is None or type(valid) is bool) and (count is None or measured_count(count) is not None)


def evaluation_failed(receipt):
    """Direct reassessments must apply the same format checks as the host."""
    error = receipt.get("evaluation_error")
    return (error is not None and error is not False) or not _valid_declaration(receipt)


def schema_coverage(receipt):
    """The job event and the stored summary must describe the same coverage."""
    if evaluation_failed(receipt):
        return {"schema_valid": None, "schema_checked_count": None, "schema_errors_count": None}
    validation = receipt.get("schema_validation") or {}
    valid = validation.get("valid", receipt.get("schema_valid"))
    count = measured_count(validation.get("checked_count"))
    errors = validation.get("errors")
    if count == 0 or type(valid) is not bool:
        valid = None
    return {"schema_valid": valid, "schema_checked_count": count,
            "schema_errors_count": len(errors) if valid is not None and isinstance(errors, list) else None}


def member_output_matches(row, digest, *, container):
    """In receipt v1 the member digest can differ from its enclosing file's digest."""
    if not digest or any(row.get(key, digest) != digest for key in ("sha256", "output_sha256")):
        return False
    return container or row.get("structure_sha256") == digest


def unassessed_source(row, *, ambiguous=False):
    """Preserve the assertion for audit without granting it a binding or correction authority."""
    identity = {k: row[k] for k in ("member_id", "structure_sha256", "criteria_sha256",
                                    "downstream_purpose", "member_entity_sha256") if k in row}
    # A duplicate digest leaves the file instance unknown. It must not turn a
    # refutation of those bytes into a gap that a later grant can supersede.
    status = row.get("eligibility_status")
    if not ambiguous or status not in REFUTATION_STATUSES:
        status = "INELIGIBLE_UNASSESSED"
    return dict(identity, eligibility_status=status,
                reason="ambiguous_output_source" if ambiguous else "member_source_conflict",
                source_conflict=row)


def resolve_member_source(row, by_digest, *, versioned, selected, digest, container, container_digest):
    """Use staged names or published refs as instance keys. Never infer an explicit selector."""
    mid, sha = row.get("member_id"), row.get("structure_sha256")
    explicit = row.get("output_name") is not None or row.get("artifact_ref") is not None
    internal = explicit and selected is not None and selected == container
    if versioned:
        blocked = internal and sha == "" and row.get("eligibility_status") in BLOCKED_STATUSES
        if (not isinstance(mid, str) or not mid.strip()
                or not isinstance(sha, str) or (not sha.strip() and not blocked)):
            bad = unassessed_source(row)
            # Keep malformed values in the assertion only, never as ledger keys.
            if not isinstance(mid, str) or not mid.strip():
                bad.pop("member_id", None)
            if not isinstance(sha, str) or not sha.strip():
                bad.pop("structure_sha256", None)
            return bad, set()
    if explicit:
        if (selected is not None and "source_conflict" not in row
                and member_output_matches(row, digest, container=internal)):
            return row, {selected}
        return unassessed_source(row), set()

    choices = by_digest.get(sha, set())
    if not versioned and "source_conflict" not in row:
        return row, choices
    # A container can attest an internal member with different bytes.
    # Its declaration alone cannot identify an unnamed row.
    enclosed = (container is not None and container_digest
                and row.get("output_sha256") == container_digest)
    ambiguous = len(choices) > 1 or (enclosed and bool(choices - {container}))
    if "source_conflict" in row or ambiguous:
        ambiguous = ambiguous and ("source_conflict" not in row or row.get("reason") == "ambiguous_output_source")
        return unassessed_source(row, ambiguous=ambiguous), set()
    if enclosed and member_output_matches(row, container_digest, container=True):
        return row, {container}
    if len(choices) == 1 and member_output_matches(row, sha, container=False):
        return row, choices
    return unassessed_source(row), set()


@dataclass(frozen=True)
class NotApplicable:
    reason: str


@dataclass(frozen=True)
class Receipt:
    document: dict[str, Any]
    data: bytes


@dataclass(frozen=True)
class LegacyAssessment:
    """An unversioned, in-process member assessment. No document field grants this status."""
    document: Mapping[str, Any]


@dataclass(frozen=True)
class OutputVerifier:
    operator_version: str
    evaluate: Callable[..., Mapping[str, Any] | LegacyAssessment | NotApplicable]
    verifier_id: str | None = None
    verifier_digest: str | None = None
    verifier_scope: str | None = None
    sandboxed: bool = False

    def _provenance_fields(self) -> dict[str, Any]:
        return verifier_provenance(self, omit_empty=False)

    def assess(self, *, run_id, job_id, capability, staged_files, **context) -> Receipt | NotApplicable:
        """Check the full output inventory, including repeated content under distinct names."""
        identity = dict(job_id=job_id, run_id=run_id, capability=capability)
        pin = dict(identity, operator_version=self.operator_version, schema=RECEIPT_SCHEMA)
        prov = self._provenance_fields()
        try:
            # Copy the map before handing it over. Keep the original staged names
            # and digests authoritative even if the verifier filters or reorders it.
            bindings = context.get("bound_outputs") or {}
            staged_refs = {name: item["artifact_ref"] for name, item in bindings.items()
                           if item.get("artifact_ref") and name in staged_files
                           and item.get("sha256") == staged_files[name][1] and item.get("run_id", run_id) == run_id}
            eval_context = dict(context)
            raw_conn = eval_context.get("conn")
            if self.sandboxed:
                # Plugin verifiers never receive raw `conn`; reuse GX's standard read-only
                # MethodContext(writable=False), matching the trust boundary of validate/bind hooks
                # without touching caller SQLite transactions or connection PRAGMAs.
                eval_context.pop("conn", None)
                admission = eval_context.get("admission")
                input_refs = tuple(
                    str(item["artifact_ref"])
                    for item in ((admission.get("inputs") or ()) if isinstance(admission, Mapping) else ())
                    if isinstance(item, Mapping) and item.get("artifact_ref")
                )
                if raw_conn is not None:
                    from ..p0.v6_method_context import MethodContext
                    eval_context["ctx"] = MethodContext(
                        raw_conn,
                        run_id,
                        input_refs,
                        writable=False,
                        method_reference=capability,
                    )
                result = self.evaluate(**identity, staged_files=dict(staged_files), **eval_context)
            else:
                result = self.evaluate(**identity, staged_files=dict(staged_files), **eval_context)
            if isinstance(result, NotApplicable):
                if not result.reason:
                    raise ValueError("missing reason for skipping verification")
                return result
            if isinstance(result, LegacyAssessment):
                # Keep the original absence of a schema across serialization and reassessment.
                # The host still binds identity and inventory. Never downgrade a supplied receipt.
                if not result.document.get("consumption_eligibility") or (
                        set(pin) | {"published_outputs"}).intersection(result.document):
                    raise ValueError("invalid legacy member assessment")
                doc = dict(result.document, **identity, operator_version=self.operator_version,
                           **prov,
                           published_outputs=[{"output_name": name, "sha256": sha}
                                              for name, (_, sha) in sorted(staged_files.items())])
            else:
                doc = dict(result)
                for field, value in pin.items():
                    if doc.get(field) != value:
                        raise ValueError(f"verification receipt does not match {field}")
                for field, value in prov.items():
                    if field in doc and doc[field] != value:
                        raise ValueError(f"verification receipt does not match {field}")
                    doc[field] = value
            outputs = [(item["output_name"], item["sha256"]) for item in doc["published_outputs"]]
            if sorted(outputs) != sorted((name, sha) for name, (_, sha) in staged_files.items()):
                raise ValueError("verification receipt does not match staged output names and digests")
            verdict = doc["overall_scientific_verdict"]
            if verdict not in {"VERIFIED", "REJECTED", "CONTRADICTED", "UNASSESSED",
                               "BACKBONE_ONLY_VERIFIED", "NATIVE_EMPTY_COHORT"}:
                raise ValueError("invalid verification verdict")
            # Fill the existing receipt slots for verifiers with no specialised
            # evidence. Unknown schema validation must not default to success.
            for field in ("layer1_frozen_intent", "layer2_model_actual_read",
                          "layer3_coordinate_recomputation", "schema_validation"):
                if not isinstance(doc.setdefault(field, {}), dict):
                    raise ValueError(f"invalid verification field {field}")
            validation = doc["schema_validation"]
            doc["schema_validation"] = {"valid": doc.get("schema_valid"), **validation}
            if not _valid_declaration(doc):
                raise ValueError("invalid schema validation declaration")
            rows = doc.setdefault("consumption_eligibility", [])
            if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
                raise ValueError("invalid consumption eligibility rows")
            container = doc["layer1_frozen_intent"].get("cohort_output_name")
            digests = dict(outputs)
            by_digest = {}
            for name, sha in outputs:
                by_digest.setdefault(sha, set()).add(name)
            checked = []
            for row in rows:
                if row.get("member_id"):
                    raw_status = row.get("eligibility_status")
                    if not isinstance(raw_status, str) or not raw_status.strip():
                        raise ValueError(
                            f"consumption_eligibility member {row.get('member_id')!r} is missing required eligibility_status"
                        )
                name, ref = row.get("output_name"), row.get("artifact_ref")
                # Fresh files get an artifact_ref only on installation. A verifier cannot
                # assert a future ID or substitute an existing file that has equal bytes.
                if not isinstance(name, str) or (ref is not None and staged_refs.get(name) != ref):
                    name = None
                row, _ = resolve_member_source(
                    row, by_digest, versioned="schema" in doc, selected=name, digest=digests.get(name),
                    container=container, container_digest=digests.get(container))
                if "source_conflict" in row and verdict in ("VERIFIED", "BACKBONE_ONLY_VERIFIED"):
                    doc["overall_scientific_verdict"] = "UNASSESSED"
                checked.append(row)
            doc["consumption_eligibility"] = checked
            if evaluation_failed(doc):
                error = doc.get("evaluation_error") or {"type": "EvaluationError", "message": "Unspecified error"}
                doc.update(overall_scientific_verdict="UNASSESSED", consumption_eligibility=[], evaluation_error=error)
            return Receipt(doc, ids.canonical_json(doc))
        except Exception as exc:
            # A defective response must never release members, fail the tool, or
            # pass through a mismatched body as measured evidence.
            doc = dict(pin, **prov, overall_scientific_verdict="UNASSESSED",
                       published_outputs=[{"output_name": name, "sha256": sha}
                                          for name, (_, sha) in sorted(staged_files.items())],
                       layer1_frozen_intent={}, layer2_model_actual_read={}, layer3_coordinate_recomputation={},
                       consumption_eligibility=[], schema_validation={"valid": None, "checked_count": 0},
                       evaluation_error={"type": type(exc).__name__, "message": str(exc)})
            return Receipt(doc, ids.canonical_json(doc))


def unassessed_verifier_receipt(
    *,
    run_id: str,
    job_id: str,
    capability: str,
    staged_files: Mapping[str, tuple[Any, str]],
    verifier_id: str,
    expected_digest: str | None,
    reason: str,
    operator_version: str = "verifier-unavailable/1",
) -> Receipt:
    """Issue a fail-closed UNASSESSED receipt when a manifest-declared verifier is missing or mismatched.

    A missing or digest-mismatched declared verifier MUST NEVER degrade into NotApplicable/skip.
    """
    doc: dict[str, Any] = {
        "schema": RECEIPT_SCHEMA,
        "job_id": job_id,
        "run_id": run_id,
        "capability": capability,
        "operator_version": operator_version,
        "verifier_id": verifier_id,
        **({"expected_verifier_digest": expected_digest} if expected_digest is not None else {}),
        "overall_scientific_verdict": "UNASSESSED",
        "published_outputs": [
            {"output_name": name, "sha256": sha} for name, (_, sha) in sorted(staged_files.items())
        ],
        "layer1_frozen_intent": {},
        "layer2_model_actual_read": {},
        "layer3_coordinate_recomputation": {},
        "consumption_eligibility": [],
        "schema_validation": {"valid": None, "checked_count": 0},
        "evaluation_error": {"type": "VerifierUnavailable", "message": reason},
    }
    return Receipt(doc, ids.canonical_json(doc))


def resolve_for_job(
    conn: Any,
    *,
    run_id: str,
    job_id: str,
    capability: str,
    manifest_doc: Mapping[str, Any] | None,
    staged_files: Mapping[str, tuple[Any, str]],
    admission: Mapping[str, Any] | None = None,
) -> tuple[OutputVerifier | None, Receipt | None]:
    """Single unified resolver for one settled or reassessed job's trusted OutputVerifier.

    1. Signed manifest declaration ``applicable_domain['gx.method_contract/1']['verifier']``
       resolved strictly from the job's frozen admission plugin closure (never patched from
       the live catalog) and executed inside a read-only ``MethodContext(writable=False)``
       sandbox. If missing or digest-mismatched, returns ``(None, unassessed_verifier_receipt)``
       — NEVER skips!
    2. Legacy undeclared methods fall back cleanly to the host's built-in settlement verifier.
    """
    import importlib
    from ..capabilities.contract import manifest_verifier_decl
    from ..plugins import goal as goal_plugins

    decl = manifest_verifier_decl(manifest_doc) if isinstance(manifest_doc, Mapping) else None
    if decl is not None:
        verifier, error = goal_plugins.resolve_verifier(
            conn,
            run_id,
            capability,
            verifier_id=decl["id"],
            expected_digest=decl.get("digest"),
            admission=admission,
        )
        if verifier is not None:
            return verifier, None
        return None, unassessed_verifier_receipt(
            run_id=run_id,
            job_id=job_id,
            capability=capability,
            staged_files=staged_files,
            verifier_id=decl["id"],
            expected_digest=decl.get("digest"),
            reason=error or f"declared_verifier_unavailable: {decl['id']}",
        )
    host_mod = importlib.import_module("gx_core.p0.sci_verification")
    return host_mod.settlement_verifier(), None


# ---------------------------------------------------------------------------
# Shared pure verification-state projection & published-output ref lookup (Step 7C)
# ---------------------------------------------------------------------------

_PROVENANCE_KEYS = ("verifier_id", "verifier_digest", "verifier_scope")
_TERMINAL_JOB_STATES = frozenset(machines.terminal_states("job"))


def _safe_count(value: Any) -> int:
    if type(value) is int and value >= 0:
        return value
    if isinstance(value, str) and value.isdigit():
        return int(value)
    return 0


def verifier_provenance(source: Any, *, omit_empty: bool = False) -> dict[str, Any]:
    """Extract optional verifier provenance fields from an OutputVerifier or Mapping.

    Preserves exact absent-key semantics:
    - `omit_empty=False`: includes keys whose value is not None (matches OutputVerifier._provenance_fields).
    - `omit_empty=True`: includes keys whose value is truthy (matches settlement skip/provenance/meta records).
    """
    if source is None:
        return {}
    fields: dict[str, Any] = {}
    is_map = isinstance(source, Mapping)
    for key in _PROVENANCE_KEYS:
        val = source.get(key) if is_map else getattr(source, key, None)
        if (bool(val) if omit_empty else val is not None):
            fields[key] = val
    return fields


def index_published_outputs(entries: Iterable[tuple[str, Mapping[str, Any]]]) -> dict[tuple[str, str], str]:
    """Build a `(output_name, sha256) -> artifact_ref` lookup over already-published job outputs.

    Strictly separate from pre-publish `v62_outputs.bind_published`.
    """
    index: dict[tuple[str, str], str] = {}
    for name, entry in entries:
        if not isinstance(name, str) or not name or not isinstance(entry, Mapping):
            continue
        sha = entry.get("sha256")
        ref = entry.get("artifact_ref")
        if isinstance(sha, str) and sha and isinstance(ref, str) and ref:
            index[(name, sha)] = ref
    return index


def published_outputs_at(
    conn: sqlite3.Connection,
    run_id: str,
    job_id: str,
    as_of_seq: int,
) -> dict[tuple[str, str], str]:
    """Query `(output_name, sha256) -> artifact_ref` for outputs of `job_id` published at or before `as_of_seq`."""
    return {
        (name, digest): instance
        for name, digest, instance in conn.execute(
            """SELECT json_extract(a.provenance_json,'$.output_name'), a.sha256, a.artifact_ref
               FROM artifacts a
               WHERE a.run_id=? AND a.job_id=? AND a.published=1
                 AND EXISTS (SELECT 1 FROM events e
                             WHERE e.run_id=a.run_id AND e.kind='artifact.published'
                               AND e.subject_id=a.artifact_ref AND e.event_id<=?)""",
            (run_id, job_id, as_of_seq),
        )
        if isinstance(name, str) and isinstance(digest, str) and isinstance(instance, str)
    }


def published_output_ref(
    index: Mapping[tuple[str, str], str],
    output_name: Any,
    sha256: Any,
) -> str | None:
    """Resolve one published artifact_ref strictly by exact `(output_name, sha256)` pair."""
    if not isinstance(output_name, str) or not isinstance(sha256, str):
        return None
    return index.get((output_name, sha256))


def bind_published_cohort_refs(
    subjects: Iterable[Mapping[str, Any]],
    index: Mapping[tuple[str, str], str],
    *,
    mutate: bool = False,
) -> list[dict[str, Any]]:
    """Populate missing `cohort_ref` values on bound evaluations by exact `(cohort_output, cohort_sha256)`."""
    out: list[dict[str, Any]] = []
    for subject in subjects:
        existing = subject.get("cohort_ref")
        resolved = existing or published_output_ref(index, subject.get("cohort_output"), subject.get("cohort_sha256"))
        if mutate and isinstance(subject, dict):
            if not existing and resolved:
                subject["cohort_ref"] = resolved
            out.append(subject)
        else:
            out.append(dict(subject, cohort_ref=resolved))
    return out


def verdict_bucket(overall_verdict: str, *, retracted: bool = False) -> str:
    """Canonical 5-way verdict bucket preserving the original verdict string on records.

    Note: non-verified, non-contradicted, non-skip verdicts (including NATIVE_EMPTY_COHORT
    and any future unrecognized verdict string) intentionally fall back to 'unassessed' so
    the 5-bucket partition remains closed until an explicit mapping is added here.
    """
    if retracted:
        return "retracted"
    v = str(overall_verdict or "").upper()
    if v in ("VERIFIED", "BACKBONE_ONLY_VERIFIED"):
        return "verified"
    if v in ("CONTRADICTED", "REJECTED"):
        return "contradicted"
    if v == "NOT_APPLICABLE":
        return "not_applicable"
    return "unassessed"


@dataclass(frozen=True)
class VerificationState:
    """Single canonical read-only verification state projected for one Job."""

    job_id: str
    capability: str
    overall_verdict: str
    applicable: bool
    recorded_verdict: str = ""
    retracted: bool = False
    from_receipt_row: bool = False
    verifier_id: str | None = None
    verifier_digest: str | None = None
    verifier_scope: str | None = None
    operator_version: str | None = None
    receipt_artifact_ref: str | None = None
    receipt_sha256: str | None = None
    schema_valid: bool | None = None
    schema_failed: bool = False
    evaluation_failed: bool = False
    evaluation_error: dict[str, Any] | None = None
    eligible_member_count: int = 0
    blocked_member_count: int = 0
    skip_reason: str | None = None
    summary: Mapping[str, Any] = ()  # type: ignore[assignment]
    summary_unreadable: bool = False
    legacy_chiral_inversion_count: int = 0
    legacy_receptor_mutation_count: int = 0
    settlement_event_id: int | None = None

    def _common_fields(self) -> dict[str, Any]:
        return {
            "job_id": self.job_id,
            "capability": self.capability,
            "verifier_id": self.verifier_id,
            "verifier_digest": self.verifier_digest,
            "verifier_scope": self.verifier_scope,
            "operator_version": self.operator_version,
            "receipt_sha256": self.receipt_sha256,
            "schema_valid": self.schema_valid,
            "evaluation_error": self.evaluation_error,
            "eligible_member_count": self.eligible_member_count,
            "blocked_member_count": self.blocked_member_count,
            "retracted": self.retracted,
        }

    def to_envelope_dict(self) -> dict[str, Any]:
        obs = self.summary.get("observations_summary") if isinstance(self.summary, Mapping) else None
        return {
            **self._common_fields(),
            "overall_scientific_verdict": self.overall_verdict,
            "receipt_artifact_ref": self.receipt_artifact_ref,
            **({"observations_summary": obs} if isinstance(obs, Mapping) else {}),
        }

    def to_report_record_kwargs(self) -> dict[str, Any]:
        obs = self.summary.get("observations_summary") if isinstance(self.summary, Mapping) else None
        return {
            **self._common_fields(),
            "overall_verdict": self.overall_verdict,
            "receipt_ref": self.receipt_artifact_ref,
            **({"observations_summary": obs} if isinstance(obs, Mapping) else {}),
        }

    def to_sealed_job_fields(self) -> dict[str, Any]:
        """Serialize recorded verification or explicit skip for sealed export (`jobs[]`)."""
        if self.applicable:
            rec: dict[str, Any] = {
                "overall_scientific_verdict": self.overall_verdict,
                "recorded_verdict": self.recorded_verdict,
                "artifact_ref": self.receipt_artifact_ref,
                "sha256": self.receipt_sha256,
                "verifier_id": self.verifier_id,
                "verifier_digest": self.verifier_digest,
                "verifier_scope": self.verifier_scope,
                "operator_version": self.operator_version,
                "schema_valid": self.schema_valid,
                "evaluation_error": self.evaluation_error,
                "eligible_member_count": self.eligible_member_count,
                "blocked_member_count": self.blocked_member_count,
                "retracted": bool(self.retracted),
            }
            obs = self.summary.get("observations_summary") if isinstance(self.summary, Mapping) else None
            if isinstance(obs, Mapping):
                rec["observations_summary"] = obs
            return {"sci_verification_receipt": rec}
        skip_doc: dict[str, Any] = {
            "applicable": False,
            "operator_version": self.operator_version,
        }
        if self.skip_reason is not None:
            skip_doc["reason"] = self.skip_reason
        if self.verifier_id is not None:
            skip_doc["verifier_id"] = self.verifier_id
        if self.verifier_digest is not None:
            skip_doc["verifier_digest"] = self.verifier_digest
        if self.verifier_scope is not None:
            skip_doc["verifier_scope"] = self.verifier_scope
        return {"verification_skip": skip_doc}


def project_recorded_verification(
    *,
    job_id: str,
    capability: str,
    receipt: Mapping[str, Any] | None = None,
    skip: Mapping[str, Any] | None = None,
    receipt_row: Mapping[str, Any] | None = None,
    evaluation_record: Mapping[str, Any] | None = None,
    summary: Mapping[str, Any] | None = None,
    summary_invalid: bool = False,
    retracted: bool = False,
    published_refs: Collection[str] | None = None,
) -> VerificationState | None:
    """Single pure decoder for recorded receipt / explicit verification_skip / evaluation_record.

    Precedence: receipt_row (even if retracted -> applicable=True, never skip) >
    outcome/sealed receipt > sealed evaluation_record > explicit verification_skip (NOT_APPLICABLE).
    """
    if receipt_row is not None:
        sdict: dict[str, Any] = dict(summary) if isinstance(summary, Mapping) else {}
        recorded = str(receipt_row.get("overall_scientific_verdict") or "")
        verdict = str(sdict.get("overall_scientific_verdict") or recorded)
        sv = sdict.get("schema_valid")
        eval_err = sdict.get("evaluation_error_detail")
        schema_failed = (sv is False) if "schema_checked_count" in sdict else (receipt_row.get("schema_valid") == 0)
        settle_ev = sdict.get("settlement_event_id")
        return VerificationState(
            job_id=job_id, capability=str(receipt_row.get("capability") or capability),
            overall_verdict=verdict, recorded_verdict=recorded,
            applicable=True, retracted=retracted, from_receipt_row=True,
            verifier_id=sdict.get("verifier_id"), verifier_digest=sdict.get("verifier_digest"),
            verifier_scope=sdict.get("verifier_scope"), operator_version=receipt_row.get("operator_version"),
            receipt_artifact_ref=receipt_row.get("receipt_artifact_ref"), receipt_sha256=receipt_row.get("receipt_sha256"),
            schema_valid=sv if type(sv) is bool else None, schema_failed=schema_failed,
            evaluation_failed=bool(summary_invalid or sdict.get("evaluation_error")),
            evaluation_error=eval_err if isinstance(eval_err, dict) else None,
            eligible_member_count=_safe_count(sdict.get("eligible_member_count")),
            blocked_member_count=_safe_count(sdict.get("blocked_member_count")),
            summary=sdict,
            summary_unreadable=bool(summary_invalid),
            legacy_chiral_inversion_count=int(receipt_row.get("chiral_inversion_count") or 0),
            legacy_receptor_mutation_count=int(receipt_row.get("receptor_mutation_count") or 0),
            settlement_event_id=int(settle_ev) if type(settle_ev) is int else None,
        )

    if isinstance(receipt, Mapping) and receipt.get("overall_scientific_verdict"):
        rref = receipt.get("artifact_ref")
        if published_refs is None or not rref or rref in published_refs:
            sv, eval_err = receipt.get("schema_valid"), receipt.get("evaluation_error")
            verdict = str(receipt["overall_scientific_verdict"])
            rec_v = str(receipt.get("recorded_verdict") or verdict)
            is_retracted = bool(retracted or receipt.get("retracted"))
            obs = receipt.get("observations_summary")
            sdict: dict[str, Any] = {"observations_summary": obs} if isinstance(obs, Mapping) else {}
            return VerificationState(
                job_id=job_id, capability=capability,
                overall_verdict=verdict, recorded_verdict=rec_v,
                applicable=True, retracted=is_retracted, from_receipt_row=False,
                verifier_id=receipt.get("verifier_id"), verifier_digest=receipt.get("verifier_digest"),
                verifier_scope=receipt.get("verifier_scope"), operator_version=receipt.get("operator_version"),
                receipt_artifact_ref=rref, receipt_sha256=receipt.get("sha256"),
                schema_valid=sv if type(sv) is bool else None, schema_failed=(sv is False),
                evaluation_failed=bool(eval_err), evaluation_error=eval_err if isinstance(eval_err, dict) else None,
                eligible_member_count=_safe_count(receipt.get("eligible_member_count")),
                blocked_member_count=_safe_count(receipt.get("blocked_member_count")), summary=sdict,
            )

    if isinstance(evaluation_record, Mapping) and isinstance(evaluation_record.get("scientific_receipt"), Mapping):
        srec = evaluation_record["scientific_receipt"]
        sdict = dict(srec["summary"]) if isinstance(srec.get("summary"), Mapping) else {}
        verdict = sdict.get("overall_scientific_verdict") or srec.get("overall_verdict")
        if verdict:
            sv, eval_err = sdict.get("schema_valid"), sdict.get("evaluation_error_detail")
            rec_v = str(srec.get("overall_verdict") or verdict)
            is_retracted = bool(retracted or srec.get("retracted") or sdict.get("retracted"))
            return VerificationState(
                job_id=job_id, capability=str(evaluation_record.get("capability") or capability),
                overall_verdict=str(verdict), recorded_verdict=rec_v,
                applicable=True, retracted=is_retracted, from_receipt_row=False,
                verifier_id=sdict.get("verifier_id") or srec.get("verifier_id"),
                verifier_digest=sdict.get("verifier_digest") or srec.get("verifier_digest"),
                verifier_scope=sdict.get("verifier_scope") or srec.get("verifier_scope"),
                operator_version=sdict.get("operator_version") or srec.get("operator_version"),
                receipt_artifact_ref=srec.get("receipt_artifact_ref"), receipt_sha256=srec.get("receipt_sha256"),
                schema_valid=sv if type(sv) is bool else None, schema_failed=(sv is False),
                evaluation_failed=bool(sdict.get("evaluation_error") or eval_err),
                evaluation_error=eval_err if isinstance(eval_err, dict) else None,
                eligible_member_count=_safe_count(sdict.get("eligible_member_count")),
                blocked_member_count=_safe_count(sdict.get("blocked_member_count")), summary=sdict,
            )

    if isinstance(skip, Mapping) and skip.get("applicable") is False:
        return VerificationState(
            job_id=job_id, capability=capability, overall_verdict="NOT_APPLICABLE",
            recorded_verdict="NOT_APPLICABLE",
            applicable=False, retracted=False, from_receipt_row=False,
            verifier_id=skip.get("verifier_id"), verifier_digest=skip.get("verifier_digest"),
            verifier_scope=skip.get("verifier_scope"), operator_version=skip.get("operator_version"),
            skip_reason=skip.get("reason") if isinstance(skip.get("reason"), str) else None,
            summary={},
        )
    return None


def project_run_verification_states(
    conn: sqlite3.Connection,
    run_id: str,
    *,
    jobs_by_id: Mapping[str, Mapping[str, Any]] | None = None,
    settled_outcomes: Mapping[str, tuple[str, Mapping[str, Any]]] | None = None,
    published_refs: Collection[str] | None = None,
    as_of_seq: int | None = None,
    check_retraction: bool = False,
    evidence_query: Any = None,
    retraction_checker: Callable[[str], bool] | None = None,
    job_ids: Collection[str] | None = None,
) -> dict[str, VerificationState]:
    """Batch cursor-aware read of recorded verification/skip/retraction states for a Run."""
    states: dict[str, VerificationState] = {}
    target_ids = sorted(set(job_ids)) if job_ids is not None else None
    if target_ids is not None and not target_ids:
        return states
    if as_of_seq is not None and published_refs is None and _has_table(conn, "events"):
        published_refs = {
            str(r[0])
            for r in conn.execute(
                "SELECT subject_id FROM events WHERE run_id=? AND kind='artifact.published' AND event_id<=?",
                (run_id, as_of_seq),
            )
            if r[0]
        }

    reader = evidence_query

    def _is_retracted(ref: Any) -> bool:
        nonlocal reader
        if not check_retraction or not ref:
            return False
        if retraction_checker is not None:
            return bool(retraction_checker(str(ref)))
        if reader is None:
            factory = _RETRACTION_QUERY_FACTORY
            if factory is None:
                from ..p0 import v62_sources  # Lazy fallback only if upper layer did not register/inject.
                factory = _RETRACTION_QUERY_FACTORY or (
                    lambda c, r, cur: v62_sources.default_evidence_query(c, r, through_event=cur)
                )
            reader = factory(conn, run_id, as_of_seq)
        return reader.source(ref).reason_code == "SOURCE_RETRACTED"

    # Batch settlement visibility map across BOTH outcome_json and p0_sci_verification_receipts (O(1) SQL).
    any_settle_events: set[str] | None = None
    ok_settle_at_cursor: set[str] | None = None

    def _settled_at_cursor(jid: str) -> bool:
        nonlocal any_settle_events, ok_settle_at_cursor
        if as_of_seq is None:
            return True
        if any_settle_events is None:
            any_settle_events, ok_settle_at_cursor = _batch_settled_jobs_at(conn, run_id, int(as_of_seq))
        if jid not in any_settle_events:
            return True
        return jid in (ok_settle_at_cursor or ())

    job_settled: dict[str, bool] = {}
    if jobs_by_id is not None:
        job_settled = {str(jid): bool(info.get("settled")) for jid, info in jobs_by_id.items()}

    if settled_outcomes is not None:
        outcome_items: Iterable[tuple[str, str, Mapping[str, Any]]] = (
            (jid, cap, out)
            for jid, (cap, out) in settled_outcomes.items()
            if (target_ids is None or jid in target_ids) and job_settled.get(jid, True)
        )
    elif _has_table(conn, "jobs"):
        where = "run_id=?" + (f" AND job_id IN ({','.join('?' for _ in target_ids)})" if target_ids is not None else "")
        qargs: list[Any] = [run_id, *(target_ids or ())]
        outcome_items = []
        for raw_jid, cap_id, cap_ver, status, raw_outcome in conn.execute(
            f"SELECT job_id, capability_id, capability_version, status, outcome_json FROM jobs WHERE {where} ORDER BY rowid ASC",
            qargs,
        ):
            jid = str(raw_jid)
            if jid in job_settled:
                settled = job_settled[jid]
            elif as_of_seq is not None:
                settled = str(status) in _TERMINAL_JOB_STATES and _settled_at_cursor(jid)
            else:
                settled = str(status) in _TERMINAL_JOB_STATES
            job_settled[jid] = settled
            if not settled or not raw_outcome:
                continue
            try:
                outcome = json.loads(raw_outcome)
            except ValueError:
                continue
            if isinstance(outcome, dict):
                outcome_items.append((jid, f"{cap_id}@{cap_ver}", outcome))
    else:
        outcome_items = ()

    for jid, cap, outcome in outcome_items:
        receipt = outcome.get("sci_verification_receipt")
        skip = outcome.get("verification_skip")
        rref = receipt.get("artifact_ref") if isinstance(receipt, Mapping) else None
        state = project_recorded_verification(
            job_id=jid, capability=cap,
            receipt=receipt if isinstance(receipt, Mapping) else None,
            skip=skip if isinstance(skip, Mapping) else None,
            retracted=_is_retracted(rref) if isinstance(receipt, Mapping) else False,
            published_refs=published_refs,
        )
        if state is not None:
            states[jid] = state

    if _has_table(conn, "p0_sci_verification_receipts"):
        relation, params = receipts_at(conn, as_of_seq)
        sql = (
            f"SELECT job_id, capability, receipt_artifact_ref, receipt_sha256, "
            f"overall_scientific_verdict, operator_version, schema_valid, "
            f"chiral_inversion_count, receptor_mutation_count, summary_json "
            f"FROM {relation} WHERE run_id=?"
        )
        qparams: list[Any] = [*params, run_id]
        if target_ids is not None:
            sql += f" AND job_id IN ({','.join('?' for _ in target_ids)})"
            qparams.extend(target_ids)
        sql += " ORDER BY job_id ASC"
        for raw_jid, cap, rref, rsha, verdict, op_ver, raw_sv, raw_chiral, raw_mut, raw_summary in conn.execute(sql, qparams):
            jid = str(raw_jid)
            if jid in job_settled and not job_settled[jid]:
                continue
            if as_of_seq is not None:
                if rref and rref not in (published_refs or ()):
                    continue
                if jid not in job_settled and not _settled_at_cursor(jid):
                    continue
            parsed_summary = read_receipt_summary(raw_summary)
            state = project_recorded_verification(
                job_id=jid, capability=str(cap),
                receipt_row={
                    "job_id": jid, "capability": cap, "receipt_artifact_ref": rref,
                    "receipt_sha256": rsha, "overall_scientific_verdict": verdict,
                    "operator_version": op_ver, "schema_valid": raw_sv,
                    "chiral_inversion_count": raw_chiral, "receptor_mutation_count": raw_mut,
                },
                summary=parsed_summary if isinstance(parsed_summary, Mapping) else None,
                summary_invalid=(parsed_summary is None),
                retracted=_is_retracted(rref),
            )
            if state is not None:
                states[jid] = state

    return states


def project_job_verification_state(
    conn: sqlite3.Connection,
    run_id: str,
    job_id: str | None,
    *,
    as_of_seq: int | None = None,
    check_retraction: bool = True,
    evidence_query: Any = None,
    retraction_checker: Callable[[str], bool] | None = None,
) -> VerificationState | None:
    """Project the recorded verification/skip/retraction state of a single Job, or None if unrecorded."""
    if not job_id:
        return None
    return project_run_verification_states(
        conn, run_id, as_of_seq=as_of_seq, check_retraction=check_retraction,
        evidence_query=evidence_query, retraction_checker=retraction_checker, job_ids=(job_id,),
    ).get(job_id)
