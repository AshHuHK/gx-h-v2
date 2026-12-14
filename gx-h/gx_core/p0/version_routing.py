"""Module 1: Formal version routing, deterministic routing triplets, layered fixed-receptor
verification, and adjacent-version semantic-diff advisories.

Design invariants:
- Zero subjective motive guessing: every add_node dispatch records the deterministic triplet
  `(requested_capability, resolved_capability, resolution_source)`.
- Verify-first before changing default routes: never force a failing compatibility check green.
  If a newer version fails layered verification, keep the verified existing binding (`@4`) and
  emit a concrete structured gap report.
- Pin & replay iron law: explicit `@version` pins, resumed historical runs, and
  `historical_replay=True` strictly preserve their bound versions.
- Never performs disk reads or subprocess verification inside an active SQLite write transaction.
"""
from __future__ import annotations

from functools import lru_cache
import hashlib
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
from typing import Any, Mapping

from .. import config
from ..domain import clock, ids
from . import catalog_index, upgrade_flags

RESOLUTION_SOURCES = (
    "explicit_pin",
    "historical_replay_pin",
    "single_authorized_version",
    "verified_default_route",
    "fallback_verified_binding",
    "site_unique_default",
    "quarantined_unverified_refused",
)

_ROUTING_SEMANTIC_ACTS_ON_KEYS = ("fixed_receptor", "evaluated_entity", "designed_entity")
_ROUTING_SEMANTIC_PARAM_KEYS = ("require_struct_conn", "forbidden_clearance_angstrom")

_EMITTED_SEMANTIC_WARNINGS: set[tuple[str, str, str]] = set()


def _routing_config_path() -> Path:
    return config.CONFIG_DIR / "version_routing.json"


@lru_cache(maxsize=4)
def _load_routing_config_cached(path_str: str, stat_key: tuple[int, int, int]) -> dict[str, Any]:
    del stat_key
    try:
        doc = json.loads(Path(path_str).read_text(encoding="utf-8"))
        return doc if isinstance(doc, dict) else {}
    except (OSError, ValueError):
        return {}


def _normalize_family(fam: Mapping[str, Any]) -> dict[str, Any]:
    """Derive verified_default_version and verified_fallback_versions from a single ordered
    `verified_versions` chain whenever declared, eliminating duplicate bookkeeping.

    Rejects mixed declarations containing both `verified_versions` and legacy split fields
    (`verified_default_version` / `verified_fallback_versions`) so conflicting declarations fail
    loudly instead of silently preferring one over the other.
    """
    out = dict(fam)
    if "verified_versions" in out:
        if "verified_default_version" in out or "verified_fallback_versions" in out:
            raise ValueError(
                "version_routing family cannot declare both 'verified_versions' and legacy "
                "'verified_default_version'/'verified_fallback_versions'"
            )
        chain = out.pop("verified_versions")
        if isinstance(chain, list):
            ordered = [str(v) for v in chain if isinstance(v, str) and v]
            if ordered:
                out["verified_default_version"] = ordered[0]
                out["verified_fallback_versions"] = ordered[1:]
                out["_verified_chain"] = tuple(ordered)
    return out


def routing_config(override_families: Mapping[str, Any] | None = None) -> dict[str, Any]:
    path = _routing_config_path()
    base: dict[str, Any] = {}
    if path.is_file():
        st = path.stat()
        base = _load_routing_config_cached(str(path), (st.st_ino, st.st_size, st.st_mtime_ns))
    families = {
        str(k): _normalize_family(v)
        for k, v in (base.get("families") or {}).items()
        if isinstance(v, Mapping)
    }
    if isinstance(override_families, Mapping):
        for k, v in override_families.items():
            if isinstance(v, Mapping):
                families[str(k)] = _normalize_family(v)
    return {"schema": base.get("schema", "gx.version_routing/1"), "families": families}


def family_declaration(
    family_id: str,
    *,
    routing_families: Mapping[str, Any] | None = None,
    routing_overrides: Mapping[str, Any] | None = None,
    include_unconfirmed_candidate: bool = True,
) -> dict[str, Any]:
    """Return normalized authoritative routing declaration for `family_id`.

    Shared by `resolve_with_receipt` and catalog/brief discovery so quarantine,
    compatibility confirmation, verified default, and ordered fallback semantics stay aligned.
    """
    families = (
        routing_families
        if isinstance(routing_families, Mapping)
        else routing_config(routing_overrides).get("families", {})
    )
    fam = families.get(family_id) if isinstance(families, Mapping) else None
    if not isinstance(fam, Mapping):
        return {
            "declared": False,
            "compatibility_confirmed": False,
            "verified_default": None,
            "ordered_fallbacks": (),
            "quarantined": frozenset(),
            "quarantined_reasons": {},
        }
    fam = _normalize_family(fam)
    quarantined: set[str] = {
        str(v) for v in (fam.get("quarantined_versions") or ()) if isinstance(v, str) and v
    }
    quarantined_reasons: dict[str, list[str]] = {}
    if isinstance(fam.get("quarantined_reasons"), Mapping):
        for k, v in fam["quarantined_reasons"].items():
            if isinstance(v, list):
                quarantined_reasons[str(k)] = [str(x) for x in v]
    confirmed = bool(fam.get("compatibility_confirmed"))
    if include_unconfirmed_candidate and fam.get("compatibility_confirmed") is False:
        cand_new = fam.get("candidate_newer_version")
        if isinstance(cand_new, str) and cand_new:
            quarantined.add(cand_new)
    if confirmed:
        default_cand = fam.get("verified_default_version") or fam.get("candidate_newer_version")
    else:
        default_cand = fam.get("verified_default_version") or fam.get("legacy_verified_version")
    verified_default = (
        str(default_cand)
        if isinstance(default_cand, str) and default_cand and default_cand not in quarantined
        else None
    )
    fb_seq = (
        (*(fam.get("verified_fallback_versions") or ()), fam.get("legacy_verified_version"))
        if confirmed
        else (fam.get("legacy_verified_version"),)
    )
    ordered_fallbacks: list[str] = []
    for cand in fb_seq:
        if (
            isinstance(cand, str)
            and cand
            and cand != verified_default
            and cand not in quarantined
            and cand not in ordered_fallbacks
        ):
            ordered_fallbacks.append(cand)
    return {
        "declared": True,
        "compatibility_confirmed": confirmed,
        "verified_default": verified_default,
        "ordered_fallbacks": tuple(ordered_fallbacks),
        "quarantined": frozenset(quarantined),
        "quarantined_reasons": quarantined_reasons,
    }


def ensure_tables(conn: sqlite3.Connection) -> None:
    conn.execute(
        """CREATE TABLE IF NOT EXISTS p0_node_routing_receipts (
            node_id TEXT PRIMARY KEY,
            run_id TEXT NOT NULL,
            requested_capability TEXT NOT NULL,
            resolved_capability TEXT NOT NULL,
            resolution_source TEXT NOT NULL,
            gap_report_json TEXT,
            recorded_at TEXT NOT NULL
        )"""
    )
    conn.execute(
        """CREATE INDEX IF NOT EXISTS idx_p0_node_routing_receipts_run
        ON p0_node_routing_receipts(run_id, resolved_capability)"""
    )


def _run_is_historical_or_bound(
    conn: sqlite3.Connection | None,
    run_id: str | None,
    cap_id: str,
) -> tuple[bool, str | None]:
    """Return `(is_historical_replay, prior_bound_version)` for this run and capability family."""
    if conn is None or not run_id:
        return False, None
    historical = False
    try:
        row = conn.execute("SELECT inputs_json, status FROM runs WHERE run_id=?", (run_id,)).fetchone()
        if row:
            if row[1] and str(row[1]).upper() in ("CLOSED", "ARCHIVED", "COMPLETED"):
                historical = True
            if row[0]:
                doc = json.loads(row[0])
                for cand in (doc, doc.get("inputs") if isinstance(doc, dict) else None):
                    if isinstance(cand, dict) and (
                        cand.get("historical_replay")
                        or str(cand.get("study_class") or "").lower() == "historical_replay"
                        or (isinstance(cand.get("p0_spec"), dict) and cand["p0_spec"].get("historical_replay"))
                    ):
                        historical = True
                        break
    except (sqlite3.Error, ValueError):
        pass
    # Check if this run already pinned/executed a specific version of this capability family
    prior_ver = None
    try:
        node_rows = conn.execute(
            "SELECT json_extract(spec_json, '$.capability') FROM v6_nodes WHERE run_id=? ORDER BY rowid ASC",
            (run_id,),
        ).fetchall()
        for (ncap,) in node_rows:
            if isinstance(ncap, str) and "@" in ncap and ncap.rpartition("@")[0] == cap_id:
                prior_ver = ncap
                break
        if prior_ver is None:
            job_rows = conn.execute(
                "SELECT capability_id, capability_version FROM jobs WHERE run_id=? AND capability_id=? "
                "ORDER BY created_at ASC LIMIT 1",
                (run_id, cap_id),
            ).fetchone()
            if job_rows:
                prior_ver = f"{job_rows[0]}@{job_rows[1]}"
    except sqlite3.Error:
        pass
    return historical, prior_ver


def resolve_with_receipt(
    requested_cap: str,
    scope_info: dict[str, Any],
    *,
    conn: sqlite3.Connection | None = None,
    run_id: str | None = None,
    routing_overrides: Mapping[str, Any] | None = None,
    flag_overrides: dict[str, Any] | None = None,
) -> tuple[str | None, list[str], str | None, dict[str, Any] | None]:
    """Resolve `requested_cap` and emit deterministic routing triplet `(requested, resolved, source)`.

    Returns `(resolved_cap, choices, refusal_reason, routing_receipt)`.
    """
    enabled = scope_info["enabled"]
    selectable = scope_info["selectable"]
    disabled = scope_info["disabled"]
    is_banned = scope_info["is_banned"]
    eligible = enabled | set(selectable)
    formal_on = upgrade_flags.formal_version_routing(conn, run_id, overrides=flag_overrides)

    # 1. Explicit @version pin ALWAYS respected verbatim (pin & replay iron law)
    if "@" in requested_cap:
        if is_banned(requested_cap):
            return None, [], "banned", None
        if requested_cap in disabled:
            return None, [], "explicitly_disabled", None
        if requested_cap in eligible:
            historical, _ = _run_is_historical_or_bound(conn, run_id, requested_cap.rpartition("@")[0])
            source = "historical_replay_pin" if historical else "explicit_pin"
            receipt = {
                "requested_capability": requested_cap,
                "resolved_capability": requested_cap,
                "resolution_source": source,
            }
            return requested_cap, [], None, receipt
        return None, [], "outside_scope", None

    # 2. Unpinned capability_id
    if is_banned(requested_cap):
        return None, [], "banned", None
    unavailable = set(scope_info.get("unavailable") or ())
    raw_matches = sorted(k for k in eligible if k.rpartition("@")[0] == requested_cap)
    matches = [k for k in raw_matches if k not in disabled and not is_banned(k) and k not in unavailable]
    if not matches:
        if raw_matches and all(is_banned(k) for k in raw_matches):
            return None, [], "banned", None
        disabled_matches = sorted(
            k for k in (disabled | {k for k in raw_matches if k in disabled})
            if k.rpartition("@")[0] == requested_cap
        )
        if disabled_matches:
            return None, [], "explicitly_disabled", None
        return None, [], "outside_scope", None

    # 2a. Historical replay / sealed archive recovery that already bound a version of this family.
    # NEVER trigger `historical_replay_pin` for an active new run (`historical=False`) so a single-node
    # explicit trial of a quarantined/legacy version (e.g. `macrocycle-stage1-filter@5`) does NOT
    # contaminate subsequent sibling nodes' unpinned bare-capability requests (which still route to @7).
    historical, prior_ver = _run_is_historical_or_bound(conn, run_id, requested_cap)
    if historical and prior_ver and prior_ver in eligible and prior_ver not in disabled and not is_banned(prior_ver):
        receipt = {
            "requested_capability": requested_cap,
            "resolved_capability": prior_ver,
            "resolution_source": "historical_replay_pin",
        }
        return prior_ver, [], None, receipt

    # 2b. Check quarantine policy BEFORE single-version short-circuit!
    # Both default (`formal_on=False`) and formal (`formal_on=True`) configs enforce explicit
    # `quarantined_versions` for unpinned new tasks (`not historical`), while explicit `@version`
    # pins and historical replay ALWAYS preserve their original bound versions.
    # Guardrail #1: ONLY explicitly quarantined or compatibility-unverified versions are blocked;
    # normal signed single-version plugins pass straight through with zero extra config.
    fam_cfg = (
        routing_config(routing_overrides).get("families", {}).get(requested_cap)
        if not historical
        else None
    )
    off_setting = fam_cfg.get("default_when_flag_off") if isinstance(fam_cfg, dict) else False
    # A newly opted-in family may leave an older authorization on its original selection policy.
    # When declared as a string version in the family's ordered verified chain, that release and
    # every newer verified release in the chain satisfy the opt-in — checked strictly against the
    # actually selectable (non-disabled, non-banned, non-unavailable, non-quarantined) matches so
    # a disabled/quarantined higher version never alters routing for remaining versions.
    raw_quarantined: set[str] = (
        {str(v) for v in (fam_cfg.get("quarantined_versions") or ()) if isinstance(v, str) and v}
        if isinstance(fam_cfg, Mapping)
        else set()
    )
    selectable_unquarantined = {m for m in matches if m not in raw_quarantined}
    if isinstance(off_setting, str):
        norm_cfg = _normalize_family(fam_cfg) if isinstance(fam_cfg, Mapping) else {}
        v_chain = list(norm_cfg.get("_verified_chain") or ())
        if not v_chain:
            v_head = norm_cfg.get("verified_default_version") or norm_cfg.get("candidate_newer_version")
            v_chain = [
                *( [v_head] if isinstance(v_head, str) and v_head else [] ),
                *(v for v in (norm_cfg.get("verified_fallback_versions") or ()) if isinstance(v, str) and v),
            ]
        if off_setting in v_chain:
            opt_in_set = set(v_chain[: v_chain.index(off_setting) + 1])
            default_when_flag_off = bool(opt_in_set & selectable_unquarantined)
        else:
            default_when_flag_off = off_setting in selectable_unquarantined
    else:
        default_when_flag_off = bool(off_setting)
    fam = fam_cfg if (formal_on or default_when_flag_off) else None
    decl = family_declaration(
        requested_cap,
        routing_families={requested_cap: fam_cfg} if isinstance(fam_cfg, Mapping) else {},
        include_unconfirmed_candidate=isinstance(fam, Mapping),
    )
    quarantined: set[str] = set(decl["quarantined"])
    quarantined_reasons: dict[str, list[str]] = decl["quarantined_reasons"]

    unquarantined = [m for m in matches if m not in quarantined]

    def _quarantine_refusal_receipt(blocked_versions: list[str]) -> dict[str, Any]:
        reasons: list[str] = []
        for bv in blocked_versions:
            reasons.extend(quarantined_reasons.get(bv, []))
        if not reasons and isinstance(fam_cfg, dict):
            reasons.extend(str(x) for x in (fam_cfg.get("gaps") or ()))
        if not reasons:
            reasons.append(f"unverified_or_quarantined_versions:{','.join(blocked_versions)}")
        return {
            "requested_capability": requested_cap,
            "resolved_capability": None,
            "resolution_source": "quarantined_unverified_refused",
            "gap_report": {
                "rejected_candidate_versions": blocked_versions,
                "compatibility_confirmed": False,
                "summary": (
                    (fam_cfg.get("verification_summary") if isinstance(fam_cfg, dict) else None)
                    or f"No verified default version available for {requested_cap}; visible version(s) {blocked_versions} failed compatibility verification."
                ),
                "gaps": reasons,
            },
        }

    # If every visible version in scope is quarantined/unverified, refuse instead of short-circuiting!
    if not historical and matches and not unquarantined:
        return None, [], "no_verified_default_version", _quarantine_refusal_receipt(matches)

    # 2b-single. Only a single non-quarantined authorized version exists
    if len(unquarantined) == 1 and len(matches) == 1:
        source = "historical_replay_pin" if historical else "single_authorized_version"
        if isinstance(fam, dict) and decl["compatibility_confirmed"]:
            if unquarantined[0] == decl["verified_default"]:
                source = "verified_default_route"
        receipt = {
            "requested_capability": requested_cap,
            "resolved_capability": unquarantined[0],
            "resolution_source": source,
        }
        return unquarantined[0], [], None, receipt

    # 2c. Formal version routing table (when flag is ON, or family explicitly opts into default_when_flag_off)
    if (formal_on or default_when_flag_off) and not historical and isinstance(fam, dict):
        if decl["compatibility_confirmed"]:
            target_ver = decl["verified_default"]
            if isinstance(target_ver, str) and target_ver in unquarantined:
                receipt = {
                    "requested_capability": requested_cap,
                    "resolved_capability": target_ver,
                    "resolution_source": "verified_default_route",
                }
                return target_ver, [], None, receipt
            # Scope does not include newest verified default: select the first actually available
            # version strictly in declared fallback order (`decl["ordered_fallbacks"]`, which already
            # puts explicit fallbacks first and appends `legacy_verified_version` only if absent),
            # then label receipt provenance by whether the chosen release was in the explicit verified
            # chain or reached only via the legacy fallback tail.
            norm_fam = _normalize_family(fam)
            explicit_fallbacks = {
                str(v) for v in (norm_fam.get("verified_fallback_versions") or ()) if isinstance(v, str) and v
            }
            chosen_fb = next(
                (v for v in decl["ordered_fallbacks"] if isinstance(v, str) and v in unquarantined),
                None,
            )
            if chosen_fb is not None:
                if chosen_fb in explicit_fallbacks:
                    receipt = {
                        "requested_capability": requested_cap,
                        "resolved_capability": chosen_fb,
                        "resolution_source": "verified_default_route",
                    }
                    return chosen_fb, [], None, receipt
                blocked = [m for m in matches if m in quarantined]
                gap_list: list[str] = []
                for bv in blocked:
                    gap_list.extend(quarantined_reasons.get(bv, []))
                if not gap_list:
                    gap_list = list(fam.get("gaps") or ())
                receipt = {
                    "requested_capability": requested_cap,
                    "resolved_capability": chosen_fb,
                    "resolution_source": "fallback_verified_binding",
                    "gap_report": {
                        "candidate_newer_version": blocked[0] if blocked else fam.get("candidate_newer_version"),
                        "compatibility_confirmed": False,
                        "summary": fam.get("verification_summary") or "",
                        "gaps": gap_list,
                    },
                }
                return chosen_fb, [], None, receipt
        else:
            fallback_ver = decl["verified_default"]
            if isinstance(fallback_ver, str) and fallback_ver in unquarantined:
                receipt = {
                    "requested_capability": requested_cap,
                    "resolved_capability": fallback_ver,
                    "resolution_source": "fallback_verified_binding",
                    "gap_report": {
                        "candidate_newer_version": fam.get("candidate_newer_version"),
                        "compatibility_confirmed": False,
                        "summary": fam.get("verification_summary") or "",
                        "gaps": list(fam.get("gaps") or ()),
                    },
                }
                return fallback_ver, [], None, receipt

    # 2d. Fallback to existing site unique default (always excluding quarantined versions on new tasks)
    from . import atomic_select

    candidate_pool = unquarantined if not historical else matches
    groups = scope_info.get("pi_method_groups")
    if groups is None:
        site_versions = atomic_select._site_access_default_versions().get(requested_cap, set())
    else:
        # Named groups record site membership at opening. "*" also contains private grants.
        site_versions = {ref for name, refs in groups.items() if name != "*" for ref in refs}
    site_matches = sorted(m for m in candidate_pool if m in site_versions)
    if len(site_matches) == 1:
        receipt = {
            "requested_capability": requested_cap,
            "resolved_capability": site_matches[0],
            "resolution_source": "site_unique_default",
        }
        return site_matches[0], [], None, receipt

    return None, candidate_pool, "selection_required", None


def record_routing_receipt(
    tx: sqlite3.Connection,
    run_id: str,
    node_id: str,
    receipt: Mapping[str, Any],
) -> None:
    """Persist deterministic routing triplet inside the node-adoption short write transaction."""
    ensure_tables(tx)
    gap_json = ids.canonical_json(receipt["gap_report"]) if receipt.get("gap_report") else None
    tx.execute(
        """INSERT INTO p0_node_routing_receipts(
            node_id, run_id, requested_capability, resolved_capability,
            resolution_source, gap_report_json, recorded_at
        ) VALUES(?,?,?,?,?,?,?)
        ON CONFLICT(node_id) DO UPDATE SET
            requested_capability=excluded.requested_capability,
            resolved_capability=excluded.resolved_capability,
            resolution_source=excluded.resolution_source,
            gap_report_json=excluded.gap_report_json,
            recorded_at=excluded.recorded_at""",
        (
            node_id,
            run_id,
            str(receipt["requested_capability"]),
            str(receipt["resolved_capability"]),
            str(receipt["resolution_source"]),
            gap_json,
            clock.now_iso(),
        ),
    )


def routing_receipt_for_node(conn: sqlite3.Connection, node_id: str) -> dict[str, Any] | None:
    try:
        row = conn.execute(
            "SELECT * FROM p0_node_routing_receipts WHERE node_id=?", (node_id,)
        ).fetchone()
    except sqlite3.Error:
        return None
    if row is None:
        return None
    out = {
        "node_id": row["node_id"],
        "requested_capability": row["requested_capability"],
        "resolved_capability": row["resolved_capability"],
        "resolution_source": row["resolution_source"],
    }
    if row["gap_report_json"]:
        try:
            out["gap_report"] = json.loads(row["gap_report_json"])
        except ValueError:
            pass
    return out


# ---------------------------------------------------------------------------
# Lightweight adjacent-version semantic diff check (prompts once per diff)
# ---------------------------------------------------------------------------

def _numeric_version(cap: str) -> tuple[int, str]:
    ver = cap.rpartition("@")[2]
    try:
        return (int(ver), ver)
    except ValueError:
        return (-1, ver)


def check_adjacent_version_semantics(
    cards: list[dict[str, Any]] | tuple[dict[str, Any], ...] | None = None,
    *,
    capability_id: str | None = None,
    emit_once: bool = True,
    reset_cache: bool = False,
) -> list[dict[str, Any]]:
    """Inspect adjacent versions of each capability for routing-relevant semantic changes.

    Only reports diffs that can change version routing (e.g. `acts_on.fixed_receptor: true -> false/absent`,
    `acts_on.evaluated_entity: cyclic_peptide_binder -> cyclic_peptide_structure`,
    `parameter_defaults.require_struct_conn: true -> false`).
    When `emit_once=True`, each `(capability_id, prev_ver, next_ver)` advisory is returned once.
    """
    if reset_cache:
        _EMITTED_SEMANTIC_WARNINGS.clear()
    rows = list(cards) if cards is not None else list(catalog_index.installed_methods())
    by_family: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        cap = row.get("capability_version") or row.get("reference")
        if not isinstance(cap, str) or "@" not in cap:
            continue
        fam = cap.rpartition("@")[0]
        if capability_id and fam != capability_id:
            continue
        by_family.setdefault(fam, []).append(row)

    advisories: list[dict[str, Any]] = []
    for fam, items in sorted(by_family.items()):
        ordered = sorted(items, key=lambda r: _numeric_version(r.get("capability_version") or r.get("reference") or ""))
        for prev_row, next_row in zip(ordered, ordered[1:]):
            prev_cap = prev_row.get("capability_version") or prev_row.get("reference") or ""
            next_cap = next_row.get("capability_version") or next_row.get("reference") or ""
            key = (fam, prev_cap, next_cap)
            diffs: list[dict[str, Any]] = []
            prev_acts = prev_row.get("acts_on") if isinstance(prev_row.get("acts_on"), dict) else {}
            next_acts = next_row.get("acts_on") if isinstance(next_row.get("acts_on"), dict) else {}
            for ak in _ROUTING_SEMANTIC_ACTS_ON_KEYS:
                pv = prev_acts.get(ak)
                nv = next_acts.get(ak)
                if pv != nv and (pv is not None or nv is not None):
                    diffs.append({
                        "field": f"acts_on.{ak}",
                        "previous": pv,
                        "current": nv,
                        "routing_impact": True,
                    })
            prev_params = prev_row.get("parameter_defaults") if isinstance(prev_row.get("parameter_defaults"), dict) else {}
            next_params = next_row.get("parameter_defaults") if isinstance(next_row.get("parameter_defaults"), dict) else {}
            for pk in _ROUTING_SEMANTIC_PARAM_KEYS:
                pv = prev_params.get(pk)
                nv = next_params.get(pk)
                if pv != nv and pv is not None and nv is not None:
                    diffs.append({
                        "field": f"parameter_defaults.{pk}",
                        "previous": pv,
                        "current": nv,
                        "routing_impact": True,
                    })
            if not diffs:
                continue
            if emit_once and key in _EMITTED_SEMANTIC_WARNINGS:
                continue
            if emit_once:
                _EMITTED_SEMANTIC_WARNINGS.add(key)
            advisories.append({
                "capability_id": fam,
                "previous_version": prev_cap,
                "next_version": next_cap,
                "semantic_diffs": diffs,
                "summary": (
                    f"Routing-relevant semantic change between {prev_cap} and {next_cap}: "
                    + "; ".join(f"{d['field']}: {d['previous']!r} -> {d['current']!r}" for d in diffs)
                ),
            })
    return advisories


# ---------------------------------------------------------------------------
# Layered fixed-receptor verification (formal entry -> plugin body, honest gap report)
# ---------------------------------------------------------------------------

_AA3_TO_1 = {
    "ALA": "A", "ARG": "R", "ASN": "N", "ASP": "D", "CYS": "C",
    "GLN": "Q", "GLU": "E", "GLY": "G", "HIS": "H", "ILE": "I",
    "LEU": "L", "LYS": "K", "MET": "M", "PHE": "F", "PRO": "P",
    "SER": "S", "THR": "T", "TRP": "W", "TYR": "Y", "VAL": "V",
}


def extract_chain_sequences_from_mmcif(text: str) -> dict[str, str]:
    """Deterministic lightweight stdlib parser extracting per-chain 1-letter sequences from mmCIF."""
    chains: dict[str, list[tuple[str, str]]] = {}
    seen: set[tuple[str, str, str]] = set()
    lines = text.splitlines()
    i, n = 0, len(lines)
    while i < n:
        if lines[i].strip() == "loop_":
            i += 1
            cols: list[str] = []
            while i < n and lines[i].strip().startswith("_"):
                cols.append(lines[i].strip())
                i += 1
            if cols and cols[0].startswith("_atom_site."):
                names = [c.split(".", 1)[1] for c in cols]
                idx = {name: k for k, name in enumerate(names)}
                c_ch = idx.get("auth_asym_id", idx.get("label_asym_id"))
                c_seq = idx.get("auth_seq_id", idx.get("label_seq_id"))
                c_comp = idx.get("auth_comp_id", idx.get("label_comp_id"))
                c_grp = idx.get("group_PDB")
                while i < n:
                    ln = lines[i].strip()
                    if not ln or ln.startswith(("#", "_", "loop_", "data_")):
                        break
                    parts = ln.split()
                    if len(parts) >= len(names) and c_ch is not None and c_seq is not None and c_comp is not None:
                        grp = parts[c_grp] if c_grp is not None else "ATOM"
                        if grp in ("ATOM", "HETATM"):
                            ch = parts[c_ch]
                            seq_id = parts[c_seq]
                            comp = parts[c_comp].upper()
                            key = (ch, seq_id, comp)
                            if key not in seen and comp in _AA3_TO_1:
                                seen.add(key)
                                chains.setdefault(ch, []).append((seq_id, _AA3_TO_1[comp]))
                    i += 1
                continue
        i += 1
    return {ch: "".join(aa for _, aa in res_list) for ch, res_list in chains.items()}


def check_receptor_chain_integrity(
    structure_text: str,
    target_spec: Mapping[str, Any],
) -> dict[str, Any]:
    """Compare locked receptor chain sequence(s) in structure against TargetSpec entities[].sequence."""
    observed = extract_chain_sequences_from_mmcif(structure_text)
    mismatches: list[dict[str, Any]] = []
    checked_chains: list[str] = []
    for ent in target_spec.get("entities") or ():
        if not isinstance(ent, Mapping):
            continue
        role = str(ent.get("role") or "").lower()
        if role not in ("target", "receptor"):
            continue
        ch = str(ent.get("chain") or "").strip()
        expected_seq = str(ent.get("sequence") or "").strip().upper()
        if not ch or not expected_seq:
            continue
        checked_chains.append(ch)
        obs_seq = observed.get(ch, "")
        if obs_seq != expected_seq:
            diffs = [
                {"pos": idx + 1, "expected": a, "observed": b}
                for idx, (a, b) in enumerate(zip(expected_seq, obs_seq))
                if a != b
            ]
            mismatches.append({
                "chain": ch,
                "expected_len": len(expected_seq),
                "observed_len": len(obs_seq),
                "expected_sha256": hashlib.sha256(expected_seq.encode("utf-8")).hexdigest()[:16],
                "observed_sha256": hashlib.sha256(obs_seq.encode("utf-8")).hexdigest()[:16],
                "point_diffs": diffs[:8],
            })
    return {
        "checked_chains": checked_chains,
        "intact": len(mismatches) == 0 and len(checked_chains) > 0,
        "mismatches": mismatches,
    }


def _build_synthetic_fixed_receptor_fixture(work_dir: Path) -> dict[str, Any]:
    """Create a deterministic fixed-receptor cyclic-peptide positive complex + receptor-rewritten negative."""
    # Receptor chain A: 6-residue backbone MET-ALA-GLY-SER-THR-VAL far from binder
    # Binder chain P: 6-residue head-to-tail closed cyclic peptide GLY-ALA-PRO-GLY-ALA-PRO
    # with valid C_last-N_first amide geometry (1.33 A, no OXT, native _struct_conn).
    def _make_cif(receptor_res: list[str]) -> str:
        lines = [
            "data_stage1_verify",
            "loop_",
            "_atom_site.group_PDB",
            "_atom_site.id",
            "_atom_site.type_symbol",
            "_atom_site.label_atom_id",
            "_atom_site.label_alt_id",
            "_atom_site.label_comp_id",
            "_atom_site.label_asym_id",
            "_atom_site.label_entity_id",
            "_atom_site.label_seq_id",
            "_atom_site.pdbx_PDB_ins_code",
            "_atom_site.Cartn_x",
            "_atom_site.Cartn_y",
            "_atom_site.Cartn_z",
            "_atom_site.occupancy",
            "_atom_site.B_iso_or_equiv",
            "_atom_site.auth_seq_id",
            "_atom_site.auth_comp_id",
            "_atom_site.auth_asym_id",
            "_atom_site.auth_atom_id",
            "_atom_site.pdbx_PDB_model_num",
        ]
        aid = 1
        # Chain A (fixed receptor) placed at x = 20..40, well clear of binder at origin
        for r_idx, comp in enumerate(receptor_res, start=1):
            base_x = 20.0 + (r_idx - 1) * 3.8
            for aname, el, dx, dy, dz in (
                ("N", "N", 0.0, 0.0, 0.0),
                ("CA", "C", 1.46, 0.0, 0.0),
                ("C", "C", 2.40, 1.20, 0.0),
                ("O", "O", 2.40, 2.42, 0.0),
            ):
                lines.append(
                    f"ATOM {aid} {el} {aname} . {comp} A 1 {r_idx} ? "
                    f"{base_x + dx:.3f} {dy:.3f} {dz:.3f} 1.00 10.00 {r_idx} {comp} A {aname} 1"
                )
                aid += 1
        # Chain P (6-residue closed ring on circle of radius 3.4 A so all non-adjacent atoms > 2.4 A
        # and C_6 -> N_1 = 1.33 A with valid peptide angles and CA_6 -> CA_1 >= 3.8 A)
        import math
        binder_res = ["GLY", "ALA", "PRO", "GLY", "ALA", "PRO"]
        n_res = len(binder_res)
        radius = 4.2
        cas = [
            (radius * math.cos(2.0 * math.pi * k / n_res), radius * math.sin(2.0 * math.pi * k / n_res), 0.0)
            for k in range(n_res)
        ]
        # Precompute peptide C_k and N_{k+1} on each chord with a 0.85 A radial bulge so:
        # |C_k - N_{k+1}| = 1.330 A, CA-C-N ~ 149 deg in [85,155], C-N-CA ~ 149 deg in [85,180], O-C-N = 90 deg.
        c_pos: list[tuple[float, float, float]] = [(0.0, 0.0, 0.0)] * n_res
        n_pos: list[tuple[float, float, float]] = [(0.0, 0.0, 0.0)] * n_res
        for k in range(n_res):
            a = cas[k]
            b = cas[(k + 1) % n_res]
            mx, my = 0.5 * (a[0] + b[0]), 0.5 * (a[1] + b[1])
            mnorm = math.hypot(mx, my) or 1.0
            rx, ry = mx / mnorm, my / mnorm
            dx, dy = b[0] - a[0], b[1] - a[1]
            dnorm = math.hypot(dx, dy) or 1.0
            tx, ty = dx / dnorm, dy / dnorm
            bulge = 0.85
            c_pos[k] = (mx - 0.665 * tx + bulge * rx, my - 0.665 * ty + bulge * ry, 0.0)
            n_pos[(k + 1) % n_res] = (mx + 0.665 * tx + bulge * rx, my + 0.665 * ty + bulge * ry, 0.0)
        for k, comp in enumerate(binder_res):
            nx, ny, nz = n_pos[k]
            ca_cur = cas[k]
            cx, cy, cz = c_pos[k]
            ox, oy, oz = cx, cy, 1.23
            r_idx = k + 1
            for aname, el, x, y, z in (
                ("N", "N", nx, ny, nz),
                ("CA", "C", ca_cur[0], ca_cur[1], ca_cur[2]),
                ("C", "C", cx, cy, cz),
                ("O", "O", ox, oy, oz),
            ):
                lines.append(
                    f"ATOM {aid} {el} {aname} . {comp} P 2 {r_idx} ? "
                    f"{x:.3f} {y:.3f} {z:.3f} 1.00 10.00 {r_idx} {comp} P {aname} 1"
                )
                aid += 1
        lines.extend([
            "#",
            "loop_",
            "_struct_conn.id",
            "_struct_conn.conn_type_id",
            "_struct_conn.ptnr1_label_asym_id",
            "_struct_conn.ptnr1_label_comp_id",
            "_struct_conn.ptnr1_label_seq_id",
            "_struct_conn.ptnr1_label_atom_id",
            "_struct_conn.ptnr1_auth_asym_id",
            "_struct_conn.ptnr1_auth_comp_id",
            "_struct_conn.ptnr1_auth_seq_id",
            "_struct_conn.ptnr1_auth_atom_id",
            "_struct_conn.ptnr2_label_asym_id",
            "_struct_conn.ptnr2_label_comp_id",
            "_struct_conn.ptnr2_label_seq_id",
            "_struct_conn.ptnr2_label_atom_id",
            "_struct_conn.ptnr2_auth_asym_id",
            "_struct_conn.ptnr2_auth_comp_id",
            "_struct_conn.ptnr2_auth_seq_id",
            "_struct_conn.ptnr2_auth_atom_id",
            "_struct_conn.details",
            "covale1 covale P PRO 6 C P PRO 6 C P GLY 1 N P GLY 1 N native_head_tail_amide",
            "#",
        ])
        return "\n".join(lines) + "\n"

    pos_text = _make_cif(["MET", "ALA", "GLY", "SER", "THR", "VAL"])
    # Negative control: rewrite receptor chain A residues 1-3 (MET-ALA-GLY -> TRP-TYR-PHE) while keeping forbidden res 6 (VAL) intact
    neg_text = _make_cif(["TRP", "TYR", "PHE", "SER", "THR", "VAL"])

    pos_path = work_dir / "positive_fixed_receptor.cif"
    neg_path = work_dir / "negative_rewritten_receptor.cif"
    pos_path.write_text(pos_text, encoding="utf-8")
    neg_path.write_text(neg_text, encoding="utf-8")

    spec = {
        "schema": "gx.target_spec/2",
        "target_id": "verify_fixed_receptor_ref",
        "screening": {"decision": "permitted", "reason": "Offline verification fixture"},
        "entities": [
            {"chain": "A", "role": "receptor", "sequence": "MAGSTV"},
        ],
        "hotspot_origin": "literature",
        "hotspot_residues": [{"chain": "A", "number": 4, "scheme": "auth", "expected_residue": "SER"}],
        "forbidden_residues": [{"chain": "A", "number": 6, "scheme": "auth", "expected_residue": "VAL"}],
        "forbidden_clearance_angstrom": 4.0,
        "design_constraints": {
            "chemistry": "head_to_tail_amide",
            "length_min": 6,
            "length_max": 14,
            "fixed_receptor": True,
        },
    }
    spec_path = work_dir / "target_spec.json"
    spec_path.write_text(json.dumps(spec, indent=2) + "\n", encoding="utf-8")
    return {
        "target_spec": spec,
        "target_spec_path": spec_path,
        "target_spec_sha256": hashlib.sha256(spec_path.read_bytes()).hexdigest(),
        "positive_path": pos_path,
        "positive_text": pos_text,
        "positive_sha256": hashlib.sha256(pos_path.read_bytes()).hexdigest(),
        "negative_path": neg_path,
        "negative_text": neg_text,
        "negative_sha256": hashlib.sha256(neg_path.read_bytes()).hexdigest(),
    }


def verify_stage1_v5_layered(
    *,
    enforce_upstream_receptor_guard: bool = False,
) -> dict[str, Any]:
    """Run honest layered verification of `macrocycle-stage1-filter@5` from formal entry to plugin body.

    Never forces green: explicitly documents who checked using what reference and whether
    upstream entry, plugin body, or neither blocked the receptor-rewritten negative control.
    """
    from . import method_selection_guard

    plugin_dir = config.HARNESS_ROOT / "plugins" / "installed" / "org.gx.macrocycle-stage1-filter" / "1.3.0"
    script_path = plugin_dir / "job-scripts" / "macrocycle_stage1_filter.py"
    manifest_path = plugin_dir / "methods" / "macrocycle-stage1-filter.json"
    manifest_v4_path = (
        config.HARNESS_ROOT / "plugins" / "installed" / "org.gx.macrocycle-stage1-filter" / "1.2.1"
        / "methods" / "macrocycle-stage1-filter.json"
    )
    m5 = json.loads(manifest_path.read_text(encoding="utf-8"))["manifest"]
    m4 = json.loads(manifest_v4_path.read_text(encoding="utf-8"))["manifest"]
    cards_by_cap = {c["capability_version"]: c for c in catalog_index.installed_methods()}
    card5 = cards_by_cap.get("macrocycle-stage1-filter@5", {})
    card4 = cards_by_cap.get("macrocycle-stage1-filter@4", {})

    with tempfile.TemporaryDirectory(prefix="gx-stage1-verify-") as td:
        work = Path(td)
        fx = _build_synthetic_fixed_receptor_fixture(work)

        # Layer 1: Formal dispatch entry checks
        guard_res = method_selection_guard.assess_node_selection(
            capability="macrocycle-stage1-filter@5",
            card_meta=card5,
            question="Validate fixed-receptor cyclic peptide complex closure and clearance.",
            target_spec_doc=fx["target_spec"],
            installed_cards=list(cards_by_cap.values()),
        )
        upstream_coord_check = None
        upstream_blocked = False
        if enforce_upstream_receptor_guard:
            upstream_coord_check = check_receptor_chain_integrity(fx["negative_text"], fx["target_spec"])
            upstream_blocked = not upstream_coord_check["intact"]
        else:
            # Current formal dispatch entry checks method metadata (produces/acts_on), not coordinate receptor sequence
            upstream_blocked = guard_res.get("verdict") == "conflict"

        upstream_receipt = {
            "layer": "formal_dispatch_entry",
            "checked_by": (
                "gx_core.p0.version_routing.check_receptor_chain_integrity + method_selection_guard"
                if enforce_upstream_receptor_guard
                else "gx_core.p0.method_selection_guard.assess_node_selection"
            ),
            "reference_used": {
                "target_spec_sha256": fx["target_spec_sha256"],
                "receptor_chain": "A",
                "expected_sequence": "MAGSTV",
                "negative_structure_sha256": fx["negative_sha256"],
            },
            "selection_guard_verdict": guard_res.get("verdict"),
            "coordinate_integrity_check": upstream_coord_check,
            "blocked_negative": upstream_blocked,
        }

        # Layer 2: Plugin body (`macrocycle-stage1-filter@5`) executed directly on positive & negative fixtures
        def _run_v5(struct_path: Path, out_subdir: Path) -> dict[str, Any]:
            out_subdir.mkdir(parents=True, exist_ok=True)
            cmd = [
                sys.executable, "-I", "-B", str(script_path),
                "--structure", str(struct_path),
                "--target-spec", str(fx["target_spec_path"]),
                "--parent-cohort", str(fx["target_spec_path"]),
                "--binder-chain=",
                "--parent-member-id=",
                f"--bond-min-angstrom={m5['parameter_defaults']['bond_min_angstrom']}",
                f"--bond-max-angstrom={m5['parameter_defaults']['bond_max_angstrom']}",
                "--require-struct-conn", str(m5["parameter_defaults"]["require_struct_conn"]),
                "--min-clash-angstrom", str(m5["parameter_defaults"]["min_clash_angstrom"]),
                f"--forbidden-clearance-angstrom={m5['parameter_defaults']['forbidden_clearance_angstrom']}",
                "--out", str(out_subdir),
            ]
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
            cohort_file = out_subdir / "candidate-cohort.json"
            verdict = None
            if cohort_file.is_file():
                doc = json.loads(cohort_file.read_text(encoding="utf-8"))
                cands = doc.get("candidates") or []
                if cands:
                    verdict = (cands[0].get("verdicts") or {}).get("overall_verdict")
            return {
                "exit_code": proc.returncode,
                "overall_verdict": verdict,
                "passing_cif_written": (out_subdir / "passing-candidate.cif").is_file(),
                "stderr_excerpt": (proc.stderr or "").strip()[:240],
            }

        pos_run = _run_v5(fx["positive_path"], work / "out_pos")
        neg_run = _run_v5(fx["negative_path"], work / "out_neg")
        plugin_blocked_neg = (neg_run["exit_code"] != 0) or (neg_run["overall_verdict"] != "PROMOTABLE")

        plugin_receipt = {
            "layer": "plugin_body",
            "checked_by": "macrocycle-stage1-filter@5 (org.gx.macrocycle-stage1-filter@1.3.0)",
            "reference_used": {
                "target_spec_sha256": fx["target_spec_sha256"],
                "positive_structure_sha256": fx["positive_sha256"],
                "negative_structure_sha256": fx["negative_sha256"],
            },
            "positive_result": pos_run,
            "negative_result": neg_run,
            "blocked_negative": plugin_blocked_neg,
        }

        if upstream_blocked and plugin_blocked_neg:
            actual_blocker = "both_upstream_and_plugin_body"
        elif upstream_blocked:
            actual_blocker = "upstream_entry"
        elif plugin_blocked_neg:
            actual_blocker = "plugin_body"
        else:
            actual_blocker = "neither"

        gaps: list[str] = []
        if not plugin_blocked_neg:
            if upstream_blocked:
                gaps.append(
                    "plugin_body_lacks_receptor_rewrite_check: negative control was blocked ONLY by "
                    "upstream_entry, NOT by macrocycle-stage1-filter@5 body (which returned "
                    f"exit_code={neg_run['exit_code']}, overall_verdict={neg_run['overall_verdict']!r})."
                )
            else:
                gaps.append(
                    "receptor_rewrite_not_blocked_by_upstream_or_plugin_body: mutated receptor chain A "
                    f"(MAGSTV -> WYFSTV) passed macrocycle-stage1-filter@5 with overall_verdict={neg_run['overall_verdict']!r}."
                )
        if m4["parameter_defaults"].get("require_struct_conn") == "true" and m5["parameter_defaults"].get("require_struct_conn") != "true":
            gaps.append(
                f"require_struct_conn_default_weakened: @4 defaults 'true' while @5 defaults "
                f"{m5['parameter_defaults'].get('require_struct_conn')!r}."
            )
        if not m5.get("required_data"):
            gaps.append("self_calibration_controls_absent: @5 omits @4's 3-control (4DJS/7BOB/6RLV) calibration gate.")
        if (card4.get("acts_on") or {}).get("fixed_receptor") is True and (card5.get("acts_on") or {}).get("fixed_receptor") is not True:
            gaps.append(
                f"acts_on_semantic_narrowing: @4 declares acts_on={card4.get('acts_on')} while @5 declares acts_on={card5.get('acts_on')}."
            )

        positive_ok = (pos_run["exit_code"] == 0 and pos_run["overall_verdict"] == "PROMOTABLE")
        # Compatibility requires positive pass, negative blocked, AND zero parity regressions (and never credits plugin body if only upstream blocked)
        compatibility_confirmed = bool(positive_ok and plugin_blocked_neg and not gaps)
        recommended_default = "macrocycle-stage1-filter@5" if compatibility_confirmed else "macrocycle-stage1-filter@4"

        return {
            "schema": "gx.capability_compatibility_verification/1",
            "capability_family": "macrocycle-stage1-filter",
            "candidate_version": "macrocycle-stage1-filter@5",
            "existing_verified_binding": "macrocycle-stage1-filter@4",
            "positive_case_passed": positive_ok,
            "upstream_entry_check": upstream_receipt,
            "plugin_body_check": plugin_receipt,
            "actual_blocker": actual_blocker,
            "plugin_body_proved_fixed_receptor_check": plugin_blocked_neg,
            "compatibility_confirmed": compatibility_confirmed,
            "recommended_default_route": recommended_default,
            "gaps": gaps,
        }


def verify_stage1_v6_layered() -> dict[str, Any]:
    """Run layered fixed-receptor & parity verification of `macrocycle-stage1-filter@6` (`1.4.0`)."""
    plugin_dir = config.HARNESS_ROOT / "plugins" / "installed" / "org.gx.macrocycle-stage1-filter" / "1.4.0"
    script_path = plugin_dir / "job-scripts" / "stage1_filter_v6.py"
    manifest_path = plugin_dir / "methods" / "macrocycle-stage1-filter.json"
    controls_dir = config.HARNESS_ROOT / "var" / "science-data" / "cyclic-closure-controls"
    m6 = json.loads(manifest_path.read_text(encoding="utf-8"))["manifest"]
    cards_by_cap = {c["capability_version"]: c for c in catalog_index.installed_methods()}
    card6 = cards_by_cap.get("macrocycle-stage1-filter@6", {})

    with tempfile.TemporaryDirectory(prefix="gx-stage1-v6-verify-") as td:
        work = Path(td)
        fx = _build_synthetic_fixed_receptor_fixture(work)

        def _run_v6(struct_path: Path, out_subdir: Path) -> dict[str, Any]:
            out_subdir.mkdir(parents=True, exist_ok=True)
            cmd = [
                sys.executable, "-I", "-B", str(script_path),
                "--structure", str(struct_path),
                "--target-spec", str(fx["target_spec_path"]),
                "--parent-cohort", str(fx["target_spec_path"]),
                "--controls", str(controls_dir),
                "--binder-chain=",
                "--parent-member-id=",
                f"--bond-min-angstrom={m6['parameter_defaults']['bond_min_angstrom']}",
                f"--bond-max-angstrom={m6['parameter_defaults']['bond_max_angstrom']}",
                "--require-struct-conn", str(m6["parameter_defaults"]["require_struct_conn"]),
                "--min-clash-angstrom", str(m6["parameter_defaults"]["min_clash_angstrom"]),
                f"--forbidden-clearance-angstrom={m6['parameter_defaults']['forbidden_clearance_angstrom']}",
                "--out", str(out_subdir),
            ]
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
            cohort_file = out_subdir / "candidate-cohort.json"
            verdict = None
            mut_count = None
            if cohort_file.is_file():
                doc = json.loads(cohort_file.read_text(encoding="utf-8"))
                cands = doc.get("candidates") or []
                if cands:
                    verdict = (cands[0].get("verdicts") or {}).get("overall_verdict")
                    mut_count = (cands[0].get("raw_measurements") or {}).get("receptor_mutation_count")
            return {
                "exit_code": proc.returncode,
                "overall_verdict": verdict,
                "receptor_mutation_count": mut_count,
                "passing_cif_written": (out_subdir / "passing-candidate.cif").is_file(),
                "stderr_excerpt": (proc.stderr or "").strip()[:240],
            }

        pos_run = _run_v6(fx["positive_path"], work / "out_pos")
        neg_run = _run_v6(fx["negative_path"], work / "out_neg")
        positive_ok = (
            pos_run["exit_code"] == 0
            and pos_run["overall_verdict"] == "PROMOTABLE"
            and pos_run["passing_cif_written"] is True
        )
        plugin_blocked_neg = (
            neg_run["overall_verdict"] in ("CONTRADICTED", "REJECTED")
            and neg_run["passing_cif_written"] is False
            and (neg_run["receptor_mutation_count"] or 0) > 0
        )

        gaps: list[str] = []
        if not positive_ok:
            gaps.append(f"positive_case_failed: {pos_run}")
        if not plugin_blocked_neg:
            gaps.append(f"plugin_body_did_not_block_receptor_rewrite: {neg_run}")
        if m6["parameter_defaults"].get("require_struct_conn") != "true":
            gaps.append("require_struct_conn_default_not_true")
        if not m6.get("required_data"):
            gaps.append("self_calibration_controls_absent")
        if (card6.get("acts_on") or {}).get("fixed_receptor") is not True:
            gaps.append(f"acts_on_missing_fixed_receptor_true: {card6.get('acts_on')}")

        compatibility_confirmed = bool(positive_ok and plugin_blocked_neg and not gaps)
        return {
            "schema": "gx.capability_compatibility_verification/1",
            "capability_family": "macrocycle-stage1-filter",
            "candidate_version": "macrocycle-stage1-filter@6",
            "existing_verified_binding": "macrocycle-stage1-filter@4",
            "positive_case_passed": positive_ok,
            "plugin_body_check": {
                "positive_result": pos_run,
                "negative_result": neg_run,
                "blocked_negative": plugin_blocked_neg,
            },
            "actual_blocker": "plugin_body" if plugin_blocked_neg else "neither",
            "plugin_body_proved_fixed_receptor_check": plugin_blocked_neg,
            "compatibility_confirmed": compatibility_confirmed,
            "recommended_default_route": (
                "macrocycle-stage1-filter@6" if compatibility_confirmed else "macrocycle-stage1-filter@4"
            ),
            "gaps": gaps,
        }
